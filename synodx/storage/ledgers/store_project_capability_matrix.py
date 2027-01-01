"""Extracted submodule ``__facade__`` from ``store_project_capability_matrix.py``."""

from __future__ import annotations

import time
import uuid
from synodx.storage.ledgers.store_locked_json import locked_file

from synodx.storage.ledgers.store_capability_matrix_schema import (
    COOLDOWN_REASONS,
    DEFAULT_CAPACITY_COOLDOWN_SEC,
    DEFAULT_TIMEOUT_COOLDOWN_SEC,
    FAILURE_THRESHOLD_FOR_COOLDOWN,
    MAX_COOLDOWN_SEC,
    ProjectCapabilityMatrixError,
    _PROBE_BACKOFF_SEC,
    _RECOVERY_SOURCES,
    _lock_error,
    _scope_part,
    _split_cooldown_key,
    _valid_nonneg_int,
    encode_cooldown_key,
    encode_model_key,
    resolve_project_matrix_path,
    PROJECT_CAPABILITY_MATRIX_SCHEMA,
    ProjectCapabilityMatrixCorruptError,
    decode_model_key,
)
from synodx.storage.ledgers.store_capability_matrix_io import (
    _empty_document,
    _pool_ids,
    _quota_record,
    _quota_watermarks,
    _read_document,
    _sync_quota_history,
    _write_document,
    load_project_capability_matrix,
    save_synced_project_matrix,
    record_project_pool_dispatch,
    load_project_pool_deficits,
    load_project_audit_reservations,
    load_project_pool_usage,
    load_project_known_quota,
)

from synodx.storage.ledgers import (
    store_capability_matrix_schema as _store_capability_matrix_schema,
    store_capability_matrix_io as _store_capability_matrix_io,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _keep_quota_exhausted(document, path, key, pool_id, model, cur_m, cur_hq, ex_ts, ver_ts):
    merged = {**(cur_hq or {}), **(cur_m or {}), "pool": pool_id, "model_id": model, "quota_exhausted": True, "quota_source": "runtime_failure", "quota_updated_at": ex_ts, "quota_verified_at": ver_ts}
    document["historical_quotas"][key] = _quota_record(key, merged)
    if isinstance(cur_m, dict):
        cur_m.update(quota_exhausted=True, quota_source="runtime_failure", quota_updated_at=ex_ts, quota_verified_at=ver_ts, dispatchable=False, block_reason=cur_m.get("block_reason") or "quota_exhausted")
    _write_document(path, document)
    return dict(cur_m if isinstance(cur_m, dict) else document["historical_quotas"][key])


def _restore_unblocked_row(document, pool_id, row):
    pool_row = (document.get("pools") or {}).get(pool_id) or {}
    if row.get("block_reason") == "quota_exhausted" and pool_row.get("enabled") is False:
        row.update(block_reason=pool_row.get("block_reason") or "blocked_by_pool_gate", dispatchable=False)
    elif row.get("block_reason") == "quota_exhausted" and row.get("executor_matched") is True and pool_row.get("executor_ready", True) is not False:
        row.update(block_reason=None, dispatchable=True)
    elif row.get("block_reason") == "quota_exhausted":
        row.update(block_reason="executor_not_configured" if not pool_row.get("executor_configured") else "executor_model_mismatch", dispatchable=False)


def _block_pool_models(document, pool_id, failed_key, stamp):
    """A provider-declared shared budget also blocks this pool's other known models."""
    history = document["historical_quotas"]
    for key, row in document["models"].items():
        if key == failed_key or row.get("pool") != pool_id:
            continue
        ex, verified, exhausted = _quota_watermarks(row, history.get(key))
        if not exhausted and verified > stamp:
            continue
        row.update(quota_exhausted=True, quota_source="runtime_failure",
                   quota_updated_at=max(stamp, ex), quota_verified_at=verified,
                   dispatchable=False, block_reason=row.get("block_reason") or "quota_exhausted")
        _sync_quota_history(history, key, row)


def mark_project_model_quota(project_root, pool, model_id, *, quota_exhausted, source=None,
                             now_ts=None, state_dir=None, matrix_path=None, pool_wide=False):
    if type(quota_exhausted) is not bool:
        raise ProjectCapabilityMatrixError("invalid_quota_flag", status_code=400)
    if not ((source is None or (isinstance(source, str) and source == "runtime_failure")) if quota_exhausted else (isinstance(source, str) and source in _RECOVERY_SOURCES)):
        raise ProjectCapabilityMatrixError("invalid_quota_source", status_code=400)
    pool_id, model = _pool_ids((pool,))[0], _pool_ids((model_id,), code="invalid_model_identity")[0]
    path = resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path)
    stamp = int(time.time()) if now_ts is None else now_ts
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path) or _empty_document(now_ts=stamp)
        key = encode_model_key(pool_id, model)
        cur_m = document["models"].get(key)
        hist_q = document.setdefault("historical_quotas", {})
        cur_hq = hist_q.get(key)
        ex_ts, ver_ts, was_ex = _quota_watermarks(cur_m, cur_hq)
        if quota_exhausted is False and was_ex and stamp <= ex_ts:
            return _keep_quota_exhausted(document, path, key, pool_id, model, cur_m, cur_hq, ex_ts, ver_ts)
        if quota_exhausted is True and not was_ex and ver_ts > 0 and stamp < ver_ts:
            return dict(cur_m or cur_hq or {})
        row = dict(cur_m or {}, pool=pool_id, model_id=model)
        if quota_exhausted:
            eff_ts = max(stamp, ex_ts) if was_ex else stamp
            row.update(quota_exhausted=True, quota_source="runtime_failure", quota_updated_at=eff_ts, quota_verified_at=ver_ts, dispatchable=False, block_reason=row.get("block_reason") or "quota_exhausted")
        else:
            eff_ver = max(stamp, ver_ts)
            row.update(quota_exhausted=False, quota_source=source, quota_updated_at=eff_ver, quota_verified_at=eff_ver)
            _restore_unblocked_row(document, pool_id, row)
        document["models"][key] = row
        document.setdefault("historical_models", {})[pool_id] = sorted({*(document["historical_models"].get(pool_id) or ()), model})
        pool_row = (document.get("pools") or {}).get(pool_id)
        if isinstance(pool_row, dict):
            pool_row["known_models"] = list(document["historical_models"][pool_id])
        _sync_quota_history(hist_q, key, row)
        if quota_exhausted and pool_wide:
            _block_pool_models(document, pool_id, key, stamp)
        _write_document(path, document)
        return row


def _cooldown_identity(pool, model_id):
    return _pool_ids((pool,))[0], _pool_ids((model_id,), code="invalid_model_identity")[0]


def _probe_failed_backoff(consecutive_failures):
    index = min(max(0, int(consecutive_failures) - 1), len(_PROBE_BACKOFF_SEC) - 1)
    return _PROBE_BACKOFF_SEC[index]


def _cooldown_duration(reason, consecutive_failures, duration_sec):
    if duration_sec is not None:
        if type(duration_sec) is not int or duration_sec <= 0:
            raise ProjectCapabilityMatrixError("invalid_cooldown_duration", status_code=400)
        return min(MAX_COOLDOWN_SEC, duration_sec)
    if reason == "probe_failed":
        return _probe_failed_backoff(consecutive_failures)
    if reason == "capacity_exhausted":
        return min(MAX_COOLDOWN_SEC, DEFAULT_CAPACITY_COOLDOWN_SEC * min(consecutive_failures, 3))
    if reason in ("timeout", "hang", "backend_refusal"):
        return min(MAX_COOLDOWN_SEC, DEFAULT_TIMEOUT_COOLDOWN_SEC * min(consecutive_failures, 3))
    if reason == "consecutive_failures":
        if consecutive_failures >= FAILURE_THRESHOLD_FOR_COOLDOWN:
            return min(MAX_COOLDOWN_SEC, DEFAULT_TIMEOUT_COOLDOWN_SEC * (consecutive_failures - FAILURE_THRESHOLD_FOR_COOLDOWN + 1))
        return None
    return DEFAULT_TIMEOUT_COOLDOWN_SEC


def record_project_model_cooldown(project_root, pool, model_id, *, reason="timeout", duration_sec=None, now_ts=None, state_dir=None, matrix_path=None, evidence_tier=None, fingerprint=None, quarantine=False):
    if not (isinstance(reason, str) and reason in COOLDOWN_REASONS):
        raise ProjectCapabilityMatrixError("invalid_cooldown_reason", status_code=400)
    pool_id, model = _cooldown_identity(pool, model_id)
    if duration_sec is not None and (type(duration_sec) is not int or duration_sec <= 0):
        raise ProjectCapabilityMatrixError("invalid_cooldown_duration", status_code=400)
    if type(quarantine) is not bool:
        raise ProjectCapabilityMatrixError("invalid_quarantine_flag", status_code=400)
    tier, fp = _scope_part(evidence_tier), _scope_part(fingerprint)
    path = resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path)
    stamp = int(time.time()) if now_ts is None else now_ts
    key = encode_cooldown_key(pool_id, model, tier, fp)
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path) or _empty_document(now_ts=stamp)
        prev = document["model_cooldowns"].get(key) or {}
        consecutive_failures = int(prev.get("consecutive_failures") or 0) + 1
        eff = None if quarantine else _cooldown_duration(reason, consecutive_failures, duration_sec)
        cooldown_until = (stamp + eff) if eff is not None else (None if quarantine else prev.get("cooldown_until"))
        active = bool(quarantine or (cooldown_until and cooldown_until > stamp))
        row = {"pool": pool_id, "model_id": model, "consecutive_failures": consecutive_failures, "last_failure_at": stamp, "cooldown_until": cooldown_until, "cooldown_reason": reason if active else prev.get("cooldown_reason"), "evidence_tier": tier, "fingerprint": fp, "quarantined": bool(quarantine)}
        document["model_cooldowns"][key] = row
        _write_document(path, document)
        return {**row, "active": active, "remaining_sec": (None if quarantine else max(0, (cooldown_until or 0) - stamp))}


def _cooldown_key_rows(document, pool_id, model, tier, fp):
    matched = []
    for key, row in (document.get("model_cooldowns") or {}).items():
        parsed = _split_cooldown_key(key)
        if parsed is None or parsed[0] != (pool_id, model):
            continue
        row_tier, row_fp = _scope_part(row.get("evidence_tier", parsed[1])), _scope_part(row.get("fingerprint", parsed[2]))
        if tier is not None and row_tier is not None and row_tier != tier:
            continue
        if tier is None and row_tier is not None:
            continue
        if fp is not None and row_fp is not None and row_fp != fp:
            continue
        matched.append((key, row))
    return matched


def clear_project_model_cooldown(project_root, pool, model_id, *, now_ts=None, state_dir=None, matrix_path=None, evidence_tier=None, fingerprint=None):
    pool_id, model = _cooldown_identity(pool, model_id)
    tier, fp = _scope_part(evidence_tier), _scope_part(fingerprint)
    path = resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path)
    stamp = int(time.time()) if now_ts is None else now_ts
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path)
        removed = 0
        if document is not None:
            cooldowns = document["model_cooldowns"]
            if tier is None and fp is None:
                removed = int(cooldowns.pop(encode_model_key(pool_id, model), None) is not None)
            else:
                for key, _row in _cooldown_key_rows(document, pool_id, model, tier, fp):
                    removed += int(cooldowns.pop(key, None) is not None)
            if removed:
                _write_document(path, document)
        return {"pool": pool_id, "model_id": model, "cleared": bool(removed), "cleared_at": stamp}


def _cooldown_active_row(row, stamp):
    until = row.get("cooldown_until")
    quarantined = row.get("quarantined") is True
    if quarantined:
        return True, None
    return bool(until is not None and until > stamp), (until - stamp if until is not None and until > stamp else None)


def _cooldown_scope_matches(row_tier, row_fp, tier, fp):
    if tier is not None and row_tier is not None and row_tier != tier:
        return False
    if fp is not None and row_fp is not None and row_fp != fp:
        return False
    return True


def load_project_active_cooldowns(project_root, *, now_ts=None, state_dir=None, matrix_path=None, document=None, evidence_tier=None, fingerprint=None):
    doc = (load_project_capability_matrix(project_root, state_dir=state_dir, matrix_path=matrix_path) if document is None else document) or {}
    stamp = int(time.time()) if now_ts is None else now_ts
    tier, fp = _scope_part(evidence_tier), _scope_part(fingerprint)
    scoped_query = tier is not None or fp is not None
    active = {}
    for key, row in (doc.get("model_cooldowns") or {}).items():
        if not isinstance(row, dict):
            continue
        is_active, remaining = _cooldown_active_row(row, stamp)
        if not is_active:
            continue
        parsed = _split_cooldown_key(key)
        ident = parsed[0] if parsed else (row.get("pool"), row.get("model_id"))
        row_tier = _scope_part(row.get("evidence_tier", parsed[1] if parsed else None))
        row_fp = _scope_part(row.get("fingerprint", parsed[2] if parsed else None))
        scoped_row = row_tier is not None or row_fp is not None
        if scoped_query and not _cooldown_scope_matches(row_tier, row_fp, tier, fp):
            continue
        info = {"pool": ident[0], "model_id": ident[1], "cooldown_until": row.get("cooldown_until"), "cooldown_reason": row.get("cooldown_reason"), "consecutive_failures": row.get("consecutive_failures"), "last_failure_at": row.get("last_failure_at"), "remaining_sec": remaining, "evidence_tier": row_tier, "fingerprint": row_fp, "quarantined": row.get("quarantined") is True}
        if scoped_row:
            active[(ident[0], ident[1], row_tier or "*", row_fp or "*")] = info
            if scoped_query:
                active[(ident[0], ident[1])] = info
        else:
            active[(ident[0], ident[1])] = info
    return active


def _cooldown_scope_value(value):
    return None if value in (None, "*") else _scope_part(value)


def _cooldown_entry_identity(key, info):
    if isinstance(key, tuple) and len(key) >= 2:
        pool, model = key[0], key[1]
        key_tier = _cooldown_scope_value(key[2]) if len(key) >= 3 else None
        key_fp = _cooldown_scope_value(key[3]) if len(key) >= 4 else None
    elif isinstance(key, str) and (parsed := _split_cooldown_key(key)) is not None:
        (pool, model), key_tier, key_fp = parsed
    else:
        return None
    row_tier = _cooldown_scope_value(info.get("evidence_tier")) if isinstance(info, dict) and "evidence_tier" in info else key_tier
    row_fp = _cooldown_scope_value(info.get("fingerprint")) if isinstance(info, dict) and "fingerprint" in info else key_fp
    return pool, model, row_tier, row_fp


def lookup_active_cooldown(active_cooldowns, pool, model_id, *, evidence_tier=None, fingerprint=None):
    if not isinstance(active_cooldowns, dict):
        return None
    tier, fp = _scope_part(evidence_tier), _scope_part(fingerprint)
    best, best_score = None, -1
    for key, info in active_cooldowns.items():
        ident = _cooldown_entry_identity(key, info)
        if ident is None or ident[:2] != (pool, model_id):
            continue
        _p, _m, row_tier, row_fp = ident
        if tier is None and fp is None:
            if row_tier is not None or row_fp is not None:
                continue
        else:
            if tier is not None and row_tier is not None and row_tier != tier:
                continue
            if tier is None and row_tier is not None:
                continue
            if fp is not None and row_fp is not None and row_fp != fp:
                continue
        score = 0 if (row_tier is None and row_fp is None) else (1 if row_fp is None else (3 if row_fp == fp else 2))
        if score > best_score:
            best, best_score = info, score
    return best


def _half_open_lease_key(pool: str, model_id: str, evidence_tier: str,
                         fingerprint: str | None) -> str:
    pool_id, model = _cooldown_identity(pool, model_id)
    tier = _scope_part(evidence_tier)
    if tier is None:
        raise ProjectCapabilityMatrixError("invalid_evidence_tier", status_code=400)
    fp = _scope_part(fingerprint) or "*"
    return f"{encode_model_key(pool_id, model)}|{tier}|{fp}"


def try_claim_stale_half_open(
    project_root, *, pool: str, model_id: str, evidence_tier: str,
    fingerprint: str | None, now_ts: int, lease_sec: int = 300,
    state_dir=None, matrix_path=None,
) -> str | None:
    """Claim a cross-process single-flight half-open lease under file lock."""
    if not _valid_nonneg_int(now_ts):
        raise ProjectCapabilityMatrixError("invalid_now_ts", status_code=400)
    if type(lease_sec) is not int or lease_sec <= 0:
        raise ProjectCapabilityMatrixError("invalid_lease_sec", status_code=400)
    key = _half_open_lease_key(pool, model_id, evidence_tier, fingerprint)
    path = resolve_project_matrix_path(
        project_root, state_dir=state_dir, matrix_path=matrix_path)
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path) or _empty_document(now_ts=now_ts)
        leases = {
            k: dict(v) for k, v in (document.get("half_open_leases") or {}).items()
            if v.get("expires_at", 0) > now_ts
        }
        if key in leases:
            return None
        claim_id = uuid.uuid4().hex
        leases[key] = {
            "claim_id": claim_id,
            "claimed_at": int(now_ts),
            "expires_at": int(now_ts) + int(lease_sec),
        }
        document["half_open_leases"] = leases
        _write_document(path, document)
        return claim_id


def release_stale_half_open(
    project_root, *, pool: str, model_id: str, evidence_tier: str,
    fingerprint: str | None, claim_id: str,
    state_dir=None, matrix_path=None,
) -> bool:
    """Release a half-open lease only when the stored claim_id matches."""
    if not isinstance(claim_id, str) or not claim_id.strip():
        return False
    key = _half_open_lease_key(pool, model_id, evidence_tier, fingerprint)
    path = resolve_project_matrix_path(
        project_root, state_dir=state_dir, matrix_path=matrix_path)
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path)
        if document is None:
            return False
        leases = document.get("half_open_leases") or {}
        stored = leases.get(key)
        if not isinstance(stored, dict) or stored.get("claim_id") != claim_id.strip():
            return False
        leases.pop(key, None)
        document["half_open_leases"] = leases
        _write_document(path, document)
        return True


install_facade_bridge(__name__, (_store_capability_matrix_schema, _store_capability_matrix_io))
