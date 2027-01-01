"""Select the single authorized S1-shortage shape for formal plan reviews."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest
from synodx.policy.plan_review.plan_shortage import (
    allocate_review_group, seat_policy, SHORTAGE_KEY, SHORTAGE_SCHEMA, SHORTAGE_SEATS, SHORTAGE_TIERS,
    DUAL_SEATS, DUAL_TIERS, enabled, expected_tier, freeze_shortage,
)
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError, _normalized_roster_tier


@dataclass(frozen=True)
class ShortageDecision:
    policy_digest: str
    project_id: str
    s1_family: str
    reason: str
    roster_digest: str
    evaluated_at: int
    mixed: bool

    def freeze(self, plan, effective):
        if (not enabled(effective) or (self.mixed and effective["s1_review_mode"] != "dual_s1_or_mixed")
                or self.policy_digest != compute_effective_governance_policy_digest(effective)
                or self.project_id != effective.get("project_id")
                or self.evaluated_at != plan["frozen_at"]):
            raise PlanCrossReviewEngineError("plan_policy_digest_drift")
        plan["min_formal_seats"] = len(SHORTAGE_SEATS if self.mixed else DUAL_SEATS)
        plan["effective_audit_role_min_tiers"] = dict(SHORTAGE_TIERS if self.mixed else DUAL_TIERS)
        plan[SHORTAGE_KEY] = freeze_shortage({"schema": SHORTAGE_SCHEMA, **vars(self)}, plan)


def _resume_group(select, arguments, snap, record):
    """Keep completed votes for the current round and select only unfilled slots."""
    if error := live_shortage_error(record, snap["effective"]):
        raise PlanCrossReviewEngineError(error)
    proof = record[SHORTAGE_KEY]
    mixed = proof["mixed"]
    roles = SHORTAGE_SEATS if mixed else DUAL_SEATS
    policy = dict(snap["scoped_selection_policy"], audit_role_min_tiers=seat_policy(mixed))
    snap["scoped_selection_policy"] = policy
    snap["scope_resolution"].update(
        effective_audit_role_min_tiers=dict(SHORTAGE_TIERS if mixed else DUAL_TIERS),
        min_formal_seats=len(roles))
    field = "r1_submissions" if record["state"] == "r1_blind" else "r2_submissions"
    completed = {s["seat"]: s for s in record[field]}
    pending = tuple(name for name in roles if name not in completed)
    excluded = set(arguments["tainted_families"])
    excluded.update(s["origin_family"] for s in completed.values())
    excluded.update(s["origin_family"] for s in record["r1_submissions"] if s["seat"] in completed)
    rows = []
    for name, sub in completed.items():
        pool, model = sub["actor_id"].split(":", 1)
        rows.append(dict(role=name, pool=pool, model=model, origin_family=sub["origin_family"],
                         capability_tier=sub["capability_tier"]))
    result = {"ok": True}
    if pending:
        result = select(**dict(arguments, include_advisory=False, formal_roles=pending,
                               selection_policy=policy, tainted_families=tuple(sorted(excluded))))
        fresh = result.get("audit_seats") or ()
        if not result.get("ok") or {row.get("role") for row in fresh} != set(pending):
            raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool")
        for row in fresh:
            if ((row.get("tier") or row.get("capability_tier")) != expected_tier(row["role"], mixed)
                    or (row.get("family") or row.get("origin_family")) in excluded):
                raise PlanCrossReviewEngineError("invalid_s1_review_roster")
        rows.extend(fresh)
    decision = ShortageDecision(proof["policy_digest"], proof["project_id"], proof["s1_family"],
                                proof["reason"], proof["roster_digest"], proof["evaluated_at"], mixed)
    return dict(result, audit_seats=rows), decision


def choose_plan_seats(select, arguments, snap, *, audit_roles, review_scope, resume_record=None):
    """Normal pair first. The third reviewer compensates only for a missing second S1."""
    cfg = snap["effective"]
    scope = snap["scope_resolution"]
    if (not enabled(cfg) or review_scope != "major" or scope.get("effective_scope") != "major"):
        return select(**arguments), None
    if audit_roles is not None:
        raise PlanCrossReviewEngineError("s1_review_roles_controlled_by_policy")
    if resume_record and SHORTAGE_KEY in resume_record:
        return _resume_group(select, arguments, snap, resume_record)

    def select_group(roles, tiers, budget):
        policy = dict(snap["scoped_selection_policy"], audit_role_min_tiers=tiers)
        return select(**dict(arguments, include_advisory=False, formal_roles=roles, selection_policy=policy,
                             probe_budget=budget, allow_probe=bool(budget),
                             refresh_stale=bool(budget and arguments["refresh_stale"])))

    result, required, gap = allocate_review_group(select_group, cfg["s1_review_mode"], arguments["probe_budget"])
    if not result.get("ok"):
        raise PlanCrossReviewEngineError("insufficient_cross_family_plan_review_pool")
    mixed = required == SHORTAGE_SEATS
    policy = dict(snap["scoped_selection_policy"], audit_role_min_tiers=seat_policy(mixed))
    roster = result["allocation"]["audit_assignments"]
    if set(roster) != set(required):
        raise PlanCrossReviewEngineError("invalid_s1_review_roster")
    families = set(arguments["tainted_families"])
    facts = []
    for name in required:
        row = roster[name]
        family = row.get("origin_family") or row.get("family")
        tier = row.get("capability_tier") or row.get("tier")
        if not family or family in families or tier != expected_tier(name, mixed):
            raise PlanCrossReviewEngineError("invalid_s1_review_roster")
        families.add(family)
        facts.append((name, family, tier, row.get("profile_id"), row.get("expires_at")))
    decision = ShortageDecision(snap["policy_digest"], cfg["project_id"], facts[0][1],
                                gap, canonical_digest(facts), arguments["now_ts"], mixed)
    scope.update(effective_audit_role_min_tiers=dict(SHORTAGE_TIERS if mixed else DUAL_TIERS),
                 min_formal_seats=len(required))
    snap["scoped_selection_policy"] = policy
    return result, decision


def live_shortage_error(record: Mapping, effective: Mapping | None):
    if SHORTAGE_KEY not in record:
        return None
    proof = record[SHORTAGE_KEY]
    if not enabled(effective) or (proof["mixed"] and effective.get("s1_review_mode") != "dual_s1_or_mixed"):
        return "plan_s1_shortage_not_enabled"
    if (proof["policy_digest"] != compute_effective_governance_policy_digest(effective)
            or proof.get("project_id") != effective.get("project_id")):
        return "plan_policy_digest_drift"
    return None


def _advisory_kwargs(effective: Mapping) -> dict:
    raw_strategy = str(effective.get("audit_quorum_shortage_strategy") or "strict_hold")
    strategy = "advisory_plus_1r1s" if raw_strategy == "advisory_plus_2r1s_degraded" else raw_strategy
    return {
        "audit_quorum_shortage_strategy": strategy,
        "quorum_shortage_min_reviewers": int(effective.get("quorum_shortage_min_reviewers", 1)),
        "quorum_shortage_min_supervisors": int(effective.get("quorum_shortage_min_supervisors", 1)),
        "degraded_audit_fallback_tiers": tuple(effective.get("degraded_audit_fallback_tiers") or ("tier_s2",)),
        "advisory_seats_enabled": bool(effective.get("advisory_seats_enabled", True)),
        "advisory_seat_count": int(effective.get("advisory_seat_count", 1)),
    }


def _check_per_seat_parity(receipt_seats: list[dict], ledger_subs: list[dict]) -> str | None:
    by_seat = {
        str(sub.get("seat") or ""): sub
        for sub in ledger_subs
        if isinstance(sub, Mapping) and isinstance(sub.get("seat"), str)
    }
    for ref in receipt_seats:
        seat = str(ref.get("seat") or "")
        sub = by_seat.get(seat)
        if not isinstance(sub, Mapping):
            return "plan_receipt_seat_mismatch"
        if str(ref.get("origin_family") or "").strip() != str(sub.get("origin_family") or "").strip():
            return "plan_receipt_seat_mismatch"
        if ref.get("capability_tier") is not None:
            ref_tier = _normalized_roster_tier(ref)
            sub_tier = _normalized_roster_tier(sub)
            if ref_tier is None or sub_tier is None or ref_tier != sub_tier:
                return "plan_receipt_seat_mismatch"
    return None
