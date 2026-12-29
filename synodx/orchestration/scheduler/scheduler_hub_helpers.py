"""Layer 4: pure constants and filesystem/policy helpers for the scheduler hub.

``unified_scheduler_hub`` re-exports these symbols for compatibility and patch
targets; this module never imports back into the hub or any outer god file.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.fencing.scheduler_instance_lease import LeaseConflictError, LeaseCorruptError, LeaseFencingError, lease_journal_dir, lease_state_path, read_lease_state
from synodx.policy.routing.scheduler_priority_queue import SchedulerPriorityQueueError, normalize_priority_queue_policy

HUB_SCHEMA, DEFAULT_POOL_LIMIT, DEFAULT_MAX_PROJECTS = "unified-scheduler-hub/1", 4, 2
_LEASE_ERRORS = (LeaseConflictError, LeaseCorruptError, LeaseFencingError, OSError, ValueError)
_PRIORITY_POLICY_KEYS = ("scheduler_priority_queue", "priority_queue_policy", "priority_queue")
_LEDGER_IDENTITY_ERROR_CODES = frozenset({"rotation_ledger_mismatch", "rotation_ledger_unverifiable"})
_TRANSIENT_ROTATION_LATCHES = frozenset({"session_rotation_ledger_unverifiable", "session_rotation_reconcile_failed"})


def _extract_priority_policy(config):
    if isinstance(config, Mapping):
        for key in _PRIORITY_POLICY_KEYS:
            value = config.get(key)
            if value is not None:
                return value
    return None


def _read_json_object(path) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
    except (OSError, UnicodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _persisted_lease_epoch(turns_dir, project_id: str) -> int | None:
    epochs = []
    try:
        state_path, epochs_path = lease_state_path(turns_dir), lease_journal_dir(turns_dir) / "epochs.json"
        state_exists, epochs_exists = state_path.is_file(), epochs_path.is_file()
    except (OSError, ValueError):
        state_exists, epochs_exists, epochs_path = False, False, None
    if state_exists:
        try:
            state = read_lease_state(turns_dir, project_id=project_id)
        except _LEASE_ERRORS:
            state = None
        if isinstance(state, dict) and state.get("released") is False:
            epoch = state.get("epoch")
            if type(epoch) is int:
                epochs.append(epoch)
    if epochs_exists and epochs_path is not None:
        payload = _read_json_object(epochs_path)
        if isinstance(payload, dict):
            work_ref = f"scheduler-hub:{project_id}"
            entries = []
            direct = payload.get(work_ref)
            if isinstance(direct, dict):
                entries.append(direct)
            for key, entry in payload.items():
                if key == work_ref or not isinstance(entry, dict):
                    continue
                if entry.get("work_ref") == work_ref or entry.get("project_id") == project_id:
                    entries.append(entry)
            for entry in entries:
                for field in ("max_epoch", "epoch"):
                    value = entry.get(field)
                    if type(value) is int:
                        epochs.append(value)
    return max(epochs) if epochs else None


def _has_persisted_lease_files(turns_dir) -> bool:
    try:
        return lease_state_path(turns_dir).is_file() or (lease_journal_dir(turns_dir) / "epochs.json").is_file()
    except (OSError, ValueError):
        return False


def _raw_priority_policy(project_root, config_paths):
    root = Path(project_root)
    paths = config_paths if isinstance(config_paths, Mapping) else {}
    candidates = []
    if paths.get("project_config_path"):
        candidates.append(Path(paths["project_config_path"]))
    candidates.append(root / "coordination" / "project-config.json")
    candidates.append(root / ".synodx" / "project-config.json")
    try:
        candidates.append(resolve_project_runtime_dir(root) / "project-config.json")
    except (OSError, ValueError):
        pass
    seen = set()
    for path in candidates:
        marker = str(path)
        if marker in seen:
            continue
        seen.add(marker)
        raw = _extract_priority_policy(_read_json_object(path))
        if raw is not None:
            return raw
    return None


def _normalize_priority_policy(raw) -> dict:
    try:
        return normalize_priority_queue_policy(raw)
    except SchedulerPriorityQueueError:
        return normalize_priority_queue_policy({"enabled": False})


_PRIORITY_ALIASES = {
    "P0": "human_unblock", "P1": "checkpoint_resume",
    "P2": "execution_wave", "P3": "background_gc",
}


def _priority_item(item: dict) -> dict:
    row = dict(item)
    cls = row.get("priority_class")
    if isinstance(cls, str) and cls in _PRIORITY_ALIASES:
        row["priority_class"] = _PRIORITY_ALIASES[cls]
    if row.get("enqueued_at") is None:
        for ts_key in ("approved_at", "created_at"):
            stamp = row.get(ts_key)
            if (not isinstance(stamp, bool) and isinstance(stamp, (int, float))
                    and math.isfinite(float(stamp))):
                row["enqueued_at"] = float(stamp)
                break
    return row


def _session_ledger_path(project_root) -> Path:
    root = Path(project_root)
    candidates = []
    try:
        candidates.append(resolve_project_runtime_dir(root) / "session-ledger.json")
    except (OSError, ValueError):
        pass
    candidates.append(root / ".synodx" / "session-ledger.json")
    candidates.append(root / "coordination" / ".runtime" / "session-ledger.json")
    candidates.append(root / "session-ledger.json")
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


class _Project:
    __slots__ = ("project_id", "root", "mode", "config_path", "bridge")
