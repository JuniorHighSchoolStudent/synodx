"""Extracted submodule ``dispatch_cmd_holds`` from ``dispatch_command.py``."""

import inspect
import math
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_ledger import (
    invalidate_from_outcome,
    mark_stale,
    renew_evidence_on_invocation,
)
from synodx.runtime.evidence.capability_evidence_policy import passive_renewal_enabled
from synodx.storage.analytics.analytics_task_cost import extract_review_task_context
from synodx.storage.analytics.dispatch_analytics import (
    load_dispatch_telemetry,
    record_dispatch_telemetry,
    resolve_local_pricing_context,
)
from synodx.policy.config.layered_config_manager import load_public_prior_for_config
from synodx.storage.ledgers.store_cost_quota_ledger import (
    load_cost_quota_policy_file,
    read_quota_ledger_summary,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    clear_project_model_cooldown,
    load_project_known_quota,
    mark_project_model_quota,
    record_project_model_cooldown,
    resolve_project_matrix_path,
)
from synodx.orchestration.mobile.mobile_task_executor import sync_runtime_quota_exhaustion
from synodx.orchestration.plan_review import plan_binding_verifier as _pbv

from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _maybe_record_quota,
    _seat_credit_multiplier,
)


def _string_mode(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _cost_balance_mode_from_mapping(source) -> str | None:
    if not isinstance(source, Mapping):
        return None
    for key in ('selection_policy', 'effective'):
        section = source.get(key)
        if isinstance(section, Mapping):
            mode = _string_mode(section.get('cost_balance_mode'))
            if mode is not None:
                return mode
    return _string_mode(source.get('cost_balance_mode'))


def _attempt_cost_balance_mode(args) -> str | None:
    view = getattr(args, 'config_view', None)
    if not isinstance(view, Mapping):
        view = getattr(args, '_config_view', None)
    return _cost_balance_mode_from_mapping(view)


def _record_attempt_post(args, root, exec_seat, exec_block, *, current_role, plan,
                         dispatch_id, attempt_index, finish_ts, allocation=None,
                         token_usage=None, cost_estimate=None, scheduling_decision=None,
                         project_id=None, policy_bundle=None, policy_digest=None,
                         source_kind='cli_dispatch', wp_id=None, plan_id=None,
                         plan_anchor_digest=None, task_terminal=None,
                         cancelled=None, semantic_titles=None,
                         record_cooldown=True, verification=None, mismatch=False,
                         task_trait=None, executor_fingerprint=None,
                         attempt_started_at_ms=None, attempt_finished_at_ms=None) -> None:
    """Best-effort cooldown lifecycle, telemetry and quota consumption for one attempt."""
    semantic_ok = exec_block.get('semantic_state') == 'ok'
    verify_rec = verification if isinstance(verification, Mapping) else None
    verify_failed = isinstance(verify_rec, Mapping) and verify_rec.get('status') == 'failed'
    mismatch = bool(mismatch)
    decision = scheduling_decision
    decision_fields = {
        'task_trait': task_trait,
        'invocation_ok': semantic_ok,
        'verification_ok': (None if not isinstance(verify_rec, Mapping)
                            else verify_rec.get('status') == 'passed'),
        'executor_fingerprint': executor_fingerprint,
    }
    if isinstance(decision, dict):
        decision.update(decision_fields)
    elif isinstance(decision, Mapping):
        decision = {**decision, **decision_fields}
    if getattr(args, 'no_record_usage', False):
        return
    timed_out = bool(exec_block.get('killed_tree') or exec_block.get('stall_reason')
                     or 'timeout' in str(exec_block.get('error_code') or '').lower())
    verify_capability_failure = bool(semantic_ok and not mismatch and verify_failed)
    if record_cooldown and not verify_capability_failure:
        try:
            if semantic_ok:
                clear_project_model_cooldown(root, exec_seat['pool'], exec_seat['model'],
                                             now_ts=finish_ts)
                if not mismatch and resolve_project_matrix_path(root).is_file():
                    known = load_project_known_quota(root)
                    ident = (exec_seat['pool'], exec_seat['model'])
                    if (known.get(ident) or {}).get('quota_exhausted') is True:
                        mark_project_model_quota(
                            root, ident[0], ident[1], quota_exhausted=False,
                            source='verified_evidence', now_ts=finish_ts)
            else:
                err_code = str(exec_block.get('error_code') or '')
                reason = ('capacity_exhausted' if err_code == 'capacity_exhausted'
                          else 'hang' if exec_block.get('stall_reason')
                          else 'timeout' if timed_out else 'consecutive_failures')
                record_project_model_cooldown(root, exec_seat['pool'], exec_seat['model'],
                                              reason=reason, now_ts=finish_ts)
        except (ProjectCapabilityMatrixError, OSError, ValueError):
            pass
    credit_multiplier = _seat_credit_multiplier(exec_seat, allocation, current_role)
    estimate_source = (cost_estimate or {}).get('cost_source')
    cost_source = exec_seat.get('cost_source') or (
        estimate_source if estimate_source not in (None, 'unknown') else None)
    telemetry_ok = bool(semantic_ok and not mismatch and not verify_failed)
    telemetry_error = ('verification_failed' if verify_capability_failure
                       else exec_block.get('error_code'))
    task_id, stage_id = extract_review_task_context(args, root=root, plan_id=plan_id)
    try:
        record_dispatch_telemetry(
            root, pool=exec_seat['pool'], model=exec_seat['model'], role=current_role,
            ok=telemetry_ok, semantic_state=exec_block.get('semantic_state'),
            error_code=telemetry_error, timed_out=timed_out,
            duration_ms=exec_block.get('duration_ms'),
            credit_multiplier=credit_multiplier,
            complexity=(plan.get('classification') or {}).get('complexity'),
            initial_role=(plan['initial_roles'][0] if plan.get('initial_roles')
                          else current_role),
            escalated=(attempt_index > 1), dispatch_id=dispatch_id,
            attempt_index=attempt_index, now_ts=finish_ts,
            project_id=project_id, anchor_id=getattr(args, 'anchor_id', None),
            origin_family=exec_seat.get('family'), token_usage=token_usage,
            cost_estimate=cost_estimate, scheduling_decision=decision,
            slice_id=getattr(args, 'slice_id', None),
            cost_source=cost_source, policy_digest=policy_digest,
            source_kind=source_kind, wp_id=wp_id, plan_id=plan_id,
            plan_anchor_digest=plan_anchor_digest, task_terminal=task_terminal,
            cancelled=cancelled,
            task_title=(semantic_titles or {}).get("task_title"),
            wp_title=(semantic_titles or {}).get("wp_title"),
            slice_title=(semantic_titles or {}).get("slice_title"),
            started_at_ms=attempt_started_at_ms,
            finished_at_ms=attempt_finished_at_ms,
            cost_balance_mode=_attempt_cost_balance_mode(args),
            task_id=task_id, stage_id=stage_id, tier=exec_seat.get('tier'))
    except (OSError, ValueError):
        pass
    _maybe_record_quota(
        root, args, policy_bundle, exec_seat, allocation, current_role, dispatch_id,
        attempt_index, finish_ts, token_usage, cost_estimate)


def _execution_claim_hold(args, selection, receipt, effective):
    """Hold before any executor call when the claimed exec seat is not selected."""
    try:
        from synodx.interfaces.cli.dispatch_wave import guard_launch
    except ImportError:
        guard_launch = None
    if guard_launch is not None:
        guard_launch(args)
    expected_profile = getattr(args, 'expected_exec_profile', None)
    if expected_profile is None:
        return None
    expected_role = getattr(args, 'expected_exec_role', None)
    available = selection.get('ok') is True
    seats = selection.get('exec_seats')
    seat = (seats[0] if (available and isinstance(seats, list) and len(seats) == 1
                         and isinstance(seats[0], Mapping)) else None)
    selected_profile = seat.get('profile_id') if seat is not None else None
    selected_role = seat.get('role') if seat is not None else None
    matched = None
    if seat is not None:
        matched = bool(
            isinstance(selected_profile, str)
            and isinstance(selected_role, str)
            and selected_profile == expected_profile
            and selected_role == expected_role)
    credit_multiplier = _selected_exec_cost(selection) if seat is not None else None
    routing = selection.get('package_routing')
    routing = routing if isinstance(routing, Mapping) else {}
    receipt['execution_claim_check'] = {
        'enabled': True,
        'expected_profile': expected_profile,
        'expected_role': expected_role,
        'selected_profile': selected_profile,
        'selected_role': selected_role,
        'matched': matched,
        'cost_balance_mode': effective.get('cost_balance_mode'),
        'credit_multiplier': credit_multiplier,
        'selection_status': 'selected' if available else 'unavailable',
        'eligible_exec_roles': routing.get('eligible_exec_roles'),
        'candidates': routing.get('candidates'),
        'gate_summary': selection.get('gate_summary') or {},
        'skipped': selection.get('skipped') or {},
        'uncovered_enabled_pools': list(
            selection.get('uncovered_enabled_pools') or []),
    }
    if matched or not available:
        return None
    return {'code': 'execution_claim_mismatch',
            'message': 'execution claim mismatch',
            'gaps': ['execution_claim_mismatch']}


def _selection_hold(selection) -> dict | None:
    """Normalize a hold reason, including an ok selection with no exec seat."""
    if not selection['ok']:
        return selection['hold']
    if not selection.get('exec_seats'):
        return {'code': 'execution_seat_missing',
                'message': 'no execution seat allocated', 'gaps': []}
    return None


def _next_now_ts(args, now_ts, attempt_index) -> int:
    return int(time.time()) if args.now_ts is None else args.now_ts + attempt_index


def _accepts_keyword(function, name) -> bool:
    target = getattr(function, 'side_effect', None)
    if callable(target) and not (
            isinstance(target, type) and issubclass(target, BaseException)):
        function = target
    try:
        params = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _effective_ts(args, *, min_ts=None, step_now_ts=None) -> int:
    raw = getattr(args, 'now_ts', None) if args is not None else None
    if raw is not None:
        return int(step_now_ts) if step_now_ts is not None else int(raw)
    return max(min_ts or 0, int(step_now_ts or 0), int(time.time()))


def _post_invocation_evidence(root, *, pool, model, tier, outcome, semantic_state,
                              verdict_ok, policy, dispatch_policy, ttl_seconds,
                              ttl_source, invoked_at, completed_at,
                              executor_fingerprint) -> tuple[dict, dict | None]:
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    if (outcome_map.get('cancelled') is True
            or outcome_map.get('error_code') == 'cancelled_by_user'):
        return {'renewed': False, 'reason': 'cancelled_by_user'}, None
    raw_inv = outcome_map.get('evidence_invalidation')
    l4_inv = dict(raw_inv) if isinstance(raw_inv, Mapping) else None
    observed_raw = outcome_map.get('observed_model_id')
    observed = (observed_raw.strip()
                if isinstance(observed_raw, str) and observed_raw.strip() else None)
    if observed is not None and observed != model:
        renewal = {'renewed': False, 'reason': 'observed_model_mismatch',
                   'expected_model': model, 'observed_model_id': observed}
        if l4_inv is not None:
            return renewal, {**l4_inv, 'observed_model_mismatch': observed}
        reason = f'observed_model_mismatch:{observed}'
        try:
            res = mark_stale(root, pool=pool, model=model, reason=reason,
                             now_ts=completed_at, evidence_tier=tier)
        except (OSError, ValueError, TypeError) as err:
            invalidation = {
                'invalidated': False, 'attempted': True, 'reason': reason,
                'marked_at': None, 'observed_model_mismatch': observed,
                'error': f'{type(err).__name__}:{err}'}
            return renewal, invalidation
        marked_at = (res.get('marked_at', completed_at)
                     if isinstance(res, Mapping) else completed_at)
        invalidation = {'invalidated': True, 'attempted': True, 'reason': reason,
                        'marked_at': marked_at,
                        'observed_model_mismatch': observed}
        if isinstance(res, Mapping) and res.get('evidence_tier') is not None:
            invalidation['evidence_tier'] = res.get('evidence_tier')
        return renewal, invalidation
    ok = outcome_map.get('ok') is True
    if not (ok and semantic_state == 'ok' and verdict_ok):
        if l4_inv is not None:
            return {'renewed': False, 'reason': f'invocation_{semantic_state}'}, l4_inv
        if ok and semantic_state == 'semantic_error':
            inv = invalidate_from_outcome(
                root, pool=pool, model=model, outcome=outcome_map,
                policy=dispatch_policy, now_ts=completed_at,
                semantic_state='semantic_error', evidence_tier=tier)
            if isinstance(dispatch_policy, Mapping):
                sync_runtime_quota_exhaustion(
                    root, str(pool or ''), str(model or ''),
                    inv.get('reason') if isinstance(inv, Mapping) else None,
                    outcome_map, completed_at, semantic_state='semantic_error')
            invalidation = None
            if isinstance(inv, Mapping):
                invalidation = {
                    'invalidated': bool(inv.get('invalidated', True)),
                    'attempted': True, 'reason': inv.get('reason'),
                    'marked_at': inv.get('marked_at')}
                if inv.get('error'):
                    invalidation['error'] = inv['error']
            return ({'renewed': False, 'reason': 'invocation_semantic_error'},
                    invalidation)
        return {'renewed': False, 'reason': f'invocation_{semantic_state}'}, None
    enabled, source = passive_renewal_enabled(policy)
    if not enabled:
        return {'renewed': False, 'reason': 'disabled_by_policy',
                'source': source}, None
    try:
        renewal = renew_evidence_on_invocation(
            root, pool=pool, model=model, evidence_tier=tier,
            now_ts=completed_at, ttl_seconds=ttl_seconds,
            invoked_at=invoked_at, executor_fingerprint=executor_fingerprint)
    except (OSError, ValueError) as error:
        return {'renewed': False, 'reason': f'renewal_error:{error}'}, None
    renewal = dict(renewal) if isinstance(renewal, Mapping) else {'renewed': False}
    renewal['ttl_seconds'] = ttl_seconds
    renewal['ttl_source'] = ttl_source
    return renewal, None


def _attempt_launch_record(attempt_id, exec_root, root) -> dict:
    return {'attempt_id': attempt_id, 'session_id': None, 'lease_epoch': None,
            'worktree_path': str(exec_root), 'project_root': str(root)}


def _policy_global_dir(config_view=None) -> Path | None:
    view = config_view if isinstance(config_view, Mapping) else {}
    raw = view.get('global_path')
    return Path(raw).parent if raw else None


def _freeze_pricing_context(root, bundle, config_view=None) -> dict:
    view = config_view if isinstance(config_view, Mapping) else {}
    effective = view.get('effective') if isinstance(view.get('effective'), Mapping) else None
    ctx = resolve_local_pricing_context(
        root, effective=effective,
        global_config_path=view.get('global_path') or None,
        policy_file=bundle)
    bundle['effective_pricing_table'] = ctx['pricing_table']
    bundle['allow_prior_fallback'] = ctx['allow_prior_fallback']
    bundle['pricing_catalog_status'] = ctx['pricing_catalog_status']
    bundle['pricing_catalog_digest'] = ctx['pricing_catalog_digest']
    return bundle


def _load_policy_context(root, config_view=None) -> tuple[dict, frozenset]:
    bundle = load_cost_quota_policy_file(root, global_dir=_policy_global_dir(config_view))
    bundle['public_prior'] = _load_public_prior(root, config_view or {})
    _freeze_pricing_context(root, bundle, config_view)
    summary = read_quota_ledger_summary(root, policy=bundle['policy'])
    low_pools = frozenset(summary.get('quota_low_pools') or ())
    return bundle, low_pools


def _recent_telemetry(root) -> list:
    try:
        records, _ = load_dispatch_telemetry(
            root, exclude_source_kinds=('watched_exec',))
        return records
    except (OSError, ValueError):
        return []


_plan_text = _pbv._plan_text


_inside_root = _pbv._inside_root


def _load_public_prior(root, config_view):
    effective = config_view.get('effective') if isinstance(config_view, Mapping) else {}
    return load_public_prior_for_config(root, effective or {})


def _selected_exec_cost(selection) -> float | None:
    if not isinstance(selection, Mapping) or selection.get('ok') is not True:
        return None
    seats = selection.get('exec_seats')
    if not isinstance(seats, list) or not seats or not isinstance(seats[0], Mapping):
        return None
    seat = seats[0]
    cost = _seat_credit_multiplier(seat, selection.get('allocation'), seat.get('role'))
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    return float(cost) if math.isfinite(cost) else None
