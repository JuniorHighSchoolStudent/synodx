"""Layer 6 outer: unified analytics route and deprecated control-center proxy."""
from __future__ import annotations

from collections.abc import Mapping

from synodx.interfaces.api.api_response_envelope import _send_json, _server_state, deprecated_headers, error_envelope, is_viewer_role, merge_query_selector, ok_envelope, resolve_project_selector, resolve_read_actor_role, resolve_server_allowed_project_ids, send_permission_denied
from synodx.interfaces.dashboard.dashboard_mobile_routes import authorize_read
from synodx.interfaces.dashboard.dashboard_session_routes import _raw_query_map

_ANALYTICS_PATH = "/api/v1/analytics"
_LEGACY_ANALYTICS_PATH = "/api/v1/control-center/analytics"


def _single(qmap: Mapping, key: str) -> str | None:
    vals = [str(v).strip() for v in qmap.get(key, []) if str(v).strip()]
    return vals[0] if len(set(vals)) == 1 and vals else None


def _parse_window_days(qmap: Mapping) -> int:
    raw = _single(qmap, "window_days")
    if raw is None:
        return 30
    try:
        days = int(raw)
    except (TypeError, ValueError):
        raise ValueError("invalid_window_days") from None
    if not 0 <= days <= 3650:
        raise ValueError("invalid_window_days")
    return days


def _parse_include(qmap: Mapping) -> list[str] | None:
    raw = _single(qmap, "include")
    return [part.strip() for part in raw.split(",") if part.strip()] if raw else None


def _with_deprecation(handler, path: str, fn):
    """Attach deprecation headers to every response emitted during ``fn``."""
    headers = deprecated_headers(path)
    if not headers:
        return fn()
    orig_send = getattr(handler, "_send", None)
    orig_json = getattr(handler, "_json", None)
    had_json = hasattr(handler, "_json")

    def _append(status, body, *args, **kwargs):
        kwargs["extra"] = tuple(kwargs.get("extra") or ()) + headers
        return orig_send(status, body, *args, **kwargs)

    def _json_append(status, body, *args, **kwargs):
        kwargs["extra"] = tuple(kwargs.get("extra") or ()) + headers
        return orig_json(status, body, *args, **kwargs)

    handler._send = _append
    if had_json:
        handler._json = _json_append
    try:
        return fn()
    finally:
        handler._send = orig_send
        if had_json:
            handler._json = orig_json
        elif hasattr(handler, "_json"):
            delattr(handler, "_json")


def _send_analytics_error(handler, status: int, code: str) -> None:
    _send_json(handler, status, error_envelope(code))


def _selector_error_code(exc: ValueError) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code.isidentifier() else "invalid_analytics_query"


def _build_unified_analytics(root, *, scope, project_id, allowed_project_ids,
                             window_days, include, registry_path, viewer) -> dict:
    from synodx.telemetry.trace.unified_analytics_service import build_unified_analytics

    return build_unified_analytics(
        root, scope=scope, project_id=project_id,
        allowed_project_ids=allowed_project_ids, window_days=window_days,
        include=include, registry_path=registry_path, viewer=viewer)


def _serve_unified(handler, path: str, qmap: Mapping, viewer: bool, allowed,
                   scope: str, project_id: str | None) -> None:
    state = _server_state(handler)
    try:
        payload = _build_unified_analytics(
            state.get("root"), scope=scope, project_id=project_id,
            allowed_project_ids=allowed, window_days=_parse_window_days(qmap),
            include=_parse_include(qmap), registry_path=state.get("registry_path"),
            viewer=viewer)
    except PermissionError:
        raise
    except ValueError as exc:
        _send_analytics_error(handler, 400, _selector_error_code(exc))
        return
    envelope = ok_envelope(
        payload,
        schema=payload.get("schema", "synodx-analytics-unified/2"),
        revision=state.get("version", 0),
        project_scope={"mode": scope, "project_ids": payload.get("project_ids") or []},
        viewer_redacted=viewer,
        empty_state=payload.get("empty_state"),
    )
    _send_json(handler, 200, envelope)


def _serve_legacy_compat(handler, path: str, query: Mapping, canonical_selector: str) -> None:
    """Reuse legacy analytics read-only with one authorize_read and deprecation headers."""
    from synodx.interfaces.dashboard.dashboard_control_center_routes import get_control_center_analytics

    get_control_center_analytics(handler, query, canonical_selector)


def _handle_legacy_compat(handler, path: str, query: Mapping, qmap: Mapping) -> bool:
    """B02/N01: authorize_read and proxy consume the same canonical selector."""
    if not authorize_read(handler):
        return True
    try:
        _pid, _root, canonical_selector = resolve_project_selector(handler, qmap)
    except PermissionError:
        _send_analytics_error(handler, 403, "project_access_denied")
        return True
    except ValueError as exc:
        _send_analytics_error(handler, 400, _selector_error_code(exc))
        return True
    _serve_legacy_compat(handler, path, query, canonical_selector)
    return True


def _handle_unified_get(handler, path: str, qmap: Mapping) -> bool:
    if not authorize_read(handler):
        return True
    viewer = is_viewer_role(resolve_read_actor_role(handler))
    scope = _single(qmap, "scope") or "project"
    explicit = bool(qmap.get("project") or qmap.get("project_id"))
    resolved = None
    if scope != "all" or explicit:
        try:
            resolved, _target_root, _canonical = resolve_project_selector(handler, qmap)
        except PermissionError:
            send_permission_denied(handler)
            return True
        except ValueError as exc:
            _send_analytics_error(handler, 400, _selector_error_code(exc))
            return True
    _serve_unified(
        handler, path, qmap, viewer,
        resolve_server_allowed_project_ids(handler), scope,
        resolved if explicit else None)
    return True


def handle_analytics_unified_get(handler, path: str, query: Mapping, selector: str | None) -> bool:
    """Intercept unified analytics and the deprecated control-center alias."""
    if path not in (_ANALYTICS_PATH, _LEGACY_ANALYTICS_PATH):
        return False
    qmap = merge_query_selector(_raw_query_map(handler, query), selector)
    unified = ("unified" in qmap.get("format", []) or "all" in qmap.get("scope", []))
    if path == _ANALYTICS_PATH and not unified:
        return False

    def _dispatch() -> bool:
        if path == _LEGACY_ANALYTICS_PATH and not unified:
            return _handle_legacy_compat(handler, path, query, qmap)
        return _handle_unified_get(handler, path, qmap)

    _with_deprecation(handler, path, _dispatch)
    return True
