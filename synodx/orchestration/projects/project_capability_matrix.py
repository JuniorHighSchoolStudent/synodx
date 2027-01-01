"""Layer 4: 跨项目回退路径与项目级「能力-权重矩阵表」同步器（不依赖 L5/L6）。"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from inspect import signature
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_catalog_cache import catalog_cache_path
from synodx.runtime.evidence.capability_evidence_ledger import read_valid_evidence
from synodx.runtime.evidence.capability_evidence_tiers import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    derive_tier,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.policy.routing.cost_routing_policy import (
    normalize_model_credit_multipliers,
    resolve_config_credit, valid_credit_cost,
)
from synodx.policy.config.layered_config_manager import (
    load_effective_config,
    load_public_prior_for_config,
)
from synodx.policy.config.model_selection_config_helper import (
    binding_explicitly_targets_pool,
    resolve_effective_pool_model_controls,
)
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.runtime.discovery.runtime_model_probe import (
    cached_pool_models,
    probe_all_pools,
    read_cached_probe_models,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixCorruptError,
    encode_model_key,
    load_project_capability_matrix,
    load_project_known_quota,
    resolve_project_matrix_path,
    save_synced_project_matrix,
)
from synodx.policy.routing.user_selection_policy import (
    UNKNOWN_FAMILY_SENTINELS,
    evaluate_model_selection_block,
    normalize_pool_preferred_models,
    normalize_pool_usage_weights,
    resolve_effective_family,
)

from synodx.orchestration.projects.project_capability_matrix_helpers import (
    _EVIDENCE_KINDS,
    _EVIDENCE_ORDER,
    _POOL_HINT_FIELDS,
    _catalog_models,
    _executor_map,
    _file_sha,
    _local_executors_status,
    _normalize_row_tiers,
    _read_json,
    _runtime_base,
    fallback_runtime_paths,
    resolve_effective_executor_rows,
    executor_command_ready,
)

from synodx.orchestration.projects import (
    project_capability_matrix_helpers as _project_capability_matrix_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _group_models(scanned_models) -> dict[str, list[dict]]:
    if isinstance(scanned_models, dict):
        return {str(pool).strip(): [_normalize_row_tiers(r, None) for r in rows if isinstance(r, dict)] for pool, rows in scanned_models.items() if isinstance(rows, list) and str(pool).strip()}
    grouped = {}
    for row in scanned_models if isinstance(scanned_models, list) else ():
        pool, model_id = (row.get("pool") or row.get("backend_pool_id") or "", row.get("model_id") or row.get("exact_model_id")) if isinstance(row, dict) else ("", None)
        if isinstance(pool, str) and pool.strip() and isinstance(model_id, str) and model_id.strip():
            norm = _normalize_row_tiers(row, None)
            grouped.setdefault(pool.strip(), []).append({**norm, "pool": pool.strip(), "model_id": model_id.strip()})
    return grouped


def _probe_timestamp(item):
    try:
        return int(datetime.fromisoformat(str(item.get("probed_at") or "").replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _probe_models(project_root, force_probe, fallbacks, disabled, config, stamp):
    probes = probe_all_pools(project_root, force=force_probe, fallback_paths=fallbacks, skip_pools=disabled, effective_config=config)
    models, timestamps = {}, {}
    for pool, item in (probes or {}).items():
        if isinstance(item, dict) and item.get("status") == "ok" and isinstance(item.get("models"), list) and (key := str(pool).strip()):
            models[key], timestamps[key] = list(item["models"]), stamp if force_probe else _probe_timestamp(item)
    return models, timestamps


def _pool_names(config, models_by_pool, executors, evidence):
    names = [name.strip() for field in _POOL_HINT_FIELDS if isinstance(value := config.get(field), dict) for name in value if isinstance(name, str) and name.strip()]
    names.extend(key for group in (models_by_pool, executors) for name in group if (key := name.strip() if isinstance(name, str) else ""))
    names.extend(key for pool, _model, _tier in evidence if (key := pool.strip() if isinstance(pool, str) else ""))
    return list(dict.fromkeys(names))


def _allowed_roles(config, pool):
    table = config.get("pool_allowed_roles")
    return list((table.get(pool) or ()) if isinstance(table, dict) else ())


def _pool_row(name, config, executors, weights, limits, preferred):
    gate, entry, chosen = evaluate_pool_gate(name, config), executors.get(name) or {}, preferred.get(name)
    return {"pool": name, "enabled": bool(gate["allowed"]), "usage_weight": weights.get(name, 1.0), "concurrency_limit": limits.get(name), "preferred_models": [item for item in chosen if isinstance(item, str) and item.strip()] if isinstance(chosen, list) else [], "allowed_roles": _allowed_roles(config, name), "executor_configured": name in executors, "executor_ready": bool(entry.get("ready")), "executor_modes": list(entry.get("modes") or []), "block_reason": None if gate["allowed"] else (gate.get("reason") or "blocked_by_pool_gate")}


def _quota_state(pool, model_id, pool_row, evidence, live_ids, probe_ts, allow_live_probe):
    ev_ts = max((int(ev_row.get("recorded_at") or 0) for (ep, em, name), ev_row in evidence.items() if ep == pool and em == model_id and name in ("verified_readonly_invocation", "verified_isolated_write")), default=0)
    live = model_id in live_ids.get(pool, set())
    live_probed = allow_live_probe or probe_ts.get(pool, 0) > 0
    if pool_row["enabled"] and live_probed and live:
        return False, "live_probe", "live_probe", max(probe_ts.get(pool, 0), ev_ts)
    if any(ep == pool and em == model_id for ep, em, _name in evidence):
        return False, "verified_evidence", "verified_evidence", ev_ts
    if pool_row["enabled"] and live:
        return False, "cached_probe", "cached_probe", 0
    return None, None, ("skipped_disabled_pool" if not pool_row["enabled"] else "unknown_pending_refresh"), 0


def _resolve_family(row) -> tuple[str, str | None]:
    eff, raw_df = resolve_effective_family(row), str(row.get("declared_family") or "").strip()
    return eff, raw_df if raw_df not in UNKNOWN_FAMILY_SENTINELS else None


def _model_selection_block(pool, model_id, config, profile):
    try:
        controls = resolve_effective_pool_model_controls(config).get(pool) or {}
    except ValueError:
        return "pool_model_controls_conflict"
    bindings = config.get("role_model_bindings") if isinstance(config, dict) else None
    explicit = any(binding_explicitly_targets_pool(role, pool, model_id, bindings or {})
                   for role in (bindings or {}) if isinstance(role, str))
    if model_id in (controls.get("denied_models") or ()):
        return "excluded_by_pool_model_denylist"
    allowed = controls.get("allowed_models") or []
    if allowed and model_id not in allowed:
        return "excluded_by_pool_model_allowlist"
    if controls.get("default_auto_call") is False and not explicit:
        return "excluded_by_pool_default_auto_call_disabled"
    return evaluate_model_selection_block(pool, model_id, config, profile, explicit_binding=explicit)


def _model_pricing(pool, model_id, row, config, multipliers, prior):
    row_ver = resolve_item_taxonomy_version(row, None, default=1)
    raw_pt = row["probed_capability_tier"] if "probed_capability_tier" in row else row.get("capability_tier")
    norm_pt = normalize_capability_tier(raw_pt, taxonomy_version=row_ver) if isinstance(raw_pt, str) and raw_pt.strip() else None
    pt = norm_pt if norm_pt in ALL_TIERS else None
    tier = derive_tier(model_id, model_tier_overrides=config.get("model_tier_overrides"), probed_tier=pt, pool=pool, prior=prior, probed_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
    cost, source = resolve_config_credit(multipliers, model_id, tier, pool=pool, prior=prior)
    declared = row.get("cost_source") == "declared" or (
        row.get("cost_source") is None and row.get("quota_known") is True)
    if cost is None and declared and valid_credit_cost(row.get("credit_multiplier")):
        cost, source = float(row["credit_multiplier"]), "declared"
    return pt, tier, cost, source


def inspect_model_alignment(document, view, scanned_models, *, prior):
    """Check the same scoped identities, tiers and prices used in the persisted matrix."""
    config = view["effective"]
    saved = (document or {}).get("models") or {}
    multipliers = _multipliers(config)
    changed, unresolved, seen = {}, {}, set()
    for pool, models in _group_models(scanned_models).items():
        for row in models:
            model = row["model_id"]
            key = encode_model_key(pool, model)
            seen.add(key)
            family, _ = _resolve_family(row)
            _, tier, cost, source = _model_pricing(pool, model, row, config, multipliers, prior)
            expected = dict(origin_family=family, capability_tier=tier, credit_multiplier=cost, cost_source=source)
            if key in saved:
                diff = [k for k, v in expected.items() if saved[key].get(k) != v]
                if diff:
                    changed[key] = diff
            if not _model_selection_block(pool, model, config, row):
                gaps = [k for k, v in expected.items() if v is None or v == "unknown"]
                if saved.get(key, {}).get("block_reason") == "executor_model_mismatch":
                    gaps.append("executor_model_mismatch")
                if gaps:
                    unresolved[key] = gaps
    mismatch = (document or {}).get("config_digest") != view.get("effective_digest")
    missing, extra = sorted(seen - saved.keys()), sorted(saved.keys() - seen)
    return {"aligned": not (mismatch or missing or extra or changed or unresolved),
            "config_changed": mismatch, "missing": missing, "not_observed": extra,
            "changed": changed, "unresolved": unresolved}


def _model_row(pool, row, pool_row, config, executors, evidence, live_ids, multipliers, probe_ts, allow_live_probe, executors_corrupt=False, prior=None):
    model_id = row["model_id"].strip()
    eff_fam, decl_fam = _resolve_family(row)
    pt, tier, cost, source = _model_pricing(pool, model_id, row, config, multipliers, prior)
    tiers = sorted({name for (item_pool, item_model, name) in evidence if item_pool == pool and item_model == model_id})
    kinds = [kind for kind in _EVIDENCE_ORDER if kind in {_EVIDENCE_KINDS.get(name) for name in tiers}]
    configured = executors.get(pool) or {}
    matched = pool_row["executor_configured"] and model_id in configured.get("model_ids", set())
    ready = matched and model_id in configured.get("ready_models", set())
    p_block = _model_selection_block(pool, model_id, config, {**row, "origin_family": eff_fam, "declared_family": decl_fam})
    quota, quota_source, probe_status, verified_at = _quota_state(pool, model_id, pool_row, evidence, live_ids, probe_ts, allow_live_probe)
    block = (pool_row["block_reason"] if not pool_row["enabled"] else "invalid_executor_spec" if executors_corrupt else p_block or (
        ("executor_not_configured" if not pool_row["executor_configured"] else "executor_model_mismatch") if not matched else
        "executor_not_ready" if not ready else "quota_exhausted" if quota is True else None))
    return {"pool": pool, "model_id": model_id, "origin_family": eff_fam, "declared_family": decl_fam, "model_source": str(row.get("model_source") or "official"), "capability_tier": tier, "probed_capability_tier": pt, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION, "eligible_kinds": kinds, "credit_multiplier": cost, "cost_source": source, "allowed_roles": _allowed_roles(config, pool), "executor_matched": matched, "evidence": tiers, "quota_exhausted": quota, "quota_source": quota_source, "quota_verified_at": verified_at, "probe_status": probe_status, "dispatchable": block is None, "block_reason": block, "observed_model_id": obs.strip() if isinstance(obs := row.get("observed_model_id"), str) and obs.strip() else None}


def _multipliers(config):
    try:
        return normalize_model_credit_multipliers(config.get("model_credit_multipliers") or {})
    except ValueError:
        return {}


def _config_view(project_root, effective_config, global_config_path, project_config_path):
    if isinstance(effective_config, dict):
        eff = effective_config.get("effective")
        return (eff, str(effective_config.get("effective_digest") or "")) if isinstance(eff, dict) else (effective_config, hashlib.sha256(json.dumps(effective_config, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest())
    view = load_effective_config(project_root, global_config_path=global_config_path, project_config_path=project_config_path)
    return view["effective"], str(view.get("effective_digest") or "")


def _executor_rows_for(project_root, executors_path, config, use_global_fallbacks, global_config_path, primary_root):
    fallbacks = fallback_runtime_paths("turn-executors.json", global_config_path=global_config_path, primary_root=primary_root, target_root=project_root) if use_global_fallbacks else ()
    gate = lambda pool: bool(evaluate_pool_gate(pool, config)["allowed"])
    return resolve_effective_executor_rows(project_root, executors_path=executors_path, fallback_paths=fallbacks, strict_local=False, fallback_pool_filter=gate)


def _probe_state(root, config, fallbacks, force_probe, allow_live_probe, stamp):
    disabled = {name for name in _pool_names(config, {}, {}, ()) if not evaluate_pool_gate(name, config)["allowed"]}
    if allow_live_probe:
        live, probe_ts = _probe_models(root, force_probe, fallbacks, disabled, config, stamp)
        return live, {}, probe_ts
    live, stale = read_cached_probe_models(root, fallback_paths=fallbacks, skip_pools=disabled, effective_config=config)
    return live, stale, {}


def _persisted_models(document):
    container_ver = document.get("tier_taxonomy_version") if isinstance(document, dict) else None
    rows = [row for row in ((document or {}).get("models") or {}).values() if isinstance(row, dict) and isinstance(row.get("pool"), str) and row["pool"].strip()]
    grouped = {}
    for row in rows:
        norm = _normalize_row_tiers(row, container_ver)
        grouped.setdefault(norm["pool"].strip(), []).append({**norm, "capability_tier": norm["probed_capability_tier"] if "probed_capability_tier" in norm else norm.get("capability_tier")})
    return grouped


def _merge_models(*sources):
    merged = {}
    for source in sources:
        for pool, rows in source.items():
            if not (pool := str(pool).strip()):
                continue
            target = merged.setdefault(pool, {})
            for row in rows:
                if not (isinstance(row, dict) and isinstance(model_id := row.get("model_id"), str) and model_id.strip()):
                    continue
                mid = model_id.strip()
                if isinstance(prev := target.get(mid), dict):
                    obs, pobs = row.get("observed_model_id"), prev.get("observed_model_id")
                    row = {**row, "observed_model_id": pobs.strip()} if not (isinstance(obs, str) and obs.strip()) and isinstance(pobs, str) and pobs.strip() else row
                    fam, df, pfam, pdf = *_resolve_family(row), *_resolve_family(prev)
                    row = {**row, **({"declared_family": pdf} if df is None and pdf is not None else {}), **({"origin_family": pfam} if fam == "unknown" and pfam != "unknown" else {})}
                    row = {**row, "model_source": prev.get("model_source")} if str(row.get("model_source") or "official") == "official" and str(prev.get("model_source") or "official") != "official" else row
                target[mid] = row
    return {pool: list(rows.values()) for pool, rows in merged.items()}


def _ordered_offline_sources(doc, catalog, cached, cur_cache_sha, cur_cat_sha, *, stale=None, cache_ep=None) -> tuple[list[dict], str | None]:
    persisted = _persisted_models(doc)
    sig = next((row["_fact_sig"] for row in ((doc or {}).get("models") or {}).values()
                if isinstance(row, dict) and isinstance(row.get("_fact_sig"), str)
                and row["_fact_sig"].startswith("1:") and row["_fact_sig"].count(":") == 2), None)
    cache_override = cat_override = False
    if sig is not None:
        _, saved_cache, saved_cat = sig.split(":", 2)
        cache_override = not (cur_cache_sha and cur_cache_sha != saved_cache)
        cat_override = not (cur_cat_sha and cur_cat_sha != saved_cat)
    elif isinstance(doc, dict) and (mat_ep := doc.get("probe_cache_epoch")) is not None:
        cache_override = cache_ep is not None and mat_ep == cache_ep and not cur_cat_sha
    keep = sig if cache_override and cat_override else None
    if keep is None:
        persisted = {pool: [{key: val for key, val in row.items() if key != "_fact_sig"} for row in rows] for pool, rows in persisted.items()}
    base = [cached, catalog, persisted] if cache_override and cat_override else [cached, persisted, catalog] if cache_override else [catalog, persisted, cached] if cat_override else [persisted, catalog, cached]
    if stale is None:
        return base, keep
    return ([stale, *base] if cache_override or cat_override else [base[0], stale, *base[1:]]), keep


def load_exhausted_models(project_root) -> set[tuple[str, str]]:
    quota = load_project_known_quota(project_root, include_credit_metadata=True)
    return {(str(p).strip(), str(m).strip()) for (p, m), info in quota.items() if isinstance(info, dict) and info.get("quota_exhausted") is True}


def load_model_metadata_index(project_root, probed: dict | None = None) -> dict[tuple[str, str], dict]:
    doc = _read_json(resolve_project_matrix_path(project_root))
    catalog = _catalog_models(project_root)
    if probed is not None:
        norm_probed = {
            pool: [_normalize_row_tiers(r, None) if isinstance(r, dict) else r for r in rows]
            for pool, rows in probed.items() if isinstance(rows, list)
        }
        sources = [_persisted_models(doc), catalog, norm_probed]
    else:
        cache_ep = cache_doc.get("cached_at_epoch") if isinstance(cache_doc := _read_json(catalog_cache_path(project_root)), dict) else None
        cached = cached_pool_models(project_root)
        cur_cache_sha, cur_cat_sha = _file_sha(catalog_cache_path(project_root)), _file_sha(_runtime_base(project_root) / "discovered-models.json")
        sources, _sig = _ordered_offline_sources(doc, catalog, cached, cur_cache_sha, cur_cat_sha, cache_ep=cache_ep)
    return {(pool, row["model_id"].strip()): row for pool, rows in _merge_models(*sources).items() for row in rows}


def _sync_models_by_pool(root, existing_doc, catalog, live, stale_known, scanned_live, scanned_fallback, live_mode, cache_path):
    cur_cache_sha, cur_cat_sha = _file_sha(cache_path), _file_sha(_runtime_base(root) / "discovered-models.json")
    cache_ep, cached = (cache_doc.get("cached_at_epoch") if isinstance(cache_doc := _read_json(cache_path), dict) else None), cached_pool_models(root)
    offline_sources, keep_sig = _ordered_offline_sources(existing_doc, catalog, cached, cur_cache_sha, cur_cat_sha, stale=stale_known, cache_ep=cache_ep)
    if not live_mode:
        return _merge_models(*offline_sources), keep_sig
    present = {(str(pool).strip(), row["model_id"].strip()) for source in (stale_known, catalog, live, scanned_live, scanned_fallback) for pool, rows in source.items() for row in rows if isinstance(row, dict) and isinstance(row.get("model_id"), str)}
    merged = {pool: [row for row in rows if (pool, str(row.get("model_id") or "").strip()) in present] for pool, rows in _merge_models(scanned_fallback, *offline_sources, live, scanned_live).items()}
    # A successful listing owns membership for this pool only. Keep fallback metadata
    # for matching IDs and independent pools, never resurrect a retired ID by union.
    for pool, rows in {**live, **scanned_live}.items():
        listed = {r["model_id"].strip() for r in rows if isinstance(r, dict) and isinstance(r.get("model_id"), str)}
        merged[pool] = [r for r in merged.get(pool, ()) if r["model_id"].strip() in listed]
    return merged, (f"1:{cur_cache_sha}:{cur_cat_sha}" if (live or scanned_live) else keep_sig)


def sync_project_capability_matrix(project_root, *, effective_config=None, global_config_path=None, project_config_path=None, primary_root=None, executors_path=None,
                                   state_dir=None, matrix_path=None, now_ts=None, force_probe=False, allow_live_probe=True, use_global_fallbacks=True, verify_live_config: bool | None = None,
                                   live_digest_fn=None, scanned_models=None, scanned_probes=None) -> dict:
    """探测、执行器与证据的诚实合成器：原子写出每项目能力-权重矩阵表。"""
    stamp = int(time.time()) if now_ts is None else now_ts
    root = Path(project_root)
    config, digest = _config_view(root, effective_config, global_config_path, project_config_path)
    prior = load_public_prior_for_config(root, config) if config.get("public_prior_path") else None
    fallbacks = fallback_runtime_paths("model-probes.json", global_config_path=global_config_path, primary_root=primary_root, target_root=root) if use_global_fallbacks else ()
    live, stale_known, probe_ts = _probe_state(root, config, fallbacks, force_probe, allow_live_probe, stamp)
    if isinstance(scanned_probes, dict):
        for pool, info in scanned_probes.items():
            if isinstance(info, dict) and info.get("status") == "ok" and (key := str(pool).strip()):
                if (ts := _probe_timestamp(info)) > 0:
                    probe_ts[key] = max(probe_ts.get(key, 0), ts)
    existing_doc = load_project_capability_matrix(root, state_dir=state_dir, matrix_path=matrix_path)
    cache_path = catalog_cache_path(root)
    scanned_live = _group_models([r for r in (scanned_models or ()) if isinstance(r, dict) and r.get("source") == "live_probe"])
    if isinstance(scanned_probes, dict):
        for pool, info in scanned_probes.items():
            if isinstance(info, dict) and info.get("status") == "ok" and info.get("model_count") == 0:
                scanned_live.setdefault(pool, [])
    scanned_fallback = _group_models([r for r in (scanned_models or ()) if isinstance(r, dict) and r.get("source") != "live_probe"])
    models_by_pool, fact_sig = _sync_models_by_pool(root, existing_doc, _catalog_models(root), live, stale_known, scanned_live, scanned_fallback, allow_live_probe or scanned_models is not None, cache_path)
    cached = cached_pool_models(root)
    norm_pref = normalize_pool_preferred_models(config.get("pool_preferred_models") or {})
    resolvable = {p: set(norm_pref.get(p) or ()) | {r["model_id"].strip() for r in cached.get(p, ()) if isinstance(r, dict) and isinstance(r.get("model_id"), str) and r["model_id"].strip()} for p in set(norm_pref) | set(cached)}
    local_status, _ = _local_executors_status(root, executors_path)
    executors = _executor_map([] if local_status == "corrupt" else _executor_rows_for(root, executors_path, config, use_global_fallbacks, global_config_path, primary_root), resolvable)
    evidence = read_valid_evidence(root, now_ts=stamp)
    weights = normalize_pool_usage_weights(config.get("pool_usage_weights") or {})
    limits = {k.strip(): v for k, v in limits_val.items() if isinstance(k, str) and k.strip()} if isinstance((limits_val := config.get("pool_concurrency_limits")), dict) else {}
    multipliers = _multipliers(config)
    pools = {name: _pool_row(name, config, executors, weights, limits, norm_pref) for name in _pool_names(config, models_by_pool, executors, evidence)}
    models = _build_models(models_by_pool, pools, config, executors, evidence, live, scanned_live, multipliers, probe_ts, allow_live_probe, local_status == "corrupt", prior=prior)
    if fact_sig:
        for row in models.values():
            row["_fact_sig"] = fact_sig
    check_live = (effective_config is None) if verify_live_config is None else bool(verify_live_config)
    checker = live_digest_fn if callable(live_digest_fn) else ((lambda: str(load_effective_config(root, global_config_path=global_config_path, project_config_path=project_config_path).get("effective_digest") or "")) if check_live else None)
    epoch_kw = {"probe_cache_epoch": cache_doc.get("cached_at_epoch") if isinstance(cache_doc := _read_json(cache_path), dict) else None} if "probe_cache_epoch" in signature(save_synced_project_matrix).parameters else {}
    return save_synced_project_matrix(root, project_id=str(config.get("project_id") or root.name or "project"), config_digest=digest, pools=pools, models=models, now_ts=stamp,
        state_dir=state_dir, matrix_path=matrix_path, live_digest_fn=checker, **epoch_kw)


def _build_models(models_by_pool, pools, config, executors, evidence, live, scanned_live, multipliers, probe_ts, allow_live_probe, executors_corrupt=False, prior=None):
    live_ids = {pool: {row["model_id"].strip() for row in rows if isinstance(row, dict) and isinstance(row.get("model_id"), str)} for pool, rows in live.items()}
    for pool, rows in scanned_live.items():
        live_ids.setdefault(pool, set()).update(row["model_id"].strip() for row in rows if isinstance(row, dict) and row.get("available") is not False and isinstance(row.get("model_id"), str) and row["model_id"].strip())
    models, seen = {}, set()
    for pool, rows in models_by_pool.items():
        for row in rows:
            model_id = row.get("model_id")
            key = encode_model_key(pool, model_id.strip()) if isinstance(model_id, str) and model_id.strip() else ""
            if key and key not in seen:
                seen.add(key)
                models[key] = _model_row(pool, row, pools[pool], config, executors, evidence, live_ids, multipliers, probe_ts, allow_live_probe, executors_corrupt, prior=prior)
    return models


install_facade_bridge(__name__, (_project_capability_matrix_helpers,))
