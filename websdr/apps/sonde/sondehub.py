"""Optional exchange with https://sondehub.org: the sondes others receive, the whole flight of one, and sharing what is received here.

Requests, limits, intervals, back-off and validation are those of ``SondeHub.kt`` of Lizard SDR for Android.  Both ways are off until they are
switched on.  One object serves the app and its clones; its network is a task of the event loop that only exists while there is something to do.
Nothing is logged that holds the callsign or a position.
"""
from __future__ import annotations

import asyncio
import collections
import gzip
import json
import logging
import math
import threading
import time
import zlib
from datetime import datetime, timezone
from email.utils import formatdate
from urllib.parse import quote

import aiohttp
from yarl import URL

from ... import __version__
from ...keep import Keep, config_file

log = logging.getLogger("websdr.sonde.sondehub")

API = "https://api.v2.sondehub.org"
SOFTWARE = "LizardSDR"              # SondeHub has to admit this name first, as for the Android version
POLL = 120.0                        # the service asks not to be polled
POLL_MAX = 1800.0
REFRESH = 30.0
BATCH = 15.0
TRIES = 4                           # of a batch, then it is dropped
UNKNOWN = 3600.0                    # after SondeHub says that it does not take readings of this application
QUEUE = 2000
HOUR = 3600.0
MAX_SAMPLES = 5000
MAX_REPLY = 40_000_000
GPS_LEAP = 18                       # GPS time is ahead of UTC
TIMEOUT = 15.0
MAX_TARGETS = 500
RADII = (100, 300, 600, 1000)
PREFIXED = ("DFM", "M10", "M20")    # our decoder puts the model before the number of the label
DEFAULTS = {"show": False, "upload": False, "callsign": "", "share_position": False, "radius_km": 300}

NO_POSITION = "Set your position to see the sondes of SondeHub around you."
NO_NETWORK = "SondeHub cannot be reached. Check the internet connection."
BAD_REPLY = "SondeHub sent something that could not be read."
UNKNOWN_SOFTWARE = "SondeHub does not accept readings from this app yet, so nothing is being published."


def problem(code: int) -> str:
    return NO_NETWORK if code <= 0 else f"SondeHub did not answer well (code {code})."


def number(v) -> float | None:
    """What the network calls a number: also one written as text; None if missing, not one or not finite."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        v = float(v)
    except (ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def text(v, limit: int = 60) -> str | None:
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    return "".join(c for c in str(v)[:limit * 2] if c.isprintable()).strip()[:limit] or None


def local_serial(type_: str, serial: str) -> str:
    return f"{type_}-{serial}" if type_ in PREFIXED and not serial.startswith(type_ + "-") else serial


def remote_serial(serial: str) -> str:
    return next((serial[len(p) + 1:] for p in PREFIXED if serial.startswith(p + "-")), serial)


def coarse(v: float) -> str:
    """Half a degree of a grid, not the receiver's place."""
    return f"{math.floor(v * 2 + 0.5) / 2:.1f}"


def _kind(h: dict) -> str | None:
    t = text(h.get("type"), 20)
    return "iMet" if t and t.startswith("iMet") else t


def _time(h: dict) -> float | None:
    try:
        d = datetime.fromisoformat(h["datetime"].replace("Z", "+00:00"))
        t = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (KeyError, AttributeError, ValueError, OverflowError):
        return None
    return t - GPS_LEAP if h.get("ref_datetime") == "GPS" else t


def _position(h: dict) -> tuple[float, float] | None:
    lat, lon = number(h.get("lat")), number(h.get("lon"))
    return None if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180 else (lat, lon)


def _distance(a, b) -> float:
    p, l = math.radians(b[0] - a[0]) / 2, math.radians(b[1] - a[1]) / 2
    h = math.sin(p) ** 2 + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(l) ** 2
    return 2 * 6371 * math.asin(math.sqrt(min(1.0, h)))


def _bearing(a, b) -> float:
    p, q, l = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    return (math.degrees(math.atan2(math.sin(l) * math.cos(q), math.cos(p) * math.sin(q) - math.sin(p) * math.cos(q) * math.cos(l))) + 360) % 360


def targets(reply: dict, here, radius_km: int, heard: set, now: float) -> list[dict]:
    """The sondes of a reply of ``/sondes``, as our summaries name things, nearest first."""
    out: dict[str, dict] = {}
    for key, h in reply.items():
        if not isinstance(h, dict):
            continue
        type_, pos, t = _kind(h), _position(h), _time(h)
        serial = text(h.get("serial"), 40) or text(key, 40)
        if not type_ or not serial or pos is None or t is None:
            continue
        serial = local_serial(type_, serial)
        distance = _distance(here, pos)
        if serial in heard or serial in out or now - t > HOUR or distance > radius_km:
            continue
        j = {"serial": serial, "type": type_, "subtype": text(h.get("subtype"), 20) or type_, "hub": True, "lat": pos[0], "lon": pos[1], "t": t,
             "age": max(0.0, round(now - t, 1)), "distance_km": round(distance, 1), "bearing": round(_bearing(here, pos))}
        f = number(h.get("frequency"))
        f = number(h.get("tx_frequency")) if f is None else f
        if f is not None:
            j["freq"] = round(f * 1e6)
        for src, dst in (("alt", "alt"), ("vel_v", "climb"), ("vel_h", "speed"), ("heading", "course"), ("temp", "temp"), ("humidity", "humidity"),
                         ("pressure", "pressure"), ("batt", "battery"), ("sats", "sats"), ("frame", "frame")):
            if (v := number(h.get(src))) is not None:
                j[dst] = v
        if who := text(h.get("uploader_callsign"), 40):
            j["uploader"] = who
        out[serial] = j
    return sorted(out.values(), key=lambda j: j["distance_km"])[:MAX_TARGETS]


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t % 1 * 1000):03d}000Z"


def payload(m: dict, cfg: dict, home, now: float, sent: dict) -> dict | None:
    """What SondeHub is told of one sonde (a summary of the tracker), or None if it must not be told."""
    serial, t = text(m.get("serial"), 40), number(m.get("t"))
    if not serial or t is None or t <= sent.get(serial, -math.inf):        # the list has also what was said before
        return None
    if m.get("encrypted") or m.get("ecc") == -1:
        return None
    if abs(t - now) > 86_400 or (number(m.get("age")) or 0) > 60:
        return None
    sats = number(m.get("sats"))
    if sats is not None and sats < 4:
        return None
    pos, alt = _position(m), number(m.get("alt"))
    # iMet is left out: it has no serial number, and ours is not the one SondeHub makes for them.
    type_, maker = m.get("type"), {"RS41": "Vaisala", "DFM": "Graw", "M10": "Meteomodem", "M20": "Meteomodem"}.get(m.get("type"))
    if pos is None or alt is None or maker is None:
        return None
    num_ = remote_serial(serial)
    if type_ == "DFM" and not (len(num_) >= 5 and num_.isascii() and num_.isdigit()):
        return None
    frame = number(m.get("frame")) if type_ == "RS41" else t
    if frame is None:
        return None
    j = {"software_name": SOFTWARE, "software_version": __version__, "uploader_callsign": cfg["callsign"], "time_received": iso(now),
         "manufacturer": maker, "type": type_, "serial": num_, "frame": int(frame), "datetime": iso(t), "lat": pos[0], "lon": pos[1], "alt": alt,
         "ref_datetime": "UTC"}
    sub = text(m.get("subtype"), 20)
    if type_ == "RS41" and sub and sub.startswith("RS41-"):
        j["subtype"] = sub
    elif type_ == "DFM" and sub == "PS-15":
        j["type"] = j["subtype"] = sub
    elif type_ == "DFM" and sub and sub != "DFM":
        j["subtype"] = sub.replace("-", "")
    for src, dst in (("climb", "vel_v"), ("speed", "vel_h"), ("course", "heading"), ("temp", "temp"), ("humidity", "humidity"), ("pressure", "pressure"),
                     ("battery", "batt"), ("snr_db", "snr")):
        v = number(m.get(src))
        if v is not None and (v >= 0 or dst not in ("humidity", "pressure")):
            j[dst] = v
    if sats is not None:
        j["sats"] = int(sats)
    if (f := number(m.get("freq"))) is not None and f > 0:
        j["frequency"] = f / 1e6
    if (f := number(m.get("tx_freq"))) is not None:
        j["tx_frequency"] = f / 1e6
    if (v := number(m.get("burst_timer"))) is not None:
        j["burst_timer"] = int(v)
    if x := text(m.get("xdata"), 500):
        j["xdata"] = x
    # The height of the receiver is not sent: 0, as other stations without one.
    if cfg["share_position"] and home:
        j["uploader_position"] = [home[0], home[1], 0]
    sent[serial] = t
    return j


def thin(all_: list) -> list:
    """At most MAX_SAMPLES of ``[(point, frame)]``, evenly, with the last and the highest."""
    if len(all_) <= MAX_SAMPLES:
        return all_
    step = (len(all_) + MAX_SAMPLES - 3) // (MAX_SAMPLES - 2)
    top = max(range(len(all_)), key=lambda i: -1e9 if all_[i][0][3] is None else all_[i][0][3])
    return [s for i, s in enumerate(all_) if i % step == 0 or i == len(all_) - 1 or i == top]


class SondeHub:
    def __init__(self, demo: bool, history, url: str | None = None, keep: Keep | None = None, clock=time.monotonic, tick: float = 0.5) -> None:
        self.url = (url or API).rstrip("/")
        self.blocked = demo and self.url == API             # a demonstration never connects to the internet
        self.history, self.clock, self.tick = history, clock, tick
        self.keep = keep or Keep(config_file("sondehub", demo), DEFAULTS)
        self.apps: list = []                                # the app and its clones: who looks, where the receiver is, what is heard
        self._lock = threading.Lock()                       # of what follows; the capture threads use it too, never over anything slow
        self.others: list[dict] = []
        self.fetched: float | None = None                   # wall time
        self.uploaded, self.busy, self.error = 0, False, None
        self._asked: float | None = None
        self._interval, self._forced = POLL, False
        self._queue: collections.deque = collections.deque(maxlen=QUEUE)
        self._sent: dict[str, float] = {}                   # serial -> the sonde's time of the last reading queued
        self._batch: list = []                              # being uploaded, or to be tried again
        self._tries = 0
        self._due: float | None = None
        self._unknown: float | None = None                  # when SondeHub last refused the application
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    # ------------------------------------------------------------ the apps
    def attach(self, app) -> None:
        self.apps.append(app)
        self._closed = False

    def _watched(self) -> bool:
        return any(a.clients for a in self.apps)

    def _home(self):
        return next((a.tracker.home for a in self.apps if a.tracker.home), None)

    def heard(self) -> set:
        out = set()
        for a in self.apps:
            with a.lock:
                out.update(a.tracker.sondes)
        return out

    def _tell(self, state: bool = True) -> None:
        """The list of the others changed (and maybe the state); in the event loop."""
        msg = {"type": "others", "sondes": self.listing()}
        for a in self.apps:
            a.push(msg)
            if state:
                a.broadcast_state()

    # ------------------------------------------------------------ settings and state
    @property
    def settings(self) -> dict:
        return self.keep.get()

    def set(self, **change) -> None:
        """Checked changes of the settings; ValueError for a bad one."""
        old = self.settings
        new = dict(old)
        for k, v in change.items():
            if k in ("show", "upload", "share_position") and isinstance(v, bool):
                new[k] = v
            elif k == "callsign" and isinstance(v, str):
                new[k] = "".join(c for c in v[:200] if c.isprintable()).strip()[:40]
            elif k == "radius_km" and number(v) is not None:
                new[k] = int(min(2000, max(1, number(v))))
            else:
                raise ValueError(f"bad SondeHub setting {k!r}")
        if not new["callsign"]:
            new["upload"] = False                           # nothing is sent without a name
        self.keep.update(**new)
        with self._lock:
            self.error, self._unknown = None, None
            if not new["show"] or new["radius_km"] != old["radius_km"]:
                self.others = []
            if not new["show"]:
                self.fetched = None
            if new["radius_km"] != old["radius_km"]:
                self._forced = True
            if not new["upload"]:
                self._queue.clear()
                self._sent.clear()
                self._batch, self._due = [], None

    def refresh(self) -> None:
        """Asks now, if the last time was long enough ago."""
        with self._lock:
            self._forced = True

    def state(self) -> dict:
        s = self.settings
        with self._lock:
            return {**s, "uploaded": self.uploaded, "busy": self.busy, "error": self.error, "fetched": self.fetched, "count": len(self.others),
                    "blocked": self.blocked}

    def listing(self) -> list[dict]:
        """The others as they are now: not what is heard here, not what is older than an hour."""
        if not self.settings["show"]:
            return []
        heard, now = self.heard(), time.time()
        with self._lock:
            return [{**j, "age": round(max(0.0, now - j["t"]), 1)} for j in self.others if j["serial"] not in heard and now - j["t"] <= HOUR]

    # ------------------------------------------------------------ what this station receives (capture thread)
    def received(self, listing: list[dict], genuine: bool) -> bool:
        """The summaries of the tracker, about once a second.  ``genuine``: off the air, not synthetic; nothing else is ever sent.
        True if something was queued."""
        s = self.settings
        if self.others:                                     # drop from the map of the others what is now heard here
            mine = {m.get("serial") for m in listing}
            with self._lock:
                self.others = [j for j in self.others if j["serial"] not in mine]
        if not genuine or self.blocked or not s["upload"] or not s["callsign"]:
            return False
        now, home = time.time(), self._home()
        with self._lock:
            if self._unknown is not None and self.clock() - self._unknown < UNKNOWN:
                return False                                # no use in insisting
            queued = False
            for m in listing:
                if p := payload(m, s, home, now, self._sent):
                    self._queue.append(p)
                    queued = True
            if self._queue and self._due is None:
                self._due = self.clock() + BATCH
            return queued

    # ------------------------------------------------------------ the task
    def _idle(self) -> bool:
        with self._lock:
            waiting = bool(self._queue or self._batch)
        return self.blocked or not waiting and not (self._watched() and self.settings["show"])

    def wake(self) -> None:
        """In the event loop: something may have to be asked or sent."""
        if self._closed:
            return
        if self._task is None or self._task.done():
            if self._idle():
                return
            self._wake = asyncio.Event()
            self._task = asyncio.ensure_future(self._run())
        self._wake.set()

    async def _run(self) -> None:
        while not self._idle():
            self._wake.clear()
            for step in (self._poll, self._upload):
                try:
                    await step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:                      # the type only: a message may hold the address with the area
                    log.warning("sondehub: %s", type(e).__name__)
                    self.error, self.busy = BAD_REPLY, False
                    self._tell()
            try:
                await asyncio.wait_for(self._wake.wait(), self.tick)
            except asyncio.TimeoutError:
                pass

    async def close(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def _request(self, method: str, path: str, headers: dict, body: bytes | None = None) -> tuple[int, str]:
        """(status, text); status 0 if there was no answer."""
        if self.blocked:
            return 0, ""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=TIMEOUT, sock_read=TIMEOUT))
        try:
            async with self._session.request(method, URL(self.url + path, encoded=True), data=body,
                                             headers={"User-Agent": f"{SOFTWARE}-{__version__}", **headers}) as r:
                data = bytearray()
                async for part in r.content.iter_chunked(65_536):
                    data += part
                    if len(data) > MAX_REPLY:
                        raise ValueError("reply too long")
                status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            log.info("sondehub %s: %s", method, type(e).__name__)
            return 0, ""
        if data[:2] == b"\x1f\x8b":                          # a stored file may be gzip without saying so
            z = zlib.decompressobj(31)
            data = z.decompress(bytes(data), MAX_REPLY + 1)
            if len(data) > MAX_REPLY:
                raise ValueError("reply too long")
        return status, data.decode("utf-8", "replace")

    async def _poll(self) -> None:
        s = self.settings
        with self._lock:
            now = self.clock()
            since = None if self._asked is None else now - self._asked
            # A refresh may come sooner than the next turn, but never sooner than it is allowed, nor while the service says to wait.
            wanted = since is None or since >= self._interval or self._forced and since >= REFRESH and self._interval == POLL
            self._forced = False
        if not s["show"] or not self._watched() or not wanted:
            return
        here = self._home()
        if here is None:
            if self.error != NO_POSITION:
                self.error = NO_POSITION
                self._tell()
            return
        self._asked, self.busy = self.clock(), True
        try:
            # Half a degree may move the centre some 40 km, so more is asked for and cut here.
            status, body = await self._request("GET", f"/sondes?last=3600&lat={coarse(here[0])}&lon={coarse(here[1])}"
                                                      f"&distance={(s['radius_km'] + 40) * 1000}", {})
            if status != 200:
                if status == 429 or status >= 500 or status <= 0:
                    self._interval = min(self._interval * 2, POLL_MAX)
                self.error = problem(status)
                return
            reply = json.loads(body)
            if not isinstance(reply, dict):
                raise ValueError("object expected")
            found = targets(reply, here, s["radius_km"], self.heard(), time.time())
            self._interval = POLL
            now_s = self.settings
            if now_s["show"] and now_s["radius_km"] == s["radius_km"]:
                with self._lock:
                    self.others, self.fetched, self.error = found, time.time(), None
        finally:
            self.busy = False
            self._tell()

    async def _upload(self) -> None:
        with self._lock:
            if self._due is None or self.clock() < self._due:
                return
            if not self._batch:
                self._batch = list(self._queue)
                self._queue.clear()
                self._tries = 0
            send = self._batch
        body = gzip.compress(json.dumps(send, allow_nan=False).encode())
        status, reply = await self._request("PUT", "/sondes/telemetry",
                                            {"Content-Type": "application/json", "Content-Encoding": "gzip", "Date": formatdate(usegmt=True)}, body)
        with self._lock:
            if self._batch is not send:
                return                                      # switched off meanwhile
            again = False
            if status == 429 or status >= 500 or status <= 0:
                self._tries += 1
                again = self._tries < TRIES
            if not again:
                self._batch = []
            self._due = None if not self._batch and not self._queue else self.clock() + BATCH
            # 202: taken in part; the reply says which readings were not and why.
            refused = None
            if status == 202:
                try:
                    refused = json.loads(reply)["errors"]
                    refused = refused if isinstance(refused, list) else None
                except (ValueError, KeyError, TypeError):
                    pass
            if status == 200:
                self.uploaded += len(send)
            elif status == 202:
                self.uploaded += max(0, len(send) - (len(send) if refused is None else len(refused)))
            if status == 202 and "software is unknown" in reply:
                self._unknown = self.clock()
                self._queue.clear()
                self._due = None
                self.error = UNKNOWN_SOFTWARE
            elif status == 200 or status == 202 and refused == []:
                self.error = None
            elif status == 202:
                first = refused[0] if refused and isinstance(refused[0], dict) else {}
                self.error = f"SondeHub did not accept some readings: {text(first.get('error_message'), 200) or ''}"
            else:
                self.error = problem(status)
        self._tell()

    # ------------------------------------------------------------ a whole flight
    async def flight(self, serial: str) -> int | None:
        """Downloads the whole flight of one of the others into the history; its number there, or None."""
        with self._lock:
            known = any(j["serial"] == serial for j in self.others)
        number_ = remote_serial(serial)
        if not known or not number_.strip("."):             # only what the list offers; "." and ".." would move in the address
            return None
        status, body = await self._request("GET", "/sonde/" + quote(number_, safe=""), {})
        if status != 200:
            self.error = problem(status)
            self._tell()
            return None
        try:
            history = json.loads(body)
            if not isinstance(history, list):
                raise ValueError("list expected")
        except (ValueError, RecursionError):
            self.error = BAD_REPLY
            self._tell()
            return None
        type_, freq, by_time = "", None, {}                  # several stations heard the same second
        for h in history:
            if not isinstance(h, dict) or (t := _time(h)) is None or not 0 < t < 4e9:
                continue
            type_ = _kind(h) or type_
            if (f := number(h.get("frequency"))) is not None:
                freq = f * 1e6
            pos, alt = _position(h), number(h.get("alt"))
            if pos is None or alt is None:
                continue
            frame = number(h.get("frame"))
            point = [t, *pos, alt] + [number(h.get(k)) for k in ("vel_h", "heading", "vel_v", "temp", "humidity", "pressure")]
            by_time[int(t)] = (point, None if frame is None or abs(frame) > 1e12 else int(frame))
        if not by_time:
            return None
        samples = thin([by_time[k] for k in sorted(by_time)])
        return await asyncio.get_running_loop().run_in_executor(None, self.history.downloaded, serial, type_, freq, samples)
