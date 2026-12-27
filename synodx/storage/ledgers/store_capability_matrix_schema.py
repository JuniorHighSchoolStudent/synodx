"""Extracted submodule ``store_capability_matrix_schema`` from ``store_project_capability_matrix.py``."""

from __future__ import annotations

import re
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.runtime.paths import resolve_project_runtime_dir


PROJECT_CAPABILITY_MATRIX_SCHEMA = "project-capability-matrix/1"


_MATRIX_NAME = "project-capability-matrix.json"


_COUNTERS = ("exec", "audit", "turn", "total")


_USAGE_GROUPS = {"exec": ("exec", "turn"), "audit": ("audit",), "all": ("total",)}


_MAX_RECENT = 50


_MAX_APPLIED_ATTEMPTS = 2048


_AUDIT_RESERVATION_TTL_SEC = 900


_MAX_AUDIT_RESERVATIONS_PER_POOL = 500


_PROBE_BACKOFF_SEC = (300, 900, 3600, 21600, 86400)


_DEFICIT_KINDS = ("exec", "audit")


COOLDOWN_REASONS = frozenset({"timeout", "hang", "consecutive_failures", "backend_refusal", "manual", "probe_failed", "capacity_exhausted"})


DEFAULT_TIMEOUT_COOLDOWN_SEC = 600


DEFAULT_CAPACITY_COOLDOWN_SEC = 180


MAX_COOLDOWN_SEC = 3600


FAILURE_THRESHOLD_FOR_COOLDOWN = 2


_RECOVERY_SOURCES = frozenset({"live_probe", "verified_evidence"})


_MODEL_SOURCES = frozenset({"runtime_failure", "live_probe", "verified_evidence", "cached_probe"})


_KEY_PART = re.compile(r"(?:[^%:]|%(?:25|3A))+", re.I)


class ProjectCapabilityMatrixError(ValueError):
    def __init__(self, code, message="", *, status_code=500):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


class ProjectCapabilityMatrixCorruptError(ProjectCapabilityMatrixError):
    def __init__(self, code="project_capability_matrix_corrupt", *, status_code=500):
        super().__init__(code, status_code=status_code)


def _lock_error():
    return ProjectCapabilityMatrixError("project_capability_matrix_lock_failed")


def _require(ok):
    if not ok:
        raise ProjectCapabilityMatrixCorruptError()


def _valid_nonneg_int(value):
    return type(value) is int and value >= 0


def encode_model_key(pool: str, model_id: str) -> str:
    return f"{pool.strip().replace('%', '%25').replace(':', '%3A')}:{model_id.strip()}"


def decode_model_key(key: str) -> tuple[str, str] | None:
    if not (isinstance(key, str) and ":" in key and key == key.strip()):
        return None
    ep, km = key.split(":", 1)
    if not _KEY_PART.fullmatch(ep) or not km or km != km.strip():
        return None
    cp = re.sub(r"%(25|3A)", lambda m: ":" if m.group(1).upper() == "3A" else "%", ep, flags=re.I)
    return (cp, km) if cp and cp == cp.strip() else None


def _scope_part(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def encode_cooldown_key(pool, model_id, evidence_tier=None, fingerprint=None):
    base = encode_model_key(pool, model_id)
    tier, fp = _scope_part(evidence_tier), _scope_part(fingerprint)
    if tier is None and fp is None:
        return base
    return f"{base}|{tier or '*'}|{fp or '*'}"


def _split_cooldown_key(key):
    if not isinstance(key, str):
        return None
    base, sep, rest = key.partition("|")
    identity = decode_model_key(base)
    if identity is None:
        return None
    if not sep:
        return identity, None, None
    parts = rest.split("|")
    if len(parts) != 2 or any(not part or part != part.strip() for part in parts):
        return None
    tier = None if parts[0] == "*" else parts[0]
    fp = None if parts[1] == "*" else parts[1]
    if (parts[0] != "*" and tier is None) or (parts[1] != "*" and fp is None):
        return None
    return identity, tier, fp


def _extract_row_identity(key, row, *, require_fields):
    if not (isinstance(key, str) and ":" in key and key == key.strip() and isinstance(row, dict)):
        return None
    rp, rm = row.get("pool"), row.get("model_id")
    p = rp.strip() if isinstance(rp, str) else ""
    m = rm.strip() if isinstance(rm, str) else ""
    if require_fields or (rp is not None and rm is not None):
        return (p, m) if isinstance(rp, str) and isinstance(rm, str) and p and m and (not require_fields or (rp == p and rm == m)) and key in (encode_model_key(p, m), f"{p}:{m}") else None
    if (decoded := decode_model_key(key)) is None or ":" in decoded[1]:
        return None
    cp, km = decoded
    return (cp, km) if (rp is None or (isinstance(rp, str) and rp == cp and rp.strip() == cp)) and (rm is None or (isinstance(rm, str) and rm == km and rm.strip() == km)) else None


def resolve_project_matrix_path(project_root, *, state_dir=None, matrix_path=None) -> Path:
    root = Path(project_root)
    base = resolve_project_runtime_dir(root)
    return Path(matrix_path) if matrix_path is not None else (Path(state_dir) / _MATRIX_NAME if state_dir is not None else base / _MATRIX_NAME)


def _quota_history_ok(q, src, u_ts, v_ts):
    return type(q) is bool and _valid_nonneg_int(u_ts) and isinstance(src, str) and src in _MODEL_SOURCES and ((src == "runtime_failure" and (v_ts is None or v_ts <= u_ts)) if q is True else (src in _RECOVERY_SOURCES and _valid_nonneg_int(v_ts) and v_ts <= u_ts))


def _model_quota_ok(q, src, u_ts, v_ts):
    recovery = isinstance(src, str) and src in _RECOVERY_SOURCES
    return (src == "runtime_failure" and _valid_nonneg_int(u_ts) and (v_ts is None or v_ts <= u_ts)) if q is True else (((src is None or src == "cached_probe" or recovery) and (v_ts is None or u_ts is None or v_ts <= u_ts) and (recovery or v_ts in (None, 0))) if q is False else (src is None and v_ts in (None, 0)))


def _validate_quota_rows(rows, *, require_fields, check):
    clean, seen = {}, set()
    for key, row in rows.items():
        _require((ident := _extract_row_identity(key, row, require_fields=require_fields)) is not None and ident not in seen)
        seen.add(ident)
        q, src, u_ts, v_ts = (row.get(k) for k in ("quota_exhausted", "quota_source", "quota_updated_at", "quota_verified_at"))
        _require((q is None or type(q) is bool) and (u_ts is None or _valid_nonneg_int(u_ts)) and (v_ts is None or _valid_nonneg_int(v_ts)) and (src is None or isinstance(src, str)) and check(q, src, u_ts, v_ts))
        clean[encode_model_key(*ident)] = {**row, "pool": ident[0], "model_id": ident[1]}
    return clean


def _normalize_model_tier_row(row, container_ver=None):
    ver = resolve_item_taxonomy_version(row, container_ver, default=1)
    out = dict(row)
    for field in ("capability_tier", "probed_capability_tier"):
        raw = out.get(field)
        if isinstance(raw, str) and raw.strip():
            out[field] = normalize_capability_tier(raw, taxonomy_version=ver)
    out["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return out


def _validate_quotas(raw_hq):
    return _validate_quota_rows(raw_hq, require_fields=True, check=_quota_history_ok)


def _validate_models(models, *, container_ver=1):
    cleaned = _validate_quota_rows(models, require_fields=False, check=_model_quota_ok)
    try:
        return {key: _normalize_model_tier_row(row, container_ver) for key, row in cleaned.items()}
    except ValueError as error:
        raise ProjectCapabilityMatrixCorruptError() from error


def _validate_dispatches(rows, nested):
    clean = {}
    for pool, row in rows.items():
        counts = row.get("dispatches") if nested and isinstance(row, dict) else row
        _require(isinstance(pool, str) and bool(pool.strip()) and isinstance(counts, dict) and not (set(counts) - set(_COUNTERS)) and all(type(counts.get(k)) is int and counts[k] >= 0 for k in _COUNTERS))
        if not nested:
            clean[pool] = {k: counts[k] for k in _COUNTERS}
            continue
        out = dict(row, dispatches={k: counts[k] for k in _COUNTERS})
        if "known_models" in row:
            _require(isinstance(km := row.get("known_models"), list) and all(isinstance(m, str) and bool(m.strip()) for m in km))
            out["known_models"] = sorted({m.strip() for m in km})
        clean[pool] = out
    return clean


def _validate_cooldown_row(key, row):
    _require(isinstance(row, dict))
    parsed = _split_cooldown_key(key)
    _require(parsed is not None)
    ident, key_tier, key_fp = parsed
    rp, rm = row.get("pool"), row.get("model_id")
    _require(isinstance(rp, str) and isinstance(rm, str) and rp.strip() == ident[0] and rm.strip() == ident[1])
    cf, lf, cu, cr = (row.get(k) for k in ("consecutive_failures", "last_failure_at", "cooldown_until", "cooldown_reason"))
    _require(_valid_nonneg_int(cf) and (lf is None or _valid_nonneg_int(lf)) and (cu is None or _valid_nonneg_int(cu)) and (cr is None or (isinstance(cr, str) and cr in COOLDOWN_REASONS)))
    rt, rf, quarantined = row.get("evidence_tier"), row.get("fingerprint"), row.get("quarantined", False)
    _require((rt is None or isinstance(rt, str)) and (rf is None or isinstance(rf, str)) and type(quarantined) is bool)
    _require(key_tier == _scope_part(rt) and key_fp == _scope_part(rf))
    if quarantined:
        _require(cu is None)
    return {**row, "pool": ident[0], "model_id": ident[1], "evidence_tier": _scope_part(rt), "fingerprint": _scope_part(rf), "quarantined": quarantined}


def _validate_cooldowns(raw):
    _require(isinstance(raw, dict))
    clean = {}
    for key, row in raw.items():
        clean[key] = _validate_cooldown_row(key, row)
    return clean


def _validate_deficits(raw):
    _require(isinstance(raw, dict) and not (set(raw) - set(_DEFICIT_KINDS)))
    clean = {}
    for kind, rows in raw.items():
        _require(isinstance(rows, dict))
        bucket = {}
        for pool, entry in rows.items():
            _require(isinstance(pool, str) and bool(pool.strip()) and isinstance(entry, dict))
            deficit, updated = entry.get("deficit"), entry.get("updated_at")
            _require(not isinstance(deficit, bool) and isinstance(deficit, (int, float)) and abs(float(deficit)) < 1e9 and _valid_nonneg_int(updated))
            bucket[pool.strip()] = {"deficit": float(deficit), "updated_at": updated}
        clean[kind] = bucket
    return {kind: dict(clean.get(kind) or {}) for kind in _DEFICIT_KINDS}


def _validate_audit_reservations(raw):
    _require(isinstance(raw, dict))
    clean = {}
    for pool, count in raw.items():
        _require(isinstance(pool, str) and bool(pool.strip()) and _valid_nonneg_int(count))
        clean[pool.strip()] = count
    return clean


def _validate_audit_reservation_entries(raw):
    _require(isinstance(raw, dict))
    clean = {}
    for pool, rows in raw.items():
        _require(isinstance(pool, str) and bool(pool.strip()) and isinstance(rows, list))
        bucket = []
        for entry in rows:
            _require(isinstance(entry, dict))
            reserved_at, expires_at = entry.get("reserved_at"), entry.get("expires_at")
            attempt_id = entry.get("attempt_id")
            _require(_valid_nonneg_int(reserved_at) and _valid_nonneg_int(expires_at)
                     and expires_at >= reserved_at
                     and (attempt_id is None or (isinstance(attempt_id, str) and bool(attempt_id.strip()))))
            bucket.append({"reserved_at": reserved_at, "expires_at": expires_at,
                           "attempt_id": attempt_id.strip() if isinstance(attempt_id, str) else None})
        clean[pool.strip()] = bucket
    return clean


def _clean_audit_reservation_entries(entries, effective_now):
    cleaned = {}
    for pool, rows in entries.items():
        live = [dict(row) for row in rows if row["expires_at"] > effective_now]
        if len(live) > _MAX_AUDIT_RESERVATIONS_PER_POOL:
            live.sort(key=lambda row: (row["reserved_at"], row["expires_at"]))
            live = live[-_MAX_AUDIT_RESERVATIONS_PER_POOL:]
        if live:
            cleaned[pool] = live
    return cleaned


def _audit_reservation_counts(entries, effective_now):
    return {pool: sum(1 for row in rows if row["expires_at"] > effective_now)
            for pool, rows in entries.items()
            if any(row["expires_at"] > effective_now for row in rows)}


def _migrate_legacy_audit_reservations(document, *, ttl_sec=_AUDIT_RESERVATION_TTL_SEC):
    legacy = _validate_audit_reservations(document.get("audit_reservations") or {})
    ts = document.get("updated_at")
    if not legacy or not (_valid_nonneg_int(ts) and ts > 0):
        return {}
    entries = {}
    for pool, count in legacy.items():
        if count > 0:
            entries[pool] = [{"reserved_at": ts, "expires_at": ts + ttl_sec,
                              "attempt_id": None} for _ in range(count)]
    return entries


def _reconcile_audit_reservation_entries(document, *, effective_now,
                                         ttl_sec=_AUDIT_RESERVATION_TTL_SEC, clean=False):
    if "audit_reservation_entries" in document:
        entries = _validate_audit_reservation_entries(document["audit_reservation_entries"])
    else:
        entries = _migrate_legacy_audit_reservations(document, ttl_sec=ttl_sec)
    if clean:
        entries = _clean_audit_reservation_entries(entries, effective_now)
    return entries, _audit_reservation_counts(entries, effective_now)


def _document_effective_now(document, effective_now=None):
    if effective_now is not None:
        return effective_now
    ts = document.get("updated_at")
    return ts if _valid_nonneg_int(ts) else 0


def _validate_applied_attempts(raw):
    _require(isinstance(raw, list) and all(isinstance(item, str) and bool(item.strip()) for item in raw))
    return list(dict.fromkeys(raw))[-_MAX_APPLIED_ATTEMPTS:]


def _validate_half_open_leases(raw):
    _require(isinstance(raw, dict))
    clean = {}
    for key, entry in raw.items():
        _require(isinstance(key, str) and bool(key.strip()) and isinstance(entry, dict))
        claim_id = entry.get("claim_id")
        claimed_at, expires_at = entry.get("claimed_at"), entry.get("expires_at")
        _require(isinstance(claim_id, str) and bool(claim_id.strip())
                 and _valid_nonneg_int(claimed_at) and _valid_nonneg_int(expires_at))
        clean[key.strip()] = {
            "claim_id": claim_id.strip(),
            "claimed_at": claimed_at,
            "expires_at": expires_at,
        }
    return clean
