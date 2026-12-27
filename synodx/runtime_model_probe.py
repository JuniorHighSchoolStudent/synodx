"""Generic, config-driven live model probing for backend pools."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .capability_evidence_catalog_cache import (
    SCHEMA,
    SCHEMA_V2,
    _normalize_probe_result,
    _normalize_shard_entry,
    catalog_cache_path,
    global_catalog_cache_path,
    load_catalog_cache,
    load_sharded_catalog_cache,
    save_catalog_cache,
    save_sharded_catalog_cache,
    spec_digest,
    specs_digest,
)
from .capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .process_env_policy import (
    check_env_policy_conflicts, fold_env_key, lookup_env_value, merge_process_env,
    resolve_command_executable, validate_blocked_env_keys, validate_env_mapping,
)
from .paths import resolve_project_runtime_dir
from .pool_gate_policy import evaluate_pool_gate

_SCHEMA = 'model-probes/1'
DEFAULT_CATALOG_TTL_SEC = 86400
_ANSI = re.compile(chr(27) + r'\[[0-9;?]*[A-Za-z]')
_CACHE = {}
_LOCK = threading.Lock()

def _expand(path):
    return os.path.expandvars(os.path.expanduser(path))

def _strip_ansi(text):
    return _ANSI.sub('', text or '').replace('\r\n', '\n').replace('\r', '\n')

def _resolve_exe(name):
    expanded = _expand(name or '')
    if expanded and os.path.isfile(expanded):
        return expanded
    return shutil.which(expanded) if expanded else None

def _clamp_timeout(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 20.0
    if isinstance(value, bool) or number != number or abs(number) == float('inf'):
        return 20.0
    return min(60.0, max(1.0, number))

def _specs_path(project_root):
    return resolve_project_runtime_dir(project_root) / 'model-probes.json'

def _read_specs_file(path, *, strict=False, declared=None):
    invalid = None if strict else []
    try:
        payload = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return invalid
    probes = payload.get('probes') if isinstance(payload, dict) else None
    if not isinstance(probes, list) or payload.get('schema') != _SCHEMA:
        return invalid
    file_ver = payload.get('tier_taxonomy_version')
    kept = []
    for item in probes:
        if not isinstance(item, dict):
            continue
        pool, source, parse = item.get('pool'), item.get('source'), item.get('parse')
        if declared is not None and isinstance(pool, str) and pool.strip():
            declared.add(pool.strip())
        if isinstance(pool, str) and pool.strip() and isinstance(source, dict) and isinstance(parse, dict):
            if file_ver is not None and 'tier_taxonomy_version' not in item:
                kept.append({**item, 'tier_taxonomy_version': file_ver})
            else:
                kept.append(item)
    return kept

def load_probe_specs(project_root, *, fallback_paths=()):
    local = _specs_path(project_root)
    merged, seen = [], set()
    if local.is_file():
        local_seen = set()
        local_specs = _read_specs_file(local, strict=True, declared=local_seen)
        if local_specs is None:
            return []
        merged, seen = list(local_specs), {str(s['pool']).strip() for s in local_specs} | local_seen
    for raw in (p for p in fallback_paths if p):
        for item in _read_specs_file(Path(raw)):
            pool = str(item.get('pool') or '').strip()
            if pool and pool not in seen:
                seen.add(pool)
                merged.append(item)
    return merged

def _group(match, index):
    if match is None or isinstance(index, bool) or not isinstance(index, int) or index < 1:
        return None
    try:
        return match.group(index)
    except IndexError:
        return None

def _parse_lines(text, parse):
    compiled = re.compile(parse['pattern'])
    label_group = parse.get('label_group')
    rows = []
    for line in text.split('\n'):
        match = compiled.search(line)
        model_id = _group(match, 1)
        if model_id is not None:
            rows.append((model_id, _group(match, label_group)))
    return rows

def _parse_block(text, parse):
    start, end = parse.get('start'), parse.get('end')
    if not isinstance(start, str) or not start or not isinstance(end, str) or not end:
        return []
    begin = text.find(start)
    finish = text.find(end, begin + len(start)) if begin >= 0 else -1
    if begin < 0 or finish < 0:
        return []
    sep = parse.get('separator') if isinstance(parse.get('separator'), str) and parse.get('separator') else ','
    raw = parse.get('exclude_prefixes')
    prefixes = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
    rows = []
    for part in text[begin + len(start):finish].split(sep):
        token = part.strip()
        if token and not any(token.startswith(prefix) for prefix in prefixes):
            rows.append((token, token))
    return rows

def _json_node(payload, key, expected_type):
    node = payload
    for part in key.split('.') if isinstance(key, str) and key else []:
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, expected_type) else None

def _json_from_lines(text, key, expected_type):
    for line in text.splitlines():
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and _json_node(payload, key, expected_type) is not None:
            return payload
    return None

def _load_json_node(text, key, expected_type):
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = _json_from_lines(text, key, expected_type)
        if payload is None:
            raise
    return _json_node(payload, key, expected_type)

def _parse_json_entries(text, parse, *, as_map=False):
    key = parse.get('map_key' if as_map else 'list_key')
    node = _load_json_node(text, key, dict if as_map else list)
    items = list(node.items()) if as_map and isinstance(node, dict) else [(None, row) for row in (node or [])]
    id_key, label_key = parse.get('id_key'), parse.get('label_key')
    where = parse.get('where') if isinstance(parse.get('where'), dict) else {}
    raw = parse.get('exclude_ids')
    excluded = {item.casefold() for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
    raw_inc = parse.get('include_prefixes')
    inc_prefixes = [item for item in raw_inc if isinstance(item, str) and item] if isinstance(raw_inc, list) else []
    raw_exc = parse.get('exclude_prefixes')
    exc_prefixes = [item for item in raw_exc if isinstance(item, str) and item] if isinstance(raw_exc, list) else []
    found = []
    for entry_key, item in items:
        if not isinstance(item, dict) or any(item.get(name) != value for name, value in where.items()):
            continue
        model_id = item.get(id_key) if isinstance(id_key, str) else (entry_key if as_map else None)
        label = item.get(label_key) if isinstance(label_key, str) else None
        if not isinstance(model_id, str):
            continue
        cleaned = model_id.strip()
        if cleaned.casefold() in excluded:
            continue
        if inc_prefixes and not any(cleaned.startswith(prefix) for prefix in inc_prefixes):
            continue
        if exc_prefixes and any(cleaned.startswith(prefix) for prefix in exc_prefixes):
            continue
        found.append((model_id, label))
    return found

def _parse_pairs(text, parse, source):
    kind = parse.get('kind') if isinstance(parse, dict) else None
    if kind == 'lines_regex':
        return _parse_lines(text, parse)
    if kind == 'delimited_block':
        return _parse_block(text, parse)
    if kind not in ('json_list', 'json_map') or source.get('kind') not in ('json_file', 'command'):
        raise ValueError('unsupported parse')
    return _parse_json_entries(text, parse, as_map=(kind == 'json_map'))

def _rule_value(model_id, rules, key, field, default):
    haystack = model_id.casefold()
    for rule in rules if isinstance(rules, list) else []:
        needle = rule.get(key) if isinstance(rule, dict) else None
        match = needle.casefold() if isinstance(needle, str) and needle else ''
        hit = bool(match) and (haystack.startswith(match) if key == 'prefix' else match in haystack)
        if hit:
            value = rule.get(field)
            return value if isinstance(value, str) and value else default
    return default

def _matched_tier(model_id, spec):
    rules = spec.get('tier_rules') if isinstance(spec, dict) else None
    spec_ver = spec.get('tier_taxonomy_version') if isinstance(spec, dict) else None
    haystack = model_id.casefold()
    for rule in rules if isinstance(rules, list) else []:
        needle = rule.get('contains') if isinstance(rule, dict) else None
        match = needle.casefold() if isinstance(needle, str) and needle else ''
        if match and match in haystack:
            raw_tier = rule.get('tier')
            if isinstance(raw_tier, str) and raw_tier:
                rules_ver = resolve_item_taxonomy_version(rule, spec_ver, default=1)
                return normalize_capability_tier(raw_tier, taxonomy_version=rules_ver)
            return None
    return None

def _models(pairs, spec):
    seen, rows = set(), []
    for raw_id, label in pairs:
        ident = raw_id.strip() if isinstance(raw_id, str) else ''
        if not ident or ident in seen:
            continue
        seen.add(ident)
        text = label.strip() if isinstance(label, str) else ''
        rows.append({
            'model_id': ident,
            'label': text or ident,
            'origin_family': _rule_value(ident, spec.get('family_rules'), 'prefix', 'family', 'configured-pool'),
            'capability_tier': _matched_tier(ident, spec),
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
            'model_source': 'official',
        })
    return rows

def _regex_group(text, pattern):
    if not isinstance(pattern, str) or not pattern:
        return None
    value = _group(re.search(pattern, text or ''), 1)
    return value.strip() if isinstance(value, str) and value.strip() else None

def _default_model(spec, text):
    default = spec.get('default') if isinstance(spec.get('default'), dict) else None
    if default is None:
        return None
    try:
        kind = default.get('kind')
        if kind == 'same_output_regex':
            return _regex_group(text, default.get('pattern'))
        if kind == 'text_file_regex':
            raw = Path(_expand(default.get('path'))).read_text(encoding='utf-8', errors='replace')
            return _regex_group(_strip_ansi(raw), default.get('pattern'))
        if kind != 'json_file_key':
            return None
        payload = json.loads(Path(_expand(default.get('path'))).read_text(encoding='utf-8'))
        value = payload.get(default.get('key')) if isinstance(payload, dict) else None
        return value.strip() if isinstance(value, str) and value.strip() else None
    except Exception:
        return None

_PROBE_VAR_RE = re.compile(
    r'\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)\}'
    r'|\$(?P<plain>[A-Za-z_][A-Za-z0-9_]*)'
    r'|%(?P<percent>[A-Za-z_][A-Za-z0-9_]*)%')

def _probe_expansion_blocked(command, blocked):
    folded = {fold_env_key(key) for key in blocked}
    home_keys = {fold_env_key(key) for key in ('HOME', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH')}
    if '~' in command and folded & home_keys:
        return True
    for match in _PROBE_VAR_RE.finditer(command):
        name = match.group('braced') or match.group('plain') or match.group('percent')
        if fold_env_key(name) in folded:
            return True
    return False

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
        return _finish(pool, 'ok', None, models, _default_model(spec, text), started)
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
    return (norm_root, specs_digest(specs), tuple(sorted(blocked))), specs, ttl, blocked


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
            if not isinstance(entry, dict) or entry.get('spec_sha256') != spec_digest(spec):
                return None
            cached_at = entry.get('cached_at_epoch')
            if not _valid_epoch(cached_at):
                return None
            age_list.append(now_epoch - float(cached_at))
        return age_list
    if payload.get('schema') != SCHEMA or payload.get('specs_sha256') != specs_digest(specs):
        return None
    cached_at = payload.get('cached_at_epoch')
    if not _valid_epoch(cached_at):
        return None
    return [now_epoch - float(cached_at)]


def _persisted_cache_age_sec(project_root, specs, ttl_sec: float) -> float:
    now_epoch = time.time()
    runtime_dir = resolve_project_runtime_dir(project_root)
    candidates = [catalog_cache_path(project_root)]
    has_local_specs = (
        (runtime_dir / 'model-probes.json').is_file()
        or (runtime_dir / 'discovered-models.json').is_file()
    )
    if not has_local_specs:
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


def probe_all_pools(project_root, *, force=False, ttl_sec=DEFAULT_CATALOG_TTL_SEC, fallback_paths=(), skip_pools=(), effective_config=None):
    key, specs, ttl, _skipped = _probe_context(
        project_root, ttl_sec, fallback_paths, skip_pools, effective_config)
    cached = _cached(key, ttl, force)
    if cached is not None:
        return cached
    results = {} if force else load_sharded_catalog_cache(
        project_root, specs=specs, ttl_sec=ttl)
    reused_shards = bool(results)
    missing = [spec for spec in specs
               if str(spec.get('pool') or '').strip() not in results]
    if missing:
        with ThreadPoolExecutor(max_workers=6) as pool:
            probed = {item['pool']: item for item in pool.map(probe_pool, missing)}
        fresh = _retry_empty_command_pools(missing, probed)
        results = {**results, **fresh}
        saved = save_catalog_cache(project_root, specs=specs, results=fresh)
        age_sec = 0.0
    else:
        saved = True
        age_sec = _persisted_cache_age_sec(project_root, specs, ttl) if results else 0.0
    if not reused_shards and saved:
        with _LOCK:
            _CACHE[key] = (time.monotonic() - age_sec, results)
    return results


def read_cached_probe_models(project_root, *, ttl_sec=300, fallback_paths=(), skip_pools=(), effective_config=None):
    key, specs, ttl, skipped = _probe_context(
        project_root, ttl_sec, fallback_paths, skip_pools, effective_config)
    fresh_results = _cached(key, ttl, False)
    if fresh_results is None:
        fresh_results = load_catalog_cache(project_root, specs=specs, ttl_sec=ttl)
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
