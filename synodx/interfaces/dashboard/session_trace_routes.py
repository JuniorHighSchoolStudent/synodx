"""Extracted submodule ``session_trace_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

from synodx.telemetry.trace.trace_lane_registry import build_trace_timeline
from synodx.policy.trace.trace_timeline_contract import (
    MAX_EXPORT_BYTES,
    MAX_EXPORT_FLOWS,
    MAX_EXPORT_SPANS,
    export_chrome_trace_json,
)

from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError,
    _count_turn_states,
    _effective,
    _master_session_ledger,
    _parse_trace_order,
    _parse_trace_params,
    _plan_ledger_path,
    _read_actor,
    _target,
)


def _scrub_viewer_trace_labels(timeline: dict, role: str) -> dict:
    if role != "viewer" or not isinstance(timeline, dict):
        return timeline
    spans = timeline.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict) or span.get("source_kind") != "cli_dispatch":
                continue
            label = span.get("label")
            if isinstance(label, str) and " " in label:
                span["label"] = label.split(" ", 1)[0]
    return timeline


def _build_timeline(handler, query, selector, actor: dict) -> dict:
    root, _entry, cfg, project_id = _target(handler, selector)
    effective = _effective(root, cfg)
    limit, cursor, sources = _parse_trace_params(query)
    order = _parse_trace_order(query)
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    timeline = build_trace_timeline(
        root,
        project_id=project_id,
        actor_role=role,
        effective_config=effective,
        session_ledger_path=_master_session_ledger(handler),
        plan_ledger_path=_plan_ledger_path(root),
        source_filter=sources,
        limit=limit,
        cursor=cursor,
        in_flight_attempts=in_flight,
        order=order,
        global_config_path=cfg.get("global_config_path"),
    )
    return _scrub_viewer_trace_labels(timeline, role)


_TASK_TRACE_KEYS = frozenset({
    "scope",
    "task_key",
    "run_version",
    "projection_revision",
    "status",
    "q",
    "check_task_key",
    "check_run_version",
    "from_ms",
    "to_ms",
})


_TRACE_COMMON_KEYS = frozenset({"project", "project_id"})


_TRACE_MODE_KEYS = {
    "tasks": _TRACE_COMMON_KEYS | frozenset({
        "status", "q", "from_ms", "to_ms", "limit", "cursor", "check_task_key", "check_run_version",
    }),
    "timeline": _TRACE_COMMON_KEYS | frozenset({
        "scope", "task_key", "run_version", "order", "sources", "limit", "cursor",
    }),
    "export": _TRACE_COMMON_KEYS | frozenset({
        "scope", "task_key", "run_version", "order", "sources", "projection_revision",
    }),
}


def _raw_query_map(handler, query) -> dict[str, list[str]]:
    raw_path = getattr(handler, "path", None)
    if isinstance(raw_path, str) and "?" in raw_path:
        from urllib.parse import parse_qs, urlsplit

        parsed = parse_qs(urlsplit(raw_path).query, keep_blank_values=True)
        return {str(k): [str(v) for v in vals] for k, vals in parsed.items()}
    if isinstance(query, dict):
        out: dict[str, list[str]] = {}
        for k, vals in query.items():
            if isinstance(vals, (list, tuple)):
                out[str(k)] = ["" if v is None else str(v) for v in vals]
            elif vals is not None:
                out[str(k)] = [str(vals)]
        return out
    return {}


def _has_task_trace_selector(qmap: dict[str, list[str]]) -> bool:
    return any(key in qmap for key in _TASK_TRACE_KEYS)


def _validate_trace_mode_keys(mode: str, qmap: dict[str, list[str]]) -> None:
    allowed = _TRACE_MODE_KEYS.get(mode)
    if allowed is None:
        raise SessionRouteError("invalid_trace_query", 400)
    unknown = set(qmap.keys()) - allowed
    if unknown:
        raise SessionRouteError("invalid_trace_query", 400)
    for key in ("project", "project_id"):
        vals = qmap.get(key)
        if vals is not None and (len(vals) != 1 or not vals[0].strip()):
            raise SessionRouteError("invalid_trace_query", 400)
    proj_vals = qmap.get("project")
    pid_vals = qmap.get("project_id")
    if proj_vals is not None and pid_vals is not None:
        if proj_vals[0].strip() != pid_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
    if proj_vals is None:
        raise SessionRouteError("invalid_trace_query", 400)


def _single_nonblank_value(
    qmap: dict[str, list[str]], key: str, *, required: bool = False, code: str = "invalid_trace_task_selector"
) -> str | None:
    vals = qmap.get(key)
    if vals is None:
        if required:
            raise SessionRouteError(code, 400)
        return None
    if len(vals) != 1:
        raise SessionRouteError(code, 400)
    text = vals[0].strip()
    if not text:
        raise SessionRouteError(code, 400)
    return text


def _parse_optional_int_param(qmap: dict[str, list[str]], key: str, *, minimum: int | None = None) -> int | None:
    vals = qmap.get(key)
    if vals is None:
        return None
    if len(vals) != 1:
        raise SessionRouteError("invalid_trace_query", 400)
    raw = vals[0].strip()
    if not raw:
        raise SessionRouteError("invalid_trace_query", 400)
    try:
        value = int(raw)
    except ValueError:
        raise SessionRouteError("invalid_trace_query", 400) from None
    if minimum is not None and value < minimum:
        raise SessionRouteError("invalid_trace_query", 400)
    return value


def _parse_task_sources(qmap: dict[str, list[str]]) -> list[str] | None:
    vals = qmap.get("sources")
    if vals is None:
        return None
    from synodx.policy.trace.trace_timeline_contract import TRACE_SOURCE_KINDS

    allowed_sources = set(TRACE_SOURCE_KINDS)
    items: list[str] = []
    for entry in vals:
        if not entry.strip():
            raise SessionRouteError("invalid_trace_query", 400)
        for part in entry.split(","):
            token = part.strip()
            if not token or token not in allowed_sources:
                raise SessionRouteError("invalid_trace_query", 400)
            items.append(token)
    return items or None


def _validate_task_trace_query(mode: str, qmap: dict[str, list[str]]) -> dict[str, object]:
    _validate_trace_mode_keys(mode, qmap)
    scope = _single_nonblank_value(qmap, "scope", required=(mode in ("timeline", "export")))
    if scope is not None and scope != "task":
        raise SessionRouteError("invalid_trace_task_selector", 400)
    task_key = _single_nonblank_value(qmap, "task_key", required=(mode in ("timeline", "export")))
    run_version = _single_nonblank_value(qmap, "run_version", required=(mode in ("timeline", "export")))
    projection_revision = _single_nonblank_value(qmap, "projection_revision", required=(mode == "export"))
    has_check_task = "check_task_key" in qmap
    has_check_run = "check_run_version" in qmap
    if has_check_task != has_check_run:
        raise SessionRouteError("invalid_trace_task_selector", 400)
    check_task_key = _single_nonblank_value(qmap, "check_task_key")
    check_run_version = _single_nonblank_value(qmap, "check_run_version")
    if check_task_key is not None and "cursor" in qmap:
        raise SessionRouteError("invalid_trace_query", 400)
    if mode == "export" and ("limit" in qmap or "cursor" in qmap):
        raise SessionRouteError("invalid_trace_query", 400)
    status_vals = qmap.get("status")
    status: str | None = None
    if status_vals is not None:
        if len(status_vals) != 1 or not status_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
        status = status_vals[0].strip()
    q_vals = qmap.get("q")
    q_text: str | None = None
    if q_vals is not None:
        if len(q_vals) != 1 or not q_vals[0].strip():
            raise SessionRouteError("invalid_trace_query", 400)
        stripped_q = q_vals[0].strip()
        if stripped_q:
            q_text = stripped_q
    order_vals = qmap.get("order")
    order: str | None = None
    if order_vals is not None:
        if len(order_vals) != 1 or order_vals[0].strip() not in ("asc", "latest"):
            raise SessionRouteError("invalid_trace_query", 400)
        order = order_vals[0].strip()
    cursor: str | None = None
    if "cursor" in qmap:
        cursor = _single_nonblank_value(qmap, "cursor", code="invalid_trace_cursor")
    limit = _parse_optional_int_param(qmap, "limit", minimum=1)
    max_limit = 100 if mode == "tasks" else 500
    if limit is not None and limit > max_limit:
        raise SessionRouteError("invalid_trace_query", 400)
    from_ms = _parse_optional_int_param(qmap, "from_ms", minimum=0)
    to_ms = _parse_optional_int_param(qmap, "to_ms", minimum=0)
    if from_ms is not None and to_ms is not None and from_ms >= to_ms:
        raise SessionRouteError("invalid_trace_query", 400)
    sources = _parse_task_sources(qmap)
    params: dict[str, object] = {}
    if scope is not None:
        params["scope"] = scope
    if task_key is not None:
        params["task_key"] = task_key
    if run_version is not None:
        params["run_version"] = run_version
    if projection_revision is not None:
        params["projection_revision"] = projection_revision
    if status is not None:
        params["status"] = status
    if q_text is not None:
        params["q"] = q_text
    if check_task_key is not None and check_run_version is not None:
        params["check_task_key"] = check_task_key
        params["check_run_version"] = check_run_version
    if cursor is not None:
        params["cursor"] = cursor
    if limit is not None:
        params["limit"] = limit
    if from_ms is not None:
        params["from_ms"] = from_ms
    if to_ms is not None:
        params["to_ms"] = to_ms
    if order is not None:
        params["order"] = order
    if sources is not None:
        params["sources"] = sources
    return params


def _trace_task_query(handler, query, selector, *, mode: str) -> dict:
    actor = _read_actor(handler)
    qmap = _raw_query_map(handler, query)
    params = _validate_task_trace_query(mode, qmap)
    try:
        root, entry, cfg, resolved_project_id = _target(handler, selector)
    except SessionRouteError as exc:
        if exc.status_code == 404:
            raise SessionRouteError("trace_task_not_found", 404) from None
        raise
    except (KeyError, LookupError, ValueError):
        raise SessionRouteError("trace_task_not_found", 404) from None
    registered_project_id = entry.get("project_id") if isinstance(entry, dict) else None
    if not registered_project_id or str(registered_project_id) != resolved_project_id:
        raise SessionRouteError("trace_task_not_found", 404)
    proj_param = _single_nonblank_value(qmap, "project", code="invalid_trace_query")
    if proj_param is not None and proj_param != resolved_project_id:
        raise SessionRouteError("invalid_trace_query", 400)
    from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks
    from synodx.policy.trace.trace_timeline_contract import TraceTaskError

    try:
        return query_trace_tasks(
            root,
            project_id=resolved_project_id,
            actor=actor,
            mode=mode,
            global_config_path=cfg.get("global_config_path"),
            **params,
        )
    except TraceTaskError as exc:
        raise SessionRouteError(exc.code, exc.status) from None


def _trace_timeline(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    return _build_timeline(handler, query, selector, actor)


def _trace_export_has_pagination(handler, query) -> bool:
    qmap = _raw_query_map(handler, query)
    for key in ("limit", "cursor"):
        vals = qmap.get(key)
        if vals is not None and any(str(v).strip() for v in vals):
            return True
    return False


def _full_trace_export_timeline(handler, query, selector, actor) -> dict:
    root, _entry, cfg, project_id = _target(handler, selector)
    effective = _effective(root, cfg)
    _limit, _cursor, sources = _parse_trace_params(query)
    order = _parse_trace_order(query)
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    from synodx.telemetry.trace import trace_lane_registry

    builder = getattr(trace_lane_registry, "build_trace_timeline_export", None)
    if callable(builder):
        timeline = builder(
            root,
            project_id=project_id,
            actor_role=role,
            effective_config=effective,
            session_ledger_path=_master_session_ledger(handler),
            plan_ledger_path=_plan_ledger_path(root),
            source_filter=sources,
            in_flight_attempts=in_flight,
            order=order,
            max_export_spans=MAX_EXPORT_SPANS,
            max_export_flows=MAX_EXPORT_FLOWS,
            global_config_path=cfg.get("global_config_path"),
        )
    else:
        timeline = _build_timeline(handler, query, selector, actor)
    return _scrub_viewer_trace_labels(timeline, role)


def _trace_export(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    role = actor.get("role") or "viewer"
    if _trace_export_has_pagination(handler, query):
        timeline = _build_timeline(handler, query, selector, actor)
    else:
        timeline = _full_trace_export_timeline(handler, query, selector, actor)
    return export_chrome_trace_json(
        timeline, actor_role=role, max_export_bytes=MAX_EXPORT_BYTES)
