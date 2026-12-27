"""移动任务回合的仪表盘 HTTP 路由。"""
from __future__ import annotations

import os

from synodx.interfaces.dashboard.dashboard_viewer_redaction import is_viewer_role, redact_turns_payload_for_viewer
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_approval import deterministic_turn_id
from synodx.orchestration.mobile.mobile_task_turn_store import _read_turn, _turn_path, TaskTurnError, cancel_task_turn, create_task_turn, resolve_turn_store_dir, scan_task_turns_strict, turn_dir_lock
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects


def _mobile():
    from synodx.interfaces.dashboard import dashboard_mobile_routes as routes
    return routes


def _query_limit(query) -> int:
    values = query.get('limit') if isinstance(query, dict) else None
    raw = values[0] if isinstance(values, (list, tuple)) and values else values
    try:
        return 20 if raw is None or isinstance(raw, bool) else int(raw)
    except (TypeError, ValueError):
        return 20


def _query_check_keys(query) -> tuple[list[str], bool]:
    values = []
    for field in ('check_keys', 'check_key'):
        raw = query.get(field) if isinstance(query, dict) else None
        for item in raw if isinstance(raw, (list, tuple)) else [raw]:
            if isinstance(item, str):
                values.extend(item.split(','))
    keys = list(dict.fromkeys(filter(None, (value.strip() for value in values))))
    return keys[:64], len(keys) > 64


def _caller_actor_id(handler) -> str | None:
    try:
        actor = _mobile().resolve_actor(handler, 'viewer')
        if isinstance(actor, dict) and isinstance(actor.get('actor_id'), str) and actor['actor_id'].strip():
            return actor['actor_id'].strip()
    except Exception:
        pass
    return None


def _caller_actor_role(handler) -> str:
    mobile = _mobile()
    state = getattr(getattr(handler, 'server', None), 'coop_state', None) or {}
    try:
        tunnel = bool(mobile.is_tunnel_active(handler))
    except (AttributeError, KeyError, TypeError):
        tunnel = False
    try:
        direct = bool(mobile.is_direct_loopback_request(handler)) and not tunnel
    except (AttributeError, KeyError, TypeError):
        direct = False
    pairing_on = bool(state.get('enable_device_pairing')) or tunnel
    if direct and not pairing_on:
        return 'owner'
    try:
        actor = mobile.resolve_actor(handler, 'viewer')
    except Exception:
        return 'viewer'
    if isinstance(actor, dict):
        if 'role' in actor and actor.get('role') is not None:
            role = str(actor.get('role') or '').strip().lower()
            return role or 'viewer'
        if (not pairing_on and isinstance(actor.get('actor_id'), str)
                and actor['actor_id'].strip()):
            return 'operator'
    return 'viewer'


def _project_root(handler, body):
    selector = _mobile()._selector(handler, body if isinstance(body, dict) else {})
    root, _entry, _cfg, _opts = handler._resolve_target(selector)
    return root


def _same_root(bridge, root) -> bool:
    try:
        return os.path.normcase(os.path.abspath(bridge._root)) == os.path.normcase(os.path.abspath(root))
    except (OSError, AttributeError):
        return False


def _hub(handler):
    return handler.server.coop_state.get('scheduler_hub')


def _project_bridge(handler, root):
    bridge = handler.server.coop_state.get('task_bridge')
    return None if bridge is None or not _same_root(bridge, root) else bridge


def _idle_bridge() -> dict:
    return {'running': False, 'active_turn_id': None, 'processed_count': 0, 'executors_configured': False}


def _bridge_status(handler, root) -> dict:
    hub = _hub(handler)
    if hub is not None:
        return hub.status(root)
    bridge = _project_bridge(handler, root)
    return _idle_bridge() if bridge is None else bridge.status()


def _fail(handler, status, code, *, post):
    if post:
        return _mobile()._reject(handler, status, code)
    handler._send(status, {'error': code})


def _guard_call(handler, fn, args, *, post):
    try:
        fn(*args)
    except Exception as error:
        _report_turn_error(handler, error, post=post)


def _report_turn_error(handler, error, *, post):
    denied = _mobile().AuthDenied
    if isinstance(error, denied):
        _fail(handler, error.status, error.code, post=post)
        return
    watched = (DevicePairingError, TaskTurnError, ValueError, OSError)
    if isinstance(error, watched):
        status = getattr(error, 'status_code', 400)
        _fail(handler, status, getattr(error, 'code', str(error)), post=post)
        return
    raise error


def wake_project_bridge(handler, root) -> None:
    hub = _hub(handler)
    if hub is not None:
        hub.wake_project(root)
        return
    bridge = _project_bridge(handler, root)
    if bridge is not None:
        bridge.wake()


def _project_mode(handler, root) -> str:
    state = handler.server.coop_state
    config = dict(state.get('config') or {})
    target = os.path.normcase(os.path.abspath(root))
    primary = os.path.normcase(os.path.abspath(state.get('root') or ''))
    entry = next((item for item in list_registered_projects(
        registry_path=state.get('registry_path'), primary_root=state.get('root'))
        if os.path.normcase(os.path.abspath(item.get('target_root') or '')) == target), {})
    if entry.get('config_path') and not (target == primary and config.get('project_config_path')):
        config['project_config_path'] = entry['config_path']
    try:
        loaded = load_effective_config(root, **config)
    except (LayeredConfigError, OSError, ValueError):
        raise TaskTurnError('config_unavailable', status_code=500) from None
    effective = loaded.get('effective') or {}
    provenance = (loaded.get('provenance') or {}).get('mode') or {}
    layer = provenance.get('layer') if isinstance(provenance, dict) else provenance
    if layer not in (None, 'default') and effective.get('mode'):
        return str(effective['mode'])
    return str(entry.get('mode') or 'active')


def enqueue_and_wake_turn(handler, root, *, prompt, mode='ask', actor_id='owner', help_id=None, preferred_pool=None) -> dict:
    project_mode = _project_mode(handler, root)
    if mode == 'work' and project_mode == 'observe':
        raise TaskTurnError('project_observe_only', status_code=403)
    turn = create_task_turn(
        root, prompt=prompt, mode=mode, actor_id=actor_id, help_id=help_id, preferred_pool=preferred_pool)
    _mobile().publish_cursor(handler, 'turn_queued', {'turn_id': turn['turn_id'], 'mode': turn['mode'], 'help_id': turn['help_id']})
    wake_project_bridge(handler, root)
    return turn


def _actor_matches(row, project_id, actor_id) -> bool:
    row_actor = str(row.get('created_actor_id') or row.get('actor_id') or '').strip()
    return ((not row.get('project_id') or row.get('project_id') == project_id)
            and bool(actor_id) and bool(row_actor) and row_actor == actor_id)


def _lookup_one_key(store_dir, ordered, project_id, actor_id, key, unreadable) -> dict | str | None:
    if not actor_id:
        return 'unverifiable'
    det_tid = deterministic_turn_id(project_id, actor_id, key)
    try:
        det_row = _read_turn(_turn_path(store_dir, det_tid), strict_corrupt=True)
    except (TaskTurnError, OSError):
        return 'unverifiable'
    if isinstance(det_row, dict):
        return dict(det_row) if _actor_matches(det_row, project_id, actor_id) else 'unverifiable'
    same_key = [row for row in ordered if row.get('idempotency_key') == key
                and (not row.get('project_id') or row.get('project_id') == project_id)]
    hit = next((row for row in same_key if _actor_matches(row, project_id, actor_id)), None)
    if hit is not None:
        return dict(hit)
    if any(not str(row.get('created_actor_id') or row.get('actor_id') or '').strip() for row in same_key):
        return 'unverifiable'
    return 'unverifiable' if unreadable > 0 else None


def _get_turns(handler, query, selector):
    if not _mobile().authorize_read(handler):
        return
    root, entry, _cfg, _opts = handler._resolve_target(selector)
    project_id = str((entry or {}).get('project_id') or os.path.basename(os.path.abspath(root)))
    actor_id = _caller_actor_id(handler)
    limit, (keys, keys_truncated) = _query_limit(query), _query_check_keys(query)
    with turn_dir_lock(root):
        store_dir = resolve_turn_store_dir(root)
        all_rows, unreadable = scan_task_turns_strict(root)
        ordered = sorted(all_rows, key=lambda item: float(item.get('created_at') or 0), reverse=True)
        bounded = max(1, min(limit, 100))
        recent = [dict(row) for row in ordered[:bounded]]
        pending = [dict(row) for row in reversed(ordered) if row.get('status') == 'awaiting_approval']
        total_turns, has_more = len(ordered), len(ordered) > len(recent)
        key_lookup = {key: _lookup_one_key(store_dir, ordered, project_id, actor_id, key, unreadable)
                      for key in keys}
    payload = {'turns': recent, 'pending_approvals': pending, 'total_turns': total_turns,
               'has_more': has_more, 'bridge': _bridge_status(handler, root), 'actor_id': actor_id,
               'actor_verifiable': actor_id is not None, 'has_unreadable_turns': unreadable > 0}
    if keys:
        payload['key_lookup'] = key_lookup
        payload['key_lookup_truncated'] = keys_truncated
    if is_viewer_role(_caller_actor_role(handler)):
        payload = redact_turns_payload_for_viewer(payload)
    handler._send(200, payload)


def _mode_of(body):
    mode = body.get('mode') if isinstance(body, dict) else None
    return mode if isinstance(mode, str) and mode.strip() else 'ask'


def _post_create(handler):
    actor = _mobile().resolve_actor(handler, 'operator')
    body = handler._body()
    root = _project_root(handler, body)
    prompt = body.get('prompt')
    turn = enqueue_and_wake_turn(
        handler, root, prompt=prompt if isinstance(prompt, str) else '', mode=_mode_of(body),
        actor_id=actor['actor_id'], help_id=body.get('help_id'), preferred_pool=body.get('preferred_pool'))
    handler._send(200, {'turn': turn, 'bridge': _bridge_status(handler, root)})


def _cancel_reason(body):
    reason = body.get('reason')
    if isinstance(reason, str) and reason.strip():
        return reason
    return 'cancelled_by_user'


def _perform_cancel(handler, root, turn_id, reason):
    hub = _hub(handler)
    if hub is not None:
        return hub.cancel_turn(root, turn_id, reason=reason)
    bridge = _project_bridge(handler, root)
    if bridge is not None and bridge.status().get('running'):
        return bridge.cancel_turn(turn_id, reason=reason)
    return cancel_task_turn(root, turn_id, reason=reason)


def _post_cancel(handler):
    _mobile().resolve_actor(handler, 'operator')
    body = handler._body()
    root = _project_root(handler, body)
    turn_id = body.get('turn_id')
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise TaskTurnError('invalid_turn_id', status_code=400)
    cancelled = _perform_cancel(handler, root, turn_id, _cancel_reason(body))
    _mobile().publish_cursor(handler, 'turn_cancelled', {
        'turn_id': cancelled.get('turn_id'), 'status': cancelled.get('status')})
    handler._send(200, {'turn': cancelled})


def handle_turn_get(handler, path, query, selector) -> bool:
    if path != '/api/v1/turns':
        return False
    _guard_call(handler, _get_turns, (handler, query, selector), post=False)
    return True


def handle_turn_post(handler, path) -> bool:
    route = {'/api/v1/turns': _post_create, '/api/v1/turns/cancel': _post_cancel}.get(path)
    if route is None:
        return False
    _guard_call(handler, route, (handler,), post=True)
    return True
