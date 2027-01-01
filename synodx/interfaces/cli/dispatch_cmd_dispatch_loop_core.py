"""Extracted submodule ``dispatch_cmd_dispatch_loop_core`` from ``dispatch_command.py``."""

import time
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.dispatch_prompt import load_task_prompt, prompt_record
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats
from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set
from synodx.policy.routing.user_selection_policy import normalize_cascade_routing_policy
from synodx.orchestration.dispatch import escalation_handoff as _eh, escalation_workspace as _ew
from synodx.orchestration.dispatch.ephemeral_worktree import open_ephemeral_worktree
from synodx.orchestration.dispatch.working_tree_audit import reject_working_tree_output_collision

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _extract_packaged_write_set,
    _extract_packaged_write_set_raw,
    _resolve_probe_budget,
    _resolve_work_workspace,
)
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _base_receipt,
    _load_active_cooldowns,
    _load_executors,
    _prior_pool_usage,
    _quorum_hold,
    _receipt_extras,
    _resolve_quota,
    _scan_project,
    _sync_cli_matrix,
    _use_global_executor_fallbacks,
    _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_cmd_holds import (
    _execution_claim_hold,
    _load_policy_context,
    _next_now_ts,
    _recent_telemetry,
    _selection_hold,
)
from synodx.interfaces.cli.dispatch_cmd_plan_binding import (
    _attempt_not_started,
    _decision_for,
    _load_execution_anchor,
    _precheck_trellis_manifest_write_set,
    _reset_attempt_evidence,
    _resolve_approved_plan_binding,
)
from synodx.interfaces.cli.dispatch_cmd_package_select import _package_request_kwargs
from synodx.interfaces.cli.dispatch_cmd_local_targets import (
    _free_first_conflict_hold,
    _repo_rel_if_confined,
    _resolve_actual_read_path,
    _trellis_dispatch_inputs,
)
from synodx.interfaces.cli.dispatch_cmd_plan_draft import (
    _actual_cost_value,
    _attempt_trial_inputs,
    _config_view_for_args,
    _dispatch_root,
    _initialize_dispatch_plan,
    _prepare_dispatch_l2_snapshot,
    _public_l2_attempt_summary,
    _settle_attempt_l2,
    _snapshot_max_tokens,
    _sync_l2_trial_receipt,
)
from synodx.interfaces.cli.dispatch_cmd_attempt_prep import (
    _build_dispatch_role_steps,
    _build_dispatch_state,
    _record_selection_summary,
)
from synodx.interfaces.cli.dispatch_cmd_attempt_finish import (
    _finish_timed_attempt,
    _hold_terminal_result,
    _record_attempt_completion,
)
from synodx.interfaces.cli.dispatch_cmd_escalation_prep import (
    _apply_selected_attempt,
    _attempt_selection,
    _handle_attempt_failure,
    _maybe_capture_baseline_state,
    _selection_hold_transition,
    _settle_unsettled_l2,
    _sync_package_round_floors,
)


def _apply_prompt_write_set_fallback(args, receipt, task_prompt, resolved_ws):
    if resolved_ws is not None:
        return resolved_ws, resolved_ws
    raw_prompt_ws = _extract_packaged_write_set_raw(task_prompt)
    prompt_ws = _extract_packaged_write_set(task_prompt)
    plan_ws = list(raw_prompt_ws) if raw_prompt_ws else None
    if prompt_ws:
        resolved_ws = list(prompt_ws)
        receipt['declared_write_set'] = list(resolved_ws)
        receipt['declared_write_set_source'] = 'task_prompt'
        setattr(args, '_resolved_declared_write_set', list(resolved_ws))
    return resolved_ws, plan_ws


def _bind_dispatch_review(root, args, effective, plan_ws, trait, receipt, config_view, audit_roles, quorum):
    from synodx.interfaces.cli.dispatch_working_tree_scope import (
        verify_ordinary_dispatch_plan_approval,
    )
    if getattr(args, "review_metadata", None) is not None:
        from synodx.interfaces.cli.dispatch_review_metadata import bind_package_policy, review_route
        route = review_route(root, args, effective, plan_ws, trait=trait)
        if not route["ok"] or route["action"] != "dispatch":
            return config_view, audit_roles, quorum, None, None, route
        config_view, audit_roles, quorum = bind_package_policy(
            args, receipt, route, effective, plan_ws, config_view)
        args.plan_id = route["review_metadata"]["parent_plan_id"]
        args.plan_anchor_digest = route["review_metadata"]["parent_plan_sha256"]
    plan_id, plan_anchor_digest, plan_hold = verify_ordinary_dispatch_plan_approval(
        root, args, effective, plan_ws, task_trait=trait,
    )
    if plan_hold is None:
        from synodx.interfaces.cli.dispatch_review_metadata import require_bound_wave
        plan_hold = require_bound_wave(root, args, plan_id, plan_ws)
    return config_view, audit_roles, quorum, plan_id, plan_anchor_digest, plan_hold


def _dispatch(args) -> tuple[dict, int]:
    root = _dispatch_root(args)
    if args.sync_matrix:
        _sync_cli_matrix(root)
    config_view = _config_view_for_args(root, args)
    effective = config_view['effective']
    cascade_policy = normalize_cascade_routing_policy(
        effective.get('cascade_routing_policy'))
    project_id = resolve_telemetry_project_id(root, config_view=config_view)
    probe_budget = _resolve_probe_budget(args, effective)
    policy = resolve_evidence_policy(effective)
    dispatch_policy, policy_meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    actual_task = _resolve_actual_read_path(args.task_file, root)
    task_prompt = load_task_prompt(actual_task)
    exec_root = _resolve_work_workspace(
        task_prompt, root, getattr(args, 'work_workspace', None))
    trellis_context, trellis_hint, prompt, materials = _trellis_dispatch_inputs(
        args, root, effective, task_prompt)
    audit_roles, quorum = resolve_audit_seats(config_view, explicit_roles=args.audit_roles)
    receipt = _base_receipt(args, root, quorum, prompt_record(prompt, _repo_rel_if_confined(actual_task, root)),
                            materials, policy, policy_meta)
    receipt['trellis_context'] = trellis_context
    cli_ws = _parse_cli_write_set(args)
    trellis_ws = _precheck_trellis_manifest_write_set(root, args, effective=effective)
    if cli_ws is not None and trellis_ws is not None and set(cli_ws) != set(trellis_ws):
        raise DispatchProfileError('write_set_metadata_conflict')
    (hold_result, plan, resolved_ws, cascade_plan, trait,
     floors) = _initialize_dispatch_plan(
        args, root, effective, task_prompt, trellis_context, trellis_hint,
        materials, receipt, cli_ws, trellis_ws, cascade_policy)
    if hold_result is not None:
        return hold_result
    resolved_ws, plan_ws = _apply_prompt_write_set_fallback(
        args, receipt, task_prompt, resolved_ws)
    if (not getattr(args, 'working_tree_audit', False)
            and effective.get('mode') != 'active'):
        hold = {'code': 'project_observe_only', 'message': 'project_observe_only',
                'gaps': ['project_observe_only']}
        return {**receipt, 'status': 'hold', 'hold': hold}, 1
    package_floor, eligible_roles = floors
    config_view, audit_roles, quorum, plan_id, plan_anchor_digest, plan_hold = _bind_dispatch_review(
        root, args, effective, plan_ws, trait, receipt, config_view, audit_roles, quorum)
    if plan_hold is not None:
        return {**receipt, 'status': 'hold', 'hold': plan_hold}, 1
    quota, quota_info = _resolve_quota(args, root)
    _receipt_extras(receipt, policy, quota_info)
    prior_usage, prior_audit, usage_source = _prior_pool_usage(args, root)
    receipt['prior_pool_usage'] = {'source': usage_source, 'counts': dict(prior_usage)}
    policy_bundle, quota_low_pools = _load_policy_context(root, config_view)
    recent_records = _recent_telemetry(root)
    anchor_intent, anchor_hold = _load_execution_anchor(args, root, receipt)
    if anchor_hold is not None:
        receipt['scheduling_decision'] = _decision_for(
            f"hold:{anchor_hold['code']}", None, effective, anchor_intent,
            recent_records, args, policy_bundle, task_trait=trait)
        return {**receipt, 'status': 'hold', 'hold': anchor_hold}, 1
    if args.audit_roles is None and quorum.get('gaps'):
        receipt['scheduling_decision'] = _decision_for(
            'hold:quorum_undeclared', None, effective, anchor_intent,
            recent_records, args, policy_bundle, task_trait=trait)
        return _quorum_hold(receipt, quorum)
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    package_kwargs = _package_request_kwargs(
        args, task_prompt, plan, effective, recent_records,
        min_exec_rank=package_floor, eligible_exec_roles=eligible_roles,
        cascade_plan=cascade_plan, task_trait=trait, project_id=project_id)
    role_steps = _build_dispatch_role_steps(plan, package_kwargs, cascade_plan)
    now_ts = int(time.time()) if args.now_ts is None else args.now_ts
    state = _build_dispatch_state(
        root, config_view, effective, policy, dispatch_policy, policy_meta,
        prompt, task_prompt, executors, scan, audit_roles, quota, prior_usage,
        prior_audit, args, anchor_intent, recent_records, policy_bundle,
        quota_low_pools, probe_budget, now_ts, plan_id, plan_anchor_digest,
        package_kwargs, project_id, exec_root, resolved_ws, cascade_policy,
        cascade_plan, trait)
    if package_kwargs is not None:
        conflict = _free_first_conflict_hold(state, plan, task_prompt)
        if conflict is not None:
            receipt['scheduling_decision'] = _decision_for(
                f"hold:{conflict['code']}", None, effective, anchor_intent,
                recent_records, args, policy_bundle, task_trait=trait)
            return {**receipt, 'status': 'hold', 'hold': conflict}, 1
    receipt['l2_trial'] = {
        'applied': False, 'status': None, 'trial_id': None,
        'reservation_id': None, 'reserved_cost': None,
        'reason': None, 'attempts': [],
    }
    return _execute_dispatch_with_optional_sandbox(
        args, root, receipt, plan, role_steps, now_ts, state, resolved_ws)


def _execute_dispatch_with_optional_sandbox(args, root, receipt, plan,
                                            role_steps, now_ts, state,
                                            resolved_ws):
    parent_lid = getattr(args, '_parent_scheduler_lease_id', None)
    if parent_lid is not None:
        from synodx.orchestration.dispatch.wave_worktree_integrator import is_active_scheduler_lease_covering
        if not is_active_scheduler_lease_covering(root, parent_lid, resolved_ws):
            hold = {'code': 'scheduler_parent_lease_invalid', 'message': 'scheduler_parent_lease_invalid', 'gaps': ['scheduler_parent_lease_invalid']}
            return {**receipt, 'status': 'hold', 'hold': hold}, 1
        return _execute_sandbox_or_direct(args, root, receipt, plan, role_steps, now_ts, state, resolved_ws)
    from synodx.storage.ledgers.store_role_handshakes import scheduler_write_claim_scope
    with scheduler_write_claim_scope(root, resolved_ws) as hs_conflict:
        if hs_conflict is not None:
            hold = {
                'code': hs_conflict['code'],
                'message': hs_conflict['code'],
                'gaps': [hs_conflict['code']],
                'conflicting_handshake_id': hs_conflict.get('conflicting_handshake_id'),
            }
            return {**receipt, 'status': 'hold', 'hold': hold}, 1
        return _execute_sandbox_or_direct(
            args, root, receipt, plan, role_steps, now_ts, state, resolved_ws)


def _execute_sandbox_or_direct(args, root, receipt, plan, role_steps, now_ts,
                               state, resolved_ws):
    if not bool(getattr(args, 'ephemeral_worktree', False)):
        return _run_attempt_steps(receipt, plan, role_steps, now_ts, state)
    if getattr(args, 'work_workspace', None) is not None:
        raise DispatchProfileError('conflicting_ephemeral_worktree_flags')
    if not resolved_ws:
        raise DispatchProfileError('ephemeral_worktree_writeset_required')
    reject_working_tree_output_collision(root, resolved_ws, getattr(args, 'receipt', None), getattr(args, 'output', None))
    with open_ephemeral_worktree(root, resolved_ws) as session:
        state['exec_root'] = session['sandbox_root']
        receipt, final_code = _run_attempt_steps(
            receipt, plan, role_steps, now_ts, state)
        if final_code == 0:
            verify_rec = receipt.get('verification')
            if not isinstance(verify_rec, dict) or verify_rec.get('status') != 'passed':
                v_code = ('ephemeral_worktree_verification_failed'
                          if isinstance(verify_rec, dict)
                          else 'ephemeral_worktree_verification_required')
                receipt['ephemeral_worktree'] = {
                    'ok': False, 'applied': False, 'code': v_code,
                }
                hold = {'code': v_code, 'message': v_code, 'gaps': [v_code]}
                return {**receipt, 'status': 'hold', 'hold': hold}, 1
            harvest = session['harvest']()
            receipt['ephemeral_worktree'] = harvest
            if not harvest['ok']:
                hold = {
                    'code': harvest['code'],
                    'message': harvest['code'],
                    'gaps': [harvest['code']],
                }
                return {**receipt, 'status': 'hold', 'hold': hold}, 1
        else:
            receipt['ephemeral_worktree'] = {
                'ok': False, 'applied': False, 'reason': 'attempt_failed',
            }
        return receipt, final_code


def _run_attempt_steps(receipt, plan, role_steps, now_ts, state):
    root, effective = state['root'], state['effective']
    args = state['args']
    policy_bundle = state['policy_bundle']
    anchor_intent, recent_records = state['anchor_intent'], state['recent_records']
    cumulative = state['cumulative_exec_families']
    attempts, last_reason = [], None
    total_steps = len(role_steps)
    state['baseline_workspace_state'] = _maybe_capture_baseline_state(
        state, plan, total_steps)
    for attempt_index, step in enumerate(role_steps, 1):
        _reset_attempt_evidence(receipt)
        step_roles = (step,) if isinstance(step, str) else tuple(step)
        active_cooldowns = _load_active_cooldowns(root, now_ts)
        snapshot = _prepare_dispatch_l2_snapshot(state, root, now_ts)
        max_tokens = _snapshot_max_tokens(snapshot)
        attempt_summary = _public_l2_attempt_summary(attempt_index, snapshot)
        attempts.append(attempt_summary)
        if snapshot.get('applied') is not True:
            last_reason = snapshot.get('reason')
        _sync_l2_trial_receipt(receipt, attempts, last_reason)
        attempt_out = {}
        try:
            (chosen_view, chosen_effective,
             probe_budget) = _attempt_trial_inputs(
                snapshot, state['config_view'], effective,
                state['probe_budget'], args)
            _sync_package_round_floors(state)
            selection = _attempt_selection(
                state, step_roles, chosen_view, chosen_effective, probe_budget,
                now_ts, active_cooldowns, attempt_index,
                state['initial_author_families'] | cumulative)
            _record_selection_summary(receipt, selection)
            if 'package_routing' in selection:
                receipt['package_routing'] = selection['package_routing']
            hold = (_execution_claim_hold(args, selection, receipt, chosen_effective)
                    or _selection_hold(selection))
            if hold is not None:
                _settle_attempt_l2(
                    root, snapshot, attempt_summary, receipt,
                    actual_cost=0.0, regressed=False, now_ts=now_ts)
                _sync_l2_trial_receipt(receipt, attempts, last_reason)
                if _selection_hold_transition(
                        state, receipt, hold, attempt_index, total_steps,
                        step_roles):
                    now_ts = _next_now_ts(args, now_ts, attempt_index)
                    continue
                return _hold_terminal_result(
                    root, args, receipt, selection, hold, attempt_index,
                    chosen_effective, anchor_intent, recent_records,
                    policy_bundle, cumulative, task_trait=state.get('task_trait'))
            _apply_selected_attempt(
                receipt, selection, chosen_effective, anchor_intent,
                recent_records, args, policy_bundle, state)
            attempt_id = f"{receipt['dispatch_id']}:a{attempt_index}"
            (receipt, code, attempt_out, exec_seat, token_usage,
             cost_estimate, attempt_started_at_ms,
             attempt_finished_at_ms) = _finish_timed_attempt(
                receipt, state, selection, attempt_id, attempt_out,
                max_tokens=max_tokens, step_now_ts=now_ts)
            _settle_attempt_l2(
                root, snapshot, attempt_summary, receipt,
                actual_cost=_actual_cost_value(cost_estimate),
                regressed=None, code=code, now_ts=now_ts)
            _sync_l2_trial_receipt(receipt, attempts, last_reason)
            not_started = _attempt_not_started(
                attempt_out.get('task_status'), attempt_out.get('outcome'))
            trace = _record_attempt_completion(
                receipt, plan, state, selection, step_roles, attempt_index,
                now_ts, exec_seat, code, token_usage, cost_estimate,
                attempt_index > 1 or (code != 0 and attempt_index < total_steps),
                total_steps=total_steps, record_post=not not_started,
                accumulate_family=not not_started,
                attempt_started_at_ms=attempt_started_at_ms,
                attempt_finished_at_ms=attempt_finished_at_ms)
            if code == 0:
                return receipt, code
            outcome = _handle_attempt_failure(
                receipt, plan, state, selection, trace, attempt_index,
                total_steps, exec_seat, code, attempt_out, not_started,
                attempt_id)
            if outcome is not None:
                return outcome
            now_ts = _next_now_ts(args, now_ts, attempt_index)
        except OSError:
            _reset_attempt_evidence(receipt)
            raise
        finally:
            _settle_unsettled_l2(
                root, snapshot, attempt_summary, receipt, attempts,
                last_reason, attempt_out, now_ts)
    return receipt, 2


_norm_escalation_path = _ew._norm_escalation_path


_is_ephemeral_bytecode_cache_path = _ew._is_ephemeral_bytecode_cache_path


_parse_index_blobs = _ew._parse_index_blobs


_parse_rename_endpoints = _ew._parse_rename_endpoints


_dict_changed_paths = _ew._dict_changed_paths


_path_allowed_in_writeset = _ew._path_allowed_in_writeset


_escalation_hold = _ew._escalation_hold


_is_git_workspace = _eh._is_git_workspace
