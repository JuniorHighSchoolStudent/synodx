"""Layer 6 outer: unified trace read routes (GET is strictly zero-write)."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.api.api_response_envelope import _send_json, _server_state, error_envelope, is_viewer_role, merge_query_selector, resolve_project_selector, resolve_read_actor_role, send_permission_denied
from synodx.interfaces.dashboard.dashboard_mobile_routes import authorize_read
from synodx.interfaces.dashboard.dashboard_session_routes import _raw_query_map, _read_actor
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects

_TRACE_PATHS = frozenset({"/api/v1/trace/tasks", "/api/v1/trace/timeline"})
_ALLOWED_TRACE_QUERY_KEYS = frozenset({
    "format", "schema", "project", "project_id", "task_id", "task_key",
    "run_version", "q", "status", "limit", "cursor", "scope", "order",
})
_MULTI_TRACE_QUERY_KEYS = frozenset({"status"})
_VALID_SCOPES = frozenset({"project", "all"})
_VALID_ORDERS = frozenset({"latest", "asc", "chronological"})


def _validate_trace_query(qmap: Mapping) -> dict:
    """Strictly validate raw query keys, duplicate values and scopes."""
    if set(qmap) - _ALLOWED_TRACE_QUERY_KEYS:
        raise ValueError("invalid_trace_query")
    params: dict = {}
    for key, values in qmap.items():
        vals = [str(v).strip() for v in values if str(v).strip()]
        if key in _MULTI_TRACE_QUERY_KEYS:
            params[key] = vals
            continue
        distinct = set(vals)
        if len(distinct) > 1:
            raise ValueError("invalid_trace_query")
        params[key] = next(iter(distinct), None)
    if params.get("scope") not in (None, *_VALID_SCOPES):
        raise ValueError("invalid_trace_query")
    if params.get("order") not in (None, *_VALID_ORDERS):
        raise ValueError("invalid_trace_query")
    if params.get("limit") is not None:
        try:
            limit = int(params["limit"])
        except (TypeError, ValueError):
            raise ValueError("invalid_trace_query") from None
        if not 1 <= limit <= 1000:
            raise ValueError("invalid_trace_query")
        params["limit"] = limit
    return params


def _project_aliases(root: Path, state: Mapping, project_id: str) -> list[str]:
    """Include canonical telemetry project identity alongside registry aliases (M03)."""
    from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id

    aliases: set[str] = set()
    try:
        canonical = resolve_telemetry_project_id(root)
        if canonical and canonical != project_id:
            aliases.add(canonical)
    except (OSError, ValueError):
        pass
    try:
        registered = list_registered_projects(
            registry_path=state.get("registry_path"), primary_root=state.get("root"))
    except (OSError, ValueError):
        return sorted(aliases)
    target = str(Path(root).resolve())
    for entry in registered:
        pid = entry.get("project_id")
        if pid and pid != project_id and entry.get("target_root") \
                and str(Path(entry["target_root"]).resolve()) == target:
            aliases.add(str(pid))
    return sorted(aliases)


def _load_telemetry_records(root: Path, project_id: str, aliases: list[str]) -> list[dict]:
    """Read-only telemetry load; returns [] on IO/format errors."""
    from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry

    try:
        records, _corrupt = load_dispatch_telemetry(
            root, project_id=project_id, project_id_aliases=aliases,
            include_watched_exec=True)
        return records
    except (OSError, ValueError):
        return []


def _scan_explicit_groups(records) -> dict:
    """Group all telemetry records by (source_kind, dispatch_id) for fail-closed indexing."""
    groups: dict[tuple, dict] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        dispatch_id = rec.get("dispatch_id")
        if not isinstance(dispatch_id, str) or not dispatch_id.strip():
            continue
        source_kind = str(rec.get("source_kind") or "cli_dispatch")
        key = (source_kind, dispatch_id)
        group = groups.setdefault(key, {
            "total_count": 0,
            "has_missing_attempt": False,
            "explicit_by_attempt": {},
            "explicit_missing": [],
        })
        group["total_count"] += 1
        raw_idx = rec.get("attempt_index")
        valid_idx = isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 1
        decision = rec.get("scheduling_decision")
        has_decision = isinstance(decision, Mapping) and bool(decision)
        if not valid_idx:
            group["has_missing_attempt"] = True
            if has_decision:
                group["explicit_missing"].append(dict(decision))
        elif has_decision:
            group["explicit_by_attempt"].setdefault(raw_idx, []).append(dict(decision))
    return groups


def _build_explicit_scheduling_map(records) -> dict:
    """Index explicit scheduling decisions fail-closed; never let synthetic attempt collide."""
    explicit_map: dict = {}
    for (source_kind, dispatch_id), group in _scan_explicit_groups(records).items():
        by_attempt = group["explicit_by_attempt"]
        explicit_missing = group["explicit_missing"]
        if not explicit_missing and not any(by_attempt.values()):
            continue
        if group["has_missing_attempt"]:
            if group["total_count"] == 1 and len(explicit_missing) == 1:
                explicit_map[(source_kind, dispatch_id, None)] = explicit_missing[0]
            else:
                explicit_map[(source_kind, dispatch_id, None)] = {"ambiguous": True}
        else:
            for attempt, decisions in by_attempt.items():
                explicit_map[(source_kind, dispatch_id, attempt)] = (
                    decisions[0] if len(decisions) == 1 else {"ambiguous": True})
    return explicit_map


def _project_trace_tasks(raw: Mapping, *, viewer: bool, status_filter=None, query=None) -> dict:
    from synodx.policy.trace.trace_unified_dto import project_unified_trace_tasks

    return project_unified_trace_tasks(
        raw, viewer=viewer, status_filter=status_filter, query=query)


def _project_trace_timeline(
    raw: Mapping, *, explicit_map: Mapping, viewer: bool, project_id: str | None = None,
) -> dict:
    from synodx.policy.trace.trace_unified_dto import project_unified_trace_timeline

    return project_unified_trace_timeline(
        raw, project_id=project_id, explicit_scheduling_map=explicit_map, viewer=viewer)


def _resolve_trace_actor(handler, role: str) -> dict:
    """Align actor identity with dashboard_session_routes._trace_task_query."""
    try:
        actor = _read_actor(handler)
        if isinstance(actor, Mapping) and actor.get("role") == role:
            return dict(actor)
    except Exception:
        pass
    return {"role": role}


def _serve_tasks(
    root: Path, cfg: Mapping, resolved: str, role: str, actor: Mapping,
    viewer: bool, params: Mapping,
) -> dict:
    from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

    status_vals = params.get("status") or []
    raw = query_trace_tasks(
        root, project_id=resolved, actor=actor, mode="tasks",
        global_config_path=cfg.get("global_config_path"),
        status=status_vals[0] if len(status_vals) == 1 else None,
        q=params.get("q"), limit=params.get("limit"), cursor=params.get("cursor"))
    # L5 already executed `q` filtering; pass query=None so L2 never drops L5 hits (M07).
    return _project_trace_tasks(
        raw, viewer=viewer,
        status_filter=status_vals if len(status_vals) > 1 else None,
        query=None)


def _serve_timeline(
    root: Path, cfg: Mapping, resolved: str, state: Mapping,
    role: str, actor: Mapping, viewer: bool, params: Mapping,
) -> dict:
    records = _load_telemetry_records(root, resolved, _project_aliases(root, state, resolved))
    explicit_map = _build_explicit_scheduling_map(records)
    # M01: never forward limit=None (downstream asserts limit_val is not None).
    limit = params.get("limit") if params.get("limit") is not None else 50
    task_key = params.get("task_key") or params.get("task_id")
    run_version = params.get("run_version")
    if task_key and run_version:
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        raw = query_trace_tasks(
            root, project_id=resolved, actor=actor, mode="timeline",
            global_config_path=cfg.get("global_config_path"),
            task_key=task_key, run_version=run_version,
            limit=limit, cursor=params.get("cursor"))
    else:
        from synodx.telemetry.trace.trace_lane_registry import build_trace_timeline

        raw_order = params.get("order")
        resolved_order = "asc" if raw_order in ("asc", "chronological") else "latest"
        raw = build_trace_timeline(
            root, project_id=resolved, actor_role=role,
            limit=limit, cursor=params.get("cursor"),
            order=resolved_order,
            global_config_path=cfg.get("global_config_path"))
    return _project_trace_timeline(raw, explicit_map=explicit_map, viewer=viewer, project_id=resolved)


def _error_status(exc: BaseException) -> int:
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599:
        return status
    return 400


def handle_trace_unified_get(handler, path: str, query: Mapping, selector: str | None) -> bool:
    """Intercept unified trace reads; pass non-unified requests through."""
    if path not in _TRACE_PATHS:
        return False
    qmap = merge_query_selector(_raw_query_map(handler, query), selector)
    if not ("unified" in qmap.get("format", []) or "v2" in qmap.get("schema", [])):
        return False
    if not authorize_read(handler):
        return True
    try:
        params = _validate_trace_query(qmap)
        role = resolve_read_actor_role(handler)
        actor = _resolve_trace_actor(handler, role)
        viewer = is_viewer_role(role)
        resolved, _target_root, canonical_selector = resolve_project_selector(handler, qmap)
        resolved_root, _entry, cfg, _opts = handler._resolve_target(canonical_selector)
        root = Path(resolved_root)
        state = _server_state(handler)
        if path == "/api/v1/trace/tasks":
            payload = _serve_tasks(root, cfg, resolved, role, actor, viewer, params)
        else:
            payload = _serve_timeline(root, cfg, resolved, state, role, actor, viewer, params)
    except PermissionError:
        send_permission_denied(handler)
        return True
    except ValueError as exc:
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code.isidentifier():
            code = "invalid_trace_query"
        _send_json(handler, _error_status(exc), error_envelope(code))
        return True
    except (OSError, RuntimeError, ImportError):
        _send_json(handler, 503, error_envelope("trace_read_failed", retryable=True))
        return True
    _send_json(handler, 200, payload)
    return True
