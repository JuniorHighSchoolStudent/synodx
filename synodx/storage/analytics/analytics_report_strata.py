"""Stratum universe, audit-seat eligibility and drift attribution (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.policy.allocator.capability_evidence_allocation_options import quorum_audit_roles
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.policy.config.model_selection_config_helper import parse_role_binding_target
from synodx.policy.routing.user_selection_policy import evaluate_pool_role_allowed
from synodx.storage.analytics.analytics_report_facts import _is_audit_role, _record_credit, _report_model_allowed, _report_normalize_tier, _report_pool_enabled, _report_record_profile, _report_resolve_pool_facts


def _drift_attribution(records: list[dict], effective: Mapping) -> str:
    codes = " ".join(str(r.get("error_code") or "").lower() for r in records)
    if any(k in codes for k in ("cooldown", "timeout", "consecutive_failures")):
        return "cooldown"
    for record in records:
        decision = record.get("scheduling_decision")
        if isinstance(decision, Mapping):
            skipped = decision.get("skipped_preferred_models")
            if (isinstance(skipped, Sequence)
                    and not isinstance(skipped, (str, bytes))
                    and bool(skipped)):
                return "allowlist"
        elif "allowlist" in str(decision or "").lower():
            return "allowlist"
    if effective.get("pool_allowed_roles") or effective.get("role_acl"):
        return "role_acl"
    return "weight_drift"


def _report_concrete_audit_seats(effective: Mapping) -> list[str]:
    """Concrete quorum seats; never group prefixes like REVIEW/SUP/AUDIT."""
    seats = list(quorum_audit_roles(effective))
    if seats:
        return seats
    if ("quorum_min_reviewers" not in effective
            and "quorum_min_supervisors" not in effective):
        return ["REVIEW-1", "REVIEW-2", "SUP-1"]
    return []


def _report_pool_matches_binding(pool: str, raw_binding: str,
                                 facts: dict | None = None) -> bool:
    """Check whether a pool satisfies one role_model_bindings target."""
    tok = raw_binding.strip()
    if not tok:
        return True
    try:
        kind, target = parse_role_binding_target(tok)
    except ValueError:
        return False
    members = None
    if isinstance(facts, Mapping):
        members_map = facts.get("members")
        if isinstance(members_map, Mapping):
            members = members_map.get(pool)
    if kind == "profile":
        bound_pool, bound_model = target.split(":", 1)
        if bound_pool.strip() != pool:
            return False
        if members and bound_model.strip() not in members:
            return False
        return True
    if kind == "model":
        if members:
            return target in members
        return True
    if ":" in target:
        bound_pool, bound_model = target.split(":", 1)
        if bound_pool.strip() != pool:
            return False
        if members:
            return bound_model.strip() in members
        return True
    if members:
        return target in members
    return True


def _report_audit_role_rank(seat: str, tiers: Mapping | None, *,
                            container_version=None) -> int:
    """Resolve one seat's minimum audit tier rank, defaulting to tier_s1."""
    ver = resolve_item_taxonomy_version(tiers, container_version, default=1)
    if isinstance(tiers, Mapping):
        value = _report_normalize_tier(tiers.get(seat), ver)
        if value in AUDIT_RANK:
            return AUDIT_RANK[value]
        prefixes = [
            key for key, tier in tiers.items()
            if isinstance(key, str) and seat.startswith(key)
            and _report_normalize_tier(tier, ver) in AUDIT_RANK
        ]
        if prefixes:
            key = max(prefixes, key=len)
            norm = _report_normalize_tier(tiers[key], ver)
            if norm in AUDIT_RANK:
                return AUDIT_RANK[norm]
    return AUDIT_RANK["tier_s1"]


def _report_model_matches_binding(
    pool: str, model: str, raw_binding: str,
) -> bool:
    """Check whether one concrete (pool, model) satisfies a role binding."""
    tok = raw_binding.strip()
    if not tok:
        return True
    try:
        kind, target = parse_role_binding_target(tok)
    except ValueError:
        return False
    if kind == "profile":
        bound_pool, bound_model = target.split(":", 1)
        return bound_pool.strip() == pool and bound_model.strip() == model
    if kind == "model":
        return target == model
    if ":" in target:
        bound_pool, bound_model = target.split(":", 1)
        return bound_pool.strip() == pool and bound_model.strip() == model
    return target == model


def _report_model_clears_audit_seat(
    pool: str, model: str, seat: str, min_rank: int,
    binding: str | None, facts: Mapping,
) -> bool:
    """Check one model clears a seat's binding and audit tier floor."""
    if isinstance(binding, str) and not _report_model_matches_binding(
            pool, model, binding):
        return False
    official = (facts.get("audit_model_tiers") or {}).get((pool, model))
    if official is not None:
        norm = normalize_capability_tier(
            official, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        return AUDIT_RANK.get(norm, 0) >= min_rank
    if (pool, model) in (facts.get("observed_audit_models") or set()):
        return True
    return False


def _report_pool_audit_seat_eligible(
    pool: str, facts: dict | None, effective: Mapping,
) -> bool:
    """Jointly check per-seat binding and tier floor for one pool."""
    allowed_map = effective.get("pool_allowed_roles")
    policy = ({"pool_allowed_roles": allowed_map}
              if isinstance(allowed_map, Mapping) else None)
    bindings = effective.get("role_model_bindings")
    bindings = bindings if isinstance(bindings, Mapping) else {}
    tiers = effective.get("audit_role_min_tiers")
    tiers = tiers if isinstance(tiers, Mapping) else None
    for seat in _report_concrete_audit_seats(effective):
        if policy is not None and not evaluate_pool_role_allowed(
                pool, seat, policy):
            continue
        binding = bindings.get(seat)
        min_rank = _report_audit_role_rank(
            seat, tiers,
            container_version=effective.get("tier_taxonomy_version"))
        members = None
        if isinstance(facts, Mapping):
            members = (facts.get("members") or {}).get(pool)
        if members:
            if any(_report_model_clears_audit_seat(
                    pool, m, seat, min_rank, binding, facts) for m in members):
                return True
        elif facts is None:
            if not isinstance(binding, str) or _report_pool_matches_binding(
                    pool, binding, None):
                return True
        elif pool in (facts.get("observed_audit") or set()):
            if not isinstance(binding, str) or _report_pool_matches_binding(
                    pool, binding, facts):
                return True
    return False


def _report_pool_role_eligible(pool: str, family: str, allowed_map) -> bool:
    if not isinstance(allowed_map, Mapping):
        return True
    raw_rules = allowed_map.get(pool)
    if not raw_rules:
        return True
    if not isinstance(raw_rules, (list, tuple, set, frozenset)):
        return False
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, str):
            continue
        rule = raw_rule.strip()
        if family == "audit":
            if (rule in ("AUDIT", "REVIEW", "SUP")
                    or rule.startswith("REVIEW-") or rule.startswith("SUP-")):
                return True
        elif rule == "EXEC" or rule.startswith("EXEC-"):
            return True
    return False


def _report_stratum_universe(stratum: str, facts: dict,
                             effective: Mapping) -> set[str]:
    allowed_map = effective.get("pool_allowed_roles")
    family = "audit" if stratum == "audit" else "exec"
    eligible: set[str] = set()
    for pool in facts["pools"]:
        if not _report_pool_enabled(pool, effective):
            continue
        if not _report_pool_role_eligible(pool, family, allowed_map):
            continue
        if stratum == "audit":
            if not _report_pool_audit_seat_eligible(pool, facts, effective):
                continue
        credits = facts["credits"].get(pool, set())
        if stratum == "free_exec":
            if any(credit == 0.0 for credit in credits):
                eligible.add(pool)
        elif stratum == "paid_exec":
            if any(credit > 0.0 for credit in credits):
                eligible.add(pool)
        else:
            eligible.add(pool)
    return eligible


def _report_record_in_stratum(record: dict, stratum: str,
                              effective: Mapping,
                              profile: Mapping | None = None,
                              facts: dict | None = None) -> bool:
    pool = str(record.get("pool") or "unknown")
    if not _report_pool_enabled(pool, effective):
        return False
    allowed_map = effective.get("pool_allowed_roles")
    family = "audit" if stratum == "audit" else "exec"
    if not _report_pool_role_eligible(pool, family, allowed_map):
        return False
    if (stratum == "audit"
            and not _report_pool_audit_seat_eligible(pool, facts, effective)):
        return False
    model = str(record.get("model") or "").strip()
    if (model and model != "unknown"
            and not _report_model_allowed(pool, model, effective, profile)):
        return False
    if _is_audit_role(record.get("role")):
        return stratum == "audit"
    if stratum == "audit":
        return False
    credit = _record_credit(record)
    if stratum == "free_exec":
        return credit == 0.0
    if stratum == "paid_exec":
        return credit is not None and credit > 0
    return True


def _report_stratum_records(records: list[dict], stratum: str,
                            effective: Mapping,
                            facts: dict | None = None) -> list[dict]:
    selected: list[dict] = []
    for record in records:
        profile = _report_record_profile(record, facts)
        if _report_record_in_stratum(
                record, stratum, effective, profile, facts):
            selected.append(record)
    return selected


def _report_stratum_counts(records: list[dict], stratum: str,
                           effective: Mapping,
                           facts: dict | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        profile = _report_record_profile(record, facts)
        if not _report_record_in_stratum(
                record, stratum, effective, profile, facts):
            continue
        pool = str(record.get("pool") or "unknown")
        counts[pool] = counts.get(pool, 0) + 1
    return counts


def _report_pool_weight(pool: str, weights) -> float:
    raw = weights.get(pool, 1.0) if isinstance(weights, Mapping) else 1.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 1.0
    if not math.isfinite(raw) or raw < 0:
        return 1.0
    return float(raw)


def _report_strata(records: list[dict], effective: Mapping, prior=None,
                   project_root=None) -> dict:
    facts = _report_resolve_pool_facts(records, effective, prior, project_root)
    weights = effective.get("pool_usage_weights")
    weights = weights if isinstance(weights, Mapping) else {}
    result: dict = {}
    for name in ("free_exec", "paid_exec", "audit"):
        counts = _report_stratum_counts(records, name, effective, facts)
        universe = set(counts) | _report_stratum_universe(name, facts, effective)
        pool_weights = {pool: _report_pool_weight(pool, weights) for pool in universe}
        weight_sum = sum(pool_weights.values())
        total = sum(counts.get(pool, 0) for pool in universe)
        target_share: dict[str, float] = {}
        actual_share: dict[str, float] = {}
        raw_delta = 0.0
        for pool in sorted(universe):
            raw_target = (pool_weights[pool] / weight_sum if weight_sum > 0
                          else (1.0 / len(universe) if universe else 0.0))
            raw_actual = counts.get(pool, 0) / total if total else 0.0
            target_share[pool] = round(raw_target, 4)
            actual_share[pool] = round(raw_actual, 4)
            raw_delta = max(raw_delta, abs(raw_actual - raw_target))
        alert = total >= 4 and round(raw_delta, 9) > 0.20
        stratum_records = (
            _report_stratum_records(records, name, effective, facts)
            if alert else [])
        result[name] = {
            "calls": total,
            "target_share": target_share,
            "actual_share": actual_share,
            "drift_delta": round(raw_delta, 4),
            "weight_drift_alert": alert,
            "attribution": (_drift_attribution(stratum_records, effective)
                            if alert else None),
        }
    return result
