"""The recordings of the DMR calls, as in the Android app: one 8 kHz mono WAV and its data for each clear voice call.

One ``CallStore`` is shared by ``dmr`` and its clones.  The capture thread only puts a finished call in a queue; a thread of the store
writes ``<id>.wav`` and ``<id>.json`` (both as ``.part`` first) and erases what is too old.  Demo: a temporary folder, settings in memory.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
from pathlib import Path

import numpy as np

from ...keep import Keep, config_file, data_dir
from ..scanner.store import WavWriter

log = logging.getLogger("websdr.dmr")

RATE = 8000
LENGTHS = (10, 30, 60, 120)                   # minutes a call is kept unless it has a ★
MAX_BYTES = 300_000_000                       # of those that are not kept: more than five hours
MAX_CALLS = 3000
MAX_SECONDS = 1800                            # of one call: a transmitter that never stops must not fill the disk
PRUNE_SECONDS = 15.0
MAX_NAME = 40
MAX_NAMES, MAX_ALIASES = 1000, 2000
_ID = re.compile(r"[0-9]{1,16}_[12](_[0-9]{1,4})?")
_KEY = re.compile(r"[gr] [0-9]{1,8}")         # "g <talkgroup>" or "r <radio>"; "a <radio>" (the alias it sent) is only learnt
_OURS = re.compile(_ID.pattern + r"\.(wav|json)")
_FIELDS = ("slot", "cc", "mode", "freq_hz", "t_start", "duration", "group", "dst", "src", "alias", "emergency", "broadcast", "late_entry",
           "gps", "ber", "level_db", "offset_hz")


def _size(rec: dict) -> int:
    return 44 + int(rec["audio_s"] * RATE * 2)


class CallStore:
    def __init__(self, demo: bool = True, folder: Path | None = None, clock=time.time) -> None:
        self.demo, self.clock, self.error = demo, clock, None
        self.listeners: list = []             # called with the messages for the pages; must not block
        self._folder, self._keep = folder, None
        self._recs: dict[str, dict] = {}
        self._played: dict[str, float] = {}   # until when somebody may still be hearing it
        self._lock = threading.RLock()
        self._jobs: queue.Queue = queue.Queue(maxsize=64)
        self._thread: threading.Thread | None = None
        if not demo:
            self.open()                       # at once: leftovers of a crash go and the recordings are there

    # ------------------------------------------------------------ files
    def open(self) -> None:
        if self._keep is not None:            # without the lock: the capture thread must not wait for the writer
            return
        with self._lock:
            if self._keep is not None:
                return
            self._folder = Path(self._folder) if self._folder else data_dir("dmr", self.demo)
            keep = Keep(config_file("dmr", self.demo), {"record": True, "minutes": 30, "names": {}})
            v = keep.get()
            names = v["names"] if isinstance(v["names"], dict) else {}
            keep.update(record=v["record"] is not False, minutes=v["minutes"] if v["minutes"] in LENGTHS else 30,
                        names={k: str(n)[:MAX_NAME] for k, n in names.items() if re.fullmatch(r"[gra] [0-9]{1,8}", k)})
            self._load()
            self._keep = keep
            self._thread = threading.Thread(target=self._work, name="dmr-recordings", daemon=True)
            self._thread.start()

    def _load(self) -> None:
        if not self._folder.is_dir():
            return
        try:
            files = list(self._folder.iterdir())
            for p in files:
                if p.name.endswith(".part") and _OURS.fullmatch(p.name[:-5]):
                    p.unlink()
            for p in files:
                if p.suffix != ".json" or not _OURS.fullmatch(p.name):
                    continue
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    rec = {**{k: d.get(k) for k in _FIELDS}, "id": p.stem, "kept": d.get("kept") is True, "heard": d.get("heard") is True,
                           "audio_s": round((p.with_suffix(".wav").stat().st_size - 44) / (RATE * 2), 2)}
                    rec["t_start"], rec["duration"] = float(rec["t_start"]), float(rec["duration"] or 0)
                    self._recs[p.stem] = rec
                except (OSError, ValueError, TypeError, AttributeError):
                    p.unlink(missing_ok=True)
            for p in files:                   # a crash between the two renames leaves a recording without data
                if p.suffix == ".wav" and _OURS.fullmatch(p.name) and p.stem not in self._recs:
                    p.unlink(missing_ok=True)
        except OSError as e:
            self._failed(e)

    def path(self, rid: str) -> Path | None:
        """The WAV of a stored recording; None for anything else (ids from HTTP are never used as paths)."""
        self.open()
        with self._lock:
            if rid not in self._recs:
                return None
        p = self._folder / f"{rid}.wav"
        return p if p.is_file() else None

    def _save(self, rec: dict) -> None:
        p = self._folder / f"{rec['id']}.json"
        tmp = p.with_name(p.name + ".part")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, p)

    def _failed(self, e: Exception) -> None:
        log.warning("recordings: %s", e)
        self.error = f"The recordings cannot be written: {getattr(e, 'strerror', None) or e}"
        self._emit(self._book_msg())

    # ------------------------------------------------------------ the writer thread
    def add(self, call: dict, pcm: np.ndarray, heard: bool = False) -> None:
        """A finished call with its clear voice.  Capture thread: only hands it over."""
        self.open()
        if call.get("encrypted") or not len(pcm) or not self._keep.get()["record"]:
            return
        self._put(("call", dict(call), pcm[:MAX_SECONDS * RATE], heard))

    def learn(self, src, alias) -> None:
        """The alias a radio sent: its name until the user gives another."""
        self.open()
        self._put(("alias", src, str(alias)[:MAX_NAME]))

    def _put(self, job) -> None:
        try:
            self._jobs.put_nowait(job)
        except queue.Full:
            log.warning("recordings: the disk cannot keep up, one is lost")

    def flush(self) -> None:
        if self._thread is not None:
            self._jobs.join()

    def _work(self) -> None:
        due = 0.0
        while True:
            try:
                job = self._jobs.get(timeout=max(0.0, due - time.monotonic()))
            except queue.Empty:
                job = None
            try:
                if job is None:
                    due = time.monotonic() + PRUNE_SECONDS
                    self.prune()
                elif job[0] == "call":
                    self._write(*job[1:])
                    self.prune()
                else:
                    self._alias(*job[1:])
            except Exception as e:
                self._failed(e)
            finally:
                if job is not None:
                    self._jobs.task_done()

    def _write(self, call: dict, pcm: np.ndarray, heard: bool) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        rid = stem = f"{max(0, int(call['t_start'] * 1000))}_{int(call['slot'])}"
        n = 1
        while (self._folder / f"{rid}.wav").exists():
            n += 1
            rid = f"{stem}_{n}"
        part = self._folder / f"{rid}.wav.part"
        w = WavWriter(part, RATE)
        try:
            w.write(np.asarray(pcm, dtype="<i2"))
            w.close()
            os.replace(part, self._folder / f"{rid}.wav")
        except OSError:
            w.abort()
            raise
        rec = {**{k: call.get(k) for k in _FIELDS}, "id": rid, "kept": False, "heard": heard, "audio_s": round(w.seconds, 2)}
        with self._lock:
            self._save(rec)
            self._recs[rid] = rec
            self.error = None
            self._emit({"type": "recording", "recording": dict(rec)}, self._book_msg())

    # ------------------------------------------------------------ what is kept
    def prune(self) -> int:
        """Erase what is not a favourite and is too old, too many or, oldest first, too big."""
        with self._lock:
            now = self.clock()
            old = now - self._keep.get()["minutes"] * 60
            self._played = {k: t for k, t in self._played.items() if t > now}
            total, gone = 0, []
            plain = sorted((r for r in self._recs.values() if not r["kept"]), key=lambda r: r["t_start"], reverse=True)
            for i, r in enumerate(plain):
                total += _size(r)
                if r["id"] in self._played:
                    continue
                if r["t_start"] + max(r["duration"], r["audio_s"]) < old or i >= MAX_CALLS or total > MAX_BYTES:
                    gone.append(r["id"])
            self._erase(gone)
        return len(gone)

    def _erase(self, ids: list[str]) -> None:
        if not ids:
            return
        for rid in ids:
            del self._recs[rid]
            for ext in (".json", ".wav"):         # the data first: half erased is cleaned at the next start
                try:
                    (self._folder / (rid + ext)).unlink(missing_ok=True)
                except OSError as e:
                    log.warning("recordings: %s", e)
        self._emit({"type": "recordings_gone", "ids": ids}, self._book_msg())

    def delete(self, rid: str) -> bool:
        self.open()
        with self._lock:
            found = rid in self._recs
            self._erase([rid] if found else [])
        return found

    def delete_all(self, kept_too: bool = False) -> int:
        self.open()
        with self._lock:
            ids = [r["id"] for r in self._recs.values() if kept_too or not r["kept"]]
            self._erase(ids)
        return len(ids)

    def mark(self, rid: str, **flags) -> dict | None:
        """``kept`` (★) and ``heard``."""
        self.open()
        with self._lock:
            rec = self._recs.get(rid)
            if rec is None:
                return None
            rec.update({k: bool(v) for k, v in flags.items() if k in ("kept", "heard")})
            if flags.get("heard"):                # the page says it when it starts to play: it must not expire meanwhile
                self._played[rid] = self.clock() + rec["audio_s"] + 60
            try:
                self._save(rec)
            except OSError as e:
                self._failed(e)
            self._emit({"type": "recording", "recording": dict(rec)})
            return dict(rec)

    def list(self) -> list[dict]:
        """Newest first."""
        self.open()
        with self._lock:
            return [dict(r) for r in sorted(self._recs.values(), key=lambda r: r["t_start"], reverse=True)]

    # ------------------------------------------------------------ settings and names
    def set(self, record=None, minutes=None) -> None:
        self.open()
        if record is not None and not isinstance(record, bool):
            raise ValueError("record must be true or false")
        if minutes is not None and (isinstance(minutes, bool) or minutes not in LENGTHS):
            raise ValueError(f"minutes must be one of {', '.join(map(str, LENGTHS))}")
        with self._lock:
            self._keep.update(**{k: v for k, v in (("record", record), ("minutes", minutes)) if v is not None})
            self.prune()
            self._emit(self._book_msg())

    def name(self, key: str, name: str) -> None:
        """A name for a group or a radio; an empty one removes it."""
        self.open()
        if not isinstance(key, str) or not _KEY.fullmatch(key) or not isinstance(name, str):
            raise ValueError("key must be 'g <number>' or 'r <number>' and name a text")
        name = "".join(c for c in name if c.isprintable()).strip()[:MAX_NAME]
        with self._lock:
            names = dict(self._keep.get()["names"])
            names.pop(key, None)
            if name:
                if sum(k[0] != "a" for k in names) >= MAX_NAMES:
                    raise ValueError("too many names")
                names[key] = name
            self._keep.update(names=names)
            self._emit(self._book_msg())

    def _alias(self, src, alias: str) -> None:
        key = f"a {src}"
        with self._lock:
            names = dict(self._keep.get()["names"])
            if not re.fullmatch(r"a [0-9]{1,8}", key) or names.get(key) == alias:
                return
            names.pop(key, None)
            names[key] = alias
            learnt = [k for k in names if k[0] == "a"]
            for k in learnt[:max(0, len(learnt) - MAX_ALIASES)]:          # off the air: the oldest goes
                del names[k]
            self._keep.update(names=names)
            self._emit(self._book_msg())

    def book(self) -> dict:
        self.open()
        with self._lock:
            v = self._keep.get()
            folder = str(self._folder)
            home = str(Path.home())
            if folder.startswith(home + os.sep):
                folder = "~" + folder[len(home):]
            return {"record": v["record"], "minutes": v["minutes"], "lengths": list(LENGTHS), "names": dict(v["names"]),
                    "bytes": sum(_size(r) for r in self._recs.values()), "folder": folder, "temporary": self.demo, "error": self.error}

    def _book_msg(self) -> dict:
        return {"type": "book", **self.book()} if self._keep is not None else {"type": "error", "message": self.error}

    def _emit(self, *msgs: dict) -> None:
        for f in list(self.listeners):
            f(*msgs)
