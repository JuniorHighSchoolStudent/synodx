"""Extracted submodule ``dispatch_cmd_local_targets`` from ``dispatch_command.py``."""

import math
import os
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.orchestration.dispatch.dispatch_prompt import compose_prompt
from synodx.policy.routing.task_complexity_router import (
    COMPLEXITY_TO_ROLE,
    ESCALATION_CHAINS,
    parse_declared_complexity,
    resolve_exec_role_plan,
)
from synodx.telemetry.bootstrap.trellis_dispatch_context import (
    build_trellis_dispatch_context,
    compute_trellis_complexity_hint,
)
from synodx.policy.routing.user_selection_policy import (
    normalize_cascade_routing_policy,
    resolve_cascade_floor_plan,
)
from synodx.orchestration.dispatch import dispatch_title_resolver as _dtr

from synodx.interfaces.cli.dispatch_cmd_constants import _infer_task_trait
from synodx.interfaces.cli.dispatch_cmd_holds import _selected_exec_cost
from synodx.interfaces.cli.dispatch_cmd_plan_binding import _hard_min_rank
from synodx.interfaces.cli.dispatch_cmd_package_select import (
    _cache_prefetched_selection,
    _select_package_snapshot,
)


def _free_first_conflict_hold(state, plan, prompt):
    """Explicit positive-cost single role must not skip a feasible free combo."""
    args, effective = state['args'], state['effective']
    if effective.get('cost_balance_mode') != 'free_first_weighted':
        return None
    roles = plan['initial_roles']
    if len(roles) != 1 or roles[0] not in ROLE_RANK:
        return None
    if str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto':
        return None
    package = dict(state.get('package_kwargs') or {})
    if not package:
        return None
    floor = package.get('min_exec_rank', _hard_min_rank(args, prompt))
    if isinstance(floor, bool) or not isinstance(floor, int) or floor not in (1, 2, 3):
        return None
    # Compare every explicit single-role work package at the same legal floor.
    # Spend the shared probe budget once on the full eligible-role snapshot so
    # a feasible free combination is probed before the explicit seat check.
    free_package = {**package, 'eligible_exec_roles': tuple(ROLE_RANK),
                    'min_exec_rank': floor}
    free = _select_package_snapshot(
        state, tuple(ROLE_RANK), free_package, state['probe_budget'])
    # The explicit single-seat check reuses that verified snapshot with zero
    # budget on an isolated copy, so it never re-probes or mutates the budget.
    explicit_package = {**package, 'min_exec_rank': floor}
    explicit = _select_package_snapshot(
        state, (roles[0],), explicit_package, 0, isolated_budget=True)
    _cache_prefetched_selection(state, roles[0], explicit)
    explicit_cost = _selected_exec_cost(explicit)
    if explicit_cost is None or explicit_cost <= 0:
        return None
    free_cost = _selected_exec_cost(free)
    if free_cost is None or free_cost != 0.0:
        return None
    return {'code': 'free_first_conflict',
            'message': 'explicit role skips a feasible free combination; use auto',
            'gaps': ['free_first_conflict']}


_RepoRelativeMaterial = _dtr._RepoRelativeMaterial


_is_forbidden_unc_or_nul = _dtr._is_forbidden_unc_or_nul


_raise_local_target_error = _dtr._raise_local_target_error


_verify_strict_parent_traversal = _dtr._verify_strict_parent_traversal


_resolve_safe_local_target = _dtr._resolve_safe_local_target


_resolve_actual_read_path = _dtr._resolve_actual_read_path


_repo_rel_if_confined = _dtr._repo_rel_if_confined


def _merged_dispatch_materials(inline_files, root, trellis_paths):
    """Merge inline and Trellis materials once, preserving deterministic order."""
    root_path = Path(root)
    merged, seen = [], set()
    for item in inline_files or ():
        actual_path = _resolve_actual_read_path(item, root_path)
        try:
            root_resolved = root_path.resolve()
            rel = (actual_path.relative_to(root_resolved).as_posix()
                   if actual_path != root_resolved and root_resolved in actual_path.parents
                   else None)
        except (OSError, ValueError, RuntimeError):
            rel = None
        key = os.path.normcase(rel if rel is not None else str(actual_path))
        if key in seen:
            continue
        seen.add(key)
        if rel is not None:
            merged.append(_RepoRelativeMaterial(actual_path, rel))
        else:
            merged.append(actual_path)
    for rel in trellis_paths or ():
        if not isinstance(rel, str) or not rel:
            continue
        key = os.path.normcase(rel)
        if key in seen:
            continue
        seen.add(key)
        merged.append(_RepoRelativeMaterial(root_path / rel, rel))
    return merged


def _trellis_dispatch_inputs(args, root, effective, task_prompt):
    context = build_trellis_dispatch_context(
        root, effective, role_kind="executor",
        trellis_task=getattr(args, 'trellis_task', None))
    hint = compute_trellis_complexity_hint(context)
    merged = _merged_dispatch_materials(
        list(getattr(args, 'inline_file', None) or []), root,
        context.get('material_paths') or [])
    prompt, materials = compose_prompt(task_prompt, merged)
    return context, hint, prompt, materials


def _apply_trellis_complexity_hint(plan, args, hint, spec_count, *,
                                   package_floor=None, cost_balance_mode=None):
    updated = dict(plan) if isinstance(plan, Mapping) else plan
    count = (spec_count if isinstance(spec_count, int)
             and not isinstance(spec_count, bool) and spec_count >= 0 else 0)
    updated['trellis_spec_count'] = count
    updated['trellis_complexity_hint'] = hint
    auto_roles = str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto'
    explicit_auto = getattr(args, 'complexity', 'auto') == 'auto'
    if not (auto_roles and explicit_auto and isinstance(hint, Mapping)
            and hint.get('recommended_min_complexity') == 'medium'):
        return updated
    classification = updated.get('classification')
    if not isinstance(classification, Mapping) or classification.get(
            'complexity') != 'simple':
        return updated
    if package_floor == 1:
        updated['trellis_hint_suppressed_reason'] = 'strict_package_floor_e3'
        return updated
    if (package_floor is None and cost_balance_mode == 'free_first_weighted'
            and updated.get('auto_escalate') is True):
        updated['trellis_hint_suppressed_reason'] = (
            'free_first_weighted_auto_escalate')
        return updated
    role = COMPLEXITY_TO_ROLE['medium']
    updated_classification = dict(classification)
    updated_classification.update({
        'complexity': 'medium',
        'recommended_exec_role': role,
        'escalation_chain': list(ESCALATION_CHAINS[role]),
        'source': 'trellis_hint',
        'reasons': [
            *list(classification.get('reasons') or []),
            *list(hint.get('reasons') or []),
            'trellis complexity hint raised simple->medium',
        ],
    })
    updated['classification'] = updated_classification
    updated['initial_roles'] = [role]
    updated['escalation_chain'] = (
        list(ESCALATION_CHAINS[role]) if updated.get('auto_escalate') else [role])
    return updated


def _auto_escalate_effective(args) -> bool:
    raw = getattr(args, 'auto_escalate', None)
    return True if raw is None else bool(raw)


def _resolve_cascade_plan(args, task_prompt, trait, effective, cascade_policy) -> dict:
    from synodx.interfaces.cli.dispatch_wave import _ACTIVE_CLAIM_CTX
    active_claim = _ACTIVE_CLAIM_CTX.get()
    in_wave_claim = (
        isinstance(active_claim, tuple) and len(active_claim) == 3
        and bool(getattr(args, 'expected_exec_role', None))
        and bool(getattr(args, 'expected_exec_profile', None)))
    auto_escalate = True if in_wave_claim else _auto_escalate_effective(args)
    cascade_plan = resolve_cascade_floor_plan(
        task_trait=trait,
        cost_balance_mode=(effective.get('cost_balance_mode')
                           if isinstance(effective, Mapping) else None),
        auto_escalate=auto_escalate,
        explicit_complexity=getattr(args, 'complexity', 'auto'),
        prompt_declared_complexity=parse_declared_complexity(task_prompt),
        explicit_exec_roles=getattr(args, 'exec_roles', 'auto'),
        policy=cascade_policy)
    if in_wave_claim:
        orch, sid, _claim = active_claim
        stages = getattr(orch, '_stages', None)
        if not isinstance(stages, Mapping):
            stages = getattr(orch, 'stages', None)
        stage = stages.get(sid) if isinstance(stages, Mapping) else None
        if stage is not None:
            closed = (stage.get('free_trial_closed', False)
                      if isinstance(stage, Mapping)
                      else getattr(stage, 'free_trial_closed', False))
            used = (stage.get('free_trials_used', 0)
                    if isinstance(stage, Mapping)
                    else getattr(stage, 'free_trials_used', 0))
            if closed is True or used >= cascade_plan['max_free_trials']:
                cascade_plan['free_trial_min_rank'] = None
                cascade_plan['effective_start_min_rank'] = (
                    cascade_plan['baseline_min_rank'])
    return cascade_plan


def _build_dispatch_complexity_plan(args, task_prompt, resolved_ws, trellis_context,
                                    trellis_hint, package_floor, effective,
                                    cascade_policy=None, cascade_plan=None):
    """Route on pure task_prompt while suppressing spec noise for strict free-first [E3]."""
    spec_count = trellis_context.get('spec_count', 0)
    auto_roles = str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto'
    explicit_auto = getattr(args, 'complexity', 'auto') == 'auto'
    raw_escalate = getattr(args, 'auto_escalate', None)
    auto_escalate_eff = _auto_escalate_effective(args)
    cost_mode = (effective.get('cost_balance_mode')
                 if isinstance(effective, Mapping) else None)
    if cascade_policy is None:
        cascade_policy = normalize_cascade_routing_policy(
            effective.get('cascade_routing_policy')
            if isinstance(effective, Mapping) else None)
    package_mode = package_floor is not None or getattr(args, 'wp_id', None)
    suppress_length = bool(
        package_mode
        and cascade_policy.get('suppress_prompt_length_for_packages') is True
        and cost_mode == 'free_first_weighted'
        and auto_roles and explicit_auto and auto_escalate_eff
        and isinstance(cascade_plan, Mapping)
        and cascade_plan.get('effective_start_min_rank') == 1)
    suppress_spec_signal = (
        suppress_length
        or (package_floor == 1)
        or (package_floor is None and cost_mode == 'free_first_weighted'
            and auto_roles and explicit_auto and auto_escalate_eff))
    router_spec_count = 0 if suppress_spec_signal else spec_count
    plan = resolve_exec_role_plan(
        args.exec_roles, task_prompt, explicit_complexity=getattr(args, 'complexity', 'auto'),
        auto_escalate=raw_escalate, allowed_write_set=resolved_ws,
        trellis_spec_count=router_spec_count)
    plan = _apply_trellis_complexity_hint(
        plan, args, trellis_hint, spec_count, package_floor=package_floor,
        cost_balance_mode=cost_mode)
    if suppress_length:
        updated = dict(plan)
        classification = plan.get('classification')
        if isinstance(classification, Mapping):
            cls = dict(classification)
            reasons = [reason for reason in (cls.get('reasons') or [])
                       if 'prompt has' not in str(reason)
                       and 'write set has' not in str(reason)
                       and 'trellis spec count' not in str(reason)]
            cls.update({
                'complexity': 'simple',
                'recommended_exec_role': 'EXEC-E3',
                'escalation_chain': list(ESCALATION_CHAINS['EXEC-E3']),
                'source': 'structured_package_free_first',
                'reasons': [*reasons,
                            'structured package free-first suppresses prompt length'],
            })
            updated['classification'] = cls
        updated['initial_roles'] = ['EXEC-E3']
        updated['escalation_chain'] = list(ESCALATION_CHAINS['EXEC-E3'])
        updated['prompt_length_suppressed_reason'] = 'structured_package_free_first'
        plan = updated
    return plan


def _build_dispatch_plan_and_cascade(args, task_prompt, resolved_ws, trellis_context,
                                     trellis_hint, package_floor, effective,
                                     cascade_policy, receipt):
    trait = _infer_task_trait(receipt, args, task_prompt, effective)
    cascade_plan = _resolve_cascade_plan(
        args, task_prompt, trait, effective, cascade_policy)
    receipt['cascade_routing'] = {
        **cascade_plan,
        'escalate_on_verify_failure': cascade_policy['escalate_on_verify_failure'],
    }
    plan = _build_dispatch_complexity_plan(
        args, task_prompt, resolved_ws, trellis_context, trellis_hint,
        package_floor, effective, cascade_policy=cascade_policy,
        cascade_plan=cascade_plan)
    return plan, cascade_plan, trait


_PRICING_RATE_KEYS = ('input_per_1m_usd', 'output_per_1m_usd',
                      'cached_input_per_1m_usd', 'reasoning_per_1m_usd')


def _candidate_pool_model(candidate):
    pool = next((candidate.get(key) for key in (
        'pool', 'backend_pool_id', 'account_group_id', 'runtime')
        if isinstance(candidate.get(key), str) and candidate.get(key).strip()), '')
    model = next((candidate.get(key) for key in (
        'model_id', 'model', 'exact_model_id', 'observed_model_id')
        if isinstance(candidate.get(key), str) and candidate.get(key).strip()), '')
    return str(pool).strip(), str(model).strip()


def _candidate_explicitly_free(candidate):
    if not isinstance(candidate, Mapping):
        return False
    cost, source = candidate.get('cost_usd'), candidate.get('cost_source')
    if (not isinstance(cost, bool) and isinstance(cost, (int, float))
            and float(cost) == 0.0 and isinstance(source, str)
            and source.strip() and source.strip().lower() != 'unknown'):
        normalized = source.strip().lower()
        if 'free' in normalized or normalized in (
                'explicit_zero', 'zero_cost', 'explicit_zero_cost'):
            return True
    if not any(key in candidate for key in ('input_per_1m_usd', 'output_per_1m_usd')):
        return False
    rates = []
    for key in _PRICING_RATE_KEYS:
        if candidate.get(key) is None:
            continue
        value = candidate.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or float(value) < 0):
            return False
        rates.append(float(value))
    return bool(rates) and all(rate == 0.0 for rate in rates)
