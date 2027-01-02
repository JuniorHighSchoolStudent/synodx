"""Extracted submodule ``dispatch_seats_helpers`` from ``dispatch_seats.py``."""

import contextvars
from synodx.orchestration.dispatch import (
    dispatch_probe,
    seat_allocation_runner as _sar,
    seat_catalog_and_targets as _scat,
    seat_coverage_runtime as _scr,
    seat_evidence_and_quota as _sev,
    seat_selection_context as _ssc,
    seat_selection_diagnostics,
)
from synodx.policy.allocator.capability_discovery_allocator import (
    allocate_diverse_topology,
    allocate_package_topology,
)
from synodx.orchestration.dispatch.dispatch_probe import retest_reasons
from synodx.orchestration.dispatch.seat_selection_diagnostics import (
    SeatProbeDeps,
    _DEFAULT_DEGRADED_FALLBACK_TIERS,
)


try:
    from synodx.orchestration.dispatch.dispatch_probe import _mode_profile_allowed
except ImportError:
    def _mode_profile_allowed(entry, mode) -> bool:
        modes = entry.get('modes')
        if not isinstance(modes, (list, tuple)) or mode not in modes:
            return False
        if mode == 'work' and bool(entry.get('declared_readonly')):
            return False
        if mode == 'ask' and entry.get('declared_readonly') is not True:
            return False
        return True


def _probe_deps() -> SeatProbeDeps:
    """Assemble the six live callbacks from this module's globals at call time."""
    g = globals()
    return SeatProbeDeps(
        candidate_fn=g['_candidate'],
        resolve_cost_fn=g['_resolve_cost'],
        extract_fingerprint_str_fn=g['_extract_fingerprint_str'],
        planned_probe_item_fn=g['_planned_probe_item'],
        allocate_diverse_topology_fn=g['allocate_diverse_topology'],
        allocate_package_topology_fn=g['allocate_package_topology'],
    )


_ACTIVE_CLAIM_CTX: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    'synodx_active_dispatch_claim', default=None
)


_ALLOCATION_CAPTURE_CTX: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    'synodx_allocation_capture', default=None
)


def apply_occupancy(base_kwargs: dict) -> None:
    _scat._apply_occupancy_impl(base_kwargs, claim_ctx=_ACTIVE_CLAIM_CTX)


def _filter_cooldowns(wanted, active_cooldowns, now_ts, expected_fps=None,
                      refresh_stale: bool = False) -> tuple[list, list]:
    return _scat._filter_cooldowns_impl(
        **locals(), extract_fingerprint_str_fn=_extract_fingerprint_str)


def _expected_fingerprints(wanted, executors, evidence_policy) -> tuple[dict | None, set]:
    return _scat._expected_fingerprints(wanted, executors, evidence_policy)


def build_selection_catalog(models) -> list[dict]:
    return _scat.build_selection_catalog(models)


_selection_profiles = build_selection_catalog


def _classify(selected, executors, overrides, prior=None) -> tuple[list, dict]:
    return _scat._classify(selected, executors, overrides, prior=prior)


def _classify_package(selected, executors, overrides, prior, *,
                      purpose: str = 'work') -> tuple[list, dict]:
    return _scat._classify_package_impl(
        **locals(), mode_profile_allowed_fn=_mode_profile_allowed)


def _extract_fingerprint_str(expected_fps, key) -> str | None:
    return _scat._extract_fingerprint_str(expected_fps, key)


def _reason_is_active(key, reason, active, expected_fingerprints,
                      refresh_stale: bool) -> bool:
    return _sev._reason_is_active(key, reason, active, expected_fingerprints,
                                  refresh_stale)


def _retest_row(item, reason, probe) -> dict:
    return _sev._retest_row(item, reason, probe)


def _planned_probe_item(item, reason, *, now_ts, explicit_now_ts: bool) -> dict:
    return _sev._planned_probe_item(item, reason, now_ts=now_ts,
                                    explicit_now_ts=explicit_now_ts)


def _usable_evidence(project_root, wanted, *, now_ts, refresh_stale, prober_parts,
                     exec_roles=(), audit_roles=(), author_families=(),
                     ondemand_probe=True, probe_max_workers=4, pool_concurrency_limits=None,
                     expected_fingerprints=None, conflict_keys=frozenset(),
                     change_driven=True, explicit_now_ts=False,
                     advisory_seats_enabled=False, quota_evidence=None,
                     probe_budget=None):
    return _sev._usable_evidence(**locals())


def _candidate(item, evidence, quota, cost, cost_source, expected_fps=None) -> dict:
    return _sev._candidate_impl(
        item, evidence, quota, cost, cost_source, expected_fps=expected_fps,
        extract_fingerprint_str_fn=_extract_fingerprint_str)


def _resolve_cost(quota, multipliers, item, *, prior=None):
    return _sev._resolve_cost(quota, multipliers, item, prior=prior)


def _quota_gated(wanted, usable, quota_evidence, multipliers, project_root=None,
                 prior=None, expected_fps=None):
    return _sev._quota_gated_impl(
        **locals(), candidate_fn=_candidate, resolve_cost_fn=_resolve_cost)


def _build_shortage_capability_snapshot(allocation, effective_candidates,
                                        base_kwargs, selection, package=None):
    return _sar._build_shortage_capability_snapshot(
        allocation, effective_candidates, base_kwargs, selection, package=package)


def _run_allocation(candidates, base_kwargs, *, package):
    """Use the single package allocator for package calls, else the legacy one."""
    return _sar._run_allocation_impl(
        candidates, base_kwargs, package=package,
        allocate_diverse_fn=allocate_diverse_topology,
        allocate_package_fn=allocate_package_topology,
        capture_ctx=_ALLOCATION_CAPTURE_CTX)


def _without_prior_usage_winner(candidates, base_kwargs, exec_roles):
    return seat_selection_diagnostics._without_prior_usage_winner(
        candidates, base_kwargs, exec_roles,
        allocate_diverse_topology_fn=allocate_diverse_topology)


def _allocate_seats(candidates, *, exec_roles, audit_roles, author_families, now_ts, selection,
                    evidence_policy, enforce, body, usable, max_credit_multiplier=None, prior_pool_usage=None,
                    prior_audit_usage=None, pool_concurrency_limits=None, wave_scoped_concurrency=True,
                    catalog_candidates=None, quota_low_pools=frozenset(), package=None,
                    audit_quorum_shortage_strategy='strict_hold',
                    quorum_shortage_min_reviewers=1,
                    quorum_shortage_min_supervisors=1,
                    degraded_audit_fallback_tiers=_DEFAULT_DEGRADED_FALLBACK_TIERS,
                    advisory_seats_enabled=False,
                    advisory_seat_count=0, shortage_advisory_allowed=None,
                    capability_policy=None, prior_exec_deficits=None,
                    prior_audit_deficits=None, online_calibration_policy=None,
                    recent_records=(), project_id=None, task_trait=None):
    return _sar._allocate_seats_impl(
        **locals(), run_allocation_fn=_run_allocation,
        allocate_diverse_fn=allocate_diverse_topology,
        allocate_package_fn=allocate_package_topology,
        without_prior_usage_winner_fn=_without_prior_usage_winner,
        apply_occupancy_fn=apply_occupancy)


def _coverage_usable(wanted_map, reasons, active, planned_keys, probes, deferred,
                     usable_after, budget_state, warning_map, no_executor_keys=frozenset(),
                     conflict_keys=frozenset(), expected_fingerprints=None,
                     refresh_stale: bool = False):
    return _scr._coverage_usable_impl(
        **locals(), retest_row_fn=_retest_row, reason_is_active_fn=_reason_is_active)


def _run_coverage_probes(project_root, wanted, skipped, *, ctx, prober_parts,
                         now_ts, refresh_stale, probe_max_workers,
                         pool_concurrency_limits, expected_fingerprints=None,
                         conflict_keys=frozenset(), change_driven=True):
    return _scr._run_coverage_probes_impl(
        **locals(), match_executor_profile_fn=dispatch_probe.match_executor_profile,
        retest_reasons_fn=retest_reasons, probe_deps=_probe_deps(),
        coverage_usable_fn=_coverage_usable)


def _coverage_evidence(project_root, wanted, skipped, *, raw_profiles, selection,
                       executors, exec_roles, audit_roles, author_families, now_ts,
                       refresh_stale, prober_parts, probe_budget, probe_budget_state,
                       probe_max_workers, pool_concurrency_limits, quota_evidence,
                       multipliers, max_credit_multiplier, prior_pool_usage,
                       prior_audit_usage, evidence_policy, enforce, quota_low_pools,
                       wave_scoped_concurrency, prior=None, expected_fingerprints=None,
                       conflict_keys=frozenset(), change_driven=True,
                       explicit_now_ts=False, package=None, shortage_policy=None,
                       eager_background_probe: bool = True, capability_policy=None,
                       prior_exec_deficits=None, prior_audit_deficits=None, shortage_advisory_allowed=None,
                       online_calibration_policy=None, recent_records=(), task_trait=None):
    return _scr._coverage_evidence_impl(
        **locals(), run_coverage_probes_fn=_run_coverage_probes)


def _resolve_prior(prior, policy_norm, project_root, selection_policy):
    return _scr._resolve_prior(prior, policy_norm, project_root, selection_policy)


def _package_request(eligible_exec_roles, min_exec_rank, purpose, recent_records,
                     project_id, failed_attempts, prior,
                     free_trial_min_rank: int | None = None,
                     task_trait: str | None = None,
                     cascade_routing_policy=None):
    return _scr._package_request(**locals())


def _probe_exec_roles(exec_roles, package) -> tuple:
    return _scr._probe_exec_roles(exec_roles, package)


def _collect_usable_evidence(
    project_root, wanted, skipped, *, raw_profiles, selection, executors,
    probe_exec_roles, audit_roles, author_families, now_ts, refresh_stale,
    prober_parts, pool_coverage_probe, probe_budget, probe_budget_state,
    probe_max_workers, pool_concurrency_limits, quota_evidence, multipliers,
    max_credit_multiplier, prior_pool_usage, prior_audit_usage,
    evidence_policy, enforce, quota_low_pools, wave_scoped_concurrency,
    prior, expected_fps, conflict_keys, change_driven, explicit_now_ts,
    package, ondemand_probe, shortage_policy=None,
    eager_background_probe: bool = True, capability_policy=None,
    prior_exec_deficits=None, prior_audit_deficits=None, shortage_advisory_allowed=None,
    online_calibration_policy=None, recent_records=(), task_trait=None,
):
    return _scr._collect_usable_evidence_impl(
        **locals(), coverage_evidence_fn=_coverage_evidence,
        usable_evidence_fn=_usable_evidence)


def _separate_advisory_acl(policy):
    return _ssc._separate_advisory_acl(policy)


def _restore_advisory_acl(selection, advisory_acl):
    return _ssc._restore_advisory_acl(selection, advisory_acl)


def _restricted_profiles(profiles, exclude_profiles=frozenset(), restrict_pools=None):
    return _ssc._restricted_profiles(profiles, exclude_profiles=exclude_profiles,
                                     restrict_pools=restrict_pools)


def _prepare_selection_inputs(project_root, models, selection_policy, audit_roles,
                              model_credit_multipliers, public_prior,
                              exclude_profiles=frozenset(), restrict_pools=None):
    return _ssc._prepare_selection_inputs_impl(
        **locals(), build_catalog_fn=build_selection_catalog,
        resolve_prior_fn=_resolve_prior, separate_acl_fn=_separate_advisory_acl,
        restore_acl_fn=_restore_advisory_acl,
        restricted_profiles_fn=_restricted_profiles)


def _classify_selection(selection, executors, selection_policy, prior, package):
    return _ssc._classify_selection_impl(
        **locals(), classify_fn=_classify, classify_package_fn=_classify_package)


def _resolve_eager_background_probe(eager_background_probe, probe_budget_state,
                                    purpose: str, refresh_stale: bool) -> bool:
    return _ssc._resolve_eager_background_probe(
        eager_background_probe, probe_budget_state, purpose, refresh_stale)
