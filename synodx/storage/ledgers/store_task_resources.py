"""Layer 3: Per-task resource state ledger for worktrees, sandboxes and temp dirs."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_json
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file

TASK_RESOURCES_DIRNAME = "task-resources"
TASK_RESOURCE_SCHEMA = "task-resource-ledger/1"
VALID_RESOURCE_KINDS = frozenset({
    "ephemeral_worktree", "wave_worktree", "linked_worktree", "temp_dir",
})
VALID_RESOURCE_STATES = frozenset({"active", "harvested", "quarantined", "reclaimed"})
_UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_ID_LEN = 128


class TaskResourceLedgerError(RuntimeError):
    """Raised when the task resource ledger cannot be locked, read or written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _lock_error() -> TaskResourceLedgerError:
    return TaskResourceLedgerError("task_resource_ledger_lock_failed")


def normalize_task_resource_id(task_id: str | None) -> str:
    """Deterministically sanitize a task id; empty or unsafe-only values map to ``unscoped``."""
    if task_id is None:
        return "unscoped"
    text = str(task_id).strip()
    if not text:
        return "unscoped"
    safe = _UNSAFE_CHARS_RE.sub("_", text).strip("._-")
    if not safe:
        return "unscoped"
    return safe[:_MAX_ID_LEN]


def resolve_task_resources_dir(project_root: Path | str) -> Path:
    rt_dir = resolve_project_runtime_dir(Path(project_root))
    reject_reparse_chain(rt_dir)
    target = rt_dir / TASK_RESOURCES_DIRNAME
    reject_reparse_chain(target)
    if is_reparse_point(target):
        raise TaskResourceLedgerError("task_resources_dir_reparse")
    return target


def task_resource_ledger_path(project_root: Path | str, task_id: str | None) -> Path:
    task_key = normalize_task_resource_id(task_id)
    target = resolve_task_resources_dir(project_root) / f"{task_key}.json"
    reject_reparse_chain(target)
    if is_reparse_point(target):
        raise TaskResourceLedgerError("task_resource_ledger_reparse")
    return target


def _empty_table(task_key: str, now: int) -> dict:
    return {"schema": TASK_RESOURCE_SCHEMA, "task_id": task_key, "updated_at": now, "resources": {}}


def _read_table_unlocked(path: Path, task_key: str) -> dict | None:
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != TASK_RESOURCE_SCHEMA:
        return None
    resources = raw.get("resources")
    if not isinstance(resources, dict):
        return None
    raw["task_id"] = raw.get("task_id") if isinstance(raw.get("task_id"), str) else task_key
    return raw


def _table_for_write(ledger_path: Path, task_key: str, now: int) -> dict:
    if not ledger_path.exists():
        return _empty_table(task_key, now)
    table = _read_table_unlocked(ledger_path, task_key)
    if table is None:
        raise TaskResourceLedgerError("invalid_task_resource_ledger")
    return table


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.fspath(Path(path).resolve(strict=False)))


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    return os.fspath(value) if isinstance(value, Path) else str(value)


def register_task_resource(
    project_root: Path | str,
    task_id: str | None,
    *,
    resource_id: str,
    kind: str,
    path: Path | str,
    parent_dir: Path | str | None = None,
    branch: str | None = None,
    lease_path: Path | str | None = None,
    manifest_path: Path | str | None = None,
    owner_pid: int | None = None,
    create_time_ns: int | None = None,
    reason: str | None = None,
) -> dict:
    """Register or refresh one task-owned resource row, atomically persisted per task."""
    if kind not in VALID_RESOURCE_KINDS:
        raise TaskResourceLedgerError("invalid_task_resource_kind")
    if not isinstance(resource_id, str) or not resource_id.strip():
        raise TaskResourceLedgerError("invalid_task_resource_id")
    task_key = normalize_task_resource_id(task_id)
    ledger_path = task_resource_ledger_path(project_root, task_key)
    now = int(time.time())
    resolved = Path(path).resolve(strict=False)
    parent_resolved = Path(parent_dir).resolve(strict=False) if parent_dir is not None else None
    with locked_file(ledger_path, lock_error_factory=_lock_error):
        table = _table_for_write(ledger_path, task_key, now)
        existing = table["resources"].get(resource_id)
        created_at = existing.get("created_at", now) if isinstance(existing, dict) else now
        row = {
            "resource_id": resource_id,
            "kind": kind,
            "path": os.fspath(resolved),
            "norm_path": _norm_path(resolved),
            "parent_dir": os.fspath(parent_resolved) if parent_resolved is not None else None,
            "branch": branch,
            "lease_path": _optional_str(lease_path),
            "manifest_path": _optional_str(manifest_path),
            "owner_pid": owner_pid if type(owner_pid) is int else None,
            "create_time_ns": create_time_ns if type(create_time_ns) is int else None,
            "state": "active",
            "reason": reason,
            "cleanup_ok": False,
            "cleanup_error": None,
            "created_at": created_at,
            "updated_at": now,
        }
        table["resources"][resource_id] = row
        table["updated_at"] = now
        atomic_write_json(ledger_path, table, prefix=f".{task_key}-", sort_keys=True)
    return dict(row)


def transition_task_resource(
    project_root: Path | str,
    task_id: str | None,
    resource_id: str,
    state: str,
    *,
    reason: str | None = None,
    cleanup_ok: bool | None = None,
    cleanup_error: str | None = None,
) -> dict | None:
    """Move one resource row to a new lifecycle state; ``None`` when the row is unknown."""
    if state not in VALID_RESOURCE_STATES:
        raise TaskResourceLedgerError("invalid_task_resource_state")
    task_key = normalize_task_resource_id(task_id)
    ledger_path = task_resource_ledger_path(project_root, task_key)
    now = int(time.time())
    with locked_file(ledger_path, lock_error_factory=_lock_error):
        if not ledger_path.is_file():
            return None
        table = _read_table_unlocked(ledger_path, task_key)
        if table is None:
            return None
        existing = table["resources"].get(resource_id)
        if not isinstance(existing, dict):
            return None
        row = dict(existing)
        row["state"] = state
        if reason is not None:
            row["reason"] = reason
        if cleanup_ok is not None:
            row["cleanup_ok"] = bool(cleanup_ok)
            if cleanup_ok and cleanup_error is None:
                row["cleanup_error"] = None
        if cleanup_error is not None:
            row["cleanup_error"] = cleanup_error
        row["updated_at"] = now
        table["resources"][resource_id] = row
        table["updated_at"] = now
        atomic_write_json(ledger_path, table, prefix=f".{task_key}-", sort_keys=True)
    return dict(row)


def load_task_resource_table(project_root: Path | str, task_id: str | None) -> dict:
    """Load one task's resource table; missing or unreadable ledgers return an empty table."""
    task_key = normalize_task_resource_id(task_id)
    ledger_path = task_resource_ledger_path(project_root, task_key)
    table = _read_table_unlocked(ledger_path, task_key)
    if table is None:
        now = int(time.time())
        return _empty_table(task_key, now)
    table.setdefault("updated_at", 0)
    return table


def list_task_resource_tables(project_root: Path | str) -> list[dict]:
    """Load every valid per-task resource table, sorted by sanitized task id."""
    try:
        directory = resolve_task_resources_dir(project_root)
    except (OSError, ValueError, TaskResourceLedgerError):
        return []
    if not directory.is_dir():
        return []
    tables: list[dict] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.suffix != ".json" or entry.name.startswith(".") or not entry.is_file():
            continue
        if is_reparse_point(entry):
            continue
        try:
            reject_reparse_chain(entry)
        except ValueError:
            continue
        table = _read_table_unlocked(entry, entry.stem)
        if table is not None:
            table.setdefault("updated_at", 0)
            tables.append(table)
    return tables
