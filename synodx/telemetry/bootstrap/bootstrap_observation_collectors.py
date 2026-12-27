"""Layer 5: deterministic bootstrap observation collectors.

Reads dispatch telemetry, semantic checkpoints/rotation intents and trace
timelines into normalized observation dicts.  Business I/O callbacks are
injected by the caller so diagnostics and mock.patch targets stay bound to
the owning orchestration module.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.lifecycle.bootstrap_eval_policy import OBSERVATION_SCHEMA, compute_observation_event_id
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, list_pending_rotation_intents, list_semantic_checkpoints

_SLOW_SPAN_MS = 30000
_TRACE_SOURCE_FILTER = (
    "cli_dispatch", "mobile_turn", "session_ledger",
    "plan_review", "project_stage", "trellis_spec",
)


def _stable_fingerprint(value) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _make_observation(
    source_kind: str, source_record_id: str, failed_fingerprint: str,
    summary: str, *, slice_id: str = "", wp_id: str = "",
    cost_usd=None, tokens=None, observed_at=None,
) -> dict:
    return {
        "schema": OBSERVATION_SCHEMA,
        "event_id": compute_observation_event_id(
            source_kind, source_record_id, failed_fingerprint),
        "source_kind": source_kind,
        "source_record_id": source_record_id,
        "failed_fingerprint": failed_fingerprint,
        "slice_id": slice_id or "",
        "wp_id": wp_id or "",
        "summary": summary,
        "cost_usd": cost_usd,
        "tokens": tokens,
        "observed_at": observed_at,
        "citation_only": True,
    }


def _telemetry_tokens(record: Mapping):
    usage = record.get("token_usage")
    if not isinstance(usage, Mapping):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        return total
    parts = (usage.get("input_tokens"), usage.get("output_tokens"))
    if all(isinstance(item, int) and not isinstance(item, bool) and item >= 0
           for item in parts):
        return sum(parts)
    return None


def _telemetry_cost(record: Mapping):
    estimate = record.get("cost_estimate")
    if not isinstance(estimate, Mapping):
        return None
    if estimate.get("cost_source") == "unknown":
        return None
    cost = estimate.get("cost_usd")
    if (isinstance(cost, (int, float)) and not isinstance(cost, bool)
            and math.isfinite(float(cost)) and float(cost) >= 0):
        return round(float(cost), 6)
    return None


def _telemetry_observations(project_root, diagnostics: list, *,
                            read_dispatch_telemetry_records_fn=None) -> list[dict]:
    if read_dispatch_telemetry_records_fn is None:
        raise ValueError("read_dispatch_telemetry_records_fn_required")
    try:
        snapshot = read_dispatch_telemetry_records_fn(
            project_root, include_watched_exec=False,
            exclude_source_kinds=("watched_exec",))
    except (OSError, ValueError) as error:
        diagnostics.append({
            "code": "dispatch_telemetry_unreadable",
            "error": type(error).__name__,
        })
        return []
    records = snapshot.get("records") if isinstance(snapshot, Mapping) else []
    observations = []
    for record in records or ():
        if not isinstance(record, Mapping):
            continue
        if record.get("source_kind") == "watched_exec":
            continue
        reasons = []
        if record.get("ok") is False:
            reasons.append("dispatch_failed")
        semantic = record.get("semantic_state")
        if semantic not in (None, "ok"):
            reasons.append(f"semantic_state:{semantic}")
        if record.get("timed_out") is True:
            reasons.append("timeout")
        if record.get("error_code"):
            reasons.append(f"error:{record.get('error_code')}")
        if record.get("escalated") is True:
            reasons.append("rework_escalated")
        verdict = record.get("audit_verdict")
        if verdict in ("CHANGES_REQUESTED", "BLOCK"):
            reasons.append(f"audit_blocked:{verdict}")
        cost_usd = _telemetry_cost(record)
        if cost_usd is not None and cost_usd > 0:
            reasons.append("high_cost")
        if not reasons:
            continue
        dispatch_id = record.get("dispatch_id") or "dispatch"
        attempt = record.get("attempt_index")
        record_id = ":".join(str(part) for part in (
            dispatch_id, attempt if attempt is not None else 1,
            record.get("ts"), record.get("pool"), record.get("model"),
            record.get("role"),
        ))
        fingerprint = _stable_fingerprint({
            "reasons": sorted(reasons),
            "error_code": record.get("error_code"),
            "semantic_state": semantic,
            "timed_out": record.get("timed_out"),
            "audit_verdict": verdict,
        })
        observations.append(_make_observation(
            "dispatch_telemetry", record_id, fingerprint,
            ",".join(sorted(set(reasons))),
            slice_id=str(record.get("slice_id") or ""),
            wp_id=str(record.get("wp_id") or ""),
            cost_usd=cost_usd, tokens=_telemetry_tokens(record),
            observed_at=record.get("ts")))
    return observations


def _semantic_observations(project_root, diagnostics: list) -> list[dict]:
    observations = []
    try:
        checkpoints = list_semantic_checkpoints(project_root)
    except (ProjectSemanticStoreError, OSError, ValueError, sqlite3.Error) as error:
        diagnostics.append({
            "code": "semantic_checkpoints_unreadable",
            "error": type(error).__name__,
        })
        checkpoints = []
    for checkpoint in checkpoints or ():
        if not isinstance(checkpoint, Mapping):
            continue
        failed = checkpoint.get("failed_fingerprints") or []
        gaps = checkpoint.get("open_gaps") or []
        findings = checkpoint.get("open_findings") or []
        reasons = []
        if failed:
            reasons.append("checkpoint_failed_fingerprint")
        if gaps:
            reasons.append("checkpoint_target_drift_gap")
        if findings:
            reasons.append("checkpoint_open_findings")
        if not reasons:
            continue
        checkpoint_id = str(
            checkpoint.get("checkpoint_id") or checkpoint.get("anchor_id")
            or "checkpoint")
        fingerprint = _stable_fingerprint({
            "failed_fingerprints": failed,
            "open_gaps": gaps,
            "open_findings": findings,
        })
        verified = checkpoint.get("verified_at")
        if isinstance(verified, bool) or not isinstance(verified, (str, int, float)):
            verified = None
        observations.append(_make_observation(
            "semantic_checkpoint", checkpoint_id, fingerprint,
            ",".join(reasons),
            slice_id=str(checkpoint.get("slice_id") or ""),
            wp_id=str(checkpoint.get("wp_id") or ""),
            observed_at=verified))
    try:
        rotations = list_pending_rotation_intents(project_root)
    except (ProjectSemanticStoreError, OSError, ValueError, sqlite3.Error) as error:
        diagnostics.append({
            "code": "rotation_intents_unreadable",
            "error": type(error).__name__,
        })
        rotations = []
    for rotation in rotations or ():
        if not isinstance(rotation, Mapping):
            continue
        rotation_id = str(rotation.get("rotation_id") or "rotation")
        fingerprint = _stable_fingerprint({
            "stage": rotation.get("stage"),
            "rotation_id": rotation_id,
        })
        observed = rotation.get("committed_at") or rotation.get("created_at")
        if isinstance(observed, bool) or not isinstance(observed, (str, int, float)):
            observed = None
        observations.append(_make_observation(
            "rotation_intent", rotation_id, fingerprint,
            f"pending_rotation_stage:{rotation.get('stage')}",
            observed_at=observed))
    return observations


def _project_id_for_trace(project_root) -> str:
    root = Path(project_root)
    for rel in ("coordination/project-config.json",
                ".git/synodx/project-config.json"):
        path = root / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            continue
        if isinstance(data, Mapping):
            project_id = data.get("project_id")
            if isinstance(project_id, str) and project_id.strip():
                return project_id.strip()
    name = root.name
    return name if isinstance(name, str) and name.strip() else "project"


def _span_error_code(span: Mapping) -> str | None:
    raw = span.get("raw_detail")
    if isinstance(raw, Mapping) and raw.get("error_code"):
        return str(raw.get("error_code"))
    decision = span.get("scheduling_decision")
    if isinstance(decision, Mapping) and decision.get("reason_code"):
        return str(decision.get("reason_code"))
    return None


def _collect_trace_spans(project_root, project_id: str, diagnostics: list, *,
                         build_trace_timeline_fn=None) -> list:
    if build_trace_timeline_fn is None:
        raise ValueError("build_trace_timeline_fn_required")
    spans, cursor, seen_cursors = [], None, set()
    for _page_index in range(200):
        try:
            try:
                timeline = build_trace_timeline_fn(
                    project_root, project_id=project_id, cursor=cursor,
                    source_filter=_TRACE_SOURCE_FILTER)
            except TypeError as error:
                # Injected builders may not declare source_filter; keep their
                # pagination contract without broadening the filter itself.
                if "source_filter" not in str(error):
                    raise
                timeline = build_trace_timeline_fn(
                    project_root, project_id=project_id, cursor=cursor)
        except (OSError, ValueError, RuntimeError) as error:
            diagnostics.append({
                "code": "trace_timeline_unreadable",
                "error": type(error).__name__,
            })
            break
        if not isinstance(timeline, Mapping):
            break
        page_spans = timeline.get("spans")
        if isinstance(page_spans, list):
            spans.extend(page_spans)
        pagination = timeline.get("pagination")
        next_cursor = timeline.get("next_cursor")
        if next_cursor is None and isinstance(pagination, Mapping):
            next_cursor = pagination.get("next_cursor")
        if (not isinstance(next_cursor, str) or not next_cursor
                or next_cursor == cursor or next_cursor in seen_cursors):
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return spans


def _trace_observations(project_root, diagnostics: list, *,
                        build_trace_timeline_fn=None) -> list[dict]:
    if build_trace_timeline_fn is None:
        raise ValueError("build_trace_timeline_fn_required")
    project_id = _project_id_for_trace(project_root)
    spans = _collect_trace_spans(
        project_root, project_id, diagnostics,
        build_trace_timeline_fn=build_trace_timeline_fn)
    observations = []
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        if span.get("source_kind") == "watched_exec":
            continue
        status = span.get("status")
        duration = span.get("duration_ms")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            duration = None
        slow = duration is not None and float(duration) >= _SLOW_SPAN_MS
        raw_detail = span.get("raw_detail") if isinstance(
            span.get("raw_detail"), Mapping) else {}
        failed = status == "failed" or raw_detail.get("ok") is False
        if span.get("source_kind") == "cli_dispatch" and not slow:
            failed = False
        if not failed and not slow:
            continue
        span_id = str(span.get("span_id") or span.get("source_record_id") or "span")
        error_code = _span_error_code(span)
        reasons = []
        if failed:
            reasons.append("abnormal_span")
        if slow:
            reasons.append("slow_span")
        fingerprint = _stable_fingerprint({
            "status": status,
            "duration_ms": duration,
            "error_code": error_code,
            "slow": slow,
        })
        observations.append(_make_observation(
            "trace_span", span_id, fingerprint,
            ",".join(reasons) + (f":{error_code}" if error_code else ""),
            observed_at=span.get("ts_ms")))
    return observations
