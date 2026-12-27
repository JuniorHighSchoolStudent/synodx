"""Layer 4: 单文件原子工作树隔离状态与严格恢复防漏扫。

全部隔离、单调版本与解除幂等审计收口到唯一 ``<turns_dir>/isolation/state.json``，经 Layer 3
``store_locked_json`` 的共享目录锁与紧凑原子写在单次重命名内提交，消灭跨文件崩溃窗口。
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json, dir_lock

ISOLATION_SCHEMA = "worktree-isolation-state/1"
CLEARED_KEYS_CAP = 256

class IsolationError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)

def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)

def isolation_state_path(turns_dir: Path) -> Path:
    return Path(turns_dir) / "isolation" / "state.json"

def _empty_state() -> dict:
    return {"schema": ISOLATION_SCHEMA, "revision": 0, "active": None, "cleared_keys": {}}

def read_isolation_state(turns_dir: Path) -> dict:
    """读取唯一状态文件；缺失视为空态，损坏/不可读 fail-closed 抛 500。"""
    path = isolation_state_path(turns_dir)
    if not path.is_file():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise IsolationError("isolation_state_corrupt", status_code=500) from None
    if not isinstance(data, dict) or type(data.get("revision")) is not int \
            or not isinstance(data.get("cleared_keys"), dict):
        raise IsolationError("isolation_state_corrupt", status_code=500)
    data.setdefault("schema", ISOLATION_SCHEMA)
    data.setdefault("active", None)
    return data


def get_active_isolation(turns_dir: Path) -> dict | None:
    active = read_isolation_state(turns_dir).get("active")
    return active if isinstance(active, dict) else None


def _bounded(cleared: dict) -> dict:
    if len(cleared) <= CLEARED_KEYS_CAP:
        return cleared
    return dict(list(cleared.items())[-CLEARED_KEYS_CAP:])


def record_worktree_isolation(turns_dir, *, project_id, worktree_path, turn_id, attempt_id,
                              pool_id, reason, unknown_pool_occupancy=False, now_ts=None) -> dict:
    """单次原子写入 ``active``；已有隔离则版本 +1 并留痕 ``previous_isolation_id``。"""
    directory = Path(turns_dir)
    with dir_lock(directory):
        state = read_isolation_state(directory)
        current = state.get("revision") or 0
        previous = state.get("active") if isinstance(state.get("active"), dict) else None
        revision = current + 1 if previous is not None else max(current, 1)
        active = {
            "isolation_id": "iso-" + uuid.uuid4().hex[:16], "isolation_revision": revision,
            "project_id": project_id, "worktree_path": str(worktree_path), "turn_id": turn_id,
            "attempt_id": attempt_id, "pool_id": pool_id,
            "unknown_pool_occupancy": bool(unknown_pool_occupancy), "reason": reason,
            "created_at": _stamp(now_ts),
        }
        if previous is not None:
            active["previous_isolation_id"] = previous.get("isolation_id")
        state.update({"schema": ISOLATION_SCHEMA, "revision": revision, "active": active,
                      "cleared_keys": dict(state.get("cleared_keys") or {})})
        atomic_write_compact_json(isolation_state_path(directory), state)
    return dict(active)


def isolate_orphan_turn(turns_dir, turn, *, project_id=None, reason="orphan_running_unproven_stop",
                        unknown_pool_occupancy=False) -> dict:
    """恢复/严格扫描回调：把孤立或损坏回合保守写入隔离状态。"""
    record = turn if isinstance(turn, dict) else {}
    pool_id = record.get("selected_pool") or record.get("pool_id")
    if pool_id is None:
        try:
            pool_id = (get_active_isolation(Path(turns_dir)) or {}).get("pool_id") or None
        except IsolationError:
            pass
    return record_worktree_isolation(
        turns_dir, project_id=project_id if project_id is not None else record.get("project_id"),
        worktree_path=record.get("worktree_path") or "", turn_id=record.get("turn_id"),
        attempt_id=record.get("attempt_id") or "unknown_corrupt_scan", pool_id=pool_id,
        reason=reason, unknown_pool_occupancy=unknown_pool_occupancy)


def _audit_matches(stored: dict, audit: dict) -> bool:
    keys = ("isolation_id", "attempt_id", "expected_revision", "reason", "actor_id")
    return all(stored.get(key) == audit[key] for key in keys)


def clear_worktree_isolation(turns_dir, *, project_id, isolation_id, attempt_id, expected_revision,
                             idempotency_key, reason, actor_id, now_ts=None) -> dict:
    """``owner`` 解除：同键幂等、跨实例拒绝；单次原子写同时置空并记录审计。"""
    if not isinstance(reason, str) or not reason.strip():
        raise IsolationError("reason_required")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise IsolationError("idempotency_key_required")
    directory = Path(turns_dir)
    with dir_lock(directory):
        state = read_isolation_state(directory)
        cleared = dict(state.get("cleared_keys") or {})
        audit = {"isolation_id": isolation_id, "attempt_id": attempt_id,
                 "expected_revision": int(expected_revision), "new_revision": int(expected_revision) + 1,
                 "reason": reason, "actor_id": actor_id, "cleared_at": _stamp(now_ts)}
        stored = cleared.get(idempotency_key)
        if stored is not None:
            if _audit_matches(stored, audit):
                return {"ok": True, "idempotent_replay": True,
                        "cleared_isolation_id": isolation_id,
                        "new_revision": stored.get("new_revision")}
            raise IsolationError("idempotency_payload_conflict", status_code=409)
        active = state.get("active") if isinstance(state.get("active"), dict) else None
        if active is None or active.get("project_id") != project_id \
                or active.get("isolation_id") != isolation_id \
                or active.get("attempt_id") != attempt_id \
                or active.get("isolation_revision") != int(expected_revision):
            raise IsolationError("isolation_revision_conflict", status_code=409)
        cleared[idempotency_key] = audit
        state.update({"schema": ISOLATION_SCHEMA, "revision": int(expected_revision) + 1,
                      "active": None, "cleared_keys": _bounded(cleared)})
        atomic_write_compact_json(isolation_state_path(directory), state)
    return {"ok": True, "idempotent_replay": False, "cleared_isolation_id": isolation_id,
            "new_revision": int(expected_revision) + 1}
