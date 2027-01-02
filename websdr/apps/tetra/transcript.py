"""Speech-to-text log of the TETRA tab.

Every finished, non-encrypted talk-spurt of the TETRA hub is saved as an 8 kHz WAV, logged (source ``tetra``: time, talkgroup
GSSI, talker ISSI, timeslot, carrier, duration) and transcribed by the SAME Whisper service the scanner uses (one model in
memory, one bounded queue: ``websdr.apps.scanner.stt.SttService``).  The TETRA tab owns this: the scanner no longer reads the
hub and does not show these rows (same store, ``source=tetra``).  Encrypted calls are logged
without audio or text.

The hub is only read through its public API (``channel_ids``, ``buffer(ch).timeline``, ``segment_audio``).
HTTP (mounted under ``/tetra/``): ``GET api/transcript`` (filters ``q group channel since limit offset``) -> {rows, total, groups,
state}; ``GET api/transcript/state``; ``POST api/transcript/enable`` {enabled}; ``POST api/transcript/retry``;
``POST api/transcript/settings`` {keep_min: minutes the saved calls last, 0 = for ever, null = as the scanner}: the one time of the
recordings, their text and the time bars; ``POST api/transcript/keep/<id>`` {kept}; ``POST api/transcript/delete/<id>``;
``GET api/transcript/audio/<id>.wav``; ``GET api/transcript/export.csv|json``; ``GET api/transcript/ws`` (live: {type: "row", row} and
{type: "state", ...})."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import threading
import time

import numpy as np
from aiohttp import WSMsgType, web

from ..scanner.store import LogStore, WavWriter
from ..scanner.stt import Job

log = logging.getLogger("websdr.tetra.transcript")

SETTLE_S = 3.0          # a segment counts as finished when it is flagged final, or this long after its last audio
MIN_S = 1.0             # shorter ones are recorded but not transcribed
SHORTEST_S = 0.2
BEAT_S = 10.0
TETRA_RATE = 8000
SETTINGS_FILE = "tetra.json"
RAM_S = 1800.0          # audio that could not be saved
FOREVER = 1e11
MAX_KEEP_MIN = 36500 * 1440


def carrier_hz(hub) -> int:
    m = re.search(r"([\d.]+)\s*MHz", str(getattr(hub, "carrier", "") or ""))
    return int(float(m.group(1)) * 1e6) if m else 0


class TetraTranscript:
    def __init__(self, hub, get_store=None, get_stt=None, poll_s: float = 2.0, settle_s: float = SETTLE_S, min_s: float = MIN_S) -> None:
        self.hub, self.get_store, self.get_stt = hub, get_store, get_stt
        self.poll_s, self.settle_s, self.min_s = poll_s, settle_s, min_s
        self.seen: set[tuple[str, str]] = set()
        self.count = 0
        self.active = False
        self._enabled: bool | None = None
        self.log_app = None                     # the scanner app, that owns the retention of the log
        self._restored: set[int] = set()        # carriers whose earlier calls are already in the time bars
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._polling = threading.Lock()
        self._since = time.time()               # only calls from now on (not the backlog of an already running hub)
        self._clients: set = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stt = None
        self.on_row = None                      # extra callback(row), tests

    # ---- on / off switch (remembered next to the log)
    def _settings_path(self):
        return self.get_store().base / SETTINGS_FILE

    def is_enabled(self) -> bool:
        if self._enabled is None:
            self._enabled = bool(self._saved().get("enabled", True))
        return self._enabled

    def _saved(self) -> dict:
        try:
            d = json.loads(self._settings_path().read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, **changes) -> None:
        try:
            self._settings_path().write_text(json.dumps({**self._saved(), **changes}))
        except OSError as e:
            log.warning("could not save the TETRA settings: %s", e)

    # ---- how long things last
    def apply_keep(self) -> None:
        """The channels remember what the log does."""
        k = self.keep()
        if k:
            self.hub.set_retention(k["keep_min"] * 60.0 or FOREVER, ram=RAM_S)

    def restore(self) -> None:
        """The saved calls of this carrier go back to the time bars after a restart of the server."""
        freq = carrier_hz(self.hub)
        if self.log_app is None or freq in self._restored:
            return
        self._restored.add(freq)
        store, limit = self.get_store(), self.hub.wall() - self.hub.retention
        for r in store.iter_all({"source": "tetra"}):
            x = r.get("extra") or {}
            p = store.abs(r["path"]) if r["path"] else None
            if r["freq_hz"] != freq or r["t_end"] < limit or not x.get("channel") or (r["path"] and (p is None or not p.exists())):
                continue
            sid = f"log{r['id']}"
            self.seen.add((x["channel"], sid))
            self.hub.restore(x["channel"], sid, r["t_start"], r["duration_s"], p, {"group": x.get("group"), "talker": x.get("talker"), "encrypted": bool(x.get("encrypted"))})

    def keep(self) -> dict:
        """``keep_min``: minutes that the saved calls last, 0 for ever; ``keep_own``: chosen here and not the time of the scanner."""
        if self.log_app is None:
            return {}
        _ = self.get_store()                    # its settings are read with it
        r = self.log_app.cfg["retention"]
        own = r.get("sources", {}).get("tetra")
        return {"keep_min": round((r["days"] if own is None else own) * 1440), "keep_own": own is not None, "keep_common": round(r["days"] * 1440)}

    def purged(self, _n: int) -> None:
        self.hub.drop_missing()
        self._broadcast({"type": "purged"})

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        self._save(enabled=self._enabled)
        self._broadcast({"type": "state", **self.state()})

    # ---- lifecycle
    def start(self, since: float | None = None) -> None:
        if not self.available:
            return
        self.active = True
        if since is not None:
            self._since = since
        if self._stt is None:
            self._stt = self.get_stt()
            self._stt.add_listener(self._on_stt_row)
            self._stt.demand.append(lambda: self.active and self.is_enabled())
        if self._thread is None or not self._thread.is_alive() or self._stop.is_set():      # one that was told to stop may still be alive
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="tetra-transcript", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self.active = False
        self._stop.set()

    def _run(self, stop: threading.Event) -> None:
        try:
            self.apply_keep()
            self.restore()
        except Exception:
            log.exception("could not bring back the earlier TETRA calls")
        while not stop.wait(self.poll_s):
            try:
                self.apply_keep()               # the scanner may have changed the common time
                self.poll()
            except Exception:
                log.exception("TETRA transcription failed")

    # ---- reading the hub
    def poll(self, now: float | None = None) -> int:
        """Handle every finished segment not seen yet; returns how many were logged."""
        with self._polling:
            return self._poll(now)

    def _poll(self, now: float | None) -> int:
        now = self.hub.wall() if now is None else now
        n, kept = 0, set()
        for ch in self.hub.channel_ids():
            buf = self.hub.buffer(ch)
            if buf is None:
                continue
            for seg in buf.timeline(self._since - 1.0):
                key = (ch, seg["sid"])
                kept.add(key)
                if key in self.seen or not seg["ok"]:
                    continue
                if not (seg["final"] or now - seg["end"] >= self.settle_s):
                    continue
                self.seen.add(key)
                if seg["start"] < self._since - 1.0:
                    continue
                n += self._handle(ch, buf, seg)
        if len(self.seen) > 5000:
            self.seen &= kept                   # forget only the calls that the hub no longer has: the others would be logged again
        return n

    def _handle(self, ch: str, buf, seg: dict) -> int:
        dur = seg["end"] - seg["start"]
        if dur < SHORTEST_S:
            return 0
        store: LogStore = self.get_store()
        extra = {"channel": ch, "group": seg.get("group"), "talker": seg.get("talker"), "sid": seg["sid"],
                 "encrypted": bool(seg.get("encrypted")), "band": "tetra"}
        label = (f"{ch} · GSSI {seg.get('group') if seg.get('group') is not None else '?'}"
                 f" · ISSI {seg.get('talker') if seg.get('talker') is not None else '?'}")
        freq = carrier_hz(self.hub)
        if seg.get("encrypted"):
            row = store.add(t_start=seg["start"], t_end=seg["end"], freq_hz=freq, mode="tetra", label=label, source="tetra",
                            receiver="tetra", duration_s=round(dur, 2), rate=TETRA_RATE, path="", bytes=0,
                            stt_status="disabled", stt_reason="encrypted call: no audio, no transcript", extra=extra)
            self._notify(row)
            return 1
        pcm = buf.segment_audio(seg["start"], seg["end"])
        if len(pcm) < SHORTEST_S * TETRA_RATE:
            return 0
        short = len(pcm) < self.min_s * TETRA_RATE
        on = self.is_enabled() and not short    # the call is recorded all the same
        path = store.new_path(seg["start"], freq, "tetra", ch)
        w = WavWriter(path, TETRA_RATE)
        w.write(np.asarray(pcm, dtype="<i2"))
        w.close()
        row = store.add(t_start=seg["start"], t_end=seg["end"], freq_hz=freq, mode="tetra", label=label, source="tetra",
                        receiver="tetra", duration_s=round(len(pcm) / TETRA_RATE, 2), rate=TETRA_RATE, path=store.rel(path),
                        bytes=path.stat().st_size, extra=extra,
                        **({"stt_status": "pending"} if on else {"stt_status": "disabled", "stt_reason": "too short to transcribe" if short else "recorded with the transcription off"}))
        buf.offload(seg["sid"], path)
        self.count += 1
        self._notify(row)
        if not on:
            return 1
        stt = self._stt or self.get_stt()
        stt.add_store(store)
        stt.submit(Job(row["id"], str(path), TETRA_RATE, row["duration_s"], store, True))
        return 1

    def _notify(self, row: dict) -> None:
        self._broadcast({"type": "row", "row": row})
        if self.on_row is not None:
            try:
                self.on_row(row)
            except Exception:
                pass

    def _on_stt_row(self, row) -> None:
        if row and row.get("source") == "tetra":
            self._broadcast({"type": "row", "row": row})

    # ---- state for the panel
    def state(self) -> dict:
        if not self.available:
            return {"enabled": False, "state": "unavailable", "available": False}
        stt = self._stt
        info = stt.info() if stt is not None else {}
        tr = getattr(stt, "tr", None) if stt is not None else None
        on = self.is_enabled()
        return {"enabled": on, "state": ("disabled" if not on else (tr.status if tr is not None else "idle")),
                "progress": info.get("progress"), "model": info.get("model"), "engine": info.get("engine", "OpenAI Whisper"),
                "language": info.get("language"), "last_error": info.get("last_error", ""), "queued": info.get("queued", 0),
                "dropped": info.get("dropped", 0), "available": True, "models_dir": info.get("models_dir"), "active": self.active, **self.keep()}

    # ---- live updates (websocket clients)
    def _broadcast(self, msg: dict) -> None:
        loop = self._loop
        if loop is None or not self._clients:
            return
        txt = json.dumps(msg, ensure_ascii=False)

        def send():
            for ws in list(self._clients):
                asyncio.ensure_future(self._send(ws, txt))
        try:
            loop.call_soon_threadsafe(send)
        except RuntimeError:
            pass

    async def _send(self, ws, txt) -> None:
        try:
            await ws.send_str(txt)
        except Exception:
            self._clients.discard(ws)

    # ---- HTTP
    @staticmethod
    def _flt(request) -> dict:
        q = {k: v for k, v in request.query.items() if k in ("q", "group", "channel", "since", "min_duration", "day_from", "day_to", "with_text")}
        q["source"] = "tetra"
        return q

    @property
    def available(self) -> bool:
        return self.get_store is not None and self.get_stt is not None

    def _guard(self, handler):
        async def wrapped(request):
            if not self.available:
                return web.json_response({"error": "transcription is not available in this setup"}, status=503)
            return await handler(request)
        return wrapped

    def routes(self, app: web.Application) -> None:
        class _R:                                   # registers every handler behind the availability guard
            def __init__(s, router, guard):
                s.router, s.guard = router, guard

            def add_get(s, path, h):
                s.router.add_get(path, s.guard(h))

            def add_post(s, path, h):
                s.router.add_post(path, s.guard(h))
        r = _R(app.router, self._guard)
        r.add_get("/api/transcript", self._api_list)
        r.add_get("/api/transcript/state", self._api_state)
        r.add_post("/api/transcript/enable", self._api_enable)
        r.add_post("/api/transcript/retry", self._api_retry)
        r.add_post("/api/transcript/settings", self._api_settings)
        r.add_post("/api/transcript/keep/{id}", self._api_keep)
        r.add_post("/api/transcript/delete/{id}", self._api_delete)
        r.add_get("/api/transcript/audio/{id}.wav", self._api_audio)
        r.add_get("/api/transcript/export.csv", self._api_csv)
        r.add_get("/api/transcript/export.json", self._api_json)
        r.add_get("/api/transcript/ws", self._ws)

    async def _in_thread(self, fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    async def _api_list(self, request):
        store = self.get_store()
        flt = self._flt(request)
        lim, off = int(request.query.get("limit", 100) or 100), int(request.query.get("offset", 0) or 0)

        def work():
            rows, total = store.query(flt, limit=lim, offset=off)
            return {"rows": rows, "total": total, "groups": store.distinct_extra("group", {"source": "tetra"}),
                    "state": self.state()}
        return web.json_response(await self._in_thread(work))

    async def _api_state(self, request):
        return web.json_response(self.state())

    async def _api_enable(self, request):
        try:
            d = await request.json()
        except ValueError:
            d = {}
        await self._in_thread(lambda: self.set_enabled(bool(d.get("enabled", True))))
        return web.json_response(self.state())

    async def _api_settings(self, request):
        def bad(text):
            return web.json_response({"error": text}, status=400)
        try:
            d = await request.json()
        except ValueError:
            d = None
        if not isinstance(d, dict):
            return bad("JSON object expected")
        number = lambda v: isinstance(v, int) and not isinstance(v, bool)
        if "keep_min" in d:
            m = d["keep_min"]
            if not (m is None or number(m) and 0 <= m <= MAX_KEEP_MIN):
                return bad("keep_min must be a number of minutes, 0 or null")
            if self.log_app is None:
                return bad("the log has no time limit in this setup")
            await self.log_app.set_config({"retention": {"sources": {"tetra": None if m is None else m / 1440}}})
            await self._in_thread(self.apply_keep)
        st = self.state()
        self._broadcast({"type": "state", **st})
        return web.json_response(st)

    async def _api_keep(self, request):
        try:
            d, tid = await request.json(), int(request.match_info["id"])
        except ValueError:
            d, tid = None, 0
        if not isinstance(d, dict) or not isinstance(d.get("kept"), bool):
            return web.json_response({"error": "kept must be true or false"}, status=400)
        store = self.get_store()
        row = store.get(tid)
        if row is None or row.get("source") != "tetra":
            return web.json_response({"error": "not found"}, status=404)
        row = store.set_kept(tid, d["kept"])
        self._notify(row)
        return web.json_response(row)

    async def _api_delete(self, request):
        """One call, its text and its audio, also if it is a ★."""
        store = self.get_store()
        try:
            row = store.get(int(request.match_info["id"]))
        except ValueError:
            row = None
        if row is None or row.get("source") != "tetra":
            return web.json_response({"error": "not found"}, status=404)
        n = await self._in_thread(lambda: store.delete(ids=[row["id"]]))
        if self.log_app is not None:
            self.log_app._gone(n)
        return web.json_response({"deleted": n})

    async def _api_retry(self, request):
        store = self.get_store()
        stt = self._stt or self.get_stt()
        stt.add_store(store)
        n = 0
        for r in store.pending(limit=200):
            if r["source"] != "tetra":
                continue
            p = store.abs(r["path"])
            if p is not None and p.exists():
                store.set_status(r["id"], "pending")
                stt.submit(Job(r["id"], str(p), r["rate"], r["duration_s"], store, True))
                self._notify(store.get(r["id"]))
                n += 1
        return web.json_response({"queued": n})

    async def _api_audio(self, request):
        store = self.get_store()
        try:
            row = store.get(int(request.match_info["id"]))
        except ValueError:
            row = None
        p = store.abs(row["path"]) if row and row.get("source") == "tetra" and row.get("path") else None
        if p is None or not p.exists():
            return web.json_response({"error": "no audio"}, status=404)
        return web.FileResponse(p, headers={"Content-Type": "audio/wav", "Cache-Control": "no-store"})

    def _export_rows(self, request):
        store = self.get_store()
        return [r for r in store.iter_all(self._flt(request))]

    async def _api_csv(self, request):
        rows = await self._in_thread(lambda: self._export_rows(request))
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["time", "channel", "group", "talker", "carrier_hz", "duration_s", "text", "status", "encrypted", "audio"])
        for r in rows:
            x = r.get("extra") or {}
            w.writerow([r["time"], x.get("channel", ""), x.get("group", ""), x.get("talker", ""), r["freq_hz"], r["duration_s"], r["text"],
                        r["stt_status"], int(bool(x.get("encrypted"))), r["path"]])
        return web.Response(text=out.getvalue(), content_type="text/csv", headers={"Content-Disposition": 'attachment; filename="tetra-transcript.csv"'})

    async def _api_json(self, request):
        rows = await self._in_thread(lambda: self._export_rows(request))
        return web.Response(text=json.dumps(rows, ensure_ascii=False, indent=1), content_type="application/json",
                            headers={"Content-Disposition": 'attachment; filename="tetra-transcript.json"'})

    async def _ws(self, request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self._loop = asyncio.get_running_loop()
        self._clients.add(ws)

        async def beat():                       # the page takes a long silence for a dead connection and opens another
            while True:
                await ws.send_str(json.dumps({"type": "state", **self.state()}))
                await asyncio.sleep(BEAT_S)
        task = asyncio.ensure_future(beat())
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            task.cancel()
            self._clients.discard(ws)
        return ws
