"""Layer 4: 跨项目回退路径与项目级「能力-权重矩阵表」同步器（不依赖 L5/L6）。"""
from __future__ import annotations
import hashlib, json, time
from datetime import datetime
from inspect import signature
from pathlib import Path
from .capability_evidence_catalog_cache import catalog_cache_path
from .capability_evidence_ledger import read_valid_evidence
from .capability_evidence_tiers import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    derive_tier,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .cost_routing_policy import normalize_model_credit_multipliers, resolve_config_credit
from .dispatch_executor_profile import (
    DispatchProfileError, resolve_entry_for_mode, validate_host_hook_isolation,
    validate_mode_overrides, validate_readonly_tool_access, validate_work_approval_mode,
)
from .process_env_policy import merge_process_env, resolve_command_executable
from .layered_config_manager import default_global_config_path, load_effective_config, load_public_prior_for_config
from .mobile_task_executor_render import (
    check_env_policy_conflicts, validate_blocked_env_keys, validate_env_mapping,
)
from .model_selection_config_helper import binding_explicitly_targets_pool, resolve_effective_pool_model_controls
from .paths import resolve_project_runtime_dir
from .pool_gate_policy import evaluate_pool_gate
from .runtime_model_probe import cached_pool_models, probe_all_pools, read_cached_probe_models
from .store_project_capability_matrix import (ProjectCapabilityMatrixCorruptError, encode_model_key, load_project_capability_matrix, load_project_known_quota, resolve_project_matrix_path, save_synced_project_matrix)
from .user_selection_policy import (UNKNOWN_FAMILY_SENTINELS, evaluate_model_selection_block, normalize_pool_preferred_models, normalize_pool_usage_weights, resolve_effective_family)
_EVIDENCE_KINDS = {"observed_catalog": "observe", "verified_readonly_invocation": "readonly", "verified_isolated_write": "write"}
_EVIDENCE_ORDER = ("observe", "readonly", "write")
_POOL_HINT_FIELDS = ("pool_gates", "pool_usage_weights", "pool_concurrency_limits", "pool_preferred_models", "pool_include_models", "pool_exclude_models", "pool_allowed_roles", "pool_model_controls")
def _file_sha(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16] if Path(path).is_file() else ""
    except OSError:
        return ""
def fallback_runtime_paths(filename, *, global_config_path=None, primary_root=None, target_root=None) -> tuple[Path, ...]:
    """全局配置同目录与主项目运行目录的回退文件，仅返回真实存在者并去重。"""
    global_dir = Path(global_config_path).parent if global_config_path else default_global_config_path().parent
    candidates = [global_dir / filename]
    if primary_root is not None and (target_root is None or Path(primary_root).resolve() != Path(target_root).resolve()):
        candidates.extend((resolve_project_runtime_dir(primary_root) / filename, Path(primary_root) / ".synodx" / filename))
    found = [(str(path.resolve()), path) for path in candidates if path.is_file()]
    return tuple(next(path for key, path in found if key == k) for k in dict.fromkeys(key for key, _ in found))
def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
def _runtime_base(project_root) -> Path:
    return resolve_project_runtime_dir(project_root)
def _rows_payload(payload, keys):
    rows = next((payload[key] for key in keys if isinstance(payload.get(key), list)), []) if isinstance(payload, dict) else payload
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
def _executor_pool(row) -> str:
    return str(row.get("pool") or "").strip()
def _executor_argv_head(entry: dict) -> str:
    argv = entry.get("argv_template") or []
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        return argv[0]
    return ""
def _command_ready_in_effective_env(entry: dict, head: str) -> bool:
    try:
        overrides = entry["env"] if "env" in entry else None
        blocked = entry["blocked_env_keys"] if "blocked_env_keys" in entry else ()
        eff_env = merge_process_env(overrides, blocked_env_keys=blocked)
    except (TypeError, ValueError):
        return False
    return resolve_command_executable(head, eff_env, blocked_env_keys=blocked) is not None
def executor_command_ready(entry: dict, check_executable: bool = True) -> bool:
    head = _executor_argv_head(entry)
    if not head or head != head.strip():
        return False
    if not check_executable or entry.get("skip_which_check") is True:
        return True
    return _command_ready_in_effective_env(entry, head)
def _executor_env_policy_ok(item) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        if "env" in item:
            validate_env_mapping(item["env"], case_insensitive=True)
        blocked = ()
        if "blocked_env_keys" in item:
            blocked = validate_blocked_env_keys(item["blocked_env_keys"], case_insensitive=True)
        check_env_policy_conflicts(item.get("env") if "env" in item else None, blocked, case_insensitive=True)
    except ValueError:
        return False
    return True
def _mode_override_specs_ok(item) -> bool:
    overrides = item.get("mode_overrides")
    if "mode_overrides" not in item:
        try:
            validate_host_hook_isolation(item)
            validate_readonly_tool_access(item)
            validate_work_approval_mode(item)
        except DispatchProfileError:
            return False
        return True
    if not isinstance(overrides, dict) or any(not isinstance(value, dict) for value in overrides.values()):
        return False
    for mode in ("ask", "work"):
        view = resolve_entry_for_mode(item, mode)
        if view is None:
            continue
        if not _executor_env_policy_ok(view):
            return False
        try:
            validate_host_hook_isolation(view, mode=mode)
            validate_readonly_tool_access(view)
            validate_work_approval_mode(view)
        except (DispatchProfileError, ValueError):
            return False
    return True
def _valid_executor_spec(item) -> bool:
    if not isinstance(item, dict):
        return False
    pool = item.get("pool")
    argv = item.get("argv_template")
    valid_argv = (
        isinstance(argv, list)
        and bool(argv)
        and all(isinstance(part, str) for part in argv)
        and bool(argv[0].strip())
    )
    valid_pool = isinstance(pool, str) and bool(pool.strip())
    valid_readonly = (
        "declared_readonly" not in item
        or type(item["declared_readonly"]) is bool
    )
    modes = item.get("modes")
    valid_modes = (
        "modes" not in item
        or (
            isinstance(modes, list)
            and bool(modes)
            and all(mode in ("ask", "work") for mode in modes)
        )
    )
    if not (valid_argv and valid_pool and valid_readonly and valid_modes):
        return False
    try:
        validate_mode_overrides(item)
    except DispatchProfileError:
        return False
    return _executor_env_policy_ok(item) and _mode_override_specs_ok(item)
def _read_executor_file(path, *, strict: bool = False) -> list[dict] | None:
    raw = _read_json(path)
    rows = raw.get("executors") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or any(not _valid_executor_spec(item) for item in rows):
        if strict:
            raise ValueError("invalid_executor_spec")
        return None
    return [{**item, "pool": str(item["pool"]).strip()} for item in rows]
def _local_executors_status(project_root, executors_path):
    target = (Path(executors_path) if executors_path is not None else _runtime_base(project_root) / "turn-executors.json")
    if not target.is_file():
        return "missing", None
    rows = _read_executor_file(target, strict=False)
    return ("corrupt", None) if rows is None else ("ok", rows)
def resolve_effective_executor_rows(project_root, *, executors_path=None, fallback_paths=(), enabled_pools=None, strict_local: bool = False, fallback_pool_filter=None) -> list[dict]:
    allowed = None if enabled_pools is None else {str(p).strip() for p in enabled_pools}
    if executors_path is not None:
        rows = _read_executor_file(Path(executors_path), strict=strict_local) if Path(executors_path).is_file() else None
        return [row for row in rows or [] if allowed is None or _executor_pool(row) in allowed]
    local_path = _runtime_base(project_root) / "turn-executors.json"
    keep = lambda pool: (allowed is None or pool in allowed) and (fallback_pool_filter is None or fallback_pool_filter(pool))
    if not local_path.is_file():
        first = next((rows for rows in (_read_executor_file(p, strict=False) for p in fallback_paths) if rows is not None), [])
        return [row for row in first if keep(_executor_pool(row))]
    rows = _read_executor_file(local_path, strict=strict_local) or []
    present = {_executor_pool(row) for row in rows if _executor_pool(row)}
    for candidate in fallback_paths:
        if (extra := _read_executor_file(candidate, strict=False)) is None:
            continue
        new_pools = {p for p in ({_executor_pool(row) for row in extra if _executor_pool(row)} - present) if keep(p)}
        rows.extend(row for row in extra if _executor_pool(row) in new_pools)
        present |= new_pools
    return rows
def _command_modes(row):
    raw = row.get("modes", ("ask", "work"))
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(mode for mode in raw if mode in ("ask", "work")))
def _command_views(row):
    """Mode-resolved command views, or None when the row has no mode_overrides."""
    if not isinstance(row.get("mode_overrides"), dict):
        return None
    views = []
    for mode in _command_modes(row):
        view = resolve_entry_for_mode(row, mode)
        if view is not None:
            views.append(view)
    return tuple(views)
def _row_command_ready(row, check_executable: bool = True) -> bool:
    views = _command_views(row)
    if views is None:
        return executor_command_ready(row, check_executable)
    for view in views:
        if executor_command_ready(view, check_executable):
            return True
    return False
def _addressed_models(entry, pool, named, resolvable_ids):
    argv = entry.get("argv_template") or ()
    slotted = any("{model}" in part for part in argv if isinstance(part, str))
    named_ids = {named} if named else set()
    if slotted:
        return set(resolvable_ids.get(pool, ())) | named_ids
    return named_ids
def _executor_map(rows, resolvable_ids):
    index = {}
    for row in rows:
        pool = row["pool"].strip()
        entry = index.setdefault(pool, {"modes": [], "model_ids": set(), "ready": False, "ready_models": set()})
        entry["modes"] = list(dict.fromkeys([*entry["modes"], *(m.strip() for m in (row.get("modes") if isinstance(row.get("modes"), list) else ()) if isinstance(m, str) and m.strip())]))
        named = row["model_id"].strip() if isinstance(row.get("model_id"), str) else ""
        views = _command_views(row)
        sources = (row,) if views is None else views
        for source in sources:
            cands = _addressed_models(source, pool, named, resolvable_ids)
            entry["model_ids"].update(cands)
            if executor_command_ready(source, True):
                entry["ready"] = True
                entry["ready_models"].update(cands)
    return index
def _normalize_row_tiers(row: dict, container_ver=None) -> dict:
    ver = resolve_item_taxonomy_version(row, container_ver, default=1)
    out = dict(row)
    for field in ("capability_tier", "probed_capability_tier"):
        raw = out.get(field)
        if isinstance(raw, str) and raw.strip():
            out[field] = normalize_capability_tier(raw, taxonomy_version=ver)
    out["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return out
def _catalog_models(project_root):
    payload = _read_json(_runtime_base(project_root) / "discovered-models.json")
    container_ver = payload.get("tier_taxonomy_version") if isinstance(payload, dict) else None
    rows = _rows_payload(payload, ("models", "candidates", "profiles"))
    catalog = {}
    for row in rows:
        pool, model_id = row.get("pool") or row.get("backend_pool_id") or row.get("account_group_id"), row.get("model_id") or row.get("exact_model_id")
        if isinstance(pool, str) and pool.strip() and isinstance(model_id, str) and model_id.strip():
            norm = _normalize_row_tiers(row, container_ver)
            catalog.setdefault(pool.strip(), []).append({**norm, "pool": pool.strip(), "model_id": model_id.strip()})
    return catalog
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
    if pool_row["enabled"] and allow_live_probe and live:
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
def _model_row(pool, row, pool_row, config, executors, evidence, live_ids, multipliers, probe_ts, allow_live_probe, executors_corrupt=False, prior=None):
    model_id = row["model_id"].strip()
    eff_fam, decl_fam = _resolve_family(row)
    row_ver = resolve_item_taxonomy_version(row, None, default=1)
    raw_pt = row["probed_capability_tier"] if "probed_capability_tier" in row else row.get("capability_tier")
    norm_pt = normalize_capability_tier(raw_pt, taxonomy_version=row_ver) if isinstance(raw_pt, str) and raw_pt.strip() else None
    pt = norm_pt if norm_pt in ALL_TIERS else None
    tier = derive_tier(model_id, model_tier_overrides=config.get("model_tier_overrides"), probed_tier=pt, pool=pool, prior=prior, probed_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
    tiers = sorted({name for (item_pool, item_model, name) in evidence if item_pool == pool and item_model == model_id})
    kinds = [kind for kind in _EVIDENCE_ORDER if kind in {_EVIDENCE_KINDS.get(name) for name in tiers}]
    cost, source = resolve_config_credit(multipliers, model_id, tier, pool=pool, prior=prior)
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
    return merged, (f"1:{cur_cache_sha}:{cur_cat_sha}" if (live or scanned_live) else keep_sig)
def sync_project_capability_matrix(project_root, *, effective_config=None, global_config_path=None, project_config_path=None, primary_root=None, executors_path=None,
                                   state_dir=None, matrix_path=None, now_ts=None, force_probe=False, allow_live_probe=True, use_global_fallbacks=True, verify_live_config: bool | None = None,
                                   live_digest_fn=None, scanned_models=None) -> dict:
    """探测、执行器与证据的诚实合成器：原子写出每项目能力-权重矩阵表。"""
    stamp = int(time.time()) if now_ts is None else now_ts
    root = Path(project_root)
    config, digest = _config_view(root, effective_config, global_config_path, project_config_path)
    prior = load_public_prior_for_config(root, config) if config.get("public_prior_path") else None
    fallbacks = fallback_runtime_paths("model-probes.json", global_config_path=global_config_path, primary_root=primary_root, target_root=root) if use_global_fallbacks else ()
    live, stale_known, probe_ts = _probe_state(root, config, fallbacks, force_probe, allow_live_probe, stamp)
    existing_doc = load_project_capability_matrix(root, state_dir=state_dir, matrix_path=matrix_path)
    cache_path = catalog_cache_path(root)
    scanned_live = _group_models([r for r in (scanned_models or ()) if isinstance(r, dict) and r.get("source") == "live_probe"])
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
