"""Extracted submodule ``control_center_discovery`` from ``dashboard_control_center_routes.py``."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.policy.config.layered_config_manager import default_global_config_path
from synodx.policy.config.model_family_generation import annotate_family_generations
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.orchestration.projects.project_capability_matrix import (
    fallback_runtime_paths,
    load_model_metadata_index,
)
from synodx.runtime.discovery.runtime_environment_discovery import inspect_environment_readiness
from synodx.runtime.discovery.runtime_model_probe import _specs_path, probe_all_pools
from synodx.policy.routing.user_selection_policy import (
    UNKNOWN_FAMILY_SENTINELS,
    resolve_effective_family,
)


_POOL_KEYS = ('pool_gates', 'pool_usage_weights', 'pool_preferred_models', 'pool_include_models', 'pool_exclude_models', 'pool_model_controls')


_POOL_PROVENANCE_FIELDS = ('pool_model_controls', 'pool_include_models', 'pool_exclude_models')


_NEW_CONFIG_ERROR_CODES = frozenset({
    'pool_model_controls_conflict', 'pool_model_controls_invalid',
    'cost_tolerance_invalid', 'advisory_paid_cost_cap_invalid',
})


_BANNED_MODELS = frozenset(('git', 'python', 'node', 'npm', 'uv', 'pip', 'ssh', 'local-cli'))


_KEPT = (
    'runtime', 'origin_family', 'declared_family', 'capability_tier',
    'model_source', 'observed_model_id', 'tier_taxonomy_version',
)


def _named(item, keys):
    return next((item[key].strip() for key in keys if isinstance(item.get(key), str) and item[key].strip()), None)


def summarize_discovered_candidates(scan_result: dict | None) -> list[dict]:
    container_ver = scan_result.get('tier_taxonomy_version') if isinstance(scan_result, dict) else None
    payload = scan_result
    if isinstance(payload, dict):
        payload = next((payload[key] for key in ('candidates', 'models', 'profiles') if key in payload), [])
    if isinstance(payload, dict):
        payload = list(payload.values())
    result = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        pool = _named(item, ('pool', 'backend_pool_id', 'account_group_id', 'runtime'))
        if pool is None:
            continue
        item_ver = resolve_item_taxonomy_version(item, container_ver, default=1)
        row = {field: item.get(field) for field in _KEPT}
        raw_ct = item.get('capability_tier')
        if isinstance(raw_ct, str) and raw_ct.strip():
            row['capability_tier'] = normalize_capability_tier(raw_ct, taxonomy_version=item_ver)
        if 'probed_capability_tier' in item:
            raw_pt = item.get('probed_capability_tier')
            row['probed_capability_tier'] = (
                normalize_capability_tier(raw_pt, taxonomy_version=item_ver)
                if isinstance(raw_pt, str) and raw_pt.strip() else raw_pt
            )
        row.update(
            pool=pool,
            model_id=_named(item, ('model_id', 'exact_model_id', 'id')),
            available=bool(item.get('available', True)),
            tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION,
        )
        result.append(row)
    return result


def _pool_entries(readiness, models, config):
    runtime_data = readiness.get('runtimes', []) if isinstance(readiness, dict) else []
    if isinstance(runtime_data, dict):
        runtime_data = [dict(value, pool=value.get('pool', key)) if isinstance(value, dict)
                        else {'pool': key, 'available': bool(value)}
                        for key, value in runtime_data.items()]
    pools = {}
    raw_gates = config.get('pool_gates') if isinstance(config.get('pool_gates'), dict) else {}
    default_open = bool(config.get('default_pool_enabled', True))
    for entry in runtime_data if isinstance(runtime_data, list) else []:
        name = (entry.get('pool') or entry.get('runtime') or entry.get('name')) if isinstance(entry, dict) else None
        if name and str(name) != 'local-cli':
            pools[str(name)] = dict(entry)
    for model in models:
        if model.get('pool') and str(model['pool']) != 'local-cli':
            pools.setdefault(str(model['pool']), {'pool': model['pool']})
    for name in raw_gates:
        if str(name) != 'local-cli':
            pools.setdefault(str(name), {'pool': name})
    for name, entry in pools.items():
        verdict = evaluate_pool_gate(name, config)
        allowed = bool(verdict['allowed'])
        configured = (raw_gates[name].get('enabled', True)
                      if isinstance(raw_gates[name], dict) else bool(raw_gates[name])) \
                     if name in raw_gates else default_open
        entry.update(pool=entry.get('pool') or name, enabled=allowed,
                     configured_enabled=bool(configured), skipped_by_pool_gate=not allowed,
                     gate_reason=verdict.get('reason'))
    return list(pools.values())


def _row(pool, model_id, family, runtime=None, **extra):
    base = {'origin_family': str(family), 'backend_pool_id': str(pool), 'pool': str(pool),
            'runtime': str(runtime or pool), 'model_id': model_id, 'available': True}
    base.update(extra)
    return base


def _read_json(path):
    try:
        return None if path is None else json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None


def _runtime_candidate_paths(project_root, filename, *, extra_paths=()) -> list[Path]:
    root = Path(project_root)
    candidates = [resolve_project_runtime_dir(root) / filename, root / '.synodx' / filename,
                  *(Path(path) for path in extra_paths if path is not None)]
    result, seen = [], set()
    for path in candidates:
        key = path.resolve()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _catalog_paths(project_root):
    return _runtime_candidate_paths(project_root, 'discovered-models.json')


def _executor_rows(project_root, *, fallback_paths=()):
    paths = _runtime_candidate_paths(project_root, 'turn-executors.json', extra_paths=fallback_paths)
    payload = next((item for item in map(_read_json, paths) if item is not None), None)
    rows = payload.get('executors') if isinstance(payload, dict) else payload
    rows = rows if isinstance(rows, list) else []
    return [{'pool': entry['pool'], 'model_id': entry['model_id']} for entry in rows
            if isinstance(entry, dict) and isinstance(entry.get('pool'), str) and entry.get('pool')
            and isinstance(entry.get('model_id'), str) and entry.get('model_id')]


def _configured_rows(config):
    rows, config = [], config if isinstance(config, dict) else {}
    for key in ('pool_include_models', 'pool_exclude_models', 'pool_preferred_models'):
        mapping = config.get(key) if isinstance(config.get(key), dict) else {}
        for pool, models in mapping.items():
            values = models if isinstance(models, list) else [models]
            rows.extend({'pool': str(pool), 'model_id': item.strip()} for item in values
                        if isinstance(item, str) and item.strip())
    return rows


def _discovery_snapshot(project_root, config, candidates_path, fallback_executor_paths=()):
    config = config if isinstance(config, dict) else {}
    payload = _read_json(candidates_path)
    raw = [dict(r, _explicit_cand=True) for r in summarize_discovered_candidates(payload)] if isinstance(payload, (dict, list)) else []
    catalog = next((item for item in map(_read_json, _catalog_paths(project_root)) if item is not None), None)
    raw.extend(summarize_discovered_candidates(catalog) if catalog is not None else [])
    raw.extend(_executor_rows(project_root, fallback_paths=fallback_executor_paths) + _configured_rows(config))
    meta_idx = load_model_metadata_index(project_root)
    names = list(dict.fromkeys(str(name) for key in _POOL_KEYS if isinstance(value := config.get(key), dict) for name in value if str(name) != 'local-cli'))
    profiles, seen, runtimes, seen_rt = [], set(), [], set()
    for item in raw:
        text = item.get('model_id')
        text = text.strip() if isinstance(text, str) else ''
        pool = str(item.get('pool') or item.get('runtime') or '').strip()
        if not text or not pool or text == pool or pool == 'local-cli' or text in _BANNED_MODELS or (pool, text) in seen:
            continue
        seen.add((pool, text))
        persisted = meta_idx.get((pool, text)) or {}
        first, second = (item, persisted) if item.get('_explicit_cand') else (persisted, item)
        obs = _named(first, ('observed_model_id',)) or _named(second, ('observed_model_id',))
        raw_df = _named(first, ('declared_family',)) or _named(second, ('declared_family',))
        clean_df = raw_df if raw_df and raw_df not in UNKNOWN_FAMILY_SENTINELS else None
        eff_fam = resolve_effective_family(first)
        eff_fam = resolve_effective_family(second) if eff_fam == 'unknown' and (_named(first, ('origin_family',)) is None or _named(first, ('origin_family',)) in UNKNOWN_FAMILY_SENTINELS) else eff_fam
        family = eff_fam if eff_fam != 'unknown' else ('unknown' if any(k in src for src in (first, second) for k in ('origin_family', 'declared_family')) else 'configured-pool')
        f_ms, s_ms = first.get('model_source'), second.get('model_source')
        msrc = (f_ms if f_ms and f_ms != 'official' else None) or (s_ms if s_ms and s_ms != 'official' else None) or f_ms or s_ms
        has_ft = 'capability_tier' in first and (not item.get('_explicit_cand') or first.get('capability_tier') is not None)
        first_ver = resolve_item_taxonomy_version(first, None, default=1)
        second_ver = resolve_item_taxonomy_version(second, None, default=1)
        ct = (
            _known_tier(first.get('capability_tier'), taxonomy_version=first_ver)
            if has_ft else (
                _known_tier(first.get('capability_tier'), taxonomy_version=first_ver)
                or _known_tier(second.get('capability_tier'), taxonomy_version=second_ver)
            )
        )
        profiles.append(_row(
            pool, text, family, item.get('runtime') or pool,
            available=bool(item.get('available', True)), capability_tier=ct,
            tier_taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION,
            model_source=msrc, declared_family=clean_df, observed_model_id=obs,
        ))
        if pool not in names:
            names.append(pool)
        runtime = str(item.get('runtime') or pool)
        if runtime not in seen_rt and runtime != 'local-cli':
            seen_rt.add(runtime)
            runtimes.append({'runtime': runtime, 'pool': pool, 'available': True})
    runtimes.extend({'runtime': pool, 'pool': pool, 'available': True} for pool in names if pool not in seen_rt)
    return {
        'schema': 'environment-discovery-snapshot/1',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'dispatchable_profiles': profiles,
        'runtimes': runtimes,
    }


def _mark_gated_models(models, config):
    for model in models:
        pool = str(model.get('pool') or '')
        verdict = evaluate_pool_gate(pool, config)
        if not verdict['allowed']:
            model['available'], model['skipped_by_pool_gate'] = False, True
    return models


def _catalog_index(models):
    index = {}
    for row in models:
        model_id = row.get('model_id') if isinstance(row, dict) else None
        pool = str(row.get('pool') or '') if isinstance(row, dict) else ''
        if pool and isinstance(model_id, str) and model_id.strip():
            index.setdefault((pool, model_id.strip()), row)
    return index


def _known_tier(value, *, taxonomy_version: int = CURRENT_TIER_TAXONOMY_VERSION):
    norm = normalize_capability_tier(value, taxonomy_version=taxonomy_version)
    return norm if norm in ALL_TIERS else None


def _catalog_kept_row(model: dict) -> dict:
    ver = resolve_item_taxonomy_version(model, None, default=1)
    out = dict(model, source='catalog')
    raw_ct = out.get('capability_tier')
    if isinstance(raw_ct, str) and raw_ct.strip():
        out['capability_tier'] = normalize_capability_tier(raw_ct, taxonomy_version=ver)
    out['tier_taxonomy_version'] = CURRENT_TIER_TAXONOMY_VERSION
    return out


def _probe_row(name, raw, text, label, catalog, *, probe_ver=None):
    catalog = catalog if isinstance(catalog, dict) else {}
    obs, df = _named(raw, ('observed_model_id',)) or _named(catalog, ('observed_model_id',)), _named(raw, ('declared_family',)) or _named(catalog, ('declared_family',))
    eff = resolve_effective_family(raw) if resolve_effective_family(raw) != 'unknown' else resolve_effective_family(catalog)
    declared = any(key in source for source in (raw, catalog) for key in ('origin_family', 'declared_family'))
    family = eff if eff != 'unknown' else ('unknown' if declared else 'configured-pool')
    raw_ver = resolve_item_taxonomy_version(raw, probe_ver, default=1)
    cat_ver = resolve_item_taxonomy_version(catalog, None, default=1)
    tier = (
        _known_tier(raw.get('capability_tier'), taxonomy_version=raw_ver)
        or _known_tier(catalog.get('capability_tier'), taxonomy_version=cat_ver)
    )
    return {
        'runtime': name, 'pool': name, 'model_id': text, 'available': True,
        'source': 'live_probe', 'label': label, 'observed_model_id': obs,
        'declared_family': df if df not in UNKNOWN_FAMILY_SENTINELS else None,
        'origin_family': family, 'capability_tier': tier,
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'model_source': raw.get('model_source') or catalog.get('model_source') or 'official',
    }


def _apply_probes(models, probes):
    catalog_index = _catalog_index(models)
    ok, public = {}, {}
    for pool, item in (probes or {}).items():
        name = str(pool or '')
        found = item.get('models') if isinstance(item, dict) and isinstance(item.get('models'), list) else []
        if not isinstance(item, dict) or not name or name == 'local-cli':
            continue
        public[name] = {'status': item.get('status'), 'error': item.get('error'), 'default_model': item.get('default_model'), 'probed_at': item.get('probed_at'), 'duration_ms': item.get('duration_ms'), 'model_count': len(found)}
        if item.get('status') == 'ok':
            ok[name] = (found, item.get('tier_taxonomy_version'))
    kept = [_catalog_kept_row(model) for model in models if str(model.get('pool') or '') not in ok]
    for name, (found, probe_ver) in ok.items():
        seen = set()
        for raw in found:
            text = raw.get('model_id').strip() if isinstance(raw, dict) and isinstance(raw.get('model_id'), str) else ''
            label = raw.get('label') if isinstance(raw, dict) else None
            if not text or text == name or text in _BANNED_MODELS or text in seen:
                continue
            seen.add(text)
            label = label.strip() if isinstance(label, str) and label.strip() else text
            kept.append(_probe_row(name, raw, text, label, catalog_index.get((name, text)), probe_ver=probe_ver))
    return kept, public


def _fallback_probe_paths(global_config_path=None, primary_root=None, target_root=None) -> tuple[Path, ...]:
    global_dir = Path(global_config_path).parent if global_config_path else default_global_config_path().parent
    candidates = [global_dir / 'model-probes.json']
    if primary_root is not None and (target_root is None or Path(primary_root).resolve() != Path(target_root).resolve()):
        candidates.append(_specs_path(primary_root))
    return tuple(path for path in candidates if path.is_file())


def _disabled_scan_pools(config: dict, snapshot: dict) -> set[str]:
    candidates = [name for key in _POOL_KEYS if isinstance(value := config.get(key), dict) for name in value]
    candidates += [item.get('pool') for item in (snapshot.get('runtimes') or ()) if isinstance(item, dict)]
    return {name.strip() for name in candidates if isinstance(name, str) and name.strip() and not evaluate_pool_gate(name.strip(), config)['allowed']}


def _fallback_executor_paths(project_root: Path, fallback_probe_paths) -> tuple[Path, ...]:
    if not fallback_probe_paths:
        return ()
    from_probes = (Path(p).parent / 'turn-executors.json' for p in fallback_probe_paths)
    return tuple(path for path in (
        *from_probes,
        *fallback_runtime_paths('turn-executors.json', target_root=project_root),
    ) if path.is_file())


def run_control_center_scan(project_root: Path, *, effective_config: dict, candidates_path: Path | None = None, scanner=None, force_probe: bool = False, fallback_probe_paths=()) -> dict:
    if callable(scanner):
        return scanner(project_root, effective_config)
    config = effective_config if isinstance(effective_config, dict) else {}
    probe_fallbacks = tuple(fallback_probe_paths or ())
    executor_fallbacks = _fallback_executor_paths(project_root, probe_fallbacks)
    snapshot = _discovery_snapshot(project_root, config, candidates_path, executor_fallbacks)
    disabled = _disabled_scan_pools(config, snapshot)
    probes = probe_all_pools(project_root, force=force_probe, fallback_paths=probe_fallbacks,
                             skip_pools=disabled, effective_config=config)
    models, public = _apply_probes(summarize_discovered_candidates({'models': snapshot['dispatchable_profiles']}), probes)
    models = _mark_gated_models(models, config)
    models = annotate_family_generations(models, group_by_pool=True)
    seen_pools = {str(item.get('pool') or '') for item in snapshot['runtimes'] if isinstance(item, dict)}
    snapshot['runtimes'].extend({'runtime': name, 'pool': name, 'available': True} for name in public if name not in seen_pools)
    pools = _pool_entries({'runtimes': snapshot['runtimes']}, models, config)
    try:
        readiness = inspect_environment_readiness(snapshot)
        readiness = readiness if isinstance(readiness, dict) else {}
    except (OSError, ValueError, TypeError, KeyError):
        readiness = {}
    return {'ok': True, 'scanned_at': datetime.now(timezone.utc).isoformat(), 'project_root': str(project_root), 'pools': pools, 'models': models, 'readiness': readiness, 'probes': public}


_SAFE_PUBLIC_CODE_RE = re.compile(r'^[a-z0-9_.-]+$')


_KNOWN_FILTER_ERROR_CODES = frozenset({
    'invalid_days', 'invalid_since_ts', 'invalid_source_kind', 'invalid_slice_id',
})


_HTTP_ERROR_STATUS = {
    'payload_too_large': 413, 'config_json_invalid': 400, 'config_not_object': 400,
    'invalid_config_schema': 400, 'allowed_import_roots_invalid': 400,
    'allowed_remote_hosts_invalid': 400,
}
