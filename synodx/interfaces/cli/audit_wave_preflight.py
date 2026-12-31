"""Audit wave preflight validation and mutable state construction (Layer 6)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command as dc
from synodx.policy.config.config_schema_and_merge import shortage_advisory_allowed
from synodx.interfaces.cli.audit_wave_advisory_plan import _advisory_allowed_roles, _effective_policy_digest, _set_req_attr
from synodx.interfaces.cli.audit_wave_artifacts import _new_wave_id
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks, _resolve_roles_for_sample_req
from synodx.interfaces.cli.audit_wave_validation import _extract_author_families, _req_attr, _validate_package_entry

_VALID_STATUSES = frozenset(('completed', 'failed', 'held'))


def _collect_occupancy(
    orchestrator: Any,
    active_profiles: set[str],
    active_pools: dict[str, int],
    pool_ids: list[str],
    in_flight_profiles: Any = None,
) -> tuple[set[str], dict[str, Any], int]:
    busy_raw, counts_raw = orchestrator._merged_in_flight()
    external_busy = set(busy_raw or ())
    busy = set(external_busy)
    busy.update(active_profiles)
    counts: dict[str, int] = {str(k): int(v) for k, v in (counts_raw or {}).items()}
    for pool_id, cnt in active_pools.items():
        counts[pool_id] = counts.get(pool_id, 0) + cnt
    now_ts = int(time.time())
    limits = orchestrator.pool_tracker.effective_limits(
        pool_ids=pool_ids,
        now_ts=now_ts,
        active_in_flight=counts,
    )
    # Profiles still marked occupied whose future already settled: stop is not yet
    # confirmed, so they keep a slot. Futures still running are counted by the
    # caller via len(active_futures) and must not be counted twice here.
    settled = {str(p) for p in (in_flight_profiles or ())}
    unconfirmed_stop = {
        str(p) for p in active_profiles
        if str(p) not in settled and str(p) not in external_busy
    }
    external_in_flight = (
        max(len(external_busy), sum(max(0, int(v)) for v in (counts_raw or {}).values()))
        + len(unconfirmed_stop)
    )
    return busy, limits, external_in_flight


def _validate_wave_package_entry(
    wp_id: Any,
    spec: Any,
    shared_seen_outputs: set[str],
) -> dict[str, Any]:
    """Validate one package with zero filesystem side effects."""
    valid, reason = _validate_package_entry(wp_id, spec, shared_seen_outputs)
    if not valid:
        raise ValueError(f'{wp_id}:{reason}')
    auth_ok, author_families, auth_reason = _extract_author_families(spec, wp_id=wp_id)
    if not auth_ok:
        raise ValueError(f'{wp_id}:{auth_reason}')
    requests = dict(spec['requests'])
    sample_req = next(iter(requests.values()))
    expected_roles, view, effective = _resolve_roles_for_sample_req(sample_req)
    sample_digest = _effective_policy_digest(view)
    for req in requests.values():
        if req is sample_req:
            continue
        _, req_view, _ = _resolve_roles_for_sample_req(req)
        if _effective_policy_digest(req_view) != sample_digest:
            raise ValueError(f'{wp_id}:policy_digest_mismatch')
    formal_roles = {r for r in requests if not cda.ADVISORY_ROLE_RE.fullmatch(r)}
    advisory_roles = {r for r in requests if cda.ADVISORY_ROLE_RE.fullmatch(r)}
    if formal_roles != set(expected_roles):
        raise ValueError(f'{wp_id}:requests_roles_mismatch')
    if advisory_roles:
        if (effective.get('advisory_seats_enabled') is not True
                and not shortage_advisory_allowed(effective)):
            raise ValueError(f'{wp_id}:advisory_seats_disabled')
        if not advisory_roles.issubset(_advisory_allowed_roles(effective)):
            raise ValueError(f'{wp_id}:requests_roles_mismatch')
    raw_limits = effective.get('pool_concurrency_limits')
    return {
        'spec': spec, 'requests': requests, 'sample_req': sample_req,
        'expected_roles': list(expected_roles),
        'advisory_roles': sorted(advisory_roles),
        'author_families': author_families,
        'selection_policy': view['selection_policy'],
        'effective_policy_digest': _effective_policy_digest(view),
        'advisory_seats_enabled': effective.get('advisory_seats_enabled') is True,
        'shortage_advisory_allowed': shortage_advisory_allowed(effective),
        'advisory_seat_count': effective.get('advisory_seat_count', 1),
        'shortage_strategy': effective.get('audit_quorum_shortage_strategy', 'strict_hold'),
        'pool_concurrency_limits': (dict(raw_limits)
                                    if isinstance(raw_limits, Mapping) else {}),
        'effective': effective,
        'root': str(Path(_req_attr(sample_req, 'project_root')).resolve()),
        'pool_ids': [str(k) for k in (raw_limits or {}).keys()],
    }


def _build_wave_state_impl(
    wp_id: str,
    entry: Mapping[str, Any],
    shared_seen_outputs: set[str],
    *,
    hooks: _AuditWaveHooks,
) -> dict[str, Any]:
    """Build mutable wave state after whole-wave preflight passed."""
    spec = entry['spec']
    requests = dict(entry['requests'])
    explicit_advisory_roles = sorted(entry['advisory_roles'])
    advisory_roles = set(explicit_advisory_roles)
    hooks.add_auto_advisory_requests(
        wp_id, requests, entry['sample_req'], advisory_roles,
        {'advisory_seats_enabled': entry['advisory_seats_enabled'],
         'advisory_seat_count': entry['advisory_seat_count']}, shared_seen_outputs,
    )
    role_requirements = hooks.build_role_requirements(requests, entry['effective'])
    state_spec = dict(spec)
    state_spec['requests'] = requests
    return {
        'spec': state_spec,
        'sample_req': entry['sample_req'],
        'expected_roles': list(entry['expected_roles']),
        'expected_formal_roles': list(entry['expected_roles']),
        'effective_formal_roles': list(entry['expected_roles']),
        'remaining_roles': list(entry['expected_roles']),
        'expected_advisory_roles': sorted(advisory_roles),
        'remaining_advisory_roles': sorted(advisory_roles),
        'advisory_role_sources': {
            role: ('explicit_required' if role in explicit_advisory_roles else 'optional')
            for role in advisory_roles
        },
        'formal_expected_cost': 0.0,
        'inherited_exec_cost': float(spec.get('inherited_exec_cost', 0.0)),
        'advisory_paid_cost_cap_ratio': entry['selection_policy'].get('advisory_paid_cost_cap_ratio', 0.20),
        'spent_advisory_cost': 0.0, 'spent_advisory_attempts': {},
        'locked_advisory_cost': 0.0, 'locked_advisory_costs': {},
        'omitted_optional_advisory_roles': [], 'advisory_cap_hold': None,
        'author_families': entry['author_families'],
        'role_requirements': role_requirements,
        'selected_families': set(),
        'reasons': [],
        'strict_feasible_confirmed': False,
        'shortage_triggered': False,
        'shortage_aborted': False,
        'shortage_round': 0,
        'shortage_acl_rejected': set(),
        'shortage_resolution': None,
        'shortage_capability_snapshot': None,
        'locked_formal_profiles': {},
        'locked_advisory_profiles': {},
        'locked_formal_seats': {},
        'locked_advisory_seats': {},
        'used_profiles': set(),
        'selection_policy': entry['selection_policy'],
        'effective_policy_digest': entry['effective_policy_digest'],
        'advisory_seats_enabled': entry['advisory_seats_enabled'],
        'shortage_advisory_allowed': entry.get(
            'shortage_advisory_allowed',
            shortage_advisory_allowed(entry['effective'])),
        'shortage_strategy': entry['shortage_strategy'],
        'pool_concurrency_limits': dict(entry['pool_concurrency_limits']),
        'audit_capability_policy': dict(dc._audit_capability_policy(entry['effective'])),
        'wp_id': wp_id,
        'project_root': entry.get('root'),
        'advisory_seat_count': entry['advisory_seat_count'],
        'effective': entry['effective'],
        'shared_seen_outputs': shared_seen_outputs,
    }


def _collect_sibling_outputs(
    pending: Mapping[str, dict[str, Any]],
    wave_output_path: Any,
    root: Path,
) -> tuple[str, ...]:
    """Collect all in-root wave output paths for read-only snapshot exclusion."""
    root_resolved = Path(root).resolve()
    rels: list[str] = []

    def _add(raw: Any) -> None:
        if raw is None:
            return
        try:
            candidate = Path(raw)
            resolved = (candidate.resolve() if candidate.is_absolute()
                        else (root_resolved / candidate).resolve())
            if resolved.is_dir():
                return
            rel = resolved.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            return
        if rel and rel != '.' and rel not in rels:
            rels.append(rel)

    for state in pending.values():
        for req in state['spec']['requests'].values():
            for attr in ('raw_output', 'receipt', 'wp_audit_receipt'):
                _add(_req_attr(req, attr))
            if _req_attr(req, '_planned_advisory_task') is not None:
                _add(_req_attr(req, 'task_file'))
    _add(wave_output_path)
    return tuple(rels)


def _preflight_audit_wave_packages_impl(
    packages: Mapping[str, Mapping[str, Any]],
    wave_output_path: Path | str | None = None,
    *,
    hooks: _AuditWaveHooks,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    if not isinstance(packages, Mapping) or not packages:
        raise ValueError('invalid_packages_mapping')
    shared_seen_outputs: set[str] = set()
    if wave_output_path is not None:
        resolved = str(Path(wave_output_path).resolve())
        if Path(wave_output_path).exists():
            raise ValueError('wave_output_exists')
        shared_seen_outputs.add(resolved)
    pool_ids: set[str] = set()
    wave_roots: set[str] = set()
    validated: dict[str, dict[str, Any]] = {}
    for wp_id, spec in packages.items():
        entry = _validate_wave_package_entry(wp_id, spec, shared_seen_outputs)
        validated[wp_id] = entry
        pool_ids.update(entry['pool_ids'])
        wave_roots.add(entry['root'])
    if len(wave_roots) > 1:
        # The whole audit wave is rejected when packages span project roots.
        raise ValueError('cross_project_wave')
    pending = {
        wp_id: _build_wave_state_impl(wp_id, entry, shared_seen_outputs, hooks=hooks)
        for wp_id, entry in validated.items()
    }
    sibling_rels = _collect_sibling_outputs(
        pending, wave_output_path, Path(next(iter(wave_roots)))
    )
    first_eff = next(iter(validated.values()))['effective']
    wave_budget = dc._audit_overflow_budget(SimpleNamespace(), first_eff)
    wave_id = _new_wave_id()
    for state in pending.values():
        state['wave_id'] = wave_id
        state['overflow_budget'] = wave_budget
        requests = state['spec']['requests']
        for role, req in list(requests.items()):
            req = _set_req_attr(req, 'sibling_outputs', sibling_rels)
            requests[role] = _set_req_attr(
                req, '_wave_verified_sibling_outputs', sibling_rels
            )
    return pending, pool_ids
