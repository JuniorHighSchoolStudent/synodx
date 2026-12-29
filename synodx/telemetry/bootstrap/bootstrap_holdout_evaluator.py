"""Layer 5: four-party offline holdout receipt verification and promotion.

Validates improver/evaluator dispatch receipts, candidate/holdout/result
artifact digests and evaluator material bindings before delegating promotion
to the bootstrap policy and ledger contracts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError, evaluate_holdout_promotion
from synodx.storage.ledgers.store_bootstrap_lessons import check_and_record_holdout_eval, read_bootstrap_ledger

from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64_RE


def _read_bytes(path, code: str) -> bytes:
    try:
        return Path(path).read_bytes()
    except (OSError, TypeError, ValueError) as error:
        raise BootstrapPolicyError(code) from error


def _read_json_file(path, code: str) -> tuple[bytes, dict]:
    raw = _read_bytes(path, code)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as error:
        raise BootstrapPolicyError(code) from error
    if not isinstance(data, dict):
        raise BootstrapPolicyError(code)
    return raw, data


def _receipt_family(receipt: Mapping) -> str | None:
    execution = receipt.get("execution")
    if isinstance(execution, Mapping):
        seat = execution.get("executed_seat")
        if isinstance(seat, Mapping):
            for key in ("family", "origin_family"):
                value = seat.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    seats = receipt.get("seats")
    execution_seats = seats.get("execution") if isinstance(seats, Mapping) else None
    if isinstance(execution_seats, list) and execution_seats:
        first = execution_seats[0]
        if isinstance(first, Mapping):
            for key in ("family", "origin_family"):
                value = first.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _load_dispatch_receipt(path, role: str) -> tuple[str, dict, str, str]:
    raw, receipt = _read_json_file(path, f"invalid_{role}_receipt")
    if receipt.get("schema") != "dispatch-receipt/1":
        raise BootstrapPolicyError(f"invalid_{role}_receipt")
    if receipt.get("status") != "dispatched":
        raise BootstrapPolicyError(f"{role}_receipt_not_dispatched")
    execution = receipt.get("execution") if isinstance(
        receipt.get("execution"), dict) else {}
    if execution.get("exit_code") != 0 or execution.get("semantic_state") != "ok":
        raise BootstrapPolicyError(f"{role}_receipt_execution_not_ok")
    output = receipt.get("output") if isinstance(receipt.get("output"), dict) else {}
    output_sha = output.get("sha256")
    if not isinstance(output_sha, str) or _HEX64_RE.fullmatch(output_sha) is None:
        raise BootstrapPolicyError(f"invalid_{role}_output_sha256")
    family = _receipt_family(receipt)
    if not family:
        raise BootstrapPolicyError(f"invalid_{role}_family")
    receipt_sha = hashlib.sha256(raw).hexdigest()
    return receipt_sha, receipt, output_sha.lower(), family


def _evaluator_material_digests(receipt: Mapping) -> set[str]:
    materials = receipt.get("materials")
    if materials is None or materials == []:
        return set()
    if not isinstance(materials, list):
        raise BootstrapPolicyError("invalid_evaluator_materials")
    digests = set()
    for item in materials:
        if not isinstance(item, Mapping):
            raise BootstrapPolicyError("invalid_evaluator_materials")
        sha = item.get("sha256")
        if not isinstance(sha, str) or _HEX64_RE.fullmatch(sha) is None:
            raise BootstrapPolicyError("invalid_evaluator_materials")
        digests.add(sha.lower())
    return digests


def _pick_field(result_artifact: dict, candidate_artifact: dict, key: str):
    if key in result_artifact:
        return result_artifact.get(key)
    return candidate_artifact.get(key)


def _normalize_digest(value) -> str | None:
    if isinstance(value, str) and _HEX64_RE.fullmatch(value):
        return value.lower()
    return None


def _build_holdout_spec(
    lesson_id: str, improver: tuple, evaluator: tuple,
    candidate_artifact: dict, result_artifact: dict,
    candidate_digest: str, holdout_digest: str, result_digest: str,
    eval_material_digests: set[str],
) -> dict:
    imp_sha, _imp_receipt, imp_output_sha, imp_family = improver
    eval_sha, _eval_receipt, eval_output_sha, eval_family = evaluator
    candidate_version = candidate_artifact["candidate_version"]
    return {
        "lesson_id": lesson_id,
        "candidate_lesson_id": lesson_id,
        "improver_family": imp_family,
        "evaluator_family": eval_family,
        "improver_receipt_sha256": imp_sha,
        "improver_output_sha256": imp_output_sha,
        "candidate_digest": candidate_digest,
        "evaluator_receipt_sha256": eval_sha,
        "evaluator_output_sha256": eval_output_sha,
        "result_digest": result_digest,
        "holdout_digest": holdout_digest,
        "holdout_bound_in_evaluator_materials": holdout_digest in eval_material_digests,
        "candidate_bound_in_evaluator_materials": candidate_digest in eval_material_digests,
        "baseline_version": _pick_field(
            result_artifact, candidate_artifact, "baseline_version"),
        "candidate_version": candidate_version,
        "candidate_version_from_artifact": result_artifact.get("candidate_version"),
        "scorer_version": _pick_field(
            result_artifact, candidate_artifact, "scorer_version"),
        "runtime_env_version": _pick_field(
            result_artifact, candidate_artifact, "runtime_env_version"),
        "sample_count": result_artifact.get("sample_count"),
        "trial_count": result_artifact.get("trial_count"),
        "baseline_metrics": result_artifact.get("baseline_metrics"),
        "candidate_metrics": result_artifact.get("candidate_metrics"),
        "quality_regressions": result_artifact.get("quality_regressions"),
        "claim_cost_improvement": result_artifact.get("claim_cost_improvement", False),
    }


def _validate_bound_artifacts(
    lesson_id: str, candidate_artifact: dict, result_artifact: dict,
    candidate_digest: str, holdout_digest: str, result_digest: str,
    improver_output_sha: str, evaluator_output_sha: str,
) -> None:
    if improver_output_sha != candidate_digest:
        raise BootstrapPolicyError("improver_output_candidate_mismatch")
    if evaluator_output_sha != result_digest:
        raise BootstrapPolicyError("evaluator_output_result_mismatch")
    if candidate_artifact.get("lesson_id") != lesson_id:
        raise BootstrapPolicyError("candidate_lesson_mismatch")
    version = candidate_artifact.get("candidate_version")
    if not isinstance(version, str) or not version.strip():
        raise BootstrapPolicyError("invalid_candidate_version")
    if _normalize_digest(result_artifact.get("holdout_digest")) != holdout_digest:
        raise BootstrapPolicyError("result_holdout_digest_mismatch")
    if _normalize_digest(result_artifact.get("candidate_digest")) != candidate_digest:
        raise BootstrapPolicyError("result_candidate_digest_mismatch")
    if result_artifact.get("lesson_id") != lesson_id:
        raise BootstrapPolicyError("candidate_lesson_mismatch")
    if result_artifact.get("candidate_version") != version:
        raise BootstrapPolicyError("candidate_version_mismatch")


def _precheck_improver_receipt_reuse(
    project_root, receipt_sha: str, lesson_id: str,
    candidate_version: object = None,
) -> None:
    ledger = read_bootstrap_ledger(project_root)
    used = ledger.get("used_improver_receipts", {}).get(receipt_sha)
    if not isinstance(used, Mapping):
        return
    if used.get("lesson_id") != lesson_id:
        raise BootstrapPolicyError("improver_receipt_reused_across_lessons")
    if (isinstance(candidate_version, str)
            and used.get("candidate_version") != candidate_version):
        raise BootstrapPolicyError("improver_receipt_reused_across_lessons")


def run_offline_holdout_eval(
    project_root, *, lesson_id: str, improver_receipt_path,
    candidate_artifact_path, evaluator_receipt_path, holdout_artifact_path,
    result_artifact_path, max_effective_cost_ratio: float = 1.0,
    promote_lesson: bool = True, now_ts: int | None = None,
) -> dict:
    """Verify the four-party offline holdout chain and record the result."""
    if not isinstance(lesson_id, str) or not lesson_id.strip():
        raise BootstrapPolicyError("invalid_lesson_id")
    clean_id = lesson_id.strip()
    improver = _load_dispatch_receipt(improver_receipt_path, "improver")
    candidate_raw, candidate_artifact = _read_json_file(
        candidate_artifact_path, "invalid_candidate_artifact")
    _precheck_improver_receipt_reuse(
        project_root, improver[0], clean_id,
        candidate_artifact.get("candidate_version"))
    candidate_digest = hashlib.sha256(candidate_raw).hexdigest()
    evaluator = _load_dispatch_receipt(evaluator_receipt_path, "evaluator")
    eval_material_digests = _evaluator_material_digests(evaluator[1])
    holdout_raw = _read_bytes(holdout_artifact_path, "invalid_holdout_artifact")
    holdout_digest = hashlib.sha256(holdout_raw).hexdigest()
    result_raw, result_artifact = _read_json_file(
        result_artifact_path, "invalid_result_artifact")
    result_digest = hashlib.sha256(result_raw).hexdigest()
    _validate_bound_artifacts(
        clean_id, candidate_artifact, result_artifact, candidate_digest,
        holdout_digest, result_digest, improver[2], evaluator[2])
    spec = _build_holdout_spec(
        clean_id, improver, evaluator, candidate_artifact, result_artifact,
        candidate_digest, holdout_digest, result_digest, eval_material_digests)
    eval_record = evaluate_holdout_promotion(
        spec, max_effective_cost_ratio=max_effective_cost_ratio)
    recorded = check_and_record_holdout_eval(
        project_root, eval_record, promote_lesson=promote_lesson, now_ts=now_ts)
    return {
        **eval_record,
        "recorded": recorded.get("recorded"),
        "lesson_promoted": recorded.get("lesson_promoted"),
        "lesson_state": recorded.get("lesson_state"),
        "eval_record": recorded.get("eval_record"),
    }
