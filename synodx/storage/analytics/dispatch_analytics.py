"""Append-only dispatch telemetry store and statistical analytics engine (PROD-F04)."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.routing.full_candidate_replay import (
    calibrate_cost_tolerance_band,
    evaluate_full_candidate_replay,
    format_full_candidate_replay_markdown,
    format_tolerance_band_calibration_markdown,
)
from synodx.policy.routing.online_calibration_policy import (
    evaluate_online_calibration,
    format_online_calibration_markdown,
)
from synodx.policy.routing.pareto_harness_tax import evaluate_pareto_calibration, evaluate_shadow_replay, format_pareto_markdown, format_shadow_replay_markdown, resolve_default_now_ts
from synodx.storage.ledgers.store_locked_json import locked_file

from synodx.storage.analytics.analytics_pricing_catalog import _optional_str, _slice_effective_pricing_table, _load_local_pricing_catalog, _merge_validated_pricing_sources, resolve_local_pricing_context, _load_slice_pricing_context
from synodx.storage.analytics.analytics_report_facts import _REPORT_PROFILE_FIELDS, _is_audit_role, _record_credit, _report_pool_enabled, _report_enabled_pools, _report_prior_entries, _report_prior_credit, _report_split_pool_key, _report_new_pool_facts, _report_add_raw_member, _report_profile_fields, _report_merge_profile, _report_record_profile, _report_model_list, _report_pool_model_list, _report_pool_include_restricted, _report_model_allowed, _report_collect_observed_profiles, _report_collect_observed_facts, _report_normalize_tier, _report_probed_tier_value, _report_preview_probed_tier, _report_collect_matrix_probed_tiers, _report_collect_preview_facts, _report_collect_config_facts, _report_collect_prior_facts, _report_filter_members, _report_find_prior_entry, _report_model_tier, _report_official_tier, _report_wildcard_pool_active, _report_resolve_pool_facts
from synodx.storage.analytics.analytics_report_strata import _drift_attribution, _report_concrete_audit_seats, _report_pool_matches_binding, _report_audit_role_rank, _report_model_matches_binding, _report_model_clears_audit_seat, _report_pool_audit_seat_eligible, _report_pool_role_eligible, _report_stratum_universe, _report_record_in_stratum, _report_stratum_records, _report_stratum_counts, _report_pool_weight, _report_strata
from synodx.storage.analytics.analytics_cost_report import _EXECUTION_COST_REPORT_SCHEMA, _AUDIT_VERDICTS, _TOKEN_TOTAL_KEYS, _report_effective_config, _report_public_prior, _report_public_prior_safe, _report_public_prior_strict, _report_policy_digest, _report_verdicts_and_failures, _report_token_sums, _report_cost_summary, _report_seat_row, _report_by_seat, _resolve_report_pricing_inputs
from synodx.storage.analytics.analytics_semantic_titles import _BEARER_SECRET_RE, _HEADING_RE, _KV_SECRET_RE, _LEADING_MARKUP_RE, _PLAN_HEX_SHA_RE, _PLAN_PURE_PATH_RE, _POSIX_ABS_PATH_RE, _QUOTED_ABS_PATH_RE, _SK_SECRET_RE, _WHITESPACE_RE, _WIN_ABS_PATH_RE, _attach_semantic_titles, _looks_like_pure_path, _looks_like_pure_sha, decode_utf8_head_strict, extract_markdown_heading_from_head, sanitize_semantic_title
from synodx.storage.analytics.analytics_plan_titles import _PLAN_DEPENDENCY_LIST_RE, _PLAN_H3_RE, _PLAN_HEADING_FILE_COUNT_RE, _PLAN_HTML_BR_RE, _PLAN_NUM_ROLE_CELL_RE, _PLAN_NUMBER_PREFIX, _PLAN_PATH_EXT_RE, _PLAN_PLAIN_HEADING_RE, _PLAN_REL_PATH_RE, _PLAN_ROLE_CELL_RE, _PLAN_TABLE_PLAIN_ID_RE, _PLAN_TABLE_SKIP_HEADER_HINTS, _PLAN_TABLE_TICK_ID_RE, _PLAN_TABLE_TITLE_HEADER_HINTS, _PLAN_TASK_TRAITS, _PLAN_TICK_HEADING_RE, _PLAN_WP_TOKEN, _normalize_plan_wp_id, _parse_plan_table_titles, _plan_cell_is_non_description, _plan_cell_is_pure_paths, _plan_content_lines, _plan_heading_identity, _plan_heading_title, _plan_heading_titles, _plan_piece_is_path, _plan_table_cells, _plan_table_description, _plan_table_header_order, _plan_table_is_separator, _plan_table_row, _plan_table_title, _plan_table_wp_id, _strip_plan_title_counts, parse_plan_wp_titles
from synodx.storage.analytics.analytics_timestamps import _is_start_timestamp_role, _normalize_explicit_ms, _normalize_legacy_exec_finish_ts, _normalize_legacy_start_ts, _reduce_slice_task_status, _record_ts_ms, _slice_cost_breakdown, _slice_group_wall_duration_ms, _slice_group_wp_count, _slice_subunit_outcomes, _slice_token_totals, _timestamp_result, _timestamps_number, normalize_telemetry_timestamps
from synodx.storage.analytics.analytics_cost_markdown import _build_recommendations, _compute_group_metrics, _format_cost_summary_md, _format_seats_md, _format_strata_md, _format_verdicts_md, _group_by_key, _md_cell, _md_table, format_analytics_text, format_execution_cost_report_markdown, percentile
from synodx.storage.analytics import analytics_record_filters as _arf, analytics_telemetry_write as _atw, analytics_telemetry_read as _atr, analytics_task_classifier as _atc, analytics_slice_summary as _ass, analytics_summary_and_cost as _asc
from synodx.storage.analytics.analytics_record_filters import DISPATCH_ANALYTICS_SCHEMA, DISPATCH_TELEMETRY_SCHEMA, FILTER_SOURCE_KINDS, RECORD_SOURCE_KINDS, _AnalyticsHooks, _UNSET
from synodx.storage.analytics.analytics_task_cost import build_task_cost_summary, classify_call_category, dedupe_telemetry_calls


def _load_mobile_task_turn_getter():
    """Lazily import the Layer-4 mobile turn getter from this Layer-3 facade."""
    try:
        from synodx.orchestration.mobile.mobile_task_turn_store import get_task_turn
    except Exception:
        return None
    return get_task_turn

def _analytics_hooks() -> _AnalyticsHooks:
    return _AnalyticsHooks(
        locked_file=globals()["locked_file"],
        resolve_local_pricing_context=globals()["resolve_local_pricing_context"],
        load_slice_pricing_context=globals()["_load_slice_pricing_context"],
        resolve_telemetry_project_id=globals()["resolve_telemetry_project_id"],
        load_dispatch_telemetry=globals()["load_dispatch_telemetry"],
        get_task_turn=globals()["_load_mobile_task_turn_getter"](),
    )

def resolve_dispatch_telemetry_path(
    project_root: str | Path, *, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
) -> Path:
    """Resolve the JSONL telemetry file path following project state-dir conventions."""
    return _arf.resolve_dispatch_telemetry_path(
        project_root, state_dir=state_dir, telemetry_path=telemetry_path)

def resolve_telemetry_project_id(
    project_root: str | Path, *, config_view: Mapping | None = None,
) -> str | None:
    """Resolve one canonical project identity shared by all telemetry consumers."""
    return _arf.resolve_telemetry_project_id(project_root, config_view=config_view)

def _validate_source_filter(value: object) -> str:
    return _arf._validate_source_filter(value)

def record_dispatch_telemetry(
    project_root: str | Path, *, pool: str, model: str, role: str, ok: bool,
    semantic_state: str | None = None, error_code: str | None = None,
    timed_out: bool = False, duration_ms: int | float | None = None,
    credit_multiplier: int | float | None = None, complexity: str | None = None,
    initial_role: str | None = None, escalated: bool = False,
    dispatch_id: str | None = None, attempt_index: int = 1,
    now_ts: int | float | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None, project_id: str | None = None,
    anchor_id: str | None = None, token_usage: dict | None = None,
    cost_estimate: dict | None = None, scheduling_decision: dict | None = None,
    origin_family: str | None = None, audit_verdict: str | None = None,
    slice_id: str | None = None, cost_source: str | None = None,
    policy_digest: str | None = None, source_kind: str | None = None,
    turn_id: str | None = None, wp_id: str | None = None,
    task_terminal: bool | None = None, cancelled: bool | None = None,
    plan_id: str | None = None, plan_anchor_digest: str | None = None,
    task_title: str | None = None, wp_title: str | None = None, slice_title: str | None = None,
    started_at_ms: int | float | None = None, task_trait: str | None = None,
    finished_at_ms: int | float | None = None, verification_ok: bool | None = None,
    logical_audit_id: str | None = None, wave_id: str | None = None,
    review_scope: str | None = None, reasoning_effort: str | None = None,
    prefix_cache_sha256: str | None = None, quota_origin: str | None = None,
    overflow_promoted: bool | None = None, cost_balance_mode: str | None = None,
    task_id: str | None = None, stage_id: str | None = None,
    tier: str | None = None,
) -> dict:
    """Normalize and append one dispatch telemetry record under file lock."""
    return _atw.record_dispatch_telemetry_impl(
        project_root, hooks=_analytics_hooks(), pool=pool, model=model, role=role,
        ok=ok, semantic_state=semantic_state, error_code=error_code,
        timed_out=timed_out, duration_ms=duration_ms, credit_multiplier=credit_multiplier,
        complexity=complexity, initial_role=initial_role, escalated=escalated,
        dispatch_id=dispatch_id, attempt_index=attempt_index, now_ts=now_ts,
        state_dir=state_dir, telemetry_path=telemetry_path, project_id=project_id,
        anchor_id=anchor_id, token_usage=token_usage, cost_estimate=cost_estimate,
        scheduling_decision=scheduling_decision, origin_family=origin_family,
        audit_verdict=audit_verdict, slice_id=slice_id, cost_source=cost_source,
        policy_digest=policy_digest, source_kind=source_kind, turn_id=turn_id,
        wp_id=wp_id, task_terminal=task_terminal, cancelled=cancelled,
        plan_id=plan_id, plan_anchor_digest=plan_anchor_digest,
        task_title=task_title, wp_title=wp_title, slice_title=slice_title,
        started_at_ms=started_at_ms, finished_at_ms=finished_at_ms, task_trait=task_trait,
        logical_audit_id=logical_audit_id, wave_id=wave_id, verification_ok=verification_ok,
        review_scope=review_scope, reasoning_effort=reasoning_effort,
        prefix_cache_sha256=prefix_cache_sha256, quota_origin=quota_origin,
        overflow_promoted=overflow_promoted, cost_balance_mode=cost_balance_mode,
        task_id=task_id, stage_id=stage_id, tier=tier)

def _append_telemetry_idempotent(path: Path, record: dict) -> dict:
    return _atw._append_telemetry_idempotent_impl(path, record, hooks=_analytics_hooks())

def finalize_dispatch_telemetry_task(
    project_root: str | Path, *, source_kind: str, dispatch_id: str,
    attempt_index: int | None = None, cancelled: bool | None = None,
    error_code: str | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
) -> bool:
    """Idempotently upgrade a matching telemetry row to task_terminal=True."""
    return _atw.finalize_dispatch_telemetry_task_impl(
        project_root, source_kind=source_kind, dispatch_id=dispatch_id,
        attempt_index=attempt_index, cancelled=cancelled, error_code=error_code,
        state_dir=state_dir, telemetry_path=telemetry_path, hooks=_analytics_hooks())

def load_dispatch_telemetry(
    project_root: str | Path, *, window_days: int | float | None = None,
    now_ts: int | float | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None, since_ts: int | None = None,
    slice_id: str | None = None, task_id: str | None = None,
    source_kind: str = "all",
    include_watched_exec: bool = False,
    exclude_source_kinds: Sequence[str] | None = None,
    project_id: str | None = None,
    project_id_aliases: Sequence[str] | None = None,
) -> tuple[list[dict], int]:
    """Load JSONL telemetry records, skipping corrupt lines and applying time/filter cutoffs."""
    return _atr.load_dispatch_telemetry(
        project_root, window_days=window_days, now_ts=now_ts, state_dir=state_dir,
        telemetry_path=telemetry_path, since_ts=since_ts, slice_id=slice_id,
        task_id=task_id, source_kind=source_kind, include_watched_exec=include_watched_exec,
        exclude_source_kinds=exclude_source_kinds, project_id=project_id,
        project_id_aliases=project_id_aliases)

def read_dispatch_telemetry_records(
    project_root: str | Path, *, project_id: str | None = None,
    state_dir: str | Path | None = None, telemetry_path: str | Path | None = None,
    limit: int | None = None, include_watched_exec: bool = False,
    exclude_source_kinds: Sequence[str] | None = None,
    project_id_aliases: Sequence[str] | None = None,
) -> dict:
    """Read-only JSONL telemetry snapshot with honest corruption and project diagnostics."""
    return _atr.read_dispatch_telemetry_records(
        project_root, project_id=project_id, state_dir=state_dir,
        telemetry_path=telemetry_path, limit=limit,
        include_watched_exec=include_watched_exec,
        exclude_source_kinds=exclude_source_kinds,
        project_id_aliases=project_id_aliases)

def _summarize_watched_exec_runs(records: list[dict]) -> dict:
    return _atc._summarize_watched_exec_runs(records)

def _record_cost_usd(record: Mapping) -> float | None:
    """Consume only validated existing estimates or recomputed effective costs."""
    return _atc._record_cost_usd(record)

def _known_free_share(records: list[dict]) -> tuple[int, int, float | None]:
    return _atc._known_free_share(records)

def _reconcile_mobile_turn_terminal(
    project_root, state_dir, turn_id, *, project_id: str | None = None,
    record_project_id: str | None = None,
) -> str | None:
    return _atc._reconcile_mobile_turn_terminal_impl(
        project_root, state_dir, turn_id, project_id=project_id,
        record_project_id=record_project_id, hooks=_analytics_hooks())

def _classify_task_group(
    ordered: list[tuple[int, Mapping]], *, project_root=None, state_dir=None,
    project_id: str | None = None, activity_check=None,
    now_ts: int | float | None = None,
) -> str:
    return _atc._classify_task_group_impl(
        ordered, project_root=project_root, state_dir=state_dir,
        project_id=project_id, activity_check=activity_check, now_ts=now_ts,
        hooks=_analytics_hooks())

def _build_task_summary(
    records: list[dict], watched_exec_runs: dict, *, project_root=None,
    state_dir=None, project_id: str | None = None, activity_check=None,
    now_ts: int | float | None = None,
) -> dict:
    return _asc._build_task_summary_impl(
        records, watched_exec_runs, project_root=project_root, state_dir=state_dir,
        project_id=project_id, activity_check=activity_check, now_ts=now_ts,
        hooks=_analytics_hooks())

def _summarize_watched_scan(
    project_root, *, window_days, now_ts, state_dir, telemetry_path, since_ts,
    slice_id, project_id, dispatch_slice_map=None,
) -> dict:
    return _asc._summarize_watched_scan_impl(
        project_root, window_days=window_days, now_ts=now_ts, state_dir=state_dir,
        telemetry_path=telemetry_path, since_ts=since_ts, slice_id=slice_id,
        project_id=project_id, dispatch_slice_map=dispatch_slice_map,
        hooks=_analytics_hooks())

def _resolve_analytics_pricing_inputs(
    project_root: str | Path, *, pricing_table, public_prior,
    allow_prior_fallback: bool | None, global_config_path: str | Path | None,
    project_config_path: str | Path | None,
) -> tuple[Mapping | None, Mapping | None, bool]:
    return _asc._resolve_analytics_pricing_inputs_impl(
        project_root, pricing_table=pricing_table, public_prior=public_prior,
        allow_prior_fallback=allow_prior_fallback,
        global_config_path=global_config_path,
        project_config_path=project_config_path, hooks=_analytics_hooks())

def summarize_dispatch_analytics(
    project_root: str | Path, *, window_days: int | float | None = 30,
    now_ts: int | float | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None, since_ts: int | None = None,
    slice_id: str | None = None, task_id: str | None = None,
    source_kind: str = "all",
    project_id: str | None = None, activity_check=None,
    pricing_table: Mapping | None = _UNSET, public_prior: Mapping | None = _UNSET,
    dispatch_slice_map: Mapping[str, str] | None = None,
    global_config_path: str | Path | None = None,
    project_config_path: str | Path | None = None,
    allow_prior_fallback: bool | None = None,
) -> dict:
    """Summarize dispatch telemetry into overall, grouped, and advisory metrics."""
    return _asc.summarize_dispatch_analytics_impl(
        project_root, window_days=window_days, now_ts=now_ts, state_dir=state_dir,
        telemetry_path=telemetry_path, since_ts=since_ts, slice_id=slice_id,
        task_id=task_id, source_kind=source_kind, project_id=project_id,
        activity_check=activity_check, pricing_table=pricing_table,
        public_prior=public_prior, dispatch_slice_map=dispatch_slice_map,
        global_config_path=global_config_path, project_config_path=project_config_path,
        allow_prior_fallback=allow_prior_fallback, hooks=_analytics_hooks())

def _classify_subunit_dispatches(
    attempts: Sequence[tuple[int, Mapping]], *, project_root=None, state_dir=None,
    project_id: str | None = None, activity_check=None,
    now_ts: int | float | None = None,
) -> str:
    return _ass._classify_subunit_dispatches_impl(
        attempts, project_root=project_root, state_dir=state_dir,
        project_id=project_id, activity_check=activity_check, now_ts=now_ts,
        hooks=_analytics_hooks())

def _build_slice_task_summary(
    records: Sequence[Mapping], *, project_root=None, state_dir=None,
    project_id: str | None = None, activity_check=None,
    now_ts: int | float | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    pricing_table: Mapping | None = None, public_prior: Mapping | None = None,
    allow_prior_fallback: bool = True,
) -> dict:
    """Build task/slice-level execution telemetry summary across interfaces."""
    return _ass._build_slice_task_summary_impl(
        records, project_root=project_root, state_dir=state_dir,
        project_id=project_id, activity_check=activity_check, now_ts=now_ts,
        dispatch_slice_map=dispatch_slice_map, pricing_table=pricing_table,
        public_prior=public_prior, allow_prior_fallback=allow_prior_fallback,
        hooks=_analytics_hooks())

def _report_records(
    project_root, *, since_ts, slice_id, window_days, now_ts, state_dir,
    telemetry_path, source_kind="all", project_id=None,
    include_watched_exec=False, dispatch_slice_map=None, task_id=None,
) -> tuple[list[dict], int]:
    return _asc._report_records_impl(
        project_root, since_ts=since_ts, slice_id=slice_id, window_days=window_days,
        now_ts=now_ts, state_dir=state_dir, telemetry_path=telemetry_path,
        source_kind=source_kind, project_id=project_id,
        include_watched_exec=include_watched_exec,
        dispatch_slice_map=dispatch_slice_map, task_id=task_id,
        hooks=_analytics_hooks())

def _enrich_records_with_cost(
    records: Sequence[Mapping], *, pricing_table: Mapping | None,
    prior: Mapping | None, allow_prior_fallback: bool = True,
) -> tuple[list[dict], dict]:
    return _asc._enrich_records_with_cost_impl(
        records, pricing_table=pricing_table, prior=prior,
        allow_prior_fallback=allow_prior_fallback)

def build_execution_cost_report(
    project_root: str | Path, *, since_ts: int | None = None,
    slice_id: str | None = None, task_id: str | None = None,
    source_kind: str = "all", window_days: int = 7,
    now_ts: int | float | None = None, global_config_path: Path | None = None,
    project_config_path: Path | None = None, state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None, strict_public_prior: bool = True,
    project_id: str | None = None, activity_check=None,
    dispatch_slice_map: Mapping[str, str] | None = None, pricing_table=_UNSET,
    allow_prior_fallback: bool | None = None,
) -> dict:
    """Thin call-time injection wrapper around analytics_cost_report."""
    return _asc.build_execution_cost_report_impl(
        project_root, since_ts=since_ts, slice_id=slice_id, task_id=task_id,
        source_kind=source_kind, window_days=window_days, now_ts=now_ts,
        global_config_path=global_config_path,
        project_config_path=project_config_path, state_dir=state_dir,
        telemetry_path=telemetry_path, strict_public_prior=strict_public_prior,
        project_id=project_id, activity_check=activity_check,
        dispatch_slice_map=dispatch_slice_map, pricing_table=pricing_table,
        allow_prior_fallback=allow_prior_fallback, hooks=_analytics_hooks())


def _pareto_shadow_builder(evaluator, *, with_now: bool = False):
    from synodx.storage.analytics.analytics_calibration_reports import build_pareto_or_shadow_impl
    def build(project_root: str | Path, **kwargs) -> dict:
        return build_pareto_or_shadow_impl(
            project_root, evaluator=evaluator, with_now=with_now,
            report_records_fn=_report_records, enrich_records_fn=_enrich_records_with_cost,
            **kwargs)
    return build


build_pareto_calibration_report = _pareto_shadow_builder(
    evaluate_pareto_calibration, with_now=True)
build_shadow_replay_report = _pareto_shadow_builder(evaluate_shadow_replay)


def build_full_candidate_replay_report(project_root: str | Path, **kwargs) -> dict:
    """Run full-candidate snapshot replay enriched with local pricing-catalog/1."""
    from synodx.storage.analytics.analytics_calibration_reports import build_full_candidate_replay_impl
    return build_full_candidate_replay_impl(
        project_root, report_records_fn=_report_records,
        enrich_records_fn=_enrich_records_with_cost, **kwargs)


def build_scheduler_v2_calibration_report(project_root: str | Path, **kwargs) -> dict:
    """Combine online closed-loop calibration and tolerance-band sweep calibration."""
    from synodx.storage.analytics.analytics_calibration_reports import build_scheduler_v2_calibration_impl
    return build_scheduler_v2_calibration_impl(
        project_root, report_records_fn=_report_records,
        enrich_records_fn=_enrich_records_with_cost, **kwargs)
