"""The recordings of the DMR calls: from the synthetic signal to the files, what is kept, and the HTTP interface."""
import asyncio
import json
import time
import wave

import numpy as np
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from websdr.apps.dmr import calls as K
from websdr.apps.dmr import synth as S
from websdr.apps.dmr.app import DEFAULT_CHANNEL, HW_OFFSET, DmrApp
from websdr.device import DeviceManager
from websdr.server import create_shell

FS = 1_024_000
OTHER = bytes(27)                       # voice bits that are not the silence of the other slot


class Voice:
    """A vocoder whose samples tell which frame they come from: the number of ones in it."""
    available, reason = True, ""

    def prepare(self):
        pass

    def new_state(self):
        return 1

    def decode(self, _state, frames):
        return np.repeat(np.array([int(f.sum()) for f in frames], np.int16), 160)


def receive(app, symbols):
    iq = S.modulate(symbols, FS, -HW_OFFSET)
    app.configure(DEFAULT_CHANNEL + HW_OFFSET, FS)
    for i in range(0, len(iq), 102400):
        app.process(iq[i:i + 102400])
    app.store.flush()


def samples(path):
    with wave.open(str(path), "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (8000, 1, 2)
        return np.frombuffer(w.readframes(w.getnframes()), "<i2")


def both_slots():
    return S.repeater(S.call(214, 1001, 1.8, extra=S.lc_alias("Ana", 0)), S.call(8, 1011, 3.6, frames=lambda i: OTHER), 72)


def test_both_slots_are_recorded_and_the_other_callback_still_gets_them(tmp_path):
    app = DmrApp(None, vocoder=Voice())
    app.store._folder = tmp_path
    got = []
    app.on_call_audio = lambda call, pcm, rate: got.append((call["slot"], len(pcm), rate))
    receive(app, both_slots())
    recs = {r["slot"]: r for r in app.store.list()}
    assert sorted(recs) == [1, 2] and sorted(got) == [(1, 14400, 8000), (2, 28800, 8000)]
    one, two = (samples(app.store.path(recs[n]["id"])) for n in (1, 2))
    assert (len(one), len(two)) == (14400, 28800) and recs[1]["audio_s"] == 1.8 and recs[2]["audio_s"] == 3.6
    assert len(set(one)) == 1 and len(set(two)) == 1 and one[0] != two[0]
    assert (recs[1]["dst"], recs[1]["src"], recs[1]["group"], recs[1]["cc"], recs[1]["alias"]) == (214, 1001, True, 1, "Ana")
    assert (recs[2]["dst"], recs[2]["src"]) == (8, 1011) and recs[2]["freq_hz"] == DEFAULT_CHANNEL
    assert abs(recs[1]["t_start"] - time.time()) < 60 and recs[1]["duration"] > 1.5
    assert app.store.book()["names"] == {"a 1001": "Ana"}
    assert not list(tmp_path.glob("*.part"))


def test_encrypted_and_switched_off_record_nothing(tmp_path):
    app = DmrApp(None, vocoder=Voice())
    app.store._folder = tmp_path
    pi = bytes([0x21, 0x10, 5, 0x12, 0x34, 0x56, 0x78]) + (77).to_bytes(3, "big")
    receive(app, S.repeater(S.call(77, 1010, 1.8, so=0x40, pi=pi), S.call(214, 1001, 1.8, so=0x40), 40))
    assert len(app.link.calls) == 2 and all(c["encrypted"] for c in app.link.calls)
    assert app.store.list() == [] and not list(tmp_path.iterdir())
    app.store.add({"slot": 1, "t_start": time.time(), "encrypted": True}, np.ones(800, np.int16))       # never, whoever hands it over
    app.store.set(record=False)
    receive(app, both_slots())
    assert app.store.list() == [] and not list(tmp_path.iterdir())
    app.store.set(record=True)
    receive(app, both_slots())
    assert len(app.store.list()) == 2


def test_clones_share_the_store():
    app = DmrApp(None, vocoder=Voice())
    assert app.make_instance(2).store is app.store and len(app.make_instance(3).store.listeners) == 3


def add(store, t, seconds=1.0, slot=1):
    store.add({"slot": slot, "t_start": t, "duration": seconds, "dst": 214, "src": 1001, "group": True, "encrypted": False},
              np.zeros(int(seconds * 8000), np.int16))
    store.flush()
    return next(r["id"] for r in store.list() if r["t_start"] == t)


def test_retention_spares_the_stars(tmp_path, monkeypatch):
    now = [1_000_000.0]
    store = K.CallStore(folder=tmp_path, clock=lambda: now[0])
    old, star, new = (add(store, now[0] - ago) for ago in (900, 800, 60))
    store.mark(star, kept=True)
    gone = []
    store.listeners.append(lambda *m: gone.extend(i for x in m if x["type"] == "recordings_gone" for i in x["ids"]))
    assert len(store.list()) == 3                          # 30 minutes by default
    store.set(minutes=10)
    assert [r["id"] for r in store.list()] == [new, star] and gone == [old] and not (tmp_path / f"{old}.wav").exists()
    with pytest.raises(ValueError):
        store.set(minutes=11)
    # by size and by number, the oldest without a star first
    newer = add(store, now[0] - 30)
    monkeypatch.setattr(K, "MAX_BYTES", 20_000)            # one call of a second fits, two do not
    store.prune()
    assert [r["id"] for r in store.list()] == [newer, star]
    monkeypatch.setattr(K, "MAX_CALLS", 0)
    store.prune()
    assert [r["id"] for r in store.list()] == [star]
    assert store.delete_all() == 0 and store.delete_all(kept_too=True) == 1 and not list(tmp_path.iterdir())


def test_one_that_is_being_played_does_not_expire(tmp_path):
    now = [10_000.0]
    store = K.CallStore(folder=tmp_path, clock=lambda: now[0])
    add(store, now[0], 100.0)
    add(store, now[0], 100.0, slot=2)
    now[0] += 100 + 30 * 60 - 1                     # both are about to expire
    playing = next(r["id"] for r in store.list() if r["slot"] == 1)
    store.mark(playing, heard=True)
    now[0] += 100
    store.prune()
    assert [r["id"] for r in store.list()] == [playing]
    now[0] += 61
    store.prune()
    assert not store.list()


def test_one_call_has_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "MAX_SECONDS", 2)
    store = K.CallStore(folder=tmp_path)
    rid = add(store, time.time(), 5)
    assert len(samples(store.path(rid))) == 16000 and store.list()[0]["audio_s"] == 2


def test_a_restart_finds_them_and_clears_what_a_crash_left(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    store = K.CallStore(demo=False)
    rid = add(store, time.time())
    store.mark(rid, kept=True, heard=True)
    store.name("g 214", " Rescue ")
    store.set(record=False, minutes=60)
    folder = tmp_path / "data" / "websdr" / "dmr"
    for name in ("111_1.wav.part", "111_1.json.part", "222_2.wav", "notes.txt"):
        (folder / name).write_bytes(b"x")
    (folder / "333_1.json").write_text("{broken")
    again = K.CallStore(demo=False)
    (r,) = again.list()
    assert r["id"] == rid and r["kept"] and r["heard"] and r["audio_s"] == 1.0 and r["dst"] == 214
    b = again.book()
    assert (b["record"], b["minutes"], b["names"], b["temporary"]) == (False, 60, {"g 214": "Rescue"}, False)
    assert sorted(p.name for p in folder.iterdir()) == sorted([f"{rid}.json", f"{rid}.wav", "notes.txt"])
    assert (tmp_path / "config" / "websdr" / "dmr.json").stat().st_mode & 0o077 == 0
    # demo reads and writes nothing of the user
    demo = K.CallStore(demo=True)
    assert demo.list() == [] and demo.book()["names"] == {} and str(tmp_path) not in demo.book()["folder"]


def test_names_are_checked():
    store = K.CallStore()
    store.name("r 1001", "x" * 100 + "\n")
    assert store.book()["names"]["r 1001"] == "x" * 40
    store.name("r 1001", "")
    assert store.book()["names"] == {}
    for key in ("a 1", "g ../x", "r 123456789", "__proto__", None):
        with pytest.raises(ValueError):
            store.name(key, "n")


def test_http():
    async def go():
        app = DmrApp(None, vocoder=Voice())
        m = DeviceManager.demo(1)
        app.manager = m
        c = TestClient(TestServer(create_shell([app], m)))
        await c.start_server()
        ws = await c.ws_connect("/dmr/ws")

        async def until(kind):
            while True:
                r = await ws.receive(timeout=5)
                if r.type == WSMsgType.TEXT and (v := json.loads(r.data))["type"] == kind:
                    return v
        first = await until("recordings")
        assert first["recordings"] == [] and first["record"] and first["minutes"] == 30 and first["lengths"] == [10, 30, 60, 120]
        rid = await asyncio.get_running_loop().run_in_executor(None, add, app.store, time.time())
        assert (await until("recording"))["recording"]["id"] == rid           # an open page learns of it without reloading
        r = await c.get(f"/dmr/api/recordings/{rid}.wav", headers={"Range": "bytes=0-3"})
        assert r.status == 206 and await r.read() == b"RIFF" and r.headers["Content-Range"] == "bytes 0-3/16044"
        r = await c.get(f"/dmr/api/recordings/{rid}.wav?download=1")
        assert r.status == 200 and r.headers["Content-Type"] == "audio/wav"
        assert r.headers["Content-Disposition"].startswith('attachment; filename="DMR_') and "_S1_to214_from1001.wav" in r.headers["Content-Disposition"]
        for bad in ("nope", "1_1", "..%2F..%2Fetc%2Fpasswd", rid + "x"):
            assert (await c.get(f"/dmr/api/recordings/{bad}.wav")).status == 404
            assert (await c.delete(f"/dmr/api/recordings/{bad}")).status == 404
            assert (await c.post(f"/dmr/api/recordings/{bad}", json={"kept": True})).status == 404
        evil = {"Origin": "http://evil.example"}
        for req in (c.delete(f"/dmr/api/recordings/{rid}", headers=evil), c.post(f"/dmr/api/recordings/{rid}", json={"kept": True}, headers=evil),
                    c.post("/dmr/api/recordings/delete", json={"kept": True}, headers=evil), c.post("/dmr/api/names", json={"key": "g 1", "name": "x"}, headers=evil),
                    c.post("/dmr/api/recordings/settings", json={"record": False}, headers=evil)):
            assert (await req).status == 403
        assert app.store.list()[0]["kept"] is False and app.store.book()["record"] and app.store.book()["names"] == {}
        assert (await c.post(f"/dmr/api/recordings/{rid}", json={"kept": "yes"})).status == 400
        assert (await (await c.post(f"/dmr/api/recordings/{rid}", json={"kept": True})).json())["kept"] is True
        assert (await (await c.post("/dmr/api/recordings/delete", json={})).json())["deleted"] == 0
        assert (await c.post("/dmr/api/recordings/settings", json={"minutes": 7})).status == 400
        assert (await (await c.post("/dmr/api/recordings/settings", json={"minutes": 120})).json())["minutes"] == 120
        assert (await c.post("/dmr/api/names", json={"key": "x", "name": "y"})).status == 400
        assert (await (await c.post("/dmr/api/names", json={"key": "g 214", "name": "Rescue"})).json())["names"] == {"g 214": "Rescue"}
        assert len((await (await c.get("/dmr/api/recordings")).json())["recordings"]) == 1
        assert (await c.delete(f"/dmr/api/recordings/{rid}")).status == 200 and app.store.list() == []
        await ws.close()
        await c.close()
    asyncio.run(asyncio.wait_for(go(), 40))
