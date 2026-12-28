"""LR-FHSS: frames against the encoder of Semtech, a real capture, and the receiver with synthetic signals."""
from pathlib import Path

import numpy as np
import pytest

from websdr import native
from websdr.apps.lora import lrfhss as L
from websdr.apps.lora.lrfhss_rx import Receiver
from websdr.apps.lora.lrfhss_synth import FhssDemo, Frame, noise

# "cr grid bandwidth headers hop_sequence payload" -> "bits hops frame table", from lr_fhss_mac.c of Semtech
SEMTECH = [
    ("3 1 2 3 77 00112233445566778899aabbcc", "736 11 0e58d6586e8b03de654dc8ec1803839a35971bb2c0f7995266bf0320e0c59c6d4eecb03de654bbbfc8c47cf74c18f53fb9204bdecb7188c8dfc3033234700dcc0436d6908f17f07100ad2cf5f08b406bc29ecf9e7d29c0718f6b1179 -3,-9,5,-11,6,7,-2,15,-17,1,-12"),
    ("1 0 8 2 300 4c696e6b2074657374", "375 5 10998923788b03de65450c311ab204aa266afe22c0f79951cb4c669d90547de46a60e017854ddb8e6d25a3825acaec -18,24,-17,-3,-22"),
    ("0 1 5 1 511 ff", "152 2 38f541939dcb03de6569455d088f8250609045 -42,20"),
    ("2 1 9 4 0 0102030405060708090a", "670 9 38fa458a7b4b03de6571e61852e30eb2d540bed2c0f7995cf1c63489d3afb5506fb0b03de65779508c6a74e3291639ec2c0f7995d6d021198c2179f6e5bdfd4c87d9c5e12410860dc281e8bcd6b2279322523ad4 2,-139,-8,197,98,-91,-202,100,-90"),
    ("1 0 7 3 383 deadbeef", "427 5 3b7268785f4b03de654a9bac1eb8ced09a1f17c2c0f79953b26f028e3397378f4df0b03de654ce8bc8afc800261eb9a62b041327b120 4,7,-2,13,-1"),
]
DR8, DR9 = L.DATA_RATES["EU868 DR8"], L.DATA_RATES["EU868 DR9"]


@pytest.fixture(params=[True, False], ids=["c", "numpy"])
def lib(request, monkeypatch):
    if request.param and native.wait("lrfhss") is None:
        pytest.skip("no C compiler, or WEBSDR_NATIVE=0")
    monkeypatch.setattr(native, "ON", request.param)
    return request.param


def receive(x, fs, off=0.0, chunk=None):
    r, out = Receiver(fs, 0.0, (off,), t0=0.0), []
    chunk = chunk or int(fs // 20)
    for i in range(0, len(x), chunk):
        out += r.process(x[i:i + chunk])
    return out, r


def scene(frames, fs, es_n0_db, tail=0.25, seed=0):
    x = noise(int((max(f.t0 + f.duration for f in frames) + tail) * fs), fs, es_n0_db, seed)
    for f in frames:
        f.add(x, 0.0, fs)
    return x


@pytest.mark.parametrize("case,want", SEMTECH)
def test_same_as_semtech(case, want):
    cr, grid, bw, headers, hop, payload = case.split()
    bits, hops, frame, table = want.split()
    p = L.Params(int(cr), int(bw), int(grid), int(headers), int(hop))
    got = L.encode(bytes.fromhex(payload), p)
    assert sum(map(len, got)) == int(bits) and len(got) == int(hops)
    assert L.to_bytes(np.concatenate(got)).hex() == frame
    f = -np.array([int(v) for v in table.split(",")]) * L.GRID_HZ[p.grid] - (1 + p.n_grid % 2) * (4 if p.grid else 26) * L.BIT_RATE
    f[:p.headers] += [L.BIT_RATE / 2 * ((p.headers - i) % 2 == 0) for i in range(p.headers)]
    assert np.allclose(L.hop_offsets(p, int(hops) - p.headers)[4 - p.headers:], f)
    assert L.airtime_ms(len(payload) // 2, p.cr, p.headers) == pytest.approx(int(bits) * 2.048)


def test_decoding_corrects_errors(lib):
    r = np.random.default_rng(5)
    for cr, flips in ((0, 2), (1, 6), (2, 14), (3, 40)):
        payload = r.integers(0, 256, 30, np.uint8).tobytes()
        soft = 1 - 2.0 * L.encode_data(payload, cr)
        soft[np.linspace(3, len(soft) - 3, flips).astype(int)] *= -0.5
        d = L.decode_data(soft, 30, cr)
        assert d["crc_ok"] and d["payload"] == payload
    p = L.Params(1, 8, 0, 2, 300)
    soft = 1 - 2.0 * L.header_bits(p, 99, 1)
    soft[[5, 20, 35, 80, 95, 110]] *= -1
    h = L.decode_header(soft)
    assert h["params"] == p and h["length"] == 99 and h["index"] == 1
    assert L.decode_header(-soft) is None


def test_real_capture():
    """A frame sent by an SX1261 (see NOTICE.md)."""
    z = np.load(Path(__file__).parent / "data" / "lrfhss_sx1261_dr9.npz")
    s = lambda v: ((v.astype(np.int16) & 15) ^ 8) - 8.0
    x = (s(z["iq"] >> 4) + 1j * s(z["iq"])).astype(np.complex64)
    fs = int(z["fs"])
    x = np.concatenate((x, np.zeros(fs // 4, np.complex64))) + 0.05 * noise(len(x) + fs // 4, fs, 20)
    (p,), _ = receive(x, fs)
    assert p["decoded"]["crc_ok"] and p["decoded"]["payload_hex"] == "360e006b7d44203b29"
    assert p["data_rate"] == "EU868 DR9" and p["headers_ok"] == p["headers"] == 2 and p["decoded"]["corrected"] == 0


@pytest.mark.parametrize("fs", [1_024_000, 1_920_000])
def test_receives_at_low_snr(lib, fs):
    payload = b"LR-FHSS weak one"
    f = Frame(payload, L.Params(*DR8, 211), freq_hz=150e3, t0=0.2, device_offset=-3, cfo_hz=-180.0, clock_ppm=20)
    (p,), r = receive(scene([f], fs, 4.0), fs, 150e3)
    assert p["decoded"]["crc_ok"] and bytes.fromhex(p["decoded"]["payload_hex"]) == payload
    assert p["hop_id"] == 211 and p["cr"] == "1/3" and p["device_offset"] == -3 and abs(p["cfo_hz"] + 180) < 5
    assert abs(p["snr_db"] - 4) < 1.5 and abs(p["t"] - 0.2) < 0.003 and abs(p["rssi_dbfs"]) < 1.5
    assert len(p["hops"]) == 3 + len(L.fragments(16, 3)) and p["_map"]["u8"].max() > 40
    assert not r.jobs


def test_wide_grid():
    f = Frame(b"US915", L.Params(*L.DATA_RATES["US915 DR6"], 300), t0=0.1, device_offset=7, cfo_hz=90.0)
    (p,), r = receive(scene([f], 1_920_000, 9.0), 1_920_000)
    assert p["decoded"]["crc_ok"] and p["decoded"]["payload_ascii"] == "US915" and p["grid_hz"] == 25390.625 and p["device_offset"] == 7
    assert p["data_rate"] == "US915 DR6"


def test_several_at_once_and_lost_hops():
    fs = 500_000
    fr = [Frame(bytes([k]) * 12, L.Params(*(DR9 if k % 2 else DR8), 40 * k + 3), t0=0.1 + 0.2 * k, amp=10 ** (-k / 4), device_offset=k, seed=k,
                lost=(0, 2, 5) if k == 2 else ()) for k in range(4)]                     # number 2: only its second header and one fragment less
    got, _ = receive(scene(fr, fs, 26.0), fs)
    assert sorted(p["decoded"]["payload_hex"][:2] for p in got if p["decoded"]["crc_ok"]) == ["00", "01", "02", "03"]
    p = next(p for p in got if p["decoded"]["payload_hex"].startswith("02"))
    assert p["headers_ok"] == 1 and sum(not h["ok"] for h in p["hops"] if h["kind"] == "data") == 1


def test_blocks_do_not_matter():
    fs = 1_024_000
    x = scene([Frame(b"any size of block", L.Params(*DR9, 9), t0=0.15)], fs, 8.0)
    a, b = receive(x, fs)[0], receive(x, fs, chunk=7_001)[0]
    assert len(a) == len(b) == 1 and a[0]["decoded"] == b[0]["decoded"] and a[0]["t"] == pytest.approx(b[0]["t"], abs=1e-6)


def test_noise_gives_nothing():
    assert receive(noise(3 * 1_024_000, 1_024_000, 0.0, 8), 1_024_000)[0] == []


def test_search_c_like_numpy(monkeypatch):
    if native.wait("lrfhss") is None:
        pytest.skip("no C compiler, or WEBSDR_NATIVE=0")
    r = Receiver(1_024_000, 0.0, t0=0.0)
    g = np.random.default_rng(1)
    for ch in (300, 1500):                                                                # in one piece and shared among threads
        x = (g.standard_normal((228, ch)) + 1j * g.standard_normal((228, ch))).astype(np.complex64)
        monkeypatch.setattr(native, "ON", True)
        a = r._correlate(x, 100)
        monkeypatch.setattr(native, "ON", False)
        assert np.allclose(a, r._correlate(x, 100), atol=1e-5)


def test_demo_is_a_function_of_the_index():
    d, fs = FhssDemo(), 1_024_000
    a = d.render(868.1e6, fs, np.arange(700_000, 900_000))
    b = np.concatenate([FhssDemo().render(868.1e6, fs, np.arange(i, i + 50_000)) for i in range(700_000, 900_000, 50_000)])
    assert np.abs(a).max() > 0.01 and np.allclose(a, b, atol=1e-4)
