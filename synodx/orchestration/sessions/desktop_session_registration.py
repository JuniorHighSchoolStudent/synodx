"""Layer 4: Crash-atomic create-once Desktop session registration and single-use handoff grant activation."""

from __future__ import annotations

import hashlib, hmac, secrets, time
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.projects.project_capability_matrix import load_model_metadata_index
from synodx.orchestration.sessions.desktop_session_relay import (
    reconcile_pending_desktop_rotations,
    resolve_live_git_head,
)
from synodx.orchestration.sessions.session_context_snapshot import (
    SessionContextSnapshotError,
    build_session_context_snapshot,
)
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest,
    default_project_config_path,
    load_effective_config,
    read_project_layer_config,
)
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    REQUIRED_ARCHITECTURE_PRIOR_SOURCES,
)
from synodx.policy.config.skill_binding_policy import PERMISSION_RANK
from synodx.policy.quorum.role_handshake_policy import (
    RoleHandshakePolicyError,
    require_safe_token,
    validate_revision_anchor,
    validate_session_mode_and_permission,
)
from synodx.policy.routing.pool_gate_policy import PoolGateBlockedError, require_pool_dispatch_allowed
from synodx.policy.routing.selection_policy_primitives import resolve_effective_family
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_handshake_events import (
    publish_handshake_event_best_effort,
)
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    mutate_handshake_ledger,
    update_session_pressure_monotonic,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)

_IMMUTABLE_KEYS = (
    "project_id", "pool", "model", "permission_set", "revision",
    "context_fingerprint", "skill_bindings_digest",
)


def default_session_ledger_path(project_root: Path | str) -> Path:
    return resolve_project_runtime_dir(Path(project_root)) / "session-ledger.json"


def _ensure_unique_active_native_session(
    s_ledger: Mapping, sid: str, project_id: str, native_session_id: str | None,
) -> str | None:
    if native_session_id is None:
        return None
    clean = native_session_id.strip()
    for other_sid, other in (s_ledger.get("sessions") or {}).items():
        if (other_sid != sid and isinstance(other, Mapping)
                and other.get("project_id") == project_id
                and other.get("status") != "superseded"
                and other.get("pending_rotation_intent") is None
                and other.get("native_session_id") == clean):
            raise RoleHandshakePolicyError("native_session_id_already_active")
    return clean


def _validate_grant_for_new_session(
    s_ledger: dict, sid: str, project_id: str, perm: str, handoff_grant_token: str | None,
) -> dict | None:
    res = (s_ledger.get("rotation_reservations") or {}).get(sid)
    if not isinstance(res, dict):
        if handoff_grant_token is not None:
            raise RoleHandshakePolicyError("invalid_handoff_grant_token")
        return None
    if res.get("consumed") is True:
        raise RoleHandshakePolicyError("handoff_grant_already_consumed")
    if res.get("project_id") != project_id:
        raise RoleHandshakePolicyError("actor_session_project_mismatch")
    if not isinstance(handoff_grant_token, str) or not handoff_grant_token.strip():
        raise RoleHandshakePolicyError("handoff_grant_token_required")
    actual_sha = hashlib.sha256(handoff_grant_token.strip().encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual_sha, str(res["handoff_grant_sha256"])):
        raise RoleHandshakePolicyError("invalid_handoff_grant_token")
    if PERMISSION_RANK[perm] > PERMISSION_RANK[str(res["max_permission_set"])]:
        raise RoleHandshakePolicyError("permission_escalation_denied")
    return res


def _rebind_existing_session(
    s_ledger: dict, prior: dict, fields: dict, *, mode: str | None,
    decl_fam: str | None, native: str | None, handoff_grant_token: str | None,
) -> tuple[dict, str | None, bool]:
    if any(prior.get(k) != fields[k] for k in _IMMUTABLE_KEYS) or prior.get("interaction_mode") != mode:
        raise RoleHandshakePolicyError("session_identity_conflict")
    old_fam, old_nat = prior.get("declared_family"), prior.get("native_session_id")
    if handoff_grant_token is not None:
        if native != old_nat or (decl_fam is not None and old_fam is not None and decl_fam != old_fam):
            raise RoleHandshakePolicyError("session_identity_conflict")
        res = (s_ledger.get("rotation_reservations") or {}).get(prior["session_id"])
        p_act = prior.get("pending_grant_activation")
        if not isinstance(res, dict):
            raise RoleHandshakePolicyError("invalid_handoff_grant_token")
        actual_sha = hashlib.sha256(handoff_grant_token.strip().encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual_sha, str(res["handoff_grant_sha256"])):
            raise RoleHandshakePolicyError("invalid_handoff_grant_token")
        if not (isinstance(p_act, Mapping) and p_act.get("token_delivered") is False):
            raise RoleHandshakePolicyError("handoff_grant_already_consumed")
        issued_token = secrets.token_hex(16)
        prior["rotation_auth_sha256"] = hashlib.sha256(issued_token.encode("utf-8")).hexdigest()
        return prior, issued_token, True
    if (decl_fam is not None and old_fam is not None and decl_fam != old_fam) or (
        native is not None and old_nat is not None and native != old_nat
    ):
        raise RoleHandshakePolicyError("session_identity_conflict")
    dirty = False
    if prior.get("status") is None:
        prior["status"], dirty = "active", True
    if native is not None and old_nat is None:
        prior["native_session_id"], dirty = native, True
    if decl_fam is not None and old_fam is None:
        prior["declared_family"], dirty = decl_fam, True
    p_act = prior.get("pending_grant_activation")
    if isinstance(p_act, dict) and p_act.get("token_delivered") is False:
        p_act["token_delivered"], dirty = True, True
    return prior, None, dirty


def _prepare_session_registration_inputs(
    root: Path, eff: Mapping, *, session_id: str, pool: str, model: str,
    interaction_mode: str | None, permission_set: str | None,
    declared_family: str | None, revision: str | None,
    native_session_id: str | None, observed_context_ratio: float | None,
    observed_request_bytes: int | None, now_ts: int | None,
) -> tuple[str, str | None, str, str, int, dict]:
    sid = require_safe_token(session_id, "invalid_actor_session_id")
    clean_pool = require_safe_token(pool, "invalid_actor_pool")
    clean_model = str(model or "").strip()
    if not clean_model:
        raise RoleHandshakePolicyError("invalid_actor_model")
    if native_session_id is not None and (not isinstance(native_session_id, str) or not native_session_id.strip()):
        raise RoleHandshakePolicyError("invalid_native_session_id")
    if now_ts is not None and (isinstance(now_ts, bool) or not isinstance(now_ts, int)):
        raise RoleHandshakePolicyError("invalid_now_ts")
    try:
        update_session_pressure_monotonic(
            {"session_telemetry": {}}, sid,
            context_ratio=observed_context_ratio, request_bytes=observed_request_bytes,
        )
    except ValueError as err:
        raise RoleHandshakePolicyError(str(err)) from err
    ts = int(time.time()) if now_ts is None else now_ts
    mode, perm = validate_session_mode_and_permission(interaction_mode, permission_set)
    try:
        require_pool_dispatch_allowed(clean_pool, eff)
    except PoolGateBlockedError as err:
        raise RoleHandshakePolicyError("actor_pool_disabled_by_gate", str(err)) from err
    rev = resolve_live_git_head(root) if revision is None else validate_revision_anchor(revision)
    matrix_fam = resolve_effective_family(load_model_metadata_index(root).get((clean_pool, clean_model)))
    decl_fam = None
    if declared_family is not None:
        decl_fam = require_safe_token(declared_family, "invalid_declared_family").lower()
        if decl_fam == "unknown":
            decl_fam = None
        elif matrix_fam != "unknown" and decl_fam != matrix_fam:
            raise RoleHandshakePolicyError("actor_session_family_mismatch")
    eff_fam = matrix_fam if matrix_fam != "unknown" else (decl_fam or "unknown")
    policy_digest = compute_effective_governance_policy_digest(eff)
    try:
        snap = build_session_context_snapshot(root, role_permission_set=perm, policy_digest=policy_digest)
    except SessionContextSnapshotError as err:
        raise RoleHandshakePolicyError(err.code, str(err)) from err
    fields = {
        "project_id": str(eff["project_id"]), "pool": clean_pool, "model": clean_model,
        "permission_set": perm, "revision": rev,
        "context_fingerprint": snap["context_fingerprint"],
        "skill_bindings_digest": snap["skill_bindings_digest"],
    }
    return sid, mode, matrix_fam, eff_fam, ts, fields


def resolve_project_plan_review_policy(
    project_root: Path | str,
    effective: Mapping,
    *,
    project_config_path: Path | None = None,
) -> dict:
    """Summarize whether an onboarded project mandates 2-round cross-family plan review & external priors."""
    root = Path(project_root)
    cfg_file = Path(project_config_path) if project_config_path is not None else default_project_config_path(root)
    onboarded = cfg_file.is_file()
    raw_flag = None
    proj_mode = None
    if onboarded:
        try:
            proj_layer, _ = read_project_layer_config(root, project_config_path=cfg_file)
            raw_flag = proj_layer.get("require_plan_review")
            proj_mode = proj_layer.get("plan_cross_review_mode")
        except Exception:
            raw_flag = None
            proj_mode = None
    strict_gate = bool(effective.get("require_plan_review"))
    trigger_default = bool(strict_gate or (onboarded and raw_flag is not False))
    eff_mode = str(effective.get("plan_cross_review_mode") or "always")
    resolved_mode = "always" if (eff_mode == "always" or trigger_default) else eff_mode
    if proj_mode == "on_disagreement" and eff_mode == "on_disagreement":
        resolved_mode = "on_disagreement"
    return {
        "onboarded": onboarded,
        "require_plan_review": strict_gate,
        "trigger_for_architecture_discussion": trigger_default,
        "plan_cross_review_mode": resolved_mode,
        "s1_review_mode": effective.get("s1_review_mode", "legacy"),
        "default_rounds": 2 if resolved_mode == "always" else 1,
        "require_architecture_external_priors": True,
        "required_prior_sources": list(REQUIRED_ARCHITECTURE_PRIOR_SOURCES),
        "mcp_tool": "coop_review_plan",
    }


def register_desktop_session(
    project_root: Path | str, *, session_id: str, pool: str, model: str,
    interaction_mode: str | None = None, permission_set: str | None = None,
    declared_family: str | None = None, revision: str | None = None,
    native_session_id: str | None = None, handoff_grant_token: str | None = None,
    observed_context_ratio: float | None = None, observed_request_bytes: int | None = None,
    now_ts: int | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
) -> dict:
    """Crash-atomic create-once Desktop session registration & single-use handoff grant activation."""
    root = Path(project_root)
    eff = load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path)["effective"]
    sid, mode, matrix_fam, eff_fam, ts, fields = _prepare_session_registration_inputs(
        root, eff, session_id=session_id, pool=pool, model=model,
        interaction_mode=interaction_mode, permission_set=permission_set,
        declared_family=declared_family, revision=revision,
        native_session_id=native_session_id,
        observed_context_ratio=observed_context_ratio,
        observed_request_bytes=observed_request_bytes, now_ts=now_ts,
    )
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)

    with locked_session_ledger(s_path):
        s_ledger = load_session_ledger(s_path)
        reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
        if sid in (s_ledger.get("archived_sessions") or {}):
            raise RoleHandshakePolicyError("actor_session_superseded")
        prior = (s_ledger.get("sessions") or {}).get(sid)
        if isinstance(prior, Mapping) and (prior.get("status") == "superseded" or prior.get("pending_rotation_intent") is not None):
            raise RoleHandshakePolicyError("actor_session_superseded")
        clean_native = _ensure_unique_active_native_session(
            s_ledger, sid, fields["project_id"], native_session_id
        )
        stored_fam = eff_fam if eff_fam != "unknown" else None
        if isinstance(prior, dict):
            rec, issued_token, dirty = _rebind_existing_session(
                s_ledger, prior, fields, mode=mode, decl_fam=stored_fam,
                native=clean_native, handoff_grant_token=handoff_grant_token,
            )
            if dirty:
                save_session_ledger(s_path, s_ledger)
            emit_event = dirty
        else:
            res = _validate_grant_for_new_session(
                s_ledger, sid, fields["project_id"], fields["permission_set"], handoff_grant_token
            )
            issued_token = secrets.token_hex(16)
            rec = {
                "session_id": sid, **fields, "status": "active", "registered_at": ts,
                "native_session_id": clean_native,
                "rotation_auth_sha256": hashlib.sha256(issued_token.encode("utf-8")).hexdigest(),
            }
            if mode is not None:
                rec["interaction_mode"] = mode
            if stored_fam is not None:
                rec["declared_family"] = stored_fam
            if res is not None:
                res["consumed"] = True
                rec["pending_grant_activation"] = {
                    "from_session_id": str(res["from_session_id"]),
                    "origin_family": eff_fam, "completed": False, "token_delivered": False,
                }
            s_ledger["sessions"][sid] = rec
            save_session_ledger(s_path, s_ledger)
            emit_event = True
        reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)
        if observed_context_ratio is not None or observed_request_bytes is not None:
            def _upd_pressure(h_ledger: dict) -> None:
                update_session_pressure_monotonic(
                    h_ledger, sid, context_ratio=observed_context_ratio, request_bytes=observed_request_bytes
                )
            mutate_handshake_ledger(h_path, _upd_pressure)
    if emit_event:
        publish_handshake_event_best_effort(
            root, event_type="session_registered", project_id=rec["project_id"],
            actor_session_id=rec["session_id"], state=rec.get("status", "active"),
            commit_sha=rec["revision"], timestamp=ts, events_path=h_path.parent / "events.jsonl",
        )
    resolved_fam = matrix_fam if matrix_fam != "unknown" else resolve_effective_family(rec)
    plan_policy = resolve_project_plan_review_policy(
        root, eff, project_config_path=project_config_path
    )
    return {
        "schema": "desktop-session-registration/1",
        "session_id": rec["session_id"], "project_id": rec["project_id"],
        "pool": rec["pool"], "model": rec["model"], "origin_family": resolved_fam,
        "permission_set": rec["permission_set"], "interaction_mode": rec.get("interaction_mode"),
        "revision": rec["revision"], "context_fingerprint": rec["context_fingerprint"],
        "rotation_auth_token": issued_token,
        "plan_review_policy": plan_policy,
    }
