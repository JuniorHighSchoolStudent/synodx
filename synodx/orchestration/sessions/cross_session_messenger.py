"""Layer 4：跨会话消息与受限 start_session 派发意图；只登记待 Scheduler 裁定的意图，绝不启动进程。"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.sessions.session_messaging_policy import DEFAULT_MESSAGING_POLICY, MESSAGING_POLICY_SCHEMA, CrossSessionError, CrossSessionMessagingError, check_message_limits, configure_session_policy, effective_policy, expire_messages, find_link, intent_queue_gate, message_hops, normalize_messaging_policy, visibility_denial
from synodx.orchestration.sessions.session_thread_handoff import INTENT_ALLOWED_PERMISSIONS, MAX_SUMMARY_BYTES, SessionHandoffError, normalize_permission_set, permission_rank
from synodx.policy.config.skill_binding_policy import is_sha256_digest
from synodx.storage.ledgers.store_locked_json import canonical_digest as compute_canonical_digest
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, locked_session_ledger, save_session_ledger

__all__ = (
    "DEFAULT_MESSAGING_POLICY", "MESSAGING_POLICY_SCHEMA", "START_INTENT_SCHEMA",
    "CrossSessionError", "CrossSessionMessagingError", "configure_session_policy",
    "link_sessions", "list_visible_sessions", "normalize_messaging_policy",
    "read_session_messages", "register_session_thread", "send_session_message",
    "submit_start_session_intent",
)

START_INTENT_SCHEMA = "start-session-dispatch-intent/1"
_PUBLIC_SESSION_FIELDS = ("session_id", "project_id", "pool", "model", "permission_set",
                          "revision", "registered_at", "context_fingerprint", "skill_bindings_digest")
_IMMUTABLE = ("project_id", "pool", "model", "permission_set", "revision",
              "context_fingerprint", "skill_bindings_digest")


def _text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CrossSessionError(code)
    return value


def _require_text(**fields: object) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or not value.strip():
            raise CrossSessionError("invalid_field", name)


def _perm(value: object) -> str:
    try:
        return normalize_permission_set(value)
    except SessionHandoffError as error:
        raise CrossSessionError(error.code, str(value)) from error


def _now(now_ts: int | None) -> int:
    if now_ts is None:
        return int(time.time())
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise CrossSessionError("invalid_now_ts")
    return now_ts


def _positive(value: object, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise CrossSessionError(code)
    return value


def _session(ledger: dict, session_id: str) -> dict:
    _text(session_id, "invalid_session_id")
    session = ledger["sessions"].get(session_id)
    if session is None:
        raise CrossSessionError("session_not_registered", session_id)
    return session


def _ensure_not_superseded(session: dict) -> None:
    status = session.get("status")
    superseded_by = session.get("superseded_by")
    if (isinstance(status, str) and status.strip().lower() == "superseded") \
            or session.get("superseded") is True \
            or (isinstance(superseded_by, str) and bool(superseded_by.strip())) \
            or (superseded_by is not None and not isinstance(superseded_by, str)):
        raise CrossSessionError("session_superseded", str(session.get("session_id") or ""))


def _check_rebind(previous: dict, fields: dict, native: str | None,
                  anchor_id: str | None = None,
                  interaction_mode: str | None = None,
                  declared_family: str | None = None) -> dict:
    """已登记会话的不可变身份：冲突即拒，``None`` 指针保留旧值。"""
    if any(previous.get(key) != fields[key] for key in _IMMUTABLE):
        raise CrossSessionError("session_identity_conflict")
    if previous.get("interaction_mode") != interaction_mode:
        raise CrossSessionError("session_identity_conflict")
    old_fam = previous.get("declared_family")
    if declared_family is not None and old_fam is not None and declared_family != old_fam:
        raise CrossSessionError("session_identity_conflict")
    old = previous.get("native_session_id")
    if native is not None and old is not None and native != old:
        raise CrossSessionError("session_identity_conflict")
    old_anchor = previous.get("anchor_id")
    if anchor_id is not None and old_anchor is not None and anchor_id != old_anchor:
        raise CrossSessionError("session_identity_conflict")
    record = {**previous, "native_session_id": native if native is not None else old}
    resolved_anchor = anchor_id if anchor_id is not None else old_anchor
    if resolved_anchor is not None:
        record["anchor_id"] = resolved_anchor
    resolved_fam = declared_family if declared_family is not None else old_fam
    if resolved_fam is not None:
        record["declared_family"] = resolved_fam
    return record


def register_session_thread(
    ledger_path: Path, *, session_id: str, project_id: str, pool: str, model: str,
    permission_set: str, revision: str, native_session_id: str | None = None,
    anchor_id: str | None = None, interaction_mode: str | None = None,
    declared_family: str | None = None, now_ts: int | None = None,
    context_fingerprint: str | None = None, skill_bindings_digest: str | None = None,
) -> dict:
    if not is_sha256_digest(context_fingerprint) or not is_sha256_digest(skill_bindings_digest):
        raise CrossSessionError("context_fingerprint_required")
    fields = dict(session_id=session_id, project_id=project_id, pool=pool, model=model,
                  permission_set=permission_set, revision=revision,
                  context_fingerprint=context_fingerprint, skill_bindings_digest=skill_bindings_digest)
    _require_text(**fields)
    if native_session_id is not None:
        _text(native_session_id, "invalid_native_session_id")
    if anchor_id is not None:
        _text(anchor_id, "invalid_anchor_id")
    if interaction_mode is not None:
        _text(interaction_mode, "invalid_interaction_mode")
    if declared_family is not None:
        _text(declared_family, "invalid_declared_family")
    fields["permission_set"] = _perm(permission_set)
    stamp = _now(now_ts)
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        if session_id in (ledger.get("archived_sessions") or {}):
            raise CrossSessionError("session_superseded", session_id)
        previous = ledger["sessions"].get(session_id)
        if previous is None:
            record = {**fields, "native_session_id": native_session_id, "registered_at": stamp}
            if anchor_id is not None:
                record["anchor_id"] = anchor_id
            if interaction_mode is not None:
                record["interaction_mode"] = interaction_mode
            if declared_family is not None:
                record["declared_family"] = declared_family
        else:
            _ensure_not_superseded(previous)
            record = _check_rebind(
                previous, fields, native_session_id, anchor_id,
                interaction_mode=interaction_mode, declared_family=declared_family,
            )
        if record != previous:
            ledger["sessions"][session_id] = record
            save_session_ledger(ledger_path, ledger)
    return record


def link_sessions(
    ledger_path: Path, *, session_a: str, session_b: str,
    policy: Mapping | None = None, now_ts: int | None = None,
) -> dict:
    if session_a == session_b:
        raise CrossSessionError("self_link_denied")
    stamp = _now(now_ts)
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        norm = effective_policy(ledger, policy)
        left, right = _session(ledger, session_a), _session(ledger, session_b)
        if left["project_id"] != right["project_id"] and not norm["allow_cross_project"]:
            raise CrossSessionError("cross_project_link_denied")
        if existing := find_link(ledger, session_a, session_b):
            return existing
        pair = sorted([session_a, session_b])
        link = {"sessions": pair, "linked_at": stamp, "policy_digest": compute_canonical_digest(norm),
                "project_ids": [ledger["sessions"][item]["project_id"] for item in pair]}
        ledger["links"].append(link)
        save_session_ledger(ledger_path, ledger)
    return link


def list_visible_sessions(
    ledger_path: Path, *, requester_session_id: str, policy: Mapping | None = None,
) -> dict:
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        norm = effective_policy(ledger, policy)
        me = _session(ledger, requester_session_id)
        visible = [{key: peer.get(key) for key in _PUBLIC_SESSION_FIELDS}
                   for sid, peer in sorted(ledger["sessions"].items())
                   if sid != requester_session_id
                   and visibility_denial(ledger, me, peer, norm) is None]
    return {"requester_session_id": requester_session_id, "project_id": me["project_id"],
            "visible_sessions": visible, "policy": norm}


def _build_message(
    ledger: dict, sender: dict, receiver: dict, body: str, now_ts: int,
    parent_id: str | None, norm: dict,
) -> dict:
    source, recipient = sender["session_id"], receiver["session_id"]
    hops = message_hops(ledger, source, recipient, parent_id)
    check_message_limits(ledger, source, recipient, hops, now_ts, norm)
    digest = compute_canonical_digest([source, recipient, body, now_ts, len(ledger["messages"])])
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    policy_digest = compute_canonical_digest(norm)
    return {
        "message_id": f"msg-{digest[:16]}", "from_session_id": source, "to_session_id": recipient,
        "project_id": receiver["project_id"], "body": body, "body_sha256": body_sha,
        "created_at": now_ts, "ttl_seconds": norm["message_ttl_seconds"], "hops": hops,
        "expires_at": now_ts + norm["message_ttl_seconds"], "parent_message_id": parent_id,
        "status": "queued", "delivered_at": None, "policy_digest": policy_digest,
        "archive": {"body_immutable": True, "delivery_state_mutable": True,
                    "evidence_class": "session_message_body", "policy_digest": policy_digest,
                    "from_project_id": sender["project_id"],
                    "to_project_id": receiver["project_id"], "body_sha256": body_sha},
    }


def send_session_message(
    ledger_path: Path, *, from_session_id: str, to_session_id: str, body: str,
    now_ts: int | None = None, parent_message_id: str | None = None,
    policy: Mapping | None = None,
) -> dict:
    if from_session_id == to_session_id:
        raise CrossSessionError("self_message_denied")
    if not isinstance(body, str) or not body.strip():
        raise CrossSessionError("message_body_invalid")
    stamp = _now(now_ts)
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        norm = effective_policy(ledger, policy)
        if len(body) > norm["max_body_chars"]:
            raise CrossSessionError("message_body_too_long")
        sender, receiver = _session(ledger, from_session_id), _session(ledger, to_session_id)
        _ensure_not_superseded(sender)
        _ensure_not_superseded(receiver)
        if denial := visibility_denial(ledger, sender, receiver, norm):
            raise CrossSessionError(denial)
        expire_messages(ledger, stamp, to_session_id)
        message = _build_message(ledger, sender, receiver, body, stamp, parent_message_id, norm)
        ledger["messages"].append(message)
        save_session_ledger(ledger_path, ledger)
    return message


def read_session_messages(
    ledger_path: Path, *, session_id: str, now_ts: int | None = None,
    include_expired: bool = False, mark_delivered: bool = True, policy: Mapping | None = None,
) -> dict:
    stamp = _now(now_ts)
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        effective_policy(ledger, policy)
        _session(ledger, session_id)
        changed = expire_messages(ledger, stamp, session_id) > 0
        messages = []
        for item in ledger["messages"]:
            if item["to_session_id"] != session_id or (
                    item["status"] == "expired" and not include_expired):
                continue
            if item["status"] == "queued" and mark_delivered:
                item.update(status="delivered", delivered_at=stamp)
                changed = True
            messages.append(item)
        if changed:
            save_session_ledger(ledger_path, ledger)
        expired = sum(1 for item in ledger["messages"] if item["to_session_id"] == session_id
                      and item["status"] == "expired")
    return {"session_id": session_id, "messages": messages, "expired_count": expired}


def _intent_permission(requester: dict, permission_set: str) -> str:
    target = _perm(permission_set)
    if target not in INTENT_ALLOWED_PERMISSIONS:
        raise CrossSessionError("permission_not_allowed_for_intent", target)
    if permission_rank(target) > permission_rank(requester["permission_set"]):
        raise CrossSessionError("permission_escalation_denied")
    return target


def _intent_payload_digest(
    *, requester_session_id: str, project_id: str, target_role: str,
    permission_set: str, prompt_summary: str, revision: str, ttl_seconds: int,
) -> str:
    return compute_canonical_digest({
        "requester_session_id": requester_session_id, "project_id": project_id,
        "target_role": target_role, "permission_set": permission_set,
        "prompt_summary": prompt_summary, "revision": revision,
        "ttl_seconds": ttl_seconds,
    })


def _build_intent(
    ledger: dict, *, requester_session_id: str, project_id: str, target_role: str,
    permission_set: str, prompt_summary: str, revision: str, stamp: int, ttl: int,
    idempotency_key: str | None, norm: dict, payload_digest: str,
) -> dict:
    intent = {
        "schema": START_INTENT_SCHEMA, "requester_session_id": requester_session_id,
        "project_id": project_id, "target_role": target_role, "permission_set": permission_set,
        "prompt_summary": prompt_summary, "revision": revision, "created_at": stamp,
        "expires_at": stamp + ttl, "idempotency_key": idempotency_key,
        "payload_digest": payload_digest,
        "policy_digest": compute_canonical_digest(norm), "status": "pending_scheduler",
        "scheduler_decided": False, "process_spawned": False,
    }
    digest = compute_canonical_digest({**intent, "seq": len(ledger["intents"])})
    intent.update(intent_id=f"intent-{digest[:16]}", intent_digest=digest)
    return intent


def submit_start_session_intent(
    ledger_path: Path, *, requester_session_id: str, project_id: str, target_role: str,
    permission_set: str, prompt_summary: str, revision: str, now_ts: int | None = None,
    policy: Mapping | None = None, idempotency_key: str | None = None,
    ttl_seconds: int = 3600, max_pending_intents: int = 20,
) -> dict:
    """只写待 Scheduler 裁定的派发意图；绝不创建子进程。"""
    _text(requester_session_id, "invalid_session_id")
    _require_text(project_id=project_id, target_role=target_role,
                  prompt_summary=prompt_summary, revision=revision)
    if len(prompt_summary.encode("utf-8")) > MAX_SUMMARY_BYTES:
        raise CrossSessionError("intent_summary_too_large")
    if idempotency_key is not None:
        _text(idempotency_key, "invalid_idempotency_key")
    ttl, limit, stamp = (_positive(ttl_seconds, "invalid_ttl_seconds"),
                         _positive(max_pending_intents, "invalid_max_pending_intents"),
                         _now(now_ts))
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        norm = effective_policy(ledger, policy)
        requester = _session(ledger, requester_session_id)
        if project_id != requester["project_id"] and not norm["allow_cross_project"]:
            raise CrossSessionError("cross_project_intent_denied")
        target = _intent_permission(requester, permission_set)
        payload_digest = _intent_payload_digest(
            requester_session_id=requester_session_id, project_id=project_id,
            target_role=target_role, permission_set=target, prompt_summary=prompt_summary,
            revision=revision, ttl_seconds=ttl)
        if known := intent_queue_gate(
                ledger, requester_session_id, idempotency_key, stamp, limit,
                payload_digest=payload_digest):
            return known
        _ensure_not_superseded(requester)
        intent = _build_intent(
            ledger, requester_session_id=requester_session_id, project_id=project_id,
            target_role=target_role, permission_set=target, prompt_summary=prompt_summary,
            revision=revision, stamp=stamp, ttl=ttl, idempotency_key=idempotency_key,
            norm=norm, payload_digest=payload_digest)
        ledger["intents"].append(intent)
        save_session_ledger(ledger_path, ledger)
    return intent
