"""Audit wave subset planning and joint feasibility probes (Layer 6)."""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from typing import Any

from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks
from synodx.interfaces.cli.audit_wave_validation import _normalize_family

_MAX_SUBSET_PROBES = 8


def _pool_remaining_capacity(
    pool_id: str,
    limits: Mapping[str, Any],
    active_pools: Mapping[str, int],
    state_pool_limits: Mapping[str, Any],
) -> int | None:
    if not pool_id:
        return None
    caps: list[int] = []
    if pool_id in limits:
        lim = limits[pool_id]
        if isinstance(lim, int) and not isinstance(lim, bool):
            caps.append(lim)
    cfg_lim = state_pool_limits.get(pool_id)
    if isinstance(cfg_lim, int) and not isinstance(cfg_lim, bool):
        caps.append(max(0, cfg_lim - int(active_pools.get(pool_id, 0))))
    return min(caps) if caps else None


def _sel_shortage_triggered(sel: Any) -> bool:
    if not isinstance(sel, Mapping):
        return False
    for holder in (sel, sel.get('allocation')):
        if not isinstance(holder, Mapping):
            continue
        qsr = holder.get('quorum_shortage_resolution')
        if isinstance(qsr, Mapping) and qsr.get('triggered') is True:
            return True
    return False


def _permanent_joint_feasible_impl(
    state: dict[str, Any],
    roles: list[str],
    excluded: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> bool:
    """Occupancy-free strict-hold probe: can these roles ever be served jointly?"""
    if not roles:
        return True
    sel = hooks.select_for_state(state, roles, excluded, set(), {}, strict=True)
    if _sel_shortage_triggered(sel):
        return False
    return bool(isinstance(sel, Mapping) and sel.get('ok'))


def _dispatchable_seats(
    chosen_seats: Any,
    subset: tuple[str, ...],
    busy: set[str],
    isolated_profiles: set[str],
    excluded: set[str],
) -> list[tuple[str, str, str, str | None, Mapping[str, Any]]]:
    """Filter allocator seats down to roles and profiles this wave may still take."""
    picks: list[tuple[str, str, str, str | None, Mapping[str, Any]]] = []
    seen_roles: set[str] = set()
    seen_profiles: set[str] = set()
    for seat in chosen_seats or ():
        if not isinstance(seat, Mapping):
            continue
        role = str(seat.get('role') or '').strip()
        profile_id = str(seat.get('profile_id') or '').strip()
        pool_id = str(seat.get('pool') or '').strip()
        family = _normalize_family(seat.get('family'))
        if not role or role not in subset or role in seen_roles:
            continue
        if not profile_id or profile_id in busy or profile_id in isolated_profiles:
            continue
        if profile_id in seen_profiles:
            continue
        if family and family in excluded:
            continue
        seen_roles.add(role)
        seen_profiles.add(profile_id)
        picks.append((role, profile_id, pool_id, family, seat))
    return picks


def _plan_package_subset_impl(
    state: dict[str, Any],
    remaining_roles: list[str],
    excluded: set[str],
    busy: set[str],
    limits: dict[str, Any],
    isolated_profiles: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> tuple[list[tuple[str, str, str, str | None, Mapping[str, Any]]], bool]:
    """Largest occupancy-feasible strict subset that keeps untouched roles feasible."""
    probes = 0
    full_permanent = _permanent_joint_feasible_impl(
        state, remaining_roles, excluded, hooks=hooks)
    probes += 1
    if full_permanent:
        state['strict_feasible_confirmed'] = True
    else:
        state['reasons'].append('joint_infeasible_permanent')
    effective_busy = set(busy) | set(state['used_profiles'])
    for size in range(len(remaining_roles), 0, -1):
        if not full_permanent and size == len(remaining_roles):
            continue
        for subset in itertools.combinations(remaining_roles, size):
            if probes >= _MAX_SUBSET_PROBES:
                break
            probes += 1
            sel = hooks.select_for_state(
                state, list(subset), excluded, effective_busy, limits, strict=True
            )
            if not isinstance(sel, Mapping) or not sel.get('ok'):
                hold = sel.get('hold') if isinstance(sel, Mapping) else None
                state['reasons'].append(str(hold or 'no_eligible_seats'))
                continue
            if not state['shortage_triggered'] and _sel_shortage_triggered(sel):
                state['reasons'].append('unexpected_shortage_in_strict_probe')
                continue
            picks = _dispatchable_seats(
                sel.get('audit_seats'), subset, effective_busy, isolated_profiles, excluded
            )
            if not picks:
                continue
            rest = [r for r in remaining_roles if r not in subset]
            taken = {fam for _role, _pid, _pool, fam, _seat in picks if fam}
            if not rest:
                return picks, full_permanent
            if probes >= _MAX_SUBSET_PROBES:
                break
            probes += 1
            if _permanent_joint_feasible_impl(state, rest, excluded | taken, hooks=hooks):
                return picks, full_permanent
            state['reasons'].append('remaining_roles_joint_infeasible')
        if probes >= _MAX_SUBSET_PROBES:
            break
    return [], full_permanent
