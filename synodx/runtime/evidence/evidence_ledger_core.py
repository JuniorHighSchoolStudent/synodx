"""Extracted submodule ``evidence_ledger_core`` from ``capability_evidence_ledger.py``."""

import copy
from collections.abc import Iterable, Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_policy import (
    READONLY_MEDIATION_META_KEYS,
    apply_monotonic_global_probe_watermark,
    reconcile_project_local_mediation_on_merge,
    strip_readonly_mediation_meta,
    valid_evidence_source,
    validate_readonly_mediation_proof,
)
from synodx.runtime.evidence.capability_evidence_store import (
    CURRENT_EVIDENCE_FINGERPRINT_VERSION, HOST_SHARED_TIERS,
    _VALID_SENSITIVE_ISOLATION, _VALID_TOOL_ACCESS, _expected_fingerprint_for,
    _fingerprint_mismatched, _optional_choice, _optional_fingerprint,
    _validate_record_metadata, evidence_fingerprint_changed, load_evidence_records,
    load_global_evidence_records, next_record_revision,
    revision_or_config_barrier_blocks, update_evidence_records,
    update_global_evidence_records, use_global_shared_store,
)
from synodx.runtime.discovery.preflight_probe_builder import EVIDENCE_TIERS


RETEST_REASONS = frozenset({
    'missing', 'expired', 'stale', 'expiry_unknown', 'refresh_due', 'forced',
    'config_changed',
})


def _identity(value, field) -> str:
    text = value.strip() if isinstance(value, str) else ''
    if not text or text.lower() == 'unknown':
        raise ValueError(f'{field}_invalid')
    return text


def _should_use_global(project_root, flag: bool | None) -> bool:
    return use_global_shared_store(project_root) if flag is None else bool(flag)


def _row_ts(row: dict, *, stale: bool) -> int:
    if stale:
        marked = row.get('stale_marked_at')
        if type(marked) is int:
            return marked
    recorded = row.get('recorded_at')
    return recorded if type(recorded) is int else 0


def _valid_barrier_ts(row: dict) -> int:
    invoked = row.get('invoked_at')
    if type(invoked) is int:
        return invoked
    return _row_ts(row, stale=False)


def _pick_merged_row(local_row: dict | None, global_row: dict | None, *,
                     require_global_present: bool = False) -> dict | None:
    if local_row is None:
        return None if global_row is None else strip_readonly_mediation_meta(global_row)
    if global_row is None:
        return reconcile_project_local_mediation_on_merge(
            local_row, local_row=local_row, global_row=None,
            require_global_present=require_global_present)
    local_stale = local_row.get('status') == 'stale'
    global_stale = global_row.get('status') == 'stale'
    if local_stale and global_stale:
        global_newer = _row_ts(global_row, stale=True) > _row_ts(local_row, stale=True)
        picked = dict(global_row if global_newer else local_row)
    elif local_stale or global_stale:
        stale_row, valid_row = (local_row, global_row) if local_stale else (global_row, local_row)
        stale_ts = _row_ts(stale_row, stale=True)
        valid_ts = _valid_barrier_ts(valid_row)
        picked = dict(stale_row if stale_ts >= valid_ts else valid_row)
    else:
        local_exp = local_row.get('expires_at')
        global_exp = global_row.get('expires_at')
        local_key = (_row_ts(local_row, stale=False), local_exp if type(local_exp) is int else -1)
        global_key = (_row_ts(global_row, stale=False), global_exp if type(global_exp) is int else -1)
        picked = dict(global_row if global_key > local_key else local_row)
    return reconcile_project_local_mediation_on_merge(
        picked, local_row=local_row, global_row=global_row,
        require_global_present=require_global_present)


def _merge_evidence_records(local_records: dict, global_records: dict) -> dict:
    merged = copy.deepcopy(local_records)
    seen_shared: set[tuple[str, str, str]] = set()
    for pool, models in (global_records or {}).items():
        if not isinstance(models, dict):
            continue
        for model, tiers in models.items():
            if not isinstance(tiers, dict):
                continue
            for tier, global_row in tiers.items():
                if tier in HOST_SHARED_TIERS and isinstance(global_row, dict):
                    local_row = merged.get(pool, {}).get(model, {}).get(tier)
                    picked = _pick_merged_row(local_row, global_row, require_global_present=True)
                    if picked is not None:
                        merged.setdefault(pool, {}).setdefault(model, {})[tier] = picked
                    seen_shared.add((pool, model, tier))
    for pool, models in list(merged.items()):
        if not isinstance(models, dict):
            continue
        for model, tiers in list(models.items()):
            if not isinstance(tiers, dict):
                continue
            for tier, local_row in list(tiers.items()):
                if tier in HOST_SHARED_TIERS and (pool, model, tier) not in seen_shared and isinstance(local_row, dict):
                    tiers[tier] = _pick_merged_row(local_row, None, require_global_present=True)
    return merged


def _load_effective_records(project_root, include_global: bool | None) -> dict:
    root = Path(project_root)
    local_records = load_evidence_records(root)
    if not _should_use_global(root, include_global):
        return local_records
    return _merge_evidence_records(local_records, load_global_evidence_records())


def _guard_record_write(existing, new_row: dict, *,
                        expected_record_revision: int | None = None) -> dict:
    if expected_record_revision is not None:
        cur_rev = existing.get('record_revision') if isinstance(existing, dict) else 0
        actual_rev = cur_rev if (type(cur_rev) is int and cur_rev >= 0) else 0
        if actual_rev != expected_record_revision:
            return dict(existing) if isinstance(existing, dict) else dict(new_row)
    if isinstance(existing, dict) and existing.get('status') == 'stale':
        existing_ts = _row_ts(existing, stale=True)
        new_status = new_row.get('status')
        if new_status == 'valid' and existing_ts >= _row_ts(new_row, stale=False):
            return dict(existing)
        if new_status == 'stale' and existing_ts > _row_ts(new_row, stale=True):
            return dict(existing)
    stamped = dict(new_row)
    stamped['record_revision'] = next_record_revision(existing if isinstance(existing, dict) else None)
    return stamped


def _row(now_ts: int, ttl_seconds: int | None, source: str, status: str,
         failure_reason: str | None) -> dict:
    row = {'recorded_at': now_ts, 'source': source, 'status': status,
           'expires_at': None if ttl_seconds is None else now_ts + ttl_seconds,
           'failure_reason': failure_reason}
    if status == 'stale':
        row['stale_marked_at'] = now_ts
    return row


def record_evidence(project_root, *, pool: str, model: str, evidence_tier: str,
                    now_ts: int, ttl_seconds: int | None, source: str = 'fresh',
                    status: str = 'valid', failure_reason: str | None = None,
                    executor_fingerprint: str | None = None,
                    evidence_origin: str | None = None,
                    last_invoked_at: int | None = None,
                    verified_tool_access: str | None = None,
                    verified_sensitive_read_isolation: str | None = None,
                    verified_readonly_fs_mediation: str | None = None,
                    verified_adapter_version: str | None = None,
                    verified_mediation_mechanism: str | None = None,
                    verified_adapter_artifact_sha256: str | None = None,
                    fingerprint_version: int | None = CURRENT_EVIDENCE_FINGERPRINT_VERSION,
                    expected_record_revision: int | None = None,
                    sync_global: bool | None = None) -> dict:
    """Persist one evidence row keyed by ``(pool, model, evidence_tier)``."""
    if type(now_ts) is not int:
        raise ValueError('now_ts_invalid')
    if evidence_tier not in EVIDENCE_TIERS:
        raise ValueError('evidence_tier_invalid')
    if not valid_evidence_source(source):
        raise ValueError('evidence_source_invalid')
    if status not in ('valid', 'stale'):
        raise ValueError('evidence_status_invalid')
    if ttl_seconds is not None and (type(ttl_seconds) is not int or ttl_seconds <= 0):
        raise ValueError('ttl_seconds_invalid')
    fingerprint, tool_access, isolation = _validate_record_metadata(
        executor_fingerprint, evidence_origin, last_invoked_at,
        verified_tool_access, verified_sensitive_read_isolation)
    med_proof = validate_readonly_mediation_proof(
        verified_readonly_fs_mediation, verified_adapter_version,
        verified_mediation_mechanism, verified_adapter_artifact_sha256)
    pool_id, model_id = _identity(pool, 'pool'), _identity(model, 'model')
    root = Path(project_root)
    row = _row(now_ts, ttl_seconds, source, status, failure_reason)
    if fingerprint is not None:
        row['executor_fingerprint'] = fingerprint
        if fingerprint_version is not None:
            row['fingerprint_version'] = int(fingerprint_version)
    if evidence_origin is not None:
        row['evidence_origin'] = evidence_origin
    if last_invoked_at is not None:
        row['last_invoked_at'] = last_invoked_at
    if tool_access is not None:
        row['verified_tool_access'] = tool_access
    if isolation is not None:
        row['verified_sensitive_read_isolation'] = isolation
    if med_proof:
        row.update(med_proof)
        if med_proof.get('verified_readonly_fs_mediation') == 'readonly_fs_exclusive':
            row['verified_readonly_fs_mediation_recorded_at'] = row['recorded_at']
            row['verified_readonly_fs_mediation_expires_at'] = row['expires_at']

    written_local: dict = {}

    def mutate_local(records: dict) -> dict:
        existing = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
        guarded_local = _guard_record_write(
            existing, row, expected_record_revision=expected_record_revision)
        records.setdefault(pool_id, {}).setdefault(model_id, {})[evidence_tier] = guarded_local
        written_local.clear()
        written_local.update(guarded_local)
        return records

    def mutate_global(records: dict) -> dict:
        existing = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
        guarded = strip_readonly_mediation_meta(_guard_record_write(existing, row))
        records.setdefault(pool_id, {}).setdefault(model_id, {})[evidence_tier] = \
            apply_monotonic_global_probe_watermark(existing, guarded)
        return records

    update_evidence_records(root, mutate_local)
    if evidence_tier in HOST_SHARED_TIERS and _should_use_global(root, sync_global):
        if expected_record_revision is None or written_local.get('executor_fingerprint') == row.get('executor_fingerprint'):
            update_global_evidence_records(mutate_global)
    return dict(written_local or row)


def _rows(records: dict):
    for pool, models in records.items():
        for model, tiers in models.items():
            for tier, row in tiers.items():
                yield (pool, model, tier), row


def read_merged_evidence_rows(project_root, *,
                              include_global: bool | None = None) -> dict:
    """Return merged local+global evidence rows keyed by ``(pool, model, tier)``."""
    records = _load_effective_records(project_root, include_global)
    return {key: dict(row) for key, row in _rows(records)
            if isinstance(row, Mapping)}


def read_valid_evidence(project_root, *, now_ts: int,
                        include_global: bool | None = None,
                        expected_fingerprints: Mapping | None = None) -> dict:
    """Only rows that are ``valid`` and provably unexpired are returned."""
    if type(now_ts) is not int:
        raise ValueError('now_ts_invalid')
    records = _load_effective_records(project_root, include_global)
    valid = {}
    for key, row in _rows(records):
        if row.get('status') != 'valid':
            continue
        expires = row.get('expires_at')
        if type(expires) is not int or expires <= now_ts:
            continue
        expected = _expected_fingerprint_for(expected_fingerprints, *key)
        if _fingerprint_mismatched(row, expected):
            continue
        valid[key] = dict(row)
    return valid


def plan_retests(project_root, wanted: Iterable, *, now_ts: int,
                 policy: Mapping | None = None, force: bool = False,
                 include_global: bool | None = None,
                 expected_fingerprints: Mapping | None = None) -> list[dict]:
    """List wanted keys that are missing, expired, stale, or due for refresh."""
    if type(now_ts) is not int:
        raise ValueError('now_ts_invalid')
    refresh = policy.get('refresh_sec') if isinstance(policy, Mapping) else None
    records = _load_effective_records(project_root, include_global)
    planned = []
    for pool, model, tier in wanted:
        row = records.get(pool, {}).get(model, {}).get(tier)
        expected = _expected_fingerprint_for(expected_fingerprints, pool, model, tier)
        reason = _retest_reason(row, now_ts, refresh, force, expected)
        if reason is not None:
            planned.append({'pool': pool, 'model': model, 'evidence_tier': tier,
                            'reason': reason})
    return planned


def _retest_reason(row, now_ts: int, refresh, force: bool,
                   expected_fp=None) -> str | None:
    if force:
        return 'forced'
    if row is None:
        return 'missing'
    if row.get('status') == 'stale':
        return 'stale'
    if _fingerprint_mismatched(row, expected_fp):
        return 'config_changed'
    expires = row.get('expires_at')
    if type(expires) is not int:
        return 'expiry_unknown'
    if expires <= now_ts:
        return 'expired'
    if refresh is not None and now_ts - row.get('recorded_at', 0) >= refresh:
        return 'refresh_due'
    return None


def _apply_stale_row(existing: dict | None, *, reason: str | None,
                     now_ts: int) -> dict:
    if existing is None:
        fresh_stale = _row(now_ts, None, 'fresh', 'stale', reason)
        fresh_stale['record_revision'] = 1
        return fresh_stale
    stale_row = strip_readonly_mediation_meta(existing)
    stale_row.update(
        status='stale', failure_reason=reason, stale_marked_at=now_ts,
        record_revision=next_record_revision(existing))
    if existing.get('status') == 'stale':
        picked = dict(stale_row if now_ts >= _row_ts(existing, stale=True) else existing)
        return strip_readonly_mediation_meta(picked)
    if now_ts >= _valid_barrier_ts(existing):
        return stale_row
    out = dict(existing)
    proof_rec = out.get('verified_readonly_fs_mediation_recorded_at')
    if type(proof_rec) is not int and out.get('evidence_origin') != 'real_invocation':
        proof_rec = out.get('recorded_at')
    if any(k in out for k in READONLY_MEDIATION_META_KEYS) and (
            type(proof_rec) is not int or proof_rec <= now_ts):
        out = strip_readonly_mediation_meta(out)
    return out


def _mark_global_stale(pool_id: str, model_id: str, text: str | None,
                       now_ts: int, *, evidence_tier: str | None = None) -> None:
    if evidence_tier is not None and evidence_tier not in HOST_SHARED_TIERS:
        return

    def _stale_global_entry(existing) -> dict:
        updated = strip_readonly_mediation_meta(_apply_stale_row(
            existing if isinstance(existing, dict) else None, reason=text, now_ts=now_ts))
        return apply_monotonic_global_probe_watermark(existing, updated, extra_probe_ts=now_ts)

    def mutate_global(records: dict) -> dict:
        tiers = records.setdefault(pool_id, {}).setdefault(model_id, {})
        if evidence_tier is not None:
            tiers[evidence_tier] = _stale_global_entry(tiers.get(evidence_tier))
            return records
        for tier, row in list(tiers.items()):
            if tier in HOST_SHARED_TIERS and isinstance(row, dict):
                tiers[tier] = _stale_global_entry(row)
        tiers['verified_readonly_invocation'] = _stale_global_entry(
            tiers.get('verified_readonly_invocation'))
        return records

    update_global_evidence_records(mutate_global)


def mark_stale(project_root, *, pool: str, model: str, reason: str,
               now_ts: int, evidence_tier: str | None = None,
               sync_global: bool | None = None) -> dict:
    """Mark one or every evidence tier of ``(pool, model)`` stale with reason."""
    pool_id, model_id = _identity(pool, 'pool'), _identity(model, 'model')
    if type(now_ts) is not int:
        raise ValueError('now_ts_invalid')
    if evidence_tier is not None and evidence_tier not in EVIDENCE_TIERS:
        raise ValueError('evidence_tier_invalid')
    root = Path(project_root)
    text = reason.strip() if isinstance(reason, str) and reason.strip() else None

    def mutate(records: dict) -> dict:
        tiers = records.setdefault(pool_id, {}).setdefault(model_id, {})
        if evidence_tier is not None:
            row = tiers.get(evidence_tier)
            tiers[evidence_tier] = _apply_stale_row(
                row if isinstance(row, dict) else None, reason=text, now_ts=now_ts)
            return records
        required = ('verified_readonly_invocation', 'verified_isolated_write')
        missing = [tier for tier in required if tier not in tiers]
        for tier in list(tiers.keys()) + missing:
            row = tiers.get(tier)
            tiers[tier] = _apply_stale_row(
                row if isinstance(row, dict) else None, reason=text, now_ts=now_ts)
        return records

    update_evidence_records(root, mutate)
    if _should_use_global(root, sync_global):
        _mark_global_stale(pool_id, model_id, text, now_ts,
                           evidence_tier=evidence_tier)
    result = {'pool': pool_id, 'model': model_id, 'reason': text, 'marked_at': now_ts}
    if evidence_tier is not None:
        result['evidence_tier'] = evidence_tier
    return result
