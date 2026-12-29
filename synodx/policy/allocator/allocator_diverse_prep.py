"""Layer 2 ?????????????/??????????????"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from synodx.policy.routing.user_selection_policy import normalize_prior_pool_usage
from synodx.policy.allocator.allocator_advisory_select import _attach_advisory_assignments_impl
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _capability_kwargs, _catalog_universe, _required_advisory, _role_audit_requirement
from synodx.policy.allocator.allocator_p1_scoring import _p1_params, _p1_unified_active, _validate_diverse_request
from synodx.policy.allocator.allocator_p1_select import _attach_p1_diagnostics, _p1_single_topology_diagnostics_impl, _select_p1_topology_impl
from synodx.policy.allocator.allocator_pool_prep import _bound_seat_options_impl, _ensure_generation_ranks, _prepare_pool, _weighted_caps
from synodx.policy.allocator.allocator_selection_diag import _diag_reasons_by_key, _finalize_selection_diagnostics, _record_pool_stage
from synodx.policy.allocator.allocator_shortage_policy import ADVISORY_ROLE_PREFIX, AllocationHoldError, _profile_id, _stripped_set
from synodx.policy.allocator.allocator_shortage_resolve import _SHORTAGE_FORWARD_KEYS, _handle_allocation_hold_impl, _pick_degraded_review
from synodx.policy.allocator.allocator_topology_band import _allocation_result, _family_set, _select_topology


def _diverse_select_topology_impl(
    pool, options, exec_roles, audit_roles, audit_role_min_rank, tainted,
    role_model_bindings, universe, pool_allowed_roles, cap_kwargs,
    max_per_backend_pool, pool_caps, prefer_higher_capability,
    enforce_exec_le_audit, wave_scoped_concurrency, credit_weighted_pressure,
    weights, prior, prior_audit, low_pools, cost_balance_mode, fwd,
    candidates, formal_families, *, hooks: _AllocatorHooks,
):
    """Run either the unified P1 objective or the legacy topology selection."""
    unified = None
    if _p1_unified_active(fwd):
        unified = _select_p1_topology_impl(
            options, (*exec_roles, *audit_roles), len(exec_roles),
            candidates, tainted, formal_families, cap_kwargs,
            max_per_backend_pool, pool_caps, enforce_exec_le_audit,
            wave_scoped_concurrency, low_pools, fwd, hooks=hooks)
    if unified is not None:
        return unified[0], unified[1], unified
    selected = _select_topology(
        options, exec_roles, max_per_backend_pool, pool_caps, prefer_higher_capability,
        weights, prior, enforce_exec_le_audit, wave_scoped_concurrency,
        credit_weighted_pressure, prior_audit, low_pools,
        cost_balance_mode=cost_balance_mode, audit_purpose=cap_kwargs["audit_purpose"],
        audit_roles=audit_roles,
        audit_role_requirements=cap_kwargs["audit_role_requirements"])
    return selected, None, None


def _diverse_build_result_impl(
    selected, advisory_rows, unified, candidates, pool, fwd, cap_kwargs,
    exec_roles, audit_roles, tainted, audit_pool, prefer_higher_capability,
    weights, prior, credit_weighted_pressure, prior_audit, cost_balance_mode,
    audit_role_min_rank, role_model_bindings, max_per_backend_pool, pool_caps,
    wave_scoped_concurrency, low_pools, reasons_by_key, pool_allowed_roles,
    universe, advisory_seats_enabled, advisory_seat_count, *, hooks: _AllocatorHooks,
):
    result = _allocation_result(
        selected, exec_roles, audit_roles, tainted, audit_pool, prefer_higher_capability,
        weights, prior, credit_weighted_pressure, prior_audit,
        cost_balance_mode=cost_balance_mode)
    result["selection_diagnostics"] = _diverse_capability_diagnostics(
        candidates, pool, exec_roles, audit_roles, audit_role_min_rank, tainted,
        role_model_bindings, selected, max_per_backend_pool, pool_caps,
        wave_scoped_concurrency, low_pools, reasons_by_key,
        result.get("weighted_pool_pressure") or {}, pool_allowed_roles,
        cost_balance_mode, universe, cap_kwargs, advisory_seats_enabled, advisory_seat_count)
    if advisory_rows is None:
        result = _attach_advisory_assignments_impl(
            result, candidates, hooks=hooks, advisory_seats_enabled=advisory_seats_enabled,
            advisory_seat_count=advisory_seat_count, forward_kwargs=fwd)
    else:
        result["advisory_assignments"] = advisory_rows
        if not advisory_rows and not _required_advisory(fwd, False):
            _attach_advisory_assignments_impl(
                result, candidates, hooks=hooks, advisory_seats_enabled=advisory_seats_enabled,
                advisory_seat_count=advisory_seat_count, forward_kwargs=fwd)
    params = _p1_params(fwd)
    if unified is not None:
        meta = unified[2]
        _attach_p1_diagnostics(
            result, e_exec=meta["e_exec"], e_audit=meta["e_audit"],
            by_seat=meta["by_seat"], band_payload=meta["band"], params=params,
            d_exec=meta["d_exec"], d_audit=meta["d_audit"], topo=meta["topo"])
    else:
        _p1_single_topology_diagnostics_impl(
            result, {**params, "mode": cost_balance_mode}, hooks=hooks)
    return result


def _diverse_prepare_impl(candidates, *, now_ts, max_credit_multiplier, denylisted_models,
                     denylisted_profiles, prior_tainted_families, max_per_backend_pool,
                     pool_concurrency_limits, pool_usage_weights, prior_pool_usage,
                     prior_audit_usage, pool_gate_policy, family_keep_per_tier,
                     quota_low_pools, cost_balance_mode, role_model_bindings,
                     pool_allowed_roles, catalog_candidates):
    ranked = _ensure_generation_ranks(candidates)
    capped, weights = _weighted_caps(
        max_per_backend_pool, pool_concurrency_limits, pool_usage_weights)
    prior = normalize_prior_pool_usage(prior_pool_usage)
    prior_audit = (normalize_prior_pool_usage(prior_audit_usage)
                   if prior_audit_usage is not None else None)
    denied_models, denied_profiles = map(
        _stripped_set, (denylisted_models, denylisted_profiles))
    tainted = _family_set(prior_tainted_families)
    universe = _catalog_universe(catalog_candidates, ranked)
    reasons = _diag_reasons_by_key(
        ranked, now_ts, max_credit_multiplier, denied_models, denied_profiles)
    pool = _prepare_pool(
        ranked, now_ts, max_credit_multiplier, denied_models, denied_profiles,
        pool_gate_policy, family_keep_per_tier, cost_balance_mode=cost_balance_mode,
        role_model_bindings=role_model_bindings,
        pool_allowed_roles=pool_allowed_roles)
    _record_pool_stage(ranked, pool, reasons)
    return {
        "candidates": ranked, "pool": pool, "weights": weights,
        "prior": prior, "prior_audit": prior_audit, "tainted": tainted,
        "universe": universe, "reasons": reasons, "pool_caps": capped,
        "low_pools": _stripped_set(quota_low_pools),
    }


def _diverse_prepare_from_forward_impl(candidates, fwd):
    keys = ("now_ts", "max_credit_multiplier", "denylisted_models", "denylisted_profiles",
            "prior_tainted_families", "max_per_backend_pool", "pool_concurrency_limits",
            "pool_usage_weights", "prior_pool_usage", "prior_audit_usage", "pool_gate_policy",
            "family_keep_per_tier", "quota_low_pools", "cost_balance_mode",
            "role_model_bindings", "pool_allowed_roles", "catalog_candidates")
    return _diverse_prepare_impl(candidates, **{key: fwd[key] for key in keys})


def _degraded_seat_options_impl(pool, roles, tiers, tainted, ctx, fwd):
    """Enumerate eligible fallback seats for the joint topology search."""
    groups = []
    for role in roles:
        requirement = _role_audit_requirement(
            role, fwd.get("audit_role_requirements"), fwd.get("required_tool_access", "any"),
            fwd.get("advisory_required_tool_access", "any"),
            fwd.get("require_sensitive_read_isolation", False), fwd.get("audit_purpose"))
        options, seen = [], set()
        while True:
            try:
                candidate = _pick_degraded_review(
                    pool, tainted, seen, ctx["weights"], ctx["prior"], ctx["pool_caps"],
                    fwd.get("max_per_backend_pool"), {}, fwd.get("cost_balance_mode"),
                    fwd.get("pool_allowed_roles"), role, fallback_tiers=tiers,
                    requirement=requirement, role_model_bindings=fwd.get("role_model_bindings"),
                    all_candidates=ctx["universe"])
            except AllocationHoldError as error:
                if options and error.code == "role_model_binding_unsatisfied":
                    break
                raise
            if candidate is None:
                break
            options.append(candidate)
            seen.add(_profile_id(candidate))
        if not options:
            raise AllocationHoldError("insufficient_distinct_audit_families")
        groups.append(options)
    return groups


def _capable_audit_pool_impl(pool, tainted, audit_roles, cap_kwargs, *,
                             hooks: _AllocatorHooks):
    requirements = [
        _role_audit_requirement(
            role, cap_kwargs["audit_role_requirements"],
            cap_kwargs["required_tool_access"],
            cap_kwargs["advisory_required_tool_access"],
            cap_kwargs["require_sensitive_read_isolation"],
            cap_kwargs["audit_purpose"])
        for role in audit_roles]
    return [candidate for candidate in pool
            if any(hooks.is_audit(candidate, tainted, requirement=req)
                   for req in requirements)]


def _diverse_capability_diagnostics(
    candidates, pool, exec_roles, audit_roles, audit_role_min_rank, tainted,
    role_model_bindings, selected, max_per_backend_pool, pool_caps,
    wave_scoped_concurrency, low_pools, reasons_by_key, pressure,
    pool_allowed_roles, cost_balance_mode, universe, cap_kwargs,
    advisory_seats_enabled, advisory_seat_count,
):
    count = advisory_seat_count if advisory_seats_enabled else 0
    advisory_roles = (f"{ADVISORY_ROLE_PREFIX}{index}"
                      for index in range(1, count + 1))
    return _finalize_selection_diagnostics(
        candidates, pool, exec_roles, audit_roles, audit_role_min_rank, tainted,
        role_model_bindings, selected, max_per_backend_pool, pool_caps,
        wave_scoped_concurrency, low_pools, reasons_by_key, pressure,
        pool_allowed_roles=pool_allowed_roles, cost_balance_mode=cost_balance_mode,
        catalog_candidates=universe,
        audit_role_requirements=cap_kwargs["audit_role_requirements"],
        required_tool_access=cap_kwargs["required_tool_access"],
        advisory_required_tool_access=cap_kwargs["advisory_required_tool_access"],
        require_sensitive_read_isolation=cap_kwargs["require_sensitive_read_isolation"],
        audit_purpose=cap_kwargs["audit_purpose"], advisory_roles=advisory_roles)


def allocate_diverse_topology_impl(
    candidates: list[dict], *,
    exec_roles: tuple[str, ...] = ("EXEC-E1", "EXEC-E2", "EXEC-E3"),
    audit_roles: tuple[str, ...] = ("REVIEW-SPEC", "REVIEW-QUALITY", "SUP"),
    now_ts: int = 1000, max_credit_multiplier: float = 0.85,
    denylisted_models: frozenset[str] = frozenset(),
    denylisted_profiles: frozenset[str] = frozenset(),
    prior_tainted_families: frozenset[str] = frozenset(),
    max_per_backend_pool: int | None = None,
    pool_concurrency_limits: Mapping[str, int] | None = None,
    audit_role_min_rank: Mapping[str, int] | None = None,
    prefer_higher_capability: bool = True,
    pool_usage_weights: Mapping[str, float] | None = None,
    prior_pool_usage: Mapping[str, int] | None = None,
    pool_gate_policy: Mapping | None = None,
    role_model_bindings: Mapping[str, str] | None = None,
    family_keep_per_tier: int | None = None,
    enforce_exec_le_audit: bool = False,
    wave_scoped_concurrency: bool = False,
    credit_weighted_pressure: bool = False, prior_audit_usage: Mapping[str, int] | None = None,
    catalog_candidates: list[dict] | None = None,
    quota_low_pools: set[str] | frozenset[str] = frozenset(),
    cost_balance_mode: str = "weighted_then_cost",
    pool_allowed_roles: Mapping[str, Sequence[str]] | None = None,
    audit_quorum_shortage_strategy: str = "strict_hold",
    quorum_shortage_min_reviewers: int = 1,
    quorum_shortage_min_supervisors: int = 1,
    degraded_audit_fallback_tiers: tuple[str, ...] | list[str] = ("tier_s2",),
    advisory_seats_enabled: bool = False, advisory_seat_count: int = 0,
    shortage_advisory_allowed: bool | None = None,
    audit_role_requirements: Mapping[str, Mapping] | None = None,
    required_tool_access: str = "any",
    advisory_required_tool_access: str = "any",
    require_sensitive_read_isolation: bool = False,
    audit_purpose: str | None = None,
    formal_audit_families: frozenset[str] | set[str] | None = None,
    cost_tolerance_ratio: float = 0.05, cost_tolerance_abs: float = 0.0,
    advisory_paid_cost_cap_ratio: float = 0.20, deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0, prior_exec_deficits: Mapping | None = None,
    prior_audit_deficits: Mapping | None = None, explicit_cost_balance_mode: bool = False,
    recent_records=None, public_prior=None, project_id=None, task_trait: str | None = None,
    inherited_exec_cost: float | None = None, formal_expected_cost: float | None = None,
    advisory_budget_remaining: float | None = None, require_advisory: bool | None = None,
    online_calibration_policy: Mapping | None = None, _degraded_roles=(), _degraded_tiers=(),
    hooks: _AllocatorHooks,
) -> dict:
    fallback_tiers = _validate_diverse_request(
        exec_roles, max_credit_multiplier, cost_balance_mode,
        audit_quorum_shortage_strategy, degraded_audit_fallback_tiers)
    fwd = {key: locals()[key] for key in _SHORTAGE_FORWARD_KEYS}
    ctx = _diverse_prepare_from_forward_impl(candidates, fwd)
    candidates, pool = ctx["candidates"], ctx["pool"]
    cap_kwargs = _capability_kwargs(fwd, audit_roles=audit_roles, advisory_seat_count=advisory_seat_count)
    try:
        options = _bound_seat_options_impl(
            pool, exec_roles, audit_roles, audit_role_min_rank, ctx["tainted"],
            role_model_bindings, ctx["universe"], pool_allowed_roles=pool_allowed_roles,
            audit_role_requirements=cap_kwargs["audit_role_requirements"],
            required_tool_access=cap_kwargs["required_tool_access"],
            require_sensitive_read_isolation=cap_kwargs["require_sensitive_read_isolation"],
            audit_purpose=cap_kwargs["audit_purpose"], hooks=hooks)
        if _degraded_roles:
            options.extend(_degraded_seat_options_impl(
                pool, _degraded_roles, _degraded_tiers, ctx["tainted"], ctx, fwd))
            audit_roles = (*audit_roles, *_degraded_roles)
            cap_kwargs = _capability_kwargs(fwd, audit_roles=audit_roles, advisory_seat_count=advisory_seat_count)
        selected, advisory_rows, unified = _diverse_select_topology_impl(
            pool, options, exec_roles, audit_roles, audit_role_min_rank,
            ctx["tainted"], role_model_bindings, ctx["universe"], pool_allowed_roles,
            cap_kwargs, max_per_backend_pool, ctx["pool_caps"], prefer_higher_capability,
            enforce_exec_le_audit, wave_scoped_concurrency, credit_weighted_pressure,
            ctx["weights"], ctx["prior"], ctx["prior_audit"], ctx["low_pools"],
            cost_balance_mode, fwd, candidates,
            _family_set(formal_audit_families), hooks=hooks)
    except AllocationHoldError as error:
        return _handle_allocation_hold_impl(
            error, candidates, pool, exec_roles, audit_roles, audit_role_min_rank,
            ctx["tainted"], role_model_bindings, max_per_backend_pool, ctx["pool_caps"],
            wave_scoped_concurrency, ctx["low_pools"], ctx["reasons"], pool_allowed_roles,
            cost_balance_mode, ctx["universe"], strategy=audit_quorum_shortage_strategy,
            quorum_shortage_min_reviewers=quorum_shortage_min_reviewers,
            quorum_shortage_min_supervisors=quorum_shortage_min_supervisors,
            degraded_audit_fallback_tiers=fallback_tiers,
            advisory_seats_enabled=advisory_seats_enabled,
            advisory_seat_count=advisory_seat_count,
            shortage_advisory_allowed=shortage_advisory_allowed, fwd=fwd, hooks=hooks)
    return _diverse_build_result_impl(
        selected, advisory_rows, unified, candidates, pool, fwd, cap_kwargs,
        exec_roles, audit_roles, ctx["tainted"],
        _capable_audit_pool_impl(pool, ctx["tainted"], audit_roles, cap_kwargs, hooks=hooks),
        prefer_higher_capability, ctx["weights"], ctx["prior"],
        credit_weighted_pressure, ctx["prior_audit"], cost_balance_mode,
        audit_role_min_rank, role_model_bindings, max_per_backend_pool,
        ctx["pool_caps"], wave_scoped_concurrency, ctx["low_pools"],
        ctx["reasons"], pool_allowed_roles, ctx["universe"],
        advisory_seats_enabled, advisory_seat_count, hooks=hooks)
