"""Layer 2 ???P1 ???????????????????????"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.routing.cost_quota_policy import VALID_COST_BALANCE_MODES
from synodx.policy.routing.online_calibration_policy import (
    evaluate_online_calibration,
    lookup_arm_calibration,
    normalize_online_calibration_policy,
    smooth_ucb_discount,
)
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, _P1_CAP_EPS, _p1_inherited_formal_cost, _p1_number, _required_advisory
from synodx.policy.allocator.allocator_pool_prep import _validate_allocation_request
from synodx.policy.allocator.allocator_search import _extend_state
from synodx.policy.allocator.allocator_shortage_policy import AllocationHoldError, P1_OBJECTIVE_DEFAULTS, VALID_QUORUM_SHORTAGE_STRATEGIES, _profile_id, _tier, _validate_degraded_fallback_tiers, execution_rank


def _validate_diverse_request(exec_roles, max_credit_multiplier, cost_balance_mode,
                              audit_quorum_shortage_strategy, degraded_audit_fallback_tiers):
    _validate_allocation_request(exec_roles, max_credit_multiplier)
    if (not isinstance(cost_balance_mode, str)
            or cost_balance_mode not in VALID_COST_BALANCE_MODES):
        raise ValueError("cost_balance_mode_invalid")
    if (not isinstance(audit_quorum_shortage_strategy, str)
            or audit_quorum_shortage_strategy not in VALID_QUORUM_SHORTAGE_STRATEGIES):
        raise ValueError("audit_quorum_shortage_strategy_invalid")
    return _validate_degraded_fallback_tiers(degraded_audit_fallback_tiers)


def _p1_params(params):
    """Validate and normalize the P1 unified objective controls."""
    cfg = params if isinstance(params, Mapping) else {}
    return {
        "cost_tolerance_ratio": _p1_number(
            cfg.get("cost_tolerance_ratio", 0.05), "cost_tolerance_ratio", 0.0, 0.5,
            "cost_tolerance_invalid"),
        "cost_tolerance_abs": _p1_number(
            cfg.get("cost_tolerance_abs", 0.0), "cost_tolerance_abs", 0.0, 10.0,
            "cost_tolerance_invalid"),
        "advisory_paid_cost_cap_ratio": _p1_number(
            cfg.get("advisory_paid_cost_cap_ratio", 0.20),
            "advisory_paid_cost_cap_ratio", 0.0, 1.0, "advisory_paid_cost_cap_invalid"),
        "deficit_decay_half_life_sec": _p1_number(
            cfg.get("deficit_decay_half_life_sec", 86400.0),
            "deficit_decay_half_life_sec", 0.001, math.inf, "deficit_policy_invalid"),
        "deficit_clamp_max": _p1_number(
            cfg.get("deficit_clamp_max", 2.0), "deficit_clamp_max", 0.001, math.inf,
            "deficit_policy_invalid"),
        "prior_exec_deficits": cfg.get("prior_exec_deficits"),
        "prior_audit_deficits": cfg.get("prior_audit_deficits"),
        "explicit_cost_balance_mode": cfg.get("explicit_cost_balance_mode") is True,
    }


def _p1_unified_active(params):
    """Activate unified objective when explicit P1 controls or explicit mode are used."""
    cfg = params if isinstance(params, Mapping) else {}
    if (cfg.get("inherited_exec_cost") is not None
            or cfg.get("formal_expected_cost") is not None
            or cfg.get("advisory_budget_remaining") is not None
            or cfg.get("require_advisory") is not None):
        return True
    if cfg.get("explicit_cost_balance_mode") is True:
        return True
    if (cfg.get("prior_exec_deficits") is not None
            or cfg.get("prior_audit_deficits") is not None):
        return True
    cal_pol = cfg.get("online_calibration_policy")
    if isinstance(cal_pol, Mapping) and cal_pol.get("enabled") is True:
        return True
    return any(cfg.get(key) is not None and cfg.get(key) != default
               for key, default in P1_OBJECTIVE_DEFAULTS.items())


def _topology_sig(selected):
    """Objective-relevant signature used to dedupe equivalent topologies."""
    return tuple((
        cand["backend_pool_id"], _tier(cand),
        round(float(cand["credit_multiplier"]), 6), cand["origin_family"],
        _profile_id(cand),
        int(cand.get("generation_rank", 1)), cand.get("preferred_rank"),
        tuple(sorted(cand.get("recommended_roles") or ())),
        tuple(sorted(cand.get("excluded_roles") or ())),
        cand.get("tool_access"), cand.get("sensitive_read_isolation"),
    ) for cand in selected)


def _exec_le_audit(selected, exec_count):
    execs = [execution_rank(_tier(c)) for c in selected[:exec_count]]
    audits = [AUDIT_RANK.get(_tier(c), 0) for c in selected[exec_count:]]
    if not execs or not audits:
        return True
    return max(execs) <= min(audits)


def _feasible_topologies(options, exec_count, cap, pool_caps,
                         wave_scoped_concurrency=False, enforce_exec_le_audit=False,
                         limit=None):
    """Enumerate distinct feasible seat tuples; an explicit limit may bound probes."""
    if not options:
        return [()]
    stack = [(0, (), frozenset(), frozenset(), frozenset(), {}, {})]
    out, seen = [], set()
    while stack:
        state = stack.pop()
        if state[0] == len(options):
            selected = state[1]
            if enforce_exec_le_audit and not _exec_le_audit(selected, exec_count):
                continue
            sig = _topology_sig(selected)
            if sig not in seen:
                seen.add(sig)
                out.append(selected)
                if limit is not None and len(out) >= limit:
                    return None
            continue
        for candidate in options[state[0]]:
            nxt = _extend_state(state, candidate, exec_count, cap, pool_caps,
                                wave_scoped_concurrency)
            if nxt is not None:
                stack.append(nxt)
    return out


def _advisory_cap_ok(formal_cost, advisory, cap_ratio):
    paid = sum(float(cand["credit_multiplier"]) for cand in advisory
               if float(cand["credit_multiplier"]) > 0.0)
    if paid == 0.0:
        return True
    return paid <= cap_ratio * formal_cost + _P1_CAP_EPS


def _topology_row_impl(selected, exec_count, advisory, cap_ratio, p_exec, formal_cost=None):
    if formal_cost is None:
        formal_cost = sum(float(cand["credit_multiplier"]) for cand in selected)
    adv_cost = sum(float(cand["credit_multiplier"]) for cand in advisory)
    if not _advisory_cap_ok(formal_cost, advisory, cap_ratio):
        return None
    denom = max(p_exec, 0.05)
    c_formal, c_adv = formal_cost / denom, adv_cost / denom
    return {
        "selected": selected,
        "advisory": advisory,
        "formal_cost": formal_cost,
        "adv_cost": adv_cost,
        "c_formal": c_formal,
        "c_adv": c_adv,
        "c_tilde": c_formal + c_adv,
        "c_e": sum((float(c["credit_multiplier"]) for c in selected[:exec_count]), 0.0),
        "exec_count": exec_count,
        "exec_pools": sorted({c["backend_pool_id"] for c in selected[:exec_count]}),
        "audit_pools": sorted({c["backend_pool_id"] for c in selected[exec_count:]}),
    }


def _p1_exec_probability_impl(selected, exec_count, fwd, *, hooks: _AllocatorHooks):
    probabilities = []
    for candidate in selected[:exec_count]:
        probability = 0.5
        if fwd.get("public_prior") is not None or fwd.get("recent_records"):
            probability = hooks.candidate_trait_stats(
                candidate, fwd.get("recent_records") or (), fwd.get("project_id"),
                fwd.get("public_prior"), task_trait=fwd.get("task_trait"))[0]
        probabilities.append(probability)
    return math.prod(probabilities)


def _p1_topology_advisory_impl(candidates, selected, tainted, formal_families, fwd,
                          formal_cost, *, hooks: _AllocatorHooks):
    count = fwd.get("advisory_seat_count", 0)
    if (fwd.get("advisory_seats_enabled") is not True
            or isinstance(count, bool) or not isinstance(count, int) or count < 1):
        return []
    formal_profiles = frozenset(_profile_id(cand) for cand in selected)
    return hooks.select_advisory_seats(
        candidates, count=count, exclude_profiles=formal_profiles,
        now_ts=fwd.get("now_ts", 1000),
        max_credit_multiplier=fwd.get("max_credit_multiplier", 0.85),
        denylisted_models=fwd.get("denylisted_models", frozenset()),
        denylisted_profiles=fwd.get("denylisted_profiles", frozenset()),
        ranking_preference=("cost_first" if not fwd.get("prefer_higher_capability", True)
                            else "capability_first"),
        cost_balance_mode=fwd.get("cost_balance_mode", "weighted_then_cost"),
        pool_usage_weights=fwd.get("pool_usage_weights"),
        prior_pool_usage=fwd.get("prior_audit_usage"),
        pool_gate_policy=fwd.get("pool_gate_policy"),
        pool_allowed_roles=fwd.get("pool_allowed_roles"),
        tainted_families=tainted, formal_audit_families=formal_families,
        role_model_bindings=fwd.get("role_model_bindings"),
        audit_role_requirements=fwd.get("audit_role_requirements"),
        required_tool_access=fwd.get("advisory_required_tool_access", "any"),
        require_sensitive_read_isolation=fwd.get("require_sensitive_read_isolation", False),
        audit_purpose=fwd.get("audit_purpose"),
        catalog_candidates=fwd.get("catalog_candidates"),
        prior_audit_deficits=fwd.get("prior_audit_deficits"),
        deficit_decay_half_life_sec=fwd.get("deficit_decay_half_life_sec", 86400.0),
        deficit_clamp_max=fwd.get("deficit_clamp_max", 2.0),
        advisory_paid_cost_cap_ratio=fwd.get("advisory_paid_cost_cap_ratio", 0.20),
        require_advisory=_required_advisory(fwd, not selected),
        advisory_budget_remaining=fwd.get("advisory_budget_remaining"),
        formal_expected_cost=formal_cost)


def _online_calibration_context(fwd):
    raw_pol = fwd.get("online_calibration_policy")
    if not isinstance(raw_pol, Mapping) or raw_pol.get("enabled") is not True:
        return None, None
    cal_pol = normalize_online_calibration_policy(raw_pol)
    records = fwd.get("recent_records") or ()
    now_ts = int(fwd.get("now_ts", 1000))
    return evaluate_online_calibration(records, now_ts=now_ts, policy=cal_pol), cal_pol


def _apply_online_calibration(row, selected, exec_count, cal_payload, cal_pol, fwd):
    if cal_payload is None:
        return row
    task_trait = fwd.get("task_trait")
    role_priors = cal_payload.get("role_priors") or {}
    prior_exec = float(role_priors.get("exec", 0.5))
    seats, audit_seats, bonuses, post_probs, backoff_hits = [], [], [], [], []
    exec_overhead = 0.0
    for cand in selected[:exec_count]:
        pool = cand.get("backend_pool_id") or ""
        model = cand.get("model_id") or ""
        arm = lookup_arm_calibration(
            cal_payload, role_kind="exec", pool=pool, model=model, task_trait=task_trait)
        if arm is not None:
            p_post = arm["posterior_pass_rate"]
            post_probs.append(p_post)
            bonuses.append(arm["ucb_bonus"])
            is_backoff = bool(arm["timeout_backoff_active"])
            if is_backoff:
                backoff_hits.append(f"{pool}:{model}")
            lat = float(arm["p90_latency_sec"] or 0.0)
            lam = cal_pol["lambda_t_timeout"] if is_backoff else cal_pol["lambda_t_normal"]
            exec_overhead += lam * lat + (1.0 - p_post) * cal_pol["c_escalate_usd"]
            seats.append({
                "pool": pool, "model": model, "n_eff": arm["n_eff"],
                "posterior_pass_rate": p_post, "ucb_bonus": arm["ucb_bonus"],
                "timeout_backoff_active": is_backoff,
            })
        else:
            cold_bonus = round(cal_pol["max_ucb_bonus"] * 0.5, 6)
            post_probs.append(prior_exec)
            bonuses.append(cold_bonus)
            exec_overhead += (1.0 - prior_exec) * cal_pol["c_escalate_usd"]
            seats.append({
                "pool": pool, "model": model, "n_eff": 0.0,
                "posterior_pass_rate": None, "ucb_bonus": cold_bonus,
                "timeout_backoff_active": False,
            })
    for cand in selected[exec_count:]:
        pool = cand.get("backend_pool_id") or ""
        model = cand.get("model_id") or ""
        arm = lookup_arm_calibration(
            cal_payload, role_kind="audit", pool=pool, model=model, task_trait=task_trait)
        if arm is not None:
            is_backoff = bool(arm["timeout_backoff_active"])
            if is_backoff:
                backoff_hits.append(f"{pool}:{model}")
            audit_seats.append({
                "pool": pool, "model": model, "n_eff": arm["n_eff"],
                "posterior_pass_rate": arm["posterior_pass_rate"],
                "timeout_backoff_active": is_backoff,
            })
    adj_row = dict(row)
    if post_probs:
        denom = max(math.prod(post_probs), cal_pol["p_min"])
        adj_row["c_formal"] = (adj_row["formal_cost"] + exec_overhead) / denom
        adj_row["c_adv"] = adj_row["adv_cost"] / denom
    total_bonus = min(cal_pol["max_ucb_bonus"], math.fsum(bonuses))
    backoff_penalty = 0.25 * len(backoff_hits)
    base_tilde = adj_row["c_formal"] + adj_row["c_adv"]
    adj_row["c_tilde"] = smooth_ucb_discount(base_tilde, total_bonus) + backoff_penalty
    adj_row["online_calibration"] = {
        "enabled": True,
        "ucb_bonus_applied": round(total_bonus, 6),
        "backoff_penalty_applied": round(backoff_penalty, 6),
        "timeout_backoff_seats": backoff_hits,
        "exec_seats": seats,
        "audit_seats": audit_seats,
    }
    return adj_row


def _p1_topology_rows_impl(topologies, candidates, exec_count, tainted,
                      formal_families, fwd, params, *, hooks: _AllocatorHooks):
    """Build full-topology cost rows, eliminating advisory-cap violations."""
    cal_payload, cal_pol = _online_calibration_context(fwd)
    rows = []
    for selected in topologies:
        formal_cost = _p1_inherited_formal_cost(selected, exec_count, fwd)
        topo_tainted = tainted | {c["origin_family"] for c in selected[:exec_count]}
        topo_formal = formal_families | {c["origin_family"] for c in selected[exec_count:]}
        try:
            advisory = _p1_topology_advisory_impl(
                candidates, selected, topo_tainted, topo_formal, fwd, formal_cost,
                hooks=hooks)
        except AllocationHoldError as error:
            if error.code == "advisory_paid_cost_cap_exceeded":
                continue
            raise
        p_exec = _p1_exec_probability_impl(selected, exec_count, fwd, hooks=hooks)
        row = _topology_row_impl(selected, exec_count, advisory,
                            params["advisory_paid_cost_cap_ratio"], p_exec, formal_cost)
        if row is not None:
            rows.append(_apply_online_calibration(
                row, selected, exec_count, cal_payload, cal_pol, fwd))
    return rows
