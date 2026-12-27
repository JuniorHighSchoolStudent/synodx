"""Layer 6 non-outer: pure stdlib-only viewer whitelist redaction helpers.

Every helper deep-copies its input and returns a coarse, whitelist-only
projection safe for the ``viewer`` role across HTTP, SSE and turn payloads.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re

_SAFE_ALERT_PREFIXES = frozenset({
    "pool_blocked", "quota_exhausted", "watchdog_timeout",
    "watchdog_intervened", "rotation_failed", "approval_required",
    "help_required", "blocker", "safety", "drift", "cooldown", "budget",
})
_ANON_IDENTIFIER = re.compile(r"^anon-[0-9a-f]{12}$")
_ANON_ALERT_IDENTIFIER = re.compile(r"^([a-z][a-z0-9_]*):anon-[0-9a-f]{12}$")

_SSE_SENSITIVE_KEYS = frozenset({
    "pool", "pools", "pool_id", "backend_pool_id", "model", "model_id", "models",
    "model_name", "profile_id", "approved_pool", "approved_model",
    "approved_pool_id", "approved_model_id", "frozen_pool", "frozen_model_id",
    "preferred_pool", "preferred_model", "requested_pool", "requested_model",
    "cost_usd", "known_cost_usd", "cost_estimate", "cost_breakdown",
    "slice_task_summary", "token_usage", "pricing",
    "pricing_table", "input_per_1m_usd", "output_per_1m_usd",
    "cached_input_per_1m_usd", "reasoning_per_1m_usd", "input_tokens",
    "output_tokens", "cached_input_tokens", "reasoning_tokens", "quota",
    "pool_quotas", "consumed", "period_limit", "remaining_ratio",
    "skipped_preferred_models", "roster_drift_alerts", "scheduling_decision",
    "credit_multiplier", "prompt", "prompt_summary", "reply_text", "stdout",
    "stderr", "account_id", "quota_exhausted", "quota_low_pools",
    "exact_model_id", "runtime_id", "origin_family", "cost", "credit",
    "active_cooldowns", "total_tokens", "stderr_excerpt",
    "project_root", "resumable_items", "resumable_preview", "policy",
    "gc_health", "runtime_health", "runtime_lifecycle", "public_prior",
    "prior_sha256", "prior_version", "published_at", "source_url",
    "resolved_path", "token_summary", "comparisons", "entries",
    # Mobile turn SSE payloads (and their delta_replay nested objects) must
    # never expose execution-pool/model/worktree identity to viewers.
    "selected_pool", "selected_model", "worktree_path", "attempt_telemetry",
    "selected_profile_id", "attempt_policy_snapshot", "attempted_pools",
    "pool_switches", "pricing_snapshot", "pool_quota_policy",
    "cost_quota_policy",
    "host_attestation_ref", "host_attestation_proof_path",
    "host_attestation_proof_sha256", "actor_id", "raw_detail",
    "cwd", "pid", "command_head", "process_create_time_ns", "run_id",
})
_SNAPSHOT_SENSITIVE_KEYS = _SSE_SENSITIVE_KEYS | frozenset({
    "exhausted_models", "usage_weight", "concurrency_limit",
    "preferred_models", "known_models", "historical_models",
    "partial_quota_exhausted", "active_cooldowns",
    "quota_exhausted_pools", "target_root", "start_server_command",
    "config_path", "worktree_path",
})
_TURN_SAFE_FIELDS = (
    "turn_id", "project_id", "session_id", "status", "mode", "created_at",
    "started_at", "finished_at", "updated_at", "approval_required",
    "cancel_requested", "paused_deferred", "duration_ms", "exit_code",
)
_ANALYTICS_OVERALL_FIELDS = (
    "attempts", "successes", "failures", "timeouts", "escalations",
    "success_rate", "timeout_rate", "escalation_rate", "p50_duration_ms",
    "p95_duration_ms", "avg_duration_ms", "zero_credit_attempts",
    "zero_credit_share",
)
_TASK_SUMMARY_VIEWER_FIELDS = (
    "completed_tasks", "succeeded_tasks", "failed_tasks", "in_progress_tasks",
    "cancelled_tasks", "task_success_rate", "p50_task_duration_ms",
    "audit_calls", "audit_succeeded", "audit_failed", "free_share_known_count",
    "free_share_total_known", "known_free_call_share",
)
_WATCHED_EXEC_RUNS_VIEWER_FIELDS = (
    "total", "succeeded", "failed", "timed_out", "cancelled", "p50_duration_ms",
)
_QUOTA_STATUSES = frozenset({"ok", "low", "exhausted", "unknown"})
_LESSON_STATES = (
    "observation", "draft", "verified", "active", "retired", "superseded",
)
_TRIAL_STATUSES = frozenset({
    "none", "active", "stopped_auto", "stopped_manual", "rolled_back",
    "completed", "unknown",
})
_COST_COVERAGE_STATUSES = frozenset({"unknown", "known"})
_QUORUM_SHORTAGE_STRATEGIES = frozenset({
    "strict_hold", "advisory_plus_1r1s", "advisory_plus_2r1s_degraded",
})
_PLAN_CROSS_REVIEW_MODES = frozenset({"on_disagreement", "always"})
_BOOTSTRAP_SSE_PAYLOAD_MARKERS = (
    "trial_id", "baseline_snapshot", "ingested_evidence_digest",
    "consumed_evidence_digest", "bootstrap_eval",
)


def is_viewer_role(role) -> bool:
    return str(role or "").strip().lower() == "viewer"


def _safe_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def redact_dev_execution_telemetry_for_viewer(telemetry) -> dict:
    source = telemetry if isinstance(telemetry, dict) else {}
    state = source.get("execution_state")
    if not isinstance(state, str) or state not in {
            "running", "watchdog_intervened", "idle", "unknown"}:
        state = "unknown"
    return {
        "schema": "watchdog-runtime-telemetry/1",
        "execution_state": state,
        "active_count": _safe_int(source.get("active_count")),
        "recent_timeout_kills": _safe_int(source.get("recent_timeout_kills")),
        "active_processes": [],
        "recent_events": [],
        "redacted": True,
    }


def _anonymize_viewer_identifier(value, *, preserve_safe_prefix: bool = False) -> str:
    text = str(value or "").strip()
    if _ANON_IDENTIFIER.fullmatch(text):
        return text
    match = _ANON_ALERT_IDENTIFIER.fullmatch(text) if preserve_safe_prefix else None
    if match and match.group(1) in _SAFE_ALERT_PREFIXES:
        return text
    prefix, separator, _tail = text.partition(":")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    if preserve_safe_prefix and separator and prefix in _SAFE_ALERT_PREFIXES:
        return f"{prefix}:anon-{digest}"
    return f"anon-{digest}"


def _digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _strip_sensitive(value, keys):
    """Recursively copy ``value`` dropping any mapping key in ``keys``."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if isinstance(key, str) and key.strip().lower() in keys:
                continue
            result[key] = _strip_sensitive(item, keys)
        return result
    if isinstance(value, list):
        return [_strip_sensitive(item, keys) for item in value]
    return copy.deepcopy(value)


def _coverage_bucket(data: dict, total_count: int) -> str:
    known_raw = data.get("known_count")
    if isinstance(known_raw, int) and not isinstance(known_raw, bool):
        known_count = max(0, known_raw)
        if total_count <= 0 or known_count <= 0:
            return "none"
        return "full" if known_count >= total_count else "partial"
    existing = str(data.get("cost_coverage_bucket") or "").strip().lower()
    if existing in ("none", "partial", "full"):
        return existing
    ratio = data.get("cost_coverage_ratio")
    if (isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
            and ratio == ratio):
        if total_count <= 0 or ratio <= 0:
            return "none"
        return "full" if ratio >= 1.0 else "partial"
    known_value = data.get("known_cost_usd")
    has_known = (data.get("has_known_cost") is True
                 or (isinstance(known_value, (int, float))
                     and not isinstance(known_value, bool) and known_value >= 0))
    if not has_known:
        return "none"
    return "full" if data.get("cost_source") == "pricing_table" else "partial"


def redact_cost_summary_for_viewer(summary: dict | None) -> dict:
    data = summary if isinstance(summary, dict) else {}
    total_count = _safe_int(data.get("total_count"))
    bucket = _coverage_bucket(data, total_count)
    return {
        "cost_source": str(data.get("cost_source") or "unknown"),
        "usage_source": str(data.get("usage_source") or "unknown"),
        "cost_coverage_bucket": bucket,
        "has_known_cost": bucket != "none",
        "total_count": total_count,
        "redacted": True,
    }


def _ratio_bucket(ratio, total: int) -> str:
    """Coarse coverage bucket; unknown ratios collapse to ``none``."""
    if (isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
            and ratio == ratio and total > 0):
        if ratio <= 0:
            return "none"
        return "full" if ratio >= 1.0 else "partial"
    return "none"


def _bucket_from_counts(known, total) -> str | None:
    """Exact non-negative integer coverage bucket; invalid counts return None."""
    if (isinstance(known, bool) or not isinstance(known, int) or known < 0
            or isinstance(total, bool) or not isinstance(total, int)
            or total < 0):
        return None
    if total <= 0 or known <= 0:
        return "none"
    return "full" if known >= total else "partial"


def _report_bucket(counts, summary: dict, fallbacks, ratio_key: str,
                   total: int) -> str:
    """Prefer exact integer counts over a rounded coverage ratio."""
    bucket = None
    if isinstance(counts, (tuple, list)) and len(counts) == 2:
        bucket = _bucket_from_counts(counts[0], counts[1])
    if bucket is None:
        for known_key, total_key in fallbacks:
            bucket = _bucket_from_counts(
                summary.get(known_key), summary.get(total_key))
            if bucket is not None:
                break
    return bucket if bucket is not None else _ratio_bucket(
        summary.get(ratio_key), total)


def redact_token_summary_for_viewer(summary: dict | None) -> dict:
    """Whitelist-only token coverage projection; no exact token counts leak."""
    data = summary if isinstance(summary, dict) else {}
    total = _safe_int(data.get("total_count"))
    existing = str(data.get("token_coverage_bucket") or "").strip().lower()
    if existing in ("none", "partial", "full"):
        bucket = existing
    else:
        ratio = data.get("token_coverage_ratio")
        if ratio is None:
            covered = _safe_int(data.get("token_covered_count"))
            ratio = covered / total if total else None
        bucket = _ratio_bucket(ratio, total)
    return {
        "usage_source": str(data.get("usage_source") or "unknown"),
        "token_coverage_bucket": bucket,
        "total_count": total,
        "redacted": True,
    }


def redact_public_prior_for_viewer(prior: dict | None) -> dict:
    """Strip prior paths, URLs, SHA, model lists and comparison rows."""
    data = prior if isinstance(prior, dict) else {}
    return {
        "status": str(data.get("status") or "not_configured"),
        "loaded": bool(data.get("loaded")),
        "entry_count": _safe_int(data.get("entry_count")),
        "redacted": True,
    }


def redact_gc_health_for_viewer(gc_health: dict | None) -> dict:
    """Whitelist GC health; strict None metrics stay None, item paths vanish."""
    data = gc_health if isinstance(gc_health, dict) else {}
    return {
        "metrics_status": str(data.get("metrics_status") or "unknown"),
        "resumable_count": data.get("resumable_count"),
        "gc_candidate_count": data.get("gc_candidate_count"),
        "reclaimable_bytes": data.get("reclaimable_bytes"),
        "bloat_warning": data.get("bloat_warning"),
        "fast_mode": bool(data.get("fast_mode")),
        "deep_scan_skipped": bool(data.get("deep_scan_skipped")),
        "resumable_items": [],
        "redacted": True,
    }


def redact_runtime_lifecycle_for_viewer(lifecycle: dict | None) -> dict:
    """Strip project_root, policy, resumable item paths and preview details."""
    data = lifecycle if isinstance(lifecycle, dict) else {}
    health = data.get("gc_health")
    if not isinstance(health, dict):
        raw_health = data.get("runtime_health")
        raw_health = raw_health if isinstance(raw_health, dict) else {}
        health = {
            "metrics_status": raw_health.get("metrics_status") or "unknown",
            "resumable_count": raw_health.get("resumable_count"),
            "gc_candidate_count": raw_health.get("reclaimable_count"),
            "reclaimable_bytes": raw_health.get("reclaimable_bytes"),
            "bloat_warning": raw_health.get("bloat_warning"),
            "fast_mode": bool(raw_health.get("fast_mode", True)),
            "deep_scan_skipped": bool(raw_health.get("deep_scan_skipped", False)),
        }
    return {
        "schema": copy.deepcopy(data.get("schema")),
        "gc_health": redact_gc_health_for_viewer(health),
        "resumable_truncated": bool(data.get("resumable_truncated")),
        "resumable_items": [],
        "resumable_preview": [],
        "redacted": True,
    }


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
            if raw_status == "hard_exhausted" or row.get("quota_exhausted") is True:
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
        if status not in _QUOTA_STATUSES:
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


_AUDIT_VERDICT_NAMES = ("PASS", "SUPPORT", "CHANGES_REQUESTED", "BLOCK")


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
        "config": {
            "public_prior_loaded": loaded,
            "public_prior_status": status,
            "enabled_pool_count": len(enabled),
        },
        "viewer": True,
        "redacted": True,
    }


def _redact_config_view_for_viewer(value) -> dict:
    view = value if isinstance(value, dict) else {}
    effective = view.get("effective")
    effective = effective if isinstance(effective, dict) else {}
    return {
        "project_sha256": copy.deepcopy(view.get("project_sha256")),
        "global_sha256": copy.deepcopy(view.get("global_sha256")),
        "effective": {
            "project_id": copy.deepcopy(effective.get("project_id")),
            "mode": copy.deepcopy(effective.get("mode")),
        },
    }


def _redact_pools_for_viewer(value) -> dict:
    if isinstance(value, dict) and "pool_count" in value:
        return {
            "pool_count": _safe_int(value.get("pool_count")),
            "allowed_count": _safe_int(value.get("allowed_count")),
            "blocked_count": _safe_int(value.get("blocked_count")),
            "quota_exhausted_count": _safe_int(value.get("quota_exhausted_count")),
            "status": str(value.get("status") or "unknown"),
        }
    rows = value if isinstance(value, list) else []
    allowed = 0
    blocked = 0
    exhausted = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("allowed") is True:
            allowed += 1
        else:
            blocked += 1
        if row.get("quota_exhausted") is True:
            exhausted += 1
    if not rows:
        status = "unknown"
    elif blocked == 0 and exhausted == 0:
        status = "ok"
    else:
        status = "degraded"
    return {
        "pool_count": len(rows),
        "allowed_count": allowed,
        "blocked_count": blocked,
        "quota_exhausted_count": exhausted,
        "status": status,
    }


def _redact_alert_list_for_viewer(value) -> list[dict]:
    titles = {
        "permission_request": "待确认权限请求（访客只读摘要）",
        "execution_failure": "存在执行异常（访客只读摘要）",
        "pool_blocked": "存在受限源池（访客只读摘要）",
        "executor_failover": "存在执行器切换（访客只读摘要）",
    }
    rows = []
    for item in value or []:
        if isinstance(item, dict):
            rows.append({
                key: copy.deepcopy(item.get(key))
                for key in ("id", "alert_id", "alert_type", "severity", "hideable")
                if key in item
            })
            if "alert_id" in item or "alert_type" in item:
                alert_type = item.get("alert_type")
                rows[-1]["title"] = titles.get(
                    alert_type if isinstance(alert_type, str) else "",
                    "安全警示（访客只读摘要）")
            for key in ("id", "alert_id"):
                if key in rows[-1]:
                    rows[-1][key] = _anonymize_viewer_identifier(
                        rows[-1][key], preserve_safe_prefix=True)
    return rows


def _redact_simple_mode_for_viewer(value) -> dict:
    view = value if isinstance(value, dict) else {}
    active = [
        {key: copy.deepcopy(item.get(key))
         for key in ("id", "status", "detail") if key in item}
        for item in (view.get("in_progress") or []) if isinstance(item, dict)
    ]
    for item in active:
        if "id" in item:
            item["id"] = _anonymize_viewer_identifier(item["id"])
    results = [
        {key: copy.deepcopy(item.get(key))
         for key in ("id", "status", "source", "raw_status") if key in item}
        for item in (view.get("recent_results") or []) if isinstance(item, dict)
    ]
    for item in results:
        if "id" in item:
            item["id"] = _anonymize_viewer_identifier(item["id"])
    return {
        "schema": copy.deepcopy(view.get("schema")),
        "ui_mode": copy.deepcopy(view.get("ui_mode")),
        "alerts_state": copy.deepcopy(view.get("alerts_state")),
        "governance_jargon_hidden": copy.deepcopy(view.get("governance_jargon_hidden")),
        "hidden_governance_panels": copy.deepcopy(view.get("hidden_governance_panels") or []),
        "non_hideable_alert_types": copy.deepcopy(view.get("non_hideable_alert_types") or []),
        "non_hideable_enforced": copy.deepcopy(view.get("non_hideable_enforced")),
        "safety_alerts": _redact_alert_list_for_viewer(view.get("safety_alerts")),
        "safety_alert_counts": copy.deepcopy(view.get("safety_alert_counts") or {}),
        "needs_me": _redact_alert_list_for_viewer(view.get("needs_me")),
        "in_progress": active,
        "recent_results": results,
    }


def redact_snapshot_for_viewer(snapshot: dict) -> dict:
    data = copy.deepcopy(snapshot) if isinstance(snapshot, dict) else {}
    data.pop("snapshot_revision_digest", None)
    data.pop("project_root", None)
    data.pop("candidates", None)
    data.pop("project_snapshot", None)
    data.pop("roadmap_error", None)
    data.pop("cost_breakdown", None)
    data.pop("slice_task_summary", None)
    data["config_view"] = _redact_config_view_for_viewer(data.get("config_view"))
    data["pools"] = _redact_pools_for_viewer(data.get("pools"))
    data["active_cooldowns"] = []
    data["cost_summary"] = redact_cost_summary_for_viewer(data.get("cost_summary"))
    data["pool_quotas"] = redact_pool_quotas_for_viewer(data.get("pool_quotas"))
    data["roster_drift_alerts"] = redact_roster_drift_alerts_for_viewer(
        data.get("roster_drift_alerts"))
    if "dev_execution_telemetry" in data:
        data["dev_execution_telemetry"] = redact_dev_execution_telemetry_for_viewer(
            data.get("dev_execution_telemetry"))
    for field in ("scheduler_safety", "mobile_sync",
                  "bound_project", "registered_projects", "open_blockers",
                  "swimlane_topology", "roadmap_projection", "architecture_layers",
                  "multi_agent_collaboration", "doc_audit"):
        if field in data:
            data[field] = _strip_sensitive(data[field], _SNAPSHOT_SENSITIVE_KEYS)
    data["token_summary"] = redact_token_summary_for_viewer(data.get("token_summary"))
    data["public_prior"] = redact_public_prior_for_viewer(data.get("public_prior"))
    data["gc_health"] = redact_gc_health_for_viewer(data.get("gc_health"))
    if "runtime_lifecycle" in data:
        data["runtime_lifecycle"] = redact_runtime_lifecycle_for_viewer(
            data["runtime_lifecycle"])
    if "simple_mode_view" in data:
        data["simple_mode_view"] = _redact_simple_mode_for_viewer(
            data["simple_mode_view"])
    data["bootstrap_eval"] = redact_bootstrap_eval_for_viewer(
        data.get("bootstrap_eval"))
    data["trellis_context"] = redact_trellis_context_for_viewer(
        data.get("trellis_context"))
    data["viewer"] = True
    data["redacted"] = True
    data["snapshot_revision_digest"] = _digest(data)
    return data


def _is_bootstrap_sse_event(env: dict, payload: dict) -> bool:
    for source in (payload, env):
        if not isinstance(source, dict):
            continue
        for key in ("event_type", "kind", "type"):
            value = source.get(key)
            if isinstance(value, str) and value.strip().lower().startswith("bootstrap"):
                return True
    return any(marker in payload for marker in _BOOTSTRAP_SSE_PAYLOAD_MARKERS)


def _bootstrap_sse_event_type(env: dict, payload: dict) -> str | None:
    for source in (payload, env):
        if not isinstance(source, dict):
            continue
        for key in ("event_type", "kind", "type"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _bootstrap_sse_whitelist(env: dict, payload: dict) -> dict:
    safe = {"redacted": True}
    event_type = _bootstrap_sse_event_type(env, payload)
    if event_type:
        safe["event_type"] = event_type
    for key in ("project_id", "status", "kind"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            safe[key] = value if key == "project_id" else value.strip()
    pending = payload.get("has_pending_evidence")
    if isinstance(pending, bool):
        safe["has_pending_evidence"] = pending
    return safe


_TURN_SSE_WHITELIST_FIELDS = _TURN_SAFE_FIELDS + (
    "event_type", "attempt_count", "attempt_index", "attempt_started_at",
    "error_code", "isolation_triggered", "qualified_stop_proven",
    "auto_approved_by_grant",
)
_TURN_SSE_PAYLOAD_MARKERS = ("turn_id", "selected_pool", "attempt_policy_snapshot")


def _is_mobile_turn_sse_event(env: dict, payload: dict) -> bool:
    """Detect mobile turn SSE envelopes and delta_replay payloads."""
    for source in (env, payload):
        if not isinstance(source, dict):
            continue
        for key in ("event", "event_type"):
            value = source.get(key)
            if (isinstance(value, str)
                    and value.strip().lower().startswith("turn_")):
                return True
    if isinstance(payload, dict):
        return any(marker in payload for marker in _TURN_SSE_PAYLOAD_MARKERS)
    return False


def _mobile_turn_sse_whitelist(payload: dict) -> dict:
    """Strict scalar whitelist for mobile turn SSE payloads; never pass through."""
    safe = {"redacted": True}
    source = payload if isinstance(payload, dict) else {}
    for key in _TURN_SSE_WHITELIST_FIELDS:
        if key not in source:
            continue
        value = source.get(key)
        if value is None or isinstance(value, (str, int, float, bool)):
            safe[key] = value
    return safe


def redact_sse_envelope_for_viewer(envelope: dict) -> dict:
    env = copy.deepcopy(envelope) if isinstance(envelope, dict) else {}
    raw_payload = env.get("payload")
    payload_in = raw_payload if isinstance(raw_payload, dict) else {}
    if _is_bootstrap_sse_event(env, payload_in):
        env["payload"] = _bootstrap_sse_whitelist(env, payload_in)
        return env
    if _is_mobile_turn_sse_event(env, payload_in):
        env["payload"] = _mobile_turn_sse_whitelist(payload_in)
        return env
    payload = _strip_sensitive(raw_payload, _SSE_SENSITIVE_KEYS) \
        if isinstance(raw_payload, dict) else {}
    payload.pop("cost_breakdown", None)
    payload.pop("slice_task_summary", None)
    for field, helper in (
        ("token_summary", redact_token_summary_for_viewer),
        ("public_prior", redact_public_prior_for_viewer),
        ("gc_health", redact_gc_health_for_viewer),
        ("runtime_lifecycle", redact_runtime_lifecycle_for_viewer),
        ("dev_execution_telemetry", redact_dev_execution_telemetry_for_viewer),
    ):
        if field in payload_in:
            payload[field] = helper(payload_in.get(field))
    if "trellis_context" in payload:
        payload["trellis_context"] = redact_trellis_context_for_viewer(
            payload.get("trellis_context"))
    payload["redacted"] = True
    env["payload"] = payload
    return env


def _redact_turn_row_for_viewer(row):
    if not isinstance(row, dict):
        return copy.deepcopy(row)
    safe = {key: copy.deepcopy(row.get(key))
            for key in _TURN_SAFE_FIELDS if key in row}
    safe["redacted"] = True
    return safe


def redact_turns_payload_for_viewer(payload: dict) -> dict:
    data = copy.deepcopy(payload) if isinstance(payload, dict) else {}
    for collection in ("turns", "pending_approvals"):
        raw = data.get(collection)
        if isinstance(raw, list):
            data[collection] = [
                _redact_turn_row_for_viewer(item) if isinstance(item, dict)
                else copy.deepcopy(item)
                for item in raw
            ]
    key_lookup = data.get("key_lookup")
    if isinstance(key_lookup, dict):
        data["key_lookup"] = {
            key: _redact_turn_row_for_viewer(value) if isinstance(value, dict)
            else copy.deepcopy(value)
            for key, value in key_lookup.items()
        }
    bridge = data.get("bridge")
    data["bridge"] = _strip_sensitive(bridge, _SNAPSHOT_SENSITIVE_KEYS) \
        if isinstance(bridge, dict) else {}
    data["viewer"] = True
    data["redacted"] = True
    return data
