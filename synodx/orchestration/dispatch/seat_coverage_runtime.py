"""Coverage probe runtime, package context and receipt metadata helpers."""

from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_ledger import plan_retests, read_valid_evidence
from synodx.orchestration.dispatch.dispatch_executor_profile import match_executor_profile
from synodx.policy.config.layered_config_manager import load_public_prior_for_config
from synodx.policy.routing.user_selection_policy import normalize_prior_pool_usage
from synodx.orchestration.dispatch.seat_coverage_probes import _coverage_item_allowed, _plan_coverage_probes
from synodx.orchestration.dispatch.seat_evidence_and_quota import _prober_args, _project_hard_quota, _reason_is_active, _retest_reasons, _retest_row, _usable_evidence, _wanted_map
from synodx.orchestration.dispatch.seat_free_first_probe import _append_circuit_broken_skips
from synodx.orchestration.dispatch.seat_probe_cooldown import _apply_probe_side_effects, _release_half_open_claims
from synodx.orchestration.dispatch.seat_probe_simulation import _enabled_positive_weight_pools, _normalize_budget_state, _probe_budget_summary
from synodx.orchestration.dispatch.seat_selection_diagnostics import SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT, _DIAG_REASON_ORDER, _diagnostic_rows_from_skipped, _merge_diagnostic_rows


def _coverage_usable_impl(wanted_map, reasons, active, planned_keys, probes, deferred,
                          usable_after, budget_state, warning_map, no_executor_keys=frozenset(),
                          conflict_keys=frozenset(), expected_fingerprints=None,
                          refresh_stale: bool = False, *, retest_row_fn=None,
                          reason_is_active_fn=None):
    retest_row = retest_row_fn or _retest_row
    reason_is_active = reason_is_active_fn or _reason_is_active
    usable, retests, probe_skipped = {}, [], []
    previously = set(budget_state.get('probed_keys') or ()) - set(planned_keys)
    for key, item in wanted_map.items():
        reason, row = reasons.get(key), usable_after.get(key)
        if key in conflict_keys:
            retests.append(retest_row(item, reason or 'config_changed', None))
            probe_skipped.append(('probe_failed:executor_resolved_model_mismatch', item))
            continue
        if reason is None and row is not None:
            usable[key] = row
            continue
        is_active = reason_is_active(
            key, reason, active, expected_fingerprints, refresh_stale)
        if key in no_executor_keys and is_active:
            retests.append(retest_row(
                item, reason, {'ok': False, 'failure_reason': 'executor_profile_missing'}))
            if row is not None:
                usable[key] = row
            continue
        probe = probes.get(key)
        if is_active:
            if key in planned_keys:
                probe = (probe if isinstance(probe, Mapping)
                         else {'ok': False, 'failure_reason': 'probe_not_run'})
                retest = retest_row(item, reason, probe)
                if key in warning_map:
                    retest['warnings'] = list(warning_map[key])
                retests.append(retest)
                if probe.get('ok') is True and row is not None:
                    usable[key] = row
                elif probe.get('ok') is True:
                    probe_skipped.append(('evidence_ttl_unknown', item))
                else:
                    probe_skipped.append((f'probe_failed:{probe.get("failure_reason")}', item))
                continue
            if key in deferred:
                retests.append(retest_row(item, reason, None))
                probe_skipped.append(('probe_budget_deferred', item))
                continue
            if key in previously:
                if row is not None:
                    usable[key] = row
                else:
                    probe_skipped.append(('probe_failed:already_probed', item))
                continue
            retests.append(retest_row(item, reason, None))
            if row is not None:
                usable[key] = row
            else:
                probe_skipped.append((f'not_retested:{reason}', item))
            continue
        retests.append(retest_row(item, reason, None))
        if row is not None:
            usable[key] = row
        else:
            probe_skipped.append((f'not_retested:{reason}', item))
    return usable, retests, probe_skipped


def _run_coverage_probes_impl(project_root, wanted, skipped, *, ctx, prober_parts,
                              now_ts, refresh_stale, probe_max_workers,
                              pool_concurrency_limits, expected_fingerprints=None,
                              conflict_keys=frozenset(), change_driven=True,
                              match_executor_profile_fn=None, retest_reasons_fn=None,
                              probe_deps=None, coverage_usable_fn=None):
    skipped = {key: list(value) for key, value in skipped.items()}
    conflicts = set(conflict_keys or ())
    match_fn = match_executor_profile_fn or match_executor_profile
    reasons_fn = retest_reasons_fn or _retest_reasons
    coverage_usable = coverage_usable_fn or _coverage_usable_impl
    valid_before = read_valid_evidence(
        project_root, now_ts=now_ts, expected_fingerprints=expected_fingerprints)
    valid_before = {key: row for key, row in valid_before.items()
                    if key not in conflicts}
    wanted_map = _wanted_map(wanted)
    _append_circuit_broken_skips(ctx, wanted_map, skipped, valid_before, deps=probe_deps)
    no_executor_keys = set()
    for key, item in wanted_map.items():
        if key in conflicts:
            continue
        if (item['kind'] == 'audit' and key not in valid_before
                and match_fn(
                    ctx['executors'], item['pool'], item['model'], mode='ask') is None):
            no_executor_keys.add(key)
            skipped.setdefault('no_executor_profile', []).append(
                {'pool': item['pool'], 'model': item['model'], 'tier': item['tier']})
    plan = plan_retests(project_root, list(wanted_map), now_ts=now_ts,
                        policy=prober_parts['policy'],
                        expected_fingerprints=expected_fingerprints)
    reasons = {(row['pool'], row['model'], row['evidence_tier']): row['reason']
               for row in plan}
    active = reasons_fn(refresh_stale, change_driven=change_driven)
    valid_keys = {key for key in wanted_map if key in valid_before}
    eligible = {key: item for key, item in wanted_map.items()
                if key not in valid_keys and key not in no_executor_keys
                and key not in conflicts and _coverage_item_allowed(item, ctx)
                and _reason_is_active(
                    key, reasons.get(key), active, expected_fingerprints,
                    refresh_stale)
                and key not in ctx['budget_state']['probed_keys']}
    try:
        planned, deferred, planned_keys, _categories = _plan_coverage_probes(
            ctx, valid_before, valid_keys, eligible, reasons, deps=probe_deps)
        warnings, warning_map, probes = [], {}, {}
        if planned:
            args = _prober_args(prober_parts['prober'], prober_parts['prober_args'],
                                probe_max_workers, pool_concurrency_limits)
            probed = prober_parts['prober'](planned, **args)
            probes = {(row['pool'], row['model'], row['evidence_tier']): dict(row)
                      for row in probed if isinstance(row, Mapping)}
            warning_map = _apply_probe_side_effects(
                planned, probes, ctx, warnings, deps=probe_deps)
        usable_after = read_valid_evidence(
            project_root, now_ts=now_ts, expected_fingerprints=expected_fingerprints)
        usable, retests, probe_skipped = coverage_usable(
            wanted_map, reasons, active, planned_keys, probes, deferred,
            usable_after, ctx['budget_state'], warning_map, no_executor_keys,
            conflict_keys=conflict_keys,
            expected_fingerprints=expected_fingerprints,
            refresh_stale=refresh_stale)
        catalog_pools = {profile['backend_pool_id'] for profile in ctx['raw_profiles']}
        for pool in ctx['enabled_pools']:
            if pool not in catalog_pools:
                skipped.setdefault('no_catalog_candidate', []).append(
                    {'pool': pool, 'reason': 'no_catalog_candidate'})
        return usable, retests, probe_skipped, skipped, warnings, ctx['budget_state']
    finally:
        _release_half_open_claims(ctx)


def _package_ctx(package) -> dict:
    """Package request fields consumed by coverage simulation."""
    if package is None:
        return {'package_mode': False, 'eligible_exec_roles': (),
                'min_exec_rank': 1, 'purpose': 'work',
                'recent_records': (), 'project_id': None, 'failed_attempts': (),
                'free_trial_min_rank': None, 'task_trait': None,
                'cascade_routing_policy': None}
    return {
        'package_mode': True,
        'eligible_exec_roles': tuple(package.get('eligible_exec_roles') or ()),
        'min_exec_rank': package.get('min_exec_rank', 1),
        'purpose': package.get('purpose', 'work'),
        'recent_records': package.get('recent_records', ()),
        'project_id': package.get('project_id'),
        'failed_attempts': package.get('failed_attempts', ()),
        'free_trial_min_rank': package.get('free_trial_min_rank'),
        'task_trait': package.get('task_trait'),
        'cascade_routing_policy': package.get('cascade_routing_policy'),
    }


def _coverage_evidence_impl(project_root, wanted, skipped, *, raw_profiles, selection,
                            executors, exec_roles, audit_roles, author_families, now_ts,
                            refresh_stale, prober_parts, probe_budget, probe_budget_state,
                            probe_max_workers, pool_concurrency_limits, quota_evidence,
                            multipliers, max_credit_multiplier, prior_pool_usage,
                            prior_audit_usage, evidence_policy, enforce, quota_low_pools,
                            wave_scoped_concurrency, prior=None, expected_fingerprints=None,
                            conflict_keys=frozenset(), change_driven=True,
                            explicit_now_ts=False, package=None, shortage_policy=None,
                            eager_background_probe: bool = True, capability_policy=None,
                            prior_exec_deficits=None, prior_audit_deficits=None, shortage_advisory_allowed=None,
                            online_calibration_policy=None, recent_records=(), task_trait=None,
                            run_coverage_probes_fn=None):
    state = _normalize_budget_state(probe_budget, probe_budget_state)
    prior_exec = normalize_prior_pool_usage(prior_pool_usage)
    prior_audit = (normalize_prior_pool_usage(prior_audit_usage)
                   if prior_audit_usage is not None else {})
    enabled_pools = _enabled_positive_weight_pools(selection, raw_profiles)
    restrict_pools = (capability_policy.get('restrict_pools')
                      if isinstance(capability_policy, Mapping) else None)
    if restrict_pools is not None:
        allowed_set = {str(p).strip() for p in restrict_pools if isinstance(p, str)}
        enabled_pools = [p for p in enabled_pools if p in allowed_set]
    ctx = {
        'project_root': project_root, 'wanted_map': _wanted_map(wanted),
        'raw_profiles': raw_profiles, 'selection': selection, 'executors': executors,
        'exec_roles': exec_roles, 'audit_roles': audit_roles,
        'author_families': author_families, 'now_ts': now_ts,
        'refresh_stale': bool(refresh_stale),
        'explicit_now_ts': explicit_now_ts,
        'eager_background_probe': bool(eager_background_probe),
        'quota_evidence': quota_evidence, 'multipliers': multipliers,
        'prior': prior,
        'max_credit_multiplier': max_credit_multiplier,
        'hard_quota': _project_hard_quota(project_root),
        'prior_exec': prior_exec, 'prior_audit': prior_audit,
        'prior_usage': prior_pool_usage, 'prior_audit_usage': prior_audit_usage,
        'prior_exec_deficits': prior_exec_deficits,
        'prior_audit_deficits': prior_audit_deficits,
        'online_calibration_policy': online_calibration_policy,
        'cal_recent_records': recent_records,
        'cal_task_trait': task_trait,
        'evidence_policy': evidence_policy, 'enforce': enforce,
        'quota_low_pools': quota_low_pools,
        'pool_concurrency_limits': pool_concurrency_limits,
        'wave_scoped_concurrency': wave_scoped_concurrency,
        'budget_state': state,
        'budget_zero': (probe_budget == 0
                        or (probe_budget is None and state.get('remaining') == 0)),
        'enabled_pools': enabled_pools,
        'catalog_pools': {p['backend_pool_id'] for p in raw_profiles},
        'expected_fps': expected_fingerprints,
        **{**(shortage_policy or {}), 'shortage_advisory_allowed': shortage_advisory_allowed if shortage_advisory_allowed is not None else (shortage_policy or {}).get('shortage_advisory_allowed')},
        **(capability_policy or {}),
        **_package_ctx(package),
    }
    runner = run_coverage_probes_fn or _run_coverage_probes_impl
    return runner(
        project_root, wanted, skipped, ctx=ctx, prober_parts=prober_parts,
        now_ts=now_ts, refresh_stale=refresh_stale,
        probe_max_workers=probe_max_workers,
        pool_concurrency_limits=pool_concurrency_limits,
        expected_fingerprints=expected_fingerprints,
        conflict_keys=conflict_keys, change_driven=change_driven)


def _uncovered_enabled_pools(skipped, usable, enabled_pools) -> list:
    rows = _merge_diagnostic_rows(_diagnostic_rows_from_skipped(skipped), [])
    enabled_set = set(enabled_pools)
    covered_pools = {key[0] for key in usable}
    result, seen = [], set()
    for row in rows:
        pool = row.get('pool')
        if pool not in enabled_set:
            continue
        reasons = list(row.get('reasons') or [])
        if not reasons:
            continue
        label = (pool, row.get('model_id'))
        seen.add(label)
        result.append({
            'pool': pool, 'model_id': row.get('model_id'),
            'family': row.get('family'), 'tier': row.get('tier'),
            'reason': reasons[0], 'reasons': reasons,
        })
    for pool in enabled_set:
        if pool not in covered_pools and (pool, None) not in seen and not any(
                item[0] == pool for item in seen):
            result.append({
                'pool': pool, 'model_id': None, 'family': None, 'tier': None,
                'reason': 'unprobed_or_expired', 'reasons': ['unprobed_or_expired'],
            })
    result.sort(key=lambda row: (
        str(row.get('pool') or ''), str(row.get('model_id') or ''),
        _DIAG_REASON_ORDER.index(row['reason'])
        if row['reason'] in _DIAG_REASON_ORDER else len(_DIAG_REASON_ORDER)))
    return result


def _cost_routing_metadata(max_credit_multiplier, multipliers):
    """Effective credit cap and its source stay visible in every receipt."""
    default = max_credit_multiplier is None
    cap = SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT if default else max_credit_multiplier
    return {'max_credit_multiplier': {'value': cap, 'source': 'allocate_default' if default else 'explicit'}, 'config_credit_entries': len(multipliers)}


def _resolve_prior(prior, policy_norm, project_root, selection_policy):
    """Explicit public prior wins; config path is the only implicit source."""
    if prior is not None or not policy_norm.get('public_prior_path') or not project_root:
        return prior
    return load_public_prior_for_config(project_root, selection_policy)


def _package_request(eligible_exec_roles, min_exec_rank, purpose, recent_records,
                     project_id, failed_attempts, prior,
                     free_trial_min_rank: int | None = None,
                     task_trait: str | None = None,
                     cascade_routing_policy=None):
    """Build the Z1 request; None keeps legacy callers off the package path."""
    if eligible_exec_roles is None:
        return None
    return {
        'eligible_exec_roles': (tuple(eligible_exec_roles)
                                if isinstance(eligible_exec_roles, (list, tuple)) else ()),
        'min_exec_rank': min_exec_rank, 'purpose': purpose,
        'recent_records': recent_records, 'project_id': project_id,
        'failed_attempts': failed_attempts, 'public_prior': prior,
        'free_trial_min_rank': free_trial_min_rank,
        'task_trait': task_trait,
        'cascade_routing_policy': cascade_routing_policy,
    }


def _probe_exec_roles(exec_roles, package) -> tuple:
    """Probe candidate coverage needs eligible roles even when exec_roles is empty."""
    if package is None:
        return tuple(exec_roles)
    if package.get('purpose') == 'plan':
        return ()
    return tuple(package['eligible_exec_roles'])


def _collect_usable_evidence_impl(
    project_root, wanted, skipped, *, raw_profiles, selection, executors,
    probe_exec_roles, audit_roles, author_families, now_ts, refresh_stale,
    prober_parts, pool_coverage_probe, probe_budget, probe_budget_state,
    probe_max_workers, pool_concurrency_limits, quota_evidence, multipliers,
    max_credit_multiplier, prior_pool_usage, prior_audit_usage,
    evidence_policy, enforce, quota_low_pools, wave_scoped_concurrency,
    prior, expected_fps, conflict_keys, change_driven, explicit_now_ts,
    package, ondemand_probe, shortage_policy=None,
    eager_background_probe: bool = True, capability_policy=None,
    prior_exec_deficits=None, prior_audit_deficits=None, shortage_advisory_allowed=None,
    online_calibration_policy=None, recent_records=(), task_trait=None,
    coverage_evidence_fn=None, usable_evidence_fn=None,
):
    eff_shortage = shortage_advisory_allowed if shortage_advisory_allowed is not None else (shortage_policy or {}).get('shortage_advisory_allowed')
    warnings, coverage_state = [], None
    if pool_coverage_probe:
        coverage_fn = coverage_evidence_fn or _coverage_evidence_impl
        (usable, retests, probe_skipped, skipped, warnings, coverage_state) = coverage_fn(
            project_root, wanted, skipped, raw_profiles=raw_profiles, selection=selection,
            executors=executors, exec_roles=probe_exec_roles, audit_roles=audit_roles,
            author_families=author_families, now_ts=now_ts, refresh_stale=refresh_stale,
            prober_parts=prober_parts, probe_budget=probe_budget,
            probe_budget_state=probe_budget_state, probe_max_workers=probe_max_workers,
            pool_concurrency_limits=pool_concurrency_limits, quota_evidence=quota_evidence,
            multipliers=multipliers, max_credit_multiplier=max_credit_multiplier,
            prior_pool_usage=prior_pool_usage, prior_audit_usage=prior_audit_usage,
            evidence_policy=evidence_policy, enforce=enforce,
            quota_low_pools=quota_low_pools,
            wave_scoped_concurrency=wave_scoped_concurrency, prior=prior,
            expected_fingerprints=expected_fps, conflict_keys=conflict_keys,
            change_driven=change_driven, explicit_now_ts=explicit_now_ts,
            package=package, shortage_policy=shortage_policy, shortage_advisory_allowed=eff_shortage,
            eager_background_probe=eager_background_probe,
            capability_policy=capability_policy,
            prior_exec_deficits=prior_exec_deficits,
            prior_audit_deficits=prior_audit_deficits,
            online_calibration_policy=online_calibration_policy,
            recent_records=recent_records, task_trait=task_trait)
    else:
        usable_fn = usable_evidence_fn or _usable_evidence
        usable, retests, probe_skipped = usable_fn(
            project_root, wanted, now_ts=now_ts, refresh_stale=refresh_stale,
            prober_parts=prober_parts, exec_roles=probe_exec_roles, audit_roles=audit_roles,
            author_families=author_families, ondemand_probe=ondemand_probe,
            probe_max_workers=probe_max_workers,
            pool_concurrency_limits=pool_concurrency_limits,
            expected_fingerprints=expected_fps, conflict_keys=conflict_keys,
            change_driven=change_driven, explicit_now_ts=explicit_now_ts,
            advisory_seats_enabled=bool((shortage_policy or {}).get('advisory_seats_enabled')),
            quota_evidence=quota_evidence, probe_budget=probe_budget)
    return usable, retests, probe_skipped, skipped, warnings, coverage_state
