"""Hub: channels, call table, event feed and per-client listening state (cursors, pacing, auto-switch)."""
from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np

from .store import SAMPLE_RATE, ChannelBuffer
from .stretch import Stretcher

CHUNK = 0.1            # seconds of audio per chunk handed to the transport
LEAD = 0.4             # how far ahead of real time a client is fed
ACTIVE_WINDOW = 1.5    # a channel is "active" if audio was published this recently
MIN_SPAN = 300.0
ENDED_LABEL_GRACE = 5.0   # an ended call still labels audio that is decoded just after its release
FEED_MAX = 300
CALLS_MAX = 100
CALLS_IN_STATE = 30
PAST_MAX = 5000        # calls without audio that are remembered
ALL = "ALL"            # the channel that is all of them at the same time
MIX_DELAY = 2.5        # s: each channel is decoded in pieces, and they have to wait for one another
SAME_TURN = 1.0        # s of silence inside what one radio says
AUTO_MIN_UNHEARD = 0.3
SPEEDS = (1.0, 1.5, 2.0, 3.0)
FAST_FROM, FAST_UNTIL = 3.0, 1.0      # s waiting to be heard: with less there is nothing to catch up with, and it is heard as it arrives
AGAIN = 1.5            # s: "previous" within this time of the beginning of a call goes to the one before

_TS_BITS = ((8, 1), (4, 2), (2, 3), (1, 4))   # timeslot_assigned bitmask -> TN


class Listener:
    """State of one browser client. Used from a single (asyncio) thread."""

    def __init__(self, hub: "Hub", join: float):
        self.hub = hub
        self.join = join
        self.current: str | None = None
        self.auto = True                      # follow the calls by default: nothing to click to start listening
        self.auto_silence = 5.0
        self.hold = False                     # True after an explicit Stop: do not pick a channel by itself
        self.paused = False
        self.gen = 0
        self.speed = 1.0
        self._fast: Stretcher | None = None
        self._cursors: dict[str, float] = {}
        self._origin: float | None = None     # wall time at which the current run of chunks started playing
        self._sent = 0.0                      # seconds of audio sent in this run
        self._chunks: list[tuple[float, float, float, float]] = []   # (run offset, cursor before, duration, seconds of the recording in it)
        self._quiet_ref = join                # wall time at which silence on the current channel began
        self._last_audio = -1e9

    # ---- cursors -------------------------------------------------------------------------------
    def cursor(self, ch: str) -> float:
        return self._cursors.get(ch, self.join)

    def _reset_run(self) -> None:
        self._origin, self._sent, self._chunks, self._fast = None, 0.0, [], None

    def _flush(self, now: float) -> None:
        """Discontinuity: audio already sent but not yet played is discarded, so rewind the cursor to the playhead."""
        if self.current is not None and self._origin is not None and self._chunks:
            played = min(max(now - self._origin, 0.0), self._sent)
            if played < self._sent:
                for off, cb, dur, src in self._chunks:
                    if dur and off <= played < off + dur + 1e-9:
                        self._cursors[self.current] = cb + (played - off) / dur * src
                        break
        self._reset_run()
        self.gen += 1
        self._quiet_ref = now

    # ---- commands ------------------------------------------------------------------------------
    def select(self, ch: str | None, from_: str = "backlog") -> None:
        now = self.hub.wall()
        self._flush(now)
        self.current = ch
        if ch is not None:
            self.hold = False
            buf = self.hub._buffer(ch)
            if from_ == "live":
                le = buf.live_end()
                if le > 0:
                    self._cursors[ch] = le
        self._quiet_ref = now

    def seek(self, ch: str, t: float) -> None:
        now = self.hub.wall()
        self._flush(now)
        self.hub._buffer(ch)
        self._cursors[ch] = max(0.0, float(t))
        self.current = ch
        self._quiet_ref = now

    def back(self, seconds: float) -> None:
        if self.current is None:
            return
        now = self.hub.wall()
        self._flush(now)
        t = self.cursor(self.current) - float(seconds)
        if seconds < 0:                           # forward, not beyond what there is
            t = min(t, max(self.cursor(self.current), self.hub._buffer(self.current).live_end()))
        self._cursors[self.current] = max(0.0, t)

    def step(self, direction: int) -> None:
        """To the beginning of the next call (+1; after the last one, live) or of this one and, pressed again, of those before (-1)."""
        ch = self.current
        if ch is None:
            return
        self._flush(self.hub.wall())
        cur = self.cursor(ch)
        t = self.hub.turn(ch, cur if direction > 0 else cur - AGAIN * self.speed, direction)
        if t is not None:
            self._cursors[ch] = t
        elif direction > 0:
            self.select(ch, "live")

    def set_speed(self, speed: float) -> None:
        if speed not in SPEEDS:
            raise ValueError(f"speed must be one of {', '.join(f'{v:g}' for v in SPEEDS)}")
        if speed != self.speed:
            self._flush(self.hub.wall())
            self.speed = float(speed)

    def live(self) -> None:
        if self.current is not None:
            self.select(self.current, "live")

    def set_auto(self, enabled: bool, silence: float | None = None) -> None:
        if enabled and not self.auto:
            self._quiet_ref = max(self._quiet_ref, self.hub.wall())
        self.auto = bool(enabled)
        if self.auto:
            self.hold = False
        if silence is not None:
            self.auto_silence = max(0.5, float(silence))

    def set_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if paused == self.paused:
            return
        now = self.hub.wall()
        if paused:
            self._flush(now)
        else:
            self.gen += 1
            self._reset_run()
            self._quiet_ref = now
        self.paused = paused

    def mark_heard(self, ch: str | None) -> None:
        targets = [ch] if ch is not None else self.hub.channel_ids()
        for c in targets:
            le = self.hub._buffer(c).live_end()
            if le > 0:
                self._cursors[c] = le
        if self.current is not None and (ch is None or ch == self.current):
            self._flush(self.hub.wall())
            le = self.hub._buffer(self.current).live_end()
            if le > 0:
                self._cursors[self.current] = le

    def playing(self, now: float) -> bool:
        return self.current is not None and not self.paused and now - self._last_audio < 0.5

    # ---- playback ------------------------------------------------------------------------------
    def poll(self, now: float) -> list[tuple[str, float, np.ndarray]]:
        if self.paused:
            return []
        if self.current is None:
            if not self.auto or self.hold or not self._pick_channel(now):
                return []
        out = self._drain(now)
        if not out and self.auto and self._try_auto_switch(now):
            out = self._drain(now)
        return out

    def _drain(self, now: float) -> list[tuple[str, float, np.ndarray]]:
        ch = self.current
        buf = self.hub._buffer(ch)
        out: list[tuple[str, float, np.ndarray]] = []
        if self._origin is not None and now - self._origin > self._sent:   # client ran dry: start a fresh run
            self._reset_run()
        if self.speed != 1.0:
            cur = self.cursor(ch)
            ahead = min(buf.unheard(cur), buf.live_end() - cur)
            fast = ahead > (FAST_UNTIL if self._fast is not None else FAST_FROM)
        else:
            fast = False
        for _ in range(64):
            lead = (self._sent - (now - self._origin)) if self._origin is not None else 0.0
            if lead >= LEAD:
                break
            cur = self.cursor(ch)
            tail = None
            if fast:
                self._fast = self._fast or Stretcher(self.speed)
                pcm, nxt = buf.read(cur, CHUNK * self.speed)
            elif self._fast is not None:             # it caught up: first what was still inside
                pcm, nxt, self._fast, tail = None, cur, None, self._fast.flush()
            else:
                pcm, nxt = buf.read(cur, CHUNK)
            src = len(pcm) / SAMPLE_RATE if pcm is not None else 0.0
            if fast and pcm is not None:
                pcm = self._fast.feed(pcm)
            elif fast:
                fast = False
                continue
            elif tail is not None:
                pcm = tail
            if pcm is None:
                break
            if not len(pcm):
                self._cursors[ch] = nxt
                continue
            if self._origin is None:
                self._origin, self._sent, self._chunks = now, 0.0, []
            dur = len(pcm) / SAMPLE_RATE
            self._chunks.append((self._sent, cur, dur, src))
            self._chunks = self._chunks[-16:]
            out.append((ch, cur, pcm))
            self._cursors[ch] = nxt
            if ch == ALL:                            # heard in each of them too
                for c in self.hub.channel_ids():
                    self._cursors[c] = max(self.cursor(c), nxt)
            self._sent += dur
            self._last_audio = now
            self._quiet_ref = self._origin + self._sent     # silence starts when the last chunk finishes playing
        return out

    def _pick_channel(self, now: float, exclude: str | None = None) -> str | None:
        """Channel whose oldest unheard audio is the oldest (None if nothing is waiting)."""
        best, best_t = None, None
        for other in self.hub.channel_ids():
            if other == exclude:
                continue
            b = self.hub._buffer(other)
            cur = self.cursor(other)
            if b.unheard(cur) > AUTO_MIN_UNHEARD:
                t = b.first_unheard_start(cur)
                if t is not None and (best_t is None or t < best_t):
                    best, best_t = other, t
        if best is None:
            return None
        self._flush(now)
        self.current = best
        self._quiet_ref = now
        return best

    def _try_auto_switch(self, now: float) -> bool:
        ch = self.current
        if ch == ALL or now - self._quiet_ref < self.auto_silence:
            return False
        if self.hub._buffer(ch).unheard(self.cursor(ch)) > 1e-3:
            return False
        return self._pick_channel(now, exclude=ch) is not None


class Mix:
    """All the channels on one time line, read as if they were one ``ChannelBuffer``; the silences common to all are skipped."""

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    def _all(self) -> list[ChannelBuffer]:
        return [self.hub._buffer(c) for c in self.hub.channel_ids()]

    def _horizon(self) -> float:
        return self.hub.wall() - MIX_DELAY

    def read(self, cursor: float, max_seconds: float) -> tuple[np.ndarray | None, float]:
        limit, first = self._horizon(), []
        for b in self._all():
            pcm, end = b.read(cursor, max_seconds)
            if pcm is not None:
                first.append((end - len(pcm) / SAMPLE_RATE, b, pcm))
        t0 = min((t for t, _, _ in first), default=limit)
        n = int(round(min(max_seconds, limit - t0) * SAMPLE_RATE))
        if n <= 0:
            return None, cursor
        out, used = np.zeros(n, np.int32), 0
        for t, b, pcm in first:
            while pcm is not None:
                i = int(round((t - t0) * SAMPLE_RATE))
                if i >= n:
                    break
                k = min(len(pcm), n - i)
                out[i:i + k] += pcm[:k]
                used = max(used, i + k)
                if i + k >= n:
                    break
                pcm, end = b.read(t + len(pcm) / SAMPLE_RATE, max_seconds)
                t = end - (len(pcm) / SAMPLE_RATE if pcm is not None else 0.0)
        return np.clip(out[:used], -32768, 32767).astype(np.int16), t0 + used / SAMPLE_RATE

    def live_end(self) -> float:
        return max(0.0, min(max((b.live_end() for b in self._all()), default=0.0), self._horizon()))

    def unheard(self, cursor: float) -> float:
        return max((b.unheard(cursor) for b in self._all()), default=0.0)


class Hub:
    def __init__(self, carrier: str = "", retention: float = 1800.0, clock=time.time):
        self.carrier = carrier
        self.retention = retention
        self.ram: float | None = None
        self.clock = clock
        self._lock = threading.RLock()
        self._buffers: dict[str, ChannelBuffer] = {}
        self._last_pub: dict[str, float] = {}
        self._calls: dict[int, dict] = {}
        self._tn_call: dict[int, int] = {}
        self._past: deque = deque(maxlen=PAST_MAX)      # calls whose identifier was used again
        self._mix = Mix(self)
        self._feed: deque = deque(maxlen=FEED_MAX)
        self._feed_total = 0
        self._net: dict = {}
        self.recall = None                          # called with every state of the network, to complete it (websdr.apps.tetra.networks)
        self._listeners: set[Listener] = set()

    def wall(self) -> float:
        return self.clock()

    def set_retention(self, seconds: float, ram: float | None = None) -> None:
        """How far back the audio of each channel can be heard; what is saved in no file stays at most ``ram`` s in memory."""
        with self._lock:
            self.retention, self.ram = float(seconds), ram
            for b in self._buffers.values():
                b.retention, b.ram = self.retention, ram
                b.prune(self.clock())

    def drop_missing(self) -> None:
        with self._lock:
            for b in self._buffers.values():
                b.drop_missing()

    def restore(self, ch: str, *args) -> bool:
        return self._buffer(ch).restore(*args)

    def span(self, now: float) -> float:
        """Seconds that the time bars show: all that is kept, from the oldest call on."""
        first = [t for t in (b.oldest() for b in self._buffers.values()) if t is not None]
        return min(max(MIN_SPAN, now - min(first) if first else 0.0), max(self.retention, 60.0))

    def _rows(self, limit: int | None = None) -> list[dict]:
        """What was said, newest first: a row for each time that a radio talks, with where its audio is (``play``; None if it cannot be
        heard), and the calls of which no voice was received.  ``limit`` None: everything that is kept."""
        now, rows, voiced = self.clock(), [], {}
        for ch, buf in self._buffers.items():
            last = None
            for s in reversed(buf.latest(None if limit is None else 4 * limit)):
                who = s["call"]
                cid = who.get("call_id")
                voiced.setdefault(cid, []).append(s["start"])
                c = self._calls.get(cid)
                if c is not None and s["start"] < c["t"] - 3.0:
                    c = None                         # the identifier is of another call now
                live = not s["final"] and now - s["end"] < 3.0 and not (c and c["state"] == "ended")
                same = (cid, who.get("group"), who.get("talker"), bool(who.get("encrypted")), s["audible"])
                if last is not None and last[0] == same and s["start"] - last[1] < SAME_TURN:
                    r = last[2]
                    r["state"] = "active" if live else "ended"
                    if r["play"]:
                        r["play"]["end"] = s["end"]
                else:
                    r = {"t": s["start"], "call_id": cid, "group": who.get("group"), "caller": c["caller"] if c else None, "talker": who.get("talker"),
                         "encrypted": bool(who.get("encrypted")), "tn": int(ch[2:]) if ch[2:].isdigit() else None,
                         "state": "active" if live else "ended",
                         "play": {"channel": ch, "start": s["start"], "end": s["end"]} if s["audible"] else None}
                    rows.append(r)
                last = (same, s["end"], r)
        for c in (*self._past, *self._calls.values()):
            end = c.get("ended_t", now) + ENDED_LABEL_GRACE
            if c["t"] >= now - self.retention and not any(c["t"] - 3.0 <= t <= end for t in voiced.get(c["call_id"], ())):
                rows.append({"t": c["t"], "call_id": c["call_id"], "group": c["group"], "caller": c["caller"], "talker": c["talker"],
                             "encrypted": c["encrypted"], "tn": c["tn"], "state": c["state"], "play": None})
        rows.sort(key=lambda r: r["t"], reverse=True)
        return rows[:limit]

    def turn(self, ch: str, t: float, direction: int) -> float | None:
        """Where the next call after ``t`` begins, or the last one before it (the first of all if there is none)."""
        with self._lock:
            starts = sorted(r["play"]["start"] for r in self._rows() if r["play"] and ch in (ALL, r["play"]["channel"]))
        if direction > 0:
            return next((s for s in starts if s > t + 0.05), None)
        return max((s for s in starts if s < t), default=starts[0] if starts else None)

    def heard(self, ch: str, t: float) -> list[dict]:
        """Who talks at that moment of the recording."""
        out = []
        for c in self.channel_ids() if ch == ALL else [ch]:
            b = self._buffers.get(c)
            who = b.at(t) if b is not None else None
            if who is not None:
                out.append({"channel": c, "group": who.get("group"), "talker": who.get("talker")})
        return out

    def calls(self, before: float | None = None, limit: int = 300) -> dict:
        """A page of the list, from ``before`` to the past."""
        with self._lock:
            rows = self._rows()
        old = [r for r in rows if before is None or r["t"] < before]
        return {"calls": old[:limit], "more": len(old) > limit, "total": len(rows)}

    # ---- channels ------------------------------------------------------------------------------
    def _buffer(self, ch: str) -> "ChannelBuffer | Mix":
        if ch == ALL:
            return self._mix
        with self._lock:
            b = self._buffers.get(ch)
            if b is None:
                b = self._buffers[ch] = ChannelBuffer(self.retention, self.ram)
            return b

    def channel_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._buffers)

    def buffer(self, ch: str) -> "ChannelBuffer | None":
        """The audio buffer of an existing channel, or None (does not create channels)."""
        with self._lock:
            return self._buffers.get(ch)

    # ---- producer side -------------------------------------------------------------------------
    def _call_for_tn(self, tn: int, active_only: bool = False) -> dict | None:
        cid = self._tn_call.get(tn)
        c = self._calls.get(cid) if cid is not None else None
        if c is None:
            return None
        if c["state"] == "ended" and (active_only or self.clock() - c.get("ended_t", 0) > ENDED_LABEL_GRACE):
            return None
        return {"call_id": c["call_id"], "group": c["group"], "talker": c["talker"], "encrypted": c["encrypted"]}

    def label(self, tn: int) -> dict | None:
        """Who talks now on this time slot, for a voice that is received now."""
        with self._lock:
            return self._call_for_tn(tn)

    def publish_audio(self, tn: int, sid: str, start: float, pcm, **kw) -> None:
        ch = f"TS{int(tn)}"
        with self._lock:
            if "call" not in kw:
                call = self._call_for_tn(int(tn))
                kw["call"] = call            # None keeps a label the segment already has
            buf = self._buffer(ch)
            buf.publish(sid, start, pcm, **kw)
            if (pcm is not None and len(pcm)) or kw.get("ok") is False:
                self._last_pub[ch] = self.clock()
            buf.prune(self.clock())

    def on_event(self, ev) -> None:
        kind = ev.kind
        with self._lock:
            if kind != "traffic":
                self._feed.append({"type": "event", "t": ev.t, "kind": kind, "text": ev.text})
                self._feed_total += 1
            data = getattr(ev, "data", None) or {}
            if kind == "call" and data.get("cmce"):
                self._on_cmce(data, ev.t)

    def _on_cmce(self, d: dict, t: float) -> None:
        name, cid = d["cmce"], d.get("call_id")
        if cid is None or name not in ("D-SETUP", "D-CONNECT", "D-TX-GRANTED", "D-TX-CEASED", "D-RELEASE"):
            return
        c = self._calls.get(cid)
        if c is not None and name == "D-SETUP" and c["state"] == "ended":
            # the network reuses call identifiers: a new set-up on an ended call is a new call
            self._past.append(self._calls.pop(cid))
            for tn, owner in list(self._tn_call.items()):
                if owner == cid:
                    del self._tn_call[tn]
            c = None
        if c is None:
            c = self._calls[cid] = {"t": t, "call_id": cid, "group": None, "caller": None, "talker": None,
                                    "encrypted": False, "tn": None, "tns": [], "state": "active"}
            while len(self._calls) > CALLS_MAX:
                self._past.append(self._calls.pop(next(iter(self._calls))))
        if name == "D-RELEASE":
            c["state"], c["ended_t"] = "ended", self.clock()
            return
        c["state"] = "active"
        c.pop("ended_t", None)
        to, grant = d.get("ssi"), d.get("transmission_grant")
        # D-CONNECT, and the grant to the radio that asked for it, go to that radio and not to the group
        alone = name == "D-CONNECT" or name == "D-TX-GRANTED" and grant == 0 and d.get("transmitting_party_ssi") is None
        if to is not None and not alone and (name == "D-SETUP" or c["group"] is None):
            c["group"] = to
        if name in ("D-SETUP", "D-CONNECT") and "encryption_flag" in d:
            c["encrypted"] = bool(d["encryption_flag"])
        if name == "D-SETUP" and d.get("calling_party_ssi") is not None:
            if c["caller"] != d["calling_party_ssi"]:                    # repeated for those who arrive late: it does not undo a grant
                c["caller"] = c["talker"] = d["calling_party_ssi"]
        if name == "D-CONNECT" and grant == 0 and to is not None and c["talker"] is None:
            c["talker"] = to
        if name == "D-TX-GRANTED":
            who = d.get("transmitting_party_ssi")
            if who is None and alone:
                who = to
            if who is not None:
                c["talker"] = who
        if name == "D-TX-CEASED":
            c["talker"] = None                       # until the next grant nobody has the word: better unknown than the one before
        tn = d.get("timeslot")
        if not d.get("timeslot_assigned") and not c["tns"] and tn and self.clock() - self._last_pub.get(f"TS{tn}", -1e9) < ACTIVE_WINDOW:
            c["tns"], c["tn"] = [tn], tn             # said on the traffic channel itself; the set-up was not received
            self._tn_call[tn] = cid
        mask = d.get("timeslot_assigned")
        if mask:
            tns = [tn for bit, tn in _TS_BITS if mask & bit]
            if tns:
                c["tns"], c["tn"] = tns, tns[0]
                for tn in tns:
                    self._tn_call[tn] = cid

    def set_net(self, net: dict) -> None:
        net = dict(net)
        if self.recall is not None:
            self.recall(net)
        with self._lock:
            self._net = net

    # ---- consumer side -------------------------------------------------------------------------
    def new_listener(self) -> Listener:
        l = Listener(self, self.clock())
        with self._lock:
            self._listeners.add(l)
        return l

    def remove_listener(self, l: Listener) -> None:
        with self._lock:
            self._listeners.discard(l)

    def events_since(self, idx: int) -> tuple[list[dict], int]:
        with self._lock:
            first = self._feed_total - len(self._feed)
            start = max(idx, first)
            return list(self._feed)[start - first:], self._feed_total

    def snapshot(self, l: Listener) -> dict:
        now = self.clock()
        with self._lock:
            net = {"synced": False, "mode": "?", "mcc": None, "mnc": None, "cc": None, "la": None,
                   "freq_hz": None, "encryption": None, "bursts_ok": 0, "bursts_bad": 0, "traffic_slots": 0,
                   "freq_error_hz": 0.0, "source": "", "carrier": self.carrier}
            net.update(self._net)
            channels, span = [], self.span(now)
            for ch in sorted(self._buffers):
                buf = self._buffers[ch]
                tn = int(ch[2:]) if ch[2:].isdigit() else None
                cur = l.cursor(ch)
                live_end = buf.live_end()
                channels.append({
                    "id": ch, "label": ch,
                    "active": now - self._last_pub.get(ch, -1e9) < ACTIVE_WINDOW,
                    "call": self._call_for_tn(tn, active_only=True) if tn is not None else None,
                    "live_end": live_end,
                    "unheard": buf.unheard(cur),
                    "cursor": cur,
                    "segments": buf.overview(now - span, span),
                })
            cur_ch = l.current
            if cur_ch is not None:
                pc = l.cursor(cur_ch)
                behind = max(0.0, self._buffer(cur_ch).live_end() - pc)
            else:
                pc, behind = 0.0, 0.0
            player = {"channel": cur_ch, "cursor": pc, "behind": behind, "playing": l.playing(now),
                      "paused": l.paused, "speed": l.speed, "fast": l._fast is not None,
                      "heard": self.heard(cur_ch, pc) if cur_ch is not None else [], "auto": l.auto, "auto_silence": l.auto_silence}
            calls = self._rows(CALLS_IN_STATE)
        return {"type": "state", "now": now, "net": net, "channels": channels, "player": player, "calls": calls, "span": span}
