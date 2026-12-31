"""Layer 4: fail-closed plan approval gate checker and ledger/receipt validators."""

from __future__ import annotations

from collections.abc import Mapping
import copy
from pathlib import Path

from synodx.policy.plan_review.plan_cross_review_policy import PLAN_APPROVAL_RECEIPT_SCHEMA, VALID_ADVISORY_VERDICTS, is_advisory_seat_role
from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat, resolve_record_role_min_tiers
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import PlanCrossReviewCorruptError, PlanCrossReviewLockError, load_plan_approval_receipt, load_plan_review_ledger
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError, _formal_seat_tier_ok, _normalized_roster_tier, _validate_formal_submission_tiers, _validate_r2_roster_tiers
from synodx.orchestration.plan_review.plan_review_roster_and_receipt import _check_plan_record_bindings_extra
from synodx.orchestration.plan_review.plan_review_scope_binding import validate_gate_project_binding


def _blocked(reason: str, plan_id: str | None = None) -> dict:
    return {"ok": False, "code": "blocked_by_plan_review", "reason": reason, "plan_id": plan_id}


def _family_set(value: object) -> set[str] | None:
    if value is None:
        return set()
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        return None
    result = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        result.add(item.strip())
    return result


def _record_status_blocked(record: dict, plan_id: str,
                           receipt_digest: str) -> dict | None:
    if (record.get("state") != "approved"
            or record.get("superseded_by") is not None
            or record.get("approval_receipt_digest") != receipt_digest):
        return _blocked("plan_superseded_or_not_approved", plan_id)
    return None


def _validate_record_formal_tiers(record: dict, plan_id: str) -> dict | None:
    try:
        _validate_formal_submission_tiers(record)
        _validate_r2_roster_tiers(record)
    except PlanCrossReviewEngineError as exc:
        return _blocked(exc.code, plan_id)
    return None


def _validate_ledger_hash_bindings(
    record: dict, receipt: dict, plan_id: str
) -> dict | None:
    """Preserve anchor and R1 bundle digest bindings against a tampered ledger."""
    subs = record.get("r1_submissions")
    if isinstance(subs, list) and all(isinstance(s, dict) for s in subs):
        expected_bundle = canonical_digest(
            sorted(subs, key=lambda item: item.get("seat") or ""))
        recorded_bundle = record.get("r1_bundle_sha256")
        receipt_bundle = receipt.get("r1_bundle_sha256")
        if ((recorded_bundle is not None and recorded_bundle != expected_bundle)
                or (receipt_bundle is not None
                    and receipt_bundle != expected_bundle)):
            return _blocked("r1_bundle_digest_mismatch", plan_id)
    anchor = record.get("anchor")
    anchor_digest = receipt.get("anchor_digest")
    if (isinstance(anchor, dict) and anchor_digest is not None
            and anchor_digest != canonical_digest(anchor)):
        return _blocked("anchor_digest_mismatch", plan_id)
    binding = receipt.get("domain_role_binding")
    if isinstance(binding, dict) and binding:
        from synodx.policy.config.domain_role_pack_policy import canonical_domain_role_binding_digest
        expected = receipt.get("domain_role_binding_digest")
        if expected is not None and expected != canonical_domain_role_binding_digest(binding):
            return _blocked("domain_role_binding_digest_mismatch", plan_id)
    return None


def _validate_gate_formal_seats(receipt: dict, pid: str | None):
    required = receipt.get("required_seats")
    if required is not None:
        if not isinstance(required, list):
            return None, _blocked("tainted_family_overlap", pid)
        for item in required:
            seat = item.get("seat") if isinstance(item, dict) else item
            if not isinstance(seat, str) or not seat.strip():
                return None, _blocked("tainted_family_overlap", pid)
            if is_advisory_seat_role(seat) or (isinstance(item, dict) and (
                    item.get("advisory_only") is True
                    or (type(item.get("voting_weight")) is int
                        and item.get("voting_weight") == 0))):
                return None, _blocked("advisory_seat_forbidden_in_formal_quorum", pid)
    r1_seats, r2_seats = receipt.get("r1_seats"), receipt.get("r2_seats")
    if not isinstance(r1_seats, list) or not isinstance(r2_seats, list):
        return None, _blocked("tainted_family_overlap", pid)
    seat_families = set()
    role_min_tiers = resolve_record_role_min_tiers(receipt)
    for item in list(r1_seats) + list(r2_seats):
        if (not isinstance(item, dict)
                or not isinstance(item.get("origin_family"), str)
                or not item["origin_family"].strip()):
            return None, _blocked("tainted_family_overlap", pid)
        weight = item.get("voting_weight")
        if (is_advisory_seat_role(item.get("seat"))
                or item.get("advisory_only") is True
                or (type(weight) is int and weight == 0)):
            return None, _blocked("advisory_seat_forbidden_in_formal_quorum", pid)
        allowed = allowed_tiers_for_seat(str(item.get("seat") or ""), role_min_tiers)
        if not _formal_seat_tier_ok(item, allowed_tiers=allowed):
            return None, _blocked("formal_seat_tier_not_s1", pid)
        seat_families.add(item["origin_family"].strip())
    return seat_families, None


def _validate_gate_advisory_seats(receipt: dict, pid: str | None) -> dict | None:
    if "advisory_seats" not in receipt:
        return None
    value = receipt.get("advisory_seats")
    if not isinstance(value, list):
        return _blocked("plan_receipt_invalid_advisory_seats", pid)
    role_min_tiers = resolve_record_role_min_tiers(receipt)
    for item in value:
        if not isinstance(item, dict):
            return _blocked("plan_receipt_invalid_advisory_seats", pid)
        seat = item.get("seat")
        family = item.get("origin_family")
        weight = item.get("voting_weight")
        try:
            norm_tier = _normalized_roster_tier(item)
        except PlanCrossReviewEngineError:
            return _blocked("plan_receipt_invalid_advisory_seats", pid)
        if (not is_advisory_seat_role(seat)
                or not isinstance(family, str) or not family.strip()
                or family.strip() == "unknown"
                or norm_tier not in allowed_tiers_for_seat(str(seat or ""), role_min_tiers)
                or type(weight) is not int or weight != 0
                or item.get("advisory_only") is not True
                or item.get("verdict") not in VALID_ADVISORY_VERDICTS):
            return _blocked("plan_receipt_invalid_advisory_seats", pid)
    return None


def _validate_gate_receipt(
    receipt: object,
    *,
    fallback_plan_id: str | None,
    expected_plan_id: str | None,
    expected_plan_sha256: str | None,
    expected_base_commit: str | None,
    expected_tainted_families: object = None,
    expected_audit_families: object = None,
) -> dict:
    if not isinstance(receipt, dict):
        return _blocked("plan_receipt_not_mapping", fallback_plan_id)
    rec_pid = receipt.get("plan_id")
    pid = rec_pid if isinstance(rec_pid, str) and rec_pid.strip() else fallback_plan_id
    if receipt.get("schema") != PLAN_APPROVAL_RECEIPT_SCHEMA:
        return _blocked("plan_receipt_invalid_schema", pid)
    if not isinstance(rec_pid, str) or not rec_pid.strip():
        return _blocked("plan_receipt_invalid_plan_id", pid)
    if expected_plan_id is not None and rec_pid != expected_plan_id:
        return _blocked("plan_id_mismatch", pid)
    if receipt.get("status") != "approved":
        return _blocked("plan_receipt_not_approved", pid)
    blockers = receipt.get("open_blocker_ids")
    if not isinstance(blockers, list) or blockers:
        return _blocked("plan_receipt_open_blockers", pid)
    plan_sha = receipt.get("plan_sha256")
    base_commit = receipt.get("base_commit")
    digest = receipt.get("receipt_digest")
    if not isinstance(plan_sha, str) or not plan_sha.strip():
        return _blocked("plan_receipt_invalid_plan_sha256", pid)
    if not isinstance(base_commit, str) or not base_commit.strip():
        return _blocked("plan_receipt_invalid_base_commit", pid)
    if not isinstance(digest, str) or not digest.strip():
        return _blocked("plan_receipt_missing_digest", pid)
    body = {k: copy.deepcopy(v) for k, v in receipt.items() if k != "receipt_digest"}
    if digest != canonical_digest(body):
        return _blocked("plan_receipt_digest_mismatch", pid)
    tainted = receipt.get("tainted_families")
    if (not isinstance(tainted, list)
            or any(not isinstance(f, str) or not f.strip() for f in tainted)):
        return _blocked("tainted_family_overlap", pid)
    advisory_blocked = _validate_gate_advisory_seats(receipt, pid)
    if advisory_blocked is not None:
        return advisory_blocked
    seat_families, formal_blocked = _validate_gate_formal_seats(receipt, pid)
    if formal_blocked is not None:
        return formal_blocked
    tainted_set = {f.strip() for f in tainted}
    expected_tainted = _family_set(expected_tainted_families)
    expected_audit = _family_set(expected_audit_families)
    if expected_tainted is None or expected_audit is None:
        return _blocked("tainted_family_overlap", pid)
    if (seat_families & (tainted_set | expected_tainted)
            or expected_audit & (tainted_set | expected_tainted)):
        return _blocked("tainted_family_overlap", pid)
    if expected_plan_sha256 is not None and plan_sha != expected_plan_sha256:
        return _blocked("stale_plan_sha256", pid)
    if expected_base_commit is not None and base_commit != expected_base_commit:
        return _blocked("stale_base_commit", pid)
    return {
        "ok": True,
        "code": "ok",
        "plan_id": rec_pid,
        "plan_sha256": plan_sha,
        "base_commit": base_commit,
        "receipt_digest": digest,
    }


def _check_plan_record_bindings(
    record: dict | None,
    receipt: dict,
    plan_id: str,
    *,
    expected_review_scope: str | None = None,
    expected_write_set: object = None,
    expected_audit_role_min_tiers: Mapping[str, str] | None = None,
    expected_require_r2: bool | None = None,
    expected_min_formal_seats: int | None = None,
    effective_config: Mapping | None = None,
    project_root: str | Path | None = None,
    allow_legacy_unbound_plan: bool = False,
) -> dict | None:
    if record is not None:
        blocked = _validate_record_formal_tiers(record, plan_id)
        if blocked is not None:
            return blocked
        blocked = _validate_ledger_hash_bindings(record, receipt, plan_id)
        if blocked is not None:
            return blocked
    err = _check_plan_record_bindings_extra(
        record, receipt, plan_id,
        expected_review_scope=expected_review_scope,
        expected_write_set=expected_write_set,
        expected_audit_role_min_tiers=expected_audit_role_min_tiers,
        expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_formal_seats,
        effective_config=effective_config,
        project_root=project_root,
        allow_legacy_unbound_plan=allow_legacy_unbound_plan,
    )
    return _blocked(err, plan_id) if err is not None else None


def _check_receipt_ledger(
    ledger_path: object,
    plan_id: str,
    receipt: dict,
    *,
    require_ledger: bool,
    expected_review_scope: str | None = None,
    expected_write_set: object = None,
    expected_audit_role_min_tiers: Mapping[str, str] | None = None,
    expected_require_r2: bool | None = None,
    expected_min_formal_seats: int | None = None,
    effective_config: Mapping | None = None,
    project_root: str | Path | None = None,
    allow_legacy_unbound_plan: bool = False,
) -> dict | None:
    if not isinstance(ledger_path, (str, Path)) or not str(ledger_path).strip():
        return _blocked("plan_ledger_missing_or_unverifiable", plan_id)
    path = Path(ledger_path)
    if not path.is_file():
        return _blocked("plan_ledger_missing_or_unverifiable", plan_id)
    try:
        ledger = load_plan_review_ledger(path)
    except (PlanCrossReviewCorruptError, PlanCrossReviewLockError, OSError, ValueError):
        return _blocked("plan_ledger_missing_or_unverifiable", plan_id)
    plans = ledger.get("plans")
    record = plans.get(plan_id) if isinstance(plans, dict) else None
    if not isinstance(record, dict):
        reason = ("plan_ledger_missing_or_unverifiable"
                  if require_ledger else "plan_superseded_or_not_approved")
        return _blocked(reason, plan_id)
    blocked = _record_status_blocked(
        record, plan_id, receipt["receipt_digest"])
    if blocked is not None:
        return blocked
    return _check_plan_record_bindings(
        record, receipt, plan_id,
        expected_review_scope=expected_review_scope,
        expected_write_set=expected_write_set,
        expected_audit_role_min_tiers=expected_audit_role_min_tiers,
        expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_formal_seats,
        effective_config=effective_config,
        project_root=project_root,
        allow_legacy_unbound_plan=allow_legacy_unbound_plan,
    )


def _check_gate_from_ledger(
    ledger_path: object, pid: str | None, *, gate_kwargs: dict, bind_kwargs: dict,
) -> dict:
    if pid is None:
        return _blocked("plan_id_required", None)
    if not isinstance(ledger_path, (str, Path)) or not str(ledger_path).strip():
        return _blocked("plan_review_ledger_unreadable", pid)
    try:
        ledger = load_plan_review_ledger(ledger_path)
    except (PlanCrossReviewCorruptError, PlanCrossReviewLockError, OSError, ValueError) as exc:
        return _blocked(str(exc) or "plan_review_ledger_corrupt", pid)
    plan_entry = ledger["plans"].get(pid)
    if isinstance(plan_entry, dict) and (
        plan_entry.get("state") != "approved" or plan_entry.get("superseded_by") is not None
    ):
        return _blocked("plan_superseded_or_not_approved", pid)
    receipt = ledger["receipts"].get(pid)
    if receipt is None:
        return _blocked("plan_not_found" if plan_entry is None else "plan_receipt_missing", pid)
    result = _validate_gate_receipt(receipt, fallback_plan_id=pid, expected_plan_id=pid, **gate_kwargs)
    if not result.get("ok"):
        return result
    if isinstance(plan_entry, dict) and plan_entry.get("approval_receipt_digest") != result["receipt_digest"]:
        return _blocked("plan_superseded_or_not_approved", pid)
    blocked = _check_plan_record_bindings(
        plan_entry if isinstance(plan_entry, dict) else None, receipt, pid, **bind_kwargs,
    )
    return blocked if blocked is not None else result


def check_plan_approval_gate(
    *, receipt_path: str | Path | None = None, ledger_path: str | Path | None = None,
    require_ledger: bool = False, plan_id: str | None = None,
    expected_plan_sha256: str | None = None, expected_base_commit: str | None = None,
    expected_tainted_families: object = None, expected_audit_families: object = None,
    expected_review_scope: str | None = None, expected_write_set: object = None,
    expected_audit_role_min_tiers: Mapping[str, str] | None = None,
    expected_require_r2: bool | None = None, expected_min_formal_seats: int | None = None,
    effective_config: Mapping | None = None, project_root: str | Path | None = None,
    allow_legacy_unbound_plan: bool = False,
) -> dict:
    """Fail-closed approval check before coding dispatch."""
    pid = plan_id.strip() if isinstance(plan_id, str) and plan_id.strip() else None
    gate_kwargs = {
        "expected_plan_sha256": expected_plan_sha256, "expected_base_commit": expected_base_commit,
        "expected_tainted_families": expected_tainted_families, "expected_audit_families": expected_audit_families,
    }
    bind_kwargs = {
        "expected_review_scope": expected_review_scope, "expected_write_set": expected_write_set,
        "expected_audit_role_min_tiers": expected_audit_role_min_tiers, "expected_require_r2": expected_require_r2,
        "expected_min_formal_seats": expected_min_formal_seats, "effective_config": effective_config,
        "project_root": project_root, "allow_legacy_unbound_plan": allow_legacy_unbound_plan,
    }
    if receipt_path is not None:
        if not isinstance(receipt_path, (str, Path)) or not str(receipt_path).strip():
            return _blocked("plan_receipt_missing", pid)
        from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import check_advisory_only_receipt_if_applicable
        if (adv_gate := check_advisory_only_receipt_if_applicable(
            receipt_path, pid, expected_review_scope=expected_review_scope,
            expected_write_set=expected_write_set, effective_config=effective_config,
            expected_plan_sha256=expected_plan_sha256, expected_base_commit=expected_base_commit,
            expected_require_r2=expected_require_r2, expected_min_formal_seats=expected_min_formal_seats,
            expected_tainted_families=expected_tainted_families, require_ledger=require_ledger,
            ledger_path=ledger_path, project_root=project_root,
        )) is not None:
            return adv_gate
        try:
            receipt = load_plan_approval_receipt(receipt_path)
        except (PlanCrossReviewCorruptError, PlanCrossReviewLockError, OSError, ValueError) as exc:
            return _blocked(str(exc) or "plan_receipt_invalid", pid)
        result = _validate_gate_receipt(receipt, fallback_plan_id=pid, expected_plan_id=pid, **gate_kwargs)
        if not result.get("ok"):
            return result
        check_pid = result["plan_id"]
        is_opt_in = (
            receipt.get("review_scope") == "milestone" or receipt.get("min_formal_seats") == 1
            or len(receipt.get("required_seats") or ()) == 1 or len(receipt.get("r1_seats") or ()) == 1
        )
        target_ledger = ledger_path
        if target_ledger is None and not require_ledger and not is_opt_in:
            sibling = Path(receipt_path).parent / "plan-cross-review-ledger.json"
            if sibling.exists():
                target_ledger = sibling
        if project_root is not None:
            proj_err = validate_gate_project_binding(
                project_root, ledger_path=target_ledger, receipt_path=receipt_path, require_confined=is_opt_in,
            )
            if proj_err is not None:
                return _blocked(proj_err, check_pid)
        if target_ledger is not None:
            blocked = _check_receipt_ledger(
                target_ledger, check_pid, receipt, require_ledger=require_ledger, **bind_kwargs,
            )
            return blocked if blocked is not None else result
        if require_ledger:
            return _blocked("plan_ledger_missing_or_unverifiable", check_pid)
        blocked = _check_plan_record_bindings(None, receipt, check_pid, **bind_kwargs)
        return blocked if blocked is not None else result
    if ledger_path is not None:
        if project_root is not None:
            proj_err = validate_gate_project_binding(project_root, ledger_path=ledger_path)
            if proj_err is not None:
                return _blocked(proj_err, pid)
        return _check_gate_from_ledger(ledger_path, pid, gate_kwargs=gate_kwargs, bind_kwargs=bind_kwargs)
    return _blocked("plan_receipt_missing", pid)
