import numpy as np
import pytest

from tetra_sdr.decoder import Event
from tetra_sdr.web.hub import Hub
from tetra_sdr.web.store import SAMPLE_RATE, ChannelBuffer

R = SAMPLE_RATE


def tone(seconds, value=1000):
    return np.full(int(round(seconds * R)), value, dtype=np.int16)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def drive(hub, lis, clock, seconds, step=0.1, feed=None):
    """Advance the fake clock, calling `feed(t)` (producer) and lis.poll each step. Returns list of chunks."""
    got = []
    for _ in range(int(round(seconds / step))):
        clock.t += step
        if feed:
            feed(clock.t)
        got += lis.poll(clock.t)
    return got


# --------------------------------------------------------------------------------- store

def test_read_skips_gaps():
    b = ChannelBuffer()
    b.publish("a", 100.0, tone(1.0, 1), final=True)
    b.publish("b", 105.0, tone(1.0, 2), final=True)
    pcm, cur = b.read(100.0, 10)
    assert len(pcm) == R and pcm[0] == 1 and cur == pytest.approx(101.0)
    pcm, cur = b.read(cur, 10)            # cursor in the gap -> jumps to the next segment
    assert len(pcm) == R and pcm[0] == 2 and cur == pytest.approx(106.0)
    assert b.read(cur, 10) == (None, cur)
    assert b.live_end() == pytest.approx(106.0)
    assert b.unheard(101.0) == pytest.approx(1.0)
    assert b.first_unheard_start(101.0) == pytest.approx(105.0)
    assert b.first_unheard_start(106.0) is None


def test_read_chunks_and_growing_segment():
    b = ChannelBuffer()
    b.publish("a", 10.0, tone(0.5, 7))
    pcm, cur = b.read(10.0, 0.1)
    assert len(pcm) == 800 and cur == pytest.approx(10.1)
    pcm, cur = b.read(10.1, 5)
    assert len(pcm) == 3200 and cur == pytest.approx(10.5)
    assert b.read(cur, 5) == (None, cur)  # non-final: wait for more
    b.publish("a", 10.0, tone(0.25, 8))    # later publish appends to the same segment
    pcm, cur2 = b.read(cur, 5)
    assert len(pcm) == 2000 and pcm[0] == 8 and cur2 == pytest.approx(10.75)
    b.publish("a", 10.0, None, final=True)
    assert b.timeline(0)[0]["final"] is True


def test_buffer_grows_past_initial_capacity():
    b = ChannelBuffer()
    for i in range(30):
        b.publish("long", 0.0, tone(5.0, i))
    pcm, _ = b.read(149.9, 1)
    assert pcm[0] == 29 and len(pcm) == 800


def test_undecodable_segment_in_timeline_but_not_read():
    b = ChannelBuffer()
    b.publish("a", 100.0, tone(1.0, 1), final=True)
    b.publish("enc", 102.0, None, ok=False, duration=3.0, final=True,
              call={"group": 5, "talker": 9, "encrypted": True})
    b.publish("c", 106.0, tone(1.0, 3), final=True)
    pcm, cur = b.read(101.0, 10)
    assert pcm[0] == 3 and cur == pytest.approx(107.0)   # skipped the undecodable one
    assert b.unheard(100.0) == pytest.approx(2.0)
    tl = b.timeline(0)
    enc = [s for s in tl if s["sid"] == "enc"][0]
    assert enc["ok"] is False and enc["end"] == pytest.approx(105.0) and enc["encrypted"] and enc["group"] == 5
    assert b.live_end() == pytest.approx(107.0)


def _wav(path, pcm):
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(R)
        w.writeframes(pcm.astype("<i2").tobytes())


def test_saved_audio_leaves_the_memory_and_is_still_heard(tmp_path):
    b = ChannelBuffer(retention=1e6, ram=60)
    for i in range(3):
        b.publish(f"s{i}", 100.0 + 10 * i, tone(2, i + 1), final=True)
    _wav(tmp_path / "0.wav", tone(2, 1)), _wav(tmp_path / "1.wav", tone(1, 2))
    b.offload("s0", tmp_path / "0.wav")
    b.offload("s1", tmp_path / "1.wav")                       # not the same audio: stays in memory
    assert [s.buf is None for s in b._segs] == [True, False, False]
    assert b.restore("log9", 50.0, 2.0, tmp_path / "0.wav", {"group": 7}) and not b.restore("log8", 100.0, 2.0, None, {})
    pcm = b.segment_audio(0, 200)
    assert [int(pcm[i * 2 * R]) for i in range(4)] == [1, 1, 2, 3] and len(pcm) == 8 * R
    b.publish("s0", 100.0, tone(1, 9), final=True)            # more of a call that was taken for finished
    assert b._by_sid["s0"].n == 3 * R and b._by_sid["s0"].path is None
    b.publish("enc", 130.0, tone(2), final=True, call={"encrypted": True})
    b.prune(1000.0)                                           # what is in no file goes after ``ram`` s, except the mark of an encrypted one
    assert [(s.sid, s.ok) for s in b._segs] == [("log9", True), ("enc", False)] and b._by_sid["enc"].end == 132.0
    (tmp_path / "0.wav").unlink()
    b.drop_missing()
    assert [s.sid for s in b._segs] == ["enc"] and b.segment_audio(0, 200).size == 0


def test_the_bars_show_all_that_is_kept_and_join_what_touches():
    now = [1_000_000.0]
    hub = Hub(retention=1e11, clock=lambda: now[0])
    lis = hub.new_listener()
    assert hub.snapshot(lis)["span"] == 300
    for i in range(2000):
        hub.restore("TS1", f"log{i}", now[0] - 40_000 + 20 * i, 4.0, None if i % 2 else "x.wav", {"encrypted": bool(i % 2)})
    s = hub.snapshot(lis)
    segs = s["channels"][0]["segments"]
    assert s["span"] == 40_000 and len(segs) < 320 and sum(x["n"] for x in segs) == 2000 and segs[0]["ok"] and not segs[0]["encrypted"]
    hub.set_retention(600)
    assert hub.snapshot(lis)["span"] <= 600


def test_recent_calls_say_where_their_audio_is():
    from types import SimpleNamespace
    clock = Clock(5000.0)
    hub = Hub(clock=clock)
    def setup(cid, t, enc=False):
        hub.on_event(SimpleNamespace(kind="call", t=t, text="", data={"cmce": "D-SETUP", "call_id": cid, "ssi": 7, "calling_party_ssi": 8, "timeslot_assigned": 4, "encryption_flag": enc}))
    setup(1, 5000.0)
    hub.publish_audio(2, "a", 5000.2, tone(2), final=True)
    hub.publish_audio(2, "b", 5004.0, tone(2), final=True)
    hub.on_event(SimpleNamespace(kind="call", t=5007.0, text="", data={"cmce": "D-RELEASE", "call_id": 1}))
    clock.t = 5100.0
    setup(1, 5100.0)                                          # the network uses the number again
    hub.restore("TS3", "log1", 4000.0, 3.0, "x.wav", {"group": 5, "talker": 6})
    calls = hub.snapshot(hub.new_listener())["calls"]
    assert [(c["t"], c["group"], c["tn"], c["play"] and c["play"]["start"]) for c in calls] == [
        (5100.0, 7, 2, None), (5004.0, 7, 2, 5004.0), (5000.2, 7, 2, 5000.2), (4000.0, 5, 3, 4000.0)]


def test_retention_pruning():
    b = ChannelBuffer(retention=60)
    b.publish("old", 100.0, tone(1.0), final=True)
    b.publish("new", 190.0, tone(1.0), final=True)
    b.prune(200.0)
    assert [s["sid"] for s in b.timeline(0)] == ["new"]
    b.prune(260.0)
    assert b.timeline(0) == []


def test_segments_kept_ordered_by_start():
    b = ChannelBuffer()
    b.publish("late", 20.0, tone(1.0, 2), final=True)
    b.publish("early", 10.0, tone(1.0, 1), final=True)
    assert [s["sid"] for s in b.timeline(0)] == ["early", "late"]
    assert b.read(0.0, 1)[0][0] == 1


# --------------------------------------------------------------------------------- listener

def make(clock=None):
    clock = clock or Clock()
    hub = Hub(carrier="400.000 MHz", retention=1800, clock=clock)
    return hub, clock


def total(chunks):
    return sum(len(p) for _, _, p in chunks) / R


def test_backlog_on_channel_switch_while_other_kept_recording():
    hub, clock = make()
    lis = hub.new_listener()                          # joins at t=1000

    def feed(t):                                      # both channels produce 1 s of audio per second
        for tn, val in ((1, 11), (2, 22)):
            hub.publish_audio(tn, f"s{tn}", 1000.0, tone(0.1, val))
    feed(clock.t)
    lis.select("TS1")
    got = drive(hub, lis, clock, 3.0, feed=feed)
    assert {c for c, _, _ in got} == {"TS1"} and all(p[0] == 11 for _, _, p in got)
    assert total(got) == pytest.approx(3.0, abs=0.5)
    gen = lis.gen
    lis.select("TS2")                                 # TS2 was recording the whole time -> backlog from join
    assert lis.gen > gen
    got = drive(hub, lis, clock, 0.5, feed=None)
    assert got and got[0][0] == "TS2" and got[0][1] == pytest.approx(1000.0) and got[0][2][0] == 22
    # paced: never more than elapsed + lead
    assert total(got) <= 0.5 + 0.4 + 0.11
    assert hub.snapshot(lis)["channels"][0]["unheard"] > 0   # TS1 has audio recorded after the cursor too


def test_live_jump_and_mark_heard():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(10.0, 5), final=True)
    lis = hub.new_listener()
    lis.select("TS1", "live")
    assert lis.cursor("TS1") == pytest.approx(1010.0)
    assert drive(hub, lis, clock, 1.0) == []          # nothing newer than the live edge
    lis.select("TS1")                                 # backlog = cursor, which is already live
    lis2 = hub.new_listener()
    lis2.join = 1000.0
    assert hub.snapshot(lis2)["channels"][0]["unheard"] == pytest.approx(10.0)
    lis2.mark_heard("TS1")
    assert hub.snapshot(lis2)["channels"][0]["unheard"] == 0
    lis2.select("TS1", "backlog")
    lis2.seek("TS1", 1002.0)
    lis2.live()
    assert lis2.cursor("TS1") == pytest.approx(1010.0)


def test_rewind_back():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, np.arange(20 * R, dtype=np.int16) % 1000, final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.select("TS1")
    got = drive(hub, lis, clock, 5.0)
    play_end = got[-1][1] + len(got[-1][2]) / R        # cursor after everything sent
    played = clock.t - 1000.0                          # nothing sent before clock started at 1000
    lis.back(3.0)
    # cursor = playhead (play_end minus not-yet-played lead) - 3 s
    expect = play_end - (play_end - 1000.0 - played if play_end - 1000.0 > played else 0.0) - 3.0
    assert lis.cursor("TS1") == pytest.approx(expect, abs=0.15)
    got = drive(hub, lis, clock, 0.2)
    assert got and got[0][1] == pytest.approx(expect, abs=0.15)


def test_auto_switch_after_silence():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(2.0, 1), final=True)
    hub.publish_audio(2, "b", 1001.0, tone(2.0, 2), final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.set_auto(True, 3.0)
    lis.select("TS1")
    got = drive(hub, lis, clock, 2.5)                 # TS1 plays its 2 s
    assert {c for c, _, _ in got} == {"TS1"} and lis.current == "TS1"
    got = drive(hub, lis, clock, 1.0)                 # silent < 3 s: stays
    assert lis.current == "TS1"
    got = drive(hub, lis, clock, 4.0)
    assert lis.current == "TS2"
    assert got and got[0][0] == "TS2" and got[0][2][0] == 2
    # no more unheard anywhere -> stays on TS2 and does not flap
    drive(hub, lis, clock, 8.0)
    assert lis.current == "TS2"


def test_auto_switch_picks_oldest_unheard_and_ignores_tiny_backlog():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(1.0, 1), final=True)
    hub.publish_audio(2, "b", 1003.0, tone(0.2, 2), final=True)    # < 0.3 s: not worth switching
    hub.publish_audio(3, "c", 1005.0, tone(1.0, 3), final=True)
    hub.publish_audio(4, "d", 1002.0, tone(1.0, 4), final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.set_auto(True, 2.0)
    lis.select("TS1")
    drive(hub, lis, clock, 6.0)
    assert lis.current == "TS4"                         # oldest unheard start


def test_pacing_and_underrun_reset():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(60.0, 1), final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.select("TS1")
    first = lis.poll(clock.t)                           # initial burst limited to the lead
    assert total(first) == pytest.approx(0.4, abs=0.11)
    assert lis.poll(clock.t) == []
    got = drive(hub, lis, clock, 10.0)
    assert total(got) == pytest.approx(10.0, abs=0.25)   # real-time pace, not faster
    clock.t += 5.0                                      # client stalled/starved: run restarts cleanly
    again = lis.poll(clock.t)
    assert total(again) == pytest.approx(0.4, abs=0.11)


def test_pause_keeps_cursor_and_rewinds_unplayed_lead():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(30.0, 1), final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.select("TS1")
    drive(hub, lis, clock, 2.0)
    gen = lis.gen
    lis.set_paused(True)
    assert lis.gen > gen
    c = lis.cursor("TS1")
    assert c == pytest.approx(1000.0 + 2.0, abs=0.11)     # playhead, not playhead + 0.4 s lead
    assert drive(hub, lis, clock, 1.0) == []
    assert lis.cursor("TS1") == c
    lis.set_paused(False)
    got = drive(hub, lis, clock, 0.2)
    assert got and got[0][1] == pytest.approx(c)


def test_switching_away_and_back_resumes_where_it_was_playing():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(30.0, 1), final=True)
    hub.publish_audio(2, "b", 1000.0, tone(30.0, 2), final=True)
    lis = hub.new_listener()
    lis.join = 1000.0
    lis.select("TS1")
    drive(hub, lis, clock, 3.0)
    lis.select("TS2")
    drive(hub, lis, clock, 1.0)
    lis.select("TS1")
    got = drive(hub, lis, clock, 0.2)
    assert got[0][0] == "TS1" and got[0][1] == pytest.approx(1003.0, abs=0.11)


def test_stop_and_unknown_channel():
    hub, clock = make()
    lis = hub.new_listener()
    lis.select("TS3")                                  # unknown channel is created empty
    assert "TS3" in hub.channel_ids() and drive(hub, lis, clock, 1.0) == []
    lis.select(None)
    assert hub.snapshot(lis)["player"]["channel"] is None
    hub.remove_listener(lis)


# --------------------------------------------------------------------------------- hub

def ev(kind, text="", **data):
    return Event(kind, text, data, t=1000.0)


def test_call_table_labels_segments():
    hub, clock = make()
    hub.on_event(ev("call", "D-SETUP", cmce="D-SETUP", call_id=77, ssi=1193046, calling_party_ssi=48879,
                    encryption_flag=0, timeslot_assigned=4))
    hub.publish_audio(2, "s1", 1000.0, tone(1.0), final=False)
    lis = hub.new_listener()
    s = hub.snapshot(lis)
    ch = s["channels"][0]
    assert ch["id"] == "TS2" and ch["call"] == {"call_id": 77, "group": 1193046, "talker": 48879,
                                                "encrypted": False}
    assert ch["segments"][0]["group"] == 1193046 and ch["segments"][0]["talker"] == 48879
    hub.on_event(ev("call", "D-TX-GRANTED", cmce="D-TX-GRANTED", call_id=77, ssi=1193046,
                    transmitting_party_ssi=555))
    hub.publish_audio(2, "s1", 1000.0, tone(0.5))       # same segment, label refreshed
    s = hub.snapshot(lis)
    assert s["channels"][0]["segments"][0]["talker"] == 555 and s["calls"][0]["talker"] == 555
    assert s["calls"][0]["state"] == "active" and s["calls"][0]["tn"] == 2 and s["calls"][0]["caller"] == 48879
    # release: no label for the channel, but the segment keeps the one it had even if audio arrives late
    hub.on_event(ev("call", "D-RELEASE", cmce="D-RELEASE", call_id=77))
    hub.publish_audio(2, "s1", 1000.0, tone(0.2), final=True)
    s = hub.snapshot(lis)
    assert s["channels"][0]["call"] is None and s["calls"][0]["state"] == "ended"
    assert s["channels"][0]["segments"][0]["talker"] == 555
    # long after the release a new segment on that TN is not labelled with the dead call
    clock.t += 30
    hub.publish_audio(2, "s2", clock.t, tone(0.5))
    seg = [x for x in hub.snapshot(lis)["channels"][0]["segments"] if x["sid"] == "s2"][0]
    assert seg["talker"] is None and seg["group"] is None


def test_encrypted_flag_and_multiple_timeslots():
    hub, _ = make()
    hub.on_event(ev("call", "D-SETUP", cmce="D-SETUP", call_id=5, ssi=9, calling_party_ssi=1, encryption_flag=1,
                    timeslot_assigned=0b1010))
    hub.publish_audio(1, "a", 1000.0, tone(0.5))
    hub.publish_audio(3, "b", 1000.0, tone(0.5))
    s = hub.snapshot(hub.new_listener())
    assert [c["id"] for c in s["channels"]] == ["TS1", "TS3"]
    assert all(c["call"]["encrypted"] and c["call"]["call_id"] == 5 for c in s["channels"])


def test_feed_events_since_and_cap():
    hub, _ = make()
    hub.on_event(ev("sync", "TMO sync"))
    hub.on_event(ev("traffic", "ignored"))
    hub.on_event(ev("sds", "SDS hello"))
    msgs, idx = hub.events_since(0)
    assert [m["text"] for m in msgs] == ["TMO sync", "SDS hello"] and msgs[0]["type"] == "event" and idx == 2
    assert hub.events_since(idx) == ([], 2)
    for i in range(400):
        hub.on_event(ev("info", f"e{i}"))
    msgs, idx = hub.events_since(0)
    assert len(msgs) == 300 and msgs[-1]["text"] == "e399" and idx == 402
    msgs, _ = hub.events_since(idx - 2)
    assert [m["text"] for m in msgs] == ["e398", "e399"]


def test_snapshot_shape_and_active_flag():
    hub, clock = make()
    hub.set_net({"synced": True, "mode": "TMO", "mcc": 214, "source": "demo"})
    hub.publish_audio(1, "a", 1000.0, tone(1.0))
    lis = hub.new_listener()
    s = hub.snapshot(lis)
    assert set(s) == {"type", "now", "net", "channels", "player", "calls", "span"} and s["type"] == "state"
    assert s["net"]["synced"] and s["net"]["mcc"] == 214 and s["net"]["carrier"] == "400.000 MHz"
    assert set(s["net"]) >= {"mode", "mnc", "cc", "la", "freq_hz", "encryption", "bursts_ok", "bursts_bad",
                             "traffic_slots", "freq_error_hz", "source", "carrier"}
    assert set(s["player"]) == {"channel", "cursor", "behind", "playing", "paused", "auto", "auto_silence", "speed", "fast", "heard"}
    ch = s["channels"][0]
    assert set(ch) == {"id", "label", "active", "call", "live_end", "unheard", "cursor", "segments"}
    assert ch["active"] is True
    clock.t += 5
    assert hub.snapshot(lis)["channels"][0]["active"] is False


def test_timeline_window_and_playing_flag():
    hub, clock = make()
    hub.publish_audio(1, "old", 1000.0, tone(1.0), final=True)
    hub.publish_audio(1, "recent", 1550.0, tone(1.0), final=True)
    clock.t = 1700.0                                   # the bars show all that is kept
    lis = hub.new_listener()
    s = hub.snapshot(lis)
    assert [x["sid"] for x in s["channels"][0]["segments"]] == ["old", "recent"] and s["span"] == 700
    lis.join = 1000.0
    lis.select("TS1")
    assert s["player"]["playing"] is False
    clock.t += 0.1
    lis.poll(clock.t)
    assert hub.snapshot(lis)["player"]["playing"] is True


def test_recent_calls_newest_first_and_call_id_reuse():
    hub, clock = make()
    lis = hub.new_listener()
    for cid in range(1, 41):                          # more calls than the UI shows
        hub._on_cmce({"cmce": "D-SETUP", "call_id": cid, "ssi": 100 + cid}, 1000.0 + cid)
        hub._on_cmce({"cmce": "D-RELEASE", "call_id": cid}, 1000.0 + cid)
    # the network reuses call id 3 for a brand new call
    hub._on_cmce({"cmce": "D-SETUP", "call_id": 3, "ssi": 999}, 1100.0)
    calls = hub.snapshot(lis)["calls"]
    assert calls[0]["call_id"] == 3 and calls[0]["state"] == "active" and calls[0]["group"] == 999
    assert calls[0]["t"] == 1100.0
    assert [c["t"] for c in calls] == sorted((c["t"] for c in calls), reverse=True)
    assert calls[1]["call_id"] == 40


def test_listener_starts_by_itself_with_auto_on_and_respects_stop():
    hub, clock = make()
    lis = hub.new_listener()
    assert lis.auto and lis.current is None
    assert lis.poll(clock.t) == []                    # nothing to play yet
    hub.publish_audio(2, "TS2", clock.t, tone(1.0, 5))
    clock.t += 0.5
    out = lis.poll(clock.t)
    assert out and lis.current == "TS2"                # picked the channel with unheard audio, no click needed
    from tetra_sdr.web.server import handle_command
    handle_command(lis, {"type": "stop"})
    hub.publish_audio(3, "TS3", clock.t, tone(1.0, 7))
    clock.t += 0.5
    assert lis.poll(clock.t) == [] and lis.current is None     # an explicit Stop is respected
    handle_command(lis, {"type": "select", "channel": "TS3", "from": "backlog"})
    assert lis.poll(clock.t) and lis.current == "TS3"


def test_who_talks_in_a_call():
    hub, clock = make()
    tell = lambda name, **d: hub.on_event(ev("call", name, cmce=name, call_id=9, **d))
    group, talker = lambda: hub.label(2)["group"], lambda: hub.label(2)["talker"]
    tell("D-SETUP", ssi=500, calling_party_ssi=11, timeslot_assigned=4)
    tell("D-CONNECT", ssi=11, transmission_grant=0)                       # to the radio that called, not to the group
    assert (group(), talker()) == (500, 11)
    tell("D-TX-CEASED", ssi=500)
    assert (group(), talker()) == (500, None)                             # nobody has the word
    tell("D-TX-GRANTED", ssi=22, transmission_grant=0)                    # to the one that asked for it
    assert (group(), talker()) == (500, 22)
    tell("D-SETUP", ssi=500, calling_party_ssi=11, timeslot_assigned=4)   # repeated for those who arrive late
    assert (group(), talker()) == (500, 22)
    tell("D-TX-GRANTED", ssi=500, transmission_grant=3, transmitting_party_ssi=33)
    assert (group(), talker()) == (500, 33)


def test_two_radios_in_a_call_are_two_rows():
    """The second one answers at once; the voice is decoded late, when the network already names somebody else."""
    from tetra_sdr.web import live

    class Speech:
        def decode(self, frames):
            return np.full(len(frames) * 480, int(frames[0][0]), np.int16), 0.0
    hub, clock = make()
    grant = lambda who: hub.on_event(ev("call", "", cmce="D-TX-GRANTED", call_id=9, ssi=500, transmission_grant=3, transmitting_party_ssi=who))
    hub.on_event(ev("call", "", cmce="D-SETUP", call_id=9, ssi=500, calling_party_ssi=11, timeslot_assigned=4))
    lv = live.LiveVoice(hub, Speech(), t0=1000.0)
    lv._jobs.put(None)                                       # nothing is decoded until the end
    lv._worker.join()
    for i in range(150):
        if i in (50, 100):
            grant({50: 22, 100: 33}[i])
        lv.frame((2, 1), np.full(4, 1 + i // 50), i * 0.06)
        clock.t = 1000.0 + i * 0.06
    lv._worker = __import__("threading").Thread(target=lv._run, daemon=True)
    lv._worker.start()
    lv.finish()
    rows = hub.snapshot(hub.new_listener())["calls"]
    assert [(r["talker"], r["group"], round(r["play"]["end"] - r["play"]["start"], 1)) for r in rows] == [(33, 500, 3.0), (22, 500, 3.0), (11, 500, 3.0)]
    for r, value in zip(rows, (3, 2, 1)):
        assert set(hub.buffer("TS2").segment_audio(r["play"]["start"], r["play"]["end"] - 0.01)) == {value}


def test_all_the_channels_at_the_same_time():
    hub, clock = make()
    hub.publish_audio(1, "a", 1000.0, tone(4.0, 100), final=True)
    hub.publish_audio(2, "b", 1002.0, tone(4.0, 20), final=True)
    hub.publish_audio(3, "c", 1050.0, tone(1.0, 3), final=True)
    clock.t = 1100.0
    lis = hub.new_listener()
    lis.seek("ALL", 1001.0)
    got = drive(hub, lis, clock, 8.0)
    x = np.concatenate([p for _, _, p in got])
    assert {c for c, _, _ in got} == {"ALL"} and lis.current == "ALL"
    assert [int((x == v).sum()) for v in (100, 120, 20, 3)] == [R, 2 * R, 2 * R, R] and len(x) == 6 * R      # the common silence is skipped
    s = hub.snapshot(lis)
    assert s["player"]["channel"] == "ALL" and [c["id"] for c in s["channels"]] == ["TS1", "TS2", "TS3"]
    assert all(c["unheard"] == 0 for c in s["channels"]) and s["player"]["behind"] == 0


def test_all_channels_live_waits_for_the_slowest():
    hub, clock = make()
    lis = hub.new_listener()
    lis.select("ALL")
    got = []
    for i in range(80):                                      # TS2 arrives 1 s later than TS1
        clock.t = 1000.0 + i / 10
        hub.publish_audio(1, "a", 1000.0, tone(0.1, 100))
        if i >= 10:
            hub.publish_audio(2, "b", 1000.0, tone(0.1, 20))
        got += lis.poll(clock.t)
    x = np.concatenate([p for _, _, p in got])
    assert len(x) > 5 * R and set(x) == {120}                # none of TS2 was lost


def test_the_list_has_all_that_is_kept():
    hub = Hub(retention=43200, clock=lambda: 1_000_000.0)
    for i in range(1500):
        hub.restore(f"TS{1 + i % 3}", f"log{i}", 1_000_000.0 - 43_000 + 28 * i, 5.0, "x.wav", {"talker": i})
    seen, before = [], None
    while True:
        p = hub.calls(before, 400)
        seen += [c["talker"] for c in p["calls"]]
        assert p["total"] == 1500
        if not p["more"]:
            break
        before = p["calls"][-1]["t"]
    assert seen == list(range(1499, -1, -1)) and len(hub.snapshot(hub.new_listener())["calls"]) == 30


# ---------------------------------------------------------------- faster, and from call to call
def voice(seconds, f0=120.0):
    t = np.arange(int(seconds * R)) / R
    return (6000 * sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 6))).astype(np.int16)


def pitch(x):
    x = x.astype(float) - x.mean()
    ac = np.correlate(x, x, "full")[len(x) - 1:]
    return R / (40 + int(np.argmax(ac[40:160])))


def test_faster_speech_is_shorter_with_the_same_pitch_whatever_the_pieces():
    from tetra_sdr.web.stretch import Stretcher
    for f0 in (90.0, 200.0):
        x = voice(4.0, f0)
        for speed in (1.5, 2.0, 3.0):
            got = []
            for size in (800, 333):
                s = Stretcher(speed)
                got.append(np.concatenate([s.feed(x[i:i + size]) for i in range(0, len(x), size)] + [s.flush()]))
            assert np.array_equal(*got)
            y = got[0]
            assert abs(len(y) - len(x) / speed) < 0.06 * R
            assert abs(pitch(y[2000:6000]) - f0) < 0.03 * f0
            assert 0.9 < np.std(y[1000:-1000]) / np.std(x) < 1.1                   # no holes nor echoes
            assert np.abs(np.diff(y.astype(float))).max() < 1.3 * np.abs(np.diff(x.astype(float))).max()      # no clicks
    s = Stretcher(2.0)
    assert np.array_equal(np.concatenate([s.feed(x[:100]), s.flush()]), x[:100])   # too little: as it is
    assert not s.feed(np.zeros(0)).size and not s.flush().size


def played(chunks):
    return sum(len(c[2]) for c in chunks) / R


@pytest.mark.parametrize("ch", ["TS1", "ALL"])
def test_it_goes_faster_until_it_reaches_what_is_live(ch):
    hub, clock = make()
    lis = hub.new_listener()
    t0 = clock()
    hub.publish_audio(1, "a", t0, voice(20.0), final=True)
    clock.t = t0 + 30
    lis.seek(ch, t0)
    with pytest.raises(ValueError):
        lis.set_speed(4)
    lis.set_speed(2.0)
    out = drive(hub, lis, clock, 5.0)
    assert 9.0 < lis.cursor(ch) - t0 < 12.0 and hub.snapshot(lis)["player"]["fast"]
    was = lis.cursor(ch)
    lis.set_paused(True)                                                     # what was sent and not heard is heard again, counted at its speed
    assert 0.3 < was - lis.cursor(ch) < 1.2
    lis.set_paused(False)
    out += drive(hub, lis, clock, 8.0)
    p = hub.snapshot(lis)["player"]
    assert abs(lis.cursor(ch) - (t0 + 20)) < 0.01 and not p["fast"] and p["speed"] == 2.0
    assert 10.5 < played(out) < 12.5                                         # 20 s at twice the speed, the last ones at their own
    now = clock()                                                            # and what arrives now is not hurried
    live = drive(hub, lis, clock, 8.0, feed=lambda t: hub.publish_audio(1, "b", now, voice(0.1)) if t < now + 5.05 else None)
    assert abs(played(live) - 5.0) < 0.11


def test_from_call_to_call_and_who_is_heard():
    hub, clock = make()
    lis = hub.new_listener()
    t0 = clock()
    for tn, at, who in ((1, 0, 11), (1, 20, 12), (2, 30, 13), (1, 40, 14)):
        hub.publish_audio(tn, f"s{at}", t0 + at, voice(5.0), final=True, call={"call_id": at, "group": 9, "talker": who, "encrypted": False})
    hub.publish_audio(1, "enc", t0 + 50, None, ok=False, duration=3.0, final=True, call={"call_id": 99, "group": 9, "talker": 1, "encrypted": True})
    clock.t = t0 + 60
    lis.step(1)                                                              # nothing selected: nothing happens
    lis.seek("TS1", t0)
    at = lambda: round(lis.cursor(lis.current) - t0, 2)
    def go(direction):
        lis.step(direction)
        return at()
    assert [go(1), go(1)] == [20, 40] and hub.snapshot(lis)["player"]["heard"] == [{"channel": "TS1", "group": 9, "talker": 14}]
    assert go(1) == 45                                                       # after the last one: live
    assert [go(-1), go(-1), go(-1), go(-1)] == [40, 20, 0, 0]
    lis.seek("TS1", t0 + 23)
    assert go(-1) == 20                                                      # first the beginning of the one that is heard
    lis.seek("ALL", t0 + 21)
    assert go(1) == 30 and hub.snapshot(lis)["player"]["heard"][0]["talker"] == 13
    lis.seek("TS1", t0 + 1)
    lis.back(-2)
    assert at() == 3
    lis.back(-1000)
    assert at() == 45
