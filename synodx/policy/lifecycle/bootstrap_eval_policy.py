"""Layer 2: 自举经验评估、四方证据链与 L2 可逆试用纯策略函数。

本模块零文件 I/O、零网络、仅依赖标准库；所有未知成本保持 ``None``，非法输入
fail-closed 抛出带稳定 ``code`` 的 :class:`BootstrapPolicyError`。
"""

from __future__ import annotations

import copy
import math
from decimal import Decimal

from synodx.policy.lifecycle.bootstrap_eval_metrics import (
    BootstrapPolicyError,
    HOLDOUT_EVAL_SCHEMA,
    L2_ALLOWED_PARAM_KEYS,
    TRIAL_SCHEMA,
    _is_number,
    _is_safe_id,
    _require_dict,
    _require_digest,
    _require_finite_number,
    _require_positive_int,
    _require_text,
    maths_is_nan_or_inf,
    validate_eval_independence,
    BOOTSTRAP_EVAL_POLICY_SCHEMA,
    OBSERVATION_SCHEMA,
    LESSON_SCHEMA,
    LEDGER_SCHEMA,
    EVOLUTION_LEVELS,
    LESSON_STATES,
    L2_FORBIDDEN_PARAM_KEYS,
    TRIAL_STATUSES,
    validate_lesson_transition,
    compute_observation_event_id,
    normalize_observation,
    normalize_lesson,
    project_citation_only_entry,
)

from synodx.policy.lifecycle import (
    bootstrap_eval_metrics as _bootstrap_eval_metrics,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def compute_effective_cost(exec_cost: float | None, rework_cost: float | None,
                           audit_cost: float | None) -> dict:
    """计算真实有效成本；任一分量未知/非有限时保持 ``None`` 与 ``unknown``。"""
    raw = {
        "exec_cost": exec_cost,
        "rework_cost": rework_cost,
        "audit_cost": audit_cost,
    }
    components: dict[str, float | None] = {}
    unknown = False
    for name, value in raw.items():
        if value is None:
            components[name] = None
            unknown = True
            continue
        if not _is_number(value):
            raise BootstrapPolicyError("invalid_cost")
        number = float(value)
        if maths_is_nan_or_inf(number):
            components[name] = None
            unknown = True
            continue
        if number < 0:
            raise BootstrapPolicyError("invalid_cost")
        components[name] = number
    if unknown:
        return {
            "effective_cost_usd": None,
            "cost_source": "unknown",
            "components": components,
        }
    total = components["exec_cost"] + components["rework_cost"] + components["audit_cost"]
    return {
        "effective_cost_usd": round(total, 6),
        "cost_source": "known",
        "components": components,
    }


def _require_pass_rate(metrics: dict, field: str, code: str) -> float:
    value = metrics.get("pass_rate")
    if not _is_number(value) or not math.isfinite(float(value)):
        raise BootstrapPolicyError(code)
    rate = float(value)
    if rate < 0.0 or rate > 1.0:
        raise BootstrapPolicyError(code)
    return rate


def _require_effective_cost_metric(metrics: dict, code: str) -> float | None:
    value = metrics.get("effective_cost_usd")
    if value is None:
        return None
    if not _is_number(value) or not math.isfinite(float(value)):
        raise BootstrapPolicyError(code)
    number = float(value)
    if number < 0:
        raise BootstrapPolicyError(code)
    return number


def _normalize_holdout_metrics(raw: object, code: str) -> dict:
    metrics = _require_dict(raw, code)
    return {
        "pass_rate": _require_pass_rate(metrics, "pass_rate", code),
        "effective_cost_usd": _require_effective_cost_metric(metrics, code),
    }


def _validate_holdout_identity(spec: dict) -> dict:
    lesson_id = _require_text(spec.get("lesson_id"), "lesson_id")
    if spec.get("candidate_lesson_id") != lesson_id:
        raise BootstrapPolicyError("candidate_lesson_mismatch")
    versions = {}
    for field in ("baseline_version", "candidate_version", "scorer_version",
                  "runtime_env_version"):
        versions[field] = _require_text(spec.get(field), field)
    if spec.get("candidate_version_from_artifact") != versions["candidate_version"]:
        raise BootstrapPolicyError("candidate_version_mismatch")
    return {
        "lesson_id": lesson_id,
        "candidate_lesson_id": lesson_id,
        **versions,
        "candidate_version_from_artifact": versions["candidate_version"],
    }


def _validate_holdout_digests(spec: dict) -> dict:
    fields = (
        "improver_receipt_sha256", "improver_output_sha256", "candidate_digest",
        "evaluator_receipt_sha256", "evaluator_output_sha256", "result_digest",
        "holdout_digest",
    )
    digests = {field: _require_digest(spec, field) for field in fields}
    if digests["improver_output_sha256"] != digests["candidate_digest"]:
        raise BootstrapPolicyError("improver_output_candidate_mismatch")
    if digests["evaluator_output_sha256"] != digests["result_digest"]:
        raise BootstrapPolicyError("evaluator_output_result_mismatch")
    return digests


def _resolve_holdout_decision(baseline: dict, candidate: dict, *,
                              quality_regressions: int, claim_cost_improvement: bool,
                              max_ratio: float) -> tuple[bool, str, str]:
    base_rate = baseline["pass_rate"]
    cand_rate = candidate["pass_rate"]
    base_cost = baseline["effective_cost_usd"]
    cand_cost = candidate["effective_cost_usd"]
    if quality_regressions > 0:
        return False, "quality_regressions_present", _cost_comparison(
            base_cost, cand_cost, max_ratio)
    if cand_rate < base_rate:
        return False, "pass_rate_regressed", _cost_comparison(
            base_cost, cand_cost, max_ratio)
    if base_cost is None or cand_cost is None:
        if claim_cost_improvement is True:
            return False, "unknown_cost_cannot_claim_improvement", "unknown"
        return True, "holdout_gates_passed", "unknown"
    comparison = _cost_comparison(base_cost, cand_cost, max_ratio)
    if base_cost > 0:
        if cand_cost > base_cost * max_ratio:
            return False, "effective_cost_regressed", comparison
    elif cand_cost > 0:
        return False, "effective_cost_regressed", comparison
    return True, "holdout_gates_passed", comparison


def _cost_comparison(base_cost: float | None, cand_cost: float | None,
                     max_ratio: float) -> str:
    if base_cost is None or cand_cost is None:
        return "unknown"
    if cand_cost < base_cost:
        return "improved"
    if cand_cost == base_cost:
        return "equal"
    if base_cost > 0 and cand_cost <= base_cost * max_ratio:
        return "within_threshold"
    return "regressed"


def evaluate_holdout_promotion(spec: dict, *,
                               max_effective_cost_ratio: float = 1.0) -> dict:
    """离线核对四方证据链并给出 holdout 晋级结论。"""
    data = _require_dict(spec, "invalid_holdout_eval")
    ratio = _require_finite_number(
        max_effective_cost_ratio, "invalid_cost_ratio", positive=True)
    improver_family, evaluator_family = validate_eval_independence(
        data.get("improver_family"), data.get("evaluator_family"))
    if data.get("holdout_bound_in_evaluator_materials") is not True:
        raise BootstrapPolicyError("holdout_materials_unbound")
    if data.get("candidate_bound_in_evaluator_materials") is not True:
        raise BootstrapPolicyError("candidate_materials_unbound")
    digests = _validate_holdout_digests(data)
    identity = _validate_holdout_identity(data)
    sample_count = _require_positive_int(data.get("sample_count"), "invalid_sample_count")
    trial_count = _require_positive_int(data.get("trial_count"), "invalid_trial_count")
    baseline = _normalize_holdout_metrics(
        data.get("baseline_metrics"), "invalid_baseline_metrics")
    candidate = _normalize_holdout_metrics(
        data.get("candidate_metrics"), "invalid_candidate_metrics")
    regressions = data.get("quality_regressions")
    if not isinstance(regressions, int) or isinstance(regressions, bool) or regressions < 0:
        raise BootstrapPolicyError("invalid_quality_regressions")
    claim = data.get("claim_cost_improvement", False)
    if not isinstance(claim, bool):
        raise BootstrapPolicyError("invalid_claim_cost_improvement")
    promoted, reason, comparison = _resolve_holdout_decision(
        baseline, candidate, quality_regressions=regressions,
        claim_cost_improvement=claim, max_ratio=ratio)
    return {
        "schema": HOLDOUT_EVAL_SCHEMA,
        **identity,
        "improver_family": improver_family,
        "evaluator_family": evaluator_family,
        **digests,
        "holdout_bound_in_evaluator_materials": True,
        "candidate_bound_in_evaluator_materials": True,
        "sample_count": sample_count,
        "trial_count": trial_count,
        "baseline_metrics": baseline,
        "candidate_metrics": candidate,
        "quality_regressions": regressions,
        "claim_cost_improvement": claim,
        "max_effective_cost_ratio": ratio,
        "promoted": promoted,
        "reason": reason,
        "cost_comparison": comparison,
    }


def _validate_l2_candidate_params(params: dict) -> None:
    for key in params:
        if not isinstance(key, str) or key not in L2_ALLOWED_PARAM_KEYS:
            raise BootstrapPolicyError("l2_param_key_forbidden")
    if "probe_budget_per_dispatch" in params:
        value = params["probe_budget_per_dispatch"]
        if type(value) is not int or value < 0:
            raise BootstrapPolicyError("invalid_l2_param_value")
    if "pool_usage_weights" in params:
        weights = params["pool_usage_weights"]
        if not isinstance(weights, dict) or not weights:
            raise BootstrapPolicyError("invalid_l2_param_value")
        for pool, weight in weights.items():
            if (not isinstance(pool, str) or not pool.strip()
                    or not _is_number(weight)
                    or not math.isfinite(float(weight))
                    or float(weight) <= 0):
                raise BootstrapPolicyError("invalid_l2_param_value")
    if "cost_balance_mode" in params:
        mode = params["cost_balance_mode"]
        if not isinstance(mode, str) or not mode.strip():
            raise BootstrapPolicyError("invalid_l2_param_value")


def validate_l2_trial_spec(spec: dict) -> dict:
    """校验 L2 可逆参数试用规格并返回规范化初始 trial。"""
    data = _require_dict(spec, "invalid_l2_trial_spec")
    params = data.get("candidate_params")
    if not isinstance(params, dict) or not params:
        raise BootstrapPolicyError("invalid_l2_trial_spec")
    _validate_l2_candidate_params(params)
    budget_cap = _require_finite_number(
        data.get("budget_cap"), "invalid_budget_cap", positive=True)
    max_cost = _require_finite_number(
        data.get("max_cost_per_sample"), "invalid_max_cost_per_sample", positive=True)
    if max_cost > budget_cap:
        raise BootstrapPolicyError("invalid_max_cost_per_sample")
    max_tokens = _require_positive_int(
        data.get("max_tokens_per_sample"), "invalid_max_tokens_per_sample")
    max_samples = _require_positive_int(
        data.get("max_samples"), "invalid_max_samples")
    ttl_value = data.get("ttl_seconds")
    ttl_seconds = _require_finite_number(
        ttl_value, "invalid_ttl_seconds", positive=True)
    if data.get("stop_on_regression") is not True:
        raise BootstrapPolicyError("l2_stop_on_regression_required")
    baseline = data.get("baseline_snapshot")
    if not isinstance(baseline, dict):
        raise BootstrapPolicyError("invalid_baseline_snapshot")
    trial_id = data.get("trial_id")
    if not _is_safe_id(trial_id):
        raise BootstrapPolicyError("invalid_trial_id")
    started_at = data.get("started_at", 0)
    if not _is_number(started_at) or not math.isfinite(float(started_at)):
        raise BootstrapPolicyError("invalid_started_at")
    return {
        "schema": TRIAL_SCHEMA,
        "trial_id": trial_id.strip(),
        "status": "active",
        "candidate_params": copy.deepcopy(params),
        "budget_cap": budget_cap,
        "max_cost_per_sample": max_cost,
        "max_tokens_per_sample": max_tokens,
        "max_samples": max_samples,
        "ttl_seconds": ttl_value,
        "stop_on_regression": True,
        "baseline_snapshot": copy.deepcopy(baseline),
        "started_at": started_at,
        "samples_used": 0,
        "reserved_samples": 0,
        "budget_used": 0.0,
        "reserved_budget": 0.0,
        "regressions": 0,
        "active_reservations": {},
    }


def evaluate_trial_stop(trial: dict, *, now_ts: int | float) -> dict:
    """评估 L2 trial 是否应停止，返回原因与剩余样本/预算。"""
    data = _require_dict(trial, "invalid_trial")
    if not _is_number(now_ts) or not math.isfinite(float(now_ts)):
        raise BootstrapPolicyError("invalid_now_ts")
    started_at = _require_finite_number(
        data.get("started_at", 0), "invalid_trial")
    ttl_seconds = _require_finite_number(
        data.get("ttl_seconds"), "invalid_trial", positive=True)
    max_samples = _require_positive_int(
        data.get("max_samples"), "invalid_trial")
    budget_cap = _require_finite_number(
        data.get("budget_cap"), "invalid_trial", non_negative=True)
    samples_used = _require_positive_int(
        data.get("samples_used", 0), "invalid_trial", minimum=0)
    reserved_samples = _require_positive_int(
        data.get("reserved_samples", 0), "invalid_trial", minimum=0)
    budget_used = _require_finite_number(
        data.get("budget_used", 0.0), "invalid_trial", non_negative=True)
    reserved_budget = _require_finite_number(
        data.get("reserved_budget", 0.0), "invalid_trial", non_negative=True)
    regressions = _require_positive_int(
        data.get("regressions", 0), "invalid_trial", minimum=0)
    reasons = []
    if data.get("status") != "active":
        reasons.append("trial_not_active")
    expired = float(now_ts) >= started_at + ttl_seconds
    if expired:
        reasons.append("ttl_expired")
    if regressions > 0 and data.get("stop_on_regression") is True:
        reasons.append("regression_detected")
    committed_samples = samples_used + reserved_samples
    if committed_samples >= max_samples:
        reasons.append("max_samples_reached")
    cap_dec = Decimal(str(budget_cap))
    committed_budget = Decimal(str(budget_used)) + Decimal(str(reserved_budget))
    if committed_budget >= cap_dec - Decimal("1e-12"):
        reasons.append("budget_cap_reached")
    remaining_budget = cap_dec - committed_budget
    if remaining_budget < 0:
        remaining_budget = Decimal(0)
    return {
        "should_stop": bool(reasons),
        "reasons": reasons,
        "remaining_samples": max(0, max_samples - committed_samples),
        "remaining_budget": float(remaining_budget),
        "expired": expired,
    }


install_facade_bridge(__name__, (_bootstrap_eval_metrics,))
