"""Extracted submodule ``dispatch_cmd_escalation_prep`` from ``dispatch_command.py``."""

import subprocess
from collections.abc import Mapping
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.orchestration.dispatch.dispatch_executor_profile import capture_git_workspace_snapshot
from synodx.orchestration.dispatch import escalation_handoff as _eh, escalation_workspace as _ew

from synodx.interfaces.cli.dispatch_cmd_receipt_quota import _seat_credit_multiplier
from synodx.interfaces.cli.dispatch_cmd_plan_binding import (
    _decision_for,
    _finalize_blocked_attempt,
    _gate_escalation,
)
from synodx.interfaces.cli.dispatch_cmd_package_select import _select_for_step
from synodx.interfaces.cli.dispatch_cmd_plan_draft import (
    _actual_cost_value,
    _settle_attempt_l2,
    _sync_l2_trial_receipt,
)
from synodx.interfaces.cli.dispatch_cmd_attempt_finish import _hold_terminal_result


def _settle_unsettled_l2(root, snapshot, attempt_summary, receipt, attempts,
                         last_reason, attempt_out, now_ts):
    """Settle a still-open L2 snapshot when an attempt leaves the happy path."""
    if not (isinstance(snapshot, dict) and snapshot.get('applied') is True
            and snapshot.get('settled') is not True):
        return
    started_now = attempt_out.get('started') is True
    if started_now:
        actual_cost = _actual_cost_value(
            {'cost_usd': attempt_out.get('cost_usd')})
        regressed = True
    else:
        actual_cost, regressed = 0.0, False
    _settle_attempt_l2(
        root, snapshot, attempt_summary, receipt,
        actual_cost=actual_cost, regressed=regressed, now_ts=now_ts)
    _sync_l2_trial_receipt(receipt, attempts, last_reason)


def _take_prefetched_selection(state, step_roles, chosen_view, chosen_effective,
                               probe_budget, author_families, failed_attempts,
                               now_ts):
    cached = state.pop('prefetched_selection', None)
    if not isinstance(cached, Mapping):
        return None
    if cached.get('step_roles') != tuple(step_roles):
        return None
    if tuple(failed_attempts or ()) or now_ts != cached.get('now_ts'):
        return None
    if probe_budget != cached.get('probe_budget'):
        return None
    if chosen_view != cached.get('config_view'):
        return None
    if chosen_effective != cached.get('effective'):
        return None
    if set(author_families or ()) != cached.get('author_families'):
        return None
    selection = cached.get('selection')
    return selection if isinstance(selection, Mapping) else None


def _active_wave(state, attempt_index):
    from synodx.orchestration.dispatch.wave_worktree_integrator import is_active_scheduler_lease_covering
    from synodx.policy.quorum.dispatch_supervision import resolve_supervision_policy
    args = state.get('args')
    lease = getattr(args, '_parent_scheduler_lease_id', None)
    policy = resolve_supervision_policy(state.get('effective'))
    # Selection precedes launch registration. The live wave lease owns the entire WP.
    if (not lease or type(attempt_index) is not int or attempt_index != 1 or state.get('failed_attempts')
            or state.get('attempt_started') or not policy or not policy['enabled']):
        return False
    return is_active_scheduler_lease_covering(state['root'], lease, state.get('resolved_ws'))


def _cooling_status(state, seat, active):
    from synodx.orchestration.dispatch.dispatch_executor_profile import (
        compute_executor_fingerprint, match_executor_profile,
    )
    from synodx.storage.ledgers.store_project_capability_matrix import (
        _cooldown_entry_identity, lookup_active_cooldown, load_project_known_quota,
    )
    pool, model = seat.get('pool'), seat.get('model')
    if not isinstance(active, dict) or not pool or not model:
        return 'unknown'
    entries = [_cooldown_entry_identity(k, value) for k, value in active.items()]
    if any(pair is None for pair in entries):
        return 'unknown'
    if state.get('root') and load_project_known_quota(state['root']).get((pool, model), {}).get('quota_exhausted') is True:
        return 'cooled'
    if not any(pair and pair[:2] == (pool, model) for pair in entries):
        return 'clear'
    evidence = seat.get('evidence') or {}
    tier = evidence.get('evidence_tier')
    entry = match_executor_profile(state['executors'], pool, model, mode='work')
    if not entry or not tier:
        return 'unknown'
    fp = compute_executor_fingerprint(entry, mode='work')
    if not fp:
        return 'unknown'
    match = lookup_active_cooldown(active, pool, model, evidence_tier=tier, fingerprint=fp)
    if match is None:
        return 'clear'
    if not isinstance(match, Mapping) or not match:
        return 'unknown'
    if match.get('fingerprint') != fp or match.get('evidence_tier') != tier:
        return 'unknown'
    return 'cooled'


def _correct_selection(state, selection, now_ts, select):
    from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns
    from synodx.interfaces.cli.dispatch_cmd_receipt_quota import _seat_credit_multiplier
    seats = selection.get('exec_seats')
    if not selection.get('ok') or not seats:
        return selection
    first = seats[0]

    def blocked(reason):
        details = dict(reason=reason, previous=first.get('profile_id'),
                       attempted=bool(state.get('fresh_cooldown_reselected')))
        return dict(ok=False, hold=dict(code=reason, message=reason, gaps=[]),
                    selection_diagnostics=dict(selection_correction=details))
    try:
        active = load_project_active_cooldowns(state['root'], now_ts=now_ts)
        status = _cooling_status(state, first, active)
    except (ValueError, TypeError, OSError, RuntimeError):
        return blocked('fresh_cooldown_unverified')
    if status == 'clear':
        return selection
    if status != 'cooled':
        return blocked('fresh_cooldown_unverified')
    args = state['args']
    if not first.get('role') or not first.get('profile_id'):
        return blocked('fresh_cooldown_unverified')
    if (getattr(args, 'expected_exec_profile', None) or getattr(args, 'expected_exec_role', None)
            or any(first.get('role') in (view.get('role_model_bindings') or {}) for view in
                   (state['effective'], state.get('config_view', {}).get('selection_policy') or {}))):
        return blocked('fresh_cooldown_locked')
    if state.get('fresh_cooldown_reselected'):
        return blocked('fresh_cooldown_limit')
    # A failed attempt consumes the same budget as a successful one.
    state['fresh_cooldown_reselected'] = True
    active = load_project_active_cooldowns(state['root'], now_ts=now_ts)
    if _cooling_status(state, first, active) != 'cooled':
        return blocked('fresh_cooldown_changed')
    candidate = select(active, 0)
    if not candidate.get('ok') or not candidate.get('exec_seats'):
        return blocked('fresh_cooldown_shortage')
    replacement = candidate['exec_seats'][0]
    if (replacement.get('role') != first.get('role') or len(candidate['exec_seats']) != 1
            or {seat.get('role') for seat in candidate.get('audit_seats', ())}
            != {seat.get('role') for seat in selection.get('audit_seats', ())}):
        return blocked('fresh_cooldown_role_mismatch')
    if replacement.get('cost_source') == 'unknown':
        return blocked('fresh_cooldown_cost_unknown_or_paid')
    cost = _seat_credit_multiplier(replacement, candidate.get('allocation'), replacement['role'])
    if type(cost) not in (float, int) or cost != 0 or not replacement.get('profile_id'):
        return blocked('fresh_cooldown_cost_unknown_or_paid')
    if (replacement.get('profile_id') == first.get('profile_id')
            or (first.get('pool'), first.get('model')) == (replacement.get('pool'), replacement.get('model'))):
        return blocked('fresh_cooldown_unchanged')
    latest = load_project_active_cooldowns(state['root'], now_ts=now_ts)
    if not _active_wave(state, 1):
        return blocked('fresh_cooldown_lease_changed')
    if _cooling_status(state, replacement, latest) != 'clear':
        return blocked('fresh_cooldown_unavailable')
    details = dict(reason='fresh_cooldown_reselected', previous=first.get('profile_id'),
                   selected=replacement['profile_id'], attempted=True)
    return dict(candidate, selection_diagnostics=dict(candidate.get('selection_diagnostics') or {},
                                                       selection_correction=details))


def _attempt_selection(state, step_roles, chosen_view, chosen_effective,
                       probe_budget, now_ts, active_cooldowns, attempt_index,
                       author_families):
    failed_attempts = state.get('failed_attempts', ())

    def select(cooldowns, budget):
        return _select_for_step(
            state['root'], state['scan'], chosen_view, state['executors'], step_roles,
            state['audit_roles'], state['args'], state.get('dispatch_policy', state['policy']),
            state['quota'], state['prior_usage'], state['prior_audit'], chosen_effective, now_ts,
            cooldowns, author_families=author_families, quota_low_pools=state['quota_low_pools'],
            probe_budget=budget, probe_budget_state=state['probe_budget_state'],
            package_kwargs=state.get('package_kwargs'), failed_attempts=failed_attempts,
            task_trait=state.get('task_trait'))

    cached = None
    if attempt_index == 1:
        cached = _take_prefetched_selection(
            state, step_roles, chosen_view, chosen_effective, probe_budget,
            author_families, failed_attempts, now_ts)
    selected = cached if cached is not None else select(active_cooldowns, probe_budget)
    if not _active_wave(state, attempt_index):
        return selected
    return _correct_selection(state, selected, now_ts, select)


def _sync_package_round_floors(state) -> None:
    package = state.get('package_kwargs')
    if isinstance(package, dict) and package:
        if 'base_eligible_exec_roles' not in state:
            state['base_eligible_exec_roles'] = tuple(
                package.get('eligible_exec_roles') or ())
        base_eligible = state['base_eligible_exec_roles']
        min_rank = state['current_min_rank']
        free_trial = state['current_free_trial_min_rank']
        eff_floor = (min(min_rank, free_trial)
                     if free_trial is not None else min_rank)
        package['min_exec_rank'] = min_rank
        package['free_trial_min_rank'] = free_trial
        package['eligible_exec_roles'] = tuple(
            role for role in base_eligible
            if ROLE_RANK.get(role, 1) >= eff_floor)


def _record_failed_attempt(state, exec_seat) -> None:
    profile = exec_seat.get('profile_id') or (
        f"{exec_seat['pool']}:{exec_seat['model']}")
    state.setdefault('failed_attempts', []).append((exec_seat['role'], profile))


def _selection_hold_transition(state, receipt, hold, attempt_index,
                               total_steps, step_roles) -> bool:
    if str(hold.get('code')).startswith('fresh_cooldown_') or hold.get('code') == 'execution_claim_mismatch':
        return False
    package = state.get('package_kwargs')
    if package is not None and package:
        if (state.get('current_free_trial_min_rank') is not None
                and attempt_index < total_steps):
            state['current_free_trial_min_rank'] = None
        else:
            return False
    elif attempt_index >= total_steps:
        return False
    receipt['escalation_trace'].append({
        'attempt_index': attempt_index, 'role': step_roles[0],
        'status': 'hold_escalated', 'reason': hold.get('code')})
    return True


def _package_failure_terminal(state, exec_seat, selection) -> bool:
    ran_rank = ROLE_RANK.get(exec_seat.get('role'), 1)
    if ran_rank == 3:
        return True
    if ran_rank == 2:
        state['current_free_trial_min_rank'] = None
        state['current_min_rank'] = 3
        return False
    role = exec_seat.get('role')
    credit = _seat_credit_multiplier(
        exec_seat, selection.get('allocation'), role)
    if (not isinstance(credit, bool) and credit == 0.0
            and state.get('current_free_trial_min_rank') is not None):
        state['free_trials_used'] = int(state.get('free_trials_used') or 0) + 1
        plan = state.get('cascade_plan') if isinstance(
            state.get('cascade_plan'), Mapping) else {}
        max_trials = plan.get('max_free_trials', 1)
        if state['free_trials_used'] >= max_trials:
            state['current_free_trial_min_rank'] = None
    if state.get('current_min_rank') == 1:
        state['current_min_rank'] = 2
    return False


def _escalation_target_available(state, attempt_index, total_steps) -> bool:
    if attempt_index >= total_steps:
        return False
    package = state.get('package_kwargs')
    if not (isinstance(package, Mapping) and package):
        return True
    eligible = package.get('eligible_exec_roles') or ()
    floor = state.get('current_min_rank', 1)
    free_floor = state.get('current_free_trial_min_rank')
    if free_floor is not None:
        floor = min(floor, free_floor)
    return any(ROLE_RANK.get(role, 1) >= floor for role in eligible)


def _handle_attempt_failure(receipt, plan, state, selection, trace,
                            attempt_index, total_steps, exec_seat, code,
                            attempt_out, not_started, attempt_id):
    args, root = state['args'], state['root']
    if not_started:
        if attempt_index < total_steps:
            _gate_escalation(
                root, attempt_id, attempt_out, receipt, trace,
                exec_root=state.get('exec_root'))
        return (receipt, code) if attempt_index >= total_steps else None
    if attempt_index >= total_steps:
        _record_failed_attempt(state, exec_seat)
        return receipt, 2
    block = _gate_escalation(
        root, attempt_id, attempt_out, receipt, trace,
        exec_root=state.get('exec_root'))
    if block is not None:
        _finalize_blocked_attempt(root, args, receipt, attempt_index, block)
        return receipt, 2
    if trace.get('stop_proof_status') != 'proven':
        _finalize_blocked_attempt(
            root, args, receipt, attempt_index, receipt.get('stop_proof') or {})
        return receipt, 2
    _record_failed_attempt(state, exec_seat)
    if state.get('package_kwargs') and _package_failure_terminal(
            state, exec_seat, selection):
        return receipt, 2
    if not _escalation_target_available(state, attempt_index, total_steps):
        return receipt, 2
    hold = _prepare_escalation_handoff(
        receipt, state, selection, trace, attempt_index, exec_seat, code)
    if hold is not None:
        return _hold_terminal_result(
            root, args, receipt, selection, hold, attempt_index,
            state['effective'], state['anchor_intent'], state['recent_records'],
            state['policy_bundle'], state['cumulative_exec_families'],
            task_trait=state.get('task_trait'))
    return None


def _apply_selected_attempt(receipt, selection, chosen_effective, anchor_intent,
                            recent_records, args, policy_bundle, state) -> None:
    seats_payload = {'execution': selection['exec_seats'],
                     'audit': selection['audit_seats']}
    if selection.get('advisory_seats'):
        seats_payload['advisory'] = selection['advisory_seats']
    if chosen_effective.get("s1_review_mode") in ("dual_s1", "dual_s1_or_mixed"):
        roles = [s["role"] for s in selection["audit_seats"]]
        if roles and all(role.startswith("REVIEW-") for role in roles):
            receipt["quorum"] = {
                **(receipt.get("quorum") or {}), "roles": roles, "reviewers": len(roles),
                "supervisors": 0, "s1_review_mode": chosen_effective["s1_review_mode"],
            }
    receipt['seats'] = seats_payload
    receipt['allocation'] = selection['allocation']
    if 'quorum_shortage_resolution' in selection:
        receipt['quorum_shortage_resolution'] = selection['quorum_shortage_resolution']
    receipt['scheduling_decision'] = _decision_for(
        'selected', selection, chosen_effective, anchor_intent,
        recent_records, args, policy_bundle, receipt.get('warnings'),
        task_trait=state.get('task_trait'))


def _capture_escalation_workspace_state(
    exec_root, *, run_subprocess=None, capture_snapshot_fn=None,
) -> dict:
    return _ew._capture_escalation_workspace_state(
        exec_root, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess,
        capture_snapshot_fn=(capture_git_workspace_snapshot
                             if capture_snapshot_fn is None else capture_snapshot_fn))


def _maybe_capture_baseline_state(state, plan, total_steps, **kwargs):
    kwargs.setdefault('run_subprocess', subprocess.run)
    kwargs.setdefault('capture_workspace_state_fn', _capture_escalation_workspace_state)
    return _eh._maybe_capture_baseline_state(state, plan, total_steps, **kwargs)


def _prepare_escalation_handoff(receipt, state, selection, trace, attempt_index,
                                exec_seat, code, **kwargs):
    kwargs.setdefault('run_subprocess', subprocess.run)
    kwargs.setdefault('capture_workspace_state_fn', _capture_escalation_workspace_state)
    return _eh._prepare_escalation_handoff(
        receipt, state, selection, trace, attempt_index, exec_seat, code, **kwargs)
