"""Layer 6 non-outer: pure stdlib-only viewer whitelist redaction helpers.

Every helper deep-copies its input and returns a coarse, whitelist-only
projection safe for the ``viewer`` role across HTTP, SSE and turn payloads.
"""

from __future__ import annotations

from synodx.interfaces.dashboard.viewer_redaction_primitives import (
    _SAFE_ALERT_PREFIXES,
    _ANON_IDENTIFIER,
    _ANON_ALERT_IDENTIFIER,
    _SSE_SENSITIVE_KEYS,
    _SNAPSHOT_SENSITIVE_KEYS,
    _TURN_SAFE_FIELDS,
    _ANALYTICS_OVERALL_FIELDS,
    _TASK_SUMMARY_VIEWER_FIELDS,
    _WATCHED_EXEC_RUNS_VIEWER_FIELDS,
    _QUOTA_STATUSES,
    _LESSON_STATES,
    _TRIAL_STATUSES,
    _COST_COVERAGE_STATUSES,
    _QUORUM_SHORTAGE_STRATEGIES,
    _PLAN_CROSS_REVIEW_MODES,
    _BOOTSTRAP_SSE_PAYLOAD_MARKERS,
    is_viewer_role,
    _safe_int,
    redact_dev_execution_telemetry_for_viewer,
    _anonymize_viewer_identifier,
    _digest,
    _strip_sensitive,
    _coverage_bucket,
    redact_cost_summary_for_viewer,
    _ratio_bucket,
    _bucket_from_counts,
    _report_bucket,
    redact_token_summary_for_viewer,
    redact_public_prior_for_viewer,
    redact_gc_health_for_viewer,
    redact_runtime_lifecycle_for_viewer,
)
from synodx.interfaces.dashboard.viewer_redaction_metrics import (
    redact_pool_quotas_for_viewer,
    redact_roster_drift_alerts_for_viewer,
    _redact_voice_for_viewer,
    _viewer_advisory_enabled,
    _viewer_advisory_seat_count,
    _viewer_allowed_choice,
    redact_summary_for_viewer,
    _redact_recommendations_for_viewer,
    _redact_group_rows_for_viewer,
    _safe_optional_int,
    _safe_str,
    redact_bootstrap_eval_for_viewer,
    redact_trellis_context_for_viewer,
)
from synodx.interfaces.dashboard.viewer_redaction_analytics import (
    _safe_viewer_metric,
    _redact_numeric_stats,
    _redact_task_summary_for_viewer,
    _redact_watched_exec_runs_for_viewer,
    redact_analytics_for_viewer,
    _AUDIT_VERDICT_NAMES,
    _redact_report_cost_summary,
    redact_cost_report_for_viewer,
)
from synodx.interfaces.dashboard.viewer_redaction_snapshot import (
    _redact_config_view_for_viewer,
    _redact_pools_for_viewer,
    _redact_alert_list_for_viewer,
    _redact_simple_mode_for_viewer,
    redact_snapshot_for_viewer,
    _is_bootstrap_sse_event,
    _bootstrap_sse_event_type,
    _bootstrap_sse_whitelist,
    _TURN_SSE_WHITELIST_FIELDS,
    _TURN_SSE_PAYLOAD_MARKERS,
    _is_mobile_turn_sse_event,
    _mobile_turn_sse_whitelist,
    redact_sse_envelope_for_viewer,
    _redact_turn_row_for_viewer,
    redact_turns_payload_for_viewer,
)
from synodx.interfaces.dashboard import (
    viewer_redaction_analytics as _viewer_redaction_analytics,
    viewer_redaction_metrics as _viewer_redaction_metrics,
    viewer_redaction_primitives as _viewer_redaction_primitives,
    viewer_redaction_snapshot as _viewer_redaction_snapshot,
)
from synodx.runtime.facade_bridge import install_facade_bridge

install_facade_bridge(
    __name__,
    (
        _viewer_redaction_primitives,
        _viewer_redaction_metrics,
        _viewer_redaction_analytics,
        _viewer_redaction_snapshot,
    ),
)
