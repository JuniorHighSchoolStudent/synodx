"""Extracted submodule ``store_semantic_checkpoint_helpers`` from ``store_semantic_checkpoints.py``."""

from __future__ import annotations

import copy
import json
import sqlite3
from synodx.storage.store.store import resolve_project_store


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


def _state_data(state: dict) -> dict:
    data = state.get("data")
    if data is None:
        data = {}
        state["data"] = data
    if not isinstance(data, dict):
        raise _corrupt()
    return data
