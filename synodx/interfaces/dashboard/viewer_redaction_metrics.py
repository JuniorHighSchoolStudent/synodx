"""Extracted submodule ``viewer_redaction_metrics`` from ``dashboard_viewer_redaction.py``."""

from __future__ import annotations

import copy

from synodx.interfaces.dashboard.viewer_redaction_primitives import (
    _ANALYTICS_OVERALL_FIELDS,
    _COST_COVERAGE_STATUSES,
    _LESSON_STATES,
    _PLAN_CROSS_REVIEW_MODES,
    _QUORUM_SHORTAGE_STRATEGIES,
    _QUOTA_EXHAUSTED_STATUSES,
    _QUOTA_STATUSES,
    _TRIAL_STATUSES,
    _safe_int,
    redact_cost_summary_for_viewer,
    redact_public_prior_for_viewer,
    redact_token_summary_for_viewer,
)


def redact_pool_quotas_for_viewer(quotas: dict | None) -> dict:
    data = quotas if isinstance(quotas, dict) else {}
    pools = data.get("pools")
    if isinstance(pools, dict) and pools:
        statuses = []
        low_count = 0
        exhausted_count = 0
        for row in pools.values():
            if not isinstance(row, dict):
                statuses.append("unknown")
                continue
            raw_status = str(row.get("status") or "unknown").strip().lower()
            if raw_status in _QUOTA_EXHAUSTED_STATUSES or row.get("quota_exhausted") is True:
                exhausted_count += 1
                statuses.append("exhausted")
            elif raw_status == "low" or row.get("quota_low") is True:
                low_count += 1
                statuses.append("low")
            elif raw_status in ("ok", "unknown"):
                statuses.append(raw_status)
            else:
                statuses.append("unknown")
        pool_count = len(pools)
        if exhausted_count:
            status = "exhausted"
        elif low_count:
            status = "low"
        elif statuses and all(item == "unknown" for item in statuses):
            status = "unknown"
        elif any(item == "ok" for item in statuses):
            status = "ok"
        else:
            status = "unknown"
    else:
        pool_count = _safe_int(data.get("pool_count"))
        low_count = _safe_int(data.get("low_count"))
        exhausted_count = _safe_int(data.get("exhausted_count"))
        status = str(data.get("status") or "unknown").strip().lower()
        if status in _QUOTA_EXHAUSTED_STATUSES:
            status = "exhausted"
        elif status not in _QUOTA_STATUSES:
            status = "unknown"
        if pool_count <= 0 and not data.get("redacted"):
            status, low_count, exhausted_count = "unknown", 0, 0
    return {
        "status": status,
        "pool_count": pool_count,
        "low_count": low_count,
        "exhausted_count": exhausted_count,
        "redacted": True,
    }


def redact_roster_drift_alerts_for_viewer(alerts: list | None) -> dict:
    if isinstance(alerts, dict) and alerts.get("redacted") is True:
        count = _safe_int(alerts.get("alert_count"))
        has_alert = bool(alerts.get("has_drift_alert")) if "has_drift_alert" in alerts else count > 0
        return {"alert_count": count, "has_drift_alert": has_alert, "redacted": True}
    rows = alerts if isinstance(alerts, list) else []
    count = len(rows)
    return {"alert_count": count, "has_drift_alert": count > 0, "redacted": True}


def _redact_voice_for_viewer(value) -> dict:
    voice = value if isinstance(value, dict) else {}
    tiers = []
    for tier in voice.get("tiers") or []:
        if isinstance(tier, dict):
            tiers.append({
                key: copy.deepcopy(tier.get(key))
                for key in ("tier", "id", "requires_https", "available")
                if key in tier
            })
    return {
        "available": bool(voice.get("available")),
        "local_only": bool(voice.get("local_only")),
        "cloud_upload": bool(voice.get("cloud_upload")),
        "tiers": tiers,
    }


def _viewer_advisory_enabled(value):
    return value if isinstance(value, bool) else None


def _viewer_advisory_seat_count(value):
    return value if type(value) is int and 0 <= value <= 4 else None


def _viewer_allowed_choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def redact_summary_for_viewer(payload: dict) -> dict:
    data = payload if isinstance(payload, dict) else {}
    effective = data.get("effective_config")
    effective = effective if isinstance(effective, dict) else {}
    discovery = data.get("discovery")
    discovery = discovery if isinstance(discovery, dict) else {}
    pools = discovery.get("pools")
    models = discovery.get("models")
    projects = []
    for item in data.get("projects") or []:
        if isinstance(item, dict):
            projects.append({
                "project_id": copy.deepcopy(item.get("project_id")),
                "mode": copy.deepcopy(item.get("mode")),
            })
    cooldowns = data.get("active_cooldowns")
    cooldown_count = len(cooldowns) if isinstance(cooldowns, list) else 0
    return {
        "schema": copy.deepcopy(data.get("schema")),
        "project_id": copy.deepcopy(data.get("project_id")),
        "projects": projects,
        "effective_config": {
            "project_id": copy.deepcopy(effective.get("project_id")),
            "mode": copy.deepcopy(effective.get("mode")),
            "quorum_min_reviewers": copy.deepcopy(effective.get("quorum_min_reviewers")),
            "quorum_min_supervisors": copy.deepcopy(effective.get("quorum_min_supervisors")),
            "advisory_seats_enabled": _viewer_advisory_enabled(
                effective.get("advisory_seats_enabled")),
            "advisory_seat_count": _viewer_advisory_seat_count(
                effective.get("advisory_seat_count")),
            "audit_quorum_shortage_strategy": _viewer_allowed_choice(
                effective.get("audit_quorum_shortage_strategy"),
                _QUORUM_SHORTAGE_STRATEGIES),
            "plan_cross_review_mode": _viewer_allowed_choice(
                effective.get("plan_cross_review_mode"),
                _PLAN_CROSS_REVIEW_MODES),
        },
        "project_sha256": copy.deepcopy(data.get("project_sha256")),
        "global_sha256": copy.deepcopy(data.get("global_sha256")),
        "discovery": {
            "pool_count": len(pools) if isinstance(pools, list) else 0,
            "model_count": len(models) if isinstance(models, list) else 0,
            "scanned_at": copy.deepcopy(discovery.get("scanned_at")),
        },
        "active_cooldowns": [],
        "active_cooldown_count": cooldown_count,
        "voice_capabilities": _redact_voice_for_viewer(data.get("voice_capabilities")),
        "cost_summary": redact_cost_summary_for_viewer(data.get("cost_summary")),
        "pool_quotas": redact_pool_quotas_for_viewer(data.get("pool_quotas")),
        "roster_drift_alerts": redact_roster_drift_alerts_for_viewer(
            data.get("roster_drift_alerts")),
        "token_summary": redact_token_summary_for_viewer(data.get("token_summary")),
        "public_prior": redact_public_prior_for_viewer(data.get("public_prior")),
        "viewer": True,
        "redacted": True,
    }


def _redact_recommendations_for_viewer(value) -> dict:
    rec = value if isinstance(value, dict) else {}
    e3 = rec.get("e3_routing_summary")
    e3 = e3 if isinstance(e3, dict) else {}
    cooldown = rec.get("cooldown_candidates")
    hints = rec.get("weight_hints")
    return {
        "cooldown_candidate_count": len(cooldown) if isinstance(cooldown, list) else 0,
        "weight_hint_count": len(hints) if isinstance(hints, list) else 0,
        "e3_routing_summary": {
            key: copy.deepcopy(e3.get(key))
            for key in ("e3_attempts", "e3_success_rate", "e3_escalation_rate",
                        "zero_credit_attempts", "zero_credit_share")
            if key in e3
        },
    }


def _redact_group_rows_for_viewer(rows, label_key: str) -> list[dict]:
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        safe = {}
        if label_key in row:
            safe[label_key] = copy.deepcopy(row.get(label_key))
        for key in _ANALYTICS_OVERALL_FIELDS:
            if key in row:
                safe[key] = copy.deepcopy(row.get(key))
        result.append(safe)
    return result


def _safe_optional_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _safe_str(value) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "unknown"


def redact_bootstrap_eval_for_viewer(payload: dict | None) -> dict:
    """Coarse whitelist projection for bootstrap eval summaries and status."""
    data = payload if isinstance(payload, dict) else {}
    summary = data.get("summary")
    summary = summary if isinstance(summary, dict) else data
    hub_job = data.get("hub_job")
    hub_job = hub_job if isinstance(hub_job, dict) else {}
    status = _safe_str(data.get("status") or summary.get("status"))
    ledger_corrupt = bool(
        data.get("ledger_corrupt") is True or summary.get("ledger_corrupt") is True
        or status == "ledger_corrupt"
    )
    if ledger_corrupt:
        status = "ledger_corrupt"
    raw_counts = summary.get("lesson_counts")
    if not isinstance(raw_counts, dict):
        raw_counts = summary.get("lessons_by_state")
    raw_counts = raw_counts if isinstance(raw_counts, dict) else {}
    lesson_counts = {
        state: _safe_int(raw_counts.get(state)) for state in _LESSON_STATES
    }
    observation_count = _safe_int(
        summary.get("observation_count", summary.get("observations")))
    holdout_eval_count = _safe_int(
        summary.get("holdout_eval_count", summary.get("holdout_evals")))
    promoted_eval_count = _safe_int(
        summary.get("holdout_promoted_count",
                    summary.get("promoted_eval_count")))
    pending = summary.get("has_pending_evidence")
    if not isinstance(pending, bool):
        pending = hub_job.get("should_run") is True
    active_trial = summary.get("active_trial")
    if not isinstance(active_trial, dict):
        active_trial = summary.get("active_l2_trial")
    if not isinstance(active_trial, dict):
        active_trial = {}
    trial_status = _safe_str(
        active_trial.get("status") or data.get("active_trial_status"))
    if not active_trial:
        if data.get("active_trial_status") in _TRIAL_STATUSES:
            trial_status = data["active_trial_status"]
        else:
            trial_status = "none" if not ledger_corrupt else "unknown"
    elif trial_status not in _TRIAL_STATUSES:
        trial_status = "unknown"
    coverage = _safe_str(
        data.get("cost_coverage_status") or summary.get("cost_coverage_status"))
    if coverage not in _COST_COVERAGE_STATUSES:
        coverage = "unknown"
    samples_used = (active_trial.get("samples_used")
                    if active_trial else data.get("active_trial_samples_used"))
    max_samples = (active_trial.get("max_samples")
                   if active_trial else data.get("active_trial_max_samples"))
    return {
        "schema": _safe_str(data.get("schema") or "bootstrap-eval-status/1"),
        "status": status,
        "ledger_corrupt": ledger_corrupt,
        "observation_count": observation_count,
        "lesson_counts": lesson_counts,
        "holdout_eval_count": holdout_eval_count,
        "promoted_eval_count": promoted_eval_count,
        "has_pending_evidence": bool(pending),
        "active_trial_status": trial_status,
        "active_trial_samples_used": _safe_optional_int(samples_used),
        "active_trial_max_samples": _safe_optional_int(max_samples),
        "cost_coverage_status": coverage,
        "redacted": True,
    }


def redact_trellis_context_for_viewer(payload: dict | None) -> dict:
    """Coarse whitelist projection for Trellis dispatch context counts."""
    data = payload if isinstance(payload, dict) else {}
    try:
        spec_count = _safe_int(
            data.get("spec_count", (data.get("summary") or {}).get("spec_count")
                      if isinstance(data.get("summary"), dict) else None))
        task_count = _safe_int(data.get("task_count"))
        if "task_count" not in data:
            task_info = data.get("task_info")
            task_count = 1 if (
                isinstance(task_info, dict) and task_info.get("task_id")) else 0
    except Exception:
        spec_count, task_count = 0, 0
    return {
        "plugin_id": _safe_str(data.get("plugin_id") or data.get("id")),
        "plugin_state": _safe_str(
            data.get("plugin_state") or data.get("state")),
        "active": bool(data.get("active")),
        "spec_count": spec_count,
        "task_count": task_count,
        "citation_only": True,
        "redacted": True,
    }
