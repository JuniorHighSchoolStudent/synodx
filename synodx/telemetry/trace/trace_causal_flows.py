"""Extracted submodule ``trace_causal_flows`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id
from synodx.policy.trace.trace_timeline_contract import (
    MAX_EXPORT_FLOWS,
    TRACE_SOURCE_KINDS,
    TraceTimelineError,
    span_sort_key,
)
from synodx.policy.trace.trace_unified_helpers import _number, _text

from synodx.telemetry.trace.trace_lane_constants import _CAUSAL_FLOW_LIMIT, _empty_diag, _flow
from synodx.telemetry.trace.trace_flow_normalization import (
    _canonical_digest,
    _is_audit_span,
    _is_exec_span,
    _is_review_source_exec_span,
    _mark_flows_truncated,
    _review_group_key,
    _same_project,
    _sort_flows,
    _span_project,
    _span_ts,
)


def _derive_review_flows(spans: list[dict],
                         limit: int = _CAUSAL_FLOW_LIMIT,
                         project_aliases: object = None, *,
                         fail_on_flow_limit: bool = False,
                         diagnostics: dict | None = None,
                         stats: dict | None = None,
                         exclude_keys: set | None = None) -> list[dict]:
    budget = max(0, int(limit))
    audits: dict[tuple, list] = {}
    for span in spans:
        if not _is_audit_span(span):
            continue
        key = _review_group_key(span, project_aliases)
        if key is not None:
            audits.setdefault(key, []).append(span)
    if not audits:
        return []
    indexed = {}
    for key, items in audits.items():
        ordered = sorted(items, key=lambda item: (
            _span_ts(item), str(item.get("span_id"))))
        indexed[key] = ([_span_ts(item) for item in ordered], ordered)
    flows = []
    total_available = 0
    for span in spans:
        if not _is_review_source_exec_span(span):
            continue
        key = _review_group_key(span, project_aliases)
        group = indexed.get(key) if key is not None else None
        if group is None:
            continue
        times, ordered = group
        start = bisect_left(times, _span_ts(span))
        for audit in ordered[start:]:
            key = (f"review:{span['span_id']}:{audit['span_id']}", "reviews",
                   span["span_id"], audit["span_id"], "trace_reviews")
            if exclude_keys and key in exclude_keys:
                continue
            total_available += 1
            if len(flows) >= budget:
                if fail_on_flow_limit:
                    raise TraceTimelineError("trace_export_too_large")
                _mark_flows_truncated(diagnostics)
                continue
            flows.append(_flow(*key))
    if stats is not None:
        stats["total"] = stats.get("total", 0) + total_available
    return flows


def _plan_root_infos(spans: list[dict]) -> list[dict]:
    infos = []
    for span in spans:
        if span.get("source_kind") != "plan_review":
            continue
        raw = span.get("raw_detail")
        if not isinstance(raw, Mapping) or not raw.get("is_plan_root"):
            continue
        plan_id = (
            _text(raw.get("plan_id"))
            or _text(span.get("plan_id"))
            or _text(span.get("source_record_id"))
        )
        digests = raw.get("plan_match_digests")
        if not isinstance(digests, (list, tuple)):
            digests = [raw.get("plan_sha256"), span.get("plan_anchor_digest")]
        digest_set = set()
        for value in digests:
            text = _text(value)
            if text:
                digest_set.add(text)
        anchor_digest = _text(span.get("plan_anchor_digest"))
        if anchor_digest:
            digest_set.add(anchor_digest)
        finalized = raw.get("finalized_at")
        finalized_at = (
            float(finalized)
            if _number(finalized) and float(finalized) >= 0 else None
        )
        infos.append({
            "span_id": str(span["span_id"]),
            "plan_id": plan_id,
            "project_id": _span_project(span),
            "finalized_at": finalized_at,
            "eligible": (
                bool(raw.get("trigger_eligible")) and finalized_at is not None
            ),
            "digests": digest_set,
            "evidence_version": (
                _text(raw.get("plan_sha256")) or "plan_trigger"
            ),
        })
    return infos


def _binding_conflict(plan_id: str, digest: str, versions: object) -> bool:
    if not plan_id or not digest or not isinstance(versions, Mapping):
        return False
    candidates = versions.get(plan_id)
    if candidates:
        return digest not in set(candidates)
    for other_id, other_values in versions.items():
        if other_id == plan_id:
            continue
        if digest in set(other_values or ()):
            return True
    return False


def _record_binding_conflict(diagnostics: dict, span_id: str) -> None:
    if not isinstance(diagnostics, dict):
        return
    diag = diagnostics.get("plan_cross_review")
    if not isinstance(diag, dict):
        diag = _empty_diag()
        diagnostics["plan_cross_review"] = diag
    warnings = diag.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
        diag["warnings"] = warnings
    if "plan_binding_conflict" not in warnings:
        warnings.append("plan_binding_conflict")
    conflicts = diag.get("flow_binding_conflicts")
    if not isinstance(conflicts, list):
        conflicts = []
        diag["flow_binding_conflicts"] = conflicts
    if span_id and span_id not in conflicts:
        conflicts.append(span_id)


def _derive_trigger_flows(spans: list[dict], plan_meta: object,
                          diagnostics: dict,
                          project_aliases: object = None, *,
                          limit: int = _CAUSAL_FLOW_LIMIT,
                          fail_on_flow_limit: bool = False,
                          stats: dict | None = None,
                          exclude_keys: set | None = None) -> list[dict]:
    budget = max(0, int(limit))
    plan_infos = _plan_root_infos(spans)
    if not plan_infos:
        return []
    meta = plan_meta if isinstance(plan_meta, Mapping) else {}
    complete_scan = bool(meta.get("complete_scan", True))
    conflicting = set(meta.get("conflicting_plan_ids") or [])
    versions = meta.get("versions_by_plan_id")
    flows = []
    total_available = 0
    for span in spans:
        if not _is_exec_span(span):
            continue
        plan_id = _text(span.get("plan_id"))
        digest = _text(span.get("plan_anchor_digest"))
        if plan_id is None and digest is None:
            continue
        if (plan_id is not None and digest is not None
                and _binding_conflict(plan_id, digest, versions)):
            _record_binding_conflict(diagnostics, str(span.get("span_id")))
            continue
        project = _span_project(span)
        if project is None:
            continue
        exec_ts = _span_ts(span)
        for info in plan_infos:
            if not _same_project(
                    info["project_id"], project, project_aliases):
                continue
            if not info["eligible"]:
                continue
            if info["plan_id"] is None or info["finalized_at"] is None:
                continue
            if exec_ts < info["finalized_at"] * 1000.0:
                continue
            if plan_id is not None and plan_id != info["plan_id"]:
                continue
            if digest is not None and digest not in info["digests"]:
                continue
            if ((not complete_scan or info["plan_id"] in conflicting)
                    and digest is None):
                continue
            key = (f"trigger:{info['span_id']}:{span['span_id']}", "triggers",
                   info["span_id"], span["span_id"],
                   info["evidence_version"] or "plan_trigger")
            if exclude_keys and key in exclude_keys:
                continue
            total_available += 1
            if len(flows) >= budget:
                if fail_on_flow_limit:
                    raise TraceTimelineError("trace_export_too_large")
                _mark_flows_truncated(diagnostics)
                if stats is None:
                    return flows
                continue
            flows.append(_flow(*key))
    if stats is not None:
        stats["total"] = stats.get("total", 0) + total_available
    return flows


def _derive_causal_flows(
    spans: list[dict],
    plan_meta: object,
    diagnostics: dict,
    project_aliases: object = None,
    *,
    limit: int = MAX_EXPORT_FLOWS,
    fail_on_flow_limit: bool = False,
    stats: dict | None = None,
    exclude_keys: set | None = None,
) -> list[dict]:
    budget = max(0, int(limit))
    review_stats: dict = {}
    trigger_stats: dict = {}
    review_flows = _derive_review_flows(
        spans, limit=budget, project_aliases=project_aliases,
        fail_on_flow_limit=fail_on_flow_limit, diagnostics=diagnostics,
        stats=review_stats, exclude_keys=exclude_keys)
    remaining = max(0, budget - len(review_flows))
    trigger_flows = _derive_trigger_flows(
        spans, plan_meta, diagnostics, project_aliases,
        limit=remaining, fail_on_flow_limit=fail_on_flow_limit,
        stats=trigger_stats, exclude_keys=exclude_keys)
    if stats is not None:
        stats["total"] = (
            review_stats.get("total", 0) + trigger_stats.get("total", 0))
    return _sort_flows(review_flows + trigger_flows)


def _has_temporal_span(span: Mapping) -> bool:
    ts_ms = span.get("ts_ms")
    finished = span.get("finished_ts_ms")
    duration = span.get("duration_ms")
    if _number(ts_ms) and float(ts_ms) > 0:
        return True
    if _number(finished) and float(finished) > 0:
        return True
    return _number(duration) and float(duration) > 0


def _completed_ts_ms(span: Mapping) -> float:
    finished = span.get("finished_ts_ms")
    if _number(finished) and float(finished) > 0:
        return float(finished)
    ts_ms = span.get("ts_ms")
    ts_value = float(ts_ms) if _number(ts_ms) else 0.0
    duration = span.get("duration_ms")
    duration_value = float(duration) if _number(duration) else 0.0
    return ts_value + duration_value


def _latest_span_sort_key(span: Mapping) -> tuple:
    temporal = _has_temporal_span(span)
    return (
        0 if temporal else 1,
        -_completed_ts_ms(span) if temporal else 0.0,
        span_sort_key(span),
    )


def _source_revisions(spans: list[dict], markers: list[dict]) -> dict:
    revisions = {}
    for source_kind in sorted(TRACE_SOURCE_KINDS):
        kind_spans = [
            span for span in spans if span["source_kind"] == source_kind
        ]
        kind_markers = [
            marker for marker in markers
            if marker.get("source_kind") == source_kind
        ]
        revisions[source_kind] = _canonical_digest({
            "spans": kind_spans,
            "markers": kind_markers,
        })
    return revisions


def _pagination_limit(limit: object) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 50
    return max(1, value)


def _normalize_in_flight(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _timeline_project_aliases(context: Mapping) -> set[str]:
    requested = _text(context.get("project_id"))
    if requested is None:
        return set()
    aliases = {requested}
    root = Path(context.get("project_root") or ".")
    if requested == root.name:
        canonical = resolve_telemetry_project_id(root)
        if canonical:
            aliases.add(canonical)
    return aliases
