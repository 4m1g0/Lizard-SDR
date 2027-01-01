"""Flights of the sondes kept on disk (SQLite), so that they can be opened and exported after the sonde is gone and after a restart.

As ``SondeLog`` of Lizard SDR for Android: one transaction for what arrives in a few seconds, the oldest flights go first beyond the limits.
``add`` is for the capture thread and never touches the disk; a thread of its own writes.  Everything else reads the disk.
"""
from __future__ import annotations

import bisect
import collections
import logging
import sqlite3
import threading
import time
from pathlib import Path

from .tracker import FIELDS, NEW_FLIGHT

log = logging.getLogger("websdr.sonde.history")

MAX_FLIGHTS = 200
MAX_BYTES = 100_000_000
WAIT = 3.0                       # s between writes: what a crash can lose
MAX_PENDING = 20_000             # readings waiting for a disk that does not take them
_COLS = FIELDS[1:]               # lat ... pressure
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS flight (id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT, type TEXT, subtype TEXT, freq REAL, heard REAL, wall REAL,
    changed REAL, first REAL, last REAL, max_alt REAL, lat REAL, lon REAL, alt REAL, samples INTEGER, mine INTEGER);
CREATE INDEX IF NOT EXISTS flight_serial ON flight (serial);
CREATE TABLE IF NOT EXISTS sample (flight INTEGER, t INTEGER, mine INTEGER, {", ".join(c + " REAL" for c in _COLS)}, frame INTEGER,
    PRIMARY KEY (flight, t)) WITHOUT ROWID;
"""


class History:
    def __init__(self, folder, max_flights: int = MAX_FLIGHTS, max_bytes: int = MAX_BYTES, wait: float = WAIT) -> None:
        """``folder``: a path, or a function that gives it the first time it is needed."""
        self._folder, self.max_flights, self.max_bytes, self.wait = folder, max_flights, max_bytes, wait
        self.error: str | None = None
        self._queue: collections.deque = collections.deque(maxlen=MAX_PENDING)
        self._queue_lock = threading.Lock()                # of the queue and the start of the writer: never held over the disk
        self._lock = threading.RLock()                     # of the database
        self._db: sqlite3.Connection | None = None
        self._writer: threading.Thread | None = None

    # ------------------------------------------------------------ capture thread
    def add(self, serial: str, type_: str, subtype: str | None, freq: float | None, point: list, frame: int | None, wall: float) -> None:
        """One accepted track point (``tracker.FIELDS``) received by this radio."""
        with self._queue_lock:
            self._queue.append((serial, type_, subtype, freq, point, frame, wall))
            if self._writer is None:
                self._writer = threading.Thread(target=self._write_loop, name="sonde-history", daemon=True)
                self._writer.start()

    def _write_loop(self) -> None:
        while True:
            time.sleep(self.wait)
            self.flush()

    # ------------------------------------------------------------ writing
    def _open(self) -> sqlite3.Connection:
        if self._db is None:
            if callable(self._folder):
                self._folder = self._folder()
            folder = Path(self._folder)
            folder.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(folder / "flights.db", check_same_thread=False, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript(_SCHEMA)
            self._db = db
        return self._db

    def flush(self) -> None:
        with self._lock:
            with self._queue_lock:
                batch = list(self._queue)
                self._queue.clear()
            if not batch:
                return
            try:
                db = self._open()
                with db:
                    touched = {}
                    for serial, type_, subtype, freq, p, frame, wall in batch:
                        fid = self._flight_for(db, serial, p[0], wall)
                        db.execute("UPDATE flight SET type = ?, subtype = COALESCE(?, subtype), freq = COALESCE(?, freq), wall = ?, mine = 1 WHERE id = ?",
                                   (type_, subtype, freq, wall, fid))
                        db.execute("DELETE FROM sample WHERE flight = ? AND mine = 0 AND t > ? AND t < ?", (fid, _ms(p[0]) - 500, _ms(p[0]) + 500))
                        self._insert(db, fid, p, frame, True)
                        db.execute("UPDATE flight SET last = ? WHERE id = ?", (p[0], fid))       # the next one of the batch is compared with it
                        touched[fid] = True
                    for fid in touched:
                        self._summary(db, fid)
                    self._prune(db)
                self.error = None
            except (OSError, sqlite3.Error) as e:
                self._fail("cannot write", e)
                with self._queue_lock:                     # tried again at the next turn; the oldest give way
                    self._queue = collections.deque(batch + list(self._queue), maxlen=MAX_PENDING)

    def _fail(self, what: str, e: Exception) -> None:
        if self.error is None:
            log.warning("flight history: %s: %s", what, e)
        self.error = f"Flight history: {what} ({e})"

    @staticmethod
    def _flight_for(db, serial: str, t: float, wall: float) -> int:
        """The latest flight of this sonde, or a new one after the gap that means another flight (by its clock or by ours)."""
        r = db.execute("SELECT id, last, wall FROM flight WHERE serial = ? ORDER BY id DESC LIMIT 1", (serial,)).fetchone()
        if r and abs(t - r["last"]) <= NEW_FLIGHT and (r["wall"] is None or wall - r["wall"] <= NEW_FLIGHT):
            return r["id"]
        return db.execute("INSERT INTO flight (serial, heard, first, last, mine) VALUES (?, ?, ?, ?, 0)", (serial, wall, t, t)).lastrowid

    @staticmethod
    def _insert(db, fid: int, p: list, frame, mine: bool) -> None:
        db.execute(f"INSERT OR {'REPLACE' if mine else 'IGNORE'} INTO sample VALUES ({', '.join('?' * (len(_COLS) + 4))})",
                   (fid, _ms(p[0]), int(mine), *p[1:], frame))

    @staticmethod
    def _summary(db, fid: int) -> None:
        end = db.execute("SELECT lat, lon, alt FROM sample WHERE flight = ? ORDER BY t DESC LIMIT 1", (fid,)).fetchone()
        db.execute("UPDATE flight SET (first, last, max_alt, samples, mine) = (SELECT MIN(t) / 1000.0, MAX(t) / 1000.0, MAX(alt), COUNT(*), MAX(mine) "
                   "FROM sample WHERE flight = ?), lat = ?, lon = ?, alt = ?, changed = ? WHERE id = ?", (fid, *end, time.time(), fid))

    def _prune(self, db) -> None:
        """The flights that changed longest ago go first.  Freed pages are used again, so the file stops growing without a VACUUM."""
        def pragma(name):
            return db.execute(f"PRAGMA {name}").fetchone()[0]
        while True:
            count = db.execute("SELECT COUNT(*) FROM flight").fetchone()[0]
            if count <= 1 or count <= self.max_flights and (pragma("page_count") - pragma("freelist_count")) * pragma("page_size") <= self.max_bytes:
                return
            self._remove(db, db.execute("SELECT id FROM flight ORDER BY changed, last LIMIT 1").fetchone()[0])

    @staticmethod
    def _remove(db, fid: int) -> None:
        db.execute("DELETE FROM sample WHERE flight = ?", (fid,))
        db.execute("DELETE FROM flight WHERE id = ?", (fid,))

    def downloaded(self, serial: str, type_: str, freq: float | None, samples: list) -> int | None:
        """A flight from SondeHub, ``[(point, frame)]``; it never replaces what was received here.  Returns the flight."""
        with self._lock:
            self.flush()
            try:
                db = self._open()
                with db:
                    first, last = min(p[0] for p, _ in samples), max(p[0] for p, _ in samples)
                    r = db.execute("SELECT id FROM flight WHERE serial = ? AND first <= ? AND last >= ? ORDER BY id DESC LIMIT 1",
                                   (serial, last + NEW_FLIGHT, first - NEW_FLIGHT)).fetchone()
                    fid = r["id"] if r else db.execute("INSERT INTO flight (serial, type, heard, mine) VALUES (?, ?, ?, 0)", (serial, type_, first)).lastrowid
                    mine = db.execute("SELECT t, frame FROM sample WHERE flight = ? AND mine = 1", (fid,)).fetchall()
                    times = sorted(r["t"] for r in mine)
                    frames = {r["frame"]: r["t"] for r in mine if r["frame"] is not None}
                    for p, frame in samples:
                        t = _ms(p[0])
                        i = bisect.bisect_left(times, t)
                        near = any(abs(k - t) < 500 for k in times[max(0, i - 1):i + 1])
                        if not near and not (frame in frames and abs(frames[frame] - t) < 120_000):
                            self._insert(db, fid, p, frame, False)
                    db.execute("UPDATE flight SET type = COALESCE(type, ?), freq = COALESCE(freq, ?) WHERE id = ?", (type_, freq, fid))
                    self._summary(db, fid)
                    self._prune(db)
                return fid
            except (OSError, sqlite3.Error) as e:
                self._fail("cannot write", e)
                return None

    # ------------------------------------------------------------ reading
    def flights(self) -> list[dict]:
        """Newest first."""
        with self._lock:
            self.flush()
            try:
                return [dict(r) for r in self._open().execute("SELECT * FROM flight ORDER BY last DESC")]
            except (OSError, sqlite3.Error) as e:
                self._fail("cannot read", e)
                return []

    def flight(self, fid: int) -> tuple[dict, list] | None:
        """The summary and the points (``tracker.FIELDS``) in order of time."""
        with self._lock:
            self.flush()
            try:
                db = self._open()
                r = db.execute("SELECT * FROM flight WHERE id = ?", (fid,)).fetchone()
                if r is None:
                    return None
                rows = db.execute(f"SELECT t / 1000.0, {', '.join(_COLS)} FROM sample WHERE flight = ? ORDER BY t", (fid,))
                return dict(r), [list(p) for p in rows]
            except (OSError, sqlite3.Error) as e:
                self._fail("cannot read", e)
                return None

    def delete(self, fid: int) -> bool:
        with self._lock:
            self.flush()
            try:
                db = self._open()
                with db:
                    found = db.execute("SELECT 1 FROM flight WHERE id = ?", (fid,)).fetchone() is not None
                    self._remove(db, fid)
                return found
            except (OSError, sqlite3.Error) as e:
                self._fail("cannot delete", e)
                return False


def _ms(t: float) -> int:
    return round(t * 1000)
