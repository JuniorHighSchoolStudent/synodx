"""Layer 4: crash-safe session rotation coordinator.

The coordinator commits a rotation intent into the project SQLite Store first,
then marks the session ledger, then idempotently enqueues the new turn.  The
SQLite Store is never called while the session ledger lock is held.

Pure validation/record helpers and turn helpers live in ``orchestration/``
submodules and are re-exported here so existing callers and patch targets keep
the exact same symbol identities.
"""

from __future__ import annotations

from pathlib import Path
from synodx.policy.lifecycle.semantic_checkpoint_policy import (
    SemanticCheckpointPolicyError,
    _normalize_recent_failed_fingerprints,
)
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    ApprovalError,
    ROTATION_PREPARATORY_REASON,
    resolve_rotation_handoff,
    validate_rotation_envelope,
)
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, iter_active_turns
from synodx.orchestration.sessions.session_context_snapshot import build_session_context_snapshot
from synodx.orchestration.sessions.session_thread_handoff import (
    MAX_SUMMARY_BYTES,
    SessionHandoffError,
    validate_serialized_handoff_bytes,
)
from synodx.storage.ledgers.store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    commit_rotation_intent,
    list_pending_rotation_intents,
    read_execution_anchor,
    read_rotation_intent,
    record_semantic_checkpoint,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.orchestration.sessions.session_rotation_validation import (
    _ACTIVE_OLD_STATUSES,
    SessionRotationError,
    _normalize_worktree,
    _verify_intent_ledger_path,
    _verify_injected_stop_proof,
    _expected_attempt_id,
    _prepare_checkpoint,
    _validate_old_session,
    _derive_rotation_id,
    _deterministic_ids,
    _build_intent_record,
    _wrap_store_error,
)
from synodx.orchestration.sessions.session_rotation_turn_helpers import _checked_enqueue_result

from synodx.orchestration.sessions.session_rotation_helpers import (
    _abort_rotation,
    _build_rotation_envelope,
    _read_session_snapshot,
    _record_aborted_conflict,
    _sync_rotation_preparatory,
    reconcile_rotation_intent,
    lookup_existing_rotation_intent,
)

from synodx.orchestration.sessions import (
    session_rotation_helpers as _session_rotation_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _reconcile_completed_preparatory(project_root, session_ledger_path) -> list[dict]:
    """补齐意图/回合两存储间遗留的 completed 预备标记清理（幂等、只动合格回合）。"""
    try:
        turns = iter_active_turns(project_root)
    except (TaskTurnError, OSError, ValueError):
        return
    for turn in turns:
        if turn.get("pause_reason") != ROTATION_PREPARATORY_REASON:
            continue
        try:
            # 可信解析器核对同项目/同账本外的身份、阶段、envelope 与原文。
            resolved = resolve_rotation_handoff(
                project_root, turn, allowed_stages=("completed",))
        except ApprovalError:
            continue
        if not isinstance(resolved, dict):
            continue
        intent = resolved["intent"]
        try:
            _verify_intent_ledger_path(intent, session_ledger_path)
        except SessionRotationError:
            continue
        _sync_rotation_preparatory(project_root, intent)
    return []


def reconcile_pending_rotations(project_root, session_ledger_path, *,
                                current_head=None, current_lease_epoch=None,
                                turn_enqueue_fn=None) -> list[dict]:
    """Reconcile every pending rotation regardless of the rotation policy toggle."""
    try:
        pending = list_pending_rotation_intents(project_root)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    results = []
    for item in pending:
        try:
            results.append(reconcile_rotation_intent(
                project_root, session_ledger_path, item.get("rotation_id"),
                current_head=current_head, current_lease_epoch=current_lease_epoch,
                approval_valid=True, turn_enqueue_fn=turn_enqueue_fn))
        except SessionRotationError as error:
            if error.code != "old_session_not_active":
                raise
            results.append(_abort_rotation(
                project_root, session_ledger_path, item,
                "old_session_already_superseded"))
    results.extend(_reconcile_completed_preparatory(project_root, session_ledger_path) or [])
    return results


def recover_aborted_rotation(project_root, session_ledger_path, rotation_id: str, *,
                             actor_role: str) -> dict:
    """Owner-only explicit recovery making the old session clean resumable."""
    if actor_role != "owner":
        raise SessionRotationError("owner_required")
    try:
        intent = read_rotation_intent(project_root, rotation_id)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    if intent is None:
        raise SessionRotationError("rotation_intent_not_found")
    if intent.get("stage") != "aborted_conflict":
        raise SessionRotationError("rotation_not_aborted")
    _verify_intent_ledger_path(intent, session_ledger_path)
    old_id = str(intent.get("old_session_id") or "")
    new_id = str(intent.get("new_session_id") or "")
    path = Path(session_ledger_path)
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        sessions = ledger["sessions"]
        old = sessions.get(old_id)
        if not isinstance(old, dict):
            raise SessionRotationError("old_session_not_found")
        if old.get("superseded_by") not in (None, new_id):
            raise SessionRotationError("old_session_superseded_by_another_rotation")
        changed = False
        if old.get("status") != "resumable":
            old["status"] = "resumable"
            changed = True
        for key in ("superseded_by", "superseded"):
            if key in old:
                old.pop(key)
                changed = True
        new = sessions.get(new_id)
        if isinstance(new, dict) and new.get("supersedes_session_id") == old_id:
            sessions.pop(new_id, None)
            ledger["links"] = [link for link in ledger["links"]
                               if new_id not in link["sessions"]]
            changed = True
        if changed:
            save_session_ledger(path, ledger)
    result = dict(intent)
    result["recovered"] = True
    result["old_session_status"] = "resumable"
    return result


def _validate_retry_nonce(project_root, seed: dict, retry_nonce: int) -> None:
    if type(retry_nonce) is not int or retry_nonce < 0:
        raise SessionRotationError("invalid_retry_nonce")
    if not retry_nonce:
        return
    previous = _derive_rotation_id(None, **seed, retry_nonce=retry_nonce - 1)
    try:
        intent = read_rotation_intent(project_root, previous)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    metadata = intent.get("metadata") if isinstance(intent, dict) else None
    if (not isinstance(intent, dict) or intent.get("stage") != "aborted_conflict"
            or not isinstance(metadata, dict)
            or metadata.get("conflict_reason") not in
            ("undelivered_messages_pending", "pending_start_intents")):
        raise SessionRotationError("invalid_retry_nonce")


def plan_and_commit_session_rotation(
        project_root, session_ledger_path, old_session_id, anchor_id,
        checkpoint_data, stop_proof, new_permission_set, expected_head,
        worktree_path, lease_epoch=None, rotation_id=None, approval_valid=True,
        external_manifest_ref=None, turn_enqueue_fn=None,
        expected_attempt_id=None, *, instruction_paths=None,
        skill_manifest_path=None, policy_digest=None) -> dict:
    """Preserve the original session rotation API."""
    return _plan_and_commit_rotation_impl(
        project_root, session_ledger_path, old_session_id, anchor_id,
        checkpoint_data, stop_proof, new_permission_set, expected_head,
        worktree_path, lease_epoch, rotation_id, approval_valid,
        external_manifest_ref, turn_enqueue_fn, expected_attempt_id,
        recent_failed_fingerprints=None, require_drained_messages=False, retry_nonce=0,
        instruction_paths=instruction_paths, skill_manifest_path=skill_manifest_path,
        policy_digest=policy_digest)


def plan_and_commit_proactive_rotation(
        project_root, session_ledger_path, old_session_id, anchor_id,
        checkpoint_data, stop_proof, new_permission_set, expected_head,
        worktree_path, lease_epoch=None, rotation_id=None, approval_valid=True,
        external_manifest_ref=None, turn_enqueue_fn=None, expected_attempt_id=None, *,
        recent_failed_fingerprints=None, require_drained_messages=False, retry_nonce=0) -> dict:
    """Plan a proactive rotation with explicit drain and retry controls."""
    return _plan_and_commit_rotation_impl(
        project_root, session_ledger_path, old_session_id, anchor_id,
        checkpoint_data, stop_proof, new_permission_set, expected_head,
        worktree_path, lease_epoch, rotation_id, approval_valid,
        external_manifest_ref, turn_enqueue_fn, expected_attempt_id,
        recent_failed_fingerprints=recent_failed_fingerprints,
        require_drained_messages=require_drained_messages, retry_nonce=retry_nonce)


def _plan_and_commit_rotation_impl(
        project_root, session_ledger_path, old_session_id, anchor_id,
        checkpoint_data, stop_proof, new_permission_set, expected_head,
        worktree_path, lease_epoch=None, rotation_id=None, approval_valid=True,
        external_manifest_ref=None, turn_enqueue_fn=None,
        expected_attempt_id=None, recent_failed_fingerprints=None,
        require_drained_messages=False, retry_nonce=0, *, instruction_paths=None,
        skill_manifest_path=None, policy_digest=None) -> dict:
    """Pre-check, commit the Store intent atomically, then reconcile idempotently."""
    expected_attempt = _expected_attempt_id(
        checkpoint_data, expected_attempt_id=expected_attempt_id)
    if not _verify_injected_stop_proof(
            stop_proof, expected_attempt_id=expected_attempt,
            expected_lease_epoch=lease_epoch, expected_worktree=worktree_path,
            expected_session_id=old_session_id):
        raise SessionRotationError("stop_proof_unproven")
    checkpoint = _prepare_checkpoint(checkpoint_data)
    old_session = _read_session_snapshot(session_ledger_path, old_session_id)
    target_permission = _validate_old_session(
        old_session, old_session_id, new_permission_set, checkpoint)
    fingerprints = (checkpoint.get("failed_fingerprints")
                    if recent_failed_fingerprints is None else recent_failed_fingerprints)
    seed = dict(old_session_id=old_session_id, anchor_id=anchor_id,
        checkpoint_id=checkpoint.get("checkpoint_id"), expected_head=expected_head,
        worktree_path=worktree_path, lease_epoch=lease_epoch,
        new_permission_set=target_permission,
        recent_fingerprints_digest=canonical_digest(
            _normalize_recent_failed_fingerprints(fingerprints)))
    if rotation_id and retry_nonce:
        raise SessionRotationError("invalid_retry_nonce")
    _validate_retry_nonce(project_root, seed, retry_nonce)
    rid = _derive_rotation_id(rotation_id, **seed, retry_nonce=retry_nonce)
    new_session_id, new_turn_id = _deterministic_ids(rid)
    snapshot = build_session_context_snapshot(
        project_root, instruction_paths=instruction_paths, skill_manifest_path=skill_manifest_path,
        role_permission_set=target_permission, policy_digest=policy_digest)
    base_intent = _build_intent_record(
        context_fingerprint=snapshot["context_fingerprint"],
        skill_bindings_digest=snapshot["skill_bindings_digest"],
        rotation_id=rid, project_id=old_session.get("project_id"),
        old_session_id=old_session_id, new_session_id=new_session_id,
        new_turn_id=new_turn_id, anchor_id=anchor_id,
        execution_anchor_digest=checkpoint.get("execution_anchor_digest"),
        checkpoint_id=checkpoint.get("checkpoint_id"),
        expected_head=expected_head, worktree_path=worktree_path,
        lease_epoch=lease_epoch, new_permission_set=target_permission,
        handoff_envelope=None, session_ledger_path=session_ledger_path,
        require_drained_messages=require_drained_messages)
    if checkpoint.get("workspace_head") != expected_head:
        return _record_aborted_conflict(project_root, base_intent, "head_mismatch")
    if approval_valid is not True:
        return _record_aborted_conflict(project_root, base_intent, "approval_denied")
    try:
        anchor = read_execution_anchor(project_root, anchor_id)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    if anchor is None:
        raise SessionRotationError("execution_anchor_not_found")
    if anchor.get("superseded_by") is not None or anchor.get("superseded") is True:
        raise SessionRotationError("execution_anchor_superseded")
    if anchor.get("project_id") != old_session.get("project_id"):
        raise SessionRotationError("project_mismatch")
    if checkpoint.get("anchor_id") != anchor.get("anchor_id"):
        raise SessionRotationError("checkpoint_anchor_mismatch")
    if anchor.get("execution_anchor_digest") != checkpoint.get("execution_anchor_digest"):
        raise SessionRotationError("execution_anchor_digest_mismatch")
    try:
        envelope = _build_rotation_envelope(
            project_root, rid, anchor, checkpoint, external_manifest_ref,
            recent_failed_fingerprints, bool(require_drained_messages))
        validate_rotation_envelope(envelope)
        validate_serialized_handoff_bytes(envelope, MAX_SUMMARY_BYTES)
    except (SemanticCheckpointPolicyError, SessionHandoffError, ApprovalError) as error:
        raise SessionRotationError(
            getattr(error, "code", "handoff_envelope_invalid")) from error
    intent = {**base_intent, "handoff_envelope": envelope, "stage": "committed"}
    try:
        record_semantic_checkpoint(project_root, checkpoint)
        commit_rotation_intent(project_root, intent)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    return reconcile_rotation_intent(
        project_root, session_ledger_path, rid, current_head=expected_head,
        current_lease_epoch=lease_epoch, approval_valid=approval_valid,
        turn_enqueue_fn=turn_enqueue_fn)


install_facade_bridge(__name__, (_session_rotation_helpers,))
