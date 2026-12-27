"""Extracted submodule ``plan_cross_review_engine_helpers`` from ``plan_cross_review_engine.py``."""

from __future__ import annotations

import copy
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError,
    _normalize_required_seats,
    _normalize_tainted_families,
    _now_ts,
    _require_plan,
    _require_text,
    _resolve_freeze_cross_review_mode,
)
from synodx.orchestration.plan_review.plan_review_roster_and_receipt import (
    _advisory_reserved_finding_ids,
    _build_r2_seat_roster,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    SEMANTIC_ANCHOR_SCHEMA,
    evaluate_plan_convergence,
    normalize_r1_submission,
    normalize_semantic_anchor,
    should_trigger_r2,
    validate_state_transition,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import mutate_plan_review_ledger


def freeze_plan_candidate(
    ledger_path: str | Path,
    *,
    plan_id: str,
    plan_sha256: str,
    base_commit: str,
    goal_digest: str,
    acceptance_criteria: list[str],
    required_seats: list[str] | tuple[str, ...],
    tainted_families: list[str] | set[str],
    non_goals: list[str] | None = None,
    write_set: list[str] | None = None,
    execution_roster_intent: dict | None = None,
    cross_review_mode: str | None = None,
    supersedes: str | None = None,
    now_ts: int | None = None,
    project_root: Path | None = None,
    project_config_path: Path | None = None,
    global_config_path: Path | None = None,
) -> dict:
    """Freeze a new plan candidate with an immutable semantic anchor."""
    key = _require_text(plan_id, "invalid_plan_id")
    seats = _normalize_required_seats(required_seats)
    tainted = _normalize_tainted_families(tainted_families)
    resolved_mode = _resolve_freeze_cross_review_mode(
        ledger_path,
        cross_review_mode,
        project_root=project_root,
        project_config_path=project_config_path,
        global_config_path=global_config_path,
    )
    supersedes_id = None if supersedes is None else _require_text(supersedes, "invalid_supersedes")
    ts = _now_ts(now_ts)
    anchor_payload = {
        "schema": SEMANTIC_ANCHOR_SCHEMA,
        "plan_id": key,
        "plan_sha256": plan_sha256,
        "base_commit": base_commit,
        "goal_digest": goal_digest,
        "acceptance_criteria": acceptance_criteria,
        "non_goals": [] if non_goals is None else non_goals,
    }
    if write_set is not None:
        anchor_payload["write_set"] = write_set
    if execution_roster_intent is not None:
        anchor_payload["execution_roster_intent"] = execution_roster_intent
    anchor = normalize_semantic_anchor(anchor_payload)

    def _mutate(ledger: dict) -> dict:
        if key in ledger["plans"]:
            raise PlanCrossReviewEngineError("plan_already_exists")
        if supersedes_id is not None:
            prior = ledger["plans"].get(supersedes_id)
            if not isinstance(prior, dict):
                raise PlanCrossReviewEngineError("supersedes_plan_not_found")
            validate_state_transition(prior["state"], "superseded")
            prior["state"] = "superseded"
            prior["superseded_by"] = key
            prior["superseded_at"] = ts
        plan = {
            "plan_id": key,
            "state": "frozen",
            "anchor": anchor,
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "tainted_families": tainted,
            "required_seats": seats,
            "cross_review_mode": resolved_mode,
            "r1_submissions": [],
            "r2_submissions": [],
            "r1_bundle_sha256": None,
            "r2_seat_roster": None,
            "owner_resolutions": [],
            "approval_receipt_digest": None,
            "frozen_at": ts,
            "supersedes": supersedes_id,
            "superseded_by": None,
        }
        ledger["plans"][key] = plan
        return copy.deepcopy(plan)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def start_blind_round1(
    ledger_path: str | Path,
    *,
    plan_id: str,
    now_ts: int | None = None,
) -> dict:
    """Transition a frozen plan into blind R1 review."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        validate_state_transition(plan["state"], "r1_blind")
        plan["state"] = "r1_blind"
        plan["r1_started_at"] = ts
        return copy.deepcopy(plan)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def submit_r1_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    submission: dict,
    now_ts: int | None = None,
) -> dict:
    """Validate and append one blind R1 review submission."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r1_blind":
            raise PlanCrossReviewEngineError("plan_not_in_r1_blind")
        normalized = normalize_r1_submission(
            submission,
            expected_plan_sha256=plan["anchor"]["plan_sha256"],
            tainted_families=set(plan["tainted_families"]),
            existing_submissions=plan["r1_submissions"],
            required_seats=plan["required_seats"],
            reserved_finding_ids=_advisory_reserved_finding_ids(plan),
        )
        normalized["submitted_at"] = ts
        plan["r1_submissions"].append(normalized)
        return copy.deepcopy(normalized)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def seal_r1_and_start_r2(
    ledger_path: str | Path,
    *,
    plan_id: str,
    replacement_candidates: list[dict] | None = None,
    failed_seats: list[str] | None = None,
    role_min_tiers: dict[str, str] | None = None,
    now_ts: int | None = None,
) -> dict:
    """Seal the complete R1 bundle and start R2 if required by policy."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        key, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r1_blind":
            raise PlanCrossReviewEngineError("plan_not_in_r1_blind")
        submitted = {item["seat"] for item in plan["r1_submissions"]}
        missing = [seat for seat in plan["required_seats"] if seat not in submitted]
        if missing:
            raise PlanCrossReviewEngineError(
                "r1_seats_incomplete",
                f"missing R1 seats: {', '.join(missing)}",
            )
        bundle_sha = canonical_digest(
            sorted(plan["r1_submissions"], key=lambda item: item["seat"])
        )
        plan["r1_bundle_sha256"] = bundle_sha
        plan["r1_sealed_at"] = ts
        trigger_r2, reason = should_trigger_r2(
            plan["r1_submissions"], plan["cross_review_mode"]
        )
        if trigger_r2:
            validate_state_transition("r1_blind", "r2_cross")
            roster = _build_r2_seat_roster(
                plan,
                replacement_candidates=replacement_candidates,
                failed_seats=failed_seats,
                role_min_tiers=role_min_tiers,
            )
            plan["state"] = "r2_cross"
            plan["r2_seat_roster"] = roster
            return {
                "plan_id": key,
                "state": "r2_cross",
                "r1_bundle_sha256": bundle_sha,
                "r2_triggered": True,
                "trigger_reason": reason,
                "r2_seat_roster": copy.deepcopy(roster),
            }
        conv = evaluate_plan_convergence(plan)
        plan["r2_skipped_reason"] = reason
        return {
            "plan_id": key,
            "state": plan["state"],
            "r1_bundle_sha256": bundle_sha,
            "r2_triggered": False,
            "trigger_reason": reason,
            "convergence": conv,
        }

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result
