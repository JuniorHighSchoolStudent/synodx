"""Layer 3: project SQLite persistence for execution anchors and checkpoints.

Read-only queries are zero-create; controlled mutations are single-writer and
always persist with publish=False so project roots remain untouched.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3

from .semantic_checkpoint_policy import (
    ROTATION_INTENT_SCHEMA,
    normalize_execution_anchor,
    normalize_semantic_checkpoint,
)
from .store import ensure_project_store_initialized, resolve_project_store
from .store_locked_json import canonical_digest
from .store_transactions import mutate_managed_transaction

_PENDING_TERMINAL_STAGES = frozenset({"completed", "aborted_conflict"})
_ROTATION_TRANSITIONS = {
    "committed": frozenset({"ledger_marked", "aborted_conflict"}),
    "ledger_marked": frozenset({"turn_enqueued", "aborted_conflict"}),
    "turn_enqueued": frozenset({"completed", "aborted_conflict"}),
    "completed": frozenset(),
    "aborted_conflict": frozenset(),
}


class ProjectSemanticStoreError(ValueError):
    """Project semantic store failure with a stable machine-readable code."""

    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _corrupt(message: str = "project_store_corrupt"):
    return ProjectSemanticStoreError("project_store_corrupt", message)


def _read_state_snapshot(store):
    """Read committed SQLite snapshot without creating any file."""
    if not store.db_path.is_file():
        return None
    try:
        conn = store._connect(create=False)
    except sqlite3.Error:
        if not store.db_path.is_file():
            return None
        raise _corrupt() from None
    try:
        row = conn.execute(
            "SELECT snapshot FROM state WHERE id = 1").fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():
            return None
        raise _corrupt() from error
    except sqlite3.Error as error:
        raise _corrupt() from error
    finally:
        conn.close()
    if row is None:
        return None
    try:
        state = json.loads(row["snapshot"])
    except (TypeError, ValueError) as error:
        raise _corrupt() from error
    if not isinstance(state, dict):
        raise _corrupt()
    return state


def _read_state_data(store):
    state = _read_state_snapshot(store)
    if state is None:
        return None
    data = state.get("data")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _corrupt()
    return data


def _records(data, key):
    if data is None:
        return []
    raw = data.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _corrupt()
    for item in raw:
        if not isinstance(item, dict):
            raise _corrupt()
    return raw


def _read_only_collection(project_root, key):
    store = resolve_project_store(project_root)
    data = _read_state_data(store)
    return _records(data, key)


def list_execution_anchors(project_root) -> list[dict]:
    """List execution anchors; uninitialized projects return [] with no writes."""
    return copy.deepcopy(_read_only_collection(project_root, "execution_anchors"))


def read_execution_anchor(project_root, anchor_id: str) -> dict | None:
    """Read one execution anchor without creating store files."""
    for item in _read_only_collection(project_root, "execution_anchors"):
        if item.get("anchor_id") == anchor_id:
            return copy.deepcopy(item)
    return None


def list_semantic_checkpoints(project_root,
                              anchor_id: str | None = None) -> list[dict]:
    """List semantic checkpoints, optionally filtered by anchor_id."""
    items = _read_only_collection(project_root, "semantic_checkpoints")
    if anchor_id is not None:
        items = [item for item in items if item.get("anchor_id") == anchor_id]
    return copy.deepcopy(items)


def read_latest_semantic_checkpoint(project_root,
                                    anchor_id: str | None = None) -> dict | None:
    """Read the latest recorded checkpoint without creating store files."""
    items = list_semantic_checkpoints(project_root, anchor_id=anchor_id)
    return items[-1] if items else None


def read_rotation_intent(project_root, rotation_id: str) -> dict | None:
    """Read one rotation intent without creating store files."""
    for item in _read_only_collection(project_root, "rotation_intents"):
        if item.get("rotation_id") == rotation_id:
            return copy.deepcopy(item)
    return None


def list_pending_rotation_intents(project_root) -> list[dict]:
    """List non-terminal rotation intents without creating store files."""
    items = _read_only_collection(project_root, "rotation_intents")
    pending = [
        item for item in items
        if item.get("stage") not in _PENDING_TERMINAL_STAGES
    ]
    return copy.deepcopy(pending)


def _activation_store(target=None, store=None):
    if store is not None:
        return store
    if hasattr(target, "db_path") and hasattr(target, "_connect"):
        return target
    return resolve_project_store(target)


def _activation_project_id(store, project_id) -> str:
    if isinstance(project_id, str) and project_id.strip():
        return project_id.strip()
    name = getattr(getattr(store, "root", None), "name", None)
    return str(name or "project")


def _activation_result(status: str, reason: str | None, project_id: str, *,
                       baseline_count=None, enabled: bool = False) -> dict:
    return {
        "status": status,
        "reason": reason,
        "project_id": project_id,
        "baseline_count": baseline_count,
        "eligible": status == "eligible",
        "enabled": bool(enabled),
    }


def _classify_activation(data: dict, project_id: str, enabled: bool) -> tuple:
    checkpoints = data.get("semantic_checkpoints")
    if checkpoints is None:
        checkpoints = []
    if not isinstance(checkpoints, list):
        return ("corrupt", _activation_result(
            "ineligible", "activation_corrupt", project_id, enabled=enabled), None)
    count = len(checkpoints)
    corrupt = ("corrupt", _activation_result(
        "ineligible", "activation_corrupt", project_id, enabled=enabled), None)
    if "rotation_activation" not in data:
        state, baseline = "absent", None
    else:
        raw = data["rotation_activation"]
        if not isinstance(raw, dict):
            return corrupt
        flag = raw.get("enabled")
        if type(flag) is not bool:
            return corrupt
        stored_project = raw.get("project_id")
        if stored_project is not None:
            if (not isinstance(stored_project, str)
                    or not stored_project.strip()
                    or stored_project != project_id):
                return corrupt
        baseline = raw.get("baseline_count")
        if flag is True:
            if stored_project is None:
                return corrupt
            if (isinstance(baseline, bool) or not isinstance(baseline, int)
                    or baseline < 0 or baseline > count):
                return corrupt
            state = "enabled"
        else:
            if baseline is not None and (
                    isinstance(baseline, bool)
                    or not isinstance(baseline, int)
                    or baseline < 0 or baseline > count):
                return corrupt
            state = "disabled"
    if not enabled:
        if state in ("absent", "disabled"):
            return ("none", _activation_result(
                "disabled", None, project_id, enabled=False), None)
        record = {
            "enabled": False,
            "project_id": project_id,
            "baseline_count": baseline,
        }
        return ("write_disable", _activation_result(
            "disabled", None, project_id, baseline_count=baseline,
            enabled=False), record)
    if state in ("absent", "disabled"):
        record = {
            "enabled": True,
            "project_id": project_id,
            "baseline_count": count,
        }
        return ("write_enable", _activation_result(
            "ineligible", "activation_baseline_recorded", project_id,
            baseline_count=count, enabled=True), record)
    return ("none", _activation_result(
        "eligible", None, project_id, baseline_count=baseline,
        enabled=True), None)


def read_rotation_activation(target=None, *, store=None) -> dict | None:
    """Read the rotation activation marker without creating store files."""
    resolved = _activation_store(target, store)
    data = _read_state_data(resolved)
    if data is None:
        return None
    if "rotation_activation" not in data:
        return None
    raw = data["rotation_activation"]
    if not isinstance(raw, dict):
        raise ProjectSemanticStoreError(
            "activation_corrupt", "activation_corrupt")
    return copy.deepcopy(raw)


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


def _state_data(state: dict) -> dict:
    data = state.get("data")
    if data is None:
        data = {}
        state["data"] = data
    if not isinstance(data, dict):
        raise _corrupt()
    return data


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
