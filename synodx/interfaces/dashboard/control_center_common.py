"""Extracted submodule ``control_center_common`` from ``dashboard_control_center_routes.py``."""

import inspect
import json
import tempfile
from collections.abc import Mapping
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import (
    AuthDenied,
    authorize_config,
    is_direct_loopback_request,
    is_tunnel_active,
    resolve_actor,
)
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.storage.analytics.dispatch_analytics import (
    FILTER_SOURCE_KINDS,
    load_dispatch_telemetry,
    resolve_telemetry_project_id,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_active_cooldowns,
    load_project_capability_matrix,
)
from synodx.policy.config.layered_config_manager import (
    GLOBAL_USER_CONFIG_SCHEMA,
    LayeredConfigError,
    default_global_config_path,
)
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects

from synodx.interfaces.dashboard.control_center_discovery import (
    _HTTP_ERROR_STATUS,
    _KNOWN_FILTER_ERROR_CODES,
    _NEW_CONFIG_ERROR_CODES,
    _SAFE_PUBLIC_CODE_RE,
)


def _projects(state):
    return list_registered_projects(registry_path=state['registry_path'], primary_root=state['root'])


def _send_error(handler, status, code):
    handler._json(status, {'ok': False, 'error': code})


def _send_config_error(handler, status, code):
    if code in _NEW_CONFIG_ERROR_CODES:
        handler._json(status, {'ok': False, 'code': code, 'error': code})
        return
    _send_error(handler, status, code)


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
