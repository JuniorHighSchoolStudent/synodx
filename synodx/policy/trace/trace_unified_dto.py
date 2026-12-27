"""Layer 2: unified Chrome Tracing semantic DTO and scheduling-evidence/1 projection."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any
from synodx.policy.trace.trace_timeline_contract import (
    TRACE_SOURCE_KINDS,
    sanitize_scheduling_reason_code,
)
from synodx.policy.trace.trace_unified_helpers import (
    SCHEDULING_EVIDENCE_MAX_BYTES,
    SCHEDULING_EVIDENCE_SCHEMA,
    _BEARER_RE,
    _FALLBACK_TITLES,
    _INTERNAL_ID_RE,
    _LOWER_SOURCE_KINDS,
    _POSIX_PATH_RE,
    _SK_SECRET_RE,
    _STATUS_BADGE_MAP,
    _TEMPLATE_TITLE_PREFIX_RE,
    _TITLE_PRIORITY,
    _URL_SECRET_RE,
    _WIN_PATH_RE,
    _clean_optional_str,
    _clean_semantic_text,
    _compact_rejected_summary,
    _fallback_semantic_title,
    _first_semantic_title,
    _is_rejected_title,
    _is_valid_ts,
    _json_size_bytes,
    _owner_lane_label,
    _sequence_items,
    _shrink_scheduling_evidence,
    _status_badge,
    _strip_template_title_prefix,
    _text,
    _truncate_text,
    _unsatisfied_depends_on_flows,
    project_scheduling_evidence,
    resolve_semantic_title,
)

from synodx.policy.trace.trace_unified_dto_schema import (
    TRACE_UNIFIED_SCHEMA,
    _CANONICAL_STAGE_IDS,
    _CANONICAL_STAGE_META,
    _CONTROLLED_ROLE_LANE_LABELS,
    _EMPTY_STATE_DEFAULT,
    _EVIDENCE_REF_KEYS,
    _lookup_explicit_scheduling,
    _mapped_role_value,
    _opaque_id,
    _opt_int,
    _project_pagination,
    _project_task_item,
    _project_token_usage,
    _redact_raw_ids,
    _span_dispatch_id,
    TRACE_TASKS_UNIFIED_SCHEMA,
    project_unified_trace_tasks,
)
from synodx.policy.trace.trace_unified_dto_builders import (
    _dag_group_map,
    _derive_task_cross_page_flows,
    _ensure_stage,
    _explicit_stage_meta,
    _project_flows,
    _resolve_stage,
)

from synodx.policy.trace import (
    trace_unified_dto_schema as _trace_unified_dto_schema,
    trace_unified_dto_builders as _trace_unified_dto_builders,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _build_stage_layout(payload: Mapping[str, Any], raw_spans: Sequence[Mapping[str, Any]], tracks: Sequence[Mapping[str, Any]],
                        *, project_id: str, viewer: bool) -> tuple[list[dict[str, Any]], list[dict[str, str | None]]]:
    explicit = _explicit_stage_meta(payload)
    dag_groups = _dag_group_map(payload)
    track_map: dict[str, Mapping[str, Any]] = {}
    for track in tracks:
        key = _text(track.get("track_id")) or _text(track.get("lane_id"))
        if key is not None:
            track_map[key] = track
    stages: dict[str | None, dict[str, Any]] = {}
    span_keys: list[tuple[str | None, str]] = []
    for idx, span in enumerate(raw_spans):
        raw_lane = _text(span.get("lane_id")) or _text(span.get("track_id")) or "default-lane"
        track = track_map.get(raw_lane)
        raw_stage, owner_label, explicit_order = _resolve_stage(span, track, explicit, dag_groups)
        entry = _ensure_stage(stages, raw_stage, owner_label, explicit_order, idx)
        span_keys.append((raw_stage, raw_lane))
        controlled = _mapped_role_value(span, _CONTROLLED_ROLE_LANE_LABELS)
        lane = entry["lanes"].get(raw_lane)
        if lane is None:
            entry["lanes"][raw_lane] = {"track": track, "controlled": controlled}
        elif lane["controlled"] is None and controlled is not None:
            lane["controlled"] = controlled
    used = {key for entry in stages.values() for key in entry["lanes"]}
    for idx, track in enumerate(tracks):
        key = _text(track.get("track_id")) or _text(track.get("lane_id"))
        if key is None or key in used:
            continue
        raw_stage, owner_label, explicit_order = _resolve_stage(track, None, explicit, {})
        entry = _ensure_stage(stages, raw_stage, owner_label, explicit_order, len(raw_spans) + idx)
        entry["lanes"].setdefault(key, {"track": track, "controlled": _mapped_role_value(track, _CONTROLLED_ROLE_LANE_LABELS)})
        used.add(key)
    ordered = sorted(stages.values(), key=lambda entry: (entry["order"], entry["first"]))
    stage_tracks: list[dict[str, Any]] = []
    stage_ids: dict[str | None, str | None] = {}
    lane_ids: dict[str, str] = {}
    for entry in ordered:
        raw_id = entry["raw_id"]
        if viewer and raw_id is not None:
            if raw_id in _CANONICAL_STAGE_IDS:
                out_id, out_label = raw_id, _CANONICAL_STAGE_META[raw_id][0]
            else:
                out_id, out_label = _opaque_id(project_id, "stage", raw_id), "执行时间线"
        else:
            out_id, out_label = raw_id, ("执行时间线" if viewer else entry["label"])
        stage_ids[raw_id] = out_id
        lanes_out = []
        for lane_key, info in entry["lanes"].items():
            if lane_key not in lane_ids:
                lane_ids[lane_key] = _opaque_id(project_id, "lane", lane_key) if viewer else lane_key
            controlled = info.get("controlled")
            if not viewer and isinstance(info.get("track"), Mapping):
                lane_label = _owner_lane_label(info["track"], controlled)
            else:
                lane_label = controlled if isinstance(controlled, str) else "执行泳道"
            lanes_out.append({"lane_id": lane_ids[lane_key], "lane_label": lane_label})
        stage_tracks.append({"stage_id": out_id, "stage_label": out_label, "order": entry["order"], "lanes": lanes_out})
    assignments = [{"stage_id": stage_ids.get(raw_stage), "lane_id": lane_ids.get(raw_lane)}
                   for raw_stage, raw_lane in span_keys]
    return stage_tracks, assignments


def _span_has_missing_ts(span: Mapping[str, Any]) -> bool:
    return bool(span.get("ts_missing") is True or (isinstance(span.get("raw_detail"), Mapping) and span["raw_detail"].get("ts_missing") is True))


def _project_span_context(span: Mapping[str, Any], *, viewer: bool) -> dict[str, Any] | None:
    """Owner-only slice/task context; viewer always receives None."""
    if viewer:
        return None
    detail = span.get("raw_detail") if isinstance(span.get("raw_detail"), Mapping) else {}

    def pick(name: str) -> object:
        return span.get(name) or detail.get(name)

    ctx: dict[str, Any] = {}
    for name in ("slice_id", "wp_id", "verdict", "error_code", "task_key", "run_version"):
        if (value := _clean_optional_str(pick(name))) is not None:
            ctx[name] = value
    slice_title = _clean_optional_str(pick("slice_title"))
    if slice_title is not None:
        ctx["slice_title"] = _truncate_text(_strip_template_title_prefix(slice_title) or slice_title, 96)
    for name, limit in (("wp_title", 120), ("task_title", 140)):
        if (value := _clean_optional_str(pick(name))) is not None:
            ctx[name] = _truncate_text(value, limit)
    summary = _clean_optional_str(
        span.get("task_summary") or detail.get("task_summary")
        or span.get("summary") or detail.get("summary"))
    if summary is not None:
        ctx["task_summary"] = _truncate_text(summary, 280)
    blockers = span.get("open_blockers")
    if blockers is None:
        blockers = detail.get("open_blockers")
    if (checked := _opt_int(blockers)) is not None:
        ctx["open_blockers"] = checked
    return ctx or None


def _project_span_subtitle(span: Mapping[str, Any], ctx: Mapping[str, Any] | None,
                           *, viewer: bool) -> str | None:
    """Owner-only compact slice/work-package subtitle; viewer always receives None."""
    if viewer or not isinstance(ctx, Mapping):
        return None
    parts: list[str] = []
    for value in (ctx.get("slice_title") or ctx.get("slice_id"), ctx.get("wp_id")):
        if isinstance(value, str) and value and value not in parts:
            parts.append(value)
    return _truncate_text(" · ".join(parts), 96) if parts else None


def _project_span(span: Mapping[str, Any], *, project_id: str, explicit_map: Mapping[Any, Any] | None,
                  viewer: bool, assignment: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw_span_id = str(span.get("span_id") or "")
    out_span_id = _opaque_id(project_id, "endpoint", raw_span_id) if (viewer and raw_span_id) else (raw_span_id or None)
    evidence = project_scheduling_evidence(_lookup_explicit_scheduling(span, explicit_map), span=span, viewer=viewer)
    raw_ids = {"dispatch_id": _span_dispatch_id(span), "source_kind": span.get("source_kind"), "source_record_id": span.get("source_record_id")}
    cost_raw = span.get("cost_estimate") if isinstance(span.get("cost_estimate"), Mapping) else span.get("cost")
    cost_state = (cost_raw.get("state") or cost_raw.get("cost_source")) if isinstance(cost_raw, Mapping) else None
    cost_usd = (cost_raw.get("usd") if cost_raw.get("usd") is not None else cost_raw.get("cost_usd")) if isinstance(cost_raw, Mapping) else None
    if isinstance(assignment, Mapping):
        stage_id, lane_id = assignment.get("stage_id"), assignment.get("lane_id")
    else:
        stage_id = span.get("stage_id") if isinstance(span.get("stage_id"), str) else None
        lane_id = span.get("lane_id") or span.get("track_id") or None
    role_label = _mapped_role_value(span, _CONTROLLED_ROLE_LANE_LABELS)
    if role_label is None and not viewer:
        raw_label = _clean_optional_str(span.get("role_label"))
        if raw_label and not _is_rejected_title(raw_label, span):
            role_label = raw_label
    model_attribution = evidence_refs = None
    if not viewer:
        detail = span.get("raw_detail") if isinstance(span.get("raw_detail"), Mapping) else {}
        attr = {
            "pool_id": _clean_optional_str(span.get("pool_id") or span.get("backend_pool_id") or span.get("pool") or detail.get("pool")),
            "selected_model": _clean_optional_str(span.get("selected_model") or span.get("model") or span.get("model_id")),
            "configured_model": _clean_optional_str(span.get("configured_model")),
            "observed_model_id": _clean_optional_str(span.get("observed_model_id")),
            "origin_family": _clean_optional_str(span.get("origin_family") or span.get("family") or detail.get("origin_family")),
            "tier": _clean_optional_str(span.get("tier") or span.get("capability_tier") or detail.get("tier")),
        }
        model_attribution = attr if any(value is not None for value in attr.values()) else None
        s5 = span.get("s5_evidence")
        if isinstance(s5, Mapping):
            refs = {key: _clean_optional_str(s5.get(key)) for key in _EVIDENCE_REF_KEYS}
            evidence_refs = refs if any(value is not None for value in refs.values()) else None
    title_record = {key: value for key, value in span.items() if key != "role_label"} if viewer else span
    task_context = _project_span_context(span, viewer=viewer)
    subtitle = _project_span_subtitle(span, task_context, viewer=viewer)
    return {
        "span_id": out_span_id, "stage_id": stage_id, "lane_id": lane_id,
        "semantic_title": resolve_semantic_title(title_record, viewer=viewer),
        "subtitle": subtitle, "task_context": task_context,
        "status": span.get("status") if isinstance(span.get("status"), str) else None,
        "status_badge": _status_badge(span.get("status")),
        "ts_ms": None if _span_has_missing_ts(span) else span.get("ts_ms"), "duration_ms": span.get("duration_ms"),
        "cost": {"state": cost_state or "unknown", "usd": cost_usd}, "scheduling_evidence": evidence,
        "role_label": role_label,
        "token_usage": _project_token_usage(span, viewer=viewer),
        "model_attribution": model_attribution,
        "evidence_refs": evidence_refs,
        "raw_ids": _redact_raw_ids(project_id, raw_ids) if viewer else raw_ids,
    }


def project_unified_trace_timeline(
    raw_timeline_payload: Mapping[str, Any],
    *,
    project_id: str | None = None,
    explicit_scheduling_map: Mapping[Any, Any] | None = None,
    viewer: bool = False,
) -> dict[str, Any]:
    """Project /1 timeline payloads into unified synodx-trace-unified/2."""
    payload = raw_timeline_payload if isinstance(raw_timeline_payload, Mapping) else {}
    pid = str(project_id or payload.get("project_id") or "")
    raw_spans = [s for s in _sequence_items(payload.get("spans")) if isinstance(s, Mapping)]
    raw_tracks = [t for t in _sequence_items(payload.get("tracks")) if isinstance(t, Mapping)]
    known_raw_ids = {str(s["span_id"]) for s in raw_spans if s.get("span_id")}
    untimed_raw_ids = {str(s["span_id"]) for s in raw_spans if s.get("span_id") and _span_has_missing_ts(s)}
    stage_tracks, assignments = _build_stage_layout(
        payload, raw_spans, raw_tracks, project_id=pid, viewer=viewer)
    spans = [
        _project_span(
            s, project_id=pid, explicit_map=explicit_scheduling_map,
            viewer=viewer, assignment=assignments[idx],
        )
        for idx, s in enumerate(raw_spans)
    ]
    payload_flows = [f for f in _sequence_items(payload.get("flows")) if isinstance(f, Mapping)]
    flows = _project_flows(payload_flows, project_id=pid, known_raw_span_ids=known_raw_ids, viewer=viewer,
                           untimed_raw_span_ids=untimed_raw_ids)
    pending = _unsatisfied_depends_on_flows(payload, raw_spans, known_raw_ids)
    existing_ids = {_text(f.get("flow_id")) for f in payload_flows if _text(f.get("flow_id")) is not None}
    existing_pairs = {
        (_text(f.get("from_endpoint_id") or f.get("from_span_id")),
         _text(f.get("to_endpoint_id") or f.get("to_span_id")),
         _text(f.get("relation_type") or f.get("relation")))
        for f in payload_flows
    }
    in_page_pending = []
    cross_pending = []
    for item in pending:
        flow_id = _text(item.get("flow_id"))
        pair = (item.get("from_endpoint_id"), item.get("to_endpoint_id"), "depends_on")
        if flow_id is not None and flow_id in existing_ids:
            continue
        if pair in existing_pairs:
            continue
        (in_page_pending if item.get("in_page") else cross_pending).append(item)
    if in_page_pending:
        flows.extend(_project_flows(
            in_page_pending, project_id=pid, known_raw_span_ids=known_raw_ids, viewer=viewer,
            untimed_raw_span_ids=untimed_raw_ids))
    raw_cross = payload.get("cross_page_flows")
    if isinstance(raw_cross, Sequence) and not isinstance(raw_cross, (str, bytes)) and len(raw_cross) > 0:
        cross_source = [f for f in raw_cross if isinstance(f, Mapping)] + cross_pending
        cross_page_flows = _project_flows(
            cross_source, project_id=pid, known_raw_span_ids=known_raw_ids,
            viewer=viewer, keep_empty_endpoints=True, untimed_raw_span_ids=untimed_raw_ids)
    else:
        cross_page_flows = _derive_task_cross_page_flows(
            payload, raw_spans, known_raw_ids, project_id=pid, viewer=viewer,
            untimed_raw_span_ids=untimed_raw_ids)
    ts_pairs = []
    for s in raw_spans:
        if _span_has_missing_ts(s) or not _is_valid_ts(s.get("ts_ms")):
            continue
        dur = s.get("duration_ms")
        if not isinstance(dur, (int, float)) or isinstance(dur, bool) or not math.isfinite(dur) or dur < 0:
            dur = 0.0
        ts_pairs.append((float(s["ts_ms"]), float(dur)))
    start_ms = min((t for t, _ in ts_pairs), default=None)
    end_ms = max((t + d for t, d in ts_pairs), default=None)
    task_raw = payload.get("task") if isinstance(payload.get("task"), Mapping) else {}
    task_out = _project_task_item({**task_raw, "project_id": pid or task_raw.get("project_id")}, viewer=viewer) if task_raw else None
    projection_revision = _text(payload.get("projection_revision")) or _text(task_raw.get("projection_revision"))
    return {
        "schema": TRACE_UNIFIED_SCHEMA, "task": task_out, "projection_revision": projection_revision,
        "stage_tracks": stage_tracks,
        "time_bounds": {"start_ms": start_ms, "end_ms": end_ms, "duration_ms": (end_ms - start_ms) if (start_ms is not None and end_ms is not None) else None},
        "spans": spans, "flows": flows, "cross_page_flows": cross_page_flows,
        "pagination": _project_pagination(payload.get("pagination"), viewer=viewer),
        "empty_state": dict(_EMPTY_STATE_DEFAULT) if not spans else None,
    }


install_facade_bridge(__name__, (_trace_unified_dto_schema, _trace_unified_dto_builders))
