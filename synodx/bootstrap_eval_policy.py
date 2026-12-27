"""Layer 2: 自举经验评估、四方证据链与 L2 可逆试用纯策略函数。

本模块零文件 I/O、零网络、仅依赖标准库；所有未知成本保持 ``None``，非法输入
fail-closed 抛出带稳定 ``code`` 的 :class:`BootstrapPolicyError`。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from decimal import Decimal

BOOTSTRAP_EVAL_POLICY_SCHEMA = "bootstrap-eval-policy/1"
OBSERVATION_SCHEMA = "bootstrap-observation/1"
LESSON_SCHEMA = "bootstrap-lesson/1"
HOLDOUT_EVAL_SCHEMA = "bootstrap-holdout-eval/1"
TRIAL_SCHEMA = "bootstrap-trial/1"
LEDGER_SCHEMA = "bootstrap-eval-ledger/1"
EVOLUTION_LEVELS = ("L0", "L1", "L2", "L3")
LESSON_STATES = ("observation", "draft", "verified", "active", "retired", "superseded")
L2_ALLOWED_PARAM_KEYS = frozenset({
    "pool_usage_weights", "cost_balance_mode", "probe_budget_per_dispatch",
})
L2_FORBIDDEN_PARAM_KEYS = frozenset({
    "permissions", "sandbox", "audit_quorum", "approval_policy", "pool_gates",
    "core_code",
})
TRIAL_STATUSES = ("active", "stopped_manual", "stopped_auto", "rolled_back", "completed")

_ALLOWED_TRANSITIONS = {
    "observation": frozenset({"draft", "retired", "superseded"}),
    "draft": frozenset({"verified", "retired", "superseded"}),
    "verified": frozenset({"active", "retired", "superseded"}),
    "active": frozenset({"retired", "superseded"}),
    "retired": frozenset(),
    "superseded": frozenset(),
}
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_safe_id(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if value in (".", ".."):
        return False
    return all(
        not ch.isspace() and ch not in "/\\" and ord(ch) >= 32
        for ch in value
    )


class BootstrapPolicyError(ValueError):
    """策略层稳定错误：``code`` 为机器可读标识。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def _require_dict(value: object, code: str) -> dict:
    if not isinstance(value, dict):
        raise BootstrapPolicyError(code)
    return value


def _require_text(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise BootstrapPolicyError(f"invalid_{field}")
    text = value.strip()
    if not allow_empty and not text:
        raise BootstrapPolicyError(f"invalid_{field}")
    return text


def _optional_text(value: object, field: str) -> str:
    if value is None:
        return ""
    return _require_text(value, field, allow_empty=True)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_finite_number(value: object, code: str, *, minimum: float | None = None,
                           positive: bool = False, non_negative: bool = False) -> float:
    if not _is_number(value) or not math.isfinite(float(value)):
        raise BootstrapPolicyError(code)
    number = float(value)
    if positive and number <= 0:
        raise BootstrapPolicyError(code)
    if non_negative and number < 0:
        raise BootstrapPolicyError(code)
    if minimum is not None and number < minimum:
        raise BootstrapPolicyError(code)
    return number


def _require_positive_int(value: object, code: str, *, minimum: int = 1) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise BootstrapPolicyError(code)
    return value


def _require_digest(spec: dict, field: str, code: str = "invalid_evidence_digest") -> str:
    value = spec.get(field)
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise BootstrapPolicyError(code)
    return value.lower()


def validate_lesson_transition(old_state: str, new_state: str) -> None:
    """校验经验状态机合法转移；终态不可逆。"""
    if old_state not in LESSON_STATES or new_state not in LESSON_STATES:
        raise BootstrapPolicyError("invalid_lesson_transition")
    if new_state not in _ALLOWED_TRANSITIONS[old_state]:
        raise BootstrapPolicyError("invalid_lesson_transition")


def compute_observation_event_id(source_kind: str, source_record_id: str,
                                 failed_fingerprint: str = "") -> str:
    """基于来源三元组计算确定性的 64 位十六进制事件 ID。"""
    kind = _require_text(source_kind, "source_kind")
    record_id = _require_text(source_record_id, "source_record_id")
    fingerprint = "" if failed_fingerprint is None else _require_text(
        failed_fingerprint, "failed_fingerprint", allow_empty=True)
    payload = {
        "source_kind": kind,
        "source_record_id": record_id,
        "failed_fingerprint": fingerprint,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_observation(record: dict) -> dict:
    """校验并规范化 ``bootstrap-observation/1``，强制 ``citation_only: True``。"""
    data = _require_dict(record, "invalid_observation")
    if data.get("schema") != OBSERVATION_SCHEMA:
        raise BootstrapPolicyError("invalid_observation")
    source_kind = _require_text(data.get("source_kind"), "source_kind")
    source_record_id = _require_text(data.get("source_record_id"), "source_record_id")
    failed_fingerprint = _optional_text(
        data.get("failed_fingerprint"), "failed_fingerprint")
    event_id_raw = data.get("event_id")
    if event_id_raw is None or (isinstance(event_id_raw, str) and not event_id_raw.strip()):
        event_id = compute_observation_event_id(
            source_kind, source_record_id, failed_fingerprint)
    else:
        event_id = _require_text(event_id_raw, "event_id")
    cost = data.get("cost_usd")
    if cost is None:
        cost_value = None
    else:
        cost_value = round(_require_finite_number(
            cost, "invalid_cost", non_negative=True), 6)
    tokens = data.get("tokens")
    if tokens is not None:
        tokens = _require_positive_int(tokens, "invalid_tokens", minimum=0)
    observed_at = data.get("observed_at")
    if observed_at is not None and isinstance(observed_at, bool):
        raise BootstrapPolicyError("invalid_observed_at")
    if observed_at is not None and not isinstance(observed_at, (str, int, float)):
        raise BootstrapPolicyError("invalid_observed_at")
    summary = data.get("summary", "")
    if summary is None:
        summary = ""
    if not isinstance(summary, str):
        raise BootstrapPolicyError("invalid_summary")
    return {
        "schema": OBSERVATION_SCHEMA,
        "event_id": event_id,
        "source_kind": source_kind,
        "source_record_id": source_record_id,
        "failed_fingerprint": failed_fingerprint,
        "slice_id": _optional_text(data.get("slice_id"), "slice_id"),
        "wp_id": _optional_text(data.get("wp_id"), "wp_id"),
        "summary": summary,
        "cost_usd": cost_value,
        "tokens": tokens,
        "observed_at": observed_at,
        "citation_only": True,
    }


def normalize_lesson(record: dict) -> dict:
    """校验并规范化 ``bootstrap-lesson/1``，强制 ``citation_only: True``。"""
    data = _require_dict(record, "invalid_lesson")
    if data.get("schema") != LESSON_SCHEMA:
        raise BootstrapPolicyError("invalid_lesson")
    lesson_id = _require_text(data.get("lesson_id"), "lesson_id")
    level = data.get("level")
    if level not in EVOLUTION_LEVELS:
        raise BootstrapPolicyError("invalid_lesson_level")
    state = data.get("state")
    if state not in LESSON_STATES:
        raise BootstrapPolicyError("invalid_lesson_state")
    raw_ids = data.get("evidence_event_ids", [])
    if raw_ids is None:
        raw_ids = []
    if not isinstance(raw_ids, (list, tuple)):
        raise BootstrapPolicyError("invalid_evidence_event_ids")
    evidence_ids = [
        _require_text(item, "evidence_event_id") for item in raw_ids
    ]
    title = data.get("title", "")
    title = "" if title is None else _require_text(title, "title", allow_empty=True)
    summary = data.get("summary", "")
    summary = "" if summary is None else _require_text(summary, "summary", allow_empty=True)
    timestamps = {}
    for field in ("created_at", "updated_at"):
        value = data.get(field, "")
        if value is None:
            value = ""
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise BootstrapPolicyError(f"invalid_{field}")
        timestamps[field] = value
    return {
        "schema": LESSON_SCHEMA,
        "lesson_id": lesson_id,
        "title": title,
        "level": level,
        "state": state,
        "summary": summary,
        "evidence_event_ids": evidence_ids,
        "citation_only": True,
        "candidate_version": _optional_text(
            data.get("candidate_version"), "candidate_version"),
        "improver_family": _optional_text(
            data.get("improver_family"), "improver_family"),
        "improver_receipt_sha256": _optional_text(
            data.get("improver_receipt_sha256"), "improver_receipt_sha256"),
        "created_at": timestamps["created_at"],
        "updated_at": timestamps["updated_at"],
    }


def project_citation_only_entry(item: dict) -> dict:
    """深拷贝条目并强制注入 ``citation_only: True``，历史经验不得自动升级规则。"""
    data = _require_dict(item, "invalid_citation_entry")
    projected = copy.deepcopy(data)
    projected["citation_only"] = True
    return projected


def validate_eval_independence(improver_family: str | None,
                               evaluator_family: str | None) -> tuple[str, str]:
    """校验改进者与评测者家族独立性，返回规范化小写家族名。"""
    normalized = []
    for value in (improver_family, evaluator_family):
        if not isinstance(value, str):
            raise BootstrapPolicyError("invalid_family")
        family = value.strip().lower()
        if not family or family == "unknown":
            raise BootstrapPolicyError("invalid_family")
        normalized.append(family)
    improver, evaluator = normalized
    if improver == evaluator:
        raise BootstrapPolicyError("eval_self_review_forbidden")
    return improver, evaluator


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


def maths_is_nan_or_inf(number: float) -> bool:
    return not math.isfinite(number)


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
