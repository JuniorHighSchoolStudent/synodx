"""Probe failure cooldown and half-open claim lifecycle."""

import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import evidence_fingerprint_changed, is_hard_global_fault_reason, read_merged_evidence_rows
from synodx.runtime.evidence.capability_evidence_policy import stale_half_open_cooldown_sec
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixError, clear_project_model_cooldown, load_project_capability_matrix, record_project_model_cooldown, release_stale_half_open, try_claim_stale_half_open
from synodx.orchestration.dispatch.seat_selection_diagnostics import SeatProbeDeps, _pool_pressure_key, _probe_candidate_order, _require_deps

_QUARANTINE_FAILURES = frozenset({
    'readonly_probe_workspace_mutated', 'exit_3', 'auth_failed',
    'model_unsupported',
})
_HALF_OPEN_LOCK = threading.Lock()
_HALF_OPEN_INFLIGHT = set()

def _find_probe_failure_row(document, item, expected_fp, now_ts):
    rows = (document or {}).get('model_cooldowns') or {}
    exact, other = [], []
    for row in rows.values():
        if not isinstance(row, Mapping) or row.get('pool') != item['pool'] or row.get('model_id') != item['model']:
            continue
        if row.get('cooldown_reason') != 'probe_failed':
            continue
        tier = row.get('evidence_tier')
        if tier is not None and tier != item.get('evidence_tier'):
            continue
        row_fp = row.get('fingerprint')
        if row_fp is not None and expected_fp is not None and row_fp != expected_fp:
            other.append(row)
        else:
            exact.append(row)
    if exact:
        if any(row.get('quarantined') is True for row in exact):
            return 'quarantined', next(row for row in exact if row.get('quarantined') is True)
        for row in exact:
            until = row.get('cooldown_until')
            if until is not None and until > now_ts:
                return 'active', row
        return 'expired', exact[0]
    if other:
        return 'fingerprint_changed', other[0]
    return None


def _load_matrix_readonly(project_root) -> dict:
    try:
        document = load_project_capability_matrix(project_root)
        return document if isinstance(document, Mapping) else {}
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return {}


def _filter_hard_fault_and_quarantined_eligible(
        ctx, eligible, deps: SeatProbeDeps | None = None) -> dict:
    """Unified pre-filter gate blocking quarantined or hard-faulted candidates."""
    if ctx.get('refresh_stale') is True:
        return dict(eligible)
    d = _require_deps(deps)
    matrix_doc = _load_matrix_readonly(ctx['project_root'])
    merged_rows = read_merged_evidence_rows(ctx['project_root'])
    filtered = {}
    for key, item in eligible.items():
        expected_fp = d.extract_fingerprint_str_fn(ctx.get('expected_fps'), key)
        cooldown_history = _find_probe_failure_row(
            matrix_doc, item, expected_fp, ctx['now_ts'])
        cooldown_status = (cooldown_history[0]
                           if cooldown_history is not None else None)
        row = merged_rows.get(key)
        cooldown_blocked = cooldown_status == 'quarantined'
        has_hard_fault = (isinstance(row, Mapping)
                          and is_hard_global_fault_reason(row.get('failure_reason')))
        row_fp = (str(row.get('executor_fingerprint') or '').strip()
                  if isinstance(row, Mapping) else '')
        if not has_hard_fault:
            evidence_blocked = False
        elif row_fp:
            evidence_blocked = not evidence_fingerprint_changed(row, expected_fp)
        else:
            evidence_blocked = cooldown_status != 'fingerprint_changed'
        if cooldown_blocked or evidence_blocked:
            continue
        filtered[key] = item
    return filtered


def _half_open_scope_allowed(ctx) -> bool:
    if ctx.get('package_mode'):
        return ctx.get('purpose', 'work') == 'work'
    return bool(ctx.get('exec_roles'))


def _half_open_cost_rank(ctx, item, d: SeatProbeDeps) -> int:
    selection = ctx.get('selection')
    if not (isinstance(selection, Mapping)
            and selection.get('cost_balance_mode') == 'free_first_weighted'):
        return 0
    quota = (ctx.get('quota_evidence') or {}).get((item['pool'], item['model']))
    effective = dict(quota) if isinstance(quota, Mapping) else {}
    cost, _source = d.resolve_cost_fn(
        effective, ctx.get('multipliers') or {}, item, prior=ctx.get('prior'))
    if (cost is not None and not isinstance(cost, bool)
            and isinstance(cost, (int, float)) and float(cost) == 0.0):
        return 0
    return 1


def _half_open_candidate_claim_fp(
        ctx, key, item, document, merged_rows, reasons, cooldown_sec,
        d: SeatProbeDeps) -> str | None:
    expected_fp = d.extract_fingerprint_str_fn(ctx.get('expected_fps'), key)
    now_ts = ctx['now_ts']
    history = _find_probe_failure_row(document, item, expected_fp, now_ts)
    cooldown_status = history[0] if history is not None else None
    if cooldown_status in ('active', 'quarantined'):
        return None
    row = merged_rows.get(key)
    current_soft_stale = (
        reasons.get(key) == 'stale'
        and isinstance(row, Mapping)
        and not is_hard_global_fault_reason(row.get('failure_reason'))
        and not evidence_fingerprint_changed(row, expected_fp)
    )
    if current_soft_stale:
        stale_ts = row.get('stale_marked_at')
        if stale_ts is None:
            stale_ts = row.get('recorded_at')
        if type(stale_ts) is not int or stale_ts <= 0 or stale_ts > now_ts:
            return None
        if now_ts - stale_ts < cooldown_sec:
            return None
        row_fp = str(row.get('executor_fingerprint') or '').strip() or None
        return expected_fp or row_fp or '*'
    if cooldown_status in ('expired', 'fingerprint_changed'):
        claim_row = history[1]
        return (expected_fp
                or (claim_row.get('fingerprint') if isinstance(claim_row, Mapping) else None)
                or '*')
    return None


def _claim_half_open_probe(ctx, eligible, planned_keys, reasons, *, deps: SeatProbeDeps | None = None):
    return _claim_half_open_probe_with_broken(
        ctx, eligible, planned_keys, reasons, frozenset(), deps=deps)


def _claim_half_open_probe_with_broken(
        ctx, eligible, planned_keys, reasons, broken_keys,
        *, deps: SeatProbeDeps | None = None):
    d = _require_deps(deps)
    if not _half_open_scope_allowed(ctx):
        return None
    state = ctx['budget_state']
    if int(state.get('half_open_used', 0)) >= 1:
        return None
    remaining = state.get('remaining')
    if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining <= 0:
        return None
    enabled = {str(pool) for pool in (ctx.get('enabled_pools') or ())}
    exec_items = {
        key: item for key, item in eligible.items()
        if key not in planned_keys and item.get('kind') == 'exec'
        and item.get('pool') in enabled
    }
    if not exec_items:
        return None
    broken = frozenset(broken_keys or ())
    document = _load_matrix_readonly(ctx['project_root'])
    merged_rows = read_merged_evidence_rows(ctx['project_root'])
    cooldown_sec = stale_half_open_cooldown_sec(ctx.get('evidence_policy'))
    qualified = []
    for key, item in exec_items.items():
        if (item.get('pool'), item.get('model')) in broken:
            continue
        claim_fp = _half_open_candidate_claim_fp(
            ctx, key, item, document, merged_rows, reasons, cooldown_sec, d)
        if claim_fp is not None:
            qualified.append((key, item, claim_fp))
    if not qualified:
        return None
    qualified.sort(key=lambda entry: (
        _half_open_cost_rank(ctx, entry[1], d),
        _pool_pressure_key(entry[1]['pool'], [entry[1]], ctx['selection'],
                           ctx['prior_exec'], ctx['prior_audit']),
        _probe_candidate_order(entry[1]), entry[0]))
    key, item, claim_fp = qualified[0]
    norm_root = os.path.normcase(str(Path(ctx['project_root']).resolve()))
    claim_key = (norm_root, item['pool'], item['model'],
                 item.get('evidence_tier'), str(claim_fp))
    with _HALF_OPEN_LOCK:
        if claim_key in _HALF_OPEN_INFLIGHT:
            return None
        _HALF_OPEN_INFLIGHT.add(claim_key)
    lease_now = (int(ctx['now_ts']) if ctx.get('explicit_now_ts')
                 else max(int(time.time()), int(ctx['now_ts'])))
    lease_sec = max(cooldown_sec, 300)
    fp_arg = None if claim_fp == '*' else str(claim_fp)
    try:
        claim_id = try_claim_stale_half_open(
            ctx['project_root'], pool=item['pool'], model_id=item['model'],
            evidence_tier=item.get('evidence_tier'), fingerprint=fp_arg,
            now_ts=lease_now, lease_sec=lease_sec)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        claim_id = None
    if claim_id is None:
        with _HALF_OPEN_LOCK:
            _HALF_OPEN_INFLIGHT.discard(claim_key)
        return None
    lease_meta = {
        'project_root': ctx['project_root'], 'pool': item['pool'],
        'model_id': item['model'], 'evidence_tier': item.get('evidence_tier'),
        'fingerprint': fp_arg, 'claim_id': claim_id,
    }
    return key, item, reasons.get(key), (claim_key, lease_meta)


def _release_half_open_claims(ctx):
    claims = ctx.pop('half_open_claims', None)
    if not claims:
        return
    for entry in claims:
        if (isinstance(entry, tuple) and len(entry) == 2
                and isinstance(entry[1], Mapping)):
            claim_key, lease_meta = entry
        else:
            claim_key, lease_meta = entry, None
        with _HALF_OPEN_LOCK:
            _HALF_OPEN_INFLIGHT.discard(claim_key)
        if isinstance(lease_meta, Mapping) and lease_meta.get('claim_id'):
            try:
                release_stale_half_open(
                    lease_meta['project_root'], pool=lease_meta['pool'],
                    model_id=lease_meta['model_id'],
                    evidence_tier=lease_meta['evidence_tier'],
                    fingerprint=lease_meta.get('fingerprint'),
                    claim_id=lease_meta['claim_id'])
            except (ProjectCapabilityMatrixError, OSError, ValueError):
                pass


def _probe_failure_cooldown(ctx, item, probe, warnings, warning_map, key, *, deps: SeatProbeDeps | None = None) -> None:
    d = _require_deps(deps)
    ctx['budget_state']['failed_pools'].add(item['pool'])
    expected_fp = d.extract_fingerprint_str_fn(ctx.get('expected_fps'), key)
    reason_text = str(probe.get('failure_reason') or '')
    quarantine = reason_text in _QUARANTINE_FAILURES
    try:
        record_project_model_cooldown(
            ctx['project_root'], item['pool'], model_id=item['model'],
            reason='probe_failed', now_ts=ctx['now_ts'],
            evidence_tier=item.get('evidence_tier'), fingerprint=expected_fp,
            quarantine=quarantine)
    except (ProjectCapabilityMatrixError, OSError) as error:
        entry = {'code': 'cooldown_record_failed', 'pool': item['pool'],
                 'model_id': item['model'], 'error': str(error)[:200]}
        warnings.append(entry)
        warning_map.setdefault(key, []).append(entry)
        if isinstance(probe, dict):
            probe.setdefault('warnings', []).append(entry)


def _has_probe_failed_cooldown(document, item, expected_fp) -> bool:
    if not isinstance(document, Mapping):
        return False
    for row in (document.get('model_cooldowns') or {}).values():
        if not isinstance(row, Mapping) or row.get('pool') != item['pool'] or row.get('model_id') != item['model']:
            continue
        if row.get('cooldown_reason') != 'probe_failed':
            continue
        tier = row.get('evidence_tier')
        if tier is not None and tier != item.get('evidence_tier'):
            continue
        row_fp = row.get('fingerprint')
        if expected_fp is not None and row_fp is not None and row_fp != expected_fp:
            continue
        return True
    return False


def _clear_probe_cooldown(ctx, item, warnings, warning_map, key, *, deps: SeatProbeDeps | None = None) -> None:
    d = _require_deps(deps)
    expected_fp = d.extract_fingerprint_str_fn(ctx.get('expected_fps'), key)
    try:
        document = load_project_capability_matrix(ctx['project_root'])
        if not _has_probe_failed_cooldown(document, item, expected_fp):
            return
        clear_project_model_cooldown(
            ctx['project_root'], item['pool'], item['model'], now_ts=ctx['now_ts'],
            evidence_tier=item.get('evidence_tier'), fingerprint=expected_fp)
    except (ProjectCapabilityMatrixError, OSError) as error:
        entry = {'code': 'cooldown_clear_failed', 'pool': item['pool'],
                 'model_id': item['model'], 'error': str(error)[:200]}
        warnings.append(entry)
        warning_map.setdefault(key, []).append(entry)


def _apply_probe_side_effects(planned, probes, ctx, warnings, *, deps: SeatProbeDeps | None = None) -> dict:
    d = _require_deps(deps)
    warning_map = {}
    for item in planned:
        key = (item['pool'], item['model'], item['evidence_tier'])
        probe = probes.get(key)
        if not isinstance(probe, dict):
            probe = (dict(probe) if isinstance(probe, Mapping)
                     else {'ok': False, 'failure_reason': 'probe_not_run'})
            probes[key] = probe
        ctx['budget_state']['probed_keys'].add(key)
        if probe.get('ok') is True:
            _clear_probe_cooldown(ctx, item, warnings, warning_map, key, deps=d)
        else:
            _probe_failure_cooldown(ctx, item, probe, warnings, warning_map, key, deps=d)
    return warning_map
