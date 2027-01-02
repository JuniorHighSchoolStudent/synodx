"""Allocation and probe-set simulation over candidate rows."""

import itertools
from collections.abc import Mapping

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError
from synodx.policy.config.model_selection_config_helper import _model_id as _binding_model_id, _profile_key as _binding_profile_key, _role_binding_matches, parse_role_binding_target
from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.routing.cost_routing_policy import valid_credit_cost
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.orchestration.dispatch.seat_selection_diagnostics import SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT, _DEFAULT_DEGRADED_FALLBACK_TIERS, _P1_ALLOCATOR_KEYS, _advisory_roles_needed, _apply_audit_occupancy, _invoke_allocator, _normalize_degraded_fallback_tiers, _pool_pressure_key, _probe_candidate_order, _require_deps, SeatProbeDeps

def _normalize_budget_state(probe_budget, state):
    if probe_budget is not None and (
            isinstance(probe_budget, bool) or not isinstance(probe_budget, int)
            or probe_budget < 0):
        raise ValueError('probe_budget_invalid')
    budget_state = state if isinstance(state, dict) else {}
    for key in ('probed_keys', 'failed_pools'):
        current = budget_state.get(key)
        if not isinstance(current, set):
            budget_state[key] = set(current) if isinstance(
                current, (list, tuple, frozenset)) else set()
    for key in ('p1_used', 'p23_used', 'half_open_used'):
        current = budget_state.get(key, 0)
        if isinstance(current, bool) or not isinstance(current, int) or current < 0:
            current = 0
        budget_state[key] = current
    if 'remaining' not in budget_state:
        budget_state['remaining'] = probe_budget
    else:
        current = budget_state['remaining']
        if current is not None and (
                isinstance(current, bool) or not isinstance(current, int) or current < 0):
            budget_state['remaining'] = probe_budget
    if probe_budget == 0:
        budget_state['remaining'] = 0
    return budget_state


def _probe_budget_summary(state) -> dict:
    return {
        'remaining': state.get('remaining'),
        'p1_used': state.get('p1_used', 0),
        'p23_used': state.get('p23_used', 0),
        'half_open_used': state.get('half_open_used', 0),
        'probed_count': len(state.get('probed_keys') or ()),
        'failed_pools': sorted(
            pool for pool in (state.get('failed_pools') or ()) if isinstance(pool, str)),
    }


def _enabled_positive_weight_pools(selection, raw_profiles) -> list:
    gate_policy = selection.get('pool_gate_policy') or {}
    weights = selection.get('pool_usage_weights') or {}
    disabled = set(selection.get('disabled_pools') or ())
    pools = {profile.get('backend_pool_id') for profile in raw_profiles}
    pools.update(key for key in weights if isinstance(key, str))
    pools.update(key for key in (gate_policy.get('pool_gates') or {}) if isinstance(key, str))
    enabled = []
    for pool in sorted(pool for pool in pools if isinstance(pool, str) and pool.strip()):
        if pool in disabled or not evaluate_pool_gate(pool, gate_policy)['allowed']:
            continue
        weight = weights.get(pool, 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
            continue
        enabled.append(pool)
    return enabled


def _sim_candidate_potential_fields(item) -> dict:
    """Declared capabilities reachable after a successful probe (P1 planning only)."""
    if item.get('has_ask_profile') is not True:
        return {}
    declared_ta = item.get('declared_tool_access')
    declared_sri = item.get('declared_sri')
    return {
        'tool_access': ('readonly_repo' if declared_ta == 'readonly_repo' else 'none'),
        'sensitive_read_isolation': ('enforced' if declared_sri == 'enforced'
                                     else 'unverified_host_user'),
        'execution_style': item.get('execution_style') or 'unspecified',
        'recommended_roles': list(item.get('recommended_roles') or ()),
        'excluded_roles': list(item.get('excluded_roles') or ()),
    }


def _sim_candidate(item, ctx, valid_row=None, *, deps: SeatProbeDeps | None = None):
    d = _require_deps(deps)
    if item.get('capability_config_error'):
        return None
    quota = (ctx['quota_evidence'] or {}).get((item['pool'], item['model']))
    if not isinstance(quota, Mapping) or type(quota.get('quota_exhausted')) is not bool:
        return None
    effective = dict(quota)
    matrix_persisted = quota.get('quota_origin') == 'matrix_persisted'
    if valid_row is None and (matrix_persisted or quota.get('quota_exhausted') is False):
        effective['quota_exhausted'] = False
    elif ctx['hard_quota'].get((item['pool'], item['model'])) is True:
        effective['quota_exhausted'] = True
    if effective.get('quota_exhausted') is not False:
        return None
    cost, source = d.resolve_cost_fn(effective, ctx['multipliers'], item, prior=ctx.get('prior'))
    if cost is None:
        return None
    evidence = valid_row if isinstance(valid_row, Mapping) else {'expires_at': ctx['now_ts'] + 1}
    if type(evidence.get('expires_at')) is not int or evidence['expires_at'] <= ctx['now_ts']:
        evidence = {'expires_at': ctx['now_ts'] + 1}
    candidate = d.candidate_fn(item, evidence, effective, cost, source,
                           expected_fps=ctx.get('expected_fps'))
    if valid_row is None:
        candidate.update(_sim_candidate_potential_fields(item))
    return candidate


def _simulate_allocation(candidates, ctx, *, deps: SeatProbeDeps | None = None):
    """Run the shared allocator on simulated candidates; None means hold."""
    d = _require_deps(deps)
    cap = (SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT if ctx['max_credit_multiplier'] is None
           else ctx['max_credit_multiplier'])
    kwargs = {
        'audit_roles': tuple(ctx['audit_roles']),
        'now_ts': ctx['now_ts'], 'max_credit_multiplier': cap,
        'prior_tainted_families': frozenset(ctx['author_families'] or ()),
        'audit_role_min_rank': ctx['selection']['audit_role_min_rank'],
        'pool_usage_weights': ctx['selection']['pool_usage_weights'] or None,
        'prior_pool_usage': ctx['prior_usage'] or None, 'prior_audit_usage': ctx['prior_audit'],
        'pool_concurrency_limits': ctx['pool_concurrency_limits'],
        'wave_scoped_concurrency': ctx['wave_scoped_concurrency'],
        'pool_gate_policy': ctx['selection']['pool_gate_policy'],
        'prefer_higher_capability': ctx['selection'].get('prefer_higher_capability', True),
        'role_model_bindings': ctx['selection'].get('role_model_bindings') or None,
        'catalog_candidates': ctx['raw_profiles'],
        'family_keep_per_tier': (ctx['evidence_policy'] or {}).get('family_keep_per_tier'),
        'enforce_exec_le_audit': ctx['enforce'], 'quota_low_pools': ctx['quota_low_pools'],
        'cost_balance_mode': ctx['selection'].get('cost_balance_mode', 'weighted_then_cost'),
        'explicit_cost_balance_mode': bool(
            ctx['selection'].get('explicit_cost_balance_mode')),
        'pool_allowed_roles': ctx['selection'].get('pool_allowed_roles') or None,
        'audit_quorum_shortage_strategy': ctx.get('audit_quorum_shortage_strategy', 'strict_hold'),
        'quorum_shortage_min_reviewers': ctx.get('quorum_shortage_min_reviewers', 1),
        'quorum_shortage_min_supervisors': ctx.get('quorum_shortage_min_supervisors', 1),
        'degraded_audit_fallback_tiers': _normalize_degraded_fallback_tiers(
            ctx.get('degraded_audit_fallback_tiers', _DEFAULT_DEGRADED_FALLBACK_TIERS)),
        'advisory_seats_enabled': ctx.get('advisory_seats_enabled', False),
        'advisory_seat_count': ctx.get('advisory_seat_count', 0),
        'shortage_advisory_allowed': ctx.get('shortage_advisory_allowed'),
        'audit_role_requirements': ctx.get('audit_role_requirements'),
        'required_tool_access': ctx.get('required_tool_access', 'any'),
        'advisory_required_tool_access': ctx.get('advisory_required_tool_access', 'any'),
        'require_sensitive_read_isolation': ctx.get('require_sensitive_read_isolation', False),
        'audit_purpose': ctx.get('audit_purpose'),
        'formal_audit_families': ctx.get('formal_audit_families'),
        **{key: ctx['selection'][key] for key in _P1_ALLOCATOR_KEYS
           if key in ctx.get('selection', {})},
        'prior_exec_deficits': ctx.get('prior_exec_deficits'),
        'prior_audit_deficits': ctx.get('prior_audit_deficits'),
    }
    cal_pol = ctx.get('online_calibration_policy')
    if cal_pol is not None:
        kwargs['online_calibration_policy'] = cal_pol
        if isinstance(cal_pol, Mapping) and cal_pol.get('enabled') is True:
            kwargs['recent_records'] = ctx.get('recent_records') or ctx.get('cal_recent_records') or ()
            if ctx.get('cal_task_trait') is not None:
                kwargs['task_trait'] = ctx.get('cal_task_trait')
    effective_candidates = _apply_audit_occupancy(
        candidates, kwargs, tuple(ctx['exec_roles']))
    try:
        if ctx.get('package_mode'):
            package_kwargs = {
                'eligible_exec_roles': ctx['eligible_exec_roles'],
                'min_exec_rank': ctx['min_exec_rank'], 'purpose': ctx['purpose'],
                'recent_records': ctx['recent_records'], 'project_id': ctx['project_id'],
                'failed_attempts': ctx['failed_attempts'], 'public_prior': ctx.get('prior'),
                'free_trial_min_rank': ctx.get('free_trial_min_rank'),
                'task_trait': ctx.get('task_trait'),
                'cascade_routing_policy': ctx.get('cascade_routing_policy'),
                **kwargs,
            }
            return _invoke_allocator(
                d.allocate_package_topology_fn, effective_candidates, package_kwargs)
        return _invoke_allocator(
            d.allocate_diverse_topology_fn, effective_candidates,
            {'exec_roles': tuple(ctx['exec_roles']), **kwargs})
    except AllocationHoldError:
        return None


def _is_pure_advisory_request(ctx) -> bool:
    """True when only advisory seats are requested (no formal exec or audit roles)."""
    if ctx.get('package_mode'):
        return False
    if ctx.get('exec_roles') or ctx.get('audit_roles'):
        return False
    count = ctx.get('advisory_seat_count')
    return (ctx.get('advisory_seats_enabled') is True
            and isinstance(count, int) and not isinstance(count, bool)
            and count >= 1)


def _allocation_satisfies_request(allocation, ctx) -> bool:
    if not isinstance(allocation, Mapping):
        return False
    if _is_pure_advisory_request(ctx):
        advisory = allocation.get('advisory_assignments')
        return (isinstance(advisory, list)
                and len(advisory) >= ctx['advisory_seat_count'])
    return True


def _simulate_ok(candidates, ctx, *, deps: SeatProbeDeps | None = None) -> bool:
    """Coverage simulation must use the same allocator as final assignment."""
    d = _require_deps(deps)
    return _allocation_satisfies_request(_simulate_allocation(candidates, ctx, deps=d), ctx)


def _p1_audit_role_requirements(ctx) -> list[dict]:
    """Union of formal and advisory audit role capability requirements for P1 filtering."""
    roles = list(ctx.get('audit_roles') or ())
    if _advisory_roles_needed(ctx):
        count = ctx.get('advisory_seat_count') or 0
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            roles.extend(f'{cda.ADVISORY_ROLE_PREFIX}{i}' for i in range(1, count + 1))
    return [
        cda._role_audit_requirement(
            role, ctx.get('audit_role_requirements'),
            ctx.get('required_tool_access', 'any'),
            ctx.get('advisory_required_tool_access', 'any'),
            ctx.get('require_sensitive_read_isolation', False),
            ctx.get('audit_purpose'))
        for role in roles]


def _p1_candidate_matches_any_audit_role(candidate, requirements) -> bool:
    if not requirements:
        return True
    return any(
        cda.is_audit_candidate_eligible(
            candidate, **cda._eligibility_kwargs(req))[0]
        for req in requirements)


def _priority1_candidates(ctx, valid_rows, valid_keys, eligible, *, deps: SeatProbeDeps | None = None) -> tuple[list, list]:
    """Simulatable base (already evidenced) and gap (unprobed) candidates."""
    d = _require_deps(deps)
    audit_reqs = _p1_audit_role_requirements(ctx)
    base = []
    for key, item in ctx['wanted_map'].items():
        if key not in valid_keys:
            continue
        candidate = _sim_candidate(item, ctx, valid_rows.get(key), deps=d)
        if candidate is not None:
            base.append(candidate)
    missing = []
    for key in sorted(eligible):
        if key in valid_keys:
            continue
        item = eligible[key]
        candidate = _sim_candidate(item, ctx, None, deps=d)
        if candidate is None:
            continue
        if (item.get('kind') == 'audit'
                and not _p1_candidate_matches_any_audit_role(candidate, audit_reqs)):
            continue
        missing.append((key, candidate))
    return base, missing


def _priority1_order(ctx, eligible, missing) -> list:
    """Gap candidates ordered by pure-audit cost policy, pool pressure and preference."""
    wanted_by_pool = {}
    for item in ctx['wanted_map'].values():
        wanted_by_pool.setdefault(item['pool'], []).append(item)
    pure_audit = not ctx.get('package_mode') and not bool(ctx.get('exec_roles'))
    sel = ctx.get('selection') if isinstance(ctx.get('selection'), Mapping) else {}
    mode = sel.get('cost_balance_mode', 'weighted_then_cost')
    zero_tol = (float(sel.get('cost_tolerance_ratio', 0.05) or 0.0) == 0.0
                and float(sel.get('cost_tolerance_abs', 0.0) or 0.0) == 0.0)

    def preference(entry):
        key, cand = entry[0], entry[1] if len(entry) > 1 and isinstance(entry[1], Mapping) else {}
        item = ctx['wanted_map'].get(key, eligible.get(key))
        if item is None:
            return ((), (), ())
        cost_key: tuple = ()
        if pure_audit:
            raw_cost = cand.get('credit_multiplier')
            has_cost = valid_credit_cost(raw_cost)
            if mode == 'cost_first':
                cost_key = (0, round(float(raw_cost), 6)) if has_cost else (1, 0.0)
            elif mode == 'free_first_weighted':
                bucket = free_first_cost_bucket(raw_cost) if has_cost else 1
                cost_key = (bucket, round(float(raw_cost), 6) if (zero_tol and has_cost) else 0.0)
        return (cost_key, _pool_pressure_key(
            item['pool'], wanted_by_pool.get(item['pool'], []), ctx['selection'],
            ctx['prior_exec'], ctx['prior_audit']), _probe_candidate_order(item))

    return sorted(missing, key=preference)


def _minimal_probe_subset(base, ordered, ctx, *, deps: SeatProbeDeps | None = None):
    """First feasible gap subset at the smallest cardinality, preference-ordered."""
    d = _require_deps(deps)
    for size in range(1, len(ordered) + 1):
        for subset in itertools.combinations(ordered, size):
            if _simulate_ok(base + [row[1] for row in subset], ctx, deps=d):
                return [key for key, _ in subset]
    return None


def _greedy_pruned_keys(base, ordered, ctx, *, deps: SeatProbeDeps | None = None) -> list:
    """Reverse-greedy fallback: drop gap candidates while feasibility holds."""
    d = _require_deps(deps)
    selected = list(ordered)
    for key, _candidate in reversed(ordered):
        trial = [row for row in selected if row[0] != key]
        if len(trial) == len(selected):
            continue
        if _simulate_ok(base + [row[1] for row in trial], ctx, deps=d):
            selected = trial
    return [key for key, _ in selected]


def _matched_binding_roles(candidate, bindings) -> tuple:
    """Roles whose binding target matches the candidate using selection semantics."""
    if not isinstance(bindings, Mapping):
        return ()
    model = _binding_model_id(candidate)
    prof = _binding_profile_key(candidate)
    matched = []
    for role, raw in bindings.items():
        tok = str(raw).strip()
        kind, target = parse_role_binding_target(tok)
        if prof == tok or _role_binding_matches(kind, target, model, prof):
            matched.append(str(role))
    return tuple(sorted(matched))


def _collapse_probe_classes(ordered, ctx) -> list:
    """Deduplicate probes by evidence tier, family, capability and pool, in preference order."""
    adv_count = ((ctx.get('advisory_seat_count') or 0)
                 if _advisory_roles_needed(ctx) else 0)
    max_per_class = max(1, len(ctx['exec_roles']) + len(ctx['audit_roles']) + adv_count)
    bindings = (ctx.get('selection') or {}).get('role_model_bindings')
    used_pools, class_counts, reduced = set(), {}, []
    for key, candidate in ordered:
        if _matched_binding_roles(candidate, bindings):
            reduced.append((key, candidate))
            continue
        cls = (candidate.get('evidence_tier'), candidate.get('origin_family'),
               candidate.get('capability_tier'),
               candidate.get('tool_access'), candidate.get('sensitive_read_isolation'),
               tuple(sorted(candidate.get('recommended_roles') or ())),
               tuple(sorted(candidate.get('excluded_roles') or ())))
        pool_key = (cls, candidate.get('backend_pool_id'))
        if pool_key in used_pools or class_counts.get(cls, 0) >= max_per_class:
            continue
        used_pools.add(pool_key)
        class_counts[cls] = class_counts.get(cls, 0) + 1
        reduced.append((key, candidate))
    return reduced
