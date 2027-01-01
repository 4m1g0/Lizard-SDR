"""Radiosonde app: weather balloons between 400.15 and 406 MHz, several at once, on a map.

On top of the protocol of ``DecoderApp`` (WebSocket ``/sonde/ws``):

Server -> client JSON
  ``state`` + {auto, manual_hz, sections, home {lat, lon, alt}|null, channels [{freq, type, serial, manual, snr_db, width}],
             carriers [{freq, width, snr_db}], floor_db, totals {frames, sondes}}
  ``sondes``  {sondes: [summary]}  every second while there are any (``tracker.Sonde.summary``)
  ``track``   {serial, points: [[t, lat, lon, alt, speed, course, climb, temp, humidity, pressure]]}  once per sonde after connecting
  ``frame``   one decoded frame: {id, rx (epoch s), type, subtype, serial, frame, t, lat, lon, alt, ..., freq, level_db, ecc, point|null}
  ``cleared``
  ``others``  {sondes: [...]}  what others receive, from SondeHub, when it changes (``sondehub.targets``); ``state`` + {hub, history_error}
  ``hub_flight`` {serial, id | null}  to the client that asked: the flight is in the history under that number
Client -> server JSON
  ``section`` {name: lower|middle|upper}, ``manual`` {freq_hz | null}, ``auto`` {enabled}, ``home`` {lat, lon, alt} (null = none), ``clear``
  ``hub`` {show?, upload?, callsign?, share_position?, radius_km?}, ``hub_refresh``, ``hub_flight`` {serial}
HTTP: ``api/sondes``, ``api/track/<serial>.csv | .gpx | .kml``; the flights kept on disk: ``api/flights``, ``api/flights/<id>``,
``api/flights/<id>.csv | .gpx | .kml``, ``DELETE api/flights/<id>``.  Nothing is sent to any service unless the user switches SondeHub on.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import math
import re
import threading
import time
from pathlib import Path

from aiohttp import web

from ...keep import data_dir
from ..decoder import DecoderApp
from .geo import look
from .history import History
from .receiver import BAND, Receiver
from .sondehub import SondeHub
from .tracker import FIELDS, Sonde, Tracker, tidy, to_csv, to_gpx, to_kml

log = logging.getLogger("websdr.sonde")

# Centres end in x5 kHz: sondes sit on multiples of 10 kHz, so the DC spike of the receiver falls between two of them.
SECTIONS = {"lower": 401.225e6, "middle": 403.025e6, "upper": 404.925e6}
MAX_LOG = 200
EXPORTS = {"csv": (to_csv, "text/csv"), "gpx": (to_gpx, "application/gpx+xml"), "kml": (to_kml, "application/vnd.google-earth.kml+xml")}
GRAPH_POINTS = 6000                 # of a past flight, for the page; the files have them all
BURST_DROP = 300                    # m below the highest point: then that one was a burst


def download(s: Sonde, ext: str) -> web.Response:
    fn, mime = EXPORTS[ext]
    name = f"sonde_{re.sub(r'[^A-Za-z0-9.-]+', '_', s.serial)[:40]}.{ext}"       # serials come off the air and from the network
    return web.Response(text=fn(s), content_type=mime, charset="utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})


def past_sonde(f: dict, points: list) -> Sonde:
    """A flight of the history as the exports take it."""
    s = Sonde(f["serial"], f["heard"])
    s.track, s.info = points, {"subtype": f["subtype"] or f["type"] or ""}
    top = max(points, key=lambda p: p[3], default=None)
    if top and top[3] - points[-1][3] > BURST_DROP:
        s.burst = tidy(dict(zip(FIELDS, top[:4])))
    return s


def flight_info(f: dict, home) -> dict:
    d = {k: f[k] for k in ("id", "serial", "type", "subtype", "freq", "heard", "first", "last", "max_alt", "lat", "lon", "alt", "samples")}
    d["mine"] = bool(f["mine"])
    if home and d["lat"] is not None:
        km, bearing, _, _ = look(home, d["lat"], d["lon"], d["alt"])
        d.update(distance_km=round(km, 1), bearing=round(bearing))
    return d


class SondeApp(DecoderApp):
    id = "sonde"
    title = "Radiosondes"
    icon = "🎈"
    description = "Weather balloons (RS41, DFM, M10, M20, iMet-4) at 400-406 MHz: position, profile and landing estimate"
    static_dir = Path(__file__).parent / "static"
    default_center_hz = SECTIONS["middle"]
    sample_rate = 2_400_000
    lower_rates = (1_024_000, 1_920_000)     # they see less of each section
    need_hz = 2_100_000

    def __init__(self, manager, **opts) -> None:
        super().__init__(manager, **opts)
        self.need_hz = min(self.need_hz, 0.875 * self.sample_rate)
        self.rx: Receiver | None = None
        self.auto = True
        self.manual: float | None = None
        self.tracker = Tracker()
        self.lock = threading.Lock()                           # tracker and log: short sections only
        self.log: collections.deque = collections.deque(maxlen=MAX_LOG)
        self.demo = self.opts.get("demo", True)
        # One history and one exchange with SondeHub for the app and its clones: they travel in the options.
        if "history" not in self.opts:
            self.opts["history"] = History(lambda demo=self.demo: data_dir("sonde", demo))
        self.history: History = self.opts["history"]
        if "hub" not in self.opts:
            self.opts["hub"] = SondeHub(self.demo, self.history, self.opts.get("sondehub_url"))
        self.hub: SondeHub = self.opts["hub"]
        self.hub.attach(self)
        self._tasks: set = set()
        self._calib: dict = {}
        self._count = 0
        self._sent = 0.0

    # ------------------------------------------------------------ capture thread
    def configure(self, center_hz: float, fs: float) -> None:
        self.rx = Receiver(center_hz, fs, self._calib, self.auto, self.manual)

    def process(self, iq) -> list[dict]:
        found = self.rx.process(iq)
        now = time.time()
        out, listing = [], None
        # Synthetic signals are never sent anywhere, and only a demonstration (whose history is a temporary folder) keeps them.
        off_air = getattr(self.device, "kind", None) not in (None, "synthetic")
        with self.lock:
            for m in found:
                r = self.tracker.update(m, now)
                if r is None:
                    continue
                self._count += 1
                msg = {"type": "frame", "id": self._count, "rx": round(now, 2), "kind": m["type"],
                       **tidy({k: v for k, v in m.items() if k != "type"})}
                self.log.append(msg)
                p = r[1]
                if p and (off_air or self.demo):
                    self.history.add(m["serial"], m["type"], r[0].info.get("subtype"), m.get("freq"), p, m.get("frame"), now)
                out.append({**msg, "point": p and [None if v is None else round(v, 5) for v in p]})
            if self.tracker.sondes and time.monotonic() - self._sent >= 1.0:
                self._sent = time.monotonic()
                listing = self.tracker.listing(now)
                out.append({"type": "sondes", "sondes": listing})
        if listing and self.hub.received(listing, off_air and not self.demo) and self._loop is not None:
            self._loop.call_soon_threadsafe(self.hub.wake)
        return out

    # ------------------------------------------------------------ protocol
    def extra_state(self) -> dict:
        rx, h = self.rx, self.tracker.home
        live = rx is not None and self._running
        return {"auto": self.auto, "manual_hz": self.manual, "sections": SECTIONS, "band": BAND,
                "home": None if h is None else {"lat": h[0], "lon": h[1], "alt": h[2]},
                "channels": [c.info() for c in list(rx.channels)] if live else [],
                "carriers": [{"freq": round(c["freq"]), "width": round(c["width"]), "snr_db": round(float(c["snr_db"]), 1)} for c in rx.carriers]
                if live else [],
                "floor_db": round(rx.finder.floor_db, 1) if live else None,
                "totals": {"frames": self._count, "sondes": len(self.tracker.sondes)},
                "hub": self.hub.state(), "history_error": self.history.error}

    def backlog(self) -> list[dict]:
        others = {"type": "others", "sondes": self.hub.listing()}
        if self._loop is not None:
            self._loop.call_soon(self.hub.wake)                  # once this client counts as looking
        with self.lock:
            out = [{"type": "track", "serial": s.serial, "points": s.points()} for s in self.tracker.sondes.values()]
            return out + [{**m, "old": True} for m in self.log] + [{"type": "sondes", "sondes": self.tracker.listing(time.time())}, others]

    async def shutdown(self) -> None:
        await super().shutdown()
        await self.hub.close()
        await asyncio.get_running_loop().run_in_executor(None, self.history.flush)

    async def command(self, client, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "section":
            if msg.get("name") not in SECTIONS:
                raise ValueError(f"section must be one of {', '.join(SECTIONS)}")
            self.manual = None
            await self.set_hardware(center_hz=SECTIONS[msg["name"]])
        elif kind == "manual":
            await self._set_manual(msg.get("freq_hz"))
        elif kind == "auto":
            self.auto = bool(msg.get("enabled"))
            with self.dsp_lock:
                if self.rx:
                    self.rx.set_auto(self.auto)
        elif kind == "home":
            home = None
            if msg.get("lat") is not None and msg.get("lon") is not None:
                home = float(msg["lat"]), float(msg["lon"]), float(msg.get("alt") or 0)
                if not (all(map(math.isfinite, home)) and abs(home[0]) <= 90 and abs(home[1]) <= 180 and -500 <= home[2] <= 9000):
                    raise ValueError("position out of range")
            with self.lock:
                self.tracker.home = home
        elif kind == "clear":
            with self.lock:
                self.tracker.sondes.clear()
                self.log.clear()
                self._count = 0
            self.push({"type": "cleared"})
        elif kind == "hub":
            self.hub.set(**{k: v for k, v in msg.items() if k != "type"})
            self.hub.wake()
            self.hub._tell()
        elif kind == "hub_refresh":
            self.hub.refresh()
            self.hub.wake()
        elif kind == "hub_flight":
            task = asyncio.ensure_future(self._hub_flight(client, str(msg.get("serial"))))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        else:
            await super().command(client, msg)
            return
        self.broadcast_state()

    async def _hub_flight(self, client, serial: str) -> None:
        try:
            fid = await self.hub.flight(serial)
        except Exception as e:                                   # shown, whatever the service answered
            log.warning("sondehub flight: %s", type(e).__name__)
            fid = None
        client.send({"type": "hub_flight", "serial": serial, "id": fid})

    async def _set_manual(self, freq) -> None:
        if freq is not None:
            freq = float(freq)
            if not 1e6 <= freq <= 6e9:
                raise ValueError("frequency out of range")
        self.manual = freq
        if freq is not None and not (self.rx and self.rx.inside(freq) and self._running):
            near = min(SECTIONS.values(), key=lambda c: abs(c - freq))
            await self.set_hardware(center_hz=near if abs(near - freq) < min(1.1e6, 0.45 * self.sample_rate) else freq + 105e3)      # not on the DC spike
        else:
            with self.dsp_lock:
                if self.rx:
                    self.rx.set_manual(freq)

    # ------------------------------------------------------------ http
    def routes(self, app: web.Application) -> None:
        async def sondes(_request):
            with self.lock:
                return web.json_response({"home": self.tracker.home, "sondes": self.tracker.listing(time.time())})

        async def track(request):
            with self.lock:
                s = self.tracker.sondes.get(request.match_info["serial"])
                if s is None:
                    raise web.HTTPNotFound(text="unknown sonde")
                return download(s, request.match_info["ext"])

        async def disk(fn, *args):
            return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

        async def flights(_request):
            found = await disk(self.history.flights)
            return web.json_response({"flights": [flight_info(f, self.tracker.home) for f in found], "error": self.history.error})

        async def find(request):
            digits = request.match_info["id"]
            got = await disk(self.history.flight, int(digits)) if len(digits) <= 12 else None
            if got is None:
                raise web.HTTPNotFound(text="unknown flight")
            return got

        async def flight(request):
            f, points = await find(request)
            s = past_sonde(f, points)
            step = len(points) // GRAPH_POINTS + 1
            shown = [p for i, p in enumerate(points) if i % step == 0 or i == len(points) - 1]
            s.track = shown
            return web.json_response({"flight": flight_info(f, self.tracker.home), "points": s.points(), "burst": s.burst})

        async def flight_file(request):
            return download(past_sonde(*await find(request)), request.match_info["ext"])

        async def delete(request):
            digits = request.match_info["id"]
            if not (len(digits) <= 12 and await disk(self.history.delete, int(digits))):
                raise web.HTTPNotFound(text="unknown flight")
            return web.json_response({"ok": True})
        app.router.add_get("/api/sondes", sondes)
        app.router.add_get(r"/api/track/{serial:[A-Za-z0-9.\-]+}.{ext:csv|gpx|kml}", track)
        app.router.add_get("/api/flights", flights)
        app.router.add_get(r"/api/flights/{id:[0-9]+}", flight)
        app.router.add_get(r"/api/flights/{id:[0-9]+}.{ext:csv|gpx|kml}", flight_file)
        app.router.add_delete(r"/api/flights/{id:[0-9]+}", delete)

    def status(self) -> dict:
        return {**super().status(), "sondes": len(self.tracker.sondes), "frames": self._count}

    def demo_install(self, device) -> None:
        from .synth import SondeDemo
        device.extra_signals.append(SondeDemo().render)
