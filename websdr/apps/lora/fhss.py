"""LR-FHSS part of the LoRa app: runs ``lrfhss_rx.Receiver`` on the same capture, in a thread of its own, and keeps what it receives.

It is always listening, to the whole capture, unless it is switched off: nothing has to be tuned for it.

Protocol on the websocket of the app (docs/lr-fhss.md).  Client -> server: ``fhss`` {enabled?, freq_hz? with bw?: code} (the second tunes the receiver
so that a channel fits whole), ``fhss_list``, ``fhss_get`` {id}, ``fhss_clear``, ``fhss_live`` {on} (the lines below).  Server -> client: ``state.fhss``,
``fhss_packet``, ``fhss_list``, ``fhss_detail`` (with the picture of the frame and its hops bit by bit), ``fhss_cleared``, and binary ``'H'``
``[u8][f64 lowest Hz][f64 highest Hz][u16 n][n x u8]``: a line of power around the LoRa channel, 41 per second, dB = -130 + v / 2.
"""
from __future__ import annotations

import base64
import collections
import csv
import io
import logging
import queue
import struct
import threading

import numpy as np

from . import debug as dbg
from . import lorawan, lrfhss
from .lrfhss_rx import MARGIN_HZ, Receiver

log = logging.getLogger("websdr.lora.fhss")

MAX_PACKETS, MAPS_KEPT, WAVES_KEPT = 300, 60, 20
QUEUE = 10                                                 # blocks of 50 ms that may wait
LIVE_HZ = lrfhss.BW_HZ[4] / 2 + MARGIN_HZ                   # shown on each side of the channel
_HDR = struct.Struct("<BddH")


def half_width(bw: int) -> float:
    """Hz to each side of the centre that must be captured."""
    return lrfhss.BW_HZ[bw] / 2 + MARGIN_HZ


def tuning(freq: float, bw: int, center: float, rate: int, rates, dc_offset: bool = True) -> dict:
    """Changes needed in the receiver to have the channel inside: {} if none.  ValueError if no rate is enough."""
    need = half_width(bw)
    fits = [r for r in sorted(rates) if 0.47 * r >= need]
    if not fits:
        raise ValueError(f"{lrfhss.BW_HZ[bw] / 1000:.0f} kHz of LR-FHSS do not fit in the sample rates allowed")
    out = {}
    if rate not in fits:
        rate = out["sample_rate"] = fits[0]
    if out or abs(freq - center) + need > 0.47 * rate:
        out["center_hz"] = freq + min(0.25 * rate, 0.47 * rate - need) * (1 if dc_offset else 0)     # the centre of the capture has a spike
    return out


class Fhss:
    def __init__(self, app) -> None:
        self.app = app
        self.packets: collections.deque = collections.deque(maxlen=MAX_PACKETS)
        self.maps: collections.OrderedDict = collections.OrderedDict()
        self.waves: collections.OrderedDict = collections.OrderedDict()
        self.tracker = lorawan.FCntTracker()
        self.next_id = 1
        self.stats: dict = {}
        self.overruns = 0
        self._q: queue.Queue = queue.Queue(QUEUE)
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ thread
    def feed(self, iq: np.ndarray, fs: int, center: float) -> None:
        """From the reader of the app; it never waits."""
        if not self.app.fh["enabled"]:
            if self._thread is not None:
                self.stop()
            return
        if self._thread is None or not self._thread.is_alive():
            self._q = queue.Queue(QUEUE)
            self._thread = threading.Thread(target=self._run, args=(self._q,), name="lora-fhss", daemon=True)
            self._thread.start()
        try:
            self._q.put_nowait((iq, (fs, center)))
        except queue.Full:
            self.overruns += 1

    def stop(self) -> None:
        t, self._thread = self._thread, None
        self.stats = {}
        if t is not None:
            try:
                self._q.put_nowait(None)
            except queue.Full:
                self._q.get_nowait()                       # full: its thread is behind; make room for the end mark
                self._q.put_nowait(None)

    def _run(self, q: queue.Queue) -> None:
        rx, key, lost = None, None, self.overruns
        while (item := q.get()) is not None:
            iq, new = item
            try:
                if rx is None or new != key or lost != self.overruns:                # retuned, or some samples are missing: begin again
                    key, lost = new, self.overruns
                    rx = Receiver(new[0], new[1])
                f, multi = self.app.ch["freq_hz"], self.app.multi
                rx.channels = tuple(multi["channels"]) if multi else (f,)
                events = rx.process(iq)
                half = LIVE_HZ if self.app.ch["bw"] < 500000 else lrfhss.BW_HZ[8] / 2 + MARGIN_HZ             # with 500 kHz, the wide ones of US915
                lines, lo, hi = rx.pop_lines(f - half, f + half)
                head = _HDR.pack(ord("H"), lo, hi, len(lines[0])) if lines else b""
                msg = events, [head + ln.tobytes() for ln in lines], {**rx.stats(), "overruns": self.overruns}
                self.app._loop.call_soon_threadsafe(self._deliver, q, *msg)
            except RuntimeError:                                                     # the event loop was closed
                return
            except Exception:
                log.exception("LR-FHSS receiver")
                rx = None

    # ------------------------------------------------------------ event loop
    def _deliver(self, q, events, lines, stats) -> None:
        if q is not self._q or self._thread is None:
            return
        self.stats = stats
        new = [self.store(e) for e in events]
        for c in list(self.app.clients):
            c.ctl.extend(self.app._dumps({"type": "fhss_packet", **p}) for p in new)
            if c.hops_live:
                c.hop.extend(lines)
            c.wake.set()

    def store(self, ev: dict) -> dict:
        ev = dict(ev)
        pic, waves = ev.pop("_map", None), ev.pop("_waves", None)
        ev["id"] = self.next_id
        self.next_id += 1
        ev["debug"] = self.analyse(ev, update=True)
        if pic:
            self.maps[ev["id"]] = pic
            while len(self.maps) > MAPS_KEPT:
                self.maps.popitem(last=False)
        self.waves[ev["id"]] = waves
        while len(self.waves) > WAVES_KEPT:
            self.waves.popitem(last=False)
        self.packets.append(ev)
        return ev

    def analyse(self, p: dict, *, update: bool = False, ignore_crc: bool = False) -> dict:
        """What the payload says.  LR-FHSS is used by LoRaWAN; anything else is shown as bytes."""
        d = p["decoded"]
        raw = bytes.fromhex(d["payload_hex"])
        out = {"network": "unknown", "payload_hex": raw.hex()}
        if not d["crc_ok"] and not ignore_crc:
            out["note"] = "the CRC failed: the payload is wrong"
            return out
        with self.app._dbg_lock:
            f = lorawan.parse(raw, keys=self.app.keys, tracker=self.tracker, freq_hz=p["freq_hz"], update_tracker=update)
        if f is not None and f["mtype_id"] in (0, 2, 4):                             # only uplinks are sent this way
            out.update(network="lorawan", lorawan=dbg._jsonable(f), fields=dbg.lorawan_fields(f),
                       summary="LoRaWAN %s %s FCnt %s" % (f["mtype"], f.get("devaddr", ""), f.get("fcnt32", "")))
        return out

    def reanalyse(self) -> None:
        self.tracker = lorawan.FCntTracker()
        for p in self.packets:
            p["debug"] = self.analyse(p, update=True)

    def clear(self) -> None:
        self.packets.clear()
        self.maps.clear()
        self.waves.clear()
        self.tracker = lorawan.FCntTracker()

    def get(self, pid: int) -> dict:
        p = next((p for p in self.packets if p["id"] == pid), None)
        if p is None:
            raise ValueError("unknown LR-FHSS packet id")
        return p

    def detail(self, pid: int, ignore_crc: bool = False) -> dict:
        p, m = self.get(pid), self.maps.get(pid)
        pic = None if m is None else {**{k: v for k, v in m.items() if k != "u8"}, "rows": m["u8"].shape[0], "cols": m["u8"].shape[1],
                                      "u8_b64": base64.b64encode(m["u8"].tobytes()).decode()}
        return {"type": "fhss_detail", "id": pid, "packet": {**p, "debug": self.analyse(p, ignore_crc=ignore_crc)}, "map": pic, "waves": self.waves.get(pid)}

    def state(self) -> dict:
        return {**self.app.fh, "stats": self.stats, "packets": len(self.packets)}

    def csv(self) -> str:
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["id", "time", "freq_hz", "bw_hz", "grid_hz", "cr", "hop_id", "headers_ok", "headers", "snr_db", "rssi_dbfs", "offset_hz", "airtime_ms", "length",
                    "crc_ok", "payload_hex"])
        for p in self.packets:
            d = p["decoded"]
            w.writerow([p[k] for k in ("id", "t", "freq_hz", "bw_hz", "grid_hz", "cr", "hop_id", "headers_ok", "headers", "snr_db", "rssi_dbfs", "offset_hz", "airtime_ms")]
                       + [d["length"], d["crc_ok"], d["payload_hex"]])
        return out.getvalue()
