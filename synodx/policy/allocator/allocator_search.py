"""Layer 2 ????????????????????"""

from __future__ import annotations

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.config.model_selection_config_helper import preferred_model_bonus
from synodx.policy.routing.user_selection_policy import pool_pressure_metrics
from synodx.policy.allocator.allocator_catalog import _audit_rec_bonus, _pressure_usage
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, _profile_id, _tier, execution_rank


def _ranking(selected, exec_roles, usage, prefer_higher_capability=True, weights=None, prior=None,
             prior_audit=None, credit_weighted_pressure=False, quota_low_pools=frozenset(),
             cost_balance_mode="weighted_then_cost", audit_purpose=None,
             audit_roles=(), audit_role_requirements=None):
    execution, audits = selected[:len(exec_roles)], selected[len(exec_roles):]
    exact = sum(execution_rank(_tier(candidate)) == ROLE_RANK[role]
                for role, candidate in zip(exec_roles, execution))
    audit_score = sum(AUDIT_RANK.get(_tier(candidate), 0) for candidate in audits)
    cost_score = -round(sum(candidate["credit_multiplier"] for candidate in selected), 6)
    tail = (audit_score, cost_score) if prefer_higher_capability else (cost_score, audit_score)
    families = len({candidate["origin_family"] for candidate in execution})
    bonus = preferred_model_bonus({str(index): row for index, row in enumerate(selected)})
    gen_score = sum(int(candidate.get("generation_rank", 1)) for candidate in selected)
    quota_penalty = -sum(1 for candidate in execution
                         if candidate["backend_pool_id"] in quota_low_pools)
    paid_exec = sum(1 for candidate in execution if candidate["credit_multiplier"] > 0)
    paid_audit = sum(1 for candidate in audits
                     if free_first_cost_bucket(candidate["credit_multiplier"]) > 0)
    rec_bonus = _audit_rec_bonus(
        audits, audit_roles=audit_roles,
        audit_role_requirements=audit_role_requirements,
        audit_purpose=audit_purpose)
    if weights or prior or prior_audit:
        w, p = weights or {}, prior or {}
        pa = p if (prior_audit is None and not exec_roles) else (prior_audit or {})
        exec_u = _pressure_usage(execution, credit_weighted_pressure,
                                 cost_balance_mode=cost_balance_mode)
        aud_u = _pressure_usage(audits, credit_weighted_pressure,
                                cost_balance_mode=cost_balance_mode)
        exec_peak, exec_inc, e_bon = (pool_pressure_metrics(exec_u, w, p) if exec_u
                                      else (0.0, 0.0, 0.0))
        aud_peak, aud_inc, a_bon = (pool_pressure_metrics(aud_u, w, pa) if aud_u
                                    else (0.0, 0.0, 0.0))
        if cost_balance_mode == "free_first_weighted":
            return (-paid_exec, -paid_audit, exec_peak, exec_inc, families, aud_peak,
                    aud_inc, len(exec_u), len(aud_u), len(usage),
                    round(e_bon + a_bon, 6), exact, quota_penalty,
                    *tail, rec_bonus, *bonus, gen_score)
        if cost_balance_mode == "cost_first":
            return (cost_score, exec_peak, exec_inc, families, aud_peak, aud_inc,
                    len(exec_u), len(aud_u), len(usage), round(e_bon + a_bon, 6),
                    exact, quota_penalty, audit_score, rec_bonus, *bonus, gen_score)
        return (families, exec_peak, exec_inc, aud_peak, aud_inc, len(exec_u), len(aud_u),
                len(usage), round(e_bon + a_bon, 6), exact, quota_penalty,
                *tail, rec_bonus, *bonus, gen_score)
    audit_pools = len({candidate["backend_pool_id"] for candidate in audits})
    if cost_balance_mode == "free_first_weighted":
        return (-paid_exec, -paid_audit, -max(usage.values(), default=0), families,
                len(usage), audit_pools, exact, quota_penalty,
                *tail, rec_bonus, *bonus, gen_score)
    if cost_balance_mode == "cost_first":
        return (cost_score, -max(usage.values(), default=0), families, len(usage),
                audit_pools, exact, quota_penalty, audit_score, rec_bonus, *bonus, gen_score)
    return (families, -max(usage.values(), default=0), len(usage),
            audit_pools, exact, quota_penalty, *tail, rec_bonus, *bonus, gen_score)


def _extend_state(state, candidate, exec_count, cap, pool_caps,
                  wave_scoped_concurrency=False):
    index, selected, used_profiles, execution_families, audit_families, usage, wave_usage = state
    if candidate["profile_id"] in used_profiles:
        return None
    family, backend = candidate["origin_family"], candidate["backend_pool_id"]
    limit = pool_caps[backend] if (pool_caps is not None and backend in pool_caps) else cap
    if wave_scoped_concurrency and index == exec_count:
        guard = {}  # the audit wave validates pool_concurrency_limits per wave
    else:
        guard = wave_usage if wave_scoped_concurrency else usage
    if limit is not None and guard.get(backend, 0) >= limit:
        return None
    if index >= exec_count and family in execution_families | audit_families:
        return None
    next_usage = dict(usage)
    next_usage[backend] = next_usage.get(backend, 0) + 1
    if wave_scoped_concurrency and index == exec_count:
        next_wave = {backend: 1}
    else:
        next_wave = dict(wave_usage)
        next_wave[backend] = next_wave.get(backend, 0) + 1
    if index < exec_count:
        execution_families = execution_families | {family}
    else:
        audit_families = audit_families | {family}
    return (index + 1, selected + (candidate,), used_profiles | {candidate["profile_id"]},
            execution_families, audit_families, next_usage, next_wave)


def _group_rep_key(selected, exec_count, cost_balance_mode="weighted_then_cost",
                   rec_bonus=0):
    bonus = preferred_model_bonus({str(index): row for index, row in enumerate(selected)})
    cost = round(sum(row["credit_multiplier"] for row in selected), 6)
    families = len({row["origin_family"] for row in selected[:exec_count]})
    gen_score = sum(int(row.get("generation_rank", 1)) for row in selected)
    ids = tuple(_profile_id(row) for row in selected)
    if cost_balance_mode == "free_first_weighted":
        paid_exec = sum(1 for row in selected[:exec_count] if row["credit_multiplier"] > 0)
        exec_cost = round(sum(row["credit_multiplier"] for row in selected[:exec_count]), 6)
        return (paid_exec, exec_cost, -families, -bonus[0], -bonus[1], cost, -rec_bonus, -gen_score, ids)
    if cost_balance_mode == "cost_first":
        return (cost, -families, -bonus[0], -bonus[1], -rec_bonus, -gen_score, ids)
    return (-families, -bonus[0], -bonus[1], cost, -rec_bonus, -gen_score, ids)


def _group_signature(selected):
    return tuple((row["backend_pool_id"], _tier(row)) for row in selected)


def _pick_best_ranked(selected_groups, exec_roles, prefer_higher_capability, weights,
                      prior, prior_audit, credit_weighted_pressure, quota_low_pools,
                      cost_balance_mode="weighted_then_cost", audit_purpose=None,
                      audit_roles=(), audit_role_requirements=None):
    best = best_score = best_ids = None
    for selected in selected_groups:
        usage = _pressure_usage(selected, credit_weighted_pressure,
                                cost_balance_mode=cost_balance_mode)
        score = _ranking(selected, exec_roles, usage, prefer_higher_capability, weights, prior,
                         prior_audit, credit_weighted_pressure, quota_low_pools,
                         cost_balance_mode=cost_balance_mode, audit_purpose=audit_purpose,
                         audit_roles=audit_roles,
                         audit_role_requirements=audit_role_requirements)
        ids = tuple(_profile_id(candidate) for candidate in selected)
        if best_score is None or score > best_score or (score == best_score and ids < best_ids):
            best, best_score, best_ids = selected, score, ids
    return best


def _search(options, exec_roles, cap, pool_caps=None, first_only=False,
            prefer_higher_capability=True, weights=None, prior=None,
            wave_scoped_concurrency=False, credit_weighted_pressure=False, prior_audit=None,
            quota_low_pools=frozenset(), cost_balance_mode="weighted_then_cost",
            audit_purpose=None, audit_roles=(), audit_role_requirements=None):
    stack = [(0, (), frozenset(), frozenset(), frozenset(), {}, {})]
    groups = {}
    best = best_score = best_ids = None
    while stack:
        state = stack.pop()
        index, selected = state[0], state[1]
        if index == len(options):
            if first_only:
                return selected
            if prefer_higher_capability and cost_balance_mode == "weighted_then_cost":
                signature = _group_signature(selected)
                rec_bonus = _audit_rec_bonus(
                    selected[len(exec_roles):], audit_roles=audit_roles,
                    audit_role_requirements=audit_role_requirements,
                    audit_purpose=audit_purpose)
                key = _group_rep_key(
                    selected, len(exec_roles), cost_balance_mode, rec_bonus=rec_bonus)
                previous = groups.get(signature)
                if previous is None or key < previous[0]:
                    groups[signature] = (key, selected)
                continue
            usage = _pressure_usage(selected, credit_weighted_pressure,
                                    cost_balance_mode=cost_balance_mode)
            score = _ranking(selected, exec_roles, usage, prefer_higher_capability, weights, prior,
                             prior_audit, credit_weighted_pressure, quota_low_pools,
                             cost_balance_mode=cost_balance_mode, audit_purpose=audit_purpose,
                             audit_roles=audit_roles,
                             audit_role_requirements=audit_role_requirements)
            ids = tuple(_profile_id(candidate) for candidate in selected)
            if best_score is None or score > best_score or (score == best_score and ids < best_ids):
                best, best_score, best_ids = selected, score, ids
            continue
        for candidate in options[index]:
            next_state = _extend_state(state, candidate, len(exec_roles), cap, pool_caps,
                                       wave_scoped_concurrency)
            if next_state is not None:
                stack.append(next_state)
    if prefer_higher_capability and cost_balance_mode == "weighted_then_cost":
        return _pick_best_ranked(
            [selected for _key, selected in groups.values()],
            exec_roles, prefer_higher_capability, weights, prior, prior_audit,
            credit_weighted_pressure, quota_low_pools,
            cost_balance_mode=cost_balance_mode, audit_purpose=audit_purpose,
            audit_roles=audit_roles, audit_role_requirements=audit_role_requirements)
    return best
