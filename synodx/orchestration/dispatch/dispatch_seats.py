"""Evidence-gated seat selection over the live scan and the B1 ledger."""

from collections.abc import Mapping
from synodx.orchestration.dispatch import (
    seat_coverage_probes,
    seat_free_first_probe,
    seat_probe_cooldown,
    seat_probe_simulation,
    seat_selection_context as _ssc,
)
from synodx.orchestration.dispatch.dispatch_probe import probe_items
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.orchestration.dispatch.seat_selection_diagnostics import (
    AUDIT_OCCUPANCY,
    _AUDIT_PERMISSION,
    _DIAG_REASON_ORDER,
    _EXEC_PERMISSION,
    _READONLY,
    _WRITE,
    _apply_audit_occupancy,
    _build_selection_diagnostics,
    _diagnostic_rows_from_skipped,
    _enforce_flag,
    _hold_gaps,
    _invoke_allocator,
    _merge_diagnostic_rows,
    _normalize_degraded_fallback_tiers,
    _package_gap_roles,
    _pool_pressure_key,
    _probe_candidate_order,
    _resolve_advisory_policy,
    _seat_row,
    _skip_diagnostic_reason,
    _sorted_names,
)
from synodx.orchestration.dispatch.seat_probe_cooldown import (
    _HALF_OPEN_INFLIGHT,
    _HALF_OPEN_LOCK,
    _QUARANTINE_FAILURES,
    _find_probe_failure_row,
    _has_probe_failed_cooldown,
    _release_half_open_claims,
)
from synodx.orchestration.dispatch.seat_probe_simulation import (
    _allocation_satisfies_request,
    _collapse_probe_classes,
    _enabled_positive_weight_pools,
    _is_pure_advisory_request,
    _matched_binding_roles,
    _normalize_budget_state,
    _p1_audit_role_requirements,
    _p1_candidate_matches_any_audit_role,
    _priority1_order,
    _probe_budget_summary,
    _sim_candidate_potential_fields,
)
from synodx.orchestration.dispatch.seat_free_first_probe import (
    _entry_is_broken_work,
    _free_first_work_mode,
    _free_seat_count,
    _item_is_broken_work,
    _selected_work_is_free,
)
from synodx.orchestration.dispatch.seat_coverage_probes import (
    _EXEC_ROLE_RANK,
    _coverage_audit_roles,
    _coverage_item_allowed,
    _item_matches_audit_role,
)

from synodx.orchestration.dispatch.dispatch_seats_helpers import (
    _allocate_seats,
    _classify_selection,
    _collect_usable_evidence,
    _expected_fingerprints,
    _filter_cooldowns,
    _package_request,
    _prepare_selection_inputs,
    _probe_deps,
    _probe_exec_roles,
    _quota_gated,
    _resolve_eager_background_probe,
    apply_occupancy,
    build_selection_catalog,
)

from synodx.orchestration.dispatch import (
    dispatch_seats_helpers as _dispatch_seats_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _build_selection_body(
    retests, selection, merged_skips, max_credit_multiplier, multipliers, *,
    pool_coverage_probe, raw_profiles, coverage_state, warnings, usable,
) -> dict:
    return _ssc._build_selection_body(**locals())


def _prepare_seat_candidates(selection, executors, selection_policy, prior,
                             package, active_cooldowns, now_ts, evidence_policy,
                             refresh_stale=False):
    return _ssc._prepare_seat_candidates_impl(
        **locals(), classify_selection_fn=_classify_selection,
        expected_fingerprints_fn=_expected_fingerprints,
        filter_cooldowns_fn=_filter_cooldowns)


def _build_select_context(
    project_root, models, selection_policy, audit_roles, model_credit_multipliers,
    public_prior, eligible_exec_roles, min_exec_rank, purpose, recent_records,
    project_id, failed_attempts, free_trial_min_rank, task_trait,
    audit_quorum_shortage_strategy, advisory_seats_enabled, advisory_seat_count,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors,
    degraded_audit_fallback_tiers, exclude_profiles, restrict_pools, shortage_advisory_allowed=None,
):
    return _ssc._build_select_context_impl(
        **locals(), resolve_advisory_policy_fn=_resolve_advisory_policy,
        prepare_selection_inputs_fn=_prepare_selection_inputs,
        package_request_fn=_package_request)


def _apply_p1_overrides(selection, ratio, absolute, advisory_cap, half_life, clamp):
    _ssc._apply_p1_overrides(selection, ratio, absolute, advisory_cap, half_life, clamp)


def _selection_body_for_candidates(wanted, usable, quota, multipliers, *, root,
                                   prior, fingerprints, retests, selection, skips,
                                   max_multiplier, coverage_probe, raw_profiles,
                                   coverage_state, warnings):
    return _ssc._selection_body_for_candidates_impl(
        **locals(), quota_gated_fn=_quota_gated,
        build_selection_body_fn=_build_selection_body,
        merged_skips_fn=_merged_skips)


def _seat_prober_parts(prober, evidence_policy, executors, project_root, ttl_seconds):
    return _ssc._seat_prober_parts(prober, evidence_policy, executors,
                                   project_root, ttl_seconds)


def _seat_capability_with_budget(formal_expected_cost, advisory_budget_remaining,
                                 require_advisory, **kwargs):
    return _ssc._seat_capability_with_budget(
        formal_expected_cost, advisory_budget_remaining, require_advisory, **kwargs)


def _merged_skips(classified, probe_skipped, quota_skipped, cooldown_skipped=()) -> dict:
    return _ssc._merged_skips(
        classified, probe_skipped, quota_skipped, cooldown_skipped=cooldown_skipped)


def _sim_candidate(item, ctx, valid_row=None):
    return seat_probe_simulation._sim_candidate(item, ctx, valid_row, deps=_probe_deps())


def _simulate_allocation(candidates, ctx):
    return seat_probe_simulation._simulate_allocation(candidates, ctx, deps=_probe_deps())


def _simulate_ok(candidates, ctx) -> bool:
    return seat_probe_simulation._simulate_ok(candidates, ctx, deps=_probe_deps())


def _priority1_candidates(ctx, valid_rows, valid_keys, eligible) -> tuple[list, list]:
    return seat_probe_simulation._priority1_candidates(ctx, valid_rows, valid_keys, eligible, deps=_probe_deps())


def _minimal_probe_subset(base, ordered, ctx):
    return seat_probe_simulation._minimal_probe_subset(base, ordered, ctx, deps=_probe_deps())


def _greedy_pruned_keys(base, ordered, ctx) -> list:
    return seat_probe_simulation._greedy_pruned_keys(base, ordered, ctx, deps=_probe_deps())


def _circuit_broken_free_keys(ctx, candidates) -> set[tuple[str, str]]:
    return seat_free_first_probe._circuit_broken_free_keys(ctx, candidates, deps=_probe_deps())


def _circuit_eval_candidates(ctx, items) -> list[dict]:
    return seat_free_first_probe._circuit_eval_candidates(ctx, items, deps=_probe_deps())


def _wanted_sim_candidates(ctx, items, valid_rows=None) -> list:
    return seat_free_first_probe._wanted_sim_candidates(ctx, items, valid_rows, deps=_probe_deps())


def _eligible_sim_candidates(ctx, eligible):
    return seat_free_first_probe._eligible_sim_candidates(ctx, eligible, deps=_probe_deps())


def _append_circuit_broken_skips(ctx, wanted_map, skipped, valid_rows=None):
    return seat_free_first_probe._append_circuit_broken_skips(ctx, wanted_map, skipped, valid_rows, deps=_probe_deps())


def _simulation_selects_free(candidates, ctx, *, min_free=None) -> bool:
    return seat_free_first_probe._simulation_selects_free(candidates, ctx, min_free=min_free, deps=_probe_deps())


def _is_free_work_entry(entry, ctx, broken_keys=None) -> bool:
    return seat_free_first_probe._is_free_work_entry(entry, ctx, broken_keys, deps=_probe_deps())


def _free_first_probe_order(ordered, ctx, broken_keys=None) -> list:
    return seat_free_first_probe._free_first_probe_order(ordered, ctx, broken_keys, deps=_probe_deps())


def _minimal_free_subset(base, pool, free_keys, ctx, max_size, *, min_free=None) -> list | None:
    return seat_free_first_probe._minimal_free_subset(base, pool, free_keys, ctx, max_size, min_free=min_free, deps=_probe_deps())


def _free_first_probe_subset(base, ordered, ctx, *, min_free=None) -> list | None:
    return seat_free_first_probe._free_first_probe_subset(base, ordered, ctx, min_free=min_free, deps=_probe_deps())


def _claim_half_open_probe(ctx, eligible, planned_keys, reasons):
    return seat_probe_cooldown._claim_half_open_probe(ctx, eligible, planned_keys, reasons, deps=_probe_deps())


def _priority1_missing_keys(ctx, valid_rows, valid_keys, eligible) -> list:
    return seat_coverage_probes._priority1_missing_keys(ctx, valid_rows, valid_keys, eligible, deps=_probe_deps())


def _plan_coverage_probes(ctx, valid_rows, valid_keys, eligible, reasons):
    return seat_coverage_probes._plan_coverage_probes(ctx, valid_rows, valid_keys, eligible, reasons, deps=_probe_deps())


def _probe_failure_cooldown(ctx, item, probe, warnings, warning_map, key) -> None:
    return seat_probe_cooldown._probe_failure_cooldown(ctx, item, probe, warnings, warning_map, key, deps=_probe_deps())


def _clear_probe_cooldown(ctx, item, warnings, warning_map, key) -> None:
    return seat_probe_cooldown._clear_probe_cooldown(ctx, item, warnings, warning_map, key, deps=_probe_deps())


def _apply_probe_side_effects(planned, probes, ctx, warnings) -> dict:
    return seat_probe_cooldown._apply_probe_side_effects(planned, probes, ctx, warnings, deps=_probe_deps())


@_ssc._wrap_select_seats_with_shortage
def select_seats(project_root, *, models, selection_policy, executors, exec_roles, audit_roles,
                 author_families=(), now_ts, refresh_stale=False, ttl_seconds=None, evidence_policy=None,
                 quota_evidence=None, enforce_exec_le_audit_default=False, model_credit_multipliers=None,
                 max_credit_multiplier=None, prior_pool_usage=None, prior_audit_usage=None,
                 pool_concurrency_limits=None, wave_scoped_concurrency=True, prober=probe_items,
                 active_cooldowns=None, ondemand_probe=True, probe_max_workers=4,
                 quota_low_pools: set[str] | frozenset[str] = frozenset(),
                 pool_coverage_probe: bool = False, probe_budget: int | None = None,
                 probe_budget_state: dict | None = None, public_prior: Mapping | None = None,
                 explicit_now_ts: bool = False, eligible_exec_roles: tuple | None = None,
                 min_exec_rank: int = 1, purpose: str = 'work', recent_records=(),
                 project_id=None, failed_attempts=(),
                 audit_quorum_shortage_strategy: str | None = None,
                 quorum_shortage_min_reviewers: int | None = None,
                 quorum_shortage_min_supervisors: int | None = None,
                 degraded_audit_fallback_tiers: tuple[str, ...] | list[str] | None = None,
                 advisory_seats_enabled: bool | None = None, advisory_seat_count: int | None = None,
                 eager_background_probe: bool | None = None,
                 free_trial_min_rank: int | None = None, task_trait: str | None = None,
                 audit_role_requirements: Mapping[str, Mapping] | None = None,
                 required_tool_access: str = 'any', advisory_required_tool_access: str = 'any',
                 require_sensitive_read_isolation: bool = False, audit_purpose: str | None = None,
                 exclude_profiles: frozenset[str] = frozenset(), restrict_pools: frozenset[str] | None = None,
                 formal_audit_families: frozenset[str] = frozenset(),
                 cost_tolerance_ratio=None, cost_tolerance_abs=None,
                 advisory_paid_cost_cap_ratio=None, deficit_decay_half_life_sec=None,
                 deficit_clamp_max=None, prior_exec_deficits=None, prior_audit_deficits=None,
                 formal_expected_cost=None, advisory_budget_remaining=None, require_advisory=None,
                 online_calibration_policy=None) -> dict:
    """Allocate seats using only unexpired ledger evidence plus fresh probes."""
    cap_policy = _seat_capability_with_budget(
        formal_expected_cost, advisory_budget_remaining, require_advisory,
        audit_role_requirements=audit_role_requirements, required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, exclude_profiles=exclude_profiles,
        restrict_pools=restrict_pools, formal_audit_families=formal_audit_families)
    (shortage, shortage_policy, multipliers, raw_profiles, selection,
     prior, package) = _build_select_context(
        project_root, models, selection_policy, audit_roles, model_credit_multipliers,
        public_prior, eligible_exec_roles, min_exec_rank, purpose, recent_records,
        project_id, failed_attempts, free_trial_min_rank, task_trait,
        audit_quorum_shortage_strategy, advisory_seats_enabled, advisory_seat_count,
        quorum_shortage_min_reviewers, quorum_shortage_min_supervisors,
        degraded_audit_fallback_tiers, exclude_profiles, restrict_pools)
    _apply_p1_overrides(selection, cost_tolerance_ratio, cost_tolerance_abs,
                        advisory_paid_cost_cap_ratio, deficit_decay_half_life_sec, deficit_clamp_max)
    shortage_strategy, advisory_enabled, advisory_count, shortage_min_r, shortage_min_s, fallback_tiers = shortage
    wanted, skipped, cooldown_skipped, expected_fps, conflict_keys, change_driven = _prepare_seat_candidates(
        selection, executors, selection_policy, prior, package,
        active_cooldowns, now_ts, evidence_policy, refresh_stale=refresh_stale)
    prober_parts = _seat_prober_parts(prober, evidence_policy, executors, project_root, ttl_seconds)
    enforce = _enforce_flag(evidence_policy, enforce_exec_le_audit_default)
    cal_kw = dict(online_calibration_policy=online_calibration_policy,
                  recent_records=recent_records, task_trait=task_trait)
    usable, retests, probe_skipped, skipped, warnings, coverage_state = _collect_usable_evidence(
        project_root, wanted, skipped, raw_profiles=raw_profiles, selection=selection,
        executors=executors, probe_exec_roles=_probe_exec_roles(exec_roles, package),
        audit_roles=audit_roles, author_families=author_families, now_ts=now_ts,
        refresh_stale=refresh_stale, prober_parts=prober_parts,
        pool_coverage_probe=pool_coverage_probe, probe_budget=probe_budget,
        probe_budget_state=probe_budget_state, probe_max_workers=probe_max_workers,
        pool_concurrency_limits=pool_concurrency_limits, quota_evidence=quota_evidence,
        multipliers=multipliers, max_credit_multiplier=max_credit_multiplier,
        prior_pool_usage=prior_pool_usage, prior_audit_usage=prior_audit_usage,
        evidence_policy=evidence_policy, enforce=enforce, quota_low_pools=quota_low_pools,
        wave_scoped_concurrency=wave_scoped_concurrency, prior=prior, expected_fps=expected_fps,
        conflict_keys=conflict_keys, change_driven=change_driven, explicit_now_ts=explicit_now_ts,
        package=package, ondemand_probe=ondemand_probe, shortage_policy=shortage_policy,
        eager_background_probe=_resolve_eager_background_probe(
            eager_background_probe, probe_budget_state, purpose, refresh_stale),
        capability_policy=cap_policy, prior_exec_deficits=prior_exec_deficits,
        prior_audit_deficits=prior_audit_deficits, **cal_kw)
    candidates, body = _selection_body_for_candidates(
        wanted, usable, quota_evidence, multipliers, root=project_root, prior=prior,
        fingerprints=expected_fps, retests=retests, selection=selection,
        skips=(skipped, probe_skipped, cooldown_skipped), max_multiplier=max_credit_multiplier,
        coverage_probe=pool_coverage_probe, raw_profiles=raw_profiles,
        coverage_state=coverage_state, warnings=warnings)
    return _allocate_seats(
        candidates, exec_roles=exec_roles, audit_roles=audit_roles,
        author_families=author_families, now_ts=now_ts, selection=selection,
        evidence_policy=evidence_policy, body=body, usable=usable, enforce=enforce,
        max_credit_multiplier=max_credit_multiplier, prior_pool_usage=prior_pool_usage or None,
        prior_audit_usage=prior_audit_usage, pool_concurrency_limits=pool_concurrency_limits,
        wave_scoped_concurrency=wave_scoped_concurrency, catalog_candidates=raw_profiles,
        quota_low_pools=quota_low_pools, package=package,
        audit_quorum_shortage_strategy=shortage_strategy, quorum_shortage_min_reviewers=shortage_min_r,
        quorum_shortage_min_supervisors=shortage_min_s, degraded_audit_fallback_tiers=fallback_tiers,
        advisory_seats_enabled=advisory_enabled, advisory_seat_count=advisory_count,
        capability_policy=cap_policy, prior_exec_deficits=prior_exec_deficits,
        prior_audit_deficits=prior_audit_deficits, project_id=project_id, **cal_kw)


install_facade_bridge(__name__, (_dispatch_seats_helpers,))
