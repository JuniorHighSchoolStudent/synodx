"""Layer 2 ????????????????????????"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.config.model_selection_config_helper import preferred_model_bonus
from synodx.policy.routing.user_selection_policy import normalize_family_tokens
from synodx.policy.allocator.allocator_catalog import _pressure_usage, _valid_string
from synodx.policy.allocator.allocator_search import _pick_best_ranked, _search
from synodx.policy.allocator.allocator_shortage_policy import AllocationHoldError, _profile_id, _tier, execution_rank


def _standby_key(candidate, usage, prefer_higher_capability=True, weights=None, prior=None,
                 credit_weighted_pressure=False):
    weights, prior = weights or {}, prior or {}
    pool = candidate["backend_pool_id"]
    if weights.get(pool) == 0.0:
        return (float("inf"), _profile_id(candidate))
    load = usage.get(pool, 0)
    step = candidate["credit_multiplier"] if credit_weighted_pressure else 1
    if weights or prior:
        load = round((prior.get(pool, 0) + load + step) / weights.get(pool, 1.0), 6)
    rank, cost = -AUDIT_RANK.get(_tier(candidate), 0), candidate["credit_multiplier"]
    tail = (rank, cost) if prefer_higher_capability else (cost, rank)
    return (load, *tail, _profile_id(candidate))


def _standby_rep_key(candidate):
    bonus = preferred_model_bonus({"0": candidate})
    return (-bonus[0], -bonus[1], candidate["credit_multiplier"],
            -int(candidate.get("generation_rank", 1)), _profile_id(candidate))


def _audit_standbys(pool, occupied_families, usage, prefer_higher_capability=True,
                    weights=None, prior=None, credit_weighted_pressure=False):
    eligible = [candidate for candidate in pool
                if candidate["origin_family"] not in occupied_families
                and AUDIT_RANK.get(_tier(candidate), 0) >= 2
                and (weights or {}).get(candidate["backend_pool_id"]) != 0.0]
    if not prefer_higher_capability:
        best = {}
        for candidate in eligible:
            family = candidate["origin_family"]
            key = _standby_key(candidate, usage, prefer_higher_capability, weights, prior,
                               credit_weighted_pressure)
            if family not in best or key < best[family][0]:
                best[family] = (key, family, candidate)
        return [candidate for _, _, candidate in sorted(best.values())]
    groups = {}
    for candidate in eligible:
        signature = (candidate["backend_pool_id"], _tier(candidate))
        rep_key = _standby_rep_key(candidate)
        previous = groups.get(signature)
        if previous is None or rep_key < previous[0]:
            standby_key = _standby_key(candidate, usage, prefer_higher_capability, weights,
                                       prior, credit_weighted_pressure)
            groups[signature] = (rep_key, standby_key, candidate)
    return [candidate for _rk, _sk, candidate in sorted(
        groups.values(), key=lambda item: item[1])]


def _allocation_result(selected, exec_roles, audit_roles, prior_tainted, audit_pool, prefer_higher_capability=True,
                       weights=None, prior=None, credit_weighted_pressure=False, prior_audit=None,
                       cost_balance_mode="weighted_then_cost"):
    weights, prior = weights or {}, prior or {}
    execution, audits = selected[:len(exec_roles)], selected[len(exec_roles):]
    execution_families = {candidate["origin_family"] for candidate in execution}
    audit_families = {candidate["origin_family"] for candidate in audits}
    tainted = frozenset(prior_tainted | execution_families)
    usage = dict(Counter(candidate["backend_pool_id"] for candidate in selected))
    exec_u = dict(Counter(candidate["backend_pool_id"] for candidate in execution))
    aud_u = dict(Counter(candidate["backend_pool_id"] for candidate in audits))
    pa = prior if (prior_audit is None and not exec_roles) else (prior_audit or {})
    base, cur = (prior, exec_u) if exec_roles else (pa, aud_u)
    cumulative = {p: base.get(p, 0) + cur.get(p, 0) for p in sorted(set(base) | set(cur))
                  if base.get(p, 0) + cur.get(p, 0) > 0}
    audit_cum = {p: pa.get(p, 0) + aud_u.get(p, 0) for p in sorted(set(pa) | set(aud_u))
                 if pa.get(p, 0) + aud_u.get(p, 0) > 0}
    if credit_weighted_pressure:
        pressure = {p: round(value / weights.get(p, 1.0), 6)
                    for p, value in _pressure_usage(
                        selected, True, cost_balance_mode=cost_balance_mode).items()
                    if weights.get(p, 1.0) > 0}
    else:
        projected = {p: cumulative.get(p, 0) + audit_cum.get(p, 0) for p in set(cumulative) | set(audit_cum)} if exec_roles else cumulative
        pressure = {p: round(c / weights.get(p, 1.0), 6) for p, c in projected.items()
                    if weights.get(p, 1.0) > 0}
    return {
        "exec_assignments": dict(zip(exec_roles, execution)),
        "audit_assignments": dict(zip(audit_roles, audits)),
        "tainted_families": tainted,
        "distinct_family_count": len(execution_families | audit_families),
        "backend_pool_usage": usage,
        "cumulative_backend_pool_usage": cumulative,
        "cumulative_audit_pool_usage": audit_cum,
        "weighted_pool_pressure": pressure,
        "unoccupied_audit_standbys": _audit_standbys(
            audit_pool, tainted | audit_families, aud_u, prefer_higher_capability, weights, pa,
            credit_weighted_pressure),
    }


def _pool_limits(cap, limits):
    if cap is not None and (type(cap) is not int or cap < 1):
        raise ValueError("max_per_backend_pool_invalid")
    if limits is None:
        return None
    if not isinstance(limits, Mapping):
        raise ValueError("pool_concurrency_limits_invalid")
    for key, value in limits.items():
        if not _valid_string(key) or type(value) is not int or value < 0:
            raise ValueError("pool_concurrency_limits_invalid")
    return {key.strip(): value for key, value in limits.items()}


def _family_set(items):
    return set(normalize_family_tokens(items))


def _band_options(options, exec_count, level):
    banded = []
    for index, group in enumerate(options):
        if index < exec_count:
            banded.append([candidate for candidate in group
                           if 1 <= execution_rank(_tier(candidate)) <= level])
        else:
            banded.append([candidate for candidate in group
                           if AUDIT_RANK.get(_tier(candidate), 0) >= level])
    return banded


def _select_banded(options, exec_roles, cap, pool_caps, prefer_higher_capability=True,
                   weights=None, prior=None, wave_scoped_concurrency=False,
                   credit_weighted_pressure=False, prior_audit=None,
                   quota_low_pools=frozenset(), cost_balance_mode="weighted_then_cost",
                   audit_purpose=None, audit_roles=(), audit_role_requirements=None):
    if cost_balance_mode == "weighted_then_cost":
        for level in (3, 2, 1):
            banded = _band_options(options, len(exec_roles), level)
            if any(not group for group in banded):
                continue
            selected = _search(banded, exec_roles, cap, pool_caps,
                               prefer_higher_capability=prefer_higher_capability,
                               weights=weights, prior=prior, prior_audit=prior_audit,
                               wave_scoped_concurrency=wave_scoped_concurrency,
                               credit_weighted_pressure=credit_weighted_pressure,
                               quota_low_pools=quota_low_pools,
                               cost_balance_mode=cost_balance_mode,
                               audit_purpose=audit_purpose, audit_roles=audit_roles,
                               audit_role_requirements=audit_role_requirements)
            if selected is not None:
                return selected
        return None
    feasible = []
    for level in (3, 2, 1):
        banded = _band_options(options, len(exec_roles), level)
        if any(not group for group in banded):
            continue
        selected = _search(banded, exec_roles, cap, pool_caps,
                           prefer_higher_capability=prefer_higher_capability,
                           weights=weights, prior=prior, prior_audit=prior_audit,
                           wave_scoped_concurrency=wave_scoped_concurrency,
                           credit_weighted_pressure=credit_weighted_pressure,
                           quota_low_pools=quota_low_pools,
                           cost_balance_mode=cost_balance_mode,
                           audit_purpose=audit_purpose, audit_roles=audit_roles,
                           audit_role_requirements=audit_role_requirements)
        if selected is not None:
            feasible.append(selected)
    if not feasible:
        return None
    return _pick_best_ranked(
        feasible, exec_roles, prefer_higher_capability, weights, prior,
        prior_audit, credit_weighted_pressure, quota_low_pools,
        cost_balance_mode=cost_balance_mode, audit_purpose=audit_purpose,
        audit_roles=audit_roles, audit_role_requirements=audit_role_requirements)


def _enforce_hold_diagnosis(options, exec_roles, cap, pool_caps, wave_scoped_concurrency=False):
    feasible = _search(options, exec_roles, None, None, True)
    if feasible is None:
        raise AllocationHoldError("execution_pool_starved_or_quorum_conflict")
    if (cap is not None or pool_caps) \
            and _search(options, exec_roles, cap, pool_caps, True,
                        wave_scoped_concurrency=wave_scoped_concurrency) is None:
        raise AllocationHoldError("backend_pool_capacity_exceeded")
    raise AllocationHoldError("exec_exceeds_audit")


def _select_topology(options, exec_roles, cap, pool_caps, prefer_higher_capability=True,
                     weights=None, prior=None, enforce_exec_le_audit=False,
                     wave_scoped_concurrency=False, credit_weighted_pressure=False, prior_audit=None,
                     quota_low_pools=frozenset(), cost_balance_mode="weighted_then_cost",
                     audit_purpose=None, audit_roles=(), audit_role_requirements=None):
    if enforce_exec_le_audit:
        selected = _select_banded(options, exec_roles, cap, pool_caps,
                                  prefer_higher_capability, weights, prior,
                                  wave_scoped_concurrency, credit_weighted_pressure, prior_audit,
                                  quota_low_pools, cost_balance_mode=cost_balance_mode,
                                  audit_purpose=audit_purpose, audit_roles=audit_roles,
                                  audit_role_requirements=audit_role_requirements)
        if selected is not None:
            return selected
        _enforce_hold_diagnosis(options, exec_roles, cap, pool_caps, wave_scoped_concurrency)
    selected = _search(options, exec_roles, cap, pool_caps,
                       prefer_higher_capability=prefer_higher_capability,
                       weights=weights, prior=prior, prior_audit=prior_audit,
                       wave_scoped_concurrency=wave_scoped_concurrency,
                       credit_weighted_pressure=credit_weighted_pressure,
                       quota_low_pools=quota_low_pools,
                       cost_balance_mode=cost_balance_mode,
                       audit_purpose=audit_purpose, audit_roles=audit_roles,
                       audit_role_requirements=audit_role_requirements)
    if selected is not None:
        return selected
    if (cap is not None or pool_caps) and _search(options, exec_roles, None, None, True) is not None:
        raise AllocationHoldError("backend_pool_capacity_exceeded")
    raise AllocationHoldError("execution_pool_starved_or_quorum_conflict")
