"""Generic, config-driven live model probing for backend pools."""

import json
import os
import subprocess
import tempfile
import time
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from datetime import datetime, timezone
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_catalog_cache import (
    NEGATIVE_PROBE_STATUSES, SCHEMA, SCHEMA_V2, _normalize_probe_result,
    _normalize_shard_entry, catalog_cache_path, fallback_allows_global_cache,
    global_catalog_cache_path, is_cacheable_probe_result, load_catalog_cache,
    load_sharded_catalog_cache, save_catalog_cache, save_sharded_catalog_cache,
    spec_digest, specs_digest,
)
from synodx.runtime.evidence.capability_evidence_tiers import resolve_item_taxonomy_version
from synodx.runtime.execution.process_env_policy import (
    check_env_policy_conflicts, lookup_env_value, merge_process_env,
    resolve_command_executable, validate_blocked_env_keys, validate_env_mapping,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.runtime.discovery.runtime_model_probe_io import (
    DEFAULT_CATALOG_TTL_SEC, _CACHE, _LOCK, _PROBE_VAR_RE, _clamp_timeout,
    _default_model, _expand, _models, _parse_pairs, _probe_expansion_blocked,
    _resolve_default_model, _resolve_exe, _strip_ansi, load_probe_specs,
)
from synodx.runtime.discovery import runtime_model_probe_io as _runtime_model_probe_io
from synodx.runtime.facade_bridge import install_facade_bridge


def _expand_probe_command(command, merged, blocked):
    if _probe_expansion_blocked(command, blocked):
        return command
    def replace(match):
        name = match.group('braced') or match.group('plain') or match.group('percent')
        found = lookup_env_value(merged, name)
        return match.group(0) if found is None else found
    expanded = _PROBE_VAR_RE.sub(replace, command)
    if expanded.startswith('~'):
        home_key = 'USERPROFILE' if os.name == 'nt' else 'HOME'
        home = lookup_env_value(merged, home_key)
        if home:
            return home + expanded[1:]
        if home == '':
            return expanded
        return os.path.expanduser(expanded)
    return expanded


def _isolated_probe_exe(argv, merged, blocked):
    command = _expand_probe_command(str(argv[0]), merged, blocked)
    return resolve_command_executable(command, merged, blocked_env_keys=blocked)


def _run_argv(argv, timeout, *, env_overrides=None, blocked_env_keys=()):
    seam = require_replay_seam_or_none("io.probe.model_catalog")
    if seam is not None:
        return seam.intercept_probe_source("command", argv=argv)
    blocked = tuple(blocked_env_keys or ())
    if env_overrides is None and not blocked:
        exe = _resolve_exe(argv[0])
        kwargs = {
            'args': [exe, *argv[1:]], 'shell': False, 'capture_output': True,
            'stdin': subprocess.DEVNULL, 'timeout': timeout,
        } if exe else None
    else:
        merged = merge_process_env(env_overrides, blocked_env_keys=blocked)
        exe = _isolated_probe_exe(argv, merged, blocked)
        kwargs = {
            'args': [exe, *argv[1:]], 'shell': False, 'capture_output': True,
            'stdin': subprocess.DEVNULL, 'timeout': timeout, 'env': merged,
        } if exe else None
    if kwargs is None:
        return None, 'executable_not_found'
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        done = subprocess.run(**kwargs)
    except subprocess.TimeoutExpired:
        return None, 'timeout'
    out = done.stdout.decode('utf-8', errors='replace')
    err = done.stderr.decode('utf-8', errors='replace')
    return _strip_ansi(out + '\n' + err), None


def _probe_blocked_keys(source):
    if 'blocked_env_keys' not in source:
        return ()
    return validate_blocked_env_keys(source['blocked_env_keys'], error_code='invalid_probe_env')


def _read_source(source):
    kind = source.get('kind') if isinstance(source, dict) else None
    if kind == 'command':
        argv = source.get('argv') if isinstance(source.get('argv'), list) else []
        if not argv or not isinstance(argv[0], str) or not argv[0]:
            return None, 'executable_not_found'
        timeout = _clamp_timeout(source.get('timeout_sec', 20))
        if 'env' not in source and 'blocked_env_keys' not in source:
            return _run_argv(argv, timeout)
        blocked = _probe_blocked_keys(source)
        validated = None
        if 'env' in source:
            validated = validate_env_mapping(source['env'], error_code='invalid_probe_env')
        check_env_policy_conflicts(validated, blocked)
        if validated is None:
            return _run_argv(argv, timeout, blocked_env_keys=blocked)
        with tempfile.TemporaryDirectory(prefix='coop-probe-', ignore_cleanup_errors=True) as temp_dir:
            expanded = {key: value.replace('{temp_dir}', temp_dir) for key, value in validated.items()}
            return _run_argv(argv, timeout, env_overrides=expanded, blocked_env_keys=blocked)
    if kind not in ('json_file', 'text_file'):
        raise ValueError('unsupported source')
    seam = require_replay_seam_or_none("io.probe.model_catalog")
    if seam is not None:
        return seam.intercept_probe_source(kind, path=str(source.get('path') or ''))
    raw = Path(_expand(source['path'])).read_text(encoding='utf-8', errors='replace')
    return _strip_ansi(raw), None


def _finish(pool, status, error, models, default, started):
    return {
        'pool': pool, 'status': status, 'error': error, 'models': models,
        'default_model': default,
        'probed_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'duration_ms': int((time.perf_counter() - started) * 1000),
    }


def probe_pool(spec):
    started = time.perf_counter()
    pool = ''
    try:
        pool = str(spec.get('pool') or '').strip() if isinstance(spec, dict) else ''
        if not isinstance(spec, dict):
            raise ValueError('invalid spec')
        text, problem = _read_source(spec.get('source'))
        if problem:
            return _finish(pool, problem, problem, [], None, started)
        models = _models(_parse_pairs(text, spec.get('parse') or {}, spec.get('source') or {}), spec)
        if not models:
            return _finish(pool, 'no_models', None, [], None, started)
        return _finish(pool, 'ok', None, models, _resolve_default_model(spec, text, models), started)
    except subprocess.TimeoutExpired:
        return _finish(pool, 'timeout', 'timeout', [], None, started)
    except Exception as exc:
        return _finish(pool, 'failed', str(exc)[:300], [], None, started)


def _cached(key, ttl_sec=DEFAULT_CATALOG_TTL_SEC, force=False):
    if force:
        return None
    try:
        limit = float(DEFAULT_CATALOG_TTL_SEC) if isinstance(ttl_sec, bool) else float(ttl_sec)
    except (TypeError, ValueError):
        limit = float(DEFAULT_CATALOG_TTL_SEC)
    with _LOCK:
        hit = _CACHE.get(key)
        fresh = hit is not None and limit == limit and time.monotonic() - hit[0] < limit
        return hit[1] if fresh else None


def _probe_context(project_root, ttl_sec=DEFAULT_CATALOG_TTL_SEC, fallback_paths=(), skip_pools=(), effective_config=None):
    norm_root = os.path.normcase(str(Path(project_root).resolve()))
    try:
        ttl = float(DEFAULT_CATALOG_TTL_SEC) if isinstance(ttl_sec, bool) else float(ttl_sec)
    except (TypeError, ValueError):
        ttl = float(DEFAULT_CATALOG_TTL_SEC)
    skipped = {str(p).strip() for p in (skip_pools or ()) if str(p).strip()}
    allow_global = fallback_allows_global_cache(fallback_paths)
    raw_specs = load_probe_specs(project_root, fallback_paths=fallback_paths)
    blocked = set(skipped)
    for spec in raw_specs:
        pool = str(spec.get('pool') or '').strip()
        if (pool and isinstance(effective_config, dict)
                and not evaluate_pool_gate(pool, effective_config)['allowed']):
            blocked.add(pool)
    specs = [s for s in raw_specs
             if (isinstance(s.get('source'), dict)
                 and s['source'].get('kind') in ('json_file', 'text_file'))
             or str(s.get('pool') or '').strip() not in blocked]
    return (norm_root, specs_digest(specs), tuple(sorted(blocked)), allow_global), specs, ttl, blocked, allow_global


def _retry_empty_command_pools(specs, results):
    by_pool = {str(spec.get('pool') or '').strip(): spec
               for spec in specs if isinstance(spec, dict)}
    retried = dict(results)
    for pool, item in results.items():
        spec = by_pool.get(pool)
        source = spec.get('source') if isinstance(spec, dict) else None
        if (isinstance(item, dict) and item.get('status') == 'no_models'
                and isinstance(source, dict) and source.get('kind') == 'command'):
            retried[pool] = probe_pool(spec)
    return retried


def _valid_epoch(value) -> bool:
    return (not isinstance(value, bool)
            and isinstance(value, (int, float))
            and value == value)


def _payload_ages(payload, specs, now_epoch):
    if not isinstance(payload, dict):
        return None
    if payload.get('schema') == SCHEMA_V2 and isinstance(payload.get('pools'), dict):
        age_list = []
        for spec in specs:
            pool = str(spec.get('pool') or '').strip()
            entry = payload['pools'].get(pool)
            if (not isinstance(entry, dict)
                    or entry.get('spec_sha256') != spec_digest(spec)
                    or not is_cacheable_probe_result(entry.get('result'))):
                return None
            cached_at = entry.get('cached_at_epoch')
            if not _valid_epoch(cached_at):
                return None
            age_list.append(now_epoch - float(cached_at))
        return age_list
    if payload.get('schema') != SCHEMA or payload.get('specs_sha256') != specs_digest(specs):
        return None
    results_map = payload.get('results')
    if not isinstance(results_map, dict) or any(
        not is_cacheable_probe_result(results_map.get(str(s.get('pool') or '').strip()))
        for s in specs if str(s.get('pool') or '').strip()
    ):
        return None
    cached_at = payload.get('cached_at_epoch')
    if not _valid_epoch(cached_at):
        return None
    return [now_epoch - float(cached_at)]


def _persisted_cache_age_sec(project_root, specs, ttl_sec: float, *, allow_global: bool = True) -> float:
    now_epoch = time.time()
    runtime_dir = resolve_project_runtime_dir(project_root)
    candidates = [catalog_cache_path(project_root)]
    has_local_specs = (
        (runtime_dir / 'model-probes.json').is_file()
        or (runtime_dir / 'discovered-models.json').is_file()
    )
    if allow_global and not has_local_specs:
        candidates.append(global_catalog_cache_path())
    for path in candidates:
        try:
            payload = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            continue
        ages = _payload_ages(payload, specs, now_epoch)
        if ages is not None and ages and max(ages) < ttl_sec:
            return max(0.0, max(ages))
    return 0.0


def _load_stale_missing_pools(project_root, specs, missing, *, allow_global: bool = True) -> dict:
    missing_pools = {str(s.get('pool') or '').strip() for s in missing} - {''}
    if not missing_pools:
        return {}
    stale_all = load_sharded_catalog_cache(
        project_root, specs=specs, ttl_sec=float('inf'), allow_global=allow_global)
    return {pool: stale_all[pool] for pool in missing_pools if pool in stale_all}


def probe_all_pools_cache_first(
    project_root, *, force=False, ttl_sec=DEFAULT_CATALOG_TTL_SEC,
    fallback_paths=(), skip_pools=(), effective_config=None,
    allow_live_probe=True, allow_stale_fallback=False,
) -> tuple[dict, str]:
    """Resolve pool models cache-first, returning `(results, origin)`."""
    key, specs, ttl, _skipped, allow_global = _probe_context(
        project_root, ttl_sec, fallback_paths, skip_pools, effective_config)
    cached = _cached(key, ttl, force)
    if cached is not None:
        return cached, 'memory_cache'
    results = {} if force else load_sharded_catalog_cache(
        project_root, specs=specs, ttl_sec=ttl, allow_global=True)
    reused_shards = bool(results)
    missing = [spec for spec in specs
               if str(spec.get('pool') or '').strip() not in results]
    if missing and not allow_live_probe:
        if allow_stale_fallback:
            stale_hits = _load_stale_missing_pools(
                project_root, specs, missing, allow_global=True)
            if stale_hits:
                return {**results, **stale_hits}, 'stale_cache'
        origin = 'partial_cache_no_live_probe' if results else 'cache_miss_no_live_probe'
        return results, origin
    if missing:
        with ContextPropagatingPool(max_workers=6) as pool:
            probed = {item['pool']: item for item in pool.map(probe_pool, missing)}
        fresh = _retry_empty_command_pools(missing, probed)
        results = {**results, **fresh}
        saved = save_catalog_cache(project_root, specs=specs, results=fresh, allow_global=allow_global)
        age_sec = 0.0
        origin = 'live_partial_probe' if reused_shards else 'live_probe'
    else:
        saved = True
        age_sec = _persisted_cache_age_sec(
            project_root, specs, ttl, allow_global=True) if results else 0.0
        origin = 'live_probe' if (force and not specs) else 'disk_cache'
    all_positive = all(
        is_cacheable_probe_result(results.get(str(s.get('pool') or '').strip()))
        for s in specs if str(s.get('pool') or '').strip()
    )
    if (not missing or not reused_shards) and saved and all_positive:
        with _LOCK:
            _CACHE[key] = (time.monotonic() - age_sec, results)
    elif not all_positive:
        with _LOCK:
            _CACHE.pop(key, None)
    return results, origin


def probe_all_pools(project_root, *, force=False, ttl_sec=DEFAULT_CATALOG_TTL_SEC, fallback_paths=(), skip_pools=(), effective_config=None):
    return probe_all_pools_cache_first(
        project_root, force=force, ttl_sec=ttl_sec, fallback_paths=fallback_paths,
        skip_pools=skip_pools, effective_config=effective_config,
        allow_live_probe=True, allow_stale_fallback=False)[0]


def read_cached_probe_models(project_root, *, ttl_sec=300, fallback_paths=(), skip_pools=(), effective_config=None):
    key, specs, ttl, skipped, _allow_global = _probe_context(
        project_root, ttl_sec, fallback_paths, skip_pools, effective_config)
    fresh_results = _cached(key, ttl, False)
    if fresh_results is None:
        fresh_results = load_catalog_cache(
            project_root, specs=specs, ttl_sec=ttl, allow_global=True)
    if fresh_results is None:
        stale = cached_pool_models(project_root)
        return {}, {pool: rows for pool, rows in stale.items()
                    if pool not in skipped and (not isinstance(effective_config, dict)
                    or evaluate_pool_gate(pool, effective_config)['allowed'])}
    fresh_live = {}
    for pool, item in fresh_results.items():
        key = str(pool).strip()
        if key and key not in skipped and isinstance(item, dict) and item.get('status') == 'ok' and isinstance(item.get('models'), list):
            normalized = _normalize_probe_result(
                item, resolve_item_taxonomy_version(item, None, default=1))
            fresh_live[key] = list(normalized['models'])
    return fresh_live, {}


def cached_pool_models(project_root) -> dict[str, list[dict]]:
    """Read already-cached probe models without launching any subprocess."""
    try:
        payload = json.loads(catalog_cache_path(project_root).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        payload = None
    if not isinstance(payload, dict):
        return {}
    file_top_ver = payload.get('tier_taxonomy_version')
    out = {}
    if payload.get('schema') == SCHEMA_V2 and isinstance(payload.get('pools'), dict):
        for pool, entry in payload['pools'].items():
            key = str(pool).strip()
            if not key or not isinstance(entry, dict):
                continue
            normalized = _normalize_shard_entry(entry, file_top_ver)
            item = normalized.get('result')
            if isinstance(item, dict) and item.get('status') == 'ok' and isinstance(item.get('models'), list):
                out[key] = list(item['models'])
        return out
    items = payload.get('results') if isinstance(payload.get('results'), dict) else {}
    for pool, item in items.items():
        key = str(pool).strip()
        if not key or not isinstance(item, dict):
            continue
        shard_ver = resolve_item_taxonomy_version(item, file_top_ver, default=1)
        normalized = _normalize_probe_result(item, shard_ver)
        if normalized.get('status') == 'ok' and isinstance(normalized.get('models'), list):
            out[key] = list(normalized['models'])
    return out


install_facade_bridge(__name__, (_runtime_model_probe_io,))
