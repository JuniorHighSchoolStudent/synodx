"""Slice-level task grouping and execution telemetry summary (Layer 3)."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from functools import partial

from synodx.storage.analytics.analytics_cost_markdown import percentile
from synodx.storage.analytics.analytics_pricing_catalog import _optional_str
from synodx.storage.analytics.analytics_record_filters import _AnalyticsHooks, _record_source_kind
from synodx.storage.analytics.analytics_task_classifier import _classify_task_group_impl, _record_is_audit, _safe_int, _task_sort_key
from synodx.storage.analytics.analytics_timestamps import _record_ts_ms, _reduce_slice_task_status, _slice_cost_breakdown, _slice_group_wall_duration_ms, _slice_group_wp_count, _slice_subunit_outcomes, _slice_token_totals

_SLICE_TASK_STATUSES = (
    "succeeded", "failed", "cancelled", "in_progress", "pending", "unknown",
)


def _activity_cache_key(record: Mapping, now_ts) -> tuple | None:
    try:
        payload = json.dumps(
            record, sort_keys=True, ensure_ascii=False, default=str)
        hash(now_ts)
    except (TypeError, ValueError):
        return None
    return (payload, now_ts)


def _memoized_activity_check(activity_check):
    """Share one activity-evidence result across coexisting summaries."""
    if not callable(activity_check):
        return activity_check
    cache: dict[tuple, object] = {}

    def wrapped(record, now_ts):
        key = _activity_cache_key(record, now_ts)
        if key is not None and key in cache:
            return cache[key]
        result = activity_check(record, now_ts)
        if key is not None:
            cache[key] = result
        return result

    return wrapped


def _resolve_record_slice_id(
    record: Mapping, dispatch_slice_map: Mapping | None,
) -> str | None:
    slice_id = _optional_str(record.get("slice_id"))
    if slice_id is not None:
        return slice_id
    if not isinstance(dispatch_slice_map, Mapping):
        return None
    dispatch_id = _optional_str(record.get("dispatch_id"))
    if dispatch_id is None:
        return None
    mapped = dispatch_slice_map.get(dispatch_id)
    if isinstance(mapped, str) and mapped.strip():
        return mapped.strip()
    return None


def _slice_task_group_key(
    record: Mapping, idx: int, dispatch_slice_map: Mapping | None,
) -> tuple:
    slice_id = _resolve_record_slice_id(record, dispatch_slice_map)
    if slice_id is not None:
        return ("slice", slice_id)
    kind = _record_source_kind(record)
    if kind == "mobile_turn":
        ident = (_optional_str(record.get("turn_id"))
                 or _optional_str(record.get("dispatch_id"))
                 or f"anon:{idx}")
        return ("mobile_turn", ident)
    dispatch_id = _optional_str(record.get("dispatch_id"))
    return ("unattributed_dispatch", dispatch_id or f"anon:{idx}")


def _slice_subunit_key(record: Mapping, idx: int) -> tuple:
    ident = (_optional_str(record.get("wp_id"))
             or _optional_str(record.get("dispatch_id"))
             or f"anon:{idx}")
    return (_record_source_kind(record), ident)


def _collect_slice_task_groups(
    records: Sequence[Mapping], dispatch_slice_map: Mapping | None,
) -> dict[tuple, dict]:
    groups: dict[tuple, dict] = {}
    for idx, record in enumerate(records):
        if _record_is_audit(record):
            continue
        key = _slice_task_group_key(record, idx, dispatch_slice_map)
        entry = groups.setdefault(key, {"records": [], "subunits": {}})
        entry["records"].append((idx, record))
        sub_key = _slice_subunit_key(record, idx)
        entry["subunits"].setdefault(sub_key, []).append((idx, record))
    return groups


def _dispatch_recency_key(
    dispatch_id: str, ordered: Sequence[tuple[int, Mapping]],
) -> tuple:
    attempts = 0
    latest = -1.0
    for _idx, record in ordered:
        attempts = max(attempts, _safe_int(record.get("attempt_index"), 0))
        finished = record.get("finished_at")
        if (
            isinstance(finished, (int, float))
            and not isinstance(finished, bool)
            and math.isfinite(finished)
            and finished >= 0
        ):
            latest = max(latest, float(finished))
            continue
        ts_ms = _record_ts_ms(record)
        if ts_ms is not None:
            latest = max(latest, ts_ms)
    return (latest, attempts, dispatch_id)


def _classify_subunit_dispatches_impl(
    attempts: Sequence[tuple[int, Mapping]], *,
    project_root=None, state_dir=None, project_id: str | None = None,
    activity_check=None, now_ts: int | float | None = None,
    hooks: _AnalyticsHooks,
) -> str:
    buckets: dict[str, list[tuple[int, Mapping]]] = {}
    for idx, record in attempts:
        dispatch_id = _optional_str(record.get("dispatch_id")) or ""
        buckets.setdefault(dispatch_id, []).append((idx, record))
    latest: tuple[tuple, str] | None = None
    for dispatch_id, group in buckets.items():
        ordered = sorted(group, key=_task_sort_key)
        outcome = _classify_task_group_impl(
            ordered, project_root=project_root, state_dir=state_dir,
            project_id=project_id, activity_check=activity_check, now_ts=now_ts,
            hooks=hooks,
        )
        candidate = (_dispatch_recency_key(dispatch_id, ordered), outcome)
        if latest is None or candidate[0] > latest[0]:
            latest = candidate
    return latest[1] if latest is not None else "unknown"


def _build_slice_task_summary_impl(
    records: Sequence[Mapping], *,
    project_root=None, state_dir=None,
    project_id: str | None = None,
    activity_check=None,
    now_ts: int | float | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
    hooks: _AnalyticsHooks,
) -> dict:
    """Build task/slice-level execution telemetry summary across interfaces."""
    check_ts = time.time() if (now_ts is None and callable(activity_check)) else now_ts
    groups = _collect_slice_task_groups(records, dispatch_slice_map)
    counts = {name: 0 for name in _SLICE_TASK_STATUSES}
    wall_durations: list[float] = []
    wp_counts: list[int] = []
    unattributed = 0
    for key, entry in groups.items():
        if key[0] == "unattributed_dispatch":
            unattributed += 1
        outcomes = _slice_subunit_outcomes(
            entry["subunits"],
            classify_subunits_fn=partial(_classify_subunit_dispatches_impl, hooks=hooks),
            project_root=project_root, state_dir=state_dir,
            project_id=project_id, activity_check=activity_check, now_ts=check_ts,
        )
        status = _reduce_slice_task_status(outcomes)
        counts[status] += 1
        wp_counts.append(_slice_group_wp_count(entry["records"]))
        if status in ("succeeded", "failed"):
            wall = _slice_group_wall_duration_ms(entry["records"])
            if wall is not None:
                wall_durations.append(wall)
    completed = counts["succeeded"] + counts["failed"]
    audit_calls = sum(1 for record in records if _record_is_audit(record))
    average_wps = (round(sum(wp_counts) / len(wp_counts), 2)
                   if wp_counts else None)
    return {
        "unit": "slice_task",
        "status_scope": "execution_telemetry",
        "total_tasks": len(groups),
        "completed_tasks": completed,
        "succeeded_tasks": counts["succeeded"],
        "failed_tasks": counts["failed"],
        "cancelled_tasks": counts["cancelled"],
        "in_progress_tasks": counts["in_progress"],
        "pending_tasks": counts["pending"],
        "unknown_tasks": counts["unknown"],
        "unattributed_dispatch_count": unattributed,
        "task_success_rate": (round(counts["succeeded"] / completed, 4)
                              if completed > 0 else None),
        "p50_task_wall_duration_ms": percentile(wall_durations, 50.0),
        "avg_wps_per_task": average_wps,
        "audit_calls": audit_calls,
        "cost_breakdown": _slice_cost_breakdown(
            records, pricing_table=pricing_table, public_prior=public_prior,
            allow_prior_fallback=allow_prior_fallback),
        "token_totals": _slice_token_totals(records),
    }
