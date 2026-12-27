"""Extracted submodule ``trace_timeline_assembly`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics.dispatch_analytics import read_dispatch_telemetry_records
from synodx.policy.trace.trace_timeline_contract import (
    MAX_EXPORT_FLOWS,
    TRACE_TIMELINE_SCHEMA,
    TraceTimelineError,
    span_sort_key,
)
from synodx.policy.trace.trace_unified_helpers import _number, _text

from synodx.telemetry.trace.trace_lane_constants import _SEMANTIC_RECENT_TARGET_LIMIT, _record_ts_ms
from synodx.telemetry.trace.trace_dispatch_collector import _dispatch_project_aliases
from synodx.telemetry.trace.trace_semantic_dirs import _load_semantic_work_package_catalog
from synodx.telemetry.trace.trace_lane_collectors import (
    TraceLaneRegistry,
    _active_plugins,
    default_trace_lane_registry,
)
from synodx.telemetry.trace.trace_flow_normalization import (
    _canonical_digest,
    _collect_plugins,
    _dedupe_spans,
    _dedupe_tracks,
    _mark_flows_truncated,
    _sort_flows,
    _sort_markers,
)
from synodx.telemetry.trace.trace_causal_flows import (
    _derive_causal_flows,
    _latest_span_sort_key,
    _normalize_in_flight,
    _source_revisions,
    _timeline_project_aliases,
)


def _semantic_target_completion_ms(record: Mapping) -> float:
    ts = _record_ts_ms(record)
    value = float(ts) if _number(ts) else 0.0
    duration = record.get("duration_ms")
    if _number(duration) and float(duration) > 0:
        value += float(duration)
    return value


def _recent_semantic_target_records(records: object, limit: int) -> list:
    pairs = [
        (index, record) for index, record in enumerate(records or ())
        if isinstance(record, Mapping)
    ]
    pairs.sort(
        key=lambda item: (_semantic_target_completion_ms(item[1]), item[0]),
        reverse=True)
    return [record for _index, record in pairs[:limit]]


def _semantic_catalog_targets(context: Mapping) -> tuple[set, set, set]:
    """Collect high-priority target ids only from recent active spans."""
    dispatch_ids: set[str] = set()
    plan_ids: set[str] = set()
    slice_ids: set[str] = set()
    try:
        snapshot = read_dispatch_telemetry_records(
            context["project_root"], project_id=context["project_id"],
            include_watched_exec=True,
            project_id_aliases=_dispatch_project_aliases(context))
        recent = _recent_semantic_target_records(
            snapshot.get("records") or (),
            _SEMANTIC_RECENT_TARGET_LIMIT)
        for record in recent:
            dispatch_id = _text(record.get("dispatch_id"))
            if dispatch_id:
                dispatch_ids.add(dispatch_id)
            for key in ("slice_id", "plan_id"):
                value = _text(record.get(key))
                if value:
                    (slice_ids if key == "slice_id" else plan_ids).add(value)
    except (OSError, ValueError, RuntimeError):
        pass
    return dispatch_ids, plan_ids, slice_ids


def _timeline_context(project_root, project_id: str, actor_role: str,
                      actor_family: str | None, actor_seat: str | None,
                      effective_config, session_ledger_path, plan_ledger_path,
                      topology, normalized_filter: list[str] | None,
                      in_flight_attempts: int = 0,
                      global_config_path=None) -> dict:
    context = {
        "project_root": Path(project_root),
        "project_id": project_id,
        "actor_role": actor_role,
        "actor_family": actor_family,
        "actor_seat": actor_seat,
        "effective_config": effective_config,
        "session_ledger_path": session_ledger_path,
        "plan_ledger_path": plan_ledger_path,
        "topology": topology,
        "source_filter": normalized_filter,
        "in_flight_attempts": _normalize_in_flight(in_flight_attempts),
        "global_config_path": global_config_path,
    }
    targets = _semantic_catalog_targets(context)
    context["semantic_catalog"] = _load_semantic_work_package_catalog(
        context["project_root"],
        target_dispatch_ids=targets[0],
        target_plan_ids=targets[1],
        target_slice_ids=targets[2])
    return context


def _sort_spans_for_order(spans: list[dict], order: str) -> list[dict]:
    if order == "latest":
        return sorted(spans, key=_latest_span_sort_key)
    return sorted(spans, key=span_sort_key)


def _filter_flows_for_page(flows: list[dict], page: list[dict]) -> list[dict]:
    page_ids = {str(span.get("span_id")) for span in page}
    return [
        flow for flow in flows
        if str(flow.get("from_endpoint_id")) in page_ids
        and str(flow.get("to_endpoint_id")) in page_ids
    ]


def _build_filter_digest(actor_role: str, actor_family: str | None,
                         actor_seat: str | None,
                         normalized_filter: list[str] | None,
                         order: str) -> str:
    payload = {
        "actor_role": actor_role,
        "actor_family": actor_family,
        "actor_seat": actor_seat,
        "source_filter": normalized_filter,
    }
    if order != "asc":
        payload["order"] = order
    return _canonical_digest(payload)


def _trace_all_span_id_map(spans: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for span in spans:
        raw = _text(span.get("span_id"))
        if not raw:
            continue
        if span.get("source_kind") == "plan_review" and raw.startswith("plan:"):
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
            mapping[raw] = f"plan-v:{digest}"
        else:
            mapping[raw] = raw
    return mapping


def _trace_cross_page_flows(
    flows: list[dict], ordered_spans: list[dict], page: list[dict],
) -> list[dict]:
    visible_ids = {
        str(span.get("span_id")) for span in ordered_spans
        if span.get("span_id")
    }
    page_ids = {
        str(span.get("span_id")) for span in page if span.get("span_id")
    }
    out: list[dict] = []
    for flow in flows:
        src = str(flow.get("from_endpoint_id"))
        dst = str(flow.get("to_endpoint_id"))
        if src not in visible_ids or dst not in visible_ids:
            continue
        src_in = src in page_ids
        dst_in = dst in page_ids
        if src_in == dst_in:
            continue
        item = dict(flow)
        item["from_in_page"] = src_in
        item["to_in_page"] = dst_in
        out.append(item)
    return out


def _collect_full_trace_projection(
    project_root, *, project_id: str, actor_role: str,
    actor_family: str | None = None,
    actor_seat: str | None = None,
    effective_config=None,
    session_ledger_path=None,
    plan_ledger_path=None,
    topology=None,
    normalized_filter: list[str] | None = None,
    in_flight_attempts: int = 0,
    registry: TraceLaneRegistry | None = None,
    order: str = "asc",
    max_spans: int | None = None,
    max_flows: int = MAX_EXPORT_FLOWS,
    fail_on_flow_limit: bool = False,
    global_config_path=None,
) -> dict:
    registry = registry if registry is not None else default_trace_lane_registry()
    active_plugins = _active_plugins(registry.list_plugins(), normalized_filter)
    context = _timeline_context(
        project_root, project_id, actor_role, actor_family,
        actor_seat, effective_config, session_ledger_path, plan_ledger_path,
        topology, normalized_filter, in_flight_attempts,
        global_config_path=global_config_path)
    collected = _collect_plugins(
        registry, active_plugins, context,
        max_flows=max_flows, fail_on_flow_limit=fail_on_flow_limit)
    tracks = _dedupe_tracks(collected["tracks"])
    spans = _dedupe_spans(collected["spans"])
    if max_spans is not None and len(spans) > max_spans:
        raise TraceTimelineError("trace_export_too_large")
    diagnostics = collected["diagnostics"]
    plan_meta = (collected.get("meta") or {}).get("plan_ledger") or {}
    project_aliases = _timeline_project_aliases(context)
    plugin_flows = collected["flows"]
    plugin_total_available = collected["plugin_total_available"]
    if plugin_total_available > max_flows:
        if fail_on_flow_limit:
            raise TraceTimelineError("trace_export_too_large")
        _mark_flows_truncated(diagnostics)
        remaining_budget = 0
    else:
        remaining_budget = max(0, max_flows - plugin_total_available)
    causal_stats: dict = {}
    causal_flows = _derive_causal_flows(
        spans, plan_meta, diagnostics, project_aliases,
        limit=remaining_budget, fail_on_flow_limit=fail_on_flow_limit,
        stats=causal_stats, exclude_keys=collected["plugin_flow_keys"])
    total_available_flows = plugin_total_available + causal_stats.get(
        "total", len(causal_flows))
    flows = _sort_flows(plugin_flows + causal_flows)
    markers = _sort_markers(collected["markers"])
    source_revisions = _source_revisions(spans, markers)
    projection_revision = _canonical_digest({
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": project_id,
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": markers,
        "diagnostics": diagnostics,
    })
    filter_digest = _build_filter_digest(
        actor_role, actor_family, actor_seat, normalized_filter, order)
    ordered_spans = _sort_spans_for_order(spans, order)
    return {
        "tracks": tracks,
        "spans": spans,
        "ordered_spans": ordered_spans,
        "flows": flows,
        "total_available_flows": total_available_flows,
        "markers": markers,
        "diagnostics": diagnostics,
        "source_revisions": source_revisions,
        "projection_revision": projection_revision,
        "filter_digest": filter_digest,
    }


def _trace_request_params(
    project_id: object, actor_role: object, order: object,
) -> tuple[str, str]:
    normalized_project_id = _text(project_id)
    if normalized_project_id is None:
        raise TraceTimelineError("invalid_project_id")
    if order not in ("asc", "latest"):
        raise TraceTimelineError("invalid_trace_order")
    role = actor_role if isinstance(actor_role, str) and actor_role else "operator"
    return normalized_project_id, role
