"""Pure stage review budget gate.

Stdlib only, no filesystem/network IO, no state mutation. Callers pass plain
mappings for the stage ``state`` and ``policy`` and the requested ``action``
(``submit``, ``revise`` or ``approve``). Any missing, unknown or malformed
value fails closed with ``decision == "hold"``.
"""

from __future__ import annotations

from collections.abc import Mapping

ACTIONS = ("submit", "revise", "approve")

POLICY_FIELDS = frozenset({
    "stage",
    "scope",
    "version",
    "cost_enabled",
    "cost_limit",
    "time_limit",
    "count_limit",
    "max_revisions",
    "max_stall",
    "min_independent_evidence",
    "required_formal_voters",
    "auto_approval_enabled",
})

STATE_FIELDS = frozenset({
    "stage",
    "scope",
    "version",
    "budget_state",
    "user_authorized",
    "blockers",
    "cost_used",
    "time_used",
    "count_used",
    "cost_reserved",
    "time_reserved",
    "count_reserved",
    "plan_approved",
    "implementation_authorized",
    "plan_reopened",
    "formal_votes",
    "evidence",
    "review_comments",
    "user_revision_allowed",
    "revision_count",
    "stall_count",
})

FORMAL_VOTE_FIELDS = frozenset({"voter", "verdict"})
EVIDENCE_FIELDS = frozenset({"evidence_id", "passed", "independent"})
BUDGET_DIMENSIONS = ("cost", "time", "count")
BUDGET_STATES = frozenset({"valid"})
VOTE_VERDICTS = frozenset({"pass", "fail"})


def _hold(reason: str) -> dict:
    return {"decision": "hold", "reason": reason}


def _allow(reason: str) -> dict:
    return {"decision": "allow", "reason": reason}


def _is_nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _is_positive_int(value) -> bool:
    return type(value) is int and value > 0


def _is_bool(value) -> bool:
    return type(value) is bool


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_name(value) -> bool:
    return _is_text(value) and value.strip().lower() != "unknown"


def _validate_voters(voters) -> str | None:
    if not isinstance(voters, list) or not voters:
        return "invalid_required_voters"
    seen: set[str] = set()
    for voter in voters:
        if not _is_name(voter):
            return "invalid_required_voters"
        key = voter.strip()
        if key in seen:
            return "invalid_required_voters"
        seen.add(key)
    return None


def _validate_policy(policy: Mapping) -> str | None:
    keys = set(policy)
    if keys - POLICY_FIELDS:
        return "unknown_policy_field"
    if POLICY_FIELDS - keys:
        return "missing_policy_field"
    if not _is_name(policy["stage"]) or not _is_name(policy["scope"]):
        return "invalid_policy"
    if not _is_nonneg_int(policy["version"]):
        return "invalid_policy"
    if not _is_bool(policy["cost_enabled"]):
        return "invalid_cost_enabled_marker"
    if not _is_bool(policy["auto_approval_enabled"]):
        return "invalid_policy"
    for dim in BUDGET_DIMENSIONS:
        if not _is_nonneg_int(policy[f"{dim}_limit"]):
            return "invalid_policy"
    if not _is_nonneg_int(policy["max_revisions"]):
        return "invalid_max_revisions"
    if not _is_positive_int(policy["max_stall"]):
        return "invalid_max_stall"
    if not _is_positive_int(policy["min_independent_evidence"]):
        return "invalid_min_evidence"
    return _validate_voters(policy["required_formal_voters"])


def _parse_votes(raw) -> tuple[dict[str, str] | None, str | None]:
    if not isinstance(raw, list):
        return None, "invalid_state"
    votes: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != FORMAL_VOTE_FIELDS:
            return None, "invalid_state"
        voter = item["voter"]
        verdict = item["verdict"]
        if not _is_name(voter) or not isinstance(verdict, str):
            return None, "invalid_state"
        if verdict not in VOTE_VERDICTS:
            return None, "unknown_formal_vote_verdict"
        key = voter.strip()
        if key in votes and votes[key] != verdict:
            return None, "formal_vote_conflict"
        votes[key] = verdict
    return votes, None


def _parse_evidence(raw) -> tuple[dict[str, tuple[bool, bool]] | None, str | None]:
    if not isinstance(raw, list):
        return None, "invalid_state"
    evidence: dict[str, tuple[bool, bool]] = {}
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != EVIDENCE_FIELDS:
            return None, "invalid_state"
        evidence_id = item["evidence_id"]
        passed = item["passed"]
        independent = item["independent"]
        if not _is_name(evidence_id):
            return None, "invalid_state"
        if not _is_bool(passed) or not _is_bool(independent):
            return None, "invalid_state"
        key = evidence_id.strip()
        signature = (passed, independent)
        if key in evidence and evidence[key] != signature:
            return None, "evidence_conflict"
        evidence[key] = signature
    return evidence, None


def _validate_comments(comments) -> str | None:
    if not isinstance(comments, list):
        return "invalid_state"
    if any(not _is_text(item) for item in comments):
        return "invalid_state"
    return None


def _validate_state(state: Mapping) -> str | None:
    keys = set(state)
    if keys - STATE_FIELDS:
        return "unknown_state_field"
    if STATE_FIELDS - keys:
        return "missing_state_field"
    if not _is_name(state["stage"]) or not _is_name(state["scope"]):
        return "invalid_state"
    if not _is_nonneg_int(state["version"]):
        return "invalid_state"
    if not isinstance(state["budget_state"], str):
        return "invalid_state"
    for key in (
        "user_authorized",
        "plan_approved",
        "implementation_authorized",
        "plan_reopened",
        "user_revision_allowed",
    ):
        if not _is_bool(state[key]):
            return "invalid_state"
    blockers = state["blockers"]
    if not isinstance(blockers, list):
        return "invalid_state"
    if any(not _is_text(item) for item in blockers):
        return "invalid_state"
    for dim in BUDGET_DIMENSIONS:
        if not _is_nonneg_int(state[f"{dim}_used"]):
            return "invalid_state"
        if not _is_nonneg_int(state[f"{dim}_reserved"]):
            return "invalid_state"
    if not _is_nonneg_int(state["revision_count"]):
        return "invalid_state"
    if not _is_nonneg_int(state["stall_count"]):
        return "invalid_state"
    reason = _validate_comments(state["review_comments"])
    if reason:
        return reason
    _, reason = _parse_votes(state["formal_votes"])
    if reason:
        return reason
    _, reason = _parse_evidence(state["evidence"])
    if reason:
        return reason
    return None


def _budget_reason(state: Mapping, policy: Mapping) -> str | None:
    if not policy["cost_enabled"] and (policy["cost_limit"] or state["cost_used"] or state["cost_reserved"]):
        return "disabled_cost_must_be_zero"
    for dim in BUDGET_DIMENSIONS:
        limit = policy[f"{dim}_limit"]
        used = state[f"{dim}_used"]
        reserved = state[f"{dim}_reserved"]
        if used + reserved > limit:
            return f"{dim}_budget_exceeded"
    return None


def _check_submit(state: Mapping) -> str | None:
    if not state["plan_approved"]:
        return "submit_plan_not_approved"
    if not state["implementation_authorized"]:
        return "submit_not_implementation_authorized"
    if state["plan_reopened"]:
        return "plan_reopen_forbidden"
    return None


def _check_revise(state: Mapping, policy: Mapping) -> str | None:
    if not state["review_comments"]:
        return "revision_comments_missing"
    if not state["user_revision_allowed"]:
        return "revision_not_allowed"
    if state["revision_count"] >= policy["max_revisions"]:
        return "revision_limit_reached"
    if state["stall_count"] >= policy["max_stall"]:
        return "stall_limit_reached"
    return None


def _check_approve(state: Mapping, policy: Mapping) -> str | None:
    if not policy["auto_approval_enabled"]:
        return "auto_approval_disabled"
    votes, _ = _parse_votes(state["formal_votes"])
    assert votes is not None
    for voter in policy["required_formal_voters"]:
        if votes.get(voter.strip()) != "pass":
            return "formal_votes_incomplete"
    if any(verdict != "pass" for verdict in votes.values()):
        return "formal_dissent"
    evidence, _ = _parse_evidence(state["evidence"])
    assert evidence is not None
    passing = sum(
        1 for passed, independent in evidence.values() if passed and independent
    )
    if passing < policy["min_independent_evidence"]:
        return "evidence_insufficient"
    return None


def evaluate_stage_budget(state: Mapping, policy: Mapping, *, action: str) -> dict:
    """Evaluate one stage action against an explicit state/policy snapshot.

    Returns ``{"decision": "allow" | "hold", "reason": str}``. The function is
    pure: it performs no IO and never mutates ``state`` or ``policy``.
    """
    if not isinstance(action, str) or action not in ACTIONS:
        return _hold("invalid_action")
    if not isinstance(state, Mapping) or not isinstance(policy, Mapping):
        return _hold("invalid_input")
    reason = _validate_policy(policy)
    if reason:
        return _hold(reason)
    reason = _validate_state(state)
    if reason:
        return _hold(reason)
    if state["stage"] != policy["stage"]:
        return _hold("stage_mismatch")
    if state["scope"] != policy["scope"]:
        return _hold("scope_mismatch")
    if state["version"] != policy["version"]:
        return _hold("version_mismatch")
    if state["budget_state"] not in BUDGET_STATES:
        return _hold("budget_state_invalid")
    if not state["user_authorized"]:
        return _hold("user_authorization_missing")
    if state["blockers"]:
        return _hold("blocker_present" if action == "approve" else "pending_blocker")
    reason = _budget_reason(state, policy)
    if reason:
        return _hold(reason)
    if action == "submit":
        reason = _check_submit(state)
    elif action == "revise":
        reason = _check_revise(state, policy)
    else:
        reason = _check_approve(state, policy)
    if reason:
        return _hold(reason)
    return _allow(f"{action}_allowed")
