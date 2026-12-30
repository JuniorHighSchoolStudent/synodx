"""Extracted submodule ``session_intent_handlers`` from ``session_intent_consumer.py``."""

from __future__ import annotations

from pathlib import Path
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    ApprovalError,
    ROTATION_ENVELOPE_STAGES,
    ROTATION_PREPARATORY_REASON,
    deterministic_turn_id,
    resolve_rotation_handoff,
)
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, get_task_turn
from synodx.orchestration.sessions.session_thread_handoff import INTENT_ALLOWED_PERMISSIONS
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)

from synodx.orchestration.sessions.session_intent_validation import (
    IntentConsumerError,
    _call_selector,
    _create_intent_turn,
    _default_selector,
    _hub_matches,
    _intent_binding,
    _matches_rotation_ask_turn,
    _matches_rotation_work_turn,
    _reject,
    _resolve_target,
    _rotation_descriptor,
    _stamp,
    _work_binding,
)


def enqueue_rotation_turn(project_root, rotation_intent, *, state_dir=None, now_ts=None,
                          effective_config: dict | None = None, selector=None,
                          fallback_executor_paths=()) -> dict:
    """Idempotently enqueue one turn for a rotation; never copies old session grants."""
    intent = rotation_intent if isinstance(rotation_intent, dict) else {}
    required = ("rotation_id", "project_id", "old_session_id", "new_session_id",
                "new_turn_id", "new_permission_set")
    for key in required:
        value = intent.get(key)
        if not isinstance(value, str) or not value.strip():
            raise IntentConsumerError("invalid_rotation_intent", status_code=400)
    perm = intent["new_permission_set"].strip().lower()
    if perm not in INTENT_ALLOWED_PERMISSIONS:
        raise IntentConsumerError("unsupported_permission_set", status_code=400)
    rotation_id, project_id = intent["rotation_id"].strip(), intent["project_id"].strip()
    target_sid, turn_id = intent["new_session_id"].strip(), intent["new_turn_id"].strip()
    old_sid = intent["old_session_id"].strip()
    revision = str(intent.get("expected_head") or old_sid)
    base = {"intent_id": rotation_id, "intent_digest": rotation_id}
    root, stamp = Path(project_root), _stamp(now_ts)
    try:
        existing = get_task_turn(root, turn_id, state_dir=state_dir, strict_corrupt=True)
    except (TaskTurnError, OSError, ValueError):
        return _reject(base, "turn_read_unverifiable")
    if isinstance(existing, dict) and existing.get("status") in ("cancelled", "canceled"):
        return _reject(base, "rotation_turn_already_cancelled")
    descriptor = _rotation_descriptor(
        rotation_id=rotation_id, project_id=project_id, old_sid=old_sid,
        target_sid=target_sid, turn_id=turn_id, perm=perm,
        mode="ask" if perm == "readonly" else "work", intent=intent)
    try:
        resolved = resolve_rotation_handoff(
            root, descriptor, allowed_stages=ROTATION_ENVELOPE_STAGES)
    except ApprovalError as error:
        return _reject(base, error.code)
    if not isinstance(resolved, dict):
        return _reject(base, "rotation_evidence_unavailable")
    reference = resolved["reference"]
    if existing is not None:
        if perm == "readonly":
            matched = _matches_rotation_ask_turn(
                existing, turn_id=turn_id, rotation_id=rotation_id,
                project_id=project_id, sid=target_sid, target_session_id=target_sid,
                revision=revision, reference=reference)
        else:
            matched = _matches_rotation_work_turn(
                existing, turn_id=turn_id, rotation_id=rotation_id,
                project_id=project_id, sid=target_sid, perm=perm, revision=revision,
                target_session_id=target_sid, reference=reference)
        if not matched:
            return _reject(base, "rotation_turn_identity_conflict")
        return {**base, "action": "enqueued", "turn_id": turn_id, "project_id": project_id,
                "initial_status": str(existing.get("status") or "awaiting_approval"),
                "deduplicated": True, "root": root}
    if resolved["intent"].get("stage") == "completed":
        return _reject(base, "rotation_already_completed")
    synthetic = {
        "intent_id": rotation_id, "rotation_id": rotation_id,
        "requester_session_id": old_sid, "target_session_id": target_sid,
        "deterministic_turn_id": turn_id, "project_id": project_id,
        "permission_set": perm, "prompt_summary": reference, "revision": revision,
    }
    extras = {"rotation_id": rotation_id, "target_session_id": target_sid,
              "priority_class": "session_rotation"}
    if resolved["intent"].get("stage") != "completed":
        extras["pause_reason"] = ROTATION_PREPARATORY_REASON
    if perm == "readonly":
        return _create_intent_turn(
            base, synthetic, root=root, pid=project_id, turn_id=turn_id, mode="ask",
            required_permission="readonly", initial_status="queued", binding={},
            rev=revision, stamp=stamp, state_dir=state_dir, session_id=target_sid,
            idempotency_key="intent:" + rotation_id, extra_fields=extras)
    binding = _work_binding(
        root, synthetic, pid=project_id, sid=target_sid, turn_id=turn_id, perm=perm,
        config=effective_config, selector=selector or _default_selector,
        stamp=stamp, fallbacks=fallback_executor_paths,
        rotation_turn=descriptor)
    if binding is None:
        return _reject(base, "work_executor_unavailable")
    return _create_intent_turn(
        base, synthetic, root=root, pid=project_id, turn_id=turn_id, mode="work",
        required_permission=perm, initial_status="awaiting_approval", binding=binding,
        rev=revision, stamp=stamp, state_dir=state_dir, session_id=target_sid,
        idempotency_key="intent:" + rotation_id, extra_fields=extras)


def _observe_gate(base: dict, root, perm: str, cfg: dict, selector, *, fallbacks=()) -> dict | None:
    """项目处于 ``observe`` 时仅放行只读执行器；写权限直接拒绝，只读需探测到可用执行器。"""
    is_observe = str(cfg.get("mode") or "").strip().lower() == "observe"
    if not is_observe:
        return None
    if perm != "readonly":
        return _reject(base, "project_observe_only")
    try:
        _call_selector(selector, root, mode="ask", effective_config=cfg, fallbacks=fallbacks)
    except Exception as error:
        return _reject(base, getattr(error, "code", "readonly_executor_unavailable"))
    return None


def _decide_intent(intent, *, project_resolver, live_revision_fn, hub, selector, stamp,
                   state_dir) -> dict:
    base = {"intent_id": intent["intent_id"], "intent_digest": intent["intent_digest"]}
    perm = str(intent.get("permission_set") or "").strip().lower()
    if perm not in INTENT_ALLOWED_PERMISSIONS:
        return _reject(base, "unsupported_permission_set")
    pid = str(intent["project_id"])
    target = _resolve_target(project_resolver, pid)
    if target is None or not _hub_matches(hub, target[0], pid):
        return _reject(base, "unknown_or_mismatched_project")
    root, resolved = target
    rev = str(intent["revision"])
    try:
        live = live_revision_fn(root)
    except (OSError, ValueError, TypeError, RuntimeError):
        live = None
    if live != rev:
        return _reject(base, "revision_conflict")
    cfg = resolved.get("effective_config") if isinstance(resolved.get("effective_config"), dict) else {}
    fallbacks = tuple(resolved.get("fallback_executor_paths") or ())
    blocked = _observe_gate(base, root, perm, cfg, selector, fallbacks=fallbacks)
    if blocked is not None:
        return blocked
    binding_info = _intent_binding(intent)
    rotation_id, target = binding_info["rotation_id"], binding_info["target_session_id"]
    idem_key, explicit_turn = binding_info["idempotency_key"], binding_info["deterministic_turn_id"]
    sid = target if target is not None else str(intent["requester_session_id"])
    turn_id = explicit_turn or deterministic_turn_id(pid, sid, idem_key)
    extras, rotation_turn, turn_intent = {}, None, intent
    if rotation_id is not None or target is not None:
        descriptor = _rotation_descriptor(
            rotation_id=rotation_id or "", project_id=pid,
            old_sid=str(intent.get("old_session_id") or ""),
            target_sid=target or "", turn_id=turn_id, perm=perm,
            mode="ask" if perm == "readonly" else "work", intent=intent)
        try:
            resolved = resolve_rotation_handoff(
                root, descriptor, allowed_stages=ROTATION_ENVELOPE_STAGES)
        except ApprovalError as error:
            return _reject(base, error.code)
        if not isinstance(resolved, dict):
            return _reject(base, "rotation_evidence_unavailable")
        reference = resolved["reference"]
        turn_intent = {**intent, "prompt_summary": reference}
        rotation_turn = descriptor
        extras["priority_class"] = "session_rotation"
        if resolved["intent"].get("stage") != "completed":
            extras["pause_reason"] = ROTATION_PREPARATORY_REASON
    if rotation_id is not None:
        extras["rotation_id"] = rotation_id
    if target is not None:
        extras["target_session_id"] = target
    if perm == "readonly":
        return _create_intent_turn(base, turn_intent, root=root, pid=pid, turn_id=turn_id,
            mode="ask", required_permission="readonly", initial_status="queued",
            binding={}, rev=rev, stamp=stamp, state_dir=state_dir,
            session_id=sid, idempotency_key=idem_key,
            extra_fields={**extras, "paused_deferred": True, "pause_reason": "intent_pending_commit"})
    binding = _work_binding(root, turn_intent, pid=pid, sid=sid, turn_id=turn_id, perm=perm,
                            config=cfg, selector=selector, stamp=stamp, fallbacks=fallbacks,
                            rotation_turn=rotation_turn)
    if binding is None:
        return _reject(base, "approval_binding_unavailable")
    return _create_intent_turn(base, turn_intent, root=root, pid=pid, turn_id=turn_id,
        mode="work", required_permission=perm, initial_status="awaiting_approval",
        binding=binding, rev=rev, stamp=stamp, state_dir=state_dir,
        session_id=sid, idempotency_key=idem_key,
        extra_fields={**extras, "paused_deferred": True, "pause_reason": "intent_pending_commit"})


def _phase_one(path: Path, stamp: int) -> tuple[list[dict], list[dict]]:
    snapshot, expired, changed = [], [], False
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        for intent in ledger["intents"]:
            if intent.get("status") != "pending_scheduler":
                continue
            if stamp > int(intent.get("expires_at") or 0):
                intent.update(status="expired", scheduler_decided=True, decided_at=stamp)
                expired.append({"intent_id": intent["intent_id"], "status": "expired"})
                changed = True
            else:
                snapshot.append(dict(intent))
        if changed:
            save_session_ledger(path, ledger)
    return snapshot, expired


def _commit_decisions(path: Path, decisions: list[dict], stamp: int) -> list[dict]:
    """Commit decisions via CAS and return rows confirmed as matching ``enqueued``."""
    if not decisions:
        return []
    confirmed_enqueued: list[dict] = []
    changed = False
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        for decision in decisions:
            target = next((item for item in ledger["intents"]
                           if item.get("intent_id") == decision["intent_id"]
                           and item.get("intent_digest") == decision["intent_digest"]), None)
            if target is None:
                continue
            status = target.get("status")
            if status == "pending_scheduler":
                if decision["action"] == "enqueued":
                    target.update(status="enqueued", enqueued_turn_id=decision["turn_id"],
                                  scheduler_decided=True, process_spawned=False, decided_at=stamp)
                    confirmed_enqueued.append({
                        **decision,
                        "enqueued_turn_id": decision["turn_id"],
                        "project_id": target.get("project_id") or decision.get("project_id"),
                    })
                else:
                    target.update(status="rejected", decision_reason=decision["reason"],
                                  scheduler_decided=True, process_spawned=False, decided_at=stamp)
                changed = True
            elif (decision["action"] == "enqueued" and status == "enqueued"
                  and str(target.get("enqueued_turn_id") or "").strip() == str(decision.get("turn_id") or "").strip()):
                confirmed_enqueued.append({
                    **decision,
                    "enqueued_turn_id": decision["turn_id"],
                    "project_id": target.get("project_id") or decision.get("project_id"),
                })
        if changed:
            save_session_ledger(path, ledger)
    return confirmed_enqueued
