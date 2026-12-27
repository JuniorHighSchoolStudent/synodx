"""Extracted submodule ``trace_task_graph_query`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import base64
import copy
import json
import re
from collections.abc import Mapping

from synodx.policy.trace.trace_timeline_constants import (
    TraceTaskError,
    _TASK_CURSOR_SCHEMA,
    _TASK_MAX_BYTES,
    _TASK_MAX_EDGES,
    _TASK_MAX_LIMIT,
    _TASK_MAX_NODES,
    _is_valid_timestamp,
    _task_fail,
    _text,
)


def _validate_task_detail_size(detail: Mapping) -> None:
    if isinstance(detail, Mapping) and len(detail.get("spans") or []) > 10000:
        _task_fail(413, "trace_scope_too_large")
    try:
        encoded = json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception:
        _task_fail(400, "invalid_trace_query")
    if len(encoded) > _TASK_MAX_BYTES:
        _task_fail(413, "trace_scope_too_large")


def _validate_task_role_and_filters(actor_role: object, source_filter: object) -> tuple[str, tuple[str, ...]]:
    role = _text(actor_role)
    if role not in ("owner", "operator", "viewer"):
        _task_fail(400, "invalid_trace_query")
    if source_filter is None:
        return role, ()
    if role == "viewer":
        _task_fail(400, "invalid_trace_query")
    if isinstance(source_filter, str) or not isinstance(source_filter, (list, tuple, set, frozenset)):
        _task_fail(400, "invalid_trace_query")
    cleaned: list[str] = []
    for item in source_filter:
        val = _text(item)
        if val is None:
            _task_fail(400, "invalid_trace_query")
        cleaned.append(val)
    return role, tuple(sorted(set(cleaned)))


def _validate_task_order_and_limit(order: object, limit: object | None) -> tuple[str, int | None]:
    order_text = _text(order)
    if order_text not in ("asc", "latest"):
        _task_fail(400, "invalid_trace_query")
    if limit is None:
        return order_text, None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > _TASK_MAX_LIMIT:
        _task_fail(400, "invalid_trace_query")
    return order_text, limit


def _extract_task_identity(detail: Mapping) -> dict[str, str]:
    if not isinstance(detail, Mapping):
        _task_fail(400, "invalid_trace_task_selector")
    project_id = _text(detail.get("project_id"))
    task = detail.get("task")
    if not isinstance(task, Mapping):
        _task_fail(400, "invalid_trace_task_selector")
    task_key = _text(task.get("task_key"))
    run_version = _text(task.get("run_version"))
    projection_revision = _text(detail.get("projection_revision"))
    visibility_epoch = _text(detail.get("visibility_epoch"))
    if not project_id or not task_key or not run_version or not projection_revision or not visibility_epoch:
        _task_fail(400, "invalid_trace_task_selector")
    return {
        "project_id": project_id,
        "task_key": task_key,
        "run_version": run_version,
        "projection_revision": projection_revision,
        "visibility_epoch": visibility_epoch,
    }


def _task_span_end_ms(span: Mapping) -> float | None:
    for key in ("finished_ts_ms", "end_ts_ms", "finished_at_ms"):
        val = span.get(key)
        if _is_valid_timestamp(val):
            return float(val)
    ts_ms = span.get("ts_ms")
    dur = span.get("duration_ms")
    if _is_valid_timestamp(ts_ms) and _is_valid_timestamp(dur):
        return float(ts_ms) + float(dur)
    return None


def _task_span_sort_key(span: Mapping, order: str) -> tuple:
    span_id = str(span.get("span_id") or "")
    if order == "asc":
        ts_ms = span.get("ts_ms")
        if _is_valid_timestamp(ts_ms):
            return (0, float(ts_ms), span_id)
        return (1, 0.0, span_id)
    end_ms = _task_span_end_ms(span)
    if end_ms is not None:
        return (0, -end_ms, span_id)
    return (1, 0.0, span_id)


def _filter_task_spans(spans: list, sources: tuple[str, ...]) -> list[dict]:
    out: list[dict] = []
    for raw in spans:
        if not isinstance(raw, Mapping):
            continue
        if sources:
            kind = str(raw.get("source_kind") or "")
            track = str(raw.get("track_id") or "")
            if kind not in sources and track not in sources:
                continue
        out.append(copy.deepcopy(dict(raw)))
    return out


def _normalize_task_dag(detail: Mapping) -> tuple[list[dict], list[dict], list[dict]]:
    dag = detail.get("dag")
    if not isinstance(dag, Mapping):
        _task_fail(400, "invalid_trace_query")
    raw_nodes = dag.get("nodes")
    raw_edges = dag.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        _task_fail(400, "invalid_trace_query")
    if len(raw_nodes) > _TASK_MAX_NODES or len(raw_edges) > _TASK_MAX_EDGES:
        _task_fail(413, "trace_scope_too_large")
    nodes = [copy.deepcopy(dict(n)) for n in raw_nodes if isinstance(n, Mapping)]
    edges = [copy.deepcopy(dict(e)) for e in raw_edges if isinstance(e, Mapping)]
    tentative = [copy.deepcopy(dict(t)) for t in (dag.get("tentative_links") or []) if isinstance(t, Mapping)]
    return nodes, edges, tentative


def _encode_task_cursor(
    identity: Mapping[str, str], *, role: str, sources: tuple[str, ...], limit: int, order: str, offset: int
) -> str:
    payload = {
        "schema": _TASK_CURSOR_SCHEMA,
        "role": role,
        "project_id": identity["project_id"],
        "task_key": identity["task_key"],
        "run_version": identity["run_version"],
        "visibility_epoch": identity["visibility_epoch"],
        "projection_revision": identity["projection_revision"],
        "sources": list(sources),
        "limit": limit,
        "order": order,
        "offset": int(offset),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_task_cursor(
    cursor: str | None,
    identity: Mapping[str, str],
    *,
    role: str,
    sources: tuple[str, ...],
    limit: int,
    order: str,
) -> int:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or not cursor.strip():
        _task_fail(400, "invalid_trace_cursor")
    if not re.fullmatch(r"[A-Za-z0-9_-]+=*", cursor):
        _task_fail(400, "invalid_trace_cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != cursor.rstrip("="):
            _task_fail(400, "invalid_trace_cursor")
        payload = json.loads(raw.decode("utf-8"))
    except TraceTaskError:
        raise
    except Exception:
        _task_fail(400, "invalid_trace_cursor")
    if not isinstance(payload, dict) or payload.get("schema") != _TASK_CURSOR_SCHEMA:
        _task_fail(400, "invalid_trace_cursor")
    offset = payload.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        _task_fail(400, "invalid_trace_cursor")
    for key in ("role", "project_id", "task_key", "run_version", "visibility_epoch", "order"):
        if payload.get(key) != (role if key == "role" else identity.get(key) if key != "order" else order):
            _task_fail(400, "invalid_trace_cursor")
    if payload.get("sources") != list(sources) or payload.get("limit") != limit:
        _task_fail(400, "invalid_trace_cursor")
    if payload.get("projection_revision") != identity["projection_revision"]:
        _task_fail(409, "trace_projection_drift")
    if offset % limit != 0:
        _task_fail(400, "invalid_trace_cursor")
    return offset


def _build_node_timed_span_map(nodes: list[dict], spans_by_id: dict[str, dict]) -> dict[str, str | None]:
    mapping: dict[str, str | None] = {}
    for node in nodes:
        node_id = _text(node.get("node_id"))
        if not node_id:
            continue
        span_ids = node.get("span_ids")
        if not isinstance(span_ids, list):
            mapping[node_id] = None
            continue
        timed = [
            sid
            for sid in span_ids
            if isinstance(sid, str)
            and sid in spans_by_id
            and _is_valid_timestamp(spans_by_id[sid].get("ts_ms"))
        ]
        mapping[node_id] = timed[0] if len(timed) == 1 else None
    return mapping


def _derive_page_flows(
    edges: list[dict], nodes: list[dict], page_spans: list[dict], all_spans_by_id: dict[str, dict]
) -> list[dict]:
    page_ids = {str(s.get("span_id")) for s in page_spans if s.get("span_id")}
    node_timed_span = _build_node_timed_span_map(nodes, all_spans_by_id)
    flows: list[dict] = []
    for edge in edges:
        if edge.get("state") != "satisfied":
            continue
        src = node_timed_span.get(str(edge.get("from_endpoint_id") or ""))
        dst = node_timed_span.get(str(edge.get("to_endpoint_id") or ""))
        if src and dst and src in page_ids and dst in page_ids:
            flows.append(
                {
                    "flow_id": str(edge.get("flow_id") or ""),
                    "relation_type": str(edge.get("relation_type") or ""),
                    "from_endpoint_id": src,
                    "to_endpoint_id": dst,
                    "evidence_version": str(edge.get("evidence_version") or ""),
                }
            )
    return flows
