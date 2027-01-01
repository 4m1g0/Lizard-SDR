"""Radiosondes: the history of flights on disk."""
import asyncio
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from websdr.apps.sonde.app import SondeApp
from websdr.apps.sonde.history import History
from websdr.server import create_shell
from websdr.device import DeviceManager, SyntheticDevice

RADIO = SimpleNamespace(kind="rtl")


def point(t, alt=1000.0, lat=40.4, lon=-3.7):
    return [t, lat, lon, alt, 10.0, 90.0, 5.0, -10.0, 40.0, 500.0]


def add(h, serial="S1234567", t=1000.0, alt=1000.0, wall=None, frame=1):
    h.add(serial, "RS41", "RS41-SG", 403e6, point(t, alt), frame, t if wall is None else wall)


def feed(app, frames, device=RADIO):
    """Decoded frames as the receiver of the app would give them."""
    app.device = device
    app.rx = SimpleNamespace(process=lambda iq: frames)
    return app.process(None)


def frame(t, serial="S1234567", alt=1000.0, **more):
    return {"type": "RS41", "serial": serial, "ecc": 0, "t": t, "lat": 40.4, "lon": -3.7, "alt": alt, "speed": 3.0, "course": 10.0, "climb": 5.0,
            "freq": 403e6, "frame": 1, "sats": 9, **more}


def test_a_flight_survives_a_restart(tmp_path):
    h = History(tmp_path)
    for i in range(100):
        add(h, t=1000.0 + i, alt=1000.0 + 5 * i, wall=5000.0 + i)
    h.flush()
    (f,) = History(tmp_path).flights()                      # a new process, nothing closed: as after a crash
    assert (f["serial"], f["type"], f["subtype"], f["samples"], f["mine"]) == ("S1234567", "RS41", "RS41-SG", 100, 1)
    assert (f["first"], f["last"], f["max_alt"], f["alt"], f["heard"]) == (1000.0, 1099.0, 1495.0, 1495.0, 5000.0)
    _, points = History(tmp_path).flight(f["id"])
    assert len(points) == 100 and points[3] == point(1003.0, 1015.0)


def test_the_writer_thread_writes_by_itself_and_add_never_waits(tmp_path):
    h = History(tmp_path, wait=0.05)
    add(h)
    end = time.time() + 5
    while not History(tmp_path).flights() and time.time() < end:
        time.sleep(0.02)
    assert len(History(tmp_path).flights()) == 1
    with h._lock:                                           # the disk is busy
        began = time.monotonic()
        for i in range(1000):
            add(h, t=1001.0 + i)
        assert time.monotonic() - began < 0.2


def test_the_same_sonde_after_the_gap_is_another_flight(tmp_path):
    h = History(tmp_path)
    add(h, t=1000)
    add(h, t=1000 + 7200, wall=1100)                        # by its clock: still the same
    add(h, t=1000 + 7200 + 7201, wall=1200)                 # its clock jumped
    add(h, t=1000 + 7200 + 7202, wall=1200 + 7201)          # nothing heard for long, whatever its clock says
    h.flush()
    assert sorted(f["samples"] for f in h.flights()) == [1, 1, 2]


def test_limits_of_number_and_size(tmp_path):
    h = History(tmp_path / "n", max_flights=3)
    for i in range(5):
        add(h, serial=f"S{i}", t=1000 + i)
        h.flush()
    assert {f["serial"] for f in h.flights()} == {"S2", "S3", "S4"}
    assert h.flight(1) is None
    h = History(tmp_path / "s", max_bytes=100_000)
    for i in range(6):
        for k in range(500):
            add(h, serial=f"S{i}", t=1000.0 + k)
        h.flush()
    left = {f["serial"] for f in h.flights()}
    assert "S5" in left and "S0" not in left and len(left) < 6


def test_download_does_not_replace_what_was_received(tmp_path):
    h = History(tmp_path)
    add(h, t=1100, alt=5000)
    fid = h.downloaded("S1234567", "RS41", 404e6, [(point(1000.0 + i, i), 1000 + i) for i in range(200)])
    f, points = h.flight(fid)
    assert len(h.flights()) == 1 and f["mine"] == 1 and f["freq"] == 403e6
    assert [p[3] for p in points if p[0] == 1100] == [5000] and len(points) == 200           # its second is taken from here
    assert {p[3] for p in points if p[0] != 1100} == {float(i) for i in range(200) if i != 100}
    add(h, t=1150.2, alt=6000)                              # what arrives later takes its place
    f, points = h.flight(fid)
    assert [p[3] for p in points if 1150 <= p[0] < 1151] == [6000]
    other = h.downloaded("T1", "RS41", None, [(point(50.0), None)])
    assert h.flight(other)[0]["mine"] == 0


def test_a_disk_that_fails_is_shown_and_retried(tmp_path):
    target = tmp_path / "x"
    target.write_text("a file, not a folder")
    h = History(target)
    add(h)
    h.flush()
    assert h.error and "Flight history" in h.error
    target.unlink()
    h.flush()
    assert h.error is None and len(h.flights()) == 1


def test_app_records_what_the_radio_hears_and_never_synthetic(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    now = time.time()
    app = SondeApp(None, demo=False)
    feed(app, [frame(now, "FAKE0001")], SimpleNamespace(kind="synthetic"))
    feed(app, [frame(now, "FAKE0002")], None)
    app.history.flush()
    assert not (tmp_path / "websdr").exists()
    feed(app, [frame(now, "REAL0001")])
    app.history.flush()
    assert (tmp_path / "websdr" / "sonde" / "flights.db").exists()
    assert [f["serial"] for f in SondeApp(None, demo=False).history.flights()] == ["REAL0001"]


def test_demo_history_is_temporary_and_shared_by_the_clones(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    app = SondeApp(None)
    second = app.make_instance(2)
    assert second.history is app.history and second.hub is app.hub
    feed(app, [frame(time.time())], SimpleNamespace(kind="synthetic"))
    assert len(second.history.flights()) == 1 and not (tmp_path / "websdr").exists()
    assert tmp_path not in app.history._folder.parents


def test_http_list_open_export_delete_and_clear():
    async def go():
        app = SondeApp(None)
        manager = DeviceManager(lambda: SyntheticDevice(realtime=False))
        app.manager = manager
        c = TestClient(TestServer(create_shell([app], manager)))
        await c.start_server()
        try:
            serial = '<i>/../"x'                                # from the air or the network
            app.tracker.home = (40.0, -3.7, 600.0)
            t = time.time() - 1000
            for i, alt in enumerate((1000.0, 30000.0, 20000.0)):
                app.history.add(serial, "RS41", None, 403e6, point(t + i, alt), i, t + i)
            (f,) = (await (await c.get("/sonde/api/flights")).json())["flights"]
            assert f["serial"] == serial and f["max_alt"] == 30000 and f["distance_km"] == 44.5 and f["bearing"] == 0
            d = await (await c.get(f"/sonde/api/flights/{f['id']}")).json()
            assert len(d["points"]) == 3 and d["burst"]["alt"] == 30000
            for ext in ("csv", "gpx", "kml"):
                r = await c.get(f"/sonde/api/flights/{f['id']}.{ext}")
                body = await r.text()
                assert r.status == 200 and r.headers["Content-Disposition"] == f'attachment; filename="sonde__i_.._x.{ext}"'
                if ext != "csv":
                    assert ET.fromstring(body.encode()) is not None and "Burst" in body
            await app.command(None, {"type": "clear"})
            assert len((await (await c.get("/sonde/api/flights")).json())["flights"]) == 1
            assert (await c.get("/sonde/api/flights/999")).status == 404
            assert (await c.get("/sonde/api/flights/" + "9" * 40)).status == 404
            assert (await c.delete("/sonde/api/flights/999")).status == 404
            assert (await c.delete(f"/sonde/api/flights/{f['id']}")).status == 200
            assert (await (await c.get("/sonde/api/flights")).json())["flights"] == []
        finally:
            await c.close()
    asyncio.run(go())


def test_shutdown_writes_what_is_waiting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    app = SondeApp(None, demo=False)
    feed(app, [frame(time.time())])
    app.device = None
    asyncio.run(app.shutdown())
    assert len(History(tmp_path / "websdr" / "sonde").flights()) == 1
