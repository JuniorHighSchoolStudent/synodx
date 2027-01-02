"""Free-first probe ordering, circuit-broken filtering and subset selection."""

import itertools
from collections.abc import Mapping

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.routing.cost_routing_policy import valid_credit_cost
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.policy.routing.user_selection_policy import evaluate_free_trial_circuit, normalize_cascade_routing_policy
from synodx.orchestration.dispatch.seat_selection_diagnostics import SeatProbeDeps, _AUDIT_PERMISSION, _P1_EXHAUSTIVE_LIMIT, _READONLY, _WRITE, _require_deps
from synodx.orchestration.dispatch.seat_probe_simulation import _allocation_satisfies_request, _collapse_probe_classes, _is_pure_advisory_request, _sim_candidate, _simulate_allocation

def _free_first_work_mode(ctx) -> bool:
    """Free-first probe priority for package work and pure non-package audit modes."""
    selection = ctx.get('selection')
    if not isinstance(selection, Mapping):
        return False
    mode = selection.get('cost_balance_mode')
    if ctx.get('package_mode'):
        return mode == 'free_first_weighted' and ctx.get('purpose') == 'work'
    if not bool(ctx.get('exec_roles')):
        return mode in ('free_first_weighted', 'cost_first')
    return False


def _circuit_broken_free_keys(ctx, candidates, *, deps: SeatProbeDeps | None = None) -> set[tuple[str, str]]:
    """Return zero-cost work pairs whose free-trial circuit is currently open."""
    d = _require_deps(deps)
    if not _free_first_work_mode(ctx):
        return set()
    package = ctx.get('package') if isinstance(ctx.get('package'), Mapping) else {}
    trait = ctx.get('task_trait') or package.get('task_trait')
    if not isinstance(trait, str) or not trait.strip():
        return set()
    raw_policy = ctx.get('cascade_routing_policy', package.get('cascade_routing_policy'))
    if raw_policy is None:
        selection = ctx.get('selection')
        if isinstance(selection, Mapping):
            raw_policy = selection.get('cascade_routing_policy')
    policy = normalize_cascade_routing_policy(raw_policy)
    if policy['circuit_breaker_enabled'] is not True:
        return set()
    recent_records = ctx.get('recent_records', package.get('recent_records', ()))
    project_id = ctx.get('project_id', package.get('project_id'))
    expected_fps = ctx.get('expected_fps')
    broken, seen = set(), set()
    for entry in candidates or ():
        if (isinstance(entry, tuple) and len(entry) == 2
                and isinstance(entry[1], Mapping)):
            candidate = entry[1]
        else:
            candidate = entry
        if not isinstance(candidate, Mapping):
            continue
        if (candidate.get('permission_set_id') == _AUDIT_PERMISSION
                or candidate.get('evidence_tier') == _READONLY):
            continue
        cost = candidate.get('credit_multiplier')
        if not valid_credit_cost(cost) or cost != 0:
            continue
        pool = candidate.get('backend_pool_id')
        model = candidate.get('model_id') or candidate.get('exact_model_id')
        if not (isinstance(pool, str) and pool.strip()
                and isinstance(model, str) and model.strip()):
            continue
        key = (pool.strip(), model.strip())
        if key in seen:
            continue
        seen.add(key)
        _p, _diag, samples = cda._candidate_trait_stats(
            candidate, recent_records, project_id, ctx.get('prior'),
            task_trait=trait)
        ev_tier = candidate.get('evidence_tier') or _WRITE
        fingerprint = d.extract_fingerprint_str_fn(expected_fps, (key[0], key[1], ev_tier))
        if fingerprint is None and ev_tier != _WRITE:
            fingerprint = d.extract_fingerprint_str_fn(expected_fps, (key[0], key[1], _WRITE))
        circuit = evaluate_free_trial_circuit(
            samples, policy=policy, now_ts=ctx.get('now_ts'),
            current_fingerprint=fingerprint)
        if circuit['skip_free_trial'] is True:
            broken.add(key)
    return broken


def _circuit_eval_candidates(ctx, items, *, deps: SeatProbeDeps | None = None) -> list[dict]:
    """Build lightweight exec identity dicts for circuit evaluation without _sim_candidate."""
    d = _require_deps(deps)
    seq = items.values() if isinstance(items, Mapping) else (items or ())
    quota_ev = ctx.get('quota_evidence') or {}
    multipliers = ctx.get('multipliers') or {}
    prior = ctx.get('prior')
    out = []
    for item in seq:
        if not isinstance(item, Mapping) or item.get('kind') != 'exec':
            continue
        quota = quota_ev.get((item['pool'], item['model']))
        effective = dict(quota) if isinstance(quota, Mapping) else {}
        cost, _source = d.resolve_cost_fn(effective, multipliers, item, prior=prior)
        out.append({
            'profile_id': encode_model_key(item['pool'], item['model']),
            'backend_pool_id': item['pool'],
            'model_id': item['model'],
            'exact_model_id': item['model'],
            'evidence_tier': item.get('evidence_tier') or _WRITE,
            'credit_multiplier': cost,
        })
    return out


def _wanted_sim_candidates(ctx, items, valid_rows=None, *, deps: SeatProbeDeps | None = None) -> list:
    d = _require_deps(deps)
    candidates = []
    for key, item in (items or {}).items():
        if not isinstance(item, Mapping) or item.get('kind') != 'exec':
            continue
        valid_row = valid_rows.get(key) if isinstance(valid_rows, Mapping) else None
        candidate = _sim_candidate(item, ctx, valid_row, deps=d)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def _eligible_sim_candidates(ctx, eligible, *, deps: SeatProbeDeps | None = None):
    d = _require_deps(deps)
    return _wanted_sim_candidates(ctx, eligible, deps=d)


def _append_circuit_broken_skips(ctx, wanted_map, skipped, valid_rows=None, *, deps: SeatProbeDeps | None = None):
    d = _require_deps(deps)
    broken = _circuit_broken_free_keys(
        ctx, _circuit_eval_candidates(ctx, wanted_map, deps=d), deps=d)
    if not broken:
        return
    seen = set()
    for key, item in wanted_map.items():
        if not _item_is_broken_work(key, item, broken):
            continue
        pair = (item.get('pool'), item.get('model'))
        if pair in seen:
            continue
        seen.add(pair)
        skipped.setdefault('probe_or_evidence', []).append({
            'pool': item['pool'], 'model': item['model'],
            'reason': 'free_trial_circuit_open',
        })


def _item_is_broken_work(key, item, broken) -> bool:
    if not isinstance(item, Mapping) or item.get('kind') != 'exec':
        return False
    return (item.get('pool'), item.get('model')) in broken


def _entry_is_broken_work(entry, ctx, broken) -> bool:
    key, candidate = entry
    wanted = ctx.get('wanted_map') if isinstance(ctx.get('wanted_map'), Mapping) else {}
    item = wanted.get(key)
    if item is not None:
        if item.get('kind') != 'exec':
            return False
    elif candidate.get('permission_set_id') == _AUDIT_PERMISSION:
        return False
    pool = candidate.get('backend_pool_id')
    model = candidate.get('model_id') or candidate.get('exact_model_id')
    return (pool, model) in broken


def _free_seat_count(allocation, *, audit_only=False, advisory_only=False) -> int:
    """Count selected exec, formal audit, or advisory seats with zero credit multiplier."""
    if advisory_only:
        rows = (allocation.get('advisory_assignments')
                if isinstance(allocation, Mapping) else None)
        if not isinstance(rows, list) or not rows:
            return 0
        return sum(
            1 for row in rows
            if isinstance(row, Mapping)
            and valid_credit_cost(row.get('credit_multiplier'))
            and row.get('credit_multiplier') == 0)
    key = 'audit_assignments' if audit_only else 'exec_assignments'
    assignments = (allocation.get(key)
                   if isinstance(allocation, Mapping) else None)
    if not isinstance(assignments, Mapping) or not assignments:
        return 0
    return sum(
        1 for row in assignments.values()
        if isinstance(row, Mapping)
        and valid_credit_cost(row.get('credit_multiplier'))
        and row.get('credit_multiplier') == 0)


def _selected_work_is_free(allocation, *, audit_only=False, advisory_only=False,
                           min_free=None) -> bool:
    """True when the allocator selects zero-multiplier exec/audit/advisory seats."""
    if advisory_only:
        rows = (allocation.get('advisory_assignments')
                if isinstance(allocation, Mapping) else None)
        if not isinstance(rows, list) or not rows:
            return False
        needed = 1 if min_free is None else min_free
        return _free_seat_count(allocation, advisory_only=True) >= needed
    key = 'audit_assignments' if audit_only else 'exec_assignments'
    assignments = (allocation.get(key)
                   if isinstance(allocation, Mapping) else None)
    if not isinstance(assignments, Mapping) or not assignments:
        return False
    if audit_only:
        needed = 1 if min_free is None else min_free
        return _free_seat_count(allocation, audit_only=True) >= needed
    return _free_seat_count(allocation, audit_only=False) == len(assignments)


def _simulation_selects_free(candidates, ctx, *, min_free=None, deps: SeatProbeDeps | None = None) -> bool:
    d = _require_deps(deps)
    allocation = _simulate_allocation(candidates, ctx, deps=d)
    if not _allocation_satisfies_request(allocation, ctx):
        return False
    pure_adv = _is_pure_advisory_request(ctx)
    return _selected_work_is_free(
        allocation,
        audit_only=(not bool(ctx.get('exec_roles')) and not pure_adv),
        advisory_only=pure_adv, min_free=min_free)


def _is_free_work_entry(entry, ctx, broken_keys=None, *, deps: SeatProbeDeps | None = None) -> bool:
    d = _require_deps(deps)
    key, candidate = entry
    item = ctx['wanted_map'].get(key)
    audit_only = not bool(ctx.get('exec_roles'))
    expected_kind = 'audit' if audit_only else 'exec'
    if not (item is not None and item.get('kind') == expected_kind
            and valid_credit_cost(candidate.get('credit_multiplier'))
            and candidate['credit_multiplier'] == 0):
        return False
    if broken_keys is None:
        broken_keys = _circuit_broken_free_keys(ctx, [candidate], deps=d)
    pool = candidate.get('backend_pool_id')
    model = candidate.get('model_id') or candidate.get('exact_model_id')
    return (pool, model) not in broken_keys


def _free_first_probe_order(ordered, ctx, broken_keys=None, *, deps: SeatProbeDeps | None = None) -> list:
    """Place resolved zero-cost work probes first, keeping pressure order."""
    d = _require_deps(deps)
    if broken_keys is None:
        broken_keys = _circuit_broken_free_keys(
            ctx, [candidate for _key, candidate in ordered], deps=d)
    return sorted(ordered,
                  key=lambda entry: 0 if _is_free_work_entry(
                      entry, ctx, broken_keys, deps=d) else 1)


def _minimal_free_subset(base, pool, free_keys, ctx, max_size, *, min_free=None, deps: SeatProbeDeps | None = None) -> list | None:
    """Smallest preference-ordered probe subset that yields a free work/audit seat."""
    d = _require_deps(deps)
    for size in range(1, min(len(pool), max_size) + 1):
        for subset in itertools.combinations(pool, size):
            if not any(key in free_keys for key, _ in subset):
                continue
            if _simulation_selects_free(
                    base + [row[1] for row in subset], ctx, min_free=min_free,
                    deps=d):
                return [key for key, _ in subset]
    return None


def _free_first_probe_subset(base, ordered, ctx, *, min_free=None, deps: SeatProbeDeps | None = None) -> list | None:
    """Zero-cost work/audit probe combination selected by the shared allocator."""
    d = _require_deps(deps)
    broken = _circuit_broken_free_keys(
        ctx, [candidate for _key, candidate in ordered], deps=d)
    ordered = [entry for entry in ordered
               if not _entry_is_broken_work(entry, ctx, broken)]
    if not ordered:
        return None
    remaining = ctx['budget_state'].get('remaining')
    max_size = len(ordered)
    if isinstance(remaining, int) and not isinstance(remaining, bool):
        max_size = min(max_size, max(0, remaining))
    if max_size <= 0:
        return None
    pool = _free_first_probe_order(ordered, ctx, broken, deps=d)
    free_entries = [entry for entry in pool
                    if _is_free_work_entry(entry, ctx, broken, deps=d)]
    if not free_entries:
        return None
    if len(pool) > _P1_EXHAUSTIVE_LIMIT:
        pool = _collapse_probe_classes(pool, ctx)
        free_entries = [entry for entry in pool
                        if _is_free_work_entry(entry, ctx, broken, deps=d)]
        if not free_entries:
            return None
    free_keys = {key for key, _ in free_entries}
    if len(pool) <= _P1_EXHAUSTIVE_LIMIT:
        return _minimal_free_subset(
            base, pool, free_keys, ctx, max_size, min_free=min_free, deps=d)
    for key, candidate in free_entries:
        if _simulation_selects_free(base + [candidate], ctx, min_free=min_free, deps=d):
            return [key]
    if max_size < 2:
        return None
    for key, candidate in free_entries:
        for other_key, other in pool:
            if other_key == key:
                continue
            if _simulation_selects_free(
                    base + [candidate, other], ctx, min_free=min_free, deps=d):
                return [key, other_key]
    return None
