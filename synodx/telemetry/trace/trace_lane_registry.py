"""Layer 5: pluggable trace lane registry and timeline aggregation."""

from __future__ import annotations

from synodx.policy.plan_review import plan_cross_review_policy as _plan_cross_review_policy
from synodx.policy.trace.trace_timeline_contract import (
    TERMINAL_TRACE_STATUSES,
    TRACE_FLOW_RELATIONS,
)
from synodx.policy.trace.trace_unified_helpers import (
    _trace_consumes_producers,
    _trace_manifest_producer_wps,
    _trace_plan_seconds_ms,
    _trace_span_finished_ms,
    _trace_wp_exports,
)
from synodx.telemetry.trace.trace_audit_hydration import (
    _S5_EVIDENCE_KEYS,
    _trace_apply_dispatch_receipt_telemetry,
    _trace_apply_review_attribution,
    _trace_audit_display_title,
    _trace_audit_record_verdict,
    _trace_enrich_review_span,
    _trace_read_audit_dispatch_receipt,
    _trace_resolve_request_relpath,
    _trace_review_attribution,
    _trace_review_finished_ms,
)
from synodx.telemetry.trace.trace_plan_closure import (
    _trace_check_manifest_plan_gate,
    _trace_exec_wp_spans,
    _trace_plan_candidate_record,
    _trace_plan_root_wps,
    _trace_plan_stage_reviews,
    _trace_plan_stage_root_span,
    _trace_plan_trigger_edges,
    _trace_resolve_plan_inputs,
)
from synodx.telemetry.trace.trace_lane_constants import _PLUGIN_SOURCE_KINDS, BUILTIN_TRACE_PLUGINS
from synodx.telemetry.trace.trace_review_targets import plan_sha256
from synodx.telemetry.trace.trace_manifest_scanner import build_verified_dispatch_slice_map
from synodx.telemetry.trace.trace_task_query import query_trace_tasks
from synodx.telemetry.trace.trace_plan_ledger_ingest import plan_activity_ms
from synodx.telemetry.trace.trace_plan_ledger_spans import load_merged_plan_review_ledger
from synodx.telemetry.trace.trace_lane_collectors import (
    TraceLaneRegistry,
    default_trace_lane_registry,
)
from synodx.telemetry.trace.trace_timeline_entrypoint import (
    build_trace_timeline,
    build_trace_timeline_export,
)

from synodx.telemetry.trace import (
    trace_lane_constants as _trace_lane_constants,
    trace_semantic_titles as _trace_semantic_titles,
    trace_dispatch_collector as _trace_dispatch_collector,
    trace_mobile_usage as _trace_mobile_usage,
    trace_mobile_session_collector as _trace_mobile_session_collector,
    trace_manifest_text_parsers as _trace_manifest_text_parsers,
    trace_task_primitives as _trace_task_primitives,
    trace_turn_store_tasks as _trace_turn_store_tasks,
    trace_git_ancestry as _trace_git_ancestry,
    trace_result_verification as _trace_result_verification,
    trace_manifest_work_packages as _trace_manifest_work_packages,
    trace_audit_failover_spans as _trace_audit_failover_spans,
    trace_review_targets as _trace_review_targets,
    trace_manifest_reviews as _trace_manifest_reviews,
    trace_history_dag as _trace_history_dag,
    trace_manifest_scanner as _trace_manifest_scanner,
    trace_semantic_indexer as _trace_semantic_indexer,
    trace_semantic_dirs as _trace_semantic_dirs,
    trace_manifest_projection as _trace_manifest_projection,
    trace_task_detail_builder as _trace_task_detail_builder,
    trace_task_query as _trace_task_query,
    trace_plan_ledger_ingest as _trace_plan_ledger_ingest,
    trace_plan_ledger_spans as _trace_plan_ledger_spans,
    trace_plan_cross_review as _trace_plan_cross_review,
    trace_lane_collectors as _trace_lane_collectors,
    trace_flow_normalization as _trace_flow_normalization,
    trace_causal_flows as _trace_causal_flows,
    trace_timeline_assembly as _trace_timeline_assembly,
    trace_timeline_entrypoint as _trace_timeline_entrypoint,
)
from synodx.runtime.facade_bridge import install_facade_bridge


_PLUGIN_SOURCE_KINDS["builtin.dispatch_telemetry"] = (
    "cli_dispatch", "watched_exec",
)


install_facade_bridge(__name__, (_trace_lane_constants, _trace_semantic_titles, _trace_dispatch_collector, _trace_mobile_usage, _trace_mobile_session_collector, _trace_manifest_text_parsers, _trace_task_primitives, _trace_turn_store_tasks, _trace_git_ancestry, _trace_result_verification, _trace_manifest_work_packages, _trace_audit_failover_spans, _trace_review_targets, _trace_manifest_reviews, _trace_history_dag, _trace_manifest_scanner, _trace_semantic_indexer, _trace_semantic_dirs, _trace_manifest_projection, _trace_task_detail_builder, _trace_task_query, _trace_plan_ledger_ingest, _trace_plan_ledger_spans, _trace_plan_cross_review, _trace_lane_collectors, _trace_flow_normalization, _trace_causal_flows, _trace_timeline_assembly, _trace_timeline_entrypoint))
