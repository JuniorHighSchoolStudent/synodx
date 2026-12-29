"""Normalize discovered capabilities and jointly balance independent seats."""

from collections.abc import Mapping, Sequence

from synodx.policy.allocator.capability_evidence_prune import prune_by_family
from synodx.runtime.evidence.capability_evidence_tiers import ALLOWED_DEGRADED_AUDIT_TIERS, ALL_TIERS, AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, EXEC_RANK, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.policy.routing.cost_quota_policy import VALID_COST_BALANCE_MODES, free_first_cost_bucket, resolve_public_prior_entry
from synodx.policy.config.model_family_generation import annotate_family_generations
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, _model_id, _pool_id, binding_explicitly_targets_pool, filter_role_bound_options, preferred_model_bonus
from synodx.policy.routing.pool_gate_policy import PoolGatePolicyError, evaluate_pool_gate, normalize_pool_gate_policy
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.policy.routing.user_selection_policy import ADVISORY_ROLE_RE, UNKNOWN_FAMILY_SENTINELS, decay_pool_deficits, evaluate_free_trial_circuit, evaluate_pool_role_allowed, normalize_cascade_routing_policy, normalize_family_tokens, normalize_pool_usage_weights, normalize_prior_pool_usage, pool_pressure_metrics, resolve_effective_family
from synodx.policy.allocator import allocator_shortage_policy as _shortage
from synodx.policy.allocator import allocator_trait_stats as _trait_stats
from synodx.policy.allocator import allocator_work_diagnostics as _work_diag
from synodx.policy.allocator.allocator_shortage_policy import ADVISORY_ROLE_PREFIX, EXECUTION_RANK, P1_OBJECTIVE_DEFAULTS, ROLE_RANK, VALID_QUORUM_SHORTAGE_STRATEGIES, AllocationHoldError, _ALLOWED_DEGRADED_TIERS, _CAPABILITY_CANDIDATE_FIELDS, _P1_OBJECTIVE_KEYS, _advisory_summary_rows, _build_shortage_result, _capability_snapshot_context, _configured_quorum_pair, _decision_id, _digest_capability_kwargs, _has_capability_context, _qualified_s1_families, _shortage_effective_quorum, _shortage_effective_tainted, _shortage_forward_kwargs, _stripped_set, _validate_degraded_fallback_tiers, _validate_shortage_preconditions, _tier, _profile_id, execution_rank
from synodx.policy.allocator.allocator_trait_stats import _PACKAGE_CANCELLED_CODES, _PACKAGE_CANCELLED_STATES, _PACKAGE_NON_EXECUTED_STATES, _SAMPLE_SCOPE_MERGED_EXEC_ROLES, _candidate_trait_stats, _combo_selection, _diag_family, _diag_key, _diag_model, _diag_pool, _diag_tier, _is_recent_execution_record, _ordered_recent_samples, _package_prior_audit, _package_weights, _plan_score, _prior_version, _public_coding_fallback_reason, _public_coding_score, _record_effective_ok, _record_fingerprint, _record_role, _record_task_trait, _record_timestamp, _record_verification, _recent_success_rate, _recent_success_stats, _routing, _routing_entry, _work_score
from synodx.policy.allocator.allocator_work_diagnostics import _FILTER_REASON_ORDER, _circuit_event, _filter_work_combos, _is_work_row, _merge_work_circuit_diag, _merge_work_diagnostics, _merge_work_reason_diag, _merge_work_tier_mismatch_diag, _package_work_tier_mismatches, _work_row_permitted_roles

TIERS = ALL_TIERS

from synodx.policy.allocator import allocator_catalog as _catalog, allocator_search as _search_mod, allocator_topology_band as _band, allocator_pool_prep as _pool_prep, allocator_advisory_select as _advisory, allocator_selection_diag as _diag, allocator_p1_scoring as _p1s, allocator_p1_select as _p1sel, allocator_shortage_resolve as _shortage_resolve, allocator_diverse_prep as _diverse, allocator_package_plans as _plans, allocator_package_work as _work

from synodx.policy.allocator.allocator_catalog import _AllocatorHooks, TIERS, _DEGRADED_REVIEW_TIERS, _P1_CAP_EPS, HANDSHAKE_EVIDENCE, _valid_string, _required_string, _catalog_universe, _pool_of, _normalize_entry, normalize_discovered_catalog, _eligible, _canonical, is_audit_candidate_eligible, _eligibility_kwargs, _role_audit_requirement, _capability_kwargs, _execution_options, _pressure_usage, _audit_rec_bonus, _p1_number, _p1_formal_cost, _p1_inherited_formal_cost, _required_advisory
from synodx.policy.allocator.allocator_search import _ranking, _extend_state, _group_rep_key, _group_signature, _pick_best_ranked, _search
from synodx.policy.allocator.allocator_topology_band import _standby_key, _standby_rep_key, _audit_standbys, _allocation_result, _pool_limits, _family_set, _band_options, _select_banded, _enforce_hold_diagnosis, _select_topology
from synodx.policy.allocator.allocator_pool_prep import _require_audit_coverage, _apply_binding, _apply_bindings, _validate_allocation_request, _weighted_caps, _ensure_generation_ranks, _candidate_capability_signature, _prune_pool_by_family_and_capability, _prepare_pool, _DIVERSE_UNSUPPORTED_PACKAGE_KEYS, _diverse_allocation_kwargs, _candidate_effective_min_rank
from synodx.policy.allocator.allocator_advisory_select import _advisory_rank_key, _advisory_cap_filter, _is_readonly_s1, _advisory_same_origin_bucket, _advisory_role_options, _advisory_auto_call_allowed, select_advisory_seats
from synodx.policy.allocator.allocator_selection_diag import _initial_filter_reasons, _diag_reasons_by_key, _record_pool_stage, _is_exec_like, _is_audit_like, _audit_requirement, _acl_group, _record_binding_reasons, _record_exec_role_reasons, _record_audit_role_reasons, _record_advisory_role_reasons, _role_filter_reasons, _record_concurrency_reasons, _exec_ranking_rows, _finalize_selection_diagnostics
from synodx.policy.allocator.allocator_p1_scoring import _validate_diverse_request, _p1_params, _p1_unified_active, _topology_sig, _exec_le_audit, _feasible_topologies, _advisory_cap_ok
from synodx.policy.allocator.allocator_p1_select import _p1_band, _p1_competing_sets, _p1_rank_score, _p1_band_payload, _attach_p1_diagnostics
from synodx.policy.allocator.allocator_shortage_resolve import _pick_degraded_review, _apply_degraded_review_seats, _shortage_degraded_fill, _SHORTAGE_FORWARD_KEYS
from synodx.policy.allocator.allocator_diverse_prep import _diverse_capability_diagnostics
from synodx.policy.allocator.allocator_package_plans import _package_request, _is_ask_row, _dedupe_profile_modes, _failed_attempt_sets, _exec_combinations, _plan_combinations, _drop_failed_profiles, _combo_candidates, _plan_candidate_rows, _plan_execution_kwargs, _plan_routing_entries
from synodx.policy.allocator.allocator_package_work import _p1_band_pool_shares, _p1_package_role_score

def _allocator_hooks() -> _AllocatorHooks:
    return _AllocatorHooks(
        candidate_trait_stats=globals()["_candidate_trait_stats"],
        allocate_diverse_topology=globals()["allocate_diverse_topology"],
        evaluate_free_trial_circuit=globals()["evaluate_free_trial_circuit"],
        select_advisory_seats=globals()["select_advisory_seats"],
        is_audit=globals()["_is_audit"],
        capability_snapshot_context=globals()["_capability_snapshot_context"],
        build_shortage_result=globals()["_build_shortage_result"],
        shortage_effective_tainted=globals()["_shortage_effective_tainted"],
        qualified_s1_families=globals()["_qualified_s1_families"],
        work_score=globals()["_work_score"],
        package_work_tier_mismatches=globals()["_package_work_tier_mismatches"],
        filter_work_combos=globals()["_filter_work_combos"],
    )

def _audit_options(pool, audit_roles, floors, tainted, *, audit_role_requirements = None,
    required_tool_access = 'any', require_sensitive_read_isolation = False, audit_purpose = None):
    return _pool_prep._audit_options_impl(**locals(), hooks=_allocator_hooks())

def _bound_seat_options(pool, exec_roles, audit_roles, floors, tainted, bindings, universe = None,
    pool_allowed_roles = None, *, audit_role_requirements = None, required_tool_access = 'any',
    require_sensitive_read_isolation = False, audit_purpose = None):
    return _pool_prep._bound_seat_options_impl(**locals(), hooks=_allocator_hooks())

def _shortage_advisory_assignments(candidates, audit_map, advisory_seat_count, effective_tainted,
    formal_families, forward, formal_expected_cost = None, diagnostics = None,
    exec_profiles = frozenset()):
    return _advisory._shortage_advisory_assignments_impl(**locals(), hooks=_allocator_hooks())

def _attach_advisory_assignments(result, candidates, *, advisory_seats_enabled,
    advisory_seat_count, forward_kwargs):
    return _advisory._attach_advisory_assignments_impl(**locals(), hooks=_allocator_hooks())

def _topology_row(selected, exec_count, advisory, cap_ratio, p_exec, formal_cost = None):
    return _p1s._topology_row_impl(**locals())

def _p1_exec_probability(selected, exec_count, fwd):
    return _p1s._p1_exec_probability_impl(**locals(), hooks=_allocator_hooks())

def _p1_topology_advisory(candidates, selected, tainted, formal_families, fwd, formal_cost):
    return _p1s._p1_topology_advisory_impl(**locals(), hooks=_allocator_hooks())

def _p1_topology_rows(topologies, candidates, exec_count, tainted, formal_families, fwd, params):
    return _p1s._p1_topology_rows_impl(**locals(), hooks=_allocator_hooks())

def _p1_single_topology_diagnostics(result, params):
    return _p1sel._p1_single_topology_diagnostics_impl(**locals(), hooks=_allocator_hooks())

def _select_p1_topology(options, seat_roles, exec_count, candidates, tainted, formal_families,
    cap_kwargs, max_per_backend_pool, pool_caps, enforce_exec_le_audit, wave_scoped_concurrency,
    low_pools, fwd):
    return _p1sel._select_p1_topology_impl(**locals(), hooks=_allocator_hooks())

def _shortage_base_allocation(candidates, *, exec_roles, reduced_roles, s1_floors, kwargs,
    advisory_count = 0, degraded_roles = (), degraded_tiers = ()):
    return _shortage_resolve._shortage_base_allocation_impl(**locals(), hooks=_allocator_hooks())

def resolve_quorum_shortage_allocation(candidates: list[dict], *, exec_roles: tuple[str, ...] = (),
    audit_roles: tuple[str, ...] = ('REVIEW-1', 'REVIEW-2', 'SUP-1'),
    strategy: str = 'strict_hold', quorum_shortage_min_reviewers: int = 1,
    quorum_shortage_min_supervisors: int = 1,
    degraded_audit_fallback_tiers: tuple[str, ...] | list[str] = ('tier_s2',),
    advisory_seats_enabled: bool = False, advisory_seat_count: int = 0, shortage_advisory_allowed: bool | None = None,
    audit_role_requirements: Mapping[str, Mapping] | None = None,
    required_tool_access: str = 'any', advisory_required_tool_access: str = 'any',
    require_sensitive_read_isolation: bool = False, audit_purpose: str | None = None,
    formal_audit_families: frozenset[str] | set[str] | None = None,
    cost_tolerance_ratio: float = 0.05, cost_tolerance_abs: float = 0.0,
    advisory_paid_cost_cap_ratio: float = 0.2, deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0, prior_exec_deficits: Mapping | None = None,
    prior_audit_deficits: Mapping | None = None, explicit_cost_balance_mode: bool = False, **kwargs):
    _params = dict(locals()); _extra = _params.pop("kwargs")
    return _shortage_resolve.resolve_quorum_shortage_allocation_impl(
        **_params, **_extra, hooks=_allocator_hooks())

def _try_quorum_shortage_fallback(candidates, *, exec_roles, audit_roles, strategy,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors, degraded_audit_fallback_tiers,
    advisory_seats_enabled, advisory_seat_count, forward_kwargs, shortage_advisory_allowed=None):
    return _shortage_resolve._try_quorum_shortage_fallback_impl(
        **locals(), hooks=_allocator_hooks())

def _handle_allocation_hold(error, candidates, pool, exec_roles, audit_roles, audit_role_min_rank,
    tainted, role_model_bindings, max_per_backend_pool, pool_caps, wave_scoped_concurrency,
    low_pools, reasons_by_key, pool_allowed_roles, cost_balance_mode, universe, *, strategy,
    quorum_shortage_min_reviewers, quorum_shortage_min_supervisors, degraded_audit_fallback_tiers,
    advisory_seats_enabled, advisory_seat_count, fwd, shortage_advisory_allowed=None):
    return _shortage_resolve._handle_allocation_hold_impl(**locals(), hooks=_allocator_hooks())

def _diverse_select_topology(pool, options, exec_roles, audit_roles, audit_role_min_rank, tainted,
    role_model_bindings, universe, pool_allowed_roles, cap_kwargs, max_per_backend_pool, pool_caps,
    prefer_higher_capability, enforce_exec_le_audit, wave_scoped_concurrency,
    credit_weighted_pressure, weights, prior, prior_audit, low_pools, cost_balance_mode, fwd,
    candidates, formal_families):
    return _diverse._diverse_select_topology_impl(**locals(), hooks=_allocator_hooks())

def _diverse_build_result(selected, advisory_rows, unified, candidates, pool, fwd, cap_kwargs,
    exec_roles, audit_roles, tainted, audit_pool, prefer_higher_capability, weights, prior,
    credit_weighted_pressure, prior_audit, cost_balance_mode, audit_role_min_rank,
    role_model_bindings, max_per_backend_pool, pool_caps, wave_scoped_concurrency, low_pools,
    reasons_by_key, pool_allowed_roles, universe, advisory_seats_enabled, advisory_seat_count):
    return _diverse._diverse_build_result_impl(**locals(), hooks=_allocator_hooks())

def _diverse_prepare(candidates, *, now_ts, max_credit_multiplier, denylisted_models,
    denylisted_profiles, prior_tainted_families, max_per_backend_pool, pool_concurrency_limits,
    pool_usage_weights, prior_pool_usage, prior_audit_usage, pool_gate_policy,
    family_keep_per_tier, quota_low_pools, cost_balance_mode, role_model_bindings,
    pool_allowed_roles, catalog_candidates):
    return _diverse._diverse_prepare_impl(**locals())

def _diverse_prepare_from_forward(candidates, fwd):
    return _diverse._diverse_prepare_from_forward_impl(candidates=candidates, fwd=fwd)

def _degraded_seat_options(pool, roles, tiers, tainted, ctx, fwd):
    return _diverse._degraded_seat_options_impl(**locals())

def _capable_audit_pool(pool, tainted, audit_roles, cap_kwargs):
    return _diverse._capable_audit_pool_impl(**locals(), hooks=_allocator_hooks())

def _qualified_plan_rows(rows, candidates, failed_profiles, kwargs):
    return _plans._qualified_plan_rows_impl(**locals(), hooks=_allocator_hooks())

def _allocate_plan(candidates, failed_profiles, public_prior, call_kwargs):
    return _plans._allocate_plan_impl(**locals(), hooks=_allocator_hooks())

def _p1_work_pool_for_role(candidates, role, failed, min_rank, call_kwargs, recent_records,
    public_prior, project_id):
    return _work._p1_work_pool_for_role_impl(**locals(), hooks=_allocator_hooks())

def _p1_package_candidate_row(result, role, recent_records, public_prior, project_id, call_kwargs,
    params):
    return _work._p1_package_candidate_row_impl(**locals(), hooks=_allocator_hooks())

def _p1_allocate_work(candidates, roles, min_rank, failed, recent_records, public_prior,
    project_id, call_kwargs):
    return _work._p1_allocate_work_impl(**locals(), hooks=_allocator_hooks())

def _p1_shortage_fallback(candidates, combos, failed, call_kwargs, recent_records, public_prior,
    project_id, params):
    return _work._p1_shortage_fallback_impl(**locals(), hooks=_allocator_hooks())

def _finalize_p1_package_result(candidates, best, best_role, best_pool, combos, circuit_open,
    failed, roles, min_rank, call_kwargs, recent_records, public_prior, project_id):
    return _work._finalize_p1_package_result_impl(**locals(), hooks=_allocator_hooks())

def _allocate_work(candidates, roles, min_rank, failed, recent_records, public_prior, project_id,
    call_kwargs):
    return _work._allocate_work_impl(**locals(), hooks=_allocator_hooks())

def allocate_diverse_topology(candidates: list[dict], *,
    exec_roles: tuple[str, ...] = ('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
    audit_roles: tuple[str, ...] = ('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'), now_ts: int = 1000,
    max_credit_multiplier: float = 0.85, denylisted_models: frozenset[str] = frozenset(),
    denylisted_profiles: frozenset[str] = frozenset(),
    prior_tainted_families: frozenset[str] = frozenset(), max_per_backend_pool: int | None = None,
    pool_concurrency_limits: Mapping[str, int] | None = None,
    audit_role_min_rank: Mapping[str, int] | None = None, prefer_higher_capability: bool = True,
    pool_usage_weights: Mapping[str, float] | None = None,
    prior_pool_usage: Mapping[str, int] | None = None, pool_gate_policy: Mapping | None = None,
    role_model_bindings: Mapping[str, str] | None = None, family_keep_per_tier: int | None = None,
    enforce_exec_le_audit: bool = False, wave_scoped_concurrency: bool = False,
    credit_weighted_pressure: bool = False, prior_audit_usage: Mapping[str, int] | None = None,
    catalog_candidates: list[dict] | None = None,
    quota_low_pools: set[str] | frozenset[str] = frozenset(),
    cost_balance_mode: str = 'weighted_then_cost',
    pool_allowed_roles: Mapping[str, Sequence[str]] | None = None,
    audit_quorum_shortage_strategy: str = 'strict_hold', quorum_shortage_min_reviewers: int = 1,
    quorum_shortage_min_supervisors: int = 1,
    degraded_audit_fallback_tiers: tuple[str, ...] | list[str] = ('tier_s2',),
    advisory_seats_enabled: bool = False, advisory_seat_count: int = 0, shortage_advisory_allowed: bool | None = None,
    audit_role_requirements: Mapping[str, Mapping] | None = None,
    required_tool_access: str = 'any', advisory_required_tool_access: str = 'any',
    require_sensitive_read_isolation: bool = False, audit_purpose: str | None = None,
    formal_audit_families: frozenset[str] | set[str] | None = None,
    cost_tolerance_ratio: float = 0.05, cost_tolerance_abs: float = 0.0,
    advisory_paid_cost_cap_ratio: float = 0.2, deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0, prior_exec_deficits: Mapping | None = None,
    prior_audit_deficits: Mapping | None = None, explicit_cost_balance_mode: bool = False,
    recent_records = None, public_prior = None, project_id = None, task_trait: str | None = None,
    inherited_exec_cost: float | None = None, formal_expected_cost: float | None = None,
    advisory_budget_remaining: float | None = None, require_advisory: bool | None = None,
    online_calibration_policy: Mapping | None = None,
    _degraded_roles = (), _degraded_tiers = ()):
    return _diverse.allocate_diverse_topology_impl(**locals(), hooks=_allocator_hooks())

def allocate_package_topology(candidates: list[dict], *, eligible_exec_roles,
    min_exec_rank: int = 1, purpose: str = 'work', recent_records = (), public_prior = None,
    project_id = None, failed_attempts = (), audit_quorum_shortage_strategy: str = 'strict_hold',
    quorum_shortage_min_reviewers: int = 1, quorum_shortage_min_supervisors: int = 1,
    degraded_audit_fallback_tiers: tuple[str, ...] | list[str] = ('tier_s2',),
    advisory_seats_enabled: bool = False, advisory_seat_count: int = 0, shortage_advisory_allowed: bool | None = None,
    free_trial_min_rank: int | None = None, task_trait: str | None = None,
    cascade_routing_policy: Mapping | None = None,
    audit_role_requirements: Mapping[str, Mapping] | None = None,
    required_tool_access: str = 'any', advisory_required_tool_access: str = 'any',
    require_sensitive_read_isolation: bool = False, audit_purpose: str | None = None,
    formal_audit_families: frozenset[str] | set[str] | None = None,
    cost_tolerance_ratio: float = 0.05, cost_tolerance_abs: float = 0.0,
    advisory_paid_cost_cap_ratio: float = 0.2, deficit_decay_half_life_sec: float = 86400.0,
    deficit_clamp_max: float = 2.0, prior_exec_deficits: Mapping | None = None,
    prior_audit_deficits: Mapping | None = None, explicit_cost_balance_mode: bool = False, **kwargs):
    _params = dict(locals()); _extra = _params.pop("kwargs")
    return _work.allocate_package_topology_impl(**_params, **_extra, hooks=_allocator_hooks())

# 兼容薄包装：调用期动态注入源模块回调，保持 mock.patch 穿透与行为等价。
def _is_audit(candidate, prior_tainted_families, req=2, *, requirement=None,
              required_tool_access="any", require_sensitive_read_isolation=False,
              audit_purpose=None):
    return _shortage._is_audit(
        candidate, prior_tainted_families, req, requirement=requirement,
        required_tool_access=required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, eligibility_kwargs_fn=_eligibility_kwargs,
        is_audit_candidate_eligible_fn=is_audit_candidate_eligible)

def _capability_snapshot_context(pool, *, audit_role_requirements=None,
                                 required_tool_access="any", advisory_required_tool_access="any",
                                 require_sensitive_read_isolation=False, audit_purpose=None,
                                 audit_roles=(), advisory_seat_count=0):
    return _shortage._capability_snapshot_context(
        pool, audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, audit_roles=audit_roles,
        advisory_seat_count=advisory_seat_count,
        role_audit_requirement_fn=_role_audit_requirement)

def _normalized_role_requirements(audit_role_requirements, audit_roles,
                                  advisory_seat_count, required_tool_access,
                                  advisory_required_tool_access,
                                  require_sensitive_read_isolation, audit_purpose,
                                  *, role_audit_requirement_fn=None) -> dict:
    return _shortage._normalized_role_requirements(
        audit_role_requirements, audit_roles, advisory_seat_count,
        required_tool_access, advisory_required_tool_access,
        require_sensitive_read_isolation, audit_purpose,
        role_audit_requirement_fn=role_audit_requirement_fn or _role_audit_requirement)

def _snapshot_digest(pool, tainted, *, audit_role_requirements=None,
                     required_tool_access="any", advisory_required_tool_access="any",
                     require_sensitive_read_isolation=False, audit_purpose=None,
                     audit_roles=(), advisory_seat_count=0,
                     role_audit_requirement_fn=None) -> str:
    return _shortage._snapshot_digest(
        pool, tainted, audit_role_requirements=audit_role_requirements,
        required_tool_access=required_tool_access,
        advisory_required_tool_access=advisory_required_tool_access,
        require_sensitive_read_isolation=require_sensitive_read_isolation,
        audit_purpose=audit_purpose, audit_roles=audit_roles,
        advisory_seat_count=advisory_seat_count,
        role_audit_requirement_fn=role_audit_requirement_fn or _role_audit_requirement)

def _build_shortage_result(
    base_result, audit_map, advisory, pool, effective_tainted, *,
    strategy, conf_quorum, eff_quorum, floor_quorum, fallback_tiers,
    qualified_s1, degraded_flag, degraded_seats, capability_context=None,
):
    return _shortage._build_shortage_result(
        base_result, audit_map, advisory, pool, effective_tainted,
        strategy=strategy, conf_quorum=conf_quorum, eff_quorum=eff_quorum,
        floor_quorum=floor_quorum, fallback_tiers=fallback_tiers,
        qualified_s1=qualified_s1, degraded_flag=degraded_flag,
        degraded_seats=degraded_seats, capability_context=capability_context,
        role_audit_requirement_fn=_role_audit_requirement)

def _shortage_effective_tainted(candidates, exec_roles, rev_roles, sup_roles, forward):
    return _shortage._shortage_effective_tainted(
        candidates, exec_roles, rev_roles, sup_roles, forward,
        shortage_base_allocation_fn=_shortage_base_allocation)

def _qualified_s1_families(pool, effective_tainted, audit_roles, weights, params):
    return _shortage._qualified_s1_families(
        pool, effective_tainted, audit_roles, weights, params,
        role_audit_requirement_fn=_role_audit_requirement,
        eligibility_kwargs_fn=_eligibility_kwargs,
        is_audit_candidate_eligible_fn=is_audit_candidate_eligible)

def _work_score(result, role, row, kwargs, recent_records, project_id, public_prior):
    return _trait_stats._work_score(
        result, role, row, kwargs, recent_records, project_id, public_prior,
        pressure_usage_fn=_pressure_usage, ranking_fn=_ranking)

def _package_work_tier_mismatches(candidates, roles, min_rank, failed, call_kwargs,
                                  selected_rows=()):
    return _work_diag._package_work_tier_mismatches(
        candidates, roles, min_rank, failed, call_kwargs, selected_rows=selected_rows,
        prepare_pool_fn=_prepare_pool, ensure_generation_ranks_fn=_ensure_generation_ranks,
        candidate_effective_min_rank_fn=_candidate_effective_min_rank)

def _filter_work_combos(combos, call_kwargs, recent_records, project_id,
                        public_prior):
    return _work_diag._filter_work_combos(
        combos, call_kwargs, recent_records, project_id, public_prior,
        evaluate_free_trial_circuit_fn=evaluate_free_trial_circuit)
