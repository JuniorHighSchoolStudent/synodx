"""Layer 4: pure turn/ledger record helpers for session rotation.

The coordinator re-exports these helpers as module globals for compatibility.
"""

from __future__ import annotations

import copy
import inspect
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError, resolve_rotation_handoff
from synodx.orchestration.sessions.session_rotation_validation import SessionRotationError


def _new_session_record(intent: dict, old: dict) -> dict:
    new_session = {
        "session_id": intent.get("new_session_id"),
        "project_id": old.get("project_id"),
        "pool": old.get("pool"),
        "model": old.get("model"),
        "permission_set": intent.get("new_permission_set"),
        "revision": old.get("revision"),
        "status": "active",
        "supersedes_session_id": old.get("session_id"),
        "anchor_id": intent.get("anchor_id"),
        "checkpoint_id": intent.get("checkpoint_id"),
        "rotation_id": intent.get("rotation_id"),
    }
    for field in ("context_fingerprint", "skill_bindings_digest"):
        new_session[field] = intent.get(field, old.get(field))
    registered = old.get("registered_at")
    if type(registered) is int:
        new_session["registered_at"] = registered
    for key in ("owner_actor_id", "owner_id", "authorized_actors", "authorized_actor_ids"):
        if key in old:
            new_session[key] = copy.deepcopy(old.get(key))
    return new_session


def _drain_conflict(ledger: dict, session_id: str, now_ts: int) -> str | None:
    def live(item):
        expiry = item.get("expires_at")
        return not (type(expiry) is int and expiry <= now_ts)
    if any(row.get("to_session_id") == session_id and row.get("status") == "queued"
           and live(row) for row in ledger["messages"]):
        return "undelivered_messages_pending"
    if any(row.get("requester_session_id") == session_id
           and row.get("status") == "pending_scheduler" and live(row)
           for row in ledger["intents"]):
        return "pending_start_intents"
    return None


def _inherit_rotation_links(ledger: dict, old_id: str, new_id: str) -> bool:
    """将旧会话的协作链接继承到新会话，绝不复制旧会话授权。"""
    links = ledger["links"]
    pairs = {tuple(link["sessions"]) for link in links}
    additions = []
    for link in links:
        pair = link["sessions"]
        if len(pair) < 2 or old_id not in pair:
            continue
        inherited = sorted(new_id if member == old_id else member for member in pair)
        if inherited[0] == inherited[1] or tuple(inherited) in pairs:
            continue
        additions.append({**copy.deepcopy(link), "sessions": inherited})
        pairs.add(tuple(inherited))
    links.extend(additions)
    return bool(additions)


def _checked_enqueue_result(result):
    if isinstance(result, dict) and result.get("action") == "rejected":
        raise SessionRotationError(str(result.get("reason") or "turn_enqueue_failed"))
    return result


def _call_turn_enqueue(turn_enqueue_fn, project_root, intent: dict):
    if not callable(turn_enqueue_fn):
        raise SessionRotationError("turn_enqueue_unavailable")
    try:
        sig = inspect.signature(turn_enqueue_fn)
    except (TypeError, ValueError):
        return _checked_enqueue_result(turn_enqueue_fn(intent))
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return _checked_enqueue_result(turn_enqueue_fn(intent))
    values = {
        "intent": intent, "rotation_intent": intent, "record": intent,
        "project_root": Path(project_root), "root": Path(project_root),
        "rotation_id": intent.get("rotation_id"),
        "new_turn_id": intent.get("new_turn_id"), "turn_id": intent.get("new_turn_id"),
        "new_session_id": intent.get("new_session_id"),
        "session_id": intent.get("new_session_id"),
        "target_session_id": intent.get("new_session_id"),
    }
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return _checked_enqueue_result(turn_enqueue_fn(**values))
    positional = [p for p in params if p.kind in (
        inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    keyword_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    if positional:
        args = []
        for param in positional:
            if param.name in values:
                args.append(values[param.name])
            elif param.default is not inspect.Parameter.empty:
                break
            elif not args:
                args.append(intent)
            else:
                args.append(None)
        return _checked_enqueue_result(turn_enqueue_fn(*args))
    if keyword_only:
        kwargs = {p.name: values[p.name] for p in keyword_only if p.name in values}
        return _checked_enqueue_result(turn_enqueue_fn(**kwargs))
    return _checked_enqueue_result(turn_enqueue_fn())


def _default_enqueue_rotation(project_root, intent: dict) -> None:
    from synodx.orchestration.sessions.session_intent_consumer import enqueue_rotation_turn
    result = enqueue_rotation_turn(project_root, intent)
    if not isinstance(result, dict) or result.get("action") != "enqueued":
        reason = result.get("reason") if isinstance(result, dict) else "turn_enqueue_failed"
        raise SessionRotationError(str(reason or "turn_enqueue_failed"))


def _verify_rotation_turn_for_completion(project_root, turn: dict) -> None:
    """进入 completed 前核验原回合身份、模式、阶段、引用与正文。"""
    allowed_status = {"ask": "queued", "work": "awaiting_approval"}
    if turn.get("status") != allowed_status.get(turn.get("mode")):
        raise SessionRotationError("rotation_turn_not_active")
    if (turn.get("priority_class") != "session_rotation"
            or turn.get("idempotency_key") != "intent:" + str(turn.get("rotation_id") or "")):
        raise SessionRotationError("rotation_turn_evidence_invalid")
    try:
        resolved = resolve_rotation_handoff(
            project_root, turn, allowed_stages=("turn_enqueued",))
        if not resolved or turn.get("revision") != resolved["intent"].get("expected_head"):
            raise SessionRotationError("rotation_turn_evidence_invalid")
    except ApprovalError as error:
        # 暂时不可读（含意图读取 OSError）可重试，保留原阶段与回合；缺证/错配仍是终态冲突。
        if error.code in ("rotation_evidence_unreadable",
                          "rotation_evidence_unavailable",
                          "rotation_verification_unavailable"):
            raise SessionRotationError("rotation_turn_unverifiable") from error
        raise SessionRotationError("rotation_turn_evidence_invalid") from error
