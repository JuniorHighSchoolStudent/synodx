"""Layer 3: 自举经验 holdout 评测记录与候选绑定/晋升。

依赖 :mod:`.bootstrap_ledger_io` 的唯一写锁与账本 I/O，以及策略层校验函数。
"""

from __future__ import annotations

import copy
import math

from ..bootstrap_eval_policy import (
    HOLDOUT_EVAL_SCHEMA,
    BootstrapPolicyError,
    project_citation_only_entry,
    validate_eval_independence,
    validate_lesson_transition,
)
from .bootstrap_ledger_io import (
    _EVAL_DIGEST_FIELDS,
    _HEX64_RE,
    _require_text,
    _save_ledger,
    _write_lock,
    read_bootstrap_ledger,
)


def _extract_pass_rate(record: dict, metrics_field: str,
                       scalar_field: str) -> float:
    metrics = record.get(metrics_field)
    if metrics is not None:
        if not isinstance(metrics, dict):
            raise BootstrapPolicyError("invalid_holdout_eval")
        value = metrics.get("pass_rate")
    else:
        value = record.get(scalar_field)
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(float(value))):
        raise BootstrapPolicyError("invalid_holdout_eval")
    rate = float(value)
    if rate < 0.0 or rate > 1.0:
        raise BootstrapPolicyError("invalid_holdout_eval")
    return rate


def _extract_effective_cost(record: dict, metrics_field: str) -> float | None:
    metrics = record.get(metrics_field)
    if metrics is None:
        return None
    if not isinstance(metrics, dict):
        raise BootstrapPolicyError("invalid_holdout_eval")
    value = metrics.get("effective_cost_usd")
    if value is None:
        return None
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(float(value)) or float(value) < 0):
        raise BootstrapPolicyError("invalid_holdout_eval")
    return float(value)


def _validate_promoted_cost(record: dict) -> None:
    claim = record.get("claim_cost_improvement", False)
    if not isinstance(claim, bool):
        raise BootstrapPolicyError("invalid_claim_cost_improvement")
    ratio = record.get("max_effective_cost_ratio", 1.0)
    if (not isinstance(ratio, (int, float)) or isinstance(ratio, bool)
            or not math.isfinite(float(ratio)) or float(ratio) <= 0):
        raise BootstrapPolicyError("invalid_cost_ratio")
    baseline_cost = _extract_effective_cost(record, "baseline_metrics")
    candidate_cost = _extract_effective_cost(record, "candidate_metrics")
    if claim is True and (baseline_cost is None or candidate_cost is None):
        raise BootstrapPolicyError("unknown_cost_cannot_claim_improvement")
    if baseline_cost is None or candidate_cost is None:
        return
    if baseline_cost == 0 and candidate_cost > 0:
        raise BootstrapPolicyError("effective_cost_regressed")
    if baseline_cost > 0 and candidate_cost > baseline_cost * float(ratio) + 1e-12:
        raise BootstrapPolicyError("effective_cost_regressed")


def _validate_promoted_evidence(record: dict) -> None:
    regressions = record.get("quality_regressions")
    if (not isinstance(regressions, int) or isinstance(regressions, bool)
            or regressions != 0):
        raise BootstrapPolicyError("invalid_quality_regressions")
    baseline_rate = _extract_pass_rate(
        record, "baseline_metrics", "baseline_pass_rate")
    candidate_rate = _extract_pass_rate(
        record, "candidate_metrics", "candidate_pass_rate")
    if candidate_rate < baseline_rate:
        raise BootstrapPolicyError("pass_rate_regressed")
    _validate_promoted_cost(record)


def _validate_eval_record(eval_record: dict) -> dict:
    if not isinstance(eval_record, dict):
        raise BootstrapPolicyError("invalid_holdout_eval")
    record = copy.deepcopy(eval_record)
    if record.get("schema") != HOLDOUT_EVAL_SCHEMA:
        raise BootstrapPolicyError("invalid_holdout_eval")
    validate_eval_independence(
        record.get("improver_family"), record.get("evaluator_family"))
    for field in _EVAL_DIGEST_FIELDS:
        value = record.get(field)
        if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
            raise BootstrapPolicyError("invalid_evidence_digest")
        record[field] = value.lower()
    if record["improver_output_sha256"] != record["candidate_digest"]:
        raise BootstrapPolicyError("improver_output_candidate_mismatch")
    if record["evaluator_output_sha256"] != record["result_digest"]:
        raise BootstrapPolicyError("evaluator_output_result_mismatch")
    if record.get("holdout_bound_in_evaluator_materials") is not True:
        raise BootstrapPolicyError("holdout_materials_unbound")
    if record.get("candidate_bound_in_evaluator_materials") is not True:
        raise BootstrapPolicyError("candidate_materials_unbound")
    for field in ("lesson_id", "baseline_version", "candidate_version",
                  "scorer_version", "runtime_env_version"):
        _require_text(record.get(field), field)
    if not isinstance(record.get("promoted"), bool):
        raise BootstrapPolicyError("invalid_holdout_eval")
    if record["promoted"] is True:
        _validate_promoted_evidence(record)
    return record


def _validate_promotion_binding(lesson: dict, receipt: str,
                                candidate_version: str) -> None:
    lesson_version = lesson.get("candidate_version")
    if (not isinstance(lesson_version, str)
            or not lesson_version.strip()
            or lesson_version.strip() != candidate_version):
        raise BootstrapPolicyError("lesson_candidate_version_mismatch")
    lesson_receipt = lesson.get("improver_receipt_sha256")
    if lesson_receipt is None:
        return
    if not isinstance(lesson_receipt, str):
        raise BootstrapPolicyError("lesson_improver_receipt_mismatch")
    stripped = lesson_receipt.strip()
    if stripped and stripped.lower() != receipt.lower():
        raise BootstrapPolicyError("lesson_improver_receipt_mismatch")


def _validate_candidate_binding_fields(candidate_version: str,
                                       improver_family: str,
                                       improver_receipt_sha256: str) -> tuple[str, str, str]:
    version = _require_text(candidate_version, "candidate_version")
    if not isinstance(improver_family, str):
        raise BootstrapPolicyError("invalid_family")
    family = improver_family.strip().lower()
    if not family or family == "unknown":
        raise BootstrapPolicyError("invalid_family")
    if not isinstance(improver_receipt_sha256, str):
        raise BootstrapPolicyError("invalid_evidence_digest")
    receipt = improver_receipt_sha256.strip()
    if not _HEX64_RE.fullmatch(receipt):
        raise BootstrapPolicyError("invalid_evidence_digest")
    return version, family, receipt.lower()


def bind_lesson_candidate(project_root, lesson_id: str, *,
                          candidate_version: str, improver_family: str,
                          improver_receipt_sha256: str,
                          now_ts: int | None = None) -> dict:
    """锁内为未绑定草稿原子绑定候选版本与改进者凭据；已绑定不可覆盖。"""
    clean_id = _require_text(lesson_id, "lesson_id")
    version, family, receipt = _validate_candidate_binding_fields(
        candidate_version, improver_family, improver_receipt_sha256)
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        lesson = ledger["lessons"].get(clean_id)
        if not isinstance(lesson, dict):
            raise BootstrapPolicyError("lesson_not_found")
        if lesson.get("state") != "draft":
            raise BootstrapPolicyError("lesson_not_draft")
        raw_version = lesson.get("candidate_version")
        existing_version = raw_version.strip() if isinstance(raw_version, str) else ""
        raw_receipt = lesson.get("improver_receipt_sha256")
        existing_receipt = (
            raw_receipt.strip().lower() if isinstance(raw_receipt, str) else "")
        if existing_version and existing_version != version:
            raise BootstrapPolicyError("lesson_candidate_already_bound")
        if existing_receipt and existing_receipt != receipt:
            raise BootstrapPolicyError("lesson_candidate_already_bound")
        if existing_version == version and existing_receipt == receipt:
            return copy.deepcopy(project_citation_only_entry(lesson))
        updated = project_citation_only_entry(lesson)
        updated["candidate_version"] = version
        updated["improver_family"] = family
        updated["improver_receipt_sha256"] = receipt
        if now_ts is not None:
            updated["updated_at"] = now_ts
        ledger["lessons"][clean_id] = updated
        _save_ledger(project_root, ledger)
        return copy.deepcopy(updated)


def _promote_or_bind_lesson(lesson: dict, record: dict, receipt: str,
                            candidate_version: str) -> dict:
    lesson_version = lesson.get("candidate_version")
    lesson_receipt = lesson.get("improver_receipt_sha256")
    unbound = (lesson_version == "" and lesson_receipt == ""
               and lesson.get("state") == "draft")
    updated = project_citation_only_entry(lesson)
    if unbound:
        validate_lesson_transition(lesson.get("state"), "verified")
        updated["candidate_version"] = candidate_version
        updated["improver_family"] = str(
            record.get("improver_family", "")).strip().lower()
        updated["improver_receipt_sha256"] = receipt
    else:
        _validate_promotion_binding(lesson, receipt, candidate_version)
        validate_lesson_transition(lesson.get("state"), "verified")
    updated["state"] = "verified"
    return updated


def check_and_record_holdout_eval(project_root, eval_record: dict, *,
                                  promote_lesson: bool = True,
                                  now_ts: int | None = None) -> dict:
    """锁内记录 holdout 评测、防 receipt 跨 Lesson/版本复用并安全推进经验。"""
    record = _validate_eval_record(eval_record)
    lesson_id = record["lesson_id"].strip()
    receipt = record["improver_receipt_sha256"].strip()
    candidate_version = record["candidate_version"].strip()
    with _write_lock(project_root):
        ledger = read_bootstrap_ledger(project_root)
        used = ledger["used_improver_receipts"].get(receipt)
        if isinstance(used, dict) and (
                used.get("lesson_id") != lesson_id
                or used.get("candidate_version") != candidate_version):
            raise BootstrapPolicyError("improver_receipt_reused_across_lessons")
        stored = copy.deepcopy(record)
        if now_ts is not None:
            stored["recorded_at"] = now_ts
        ledger["holdout_evals"].append(stored)
        ledger["used_improver_receipts"][receipt] = {
            "lesson_id": lesson_id,
            "candidate_version": candidate_version,
            "candidate_digest": record["candidate_digest"].strip(),
        }
        lesson_promoted = False
        lesson_state = None
        lesson = ledger["lessons"].get(lesson_id)
        if isinstance(lesson, dict):
            lesson_state = lesson.get("state")
        if promote_lesson is True and record["promoted"] is True:
            if not isinstance(lesson, dict):
                raise BootstrapPolicyError("lesson_not_found")
            updated = _promote_or_bind_lesson(
                lesson, record, receipt, candidate_version)
            if now_ts is not None:
                updated["updated_at"] = now_ts
            ledger["lessons"][lesson_id] = updated
            lesson_promoted = True
            lesson_state = "verified"
        _save_ledger(project_root, ledger)
        return {
            "recorded": True,
            "promoted": record["promoted"],
            "lesson_promoted": lesson_promoted,
            "lesson_state": lesson_state,
            "eval_record": copy.deepcopy(stored),
        }
