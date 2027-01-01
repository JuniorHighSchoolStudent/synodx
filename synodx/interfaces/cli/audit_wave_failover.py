"""Transient failover and overflow recovery for audit waves (Layer 6)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command as dc
from synodx.runtime.evidence.capability_evidence_ledger import is_quota_or_billing_fault_reason
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.interfaces.cli.audit_wave_advisory_plan import _update_formal_expected_cost
from synodx.interfaces.cli.audit_wave_artifacts import _payload_dispatch_id, _payload_duration_ms, _payload_error_code, _payload_execution
from synodx.interfaces.cli.audit_wave_validation import _normalize_family
from synodx.interfaces.cli.dispatch_working_tree_promotion import (
    apply_overflow_promotion_to_seat_req,
    evaluate_wave_overflow_promotion,
    overflow_policy_blocked_code,
)

_NON_FAILOVER_STATUSES = frozenset({
    'readonly_violation', 'model_identity_mismatch', 'observed_model_mismatch',
    'cancelled', 'canceled', 'audit_readonly_snapshot_unavailable',
    'readonly_snapshot_unavailable', 'working_tree_drifted',
})
_NON_FAILOVER_INVALIDATION_REASONS = frozenset({
    'audit_workspace_mutated', 'observed_model_mismatch',
})


def _is_overflow_outcome(outcome: Mapping[str, Any]) -> bool:
    payload = outcome.get('payload')
    tokens: list[str] = []
    for raw in (outcome.get('error_code'), outcome.get('reason')):
        if raw is not None:
            tokens.append(str(raw))
    if isinstance(payload, Mapping):
        p_code = _payload_error_code(payload)
        if p_code is not None:
            tokens.append(str(p_code))
        for key in ('error_code', 'reason', 'hold', 'status'):
            if payload.get(key) is not None:
                tokens.append(str(payload.get(key)))
    joined = ' '.join(tokens).lower()
    return (
        'packaged_context_overflow' in joined
        or 'packaged_context_exceeds_' in joined
        or 'packaged_context_unsupported_object' in joined
    )


def _overflow_policy_blocked_code(outcome: Mapping[str, Any]) -> str | None:
    payload = outcome.get('payload')
    pc = _payload_error_code(payload) if isinstance(payload, Mapping) else None
    return overflow_policy_blocked_code(outcome, pc)


def _is_overflow_policy_blocked_outcome(outcome: Mapping[str, Any]) -> bool:
    return _overflow_policy_blocked_code(outcome) is not None


def _has_governance_veto(outcome: Mapping[str, Any]) -> bool:
    if outcome.get('status') in _NON_FAILOVER_STATUSES:
        return True
    payload = outcome.get('payload')
    if not isinstance(payload, Mapping):
        return False
    if payload.get('status') in _NON_FAILOVER_STATUSES:
        return True
    invalidation = payload.get('evidence_invalidation')
    return (
        isinstance(invalidation, Mapping)
        and invalidation.get('reason') in _NON_FAILOVER_INVALIDATION_REASONS
    )


def _outcome_process_spawned_tristate(outcome: Mapping[str, Any]) -> bool | None:
    found: set[bool] = set()
    candidates: list[Any] = [outcome.get('process_spawned')]
    payload = outcome.get('payload')
    if isinstance(payload, Mapping):
        candidates.append(payload.get('process_spawned'))
        exec_info = _payload_execution(payload)
        if isinstance(exec_info, Mapping):
            candidates.append(exec_info.get('process_spawned'))
    for val in candidates:
        if type(val) is bool:
            found.add(val)
    return None if len(found) != 1 else next(iter(found))


def _outcome_confirmed_not_spawned(outcome: Mapping[str, Any]) -> bool:
    return _outcome_process_spawned_tristate(outcome) is False


def _outcome_can_release_occupancy(outcome: Mapping[str, Any]) -> bool:
    if _has_governance_veto(outcome):
        return False
    if _outcome_confirmed_not_spawned(outcome):
        return True
    payload = outcome.get('payload')
    if not isinstance(payload, Mapping):
        return False
    exec_info = _payload_execution(payload) or payload
    return exec_info.get('qualified_stop_proven') is True


def _is_transient_failover_outcome(outcome: Mapping[str, Any]) -> bool:
    payload = outcome.get('payload')
    if _has_governance_veto(outcome) or not isinstance(payload, Mapping):
        return False
    exec_info = _payload_execution(payload) or payload
    if exec_info.get('qualified_stop_proven') is not True:
        return False
    if exec_info.get('error_code') in dc._TRANSIENT_FAILOVER_ERROR_CODES:
        return True
    invalidation = payload.get('evidence_invalidation')
    inv_reason = (invalidation.get('reason')
                  if isinstance(invalidation, Mapping) else None)
    return (is_quota_or_billing_fault_reason(inv_reason)
            or is_quota_or_billing_fault_reason(exec_info.get("fault_kind")))


def _release_failed_attempt_occupancy(
    role: str,
    profile_id: str,
    pool_id: str,
    outcome: Mapping[str, Any],
    state: dict[str, Any],
    active_profiles: set[str],
    active_pools: dict[str, int],
    *,
    exclude_profile: bool = True,
) -> None:
    active_profiles.discard(profile_id)
    if pool_id:
        active_pools[pool_id] = max(0, active_pools.get(pool_id, 1) - 1)
    state.get('used_profiles', set()).discard(profile_id)
    if not state.get('shortage_triggered'):
        state.get('locked_formal_profiles', {}).pop(role, None)
        state.get('locked_advisory_profiles', {}).pop(role, None)
        state.get('locked_formal_seats', {}).pop(role, None)
        state.get('locked_advisory_seats', {}).pop(role, None)
        if not cda.ADVISORY_ROLE_RE.fullmatch(role):
            _update_formal_expected_cost(state, state.get('locked_formal_seats', {}).values())
    if exclude_profile:
        state.setdefault('role_excluded_profiles', {}).setdefault(role, set()).add(profile_id)
    if not cda.ADVISORY_ROLE_RE.fullmatch(role):
        failed_fam = _normalize_family(outcome.get('origin_family'))
        if failed_fam:
            other_fams = {
                _normalize_family(s.get('origin_family'))
                for r, s in (state.get('locked_formal_seats') or {}).items()
                if r != role and isinstance(s, Mapping)
            }
            if failed_fam not in other_fams:
                state.get('selected_families', set()).discard(failed_fam)


def _build_failover_attempt_record(
    role: str,
    outcome: Mapping[str, Any],
    state: Mapping[str, Any],
) -> dict[str, Any]:
    payload = outcome.get('payload') if isinstance(outcome.get('payload'), Mapping) else {}
    exec_info = _payload_execution(payload) or payload
    reqs = state.get('role_requirements') or {}
    role_req = reqs.get(role) if isinstance(reqs, Mapping) else {}
    staging = outcome.get('_staging_paths') if isinstance(outcome.get('_staging_paths'), Mapping) else {}
    raw_path = staging.get('raw_output')
    output_sha256 = None
    if isinstance(raw_path, Path) and raw_path.exists():
        try:
            output_sha256 = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        except OSError:
            output_sha256 = None
    attempt_idx = outcome.get('attempt_index')
    if not isinstance(attempt_idx, int) or isinstance(attempt_idx, bool) or attempt_idx < 1:
        attempt_idx = int((state.get('attempt_counts') or {}).get(role, 1) or 1)
    status = outcome.get('status') or payload.get('status') or 'failed'
    if status == 'dispatched':
        status = 'failed'
    duration_ms = outcome.get('duration_ms')
    if duration_ms is None:
        duration_ms = _payload_duration_ms(payload)
    error_code = (outcome.get('error_code') or _payload_error_code(payload)
                  or exec_info.get('error_code') or payload.get('error_code')
                  or outcome.get('reason'))
    model_id = outcome.get('model_id')
    record = {
        'attempt': attempt_idx, 'attempt_index': attempt_idx,
        'dispatch_id': outcome.get('dispatch_id') or _payload_dispatch_id(payload),
        'pool': outcome.get('pool'), 'model': model_id, 'model_id': model_id,
        'family': outcome.get('origin_family'),
        'tool_access': (role_req or {}).get('required_tool_access'),
        'error_code': error_code, 'duration_ms': duration_ms,
        'output_sha256': output_sha256, 'status': status,
        'process_spawned': _outcome_process_spawned_tristate(outcome),
    }
    for key in ('started_at_ms', 'finished_at_ms'):
        value = outcome.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value >= 0):
            record[key] = value
    return record


def _append_unique_reason(state: dict[str, Any], marker: str) -> None:
    reasons = state.setdefault('reasons', [])
    if marker not in reasons:
        reasons.append(marker)


def _try_wave_overflow_recovery(
    role: str, profile_id: str, pool_id: str,
    outcome: Mapping[str, Any], role_req: dict[str, Any], state: dict[str, Any],
    active_profiles: set[str], active_pools: dict[str, int], is_advisory: bool,
    *, wp_id: str | None = None,
) -> bool:
    if state.get('shortage_aborted') or state.get('advisory_cap_hold'):
        return False
    policy = state.get('audit_capability_policy')
    excl_profs = set((state.get('role_excluded_profiles') or {}).get(role, ()))
    if not _outcome_confirmed_not_spawned(outcome):
        excl_profs.add(profile_id)
    promo = evaluate_wave_overflow_promotion(state, role, role_req, exclude_profiles=excl_profs)
    if not promo['applicable'] or role_req.get('stripped_packaged_blocks'):
        return False
    if promo['is_auto_escalation'] and not promo['allowed']:
        _append_unique_reason(state, f"{role}:{promo['reason'] or 'overflow_to_readonly_repo_blocked'}")
        return False
    if not _outcome_can_release_occupancy(outcome):
        return False
    updated = apply_overflow_promotion_to_seat_req(
        role_req, policy, is_auto_escalation=promo['is_auto_escalation'], stripped_packaged_blocks=True,
    )
    if promo['is_auto_escalation']:
        budget = state.get('overflow_budget')
        res_key = f"{wp_id or state.get('wp_id') or 'WP'}:{role}"
        if budget is None or not budget.try_reserve(res_key):
            return False
        updated['_overflow_budget_reservation_key'] = res_key
    role_req.clear()
    role_req.update(updated)
    _release_failed_attempt_occupancy(
        role, profile_id, pool_id, outcome, state, active_profiles, active_pools,
        exclude_profile=not _outcome_confirmed_not_spawned(outcome),
    )
    state.setdefault('recovered_roles', set()).add(role)
    queue_key = 'remaining_advisory_roles' if is_advisory else 'remaining_roles'
    if role not in state[queue_key]:
        state[queue_key].append(role)
    return True


def _try_wave_failure_recovery(
    wp_id: str,
    role: str,
    profile_id: str,
    pool_id: str,
    outcome: Mapping[str, Any],
    state: dict[str, Any],
    active_profiles: set[str],
    active_pools: dict[str, int],
    isolated_profiles: set[str],
) -> bool:
    """Handle overflow escalation or confirmed-stop transient failover; return True if re-queued."""
    if _has_governance_veto(outcome) or state.get('shortage_aborted') or state.get('advisory_cap_hold'):
        return False
    blocked_code = _overflow_policy_blocked_code(outcome)
    if blocked_code is not None:
        _append_unique_reason(state, f'{role}:{blocked_code}')
        return False
    is_advisory = bool(cda.ADVISORY_ROLE_RE.fullmatch(role))
    reqs = state.get('role_requirements') or {}
    role_req = reqs.get(role) if isinstance(reqs, Mapping) else None
    if isinstance(role_req, dict) and _is_overflow_outcome(outcome):
        return _try_wave_overflow_recovery(
            role, profile_id, pool_id, outcome, role_req,
            state, active_profiles, active_pools, is_advisory, wp_id=wp_id,
        )

    if _is_transient_failover_outcome(outcome):
        policy = state.get('audit_capability_policy') or {}
        if not policy.get('audit_auto_failover_enabled', True):
            return False
        raw_max = state.get('audit_max_failover_attempts')
        max_attempts = int(
            raw_max if raw_max is not None
            else policy.get('audit_max_failover_attempts', 1)
        )
        attempts_map = state.setdefault('failover_attempts', {})
        attempts = int(attempts_map.get(role, 0))
        if attempts < max_attempts:
            attempts_map[role] = attempts + 1
            isolated_profiles.add(profile_id)
            _release_failed_attempt_occupancy(
                role, profile_id, pool_id, outcome, state, active_profiles, active_pools,
            )
            state.setdefault('recovered_roles', set()).add(role)
            queue_key = 'remaining_advisory_roles' if is_advisory else 'remaining_roles'
            if role not in state[queue_key]:
                state[queue_key].append(role)
            return True
    return False


def _merge_failover_records(
    existing: Any,
    wave_records: Any,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for source in (existing, wave_records):
        if not isinstance(source, (list, tuple)):
            continue
        for item in source:
            if not isinstance(item, Mapping):
                continue
            key = (item.get('attempt_index', item.get('attempt')),
                   item.get('dispatch_id'), item.get('pool'), item.get('model_id'))
            if key in seen:
                continue
            seen.add(key)
            merged.append(dict(item))
    return merged


def _update_wave_attempt_counter(
    state: dict[str, Any],
    role: str,
    outcome: Mapping[str, Any],
) -> dict[str, Any]:
    resolved = outcome.get('attempt_index')
    if not isinstance(resolved, int) or isinstance(resolved, bool) or resolved < 1:
        resolved = int((state.get('attempt_counts') or {}).get(role, 1) or 1)
    counts = state.setdefault('attempt_counts', {})
    counts[role] = max(int(counts.get(role, 0) or 0), resolved)
    return {**outcome, 'attempt_index': resolved}


def _seat_entry_from_outcome(
    outcome: Mapping[str, Any],
    status: Any,
    resolved_profile: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        'profile_id': resolved_profile,
        'status': status,
        'receipt': outcome.get('receipt', ''),
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
    }
    for key in ('pool', 'model_id', 'origin_family'):
        if outcome.get(key) is not None:
            entry[key] = outcome[key]
    if outcome.get('tier') is not None:
        ver = resolve_item_taxonomy_version(outcome, default=1)
        entry['tier'] = normalize_capability_tier(
            outcome['tier'], taxonomy_version=ver)
    for key in ('dispatch_id', 'started_at_ms', 'finished_at_ms'):
        if outcome.get(key) is not None:
            entry[key] = outcome[key]
    if outcome.get('verdict') is not None:
        entry['verdict'] = outcome['verdict']
    return entry


def _record_advisory_warning(
    wp_id: str,
    role: str,
    outcome: Mapping[str, Any],
    status: Any,
    resolved_profile: Any,
    receipt: str,
    state: Mapping[str, Any],
    advisory_warnings: dict[str, list[dict[str, Any]]],
) -> None:
    if status == 'completed' and outcome.get('verdict') == 'CONCERNS':
        advisory_warnings.setdefault(wp_id, []).append({
            'role': role, 'profile_id': resolved_profile,
            'verdict': 'CONCERNS', 'receipt': receipt,
        })
    elif status in ('failed', 'hold'):
        role_src = (state.get('advisory_role_sources') or {}).get(role)
        is_req_shortage = bool(state.get('shortage_triggered')) and (
            status == 'failed' or role_src in ('explicit_required', 'shortage_required')
        )
        if is_req_shortage:
            _append_unique_reason(state, 'shortage_advisory_required_failed')
        else:
            default_reason = 'advisory_hold' if status == 'hold' else 'advisory_failed'
            advisory_warnings.setdefault(wp_id, []).append({
                'role': role, 'profile_id': resolved_profile,
                'status': status,
                'reason': outcome.get('reason') or default_reason,
            })
