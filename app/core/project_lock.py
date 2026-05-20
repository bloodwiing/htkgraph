from __future__ import annotations

import ctypes
import json
import os
import socket
import time

from dataclasses import dataclass
from pathlib import Path

from ctypes import wintypes


LOCK_FILE_NAME = ".htkgraph_lock.json"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259

_kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None


@dataclass
class LockInfo:
    pid: int
    host: str
    started_at: float


@dataclass
class LockState:
    info: LockInfo | None
    is_active: bool
    is_stale: bool


def lock_path(project_root: Path) -> Path:
    return Path(project_root) / LOCK_FILE_NAME


def read_lock(project_root: Path) -> LockState:
    p = lock_path(project_root)

    if not p.is_file():
        return LockState(info=None, is_active=False, is_stale=False)

    try:
        data = json.loads(p.read_text(encoding="utf-8"))

    except (OSError, json.JSONDecodeError):
        return LockState(info=None, is_active=False, is_stale=True)

    info = LockInfo(
        pid=int(data.get("pid", 0) or 0),
        host=str(data.get("host") or ""),
        started_at=float(data.get("started_at", 0) or 0),
    )

    is_active = (
        info.host == socket.gethostname()
        and _pid_alive(info.pid)
    )

    return LockState(
        info=info,
        is_active=is_active,
        is_stale=not is_active,
    )


def acquire(project_root: Path) -> LockState:
    """
    write a lock file for the current process; returns the prior state
    so the caller can refuse (active) or warn (stale).
    """
    prior = read_lock(project_root)

    payload = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_at": time.time(),
    }

    lock_path(project_root).write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )

    return prior


def release(project_root: Path) -> None:
    try:
        lock_path(project_root).unlink(missing_ok=True)

    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False

    if os.name == "nt":
        return _pid_alive_windows(pid)

    try:
        os.kill(pid, 0)

    except ProcessLookupError:
        return False

    except PermissionError:
        # process exists but owned by another user
        return True

    except OSError:
        return False

    return True


def _pid_alive_windows(pid: int) -> bool:
    if _kernel32 is None:
        return False

    handle = _kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION,
        False,
        pid,
    )

    if not handle:
        return False

    try:
        exit_code = wintypes.DWORD()
        ok = _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))

        if not ok:
            return False

        return exit_code.value == _STILL_ACTIVE

    finally:
        _kernel32.CloseHandle(handle)
