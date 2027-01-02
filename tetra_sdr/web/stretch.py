"""Speech played faster without raising its pitch (WSOLA): short pieces are taken further apart than they are put, each where it continues
the waveform of the one before."""
from __future__ import annotations

import numpy as np

HOP = 120          # 15 ms at 8 kHz: what each piece adds
FRAME = 2 * HOP
SEEK = 80          # a period of a deep voice (100 Hz): how far around its place a piece is looked for
_UP = np.linspace(0.0, 1.0, HOP, endpoint=False)


class Stretcher:
    """Audio goes in by pieces of any length and comes out ``speed`` times shorter; some 40 ms wait inside until ``flush``."""

    def __init__(self, speed: float) -> None:
        self.speed = float(speed)
        self._buf = np.zeros(0)
        self._pos = 0.0                    # where the next piece should be taken
        self._end: int | None = None       # where the last one ended; its second half is still to be mixed with the next

    def feed(self, pcm: np.ndarray) -> np.ndarray:
        self._buf = np.concatenate([self._buf, np.asarray(pcm, dtype=np.float64)])
        buf, out = self._buf, []
        while (p := int(self._pos)) + SEEK + FRAME <= len(buf):
            if self._end is None:
                s = p
                out.append(buf[s:s + HOP])
            else:
                tail = buf[self._end - HOP:self._end]
                lo = max(0, p - SEEK)
                zone = buf[lo:p + SEEK + HOP]
                energy = np.concatenate([[0.0], np.cumsum(zone * zone)])
                s = lo + int(np.argmax(np.correlate(zone, tail, "valid") / np.sqrt(energy[HOP:] - energy[:-HOP] + 1.0)))
                out.append(tail * (1 - _UP) + buf[s:s + HOP] * _UP)
            self._end = s + FRAME
            self._pos += HOP * self.speed
        drop = min(int(self._pos) - SEEK, len(buf)) if self._end is None else min(int(self._pos) - SEEK, self._end - HOP)
        if drop > 0:
            self._buf = buf[drop:].copy()
            self._pos -= drop
            if self._end is not None:
                self._end -= drop
        return self._int(np.concatenate(out) if out else np.zeros(0))

    def flush(self) -> np.ndarray:
        """What was waiting, at its own speed."""
        rest = self._buf if self._end is None else self._buf[self._end - HOP:]
        self._buf, self._pos, self._end = np.zeros(0), 0.0, None
        return self._int(rest)

    @staticmethod
    def _int(x: np.ndarray) -> np.ndarray:
        return np.clip(np.rint(x), -32768, 32767).astype(np.int16)
