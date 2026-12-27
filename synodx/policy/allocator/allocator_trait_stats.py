"""Layer 2 策略：诊断维度、近期执行样本质量统计与工作包评分纯计算。

源模块的压力用量与排序函数通过显式回调注入，保持严格 L2 单向依赖。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping

from synodx.policy.routing.cost_quota_policy import free_first_cost_bucket, resolve_public_prior_entry
from synodx.policy.routing.user_selection_policy import normalize_pool_usage_weights, normalize_prior_pool_usage, pool_pressure_metrics
from synodx.policy.allocator.allocator_shortage_policy import ROLE_RANK, _profile_id, _stripped_set, _tier, execution_rank

_PACKAGE_CANCELLED_STATES = frozenset({"cancelled", "canceled"})
_PACKAGE_CANCELLED_CODES = frozenset({"cancelled", "canceled", "turn_cancel_requested"})
_PACKAGE_NON_EXECUTED_STATES = frozenset({
    "not_started", "not_executed", "unexecuted", "skipped", "queued", "pending",
    "planned", "held", "hold", "deferred", "suppressed",
})
_SAMPLE_SCOPE_MERGED_EXEC_ROLES = "merged_exec_roles"


def _diag_family(candidate):
    value = candidate.get("origin_family")
    if not isinstance(value, str) or not value.strip():
        value = candidate.get("declared_family")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _diag_pool(candidate):
    value = (candidate.get("backend_pool_id") or candidate.get("account_group_id")
             or candidate.get("runtime_id"))
    return value.strip() if isinstance(value, str) and value.strip() else None


def _diag_model(candidate):
    value = candidate.get("model_id") or candidate.get("exact_model_id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _diag_tier(candidate):
    return _tier(candidate)


def _diag_key(candidate):
    profile = candidate.get("profile_id")
    if isinstance(profile, str) and profile:
        return ("profile", profile)
    return ("pair", _diag_pool(candidate) or "", _diag_model(candidate) or "")


def _public_coding_score(public_prior, model, pool):
    entry = resolve_public_prior_entry(public_prior, model, pool=pool)
    scores = entry.get("benchmark_scores") if isinstance(entry, Mapping) else None
    value = scores.get("coding") if isinstance(scores, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return min(max(float(value), 0.0), 100.0) / 100.0


def _public_coding_fallback_reason(public_prior, model, pool):
    if not isinstance(public_prior, Mapping):
        return "public_prior_missing"
    entry = resolve_public_prior_entry(public_prior, model, pool=pool)
    if not isinstance(entry, Mapping):
        return "public_prior_entry_missing"
    scores = entry.get("benchmark_scores")
    value = scores.get("coding") if isinstance(scores, Mapping) else None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        return "public_coding_score_missing"
    return None


def _record_role(record):
    return str(record.get("role") or "").strip()


def _is_recent_execution_record(record, project_id, pool, model):
    if not isinstance(record, Mapping):
        return False
    if (str(record.get("project_id") or "").strip() != project_id
            or str(record.get("pool") or "").strip() != pool
            or str(record.get("model") or "").strip() != model):
        return False
    # Only legal execution roles contribute to the merged history window.
    # Unknown roles and audit/supervision seats (REVIEW-*, SUP*) stay excluded.
    if _record_role(record) not in ROLE_RANK:
        return False
    state = str(record.get("semantic_state") or "").strip().lower()
    status = str(record.get("status") or "").strip().lower()
    code = str(record.get("error_code") or "").strip().lower()
    if (str(record.get("audit_verdict") or "").strip()
            or record.get("cancelled") is True
            or state in _PACKAGE_CANCELLED_STATES
            or status in _PACKAGE_CANCELLED_STATES
            or code in _PACKAGE_CANCELLED_CODES
            or state in _PACKAGE_NON_EXECUTED_STATES
            or status in _PACKAGE_NON_EXECUTED_STATES
            or record.get("executed") is False
            or record.get("process_spawned") is False):
        return False
    return isinstance(record.get("ok"), bool)


def _record_timestamp(record):
    value = record.get("ts")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def _record_task_trait(record):
    value = record.get("task_trait") if isinstance(record, Mapping) else None
    if not isinstance(value, str) or not value.strip():
        decision = record.get("scheduling_decision") if isinstance(record, Mapping) else None
        value = decision.get("task_trait") if isinstance(decision, Mapping) else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _record_effective_ok(record):
    decision = record.get("scheduling_decision")
    sd = decision if isinstance(decision, Mapping) else {}
    if sd.get("invocation_ok") is False:
        return False
    if isinstance(record.get("verification_ok"), bool):
        return record["verification_ok"]
    if isinstance(sd.get("verification_ok"), bool):
        return sd["verification_ok"]
    return bool(record["ok"])


def _record_verification(record):
    value = record.get("verification_ok")
    if isinstance(value, bool):
        return value
    decision = record.get("scheduling_decision")
    if isinstance(decision, Mapping):
        value = decision.get("verification_ok")
        if isinstance(value, bool):
            return value
    return None


def _record_fingerprint(record):
    value = record.get("executor_fingerprint") if isinstance(record, Mapping) else None
    if value:
        return value
    decision = record.get("scheduling_decision") if isinstance(record, Mapping) else None
    if isinstance(decision, Mapping):
        return decision.get("executor_fingerprint")
    return None


def _ordered_recent_samples(recent_records, project_id, pool, model, *,
                            task_trait=None):
    if not isinstance(project_id, str) or not project_id.strip():
        return []
    pid = project_id.strip()
    wanted_trait = (task_trait.strip()
                    if isinstance(task_trait, str) and task_trait.strip() else None)
    valid = [(record, index) for index, record in enumerate(recent_records or ())
             if _is_recent_execution_record(record, pid, pool, model)
             and (wanted_trait is None
                  or _record_task_trait(record) == wanted_trait)]
    valid.sort(key=lambda item: _record_timestamp(item[0]), reverse=True)
    seen, samples = set(), []
    for record, index in valid:
        dispatch_id = str(record.get("dispatch_id") or "").strip()
        identity = ((dispatch_id, record.get("attempt_index")) if dispatch_id
                    else ("__row__", index))
        if identity in seen:
            continue
        seen.add(identity)
        samples.append(record)
        if len(samples) == 100:
            break
    return samples


def _candidate_trait_stats(row, recent_records, project_id, public_prior, *,
                           task_trait=None):
    """Shared per-trait success statistics and circuit samples for one candidate."""
    pool, model = _diag_pool(row) or "", _diag_model(row) or ""
    score = _public_coding_score(public_prior, model, pool)
    p0 = 0.5 if score is None else score
    trait = (task_trait.strip()
             if isinstance(task_trait, str) and task_trait.strip() else None)
    trait_samples = (_ordered_recent_samples(
        recent_records, project_id, pool, model, task_trait=trait)
        if trait is not None else [])
    trait_circuit_samples = (
        [{"passed": _record_effective_ok(record), "ts": _record_timestamp(record),
          "fingerprint": _record_fingerprint(record)} for record in trait_samples])
    if trait_samples:
        samples = trait_samples
        sample_scope = f"task_trait:{trait}"
    else:
        samples = _ordered_recent_samples(recent_records, project_id, pool, model)
        sample_scope = _SAMPLE_SCOPE_MERGED_EXEC_ROLES
        trait_circuit_samples = []
    verified = [item for item in samples if _record_verification(item) is not None]
    explicit_verification = any(
        "verification_ok" in item
        or (isinstance(item.get("scheduling_decision"), Mapping)
            and "verification_ok" in item["scheduling_decision"])
        for item in samples)
    if explicit_verification:
        oks = sum(1 for item in verified if _record_verification(item) is True)
        p = (2 * p0 + oks) / (2 + len(verified))
    else:
        oks = sum(1 for item in samples if _record_effective_ok(item))
        p = (2 * p0 + oks) / (2 + len(samples))
    sample_count_by_role = dict(Counter(_record_role(item) for item in samples))
    diagnostics = {
        "p0": p0,
        "public_coding_score": score,
        "p0_source": "public_coding_score" if score is not None else "neutral_fallback",
        "p0_fallback_reason": (None if score is not None
                               else _public_coding_fallback_reason(public_prior, model, pool)),
        "sample_count": len(samples),
        "verified_sample_count": len(verified),
        "unverified_sample_count": len(samples) - len(verified),
        "sample_scope": sample_scope,
        "sample_count_by_role": sample_count_by_role,
    }
    return p, diagnostics, trait_circuit_samples


def _recent_success_stats(row, recent_records, project_id, public_prior):
    p, diagnostics, _samples = _candidate_trait_stats(
        row, recent_records, project_id, public_prior)
    return p, diagnostics


def _recent_success_rate(row, recent_records, project_id, public_prior):
    p, diagnostics = _recent_success_stats(row, recent_records, project_id, public_prior)
    return p, diagnostics["sample_count"]


def _package_weights(kwargs):
    weights = normalize_pool_usage_weights(kwargs.get("pool_usage_weights"))
    prior = normalize_prior_pool_usage(kwargs.get("prior_pool_usage"))
    raw = kwargs.get("prior_audit_usage")
    return weights, prior, normalize_prior_pool_usage(raw) if raw is not None else {}


def _package_prior_audit(kwargs, purpose):
    raw = kwargs.get("prior_audit_usage")
    if raw is None and purpose == "plan":
        return None
    return normalize_prior_pool_usage(raw) if raw is not None else {}


def _combo_selection(result, role, purpose):
    if purpose == "plan":
        return (result["audit_assignments"]["PLAN"],)
    return (result["exec_assignments"][role], *result["audit_assignments"].values())


def _prior_version(public_prior):
    return public_prior.get("prior_version") if isinstance(public_prior, Mapping) else None


def _work_score(result, role, row, kwargs, recent_records, project_id, public_prior,
                *, pressure_usage_fn=None, ranking_fn=None):
    mode = kwargs.get("cost_balance_mode", "weighted_then_cost")
    selected = _combo_selection(result, role, "work")
    weights, prior, prior_audit = _package_weights(kwargs)
    usage = pressure_usage_fn(selected, kwargs.get("credit_weighted_pressure", False),
                              cost_balance_mode=mode)
    prefer = kwargs.get("prefer_higher_capability", True)
    weighted = kwargs.get("credit_weighted_pressure", False)
    low_pools = _stripped_set(kwargs.get("quota_low_pools", ()))
    if mode != "free_first_weighted":
        return ranking_fn(selected, (role,), usage, prefer, weights, prior,
                          _package_prior_audit(kwargs, "work"), weighted, low_pools,
                          cost_balance_mode=mode,
                          audit_purpose=kwargs.get("audit_purpose"),
                          audit_roles=tuple((result.get("audit_assignments") or {}).keys()),
                          audit_role_requirements=kwargs.get("audit_role_requirements"))
    exec_row = result["exec_assignments"][role]
    bucket = free_first_cost_bucket(exec_row["credit_multiplier"])
    audit_cost = sum(item["credit_multiplier"] for item in result["audit_assignments"].values())
    p, _diagnostics, _samples = _candidate_trait_stats(
        row, recent_records, project_id, public_prior,
        task_trait=kwargs.get("task_trait"))
    expected = round((float(exec_row["credit_multiplier"]) + audit_cost) / max(p, 0.05), 6)
    exec_usage = pressure_usage_fn((exec_row,), weighted, cost_balance_mode=mode)
    audit_usage = pressure_usage_fn(tuple(result["audit_assignments"].values()), weighted,
                                    cost_balance_mode=mode)
    return (-bucket, -expected,
            *pool_pressure_metrics(exec_usage, weights, prior),
            *pool_pressure_metrics(audit_usage, weights, prior_audit),
            execution_rank(_tier(exec_row)))


def _plan_score(row, public_prior, comparable):
    score = _public_coding_score(
        public_prior, _diag_model(row), _diag_pool(row)) if comparable else 0.0
    return (score, int(row.get("generation_rank", 1)),
            -float(row.get("credit_multiplier", 0.0)))


def _routing_entry(role, row, reason):
    return {
        "role": role,
        "profile_id": _profile_id(row),
        "credit_multiplier": row.get("credit_multiplier"),
        "reason": reason,
    }


def _routing(purpose, roles, selected_role, entries, prior_version, sample_count,
             diagnostics=None):
    routing = {
        "purpose": purpose,
        "eligible_exec_roles": list(roles),
        "selected_role": selected_role,
        "candidates": entries,
        "prior_version": prior_version,
        "sample_count": sample_count,
    }
    if diagnostics:
        routing.update(diagnostics)
    return routing
