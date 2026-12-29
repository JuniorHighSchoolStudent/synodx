"""Extracted submodule ``mobile_task_turn_approval_helpers`` from ``mobile_task_turn_approval.py``."""

from __future__ import annotations

import hashlib
import json
import re
import time
from synodx.orchestration.mobile.mobile_task_executor_render import canonical_prompt_sha256
from synodx.orchestration.sessions.session_thread_handoff import MAX_SUMMARY_BYTES


APPROVAL_TTL_SEC = 1800


FINGERPRINT_KEYS = ("pool", "modes", "argv_template", "stdin_mode", "output_mode",
                    "timeout_sec", "idle_timeout_sec", "liveness_mode",
                    "graceful_stop_sec", "declared_readonly", "cwd_override",
                    "env", "blocked_env_keys", "capability_boundary")


from synodx.orchestration.mobile.mobile_task_turn_store import TERMINAL_TURN_STATES as _TERMINAL


ROTATION_REF_PREFIX = "session-rotation:v1:"


ROTATION_PREPARATORY_REASON = "rotation_preparatory"


ROTATION_ENVELOPE_STAGES = ("ledger_marked", "turn_enqueued", "completed")


ROTATION_EXECUTION_STAGES = ("completed",)


_ROTATION_PREP_STAGES = frozenset({"committed", "ledger_marked", "turn_enqueued"})


_ENVELOPE_TEXT_FIELDS = (
    "anchor_id", "goal_digest", "plan_anchor_digest", "execution_anchor_digest",
    "checkpoint_id", "workspace_head",
)


_ENVELOPE_LIST_FIELDS = ("open_gaps", "open_findings", "open_finding_ids")


_ROTATION_REF_RE = re.compile(r"^session-rotation:v1:(.+):([0-9a-f]{64})$")


class ApprovalError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)


def _digest(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rotation_turn_marked(turn: object) -> bool:
    """Controlled metadata marker only; a prompt prefix alone never opts in."""
    if not isinstance(turn, dict):
        return False
    return (isinstance(turn.get("rotation_id"), str) and bool(turn.get("rotation_id").strip())
            or isinstance(turn.get("target_session_id"), str)
            and bool(turn.get("target_session_id").strip())
            or turn.get("priority_class") == "session_rotation"
            or ("rotation_id" in turn and turn.get("rotation_id") is not None)
            or ("target_session_id" in turn and turn.get("target_session_id") is not None))


def canonical_rotation_envelope_text(envelope: object) -> str:
    """Canonical UTF-8 JSON boundary: reject non-finite numbers, never truncate."""
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def build_rotation_reference(rotation_id: str, envelope_text: str) -> str:
    digest = canonical_prompt_sha256(envelope_text)
    return f"{ROTATION_REF_PREFIX}{rotation_id}:{digest}"


def parse_rotation_reference(prompt: object) -> tuple[str, str] | None:
    """Single side-effect-free reference parser; callers still compare trusted values."""
    if not isinstance(prompt, str):
        return None
    match = _ROTATION_REF_RE.fullmatch(prompt)
    if match is None:
        return None
    return match.group(1), match.group(2)


def _rotation_fail(code: str) -> None:
    raise ApprovalError(code, status_code=409)


def _require_rotation_text(value: object, code: str = "rotation_envelope_invalid") -> str:
    if not isinstance(value, str) or not value.strip():
        _rotation_fail(code)
    return value


def _validate_manifest_ref(envelope: dict) -> None:
    manifest = envelope.get("external_manifest_ref")
    if manifest is None:
        for key in _ENVELOPE_LIST_FIELDS:
            value = envelope.get(key)
            if not isinstance(value, list):
                _rotation_fail("rotation_envelope_invalid")
            if key == "open_finding_ids" and any(
                    not isinstance(item, str) or not item.strip() for item in value):
                _rotation_fail("rotation_envelope_invalid")
        return
    if not isinstance(manifest, dict):
        _rotation_fail("rotation_envelope_invalid")
    _require_rotation_text(manifest.get("ref"))
    _require_rotation_text(manifest.get("sha256"))
    ids = manifest.get("open_finding_ids")
    if not isinstance(ids, list) or any(
            not isinstance(item, str) or not item.strip() for item in ids):
        _rotation_fail("rotation_envelope_invalid")
    if envelope.get("open_finding_ids") != ids:
        _rotation_fail("rotation_envelope_invalid")
    for key in ("open_gaps", "open_findings"):
        value = envelope.get(key)
        if isinstance(value, dict):
            if value != manifest:
                _rotation_fail("rotation_envelope_invalid")
        elif not isinstance(value, list):
            _rotation_fail("rotation_envelope_invalid")


def validate_rotation_envelope(envelope: object) -> str:
    """Validate complete bounded envelope; return strict canonical JSON text."""
    if not isinstance(envelope, dict):
        _rotation_fail("rotation_envelope_invalid")
    for key in _ENVELOPE_TEXT_FIELDS:
        _require_rotation_text(envelope.get(key))
    for key in (*_ENVELOPE_LIST_FIELDS, "next_recommended_action"):
        if key not in envelope:
            _rotation_fail("rotation_envelope_invalid")
    _validate_manifest_ref(envelope)
    try:
        text = canonical_rotation_envelope_text(envelope)
    except (TypeError, ValueError):
        _rotation_fail("rotation_envelope_invalid")
    if len(text.encode("utf-8")) > MAX_SUMMARY_BYTES:
        _rotation_fail("handoff_envelope_exceeds_limit")
    return text


def _rotation_turn_descriptor(turn: dict) -> dict:
    rotation_id = turn.get("rotation_id")
    target = turn.get("target_session_id")
    if not isinstance(rotation_id, str) or not rotation_id.strip():
        _rotation_fail("rotation_metadata_invalid")
    if not isinstance(target, str) or not target.strip():
        _rotation_fail("rotation_metadata_invalid")
    fields = {"rotation_id": rotation_id.strip(), "target_session_id": target.strip()}
    for key in ("turn_id", "project_id", "session_id", "mode", "required_permission",
                "idempotency_key", "old_session_id"):
        if key in turn:
            fields[key] = turn.get(key)
    return fields


def _verify_rotation_intent_identity(turn: dict, intent: dict) -> None:
    rotation_id = turn["rotation_id"]
    target = turn["target_session_id"]
    for key in ("project_id", "session_id", "turn_id"):
        if not isinstance(turn.get(key), str) or not turn.get(key).strip():
            _rotation_fail("rotation_metadata_invalid")
    if turn.get("session_id") != target:
        _rotation_fail("rotation_identity_mismatch")
    checks = (
        (intent.get("rotation_id"), rotation_id),
        (intent.get("project_id"), turn["project_id"]),
        (intent.get("new_session_id"), target),
        (intent.get("new_turn_id"), turn["turn_id"]),
    )
    for stored, actual in checks:
        if not isinstance(stored, str) or not stored.strip() or stored.strip() != str(actual).strip():
            _rotation_fail("rotation_identity_mismatch")
    if isinstance(turn.get("idempotency_key"), str) and (
            turn["idempotency_key"] != "intent:" + rotation_id):
        _rotation_fail("rotation_identity_mismatch")
    old_sid = turn.get("old_session_id")
    if isinstance(old_sid, str) and old_sid.strip() and intent.get("old_session_id") != old_sid.strip():
        _rotation_fail("rotation_identity_mismatch")
    mode = turn.get("mode")
    perm = intent.get("new_permission_set")
    if mode == "ask":
        if intent.get("new_permission_set") != "readonly":
            _rotation_fail("rotation_permission_mismatch")
    elif mode == "work":
        if perm not in ("workspace_write", "network_write"):
            _rotation_fail("rotation_permission_mismatch")
        if "required_permission" in turn and turn.get("required_permission") != perm:
            _rotation_fail("rotation_permission_mismatch")
    else:
        _rotation_fail("rotation_metadata_invalid")
    if "required_permission" in turn and mode == "ask" \
            and turn.get("required_permission") != "readonly":
        _rotation_fail("rotation_permission_mismatch")
