import inspect
import json
import re
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from .dashboard_mobile_routes import (
    AuthDenied, authorize_config, authorize_read, is_direct_loopback_request,
    is_tunnel_active, publish_cursor, resolve_actor,
)
from .dashboard_snapshot_service import (
    _extract_effective_pricing_table, build_cost_quota_observability,
)
from .dashboard_viewer_redaction import (
    is_viewer_role,
    redact_analytics_for_viewer,
    redact_cost_report_for_viewer,
    redact_summary_for_viewer,
)
from .device_pairing_policy import DevicePairingError, default_device_ledger_path
from .dispatch_analytics import (
    FILTER_SOURCE_KINDS,
    build_execution_cost_report,
    load_dispatch_telemetry,
    resolve_local_pricing_context,
    resolve_telemetry_project_id,
    summarize_dispatch_analytics,
)
from .store_project_capability_matrix import (
    ProjectCapabilityMatrixError, clear_project_model_cooldown,
    load_project_active_cooldowns, load_project_capability_matrix,
)
from .capability_evidence_tiers import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .cost_quota_policy import CostQuotaPolicyError
from .layered_config_manager import (
    GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, LayeredConfigError,
    _scope_body, default_global_config_path, load_effective_config,
    load_public_prior_for_config,
)
from .model_family_generation import annotate_family_generations
from .model_selection_config_helper import resolve_effective_pool_model_controls
from .mobile_quick_connect import build_quick_connect_bundle, detect_local_connect_urls
from .onboarded_project_registry import list_registered_projects
from .paths import resolve_project_runtime_dir
from .pool_gate_policy import evaluate_pool_gate
from .project_capability_matrix import (
    fallback_runtime_paths, load_model_metadata_index, sync_project_capability_matrix,
)
from .project_external_onboarder import (
    ExternalOnboardingError, import_remote_project, inspect_allowed_project, onboard_external_project,
)
from .runtime_environment_discovery import inspect_environment_readiness
from .runtime_model_probe import _specs_path, probe_all_pools
from .store_cost_quota_ledger import load_cost_quota_policy_file
from .trace_lane_registry import build_verified_dispatch_slice_map
from .user_selection_policy import UNKNOWN_FAMILY_SENTINELS, resolve_effective_family
from .voice_input_intake import detect_local_stt_backends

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

def _projects(state):
    return list_registered_projects(registry_path=state['registry_path'], primary_root=state['root'])

def _send_error(handler, status, code):
    handler._json(status, {'ok': False, 'error': code})


def _send_config_error(handler, status, code):
    if code in _NEW_CONFIG_ERROR_CODES:
        handler._json(status, {'ok': False, 'code': code, 'error': code})
        return
    _send_error(handler, status, code)


# Public error codes are opaque tokens. Raw ``str(exc)`` may embed absolute
# project paths (OSError / PermissionError / LayeredConfigError) and must never
# reach a client, especially a viewer.
_SAFE_PUBLIC_CODE_RE = re.compile(r'^[a-z0-9_.-]+$')
_KNOWN_FILTER_ERROR_CODES = frozenset({
    'invalid_days', 'invalid_since_ts', 'invalid_source_kind', 'invalid_slice_id',
})


def _safe_analytics_error_code(exc, default_code: str) -> str:
    """Map an exception to a stable public code without leaking path text."""
    code = getattr(exc, 'code', None)
    if isinstance(code, str) and _SAFE_PUBLIC_CODE_RE.fullmatch(code.strip()):
        return code.strip()
    if isinstance(exc, ValueError):
        text = str(exc).strip()
        if text in _KNOWN_FILTER_ERROR_CODES:
            return text
    return default_code


def _safe_config_error_code(exc) -> str:
    """Public config route codes are opaque tokens; never echo raw OSError text."""
    code = getattr(exc, 'code', None)
    if isinstance(code, str) and _SAFE_PUBLIC_CODE_RE.fullmatch(code.strip()):
        return code.strip()
    if isinstance(exc, OSError):
        return 'config_io_error'
    text = str(exc).strip()
    return text if _SAFE_PUBLIC_CODE_RE.fullmatch(text) else 'bad_request'


_HTTP_ERROR_STATUS = {
    'payload_too_large': 413, 'config_json_invalid': 400, 'config_not_object': 400,
    'invalid_config_schema': 400, 'allowed_import_roots_invalid': 400,
    'allowed_remote_hosts_invalid': 400,
}


def _http_error(exc, default: int = 400) -> tuple[int, str]:
    code = getattr(exc, 'code', None) or str(exc) or 'bad_request'
    status = getattr(exc, 'status_code', None) or getattr(exc, 'status', None)
    if status is None:
        status = _HTTP_ERROR_STATUS.get(code, default)
    return int(status), code


def _route_state(handler):
    server = handler.server
    state = getattr(server, 'state', None)
    return state if state is not None else server.coop_state


def _require_owner(handler):
    if not authorize_config(handler):
        return None
    try:
        actor = resolve_actor(handler, 'owner')
    except AuthDenied as error:
        _send_error(handler, getattr(error, 'status', 403), 'owner_required')
        return None
    except DevicePairingError as error:
        code = 'owner_required' if error.code == 'insufficient_device_role' else error.code
        _send_error(handler, error.status_code, code)
        return None
    if not isinstance(actor, dict) or actor.get('role') != 'owner':
        _send_error(handler, 403, 'owner_required')
        return None
    return actor


def _global_import_policy(handler):
    state = _route_state(handler)
    cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
    raw_path = cfg.get('global_config_path') or state.get('global_config_path')
    path = Path(raw_path) if raw_path is not None else default_global_config_path()
    raw = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise LayeredConfigError('config_json_invalid') from None
    if not isinstance(raw, dict):
        raise LayeredConfigError('config_not_object')
    if raw.get('schema') not in (None, GLOBAL_USER_CONFIG_SCHEMA):
        raise LayeredConfigError('invalid_config_schema')
    roots = raw.get('allowed_import_roots', [])
    hosts = raw.get('allowed_remote_hosts', [])
    if (not isinstance(roots, list) or any(
            not isinstance(item, str) or not item.strip() or not Path(item).is_absolute()
            for item in roots)):
        raise LayeredConfigError('allowed_import_roots_invalid')
    if not isinstance(hosts, list) or any(not isinstance(item, str) or not item.strip() for item in hosts):
        raise LayeredConfigError('allowed_remote_hosts_invalid')
    return roots, [item.strip().lower() for item in hosts]

def _cache_bucket(state, root, cfg_view):
    key = (str(Path(root).resolve()), str(cfg_view.get('effective_digest') or ''))
    return state.setdefault('discovery_scan_cache', {}), key

def _active_cooldowns_list(root) -> list[dict]:
    try:
        document = load_project_capability_matrix(root) or {}
        active = load_project_active_cooldowns(root, document=document)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return []
    return sorted(active.values(), key=lambda row: (str(row.get('pool') or ''), str(row.get('model_id') or '')))


def _query_first(query, key, default=None):
    raw = (query or {}).get(key, default)
    return raw[0] if isinstance(raw, (list, tuple)) and raw else raw


def _optional_nonnegative_int(raw, code) -> int | None:
    if raw is None or raw == '' or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(code) from None
    if value < 0:
        raise ValueError(code)
    return value


def _parse_days_query(query) -> int:
    """Parse days/window_days aliases with fail-closed conflict detection."""
    source = query if isinstance(query, Mapping) else {}
    selected = None
    for key in ('days', 'window_days'):
        if key not in source:
            continue
        raw = source[key]
        values = raw if isinstance(raw, (list, tuple)) else (raw,)
        parsed = None
        for item in values:
            if item is None:
                continue
            if isinstance(item, bool):
                raise ValueError('invalid_days')
            if isinstance(item, str):
                text = item.strip()
                if not text:
                    continue
                try:
                    value = int(text)
                except (TypeError, ValueError):
                    raise ValueError('invalid_days') from None
            elif isinstance(item, int):
                value = item
            else:
                raise ValueError('invalid_days')
            if not 1 <= value <= 365:
                raise ValueError('invalid_days')
            if parsed is not None and parsed != value:
                raise ValueError('invalid_days')
            parsed = value
        if parsed is None:
            continue
        if selected is not None and selected != parsed:
            raise ValueError('invalid_days')
        selected = parsed
    return 30 if selected is None else selected


def _parse_analytics_filters(query) -> dict:
    """Strictly parse shared read filters; invalid values raise ValueError."""
    days = _parse_days_query(query)
    since_ts = _optional_nonnegative_int(
        _query_first(query, 'since_ts'), 'invalid_since_ts')
    raw_slice = _query_first(query, 'slice_id')
    slice_id = str(raw_slice).strip() if raw_slice is not None else None
    source_kind = str(_query_first(query, 'source_kind', 'all') or 'all').strip()
    if source_kind not in FILTER_SOURCE_KINDS:
        raise ValueError('invalid_source_kind')
    return {
        'days': days, 'since_ts': since_ts,
        'slice_id': slice_id or None, 'source_kind': source_kind,
    }


def _record_matches_filter(record, filters) -> bool:
    if not isinstance(record, dict):
        return False
    if filters['since_ts'] is not None:
        try:
            if int(record.get('ts', 0)) < filters['since_ts']:
                return False
        except (TypeError, ValueError):
            return False
    if filters['slice_id'] is not None and record.get('slice_id') != filters['slice_id']:
        return False
    if (filters['source_kind'] != 'all'
            and (record.get('source_kind') or 'cli_dispatch') != filters['source_kind']):
        return False
    return True


def _write_filtered_telemetry(root, path, filters) -> None:
    try:
        records, _corrupt_lines = load_dispatch_telemetry(
            root, window_days=None,
            include_watched_exec=(filters.get('source_kind') == 'watched_exec'))
    except (OSError, ValueError):
        records = []
    with path.open('w', encoding='utf-8') as handle:
        for record in records:
            if _record_matches_filter(record, filters):
                handle.write(json.dumps(record, separators=(',', ':'),
                                        ensure_ascii=False) + '\n')


def _build_filtered(root, builder, filters, native_params) -> dict:
    """Pass filters natively when supported, else pre-filter a temp telemetry file."""
    params = inspect.signature(builder).parameters
    kwargs = dict(native_params)
    if 'strict_public_prior' in params:
        kwargs['strict_public_prior'] = False
    for key in ('since_ts', 'slice_id', 'source_kind'):
        if key in params:
            kwargs[key] = filters[key]
    if all(key in params for key in ('since_ts', 'slice_id', 'source_kind')):
        return builder(root, **kwargs)
    temp_dir = tempfile.TemporaryDirectory(prefix='coop-analytics-filter-')
    try:
        telemetry_path = Path(temp_dir.name) / 'dispatch-telemetry.jsonl'
        _write_filtered_telemetry(root, telemetry_path, filters)
        kwargs['telemetry_path'] = telemetry_path
        if 'window_days' in params and filters['since_ts'] is not None:
            kwargs['window_days'] = None
        return builder(root, **kwargs)
    finally:
        temp_dir.cleanup()


def _read_actor_role(handler) -> str:
    state = _route_state(handler)
    try:
        direct = is_direct_loopback_request(handler) and not is_tunnel_active(handler)
    except (AttributeError, KeyError, TypeError):
        direct = (not hasattr(handler, 'headers')
                  and not state.get('enable_device_pairing'))
    try:
        if direct and not state.get('enable_device_pairing'):
            return 'owner'
        actor = resolve_actor(handler, 'viewer')
        role = actor.get('role') if isinstance(actor, dict) else None
        return str(role or 'viewer').strip().lower()
    except Exception:
        return 'viewer'


def _layer_has_pool_control(layer, pool) -> bool:
    return any(pool in layer.get(field) for field in _POOL_PROVENANCE_FIELDS
               if isinstance(layer.get(field), Mapping))


def _summary_pool_control_provenance(cfg_view, cfg, effective, effective_controls, scan) -> dict:
    g_path = cfg_view.get('global_path') or cfg.get('global_config_path')
    p_path = cfg_view.get('project_path') or cfg.get('project_config_path')
    global_layer = _scope_body(Path(g_path), GLOBAL_USER_CONFIG_SCHEMA) if g_path else {}
    project_layer = _scope_body(Path(p_path), PROJECT_COOP_CONFIG_SCHEMA) if p_path else {}
    pools = set(effective_controls)
    for layer in (global_layer, project_layer, effective):
        for field in _POOL_PROVENANCE_FIELDS:
            value = layer.get(field)
            if isinstance(value, Mapping):
                pools.update(value)
    for item in scan.get('pools') or ():
        if isinstance(item, dict) and item.get('pool'):
            pools.add(str(item['pool']))
    result = {}
    for pool in sorted(pools):
        in_global = _layer_has_pool_control(global_layer, pool)
        in_project = _layer_has_pool_control(project_layer, pool)
        if in_global and in_project:
            result[pool] = 'global+project'
        elif in_global:
            result[pool] = 'global'
        elif in_project:
            result[pool] = 'project'
        else:
            result[pool] = 'default'
    return result


def _summary_body(handler, state, cfg_view, scan, root=None, cfg=None):
    effective = cfg_view['effective']
    discovery = {key: scan.get(key) for key in ('pools', 'models', 'scanned_at')}
    if 'probes' in scan:
        discovery['probes'] = scan['probes']
    target_root = state.get('root') if root is None else root
    cooldowns = _active_cooldowns_list(target_root)
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        effective_pool_model_controls = resolve_effective_pool_model_controls(effective)
    except ValueError as exc:
        raise LayeredConfigError(str(exc)) from None
    pool_model_controls_provenance = _summary_pool_control_provenance(
        cfg_view, cfg, effective, effective_pool_model_controls, scan)
    observability = build_cost_quota_observability(
        Path(target_root),
        global_config_path=cfg.get('global_config_path'),
        project_config_path=cfg.get('project_config_path'),
        effective_config=effective)
    return {'schema': 'unified-control-center-summary/1', 'project_id': effective['project_id'],
            'projects': _projects(state), 'effective_config': effective,
            'provenance': cfg_view['provenance'], 'project_sha256': cfg_view.get('project_sha256'),
            'global_sha256': cfg_view.get('global_sha256'), 'discovery': discovery,
            'effective_pool_model_controls': effective_pool_model_controls,
            'pool_model_controls_provenance': pool_model_controls_provenance,
            'active_cooldowns': cooldowns,
            'quick_connect_urls': detect_local_connect_urls(handler.server.server_port),
            'voice_capabilities': detect_local_stt_backends(),
            'cost_summary': observability['cost_summary'],
            'pool_quotas': observability['pool_quotas'],
            'roster_drift_alerts': observability['roster_drift_alerts'],
            'token_summary': observability['token_summary'],
            'public_prior': observability['public_prior']}

def get_control_center_summary(handler, _query, selector):
    if not authorize_read(handler):
        return
    state = handler.server.state
    try:
        root, _entry, cfg, _opts = handler._resolve_target(selector)
        cfg_view = load_effective_config(root, **cfg)
        bucket, key = _cache_bucket(state, root, cfg_view)
        scan = bucket.get(key)
        if scan is None:
            fallbacks = _fallback_probe_paths(cfg.get('global_config_path'), state.get('root'), root)
            extra = {'fallback_probe_paths': fallbacks} if fallbacks else {}
            scan = run_control_center_scan(root, effective_config=cfg_view['effective'],
                                           candidates_path=state.get('candidates_path'), force_probe=False,
                                           **extra)
            bucket[key] = scan
        body = _summary_body(handler, state, cfg_view, scan, root=root, cfg=cfg)
        if is_viewer_role(_read_actor_role(handler)):
            body = redact_summary_for_viewer(body)
        handler._json(200, body)
    except (LayeredConfigError, OSError, ValueError) as exc:
        _send_config_error(handler, 400, _safe_config_error_code(exc))


def _handle_config_route(handler, path) -> bool:
    if path not in ('/api/v1/config/preview', '/api/v1/config/apply'):
        return False
    if not authorize_config(handler):
        return True
    try:
        body = handler._body()
        handler._json(200, handler._dispatch(path, body))
    except (ValueError, OSError) as error:
        code = _safe_config_error_code(error)
        status = getattr(error, 'status_code', None) or (
            409 if code in ('config_cas_conflict', 'effective_config_drifted') else 400)
        if code in _NEW_CONFIG_ERROR_CODES:
            handler._json(status, {'ok': False, 'code': code, 'error': code})
        else:
            handler._json(status, {'error': code})
    except Exception as error:
        handler._json(500, {'error': f'internal_error:{type(error).__name__}'})
    return True


def _canonical_project_id(root, entry, cfg_view) -> str:
    resolved = resolve_telemetry_project_id(root, config_view=cfg_view)
    resolved = resolved.strip() if isinstance(resolved, str) else ''
    entry_id = ''
    if isinstance(entry, dict) and isinstance(entry.get('project_id'), str):
        entry_id = entry['project_id'].strip()
    effective = cfg_view.get('effective') if isinstance(cfg_view, dict) else None
    effective_id = ''
    if isinstance(effective, dict) and isinstance(effective.get('project_id'), str):
        effective_id = effective['project_id'].strip()
    root_name = Path(root).name
    if resolved and resolved != root_name:
        return resolved
    if effective_id:
        return effective_id
    if entry_id:
        return entry_id
    return resolved or root_name


def _observability_for_filters(root, cfg, cfg_view, filters, *,
                               project_id: str | None = None,
                               dispatch_slice_map=None) -> dict:
    return build_cost_quota_observability(
        Path(root), window_days=filters['days'], since_ts=filters['since_ts'],
        slice_id=filters['slice_id'], source_kind=filters['source_kind'],
        global_config_path=cfg.get('global_config_path'),
        project_config_path=cfg.get('project_config_path'),
        effective_config=cfg_view['effective'],
        strict_telemetry=True, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map)


_ANALYTICS_TOKEN_KEYS = (
    'input_tokens', 'cached_input_tokens', 'output_tokens',
    'reasoning_tokens', 'total_tokens',
)
_ALIGNED_COST_SUMMARY_KEYS = (
    'known_cost_usd', 'known_count', 'total_count', 'cost_coverage_ratio',
    'usage_source', 'cost_source', 'priced_count', 'free_tier_count',
    'total_tokens_unsplit_count', 'unknown_count', 'known_credit_units',
    'credit_known_count', 'zero_credit_count',
)


def _analytics_pricing_and_slice_context(
    root, effective, project_id, *,
    global_config_path=None, project_config_path=None,
):
    """Load isolated pricing table, public prior, dispatch map, and prior fallback flag."""
    config = effective if isinstance(effective, dict) else {}
    global_dir = Path(global_config_path).parent if global_config_path is not None else None
    try:
        policy_file = load_cost_quota_policy_file(Path(root), global_dir=global_dir)
    except (OSError, ValueError):
        policy_file = None
    pricing_ctx = resolve_local_pricing_context(
        Path(root),
        effective=config,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
        policy_file=policy_file,
    )
    pricing_table = pricing_ctx['pricing_table']
    allow_prior_fallback = pricing_ctx['allow_prior_fallback']
    try:
        prior = load_public_prior_for_config(Path(root), config)
    except (CostQuotaPolicyError, LayeredConfigError, OSError, ValueError):
        prior = None
    public_prior = prior if isinstance(prior, dict) else None
    pid = project_id.strip() if isinstance(project_id, str) else ''
    dispatch_slice_map = (
        build_verified_dispatch_slice_map(Path(root), pid) if pid else {})
    return pricing_table, public_prior, dispatch_slice_map, allow_prior_fallback


def _valid_nonnegative_count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _valid_slice_summary_for_tokens(slice_summary) -> bool:
    if not isinstance(slice_summary, dict):
        return False
    token_totals = slice_summary.get('token_totals')
    breakdown = slice_summary.get('cost_breakdown')
    if not isinstance(token_totals, dict) or not isinstance(breakdown, dict):
        return False
    return _valid_nonnegative_count(breakdown.get('total_count')) is not None


def _empty_mapped_token_summary(total_count: int) -> dict:
    return {
        'tokens': {key: None for key in _ANALYTICS_TOKEN_KEYS},
        'known_count': 0,
        'token_covered_count': 0,
        'total_count': total_count,
        'token_coverage_ratio': None,
        'usage_source': 'unknown',
    }


def _mapped_slice_token_summary(slice_summary):
    """Build token_summary from the same single-read slice summary as costs."""
    breakdown = slice_summary.get('cost_breakdown')
    breakdown = breakdown if isinstance(breakdown, dict) else {}
    total_count = _valid_nonnegative_count(breakdown.get('total_count'))
    if total_count is None or total_count == 0:
        return _empty_mapped_token_summary(0)
    token_totals = slice_summary.get('token_totals')
    token_totals = token_totals if isinstance(token_totals, dict) else {}
    tokens = {
        key: _valid_nonnegative_count(token_totals.get(key))
        for key in _ANALYTICS_TOKEN_KEYS}
    total_calls = _valid_nonnegative_count(token_totals.get('total_calls'))
    known_count = _valid_nonnegative_count(
        token_totals.get('token_covered_calls'))
    if (total_calls is None or total_calls != total_count
            or known_count is None or known_count > total_count):
        summary = _empty_mapped_token_summary(total_count)
        summary['tokens'] = tokens
        return summary
    return {
        'tokens': tokens,
        'known_count': known_count,
        'token_covered_count': known_count,
        'total_count': total_count,
        'token_coverage_ratio': round(known_count / total_count, 4),
        'usage_source': 'runtime_reported' if known_count > 0 else 'unknown',
    }


def _align_analytics_cost_and_tokens(
        payload, root, filters, project_id, dispatch_slice_map, observability):
    del root, filters, project_id, dispatch_slice_map
    slice_summary = payload.get('slice_task_summary')
    breakdown = None
    if isinstance(slice_summary, dict):
        candidate = slice_summary.get('cost_breakdown')
        if (isinstance(candidate, dict)
                and _valid_nonnegative_count(candidate.get('total_count')) is not None):
            breakdown = candidate
    if breakdown is not None:
        base_summary = payload.get('cost_summary')
        aligned_summary = dict(base_summary) if isinstance(base_summary, dict) else {}
        for key in _ALIGNED_COST_SUMMARY_KEYS:
            aligned_summary[key] = breakdown.get(key)
        payload['cost_summary'] = aligned_summary
    else:
        breakdown = observability.get('cost_breakdown')
    payload['cost_breakdown'] = breakdown
    token_summary = observability.get('token_summary')
    if _valid_slice_summary_for_tokens(slice_summary):
        token_summary = _mapped_slice_token_summary(slice_summary)
    payload['token_summary'] = token_summary


def get_control_center_analytics(handler, query, selector):
    if not authorize_read(handler):
        return
    try:
        filters = _parse_analytics_filters(query)
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    try:
        root, entry, cfg, _opts = handler._resolve_target(selector)
        cfg_view = load_effective_config(root, **cfg)
    except OSError:
        _send_error(handler, 500, 'config_read_failed')
        return
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
        return
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    project_id = _canonical_project_id(root, entry, cfg_view)
    try:
        ctx = _analytics_pricing_and_slice_context(
            root, cfg_view.get('effective'), project_id,
            global_config_path=cfg.get('global_config_path'),
            project_config_path=cfg.get('project_config_path'))
        if len(ctx) == 4:
            pricing_table, public_prior, dispatch_slice_map, allow_prior_fallback = ctx
        else:
            pricing_table, public_prior, dispatch_slice_map = ctx
            allow_prior_fallback = True
        payload = _build_filtered(
            root, summarize_dispatch_analytics, filters,
            {'window_days': filters['days'],
             'project_id': project_id,
             'pricing_table': pricing_table,
             'public_prior': public_prior,
             'allow_prior_fallback': allow_prior_fallback,
             'global_config_path': cfg.get('global_config_path'),
             'project_config_path': cfg.get('project_config_path'),
             'dispatch_slice_map': dispatch_slice_map})
        if filters['since_ts'] is not None:
            payload['window_days'] = filters['days']
        observability = _observability_for_filters(
            root, cfg, cfg_view, filters, project_id=project_id,
            dispatch_slice_map=dispatch_slice_map)
        payload.update(
            active_cooldowns=_active_cooldowns_list(root),
            project_id=project_id,
            cost_summary=observability['cost_summary'],
            pool_quotas=observability['pool_quotas'],
            roster_drift_alerts=observability['roster_drift_alerts'],
            source_kind=filters['source_kind'], slice_id=filters['slice_id'],
            since_ts=filters['since_ts'],
            cost_breakdown=observability.get('cost_breakdown'),
            token_summary=observability.get('token_summary'),
            public_prior=observability['public_prior'])
        _align_analytics_cost_and_tokens(
            payload, root, filters, project_id, dispatch_slice_map, observability)
        if is_viewer_role(_read_actor_role(handler)):
            payload = redact_analytics_for_viewer(payload)
        handler._json(200, payload)
    except OSError:
        _send_error(handler, 500, 'telemetry_read_failed')
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))


def _degraded_cost_report(filters) -> dict:
    """Fail-closed cost report skeleton when the prior reader raises."""
    return {
        'schema': 'execution-cost-report/1', 'generated_at': None,
        'since_ts': filters['since_ts'], 'slice_id': filters['slice_id'],
        'window_days': filters['days'], 'record_count': 0,
        'config': {'public_prior_loaded': False,
                   'public_prior_status': 'load_error', 'enabled_pools': []},
        'cost_summary': {}, 'strata': {}, 'audit_verdicts': {},
        'runtime_failures': {}, 'audit_rejections': 0, 'by_seat': [],
    }


def _viewer_report_counts(report: dict, observability: dict, *, degraded: bool):
    """Three-branch exact (cost_counts, token_counts) selector for viewer redaction."""
    if degraded:
        return (0, 0), (0, 0)
    cs = report.get('cost_summary') if isinstance(report.get('cost_summary'), dict) else {}
    obs_cost = observability.get('cost_summary') if isinstance(observability.get('cost_summary'), dict) else {}
    obs_tok = observability.get('token_summary') if isinstance(observability.get('token_summary'), dict) else {}
    cost_known = _valid_nonnegative_count(cs.get('known_count'))
    cost_total = _valid_nonnegative_count(cs.get('total_count'))
    tok_covered = _valid_nonnegative_count(cs.get('token_covered_count'))
    total_calls = _valid_nonnegative_count(cs.get('total_calls'))
    cost_counts = (cost_known, cost_total) if (cost_known is not None and cost_total is not None) else None
    token_counts = (tok_covered, total_calls) if (tok_covered is not None and total_calls is not None) else None
    if total_calls is not None and total_calls > 0:
        if cost_counts is None:
            ok = _valid_nonnegative_count(obs_cost.get('known_count'))
            ot = _valid_nonnegative_count(obs_cost.get('total_count'))
            if ok is not None and ot == total_calls:
                cost_counts = (ok, ot)
        if token_counts is None:
            tk = _valid_nonnegative_count(obs_tok.get('known_count'))
            tt = _valid_nonnegative_count(obs_tok.get('total_count'))
            if tk is not None and tt == total_calls:
                token_counts = (tk, tt)
    return cost_counts, token_counts


def get_control_center_cost_report(handler, query, selector):
    """Read-only stratified cost report with unified filters and role redaction."""
    if not authorize_read(handler):
        return
    try:
        filters = _parse_analytics_filters(query)
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    try:
        root, entry, cfg, _opts = handler._resolve_target(selector)
        cfg_view = load_effective_config(root, **cfg)
    except OSError:
        _send_error(handler, 500, 'config_read_failed')
        return
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
        return
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))
        return
    project_id = _canonical_project_id(root, entry, cfg_view)
    try:
        pid = project_id.strip() if isinstance(project_id, str) else ''
        dispatch_slice_map = (
            build_verified_dispatch_slice_map(Path(root), pid) if pid else {})
        native = {
            'window_days': filters['days'],
            'global_config_path': cfg.get('global_config_path'),
            'project_config_path': cfg.get('project_config_path'),
            'project_id': project_id,
            'dispatch_slice_map': dispatch_slice_map,
        }
        degraded = False
        try:
            report = _build_filtered(
                root, build_execution_cost_report, filters, native)
        except CostQuotaPolicyError:
            # Only a genuine public-prior load failure degrades to a skeleton;
            # telemetry/config read failures must surface as real errors.
            report = _degraded_cost_report(filters)
            degraded = True
        observability = _observability_for_filters(
            root, cfg, cfg_view, filters, project_id=project_id,
            dispatch_slice_map=dispatch_slice_map)
        report.update(
            project_id=project_id,
            source_kind=filters['source_kind'],
            public_prior=observability['public_prior'])
        if is_viewer_role(_read_actor_role(handler)):
            cost_counts, token_counts = _viewer_report_counts(
                report, observability, degraded=degraded)
            report = redact_cost_report_for_viewer(
                report,
                cost_counts=cost_counts,
                token_counts=token_counts)
        handler._json(200, report)
    except OSError:
        _send_error(handler, 500, 'telemetry_read_failed')
    except LayeredConfigError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'config_read_failed'))
    except ValueError as exc:
        _send_error(handler, 400, _safe_analytics_error_code(exc, 'invalid_request'))


def post_clear_cooldown(handler):
    if not authorize_config(handler):
        return
    try:
        body = handler._body()
    except ValueError as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)
        return
    if not isinstance(body, dict):
        body = {}
    pool, model = body.get('pool'), body.get('model')
    if not (isinstance(pool, str) and pool.strip() and isinstance(model, str) and model.strip()):
        _send_error(handler, 400, 'invalid_pool_or_model')
        return
    pool, model = pool.strip(), model.strip()
    try:
        root, _entry, cfg, _opts = handler._resolve_target(body.get('project_id'))
    except (LayeredConfigError, OSError, ValueError) as exc:
        _send_error(handler, 400, str(exc))
        return
    try:
        result = clear_project_model_cooldown(root, pool, model)
    except (ProjectCapabilityMatrixError, OSError, ValueError) as exc:
        _send_error(handler, 400, getattr(exc, 'code', None) or str(exc))
        return
    publish_cursor(handler, 'model_cooldown_cleared',
                   {'pool': pool, 'model': model, 'cleared': result['cleared']})
    handler._json(200, {'ok': True, 'cleared': result['cleared'], 'pool': pool, 'model': model,
                        'active_cooldowns': _active_cooldowns_list(root)})

def _resync_superseded_matrix(root, state, cfg, target_view, scan_digest, kw) -> dict:
    resync_error = None
    try:
        sync_project_capability_matrix(root, effective_config=target_view, global_config_path=cfg.get('global_config_path'), project_config_path=cfg.get('project_config_path'), primary_root=state.get('root'), allow_live_probe=False, **kw)
    except Exception as exc:
        resync_error = getattr(exc, "code", str(exc))
    result = {"status": "stale_scan_superseded", "config_digest": target_view.get("effective_digest"),
              "project_sha256": target_view.get("project_sha256"), "global_sha256": target_view.get("global_sha256"),
              "scan_config_digest": scan_digest, "resync_status": "failed" if resync_error is not None else "synced"}
    if resync_error is not None:
        result["resync_error"] = resync_error
    return result

def _sync_scan_matrix(root, state, cfg, cfg_view, result, latest_view=None):
    if latest_view is None:
        latest_view = load_effective_config(root, **cfg)
    params = inspect.signature(sync_project_capability_matrix).parameters
    kw = {"verify_live_config": True} if "verify_live_config" in params else {}
    if "live_digest_fn" in params:
        kw["live_digest_fn"] = lambda: str(load_effective_config(root, **cfg).get("effective_digest") or "")
    scan_digest, latest_digest = cfg_view.get("effective_digest"), latest_view.get("effective_digest")
    if latest_digest != scan_digest:
        result["matrix_sync"] = _resync_superseded_matrix(root, state, cfg, latest_view, scan_digest, kw)
        return
    bucket, key = _cache_bucket(state, root, cfg_view)
    bucket[key] = result
    kw.update({"scanned_models": result.get("models")} if "scanned_models" in params else {})
    try:
        doc = sync_project_capability_matrix(root, effective_config=cfg_view, global_config_path=cfg.get('global_config_path'), project_config_path=cfg.get('project_config_path'), primary_root=state.get('root'), allow_live_probe=False, **kw)
    except Exception as sync_err:
        if getattr(sync_err, "code", "") == "stale_config_digest":
            bucket.pop(key, None)
            newest = load_effective_config(root, **cfg)
            result["matrix_sync"] = _resync_superseded_matrix(root, state, cfg, newest, scan_digest, kw)
        else:
            result["matrix_sync"] = {"status": "failed", "error": getattr(sync_err, "code", str(sync_err)), "config_digest": scan_digest, "project_sha256": cfg_view.get("project_sha256"), "global_sha256": cfg_view.get("global_sha256")}
        return
    result["matrix_sync"] = {"status": "synced", "updated_at": doc.get("updated_at"), "config_digest": doc.get("config_digest"), "project_sha256": cfg_view.get("project_sha256"), "global_sha256": cfg_view.get("global_sha256")}

def post_discover_scan(handler):
    if not authorize_config(handler):
        return
    state = handler.server.state
    try:
        body = handler._body()
        root, _entry, cfg, _opts = handler._resolve_target(body.get('project_id'))
        cfg_view = load_effective_config(root, **cfg)
        fallbacks = _fallback_probe_paths(cfg.get('global_config_path'), state.get('root'), root)
        extra = {'fallback_probe_paths': fallbacks} if fallbacks else {}
        result = run_control_center_scan(root, effective_config=cfg_view['effective'],
                                         candidates_path=state.get('candidates_path'),
                                         scanner=state.get('discovery_scanner'), force_probe=True,
                                         **extra)
        latest_view = load_effective_config(root, **cfg)
        _sync_scan_matrix(root, state, cfg, cfg_view, result, latest_view)
        publish_cursor(handler, 'discovery_scan_completed', {'model_count': len(result['models'])})
        handler._json(200, result)
    except (LayeredConfigError, OSError, ValueError) as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)

_INSPECT_403 = frozenset({'import_root_not_allowed', 'reparse_point_rejected'})
_INSPECT_409 = frozenset({'runtime_dir_ownership_conflict'})
_INSPECT_KNOWN = _INSPECT_403 | _INSPECT_409 | frozenset({'invalid_target_root'})
_IMPORT_403 = frozenset({
    'remote_host_not_allowed', 'remote_scheme_not_allowed', 'url_credentials_rejected',
    'url_invalid', 'option_injection_rejected', 'import_root_not_allowed',
    'remote_private_ip_blocked', 'remote_dns_rebinding_blocked', 'remote_dns_failed',
    'reparse_point_rejected',
})
_IMPORT_409 = frozenset({
    'import_dest_already_exists', 'runtime_dir_ownership_conflict', 'already_onboarded',
})
_IMPORT_OTHER = frozenset({
    'invalid_target_root', 'invalid_dest_name', 'remote_clone_failed', 'remote_clone_timeout',
    'invalid_onboarding_mode', 'non_git_zero_intrusion_unsupported',
})


def post_onboard_project(handler):
    if _require_owner(handler) is None:
        return
    state = _route_state(handler)
    try:
        body = handler._body()
    except ValueError as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)
        return
    target = body.get('target_root')
    if not isinstance(target, str) or not target.strip() or not Path(target).is_dir():
        _send_error(handler, 400, 'invalid_target_root')
        return
    mode = body.get('mode', 'observe')
    if mode not in ('observe', 'active'):
        _send_error(handler, 400, 'invalid_mode')
        return
    if mode == 'active':
        _send_error(handler, 403, 'initial_onboard_must_be_observe')
        return
    try:
        result = onboard_external_project(
            Path(target), mode='observe', dashboard_port=handler.server.server_port,
            registry_path=state.get('registry_path'))
        projects = _projects(state)
        publish_cursor(handler, 'project_onboarded', {'project_id': result['project_id']})
        handler._json(200, {'ok': True, 'onboard': result, 'projects': projects})
    except (ExternalOnboardingError, OSError, ValueError) as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)


def post_inspect_project(handler):
    if _require_owner(handler) is None:
        return
    state = _route_state(handler)
    try:
        body = handler._body()
    except ValueError as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)
        return
    target = body.get('target_root')
    if not isinstance(target, str) or not target.strip():
        _send_error(handler, 400, 'invalid_target_root')
        return
    try:
        roots, _hosts = _global_import_policy(handler)
        snapshot = inspect_allowed_project(
            Path(target.strip()), allowed_import_roots=roots,
            registry_path=state.get('registry_path'))
    except LayeredConfigError as exc:
        _send_error(handler, 400, getattr(exc, 'code', 'bad_request'))
        return
    except ExternalOnboardingError as exc:
        code = getattr(exc, 'code', 'inspect_failed')
        safe = code if code in _INSPECT_KNOWN else 'inspect_failed'
        status = 403 if code in _INSPECT_403 else 409 if code in _INSPECT_409 else 400
        _send_error(handler, status, safe)
        return
    except (ValueError, OSError):
        _send_error(handler, 500, 'inspect_failed')
        return
    if snapshot.get('ownership_conflict'):
        handler._json(409, {
            'ok': False, 'error': 'runtime_dir_ownership_conflict', 'inspection': snapshot,
        })
        return
    payload = {'ok': True, 'inspection': snapshot}
    payload.update(snapshot)
    handler._json(200, payload)


def _import_error_response(code) -> tuple[int, str]:
    if code in _IMPORT_403:
        return 403, code
    if code in _IMPORT_409:
        return 409, code
    if code in _IMPORT_OTHER:
        return 400, code
    return 400, 'remote_import_failed'


def post_import_remote_project(handler):
    if _require_owner(handler) is None:
        return
    state = _route_state(handler)
    try:
        body = handler._body()
    except ValueError as exc:
        status, code = _http_error(exc)
        _send_error(handler, status, code)
        return
    repo_url, dest_parent = body.get('repo_url'), body.get('dest_parent')
    dest_name = body.get('dest_name')
    if not isinstance(repo_url, str) or not repo_url.strip():
        _send_error(handler, 400, 'repo_url_required')
        return
    if not isinstance(dest_parent, str) or not dest_parent.strip():
        _send_error(handler, 400, 'dest_parent_required')
        return
    if dest_name is not None and not isinstance(dest_name, str):
        _send_error(handler, 400, 'invalid_dest_name')
        return
    try:
        roots, hosts = _global_import_policy(handler)
        result = import_remote_project(
            repo_url.strip(), dest_parent=Path(dest_parent.strip()), dest_name=dest_name,
            allowed_import_roots=roots, allowed_remote_hosts=hosts,
            registry_path=state.get('registry_path'))
    except LayeredConfigError as exc:
        _send_error(handler, 400, getattr(exc, 'code', 'bad_request'))
        return
    except ExternalOnboardingError as exc:
        status, code = _import_error_response(getattr(exc, 'code', None))
        _send_error(handler, status, code)
        return
    except (ValueError, OSError):
        _send_error(handler, 502, 'remote_import_failed')
        return
    projects = _projects(state)
    payload = {'ok': True, 'import': result, 'projects': projects}
    payload.update({key: value for key, value in result.items()
                    if key not in ('ok', 'import', 'projects')})
    publish_cursor(handler, 'project_onboarded', {'project_id': result.get('project_id')})
    handler._json(200, payload)


def post_quick_connect(handler):
    try:
        resolve_actor(handler, 'owner')
        body = handler._body()
    except (AuthDenied, DevicePairingError, ValueError) as err:
        handler._drain_unread_body()
        status, code = _http_error(err)
        _send_error(handler, status, code)
        return
    try:
        state = _route_state(handler)
        ledger = state.get('device_ledger_path') or default_device_ledger_path(state['root'])
        bundle = build_quick_connect_bundle(ledger, endpoint_url=body.get('endpoint_url'),
                                            port=handler.server.server_port,
                                            role=body.get('role', 'owner'),
                                            ttl_sec=int(body.get('ttl_sec', 60)),
                                            include_ansi=False, include_svg=True)
        handler._json(200, bundle)
    except (DevicePairingError, ValueError, TypeError, OSError) as exc:
        _send_error(handler, 400, str(exc))


def handle_control_center_get(handler, path, query, selector) -> bool:
    if path == '/api/v1/control-center/summary':
        get_control_center_summary(handler, query, selector)
        return True
    if path in ('/api/v1/control-center/analytics', '/api/v1/analytics'):
        get_control_center_analytics(handler, query, selector)
        return True
    if path == '/api/v1/control-center/cost-report':
        get_control_center_cost_report(handler, query, selector)
        return True
    return False


def handle_control_center_post(handler, path) -> bool:
    if _handle_config_route(handler, path):
        return True
    routes = {'/api/v1/discover/scan': post_discover_scan,
              '/api/v1/projects/onboard': post_onboard_project,
              '/api/v1/projects/inspect': post_inspect_project,
              '/api/v1/projects/import-remote': post_import_remote_project,
              '/api/v1/control-center/quick-connect': post_quick_connect,
              '/api/v1/control-center/cooldown/clear': post_clear_cooldown}
    action = routes.get(path)
    if action is None:
        return False
    action(handler)
    return True
