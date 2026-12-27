"""Dashboard snapshot and configuration facade."""

from __future__ import annotations

from synodx.interfaces.dashboard.snapshot_projection_helpers import (
    DASHBOARD_SNAPSHOT_SCHEMA,
    _PROXY_HEADERS,
    _manager,
    _read_json,
    _candidates,
    _projection_keys,
    _refresh_live_roadmap,
    _legacy_projection,
    _derived_projection,
    _projection,
    _fallback_projection,
    _hist_models,
    _pools,
    _mobile_sync,
    _scheduler_safety,
    _digest,
    _active_cooldowns,
    build_gc_health_projection,
    _request_host,
    _is_direct_loopback,
    _cookie_value,
    _tunnel_active,
    _resolve_handler_role,
)
from synodx.interfaces.dashboard.snapshot_pricing import (
    _extract_effective_pricing_table,
    _load_public_prior_once,
    _collect_cost_estimates,
    _collect_roster_drift_alerts,
    _TOKEN_TOTAL_KEYS,
    _telemetry_matches,
    _load_filtered_telemetry,
    _build_token_summary,
    _public_prior_not_configured,
    _public_prior_error,
    _build_prior_comparisons,
    _build_public_prior,
)
from synodx.interfaces.dashboard.snapshot_observability import (
    _effective_for_observability,
    _COST_SUMMARY_BREAKDOWN_KEYS,
    _build_observability_with_pricing,
    build_cost_quota_observability,
)
from synodx.interfaces.dashboard.snapshot_sections import (
    _bootstrap_eval_snapshot,
    _trellis_context_snapshot,
    _slice_task_summary_snapshot,
    build_dashboard_snapshot,
    _preview_hold,
    _attach_alignment_preview,
    preview_dashboard_config,
    _sync_matrix_on_apply,
    apply_dashboard_config,
)
from synodx.interfaces.dashboard.snapshot_sse_stream import (
    write_cached_snapshot,
    _cursor_requested,
    _resume_id,
    _emit_sse,
    write_legacy_events,
    _open_sse,
    _write_resume,
    _dashboard_state,
    _plan_ledger_path,
    _fingerprint_paths,
    _resolved_within,
    _fingerprint_row,
    _telemetry_and_plan_fingerprint,
    _sse_poll_interval,
    _stream_target,
    _pump_cursor,
    send_event_stream,
)
from synodx.interfaces.dashboard import (
    snapshot_observability as _snapshot_observability,
    snapshot_pricing as _snapshot_pricing,
    snapshot_projection_helpers as _snapshot_projection_helpers,
    snapshot_sections as _snapshot_sections,
    snapshot_sse_stream as _snapshot_sse_stream,
)
from synodx.runtime.facade_bridge import install_facade_bridge

install_facade_bridge(
    __name__,
    (
        _snapshot_projection_helpers,
        _snapshot_pricing,
        _snapshot_observability,
        _snapshot_sections,
        _snapshot_sse_stream,
    ),
)
