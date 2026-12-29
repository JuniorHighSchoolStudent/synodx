"""Layer 2 pure computation: Config Center pre-apply impact analysis."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from synodx.policy.config.config_governance_digest import (
    compute_effective_governance_policy_digest,
)
from synodx.policy.routing.full_candidate_replay import evaluate_full_candidate_replay
from synodx.policy.routing.pool_gate_policy import normalize_pool_gates

CONFIG_IMPACT_ANALYSIS_SCHEMA = "config-impact-analysis/1"


def _seat_map(allocation_preview: Mapping | None) -> dict[str, dict]:
    if not isinstance(allocation_preview, Mapping) or allocation_preview.get("ok") is not True:
        return {}
    alloc = allocation_preview.get("allocation")
    if not isinstance(alloc, Mapping):
        return {}
    out: dict[str, dict] = {}
    for bucket in ("exec_assignments", "audit_assignments"):
        section = alloc.get(bucket)
        if not isinstance(section, Mapping):
            continue
        for role, cand in section.items():
            if isinstance(cand, Mapping):
                out[str(role)] = {
                    "pool": cand.get("backend_pool_id"),
                    "model": cand.get("model_id"),
                    "family": cand.get("origin_family"),
                }
    for idx, cand in enumerate(alloc.get("advisory_assignments") or (), 1):
        if isinstance(cand, Mapping):
            out[f"ADVISORY-{idx}"] = {
                "pool": cand.get("backend_pool_id"),
                "model": cand.get("model_id"),
                "family": cand.get("origin_family"),
            }
    return out


def _pool_gate_diff(base_eff: Mapping, next_eff: Mapping,
                    candidates: Sequence[Mapping] | None) -> dict:
    base_gates = normalize_pool_gates(base_eff.get("pool_gates") or {})
    next_gates = normalize_pool_gates(next_eff.get("pool_gates") or {})
    base_def = bool(base_eff.get("default_pool_enabled", True))
    next_def = bool(next_eff.get("default_pool_enabled", True))
    pools = set(base_gates) | set(next_gates)
    for row in candidates or ():
        if isinstance(row, Mapping) and row.get("backend_pool_id"):
            pools.add(str(row["backend_pool_id"]))
    enabled, disabled = [], []
    for pool in sorted(pools):
        was = base_gates[pool]["enabled"] if pool in base_gates else base_def
        now = next_gates[pool]["enabled"] if pool in next_gates else next_def
        if not was and now:
            enabled.append(pool)
        elif was and not now:
            disabled.append(pool)
    base_w = base_eff.get("pool_usage_weights") or {}
    next_w = next_eff.get("pool_usage_weights") or {}
    weight_changes = {
        pool: {"before": base_w.get(pool), "after": next_w.get(pool)}
        for pool in sorted(set(base_w) | set(next_w))
        if base_w.get(pool) != next_w.get(pool)
    }
    tracked = (
        "cost_balance_mode", "cost_tolerance_ratio", "cost_tolerance_abs",
        "advisory_seats_enabled", "pricing_catalog_path",
    )
    mode_changes = {
        key: {"before": base_eff.get(key), "after": next_eff.get(key)}
        for key in tracked if base_eff.get(key) != next_eff.get(key)
    }
    base_cal = (base_eff.get("online_calibration_policy") or {}).get("enabled", False)
    next_cal = (next_eff.get("online_calibration_policy") or {}).get("enabled", False)
    if base_cal != next_cal:
        mode_changes["online_calibration_enabled"] = {"before": base_cal, "after": next_cal}
    return {
        "enabled_pools": enabled,
        "disabled_pools": disabled,
        "weight_changes": weight_changes,
        "mode_changes": mode_changes,
    }


def _seat_allocation_diff(base_alloc: Mapping | None, next_alloc: Mapping | None) -> dict:
    if not isinstance(base_alloc, Mapping) and not isinstance(next_alloc, Mapping):
        return {
            "status_transition": "unavailable", "quorum_preserved": None,
            "changed_seats": [], "added_seats": [], "removed_seats": [],
            "next_hold_reason": None,
        }
    base_ok = isinstance(base_alloc, Mapping) and base_alloc.get("ok") is True
    next_ok = isinstance(next_alloc, Mapping) and next_alloc.get("ok") is True
    transition = (f"{'ok' if base_ok else 'hold'}->{'ok' if next_ok else 'hold'}"
                  if isinstance(base_alloc, Mapping) and isinstance(next_alloc, Mapping)
                  else ("next_ok" if next_ok else "next_hold"))
    before_map, after_map = _seat_map(base_alloc), _seat_map(next_alloc)
    changed, added, removed = [], [], []
    for role in sorted(set(before_map) | set(after_map)):
        if role not in before_map:
            added.append({"role": role, "after": after_map[role]})
        elif role not in after_map:
            removed.append({"role": role, "before": before_map[role]})
        elif before_map[role] != after_map[role]:
            changed.append({"role": role, "before": before_map[role], "after": after_map[role]})
    return {
        "status_transition": transition,
        "quorum_preserved": bool(next_ok),
        "changed_seats": changed,
        "added_seats": added,
        "removed_seats": removed,
        "next_hold_reason": (next_alloc.get("hold_reason")
                             if isinstance(next_alloc, Mapping) else None),
    }


def _replay_impact(base_eff: Mapping, next_eff: Mapping, *,
                   candidates: Sequence[Mapping] | None,
                   telemetry_records: Sequence[Mapping] | None,
                   pricing_table: Mapping | None,
                   public_prior: Mapping | None) -> dict:
    if not telemetry_records:
        return {"status": "insufficient_data", "replayed_decisions": 0,
                "cost_delta_usd": None, "cost_delta_ratio": None,
                "pass_rate_delta": None, "timeout_rate_delta": None,
                "free_share_delta": None}
    before = evaluate_full_candidate_replay(
        telemetry_records, candidates=candidates, effective_config=base_eff,
        pricing_table=pricing_table, public_prior=public_prior)
    after = evaluate_full_candidate_replay(
        telemetry_records, candidates=candidates, effective_config=next_eff,
        pricing_table=pricing_table, public_prior=public_prior)
    if before["replayed_decisions"] == 0 and after["replayed_decisions"] == 0:
        return {"status": "insufficient_data", "replayed_decisions": 0,
                "cost_delta_usd": None, "cost_delta_ratio": None,
                "pass_rate_delta": None, "timeout_rate_delta": None,
                "free_share_delta": None}
    b_cost = before["cost_paired"]["simulated_cost_usd"]
    a_cost = after["cost_paired"]["simulated_cost_usd"]
    cost_delta = round(a_cost - b_cost, 6) if (a_cost is not None and b_cost is not None) else None
    cost_ratio = (round(cost_delta / b_cost, 6)
                  if (cost_delta is not None and b_cost is not None and b_cost > 0.0)
                  else None)
    b_pass, a_pass = before["pass_paired"]["simulated_pass_rate"], after["pass_paired"]["simulated_pass_rate"]
    b_to, a_to = before["timeout_paired"]["simulated_timeout_rate"], after["timeout_paired"]["simulated_timeout_rate"]
    b_free, a_free = before["free_share_paired"]["simulated_free_share"], after["free_share_paired"]["simulated_free_share"]
    return {
        "status": "computed",
        "replayed_decisions": after["replayed_decisions"],
        "baseline_simulated_cost_usd": b_cost,
        "next_simulated_cost_usd": a_cost,
        "cost_delta_usd": cost_delta,
        "cost_delta_ratio": cost_ratio,
        "pass_rate_delta": round(a_pass - b_pass, 6) if (a_pass is not None and b_pass is not None) else None,
        "timeout_rate_delta": round(a_to - b_to, 6) if (a_to is not None and b_to is not None) else None,
        "free_share_delta": round(a_free - b_free, 6) if (a_free is not None and b_free is not None) else None,
        "pool_distribution_before": before["pool_distribution"],
        "pool_distribution_after": after["pool_distribution"],
    }


def _all_free_exec_disabled(next_eff: Mapping, candidates: Sequence[Mapping] | None) -> bool:
    if not candidates:
        return False
    free_pools = {
        str(c["backend_pool_id"]) for c in candidates
        if isinstance(c, Mapping) and c.get("backend_pool_id")
        and float(c.get("credit_multiplier") or 0.0) == 0.0
        and c.get("available") is not False
    }
    if not free_pools:
        return False
    gates = normalize_pool_gates(next_eff.get("pool_gates") or {})
    default_on = bool(next_eff.get("default_pool_enabled", True))
    return all(not (gates[p]["enabled"] if p in gates else default_on) for p in free_pools)


def _classify_risk(gate_diff: Mapping, seat_diff: Mapping, replay: Mapping,
                   pricing_info: Mapping, gov_changed: bool, free_disabled: bool) -> tuple[str, list[str]]:
    warnings: list[str] = []
    blocking = high = medium = False
    if seat_diff.get("status_transition") in ("ok->hold", "next_hold"):
        warnings.append("quorum_regression_to_hold")
        blocking = True
    if pricing_info.get("status") == "load_error":
        warnings.append("pricing_catalog_load_error")
        blocking = True
    if gov_changed:
        warnings.append("governance_policy_digest_will_change")
        high = True
    if free_disabled:
        warnings.append("all_free_exec_pools_disabled")
        high = True
    if replay.get("cost_delta_ratio") is not None and replay["cost_delta_ratio"] > 0.25:
        warnings.append("simulated_cost_increase_high")
        high = True
    if replay.get("pass_rate_delta") is not None and replay["pass_rate_delta"] < -0.05:
        warnings.append("simulated_pass_rate_drop")
        high = True
    if seat_diff.get("changed_seats") or gate_diff.get("mode_changes") or gate_diff.get("disabled_pools"):
        if seat_diff.get("changed_seats"):
            warnings.append("seat_reassignments_detected")
        medium = True
    level = "blocking" if blocking else ("high" if high else ("medium" if medium else "low"))
    return level, warnings


def build_config_impact_analysis(
    base_effective: Mapping,
    next_effective: Mapping,
    *,
    base_allocation: Mapping | None = None,
    next_allocation: Mapping | None = None,
    candidates: Sequence[Mapping] | None = None,
    telemetry_records: Sequence[Mapping] | None = None,
    pricing_context: Mapping | None = None,
    public_prior: Mapping | None = None,
) -> dict:
    """Compute pre-apply config impact analysis across gates, seats, replay, and pricing."""
    pctx = pricing_context if isinstance(pricing_context, Mapping) else {}
    pricing_info = {
        "status": pctx.get("pricing_catalog_status", "not_configured"),
        "configured_path": next_effective.get("pricing_catalog_path"),
        "digest": pctx.get("pricing_catalog_digest"),
        "error": pctx.get("pricing_catalog_error"),
    }
    gate_diff = _pool_gate_diff(base_effective, next_effective, candidates)
    seat_diff = _seat_allocation_diff(base_allocation, next_allocation)
    replay = _replay_impact(
        base_effective, next_effective, candidates=candidates,
        telemetry_records=telemetry_records,
        pricing_table=pctx.get("pricing_table"), public_prior=public_prior)
    try:
        gov_changed = (compute_effective_governance_policy_digest(base_effective)
                       != compute_effective_governance_policy_digest(next_effective))
    except Exception:
        gov_changed = False
    free_disabled = _all_free_exec_disabled(next_effective, candidates)
    risk_level, warnings = _classify_risk(
        gate_diff, seat_diff, replay, pricing_info, gov_changed, free_disabled)
    return {
        "schema": CONFIG_IMPACT_ANALYSIS_SCHEMA,
        "read_only": True,
        "risk_level": risk_level,
        "warnings": warnings,
        "governance_policy_digest_changed": gov_changed,
        "pool_gate_diff": gate_diff,
        "seat_allocation_diff": seat_diff,
        "replay_impact": replay,
        "pricing_catalog": pricing_info,
    }
