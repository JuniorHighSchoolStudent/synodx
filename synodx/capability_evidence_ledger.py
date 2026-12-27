"""Capability-evidence ledger: record, read unexpired, plan retests, fail-invalidate."""

import copy
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from .capability_evidence_policy import valid_evidence_source
from .capability_evidence_store import (
    HOST_SHARED_TIERS, load_evidence_records, load_global_evidence_records,
    update_evidence_records, update_global_evidence_records,
    use_global_shared_store,
)
from .preflight_probe_builder import EVIDENCE_TIERS

RETEST_REASONS = frozenset({
    'missing', 'expired', 'stale', 'expiry_unknown', 'refresh_due', 'forced',
    'config_changed',
})
_LAUNCH_ERROR_CODE = 'executor_launch_failed'
_VALID_TOOL_ACCESS = frozenset({'none', 'readonly_repo', 'legacy_unspecified', 'not_applicable'})
_VALID_SENSITIVE_ISOLATION = frozenset({'enforced', 'unverified_host_user', 'not_applicable'})
_RETRYABLE_FAULT_EXEMPTIONS = frozenset({
    'capacity_exhausted', 'rate_limited', 'idle_timeout', 'wall_timeout', 'timeout',
    'process_exited', 'transport_closed', 'executor_timeout', 'executor_idle_timeout'})
_HARD_GLOBAL_FAULT_TOKENS = (
    'auth_required', 'authentication failed', 'authentication error', 'auth failed',
    'auth_failed', 'auth error', 'unauthorized', 'unauthenticated', 'not logged in',
    'login required', 'invalid api key', 'invalid_api_key', 'expired token',
    'invalid token', 'launch_failed', 'executor_launch_failed', 'model not found',
    'model_not_found', 'model_unsupported', 'unknown model', 'unknown_model',
    'invalid model', 'invalid_model', 'quota exceeded', 'quota_exceeded',
    'insufficient_quota', 'account suspended', 'readonly_probe_workspace_mutated',
    'exit_3', '401', '403')
_HARD_GLOBAL_FAULT_TEXT_TOKENS = tuple(
    token for token in _HARD_GLOBAL_FAULT_TOKENS if token not in ('401', '403'))
_AUTO_HARD_OUTCOME_CODE_TOKENS = tuple(
    token for token in _HARD_GLOBAL_FAULT_TEXT_TOKENS if token != 'exit_3')
_QUOTA_TEXT_TOKENS = frozenset({
    'quota exceeded', 'quota_exceeded', 'insufficient_quota'})
_EXIT_3_RE = re.compile(r'(?<!\w)exit_3(?!\w)', re.IGNORECASE)
_FAULT_REASON_PREFIX_RE = re.compile(r'^(?:failure|probe_violation):', re.IGNORECASE)
_HEARTBEAT_LINE_RE = re.compile(r'^\s*\[acp-exec\]\s+active\s+elapsed=.*$')
_NUMBERED_SOURCE_LINE_RE = re.compile(r'^\s*\d+:\s*')
_QUOTED_LITERAL_LIST_LINE_RE = re.compile(r"""^\s*['"][^'"]+['"]\s*,?\s*$""")
_HTTP_STATUS_PATTERNS = {
    code: re.compile(
        rf'(?:\bHTTP/\S*\s+{code}\b'
        rf'|\b(?:http\s+status|status(?:\s+code)?|error(?:\s+code)?|http\s+error|code)\s*[:=]\s*{code}\b'
        rf'|\b(?:http|status(?:\s+code)?|error(?:\s+code)?)\s+{code}\b'
        rf'|\b{code}\s+(?:unauthorized|forbidden)\b)', re.IGNORECASE)
    for code in ('401', '403')}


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


def _pick_merged_row(local_row: dict | None, global_row: dict | None) -> dict | None:
    if local_row is None:
        return None if global_row is None else dict(global_row)
    if global_row is None:
        return dict(local_row)
    local_stale = local_row.get('status') == 'stale'
    global_stale = global_row.get('status') == 'stale'
    if local_stale and global_stale:
        global_newer = _row_ts(global_row, stale=True) > _row_ts(local_row, stale=True)
        return dict(global_row if global_newer else local_row)
    if local_stale or global_stale:
        stale_row, valid_row = (local_row, global_row) if local_stale else (global_row, local_row)
        stale_ts = _row_ts(stale_row, stale=True)
        valid_ts = _valid_barrier_ts(valid_row)
        return dict(stale_row if stale_ts >= valid_ts else valid_row)
    local_exp = local_row.get('expires_at')
    global_exp = global_row.get('expires_at')
    local_key = (_row_ts(local_row, stale=False), local_exp if type(local_exp) is int else -1)
    global_key = (_row_ts(global_row, stale=False), global_exp if type(global_exp) is int else -1)
    return dict(global_row if global_key > local_key else local_row)


def _merge_evidence_records(local_records: dict, global_records: dict) -> dict:
    merged = copy.deepcopy(local_records)
    for pool, models in global_records.items():
        if not isinstance(models, dict):
            continue
        for model, tiers in models.items():
            if not isinstance(tiers, dict):
                continue
            for tier, global_row in tiers.items():
                if tier in HOST_SHARED_TIERS and isinstance(global_row, dict):
                    local_row = merged.get(pool, {}).get(model, {}).get(tier)
                    picked = _pick_merged_row(local_row, global_row)
                    if picked is not None:
                        merged.setdefault(pool, {}).setdefault(model, {})[tier] = picked
    return merged


def _load_effective_records(project_root, include_global: bool | None) -> dict:
    root = Path(project_root)
    local_records = load_evidence_records(root)
    if not _should_use_global(root, include_global):
        return local_records
    return _merge_evidence_records(local_records, load_global_evidence_records())


def _guard_record_write(existing, new_row: dict) -> dict:
    if isinstance(existing, dict) and existing.get('status') == 'stale':
        existing_ts = _row_ts(existing, stale=True)
        new_status = new_row.get('status')
        if new_status == 'valid' and existing_ts >= _row_ts(new_row, stale=False):
            return dict(existing)
        if new_status == 'stale' and existing_ts > _row_ts(new_row, stale=True):
            return dict(existing)
    return dict(new_row)


def _row(now_ts: int, ttl_seconds: int | None, source: str, status: str,
         failure_reason: str | None) -> dict:
    row = {'recorded_at': now_ts, 'source': source, 'status': status,
           'expires_at': None if ttl_seconds is None else now_ts + ttl_seconds,
           'failure_reason': failure_reason}
    if status == 'stale':
        row['stale_marked_at'] = now_ts
    return row


def _optional_fingerprint(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError('executor_fingerprint_invalid')
    return value.strip()


def _optional_choice(value, allowed: frozenset, error_code: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() not in allowed:
        raise ValueError(error_code)
    return value.strip()


def _validate_record_metadata(executor_fingerprint, evidence_origin,
                              last_invoked_at, verified_tool_access=None,
                              verified_sensitive_read_isolation=None):
    fingerprint = _optional_fingerprint(executor_fingerprint)
    if evidence_origin not in (None, 'probe', 'real_invocation'):
        raise ValueError('evidence_origin_invalid')
    if last_invoked_at is not None and type(last_invoked_at) is not int:
        raise ValueError('last_invoked_at_invalid')
    tool_access = _optional_choice(
        verified_tool_access, _VALID_TOOL_ACCESS, 'verified_tool_access_invalid')
    isolation = _optional_choice(
        verified_sensitive_read_isolation, _VALID_SENSITIVE_ISOLATION,
        'verified_sensitive_read_isolation_invalid')
    return fingerprint, tool_access, isolation


def record_evidence(project_root, *, pool: str, model: str, evidence_tier: str,
                    now_ts: int, ttl_seconds: int | None, source: str = 'fresh',
                    status: str = 'valid', failure_reason: str | None = None,
                    executor_fingerprint: str | None = None,
                    evidence_origin: str | None = None,
                    last_invoked_at: int | None = None,
                    verified_tool_access: str | None = None,
                    verified_sensitive_read_isolation: str | None = None,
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
    pool_id, model_id = _identity(pool, 'pool'), _identity(model, 'model')
    root = Path(project_root)
    row = _row(now_ts, ttl_seconds, source, status, failure_reason)
    if fingerprint is not None:
        row['executor_fingerprint'] = fingerprint
    if evidence_origin is not None:
        row['evidence_origin'] = evidence_origin
    if last_invoked_at is not None:
        row['last_invoked_at'] = last_invoked_at
    if tool_access is not None:
        row['verified_tool_access'] = tool_access
    if isolation is not None:
        row['verified_sensitive_read_isolation'] = isolation

    def mutate(records: dict) -> dict:
        existing = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
        records.setdefault(pool_id, {}).setdefault(model_id, {})[evidence_tier] = \
            _guard_record_write(existing, row)
        return records

    update_evidence_records(root, mutate)
    if evidence_tier in HOST_SHARED_TIERS and _should_use_global(root, sync_global):
        update_global_evidence_records(mutate)
    return dict(row)


def _rows(records: dict):
    for pool, models in records.items():
        for model, tiers in models.items():
            for tier, row in tiers.items():
                yield (pool, model, tier), row


def _fingerprint_mismatched(row, expected_fp) -> bool:
    require_present, req_tool, req_sri = False, None, None
    if isinstance(expected_fp, Mapping):
        require_present = bool(expected_fp.get('require_present'))
        req_tool = expected_fp.get('required_tool_access')
        req_sri = expected_fp.get('required_sensitive_isolation')
        expected_fp = expected_fp.get('fingerprint')
    if not isinstance(row, Mapping):
        return False
    if isinstance(expected_fp, str) and expected_fp.strip():
        actual = row.get('executor_fingerprint')
        if not isinstance(actual, str) or not actual.strip():
            if require_present:
                return True
        elif actual.strip() != expected_fp.strip():
            return True
    if isinstance(req_tool, str) and req_tool and row.get('verified_tool_access') != req_tool:
        return True
    if (isinstance(req_sri, str) and req_sri
            and row.get('verified_sensitive_read_isolation') != req_sri):
        return True
    return False


def _expected_fingerprint_for(expected_fingerprints, pool: str, model: str,
                              tier: str):
    if not isinstance(expected_fingerprints, Mapping):
        return None
    for key in ((pool, model, tier), (pool, model),
                f'{pool}:{model}', f'{pool}/{model}', model):
        if key in expected_fingerprints:
            return expected_fingerprints[key]
    nested = expected_fingerprints.get(pool)
    if isinstance(nested, Mapping) and model in nested:
        return nested[model]
    return None


def evidence_fingerprint_changed(row: Mapping | None, expected_fp) -> bool:
    """True only when both row and expected fingerprints are non-empty and differ."""
    if not isinstance(row, Mapping):
        return False
    raw_expected = (expected_fp.get('fingerprint')
                    if isinstance(expected_fp, Mapping) else expected_fp)
    expected = raw_expected.strip() if isinstance(raw_expected, str) else ''
    raw_actual = row.get('executor_fingerprint')
    actual = raw_actual.strip() if isinstance(raw_actual, str) else ''
    return bool(expected and actual and actual != expected)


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
        return _row(now_ts, None, 'fresh', 'stale', reason)
    stale_row = dict(existing)
    stale_row.update(status='stale', failure_reason=reason, stale_marked_at=now_ts)
    picked = _pick_merged_row(existing, stale_row)
    return picked if picked is not None else stale_row


def _mark_global_stale(pool_id: str, model_id: str, text: str | None,
                       now_ts: int, *, evidence_tier: str | None = None) -> None:
    if evidence_tier is not None and evidence_tier not in HOST_SHARED_TIERS:
        return

    def mutate_global(records: dict) -> dict:
        tiers = records.setdefault(pool_id, {}).setdefault(model_id, {})
        if evidence_tier is not None:
            existing = tiers.get(evidence_tier)
            tiers[evidence_tier] = _apply_stale_row(
                existing if isinstance(existing, dict) else None,
                reason=text, now_ts=now_ts)
            return records
        for tier, row in list(tiers.items()):
            if tier in HOST_SHARED_TIERS and isinstance(row, dict):
                tiers[tier] = _apply_stale_row(row, reason=text, now_ts=now_ts)
        existing = tiers.get('verified_readonly_invocation')
        tiers['verified_readonly_invocation'] = _apply_stale_row(
            existing if isinstance(existing, dict) else None, reason=text, now_ts=now_ts)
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
    return row


def _copy_verified_readonly_meta(existing, row: dict,
                                 executor_fingerprint: str | None) -> None:
    if not isinstance(existing, dict) or existing.get('status') != 'valid':
        return
    existing_fp = existing.get('executor_fingerprint')
    fp_matches = ((existing_fp is None and executor_fingerprint is None)
                  or (isinstance(existing_fp, str) and bool(existing_fp.strip())
                      and existing_fp.strip() == executor_fingerprint))
    if not fp_matches:
        return
    for key in ('verified_tool_access', 'verified_sensitive_read_isolation'):
        if key not in row and existing.get(key) is not None:
            row[key] = existing[key]


def _apply_renewal(records: dict, *, pool_id: str, model_id: str,
                   evidence_tier: str, now_ts: int, ttl_seconds: int,
                   barrier_ts: int, executor_fingerprint: str | None,
                   min_expires_at=None,
                   fallback_meta_row: dict | None = None) -> tuple[bool, dict | None]:
    existing = records.get(pool_id, {}).get(model_id, {}).get(evidence_tier)
    if _is_guarded_by_newer_stale(existing, barrier_ts):
        return False, copy.deepcopy(existing)
    expires = _renewal_effective_expiry(
        existing, now_ts, ttl_seconds, executor_fingerprint, min_expires_at)
    row = _renewed_row(now_ts, expires, executor_fingerprint, barrier_ts)
    _copy_verified_readonly_meta(existing, row, executor_fingerprint)
    missing_meta = ('verified_tool_access' not in row
                    or 'verified_sensitive_read_isolation' not in row)
    if missing_meta and isinstance(fallback_meta_row, dict):
        _copy_verified_readonly_meta(fallback_meta_row, row, executor_fingerprint)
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
                            local_exp, global_exp,
                            global_written: bool) -> tuple[str, dict | None]:
    state = {}

    def mutate(records: dict) -> dict:
        tiers = records.get(pool_id, {}).get(model_id)
        cur = tiers.get(evidence_tier) if isinstance(tiers, dict) else None
        if _is_guarded_by_newer_stale(cur, barrier_ts):
            state.update(status='local_stale', row=copy.deepcopy(cur))
            raise _RenewalAborted()
        if not _is_tentative_renewal(cur, now_ts, barrier_ts):
            state.update(status='renewed',
                         row=copy.deepcopy(cur) if isinstance(cur, dict) else None)
            raise _RenewalAborted()
        if (global_written and type(global_exp) is int
                and type(local_exp) is int and global_exp > local_exp):
            updated = {**cur, 'expires_at': global_exp}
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
                 min_expires_at=None,
                 fallback_meta_row: dict | None = None) -> tuple[bool, dict | None]:
    state = {}

    def mutate(records: dict) -> dict:
        renewed, row = _apply_renewal(
            records, pool_id=pool_id, model_id=model_id,
            evidence_tier=evidence_tier, now_ts=now_ts,
            ttl_seconds=ttl_seconds, barrier_ts=barrier_ts,
            executor_fingerprint=executor_fingerprint,
            min_expires_at=min_expires_at,
            fallback_meta_row=fallback_meta_row)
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
        sync_global: bool | None = None) -> dict:
    """Extend capability evidence after a verified real invocation succeeds."""
    root, pool_id, model_id, barrier_ts, fingerprint = _renewal_identity(
        project_root, pool, model, evidence_tier, now_ts, ttl_seconds,
        invoked_at, executor_fingerprint)
    args = {
        'pool_id': pool_id, 'model_id': model_id, 'evidence_tier': evidence_tier,
        'now_ts': now_ts, 'ttl_seconds': ttl_seconds, 'barrier_ts': barrier_ts,
        'executor_fingerprint': fingerprint,
    }
    result = {'pool_id': pool_id, 'model_id': model_id,
              'evidence_tier': evidence_tier, 'executor_fingerprint': fingerprint}
    local_existing = _peek_local_row(root, pool_id, model_id, evidence_tier)
    if _is_guarded_by_newer_stale(local_existing, barrier_ts):
        return _renewal_result(
            False, row=local_existing, reason='guarded_by_newer_stale', **result)
    effective_existing = _load_effective_records(
        root, sync_global).get(pool_id, {}).get(model_id, {}).get(evidence_tier)
    args['fallback_meta_row'] = effective_existing
    renewed, local_row = _renew_store(
        lambda mutate: update_evidence_records(root, mutate), **args)
    if not renewed:
        return _renewal_result(
            False, row=local_row, reason='guarded_by_newer_stale', **result)
    local_exp = local_row.get('expires_at') if isinstance(local_row, dict) else None
    use_global = evidence_tier in HOST_SHARED_TIERS and _should_use_global(root, sync_global)
    global_written = False
    global_expires = None
    if use_global:
        renewed, row = _renew_store(
            update_global_evidence_records, min_expires_at=local_exp, **args)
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
        global_expires = row.get('expires_at') if isinstance(row, dict) else None
    status, final_row = _finalize_local_renewal(
        root, pool_id=pool_id, model_id=model_id, evidence_tier=evidence_tier,
        now_ts=now_ts, barrier_ts=barrier_ts, local_exp=local_exp,
        global_exp=global_expires, global_written=global_written)
    if status == 'local_stale':
        if global_written:
            _compensate_renewal(
                update_global_evidence_records, pool_id=pool_id, model_id=model_id,
                evidence_tier=evidence_tier, now_ts=now_ts, barrier_ts=barrier_ts,
                stale_row=final_row if isinstance(final_row, dict) else {})
        return _renewal_result(
            False, row=final_row, reason='guarded_by_newer_stale', **result)
    return _renewal_result(True, row=final_row, reason='real_invocation_ok', **result)


def _effective_semantic_state(outcome: Mapping,
                              semantic_state: str | None) -> str | None:
    """Treat exit-0 empty/stream-json terminal failures as semantic errors."""
    if semantic_state is not None:
        return semantic_state
    eff_sem = outcome.get('semantic_state')
    if eff_sem is None and outcome.get('error_code') in (
        'empty_reply',
        'stream_json_error_result',
        'stream_json_missing_result',
    ):
        return 'semantic_error'
    return eff_sem


def _sanitize_stderr_for_matching(stderr: str) -> str:
    """Strip heartbeat, numbered source dump, and quoted literal list lines."""
    return '\n'.join(
        line for line in stderr.splitlines()
        if (_HEARTBEAT_LINE_RE.match(line) is None
            and _NUMBERED_SOURCE_LINE_RE.match(line) is None
            and _QUOTED_LITERAL_LIST_LINE_RE.match(line) is None)
    )


def _stderr_pattern_matched(cleaned: str, pattern: str,
                            case_insensitive: bool) -> bool:
    http_re = _HTTP_STATUS_PATTERNS.get(pattern.strip())
    if http_re is not None:
        return http_re.search(cleaned) is not None
    if pattern.strip().lower() == 'exit_3':
        return _EXIT_3_RE.search(cleaned) is not None
    if case_insensitive:
        return pattern.lower() in cleaned.lower()
    return pattern in cleaned


def is_hard_global_fault_reason(text: str | None, *,
                                ignore_quota: bool = False) -> bool:
    """Classify persisted or bare failure reasons against the unified hard-fault SSOT."""
    if not isinstance(text, str):
        return False
    cleaned = _FAULT_REASON_PREFIX_RE.sub('', text.strip(), count=1).strip()
    if not cleaned:
        return False
    if ignore_quota:
        for token in _QUOTA_TEXT_TOKENS:
            cleaned = re.sub(re.escape(token), ' ', cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.strip()
        if not cleaned:
            return False
    lowered = cleaned.lower()
    if lowered in ('401', '403'):
        return True
    if any(token in lowered for token in _AUTO_HARD_OUTCOME_CODE_TOKENS):
        return True
    if _EXIT_3_RE.search(cleaned) is not None:
        return True
    return any(pattern.search(cleaned) is not None
               for pattern in _HTTP_STATUS_PATTERNS.values())


def _matches_failure(outcome: Mapping, rules: Mapping,
                      semantic_state: str | None = None) -> str | None:
    """Match against full stderr; ``stderr_excerpt`` is display-only."""
    code = outcome.get('error_code')
    if isinstance(code, str) and code in rules.get('error_codes', ()):
        return code
    stderr = outcome.get('stderr')
    if isinstance(stderr, str):
        cleaned = _sanitize_stderr_for_matching(stderr)
        patterns = rules.get('stderr_patterns', ())
        case_insensitive = rules.get('case_insensitive') is True
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern:
                continue
            if _stderr_pattern_matched(cleaned, pattern, case_insensitive):
                return pattern
    eff_sem = _effective_semantic_state(outcome, semantic_state)
    if eff_sem == 'semantic_error' and rules.get('invalidate_on_semantic_error') is True:
        return 'semantic_error'
    if rules.get('invalidate_on_nonzero_exit') is True:
        exit_code = outcome.get('exit_code')
        if type(exit_code) is int and exit_code != 0:
            return code if isinstance(code, str) and code.strip() else f'exit_{exit_code}'
    return None


def _is_hard_global_fault(matched: str, outcome: Mapping) -> bool:
    ignore_quota = _is_transient_capacity_outcome(outcome)
    return any(
        is_hard_global_fault_reason(str(val), ignore_quota=ignore_quota)
        for val in (matched, outcome.get('error_code'),
                    outcome.get('fault_kind'), outcome.get('error_message'))
        if val
    )


def _is_transient_capacity_outcome(outcome: Mapping) -> bool:
    if outcome.get('retryable') is False:
        return False
    return (outcome.get('error_code') == 'capacity_exhausted'
            or outcome.get('fault_kind') == 'capacity_exhausted')


def _is_transient_exempt(outcome: Mapping) -> bool:
    if _is_transient_capacity_outcome(outcome):
        return True
    if outcome.get('retryable') is False:
        return False
    return (outcome.get('fault_kind') in _RETRYABLE_FAULT_EXEMPTIONS
            or outcome.get('error_code') in _RETRYABLE_FAULT_EXEMPTIONS)


def _is_evidence_exempt_outcome(outcome: Mapping) -> bool:
    """Exempt transient faults and explicit content refusal (never empty_reply)."""
    return (outcome.get('error_code') == 'stop_refusal'
            or _is_transient_exempt(outcome))


def _hard_fault_texts(outcome: Mapping) -> list[str]:
    texts: list[str] = []
    stderr = outcome.get('stderr')
    if isinstance(stderr, str):
        cleaned = _sanitize_stderr_for_matching(stderr)
        if cleaned:
            texts.append(cleaned)
    error_message = outcome.get('error_message')
    if isinstance(error_message, str) and error_message:
        texts.append(error_message)
    return texts


def _find_hard_structured_match(outcome: Mapping) -> str | None:
    ignore_quota = _is_transient_capacity_outcome(outcome)
    for field in ('error_code', 'fault_kind'):
        raw = outcome.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = raw.strip()
        lowered = cleaned.lower()
        if lowered in ('401', '403'):
            return lowered
        tokens = (_HARD_GLOBAL_FAULT_TEXT_TOKENS if field == 'fault_kind'
                  else _AUTO_HARD_OUTCOME_CODE_TOKENS)
        for token in tokens:
            if ignore_quota and token in _QUOTA_TEXT_TOKENS:
                continue
            if _stderr_pattern_matched(cleaned, token, True):
                return cleaned
    return None


def _find_hard_stderr_match(outcome: Mapping, rules: Mapping) -> str | None:
    texts = _hard_fault_texts(outcome)
    if not texts:
        return None
    ignore_quota = _is_transient_capacity_outcome(outcome)
    case_insensitive = rules.get('case_insensitive') is True
    patterns = [p for p in rules.get('stderr_patterns', ())
                if isinstance(p, str) and p and is_hard_global_fault_reason(p)]
    candidates = patterns + list(('401', '403') + _HARD_GLOBAL_FAULT_TEXT_TOKENS)
    for candidate in candidates:
        if ignore_quota and candidate.strip().lower() in _QUOTA_TEXT_TOKENS:
            continue
        if any(_stderr_pattern_matched(t, candidate, case_insensitive)
               for t in texts):
            return candidate
    return None


def invalidate_from_outcome(project_root, *, pool, model, outcome: Mapping,
                            policy: Mapping | None, now_ts: int,
                            semantic_state: str | None = None,
                            evidence_tier: str | None = None) -> dict | None:
    """Declare a failure code hit: mark ``(pool, model)`` evidence stale.

    Hook failures never propagate; the caller's own semantics stay unchanged.
    """
    try:
        if (outcome.get('cancelled') is True
                or outcome.get('error_code') == 'cancelled_by_user'):
            return None
        rules = policy.get('failure_invalidation') if isinstance(policy, Mapping) else None
        if not isinstance(rules, Mapping):
            return None
        eff_sem = _effective_semantic_state(outcome, semantic_state)
        if outcome.get('ok') is True:
            if not (eff_sem == 'semantic_error'
                    and rules.get('invalidate_on_semantic_error') is True):
                return None
            hard_matched = (_find_hard_stderr_match(outcome, rules)
                            or _find_hard_structured_match(outcome))
            if hard_matched is not None:
                matched, is_hard = hard_matched, True
            else:
                matched = 'semantic_error'
                is_hard = _is_hard_global_fault(matched, outcome)
        else:
            hard_matched = (_find_hard_stderr_match(outcome, rules)
                            or _find_hard_structured_match(outcome))
            if hard_matched is not None:
                matched, is_hard = hard_matched, True
            else:
                matched = _matches_failure(outcome, rules, eff_sem)
                is_hard = matched is not None and _is_hard_global_fault(matched, outcome)
        if matched is None:
            return None
        if not is_hard and _is_evidence_exempt_outcome(outcome):
            return None
        pool_id = pool.strip() if isinstance(pool, str) else ''
        model_id = model.strip() if isinstance(model, str) else ''
        if (not pool_id or not model_id
                or pool_id.lower() == 'unknown' or model_id.lower() == 'unknown'):
            return None
    except (OSError, ValueError, TypeError):
        return None
    reason = f'failure:{matched}'
    target_tier = None if is_hard else evidence_tier
    try:
        result = mark_stale(Path(project_root), pool=pool_id, model=model_id,
                            reason=reason, now_ts=now_ts,
                            evidence_tier=target_tier)
    except (OSError, ValueError, TypeError) as err:
        return {
            'invalidated': False, 'attempted': True,
            'pool': pool_id, 'model': model_id,
            'reason': reason, 'marked_at': None,
            'error': f'{type(err).__name__}:{err}',
        }
    return {**result, 'invalidated': True, 'attempted': True}


def launch_failure_outcome() -> dict:
    """Synthetic outcome used when the executor process cannot even start."""
    return {'ok': False, 'cancelled': False, 'reply_text': '', 'exit_code': -1,
            'error_code': _LAUNCH_ERROR_CODE, 'stdout': '', 'stderr': '',
            'stderr_excerpt': '', 'duration_ms': 0}
