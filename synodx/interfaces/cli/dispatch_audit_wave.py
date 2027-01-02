"""Concurrent audit wave scheduler for frozen work packages."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from pathlib import Path
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command as dc
from synodx.orchestration.dispatch import dispatch_seats as ds
from synodx.interfaces.cli.dispatch_wave import _atomic_write_new_json, wave_lock
from synodx.interfaces.cli import audit_wave_dispatch_loop as _awdl
from synodx.interfaces.cli import audit_wave_execution as _awsex
from synodx.interfaces.cli import audit_wave_preflight as _awpf
from synodx.interfaces.cli import audit_wave_seat_selection as _awss
from synodx.interfaces.cli import audit_wave_shortage_dispatch as _awsd
from synodx.interfaces.cli import audit_wave_shortage_rebind as _awsr
from synodx.interfaces.cli import audit_wave_shortage_recovery as _awsrc
from synodx.interfaces.cli import audit_wave_subset_planning as _awsp
from synodx.interfaces.cli.audit_wave_advisory_plan import _advisory_allowed_roles, _add_auto_advisory_requests, _advisory_budget_remaining, _cap_exceeded, _clone_request_for_advisory, _confirm_optional_cap as _awap_confirm_optional_cap, _effective_policy_digest, _handle_advisory_cap, _materialize_advisory_task_files, _optional_cap_omitted, _plan_advisory_task_file, _read_task_summary, _record_advisory_attempt_settlement, _set_req_attr, _update_formal_expected_cost, _write_advisory_task_file
from synodx.interfaces.cli.audit_wave_artifacts import _cleanup_staging_paths, _fallback_attempt_dispatch_id, _fallback_dispatch_id, _logical_audit_id, _new_wave_id, _payload_dispatch_id, _payload_duration_ms, _payload_error_code, _payload_execution, _publication_metadata, _publish_terminal_seat_artifacts, _read_json_mapping, _rebind_json_paths, _seat_metadata, _stamp_json_metadata, _staging_paths_for_attempt, _validate_advisory_receipt_contract, _verify_audit_receipts, _write_json_atomic_staging
from synodx.interfaces.cli.audit_wave_failover import _NON_FAILOVER_INVALIDATION_REASONS, _NON_FAILOVER_STATUSES, _build_failover_attempt_record, _is_overflow_outcome, _is_transient_failover_outcome, _merge_failover_records, _record_advisory_warning, _release_failed_attempt_occupancy, _seat_entry_from_outcome, _try_wave_failure_recovery, _update_wave_attempt_counter
from synodx.interfaces.cli.audit_wave_preflight import _VALID_STATUSES, _collect_occupancy, _collect_sibling_outputs, _validate_wave_package_entry
from synodx.interfaces.cli.audit_wave_seat_selection import _ADVISORY_BUDGET_CTX, _AuditWaveHooks, _EXCLUDE_PROFILES_CTX, _FORCE_STRICT_HOLD_CTX, _FORMAL_AUDIT_FAMILIES_CTX, _ROLE_REQUIREMENTS_CTX, _build_role_requirements, _capability_select_kwargs, _filter_readonly_ask_executors, _resolve_roles_for_sample_req, _select_remaining
from synodx.interfaces.cli.audit_wave_execution import _audit_exception_outcome, _audit_outcome_attempt_index, _audit_seat_outcome, _clone_request_for_seat, _execute_single_audit, _physical_audit_identity, _read_wp_audit_verdict
from synodx.interfaces.cli.audit_wave_shortage_dispatch import _canonical_defer_reason, _package_advisory_rows
from synodx.interfaces.cli.audit_wave_shortage_rebind import _MAX_ADVISORY_ACL_RETRIES, _advisory_summary_from_map, _pair_advisory_seats_with_acl, _rebind_degraded_seats, _rebind_shortage_decision
from synodx.interfaces.cli.audit_wave_shortage_recovery import _abort_shortage_stability, _collect_locked_picks
from synodx.interfaces.cli.audit_wave_subset_planning import _MAX_SUBSET_PROBES, _dispatchable_seats, _pool_remaining_capacity, _sel_shortage_triggered
from synodx.interfaces.cli.audit_wave_validation import _HEX40_RE, _REQUIRED_REQ_ATTRS, _VALID_EXEC_ROLES, _author_receipt_wp_matches, _extract_author_families, _has_preset_pool_or_model, _normalize_family, _req_attr, _sha256_file, _task_file_matches_wp, _validate_author_binding, _validate_author_bindings, _validate_author_receipt_payload, _validate_package_entry, _validate_request_entry


def _wave_hooks() -> _AuditWaveHooks:
    return _AuditWaveHooks(
        select_remaining=_select_remaining,
        select_remaining_strict=_select_remaining_strict,
        select_for_state=_select_for_state,
        add_auto_advisory_requests=_add_auto_advisory_requests,
        build_role_requirements=_build_role_requirements,
        collect_occupancy=_collect_occupancy,
        plan_package_subset=_plan_package_subset,
        execute_single_audit=_execute_single_audit,
        try_wave_failure_recovery=_try_wave_failure_recovery,
        publish_terminal_seat_artifacts=_publish_terminal_seat_artifacts,
        confirm_optional_cap=_confirm_optional_cap,
        plan_advisory_picks=_plan_advisory_picks,
    )


def _confirm_optional_cap(state, role, excluded, busy, limits, selection):
    return _awap_confirm_optional_cap(
        state, role, excluded, busy, limits, selection,
        select_for_state_fn=_select_for_state)


def _select_remaining_strict(req: Any, roles: Any, excluded: Any, busy: Any,
                             limits: Any) -> dict[str, Any]:
    return _awss._select_remaining_strict_impl(
        req, roles, excluded, busy, limits, hooks=_wave_hooks())


def _select_for_state(
    state: dict[str, Any], roles: Any, excluded: Any, busy: Any, limits: Any,
    *, strict: bool = False, exclude_profiles: Any = None,
    advisory_role: str | Sequence[str] | None = None,
    apply_advisory_budget: bool = True,
) -> dict[str, Any]:
    return _awss._select_for_state_impl(
        state, roles, excluded, busy, limits, strict=strict,
        exclude_profiles=exclude_profiles, advisory_role=advisory_role,
        apply_advisory_budget=apply_advisory_budget,
        hooks=_wave_hooks())


def _permanent_joint_feasible(state: dict[str, Any], roles: list[str],
                              excluded: set[str]) -> bool:
    return _awsp._permanent_joint_feasible_impl(
        state, roles, excluded, hooks=_wave_hooks())


def _plan_package_subset(
    state: dict[str, Any], remaining_roles: list[str], excluded: set[str],
    busy: set[str], limits: dict[str, Any], isolated_profiles: set[str],
) -> tuple[list[tuple[str, str, str, str | None, Mapping[str, Any]]], bool]:
    return _awsp._plan_package_subset_impl(
        state, remaining_roles, excluded, busy, limits, isolated_profiles,
        hooks=_wave_hooks())


def _build_wave_state(wp_id: str, entry: Mapping[str, Any],
                      shared_seen_outputs: set[str]) -> dict[str, Any]:
    return _awpf._build_wave_state_impl(
        wp_id, entry, shared_seen_outputs, hooks=_wave_hooks())


def _preflight_audit_wave_packages(
    packages: Mapping[str, Mapping[str, Any]],
    wave_output_path: Path | str | None = None,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    return _awpf._preflight_audit_wave_packages_impl(
        packages, wave_output_path, hooks=_wave_hooks())


def _resolve_shortage_advisory_acl(
    state: dict[str, Any], base_sel: Mapping[str, Any],
    remaining_roles: list[str], excluded: set[str],
) -> tuple[Mapping[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str]] | None:
    return _awsr._resolve_shortage_advisory_acl_impl(
        state, base_sel, remaining_roles, excluded, hooks=_wave_hooks())


def _try_activate_shortage(state: dict[str, Any], remaining_roles: list[str],
                           excluded: set[str]) -> bool:
    return _awsr._try_activate_shortage_impl(
        state, remaining_roles, excluded, hooks=_wave_hooks())


def _select_degraded_recovery_seat(
    state: dict[str, Any], role: str, excl_pids: set[str],
    fixed_profiles: set[str], excl_fams: set[str], role_excluded: set[str],
) -> Mapping[str, Any] | None:
    return _awsrc._select_degraded_recovery_seat_impl(
        state, role, excl_pids, fixed_profiles, excl_fams, role_excluded,
        hooks=_wave_hooks())


def _recover_advisory_shortage_roles(
    state: dict[str, Any], rec_adv: list[str], base_forbidden: set[str],
    excluded_map: Mapping[str, Any], recovered: set[str],
) -> bool:
    return _awsrc._recover_advisory_shortage_roles_impl(
        state, rec_adv, base_forbidden, excluded_map, recovered,
        hooks=_wave_hooks())


def _recover_shortage_roles(state: dict[str, Any], recovered: set[str],
                            excluded_map: Mapping[str, Any]) -> bool:
    return _awsrc._recover_shortage_roles_impl(
        state, recovered, excluded_map, hooks=_wave_hooks())


def _verify_shortage_lock_stability(state: dict[str, Any]) -> bool:
    return _awsrc._verify_shortage_lock_stability_impl(
        state, hooks=_wave_hooks())


def _dispatch_shortage_round(
    executor: ContextPropagatingPool, wp_id: str, state: dict[str, Any],
    busy: set[str], limits: dict[str, Any], max_parallel: int,
    active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str], active_pools: dict[str, int],
    isolated_profiles: set[str], pool_ids: set[str],
    external_in_flight: int,
) -> bool:
    return _awsd._dispatch_shortage_round_impl(
        executor, wp_id, state, busy, limits, max_parallel, active_futures,
        active_profiles, active_pools, isolated_profiles, pool_ids,
        external_in_flight, hooks=_wave_hooks())


def _finalize_shortage_wp(
    wp_id: str, state: dict[str, Any], wp_seats: Mapping[str, Mapping[str, Any]],
    shortage_decisions_out: dict[str, dict[str, Any]],
) -> bool:
    return _awsd._finalize_shortage_wp_impl(
        wp_id, state, wp_seats, shortage_decisions_out)


def _plan_advisory_picks(
    state: dict[str, Any], busy: set[str], limits: Mapping[str, Any],
    active_pools: Mapping[str, int], isolated_profiles: set[str],
) -> list[tuple[str, str, str, str | None, Mapping[str, Any]]]:
    return _awdl._plan_advisory_picks_impl(
        state, busy, limits, active_pools, isolated_profiles,
        hooks=_wave_hooks())


def _submit_audit_picks(
    executor: ContextPropagatingPool, wp_id: str, state: dict[str, Any],
    picks: list[tuple[str, str, str, str | None, Mapping[str, Any]]],
    max_parallel: int, active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str], active_pools: dict[str, int],
    pool_ids: set[str], external_in_flight: int,
    limits: dict[str, Any] | None = None, *, is_advisory: bool = False,
) -> bool:
    return _awsex._submit_audit_picks_impl(
        executor, wp_id, state, picks, max_parallel, active_futures,
        active_profiles, active_pools, pool_ids, external_in_flight, limits,
        is_advisory=is_advisory, hooks=_wave_hooks())


def _dispatch_package_round(
    executor: ContextPropagatingPool, wp_id: str, state: dict[str, Any],
    busy: set[str], limits: dict[str, Any], max_parallel: int,
    active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str], active_pools: dict[str, int],
    isolated_profiles: set[str], pool_ids: set[str],
    external_in_flight: int,
) -> bool:
    return _awdl._dispatch_package_round_impl(
        executor, wp_id, state, busy, limits, max_parallel, active_futures,
        active_profiles, active_pools, isolated_profiles, pool_ids,
        external_in_flight, hooks=_wave_hooks())


def _handle_completed_futures(
    done: Any, active_futures: dict[Any, tuple[str, str, str, str]],
    active_profiles: set[str], active_pools: dict[str, int],
    isolated_profiles: set[str], seats_out: dict[str, dict[str, dict[str, str]]],
    pending: dict[str, dict[str, Any]],
    advisory_warnings: dict[str, list[dict[str, Any]]],
) -> None:
    _awdl._handle_completed_futures_impl(
        done, active_futures, active_profiles, active_pools, isolated_profiles,
        seats_out, pending, advisory_warnings, hooks=_wave_hooks())


def _finalize_wave_results(
    pending: Mapping[str, dict[str, Any]],
    seats_out: dict[str, dict[str, dict[str, Any]]],
    advisory_warnings: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    return _awsd._finalize_wave_results_impl(
        pending, seats_out, advisory_warnings, hooks=_wave_hooks())


def _run_locked_audit_wave(
    orchestrator: Any,
    pending: dict[str, dict[str, Any]],
    pool_ids: set[str],
) -> dict[str, Any]:
    """Execute the whole preflighted wave while the orchestrator wave lock is held."""
    lock = threading.Lock()
    seats_out: dict[str, dict[str, dict[str, Any]]] = {wp_id: {} for wp_id in pending}
    for wp_id, state in pending.items():
        state['_seats_out_ref'] = seats_out[wp_id]
    advisory_warnings: dict[str, list[dict[str, Any]]] = {}
    active_profiles: set[str] = set()
    active_pools: dict[str, int] = {}
    isolated_profiles: set[str] = set()
    max_parallel = max(1, int(orchestrator.claim_manager.global_max_parallel))
    active_futures: dict[Any, tuple[str, str, str, str]] = {}
    hooks = _wave_hooks()

    with ContextPropagatingPool(max_workers=max_parallel) as executor:
        while True:
            with lock:
                dispatched_any = False
                for wp_id, state in list(pending.items()):
                    if state.get('shortage_aborted'):
                        continue
                    if not state['remaining_roles'] and not state['remaining_advisory_roles']:
                        continue
                    in_flight_profiles = {entry[2] for entry in active_futures.values()}
                    busy, limits, external_in_flight = hooks.collect_occupancy(
                        orchestrator, active_profiles, active_pools, sorted(pool_ids),
                        in_flight_profiles,
                    )
                    if (external_in_flight + len(active_futures)) >= max_parallel:
                        continue
                    if _dispatch_package_round(
                        executor, wp_id, state, busy, limits, max_parallel,
                        active_futures, active_profiles, active_pools,
                        isolated_profiles, pool_ids, external_in_flight,
                    ):
                        dispatched_any = True
                if not active_futures:
                    if not dispatched_any:
                        break
                    continue
                futures_snapshot = list(active_futures.keys())
            done, _not_done = wait(futures_snapshot, return_when=FIRST_COMPLETED)
            with lock:
                _handle_completed_futures(
                    done, active_futures, active_profiles, active_pools,
                    isolated_profiles, seats_out, pending, advisory_warnings,
                )

    return _finalize_wave_results(pending, seats_out, advisory_warnings)


def run_audit_wave(
    orchestrator: Any,
    packages: Mapping[str, Mapping[str, Any]],
    wave_output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Schedule and execute read-only audit dispatches across packages without cross-package author taint."""
    # Instance-level read/write exclusion shared with the dispatch wave; busy raises ValueError('wave_busy').
    with wave_lock(orchestrator):
        pending, pool_ids = _preflight_audit_wave_packages(packages, wave_output_path)
        _materialize_advisory_task_files(pending)
        return _run_locked_audit_wave(orchestrator, pending, pool_ids)
