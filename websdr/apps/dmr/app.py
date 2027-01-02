"""DMR app: one 12.5 kHz channel, both time slots: who talks to whom, data, control messages and (with mbelib) voice.

Protocol on ``/dmr/ws``, on top of the common one of ``..decoder``.

Server -> client JSON
  ``state``    + {channel:{freq_hz}, signal:{locked, mode, cc, level_db, offset_hz, deviation_hz, mer_db, ber, inverted}, slots:[{slot, doing, call}],
               voice:{available, reason}, stats:{bursts, crc_ok, crc_bad}, site, activity}
  ``history``  {calls, active, events, messages}  once, right after the first ``state``
  ``call``     {event: start|update|end, call}, ``event``, ``message``: see ``tracker.py``;  ``cleared``
Client -> server JSON
  ``channel``  {freq_hz}: the hardware is tuned ``HW_OFFSET`` above it, so that its DC spike stays out of the way
  ``listen``   {slot: 1 | 2 | 0 = both}, together with ``audio`` {enabled};  ``clear``: empties the history
Recordings (``calls.py``), to every page when they change: ``recordings`` {recordings, ...book} once, ``recording`` {recording},
``recordings_gone`` {ids}, ``book`` {record, minutes, lengths, names, bytes, folder, temporary, error}.
Audio frames are 8 kHz mono.  HTTP: ``api/calls``, ``api/messages``, ``api/events`` (JSON, ``?format=csv`` for a table).
``api/recordings`` (GET the list, ``?format=csv`` with the text of what was said), ``api/recordings/{id}.wav`` (Range; ``?download=1``), ``api/recordings/{id}`` (POST {kept?, heard?},
DELETE), ``api/recordings/{id}/transcribe`` (POST), ``api/recordings/delete`` (POST {kept}: all, with the favourites too if true), ``api/recordings/settings`` (POST {record?,
minutes?}), ``api/names`` (POST {key: "g 214" | "r 1001", name}).

Another app or the shell may set ``on_call_audio(call: dict, pcm: int16 array, rate: int)``: called in the capture thread when a call
with decoded voice ends, so it has to hand the work over and return at once.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import time
from pathlib import Path

import numpy as np
from aiohttp import web

from ..decoder import _AUDIO, DecoderApp
from .calls import CallStore
from .dsp import Demod, Framer
from .tracker import Link
from .voice import RATE, Vocoder

log = logging.getLogger("websdr.dmr")

HW_OFFSET = 64_000
DEFAULT_CHANNEL = 446.15625e6
LOCK_SECONDS = 0.5
_CSV = {"calls": ["id", "t_start", "t_end", "duration", "freq_hz", "mode", "cc", "slot", "group", "dst", "src", "alias", "emergency", "broadcast",
                  "encrypted", "alg", "key_id", "late_entry", "gps", "level_db", "offset_hz", "ber", "audio_s", "end"],
        "messages": ["id", "t", "cc", "slot", "src", "dst", "group", "text", "format", "n"],
        "events": ["id", "t", "t_last", "cc", "slot", "kind", "name", "text", "n"]}
_CSV_RECORDINGS = ["id", "t_start", "audio_s", "freq_hz", "cc", "slot", "group", "dst", "src", "alias", "text", "language", "confidence", "kept"]


def _utc(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _cell(v):
    """Text received off the air must not become a formula of the spreadsheet."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


class DmrApp(DecoderApp):
    id = "dmr"
    title = "DMR"
    icon = "📟"
    description = "Digital mobile radio: calls of both time slots, talker alias, text messages and control signalling"
    static_dir = Path(__file__).parent / "static"
    default_center_hz = DEFAULT_CHANNEL + HW_OFFSET
    sample_rate = 1_024_000
    need_hz = 160e3

    def __init__(self, manager, vocoder=None, **opts) -> None:
        super().__init__(manager, **opts)
        self.on_call_audio = None
        self.vocoder = Vocoder() if vocoder is None else vocoder
        self.link = Link(self.vocoder)
        self.link.on_call_audio = self._call_audio
        self.framer: Framer | None = None
        if "calls" not in self.opts:                    # one store for this app and its clones
            self.opts["calls"] = CallStore(demo=self.opts.get("demo", True))
        self.store: CallStore = self.opts["calls"]
        self.store.listeners.append(self.push)

    def _call_audio(self, call: dict, pcm: np.ndarray, rate: int) -> None:
        try:                                            # recorded whatever slot is being heard
            heard = any(c.audio and getattr(c, "slot", 0) in (0, call["slot"]) for c in self.clients.copy())
            self.store.add(call, pcm, heard)
        except Exception:
            log.exception("could not record a call")
        if self.on_call_audio is not None:
            self.on_call_audio(call, pcm, rate)

    @property
    def channel_hz(self) -> float:
        return self.hw["center_hz"] - HW_OFFSET

    # ------------------------------------------------------------ DSP
    def _learn(self, msgs: list[dict]) -> list[dict]:
        """The aliases of the calls that end are remembered as names of their radios."""
        for m in msgs:
            if m["type"] == "call" and m["event"] == "end" and m["call"]["alias"] and m["call"]["src"] is not None:
                self.store.learn(m["call"]["src"], m["call"]["alias"])
        return msgs

    def configure(self, center_hz: float, fs: float) -> None:
        self.push(*self._learn(self.link.close("retuned")))
        self.framer = Framer(Demod(fs, -HW_OFFSET))
        self.vocoder.prepare()
        self.link.freq_hz, self.link.t0 = center_hz - HW_OFFSET, time.time()
        self.link.reset()

    async def deactivate(self) -> None:
        await super().deactivate()
        with self.dsp_lock:
            self.push(*self._learn(self.link.close("receiver stopped")))

    async def shutdown(self) -> None:
        await super().shutdown()
        await asyncio.get_running_loop().run_in_executor(None, self.store.flush)

    def process(self, iq: np.ndarray) -> list[dict]:
        fr, lk = self.framer, self.link
        out: list[dict] = []
        bursts = fr.feed(iq)
        p = fr.dem.power
        lk.level_db = round(10 * math.log10(p), 1) if p > 1e-15 else None
        for b in bursts:
            out += lk.handle(b)
        out += lk.poll(fr.time, fr.lost)
        fr.lost.clear()
        late = time.time() - lk.t0 - fr.time
        if abs(late) > 1 and all(s.call is None for s in lk.slots.values()):      # lost samples: put the clock right between calls
            lk.t0 += late
        self._send_voice()
        return self._learn(out)

    def _send_voice(self) -> None:
        live = self.link.live
        one, two = (np.concatenate(live[n]) if live[n] else np.zeros(0, np.int16) for n in (1, 2))
        if not len(one) and not len(two):
            return
        n = max(len(one), len(two))
        if all(s.call is not None and s.clear for s in self.link.slots.values()) and abs(len(one) - len(two)) < RATE // 2:
            n = min(len(one), len(two))                                # both slots talk: keep them in step
        live[1][:], live[2][:] = [x for x in (one[n:],) if len(x)], [x for x in (two[n:],) if len(x)]
        one, two = one[:n], two[:n]
        if not n or not any(c.audio for c in self.clients.copy()):
            return
        mix = np.zeros(n, np.int32)
        mix[:len(one)] += one
        mix[:len(two)] += two
        pcm = {1: one, 2: two, 0: np.clip(mix, -32768, 32767)}
        frames = {k: _AUDIO.pack(ord("A"), RATE, 1) + v.astype("<i2").tobytes() for k, v in pcm.items() if len(v)}

        def send():
            for c in self.clients:
                f = frames.get(getattr(c, "slot", 0))
                if c.audio and f:
                    c.sound.append(f)
                    c.wake.set()
        try:
            self._loop.call_soon_threadsafe(send)
        except RuntimeError:                                           # the loop is closed: the server is going down
            pass

    # ------------------------------------------------------------ talking to the clients
    def extra_state(self) -> dict:
        with self.dsp_lock:
            lk, fr, b = self.link, self.framer, self.link.last
            locked = bool(self._running and fr is not None and fr.dem.locked and b is not None and b.sure and fr.time - b.t < LOCK_SECONDS)
            ber = lk.ber()
            sig = {"locked": locked, "level_db": lk.level_db if self._running else None, "mode": None, "cc": None, "offset_hz": None,
                   "deviation_hz": None, "mer_db": None, "ber": None, "inverted": False}
            if locked:
                sig.update(mode=lk.mode, cc=lk.cc if lk.cc >= 0 else None, offset_hz=round(b.offset), deviation_hz=round(b.dev),
                           mer_db=round(10 * math.log10(5 / max(b.evm ** 2, 1e-4)), 1), ber=None if ber is None else round(ber, 4), inverted=fr.pol < 0)
            return {"channel": {"freq_hz": self.channel_hz}, "signal": sig, "stats": dict(lk.stats), "site": lk.site, "activity": lk.activity,
                    "voice": {"available": self.vocoder.available, "reason": self.vocoder.reason},
                    "slots": [{"slot": s.n, "doing": s.doing if locked else "", "call": lk._public(s.call) if s.call else None}
                              for s in lk.slots.values()]}

    def backlog(self) -> list[dict]:
        saved = {"type": "recordings", "recordings": self.store.list(), **self.store.book()}
        with self.dsp_lock:
            lk = self.link
            return [saved, {"type": "history", "calls": list(lk.calls)[-300:], "events": [lk._public(e) for e in lk.events][-200:],
                     "active": [lk._public(s.call) for s in lk.slots.values() if s.call], "messages": [dict(m) for m in lk.messages][-200:]}]

    def status(self) -> dict:
        return {**super().status(), "channel_hz": self.channel_hz, "calls": len(self.link.calls)}

    async def command(self, client, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "channel":
            f = float(msg["freq_hz"])
            if f != self.channel_hz:
                await self.set_hardware(center_hz=f + HW_OFFSET)
        elif kind == "listen":
            if msg.get("slot") not in (0, 1, 2):
                raise ValueError("slot must be 1, 2 or 0 (both)")
            client.slot = int(msg["slot"])
            client.sound.clear()
        elif kind == "clear":
            with self.dsp_lock:
                for q in (self.link.calls, self.link.events, self.link.messages):
                    q.clear()
                self.link._recent.clear()
            self.push({"type": "cleared"})
        else:
            await super().command(client, msg)

    # ------------------------------------------------------------ http
    def routes(self, app: web.Application) -> None:
        def table(name):
            async def get(request: web.Request) -> web.Response:
                with self.dsp_lock:
                    rows = [self.link._public(r) for r in getattr(self.link, name)]
                if request.query.get("format") != "csv":
                    return web.json_response({name: rows})
                f = io.StringIO()
                w = csv.writer(f)
                w.writerow(_CSV[name])
                for r in rows:
                    r = {**r, "gps": "{lat} {lon}".format(**r["gps"]) if r.get("gps") else ""}
                    w.writerow([_utc(r[k]) if k in ("t", "t_last", "t_start", "t_end") and r[k]
                                else _cell(r.get(k)) for k in _CSV[name]])
                return web.Response(text=f.getvalue(), content_type="text/csv",
                                    headers={"Content-Disposition": f'attachment; filename="dmr-{name}.csv"'})
            return get
        for name in _CSV:
            app.router.add_get(f"/api/{name}", table(name))
        app.router.add_get("/api/recordings", self._api_recordings)
        app.router.add_get("/api/recordings/{id}.wav", self._api_wav)
        app.router.add_post("/api/recordings/delete", self._api_delete_all)
        app.router.add_post("/api/recordings/settings", self._api_settings)
        app.router.add_post("/api/recordings/{id}", self._api_mark)
        app.router.add_post("/api/recordings/{id}/transcribe", self._api_transcribe)
        app.router.add_delete("/api/recordings/{id}", self._api_delete)
        app.router.add_post("/api/names", self._api_name)

    # ---- recordings
    async def _api_recordings(self, request):
        if request.query.get("format") == "csv":
            f = io.StringIO()
            w = csv.writer(f)
            w.writerow(_CSV_RECORDINGS)
            for r in self.store.list():
                w.writerow([_utc(r[k]) if k == "t_start" else _cell(r.get(k)) for k in _CSV_RECORDINGS])
            return web.Response(text=f.getvalue(), content_type="text/csv", headers={"Content-Disposition": 'attachment; filename="dmr-recordings.csv"'})
        return web.json_response({"recordings": self.store.list(), **self.store.book()})

    async def _api_wav(self, request):
        rid = request.match_info["id"]
        p = self.store.path(rid)
        if p is None:
            return web.json_response({"error": "no such recording"}, status=404)
        headers = {"Content-Type": "audio/wav", "Cache-Control": "private, max-age=3600"}
        if request.query.get("download"):
            r = next((r for r in self.store.list() if r["id"] == rid), {})
            name = ["DMR", time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(r.get("t_start", 0))), f"S{int(r.get('slot') or 0)}"]
            name += [f"{k}{int(r[f])}" for k, f in (("to", "dst"), ("from", "src")) if r.get(f) is not None]
            headers["Content-Disposition"] = f'attachment; filename="{"_".join(name)}.wav"'
        return web.FileResponse(p, headers=headers)

    async def _changes(self, request) -> dict:
        """The body of a request that changes something (the server refuses those of other sites)."""
        try:
            d = await request.json() if request.can_read_body else {}
            if not isinstance(d, dict):
                raise ValueError
        except ValueError:
            raise web.HTTPBadRequest(text='{"error": "JSON object expected"}', content_type="application/json")
        return d

    async def _api_mark(self, request):
        d = await self._changes(request)
        flags = {k: d[k] for k in ("kept", "heard") if k in d}
        if not flags or not all(isinstance(v, bool) for v in flags.values()):
            return web.json_response({"error": "kept or heard must be true or false"}, status=400)
        rec = self.store.mark(request.match_info["id"], **flags)
        return web.json_response(rec or {"error": "no such recording"}, status=200 if rec else 404)

    async def _api_transcribe(self, request):
        if self.store.transcribe is None:
            return web.json_response({"error": "there is no speech recognition in this setup"}, status=503)
        ok = await asyncio.get_running_loop().run_in_executor(None, self.store.retry, request.match_info["id"])
        return web.json_response({"queued": int(ok)}, status=200 if ok else 404)

    async def _api_delete(self, request):
        ok = self.store.delete(request.match_info["id"])
        return web.json_response({"deleted": int(ok)}, status=200 if ok else 404)

    async def _api_delete_all(self, request):
        kept_too = (await self._changes(request)).get("kept") is True
        n = await asyncio.get_running_loop().run_in_executor(None, self.store.delete_all, kept_too)
        return web.json_response({"deleted": n})

    async def _api_settings(self, request):
        d = await self._changes(request)
        try:
            await asyncio.get_running_loop().run_in_executor(None, lambda: self.store.set(d.get("record"), d.get("minutes")))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(self.store.book())

    async def _api_name(self, request):
        d = await self._changes(request)
        try:
            self.store.name(d.get("key"), d.get("name"))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(self.store.book())

    def demo_install(self, device) -> None:
        from .synth import DmrDemo
        device.extra_signals.append(DmrDemo().render)
