"""LR-FHSS signals for the tests and the demo: GMSK (BT = 1), each hop at its frequency and with a phase of its own."""
from __future__ import annotations

import math

import numpy as np
from scipy.special import erf

from . import lrfhss
from .lrfhss import BIT_RATE

FINE = 16                                                  # phase points per bit; interpolated between them


def _phase(bits: np.ndarray) -> np.ndarray:
    """Phase at ``FINE`` points per bit, from one bit before to one bit after."""
    f = np.repeat(np.concatenate(([0.0], 2.0 * bits - 1, [0.0])), FINE)
    s = math.sqrt(math.log(2)) / (2 * math.pi) * FINE      # Gaussian filter with B T = 1
    t = np.arange(-FINE, FINE + 1)
    g = 0.5 * (erf((t + .5) / (s * math.sqrt(2))) - erf((t - .5) / (s * math.sqrt(2))))
    return np.concatenate(([0.0], np.cumsum(np.convolve(f, g / g.sum(), "same")))) * (math.pi / 2 / FINE)


class Frame:
    """A frame that begins at ``t0`` (seconds) in a channel centred at ``freq_hz``; ``render`` gives any stretch of it."""

    def __init__(self, payload: bytes, params: lrfhss.Params, *, freq_hz: float = 0.0, t0: float = 0.0, amp: float = 1.0, device_offset: int = 0,
                 cfo_hz: float = 0.0, clock_ppm: float = 0.0, seed: int = 0, lost=()) -> None:
        hops = lrfhss.encode(payload, params)
        off = lrfhss.hop_offsets(params, len(hops) - params.headers)[4 - params.headers:]
        self.T = (1 + clock_ppm * 1e-6) / BIT_RATE
        self.t0, self.amp, self.lost = t0, amp, set(lost)
        self.freqs = freq_hz + cfo_hz + off - device_offset * BIT_RATE
        self.phase = [_phase(b.astype(float)) for b in hops]
        self.starts = np.concatenate(([0], np.cumsum([len(b) for b in hops])))
        self.turn = np.random.default_rng(seed).uniform(0, 2 * math.pi, len(hops))
        self.duration = float(self.starts[-1]) * self.T

    def add(self, out: np.ndarray, t_first: float, fs: float, center_hz: float = 0.0) -> None:
        """Add the frame to ``out``, whose first sample is at the time ``t_first``."""
        for i, f in enumerate(self.freqs):
            if i in self.lost or abs(f - center_hz) > fs / 2:
                continue
            a, b = self.t0 + self.starts[i] * self.T, self.t0 + self.starts[i + 1] * self.T
            i0, i1 = max(0, math.ceil((a - t_first) * fs)), min(len(out), math.ceil((b - t_first) * fs))
            if i1 <= i0:
                continue
            t = t_first - a + np.arange(i0, i1) / fs
            ph = np.interp((t / self.T + 1) * FINE, np.arange(len(self.phase[i])), self.phase[i])
            out[i0:i1] += (self.amp * np.exp(1j * (ph + self.turn[i] + 2 * math.pi * np.mod((f - center_hz) * t, 1.0)))).astype(np.complex64)


def noise(n: int, fs: float, es_n0_db: float, seed: int = 0) -> np.ndarray:
    """White noise that leaves a signal of amplitude 1 at that energy per bit sent over the noise density."""
    s = math.sqrt(fs / BIT_RATE / 10 ** (es_n0_db / 10) / 2)
    r = np.random.default_rng(seed)
    return (s * (r.standard_normal(n, np.float32) + 1j * r.standard_normal(n, np.float32))).astype(np.complex64)


class FhssDemo:
    """A LoRaWAN uplink in LR-FHSS every ``PERIOD`` seconds at 867.9 MHz, with DR8 and DR9 in turns: a pure function of the sample index."""

    FREQ, PERIOD = 867.9e6, 6.0

    def __init__(self) -> None:
        self._frames: dict[int, Frame] = {}

    def _frame(self, k: int) -> Frame:
        f = self._frames.get(k)
        if f is None:
            from .synth import demo_lorawan_uplink
            r = np.random.default_rng(7000 + k)
            cr, bw, grid, headers = lrfhss.DATA_RATES["EU868 DR9" if k % 2 else "EU868 DR8"]
            p = lrfhss.Params(cr, bw, grid, headers, int(r.integers(0, 384)))
            f = Frame(demo_lorawan_uplink(k, r), p, freq_hz=self.FREQ, t0=k * self.PERIOD + 0.7, amp=0.02, device_offset=int(r.integers(-4, 4)),
                      cfo_hz=float(r.uniform(-400, 400)), seed=k)
            self._frames = {i: x for i, x in self._frames.items() if abs(i - k) < 3}
            self._frames[k] = f
        return f

    def render(self, center: float, fs: float, idx: np.ndarray) -> np.ndarray:
        out = np.zeros(len(idx), np.complex64)
        if len(idx) and abs(self.FREQ - center) < fs / 2 + 80e3:
            t = float(idx[0]) / fs
            for k in range(max(0, int(t / self.PERIOD) - 1), int((t + len(idx) / fs) / self.PERIOD) + 1):
                f = self._frame(k)
                if f.t0 < t + len(idx) / fs and f.t0 + f.duration > t:
                    f.add(out, t, fs, center)
        return out
