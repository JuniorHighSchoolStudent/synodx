"""Layered global and project configuration with fail-closed validation."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError, DEFAULT_COST_BALANCE_MODE, load_public_prior
from synodx.policy.routing.online_calibration_policy import default_online_calibration_policy
from synodx.storage.ledgers.layered_config_persistence import persist_config_scope
from synodx.policy.config.model_selection_config_helper import MODEL_CONTROL_DEFAULTS, build_selection_policy_from_effective_config
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.projects.project_swimlane_topology import ProjectSwimlaneError, validate_swimlane_declarations
from synodx.policy.lifecycle.long_horizon_policy import DEFAULT_LONG_HORIZON_POLICY
from synodx.policy.config.layered_config_mode_auth import apply_mode_authorization_guard, enforce_patch_mode_auth, merge_legacy_non_mode_layer, read_base_layer_for_patch, resolve_authoritative_project_config_path
from synodx.policy.lifecycle.runtime_gc_policy import default_runtime_gc_policy
from synodx.policy.lifecycle.session_rotation_policy import DEFAULT_SESSION_ROTATION_POLICY
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.policy.routing.user_selection_policy import default_audit_capability_policy, default_cascade_routing_policy
from synodx.policy.config.config_alignment import EFFECTIVE_CONFIG_VIEW_SCHEMA, _ALIGNMENT_IDENTITY_FIELDS, _ALIGNMENT_PROBE_FIELDS, build_config_alignment_preview_from_inputs
from synodx.policy.config.config_patch_validators import LayeredConfigError, _DEGRADED_FALLBACK_TIERS, _DICT_FIELDS, _PRUNE_DELTA_DICT_FIELDS, _apply_patch, _changed, _degraded_fallback_tiers, _finite, _merge_trait_min_ranks, _normalize_layer_tier_fields, _parse_layer_taxonomy_version, _prune_project_redundant_overrides as _prune_overrides, _subvalue_matches_global
from synodx.policy.config.config_schema_and_merge import GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, GLOBAL_ONLY_SECURITY_FIELDS, _GLOBAL_ONLY_SECURITY_FIELDS, PROJECT_ONLY_CONFIG_FIELDS, GLOBAL_ONLY_CONFIG_FIELDS, _PLUGIN_ID_RE, _HOST_LABEL_RE, _HOST_CHARS, _POLICY_ERRORS, _HOLD_ERRORS, _SOURCES, _MODES, _PREFS, _AUDIT_GRANULARITIES, _PLAN_CROSS_REVIEW_MODES, _QUORUM_SHORTAGE_STRATEGIES, _DEFAULT_PLAN_CROSS_REVIEW_MODE, _DEFAULT_QUORUM_SHORTAGE_STRATEGY, DEFAULT_QUORUM_MIN_REVIEWERS, DEFAULT_QUORUM_MIN_SUPERVISORS, DEFAULT_ADVISORY_SEATS_ENABLED, DEFAULT_ADVISORY_SEAT_COUNT, _DEFAULT_COST_TOLERANCE_RATIO, _DEFAULT_COST_TOLERANCE_ABS, _DEFAULT_ADVISORY_PAID_COST_CAP_RATIO, _DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC, _DEFAULT_DEFICIT_CLAMP_MAX, _IN_FLIGHT, _GOVERNANCE_DIGEST_KEYS, _FIELDS, _digest, _canonical_digest, _merge_denylist, _merge_pool_denylists, _gate_enabled_flag, _merge_pool_control_entry, _dedup_control_models, _merge_pool_model_controls, _merge_pool_gates, _merge_cascade_policy_layer, _project_gate_lock, _project_relaxes_gate, _merge_layer, _invoke, _prune_project_redundant_overrides, _validate_scope_fields, shortage_advisory_allowed, _mark_advisory_explicit
from synodx.policy.config.config_field_primitives import _limits, _sources, _token, _argv, _rel, _paths, _timeouts, _int_low, _int_range, _port, _text, _choice, _public_prior_path, _float_range, _validate_float_policy, _plugin_id, _enabled_plugins, _plugin_configs, _audit_granularities, _bool_field, _has_control_chars, _valid_hostname, _allowed_hosts
from synodx.policy.config.config_effective_validator import _pool_controls, _binding_pool_model, _bound_forbidden_models, _validate_pool_control_conflicts, _legacy_control_conflicts, _selection_policy, _validate_effective
from synodx.policy.config.config_governance_digest import _governance_payload, _advisory_policy_values, resolve_advisory_and_shortage_policy, compute_effective_governance_policy_digest, _allocation, _preview_body, attach_preview_allocation, _dump_scope, _sanitize_cross_field_probe


def default_global_config_path(home_dir: Path | None = None) -> Path:
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".synodx" / "user-config.json"


def default_project_config_path(project_root: Path) -> Path:
    return resolve_authoritative_project_config_path(project_root)


def _defaults(project_root: Path) -> dict:
    name = Path(project_root).resolve().name or "project"
    config = {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_concurrency_limits": {}, "allowed_model_sources": None,
        "model_credit_multipliers": {},
        "pool_allowed_roles": {}, "cost_balance_mode": DEFAULT_COST_BALANCE_MODE,
        "public_prior_path": None, "pricing_catalog_path": None,
        "online_calibration_policy": default_online_calibration_policy(),
        "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
        "capability_evidence_policy": {},
        "ranking_preference": "capability_first", "project_id": name, "mode": "observe",
        "gate_commands": [], "protected_paths": [], "watchdog_idle_timeout_sec": 60.0,
        "watchdog_wall_timeout_sec": 300.0,
        "quorum_min_reviewers": DEFAULT_QUORUM_MIN_REVIEWERS,
        "quorum_min_supervisors": DEFAULT_QUORUM_MIN_SUPERVISORS,
        "dashboard_port": 8765, "runtime_gc_policy": default_runtime_gc_policy(),
        "session_rotation_policy": dict(DEFAULT_SESSION_ROTATION_POLICY),
        "long_horizon_policy": dict(DEFAULT_LONG_HORIZON_POLICY),
        "swimlanes": [], "workflow_stages": [], "ui_mode": "expert",
        "scheduler_routing": {"default_route": "direct_turn", "default_preferred_pool": None,
                              "allow_auto_failover": True, "max_concurrent_projects": 2},
        "cascade_routing_policy": default_cascade_routing_policy(),
        "audit_capability_policy": default_audit_capability_policy(),
        "enabled_plugins": [], "plugin_configs": {},
        "allowed_import_roots": [], "allowed_remote_hosts": [],
        "probe_budget_per_dispatch": 4,
        "allowed_audit_granularities": ["slice"],
        "allow_manual_audit_receipts": False,
        "require_plan_review": False,
        "plan_cross_review_mode": "on_disagreement",
        "audit_quorum_shortage_strategy": "strict_hold",
        "quorum_shortage_min_reviewers": 1,
        "quorum_shortage_min_supervisors": 1,
        "degraded_audit_fallback_tiers": ["tier_s2"],
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "advisory_seats_enabled": DEFAULT_ADVISORY_SEATS_ENABLED,
        "advisory_seat_count": DEFAULT_ADVISORY_SEAT_COUNT,
        "cost_tolerance_ratio": _DEFAULT_COST_TOLERANCE_RATIO,
        "cost_tolerance_abs": _DEFAULT_COST_TOLERANCE_ABS,
        "advisory_paid_cost_cap_ratio": _DEFAULT_ADVISORY_PAID_COST_CAP_RATIO,
        "deficit_decay_half_life_sec": _DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC,
        "deficit_clamp_max": _DEFAULT_DEFICIT_CLAMP_MAX,
    }
    config.update({key: list(value) if isinstance(value, list) else dict(value)
                   for key, value in MODEL_CONTROL_DEFAULTS.items()})
    return config


def _read_layer(path: Path, schema: str) -> tuple[dict, str | None]:
    if not path.is_file():
        return {}, None
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LayeredConfigError("config_json_invalid") from None
    if not isinstance(data, dict):
        raise LayeredConfigError("config_not_object")
    if data.get("schema") not in (None, schema):
        raise LayeredConfigError("invalid_config_schema")
    return data, _digest(raw)


def _swimlanes_cfg(lanes, stages):
    try:
        return validate_swimlane_declarations(lanes, stages)
    except ProjectSwimlaneError as err:
        raise LayeredConfigError(err.code) from None


def _allowed_roots(value) -> list:
    if isinstance(value, str) or not isinstance(value, list):
        raise LayeredConfigError("allowed_import_roots_invalid")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if (not isinstance(item, str) or not item.strip() or _has_control_chars(item)
                or not os.path.isabs(item)):
            raise LayeredConfigError("allowed_import_roots_invalid")
        try:
            normalized = str(Path(item).resolve(strict=False))
        except (OSError, ValueError):
            raise LayeredConfigError("allowed_import_roots_invalid") from None
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _validate(eff: dict) -> dict:
    return _validate_effective(eff, swimlanes_validator=_swimlanes_cfg, allowed_roots_validator=_allowed_roots)


def _compose(project_root: Path, global_raw: Mapping, project_raw: Mapping):
    _validate_scope_fields(global_raw, "global")
    _validate_scope_fields(project_raw, "project")
    global_norm = _normalize_layer_tier_fields(global_raw, invoke_validator=_invoke)
    project_norm = _normalize_layer_tier_fields(project_raw, invoke_validator=_invoke)
    effective = _defaults(project_root)
    provenance = {key: "default" for key in effective}
    _merge_layer(effective, provenance, global_norm, "global")
    guard = _project_gate_lock(effective, global_norm)
    _merge_layer(effective, provenance, project_norm, "project", project_guard=guard)
    return _validate(_mark_advisory_explicit(effective, global_raw, project_raw)), provenance


def _view(root, g_path, p_path, g_sha, p_sha, effective, provenance, downgrade_reason=None) -> dict:
    view = {
        "schema": EFFECTIVE_CONFIG_VIEW_SCHEMA, "project_root": str(root.resolve()),
        "global_path": str(g_path), "project_path": str(p_path),
        "global_exists": g_path.is_file(), "project_exists": p_path.is_file(),
        "global_sha256": g_sha, "project_sha256": p_sha, "effective": effective,
        "provenance": provenance, "selection_policy": _selection_policy(effective),
        "effective_digest": _canonical_digest(effective),
    }
    if downgrade_reason is not None:
        view["mode_downgrade_reason"] = downgrade_reason
    return view


def _locate(project_root, global_config_path, project_config_path):
    root = Path(project_root)
    g_path = default_global_config_path() if global_config_path is None else Path(global_config_path)
    p_path = default_project_config_path(root) if project_config_path is None else Path(project_config_path)
    return root, g_path, p_path


def load_effective_config(project_root: Path, *, global_config_path: Path | None = None,
                          project_config_path: Path | None = None,
                          owner_key_path: Path | None = None) -> dict:
    root, g_path, p_path = _locate(project_root, global_config_path, project_config_path)
    global_raw, g_sha = _read_layer(g_path, GLOBAL_USER_CONFIG_SCHEMA)
    project_raw, p_sha = _read_layer(p_path, PROJECT_COOP_CONFIG_SCHEMA)
    project_raw, legacy_reason = merge_legacy_non_mode_layer(
        root, project_raw, explicit_project_config=project_config_path is not None,
        authoritative_exists=p_sha is not None, target_path=p_path,
        reader=_read_layer, schema=PROJECT_COOP_CONFIG_SCHEMA)
    effective, provenance = _compose(root, global_raw, project_raw)
    effective, provenance, auth_reason = apply_mode_authorization_guard(
        root, project_raw, effective, provenance, config_path=p_path, owner_key_path=owner_key_path)
    return _view(root, g_path, p_path, g_sha, p_sha, effective, provenance, auth_reason or legacy_reason)


def read_project_layer_config(project_root: Path, *,
                              project_config_path: Path | None = None) -> tuple[dict, str | None]:
    """Read the raw project layer without validation writes or global merging."""
    _root, _g_path, p_path = _locate(project_root, None, project_config_path)
    data, sha = _read_layer(p_path, PROJECT_COOP_CONFIG_SCHEMA)
    if sha is None:
        return {}, None
    return {key: value for key, value in data.items() if key != "schema"}, sha


def _scope_body(path: Path, schema: str) -> dict:
    data, _sha = _read_layer(path, schema)
    return {key: value for key, value in data.items() if key != "schema"}


def _scope_pair(g_path, p_path, target_scope, updated):
    if target_scope == "global":
        return updated, _scope_body(p_path, PROJECT_COOP_CONFIG_SCHEMA)
    return _scope_body(g_path, GLOBAL_USER_CONFIG_SCHEMA), updated


def preview_config_patch(project_root: Path, patch: Mapping, *, target_scope: str = "project",
                         global_config_path: Path | None = None, project_config_path: Path | None = None,
                         candidates: list[dict] | None = None,
                         catalog_candidates: list[dict] | None = None,
                         exec_roles: tuple[str, ...] = ("EXEC-E1", "EXEC-E2"),
                         audit_roles: tuple[str, ...] = ("REVIEW-SPEC", "REVIEW-QUALITY", "SUP")) -> dict:
    if target_scope not in ("global", "project"):
        raise LayeredConfigError("invalid_target_scope")
    if not isinstance(patch, Mapping) or not patch:
        raise LayeredConfigError("empty_config_patch")
    if "mode_authorization" in patch:
        raise LayeredConfigError("mode_authorization_immutable")
    schema = GLOBAL_USER_CONFIG_SCHEMA if target_scope == "global" else PROJECT_COOP_CONFIG_SCHEMA
    if "schema" in patch and patch["schema"] not in (None, schema):
        raise LayeredConfigError("invalid_config_schema")
    _validate_scope_fields(patch, target_scope)
    root, g_path, p_path = _locate(project_root, global_config_path, project_config_path)
    current = load_effective_config(root, global_config_path=g_path, project_config_path=p_path)
    t_path = g_path if target_scope == "global" else p_path
    base_sha = current["global_sha256"] if target_scope == "global" else current["project_sha256"]
    base_layer = read_base_layer_for_patch(root, t_path, target_scope=target_scope, explicit_project_config=(project_config_path is not None), reader=_scope_body, schema=schema)
    updated = _apply_patch(base_layer, patch, allowed_fields=_FIELDS, invoke_validator=_invoke)
    if target_scope == "project":
        _validate_scope_fields(updated, "project")
        global_body = _scope_body(g_path, GLOBAL_USER_CONFIG_SCHEMA)
        _compose(root, global_body, updated)
        updated = _prune_overrides(updated, global_body, invoke_validator=_invoke)
    global_raw, project_raw = _scope_pair(g_path, p_path, target_scope, updated)
    new_eff, new_prov = _compose(root, global_raw, project_raw)
    policy = _selection_policy(new_eff)
    body = _preview_body(target_scope, t_path, base_sha, current, new_eff, new_prov, policy)
    body["control_conflicts"] = _legacy_control_conflicts(new_eff)
    return attach_preview_allocation(body, candidates, exec_roles=exec_roles, audit_roles=audit_roles, catalog_candidates=catalog_candidates) if candidates is not None else body


def _validate_patch_before_cas(root: Path, patch: Mapping, target_scope: str) -> None:
    if target_scope not in ("global", "project"):
        raise LayeredConfigError("invalid_target_scope")
    if not isinstance(patch, Mapping) or not patch:
        raise LayeredConfigError("empty_config_patch")
    if "mode_authorization" in patch:
        raise LayeredConfigError("mode_authorization_immutable")
    schema = GLOBAL_USER_CONFIG_SCHEMA if target_scope == "global" else PROJECT_COOP_CONFIG_SCHEMA
    if "schema" in patch and patch["schema"] not in (None, schema):
        raise LayeredConfigError("invalid_config_schema")
    _validate_scope_fields(patch, target_scope)
    probe = _apply_patch(
        {"schema": schema}, patch,
        allowed_fields=_FIELDS, invoke_validator=_invoke)
    adjusted = _sanitize_cross_field_probe(probe)
    relevant = adjusted if target_scope == "project" else {}
    _compose(root, adjusted if target_scope == "global" else {}, relevant)


def _apply_locked_patch(project_root, patch, *, target_scope, expected_sha256,
                        expected_effective_digest, require_cas, global_config_path,
                        project_config_path, journal_dir, root, g_path, t_path,
                        owner_proof=None, owner_key_path=None) -> dict:
    if require_cas and expected_sha256 is None and t_path.exists():
        _validate_patch_before_cas(root, patch, target_scope)
        raise LayeredConfigError("config_cas_conflict")
    preview = preview_config_patch(root, patch, target_scope=target_scope,
                                   global_config_path=global_config_path,
                                   project_config_path=project_config_path)
    if require_cas and expected_sha256 != preview["base_sha256"]:
        raise LayeredConfigError("config_cas_conflict")
    if expected_effective_digest is not None:
        if (not isinstance(expected_effective_digest, str)
                or not expected_effective_digest
                or expected_effective_digest != preview["base_effective_digest"]):
            raise LayeredConfigError("effective_config_drifted")
    schema = GLOBAL_USER_CONFIG_SCHEMA if target_scope == "global" else PROJECT_COOP_CONFIG_SCHEMA
    base_layer = read_base_layer_for_patch(root, t_path, target_scope=target_scope, explicit_project_config=(project_config_path is not None), reader=_scope_body, schema=schema)
    updated = _apply_patch(base_layer, patch, allowed_fields=_FIELDS, invoke_validator=_invoke)
    if target_scope == "project":
        _validate_scope_fields(updated, "project")
        global_body = _scope_body(g_path, GLOBAL_USER_CONFIG_SCHEMA)
        _compose(root, global_body, updated)
        updated = _prune_overrides(updated, global_body, invoke_validator=_invoke)
    enforce_patch_mode_auth(
        root, patch, updated, target_scope=target_scope,
        project_id=str(preview["next_effective"]["project_id"]),
        owner_proof=owner_proof, owner_key_path=owner_key_path,
        error_factory=LayeredConfigError)
    content = _dump_scope(updated, schema)
    resolved_root = Path(project_root).resolve()
    persist_config_scope(resolved_root, t_path, content, journal_dir)
    reloaded = load_effective_config(resolved_root, global_config_path=global_config_path,
                                     project_config_path=project_config_path,
                                     owner_key_path=owner_key_path)
    new_sha = reloaded["global_sha256"] if target_scope == "global" else reloaded["project_sha256"]
    return {
        "applied": True, "target_scope": target_scope, "target_path": str(t_path),
        "previous_sha256": preview["base_sha256"], "applied_sha256": new_sha,
        "changed_fields": preview["changed_fields"], "effective_config": reloaded,
    }


def _same_lock_path(first: Path, second: Path) -> bool:
    left = os.path.normcase(os.path.abspath(str(first.resolve(strict=False))))
    right = os.path.normcase(os.path.abspath(str(second.resolve(strict=False))))
    return left == right


def apply_config_patch(project_root: Path, patch: Mapping, *, target_scope: str = "project",
                       expected_sha256: str | None = None,
                       expected_effective_digest: str | None = None,
                       require_cas: bool = True,
                       global_config_path: Path | None = None, project_config_path: Path | None = None,
                       journal_dir: Path | None = None, owner_proof=None,
                       owner_key_path: Path | None = None) -> dict:
    if target_scope not in ("global", "project"):
        raise LayeredConfigError("invalid_target_scope")
    root, g_path, p_path = _locate(project_root, global_config_path, project_config_path)
    t_path = g_path if target_scope == "global" else p_path
    lock_err = lambda: LayeredConfigError("config_lock_failed")
    try:
        g_path.parent.mkdir(parents=True, exist_ok=True)
        if target_scope == "project":
            p_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise LayeredConfigError("config_lock_failed") from error
    kwargs = {
        "target_scope": target_scope,
        "expected_sha256": expected_sha256,
        "expected_effective_digest": expected_effective_digest,
        "require_cas": require_cas,
        "global_config_path": global_config_path,
        "project_config_path": project_config_path,
        "journal_dir": journal_dir,
        "root": root,
        "g_path": g_path,
        "t_path": t_path,
        "owner_proof": owner_proof,
        "owner_key_path": owner_key_path,
    }
    with locked_file(g_path, lock_error_factory=lock_err):
        if target_scope == "project" and not _same_lock_path(g_path, p_path):
            with locked_file(p_path, lock_error_factory=lock_err):
                return _apply_locked_patch(project_root, patch, **kwargs)
        return _apply_locked_patch(project_root, patch, **kwargs)


def load_public_prior_for_config(project_root: Path, effective: Mapping) -> dict | None:
    """Load the configured public prior, mapping policy errors to config errors."""
    config = effective if isinstance(effective, Mapping) else {}
    try:
        return load_public_prior(
            project_root, config.get("public_prior_path"),
            allowed_import_roots=config.get("allowed_import_roots") or ())
    except CostQuotaPolicyError as err:
        raise LayeredConfigError(err.code) from None


def _alignment_discovered_rows(root: Path) -> list:
    paths = (resolve_project_runtime_dir(root) / "discovered-models.json",
             root / ".synodx" / "discovered-models.json")
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, UnicodeError):
            continue
        container_ver = (
            data.get("tier_taxonomy_version")
            if isinstance(data, Mapping) else None
        )
        payload = data
        if isinstance(payload, Mapping):
            payload = next((payload[key] for key in ("models", "candidates", "profiles")
                            if key in payload), [])
        if isinstance(payload, Mapping):
            payload = list(payload.values())
        if isinstance(payload, list):
            if container_ver is None:
                return payload
            return [
                ({**item, "tier_taxonomy_version": container_ver}
                 if isinstance(item, Mapping) and "tier_taxonomy_version" not in item
                 else item)
                for item in payload
            ]
    return []


def build_config_alignment_preview(project_root: Path, effective: Mapping, *,
                                   audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                                   models=None) -> dict:
    """Per-pool alignment preview across exec roles and configured audit roles."""
    return build_config_alignment_preview_from_inputs(
        project_root, effective, audit_roles=audit_roles, models=models,
        discovered_rows_loader=_alignment_discovered_rows,
        public_prior_loader=load_public_prior_for_config)
