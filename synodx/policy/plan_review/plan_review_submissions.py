"""Layer 2: semantic anchor, blind R1, advisory and R2-trigger submission policy."""

from __future__ import annotations

import copy

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.plan_review.plan_review_policy_primitives import _AUDITOR_TIERS, _HEX40, _HEX64, _ROSTER_INTENT_DECLARERS, CROSS_REVIEW_MODES, SEMANTIC_ANCHOR_SCHEMA, VALID_ADVISORY_VERDICTS, VALID_VERDICTS, _fail, _record_audit_tier, _require_hex, _require_string_list, _require_text, _require_text_list, is_advisory_seat_role, normalize_finding, reject_advisory_in_formal_seat


def _normalize_roster_intent(value: object, code: str) -> dict:
    if not isinstance(value, dict):
        _fail(code)
    declared_by = value.get("declared_by")
    if declared_by not in _ROSTER_INTENT_DECLARERS:
        _fail(code)
    profiles_raw = value.get("preferred_profiles", [])
    if not isinstance(profiles_raw, list):
        _fail(code)
    profiles = []
    for item in profiles_raw:
        if not isinstance(item, str) or not item.strip():
            _fail(code)
        profiles.append(item.strip())
    cost_preference = value.get("cost_preference")
    if cost_preference is not None and not isinstance(cost_preference, str):
        _fail(code)
    notes = value.get("notes")
    if notes is not None and not isinstance(notes, str):
        _fail(code)
    return {
        "declared_by": declared_by,
        "preferred_profiles": profiles,
        "cost_preference": cost_preference,
        "notes": notes,
    }


def normalize_semantic_anchor(anchor: dict) -> dict:
    """Validate and canonicalize the immutable semantic anchor."""
    if not isinstance(anchor, dict):
        _fail("invalid_semantic_anchor")
    if "schema" in anchor:
        schema = anchor.get("schema")
    elif "schema_version" in anchor:
        schema = anchor.get("schema_version")
    else:
        schema = SEMANTIC_ANCHOR_SCHEMA
    if schema != SEMANTIC_ANCHOR_SCHEMA:
        _fail("invalid_semantic_anchor_schema")
    plan_id = _require_text(anchor.get("plan_id"), "invalid_semantic_anchor_plan_id")
    plan_sha = _require_hex(
        anchor.get("plan_sha256"), _HEX64, "invalid_semantic_anchor_plan_sha256")
    base_commit = _require_hex(
        anchor.get("base_commit"), _HEX40, "invalid_semantic_anchor_base_commit")
    goal_digest = _require_text(
        anchor.get("goal_digest"), "invalid_semantic_anchor_goal_digest")
    criteria = _require_text_list(
        anchor.get("acceptance_criteria"),
        "invalid_semantic_anchor_acceptance_criteria", allow_empty=False)
    non_goals = _require_string_list(
        anchor.get("non_goals", []), "invalid_semantic_anchor_non_goals")
    result = {
        "schema": SEMANTIC_ANCHOR_SCHEMA,
        "plan_id": plan_id,
        "plan_sha256": plan_sha,
        "base_commit": base_commit,
        "goal_digest": goal_digest,
        "acceptance_criteria": criteria,
        "non_goals": non_goals,
    }
    if "write_set" in anchor and anchor.get("write_set") is not None:
        result["write_set"] = _require_text_list(
            anchor.get("write_set"),
            "invalid_semantic_anchor_write_set", allow_empty=True)
    if ("execution_roster_intent" in anchor
            and anchor.get("execution_roster_intent") is not None):
        result["execution_roster_intent"] = _normalize_roster_intent(
            anchor.get("execution_roster_intent"),
            "invalid_semantic_anchor_execution_roster_intent")
    return result


def normalize_r1_submission(submission: dict, *, expected_plan_sha256: str,
                            tainted_families: set[str] | frozenset[str],
                            existing_submissions: list[dict],
                            required_seats: tuple[str, ...] | list[str],
                            reserved_finding_ids: set[str] | frozenset[str] = (),
                            allowed_tiers: tuple[str, ...] | list[str] = _AUDITOR_TIERS,
                            stamp_version: bool = True) -> dict:
    """Validate one blind R1 submission against quorum and taint policy."""
    if not isinstance(submission, dict):
        _fail("invalid_r1_submission")
    seat = _require_text(submission.get("seat"), "invalid_seat")
    reject_advisory_in_formal_seat(seat, submission)
    allowed = tuple(required_seats or ())
    if seat not in allowed:
        _fail("invalid_seat")
    tier = _record_audit_tier(submission)
    tier_set = tuple(allowed_tiers or _AUDITOR_TIERS)
    if tier not in tier_set:
        _fail("insufficient_auditor_capability_tier")
    family = _require_text(submission.get("origin_family"), "invalid_origin_family")
    if family == "unknown":
        _fail("invalid_origin_family")
    actor_id = _require_text(submission.get("actor_id"), "invalid_actor_id")
    if submission.get("plan_sha256") != expected_plan_sha256:
        _fail("stale_plan_digest")
    verdict = submission.get("verdict")
    if verdict not in VALID_VERDICTS:
        _fail("invalid_verdict")
    if family in set(tainted_families or ()):
        _fail("tainted_author_origin")
    existing = list(existing_submissions or ())
    for other in existing:
        if not isinstance(other, dict):
            _fail("invalid_existing_submission")
        if other.get("seat") == seat:
            _fail("duplicate_seat_submission")
    for other in existing:
        if other.get("seat") != seat and other.get("origin_family") == family:
            _fail("sibling_family_collision")
    raw_findings = submission.get("findings", [])
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        _fail("invalid_findings")
    findings = [normalize_finding(item) for item in raw_findings]
    seen_ids = set(reserved_finding_ids or ())
    for other in existing:
        for existing_finding in other.get("findings") or ():
            if isinstance(existing_finding, dict):
                fid = existing_finding.get("finding_id")
                if isinstance(fid, str):
                    seen_ids.add(fid)
    for finding in findings:
        if finding["finding_id"] in seen_ids:
            _fail("duplicate_finding_id")
        seen_ids.add(finding["finding_id"])
    result = copy.deepcopy(submission)
    result.update({
        "seat": seat,
        "origin_family": family,
        "actor_id": actor_id,
        "capability_tier": tier,
        "plan_sha256": submission.get("plan_sha256"),
        "verdict": verdict,
        "findings": findings,
    })
    if stamp_version:
        result["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return result


def normalize_advisory_submission(
    submission: dict,
    *,
    expected_plan_sha256: str,
    existing_advisory_submissions: list[dict],
    existing_formal_finding_ids: set[str] | frozenset[str] = (),
    allowed_formal_seats: tuple[str, ...] | list[str] | set[str] | frozenset[str] = (),
    allowed_tiers: tuple[str, ...] | list[str] = _AUDITOR_TIERS,
) -> dict:
    """Validate one 0-vote advisory submission without formal quorum authority."""
    if not isinstance(submission, dict):
        _fail("invalid_advisory_submission")
    seat = _require_text(submission.get("seat"), "invalid_advisory_seat")
    formal_seats = {str(item).strip() for item in (allowed_formal_seats or ())}
    if not is_advisory_seat_role(seat) or seat in formal_seats:
        _fail("invalid_advisory_seat")
    tier = _record_audit_tier(submission)
    if tier not in tuple(allowed_tiers or _AUDITOR_TIERS):
        _fail("insufficient_advisory_capability_tier")
    family = _require_text(submission.get("origin_family"), "invalid_origin_family")
    if family == "unknown":
        _fail("invalid_origin_family")
    actor_id = _require_text(submission.get("actor_id"), "invalid_actor_id")
    if submission.get("plan_sha256") != expected_plan_sha256:
        _fail("stale_plan_digest")
    verdict = submission.get("verdict")
    if verdict not in VALID_ADVISORY_VERDICTS:
        _fail("invalid_advisory_verdict")
    weight = submission.get("voting_weight", 0)
    if type(weight) is not int or weight != 0:
        _fail("invalid_advisory_voting_weight")
    advisory_only = submission.get("advisory_only", True)
    if advisory_only is not True:
        _fail("invalid_advisory_only_flag")
    existing = list(existing_advisory_submissions or ())
    for other in existing:
        if not isinstance(other, dict):
            _fail("invalid_existing_advisory_submission")
        if other.get("seat") == seat:
            _fail("duplicate_advisory_seat_submission")
    raw_findings = submission.get("findings", [])
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        _fail("invalid_findings")
    findings = [normalize_finding(item) for item in raw_findings]
    seen_ids = set(existing_formal_finding_ids or ())
    for other in existing:
        for existing_finding in other.get("findings") or ():
            if isinstance(existing_finding, dict):
                fid = existing_finding.get("finding_id")
                if isinstance(fid, str):
                    seen_ids.add(fid)
    for finding in findings:
        if finding["finding_id"] in seen_ids:
            _fail("duplicate_finding_id")
        seen_ids.add(finding["finding_id"])
    result = copy.deepcopy(submission)
    result.update({
        "seat": seat,
        "origin_family": family,
        "actor_id": actor_id,
        "capability_tier": tier,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "plan_sha256": submission.get("plan_sha256"),
        "verdict": verdict,
        "voting_weight": 0,
        "advisory_only": True,
        "findings": findings,
    })
    for field in ("disposition", "host_attestation_ref", "raw_receipt_sha256"):
        if field in submission:
            result[field] = _require_text(
                submission.get(field), f"invalid_advisory_{field}")
    return result


def should_trigger_r2(r1_submissions: list[dict],
                      cross_review_mode: str) -> tuple[bool, str]:
    """Decide whether an R2 cross-review round is required by policy."""
    if cross_review_mode not in CROSS_REVIEW_MODES:
        _fail("invalid_cross_review_mode")
    if cross_review_mode == "off":
        return False, "mode_off"
    if cross_review_mode == "always":
        return True, "mode_always"
    submissions = list(r1_submissions or ())
    verdicts = [s.get("verdict") for s in submissions if isinstance(s, dict)]
    if len(set(verdicts)) > 1 or any(verdict != "PASS" for verdict in verdicts):
        return True, "disagreement_or_high_severity"
    for submission in submissions:
        if not isinstance(submission, dict):
            continue
        for finding in submission.get("findings") or ():
            if isinstance(finding, dict) and finding.get("severity") in ("Blocker", "Major"):
                return True, "disagreement_or_high_severity"
    return False, "unanimous_clean_r1"
