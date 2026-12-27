"""Layer 2 ??????? PLAN ?????????????????"""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, filter_role_bound_options
from synodx.policy.allocator.allocator_catalog import _AllocatorHooks
from synodx.policy.allocator.allocator_pool_prep import _candidate_effective_min_rank, _diverse_allocation_kwargs
from synodx.policy.allocator.allocator_shortage_policy import AllocationHoldError, ROLE_RANK, _profile_id, _tier, execution_rank
from synodx.policy.allocator.allocator_trait_stats import _diag_model, _diag_pool, _plan_score, _prior_version, _public_coding_score, _routing, _routing_entry
from synodx.policy.allocator.allocator_work_diagnostics import _is_work_row


def _package_request(eligible_exec_roles, purpose, kwargs):
    if "exec_roles" in kwargs:
        raise AllocationHoldError("exec_roles_not_allowed_in_kwargs")
    if purpose not in ("work", "plan"):
        raise AllocationHoldError("unknown_purpose")
    if purpose == "plan":
        if eligible_exec_roles != ():
            raise AllocationHoldError("plan_requires_empty_exec_roles")
        return ()
    if not isinstance(eligible_exec_roles, tuple) or not eligible_exec_roles:
        raise AllocationHoldError("eligible_exec_roles_empty")
    roles = tuple(str(role).strip() for role in eligible_exec_roles)
    if any(role not in ROLE_RANK for role in roles) or len(set(roles)) != len(roles):
        raise AllocationHoldError("eligible_exec_roles_invalid")
    return roles


def _is_ask_row(row):
    return (row.get("permission_set_id") == "readonly_zero_shell_zero_write"
            and row.get("evidence_tier") == "verified_readonly_invocation")


def _dedupe_profile_modes(candidates, exec_profile=None):
    """Collapse dual-mode profile rows; reject repeated rows of the same mode."""
    grouped = {}
    for row in candidates:
        if not isinstance(row, Mapping):
            continue
        profile = str(row.get("profile_id") or "").strip()
        grouped.setdefault(profile or f"__row_{id(row)}", []).append(row)
    result = []
    for profile, rows in grouped.items():
        work = [row for row in rows if _is_work_row(row)]
        ask = [row for row in rows if _is_ask_row(row)]
        if len(work) > 1 or len(ask) > 1:
            raise AllocationHoldError("duplicate_profile_id")
        if work and ask:
            result.append(work[0] if profile == exec_profile else ask[0])
        elif work or ask:
            result.append((work or ask)[0])
        else:
            result.extend(rows)
    return result


def _failed_attempt_sets(failed_attempts):
    roles, profiles = set(), set()
    if failed_attempts is None:
        return roles, profiles
    if isinstance(failed_attempts, (str, bytes)):
        raise ValueError("failed_attempts_invalid")
    try:
        items = tuple(failed_attempts)
    except TypeError:
        raise ValueError("failed_attempts_invalid") from None
    for item in items:
        if (isinstance(item, (tuple, list)) and len(item) == 2
                and isinstance(item[0], str) and isinstance(item[1], str)):
            roles.add(item[0].strip())
            profiles.add(item[1].strip())
        else:
            raise ValueError("failed_attempts_invalid")
    return roles, profiles


def _exec_combinations(candidates, roles, min_rank, failed, bindings,
                       catalog_candidates=None, *, free_trial_min_rank=None,
                       cost_balance_mode="weighted_then_cost"):
    failed_roles, failed_profiles = failed
    combos, binding_ambiguous = [], False
    universe = [*(catalog_candidates or ()), *candidates]
    for role in roles:
        try:
            bound = filter_role_bound_options(
                role, list(candidates), bindings, all_candidates=universe)
        except RoleModelBindingAmbiguousError:
            binding_ambiguous = True
            continue
        for row in bound:
            if not isinstance(row, Mapping) or not _is_work_row(row):
                continue
            effective_floor = _candidate_effective_min_rank(
                row, min_rank, free_trial_min_rank, cost_balance_mode)
            required = max(effective_floor, ROLE_RANK[role])
            if execution_rank(_tier(row)) < required:
                continue
            profile = str(row.get("profile_id") or "").strip()
            if role in failed_roles or profile in failed_profiles:
                continue
            cost = row.get("credit_multiplier")
            if (isinstance(cost, bool) or not isinstance(cost, (int, float))
                    or not math.isfinite(cost)):
                continue
            combos.append((role, row))
    return combos, binding_ambiguous


def _plan_combinations(candidates, failed_profiles):
    rows = []
    for row in candidates:
        if not isinstance(row, Mapping) or not _is_ask_row(row):
            continue
        if AUDIT_RANK.get(_tier(row), 0) < 3:
            continue
        profile = str(row.get("profile_id") or "").strip()
        cost = row.get("credit_multiplier")
        if (profile in failed_profiles or isinstance(cost, bool)
                or not isinstance(cost, (int, float)) or not math.isfinite(cost)):
            continue
        rows.append(row)
    return rows


def _drop_failed_profiles(rows, failed_profiles):
    """Remove every row whose profile failed in this dispatch."""
    if not failed_profiles:
        return list(rows)
    return [row for row in rows
            if not isinstance(row, Mapping)
            or str(row.get("profile_id") or "").strip() not in failed_profiles]


def _combo_candidates(candidates, profile, failed_profiles=frozenset()):
    """Keep the chosen work row plus audit rows; drop other exec-only rows."""
    deduped = _dedupe_profile_modes(candidates, exec_profile=profile)
    deduped = _drop_failed_profiles(deduped, failed_profiles)
    return [row for row in deduped
            if _is_ask_row(row) or _profile_id(row) == profile]


def _plan_candidate_rows(candidates, profile, failed_profiles=frozenset()):
    """Keep only the chosen read-only flagship row for full downstream validation."""
    deduped = _dedupe_profile_modes(candidates)
    return [row for row in _drop_failed_profiles(deduped, failed_profiles)
            if _profile_id(row) == profile]


def _plan_execution_kwargs(call_kwargs):
    kwargs = _diverse_allocation_kwargs(call_kwargs)
    kwargs.update(exec_roles=(), audit_roles=("PLAN",))
    floors = dict(kwargs.get("audit_role_min_rank") or {})
    floors["PLAN"] = 3
    kwargs["audit_role_min_rank"] = floors
    return kwargs


def _qualified_plan_rows_impl(rows, candidates, failed_profiles, kwargs, *,
                              hooks: _AllocatorHooks):
    qualified, failures = [], {}
    for index, row in enumerate(rows):
        profile = _profile_id(row)
        try:
            result = hooks.allocate_diverse_topology(
                _plan_candidate_rows(candidates, profile, failed_profiles), **kwargs)
        except AllocationHoldError as error:
            failures[index] = error.code
            continue
        selected = result["audit_assignments"].get("PLAN")
        if selected is None or _profile_id(selected) != profile:
            failures[index] = "plan_profile_mismatch"
            continue
        qualified.append((row, result))
    return qualified, failures


def _plan_routing_entries(rows, qualified, failures, best_row):
    qualified_rows = {id(row) for row, _result in qualified}
    entries = []
    for index, row in enumerate(rows):
        if row is best_row:
            reason = "selected"
        elif id(row) in qualified_rows:
            reason = "candidate"
        else:
            reason = failures.get(index, "ineligible")
        entries.append(_routing_entry("PLAN", row, reason))
    return entries


def _allocate_plan_impl(candidates, failed_profiles, public_prior, call_kwargs, *,
                        hooks: _AllocatorHooks):
    rows = _plan_combinations(candidates, failed_profiles)
    if not rows:
        raise AllocationHoldError("flagship_readonly_pool_starved")
    kwargs = _plan_execution_kwargs(call_kwargs)
    qualified, failures = _qualified_plan_rows_impl(
        rows, candidates, failed_profiles, kwargs, hooks=hooks)
    if not qualified:
        raise AllocationHoldError("flagship_readonly_pool_starved")
    comparable = all(
        _public_coding_score(public_prior, _diag_model(row), _diag_pool(row)) is not None
        for row, _result in qualified)
    order = sorted(qualified, key=lambda item: (
        *(-value for value in _plan_score(item[0], public_prior, comparable)),
        _profile_id(item[0])))
    best_row, best_result = order[0]
    entries = _plan_routing_entries(rows, qualified, failures, best_row)
    best_result["package_routing"] = _routing(
        "plan", (), "PLAN", entries, _prior_version(public_prior), 0)
    return best_result
