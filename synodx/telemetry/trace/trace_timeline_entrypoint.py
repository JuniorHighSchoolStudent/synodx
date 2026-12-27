"""Extracted submodule ``trace_timeline_entrypoint`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from synodx.policy.trace.trace_timeline_contract import (
    MAX_EXPORT_FLOWS,
    MAX_EXPORT_SPANS,
    TRACE_TIMELINE_SCHEMA,
    decode_trace_cursor,
    encode_trace_cursor,
    redact_trace_timeline_for_viewer,
)

from synodx.telemetry.trace.trace_lane_collectors import TraceLaneRegistry, _normalize_source_filter
from synodx.telemetry.trace.trace_causal_flows import _pagination_limit
from synodx.telemetry.trace.trace_timeline_assembly import (
    _collect_full_trace_projection,
    _filter_flows_for_page,
    _trace_all_span_id_map,
    _trace_cross_page_flows,
    _trace_request_params,
)


def build_trace_timeline(project_root, *, project_id: str,
                         actor_role: str = "operator",
                         actor_family: str | None = None,
                         actor_seat: str | None = None,
                         effective_config=None,
                         session_ledger_path=None,
                         plan_ledger_path=None,
                         topology=None,
                         source_filter=None,
                         limit: int = 50,
                         cursor: str | None = None,
                         in_flight_attempts: int = 0,
                         registry: TraceLaneRegistry | None = None,
                         order: str = "asc",
                         global_config_path=None) -> dict:
    """Collect, normalize, paginate and optionally redact a trace timeline."""
    normalized_project_id, actor_role = _trace_request_params(
        project_id, actor_role, order)
    normalized_filter = _normalize_source_filter(source_filter)
    projection = _collect_full_trace_projection(
        project_root, project_id=normalized_project_id, actor_role=actor_role,
        actor_family=actor_family, actor_seat=actor_seat,
        effective_config=effective_config, session_ledger_path=session_ledger_path,
        plan_ledger_path=plan_ledger_path, topology=topology,
        normalized_filter=normalized_filter, in_flight_attempts=in_flight_attempts,
        registry=registry, order=order, max_flows=MAX_EXPORT_FLOWS,
        fail_on_flow_limit=False, global_config_path=global_config_path)
    tracks = projection["tracks"]
    spans = projection["spans"]
    flows = projection["flows"]
    markers = projection["markers"]
    diagnostics = projection["diagnostics"]
    source_revisions = projection["source_revisions"]
    projection_revision = projection["projection_revision"]
    filter_digest = projection["filter_digest"]
    cursor_state = decode_trace_cursor(
        cursor,
        expected_project_id=normalized_project_id,
        expected_filter_digest=filter_digest,
        expected_projection_revision=projection_revision,
        expected_source_revisions=source_revisions,
    )
    page_limit = _pagination_limit(limit)
    offset = cursor_state["offset"]
    ordered_spans = projection["ordered_spans"]
    total = len(ordered_spans)
    page = ordered_spans[offset:offset + page_limit]
    page_flows = _filter_flows_for_page(flows, page)
    cross_page_flows = _trace_cross_page_flows(flows, ordered_spans, page)
    next_offset = offset + len(page)
    next_cursor = (
        encode_trace_cursor(
            project_id=normalized_project_id,
            filter_digest=filter_digest,
            projection_revision=projection_revision,
            source_revisions=source_revisions,
            offset=next_offset,
        )
        if next_offset < total and page else None
    )
    payload = {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": normalized_project_id,
        "projection_revision": projection_revision,
        "source_revisions": source_revisions,
        "filter_digest": filter_digest,
        "tracks": tracks,
        "spans": page,
        "flows": page_flows,
        "cross_page_flows": cross_page_flows,
        "markers": markers,
        "pagination": {
            "limit": page_limit,
            "offset": offset,
            "total": total,
            "total_flows": projection["total_available_flows"],
            "cross_page_flow_count": len(cross_page_flows),
            "next_cursor": next_cursor,
            "drifted": cursor_state["drifted"],
            "drift_reason": cursor_state["drift_reason"],
        },
        "diagnostics": diagnostics,
    }
    if actor_role == "viewer":
        all_span_id_map = _trace_all_span_id_map(ordered_spans)
        return redact_trace_timeline_for_viewer(
            payload, all_span_id_map=all_span_id_map)
    return payload


def build_trace_timeline_export(
    project_root, *, project_id: str,
    actor_role: str = "operator",
    actor_family: str | None = None,
    actor_seat: str | None = None,
    effective_config=None,
    session_ledger_path=None,
    plan_ledger_path=None,
    topology=None,
    source_filter=None,
    in_flight_attempts: int = 0,
    registry: TraceLaneRegistry | None = None,
    order: str = "asc",
    max_export_spans: int = MAX_EXPORT_SPANS,
    max_export_flows: int = MAX_EXPORT_FLOWS,
    global_config_path=None,
) -> dict:
    """Build a complete export projection enforcing span, flow and byte limits."""
    normalized_project_id, actor_role = _trace_request_params(
        project_id, actor_role, order)
    normalized_filter = _normalize_source_filter(source_filter)
    projection = _collect_full_trace_projection(
        project_root, project_id=normalized_project_id, actor_role=actor_role,
        actor_family=actor_family, actor_seat=actor_seat,
        effective_config=effective_config, session_ledger_path=session_ledger_path,
        plan_ledger_path=plan_ledger_path, topology=topology,
        normalized_filter=normalized_filter, in_flight_attempts=in_flight_attempts,
        registry=registry, order=order, max_spans=max_export_spans,
        max_flows=max_export_flows, fail_on_flow_limit=True,
        global_config_path=global_config_path)
    ordered_spans = projection["ordered_spans"]
    flows = projection["flows"]
    total = len(ordered_spans)
    payload = {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": normalized_project_id,
        "projection_revision": projection["projection_revision"],
        "source_revisions": projection["source_revisions"],
        "filter_digest": projection["filter_digest"],
        "tracks": projection["tracks"],
        "spans": ordered_spans,
        "flows": flows,
        "cross_page_flows": [],
        "markers": projection["markers"],
        "pagination": {
            "limit": total,
            "offset": 0,
            "total": total,
            "total_flows": projection["total_available_flows"],
            "cross_page_flow_count": 0,
            "next_cursor": None,
            "drifted": False,
            "drift_reason": None,
        },
        "diagnostics": projection["diagnostics"],
    }
    if actor_role == "viewer":
        all_span_id_map = _trace_all_span_id_map(ordered_spans)
        return redact_trace_timeline_for_viewer(
            payload, all_span_id_map=all_span_id_map)
    return payload
