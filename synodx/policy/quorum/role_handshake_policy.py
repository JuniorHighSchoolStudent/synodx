"""Layer 2: Pure policy, actor authorization, and anti-rot gate for explicit handshakes."""

from __future__ import annotations

import hashlib, json, re
from collections.abc import Mapping, Sequence

from synodx.policy.config.skill_binding_policy import PERMISSION_RANK
from synodx.policy.lifecycle.session_rotation_policy import (
    SessionRotationPolicyError,
    evaluate_rotation_trigger,
)
from synodx.policy.routing.pool_gate_policy import PoolGateBlockedError, require_pool_dispatch_allowed
from synodx.policy.routing.selection_policy_primitives import resolve_effective_family
from synodx.runtime.facade_bridge import install_facade_bridge
from synodx.runtime.io_primitives import HEX40_ANY_RE, HEX64_LOWER_RE

ROLE_HANDSHAKE_SCHEMA = "role-handshake/1"
HANDSHAKE_KINDS = ("wp_delegation", "handoff_continuation", "review_request")
WRITABLE_HANDSHAKE_KINDS = frozenset({"wp_delegation", "handoff_continuation"})
INTERACTION_MODES = ("discuss", "plan", "code", "review", "ui_verify")
READONLY_ONLY_MODES = frozenset({"discuss", "review"})
MODE_DEFAULT_PERMISSIONS = {
    "discuss": "readonly", "review": "readonly", "plan": "readonly",
    "code": "workspace_write", "ui_verify": "workspace_write",
}
HANDSHAKE_STATES = (
    "offered", "acknowledged", "input_required", "delivered",
    "accepted", "changes_requested", "rejected", "cancelled", "expired",
)
TERMINAL_HANDSHAKE_STATES = frozenset({"accepted", "changes_requested", "rejected", "cancelled", "expired"})
RESPONSE_VERDICTS = frozenset({"accepted", "changes_requested", "rejected"})
ACTIVE_CLAIM_OCCUPANCIES = frozenset({"held", "fenced_stop_unproven"})
MAX_HANDSHAKE_TEXT_BYTES, MAX_ROTATION_SUMMARY_INPUT_BYTES = 4096, 65536
MAX_INPUT_ROUNDS, MAX_ARTIFACT_REFS = 3, 32
DEFAULT_HANDSHAKE_TTL_SEC, MAX_HANDSHAKE_TTL_SEC = 3600, 604800
COMPACTED_COLLAB_ARCHIVE_SCHEMA = "compacted-collaboration-archive/1"
COMPACTED_COLLAB_ARCHIVE_REL = "gc-archives/compacted-collaboration-archive.json"
HOST_ACTIVE_RUN_STATES = frozenset({
    "run_state_running", "run_state_cancelling", "running", "cancelling", "in_progress",
})
DEFAULT_RELAY_LAUNCH_CONTRACT = {
    "require_unarchived": True,
    "required_initial_run_state": "RUN_STATE_IDLE",
    "forbid_auto_prompt_on_shared_worktree": True,
    "bind_native_session_id_on_register": True,
}

_INLINE_LITERAL_THINK_RE = re.compile(r"`<\s*/?\s*think\s*>`", re.IGNORECASE)
_RAW_THINK_TAG_RE = re.compile(r"<\s*/?\s*think(?:\b|\s|>)", re.IGNORECASE)
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class RoleHandshakePolicyError(ValueError):
    """Deterministic fail-closed policy violation for role handshakes."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _fail(code: str, message: str | None = None) -> None:
    raise RoleHandshakePolicyError(code, message)


def require_safe_token(value: object, code: str) -> str:
    if not isinstance(value, str) or not _SAFE_TOKEN_RE.fullmatch(value.strip()):
        _fail(code)
    return value.strip()


def validate_revision_anchor(value: object, code: str = "invalid_input_revision") -> str:
    if not isinstance(value, str):
        _fail(code)
    text = value.strip().lower()
    if not (HEX40_ANY_RE.fullmatch(text) or HEX64_LOWER_RE.fullmatch(text)):
        _fail(code)
    return text


def validate_session_mode_and_permission(interaction_mode: object, permission_set: object | None) -> tuple[str | None, str]:
    mode: str | None = None
    if interaction_mode is not None:
        if not isinstance(interaction_mode, str) or interaction_mode.strip().lower() not in INTERACTION_MODES:
            _fail("invalid_interaction_mode")
        mode = interaction_mode.strip().lower()
    raw_perm = (MODE_DEFAULT_PERMISSIONS[mode] if mode is not None else "readonly") if permission_set is None else permission_set
    perm = str(raw_perm or "").strip().lower()
    if perm not in PERMISSION_RANK:
        _fail("invalid_actor_permission_set")
    if (mode in READONLY_ONLY_MODES and perm != "readonly") or (
        mode == "code" and PERMISSION_RANK[perm] < PERMISSION_RANK["workspace_write"]
    ):
        _fail("interaction_mode_permission_mismatch")
    return mode, perm


def validate_target_interaction_mode(kind: str, target_mode: object) -> str | None:
    if target_mode is None:
        return None
    if not isinstance(target_mode, str) or target_mode.strip().lower() not in INTERACTION_MODES:
        _fail("invalid_target_interaction_mode")
    mode = target_mode.strip().lower()
    if (kind in WRITABLE_HANDSHAKE_KINDS and mode in READONLY_ONLY_MODES) or (kind == "review_request" and mode == "code"):
        _fail("handshake_mode_kind_incompatible")
    return mode


def validate_no_raw_cot_text(
    value: object, field_name: str, *, allow_empty: bool = False, max_bytes: int = MAX_HANDSHAKE_TEXT_BYTES,
) -> str:
    if not isinstance(value, str) or "\x00" in value or (not value.strip() and not allow_empty):
        _fail(f"invalid_{field_name}")
    if len(value.encode("utf-8")) > max_bytes:
        _fail("handshake_text_exceeds_limit", field_name)
    if _RAW_THINK_TAG_RE.search(_INLINE_LITERAL_THINK_RE.sub("`THINK_LITERAL`", value)) is not None:
        _fail("handshake_raw_cot_forbidden", field_name)
    return value


def validate_artifact_refs(refs: object) -> list[dict]:
    if refs is None:
        return []
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        _fail("invalid_artifact_refs")
    if len(refs) > MAX_ARTIFACT_REFS:
        _fail("artifact_refs_exceed_limit")
    normalized: list[dict] = []
    for item in refs:
        if not isinstance(item, Mapping):
            _fail("invalid_artifact_ref")
        path, sha = item.get("path"), item.get("sha256")
        if (not isinstance(path, str) or not path.strip() or "\x00" in path
                or path.startswith(("/", "\\")) or ".." in path.replace("\\", "/").split("/")):
            _fail("invalid_artifact_ref_path")
        if not isinstance(sha, str) or not HEX64_LOWER_RE.fullmatch(sha.strip().lower()):
            _fail("invalid_artifact_ref_sha256")
        normalized.append({"path": path.strip().replace("\\", "/"), "sha256": sha.strip().lower()})
    return normalized


def derive_verified_session_actor(
    session_record: Mapping | None, *, expected_project_id: str,
    effective_config: Mapping | None = None, model_profile: Mapping | None = None,
) -> dict:
    if not isinstance(session_record, Mapping):
        _fail("unregistered_actor_session")
    session_id = require_safe_token(session_record.get("session_id"), "invalid_actor_session_id")
    proj = str(session_record.get("project_id") or "").strip()
    if not proj or proj != expected_project_id:
        _fail("actor_session_project_mismatch")
    if (session_record.get("status") == "superseded" or session_record.get("superseded") is True
            or session_record.get("pending_rotation_intent") is not None):
        _fail("actor_session_superseded")
    pool = require_safe_token(session_record.get("pool"), "invalid_actor_pool")
    model = str(session_record.get("model") or "").strip()
    if not model:
        _fail("invalid_actor_model")
    mode, perm = validate_session_mode_and_permission(
        session_record.get("interaction_mode"), session_record.get("permission_set")
    )
    if isinstance(effective_config, Mapping):
        try:
            require_pool_dispatch_allowed(pool, effective_config)
        except PoolGateBlockedError as err:
            _fail("actor_pool_disabled_by_gate", str(err))
    matrix_fam, sess_fam = resolve_effective_family(model_profile), resolve_effective_family(session_record)
    if matrix_fam != "unknown" and sess_fam != "unknown" and matrix_fam != sess_fam:
        _fail("actor_session_family_mismatch")
    return {
        "session_id": session_id, "pool": pool, "model": model,
        "origin_family": matrix_fam if matrix_fam != "unknown" else sess_fam,
        "permission_set": perm, "interaction_mode": mode,
        "registered_at": session_record.get("registered_at"),
    }


def evaluate_desktop_session_anti_rot(
    actor: Mapping, telemetry: Mapping | None, rotation_policy: Mapping | None, *, now_ts: int,
) -> dict:
    tel = telemetry if isinstance(telemetry, Mapping) else {}
    reg_at = actor.get("registered_at")
    wall_sec = max(0, int(now_ts) - int(reg_at)) if isinstance(reg_at, int) and not isinstance(reg_at, bool) else 0
    metrics = {
        "status": "active", "wall_sec": wall_sec,
        "turns": int(tel.get("handshake_turns", 0)),
        "context_ratio": float(tel.get("observed_context_ratio", 0.0)),
        "request_bytes": int(tel.get("observed_request_bytes", 0)),
        "stage_boundary_reached": bool(int(tel.get("delivered_wp_count", 0)) >= 1 and actor.get("permission_set") != "readonly"),
    }
    cp_eval = {"consecutive_zero_delta": int(tel.get("consecutive_rework_count", 0))}
    try:
        return evaluate_rotation_trigger(metrics, cp_eval, rotation_policy)
    except SessionRotationPolicyError as err:
        _fail(err.code, str(err))


def enforce_desktop_anti_rot_gate(
    actor: Mapping, telemetry: Mapping | None, rotation_policy: Mapping | None, *,
    action: str, now_ts: int,
) -> None:
    verdict = evaluate_desktop_session_anti_rot(actor, telemetry, rotation_policy, now_ts=now_ts)
    if not verdict["should_rotate"]:
        return
    reasons = list(verdict["reasons"])
    if action == "ack" or (action == "offer" and any(r != "stage_boundary" for r in reasons)):
        _fail("desktop_session_rotation_required", ",".join(reasons))


def validate_observe_and_permission_gate(kind: str, project_mode: str, actor_permission_set: str, *, action: str) -> None:
    if kind not in HANDSHAKE_KINDS:
        _fail("invalid_handshake_kind")
    if project_mode == "observe" and kind in WRITABLE_HANDSHAKE_KINDS:
        _fail("project_observe_only")
    if kind == "review_request" and action in ("ack", "respond") and actor_permission_set != "readonly":
        _fail("review_handshake_requires_readonly_session")
    if kind in WRITABLE_HANDSHAKE_KINDS and action in ("ack", "deliver"):
        if PERMISSION_RANK.get(actor_permission_set, -1) < PERMISSION_RANK["workspace_write"]:
            _fail("insufficient_session_write_permission")


def canonical_offer_fingerprint(payload: Mapping) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


from synodx.policy.quorum import role_handshake_transitions as _role_handshake_transitions  # noqa: E402

install_facade_bridge(__name__, (_role_handshake_transitions,))
