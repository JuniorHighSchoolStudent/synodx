"""Layer 6 outer HTTP routes for dashboard squad presets."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied, _reject, authorize_config, authorize_read, is_direct_loopback_request, is_tunnel_active, publish_cursor, resolve_actor
from synodx.interfaces.dashboard.dashboard_scheduler_routes import enforce_global_security_patch_owner, enforce_mode_promotion_owner
from synodx.interfaces.dashboard.dashboard_snapshot_service import apply_dashboard_config, preview_dashboard_config
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import LayeredConfigError, _GOVERNANCE_DIGEST_KEYS, load_effective_config
from synodx.policy.routing.scheduler_routing_policy import SchedulerRoutingError
from synodx.policy.config.squad_preset_policy import SquadPresetPolicyError, analyze_preset_governance_impact, detect_active_preset, list_squad_presets, resolve_preset_patch, sanitize_feasibility_reason

_OPAQUE_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,80}$")
_CONFLICT_CODES = frozenset({
    "config_cas_conflict",
    "effective_config_drifted",
    "preset_tier_downgrade_forbidden",
})


def _opaque_error_code(raw: object, fallback: str = "invalid_request") -> str:
    if isinstance(raw, str):
        code = raw.strip()
        if _OPAQUE_CODE_RE.fullmatch(code):
            return code
    return fallback


def _resolve_selector_strict(handler, body: Mapping | None = None) -> str | None:
    query_val = parse_qs(urlsplit(handler.path).query).get("project", [None])[0]
    q_proj = query_val.strip() if isinstance(query_val, str) and query_val.strip() else None
    b_proj = None
    if isinstance(body, Mapping):
        raw_body_proj = body.get("project_id")
        if isinstance(raw_body_proj, str) and raw_body_proj.strip():
            b_proj = raw_body_proj.strip()
    if q_proj and b_proj and q_proj != b_proj:
        raise ValueError("project_selector_conflict")
    return b_proj or q_proj


def _read_actor_role(handler) -> str:
    pairing_on = bool(handler.server.coop_state.get("enable_device_pairing")) or is_tunnel_active(handler)
    if not pairing_on and is_direct_loopback_request(handler):
        return "owner"
    actor = resolve_actor(handler, "viewer")
    role = actor.get("role") if isinstance(actor, Mapping) else "viewer"
    return str(role or "viewer").strip().lower()


def _compute_quorum_feasibility(preview: Mapping) -> dict:
    alloc = preview.get("allocation_preview") if isinstance(preview, Mapping) else None
    if not isinstance(alloc, Mapping):
        return {
            "status": "unknown",
            "feasible": False,
            "reason": sanitize_feasibility_reason("allocation_preview_unavailable"),
        }
    if alloc.get("ok") is True:
        return {"status": "feasible", "feasible": True, "reason": "ok"}
    if alloc.get("ok") is False:
        quota_status = str(alloc.get("quota_status") or "").strip().lower()
        raw_reason = alloc.get("hold_reason")
        reason = sanitize_feasibility_reason(raw_reason)
        is_unknown = (
            quota_status == "unverifiable"
            or raw_reason in (
                "project_capability_matrix_corrupt",
                "matrix_unavailable",
                "allocation_preview_unavailable",
            )
            or (isinstance(raw_reason, str) and "corrupt" in raw_reason.lower())
        )
        return {
            "status": "unknown" if is_unknown else "infeasible",
            "feasible": False,
            "reason": reason,
        }
    return {
        "status": "unknown",
        "feasible": False,
        "reason": "quorum_feasibility_unavailable",
    }


def _parse_apply_cas_tokens(body: Mapping) -> tuple[str | None, str]:
    if "expected_sha256" not in body:
        raise ValueError("expected_sha256_required")
    exp_sha = body["expected_sha256"]
    if exp_sha is not None:
        if not isinstance(exp_sha, str) or not exp_sha.strip():
            raise ValueError("expected_sha256_required")
        exp_sha = exp_sha.strip()
    exp_digest = body.get("expected_effective_digest")
    if not isinstance(exp_digest, str) or not exp_digest.strip():
        raise ValueError("expected_effective_digest_required")
    return exp_sha, exp_digest.strip()


def _get_presets(handler, _query, selector) -> None:
    if not authorize_read(handler):
        return
    role = _read_actor_role(handler)
    is_viewer = role == "viewer"
    root, entry, cfg, _opts = handler._resolve_target(selector)
    view = load_effective_config(root, **cfg)
    eff = view["effective"]
    project_id = str(eff.get("project_id") or entry.get("project_id") or Path(root).name)
    handler._send(200, {
        "ok": True,
        "project_id": project_id,
        "active_preset": detect_active_preset(eff),
        "presets": list_squad_presets(),
        "current_mode": eff.get("mode"),
        "quorum": {
            "reviewers": eff.get("quorum_min_reviewers"),
            "supervisors": eff.get("quorum_min_supervisors"),
        },
        "require_plan_review": bool(eff.get("require_plan_review")),
        "read_only": is_viewer,
        "redacted": is_viewer,
    })


def _load_consistent_preset_preview(
    root: Path,
    patch: Mapping,
    cfg: Mapping,
    state: Mapping,
    *,
    max_attempts: int = 3,
) -> tuple[dict, dict, dict]:
    with state["write_lock"]:
        for _ in range(max_attempts):
            view = load_effective_config(root, **cfg)
            preview = preview_dashboard_config(
                root, patch, target_scope="project",
                candidates_path=state["candidates_path"], **cfg,
            )
            if view.get("effective_digest") == preview.get("base_effective_digest"):
                impact = analyze_preset_governance_impact(
                    view["effective"], patch,
                    governance_digest_keys=_GOVERNANCE_DIGEST_KEYS,
                )
                return view, preview, impact
    raise LayeredConfigError("effective_config_drifted")


def _post_presets_preview(handler) -> None:
    if not authorize_config(handler):
        return
    body = handler._body()
    selector = _resolve_selector_strict(handler, body)
    preset_id = body.get("preset_id")
    patch = resolve_preset_patch(preset_id)
    root, entry, cfg, _opts = handler._resolve_target(selector)
    state = handler.server.coop_state
    view, preview, impact = _load_consistent_preset_preview(root, patch, cfg, state)
    eff = view["effective"]
    feasibility = _compute_quorum_feasibility(preview)
    project_id = str(eff.get("project_id") or entry.get("project_id") or Path(root).name)
    handler._send(200, {
        "ok": True,
        "project_id": project_id,
        "preset_id": preset_id,
        "active_preset": detect_active_preset(eff),
        "field_diffs": impact["field_diffs"],
        "requires_owner_elevation": impact["requires_owner_elevation"],
        "requires_governance_confirmation": impact["requires_governance_confirmation"],
        "governance_downgrade_fields": impact["governance_downgrade_fields"],
        "mode_elevated": impact["mode_elevated"],
        "quorum_feasibility": feasibility,
        "expected_sha256": preview["base_sha256"],
        "expected_effective_digest": preview["base_effective_digest"],
        "next_effective_digest": preview["next_effective_digest"],
    })


def _apply_preset_locked(handler, actor, body, preset_id, patch,
                         exp_sha, exp_digest, root, cfg, state):
    view = load_effective_config(root, **cfg)
    eff = view["effective"]
    impact = analyze_preset_governance_impact(
        eff, patch, governance_digest_keys=_GOVERNANCE_DIGEST_KEYS,
    )
    preview = preview_dashboard_config(
        root, patch, target_scope="project",
        candidates_path=state["candidates_path"], **cfg,
    )
    feasibility = _compute_quorum_feasibility(preview)
    enforce_mode_promotion_owner(handler, root, cfg, patch)
    enforce_global_security_patch_owner(handler, patch)
    if impact["requires_owner_elevation"] and actor.get("role") != "owner":
        return 403, {"error": "owner_required"}, None, feasibility, False
    if (impact["requires_governance_confirmation"]
            and body.get("confirm_governance_change") is not True):
        return 409, {
            "error": "governance_change_confirmation_required",
            "governance_downgrade_fields": impact["governance_downgrade_fields"],
            "mode_elevated": impact["mode_elevated"],
        }, None, feasibility, False
    infeasible_ack = False
    if feasibility["status"] != "feasible":
        if body.get("acknowledge_infeasible_quorum") is not True:
            return 409, {
                "error": "infeasible_quorum_confirmation_required",
                "quorum_feasibility": feasibility,
            }, None, feasibility, False
        infeasible_ack = True
    owner_proof = None
    if isinstance(patch, Mapping) and patch.get("mode") == "active":
        from synodx.policy.config.owner_elevation_guard import issue_owner_mode_authorization
        eff_pid = str(patch.get("project_id") or eff["project_id"])
        owner_proof = issue_owner_mode_authorization(
            root, project_id=eff_pid,
            actor_id=str(actor.get("actor_id") or "local-owner"),
        )
    applied = apply_dashboard_config(
        root, patch, target_scope="project",
        expected_sha256=exp_sha,
        expected_effective_digest=exp_digest,
        primary_root=state["root"],
        owner_proof=owner_proof,
        **cfg,
    )
    return 200, None, applied, feasibility, infeasible_ack


def _post_presets_apply(handler) -> None:
    if not authorize_config(handler):
        return
    actor = resolve_actor(handler, "operator")
    body = handler._body()
    selector = _resolve_selector_strict(handler, body)
    preset_id = body.get("preset_id")
    patch = resolve_preset_patch(preset_id)
    exp_sha, exp_digest = _parse_apply_cas_tokens(body)
    root, entry, cfg, _opts = handler._resolve_target(selector)
    state = handler.server.coop_state
    with state["write_lock"]:
        status, err_payload, applied, feasibility, infeasible_ack = _apply_preset_locked(
            handler, actor, body, preset_id, patch,
            exp_sha, exp_digest, root, cfg, state,
        )
    if err_payload is not None:
        handler._send(status, err_payload)
        return
    new_cfg = applied.get("effective_config") if isinstance(applied, Mapping) else {}
    new_eff = new_cfg.get("effective") if isinstance(new_cfg, Mapping) else {}
    active_preset = detect_active_preset(new_eff)
    project_id = str(new_eff.get("project_id") or entry.get("project_id") or Path(root).name)
    safe_reason = sanitize_feasibility_reason(feasibility.get("reason"))
    publish_cursor(handler, "preset_applied", {
        "project_id": project_id,
        "preset_id": preset_id,
        "active_preset": active_preset,
        "infeasible_quorum_acknowledged": infeasible_ack,
        "feasibility_status": feasibility["status"],
        "feasibility_reason": safe_reason,
    })
    handler._send(200, {
        "ok": True,
        "applied": True,
        "project_id": project_id,
        "preset_id": preset_id,
        "active_preset": active_preset,
        "applied_sha256": applied.get("applied_sha256"),
        "effective_digest": new_cfg.get("effective_digest") if isinstance(new_cfg, Mapping) else None,
        "quorum_feasibility": feasibility,
        "infeasible_quorum_acknowledged": infeasible_ack,
    })


def _send_route_error(handler, error: Exception, *, post: bool) -> None:
    if isinstance(error, AuthDenied):
        status, code = error.status, _opaque_error_code(error.code, "forbidden")
    elif isinstance(error, (DevicePairingError, SchedulerRoutingError)):
        status, code = error.status_code, _opaque_error_code(error.code, "forbidden")
    elif isinstance(error, SquadPresetPolicyError):
        code = _opaque_error_code(error.code, "invalid_preset")
        status = 409 if code in _CONFLICT_CODES else 400
    elif isinstance(error, LayeredConfigError):
        code = _opaque_error_code(error.code, "config_invalid")
        status = 409 if code in _CONFLICT_CODES else 400
    elif getattr(error, "status_code", None) == 413:
        handler._send(413, {"error": _opaque_error_code(getattr(error, "code", None), "payload_too_large")})
        return
    elif isinstance(error, OSError):
        status, code = 400, _opaque_error_code(getattr(error, "code", None), "config_io_error")
    else:
        raw_code = getattr(error, "code", str(error))
        code = _opaque_error_code(raw_code, "invalid_request")
        explicit = getattr(error, "status_code", None)
        status = explicit if isinstance(explicit, int) else (409 if code in _CONFLICT_CODES else 400)
    if post:
        _reject(handler, status, code)
    else:
        handler._send(status, {"error": code})


def handle_preset_get(handler, path: str, query, selector) -> bool:
    if path != "/api/v1/presets":
        return False
    try:
        _get_presets(handler, query, selector)
    except (AuthDenied, DevicePairingError, SchedulerRoutingError,
            SquadPresetPolicyError, LayeredConfigError, ValueError, OSError) as error:
        _send_route_error(handler, error, post=False)
    return True


def handle_preset_post(handler, path: str) -> bool:
    routes = {
        "/api/v1/presets/preview": _post_presets_preview,
        "/api/v1/presets/apply": _post_presets_apply,
    }
    route = routes.get(path)
    if route is None:
        return False
    try:
        route(handler)
    except (AuthDenied, DevicePairingError, SchedulerRoutingError,
            SquadPresetPolicyError, LayeredConfigError, ValueError, OSError) as error:
        _send_route_error(handler, error, post=True)
    return True
