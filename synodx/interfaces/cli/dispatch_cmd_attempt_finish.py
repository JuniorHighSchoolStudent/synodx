"""Extracted submodule ``dispatch_cmd_attempt_finish`` from ``dispatch_command.py``."""

import copy
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_effective_dispatch_ttl,
    with_dispatch_evidence_defaults,
)
from synodx.storage.analytics.dispatch_analytics import finalize_dispatch_telemetry_task
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint,
    effective_entry,
    match_executor_profile,
    semantic_failure_patterns,
    validate_executor_model_identity,
)
from synodx.orchestration.dispatch.dispatch_prompt import reply_record, write_reply
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor

from synodx.interfaces.cli.dispatch_cmd_constants import _adapt_packaged_patch_runnable
from synodx.interfaces.cli.dispatch_cmd_holds import (
    _accepts_keyword,
    _attempt_launch_record,
    _effective_ts,
    _post_invocation_evidence,
    _record_attempt_post,
)
from synodx.interfaces.cli.dispatch_cmd_plan_binding import (
    _accumulate_family,
    _attempt_usage_cost,
    _decision_for,
    _finalize_taint,
    _resolve_dispatch_semantic_titles,
    _trace_entry,
)
from synodx.interfaces.cli.dispatch_cmd_plan_draft import (
    _actual_cost_value,
    _apply_executor_token_cap,
)
from synodx.interfaces.cli.dispatch_cmd_attempt_prep import (
    _execution_block,
    _maybe_auto_gc,
    _pre_record,
    _record_explicit_verification,
)


def _finish_selected_attempt(receipt, state, selection, attempt_id,
                             attempt_out=None, *, max_tokens=None,
                             step_now_ts=None):
    exec_seat = selection['exec_seats'][0]
    if not isinstance(attempt_out, dict):
        attempt_out = {}
    receipt, code = _finish(
        state['args'], state['root'], receipt, selection, state['prompt'],
        state['policy'], state['executors'], auth_prompt=state['task_prompt'],
        attempt_id=attempt_id, attempt_out=attempt_out,
        policy_bundle=state['policy_bundle'], max_tokens=max_tokens,
        step_now_ts=step_now_ts, exec_root=state.get('exec_root'),
        cascade_policy=state.get('cascade_policy'),
        effective=state.get('effective'),
        task_trait=state.get('task_trait'))
    token_usage, cost_estimate = _attempt_usage_cost(
        attempt_out.get('outcome'), exec_seat, state['policy_bundle'])
    receipt['token_usage'] = token_usage
    receipt['cost_estimate'] = cost_estimate
    if attempt_out.get('task_status') == 'non_interactive_unsupported':
        receipt['scheduling_decision'] = {
            **receipt['scheduling_decision'], 'why': 'non_interactive_unsupported'}
    return receipt, code, attempt_out, exec_seat, token_usage, cost_estimate


def _finish_timed_attempt(receipt, state, selection, attempt_id, attempt_out, *,
                          max_tokens=None, step_now_ts=None):
    attempt_started_at_ms = int(time.time() * 1000)
    result = _finish_selected_attempt(
        receipt, state, selection, attempt_id, attempt_out,
        max_tokens=max_tokens, step_now_ts=step_now_ts)
    attempt_finished_at_ms = max(attempt_started_at_ms, int(time.time() * 1000))
    return (*result, attempt_started_at_ms, attempt_finished_at_ms)


def _record_attempt_completion(receipt, plan, state, selection, step_roles,
                               attempt_index, now_ts, exec_seat, code,
                               token_usage, cost_estimate,
                               include_evidence=False, total_steps=None,
                               record_post=True, accumulate_family=True,
                               attempt_started_at_ms=None,
                               attempt_finished_at_ms=None):
    if accumulate_family:
        _accumulate_family(state['cumulative_exec_families'], exec_seat)
    if record_post:
        project_id = state.get('project_id')
        task_terminal = bool(code == 0 or (
            total_steps is not None and attempt_index == total_steps))
        titles = _resolve_dispatch_semantic_titles(
            state['root'], state['args'],
            wp_id=getattr(state['args'], 'wp_id', None),
            slice_id=getattr(state['args'], 'slice_id', None),
            plan_id=state.get('plan_id'),
            plan_anchor_digest=state.get('plan_anchor_digest'))
        repeated_model_failure = any(
            isinstance(row, Mapping)
            and row.get('pool') == exec_seat.get('pool')
            and row.get('model') == exec_seat.get('model')
            and row.get('status') == 'failed'
            for row in receipt.get('escalation_trace') or ())
        renewal = receipt.get('evidence_renewal')
        mismatch = (isinstance(renewal, Mapping)
                    and renewal.get('reason') == 'observed_model_mismatch')
        finish_now_ts = (
            now_ts if getattr(state['args'], 'now_ts', None) is not None
            else max(int(now_ts), int(time.time())))
        _record_attempt_post(
            state['args'], state['root'], exec_seat, receipt['execution'],
            current_role=(exec_seat.get('role') or step_roles[0]),
            plan=plan, dispatch_id=receipt['dispatch_id'],
            attempt_index=attempt_index, finish_ts=finish_now_ts,
            allocation=selection.get('allocation'), token_usage=token_usage,
            cost_estimate=cost_estimate,
            scheduling_decision=receipt.get('scheduling_decision'),
            project_id=project_id,
            policy_bundle=state['policy_bundle'],
            policy_digest=state.get('policy_digest'),
            source_kind='cli_dispatch', wp_id=getattr(state['args'], 'wp_id', None),
            plan_id=state.get('plan_id'),
            plan_anchor_digest=state.get('plan_anchor_digest'),
            task_terminal=task_terminal, cancelled=False, semantic_titles=titles,
            record_cooldown=not repeated_model_failure,
            verification=receipt.get('verification'), mismatch=mismatch,
            task_trait=state.get('task_trait'),
            executor_fingerprint=receipt.get('executor_fingerprint'),
            attempt_started_at_ms=attempt_started_at_ms,
            attempt_finished_at_ms=attempt_finished_at_ms)
    trace = _trace_entry(attempt_index, exec_seat, receipt, code,
                         include_evidence=include_evidence)
    receipt['escalation_trace'].append(trace)
    _finalize_taint(receipt, selection, state['cumulative_exec_families'])
    return trace


def _hold_terminal_result(root, args, receipt, selection, hold, attempt_index,
                          chosen_effective, anchor_intent, recent_records,
                          policy_bundle, cumulative, task_trait=None):
    if isinstance(selection, Mapping) and 'selection_diagnostics' in selection:
        receipt['selection_diagnostics'] = copy.deepcopy(
            selection.get('selection_diagnostics'))
    receipt['scheduling_decision'] = _decision_for(
        f"hold:{hold.get('code')}", selection, chosen_effective,
        anchor_intent, recent_records, args, policy_bundle,
        receipt.get('warnings'), task_trait=task_trait)
    _finalize_taint(receipt, selection, cumulative)
    if attempt_index > 1 and not getattr(args, 'no_record_usage', False):
        try:
            finalize_dispatch_telemetry_task(
                root, source_kind='cli_dispatch', dispatch_id=receipt['dispatch_id'],
                attempt_index=None,
                error_code=str(hold.get('code') or 'escalation_hold'))
        except Exception:
            pass
    return {**receipt, 'status': 'hold', 'hold': hold}, 1


def _run_task(exec_seat, executors, prompt, root, policy, before_run=None, args=None,
              auth_prompt=None, attempt_id=None, attempt_out=None,
              max_tokens=None, step_now_ts=None, exec_root=None) -> dict:
    entry = match_executor_profile(executors, exec_seat['pool'], exec_seat['model'], mode='work')
    validate_executor_model_identity(entry, exec_seat['model'])
    exec_fp = compute_executor_fingerprint(entry, mode='work')
    runnable, capability = effective_entry(entry)
    patterns = semantic_failure_patterns(runnable)
    invoked_at = _effective_ts(args, step_now_ts=step_now_ts)
    if capability['status'] == 'unsupported':
        return {'status': 'non_interactive_unsupported', 'entry': runnable,
                'capability': capability, 'patterns': patterns,
                'invoked_at': invoked_at,
                'completed_at': _effective_ts(
                    args, min_ts=invoked_at, step_now_ts=step_now_ts),
                'executor_fingerprint': exec_fp}
    original = runnable
    task_prompt_for_auth = auth_prompt if auth_prompt is not None else prompt
    runnable, exec_root = _adapt_packaged_patch_runnable(
        runnable, task_prompt_for_auth, root, args=args,
        declared_write_set=getattr(args, '_resolved_declared_write_set', None),
        exec_root=exec_root)
    verify_handled = _executor_handles_verify(runnable)
    runnable = _apply_executor_token_cap(runnable, max_tokens)
    recorded = before_run() if before_run is not None else None
    dispatch_policy, _meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    options = {'evidence_policy': dispatch_policy}
    if _accepts_keyword(run_declarative_executor, 'evidence_root'):
        options['evidence_root'] = root
    if _accepts_keyword(run_declarative_executor, 'invalidation_tier'):
        options['invalidation_tier'] = 'verified_isolated_write'
    if attempt_id and _accepts_keyword(run_declarative_executor, 'attempt_launch_record'):
        options['attempt_launch_record'] = _attempt_launch_record(attempt_id, exec_root, root)
    if (getattr(args, 'now_ts', None) is not None
            and _accepts_keyword(run_declarative_executor, 'evidence_now_ts')):
        options['evidence_now_ts'] = int(
            step_now_ts if step_now_ts is not None else args.now_ts)
    if isinstance(attempt_out, dict):
        attempt_out['started'] = True
    if not getattr(args, 'working_tree_audit', False):
        from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
        try:
            live_eff = load_effective_config(
                root,
                global_config_path=getattr(args, 'global_config', None),
                project_config_path=getattr(args, 'project_config', None),
            )['effective']
        except (LayeredConfigError, OSError, ValueError):
            raise RuntimeError('config_unavailable') from None
        if live_eff.get('mode') != 'active':
            raise RuntimeError('project_observe_only')
    outcome = run_declarative_executor(runnable, prompt, exec_root, **options)
    task = {'status': 'dispatched', 'outcome': outcome, 'capability': capability,
            'patterns': patterns, 'pool_usage_recorded': recorded,
            'invoked_at': invoked_at,
            'completed_at': _effective_ts(
                args, min_ts=invoked_at, step_now_ts=step_now_ts),
            'executor_fingerprint': exec_fp,
            'verify_handled_by_executor': verify_handled}
    if runnable is not original or Path(exec_root) != Path(root):
        task['adapted_workspace'] = str(exec_root)
    return task


def _executor_handles_verify(runnable) -> bool:
    """True when the packaged executor already ran the forwarded verify command."""
    if not isinstance(runnable, dict):
        return False
    boundary = runnable.get('capability_boundary')
    if not (isinstance(boundary, Mapping)
            and boundary.get('execution_style') == 'packaged_context_patch_apply'):
        return False
    argv = runnable.get('argv_template')
    return isinstance(argv, (list, tuple)) and '--verify-cmd' in argv


def _finish(args, root, receipt, selection, prompt, policy, executors,
            auth_prompt=None, attempt_id=None, attempt_out=None,
            policy_bundle=None, max_tokens=None, step_now_ts=None,
            exec_root=None, cascade_policy=None, task_trait=None,
            effective=None) -> tuple[dict, int]:
    exec_seat = selection['exec_seats'][0]
    pools = [seat['pool'] for seat in selection['audit_seats']]
    task = _run_task(exec_seat, executors, prompt, root, policy,
                     lambda: _pre_record(args, root, exec_seat, pools,
                                         selection=selection, attempt_id=attempt_id,
                                         effective=effective), args=args,
                     auth_prompt=auth_prompt, attempt_id=attempt_id,
                     attempt_out=attempt_out, max_tokens=max_tokens,
                     step_now_ts=step_now_ts, exec_root=exec_root)
    outcome = task.get('outcome')
    if isinstance(attempt_out, dict):
        attempt_out['outcome'] = outcome
        attempt_out['task_status'] = task.get('status')
        _, cost_estimate = _attempt_usage_cost(
            outcome, exec_seat, policy_bundle)
        attempt_out['cost_usd'] = _actual_cost_value(cost_estimate)
    receipt['execution'] = _execution_block(task, exec_seat)
    receipt['executor_fingerprint'] = task.get('executor_fingerprint')
    exec_stop_proven = bool(receipt['execution'].get('qualified_stop_proven', False))
    receipt['execution']['executor_qualified_stop_proven'] = exec_stop_proven
    if 'adapted_workspace' in task:
        receipt['adapted_workspace'] = task['adapted_workspace']
    reply = outcome.get('reply_text', '') if outcome else ''
    if task['status'] == 'non_interactive_unsupported':
        if args.output is not None:
            write_reply(args.output, reply)
        receipt['output'] = reply_record(reply, args.output)
        receipt.update(status='non_interactive_unsupported', pool_usage_recorded={'recorded': False})
        return receipt, 2
    receipt['status'] = 'dispatched'
    receipt['pool_usage_recorded'] = task['pool_usage_recorded'] or {'recorded': False}
    semantic_ok = receipt['execution']['semantic_state'] == 'ok'
    dispatch_policy, _policy_meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
        getattr(args, 'evidence_ttl_seconds', None), policy,
        'verified_isolated_write')
    invoked_at = task.get('invoked_at')
    if invoked_at is None:
        invoked_at = _effective_ts(args, step_now_ts=step_now_ts)
    completed_at = task.get('completed_at')
    if completed_at is None:
        completed_at = _effective_ts(
            args, min_ts=invoked_at, step_now_ts=step_now_ts)
    renewal, invalidation = _post_invocation_evidence(
        root, pool=exec_seat.get('pool'), model=exec_seat.get('model'),
        tier='verified_isolated_write', outcome=outcome,
        semantic_state=receipt['execution']['semantic_state'], verdict_ok=True,
        policy=policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=task.get('executor_fingerprint'))
    receipt['evidence_renewal'] = renewal
    receipt.pop('evidence_invalidation', None)
    if invalidation is not None:
        invalidation = {**invalidation, 'pool': exec_seat['pool'],
                        'model': exec_seat['model']}
        receipt['evidence_invalidation'] = invalidation
    mismatch = renewal.get('reason') == 'observed_model_mismatch'
    verify_handled = bool(task.get('verify_handled_by_executor'))
    if verify_handled or (semantic_ok and not mismatch):
        _record_explicit_verification(
            args, receipt, root, verify_handled_by_executor=verify_handled,
            executor_outcome=outcome, exec_root=exec_root)
    verify_rec = receipt.get('verification')
    verify_timed_out = bool(
        isinstance(verify_rec, Mapping) and verify_rec.get('timed_out'))
    verify_stop_proven = bool(
        isinstance(verify_rec, Mapping) and verify_rec.get('stop_proven'))
    receipt['execution']['qualified_stop_proven'] = bool(
        exec_stop_proven and (not verify_timed_out or verify_stop_proven))
    verify_failed = (isinstance(verify_rec, Mapping)
                     and verify_rec.get('status') == 'failed')
    escalate_verify = bool((cascade_policy or {}).get(
        'escalate_on_verify_failure', True))
    _update_finish_scheduling_decision(
        receipt, semantic_ok, verify_rec, task_trait,
        task.get('executor_fingerprint'))
    if args.output is not None:
        try:
            write_reply(args.output, reply)
        except OSError as err:
            setattr(err, 'evidence_renewal', renewal)
            if invalidation is not None:
                setattr(err, 'evidence_invalidation', invalidation)
            raise
    receipt['output'] = reply_record(reply, args.output)
    if semantic_ok and not mismatch and not (verify_failed and escalate_verify):
        receipt['auto_gc'] = _maybe_auto_gc(root)
        return receipt, 0
    return receipt, 2


def _update_finish_scheduling_decision(receipt, semantic_ok, verify_rec,
                                       task_trait, executor_fingerprint) -> None:
    decision = receipt.get('scheduling_decision')
    if not isinstance(decision, dict):
        return
    decision.update({
        'task_trait': task_trait,
        'invocation_ok': bool(semantic_ok),
        'verification_ok': (None if not isinstance(verify_rec, Mapping)
                            else verify_rec.get('status') == 'passed'),
        'executor_fingerprint': executor_fingerprint,
    })
