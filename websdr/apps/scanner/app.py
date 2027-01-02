"""Scanner app (id ``scanner``): scans a channel list (or sweeps a range and locks on what is occupied), records every transmission
as a WAV, transcribes it with a local Whisper model and keeps a searchable log (SQLite).

Protocol on ``GET /ws``.
Server -> client JSON: ``state`` {running, user_stopped, demo, engine{scan{center_hz,window,windows,channels,cycle,snr_max,freq_lo,
  freq_hi}, counters{hits,tx,discarded,windows,sweeps}, sessions[{uid,freq_hz,mode,label,receiver,state,snr_db,level_db,elapsed}],
  windows_per_s, units[{slot,name,role,busy,dead,center_hz,retunes,overruns,error}], paused, error, mode, lockout[], temp_lockout[]},
  stt{enabled,engine,backend,model,language,prompt,state,progress{state,message,file,done,total,speed},models[],models_dir,queued,dropped,done,errors,last_error,rtf}, stats{count,bytes,seconds,
  oldest,by_status{}}, error}; ``config`` {config, presets[], estimate{channels,windows,cycle_s}, demo}; ``tx_start`` {uid,freq_hz,mode,label,receiver,t};
  ``tx_end`` {uid,row,reason}; ``tx_discard`` {uid,freq_hz,reason}; ``row`` {row} (a log row changed, e.g. its transcript arrived).
Binary: 'S' [u8][f64 centre_hz][f64 bin_hz][u32 n][n x u8]  spectrum of the current window (dB = -130 + v/2);
        'A' [u8][u32 rate][u8 channels=1][int16 LE PCM]  live audio of the transmission being recorded (only after ``monitor``).
Client -> server JSON: ``pause`` / ``resume`` (hold on the current channel), ``skip`` (leave the transmission being recorded), ``monitor`` {on}, ``lockout`` {freq_hz, on}.
HTTP (all under /scanner/): ``api/status``, ``api/config`` GET/POST, ``api/log`` (filters: q, freq_min, freq_max, freq, day_from, day_to,
min_conf, status, with_text, limit, offset, order), ``api/log/<id>``, ``api/audio/<id>.wav``, ``DELETE api/log/<id>``,
``POST api/log/delete`` {ids | filter}, ``api/export.csv`` / ``api/export.json`` (same filters), ``POST api/transcribe`` {ids | pending},
``POST api/start`` / ``api/stop``, ``POST api/purge``, ``POST api/log/<id>/keep {kept}``, ``GET api/stt``."""
from __future__ import annotations

import asyncio
import collections
import copy
import json
import logging
import struct
import threading
import time
from pathlib import Path

from aiohttp import WSMsgType, web

from ...device import DeviceError
from ..base import SdrApp
from . import channels as chmod
from .logic import estimate_cycle
from .engine import ScanEngine, Unit
from .store import LogStore, default_base
from .stt import FakeTranscriber, Job, SttService, select_transcriber

log = logging.getLogger("websdr.scanner")
OWN = "scan"                  # the ``source`` of the rows of this application: other decoders may use the store, and their calls are theirs
EXPIRY_PERIOD = 30.0          # s between two passes of the retention: the shortest choice is 10 minutes

STATIC_DIR = Path(__file__).parent / "static"
STATE_PERIOD = 0.5
POLL_SECONDS = 3.0
IDLE_SECONDS = 60.0
_S_HDR = struct.Struct("<BddI")


class Client:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.ctl: collections.deque = collections.deque(maxlen=400)
        self.spec: bytes | None = None
        self.audio: collections.deque = collections.deque(maxlen=60)
        self.wake = asyncio.Event()
        self.monitor = False
        self.task = None


class ScannerApp(SdrApp):
    id = "scanner"
    title = "Scanner"
    icon = "🎙️"
    description = "Scans channels, records every transmission and transcribes it with a local Whisper model"

    def __init__(self, manager, demo: bool = False, base_dir=None, demo_speed: float | None = None,
                 transcriber_factory=None, **opts) -> None:
        super().__init__(manager, **opts)
        self.demo = bool(demo)
        self.base_dir = Path(base_dir) if base_dir else None
        import os
        self.demo_speed = float(demo_speed if demo_speed is not None else os.environ.get("WEBSDR_SCANNER_DEMO_SPEED", 1.0))
        self._factory = transcriber_factory
        self._store: LogStore | None = None
        self.stt: SttService | None = None
        self.notifier = None                         # TelegramNotifier, given by the shell
        self._tetra = None
        self.cfg: dict = copy.deepcopy(chmod.DEFAULT_CONFIG)
        self._cfg_loaded = False
        self._dmr = None                             # the recordings of the DMR application
        self.on_purged: list = []                    # called with the number of rows that were removed
        self.engine: ScanEngine | None = None
        self.units: list[Unit] = []
        self._thread: threading.Thread | None = None
        self._running = False
        self._user_stopped = False
        self._act_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[Client] = set()
        self.error: str | None = None
        self._tasks: list[asyncio.Task] = []
        self._idle: asyncio.TimerHandle | None = None
        self._stats_cache: tuple[float, dict] = (0.0, {})

    def make_instance(self, n: int):
        raise NotImplementedError("the scanner uses several receivers by itself")

    # ------------------------------------------------------------ services (created lazily: no files at import / startup)
    @property
    def store(self) -> LogStore:
        if self._store is None:
            self._store = LogStore(self.base_dir or default_base(self.demo))
            self._load_config()
        return self._store

    def _config_path(self) -> Path:
        return self.store.base / "settings.json"

    def _load_config(self) -> None:
        if self._cfg_loaded:
            return
        self._cfg_loaded = True
        if self.demo:
            self.cfg = chmod.clean_config({"presets": {"pmr446": True},      # the demo's PMR446 stations come from the band, the airband ones from a custom range
                                           "ranges": [r for r in __import__(f"{__package__}.synth", fromlist=["x"]).DEMO_RANGES if r["mode"] == "am"],
                                           "stt": {"backend": "fake", "model": "fake", "allow_download": False},
                                           "hang_s": 1.5, "retention": {"days": 1, "max_gb": 0.5}})
        try:
            p = self.store.base / "settings.json"
            if p.exists():
                self.cfg = chmod.clean_config(json.loads(p.read_text()), self.cfg)
        except (OSError, ValueError, chmod.ConfigError) as e:
            log.warning("ignoring unreadable scanner settings: %s", e)

    def _save_config(self) -> None:
        try:
            self._config_path().write_text(json.dumps(self.cfg, indent=1))
        except OSError as e:
            log.warning("could not save the scanner settings: %s", e)

    def _factory_or_default(self):
        if self._factory is not None:
            return self._factory
        if self.demo:
            def f(backend, model, allow):
                if backend == "fake":
                    lines = ["Unit two, do you copy? Over.", "Roger, we are heading to the rendezvous point.",
                             "Tower, requesting landing clearance.", "Copy, hold your position. Over and out.",
                             "Control, this is unit three: all quiet at the north gate.", "Copied, say again your last please.",
                             "Vessel Alba, Alba, Alba, this is Coast Guard on channel one six.",
                             "Pan-pan: vessel adrift at the harbour entrance.",
                             "All units, switch to channel four. Confirm.", "Affirmative, we are on our way. Over."]
                    return FakeTranscriber(script=lines * 6)
                return select_transcriber(backend, model, allow)
            return f
        return select_transcriber

    def _ensure_stt(self) -> SttService:
        _ = self.store
        if self.stt is None:
            self.stt = SttService(self.store, lambda: self.cfg, on_update=self._row_updated, factory=self._factory_or_default())
            if self._dmr is not None:
                self.stt.add_store(self._dmr)
            self.stt.add_listener(self._offer)
            self.stt.start()
        return self.stt

    def _offer(self, row) -> None:
        if self.notifier is not None and row is not None:
            self.notifier.offer(row, self._dmr if self._dmr is not None and row["source"] == "dmr" else self.store)

    def attach_dmr(self, dmr_app) -> None:
        """Called once by ``cli.make_apps``.  The DMR calls are only in the DMR application: this one lends it the speech recognition
        and counts its recordings in the limit of disk."""
        self._dmr = store = dmr_app.store
        store.common_limit = True
        store.transcribe = lambda row: self._ensure_stt().submit(
            Job(row["id"], str(store.abs(row["path"])), row["rate"], row["duration_s"], store))

    def _adopt_dmr(self) -> None:
        """The DMR calls that earlier versions wrote in this log go to the DMR application, which keeps them as long as they would have been here."""
        dmr = self._dmr
        rows = list(self.store.iter_all({"source": "dmr"})) if dmr is not None else []
        if not rows:
            return
        from ..dmr.calls import LENGTHS
        days, now = self.cfg["retention"]["days"], dmr.book()["minutes"]
        if now and (not days or days * 1440 > now):
            dmr.set(minutes=min((m for m in LENGTHS if days and m >= days * 1440), default=0))
        for r in rows:
            p = self.store.abs(r["path"])
            try:
                if p is not None and p.exists():
                    dmr.adopt(r, p)
                    self.store.delete(ids=[r["id"]])
            except (OSError, ValueError):
                log.exception("a DMR call could not be moved")      # it stays, and the next start tries again

    def attach_tetra(self, tetra_app) -> None:
        """Called once by ``cli.make_apps``.  The TETRA tab owns the transcription of TETRA calls; it just uses this app's log
        and its single Whisper service (``self._ensure_stt``), so a call is never transcribed twice and the rows
        (``source=tetra``) are only shown there."""
        self._tetra = tetra_app
        tetra_app.attach_transcription(lambda: self.store, self._ensure_stt, self)

    def _row_updated(self, row) -> None:
        if row is not None and row["source"] == OWN:
            self._push({"type": "row", "row": row})

    # ------------------------------------------------------------ lifecycle
    async def activate(self, **cfg) -> None:
        self._loop = asyncio.get_running_loop()
        if self._act_lock is None:
            self._act_lock = asyncio.Lock()
        async with self._act_lock:
            self._cancel_idle()
            if self._running:
                return
            self._user_stopped = False
            _ = self.store
            self._ensure_stt()
            if cfg:
                self.cfg = chmod.clean_config({k: v for k, v in cfg.items() if k in chmod.DEFAULT_CONFIG}, self.cfg)
            fs = self.cfg["sample_rate"]
            chans = chmod.expand(self.cfg)
            c0 = chans[0].freq_hz if chans else 446.05e6
            slot = await self.manager.acquire(self, freq_hz=c0)
            dev = self.manager.new_device(slot)
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(None, lambda: dev.open(float(c0), fs, self.cfg["gain"], self.cfg["ppm"]))
            except Exception as e:
                try:
                    dev.close()
                except Exception:
                    pass
                await self.manager.release(self)
                self.error = str(e) or type(e).__name__
                raise DeviceError(self.error) from e
            self.error = None
            unit = Unit(slot, dev, fs, True)
            self.units = [unit]
            eng = ScanEngine(self.cfg, self.store, self.stt, emit=self._push, on_spectrum=self._on_spectrum, on_audio=self._on_audio)
            eng.monitor = any(c.monitor for c in self.clients)
            eng.set_primary(unit)
            self.engine = eng
            self._running = True
            self._thread = threading.Thread(target=eng.run, name="scanner-loop", daemon=True)
            self._thread.start()
            self._tasks = [asyncio.ensure_future(self._poll()), asyncio.ensure_future(self._state_loop())]
        self._push_state()

    async def _poll(self) -> None:
        """Take free receivers as followers (never preempting anybody) and notice a stopped scan loop."""
        try:
            while self._running:
                await self._grow()
                eng, th = self.engine, self._thread
                if eng is not None and th is not None and not th.is_alive() and self._running:
                    self.error = eng.error or "scan loop stopped"
                    self._push_state()
                    asyncio.ensure_future(self.deactivate())
                    return
                await asyncio.sleep(POLL_SECONDS)
        except asyncio.CancelledError:
            pass

    async def _grow(self) -> None:
        eng = self.engine
        if eng is None:
            return
        for u in [u for u in self.units if u.dead and not u.primary]:
            await self._drop_unit(u)
        want = int(self.cfg.get("max_extra", 0)) - sum(1 for u in self.units if not u.primary)
        if want <= 0:
            return
        slots = await self.manager.acquire_extra(self, want, self._on_revoke, self.units[0].center if self.units else None)
        loop = asyncio.get_running_loop()
        for slot in slots:
            dev = self.manager.new_device(slot)
            try:
                await loop.run_in_executor(None, lambda d=dev: d.open(float(self.units[0].center if self.units else 446.05e6), self.cfg["sample_rate"],
                                                                      self.cfg["gain"], self.cfg["ppm"]))
            except Exception as e:
                log.info("extra receiver %s not usable: %s", slot.id, e)
                try:
                    dev.close()
                except Exception:
                    pass
                await self.manager.release(self, slot)
                continue
            u = Unit(slot, dev, self.cfg["sample_rate"], False)
            self.units.append(u)
            eng.add_extra(u)
        if slots:
            self._push_state()

    async def _drop_unit(self, u: Unit) -> None:
        if self.engine is not None:
            self.engine.remove_unit(u)
        if u in self.units:
            self.units.remove(u)
        await asyncio.get_running_loop().run_in_executor(None, u.close)
        await self.manager.release(self, u.slot)

    async def _on_revoke(self, slot) -> None:
        """The pool needs a follower receiver for another app: give it back (the scan carries on)."""
        u = next((x for x in self.units if x.slot is slot and not x.primary), None)
        if u is not None:
            await self._drop_unit(u)
            self._push_state()

    async def deactivate(self) -> None:
        self._cancel_idle()
        if not (self._running or self.units or self._thread):
            return
        self._running = False
        for t in self._tasks:
            t.cancel()
        self._tasks = []
        eng, thread, units = self.engine, self._thread, list(self.units)
        self.engine, self._thread, self.units = None, None, []
        loop = asyncio.get_running_loop()
        if eng is not None:
            eng.stop()
            for t in list(eng.threads):
                await loop.run_in_executor(None, lambda t=t: t.join(3))
        if thread is not None:
            await loop.run_in_executor(None, lambda: thread.join(5))
        for u in units:
            await loop.run_in_executor(None, u.close)
        await self.manager.release(self)
        self._push_state()

    async def shutdown(self) -> None:
        await self.deactivate()
        if self.stt is not None:
            self.stt.stop()
        if self._store is not None:
            self._store.close()
            self._store = None

    def status(self) -> dict:
        eng = self.engine
        out = {"running": self._running, "error": self.error, "clients": len(self.clients), "demo": self.demo}
        if eng is not None:
            out.update(scanning=eng.scan.get("center_hz"), receivers=[u.id for u in self.units], transmissions=eng.counters["tx"],
                       listening=[s["freq_hz"] for s in eng.sessions.values()])
        return out

    def demo_install(self, device) -> None:
        from .synth import install
        install(device, self.demo_speed)

    def _cancel_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    # ------------------------------------------------------------ pushing to clients (any thread)
    def _call(self, fn, *a) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(fn, *a)
            except RuntimeError:
                pass

    def _push(self, ev: dict) -> None:
        self._call(self._push_now, json.dumps(ev, ensure_ascii=False, default=str))

    def _push_now(self, txt: str) -> None:
        for c in list(self.clients):
            c.ctl.append(txt)
            c.wake.set()

    def _on_spectrum(self, center: float, bin_hz: float, u8) -> None:
        frame = _S_HDR.pack(ord("S"), float(center), float(bin_hz), len(u8)) + u8.tobytes()
        self._call(self._spec_now, frame)

    def _spec_now(self, frame: bytes) -> None:
        for c in list(self.clients):
            c.spec = frame
            c.wake.set()

    def _on_audio(self, frame: bytes) -> None:
        self._call(self._audio_now, frame)

    def _audio_now(self, frame: bytes) -> None:
        for c in list(self.clients):
            if c.monitor:
                c.audio.append(frame)
                c.wake.set()

    def _stats(self) -> dict:
        t, v = self._stats_cache
        if time.monotonic() - t > 4.0 or not v:
            v = self.store.stats()
            if self._dmr is not None:
                v["bytes"] += self._dmr.bytes()       # the limit of disk is one for all
            self._stats_cache = (time.monotonic(), v)
        return v

    def state(self) -> dict:
        eng = self.engine
        return {"type": "state", "running": self._running, "user_stopped": self._user_stopped, "demo": self.demo, "error": self.error,
                "engine": eng.snapshot() if eng is not None else None, "stt": self._ensure_stt().info(), "stats": self._stats(),
                "free_receivers": len(self.manager.free_slots()) if self.manager else 0}

    def _push_state(self) -> None:
        if self.clients:
            self._push_now(json.dumps(self.state(), ensure_ascii=False, default=str))

    async def _state_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(STATE_PERIOD)
                self._push_state()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------ configuration
    async def set_config(self, update: dict) -> dict:
        _ = self.store                               # the saved settings first: they would replace the new ones
        old = self.cfg
        new = chmod.clean_config(update, old)
        restart = self._running and new["sample_rate"] != old["sample_rate"]
        self.cfg = new
        self._save_config()
        if self.engine is not None and not restart:
            self.engine.configure(new)
            if new["gain"] != old["gain"] or new["ppm"] != old["ppm"]:
                for u in self.units:
                    try:
                        u.dev.set_gain(new["gain"])
                        u.dev.set_ppm(new["ppm"])
                    except Exception:
                        pass
        if restart:
            await self.deactivate()
            try:
                await self.activate()
            except DeviceError:
                pass
        self._push_now(json.dumps({"type": "config", **self._config_payload()}))
        if new["retention"] != old["retention"]:
            await self.expire()
        return self.cfg

    # ------------------------------------------------------------ http / ws
    def subapp(self) -> web.Application:
        app = web.Application(client_max_size=1 << 20)
        r = app.router
        r.add_get("/", self._index)
        r.add_get("/ws", self._ws)
        r.add_get("/api/status", self._api_status)
        r.add_get("/api/config", self._api_config)
        r.add_post("/api/config", self._api_config_set)
        r.add_get("/api/log", self._api_log)
        r.add_get("/api/log/{id}", self._api_log_one)
        r.add_delete("/api/log/{id}", self._api_log_delete_one)
        r.add_post("/api/log/{id}/keep", self._api_log_keep)
        r.add_post("/api/log/delete", self._api_log_delete)
        r.add_get("/api/audio/{id}.wav", self._api_audio)
        r.add_get("/api/export.csv", self._api_export_csv)
        r.add_get("/api/export.json", self._api_export_json)
        r.add_post("/api/transcribe", self._api_transcribe)
        r.add_get("/api/stt", self._api_stt)
        r.add_post("/api/start", self._api_start)
        r.add_post("/api/stop", self._api_stop)
        r.add_post("/api/purge", self._api_purge)
        app.cleanup_ctx.append(self._expiry_ctx)
        if STATIC_DIR.is_dir():
            r.add_static("/static/", STATIC_DIR, follow_symlinks=False)
        return app

    # ---- retention: also while not scanning (TETRA calls are in this store too, and the limit of disk is also that of DMR)
    async def _expiry_ctx(self, _app):
        used = lambda: self._store is not None or ((self.base_dir and Path(self.base_dir)) or default_base(self.demo)).joinpath("scanner.sqlite").exists()

        async def loop():
            try:
                if self._dmr is not None and used():
                    _ = self.store
                    await asyncio.get_running_loop().run_in_executor(None, self._adopt_dmr)
            except Exception:
                log.exception("the DMR calls could not be moved")
            while True:
                await asyncio.sleep(EXPIRY_PERIOD)
                try:
                    if used() or self._dmr is not None and self._dmr.plain():
                        await self.expire()
                except Exception:
                    log.exception("retention purge failed")
        task = asyncio.ensure_future(loop())
        yield
        task.cancel()

    def _gone(self, n: int) -> None:
        if n:
            for f in self.on_purged:
                f(n)

    async def expire(self) -> int:
        """Apply the retention now and tell the open pages if something went."""
        store = self.store
        r = self.cfg["retention"]
        n = await asyncio.get_running_loop().run_in_executor(None, lambda: store.purge(r["days"], sources=r.get("sources")) + self._fit(r["max_gb"] * 1e9))
        if n:
            self._stats_cache = (0.0, {})
            self._push_now(json.dumps({"type": "purged", "removed": n}))
            self._gone(n)
        return n

    def _fit(self, limit: float) -> int:
        """Erase the oldest recordings of any application until all of them fit in ``limit`` bytes (0 = no limit)."""
        rows = [(*r, self.store.delete) for r in self.store.plain()] + [(*r, self._dmr.discard) for r in (self._dmr.plain() if self._dmr else ())]
        over, gone = sum(r[1] for r in rows) - limit if limit else 0, {}
        for _t, size, rid, erase in sorted(rows, key=lambda r: r[0]):
            if over <= 0:
                break
            over -= size
            gone.setdefault(erase, []).append(rid)
        return sum(erase(ids) for erase, ids in gone.items())

    async def _index(self, request):
        f = STATIC_DIR / "index.html"
        if not f.exists():
            return web.Response(status=503, text="UI files are missing (websdr/apps/scanner/static/index.html)")
        return web.FileResponse(f, headers={"Cache-Control": "no-cache"})

    async def _json(self, request) -> dict:
        try:
            d = await request.json() if request.can_read_body else {}
        except ValueError:
            raise web.HTTPBadRequest(text=json.dumps({"error": "invalid JSON"}), content_type="application/json")
        if not isinstance(d, dict):
            raise web.HTTPBadRequest(text=json.dumps({"error": "JSON object expected"}), content_type="application/json")
        return d

    async def _api_status(self, request):
        _ = self.store
        return web.json_response({**self.status(), **{k: v for k, v in self.state().items() if k in ("stt", "stats", "engine")}})

    def _config_payload(self) -> dict:
        """The configuration plus what the settings page needs: preset metadata and the estimated cycle time."""
        try:
            est = estimate_cycle(chmod.expand(self.cfg), self.cfg["sample_rate"])
        except Exception:
            est = None
        fs = self.cfg["sample_rate"]
        presets = [{**p, "cycle_s": self._preset_cycle(p["id"], fs)} for p in chmod.PRESETS]
        return {"config": self.cfg, "presets": presets, "estimate": est, "demo": self.demo}

    _cycle_cache: dict = {}

    @classmethod
    def _preset_cycle(cls, pid: str, fs) -> float:
        key = (pid, fs)
        if key not in cls._cycle_cache:
            from .presets import preset_channels
            cls._cycle_cache[key] = estimate_cycle(preset_channels(pid), fs)["cycle_s"]
        return cls._cycle_cache[key]

    async def _api_config(self, request):
        _ = self.store
        return web.json_response(self._config_payload())

    async def _api_config_set(self, request):
        _ = self.store
        try:
            cfg = await self.set_config(await self._json(request))
        except chmod.ConfigError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(self._config_payload())

    def _filters(self, request) -> dict:
        return {**{k: v for k, v in request.query.items() if k not in ("limit", "offset", "order")}, "source": OWN}

    async def _api_log(self, request):
        q = request.query
        try:
            limit, offset = int(q.get("limit", 100)), int(q.get("offset", 0))
        except ValueError:
            return web.json_response({"error": "limit / offset must be integers"}, status=400)
        flt = self._filters(request)

        def work():
            rows, total = self.store.query(flt, limit, offset, q.get("order", "desc"))
            bands = self.store.distinct_extra("band", {k: v for k, v in flt.items() if k != "band"})
            return rows, total, bands
        rows, total, bands = await asyncio.get_running_loop().run_in_executor(None, work)
        return web.json_response({"rows": rows, "total": total, "limit": limit, "offset": offset, "bands": bands})

    def _id(self, request) -> int:
        try:
            return int(request.match_info["id"])
        except ValueError:
            raise web.HTTPBadRequest(text=json.dumps({"error": "bad id"}), content_type="application/json")

    def _own(self, tid) -> dict | None:
        row = self.store.get(int(tid))
        return row if row and row["source"] == OWN else None

    async def _api_log_one(self, request):
        row = self._own(self._id(request))
        if row is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(row)

    async def _api_log_delete_one(self, request):
        n = self.store.delete(ids=[i for i in [self._id(request)] if self._own(i)])
        self._gone(n)
        self._stats_cache = (0.0, {})
        return web.json_response({"deleted": n}, status=200 if n else 404)

    async def _api_log_delete(self, request):
        d = await self._json(request)
        if "ids" in d:
            try:
                n = self.store.delete(ids=[int(i) for i in d["ids"] if self._own(i)])
            except (TypeError, ValueError):
                return web.json_response({"error": "ids must be integers"}, status=400)
        elif isinstance(d.get("filter"), dict) and d["filter"]:          # an empty filter would delete everything: refuse it
            if str(d["filter"].get("kept", "")) == "1":
                return web.json_response({"error": "favourites are deleted one by one"}, status=400)
            n = self.store.delete(flt={**d["filter"], "kept": "0", "source": OWN})          # a bulk delete never takes a ★
        else:
            return web.json_response({"error": "give ids or a non-empty filter"}, status=400)
        self._gone(n)
        self._stats_cache = (0.0, {})
        return web.json_response({"deleted": n})

    async def _api_log_keep(self, request):
        d = await self._json(request)
        if not isinstance(d.get("kept"), bool):
            return web.json_response({"error": "kept must be true or false"}, status=400)
        row = self._own(self._id(request)) and self.store.set_kept(self._id(request), d["kept"])
        if row is None:
            return web.json_response({"error": "not found"}, status=404)
        self._row_updated(row)
        return web.json_response(row)

    async def _api_audio(self, request):
        row = self._own(self._id(request))
        p = self.store.abs(row["path"]) if row else None
        if p is None or not p.exists():
            return web.json_response({"error": "no audio"}, status=404)
        return web.FileResponse(p, headers={"Content-Type": "audio/wav", "Cache-Control": "private, max-age=3600"})

    async def _api_export_csv(self, request):
        txt = await asyncio.get_running_loop().run_in_executor(None, lambda: self.store.export_csv(self._filters(request)))
        return web.Response(text=txt, content_type="text/csv", headers={"Content-Disposition": 'attachment; filename="scanner-log.csv"'})

    async def _api_export_json(self, request):
        txt = await asyncio.get_running_loop().run_in_executor(None, lambda: self.store.export_json(self._filters(request)))
        return web.Response(text=txt, content_type="application/json",
                            headers={"Content-Disposition": 'attachment; filename="scanner-log.json"'})

    async def _api_transcribe(self, request):
        d = await self._json(request)
        stt = self._ensure_stt()
        rows = [r for r in self.store.pending() if r["source"] == OWN] if d.get("pending") else [r for r in map(self._own, d.get("ids", [])) if r]
        n = 0
        for r in rows:
            p = self.store.abs(r["path"])
            if p is None or not p.exists():
                continue
            self.store.set_status(r["id"], "pending")
            stt.submit(Job(r["id"], str(p), r["rate"], r["duration_s"]))
            self._row_updated(self.store.get(r["id"]))
            n += 1
        return web.json_response({"queued": n})

    async def _api_stt(self, request):
        return web.json_response(self._ensure_stt().info())

    async def _api_start(self, request):
        try:
            await self.activate()
        except (DeviceError, ValueError) as e:
            return web.json_response({"error": str(e)}, status=503)
        return web.json_response(self.status())

    async def _api_stop(self, request):
        self._user_stopped = True
        await self.deactivate()
        return web.json_response(self.status())

    async def _api_purge(self, request):
        return web.json_response({"removed": await self.expire()})

    async def _sender(self, c: Client) -> None:
        ws = c.ws
        try:
            while True:
                await c.wake.wait()
                c.wake.clear()
                while c.ctl or c.spec is not None or c.audio:
                    if c.ctl:
                        await ws.send_str(c.ctl.popleft())
                    if c.audio:
                        await ws.send_bytes(c.audio.popleft())
                    if c.spec is not None:
                        f, c.spec = c.spec, None
                        await ws.send_bytes(f)
        except (ConnectionResetError, RuntimeError, asyncio.CancelledError):
            pass

    async def _ws(self, request):
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 16)
        await ws.prepare(request)
        self._loop = asyncio.get_running_loop()
        _ = self.store
        c = Client(ws)
        self.clients.add(c)
        self._cancel_idle()
        c.task = asyncio.ensure_future(self._sender(c))
        try:
            c.ctl.append(json.dumps({"type": "config", **self._config_payload()}))
            if not self._user_stopped and not self._running:
                try:
                    await self.activate()
                except (DeviceError, ValueError, OSError) as e:
                    self.error = self.error or str(e)
            c.ctl.append(json.dumps(self.state(), ensure_ascii=False, default=str))
            c.wake.set()
            async for m in ws:
                if m.type != WSMsgType.TEXT:
                    continue
                try:
                    await self._command(c, json.loads(m.data))
                except (ValueError, TypeError, KeyError, DeviceError, OSError) as e:
                    c.ctl.append(json.dumps({"type": "error", "message": str(e)}))
                    c.wake.set()
        finally:
            self.clients.discard(c)
            if c.task:
                c.task.cancel()
            if self.engine is not None:
                self.engine.monitor = any(x.monitor for x in self.clients)
            if not self.clients and self._running and not self.cfg.get("keep_running", True):
                self._schedule_idle()
        return ws

    def _schedule_idle(self) -> None:
        self._cancel_idle()
        loop = asyncio.get_running_loop()
        self._idle = loop.call_later(IDLE_SECONDS, lambda: asyncio.ensure_future(self._idle_stop()))

    async def _idle_stop(self) -> None:
        self._idle = None
        if not self.clients:
            await self.deactivate()

    async def _command(self, c: Client, msg: dict) -> None:
        if not isinstance(msg, dict):
            raise ValueError("JSON object expected")
        kind = msg.get("type")
        eng = self.engine
        if kind == "pause" and eng:
            eng.paused = True
        elif kind == "resume" and eng:
            eng.paused = False
        elif kind == "skip" and eng:
            eng.skip_uids.update(eng.sessions)
        elif kind == "monitor":
            c.monitor = bool(msg.get("on"))
            if eng:
                eng.monitor = any(x.monitor for x in self.clients)
        elif kind == "lockout":
            f = float(msg["freq_hz"])
            lock = set(self.cfg.get("lockout", []))
            for x in list(lock):
                if abs(x - f) <= chmod.LOCKOUT_TOL_HZ:
                    lock.discard(x)
            if msg.get("on", True):
                lock.add(int(round(f)))
            await self.set_config({"lockout": sorted(lock)})
            if eng and eng.logic and not msg.get("on", True):
                eng.logic.unlock(f)
        else:
            raise ValueError(f"unknown command {kind!r}")
        self._push_state()
