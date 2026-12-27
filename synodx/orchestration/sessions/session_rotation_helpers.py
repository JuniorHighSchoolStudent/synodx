"""Extracted submodule ``session_rotation_helpers`` from ``session_rotation_coordinator.py``."""

from __future__ import annotations

import copy
import time
from pathlib import Path
from synodx.policy.lifecycle.semantic_checkpoint_policy import (
    SemanticCheckpointPolicyError,
    build_checkpoint_handoff_envelope,
    _open_finding_ids,
)
from synodx.orchestration.mobile.mobile_task_turn_approval import ROTATION_PREPARATORY_REASON
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    cancel_task_turn,
    get_task_turn,
    update_task_turn,
)
from synodx.storage.ledgers.store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    advance_rotation_intent_stage,
    commit_rotation_intent,
    read_rotation_intent,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_bytes,
    canonical_digest,
    canonical_json,
)
from synodx.orchestration.sessions.session_rotation_validation import (
    SessionRotationError,
    _verify_intent_ledger_path,
    _old_session_is_active,
    _is_confirmed_ledger_compensation,
    _stage_metadata,
    _aborted_metadata,
    _wrap_store_error,
    _conflict_reason,
)
from synodx.orchestration.sessions.session_rotation_turn_helpers import (
    _new_session_record,
    _drain_conflict,
    _inherit_rotation_links,
    _call_turn_enqueue,
    _default_enqueue_rotation,
    _verify_rotation_turn_for_completion,
)


def lookup_existing_rotation_intent(project_root, *, rotation_id=None, **expected) -> dict | None:
    """Read an existing intent and reject any supplied identity mismatch."""
    if not isinstance(rotation_id, str) or not rotation_id.strip():
        return None
    try:
        intent = read_rotation_intent(project_root, rotation_id.strip())
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    if intent is None:
        return None
    if "session_id" in expected:
        expected["old_session_id"] = expected.pop("session_id")
    required = ("old_session_id", "anchor_id", "checkpoint_id", "expected_head")
    if any(key not in expected for key in required):
        raise SessionRotationError("rotation_identity_incomplete")
    for key, value in expected.items():
        if key not in intent or intent[key] != value:
            raise SessionRotationError("rotation_intent_conflict")
    return {**intent, "deduplicated": True}


def _manifest_ref(project_root, rotation_id, checkpoint, fingerprints) -> dict:
    if Path(rotation_id).name != rotation_id or rotation_id in (".", ".."):
        raise SessionRotationError("invalid_rotation_id")
    findings = checkpoint.get("open_findings", [])
    body = {
        "schema": "rotation-manifest/1", "rotation_id": rotation_id,
        "open_gaps": copy.deepcopy(checkpoint.get("open_gaps", [])),
        "open_findings": copy.deepcopy(findings),
        "open_finding_ids": _open_finding_ids(findings),
        "failed_fingerprints": copy.deepcopy(fingerprints),
    }
    digest = canonical_digest(body)
    body["sha256"] = digest
    relative = Path("rotation-manifests") / (rotation_id + ".json")
    atomic_write_bytes(resolve_project_runtime_dir(project_root) / relative,
                       canonical_json(body).encode("utf-8"))
    return {"ref": relative.as_posix(), "sha256": digest,
            "open_finding_ids": body["open_finding_ids"]}


def _build_rotation_envelope(project_root, rotation_id, anchor, checkpoint,
                             external_manifest_ref, fingerprints, automatic):
    kwargs = {"external_manifest_ref": external_manifest_ref,
              "recent_failed_fingerprints": fingerprints}
    try:
        return build_checkpoint_handoff_envelope(anchor, checkpoint, **kwargs)
    except SemanticCheckpointPolicyError as error:
        if error.code != "handoff_envelope_exceeds_limit" or not automatic or external_manifest_ref:
            raise
    full_fingerprints = (checkpoint.get("failed_fingerprints", [])
                         if fingerprints is None else fingerprints)
    kwargs["external_manifest_ref"] = _manifest_ref(
        project_root, rotation_id, checkpoint, full_fingerprints)
    return build_checkpoint_handoff_envelope(anchor, checkpoint, **kwargs)


def _read_session_snapshot(ledger_path, old_session_id: str) -> dict | None:
    path = Path(ledger_path)
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        session = ledger["sessions"].get(old_session_id)
        return copy.deepcopy(session) if isinstance(session, dict) else None


def _record_aborted_conflict(project_root, intent: dict, reason: str) -> dict:
    try:
        commit_rotation_intent(project_root, intent)
        return advance_rotation_intent_stage(
            project_root, intent["rotation_id"], "aborted_conflict",
            metadata=_aborted_metadata(reason))
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error


def _mark_ledger_rotation(ledger_path, intent: dict, *, require_drained_messages=False) -> None:
    path = Path(ledger_path)
    old_id, new_id = str(intent.get("old_session_id") or ""), str(intent.get("new_session_id") or "")
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        sessions = ledger["sessions"]
        if require_drained_messages:
            reason = _drain_conflict(ledger, old_id, int(time.time()))
            if reason:
                raise SessionRotationError(reason)
        old = sessions.get(old_id)
        if not isinstance(old, dict):
            raise SessionRotationError("old_session_not_found")
        changed = False
        if old.get("status") != "superseded" or old.get("superseded_by") != new_id:
            if not _old_session_is_active(old):
                raise SessionRotationError("old_session_not_active")
            old["status"] = "superseded"
            old["superseded"] = True
            old["superseded_by"] = new_id
            old["rotation_meta"] = {
                "rotation_id": intent.get("rotation_id"),
                "new_session_id": new_id,
                "new_turn_id": intent.get("new_turn_id"),
                "anchor_id": intent.get("anchor_id"),
                "checkpoint_id": intent.get("checkpoint_id"),
            }
            changed = True
        if new_id not in sessions:
            sessions[new_id] = _new_session_record(intent, old)
            changed = True
        if _inherit_rotation_links(ledger, old_id, new_id):
            changed = True
        if changed:
            save_session_ledger(path, ledger)


def _compensate_ledger(ledger_path, intent: dict, reason: str) -> None:
    path = Path(ledger_path)
    old_id = str(intent.get("old_session_id") or "")
    new_id = str(intent.get("new_session_id") or "")
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        sessions = ledger["sessions"]
        old = sessions.get(old_id)
        changed = False
        marked = isinstance(old, dict) and (
            old.get("superseded_by") == new_id
            or (old.get("superseded") is True and old.get("superseded_by") == new_id))
        new = sessions.get(new_id)
        if isinstance(new, dict) and new.get("supersedes_session_id") == old_id:
            sessions.pop(new_id, None)
            ledger["links"] = [link for link in ledger["links"]
                               if new_id not in link["sessions"]]
            changed = True
        if marked:
            old["status"] = "resumable"
            old.pop("superseded_by", None)
            old.pop("superseded", None)
            old["compensation_reason"] = reason
            changed = True
        if changed:
            save_session_ledger(path, ledger)


def _cancel_rotation_turn_if_present(project_root, intent: dict, reason: str) -> None:
    turn_id = str(intent.get("new_turn_id") or "").strip()
    if not turn_id:
        return
    try:
        existing = get_task_turn(project_root, turn_id, strict_corrupt=True)
    except (TaskTurnError, OSError, ValueError) as error:
        raise SessionRotationError("rotation_turn_cancel_unverifiable") from error
    if existing is None:
        return
    if not isinstance(existing, dict):
        return
    if existing.get("rotation_id") != intent.get("rotation_id"):
        return
    status = existing.get("status")
    if status in ("cancelled", "canceled"):
        return
    if status in ("completed", "failed"):
        return
    cancel_task_turn(project_root, turn_id, reason=f"rotation_aborted:{reason}")


def _abort_rotation(project_root, ledger_path, intent: dict, reason: str) -> dict:
    _compensate_ledger(ledger_path, intent, reason)
    _cancel_rotation_turn_if_present(project_root, intent, reason)
    try:
        return advance_rotation_intent_stage(
            project_root, intent["rotation_id"], "aborted_conflict",
            metadata=_aborted_metadata(reason))
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error


def _advance_stage(project_root, rotation_id: str, target: str, intent: dict,
                   *, extra_metadata: dict | None = None) -> dict:
    metadata = _stage_metadata(intent)
    if extra_metadata:
        metadata.update(extra_metadata)
    try:
        return advance_rotation_intent_stage(
            project_root, rotation_id, target, metadata=metadata)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error


def _read_existing_rotation_turn(project_root, turn_id: str, intent: dict):
    """读取并核对同轮换回合；读取异常向上传播，不伪装成回合缺失。"""
    existing = get_task_turn(project_root, turn_id, strict_corrupt=True)
    if existing is None:
        return None
    if existing.get("rotation_id") != intent.get("rotation_id"):
        return None
    return existing


def _read_rotation_turn_for_completion(project_root, turn_id: str) -> dict | None:
    """严格读取待完成回合；读取失败保持可重试，不误判为回合缺失。"""
    try:
        return get_task_turn(project_root, turn_id, strict_corrupt=True)
    except (TaskTurnError, OSError, ValueError) as error:
        raise SessionRotationError("rotation_turn_unverifiable") from error


def _sync_rotation_preparatory(project_root, intent: dict) -> None:
    """意图 completed 后可重入地清除预备标记，回合进入原审批过期/调度合同。

    只改 pause_reason，绝不触碰 approval_expires_at / approval_digest 等授权字段。
    """
    if intent.get("stage") != "completed":
        return
    turn_id = str(intent.get("new_turn_id") or "")
    try:
        existing = _read_existing_rotation_turn(project_root, turn_id, intent)
    except (TaskTurnError, OSError, ValueError) as error:
        # 暂时读失败必须显式报同步失败，不能吞掉后让预备标记永留。
        raise SessionRotationError("rotation_preparatory_sync_failed") from error
    if not isinstance(existing, dict) \
            or existing.get("pause_reason") != ROTATION_PREPARATORY_REASON:
        return
    try:
        update_task_turn(project_root, turn_id, {"pause_reason": None})
    except (TaskTurnError, OSError, ValueError) as error:
        raise SessionRotationError("rotation_preparatory_sync_failed") from error


def reconcile_rotation_intent(project_root, session_ledger_path, rotation_id: str, *,
                              current_head=None, current_lease_epoch=None,
                              approval_valid=True, turn_enqueue_fn=None) -> dict:
    """Advance one rotation intent idempotently through the crash-safe stages."""
    try:
        intent = read_rotation_intent(project_root, rotation_id)
    except ProjectSemanticStoreError as error:
        raise _wrap_store_error(error) from error
    if intent is None:
        raise SessionRotationError("rotation_intent_not_found")
    for _ in range(5):
        stage = intent.get("stage")
        if stage in ("completed", "aborted_conflict"):
            if stage == "completed":
                _sync_rotation_preparatory(project_root, intent)
            return intent
        _verify_intent_ledger_path(intent, session_ledger_path)
        if stage == "committed":
            reason = _conflict_reason(
                intent, current_head=current_head,
                current_lease_epoch=current_lease_epoch, approval_valid=approval_valid)
            if reason is not None:
                return _abort_rotation(project_root, session_ledger_path, intent, reason)
            try:
                _mark_ledger_rotation(
                    session_ledger_path, intent,
                    require_drained_messages=bool(intent.get("require_drained_messages")))
            except SessionRotationError as error:
                if error.code not in ("undelivered_messages_pending", "pending_start_intents"):
                    raise
                return _abort_rotation(project_root, session_ledger_path, intent, error.code)
            intent = _advance_stage(project_root, rotation_id, "ledger_marked", intent)
            continue
        if stage == "ledger_marked":
            old_session = _read_session_snapshot(
                session_ledger_path, str(intent.get("old_session_id") or ""))
            if not isinstance(old_session, dict):
                raise SessionRotationError("rotation_ledger_unverifiable")
            if old_session.get("superseded_by") != intent.get("new_session_id"):
                if not _is_confirmed_ledger_compensation(intent, old_session):
                    raise SessionRotationError("rotation_ledger_unverifiable")
                return _abort_rotation(
                    project_root, session_ledger_path, intent, "compensation_in_progress")
            reason = _conflict_reason(
                intent, current_head=current_head,
                current_lease_epoch=current_lease_epoch, approval_valid=approval_valid)
            if reason is not None:
                return _abort_rotation(project_root, session_ledger_path, intent, reason)
            try:
                if callable(turn_enqueue_fn):
                    _call_turn_enqueue(turn_enqueue_fn, project_root, intent)
                else:
                    _default_enqueue_rotation(project_root, intent)
            except SessionRotationError as error:
                return _abort_rotation(
                    project_root, session_ledger_path, intent, error.code)
            intent = _advance_stage(
                project_root, rotation_id, "turn_enqueued", intent,
                extra_metadata={"enqueue_invoked": True})
            continue
        if stage == "turn_enqueued":
            turn_id = str(intent.get("new_turn_id") or "")
            metadata = intent.get("metadata")
            marker = isinstance(metadata, dict) and metadata.get("enqueue_invoked") is True
            existing = _read_rotation_turn_for_completion(project_root, turn_id)
            if existing is None and not marker:
                if callable(turn_enqueue_fn):
                    _call_turn_enqueue(turn_enqueue_fn, project_root, intent)
                else:
                    _default_enqueue_rotation(project_root, intent)
                existing = _read_rotation_turn_for_completion(project_root, turn_id)
            if existing is None:
                # 已调用却缺失不得重调或完成；未调用则保留可重试状态。
                raise SessionRotationError("rotation_turn_missing")
            try:
                _verify_rotation_turn_for_completion(project_root, existing)
            except SessionRotationError as error:
                if error.code == "rotation_turn_unverifiable":
                    raise
                return _abort_rotation(
                    project_root, session_ledger_path, intent, error.code)
            advanced = _advance_stage(project_root, rotation_id, "completed", intent)
            _sync_rotation_preparatory(project_root, advanced)
            return advanced
        raise SessionRotationError("invalid_rotation_stage")
    return intent
