"""Layer 4: 审批状态迁移主体与 ``allow_session`` 授权签发/校验扩展。

承接自 ``mobile_task_turn_approval`` 的幂等状态机与过期收敛，新增会话授权签发、
自动批准先扣次与启动前授权回查；绝不导入执行器或回合存储。
"""

from __future__ import annotations

from pathlib import Path

from synodx.orchestration.projects.project_needs_me_inbox import validate_approval_decision
from synodx.storage.ledgers.store_locked_json import dir_lock
from synodx.storage.ledgers.store_session_grants import is_session_grant_valid, issue_session_grant, list_active_session_grants, match_and_consume_session_grant, revoke_session_grant

_ACTIONS = ("allow_once", "deny")
_SESSION_ACTIONS = ("allow_once", "allow_session", "deny")


def _approval_replay(turn: dict, action: str, actor_id: str, approval_digest: str | None = None) -> dict | None:
    """已终态同决策幂等重放；显式 ``approval_digest`` 必须精确匹配已存摘要。

    省略 ``approval_digest``（None）仅为向后兼容旧调用：仅在 ``approval_action`` 与
    ``approved_by`` 均一致时视为幂等重放，显式不匹配一律 409 ``approval_already_settled``。"""
    if turn.get("status") == "awaiting_approval":
        return None
    same = turn.get("approval_action") == action and turn.get("approved_by") == actor_id
    if approval_digest is not None:
        same = same and turn.get("approval_digest") == approval_digest
    if same:
        return dict(turn)
    raise ApprovalError("approval_already_settled", status_code=409)


def _require_pending(turn: dict, live_revision, stamp: float, approval_digest: str | None = None) -> None:
    if approval_digest is not None and approval_digest != turn.get("approval_digest"):
        raise ApprovalError("approval_digest_mismatch", status_code=409)
    if turn.get("status") != "awaiting_approval" or turn.get("cancel_requested"):
        raise ApprovalError("approval_already_settled", status_code=409)
    if live_revision != turn.get("revision"):
        raise ApprovalError("revision_conflict", status_code=409)
    if stamp > float(turn.get("approval_expires_at") or 0):
        raise ApprovalError("approval_expired", status_code=409)


def _decision_fields(turn: dict, action: str, actor_id: str, stamp: float) -> dict:
    pending = {"turn_id": turn["turn_id"], "session_id": turn["session_id"],
               "revision": turn["revision"], "command_digest": turn["command_digest"]}
    decision = {**pending, "via_cross_session_message": False, "action": action,
                "actor_id": actor_id}
    try:
        validate_approval_decision(pending, decision)
    except ValueError as exc:
        raise ApprovalError(getattr(exc, "code", "approval_invalid"), status_code=409) from None
    if action == "deny":
        return {"status": "cancelled", "cancel_requested": True, "error_code": "approval_denied",
                "approval_action": action, "approved_by": actor_id, "approved_at": stamp,
                "finished_at": stamp}
    return {"status": "queued", "approval_action": action, "approved_by": actor_id,
            "approved_at": stamp}


_ROTATION_IDENTITY_KEYS = (
    "turn_id", "project_id", "session_id", "rotation_id", "target_session_id",
    "idempotency_key", "prompt", "approval_digest", "frozen_prompt_sha256",
    "command_digest", "revision", "mode", "required_permission", "priority_class",
)


def _rotation_identity_snapshot(turn: dict) -> tuple:
    return tuple(turn.get(key) for key in _ROTATION_IDENTITY_KEYS)


def _verify_pending_rotation(turn: dict, *, project_root, rotation_verifier):
    """Read-only Store verification outside the turn lock; never guess root."""
    if callable(rotation_verifier):
        try:
            result = rotation_verifier(turn)
        except ApprovalError:
            raise
        except (OSError, ValueError, TypeError, RuntimeError):
            raise ApprovalError("rotation_verification_unavailable", status_code=409) from None
        if result is None or result is False:
            raise ApprovalError("rotation_evidence_invalid", status_code=409)
        return result
    if project_root is None:
        raise ApprovalError("rotation_verification_unavailable", status_code=409)
    try:
        return resolve_rotation_handoff(
            project_root, turn, allowed_stages=("completed",))
    except ApprovalError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError):
        raise ApprovalError("rotation_verification_unavailable", status_code=409) from None


def _needs_rotation_approval_check(turn: object, action: str) -> bool:
    return (
        isinstance(turn, dict) and rotation_turn_marked(turn)
        and action in ("allow_once", "allow_session")
        and turn.get("status") == "awaiting_approval"
        and not turn.get("cancel_requested")
    )


def _transition(turns_dir, *, turn_id, action, actor_id, actor_role, live_revision, read_turn,
                update_turn, now_ts, approval_digest, actions, grant_options=None,
                project_root=None, rotation_verifier=None) -> dict:
    if actor_role != "owner":
        raise ApprovalError("owner_required", status_code=403)
    if action not in actions:
        raise ApprovalError("invalid_approval_action", status_code=400)
    stamp = _stamp(now_ts)
    pre_turn = read_turn(turn_id, strict_corrupt=True)
    rotation_check, pre_snapshot = None, None
    if _needs_rotation_approval_check(pre_turn, action):
        rotation_check = _verify_pending_rotation(
            pre_turn, project_root=project_root, rotation_verifier=rotation_verifier)
        pre_snapshot = _rotation_identity_snapshot(pre_turn)
    with dir_lock(Path(turns_dir)):
        turn = read_turn(turn_id, strict_corrupt=True)
        if turn is None:
            raise ApprovalError("turn_not_found", status_code=404)
        if rotation_check is None and _needs_rotation_approval_check(turn, action):
            raise ApprovalError("rotation_evidence_drifted", status_code=409)
        if rotation_check is not None:
            if (not isinstance(turn, dict)
                    or _rotation_identity_snapshot(turn) != pre_snapshot
                    or (isinstance(rotation_check, dict)
                        and rotation_check.get("reference") not in (None, turn.get("prompt")))):
                raise ApprovalError("rotation_evidence_drifted", status_code=409)
        if (action in ("allow_once", "allow_session")
                and turn.get("pause_reason") == "intent_pending_commit"):
            raise ApprovalError("turn_pending_intent_commit", status_code=409)
        if action == "allow_session":
            return _apply_session_grant(turns_dir, turn_id, turn, actor_id, live_revision, stamp,
                                        approval_digest, update_turn, grant_options)
        replayed = _approval_replay(turn, action, actor_id, approval_digest)
        if replayed is not None:
            return replayed
        _require_pending(turn, live_revision, stamp, approval_digest)
        return update_turn(turn_id, _decision_fields(turn, action, actor_id, stamp))


def _apply_session_grant(turns_dir, turn_id, turn, actor_id, live_revision, stamp,
                         approval_digest, update_turn, grant_options) -> dict:
    replayed = _approval_replay(turn, "allow_session", actor_id, approval_digest)
    if replayed is not None:
        return replayed
    _require_pending(turn, live_revision, stamp, approval_digest)
    options = grant_options or {}
    grant = issue_session_grant(
        turns_dir, project_id=turn.get("project_id"), session_id=turn.get("session_id"),
        actor_id=actor_id, mode=turn.get("mode"), approved_pool=turn.get("approved_pool"),
        approved_model=turn.get("approved_model"),
        executor_fingerprint=turn.get("executor_fingerprint"),
        required_permission=turn.get("required_permission"), revision=turn.get("revision"),
        frozen_effort=turn.get("frozen_effort") or "",
        ttl_sec=options.get("grant_ttl_sec", 1800),
        max_uses=options.get("grant_max_uses", 20), now_ts=stamp)
    return update_turn(turn_id, {
        "status": "queued", "approval_action": "allow_session", "approved_by": actor_id,
        "approved_at": stamp, "session_grant_id": grant["grant_id"]})


def transition_approval_turn(turns_dir, *, turn_id, action, actor_id, actor_role, live_revision,
                             read_turn, update_turn, now_ts=None, approval_digest=None,
                             project_root=None, rotation_verifier=None) -> dict:
    """``owner`` 专属状态机：同决策幂等、异决策 409、待批且未过期方迁移。"""
    return _transition(turns_dir, turn_id=turn_id, action=action, actor_id=actor_id,
                       actor_role=actor_role, live_revision=live_revision, read_turn=read_turn,
                       update_turn=update_turn, now_ts=now_ts,
                       approval_digest=approval_digest, actions=_ACTIONS,
                       project_root=project_root, rotation_verifier=rotation_verifier)


def transition_approval_with_session_grant(turns_dir, *, turn_id, action, actor_id, actor_role,
                                           live_revision, read_turn, update_turn, now_ts=None,
                                           approval_digest=None, grant_ttl_sec=1800,
                                           grant_max_uses=20, project_root=None,
                                           rotation_verifier=None) -> dict:
    """``owner`` 专属：``allow_session`` 额外签发绑定回合与执行器指纹的会话授权。"""
    return _transition(turns_dir, turn_id=turn_id, action=action, actor_id=actor_id,
                       actor_role=actor_role, live_revision=live_revision, read_turn=read_turn,
                       update_turn=update_turn, now_ts=now_ts, approval_digest=approval_digest,
                       actions=_SESSION_ACTIONS,
                       grant_options={"grant_ttl_sec": grant_ttl_sec,
                                      "grant_max_uses": grant_max_uses},
                       project_root=project_root, rotation_verifier=rotation_verifier)


def expire_stale_approvals(turns_dir, *, active_turns, update_turn, now_ts=None,
                           read_turn=None) -> list[dict]:
    """单临界区内重读最新磁盘状态，仅仍待批且已过期的普通回合转 ``cancelled``。"""
    stamp, expired = _stamp(now_ts), []
    with dir_lock(Path(turns_dir)):
        for snapshot in active_turns:
            turn_id = str(snapshot.get("turn_id"))
            if snapshot.get("status") != "awaiting_approval":
                continue
            turn = snapshot
            if callable(read_turn):
                turn = read_turn(turn_id, strict_corrupt=True)
                if turn is None or turn.get("status") != "awaiting_approval" \
                        or turn.get("cancel_requested"):
                    continue
            # 预备轮换回合（意图未 completed）不因超时丢失；已就绪的写轮换
            # 回合走原审批超时合同，正常过期为可解释终态，绝不永久待批。
            if rotation_turn_marked(turn) \
                    and turn.get("pause_reason") == ROTATION_PREPARATORY_REASON:
                continue
            try:
                expires = float(turn.get("approval_expires_at") or 0)
            except (TypeError, ValueError):
                expires = 0.0
            if stamp <= expires:
                continue
            expired.append(update_turn(turn_id, {
                "status": "cancelled", "cancel_requested": True,
                "error_code": "approval_expired", "finished_at": stamp}))
    return expired


def try_auto_approve_with_grant(turns_dir, *, turn_id, project_id, session_id, mode,
                                required_permission, live_revision, binding, now_ts=None) -> dict:
    """按授权绑定先扣次；命中返回回合追加字段，未命中安全回落人工审批。"""
    stamp = _stamp(now_ts)
    res = match_and_consume_session_grant(
        turns_dir, turn_id=turn_id, project_id=project_id, session_id=session_id, mode=mode,
        approved_pool=binding["approved_pool"], approved_model=binding["approved_model"],
        executor_fingerprint=binding["executor_fingerprint"],
        required_permission=required_permission, revision=live_revision,
        frozen_effort=binding.get("frozen_effort", ""), now_ts=stamp)
    if not res.get("matched"):
        return {"approved": False, "reason": res.get("reason", "grant_binding_mismatch")}
    grant = res["grant"]
    return {"approved": True, "grant": grant, "extra_fields": {
        "approval_action": "allow_session", "approved_by": grant["actor_id"],
        "approved_at": stamp, "session_grant_id": grant["grant_id"],
        "auto_approved_by_grant": True}}


def build_grant_launch_validator(turns_dir):
    """返回启动前回查 ``grants/state.json`` 的校验器：吊销/过期/绑定漂移均拒启。"""
    def validator(turn, chosen_executor, live_revision, stamp) -> bool:
        grant_id = turn.get("session_grant_id")
        if not isinstance(grant_id, str) or not grant_id.strip():
            return False
        model = chosen_executor.get("resolved_model") or chosen_executor.get("model_id")
        return is_session_grant_valid(
            turns_dir, grant_id=grant_id, project_id=turn.get("project_id"),
            session_id=turn.get("session_id"), mode=turn.get("mode"),
            approved_pool=chosen_executor.get("pool"), approved_model=model,
            executor_fingerprint=compute_executor_fingerprint(chosen_executor),
            required_permission=turn.get("required_permission"), revision=live_revision,
            frozen_effort=turn.get("frozen_effort") or "", now_ts=stamp,
            turn_id=turn.get("turn_id"),
            allow_initial_turn=not bool(turn.get("auto_approved_by_grant")))
    return validator


# 尾部导入避免与 ``mobile_task_turn_approval`` 的循环导入。
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError, ROTATION_PREPARATORY_REASON, _stamp, compute_executor_fingerprint, resolve_rotation_handoff, rotation_turn_marked
