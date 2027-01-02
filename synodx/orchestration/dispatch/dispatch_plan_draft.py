"""Layer 4: read-only plan-draft lifecycle for ``dispatch --plan-draft``.

This module owns the bounded, read-only draft run: it resolves the flagship
PLAN seat through the shared package allocator with the context injected by
the CLI layer, invokes one executor at a time, and emits a decision
receipt. It never writes work artifacts, votes or approval files, and never
imports the CLI layer (``dispatch_command``).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from pathlib import Path

from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, effective_entry, evaluate_semantic_state, match_executor_profile, semantic_failure_patterns, validate_executor_model_identity
from synodx.orchestration.dispatch.dispatch_prompt import load_task_prompt, prompt_record, write_reply
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor

_DRAFT_SCHEMA = 'dispatch-plan-draft/1'
_WORK_WRITE_ARGS = (
    'work_workspace', 'verify_cmd', 'commit_work', 'commit_message',
    'wp_audit_receipt', 'wp_id', 'slice_id', 'code_anchor', 'plan_id',
    'plan_anchor_digest', 'plan_approval_receipt', 'task_title', 'wp_title',
    'slice_title',
)
_AUDIT_ARGS = ('audit_roles', 'audit_exec_seat', 'audit_seat_pool',
               'audit_seat_model', 'raw_output')


def conflicting_args(args) -> list[str]:
    """Return supplied args that the read-only draft path forbids."""
    found = [name for name in (*_WORK_WRITE_ARGS, *_AUDIT_ARGS)
             if (getattr(args, name, None) not in (None, False, ''))]
    if str(getattr(args, 'exec_roles', 'auto')).strip().lower() != 'auto':
        found.append('exec_roles')
    if not getattr(args, 'output', None):
        found.append('output')
    if not getattr(args, 'receipt', None):
        found.append('receipt')
    return found


def _error_receipt(code: str, message: str, conflicts=()) -> dict:
    return {
        'schema': _DRAFT_SCHEMA, 'status': 'invalid_plan_draft_request',
        'code': code, 'message': message, 'conflicts': sorted(conflicts),
        'read_only': True, 'votes': [], 'approval': None,
    }


def _unavailable_plan_seat_error(selection, executors) -> tuple[str, str]:
    skipped = selection.get('skipped') if isinstance(selection, Mapping) else None
    no_profile = skipped.get('no_executor_profile') if isinstance(skipped, Mapping) else None
    if isinstance(no_profile, (list, tuple)):
        for item in no_profile:
            if not isinstance(item, Mapping):
                continue
            pool = item.get('backend_pool_id') or item.get('pool')
            model = item.get('model_id') or item.get('model')
            if not (isinstance(pool, str) and pool.strip()
                    and isinstance(model, str) and model.strip()):
                continue
            entry = match_executor_profile(executors, pool, model, mode='ask')
            if not isinstance(entry, Mapping):
                continue
            modes = entry.get('modes')
            if not isinstance(modes, (list, tuple)) or 'ask' not in modes:
                continue
            if entry.get('declared_readonly') is True:
                continue
            try:
                validate_executor_model_identity(entry, model)
            except DispatchProfileError:
                continue
            return 'plan_profile_not_readonly', 'profile is not readonly'
    return 'plan_seat_unavailable', 'no eligible PLAN seat'


def _resolve_plan_seat(args, context) -> dict:
    """Resolve the single read-only PLAN seat through the shared allocator."""
    effective = context['effective']
    adv_keys = ('audit_quorum_shortage_strategy', 'quorum_shortage_min_reviewers',
                'quorum_shortage_min_supervisors', 'degraded_audit_fallback_tiers',
                'advisory_seats_enabled', 'advisory_seat_count')
    adv_kw = dict(context.get('advisory_policy_kwargs') or (
        {k: effective[k] for k in adv_keys if k in effective} if isinstance(effective, Mapping) else {}))
    extra_kw = {**(context.get('p1_policy_kwargs') or {}), **adv_kw,
                **{k: context[k] for k in ('prior_exec_deficits', 'prior_audit_deficits') if context.get(k) is not None}}
    if isinstance(effective, Mapping) and effective.get('online_calibration_policy') is not None:
        extra_kw['online_calibration_policy'] = effective['online_calibration_policy']
    return select_seats(
        context['root'], models=(context['scan'] or {}).get('models'),
        selection_policy=context['config_view']['selection_policy'],
        executors=context['executors'], exec_roles=(), audit_roles=('PLAN',),
        author_families=context['author_families'], now_ts=context['now_ts'],
        refresh_stale=context['refresh_stale'], ttl_seconds=context['ttl_seconds'],
        evidence_policy=context['dispatch_policy'], quota_evidence=context['quota'],
        prior_pool_usage=context['prior_usage'],
        enforce_exec_le_audit_default=context['enforce_exec_le_audit_default'],
        prior_audit_usage=context['prior_audit'],
        pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        max_credit_multiplier=context.get('max_credit_multiplier'),
        active_cooldowns=context['active_cooldowns'], quota_low_pools=context['quota_low_pools'],
        pool_coverage_probe=True, probe_budget=context['probe_budget'],
        probe_budget_state=context['probe_budget_state'], public_prior=context['public_prior'],
        explicit_now_ts=context['explicit_now_ts'], eligible_exec_roles=(), min_exec_rank=1,
        purpose='plan', recent_records=context['recent_records'],
        project_id=context['project_id'], failed_attempts=(), **extra_kw)


def _plan_assignment(selection) -> tuple[dict | None, dict | None]:
    """Read PLAN identity from audit_assignments, cross-checking audit_seats."""
    if not isinstance(selection, Mapping) or selection.get('ok') is not True:
        return None, None
    allocation = selection.get('allocation')
    assignments = (allocation.get('audit_assignments')
                   if isinstance(allocation, Mapping) else None)
    assignment = assignments.get('PLAN') if isinstance(assignments, Mapping) else None
    row = next((item for item in (selection.get('audit_seats') or ())
                if isinstance(item, Mapping) and item.get('role') == 'PLAN'), None)
    if isinstance(assignment, Mapping):
        pool = assignment.get('backend_pool_id') or assignment.get('pool')
        model = assignment.get('model_id') or assignment.get('model')
        family = assignment.get('origin_family') or assignment.get('family')
        if not all(isinstance(value, str) and value.strip()
                   for value in (pool, model, family)):
            return None, None
        if isinstance(row, Mapping) and (
                row.get('pool'), row.get('model'), row.get('family')) != (
                    pool, model, family):
            return None, None
        seat = dict(row) if isinstance(row, Mapping) else {}
        seat.update({'role': 'PLAN', 'pool': pool, 'model': model, 'family': family})
        for key in ('profile_id', 'tier', 'credit_multiplier', 'cost_source'):
            if seat.get(key) is None and assignment.get(key) is not None:
                seat[key] = assignment.get(key)
        return seat, assignment
    if isinstance(row, Mapping):
        pool, model, family = row.get('pool'), row.get('model'), row.get('family')
        if not all(isinstance(value, str) and value.strip()
                   for value in (pool, model, family)):
            return None, None
        seat = dict(row)
        seat.update({'role': 'PLAN', 'pool': pool, 'model': model, 'family': family})
        return seat, None
    return None, None


def _plan_profile(executors, seat) -> tuple[dict | None, str | None, str | None]:
    entry = match_executor_profile(
        executors, seat['pool'], seat['model'], mode='ask')
    if entry is None:
        return None, 'plan_profile_unavailable', 'no readable ask profile'
    modes = entry.get('modes')
    if not isinstance(modes, (list, tuple)) or 'ask' not in modes:
        return None, 'plan_profile_not_ask', 'profile does not declare ask mode'
    if entry.get('declared_readonly') is not True:
        return None, 'plan_profile_not_readonly', 'profile is not readonly'
    try:
        validate_executor_model_identity(entry, seat['model'])
    except DispatchProfileError as error:
        return None, 'plan_profile_identity_mismatch', str(error)
    return entry, None, None


def _outcome_state(outcome, patterns, expected_model) -> dict:
    """Classify a launched outcome from exit_code and semantic state."""
    if not isinstance(outcome, Mapping):
        return {'reply': '', 'exit_code': None, 'error_code': 'outcome_invalid',
                'semantic_state': 'failed', 'ok': False, 'duration_ms': None,
                'timed_out': False}
    reply = outcome.get('reply_text', '')
    if not isinstance(reply, str):
        reply = ''
    semantic = evaluate_semantic_state(outcome, patterns)
    exit_code = outcome.get('exit_code')
    error_code = outcome.get('error_code')
    observed_raw = outcome.get('observed_model_id')
    observed = (observed_raw.strip()
                if isinstance(observed_raw, str) and observed_raw.strip() else None)
    if observed is not None and observed != expected_model:
        semantic = 'observed_model_mismatch'
        error_code = error_code or f'observed_model_mismatch:{observed}'
    elif not reply.strip() and semantic == 'ok':
        semantic = 'semantic_error'
        error_code = error_code or 'empty_reply'
    ok = exit_code == 0 and semantic == 'ok' and bool(reply.strip())
    timed_out = bool(outcome.get('killed_tree') or outcome.get('stall_reason')
                     or 'timeout' in str(error_code or '').lower())
    return {'reply': reply, 'exit_code': exit_code, 'error_code': error_code,
            'semantic_state': semantic, 'ok': ok,
            'duration_ms': outcome.get('duration_ms'), 'timed_out': timed_out}


def _emit_telemetry(context, seat, *, state, token_usage, cost_estimate,
                    dispatch_id, cancelled=None) -> None:
    if context.get('no_record_usage'):
        return
    estimate_source = (cost_estimate or {}).get('cost_source')
    cost_source = seat.get('cost_source') or (
        estimate_source if estimate_source not in (None, 'unknown') else None)
    from synodx.storage.analytics.analytics_task_cost import extract_review_task_context
    args = context.get('args')
    task_id, stage_id = extract_review_task_context(
        args, root=context.get('root'), plan_id=getattr(args, 'plan_id', None))
    eff = context.get('effective') if isinstance(context.get('effective'), Mapping) else {}
    try:
        record_dispatch_telemetry(
            context['root'], pool=seat['pool'], model=seat['model'], role='PLAN',
            ok=state['ok'], semantic_state=state['semantic_state'],
            error_code=state['error_code'], timed_out=state['timed_out'],
            duration_ms=state['duration_ms'],
            credit_multiplier=seat.get('credit_multiplier'),
            initial_role='PLAN', escalated=False, dispatch_id=dispatch_id,
            attempt_index=1, now_ts=context['now_ts'],
            project_id=context['project_id'],
            anchor_id=getattr(args, 'anchor_id', None),
            origin_family=seat.get('family'), token_usage=token_usage,
            cost_estimate=cost_estimate, cost_source=cost_source,
            policy_digest=context['policy_digest'], source_kind='cli_dispatch',
            slice_id=getattr(args, 'slice_id', None),
            task_terminal=True, cancelled=cancelled,
            cost_balance_mode=eff.get('cost_balance_mode'),
            task_id=task_id, stage_id=stage_id or 'plan_draft', tier=seat.get('tier'))
    except (OSError, ValueError):
        pass


def _policy_summary(context, selection) -> dict:
    effective = context['effective']
    bundle = context.get('policy_bundle') or {}
    return {
        'digest': context['policy_digest'],
        'policy_path': context.get('policy_path'),
        'cost_balance_mode': effective.get('cost_balance_mode'),
        'cost_quota_policy_digest': bundle.get('policy_digest'),
        'cost_quota_policy_source': bundle.get('source'),
        'probe_budget': selection.get('probe_budget'),
        'cost_routing': selection.get('cost_routing'),
    }


def _draft_receipt(context, seat, prompt_info, execution, output_info,
                   token_usage, cost_estimate, selection) -> dict:
    ok = execution['ok']
    allocation = selection.get('allocation')
    routing = selection.get('package_routing')
    if routing is None and isinstance(allocation, Mapping):
        routing = allocation.get('package_routing')
    return {
        'schema': _DRAFT_SCHEMA,
        'status': 'drafted' if ok else 'draft_failed',
        'project_root': str(context['root']), 'read_only': True,
        'plan_seat': {key: seat.get(key) for key in (
            'role', 'pool', 'model', 'family', 'tier', 'profile_id')},
        'identity': {'pool': seat.get('pool'), 'model': seat.get('model'),
                     'family': seat.get('family')},
        'policy_digest': context['policy_digest'],
        'policy_summary': _policy_summary(context, selection),
        'project_id': context['project_id'], 'prompt': prompt_info,
        'output': {**output_info, 'exit_code': execution['exit_code'],
                   'error_code': execution['error_code'],
                   'semantic_state': execution['semantic_state']},
        'token_usage': token_usage, 'cost_estimate': cost_estimate,
        'package_routing': routing, 'probe_budget': selection.get('probe_budget'),
        'cost_routing': selection.get('cost_routing'),
        'quota_evidence': context.get('quota_info'),
        'votes': [], 'approval': None,
    }


def _write_or_describe_output(args, execution) -> dict:
    reply = execution['reply']
    if execution['ok']:
        output_path = Path(args.output)
        write_reply(output_path, reply)
        raw = output_path.read_bytes()
        file_name = str(output_path)
    else:
        raw = reply.encode('utf-8')
        file_name = None
    return {'file': file_name, 'bytes': len(raw),
            'sha256': hashlib.sha256(raw).hexdigest()}


def quota_retry_limit(cost, limit):
    """An unknown original cost never authorizes an implicit paid upgrade."""
    if cost is None:
        return limit if limit is not None else 0
    return min(cost, limit) if limit is not None else cost


def run_plan_draft(args, context=None) -> tuple[dict, int]:
    """Execute the read-only draft lifecycle and return ``(receipt, code)``."""
    conflicts = conflicting_args(args)
    if conflicts:
        return _error_receipt(
            'plan_draft_arg_conflict',
            'plan-draft is mutually exclusive with write/audit args', conflicts), 2
    if not isinstance(context, Mapping):
        return _error_receipt(
            'plan_draft_context_missing', 'plan-draft requires injected context'), 2
    prompt = load_task_prompt(args.task_file)
    from synodx.policy.routing.selection_audit_and_roles import normalize_audit_capability_policy
    policy = normalize_audit_capability_policy(context['effective'].get('audit_capability_policy'))
    budget = policy['audit_max_failover_attempts'] if policy['audit_auto_failover_enabled'] else 0
    failures, last = [], None
    for _ in range(budget + 1):
        receipt, code = _draft_attempt(args, context, prompt)
        if last and 'plan_seat' not in receipt:
            previous = last[0]
            previous['replacement_hold'] = receipt.get('code', 'plan_seat_unavailable')
            return last
        if failures:
            receipt['failover_attempts'] = list(failures)
        last = receipt, code
        if not code or not receipt.get('quota_failover_eligible') or len(failures) >= budget:
            return last
        seat = receipt['plan_seat']
        failures.append(dict(seat=seat, output=receipt['output'], dispatch_id=receipt['dispatch_id']))
        limit = context.get('max_credit_multiplier')
        from synodx.storage.ledgers.store_project_capability_matrix import load_project_known_quota
        known = load_project_known_quota(context['root'])
        if known.get((seat['pool'], seat['model']), {}).get('quota_exhausted') is not True:
            receipt['replacement_hold'] = 'quota_isolation_unverified'
            return last
        cost = receipt.get('credit_multiplier')
        available = [row for row in context['executors'] if row.get('pool') and row['pool'] != seat['pool']]
        context = dict(context, executors=available, max_credit_multiplier=quota_retry_limit(cost, limit),
                       probe_budget=0)
    return last


def _draft_attempt(args, context, prompt):
    selection = _resolve_plan_seat(args, context)
    if not isinstance(selection, Mapping) or selection.get('ok') is not True:
        code, message = _unavailable_plan_seat_error(
            selection, context.get('executors'))
        return _error_receipt(code, message), 1
    seat, _assignment = _plan_assignment(selection)
    if seat is None:
        return _error_receipt('plan_seat_unavailable', 'no eligible PLAN seat'), 1
    entry, error_code, message = _plan_profile(context['executors'], seat)
    if entry is None:
        return _error_receipt(error_code, message), 1
    runnable, capability = effective_entry(entry)
    if capability.get('status') == 'unsupported':
        return _error_receipt(
            'non_interactive_unsupported', 'profile refuses non-interactive run'), 1
    patterns = semantic_failure_patterns(runnable)
    options = {'evidence_policy': context['dispatch_policy']}
    if context.get('explicit_now_ts'):
        options['evidence_now_ts'] = int(context['now_ts'])
    dispatch_id = f'plan-{uuid.uuid4().hex[:12]}'
    try:
        outcome = run_declarative_executor(
            runnable, prompt, context['root'], **options)
    except Exception as error:
        failed = _outcome_state({}, patterns, seat['model'])
        failed.update(error_code=type(error).__name__, semantic_state='launch_error')
        token_usage, cost_estimate = context['attempt_usage_cost'](
            {}, seat, context['policy_bundle'])
        _emit_telemetry(
            context, seat, state=failed, token_usage=token_usage,
            cost_estimate=cost_estimate, dispatch_id=dispatch_id)
        raise
    token_usage, cost_estimate = context['attempt_usage_cost'](
        outcome if isinstance(outcome, Mapping) else {}, seat,
        context['policy_bundle'])
    execution = _outcome_state(outcome, patterns, seat['model'])
    _emit_telemetry(
        context, seat, state=execution, token_usage=token_usage,
        cost_estimate=cost_estimate, dispatch_id=dispatch_id)
    output_info = _write_or_describe_output(args, execution)
    receipt = _draft_receipt(
        context, seat, prompt_record(prompt, args.task_file), execution,
        output_info, token_usage, cost_estimate, selection)
    if isinstance(outcome, Mapping):
        receipt["output"].update({k: outcome[k] for k in ("upstream_error", "quota_isolation",
                                  "fault_kind", "stop_reason", "qualified_stop_proven") if k in outcome})
        if (not execution["ok"] and execution["semantic_state"] == "failed"
                and (outcome.get("quota_isolation") or {}).get("state") == "blocked"
                and outcome.get("qualified_stop_proven") is True and not outcome.get("cancelled")
                and not outcome.get("mutating_tool_calls") and not outcome.get("denied_mutating_tool_calls")
                and not outcome.get("denied_sensitive_read_calls") and outcome.get("telemetry_complete") is not False):
            receipt.update(quota_failover_eligible=True, dispatch_id=dispatch_id,
                           credit_multiplier=seat.get("credit_multiplier"))
    return receipt, 0 if execution['ok'] else 1
