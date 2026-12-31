"""Layer 2 策略：零投票顾问席选择与短缺/附着顾问分配。"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, _model_id, _pool_id, binding_explicitly_targets_pool, filter_role_bound_options, preferred_model_bonus
from synodx.policy.routing.user_selection_policy import ADVISORY_ROLE_RE, decay_pool_deficits, evaluate_pool_role_allowed, normalize_pool_usage_weights, normalize_prior_pool_usage
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _P1_CAP_EPS, _catalog_universe, _eligibility_kwargs, _p1_inherited_formal_cost, _p1_number, _required_advisory, _role_audit_requirement, is_audit_candidate_eligible
from synodx.policy.allocator.allocator_pool_prep import _ensure_generation_ranks, _prepare_pool
from synodx.policy.allocator.allocator_shortage_policy import ADVISORY_ROLE_PREFIX, AllocationHoldError, _profile_id, _stripped_set, _tier
from synodx.policy.allocator.allocator_topology_band import _family_set


def _advisory_rank_key(candidate, usage, weights, prior, ranking_preference,
                       cost_balance_mode, deficits=None):
    pool = candidate["backend_pool_id"]
    weight = weights.get(pool, 1.0) if weights else 1.0
    pressure = (round((prior.get(pool, 0) + usage.get(pool, 0) + 1) / weight, 6)
                if (weights or prior) else usage.get(pool, 0))
    if deficits:
        pressure = round(-deficits.get(pool, 0.0), 6)
    cost = float(candidate["credit_multiplier"])
    bucket = free_first_cost_bucket(cost)
    gen = -int(candidate.get("generation_rank", 1))
    bonus = preferred_model_bonus({"0": candidate})
    if cost_balance_mode == "free_first_weighted":
        return (bucket, pressure, cost, -bonus[0], -bonus[1], gen, _profile_id(candidate))
    if ranking_preference == "cost_first" or cost_balance_mode == "cost_first":
        return (cost, pressure, -bonus[0], -bonus[1], gen, _profile_id(candidate))
    return (pressure, -bonus[0], -bonus[1], gen, cost, _profile_id(candidate))


def _advisory_cap_filter(rem, cap_budget, used_adv_cost, *, require_advisory=True,
                         diagnostics=None):
    """Free advisory seats stay compliant; paid seats must fit the remaining cap."""
    budget = cap_budget - used_adv_cost + _P1_CAP_EPS
    free = [cand for cand in rem if float(cand["credit_multiplier"]) == 0.0]
    paid = [cand for cand in rem
            if 0.0 < float(cand["credit_multiplier"]) <= budget]
    if not free and not paid:
        if require_advisory:
            raise AllocationHoldError("advisory_paid_cost_cap_exceeded")
        if diagnostics is not None:
            diagnostics["advisory_cap_omitted"] = True
            diagnostics["advisory_cap_omitted_reason"] = "advisory_paid_cost_cap_exceeded"
        return []
    return free + paid


def _is_readonly_s1(candidate) -> bool:
    return (_tier(candidate) == "tier_s1"
            and candidate.get("permission_set_id") == "readonly_zero_shell_zero_write"
            and candidate.get("evidence_tier") == "verified_readonly_invocation")


def _advisory_same_origin_bucket(rem, tainted_set, formal_set):
    """Strict two-tier same-origin filter; independent non-same-origin is excluded."""
    tier1 = [cand for cand in rem if cand["origin_family"] in tainted_set]
    if tier1:
        return tier1
    return [cand for cand in rem if cand["origin_family"] in formal_set]


def _advisory_role_options(rem, role, *, same_origin_only, same_origin_context,
                           tainted_set, formal_set, role_model_bindings,
                           universe, requirement, pool_allowed_roles):
    if pool_allowed_roles:
        acl_policy = {"pool_allowed_roles": pool_allowed_roles}
        rem = [cand for cand in rem
               if evaluate_pool_role_allowed(cand["backend_pool_id"], role, acl_policy)]
    if isinstance(role_model_bindings, Mapping) and role in role_model_bindings:
        try:
            rem = filter_role_bound_options(
                role, rem, role_model_bindings, all_candidates=universe)
        except RoleModelBindingAmbiguousError:
            return []
    rem = [cand for cand in rem
           if is_audit_candidate_eligible(cand, **_eligibility_kwargs(requirement))[0]]
    if same_origin_only and same_origin_context:
        return _advisory_same_origin_bucket(rem, tainted_set, formal_set)
    return rem


def _advisory_auto_call_allowed(cand, role, role_model_bindings):
    """A default-auto-call-disabled row is visible only to its explicitly bound roles."""
    if cand.get("default_auto_call_disabled") is not True:
        return True
    bound_roles = cand.get("explicit_pool_bound_roles") or ()
    if (isinstance(bound_roles, (list, tuple, set, frozenset))
            and role in bound_roles):
        return True
    return binding_explicitly_targets_pool(
        role, _pool_id(cand), _model_id(cand), role_model_bindings)


def _advisory_role_sequence(count: int, audit_role_requirements) -> list[str]:
    if isinstance(audit_role_requirements, Mapping):
        explicit = [
            role.strip()
            for role, spec in audit_role_requirements.items()
            if isinstance(role, str) and ADVISORY_ROLE_RE.fullmatch(role.strip())
            and isinstance(spec, Mapping)
            and spec.get("_explicit_advisory_target") is True
        ]
        if explicit:
            return explicit
    return [f"{ADVISORY_ROLE_PREFIX}{index}" for index in range(1, count + 1)]


def select_advisory_seats(
    candidates: list[dict], *, count: int = 1,
    exclude_profiles: frozenset[str] = frozenset(),
    now_ts: int = 1000, max_credit_multiplier: float = 0.85,
    denylisted_models: frozenset[str] = frozenset(),
    denylisted_profiles: frozenset[str] = frozenset(),
    ranking_preference: str = "cost_first",
    cost_balance_mode: str = "free_first_weighted",
    pool_usage_weights: Mapping[str, float] | None = None,
    prior_pool_usage: Mapping[str, int] | None = None,
    pool_gate_policy: Mapping | None = None,
    pool_allowed_roles: Mapping | None = None,
    tainted_families: frozenset[str] | set[str] | None = None,
    formal_audit_families: frozenset[str] | set[str] | None = None,
    same_origin_only: bool = True,
    role_model_bindings: Mapping[str, str] | None = None,
    audit_role_requirements: Mapping[str, Mapping] | None = None,
    required_tool_access: str = "any",
    require_sensitive_read_isolation: bool = False,
    audit_purpose: str | None = None,
    catalog_candidates: list[dict] | None = None,
    prior_audit_deficits: Mapping | None = None,
    deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0,
    advisory_paid_cost_cap_ratio: float = 0.20,
    formal_expected_cost: float | None = None,
    advisory_budget_remaining: float | None = None,
    require_advisory: bool = True, diagnostics: dict | None = None,
) -> list[dict]:
    """Select 0-vote tier_s1 same-origin advisory seats without diluting formal votes."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("advisory_seat_count_invalid")
    if count == 0:
        return []
    ranked = _ensure_generation_ranks(candidates)
    denied_models = _stripped_set(denylisted_models)
    denied_profiles = _stripped_set(denylisted_profiles) | _stripped_set(exclude_profiles)
    weights = normalize_pool_usage_weights(pool_usage_weights)
    prior = normalize_prior_pool_usage(prior_pool_usage)
    pool = _prepare_pool(
        ranked, now_ts, max_credit_multiplier, denied_models, denied_profiles,
        pool_gate_policy, cost_balance_mode=cost_balance_mode)
    eligible = [
        cand for cand in pool
        if _is_readonly_s1(cand) and weights.get(cand["backend_pool_id"], 1.0) != 0.0
    ]
    same_origin_context = tainted_families is not None or formal_audit_families is not None
    tainted_set = _family_set(tainted_families)
    formal_set = _family_set(formal_audit_families)
    universe = _catalog_universe(catalog_candidates, candidates)
    deficits = (decay_pool_deficits(
        prior_audit_deficits, now_ts=now_ts,
        half_life_sec=deficit_decay_half_life_sec,
        clamp_max=deficit_clamp_max) if prior_audit_deficits is not None else None)
    cap_budget = (advisory_paid_cost_cap_ratio * float(formal_expected_cost)
                  if formal_expected_cost is not None else None)
    if advisory_budget_remaining is not None:
        remaining = _p1_number(advisory_budget_remaining, "advisory_budget_remaining",
                               0.0, math.inf, "advisory_budget_remaining_invalid")
        cap_budget = remaining if cap_budget is None else min(cap_budget, remaining)
    selected, usage, used_profiles, used_families = [], {}, set(), set()
    used_adv_cost = 0.0
    for role in _advisory_role_sequence(count, audit_role_requirements):
        requirement = _role_audit_requirement(
            role, audit_role_requirements, required_tool_access,
            required_tool_access, require_sensitive_read_isolation, audit_purpose)
        rem = [cand for cand in eligible
               if _profile_id(cand) not in used_profiles
               and _advisory_auto_call_allowed(cand, role, role_model_bindings)]
        rem = _advisory_role_options(
            rem, role, same_origin_only=same_origin_only,
            same_origin_context=same_origin_context, tainted_set=tainted_set,
            formal_set=formal_set, role_model_bindings=role_model_bindings,
            universe=universe, requirement=requirement,
            pool_allowed_roles=pool_allowed_roles)
        if not rem:
            break
        if cap_budget is not None:
            rem = _advisory_cap_filter(
                rem, cap_budget, used_adv_cost, require_advisory=require_advisory,
                diagnostics=diagnostics)
            if not rem:
                break
        distinct = [cand for cand in rem if cand["origin_family"] not in used_families]
        chosen = min(distinct or rem, key=lambda cand: _advisory_rank_key(
            cand, usage, weights, prior, ranking_preference, cost_balance_mode,
            deficits=deficits))
        pid = _profile_id(chosen)
        used_profiles.add(pid)
        used_families.add(chosen["origin_family"])
        used_adv_cost += float(chosen["credit_multiplier"])
        pool_id = chosen["backend_pool_id"]
        usage[pool_id] = usage.get(pool_id, 0) + 1
        selected.append({
            **chosen, "role": role, "tier": "tier_s1",
            "capability_tier": "tier_s1", "voting_weight": 0,
            "advisory_only": True,
        })
    return selected


def _attach_advisory_assignments_impl(result, candidates, *, hooks: _AllocatorHooks,
                                      advisory_seats_enabled, advisory_seat_count,
                                      forward_kwargs):
    if (advisory_seats_enabled is True
            and isinstance(advisory_seat_count, int)
            and not isinstance(advisory_seat_count, bool)
            and advisory_seat_count >= 1):
        formal_assignments = (result.get("audit_assignments") or {}).values()
        formal_profiles = frozenset(
            _profile_id(c) for c in (*formal_assignments,
                                     *(result.get("exec_assignments") or {}).values()))
        formal_families = _family_set(
            forward_kwargs.get("formal_audit_families")) | {
                c["origin_family"] for c in formal_assignments}
        pref = ("cost_first" if not forward_kwargs["prefer_higher_capability"]
                else "capability_first")
        select_kwargs = dict(
            count=advisory_seat_count, exclude_profiles=formal_profiles,
            now_ts=forward_kwargs["now_ts"],
            max_credit_multiplier=forward_kwargs["max_credit_multiplier"],
            denylisted_models=forward_kwargs["denylisted_models"],
            denylisted_profiles=forward_kwargs["denylisted_profiles"],
            ranking_preference=pref,
            cost_balance_mode=forward_kwargs["cost_balance_mode"],
            pool_usage_weights=forward_kwargs["pool_usage_weights"],
            prior_pool_usage=forward_kwargs["prior_audit_usage"],
            pool_gate_policy=forward_kwargs["pool_gate_policy"],
            pool_allowed_roles=forward_kwargs.get("pool_allowed_roles"),
            tainted_families=result.get("tainted_families"),
            formal_audit_families=formal_families,
            role_model_bindings=forward_kwargs.get("role_model_bindings"),
            audit_role_requirements=forward_kwargs.get("audit_role_requirements"),
            required_tool_access=forward_kwargs.get(
                "advisory_required_tool_access", "any"),
            require_sensitive_read_isolation=forward_kwargs.get(
                "require_sensitive_read_isolation", False),
            audit_purpose=forward_kwargs.get("audit_purpose"),
            catalog_candidates=forward_kwargs.get("catalog_candidates"),
            prior_audit_deficits=forward_kwargs.get("prior_audit_deficits"),
            deficit_decay_half_life_sec=forward_kwargs.get("deficit_decay_half_life_sec", 86400.0),
            deficit_clamp_max=forward_kwargs.get("deficit_clamp_max", 2.0),
            advisory_paid_cost_cap_ratio=forward_kwargs.get("advisory_paid_cost_cap_ratio", 0.20),
            diagnostics=result.setdefault("selection_diagnostics", {}),
            require_advisory=_required_advisory(forward_kwargs, not (
                result.get("exec_assignments") or formal_assignments)),
            advisory_budget_remaining=forward_kwargs.get("advisory_budget_remaining"),
            formal_expected_cost=_p1_inherited_formal_cost((
                *(result.get("exec_assignments") or {}).values(), *formal_assignments),
                len(result.get("exec_assignments") or {}), forward_kwargs))
        result["advisory_assignments"] = hooks.select_advisory_seats(
            candidates, **select_kwargs)
    return result


def _shortage_advisory_assignments_impl(candidates, audit_map, advisory_seat_count,
                                   effective_tainted, formal_families, forward,
                                   formal_expected_cost=None, diagnostics=None,
                                   exec_profiles=frozenset(), *, hooks: _AllocatorHooks):
    formal_profiles = frozenset(_profile_id(c) for c in audit_map.values()) | exec_profiles
    pref = ("cost_first" if not forward.get("prefer_higher_capability", True)
            else "capability_first")
    return hooks.select_advisory_seats(
        candidates, count=advisory_seat_count, exclude_profiles=formal_profiles,
        now_ts=forward.get("now_ts", 1000),
        max_credit_multiplier=forward.get("max_credit_multiplier", 0.85),
        denylisted_models=forward.get("denylisted_models", frozenset()),
        denylisted_profiles=forward.get("denylisted_profiles", frozenset()),
        ranking_preference=pref,
        cost_balance_mode=forward.get("cost_balance_mode", "weighted_then_cost"),
        pool_usage_weights=forward.get("pool_usage_weights"),
        prior_pool_usage=forward.get("prior_audit_usage"),
        pool_gate_policy=forward.get("pool_gate_policy"),
        pool_allowed_roles=forward.get("pool_allowed_roles"),
        tainted_families=effective_tainted,
        formal_audit_families=formal_families,
        role_model_bindings=forward.get("role_model_bindings"),
        audit_role_requirements=forward.get("audit_role_requirements"),
        required_tool_access=forward.get("advisory_required_tool_access", "any"),
        require_sensitive_read_isolation=forward.get(
            "require_sensitive_read_isolation", False),
        audit_purpose=forward.get("audit_purpose"),
        catalog_candidates=forward.get("catalog_candidates"),
        prior_audit_deficits=forward.get("prior_audit_deficits"),
        deficit_decay_half_life_sec=forward.get("deficit_decay_half_life_sec", 86400.0),
        deficit_clamp_max=forward.get("deficit_clamp_max", 2.0),
        advisory_paid_cost_cap_ratio=forward.get("advisory_paid_cost_cap_ratio", 0.20),
        advisory_budget_remaining=forward.get("advisory_budget_remaining"),
        require_advisory=_required_advisory(forward, True),
        formal_expected_cost=formal_expected_cost, diagnostics=diagnostics)
