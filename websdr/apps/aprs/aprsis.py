"""Optional link with the APRS Internet Service (APRS-IS): the stations others receive, and a receive-only gate for what is heard here.

Port of ``AprsIs.kt`` of Lizard SDR for Android. Everything is off until the user switches it on, and nothing is connected in demo mode. One
``AprsIs`` is shared by the APRS app and its clones (one login: two with the same callsign disconnect each other). It lives in the event
loop: the capture threads only hand packets over to the apps. The passcode is never logged, sent to a browser or put in an exception.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time

from ... import __version__
from ...keep import Keep
from .ax25 import path_str
from .parser import parse_aprs
from .stations import StationDB

log = logging.getLogger("websdr.aprs.is")

SERVER = ("rotate.aprs2.net", 14580)
DEFAULTS = {"show": False, "radius_km": 100, "licensed": None, "callsign": "", "passcode": None, "upload": False, "share_position": False}
#: Kinds of receiver whose signal comes off the air. A list of the good ones: synthetic signals (or a future file player) are never gated.
AIR_KINDS = {"rtl", "hackrf", "pluto", "soapy", "stack"}

MAX_LINE = 512                  # bytes, with the CR LF
MAX_BACKLOG = 50 * MAX_LINE     # unsent bytes; beyond it packets are dropped
MAX_TARGETS = 500
TRACK_POINTS = 20
HOUR_S = 3600.0
TOCALL = "APZASD"               # APZ: experimental software (the one of the Android version)
NOT_GATED = {"TCPIP", "TCPXX", "NOGATE", "RFONLY"}
_CALL = re.compile(r"[A-Z0-9]{1,3}[0-9][A-Z]{1,4}(-[A-Z0-9]{1,2})?")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,9}>[A-Za-z0-9-]{1,9}(,[A-Za-z0-9*-]{1,10})*")

E_POSITION = "Set your position to see the stations around you."
E_NETWORK = "APRS-IS cannot be reached. It will try again."
E_SILENT = "APRS-IS stopped answering. It will try again."
E_REFUSED = "The server did not accept the callsign and passcode."


# ------------------------------------------------------------------ pure rules

def valid_call(callsign: str) -> bool:
    return len(callsign) <= 9 and _CALL.fullmatch(callsign.upper()) is not None


def passcode_of(callsign: str) -> int:
    """The usual APRS-IS passcode algorithm: only to check what the user wrote, never to fill it in."""
    h = 0x73E2
    for i, c in enumerate(callsign.split("-")[0].upper()):
        h ^= ord(c) << 8 if i % 2 == 0 else ord(c)
    return h & 0x7FFF


def matches(callsign: str, passcode: int | None) -> bool:
    return passcode is not None and valid_call(callsign) and passcode == passcode_of(callsign)


def allowed(s: dict) -> dict:
    """Nothing may be sent without a licence, a callsign and its passcode, whatever was asked (also in a kept file)."""
    call = str(s["callsign"] or "").strip().upper()[:9]
    code = s["passcode"] if type(s["passcode"]) is int else None
    licensed = s["licensed"] if isinstance(s["licensed"], bool) else None
    upload = s["upload"] is True and licensed is True and matches(call, code)
    radius = s["radius_km"] if type(s["radius_km"]) is int else DEFAULTS["radius_km"]
    return {"show": s["show"] is True, "radius_km": min(1000, max(1, radius)), "licensed": licensed, "callsign": call,
            "passcode": code, "upload": upload, "share_position": s["share_position"] is True and upload}


def _barred(header: str) -> bool:
    return any(p.rstrip("*").split("-")[0].upper() in NOT_GATED or p.startswith("qA") for p in header.split(">", 1)[1].split(",")[1:])


def gate_line(src: str, dst: str, path: str, info: bytes, gate: str) -> bytes | None:
    """The line of a receive-only gate for a packet heard on the air, or None if it must not be passed to the Internet
    (https://www.aprs-is.net/IGateDetails.aspx). The information field goes byte for byte, up to a line end."""
    header = f"{src}>{dst}" + (f",{path}" if path else "")
    data = re.split(rb"[\r\n]", info, maxsplit=1)[0]
    if not _HEADER.fullmatch(header) or _barred(header):
        return None
    if data[:1] == b"}":                        # third party: only what it carries goes, if it never was on the Internet
        inner, sep, data = data[1:].partition(b":")
        header = inner.decode("latin-1")
        if not sep or not _HEADER.fullmatch(header) or _barred(header):
            return None
    # Nothing to say, a general query, or a packet inside a packet inside a packet.
    if not data or data[:1] in (b"?", b"}"):
        return None
    line = f"{header},qAO,{gate}:".encode("ascii") + data + b"\r\n"
    return line if len(line) <= MAX_LINE else None


def area_filter(home: tuple[float, float], radius_km: int) -> str:
    """The server is told a tenth of a degree, not the receiver's place."""
    return f"r/{round(home[0] * 10) / 10:.1f}/{round(home[1] * 10) / 10:.1f}/{radius_km}"


def position_report(lat: float, lon: float) -> str:
    """The place of the gate to 0.01 degrees (about 1 km); ``R`` over ``&``: a gate that only receives."""
    def degrees(v: float, width: int) -> str:
        n = int(abs(v) * 100 + 0.5)
        return f"{n // 100:0{width}d}{n % 100 * 0.6:05.2f}"
    return f"!{degrees(lat, 2)}{'S' if lat < 0 else 'N'}R{degrees(lon, 3)}{'W' if lon < 0 else 'E'}&LizardSDR receive-only gate"


def parse_line(line: bytes) -> dict | None:
    """A TNC-2 line of the server as the packet ``StationDB.update`` takes, or None."""
    head, sep, info = line.partition(b":")
    header = head.decode("latin-1")
    if not sep or not _HEADER.fullmatch(header):
        return None
    src, rest = header.split(">", 1)
    dst, *path = rest.split(",")
    fr = {"src": src, "dst": dst, "path": [{"call": p.rstrip("*"), "h": p.endswith("*")} for p in path], "info": info}
    try:
        fr["aprs"] = parse_aprs(fr)
    except Exception:                   # hostile input must not break the link
        return None
    return fr


class _Silent(Exception):
    pass


# ------------------------------------------------------------------ the link

class AprsIs:
    CONNECT_S = 15.0
    LOGIN_S = 20.0
    SILENT_S = 90.0             # servers send a comment about every 20 s
    TICK_S = 0.2
    RETRY_S = 5.0
    RETRY_MAX_S = 300.0
    SETTLED_S = 60.0            # a link that lasted this long starts the delays again
    SETTLE_S = 1.0              # while the user types, no new connection for each letter
    LINGER_S = 2.0              # a reloaded page is not somebody leaving
    DUPLICATE_S = 30.0
    BEACON_S = (20 * 60.0, 30 * 60.0)

    def __init__(self, path, demo: bool, address: tuple[str, int] = SERVER) -> None:
        self.demo, self.address = demo, address
        self.keep = Keep(path, DEFAULTS)
        self.settings = allowed(self.keep.get())
        self.apps: list = []            # the APRS app and its clones
        self.home: tuple[float, float] | None = None
        self.link, self.server, self.error = "off", None, None
        self.uploaded = 0
        self.net = StationDB()
        self._shown: list[dict] = []    # what the pages have of the network
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._writer: asyncio.StreamWriter | None = None    # only while verified
        self._login = ""                # callsign of that connection
        self._sent: dict[bytes, float] = {}
        self._beacon = 0.0              # when the next one may go
        self._changed: float | None = None
        self._failures = 0
        self._seen: float | None = None         # when a page was last open
        self._listed = 0.0
        self._dirty = False
        self._filtered: str | None = None
        self._last_state = ""

    # ---- apps and user
    def attach(self, app) -> None:
        self.apps.append(app)

    async def detach(self, app) -> None:
        if app in self.apps:
            self.apps.remove(app)
        if not self.apps:
            await self.close()

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.link, self.server, self.error = "off", None, None

    def poke(self) -> None:
        """Something that decides the connection may have changed (event-loop thread)."""
        if self._task is not None and not self._task.done():
            self._wake.set()
        elif not self.demo and (self.settings["show"] or self.settings["upload"]):
            self._wake = asyncio.Event()
            self._task = asyncio.get_running_loop().create_task(self._run())

    def set_home(self, home: tuple[float, float] | None) -> None:
        if home != self.home:
            self.home = home
            self.net.set_home(home)
            self._dirty = True
        self.poke()

    def set(self, msg: dict) -> None:
        """A change of the user. The messages of the errors never repeat what was written (it may be the passcode)."""
        new = dict(self.settings)
        for k in ("show", "upload", "share_position"):
            if k in msg:
                new[k] = msg[k] is True
        if "licensed" in msg:
            new["licensed"] = msg["licensed"]
        if "callsign" in msg:
            new["callsign"] = str(msg["callsign"] or "")
        if "radius_km" in msg:
            if type(msg["radius_km"]) is not int:
                raise ValueError("the radius is a number of km")
            new["radius_km"] = msg["radius_km"]
        if "passcode" in msg:
            code = str(msg["passcode"] if msg["passcode"] is not None else "").strip()
            if code and not (len(code) <= 5 and code.isascii() and code.isdigit()):
                raise ValueError("the passcode is a number of up to 5 digits")
            new["passcode"] = int(code) if code else None
        old, self.settings = self.settings, allowed(new)
        self.keep.update(**self.settings)
        self.error = None
        self._changed, self._failures = time.monotonic(), 0
        if not self.settings["show"] or self.settings["radius_km"] != old["radius_km"]:
            self._clear_net()
        self._send_state(force=True)
        self.poke()

    # ---- what the pages get
    def state_json(self) -> str:
        s = self.settings
        public = {k: v for k, v in s.items() if k != "passcode"}
        public.update(passcode_set=s["passcode"] is not None, callsign_ok=valid_call(s["callsign"]),
                      passcode_ok=matches(s["callsign"], s["passcode"]))
        return json.dumps({"type": "aprsis", "demo": self.demo, "settings": public, "link": self.link, "server": self.server,
                           "error": self.error, "uploaded": self.uploaded, "on_air": any(app.on_air() for app in self.apps)})

    def net_json(self) -> str:
        return json.dumps({"type": "net", "stations": self._shown})

    def _send(self, text: str) -> None:
        for app in self.apps:
            app.push(text)

    def _send_state(self, force: bool = False) -> None:
        text = self.state_json()
        if force or text != self._last_state:
            self._last_state = text
            self._send(text)

    def _set_state(self, link: str, server: str | None = None, error: str | None = None) -> None:
        self.link, self.server, self.error = link, server, error
        self._send_state()

    def _clear_net(self) -> None:
        self.net.clear()
        self._filtered = None
        if self._shown:
            self._shown = []
            self._send(self.net_json())

    def _publish(self) -> None:
        """The stations of the network, at most once a second; what is heard here wins."""
        now = time.monotonic()
        if now - self._listed < 1.0 or not self._dirty and now - self._listed < 5.0:
            return
        if not self.settings["show"] or self.home is None:
            return
        self._listed, self._dirty = now, False
        here = {c for app in self.apps for c, st in app.db.stations.items() if st.get("lat") is not None}
        oldest = time.time() - HOUR_S
        shown = []
        for st in reversed(self.net.stations.values()):         # the latest heard first
            if len(shown) >= MAX_TARGETS:
                break
            # (the order is not exactly by time: a digipeater moves up when its name is only seen in a path)
            if st["last_heard"] >= oldest and st.get("lat") is not None and st["call"] not in here:
                shown.append(dict(st, track=st["track"][-TRACK_POINTS:], net=True))
        if shown or self._shown:
            self._shown = shown
            self._send(self.net_json())

    # ---- what is heard here
    def heard(self, src: str, dst: str, path: list[dict], info: bytes, air: bool) -> None:
        """A packet of the decoder. ``air``: it came off the air; synthetic signals and recordings are never sent."""
        s = self.settings
        if any(st["call"] == src for st in self._shown):
            self._dirty = True
        w = self._writer
        # No verified link: dropped, never sent late. Another callsign was just written: not on this login.
        if self.demo or not air or not s["upload"] or w is None or w.is_closing() or self._login != s["callsign"]:
            return
        line = gate_line(src, dst, path_str(path), info, s["callsign"])
        if line is None:
            return
        now = time.monotonic()
        self._sent = {k: t for k, t in self._sent.items() if now - t < self.DUPLICATE_S}
        # The same packet by another way is the same packet: the path does not count.
        head, _, body = line.partition(b":")
        key = head.split(b",")[0] + b":" + body
        if key in self._sent or w.transport.get_write_buffer_size() > MAX_BACKLOG:
            return
        w.write(line)
        self._sent[key] = now
        self.uploaded += 1
        self._send_state()

    # ---- the link
    def _want(self) -> tuple | None:
        """(address, callsign, passcode or None, filter or None) of the connection wanted now."""
        if self.demo:
            return None
        s, now = self.settings, time.monotonic()
        if any(app.clients for app in self.apps):
            self._seen = now
        reading = s["show"] and self._seen is not None and now - self._seen < self.LINGER_S
        gating = s["upload"] and any(app.on_air() for app in self.apps)
        filt = area_filter(self.home, s["radius_km"]) if reading and self.home else None
        if not gating and filt is None:
            return None
        call = s["callsign"] if s["licensed"] is True and valid_call(s["callsign"]) else "N0CALL"
        return self.address, call, s["passcode"] if gating else None, filt

    def _position_error(self) -> str | None:
        return E_POSITION if self.settings["show"] and self.home is None and any(app.clients for app in self.apps) else None

    def _settled(self) -> bool:
        return self._changed is None or time.monotonic() - self._changed >= self.SETTLE_S

    async def _sleep(self) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), self.TICK_S)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def _run(self) -> None:
        """Runs only while a connection is wanted, or may soon be."""
        while self._task is asyncio.current_task():
            want = self._want()
            if want is None or not self._settled():
                if want is None:
                    self._set_state("off", error=self._position_error())
                    s = self.settings
                    if not (s["show"] and (any(a.clients for a in self.apps) or self._seen and time.monotonic() - self._seen < self.LINGER_S)
                            or s["upload"] and any(a.on_air() for a in self.apps)):
                        return
                self._publish()
                await self._sleep()
                continue
            start = time.monotonic()
            try:
                await self._session(want)
            except Exception as e:      # the network, or a bug: shown, and tried again
                log.debug("link lost: %s", type(e).__name__)
                if time.monotonic() - start >= self.SETTLED_S:
                    self._failures = 0
                again = time.monotonic() + min(self.RETRY_S * 2 ** min(self._failures, 10), self.RETRY_MAX_S)
                self._failures += 1
                self._set_state("error", error=E_SILENT if isinstance(e, (_Silent, asyncio.TimeoutError)) else E_NETWORK)
                # Another wish, or new settings, do not wait.
                while time.monotonic() < again and self._failures and self._want() == want:
                    self._publish()
                    await self._sleep()

    async def _session(self, want: tuple) -> None:
        """One connection, until something else is wanted. Raises if it breaks."""
        address, call, code, filt = want
        if filt is not None and filt != self._filtered:
            if self._filtered is not None:              # another place or radius: what was around there is not wanted
                self._clear_net()
            self._filtered = filt
        self._set_state("connecting", error=self._position_error())
        reader, writer = await asyncio.wait_for(asyncio.open_connection(*address), self.CONNECT_S)
        try:
            login = f"user {call} pass {-1 if code is None else code} vers LizardSDR {__version__}" + (f" filter {filt}" if filt else "")
            writer.write(f"{login}\r\n".encode("ascii"))
            start = last = time.monotonic()
            logged, buf, junk = False, b"", False
            while not self._settled() or self._want() == want:
                try:
                    data = await asyncio.wait_for(reader.read(4096), self.TICK_S)
                    if not data:
                        raise ConnectionError("closed by the server")
                except asyncio.TimeoutError:
                    data = b""
                now = time.monotonic()
                last = now if data else last
                if now - last > self.SILENT_S or not logged and now - start > self.LOGIN_S:
                    raise _Silent()
                *lines, buf = (buf + data).split(b"\n")
                for line in lines:
                    line = line.replace(b"\r", b"")
                    if not junk and len(line) <= MAX_LINE - 2:
                        logged = self._take(line, call, code, filt, writer) or logged
                    junk = False
                if len(buf) > MAX_LINE:             # the rest of a line too long is thrown away with it
                    buf, junk = b"", True
                self._send_beacon(call, writer)
                self._publish()
                await asyncio.sleep(0)              # a flood must not keep the loop for itself
        finally:
            self._writer = None
            writer.close()

    def _take(self, line: bytes, call: str, code: int | None, filt: str | None, writer) -> bool:
        """A line of the server. True if it is the answer to the login."""
        if not line:
            return False
        if not line.startswith(b"#"):
            if filt is not None and self.settings["show"]:
                pkt = parse_line(line)
                if pkt is not None:
                    self.net.update(pkt, time.time())
                    self._dirty = True
            return False
        # # logresp CALL verified, server NAME
        words = re.split(r"[ ,]+", line.decode("latin-1"))
        if words[1:2] != ["logresp"]:
            return False
        link = "reading" if code is None else "verified" if words[3:4] == ["verified"] else "refused"
        name = words[words.index("server") + 1][:20] if "server" in words[:-1] else None
        if link == "verified":
            self._writer, self._login = writer, call
        self._set_state(link, name, E_REFUSED if link == "refused" else self._position_error())
        return True

    def _send_beacon(self, call: str, writer) -> None:
        """The place of the gate, if the user wants it told: now and then, also across new connections."""
        s = self.settings
        if self._writer is not writer or not (s["upload"] and s["share_position"]) or call != s["callsign"] or self.home is None:
            return
        if time.monotonic() >= self._beacon:
            writer.write(f"{call}>{TOCALL},TCPIP*:{position_report(*self.home)}\r\n".encode("ascii"))
            self._beacon = time.monotonic() + random.uniform(*self.BEACON_S)
