"""Layer 3: ``allow_session`` 授权账本 —— ``<turns_dir>/grants/state.json`` 单文件原子存储。"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json, locked_file

SESSION_GRANTS_SCHEMA = "session-grants/1"
DEFAULT_GRANT_TTL_SEC = 1800
MAX_GRANT_TTL_SEC = 14400
DEFAULT_GRANT_MAX_USES = 20
MAX_GRANT_MAX_USES = 100
_BINDING_KEYS = ("project_id", "session_id", "mode", "approved_pool", "approved_model",
                 "executor_fingerprint", "required_permission", "revision", "frozen_effort")


class SessionGrantCorruptError(ValueError):
    """授权账本不可读、JSON 损坏或结构非法；保留原文件不覆写。"""

    code = "session_grant_corrupt"
    status_code = 500

    def __init__(self, message: str = "session_grant_corrupt") -> None:
        super().__init__(message)


def _lock_error() -> SessionGrantCorruptError:
    return SessionGrantCorruptError("session_grant_lock_failed")


def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)


def grants_state_path(turns_dir) -> Path:
    return Path(turns_dir) / "grants" / "state.json"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_grant(key: object, grant: object) -> None:
    record = grant if isinstance(grant, dict) else {}
    consumed = record.get("consumed_turn_ids")
    valid = (
        key == record.get("grant_id") and isinstance(record.get("grant_id"), str)
        and all(_is_number(record.get(field)) for field in ("created_at", "expires_at"))
        and all(isinstance(record.get(field), int) and not isinstance(record.get(field), bool)
                for field in ("max_uses", "used_count"))
        and isinstance(consumed, list) and all(isinstance(item, str) for item in consumed)
        and (record.get("revoked_at") is None or _is_number(record.get("revoked_at")))
    )
    if not valid:
        raise SessionGrantCorruptError("session_grant_invalid_record")


def _load_state(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": SESSION_GRANTS_SCHEMA, "grants": {}}
    except (OSError, UnicodeError) as error:
        raise SessionGrantCorruptError("session_grant_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SessionGrantCorruptError("session_grant_invalid_json") from error
    valid = (isinstance(payload, dict)
             and payload.get("schema") == SESSION_GRANTS_SCHEMA
             and isinstance(payload.get("grants"), dict))
    if not valid:
        raise SessionGrantCorruptError("session_grant_invalid_schema")
    for key, grant in payload["grants"].items():
        _validate_grant(key, grant)
    return payload


def _binding(values: dict) -> dict:
    return {key: values[key] for key in _BINDING_KEYS}


def issue_session_grant(turns_dir, *, project_id, session_id, actor_id, mode, approved_pool,
                        approved_model, executor_fingerprint, required_permission, revision,
                        frozen_effort="", ttl_sec=DEFAULT_GRANT_TTL_SEC,
                        max_uses=DEFAULT_GRANT_MAX_USES, now_ts=None) -> dict:
    if not _is_number(ttl_sec) or not 0 < float(ttl_sec) <= MAX_GRANT_TTL_SEC:
        raise ValueError("invalid_grant_ttl")
    if (isinstance(max_uses, bool) or not isinstance(max_uses, int)
            or not 1 <= max_uses <= MAX_GRANT_MAX_USES):
        raise ValueError("invalid_grant_max_uses")
    ttl, limit = float(ttl_sec), max_uses
    stamp, path = _stamp(now_ts), grants_state_path(turns_dir)
    with locked_file(path, lock_error_factory=_lock_error):
        state = _load_state(path)
        grant_id = "sgr-" + secrets.token_hex(8)
        while grant_id in state["grants"]:
            grant_id = "sgr-" + secrets.token_hex(8)
        grant = {
            "grant_id": grant_id, "project_id": project_id, "session_id": session_id,
            "actor_id": actor_id, "mode": mode, "approved_pool": approved_pool,
            "approved_model": approved_model, "executor_fingerprint": executor_fingerprint,
            "required_permission": required_permission, "revision": revision,
            "frozen_effort": frozen_effort, "created_at": stamp,
            "expires_at": round(stamp + ttl, 3), "max_uses": limit, "used_count": 0,
            "consumed_turn_ids": [], "revoked_at": None, "revoked_by": None,
            "revoke_reason": "",
        }
        state["grants"][grant_id] = grant
        atomic_write_compact_json(path, state)
    return dict(grant)


def _matches(grant: dict, binding: dict) -> bool:
    return all(grant.get(key) == binding[key] for key in _BINDING_KEYS)


def match_and_consume_session_grant(turns_dir, *, turn_id, project_id, session_id, mode,
                                    approved_pool, approved_model, executor_fingerprint,
                                    required_permission, revision, frozen_effort="",
                                    now_ts=None) -> dict:
    binding = _binding(locals())
    stamp, path = _stamp(now_ts), grants_state_path(turns_dir)
    with locked_file(path, lock_error_factory=_lock_error):
        state = _load_state(path)
        rows = [item for item in state["grants"].values() if _matches(item, binding)]
        rows.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        last_reason = None
        for grant in rows:
            if grant.get("revoked_at") is not None:
                last_reason = "grant_revoked"
            elif stamp > float(grant.get("expires_at") or 0.0):
                last_reason = "grant_expired"
            elif turn_id in grant.get("consumed_turn_ids", []):
                return {"matched": True, "already_consumed_for_turn": True, "grant": dict(grant)}
            elif int(grant.get("used_count") or 0) >= int(grant.get("max_uses") or 0):
                last_reason = "grant_exhausted"
            else:
                grant["used_count"] = int(grant.get("used_count") or 0) + 1
                grant["consumed_turn_ids"] = [*grant.get("consumed_turn_ids", []), turn_id]
                atomic_write_compact_json(path, state)
                return {"matched": True, "already_consumed_for_turn": False,
                        "grant": dict(grant)}
    return {"matched": False, "reason": last_reason or "grant_binding_mismatch"}


def is_session_grant_valid(turns_dir, *, grant_id, project_id, session_id, mode, approved_pool,
                           approved_model, executor_fingerprint, required_permission, revision,
                           frozen_effort="", now_ts=None, turn_id: str | None = None,
                           allow_initial_turn: bool = False) -> bool:
    """吊销/过期/绑定漂移之外再校验次数：已登记回合与首个授权回合可用满额，其余须有余量。"""
    binding = _binding(locals())
    path, stamp = grants_state_path(turns_dir), _stamp(now_ts)
    with locked_file(path, lock_error_factory=_lock_error):
        grant = _load_state(path)["grants"].get(grant_id)
    if not isinstance(grant, dict) or grant.get("revoked_at") is not None:
        return False
    if stamp > float(grant.get("expires_at") or 0.0) or not _matches(grant, binding):
        return False
    used = int(grant.get("used_count") or 0)
    limit = int(grant.get("max_uses") or 0)
    if turn_id is not None and turn_id in grant.get("consumed_turn_ids", []):
        return used <= limit
    if allow_initial_turn:
        return used <= limit
    return used < limit


def revoke_session_grant(turns_dir, *, grant_id, actor_id, reason="", now_ts=None) -> dict | None:
    path, stamp = grants_state_path(turns_dir), _stamp(now_ts)
    with locked_file(path, lock_error_factory=_lock_error):
        state = _load_state(path)
        grant = state["grants"].get(grant_id)
        if not isinstance(grant, dict):
            return None
        if grant.get("revoked_at") is not None:
            return dict(grant)
        grant["revoked_at"] = stamp
        grant["revoked_by"] = actor_id
        grant["revoke_reason"] = reason
        atomic_write_compact_json(path, state)
    return dict(grant)


def list_active_session_grants(turns_dir, *, project_id=None, now_ts=None) -> list[dict]:
    path, stamp = grants_state_path(turns_dir), _stamp(now_ts)
    with locked_file(path, lock_error_factory=_lock_error):
        rows = list(_load_state(path)["grants"].values())
    active = [item for item in rows
              if item.get("revoked_at") is None
              and stamp <= float(item.get("expires_at") or 0.0)
              and (project_id is None or item.get("project_id") == project_id)]
    active.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
    return [dict(item) for item in active]
