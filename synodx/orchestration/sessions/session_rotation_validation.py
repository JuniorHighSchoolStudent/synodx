"""Layer 4: pure validation and record-building helpers for session rotation.

These helpers hold no mutable coordinator state; the coordinator re-exports
them as its public/internal module globals for compatibility and patching.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from synodx.policy.lifecycle.semantic_checkpoint_policy import SemanticCheckpointPolicyError, normalize_semantic_checkpoint
from synodx.orchestration.sessions.session_intent_consumer import INTENT_ALLOWED_PERMISSIONS
from synodx.orchestration.sessions.session_thread_handoff import SessionHandoffError, normalize_permission_set, permission_rank
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError

_ACTIVE_OLD_STATUSES = frozenset({"active", "resumable"})


class SessionRotationError(ValueError):
    """Session rotation contract violation with a stable ``code``."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


def _normalize_worktree(value: object) -> str | None:
    if value is None:
        return None
    try:
        text = os.fspath(value)
    except TypeError:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        resolved = Path(text).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        resolved = Path(os.path.abspath(text))
    return os.path.normcase(os.fspath(resolved))


def _verify_intent_ledger_path(intent: dict, session_ledger_path) -> None:
    recorded = _normalize_worktree(intent.get("session_ledger_path"))
    if recorded is None:
        return
    actual = _normalize_worktree(session_ledger_path)
    if actual is None or actual != recorded:
        raise SessionRotationError("rotation_ledger_mismatch")


def _verify_injected_stop_proof(
        stop_proof, *, expected_attempt_id, expected_lease_epoch=None,
        expected_worktree=None, expected_session_id=None) -> bool:
    """Pure field validation of an injected stop proof (no Layer 5 import)."""
    if not isinstance(stop_proof, dict):
        return False
    if not isinstance(expected_attempt_id, str) or not expected_attempt_id.strip():
        return False
    if stop_proof.get("qualified_stop_proven") is not True:
        return False
    checked = stop_proof.get("checked_count")
    if isinstance(checked, bool):
        return False
    try:
        checked_count = int(checked or 0)
    except (TypeError, ValueError):
        return False
    if checked_count < 1:
        return False
    if stop_proof.get("attempt_id") != expected_attempt_id:
        return False
    owner = stop_proof.get("owner_pid")
    if isinstance(owner, bool) or type(owner) is not int or owner <= 0:
        return False
    if stop_proof.get("reason") == "launch_record_missing":
        return False
    if expected_lease_epoch is not None:
        if stop_proof.get("lease_epoch") != expected_lease_epoch:
            return False
    if expected_worktree is not None:
        actual = _normalize_worktree(stop_proof.get("worktree_path"))
        wanted = _normalize_worktree(expected_worktree)
        if actual is None or wanted is None or actual != wanted:
            return False
    proof_sid = stop_proof.get("session_id")
    if not (isinstance(proof_sid, str) and proof_sid.strip()):
        identity = stop_proof.get("bound_identity")
        if isinstance(identity, dict):
            proof_sid = identity.get("session_id")
    if (isinstance(proof_sid, str) and proof_sid.strip()
            and isinstance(expected_session_id, str) and expected_session_id.strip()
            and proof_sid.strip() != expected_session_id.strip()):
        return False
    return True


def _expected_attempt_id(checkpoint_data, stop_proof=None, *,
                         expected_attempt_id=None) -> str | None:
    del stop_proof
    cp_attempt = None
    if isinstance(checkpoint_data, dict):
        value = checkpoint_data.get("attempt_id")
        if isinstance(value, str) and value.strip():
            cp_attempt = value.strip()
    explicit = None
    if isinstance(expected_attempt_id, str) and expected_attempt_id.strip():
        explicit = expected_attempt_id.strip()
    if cp_attempt and explicit and cp_attempt != explicit:
        return None
    return cp_attempt or explicit


def _old_session_is_active(old_session: dict) -> bool:
    raw_status = old_session.get("status")
    status = raw_status.strip().lower() if isinstance(raw_status, str) else raw_status
    if status in _ACTIVE_OLD_STATUSES:
        return True
    if raw_status is not None:
        return False
    return (not old_session.get("superseded_by")
            and old_session.get("superseded") is not True
            and old_session.get("closed_at") is None)


def _prepare_checkpoint(checkpoint_data) -> dict:
    try:
        return normalize_semantic_checkpoint(checkpoint_data)
    except SemanticCheckpointPolicyError as error:
        raise SessionRotationError(
            getattr(error, "code", "invalid_semantic_checkpoint")) from error


def _is_confirmed_ledger_compensation(intent: dict, old_session: dict) -> bool:
    if old_session.get("superseded_by") == intent.get("new_session_id"):
        return False
    if _normalize_worktree(intent.get("session_ledger_path")) is not None:
        return True
    meta = old_session.get("rotation_meta")
    return isinstance(meta, dict) and meta.get("rotation_id") == intent.get("rotation_id")


def _validate_old_session(old_session, old_session_id: str,
                          new_permission_set, checkpoint_data) -> str:
    if old_session is None:
        raise SessionRotationError("old_session_not_found")
    raw_project = checkpoint_data.get("project_id") if isinstance(checkpoint_data, dict) else None
    if isinstance(raw_project, str) and raw_project.strip():
        if old_session.get("project_id") != raw_project.strip():
            raise SessionRotationError("project_mismatch")
    if not isinstance(checkpoint_data, dict) or checkpoint_data.get("session_id") != old_session_id:
        raise SessionRotationError("checkpoint_session_mismatch")
    if not _old_session_is_active(old_session):
        raise SessionRotationError("old_session_not_active")
    if old_session.get("superseded_by") or old_session.get("superseded") is True:
        raise SessionRotationError("old_session_not_active")
    try:
        target = normalize_permission_set(new_permission_set)
    except SessionHandoffError as error:
        raise SessionRotationError(error.code or "unknown_permission_set") from error
    if target not in INTENT_ALLOWED_PERMISSIONS:
        raise SessionRotationError("unsupported_permission_set")
    try:
        old_rank = permission_rank(old_session.get("permission_set"))
    except SessionHandoffError as error:
        raise SessionRotationError(error.code or "unknown_permission_set") from error
    if permission_rank(target) > old_rank:
        raise SessionRotationError("permission_escalation_denied")
    return target


def _derive_rotation_id(rotation_id, *, old_session_id, anchor_id, checkpoint_id,
                        expected_head, worktree_path, lease_epoch,
                        new_permission_set, recent_fingerprints_digest=None,
                        retry_nonce=0) -> str:
    if isinstance(rotation_id, str) and rotation_id.strip():
        return rotation_id.strip()
    seed = {
        "old_session_id": str(old_session_id),
        "anchor_id": str(anchor_id),
        "checkpoint_id": str(checkpoint_id),
        "expected_head": str(expected_head),
        "worktree_path": str(worktree_path),
        "lease_epoch": lease_epoch,
        "new_permission_set": str(new_permission_set),
    }
    if recent_fingerprints_digest is not None:
        seed["recent_fingerprints_digest"] = recent_fingerprints_digest
    if retry_nonce:
        seed["retry_nonce"] = retry_nonce
    text = json.dumps(seed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "rot-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _deterministic_ids(rotation_id: str) -> tuple[str, str]:
    session_digest = hashlib.sha256(rotation_id.encode("utf-8")).hexdigest()[:12]
    turn_key = ("intent:" + rotation_id).encode("utf-8")
    turn_digest = hashlib.sha256(turn_key).hexdigest()[:12]
    return "rot-" + session_digest, "turn-" + turn_digest


def _build_intent_record(*, rotation_id, project_id, old_session_id, new_session_id,
                         new_turn_id, anchor_id, execution_anchor_digest,
                         checkpoint_id, expected_head, worktree_path, lease_epoch,
                         new_permission_set, handoff_envelope, context_fingerprint, skill_bindings_digest,
                         session_ledger_path=None, require_drained_messages=False) -> dict:
    record = {
        "rotation_id": rotation_id,
        "project_id": project_id,
        "old_session_id": old_session_id,
        "new_session_id": new_session_id,
        "new_turn_id": new_turn_id,
        "anchor_id": anchor_id,
        "execution_anchor_digest": execution_anchor_digest,
        "checkpoint_id": checkpoint_id,
        "expected_head": expected_head,
        "worktree_path": str(worktree_path),
        "lease_epoch": lease_epoch,
        "new_permission_set": new_permission_set,
        "context_fingerprint": context_fingerprint,
        "skill_bindings_digest": skill_bindings_digest,
        "handoff_envelope": handoff_envelope,
        "stage": "committed",
        "require_drained_messages": bool(require_drained_messages),
    }
    if session_ledger_path is not None:
        normalized = _normalize_worktree(session_ledger_path)
        if normalized is not None:
            record["session_ledger_path"] = normalized
    return record


def _stage_metadata(intent: dict) -> dict:
    return {
        "rotation_id": intent.get("rotation_id"),
        "old_session_id": intent.get("old_session_id"),
        "new_session_id": intent.get("new_session_id"),
        "new_turn_id": intent.get("new_turn_id"),
    }


def _aborted_metadata(reason: str) -> dict:
    return {"conflict_reason": reason, "compensation_reason": reason, "reason": reason}


def _wrap_store_error(error: ProjectSemanticStoreError) -> SessionRotationError:
    return SessionRotationError(getattr(error, "code", "rotation_store_error"))


def _conflict_reason(intent: dict, *, current_head=None,
                     current_lease_epoch=None, approval_valid=True) -> str | None:
    if approval_valid is not True:
        return "approval_denied"
    if current_head is not None and current_head != intent.get("expected_head"):
        return "head_drift"
    if current_lease_epoch is not None and current_lease_epoch != intent.get("lease_epoch"):
        return "lease_epoch_changed"
    return None
