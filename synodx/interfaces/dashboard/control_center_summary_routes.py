"""Extracted submodule ``control_center_summary_routes`` from ``dashboard_control_center_routes.py``."""

from collections.abc import Mapping
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import authorize_config, authorize_read
from synodx.interfaces.dashboard.dashboard_self_recovery import maybe_trigger_self_recovery_on_error
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_cost_quota_observability
from synodx.interfaces.dashboard.dashboard_viewer_redaction import (
    is_viewer_role,
    redact_summary_for_viewer,
)
from synodx.policy.config.layered_config_manager import (
    GLOBAL_USER_CONFIG_SCHEMA,
    PROJECT_COOP_CONFIG_SCHEMA,
    LayeredConfigError,
    _scope_body,
    load_effective_config,
)
from synodx.policy.config.model_selection_config_helper import resolve_effective_pool_model_controls
from synodx.interfaces.remote.mobile_quick_connect import detect_local_connect_urls
from synodx.orchestration.scheduler.voice_input_intake import detect_local_stt_backends

from synodx.interfaces.dashboard.control_center_discovery import (
    _NEW_CONFIG_ERROR_CODES,
    _POOL_PROVENANCE_FIELDS,
    _fallback_probe_paths,
    run_control_center_scan,
)
from synodx.interfaces.dashboard.control_center_common import (
    _active_cooldowns_list,
    _cache_bucket,
    _projects,
    _read_actor_role,
    _safe_config_error_code,
    _send_config_error,
)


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
        if maybe_trigger_self_recovery_on_error(handler.server, exc):
            _send_config_error(handler, 503, 'dashboard_reloading_for_code_update')
            return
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
