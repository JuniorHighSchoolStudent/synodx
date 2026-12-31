"""Audit wave shortage lock recovery and stability verification (Layer 6)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli.audit_wave_advisory_plan import _cap_exceeded, _handle_advisory_cap, _update_formal_expected_cost
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks
from synodx.interfaces.cli.audit_wave_shortage_rebind import _pair_advisory_seats_with_acl, _rebind_shortage_decision
from synodx.interfaces.cli.audit_wave_subset_planning import _pool_remaining_capacity
from synodx.interfaces.cli.audit_wave_validation import _normalize_family


def _abort_shortage_stability(state: dict[str, Any]) -> bool:
    state['reasons'].append('shortage_decision_id_mismatch')
    state['shortage_aborted'] = True
    return False


def _select_degraded_recovery_seat_impl(
    state: dict[str, Any],
    role: str,
    excl_pids: set[str],
    fixed_profiles: set[str],
    excl_fams: set[str],
    role_excluded: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> Mapping[str, Any] | None:
    """Fallback seat selection for degraded shortage roles (e.g. REVIEW-2)."""
    qsr = state.get('shortage_resolution')
    if not isinstance(qsr, Mapping):
        return None
    if qsr.get('strategy') != 'advisory_plus_2r1s_degraded':
        return None
    degraded_roles = set(qsr.get('degraded_roles') or ())
    if role not in degraded_roles and role != 'REVIEW-2':
        return None
    sel = hooks.select_for_state(
        state,
        state['expected_formal_roles'],
        state['author_families'],
        state['shortage_acl_rejected'],
        {},
        exclude_profiles=role_excluded,
        advisory_role=tuple(state.get('expected_advisory_roles') or ()) or None,
        apply_advisory_budget=False,
    )
    if not (isinstance(sel, Mapping) and sel.get('ok')):
        return None
    candidates = [
        s for s in (sel.get('audit_seats') or ())
        if isinstance(s, Mapping)
        and str(s.get('profile_id') or '') not in excl_pids
        and str(s.get('profile_id') or '') not in fixed_profiles
        and _normalize_family(s.get('family') or s.get('origin_family')) not in excl_fams
    ]
    return next((s for s in candidates if s.get('role') == role), None)


def _recover_advisory_shortage_roles_impl(
    state: dict[str, Any],
    rec_adv: list[str],
    base_forbidden: set[str],
    excluded_map: Mapping[str, Any],
    recovered: set[str],
    *,
    hooks: _AuditWaveHooks,
    cand_adv_profiles: dict[str, str] | None = None,
    cand_adv_seats: dict[str, dict[str, Any]] | None = None,
    cand_formal_seats: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Re-select recovered advisory shortage roles while keeping remaining seats fixed."""
    formal_src = cand_formal_seats if cand_formal_seats is not None else (state.get('locked_formal_seats') or {})
    locked_formal_pids = {
        str(s.get('profile_id') or '')
        for s in formal_src.values()
        if isinstance(s, Mapping) and s.get('profile_id')
    }
    adv_select_excl = set(base_forbidden) - locked_formal_pids
    for role in rec_adv:
        adv_select_excl.update(excluded_map.get(role) or ())
    sel = hooks.select_for_state(
        state,
        state['expected_formal_roles'],
        state['author_families'],
        state['shortage_acl_rejected'],
        {},
        exclude_profiles=adv_select_excl,
        advisory_role=tuple(rec_adv),
        apply_advisory_budget=True,
    )
    if _cap_exceeded(sel):
        _handle_advisory_cap(state, rec_adv[0])
        return False
    if not (isinstance(sel, Mapping) and sel.get('ok')):
        return False
    matched_adv, _ = _pair_advisory_seats_with_acl(
        sel.get('advisory_seats'), list(rec_adv), state['selection_policy'],
        state['shortage_acl_rejected'],
    )
    staged: dict[str, tuple[str, dict[str, Any]]] = {}
    seen_pids: set[str] = set()
    for role in rec_adv:
        fresh_seat = matched_adv.get(role)
        fresh_pid = str(fresh_seat.get('profile_id') or '') if isinstance(fresh_seat, Mapping) else ''
        if (not fresh_pid or fresh_pid in base_forbidden
                or fresh_pid in adv_select_excl or fresh_pid in seen_pids):
            return False
        seen_pids.add(fresh_pid)
        staged[role] = (fresh_pid, dict(fresh_seat))
    prof_dst = cand_adv_profiles if cand_adv_profiles is not None else state['locked_advisory_profiles']
    seat_dst = cand_adv_seats if cand_adv_seats is not None else state['locked_advisory_seats']
    for role, (fresh_pid, fresh_seat) in staged.items():
        prof_dst[role] = fresh_pid
        seat_dst[role] = fresh_seat
        base_forbidden.add(fresh_pid)
        if cand_adv_profiles is None:
            recovered.discard(role)
    return True


def _validate_seats_against_joint_snapshot(
    state: Mapping[str, Any],
    joint_snap: Mapping[str, Any] | None,
    cand_formal_seats: Mapping[str, Mapping[str, Any]],
    cand_adv_seats: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Verify every completed, in-flight, fixed, and recovered seat against joint snapshot."""
    if not isinstance(joint_snap, Mapping):
        return True
    raw_rows = joint_snap.get('candidates')
    if raw_rows is None:
        raw_rows = joint_snap.get('entries')
    if not isinstance(raw_rows, list) or not raw_rows:
        return True
    by_pid = {
        str(r.get('profile_id') or '').strip(): r
        for r in raw_rows
        if isinstance(r, Mapping) and str(r.get('profile_id') or '').strip()
    }
    role_reqs = state.get('role_requirements') if isinstance(state.get('role_requirements'), Mapping) else {}
    for seats_map in (cand_formal_seats, cand_adv_seats):
        for role, seat in seats_map.items():
            pid = str(seat.get('profile_id') or '').strip() if isinstance(seat, Mapping) else ''
            row = by_pid.get(pid)
            if not isinstance(row, Mapping):
                return False
            req = role_reqs.get(role)
            if isinstance(req, Mapping):
                ok, _ = cda.is_audit_candidate_eligible(row, **cda._eligibility_kwargs(req))
                if not ok:
                    return False
    return True


def _verify_and_publish_shortage_recovery(
    state: dict[str, Any],
    cand_formal_profiles: dict[str, str],
    cand_formal_seats: dict[str, dict[str, Any]],
    cand_adv_profiles: dict[str, str],
    cand_adv_seats: dict[str, dict[str, Any]],
    recovered: set[str],
    to_discard: set[str],
    hooks: _AuditWaveHooks,
) -> bool:
    joint_sel = hooks.select_for_state(
        state, state['expected_formal_roles'], state['author_families'],
        state['shortage_acl_rejected'], {},
        advisory_role=tuple(state.get('expected_advisory_roles') or ()) or None,
        apply_advisory_budget=False,
    )
    if not (isinstance(joint_sel, Mapping) and joint_sel.get('ok') is True):
        return _abort_shortage_stability(state)
    joint_snap = joint_sel.get('shortage_capability_snapshot')
    joint_qsr = joint_sel.get('quorum_shortage_resolution')
    reqs = state.get('role_requirements') if isinstance(state.get('role_requirements'), Mapping) else {}
    needs_exclusive = any(
        isinstance(r, Mapping) and r.get('require_readonly_fs_exclusive') is True
        for r in reqs.values()
    )
    if needs_exclusive and (not isinstance(joint_snap, Mapping) or not isinstance(joint_qsr, Mapping)):
        return _abort_shortage_stability(state)
    target_snap = joint_snap if isinstance(joint_snap, Mapping) else state.get('shortage_capability_snapshot')
    if not _validate_seats_against_joint_snapshot(state, target_snap, cand_formal_seats, cand_adv_seats):
        return _abort_shortage_stability(state)
    base_qsr = joint_qsr if isinstance(joint_qsr, Mapping) else state.get('shortage_resolution')
    new_qsr, new_snap = (
        _rebind_shortage_decision(base_qsr, target_snap, cand_formal_seats, cand_adv_seats)
        if isinstance(base_qsr, Mapping) else (None, None)
    )
    state['locked_formal_profiles'] = cand_formal_profiles
    state['locked_formal_seats'] = cand_formal_seats
    state['locked_advisory_profiles'] = cand_adv_profiles
    state['locked_advisory_seats'] = cand_adv_seats
    _update_formal_expected_cost(state, state['locked_formal_seats'].values())
    if new_qsr is not None:
        state['shortage_resolution'] = new_qsr
        state['shortage_capability_snapshot'] = new_snap
    for role in to_discard:
        recovered.discard(role)
    state['shortage_recovered_once'] = True
    return True


def _recover_shortage_roles_impl(
    state: dict[str, Any],
    recovered: set[str],
    excluded_map: Mapping[str, Any],
    *,
    hooks: _AuditWaveHooks,
) -> bool:
    """Re-select only recovered shortage roles in temp state and publish atomically."""
    cand_formal_profiles = dict(state['locked_formal_profiles'])
    cand_formal_seats = dict(state['locked_formal_seats'])
    cand_adv_profiles = dict(state['locked_advisory_profiles'])
    cand_adv_seats = dict(state['locked_advisory_seats'])
    fixed_formal = {r: s for r, s in cand_formal_seats.items() if r not in recovered and s.get('profile_id')}
    fixed_adv = {r: s for r, s in cand_adv_seats.items() if r not in recovered and s.get('profile_id')}
    fixed_profiles = {str(s['profile_id']) for s in list(fixed_formal.values()) + list(fixed_adv.values())}
    fixed_formal_fams = {
        _normalize_family(s.get('family') or s.get('origin_family')) for s in fixed_formal.values()
    } - {''}
    base_forbidden = set(state.get('used_profiles') or ()) | fixed_profiles
    to_discard: set[str] = set()

    for role in [r for r in state['remaining_roles'] if r in recovered]:
        excl_fams = set(state['author_families']) | fixed_formal_fams
        excl_pids = set(base_forbidden) | set(excluded_map.get(role) or ())
        sel = hooks.select_for_state(
            state, [role], excl_fams, state['shortage_acl_rejected'], {},
            exclude_profiles=excl_pids,
        )
        if not (isinstance(sel, Mapping) and sel.get('ok')):
            fresh_seat = _select_degraded_recovery_seat_impl(
                state, role, excl_pids, fixed_profiles, excl_fams,
                set(excluded_map.get(role) or ()), hooks=hooks,
            )
            if fresh_seat is None:
                return _abort_shortage_stability(state)
        else:
            fresh_seat = next(
                (s for s in (sel.get('audit_seats') or ())
                 if isinstance(s, Mapping) and s.get('role') == role),
                None,
            )
        fresh_pid = str(fresh_seat.get('profile_id') or '') if isinstance(fresh_seat, Mapping) else ''
        if not fresh_pid or fresh_pid in excl_pids or fresh_pid in fixed_profiles:
            return _abort_shortage_stability(state)
        cand_formal_profiles[role] = fresh_pid
        cand_formal_seats[role] = dict(fresh_seat)
        fixed_profiles.add(fresh_pid)
        base_forbidden.add(fresh_pid)
        fam = _normalize_family(fresh_seat.get('family') or fresh_seat.get('origin_family'))
        if fam:
            fixed_formal_fams.add(fam)
        to_discard.add(role)

    rec_adv = [r for r in state['remaining_advisory_roles'] if r in recovered]
    if rec_adv:
        if not _recover_advisory_shortage_roles_impl(
            state, rec_adv, base_forbidden, excluded_map, recovered, hooks=hooks,
            cand_adv_profiles=cand_adv_profiles, cand_adv_seats=cand_adv_seats,
            cand_formal_seats=cand_formal_seats,
        ):
            return _abort_shortage_stability(state)
        to_discard.update(rec_adv)

    return _verify_and_publish_shortage_recovery(
        state, cand_formal_profiles, cand_formal_seats, cand_adv_profiles,
        cand_adv_seats, recovered, to_discard, hooks,
    )


def _verify_shortage_lock_stability_impl(
    state: dict[str, Any],
    *,
    hooks: _AuditWaveHooks,
) -> bool:
    """Re-probe occupancy-free shortage allocation on later rounds to catch profile drift."""
    excluded_map = state.get('role_excluded_profiles') or {}
    raw_rec = state.get('recovered_roles')
    active_roles = set(state.get('remaining_roles') or ()) | set(state.get('remaining_advisory_roles') or ())
    if isinstance(raw_rec, set) and (raw_rec & active_roles):
        return _recover_shortage_roles_impl(state, raw_rec, excluded_map, hooks=hooks)
    adv_exc: set[str] = set()
    for role in state.get('remaining_advisory_roles') or ():
        adv_exc.update(excluded_map.get(role) or ())
    sel = hooks.select_for_state(
        state,
        state['expected_formal_roles'],
        state['author_families'],
        state['shortage_acl_rejected'],
        {},
        exclude_profiles=adv_exc or None,
        advisory_role=tuple(state.get('expected_advisory_roles') or ()) or None,
        apply_advisory_budget=False,
    )
    if not (isinstance(sel, Mapping) and sel.get('ok')):
        return _abort_shortage_stability(state)
    fresh_formal_seats = {
        str(s.get('role')): s
        for s in (sel.get('audit_seats') or ())
        if isinstance(s, Mapping) and s.get('role')
    }
    fresh_formal = {
        r: str(s.get('profile_id') or '')
        for r, s in fresh_formal_seats.items()
    }
    target_adv = list(state['expected_advisory_roles']) or ['ADVISORY-1']
    matched_adv, _ = _pair_advisory_seats_with_acl(
        sel.get('advisory_seats'), target_adv, state['selection_policy'],
        state['shortage_acl_rejected'],
    )
    for role in state['remaining_roles']:
        if (fresh_formal.get(role) or '') != state['locked_formal_profiles'].get(role):
            return _abort_shortage_stability(state)
    for role in state['remaining_advisory_roles']:
        fresh_seat = matched_adv.get(role) or {}
        if str(fresh_seat.get('profile_id') or '') != state['locked_advisory_profiles'].get(role):
            return _abort_shortage_stability(state)
    return True


def _collect_locked_picks(
    roles: list[str],
    locked_seats: Mapping[str, Mapping[str, Any]],
    busy: set[str],
    isolated_profiles: set[str],
    used_profiles: set[str],
    limits: Mapping[str, Any],
    active_pools: Mapping[str, int],
    state_pool_limits: Mapping[str, Any],
) -> list[tuple[str, str, str, str | None, Mapping[str, Any]]]:
    picks: list[tuple[str, str, str, str | None, Mapping[str, Any]]] = []
    local_pools = dict(active_pools)
    local_limits = dict(limits)
    for role in roles:
        seat = locked_seats.get(role)
        if not isinstance(seat, Mapping):
            continue
        pid = str(seat.get('profile_id') or '').strip()
        pool = str(seat.get('pool') or '').strip()
        family = _normalize_family(seat.get('family'))
        if not pid or pid in busy or pid in isolated_profiles or pid in used_profiles:
            continue
        cap = _pool_remaining_capacity(pool, local_limits, local_pools, state_pool_limits)
        if cap is not None and cap <= 0:
            continue
        if pool:
            local_pools[pool] = local_pools.get(pool, 0) + 1
            if pool in local_limits and isinstance(local_limits[pool], int):
                local_limits[pool] = max(0, local_limits[pool] - 1)
        picks.append((role, pid, pool, family, seat))
    return picks
