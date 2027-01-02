"""Allocator invocation, shortage snapshots and seat result rows."""

from collections.abc import Mapping

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError
from synodx.orchestration.dispatch.seat_selection_context import _evidence_for
from synodx.orchestration.dispatch.seat_selection_diagnostics import SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT, _DEFAULT_DEGRADED_FALLBACK_TIERS, _P1_ALLOCATOR_KEYS, _apply_audit_occupancy, _build_selection_diagnostics, _hold_gaps, _invoke_allocator, _normalize_degraded_fallback_tiers, _package_gap_roles, _seat_row


def _build_shortage_capability_snapshot(allocation, effective_candidates,
                                        base_kwargs, selection, package=None):
    """Expose the exact prepared candidate pool behind a triggered shortage decision."""
    if not isinstance(allocation, Mapping):
        return None
    qsr = allocation.get('quorum_shortage_resolution')
    if not (isinstance(qsr, Mapping) and qsr.get('triggered') is True):
        return None
    if isinstance(package, Mapping):
        failed_profiles = cda._failed_attempt_sets(package.get('failed_attempts'))[1]
        if package.get('purpose') == 'plan':
            plan_row = (allocation.get('audit_assignments') or {}).get('PLAN') or {}
            source_candidates = cda._plan_candidate_rows(
                effective_candidates, plan_row.get('profile_id') or '', failed_profiles)
        else:
            exec_map = allocation.get('exec_assignments') or {}
            exec_row = next(iter(exec_map.values()), {}) if isinstance(exec_map, Mapping) else {}
            source_candidates = cda._combo_candidates(
                effective_candidates, exec_row.get('profile_id') or '', failed_profiles)
    else:
        source_candidates = effective_candidates
    prepared_pool = cda._prepare_pool(
        cda._ensure_generation_ranks(source_candidates),
        base_kwargs.get('now_ts'),
        base_kwargs.get('max_credit_multiplier'),
        cda._stripped_set(base_kwargs.get('denylisted_models') or ()),
        cda._stripped_set(base_kwargs.get('denylisted_profiles') or ()),
        base_kwargs.get('pool_gate_policy'),
        cost_balance_mode=selection.get('cost_balance_mode', 'weighted_then_cost'),
    )
    effective_tainted = sorted(qsr.get('tainted_families') or ())
    is_v2 = qsr.get('schema_version') == 2
    digest_kwargs = ({'audit_role_requirements': qsr.get('audit_role_requirements')}
                     if is_v2 else {})
    if (cda._snapshot_digest(prepared_pool, effective_tainted, **digest_kwargs)
            != qsr.get('capability_snapshot_digest')):
        raise ValueError('shortage_capability_snapshot_digest_mismatch')
    snapshot = {
        'candidates': prepared_pool,
        'tainted_families': effective_tainted,
        'capability_snapshot_digest': qsr.get('capability_snapshot_digest'),
        'allocation_decision_id': qsr.get('allocation_decision_id'),
    }
    if is_v2:
        snapshot['schema_version'] = 2
        snapshot['audit_role_requirements'] = dict(
            qsr.get('audit_role_requirements') or {})
    return snapshot


def _apply_capability_kwargs(base_kwargs, capability_policy):
    if not isinstance(capability_policy, Mapping):
        return
    for key in ('audit_role_requirements', 'required_tool_access',
                'advisory_required_tool_access', 'require_sensitive_read_isolation',
                'audit_purpose', 'formal_audit_families', 'formal_expected_cost',
                'advisory_budget_remaining', 'require_advisory'):
        if key in capability_policy:
            base_kwargs[key] = capability_policy[key]


def _run_allocation_impl(candidates, base_kwargs, *, package, allocate_diverse_fn,
                         allocate_package_fn, capture_ctx):
    """Use the single package allocator for package calls, else the legacy one."""
    if package is None:
        return _invoke_allocator(allocate_diverse_fn, candidates, base_kwargs)
    capture = capture_ctx.get()
    if isinstance(capture, list):
        merged_kwargs = dict(base_kwargs)
        for key in ('recent_records', 'project_id', 'public_prior', 'failed_attempts',
                    'cascade_routing_policy'):
            if key in package and key not in merged_kwargs:
                merged_kwargs[key] = package[key]
        capture.append((list(candidates or ()), merged_kwargs))
    return _invoke_allocator(
        allocate_package_fn, candidates, {**package, **base_kwargs})


def _allocate_seats_impl(candidates, *, exec_roles, audit_roles, author_families, now_ts, selection,
                         evidence_policy, enforce, body, usable, max_credit_multiplier=None, prior_pool_usage=None,
                         prior_audit_usage=None, pool_concurrency_limits=None, wave_scoped_concurrency=True,
                         catalog_candidates=None, quota_low_pools=frozenset(), package=None,
                         audit_quorum_shortage_strategy='strict_hold',
                         quorum_shortage_min_reviewers=1,
                         quorum_shortage_min_supervisors=1,
                         degraded_audit_fallback_tiers=_DEFAULT_DEGRADED_FALLBACK_TIERS,
                         advisory_seats_enabled=False,
                         advisory_seat_count=0,
                         shortage_advisory_allowed=None,
                         capability_policy=None, prior_exec_deficits=None,
                         prior_audit_deficits=None, online_calibration_policy=None,
                         recent_records=(), project_id=None, task_trait=None,
                         run_allocation_fn=None, allocate_diverse_fn=None,
                         allocate_package_fn=None, without_prior_usage_winner_fn=None,
                         apply_occupancy_fn=None):
    if shortage_advisory_allowed is None:
        shortage_advisory_allowed = selection.get('shortage_advisory_allowed')
    cap = (SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT if max_credit_multiplier is None
           else max_credit_multiplier)
    tainted = frozenset(author_families or ())
    base_kwargs = {
        'audit_roles': tuple(audit_roles),
        'now_ts': now_ts, 'max_credit_multiplier': cap,
        'prior_tainted_families': tainted,
        'audit_role_min_rank': selection['audit_role_min_rank'],
        'pool_usage_weights': selection['pool_usage_weights'] or None,
        'prior_pool_usage': prior_pool_usage or None, 'prior_audit_usage': prior_audit_usage,
        'pool_concurrency_limits': pool_concurrency_limits,
        'wave_scoped_concurrency': wave_scoped_concurrency,
        'pool_gate_policy': selection['pool_gate_policy'],
        'prefer_higher_capability': selection.get('prefer_higher_capability', True),
        'role_model_bindings': selection.get('role_model_bindings') or None,
        'catalog_candidates': catalog_candidates,
        'family_keep_per_tier': (evidence_policy or {}).get('family_keep_per_tier'),
        'enforce_exec_le_audit': enforce,
        'quota_low_pools': quota_low_pools,
        'cost_balance_mode': selection.get('cost_balance_mode', 'weighted_then_cost'),
        'explicit_cost_balance_mode': bool(selection.get('explicit_cost_balance_mode')),
        'pool_allowed_roles': selection.get('pool_allowed_roles') or None,
        'audit_quorum_shortage_strategy': audit_quorum_shortage_strategy,
        'quorum_shortage_min_reviewers': quorum_shortage_min_reviewers,
        'quorum_shortage_min_supervisors': quorum_shortage_min_supervisors,
        'degraded_audit_fallback_tiers': _normalize_degraded_fallback_tiers(
            degraded_audit_fallback_tiers),
        'advisory_seats_enabled': advisory_seats_enabled,
        'advisory_seat_count': advisory_seat_count,
        'shortage_advisory_allowed': shortage_advisory_allowed,
        **{key: selection[key] for key in _P1_ALLOCATOR_KEYS if key in selection},
        'prior_exec_deficits': prior_exec_deficits,
        'prior_audit_deficits': prior_audit_deficits,
    }
    if online_calibration_policy is not None:
        base_kwargs['online_calibration_policy'] = online_calibration_policy
        if isinstance(online_calibration_policy, Mapping) and online_calibration_policy.get('enabled') is True:
            base_kwargs.setdefault('recent_records', recent_records)
            base_kwargs.setdefault('project_id', project_id)
            if task_trait is not None:
                base_kwargs.setdefault('task_trait', task_trait)
    _apply_capability_kwargs(base_kwargs, capability_policy)
    effective_candidates = candidates
    if package is not None:
        apply_occupancy_fn(base_kwargs)
    else:
        base_kwargs['exec_roles'] = tuple(exec_roles)
        effective_candidates = _apply_audit_occupancy(candidates, base_kwargs, exec_roles)
    gap_roles = _package_gap_roles(package) if package is not None else exec_roles
    try:
        allocation = run_allocation_fn(effective_candidates, base_kwargs, package=package)
    except AllocationHoldError as error:
        winner = (without_prior_usage_winner_fn(candidates, base_kwargs, exec_roles)
                  if prior_pool_usage and package is None else None)
        diagnostics = _build_selection_diagnostics(
            body, getattr(error, 'selection_diagnostics', None),
            quota_low_pools, tainted, winner, selection=selection)
        return {**body, 'ok': False, 'hold': {
            'code': error.code, 'message': str(error),
            'gaps': _hold_gaps(error.code, exec_roles=gap_roles,
                               audit_roles=audit_roles, candidates=candidates)},
            'selection_diagnostics': diagnostics}
    winner = (without_prior_usage_winner_fn(candidates, base_kwargs, exec_roles)
              if prior_pool_usage and package is None else None)
    allocation_tainted = (allocation.get('tainted_families')
                          if isinstance(allocation, Mapping) else tainted)
    diagnostics = _build_selection_diagnostics(
        body,
        allocation.get('selection_diagnostics') if isinstance(allocation, Mapping) else {},
        quota_low_pools, allocation_tainted, winner, selection=selection)
    result = {**body, 'ok': True, 'allocation': allocation, **_seats(allocation, usable),
              'selection_diagnostics': diagnostics}
    if isinstance(allocation, Mapping) and 'quorum_shortage_resolution' in allocation:
        result['quorum_shortage_resolution'] = allocation['quorum_shortage_resolution']
    shortage_snapshot = _build_shortage_capability_snapshot(
        allocation, effective_candidates, base_kwargs, selection, package=package)
    if shortage_snapshot is not None:
        result['shortage_capability_snapshot'] = shortage_snapshot
    if package is not None:
        result['package_routing'] = allocation.get('package_routing')
    return result


def _seats(allocation, usable) -> dict:
    result = {
        'exec_seats': [_seat_row(role, cand, _evidence_for(cand, usable))
                       for role, cand in allocation['exec_assignments'].items()],
        'audit_seats': [_seat_row(role, cand, _evidence_for(cand, usable))
                        for role, cand in allocation['audit_assignments'].items()],
    }
    advisory = allocation.get('advisory_assignments')
    if isinstance(advisory, list) and advisory:
        result['advisory_seats'] = [
            {**_seat_row(cand['role'], cand, _evidence_for(cand, usable)),
             'tier': 'tier_s1', 'voting_weight': 0, 'advisory_only': True}
            for cand in advisory
        ]
    return result
