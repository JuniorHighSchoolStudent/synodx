"""Layer 3: project SQLite persistence for execution anchors and checkpoints.

Read-only queries are zero-create; controlled mutations are single-writer and
always persist with publish=False so project roots remain untouched.
"""

from __future__ import annotations

import copy
import re
import sqlite3
from synodx.policy.lifecycle.semantic_checkpoint_policy import (
    ROTATION_INTENT_SCHEMA,
    normalize_execution_anchor,
    normalize_semantic_checkpoint,
)
from synodx.storage.store.store import ensure_project_store_initialized, resolve_project_store
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.store.store_transactions import mutate_managed_transaction

from synodx.storage.ledgers.store_semantic_checkpoint_helpers import (
    ProjectSemanticStoreError,
    _ROTATION_TRANSITIONS,
    _activation_project_id,
    _activation_result,
    _activation_store,
    _classify_activation,
    _corrupt,
    _read_state_data,
    _records,
    _state_data,
    list_execution_anchors,
    read_execution_anchor,
    list_semantic_checkpoints,
    read_latest_semantic_checkpoint,
    read_rotation_intent,
    list_pending_rotation_intents,
    read_rotation_activation,
)

from synodx.storage.ledgers import (
    store_semantic_checkpoint_helpers as _store_semantic_checkpoint_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def sync_rotation_activation(target=None, project_id=None, enabled=False, *,
                             store=None) -> dict:
    """Enforce the zero-create rotation activation state machine."""
    if isinstance(project_id, bool):
        if isinstance(enabled, str) and enabled.strip():
            project_id, enabled = enabled, project_id
        elif enabled is False:
            project_id, enabled = None, project_id
    resolved = _activation_store(target, store)
    pid = _activation_project_id(resolved, project_id)
    enabled_flag = bool(enabled)
    try:
        data = _read_state_data(resolved)
    except (ProjectSemanticStoreError, ValueError, OSError, sqlite3.Error):
        return _activation_result(
            "ineligible", "activation_corrupt", pid, enabled=enabled_flag)
    if data is None:
        if enabled_flag:
            return _activation_result(
                "ineligible", "store_uninitialized", pid, enabled=True)
        return _activation_result("disabled", None, pid, enabled=False)
    action, result, record = _classify_activation(data, pid, enabled_flag)
    if action not in ("write_enable", "write_disable"):
        return result

    def apply(state, next_revision):
        del next_revision
        try:
            current = _state_data(state)
        except ProjectSemanticStoreError:
            return False, _activation_result(
                "ineligible", "activation_corrupt", pid, enabled=enabled_flag)
        current_action, current_result, current_record = _classify_activation(
            current, pid, enabled_flag)
        if current_action in ("write_enable", "write_disable"):
            current["rotation_activation"] = copy.deepcopy(current_record)
            return True, current_result
        return False, current_result

    try:
        return mutate_managed_transaction(
            resolved, apply, publish=False, existing_only=True)
    except (ProjectSemanticStoreError, ValueError, OSError, sqlite3.Error):
        return _activation_result(
            "ineligible", "activation_corrupt", pid, enabled=enabled_flag)


def _prepare_store(project_root, *, auto_init: bool):
    store = resolve_project_store(project_root)
    data = _read_state_data(store)
    if data is not None:
        return store
    if not auto_init:
        raise ProjectSemanticStoreError("project_store_uninitialized")
    ensure_project_store_initialized(store)
    if _read_state_data(store) is None:
        raise ProjectSemanticStoreError("project_store_uninitialized")
    return store


def _mutable_records(data: dict, key: str) -> list[dict]:
    raw = data.get(key)
    if raw is None:
        raw = []
        data[key] = raw
    if not isinstance(raw, list):
        raise _corrupt()
    return raw


def _verify_approval_receipt(anchor: dict, receipt: object) -> None:
    if not isinstance(receipt, dict):
        raise ProjectSemanticStoreError("plan_receipt_mismatch")
    digest = receipt.get("receipt_digest")
    anchor_digest = receipt.get("anchor_digest")
    if not isinstance(digest, str) or not digest.strip():
        raise ProjectSemanticStoreError("plan_receipt_mismatch")
    if not isinstance(anchor_digest, str) or not anchor_digest.strip():
        raise ProjectSemanticStoreError("plan_receipt_mismatch")
    status = receipt.get("status")
    if status is not None and status != "approved":
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "plan_receipt_not_approved")
    if receipt.get("superseded_by") is not None:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "plan_superseded")
    if receipt.get("superseded") is True:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "plan_superseded")
    for field in ("state", "plan_state", "ledger_state"):
        value = receipt.get(field)
        if value is not None and value != "approved":
            raise ProjectSemanticStoreError(
                "plan_receipt_mismatch", "plan_superseded")
    blockers = receipt.get("open_blocker_ids")
    if isinstance(blockers, list) and blockers:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "plan_receipt_open_blockers")
    body = {
        key: copy.deepcopy(value)
        for key, value in receipt.items() if key != "receipt_digest"
    }
    if canonical_digest(body) != digest:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "receipt_digest_mismatch")
    if anchor["plan_anchor_digest"] != anchor_digest:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "anchor_digest_mismatch")
    if anchor["plan_receipt_digest"] != digest:
        raise ProjectSemanticStoreError(
            "plan_receipt_mismatch", "plan_receipt_digest_mismatch")
    for field in ("plan_id", "plan_sha256", "base_commit"):
        if field in receipt and receipt.get(field) != anchor[field]:
            raise ProjectSemanticStoreError(
                "plan_receipt_mismatch", f"{field}_mismatch")


def _apply_owner_supplement(raw: object, owner_supplement_intent):
    if owner_supplement_intent is None:
        return raw
    if not isinstance(raw, dict):
        return raw
    merged = copy.deepcopy(raw)
    existing = merged.get("execution_roster_intent")
    if isinstance(existing, dict) and isinstance(owner_supplement_intent, dict):
        intent = copy.deepcopy(existing)
        intent.update(copy.deepcopy(owner_supplement_intent))
        merged["execution_roster_intent"] = intent
    else:
        merged["execution_roster_intent"] = copy.deepcopy(
            owner_supplement_intent)
    return merged


def _freeze_anchor_transaction(anchor: dict):
    def apply(state, next_revision):
        del next_revision
        data = _state_data(state)
        anchors = _mutable_records(data, "execution_anchors")
        for existing in anchors:
            if existing.get("anchor_id") != anchor["anchor_id"]:
                continue
            if (existing.get("execution_anchor_digest")
                    == anchor["execution_anchor_digest"]):
                return False, copy.deepcopy(existing)
            raise ProjectSemanticStoreError(
                "plan_receipt_mismatch", "execution_anchor_conflict")
        dirty = False
        for existing in anchors:
            if (existing.get("project_id") == anchor["project_id"]
                    and existing.get("plan_id") == anchor["plan_id"]
                    and existing.get("superseded_by") is None):
                existing["superseded_by"] = anchor["anchor_id"]
                dirty = True
        anchors.append(copy.deepcopy(anchor))
        return True, copy.deepcopy(anchor)

    return apply


def freeze_execution_anchor(project_root, anchor_data, *,
                            approval_receipt=None,
                            owner_supplement_intent=None,
                            auto_init: bool = True) -> dict:
    """Freeze an execution anchor after optional approval receipt verification."""
    raw = _apply_owner_supplement(
        copy.deepcopy(anchor_data), owner_supplement_intent)
    anchor = normalize_execution_anchor(raw)
    if approval_receipt is not None:
        _verify_approval_receipt(anchor, approval_receipt)
    store = _prepare_store(project_root, auto_init=auto_init)
    return mutate_managed_transaction(
        store, _freeze_anchor_transaction(anchor), publish=False)


def record_semantic_checkpoint(project_root, checkpoint_data, *,
                               auto_init: bool = True) -> dict:
    """Record one checkpoint against an active matching execution anchor."""
    checkpoint = normalize_semantic_checkpoint(checkpoint_data)
    store = _prepare_store(project_root, auto_init=auto_init)

    def apply(state, next_revision):
        del next_revision
        data = _state_data(state)
        anchors = _records(data, "execution_anchors")
        matched = None
        for anchor in anchors:
            if anchor.get("anchor_id") == checkpoint["anchor_id"]:
                matched = anchor
                break
        if matched is None:
            raise ProjectSemanticStoreError("execution_anchor_not_found")
        if matched.get("superseded_by") is not None:
            raise ProjectSemanticStoreError("execution_anchor_superseded")
        if (matched.get("execution_anchor_digest")
                != checkpoint["execution_anchor_digest"]):
            raise ProjectSemanticStoreError(
                "plan_receipt_mismatch", "checkpoint_anchor_digest_mismatch")
        checkpoints = _mutable_records(data, "semantic_checkpoints")
        for existing in checkpoints:
            if existing.get("checkpoint_id") != checkpoint["checkpoint_id"]:
                continue
            if existing == checkpoint:
                return False, copy.deepcopy(existing)
            raise ProjectSemanticStoreError("semantic_checkpoint_conflict")
        checkpoints.append(copy.deepcopy(checkpoint))
        return True, copy.deepcopy(checkpoint)

    return mutate_managed_transaction(store, apply, publish=False)


def _normalize_rotation_intent(intent_data: object) -> dict:
    if not isinstance(intent_data, dict):
        raise ProjectSemanticStoreError(
            "invalid_rotation_transition", "invalid_rotation_intent")
    if ("schema" in intent_data
            and intent_data.get("schema") != ROTATION_INTENT_SCHEMA):
        raise ProjectSemanticStoreError(
            "invalid_rotation_transition", "invalid_rotation_intent_schema")
    rotation_id = intent_data.get("rotation_id")
    if not isinstance(rotation_id, str) or not rotation_id.strip():
        raise ProjectSemanticStoreError(
            "invalid_rotation_transition", "invalid_rotation_id")
    stage = intent_data.get("stage", "committed")
    if stage != "committed":
        raise ProjectSemanticStoreError(
            "invalid_rotation_transition", "invalid_initial_stage")
    for field in ("context_fingerprint", "skill_bindings_digest"):
        value = intent_data.get(field)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)):
            raise ProjectSemanticStoreError("invalid_rotation_transition", f"invalid_{field}")
    record = copy.deepcopy(intent_data)
    record["schema"] = ROTATION_INTENT_SCHEMA
    record["rotation_id"] = rotation_id.strip()
    record["stage"] = "committed"
    return record


def commit_rotation_intent(project_root, intent_data, *,
                           auto_init: bool = True) -> dict:
    """Commit a new rotation intent; exact replay is idempotent."""
    record = _normalize_rotation_intent(intent_data)
    store = _prepare_store(project_root, auto_init=auto_init)

    def apply(state, next_revision):
        del next_revision
        data = _state_data(state)
        intents = _mutable_records(data, "rotation_intents")
        for existing in intents:
            if existing.get("rotation_id") != record["rotation_id"]:
                continue
            comparable_existing = {
                key: value for key, value in existing.items()
                if key not in ("stage", "metadata")
            }
            comparable_record = {
                key: value for key, value in record.items()
                if key not in ("stage", "metadata")
            }
            if comparable_existing == comparable_record:
                return False, copy.deepcopy(existing)
            raise ProjectSemanticStoreError(
                "rotation_intent_conflict", "rotation_intent_conflict")
        intents.append(copy.deepcopy(record))
        return True, copy.deepcopy(record)

    return mutate_managed_transaction(store, apply, publish=False)


def _require_rotation_stage(stage: object, code: str) -> str:
    if not isinstance(stage, str) or stage not in _ROTATION_TRANSITIONS:
        raise ProjectSemanticStoreError(code)
    return stage


def advance_rotation_intent_stage(project_root, rotation_id, next_stage, *,
                                  metadata=None) -> dict:
    """Advance one rotation intent along the strict stage transition graph."""
    if not isinstance(rotation_id, str) or not rotation_id.strip():
        raise ProjectSemanticStoreError("invalid_rotation_transition")
    target = _require_rotation_stage(
        next_stage, "invalid_rotation_transition")
    store = resolve_project_store(project_root)
    if _read_state_data(store) is None:
        raise ProjectSemanticStoreError("project_store_uninitialized")

    def apply(state, next_revision):
        del next_revision
        data = _state_data(state)
        intents = _mutable_records(data, "rotation_intents")
        record = None
        for item in intents:
            if item.get("rotation_id") == rotation_id.strip():
                record = item
                break
        if record is None:
            raise ProjectSemanticStoreError(
                "invalid_rotation_transition", "rotation_intent_not_found")
        current = record.get("stage")
        if current == target:
            if metadata is None or record.get("metadata") == metadata:
                return False, copy.deepcopy(record)
            raise ProjectSemanticStoreError(
                "invalid_rotation_transition", "replay_metadata_conflict")
        allowed = _ROTATION_TRANSITIONS.get(current, frozenset())
        if target not in allowed:
            raise ProjectSemanticStoreError(
                "invalid_rotation_transition", f"{current}->{target}")
        record["stage"] = target
        if metadata is not None:
            record["metadata"] = copy.deepcopy(metadata)
        return True, copy.deepcopy(record)

    return mutate_managed_transaction(store, apply, publish=False)


install_facade_bridge(__name__, (_store_semantic_checkpoint_helpers,))
