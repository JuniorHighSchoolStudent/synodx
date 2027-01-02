"""Event-sourced mobile task turn store."""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_recovery import (
    pause_scope_matches as _pause_scope,
    reconcile_running_turn,
)
from synodx.orchestration.scheduler.owner_intent_gateway import resolve_mobile_sync_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json, dir_lock

TURN_SCHEMA = "mobile-task-turn/1"
ALLOWED_TURN_MODES = ("ask", "work")
ACTIVE_TURN_STATES = ("queued", "awaiting_approval", "running")
TERMINAL_TURN_STATES = frozenset({"completed", "failed", "cancelled"})
CHECKPOINT_TERMINAL_TURN_STATES = TERMINAL_TURN_STATES | frozenset({"timed_out"})
FAILED_TURN_STATES = frozenset({"failed", "timed_out"})
_MUTABLE = frozenset({
    "status", "cancel_requested", "paused_deferred", "selected_pool", "selected_model",
    "reply_text", "error_code", "stderr_excerpt", "exit_code", "duration_ms",
    "started_at", "finished_at", "help_id", "preferred_pool", "attempted_pools",
    "failover_switches", "failover_exhausted", "failure_reason",
    "observed_model_id", "cli_path", "stall_reason", "pause_reason",
    "paused_by_turn_id", "pool_pinned", "approved_by", "approved_at", "approval_action",
    "attempt_id", "worktree_path", "launch_intent_at", "process_spawned",
    "qualified_stop_proven", "isolation_triggered", "session_grant_id",
    "auto_approved_by_grant", "attempt_count", "attempt_index",
    "attempt_started_at", "attempt_policy_snapshot",
    "attempt_telemetry", "token_usage", "cost_estimate",
    "not_started_retry_count", "recovery_disposition", "settled_status",
})

class TaskTurnError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)

def resolve_turn_store_dir(project_root: Path, state_dir: Path | None = None) -> Path:
    return resolve_mobile_sync_dir(project_root, state_dir) / "turns"

def turn_dir_lock(project_root: Path, state_dir: Path | None = None):
    """与隔离/审批模块共享的同一把进程内目录锁。"""
    return dir_lock(resolve_turn_store_dir(project_root, state_dir))

def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)

def _safe_id(turn_id: str) -> str:
    if not isinstance(turn_id, str) or turn_id == "" or turn_id.strip() != turn_id:
        raise TaskTurnError("invalid_turn_id", status_code=400)
    if any(char in turn_id for char in "\\/:\x00") or ".." in turn_id:
        raise TaskTurnError("invalid_turn_id", status_code=400)
    return turn_id

def _turn_path(directory: Path, turn_id: str) -> Path:
    safe = _safe_id(turn_id)
    root = directory.resolve()
    path = (root / f"{safe}.json").resolve()
    if path.parent != root:
        raise TaskTurnError("invalid_turn_id", status_code=400)
    return path

def _read_turn(path: Path, strict_corrupt: bool = False) -> dict | None:
    import stat as _stat
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if strict_corrupt:
            raise TaskTurnError("turn_record_corrupt", status_code=500) from exc
        return None
    if not _stat.S_ISREG(st.st_mode):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        if strict_corrupt:
            raise TaskTurnError("turn_record_corrupt", status_code=500) from exc
        return None
    except (UnicodeError, json.JSONDecodeError):
        if strict_corrupt:
            raise TaskTurnError("turn_record_corrupt", status_code=500) from None
        return None
    if not isinstance(payload, dict) or (strict_corrupt and not isinstance(payload.get("turn_id"), str)):
        if strict_corrupt:
            raise TaskTurnError("turn_record_corrupt", status_code=500)
        return None
    return payload

def _all_turns(directory: Path, strict_corrupt: bool = False) -> list[dict]:
    if not directory.is_dir():
        return []
    rows = []
    for path in directory.glob("*.json"):
        if path.name.startswith("."):
            continue
        if strict_corrupt and not path.is_file():
            raise TaskTurnError("turn_record_corrupt", status_code=500)
        payload = _read_turn(path, strict_corrupt=strict_corrupt)
        if payload is not None:
            rows.append(payload)
    return rows

def _merge(current: dict, patch: dict, stamp: float) -> dict:
    merged = dict(current)
    terminal = current.get("status") in TERMINAL_TURN_STATES
    for key, value in patch.items():
        if key not in _MUTABLE:
            continue
        if terminal and key == "status" and value != current.get("status"):
            raise TaskTurnError("turn_already_terminal", status_code=409)
        merged[key] = value
    merged["updated_at"] = stamp
    return merged

def _optional_field(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() == "":
        raise TaskTurnError("invalid_turn_field", status_code=400)
    return value.strip()

def _new_turn(prompt, mode, actor_id, help_id, preferred_pool, stamp, exec_tier=None,
              frozen=None, turn_id=None, initial_status="queued", extra=None) -> dict:
    turn = {
        "schema": TURN_SCHEMA, "turn_id": turn_id or ("trn-" + secrets.token_hex(6)),
        "prompt": prompt, "mode": mode, "actor_id": actor_id, "help_id": help_id,
        "preferred_pool": preferred_pool, "exec_tier": exec_tier,
        "status": initial_status, "cancel_requested": False, "paused_deferred": False,
        "selected_pool": None, "selected_model": None, "reply_text": "", "error_code": None,
        "stderr_excerpt": "", "exit_code": None, "duration_ms": None, "created_at": stamp,
        "started_at": None, "finished_at": None, "updated_at": stamp,
        "observed_model_id": None, "cli_path": None, "stall_reason": None,
        "pause_reason": None, "paused_by_turn_id": None,
        "frozen_model_id": None, "frozen_effort": None, "frozen_pool": None,
        "fanout_id": None, "assistant_role": None, "revision": None,
    }
    turn.update(frozen or {})
    turn.update(extra or {})
    return turn

def create_task_turn(project_root: Path, *, prompt: str, mode: str = "ask", actor_id: str = "owner",
                     help_id: str | None = None, preferred_pool: str | None = None,
                     exec_tier: str | None = None,
                     frozen_model_id: str | None = None, frozen_effort: str | None = None,
                     frozen_pool: str | None = None, fanout_id: str | None = None,
                     assistant_role: str | None = None, revision: str | None = None,
                     now_ts: float | None = None, state_dir: Path | None = None,
                     turn_id: str | None = None, initial_status: str = "queued",
                     extra_fields: dict | None = None) -> dict:
    if not isinstance(prompt, str) or prompt.strip() == "":
        raise TaskTurnError("prompt_required", status_code=400)
    if mode not in ALLOWED_TURN_MODES:
        raise TaskTurnError("invalid_turn_mode", status_code=400)
    if initial_status not in ("queued", "awaiting_approval"):
        raise TaskTurnError("invalid_turn_status", status_code=400)
    if exec_tier is not None and (not isinstance(exec_tier, str) or exec_tier.strip() == ""):
        raise TaskTurnError("invalid_exec_tier", status_code=400)
    exec_tier = exec_tier.strip() if exec_tier is not None else None
    if turn_id is not None:
        _safe_id(turn_id)
    frozen = {name: _optional_field(value) for name, value in (
        ("frozen_model_id", frozen_model_id), ("frozen_effort", frozen_effort),
        ("frozen_pool", frozen_pool), ("fanout_id", fanout_id),
        ("assistant_role", assistant_role), ("revision", revision))}
    extra = dict(extra_fields) if isinstance(extra_fields, dict) else {}
    turn = _new_turn(prompt, mode, actor_id, help_id, preferred_pool, _stamp(now_ts),
                     exec_tier=exec_tier, frozen=frozen, turn_id=turn_id,
                     initial_status=initial_status, extra=extra)
    directory = resolve_turn_store_dir(project_root, state_dir)
    with dir_lock(directory):
        atomic_write_compact_json(_turn_path(directory, str(turn["turn_id"])), turn)
    return dict(turn)

def get_task_turn(project_root: Path, turn_id: str, *, state_dir: Path | None = None,
                  strict_corrupt: bool = False) -> dict | None:
    directory = resolve_turn_store_dir(project_root, state_dir)
    with dir_lock(directory):
        payload = _read_turn(_turn_path(directory, turn_id), strict_corrupt=strict_corrupt)
    return dict(payload) if payload is not None else None

def list_task_turns(project_root: Path, *, limit: int = 20,
                    state_dir: Path | None = None) -> list[dict]:
    bounded = max(1, min(int(limit), 100))
    directory = resolve_turn_store_dir(project_root, state_dir)
    with dir_lock(directory):
        rows = _all_turns(directory)
    rows.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
    return [dict(item) for item in rows[:bounded]]

def scan_task_turns_strict(project_root: Path, *, state_dir: Path | None = None) -> tuple[list[dict], int]:
    """Read-only strict scan: return (valid_turns, corrupt_count) without mutating storage."""
    directory = resolve_turn_store_dir(project_root, state_dir)
    valid: list[dict] = []
    corrupt = 0
    if not directory.is_dir():
        return valid, corrupt
    with dir_lock(directory):
        for path in sorted(directory.glob("*.json")):
            if path.name.startswith("."):
                continue
            if not path.is_file():
                corrupt += 1
                continue
            try:
                payload = _read_turn(path, strict_corrupt=True)
            except TaskTurnError:
                corrupt += 1
                continue
            if payload is None:
                corrupt += 1
                continue
            valid.append(dict(payload))
    valid.sort(key=lambda item: (float(item.get("created_at") or 0),
                                 str(item.get("turn_id") or "")), reverse=True)
    return valid, corrupt


def iter_active_turns(project_root: Path, *, state_dir: Path | None = None,
                      strict_corrupt: bool = False) -> list[dict]:
    directory = resolve_turn_store_dir(project_root, state_dir)
    with dir_lock(directory):
        rows = _all_turns(directory, strict_corrupt=strict_corrupt)
    active = [row for row in rows if row.get("status") in ACTIVE_TURN_STATES]
    active.sort(key=lambda item: float(item.get("created_at") or 0))
    return [dict(item) for item in active]

def update_task_turn(project_root: Path, turn_id: str, patch: dict, *,
                     now_ts: float | None = None, state_dir: Path | None = None,
                     guard_cancel: bool = False) -> dict:
    if not isinstance(patch, dict):
        raise TaskTurnError("invalid_turn_patch", status_code=400)
    directory = resolve_turn_store_dir(project_root, state_dir)
    with dir_lock(directory):
        path = _turn_path(directory, turn_id)
        current = _read_turn(path)
        if current is None:
            raise TaskTurnError("turn_not_found", status_code=404)
        if guard_cancel and current.get("cancel_requested"):
            raise TaskTurnError("turn_cancel_requested", status_code=409)
        merged = _merge(current, patch, _stamp(now_ts))
        atomic_write_compact_json(path, merged)
    return merged

def cancel_task_turn(project_root: Path, turn_id: str, *, reason: str = "cancelled_by_user",
                     now_ts: float | None = None, state_dir: Path | None = None) -> dict:
    directory = resolve_turn_store_dir(project_root, state_dir)
    stamp = _stamp(now_ts)
    with dir_lock(directory):
        path = _turn_path(directory, turn_id)
        current = _read_turn(path)
        if current is None:
            raise TaskTurnError("turn_not_found", status_code=404)
        if current.get("status") in TERMINAL_TURN_STATES:
            raise TaskTurnError("turn_already_terminal", status_code=409)
        patch = {"cancel_requested": True, "error_code": reason}
        if current.get("status") in ("queued", "awaiting_approval"):
            patch["status"] = "cancelled"
            patch["finished_at"] = stamp
        merged = _merge(current, patch, stamp)
        atomic_write_compact_json(path, merged)
    return merged

def _isolate_corrupt(directory: Path, on_orphan, project_root: Path) -> None:
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            payload = _read_turn(path, strict_corrupt=True)
        except TaskTurnError:
            payload = None
        if payload is not None:
            continue
        if not callable(on_orphan):
            raise TaskTurnError("turn_record_corrupt", status_code=500)
        on_orphan(directory, {"turn_id": path.stem, "status": "corrupt",
                              "worktree_path": str(Path(project_root))},
                  reason="recovery_scan_corrupt_or_unreadable", unknown_pool_occupancy=True)

def recover_interrupted_turns(project_root: Path, *, now_ts: float | None = None,
                              state_dir: Path | None = None, on_orphan=None,
                              strict_corrupt: bool = False,
                              max_not_started_retries: int = 2) -> list[dict]:
    directory = resolve_turn_store_dir(project_root, state_dir)
    stamp = _stamp(now_ts)
    recovered: list[dict] = []
    unproven_failures: list[dict] = []
    with dir_lock(directory):
        if strict_corrupt:
            _isolate_corrupt(directory, on_orphan, Path(project_root))
        for current in _all_turns(directory):
            if current.get("status") != "running":
                continue
            merged, pause_branch = reconcile_running_turn(
                directory, current, stamp=stamp, merge_fn=_merge,
                terminal_states=TERMINAL_TURN_STATES, on_orphan=on_orphan,
                max_not_started_retries=max_not_started_retries,
            )
            if merged is None:
                continue
            atomic_write_compact_json(_turn_path(directory, str(current["turn_id"])), merged)
            recovered.append(merged)
            if pause_branch:
                unproven_failures.append(merged)
        for failed in unproven_failures:
            safe_failed = str(failed["turn_id"])
            for cand in _all_turns(directory):
                if not _pause_scope(cand, failed, safe_failed):
                    continue
                paused = _merge(cand, {
                    "paused_deferred": True,
                    "pause_reason": "prior_turn_unproven_on_restart",
                    "paused_by_turn_id": safe_failed,
                }, stamp)
                atomic_write_compact_json(_turn_path(directory, str(cand["turn_id"])), paused)
    return recovered

def pause_queued_turns_after_failure(project_root: Path, *, failed_turn_id: str,
                                     reason: str = "prior_turn_failed",
                                     now_ts: float | None = None,
                                     state_dir: Path | None = None) -> list[dict]:
    safe_failed = _safe_id(failed_turn_id)
    directory = resolve_turn_store_dir(project_root, state_dir)
    stamp = _stamp(now_ts)
    paused: list[dict] = []
    with dir_lock(directory):
        failed_turn = _read_turn(_turn_path(directory, safe_failed))
        if failed_turn is None:
            return []
        for current in _all_turns(directory):
            if not _pause_scope(current, failed_turn, safe_failed):
                continue
            merged = _merge(current, {
                "paused_deferred": True, "pause_reason": reason,
                "paused_by_turn_id": safe_failed,
            }, stamp)
            atomic_write_compact_json(_turn_path(directory, str(current["turn_id"])), merged)
            paused.append(merged)
    paused.sort(key=lambda item: float(item.get("created_at") or 0))
    return paused
