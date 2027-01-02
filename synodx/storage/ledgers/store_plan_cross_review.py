"""Layer 3: locked plan cross-review ledger and immutable approval receipt storage.

Imports only stdlib, ``store_locked_json`` and ``plan_cross_review_policy``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    CROSS_REVIEW_MODES,
    PLAN_APPROVAL_RECEIPT_SCHEMA,
    PLAN_STATES,
    VALID_ADVISORY_VERDICTS,
    PlanCrossReviewPolicyError,
    is_advisory_seat_role,
    reject_advisory_in_formal_seat,
)
from synodx.policy.plan_review.review_scope_cascade_rules import (
    validate_plan_scope_invariants,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    RoutineReviewScopePolicyError,
    VALID_REVIEW_DEPTHS,
    VALID_REVIEW_SCOPES,
    allowed_tiers_for_seat,
    resolve_record_role_min_tiers,
)
from synodx.runtime.io_primitives import HEX64_LOWER_RE
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_json,
    canonical_digest,
    locked_file,
)

from synodx.storage.ledgers.store_plan_cross_review_helpers import (
    PLAN_LEDGER_SCHEMA,
    PlanCrossReviewCorruptError,
    PlanCrossReviewLockError,
    _corrupt,
    _optional_link,
    _require_text,
    _require_text_list,
    _validate_owner_resolutions,
    _validate_plan_advisory_submissions,
    _validate_plan_anchor,
    _validate_plan_scope_fields,
    _validate_plan_submissions,
    _validate_r2_seat_roster,
    _validate_receipt_scope_and_invariants,
    empty_plan_review_ledger,
)

from synodx.storage.ledgers import (
    store_plan_cross_review_helpers as _store_plan_cross_review_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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
    scoped, role_min_tiers = _validate_plan_scope_fields(value)
    r1_subs, r2_subs = _validate_plan_submissions(
        value, anchor, tainted, required, r1_bundle)
    if (
        scoped
        or value.get("review_depth") is not None
        or value.get("min_formal_seats") is not None
        or bool(required)
    ):
        try:
            validate_plan_scope_invariants(
                review_scope=value.get("review_scope"),
                review_depth=value.get("review_depth"),
                min_formal_seats=value.get("min_formal_seats"),
                cross_review_mode=mode,
                required_seats=required,
                state=state,
                has_r2_roster=bool(value.get("r2_seat_roster")),
                has_r2_data=bool(r2_subs),
                validated_shortage="s1_review_decision" in value and scoped,
                role_min_tiers=role_min_tiers if scoped else None,
            )
        except RoutineReviewScopePolicyError as error:
            raise _corrupt(error.code) from error
    if state == "approved" and (scoped or len(required) == 1 or bool(r1_subs)):
        r1_names = [item["seat"] for item in r1_subs]
        if len(set(r1_names)) != len(r1_names) or set(r1_names) != set(required):
            raise _corrupt("plan_ledger_r1_seats_mismatch")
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
    if scoped:
        entry["effective_audit_role_min_tiers"] = dict(role_min_tiers)
    if "r1_bundle_sha256" in value:
        entry["r1_bundle_sha256"] = r1_bundle
    for field in ("supersedes", "superseded_by", "task_id"):
        link = _optional_link(value, field)
        if field in value:
            entry[field] = link
    if "owner_resolutions" in value:
        entry["owner_resolutions"] = _validate_owner_resolutions(value)
    if "r2_seat_roster" in value or (scoped and (state == "r2_cross" or bool(r2_subs))):
        entry["r2_seat_roster"] = _validate_r2_seat_roster(
            value, state, required,
            role_min_tiers=role_min_tiers, scoped=scoped, r2_subs=r2_subs,
        )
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


def _validate_receipt_advisory_seats(
    value: object, *, role_min_tiers: dict[str, str] | None = None,
) -> list[dict]:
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
        try:
            ver = resolve_item_taxonomy_version(item, default=1)
            norm_tier = normalize_capability_tier(item.get("capability_tier"), taxonomy_version=ver)
        except ValueError as error:
            raise _corrupt(code) from error
        if norm_tier not in allowed_tiers_for_seat(seat, role_min_tiers):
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
    if "task_id" in payload and payload.get("task_id") is not None:
        _require_text(payload.get("task_id"), "plan_receipt_invalid_task_id")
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
    required = None
    if "required_seats" in payload:
        required = payload.get("required_seats")
        if not isinstance(required, list) or any(
                not isinstance(seat, str) or not seat.strip()
                for seat in required):
            raise _corrupt("plan_receipt_invalid_required_seats")
        if len(set(required)) != len(required):
            raise _corrupt("plan_receipt_duplicate_required_seats")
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
    _validate_receipt_scope_and_invariants(
        payload,
        required=required,
        r1_seats=r1_seats,
        r2_seats=r2_seats,
        validate_advisory_fn=_validate_receipt_advisory_seats,
    )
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


def _validate_archived_plans(value: object, live_plans: dict) -> dict:
    if not isinstance(value, dict):
        raise _corrupt("plan_ledger_invalid_archived")
    out = {}
    for pid, meta in value.items():
        if (not isinstance(pid, str) or not pid.strip() or not isinstance(meta, dict)
                or meta.get("plan_id") != pid or meta.get("state") != "superseded"
                or not isinstance(meta.get("archive_sha256"), str)
                or not HEX64_LOWER_RE.fullmatch(meta["archive_sha256"])):
            raise _corrupt("plan_ledger_invalid_archived_entry")
        out[pid] = copy.deepcopy(meta)
    if set(out) & set(live_plans):
        raise _corrupt("plan_ledger_archived_overlap")
    return out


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
    result = {"schema": PLAN_LEDGER_SCHEMA, "plans": plans, "receipts": receipts}
    if "archived_plans" in payload:
        result["archived_plans"] = _validate_archived_plans(payload.get("archived_plans"), plans)
    return result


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


def write_immutable_json_receipt(path: str | Path, receipt: dict) -> dict:
    """Write an immutable JSON receipt under file lock; allow idempotent replay, reject digest conflicts."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(target, lock_error_factory=PlanCrossReviewLockError):
        if target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise PlanCrossReviewCorruptError("immutable_receipt_conflict") from exc
            if not isinstance(existing, dict) or existing.get("receipt_digest") != receipt.get("receipt_digest"):
                raise PlanCrossReviewCorruptError("immutable_receipt_conflict")
        atomic_write_json(target, receipt)
    return receipt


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


install_facade_bridge(__name__, (_store_plan_cross_review_helpers,))
