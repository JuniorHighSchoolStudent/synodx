"""Extracted submodule ``dispatch_cmd_plan_binding`` from ``dispatch_command.py``."""

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.policy.routing.cost_quota_policy import estimate_usage_cost, resolve_model_pricing
from synodx.storage.analytics.dispatch_analytics import finalize_dispatch_telemetry_task
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.policy.quorum.dispatch_roster_audit import audit_preferred_roster_skips
from synodx.interfaces.cli.cli_dispatch_parser import _normalize_structured_writeset_list
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.runtime.discovery.runtime_usage_extractor import extract_runtime_token_usage
from synodx.policy.routing.task_complexity_router import (
    COMPLEXITY_TO_ROLE,
    parse_declared_complexity,
)
from synodx.orchestration.dispatch import dispatch_title_resolver as _dtr
from synodx.orchestration.plan_review import plan_binding_verifier as _pbv

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _PRE_LAUNCH_ERRORS,
    _SCHEDULING_DECISION_SCHEMA,
    _json_safe_probe_budget,
    _roles,
)
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import _effective_tainted_families


_plan_receipt_candidates = _pbv._plan_receipt_candidates


_load_approved_receipt = _pbv._load_approved_receipt


_resolve_approved_plan_binding = _pbv._resolve_approved_plan_binding


_safe_read_bounded_head = _pbv._safe_read_bounded_head


_safe_request_subdirs = _pbv._safe_request_subdirs


_ledger_has_plan = _pbv._ledger_has_plan


_plan_request_dirs = _pbv._plan_request_dirs


_request_ledger_paths = _pbv._request_ledger_paths


_ledger_plan_digests = _pbv._ledger_plan_digests


_matching_plans_by_digest = _pbv._matching_plans_by_digest


_unique_plan_by_digest = _pbv._unique_plan_by_digest


_load_manifest = _pbv._load_manifest


_manifest_binding_for_dir = _pbv._manifest_binding_for_dir


_request_dirs_for_slice = _pbv._request_dirs_for_slice


_plan_by_approved_manifest = _pbv._plan_by_approved_manifest


_strip_file_count = _dtr._strip_file_count


_extract_plan_titles = _dtr._extract_plan_titles


_hit_request_dir = _dtr._hit_request_dir


_resolve_exact_plan_titles = _dtr._resolve_exact_plan_titles


_dispatch_task_file_path = _dtr._dispatch_task_file_path


_resolve_dispatch_semantic_titles = _dtr._resolve_dispatch_semantic_titles


_load_execution_anchor = _dtr._load_execution_anchor


def _roster_audit(selection, effective, anchor_intent, recent_records, args):
    chosen = selection if isinstance(selection, Mapping) else {}
    selected_profiles = chosen.get('selected_profiles')
    if not selected_profiles:
        selected_profiles = [*(chosen.get('exec_seats') or ()),
                             *(chosen.get('audit_seats') or ())]
    return audit_preferred_roster_skips(
        chosen.get('selection_diagnostics') or {},
        effective,
        selected_profiles=selected_profiles,
        anchor_intent=anchor_intent,
        recent_telemetry=recent_records,
        project_id=effective.get('project_id'),
        anchor_id=getattr(args, 'anchor_id', None),
        drift_policy=effective.get('roster_drift_policy'))


def _scheduling_decision(why, audit, policy_bundle, selection=None, warnings=None,
                         task_trait=None) -> dict:
    audit_map = audit if isinstance(audit, Mapping) else {}
    bundle = policy_bundle if isinstance(policy_bundle, Mapping) else {}
    chosen = selection if isinstance(selection, Mapping) else {}
    decision = {
        'schema': _SCHEDULING_DECISION_SCHEMA,
        'why': why,
        'skipped_preferred_models': list(audit_map.get('skipped_preferred_models') or []),
        'roster_drift_alerts': list(audit_map.get('roster_drift_alerts') or []),
        'utilization_window': audit_map.get('utilization_window') or {},
        'cost_quota_policy_digest': bundle.get('policy_digest'),
        'cost_quota_policy_source': bundle.get('source'),
        'uncovered_enabled_pools': list(chosen.get('uncovered_enabled_pools') or []),
        'probe_budget': _json_safe_probe_budget(chosen.get('probe_budget')),
    }
    if task_trait is not None:
        decision['task_trait'] = task_trait
    if warnings is not None:
        decision['warnings'] = list(warnings)
    return decision


def _decision_for(why, selection, effective, anchor_intent, recent_records, args,
                  policy_bundle, warnings=None, task_trait=None) -> dict:
    audit = _roster_audit(selection, effective, anchor_intent, recent_records, args)
    decision = _scheduling_decision(
        why, audit, policy_bundle, selection, warnings, task_trait=task_trait)
    decision['task_trait'] = task_trait
    return decision


def _stop_proof_qualified(proof) -> bool:
    if not isinstance(proof, Mapping):
        return False
    if proof.get('qualified_stop_proven') is not True:
        return False
    try:
        checked = int(proof.get('checked_count') or 0)
    except (TypeError, ValueError):
        return False
    return checked >= 1


def _attempt_not_started(task_status, outcome) -> bool:
    if task_status == 'non_interactive_unsupported':
        return True
    if not isinstance(outcome, Mapping):
        return True
    if outcome.get('process_spawned') is False:
        return True
    return outcome.get('error_code') in _PRE_LAUNCH_ERRORS


def _seat_model(seat) -> str:
    if not isinstance(seat, Mapping):
        return ''
    model = seat.get('model') or seat.get('model_id')
    return model if isinstance(model, str) else ''


def _estimate_attempt_cost(token_usage, exec_seat, policy_bundle) -> dict:
    bundle = policy_bundle if isinstance(policy_bundle, Mapping) else {}
    policy = bundle.get('policy') if isinstance(bundle.get('policy'), Mapping) else {}
    pricing = bundle.get('effective_pricing_table')
    if not isinstance(pricing, Mapping):
        pricing = policy.get('model_pricing_table')
    allow_prior = bundle.get('allow_prior_fallback') is not False
    prior = bundle.get('public_prior') if allow_prior else None
    pool = exec_seat.get('pool') if isinstance(exec_seat, Mapping) else None
    model = _seat_model(exec_seat)
    entry, source = resolve_model_pricing(
        pricing, model, pool=pool, prior=prior, allow_prior_fallback=allow_prior)
    if entry is None:
        return estimate_usage_cost(token_usage, '', {})
    key = f"{pool}:{model}" if pool and model else model
    estimate = dict(estimate_usage_cost(token_usage, key, {key: entry}))
    if estimate.get('cost_usd') is not None:
        estimate['cost_source'] = source
    return estimate


def _attempt_usage_cost(outcome, exec_seat, policy_bundle) -> tuple[dict, dict]:
    source = outcome if isinstance(outcome, Mapping) else {}
    token_usage = extract_runtime_token_usage(source.get('stdout'), source.get('stderr'))
    cost_estimate = _estimate_attempt_cost(token_usage, exec_seat, policy_bundle)
    return token_usage, cost_estimate


def _trace_entry(attempt_index, exec_seat, receipt, code,
                 include_evidence=False) -> dict:
    execution = receipt.get('execution') or {}
    verification = receipt.get('verification')
    verification = verification if isinstance(verification, Mapping) else None
    entry = {
        'attempt_index': attempt_index, 'role': exec_seat['role'],
        'pool': exec_seat['pool'], 'model': exec_seat['model'],
        'origin_family': exec_seat.get('family'),
        'status': 'ok' if code == 0 else 'failed',
        'error_code': execution.get('error_code'),
        'duration_ms': execution.get('duration_ms'),
        'stop_proof_status': None,
    }
    if verification is not None:
        entry['verification_status'] = verification.get('status')
        entry['verification_exit_code'] = verification.get('exit_code')
    if include_evidence:
        renewal = receipt.get('evidence_renewal')
        invalidation = receipt.get('evidence_invalidation')
        entry['evidence_renewal'] = (
            copy.deepcopy(renewal) if isinstance(renewal, Mapping) else None)
        entry['evidence_invalidation'] = (
            copy.deepcopy(invalidation)
            if isinstance(invalidation, Mapping) else None)
    return entry


def _reset_attempt_evidence(receipt) -> None:
    receipt.pop('evidence_invalidation', None)
    receipt.pop('evidence_renewal', None)
    receipt.pop('verification', None)
    receipt.pop('adapted_workspace', None)


def _finalize_blocked_attempt(root, args, receipt, attempt_index, block) -> None:
    if getattr(args, 'no_record_usage', False):
        return
    try:
        finalize_dispatch_telemetry_task(
            root, source_kind='cli_dispatch', dispatch_id=receipt['dispatch_id'],
            attempt_index=attempt_index,
            error_code=str(block.get('code') or 'escalation_blocked'))
    except (OSError, ValueError):
        return


def _gate_escalation(root, attempt_id, attempt_out, receipt, trace, exec_root=None):
    outcome = attempt_out.get('outcome')
    if _attempt_not_started(attempt_out.get('task_status'), outcome):
        trace['stop_proof_status'] = 'not_started'
        return None
    verification = receipt.get('verification')
    if (isinstance(verification, Mapping) and verification.get('timed_out')
            and not verification.get('stop_proven')):
        block = {'code': 'verify_stop_proof_unproven',
                 'message': 'verify process tree stop could not be proven',
                 'gaps': ['verify_stop_proof_unproven']}
        trace['verify_stop_proof_status'] = 'unproven'
        receipt['escalation_blocked_reason'] = 'verify_stop_proof_unproven'
        return block
    worktree = (str(exec_root) if exec_root is not None
                else (receipt.get('adapted_workspace') or str(root)))
    proof = issue_bound_stop_proof(root, attempt_id, expected_worktree=str(worktree))
    if not _stop_proof_qualified(proof):
        trace['stop_proof'] = proof
        trace['stop_proof_status'] = 'unproven'
        receipt['escalation_blocked_reason'] = 'stop_proof_unproven'
        receipt['stop_proof'] = proof
        return proof
    trace['stop_proof_status'] = 'proven'
    return None


def _accumulate_family(cumulative, exec_seat) -> None:
    family = exec_seat.get('family') if isinstance(exec_seat, Mapping) else None
    if isinstance(family, str) and family.strip():
        cumulative.add(family.strip())


def _finalize_taint(receipt, selection, cumulative) -> None:
    receipt['cumulative_exec_families'] = sorted(cumulative)
    receipt['effective_tainted_families'] = _effective_tainted_families(receipt, selection)


def _trellis_task_hold(context, explicit) -> dict | None:
    """An explicit Trellis task must be fully usable before any execution."""
    if not explicit:
        return None
    if context.get('plugin_state') != 'enabled':
        return {'code': 'trellis_plugin_disabled',
                'message': 'Trellis plugin is not enabled for this project',
                'gaps': ['trellis_plugin_disabled']}
    if context.get('diagnostics'):
        return {'code': 'trellis_task_diagnostics',
                'message': 'Trellis task materials have diagnostics',
                'gaps': ['trellis_task_diagnostics']}
    info = context.get('task_info')
    if (not isinstance(info, Mapping) or not info.get('has_prd')
            or not info.get('has_implement_jsonl')):
        return {'code': 'trellis_task_unavailable',
                'message': 'Trellis task requires readable prd.md and implement.jsonl',
                'gaps': ['trellis_task_unavailable']}
    return None


def _trellis_hold_result(receipt, code: str, message: str):
    """Build the strict dispatch-receipt/1 hold with a matching decision."""
    hold = {'code': code, 'message': message or code, 'gaps': [code]}
    receipt['scheduling_decision'] = _scheduling_decision(
        f"hold:{code}", {}, None)
    return {**receipt, 'status': 'hold', 'hold': hold}, 1


def _strict_trellis_package_requested(args) -> bool:
    return (getattr(args, 'trellis_task', None) is not None
            and getattr(args, 'wp_id', None) is not None)


def _strict_eligible_roles(args) -> tuple:
    raw = str(getattr(args, 'exec_roles', 'auto') or 'auto').strip()
    if raw.lower() == 'auto':
        return tuple(ROLE_RANK)
    return tuple(role for role in _roles(raw) if role in ROLE_RANK)


def _strict_multi_exec_requested(args) -> bool:
    raw = str(getattr(args, 'exec_roles', 'auto') or 'auto').strip()
    if raw.lower() == 'auto':
        return False
    return len(_roles(raw)) != 1


def _hard_min_rank(args, prompt) -> int:
    """Explicit complexity and prompt declaration both stack as hard lower bounds."""
    cli_level = getattr(args, 'complexity', 'auto')
    prompt_level = parse_declared_complexity(prompt)
    cli_rank = (ROLE_RANK[COMPLEXITY_TO_ROLE[cli_level]]
                if cli_level in COMPLEXITY_TO_ROLE else 1)
    prompt_rank = (ROLE_RANK[COMPLEXITY_TO_ROLE[prompt_level]]
                   if prompt_level in COMPLEXITY_TO_ROLE else 1)
    return max(cli_rank, prompt_rank)


def _precheck_trellis_manifest_write_set(root: Path, args, *, fail_on_malformed: bool = False, effective: Mapping | None = None) -> list[str] | None:
    """Validate explicit write_set in implement.jsonl before snapshot loading."""
    task_id, wp_id = getattr(args, 'trellis_task', None), getattr(args, 'wp_id', None)
    if not (task_id and wp_id):
        return None
    from synodx.telemetry.bootstrap import trellis_dispatch_context as tdc
    try:
        safe_task_id = tdc.validate_trellis_task_id(str(task_id))
    except ValueError as exc:
        raise DispatchProfileError('invalid_trellis_task_id') from exc
    if effective is not None:
        eff = effective
    else:
        from synodx.policy.config.layered_config_manager import load_effective_config
        eff = load_effective_config(root)['effective']
    if tdc.resolve_trellis_plugin_state(eff) == 'disabled':
        return None
    raw_bytes, err = tdc._read_bounded_regular(root, f'.trellis/tasks/{safe_task_id}/implement.jsonl')
    if err == 'task_file_missing' or (raw_bytes is None and err is None):
        return None
    if err is not None or raw_bytes is None:
        if fail_on_malformed:
            raise DispatchProfileError('trellis_manifest_invalid')
        return None
    target_objs, has_malformed = [], False
    for line in raw_bytes.decode('utf-8', errors='replace').splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            has_malformed = True
            continue
        if not isinstance(obj, dict):
            has_malformed = True
            continue
        if obj.get('wp_id') == wp_id:
            target_objs.append(obj)
    if len(target_objs) > 1:
        raise DispatchProfileError('trellis_manifest_invalid')
    if target_objs and 'write_set' in target_objs[0]:
        return _normalize_structured_writeset_list(target_objs[0]['write_set'])
    if has_malformed and fail_on_malformed:
        raise DispatchProfileError('trellis_manifest_invalid')
    return None
