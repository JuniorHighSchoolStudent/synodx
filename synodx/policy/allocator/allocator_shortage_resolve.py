"""Layer 2 ???Quorum ?????????????? Hold ???"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, filter_role_bound_options
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed, normalize_pool_usage_weights, normalize_prior_pool_usage
from synodx.policy.allocator.allocator_advisory_select import _advisory_rank_key, _shortage_advisory_assignments_impl
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _capability_kwargs, _catalog_universe, _eligibility_kwargs, _p1_inherited_formal_cost, _required_advisory, _role_audit_requirement, is_audit_candidate_eligible
from synodx.policy.allocator.allocator_p1_scoring import _p1_params
from synodx.policy.allocator.allocator_pool_prep import _ensure_generation_ranks, _prepare_pool, _weighted_caps
from synodx.policy.allocator.allocator_selection_diag import _finalize_selection_diagnostics
from synodx.policy.allocator.allocator_shortage_policy import ADVISORY_ROLE_PREFIX, AllocationHoldError, _P1_OBJECTIVE_KEYS, _configured_quorum_pair, _profile_id, _shortage_effective_quorum, _shortage_forward_kwargs, _stripped_set, _tier, _validate_degraded_fallback_tiers, _validate_shortage_preconditions
from synodx.policy.allocator.allocator_topology_band import _family_set


def _pick_degraded_review(pool, excluded_families, used_profiles, weights, prior,
                          pool_caps, cap, usage, cost_balance_mode,
                          pool_allowed_roles, seat_role,
                          fallback_tiers=("tier_s2",), requirement=None,
                          role_model_bindings=None, all_candidates=None):
    policy = {"pool_allowed_roles": pool_allowed_roles} if pool_allowed_roles else None
    has_binding = (isinstance(role_model_bindings, Mapping)
                   and seat_role in role_model_bindings)
    universe = pool if all_candidates is None else all_candidates
    for tier_name in fallback_tiers:
        opts = []
        for cand in pool:
            if _tier(cand) != tier_name:
                continue
            if (cand.get("permission_set_id") != "readonly_zero_shell_zero_write"
                    or cand.get("evidence_tier") != "verified_readonly_invocation"):
                continue
            if not is_audit_candidate_eligible(
                    cand, **_eligibility_kwargs(requirement))[0]:
                continue
            if cand["origin_family"] in excluded_families:
                continue
            if _profile_id(cand) in used_profiles:
                continue
            pool_id = cand["backend_pool_id"]
            if weights.get(pool_id, 1.0) == 0.0:
                continue
            limit = pool_caps[pool_id] if (pool_caps and pool_id in pool_caps) else cap
            if limit is not None and usage.get(pool_id, 0) >= limit:
                continue
            if policy and not evaluate_pool_role_allowed(pool_id, seat_role, policy):
                continue
            opts.append(cand)
        if has_binding:
            try:
                opts = filter_role_bound_options(
                    seat_role, opts, role_model_bindings, all_candidates=universe)
            except RoleModelBindingAmbiguousError:
                raise AllocationHoldError("role_model_binding_ambiguous")
        if opts:
            return min(opts, key=lambda c: _advisory_rank_key(
                c, usage, weights, prior, "cost_first", cost_balance_mode))
    if has_binding:
        raise AllocationHoldError("role_model_binding_unsatisfied")
    return None


def _shortage_base_allocation_impl(
    candidates, *, exec_roles, reduced_roles, s1_floors, kwargs, advisory_count=0,
    degraded_roles=(), degraded_tiers=(), hooks: _AllocatorHooks,
):
    kwargs = dict(kwargs)
    if advisory_count:
        kwargs.update(explicit_cost_balance_mode=True,
                      require_advisory=_required_advisory(kwargs, True))
    return hooks.allocate_diverse_topology(
        candidates, exec_roles=tuple(exec_roles), audit_roles=reduced_roles,
        audit_role_min_rank=s1_floors,
        audit_quorum_shortage_strategy="strict_hold",
        advisory_seats_enabled=bool(advisory_count), advisory_seat_count=advisory_count,
        _degraded_roles=degraded_roles, _degraded_tiers=degraded_tiers,
        **kwargs)


def _apply_degraded_review_seats(
    pool, base_result, audit_map, effective_tainted, missing_rev_roles,
    fallback_tiers, kwargs, *, all_candidates=None,
):
    used_fams = effective_tainted | {c["origin_family"] for c in audit_map.values()}
    used_profs = ({_profile_id(c) for c in audit_map.values()}
                  | {_profile_id(c) for c in base_result["exec_assignments"].values()})
    pool_caps, weights = _weighted_caps(
        kwargs.get("max_per_backend_pool"), kwargs.get("pool_concurrency_limits"),
        kwargs.get("pool_usage_weights"))
    prior = normalize_prior_pool_usage(kwargs.get("prior_pool_usage"))
    usage = dict(base_result.get("backend_pool_usage") or {})
    degraded_seats = []
    for rev_role in missing_rev_roles:
        requirement = _role_audit_requirement(
            rev_role, kwargs.get("audit_role_requirements"),
            kwargs.get("required_tool_access", "any"),
            kwargs.get("advisory_required_tool_access", "any"),
            kwargs.get("require_sensitive_read_isolation", False),
            kwargs.get("audit_purpose"))
        degraded = _pick_degraded_review(
            pool, used_fams, used_profs, weights, prior, pool_caps,
            kwargs.get("max_per_backend_pool"), usage,
            kwargs.get("cost_balance_mode", "weighted_then_cost"),
            kwargs.get("pool_allowed_roles"), rev_role,
            fallback_tiers=fallback_tiers, requirement=requirement,
            role_model_bindings=kwargs.get("role_model_bindings"),
            all_candidates=all_candidates)
        if degraded is None:
            raise AllocationHoldError("insufficient_distinct_audit_families")
        audit_map[rev_role] = degraded
        used_fams.add(degraded["origin_family"])
        used_profs.add(_profile_id(degraded))
        usage[degraded["backend_pool_id"]] = usage.get(degraded["backend_pool_id"], 0) + 1
        degraded_seats.append({
            "role": rev_role, "tier": _tier(degraded),
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "family": degraded["origin_family"], "profile_id": _profile_id(degraded),
        })
    return degraded_seats


def _shortage_degraded_fill(strategy, candidates, pool, base_result, audit_map,
                            effective_tainted, rev_roles, eff_r, conf_r,
                            eff_s, conf_s, fallback_tiers, forward):
    if strategy != "advisory_plus_2r1s_degraded":
        return [], False, [eff_r, eff_s]
    if all(role in audit_map for role in rev_roles[eff_r:]):
        seats = [{"role": role, "tier": _tier(audit_map[role]),
                  "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
                  "family": audit_map[role]["origin_family"],
                  "profile_id": _profile_id(audit_map[role])}
                 for role in rev_roles[eff_r:]]
        return seats, True, [conf_r, conf_s]
    universe = _catalog_universe(forward.get("catalog_candidates"), candidates)
    seats = _apply_degraded_review_seats(
        pool, base_result, audit_map, effective_tainted,
        rev_roles[eff_r:], fallback_tiers, forward, all_candidates=universe)
    return seats, True, [conf_r, conf_s]


def resolve_quorum_shortage_allocation_impl(
    candidates: list[dict], *, exec_roles: tuple[str, ...] = (),
    audit_roles: tuple[str, ...] = ("REVIEW-1", "REVIEW-2", "SUP-1"),
    strategy: str = "strict_hold",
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
    cost_tolerance_ratio: float = 0.05,
    cost_tolerance_abs: float = 0.0,
    advisory_paid_cost_cap_ratio: float = 0.20,
    deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0,
    prior_exec_deficits: Mapping | None = None,
    prior_audit_deficits: Mapping | None = None,
    explicit_cost_balance_mode: bool = False, hooks: _AllocatorHooks,
    **kwargs,
) -> dict:
    """Resolve tier_s1 audit family shortage using user-configured floor or fallback tiers."""
    fallback_tiers = _validate_degraded_fallback_tiers(degraded_audit_fallback_tiers)
    conf_r, conf_s = _validate_shortage_preconditions(
        strategy, audit_roles, advisory_seats_enabled, advisory_seat_count,
        quorum_shortage_min_reviewers, quorum_shortage_min_supervisors, fallback_tiers,
        shortage_advisory_allowed=shortage_advisory_allowed)
    rev_roles = [r for r in audit_roles if r == "REVIEW" or r.startswith("REVIEW-")]
    sup_roles = [r for r in audit_roles if r == "SUP" or r.startswith("SUP-")]
    p1_overrides = {key: locals()[key] for key in _P1_OBJECTIVE_KEYS}
    forward = _shortage_forward_kwargs(
        {**kwargs, **p1_overrides},
        audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, formal_audit_families=formal_audit_families)
    cost_mode = forward.get("cost_balance_mode", "weighted_then_cost")
    pool = _prepare_pool(
        _ensure_generation_ranks(candidates), forward.get("now_ts", 1000),
        forward.get("max_credit_multiplier", 0.85),
        _stripped_set(forward.get("denylisted_models")),
        _stripped_set(forward.get("denylisted_profiles")),
        forward.get("pool_gate_policy"), cost_balance_mode=cost_mode)
    weights = normalize_pool_usage_weights(forward.get("pool_usage_weights"))
    cap_ctx = hooks.capability_snapshot_context(
        pool, **_capability_kwargs(forward, audit_roles=audit_roles,
                                   advisory_seat_count=advisory_seat_count))
    effective_tainted = hooks.shortage_effective_tainted(
        candidates, exec_roles, rev_roles, sup_roles, forward)
    avail_s1 = len(hooks.qualified_s1_families(
        pool, effective_tainted, audit_roles, weights, forward))
    eff_s, eff_r = _shortage_effective_quorum(
        strategy, conf_r, conf_s, avail_s1,
        quorum_shortage_min_reviewers, quorum_shortage_min_supervisors)
    reduced_roles = tuple(rev_roles[:eff_r]) + tuple(sup_roles[:eff_s])
    s1_floors = {**(kwargs.get("audit_role_min_rank") or {}),
                 **{r: 3 for r in reduced_roles}}
    base_result = _shortage_base_allocation_impl(
        candidates, exec_roles=exec_roles, reduced_roles=reduced_roles,
        s1_floors=s1_floors, kwargs=forward,
        advisory_count=advisory_seat_count,
        degraded_roles=tuple(rev_roles[eff_r:]) if strategy == "advisory_plus_2r1s_degraded" else (),
        degraded_tiers=fallback_tiers, hooks=hooks)
    effective_tainted = set(base_result.get("tainted_families") or ())
    qualified_s1 = hooks.qualified_s1_families(
        pool, effective_tainted, audit_roles, weights, forward)
    if len(qualified_s1) != avail_s1:
        raise AllocationHoldError("insufficient_distinct_audit_families")
    audit_map = dict(base_result["audit_assignments"])
    degraded_seats, degraded_flag, eff_quorum = _shortage_degraded_fill(
        strategy, candidates, pool, base_result, audit_map, effective_tainted,
        rev_roles, eff_r, conf_r, eff_s, conf_s, fallback_tiers, forward)
    formal_families = _family_set(formal_audit_families) | {
        c["origin_family"] for c in audit_map.values()}
    formal_expected = _p1_inherited_formal_cost(
        (*(base_result["exec_assignments"].values()), *audit_map.values()),
        len(base_result["exec_assignments"]), forward)
    advisory = _shortage_advisory_assignments_impl(
        candidates, audit_map, advisory_seat_count, effective_tainted,
        formal_families, forward, formal_expected_cost=formal_expected,
        diagnostics=base_result.setdefault("selection_diagnostics", {}),
        exec_profiles=frozenset(_profile_id(c) for c in base_result["exec_assignments"].values()),
        hooks=hooks)
    if not advisory and _required_advisory(forward, True):
        raise AllocationHoldError("insufficient_distinct_audit_families")
    return hooks.build_shortage_result(
        base_result, audit_map, advisory, pool, effective_tainted,
        strategy=strategy, conf_quorum=(conf_r, conf_s), eff_quorum=eff_quorum,
        floor_quorum=(quorum_shortage_min_reviewers, quorum_shortage_min_supervisors),
        fallback_tiers=fallback_tiers, qualified_s1=qualified_s1,
        degraded_flag=degraded_flag, degraded_seats=degraded_seats,
        capability_context=cap_ctx)


_SHORTAGE_FORWARD_KEYS = (
    "now_ts", "max_credit_multiplier", "denylisted_models", "denylisted_profiles",
    "prior_tainted_families", "max_per_backend_pool", "pool_concurrency_limits",
    "audit_role_min_rank", "prefer_higher_capability", "pool_usage_weights",
    "prior_pool_usage", "pool_gate_policy", "role_model_bindings",
    "family_keep_per_tier", "enforce_exec_le_audit", "wave_scoped_concurrency",
    "credit_weighted_pressure", "prior_audit_usage", "catalog_candidates",
    "quota_low_pools", "cost_balance_mode", "pool_allowed_roles",
    "audit_role_requirements", "required_tool_access", "advisory_required_tool_access",
    "require_sensitive_read_isolation", "audit_purpose", "formal_audit_families",
    "advisory_seats_enabled", "advisory_seat_count", "shortage_advisory_allowed",
    "recent_records", "public_prior", "project_id", "task_trait",
    "inherited_exec_cost", "formal_expected_cost", "advisory_budget_remaining",
    "require_advisory", "online_calibration_policy",
    *_P1_OBJECTIVE_KEYS,
)


def _try_quorum_shortage_fallback_impl(
    candidates, *, exec_roles, audit_roles, strategy,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors,
    degraded_audit_fallback_tiers, advisory_seats_enabled,
    advisory_seat_count, forward_kwargs, hooks: _AllocatorHooks,
    shortage_advisory_allowed=None,
):
    eff_allowed = (advisory_seats_enabled if shortage_advisory_allowed is None
                   else shortage_advisory_allowed)
    if (strategy == "strict_hold"
            or eff_allowed is not True
            or isinstance(advisory_seat_count, bool)
            or not isinstance(advisory_seat_count, int)
            or advisory_seat_count < 1
            or _configured_quorum_pair(audit_roles) is None):
        return None
    try:
        return resolve_quorum_shortage_allocation_impl(
            candidates, exec_roles=exec_roles, audit_roles=audit_roles,
            strategy=strategy,
            quorum_shortage_min_reviewers=quorum_shortage_min_reviewers,
            quorum_shortage_min_supervisors=quorum_shortage_min_supervisors,
            degraded_audit_fallback_tiers=degraded_audit_fallback_tiers,
            **{**forward_kwargs,
               "advisory_seats_enabled": advisory_seats_enabled,
               "advisory_seat_count": advisory_seat_count,
               "shortage_advisory_allowed": eff_allowed}, hooks=hooks)
    except AllocationHoldError as error:
        if error.code == "advisory_paid_cost_cap_exceeded":
            raise
        return None


def _handle_allocation_hold_impl(
    error, candidates, pool, exec_roles, audit_roles, audit_role_min_rank,
    tainted, role_model_bindings, max_per_backend_pool, pool_caps,
    wave_scoped_concurrency, low_pools, reasons_by_key, pool_allowed_roles,
    cost_balance_mode, universe, *, strategy,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors,
    degraded_audit_fallback_tiers, advisory_seats_enabled,
    advisory_seat_count, fwd, hooks: _AllocatorHooks,
    shortage_advisory_allowed=None,
):
    eff_allowed = (advisory_seats_enabled if shortage_advisory_allowed is None
                   else shortage_advisory_allowed)
    if error.code != "advisory_paid_cost_cap_exceeded":
        fallback = _try_quorum_shortage_fallback_impl(
            candidates, exec_roles=exec_roles, audit_roles=audit_roles,
            strategy=strategy,
            quorum_shortage_min_reviewers=quorum_shortage_min_reviewers,
            quorum_shortage_min_supervisors=quorum_shortage_min_supervisors,
            degraded_audit_fallback_tiers=degraded_audit_fallback_tiers,
            advisory_seats_enabled=advisory_seats_enabled,
            advisory_seat_count=advisory_seat_count, forward_kwargs=fwd, hooks=hooks,
            shortage_advisory_allowed=shortage_advisory_allowed)
        if fallback is not None:
            return fallback
    advisory_enabled = (
        advisory_seats_enabled is True
        or (eff_allowed is True and strategy != "strict_hold"))
    has_advisory_count = (
        isinstance(advisory_seat_count, int)
        and not isinstance(advisory_seat_count, bool)
        and advisory_seat_count >= 1)
    advisory_roles = (
        [f"{ADVISORY_ROLE_PREFIX}{index}" for index in range(1, advisory_seat_count + 1)]
        if (advisory_enabled and has_advisory_count) else [])
    diag = _finalize_selection_diagnostics(
        candidates, pool, exec_roles, audit_roles, audit_role_min_rank, tainted,
        role_model_bindings, (), max_per_backend_pool, pool_caps,
        wave_scoped_concurrency, low_pools, reasons_by_key, {},
        pool_allowed_roles=pool_allowed_roles, cost_balance_mode=cost_balance_mode,
        catalog_candidates=universe,
        audit_role_requirements=fwd.get("audit_role_requirements"),
        required_tool_access=fwd.get("required_tool_access", "any"),
        advisory_required_tool_access=fwd.get("advisory_required_tool_access", "any"),
        require_sensitive_read_isolation=fwd.get("require_sensitive_read_isolation", False),
        audit_purpose=fwd.get("audit_purpose"), advisory_roles=advisory_roles)
    if ((advisory_enabled or has_advisory_count)
            and strategy == "strict_hold"
            and _configured_quorum_pair(audit_roles) is not None
            and error.code == "insufficient_cross_family_audit_pool"):
        out = AllocationHoldError("insufficient_distinct_audit_families")
        out.selection_diagnostics = diag
        raise out from error
    params = _p1_params(fwd)
    diag["deficit_decay_half_life_sec"] = params["deficit_decay_half_life_sec"]
    diag["deficit_clamp_max"] = params["deficit_clamp_max"]
    error.selection_diagnostics = diag
    raise error
