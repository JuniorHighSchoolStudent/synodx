"""Extracted submodule ``trace_task_detail_builder`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping
from synodx.policy.trace.trace_timeline_contract import (
    TRACE_TIMELINE_SCHEMA,
    summarize_task_usage_and_cost,
)
from synodx.policy.trace.trace_unified_helpers import _duration_value, _optional_valid_ms, _text
from synodx.telemetry.trace.trace_audit_hydration import (
    _trace_detail_group_fields,
    _trace_public_s5_evidence,
    _trace_task_duration_ms,
)

from synodx.telemetry.trace.trace_lane_constants import _track
from synodx.telemetry.trace.trace_task_primitives import (
    _trace_opaque_key,
    _trace_parse_ts_ms,
    _trace_task_error,
)
from synodx.telemetry.trace.trace_semantic_dirs import _trace_viewer_item
from synodx.telemetry.trace.trace_manifest_projection import (
    _trace_filter_acyclic_edges,
    _trace_merge_pending_wp_nodes,
    _trace_projection_revision,
)


def _trace_append_detail_span(
    sp: Mapping,
    idx: int,
    *,
    is_viewer: bool,
    salt: str,
    nodes: list[dict],
    spans_out: list[dict],
    track_map: dict[str, dict],
    valid_node_ids: set[str],
) -> int:
    """Project one raw span into detail nodes/spans/tracks; return 1 on node conflict."""
    span_id = _text(sp.get("span_id")) or f"span-{idx + 1}"
    node_id = _text(sp.get("node_id")) or span_id
    if node_id in valid_node_ids:
        return 1
    valid_node_ids.add(node_id)
    raw_wp = _text(sp.get("wp_id"))
    group_id, group_kind, group_label = _trace_detail_group_fields(
        sp, raw_wp, is_viewer)
    track_id = _text(sp.get("track_id")) or "default"
    label = _text(sp.get("label")) or span_id
    status = _text(sp.get("status")) or "unknown"
    ts_ms = _optional_valid_ms(sp.get("ts_ms"))
    dur_ms = _duration_value(sp.get("duration_ms"))
    if is_viewer:
        m_span_id = _trace_opaque_key("span", span_id, salt)
        m_node_id = _trace_opaque_key("node", node_id, salt)
        m_track_id = _trace_opaque_key("track", track_id, salt)
        m_group_id = _trace_opaque_key("group", group_id, salt)
        n_idx = len(nodes) + 1
        viewer_span = {
            "span_id": m_span_id,
            "node_id": m_node_id,
            "track_id": m_track_id,
            "label": f"Item {n_idx}",
            "status": status,
            "ts_ms": ts_ms,
            "duration_ms": dur_ms,
        }
        if sp.get("advisory_only") is True:
            viewer_span["advisory_only"] = True
            viewer_span["voting_weight"] = 0
        spans_out.append(viewer_span)
        nodes.append(
            {
                "node_id": m_node_id,
                "span_ids": [m_span_id],
                "label": f"Node {n_idx}",
                "status": status,
                "group_id": m_group_id,
                "group_kind": "restricted",
                "group_label": f"Group {n_idx}",
            }
        )
        track_map.setdefault(m_track_id, {"track_id": m_track_id, "label": f"Track {len(track_map) + 1}"})
        return 0
    sp_copy = dict(sp)
    sp_copy.update(
        {
            "span_id": span_id,
            "node_id": node_id,
            "track_id": track_id,
            "label": label,
            "status": status,
            "ts_ms": ts_ms,
        }
    )
    spans_out.append(sp_copy)
    node_label = _text(sp.get("display_title")) or label
    node_item: dict = {
        "node_id": node_id,
        "span_ids": [span_id],
        "label": node_label,
        "status": status,
        "group_id": group_id,
        "group_kind": group_kind,
        "group_label": group_label,
    }
    meta_keys = ("wp_id", "display_title", "role_label", "audit_verdict",
                 "stage_id", "stage_label")
    for meta_key in meta_keys:
        meta_val = _text(sp.get(meta_key))
        if meta_val is not None:
            node_item[meta_key] = meta_val
    if sp.get("advisory_only") is True:
        node_item["advisory_only"] = True
        node_item["voting_weight"] = 0
    nodes.append(node_item)
    track_map.setdefault(track_id, _track(track_id, track_id, "trace_detail"))
    return 0


def _trace_build_detail(task: Mapping, project_id: str, epoch: str, is_viewer: bool, salt: str) -> dict:
    raw_edges = [e for e in (task.get("edges") or []) if isinstance(e, Mapping)]
    raw_spans = [s for s in (task.get("spans") or []) if isinstance(s, Mapping)]
    if len(raw_spans) > 10000 or len(raw_edges) > 50000:
        raise _trace_task_error(413, "trace_scope_too_large")
    nodes: list[dict] = []
    spans_out: list[dict] = []
    track_map: dict[str, dict] = {}
    valid_node_ids: set[str] = set()
    conflicts = 0
    for idx, sp in enumerate(raw_spans):
        conflicts += _trace_append_detail_span(
            sp,
            idx,
            is_viewer=is_viewer,
            salt=salt,
            nodes=nodes,
            spans_out=spans_out,
            track_map=track_map,
            valid_node_ids=valid_node_ids,
        )
    _trace_merge_pending_wp_nodes(task, nodes, valid_node_ids, is_viewer, salt)
    return _trace_finish_detail(
        task,
        project_id,
        epoch,
        is_viewer,
        salt,
        raw_edges,
        raw_spans,
        valid_node_ids,
        conflicts,
        nodes,
        spans_out,
        track_map,
    )


def _trace_finish_detail(
    task: Mapping,
    project_id: str,
    epoch: str,
    is_viewer: bool,
    salt: str,
    raw_edges: list[Mapping],
    raw_spans: list[Mapping],
    valid_node_ids: set[str],
    conflicts: int,
    nodes: list[dict],
    spans_out: list[dict],
    track_map: dict[str, dict],
) -> dict:
    accepted_edges, estats = _trace_filter_acyclic_edges(raw_edges, valid_node_ids)
    if is_viewer:
        task_dto = _trace_viewer_item(task, project_id, salt)
        dag_edges = [
            {
                "flow_id": _trace_opaque_key("flow", e["flow_id"], salt),
                "from_endpoint_id": _trace_opaque_key("node", e["from_endpoint_id"], salt),
                "to_endpoint_id": _trace_opaque_key("node", e["to_endpoint_id"], salt),
                "relation_type": e["relation_type"],
                "state": e["state"],
                "evidence_version": "[redacted]",
            }
            for e in accepted_edges
        ]
        flows = [dict(e) for e in dag_edges]
        by_source: dict = {}
        unlinked = 0
    else:
        task_dto = {
            k: task.get(k)
            for k in (
                "task_key",
                "run_version",
                "title",
                "status",
                "started_at_ms",
                "finished_at_ms",
                "terminal_source",
                "observed_started_at_ms",
                "observed_finished_at_ms",
                "observed_duration_ms",
                "time_source",
            )
        }
        task_dto["usage_summary"] = summarize_task_usage_and_cost(spans_out)
        task_dto["duration_ms"] = _trace_task_duration_ms(
            task.get("started_at_ms"), task.get("finished_at_ms"),
            task.get("observed_duration_ms"))
        task_dto["span_count"] = len(spans_out)
        s5_evidence = _trace_public_s5_evidence(task.get("s5_evidence"))
        if s5_evidence is not None:
            task_dto["s5_evidence"] = s5_evidence
        dag_edges = accepted_edges
        flows = [dict(e) for e in accepted_edges]
        by_source = copy.deepcopy(task.get("by_source") if isinstance(task.get("by_source"), Mapping) else {})
        unlinked = sum(1 for s in raw_spans if bool(s.get("unlinked", False)))
    dag = {"nodes": nodes, "edges": dag_edges, "tentative_links": []}
    tracks = [track_map[k] for k in sorted(track_map)]
    task_diag = {
        "nodes_total": len(valid_node_ids),
        "edges_total": estats["edges_total"],
        "nodes_returned": len(nodes),
        "edges_returned": len(dag_edges),
        "truncated": False,
        "missing_endpoints": estats["missing_endpoints"],
        "duplicate_edges": estats["duplicate_edges"],
        "cycle_edges": estats["cycle_edges"],
        "conflicts": conflicts,
    }
    page_diag = {"span_count": len(spans_out), "unlinked": unlinked}
    if is_viewer:
        task_diag = {
            "nodes_total": len(nodes),
            "edges_total": len(dag_edges),
            "nodes_returned": len(nodes),
            "edges_returned": len(dag_edges),
            "truncated": False,
        }
        page_diag = {"span_count": len(spans_out)}
    diag = {"by_source": by_source, "task": task_diag, "page": page_diag}
    rev = _trace_projection_revision(epoch, task_dto, tracks, spans_out, dag, task_diag, page_diag, by_source)
    return {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": project_id,
        "visibility_epoch": epoch,
        "task": task_dto,
        "projection_revision": rev,
        "dag": dag,
        "tracks": tracks,
        "spans": spans_out,
        "flows": flows,
        "markers": [],
        "diagnostics": diag,
    }


def _trace_parse_bound_ms(value: object) -> int:
    if isinstance(value, bool) or value is None:
        raise _trace_task_error(400, "invalid_trace_query")
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num < 0:
            raise _trace_task_error(400, "invalid_trace_query")
        return int(round(num))
    parsed = _trace_parse_ts_ms(value)
    if parsed is None:
        raise _trace_task_error(400, "invalid_trace_query")
    return parsed


def _trace_encode_list_cursor(payload: Mapping) -> str:
    import base64

    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _trace_decode_list_cursor(cursor: object) -> dict:
    import base64

    text = _text(cursor)
    if not text or any(ch in text for ch in ("+", "/", "=")):
        raise _trace_task_error(400, "invalid_trace_cursor")
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise _trace_task_error(400, "invalid_trace_cursor") from exc
    if not isinstance(data, Mapping) or data.get("scope") != "tasks":
        raise _trace_task_error(400, "invalid_trace_cursor")
    return dict(data)


def _trace_list_revision(epoch: str, items: list[dict]) -> str:
    payload = {"epoch": epoch, "items": items}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"list-{hashlib.sha256(raw).hexdigest()[:16]}"
