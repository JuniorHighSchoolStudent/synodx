"""Extracted submodule ``dispatch_cmd_package_select`` from ``dispatch_command.py``."""

import copy
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.runtime.evidence.capability_evidence_tiers import (
    ALLOWED_DEGRADED_AUDIT_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set, _parse_probe_budget
from synodx.policy.config.layered_config_manager import (
    DEFAULT_ADVISORY_SEATS_ENABLED,
    DEFAULT_ADVISORY_SEAT_COUNT,
    load_public_prior_for_config,
    shortage_advisory_allowed,
)
from synodx.telemetry.bootstrap.trellis_dispatch_context import (
    TrellisPackageError,
    load_trellis_package_snapshot,
    resolve_trellis_package,
    verify_trellis_prompt_write_set,
)
from synodx.policy.routing.user_selection_policy import (
    normalize_cascade_routing_policy,
    resolve_trait_min_rank,
)

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _extract_packaged_write_set,
    _load_pool_deficits,
    _normalized_cli_families,
    _p1_policy_kwargs,
    _roles,
)
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default,
    _load_active_cooldowns,
)
from synodx.interfaces.cli.dispatch_cmd_holds import _accepts_keyword
from synodx.interfaces.cli.dispatch_cmd_plan_binding import (
    _hard_min_rank,
    _scheduling_decision,
    _strict_eligible_roles,
    _strict_multi_exec_requested,
    _strict_trellis_package_requested,
    _trellis_hold_result,
    _trellis_task_hold,
)


def _resolve_structured_write_set_for_dispatch(args, receipt, cli_ws, trellis_ws) -> list[str] | None:
    """Resolve CLI vs Trellis structured write sets and record on receipt top-level."""
    if cli_ws is not None and trellis_ws is not None:
        if set(cli_ws) != set(trellis_ws):
            raise DispatchProfileError('write_set_metadata_conflict')
        resolved, source = cli_ws, 'cli_and_trellis'
    elif cli_ws is not None:
        resolved, source = cli_ws, 'cli_flag'
    elif trellis_ws is not None:
        resolved, source = trellis_ws, 'trellis_manifest'
    else:
        return None
    receipt['declared_write_set'] = list(resolved)
    receipt['declared_write_set_source'] = source
    setattr(args, '_resolved_declared_write_set', list(resolved))
    return resolved


def _strict_package_constraints(args, root, effective, task_prompt,
                                context, materials, cascade_policy=None):
    """Validate the requested Trellis package before any scan or selection."""
    snapshot = load_trellis_package_snapshot(
        root, effective, getattr(args, 'trellis_task', None),
        context=context, materials=materials)
    package = resolve_trellis_package(snapshot, getattr(args, 'wp_id', None))
    if package.get('depends_on'):
        raise TrellisPackageError(
            'trellis_dependency_requires_dag',
            'work package dependencies are verified by BusinessDagOrchestrator')
    prompt_paths = _extract_packaged_write_set(task_prompt)
    pkg_ws = package.get('write_set') or ()
    cli_ws = _parse_cli_write_set(args)
    if cli_ws is not None:
        verify_trellis_prompt_write_set(cli_ws, pkg_ws)
    elif prompt_paths:
        verify_trellis_prompt_write_set(prompt_paths, pkg_ws)
    else:
        inline_paths = [
            p for item in (getattr(args, 'inline_file', None) or [])
            for candidate in (Path(item) if Path(item).is_file() else root / item,)
            if candidate.is_file()
            for p in _extract_packaged_write_set(candidate.read_text(encoding='utf-8', errors='replace'))
        ]
        if inline_paths:
            verify_trellis_prompt_write_set([], pkg_ws)
    if _strict_multi_exec_requested(args):
        raise TrellisPackageError(
            'trellis_package_multi_exec',
            'strict Trellis package dispatch supports one execution seat')
    if cascade_policy is None:
        cascade_policy = normalize_cascade_routing_policy(
            effective.get('cascade_routing_policy')
            if isinstance(effective, Mapping) else None)
    hard_floor = _hard_min_rank(args, task_prompt)
    trait_rank = resolve_trait_min_rank(package['task_trait'], cascade_policy)
    min_rank = max(trait_rank, hard_floor)
    eligible = _strict_eligible_roles(args)
    summary = {
        'task_id': snapshot['task_id'],
        'wp_id': package['wp_id'],
        'task_trait': package['task_trait'],
        'depends_on': list(package['depends_on']),
        'manifest_sha256': snapshot['manifest_sha256'],
        'min_exec_rank': min_rank,
        'eligible_exec_roles': list(eligible),
    }
    return package, summary, min_rank, eligible


def _strict_trellis_setup(args, root, effective, task_prompt, context,
                          materials, receipt, cascade_policy=None):
    """Run Trellis holds before planning, scanning or selection."""
    if not _strict_trellis_package_requested(args):
        hold = _trellis_task_hold(
            context, getattr(args, 'trellis_task', None) is not None)
        if hold is None:
            return None, None, None
        receipt['scheduling_decision'] = _scheduling_decision(
            f"hold:{hold['code']}", {}, None)
        return ({**receipt, 'status': 'hold', 'hold': hold}, 1), None, None
    try:
        _package, summary, floor, eligible = _strict_package_constraints(
            args, root, effective, task_prompt, context, materials,
            cascade_policy=cascade_policy)
    except TrellisPackageError as error:
        return (_trellis_hold_result(
            receipt, error.code, getattr(error, 'message', str(error))),
            None, None)
    receipt['trellis_package'] = summary
    return None, floor, eligible


def _package_request_kwargs(args, prompt, plan, effective, recent_records,
                            *, min_exec_rank=None, eligible_exec_roles=None,
                            cascade_plan=None, task_trait=None, project_id=None):
    """Build Z4 package kwargs for a single-seat work package, else None."""
    if not getattr(args, 'wp_id', None):
        return None
    roles = plan['initial_roles']
    if len(roles) != 1 or roles[0] not in ROLE_RANK:
        return None
    if eligible_exec_roles is not None:
        eligible = tuple(eligible_exec_roles)
    else:
        eligible = tuple(ROLE_RANK)
        if str(getattr(args, 'exec_roles', 'auto')).strip().lower() != 'auto':
            eligible = tuple(role for role in _roles(args.exec_roles)
                             if role in ROLE_RANK)
    if not eligible:
        return None
    if isinstance(cascade_plan, Mapping):
        floor = cascade_plan['baseline_min_rank']
        free_trial = cascade_plan.get('free_trial_min_rank')
    else:
        floor = (min_exec_rank if min_exec_rank is not None
                 else _hard_min_rank(args, prompt))
        free_trial = None
    if project_id is None:
        project_id = effective.get('project_id')
    return {
        'eligible_exec_roles': eligible,
        'min_exec_rank': floor,
        'free_trial_min_rank': free_trial,
        'task_trait': task_trait,
        'purpose': 'work', 'recent_records': recent_records,
        'project_id': project_id,
    }


def _select_package_snapshot(state, step_roles, package_kwargs, probe_budget,
                             *, isolated_budget=False):
    now_ts = state['now_ts']
    budget_state = (
        _snapshot_budget_state(state['probe_budget_state'])
        if isolated_budget else state['probe_budget_state'])
    return _select_for_step(
        state['root'], state['scan'], state['config_view'], state['executors'],
        step_roles, state['audit_roles'], state['args'], state['dispatch_policy'],
        state['quota'], state['prior_usage'], state['prior_audit'],
        state['effective'], now_ts, _load_active_cooldowns(state['root'], now_ts),
        author_families=state['initial_author_families'],
        quota_low_pools=state['quota_low_pools'], probe_budget=probe_budget,
        probe_budget_state=budget_state,
        package_kwargs=package_kwargs,
        task_trait=state.get('task_trait'))


def _snapshot_budget_state(budget):
    return copy.deepcopy(budget)


def _cache_prefetched_selection(state, role, selection):
    state['prefetched_selection'] = {
        'step_roles': (role,), 'selection': selection,
        'probe_budget': state['probe_budget'],
        'effective': state['effective'], 'config_view': state['config_view'],
        'author_families': set(state['initial_author_families']),
        'now_ts': state['now_ts']}


_DEFAULT_DEGRADED_FALLBACK_TIERS = ('tier_s2',)


def _normalized_degraded_fallback_tiers(raw) -> list[str]:
    """Normalize degraded fallback items under v2; fail closed on unknown tiers."""
    if not isinstance(raw, (list, tuple)):
        return list(_DEFAULT_DEGRADED_FALLBACK_TIERS)
    out = []
    for item in raw:
        tier = normalize_capability_tier(
            item, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        if tier not in ALLOWED_DEGRADED_AUDIT_TIERS:
            raise ValueError('degraded_audit_fallback_tiers_invalid')
        if tier not in out:
            out.append(tier)
    if not out:
        raise ValueError('degraded_audit_fallback_tiers_invalid')
    return out


def _advisory_policy_kwargs(effective) -> dict:
    source = effective if isinstance(effective, Mapping) else {}
    raw_tiers = source.get('degraded_audit_fallback_tiers',
                           _DEFAULT_DEGRADED_FALLBACK_TIERS)
    if raw_tiers is None:
        raw_tiers = _DEFAULT_DEGRADED_FALLBACK_TIERS
    tiers = _normalized_degraded_fallback_tiers(raw_tiers)
    count = source.get('advisory_seat_count', DEFAULT_ADVISORY_SEAT_COUNT)
    if isinstance(count, bool) or not isinstance(count, int):
        count = DEFAULT_ADVISORY_SEAT_COUNT
    return {
        'audit_quorum_shortage_strategy': source.get('audit_quorum_shortage_strategy', 'strict_hold'),
        'quorum_shortage_min_reviewers': source.get('quorum_shortage_min_reviewers', 1),
        'quorum_shortage_min_supervisors': source.get('quorum_shortage_min_supervisors', 1),
        'degraded_audit_fallback_tiers': tiers,
        'advisory_seats_enabled': bool(source.get('advisory_seats_enabled', DEFAULT_ADVISORY_SEATS_ENABLED)),
        'advisory_seat_count': count,
        'shortage_advisory_allowed': shortage_advisory_allowed(source),
    }


def _explicit_positive_probe_budget(args) -> bool:
    if getattr(args, '_internal_wave_probe_budget', False):
        return False
    try:
        budget, provided = _parse_probe_budget(
            getattr(args, 'probe_budget', None))
    except ValueError:
        return False
    return provided and isinstance(budget, int) and budget > 0


def _should_eager_background_probe(args, effective) -> bool:
    return bool(
        getattr(args, 'probe_all_pools', False)
        or getattr(args, 'refresh_stale', False)
        or _explicit_positive_probe_budget(args)
    )


def _select_for_step(root, scan, config_view, executors, step_roles, audit_roles, args,
                     policy, quota, prior_usage, prior_audit, effective, now_ts,
                     active_cooldowns, *, author_families=None,
                     quota_low_pools=frozenset(), probe_budget=None,
                     probe_budget_state=None, package_kwargs=None,
                     failed_attempts=(), task_trait=None) -> dict:
    """Call ``select_seats`` for one role step, forwarding cooldowns and soft quota."""
    authors = (author_families if author_families is not None
               else set(_normalized_cli_families(getattr(args, 'author_family', None))))
    public_prior = load_public_prior_for_config(root, effective)
    package = dict(package_kwargs or {})
    if package:
        package['failed_attempts'] = tuple(failed_attempts)
        package.pop('task_trait', None)
    exec_roles = () if package else step_roles
    eager_bg = _should_eager_background_probe(args, effective)
    extra_probe_kw = ({'eager_background_probe': eager_bg}
                      if _accepts_keyword(select_seats, 'eager_background_probe')
                      else {})
    if getattr(args, 'prior_pool_usage', None) is not None:
        exec_deficits, audit_deficits = None, None
    else:
        exec_deficits = _load_pool_deficits(root, 'exec')
        audit_deficits = _load_pool_deficits(root, 'audit')
    deficit_kw = {
        'prior_exec_deficits': exec_deficits,
        'prior_audit_deficits': audit_deficits,
        'task_trait': task_trait,
        'online_calibration_policy': effective.get('online_calibration_policy'),
        **_p1_policy_kwargs(effective),
    }
    if not _accepts_keyword(select_seats, 'prior_exec_deficits'):
        deficit_kw.pop('prior_exec_deficits', None)
        deficit_kw.pop('prior_audit_deficits', None)
    if not _accepts_keyword(select_seats, 'online_calibration_policy'):
        deficit_kw.pop('online_calibration_policy', None)
    options = dict(
        models=scan.get('models'), selection_policy=config_view['selection_policy'],
        executors=executors, exec_roles=exec_roles, audit_roles=audit_roles,
        author_families=authors,
        now_ts=now_ts, refresh_stale=args.refresh_stale,
        ttl_seconds=getattr(args, 'evidence_ttl_seconds', None),
        evidence_policy=policy, quota_evidence=quota, prior_pool_usage=prior_usage,
        enforce_exec_le_audit_default=_enforce_default(policy), prior_audit_usage=prior_audit,
        pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        max_credit_multiplier=args.max_credit_multiplier,
        active_cooldowns=active_cooldowns, quota_low_pools=quota_low_pools,
        pool_coverage_probe=True, probe_budget=probe_budget,
        probe_budget_state=probe_budget_state, public_prior=public_prior,
        explicit_now_ts=getattr(args, 'now_ts', None) is not None,
        **_advisory_policy_kwargs(effective), **extra_probe_kw, **deficit_kw, **package)
    # Only narrow the candidate set after a proven stop, never override a locked role.
    if getattr(args, "_stopped_exec_profiles", None):
        options["exclude_profiles"] = frozenset(args._stopped_exec_profiles)
    from synodx.policy.plan_review.plan_shortage import enabled

    if not (enabled(effective) and audit_roles and getattr(args, 'audit_roles', None) is None
            and getattr(args, 'review_scope', 'major') == 'major'):
        return select_seats(root, **options)

    result, _, _ = select_review_quorum(select_seats, root, effective, options)
    return result


def select_review_quorum(select, root, effective, options):
    """Use the same strict formal groups for dispatch and zero-probe readiness."""
    from synodx.policy.plan_review.plan_shortage import allocate_review_group

    def select_group(roles, tiers, budget):
        policy = dict(options['selection_policy'], audit_role_min_tiers=tiers)
        return select(root, **dict(
            options, audit_roles=roles, selection_policy=policy, probe_budget=budget,
            audit_quorum_shortage_strategy='strict_hold', advisory_seats_enabled=False,
            advisory_seat_count=0, ondemand_probe=budget != 0,
        ))

    return allocate_review_group(select_group, effective['s1_review_mode'], options['probe_budget'])
