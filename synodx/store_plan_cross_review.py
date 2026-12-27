"""Layer 3: locked plan cross-review ledger and immutable approval receipt storage.

Imports only stdlib, ``store_locked_json`` and ``plan_cross_review_policy``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from .capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from .plan_cross_review_policy import (
    CROSS_REVIEW_MODES,
    PLAN_APPROVAL_RECEIPT_SCHEMA,
    PLAN_STATES,
    VALID_ADVISORY_VERDICTS,
    PlanCrossReviewPolicyError,
    is_advisory_seat_role,
    normalize_advisory_submission,
    normalize_owner_resolution,
    normalize_r1_submission,
    normalize_r2_submission,
    normalize_semantic_anchor,
    reject_advisory_in_formal_seat,
)
from .store_locked_json import atomic_write_json, canonical_digest, locked_file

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
    reserved = _advisory_reserved_finding_ids(plan)
    r1_normalized = []
    try:
        for item in r1_raw:
            r1_normalized.append(normalize_r1_submission(
                item,
                expected_plan_sha256=anchor["plan_sha256"],
                tainted_families=set(tainted),
                existing_submissions=r1_normalized,
                required_seats=required,
                reserved_finding_ids=reserved,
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
    formal_ids = _formal_finding_ids(r1, r2)
    normalized = []
    try:
        for item in raw:
            normalized.append(normalize_advisory_submission(
                item,
                expected_plan_sha256=anchor["plan_sha256"],
                existing_advisory_submissions=normalized,
                existing_formal_finding_ids=formal_ids,
                allowed_formal_seats=required,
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


def _validate_roster_entry(key: object, raw: object) -> dict:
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
    if normalized not in ("tier_s1", "tier_s2"):
        raise _corrupt(code)
    replacement = raw.get("replacement")
    if not isinstance(replacement, bool):
        raise _corrupt(code)
    entry = copy.deepcopy(raw)
    entry.update({
        "seat": key,
        "origin_family": family.strip(),
        "capability_tier": normalized,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "replacement": replacement,
    })
    return entry


def _validate_r2_seat_roster(value: dict, state: str,
                             required: list[str]) -> dict | None:
    if "r2_seat_roster" not in value:
        return None
    raw = value.get("r2_seat_roster")
    if raw is None:
        if state == "r2_cross":
            raise _corrupt("plan_ledger_missing_r2_seat_roster")
        return None
    if not isinstance(raw, dict) or set(raw) != set(required):
        raise _corrupt("plan_ledger_invalid_r2_seat_roster")
    roster = {key: _validate_roster_entry(key, entry)
              for key, entry in raw.items()}
    families = [entry["origin_family"] for entry in roster.values()]
    if len(set(families)) != len(families):
        raise _corrupt("plan_ledger_duplicate_roster_family")
    return roster


def _validate_plan_entry(key: object, value: object) -> dict:
    if not isinstance(key, str) or not key.strip() or not isinstance(value, dict):
        raise _corrupt("plan_ledger_invalid_plan")
    plan_id = _require_text(value.get("plan_id"), "plan_ledger_invalid_plan_id")
    if plan_id != key:
        raise _corrupt("plan_ledger_plan_id_mismatch")
    state = value.get("state")
    if not isinstance(state, str) or state not in PLAN_STATES:
        raise _corrupt("plan_ledger_invalid_state")
    anchor = _validate_plan_anchor(value.get("anchor"), plan_id)
    tainted = _require_text_list(
        value.get("tainted_families"), "plan_ledger_invalid_tainted_families")
    required = _require_text_list(
        value.get("required_seats"), "plan_ledger_invalid_required_seats")
    try:
        for seat in required:
            reject_advisory_in_formal_seat(seat)
    except PlanCrossReviewPolicyError as error:
        raise _corrupt("advisory_seat_forbidden_in_formal_quorum") from error
    if len(set(required)) != len(required):
        raise _corrupt("plan_ledger_duplicate_required_seats")
    mode = value.get("cross_review_mode")
    if not isinstance(mode, str) or mode not in CROSS_REVIEW_MODES:
        raise _corrupt("plan_ledger_invalid_cross_review_mode")
    r1_bundle = value.get("r1_bundle_sha256")
    if r1_bundle is not None and (not isinstance(r1_bundle, str) or not r1_bundle.strip()):
        raise _corrupt("plan_ledger_invalid_r1_bundle_sha256")
    r1_subs, r2_subs = _validate_plan_submissions(
        value, anchor, tainted, required, r1_bundle)
    entry = copy.deepcopy(value)
    entry.update({
        "plan_id": plan_id,
        "state": state,
        "anchor": anchor,
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "tainted_families": list(tainted),
        "required_seats": list(required),
        "cross_review_mode": mode,
        "r1_submissions": r1_subs,
        "r2_submissions": r2_subs,
    })
    if "r1_bundle_sha256" in value:
        entry["r1_bundle_sha256"] = r1_bundle
    for field in ("supersedes", "superseded_by"):
        link = _optional_link(value, field)
        if field in value:
            entry[field] = link
    if "owner_resolutions" in value:
        entry["owner_resolutions"] = _validate_owner_resolutions(value)
    if "r2_seat_roster" in value:
        entry["r2_seat_roster"] = _validate_r2_seat_roster(value, state, required)
    advisory = _validate_plan_advisory_submissions(
        value, anchor, required, r1_subs, r2_subs)
    if advisory is not None:
        entry["advisory_submissions"] = advisory
    return entry


def _validate_receipt_seats(value: object, code: str) -> list[dict]:
    if not isinstance(value, list):
        raise _corrupt(code)
    seats = []
    for item in value:
        if not isinstance(item, dict):
            raise _corrupt(code)
        seat = _require_text(item.get("seat"), code).strip()
        family = _require_text(item.get("origin_family"), code).strip()
        if family == "unknown":
            raise _corrupt(code)
        seats.append({**copy.deepcopy(item), "seat": seat, "origin_family": family})
    return seats


def _validate_receipt_advisory_seats(value: object) -> list[dict]:
    code = "plan_receipt_invalid_advisory_seats"
    if not isinstance(value, list):
        raise _corrupt(code)
    seats = []
    for item in value:
        if not isinstance(item, dict):
            raise _corrupt(code)
        seat = _require_text(item.get("seat"), code).strip()
        if not is_advisory_seat_role(seat):
            raise _corrupt(code)
        family = _require_text(item.get("origin_family"), code).strip()
        if family == "unknown":
            raise _corrupt(code)
        weight = item.get("voting_weight")
        if item.get("capability_tier") != "tier_s1":
            raise _corrupt(code)
        if type(weight) is not int or weight != 0:
            raise _corrupt(code)
        if item.get("advisory_only") is not True:
            raise _corrupt(code)
        if item.get("verdict") not in VALID_ADVISORY_VERDICTS:
            raise _corrupt(code)
        seats.append({**copy.deepcopy(item), "seat": seat, "origin_family": family})
    return seats


def _validate_receipt(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise _corrupt("plan_receipt_not_mapping")
    if payload.get("schema") != PLAN_APPROVAL_RECEIPT_SCHEMA:
        raise _corrupt("plan_receipt_invalid_schema")
    _require_text(payload.get("plan_id"), "plan_receipt_invalid_plan_id")
    _require_text(payload.get("plan_sha256"), "plan_receipt_invalid_plan_sha256")
    _require_text(payload.get("base_commit"), "plan_receipt_invalid_base_commit")
    if payload.get("status") != "approved":
        raise _corrupt("plan_receipt_not_approved")
    blockers = payload.get("open_blocker_ids")
    if not isinstance(blockers, list) or blockers != []:
        raise _corrupt("plan_receipt_open_blockers")
    tainted = _require_text_list(
        payload.get("tainted_families"), "tainted_family_overlap")
    r1_seats = _validate_receipt_seats(
        payload.get("r1_seats"), "plan_receipt_invalid_r1_seats")
    r2_seats = _validate_receipt_seats(
        payload.get("r2_seats"), "plan_receipt_invalid_r2_seats")
    if "required_seats" in payload:
        required = payload.get("required_seats")
        if not isinstance(required, list) or any(
                not isinstance(seat, str) or not seat.strip()
                for seat in required):
            raise _corrupt("plan_receipt_invalid_required_seats")
        try:
            for seat in required:
                reject_advisory_in_formal_seat(seat)
        except PlanCrossReviewPolicyError as error:
            raise _corrupt("advisory_seat_forbidden_in_formal_quorum") from error
    try:
        for item in list(r1_seats) + list(r2_seats):
            reject_advisory_in_formal_seat(item.get("seat"), item)
    except PlanCrossReviewPolicyError as error:
        raise _corrupt("advisory_seat_forbidden_in_formal_quorum") from error
    if "advisory_seats" in payload:
        _validate_receipt_advisory_seats(payload.get("advisory_seats"))
    seat_families = {item["origin_family"] for item in r1_seats + r2_seats}
    if seat_families & set(tainted):
        raise _corrupt("tainted_family_overlap")
    digest = _require_text(payload.get("receipt_digest"), "plan_receipt_missing_digest")
    body = {key: copy.deepcopy(value) for key, value in payload.items()
            if key != "receipt_digest"}
    if digest != canonical_digest(body):
        raise _corrupt("plan_receipt_digest_mismatch")
    return copy.deepcopy(payload)


def _validate_receipts(value: object) -> dict:
    if not isinstance(value, dict):
        raise _corrupt("plan_ledger_invalid_receipts")
    receipts = {}
    for key, receipt in value.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(receipt, dict):
            raise _corrupt("plan_ledger_invalid_receipts")
        if "schema" in receipt:
            if receipt.get("schema") != PLAN_APPROVAL_RECEIPT_SCHEMA:
                raise _corrupt("plan_ledger_invalid_receipt")
            receipts[key] = _validate_receipt(receipt)
        else:
            receipts[key] = copy.deepcopy(receipt)
    return receipts


def validate_plan_review_ledger(payload: object) -> dict:
    """Recursively validate the ledger and return a canonical copy."""
    if not isinstance(payload, dict):
        raise _corrupt("plan_ledger_not_mapping")
    if payload.get("schema") != PLAN_LEDGER_SCHEMA:
        raise _corrupt("plan_ledger_invalid_schema")
    plans_raw = payload.get("plans")
    if not isinstance(plans_raw, dict):
        raise _corrupt("plan_ledger_invalid_plans")
    plans = {
        key: _validate_plan_entry(key, value)
        for key, value in plans_raw.items()
    }
    receipts = _validate_receipts(payload.get("receipts"))
    return {"schema": PLAN_LEDGER_SCHEMA, "plans": plans, "receipts": receipts}


def load_plan_review_ledger(path: str | Path) -> dict:
    """Load and validate the ledger; missing file returns an empty ledger."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_plan_review_ledger()
    except (OSError, UnicodeError) as error:
        raise _corrupt("plan_review_ledger_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _corrupt("plan_review_ledger_invalid_json") from error
    return validate_plan_review_ledger(payload)


def save_plan_review_ledger(path: str | Path, ledger: dict) -> dict:
    """Validate, lock and atomically write the ledger."""
    validated = validate_plan_review_ledger(ledger)
    target = Path(path)
    with locked_file(target, lock_error_factory=PlanCrossReviewLockError):
        atomic_write_json(target, validated)
    return validated


def mutate_plan_review_ledger(path: str | Path, mutator) -> tuple[dict, object]:
    """Run one validated read-modify-write transaction under the file lock."""
    target = Path(path)
    with locked_file(target, lock_error_factory=PlanCrossReviewLockError):
        ledger = load_plan_review_ledger(target)
        result = mutator(ledger)
        validated = validate_plan_review_ledger(ledger)
        atomic_write_json(target, validated)
    return validated, result


def write_plan_approval_receipt(path: str | Path, receipt: dict) -> dict:
    """Write an immutable validated approval receipt, refusing digest conflicts."""
    validated = _validate_receipt(receipt)
    target = Path(path)
    with locked_file(target, lock_error_factory=PlanCrossReviewLockError):
        if target.exists():
            existing = load_plan_approval_receipt(target)
            if existing.get("receipt_digest") != validated.get("receipt_digest"):
                raise PlanCrossReviewCorruptError("immutable_receipt_conflict")
        atomic_write_json(target, validated)
    return validated


def load_plan_approval_receipt(path: str | Path) -> dict:
    """Load and validate an approval receipt, including its canonical digest."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise _corrupt("plan_receipt_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _corrupt("plan_receipt_invalid_json") from error
    return _validate_receipt(payload)