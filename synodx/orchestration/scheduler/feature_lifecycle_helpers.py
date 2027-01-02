"""Layer 4: Validation, delegation lease epoch, and bounded pruning helpers for ``feature_lifecycle``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.io_primitives import is_hex64
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir

FEATURE_SCHEMA = "feature-lifecycle/1"
EVENT_RETENTION = 64
COMMAND_RETENTION = 256
PLAN_HISTORY_CAP = 16

FEATURE_ACTIONS = (
    "create",
    "bind_plan",
    "pause",
    "resume",
    "delegate",
    "revoke",
    "request_acceptance",
    "complete_acceptance",
    "fail",
    "cancel",
)
FEATURE_STATES = (
    "active",
    "plan_bound",
    "paused",
    "acceptance_requested",
    "completed",
    "failed",
    "cancelled",
)
PAUSABLE_STATES = frozenset({"active", "plan_bound"})
LEGAL_TRANSITIONS = {
    "absent": {"create": "active"},
    "active": {
        "bind_plan": "plan_bound",
        "pause": "paused",
        "delegate": "same",
        "revoke": "same",
        "request_acceptance": "acceptance_requested",
        "fail": "failed",
        "cancel": "cancelled",
    },
    "plan_bound": {
        "bind_plan": "plan_bound",
        "pause": "paused",
        "delegate": "same",
        "revoke": "same",
        "request_acceptance": "acceptance_requested",
        "fail": "failed",
        "cancel": "cancelled",
    },
    "paused": {
        "resume": "restore",
        "revoke": "same",
        "fail": "failed",
        "cancel": "cancelled",
    },
    "acceptance_requested": {
        "complete_acceptance": "completed",
        "fail": "failed",
        "cancel": "cancelled",
    },
    "completed": {},
    "failed": {},
    "cancelled": {},
}
TERMINAL_FEATURE_STATES = frozenset(
    st for st, targets in LEGAL_TRANSITIONS.items() if st != "absent" and not targets
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_REQUIRED_RECORD_KEYS = frozenset({
    "schema", "task_id", "revision", "state", "paused_from",
    "feature_id", "plan", "acceptance_requested", "events", "commands",
})
_OPTIONAL_RECORD_KEYS = frozenset({
    "plan_history", "delegation", "lease_epoch", "failure_code",
})
_EVENT_KEYS = frozenset({"revision", "command_id", "action", "state"})
_RECEIPT_KEYS = frozenset({"ok", "code", "revision", "state"})
_COMMAND_KEYS = frozenset({"digest", "receipt"})
_PLAN_KEYS = frozenset({"plan_id", "plan_sha256"})
_DELEGATE_KEYS = frozenset({"surface", "session_id"})
_DELEGATION_RECORD_KEYS = frozenset({"surface", "session_id", "lease_epoch"})


class LifecycleError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def fail_envelope(code: str, revision: int = 0) -> dict:
    return {"ok": False, "code": code, "revision": int(revision)}


def raise_corrupt() -> None:
    raise LifecycleError("feature_corrupt")


def is_valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def reject_unsafe_path(path: Path) -> None:
    try:
        reject_reparse_chain(path)
    except (OSError, ValueError) as exc:
        raise LifecycleError("feature_path_rejected") from exc
    if is_reparse_point(path):
        raise LifecycleError("feature_path_rejected")


def resolve_feature_state_dir(root: object) -> Path:
    try:
        root_path = Path(root).absolute()
    except (OSError, TypeError, ValueError) as exc:
        raise LifecycleError("feature_invalid_root") from exc
    reject_unsafe_path(root_path)
    if not root_path.is_dir():
        raise LifecycleError("feature_invalid_root")
    try:
        runtime = resolve_project_runtime_dir(root_path)
        state_dir = runtime / "feature-lifecycle"
    except (OSError, ValueError) as exc:
        raise LifecycleError("feature_invalid_root") from exc
    reject_unsafe_path(runtime)
    reject_unsafe_path(state_dir)
    if state_dir.exists() and (is_reparse_point(state_dir) or not state_dir.is_dir()):
        raise LifecycleError("feature_path_rejected")
    return state_dir


def resolve_task_target(state_dir: Path, task_id: str) -> Path:
    target = state_dir / f"{task_id}.json"
    if target.parent != state_dir:
        raise LifecycleError("feature_path_rejected")
    reject_unsafe_path(target)
    if target.exists() and not target.is_file():
        raise LifecycleError("feature_corrupt")
    lock_target = target.with_name(target.name + ".lock")
    reject_unsafe_path(lock_target)
    if lock_target.exists() and not lock_target.is_file():
        raise LifecycleError("feature_lock_failed")
    return target


def ensure_safe_target(target: Path) -> None:
    reject_unsafe_path(target.parent)
    reject_unsafe_path(target)
    reject_unsafe_path(target.with_name(target.name + ".lock"))


def validate_command_payload(action: str, payload: object) -> dict:
    if not isinstance(payload, Mapping) or any(not isinstance(key, str) for key in payload):
        raise LifecycleError("feature_invalid_payload")
    keys = set(payload)
    if action == "create":
        if not keys <= {"feature_id"}:
            raise LifecycleError("feature_invalid_payload")
        if "feature_id" not in payload:
            return {}
        if not is_valid_id(payload["feature_id"]):
            raise LifecycleError("feature_invalid_payload")
        return {"feature_id": payload["feature_id"]}
    if action == "bind_plan":
        if keys != _PLAN_KEYS:
            raise LifecycleError("feature_invalid_payload")
        plan_id, plan_sha256 = payload["plan_id"], payload["plan_sha256"]
        if not is_valid_id(plan_id) or not is_hex64(plan_sha256):
            raise LifecycleError("feature_invalid_payload")
        return {"plan_id": plan_id, "plan_sha256": plan_sha256}
    if action == "delegate":
        if keys != _DELEGATE_KEYS:
            raise LifecycleError("feature_invalid_payload")
        surface, session_id = payload["surface"], payload["session_id"]
        if not is_valid_id(surface) or not is_valid_id(session_id):
            raise LifecycleError("feature_invalid_payload")
        return {"surface": surface, "session_id": session_id}
    if action == "fail":
        if keys != {"error_code"} or not is_valid_id(payload.get("error_code")):
            raise LifecycleError("feature_invalid_payload")
        return {"error_code": payload["error_code"]}
    if keys:
        raise LifecycleError("feature_invalid_payload")
    return {}


def validate_plan_field(plan: object) -> dict | None:
    if plan is None:
        return None
    if not isinstance(plan, dict) or set(plan) != _PLAN_KEYS:
        raise_corrupt()
    if not is_valid_id(plan.get("plan_id")) or not is_hex64(plan.get("plan_sha256")):
        raise_corrupt()
    return {"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"]}


def _validate_optional_fields(raw: dict, state: str) -> None:
    epoch = raw.get("lease_epoch", 0)
    if type(epoch) is not int or epoch < 0:
        raise_corrupt()
    delegation = raw.get("delegation")
    if delegation is not None:
        if not isinstance(delegation, dict) or set(delegation) != _DELEGATION_RECORD_KEYS:
            raise_corrupt()
        if (not is_valid_id(delegation.get("surface"))
                or not is_valid_id(delegation.get("session_id"))
                or type(delegation.get("lease_epoch")) is not int
                or delegation["lease_epoch"] != epoch or epoch < 1):
            raise_corrupt()
    history = raw.get("plan_history")
    if history is not None:
        if not isinstance(history, list) or len(history) > PLAN_HISTORY_CAP:
            raise_corrupt()
        for item in history:
            validate_plan_field(item)
    failure_code = raw.get("failure_code")
    if failure_code is not None and (state != "failed" or not is_valid_id(failure_code)):
        raise_corrupt()


def _validate_state_shape(state: str, paused_from: object, plan: object, acceptance: bool) -> None:
    if (state == "paused") != (paused_from is not None):
        raise_corrupt()
    if state in ("acceptance_requested", "completed") and not acceptance:
        raise_corrupt()
    if state not in ("acceptance_requested", "completed", "failed", "cancelled") and acceptance:
        raise_corrupt()
    if state not in ("acceptance_requested", "completed", "failed", "cancelled"):
        if ((paused_from or state) == "plan_bound") != (plan is not None):
            raise_corrupt()


def _validate_events_and_commands(events: object, commands: object, revision: int) -> None:
    expected_events = min(revision, EVENT_RETENTION)
    if not isinstance(events, list) or len(events) != expected_events:
        raise_corrupt()
    first_rev = revision - expected_events + 1
    for idx, event in enumerate(events):
        if not isinstance(event, dict) or set(event) != _EVENT_KEYS:
            raise_corrupt()
        if type(event.get("revision")) is not int or event["revision"] != first_rev + idx:
            raise_corrupt()
        if not is_valid_id(event.get("command_id")):
            raise_corrupt()
        if event.get("action") not in FEATURE_ACTIONS or event.get("state") not in FEATURE_STATES:
            raise_corrupt()
    min_cmds = min(revision, COMMAND_RETENTION)
    if not isinstance(commands, dict) or not (min_cmds <= len(commands) <= revision):
        raise_corrupt()
    for cmd_id, entry in commands.items():
        if not is_valid_id(cmd_id) or not isinstance(entry, dict) or set(entry) != _COMMAND_KEYS:
            raise_corrupt()
        if not is_hex64(entry.get("digest")):
            raise_corrupt()
        receipt = entry.get("receipt")
        if not isinstance(receipt, dict) or set(receipt) != _RECEIPT_KEYS:
            raise_corrupt()
        if receipt.get("ok") is not True or receipt.get("code") != "ok":
            raise_corrupt()
        r_rev = receipt.get("revision")
        if type(r_rev) is not int or not 1 <= r_rev <= revision or receipt.get("state") not in FEATURE_STATES:
            raise_corrupt()


def validate_feature_record(raw: object, task_id: str) -> dict:
    if not isinstance(raw, dict):
        raise_corrupt()
    keys = set(raw)
    if not (_REQUIRED_RECORD_KEYS <= keys <= (_REQUIRED_RECORD_KEYS | _OPTIONAL_RECORD_KEYS)):
        raise_corrupt()
    if raw.get("schema") != FEATURE_SCHEMA or raw.get("task_id") != task_id:
        raise_corrupt()
    revision = raw.get("revision")
    if type(revision) is not int or revision < 1:
        raise_corrupt()
    state = raw.get("state")
    if state not in FEATURE_STATES:
        raise_corrupt()
    paused_from = raw.get("paused_from")
    if paused_from not in (None, "active", "plan_bound"):
        raise_corrupt()
    feature_id = raw.get("feature_id")
    if feature_id is not None and not is_valid_id(feature_id):
        raise_corrupt()
    plan = validate_plan_field(raw.get("plan"))
    acceptance = raw.get("acceptance_requested")
    if type(acceptance) is not bool:
        raise_corrupt()
    _validate_state_shape(state, paused_from, plan, acceptance)
    _validate_optional_fields(raw, state)
    _validate_events_and_commands(raw.get("events"), raw.get("commands"), revision)
    for event in raw["events"]:
        receipt = raw["commands"].get(event["command_id"], {}).get("receipt")
        if not receipt or receipt["revision"] != event["revision"] or receipt["state"] != event["state"]:
            raise_corrupt()
    if raw["events"][-1]["state"] != state:
        raise_corrupt()
    return raw


def prune_bounded_commands(commands: dict, *, keep_ids: set[str]) -> dict:
    if len(commands) <= COMMAND_RETENTION:
        return commands
    ordered = sorted(commands.items(), key=lambda kv: int(kv[1]["receipt"]["revision"]))
    kept = dict(ordered[-COMMAND_RETENTION:])
    for cid in keep_ids:
        if cid in commands and cid not in kept:
            kept[cid] = commands[cid]
    return kept
