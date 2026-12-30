"""The C compiler of the computer, for the optional native code and the DMR voice."""
from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
import threading

ZIG_SPEC = "ziglang>=0.13,<0.18"      # a C compiler that pip can install, about 100 MB
_compiler_lock = threading.Lock()


def find_compiler() -> list[str] | None:
    env = os.environ.get("CC")
    for cand in ([env] if env else []) + ["cc", "gcc", "clang"]:
        exe = shutil.which(cand.split()[0])
        if exe:
            return [exe] + cand.split()[1:]
    zig = shutil.which("zig")
    if zig:
        return [zig, "cc"]
    return [sys.executable, "-m", "ziglang", "cc"] if importlib.util.find_spec("ziglang") else None


def offline() -> bool:
    return bool(os.environ.get("WEBSDR_OFFLINE"))


def ensure_compiler(log=print) -> list[str]:
    """The C compiler of the computer; without one, install zig in this Python environment. Blocking, raises RuntimeError."""
    with _compiler_lock:
        if cc := find_compiler():
            return cc
        why = "automatic downloads are disabled (WEBSDR_OFFLINE)"
        if not offline():
            log("No C compiler here: installing one with pip (about 100 MB, only once) ...")
            cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--only-binary", ":all:", ZIG_SPEC]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
                why = "pip: " + " ".join((p.stderr or p.stdout).strip().splitlines()[-2:])[:300]
            except (OSError, subprocess.SubprocessError) as e:
                why = str(e)
            importlib.invalidate_caches()
            if cc := find_compiler():
                return cc
        raise RuntimeError(f"no C compiler found (gcc, clang or zig) and it could not be installed: {why}")
