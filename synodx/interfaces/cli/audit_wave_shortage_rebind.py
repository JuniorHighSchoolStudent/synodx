"""Audit wave quorum-shortage decision binding and advisory ACL retries (Layer 6)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed
from synodx.interfaces.cli.audit_wave_advisory_plan import _cap_exceeded, _handle_advisory_cap, _update_formal_expected_cost
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks

_MAX_ADVISORY_ACL_RETRIES = 4


def _advisory_summary_from_map(advisory_map: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for role in sorted(advisory_map.keys()):
        seat = advisory_map[role]
        rows.append({
            'role': role,
            'profile_id': seat.get('profile_id'),
            'pool': seat.get('pool'),
            'model_id': seat.get('model') or seat.get('model_id'),
            'family': seat.get('family'),
            'tier': 'tier_s1',
            'voting_weight': 0,
            'advisory_only': True,
        })
    return rows


def _rebind_degraded_seats(
    raw_degraded: Any,
    formal_map: Mapping[str, Mapping[str, Any]],
) -> Any:
    if not isinstance(raw_degraded, list):
        return raw_degraded
    rebound: list[Any] = []
    for entry in raw_degraded:
        if not isinstance(entry, Mapping):
            rebound.append(entry)
            continue
        updated_entry = dict(entry)
        role = str(updated_entry.get('role') or '')
        seat = formal_map.get(role)
        if isinstance(seat, Mapping) and seat.get('profile_id'):
            updated_entry['profile_id'] = str(seat['profile_id'])
            updated_entry['tier'] = str(
                seat.get('tier')
                or seat.get('capability_tier')
                or updated_entry.get('tier')
                or ''
            )
            for key in ('pool', 'pool_id', 'model', 'model_id', 'family', 'origin_family'):
                if key in seat and seat[key] is not None:
                    updated_entry[key] = seat[key]
        rebound.append(updated_entry)
    return rebound


def _rebind_shortage_decision(
    qsr: Mapping[str, Any],
    snapshot: Mapping[str, Any] | None,
    formal_map: Mapping[str, Mapping[str, Any]],
    advisory_map: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    updated_qsr = copy.deepcopy(dict(qsr))
    updated_snap = copy.deepcopy(dict(snapshot)) if isinstance(snapshot, Mapping) else None
    snap_digest = (
        (updated_snap.get('capability_snapshot_digest') if updated_snap else None)
        or updated_qsr.get('capability_snapshot_digest')
    )
    all_profiles = sorted(
        [str(s.get('profile_id') or '') for s in formal_map.values()]
        + [str(s.get('profile_id') or '') for s in advisory_map.values()]
    )
    if isinstance(snap_digest, str) and snap_digest and all_profiles:
        decision_id = cda._decision_id(
            snap_digest,
            str(updated_qsr.get('strategy') or ''),
            updated_qsr.get('effective_quorum') or [],
            all_profiles,
        )
        updated_qsr['allocation_decision_id'] = decision_id
        if updated_snap is not None:
            updated_snap['allocation_decision_id'] = decision_id
    updated_qsr['advisory_seats'] = _advisory_summary_from_map(advisory_map)
    if isinstance(updated_qsr.get('degraded_seats'), list):
        updated_qsr['degraded_seats'] = _rebind_degraded_seats(
            updated_qsr['degraded_seats'],
            formal_map,
        )
    return updated_qsr, updated_snap


def _pair_advisory_seats_with_acl(
    advisory_seats: Any,
    target_roles: list[str],
    selection_policy: Mapping[str, Any],
    rejected: set[str],
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Map allocator advisory seats onto target_roles, returning ACL rejections."""
    matched: dict[str, dict[str, Any]] = {}
    newly_rejected: set[str] = set()
    used_profiles: set[str] = set()
    seats_list = [dict(s) for s in (advisory_seats or ()) if isinstance(s, Mapping)]
    for role in target_roles:
        for seat in seats_list:
            seat_role = str(seat.get('role') or '').strip()
            if seat_role and seat_role != role:
                continue
            pid = str(seat.get('profile_id') or '').strip()
            pool = str(seat.get('pool') or '').strip()
            if not pid or pid in used_profiles or pid in rejected:
                continue
            if not evaluate_pool_role_allowed(pool, role, selection_policy):
                newly_rejected.add(pid)
                continue
            bound = dict(seat)
            bound['role'] = role
            matched[role] = bound
            used_profiles.add(pid)
            break
    return matched, newly_rejected


def _shortage_target_advisory_roles(
    state: Mapping[str, Any],
    base_sel: Mapping[str, Any],
) -> list[str]:
    expected = list(state.get('expected_advisory_roles') or ())
    if expected:
        return expected
    roles: list[str] = []
    for seat in (base_sel.get('advisory_seats') or ()):
        if isinstance(seat, Mapping):
            role = str(seat.get('role') or '').strip()
            if role and role not in roles:
                roles.append(role)
    if roles:
        return roles
    seat_count = max(1, int(state.get('advisory_seat_count') or 1))
    return [f'ADVISORY-{i}' for i in range(1, seat_count + 1)]


def _resolve_shortage_advisory_acl_impl(
    state: dict[str, Any],
    base_sel: Mapping[str, Any],
    remaining_roles: list[str],
    excluded: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> tuple[Mapping[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str]] | None:
    target_roles = _shortage_target_advisory_roles(state, base_sel)
    rejected: set[str] = set()
    current_sel: Mapping[str, Any] = base_sel
    for attempt in range(_MAX_ADVISORY_ACL_RETRIES + 1):
        qsr = current_sel.get('quorum_shortage_resolution')
        if not (isinstance(qsr, Mapping) and qsr.get('triggered') is True):
            return None
        formal_map = {
            str(s['role']): dict(s)
            for s in (current_sel.get('audit_seats') or ())
            if isinstance(s, Mapping) and s.get('role')
        }
        advisory_map, newly_rejected = _pair_advisory_seats_with_acl(
            current_sel.get('advisory_seats'), target_roles, state['selection_policy'], rejected
        )
        if len(advisory_map) == len(target_roles):
            return current_sel, formal_map, advisory_map, rejected
        if not newly_rejected or attempt >= _MAX_ADVISORY_ACL_RETRIES:
            return None
        rejected.update(newly_rejected)
        next_sel = hooks.select_for_state(
            state, remaining_roles, excluded, rejected, {},
            advisory_role=tuple(target_roles) or None,
            apply_advisory_budget=False,
        )
        if not (isinstance(next_sel, Mapping) and next_sel.get('ok')):
            return None
        current_sel = next_sel
    return None


def _shortage_advisory_seat_count(
    state: Mapping[str, Any],
    advisory_map: Mapping[str, Any],
) -> int:
    seat_count = max(len(advisory_map), int(state.get('advisory_seat_count') or 1))
    for role in advisory_map:
        if cda.ADVISORY_ROLE_RE.fullmatch(str(role)):
            seat_count = max(seat_count, int(str(role).split('-', 1)[1]))
    return seat_count


def _ensure_shortage_advisory_requests(
    state: dict[str, Any],
    advisory_map: Mapping[str, Any],
    *,
    hooks: _AuditWaveHooks,
) -> None:
    """Synthesize advisory requests for shortage-locked roles missing from spec."""
    requests = state['spec']['requests']
    missing = [r for r in advisory_map if r not in requests]
    if missing:
        adv_roles = set(state.get('expected_advisory_roles') or ())
        seen = state.get('shared_seen_outputs')
        seen_outputs = seen if isinstance(seen, set) else set()
        seat_count = _shortage_advisory_seat_count(state, advisory_map)
        hooks.add_auto_advisory_requests(
            state.get('wp_id') or '', requests, state['sample_req'], adv_roles,
            {'advisory_seats_enabled': True, 'advisory_seat_count': seat_count},
            seen_outputs,
        )
        if callable(hooks.build_role_requirements) and state.get('effective') is not None:
            state['role_requirements'] = hooks.build_role_requirements(
                requests, state.get('effective') or {})
    for key in ('expected_advisory_roles', 'remaining_advisory_roles'):
        current = list(state.get(key) or ())
        for role in advisory_map:
            if role in requests and role not in current:
                current.append(role)
        state[key] = current


def _try_activate_shortage_impl(
    state: dict[str, Any],
    remaining_roles: list[str],
    excluded: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> bool:
    if (state['shortage_triggered'] or state['strict_feasible_confirmed']
            or state['selected_families']
            or not (state['advisory_seats_enabled'] or state.get('shortage_advisory_allowed'))
            or state['shortage_strategy'] == 'strict_hold'):
        return False
    base_sel = hooks.select_for_state(
        state, remaining_roles, excluded, set(), {},
        advisory_role=tuple(state.get('expected_advisory_roles') or ()) or None,
        apply_advisory_budget=False,
    )
    if _cap_exceeded(base_sel):
        role = next(iter(state['expected_advisory_roles']), 'ADVISORY-1')
        state['advisory_role_sources'][role] = 'shortage_required'
        _handle_advisory_cap(state, role)
        return False
    if not (isinstance(base_sel, Mapping) and base_sel.get('ok')):
        return False
    qsr = base_sel.get('quorum_shortage_resolution')
    if not (isinstance(qsr, Mapping) and qsr.get('triggered') is True):
        return False
    resolved = _resolve_shortage_advisory_acl_impl(
        state, base_sel, remaining_roles, excluded, hooks=hooks)
    if resolved is None:
        state['reasons'].append('advisory_acl_exhausted')
        return False
    final_sel, formal_map, advisory_map, acl_rejected = resolved
    final_qsr = final_sel.get('quorum_shortage_resolution')
    if not (isinstance(final_qsr, Mapping) and final_qsr.get('triggered') is True):
        state['reasons'].append('advisory_acl_exhausted')
        return False
    updated_qsr, updated_snap = _rebind_shortage_decision(
        final_qsr, final_sel.get('shortage_capability_snapshot'), formal_map, advisory_map
    )
    state['shortage_triggered'] = True
    _ensure_shortage_advisory_requests(state, advisory_map, hooks=hooks)
    for role in advisory_map:
        state.setdefault('advisory_role_sources', {})[role] = 'shortage_required'
    state['shortage_round'] = 0
    state['shortage_acl_rejected'] = set(acl_rejected)
    state['shortage_resolution'] = updated_qsr
    state['shortage_capability_snapshot'] = updated_snap
    state['effective_formal_roles'] = [
        r for r in state['expected_formal_roles'] if r in formal_map
    ]
    state['remaining_roles'] = [
        r for r in state['remaining_roles'] if r in formal_map
    ]
    state['locked_formal_profiles'] = {r: str(s['profile_id']) for r, s in formal_map.items()}
    state['locked_advisory_profiles'] = {r: str(s['profile_id']) for r, s in advisory_map.items()}
    state['locked_formal_seats'] = formal_map
    _update_formal_expected_cost(state, formal_map.values())
    state['locked_advisory_seats'] = advisory_map
    return True
