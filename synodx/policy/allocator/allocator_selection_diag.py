"""Layer 2 ??????????????????????"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, filter_role_bound_options, preferred_model_bonus
from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS, evaluate_pool_role_allowed
from synodx.policy.allocator.allocator_advisory_select import _is_readonly_s1
from synodx.policy.allocator.allocator_catalog import _eligibility_kwargs, _execution_options, _pool_of, _role_audit_requirement, _valid_string, is_audit_candidate_eligible
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, _profile_id, _tier, execution_rank
from synodx.policy.allocator.allocator_trait_stats import _diag_family, _diag_key, _diag_model, _diag_pool, _diag_tier
from synodx.policy.allocator.allocator_work_diagnostics import _FILTER_REASON_ORDER


def _initial_filter_reasons(candidate, now_ts, max_credit_multiplier,
                            denied_models, denied_profiles):
    reasons = set()
    family = candidate.get("origin_family")
    model = candidate.get("model_id") or candidate.get("exact_model_id")
    if (not isinstance(family, str) or family.strip() in UNKNOWN_FAMILY_SENTINELS
            or not _valid_string(model)):
        reasons.add("unavailable")
    try:
        _pool_of(candidate)
    except ValueError:
        reasons.add("unavailable")
    if candidate.get("quota_exhausted") is True:
        reasons.add("quota_exhausted")
    elif candidate.get("quota_exhausted") is not False:
        reasons.add("unavailable")
    if candidate.get("available") is not True:
        reasons.add("unavailable")
    if candidate.get("handshake_passed") is not True:
        reasons.add("unavailable")
    expiry = candidate.get("expires_at")
    if type(expiry) is not int or expiry <= now_ts:
        reasons.add("unavailable")
    cost = candidate.get("credit_multiplier")
    if (isinstance(cost, bool) or not isinstance(cost, (int, float))
            or not math.isfinite(cost) or not 0 <= cost <= max_credit_multiplier):
        reasons.add("max_credit_multiplier")
    if isinstance(model, str) and model.strip() in denied_models:
        reasons.add("unavailable")
    profile = candidate.get("profile_id")
    if isinstance(profile, str) and profile.strip() in denied_profiles:
        reasons.add("unavailable")
    return reasons


def _diag_reasons_by_key(candidates, now_ts, max_credit_multiplier,
                         denied_models, denied_profiles):
    return {_diag_key(candidate): _initial_filter_reasons(
        candidate, now_ts, max_credit_multiplier, denied_models, denied_profiles)
        for candidate in candidates}


def _record_pool_stage(candidates, pool, reasons_by_key):
    pool_keys = {_diag_key(candidate) for candidate in pool}
    for candidate in candidates:
        key = _diag_key(candidate)
        bucket = reasons_by_key.setdefault(key, set())
        if key not in pool_keys and not bucket:
            bucket.add("unavailable")


def _is_exec_like(candidate):
    return (candidate.get("permission_set_id") == "verified_isolated_worktree_write"
            or candidate.get("evidence_tier") == "verified_isolated_write")


def _is_audit_like(candidate):
    return (candidate.get("permission_set_id") == "readonly_zero_shell_zero_write"
            or candidate.get("evidence_tier") == "verified_readonly_invocation")


def _diagnostic_channel(candidate):
    if _is_exec_like(candidate):
        return "exec"
    if _is_audit_like(candidate):
        return "audit"
    return None


def _audit_requirement(seat, floors):
    protected = seat in ("SUP", "REVIEW") or seat.startswith(("SUP-", "REVIEW-"))
    default = 2 if protected else 1
    if not isinstance(floors, Mapping):
        return default
    req = floors.get(seat, default)
    return req if type(req) is int and 1 <= req <= 3 else default


def _acl_group(group, seat, pool_allowed_roles, add):
    if not pool_allowed_roles:
        return group
    policy = {"pool_allowed_roles": pool_allowed_roles}
    allowed = [candidate for candidate in group
               if evaluate_pool_role_allowed(candidate["backend_pool_id"], seat, policy)]
    allowed_keys = {_diag_key(candidate) for candidate in allowed}
    for candidate in group:
        if _diag_key(candidate) not in allowed_keys:
            add(candidate, "pool_role_disallowed")
    return allowed


def _record_binding_reasons(group, seat, bindings, universe, add):
    if not (isinstance(bindings, Mapping) and seat in bindings):
        return
    try:
        filtered = filter_role_bound_options(seat, group, bindings, all_candidates=universe)
    except RoleModelBindingAmbiguousError:
        filtered = []
    kept = {_diag_key(candidate) for candidate in filtered}
    for candidate in group:
        if _diag_key(candidate) not in kept:
            add(candidate, "role_binding")


def _record_exec_role_reasons(pool, exec_roles, bindings, pool_allowed_roles,
                              universe, reasons, add):
    for role in exec_roles:
        group = _acl_group(_execution_options(pool, role), role, pool_allowed_roles, add)
        group_keys = {_diag_key(candidate) for candidate in group}
        for candidate in pool:
            if not _is_exec_like(candidate) or _diag_key(candidate) in group_keys:
                continue
            if "pool_role_disallowed" in reasons.get(_diag_key(candidate), ()):
                continue
            if execution_rank(_tier(candidate)) < ROLE_RANK.get(role, 1):
                add(candidate, "tier_mismatch")
            else:
                add(candidate, "unavailable")
        _record_binding_reasons(group, role, bindings, universe, add)


def _record_audit_role_reasons(pool, audit_roles, floors, tainted, bindings,
                               requirements, pool_allowed_roles, universe, add):
    for seat in audit_roles:
        req = _audit_requirement(seat, floors)
        requirement = requirements.get(seat)
        group = []
        for candidate in pool:
            if not _is_audit_like(candidate):
                continue
            if candidate.get("origin_family") in tainted:
                add(candidate, "family_tainted")
                continue
            if AUDIT_RANK.get(_tier(candidate), 0) < req:
                add(candidate, "tier_mismatch")
                continue
            if (candidate.get("permission_set_id") == "readonly_zero_shell_zero_write"
                    and candidate.get("evidence_tier") == "verified_readonly_invocation"):
                ok, reason = is_audit_candidate_eligible(
                    candidate, **_eligibility_kwargs(requirement))
                if not ok:
                    add(candidate, reason)
                    continue
                group.append(candidate)
            else:
                add(candidate, "unavailable")
        group = _acl_group(group, seat, pool_allowed_roles, add)
        _record_binding_reasons(group, seat, bindings, universe, add)


def _record_advisory_role_reasons(pool, advisory_roles, requirements,
                                  bindings, pool_allowed_roles, universe, add):
    for role in advisory_roles:
        requirement = requirements.get(role)
        group = []
        for candidate in pool:
            if not _is_readonly_s1(candidate):
                continue
            ok, reason = is_audit_candidate_eligible(
                candidate, **_eligibility_kwargs(requirement))
            if not ok:
                add(candidate, reason)
                continue
            group.append(candidate)
        group = _acl_group(group, role, pool_allowed_roles, add)
        _record_binding_reasons(group, role, bindings, universe, add)


def _role_filter_reasons(pool, exec_roles, audit_roles, floors, tainted, bindings,
                         pool_allowed_roles=None, catalog_candidates=None,
                         audit_role_requirements=None, required_tool_access="any",
                         advisory_required_tool_access="any",
                         require_sensitive_read_isolation=False, audit_purpose=None,
                         advisory_roles=()):
    universe = catalog_candidates or pool
    reasons = {}
    def add(candidate, reason):
        reasons.setdefault(_diag_key(candidate), set()).add(reason)
    requirements = {
        role: _role_audit_requirement(
            role, audit_role_requirements, required_tool_access,
            advisory_required_tool_access, require_sensitive_read_isolation, audit_purpose)
        for role in (*audit_roles, *advisory_roles)}
    _record_exec_role_reasons(pool, exec_roles, bindings, pool_allowed_roles,
                              universe, reasons, add)
    _record_audit_role_reasons(pool, audit_roles, floors, tainted, bindings,
                               requirements, pool_allowed_roles, universe, add)
    _record_advisory_role_reasons(pool, advisory_roles, requirements,
                                  bindings, pool_allowed_roles, universe, add)
    return reasons


def _record_concurrency_reasons(pool, selected, exec_roles, max_per_backend_pool,
                                pool_caps, wave_scoped_concurrency, all_reasons):
    selected_keys = {_diag_key(candidate) for candidate in selected}
    exec_counts = Counter(_diag_pool(candidate) for candidate in selected[:len(exec_roles)])
    audit_counts = Counter(_diag_pool(candidate) for candidate in selected[len(exec_roles):])
    all_counts = Counter(_diag_pool(candidate) for candidate in selected)
    for candidate in pool:
        key = _diag_key(candidate)
        if key in selected_keys or all_reasons.get(key):
            continue
        pool_id = _diag_pool(candidate)
        limit = (pool_caps.get(pool_id)
                 if isinstance(pool_caps, Mapping) and pool_id in pool_caps
                 else max_per_backend_pool)
        if limit is None:
            continue
        if wave_scoped_concurrency:
            counts = audit_counts if _is_audit_like(candidate) else exec_counts
        else:
            counts = all_counts
        if counts.get(pool_id, 0) >= limit:
            all_reasons.setdefault(key, set()).add("concurrency_limit")


def _exec_ranking_rows(pool, exec_roles, bindings, quota_low_pools, pressure,
                       pool_allowed_roles=None, catalog_candidates=None):
    candidates_by_key = {}
    universe = catalog_candidates or pool
    for role in exec_roles:
        group = _execution_options(pool, role)
        if pool_allowed_roles:
            policy = {"pool_allowed_roles": pool_allowed_roles}
            group = [candidate for candidate in group
                     if evaluate_pool_role_allowed(candidate["backend_pool_id"], role, policy)]
        if isinstance(bindings, Mapping) and role in bindings:
            try:
                group = filter_role_bound_options(
                    role, group, bindings, all_candidates=universe)
            except RoleModelBindingAmbiguousError:
                group = []
        for candidate in group:
            candidates_by_key.setdefault(_diag_key(candidate), candidate)
    rows = []
    for candidate in candidates_by_key.values():
        pool_id = _diag_pool(candidate)
        cost = candidate.get("credit_multiplier")
        cost_value = (float(cost)
                      if isinstance(cost, (int, float)) and not isinstance(cost, bool)
                      else 0.0)
        bonus = preferred_model_bonus({"0": candidate})
        tier_rank = execution_rank(_tier(candidate))
        gen_score = int(candidate.get("generation_rank", 1))
        key = (1 if pool_id in quota_low_pools else 0, cost_value,
               -bonus[0], bonus[1], -tier_rank, -gen_score,
               pool_id or "", _diag_model(candidate) or "", _profile_id(candidate))
        pressure_value = pressure.get(pool_id, 0.0) if isinstance(pressure, Mapping) else 0.0
        rows.append((key, {
            "pool": pool_id,
            "model_id": _diag_model(candidate),
            "family": _diag_family(candidate),
            "tier": _diag_tier(candidate),
            "quota_low": pool_id in quota_low_pools,
            "pool_pressure": float(pressure_value) if isinstance(
                pressure_value, (int, float)) and not isinstance(pressure_value, bool) else 0.0,
        }))
    rows.sort(key=lambda item: item[0])
    return [row for _, row in rows]


def _finalize_selection_diagnostics(candidates, pool, exec_roles, audit_roles,
                                    audit_role_min_rank, tainted, bindings, selected,
                                    max_per_backend_pool, pool_caps, wave_scoped_concurrency,
                                    quota_low_pools, reasons_by_key, pressure,
                                    pool_allowed_roles=None, cost_balance_mode="weighted_then_cost",
                                    catalog_candidates=None, audit_role_requirements=None,
                                    required_tool_access="any",
                                    advisory_required_tool_access="any",
                                    require_sensitive_read_isolation=False,
                                    audit_purpose=None, advisory_roles=()):
    selected_keys = {_diag_key(candidate) for candidate in selected}
    all_reasons = {key: set(value) for key, value in reasons_by_key.items()}
    role_reasons = _role_filter_reasons(
        pool, exec_roles, audit_roles, audit_role_min_rank, tainted, bindings,
        pool_allowed_roles=pool_allowed_roles, catalog_candidates=catalog_candidates,
        audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, advisory_roles=advisory_roles)
    for key, reasons in role_reasons.items():
        if key not in selected_keys:
            all_reasons.setdefault(key, set()).update(reasons)
    _record_concurrency_reasons(
        pool, selected, exec_roles, max_per_backend_pool, pool_caps,
        wave_scoped_concurrency, all_reasons)
    filtered_out = []
    for raw in candidates:
        key = _diag_key(raw)
        if key in selected_keys:
            continue
        reasons = all_reasons.get(key) or set()
        ordered = [reason for reason in _FILTER_REASON_ORDER if reason in reasons]
        if not ordered:
            continue
        entry = {
            "pool": _diag_pool(raw),
            "model_id": _diag_model(raw),
            "family": _diag_family(raw),
            "tier": _diag_tier(raw),
            "reasons": ordered,
        }
        channel = _diagnostic_channel(raw)
        if channel is not None:
            entry["channel"] = channel
        filtered_out.append(entry)
    return {
        "filtered_out": filtered_out,
        "exec_ranking": _exec_ranking_rows(
            pool, exec_roles, bindings, quota_low_pools, pressure,
            pool_allowed_roles=pool_allowed_roles,
            catalog_candidates=catalog_candidates),
        "cost_balance_mode": cost_balance_mode,
        "pool_allowed_roles": ({key: list(value) for key, value in pool_allowed_roles.items()}
                               if isinstance(pool_allowed_roles, Mapping) else {}),
    }
