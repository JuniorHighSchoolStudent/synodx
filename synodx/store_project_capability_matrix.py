from __future__ import annotations
import json, re, time, uuid
from pathlib import Path
from .capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .paths import resolve_project_runtime_dir
from .store_locked_json import atomic_write_compact_json, locked_file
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
def _validate(document, *, effective_now=None, ttl_sec=_AUDIT_RESERVATION_TTL_SEC):
    _require(isinstance(document, dict) and document.get("schema") == PROJECT_CAPABILITY_MATRIX_SCHEMA)
    try:
        doc_ver = resolve_item_taxonomy_version(document, None, default=1)
    except ValueError as error:
        raise ProjectCapabilityMatrixCorruptError() from error
    pools, models, recent, hist = document.get("pools"), document.get("models"), document.get("recent_dispatches", []), document.get("historical_dispatches", {})
    raw_hq, epoch = document.get("historical_quotas", {}), document.get("probe_cache_epoch")
    _require(isinstance(pools, dict) and isinstance(models, dict) and isinstance(recent, list) and isinstance(hist, dict) and isinstance(raw_hq, dict) and (epoch is None or (isinstance(epoch, (int, float)) and not isinstance(epoch, bool))) and isinstance(raw_hm := document.get("historical_models") or {}, dict) and isinstance((raw_cd := document.get("model_cooldowns") or {}), dict) and all(isinstance(p, str) and p.strip() and isinstance(v, list) and all(isinstance(m, str) and m.strip() for m in v) for p, v in raw_hm.items()))
    clean_models, clean_hq = _validate_models(models, container_ver=doc_ver), _validate_quotas(raw_hq)
    _require(all(clean_models[k].get("quota_exhausted") is True for k, row in clean_hq.items() if row["quota_exhausted"] is True and k in clean_models))
    optional = {
        "pool_deficits": _validate_deficits(document.get("pool_deficits") or {}),
        "applied_attempt_ids": _validate_applied_attempts(document.get("applied_attempt_ids") or []),
        "half_open_leases": _validate_half_open_leases(document.get("half_open_leases") or {}),
    }
    entries, derived = _reconcile_audit_reservation_entries(
        document, effective_now=_document_effective_now(document, effective_now),
        ttl_sec=ttl_sec)
    optional["audit_reservations"] = derived
    if "audit_reservation_entries" in document or entries:
        optional["audit_reservation_entries"] = entries
    return {"schema": PROJECT_CAPABILITY_MATRIX_SCHEMA, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION, "project_id": str(document.get("project_id") or ""), "config_digest": str(document.get("config_digest") or ""), "pools": _validate_dispatches(pools, True), "models": clean_models, "historical_dispatches": _validate_dispatches(hist, False), "historical_quotas": clean_hq, "historical_models": {p: sorted({m.strip() for m in v}) for p, v in raw_hm.items()}, "recent_dispatches": list(recent), "model_cooldowns": _validate_cooldowns(raw_cd), "updated_at": document.get("updated_at") or 0, **optional, **({"probe_cache_epoch": epoch} if epoch is not None else {})}
def _read_document(path, *, effective_now=None, ttl_sec=_AUDIT_RESERVATION_TTL_SEC):
    try:
        if not path.exists():
            return None
        _require(path.is_file())
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ProjectCapabilityMatrixCorruptError() from error
    return _validate(raw, effective_now=effective_now, ttl_sec=ttl_sec)
def _write_document(path, document, *, effective_now=None, ttl_sec=_AUDIT_RESERVATION_TTL_SEC):
    _validate(document, effective_now=effective_now, ttl_sec=ttl_sec)
    atomic_write_compact_json(path, document)
def _empty_document(project_id="", config_digest="", now_ts=0):
    return {"schema": PROJECT_CAPABILITY_MATRIX_SCHEMA, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION, "project_id": project_id, "config_digest": config_digest, "pools": {}, "models": {}, "historical_dispatches": {}, "historical_quotas": {}, "historical_models": {}, "recent_dispatches": [], "model_cooldowns": {}, "pool_deficits": {"exec": {}, "audit": {}}, "audit_reservations": {}, "applied_attempt_ids": [], "half_open_leases": {}, "updated_at": now_ts}
def _pressures(row):
    counters, weight = row["dispatches"], row.get("usage_weight")
    row["exec_pressure"], row["audit_pressure"] = (round((counters["exec"] + counters["turn"]) / weight, 6) if (usable := not isinstance(weight, bool) and isinstance(weight, (int, float)) and weight > 0) else None), (round(counters["audit"] / weight, 6) if usable else None)
    return row
def _retained_pool(old_row, new_row):
    return _pressures({**new_row, "dispatches": dict(old) if isinstance(old := old_row.get("dispatches") if isinstance(old_row, dict) else None, dict) else dict.fromkeys(_COUNTERS, 0)})
def _quota_watermarks(*rows):
    rows = [row for row in rows if isinstance(row, dict)]
    ex = [u if _valid_nonneg_int(u := row.get("quota_updated_at")) else 0 for row in rows if row.get("quota_exhausted") is True and row.get("quota_source") == "runtime_failure"]
    ver = [v for row in rows if row.get("quota_exhausted") is True and row.get("quota_source") == "runtime_failure" and _valid_nonneg_int(u := row.get("quota_updated_at")) and _valid_nonneg_int(v := row.get("quota_verified_at")) and v <= u]
    ver += [max(v if _valid_nonneg_int(v := row.get("quota_verified_at")) else 0, u if _valid_nonneg_int(u := row.get("quota_updated_at")) else 0) for row in rows if row.get("quota_exhausted") is False and isinstance(row.get("quota_source"), str) and row.get("quota_source") in _RECOVERY_SOURCES]
    best_ex, best_ver = max([0, *ex]), max([0, *ver])
    return best_ex, best_ver, bool(ex) and best_ex >= best_ver
def _retained_model(old_row, new_row, stamp, hq_row=None):
    best_ex, best_ver, prior_ex = _quota_watermarks(old_row, hq_row)
    inh = next((r["quota_source"] for r in (old_row, hq_row) if isinstance(r, dict) and r.get("quota_source") in _RECOVERY_SOURCES), "verified_evidence")
    rec = new_row.get("quota_exhausted") is False and isinstance(src := new_row.get("quota_source"), str) and src in _RECOVERY_SOURCES
    probe = stamp if "quota_verified_at" not in new_row else int(new_row.get("quota_verified_at") or 0)
    if prior_ex and not (rec and probe > best_ex):
        new_row.update(quota_exhausted=True, quota_source="runtime_failure", quota_updated_at=best_ex, quota_verified_at=best_ver, dispatchable=False, block_reason=new_row.get("block_reason") or "quota_exhausted")
        return new_row, best_ver, inh
    eff, ver_src = max(best_ver, probe if rec else 0), src if rec else inh
    if new_row.get("quota_exhausted") is False and eff > 0:
        new_row.update(quota_verified_at=eff, quota_updated_at=max(int(new_row.get("quota_updated_at") or 0), eff), quota_source=ver_src)
    elif new_row.get("quota_exhausted") is None:
        new_row.update(quota_exhausted=None, quota_source=None)
    if new_row.get("quota_exhausted") is True:
        new_row.update(dispatchable=False, block_reason=new_row.get("block_reason") or "quota_exhausted")
    return new_row, eff, ver_src
def _quota_record(key, row):
    return {"pool": (p := _extract_row_identity(key, row, require_fields=False) or ("", ""))[0], "model_id": p[1], "quota_exhausted": True, "quota_source": "runtime_failure", "quota_updated_at": int(row.get("quota_updated_at") or 0), "quota_verified_at": row.get("quota_verified_at"), "credit_multiplier": row.get("credit_multiplier")}
def _recovery_record(pool, model_id, ver_ts, src, credit_multiplier):
    return {"pool": pool, "model_id": model_id, "quota_exhausted": False, "quota_source": src if isinstance(src, str) and src in _RECOVERY_SOURCES else "verified_evidence", "quota_updated_at": ver_ts, "quota_verified_at": ver_ts, "credit_multiplier": credit_multiplier}
def _canonical_model_rows(models):
    normalized, seen = {}, set()
    for key, row in models.items():
        if (ident := _extract_row_identity(key.strip() if isinstance(key, str) else key, row, require_fields=False)) is None or ident in seen:
            raise ProjectCapabilityMatrixError("invalid_matrix_payload" if ident is None else "duplicate_model_identity", status_code=400)
        seen.add(ident)
        try:
            clean = _normalize_model_tier_row({**row, "pool": ident[0], "model_id": ident[1]}, None)
        except ValueError as error:
            raise ProjectCapabilityMatrixError("invalid_matrix_payload", status_code=400) from error
        normalized[encode_model_key(*ident)] = clean
    return normalized
def _sync_quota_history(hist_q, key, row, ver_ts=0, ver_src="verified_evidence"):
    ck = encode_model_key(*ident) if (ident := _extract_row_identity(key, row, require_fields=False)) is not None else key
    hist_q.pop(key, None)
    if row.get("quota_exhausted") is True and row.get("quota_source") == "runtime_failure":
        hist_q[ck] = _quota_record(ck, row)
    elif row.get("quota_exhausted") is None and ver_ts > 0:
        hist_q[ck] = _recovery_record(*(ident if ident is not None else ("", "")), ver_ts, ver_src, row.get("credit_multiplier"))
    else:
        hist_q.pop(ck, None)
def _merge_quota_models(models, old_models, hist_q, stamp):
    merged_models = {}
    for key, row in _canonical_model_rows(models).items():
        merged, ver_ts, ver_src = _retained_model(old_models.get(key), dict(row), stamp, hist_q.get(key))
        merged_models[key] = merged
        _sync_quota_history(hist_q, key, merged, ver_ts, ver_src)
    return merged_models
def _retain_absent_quota(key, row, hist_q):
    p, m = str(row.get("pool") or "").strip(), str(row.get("model_id") or "").strip()
    ck = encode_model_key(p, m) if p and m else key
    old = hist_q.pop(key, None) if ck != key else hist_q.get(ck)
    ex_ts, ver_ts, is_ex = _quota_watermarks(row, old)
    if is_ex:
        hist_q[ck] = _quota_record(ck, {**row, "pool": p, "model_id": m, "quota_updated_at": ex_ts, "quota_verified_at": ver_ts})
    elif ver_ts > 0:
        hist_q[ck] = _recovery_record(p, m, ver_ts, row.get("quota_source"), row.get("credit_multiplier"))
def load_project_capability_matrix(project_root, *, state_dir=None, matrix_path=None):
    with locked_file(path := resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path), lock_error_factory=_lock_error):
        return _read_document(path)
def _known_models_for(name, old_pools, old_models, payload_models, hist_q):
    old = old_pools.get(name) if isinstance(old_pools.get(name), dict) else {}
    ids = [*(old.get("known_models") or ()), *(row.get("model_id") for source in (old_models, payload_models, hist_q) for row in source.values() if isinstance(row, dict) and str(row.get("pool") or "").strip() == name)]
    return sorted({m.strip() for m in ids if isinstance(m, str) and m.strip()})
def save_synced_project_matrix(project_root, *, project_id, config_digest, pools, models, now_ts=None, state_dir=None, matrix_path=None, live_digest_fn=None, probe_cache_epoch=None):
    if any(not isinstance(key, str) or not key.strip() or not isinstance(row, dict) for key, row in [*pools.items(), *models.items()]):
        raise ProjectCapabilityMatrixError("invalid_matrix_payload", status_code=400)
    payload_models = _canonical_model_rows(models)
    path = resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path)
    stamp = int(time.time()) if now_ts is None else now_ts
    with locked_file(path, lock_error_factory=_lock_error):
        live_digest = str(live_digest_fn() or "") if callable(live_digest_fn) else ""
        if live_digest and config_digest and live_digest != str(config_digest):
            raise ProjectCapabilityMatrixError("stale_config_digest", status_code=409)
        existing = _read_document(path) or {}
        old_pools, old_models = existing.get("pools") or {}, existing.get("models") or {}
        history = {**{p: dict(c) for p, c in (existing.get("historical_dispatches") or {}).items() if isinstance(c, dict)}, **{p: dict(r["dispatches"]) for p, r in old_pools.items() if isinstance(r, dict) and isinstance(r.get("dispatches"), dict)}}
        hist_q = {k: dict(v) for k, v in (existing.get("historical_quotas") or {}).items()}
        for key in [key for key in old_models if key not in payload_models]:
            _retain_absent_quota(key, old_models[key], hist_q)
        hist_m = {name: sorted({*((existing.get("historical_models") or {}).get(name) or ()), *_known_models_for(name, old_pools, old_models, payload_models, hist_q)}) for name in {*(existing.get("historical_models") or {}), *old_pools, *(key.strip() for key in pools), *(str(row.get("pool") or "").strip() for source in (old_models, payload_models, hist_q) for row in source.values() if isinstance(row, dict))} if name}
        document = _empty_document(str(project_id or ""), str(config_digest or ""), stamp)
        for name, row in ((key.strip(), row) for key, row in pools.items()):
            old = old_pools.get(name) or ({"dispatches": history[name]} if name in history else None)
            document["pools"][name] = _retained_pool(old, dict(row))
            document["pools"][name]["known_models"] = list(hist_m.get(name, ()))
            history[name] = dict(document["pools"][name]["dispatches"])
        document.update(model_cooldowns={k: dict(v) for k, v in (existing.get("model_cooldowns") or {}).items()}, pool_deficits={kind: {k: dict(v) for k, v in ((existing.get("pool_deficits") or {}).get(kind) or {}).items()} for kind in _DEFICIT_KINDS}, audit_reservations=dict(existing.get("audit_reservations") or {}), applied_attempt_ids=list(existing.get("applied_attempt_ids") or [])[-_MAX_APPLIED_ATTEMPTS:], half_open_leases={k: dict(v) for k, v in (existing.get("half_open_leases") or {}).items()}, historical_dispatches=history, historical_quotas=hist_q, historical_models=hist_m, recent_dispatches=list(existing.get("recent_dispatches") or [])[-_MAX_RECENT:], models=_merge_quota_models(payload_models, old_models, hist_q, stamp), **({"probe_cache_epoch": probe_cache_epoch} if isinstance(probe_cache_epoch, (int, float)) and not isinstance(probe_cache_epoch, bool) else {}))
        entries, derived = _reconcile_audit_reservation_entries(existing, effective_now=stamp, clean=True)
        document["audit_reservation_entries"] = entries
        document["audit_reservations"] = derived
        _write_document(path, document, effective_now=stamp)
        return document
def _pool_ids(values, code="invalid_pool_name", *, dedupe=True):
    names = [values] if isinstance(values, str) else list(values or ())
    if any(not isinstance(item, str) or not item.strip() for item in names):
        raise ProjectCapabilityMatrixError(code, status_code=400)
    cleaned = [item.strip() for item in names]
    return list(dict.fromkeys(cleaned)) if dedupe else cleaned
def _dispatch_snapshot(path, document):
    return {"path": str(path), "exec_usage": _usage(document, "exec"), "audit_usage": _usage(document, "audit"),
            "audit_reservations": dict(document.get("audit_reservations") or {}),
            "pool_deficits": {kind: dict((document.get("pool_deficits") or {}).get(kind) or {}) for kind in _DEFICIT_KINDS}}
def _validate_deficit_step(step):
    if not isinstance(step, dict):
        raise ProjectCapabilityMatrixError("invalid_deficit_step", status_code=400)
    eligible, selected = step.get("eligible_pools"), step.get("selected_pool")
    if not isinstance(eligible, list) or not eligible or not all(isinstance(p, str) and p.strip() for p in eligible):
        raise ProjectCapabilityMatrixError("invalid_deficit_step", status_code=400)
    if not isinstance(selected, str) or not selected.strip() or selected.strip() not in {p.strip() for p in eligible}:
        raise ProjectCapabilityMatrixError("invalid_deficit_step", status_code=400)
    return [p.strip() for p in eligible], selected.strip()
def _apply_deficit_step(document, kind, step, *, stamp, weights, half_life_sec, clamp_max):
    if step is None:
        return
    from .user_selection_policy import SelectionPolicyError, update_pool_deficits
    eligible, selected = _validate_deficit_step(step)
    table = document.setdefault("pool_deficits", {"exec": {}, "audit": {}}).setdefault(kind, {})
    try:
        updated, _deltas = update_pool_deficits(table, eligible, selected, weights, now_ts=stamp,
                                                 half_life_sec=half_life_sec, clamp_max=clamp_max)
    except SelectionPolicyError:
        raise ProjectCapabilityMatrixError("invalid_deficit_step", status_code=400) from None
    table.clear()
    table.update(updated)
def record_project_pool_dispatch(project_root, *, exec_pools=(), audit_pools=(), audit_reservations=(), turn_pool=None, role="", model="", now_ts=None, state_dir=None, matrix_path=None, attempt_id=None, exec_deficit_step=None, audit_deficit_step=None, weights=None, half_life_sec=86400.0, clamp_max=2.0, ttl_sec=_AUDIT_RESERVATION_TTL_SEC):
    columns = {"exec": _pool_ids(exec_pools, dedupe=False), "audit": _pool_ids(audit_pools, dedupe=False), "turn": _pool_ids((turn_pool,)) if turn_pool is not None else []}
    reserved = _pool_ids(audit_reservations, dedupe=False)
    if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id.strip()):
        raise ProjectCapabilityMatrixError("invalid_attempt_id", status_code=400)
    if type(ttl_sec) is not int or ttl_sec < 0:
        raise ProjectCapabilityMatrixError("invalid_ttl_sec", status_code=400)
    attempt_key = attempt_id.strip() if isinstance(attempt_id, str) else None
    path = resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path)
    stamp = int(time.time()) if now_ts is None else now_ts
    with locked_file(path, lock_error_factory=_lock_error):
        document = _read_document(path, effective_now=stamp, ttl_sec=ttl_sec) or _empty_document(now_ts=stamp)
        entries, derived = _reconcile_audit_reservation_entries(document, effective_now=stamp, ttl_sec=ttl_sec, clean=True)
        document["audit_reservation_entries"] = entries
        document["audit_reservations"] = derived
        applied = list(document.get("applied_attempt_ids") or [])
        if attempt_key is not None and attempt_key in applied:
            return {**_dispatch_snapshot(path, document), "idempotent_replay": True}
        hist = document.setdefault("historical_dispatches", {})
        for kind, ids in columns.items():
            for pool in ids:
                row = document["pools"].setdefault(pool, {"usage_weight": 1.0, "dispatches": dict(hist[pool]) if isinstance(hist.get(pool), dict) else dict.fromkeys(_COUNTERS, 0)})
                row["dispatches"].update({kind: row["dispatches"][kind] + 1, "total": row["dispatches"]["total"] + 1})
                _pressures(row)
                hist[pool] = dict(row["dispatches"])
        for pool in reserved:
            entries.setdefault(pool, []).append({"reserved_at": stamp,
                                                 "expires_at": stamp + ttl_sec,
                                                 "attempt_id": attempt_key})
        document["audit_reservation_entries"] = _clean_audit_reservation_entries(entries, stamp)
        document["audit_reservations"] = _audit_reservation_counts(
            document["audit_reservation_entries"], stamp)
        _apply_deficit_step(document, "exec", exec_deficit_step, stamp=stamp, weights=weights, half_life_sec=half_life_sec, clamp_max=clamp_max)
        _apply_deficit_step(document, "audit", audit_deficit_step, stamp=stamp, weights=weights, half_life_sec=half_life_sec, clamp_max=clamp_max)
        receipt = {"ts": stamp, "role": str(role or ""), "model": str(model or ""), "exec_pools": columns["exec"], "audit_pools": columns["audit"], "audit_reservations": reserved, "turn_pool": columns["turn"][0] if columns["turn"] else None, "attempt_id": attempt_key}
        document["recent_dispatches"] = [*document["recent_dispatches"], receipt][-_MAX_RECENT:]
        if attempt_key is not None:
            document["applied_attempt_ids"] = [*applied, attempt_key][-_MAX_APPLIED_ATTEMPTS:]
        _write_document(path, document, effective_now=stamp, ttl_sec=ttl_sec)
        return _dispatch_snapshot(path, document)
def load_project_pool_deficits(project_root, *, kind="exec", state_dir=None, matrix_path=None):
    if kind not in _DEFICIT_KINDS:
        raise ProjectCapabilityMatrixError("invalid_deficit_kind", status_code=400)
    document = load_project_capability_matrix(project_root, state_dir=state_dir, matrix_path=matrix_path)
    return {} if document is None else {pool: dict(row) for pool, row in ((document.get("pool_deficits") or {}).get(kind) or {}).items()}
def load_project_audit_reservations(project_root, *, state_dir=None, matrix_path=None, now_ts=None):
    effective_now = int(time.time()) if now_ts is None else now_ts
    document = _read_document(resolve_project_matrix_path(project_root, state_dir=state_dir, matrix_path=matrix_path), effective_now=effective_now)
    return {} if document is None else dict(document.get("audit_reservations") or {})
def _usage(document, kind):
    groups = _USAGE_GROUPS[kind]
    return {pool: sum(row["dispatches"][key] for key in groups) for pool, row in document["pools"].items()}
def load_project_pool_usage(project_root, *, kind="exec", state_dir=None, matrix_path=None):
    if kind not in _USAGE_GROUPS:
        raise ProjectCapabilityMatrixError("invalid_usage_kind", status_code=400)
    document = load_project_capability_matrix(project_root, state_dir=state_dir, matrix_path=matrix_path)
    return {} if document is None else _usage(document, kind)
def load_project_known_quota(project_root, *, state_dir=None, matrix_path=None, document=None,
                             include_credit_metadata: bool = False):
    doc = (load_project_capability_matrix(project_root, state_dir=state_dir, matrix_path=matrix_path) if document is None else document) or {}
    rows = [row for row in [*(doc.get("historical_quotas") or {}).values(), *(doc.get("models") or {}).values()] if isinstance(row, dict) and isinstance(row.get("pool"), str) and isinstance(row.get("model_id"), str)]
    models_map, pools_map, known = doc.get("models") or {}, doc.get("pools") or {}, {}
    for ident in dict.fromkeys((row["pool"], row["model_id"]) for row in rows):
        group = [row for row in rows if (row["pool"], row["model_id"]) == ident]
        pick = max((row for row in group if type(row.get("quota_exhausted")) is bool), key=lambda row: (max(int(row.get("quota_updated_at") or 0), int(row.get("quota_verified_at") or 0)), row["quota_exhausted"]), default={})
        _, _, is_ex = _quota_watermarks(*group)
        cur_m = models_map.get(encode_model_key(*ident))
        pool_enabled = ((pools_map.get(ident[0])) or {}).get("enabled") is not False
        if is_ex or not (isinstance(cur_m, dict) and cur_m.get("quota_exhausted") is None and pool_enabled):
            source = pick.get("cost_source")
            credit = pick.get("credit_multiplier")
            entry = {"quota_exhausted": is_ex, "credit_multiplier": credit}
            if include_credit_metadata:
                entry["cost_source"] = source
                entry["credit_origin"] = ("declared" if source == "declared" else
                                          ("matrix_derived" if credit is not None else None))
            known[ident] = entry
    return known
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
def mark_project_model_quota(project_root, pool, model_id, *, quota_exhausted, source=None, now_ts=None, state_dir=None, matrix_path=None):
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
