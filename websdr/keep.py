"""Where the apps keep what must survive a restart: small private settings files and folders for what was received.

In demo mode (and in the tests) nothing of the user is read or written: ``data_dir(name, demo=True)`` is a temporary folder and
``Keep(None, ...)`` stays in memory.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("websdr.keep")


def config_file(name: str, demo: bool = False) -> Path | None:
    """``~/.config/websdr/<name>.json``; None (in memory) in demo mode."""
    return None if demo else Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "websdr" / f"{name}.json"


def data_dir(name: str, demo: bool = False) -> Path:
    """``~/.local/share/websdr/<name>``, not created yet; in demo mode a new folder in the temporary one of the system."""
    if demo:
        return Path(tempfile.mkdtemp(prefix=f"websdr-{name}-"))
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "websdr" / name


class Keep:
    """A dict with fixed keys, kept in a file that only the user can read (it may hold a passcode). Thread safe."""

    def __init__(self, path: Path | None, defaults: dict) -> None:
        self.path, self._lock = path, threading.Lock()
        self._values = dict(defaults)
        try:
            raw = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
            self._values.update({k: v for k, v in raw.items() if k in defaults} if isinstance(raw, dict) else {})
        except (OSError, ValueError) as e:
            log.warning("cannot read %s: %s (starting with defaults)", path, e)

    def get(self) -> dict:
        with self._lock:
            return dict(self._values)

    def update(self, **values) -> dict:
        """Changes and saves; the values must have been checked before. An unknown key is a mistake of the caller."""
        with self._lock:
            unknown = values.keys() - self._values.keys()
            if unknown:
                raise KeyError(", ".join(sorted(unknown)))
            self._values.update(values)
            if self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.stem}-")       # created with mode 0600
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(self._values, f, indent=1)
                    os.replace(tmp, self.path)
                except OSError as e:
                    log.warning("cannot save %s: %s", self.path, e)
            return dict(self._values)
