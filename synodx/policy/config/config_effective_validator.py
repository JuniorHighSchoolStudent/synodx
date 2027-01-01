"""Layer 2 纯计算：有效分层配置归一化与跨字段策略冲突校验。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.policy.plan_review.plan_shortage import S1_REVIEW_MODES
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.routing.cost_quota_policy import DEFAULT_COST_BALANCE_MODE
from synodx.policy.routing.cost_routing_policy import normalize_model_credit_multipliers
from synodx.policy.routing.online_calibration_policy import (
    default_online_calibration_policy,
    normalize_online_calibration_policy,
)
from synodx.policy.config.model_selection_config_helper import (
    MODEL_CONTROL_DEFAULTS,
    binding_explicitly_targets_pool,
    build_selection_policy_from_effective_config,
    normalize_pool_model_controls,
    pool_control_forbids_model,
    resolve_effective_pool_model_controls,
    validate_model_control_config,
)
from synodx.policy.routing.pool_gate_policy import normalize_pool_gates
from synodx.policy.lifecycle.long_horizon_policy import (
    DEFAULT_LONG_HORIZON_POLICY,
    normalize_long_horizon_policy,
)
from synodx.policy.lifecycle.runtime_gc_policy import (
    default_runtime_gc_policy,
    normalize_runtime_gc_policy,
)
from synodx.policy.routing.scheduler_routing_policy import normalize_scheduler_routing
from synodx.policy.lifecycle.session_rotation_policy import (
    DEFAULT_SESSION_ROTATION_POLICY,
    normalize_session_rotation_policy,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
)
from synodx.policy.routing.user_selection_policy import (
    ALL_TIERS,
    SELECTION_POLICY_SCHEMA,
    default_audit_capability_policy,
    default_cascade_routing_policy,
    normalize_audit_capability_policy,
    normalize_cascade_routing_policy,
    normalize_cost_balance_mode,
    normalize_pool_allowed_roles,
    normalize_pool_usage_weights,
    validate_selection_policy,
)
from synodx.policy.config.config_field_primitives import _allowed_hosts, _argv, _audit_granularities, _bool_field, _choice, _enabled_plugins, _int_low, _int_range, _limits, _paths, _plugin_configs, _port, _pricing_catalog_path, _public_prior_path, _sources, _text, _timeouts, _validate_float_policy, normalize_approved_verifiers
from synodx.policy.config.config_patch_validators import LayeredConfigError, _degraded_fallback_tiers, _parse_layer_taxonomy_version
from synodx.policy.config.config_schema_and_merge import (
    DEFAULT_ADVISORY_SEAT_COUNT,
    DEFAULT_ADVISORY_SEATS_ENABLED,
    DEFAULT_QUORUM_MIN_REVIEWERS,
    DEFAULT_QUORUM_MIN_SUPERVISORS,
    _DEFAULT_ADVISORY_PAID_COST_CAP_RATIO,
    _DEFAULT_COST_TOLERANCE_ABS,
    _DEFAULT_COST_TOLERANCE_RATIO,
    _DEFAULT_DEFICIT_CLAMP_MAX,
    _DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC,
    _MODES,
    _PLAN_CROSS_REVIEW_MODES,
    _POLICY_ERRORS,
    _PREFS,
    _QUORUM_SHORTAGE_STRATEGIES,
    _invoke,
)


def build_default_effective_config(project_id: str, *, audit_cap_factory=None) -> dict:
    name = str(project_id or "").strip() or "project"
    audit_cap_fn = default_audit_capability_policy if audit_cap_factory is None else audit_cap_factory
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
        "gate_commands": [], "approved_verifiers": {}, "protected_paths": [], "watchdog_idle_timeout_sec": 60.0,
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
        "audit_capability_policy": audit_cap_fn(),
        "routine_package_review_policy": default_routine_package_review_policy(),
        "enabled_plugins": [], "plugin_configs": {},
        "allowed_import_roots": [], "allowed_remote_hosts": [],
        "probe_budget_per_dispatch": 4,
        "allowed_audit_granularities": ["slice"],
        "allow_manual_audit_receipts": False,
        "require_plan_review": False,
        "s1_review_mode": "legacy",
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


def _pool_controls(value) -> dict:
    try:
        return normalize_pool_model_controls(value)
    except ValueError:
        raise LayeredConfigError("pool_model_controls_invalid") from None


def _binding_pool_model(raw) -> tuple[str, str] | None:
    text = str(raw).strip()
    if text.startswith("model:"):
        return None
    target = text[len("profile:"):].strip() if text.startswith("profile:") else text
    if ":" not in target:
        return None
    pool, model = (part.strip() for part in target.split(":", 1))
    return (pool, model) if pool and model else None


def _bound_forbidden_models(pool: str, bindings: Mapping, eff: Mapping) -> list[str]:
    result = []
    for role, raw in bindings.items():
        pair = _binding_pool_model(raw)
        if (pair is not None and pair[0] == pool
                and binding_explicitly_targets_pool(role, pool, pair[1], bindings)
                and pool_control_forbids_model(eff, pool, pair[1])):
            result.append(pair[1])
    return result


def _validate_pool_control_conflicts(eff: Mapping) -> None:
    controls = eff["pool_model_controls"]
    if not controls:
        return
    try:
        effective = resolve_effective_pool_model_controls(eff)
    except ValueError:
        raise LayeredConfigError("pool_model_controls_conflict") from None
    bindings = eff["role_model_bindings"]
    preferred = eff["pool_preferred_models"]
    for pool, ctrl in controls.items():
        row = effective[pool]
        if set(row["denied_models"]) & set(row["allowed_models"]):
            raise LayeredConfigError("pool_model_controls_conflict")
        if (ctrl["allowed_models"] and eff["pool_include_models"].get(pool)
                and not row["allowed_models"]):
            raise LayeredConfigError("pool_model_controls_conflict")
        forbidden = [model for model in preferred.get(pool, [])
                     if pool_control_forbids_model(eff, pool, model)]
        forbidden.extend(_bound_forbidden_models(pool, bindings, eff))
        if forbidden:
            raise LayeredConfigError("pool_model_controls_conflict")


def _legacy_control_conflicts(eff: Mapping) -> list[dict]:
    controls = eff["pool_model_controls"]
    bindings = eff["role_model_bindings"]
    conflicts = []
    for pool, models in eff["pool_preferred_models"].items():
        if pool in controls:
            continue
        for model in models:
            if pool_control_forbids_model(eff, pool, model):
                conflicts.append({"pool": pool, "model": model,
                                  "source": "pool_preferred_models"})
    for role, raw in bindings.items():
        pair = _binding_pool_model(raw)
        if (pair is None or pair[0] in controls
                or not binding_explicitly_targets_pool(role, pair[0], pair[1], bindings)):
            continue
        if pool_control_forbids_model(eff, pair[0], pair[1]):
            conflicts.append({"pool": pair[0], "model": pair[1],
                              "source": "role_model_bindings", "role": role})
    return conflicts


def _selection_policy(eff: dict) -> dict:
    policy = build_selection_policy_from_effective_config(eff)
    policy["schema"] = SELECTION_POLICY_SCHEMA
    try:
        validate_selection_policy(policy)
    except _POLICY_ERRORS as err:
        raise LayeredConfigError(err.code) from None
    return policy


def _validate_pricing_and_calibration(eff: dict) -> None:
    eff["public_prior_path"] = _public_prior_path(eff["public_prior_path"])
    eff["pricing_catalog_path"] = _pricing_catalog_path(eff.get("pricing_catalog_path"))
    eff["online_calibration_policy"] = _invoke(
        normalize_online_calibration_policy, eff.get("online_calibration_policy"))
    eff["cascade_routing_policy"] = _invoke(
        normalize_cascade_routing_policy, eff["cascade_routing_policy"])
    eff["audit_capability_policy"] = _invoke(
        normalize_audit_capability_policy, eff["audit_capability_policy"])
    eff["routine_package_review_policy"] = _invoke(
        normalize_routine_package_review_policy, eff.get("routine_package_review_policy"))
    eff["approved_verifiers"] = normalize_approved_verifiers(eff.get("approved_verifiers"))


def _validate_effective(eff: dict, *, swimlanes_validator=None,
                        allowed_roots_validator=None) -> dict:
    eff = dict(eff)
    tiers = eff["audit_role_min_tiers"]
    if not isinstance(tiers, Mapping):
        raise LayeredConfigError("invalid_selection_policy")
    eff["audit_role_min_tiers"] = dict(tiers)
    eff["pool_gates"] = _invoke(normalize_pool_gates, eff["pool_gates"])
    eff["pool_usage_weights"] = _invoke(normalize_pool_usage_weights, eff["pool_usage_weights"])
    eff["capability_evidence_policy"] = _invoke(resolve_evidence_policy, eff)
    eff["pool_concurrency_limits"] = _limits(eff["pool_concurrency_limits"])
    eff["model_credit_multipliers"] = _invoke(
        normalize_model_credit_multipliers, eff["model_credit_multipliers"])
    eff["pool_allowed_roles"] = _invoke(
        normalize_pool_allowed_roles, eff["pool_allowed_roles"])
    eff["cost_balance_mode"] = _invoke(
        normalize_cost_balance_mode, eff["cost_balance_mode"])
    _validate_pricing_and_calibration(eff)
    eff["runtime_gc_policy"] = _invoke(normalize_runtime_gc_policy, eff["runtime_gc_policy"])
    eff["scheduler_routing"] = _invoke(normalize_scheduler_routing, eff["scheduler_routing"])
    eff["session_rotation_policy"] = _invoke(
        normalize_session_rotation_policy, eff["session_rotation_policy"])
    eff["long_horizon_policy"] = _invoke(
        normalize_long_horizon_policy, eff.get("long_horizon_policy"))
    eff["allowed_model_sources"] = _sources(eff["allowed_model_sources"])
    eff["enabled_plugins"] = _enabled_plugins(eff["enabled_plugins"])
    eff["plugin_configs"] = _plugin_configs(eff["plugin_configs"])
    if allowed_roots_validator is None and eff["allowed_import_roots"]:
        raise LayeredConfigError("allowed_roots_validator_required")
    eff["allowed_import_roots"] = (
        allowed_roots_validator(eff["allowed_import_roots"])
        if allowed_roots_validator is not None else [])
    eff["allowed_remote_hosts"] = _allowed_hosts(eff["allowed_remote_hosts"])
    eff["project_id"] = _text(eff["project_id"], "project_id_invalid")
    eff["mode"] = _choice(eff["mode"], _MODES, "mode_invalid")
    eff["ranking_preference"] = _choice(eff["ranking_preference"], _PREFS, "invalid_selection_policy")
    eff["gate_commands"] = _argv(eff["gate_commands"])
    eff["protected_paths"] = _paths(eff["protected_paths"])
    _timeouts(eff)
    eff["quorum_min_reviewers"] = _int_low(eff["quorum_min_reviewers"], 2, "quorum_invalid")
    eff["quorum_min_supervisors"] = _int_low(eff["quorum_min_supervisors"], 1, "quorum_invalid")
    eff["probe_budget_per_dispatch"] = _int_low(
        eff["probe_budget_per_dispatch"], 0, "probe_budget_per_dispatch_invalid")
    eff["allowed_audit_granularities"] = _audit_granularities(
        eff["allowed_audit_granularities"])
    eff["allow_manual_audit_receipts"] = _bool_field(
        eff["allow_manual_audit_receipts"], "allow_manual_audit_receipts_invalid")
    eff["require_plan_review"] = _bool_field(
        eff["require_plan_review"], "require_plan_review_invalid")
    eff["s1_review_mode"] = _choice(
        eff["s1_review_mode"], S1_REVIEW_MODES, "s1_review_mode_invalid")
    eff["plan_cross_review_mode"] = _choice(
        eff["plan_cross_review_mode"], _PLAN_CROSS_REVIEW_MODES, "plan_cross_review_mode_invalid")
    eff["audit_quorum_shortage_strategy"] = _choice(
        eff["audit_quorum_shortage_strategy"],
        _QUORUM_SHORTAGE_STRATEGIES,
        "audit_quorum_shortage_strategy_invalid",
    )
    eff["quorum_shortage_min_reviewers"] = _int_range(
        eff["quorum_shortage_min_reviewers"],
        1,
        eff["quorum_min_reviewers"],
        "quorum_shortage_min_reviewers_invalid",
    )
    eff["quorum_shortage_min_supervisors"] = _int_range(
        eff["quorum_shortage_min_supervisors"],
        1,
        eff["quorum_min_supervisors"],
        "quorum_shortage_min_supervisors_invalid",
    )
    eff["degraded_audit_fallback_tiers"] = _degraded_fallback_tiers(
        eff["degraded_audit_fallback_tiers"],
        taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
    _parse_layer_taxonomy_version(
        eff.get("tier_taxonomy_version"), default=CURRENT_TIER_TAXONOMY_VERSION)
    eff["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    eff["advisory_seats_enabled"] = _bool_field(
        eff["advisory_seats_enabled"], "advisory_seats_enabled_invalid")
    eff["advisory_seat_count"] = _int_range(
        eff["advisory_seat_count"], 0, 4, "advisory_seat_count_invalid")
    _validate_float_policy(eff)
    eff["dashboard_port"] = _port(eff["dashboard_port"])
    eff["ui_mode"] = _choice(eff["ui_mode"], ("simple", "expert"), "ui_mode_invalid")
    if swimlanes_validator is None and (eff["swimlanes"] or eff["workflow_stages"]):
        raise LayeredConfigError("swimlanes_validator_required")
    eff["swimlanes"], eff["workflow_stages"] = (
        swimlanes_validator(eff["swimlanes"], eff["workflow_stages"])
        if swimlanes_validator is not None
        else (eff["swimlanes"], eff["workflow_stages"]))
    eff["pool_model_controls"] = _pool_controls(eff["pool_model_controls"])
    try:
        eff.update(validate_model_control_config(eff, ALL_TIERS))
    except ValueError as err:
        raise LayeredConfigError(getattr(err, "code", str(err))) from None
    _validate_pool_control_conflicts(eff)
    _selection_policy(eff)
    return eff
