"""The encryption algorithm (KSG number) that a network or a direct mode transmission names."""
import json

import numpy as np
import pytest

from tetra_sdr import cli, synth as sy
from tetra_sdr.decoder import Decoder
from tetra_sdr.mac import MacParser, ksg_name
from websdr.apps.tetra.networks import Networks
from websdr.keep import Keep


def _decode(iq):
    events, dec = [], None
    dec = Decoder(events.append)
    n = 262_144 - 262_144 % 25
    cli.run_stream([iq[i:i + n] for i in range(0, len(iq), n)], 1_800_000, 250_000, dec, status_every=0)
    return dec.state, events


def _parse(payload):
    return MacParser().tmo_mac(sy.mac_resource(0x777, payload, 268), 1)[0].fields


def test_names():
    assert [ksg_name(k) for k in (0, 1, 2, 3, 6)] == ["TEA1", "TEA2", "TEA3", "TEA4", "TEA7"]
    assert "proprietary" in ksg_name(8) and "reserved" in ksg_name(7)


def test_bits_written_by_hand():
    """Not made with the generator: D-LOCATION UPDATE REJECT, ITSI attach (011), cause 01111, ciphering on, KSG 0001, class 3, O-bit 0."""
    payload = np.array([int(c) for c in "0010" "001" "0111" "011" "01111" "1" "0001" "1" "00000" "0"], np.uint8)
    f = _parse(payload)
    assert (f["mm"], f["ksg"], f["security_class"]) == ("D-LOCATION-UPDATE-REJECT", 1, 3) and "key_number" not in f
    sync = "1100" "00" "00" "1" "0" "00" "00" "00101" "10" + "0" * 29 + "0" "0010" "00100"
    s = MacParser().sync_pdu(np.array([int(c) for c in sync], np.uint8))
    assert (s["ksg"], s["key_number"], s["air_interface_encryption"]) == (2, 5, 2)


@pytest.mark.parametrize("make", [sy.location_reject, sy.location_command, sy.location_accept, sy.otar_cckx, lambda k: sy.otar_cckx(k, True)])
def test_messages(make):
    for ksg in range(16):
        assert _parse(make(ksg))["ksg"] == ksg


def test_class_2_has_a_key_number():
    f = _parse(sy.location_command(0, 2, 9))
    assert (f["ksg"], f["security_class"], f["key_number"]) == (0, 2, 9)


def test_nothing_is_invented():
    for pdu in (sy.location_reject(None), sy.location_command(None), sy.location_accept(None), sy.mm_pdu(0, sy.b(0, 4), sy.b(0xFFFF, 16)),
                sy.mm_pdu(7), sy.mm_pdu(7, sy.b(0x1FF, 9)), sy.mm_pdu(5, sy.b(0xFF, 8)), sy.mm_pdu(12, sy.b(0xFFFFFF, 24))):
        assert "ksg" not in _parse(pdu)
    hidden = sy.mac_resource(0x777, sy.location_reject(1), 268)
    hidden[4:6] = 1, 0                             # encrypted message: what is inside cannot be read
    assert "ksg" not in MacParser().tmo_mac(hidden, 1)[0].fields


def test_network_from_the_air():
    st, ev = _decode(sy.make_downlink(seconds=3.0, snr_db=-3, enc=1, security=3, mm=sy.location_reject(1)))
    assert (st.encryption_on_cell, st.security_class, st.ksg) == (True, "3", 1) and st.ksg_time
    assert any("TEA2" in e.text and "REJECT" in e.text for e in ev)
    st, _ = _decode(sy.make_downlink(seconds=3.0, snr_db=-3, enc=1, security=2))
    assert (st.encryption_on_cell, st.security_class, st.ksg) == (True, "2", None)
    st, _ = _decode(sy.make_downlink(seconds=3.0, snr_db=-3))
    assert (st.encryption_on_cell, st.security_class, st.ksg) == (False, None, None)


def test_direct_mode_from_the_air():
    st, ev = _decode(sy.make_dmo_sync(enc=2, ksg=2, sckn=7))
    assert (st.encryption_on_cell, st.security_class, st.ksg, st.key_number) == (True, "2-A", 2, 7)
    assert any("encryption=ON (TEA3)" in e.text for e in ev)
    st, _ = _decode(sy.make_dmo_sync())
    assert (st.encryption_on_cell, st.security_class, st.ksg, st.key_number) == (False, None, None, None)


def _net(**kw):
    return {"mode": "TMO", "mcc": 214, "mnc": 9, "encryption": True, "security_class": None, "ksg": None, "algorithm": None, "key_number": None,
            "ksg_time": None, "source": "RTL-SDR", **kw}


def test_remembered_for_each_network(tmp_path):
    path = tmp_path / "networks.json"
    make = lambda: Networks(Keep(path, {"networks": {}}))  # noqa: E731
    n = make()
    n.recall(_net())
    n.recall(_net(ksg=3, algorithm="TEA4", ksg_time=9.0, source="demo"))
    n.recall(_net(ksg=3, algorithm="TEA4", ksg_time=9.0, mode="DMO"))
    assert not path.exists()
    n.recall(_net(ksg=1, algorithm="TEA2", security_class="3", ksg_time=1000.0))
    again, other = _net(), _net(mnc=8)
    n = make()                                     # after a restart
    n.recall(again)
    n.recall(other)
    assert (again["algorithm"], again["security_class"], again["ksg_time"]) == ("TEA2", "3", 1000.0) and other["ksg"] is None
    n.recall(_net(ksg=1, algorithm="TEA2", ksg_time=1500.0))
    assert json.loads(path.read_text())["networks"]["214-9"]["ksg_time"] == 1000.0       # not written all the time
    n.recall(_net(ksg=4, algorithm="TEA5", ksg_time=1600.0))                             # the network changed it
    assert json.loads(path.read_text())["networks"]["214-9"]["algorithm"] == "TEA5"
