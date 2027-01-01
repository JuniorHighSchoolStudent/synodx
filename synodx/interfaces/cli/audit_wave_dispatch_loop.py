"""Audit wave advisory planning, package round dispatch and completion loop (Layer 6)."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed
from synodx.runtime.io_primitives import atomic_write_json
from synodx.interfaces.cli.audit_wave_advisory_plan import _advisory_budget_remaining, _cap_exceeded, _handle_advisory_cap, _optional_cap_omitted, _record_advisory_attempt_settlement, _update_formal_expected_cost
from synodx.interfaces.cli.audit_wave_artifacts import _cleanup_staging_paths, _logical_audit_id
from synodx.interfaces.cli.audit_wave_execution import _submit_audit_picks_impl
from synodx.interfaces.cli.audit_wave_failover import _append_unique_reason, _build_failover_attempt_record, _has_governance_veto, _is_overflow_outcome, _merge_failover_records, _outcome_confirmed_not_spawned, _outcome_process_spawned_tristate, _overflow_policy_blocked_code, _record_advisory_warning, _seat_entry_from_outcome, _update_wave_attempt_counter
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks, remember_quota_failure
from synodx.interfaces.cli.audit_wave_shortage_dispatch import _dispatch_shortage_round_impl, _settle_uncommitted_overflow_reservations
from synodx.interfaces.cli.audit_wave_shortage_rebind import _MAX_ADVISORY_ACL_RETRIES, _try_activate_shortage_impl
from synodx.interfaces.cli.audit_wave_subset_planning import _pool_remaining_capacity
from synodx.interfaces.cli.audit_wave_validation import _normalize_family
from synodx.interfaces.cli.dispatch_working_tree_promotion import evaluate_wave_overflow_promotion, settle_role_overflow_reservation


def _plan_advisory_picks_impl(
    state: dict[str, Any],
    busy: set[str],
    limits: Mapping[str, Any],
    active_pools: Mapping[str, int],
    isolated_profiles: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> list[tuple[str, str, str, str | None, Mapping[str, Any]]]:
    """Select non-shortage advisory seats with bounded static ACL and pool retries."""
    _update_formal_expected_cost(state, state.get('locked_formal_seats', {}).values())
    remaining_advisory = [str(r).strip() for r in state['remaining_advisory_roles'] if str(r).strip()]
    if not remaining_advisory:
        return []
    picks: list[tuple[str, str, str, str | None, Mapping[str, Any]]] = []
    chosen_profiles: set[str] = set()
    local_pools = dict(active_pools)
    local_limits = dict(limits)
    for target_role in remaining_advisory:
        rejected: set[str] = set()
        for attempt in range(_MAX_ADVISORY_ACL_RETRIES + 1):
            exclude_busy = (
                set(busy) | set(isolated_profiles) | set(state['used_profiles'])
                | chosen_profiles | rejected
            )
            sel = hooks.select_for_state(
                state, (), state['author_families'], exclude_busy, local_limits,
                strict=True, advisory_role=target_role
            )
            if _cap_exceeded(sel):
                _handle_advisory_cap(state, target_role)
                break
            advisory_seats = (sel.get('advisory_seats') or ()) if isinstance(sel, Mapping) else ()
            if (not advisory_seats and state['advisory_role_sources'].get(target_role) == 'optional'
                    and _optional_cap_omitted(sel)):
                _handle_advisory_cap(state, target_role)
                break
            if not advisory_seats and state['selected_families']:
                fallback_fams = set(state['author_families']) | set(state['selected_families'])
                sel = hooks.select_for_state(
                    state, (), fallback_fams, exclude_busy, local_limits,
                    strict=True, advisory_role=target_role
                )
                advisory_seats = (
                    (sel.get('advisory_seats') or ()) if isinstance(sel, Mapping) else ()
                )
            if _cap_exceeded(sel):
                _handle_advisory_cap(state, target_role)
                break
            if not advisory_seats:
                if (state['advisory_role_sources'].get(target_role) == 'optional'
                        and hooks.confirm_optional_cap(state, target_role, fallback_fams
                            if state['selected_families'] else state['author_families'],
                            exclude_busy, local_limits, sel)):
                    _handle_advisory_cap(state, target_role)
                break
            picked = None
            added_reject = False
            for raw_seat in advisory_seats:
                if not isinstance(raw_seat, Mapping):
                    continue
                seat_role = str(raw_seat.get('role') or '').strip()
                if seat_role and seat_role != target_role:
                    continue
                pid = str(raw_seat.get('profile_id') or '').strip()
                pool = str(raw_seat.get('pool') or '').strip()
                if not pid or pid in exclude_busy:
                    continue
                if not evaluate_pool_role_allowed(pool, target_role, state['selection_policy']):
                    rejected.add(pid)
                    added_reject = True
                    continue
                cap = _pool_remaining_capacity(
                    pool, local_limits, local_pools, state['pool_concurrency_limits']
                )
                if cap is not None and cap <= 0:
                    rejected.add(pid)
                    added_reject = True
                    continue
                paid_cost = float(raw_seat.get('credit_multiplier') or 0.0)
                planned_cost = sum(float(p[4].get('credit_multiplier') or 0.0) for p in picks)
                if paid_cost > _advisory_budget_remaining(state) - planned_cost + 1e-9:
                    _handle_advisory_cap(state, target_role)
                    break
                bound = dict(raw_seat)
                bound['role'] = target_role
                picked = (target_role, pid, pool, _normalize_family(raw_seat.get('family')), bound)
                break
            if picked is not None:
                picks.append(picked)
                chosen_profiles.add(picked[1])
                if picked[2]:
                    local_pools[picked[2]] = local_pools.get(picked[2], 0) + 1
                    if picked[2] in local_limits and isinstance(local_limits[picked[2]], int):
                        local_limits[picked[2]] = max(0, local_limits[picked[2]] - 1)
                break
            if not added_reject or attempt >= _MAX_ADVISORY_ACL_RETRIES:
                break
    return [] if state.get('advisory_cap_hold') else picks


def _dispatch_package_round_impl(
    executor: ThreadPoolExecutor,
    wp_id: str,
    state: dict[str, Any],
    busy: set[str],
    limits: dict[str, Any],
    max_parallel: int,
    active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str],
    active_pools: dict[str, int],
    isolated_profiles: set[str],
    pool_ids: set[str],
    external_in_flight: int,
    *,
    hooks: _AuditWaveHooks,
) -> bool:
    try:
        if state.get('shortage_aborted') or state.get('advisory_cap_hold'):
            return False
        if (external_in_flight + len(active_futures)) >= max_parallel:
            return False
        if state['shortage_triggered']:
            return _dispatch_shortage_round_impl(
                executor, wp_id, state, busy, limits, max_parallel,
                active_futures, active_profiles, active_pools,
                isolated_profiles, pool_ids, external_in_flight, hooks=hooks,
            )
        dispatched = False
        local_limits = dict(limits)
        remaining_roles = [str(r).strip() for r in state['remaining_roles'] if str(r).strip()]
        if remaining_roles:
            excluded = set(state['author_families']) | set(state['selected_families'])
            picks, full_permanent = hooks.plan_package_subset(
                state, remaining_roles, excluded, busy, local_limits, isolated_profiles
            )
            if not full_permanent and _try_activate_shortage_impl(
                state, remaining_roles, excluded, hooks=hooks
            ):
                return _dispatch_shortage_round_impl(
                    executor, wp_id, state, busy, local_limits, max_parallel,
                    active_futures, active_profiles, active_pools,
                    isolated_profiles, pool_ids, external_in_flight, hooks=hooks,
                )
            if state.get('advisory_cap_hold'):
                return dispatched
            if picks and _submit_audit_picks_impl(
                executor, wp_id, state, picks, max_parallel,
                active_futures, active_profiles, active_pools, pool_ids,
                external_in_flight, local_limits, is_advisory=False, hooks=hooks,
            ):
                dispatched = True
        if not state['remaining_roles'] and state['remaining_advisory_roles'] and (external_in_flight + len(active_futures)) < max_parallel:
            adv_picks = hooks.plan_advisory_picks(
                state, busy | active_profiles, local_limits, active_pools, isolated_profiles
            )
            if adv_picks and _submit_audit_picks_impl(
                executor, wp_id, state, adv_picks, max_parallel,
                active_futures, active_profiles, active_pools, pool_ids,
                external_in_flight, local_limits, is_advisory=True, hooks=hooks,
            ):
                dispatched = True
        return dispatched
    finally:
        _settle_uncommitted_overflow_reservations(wp_id, state, active_futures, hooks)


def _settlement_process_spawned(outcome: Mapping[str, Any]) -> bool | None:
    """Resolve process_spawned for paid advisory settlement; conflict fails closed as True."""
    tristate = _outcome_process_spawned_tristate(outcome)
    if tristate is not None:
        return tristate
    layers: list[Any] = [outcome.get('process_spawned')]
    payload = outcome.get('payload')
    if isinstance(payload, Mapping):
        layers.append(payload.get('process_spawned'))
        exec_info = payload.get('execution')
        if isinstance(exec_info, Mapping):
            layers.append(exec_info.get('process_spawned'))
    return True if any(v is True for v in layers) else None


def _maybe_convert_blocked_overflow_to_hold(
    wp_id: str,
    outcome: dict[str, Any],
    state: Mapping[str, Any],
    role: str,
) -> dict[str, Any]:
    """Convert pre-spawn return-path policy-blocked overflow into atomic terminal hold."""
    if outcome.get('_hold_persist_failed') or outcome.get('status') != 'failed':
        return outcome
    raw_payload = outcome.get('payload')
    if not isinstance(raw_payload, Mapping):
        return outcome
    if _has_governance_veto(outcome) or not _outcome_confirmed_not_spawned(outcome):
        return outcome
    blocked_code = _overflow_policy_blocked_code(outcome)
    if blocked_code is None and _is_overflow_outcome(outcome):
        reqs = state.get('role_requirements') or {}
        role_req = reqs.get(role) if isinstance(reqs, Mapping) else None
        if isinstance(role_req, Mapping) and not role_req.get('stripped_packaged_blocks'):
            promo = evaluate_wave_overflow_promotion(state, role, role_req)
            if promo['applicable'] and promo['is_auto_escalation'] and not promo['allowed']:
                blocked_code = promo['reason'] or 'overflow_to_readonly_repo_blocked'
    if blocked_code is None:
        return outcome
    wave_id = outcome.get('wave_id') or state.get('wave_id')
    logical_id = outcome.get('logical_audit_id') or _logical_audit_id(wave_id, wp_id, role)
    payload_copy = dict(raw_payload)
    payload_copy.update({
        'status': 'hold',
        'error_code': blocked_code,
        'reason': blocked_code,
        'process_spawned': False,
    })
    for key, val in (
        ('dispatch_id', outcome.get('dispatch_id')),
        ('attempt_index', outcome.get('attempt_index')),
        ('wave_id', wave_id),
        ('logical_audit_id', logical_id),
    ):
        if val is not None and val != '':
            payload_copy[key] = val
    if isinstance(payload_copy.get('execution'), Mapping):
        exec_copy = dict(payload_copy['execution'])
        exec_copy['error_code'] = blocked_code
        exec_copy['process_spawned'] = False
        payload_copy['execution'] = exec_copy
    staging = outcome.get('_staging_paths')
    staging_receipt = staging.get('receipt') if isinstance(staging, Mapping) else None
    if isinstance(staging_receipt, Path):
        try:
            atomic_write_json(staging_receipt, payload_copy)
        except OSError as exc:
            return {
                **outcome,
                'status': 'failed',
                'receipt': '',
                'reason': f'hold_receipt_persist_failed:{type(exc).__name__}',
                '_hold_persist_failed': True,
            }
    converted = {
        **outcome,
        'status': 'hold',
        'error_code': blocked_code,
        'reason': blocked_code,
        'process_spawned': False,
        'payload': payload_copy,
    }
    if wave_id:
        converted['wave_id'] = wave_id
    if logical_id:
        converted['logical_audit_id'] = logical_id
    return converted


def _settle_advisory_completion(
    wp_id: str,
    role: str,
    status: str,
    outcome: Mapping[str, Any],
    state: dict[str, Any],
) -> None:
    """Settle locked/spent paid advisory cost using conflict-safe spawn proof."""
    cost = state['locked_advisory_costs'].get(role, 0.0)
    payload = outcome.get('payload')
    settlement = dict(payload) if isinstance(payload, Mapping) else {}
    settlement['status'] = status
    if 'attempt_id' in outcome:
        settlement['attempt_id'] = outcome['attempt_id']
    settlement['process_spawned'] = _settlement_process_spawned(outcome)
    settlement.setdefault(
        'attempt_id',
        f"{wp_id}:{role}:{state.get('attempt_counts', {}).get(role, 0)}",
    )
    _record_advisory_attempt_settlement(state, role, cost, settlement)


def _handle_one_completed_future(
    wp_id: str, role: str, profile_id: str, pool_id: str, outcome: dict[str, Any],
    state: dict[str, Any], active_profiles: set[str], active_pools: dict[str, int],
    isolated_profiles: set[str], seats_out: dict[str, dict[str, dict[str, Any]]],
    advisory_warnings: dict[str, list[dict[str, Any]]], hooks: _AuditWaveHooks,
) -> None:
    outcome = _maybe_convert_blocked_overflow_to_hold(wp_id, _update_wave_attempt_counter(state, role, outcome), state, role)
    status = outcome.get('status', 'failed')
    persist_failed = bool(outcome.get('_hold_persist_failed'))
    is_advisory = bool(cda.ADVISORY_ROLE_RE.fullmatch(role))
    ps_tristate = _outcome_process_spawned_tristate(outcome)
    if persist_failed:
        outcome = {**outcome, 'receipt': ''}
        role_src = (state.get('advisory_role_sources') or {}).get(role)
        status = 'hold' if (is_advisory and (role_src in ('explicit_required', 'shortage_required') or state.get('shortage_triggered'))) else 'failed'
    if is_advisory:
        _settle_advisory_completion(wp_id, role, status, outcome, state)
    if persist_failed:
        settle_role_overflow_reservation(state, role, ps_tristate)
        isolated_profiles.add(profile_id)
        active_profiles.add(profile_id)
        _cleanup_staging_paths(outcome.get('_staging_paths') or {}, outcome.get('_final_paths') or {})
    elif status == 'failed':
        failed_record = _build_failover_attempt_record(role, outcome, state)
        if hooks.try_wave_failure_recovery(wp_id, role, profile_id, pool_id, outcome, state, active_profiles, active_pools, isolated_profiles):
            settle_role_overflow_reservation(state, role, ps_tristate, re_queued=True)
            remember_quota_failure(state, role, pool_id, outcome.get('payload') or {}, failed_record)
            state.setdefault('failover_attempt_records', {}).setdefault(role, []).append(failed_record)
            _cleanup_staging_paths(outcome.get('_staging_paths') or {}, outcome.get('_final_paths') or {})
            return
        settle_role_overflow_reservation(state, role, ps_tristate)
        isolated_profiles.add(profile_id)
        active_profiles.add(profile_id)
    elif status == 'hold' and (_has_governance_veto(outcome) or not _outcome_confirmed_not_spawned(outcome)):
        settle_role_overflow_reservation(state, role, ps_tristate)
        isolated_profiles.add(profile_id)
        active_profiles.add(profile_id)
    else:
        eff_ps = True if status == 'completed' and ps_tristate is None else ps_tristate
        settle_role_overflow_reservation(state, role, eff_ps)
        active_profiles.discard(profile_id)
        if pool_id:
            active_pools[pool_id] = max(0, active_pools.get(pool_id, 1) - 1)
    if not persist_failed:
        failover_records = _merge_failover_records(outcome.get('existing_failover_attempts'), (state.get('failover_attempt_records') or {}).get(role))
        hooks.publish_terminal_seat_artifacts(outcome, failover_records)
    resolved_profile = outcome.get('profile_id', profile_id)
    entry = _seat_entry_from_outcome(outcome, status, resolved_profile)
    seats_out[wp_id][role] = entry
    if is_advisory:
        _record_advisory_warning(wp_id, role, outcome, status, resolved_profile, entry['receipt'], state, advisory_warnings)
    if state['shortage_triggered']:
        expected_pid = (state['locked_advisory_profiles'] if is_advisory else state['locked_formal_profiles']).get(role)
        if expected_pid and resolved_profile != expected_pid:
            _append_unique_reason(state, 'shortage_decision_id_mismatch')
    if outcome.get('reason'):
        _append_unique_reason(state, f"{role}:{outcome['reason']}")


def _handle_completed_futures_impl(
    done: Any, active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str], active_pools: dict[str, int],
    isolated_profiles: set[str], seats_out: dict[str, dict[str, dict[str, str]]],
    pending: dict[str, dict[str, Any]], advisory_warnings: dict[str, list[dict[str, Any]]],
    *, hooks: _AuditWaveHooks,
) -> None:
    for done_fut in done:
        wp_id, role, profile_id, pool_id = active_futures.pop(done_fut)
        try:
            outcome = done_fut.result()
        except Exception as exc:
            outcome = {'profile_id': profile_id, 'status': 'failed', 'receipt': '', 'reason': f'future_exception:{type(exc).__name__}:{exc}'}
        _handle_one_completed_future(
            wp_id, role, profile_id, pool_id, outcome, pending[wp_id],
            active_profiles, active_pools, isolated_profiles, seats_out, advisory_warnings, hooks,
        )
