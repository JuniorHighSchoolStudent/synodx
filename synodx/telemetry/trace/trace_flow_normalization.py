"""Extracted submodule ``trace_flow_normalization`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from synodx.policy.trace.trace_timeline_contract import (
    MAX_EXPORT_FLOWS,
    TraceTimelineError,
    normalize_trace_flow,
    normalize_trace_span,
    span_sort_key,
)
from synodx.policy.trace.trace_unified_helpers import _number, _text, _valid_ms

from synodx.telemetry.trace.trace_lane_constants import (
    _ADVISORY_ROLE_RE,
    _PLUGIN_SOURCE_KIND,
    _REVIEW_ROLE_RE,
    _SUP_ROLE_RE,
    _empty_diag,
    _plugin_diag,
    _plugin_diag_key,
)
from synodx.telemetry.trace.trace_lane_collectors import TraceLaneRegistry, _PluginFlowBudget


def _normalize_track(raw: object, plugin_id: str) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    track_id = _text(raw.get("track_id"))
    if track_id is None:
        return None
    out = {
        "track_id": track_id,
        "label": _text(raw.get("label")) or track_id,
        "plugin_id": _text(raw.get("plugin_id")) or plugin_id,
        "kind": _text(raw.get("kind")) or "source",
    }
    display = _text(raw.get("display_label"))
    if display:
        out["display_label"] = display
    return out


def _normalize_marker(raw: object, plugin_id: str,
                      index: int) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    marker_id = _text(raw.get("marker_id")) or f"{plugin_id}:marker:{index + 1}"
    marker = {
        "marker_id": marker_id,
        "label": _text(raw.get("label")) or marker_id,
        "ts_ms": _valid_ms(raw.get("ts_ms")),
        "severity": _text(raw.get("severity")) or "info",
    }
    source_kind = _text(raw.get("source_kind")) or _PLUGIN_SOURCE_KIND.get(plugin_id)
    if source_kind:
        marker["source_kind"] = source_kind
    return marker


def _offer_flow(budget: _PluginFlowBudget, flow: dict) -> None:
    if budget.offer(_flow_key(flow)):
        budget.accept(flow)


def _collect_plugin_output(plugin_id: str, output: Mapping,
                           diag: dict, budget: _PluginFlowBudget,
                           tracks: list[dict], spans: list[dict],
                           deferred_flows: list[dict], markers: list[dict],
                           meta: dict) -> None:
    output_meta = output.get("meta")
    if isinstance(output_meta, Mapping):
        for key, value in output_meta.items():
            if isinstance(value, Mapping):
                merged_meta = meta.setdefault(str(key), {})
                if isinstance(merged_meta, dict):
                    merged_meta.update(value)
    provided = output.get("diagnostics")
    if isinstance(provided, Mapping):
        source_diag = provided.get(_plugin_diag_key(plugin_id))
        if not isinstance(source_diag, Mapping):
            source_diag = provided.get(plugin_id)
        if not isinstance(source_diag, Mapping) and any(
            key in provided for key in ("corrupt", "unlinked", "unreadable")
        ):
            source_diag = provided
        if isinstance(source_diag, Mapping):
            diag.update(_plugin_diag(source_diag))
    for track in output.get("tracks") or []:
        normalized = _normalize_track(track, plugin_id)
        if normalized is not None:
            tracks.append(normalized)
    normalized_spans = []
    for raw_span in output.get("spans") or []:
        try:
            normalized = normalize_trace_span(raw_span)
        except TraceTimelineError:
            diag["corrupt"] += 1
            continue
        spans.append(normalized)
        normalized_spans.append(normalized)
    budget.register_spans(normalized_spans)
    for raw_flow in output.get("flows") or []:
        try:
            normalized_flow = normalize_trace_flow(raw_flow)
        except TraceTimelineError:
            diag["corrupt"] += 1
            continue
        if budget.visible(normalized_flow):
            _offer_flow(budget, normalized_flow)
        else:
            deferred_flows.append(normalized_flow)
    for index, raw_marker in enumerate(output.get("markers") or []):
        normalized = _normalize_marker(raw_marker, plugin_id, index)
        if normalized is not None:
            markers.append(normalized)


def _collect_plugins(registry: TraceLaneRegistry, active_plugins: list[str],
                     context: Mapping, *,
                     max_flows: int = MAX_EXPORT_FLOWS,
                     fail_on_flow_limit: bool = False) -> dict:
    budget = _PluginFlowBudget(max_flows, fail_on_flow_limit)
    plugin_context = dict(context)
    plugin_context["flow_budget"] = budget
    tracks: list[dict] = []
    spans: list[dict] = []
    deferred_flows: list[dict] = []
    markers: list[dict] = []
    meta: dict = {}
    diagnostics = {
        _plugin_diag_key(plugin_id): _empty_diag()
        for plugin_id in registry.list_plugins()
    }
    for plugin_id in active_plugins:
        diag_key = _plugin_diag_key(plugin_id)
        diag = diagnostics.setdefault(diag_key, _empty_diag())
        collector = registry.get(plugin_id)
        try:
            output = collector(plugin_context) if collector is not None else None
        except TraceTimelineError as error:
            if error.code == "trace_export_too_large":
                raise
            diag["unreadable"] += 1
            output = None
        except Exception:
            diag["unreadable"] += 1
            output = None
        if output is None:
            continue
        if not isinstance(output, Mapping):
            diag["unreadable"] += 1
            continue
        _collect_plugin_output(
            plugin_id, output, diag, budget,
            tracks, spans, deferred_flows, markers, meta)
    for flow in deferred_flows:
        if budget.visible(flow):
            _offer_flow(budget, flow)
    if budget.truncated:
        _mark_flows_truncated(diagnostics)
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": _sort_flows(budget.flows),
        "plugin_total_available": budget.total_available,
        "plugin_flow_keys": budget.seen_keys,
        "markers": markers,
        "diagnostics": diagnostics,
        "meta": meta,
    }


def _canonical_digest(value: object) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _dedupe_tracks(tracks: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for track in tracks:
        seen.setdefault(track["track_id"], track)
    return [seen[key] for key in sorted(seen)]


def _dedupe_spans(spans: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for span in sorted(spans, key=span_sort_key):
        seen.setdefault(span["span_id"], span)
    return sorted(seen.values(), key=span_sort_key)


def _flow_key(flow: Mapping) -> tuple:
    return (
        flow["flow_id"], flow["relation_type"], flow["from_endpoint_id"],
        flow["to_endpoint_id"], flow["evidence_version"],
    )


def _sort_flows(flows: list[dict]) -> list[dict]:
    unique = {}
    for flow in flows:
        unique.setdefault(_flow_key(flow), flow)
    return [unique[key] for key in sorted(unique)]


def _sort_markers(markers: list[dict]) -> list[dict]:
    return sorted(
        markers,
        key=lambda item: (float(item.get("ts_ms") or 0), str(item.get("marker_id"))),
    )


def _span_project(span: Mapping) -> str | None:
    return _text(span.get("project_id"))


def _span_ts(span: Mapping) -> float:
    value = span.get("ts_ms")
    return float(value) if _number(value) else 0.0


def _dispatch_role(span: Mapping) -> str:
    raw = span.get("raw_detail")
    if isinstance(raw, Mapping):
        role = _text(raw.get("role"))
        if role:
            return role
    return ""


def _is_audit_span(span: Mapping) -> bool:
    if span.get("source_kind") != "cli_dispatch":
        return False
    role = _dispatch_role(span).strip().upper()
    return (bool(_REVIEW_ROLE_RE.match(role))
            or bool(_SUP_ROLE_RE.match(role))
            or bool(_ADVISORY_ROLE_RE.match(role))
            or role.startswith("AUDIT"))


def _is_exec_span(span: Mapping) -> bool:
    kind = span.get("source_kind")
    if kind == "watched_exec":
        return True
    if kind != "cli_dispatch":
        return False
    return not _is_audit_span(span)


def _is_review_source_exec_span(span: Mapping) -> bool:
    if not _is_exec_span(span):
        return False
    if span.get("source_kind") == "watched_exec":
        return True
    role = _dispatch_role(span).strip().upper()
    return not role or role.startswith("EXEC")


def _project_group_id(project: str | None,
                      project_aliases: object) -> str | None:
    if project is None:
        return None
    if isinstance(project_aliases, (set, frozenset, list, tuple)):
        aliases = {str(item) for item in project_aliases if _text(item)}
        if project in aliases and aliases:
            return sorted(aliases)[0]
    return project


def _same_project(first: str | None, second: str | None,
                  project_aliases: object) -> bool:
    if first is None or second is None:
        return False
    if first == second:
        return True
    if isinstance(project_aliases, (set, frozenset, list, tuple)):
        aliases = {str(item) for item in project_aliases if _text(item)}
        return first in aliases and second in aliases
    return False


def _review_group_key(span: Mapping,
                      project_aliases: object = None) -> tuple | None:
    project = _project_group_id(
        _span_project(span), project_aliases)
    slice_id = _text(span.get("slice_id"))
    wp_id = _text(span.get("wp_id"))
    if project is None or slice_id is None or wp_id is None:
        return None
    return (project, slice_id, wp_id)


def _mark_flows_truncated(diagnostics: dict | None) -> None:
    if isinstance(diagnostics, dict):
        diagnostics["flows_truncated"] = True
        diagnostics["causal_flows_truncated"] = True
