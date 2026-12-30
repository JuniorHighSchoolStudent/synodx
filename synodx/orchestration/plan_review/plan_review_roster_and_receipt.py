"""Layer 4: plan cross-review approval receipt builders and R2 roster helpers."""

from __future__ import annotations

from collections.abc import Mapping

from synodx.runtime.evidence.capability_evidence_tiers import (
    AUDIT_RANK,
    CURRENT_TIER_TAXONOMY_VERSION,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    PLAN_APPROVAL_RECEIPT_SCHEMA,
    VALID_ADVISORY_VERDICTS,
    select_cross_review_seats,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    allowed_tiers_for_seat,
    expand_seat_min_tiers,
    min_tier_for_seat,
    resolve_record_role_min_tiers,
    validate_raw_write_set,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError,
    _canonical_roster_tier_for_write,
    _normalized_roster_tier,
    _require_text,
)


def _receipt_seat_refs(
    submissions: list[dict], *, include_tier_version: bool = False,
) -> list[dict]:
    by_seat = {}
    for item in submissions or ():
        if not isinstance(item, dict):
            continue
        seat, family = item.get("seat"), item.get("origin_family")
        if (isinstance(seat, str) and seat.strip()
                and isinstance(family, str) and family.strip()):
            ref = {"seat": seat, "origin_family": family.strip()}
            if include_tier_version:
                tier = _normalized_roster_tier(item)
                if tier is not None:
                    ref["capability_tier"] = tier
                    ref["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
            by_seat[seat] = ref
    return [by_seat[seat] for seat in sorted(by_seat)]


def _receipt_advisory_seat_refs(
    submissions: list[dict], *, include_tier_version: bool = False,
) -> list[dict]:
    by_seat = {}
    for item in submissions or ():
        if not isinstance(item, dict):
            continue
        seat, family = item.get("seat"), item.get("origin_family")
        verdict = item.get("verdict")
        if (isinstance(seat, str) and seat.strip()
                and isinstance(family, str) and family.strip()
                and verdict in VALID_ADVISORY_VERDICTS):
            tier = _normalized_roster_tier(item) or "tier_s1"
            ref = {
                "seat": seat.strip(),
                "origin_family": family.strip(),
                "capability_tier": tier,
                "voting_weight": 0,
                "advisory_only": True,
                "verdict": verdict,
            }
            if include_tier_version or tier != "tier_s1":
                ref["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
            by_seat[seat.strip()] = ref
    return [by_seat[seat] for seat in sorted(by_seat)]


def _build_approval_receipt(key: str, plan: dict, conv: dict, ts: int) -> dict:
    anchor = plan["anchor"]
    scoped = plan.get("review_scope") is not None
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
        "r1_seats": _receipt_seat_refs(plan["r1_submissions"], include_tier_version=scoped),
        "r2_seats": _receipt_seat_refs(plan["r2_submissions"], include_tier_version=scoped),
        "status": "approved",
        "open_blocker_ids": [],
        "consensus_findings": list(conv["consensus_findings"]),
        "disputed_findings": list(conv["disputed_findings"]),
        "finalized_at": ts,
    }
    if scoped:
        body["review_scope"] = plan["review_scope"]
        body["requested_review_scope"] = plan.get("requested_review_scope", plan["review_scope"])
        body["escalated_from_routine"] = bool(plan.get("escalated_from_routine", False))
        body["escalation_reason"] = plan.get("escalation_reason")
        body["effective_audit_role_min_tiers"] = dict(resolve_record_role_min_tiers(plan))
    if plan.get("advisory_submissions"):
        body["advisory_seats"] = _receipt_advisory_seat_refs(
            plan["advisory_submissions"], include_tier_version=scoped)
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


def _roster_assignment(
    seat: str, entry: dict, *, include_actor_id: bool = False,
) -> dict:
    assignment = {
        "seat": seat,
        "origin_family": entry["origin_family"],
        "capability_tier": entry["capability_tier"],
    }
    if "tier_taxonomy_version" in entry:
        assignment["tier_taxonomy_version"] = entry["tier_taxonomy_version"]
    if include_actor_id:
        actor = entry.get("actor_id")
        if isinstance(actor, str) and actor.strip():
            assignment["actor_id"] = actor.strip()
    return assignment


def _r1_roster_assignments(plan: dict) -> list[dict]:
    scoped = plan.get("review_scope") is not None
    by_seat = {}
    for submission in plan.get("r1_submissions") or ():
        if isinstance(submission, dict) and isinstance(submission.get("seat"), str):
            by_seat[submission["seat"]] = submission
    assignments = []
    for seat in plan.get("required_seats") or ():
        submission = by_seat.get(seat)
        if isinstance(submission, dict):
            assignments.append(_roster_assignment(seat, submission, include_actor_id=scoped))
    return assignments


def _resolve_roster_actor_id(item: Mapping) -> str:
    actor = item.get("actor_id")
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    pool = str(item.get("pool") or "").strip()
    model = str(item.get("model") or item.get("model_id") or "").strip()
    if pool and model:
        return f"{pool}:{model}"
    raise PlanCrossReviewEngineError("invalid_actor_id")


def _build_r2_seat_roster(plan: dict, replacement_candidates=None,
                           failed_seats=None, role_min_tiers=None) -> dict:
    scoped = plan.get("review_scope") is not None
    rec_role_tiers = resolve_record_role_min_tiers(plan)
    req_seats = list(plan.get("required_seats") or ())
    expanded = expand_seat_min_tiers(req_seats, rec_role_tiers)
    floor_tier = (
        min(expanded.values(), key=lambda t: AUDIT_RANK[t]) if expanded else "tier_s1"
    )
    eff_min_tiers = role_min_tiers if role_min_tiers is not None else expanded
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
            min_tiers=eff_min_tiers,
            min_allowed_tier=floor_tier,
        )
        seats = selected["seats"]
    else:
        seats = assignments
    roster = {}
    for item in seats:
        seat = item["seat"]
        entry = {
            "seat": seat,
            "origin_family": item["origin_family"],
            "capability_tier": _canonical_roster_tier_for_write(
                item, allowed_tiers=allowed_tiers_for_seat(seat, rec_role_tiers)),
            "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
            "replacement": bool(seat in failed if failed
                                else item.get("replacement") is True),
        }
        if scoped:
            entry["actor_id"] = _resolve_roster_actor_id(item)
        roster[seat] = entry
    return roster


def _validate_r2_roster_claim(
    roster: dict, submission: dict, *, scoped: bool = False,
) -> None:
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
    if scoped:
        sub_actor = submission.get("actor_id")
        roster_actor = entry.get("actor_id")
        if (not isinstance(sub_actor, str) or not sub_actor.strip()
                or not isinstance(roster_actor, str) or not roster_actor.strip()
                or sub_actor.strip() != roster_actor.strip()):
            raise PlanCrossReviewEngineError("r2_roster_actor_mismatch")


def _apply_r2_replacement_mutation(
    plan: dict,
    seat: str,
    candidates: list[dict],
    *,
    role_min_tiers: dict[str, str] | None = None,
    expected_actor_id: str | None = None,
    expected_origin_family: str | None = None,
) -> dict:
    if plan["state"] != "r2_cross":
        raise PlanCrossReviewEngineError("plan_not_in_r2_cross")
    roster = plan.get("r2_seat_roster")
    if not isinstance(roster, dict) or seat not in roster:
        raise PlanCrossReviewEngineError("r2_seat_roster_missing")
    if any(isinstance(s, dict) and s.get("seat") == seat for s in plan.get("r2_submissions") or ()):
        raise PlanCrossReviewEngineError("r2_seat_already_submitted")
    cur = roster[seat]
    if isinstance(cur, dict) and cur.get("replacement") is True:
        raise PlanCrossReviewEngineError("r2_seat_already_replaced")
    scoped = plan.get("review_scope") is not None
    if scoped:
        cur_actor = cur.get("actor_id") if isinstance(cur, dict) else None
        cur_fam = cur.get("origin_family") if isinstance(cur, dict) else None
        if not isinstance(cur_actor, str) or not cur_actor.strip():
            raise PlanCrossReviewEngineError("r2_seat_roster_stale")
        if expected_actor_id is not None and cur_actor.strip() != str(expected_actor_id).strip():
            raise PlanCrossReviewEngineError("r2_seat_roster_stale")
        if expected_origin_family is not None and cur_fam != str(expected_origin_family).strip():
            raise PlanCrossReviewEngineError("r2_seat_roster_stale")
    rec_role_tiers = resolve_record_role_min_tiers(plan)
    expanded = expand_seat_min_tiers(list(roster.keys()), rec_role_tiers)
    floor_tier = min(expanded.values(), key=lambda t: AUDIT_RANK[t]) if expanded else "tier_s1"
    eff_min_tiers = role_min_tiers if role_min_tiers is not None else expanded
    assignments = [_roster_assignment(k, e, include_actor_id=scoped) for k, e in roster.items()]
    selected = select_cross_review_seats(
        assignments, list(candidates), tainted_families=set(plan["tainted_families"]),
        unavailable_seats={seat}, min_tiers=eff_min_tiers, min_allowed_tier=floor_tier,
    )
    replacement = next(item for item in selected["seats"] if item["seat"] == seat)
    next_entry = {
        "seat": seat,
        "origin_family": replacement["origin_family"],
        "capability_tier": _canonical_roster_tier_for_write(
            replacement, allowed_tiers=allowed_tiers_for_seat(seat, rec_role_tiers)
        ),
        "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION,
        "replacement": True,
    }
    if scoped:
        next_entry["actor_id"] = _resolve_roster_actor_id(replacement)
    roster[seat] = next_entry
    return roster


def _check_plan_record_bindings_extra(
    record: dict | None,
    receipt: dict,
    plan_id: str,
    *,
    expected_review_scope: str | None = None,
    expected_write_set: object = None,
    expected_audit_role_min_tiers: Mapping[str, str] | None = None,
    expected_require_r2: bool | None = None,
    allow_legacy_unbound_plan: bool = False,
) -> str | None:
    """Validate scope, per-role min tiers, write_set subset, and R2 completeness."""
    rec_scope = receipt.get("review_scope") or "major"
    if record is not None:
        led_scope = record.get("review_scope") or "major"
        if rec_scope != led_scope:
            return "review_scope_mismatch"
        if resolve_record_role_min_tiers(record) != resolve_record_role_min_tiers(receipt):
            return "review_scope_mismatch"
    if expected_review_scope == "major" and rec_scope == "routine":
        return "routine_receipt_forbidden_for_major"
    need_r2 = (
        expected_require_r2 is True
        or (expected_require_r2 is None and expected_review_scope == "major")
    )
    if need_r2:
        if record is None:
            return "plan_ledger_missing_or_unverifiable"
        req_seats = set(record.get("required_seats") or ())
        r2_led = {str(s.get("seat") or "") for s in (record.get("r2_submissions") or ()) if isinstance(s, dict)}
        r2_rec = {str(s.get("seat") or "") for s in (receipt.get("r2_seats") or ()) if isinstance(s, dict)}
        if not req_seats or not req_seats.issubset(r2_led) or not req_seats.issubset(r2_rec):
            return "plan_r2_cross_review_required"
    if expected_audit_role_min_tiers is not None:
        exp_tiers = dict(expected_audit_role_min_tiers)
        frozen_tiers = resolve_record_role_min_tiers(record if record is not None else receipt)
        for role_key in ("REVIEW", "SUP"):
            req_t = exp_tiers.get(role_key, "tier_s1")
            got_t = frozen_tiers.get(role_key, "tier_s1")
            if AUDIT_RANK.get(got_t, 0) < AUDIT_RANK.get(req_t, AUDIT_RANK["tier_s1"]):
                return "plan_role_min_tier_insufficient"
        seat_rows = (
            list((record.get("r1_submissions") or ()) if record is not None else ())
            + list((record.get("r2_submissions") or ()) if record is not None else ())
        )
        for sub in seat_rows:
            if not isinstance(sub, dict):
                return "plan_role_min_tier_insufficient"
            seat_name = str(sub.get("seat") or "")
            sub_tier = _normalized_roster_tier(sub)
            need_tier = min_tier_for_seat(seat_name, exp_tiers)
            if sub_tier is None or AUDIT_RANK.get(sub_tier, 0) < AUDIT_RANK[need_tier]:
                return "plan_role_min_tier_insufficient"
    if expected_write_set is not None:
        norm_exp, ws_err = validate_raw_write_set(expected_write_set)
        if ws_err is not None or not norm_exp:
            return "write_set_outside_approved_plan"
        if record is None:
            return "plan_ledger_missing_or_unverifiable"
        approved_raw = (record.get("anchor") or {}).get("write_set")
        if not (allow_legacy_unbound_plan and record.get("review_scope") is None and not approved_raw):
            norm_app, app_err = validate_raw_write_set(approved_raw)
            if app_err is not None or not norm_app:
                return "approved_plan_missing_write_set"
            if not {p.casefold() for p in norm_exp}.issubset({p.casefold() for p in norm_app}):
                return "write_set_outside_approved_plan"
    return None
