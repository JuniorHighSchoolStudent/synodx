"""Extracted submodule ``bootstrap_eval_metrics`` from ``bootstrap_eval_policy.py``."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re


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


from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64_RE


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


def maths_is_nan_or_inf(number: float) -> bool:
    return not math.isfinite(number)
