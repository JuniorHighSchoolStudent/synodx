"""Layer 2 纯计算：治理策略摘要、配置预览体与分配预览附件。"""

from __future__ import annotations

import json
from collections.abc import Mapping

from synodx.policy.plan_review.plan_shortage import S1_REVIEW_MODES
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier
from synodx.policy.routing.pool_gate_policy import normalize_pool_gates
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
)
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy, default_audit_capability_policy, normalize_audit_capability_policy
from synodx.policy.config.config_alignment import EFFECTIVE_CONFIG_VIEW_SCHEMA
from synodx.policy.config.config_field_primitives import _audit_granularities, _bool_field, _choice, _int_low, _int_range
from synodx.policy.config.config_field_primitives import normalize_approved_verifiers
from synodx.policy.config.config_patch_validators import LayeredConfigError, _changed, _degraded_fallback_tiers, _finite, _parse_layer_taxonomy_version
from synodx.policy.config.config_schema_and_merge import _DEFAULT_PLAN_CROSS_REVIEW_MODE, _DEFAULT_QUORUM_SHORTAGE_STRATEGY, _GOVERNANCE_DIGEST_KEYS, _HOLD_ERRORS, _IN_FLIGHT, _PLAN_CROSS_REVIEW_MODES, _QUORUM_SHORTAGE_STRATEGIES, DEFAULT_ADVISORY_SEAT_COUNT, DEFAULT_ADVISORY_SEATS_ENABLED, DEFAULT_QUORUM_MIN_REVIEWERS, DEFAULT_QUORUM_MIN_SUPERVISORS, _canonical_digest, _invoke, shortage_advisory_allowed


def _governance_payload(source: Mapping) -> dict:
    if source.get("schema") == EFFECTIVE_CONFIG_VIEW_SCHEMA and "effective" in source:
        nested = source.get("effective")
        if not isinstance(nested, Mapping):
            raise LayeredConfigError("governance_policy_config_invalid")
        source = nested
    if not isinstance(source, Mapping):
        raise LayeredConfigError("governance_policy_config_invalid")
    missing = [key for key in _GOVERNANCE_DIGEST_KEYS if key not in source]
    if missing:
        raise LayeredConfigError("governance_policy_config_invalid")
    source_ver = _parse_layer_taxonomy_version(
        source.get("tier_taxonomy_version"), default=1)
    tiers = source.get("audit_role_min_tiers")
    if not isinstance(tiers, Mapping) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in tiers.items()):
        raise LayeredConfigError("governance_policy_config_invalid")
    norm_tiers = {
        key: normalize_capability_tier(value, taxonomy_version=source_ver) or value
        for key, value in tiers.items()
    }
    payload = {
        "pool_gates": _invoke(normalize_pool_gates, source["pool_gates"]),
        "default_pool_enabled": _bool_field(
            source["default_pool_enabled"], "governance_policy_config_invalid"),
        "enforce_pool_gates": _bool_field(
            source["enforce_pool_gates"], "governance_policy_config_invalid"),
        "quorum_min_reviewers": _int_low(
            source["quorum_min_reviewers"], 2, "governance_policy_config_invalid"),
        "quorum_min_supervisors": _int_low(
            source["quorum_min_supervisors"], 1, "governance_policy_config_invalid"),
        "allowed_audit_granularities": _audit_granularities(
            source["allowed_audit_granularities"]),
        "allow_manual_audit_receipts": _bool_field(
            source["allow_manual_audit_receipts"],
            "governance_policy_config_invalid"),
        "audit_role_min_tiers": dict(sorted(norm_tiers.items())),
    }
    mode = _choice(source.get("s1_review_mode", "legacy"), S1_REVIEW_MODES, "s1_review_mode_invalid")
    if mode != "legacy":
        payload["s1_review_mode"] = mode
    if source.get("require_plan_review") is True:
        payload["require_plan_review"] = True
    mode = _choice(
        source.get("plan_cross_review_mode", _DEFAULT_PLAN_CROSS_REVIEW_MODE),
        _PLAN_CROSS_REVIEW_MODES,
        "plan_cross_review_mode_invalid",
    )
    if mode != _DEFAULT_PLAN_CROSS_REVIEW_MODE:
        payload["plan_cross_review_mode"] = mode
    advisory = _advisory_policy_values(
        source,
        upper_reviewers=payload["quorum_min_reviewers"],
        upper_supervisors=payload["quorum_min_supervisors"],
    )
    advisory_defaults = {
        "audit_quorum_shortage_strategy": _DEFAULT_QUORUM_SHORTAGE_STRATEGY,
        "quorum_shortage_min_reviewers": 1,
        "quorum_shortage_min_supervisors": 1,
        "degraded_audit_fallback_tiers": ["tier_s2"],
        "advisory_seats_enabled": DEFAULT_ADVISORY_SEATS_ENABLED,
        "advisory_seat_count": DEFAULT_ADVISORY_SEAT_COUNT,
    }
    for key, value in advisory.items():
        if value != advisory_defaults[key]:
            payload[key] = value
    if (advisory["audit_quorum_shortage_strategy"] in (
            "advisory_plus_1r1s", "advisory_plus_2r1s_degraded")
            and source.get("advisory_seats_explicit") is False):
        payload["advisory_seats_explicit"] = False
    cap_policy = _invoke(
        normalize_audit_capability_policy, source.get("audit_capability_policy"))
    if cap_policy != default_audit_capability_policy():
        payload["audit_capability_policy"] = cap_policy
    routine_policy = _invoke(
        normalize_routine_package_review_policy,
        source.get("routine_package_review_policy"),
    )
    routine_defaults = default_routine_package_review_policy()
    if routine_policy != routine_defaults:
        compact_routine = dict(routine_policy)
        for opt_key in (
            "min_formal_seats", "milestone_enabled", "milestone_max_write_set_files",
            "milestone_min_formal_seats", "allow_working_tree_metric_sync_exemption",
            "routine_plan_review_mode", "routine_code_review_mode", "prevent_routine_s1_spillover",
            "l1_tier_policy", "l2_tier_policy", "l1_allow_paid", "l2_allow_paid",
        ):
            if compact_routine.get(opt_key) == routine_defaults[opt_key]:
                compact_routine.pop(opt_key, None)
        payload["routine_package_review_policy"] = compact_routine
    verifiers = normalize_approved_verifiers(source.get("approved_verifiers"))
    if verifiers:
        payload["approved_verifiers"] = verifiers
    return payload


def _advisory_policy_values(source: Mapping, *, upper_reviewers, upper_supervisors) -> dict:
    if type(upper_reviewers) is not int or upper_reviewers < 1:
        raise LayeredConfigError("governance_policy_config_invalid")
    if type(upper_supervisors) is not int or upper_supervisors < 1:
        raise LayeredConfigError("governance_policy_config_invalid")
    source_ver = _parse_layer_taxonomy_version(
        source.get("tier_taxonomy_version"), default=1)
    if "degraded_audit_fallback_tiers" in source:
        fallback_tiers = _degraded_fallback_tiers(
            source["degraded_audit_fallback_tiers"], taxonomy_version=source_ver)
    else:
        fallback_tiers = ["tier_s2"]
    return {
        "audit_quorum_shortage_strategy": _choice(
            source.get("audit_quorum_shortage_strategy", _DEFAULT_QUORUM_SHORTAGE_STRATEGY),
            _QUORUM_SHORTAGE_STRATEGIES,
            "audit_quorum_shortage_strategy_invalid",
        ),
        "quorum_shortage_min_reviewers": _int_range(
            source.get("quorum_shortage_min_reviewers", 1),
            1,
            upper_reviewers,
            "quorum_shortage_min_reviewers_invalid",
        ),
        "quorum_shortage_min_supervisors": _int_range(
            source.get("quorum_shortage_min_supervisors", 1),
            1,
            upper_supervisors,
            "quorum_shortage_min_supervisors_invalid",
        ),
        "degraded_audit_fallback_tiers": fallback_tiers,
        "advisory_seats_enabled": _bool_field(
            source.get("advisory_seats_enabled", DEFAULT_ADVISORY_SEATS_ENABLED),
            "advisory_seats_enabled_invalid"),
        "advisory_seat_count": _int_range(
            source.get("advisory_seat_count", DEFAULT_ADVISORY_SEAT_COUNT),
            0, 4, "advisory_seat_count_invalid"),
    }


def resolve_advisory_and_shortage_policy(effective: Mapping) -> dict:
    """Return normalized advisory-seat and quorum-shortage policy fields."""
    if not isinstance(effective, Mapping):
        raise LayeredConfigError("governance_policy_config_invalid")
    source = effective
    if source.get("schema") == EFFECTIVE_CONFIG_VIEW_SCHEMA:
        nested = source.get("effective")
        if not isinstance(nested, Mapping):
            raise LayeredConfigError("governance_policy_config_invalid")
        source = nested
    result = _advisory_policy_values(
        source,
        upper_reviewers=source.get("quorum_min_reviewers", DEFAULT_QUORUM_MIN_REVIEWERS),
        upper_supervisors=source.get("quorum_min_supervisors", DEFAULT_QUORUM_MIN_SUPERVISORS),
    )
    if source.get("advisory_seats_explicit") is False:
        result["advisory_seats_explicit"] = False
    result["shortage_advisory_allowed"] = shortage_advisory_allowed(source)
    return result


def compute_effective_governance_policy_digest(effective_config: Mapping) -> str:
    """Deterministic SHA-256 over governance keys only (no paths or layer SHAs)."""
    if not isinstance(effective_config, Mapping):
        raise LayeredConfigError("governance_policy_config_invalid")
    return _canonical_digest(_governance_payload(effective_config))


def _allocation(candidates, policy, effective, exec_roles, audit_roles, catalog_candidates=None) -> dict:
    try:
        selected = apply_user_selection_policy(list(candidates), policy, audit_roles=tuple(audit_roles))
        ev_policy = resolve_evidence_policy(effective)
        family_keep_per_tier = ev_policy.get("family_keep_per_tier")
        enforce_exec_le_audit = (
            True if ev_policy.get("enforce_exec_le_audit") is None
            else bool(ev_policy["enforce_exec_le_audit"]))
        catalog = list(catalog_candidates) if catalog_candidates is not None else list(getattr(candidates, "catalog_candidates", None) or candidates)
        alloc = allocate_diverse_topology(
            selected["selected_profiles"], exec_roles=tuple(exec_roles), audit_roles=tuple(audit_roles),
            now_ts=0, pool_concurrency_limits=effective["pool_concurrency_limits"] or None,
            audit_role_min_rank=selected["audit_role_min_rank"],
            prefer_higher_capability=effective["ranking_preference"] == "capability_first",
            pool_usage_weights=selected["pool_usage_weights"],
            pool_gate_policy=selected["pool_gate_policy"],
            role_model_bindings=effective.get("role_model_bindings"),
            catalog_candidates=catalog, wave_scoped_concurrency=True,
            cost_balance_mode=effective.get("cost_balance_mode", "weighted_then_cost"),
            pool_allowed_roles=effective.get("pool_allowed_roles") or None,
            family_keep_per_tier=family_keep_per_tier,
            enforce_exec_le_audit=enforce_exec_le_audit)
    except _HOLD_ERRORS as err:
        return {"ok": False, "allocation": None, "hold_reason": getattr(err, "code", str(err))}
    safe = {k: sorted(v) if isinstance(v, (set, frozenset)) else v for k, v in alloc.items()}
    return {"ok": True, "allocation": safe, "hold_reason": None}


def _preview_body(target_scope, t_path, base_sha, current, new_eff, new_prov, policy) -> dict:
    base_gov = compute_effective_governance_policy_digest(current["effective"])
    next_gov = compute_effective_governance_policy_digest(new_eff)
    gov_changed = base_gov != next_gov
    return {
        "ok": True, "target_scope": target_scope, "target_path": str(t_path), "base_sha256": base_sha,
        "base_effective_digest": current["effective_digest"],
        "changed_fields": _changed(current["effective"], current["provenance"], new_eff, new_prov),
        "next_effective": new_eff, "next_provenance": new_prov, "next_selection_policy": policy,
        "selection_policy": policy, "next_effective_digest": _canonical_digest(new_eff),
        "allocation_preview": None, "in_flight_policy": _IN_FLIGHT,
        "base_governance_policy_digest": base_gov,
        "next_governance_policy_digest": next_gov,
        "governance_policy_digest_changed": gov_changed,
        "governance_warnings": ["governance_policy_digest_will_change"] if gov_changed else [],
    }


def attach_preview_allocation(preview_body: dict, candidates, *, exec_roles: tuple[str, ...] = ("EXEC-E1", "EXEC-E2"), audit_roles: tuple[str, ...] = ("REVIEW-SPEC", "REVIEW-QUALITY", "SUP"), catalog_candidates=None) -> dict:
    """Allocate against the snapshot already loaded in ``preview_body``, never re-reading disk."""
    body = dict(preview_body)
    body["allocation_preview"] = _allocation(candidates, body["selection_policy"], body["next_effective"], exec_roles, audit_roles, catalog_candidates=catalog_candidates)
    return body


def _dump_scope(body: Mapping, schema: str) -> bytes:
    payload = {key: value for key, value in body.items() if key != "schema"}
    payload["schema"] = schema
    payload["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _sanitize_cross_field_probe(probe: Mapping) -> dict:
    adjusted = dict(probe)
    idle = adjusted.get("watchdog_idle_timeout_sec")
    wall = adjusted.get("watchdog_wall_timeout_sec")
    if idle is not None and wall is None:
        idle_value = _finite(idle)
        if idle_value <= 0:
            raise LayeredConfigError("watchdog_timeout_invalid")
        adjusted["watchdog_wall_timeout_sec"] = max(300.0, idle_value)
    elif wall is not None and idle is None:
        wall_value = _finite(wall)
        if wall_value <= 0:
            raise LayeredConfigError("watchdog_timeout_invalid")
        adjusted["watchdog_idle_timeout_sec"] = min(120.0, wall_value)
    lanes = adjusted.get("swimlanes")
    stages = adjusted.get("workflow_stages")
    if lanes is not None and stages is None:
        adjusted["workflow_stages"] = []
    elif stages is not None and lanes is None and isinstance(stages, list):
        lane_ids = set()
        for row in stages:
            if not isinstance(row, Mapping):
                continue
            lane_id = row.get("lane_id")
            if isinstance(lane_id, str) and lane_id.strip():
                lane_ids.add(lane_id.strip())
        adjusted["swimlanes"] = [
            {"id": lane_id, "label": lane_id} for lane_id in sorted(lane_ids)]
    return adjusted
