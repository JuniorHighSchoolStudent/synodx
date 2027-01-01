"""Layer 2 纯计算：分层配置字段常量、校验错误映射与跨层合并。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_policy import CapabilityEvidencePolicyError
from synodx.policy.allocator.allocator_shortage_policy import (
    ADVISORY_SHORTAGE_STRATEGIES,
    P1_OBJECTIVE_DEFAULTS,
    VALID_QUORUM_SHORTAGE_STRATEGIES,
)
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError
from synodx.policy.routing.cost_routing_policy import CostRoutingPolicyError
from synodx.policy.routing.online_calibration_policy import OnlineCalibrationPolicyError
from synodx.policy.config.model_selection_config_helper import normalize_pool_model_controls
from synodx.policy.routing.pool_gate_policy import PoolGatePolicyError
from synodx.policy.lifecycle.long_horizon_policy import LongHorizonPolicyError
from synodx.policy.lifecycle.runtime_gc_policy import RuntimeGcPolicyError
from synodx.policy.routing.scheduler_routing_policy import SchedulerRoutingError
from synodx.policy.lifecycle.session_rotation_policy import SessionRotationPolicyError
from synodx.policy.plan_review.routine_review_scope_policy import RoutineReviewScopePolicyError
from synodx.policy.routing.user_selection_policy import SelectionPolicyError
from synodx.policy.config.config_patch_validators import LayeredConfigError, _DICT_FIELDS, _merge_trait_min_ranks, _prune_project_redundant_overrides as _prune_overrides

GLOBAL_USER_CONFIG_SCHEMA = "user-global-config/1"
PROJECT_COOP_CONFIG_SCHEMA = "project-coop-config/1"
GLOBAL_ONLY_SECURITY_FIELDS = ("allowed_import_roots", "allowed_remote_hosts")
_GLOBAL_ONLY_SECURITY_FIELDS = GLOBAL_ONLY_SECURITY_FIELDS
PROJECT_ONLY_CONFIG_FIELDS: frozenset[str] = frozenset({
    "ranking_preference", "cost_balance_mode", "require_plan_review",
    "plan_cross_review_mode", "s1_review_mode", "quorum_min_reviewers", "quorum_min_supervisors",
    "audit_role_min_tiers", "audit_quorum_shortage_strategy",
    "quorum_shortage_min_reviewers", "quorum_shortage_min_supervisors",
    "degraded_audit_fallback_tiers", "advisory_seats_enabled", "advisory_seat_count",
    "enabled_plugins", "plugin_configs", "role_model_bindings",
    "pool_allowed_roles", "pool_include_models", "pool_preferred_models",
    "allowed_audit_granularities", "allow_manual_audit_receipts",
    "gate_commands", "approved_verifiers", "protected_paths", "swimlanes", "workflow_stages",
    "scheduler_routing", "session_rotation_policy", "long_horizon_policy",
    "mode_authorization", "cascade_routing_policy",
    "audit_capability_policy", "routine_package_review_policy",
    "project_id", "mode",
})
GLOBAL_ONLY_CONFIG_FIELDS: frozenset[str] = frozenset({
    "allowed_import_roots", "allowed_remote_hosts", "dashboard_port",
    "pool_concurrency_limits", "runtime_gc_policy",
})
_PLUGIN_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")
_POLICY_ERRORS = (SelectionPolicyError, PoolGatePolicyError, CapabilityEvidencePolicyError, CostRoutingPolicyError, OnlineCalibrationPolicyError, RuntimeGcPolicyError, SchedulerRoutingError, SessionRotationPolicyError, LongHorizonPolicyError, RoutineReviewScopePolicyError)
_HOLD_ERRORS = (AllocationHoldError, SelectionPolicyError, PoolGatePolicyError, ValueError)
_SOURCES = frozenset({"official", "custom"})
_MODES = frozenset({"observe", "active"})
_PREFS = frozenset({"capability_first", "cost_first"})
_AUDIT_GRANULARITIES = frozenset({"slice", "work_package"})
_PLAN_CROSS_REVIEW_MODES = frozenset({"on_disagreement", "always"})
_QUORUM_SHORTAGE_STRATEGIES = VALID_QUORUM_SHORTAGE_STRATEGIES
_ADVISORY_SHORTAGE_STRATEGIES = ADVISORY_SHORTAGE_STRATEGIES
_DEFAULT_PLAN_CROSS_REVIEW_MODE = "on_disagreement"
_DEFAULT_QUORUM_SHORTAGE_STRATEGY = "strict_hold"
DEFAULT_QUORUM_MIN_REVIEWERS = 2
DEFAULT_QUORUM_MIN_SUPERVISORS = 1
DEFAULT_ADVISORY_SEATS_ENABLED = True
DEFAULT_ADVISORY_SEAT_COUNT = 1
_DEFAULT_COST_TOLERANCE_RATIO = P1_OBJECTIVE_DEFAULTS["cost_tolerance_ratio"]
_DEFAULT_COST_TOLERANCE_ABS = P1_OBJECTIVE_DEFAULTS["cost_tolerance_abs"]
_DEFAULT_ADVISORY_PAID_COST_CAP_RATIO = P1_OBJECTIVE_DEFAULTS["advisory_paid_cost_cap_ratio"]
_DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC = P1_OBJECTIVE_DEFAULTS["deficit_decay_half_life_sec"]
_DEFAULT_DEFICIT_CLAMP_MAX = P1_OBJECTIVE_DEFAULTS["deficit_clamp_max"]
_IN_FLIGHT = "existing_attempts_keep_pinned_version"
_GOVERNANCE_DIGEST_KEYS = (
    "pool_gates", "default_pool_enabled", "enforce_pool_gates",
    "quorum_min_reviewers", "quorum_min_supervisors",
    "allowed_audit_granularities", "allow_manual_audit_receipts",
    "audit_role_min_tiers",
)
_FIELDS: frozenset[str] = frozenset({
    "advisory_paid_cost_cap_ratio", "advisory_seat_count",
    "advisory_seats_enabled", "allow_manual_audit_receipts",
    "allowed_audit_granularities", "allowed_import_roots",
    "allowed_model_sources", "allowed_remote_hosts", "approved_verifiers",
    "audit_capability_policy", "audit_quorum_shortage_strategy",
    "audit_role_min_tiers", "capability_evidence_policy",
    "cascade_routing_policy", "cost_balance_mode", "cost_tolerance_abs",
    "cost_tolerance_ratio", "dashboard_port", "default_pool_enabled",
    "deficit_clamp_max", "deficit_decay_half_life_sec",
    "degraded_audit_fallback_tiers", "enabled_plugins",
    "enforce_pool_gates", "exclude_families", "exclude_model_prefixes",
    "exclude_models", "gate_commands", "include_families", "include_models",
    "mode", "mode_authorization", "long_horizon_policy", "model_credit_multipliers", "model_tier_overrides",
    "online_calibration_policy", "plan_cross_review_mode", "s1_review_mode", "plugin_configs",
    "pool_allowed_roles", "pool_concurrency_limits", "pool_exclude_models",
    "pool_gates", "pool_include_models", "pool_model_controls",
    "pool_preferred_models", "pool_usage_weights", "pricing_catalog_path",
    "probe_budget_per_dispatch", "project_id",
    "protected_paths", "public_prior_path", "quorum_min_reviewers",
    "quorum_min_supervisors", "quorum_shortage_min_reviewers",
    "routine_package_review_policy",
    "quorum_shortage_min_supervisors", "ranking_preference",
    "require_plan_review", "role_model_bindings", "runtime_gc_policy",
    "scheduler_routing", "session_rotation_policy", "swimlanes",
    "tier_taxonomy_version", "ui_mode", "watchdog_idle_timeout_sec",
    "watchdog_wall_timeout_sec", "workflow_stages",
})


def shortage_advisory_allowed(source: Mapping | None) -> bool:
    if not isinstance(source, Mapping):
        return False
    strategy = source.get("audit_quorum_shortage_strategy")
    if strategy not in _ADVISORY_SHORTAGE_STRATEGIES:
        return False
    enabled = source.get("advisory_seats_enabled")
    if enabled is True:
        return True
    return enabled is False and source.get("advisory_seats_explicit") is False


def _mark_advisory_explicit(effective: dict, global_raw: Mapping,
                            project_raw: Mapping) -> dict:
    explicit_adv = (("advisory_seats_enabled" in global_raw)
                    or ("advisory_seats_enabled" in project_raw))
    if (not explicit_adv
            and effective.get("advisory_seats_enabled") is False
            and effective["audit_quorum_shortage_strategy"] in _ADVISORY_SHORTAGE_STRATEGIES):
        effective["advisory_seats_explicit"] = False
    return effective


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical_digest(payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _digest(text.encode("utf-8"))


def _merge_denylist(base_items, overlay_items):
    if not isinstance(base_items, list):
        return base_items
    if not isinstance(overlay_items, list):
        return overlay_items
    merged = []
    seen: set[str] = set()
    for item in (*base_items, *overlay_items):
        if isinstance(item, str):
            norm = item.strip()
            if norm:
                if norm in seen:
                    continue
                seen.add(norm)
        merged.append(item)
    return merged


def _merge_pool_denylists(base_map: Mapping, overlay_map: Mapping) -> dict:
    merged = dict(base_map)
    stripped_index = {
        key.strip(): key for key in merged
        if isinstance(key, str) and key.strip()
    }
    for raw_pool, raw_models in overlay_map.items():
        if isinstance(raw_pool, str) and raw_pool.strip():
            existing_key = stripped_index.get(raw_pool.strip())
        elif raw_pool in merged:
            existing_key = raw_pool
        else:
            existing_key = None
        if existing_key is not None:
            if not isinstance(merged[existing_key], list):
                continue
            if isinstance(raw_models, list):
                merged[existing_key] = _merge_denylist(merged[existing_key], raw_models)
            else:
                merged[existing_key] = raw_models
        else:
            merged[raw_pool] = raw_models
    return merged


def _gate_enabled_flag(entry) -> bool | None:
    if type(entry) is bool:
        return entry
    if (isinstance(entry, Mapping) and type(entry.get("enabled")) is bool
            and set(entry) <= {"enabled", "reason"}
            and (entry.get("reason") is None or isinstance(entry.get("reason"), str))):
        return entry["enabled"]
    return None


def _merge_pool_control_entry(base_entry: Mapping, overlay_entry: Mapping) -> dict:
    base_denied = base_entry["denied_models"]
    overlay_denied = overlay_entry["denied_models"]
    base_allowed = base_entry["allowed_models"]
    overlay_allowed = overlay_entry["allowed_models"]
    if base_allowed and overlay_allowed:
        allowed = [item for item in base_allowed if item in overlay_allowed]
        if not allowed:
            raise LayeredConfigError("pool_model_controls_conflict")
    else:
        allowed = list(base_allowed or overlay_allowed)
    return {
        "denied_models": _dedup_control_models(base_denied, overlay_denied),
        "allowed_models": allowed,
        "default_auto_call": bool(
            base_entry["default_auto_call"] and overlay_entry["default_auto_call"]),
    }


def _dedup_control_models(*groups) -> list[str]:
    result, seen = [], set()
    for group in groups:
        for item in group:
            if item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _merge_pool_model_controls(base_map: Mapping, overlay_map: Mapping) -> dict:
    try:
        base = normalize_pool_model_controls(base_map)
        overlay = normalize_pool_model_controls(overlay_map)
    except ValueError:
        raise LayeredConfigError("pool_model_controls_invalid") from None
    merged = dict(base)
    for pool, entry in overlay.items():
        merged[pool] = (_merge_pool_control_entry(base[pool], entry)
                        if pool in base else entry)
    return merged


def _merge_pool_gates(base_gates: Mapping, overlay_gates: Mapping) -> dict:
    merged = dict(base_gates)
    for pool_id, overlay_gate in overlay_gates.items():
        base_flag = _gate_enabled_flag(merged.get(pool_id))
        overlay_flag = _gate_enabled_flag(overlay_gate)
        if base_flag is False and overlay_flag is True:
            continue
        merged[pool_id] = overlay_gate
    return merged


def _merge_cascade_policy_layer(base_policy: Mapping, overlay: Mapping) -> dict:
    merged = dict(base_policy)
    for sub, sub_val in overlay.items():
        if sub == "trait_min_exec_ranks" and isinstance(sub_val, Mapping):
            ranks = _merge_trait_min_ranks(merged.get(sub), sub_val)
            if ranks:
                merged[sub] = ranks
            else:
                merged.pop(sub, None)
        else:
            merged[sub] = sub_val
    return merged


def _project_gate_lock(base: Mapping, global_raw: Mapping) -> dict:
    """Snapshot host-authoritative pool gate locks before the project layer merges."""
    gates = base.get("pool_gates")
    host_disabled_pool = (
        isinstance(gates, Mapping)
        and any(_gate_enabled_flag(entry) is False for entry in gates.values())
    )
    default_disabled = base.get("default_pool_enabled") is False
    host_explicit_enforce = global_raw.get("enforce_pool_gates") is True
    return {
        "enforce_true": host_disabled_pool or default_disabled or host_explicit_enforce,
        "default_false": default_disabled,
    }


def _project_relaxes_gate(key: str, value, guard: Mapping) -> bool:
    if key == "enforce_pool_gates":
        return value is False and guard["enforce_true"] is True
    if key == "default_pool_enabled":
        return value is True and guard["default_false"] is True
    return False


def _merge_layer(base: dict, provenance: dict, overlay: Mapping, source: str,
                 project_guard: Mapping | None = None) -> None:
    for key, value in overlay.items():
        if key == "schema":
            continue
        if key not in _FIELDS:
            raise LayeredConfigError("unknown_config_field")
        if (source == "project" and project_guard is not None
                and _project_relaxes_gate(key, value, project_guard)):
            continue
        if key == "exclude_models":
            base[key] = _merge_denylist(base.get(key), value)
        elif key == "pool_exclude_models":
            if not isinstance(base.get(key), dict):
                continue
            base[key] = _merge_pool_denylists(base[key], value) if isinstance(value, Mapping) else value
        elif key == "pool_model_controls":
            base[key] = _merge_pool_model_controls(base.get(key) or {}, value)
        elif key == "pool_gates" and isinstance(value, Mapping) and isinstance(base.get(key), dict):
            base[key] = _merge_pool_gates(base[key], value)
        elif (key == "cascade_routing_policy" and isinstance(value, Mapping)
              and isinstance(base.get(key), dict)):
            base[key] = _merge_cascade_policy_layer(base[key], value)
        elif key in _DICT_FIELDS and isinstance(value, Mapping) and isinstance(base.get(key), dict):
            merged = dict(base[key])
            merged.update(value)
            base[key] = merged
        else:
            base[key] = value
        provenance[key] = source


def _invoke(fn, value):
    try:
        return fn(value)
    except _POLICY_ERRORS as err:
        raise LayeredConfigError(err.code) from None


def _prune_project_redundant_overrides(project_body: Mapping, global_body: Mapping) -> dict:
    """Bind the source-module policy-error mapper for external 2-arg callers."""
    return _prune_overrides(project_body, global_body, invoke_validator=_invoke)


def _validate_scope_fields(data: Mapping, scope: str) -> None:
    if scope == "global":
        if any(key in PROJECT_ONLY_CONFIG_FIELDS for key in data):
            raise LayeredConfigError("project_only_field_in_global_config")
    elif scope == "project":
        if any(key in GLOBAL_ONLY_CONFIG_FIELDS for key in data):
            raise LayeredConfigError("global_only_field_in_project_config")
