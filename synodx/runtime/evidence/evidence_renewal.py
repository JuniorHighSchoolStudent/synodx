"""Extracted submodule ``evidence_renewal`` from ``capability_evidence_ledger.py``."""

import copy
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_policy import (
    READONLY_MEDIATION_META_KEYS,
    apply_monotonic_global_probe_watermark,
    extract_valid_readonly_mediation_meta,
    reconcile_project_local_mediation_on_merge,
    strip_readonly_mediation_meta,
)
from synodx.runtime.evidence.capability_evidence_store import (
    CURRENT_EVIDENCE_FINGERPRINT_VERSION,
    HOST_SHARED_TIERS,
    load_evidence_records,
    load_global_evidence_records,
    next_record_revision,
    revision_or_config_barrier_blocks,
    update_evidence_records,
    update_global_evidence_records,
)
from synodx.runtime.discovery.preflight_probe_builder import EVIDENCE_TIERS

from synodx.runtime.evidence.evidence_ledger_core import (
    _apply_stale_row,
    _identity,
    _load_effective_records,
    _optional_fingerprint,
    _pick_merged_row,
    _row_ts,
    _should_use_global,
)


def _is_guarded_by_newer_stale(existing, barrier_ts: int) -> bool:
    if not isinstance(existing, dict) or existing.get('status') != 'stale':
        return False
    return _row_ts(existing, stale=True) >= barrier_ts


def _renewal_effective_expiry(existing, now_ts: int, ttl_seconds: int,
                              executor_fingerprint: str | None,
                              min_expires_at=None) -> int:
    target = now_ts + ttl_seconds
    if isinstance(existing, dict) and existing.get('status') == 'valid':
        existing_exp = existing.get('expires_at')
        if type(existing_exp) is int and existing_exp > target:
            compatible = (executor_fingerprint is None or
                          existing.get('executor_fingerprint') in (None, executor_fingerprint))
            if compatible:
                target = existing_exp
    if type(min_expires_at) is int and min_expires_at > target:
        target = min_expires_at
    return target


def _renewed_row(now_ts: int, expires_at: int,
                 executor_fingerprint: str | None,
                 barrier_ts: int) -> dict:
    row = {
        'recorded_at': now_ts, 'expires_at': expires_at, 'source': 'fresh',
        'status': 'valid', 'failure_reason': None,
        'evidence_origin': 'real_invocation', 'last_invoked_at': now_ts,
        'invoked_at': barrier_ts,
    }
    if executor_fingerprint is not None:
        row['executor_fingerprint'] = executor_fingerprint
        row['fingerprint_version'] = CURRENT_EVIDENCE_FINGERPRINT_VERSION
    return row


def _copy_verified_readonly_meta(existing, row: dict,
                                 executor_fingerprint: str | None,
                                 legacy_v1_fingerprint: str | None = None) -> None:
    if not isinstance(existing, dict) or existing.get('status') != 'valid':
        return
    existing_fp = existing.get('executor_fingerprint')
    valid_targets = {fp for fp in (executor_fingerprint, legacy_v1_fingerprint)
                     if isinstance(fp, str) and fp.strip()}
    fp_matches = ((existing_fp is None and executor_fingerprint is None)
                  or (isinstance(existing_fp, str) and bool(existing_fp.strip())
                      and existing_fp.strip() in valid_targets))
    if not fp_matches:
        return
    for key in ('verified_tool_access', 'verified_sensitive_read_isolation'):
        if key not in row and existing.get(key) is not None:
            row[key] = existing[key]


def _apply_renewal(records: dict, *, pool_id: str, model_id: str,
                   evidence_tier: str, now_ts: int, ttl_seconds: int,
                   barrier_ts: int, executor_fingerprint: str | None,
                   legacy_v1_fingerprint: str | None = None,
                   expected_record_revision: int | None = None,
                   min_expires_at=None,
                   fallback_meta_row: dict | None = None,
                   is_global: bool = False,
                   global_pre: dict | None = None,
                   require_global_present: bool = False) -> tuple[bool, dict | None]:
    existing = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
    if _is_guarded_by_newer_stale(existing, barrier_ts):
        return False, copy.deepcopy(existing)
    if revision_or_config_barrier_blocks(
        existing, barrier_ts=barrier_ts, executor_fingerprint=executor_fingerprint,
        expected_record_revision=None if is_global else expected_record_revision,
    ):
        return False, copy.deepcopy(existing)
    expires = _renewal_effective_expiry(
        existing, now_ts, ttl_seconds, executor_fingerprint, min_expires_at)
    row = _renewed_row(now_ts, expires, executor_fingerprint, barrier_ts)
    row['record_revision'] = next_record_revision(existing if isinstance(existing, dict) else None)
    _copy_verified_readonly_meta(existing, row, executor_fingerprint, legacy_v1_fingerprint)
    missing_meta = ('verified_tool_access' not in row
                    or 'verified_sensitive_read_isolation' not in row)
    if missing_meta and isinstance(fallback_meta_row, dict):
        _copy_verified_readonly_meta(
            fallback_meta_row, row, executor_fingerprint, legacy_v1_fingerprint)
    if is_global:
        row = apply_monotonic_global_probe_watermark(existing, strip_readonly_mediation_meta(row))
    else:
        merged_local = _pick_merged_row(
            existing, global_pre, require_global_present=require_global_present)
        med = extract_valid_readonly_mediation_meta(
            merged_local, executor_fingerprint=executor_fingerprint,
            now_ts=now_ts, check_expiry=True)
        if med is not None:
            row.update(med)
    records.setdefault(pool_id, {}).setdefault(model_id, {})[evidence_tier] = row
    return True, dict(row)


def _peek_local_row(root: Path, pool_id: str, model_id: str,
                    evidence_tier: str) -> dict | None:
    records = load_evidence_records(root)
    row = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
    return copy.deepcopy(row) if isinstance(row, dict) else None


class _RenewalAborted(Exception):
    """Internal signal to abort a store update without writing anything."""


def _is_tentative_renewal(row, now_ts: int, barrier_ts: int) -> bool:
    return (isinstance(row, dict) and row.get('status') == 'valid'
            and row.get('recorded_at') == now_ts
            and row.get('invoked_at') == barrier_ts
            and row.get('evidence_origin') == 'real_invocation')


def _compensate_renewal(update_fn, *, pool_id: str, model_id: str,
                        evidence_tier: str, now_ts: int,
                        barrier_ts: int, stale_row: dict) -> None:
    stale_ts = _row_ts(stale_row, stale=True)
    reason = stale_row.get('failure_reason')

    def mutate(records: dict) -> dict:
        tiers = records.get(pool_id, {}).get(model_id)
        if not isinstance(tiers, dict):
            raise _RenewalAborted()
        cur = tiers.get(evidence_tier)
        if not _is_tentative_renewal(cur, now_ts, barrier_ts):
            raise _RenewalAborted()
        tiers[evidence_tier] = _apply_stale_row(
            cur, reason=reason, now_ts=stale_ts)
        return records

    try:
        update_fn(mutate)
    except _RenewalAborted:
        pass


def _finalize_local_renewal(root: Path, *, pool_id: str, model_id: str,
                            evidence_tier: str, now_ts: int, barrier_ts: int,
                            local_row: dict | None, local_exp, global_exp,
                            global_row: dict | None,
                            global_written: bool) -> tuple[str, dict | None]:
    state = {}

    def mutate(records: dict) -> dict:
        tiers = records.get(pool_id, {}).get(model_id)
        cur = tiers.get(evidence_tier) if isinstance(tiers, dict) else None
        if _is_guarded_by_newer_stale(cur, barrier_ts):
            state.update(status='local_stale', row=copy.deepcopy(cur))
            raise _RenewalAborted()
        if not isinstance(cur, dict) or cur != local_row:
            state.update(status='renewed',
                         row=copy.deepcopy(cur) if isinstance(cur, dict) else None)
            raise _RenewalAborted()
        updated = dict(cur)
        changed = False
        if (global_written and type(global_exp) is int
                and type(local_exp) is int and global_exp > local_exp):
            updated['expires_at'] = global_exp
            changed = True
        if global_written and any(k in updated for k in READONLY_MEDIATION_META_KEYS):
            reconciled = reconcile_project_local_mediation_on_merge(
                dict(updated), local_row=updated, global_row=global_row,
                require_global_present=True)
            if not any(k in reconciled for k in READONLY_MEDIATION_META_KEYS):
                updated = strip_readonly_mediation_meta(updated)
                changed = True
        if changed:
            tiers[evidence_tier] = updated
            state.update(status='renewed', row=dict(updated))
            return records
        state['status'] = 'renewed'
        state['row'] = dict(cur)
        raise _RenewalAborted()

    try:
        update_evidence_records(root, mutate)
    except _RenewalAborted:
        pass
    return state.get('status', 'renewed'), state.get('row')


def _renew_store(update_fn, *, pool_id: str, model_id: str,
                 evidence_tier: str, now_ts: int, ttl_seconds: int,
                 barrier_ts: int, executor_fingerprint: str | None,
                 legacy_v1_fingerprint: str | None = None,
                 expected_record_revision: int | None = None,
                 min_expires_at=None,
                 fallback_meta_row: dict | None = None,
                 is_global: bool = False,
                 global_pre: dict | None = None,
                 require_global_present: bool = False) -> tuple[bool, dict | None]:
    state = {}

    def mutate(records: dict) -> dict:
        renewed, row = _apply_renewal(
            records, pool_id=pool_id, model_id=model_id,
            evidence_tier=evidence_tier, now_ts=now_ts,
            ttl_seconds=ttl_seconds, barrier_ts=barrier_ts,
            executor_fingerprint=executor_fingerprint,
            legacy_v1_fingerprint=legacy_v1_fingerprint,
            expected_record_revision=expected_record_revision,
            min_expires_at=min_expires_at,
            fallback_meta_row=fallback_meta_row,
            is_global=is_global, global_pre=global_pre,
            require_global_present=require_global_present)
        state.update(renewed=renewed, row=row)
        if not renewed:
            raise _RenewalAborted()
        return records

    try:
        update_fn(mutate)
    except _RenewalAborted:
        pass
    return state.get('renewed', False), state.get('row')


def _renewal_result(renewed: bool, *, pool_id: str, model_id: str,
                    evidence_tier: str, executor_fingerprint: str | None,
                    row: dict | None, reason: str) -> dict:
    data = row if isinstance(row, dict) else {}
    return {
        'renewed': renewed, 'pool': pool_id, 'model': model_id,
        'evidence_tier': evidence_tier, 'recorded_at': data.get('recorded_at'),
        'expires_at': data.get('expires_at'), 'last_invoked_at': data.get('last_invoked_at'),
        'executor_fingerprint': executor_fingerprint, 'reason': reason}


def _renewal_identity(project_root, pool, model, evidence_tier, now_ts,
                      ttl_seconds, invoked_at, executor_fingerprint):
    if type(now_ts) is not int:
        raise ValueError('now_ts_invalid')
    if evidence_tier not in EVIDENCE_TIERS:
        raise ValueError('evidence_tier_invalid')
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise ValueError('ttl_seconds_invalid')
    if invoked_at is not None and (type(invoked_at) is not int or invoked_at > now_ts):
        raise ValueError('invoked_at_invalid')
    barrier_ts = now_ts if invoked_at is None else invoked_at
    pool_id, model_id = _identity(pool, 'pool'), _identity(model, 'model')
    fingerprint = _optional_fingerprint(executor_fingerprint)
    return Path(project_root), pool_id, model_id, barrier_ts, fingerprint


def renew_evidence_on_invocation(
        project_root, *, pool: str, model: str, evidence_tier: str,
        now_ts: int, ttl_seconds: int, invoked_at: int | None = None,
        executor_fingerprint: str | None = None,
        legacy_v1_fingerprint: str | None = None,
        expected_record_revision: int | None = None,
        sync_global: bool | None = None) -> dict:
    """Extend capability evidence after a verified real invocation succeeds."""
    root, pool_id, model_id, barrier_ts, fingerprint = _renewal_identity(
        project_root, pool, model, evidence_tier, now_ts, ttl_seconds,
        invoked_at, executor_fingerprint)
    legacy_fp = _optional_fingerprint(legacy_v1_fingerprint)
    args = {
        'pool_id': pool_id, 'model_id': model_id, 'evidence_tier': evidence_tier,
        'now_ts': now_ts, 'ttl_seconds': ttl_seconds, 'barrier_ts': barrier_ts,
        'executor_fingerprint': fingerprint, 'legacy_v1_fingerprint': legacy_fp,
        'expected_record_revision': expected_record_revision,
    }
    result = {'pool_id': pool_id, 'model_id': model_id,
              'evidence_tier': evidence_tier, 'executor_fingerprint': fingerprint}
    local_existing = _peek_local_row(root, pool_id, model_id, evidence_tier)
    if _is_guarded_by_newer_stale(local_existing, barrier_ts):
        return _renewal_result(
            False, row=local_existing, reason='guarded_by_newer_stale', **result)
    use_global = evidence_tier in HOST_SHARED_TIERS and _should_use_global(root, sync_global)
    global_pre = None
    if use_global:
        raw_g = load_global_evidence_records().get(pool_id, {}).get(model_id, {}).get(evidence_tier)
        global_pre = copy.deepcopy(raw_g) if isinstance(raw_g, dict) else None
    effective_existing = _load_effective_records(
        root, sync_global).get(pool_id, {}).get(model_id, {}).get(evidence_tier)
    args['fallback_meta_row'] = effective_existing
    renewed, local_row = _renew_store(
        lambda mutate: update_evidence_records(root, mutate),
        global_pre=global_pre, require_global_present=use_global, **args)
    if not renewed:
        reason = ('guarded_by_newer_stale'
                  if _is_guarded_by_newer_stale(local_row, barrier_ts)
                  else 'guarded_by_revision_or_config_change')
        return _renewal_result(False, row=local_row, reason=reason, **result)
    local_exp = local_row.get('expires_at') if isinstance(local_row, dict) else None
    global_written = False
    global_expires = None
    global_row = None
    if use_global:
        renewed, row = _renew_store(
            update_global_evidence_records, min_expires_at=local_exp,
            is_global=True, **args)
        if not renewed:
            _compensate_renewal(
                lambda mutate: update_evidence_records(root, mutate),
                pool_id=pool_id, model_id=model_id, evidence_tier=evidence_tier,
                now_ts=now_ts, barrier_ts=barrier_ts,
                stale_row=row if isinstance(row, dict) else {})
            local_after = _peek_local_row(root, pool_id, model_id, evidence_tier)
            return _renewal_result(
                False, row=local_after or row, reason='guarded_by_newer_stale', **result)
        global_written = True
        global_row = row if isinstance(row, dict) else None
        global_expires = row.get('expires_at') if isinstance(row, dict) else None
    status, final_row = _finalize_local_renewal(
        root, pool_id=pool_id, model_id=model_id, evidence_tier=evidence_tier,
        now_ts=now_ts, barrier_ts=barrier_ts, local_row=local_row,
        local_exp=local_exp, global_exp=global_expires,
        global_row=global_row, global_written=global_written)
    if status == 'local_stale':
        if global_written:
            _compensate_renewal(
                update_global_evidence_records, pool_id=pool_id, model_id=model_id,
                evidence_tier=evidence_tier, now_ts=now_ts, barrier_ts=barrier_ts,
                stale_row=final_row if isinstance(final_row, dict) else {})
        return _renewal_result(
            False, row=final_row, reason='guarded_by_newer_stale', **result)
    return _renewal_result(True, row=final_row, reason='real_invocation_ok', **result)
