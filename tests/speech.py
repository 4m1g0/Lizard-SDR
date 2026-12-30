"""Synthetic voice for the tests."""
import numpy as np

SAMPLE_RATE = 8000


def synth_speech(duration: float, f0: float, seed: int, formants=((700, 90), (1200, 110), (2600, 160))) -> np.ndarray:
    """Speech-like buzz: glottal pulse train through formant resonators, syllable envelope, vibrato."""
    from scipy import signal
    rng = np.random.default_rng(seed)
    n = int(duration * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    f = f0 * (1 + 0.04 * np.sin(2 * np.pi * 4.5 * t) + 0.03 * np.sin(2 * np.pi * 0.7 * t))
    phase = np.cumsum(f) / SAMPLE_RATE
    src = (phase % 1.0) * 2 - 1                      # sawtooth glottal source
    out = np.zeros(n)
    seg = max(1, int(0.18 * SAMPLE_RATE))            # a new "vowel" every ~180 ms
    for i in range(0, n, seg):
        shift = rng.uniform(0.75, 1.3)
        y = src[i:i + seg + 400].copy()
        for fc, bw in formants:
            fc2 = min(fc * shift, 3500)
            r = np.exp(-np.pi * bw / SAMPLE_RATE)
            th = 2 * np.pi * fc2 / SAMPLE_RATE
            y = signal.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], y)
        m = min(len(y), n - i)
        out[i:i + m] += y[:m] * np.hanning(len(y))[:m] if len(y) > 1 else 0
    syl = 0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(3.0, 4.5) * t + rng.uniform(0, 6))
    pauses = (np.sin(2 * np.pi * 0.35 * t + rng.uniform(0, 6)) > -0.7).astype(float)
    pauses = np.convolve(pauses, np.ones(400) / 400, mode="same")
    out = out * syl * pauses
    out *= 9000 / max(np.abs(out).max(), 1e-9)
    fade = np.minimum(1.0, np.minimum(np.arange(n), np.arange(n)[::-1]) / 400)
    return (out * fade).astype(np.int16)
