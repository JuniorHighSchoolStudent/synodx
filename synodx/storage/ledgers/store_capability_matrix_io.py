"""Extracted submodule ``store_capability_matrix_io`` from ``store_project_capability_matrix.py``."""

from __future__ import annotations

import json
import time
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    resolve_item_taxonomy_version,
)
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json, locked_file

from synodx.storage.ledgers.store_capability_matrix_schema import (
    PROJECT_CAPABILITY_MATRIX_SCHEMA,
    ProjectCapabilityMatrixCorruptError,
    ProjectCapabilityMatrixError,
    _AUDIT_RESERVATION_TTL_SEC,
    _COUNTERS,
    _DEFICIT_KINDS,
    _MAX_APPLIED_ATTEMPTS,
    _MAX_RECENT,
    _RECOVERY_SOURCES,
    _USAGE_GROUPS,
    _audit_reservation_counts,
    _clean_audit_reservation_entries,
    _document_effective_now,
    _extract_row_identity,
    _lock_error,
    _normalize_model_tier_row,
    _reconcile_audit_reservation_entries,
    _require,
    _valid_nonneg_int,
    _validate_applied_attempts,
    _validate_cooldowns,
    _validate_deficits,
    _validate_dispatches,
    _validate_half_open_leases,
    _validate_models,
    _validate_quotas,
    encode_model_key,
    resolve_project_matrix_path,
)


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
    from synodx.policy.routing.user_selection_policy import SelectionPolicyError, update_pool_deficits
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
                             include_credit_metadata: bool = False,
                             include_quota_origin: bool = False):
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
            if include_quota_origin:
                entry["quota_origin"] = "matrix_persisted"
            known[ident] = entry
    return known
