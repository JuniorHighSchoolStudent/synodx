"""Extracted submodule ``store_plan_cross_review_helpers`` from ``store_plan_cross_review.py``."""

from __future__ import annotations

import copy
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    PlanCrossReviewPolicyError,
    normalize_advisory_submission,
    normalize_owner_resolution,
    normalize_r1_submission,
    normalize_r2_submission,
    normalize_semantic_anchor,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    RoutineReviewScopePolicyError,
    VALID_REVIEW_DEPTHS,
    VALID_REVIEW_SCOPES,
    allowed_tiers_for_seat,
    resolve_record_role_min_tiers,
)


PLAN_LEDGER_SCHEMA = "plan-cross-review-ledger/1"


class PlanCrossReviewCorruptError(ValueError):
    """Ledger or receipt is unreadable, corrupt or violates the immutable contract."""

    code = "plan_review_ledger_corrupt"

    def __init__(self, message: str = "plan_review_ledger_corrupt") -> None:
        super().__init__(message)


class PlanCrossReviewLockError(OSError):
    """Lock acquisition failed; fail-closed without writing."""

    code = "plan_review_ledger_lock_failed"

    def __init__(self, message: str = "plan_review_ledger_lock_failed") -> None:
        super().__init__(message)


def _corrupt(code: str) -> PlanCrossReviewCorruptError:
    return PlanCrossReviewCorruptError(code)


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _corrupt(code)
    return value


def _require_text_list(value: object, code: str) -> list[str]:
    if not isinstance(value, list):
        raise _corrupt(code)
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _corrupt(code)
        out.append(item)
    return out


def empty_plan_review_ledger() -> dict:
    """Return an empty ledger skeleton."""
    return {"schema": PLAN_LEDGER_SCHEMA, "plans": {}, "receipts": {}}


def _validate_plan_anchor(value: object, plan_id: str) -> dict:
    try:
        anchor = normalize_semantic_anchor(value)
    except PlanCrossReviewPolicyError as error:
        raise _corrupt("plan_ledger_invalid_anchor") from error
    if anchor["plan_id"] != plan_id:
        raise _corrupt("plan_ledger_anchor_plan_id_mismatch")
    return anchor


def _advisory_reserved_finding_ids(plan: dict) -> set[str]:
    ids = set()
    raw = plan.get("advisory_submissions")
    if not isinstance(raw, list):
        return ids
    for item in raw:
        if not isinstance(item, dict):
            continue
        for finding in item.get("findings") or ():
            if isinstance(finding, dict):
                fid = finding.get("finding_id")
                if isinstance(fid, str):
                    ids.add(fid)
    return ids


def _validate_plan_submissions(plan: dict, anchor: dict, tainted: list[str],
                               required: list[str], r1_bundle: object):
    r1_raw = plan.get("r1_submissions")
    r2_raw = plan.get("r2_submissions")
    if not isinstance(r1_raw, list) or not isinstance(r2_raw, list):
        raise _corrupt("plan_ledger_invalid_submissions")
    try:
        role_min_tiers = resolve_record_role_min_tiers(plan)
    except RoutineReviewScopePolicyError as error:
        raise _corrupt("plan_ledger_invalid_review_scope") from error
    reserved = _advisory_reserved_finding_ids(plan)
    r1_normalized = []
    try:
        for item in r1_raw:
            seat_name = item.get("seat") if isinstance(item, dict) else ""
            r1_normalized.append(normalize_r1_submission(
                item,
                expected_plan_sha256=anchor["plan_sha256"],
                tainted_families=set(tainted),
                existing_submissions=r1_normalized,
                required_seats=required,
                reserved_finding_ids=reserved,
                allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), role_min_tiers),
                stamp_version=False,
            ))
    except PlanCrossReviewPolicyError as error:
        code = ("advisory_seat_forbidden_in_formal_quorum"
                if error.code == "advisory_seat_forbidden_in_formal_quorum"
                else "plan_ledger_invalid_r1_submission")
        raise _corrupt(code) from error
    r2_normalized = []
    if r2_raw:
        if not isinstance(r1_bundle, str) or not r1_bundle.strip():
            raise _corrupt("plan_ledger_missing_r1_bundle_digest")
        known_ids = set()
        for submission in r1_normalized:
            for finding in submission.get("findings") or []:
                known_ids.add(finding["finding_id"])
        seat_families = {
            submission["seat"]: submission["origin_family"]
            for submission in r1_normalized
        }
        try:
            for item in r2_raw:
                seat_name = item.get("seat") if isinstance(item, dict) else ""
                r2_normalized.append(normalize_r2_submission(
                    item,
                    expected_plan_sha256=anchor["plan_sha256"],
                    expected_r1_bundle_sha256=r1_bundle,
                    known_finding_ids=known_ids,
                    r1_seat_owners=seat_families,
                    tainted_families=set(tainted),
                    existing_r2=r2_normalized,
                    allowed_seats=required,
                    reserved_finding_ids=reserved,
                    allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), role_min_tiers),
                    stamp_version=False,
                ))
        except PlanCrossReviewPolicyError as error:
            code = ("advisory_seat_forbidden_in_formal_quorum"
                    if error.code == "advisory_seat_forbidden_in_formal_quorum"
                    else "plan_ledger_invalid_r2_submission")
            raise _corrupt(code) from error
    return r1_normalized, r2_normalized


def _formal_finding_ids(r1_normalized: list[dict],
                        r2_normalized: list[dict]) -> set[str]:
    ids = set()
    for submission in r1_normalized:
        for finding in submission.get("findings") or []:
            if isinstance(finding, dict) and isinstance(finding.get("finding_id"), str):
                ids.add(finding["finding_id"])
    for submission in r2_normalized:
        for key in ("new_findings", "findings"):
            for finding in submission.get(key) or []:
                if (isinstance(finding, dict)
                        and isinstance(finding.get("finding_id"), str)):
                    ids.add(finding["finding_id"])
    return ids


def _validate_plan_advisory_submissions(plan: dict, anchor: dict,
                                        required: list[str], r1: list[dict],
                                        r2: list[dict]):
    if "advisory_submissions" not in plan:
        return None
    raw = plan.get("advisory_submissions")
    if not isinstance(raw, list):
        raise _corrupt("plan_ledger_invalid_advisory_submissions")
    try:
        role_min_tiers = resolve_record_role_min_tiers(plan)
    except RoutineReviewScopePolicyError as error:
        raise _corrupt("plan_ledger_invalid_review_scope") from error
    formal_ids = _formal_finding_ids(r1, r2)
    normalized = []
    try:
        for item in raw:
            seat_name = item.get("seat") if isinstance(item, dict) else ""
            normalized.append(normalize_advisory_submission(
                item,
                expected_plan_sha256=anchor["plan_sha256"],
                existing_advisory_submissions=normalized,
                existing_formal_finding_ids=formal_ids,
                allowed_formal_seats=required,
                allowed_tiers=allowed_tiers_for_seat(str(seat_name or ""), role_min_tiers),
            ))
    except PlanCrossReviewPolicyError as error:
        raise _corrupt("plan_ledger_invalid_advisory_submission") from error
    return normalized


def _optional_link(plan: dict, field: str):
    if field not in plan:
        return None
    value = plan.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _corrupt(f"plan_ledger_invalid_{field}")
    return value


def _validate_owner_resolutions(value: dict) -> list[dict]:
    raw = value.get("owner_resolutions")
    if not isinstance(raw, list):
        raise _corrupt("plan_ledger_invalid_owner_resolutions")
    normalized = []
    try:
        for item in raw:
            normalized.append(normalize_owner_resolution(item))
    except PlanCrossReviewPolicyError as error:
        raise _corrupt("plan_ledger_invalid_owner_resolutions") from error
    return normalized


def _validate_plan_scope_fields(value: dict) -> tuple[bool, dict[str, str]]:
    if "review_depth" in value and value.get("review_depth") is not None:
        if not isinstance(value.get("review_depth"), str) or value.get("review_depth") not in VALID_REVIEW_DEPTHS:
            raise _corrupt("plan_ledger_invalid_review_depth")
    if "min_formal_seats" in value and value.get("min_formal_seats") is not None:
        if type(value.get("min_formal_seats")) is not int or value.get("min_formal_seats") < 1:
            raise _corrupt("plan_ledger_invalid_min_formal_seats")
    if "escalated_to_major" in value and type(value.get("escalated_to_major")) is not bool:
        raise _corrupt("plan_ledger_invalid_review_scope")
    if "review_scope" not in value or value.get("review_scope") is None:
        return False, {"REVIEW": "tier_s1", "SUP": "tier_s1"}
    scope = value.get("review_scope")
    if not isinstance(scope, str) or scope not in VALID_REVIEW_SCOPES:
        raise _corrupt("plan_ledger_invalid_review_scope")
    req_scope = value.get("requested_review_scope")
    if req_scope is not None and (not isinstance(req_scope, str) or req_scope not in VALID_REVIEW_SCOPES):
        raise _corrupt("plan_ledger_invalid_review_scope")
    if "escalated_from_routine" in value and type(value.get("escalated_from_routine")) is not bool:
        raise _corrupt("plan_ledger_invalid_review_scope")
    esc_reason = value.get("escalation_reason")
    if esc_reason is not None and (not isinstance(esc_reason, str) or not esc_reason.strip()):
        raise _corrupt("plan_ledger_invalid_review_scope")
    try:
        role_min_tiers = resolve_record_role_min_tiers(value)
    except RoutineReviewScopePolicyError as error:
        raise _corrupt("plan_ledger_invalid_review_scope") from error
    if scope == "major" and role_min_tiers != {"REVIEW": "tier_s1", "SUP": "tier_s1"}:
        raise _corrupt("plan_ledger_invalid_review_scope")
    return True, role_min_tiers


def _validate_receipt_scope_and_invariants(
    payload: dict,
    *,
    required: list[str] | None,
    r1_seats: list[dict],
    r2_seats: list[dict],
    validate_advisory_fn,
) -> dict[str, str]:
    from synodx.policy.plan_review.review_scope_cascade_rules import validate_plan_scope_invariants

    r1_names = [item["seat"] for item in r1_seats]
    if len(set(r1_names)) != len(r1_names):
        raise _corrupt("plan_receipt_duplicate_r1_seats")
    r2_names = [item["seat"] for item in r2_seats]
    if len(set(r2_names)) != len(r2_names):
        raise _corrupt("plan_receipt_duplicate_r2_seats")
    if required is not None and set(r1_names) != set(required):
        raise _corrupt("plan_receipt_r1_seats_mismatch")
    if "review_scope" in payload and payload.get("review_scope") is not None:
        if payload.get("review_scope") not in VALID_REVIEW_SCOPES:
            raise _corrupt("plan_receipt_invalid_review_scope")
    if "review_depth" in payload and payload.get("review_depth") is not None:
        if not isinstance(payload.get("review_depth"), str) or payload.get("review_depth") not in VALID_REVIEW_DEPTHS:
            raise _corrupt("plan_receipt_invalid_review_depth")
    if "min_formal_seats" in payload and payload.get("min_formal_seats") is not None:
        if type(payload.get("min_formal_seats")) is not int or payload.get("min_formal_seats") < 1:
            raise _corrupt("plan_receipt_invalid_min_formal_seats")
    if "escalated_to_major" in payload and type(payload.get("escalated_to_major")) is not bool:
        raise _corrupt("plan_receipt_invalid_review_scope")
    try:
        role_min_tiers = resolve_record_role_min_tiers(payload)
    except RoutineReviewScopePolicyError as error:
        raise _corrupt("plan_receipt_invalid_review_scope") from error
    if "advisory_seats" in payload:
        validate_advisory_fn(payload.get("advisory_seats"), role_min_tiers=role_min_tiers)
    if (
        required is not None
        or payload.get("review_scope") is not None
        or payload.get("review_depth") is not None
        or payload.get("min_formal_seats") is not None
    ):
        try:
            validate_plan_scope_invariants(
                review_scope=payload.get("review_scope"),
                review_depth=payload.get("review_depth"),
                min_formal_seats=payload.get("min_formal_seats"),
                cross_review_mode=payload.get("cross_review_mode") or "on_disagreement",
                required_seats=required if required is not None else r1_names,
                has_r2_data=bool(r2_seats),
                role_min_tiers=role_min_tiers if payload.get("review_scope") is not None else None,
            )
        except RoutineReviewScopePolicyError as error:
            raise _corrupt(error.code) from error
    return role_min_tiers


def _validate_roster_entry(
    key: object, raw: object, *, role_min_tiers: dict[str, str] | None = None, scoped: bool = False,
) -> dict:
    code = "plan_ledger_invalid_r2_seat_roster"
    if not isinstance(key, str) or not key.strip() or not isinstance(raw, dict):
        raise _corrupt(code)
    if raw.get("seat") != key:
        raise _corrupt(code)
    family = raw.get("origin_family")
    if not isinstance(family, str) or not family.strip() or family.strip() == "unknown":
        raise _corrupt(code)
    tier = raw.get("capability_tier")
    try:
        version = resolve_item_taxonomy_version(raw, default=1)
        normalized = normalize_capability_tier(tier, taxonomy_version=version)
    except ValueError as error:
        raise _corrupt("tier_taxonomy_version_invalid") from error
    allowed = allowed_tiers_for_seat(key, role_min_tiers) if scoped else ("tier_s1", "tier_s2")
    if normalized not in allowed:
        raise _corrupt(code)
    replacement = raw.get("replacement")
    if not isinstance(replacement, bool):
        raise _corrupt(code)
    actor_id = raw.get("actor_id")
    if scoped and (not isinstance(actor_id, str) or not actor_id.strip()):
        raise _corrupt(code)
    entry = copy.deepcopy(raw)
    entry.update({
        "seat": key,
        "origin_family": family.strip(),
        "capability_tier": normalized,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "replacement": replacement,
    })
    if isinstance(actor_id, str) and actor_id.strip():
        entry["actor_id"] = actor_id.strip()
    return entry


def _validate_r2_seat_roster(
    value: dict, state: str, required: list[str], *,
    role_min_tiers: dict[str, str] | None = None, scoped: bool = False,
    r2_subs: list[dict] | None = None,
) -> dict | None:
    need_roster = state == "r2_cross" or (scoped and bool(r2_subs))
    if "r2_seat_roster" not in value:
        if scoped and need_roster:
            raise _corrupt("plan_ledger_missing_r2_seat_roster")
        return None
    raw = value.get("r2_seat_roster")
    if raw is None:
        if need_roster:
            raise _corrupt("plan_ledger_missing_r2_seat_roster")
        return None
    if not isinstance(raw, dict) or set(raw) != set(required):
        raise _corrupt("plan_ledger_invalid_r2_seat_roster")
    roster = {
        key: _validate_roster_entry(key, entry, role_min_tiers=role_min_tiers, scoped=scoped)
        for key, entry in raw.items()
    }
    families = [entry["origin_family"] for entry in roster.values()]
    if len(set(families)) != len(families):
        raise _corrupt("plan_ledger_duplicate_roster_family")
    if scoped and r2_subs:
        for sub in r2_subs:
            seat = sub.get("seat")
            expected = roster.get(seat)
            sub_actor = sub.get("actor_id")
            if (not isinstance(expected, dict)
                    or not isinstance(sub_actor, str) or not sub_actor.strip()
                    or sub_actor.strip() != expected.get("actor_id")
                    or sub.get("origin_family") != expected.get("origin_family")
                    or sub.get("capability_tier") != expected.get("capability_tier")
                    or bool(sub.get("replacement") is True) != bool(expected.get("replacement"))):
                raise _corrupt("plan_ledger_r2_roster_mismatch")
    return roster
