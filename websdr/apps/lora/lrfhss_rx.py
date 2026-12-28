"""LR-FHSS receiver: finds the frames anywhere in the capture, follows their hops and decodes them, several at the same time.

1. The power of every channel, 244 Hz apart (half a channel of the signal), is measured 41 times a second.  Only the channels with more power than
   the ones around them are looked into: a header lasts 0.23 s in one place, and LoRa or wide signals raise all the neighbours alike.  So nothing has
   to be tuned, and listening to the whole capture costs little.
2. Search in those: products of samples one bit apart, correlated with the 32 bits of the sync word.  The result does not depend on the frequency
   error, and is normalised by the energy, so neither on the level.  The few places that pass are correlated again, now coherently.
3. A header around that sync word gives the length, the coding rate, the bandwidth and the hop sequence, and with its place in the sequence, the
   centre of the channel: from there on everything is known.  Any one is enough.
4. Each fragment is taken out of the stored spectra at its exact frequency and time.  GMSK is received as BPSK turning 90 degrees per bit, with
   the phase of each hop measured by squaring; frequency and timing are tracked from hop to hop.  The bits go as likelihoods to the decoder.

Times inside are in *rows*: samples of the channel bank, 4 per bit.
"""
from __future__ import annotations

import collections
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import numpy as np
from scipy import fft as sfft

from ... import native
from . import lrfhss
from .lrfhss import BIT_RATE, BLOCK_BITS, HEADER_BITS

log = logging.getLogger("websdr.lora.lrfhss")

OS = 4                                                     # rows per bit
ROW_RATE = OS * BIT_RATE
SPACING = BIT_RATE / 2
SYNC_AT = 42                                               # bits of a header before the sync word
GAIN = math.pi / 4                                         # of the matched filter, for the signal
SEARCH_MIN, SYNC_MIN = 0.19, 0.36                          # squared correlations, 0..1
KEEP_S = 1.0                                               # spectra kept, to go back to the beginning of a header
MAP_ROWS = 48                                              # rows in each line of the power history (24.6 ms)
MAP_S = 17.0                                               # the longest frame lasts 14.6 s
MAX_JOBS = 32
ISI = 1.6                                                  # power of a clean signal over the one that squaring finds: neighbour bits leak in
MARGIN_HZ = 6000.0                                         # shown on each side of a channel
HOT, HOT_LINES, HOT_GROUP = 1.45, 7, 32                    # power over the median of its group of channels, during most of a header, to be looked into

WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))
_POOL = ThreadPoolExecutor(WORKERS, thread_name_prefix="lrfhss")


def _signs(bits) -> np.ndarray:
    return 2.0 * np.asarray(bits, np.float32) - 1


_SYNC = _signs(lrfhss.to_bits(lrfhss.SYNC_WORD.to_bytes(4, "big")))


def _chain(signs) -> np.ndarray:
    """Phase states (n + 1) of n bits: +1 / -1 once the quarter turn per bit is taken away, and that quarter turn."""
    c = np.concatenate(([1.0], np.cumprod(signs)))
    return c * 1j ** (np.arange(len(c)) % 4)


_SYNC_REF = np.conj(_chain(_SYNC))


class Bank:
    """Spectra of the capture, and any narrow channel out of them."""

    def __init__(self, fs: float) -> None:
        fr = Fraction(ROW_RATE / float(fs)).limit_denominator(200_000)
        up, down = fr.numerator, fr.denominator
        self.fs = float(fs)
        self.L = down * math.ceil(0.0062 * fs / down)                              # overlap: three bits
        hop = down * max(1, math.ceil((0.05 * fs - self.L) / down))
        self.hop, self.N = hop, hop + self.L
        self.M, self.R, self.skip = self.N * up // down, hop * up // down, self.L * up // down
        self.step = self.fs / self.N
        self.delay = self.L / 2 / self.fs                                          # seconds
        top = self.N // 2 - 1
        self.k_lo, self.k_hi = -top + self.M // 2, top - self.M // 2
        n = max(0, int((self.k_hi - self.k_lo) * self.step / SPACING)) + 1
        self.k = self.k_lo + np.round(np.arange(n) * SPACING / self.step).astype(np.int64)
        self.freqs = self.k * self.step                                            # Hz from the centre of the capture
        self._around = np.fft.fftfreq(self.M, 1.0 / self.M).astype(np.int64)
        self._base = self.k_lo - self.M // 2 - 1
        self._f = self._around * self.step
        self._H = self._response(self._f).astype(np.complex64)
        self._idx = np.arange(self._base, self.k_hi + self.M // 2 + 2) % self.N
        self.blocks: collections.deque = collections.deque()                       # (number, spectrum)
        self.next = 0
        self._pend = np.zeros(self.L, np.complex64)

    def _response(self, f: np.ndarray) -> np.ndarray:
        """Matched filter: half a period of a cosine, two bits long, 1 at 0 Hz.  With a delay, so that it is causal."""
        x = f / BIT_RATE
        d = 1 - (4 * x) ** 2
        h = np.where(np.abs(d) < 1e-6, math.pi / 4, np.cos(2 * math.pi * x) / np.where(np.abs(d) < 1e-6, 1, d))
        edge = np.clip((np.abs(x) - 1.6) / 0.35, 0, 1)
        return h * np.cos(edge * math.pi / 2) ** 2 * np.exp(-2j * math.pi * f * self.delay)

    def push(self, iq: np.ndarray):
        """Yields after every block completed."""
        buf = np.concatenate((self._pend, iq.astype(np.complex64, copy=False)))
        at = 0
        while len(buf) - at >= self.N:
            X = sfft.fft(buf[at:at + self.N])[self._idx]
            at += self.hop
            b, self.next = self.next, self.next + 1
            self.blocks.append((b, X))
            while len(self.blocks) * self.R > KEEP_S * ROW_RATE + self.R:
                self.blocks.popleft()
            yield b
        self._pend = buf[at:].copy()

    def channels(self, cols: np.ndarray, first: int, n: int) -> np.ndarray:
        """Rows ``first`` to ``first + n`` of some of the channels: (rows, len(cols))."""
        out, k = np.zeros((n, len(cols)), np.complex64), self.k[cols]
        take = k[:, None] + self._around[None, :] - self._base
        for b, X in self.blocks:
            a0, a1 = max(first, b * self.R), min(first + n, (b + 1) * self.R)
            if a1 > a0:
                y = sfft.ifft(X[take] * self._H, axis=1)[:, self.skip + a0 - b * self.R:self.skip + a1 - b * self.R]
                turn = np.exp(-2j * math.pi * ((k * (b * self.hop - self.L)) % self.N) / self.N) * (self.M / self.N)
                out[a0 - first:a1 - first] = (y * turn[:, None].astype(np.complex64)).T
        return out

    @property
    def rows(self) -> int:
        return self.next * self.R

    def covers(self, freq: float) -> bool:
        return self.k_lo * self.step - SPACING <= freq <= self.k_hi * self.step + SPACING

    def take(self, freq: float, row: float, n: int) -> np.ndarray | None:
        """``n`` rows from ``row`` (it may be a fraction) at exactly ``freq``; None if they are no longer or not yet there."""
        first, frac = math.floor(row), row - math.floor(row)
        if not self.blocks or first < self.blocks[0][0] * self.R or first + n > self.rows or not self.covers(freq):
            return None
        k = min(max(int(round(freq / self.step)), self.k_lo), self.k_hi)
        rest = freq - k * self.step
        H = self._response(self._f - rest) * np.exp(2j * math.pi * self._f * frac / ROW_RATE) * (self.M / self.N)
        out = np.empty(n, np.complex128)
        for b, X in self.blocks:
            a0, a1 = max(first, b * self.R), min(first + n, (b + 1) * self.R)
            if a1 <= a0:
                continue
            y = np.fft.ifft(X[k + self._around - self._base] * H)[self.skip:]
            out[a0 - first:a1 - first] = y[a0 - b * self.R:a1 - b * self.R] * np.exp(-2j * math.pi * (k * (b * self.hop - self.L) % self.N) / self.N)
        t = (first + frac + np.arange(n)) / ROW_RATE
        # the bank is turned back by k steps at whole rows; the fraction of a row belongs to the carrier too
        return out * np.exp(-2j * math.pi * (np.mod(rest * t, 1.0))) * np.exp(2j * math.pi * rest * self.delay)


class Meter:
    """Power of every channel of ``bank`` in each line of ``MAP_ROWS`` rows, as the matched filter would give it, without computing the filters."""

    def __init__(self, bank: Bank) -> None:
        self.bank = bank
        self.every = MAP_ROWS * bank.fs / ROW_RATE                                 # samples
        self.W = int(1.5 * self.every)
        self.n = sfft.next_fast_len(self.W)
        self.window = np.hanning(self.W).astype(np.float32)
        df, sub = bank.fs / self.n, SPACING / 2                                    # first in steps of half the spacing, then the shape of the filter
        taps = math.ceil(2 * BIT_RATE / sub)
        lo = bank.freqs[0] - (taps + 0.5) * sub
        self.edges = np.clip(np.round((lo + np.arange(2 * len(bank.k) + 2 * taps) * sub) / df).astype(np.int64) + self.n // 2, 0, self.n - 1)
        h = np.abs(bank._response(np.arange(-taps, taps + 1) * sub)) ** 2
        self.kernel = [(j, np.float32(w * df / (bank.fs * float(np.sum(self.window ** 2))))) for j, w in enumerate(h) if w > 1e-5]    # smaller ones are slow: denormals
        self.line = 0
        self._buf, self._at = np.zeros(0, np.complex64), 0                         # samples from number _at

    def push(self, iq: np.ndarray) -> None:
        self._buf = np.concatenate((self._buf, iq.astype(np.complex64, copy=False)))

    def lines(self, until: int):
        """The lines that end before the sample ``until``, and whether each one is whole: the first ones begin before the capture."""
        while True:
            a = int(round((self.line + 0.5) * self.every - self.bank.L / 2 - self.W / 2))
            if a + self.W > until:
                break
            x = self._buf[max(0, a - self._at):max(0, a + self.W - self._at)]
            X = sfft.fft(np.concatenate((np.zeros(self.W - len(x), np.complex64), x)) * self.window, self.n)
            p = np.fft.fftshift(X.real ** 2 + X.imag ** 2)
            self.line += 1
            q, n = np.add.reduceat(p, self.edges)[:-1], 2 * len(self.bank.k)
            yield sum(w * q[j:j + n:2] for j, w in self.kernel), a >= 0
        drop = max(0, a - self._at)
        self._buf, self._at = self._buf[drop:], self._at + drop


def nominal(freq: float, grid: int, known=()) -> float:
    """The channel configured in a device seen around ``freq``: its own offset and the error of both clocks are a few kHz.  One of the channels being
    listened to, or a multiple of 100 kHz, or as measured if there is none so close."""
    near = min(known, key=lambda k: abs(k - freq), default=freq + 1e9)
    if abs(near - freq) > (8e3 if grid else 16e3):
        near = round(freq / 1e5) * 1e5
    return float(near) if abs(near - freq) <= (8e3 if grid else 16e3) else float(round(freq / 100) * 100)


def _box(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Likelihood of the product of two signs."""
    return np.sign(a) * np.sign(b) * np.minimum(np.abs(a), np.abs(b)) + np.log1p(np.exp(-np.abs(a + b))) - np.log1p(np.exp(-np.abs(a - b)))


def _demod(y: np.ndarray, noise: float, span_hz: float) -> dict:
    """Soft bits of one hop.  ``y``: 3 columns (a quarter of a bit early, in time, late) with the phase states of the hop (bits + 1)."""
    n = len(y)
    m = np.arange(n) - (n - 1) / 2
    z = y * (-1j) ** (np.arange(n) % 4)[:, None]
    sq = z ** 2
    df = np.linspace(-span_hz, span_hz, 2 * max(1, int(math.ceil(span_hz / 0.75))) + 1) if span_hz else np.zeros(1)
    W = np.exp(-4j * math.pi * np.outer(df, m) / BIT_RATE)
    S = np.abs(W @ sq[:, 1])
    i = int(np.argmax(S))
    f = float(df[i])
    if 0 < i < len(df) - 1:
        f += _peak(S[i - 1], S[i], S[i + 1]) * float(df[1] - df[0])
    w = np.exp(-4j * math.pi * f * m / BIT_RATE)
    s = w @ sq
    r = np.real(z[:, 1] * np.exp(-2j * math.pi * f * m / BIT_RATE) * np.exp(-0.5j * np.angle(s[1])))
    p, a2 = float(np.mean(np.abs(y[:, 1]) ** 2)), float(abs(s[1])) / n
    var = max(p - ISI * a2, noise, 0.01 * p, 1e-30)
    L = np.clip(4 * math.sqrt(a2) * r / var, -40, 40)
    e = np.abs(s)
    late = _peak(*e) if e[1] >= max(e[0], e[2]) else 0.5 * np.sign(e[2] - e[0])
    return {"soft": -_box(L[:-1], L[1:]), "f": f, "late": 0.25 * late, "amp2": a2, "var": var, "snr": a2 / var}


def _trace(wave: np.ndarray | None, soft: np.ndarray, sent: np.ndarray | None) -> dict | None:
    """A hop bit by bit, for the picture: frequency (Hz from its carrier, between samples) and phase (degrees, from 0 at the beginning), 4 per bit.
    ``bits``: the ones received after the two of guard, with the reliability of each one; ``sent``: the right ones, if known."""
    if wave is None or not len(wave):
        return None
    step = np.angle(wave[1:] * np.conj(wave[:-1]))
    phase = np.concatenate(([0.0], np.cumsum(step)))
    bits = (np.asarray(soft) < 0).astype(int)
    return {"hz": np.round(step * ROW_RATE / (2 * math.pi)).astype(int).tolist(), "deg": np.round(np.degrees(phase)).astype(int).tolist(),
            "bits": "".join(map(str, bits)), "soft": np.round(np.abs(np.asarray(soft)), 1).tolist(),
            "sent": None if sent is None else "".join(str(int(b)) for b in sent)}


def _peak(a: float, b: float, c: float) -> float:
    """Where the maximum of a parabola through three points is, in steps from the middle one."""
    d = a - 2 * b + c
    return float(np.clip(0.5 * (a - c) / d, -0.5, 0.5)) if d < 0 else 0.0


def _measure(y: np.ndarray, signs: np.ndarray) -> tuple[float, float]:
    """Power of the signal and of the rest in a hop whose bits are known."""
    c = _chain(signs)
    n = len(c)
    m = np.arange(n) - (n - 1) / 2
    pad = np.concatenate((np.zeros(2), c, np.zeros(2)))
    taps = [pad[2 - k:2 - k + n] for k in ((0, -1, 1, -2, 2) if n > 24 else (0, -1, 1))]             # the neighbours leak into each one
    A = np.stack(taps + [t * m for t in taps[:3]], axis=1)[2:-2]                                     # and a small frequency error; not the edges
    x, *_ = np.linalg.lstsq(A, y[2:-2], rcond=None)
    rest = y[2:-2] - A @ x
    return float(abs(x[0]) ** 2), float(np.sum(np.abs(rest) ** 2) / max(1, n - 4 - A.shape[1]))


class Job:
    """A frame being received: everything is known since a header was decoded."""

    def __init__(self, hdr: dict) -> None:
        p = hdr["params"]
        self.length, self.cr, self.p = hdr["length"], p.cr, p
        self.sizes = lrfhss.fragments(self.length, p.cr)
        self.offsets = lrfhss.hop_offsets(p, len(self.sizes))
        self.key = (self.length, p.cr, p.bw, p.grid, p.hop_id, p.hopping)
        self.headers: dict[int, dict] = {}
        self.frags: list[dict] = []
        self.add(hdr)

    def add(self, hdr: dict) -> None:
        best = max((h["amp2"] for h in self.headers.values()), default=0.0)
        if hdr["amp2"] < best / 100 or hdr["amp2"] < self.headers.get(hdr["index"], hdr)["amp2"]:
            return                                                                   # a spurious copy of a strong signal
        if hdr["amp2"] > best * 100:
            self.headers.clear()
        self.headers[hdr["index"]] = hdr
        if self.frags:
            return
        self.row = hdr["row"] + (hdr["index"] + 1) * HEADER_BITS * OS                # where the data begin
        self.base = hdr["freq"] - self.offsets[3 - hdr["index"]]

    def matches(self, hdr: dict) -> bool:
        p = hdr["params"]
        row = hdr["row"] + (hdr["index"] + 1) * HEADER_BITS * OS
        return (hdr["length"], p.cr, p.bw, p.grid, p.hop_id, p.hopping) == self.key and abs(row - self.start_row) < 4 * OS

    @property
    def start_row(self) -> float:
        return self.row - sum(f["moved"] for f in self.frags)


class Receiver:
    """``process(iq)`` returns the frames completed, wherever they are.  Frequencies in Hz; ``channels``: the ones known, to name them (``nominal``)."""

    def __init__(self, fs: float, center_hz: float, channels=(), *, t0: float | None = None) -> None:
        self.fs, self.center, self.channels = float(fs), float(center_hz), tuple(channels)
        self.bank = Bank(fs)
        self.meter = Meter(self.bank)
        self.t0 = time.time() if t0 is None else t0
        self.live = t0 is None
        self.jobs: list[Job] = []
        self._pending: list[tuple[float, float, float, float]] = []                   # sync words whose header is not complete: (row, freq, power, channel)
        self._searched = 0                                                           # rows
        n = len(self.bank.k)
        groups = max(1, n // HOT_GROUP)                                              # the last channels go with the last whole group
        self._grouped = groups * min(n, HOT_GROUP)
        self._group = np.minimum(np.arange(n) // HOT_GROUP, groups - 1)
        self.floor = np.zeros(n, np.float32)                                         # noise in each channel
        self._settled = False
        self.map: collections.deque = collections.deque(maxlen=int(MAP_S * ROW_RATE / MAP_ROWS))
        self._over: collections.deque = collections.deque(maxlen=60)                 # the last lines over the level of their surroundings
        self.map_row = 0                                                             # row where the next line begins
        self.new_lines: list[np.ndarray] = []
        self.counts = collections.Counter()

    # -------------------------------------------------------------------------------------- blocks
    def process(self, iq: np.ndarray) -> list[dict]:
        out = []
        self.meter.push(iq)
        for _ in self.bank.push(iq):
            if self.live:                                                            # the clock of the computer when the block ended
                self.t0 = min(self.t0, time.time() - self.bank.next * self.bank.hop / self.fs) if self.bank.next > 1 else time.time() - self.bank.hop / self.fs
            self._power()
            self._search()
            self._headers()
            out += self._follow()
        return out

    def when(self, row: float) -> float:
        return self.t0 + row / ROW_RATE - self.bank.delay

    def _power(self) -> None:
        for ln, whole in self.meter.lines(self.bank.next * self.bank.hop):
            around = np.median(ln[:self._grouped].reshape(-1, min(len(ln), HOT_GROUP)), axis=1).astype(np.float32)[self._group]
            self.floor = self.floor + 0.05 * (around - self.floor) if self._settled else around
            self._settled = whole
            self.map.append(ln)
            self._over.append(ln / (around + 1e-30))
            self.new_lines.append(ln)
            self.map_row += MAP_ROWS

    def noise_at(self, freq: float) -> float:
        return float(self.floor[self._column(freq)])

    def _column(self, freq: float) -> int:
        return min(max(int(round((freq - self.bank.freqs[0]) / SPACING)), 0), len(self.floor) - 1)

    # -------------------------------------------------------------------------------------- search
    def _hot(self, first: int, last: int) -> np.ndarray:
        """Channels where a header may have its sync word beginning in these rows."""
        base = self.map_row // MAP_ROWS - len(self._over)
        i0 = max(0, (first - SYNC_AT * OS) // MAP_ROWS + 1 - base)
        i1 = (last + (HEADER_BITS - SYNC_AT) * OS) // MAP_ROWS - base
        over = np.stack([self._over[i] for i in range(i0, min(i1 + 1, len(self._over)))])
        if len(over) > HOT_LINES:
            c = np.concatenate((np.zeros((1, over.shape[1]), np.float32), np.cumsum(over, axis=0)))
            level = (c[HOT_LINES:] - c[:-HOT_LINES]).max(axis=0) / HOT_LINES
        else:
            level = over.mean(axis=0)
        hot = level > HOT
        for _ in range(2):                                                           # and the ones next to them
            hot[1:-1] |= hot[2:] | hot[:-2]
        return np.flatnonzero(hot)

    def _search(self) -> None:
        end = min(self.bank.rows, self.map_row) - (HEADER_BITS - SYNC_AT) * OS
        if end - self._searched < MAP_ROWS:
            return
        first = max(0, self._searched - 4)                                            # 4 rows again, so that a maximum on the edge is seen whole
        rows, self._searched = end - first, end
        cols = self._hot(first, end)
        if not len(cols):
            return
        x = self.bank.channels(cols, first, rows + 128)
        ratio = np.zeros((rows, len(self.floor)), np.float32)
        ratio[:, cols] = some = self._correlate(x, rows)
        r, c = np.nonzero(some > SEARCH_MIN)
        c = cols[c]                                                                  # maxima in time, and in frequency if weak
        v, w = ratio[r, c], ratio.shape[1]
        ok = (v >= ratio[np.maximum(r - 1, 0), c]) & (v >= ratio[np.minimum(r + 1, rows - 1), c])
        ok &= (v > 0.35) | ((v >= ratio[r, np.maximum(c - 1, 0)]) & (v >= ratio[r, np.minimum(c + 1, w - 1)]))
        r, c = r[ok], c[ok]
        if not len(r):
            return
        self.counts["candidates"] += len(r)
        v = x[r[:, None] + OS * np.arange(33)[None, :], np.searchsorted(cols, c)[:, None]]
        F = np.fft.fft(v * _SYNC_REF, 128, axis=1)
        P = F.real ** 2 + F.imag ** 2
        i = np.argmax(P, axis=1)
        q = P[np.arange(len(i)), i] / (33 * np.sum(np.abs(v) ** 2, axis=1) + 1e-30)
        # A strong signal is seen in several channels, and far ones give a wrong frequency (it repeats every 488 Hz): the strongest one counts.
        f = self.bank.freqs[c]
        for j in sorted(np.flatnonzero(q > SYNC_MIN), key=lambda j: -P[j, i[j]]):
            row, fr = int(r[j]) + first, float(f[j])
            if all(abs(row - o[0]) > 6 or abs(fr - o[3]) > 1.6 * BIT_RATE for o in self._pending):
                self._pending.append((row, fr + float(np.fft.fftfreq(128, 1 / BIT_RATE)[i[j]]), float(P[j, i[j]]), fr))
                self.counts["syncs"] += 1

    def _correlate(self, x: np.ndarray, rows: int) -> np.ndarray:
        lib = native.get("lrfhss")
        if lib:
            ratio = np.empty((rows, x.shape[1]), np.float32)
            ch, part = x.shape[1], 128 * max(1, -(-x.shape[1] // 128 // WORKERS))
            jobs = [(x.ctypes.data, rows, ch, c, min(ch, c + part), _SYNC.ctypes.data, ratio.ctypes.data) for c in range(0, ch, part)]
            if not any(_POOL.map(lambda j: lib.lrfhss_sync(*j), jobs) if len(jobs) > 1 and ch > 1000 else [lib.lrfhss_sync(*j) for j in jobs]):
                return ratio
        d = x[OS:] * np.conj(x[:-OS])
        p = x.real ** 2 + x.imag ** 2
        e = 0.5 * (p[OS:] + p[:-OS])
        s, en = np.zeros((rows, x.shape[1]), np.complex64), np.zeros((rows, x.shape[1]), np.float32)
        for k in range(32):
            if _SYNC[k] > 0:
                s += d[OS * k:OS * k + rows]
            else:
                s -= d[OS * k:OS * k + rows]
            en += e[OS * k:OS * k + rows]
        return (s.real ** 2 + s.imag ** 2) / (en * en + 1e-30)

    # -------------------------------------------------------------------------------------- headers
    def _headers(self) -> None:
        wait = []
        for cand in sorted(self._pending, key=lambda o: -o[2]):                       # the strongest first: the others may be its spurious copies
            row, f = cand[:2]
            if row + (HEADER_BITS - SYNC_AT + 1) * OS + 8 > self.bank.rows:
                wait.append(cand)
                continue
            hdr = self._header(row, f)
            if hdr is None:
                self.counts["bad_headers"] += 1
                continue
            self.counts["headers"] += 1
            old = next((j for j in self.jobs if j.matches(hdr)), None)
            if old:
                old.add(hdr)
            elif len(self.jobs) < MAX_JOBS:
                self.jobs.append(Job(hdr))
        self._pending = wait

    def _header(self, row: float, f: float) -> dict | None:
        """Decode the header whose sync word begins at ``row``."""
        for _ in range(2):                                                           # timing and frequency on the sync word
            v = self.bank.take(f, row - 2, 33 * OS + 2)
            if v is None:
                return None
            v = v[(np.arange(33) * OS)[:, None] + np.arange(5)[None, :]] * _SYNC_REF[:, None]
            F = np.abs(np.fft.fft(v, 1024, axis=0)) ** 2
            i, c = np.unravel_index(int(np.argmax(F)), F.shape)
            f += np.fft.fftfreq(1024, 1 / BIT_RATE)[i] + _peak(F[i - 1, c], F[i, c], F[(i + 1) % 1024, c]) * BIT_RATE / 1024
            row += c - 2 + (_peak(F[i, c - 1], F[i, c], F[i, c + 1]) if 0 < c < 4 else 0)
        start = row - SYNC_AT * OS
        y = self._hop(f, start, HEADER_BITS)
        if y is None:
            return None
        d = _demod(y, self.noise_at(f), 5.0)
        hdr = lrfhss.decode_header(d["soft"])
        if hdr is None:
            return None
        sent = lrfhss.header_bits(hdr["params"], hdr["length"], hdr["index"])
        errors = int(np.sum((d["soft"][2:] < 0) != (sent[2:] == 1)))
        if errors > 28:                                                              # noise gives a valid CRC once in 256 times, but not close to it
            return None
        f += d["f"]
        a2, var = _measure(self._hop(f, start, HEADER_BITS)[:, 1], _signs(sent))
        return {**hdr, "row": start + d["late"] * OS * 0.5, "freq": f, "errors": errors, "amp2": a2, "var": var, "wave": self._wave(f, start, HEADER_BITS), "soft": d["soft"], "sent": sent}

    def _hop(self, f: float, row: float, bits: int) -> np.ndarray | None:
        v = self.bank.take(f, row - 1, bits * OS + 3)
        return None if v is None else v[(np.arange(bits + 1) * OS)[:, None] + np.arange(3)[None, :]]

    def _wave(self, f: float, row: float, bits: int) -> np.ndarray | None:
        """The signal of a hop, 4 samples per bit, from the beginning of the first bit to the end of the last one; to be looked at."""
        v = self.bank.take(f, row, bits * OS + 1)
        return None if v is None else v.astype(np.complex64)

    # -------------------------------------------------------------------------------------- data
    def _follow(self) -> list[dict]:
        out = []
        for job in list(self.jobs):
            while len(job.frags) < len(job.sizes):
                n = job.sizes[len(job.frags)] + lrfhss.GUARD_BITS
                if job.row + n * OS + 8 > self.bank.rows:
                    break
                self._fragment(job, n)
            else:
                self.jobs.remove(job)
                ev = self._finish(job)
                if ev:
                    out.append(ev)
        return out

    def _fragment(self, job: Job, n: int) -> None:
        f, row = job.base + job.offsets[4 + len(job.frags)], job.row
        y = self._hop(f, row, n)
        fr = {"freq": f, "row": row, "bits": n, "soft": np.zeros(n - 2, np.float32), "snr": 0.0, "moved": n * OS, "outside": y is None}
        if y is not None:
            d = _demod(y, self.noise_at(f), 4.0)
            fr.update(soft=d["soft"][2:].astype(np.float32), snr=d["snr"], amp2=d["amp2"], var=d["var"], y=y[:, 1], f=d["f"], late=d["late"], wave=self._wave(f + d["f"], row, n))
            trust = min(1.0, d["snr"] / 4) * min(1.0, n / 30)
            if d["snr"] > 1:
                job.base += 0.3 * trust * d["f"]
                fr["moved"] += 0.2 * trust * d["late"] * OS
        job.frags.append(fr)
        job.row += fr["moved"]

    def _finish(self, job: Job) -> dict | None:
        soft = [f["soft"] for f in job.frags]
        level = np.array([f.get("amp2", 0.0) for f in job.frags])
        usual = float(np.median(level[level > 0])) if (level > 0).any() else 0.0
        order = np.argsort([f["snr"] for f in job.frags])
        # as received; all hops alike; without the hops where another signal was much stronger; without the worst ones
        tries = [("", lambda i: 1.0), ("equal weights", lambda i: 1 / (float(np.mean(np.abs(soft[i]))) + 1e-9)),
                 ("strong interference erased", lambda i: float(level[i] < 6 * usual))]
        tries += [(f"{k} worst fragments erased", lambda i, k=k: float(i not in order[:k])) for k in range(1, max(2, len(soft) // 3 + 1))]
        dec, how = None, ""
        for name, w in tries:
            d = lrfhss.decode_data(np.concatenate([s * w(i) for i, s in enumerate(soft)]), job.length, job.cr)
            if dec is None or d["crc_ok"]:
                dec, how = d, name
            if d["crc_ok"]:
                break
        heads = list(job.headers.values())
        if not dec["crc_ok"]:
            # without a CRC to say so: is it a frame at all?
            seen = np.mean([f["snr"] > 1.3 and f.get("amp2", 0) > 1.5 * self.noise_at(f["freq"]) for f in job.frags]) if job.frags else 0
            if len(heads) < 2 and (heads[0]["errors"] > 14 or seen < 0.4):
                self.counts["dropped"] += 1
                return None
        self.counts["frames"] += 1
        return self._event(job, dec, how)

    def _event(self, job: Job, dec: dict, how: str) -> dict:
        p, ok = job.p, dec["crc_ok"]
        db = lambda v: float(10 * math.log10(max(v, 1e-20)))
        sent = lrfhss.encode_data(dec["payload"], p.cr) if ok and dec["payload"] else None
        hops, waves, at = [], [], 0
        begin = job.start_row
        last = min(job.headers)
        head = job.headers[last]
        top = max(job.headers)
        while top < 3 and self._heard(head["freq"] - job.offsets[3 - last] + job.offsets[2 - top], begin - (top + 2) * HEADER_BITS * OS, head["amp2"]):
            top += 1                                                                 # it was sent, but could not be decoded
        for i in range(top, -1, -1):
            h = job.headers.get(i)
            hops.append({"kind": "header", "index": i, "freq_hz": self.center + (h["freq"] if h else head["freq"] - job.offsets[3 - last] + job.offsets[3 - i]),
                         "t_ms": ((top - i) * HEADER_BITS) / BIT_RATE * 1000, "ms": HEADER_BITS / BIT_RATE * 1000, "bits": HEADER_BITS,
                         "ok": h is not None, "errors": h["errors"] if h else None, "snr_db": db(h["amp2"] / h["var"]) if h else None})
            waves.append(_trace(h["wave"], h["soft"][2:], h["sent"][2:]) if h else None)
        t = (top + 1) * HEADER_BITS
        amps, vs = [h["amp2"] for h in job.headers.values()], [h["var"] for h in job.headers.values()]
        for i, f in enumerate(job.frags):
            n = f["bits"] - 2
            errors, snr = None, f["snr"]
            if not f["outside"]:
                a2, var = f["amp2"], f["var"]
                if sent is not None:
                    bits = np.concatenate(([0, 0], sent[at:at + n]))
                    errors = int(np.sum((f["soft"] < 0) != (bits[2:] == 1)))
                    if n > 8:
                        a2, var = _measure(f["y"], _signs(bits))
                    snr = a2 / var
                if n > 8:
                    amps.append(a2)
                    vs.append(var)
            hops.append({"kind": "data", "index": i, "freq_hz": self.center + f["freq"], "t_ms": t / BIT_RATE * 1000, "ms": f["bits"] / BIT_RATE * 1000,
                         "bits": n, "ok": not f["outside"] and (errors is None or errors <= n // 4), "errors": errors, "outside": f["outside"],
                         "snr_db": None if f["outside"] else db(snr)})
            waves.append(_trace(f.get("wave"), f["soft"], None if sent is None else sent[at:at + n]))
            t += f["bits"]
            at += n
        seen = head["freq"] - job.offsets[3 - last] + self.center                      # centre of the hops
        channel = nominal(seen, p.grid, self.channels)
        off = seen - channel                                                         # device offset and frequency error together
        unit = int(np.clip(round(off / BIT_RATE), -3 if p.grid else -25, 4 if p.grid else 26))
        first = begin - (top + 1) * HEADER_BITS * OS
        a2, var = float(np.median(amps)), float(np.median(vs))
        text = dec["payload"].decode("latin-1")
        end = job.frags[-1]["row"] + job.frags[-1]["bits"] * OS if job.frags else begin
        return {"kind": "packet", "modulation": "lrfhss", "t": self.when(first), "freq_hz": channel, "center_hz": seen, "bw_hz": lrfhss.BW_HZ[p.bw], "bw_code": p.bw,
                "grid_hz": lrfhss.GRID_HZ[p.grid], "cr": lrfhss.CR_NAMES[p.cr], "headers": top + 1, "headers_ok": len(job.headers), "hop_id": p.hop_id,
                "hopping": p.hopping, "data_rate": next((n for n, (cr, bw, g, _) in lrfhss.DATA_RATES.items() if (cr, bw, g) == (p.cr, p.bw, p.grid)), None),
                "offset_hz": off, "device_offset": -unit, "cfo_hz": off - unit * BIT_RATE, "snr_db": db(a2 / var), "rssi_dbfs": db(a2 / GAIN ** 2),
                "duration_ms": (end - first) / ROW_RATE * 1000, "airtime_ms": lrfhss.airtime_ms(job.length, p.cr, top + 1),
                "clock_ppm": (sum(f["moved"] - f["bits"] * OS for f in job.frags) / max(1, sum(f["bits"] * OS for f in job.frags)) * 1e6) if len(job.frags) > 5 else None,
                "hops": hops, "sync_word": "%08x" % lrfhss.SYNC_WORD, "header_hex": head["raw_hex"], "recovery": how if ok else "",
                "decoded": {"header_ok": True, "length": job.length, "crc_present": True, "crc_ok": ok, "crc_rx": dec["crc_rx"], "crc_calc": dec["crc_calc"],
                            "payload_hex": dec["payload"].hex(), "payload_ascii": "".join(ch if " " <= ch <= "~" else "." for ch in text),
                            "corrected": sum(h["errors"] or 0 for h in hops if h["kind"] == "data") if ok else None},
                "_waves": waves, "_map": self._picture(first, end, seen - self.center, lrfhss.BW_HZ[p.bw] / 2 + MARGIN_HZ)}

    def _heard(self, freq: float, row: float, like: float) -> bool:
        """Was there something like ``like`` where a header should have been?"""
        i0 = len(self.map) - (self.map_row - row) / MAP_ROWS
        lines = [self.map[i] for i in range(max(0, math.ceil(i0)), min(len(self.map), int(i0 + HEADER_BITS * OS / MAP_ROWS)))]
        if len(lines) < 5 or not self.bank.covers(freq):
            return False
        c = self._column(freq)
        return float(np.median([ln[c] for ln in lines])) > max(4 * float(self.floor[c]), 0.3 * like)

    def _picture(self, first: float, end: float, freq: float, half: float, max_rows: int = 280, max_cols: int = 420) -> dict | None:
        """Power around a frame, time in columns and the lowest frequency in row 0: u8, 0 = noise, 255 = 40 dB more."""
        lines = list(self.map)
        base = self.map_row - len(lines) * MAP_ROWS
        i0, i1 = max(0, int((first - base) / MAP_ROWS) - 6), min(len(lines), int(math.ceil((end - base) / MAP_ROWS)) + 6)
        if i1 - i0 < 2:
            return None
        c0, c1 = self._column(freq - half), self._column(freq + half) + 1
        noise = float(np.median(self.floor[c0:c1]))
        P = np.stack([ln[c0:c1] for ln in lines[i0:i1]], axis=1)
        for ax, most in ((0, max_rows), (1, max_cols)):
            k = -(-P.shape[ax] // most)
            if k > 1:
                P = np.maximum.reduceat(P, np.arange(0, P.shape[ax], k), axis=ax)
        db = 10 * np.log10(P / (noise + 1e-30) + 1e-6)
        return {"u8": np.clip(db / 40 * 255, 0, 255).astype(np.uint8), "t0_ms": (base + i0 * MAP_ROWS - first) / ROW_RATE * 1000,
                "t1_ms": (base + i1 * MAP_ROWS - first) / ROW_RATE * 1000, "f0_hz": self.center + float(self.bank.freqs[c0]) - SPACING / 2,
                "f1_hz": self.center + float(self.bank.freqs[c1 - 1]) + SPACING / 2}

    def pop_lines(self, lo_hz: float, hi_hz: float, width: int = 512) -> tuple[list[np.ndarray], float, float]:
        """Power lines since the last call between two frequencies, the strongest of each group of channels: u8, half a dB per step from -130 dBFS.
        With the frequencies of the first and last channel."""
        new, self.new_lines = self.new_lines, []
        c0, c1 = self._column(lo_hz - self.center), self._column(hi_hz - self.center) + 1
        at = np.arange(0, c1 - c0, max(1, -(-(c1 - c0) // width)))
        return ([np.clip((10 * np.log10(np.maximum.reduceat(ln[c0:c1], at) + 1e-20) + 130) * 2, 0, 255).astype(np.uint8) for ln in new],
                self.center + float(self.bank.freqs[c0]), self.center + float(self.bank.freqs[c1 - 1]))

    def stats(self) -> dict:
        active = []
        for j in self.jobs:
            f = nominal(self.center + j.base, j.p.grid, self.channels)
            active.append({"freq_hz": f, "bw_hz": lrfhss.BW_HZ[j.p.bw], "done": len(j.frags), "fragments": len(j.sizes)})
        return {"noise_db": float(10 * math.log10(float(np.median(self.floor)) + 1e-20)), "receiving": len(self.jobs), "active": active,
                **{k: self.counts[k] for k in ("syncs", "headers", "frames", "dropped")}}
