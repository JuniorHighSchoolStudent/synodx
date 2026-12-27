"""Extracted submodule ``trace_plan_cross_review`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from synodx.policy.plan_review.plan_cross_review_policy import (
    PlanCrossReviewPolicyError,
    round_visibility,
)
from synodx.policy.trace.trace_timeline_contract import TRACE_SPAN_STATUSES
from synodx.policy.trace.trace_unified_helpers import _number, _text

from synodx.telemetry.trace.trace_lane_constants import (
    _PLAN_VERDICT_STATUS,
    _SEALED_PLAN_STATES,
    _STAGE_STATUS,
    _apply_advisory_span_fields,
    _empty_diag,
    _flow,
    _marker,
    _plugin_diag_key,
    _semantic_role_label,
    _track,
)
from synodx.telemetry.trace.trace_semantic_titles import _enrich_span_semantics
from synodx.telemetry.trace.trace_review_targets import plan_sha256
from synodx.telemetry.trace.trace_plan_ledger_ingest import (
    _append_plan_warning,
    _plan_match_digests,
)
from synodx.telemetry.trace.trace_plan_ledger_spans import (
    _plan_evidence_version,
    _plan_review_span,
    _plan_root_span,
    _plan_ts_ms,
    load_merged_plan_review_ledger,
)


def _plan_advisory_span(plan_id: str, index: int, submission: Mapping,
                        record: Mapping, context: Mapping,
                        span_key: str) -> dict:
    seat = (_text(submission.get("seat"))
            or _text(submission.get("role"))
            or f"ADVISORY-{index + 1}")
    verdict = _text(submission.get("verdict")) or "unknown"
    submitted = submission.get("submitted_at")
    if _number(submitted) and float(submitted) >= 0:
        ts_ms = float(submitted) * 1000.0
    else:
        ts_ms = _plan_ts_ms(record)
    sha = plan_sha256(record)
    span = {
        "span_id": f"plan:{span_key}:advisory:{seat}:{index}",
        "track_id": "plan_cross_review",
        "source_kind": "plan_review",
        "source_record_id": plan_id,
        "project_id": _text(record.get("project_id")) or context["project_id"],
        "label": f"ADVISORY {seat}: {verdict}",
        "status": _PLAN_VERDICT_STATUS.get(verdict, "unknown"),
        "ts_ms": ts_ms,
        "duration_ms": None,
        "plan_id": plan_id,
        "raw_detail": {
            "seat": seat,
            "origin_family": _text(submission.get("origin_family")),
            "verdict": verdict,
            "is_plan_root": False,
            "advisory_only": True,
            "voting_weight": 0,
        },
    }
    if sha:
        span["plan_anchor_digest"] = sha
    span["role_label"] = _semantic_role_label(seat)
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    span = _enrich_span_semantics(
        span, submission, context.get("semantic_catalog"))
    span["role_label"] = "顾问席（0 票权）"
    _apply_advisory_span_fields(span, seat, force=True)
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    return span


def _plan_advisory_artifacts(plan_id: str, root_span: Mapping,
                             record: Mapping, visibility: Mapping,
                             context: Mapping, key: str,
                             evidence: str) -> tuple[list[dict], list[dict], list[dict]]:
    submissions = visibility.get("advisory_submissions")
    if not isinstance(submissions, list):
        return [], [], []
    spans: list[dict] = []
    flows: list[dict] = []
    markers: list[dict] = []
    for index, submission in enumerate(submissions):
        if not isinstance(submission, Mapping):
            continue
        review = _plan_advisory_span(
            plan_id, index, submission, record, context, key)
        spans.append(review)
        flows.append(_flow(
            f"plan-advisory-flow:{key}:{index}", "reviews",
            root_span["span_id"], review["span_id"], evidence,
        ))
        markers.extend(_plan_finding_markers(
            key, submission, root_span["ts_ms"], "advisory"))
    return spans, flows, markers


def _plan_r1_sealed(record: Mapping) -> bool:
    try:
        from synodx.policy.plan_review.plan_cross_review_policy import is_r1_actually_sealed
    except ImportError:
        is_r1_actually_sealed = None
    if callable(is_r1_actually_sealed):
        try:
            return bool(is_r1_actually_sealed(dict(record)))
        except Exception:
            return False
    state = _text(record.get("state")) or ""
    if state not in _SEALED_PLAN_STATES:
        return False
    if state in ("superseded", "gc_archived"):
        return bool(_text(record.get("r1_bundle_sha256")))
    return True


def _finding_severity(value: object) -> str:
    text = _text(value)
    if text == "Blocker":
        return "error"
    if text == "Major":
        return "warning"
    return "info"


def _plan_finding_markers(plan_key: str, submission: Mapping,
                          ts_ms: int | float,
                          round_label: str) -> list[dict]:
    markers: list[dict] = []
    keys = ("findings",) if round_label == "r1" else ("new_findings", "findings")
    for key in keys:
        for finding in submission.get(key) or []:
            if not isinstance(finding, Mapping):
                continue
            finding_id = _text(finding.get("finding_id"))
            if finding_id is None:
                continue
            markers.append(_marker(
                f"plan-finding:{plan_key}:{finding_id}",
                f"{finding_id} ({_text(finding.get('severity')) or 'unknown'})",
                ts_ms,
                _finding_severity(finding.get("severity")),
                "plan_review",
            ))
    return markers


def _plan_artifacts(plan_id: str, record: Mapping, visibility: Mapping,
                    context: Mapping,
                    span_key: str | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    key = span_key or plan_id
    root_span = _plan_root_span(plan_id, record, visibility, context, key)
    root_marker = _marker(
        f"plan-state:{key}:{root_span['status']}",
        f"{plan_id}: {root_span['label'].split('(')[-1].rstrip(')')}",
        root_span["ts_ms"],
        "info",
        "plan_review",
    )
    spans = [root_span]
    flows: list[dict] = []
    markers = [root_marker]
    state = _text(record.get("state")) or "unknown"
    if not _plan_r1_sealed(record):
        return spans, flows, markers
    evidence = _plan_evidence_version(record, state)
    for round_key, round_label in (
        ("r1_submissions", "r1"), ("r2_submissions", "r2"),
    ):
        submissions = visibility.get(round_key)
        if not isinstance(submissions, list):
            continue
        for index, submission in enumerate(submissions):
            if not isinstance(submission, Mapping):
                continue
            review = _plan_review_span(
                plan_id, round_label, index, submission, record, context, key)
            spans.append(review)
            flows.append(_flow(
                f"plan-flow:{key}:{round_label}:{index}",
                "reviews", root_span["span_id"], review["span_id"], evidence,
            ))
            markers.extend(_plan_finding_markers(
                key, submission, root_span["ts_ms"], round_label))
    advisory_spans, advisory_flows, advisory_markers = (
        _plan_advisory_artifacts(
            plan_id, root_span, record, visibility, context, key, evidence)
    )
    spans.extend(advisory_spans)
    flows.extend(advisory_flows)
    markers.extend(advisory_markers)
    return spans, flows, markers


def _plan_span_key(record: Mapping, plan_id: str,
                   conflicting: set) -> str:
    if plan_id not in conflicting:
        return plan_id
    sha = plan_sha256(record)
    return f"{plan_id}:{sha[:12]}" if sha else plan_id


def _merge_plan_diag(diag: dict, merged: Mapping) -> None:
    source = merged.get("diagnostics")
    source = source if isinstance(source, Mapping) else {}
    for key in ("corrupt", "unreadable"):
        items = source.get(key) or []
        if isinstance(items, list):
            diag[key] += len(items)
        elif isinstance(items, int) and not isinstance(items, bool) and items > 0:
            diag[key] += items
    for key in ("unsafe_paths", "receipt_mismatches", "version_conflicts", "warnings"):
        diag[key] = copy.deepcopy(list(source.get(key) or []))
    diag["complete_scan"] = bool(merged.get("complete_scan", False))
    diag["scanned_dirs"] = int(merged.get("scanned_dirs") or 0)
    diag["total_request_dirs"] = int(merged.get("total_request_dirs") or 0)
    diag["conflicting_plan_ids"] = list(merged.get("conflicting_plan_ids") or [])
    warnings = diag["warnings"]
    if not diag["complete_scan"]:
        has_anomaly = (
            diag["corrupt"] > 0 or diag["unreadable"] > 0
            or bool(diag["unsafe_paths"])
        )
        if has_anomaly:
            _append_plan_warning(diag, "plan_ledger_scan_incomplete")
        truncated = bool(source.get("truncated")) or not has_anomaly
        if truncated:
            _append_plan_warning(diag, "plan_ledger_scan_truncated")
    if diag["conflicting_plan_ids"] and "plan_id_version_conflict" not in warnings:
        warnings.append("plan_id_version_conflict")


def _plan_ledger_meta(merged: Mapping) -> dict:
    digests = {}
    versions = merged.get("versions_by_plan_id")
    if isinstance(versions, Mapping):
        for plan_id, entries in versions.items():
            if not isinstance(entries, list):
                continue
            values = set()
            for entry in entries:
                if isinstance(entry, Mapping):
                    values.update(_plan_match_digests(entry))
            digests[str(plan_id)] = sorted(values)
    return {
        "complete_scan": bool(merged.get("complete_scan", False)),
        "conflicting_plan_ids": list(merged.get("conflicting_plan_ids") or []),
        "versions_by_plan_id": digests,
    }


def _collect_plan_cross_review(context: Mapping) -> dict:
    plugin_id = "builtin.plan_cross_review"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    spans: list[dict] = []
    flows: list[dict] = []
    markers: list[dict] = []
    meta = {
        "complete_scan": True, "conflicting_plan_ids": [],
        "versions_by_plan_id": {},
    }
    try:
        merged = load_merged_plan_review_ledger(
            context["project_root"],
            primary_ledger_path=context.get("plan_ledger_path"))
    except (OSError, ValueError, RuntimeError):
        diag["unreadable"] += 1
        meta["complete_scan"] = False
        merged = None
    if isinstance(merged, Mapping):
        _merge_plan_diag(diag, merged)
        meta = _plan_ledger_meta(merged)
        actor_role = context.get("actor_role") or "operator"
        conflicting = set(meta["conflicting_plan_ids"])
        for entry in merged.get("entries") or []:
            if not isinstance(entry, Mapping):
                diag["corrupt"] += 1
                continue
            plan_id = _text(entry.get("plan_id"))
            if plan_id is None:
                diag["corrupt"] += 1
                continue
            record = dict(entry)
            record.setdefault("plan_id", plan_id)
            try:
                visibility = round_visibility(
                    record,
                    actor_role=actor_role,
                    actor_family=context.get("actor_family"),
                    actor_seat=context.get("actor_seat"),
                )
            except PlanCrossReviewPolicyError:
                diag["corrupt"] += 1
                continue
            span_key = _plan_span_key(record, plan_id, conflicting)
            made = _plan_artifacts(
                plan_id, record, visibility, context, span_key)
            spans.extend(made[0])
            flows.extend(made[1])
            markers.extend(made[2])
    tracks = (
        [_track("plan_cross_review", "Plan Cross Review", plugin_id)]
        if spans else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": markers,
        "diagnostics": {diag_key: diag},
        "meta": {"plan_ledger": meta},
    }


def _stage_status(value: object) -> str:
    text = _text(value)
    if text in TRACE_SPAN_STATUSES:
        return text
    return _STAGE_STATUS.get((text or "").lower(), "unknown")
