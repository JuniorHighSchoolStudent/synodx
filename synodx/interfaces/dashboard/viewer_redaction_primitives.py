"""Extracted submodule ``viewer_redaction_primitives`` from ``dashboard_viewer_redaction.py``."""

from __future__ import annotations

import copy
import hashlib
import json
import re

from synodx.policy.allocator.allocator_shortage_policy import (
    VALID_QUORUM_SHORTAGE_STRATEGIES as _QUORUM_SHORTAGE_STRATEGIES,
)
from synodx.policy.lifecycle.bootstrap_eval_metrics import (
    LESSON_STATES as _LESSON_STATES,
)
from synodx.runtime.usage_vocab import (
    QUOTA_EXHAUSTED_STATUSES as _QUOTA_EXHAUSTED_STATUSES,
    QUOTA_VIEWER_STATUSES as _QUOTA_STATUSES,
)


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
    "mode_authorization", "hmac_sha256", "owner_proof",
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


# Derived from synodx.runtime.usage_vocab.QUOTA_VIEWER_STATUSES (imported above).


# Derived from synodx.policy.lifecycle.bootstrap_eval_metrics.LESSON_STATES (imported above).


_TRIAL_STATUSES = frozenset({
    "none", "active", "stopped_auto", "stopped_manual", "rolled_back",
    "completed", "unknown",
})


_COST_COVERAGE_STATUSES = frozenset({"unknown", "known"})


# Derived from synodx.policy.allocator.allocator_shortage_policy.VALID_QUORUM_SHORTAGE_STRATEGIES.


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
