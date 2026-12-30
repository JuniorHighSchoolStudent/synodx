"""Layer 2: role-scoped visibility projections and cross-review seat replacement policy."""

from __future__ import annotations

import copy

from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.plan_review.plan_review_convergence import evaluate_plan_convergence
from synodx.policy.plan_review.plan_review_policy_primitives import VALID_ROLES, _canonical_audit_tier, _fail, _record_taxonomy_version, _require_text, reject_advisory_in_formal_seat


def _record_r1_submissions(record):
    return [item for item in record.get("r1_submissions") or () if isinstance(item, dict)]


def _record_advisory_submissions(record):
    raw = record.get("advisory_submissions")
    return raw if isinstance(raw, list) else []


def _viewer_sealed_projection(record, state):
    convergence = evaluate_plan_convergence(record)
    explicit_blockers = record.get("open_blocker_ids")
    if isinstance(explicit_blockers, list):
        open_count = len(explicit_blockers)
    else:
        open_count = len(convergence["open_blocker_ids"])
    converged = record.get("converged_status")
    if not isinstance(converged, str):
        converged = convergence["converged_status"]
    anchor = record.get("anchor") if isinstance(record.get("anchor"), dict) else {}
    plan_sha = record.get("plan_sha256") or anchor.get("plan_sha256")
    receipt_digest = record.get("approval_receipt_digest")
    if not isinstance(receipt_digest, str):
        receipt = record.get("approval_receipt")
        if isinstance(receipt, dict):
            receipt_digest = receipt.get("receipt_digest")
    if not isinstance(receipt_digest, str):
        receipt_digest = record.get("receipt_digest")
    projection = {
        "plan_id": record.get("plan_id"),
        "plan_sha256": plan_sha,
        "state": state,
        "cross_review_mode": record.get("cross_review_mode"),
        "converged_status": converged,
        "open_blocker_count": open_count,
        "r1_count": len(_record_r1_submissions(record)),
        "r2_count": len([item for item in record.get("r2_submissions") or ()
                         if isinstance(item, dict)]),
        "blind_isolated": False,
        "approval_receipt_digest": receipt_digest if isinstance(receipt_digest, str) else None,
    }
    advisories = _record_advisory_submissions(record)
    if advisories:
        verdicts = {"CLEAR": 0, "CONCERNS": 0}
        for item in advisories:
            if isinstance(item, dict) and item.get("verdict") in verdicts:
                verdicts[item["verdict"]] += 1
        projection["advisory_count"] = len(advisories)
        projection["advisory_verdicts"] = verdicts
    return projection


def _blind_progress_projection(record, state, r1_submissions):
    required = [seat for seat in record.get("required_seats") or ()
                if isinstance(seat, str)]
    submitted = {item.get("seat") for item in r1_submissions}
    pending = [seat for seat in required if seat not in submitted]
    anchor = record.get("anchor")
    if not isinstance(anchor, dict):
        anchor = record.get("semantic_anchor")
    tainted = record.get("tainted_families")
    return {
        "plan_id": record.get("plan_id"),
        "state": state,
        "cross_review_mode": record.get("cross_review_mode"),
        "required_seats": copy.deepcopy(required),
        "tainted_families": copy.deepcopy(tainted) if isinstance(tainted, list) else [],
        "semantic_anchor": copy.deepcopy(anchor) if isinstance(anchor, dict) else None,
        "r1_sealed": False,
        "r1_submitted_count": len(r1_submissions),
        "r1_pending_seats": pending,
        "r1_reviews": [],
        "r2_reviews": [],
        "blind_r1_redacted": True,
    }


def _reviewer_blind_projection(record, state, actor_seat, actor_family):
    own = []
    if (isinstance(actor_seat, str) and actor_seat.strip()
            and isinstance(actor_family, str) and actor_family.strip()):
        seat, family = actor_seat.strip(), actor_family.strip()
        for submission in _record_r1_submissions(record):
            if (submission.get("seat") == seat
                    and submission.get("origin_family") == family):
                own.append(copy.deepcopy(submission))
                break
    return {
        "plan_id": record.get("plan_id"),
        "state": state,
        "r1_submissions": own,
        "blind_isolated": True,
    }


def _advisor_blind_projection(record, state, actor_seat, actor_family):
    own = []
    if (isinstance(actor_seat, str) and actor_seat.strip()
            and isinstance(actor_family, str) and actor_family.strip()):
        seat, family = actor_seat.strip(), actor_family.strip()
        for submission in _record_advisory_submissions(record):
            if (isinstance(submission, dict)
                    and submission.get("seat") == seat
                    and submission.get("origin_family") == family):
                own.append(copy.deepcopy(submission))
                break
    return {
        "plan_id": record.get("plan_id"),
        "state": state,
        "advisory_submissions": own,
        "blind_isolated": True,
    }


def is_r1_actually_sealed(record: dict) -> bool:
    """Return True only when R1 content was sealed into an authoritative bundle."""
    if not isinstance(record, dict):
        return False
    state = record.get("state")
    if state in ("draft", "frozen", "r1_blind"):
        return False
    if state in ("r2_cross", "approved", "changes_requested"):
        return True
    if state in ("superseded", "gc_archived"):
        bundle = record.get("r1_bundle_sha256")
        return isinstance(bundle, str) and bool(bundle.strip())
    return False


def round_visibility(record: dict, *, actor_role: str,
                     actor_family: str | None = None,
                     actor_seat: str | None = None) -> dict:
    """Return the single fail-closed visibility projection for all consumers."""
    if actor_role not in VALID_ROLES:
        _fail("invalid_actor_role")
    if not isinstance(record, dict):
        _fail("invalid_plan_record")
    state = record.get("state")
    r1_submissions = _record_r1_submissions(record)
    advisories = _record_advisory_submissions(record)
    if not is_r1_actually_sealed(record):
        if actor_role == "viewer":
            required = [seat for seat in record.get("required_seats") or ()
                        if isinstance(seat, str)]
            projection = {
                "plan_id": record.get("plan_id"),
                "state": state,
                "r1_count": len(r1_submissions),
                "required_seat_count": len(required),
                "blind_isolated": True,
            }
            if advisories:
                projection["advisory_count"] = len(advisories)
            return projection
        if actor_role == "advisor":
            return _advisor_blind_projection(record, state, actor_seat, actor_family)
        if actor_role in ("reviewer", "supervisor"):
            return _reviewer_blind_projection(record, state, actor_seat, actor_family)
        if actor_role in ("operator", "owner"):
            projection = _blind_progress_projection(record, state, r1_submissions)
            if advisories:
                projection["advisory_submitted_count"] = len(advisories)
                projection["advisory_reviews"] = []
            return projection
        projection = copy.deepcopy(record)
        projection["blind_isolated"] = True
        return projection
    if actor_role == "viewer":
        return _viewer_sealed_projection(record, state)
    projection = copy.deepcopy(record)
    if projection.get("advisory_submissions") == []:
        projection.pop("advisory_submissions", None)
    projection["blind_isolated"] = False
    return projection


def _default_min_tier(seat):
    """Formal R1/R2/seat-replacement seats always require canonical tier_s1."""
    return "tier_s1"


def _candidate_tier(candidate):
    version = _record_taxonomy_version(candidate)
    present = []
    for key in ("capability_tier", "tier"):
        if key in candidate and candidate.get(key) is not None:
            value = candidate.get(key)
            normalized = _canonical_audit_tier(value, version=version)
            if normalized is None:
                return None
            present.append(normalized)
    if not present:
        return None
    return min(present, key=lambda value: AUDIT_RANK[value])


def _assignment_identity(assignment):
    seat = _require_text(assignment.get("seat"), "invalid_seat")
    family = _require_text(assignment.get("origin_family"), "invalid_origin_family")
    if family == "unknown":
        _fail("invalid_origin_family")
    return seat, family


def _lookup_seat_min_tier_raw(seat: str, min_tiers):
    if not isinstance(min_tiers, dict):
        return False, None
    if seat in min_tiers:
        return True, min_tiers.get(seat)
    upper = str(seat or "").strip().upper()
    if upper.startswith("SUP") and "SUP" in min_tiers:
        return True, min_tiers.get("SUP")
    if upper.startswith("REVIEW") and "REVIEW" in min_tiers:
        return True, min_tiers.get("REVIEW")
    return False, None


def _resolve_min_tier(seat, min_tiers, *, min_allowed_tier: str = "tier_s1"):
    if min_allowed_tier not in ("tier_s1", "tier_s2"):
        _fail("invalid_min_tier")
    found, raw = _lookup_seat_min_tier_raw(seat, min_tiers)
    if found:
        if raw is None:
            resolved = min_allowed_tier
        elif isinstance(raw, dict):
            version = _record_taxonomy_version(raw)
            resolved = _canonical_audit_tier(
                raw.get("tier") or raw.get("capability_tier"), version=version)
        else:
            resolved = _canonical_audit_tier(
                raw, version=CURRENT_TIER_TAXONOMY_VERSION)
    else:
        resolved = min_allowed_tier
    floor_rank = max(AUDIT_RANK[min_allowed_tier], AUDIT_RANK["tier_s2"])
    if resolved not in AUDIT_RANK or AUDIT_RANK[resolved] < floor_rank:
        _fail("invalid_min_tier")
    return resolved


def _pick_replacement(seat, candidates, tainted, occupied, min_tiers, *,
                      min_allowed_tier: str = "tier_s1"):
    min_tier = _resolve_min_tier(seat, min_tiers, min_allowed_tier=min_allowed_tier)
    if min_tier not in AUDIT_RANK:
        _fail("invalid_min_tier")
    min_rank = AUDIT_RANK[min_tier]
    eligible = []
    for index, candidate in enumerate(candidates):
        family = candidate.get("origin_family")
        if not isinstance(family, str) or not family.strip() or family.strip() == "unknown":
            continue
        family = family.strip()
        if family in tainted or family in occupied:
            continue
        if candidate.get("available") is False or candidate.get("quota_exhausted") is True:
            continue
        tier = _candidate_tier(candidate)
        if tier is None or AUDIT_RANK[tier] < min_rank:
            continue
        eligible.append((index, candidate, family, tier))
    if not eligible:
        _fail("cross_review_seat_replacement_unavailable")
    _, candidate, family, tier = eligible[0]
    replacement = copy.deepcopy(candidate)
    replacement["seat"] = seat
    replacement["origin_family"] = family
    replacement["capability_tier"] = tier
    replacement["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    replacement["replacement"] = True
    return replacement


def select_cross_review_seats(r1_assignments: list[dict], candidates: list[dict], *,
                              tainted_families: set[str] | frozenset[str],
                              unavailable_seats: set[str] | frozenset[str] = frozenset(),
                              min_tiers: dict[str, str] | None = None,
                              min_allowed_tier: str = "tier_s1") -> dict:
    """Keep valid R1 seats and replace unavailable seats with disjoint capable standbys."""
    assignments = list(r1_assignments or ())
    unavailable = set(unavailable_seats or frozenset())
    tainted = set(tainted_families or frozenset())
    seen_seats = set()
    for assignment in assignments:
        if not isinstance(assignment, dict):
            _fail("invalid_r1_assignment")
        seat = _require_text(assignment.get("seat"), "invalid_seat")
        reject_advisory_in_formal_seat(seat, assignment)
        reject_advisory_in_formal_seat(assignment.get("role"), assignment)
        if seat in seen_seats:
            _fail("duplicate_seat_assignment")
        seen_seats.add(seat)
    if unavailable - seen_seats:
        _fail("cross_review_seat_replacement_unavailable")
    kept_families = set()
    identities = []
    for assignment in assignments:
        seat, family = _assignment_identity(assignment)
        identities.append((assignment, seat, family))
        if seat in unavailable:
            continue
        if family in tainted:
            _fail("tainted_author_origin")
        if family in kept_families:
            _fail("sibling_family_collision")
        kept_families.add(family)
    occupied = set(kept_families)
    seats_out, kept_seats, replaced_seats = [], [], []
    pool = [candidate for candidate in candidates or () if isinstance(candidate, dict)]
    for candidate in pool:
        reject_advisory_in_formal_seat(candidate.get("seat"), candidate)
        reject_advisory_in_formal_seat(candidate.get("role"), candidate)
    for assignment, seat, family in identities:
        if seat not in unavailable:
            kept_seats.append(seat)
            seats_out.append(copy.deepcopy(assignment))
            continue
        replacement = _pick_replacement(
            seat, pool, tainted, occupied, min_tiers,
            min_allowed_tier=min_allowed_tier)
        occupied.add(replacement["origin_family"])
        replaced_seats.append(seat)
        seats_out.append(replacement)
    return {"seats": seats_out, "replaced_seats": replaced_seats, "kept_seats": kept_seats}
