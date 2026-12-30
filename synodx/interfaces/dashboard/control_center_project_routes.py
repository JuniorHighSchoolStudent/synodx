"""Extracted submodule ``control_center_project_routes`` from ``dashboard_control_center_routes.py``."""

import inspect
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import (
    AuthDenied,
    authorize_config,
    publish_cursor,
    resolve_actor,
)
from synodx.policy.lifecycle.device_pairing_policy import (
    DevicePairingError,
    default_device_ledger_path,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    clear_project_model_cooldown,
)
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.interfaces.remote.mobile_quick_connect import build_quick_connect_bundle
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.orchestration.projects.project_external_onboarder import (
    ExternalOnboardingError,
    import_remote_project,
    inspect_allowed_project,
    onboard_external_project,
)

from synodx.interfaces.dashboard.control_center_discovery import (
    _fallback_probe_paths,
    run_control_center_scan,
)
from synodx.interfaces.dashboard.control_center_common import (
    _active_cooldowns_list,
    _cache_bucket,
    _global_import_policy,
    _http_error,
    _projects,
    _require_owner,
    _route_state,
    _send_error,
)
from synodx.interfaces.dashboard.control_center_summary_routes import (
    _handle_config_route,
    get_control_center_summary,
)
from synodx.interfaces.dashboard.control_center_analytics_routes import (
    get_control_center_analytics,
    get_control_center_cost_report,
)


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
    if "scanned_probes" in params:
        kw["scanned_probes"] = result.get("probes")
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
    if 'mode' in body and body.get('mode') != 'observe':
        if body.get('mode') == 'active':
            _send_error(handler, 403, 'initial_onboard_must_be_observe')
        else:
            _send_error(handler, 400, 'invalid_mode')
        return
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
