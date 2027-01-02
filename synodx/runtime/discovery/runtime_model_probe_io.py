"""Extracted submodule ``runtime_model_probe_io`` from ``runtime_model_probe.py``."""

import json
import os
import re
import shutil
import threading
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.runtime.execution.process_env_policy import fold_env_key
from synodx.runtime.paths import resolve_project_runtime_dir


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
    raw_exc_sub = parse.get('exclude_contains')
    exc_contains = [item.casefold() for item in raw_exc_sub if isinstance(item, str) and item] if isinstance(raw_exc_sub, list) else []
    found = []
    for entry_key, item in items:
        if not isinstance(item, dict) or any(item.get(name) != value for name, value in where.items()):
            continue
        model_id = item.get(id_key) if isinstance(id_key, str) else (entry_key if as_map else None)
        label = item.get(label_key) if isinstance(label_key, str) else None
        if not isinstance(model_id, str):
            continue
        cleaned = model_id.strip()
        lowered = cleaned.casefold()
        if lowered in excluded:
            continue
        if inc_prefixes and not any(cleaned.startswith(prefix) for prefix in inc_prefixes):
            continue
        if exc_prefixes and any(cleaned.startswith(prefix) for prefix in exc_prefixes):
            continue
        if exc_contains and any(sub in lowered for sub in exc_contains):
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


def _tier_rule_hit(haystack: str, rule: dict) -> bool:
    exact = rule.get('exact')
    if isinstance(exact, str) and exact:
        return haystack == exact.casefold()
    prefix = rule.get('prefix')
    if isinstance(prefix, str) and prefix:
        return haystack.startswith(prefix.casefold())
    needle = rule.get('contains')
    return bool(isinstance(needle, str) and needle and needle.casefold() in haystack)


def _matched_tier(model_id, spec):
    rules = spec.get('tier_rules') if isinstance(spec, dict) else None
    spec_ver = spec.get('tier_taxonomy_version') if isinstance(spec, dict) else None
    haystack = model_id.casefold()
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict) and _tier_rule_hit(haystack, rule):
            raw_tier = rule.get('tier')
            if isinstance(raw_tier, str) and raw_tier:
                rules_ver = resolve_item_taxonomy_version(rule, spec_ver, default=1)
                return normalize_capability_tier(raw_tier, taxonomy_version=rules_ver)
            return None
    return None


_VALID_EFFORT_LEVELS = frozenset({'low', 'medium', 'high', 'xhigh'})


def _normalize_supported_efforts(raw) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, str):
            continue
        level = item.strip().lower()
        if level in _VALID_EFFORT_LEVELS and level not in seen:
            seen.add(level)
            out.append(level)
    return out


def _matched_supported_efforts(model_id, spec) -> list[str] | None:
    if not isinstance(spec, dict):
        return None
    rules = spec.get('effort_rules')
    haystack = model_id.casefold()
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        prefix = rule.get('prefix')
        contains = rule.get('contains')
        hit = False
        if isinstance(prefix, str) and prefix:
            hit = haystack.startswith(prefix.casefold())
        elif isinstance(contains, str) and contains:
            hit = contains.casefold() in haystack
        if hit:
            raw = rule['supported_efforts'] if 'supported_efforts' in rule else rule.get('efforts')
            efforts = _normalize_supported_efforts(raw)
            return efforts or None
    efforts = _normalize_supported_efforts(spec.get('supported_efforts'))
    return efforts or None


def _models(pairs, spec):
    seen, rows = set(), []
    for raw_id, label in pairs:
        ident = raw_id.strip() if isinstance(raw_id, str) else ''
        if not ident or ident in seen:
            continue
        seen.add(ident)
        text = label.strip() if isinstance(label, str) else ''
        row = {
            'model_id': ident,
            'label': text or ident,
            'origin_family': _rule_value(ident, spec.get('family_rules'), 'prefix', 'family', 'configured-pool'),
            'capability_tier': _matched_tier(ident, spec),
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
            'model_source': 'official',
        }
        efforts = _matched_supported_efforts(ident, spec)
        if efforts:
            row['supported_efforts'] = efforts
        rows.append(row)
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


def _resolve_default_model(spec, text, models):
    raw = _default_model(spec, text)
    if not raw:
        return None
    by_id = {row['model_id']: row['model_id'] for row in models if isinstance(row, dict) and isinstance(row.get('model_id'), str)}
    if raw in by_id:
        return raw
    by_fold = {ident.casefold(): ident for ident in by_id}
    if raw.casefold() in by_fold:
        return by_fold[raw.casefold()]
    parse = spec.get('parse') if isinstance(spec, dict) and isinstance(spec.get('parse'), dict) else {}
    id_key = parse.get('id_key')
    if parse.get('kind') == 'json_list' and isinstance(id_key, str) and id_key:
        try:
            node = _load_json_node(text, parse.get('list_key'), list) or []
        except Exception:
            node = []
        for entry in node:
            if not isinstance(entry, dict):
                continue
            aliases = {str(entry.get(k) or '').strip() for k in ('id', 'model_id', 'slug', 'value')}
            mapped = entry.get(id_key)
            if raw in aliases and isinstance(mapped, str) and mapped.strip():
                candidate = mapped.strip()
                if candidate in by_id:
                    return candidate
                if candidate.casefold() in by_fold:
                    return by_fold[candidate.casefold()]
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
