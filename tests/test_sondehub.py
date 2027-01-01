"""Radiosondes: the optional exchange with SondeHub, against a simulated service on 127.0.0.1. Nothing ever goes further."""
import asyncio
import contextlib
import gzip
import json
import math
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from websdr import __version__
from websdr.apps.sonde import sondehub
from websdr.apps.decoder import DecoderClient
from websdr.apps.sonde.app import SondeApp
from websdr.device import DeviceManager, SyntheticDevice
from websdr.server import create_shell

RADIO, SYNTH = SimpleNamespace(kind="rtl"), SimpleNamespace(kind="synthetic")
HOME = (40.4168, -3.7038, 650.0)


class Service:
    """The parts of api.v2.sondehub.org that are used."""

    def __init__(self):
        self.requests, self.status, self.body, self.delay = [], 200, "{}", 0.0

    async def handle(self, request):
        self.requests.append(SimpleNamespace(method=request.method, path=request.path_qs, headers=request.headers,
                                             body=await request.read()))               # aiohttp has already undone the gzip
        await asyncio.sleep(self.delay)
        return web.Response(status=self.status, text=self.body)


def run(test, demo=False):
    """``test(app, service, clock)`` with an app that has a receiver position and somebody looking."""
    async def go():
        service, clock = Service(), [1000.0]
        server = web.Application()
        server.router.add_route("*", "/{tail:.*}", service.handle)
        s = TestServer(server, host="127.0.0.1")
        await s.start_server()
        app = SondeApp(None, demo=demo, sondehub_url=str(s.make_url("")))
        app.hub.clock, app.hub.tick = lambda: clock[0], 0.01
        app.tracker.home = HOME
        app._loop = asyncio.get_running_loop()
        client = DecoderClient(None)                        # never written to
        app.clients.add(client)
        try:
            await test(app, service, clock)
        finally:
            await app.hub.close()
            await s.close()
    asyncio.run(go())


@pytest.fixture(autouse=True)
def own_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


async def settle(seconds=0.15):
    await asyncio.sleep(seconds)


async def until(condition):
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("did not happen")


def listed(serial="S1234567", type_="RS41", t=None, **more):
    t = time.time() if t is None else t
    return {"serial": serial, "type": type_, "subtype": "RS41-SGP" if type_ == "RS41" else type_, "freq": 403e6, "t": t, "frame": 100, "lat": 40.4168,
            "lon": -3.7038, "alt": 12345.6, "climb": 5.25, "speed": 12.5, "course": 271.5, "temp": -40.5, "humidity": 33.3, "pressure": 180.25,
            "battery": 2.7, "sats": 9, "snr_db": 14.5, "ecc": 0, "age": 0.5, **more}


def switch(app, **change):
    app.hub.set(**change)
    app.hub.wake()


def hear(app, sondes, genuine=True):
    app.hub.received(sondes, genuine)
    app.hub.wake()


def test_nothing_leaves_while_off(tmp_path):
    async def test(app, service, clock):
        app.hub.wake()
        app.hub.refresh()
        hear(app, [listed()])
        clock[0] += 3600
        await settle()
        switch(app, upload=True)                            # without a name it stays off
        hear(app, [listed()])
        clock[0] += 60
        await settle()
        assert service.requests == [] and app.hub.settings == sondehub.DEFAULTS and app.hub._task is None
    run(test)


def test_synthetic_data_is_never_sent():
    """Through the app itself: what a synthetic receiver, no receiver or a demonstration gives is not uploaded."""
    def feed(app, device, serial):
        app.device, app._sent = device, 0.0
        now = time.time()
        frame = {k: v for k, v in listed(serial, t=now).items() if k != "age"} | {"type": "RS41"}
        app.rx = SimpleNamespace(process=lambda iq: [frame])
        app.process(None)

    async def test(app, service, clock):
        switch(app, upload=True, callsign="TEST-STATION")
        for device in (SYNTH, None):
            feed(app, device, "FAKE0001")
            clock[0] += 60
            await settle()
        assert service.requests == [] and not app.hub._queue
        app.tracker.sondes.clear()
        feed(app, RADIO, "REAL0001")
        clock[0] += 16
        await until(lambda: service.requests)
        assert [j["serial"] for j in json.loads(service.requests[0].body)] == ["REAL0001"]
    run(test)

    async def demo(app, service, clock):
        switch(app, upload=True, callsign="TEST-STATION")
        for device in (RADIO, SYNTH):
            feed(app, device, "FAKE0002")
        clock[0] += 60
        await settle()
        assert service.requests == []
    run(demo, demo=True)


def test_demo_never_connects_to_the_real_service():
    async def go():
        app = SondeApp(None)
        app.tracker.home = HOME
        app.clients.add(object())
        app.hub.set(show=True)
        app.hub.wake()
        assert app.hub.blocked and app.hub._task is None and await app.hub._request("GET", "/sondes", {}) == (0, "")
        assert app.hub._session is None
        app.clients.clear()
    asyncio.run(go())


def test_uploads_have_the_fields_of_android():
    async def test(app, service, clock):
        switch(app, upload=True, callsign="TEST-STATION")
        t = math.floor(time.time()) + 0.5
        sondes = [listed("S1234567", t=t), listed("DFM-00000001", "DFM", t=t, subtype="DFM-09P"), listed("M10-TEST0002", "M10", t=t),
                  listed("IMET-403.0", "iMet", t=t), listed("DFM-X", "DFM", t=t), listed("S3", t=t, sats=3), listed("S4", t=t, ecc=-1),
                  listed("S5", t=t, encrypted=True), listed("S6", t=t, alt=None), listed("S7", t=None) | {"t": None}, listed("S8", t=t - 200_000),
                  listed("S9", t=t, age=61), listed("S10", t=t, lat=float("nan"))]
        hear(app, sondes)
        hear(app, sondes)                                   # silent sondes are in every list
        clock[0] += 5
        await settle()
        assert service.requests == []                       # before the batch
        clock[0] += 15
        await until(lambda: app.hub.uploaded == 3)
        (r,) = service.requests
        assert (r.method, r.path) == ("PUT", "/sondes/telemetry")
        assert r.headers["User-Agent"] == f"LizardSDR-{__version__}" and r.headers["Content-Type"] == "application/json"
        assert r.headers["Content-Encoding"] == "gzip" and r.headers["Date"].endswith(" GMT")
        body = {j["serial"]: j for j in json.loads(r.body)}
        assert set(body) == {"S1234567", "00000001", "TEST0002"}
        rs = body["S1234567"]
        assert set(rs) == {"software_name", "software_version", "uploader_callsign", "time_received", "manufacturer", "type", "serial", "frame",
                           "datetime", "lat", "lon", "alt", "ref_datetime", "subtype", "vel_v", "vel_h", "heading", "temp", "humidity", "pressure",
                           "batt", "snr", "sats", "frequency"}
        assert (rs["software_name"], rs["software_version"], rs["uploader_callsign"]) == ("LizardSDR", __version__, "TEST-STATION")
        assert (rs["manufacturer"], rs["type"], rs["subtype"], rs["frame"], rs["alt"], rs["vel_v"], rs["heading"], rs["frequency"]) == \
            ("Vaisala", "RS41", "RS41-SGP", 100, 12345.6, 5.25, 271.5, 403.0)
        assert rs["datetime"] == datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.500000Z")
        dfm = body["00000001"]
        assert (dfm["manufacturer"], dfm["subtype"], dfm["frame"]) == ("Graw", "DFM09P", int(t))
        assert body["TEST0002"]["manufacturer"] == "Meteomodem"
        switch(app, share_position=True)
        hear(app, [listed("S1234567", t=t + 1, frame=101, tx_freq=403e6, burst_timer=100, xdata="0501", subtype="RS41", humidity=-1)])
        clock[0] += 16
        await until(lambda: len(service.requests) == 2)
        (j,) = json.loads(service.requests[1].body)
        assert j["uploader_position"] == [40.4168, -3.7038, 0] and (j["tx_frequency"], j["burst_timer"], j["xdata"]) == (403.0, 100, "0501")
        assert "humidity" not in j and "subtype" not in j
    run(test)


def test_a_failed_batch_is_tried_a_few_times_and_dropped():
    async def test(app, service, clock):
        switch(app, upload=True, callsign="TEST-STATION")
        service.status = 503
        hear(app, [listed()])
        for i in range(1, 5):
            clock[0] += 16
            await until(lambda: len(service.requests) == i)
            await settle(0.05)
        clock[0] += 600
        await settle()
        assert len(service.requests) == 4 and app.hub.uploaded == 0 and "503" in app.hub.error and app.hub._task.done()
    run(test)


def test_an_unknown_application_stops_insisting():
    async def test(app, service, clock):
        switch(app, upload=True, callsign="TEST-STATION")
        service.status, service.body = 202, '{"errors":[{"error_message":"This software is unknown to us!"}],"warnings":[]}'
        hear(app, [listed()])
        clock[0] += 16
        await until(lambda: app.hub.error == sondehub.UNKNOWN_SOFTWARE)
        hear(app, [listed(t=time.time() + 2)])
        clock[0] += 60
        await settle()
        assert len(service.requests) == 1 and app.hub.uploaded == 0
        clock[0] += 3600
        hear(app, [listed(t=time.time() + 3)])
        clock[0] += 16
        await until(lambda: len(service.requests) == 2)
        service.body = '{"errors":[{"error_message":"bad frame"}]}'
        hear(app, [listed("A1"), listed("A2")])
        clock[0] += 3700
        hear(app, [listed("A3"), listed("A4")])
        clock[0] += 16
        await until(lambda: "bad frame" in (app.hub.error or ""))
        assert app.hub.uploaded == 1
    run(test)


def other(serial, type_="RS41", ago=60, gps=False, **more):
    when = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat().replace("+00:00", "Z")
    return {"serial": serial, "type": type_, "subtype": type_, "lat": 40.9, "lon": -3.2, "alt": 2000.5, "vel_v": -6.5, "vel_h": 3.0, "heading": 90,
            "temp": "1.5", "humidity": float("nan"), "batt": 2.6, "sats": 8, "frequency": 404.5, "uploader_callsign": "TEST-OTHER", "datetime": when,
            "ref_datetime": "GPS" if gps else "UTC", **more}


def test_asks_rarely_rounded_and_backs_off():
    async def test(app, service, clock):
        client, app.clients = app.clients, set()
        switch(app, show=True)
        clock[0] += 600
        await settle()
        assert service.requests == []                       # nobody looks
        app.clients = client
        service.status = 429
        app.hub.wake()
        await until(lambda: app.hub.error)
        (r,) = service.requests
        assert (r.method, r.path) == ("GET", "/sondes?last=3600&lat=40.5&lon=-3.5&distance=340000") and "429" in app.hub.error
        clock[0] += 121                                     # now it waits twice as long
        app.hub.refresh()
        await settle()
        assert len(service.requests) == 1
        clock[0] += 121
        await until(lambda: len(service.requests) == 2)
        clock[0] += 300                                     # then 480 s
        await settle()
        assert len(service.requests) == 2
        service.status, service.body = 200, json.dumps({
            "a": other("T1", gps=True), "b": other("00000002", "DFM"), "c": other("HERE"), "d": other("OLD", ago=4000), "odd": 7,
            "e": {"lat": "x"}, "f": other("FAR", lat=10.0), "g": other("NOPOS", lat=None), "h": other("T1"), "i": other("BADT", datetime="never")})
        app.tracker.sondes["HERE"] = SimpleNamespace()      # received here too
        clock[0] += 181
        await until(lambda: app.hub.others)
        found = {j["serial"]: j for j in app.hub.listing()}
        assert set(found) == {"T1", "DFM-00000002"}
        j = found["T1"]
        assert j["hub"] and (j["type"], j["uploader"], j["freq"], j["alt"], j["climb"], j["battery"], j["temp"]) == \
            ("RS41", "TEST-OTHER", 404_500_000, 2000.5, -6.5, 2.6, 1.5)
        assert "humidity" not in j and j["age"] == pytest.approx(78, abs=5) and j["distance_km"] == pytest.approx(68, abs=3) and app.hub.error is None
        app.tracker.sondes.clear()
        count = len(service.requests)
        clock[0] += 20
        app.hub.refresh()
        await settle()
        assert len(service.requests) == count               # not before 30 s
        clock[0] += 11
        app.hub.refresh()
        await until(lambda: len(service.requests) == count + 1)
        await settle(0.05)
        hear(app, [listed("T1")])                           # now heard here
        assert {j["serial"] for j in app.hub.others} == {"DFM-00000002", "HERE"}
        for odd in ("[1]", "nonsense", "\x1f\x8b broken", '{"a":{"type":"RS41","datetime":"never"}}', "[" * 100_000):
            service.body = odd
            before = len(service.requests)
            app.hub.error = None
            clock[0] += 121
            await until(lambda: len(service.requests) > before)
            await settle(0.05)
        for status in (403, 500):
            service.status = status
            before = len(service.requests)
            clock[0] += 2000
            await until(lambda: len(service.requests) > before and str(status) in (app.hub.error or ""))
        app.clients = set()
        await settle()
        last = len(service.requests)
        clock[0] += 4000
        await settle()
        assert len(service.requests) == last and app.hub._task.done()
    run(test)


def test_no_position_no_network(monkeypatch):
    async def test(app, service, clock):
        app.tracker.home = None
        switch(app, show=True)
        await until(lambda: app.hub.error == sondehub.NO_POSITION)
        assert service.requests == []
        app.tracker.home = HOME
        service.delay = 1.0
        monkeypatch.setattr(sondehub, "TIMEOUT", 0.1)       # a service that does not answer
        await until(lambda: app.hub.error == sondehub.NO_NETWORK)
        assert app.hub._interval == 240
    run(test)


def test_a_whole_flight():
    async def test(app, service, clock):
        switch(app, show=True)
        service.body = json.dumps({"x": other("00000003", "DFM")})
        await until(lambda: app.hub.others)
        start = time.time() - 20_000
        history = [{"type": "DFM", "frequency": 404.5, "datetime": datetime.fromtimestamp(start + i, timezone.utc).isoformat(), "lat": 40.5,
                    "lon": -3.5, "alt": i, "frame": i} for i in range(12_000)]
        service.body = json.dumps(history + [7, {"datetime": "x"}])
        fid = await app.hub.flight("DFM-00000003")
        assert service.requests[-1].path == "/sonde/00000003"
        f, points = app.history.flight(fid)
        assert 4000 < len(points) <= 5001 and points[-1][3] == 11_999 and (f["mine"], f["freq"], f["serial"]) == (0, 404.5e6, "DFM-00000003")
        for status, body in ((200, "[]"), (500, ""), (200, '{"not":"a list"}'), (200, "nonsense")):
            service.status, service.body = status, body
            assert await app.hub.flight("DFM-00000003") is None
        n = len(service.requests)
        assert await app.hub.flight("SOMEBODY") is None and len(service.requests) == n         # only what the list offers
    run(test)


def test_settings_are_kept_private_and_checked(tmp_path):
    async def test(app, service, clock):
        app.hub.set(show=False, callsign="  TEST-STATION " + "x" * 60, radius_km=9999)
        assert app.hub.settings["radius_km"] == 2000 and len(app.hub.settings["callsign"]) == 40
        for bad in ({"show": "yes"}, {"radius_km": float("nan")}, {"callsign": 7}, {"url": "x"}):
            with pytest.raises(ValueError):
                app.hub.set(**bad)
        file = tmp_path / "config" / "websdr" / "sondehub.json"
        assert file.stat().st_mode & 0o77 == 0 and json.loads(file.read_text())["callsign"].startswith("TEST-STATION")
    run(test)


def test_over_the_websocket():
    async def go():
        service = Service()
        server = web.Application()
        server.router.add_route("*", "/{tail:.*}", service.handle)
        s = TestServer(server, host="127.0.0.1")
        await s.start_server()
        app = SondeApp(None, demo=False, sondehub_url=str(s.make_url("")))
        app.manager = manager = DeviceManager(lambda: SyntheticDevice(realtime=False))
        c = TestClient(TestServer(create_shell([app], manager)))
        await c.start_server()
        try:
            ws = await c.ws_connect("/sonde/ws")

            async def get(kind, ok=lambda m: True):
                while True:
                    m = await ws.receive(timeout=20)
                    if m.type == web.WSMsgType.TEXT and (j := json.loads(m.data))["type"] == kind and ok(j):
                        return j
            assert (await get("state"))["hub"]["show"] is False
            await ws.send_json({"type": "home", "lat": 40.4168, "lon": -3.7038})
            service.body = json.dumps({"x": other("T1")})
            await ws.send_json({"type": "hub", "show": True})
            assert (await get("others", lambda m: m["sondes"]))["sondes"][0]["serial"] == "T1"
            service.body = json.dumps([other("T1", ago=120), other("T1", ago=60)])
            await ws.send_json({"type": "hub_flight", "serial": "T1"})
            fid = (await get("hub_flight"))["id"]
            assert len((await (await c.get(f"/sonde/api/flights/{fid}")).json())["points"]) == 2
            await ws.send_json({"type": "hub", "radius_km": "far"})
            await get("error")
            await ws.send_json({"type": "hub", "show": False})
            assert (await get("others"))["sondes"] == []
        finally:
            await c.close()
            await s.close()
        assert app.hub._session is None and app.hub._task is None        # closed with the app
    asyncio.run(go())
