"""Audit wave shortage dispatch rounds and result finalization (Layer 6)."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.interfaces.cli.audit_wave_execution import _submit_audit_picks_impl
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks
from synodx.interfaces.cli.audit_wave_shortage_recovery import _collect_locked_picks, _verify_shortage_lock_stability_impl


def _dispatch_shortage_round_impl(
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
    if state['shortage_aborted']:
        return False
    requests = state['spec']['requests']
    missing_adv_req = [
        r for r in state['locked_advisory_profiles'] if r not in requests
    ]
    if missing_adv_req:
        state['reasons'].append('shortage_advisory_required_failed')
        state['shortage_aborted'] = True
        return False
    if state['shortage_round'] > 0 and (state['remaining_roles'] or state['remaining_advisory_roles']):
        if not _verify_shortage_lock_stability_impl(state, hooks=hooks):
            return False
    state['shortage_round'] += 1
    dispatched = False
    local_limits = dict(limits)
    formal_picks = _collect_locked_picks(
        state['remaining_roles'], state['locked_formal_seats'],
        busy, isolated_profiles, state['used_profiles'],
        local_limits, active_pools, state['pool_concurrency_limits'],
    )
    if formal_picks and _submit_audit_picks_impl(
        executor, wp_id, state, formal_picks, max_parallel,
        active_futures, active_profiles, active_pools, pool_ids,
        external_in_flight, local_limits, is_advisory=False, hooks=hooks,
    ):
        dispatched = True
    adv_picks = _collect_locked_picks(
        state['remaining_advisory_roles'], state['locked_advisory_seats'],
        busy | active_profiles, isolated_profiles, state['used_profiles'],
        local_limits, active_pools, state['pool_concurrency_limits'],
    )
    if adv_picks and _submit_audit_picks_impl(
        executor, wp_id, state, adv_picks, max_parallel,
        active_futures, active_profiles, active_pools, pool_ids,
        external_in_flight, local_limits, is_advisory=True, hooks=hooks,
    ):
        dispatched = True
    return dispatched


def _finalize_shortage_wp_impl(
    wp_id: str,
    state: dict[str, Any],
    wp_seats: Mapping[str, Mapping[str, Any]],
    shortage_decisions_out: dict[str, dict[str, Any]],
) -> bool:
    """Populate shortage_decisions_out and return True if WP must be deferred."""
    qsr = state['shortage_resolution'] or {}
    snapshot = state['shortage_capability_snapshot']
    if isinstance(snapshot, Mapping):
        snapshot = {**snapshot,
                    'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION}
    decision = {
        **dict(qsr),
        'tier_taxonomy_version': qsr.get(
            'tier_taxonomy_version', CURRENT_TIER_TAXONOMY_VERSION),
        'decision_id': qsr.get('allocation_decision_id'),
        'effective_policy_digest': state['effective_policy_digest'],
        'capability_snapshot': snapshot,
    }
    shortage_decisions_out[wp_id] = decision
    defer = bool(state.get('shortage_aborted'))
    for role in state['effective_formal_roles']:
        if (wp_seats.get(role) or {}).get('status') != 'completed':
            defer = True
    locked_adv = state['locked_advisory_profiles']
    adv_completed = [
        r for r in locked_adv
        if (wp_seats.get(r) or {}).get('status') == 'completed'
    ]
    if not locked_adv or len(adv_completed) != len(locked_adv):
        if 'shortage_advisory_required_failed' not in state['reasons']:
            state['reasons'].append('shortage_advisory_required_failed')
        defer = True
    if 'shortage_decision_id_mismatch' in state['reasons']:
        defer = True
    elif not defer:
        snap = state['shortage_capability_snapshot'] or {}
        snap_digest = snap.get('capability_snapshot_digest') or qsr.get('capability_snapshot_digest')
        actual_profiles = sorted(
            str((wp_seats.get(r) or {}).get('profile_id') or '')
            for r in list(state['effective_formal_roles']) + list(locked_adv.keys())
            if (wp_seats.get(r) or {}).get('profile_id')
        )
        expected_id = cda._decision_id(
            str(snap_digest or ''),
            str(qsr.get('strategy') or ''),
            qsr.get('effective_quorum') or [],
            actual_profiles,
        )
        if expected_id != qsr.get('allocation_decision_id'):
            state['reasons'].append('shortage_decision_id_mismatch')
            defer = True
    return defer


def _canonical_defer_reason(state: Mapping[str, Any], missing: list[str]) -> str:
    reasons = list(dict.fromkeys(str(r) for r in state['reasons'] if r))
    if 'shortage_advisory_required_failed' in reasons:
        return 'shortage_advisory_required_failed'
    if 'shortage_decision_id_mismatch' in reasons:
        return 'shortage_decision_id_mismatch'
    if any('seat_mismatch' in reason or 'mismatch:' in reason for reason in reasons):
        return 'receipt_seat_mismatch'
    if reasons:
        return reasons[0]
    return 'missing_roles' if missing else 'no_eligible_seat'


def _package_advisory_rows(wp_seats: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for role in sorted(r for r in wp_seats if cda.ADVISORY_ROLE_RE.fullmatch(r)):
        entry = dict(wp_seats[role])
        entry.setdefault('verdict', None)
        rows.append({'role': role, **entry})
    return rows


def _apply_advisory_finalization(
    wp_id: str,
    state: dict[str, Any],
    wp_seats: Mapping[str, Mapping[str, Any]],
    deferred_out: dict[str, str],
    advisory_warnings: dict[str, list[dict[str, Any]]],
) -> str | None:
    """Defer WPs with absent or held required advisors and warn on skipped optional ones."""
    role_sources = state.get('advisory_role_sources') or {}
    required_adv = [
        role for role, src in role_sources.items()
        if src in ('explicit_required', 'shortage_required')
    ]
    incomplete_req = [
        role for role in required_adv
        if (not isinstance(wp_seats.get(role), Mapping)
            or wp_seats[role].get('status') == 'hold')
    ]
    adv_defer_reason: str | None = None
    if incomplete_req:
        req_reasons = [
            str(r) for r in dict.fromkeys(state['reasons'])
            if r and any(str(r).startswith(f'{role}:') for role in incomplete_req)
        ]
        if req_reasons:
            deferred_out[wp_id] = '; '.join(req_reasons)
            if any('seat_mismatch' in r or 'mismatch:' in r for r in req_reasons):
                adv_defer_reason = 'receipt_seat_mismatch'
            else:
                adv_defer_reason = req_reasons[0]
        else:
            if 'missing_required_advisory' not in state['reasons']:
                state['reasons'].append('missing_required_advisory')
            deferred_out[wp_id] = 'missing_required_advisory'
            adv_defer_reason = 'missing_required_advisory'
    for role in state['remaining_advisory_roles']:
        if role_sources.get(role) in ('explicit_required', 'shortage_required'):
            continue
        advisory_warnings.setdefault(wp_id, []).append({
            'role': role,
            'status': 'skipped',
            'reason': 'no_eligible_advisory_seat',
        })
    return adv_defer_reason


def _finalize_wave_results_impl(
    pending: Mapping[str, dict[str, Any]],
    seats_out: dict[str, dict[str, dict[str, Any]]],
    advisory_warnings: dict[str, list[dict[str, Any]]],
    *,
    hooks: _AuditWaveHooks,
) -> dict[str, Any]:
    del hooks
    deferred_out: dict[str, str] = {}
    shortage_decisions_out: dict[str, dict[str, Any]] = {}
    packages_out: dict[str, dict[str, Any]] = {}
    for wp_id, state in pending.items():
        wp_seats = seats_out.get(wp_id, {})
        expected_formal = set(state['effective_formal_roles'])
        completed_formal = {
            role for role in expected_formal
            if isinstance(wp_seats.get(role), Mapping)
            and wp_seats[role].get('status') == 'completed'
        }
        missing = sorted(expected_formal - completed_formal)
        shortage_defer = (
            _finalize_shortage_wp_impl(wp_id, state, wp_seats, shortage_decisions_out)
            if state['shortage_triggered'] else False
        )
        adv_defer_reason: str | None = None
        if missing or state['remaining_roles'] or shortage_defer:
            detail = '; '.join(dict.fromkeys(state['reasons'])) or 'no_eligible_seat'
            missing_label = ','.join(missing or state['remaining_roles'])
            deferred_out[wp_id] = (
                f"missing_roles={missing_label}; {detail}" if missing_label else detail
            )
        elif not state.get('advisory_cap_hold'):
            adv_defer_reason = _apply_advisory_finalization(
                wp_id, state, wp_seats, deferred_out, advisory_warnings,
            )
        if state.get('advisory_cap_hold') == 'advisory_paid_cost_cap_exceeded':
            deferred_out[wp_id] = 'advisory_paid_cost_cap_exceeded'
        deferred = wp_id in deferred_out
        if deferred:
            defer_reason = (
                adv_defer_reason
                if adv_defer_reason is not None and not state.get('advisory_cap_hold')
                else _canonical_defer_reason(state, missing)
            )
        else:
            defer_reason = None
        packages_out[wp_id] = {
            'status': 'deferred' if deferred else 'completed',
            'defer_reason': defer_reason,
            'shortage_triggered': bool(state['shortage_triggered']),
            'seats': dict(wp_seats),
            'advisory_seats': _package_advisory_rows(wp_seats),
            'advisory_warnings': list(advisory_warnings.get(wp_id, [])),
            'omitted_optional_advisory_roles': list(state.get('omitted_optional_advisory_roles', [])),
            'spent_advisory_cost': state.get('spent_advisory_cost', 0.0),
            'locked_advisory_cost': state.get('locked_advisory_cost', 0.0),
        }
        if state.get('advisory_cap_hold'):
            packages_out[wp_id]['status'] = 'hold'
            packages_out[wp_id]['hold'] = {'code': state['advisory_cap_hold'],
                                           'message': state['advisory_cap_hold']}
    wave_status = (
        'completed'
        if not deferred_out and packages_out
        and all(p.get('status') == 'completed' for p in packages_out.values())
        else 'deferred'
    )
    if any(state.get('advisory_cap_hold') for state in pending.values()):
        wave_status = 'hold'
    wave_id = next(
        (state.get('wave_id') for state in pending.values() if state.get('wave_id')),
        None)
    result = {
        'status': wave_status,
        **({'code': 'advisory_paid_cost_cap_exceeded'} if wave_status == 'hold' else {}),
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'seats': seats_out,
        'deferred': deferred_out,
        'shortage_decisions': shortage_decisions_out,
        'advisory_warnings': advisory_warnings,
        'packages': packages_out,
    }
    if wave_id:
        result['wave_id'] = wave_id
    return result
