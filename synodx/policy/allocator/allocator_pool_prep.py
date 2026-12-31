"""Layer 2 策略：分配请求校验、角色绑定、候选池准备与裁剪。"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.policy.allocator.capability_evidence_prune import prune_by_family
from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.config.model_family_generation import annotate_family_generations
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, filter_role_bound_options
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate, normalize_pool_gate_policy
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed, normalize_pool_usage_weights
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _canonical, _eligible, _execution_options, _role_audit_requirement
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, AllocationHoldError
from synodx.policy.allocator.allocator_topology_band import _pool_limits


def _audit_options_impl(pool, audit_roles, floors, tainted, *, hooks: _AllocatorHooks,
                        audit_role_requirements=None, required_tool_access="any",
                        require_sensitive_read_isolation=False, audit_purpose=None):
    if floors is not None and not isinstance(floors, Mapping):
        raise ValueError("audit_role_min_rank_invalid")
    options = []
    for seat in audit_roles:
        protected = seat in ("SUP", "REVIEW") or seat.startswith(("SUP-", "REVIEW-"))
        req = (floors or {}).get(seat, 2 if protected else 1)
        if type(req) is not int or not 1 <= req <= 3:
            raise ValueError("audit_role_min_rank_invalid")
        if protected and req < 2:
            raise ValueError("auditor_capability_floor_violation")
        requirement = _role_audit_requirement(
            seat, audit_role_requirements, required_tool_access,
            required_tool_access, require_sensitive_read_isolation, audit_purpose)
        options.append([
            candidate for candidate in pool
            if hooks.is_audit(candidate, tainted, req, requirement=requirement)])
    return options


def _require_audit_coverage(audit_roles, groups):
    families = {candidate["origin_family"] for group in groups for candidate in group}
    starved = any(not group for group in groups) or len(families) < len(audit_roles)
    if audit_roles and starved:
        raise AllocationHoldError("insufficient_cross_family_audit_pool")


def _apply_binding(seat, options, bindings, pool):
    try:
        filtered = filter_role_bound_options(seat, options, bindings, all_candidates=pool)
    except RoleModelBindingAmbiguousError:
        raise AllocationHoldError("role_model_binding_ambiguous")
    if isinstance(bindings, Mapping) and seat in bindings and not filtered:
        raise AllocationHoldError("role_model_binding_unsatisfied")
    return filtered


def _apply_bindings(seats, groups, bindings, pool):
    return [_apply_binding(seat, group, bindings, pool) for seat, group in zip(seats, groups)]


def _bound_seat_options_impl(pool, exec_roles, audit_roles, floors, tainted, bindings, universe=None,
                        pool_allowed_roles=None, *, hooks: _AllocatorHooks,
                        audit_role_requirements=None, required_tool_access="any",
                        require_sensitive_read_isolation=False, audit_purpose=None):
    exec_groups = [_execution_options(pool, role) for role in exec_roles]
    audit_groups = _audit_options_impl(
        pool, audit_roles, floors, tainted,
        audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, hooks=hooks)
    if pool_allowed_roles:
        policy = {"pool_allowed_roles": pool_allowed_roles}
        exec_groups = [
            [candidate for candidate in group
             if evaluate_pool_role_allowed(candidate["backend_pool_id"], role, policy)]
            for role, group in zip(exec_roles, exec_groups)]
        audit_groups = [
            [candidate for candidate in group
             if evaluate_pool_role_allowed(candidate["backend_pool_id"], seat, policy)]
            for seat, group in zip(audit_roles, audit_groups)]
    bound = _apply_bindings(exec_roles, exec_groups, bindings, pool if universe is None else universe)
    bound.extend(_apply_bindings(audit_roles, audit_groups, bindings, pool if universe is None else universe))
    _require_audit_coverage(audit_roles, bound[len(exec_roles):])
    return bound


def _validate_allocation_request(exec_roles, max_credit_multiplier):
    for role in exec_roles:
        if role not in ROLE_RANK:
            raise ValueError(f"unknown_exec_role: {role}")
    invalid = (isinstance(max_credit_multiplier, bool)
               or not isinstance(max_credit_multiplier, (int, float))
               or not math.isfinite(max_credit_multiplier) or max_credit_multiplier < 0)
    if invalid:
        raise ValueError("max_credit_multiplier_invalid")


def _weighted_caps(max_per_backend_pool, pool_concurrency_limits, pool_usage_weights):
    pool_caps = _pool_limits(max_per_backend_pool, pool_concurrency_limits)
    weights = normalize_pool_usage_weights(pool_usage_weights)
    zero_caps = {pool: 0 for pool, weight in weights.items() if weight == 0.0}
    if zero_caps:
        pool_caps = {**(pool_caps or {}), **zero_caps}
    return pool_caps, weights


def _ensure_generation_ranks(candidates):
    """Attach family generation metadata before ranking when callers omit it."""
    if any("generation_rank" not in candidate for candidate in candidates):
        return annotate_family_generations(candidates, group_by_pool=True)
    return list(candidates)


def _candidate_capability_signature(candidate: Mapping) -> tuple:
    excluded = tuple(sorted(
        item.strip() for item in (candidate.get("excluded_roles") or ())
        if isinstance(item, str) and item.strip()))
    return (
        candidate.get("tool_access"),
        candidate.get("sensitive_read_isolation"),
        candidate.get("readonly_fs_mediation"),
        excluded,
    )


def _prune_pool_by_family_and_capability(pool, keep_per_tier, cost_balance_mode,
                                         role_model_bindings, pool_allowed_roles):
    """Stratify family pruning by capability signature so unique qualified models survive."""
    if not pool:
        return prune_by_family(
            pool, keep_per_tier=keep_per_tier, cost_balance_mode=cost_balance_mode,
            role_model_bindings=role_model_bindings,
            pool_allowed_roles=pool_allowed_roles)
    buckets: dict[tuple, list[dict]] = {}
    for candidate in pool:
        buckets.setdefault(_candidate_capability_signature(candidate), []).append(candidate)
    if len(buckets) == 1:
        return prune_by_family(
            pool, keep_per_tier=keep_per_tier, cost_balance_mode=cost_balance_mode,
            role_model_bindings=role_model_bindings,
            pool_allowed_roles=pool_allowed_roles)
    kept_ids: set[int] = set()
    for members in buckets.values():
        pruned = prune_by_family(
            members, keep_per_tier=keep_per_tier, cost_balance_mode=cost_balance_mode,
            role_model_bindings=role_model_bindings,
            pool_allowed_roles=pool_allowed_roles)
        kept_ids.update(id(item) for item in pruned)
    return [candidate for candidate in pool if id(candidate) in kept_ids]


def _prepare_pool(candidates, now_ts, max_credit_multiplier, denylisted_models,
                  denylisted_profiles, pool_gate_policy, family_keep_per_tier=None,
                  cost_balance_mode="weighted_then_cost", role_model_bindings=None,
                  pool_allowed_roles=None):
    pool = [_canonical(candidate) for candidate in candidates if _eligible(
        candidate, now_ts, max_credit_multiplier, denylisted_models, denylisted_profiles)]
    if pool_gate_policy is not None:
        gate_norm = normalize_pool_gate_policy(pool_gate_policy)
        pool = [candidate for candidate in pool
                if evaluate_pool_gate(candidate["backend_pool_id"], gate_norm)["allowed"]]
    if family_keep_per_tier is not None:
        pool = _prune_pool_by_family_and_capability(
            pool, family_keep_per_tier, cost_balance_mode,
            role_model_bindings, pool_allowed_roles)
    return pool


_DIVERSE_UNSUPPORTED_PACKAGE_KEYS = frozenset({
    "free_trial_min_rank", "cascade_routing_policy",
})


def _diverse_allocation_kwargs(kwargs):
    """Strip package-only cascade fields before calling the diverse allocator."""
    return {key: value for key, value in kwargs.items()
            if key not in _DIVERSE_UNSUPPORTED_PACKAGE_KEYS}


def _candidate_effective_min_rank(row, min_rank, free_trial_min_rank,
                                  cost_balance_mode) -> int:
    """Lower the floor only for zero-cost free trials under free-first mode."""
    if (free_trial_min_rank is not None
            and cost_balance_mode == "free_first_weighted"
            and free_first_cost_bucket(row.get("credit_multiplier")) == 0):
        return min(min_rank, free_trial_min_rank)
    return min_rank
