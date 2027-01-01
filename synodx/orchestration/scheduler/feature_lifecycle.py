"""Layer 4: Single-task feature command aggregation with bounded event snapshots.
Sole local state owner for one task's feature lifecycle. It never schedules,
approves, or executes model work: ``bind_plan`` only records pending plan
identifiers for backend verification; ``request_acceptance`` only records a
pending acceptance request.
Legal transitions:
    absent --create--> active
    active --bind_plan--> plan_bound
    active|plan_bound --pause--> paused (remembers paused_from)
    paused --resume--> paused_from
    active|plan_bound --request_acceptance--> acceptance_requested
"""
from __future__ import annotations
import copy
import json
import re
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.io_primitives import is_hex64
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_bytes, canonical_digest, canonical_json, locked_file,
)
FEATURE_SCHEMA = "feature-lifecycle/1"
EVENT_RETENTION = 64
FEATURE_ACTIONS = ("create", "bind_plan", "pause", "resume", "request_acceptance")
_STATES = ("active", "plan_bound", "paused", "acceptance_requested")
LEGAL_TRANSITIONS = {
    "absent": {"create": "active"},
    "active": {"bind_plan": "plan_bound", "pause": "paused", "request_acceptance": "acceptance_requested"},
    "plan_bound": {"pause": "paused", "request_acceptance": "acceptance_requested"},
    "paused": {"resume": "restore"},
    "acceptance_requested": {},
}
__all__ = ["EVENT_RETENTION", "FEATURE_ACTIONS", "FEATURE_SCHEMA", "LEGAL_TRANSITIONS", "apply_feature_command", "read_feature"]
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RECORD_KEYS = frozenset({"schema", "task_id", "revision", "state", "paused_from", "feature_id", "plan", "acceptance_requested", "events", "commands"})
_EVENT_KEYS = frozenset({"revision", "command_id", "action", "state"})
_RECEIPT_KEYS = frozenset({"ok", "code", "revision", "state"})
_COMMAND_KEYS = frozenset({"digest", "receipt"})
_PLAN_KEYS = frozenset({"plan_id", "plan_sha256"})
_LOCK_TIMEOUT_SEC = 30.0

class _LifecycleError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

def _fail(code: str, revision: int = 0) -> dict:
    return {"ok": False, "code": code, "revision": int(revision)}

def _corrupt() -> None:
    raise _LifecycleError("feature_corrupt")

def _is_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))

def _reject_path(path: Path) -> None:
    try:
        reject_reparse_chain(path)
    except (OSError, ValueError) as exc:
        raise _LifecycleError("feature_path_rejected") from exc
    if is_reparse_point(path):
        raise _LifecycleError("feature_path_rejected")

def _resolve_state_dir(root: object) -> Path:
    try:
        root_path = Path(root).absolute()
    except (OSError, TypeError, ValueError) as exc:
        raise _LifecycleError("feature_invalid_root") from exc
    _reject_path(root_path)
    if not root_path.is_dir():
        raise _LifecycleError("feature_invalid_root")
    try:
        runtime = resolve_project_runtime_dir(root_path)
        state_dir = runtime / "feature-lifecycle"
    except (OSError, ValueError) as exc:
        raise _LifecycleError("feature_invalid_root") from exc
    _reject_path(runtime)
    _reject_path(state_dir)
    if state_dir.exists() and (is_reparse_point(state_dir) or not state_dir.is_dir()):
        raise _LifecycleError("feature_path_rejected")
    return state_dir

def _task_target(state_dir: Path, task_id: str) -> Path:
    target = state_dir / f"{task_id}.json"
    if target.parent != state_dir:
        raise _LifecycleError("feature_path_rejected")
    _reject_path(target)
    if target.exists() and not target.is_file():
        raise _LifecycleError("feature_corrupt")
    lock_target = target.with_name(target.name + ".lock")
    _reject_path(lock_target)
    if lock_target.exists() and not lock_target.is_file():
        raise _LifecycleError("feature_lock_failed")
    return target

def _ensure_safe_target(target: Path) -> None:
    _reject_path(target.parent)
    _reject_path(target)
    _reject_path(target.with_name(target.name + ".lock"))

def _validate_payload(action: str, payload: object) -> dict:
    if not isinstance(payload, Mapping) or any(not isinstance(key, str) for key in payload):
        raise _LifecycleError("feature_invalid_payload")
    keys = set(payload)
    if action == "create":
        if not keys <= {"feature_id"}:
            raise _LifecycleError("feature_invalid_payload")
        if "feature_id" not in payload:
            return {}
        if not _is_id(payload["feature_id"]):
            raise _LifecycleError("feature_invalid_payload")
        return {"feature_id": payload["feature_id"]}
    if action == "bind_plan":
        if keys != _PLAN_KEYS:
            raise _LifecycleError("feature_invalid_payload")
        plan_id, plan_sha256 = payload["plan_id"], payload["plan_sha256"]
        if not _is_id(plan_id) or not is_hex64(plan_sha256):
            raise _LifecycleError("feature_invalid_payload")
        return {"plan_id": plan_id, "plan_sha256": plan_sha256}
    if keys:
        raise _LifecycleError("feature_invalid_payload")
    return {}

def _validate_plan(plan: object) -> dict | None:
    if plan is None:
        return None
    if not isinstance(plan, dict) or set(plan) != _PLAN_KEYS:
        _corrupt()
    if not _is_id(plan.get("plan_id")) or not is_hex64(plan.get("plan_sha256")):
        _corrupt()
    return {"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"]}

def _validate_state_shape(state: str, paused_from: object, plan: object, acceptance: bool) -> None:
    if (state == "paused") != (paused_from is not None):
        _corrupt()
    if acceptance != (state == "acceptance_requested"):
        _corrupt()
    if not acceptance and ((paused_from or state) == "plan_bound") != (plan is not None):
        _corrupt()

def _validate_events(events: object, revision: int) -> None:
    expected_count = min(revision, EVENT_RETENTION)
    if not isinstance(events, list) or len(events) != expected_count:
        _corrupt()
    first_revision = revision - expected_count + 1
    for index, event in enumerate(events):
        if not isinstance(event, dict) or set(event) != _EVENT_KEYS:
            _corrupt()
        if type(event.get("revision")) is not int or event["revision"] != first_revision + index:
            _corrupt()
        if not _is_id(event.get("command_id")):
            _corrupt()
        if event.get("action") not in FEATURE_ACTIONS or event.get("state") not in _STATES:
            _corrupt()

def _validate_commands(commands: object, revision: int) -> None:
    if not isinstance(commands, dict) or len(commands) != revision:
        _corrupt()
    for command_id, entry in commands.items():
        if not _is_id(command_id) or not isinstance(entry, dict) or set(entry) != _COMMAND_KEYS:
            _corrupt()
        if not is_hex64(entry.get("digest")):
            _corrupt()
        receipt = entry.get("receipt")
        if not isinstance(receipt, dict) or set(receipt) != _RECEIPT_KEYS:
            _corrupt()
        if receipt.get("ok") is not True or receipt.get("code") != "ok":
            _corrupt()
        receipt_revision = receipt.get("revision")
        if type(receipt_revision) is not int or not 1 <= receipt_revision <= revision:
            _corrupt()
        if receipt.get("state") not in _STATES:
            _corrupt()

def _validate_record(raw: object, task_id: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != _RECORD_KEYS:
        _corrupt()
    if raw.get("schema") != FEATURE_SCHEMA or raw.get("task_id") != task_id:
        _corrupt()
    revision = raw.get("revision")
    if type(revision) is not int or revision < 1:
        _corrupt()
    state = raw.get("state")
    if state not in _STATES:
        _corrupt()
    paused_from = raw.get("paused_from")
    if paused_from not in (None, "active", "plan_bound"):
        _corrupt()
    feature_id = raw.get("feature_id")
    if feature_id is not None and not _is_id(feature_id):
        _corrupt()
    plan = _validate_plan(raw.get("plan"))
    acceptance = raw.get("acceptance_requested")
    if type(acceptance) is not bool:
        _corrupt()
    _validate_state_shape(state, paused_from, plan, acceptance)
    _validate_events(raw.get("events"), revision)
    _validate_commands(raw.get("commands"), revision)
    for event in raw["events"]:
        receipt = raw["commands"].get(event["command_id"], {}).get("receipt")
        if not receipt or receipt["revision"] != event["revision"] or receipt["state"] != event["state"]:
            _corrupt()
    if raw["events"][-1]["state"] != state:
        _corrupt()
    return raw

def _read_record(target: Path, task_id: str) -> dict | None:
    if not target.exists():
        return None
    if is_reparse_point(target) or not target.is_file():
        raise _LifecycleError("feature_corrupt")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _LifecycleError("feature_corrupt") from exc
    return _validate_record(raw, task_id)

def _write_record(target: Path, record: dict, task_id: str) -> None:
    _validate_record(record, task_id)
    _ensure_safe_target(target)
    atomic_write_bytes(target, canonical_json(record).encode("utf-8"), prefix=".feature-lifecycle-")

def _snapshot(record: dict) -> dict:
    plan = record["plan"]
    return {
        "task_id": record["task_id"], "revision": record["revision"],
        "state": record["state"], "feature_id": record["feature_id"],
        "plan": None if plan is None else dict(plan),
        "paused_from": record["paused_from"],
        "acceptance_requested": record["acceptance_requested"],
    }

def _next_state(action: str, existing: dict | None) -> str:
    state = "absent" if existing is None else existing["state"]
    target = LEGAL_TRANSITIONS.get(state, {}).get(action)
    if target is None:
        raise _LifecycleError("feature_invalid_transition")
    return existing["paused_from"] if target == "restore" else target

def _apply_transition(
    existing: dict | None, *, task_id: str, command_id: str,
    action: str, payload: dict, digest: str,
) -> tuple[dict, dict]:
    new_state = _next_state(action, existing)
    previous_revision = 0 if existing is None else existing["revision"]
    new_revision = previous_revision + 1
    if existing is None:
        record = {
            "schema": FEATURE_SCHEMA, "task_id": task_id, "revision": new_revision,
            "state": new_state, "paused_from": None,
            "feature_id": payload.get("feature_id"), "plan": None,
            "acceptance_requested": False, "events": [], "commands": {},
        }
    else:
        record = copy.deepcopy(existing)
        record.update(revision=new_revision, state=new_state)
    if action == "pause":
        record["paused_from"] = existing["state"]
    elif action == "resume":
        record["paused_from"] = None
    elif action == "bind_plan":
        record["plan"] = {
            "plan_id": payload["plan_id"], "plan_sha256": payload["plan_sha256"],
        }
    elif action == "request_acceptance":
        record["acceptance_requested"] = True
    event = {
        "revision": new_revision, "command_id": command_id,
        "action": action, "state": new_state,
    }
    record["events"] = (record["events"] + [event])[-EVENT_RETENTION:]
    receipt = {"ok": True, "code": "ok", "revision": new_revision, "state": new_state}
    record["commands"][command_id] = {"digest": digest, "receipt": dict(receipt)}
    return record, receipt

def _apply_locked(
    target: Path, *, task_id: str, command_id: str, expected_revision: int,
    action: str, payload: dict, digest: str,
) -> dict:
    _ensure_safe_target(target)
    existing = _read_record(target, task_id)
    current_revision = 0 if existing is None else existing["revision"]
    if existing is not None:
        entry = existing["commands"].get(command_id)
        if entry is not None:
            if entry["digest"] != digest:
                return _fail("feature_command_conflict", current_revision)
            return dict(entry["receipt"])
    if expected_revision != current_revision:
        return _fail("feature_revision_conflict", current_revision)
    try:
        record, receipt = _apply_transition(
            existing, task_id=task_id, command_id=command_id,
            action=action, payload=payload, digest=digest,
        )
    except _LifecycleError as exc:
        return _fail(exc.code, current_revision)
    try:
        _write_record(target, record, task_id)
    except _LifecycleError:
        raise
    except (OSError, ValueError):
        return _fail("feature_persist_failed", current_revision)
    return receipt

def apply_feature_command(
    root, *, task_id: str, command_id: str, expected_revision: int,
    action: str, payload: dict,
) -> dict:
    """Apply one authenticated feature command under the per-task exclusive lock."""
    try:
        if not _is_id(task_id):
            raise _LifecycleError("feature_invalid_task_id")
        if not _is_id(command_id):
            raise _LifecycleError("feature_invalid_command_id")
        if action not in FEATURE_ACTIONS:
            raise _LifecycleError("feature_invalid_action")
        if isinstance(expected_revision, bool) or type(expected_revision) is not int:
            raise _LifecycleError("feature_invalid_expected_revision")
        if expected_revision < 0:
            raise _LifecycleError("feature_invalid_expected_revision")
        normalized = _validate_payload(action, payload)
        digest = canonical_digest({
            "task_id": task_id, "command_id": command_id, "action": action,
            "expected_revision": expected_revision, "payload": normalized,
        })
        state_dir = _resolve_state_dir(root)
        target = _task_target(state_dir, task_id)
    except _LifecycleError as exc:
        return _fail(exc.code)
    try:
        with locked_file(
            target,
            lock_error_factory=lambda: _LifecycleError("feature_lock_failed"),
            timeout_sec=_LOCK_TIMEOUT_SEC,
        ):
            return _apply_locked(
                target, task_id=task_id, command_id=command_id,
                expected_revision=expected_revision, action=action,
                payload=normalized, digest=digest,
            )
    except _LifecycleError as exc:
        return _fail(exc.code)
    except (OSError, ValueError):
        return _fail("feature_persist_failed")

def _read_projection(record: dict, after: int) -> dict:
    current = record["revision"]
    if after > current:
        result = _fail("feature_cursor_ahead", current)
        result["gap"] = False
        return result
    events = record["events"]
    earliest = events[0]["revision"]
    gap = after < earliest - 1
    delta = [] if gap else [dict(event) for event in events if event["revision"] > after]
    return {
        "ok": True, "code": "ok", "revision": current, "gap": gap,
        "events": delta, "snapshot": _snapshot(record),
    }

def read_feature(root, *, task_id: str, after: int = 0) -> dict:
    """Read a feature snapshot and incremental events after a valid cursor."""
    try:
        if not _is_id(task_id):
            raise _LifecycleError("feature_invalid_task_id")
        if isinstance(after, bool) or type(after) is not int or after < 0:
            raise _LifecycleError("feature_invalid_cursor")
        state_dir = _resolve_state_dir(root)
        target = _task_target(state_dir, task_id)
    except _LifecycleError as exc:
        return _fail(exc.code)
    if not target.exists():
        return _fail("feature_not_found")
    try:
        with locked_file(
            target,
            lock_error_factory=lambda: _LifecycleError("feature_lock_failed"),
            timeout_sec=_LOCK_TIMEOUT_SEC,
        ):
            _ensure_safe_target(target)
            record = _read_record(target, task_id)
            if record is None:
                return _fail("feature_not_found")
            return _read_projection(record, after)
    except _LifecycleError as exc:
        return _fail(exc.code)
    except (OSError, ValueError):
        return _fail("feature_corrupt")
