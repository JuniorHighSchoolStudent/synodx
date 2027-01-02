"""Extracted submodule ``viewer_redaction_analytics`` from ``dashboard_viewer_redaction.py``."""

from __future__ import annotations

import copy

from synodx.interfaces.dashboard.viewer_redaction_primitives import (
    _ANALYTICS_OVERALL_FIELDS,
    _TASK_SUMMARY_VIEWER_FIELDS,
    _WATCHED_EXEC_RUNS_VIEWER_FIELDS,
    _report_bucket,
    _safe_int,
    redact_cost_summary_for_viewer,
    redact_public_prior_for_viewer,
    redact_token_summary_for_viewer,
)
from synodx.interfaces.dashboard.viewer_redaction_metrics import (
    _redact_group_rows_for_viewer,
    _redact_recommendations_for_viewer,
    redact_pool_quotas_for_viewer,
    redact_roster_drift_alerts_for_viewer,
)


def _safe_viewer_metric(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _redact_numeric_stats(raw, fields) -> dict:
    source = raw if isinstance(raw, dict) else {}
    return {
        key: _safe_viewer_metric(source.get(key))
        for key in fields
    }


def _redact_task_summary_for_viewer(raw) -> dict:
    return _redact_numeric_stats(raw, _TASK_SUMMARY_VIEWER_FIELDS)


def _redact_watched_exec_runs_for_viewer(raw) -> dict:
    return _redact_numeric_stats(raw, _WATCHED_EXEC_RUNS_VIEWER_FIELDS)


def redact_analytics_for_viewer(payload: dict) -> dict:
    data = payload if isinstance(payload, dict) else {}
    overall = data.get("overall")
    overall = overall if isinstance(overall, dict) else {}
    cooldowns = data.get("active_cooldowns")
    cooldown_count = len(cooldowns) if isinstance(cooldowns, list) else 0
    by_task = data.get("by_task") if isinstance(data.get("by_task"), dict) else {}
    return {
        "schema": copy.deepcopy(data.get("schema")),
        "window_days": copy.deepcopy(data.get("window_days")),
        "generated_at": copy.deepcopy(data.get("generated_at")),
        "corrupt_lines": _safe_int(data.get("corrupt_lines")),
        "project_id": copy.deepcopy(data.get("project_id")),
        "overall": {
            key: copy.deepcopy(overall.get(key))
            for key in _ANALYTICS_OVERALL_FIELDS
            if key in overall
        },
        "by_pool": [],
        "by_model": [],
        "by_task": [],
        "task_count": _safe_int(by_task.get("task_count")),
        "task_id_coverage_ratio": _safe_viewer_metric(by_task.get("task_id_coverage_ratio")),
        "by_role": _redact_group_rows_for_viewer(data.get("by_role"), "role"),
        "by_complexity": _redact_group_rows_for_viewer(
            data.get("by_complexity"), "complexity"),
        "active_cooldowns": [],
        "active_cooldown_count": cooldown_count,
        "task_summary": _redact_task_summary_for_viewer(data.get("task_summary")),
        "watched_exec_runs": _redact_watched_exec_runs_for_viewer(
            data.get("watched_exec_runs")),
        "recommendations": _redact_recommendations_for_viewer(data.get("recommendations")),
        "cost_summary": redact_cost_summary_for_viewer(data.get("cost_summary")),
        "pool_quotas": redact_pool_quotas_for_viewer(data.get("pool_quotas")),
        "roster_drift_alerts": redact_roster_drift_alerts_for_viewer(
            data.get("roster_drift_alerts")),
        "token_summary": redact_token_summary_for_viewer(data.get("token_summary")),
        "public_prior": redact_public_prior_for_viewer(data.get("public_prior")),
        "viewer": True,
        "redacted": True,
    }


from synodx.runtime.usage_vocab import AUDIT_VERDICTS as _AUDIT_VERDICT_NAMES


def _redact_report_cost_summary(summary: dict, *, cost_counts=None,
                                token_counts=None) -> dict:
    """Call counts and buckets only; no exact USD or token values."""
    total = _safe_int(summary.get("total_calls"))
    cost_bucket = _report_bucket(
        cost_counts, summary,
        (("known_count", "total_count"), ("known_count", "total_calls")),
        "cost_coverage_ratio", total)
    token_bucket = _report_bucket(
        token_counts, summary,
        (("known_count", "total_count"),
         ("token_covered_count", "total_count"),
         ("token_covered_count", "total_calls")),
        "token_coverage_ratio", total)
    raw_ratio = summary.get("free_call_ratio")
    free_ratio = (raw_ratio if isinstance(raw_ratio, (int, float))
                  and not isinstance(raw_ratio, bool) and raw_ratio == raw_ratio
                  else None)
    return {
        "total_calls": total,
        "exec_calls": _safe_int(summary.get("exec_calls")),
        "audit_calls": _safe_int(summary.get("audit_calls")),
        "free_calls": _safe_int(summary.get("free_calls")),
        "paid_calls": _safe_int(summary.get("paid_calls")),
        "unknown_cost_calls": _safe_int(summary.get("unknown_cost_calls")),
        "free_call_ratio": free_ratio,
        "token_coverage_bucket": token_bucket,
        "cost_coverage_bucket": cost_bucket,
        "has_known_cost": cost_bucket != "none",
        "redacted": True,
    }


def redact_cost_report_for_viewer(report: dict | None, *, cost_counts=None,
                                  token_counts=None) -> dict:
    """Whitelist projection of the execution cost report for viewers."""
    data = report if isinstance(report, dict) else {}
    raw_strata = data.get("strata")
    raw_strata = raw_strata if isinstance(raw_strata, dict) else {}
    strata = {}
    for name in ("free_exec", "paid_exec", "audit"):
        row = raw_strata.get(name)
        row = row if isinstance(row, dict) else {}
        strata[name] = {
            "calls": _safe_int(row.get("calls")),
            "weight_drift_alert": bool(row.get("weight_drift_alert")),
        }
    summary = data.get("cost_summary")
    summary = summary if isinstance(summary, dict) else {}
    verdicts = data.get("audit_verdicts")
    verdicts = verdicts if isinstance(verdicts, dict) else {}
    failures = data.get("runtime_failures")
    failures = failures if isinstance(failures, dict) else {}
    by_seat = data.get("by_seat")
    by_seat = by_seat if isinstance(by_seat, list) else []
    by_task = data.get("by_task") if isinstance(data.get("by_task"), dict) else {}
    config = data.get("config")
    config = config if isinstance(config, dict) else {}
    enabled = config.get("enabled_pools")
    enabled = enabled if isinstance(enabled, list) else []
    loaded = bool(config.get("public_prior_loaded"))
    status = str(config.get("public_prior_status")
                 or ("loaded" if loaded else "not_configured"))
    return {
        "schema": copy.deepcopy(data.get("schema")),
        "generated_at": copy.deepcopy(data.get("generated_at")),
        "since_ts": copy.deepcopy(data.get("since_ts")),
        "slice_id": copy.deepcopy(data.get("slice_id")),
        "window_days": copy.deepcopy(data.get("window_days")),
        "record_count": _safe_int(data.get("record_count")),
        "strata": strata,
        "cost_summary": _redact_report_cost_summary(
            summary, cost_counts=cost_counts, token_counts=token_counts),
        "audit_verdicts": {name: _safe_int(verdicts.get(name))
                           for name in _AUDIT_VERDICT_NAMES},
        "audit_rejections": _safe_int(data.get("audit_rejections")),
        "runtime_failures": {
            "total": _safe_int(failures.get("total")),
            "timeouts": _safe_int(failures.get("timeouts")),
        },
        "by_seat": [],
        "seat_count": len(by_seat),
        "by_task": [],
        "task_count": _safe_int(by_task.get("task_count")),
        "task_id_coverage_ratio": _safe_viewer_metric(by_task.get("task_id_coverage_ratio")),
        "config": {
            "public_prior_loaded": loaded,
            "public_prior_status": status,
            "enabled_pool_count": len(enabled),
        },
        "viewer": True,
        "redacted": True,
    }
