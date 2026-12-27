"""Telemetry timestamp normalization and slice group metrics (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost, summarize_cost_breakdown
from synodx.storage.analytics.analytics_cost_report import _TOKEN_TOTAL_KEYS
from synodx.storage.analytics.analytics_pricing_catalog import _optional_str
from synodx.storage.analytics.analytics_report_facts import _is_audit_role


def _record_ts_ms(record: Mapping) -> float | None:
    raw = record.get("ts")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        return None
    return value * 1000.0


def _timestamps_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _timestamp_result(*, started, finished, display, duration, basis,
                      clamped: bool = False) -> dict:
    return {
        "started_at_ms": started,
        "finished_at_ms": finished,
        "display_ts_ms": display,
        "duration_ms": duration,
        "timestamp_basis": basis,
        "clamped": bool(clamped),
    }


def _normalize_explicit_ms(started, finished, dur) -> dict:
    if started is not None and finished is not None:
        if finished < started:
            return _timestamp_result(
                started=None, finished=None, display=None,
                duration=None, basis="invalid_inverted")
        return _timestamp_result(
            started=started, finished=finished, display=started,
            duration=dur if dur is not None else finished - started,
            basis="explicit_ms")
    if started is not None:
        return _timestamp_result(
            started=started, finished=None if dur is None else started + dur,
            display=started, duration=dur, basis="explicit_ms_derived")
    if dur is not None:
        raw = finished - dur
        clamped_start = max(0.0, raw)
        return _timestamp_result(
            started=clamped_start, finished=finished, display=clamped_start,
            duration=dur, basis="explicit_ms_derived", clamped=raw < 0)
    return _timestamp_result(
        started=None, finished=finished, display=finished,
        duration=None, basis="explicit_finish_instant")


def _normalize_legacy_start_ts(ts_ms, dur, basis: str) -> dict:
    return _timestamp_result(
        started=ts_ms, finished=None if dur is None else ts_ms + dur,
        display=ts_ms, duration=dur, basis=basis)


def _normalize_legacy_exec_finish_ts(ts_ms, dur) -> dict:
    if dur is None:
        return _timestamp_result(
            started=None, finished=ts_ms, display=ts_ms,
            duration=None, basis="legacy_exec_finish_ts_instant")
    raw = ts_ms - dur
    started = max(0.0, raw)
    return _timestamp_result(
        started=started, finished=ts_ms, display=started,
        duration=dur, basis="legacy_exec_finish_ts", clamped=raw < 0)


def _is_start_timestamp_role(record: Mapping) -> bool:
    role = record.get("role")
    return (_is_audit_role(role)
            or str(role or "").strip().upper().startswith("PLAN")
            or _optional_str(record.get("audit_verdict")) is not None)


def normalize_telemetry_timestamps(record: Mapping) -> dict:
    """Normalize explicit ms, legacy ts_ms and legacy second ts to a unified basis."""
    rec = record if isinstance(record, Mapping) else {}
    dur = _timestamps_number(rec.get("duration_ms"))
    started = _timestamps_number(rec.get("started_at_ms"))
    finished = _timestamps_number(rec.get("finished_at_ms"))
    if started is not None or finished is not None:
        return _normalize_explicit_ms(started, finished, dur)
    legacy_ms = _timestamps_number(rec.get("ts_ms"))
    if legacy_ms is not None:
        return _normalize_legacy_start_ts(legacy_ms, dur, "legacy_ts_ms")
    raw_ts = _timestamps_number(rec.get("ts"))
    ts_ms = None if raw_ts is None else raw_ts * 1000.0
    if ts_ms is None:
        return _timestamp_result(
            started=None, finished=None, display=None,
            duration=dur, basis="unknown")
    source_kind = rec.get("source_kind")
    if source_kind in ("mobile_turn", "watched_exec"):
        return _normalize_legacy_start_ts(ts_ms, dur, "legacy_start_ts")
    if source_kind in (None, "cli_dispatch"):
        if _is_start_timestamp_role(rec):
            return _normalize_legacy_start_ts(ts_ms, dur, "legacy_audit_start_ts")
        return _normalize_legacy_exec_finish_ts(ts_ms, dur)
    return _timestamp_result(
        started=None, finished=None, display=None,
        duration=dur, basis="unknown")


def _slice_group_wall_duration_ms(
    records: Sequence[tuple[int, Mapping]],
) -> float | None:
    spans: list[tuple[float, float, float | None]] = []
    for _idx, record in records:
        norm = normalize_telemetry_timestamps(record)
        start, end, duration = norm["started_at_ms"], norm["finished_at_ms"], norm["duration_ms"]
        if start is not None and end is not None:
            spans.append((start, max(end, start), duration))
        elif start is not None:
            spans.append((start, start + (duration or 0.0), duration))
        elif end is not None:
            spans.append((end, end, duration))
    if not spans:
        return None
    wall = max(end for _ts, end, _duration in spans) - min(
        start for start, _end, _duration in spans)
    if wall == 0 and len(spans) == 1 and spans[0][2] is not None:
        return spans[0][2]
    return wall


def _slice_group_wp_count(records: Sequence[tuple[int, Mapping]]) -> int:
    wp_ids = {
        wp for _idx, record in records
        if (wp := _optional_str(record.get("wp_id"))) is not None
    }
    return len(wp_ids) if wp_ids else 1


def _slice_cost_breakdown(
    records: Sequence[Mapping], *,
    pricing_table: Mapping | None, public_prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> dict:
    enriched: list[dict] = []
    for record in records:
        effective = resolve_effective_record_cost(
            record, pricing_table=pricing_table, prior=public_prior,
            allow_prior_fallback=allow_prior_fallback)
        row = dict(record)
        row["cost_estimate"] = effective
        enriched.append(row)
    return summarize_cost_breakdown(enriched)


def _slice_token_totals(records: Sequence[Mapping]) -> dict:
    totals: dict[str, int | None] = {key: None for key in _TOKEN_TOTAL_KEYS}
    covered = 0
    for record in records:
        usage = record.get("token_usage")
        if not isinstance(usage, Mapping):
            continue
        has_count = False
        for key in _TOKEN_TOTAL_KEYS:
            value = usage.get(key)
            if (isinstance(value, int) and not isinstance(value, bool)
                    and value >= 0):
                has_count = True
                current = totals[key]
                totals[key] = value if current is None else current + value
        if usage.get("usage_source") == "runtime_reported" and has_count:
            covered += 1
    totals["token_covered_calls"] = covered
    totals["total_calls"] = len(records)
    return totals


def _slice_subunit_outcomes(
    subunits: Mapping[tuple, list[tuple[int, Mapping]]], *,
    classify_subunits_fn, project_root=None, state_dir=None,
    project_id: str | None = None, activity_check=None,
    now_ts: int | float | None = None,
) -> list[str]:
    return [
        classify_subunits_fn(
            attempts, project_root=project_root, state_dir=state_dir,
            project_id=project_id, activity_check=activity_check, now_ts=now_ts,
        )
        for attempts in subunits.values()
    ]


def _reduce_slice_task_status(outcomes: Sequence[str]) -> str:
    if not outcomes:
        return "unknown"
    if "failed" in outcomes:
        return "failed"
    if "in_progress" in outcomes:
        return "in_progress"
    if "pending" in outcomes:
        return "pending"
    if all(outcome == "cancelled" for outcome in outcomes):
        return "cancelled"
    if all(outcome == "succeeded" for outcome in outcomes):
        return "succeeded"
    return "unknown"
