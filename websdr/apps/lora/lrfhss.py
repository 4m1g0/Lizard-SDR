"""LR-FHSS frames: coding, decoding, hop sequences and airtime. Pure functions, no radio (that is ``lrfhss_rx.py``).

A frame is a string of bits at 488.28125 bit/s (GMSK), cut into hops:

    header x 1..4   114 bits each: 2 guard, 40 coded, 32 sync word, 40 coded.  All say the same: length, coding rate, hop sequence...
    data fragments   50 bits each: 2 guard, 48 coded (the last one may be shorter)

Header: 32 bits + CRC-8, tail-biting convolutional code 1/2 (K = 5), interleaved.  Data: whitened payload + CRC-16 + 6 zeros,
convolutional code 1/3 (K = 7) punctured to 1/2, 2/3 or 5/6, interleaved over the whole frame.

The format is the one of Semtech's radio-independent encoder (``lr_fhss_mac.c``, Clear BSD licence, see NOTICE.md); the tests compare
frames and hop sequences with the output of that encoder.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from ... import native

BIT_RATE = 488.28125                                       # also the width of a channel in Hz
SYNC_WORD = 0x2C0F7995
HEADER_BITS, FRAGMENT_BITS, GUARD_BITS = 114, 48, 2
BLOCK_BITS = FRAGMENT_BITS + GUARD_BITS
CR_NAMES = ("5/6", "2/3", "1/2", "1/3")
GRID_HZ = (25390.625, 3906.25)                             # by grid code
BW_CHANNELS = (80, 176, 280, 376, 688, 792, 1480, 1584, 3120, 3224)
BW_HZ = tuple(n * BIT_RATE for n in BW_CHANNELS)           # occupied bandwidth, by bandwidth code
# LoRaWAN data rates (RP002): name -> (cr, bw code, grid, headers)
DATA_RATES = {"EU868 DR8": (3, 2, 1, 3), "EU868 DR9": (1, 2, 1, 2), "EU868 DR10": (3, 4, 1, 3), "EU868 DR11": (1, 4, 1, 2),
              "US915 DR5": (3, 8, 0, 3), "US915 DR6": (1, 8, 0, 2)}
_PUNCTURE = {0: (1, 1, 0, 0, 1, 0, 1, 0, 0, 0, 1, 0, 1, 0, 0), 1: (1, 1, 0, 0, 1, 0), 2: (1, 1, 0), 3: (1,)}


@dataclass(frozen=True)
class Params:
    cr: int = 3                                            # index of CR_NAMES
    bw: int = 2                                            # index of BW_CHANNELS
    grid: int = 1                                          # 0: 25.4 kHz, 1: 3.9 kHz
    headers: int = 3
    hop_id: int = 0
    hopping: bool = True

    @property
    def n_grid(self) -> int:
        return BW_CHANNELS[self.bw] // (8 if self.grid else 52)

    def check(self) -> "Params":
        if not (0 <= self.cr <= 3 and 0 <= self.bw < len(BW_CHANNELS) and self.grid in (0, 1) and 1 <= self.headers <= 4):
            raise ValueError("invalid LR-FHSS parameters")
        if not self.grid and self.bw < 6:
            raise ValueError("the 25.4 kHz grid needs a bandwidth of 722.7 kHz or more")
        if not 0 <= self.hop_id < hop_ids(self.grid, self.bw):
            raise ValueError(f"hop sequence must be 0..{hop_ids(self.grid, self.bw) - 1}")
        return self


def hop_ids(grid: int, bw: int) -> int:
    return 384 if grid == 0 or bw < 4 else 512


# ================================================================================================ bits, CRC, whitening
def to_bits(data: bytes) -> np.ndarray:
    return np.unpackbits(np.frombuffer(bytes(data), np.uint8))


def to_bytes(bits) -> bytes:
    return np.packbits(np.asarray(bits, np.uint8)).tobytes()


def crc8(data: bytes) -> int:
    c = 0xFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c << 1 ^ 0x2F) & 0xFF if c & 0x80 else c << 1
    return c


def crc16(data: bytes) -> int:
    c = 0xFFFF
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = (c << 1 ^ 0x755B) & 0xFFFF if c & 0x8000 else c << 1
    return c


@lru_cache(maxsize=1)
def _whitening() -> bytes:
    out, r = bytearray(), 0xFF
    for _ in range(256):
        out.append(r)
        r = (r << 1 | (r >> 7 ^ r >> 5 ^ r >> 4 ^ r >> 3) & 1) & 0xFF
    return bytes(out)


def _swap(b: int) -> int:
    return (b << 4 | b >> 4) & 0xFF


def whiten(data: bytes) -> bytes:
    return bytes(_swap(a ^ w) for a, w in zip(data, _whitening()))


def dewhiten(data: bytes) -> bytes:
    return bytes(_swap(a) ^ w for a, w in zip(data, _whitening()))


# ================================================================================================ convolutional codes
class Code:
    """Rate 1/n code.  ``out[state, bit]`` is the output word (first bit sent = most significant); next state = 2 state + bit."""

    def __init__(self, k: int, gens: tuple[int, ...]) -> None:
        self.k, self.n, self.states = k, len(gens), 1 << (k - 1)
        reg = np.arange(self.states)[:, None] * 2 + np.arange(2)[None, :]
        par = lambda v: np.array([bin(x).count("1") & 1 for x in v.ravel()]).reshape(v.shape)
        self.out_bits = np.stack([par(reg & g) for g in gens], axis=-1).astype(np.uint8)          # (states, 2, n)
        self._sign = (1 - 2 * self.out_bits.astype(np.float32))

    def encode(self, bits, tail_biting: bool = False) -> np.ndarray:
        s = 0
        if tail_biting:
            for b in bits[-(self.k - 1):]:
                s = (s << 1 | int(b)) & self.states - 1
        out = np.empty((len(bits), self.n), np.uint8)
        for i, b in enumerate(bits):
            out[i] = self.out_bits[s, int(b)]
            s = (s << 1 | int(b)) & self.states - 1
        return out.ravel()

    def decode(self, soft, tail_biting: bool = False) -> np.ndarray:
        """Most likely bits for ``soft`` (> 0: more likely a 0).  It ends in state 0, or where it began if ``tail_biting``."""
        soft = np.ascontiguousarray(soft, np.float32)
        nb = len(soft) // self.n
        lib = native.get("lrfhss")
        if lib:
            out = np.zeros(nb, np.uint8)
            table = np.ascontiguousarray(self.out_bits)
            if lib.lrfhss_viterbi(soft.ctypes.data, nb, self.n, self.k, table.ctypes.data, int(tail_biting), out.ctypes.data) == 0:
                return out
        return self._decode_py(soft.reshape(nb, self.n), tail_biting)

    def _decode_py(self, soft: np.ndarray, tail_biting: bool) -> np.ndarray:
        S, half = self.states, self.states // 2
        starts = np.arange(S) if tail_biting else np.zeros(1, int)
        m = np.full((len(starts), S), -1e30, np.float32)
        m[np.arange(len(starts)), starts] = 0
        # state s comes from s >> 1 or (s >> 1) + S / 2, with the bit s & 1
        s = np.arange(S)
        p0, p1, bit = s >> 1, (s >> 1) + half, s & 1
        back = np.empty((len(soft), len(starts), S), bool)
        for i, x in enumerate(soft):
            g = self._sign @ x
            a, b = m[:, p0] + g[p0, bit], m[:, p1] + g[p1, bit]
            back[i] = b > a
            m = np.maximum(a, b)
        end = starts if tail_biting else np.zeros(1, int)
        q = int(np.argmax(m[np.arange(len(starts)), end]))
        st, out = int(end[q]), np.empty(len(soft), np.uint8)
        for i in range(len(soft) - 1, -1, -1):
            out[i] = st & 1
            st = (st >> 1) + (half if back[i, q, st] else 0)
        return out


HEADER_CODE = Code(5, (0b11101, 0b10011))
DATA_CODE = Code(7, (0b1101101, 0b1001111, 0b1010111))


# ================================================================================================ header
# order in which the 80 coded bits are sent
_HEADER_ORDER = np.array([i for q in range(4) for first in range(q, 18, 4) for i in range(first, 80, 18)])


def header_bits(p: Params, length: int, index: int, sync_word: int = SYNC_WORD) -> np.ndarray:
    """The 114 bits of a header; ``index`` counts down, 0 is the last header before the data."""
    raw = bytes([length, p.cr << 3 | p.grid << 2 | (2 if p.hopping else 0) | p.bw >> 3, (p.bw & 7) << 5 | p.hop_id >> 4, (p.hop_id & 15) << 4 | index << 2])
    coded = HEADER_CODE.encode(to_bits(raw + bytes([crc8(raw)])), tail_biting=True)[_HEADER_ORDER]
    return np.concatenate((np.zeros(2, np.uint8), coded[:40], to_bits(sync_word.to_bytes(4, "big")), coded[40:]))


def decode_header(soft) -> dict | None:
    """``soft``: 114 values, > 0 for a likely 0.  None unless the CRC and every field are valid."""
    soft = np.asarray(soft, np.float32)
    coded = np.empty(80, np.float32)
    coded[_HEADER_ORDER] = np.concatenate((soft[2:42], soft[74:114]))
    raw = to_bytes(HEADER_CODE.decode(coded, tail_biting=True))
    if crc8(raw[:4]) != raw[4] or raw[1] >> 5 or raw[3] & 3:
        return None
    p = Params(cr=raw[1] >> 3 & 3, grid=raw[1] >> 2 & 1, hopping=bool(raw[1] & 2), bw=(raw[1] & 1) << 3 | raw[2] >> 5,
               hop_id=(raw[2] & 31) << 4 | raw[3] >> 4, headers=(raw[3] >> 2 & 3) + 1)
    try:
        p.check()
    except ValueError:
        return None
    return {"params": p, "length": raw[0], "index": raw[3] >> 2 & 3, "raw_hex": raw.hex()}


# ================================================================================================ data
@lru_cache(maxsize=64)
def interleaver(n: int) -> np.ndarray:
    """Position in the coded bits of each bit sent."""
    root = 0
    while root * root < n:
        root += 1
    step, down = 2 * root, root >> 1
    out = np.empty(n, np.int64)
    pos = st = first = 0
    for i in range(n):
        out[i] = pos
        pos += step
        if pos >= n:
            st += down
            if st >= step:
                first += 1
                st = first
            pos = st
    return out


@lru_cache(maxsize=64)
def _kept(n_info: int, cr: int) -> np.ndarray:
    mask = np.resize(np.array(_PUNCTURE[cr], bool), 3 * n_info)
    return np.flatnonzero(mask)


def coded_bits(length: int, cr: int) -> int:
    return len(_kept((length + 2) * 8 + 6, cr))


def fragments(length: int, cr: int) -> list[int]:
    """Coded bits in each data fragment."""
    n = coded_bits(length, cr)
    return [FRAGMENT_BITS] * (n // FRAGMENT_BITS) + ([n % FRAGMENT_BITS] if n % FRAGMENT_BITS else [])


def encode_data(payload: bytes, cr: int) -> np.ndarray:
    """The coded bits in the order they are sent, without the guard bits."""
    w = whiten(payload)
    bits = np.concatenate((to_bits(w + crc16(w).to_bytes(2, "big")), np.zeros(6, np.uint8)))
    coded = DATA_CODE.encode(bits)[_kept(len(bits), cr)]
    return coded[interleaver(len(coded))]


def decode_data(soft, length: int, cr: int) -> dict:
    """``soft``: the coded bits as received, > 0 for a likely 0, 0 where nothing was received."""
    n_info, n = (length + 2) * 8 + 6, coded_bits(length, cr)
    soft = np.asarray(soft, np.float32)
    x, full = np.zeros(n, np.float32), np.zeros(3 * n_info, np.float32)
    x[interleaver(n)] = soft[:n]
    full[_kept(n_info, cr)] = x
    raw = to_bytes(DATA_CODE.decode(full)[:-6])
    calc, got = crc16(raw[:-2]), int.from_bytes(raw[-2:], "big")
    return {"payload": dewhiten(raw[:-2]), "crc_ok": calc == got, "crc_rx": got, "crc_calc": calc}


def encode(payload: bytes, p: Params, sync_word: int = SYNC_WORD) -> list[np.ndarray]:
    """The bits of every hop."""
    p.check()
    if not 0 < len(payload) <= 255:
        raise ValueError("the payload must be 1..255 bytes")
    out = [header_bits(p, len(payload), i, sync_word) for i in range(p.headers - 1, -1, -1)]
    data, at = encode_data(payload, p.cr), 0
    for n in fragments(len(payload), p.cr):
        out.append(np.concatenate((np.zeros(GUARD_BITS, np.uint8), data[at:at + n])))
        at += n
    return out


def airtime_ms(length: int, cr: int, headers: int) -> float:
    return (headers * HEADER_BITS + sum(n + GUARD_BITS for n in fragments(length, cr))) / BIT_RATE * 1000


# ================================================================================================ hops
def hop_offsets(p: Params, n: int) -> np.ndarray:
    """Hz from the centre of the channel (device offset 0) of the 4 possible headers and of ``n`` fragments after them.

    A frame with fewer headers begins later in the same sequence, so the last header is always number 3 and the data begin at 4.
    """
    N = p.n_grid
    if not p.hopping:
        table = np.full(4 + n, p.hop_id % N)
    else:
        if N in (10, 22, 28, 30, 35, 47, 60, 62):
            state, poly, seed = 56 if N in (60, 62) else 6, (33, 45, 48, 51, 54, 57)[p.hop_id >> 6], p.hop_id & 63
        elif N in (86, 99):
            state, poly, seed = 6, (65, 68, 71, 72)[p.hop_id >> 7], p.hop_id & 127
        elif N in (185, 198):
            state, poly, seed = 6, (142, 149)[p.hop_id >> 8], p.hop_id & 255
        else:
            state, poly, seed = 6, 264, p.hop_id
        table = np.empty(4 + n, np.int64)
        for i in range(4 + n):
            while True:
                state = state >> 1 ^ (poly if state & 1 else 0)
                hop = seed if seed == state else seed ^ state
                if hop <= N:
                    break
            table[i] = hop - 1
    table = np.where(table < N >> 1, table, table - N)
    hz = -table * GRID_HZ[p.grid] - (1 + N % 2) * (4 if p.grid else 26) * BIT_RATE
    if p.hopping:
        hz[[0, 2]] += BIT_RATE / 2                           # headers with an even number of headers left, themselves included
    return hz
