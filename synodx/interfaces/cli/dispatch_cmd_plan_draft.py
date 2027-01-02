"""Extracted submodule ``dispatch_cmd_plan_draft`` from ``dispatch_command.py``."""

import math
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from synodx.telemetry.bootstrap.bootstrap_optimization_engine import (
    prepare_dispatch_l2_trial_snapshot,
    settle_dispatch_l2_trial_snapshot,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.policy.routing.cost_quota_policy import resolve_model_pricing
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    effective_entry,
    match_executor_profile,
)
from synodx.orchestration.dispatch.dispatch_plan_draft import (
    conflicting_args as plan_draft_conflicting_args,
    run_plan_draft,
)
from synodx.orchestration.dispatch.dispatch_prompt import safe_wp_clarity_diagnostics
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest,
    load_effective_config,
)

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _load_pool_deficits,
    _normalized_cli_families,
    _p1_policy_kwargs,
    _packaged_verify_cmd,
    _resolve_probe_budget,
)
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _enforce_default,
    _load_active_cooldowns,
    _load_executors,
    _prior_pool_usage,
    _resolve_quota,
    _scan_project,
    _use_global_executor_fallbacks,
    _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_cmd_holds import (
    _load_policy_context,
    _load_public_prior,
    _recent_telemetry,
)
from synodx.interfaces.cli.dispatch_cmd_plan_binding import _attempt_usage_cost
from synodx.interfaces.cli.dispatch_cmd_package_select import (
    _advisory_policy_kwargs,
    _resolve_structured_write_set_for_dispatch,
    _should_eager_background_probe,
    _strict_trellis_setup,
)
from synodx.interfaces.cli.dispatch_cmd_local_targets import (
    _PRICING_RATE_KEYS,
    _build_dispatch_plan_and_cascade,
    _candidate_explicitly_free,
    _candidate_pool_model,
)


def _is_packaged_or_multicall_executor(entry):
    if not isinstance(entry, Mapping):
        return False
    boundary = entry.get('capability_boundary')
    if (isinstance(boundary, Mapping)
            and boundary.get('execution_style')
            == 'packaged_context_patch_apply'):
        return True
    for key in ('argv_template', 'argv'):
        argv = entry.get(key)
        if isinstance(argv, (list, tuple)) and any(
                isinstance(item, str) and 'patch-apply-exec' in item
                for item in argv):
            return True
    for key in ('max_retries', 'internal_retries'):
        value = entry.get(key)
        if (isinstance(value, int) and not isinstance(value, bool)
                and value > 0):
            return True
    return False


def _executor_has_token_cap_channel(entry):
    if not isinstance(entry, Mapping):
        return False
    if _is_packaged_or_multicall_executor(entry):
        return False
    for key in ('max_tokens_flag', 'max_tokens_env'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _executors_enforce_token_cap(executors, candidate_models) -> bool:
    if not isinstance(executors, (list, tuple)) or not executors:
        return False
    if not isinstance(candidate_models, (list, tuple)):
        return False
    candidates = [item for item in candidate_models
                  if isinstance(item, Mapping)
                  and item.get('available') is not False
                  and item.get('quota_exhausted') is not True]
    if not candidates:
        return False
    relevant = False
    for candidate in candidates:
        if _candidate_explicitly_free(candidate):
            relevant = True
            continue
        pool, model = _candidate_pool_model(candidate)
        if not pool:
            continue
        entry = match_executor_profile(executors, pool, model, mode='work')
        if entry is None:
            continue
        runnable, capability = effective_entry(entry)
        if capability.get('status') == 'unsupported':
            relevant = True
            return False
        relevant = True
        if not _executor_has_token_cap_channel(runnable):
            return False
    return relevant


def _has_cost_marker(candidate):
    if candidate.get('cost_source') == 'unknown':
        return True
    if any(key in candidate for key in _PRICING_RATE_KEYS):
        return True
    return (candidate.get('cost_usd') is not None
            and candidate.get('cost_source') is not None)


def _l2_candidate_models(state):
    scan = state.get('scan') if isinstance(state.get('scan'), Mapping) else {}
    raw = scan.get('models')
    if not isinstance(raw, list):
        return []
    bundle = state.get('policy_bundle') if isinstance(
        state.get('policy_bundle'), Mapping) else {}
    policy = bundle.get('policy') if isinstance(bundle.get('policy'), Mapping) else {}
    pricing = policy.get('model_pricing_table')
    prior = bundle.get('public_prior')
    enriched = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        row = dict(item)
        if not _has_cost_marker(row):
            pool, model = _candidate_pool_model(row)
            entry, source = resolve_model_pricing(
                pricing if isinstance(pricing, Mapping) else None,
                model, pool=pool or None, prior=prior)
            if isinstance(entry, Mapping) and source != 'unknown':
                for key in (*_PRICING_RATE_KEYS, 'cost_usd', 'cost_source'):
                    if key in entry:
                        row[key] = entry[key]
        enriched.append(row)
    return enriched


def _snapshot_max_tokens(snapshot):
    if not isinstance(snapshot, Mapping) or snapshot.get('applied') is not True:
        return None
    info = snapshot.get('receipt_info')
    value = info.get('output_tokens_cap') if isinstance(info, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _apply_executor_token_cap(runnable, max_tokens):
    if not isinstance(runnable, Mapping) or max_tokens is None:
        return runnable
    updated = dict(runnable)
    updated['max_tokens_per_sample'] = max_tokens
    updated['output_tokens_cap'] = max_tokens
    flag = updated.get('max_tokens_flag')
    if isinstance(flag, str) and flag.strip():
        extra = [flag.strip(), str(max_tokens)]
    elif isinstance(flag, (list, tuple)) and flag:
        extra = [str(part) for part in flag] + [str(max_tokens)]
    else:
        extra = []
    if extra:
        updated['argv_template'] = [*(updated.get('argv_template') or []), *extra]
    env_key = updated.get('max_tokens_env')
    if isinstance(env_key, str) and env_key.strip():
        env = dict(updated.get('env') or {})
        env[env_key.strip()] = str(max_tokens)
        updated['env'] = env
    return updated


def _prepare_dispatch_l2_snapshot(state, root, now_ts):
    scan_models = _l2_candidate_models(state)
    return prepare_dispatch_l2_trial_snapshot(
        root, state['config_view'], pricing_table=state['policy_bundle'],
        candidate_models=scan_models, now_ts=now_ts,
        prompt_bytes=len(state['prompt'].encode('utf-8')),
        executor_enforces_token_cap=_executors_enforce_token_cap(
            state['executors'], scan_models))


def _public_l2_attempt_summary(attempt_index, snapshot):
    data = snapshot if isinstance(snapshot, Mapping) else {}
    return {
        'attempt_index': attempt_index,
        'applied': data.get('applied') is True,
        'status': data.get('status'),
        'trial_id': data.get('trial_id'),
        'reservation_id': data.get('reservation_id'),
        'reserved_cost': data.get('reserved_cost'),
        'settled': data.get('settled') is True,
        'charged_cost': None,
        'cost_accounting': None,
    }


def _sync_l2_trial_receipt(receipt, attempts, last_reason=None):
    applied = [item for item in attempts if item.get('applied') is True]
    primary = applied[0] if applied else (
        attempts[-1] if attempts else {})
    receipt['l2_trial'] = {
        'applied': bool(applied),
        'status': 'applied' if applied else primary.get('status'),
        'trial_id': primary.get('trial_id'),
        'reservation_id': primary.get('reservation_id'),
        'reserved_cost': primary.get('reserved_cost'),
        'reason': None if applied else last_reason,
        'attempts': [dict(item) for item in attempts],
    }


def _attempt_trial_inputs(snapshot, config_view, effective, probe_budget, args):
    if snapshot.get('applied') is True:
        trial_view = snapshot.get('config_view')
        trial_effective = snapshot.get('effective')
        if isinstance(trial_view, Mapping) and isinstance(trial_effective, Mapping):
            return (dict(trial_view), trial_effective,
                    _resolve_probe_budget(args, trial_effective))
    return config_view, effective, probe_budget


def _actual_cost_value(cost_estimate):
    raw = cost_estimate.get('cost_usd') if isinstance(
        cost_estimate, Mapping) else None
    if (isinstance(raw, bool) or not isinstance(raw, (int, float))
            or not math.isfinite(float(raw))):
        return None
    return float(raw)


def _settle_attempt_l2(root, snapshot, attempt_summary, receipt, *,
                       actual_cost, now_ts, regressed=None, code=None):
    if not isinstance(snapshot, dict) or snapshot.get('applied') is not True:
        return None
    if snapshot.get('settled') is True:
        return None
    if regressed is None:
        execution = receipt.get('execution') if isinstance(
            receipt.get('execution'), Mapping) else {}
        semantic = execution.get('semantic_state')
        exit_code = execution.get('exit_code')
        regressed = bool(
            code not in (None, 0) or exit_code not in (None, 0)
            or (semantic is not None and semantic != 'ok'))
    result = settle_dispatch_l2_trial_snapshot(
        root, snapshot, actual_cost=actual_cost, regressed=bool(regressed),
        now_ts=now_ts)
    if result is not None:
        attempt_summary['settled'] = True
        attempt_summary['charged_cost'] = result.get('charged_cost')
        attempt_summary['cost_accounting'] = result.get('cost_accounting')
    elif snapshot.get('settled') is True:
        settlement = snapshot.get('settlement') or {}
        attempt_summary['settled'] = True
        attempt_summary['charged_cost'] = settlement.get('charged_cost')
        attempt_summary['cost_accounting'] = settlement.get('cost_accounting')
    return result


def _dispatch_root(args) -> Path:
    raw = Path(args.project_root)
    return raw.resolve() if raw.exists() else raw


def _config_view_for_args(root, args) -> dict:
    policy_path = getattr(args, 'policy', None)
    global_path = getattr(args, 'global_config_path', None)
    kwargs = {}
    if global_path is not None:
        kwargs['global_config_path'] = Path(global_path)
    if policy_path is not None:
        kwargs['project_config_path'] = Path(policy_path)
    view = load_effective_config(root, **kwargs)
    role_override = getattr(args, '_effective_audit_role_min_tiers', None)
    if isinstance(role_override, Mapping) and role_override:
        from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
        sel = {
            **(view.get('selection_policy') or {}),
            'audit_role_min_tiers': dict(role_override),
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        }
        return {**view, 'selection_policy': sel}
    return view


def _plan_draft_context(args) -> dict:
    """Prepare plan-draft inputs with the same native loaders as dispatch."""
    root = _dispatch_root(args)
    config_view = _config_view_for_args(root, args)
    effective = config_view['effective']
    policy = resolve_evidence_policy(effective)
    dispatch_policy, _meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    quota, quota_info = _resolve_quota(args, root)
    prior_usage, prior_audit, _source = _prior_pool_usage(args, root)
    policy_bundle, quota_low_pools = _load_policy_context(root, config_view)
    now_ts = int(time.time()) if args.now_ts is None else args.now_ts
    policy_path = getattr(args, 'policy', None)
    return {
        'args': args, 'root': root, 'config_view': config_view,
        'effective': effective, 'policy': policy,
        'dispatch_policy': dispatch_policy,
        'probe_budget': _resolve_probe_budget(args, effective),
        'quota': quota, 'quota_info': quota_info,
        'prior_usage': prior_usage, 'prior_audit': prior_audit,
        'policy_bundle': policy_bundle, 'quota_low_pools': quota_low_pools,
        'executors': _load_executors(args, root, _use_global_executor_fallbacks(root)),
        'scan': _scan_project(root, effective, _use_global_probe_fallbacks(root)),
        'now_ts': now_ts, 'public_prior': _load_public_prior(root, config_view),
        'policy_digest': compute_effective_governance_policy_digest(effective),
        'policy_path': str(policy_path) if policy_path is not None else None,
        'author_families': set(_normalized_cli_families(getattr(args, 'author_family', None))),
        'active_cooldowns': _load_active_cooldowns(root, now_ts),
        'probe_budget_state': {
            'eager_background_probe': _should_eager_background_probe(args, effective),
        },
        'enforce_exec_le_audit_default': _enforce_default(policy),
        'max_credit_multiplier': getattr(args, 'max_credit_multiplier', None),
        'refresh_stale': bool(getattr(args, 'refresh_stale', False)),
        'ttl_seconds': getattr(args, 'evidence_ttl_seconds', None),
        'explicit_now_ts': getattr(args, 'now_ts', None) is not None,
        'recent_records': _recent_telemetry(root),
        'project_id': effective.get('project_id'),
        'attempt_usage_cost': _attempt_usage_cost,
        'no_record_usage': bool(getattr(args, 'no_record_usage', False)),
        'advisory_policy_kwargs': _advisory_policy_kwargs(effective),
        'p1_policy_kwargs': _p1_policy_kwargs(effective),
        'prior_exec_deficits': (None if getattr(args, 'prior_pool_usage', None) is not None
                                else _load_pool_deficits(root, 'exec')),
        'prior_audit_deficits': (None if getattr(args, 'prior_pool_usage', None) is not None
                                 else _load_pool_deficits(root, 'audit')),
    }


def _run_plan_draft_command(args) -> tuple[dict, int]:
    if plan_draft_conflicting_args(args):
        return run_plan_draft(args, None)
    return run_plan_draft(args, _plan_draft_context(args))


def _initialize_dispatch_plan(args, root, effective, task_prompt, trellis_context,
                              trellis_hint, materials, receipt, cli_ws,
                              trellis_ws, cascade_policy):
    hold_result, package_floor, eligible_roles = _strict_trellis_setup(
        args, root, effective, task_prompt, trellis_context, materials,
        receipt, cascade_policy=cascade_policy)
    if hold_result is not None:
        return hold_result, None, None, None, None, None
    resolved_ws = _resolve_structured_write_set_for_dispatch(args, receipt, cli_ws, trellis_ws)
    verify_cmd = getattr(args, 'verify_cmd', None)
    receipt['wp_clarity_diagnostics'] = safe_wp_clarity_diagnostics(
        task_prompt, write_set=resolved_ws,
        verify_cmd=verify_cmd if verify_cmd is not None else _packaged_verify_cmd(task_prompt))
    plan, cascade_plan, trait = _build_dispatch_plan_and_cascade(
        args, task_prompt, resolved_ws, trellis_context, trellis_hint,
        package_floor, effective, cascade_policy, receipt)
    receipt['complexity_routing'] = plan
    receipt['escalation_trace'] = []
    receipt['exec_roles'] = list(plan['initial_roles'])
    receipt['dispatch_id'] = f"dsp-{uuid.uuid4().hex[:12]}"
    return None, plan, resolved_ws, cascade_plan, trait, (package_floor, eligible_roles)
