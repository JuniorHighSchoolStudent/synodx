"""Audit wave single-seat execution and pick submission (Layer 6)."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command as dc
from synodx.interfaces.cli.dispatch_wave import _atomic_write_new_json
from synodx.interfaces.cli.audit_wave_advisory_plan import _advisory_budget_remaining, _handle_advisory_cap, _set_req_attr, _update_formal_expected_cost
from synodx.interfaces.cli.audit_wave_artifacts import _fallback_attempt_dispatch_id, _logical_audit_id, _payload_dispatch_id, _payload_duration_ms, _payload_error_code, _seat_metadata, _staging_paths_for_attempt, _verify_audit_receipts
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks, eligible_wave_retry
from synodx.interfaces.cli.audit_wave_subset_planning import _pool_remaining_capacity
from synodx.interfaces.cli.audit_wave_validation import _req_attr
from synodx.interfaces.cli.dispatch_working_tree_promotion import _OVERFLOW_POLICY_BLOCKED_CODES


def _clone_request_for_seat(
    req: Any,
    role: str,
    seat: Mapping[str, Any],
    *,
    seat_requirement: Mapping[str, Any] | None = None,
    author_families: Any = None,
    formal_audit_families: Any = None,
    overflow_budget: Any = None,
    shortage_decision: Mapping[str, Any] | None = None,
) -> Any:
    cloned = copy.deepcopy(req)
    pool = seat.get('pool') or seat.get('pool_id')
    model = seat.get('model') or seat.get('model_id')
    updates: dict[str, Any] = {
        'audit_exec_seat': role,
        'audit_seat_pool': pool,
        'audit_seat_model': model,
        '_wave_scheduled_seat': True,
        '_eligible_competing_pools_by_seat': seat.get('_eligible_competing_pools_by_seat'),
    }
    if seat_requirement is not None:
        updates['seat_requirement'] = dict(seat_requirement)
    if shortage_decision is not None:
        updates['_shortage_decision'] = dict(shortage_decision)
    if author_families and not _req_attr(cloned, 'author_family', None):
        updates['author_family'] = sorted(str(f) for f in author_families if str(f).strip())
    if formal_audit_families and not _req_attr(cloned, 'formal_seat_family', None):
        updates['formal_seat_family'] = sorted(
            str(f) for f in formal_audit_families if str(f).strip())
    if overflow_budget is not None and _req_attr(cloned, '_overflow_budget', None) is None:
        updates['_overflow_budget'] = overflow_budget
    if isinstance(cloned, Mapping):
        return {**dict(cloned), **updates}
    for key, value in updates.items():
        setattr(cloned, key, value)
    return cloned


def _audit_outcome_attempt_index(attempt_idx: int, payload: Any) -> int:
    base = attempt_idx if isinstance(attempt_idx, int) and attempt_idx >= 1 else 1
    raw = payload.get('attempt_index') if isinstance(payload, Mapping) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return max(base, raw)
    return base


def _audit_seat_outcome(meta, attempt_idx, raw_payload, *, status, receipt,
                        reason, dispatch_id=None, **extra) -> dict[str, Any]:
    dispatch_id = _payload_dispatch_id(raw_payload) or dispatch_id
    existing = (raw_payload.get('failover_attempts')
                if isinstance(raw_payload, Mapping) else None)
    return {
        **meta,
        'attempt_index': _audit_outcome_attempt_index(attempt_idx, raw_payload),
        'payload_attempt_index': (raw_payload.get('attempt_index')
                                  if isinstance(raw_payload, Mapping) else None),
        'dispatch_id': dispatch_id,
        'existing_failover_attempts': list(existing) if isinstance(existing, list) else [],
        'status': status,
        'receipt': receipt,
        'reason': reason,
        **extra,
    }


def _physical_audit_identity(exc: BaseException, attempt_idx: int) -> tuple[dict, int]:
    """Read physical attempt identity carried by an audit executor exception."""
    raw = getattr(exc, '_audit_physical_identity', None)
    if not isinstance(raw, Mapping):
        return {}, attempt_idx
    physical = dict(raw)
    dispatch_id = physical.get('dispatch_id')
    if isinstance(dispatch_id, str) and dispatch_id.strip():
        physical['dispatch_id'] = dispatch_id.strip()
    else:
        physical['dispatch_id'] = None
    resolved = physical.get('attempt_index')
    if (isinstance(resolved, int) and not isinstance(resolved, bool) and resolved >= 1):
        attempt_idx = resolved
    return physical, attempt_idx


def _persist_exception_hold_receipt(
    outcome: dict[str, Any],
    staging_paths: Mapping[str, Any],
) -> dict[str, Any]:
    """Persist an exception-path hold receipt atomically; fail closed with sentinel on OSError."""
    if outcome.get('status') != 'hold':
        return outcome
    staging_receipt = staging_paths.get('receipt') if isinstance(staging_paths, Mapping) else None
    payload = outcome.get('payload')
    if isinstance(staging_receipt, Path) and isinstance(payload, Mapping):
        try:
            _atomic_write_new_json(staging_receipt, dict(payload))
        except OSError as exc:
            return {
                **outcome, 'status': 'failed', 'receipt': '', 'payload': None,
                'reason': f'hold_receipt_persist_failed:{type(exc).__name__}',
                '_hold_persist_failed': True,
            }
    return outcome


def _audit_exception_outcome(
    meta: Mapping[str, Any],
    attempt_idx: int,
    final_receipt: str,
    fallback_dispatch_id: str,
    exc: BaseException,
    duration_ms: int,
    staging_paths: Mapping[str, Any],
    final_paths: Mapping[str, Any],
    *,
    wave_id: str | None = None,
    logical_audit_id: str | None = None,
) -> dict[str, Any]:
    """Build a failed or pre-spawn hold seat outcome bound to physical identity."""
    physical, outcome_attempt = _physical_audit_identity(exc, attempt_idx)
    normalized_attempt = _audit_outcome_attempt_index(outcome_attempt, None)
    physical_dispatch_id = physical.get('dispatch_id') or fallback_dispatch_id
    extra: dict[str, Any] = {}
    for src, dst in (('attempt_started_ts_ms', 'started_at_ms'),
                     ('attempt_finished_ts_ms', 'finished_at_ms')):
        value = physical.get(src)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value >= 0):
            extra[dst] = value
    if wave_id:
        extra['wave_id'] = wave_id
    if logical_audit_id:
        extra['logical_audit_id'] = logical_audit_id
    raw_ps = getattr(exc, '_process_spawned', None)
    process_spawned = raw_ps if type(raw_ps) is bool else None
    exc_code = getattr(exc, 'code', None)
    error_code = (
        exc_code.strip() if isinstance(exc_code, str) and exc_code.strip()
        else type(exc).__name__
    )
    if error_code in _OVERFLOW_POLICY_BLOCKED_CODES and process_spawned is False:
        hold_payload: dict[str, Any] = {
            'status': 'hold',
            'error_code': error_code,
            'reason': error_code,
            'process_spawned': False,
            'dispatch_id': physical_dispatch_id,
            'attempt_index': normalized_attempt,
            'execution': {
                'error_code': error_code,
                'process_spawned': False,
                'duration_ms': duration_ms,
            },
            **{k: extra[k] for k in ('wave_id', 'logical_audit_id', 'started_at_ms', 'finished_at_ms') if k in extra},
        }
        base = _audit_seat_outcome(
            meta, normalized_attempt, hold_payload, status='hold',
            receipt=final_receipt, reason=error_code,
            payload=hold_payload, dispatch_id=physical_dispatch_id,
            error_code=error_code,
            duration_ms=duration_ms, **extra)
    else:
        base = _audit_seat_outcome(
            meta, normalized_attempt, None, status='failed', receipt=final_receipt,
            reason=f'dispatch_exception:{type(exc).__name__}:{exc}',
            dispatch_id=physical_dispatch_id,
            error_code=error_code, duration_ms=duration_ms, **extra)
    return {
        **base, 'process_spawned': process_spawned,
        '_staging_paths': staging_paths, '_final_paths': final_paths,
    }


def _staged_outcome(
    meta: Mapping[str, Any],
    attempt_idx: int,
    raw_payload: Any,
    *,
    staging_paths: Mapping[str, Any],
    final_paths: Mapping[str, Any],
    wave_id: str | None,
    logical_audit_id: str | None,
    **kwargs: Any,
) -> dict[str, Any]:
    outcome = {
        **_audit_seat_outcome(meta, attempt_idx, raw_payload, **kwargs),
        '_staging_paths': staging_paths,
        '_final_paths': final_paths,
    }
    if wave_id and not outcome.get('wave_id'):
        outcome['wave_id'] = wave_id
    if logical_audit_id and not outcome.get('logical_audit_id'):
        outcome['logical_audit_id'] = logical_audit_id
    return outcome


def _execute_single_audit(
    wp_id: str,
    role: str,
    req: Any,
    seat: Mapping[str, Any],
    *,
    seat_requirement: Mapping[str, Any] | None = None,
    author_families: Any = None,
    formal_audit_families: Any = None,
    overflow_budget: Any = None,
    shortage_decision: Mapping[str, Any] | None = None,
    attempt_idx: int = 0,
    logical_audit_id: str | None = None,
    wave_id: str | None = None,
) -> dict[str, Any]:
    meta = _seat_metadata(seat)
    final_paths, staging_paths = _staging_paths_for_attempt(req, attempt_idx)
    exec_req = dict(req) if isinstance(req, Mapping) else copy.copy(req)
    if attempt_idx > 0:
        for attr, spath in staging_paths.items():
            exec_req = _set_req_attr(exec_req, attr, str(spath))
    adapted_req = _clone_request_for_seat(
        exec_req, role, seat, seat_requirement=seat_requirement,
        author_families=author_families,
        formal_audit_families=formal_audit_families,
        overflow_budget=overflow_budget,
        shortage_decision=shortage_decision,
    )
    for attr, value in (('logical_audit_id', logical_audit_id),
                        ('wave_id', wave_id), ('attempt_index', attempt_idx)):
        if value is not None:
            adapted_req = _set_req_attr(adapted_req, attr, value)
    final_receipt = str(final_paths['receipt'])
    fallback_dispatch_id = _fallback_attempt_dispatch_id(
        wave_id, wp_id, role, max(1, attempt_idx))
    started_ns = time.time_ns()
    try:
        payload, code = dc._dispatch_audit(adapted_req)
    except Exception as exc:
        duration_ms = max(0, int((time.time_ns() - started_ns) / 1_000_000))
        return _persist_exception_hold_receipt(_audit_exception_outcome(
            meta, attempt_idx, final_receipt, fallback_dispatch_id, exc,
            duration_ms, staging_paths, final_paths,
            wave_id=wave_id, logical_audit_id=logical_audit_id), staging_paths)
    common = dict(
        staging_paths=staging_paths, final_paths=final_paths,
        wave_id=wave_id, logical_audit_id=logical_audit_id,
    )
    if not isinstance(payload, Mapping):
        duration_ms = max(0, int((time.time_ns() - started_ns) / 1_000_000))
        return _staged_outcome(
            meta, attempt_idx, None, status='failed', receipt=final_receipt,
            reason=f'dispatch_failed:code={code}', error_code='dispatch_failed',
            dispatch_id=fallback_dispatch_id, duration_ms=duration_ms, **common)
    payload_copy = dict(payload)
    witness_extra: dict[str, Any] = {}
    if type(payload_copy.get('process_spawned')) is bool:
        witness_extra['process_spawned'] = payload_copy['process_spawned']
    att_raw = payload_copy.get('attempt_id')
    if isinstance(att_raw, str) and att_raw.strip():
        witness_extra['attempt_id'] = att_raw.strip()
    dur_ms = _payload_duration_ms(payload_copy)
    base_kw = dict(payload=payload_copy, dispatch_id=fallback_dispatch_id, duration_ms=dur_ms, **witness_extra, **common)
    try:
        _atomic_write_new_json(staging_paths['receipt'], payload_copy)
        if code != 0:
            return _staged_outcome(meta, attempt_idx, payload_copy, status='failed', receipt=final_receipt,
                                   reason=f'dispatch_failed:code={code}', error_code=_payload_error_code(payload_copy), **base_kw)
        ok, reason = _verify_audit_receipts(wp_id, role, seat, exec_req, payload)
        if not ok:
            return _staged_outcome(meta, attempt_idx, payload_copy, status='failed', receipt=final_receipt,
                                   reason=reason, error_code=_payload_error_code(payload_copy) or reason, **base_kw)
        verdict = _read_wp_audit_verdict(exec_req) if cda.ADVISORY_ROLE_RE.fullmatch(role) else None
    except Exception as exc:
        return _staged_outcome(meta, attempt_idx, payload_copy, status='failed', receipt='',
                               reason=f'staging_receipt_write_failed:{type(exc).__name__}',
                               error_code='staging_receipt_write_failed', _hold_persist_failed=True, **base_kw)
    return _staged_outcome(meta, attempt_idx, payload_copy, status='completed', receipt=final_receipt,
                           reason='', verdict=verdict, payload=payload_copy, **witness_extra, **common)


def _read_wp_audit_verdict(req: Any) -> str | None:
    try:
        payload = json.loads(
            Path(str(_req_attr(req, 'wp_audit_receipt'))).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    verdict = payload.get('verdict')
    return verdict if isinstance(verdict, str) else None


def _submit_audit_picks_impl(
    executor: ThreadPoolExecutor,
    wp_id: str,
    state: dict[str, Any],
    picks: list[tuple[str, str, str, str | None, Mapping[str, Any]]],
    max_parallel: int,
    active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str],
    active_pools: dict[str, int],
    pool_ids: set[str],
    external_in_flight: int,
    limits: dict[str, Any] | None = None,
    *,
    is_advisory: bool = False,
    hooks: _AuditWaveHooks,
) -> bool:
    """Occupy seats and submit the planned subset; returns whether anything ran."""
    requests = state['spec']['requests']
    dispatched_roles: set[str] = set()
    lim_map = limits if isinstance(limits, dict) else {}
    for role, profile_id, pool_id, family, seat in picks:
        if (external_in_flight + len(active_futures)) >= max_parallel:
            break
        if role not in requests or not eligible_wave_retry(state, role, pool_id, seat):
            continue
        cap = _pool_remaining_capacity(pool_id, lim_map, active_pools, state['pool_concurrency_limits'])
        if cap is not None and cap <= 0:
            continue
        if is_advisory:
            paid_cost = float(seat.get('credit_multiplier') or 0.0)
            if paid_cost > _advisory_budget_remaining(state) + 1e-9:
                _handle_advisory_cap(state, role)
                continue
            state['locked_advisory_costs'][role] = paid_cost
            state['locked_advisory_cost'] = sum(state['locked_advisory_costs'].values())
        else:
            state['locked_formal_seats'][role] = seat
            _update_formal_expected_cost(state, state['locked_formal_seats'].values())
        active_profiles.add(profile_id)
        state['used_profiles'].add(profile_id)
        if pool_id:
            active_pools[pool_id] = active_pools.get(pool_id, 0) + 1
            pool_ids.add(pool_id)
            if pool_id in lim_map and isinstance(lim_map[pool_id], int):
                lim_map[pool_id] = max(0, lim_map[pool_id] - 1)
        if family and not is_advisory:
            state['selected_families'].add(family)
        dispatched_roles.add(role)
        shortage_decision = None
        if state.get('shortage_triggered'):
            qsr = state.get('shortage_resolution') or {}
            if qsr.get('strategy') == 'advisory_plus_2r1s_degraded':
                degraded_seats = tuple(qsr.get('degraded_seats') or ())
                if role in degraded_seats or str(role).startswith('REVIEW-'):
                    shortage_decision = {
                        'triggered': True,
                        'strategy': 'advisory_plus_2r1s_degraded',
                        'effective_policy_digest': state.get('effective_policy_digest'),
                        'degraded_seats': list(degraded_seats),
                    }
        attempt_counts = state.setdefault('attempt_counts', {})
        attempt_idx = int(attempt_counts.get(role, 0)) + 1
        attempt_counts[role] = attempt_idx
        wave_id = state.get('wave_id')
        fut = executor.submit(
            hooks.execute_single_audit, wp_id, role, requests[role], seat,
            seat_requirement=(state.get('role_requirements') or {}).get(role),
            author_families=state.get('author_families'),
            formal_audit_families=state.get('selected_families'),
            overflow_budget=state.get('overflow_budget'),
            shortage_decision=shortage_decision,
            attempt_idx=attempt_idx,
            logical_audit_id=_logical_audit_id(wave_id, wp_id, role),
            wave_id=wave_id,
        )
        active_futures[fut] = (wp_id, role, profile_id, pool_id)
    if dispatched_roles:
        key = 'remaining_advisory_roles' if is_advisory else 'remaining_roles'
        state[key] = [r for r in state[key] if r not in dispatched_roles]
        return True
    return False
