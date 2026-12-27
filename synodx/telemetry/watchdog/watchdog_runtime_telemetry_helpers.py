"""Extracted submodule ``watchdog_runtime_telemetry_helpers`` from ``watchdog_runtime_telemetry.py``."""

import ctypes
import json
import os
import time
from pathlib import Path


WATCHDOG_TELEMETRY_SCHEMA = "watchdog-runtime-telemetry/1"


_RECENT_EVENT_CAP = 25


WATCHDOG_TIMEOUT_STATUSES = frozenset({"idle_stalled", "wall_timed_out", "idle_timeout", "wall_timeout"})


_TIMEOUT_STATUSES = WATCHDOG_TIMEOUT_STATUSES


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


_STILL_ACTIVE = 259


def default_telemetry_path(home_dir: Path | None = None) -> Path:
    override = os.environ.get("SYNODX_WATCHDOG_TELEMETRY_PATH")
    if override:
        return Path(override)
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".synodx" / "watchdog-telemetry.json"


def is_pid_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _windows_pid_alive(pid)
        except OSError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kernel32():
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.CloseHandle.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    return kernel


def _windows_pid_alive(pid: int) -> bool:
    kernel = _kernel32()
    kernel.GetExitCodeProcess.restype = ctypes.c_int
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    code = ctypes.c_ulong()
    try:
        queried = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(queried) and int(code.value) == _STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


class _FILETIME(ctypes.Structure):
    _fields_ = (("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong))


def _pid_create_time_ns(pid: int) -> int | None:
    """Best-effort process creation stamp for PID-reuse checks; None when unavailable."""
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        return _windows_create_time_ns(pid)
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()
        return int(fields[19]) * (1_000_000_000 // os.sysconf("SC_CLK_TCK"))
    except (OSError, IndexError, ValueError, ZeroDivisionError):
        return None


def _windows_create_time_ns(pid: int) -> int | None:
    kernel = _kernel32()
    kernel.GetProcessTimes.restype = ctypes.c_int
    kernel.GetProcessTimes.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME))
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        created = _FILETIME()
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(_FILETIME()),
                                      ctypes.byref(_FILETIME()), ctypes.byref(_FILETIME())):
            return None
        return int((created.dwHighDateTime << 32) | created.dwLowDateTime) * 100
    finally:
        kernel.CloseHandle(handle)


def _blank_state() -> dict:
    return {"schema": WATCHDOG_TELEMETRY_SCHEMA, "active": [], "recent_events": []}


def _cap_recent(state: dict) -> None:
    events = state["recent_events"]
    if len(events) > _RECENT_EVENT_CAP:
        del events[:-_RECENT_EVENT_CAP]


def _entries(value) -> list:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _blank_state()
    except (UnicodeError, ValueError):
        return _blank_state()
    if not isinstance(data, dict):
        return _blank_state()
    return {
        "schema": WATCHDOG_TELEMETRY_SCHEMA,
        "active": _entries(data.get("active")),
        "recent_events": _entries(data.get("recent_events")),
    }


def _store_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_bytes(blob)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _reap_dead_active(state: dict, *, scope_root: Path | None = None) -> bool:
    """Archive dead entries; out-of-scope entries stay untouched when scoped."""
    now = time.time()
    live, changed = [], False
    for entry in state["active"]:
        if scope_root is not None and not _in_scope(entry, scope_root):
            live.append(entry)
            continue
        if is_pid_alive(entry.get("pid")):
            live.append(entry)
            continue
        moved = dict(entry)
        moved["status"] = "orphaned_process_exited"
        moved["finished_at"] = now
        state["recent_events"].append(moved)
        changed = True
    state["active"] = live
    _cap_recent(state)
    return changed


def _append_active(state, run_id, pid, argv, cwd, idle_timeout_sec, wall_timeout_sec, liveness_mode=None) -> None:
    head = ""
    try:
        if argv:
            head = Path(argv[0]).name
    except (TypeError, ValueError, OSError):
        head = ""
    cwd_str = str(cwd) if cwd is not None else ""
    entry = {
        "run_id": str(run_id),
        "pid": int(pid),
        "command_head": head,
        "cwd": os.path.realpath(cwd_str) if cwd_str.strip() else "",
        "started_at": time.time(),
        "idle_timeout_sec": float(idle_timeout_sec),
        "wall_timeout_sec": float(wall_timeout_sec),
    }
    if liveness_mode is not None:
        entry["liveness_mode"] = str(liveness_mode)
    if type(pid) is int and pid > 0 and (created := _pid_create_time_ns(pid)) is not None:
        entry["process_create_time_ns"] = created
    state["active"].append(entry)


def _in_scope(entry: dict, root: Path) -> bool:
    cwd = entry.get("cwd") if isinstance(entry, dict) else None
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    if not Path(cwd).is_absolute():
        return False
    try:
        resolved_cwd = Path(os.path.normcase(os.path.realpath(cwd)))
        norm_root = Path(os.path.normcase(os.path.realpath(root)))
        return resolved_cwd.is_relative_to(norm_root)
    except (OSError, ValueError, TypeError):
        return False
