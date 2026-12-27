"""Layer 4: plan cross-review workflow engine and fail-closed approval gate.

The state-machine entry points live here; primitives, receipt/roster helpers and
the approval gate checker are re-exported from ``orchestration/`` submodules so
existing callers keep the exact same symbol identities.
"""

from __future__ import annotations

import copy
from pathlib import Path

from .capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from .orchestration.plan_review_gate_checker import (
    _blocked,
    _check_receipt_ledger,
    _family_set,
    _record_status_blocked,
    _validate_gate_advisory_seats,
    _validate_gate_formal_seats,
    _validate_gate_receipt,
    _validate_ledger_hash_bindings,
    _validate_record_formal_tiers,
    check_plan_approval_gate,
)
from .orchestration.plan_review_primitives import (
    PlanCrossReviewEngineError,
    _canonical_roster_tier_for_write,
    _formal_seat_tier_ok,
    _normalized_roster_tier,
    _normalize_required_seats,
    _normalize_tainted_families,
    _now_ts,
    _require_plan,
    _require_text,
    _resolve_freeze_cross_review_mode,
    _resolve_project_config_path,
    _validate_formal_submission_tiers,
    _validate_r2_roster_tiers,
    discover_project_config_for_plan_review,
    resolve_plan_cross_review_mode,
)
from .orchestration.plan_review_roster_and_receipt import (
    _advisory_reserved_finding_ids,
    _build_approval_receipt,
    _build_r2_seat_roster,
    _formal_finding_ids,
    _r1_roster_assignments,
    _receipt_advisory_seat_refs,
    _receipt_seat_refs,
    _roster_assignment,
    _validate_r2_roster_claim,
)
from .plan_cross_review_policy import (
    SEMANTIC_ANCHOR_SCHEMA,
    evaluate_plan_convergence,
    normalize_advisory_submission,
    normalize_r1_submission,
    normalize_r2_submission,
    normalize_semantic_anchor,
    round_visibility,
    select_cross_review_seats,
    should_trigger_r2,
    validate_state_transition,
)
from .store_locked_json import canonical_digest
from .store_plan_cross_review import (
    load_plan_review_ledger,
    mutate_plan_review_ledger,
    write_plan_approval_receipt,
)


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


def register_r2_replacement_seat(
    ledger_path: str | Path,
    plan_id: str,
    *,
    failed_seat: str,
    candidates: list[dict],
    role_min_tiers: dict[str, str] | None = None,
    now_ts: int | None = None,
) -> dict:
    """Authorize one R2 replacement seat and atomically update the roster."""
    seat = _require_text(failed_seat, "invalid_failed_seat")
    _now_ts(now_ts)
    if not isinstance(candidates, (list, tuple)):
        raise PlanCrossReviewEngineError("invalid_replacement_candidates")

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r2_cross":
            raise PlanCrossReviewEngineError("plan_not_in_r2_cross")
        roster = plan.get("r2_seat_roster")
        if not isinstance(roster, dict) or seat not in roster:
            raise PlanCrossReviewEngineError("r2_seat_roster_missing")
        assignments = [
            _roster_assignment(key, entry) for key, entry in roster.items()
        ]
        selected = select_cross_review_seats(
            assignments,
            list(candidates),
            tainted_families=set(plan["tainted_families"]),
            unavailable_seats={seat},
            min_tiers=role_min_tiers,
        )
        replacement = next(
            item for item in selected["seats"] if item["seat"] == seat)
        roster[seat] = {
            "seat": seat,
            "origin_family": replacement["origin_family"],
            "capability_tier": _canonical_roster_tier_for_write(
                replacement, strict_tier_s1=True),
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "replacement": True,
        }
        return copy.deepcopy(roster)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def submit_r2_cross_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    submission: dict,
    now_ts: int | None = None,
) -> dict:
    """Validate and append one R2 cross-review submission."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] != "r2_cross":
            raise PlanCrossReviewEngineError("plan_not_in_r2_cross")
        bundle_sha = plan.get("r1_bundle_sha256")
        if not isinstance(bundle_sha, str) or not bundle_sha.strip():
            raise PlanCrossReviewEngineError("r1_not_sealed")
        roster = plan.get("r2_seat_roster")
        if not isinstance(roster, dict):
            raise PlanCrossReviewEngineError("r2_seat_roster_missing")
        _validate_r2_roster_claim(roster, submission)
        known_finding_ids = {
            finding["finding_id"]: item["seat"]
            for item in plan["r1_submissions"]
            for finding in item.get("findings") or ()
        }
        r1_seat_owners = {
            item["seat"]: item["origin_family"]
            for item in plan["r1_submissions"]
        }
        normalized = normalize_r2_submission(
            submission,
            expected_plan_sha256=plan["anchor"]["plan_sha256"],
            expected_r1_bundle_sha256=bundle_sha,
            known_finding_ids=known_finding_ids,
            r1_seat_owners=r1_seat_owners,
            tainted_families=set(plan["tainted_families"]),
            existing_r2=plan["r2_submissions"],
            allowed_seats=plan["required_seats"],
            reserved_finding_ids=_advisory_reserved_finding_ids(plan),
        )
        _validate_r2_roster_claim(roster, normalized)
        normalized["submitted_at"] = ts
        plan["r2_submissions"].append(normalized)
        return copy.deepcopy(normalized)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def submit_advisory_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    submission: dict,
    now_ts: int | None = None,
) -> dict:
    """Validate and append one 0-vote advisory submission while plan is open."""
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        _, plan = _require_plan(ledger, plan_id)
        if plan["state"] not in ("frozen", "r1_blind", "r2_cross"):
            raise PlanCrossReviewEngineError("plan_not_open_for_advisory")
        normalized = normalize_advisory_submission(
            submission,
            expected_plan_sha256=plan["anchor"]["plan_sha256"],
            existing_advisory_submissions=plan.get("advisory_submissions") or [],
            existing_formal_finding_ids=_formal_finding_ids(plan),
            allowed_formal_seats=plan["required_seats"],
        )
        normalized["submitted_at"] = ts
        advisories = plan.setdefault("advisory_submissions", [])
        advisories.append(normalized)
        return copy.deepcopy(normalized)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def finalize_plan_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    receipt_path: str | Path | None = None,
    owner_resolutions: list[dict] | None = None,
    now_ts: int | None = None,
) -> dict:
    """Evaluate convergence, transition to terminal state, and emit receipt if approved."""
    ts = _now_ts(now_ts)
    if owner_resolutions is not None and (
        not isinstance(owner_resolutions, list)
        or not all(isinstance(item, dict) for item in owner_resolutions)
    ):
        raise PlanCrossReviewEngineError("invalid_owner_resolutions")
    if receipt_path is not None:
        if not isinstance(receipt_path, (str, Path)) or not str(receipt_path).strip():
            raise PlanCrossReviewEngineError("invalid_receipt_path")
        if Path(receipt_path).resolve() == Path(ledger_path).resolve():
            raise PlanCrossReviewEngineError("invalid_receipt_path")

    def _mutate(ledger: dict) -> dict:
        key, plan = _require_plan(ledger, plan_id)
        if plan["state"] not in ("r1_blind", "r2_cross"):
            if plan["state"] == "frozen":
                raise PlanCrossReviewEngineError("r1_not_sealed")
            raise PlanCrossReviewEngineError("invalid_state_transition")
        if not plan.get("r1_bundle_sha256"):
            raise PlanCrossReviewEngineError("r1_not_sealed")
        if plan["state"] == "r2_cross":
            submitted_r2 = {item["seat"] for item in plan["r2_submissions"]}
            missing_r2 = [seat for seat in plan["required_seats"] if seat not in submitted_r2]
            if missing_r2:
                raise PlanCrossReviewEngineError(
                    "r2_seats_incomplete",
                    f"missing R2 seats: {', '.join(missing_r2)}",
                )
        _validate_formal_submission_tiers(plan)
        _validate_r2_roster_tiers(plan)
        if owner_resolutions is not None:
            existing = plan.get("owner_resolutions")
            base = list(existing) if isinstance(existing, list) else []
            plan["owner_resolutions"] = base + copy.deepcopy(owner_resolutions)
        conv = evaluate_plan_convergence(plan)
        target_state = conv["converged_status"]
        validate_state_transition(plan["state"], target_state)
        plan["state"] = target_state
        plan["finalized_at"] = ts
        plan["convergence"] = conv
        receipt = None
        if target_state == "approved":
            receipt = _build_approval_receipt(key, plan, conv, ts)
            ledger["receipts"][key] = receipt
            plan["approval_receipt_digest"] = receipt["receipt_digest"]
        return {
            "plan_id": key,
            "state": plan["state"],
            "convergence": copy.deepcopy(conv),
            "receipt": copy.deepcopy(receipt) if receipt is not None else None,
        }

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    if result["receipt"] is not None and receipt_path is not None:
        write_plan_approval_receipt(receipt_path, result["receipt"])
    return result


def supersede_plan_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    superseded_by: str,
    now_ts: int | None = None,
) -> dict:
    """Transition a plan into superseded state and record its successor link."""
    next_plan_id = _require_text(superseded_by, "invalid_superseded_by")
    ts = _now_ts(now_ts)

    def _mutate(ledger: dict) -> dict:
        key, plan = _require_plan(ledger, plan_id)
        if next_plan_id == key:
            raise PlanCrossReviewEngineError("invalid_superseded_by")
        validate_state_transition(plan["state"], "superseded")
        plan["state"] = "superseded"
        plan["superseded_by"] = next_plan_id
        plan["superseded_at"] = ts
        return copy.deepcopy(plan)

    _, result = mutate_plan_review_ledger(ledger_path, _mutate)
    return result


def get_visible_plan_review(
    ledger_path: str | Path,
    *,
    plan_id: str,
    actor_role: str,
    actor_family: str | None = None,
    actor_seat: str | None = None,
) -> dict:
    """Return the fail-closed visibility projection for one plan review."""
    ledger = load_plan_review_ledger(ledger_path)
    _, plan = _require_plan(ledger, plan_id)
    return round_visibility(
        plan,
        actor_role=actor_role,
        actor_family=actor_family,
        actor_seat=actor_seat,
    )
