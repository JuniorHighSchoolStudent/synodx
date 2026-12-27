"""Layer 2: plan convergence, retraction, owner resolution and consensus evaluation."""

from __future__ import annotations

import copy

from .plan_review_policy_primitives import (
    _RESOLVED_WORDS,
    _RETRACTION_FIELDS,
    ALLOWED_OWNER_RESOLUTION_ACTIONS,
    _fail,
    _require_text,
)


def _ordered_unique(values):
    seen, out = set(), []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _submissions_by_seat(submissions):
    mapping = {}
    for submission in submissions or ():
        if isinstance(submission, dict) and isinstance(submission.get("seat"), str):
            mapping.setdefault(submission["seat"], []).append(submission)
    return mapping


def _collect_plan_findings(record):
    entries = []
    for submission in record.get("r1_submissions") or ():
        if not isinstance(submission, dict):
            continue
        seat = submission.get("seat")
        for finding in submission.get("findings") or ():
            if isinstance(finding, dict):
                fid = finding.get("finding_id")
                if isinstance(fid, str):
                    entries.append((fid, finding.get("severity"), seat, "r1"))
    for submission in record.get("r2_submissions") or ():
        if not isinstance(submission, dict):
            continue
        seat = submission.get("seat")
        for key in ("new_findings", "findings"):
            for finding in submission.get(key) or ():
                if isinstance(finding, dict):
                    fid = finding.get("finding_id")
                    if isinstance(fid, str):
                        entries.append((fid, finding.get("severity"), seat, "r2"))
    unique, seen = [], set()
    for entry in entries:
        if entry[0] not in seen:
            seen.add(entry[0])
            unique.append(entry)
    return unique


def _finding_id_from(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("finding_id", "finding_ref", "id"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _explicit_retracted_ids(submission):
    ids, markers = set(), False
    for field in _RETRACTION_FIELDS:
        if field in submission:
            markers = True
            raw = submission.get(field)
            if isinstance(raw, list):
                for item in raw:
                    fid = _finding_id_from(item)
                    if fid:
                        ids.add(fid)
            elif isinstance(raw, dict):
                for key in raw:
                    if isinstance(key, str):
                        ids.add(key)
    for field in ("finding_resolutions", "finding_statuses", "resolution_statuses"):
        raw = submission.get(field)
        if field in submission:
            markers = True
        if isinstance(raw, dict):
            for key, value in raw.items():
                if (isinstance(key, str) and isinstance(value, str)
                        and value.strip().lower() in _RESOLVED_WORDS):
                    ids.add(key)
    for item in submission.get("cross_examinations") or ():
        if not isinstance(item, dict):
            continue
        resolved_item = False
        for key in ("resolution", "status", "action", "stance"):
            value = item.get(key)
            if isinstance(value, str) and value.strip().lower() in _RESOLVED_WORDS:
                resolved_item = True
        if resolved_item:
            markers = True
            fid = _finding_id_from(item.get("finding_ref"))
            if fid:
                ids.add(fid)
    return ids, markers


def _author_resolved_finding(finding_id, author_seat, r1_by_seat, r2_by_seat):
    if not isinstance(author_seat, str):
        return False
    for submission in r2_by_seat.get(author_seat, ()):
        if submission.get("replacement") is True:
            continue
        if submission.get("verdict") != "PASS":
            continue
        explicit, markers = _explicit_retracted_ids(submission)
        if finding_id in explicit:
            return True
        if not markers:
            return True
    return False


def normalize_owner_resolution(raw: object) -> dict:
    """Validate one owner resolution with an explicit target and evidence."""
    if not isinstance(raw, dict):
        _fail("invalid_owner_resolution")
    action = raw.get("action")
    if action not in ALLOWED_OWNER_RESOLUTION_ACTIONS:
        _fail("invalid_owner_resolution_action")
    targets: list[str] = []
    if "finding_id" in raw:
        targets.append(_require_text(
            raw.get("finding_id"), "invalid_owner_resolution_finding_id"))
    if "finding_ids" in raw:
        raw_ids = raw.get("finding_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            _fail("invalid_owner_resolution_finding_ids")
        for item in raw_ids:
            targets.append(_require_text(item, "invalid_owner_resolution_finding_ids"))
    targets = _ordered_unique(targets)
    if not targets:
        _fail("invalid_owner_resolution_target")
    evidence = _require_text(raw.get("evidence"), "invalid_owner_resolution_evidence")
    result = copy.deepcopy(raw)
    result.update({
        "action": action,
        "finding_id": targets[0],
        "finding_ids": targets,
        "evidence": evidence,
    })
    return result


def _owner_resolution_records(record):
    records = []
    for key in ("owner_resolution", "owner_resolutions"):
        if key not in record:
            continue
        raw = record.get(key)
        if raw is None:
            continue
        if isinstance(raw, dict):
            items = [raw]
        elif isinstance(raw, list):
            items = raw
        else:
            _fail("invalid_owner_resolution")
        records.extend(normalize_owner_resolution(item) for item in items)
    return records


def _owner_resolution_covers(resolutions, finding_id):
    return any(finding_id in resolution["finding_ids"]
               for resolution in resolutions)


def evaluate_plan_convergence(record: dict) -> dict:
    """Evaluate seat coverage, blockers and consensus without majority override of required seats."""
    if not isinstance(record, dict):
        _fail("invalid_plan_record")
    required_raw = record.get("required_seats") or []
    required = [seat for seat in required_raw if isinstance(seat, str)]
    r1_by = _submissions_by_seat(record.get("r1_submissions"))
    r2_by = _submissions_by_seat(record.get("r2_submissions"))
    missing = [seat for seat in required if seat not in r1_by]
    all_voted = bool(required) and not missing
    effective = {}
    for seat in required:
        if r2_by.get(seat):
            effective[seat] = r2_by[seat][-1].get("verdict")
        elif r1_by.get(seat):
            effective[seat] = r1_by[seat][-1].get("verdict")
        else:
            effective[seat] = None
    maintains_dissent = any(
        verdict in ("CHANGES_REQUESTED", "HOLD") for verdict in effective.values())
    findings = _collect_plan_findings(record)
    resolutions = _owner_resolution_records(record)
    open_blockers = []
    for fid, severity, author_seat, origin in findings:
        if severity != "Blocker":
            continue
        resolved = (origin == "r1"
                    and _author_resolved_finding(fid, author_seat, r1_by, r2_by))
        if not resolved and not maintains_dissent:
            resolved = _owner_resolution_covers(resolutions, fid)
        if not resolved:
            open_blockers.append(fid)
    open_blockers = _ordered_unique(open_blockers)
    all_pass = (all(effective.get(seat) == "PASS" for seat in required)
                if required else False)
    converged = ("approved" if all_voted and not open_blockers and all_pass
                 else "changes_requested")
    pass_count = sum(1 for seat in required if effective.get(seat) == "PASS")
    majority_pass = bool(required) and pass_count > len(required) / 2
    override_blocked = (converged != "approved" and majority_pass
                        and (bool(open_blockers) or maintains_dissent))
    stances = {}
    for submissions in r2_by.values():
        for submission in submissions:
            for item in submission.get("cross_examinations") or ():
                if isinstance(item, dict):
                    ref, stance = item.get("finding_ref"), item.get("stance")
                    if isinstance(ref, str) and isinstance(stance, str):
                        stances.setdefault(ref, set()).add(stance)
    all_ids = _ordered_unique(
        [entry[0] for entry in findings] + list(stances.keys()) + open_blockers)
    consensus = [fid for fid in all_ids
                 if "endorse" in stances.get(fid, set())
                 and "challenge" not in stances.get(fid, set())]
    disputed = [fid for fid in all_ids
                if "challenge" in stances.get(fid, set()) or fid in open_blockers]
    return {
        "converged_status": converged,
        "all_required_seats_voted": all_voted,
        "missing_seats": missing,
        "open_blocker_ids": open_blockers,
        "consensus_findings": consensus,
        "disputed_findings": disputed,
        "majority_override_blocked": override_blocked,
    }
