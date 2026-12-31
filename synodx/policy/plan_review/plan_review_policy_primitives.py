"""Layer 2: plan cross-review schemas, constants, error type and validation primitives.

Pure policy primitives: stdlib only, no same-layer sibling imports, no Layer >= 3 imports.
"""

from __future__ import annotations

import hashlib
import re

from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.runtime.io_primitives import HEX40_ANY_RE as _HEX40, HEX64_ANY_RE as _HEX64

PLAN_REVIEW_SCHEMA = "plan-cross-review/1"
SEMANTIC_ANCHOR_SCHEMA = "semantic-anchor/1"
PLAN_APPROVAL_RECEIPT_SCHEMA = "plan-approval-receipt/1"
PLAN_STATES = frozenset({
    "draft", "frozen", "r1_blind", "r2_cross", "approved",
    "changes_requested", "superseded", "gc_archived",
})
TERMINAL_STATES = frozenset({"approved", "changes_requested", "superseded", "gc_archived"})
ALLOWED_TRANSITIONS = {
    "draft": frozenset({"frozen"}),
    "frozen": frozenset({"r1_blind", "superseded"}),
    "r1_blind": frozenset({"r2_cross", "approved", "changes_requested", "superseded"}),
    "r2_cross": frozenset({"approved", "changes_requested", "superseded"}),
    "approved": frozenset({"superseded", "gc_archived"}),
    "changes_requested": frozenset({"superseded", "gc_archived"}),
    "superseded": frozenset({"gc_archived"}),
    "gc_archived": frozenset(),
}
CROSS_REVIEW_MODES = frozenset({"always", "on_disagreement", "off"})
VALID_SEVERITIES = frozenset({"Blocker", "Major", "Minor"})
VALID_STANCES = frozenset({"endorse", "challenge", "supplement"})
VALID_VERDICTS = frozenset({"PASS", "CHANGES_REQUESTED", "HOLD"})
VALID_ADVISORY_VERDICTS = frozenset({"CLEAR", "CONCERNS"})
VALID_ROLES = frozenset({
    "viewer", "operator", "owner", "reviewer", "supervisor", "advisor",
})
ALLOWED_OWNER_RESOLUTION_ACTIONS = frozenset({"retracted_with_counter_evidence"})

_AUDITOR_TIERS = ("tier_s1",)
SEALED_STATES = frozenset({
    "r2_cross", "approved", "changes_requested", "superseded", "gc_archived",
})
_SEALED_STATES = SEALED_STATES
_RESOLVED_WORDS = frozenset({
    "retract", "retracted", "resolve", "resolved", "withdraw", "withdrawn",
    "close", "closed",
})
_RETRACTION_FIELDS = (
    "retracted_finding_ids", "resolved_finding_ids", "closed_finding_ids",
    "retracted_findings", "resolved_findings", "closed_findings",
)
_ROSTER_INTENT_DECLARERS = frozenset({"owner", "operator", "system"})


class PlanCrossReviewPolicyError(ValueError):
    """Policy or validation failure with a stable machine-readable code."""

    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _fail(code: str, message: str | None = None) -> None:
    raise PlanCrossReviewPolicyError(code, message)


def _record_taxonomy_version(record, *, default: int = 1) -> int:
    """Resolve a record's own tier taxonomy version, failing closed on invalid."""
    try:
        return resolve_item_taxonomy_version(record, default=default)
    except ValueError as error:
        _fail(str(error) or "tier_taxonomy_version_invalid")


def _canonical_audit_tier(value, *, version: int = 1) -> str | None:
    """Normalize one tier under `version` and keep canonical audit tiers only."""
    if not isinstance(value, str):
        return None
    try:
        normalized = normalize_capability_tier(value, taxonomy_version=version)
    except ValueError as error:
        _fail(str(error) or "tier_taxonomy_version_invalid")
    return normalized if normalized in AUDIT_RANK else None


def _record_audit_tier(record, *, default: int = 1) -> str | None:
    """Normalize a record's capability_tier by its own taxonomy version."""
    version = _record_taxonomy_version(record, default=default)
    return _canonical_audit_tier(record.get("capability_tier"), version=version)


def is_advisory_seat_role(seat: object) -> bool:
    """Return True only for the canonical 0-vote advisory seat namespace."""
    return isinstance(seat, str) and bool(ADVISORY_ROLE_RE.fullmatch(seat.strip()))


def reject_advisory_in_formal_seat(seat: object,
                                   payload: dict | None = None) -> None:
    """Fail closed when an advisory seat or marker enters the formal quorum."""
    if is_advisory_seat_role(seat):
        _fail("advisory_seat_forbidden_in_formal_quorum")
    if isinstance(payload, dict):
        if payload.get("advisory_only") is True:
            _fail("advisory_seat_forbidden_in_formal_quorum")
        weight = payload.get("voting_weight")
        if type(weight) is int and weight == 0:
            _fail("advisory_seat_forbidden_in_formal_quorum")


def _require_mapping(value: object, code: str) -> dict:
    if not isinstance(value, dict):
        _fail(code)
    return value


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(code)
    return value.strip()


def _require_text_list(value: object, code: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list):
        _fail(code)
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            _fail(code)
        out.append(item.strip())
    if not allow_empty and not out:
        _fail(code)
    return out


def _require_string_list(value: object, code: str) -> list[str]:
    if not isinstance(value, list):
        _fail(code)
    out = []
    for item in value:
        if not isinstance(item, str):
            _fail(code)
        out.append(item.strip())
    return out


def _require_hex(value: object, pattern: re.Pattern, code: str) -> str:
    text = _require_text(value, code)
    if not pattern.fullmatch(text):
        _fail(code)
    return text


def validate_state_transition(current_state: str, next_state: str) -> None:
    """Validate one state-machine edge; terminal states have no outgoing edges."""
    allowed = ALLOWED_TRANSITIONS.get(current_state)
    if allowed is None or next_state not in allowed:
        raise PlanCrossReviewPolicyError("invalid_state_transition")


def normalize_finding(item: dict) -> dict:
    """Validate and canonicalize one structured finding."""
    if not isinstance(item, dict):
        _fail("invalid_finding")
    finding_id = _require_text(item.get("finding_id"), "invalid_finding_id")
    severity = item.get("severity")
    if severity not in VALID_SEVERITIES:
        _fail("invalid_finding_severity")
    return {
        "finding_id": finding_id,
        "severity": severity,
        "category": _require_text(item.get("category"), "invalid_finding_category"),
        "claim": _require_text(item.get("claim"), "invalid_finding_claim"),
        "evidence": _require_text(item.get("evidence"), "invalid_finding_evidence"),
        "suggested_fix": _require_text(
            item.get("suggested_fix"), "invalid_finding_suggested_fix"),
    }


def compute_shared_prefix_sha256(shared_prefix: str) -> str:
    """Compute local UTF-8 construction SHA-256 of the frozen shared prefix (not a server cache-hit claim)."""
    if not isinstance(shared_prefix, str) or not shared_prefix:
        _fail("invalid_plan_review_prefix", "shared_prefix must be a non-empty string")
    return hashlib.sha256(shared_prefix.encode("utf-8")).hexdigest()


def verify_r1_r2_prefix_byte_identity(
    r1_prompt: str,
    r2_prompt: str,
    shared_prefix: str,
) -> str:
    """Verify R1 and R2 prompts start with byte-identical UTF-8 bytes of shared_prefix (fail-closed)."""
    digest = compute_shared_prefix_sha256(shared_prefix)
    if not isinstance(r1_prompt, str) or not isinstance(r2_prompt, str):
        _fail("plan_review_prefix_drift", "R1/R2 prompts must be strings")
    prefix_bytes = shared_prefix.encode("utf-8")
    if (not r1_prompt.encode("utf-8").startswith(prefix_bytes)
            or not r2_prompt.encode("utf-8").startswith(prefix_bytes)):
        _fail(
            "plan_review_prefix_drift",
            "R1/R2 prompts diverged from frozen shared_prefix UTF-8 bytes",
        )
    return digest
