"""Layer 4: mobile turn bridge attempt settlement, stop-proof isolation and failover reporting.

Compatibility facade re-exporting the split L4 orchestration modules.
"""
from __future__ import annotations
import time
from .mobile_task_failover import (
    bridge_error as _bridge_error, selected_model as _selected_model,
    settled_turn as _settled)
from .orchestration.mobile_attempt_usage_agg import (
    _TOKEN_SUM_FIELDS, _valid_number, _valid_token_int, _attempt_effective_config,
    _attempt_config_paths, _attempt_pricing_context, _attempt_policy_snapshot,
    _attempt_policy_snapshot_from_meta, _attempt_cost_estimate, _attempt_credit_multiplier,
    _executed_attempt_usages, _aggregate_inclusion_semantics, _aggregate_token_usage,
    _cost_entry_state, _aggregate_cost_estimate)
from .orchestration.mobile_attempt_telemetry import (
    _outcome_timed_out, _outcome_semantic_state, _ms_to_seconds, _attempt_times_ms,
    _attempt_summary, _merge_attempt_telemetry, _persist_attempt_turn_telemetry,
    _quota_unit_delta, _record_attempt_quota, _record_attempt_dispatch_telemetry,
    _capture_attempt_telemetry, _complete_attempt_meta,
    record_attempt_telemetry_and_usage)
from .orchestration.mobile_attempt_lifecycle import (
    build_begin_fields, build_finish_fields, _finalize_turn_telemetry,
    _CHECKPOINT_TERMINAL_STATES, _record_turn_checkpoint_safe, begin_turn_attempt,
    finish_turn_attempt, settle_stop_proof_outcome, record_failover_exhausted,
    commit_start_attempt, switch_to_attempt)
