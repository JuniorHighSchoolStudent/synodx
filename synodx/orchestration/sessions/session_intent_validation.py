"""Extracted submodule ``session_intent_validation`` from ``session_intent_consumer.py``."""

from __future__ import annotations

import time
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_executor import (
    load_turn_executors,
    select_turn_executor,
)
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    ApprovalError,
    build_approval_binding,
    compute_request_payload_digest,
    create_idempotent_turn,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    create_task_turn,
    get_task_turn,
    resolve_turn_store_dir,
)


CONSUME_SCHEMA = "session-intent-consume/1"


class IntentConsumerError(ValueError):
    """意图消费违约；``code``/``status_code`` 供 CLI 与 HTTP 稳定映射。"""

    def __init__(self, code: str, message: str | None = None, *, status_code: int = 400):
        super().__init__(message or code)
        self.code, self.status_code = code, status_code


def _default_selector(root, *, mode, effective_config: dict | None, fallback_paths=()):
    rows = load_turn_executors(root, fallback_paths=fallback_paths) if fallback_paths else None
    return select_turn_executor(root, mode=mode, effective_config=effective_config,
                                executors=rows, require_bound_model=True)


def _call_selector(selector, root, *, mode: str, effective_config: dict | None, fallbacks=()):
    if selector is _default_selector:
        return selector(root, mode=mode, effective_config=effective_config,
                        fallback_paths=fallbacks)
    return selector(root, mode=mode, effective_config=effective_config)


def _stamp(now_ts: float | int | None) -> int:
    return int(time.time() if now_ts is None else now_ts)


def _reject(base: dict, reason: str) -> dict:
    return {**base, "action": "rejected", "reason": reason}


def _hub_matches(hub, root: Path, project_id: str) -> bool:
    matcher = getattr(hub, "matches_project_identity", None)
    try:
        if callable(matcher):
            return bool(matcher(root, project_id))
        wanted, rows = str(Path(root).resolve()), hub.status(root).get("projects") or []
        return any(isinstance(row, dict) and str(row.get("project_id") or "") == project_id
                   and str(row.get("project_root") or "").strip()
                   and str(Path(str(row["project_root"])).resolve()) == wanted for row in rows)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False


def _resolve_target(project_resolver, project_id: str) -> tuple[Path, dict] | None:
    try:
        resolved = project_resolver(project_id)
        raw = resolved.get("project_root") if isinstance(resolved, dict) else None
        if raw is None or not str(raw).strip():
            return None
        return Path(str(raw)).resolve(), resolved
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None


def _work_binding(root, intent, *, pid, sid, turn_id, perm, config: dict | None, selector,
                  stamp, fallbacks=(), rotation_turn: dict | None = None) -> dict | None:
    try:
        chosen = _call_selector(selector, root, mode="work", effective_config=config, fallbacks=fallbacks)
        prompt = str(intent.get("prompt_summary") or "")
        return build_approval_binding(
            root, turn_id=turn_id, project_id=pid, session_id=sid,
            revision=str(intent["revision"]), mode="work", prompt=prompt,
            required_permission=perm, chosen_executor=chosen, created_at=stamp,
            rotation_turn=rotation_turn)
    except Exception:
        return None


def _matches_rotation_work_turn(existing, *, turn_id, rotation_id, project_id, sid, perm,
                                revision, target_session_id=None, reference=None) -> bool:
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("turn_id") == turn_id
        and existing.get("rotation_id") == rotation_id
        and (target_session_id is None or existing.get("target_session_id") == target_session_id)
        and existing.get("project_id") == project_id
        and existing.get("session_id") == sid
        and existing.get("idempotency_key") == ("intent:" + rotation_id)
        and existing.get("mode") == "work"
        and existing.get("required_permission") == perm
        and existing.get("revision") == revision
        and (reference is None or existing.get("prompt") == reference)
        and existing.get("priority_class") == "session_rotation"
        and existing.get("status") not in ("cancelled", "canceled")
        and bool(existing.get("approval_digest"))
        and bool(existing.get("approved_pool"))
        and bool(existing.get("approved_model"))
    )


def _matches_rotation_ask_turn(existing, *, turn_id, rotation_id, project_id, sid,
                               target_session_id, revision, reference) -> bool:
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("turn_id") == turn_id
        and existing.get("rotation_id") == rotation_id
        and existing.get("target_session_id") == target_session_id
        and existing.get("project_id") == project_id
        and existing.get("session_id") == sid
        and existing.get("idempotency_key") == ("intent:" + rotation_id)
        and existing.get("mode") == "ask"
        and existing.get("required_permission") == "readonly"
        and existing.get("revision") == revision
        and existing.get("prompt") == reference
        and existing.get("priority_class") == "session_rotation"
        and existing.get("status") not in ("cancelled", "canceled")
    )


def _rotation_descriptor(*, rotation_id, project_id, old_sid, target_sid, turn_id,
                         perm, mode, intent=None) -> dict:
    descriptor = {
        "rotation_id": rotation_id, "target_session_id": target_sid,
        "turn_id": turn_id, "project_id": project_id, "session_id": target_sid,
        "idempotency_key": "intent:" + rotation_id, "mode": mode,
        "required_permission": "readonly" if perm == "readonly" else perm,
        "priority_class": "session_rotation",
    }
    if isinstance(old_sid, str) and old_sid.strip():
        descriptor["old_session_id"] = old_sid.strip()
    source = intent if isinstance(intent, dict) else {}
    if "anchor_id" in source:
        descriptor["anchor_id"] = source.get("anchor_id")
    if "execution_anchor_digest" in source:
        descriptor["execution_anchor_digest"] = source.get("execution_anchor_digest")
    return descriptor


def _intent_binding(intent) -> dict:
    """Extract optional rotation binding while preserving legacy start-intent defaults."""
    raw_rot = intent.get("rotation_id")
    rotation_id = raw_rot.strip() if isinstance(raw_rot, str) and raw_rot.strip() else None
    raw_target = intent.get("target_session_id")
    target = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else None
    key = "intent:" + (rotation_id or str(intent["intent_id"]))
    raw_turn = intent.get("deterministic_turn_id")
    turn_id = raw_turn.strip() if isinstance(raw_turn, str) and raw_turn.strip() else None
    return {"rotation_id": rotation_id, "target_session_id": target,
            "idempotency_key": key, "deterministic_turn_id": turn_id}


def _create_intent_turn(base, intent, *, root, pid, turn_id, mode, required_permission,
                        initial_status, binding, rev, stamp, state_dir,
                        session_id=None, idempotency_key=None, extra_fields=None) -> dict:
    sid = str(session_id or intent["requester_session_id"])
    summary = str(intent.get("prompt_summary") or "")
    key = str(idempotency_key or ("intent:" + str(intent["intent_id"])))
    digest = compute_request_payload_digest(
        project_id=pid, actor_id=sid, session_id=sid,
        route="approval_gated" if binding else "direct_turn", mode=mode, prompt=summary,
        requested_pool=None, expected_revision=rev)
    extra = {"project_id": pid, "session_id": sid, "intent_id": str(intent["intent_id"]),
             "idempotency_key": key,
             "request_payload_digest": digest, "created_actor_id": sid,
             "approval_required": bool(binding), "required_permission": required_permission,
             **binding, **(extra_fields or {})}

    def write_turn() -> dict:
        return create_task_turn(root, prompt=summary, mode=mode, actor_id=sid, turn_id=turn_id,
                                revision=rev, initial_status=initial_status, extra_fields=extra,
                                now_ts=stamp, state_dir=state_dir)

    try:
        _turn, dedup = create_idempotent_turn(
            resolve_turn_store_dir(root, state_dir), turn_id=turn_id, payload_digest=digest,
            expected_revision=rev, live_revision=rev,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                root, tid, state_dir=state_dir, strict_corrupt=strict_corrupt),
            write_turn=write_turn)
    except (ApprovalError, TaskTurnError, OSError, ValueError) as error:
        return _reject(base, getattr(error, "code", "turn_create_failed"))
    return {**base, "action": "enqueued", "turn_id": turn_id, "project_id": pid,
            "initial_status": initial_status, "deduplicated": bool(dedup), "root": root}
