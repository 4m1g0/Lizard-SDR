"""Per-channel audio timeline: a list of talk-spurt segments on the server wall-clock scale."""
from __future__ import annotations

import bisect
import os
import threading
import wave

import numpy as np

SAMPLE_RATE = 8000


class Segment:
    """One talk-spurt. Audio lives in a growing int16 buffer (capacity doubling)."""

    __slots__ = ("sid", "start", "buf", "n", "virtual", "ok", "final", "call", "path")

    def __init__(self, sid: str, start: float, call: dict | None):
        self.sid = sid
        self.start = float(start)
        self.buf = np.zeros(SAMPLE_RATE * 8, dtype=np.int16)
        self.n = 0                 # samples stored
        self.virtual = 0.0         # duration of an undecodable segment
        self.ok = True
        self.final = False
        self.call = dict(call) if call else {}
        self.path: str | None = None   # WAV with the audio, once it is saved: then ``buf`` is None

    @property
    def end(self) -> float:
        return self.start + (self.n / SAMPLE_RATE if self.ok else self.virtual)

    @property
    def audible(self) -> bool:
        return self.ok and self.n > 0

    def append(self, pcm: np.ndarray) -> None:
        k = len(pcm)
        if self.n + k > len(self.buf):
            cap = len(self.buf)
            while cap < self.n + k:
                cap *= 2
            nb = np.zeros(cap, dtype=np.int16)
            nb[: self.n] = self.buf[: self.n]
            self.buf = nb
        self.buf[self.n:self.n + k] = pcm
        self.n += k


class ChannelBuffer:
    def __init__(self, retention: float = 1800.0, ram: float | None = None):
        self.retention = retention
        self.ram = ram                       # s that audio which is in no file may stay in memory (None: as the rest)
        self._loaded: tuple[Segment | None, np.ndarray | None] = (None, None)      # the last file read
        self._lock = threading.RLock()
        self._segs: list[Segment] = []       # ordered by start
        self._by_sid: dict[str, Segment] = {}

    # ---- producer ------------------------------------------------------------------------------
    def publish(self, sid: str, start: float, pcm: np.ndarray | None, *, duration: float | None = None,
                ok: bool = True, final: bool = False, call: dict | None = None) -> None:
        with self._lock:
            seg = self._by_sid.get(sid)
            if seg is None:
                seg = Segment(sid, start, call)
                self._by_sid[sid] = seg
                bisect.insort(self._segs, seg, key=lambda s: s.start)
            elif call is not None:
                seg.call = dict(call)
            if not ok:
                seg.ok = False
                if duration is not None:
                    seg.virtual = float(duration)
            elif pcm is not None and len(pcm):
                if seg.path is not None:         # more of a call that was taken for finished: back to memory
                    seg.buf, seg.path = self._audio(seg), None
                    if seg.buf is None:
                        seg.buf, seg.n = np.zeros(SAMPLE_RATE, np.int16), 0
                seg.append(np.asarray(pcm, dtype=np.int16))
            if final:
                seg.final = True
                if seg.path is None:
                    seg.buf = seg.buf[:max(seg.n, 1)].copy()

    def prune(self, now: float) -> None:
        with self._lock:
            limit = now - self.retention
            keep = [s for s in self._segs if s.end >= limit]
            if self.ram is not None and self.ram < self.retention:
                old, rest = now - self.ram, []
                for s in keep:
                    if s.path is None and s.audible and s.end < old:
                        if not s.call.get("encrypted"):
                            continue
                        s.virtual, s.ok, s.buf, s.n = s.n / SAMPLE_RATE, False, s.buf[:1].copy(), 0      # only its mark is of use
                    rest.append(s)
                keep = rest
            if len(keep) != len(self._segs):
                self._segs = keep
                self._by_sid = {s.sid: s for s in keep}

    # ---- audio in files ------------------------------------------------------------------------
    def offload(self, sid: str, path) -> None:
        """The audio of this segment is now in a WAV: forget the copy in memory."""
        with self._lock:
            s = self._by_sid.get(sid)
            if s is None or not s.audible or s.path is not None:
                return
            try:
                with wave.open(str(path), "rb") as w:
                    same = w.getnframes() == s.n
            except (OSError, EOFError, wave.Error):
                same = False
            if same:
                self._loaded = (s, s.buf[:s.n])      # somebody may be hearing it
                s.path, s.buf = str(path), None

    def restore(self, sid: str, start: float, duration: float, path, call: dict) -> bool:
        """A call of an earlier run; ``path`` None = without audio (encrypted).  False if it is already here."""
        with self._lock:
            i = bisect.bisect_left(self._segs, start - 0.01, key=lambda s: s.start)
            if sid in self._by_sid or i < len(self._segs) and self._segs[i].start <= start + 0.01:
                return False
            s = Segment(sid, start, call)
            s.final, s.buf = True, None
            if path is None:
                s.ok, s.virtual = False, duration
            else:
                s.path, s.n = str(path), int(round(duration * SAMPLE_RATE))
            self._by_sid[sid] = s
            self._segs.insert(i, s)
            return True

    def _remove(self, gone: list) -> None:
        self._segs = [s for s in self._segs if s not in gone]
        for s in gone:
            self._by_sid.pop(s.sid, None)

    def drop_missing(self) -> None:
        """Forget the calls whose file was deleted."""
        with self._lock:
            gone = {s for s in self._segs if s.path is not None and not os.path.exists(s.path)}
            if gone:
                self._remove(gone)

    def _audio(self, s: Segment) -> "np.ndarray | None":
        if s.path is None:
            return s.buf
        if self._loaded[0] is not s:
            try:
                with wave.open(s.path, "rb") as w:
                    self._loaded = (s, np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.int16))
            except (OSError, EOFError, wave.Error):
                return None
            s.n = len(self._loaded[1])
        return self._loaded[1]

    # ---- consumer ------------------------------------------------------------------------------
    def read(self, cursor: float, max_seconds: float) -> tuple[np.ndarray | None, float]:
        max_samples = max(1, int(round(max_seconds * SAMPLE_RATE)))
        with self._lock:
            first = max(0, bisect.bisect_right(self._segs, cursor, key=lambda s: s.start) - 3)
            for s in self._segs[first:]:
                if not s.audible:
                    continue
                if s.start > cursor:
                    cur = s.start            # silence between segments is skipped
                elif s.end <= cursor:
                    continue
                else:
                    cur = cursor
                off = int(round((cur - s.start) * SAMPLE_RATE))
                if off >= s.n:
                    continue                 # nothing (yet) at/after the cursor in this segment
                audio = self._audio(s)
                if audio is None:                # its file is gone
                    self._remove([s])
                    continue
                take = min(max_samples, s.n - off)
                if take <= 0:
                    continue
                pcm = audio[off:off + take].copy()
                return pcm, s.start + (off + take) / SAMPLE_RATE
            return None, cursor

    def at(self, t: float) -> dict | None:
        """Who talks in what is heard at ``t`` (also just after the end: the cursor is there while the last piece sounds)."""
        with self._lock:
            i = bisect.bisect_right(self._segs, t, key=lambda s: s.start)
            return next((s.call for s in reversed(self._segs[max(0, i - 3):i]) if s.audible and t <= s.end + 0.3), None)

    def live_end(self) -> float:
        with self._lock:
            ends = [s.end for s in self._segs if s.audible]
            return max(ends) if ends else 0.0

    def unheard(self, cursor: float) -> float:
        with self._lock:
            return sum(max(0.0, s.end - max(cursor, s.start)) for s in self._segs if s.audible)

    def first_unheard_start(self, cursor: float) -> float | None:
        with self._lock:
            best = None
            for s in self._segs:
                if s.audible and s.end - max(cursor, s.start) > 1e-6:
                    t = max(cursor, s.start)
                    best = t if best is None else min(best, t)
            return best

    def timeline(self, since: float) -> list[dict]:
        with self._lock:
            return [{"sid": s.sid, "start": s.start, "end": s.end, "ok": s.ok, "final": s.final,
                     "talker": s.call.get("talker"), "group": s.call.get("group"),
                     "encrypted": bool(s.call.get("encrypted"))}
                    for s in self._segs if s.end > since]

    def oldest(self) -> float | None:
        with self._lock:
            return self._segs[0].start if self._segs else None

    def overview(self, since: float, window: float, most: int = 300) -> list[dict]:
        """As ``timeline``, but when there are too many for a bar those that would touch each other are one, with ``n`` calls."""
        with self._lock:
            if len(self._segs) <= most:
                return self.timeline(since)
            out, gap = [], window / most
            for s in self._segs:
                if s.end <= since:
                    continue
                enc, last = bool(s.call.get("encrypted")), out[-1] if out else None
                if last is not None and s.start - last["end"] < gap:
                    last["end"] = max(last["end"], s.end)
                    last["ok"] |= s.ok
                    last["encrypted"] &= enc
                    last["final"] = s.final
                    last["talker"] = last["group"] = None
                    last["n"] += 1
                else:
                    out.append({"sid": s.sid, "start": s.start, "end": s.end, "ok": s.ok, "final": s.final, "talker": s.call.get("talker"),
                                "group": s.call.get("group"), "encrypted": enc, "n": 1})
            return out

    def latest(self, count: int | None = None) -> list[dict]:
        """The last ``count`` segments (None: all), newest first, with the identity that the network gave."""
        with self._lock:
            return [{"sid": s.sid, "start": s.start, "end": s.end, "final": s.final, "audible": s.audible and not s.call.get("encrypted"), "call": s.call}
                    for s in (self._segs[::-1] if count is None else self._segs[:-count - 1:-1])]

    def segment_audio(self, start: float, end: float) -> np.ndarray:
        """Concatenated audible audio inside [start, end] (silences removed); used for WAV export."""
        parts = []
        cur = start
        while cur < end:
            pcm, nxt = self.read(cur, min(5.0, end - cur))
            if pcm is None:
                break
            parts.append(pcm)
            cur = nxt
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
