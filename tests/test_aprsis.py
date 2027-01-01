"""APRS-IS (websdr/apps/aprs/aprsis.py) against a server of our own on 127.0.0.1: nothing leaves the computer.

Invented stations over Madrid and the callsign N0CALL.
"""
import asyncio
import json
import logging
import stat

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from websdr import __version__
from websdr.apps.aprs import aprsis as I
from websdr.apps.aprs import ax25
from websdr.apps.aprs.app import AprsApp
from websdr.apps.aprs.stations import StationDB
from websdr.device import DeviceManager, SyntheticDevice

HOME = (40.4168, -3.7038)
GATE = {"licensed": True, "callsign": "n0call-10", "passcode": "13023", "upload": True}


class Server:
    def __init__(self, accept=True):
        self.accept, self.peers = accept, []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.address = self.server.sockets[0].getsockname()[:2]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        for p in self.peers:
            p.writer.close()

    async def _serve(self, reader, writer):
        peer = Peer(writer)
        self.peers.append(peer)
        writer.write(b"# test server\r\n")
        try:
            while line := await reader.readline():
                peer.lines.append(line)
                if len(peer.lines) == 1:
                    words = peer.login.split(" ")
                    ok = "verified" if self.accept and words[3] != "-1" else "unverified"
                    peer.send(f"# logresp {words[1]} {ok}, server TEST")
        except ConnectionError:
            pass
        peer.closed = True


class Peer:
    def __init__(self, writer):
        self.writer, self.lines, self.closed = writer, [], False

    @property
    def login(self):
        return self.lines[0].decode("ascii").rstrip() if self.lines else None

    @property
    def after(self):
        return self.lines[1:]

    def send(self, line):
        self.writer.write((line.encode() if isinstance(line, str) else line) + b"\r\n")


class Page:
    """What the link needs of an app."""

    def __init__(self):
        self.clients, self.air, self.db, self.got = {1}, False, StationDB(), []

    def on_air(self):
        return self.air

    def push(self, text):
        self.got.append(json.loads(text))

    def net(self):
        lists = [m["stations"] for m in self.got if m["type"] == "net"]
        return {s["call"]: s for s in lists[-1]} if lists else {}


async def wait(done, seconds=8.0, what=""):
    end = asyncio.get_running_loop().time() + seconds
    while not done():
        assert asyncio.get_running_loop().time() < end, what
        await asyncio.sleep(0.02)


def quick(link):
    link.TICK_S, link.SETTLE_S, link.LINGER_S, link.RETRY_S = 0.02, 0.05, 0.1, 0.4


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


def with_link(body, accept=True, demo=False, path=None):
    async def go():
        async with Server(accept) as server:
            link = I.AprsIs(path, demo, server.address)
            quick(link)
            page = Page()
            link.attach(page)
            try:
                await body(link, page, server)
            finally:
                await link.close()
    run(go())


async def verified(link, page, server, **more):
    page.air = True
    link.set(dict(GATE, **more))
    await wait(lambda: link.link == "verified", what=link.link)
    return server.peers[-1]


def heard(link, info, path="WIDE1-1*,WIDE2-1", src="TEST1-9", dst="APRS", air=True):
    p = [{"call": c.rstrip("*"), "h": c.endswith("*")} for c in path.split(",") if c]
    link.heard(src, dst, p, info if isinstance(info, bytes) else info.encode("latin-1"), air)


# ------------------------------------------------------------------ the rules

def test_callsigns_and_passcode():
    assert all(I.valid_call(c) for c in ("N0CALL", "n0call-10", "EA4XYZ-9"))
    assert not any(I.valid_call(c) for c in ("TEST", "", "N0CALL-", "N0CALL-100", "N0 CALL", "N0CALL\n"))
    assert I.matches("N0CALL", 13023) and I.matches("n0call-10", 13023)
    assert not (I.matches("N0CALL", 13022) or I.matches("N0CALL", None) or I.matches("TEST", 13023))


def test_nothing_may_be_sent_without_licence_callsign_and_passcode():
    base = dict(I.DEFAULTS, callsign="N0CALL-10", passcode=13023, upload=True, share_position=True, licensed=True)
    assert I.allowed(base)["upload"] and I.allowed(base)["share_position"]
    for change in ({"licensed": None}, {"licensed": False}, {"licensed": "yes"}, {"passcode": 1}, {"passcode": None}, {"callsign": "TEST"}, {"upload": False}):
        s = I.allowed(dict(base, **change))
        assert not s["upload"] and not s["share_position"], change


def test_position_is_rounded():
    assert I.area_filter(HOME, 100) == "r/40.4/-3.7/100"
    assert I.position_report(*HOME) == "!4025.20NR00342.00W&LizardSDR receive-only gate"


@pytest.mark.parametrize("path", ["TCPIP", "TCPXX*", "NOGATE", "RFONLY", "WIDE1-1,nogate", "qAR,TEST3"])
def test_barred_paths_are_not_gated(path):
    assert I.gate_line("TEST1", "APRS", path, b">x", "N0CALL-10") is None
    assert I.gate_line("TEST1", "APRS", "WIDE1-1", b"}TEST5>APRS," + path.encode() + b":>x", "N0CALL-10") is None


@pytest.mark.parametrize("info", [b"", b"\r\n", b"?APRS?", b"}rubbish", b"}TEST5>APRS", b"}TEST5>APRS,TCPIP,TEST1*:>net", b"}TEST5>APRS,WIDE1-1:?APRS?",
                                  b"}TEST5>APRS:}TEST6>APRS:>deep", b"}bad call>APRS:>x", b">" + b"x" * 512])
def test_information_that_is_not_gated(info):
    assert I.gate_line("TEST1", "APRS", "", info, "N0CALL-10") is None


def test_gated_lines_keep_the_bytes_and_cannot_be_injected():
    raw = b"`yF3l\x1c\x1c>/\x00\xff"
    assert I.gate_line("TEST1-9", "TP2UPP", "WIDE1-1*,WIDE2-1", raw, "N0CALL-10") == b"TEST1-9>TP2UPP,WIDE1-1*,WIDE2-1,qAO,N0CALL-10:" + raw + b"\r\n"
    assert I.gate_line("TEST1", "APRS", "", b"}TEST5>APRS,WIDE1-1:>third", "N0CALL-10") == b"TEST5>APRS,WIDE1-1,qAO,N0CALL-10:>third\r\n"
    for bad in (b">cut\rTEST6>APRS:>injected", b">cut\nTEST6>APRS:>injected"):
        assert I.gate_line("TEST1", "APRS", "", bad, "N0CALL-10") == b"TEST1>APRS,qAO,N0CALL-10:>cut\r\n"
    assert I.gate_line("TEST1\r\nX", "APRS", "", b">x", "N0CALL-10") is None
    assert I.gate_line("TEST1", "APRS\n", "", b">x", "N0CALL-10") is None
    assert len(I.gate_line("TEST1", "APRS", "", b">" + b"x" * (512 - 30 - 3), "N0CALL-10")) <= 512


def test_server_lines_that_are_garbage_are_ignored_and_nan_never_reaches_the_page():
    for line in (b"", b"no colon here", b"<html>:x", b"A" * 40 + b">B:x", b"TEST1>APRS"):
        assert I.parse_line(line) is None, line
    p = I.parse_line(b"TEST1>APRS:$GPGGA,0,40nan,N,00340.00,W,1,0,0,nan,M")
    assert "lat" not in p["aprs"]
    assert I.parse_line(b"TEST1>APRS:\xff\xfe\x00")["aprs"]["type"] == "unknown"


# ------------------------------------------------------------------ the link

def test_nothing_connects_while_off_or_in_demo():
    async def off(link, page, server):
        page.air = True
        link.set_home(HOME)
        heard(link, ">hello")
        await asyncio.sleep(0.4)
        assert not server.peers and link.link == "off" and link._task is None
    with_link(off)

    async def demo(link, page, server):
        page.air = True
        link.set_home(HOME)
        link.set(dict(GATE, show=True))
        await asyncio.sleep(0.4)
        assert not server.peers and link._task is None
    with_link(demo, demo=True)


def test_shows_the_others_and_the_station_heard_here_wins():
    async def body(link, page, server):
        page.clients = set()
        link.set_home(HOME)
        link.set({"show": True})
        await asyncio.sleep(0.3)
        assert not server.peers, "nobody looks"
        page.clients = {1}
        link.net.update(I.parse_line(b"DIGI1>APRS:>old"), 0)
        page.db.update({"src": "TEST9", "dst": "APRS", "path": [], "aprs": {"type": "position", "lat": 40.3, "lon": -3.6}}, 0)
        link.poke()
        await wait(lambda: link.link == "reading")
        peer = server.peers[0]
        assert peer.login == f"user N0CALL pass -1 vers LizardSDR {__version__} filter r/40.4/-3.7/100" and link.server == "TEST"
        peer.send("# keepalive")
        peer.send("TEST1>TP2UPP,TCPIP*,qAC,TEST:`yF3l\x1c\x1c>/")
        peer.send(b"TEST2-9>APRS,WIDE1-1*,qAR,TEST3:!4030.00N/00340.00W>caf\xe9")
        peer.send("TEST4>APRS:>no position")
        peer.send("TEST9>APRS:!4020.00N/00340.00W>heard here too")
        peer.send(b"\xff\xfe garbage \x00")
        peer.send("TEST7>APRS:!4030.00N/00340.00W>" + "x" * 600)         # over 512 bytes: thrown away
        peer.writer.write(b"x" * 20000)                                   # no line end for a long while
        peer.send("TEST8>APRS:!4030.00N/00340.00W>its tail")
        peer.writer.write(b"TEST6>APRS,DIGI1*:!4030.00N/00340.00W>bare newline\n")
        await wait(lambda: {"TEST1", "TEST2-9", "TEST6"} <= set(page.net()), what=page.net())
        net = page.net()
        assert set(net) == {"TEST1", "TEST2-9", "TEST6"} and all(s["net"] for s in net.values())
        assert net["TEST2-9"]["comment"] == "café" and net["TEST1"]["symbol"] == "/>" and net["TEST2-9"]["distance_km"] > 0
        page.db.update({"src": "TEST2-9", "dst": "APRS", "path": [], "aprs": {"type": "position", "lat": 40.5, "lon": -3.6}}, 0)
        heard(link, ">on the air", src="TEST2-9")
        await wait(lambda: "TEST2-9" not in page.net())
        link.set({"show": False})
        assert page.net() == {}
        await wait(lambda: peer.closed and link.link == "off")
    with_link(body)


def test_needs_a_position_to_show():
    async def body(link, page, server):
        link.set({"show": True})
        await wait(lambda: link.error == I.E_POSITION)
        await asyncio.sleep(0.2)
        assert not server.peers
    with_link(body)


def test_without_licence_or_with_a_wrong_passcode_only_reads():
    async def body(link, page, server):
        page.air = True
        link.set_home(HOME)
        for change in ({"licensed": False}, {"licensed": None}, {"passcode": "1"}):
            link.set(dict(GATE, show=True, share_position=True, **change))
            assert not link.settings["upload"] and not link.settings["share_position"]
            await wait(lambda: link.link == "reading")
            heard(link, ">hello")
        await asyncio.sleep(0.2)
        for p in server.peers:
            assert " pass -1 " in p.login and not p.after
    with_link(body)


def test_gate_sends_only_what_it_may_once():
    async def body(link, page, server):
        link.set_home(HOME)
        peer = await verified(link, page, server)
        assert peer.login == f"user N0CALL-10 pass 13023 vers LizardSDR {__version__}"
        heard(link, ">first")
        heard(link, ">first", path="WIDE2-1")           # the same by another way
        heard(link, ">synthetic", air=False)
        heard(link, ">not", path="WIDE1-1,NOGATE")
        heard(link, "?APRS?")
        heard(link, ">last", path="")
        await wait(lambda: len(peer.after) >= 2)
        await asyncio.sleep(0.2)
        assert peer.after == [b"TEST1-9>APRS,WIDE1-1*,WIDE2-1,qAO,N0CALL-10:>first\r\n", b"TEST1-9>APRS,qAO,N0CALL-10:>last\r\n"]
        assert link.uploaded == 2
        link._sent = {k: t - 31 for k, t in link._sent.items()}
        heard(link, ">first")                          # 30 s later it may go again
        await wait(lambda: len(peer.after) == 3)
        link.set({"share_position": True})
        await wait(lambda: any(b"APZASD" in line for p in server.peers for line in p.after))
        await asyncio.sleep(0.4)
        beacons = [line for p in server.peers for line in p.after if b"APZASD" in line]
        assert beacons == [b"N0CALL-10>APZASD,TCPIP*:!4025.20NR00342.00W&LizardSDR receive-only gate\r\n"]
    with_link(body)


def test_connects_again_and_never_sends_late():
    async def body(link, page, server):
        first = await verified(link, page, server)
        first.writer.close()
        await wait(lambda: link.link == "error")
        assert link.error == I.E_NETWORK
        heard(link, ">while there was no link")
        await wait(lambda: len(server.peers) == 2 and link.link == "verified")
        heard(link, ">after")
        second = server.peers[-1]
        await wait(lambda: second.after)
        await asyncio.sleep(0.2)
        assert second.after == [b"TEST1-9>APRS,WIDE1-1*,WIDE2-1,qAO,N0CALL-10:>after\r\n"] and link.error is None
    with_link(body)


def test_back_off_grows_and_a_silent_server_is_dropped():
    async def body(link, page, server):
        link.SILENT_S, link.RETRY_S = 0.2, 0.2
        await verified(link, page, server)
        await wait(lambda: link.link == "error" and link.error == I.E_SILENT)
        t0 = asyncio.get_running_loop().time()
        await wait(lambda: len(server.peers) == 4, 10)
        assert asyncio.get_running_loop().time() - t0 > 0.2 + 0.4 + 0.8
    with_link(body)


def test_refused_login_sends_nothing():
    async def body(link, page, server):
        page.air = True
        link.set(GATE)
        await wait(lambda: link.link == "refused")
        assert link.error == I.E_REFUSED
        heard(link, ">hello")
        await asyncio.sleep(0.3)
        assert not server.peers[0].after and link.uploaded == 0
    with_link(body, accept=False)


def test_the_passcode_stays_out_of_logs_messages_and_errors(tmp_path, caplog):
    path = tmp_path / "aprsis.json"

    async def body(link, page, server):
        with caplog.at_level(logging.DEBUG):
            peer = await verified(link, page, server)
            peer.writer.close()
            await wait(lambda: link.link == "error")
        assert "13023" not in caplog.text and "13023" not in json.dumps(page.got) and "13023" not in link.state_json()
        assert json.loads(link.state_json())["settings"]["passcode_set"] is True
        for bad in ("13023x", "130230", 13023.5):
            with pytest.raises(ValueError) as e:
                link.set({"passcode": bad})
            assert "13023" not in str(e.value)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert I.AprsIs(path, False).settings["upload"]
        link.set({"passcode": None})
        assert not link.settings["upload"] and link.settings["passcode"] is None
    with_link(body, path=path)


# ------------------------------------------------------------------ through the app

class OnAir(SyntheticDevice):
    kind = "rtl"            # a "real" radio for the gate, fed with the demo signals


@pytest.mark.parametrize("device", [OnAir, SyntheticDevice])
def test_app_gates_what_the_radio_hears_and_never_synthetic_signals(device, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    async def go():
        async with Server() as server:
            app = AprsApp(None, demo=False, aprsis_server=server.address)
            quick(app.aprsis)
            clone = app.make_instance(2)
            assert clone.aprsis is app.aprsis

            def factory():
                dev = device(realtime=False)
                app.demo_install(dev)
                return dev
            app.manager = DeviceManager(factory)
            web_app = web.Application()
            web_app.add_subapp("/aprs/", app.subapp())
            async with TestClient(TestServer(web_app)) as client:
                ws = await client.ws_connect("/aprs/ws")
                await ws.send_json({"type": "home", "lat": HOME[0], "lon": HOME[1]})
                await ws.send_json(dict(GATE, type="aprsis", show=True))
                got, packets = [], 0
                while packets < 16 or not server.peers or device is OnAir and not server.peers[-1].after:
                    m = await ws.receive(timeout=30)
                    if m.type == WSMsgType.TEXT:
                        got.append(json.loads(m.data))
                        packets += got[-1]["type"] == "packet"
                await asyncio.sleep(0.3)
                sent = [line for p in server.peers for line in p.after]
                if device is OnAir:
                    assert sent and all(b",qAO,N0CALL-10:" in line for line in sent)
                    assert len([p for p in server.peers if not p.closed]) == 1          # one connection
                else:
                    assert not sent and all(" pass -1 " in p.login for p in server.peers)
                assert [m for m in got if m["type"] == "aprsis"][-1]["on_air"] is (device is OnAir)
                assert "13023" not in json.dumps(got) and "_info" not in json.dumps(got)
                await ws.close()
            await clone.shutdown()
            await app.shutdown()
            assert app.aprsis._task is None
            await wait(lambda: all(p.closed for p in server.peers))
    run(go())
