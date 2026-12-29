"""Coverage role filtering and minimum probe planning."""

import itertools
from collections.abc import Mapping

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.allocator.capability_discovery_allocator import AUDIT_RANK, ROLE_RANK, execution_rank
from synodx.orchestration.dispatch.seat_selection_diagnostics import SeatProbeDeps, _P1_EXHAUSTIVE_LIMIT, _advisory_roles_needed, _pool_pressure_key, _probe_candidate_order, _require_deps
from synodx.orchestration.dispatch.seat_probe_simulation import _allocation_satisfies_request, _collapse_probe_classes, _greedy_pruned_keys, _is_pure_advisory_request, _minimal_probe_subset, _priority1_candidates, _priority1_order, _simulate_allocation, _simulate_ok
from synodx.orchestration.dispatch.seat_probe_cooldown import (
    _claim_half_open_probe_with_broken,
    _filter_hard_fault_and_quarantined_eligible,
    claim_p1_quota_half_open_if_needed,
)
from synodx.orchestration.dispatch.seat_free_first_probe import _circuit_broken_free_keys, _circuit_eval_candidates, _entry_is_broken_work, _free_first_probe_subset, _free_first_work_mode, _free_seat_count, _item_is_broken_work, _simulation_selects_free

_EXEC_ROLE_RANK = ROLE_RANK

def _coverage_audit_roles(ctx, *, include_advisory: bool = True) -> list[str]:
    roles = [role for role in (ctx.get('audit_roles') or ()) if isinstance(role, str)]
    if include_advisory and _advisory_roles_needed(ctx):
        count = ctx.get('advisory_seat_count') or 0
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            roles.extend(f'{cda.ADVISORY_ROLE_PREFIX}{index}'
                         for index in range(1, count + 1))
    return roles


def _item_matches_audit_role(item, role, ctx) -> bool:
    floor_map = (ctx.get('selection') or {}).get('audit_role_min_rank') or {}
    floor = floor_map.get(role, 1)
    if not isinstance(floor, int) or isinstance(floor, bool):
        floor = 1
    if AUDIT_RANK.get(item.get('tier'), 0) < floor:
        return False
    requirement = cda._role_audit_requirement(
        role, ctx.get('audit_role_requirements'),
        ctx.get('required_tool_access', 'any'),
        ctx.get('advisory_required_tool_access', 'any'),
        ctx.get('require_sensitive_read_isolation', False),
        ctx.get('audit_purpose'))
    candidate = {
        'tool_access': ('readonly_repo' if item.get('declared_tool_access') == 'readonly_repo'
                        else 'none'),
        'sensitive_read_isolation': ('enforced' if item.get('declared_sri') == 'enforced'
                                     else 'unverified_host_user'),
        'excluded_roles': list(item.get('excluded_roles') or ()),
    }
    return cda.is_audit_candidate_eligible(
        candidate, **cda._eligibility_kwargs(requirement))[0]


def _coverage_item_allowed(item, ctx, *, include_advisory: bool = True) -> bool:
    kind = item.get('kind')
    if kind == 'exec':
        roles = tuple(ctx.get('exec_roles') or ())
        if not roles:
            return False
        min_rank = min(_EXEC_ROLE_RANK.get(role, 1) for role in roles)
        return execution_rank(item.get('tier')) >= min_rank
    if kind == 'audit':
        roles = _coverage_audit_roles(ctx, include_advisory=include_advisory)
        if not roles:
            return False
        return any(_item_matches_audit_role(item, role, ctx) for role in roles)
    return False


def _priority1_missing_keys(ctx, valid_rows, valid_keys, eligible, *, deps: SeatProbeDeps | None = None) -> list:
    """Minimum number of new probes that turns the current gap into a feasible topology."""
    return _priority1_missing_keys_with_reasons(
        ctx, valid_rows, valid_keys, eligible, None, deps=deps)


def _advisory_assignment_count(allocation) -> int:
    if not isinstance(allocation, Mapping):
        return 0
    advisory = allocation.get('advisory_assignments')
    return len(advisory) if isinstance(advisory, list) else 0


def _advisory_gap_target(ctx, base_alloc, full_alloc) -> int:
    """Required advisory count when enabled advisory seats gain coverage from probing."""
    if ctx.get('advisory_seats_enabled') is not True:
        return 0
    count = ctx.get('advisory_seat_count')
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        return 0
    base_adv = _advisory_assignment_count(base_alloc)
    full_adv = _advisory_assignment_count(full_alloc)
    return min(count, full_adv) if full_adv > base_adv else 0


def _sim_satisfies(candidates, ctx, *, target_advisory: int, deps: SeatProbeDeps) -> bool:
    alloc = _simulate_allocation(candidates, ctx, deps=deps)
    if not _allocation_satisfies_request(alloc, ctx):
        return False
    if target_advisory > 0 and _advisory_assignment_count(alloc) < target_advisory:
        return False
    return True


def _minimal_advisory_keys(base, ordered, ctx, *, target_advisory: int, deps: SeatProbeDeps) -> list | None:
    chosen: list = []
    pool = list(base)
    for key, candidate in ordered:
        pool.append(candidate)
        chosen.append(key)
        if _sim_satisfies(pool, ctx, target_advisory=target_advisory, deps=deps):
            kept = list(chosen)
            for idx in range(len(kept) - 1, -1, -1):
                trial = kept[:idx] + kept[idx + 1:]
                trial_set = set(trial)
                trial_cands = list(base) + [c for k, c in ordered if k in trial_set]
                if _sim_satisfies(trial_cands, ctx, target_advisory=target_advisory, deps=deps):
                    kept = trial
            return kept
    return None


def _priority1_missing_keys_with_reasons(
        ctx, valid_rows, valid_keys, eligible, reasons=None,
        *, deps: SeatProbeDeps | None = None) -> list:
    d = _require_deps(deps)
    base, missing = _priority1_candidates(
        ctx, valid_rows, valid_keys, eligible, deps=d)
    broken = _circuit_broken_free_keys(
        ctx, [candidate for _key, candidate in missing], deps=d)
    missing = [row for row in missing
               if not _entry_is_broken_work(row, ctx, broken)]
    full_alloc = (_simulate_allocation(
        base + [row[1] for row in missing], ctx, deps=d) if missing else None)
    if not missing or not _allocation_satisfies_request(full_alloc, ctx):
        return []
    base_alloc = _simulate_allocation(base, ctx, deps=d)
    target_adv = _advisory_gap_target(ctx, base_alloc, full_alloc)
    if bool(ctx.get('eager_background_probe', True)) and _free_first_work_mode(ctx):
        ff_missing, ff_full_alloc = missing, full_alloc
        if (not ctx.get('refresh_stale') and isinstance(reasons, Mapping)
                and _simulate_ok(base, ctx, deps=d) and target_adv == 0):
            ff_missing = [row for row in missing
                          if reasons.get(row[0]) != 'stale']
            ff_full_alloc = (_simulate_allocation(
                base + [row[1] for row in ff_missing], ctx, deps=d)
                if ff_missing else None)
        if ff_missing:
            audit_only = not bool(ctx.get('exec_roles'))
            if audit_only:
                pure_adv = _is_pure_advisory_request(ctx)
                base_free = (_free_seat_count(base_alloc, audit_only=not pure_adv,
                                              advisory_only=pure_adv)
                             if _allocation_satisfies_request(base_alloc, ctx) else 0)
                target_free = _free_seat_count(
                    ff_full_alloc, audit_only=not pure_adv, advisory_only=pure_adv)
                if target_free > base_free:
                    free_keys = _free_first_probe_subset(
                        base, _priority1_order(ctx, eligible, ff_missing), ctx,
                        min_free=target_free, deps=d)
                    if free_keys is not None:
                        return free_keys
            else:
                if _simulation_selects_free(base, ctx, deps=d) and target_adv == 0:
                    return []
                free_keys = _free_first_probe_subset(
                    base, _priority1_order(ctx, eligible, ff_missing), ctx, deps=d)
                if free_keys is not None:
                    return free_keys
    if _sim_satisfies(base, ctx, target_advisory=target_adv, deps=d):
        return []
    ordered = _priority1_order(ctx, eligible, missing)
    for key, candidate in ordered:
        if _sim_satisfies(base + [candidate], ctx, target_advisory=target_adv, deps=d):
            return [key]
    if target_adv > 0:
        adv_keys = _minimal_advisory_keys(
            base, ordered, ctx, target_advisory=target_adv, deps=d)
        if adv_keys is not None:
            return adv_keys
    reduced = _collapse_probe_classes(ordered, ctx)
    if not _simulate_ok(base + [row[1] for row in reduced], ctx, deps=d):
        reduced = ordered
    if len(reduced) <= _P1_EXHAUSTIVE_LIMIT:
        minimal = _minimal_probe_subset(base, reduced, ctx, deps=d)
        if minimal is not None:
            return minimal
        return _greedy_pruned_keys(base, reduced, ctx, deps=d)
    for subset in itertools.combinations(reduced, 2):
        if _simulate_ok(base + [row[1] for row in subset], ctx, deps=d):
            return [key for key, _ in subset]
    return _greedy_pruned_keys(base, reduced, ctx, deps=d)


def _plan_eager_background_probes(
        ctx, valid_keys, eligible, reasons, planned, planned_keys, categories,
        d: SeatProbeDeps) -> set:
    state = ctx['budget_state']
    broken = _circuit_broken_free_keys(
        ctx, _circuit_eval_candidates(ctx, eligible, deps=d), deps=d)
    wanted_by_pool = {}
    for item in ctx['wanted_map'].values():
        wanted_by_pool.setdefault(item['pool'], []).append(item)
    eligible_by_pool = {}
    for key, item in eligible.items():
        if key not in planned_keys:
            eligible_by_pool.setdefault(item['pool'], []).append((key, item))
    covered = {key[0] for key in valid_keys} | {key[0] for key in planned_keys}
    zero_pools = [pool for pool in ctx['enabled_pools']
                  if pool in ctx['catalog_pools'] and pool not in covered
                  and eligible_by_pool.get(pool)]
    zero_pools.sort(key=lambda pool: _pool_pressure_key(
        pool, wanted_by_pool.get(pool, []), ctx['selection'],
        ctx['prior_exec'], ctx['prior_audit']))
    for pool in zero_pools:
        if state.get('remaining') is not None and state['remaining'] <= 0:
            break
        candidates = sorted(
            [pair for pair in eligible_by_pool.get(pool, [])
             if not _item_is_broken_work(pair[0], pair[1], broken)],
            key=lambda pair: _probe_candidate_order(pair[1]))
        if not candidates:
            continue
        key, item = candidates[0]
        planned.append(d.planned_probe_item_fn(
            item, reasons.get(key), now_ts=ctx['now_ts'],
            explicit_now_ts=ctx.get('explicit_now_ts', False)))
        planned_keys.add(key)
        categories[key] = 'p23'
        state['p23_used'] += 1
        if state.get('remaining') is not None:
            state['remaining'] = max(0, state['remaining'] - 1)
    if state.get('remaining') is None or state.get('remaining') > 0:
        preferred = [(key, item) for key, item in eligible.items()
                     if key not in planned_keys
                     and item.get('preferred_rank') is not None
                     and not _item_is_broken_work(key, item, broken)]
        preferred.sort(key=lambda pair: (
            _pool_pressure_key(pair[1]['pool'], wanted_by_pool.get(pair[1]['pool'], []),
                               ctx['selection'], ctx['prior_exec'], ctx['prior_audit']),
            _probe_candidate_order(pair[1])))
        for key, item in preferred:
            if state.get('remaining') is not None and state['remaining'] <= 0:
                break
            if key in planned_keys:
                continue
            planned.append(d.planned_probe_item_fn(
                item, reasons.get(key), now_ts=ctx['now_ts'],
                explicit_now_ts=ctx.get('explicit_now_ts', False)))
            planned_keys.add(key)
            categories[key] = 'p23'
            state['p23_used'] += 1
            if state.get('remaining') is not None:
                state['remaining'] = max(0, state['remaining'] - 1)
    return {k for k in eligible if k not in planned_keys
            and not _item_is_broken_work(k, eligible[k], broken)}


def _append_half_open_probe(
        ctx, eligible, planned, planned_keys, categories, reasons, d) -> bool:
    broken = _circuit_broken_free_keys(
        ctx, _circuit_eval_candidates(ctx, eligible, deps=d), deps=d)
    half_open = _claim_half_open_probe_with_broken(
        ctx, eligible, planned_keys, reasons, broken, deps=d)
    if half_open is None:
        return False
    key, item, reason, claim_entry = half_open
    state = ctx['budget_state']
    ctx.setdefault('half_open_claims', []).append(claim_entry)
    state['half_open_used'] = int(state.get('half_open_used', 0)) + 1
    planned.append(d.planned_probe_item_fn(
        item, reason or reasons.get(key), now_ts=ctx['now_ts'],
        explicit_now_ts=ctx.get('explicit_now_ts', False)))
    planned_keys.add(key)
    categories[key] = 'half_open'
    state['p23_used'] = int(state.get('p23_used', 0)) + 1
    if state.get('remaining') is not None:
        state['remaining'] = max(0, state['remaining'] - 1)
    return True


def _plan_coverage_probes(ctx, valid_rows, valid_keys, eligible, reasons, *, deps: SeatProbeDeps | None = None):
    d = _require_deps(deps)
    state = ctx['budget_state']
    planned, planned_keys, categories = [], set(), {}
    if ctx['budget_zero']:
        return planned, set(eligible), planned_keys, categories
    eligible = _filter_hard_fault_and_quarantined_eligible(ctx, eligible, deps=d)
    p1_keys = _priority1_missing_keys_with_reasons(
        ctx, valid_rows, valid_keys, eligible, reasons=reasons, deps=d)
    for key in sorted(p1_keys):
        if key in planned_keys or key not in eligible:
            continue
        item = eligible[key]
        if not claim_p1_quota_half_open_if_needed(ctx, key, item, reasons, deps=d):
            continue
        planned.append(d.planned_probe_item_fn(
            item, reasons.get(key), now_ts=ctx['now_ts'],
            explicit_now_ts=ctx.get('explicit_now_ts', False)))
        planned_keys.add(key)
        categories[key] = 'p1'
        if reasons.get(key) == 'stale':
            state['half_open_used'] = int(state.get('half_open_used', 0)) + 1
    state['p1_used'] += len(planned_keys)
    if state.get('remaining') is not None:
        state['remaining'] = max(0, state['remaining'] - len(planned_keys))
    if not bool(ctx.get('eager_background_probe', True)):
        _append_half_open_probe(
            ctx, eligible, planned, planned_keys, categories, reasons, d)
        return planned, set(eligible) - planned_keys, planned_keys, categories
    bg_eligible = (
        eligible if ctx.get('advisory_seats_enabled') is True
        else {k: v for k, v in eligible.items()
              if _coverage_item_allowed(v, ctx, include_advisory=False)})
    if ctx.get('refresh_stale') is True:
        deferred = _plan_eager_background_probes(
            ctx, valid_keys, bg_eligible, reasons, planned, planned_keys, categories, d)
        return planned, deferred, planned_keys, categories
    _append_half_open_probe(
        ctx, eligible, planned, planned_keys, categories, reasons, d)
    eager_eligible = {
        key: item for key, item in bg_eligible.items()
        if reasons.get(key) != 'stale'
    }
    deferred = _plan_eager_background_probes(
        ctx, valid_keys, eager_eligible, reasons, planned, planned_keys, categories, d)
    return planned, deferred, planned_keys, categories
