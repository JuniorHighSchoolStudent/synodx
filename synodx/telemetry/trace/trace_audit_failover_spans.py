"""Extracted submodule ``trace_audit_failover_spans`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
from synodx.policy.trace.trace_timeline_contract import TRACE_SPAN_STATUSES
from synodx.policy.trace.trace_unified_helpers import _duration_value, _number, _text
from synodx.telemetry.trace.trace_audit_hydration import (
    _trace_audit_candidate_score,
    _trace_audit_record_id,
    _trace_receipt_dispatch_id,
)

from synodx.telemetry.trace.trace_lane_constants import _dispatch_scheduling
from synodx.telemetry.trace.trace_manifest_work_packages import (
    _explicit_attempt_index,
    _filter_explicit_attempt,
)


def _trace_match_audit_telemetry(
    telemetry: Mapping[str, list[dict]] | None,
    receipt: Mapping,
    slice_id: str,
    wp_key: str,
    receipt_role: str,
) -> dict | None:
    """Strictly match a unique same-project audit telemetry record."""
    if not isinstance(telemetry, Mapping) or not telemetry:
        return None
    receipt_did = _trace_receipt_dispatch_id(receipt)
    if receipt_did:
        records = [
            rec for rec in (telemetry.get(receipt_did) or ())
            if isinstance(rec, Mapping) and rec.get("source_kind") != "watched_exec"
        ]
        attempt = _explicit_attempt_index(receipt.get("attempt_index"))
        records = _filter_explicit_attempt(records, attempt)
        return records[0] if len(records) == 1 else None
    matches = []
    for recs in telemetry.values():
        for rec in recs or ():
            if not isinstance(rec, Mapping) or rec.get("source_kind") == "watched_exec":
                continue
            if (
                _text(rec.get("slice_id")) == slice_id
                and _text(rec.get("wp_id")) == wp_key
                and _text(rec.get("role")) == receipt_role
            ):
                matches.append(rec)
    if len(matches) <= 1:
        return matches[0] if matches else None
    scored = [
        (_trace_audit_candidate_score(rec, receipt), rec) for rec in matches
    ]
    best = max(item[0] for item in scored)
    if best == (False, False, False):
        return None
    top = [rec for score, rec in scored if score == best]
    return top[0] if len(top) == 1 else None


def _trace_apply_review_telemetry(
    span: dict,
    matched: Mapping | None,
    *,
    receipt_role: str,
    wp_key: str,
    slice_id: str,
    verdict: str | None,
    pool: str | None,
    model: str | None,
    observed_model: str | None,
    pricing_table: Mapping | None,
    public_prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> dict:
    """Attach matched audit telemetry and cost fields to a review span."""
    if matched is None:
        return {"role": receipt_role, "wp_id": wp_key, "slice_id": slice_id, "verdict": verdict}
    m_pool = _text(matched.get("pool")) or pool
    m_model = _text(matched.get("model"))
    effective_prior = public_prior if allow_prior_fallback else None
    cost_est = resolve_effective_record_cost(
        matched, pricing_table=pricing_table, prior=effective_prior,
    )
    credit = matched.get("credit_multiplier")
    norm = _dispatch_analytics.normalize_telemetry_timestamps(matched)
    span.update({
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": norm["duration_ms"],
        "pool": m_pool,
        "configured_model": _text(matched.get("configured_model")) or m_model or model,
        "selected_model": _text(matched.get("selected_model")) or m_model or model,
        "observed_model_id": _text(matched.get("observed_model_id")) or observed_model,
        "token_usage": (
            copy.deepcopy(matched.get("token_usage"))
            if isinstance(matched.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "cost_source": _text(cost_est.get("cost_source")),
        "credit_multiplier": credit if (_number(credit) and float(credit) >= 0) else None,
        "scheduling_decision": _dispatch_scheduling(
            matched, m_pool, matched.get("attempt_index") or 1,
        ),
    })
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    else:
        span.pop("finished_ts_ms", None)
    enrich_rec = {**matched, "role": receipt_role, "wp_id": wp_key, "slice_id": slice_id}
    if verdict:
        enrich_rec["verdict"] = verdict
    return enrich_rec


def _trace_failover_attempt_entries(
    receipt: Mapping,
) -> list[tuple[int, Mapping]]:
    raw = receipt.get("failover_attempts")
    if not isinstance(raw, list):
        return []
    entries: list[tuple[int, Mapping]] = []
    for position, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        index = item.get("attempt_index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            index = item.get("attempt")
        if isinstance(index, bool) or not isinstance(index, int) or index < 1:
            index = position + 1
        entries.append((index, item))
    entries.sort(key=lambda pair: pair[0])
    return entries


def _trace_failover_matched_telemetry(
    telemetry: Mapping[str, list[dict]] | None,
    item: Mapping,
) -> dict | None:
    if not isinstance(telemetry, Mapping):
        return None
    did = _text(item.get("dispatch_id"))
    if not did:
        return None
    records = [
        rec for rec in (telemetry.get(did) or ())
        if isinstance(rec, Mapping) and rec.get("source_kind") != "watched_exec"
    ]
    attempt = _explicit_attempt_index(item.get("attempt_index"))
    if attempt is None:
        attempt = _explicit_attempt_index(item.get("attempt"))
    records = _filter_explicit_attempt(records, attempt)
    return records[0] if len(records) == 1 else None


def _trace_failover_span_status(item: Mapping) -> str:
    raw = (_text(item.get("status")) or "").lower()
    if raw in TRACE_SPAN_STATUSES:
        return raw
    if "timeout" in raw:
        return "timed_out"
    return "failed"


def _trace_build_failover_span(
    item: Mapping,
    attempt_idx: int,
    meta: Mapping,
    matched: Mapping | None,
    pricing_table: Mapping | None,
    prior: Mapping | None,
) -> dict:
    base = matched if isinstance(matched, Mapping) else item
    norm = _dispatch_analytics.normalize_telemetry_timestamps(base)
    record_id = meta["record_id"]
    span_id = (
        f"manifest:{meta['task_key']}:audit:{record_id}"
        f":failover:{attempt_idx}"
    )
    pool = _text(item.get("pool")) or _text(base.get("pool"))
    model = (
        _text(item.get("model"))
        or _text(item.get("model_id"))
        or _text(base.get("model"))
    )
    duration_ms = _duration_value(item.get("duration_ms"))
    if duration_ms is None:
        duration_ms = norm["duration_ms"]
    cost_est = resolve_effective_record_cost(
        base, pricing_table=pricing_table, prior=prior)
    if matched is not None:
        is_call = bool(matched.get("is_model_call", True))
    else:
        is_call = item.get("process_spawned") is True
    span = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": meta["track_id"],
        "source_kind": "cli_dispatch",
        "source_record_id": (
            _text(item.get("dispatch_id"))
            or f"{record_id}:failover:{attempt_idx}"
        ),
        "wp_id": meta["wp_key"],
        "slice_id": meta["slice_id"],
        "plan_id": meta["plan_id"],
        "plan_anchor_digest": meta["plan_anchor_digest"],
        "ts_ms": norm["display_ts_ms"],
        "duration_ms": duration_ms,
        "status": _trace_failover_span_status(item),
        "label": f"Audit {meta['receipt_role']} failover #{attempt_idx}",
        "is_model_call": is_call,
        "pool": pool,
        "configured_model": model,
        "selected_model": model,
        "observed_model_id": _text(base.get("observed_model_id")),
        "token_usage": (
            copy.deepcopy(base.get("token_usage"))
            if isinstance(base.get("token_usage"), Mapping) else None
        ),
        "cost_estimate": cost_est,
        "scheduling_decision": {
            "reason_code": None,
            "pool": pool,
            "escalation_level": None,
        },
        "raw_detail": {
            "error_code": item.get("error_code"),
            "attempt_index": attempt_idx,
            "dispatch_id": item.get("dispatch_id"),
            "status": item.get("status"),
        },
    }
    if norm["finished_at_ms"] is not None:
        span["finished_ts_ms"] = norm["finished_at_ms"]
    return span


def _trace_append_audit_failover_nodes(
    receipt: Mapping,
    receipt_role: str,
    wp_key: str,
    anchor_sha: str,
    task_key: str,
    final_span_id: str,
    track_id: str,
    spans: list[dict],
    edges: list[dict],
    existing_edges: set[tuple[object, object, object]],
    *,
    slice_id: str = "",
    plan_id: str | None = None,
    plan_anchor_digest: str | None = None,
    telemetry: Mapping[str, list[dict]] | None = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> None:
    entries = _trace_failover_attempt_entries(receipt)
    if not entries:
        return
    meta = {
        "receipt_role": receipt_role,
        "wp_key": wp_key,
        "anchor_sha": anchor_sha,
        "task_key": task_key,
        "record_id": _trace_audit_record_id(
            receipt_role, wp_key, anchor_sha, receipt),
        "track_id": track_id,
        "slice_id": slice_id or _text(receipt.get("slice_id")),
        "plan_id": plan_id,
        "plan_anchor_digest": plan_anchor_digest,
    }
    effective_prior = public_prior if allow_prior_fallback else None
    node_ids: list[str] = []
    for attempt_idx, item in entries:
        matched = _trace_failover_matched_telemetry(telemetry, item)
        span = _trace_build_failover_span(
            item, attempt_idx, meta, matched, pricing_table, effective_prior)
        if span["span_id"] in node_ids:
            continue
        spans.append(span)
        node_ids.append(span["span_id"])
    for index, span_id in enumerate(node_ids):
        to_id = node_ids[index + 1] if index + 1 < len(node_ids) else final_span_id
        key = (span_id, to_id, "supersedes")
        if key in existing_edges:
            continue
        existing_edges.add(key)
        edges.append({
            "flow_id": f"sup:{span_id}->{to_id}",
            "from_endpoint_id": span_id,
            "to_endpoint_id": to_id,
            "relation_type": "supersedes",
            "state": "satisfied",
            "evidence_version": "wp-audit-failover/1",
        })
