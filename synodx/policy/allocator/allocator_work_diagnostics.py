"""Layer 2 策略：工作包筛选原因诊断与免费优先熔断筛选纯计算。

源模块的池准备/档位下限/熔断回调通过显式注入，保证兼容薄包装的
``mock.patch`` 穿透；严格 L2 单向依赖，零回引源巨石。
"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket
from synodx.policy.config.model_selection_config_helper import RoleModelBindingAmbiguousError, filter_role_bound_options
from synodx.policy.routing.user_selection_policy import evaluate_free_trial_circuit, evaluate_pool_role_allowed, normalize_cascade_routing_policy, normalize_pool_usage_weights
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, _profile_id, _stripped_set, _tier, execution_rank
from synodx.policy.allocator.allocator_trait_stats import _candidate_trait_stats, _diag_family, _diag_key, _diag_model, _diag_pool, _diag_tier

_FILTER_REASON_ORDER = (
    "role_binding", "pool_role_disallowed", "concurrency_limit", "max_credit_multiplier",
    "tier_mismatch", "free_trial_circuit_open", "family_tainted", "quota_exhausted",
    "unavailable", "tool_access_incompatible", "audit_role_excluded",
)


def _is_work_row(row):
    return (row.get("permission_set_id") == "verified_isolated_worktree_write"
            and row.get("evidence_tier") == "verified_isolated_write")


def _work_row_permitted_roles(row, roles, failed_roles, bindings, universe,
                              pool_allowed_roles):
    permitted = []
    policy = {"pool_allowed_roles": pool_allowed_roles} if pool_allowed_roles else None
    for role in roles:
        if role in failed_roles:
            continue
        if policy and not evaluate_pool_role_allowed(
                row["backend_pool_id"], role, policy):
            continue
        if isinstance(bindings, Mapping) and role in bindings:
            try:
                bound = filter_role_bound_options(
                    role, [row], bindings, all_candidates=universe)
            except RoleModelBindingAmbiguousError:
                continue
            if not bound:
                continue
        permitted.append(role)
    return permitted


def _package_work_tier_mismatches(candidates, roles, min_rank, failed, call_kwargs,
                                  selected_rows=(), *, prepare_pool_fn=None,
                                  ensure_generation_ranks_fn=None,
                                  candidate_effective_min_rank_fn=None):
    failed_roles, failed_profiles = failed
    denied_models = _stripped_set(call_kwargs.get("denylisted_models"))
    denied_profiles = _stripped_set(call_kwargs.get("denylisted_profiles"))
    cost_balance_mode = call_kwargs.get("cost_balance_mode", "weighted_then_cost")
    pool = prepare_pool_fn(
        ensure_generation_ranks_fn(candidates),
        call_kwargs.get("now_ts", 1000),
        call_kwargs.get("max_credit_multiplier", 0.85),
        denied_models, denied_profiles,
        call_kwargs.get("pool_gate_policy"),
        family_keep_per_tier=None,
        cost_balance_mode=cost_balance_mode)
    weights = normalize_pool_usage_weights(call_kwargs.get("pool_usage_weights"))
    selected_profiles = {_profile_id(row) for row in selected_rows}
    selected_pairs = {(_diag_pool(row), _diag_model(row)) for row in selected_rows}
    pool_allowed_roles = call_kwargs.get("pool_allowed_roles")
    bindings = call_kwargs.get("role_model_bindings")
    universe = call_kwargs.get("catalog_candidates") or pool
    mismatched = []
    for row in pool:
        if not _is_work_row(row) or _profile_id(row) in failed_profiles:
            continue
        if (_profile_id(row) in selected_profiles
                or (_diag_pool(row), _diag_model(row)) in selected_pairs):
            continue
        if weights.get(row["backend_pool_id"], 1.0) == 0.0:
            continue
        permitted_roles = _work_row_permitted_roles(
            row, roles, failed_roles, bindings, universe, pool_allowed_roles)
        if not permitted_roles:
            continue
        effective_floor = candidate_effective_min_rank_fn(
            row, min_rank, call_kwargs.get("free_trial_min_rank"),
            cost_balance_mode)
        candidate_min_required = min(
            max(effective_floor, ROLE_RANK[role]) for role in permitted_roles)
        if execution_rank(_tier(row)) < candidate_min_required:
            mismatched.append(row)
    return mismatched


def _merge_work_reason_diag(diagnostics, rows, reason):
    filtered_out = diagnostics.get("filtered_out")
    if not isinstance(filtered_out, list):
        filtered_out = []
        diagnostics["filtered_out"] = filtered_out
    for row in rows:
        key = (_diag_pool(row), _diag_model(row), _diag_family(row))
        index = next(
            (pos for pos, item in enumerate(filtered_out)
             if isinstance(item, Mapping)
             and (item.get("pool") or _diag_pool(item),
                  item.get("model_id") or _diag_model(item),
                  item.get("family") or _diag_family(item)) == key),
            None)
        if index is not None:
            item = filtered_out[index]
            entry = item if isinstance(item, dict) else dict(item)
            if entry is not item:
                filtered_out[index] = entry
            reasons = set(entry.get("reasons") or ()) | {reason}
            entry["reasons"] = [
                item_reason for item_reason in _FILTER_REASON_ORDER
                if item_reason in reasons]
            if entry.get("tier") is None:
                entry["tier"] = _diag_tier(row)
        else:
            filtered_out.append({
                "pool": _diag_pool(row),
                "model_id": _diag_model(row),
                "family": _diag_family(row),
                "tier": _diag_tier(row),
                "reasons": [reason],
            })
    return diagnostics


def _merge_work_tier_mismatch_diag(diagnostics, mismatched):
    return _merge_work_reason_diag(diagnostics, mismatched, "tier_mismatch")


def _circuit_event(row, task_trait, circuit):
    return {
        "pool": _diag_pool(row),
        "model": _diag_model(row),
        "task_trait": task_trait,
        "state": circuit["state"],
        "sample_count": circuit.get("sample_count"),
        "pass_count": circuit.get("pass_count"),
        "pass_rate": circuit.get("pass_rate"),
        "reason": circuit.get("reason"),
    }


def _filter_work_combos(combos, call_kwargs, recent_records, project_id,
                        public_prior, *, evaluate_free_trial_circuit_fn=None):
    mode = call_kwargs.get("cost_balance_mode", "weighted_then_cost")
    trait = call_kwargs.get("task_trait")
    policy = normalize_cascade_routing_policy(
        call_kwargs.get("cascade_routing_policy"))
    active = (mode == "free_first_weighted"
              and isinstance(trait, str) and bool(trait.strip())
              and policy["circuit_breaker_enabled"] is True)
    if not active:
        return list(combos), [], []
    circuit_fn = evaluate_free_trial_circuit_fn or evaluate_free_trial_circuit
    kept, decisions, open_rows, events = [], {}, {}, []
    normalized_trait = trait.strip()
    for role, row in combos:
        if free_first_cost_bucket(row.get("credit_multiplier")) == 0:
            key = _diag_key(row)
            if key not in decisions:
                _p, _diag, samples = _candidate_trait_stats(
                    row, recent_records, project_id, public_prior,
                    task_trait=normalized_trait)
                circuit = circuit_fn(
                    samples, policy=policy, now_ts=call_kwargs.get("now_ts"),
                    current_fingerprint=row.get("executor_fingerprint"))
                decisions[key] = circuit
                if circuit["skip_free_trial"] is True:
                    open_rows[key] = row
                    events.append(_circuit_event(row, normalized_trait, circuit))
                elif circuit["state"] == "half_open":
                    events.append(_circuit_event(row, normalized_trait, circuit))
            if decisions[key]["skip_free_trial"] is True:
                continue
        kept.append((role, row))
    return kept, list(open_rows.values()), events


def _merge_work_circuit_diag(diagnostics, circuit_open_rows):
    return _merge_work_reason_diag(
        diagnostics, circuit_open_rows, "free_trial_circuit_open")


def _merge_work_diagnostics(diagnostics, mismatched, circuit_open_rows):
    open_keys = {_diag_key(row) for row in circuit_open_rows}
    tier_rows = [row for row in mismatched if _diag_key(row) not in open_keys]
    _merge_work_tier_mismatch_diag(diagnostics, tier_rows)
    if circuit_open_rows:
        _merge_work_circuit_diag(diagnostics, circuit_open_rows)
    return diagnostics
