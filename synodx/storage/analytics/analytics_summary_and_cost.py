"""Analytics summaries and execution cost report orchestration (Layer 3)."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path

from synodx.storage.analytics import analytics_cost_report as _analytics_cost_report
from synodx.storage.analytics.analytics_cost_markdown import _build_recommendations, _compute_group_metrics, _group_by_key, percentile
from synodx.storage.analytics.analytics_record_filters import DISPATCH_ANALYTICS_SCHEMA, _UNSET, _AnalyticsHooks, _record_matches_filter, _validate_source_filter
from synodx.storage.analytics.analytics_slice_summary import _build_slice_task_summary_impl, _memoized_activity_check, _resolve_record_slice_id
from synodx.storage.analytics.analytics_task_classifier import _classify_task_group_impl, _known_free_share, _record_is_audit, _summarize_watched_exec_runs, _task_audit_counts, _task_duration_total, _task_group_key, _task_sort_key
from synodx.storage.analytics.analytics_task_cost import build_task_cost_summary
from synodx.storage.analytics.analytics_telemetry_read import _telemetry_cutoff


def _build_task_summary_impl(
    records: list[dict], watched_exec_runs: dict, *,
    project_root=None, state_dir=None,
    project_id: str | None = None,
    activity_check=None,
    now_ts: int | float | None = None,
    hooks: _AnalyticsHooks,
) -> dict:
    audit_calls, audit_succeeded, audit_failed = _task_audit_counts(records)
    groups: dict[tuple, list[tuple[int, dict]]] = {}
    for idx, record in enumerate(records):
        if _record_is_audit(record):
            continue
        groups.setdefault(_task_group_key(record, idx), []).append((idx, record))
    check_ts = time.time() if (now_ts is None and callable(activity_check)) else now_ts
    completed = succeeded = failed = in_progress = pending = unknown = cancelled = 0
    task_durations: list[float] = []
    for attempts in groups.values():
        ordered = sorted(attempts, key=_task_sort_key)
        outcome = _classify_task_group_impl(
            ordered, project_root=project_root, state_dir=state_dir,
            project_id=project_id, activity_check=activity_check, now_ts=check_ts,
            hooks=hooks,
        )
        if outcome == "cancelled":
            cancelled += 1
        elif outcome == "pending":
            pending += 1
        elif outcome == "in_progress":
            in_progress += 1
        elif outcome in ("succeeded", "failed"):
            completed += 1
            if outcome == "succeeded":
                succeeded += 1
            else:
                failed += 1
            total_duration = _task_duration_total(ordered)
            if total_duration is not None:
                task_durations.append(total_duration)
        else:
            unknown += 1
    free_known, total_known, free_share = _known_free_share(records)
    return {
        "unit": "dispatch_group",
        "completed_tasks": completed,
        "succeeded_tasks": succeeded,
        "failed_tasks": failed,
        "in_progress_tasks": in_progress,
        "pending_tasks": pending,
        "unknown_tasks": unknown,
        "cancelled_tasks": cancelled,
        "task_success_rate": round(succeeded / completed, 4) if completed > 0 else None,
        "p50_task_duration_ms": percentile(task_durations, 50.0),
        "audit_calls": audit_calls,
        "audit_succeeded": audit_succeeded,
        "audit_failed": audit_failed,
        "watched_exec_runs": watched_exec_runs,
        "free_share_known_count": free_known,
        "free_share_total_known": total_known,
        "known_free_call_share": free_share,
    }


def _filter_records_by_slice(
    records: list[dict], slice_id: str | None,
    dispatch_slice_map: Mapping | None,
) -> list[dict]:
    if slice_id is None:
        return records
    return [
        record for record in records
        if _resolve_record_slice_id(record, dispatch_slice_map) == slice_id
    ]


def _summarize_watched_scan_impl(
    project_root, *, window_days, now_ts, state_dir, telemetry_path,
    since_ts, slice_id, project_id, dispatch_slice_map=None, task_id=None,
    hooks: _AnalyticsHooks,
) -> dict:
    extra = {"task_id": task_id} if task_id is not None else {}
    records, _corrupt = hooks.load_dispatch_telemetry(
        project_root, window_days=window_days, now_ts=now_ts,
        state_dir=state_dir, telemetry_path=telemetry_path, since_ts=since_ts,
        slice_id=None, source_kind="watched_exec",
        include_watched_exec=True, project_id=project_id, **extra,
    )
    records = _filter_records_by_slice(records, slice_id, dispatch_slice_map)
    return _summarize_watched_exec_runs(records)


def _resolve_analytics_pricing_inputs_impl(
    project_root: str | Path,
    *,
    pricing_table,
    public_prior,
    allow_prior_fallback: bool | None,
    global_config_path: str | Path | None,
    project_config_path: str | Path | None,
    hooks: _AnalyticsHooks,
) -> tuple[Mapping | None, Mapping | None, bool]:
    if pricing_table is _UNSET and public_prior is _UNSET:
        loaded_table, loaded_prior, loaded_allow = hooks.load_slice_pricing_context(
            project_root,
            global_config_path=global_config_path,
            project_config_path=project_config_path,
        )
        return (
            loaded_table,
            loaded_prior,
            loaded_allow if allow_prior_fallback is None else bool(allow_prior_fallback),
        )
    return (
        None if pricing_table is _UNSET else pricing_table,
        None if public_prior is _UNSET else public_prior,
        True if allow_prior_fallback is None else bool(allow_prior_fallback),
    )


def summarize_dispatch_analytics_impl(
    project_root: str | Path, *,
    window_days: int | float | None = 30,
    now_ts: int | float | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    since_ts: int | None = None,
    slice_id: str | None = None,
    task_id: str | None = None,
    source_kind: str = "all",
    project_id: str | None = None,
    activity_check=None,
    pricing_table: Mapping | None = _UNSET,
    public_prior: Mapping | None = _UNSET,
    dispatch_slice_map: Mapping[str, str] | None = None,
    global_config_path: str | Path | None = None,
    project_config_path: str | Path | None = None,
    allow_prior_fallback: bool | None = None,
    hooks: _AnalyticsHooks,
) -> dict:
    """Summarize dispatch telemetry into overall, grouped, and advisory metrics."""
    if source_kind is None:
        source_kind = "all"
    _validate_source_filter(source_kind)
    raw_now = time.time() if now_ts is None else now_ts
    stamp = int(raw_now)
    include_watched = source_kind == "watched_exec"
    load_extra = {"task_id": task_id} if task_id is not None else {}
    records, corrupt_lines = hooks.load_dispatch_telemetry(
        project_root,
        window_days=window_days, now_ts=stamp,
        state_dir=state_dir, telemetry_path=telemetry_path,
        since_ts=since_ts, slice_id=None, source_kind=source_kind,
        include_watched_exec=include_watched, project_id=project_id, **load_extra,
    )
    records = _filter_records_by_slice(records, slice_id, dispatch_slice_map)
    watched_exec_runs = _summarize_watched_scan_impl(
        project_root, window_days=window_days, now_ts=stamp,
        state_dir=state_dir, telemetry_path=telemetry_path, since_ts=since_ts,
        slice_id=slice_id, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map, task_id=task_id, hooks=hooks,
    )
    turn_root = None if (telemetry_path is not None and state_dir is None) else project_root
    shared_activity_check = _memoized_activity_check(activity_check)
    task_summary = _build_task_summary_impl(
        records, watched_exec_runs,
        project_root=turn_root, state_dir=state_dir,
        project_id=project_id, activity_check=shared_activity_check, now_ts=raw_now,
        hooks=hooks,
    )
    resolved_pricing, resolved_prior, resolved_allow_prior = _resolve_analytics_pricing_inputs_impl(
        project_root, pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback, global_config_path=global_config_path,
        project_config_path=project_config_path, hooks=hooks)
    slice_task_summary = _build_slice_task_summary_impl(
        records, project_root=turn_root, state_dir=state_dir, project_id=project_id,
        activity_check=shared_activity_check, now_ts=raw_now, dispatch_slice_map=dispatch_slice_map,
        pricing_table=resolved_pricing, public_prior=resolved_prior,
        allow_prior_fallback=resolved_allow_prior, hooks=hooks)
    by_pool = _group_by_key(records, lambda r: (str(r.get("pool") or "unknown"),), lambda k, _g: {"pool": k[0]})
    by_model = _group_by_key(records, lambda r: (str(r.get("pool") or "unknown"), str(r.get("model") or "unknown")),
                             lambda k, _g: {"pool": k[0], "model": k[1], "profile_id": f"{k[0]}/{k[1]}"})
    by_role = _group_by_key(records, lambda r: (str(r.get("role") or "unknown"),), lambda k, _g: {"role": k[0]})
    by_complexity = _group_by_key(records, lambda r: (str(r.get("complexity") or "unknown"),), lambda k, _g: {"complexity": k[0]})
    enriched_for_tasks, _ = _enrich_records_with_cost_impl(
        records, pricing_table=resolved_pricing, prior=resolved_prior, allow_prior_fallback=resolved_allow_prior)
    summary = {
        "schema": DISPATCH_ANALYTICS_SCHEMA, "window_days": window_days,
        "generated_at": stamp, "source_kind": source_kind,
        "corrupt_lines": corrupt_lines, "overall": _compute_group_metrics(records),
        "by_pool": by_pool, "by_model": by_model, "by_role": by_role,
        "by_complexity": by_complexity,
        "by_task": build_task_cost_summary(enriched_for_tasks, include_calls=True),
        "recommendations": _build_recommendations(records, by_pool, by_model),
        "task_summary": task_summary, "slice_task_summary": slice_task_summary,
        "watched_exec_runs": watched_exec_runs,
    }
    if slice_id is not None:
        summary["slice_id"] = slice_id
    if task_id is not None:
        summary["task_id"] = task_id
    if since_ts is not None:
        summary["since_ts"] = int(since_ts)
    return summary


def _cost_report_cutoff(since_ts, now_ts, window_days) -> int | None:
    return _telemetry_cutoff(now_ts, window_days, since_ts)


def _report_records_impl(
    project_root, *, since_ts, slice_id, window_days, now_ts,
    state_dir, telemetry_path, source_kind="all", project_id=None,
    include_watched_exec=False, dispatch_slice_map=None, task_id=None,
    hooks: _AnalyticsHooks,
) -> tuple[list[dict], int]:
    cutoff = _cost_report_cutoff(since_ts, now_ts, window_days)
    records, _corrupt = hooks.load_dispatch_telemetry(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path,
        source_kind=source_kind, include_watched_exec=include_watched_exec,
        project_id=project_id,
    )
    eligible: list[dict] = []
    for record in records:
        try:
            stamp = int(record.get("ts", 0))
        except (TypeError, ValueError):
            continue
        if cutoff is not None and stamp < cutoff:
            continue
        if not _record_matches_filter(record, source_kind, None, task_id=task_id):
            continue
        eligible.append(record)
    return _filter_records_by_slice(eligible, slice_id, dispatch_slice_map), cutoff


def _enrich_records_with_cost_impl(
    records: Sequence[Mapping],
    *,
    pricing_table: Mapping | None,
    prior: Mapping | None,
    allow_prior_fallback: bool = True,
) -> tuple[list[dict], dict]:
    from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost, summarize_cost_breakdown
    enriched: list[dict] = []
    for record in records:
        estimate = resolve_effective_record_cost(
            record,
            pricing_table=pricing_table,
            prior=prior,
            allow_prior_fallback=allow_prior_fallback,
        )
        row = dict(record)
        row["cost_estimate"] = estimate
        enriched.append(row)
    return enriched, summarize_cost_breakdown(enriched)


def build_execution_cost_report_impl(
    project_root: str | Path, *,
    since_ts: int | None = None,
    slice_id: str | None = None,
    task_id: str | None = None,
    source_kind: str = "all",
    window_days: int = 7,
    now_ts: int | float | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    strict_public_prior: bool = True,
    project_id: str | None = None,
    activity_check=None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    pricing_table=_UNSET,
    allow_prior_fallback: bool | None = None,
    hooks: _AnalyticsHooks,
) -> dict:
    """Thin call-time injection wrapper around analytics_cost_report."""
    return _analytics_cost_report.build_execution_cost_report(
        project_root,
        since_ts=since_ts, slice_id=slice_id, task_id=task_id, source_kind=source_kind,
        window_days=window_days, now_ts=now_ts,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
        state_dir=state_dir, telemetry_path=telemetry_path,
        strict_public_prior=strict_public_prior, project_id=project_id,
        activity_check=activity_check, dispatch_slice_map=dispatch_slice_map,
        pricing_table=pricing_table, allow_prior_fallback=allow_prior_fallback,
        _report_records_fn=partial(_report_records_impl, hooks=hooks),
        _build_task_summary_fn=partial(_build_task_summary_impl, hooks=hooks),
        _enrich_records_with_cost_fn=_enrich_records_with_cost_impl,
        _validate_source_filter_fn=_validate_source_filter,
        _summarize_watched_exec_runs_fn=_summarize_watched_exec_runs,
        _resolve_pricing_fn=hooks.resolve_local_pricing_context,
        _load_slice_pricing_fn=hooks.load_slice_pricing_context,
        _unset_sentinel=_UNSET,
    )
