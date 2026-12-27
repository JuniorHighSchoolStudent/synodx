"""Extracted submodule ``trace_task_graph_export`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping

from synodx.policy.trace.trace_timeline_constants import (
    CHROME_TRACE_FORMAT,
    TRACE_TASK_TIMELINE_SCHEMA,
    _TASK_STATUSES,
    _VIEWER_TASK_EDGE_FIELDS,
    _VIEWER_TASK_NODE_FIELDS,
    _VIEWER_TRACK_FIELDS,
    _is_valid_timestamp,
    _keep_mapping_fields,
    _task_fail,
    _text,
)
from synodx.policy.trace.trace_timeline_usage import _viewer_task_span_projection
from synodx.policy.trace.trace_timeline_export import (
    _export_flow_events,
    _export_span_events,
    _export_track_events,
)
from synodx.policy.trace.trace_task_graph_query import (
    _build_node_timed_span_map,
    _decode_task_cursor,
    _derive_page_flows,
    _encode_task_cursor,
    _extract_task_identity,
    _filter_task_spans,
    _normalize_task_dag,
    _task_span_sort_key,
    _validate_task_detail_size,
    _validate_task_order_and_limit,
    _validate_task_role_and_filters,
)


def _viewer_task_payload(task: Mapping) -> dict:
    status = task.get("status")
    return {
        "task_key": task.get("task_key"),
        "run_version": task.get("run_version"),
        "title": task.get("title"),
        "status": status if status in _TASK_STATUSES else "unknown",
        "started_at_ms": task.get("started_at_ms"),
        "finished_at_ms": task.get("finished_at_ms"),
        "terminal_source": None,
    }


def _viewer_task_diagnostics(
    diag: Mapping, page_span_count: int, nodes_total: int, edges_total: int, truncated: bool
) -> dict:
    _ = diag
    return {
        "by_source": {},
        "task": {
            "nodes_total": nodes_total,
            "edges_total": edges_total,
            "nodes_returned": nodes_total,
            "edges_returned": edges_total,
            "truncated": bool(truncated),
        },
        "page": {"span_count": page_span_count},
    }


def _project_task_response(
    detail: Mapping,
    *,
    role: str,
    nodes: list[dict],
    edges: list[dict],
    tentative: list[dict],
    page_spans: list[dict],
    page_flows: list[dict],
    pagination: dict,
    sources: tuple[str, ...],
) -> dict:
    raw_diag = detail.get("diagnostics") if isinstance(detail.get("diagnostics"), Mapping) else {}
    if role == "viewer":
        tracks = [
            _keep_mapping_fields(t, _VIEWER_TRACK_FIELDS)
            for t in (detail.get("tracks") or [])
            if isinstance(t, Mapping)
        ]
        spans = [_viewer_task_span_projection(s) for s in page_spans]
        proj_nodes = [_keep_mapping_fields(n, _VIEWER_TASK_NODE_FIELDS) for n in nodes]
        proj_edges = [_keep_mapping_fields(e, _VIEWER_TASK_EDGE_FIELDS) for e in edges]
        flows = [{**f, "evidence_version": "[redacted]"} for f in page_flows]
        markers: list[dict] = []
        tentative_out: list[dict] = []
        task_out = _viewer_task_payload(detail.get("task") or {})
        diag_out = _viewer_task_diagnostics(
            raw_diag, len(spans), len(proj_nodes), len(proj_edges), bool(pagination.get("drifted", False))
        )
    else:
        tracks = [copy.deepcopy(dict(t)) for t in (detail.get("tracks") or []) if isinstance(t, Mapping)]
        spans = page_spans
        proj_nodes = nodes
        proj_edges = edges
        flows = page_flows
        markers = [copy.deepcopy(dict(m)) for m in (detail.get("markers") or []) if isinstance(m, Mapping)]
        tentative_out = tentative
        task_out = copy.deepcopy(dict(detail.get("task") or {}))
        diag_out = copy.deepcopy(dict(raw_diag))
        diag_out["page"] = {
            "span_count": len(spans),
            "unlinked": sum(1 for s in spans if bool(s.get("unlinked", False))),
        }
    return {
        "schema": TRACE_TASK_TIMELINE_SCHEMA,
        "project_id": detail.get("project_id"),
        "visibility_epoch": detail.get("visibility_epoch"),
        "task": task_out,
        "projection_revision": detail.get("projection_revision"),
        "dag": {
            "nodes": [n for n in proj_nodes if n is not None],
            "edges": [e for e in proj_edges if e is not None],
            "tentative_links": tentative_out,
        },
        "tracks": [t for t in tracks if t is not None],
        "spans": [s for s in spans if s is not None],
        "flows": flows,
        "markers": markers,
        "pagination": pagination,
        "diagnostics": diag_out,
    }


def paginate_trace_task_graph(
    detail: Mapping,
    *,
    limit: int = 50,
    order: str = "asc",
    cursor: str | None = None,
    actor_role: str = "owner",
    source_filter: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Paginate a merged task-graph detail payload while keeping full DAG and same-page flows."""
    _validate_task_detail_size(detail)
    role, sources = _validate_task_role_and_filters(actor_role, source_filter)
    order_val, limit_val = _validate_task_order_and_limit(order, limit)
    assert limit_val is not None
    identity = _extract_task_identity(detail)
    nodes, edges, tentative = _normalize_task_dag(detail)
    filtered_spans = _filter_task_spans(list(detail.get("spans") or []), sources)
    ordered_spans = sorted(filtered_spans, key=lambda s: _task_span_sort_key(s, order_val))
    offset = _decode_task_cursor(
        cursor, identity, role=role, sources=sources, limit=limit_val, order=order_val
    )
    total = len(ordered_spans)
    if offset != 0 and offset >= total:
        _task_fail(400, "invalid_trace_cursor")
    page_spans = ordered_spans[offset : offset + limit_val]
    has_more = (offset + limit_val) < total
    next_cursor = (
        _encode_task_cursor(
            identity, role=role, sources=sources, limit=limit_val, order=order_val, offset=offset + limit_val
        )
        if has_more
        else None
    )
    all_spans_by_id = {str(s.get("span_id")): s for s in ordered_spans if s.get("span_id")}
    page_flows = _derive_page_flows(edges, nodes, page_spans, all_spans_by_id)
    pagination = {
        "limit": limit_val,
        "offset": offset,
        "total": total,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "drifted": False,
        "drift_reason": None,
    }
    return _project_task_response(
        detail,
        role=role,
        nodes=nodes,
        edges=edges,
        tentative=tentative,
        page_spans=page_spans,
        page_flows=page_flows,
        pagination=pagination,
        sources=sources,
    )


def export_chrome_trace_from_task_graph(
    detail: Mapping,
    *,
    projection_revision: str,
    order: str = "asc",
    actor_role: str = "owner",
    source_filter: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Export Chrome Trace JSON from a task-graph detail payload using DAG edges."""
    _validate_task_detail_size(detail)
    role, sources = _validate_task_role_and_filters(actor_role, source_filter)
    order_val, _ = _validate_task_order_and_limit(order, None)
    identity = _extract_task_identity(detail)
    req_rev = _text(projection_revision)
    if not req_rev:
        _task_fail(400, "invalid_trace_query")
    if req_rev != identity["projection_revision"]:
        _task_fail(409, "trace_projection_drift")
    nodes, edges, _ = _normalize_task_dag(detail)
    filtered_spans = _filter_task_spans(list(detail.get("spans") or []), sources)
    ordered_spans = sorted(filtered_spans, key=lambda s: _task_span_sort_key(s, order_val))
    spans_by_id = {str(s.get("span_id")): s for s in ordered_spans if s.get("span_id")}
    node_timed_span = _build_node_timed_span_map(nodes, spans_by_id)
    events: list[dict] = []
    endpoint_index: dict[str, tuple[int, str]] = {}
    tracks = [
        {"track_id": str(t.get("track_id")), "label": str(t.get("label") or t.get("track_id"))}
        for t in (detail.get("tracks") or [])
        if isinstance(t, Mapping)
    ]
    _export_track_events(tracks, events)
    timed_spans: list[dict] = []
    untimed_count = 0
    for span in ordered_spans:
        if not _is_valid_timestamp(span.get("ts_ms")):
            untimed_count += 1
            continue
        if role == "viewer":
            projected = _viewer_task_span_projection(span)
            if projected is not None:
                timed_spans.append(projected)
        else:
            timed_spans.append(span)
    _export_span_events(timed_spans, events, endpoint_index)
    export_flows = []
    unexported_edges = 0
    for edge in edges:
        if edge.get("state") != "satisfied":
            unexported_edges += 1
            continue
        src = node_timed_span.get(str(edge.get("from_endpoint_id") or ""))
        dst = node_timed_span.get(str(edge.get("to_endpoint_id") or ""))
        if src and dst:
            export_flows.append(
                {
                    "flow_id": str(edge.get("flow_id") or ""),
                    "relation_type": str(edge.get("relation_type") or ""),
                    "from_endpoint_id": src,
                    "to_endpoint_id": dst,
                    "evidence_version": "[redacted]"
                    if role == "viewer"
                    else str(edge.get("evidence_version") or ""),
                }
            )
        else:
            unexported_edges += 1
    _export_flow_events(export_flows, events, endpoint_index)
    result = {
        "schema": CHROME_TRACE_FORMAT,
        "displayTimeUnit": "ms",
        "visibility_epoch": identity["visibility_epoch"],
        "task_scope": {
            "project_id": identity["project_id"],
            "task_key": identity["task_key"],
            "run_version": identity["run_version"],
            "projection_revision": identity["projection_revision"],
            "sources": [] if role == "viewer" else list(sources),
            "order": order_val,
            "counts": {
                "spans": len(timed_spans),
                "untimed": untimed_count,
                "nodes": len(nodes),
                "edges": len(edges),
                "flows": len(export_flows),
                "unexported_edges": unexported_edges,
            },
        },
        "traceEvents": events,
    }
    _validate_task_detail_size(result)
    return result
