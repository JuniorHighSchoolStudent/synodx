"""Persistent sharded catalog cache for runtime model probes.

Schema v2 stores one shard per pool with its own single-spec digest and
timestamp so changing or skipping one pool never invalidates healthy peers.
Legacy v1 whole-catalog payloads remain readable and migrate on next save.
"""

import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.runtime.io_primitives import (
    acquire_file_lock as _acquire_file_lock,
    release_file_lock as _release_file_lock,
)
from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir, write_json

SCHEMA = 'model-probes-cache/1'
SCHEMA_V2 = 'catalog-probe-cache/2'
NEGATIVE_PROBE_STATUSES = frozenset({
    'timeout', 'failed', 'executable_not_found', 'no_models',
})


def is_cacheable_probe_result(result) -> bool:
    """Only positive ('ok') probe payloads may be persisted or reused as catalog shards."""
    if not isinstance(result, dict):
        return False
    if 'status' in result:
        status = result.get('status')
        if not isinstance(status, str):
            return False
        norm = status.strip().lower()
        return norm == 'ok' and norm not in NEGATIVE_PROBE_STATUSES
    return result.get('ok') is not False

_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}


@contextlib.contextmanager
def _cache_file_lock(path: Path):
    """进程内 RLock + ``<cache>.lock`` 跨进程排他锁，仅用标准库保持 Layer 1 边界。"""
    target = Path(path)
    key = os.path.normcase(str(target.resolve()))
    with _LOCKS_GUARD:
        proc_lock = _PROCESS_LOCKS.setdefault(key, threading.RLock())
    with proc_lock:
        lock_path = target.with_name(target.name + '.lock')
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, 'a+b') as handle:
            _acquire_file_lock(handle)
            try:
                yield
            finally:
                _release_file_lock(handle)


def catalog_cache_path(project_root) -> Path:
    return resolve_project_runtime_dir(project_root) / 'model-probes-cache.json'


def global_catalog_cache_path(home_dir=None) -> Path:
    root = Path(home_dir) if home_dir is not None else Path.home()
    return root / '.synodx' / 'model-probes-cache.json'


def fallback_allows_global_cache(fallback_paths, home_dir=None) -> bool:
    if not fallback_paths:
        return True
    root = Path(home_dir) if home_dir is not None else Path.home()
    expected = os.path.normcase(str((root / '.synodx' / 'model-probes.json').resolve()))
    for raw in fallback_paths:
        if not raw:
            continue
        expanded = os.path.expandvars(os.path.expanduser(str(raw)))
        if os.path.normcase(str(Path(expanded).resolve())) == expected:
            return True
    return False


def _use_global_cache(project_root, *, allow_global: bool = True) -> bool:
    if not allow_global or resolve_git_common_dir(project_root) is None:
        return False
    base = resolve_project_runtime_dir(project_root)
    return (not (base / 'model-probes.json').is_file()
            and not (base / 'discovered-models.json').is_file())


def specs_digest(specs) -> str:
    payload = json.dumps(list(specs), sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def spec_digest(spec) -> str:
    payload = json.dumps(spec, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _spec_pool(spec) -> str:
    return str(spec.get('pool') or '').strip() if isinstance(spec, dict) else ''


def _valid_ts(value) -> bool:
    return (not isinstance(value, bool)
            and isinstance(value, (int, float))
            and value == value)


def _read_payload(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _normalize_model_entry(model: dict, default_ver: int) -> dict:
    model_ver = resolve_item_taxonomy_version(model, default_ver, default=1)
    out = dict(model)
    has_tier = False
    for field in ('capability_tier', 'probed_capability_tier'):
        raw = out.get(field)
        if isinstance(raw, str) and raw.strip():
            out[field] = normalize_capability_tier(raw, taxonomy_version=model_ver)
            has_tier = True
    if has_tier or 'tier_taxonomy_version' in out:
        out['tier_taxonomy_version'] = CURRENT_TIER_TAXONOMY_VERSION
    return out


def _normalize_probe_result(result: dict, shard_ver: int) -> dict:
    result_ver = resolve_item_taxonomy_version(result, shard_ver, default=1)
    models = result.get('models')
    if not isinstance(models, list):
        return dict(result)
    normalized = [
        _normalize_model_entry(item, result_ver) if isinstance(item, dict) else item
        for item in models
    ]
    return {**result, 'models': normalized}


def _normalize_shard_entry(shard: dict, file_top_ver=None) -> dict:
    shard_ver = resolve_item_taxonomy_version(shard, file_top_ver, default=1)
    out = dict(shard)
    result = out.get('result')
    if isinstance(result, dict):
        out['result'] = _normalize_probe_result(result, shard_ver)
    out['tier_taxonomy_version'] = CURRENT_TIER_TAXONOMY_VERSION
    return out


def _v2_entries(payload, specs, ttl_sec: float, current: float) -> dict:
    pools = payload.get('pools')
    if not isinstance(pools, dict):
        return {}
    file_top_ver = payload.get('tier_taxonomy_version')
    entries = {}
    for spec in specs:
        pool = _spec_pool(spec)
        entry = pools.get(pool) if pool else None
        if not isinstance(entry, dict):
            continue
        digest = spec_digest(spec)
        cached_at = entry.get('cached_at_epoch')
        result = entry.get('result')
        if (entry.get('spec_sha256') != digest or not _valid_ts(cached_at)
                or not is_cacheable_probe_result(result)
                or current - cached_at >= ttl_sec):
            continue
        normalized = _normalize_shard_entry(entry, file_top_ver)
        entries[pool] = {
            'spec_sha256': digest,
            'cached_at_epoch': cached_at,
            'result': normalized['result'],
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        }
    return entries


def _v1_entries(payload, specs, ttl_sec: float, current: float) -> dict:
    results = payload.get('results')
    cached_at = payload.get('cached_at_epoch')
    if (payload.get('specs_sha256') != specs_digest(specs)
            or not isinstance(results, dict) or not _valid_ts(cached_at)
            or current - cached_at >= ttl_sec):
        return {}
    file_top_ver = payload.get('tier_taxonomy_version')
    digests = {_spec_pool(spec): spec_digest(spec) for spec in specs if _spec_pool(spec)}
    entries = {}
    for pool, result in results.items():
        key = str(pool).strip()
        if key in digests and is_cacheable_probe_result(result):
            shard = {'spec_sha256': digests[key], 'cached_at_epoch': cached_at,
                     'result': result}
            entries[key] = _normalize_shard_entry(shard, file_top_ver)
    return entries


def _file_entries(path: Path, specs, ttl_sec: float, current: float) -> dict:
    payload = _read_payload(path)
    if payload is None:
        return {}
    if payload.get('schema') == SCHEMA_V2:
        return _v2_entries(payload, specs, ttl_sec, current)
    if payload.get('schema') == SCHEMA:
        return _v1_entries(payload, specs, ttl_sec, current)
    return {}


def _merged_entries(project_root, specs, ttl_sec: float, current: float, *,
                    allow_global: bool = True) -> dict:
    entries = _file_entries(catalog_cache_path(project_root), specs, ttl_sec, current)
    if _use_global_cache(project_root, allow_global=allow_global):
        for pool, entry in _file_entries(
                global_catalog_cache_path(), specs, ttl_sec, current).items():
            entries.setdefault(pool, entry)
    return entries


def load_sharded_catalog_cache(project_root, *, specs, ttl_sec: float,
                               now: float | None = None, allow_global: bool = True):
    """Return fresh per-pool probe results, preferring local shards over global."""
    current = time.time() if now is None else now
    entries = _merged_entries(project_root, specs, ttl_sec, current, allow_global=allow_global)
    return {pool: entry['result'] for pool, entry in entries.items()}


def _empty_specs_cache_valid(payload, specs, ttl_sec: float, current: float) -> bool:
    if payload is None:
        return False
    schema = payload.get('schema')
    if schema == SCHEMA_V2:
        return isinstance(payload.get('pools'), dict)
    if schema != SCHEMA:
        return False
    cached_at = payload.get('cached_at_epoch')
    return (payload.get('specs_sha256') == specs_digest(specs)
            and isinstance(payload.get('results'), dict)
            and _valid_ts(cached_at) and current - cached_at < ttl_sec)


def load_catalog_cache(project_root, *, specs, ttl_sec: float,
                       now: float | None = None, allow_global: bool = True):
    """Return cached probe results, or ``None`` when unusable or expired."""
    current = time.time() if now is None else now
    pools = [_spec_pool(spec) for spec in specs if _spec_pool(spec)]
    if not pools:
        payload = _read_payload(catalog_cache_path(project_root))
        if not _empty_specs_cache_valid(payload, specs, ttl_sec, current):
            return None
        return {}
    entries = _merged_entries(project_root, specs, ttl_sec, current, allow_global=allow_global)
    if any(pool not in entries for pool in pools):
        return None
    return {pool: entries[pool]['result'] for pool in pools}


def _existing_pools(payload, specs) -> dict:
    if not isinstance(payload, dict):
        return {}
    file_top_ver = payload.get('tier_taxonomy_version')
    pools, merged = payload.get('pools'), {}
    if payload.get('schema') == SCHEMA_V2 and isinstance(pools, dict):
        for pool, entry in pools.items():
            if (isinstance(pool, str) and pool.strip() and isinstance(entry, dict)
                    and is_cacheable_probe_result(entry.get('result'))):
                merged[pool.strip()] = _normalize_shard_entry(entry, file_top_ver)
        return merged
    if payload.get('schema') == SCHEMA:
        merged.update(_v1_entries(payload, specs, ttl_sec=float('inf'), current=0.0))
    return merged


def _merge_shards(existing: dict, specs, results, current: float) -> dict:
    spec_by_pool = {_spec_pool(spec): spec for spec in specs if _spec_pool(spec)}
    merged = {
        pool: _normalize_shard_entry(entry, None)
        for pool, entry in existing.items()
        if isinstance(entry, dict) and is_cacheable_probe_result(entry.get('result'))
    }
    for pool, result in (results or {}).items():
        key = str(pool).strip()
        spec = spec_by_pool.get(key)
        if not key or spec is None or not is_cacheable_probe_result(result):
            continue
        digest = spec_digest(spec)
        shard = {'spec_sha256': digest, 'cached_at_epoch': current, 'result': result}
        merged[key] = _normalize_shard_entry(shard, None)
    return merged


def _payload_from_pools(pools: dict, current: float) -> dict:
    stamps = [entry['cached_at_epoch'] for entry in pools.values()
              if isinstance(entry, dict) and _valid_ts(entry.get('cached_at_epoch'))]
    return {
        'schema': SCHEMA_V2,
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'cached_at_epoch': max(stamps) if stamps else current,
        'pools': pools,
    }


def _save_shard_locked(path: Path, specs, results, current: float) -> bool:
    """在排他锁内完成读既有分片 → 合并新分片 → 原子落盘，防并发覆盖。"""
    try:
        with _cache_file_lock(path):
            pools = _merge_shards(_existing_pools(_read_payload(path), specs),
                                  specs, results, current)
            write_json(path, _payload_from_pools(pools, current))
    except (OSError, ValueError):
        return False
    return True


def save_sharded_catalog_cache(project_root, *, specs, results,
                               now: float | None = None, allow_global: bool = True) -> bool:
    """Best-effort sharded persistence preserving timestamps of reused shards."""
    current = time.time() if now is None else now
    if not _save_shard_locked(catalog_cache_path(project_root), specs, results, current):
        return False
    if _use_global_cache(project_root, allow_global=allow_global):
        _save_shard_locked(global_catalog_cache_path(), specs, results, current)
    return True


def save_catalog_cache(project_root, *, specs, results,
                       now: float | None = None, allow_global: bool = True) -> bool:
    """Compatibility wrapper writing schema v2 shards."""
    return save_sharded_catalog_cache(
        project_root, specs=specs, results=results, now=now, allow_global=allow_global)
