"""Layer 2: R2 cross-review submission, family continuity and cross-examination policy."""

from __future__ import annotations

import copy
import re

from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION
from synodx.policy.plan_review.plan_review_policy_primitives import _AUDITOR_TIERS, VALID_STANCES, VALID_VERDICTS, _fail, _record_audit_tier, _require_text, normalize_finding, reject_advisory_in_formal_seat


def _r1_context(r1_seat_owners, allowed_seats, known_finding_ids, submission):
    seat_families = {}
    finding_authors = {}
    seats = set(allowed_seats or ())
    known = set(known_finding_ids or ())
    if isinstance(r1_seat_owners, dict):
        for key, value in r1_seat_owners.items():
            if not isinstance(key, str):
                continue
            if key in seats or key not in known:
                if isinstance(value, str) and value.strip():
                    seat_families[key] = value.strip()
                elif isinstance(value, dict):
                    family = value.get("origin_family") or value.get("family")
                    if isinstance(family, str) and family.strip():
                        seat_families[key] = family.strip()
            if key not in seats and key in known:
                if isinstance(value, str) and value.strip():
                    finding_authors[key] = value.strip()
                elif isinstance(value, dict):
                    author = (value.get("author_seat") or value.get("seat")
                              or value.get("owner_seat"))
                    if isinstance(author, str) and author.strip():
                        finding_authors[key] = author.strip()
    if isinstance(known_finding_ids, dict):
        for key, value in known_finding_ids.items():
            if not isinstance(key, str):
                continue
            if isinstance(value, str) and value.strip() and value.strip() in seats:
                finding_authors[key] = value.strip()
            elif isinstance(value, dict):
                author = (value.get("author_seat") or value.get("seat")
                          or value.get("owner_seat"))
                if isinstance(author, str) and author.strip():
                    finding_authors[key] = author.strip()
    if isinstance(submission, dict):
        for map_key in ("r1_finding_owners", "finding_owners", "finding_authors"):
            mapping = submission.get(map_key)
            if isinstance(mapping, dict):
                for key, value in mapping.items():
                    if isinstance(key, str) and isinstance(value, str) and value.strip():
                        finding_authors.setdefault(key, value.strip())
    return known, seat_families, finding_authors


def _cross_exam_author(item, finding_ref, finding_authors, seats):
    for key in ("author_seat", "finding_author_seat", "finding_owner_seat", "owner_seat"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if finding_ref in finding_authors:
        return finding_authors[finding_ref]
    for seat in sorted(seats, key=len, reverse=True):
        for sep in (":", "/", "|", "-", "_"):
            if finding_ref.startswith(seat + sep):
                return seat
        if finding_ref == seat:
            return seat
        if re.search(r"(^|[^A-Za-z0-9])" + re.escape(seat) + r"($|[^A-Za-z0-9])", finding_ref):
            return seat
    return None


def _validate_r2_family(seat, family, replacement, seat_families):
    original = seat_families.get(seat)
    if not replacement and original is not None and original != family:
        _fail("cross_round_family_collision")
    for other_seat, other_family in seat_families.items():
        if other_seat != seat and other_family == family:
            _fail("sibling_family_collision")


def _normalize_cross_examinations(submission, seat, known, finding_authors, seats):
    raw = submission.get("cross_examinations", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        _fail("invalid_cross_examinations")
    normalized = []
    for item in raw:
        if not isinstance(item, dict):
            _fail("invalid_cross_examination")
        ref = _require_text(item.get("finding_ref"), "unknown_finding_ref")
        if ref not in known:
            _fail("unknown_finding_ref")
        stance = item.get("stance")
        if stance not in VALID_STANCES:
            _fail("invalid_stance")
        rationale = _require_text(
            item.get("rationale"), "invalid_cross_examination_rationale")
        if stance in ("endorse", "challenge"):
            author = _cross_exam_author(item, ref, finding_authors, seats)
            if author == seat:
                _fail("self_cross_examination_forbidden")
        entry = copy.deepcopy(item)
        entry.update({"finding_ref": ref, "stance": stance, "rationale": rationale})
        normalized.append(entry)
    return normalized


def _normalize_r2_new_findings(submission, known, existing,
                               reserved_finding_ids=()):
    raw = submission.get("new_findings", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        _fail("invalid_new_findings")
    findings = [normalize_finding(item) for item in raw]
    seen = set(known) | set(reserved_finding_ids or ())
    for other in existing:
        if not isinstance(other, dict):
            continue
        for key in ("new_findings", "findings"):
            for finding in other.get(key) or ():
                if isinstance(finding, dict):
                    fid = finding.get("finding_id")
                    if isinstance(fid, str):
                        seen.add(fid)
    for finding in findings:
        if finding["finding_id"] in seen:
            _fail("duplicate_finding_id")
        seen.add(finding["finding_id"])
    return findings


def normalize_r2_submission(submission: dict, *, expected_plan_sha256: str,
                            expected_r1_bundle_sha256: str,
                            known_finding_ids: set[str] | frozenset[str],
                            r1_seat_owners: dict[str, str],
                            tainted_families: set[str] | frozenset[str],
                            existing_r2: list[dict],
                            allowed_seats: tuple[str, ...] | list[str],
                            reserved_finding_ids: set[str] | frozenset[str] = (),
                            allowed_tiers: tuple[str, ...] | list[str] = _AUDITOR_TIERS,
                            stamp_version: bool = True) -> dict:
    """Validate one R2 cross-review submission, family continuity and cross-examinations."""
    if not isinstance(submission, dict):
        _fail("invalid_r2_submission")
    seat = _require_text(submission.get("seat"), "invalid_seat")
    reject_advisory_in_formal_seat(seat, submission)
    seats = tuple(allowed_seats or ())
    if seat not in seats:
        _fail("invalid_seat")
    tier = _record_audit_tier(submission)
    if tier not in tuple(allowed_tiers or _AUDITOR_TIERS):
        _fail("insufficient_auditor_capability_tier")
    family = _require_text(submission.get("origin_family"), "invalid_origin_family")
    if family == "unknown":
        _fail("invalid_origin_family")
    if submission.get("plan_sha256") != expected_plan_sha256:
        _fail("stale_plan_digest")
    if submission.get("r1_bundle_sha256") != expected_r1_bundle_sha256:
        _fail("stale_r1_bundle_digest")
    verdict = submission.get("verdict")
    if verdict not in VALID_VERDICTS:
        _fail("invalid_verdict")
    if family in set(tainted_families or ()):
        _fail("tainted_author_origin")
    existing = list(existing_r2 or ())
    for other in existing:
        if not isinstance(other, dict):
            _fail("invalid_existing_submission")
        if other.get("seat") == seat:
            _fail("duplicate_seat_submission")
    for other in existing:
        if other.get("seat") != seat and other.get("origin_family") == family:
            _fail("sibling_family_collision")
    known, seat_families, finding_authors = _r1_context(
        r1_seat_owners, seats, known_finding_ids, submission)
    _validate_r2_family(seat, family, submission.get("replacement") is True, seat_families)
    cross = _normalize_cross_examinations(submission, seat, known, finding_authors, seats)
    new_findings = _normalize_r2_new_findings(
        submission, known, existing, reserved_finding_ids)
    result = copy.deepcopy(submission)
    result.update({
        "seat": seat,
        "origin_family": family,
        "capability_tier": tier,
        "plan_sha256": submission.get("plan_sha256"),
        "r1_bundle_sha256": submission.get("r1_bundle_sha256"),
        "verdict": verdict,
        "cross_examinations": cross,
        "new_findings": new_findings,
    })
    if stamp_version:
        result["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return result
