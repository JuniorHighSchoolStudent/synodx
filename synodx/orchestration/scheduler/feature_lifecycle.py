"""Layer 4: Single-task feature command aggregation with bounded event and command retention.

Sole local state owner for one task's feature lifecycle across multi-plan
evolution (`bind_plan` on `active` or `plan_bound`), pause/resume, cross-surface
delegation lease epochs (`delegate` / `revoke`), acceptance request/completion,
failure, and cancellation. Plan approval remains exclusively backend-verified via
``plan-approval-receipt/1`` and ``route_work``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from synodx.orchestration.scheduler.feature_lifecycle_helpers import (
    COMMAND_RETENTION,
    EVENT_RETENTION,
    FEATURE_ACTIONS,
    FEATURE_SCHEMA,
    FEATURE_STATES,
    LEGAL_TRANSITIONS,
    PLAN_HISTORY_CAP,
    TERMINAL_FEATURE_STATES,
    LifecycleError,
    ensure_safe_target,
    fail_envelope,
    is_valid_id,
    prune_bounded_commands,
    resolve_feature_state_dir,
    resolve_task_target,
    validate_command_payload,
    validate_feature_record,
)
from synodx.runtime.paths import is_reparse_point
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_bytes,
    canonical_digest,
    canonical_json,
    locked_file,
)

__all__ = [
    "COMMAND_RETENTION",
    "EVENT_RETENTION",
    "FEATURE_ACTIONS",
    "FEATURE_SCHEMA",
    "FEATURE_STATES",
    "LEGAL_TRANSITIONS",
    "TERMINAL_FEATURE_STATES",
    "apply_feature_command",
    "ensure_plan_bound_feature",
    "read_feature",
]
_LOCK_TIMEOUT_SEC = 30.0


def _read_record(target: Path, task_id: str) -> dict | None:
    if not target.exists():
        return None
    if is_reparse_point(target) or not target.is_file():
        raise LifecycleError("feature_corrupt")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError("feature_corrupt") from exc
    return validate_feature_record(raw, task_id)


def _write_record(target: Path, record: dict, task_id: str) -> None:
    validate_feature_record(record, task_id)
    ensure_safe_target(target)
    atomic_write_bytes(target, canonical_json(record).encode("utf-8"), prefix=".feature-lifecycle-")


def _snapshot(record: dict) -> dict:
    plan = record["plan"]
    delegation = record.get("delegation")
    history = record.get("plan_history")
    snap = {
        "task_id": record["task_id"],
        "revision": record["revision"],
        "state": record["state"],
        "feature_id": record["feature_id"],
        "plan": None if plan is None else dict(plan),
        "paused_from": record["paused_from"],
        "acceptance_requested": record["acceptance_requested"],
        "lease_epoch": int(record.get("lease_epoch", 0)),
        "delegation": None if delegation is None else dict(delegation),
    }
    if history:
        snap["plan_history"] = [dict(item) for item in history]
    if record.get("failure_code") is not None:
        snap["failure_code"] = record["failure_code"]
    return snap


def _next_state(action: str, existing: dict | None) -> str:
    state = "absent" if existing is None else existing["state"]
    target = LEGAL_TRANSITIONS.get(state, {}).get(action)
    if target is None:
        raise LifecycleError("feature_invalid_transition")
    if target == "restore":
        return existing["paused_from"]
    if target == "same":
        return state
    return target


def _apply_action_mutations(record: dict, existing: dict | None, action: str, payload: dict) -> None:
    if action == "pause" and existing is not None:
        record["paused_from"] = existing["state"]
    elif action == "resume":
        record["paused_from"] = None
    elif action == "bind_plan":
        prev_plan = existing.get("plan") if existing is not None else None
        new_plan = {"plan_id": payload["plan_id"], "plan_sha256": payload["plan_sha256"]}
        if isinstance(prev_plan, dict) and prev_plan != new_plan:
            history = list(record.get("plan_history") or [])
            history.append(dict(prev_plan))
            record["plan_history"] = history[-PLAN_HISTORY_CAP:]
        record["plan"] = new_plan
    elif action == "delegate":
        next_epoch = int(record.get("lease_epoch", 0)) + 1
        record["lease_epoch"] = next_epoch
        record["delegation"] = {
            "surface": payload["surface"],
            "session_id": payload["session_id"],
            "lease_epoch": next_epoch,
        }
    elif action == "revoke":
        record["lease_epoch"] = int(record.get("lease_epoch", 0)) + 1
        record["delegation"] = None
    elif action == "request_acceptance":
        record["acceptance_requested"] = True
    elif action == "fail":
        record["paused_from"] = None
        record["delegation"] = None
        record["failure_code"] = payload["error_code"]
    elif action in ("cancel", "complete_acceptance"):
        record["paused_from"] = None
        record["delegation"] = None


def _apply_transition(
    existing: dict | None,
    *,
    task_id: str,
    command_id: str,
    action: str,
    payload: dict,
    digest: str,
) -> tuple[dict, dict]:
    new_state = _next_state(action, existing)
    previous_revision = 0 if existing is None else existing["revision"]
    new_revision = previous_revision + 1
    if existing is None:
        record = {
            "schema": FEATURE_SCHEMA,
            "task_id": task_id,
            "revision": new_revision,
            "state": new_state,
            "paused_from": None,
            "feature_id": payload.get("feature_id"),
            "plan": None,
            "acceptance_requested": False,
            "events": [],
            "commands": {},
        }
    else:
        record = copy.deepcopy(existing)
        record.update(revision=new_revision, state=new_state)
    _apply_action_mutations(record, existing, action, payload)
    event = {
        "revision": new_revision,
        "command_id": command_id,
        "action": action,
        "state": new_state,
    }
    record["events"] = (record["events"] + [event])[-EVENT_RETENTION:]
    receipt = {"ok": True, "code": "ok", "revision": new_revision, "state": new_state}
    record["commands"][command_id] = {"digest": digest, "receipt": dict(receipt)}
    keep_ids = {item["command_id"] for item in record["events"]}
    record["commands"] = prune_bounded_commands(record["commands"], keep_ids=keep_ids)
    return record, receipt


def _apply_locked(
    target: Path,
    *,
    task_id: str,
    command_id: str,
    expected_revision: int,
    action: str,
    payload: dict,
    digest: str,
) -> tuple[dict, bool]:
    ensure_safe_target(target)
    existing = _read_record(target, task_id)
    current_revision = 0 if existing is None else existing["revision"]
    if existing is not None:
        entry = existing["commands"].get(command_id)
        if entry is not None:
            if entry["digest"] != digest:
                return fail_envelope("feature_command_conflict", current_revision), False
            return dict(entry["receipt"]), False
    if expected_revision != current_revision:
        return fail_envelope("feature_revision_conflict", current_revision), False
    try:
        record, receipt = _apply_transition(
            existing, task_id=task_id, command_id=command_id,
            action=action, payload=payload, digest=digest,
        )
    except LifecycleError as exc:
        return fail_envelope(exc.code, current_revision), False
    try:
        _write_record(target, record, task_id)
    except LifecycleError:
        raise
    except (OSError, ValueError):
        return fail_envelope("feature_persist_failed", current_revision), False
    return receipt, True


def apply_feature_command(
    root,
    *,
    task_id: str,
    command_id: str,
    expected_revision: int,
    action: str,
    payload: dict,
) -> dict:
    """Apply one authenticated feature command under the per-task exclusive lock."""
    try:
        if not is_valid_id(task_id):
            raise LifecycleError("feature_invalid_task_id")
        if not is_valid_id(command_id):
            raise LifecycleError("feature_invalid_command_id")
        if action not in FEATURE_ACTIONS:
            raise LifecycleError("feature_invalid_action")
        if isinstance(expected_revision, bool) or type(expected_revision) is not int or expected_revision < 0:
            raise LifecycleError("feature_invalid_expected_revision")
        normalized = validate_command_payload(action, payload)
        digest = canonical_digest({
            "task_id": task_id,
            "command_id": command_id,
            "action": action,
            "expected_revision": expected_revision,
            "payload": normalized,
        })
        state_dir = resolve_feature_state_dir(root)
        target = resolve_task_target(state_dir, task_id)
    except LifecycleError as exc:
        return fail_envelope(exc.code)
    try:
        with locked_file(
            target,
            lock_error_factory=lambda: LifecycleError("feature_lock_failed"),
            timeout_sec=_LOCK_TIMEOUT_SEC,
        ):
            receipt, committed = _apply_locked(
                target, task_id=task_id, command_id=command_id,
                expected_revision=expected_revision, action=action,
                payload=normalized, digest=digest,
            )
    except LifecycleError as exc:
        return fail_envelope(exc.code)
    except (OSError, ValueError):
        return fail_envelope("feature_persist_failed")
    if committed and receipt.get("ok"):
        publish_project_cursor_event(
            Path(root),
            "feature_lifecycle_updated",
            {
                "task_id": task_id,
                "action": action,
                "state": receipt["state"],
                "revision": receipt["revision"],
            },
            state_revision=str(receipt["revision"]),
        )
    return receipt


def _read_projection(record: dict, after: int) -> dict:
    current = record["revision"]
    if after > current:
        result = fail_envelope("feature_cursor_ahead", current)
        result["gap"] = False
        return result
    events = record["events"]
    earliest = events[0]["revision"]
    gap = after < earliest - 1
    delta = [] if gap else [dict(event) for event in events if event["revision"] > after]
    return {
        "ok": True,
        "code": "ok",
        "revision": current,
        "gap": gap,
        "events": delta,
        "snapshot": _snapshot(record),
    }


def ensure_plan_bound_feature(root, task_id: str, binding: dict, *, allow_evolve: bool = False) -> None:
    """Bind a confirmed plan onto ``task_id`` without resetting paused or mismatched tasks."""
    current = read_feature(root, task_id=task_id)
    if current.get("code") == "feature_not_found":
        created = apply_feature_command(
            root, task_id=task_id, command_id="auto-create", expected_revision=0, action="create", payload={},
        )
        if not created.get("ok"):
            raise ValueError(created.get("code"))
        current = read_feature(root, task_id=task_id)
    snap = current.get("snapshot") or {}
    if (snap.get("state") == "active" and not snap.get("plan")) or (
        allow_evolve and snap.get("state") == "plan_bound" and snap.get("plan") != binding
    ):
        cmd_id = f"auto-bind-{binding['plan_id']}" if snap.get("plan") else "auto-bind"
        bound = apply_feature_command(
            root, task_id=task_id, command_id=cmd_id, expected_revision=snap["revision"],
            action="bind_plan", payload=binding,
        )
        if not bound.get("ok"):
            raise ValueError(bound.get("code"))
    elif snap.get("plan") != binding:
        raise ValueError("feature_binding_mismatch")


def read_feature(root, *, task_id: str, after: int = 0) -> dict:
    """Read a feature snapshot and incremental events after a valid cursor."""
    try:
        if not is_valid_id(task_id):
            raise LifecycleError("feature_invalid_task_id")
        if isinstance(after, bool) or type(after) is not int or after < 0:
            raise LifecycleError("feature_invalid_cursor")
        state_dir = resolve_feature_state_dir(root)
        target = resolve_task_target(state_dir, task_id)
    except LifecycleError as exc:
        return fail_envelope(exc.code)
    if not target.exists():
        return fail_envelope("feature_not_found")
    try:
        with locked_file(
            target,
            lock_error_factory=lambda: LifecycleError("feature_lock_failed"),
            timeout_sec=_LOCK_TIMEOUT_SEC,
        ):
            ensure_safe_target(target)
            record = _read_record(target, task_id)
            if record is None:
                return fail_envelope("feature_not_found")
            return _read_projection(record, after)
    except LifecycleError as exc:
        return fail_envelope(exc.code)
    except (OSError, ValueError):
        return fail_envelope("feature_corrupt")
