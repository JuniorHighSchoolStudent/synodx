"""层 5 被动看门狗运行遥测：锁自由旁路，失败不打断被观察的开发任务。"""

import math
import os
import signal
import subprocess
import time
from pathlib import Path

from synodx.telemetry.watchdog.watchdog_runtime_telemetry_helpers import (
    WATCHDOG_TELEMETRY_SCHEMA,
    _TIMEOUT_STATUSES,
    _append_active,
    _cap_recent,
    _in_scope,
    _load_state,
    _pid_create_time_ns,
    _reap_dead_active,
    _store_state,
    default_telemetry_path,
    is_pid_alive,
    WATCHDOG_TIMEOUT_STATUSES,
)

from synodx.telemetry.watchdog import (
    watchdog_runtime_telemetry_helpers as _watchdog_runtime_telemetry_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _append_finish(state, run_id, status, returncode, elapsed_sec, qualified_stop_proven, liveness_mode=None, stall_reason=None) -> None:
    token = str(run_id)
    cwd = next((entry.get("cwd") for entry in state["active"]
                if str(entry.get("run_id", "")) == token), None)
    state["active"] = [entry for entry in state["active"] if str(entry.get("run_id", "")) != token]
    event = {
        "run_id": token,
        "status": str(status),
        "returncode": None if returncode is None else int(returncode),
        "elapsed_sec": round(float(elapsed_sec), 3),
        "finished_at": time.time(),
        "qualified_stop_proven": bool(qualified_stop_proven),
    }
    if liveness_mode is not None:
        event["liveness_mode"] = str(liveness_mode)
    if stall_reason is not None:
        event["stall_reason"] = str(stall_reason)
    if isinstance(cwd, str) and cwd.strip():
        event["cwd"] = cwd
    state["recent_events"].append(event)
    _cap_recent(state)


def _live_processes(active, now: float) -> list:
    live = []
    for entry in active:
        if not is_pid_alive(entry.get("pid")):
            continue
        item = dict(entry)
        try:
            elapsed = max(0.0, now - float(item.get("started_at")))
        except (TypeError, ValueError, OverflowError):
            elapsed = 0.0
        item["elapsed_sec"] = round(elapsed, 2)
        live.append(item)
    return live


def _observer_snapshot(active, events) -> dict:
    now = time.time()
    live_active = _live_processes(active, now)
    recent_events = list(events)
    recent_timeouts = [event for event in recent_events if event.get("status") in _TIMEOUT_STATUSES]
    if live_active:
        execution_state = "running"
    elif recent_timeouts:
        execution_state = "watchdog_intervened"
    else:
        execution_state = "idle"
    return {
        "schema": WATCHDOG_TELEMETRY_SCHEMA,
        "execution_state": execution_state,
        "active_count": len(live_active),
        "active_processes": live_active,
        "recent_events": recent_events,
        "recent_timeout_kills": len(recent_timeouts),
    }


def record_watched_start(*, run_id: str, pid: int, argv: tuple[str, ...] | list[str], cwd: str | None, idle_timeout_sec: float, wall_timeout_sec: float, liveness_mode: str | None = None, telemetry_path: Path | None = None) -> None:
    try:
        path = default_telemetry_path() if telemetry_path is None else Path(telemetry_path)
        state = _load_state(path)
        _reap_dead_active(state)
        _append_active(state, run_id, pid, argv, cwd, idle_timeout_sec, wall_timeout_sec, liveness_mode)
        _store_state(path, state)
    except (OSError, ValueError, TypeError, OverflowError):
        return


def record_watched_finish(*, run_id: str, status: str, returncode: int | None, elapsed_sec: float, qualified_stop_proven: bool = False, liveness_mode: str | None = None, stall_reason: str | None = None, telemetry_path: Path | None = None) -> None:
    try:
        path = default_telemetry_path() if telemetry_path is None else Path(telemetry_path)
        state = _load_state(path)
        _append_finish(state, run_id, status, returncode, elapsed_sec, qualified_stop_proven, liveness_mode, stall_reason)
        _store_state(path, state)
    except (OSError, ValueError, TypeError, OverflowError):
        return


def read_dev_execution_telemetry(*, telemetry_path: Path | None = None,
                                 project_root: Path | str | None = None) -> dict:
    try:
        if project_root is None:
            resolved_root = None
        else:
            resolved_root = Path(os.path.normcase(os.path.realpath(str(project_root))))
        path = default_telemetry_path() if telemetry_path is None else Path(telemetry_path)
        if not path.is_file():
            return _observer_snapshot([], [])
        state = _load_state(path)
        if resolved_root is None:
            active, events = state["active"], state["recent_events"]
        else:
            active = [entry for entry in state["active"]
                      if _in_scope(entry, resolved_root)]
            events = [entry for entry in state["recent_events"]
                      if _in_scope(entry, resolved_root)]
        return _observer_snapshot(active, events)
    except (OSError, ValueError, TypeError, OverflowError):
        return _observer_snapshot([], [])


def _expired(entry: dict, current_now: float, grace: float) -> bool:
    started, wall = entry.get("started_at"), entry.get("wall_timeout_sec")
    if isinstance(started, bool) or isinstance(wall, bool):
        return False
    try:
        started, wall = float(started), float(wall)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(started) and math.isfinite(wall)) or wall <= 0:
        return False
    return current_now >= started + wall + grace


def _kill_orphan(pid) -> tuple[bool, bool]:
    """Terminate one orphaned tree; return (exited, qualified_stop_proven)."""
    if type(pid) is not int or pid <= 0 or pid == os.getpid() or not is_pid_alive(pid):
        return False, False
    if os.name == "nt":
        try:
            res = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=10, check=False)
            tree_ok = res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False, False
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
            tree_ok = True
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
                tree_ok = False
            except OSError:
                return False, False
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.02)
    gone = not is_pid_alive(pid)
    return gone, bool(tree_ok and gone)


def _pid_reused(entry: dict, pid) -> bool:
    recorded = entry.get("process_create_time_ns")
    if type(recorded) is not int or type(pid) is not int or pid <= 0:
        return False
    current = _pid_create_time_ns(pid)
    return current is not None and current != recorded


def _sweep_active(state: dict, now: float, grace: float, scope: Path | None,
                  reaped: list[int]) -> bool:
    """Reap expired in-scope entries from one loaded state; return whether it changed."""
    kept, changed = [], False
    for entry in state["active"]:
        pid = entry.get("pid")
        if (scope is not None and not _in_scope(entry, scope)) or not _expired(entry, now, grace):
            kept.append(entry)
            continue
        if _pid_reused(entry, pid):
            state["recent_events"].append(dict(entry, status="pid_reused_skipped", finished_at=now,
                                               qualified_stop_proven=False,
                                               stall_reason="pid_identity_mismatch"))
            changed = True
            continue
        gone, proven = _kill_orphan(pid)
        if not gone:
            kept.append(entry)
            continue
        state["recent_events"].append(dict(entry, status="stale_orphan_reaped", finished_at=now,
                                           qualified_stop_proven=proven,
                                           stall_reason="wall_timeout_orphan_reaped"))
        reaped.append(pid)
        changed = True
    state["active"] = kept
    return changed


def reap_stale_active_processes(*, telemetry_path: Path | None = None, now: float | None = None,
                                grace_sec: float = 5.0, project_root: Path | None = None) -> dict:
    """Kill expired orphan trees in scope; fail-safe, never fake an unknown count."""
    reaped: list[int] = []
    try:
        path = default_telemetry_path() if telemetry_path is None else Path(telemetry_path)
        state = _load_state(path)
        before = len(state["active"])
        scope_root = Path(project_root).resolve() if project_root is not None else None
        changed = _reap_dead_active(state, scope_root=scope_root)
        changed = len(state["active"]) != before or changed
        current_now = time.time() if now is None else float(now)
        try:
            grace = max(0.0, float(grace_sec))
        except (TypeError, ValueError):
            grace = 0.0
        changed = _sweep_active(state, current_now, grace, scope_root, reaped) or changed
        _cap_recent(state)
        if changed:
            _store_state(path, state)
        return {"reaped_count": len(reaped), "reaped_pids": reaped,
                "still_active_count": len(state["active"])}
    except Exception as exc:
        return {"reaped_count": 0, "reaped_pids": [], "still_active_count": None,
                "error": type(exc).__name__}


install_facade_bridge(__name__, (_watchdog_runtime_telemetry_helpers,))
