"""Layer 4: plan cross-review approval receipt builders and R2 roster helpers."""

from __future__ import annotations

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.plan_review.plan_cross_review_policy import PLAN_APPROVAL_RECEIPT_SCHEMA, VALID_ADVISORY_VERDICTS, select_cross_review_seats
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError, _canonical_roster_tier_for_write, _normalized_roster_tier, _require_text


def _receipt_seat_refs(submissions: list[dict]) -> list[dict]:
    by_seat = {}
    for item in submissions or ():
        if not isinstance(item, dict):
            continue
        seat, family = item.get("seat"), item.get("origin_family")
        if (isinstance(seat, str) and seat.strip()
                and isinstance(family, str) and family.strip()):
            by_seat[seat] = {"seat": seat, "origin_family": family.strip()}
    return [by_seat[seat] for seat in sorted(by_seat)]


def _receipt_advisory_seat_refs(submissions: list[dict]) -> list[dict]:
    by_seat = {}
    for item in submissions or ():
        if not isinstance(item, dict):
            continue
        seat, family = item.get("seat"), item.get("origin_family")
        verdict = item.get("verdict")
        if (isinstance(seat, str) and seat.strip()
                and isinstance(family, str) and family.strip()
                and verdict in VALID_ADVISORY_VERDICTS):
            by_seat[seat.strip()] = {
                "seat": seat.strip(),
                "origin_family": family.strip(),
                "capability_tier": "tier_s1",
                "voting_weight": 0,
                "advisory_only": True,
                "verdict": verdict,
            }
    return [by_seat[seat] for seat in sorted(by_seat)]


def _build_approval_receipt(key: str, plan: dict, conv: dict, ts: int) -> dict:
    anchor = plan["anchor"]
    body = {
        "schema": PLAN_APPROVAL_RECEIPT_SCHEMA,
        "plan_id": key,
        "plan_sha256": anchor["plan_sha256"],
        "base_commit": anchor["base_commit"],
        "anchor_digest": canonical_digest(anchor),
        "r1_bundle_sha256": plan["r1_bundle_sha256"],
        "cross_review_mode": plan["cross_review_mode"],
        "tainted_families": list(plan["tainted_families"]),
        "required_seats": list(plan["required_seats"]),
        "r1_seats": _receipt_seat_refs(plan["r1_submissions"]),
        "r2_seats": _receipt_seat_refs(plan["r2_submissions"]),
        "status": "approved",
        "open_blocker_ids": [],
        "consensus_findings": list(conv["consensus_findings"]),
        "disputed_findings": list(conv["disputed_findings"]),
        "finalized_at": ts,
    }
    if plan.get("advisory_submissions"):
        body["advisory_seats"] = _receipt_advisory_seat_refs(
            plan["advisory_submissions"])
    receipt = dict(body)
    receipt["receipt_digest"] = canonical_digest(body)
    return receipt


def _advisory_reserved_finding_ids(plan: dict) -> set[str]:
    ids = set()
    for item in plan.get("advisory_submissions") or ():
        if not isinstance(item, dict):
            continue
        for finding in item.get("findings") or ():
            if isinstance(finding, dict):
                fid = finding.get("finding_id")
                if isinstance(fid, str):
                    ids.add(fid)
    return ids


def _formal_finding_ids(plan: dict) -> set[str]:
    ids = set()
    for item in plan.get("r1_submissions") or ():
        if not isinstance(item, dict):
            continue
        for finding in item.get("findings") or ():
            if isinstance(finding, dict):
                fid = finding.get("finding_id")
                if isinstance(fid, str):
                    ids.add(fid)
    for item in plan.get("r2_submissions") or ():
        if not isinstance(item, dict):
            continue
        for key in ("new_findings", "findings"):
            for finding in item.get(key) or ():
                if isinstance(finding, dict):
                    fid = finding.get("finding_id")
                    if isinstance(fid, str):
                        ids.add(fid)
    return ids


def _roster_assignment(seat: str, entry: dict) -> dict:
    assignment = {
        "seat": seat,
        "origin_family": entry["origin_family"],
        "capability_tier": entry["capability_tier"],
    }
    if "tier_taxonomy_version" in entry:
        assignment["tier_taxonomy_version"] = entry["tier_taxonomy_version"]
    return assignment


def _r1_roster_assignments(plan: dict) -> list[dict]:
    by_seat = {}
    for submission in plan.get("r1_submissions") or ():
        if isinstance(submission, dict) and isinstance(submission.get("seat"), str):
            by_seat[submission["seat"]] = submission
    assignments = []
    for seat in plan.get("required_seats") or ():
        submission = by_seat.get(seat)
        if isinstance(submission, dict):
            assignments.append(_roster_assignment(seat, submission))
    return assignments


def _build_r2_seat_roster(plan: dict, replacement_candidates=None,
                           failed_seats=None, role_min_tiers=None) -> dict:
    failed = set()
    if failed_seats is not None:
        if (isinstance(failed_seats, str)
                or not isinstance(failed_seats, (list, tuple, set, frozenset))):
            raise PlanCrossReviewEngineError("invalid_failed_seats")
        failed = {_require_text(seat, "invalid_failed_seats") for seat in failed_seats}
    assignments = _r1_roster_assignments(plan)
    if failed or replacement_candidates is not None:
        if replacement_candidates is not None and not isinstance(
                replacement_candidates, (list, tuple)):
            raise PlanCrossReviewEngineError("invalid_replacement_candidates")
        selected = select_cross_review_seats(
            assignments,
            list(replacement_candidates or ()),
            tainted_families=set(plan["tainted_families"]),
            unavailable_seats=failed,
            min_tiers=role_min_tiers,
        )
        seats = selected["seats"]
    else:
        seats = assignments
    roster = {}
    for item in seats:
        seat = item["seat"]
        roster[seat] = {
            "seat": seat,
            "origin_family": item["origin_family"],
            "capability_tier": _canonical_roster_tier_for_write(
                item, strict_tier_s1=True),
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "replacement": bool(seat in failed if failed
                                else item.get("replacement") is True),
        }
    return roster


def _validate_r2_roster_claim(roster: dict, submission: dict) -> None:
    if not isinstance(submission, dict):
        return
    seat = submission.get("seat")
    if not isinstance(seat, str) or not seat.strip():
        return
    entry = roster.get(seat.strip())
    if not isinstance(entry, dict):
        raise PlanCrossReviewEngineError("r2_seat_roster_mismatch")
    family = submission.get("origin_family")
    roster_tier = _normalized_roster_tier(entry)
    submission_tier = _normalized_roster_tier(submission)
    replacement = submission.get("replacement") is True
    if (not isinstance(family, str)
            or family.strip() != entry.get("origin_family")
            or submission_tier is None
            or submission_tier != roster_tier
            or replacement != (entry.get("replacement") is True)):
        raise PlanCrossReviewEngineError("r2_seat_roster_mismatch")
