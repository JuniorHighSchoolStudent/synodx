"""Extracted submodule ``mobile_task_executor_process_helpers`` from ``mobile_task_executor_process.py``."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, locked_file
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import (
    record_watched_finish,
    record_watched_start,
)
from synodx.orchestration.mobile.mobile_task_executor_render import (
    merge_process_env,
    validate_blocked_env_keys,
    validate_executor_env,
)
from synodx.runtime.execution.process_env_policy import resolve_command_executable


_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


_LIVENESS_MODES = ("stdout_stream", "process_activity", "wall_only")


REGISTERED_LAUNCH_SCHEMA = "registered-attempt-launch/1"


ACTIVE_ATTEMPTS_DIRNAME = "active-attempts"


_UNSAFE_ATTEMPT_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def _validate_attempt_id(attempt_id: str) -> str:
    if not isinstance(attempt_id, str) or not attempt_id or not attempt_id.strip():
        raise ValueError("attempt_id must be non-empty")
    for marker in ("/", "\\", "..", "\x00"):
        if marker in attempt_id:
            raise ValueError("attempt_id contains unsafe path characters")
    return attempt_id


def resolve_attempt_launch_path(project_root: Path, attempt_id: str) -> Path:
    safe_id = _validate_attempt_id(attempt_id)
    digest = hashlib.sha256(safe_id.encode("utf-8")).hexdigest()[:12]
    stem = _UNSAFE_ATTEMPT_CHARS.sub("_", safe_id)
    return (resolve_project_runtime_dir(project_root) / ACTIVE_ATTEMPTS_DIRNAME
            / f"{stem}-{digest}.json")


def _attempt_launch_lock(path: Path):
    return locked_file(path, lock_error_factory=lambda: OSError(f"Failed to lock {path}"))


def _read_attempt_launch_file(path: Path, attempt_id: str) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("schema") != REGISTERED_LAUNCH_SCHEMA:
        return None
    if record.get("attempt_id") != attempt_id:
        return None
    owner = record.get("owner_pid")
    if type(owner) is not int or owner <= 0:
        return None
    return record


def register_attempt_launch(project_root: Path, *, attempt_id: str, owner_pid: int,
                            create_time_ns: int | None, worktree_path: str,
                            session_id: str | None = None, lease_epoch: int | None = None,
                            started_at: int | None = None) -> dict:
    path = resolve_attempt_launch_path(project_root, attempt_id)
    if type(owner_pid) is not int or owner_pid <= 0:
        raise ValueError("owner_pid must be a positive int")
    if create_time_ns is not None and (type(create_time_ns) is not int or create_time_ns < 0):
        raise ValueError("create_time_ns must be a non-negative int or None")
    if lease_epoch is not None and type(lease_epoch) is not int:
        raise ValueError("lease_epoch must be an int or None")
    record = {
        "schema": REGISTERED_LAUNCH_SCHEMA,
        "attempt_id": attempt_id,
        "owner_pid": owner_pid,
        "create_time_ns": create_time_ns,
        "worktree_path": os.fspath(worktree_path),
        "session_id": session_id,
        "lease_epoch": lease_epoch,
        "started_at": int(time.time() * 1000) if started_at is None else int(started_at),
        "terminated": False,
        "exit_code": None,
        "finished_at": None,
    }
    with _attempt_launch_lock(path):
        atomic_write_json(path, record)
    return record


def load_registered_attempt_launch(project_root: Path, attempt_id: str) -> dict | None:
    try:
        path = resolve_attempt_launch_path(project_root, attempt_id)
    except ValueError:
        return None
    return _read_attempt_launch_file(path, attempt_id)


def mark_attempt_launch_terminated(project_root: Path, attempt_id: str, *,
                                   exit_code: int | None = None,
                                   finished_at: int | None = None) -> dict | None:
    try:
        path = resolve_attempt_launch_path(project_root, attempt_id)
    except ValueError:
        return None
    with _attempt_launch_lock(path):
        record = _read_attempt_launch_file(path, attempt_id)
        if record is None:
            return None
        record = dict(record)
        record["terminated"] = True
        record["exit_code"] = exit_code if type(exit_code) is int else None
        record["finished_at"] = int(time.time() * 1000) if finished_at is None else int(finished_at)
        atomic_write_json(path, record)
    return record


def _binding_context(binding) -> dict | None:
    if not isinstance(binding, dict):
        return None
    attempt_id = binding.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        return None
    root = binding.get("project_root") or binding.get("cwd")
    if root is None:
        return None
    worktree = binding.get("worktree_path") or binding.get("worktree") or os.fspath(root)
    return {
        "project_root": root,
        "attempt_id": attempt_id,
        "worktree_path": os.fspath(worktree),
        "session_id": binding.get("session_id"),
        "lease_epoch": binding.get("lease_epoch"),
        "started_at": binding.get("started_at"),
    }


def _register_bound_launch(ctx: dict, proc, create_time_ns) -> None:
    binding = ctx.get("attempt_launch_binding")
    if not isinstance(binding, dict):
        return
    with contextlib.suppress(Exception):
        register_attempt_launch(
            binding["project_root"], attempt_id=binding["attempt_id"], owner_pid=proc.pid,
            create_time_ns=create_time_ns, worktree_path=binding["worktree_path"],
            session_id=binding.get("session_id"), lease_epoch=binding.get("lease_epoch"),
            started_at=binding.get("started_at"))
        ctx["bound_launch_active"] = binding


def _mark_bound_launch_terminated(ctx: dict, proc) -> None:
    binding = ctx.get("bound_launch_active")
    if not isinstance(binding, dict) or proc is None:
        return
    rc = proc.returncode
    with contextlib.suppress(Exception):
        mark_attempt_launch_terminated(
            binding["project_root"], binding["attempt_id"],
            exit_code=rc if type(rc) is int else None,
            finished_at=int(time.time() * 1000))


_FENCED_OUTCOME = {"ok": False, "error_code": "lease_fenced", "process_spawned": False,
                   "qualified_stop_proven": True, "reply_text": "", "stderr_excerpt": "",
                   "exit_code": None, "duration_ms": 0}


def _override_spawn_env(executor: dict):
    if "_resolved_env" in executor:
        raw = executor.get("_resolved_env")
        if raw is None:
            return None
        return validate_executor_env(raw)
    if "env" not in executor:
        return None
    return validate_executor_env(executor.get("env"))


def _blocked_spawn_keys(executor: dict) -> tuple[str, ...]:
    if "_resolved_blocked_env_keys" in executor:
        raw = executor.get("_resolved_blocked_env_keys")
    elif "blocked_env_keys" in executor:
        raw = executor.get("blocked_env_keys")
    else:
        return ()
    if raw == () or raw == []:
        return ()
    return validate_blocked_env_keys(raw)


def _spawn_policy(executor):
    if not isinstance(executor, dict):
        return None, None, ()
    overrides = _override_spawn_env(executor)
    blocked = _blocked_spawn_keys(executor)
    if not overrides and not blocked:
        return None, overrides, blocked
    return merge_process_env(overrides, blocked_env_keys=blocked), overrides, blocked


def _argv_with_resolved_executable(argv, merged_env, blocked):
    resolved_argv = list(argv)
    if merged_env is None or not resolved_argv:
        return resolved_argv
    found = resolve_command_executable(resolved_argv[0], merged_env, blocked_env_keys=blocked)
    if found is None:
        raise FileNotFoundError(f"executable not found in effective PATH: {resolved_argv[0]}")
    resolved_argv[0] = found
    return resolved_argv


def _spawn_env(executor) -> dict[str, str] | None:
    merged, _overrides, _blocked = _spawn_policy(executor)
    return merged


def _spawn(executor, argv, project_root, stdout_handle, stderr_handle):
    stdin = subprocess.PIPE if executor.get("stdin_mode") == "prompt" else subprocess.DEVNULL
    kwargs = ({"creationflags": _FLAGS | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
              if os.name == "nt" else {"start_new_session": True})
    merged_env, _overrides, blocked = _spawn_policy(executor)
    if merged_env is not None:
        kwargs["env"] = merged_env
    argv = _argv_with_resolved_executable(argv, merged_env, blocked)
    return subprocess.Popen(argv, cwd=os.fspath(project_root), stdin=stdin,
                            stdout=stdout_handle, stderr=stderr_handle, shell=False, **kwargs)


def _arm_telemetry(proc, argv, project_root, timeout, idle, liveness_mode):
    """Passive watchdog registration. Telemetry failures never break execution."""
    run_id = f"exec-{proc.pid}-{int(time.time() * 1000)}"
    with contextlib.suppress(Exception):
        record_watched_start(run_id=run_id, pid=proc.pid, argv=argv, cwd=os.fspath(project_root),
                             idle_timeout_sec=idle or timeout, wall_timeout_sec=timeout, liveness_mode=liveness_mode)
    return run_id


def _telemetry_fields(reason: str, rc, was_active: bool = False) -> tuple[str, str | None]:
    if reason == "timeout":
        return "wall_timed_out", ("wall_timeout_while_active" if was_active else "wall_timeout_exceeded")
    return {"idle": ("idle_stalled", "output_idle_exceeded"), "cancelled": ("cancelled", "cancelled_by_user"),
            "aborted": ("aborted", "launch_exception_aborted")}.get(
        reason, ("completed" if rc == 0 else "nonzero_exit", None))


def _finish_telemetry(run_id, reason, proc, elapsed, proven, liveness_mode, was_active=False):
    if run_id is None:
        return
    rc = None if proc is None else proc.returncode
    status, stall = _telemetry_fields(reason, rc, was_active)
    with contextlib.suppress(Exception):
        record_watched_finish(run_id=run_id, status=status, returncode=rc, elapsed_sec=elapsed / 1000.0,
                              qualified_stop_proven=proven, liveness_mode=liveness_mode, stall_reason=stall)
