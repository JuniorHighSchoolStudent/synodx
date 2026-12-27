"""Extracted submodule ``trace_timeline_export`` from ``trace_timeline_contract.py``."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping

from synodx.policy.trace.trace_timeline_constants import (
    CHROME_TRACE_FORMAT,
    TraceTimelineError,
    _SPAN_SEMANTIC_METADATA_FIELDS,
    _is_number,
)
from synodx.policy.trace.trace_timeline_redaction import redact_trace_timeline_for_viewer


def _span_event_args(span: Mapping) -> dict:
    args = {}
    for key in (
        "span_id", "track_id", "source_kind", "source_record_id", "task_id",
        "stage_id", "topology_node_id", "status", "unlinked", "label",
    ):
        if key in span:
            args[key] = copy.deepcopy(span[key])
    for key in _SPAN_SEMANTIC_METADATA_FIELDS:
        value = span.get(key)
        if isinstance(value, str) and value:
            args[key] = value
    if span.get("advisory_only") is True:
        args["advisory_only"] = True
        args["voting_weight"] = 0
    return args


def _export_track_events(tracks: list, events: list) -> None:
    for track in tracks:
        if not isinstance(track, Mapping):
            continue
        track_id = str(track.get("track_id") or "track")
        events.append({
            "name": "thread_name",
            "ph": "M",
            "pid": 1,
            "tid": track_id,
            "args": {"name": str(track.get("label") or track_id)},
        })


def _export_span_events(spans: list, events: list, endpoint_index: dict) -> None:
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        track_id = str(span.get("track_id") or "track")
        span_id = str(span.get("span_id") or "")
        ts_ms = span.get("ts_ms")
        ts_value = float(ts_ms) if _is_number(ts_ms) else 0.0
        ts_us = int(ts_value * 1000)
        name = span.get("display_title") or span.get("label") or span_id or "span"
        event = {
            "name": str(name),
            "ph": "X",
            "pid": 1,
            "tid": track_id,
            "ts": ts_us,
            "args": _span_event_args(span),
        }
        duration_ms = span.get("duration_ms")
        if duration_ms is not None and _is_number(duration_ms):
            event["dur"] = int(float(duration_ms) * 1000)
        else:
            event["ph"] = "i"
            event.pop("dur", None)
        events.append(event)
        if span_id:
            endpoint_index[span_id] = (ts_us, track_id)


def _export_marker_events(markers: list, events: list) -> None:
    for marker in markers:
        if not isinstance(marker, Mapping):
            continue
        ts_ms = marker.get("ts_ms")
        ts_value = float(ts_ms) if _is_number(ts_ms) else 0.0
        marker_id = str(marker.get("marker_id") or "")
        events.append({
            "name": str(marker.get("label") or marker_id or "marker"),
            "ph": "i",
            "pid": 1,
            "tid": str(marker.get("track_id") or "markers"),
            "ts": int(ts_value * 1000),
            "args": {
                "marker_id": marker_id,
                "severity": str(marker.get("severity") or "info"),
            },
        })


def _export_flow_events(flows: list, events: list, endpoint_index: dict) -> None:
    for flow in flows:
        if not isinstance(flow, Mapping):
            continue
        flow_id = str(flow.get("flow_id") or "")
        relation = str(flow.get("relation_type") or "")
        from_id = str(flow.get("from_endpoint_id") or "")
        to_id = str(flow.get("to_endpoint_id") or "")
        from_ts, from_tid = endpoint_index.get(from_id, (0, "flows"))
        to_ts, to_tid = endpoint_index.get(to_id, (from_ts, from_tid))
        base_args = {
            "flow_id": flow_id,
            "relation_type": relation,
            "from_endpoint_id": from_id,
            "to_endpoint_id": to_id,
            "evidence_version": str(flow.get("evidence_version") or ""),
        }
        events.append({
            "name": f"flow:{relation}",
            "cat": relation,
            "id": flow_id,
            "ph": "s",
            "pid": 1,
            "tid": from_tid,
            "ts": from_ts,
            "args": dict(base_args),
        })
        events.append({
            "name": f"flow:{relation}",
            "cat": relation,
            "id": flow_id,
            "ph": "f",
            "pid": 1,
            "tid": to_tid,
            "ts": to_ts,
            "args": dict(base_args),
        })


def _export_total_span_count(payload: Mapping, exported_span_count: int) -> int:
    pagination = payload.get("pagination")
    raw_total = (
        pagination.get("total") if isinstance(pagination, Mapping) else None
    )
    if (isinstance(raw_total, int) and not isinstance(raw_total, bool)
            and raw_total >= 0):
        return raw_total
    return exported_span_count


def _enforce_export_byte_limit(result: Mapping, max_export_bytes: object) -> None:
    if (not isinstance(max_export_bytes, int)
            or isinstance(max_export_bytes, bool)
            or max_export_bytes <= 0):
        return
    encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_export_bytes:
        raise TraceTimelineError("trace_export_too_large")


def export_chrome_trace_json(
    payload: Mapping, *, actor_role: str = "operator",
    max_export_bytes: int | None = None,
) -> dict:
    """Convert a timeline payload into Chrome Trace Event Format JSON structure."""
    if actor_role == "viewer":
        payload = redact_trace_timeline_for_viewer(payload)
    if not isinstance(payload, Mapping):
        payload = {}
    events: list[dict] = []
    endpoint_index: dict[str, tuple[int, str]] = {}
    spans = list(payload.get("spans") or [])
    flows = list(payload.get("flows") or [])
    _export_track_events(list(payload.get("tracks") or []), events)
    _export_span_events(spans, events, endpoint_index)
    _export_marker_events(list(payload.get("markers") or []), events)
    _export_flow_events(flows, events, endpoint_index)
    diagnostics = payload.get("diagnostics")
    total_span_count = _export_total_span_count(payload, len(spans))
    truncated = bool(
        total_span_count > len(spans)
        or (isinstance(diagnostics, Mapping)
            and diagnostics.get("flows_truncated") is True)
    )
    result = {
        "schema": CHROME_TRACE_FORMAT,
        "displayTimeUnit": "ms",
        "projection_revision": payload.get("projection_revision"),
        "exported_span_count": len(spans),
        "total_span_count": total_span_count,
        "exported_flow_count": len(flows),
        "truncated": truncated,
        "traceEvents": events,
    }
    _enforce_export_byte_limit(result, max_export_bytes)
    return result
