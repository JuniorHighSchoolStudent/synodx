"""Layer 6 outer: unified response envelope, deprecation headers and read-role gate.

Shared by the split domain API routers; reuses the existing authorization
primitives instead of duplicating pairing/loopback policy.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied, authorize_read, is_direct_loopback_request, is_tunnel_active, resolve_actor
from synodx.interfaces.dashboard.dashboard_viewer_redaction import is_viewer_role
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError

DEPRECATED_API_MAP: dict[str, str] = {
    "/api/v1/control-center/analytics": "/api/v1/analytics",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _server_state(handler) -> dict:
    server = getattr(handler, "server", None)
    state = getattr(server, "coop_state", None)
    if state is None:
        state = getattr(server, "state", None)
    return state if isinstance(state, Mapping) else {}


def _send_json(handler, status: int, payload: dict, *, extra=()) -> None:
    sink = getattr(handler, "_send", None) or getattr(handler, "_json", None)
    if sink is None:
        raise AttributeError("handler has no _send/_json sink")
    if extra:
        sink(status, payload, extra=tuple(extra))
    else:
        sink(status, payload)


def ok_envelope(
    data,
    *,
    schema: str,
    revision: int | str = 0,
    project_scope: Mapping | None = None,
    viewer_redacted: bool = False,
    empty_state: Mapping | None = None,
) -> dict:
    """Wrap a read payload in the unified success envelope (contract §4.1)."""
    return {
        "ok": True,
        "schema": schema,
        "revision": revision,
        "generated_at": _utc_now(),
        "project_scope": dict(project_scope) if isinstance(project_scope, Mapping) else None,
        "viewer_redacted": bool(viewer_redacted),
        "data": data,
        "empty_state": dict(empty_state) if isinstance(empty_state, Mapping) else None,
    }


def error_envelope(
    code: str,
    message: str = "",
    *,
    retryable: bool = False,
    details: Mapping | None = None,
) -> dict:
    """Build the unified error envelope (contract §4.1)."""
    return {
        "ok": False,
        "error": {
            "code": str(code),
            "message": str(message or ""),
            "retryable": bool(retryable),
            "details": dict(details) if isinstance(details, Mapping) else {},
        },
    }


def deprecated_headers(path: str) -> tuple[tuple[str, str], ...]:
    """Return deprecation headers when ``path`` is an aliased legacy endpoint."""
    replacement = DEPRECATED_API_MAP.get(path)
    if not replacement:
        return ()
    return (("Deprecation", "true"), ("X-Synodx-Deprecated", replacement))


def resolve_read_actor_role(handler) -> str:
    """Resolve the read actor role with the exact semantics of _read_actor_role."""
    state = _server_state(handler)
    try:
        pairing_on = bool(state.get("enable_device_pairing"))
        if not (pairing_on or is_tunnel_active(handler)) and is_direct_loopback_request(handler):
            return "owner"
        actor = resolve_actor(handler, "viewer")
        role = actor.get("role") if isinstance(actor, Mapping) else None
        return str(role or "viewer").strip().lower()
    except (AuthDenied, DevicePairingError, ValueError, KeyError, AttributeError):
        return "viewer"


def resolve_server_allowed_project_ids(handler) -> tuple[str, ...] | None:
    """Read the server-side project allowlist only; never from query or body."""
    raw = _server_state(handler).get("allowed_project_ids")
    if raw is None:
        return None
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        return tuple(
            item.strip()
            for item in raw
            if isinstance(item, str) and item.strip()
        )
    return ()


def send_permission_denied(handler, code: str = "project_access_denied") -> None:
    """Send a 403 unified error envelope without leaking internal details."""
    _send_json(handler, 403, error_envelope(code))


def _selector_error(code: str) -> ValueError:
    exc = ValueError(code)
    exc.code = code  # type: ignore[attr-defined]
    return exc


def _query_values(qmap: Mapping, key: str) -> list[str]:
    raw = qmap.get(key, []) if isinstance(qmap, Mapping) else []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    return [str(v).strip() for v in raw if str(v).strip()]


def _registered_project_entries(handler) -> list[dict]:
    from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects

    state = _server_state(handler)
    try:
        return list_registered_projects(
            registry_path=state.get("registry_path"), primary_root=state.get("root"))
    except (OSError, ValueError):
        return []


def _norm_selector(value: str) -> str:
    """Normalize a selector for case/path-insensitive comparison."""
    return os.path.normcase(os.path.normpath(str(value).strip())).casefold()


def _entry_identity(entry: Mapping) -> tuple[str, Path, str]:
    pid = str(entry["project_id"])
    return pid, Path(entry["target_root"]), pid


def _selector_entry_aliases(entry: Mapping) -> set[str]:
    """Return normalized non-ID aliases (target path, dir name, display, telemetry)."""
    pid = entry.get("project_id")
    target = entry.get("target_root")
    if not pid or not target:
        return set()
    aliases = {str(target), Path(target).name}
    if isinstance(entry.get("display_name"), str) and entry["display_name"].strip():
        aliases.add(entry["display_name"].strip())
    try:
        from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id

        canonical = resolve_telemetry_project_id(Path(target))
    except (OSError, ValueError):
        canonical = None
    if canonical:
        aliases.add(canonical)
    return {_norm_selector(alias) for alias in aliases}


def _selector_identity(value: str, entries: list[Mapping]) -> tuple[str, Path, str] | None:
    """Resolve a selector via exact-ID-first, alias-second with ambiguity rejection.

    Phase 1 matches only exact registered ``project_id`` values so an earlier
    project's directory/telemetry alias can never hijack a later project's ID.
    Phase 2 matches aliases only when no exact ID matched, and rejects hits
    spanning multiple projects with ``ambiguous_project_selector``.
    """
    needle = _norm_selector(value)
    usable = [e for e in entries if e.get("project_id") and e.get("target_root")]
    exact = [e for e in usable if _norm_selector(str(e["project_id"])) == needle]
    if exact:
        if len({str(e["project_id"]) for e in exact}) > 1:
            raise _selector_error("ambiguous_project_selector")
        return _entry_identity(exact[0])
    matched = {
        str(e["project_id"]): e
        for e in usable
        if needle in _selector_entry_aliases(e)
    }
    if len(matched) > 1:
        raise _selector_error("ambiguous_project_selector")
    return _entry_identity(next(iter(matched.values()))) if matched else None


def merge_query_selector(qmap: Mapping, selector: str | None) -> dict:
    """Fold a positional selector into qmap when no explicit project param exists."""
    merged = dict(qmap) if isinstance(qmap, Mapping) else {}
    if selector and str(selector).strip():
        if not _query_values(merged, "project") and not _query_values(merged, "project_id"):
            merged["project"] = [str(selector).strip()]
    return merged


def resolve_project_selector(handler, qmap: Mapping) -> tuple[str, Path, str]:
    """Resolve one canonical ``(project_id, target_root, canonical_selector)``.

    Reads both ``project`` and ``project_id`` (400 on duplicate/conflicting values),
    supports canonical project IDs and registry aliases, and enforces
    ``allowed_project_ids`` on both explicit and default-primary selection (403).
    """
    proj_vals, pid_vals = _query_values(qmap, "project"), _query_values(qmap, "project_id")
    if len(proj_vals) > 1 or len(pid_vals) > 1:
        raise _selector_error("conflicting_project_selector")
    proj, pid = next(iter(proj_vals), None), next(iter(pid_vals), None)
    explicit = [v for v in (proj, pid) if v]
    allowed = resolve_server_allowed_project_ids(handler)
    entries = _registered_project_entries(handler)
    identity = _resolve_explicit_identity(explicit, entries, allowed)
    if identity is None:
        if not entries:
            raise _selector_error("unknown_registered_project")
        primary = entries[0]
        identity = (str(primary["project_id"]), Path(primary["target_root"]), str(primary["project_id"]))
    project_id, target_root, canonical_selector = identity
    if allowed is not None and project_id not in allowed:
        raise PermissionError("project_access_denied")
    return project_id, target_root, canonical_selector


def _resolve_explicit_identity(
    explicit: list[str], entries: list[Mapping], allowed: tuple[str, ...] | None,
) -> tuple[str, Path, str] | None:
    if len(explicit) == 2:
        first = _selector_identity(explicit[0], entries)
        second = _selector_identity(explicit[1], entries)
        if first is None or second is None or first[0] != second[0]:
            raise _selector_error("conflicting_project_selector")
        return first
    if len(explicit) == 1:
        identity = _selector_identity(explicit[0], entries)
        if identity is None:
            if allowed is not None and explicit[0] not in allowed:
                raise PermissionError("project_access_denied")
            raise _selector_error("unknown_registered_project")
        return identity
    return None


__all__ = [
    "DEPRECATED_API_MAP",
    "authorize_read",
    "deprecated_headers",
    "error_envelope",
    "is_viewer_role",
    "merge_query_selector",
    "ok_envelope",
    "resolve_project_selector",
    "resolve_read_actor_role",
    "resolve_server_allowed_project_ids",
    "send_permission_denied",
]
