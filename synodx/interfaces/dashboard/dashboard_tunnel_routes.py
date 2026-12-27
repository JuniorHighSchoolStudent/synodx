"""Dashboard routes for the public tunnel manager."""
from __future__ import annotations

import atexit
import json
import os
import tempfile
from pathlib import Path

from synodx.interfaces.remote.mobile_quick_connect import build_quick_connect_bundle
from synodx.interfaces.remote.public_tunnel_manager import ALLOWED_REMOTE_BIND_HOSTS, TUNNEL_PROVIDERS, PublicTunnelError, PublicTunnelManager, generate_nginx_reverse_proxy_snippet

_PREF_KEYS = ('provider', 'public_base_url', 'ssh_target', 'remote_port', 'ssh_port', 'remote_bind_host', 'docker_nginx')
_TEXT_KEYS = ('provider', 'public_base_url', 'ssh_target', 'remote_bind_host')
_PORT_KEYS = ('remote_port', 'ssh_port')


def _manager(handler):
    state = handler.server.coop_state
    if 'tunnel_manager' in state:
        return state['tunnel_manager']
    mgr = state.setdefault('tunnel_manager', PublicTunnelManager(spawner=state.get('tunnel_spawner')))
    which = state.get('tunnel_which')
    if which is not None:
        mgr._which = which
    atexit.register(mgr.stop)
    return mgr


def _routes():
    from synodx.interfaces.dashboard import dashboard_mobile_routes as routes
    return routes


def _whole(body, key, default):
    value = body.get(key, default) if isinstance(body, dict) else default
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _text(body, key):
    value = body.get(key) if isinstance(body, dict) else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _optional_body(handler):
    try:
        size = int(handler.headers.get('Content-Length', '0'))
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        handler._drain_unread_body()
        return {}
    return handler._body()


def _prefs_path(handler):
    explicit = handler.server.coop_state.get('tunnel_prefs_path')
    if explicit is not None:
        return Path(explicit)
    return _routes()._ledger(handler).with_name('public-tunnel-prefs.json')


def _bad(message):
    raise PublicTunnelError('invalid_argument', message, status_code=400)


def _port_ok(value, minimum=1):
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= 65535


def _kept(key, value):
    if key == 'provider' and isinstance(value, str) and value in TUNNEL_PROVIDERS:
        return value
    if key in ('public_base_url', 'ssh_target') and isinstance(value, str) and value.strip():
        return value.strip()
    if key == 'remote_bind_host' and value in ALLOWED_REMOTE_BIND_HOSTS:
        return value
    if key in _PORT_KEYS and _port_ok(value, 1024 if key == 'remote_port' else 1):
        return value
    if key == 'docker_nginx' and isinstance(value, bool):
        return value
    return None


def load_tunnel_prefs(handler) -> dict:
    path = _prefs_path(handler)
    try:
        raw = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {key: item for key in _PREF_KEYS if (item := _kept(key, raw.get(key))) is not None}


def _updates(body):
    source = body if isinstance(body, dict) else {}
    updates = {}
    for key in _TEXT_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            updates[key] = value.strip()
    if updates.get('provider') not in (None, *TUNNEL_PROVIDERS):
        _bad('Invalid provider')
    if 'remote_bind_host' in updates and updates['remote_bind_host'] not in ALLOWED_REMOTE_BIND_HOSTS:
        _bad('Invalid remote bind host')
    if 'ssh_target' in updates:
        generate_nginx_reverse_proxy_snippet('https://probe.example/', ssh_target=updates['ssh_target'])
    if 'public_base_url' in updates:
        generate_nginx_reverse_proxy_snippet(updates['public_base_url'])
    for key in _PORT_KEYS:
        if key not in source or source[key] in (None, ''):
            continue
        if not _port_ok(source[key], 1024 if key == 'remote_port' else 1):
            _bad('Invalid %s' % key)
        updates[key] = source[key]
    if isinstance(source.get('docker_nginx'), bool):
        updates['docker_nginx'] = source['docker_nginx']
    return updates


def _write_prefs(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='\n', dir=path.parent, delete=False)
    name = handle.name
    try:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n')
        handle.close()
        os.replace(name, path)
    except Exception:
        handle.close()
        if os.path.exists(name):
            os.unlink(name)
        raise


def save_tunnel_prefs(handler, body: dict) -> dict:
    updates = _updates(body)
    with handler.server.coop_state['write_lock']:
        merged = load_tunnel_prefs(handler)
        merged.update(updates)
        _write_prefs(_prefs_path(handler), merged)
    return merged


def post_tunnel_prefs(handler):
    routes = _routes()
    routes.resolve_actor(handler, 'owner')
    saved = save_tunnel_prefs(handler, handler._body())
    routes.publish_cursor(handler, 'tunnel_prefs_saved', {'ok': True})
    handler._send(200, {'ok': True, 'saved_prefs': saved})


def _can_view_prefs(handler):
    routes = _routes()
    pairing_on = bool(handler.server.coop_state.get('enable_device_pairing')) or routes.is_tunnel_active(handler)
    if not pairing_on and routes.is_direct_loopback_request(handler):
        return True
    try:
        routes.resolve_actor(handler, 'owner')
    except Exception:
        return False
    return True


def get_tunnel_status(handler, _query, _selector):
    if not _routes().authorize_read(handler):
        return
    prefs = load_tunnel_prefs(handler) if _can_view_prefs(handler) else {}
    handler._send(200, {**_manager(handler).status(), 'saved_prefs': prefs})


def _field(body, saved, key, default=None):
    return _text(body, key) or _text(saved, key) or default


def _port_field(body, saved, key, default):
    return _whole(body, key, _whole(saved, key, default))


def _start_kwargs(handler, body):
    saved = load_tunnel_prefs(handler)
    fields = {
        'local_port': int(handler.server.server_port),
        'ssh_port': _port_field(body, saved, 'ssh_port', 22),
        'remote_port': _port_field(body, saved, 'remote_port', 18765),
        'remote_bind_host': _field(body, saved, 'remote_bind_host', '127.0.0.1'),
    }
    for key in ('public_base_url', 'ssh_target', 'identity_file'):
        value = _text(body, key) if key == 'identity_file' else _field(body, saved, key)
        if value:
            fields[key] = value
    return fields


def post_tunnel_start(handler):
    routes = _routes()
    routes.resolve_actor(handler, 'owner')
    body = handler._body()
    provider = _text(body, 'provider') or _text(load_tunnel_prefs(handler), 'provider') or 'custom_ssh'
    status = _manager(handler).start(provider, **_start_kwargs(handler, body))
    saved = save_tunnel_prefs(handler, {**body, 'provider': provider})
    quick = build_quick_connect_bundle(
        routes._ledger(handler), endpoint_url=status['public_url'], port=handler.server.server_port,
        role=str(body.get('role') or 'owner'), include_ansi=False, include_svg=True)
    routes.publish_cursor(handler, 'tunnel_started', {'provider': status.get('provider'), 'public_url': status.get('public_url')})
    handler._send(200, {**status, 'quick_connect': quick, 'saved_prefs': saved})


def post_tunnel_stop(handler):
    routes = _routes()
    routes.resolve_actor(handler, 'owner')
    _optional_body(handler)
    manager = _manager(handler)
    manager.stop()
    routes.publish_cursor(handler, 'tunnel_stopped', {'stopped': True})
    handler._send(200, manager.status())


def _nginx_flag(body, saved):
    chosen = body.get('docker_nginx') if isinstance(body, dict) else None
    if isinstance(chosen, bool):
        return chosen
    return saved['docker_nginx'] if isinstance(saved.get('docker_nginx'), bool) else True


def _nginx_kwargs(handler, body):
    saved = load_tunnel_prefs(handler) if _can_view_prefs(handler) else {}
    return {
        'public_base_url': _field(body, saved, 'public_base_url', 'https://server.example.com/coop'),
        'remote_port': _port_field(body, saved, 'remote_port', 18765),
        'ssh_target': _field(body, saved, 'ssh_target', 'root@server.example.com'),
        'local_port': _whole(body, 'local_port', int(handler.server.server_port)),
        'ssh_port': _port_field(body, saved, 'ssh_port', 22),
        'docker_nginx': _nginx_flag(body, saved),
        'remote_bind_host': _field(body, saved, 'remote_bind_host', '172.17.0.1'),
    }


def post_tunnel_nginx_snippet(handler):
    if not _routes().authorize_config(handler):
        return
    handler._send(200, generate_nginx_reverse_proxy_snippet(**_nginx_kwargs(handler, handler._body())))
