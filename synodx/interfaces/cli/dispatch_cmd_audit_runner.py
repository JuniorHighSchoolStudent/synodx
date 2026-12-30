"""Extracted submodule ``dispatch_cmd_audit_runner`` from ``dispatch_command.py``."""

import hashlib
import time
from collections.abc import Mapping
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_effective_dispatch_ttl,
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint,
    effective_entry,
    evaluate_semantic_state,
    semantic_failure_patterns,
)
from synodx.orchestration.dispatch.dispatch_prompt import prompt_record
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.policy.routing.user_selection_policy import evaluate_overflow_readonly_promotion
from synodx.storage.ledgers.store_project_capability_matrix import record_project_pool_dispatch

from synodx.interfaces.cli.dispatch_cmd_audit_preflight import _audit_capability_policy
from synodx.interfaces.cli.dispatch_cmd_constants import _deficit_step_for_seat
from synodx.interfaces.cli.dispatch_cmd_holds import _accepts_keyword, _effective_ts
from synodx.interfaces.cli.dispatch_cmd_plan_binding import _attempt_usage_cost
from synodx.interfaces.cli.dispatch_cmd_attempt_prep import _deficit_record_options
from synodx.interfaces.cli.dispatch_cmd_audit_seats import _audit_seat_and_profile
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import (
    _audit_dispatch_id,
    _audit_emit_telemetry,
    _audit_reply_text,
    _audit_telemetry_setup,
    _audit_timed_out,
    _emit_audit_raw_output_write_failed,
)
from synodx.interfaces.cli.dispatch_cmd_advisory_bridge import (
    _prepare_audit_prompt,
    _select_audit_seat_auto,
)
from synodx.interfaces.cli.dispatch_cmd_audit_staging import (
    _attach_audit_physical_identity,
    _audit_finish_ms,
    _audit_stable_attempt_id,
    _save_audit_raw_output,
    _stamp_audit_receipt_identity,
)
from synodx.interfaces.cli.dispatch_cmd_audit_post_gate import (
    _audit_emit_outcome,
    _audit_evidence_result,
    _audit_finish_receipt,
    _audit_handle_model_mismatch,
    _audit_readonly_post_gate,
    _audit_working_tree_post_drift_gate,
)


def _run_audit_single_attempt(attempt_args, root, config_view, effective, digest,
                              fields, family, profile, prompt, materials,
                              task_label, start_ts, *, attempt_idx=1,
                              attempt_started_at_ms=None, logical_audit_id=None,
                              wave_id=None, pricing_bundle: Mapping | None = None):
    invoked_ns = time.time_ns()
    telemetry, credit_source, pricing_bundle = _audit_telemetry_setup(
        root, attempt_args, config_view, effective, fields, family, digest, start_ts,
        pricing_bundle=pricing_bundle)
    telemetry.update(attempt_index=attempt_idx, started_at_ms=attempt_started_at_ms,
                     logical_audit_id=logical_audit_id, wave_id=wave_id)
    prompt_info = prompt_record(prompt, task_label)
    prompt_sha = prompt_info['sha256']
    evidence_policy = resolve_evidence_policy(effective)
    dispatch_policy, policy_meta = with_dispatch_evidence_defaults(
        evidence_policy, cli_ttl_seconds=getattr(attempt_args, 'evidence_ttl_seconds', None))
    runnable, _capability = effective_entry(profile)
    patterns = semantic_failure_patterns(runnable)
    audit_fp = compute_executor_fingerprint(profile, mode='ask')
    invoked_at = _effective_ts(attempt_args)
    ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
        getattr(attempt_args, 'evidence_ttl_seconds', None), evidence_policy,
        'verified_readonly_invocation')
    options = {'evidence_policy': dispatch_policy}
    if (getattr(attempt_args, 'now_ts', None) is not None
            and _accepts_keyword(run_declarative_executor, 'evidence_now_ts')):
        options['evidence_now_ts'] = int(attempt_args.now_ts)
    if _accepts_keyword(run_declarative_executor, 'invalidation_tier'):
        options['invalidation_tier'] = 'verified_readonly_invocation'
    attempt_id = _audit_stable_attempt_id(attempt_args)
    audit_state = getattr(attempt_args, '_audit_execution_state', None)
    if isinstance(audit_state, dict):
        audit_state.update(attempt_id=attempt_id, process_spawned=False)
    allocation = {'eligible_competing_pools_by_seat': fields.get(
        '_eligible_competing_pools_by_seat')}
    outcome, launch_err, started = None, None, False
    try:
        outcome = run_declarative_executor(runnable, prompt, root, **options)
        outcome_map = outcome if isinstance(outcome, Mapping) else {}
        started = (outcome_map.get('process_spawned') is not False
                   and outcome_map.get('semantic_state') != 'not_started')
        if isinstance(audit_state, dict):
            audit_state['process_spawned'] = started
    except Exception as err:
        launch_err = err
    if started and not getattr(attempt_args, 'no_record_usage', False):
        record_project_pool_dispatch(
            root, audit_pools=[fields['pool']], role=fields['role'],
            model=fields['model'], now_ts=getattr(attempt_args, 'now_ts', None),
            attempt_id=attempt_id,
            audit_deficit_step=_deficit_step_for_seat(allocation, fields['role'], fields['pool']),
            **_deficit_record_options(effective))
    if launch_err is not None:
        err = launch_err
        finish_ts = int(time.time())
        telemetry['dispatch_id'] = _audit_dispatch_id(
            prompt_sha, fields, start_ts, finish_ts, invoked_ns, '')
        telemetry['finished_at_ms'] = _audit_finish_ms(attempt_started_at_ms)
        _audit_emit_telemetry(
            attempt_args, root, fields, ok=False, semantic_state='launch_error',
            error_code=type(err).__name__, timed_out=False, duration_ms=None,
            audit_verdict=None, credit_source=credit_source, **telemetry)
        _attach_audit_physical_identity(err, telemetry)
        return None, 2, {'error_code': type(err).__name__, 'attempt_id': attempt_id,
                         'process_spawned': False}, err, telemetry['dispatch_id']
    finish_ts = int(time.time())
    telemetry['finished_at_ms'] = _audit_finish_ms(attempt_started_at_ms)
    output_sha = hashlib.sha256(
        _audit_reply_text(outcome).encode('utf-8')).hexdigest()
    telemetry['dispatch_id'] = _audit_dispatch_id(
        prompt_sha, fields, start_ts, finish_ts, invoked_ns, output_sha)
    try:
        receipt, code = _audit_after_run(
            attempt_args, root, fields, telemetry, prompt_sha, outcome, patterns,
            pricing_bundle=pricing_bundle, credit_source=credit_source,
            prompt_info=prompt_info, materials=materials,
            invoked_at=invoked_at, executor_fingerprint=audit_fp,
            evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
            policy_meta=policy_meta, ttl_seconds=ttl_seconds, ttl_source=ttl_source,
            profile=profile)
    except Exception as err:
        _attach_audit_physical_identity(err, telemetry)
        raise
    receipt = _stamp_audit_receipt_identity(receipt, telemetry)
    outcome_map = dict(outcome) if isinstance(outcome, Mapping) else {}
    outcome_map.update(attempt_id=attempt_id, process_spawned=started)
    if isinstance(receipt, dict):
        receipt.update(attempt_id=attempt_id, process_spawned=started)
    return receipt, code, outcome_map, None, telemetry['dispatch_id']


def _attach_audit_receipt_metadata(receipt, seat_req, author_ctx, pkg_summary,
                                   failover_attempts, overflow_rerouted) -> None:
    if not isinstance(receipt, dict):
        return
    if isinstance(receipt.get('execution'), dict):
        receipt['execution']['capability_resolution'] = dict(seat_req)
    if author_ctx.get('author_receipts'):
        receipt['author_receipts'] = list(author_ctx['author_receipts'])
    if pkg_summary is not None:
        receipt['packaged_context'] = dict(pkg_summary)
    if failover_attempts:
        receipt['failover_attempts'] = list(failover_attempts)
    if overflow_rerouted:
        receipt['overflow_rerouted'] = True
        receipt['overflow_reroute_reason'] = (
            'packaged_context_overflow_rerouted_to_readonly_repo')


def _resolve_audit_attempt_context(root, args, config_view, effective, base_fields,
                                   seat_req, author_ctx, tier_mode, now_ts,
                                   exclude_profiles, task_prompt, merged_materials,
                                   overflow_budget):
    """Select seat, validate eligibility, build prompt, and apply auto overflow reroute."""
    fields = dict(base_fields)
    fields['_eligible_competing_pools_by_seat'] = getattr(
        args, '_eligible_competing_pools_by_seat', None)
    fields['_seat_req'] = dict(seat_req)
    fields['_author_ctx'] = author_ctx
    fields['_tier_mode'] = tier_mode
    rerouted = False
    if tier_mode != 'explicit':
        sel_pool, sel_model, degraded = _select_audit_seat_auto(
            root, args, config_view, fields, seat_req, author_ctx, now_ts,
            exclude_profiles=exclude_profiles)
        fields['pool'] = sel_pool
        fields['model'] = sel_model
        fields['_allow_degraded_review'] = degraded
    family, profile = _audit_seat_and_profile(root, args, config_view, fields, now_ts)
    prompt, materials, pkg_summary, p_err, overflow, unsup = _prepare_audit_prompt(
        root, args, fields, seat_req, profile, effective, task_prompt, merged_materials)
    if p_err is not None:
        if not (overflow or unsup):
            raise ValueError(p_err)
        promo = evaluate_overflow_readonly_promotion(
            _audit_capability_policy(effective), seat_requirement=seat_req)
        if not promo['applicable']:
            raise ValueError(p_err)
        if getattr(args, '_wave_scheduled_seat', False):
            if promo['is_auto_escalation'] and not promo['allowed']:
                err = ValueError('overflow_to_readonly_repo_blocked')
                err.code = 'overflow_to_readonly_repo_blocked'
                err._process_spawned = False
                raise err
            err = ValueError('packaged_context_overflow_needs_reroute')
            err.code = 'packaged_context_overflow_needs_reroute'
            err.packaged_context_overflow = True
            err._process_spawned = False
            raise err
        auto_prealloc = bool(getattr(args, '_auto_preallocated_pool', False))
        if not (tier_mode == 'auto' or auto_prealloc):
            raise ValueError(p_err)
        if promo['is_auto_escalation'] and not promo['allowed']:
            err = ValueError('overflow_to_readonly_repo_blocked')
            err.code = 'overflow_to_readonly_repo_blocked'
            err._process_spawned = False
            raise err
        if not promo['is_auto_escalation']:
            seat_req = {
                **dict(seat_req),
                'effective_context_mode': 'readonly_repo',
                'effective_source': 'readonly_floor_packaged_overflow_no_budget',
            }
            fields['_seat_req'] = dict(seat_req)
            prompt, materials, pkg_summary, p_err2, _, _ = _prepare_audit_prompt(
                root, args, fields, seat_req, profile, effective, task_prompt, merged_materials)
            if p_err2 is not None:
                raise ValueError(p_err2)
            return fields, seat_req, family, profile, prompt, materials, pkg_summary, rerouted
        if not overflow_budget.try_consume():
            raise ValueError(p_err)
        seat_req = {
            **dict(seat_req),
            'required_tool_access': 'readonly_repo',
            'effective_context_mode': 'readonly_repo',
            'effective_source': 'packaged_context_overflow_rerouted_to_readonly_repo',
        }
        rerouted = True
        fields = dict(base_fields)
        if auto_prealloc:
            fields['pool'] = None
        fields['_seat_req'] = dict(seat_req)
        fields['_author_ctx'] = author_ctx
        fields['_tier_mode'] = 'auto' if auto_prealloc else tier_mode
        sel_pool, sel_model, degraded = _select_audit_seat_auto(
            root, args, config_view, fields, seat_req, author_ctx, now_ts,
            exclude_profiles=exclude_profiles)
        fields['pool'] = sel_pool
        fields['model'] = sel_model
        fields['_allow_degraded_review'] = degraded
        family, profile = _audit_seat_and_profile(root, args, config_view, fields, now_ts)
        prompt, materials, pkg_summary, p_err2, _, _ = _prepare_audit_prompt(
            root, args, fields, seat_req, profile, effective, task_prompt, merged_materials)
        if p_err2 is not None:
            raise ValueError(p_err2)
    return fields, seat_req, family, profile, prompt, materials, pkg_summary, rerouted


def _audit_after_run(args, root, fields, telemetry, prompt_sha, outcome,
                     patterns, *, pricing_bundle=None, credit_source=None,
                     prompt_info=None, materials=None, invoked_at=None,
                     executor_fingerprint=None, evidence_policy=None,
                     dispatch_policy=None, policy_meta=None, ttl_seconds=None,
                     ttl_source=None, profile=None) -> tuple[dict, int]:
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    if telemetry.get('finished_at_ms') is None:
        telemetry['finished_at_ms'] = _audit_finish_ms(telemetry.get('started_at_ms'))
    seat = {'pool': fields['pool'], 'model': fields['model'],
            'model_id': fields['model'], 'role': fields['role']}
    token_usage, cost_estimate = _attempt_usage_cost(
        outcome_map, seat, pricing_bundle or {})
    telemetry.update(token_usage=token_usage, cost_estimate=cost_estimate)
    reply = outcome_map.get('reply_text', '')
    if not isinstance(reply, str):
        reply = ''
    semantic_state = (evaluate_semantic_state(outcome_map, patterns)
                      if isinstance(outcome, Mapping) else 'failed')
    exit_code = outcome_map.get('exit_code')
    duration_ms = outcome_map.get('duration_ms')
    timed_out = _audit_timed_out(outcome_map)
    cancelled = (outcome_map.get('cancelled') is True
                 or outcome_map.get('error_code') == 'cancelled_by_user')
    gate_kw = dict(
        profile=profile, exit_code=exit_code, duration_ms=duration_ms,
        timed_out=timed_out, credit_source=credit_source,
        prompt_info=prompt_info, materials=materials, invoked_at=invoked_at,
        evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
        policy_meta=policy_meta, ttl_seconds=ttl_seconds, ttl_source=ttl_source)
    gate_block = (
        _audit_readonly_post_gate(args, root, fields, telemetry, prompt_sha, outcome_map, **gate_kw)
        or _audit_working_tree_post_drift_gate(args, root, fields, telemetry, prompt_sha, outcome_map, **gate_kw)
    )
    if gate_block is not None:
        return gate_block
    observed_raw = outcome_map.get('observed_model_id')
    observed = (observed_raw.strip()
                if isinstance(observed_raw, str) and observed_raw.strip() else None)
    if not cancelled and observed is not None and observed != fields['model']:
        return _audit_handle_model_mismatch(
            args, root, fields, telemetry, prompt_sha, outcome_map,
            semantic_state=semantic_state, exit_code=exit_code,
            duration_ms=duration_ms, timed_out=timed_out, observed=observed,
            reply=reply, credit_source=credit_source, prompt_info=prompt_info,
            materials=materials, invoked_at=invoked_at,
            executor_fingerprint=executor_fingerprint,
            evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
            policy_meta=policy_meta, ttl_seconds=ttl_seconds,
            ttl_source=ttl_source)
    ok_result = exit_code == 0 and semantic_state == 'ok'
    evidence_ctx = {
        'args': args, 'root': root, 'fields': fields, 'outcome_map': outcome_map,
        'evidence_policy': evidence_policy, 'dispatch_policy': dispatch_policy,
        'policy_meta': policy_meta, 'ttl_seconds': ttl_seconds,
        'ttl_source': ttl_source, 'invoked_at': invoked_at,
        'executor_fingerprint': executor_fingerprint}
    renewal = invalidation = ttl_block = None
    if not ok_result:
        renewal, invalidation, ttl_block = _audit_evidence_result(
            semantic_state=semantic_state, verdict_ok=False, **evidence_ctx)
        if invalidation is not None:
            invalidation = {**invalidation, 'pool': fields['pool'],
                            'model': fields['model']}
    try:
        raw_path, raw_bytes, raw_sha = _save_audit_raw_output(args, reply)
    except OSError as err:
        if renewal is not None or invalidation is not None:
            if renewal is not None:
                setattr(err, 'evidence_renewal', renewal)
            if invalidation is not None:
                setattr(err, 'evidence_invalidation', invalidation)
        _emit_audit_raw_output_write_failed(
            args, root, fields, telemetry, credit_source,
            timed_out=timed_out, duration_ms=duration_ms)
        raise
    verdict = _audit_emit_outcome(
        args, root, fields, telemetry, outcome_map, reply,
        semantic_state=semantic_state, exit_code=exit_code,
        duration_ms=duration_ms, timed_out=timed_out, credit_source=credit_source)
    if ok_result:
        renewal, invalidation, ttl_block = _audit_evidence_result(
            semantic_state=semantic_state,
            verdict_ok=(exit_code == 0 and verdict is not None), **evidence_ctx)
        if invalidation is not None:
            invalidation = {**invalidation, 'pool': fields['pool'],
                            'model': fields['model']}
    receipt, code = _audit_finish_receipt(
        args, root, fields, telemetry, prompt_sha, outcome_map,
        semantic_state, exit_code, reply, verdict,
        raw_path, raw_bytes, raw_sha,
        prompt_info=prompt_info, materials=materials,
        evidence_renewal=renewal, evidence_invalidation=invalidation,
        profile=profile)
    if isinstance(receipt, dict):
        receipt['evidence_ttl'] = ttl_block
    return receipt, code
