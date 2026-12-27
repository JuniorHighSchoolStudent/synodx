"""Layer 2 ?????? P1 ?????????????????"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.routing.user_selection_policy import normalize_cascade_routing_policy, normalize_pool_usage_weights, normalize_prior_pool_usage
from synodx.policy.allocator.allocator_p1_scoring import _p1_params, _p1_unified_active, _topology_row_impl
from synodx.policy.allocator.allocator_p1_select import _p1_band, _p1_rank_score
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks
from synodx.policy.allocator.allocator_package_plans import _allocate_plan_impl, _combo_candidates, _drop_failed_profiles, _exec_combinations, _failed_attempt_sets, _is_ask_row, _package_request
from synodx.policy.allocator.allocator_pool_prep import _diverse_allocation_kwargs
from synodx.policy.allocator.allocator_shortage_policy import AllocationHoldError, _P1_OBJECTIVE_KEYS, _profile_id, _stripped_set
from synodx.policy.allocator.allocator_trait_stats import _combo_selection, _prior_version, _routing, _routing_entry
from synodx.policy.allocator.allocator_work_diagnostics import _circuit_event, _is_work_row, _merge_work_diagnostics

def _p1_work_pool_for_role_impl(candidates, role, failed, min_rank, call_kwargs,
                           recent_records, public_prior, project_id, *, hooks: _AllocatorHooks):
    """Filter package candidates for one exec role under the unified objective."""
    failed_roles, failed_profiles = failed
    if role in failed_roles:
        return [], []
    base = _drop_failed_profiles(candidates, failed_profiles)
    combos, _ = _exec_combinations(
        base, (role,), min_rank, failed,
        call_kwargs.get("role_model_bindings"), call_kwargs.get("catalog_candidates"),
        free_trial_min_rank=call_kwargs.get("free_trial_min_rank"),
        cost_balance_mode=call_kwargs.get("cost_balance_mode", "weighted_then_cost"))
    combos, circuit_open, _events = hooks.filter_work_combos(
        combos, call_kwargs, recent_records, project_id, public_prior)
    allowed = {_profile_id(row) for _seat, row in combos}
    kept = [row for row in base
            if _is_ask_row(row) or (_is_work_row(row) and _profile_id(row) in allowed)]
    return kept, circuit_open

def _p1_package_candidate_row_impl(result, role, recent_records, public_prior,
                              project_id, call_kwargs, params, *, hooks: _AllocatorHooks):
    selected_exec = result["exec_assignments"][role]
    selection = (selected_exec, *result["audit_assignments"].values())
    p_exec = hooks.candidate_trait_stats(
        selected_exec, recent_records, project_id, public_prior,
        task_trait=call_kwargs.get("task_trait"))[0]
    return _topology_row_impl(
        selection, 1, tuple(result.get("advisory_assignments") or ()),
        params["advisory_paid_cost_cap_ratio"], p_exec)

def _p1_band_pool_shares(band, weights):
    def _norm(pools):
        total = sum(weights.get(p, 1.0) for p in pools)
        return {p: (weights.get(p, 1.0) / total if total > 0 else 0.0)
                for p in pools}
    e_exec = sorted({p for row in band for p in row["exec_pools"]})
    e_audit = sorted({p for row in band for p in row["audit_pools"]})
    return _norm(e_exec), _norm(e_audit)

def _p1_package_role_score(row, role, result, call_kwargs, *, weights,
                           prior, prior_audit, q_exec, q_audit,
                           d_exec, d_audit, use_deficits):
    return _p1_rank_score(
        row, exec_roles=(role,), weights=weights, prior=prior,
        prior_audit=prior_audit, q_exec=q_exec, q_audit=q_audit,
        d_exec=d_exec, d_audit=d_audit, use_deficits=use_deficits,
        low_pools=_stripped_set(call_kwargs.get("quota_low_pools", ())),
        audit_roles=tuple(result["audit_assignments"].keys()),
        audit_role_requirements=call_kwargs.get("audit_role_requirements"),
        audit_purpose=call_kwargs.get("audit_purpose"),
        credit_weighted_pressure=call_kwargs.get("credit_weighted_pressure", False),
        cost_balance_mode=call_kwargs.get("cost_balance_mode", "weighted_then_cost"))

def _p1_allocate_work_impl(candidates, roles, min_rank, failed, recent_records,
                      public_prior, project_id, call_kwargs, *, hooks: _AllocatorHooks):
    """Work-package selection using the same unified topology objective."""
    params = _p1_params(call_kwargs)
    combos, binding_ambiguous = _exec_combinations(
        candidates, roles, min_rank, failed,
        call_kwargs.get("role_model_bindings"), call_kwargs.get("catalog_candidates"),
        free_trial_min_rank=call_kwargs.get("free_trial_min_rank"),
        cost_balance_mode=call_kwargs.get("cost_balance_mode", "weighted_then_cost"))
    circuit_open = []
    hold_code = None
    cap_exceeded = False
    feasible = []
    for role in roles:
        kept, open_rows = _p1_work_pool_for_role_impl(
            candidates, role, failed, min_rank, call_kwargs,
            recent_records, public_prior, project_id, hooks=hooks)
        circuit_open.extend(open_rows)
        if not kept:
            continue
        kwargs = _diverse_allocation_kwargs({
            **call_kwargs, "exec_roles": (role,),
            "audit_quorum_shortage_strategy": "strict_hold"})
        kwargs.pop("shortage_advisory_allowed", None)
        try:
            result = hooks.allocate_diverse_topology(
                kept, recent_records=recent_records, public_prior=public_prior,
                project_id=project_id, **kwargs)
        except AllocationHoldError as error:
            if error.code == "advisory_paid_cost_cap_exceeded":
                cap_exceeded = True
                continue
            if error.code == "role_model_binding_ambiguous":
                binding_ambiguous = True
            hold_code = hold_code or error.code
            continue
        row = _p1_package_candidate_row_impl(
            result, role, recent_records, public_prior, project_id,
            call_kwargs, params, hooks=hooks)
        if row is not None:
            feasible.append((role, result, row))
    if not feasible:
        feasible = _p1_shortage_fallback_impl(
            candidates, combos, failed, call_kwargs, recent_records,
            public_prior, project_id, params, hooks=hooks)
    if not feasible:
        if cap_exceeded:
            raise AllocationHoldError("advisory_paid_cost_cap_exceeded")
        if binding_ambiguous:
            raise AllocationHoldError("role_model_binding_ambiguous")
        raise AllocationHoldError(hold_code or "execution_pool_starved_or_quorum_conflict")
    mode = call_kwargs.get("cost_balance_mode", "weighted_then_cost")
    band = _p1_band([row for _role, _result, row in feasible], mode,
                    params["cost_tolerance_ratio"], params["cost_tolerance_abs"])
    band_ids = {id(row) for row in band}
    feasible = [item for item in feasible if id(item[2]) in band_ids]
    weights = normalize_pool_usage_weights(call_kwargs.get("pool_usage_weights"))
    prior = normalize_prior_pool_usage(call_kwargs.get("prior_pool_usage"))
    prior_audit = normalize_prior_pool_usage(call_kwargs.get("prior_audit_usage"))
    q_exec, q_audit = _p1_band_pool_shares(band, weights)
    first_diag = feasible[0][1].get("selection_diagnostics") or {}
    use_deficits = ("decayed_exec_deficits" in first_diag
                    or "decayed_audit_deficits" in first_diag)
    d_exec = first_diag.get("decayed_exec_deficits") or {}
    d_audit = first_diag.get("decayed_audit_deficits") or {}
    best = best_score = best_ids = None
    best_role = best_pool = None
    for role, result, row in feasible:
        score = _p1_package_role_score(
            row, role, result, call_kwargs, weights=weights, prior=prior,
            prior_audit=prior_audit, q_exec=q_exec, q_audit=q_audit,
            d_exec=d_exec, d_audit=d_audit, use_deficits=use_deficits)
        ids = tuple(_profile_id(c) for c in (
            result["exec_assignments"][role], *result["audit_assignments"].values()))
        if best_score is None or score > best_score or (score == best_score and ids < best_ids):
            best, best_score, best_ids = result, score, ids
            best_role = role
            best_pool = result["exec_assignments"][role]["backend_pool_id"]
    return _finalize_p1_package_result_impl(
        candidates, best, best_role, best_pool, combos, circuit_open, failed,
        roles, min_rank, call_kwargs, recent_records, public_prior, project_id,
        hooks=hooks)

def _p1_shortage_fallback_impl(candidates, combos, failed, call_kwargs,
                          recent_records, public_prior, project_id, params, *,
                          hooks: _AllocatorHooks):
    """Collect shortage resolutions whose snapshot matches dispatch_seats."""
    if call_kwargs.get("audit_quorum_shortage_strategy", "strict_hold") == "strict_hold":
        return []
    filtered, _open, _events = hooks.filter_work_combos(
        combos, call_kwargs, recent_records, project_id, public_prior)
    feasible = []
    saw_advisory_cap_hold = False
    for role, row in filtered:
        profile = _profile_id(row)
        kwargs = _diverse_allocation_kwargs({
            **call_kwargs, "exec_roles": (role,),
            "recent_records": recent_records, "public_prior": public_prior,
            "project_id": project_id,
        })
        try:
            result = hooks.allocate_diverse_topology(
                _combo_candidates(candidates, profile, failed[1]), **kwargs)
        except AllocationHoldError as error:
            if error.code == "advisory_paid_cost_cap_exceeded":
                saw_advisory_cap_hold = True
            continue
        if result["exec_assignments"].get(role, {}).get("profile_id") != profile:
            continue
        band_row = _p1_package_candidate_row_impl(
            result, role, recent_records, public_prior, project_id,
            call_kwargs, params, hooks=hooks)
        if band_row is not None:
            feasible.append((role, result, band_row))
    if not feasible and saw_advisory_cap_hold:
        raise AllocationHoldError("advisory_paid_cost_cap_exceeded")
    return feasible

def _finalize_p1_package_result_impl(candidates, best, best_role, best_pool, combos,
                                circuit_open, failed, roles, min_rank, call_kwargs,
                                recent_records, public_prior, project_id, *,
                                hooks: _AllocatorHooks):
    chosen_profile = _profile_id(best["exec_assignments"][best_role])
    entries = [_routing_entry(
        role, row, "selected" if role == best_role
        and row["backend_pool_id"] == best_pool
        and _profile_id(row) == chosen_profile else "not_selected")
        for role, row in combos]
    _p, prior_diag, _samples = hooks.candidate_trait_stats(
        best["exec_assignments"][best_role], recent_records, project_id,
        public_prior, task_trait=call_kwargs.get("task_trait"))
    best["package_routing"] = _routing(
        "work", roles, best_role, entries, _prior_version(public_prior),
        prior_diag["sample_count"], diagnostics=prior_diag)
    if circuit_open:
        best["package_routing"]["circuit_breaker_events"] = [
            _circuit_event(row, call_kwargs.get("task_trait"), {"state": "open"})
            for row in circuit_open]
    selected_rows = (*_combo_selection(best, best_role, "work"),
                     *(best.get("advisory_assignments") or ()))
    mismatched = hooks.package_work_tier_mismatches(
        candidates, roles, min_rank, failed, call_kwargs,
        selected_rows=selected_rows)
    _merge_work_diagnostics(best.setdefault("selection_diagnostics", {}),
                            mismatched, circuit_open)
    return best

def _allocate_work_impl(candidates, roles, min_rank, failed, recent_records,
                   public_prior, project_id, call_kwargs, *, hooks: _AllocatorHooks):
    if _p1_unified_active(call_kwargs):
        return _p1_allocate_work_impl(
            candidates, roles, min_rank, failed, recent_records,
            public_prior, project_id, call_kwargs, hooks=hooks)
    combos, binding_ambiguous = _exec_combinations(
        candidates, roles, min_rank, failed,
        call_kwargs.get("role_model_bindings"), call_kwargs.get("catalog_candidates"),
        free_trial_min_rank=call_kwargs.get("free_trial_min_rank"),
        cost_balance_mode=call_kwargs.get("cost_balance_mode", "weighted_then_cost"))
    combos, circuit_open_rows, circuit_events = hooks.filter_work_combos(
        combos, call_kwargs, recent_records, project_id, public_prior)
    best = best_score = best_ids = None
    best_role = best_profile = best_row = None
    binding_failure = False
    cap_exceeded = False
    for role, row in combos:
        profile = _profile_id(row)
        try:
            attempt_kwargs = _diverse_allocation_kwargs(
                {**call_kwargs, "exec_roles": (role,)})
            result = hooks.allocate_diverse_topology(
                _combo_candidates(candidates, profile, failed[1]),
                **attempt_kwargs)
        except AllocationHoldError as error:
            if error.code == "advisory_paid_cost_cap_exceeded":
                cap_exceeded = True
            elif error.code == "role_model_binding_ambiguous":
                binding_failure = True
            continue
        if result["exec_assignments"][role]["profile_id"] != profile:
            continue
        score = hooks.work_score(result, role, row, call_kwargs,
                                 recent_records, project_id, public_prior)
        ids = tuple(_profile_id(item) for item in _combo_selection(result, role, "work"))
        if best_score is None or score > best_score or (score == best_score and ids < best_ids):
            best, best_score, best_ids = result, score, ids
            best_role, best_profile, best_row = role, profile, row
    if best is None:
        if cap_exceeded:
            raise AllocationHoldError("advisory_paid_cost_cap_exceeded")
        if binding_ambiguous or binding_failure:
            raise AllocationHoldError("role_model_binding_ambiguous")
        mismatched = hooks.package_work_tier_mismatches(
            candidates, roles, min_rank, failed, call_kwargs, selected_rows=())
        pool_allowed_roles = call_kwargs.get("pool_allowed_roles")
        diagnostics = _merge_work_diagnostics({
            "filtered_out": [],
            "exec_ranking": [],
            "cost_balance_mode": call_kwargs.get("cost_balance_mode", "weighted_then_cost"),
            "pool_allowed_roles": (
                {key: list(value) for key, value in pool_allowed_roles.items()}
                if isinstance(pool_allowed_roles, Mapping) else {}),
        }, mismatched, circuit_open_rows)
        error = AllocationHoldError("execution_pool_starved_or_quorum_conflict")
        error.selection_diagnostics = diagnostics
        raise error
    entries = [_routing_entry(role, row,
                              "selected" if role == best_role and _profile_id(row) == best_profile
                              else "not_selected")
               for role, row in combos]
    _p, prior_diagnostics, _samples = hooks.candidate_trait_stats(
        best_row, recent_records, project_id, public_prior,
        task_trait=call_kwargs.get("task_trait"))
    best["package_routing"] = _routing(
        "work", roles, best_role, entries, _prior_version(public_prior),
        prior_diagnostics["sample_count"], diagnostics=prior_diagnostics)
    if circuit_events:
        best["package_routing"]["circuit_breaker_events"] = circuit_events
    selected_rows = (*_combo_selection(best, best_role, "work"),
                     *(best.get("advisory_assignments") or ()))
    mismatched = hooks.package_work_tier_mismatches(
        candidates, roles, min_rank, failed, call_kwargs,
        selected_rows=selected_rows)
    diagnostics = best.get("selection_diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
        best["selection_diagnostics"] = diagnostics
    _merge_work_diagnostics(diagnostics, mismatched, circuit_open_rows)
    return best

def allocate_package_topology_impl(
    candidates: list[dict], *, eligible_exec_roles, min_exec_rank: int = 1,
    purpose: str = "work", recent_records=(), public_prior=None, project_id=None,
    failed_attempts=(),
    audit_quorum_shortage_strategy: str = "strict_hold",
    quorum_shortage_min_reviewers: int = 1,
    quorum_shortage_min_supervisors: int = 1,
    degraded_audit_fallback_tiers: tuple[str, ...] | list[str] = ("tier_s2",),
    advisory_seats_enabled: bool = False,
    advisory_seat_count: int = 0,
    shortage_advisory_allowed: bool | None = None,
    free_trial_min_rank: int | None = None,
    task_trait: str | None = None,
    cascade_routing_policy: Mapping | None = None,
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
    **kwargs
) -> dict:
    """Jointly decide one logical exec seat or one read-only flagship PLAN seat."""
    roles = _package_request(eligible_exec_roles, purpose, kwargs)
    if type(min_exec_rank) is not int or not 1 <= min_exec_rank <= 3:
        raise ValueError("min_exec_rank_invalid")
    if (free_trial_min_rank is not None
            and (type(free_trial_min_rank) is not int
                 or not 1 <= free_trial_min_rank <= 3)):
        raise ValueError("free_trial_min_rank_invalid")
    normalized_trait = (task_trait.strip()
                        if isinstance(task_trait, str) and task_trait.strip()
                        else None)
    policy = normalize_cascade_routing_policy(cascade_routing_policy)
    failed = _failed_attempt_sets(failed_attempts)
    catalog = list(kwargs.get("catalog_candidates") or ()) + list(candidates)
    call_kwargs = {
        **kwargs,
        "catalog_candidates": catalog,
        "audit_quorum_shortage_strategy": audit_quorum_shortage_strategy,
        "quorum_shortage_min_reviewers": quorum_shortage_min_reviewers,
        "quorum_shortage_min_supervisors": quorum_shortage_min_supervisors,
        "degraded_audit_fallback_tiers": degraded_audit_fallback_tiers,
        "advisory_seats_enabled": advisory_seats_enabled,
        "advisory_seat_count": advisory_seat_count,
        "shortage_advisory_allowed": shortage_advisory_allowed,
        "free_trial_min_rank": free_trial_min_rank,
        "task_trait": normalized_trait,
        "cascade_routing_policy": policy,
        "audit_role_requirements": audit_role_requirements,
        "required_tool_access": required_tool_access,
        "advisory_required_tool_access": advisory_required_tool_access,
        "require_sensitive_read_isolation": require_sensitive_read_isolation,
        "audit_purpose": audit_purpose,
        "formal_audit_families": formal_audit_families,
        **{key: locals()[key] for key in _P1_OBJECTIVE_KEYS},
    }
    if purpose == "plan":
        return _allocate_plan_impl(
            candidates, failed[1], public_prior, call_kwargs, hooks=hooks)
    return _allocate_work_impl(
        candidates, roles, min_exec_rank, failed, recent_records,
        public_prior, project_id, call_kwargs, hooks=hooks)
