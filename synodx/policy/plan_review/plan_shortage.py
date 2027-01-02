"""Project-authorized shortage rule for formal major plan reviews only."""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import json

from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version,
)
from synodx.policy.plan_review.review_scope_cascade_rules import RoutineReviewScopePolicyError


S1_REVIEW_MODES = frozenset({"legacy", "dual_s1", "dual_s1_or_mixed"})
DUAL_SEATS = ("REVIEW-1", "REVIEW-2")
SHORTAGE_SEATS = (*DUAL_SEATS, "REVIEW-3")
SHORTAGE_TIERS = {"REVIEW": "tier_s2", "SUP": "tier_s1"}
DUAL_TIERS = {"REVIEW": "tier_s1", "SUP": "tier_s1"}
SHORTAGE_KEY = "s1_review_decision"
SHORTAGE_SCHEMA = "s1-review-decision/1"
POOL_GAPS = frozenset({"insufficient_cross_family_audit_pool", "insufficient_distinct_audit_families"})


def enabled(config: Mapping | None) -> bool:
    """Only the new reviewer-only policy replaces the legacy combined quorum."""
    return bool(isinstance(config, Mapping) and config.get("s1_review_mode") in ("dual_s1", "dual_s1_or_mixed")
                and config.get("quorum_min_reviewers", 2) <= 2
                and config.get("quorum_min_supervisors", 1) <= 1)


def expected_tier(seat, mixed):
    return "tier_s2" if mixed and seat in SHORTAGE_SEATS[1:] else "tier_s1"


def _digest(body):
    data = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode("utf-8")).hexdigest()


def freeze_shortage(decision, plan: Mapping) -> dict:
    """Bind the scheduler decision to the immutable plan identity and its authors."""
    body = dict(decision, anchor_digest=_digest(plan["anchor"]),
                authors=sorted(plan["tainted_families"]), plan_id=plan["plan_id"])
    return {**body, "snapshot_digest": _digest(body)}


def bind_first_replacement(plan, phase, row):
    """Keep the original decision immutable and bind the new family in the seat transaction."""
    if SHORTAGE_KEY not in plan or row["seat"] != DUAL_SEATS[0]:
        return
    original = plan[SHORTAGE_KEY]["s1_family"]
    if phase == "r2":
        original = plan.get("s1_replacements", {}).get("r1", original)
    if row["origin_family"] != original:
        plan.setdefault("s1_replacements", {})[phase] = row["origin_family"]
    elif phase in plan.get("s1_replacements", {}):
        del plan["s1_replacements"][phase]
        if not plan["s1_replacements"]:
            del plan["s1_replacements"]


def _check_shortage_seats(record, snapshot):
    mixed = snapshot["mixed"]
    changes = record.get("s1_replacements", {})
    if not isinstance(changes, dict) or changes.keys() - {"r1", "r2"}:
        return False
    initial = snapshot["s1_family"]
    blind = changes.get("r1", initial)
    cross = changes.get("r2", blind)
    if ("r1" in changes and blind == initial) or ("r2" in changes and cross == blind):
        return False
    witnessed = set()
    required = SHORTAGE_SEATS if mixed else DUAL_SEATS
    for key in ("r1_submissions", "r2_submissions", "r1_seats", "r2_seats", "r2_seat_roster"):
        if key not in record:
            continue
        rows = record[key]
        if key == "r2_seat_roster" and rows is None:
            continue
        if key == "r2_seat_roster" and isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            return False
        families, seats = set(snapshot["authors"]), set()
        for row in rows:
            if not isinstance(row, Mapping):
                return False
            seat, family = row.get("seat"), row.get("origin_family")
            if seat not in required or seat in seats:
                return False
            if not isinstance(family, str) or not family or family == "unknown" or family in families:
                return False
            if row.get("capability_tier") != expected_tier(seat, mixed):
                return False
            if seat == DUAL_SEATS[0]:
                phase = key[:2]
                if family != (blind if phase == "r1" else cross):
                    return False
                if phase == "r2" and phase in changes and key != "r2_seats" and row.get("replacement") is not True:
                    return False
                witnessed.add(phase)
            families.add(family)
            seats.add(seat)
        if (record.get("state") == "approved" or record.get("status") == "approved") and len(seats) != len(required):
            return False
    return changes.keys() <= witnessed


def validate_shortage(record: Mapping) -> dict:
    """Validate both frozen ledgers and receipts, including incomplete blind rounds."""
    proof = record.get(SHORTAGE_KEY)
    if not isinstance(proof, dict):
        raise RoutineReviewScopePolicyError("invalid_plan_s1_shortage")
    body = {k: v for k, v in proof.items() if k != "snapshot_digest"}
    mixed = body.get("mixed")
    required = SHORTAGE_SEATS if mixed else DUAL_SEATS
    floors = SHORTAGE_TIERS if mixed else DUAL_TIERS
    anchor = record.get("anchor")
    expected_anchor = _digest(anchor) if isinstance(anchor, dict) else record.get("anchor_digest")
    if not (
        body.get("schema") == SHORTAGE_SCHEMA and type(mixed) is bool
        and (body.get("reason") in POOL_GAPS if mixed else body.get("reason") == "full_s1")
        and body.get("plan_id") == record.get("plan_id")
        and body.get("anchor_digest") == expected_anchor
        and body.get("authors") == sorted(record.get("tainted_families") or ())
        and isinstance(body.get("project_id"), str) and bool(body["project_id"])
        and type(body.get("evaluated_at")) is int and body["evaluated_at"] > 0
        and all(isinstance(body.get(k), str) and len(body[k]) == 64 for k in ("policy_digest", "roster_digest"))
        and body.get("s1_family")
        and body["s1_family"] not in body["authors"]
        and proof.get("snapshot_digest") == _digest(body)
        and record.get("review_scope") == "major"
        and record.get("requested_review_scope") == "major"
        and record.get("cross_review_mode") == "always"
        and record.get("review_depth") == "deep"
        and record.get("min_formal_seats") == len(required)
        and record.get("effective_audit_role_min_tiers") == floors
        and sorted(record.get("required_seats") or ()) == list(required)
        and _check_shortage_seats(record, body)
    ):
        raise RoutineReviewScopePolicyError("invalid_plan_s1_shortage")
    return dict(floors)


def seat_policy(mixed: bool) -> dict:
    return {**SHORTAGE_TIERS, "REVIEW-1": "tier_s1"} if mixed else dict(DUAL_TIERS)


def reviewer_roles(config, roles, scope):
    """Recognize explicit reviewer-only S1 quorums, never infer one from a lone reviewer."""
    if not enabled(config) or not isinstance(scope, Mapping) or scope.get("effective_scope") != "major":
        return False
    group = tuple(sorted(roles))
    return group == DUAL_SEATS or (group == SHORTAGE_SEATS and config["s1_review_mode"] == "dual_s1_or_mixed")


def review_group_tiers(rows, config, scope):
    formal = {str(r.get("role")): r for r in rows if not str(r.get("role")).startswith("ADVISORY-")}
    if not reviewer_roles(config, formal, scope):
        return None
    mixed = len(formal) == 3
    for name, row in formal.items():
        if row.get("tier") != expected_tier(name, mixed) or row.get("tier_taxonomy_version") != 2:
            return False, "review_receipt_tier_invalid"
    return True, None


def allocate_review_group(select, mode, probe_budget):
    """Share one probe budget between an S1 pair and its one permitted mixed alternative."""
    first = select(DUAL_SEATS, seat_policy(False), probe_budget)
    if first.get("ok") or mode != "dual_s1_or_mixed":
        return first, DUAL_SEATS, "full_s1"
    gap = (first.get("hold") or {}).get("code")
    if gap not in POOL_GAPS:
        return first, DUAL_SEATS, None
    remaining = (first.get("probe_budget") or {}).get("remaining", 0)
    budget = min(remaining, probe_budget) if probe_budget is not None else remaining
    mixed = select(SHORTAGE_SEATS, seat_policy(True), budget)
    if mixed.get("ok") and budget:
        # A probe for S2 may also have restored a complete pair.
        fresh = select(DUAL_SEATS, seat_policy(False), 0)
        if fresh.get("ok") or (fresh.get("hold") or {}).get("code") not in POOL_GAPS:
            return fresh, DUAL_SEATS, "full_s1"
    return mixed, SHORTAGE_SEATS, gap


_ALLOWED_DEGRADED_TIERS = frozenset({"tier_s2", "tier_e1"})
SCOPED_TIER_POLICIES = frozenset({"legacy", "s2_only", "free_s1_first", "free_s1_only"})
COST_GUARDED_TIER_POLICIES = frozenset({"s2_only", "free_s1_first", "free_s1_only"})


def _live_degraded_review_tiers(effective: Mapping | None) -> tuple[str, ...]:
    cfg = effective if isinstance(effective, Mapping) else {}
    raw = cfg.get("degraded_audit_fallback_tiers")
    if not isinstance(raw, (list, tuple)) or not raw:
        return ("tier_s2",)
    ver = resolve_item_taxonomy_version(cfg, default=CURRENT_TIER_TAXONOMY_VERSION)
    out = tuple(t for x in raw if isinstance(x, str) and x.strip() and (t := normalize_capability_tier(x.strip(), taxonomy_version=ver)) in _ALLOWED_DEGRADED_TIERS)
    return out or ("tier_s2",)


def resolve_scoped_tier_policy(policy: Mapping | None, effective_scope: str) -> tuple[str, bool]:
    """Resolve (effective_tier_policy, allow_paid) for L1 routine or L2 milestone scopes."""
    pol = policy if isinstance(policy, Mapping) else {}
    if effective_scope == "routine":
        raw = str(pol.get("l1_tier_policy") or "legacy").strip()
        eff = "s2_only" if (raw == "legacy" and pol.get("prevent_routine_s1_spillover") is True) else raw
        return (eff if eff in SCOPED_TIER_POLICIES else "legacy"), (pol.get("l1_allow_paid", True) is not False)
    if effective_scope == "milestone":
        raw = str(pol.get("l2_tier_policy") or "legacy").strip()
        return (raw if raw in SCOPED_TIER_POLICIES else "legacy"), (pol.get("l2_allow_paid", True) is not False)
    return "legacy", True


def known_candidate_credit_multiplier(
    row: Mapping, multipliers: Mapping | None, *, tier: str | None = None, prior: Mapping | None = None,
) -> float | None:
    """Resolve candidate credit multiplier; unknown fees remain None and never coerce to zero."""
    from synodx.policy.routing.cost_routing_policy import resolve_config_credit, valid_credit_cost

    pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
    model = str(row.get("model_id") or row.get("model") or "").strip()
    cost, _src = resolve_config_credit(multipliers, model, tier, pool=pool or None, prior=prior)
    if cost is not None:
        return cost
    raw = row.get("credit_multiplier")
    return float(raw) if valid_credit_cost(raw) else None


def is_scoped_review_candidate_allowed(
    tier: str | None, cost: float | None, *, tier_policy: str, allow_paid: bool,
    legacy_block_paid_s1: bool = False,
) -> bool:
    if not allow_paid and cost != 0.0:
        return False
    if tier_policy == "s2_only":
        return tier != "tier_s1"
    if tier_policy == "free_s1_first":
        return not (tier == "tier_s1" and cost != 0.0)
    if tier_policy == "free_s1_only":
        return tier == "tier_s1" and cost == 0.0
    if legacy_block_paid_s1:
        return not (tier == "tier_s1" and (cost is None or cost > 0.0))
    return True


def filter_scoped_review_models(
    models: object, selection_policy: Mapping | None, effective: Mapping | None, *,
    scope: str = "routine", prior: Mapping | None = None, legacy_block_paid_s1: bool = False,
) -> list:
    """Filter candidate models according to L1/L2 tier policy and allow_paid ceiling."""
    if not isinstance(models, (list, tuple)):
        return []
    from synodx.runtime.evidence.capability_evidence_tiers import derive_tier

    sel = selection_policy if isinstance(selection_policy, Mapping) else {}
    eff = effective if isinstance(effective, Mapping) else {}
    overrides = sel.get("model_tier_overrides") or eff.get("model_tier_overrides") or {}
    mults = eff.get("model_credit_multipliers")
    tier_policy, allow_paid = resolve_scoped_tier_policy(eff.get("routine_package_review_policy"), scope)
    kept = []
    for row in models:
        if not isinstance(row, Mapping):
            continue
        pool = str(row.get("backend_pool_id") or row.get("pool") or "").strip()
        model = str(row.get("model_id") or row.get("model") or "").strip()
        tier = derive_tier(
            model, model_tier_overrides=overrides, probed_tier=row.get("capability_tier") or row.get("tier"),
            pool=pool, allow_prior=False, probed_taxonomy_version=resolve_item_taxonomy_version(row, default=1),
        )
        cost = known_candidate_credit_multiplier(row, mults, tier=tier, prior=prior)
        if is_scoped_review_candidate_allowed(
            tier, cost, tier_policy=tier_policy, allow_paid=allow_paid,
            legacy_block_paid_s1=legacy_block_paid_s1,
        ):
            kept.append(row)
    return kept
