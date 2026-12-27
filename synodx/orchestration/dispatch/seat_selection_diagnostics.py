"""Shared seat-selection diagnostics primitives, singleton state and deps contract."""

import contextvars
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable

from synodx.policy.allocator.capability_discovery_allocator import AUDIT_RANK, EXEC_RANK, AllocationHoldError
from synodx.runtime.evidence.capability_evidence_tiers import ALLOWED_DEGRADED_AUDIT_TIERS, CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier
from synodx.policy.config.layered_config_manager import DEFAULT_ADVISORY_SEATS_ENABLED, DEFAULT_ADVISORY_SEAT_COUNT

_WRITE, _READONLY = 'verified_isolated_write', 'verified_readonly_invocation'
_EXEC_PERMISSION, _AUDIT_PERMISSION = 'verified_isolated_worktree_write', 'readonly_zero_shell_zero_write'
SEATS_MAX_CREDIT_MULTIPLIER_DEFAULT = 0.85
_DEFAULT_DEGRADED_FALLBACK_TIERS = ('tier_s2',)
_P1_EXHAUSTIVE_LIMIT = 12
_P1_ALLOCATOR_KEYS = (
    'cost_tolerance_ratio', 'cost_tolerance_abs',
    'advisory_paid_cost_cap_ratio', 'deficit_decay_half_life_sec',
    'deficit_clamp_max',
)
_SHORTAGE_ADVISORY_STRATEGIES = (
    'advisory_plus_1r1s', 'advisory_plus_2r1s_degraded',
)
_DIAG_REASON_ORDER = (
    'tier_mismatch', 'free_trial_circuit_open', 'unprobed_or_expired',
    'cooldown_active', 'pool_disabled',
    'overridden_by_prior_usage', 'family_tainted', 'quota_low', 'role_binding',
    'pool_role_disallowed', 'concurrency_limit', 'max_credit_multiplier', 'quota_exhausted',
    'unavailable', 'no_catalog_candidate', 'no_executor_profile', 'capability_config_invalid',
    'probe_budget_deferred',
    'probe_failed', 'evidence_ttl_unknown', 'quota_evidence_missing',
    'cost_evidence_missing', 'tool_access_incompatible', 'audit_role_excluded',
)

AUDIT_OCCUPANCY: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    'audit_occupancy', default=None
)


@dataclass(frozen=True)
class SeatProbeDeps:
    """Call-time callbacks supplied by the source module to L4 probe helpers."""

    candidate_fn: Callable
    resolve_cost_fn: Callable
    extract_fingerprint_str_fn: Callable
    planned_probe_item_fn: Callable
    allocate_diverse_topology_fn: Callable
    allocate_package_topology_fn: Callable


def _require_deps(deps: SeatProbeDeps | None) -> SeatProbeDeps:
    if deps is None:
        raise ValueError("seat_probe_deps_required")
    return deps

def _invoke_allocator(function, candidates, kwargs):
    """Forward optional P1 kwargs, dropping only keys the allocator rejects."""
    attempt = dict(kwargs)
    for _ in range(12):
        try:
            return function(candidates, **attempt)
        except TypeError as error:
            message = str(error)
            if 'unexpected keyword argument' not in message:
                raise
            match = re.search(r"unexpected keyword argument ['\"]([^'\"]+)['\"]", message)
            if not match or match.group(1) not in attempt:
                raise
            attempt.pop(match.group(1))
    return function(candidates, **attempt)


def _seat_row(role, candidate, evidence) -> dict:
    return {'role': role, 'pool': candidate['backend_pool_id'], 'model': candidate['model_id'],
            'family': candidate['origin_family'], 'tier': candidate['tier'],
            'profile_id': candidate['profile_id'], 'observed_model_id': candidate.get('observed_model_id'), 'declared_family': candidate.get('declared_family'),
            'credit_multiplier': candidate.get('credit_multiplier'),
            'cost_source': candidate.get('cost_source'),
            'evidence': {'evidence_tier': candidate['evidence_tier'],
                         'recorded_at': evidence.get('recorded_at'),
                         'expires_at': evidence.get('expires_at'), 'source': evidence.get('source')}}


def _hold_gaps(code, *, exec_roles, audit_roles, candidates) -> list:
    execs = [row for row in candidates if row['permission_set_id'] == _EXEC_PERMISSION]
    audits = [row for row in candidates if row['permission_set_id'] == _AUDIT_PERMISSION]
    gaps = []
    if len(execs) < len(exec_roles):
        gaps.append({'kind': 'exec_candidate_shortfall', 'required_seats': len(exec_roles), 'available_candidates': len(execs)})
    audit_families = sorted({row['origin_family'] for row in audits})
    if len(audit_families) < len(audit_roles):
        gaps.append({'kind': 'audit_family_shortfall', 'required_seats': len(audit_roles), 'available_families': audit_families})
    return gaps or [{'kind': code}]


def _enforce_flag(evidence_policy, default) -> bool:
    declared = (evidence_policy or {}).get('enforce_exec_le_audit')
    return bool(declared) if declared is not None else bool(default)


def _skip_diagnostic_reason(bucket, raw_reason):
    text = str(raw_reason or '').strip().lower()
    if text == 'free_trial_circuit_open':
        return 'free_trial_circuit_open'
    if bucket == 'capability_config_invalid' or text.startswith('capability_config_invalid'):
        return 'capability_config_invalid'
    if bucket == 'pool_role_disallowed' or text == 'pool_role_disallowed' or text.startswith('pool_role_disallowed:'):
        return 'pool_role_disallowed'
    if bucket == 'cooldown' or text.startswith('model_in_cooldown'):
        return 'cooldown_active'
    if bucket == 'no_executor_profile' or text == 'no_executor_profile':
        return 'no_executor_profile'
    if bucket == 'no_catalog_candidate' or text == 'no_catalog_candidate':
        return 'no_catalog_candidate'
    if bucket in ('family_unknown', 'model_unavailable'):
        return 'unavailable'
    if bucket in ('probe_or_evidence', 'tier_unknown'):
        if text.startswith('probe_failed'):
            return 'probe_failed'
        if text == 'probe_budget_deferred':
            return 'probe_budget_deferred'
        if text == 'evidence_ttl_unknown':
            return 'evidence_ttl_unknown'
        return 'unprobed_or_expired'
    if bucket == 'quota_or_cost':
        if text == 'quota_evidence_missing':
            return 'quota_evidence_missing'
        if text == 'cost_evidence_missing':
            return 'cost_evidence_missing'
        if text.startswith('quota'):
            return 'quota_exhausted'
        if 'cost' in text or 'credit' in text:
            return 'max_credit_multiplier'
        return 'quota_exhausted'
    return None


def _diagnostic_rows_from_skipped(skipped) -> list[dict]:
    if not isinstance(skipped, Mapping):
        return []
    rows = []
    for bucket, entries in skipped.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            reason = _skip_diagnostic_reason(bucket, entry.get('reason'))
            if reason is None:
                continue
            rows.append({
                'pool': entry.get('pool'),
                'model_id': entry.get('model_id') or entry.get('model'),
                'family': entry.get('family'),
                'tier': entry.get('tier'),
                'reasons': [reason],
            })
    return rows


def _normalized_diag_channel(row) -> str | None:
    raw_ch = row.get('channel')
    if isinstance(raw_ch, str) and raw_ch.strip():
        return raw_ch.strip().lower()
    return None


def _merge_diagnostic_rows(skipped_rows, allocator_rows) -> list[dict]:
    merged: dict[tuple, dict] = {}
    for row in [*skipped_rows, *allocator_rows]:
        if not isinstance(row, Mapping):
            continue
        channel = _normalized_diag_channel(row)
        key = (row.get('pool'), row.get('model_id'), row.get('family'), channel)
        target = merged.get(key)
        if target is None:
            target = {
                'pool': row.get('pool'),
                'model_id': row.get('model_id'),
                'family': row.get('family'),
                'tier': row.get('tier'),
                'reasons': [],
            }
            if channel is not None:
                target['channel'] = channel
            merged[key] = target
        for field in ('family', 'tier'):
            if target.get(field) is None and row.get(field) is not None:
                target[field] = row.get(field)
        reasons = target['reasons']
        for reason in row.get('reasons') or ():
            if isinstance(reason, str) and reason not in reasons:
                reasons.append(reason)
    result = []
    for row in merged.values():
        reasons = set(row['reasons'])
        row['reasons'] = [reason for reason in _DIAG_REASON_ORDER if reason in reasons]
        result.append(row)
    return result


def _without_prior_usage_winner(candidates, base_kwargs, exec_roles, *,
                                allocate_diverse_topology_fn=None):
    if allocate_diverse_topology_fn is None:
        raise ValueError("allocate_diverse_topology_fn_required")
    try:
        allocation = _invoke_allocator(
            allocate_diverse_topology_fn, candidates,
            {**base_kwargs, 'prior_pool_usage': None})
    except AllocationHoldError:
        return None
    if not isinstance(allocation, Mapping) or not exec_roles:
        return None
    assignments = allocation.get('exec_assignments')
    if not isinstance(assignments, Mapping):
        return None
    first = assignments.get(exec_roles[0])
    if not isinstance(first, Mapping):
        return None
    pool = (first.get('backend_pool_id') or first.get('account_group_id')
            or first.get('runtime_id'))
    model = first.get('model_id') or first.get('exact_model_id')
    if not (isinstance(pool, str) and bool(pool.strip())
            and isinstance(model, str) and bool(model.strip())):
        return None
    return {'pool': pool.strip(), 'model_id': model.strip()}


def _sorted_names(values) -> list:
    return sorted({item.strip() for item in (values or ())
                   if isinstance(item, str) and item.strip()})


def _build_selection_diagnostics(body, allocator_diag, quota_low_pools, tainted, winner,
                                 selection=None):
    allocator_diag = allocator_diag if isinstance(allocator_diag, Mapping) else {}
    merged = _merge_diagnostic_rows(
        _diagnostic_rows_from_skipped(body.get('skipped') if isinstance(body, Mapping) else {}),
        list(allocator_diag.get('filtered_out') or ()))
    selection = selection if isinstance(selection, Mapping) else {}
    return {
        'filtered_out': merged,
        'filtered_candidates': merged,
        'skipped': merged,
        'skipped_by_bucket': (body.get('skipped') or {}) if isinstance(body, Mapping) else {},
        'exec_ranking': list(allocator_diag.get('exec_ranking') or ()),
        'quota_low_pools': _sorted_names(quota_low_pools),
        'tainted_families': _sorted_names(tainted),
        'without_prior_usage_winner': winner,
        'cost_balance_mode': selection.get('cost_balance_mode') or 'weighted_then_cost',
        'pool_allowed_roles': dict(selection.get('pool_allowed_roles') or {}),
    }


def _apply_audit_occupancy(candidates, base_kwargs, exec_roles):
    audit_occ = AUDIT_OCCUPANCY.get() if not exec_roles else None
    if not (isinstance(audit_occ, (tuple, list)) and len(audit_occ) == 2):
        return candidates
    busy_profiles, remaining_pool_limits = audit_occ
    busy_set = {p for p in (busy_profiles or ()) if isinstance(p, str)}
    effective_candidates = ([
        c for c in (candidates or ())
        if not (isinstance(c, Mapping) and c.get('profile_id') in busy_set)
    ] if busy_set else candidates)
    if isinstance(remaining_pool_limits, Mapping):
        existing = base_kwargs.get('pool_concurrency_limits')
        merged = {}
        if isinstance(existing, Mapping):
            for pool_id, limit in existing.items():
                rem = remaining_pool_limits.get(pool_id, limit)
                merged[pool_id] = (min(limit, rem)
                                   if isinstance(limit, int) and isinstance(rem, int) else rem)
        for pool_id, rem in remaining_pool_limits.items():
            merged.setdefault(pool_id, rem)
        base_kwargs['pool_concurrency_limits'] = merged
    return effective_candidates


def _normalize_degraded_fallback_tiers(raw) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return _DEFAULT_DEGRADED_FALLBACK_TIERS
    out = []
    for item in raw:
        norm = normalize_capability_tier(
            item, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        if norm is None or norm not in ALLOWED_DEGRADED_AUDIT_TIERS:
            raise ValueError('degraded_audit_fallback_tiers_invalid')
        if norm not in out:
            out.append(norm)
    if not out:
        raise ValueError('degraded_audit_fallback_tiers_invalid')
    return tuple(out)


def _resolve_advisory_policy(
    selection_policy, strategy, enabled, count,
    min_reviewers=None, min_supervisors=None, fallback_tiers=None,
) -> tuple[str, bool, int, int, int, tuple[str, ...]]:
    pol = selection_policy if isinstance(selection_policy, Mapping) else {}
    eff_strategy = (strategy if strategy is not None
                    else pol.get('audit_quorum_shortage_strategy', 'strict_hold'))
    eff_enabled = (bool(enabled) if enabled is not None
                   else bool(pol.get('advisory_seats_enabled', DEFAULT_ADVISORY_SEATS_ENABLED)))
    raw_count = count if count is not None else pol.get('advisory_seat_count', DEFAULT_ADVISORY_SEAT_COUNT)
    eff_count = (raw_count if (isinstance(raw_count, int) and not isinstance(raw_count, bool))
                 else DEFAULT_ADVISORY_SEAT_COUNT)
    raw_r = (min_reviewers if min_reviewers is not None
             else pol.get('quorum_shortage_min_reviewers', 1))
    eff_r = raw_r if (isinstance(raw_r, int) and not isinstance(raw_r, bool)) else 1
    raw_s = (min_supervisors if min_supervisors is not None
             else pol.get('quorum_shortage_min_supervisors', 1))
    eff_s = raw_s if (isinstance(raw_s, int) and not isinstance(raw_s, bool)) else 1
    raw_tiers = (fallback_tiers if fallback_tiers is not None
                 else pol.get('degraded_audit_fallback_tiers', _DEFAULT_DEGRADED_FALLBACK_TIERS))
    eff_tiers = _normalize_degraded_fallback_tiers(raw_tiers)
    return str(eff_strategy or 'strict_hold'), eff_enabled, eff_count, eff_r, eff_s, eff_tiers


def _resolve_shortage_advisory_allowed(selection_policy, strategy, enabled,
                                       shortage_advisory_allowed=None) -> bool:
    if shortage_advisory_allowed is not None:
        return shortage_advisory_allowed is True
    pol = selection_policy if isinstance(selection_policy, Mapping) else {}
    if 'shortage_advisory_allowed' in pol:
        return pol.get('shortage_advisory_allowed') is True
    if (enabled is not True
            and pol.get('advisory_seats_explicit') is False
            and strategy in _SHORTAGE_ADVISORY_STRATEGIES):
        return True
    return enabled is True


def _advisory_roles_needed(ctx) -> bool:
    if not isinstance(ctx, Mapping):
        return False
    if ctx.get('advisory_seats_enabled') is True:
        return True
    return (bool(ctx.get('audit_roles'))
            and ctx.get('shortage_advisory_allowed') is True
            and ctx.get('audit_quorum_shortage_strategy') in _SHORTAGE_ADVISORY_STRATEGIES)


def _package_gap_roles(package) -> tuple:
    """A work package fills one logical exec seat; a plan fills none."""
    if package is None or package.get('purpose') == 'plan':
        return ()
    return ('EXEC',)


def _pool_pressure_key(pool, items, selection, prior_exec, prior_audit) -> tuple:
    weights = selection.get('pool_usage_weights') or {}
    raw_weight = weights.get(pool, 1.0)
    weight = (float(raw_weight) if isinstance(raw_weight, (int, float))
              and not isinstance(raw_weight, bool) and raw_weight > 0 else 1.0)
    kinds = {item['kind'] for item in items}
    pressures = []
    if 'exec' in kinds:
        pressures.append((prior_exec.get(pool, 0) + 0) / weight)
    if 'audit' in kinds:
        pressures.append((prior_audit.get(pool, 0) + 0) / weight)
    pressure = min(pressures) if pressures else 0.0
    return (round(pressure, 6), -weight, pool)


def _probe_candidate_order(item) -> tuple:
    preferred = item.get('preferred_rank')
    has_pref = 0 if isinstance(preferred, int) and not isinstance(preferred, bool) else 1
    tier_rank = max(EXEC_RANK.get(item.get('tier'), 0), AUDIT_RANK.get(item.get('tier'), 0))
    return (has_pref, preferred if has_pref == 0 else 0, -tier_rank,
            item['model'], item['evidence_tier'])
