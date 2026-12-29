"""Layer 2 pure computation: full-candidate snapshot replay & tolerance-band calibration.

Zero I/O, zero wall-clock access, zero brand literals, and strict Layer 2 purity.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.policy.config.model_selection_config_helper import pool_control_forbids_model
from synodx.policy.routing.cost_pricing_catalog import resolve_model_pricing
from synodx.policy.routing.online_calibration_policy import (
    evaluate_online_calibration,
    format_full_candidate_replay_markdown,
    format_tolerance_band_calibration_markdown,
    lookup_arm_calibration,
    normalize_online_calibration_policy,
)
from synodx.policy.routing.pareto_harness_tax import (
    SHADOW_REPLAY_DISCLAIMER,
    _collect_decisions,
    _cost_sample,
    _finite_number,
    _non_empty_str,
    _normalize_records,
    _pass_value,
    _role_kind,
    _task_trait,
    _timeout_value,
)
from synodx.policy.routing.pool_gate_policy import normalize_pool_gates

FULL_CANDIDATE_REPLAY_SCHEMA = "full-candidate-replay/1"
TOLERANCE_BAND_CALIBRATION_SCHEMA = "tolerance-band-calibration/1"
FULL_CANDIDATE_REPLAY_METHOD = "full_candidate_snapshot_walk_forward_simulation"
DEFAULT_TOLERANCE_BAND_GRID = (0.0, 0.02, 0.05, 0.10, 0.15, 0.20, 0.30)
_DEFAULT_FALLBACK_LATENCY_SEC = 60.0
_DEFAULT_AVG_IN_TOKENS = 20000.0
_DEFAULT_AVG_OUT_TOKENS = 2000.0


def _candidate_identity(cand: Mapping) -> tuple[str, str] | None:
    pool = _non_empty_str(
        cand.get("backend_pool_id") or cand.get("pool") or cand.get("account_group_id"))
    model = _non_empty_str(cand.get("model_id") or cand.get("model") or cand.get("exact_model_id"))
    return (pool, model) if pool and model else None


def _role_matches_pool(pool: str, role_kind: str, eff: Mapping) -> bool:
    allowed_map = eff.get("pool_allowed_roles")
    if not isinstance(allowed_map, Mapping) or pool not in allowed_map:
        return True
    allowed = allowed_map.get(pool)
    if not isinstance(allowed, Sequence) or isinstance(allowed, (str, bytes)):
        return True
    tokens = {str(item).strip().upper() for item in allowed}
    if role_kind == "exec":
        return any(tok.startswith("EXEC") or tok in ("WORK", "*") for tok in tokens)
    if role_kind == "audit":
        return any(tok.startswith(("REVIEW", "SUP", "ADVISORY")) or tok == "*" for tok in tokens)
    return True


def _candidate_allowed(cand: Mapping, role_kind: str, eff: Mapping, gates: Mapping) -> bool:
    pair = _candidate_identity(cand)
    if pair is None or cand.get("available") is False or cand.get("quota_exhausted") is True:
        return False
    pool, model = pair
    if eff.get("enforce_pool_gates", True):
        default_enabled = bool(eff.get("default_pool_enabled", True))
        enabled = gates[pool]["enabled"] if pool in gates else default_enabled
        if not enabled:
            return False
    if not _role_matches_pool(pool, role_kind, eff):
        return False
    if pool_control_forbids_model(eff, pool, model):
        return False
    perm = str(cand.get("permission_set_id") or "").strip().lower()
    if perm and role_kind == "exec" and "readonly" in perm and "audit" in perm:
        return False
    return True


def _estimate_unit_cost(pool: str, model: str, cand: Mapping, *,
                        pricing_table: Mapping | None,
                        public_prior: Mapping | None) -> tuple[float | None, bool]:
    pricing, source = resolve_model_pricing(
        pricing_table, model, pool=pool, prior=public_prior, allow_prior_fallback=True)
    if isinstance(pricing, Mapping) and source in ("pricing_table", "public_prior_pricing"):
        in_rate = _finite_number(pricing.get("input_per_1m_usd")) or 0.0
        out_rate = _finite_number(pricing.get("output_per_1m_usd")) or 0.0
        cost = (in_rate * _DEFAULT_AVG_IN_TOKENS + out_rate * _DEFAULT_AVG_OUT_TOKENS) / 1_000_000.0
        return round(cost, 6), (cost == 0.0)
    credit = _finite_number(cand.get("credit_multiplier"))
    if credit is not None and credit >= 0.0:
        if credit == 0.0:
            return 0.0, True
        return round(credit * 0.05, 6), False
    return None, False


def _score_candidate(cand: Mapping, *, role_kind: str, task_trait: str,
                     calibration: Mapping, cal_policy: Mapping,
                     pricing_table: Mapping | None, public_prior: Mapping | None,
                     weights: Mapping) -> dict | None:
    pair = _candidate_identity(cand)
    if pair is None:
        return None
    pool, model = pair
    arm = lookup_arm_calibration(
        calibration, role_kind=role_kind, pool=pool, model=model, task_trait=task_trait)
    prior_pass = (calibration.get("role_priors") or {}).get(role_kind, 0.5)
    if arm is not None:
        p_hat = arm["posterior_pass_rate"]
        p90 = arm["p90_latency_sec"] if arm["p90_latency_sec"] is not None else _DEFAULT_FALLBACK_LATENCY_SEC
        timeout_rate = arm["timeout_rate"] if arm["timeout_rate"] is not None else 0.0
        ucb = arm["ucb_bonus"]
        backoff = bool(arm["timeout_backoff_active"])
        cost_usd = arm["adjusted_cost_usd"] if arm["cost_known"] else None
        is_free = (cost_usd == 0.0) if cost_usd is not None else False
    else:
        p_hat, p90, timeout_rate, backoff = prior_pass, _DEFAULT_FALLBACK_LATENCY_SEC, 0.0, False
        n_total = sum(float(r.get("n_eff") or 0.0)
                      for r in (calibration.get("arm_role_calibrations") or ())
                      if r.get("role_kind") == role_kind)
        ucb = min(
            cal_policy["max_ucb_bonus"],
            cal_policy["ucb_exploration_weight"] * math.sqrt(math.log(1.0 + max(0.0, n_total))),
        )
        cost_usd, is_free = None, False
    if cost_usd is None:
        cost_usd, is_free = _estimate_unit_cost(
            pool, model, cand, pricing_table=pricing_table, public_prior=public_prior)
    if cost_usd is None:
        return None
    eff_lambda = (cal_policy["lambda_t_timeout"]
                  if timeout_rate > cal_policy["timeout_backoff_threshold"]
                  else cal_policy["lambda_t_normal"])
    expected_j = (
        cost_usd + eff_lambda * p90 + (1.0 - p_hat) * cal_policy["c_escalate_usd"]
    ) / max(p_hat, cal_policy["p_min"])
    cal_j = max(0.0, expected_j - ucb) + (0.25 if backoff else 0.0)
    return {
        "role_kind": role_kind, "task_trait": task_trait, "pool": pool, "model": model,
        "cost_usd": round(cost_usd, 6), "is_free": is_free,
        "pass_rate": round(p_hat, 6), "timeout_rate": round(timeout_rate, 6),
        "expected_total_cost_j": round(expected_j, 6),
        "calibrated_j": round(cal_j, 6), "ucb_bonus": round(ucb, 6),
        "timeout_backoff_active": backoff,
        "weight": float(weights.get(pool, 1.0) or 1.0),
    }


def _select_from_scored(scored: Sequence[dict], *, mode: str, eps: float, eps_abs: float,
                        pool_counts: Mapping[str, int]) -> dict | None:
    if not scored:
        return None
    pool_set = list(scored)
    if mode == "free_first_weighted":
        free_rows = [r for r in pool_set if r["is_free"] and not r["timeout_backoff_active"]]
        if free_rows:
            pool_set = free_rows
    c_min = min(r["calibrated_j"] for r in pool_set)
    if mode == "cost_first":
        band = [r for r in pool_set if r["calibrated_j"] <= c_min + 1e-9]
    elif mode == "free_first_weighted":
        limit = (1.0 + eps) * c_min + eps_abs + 1e-9
        band = [r for r in pool_set if r["calibrated_j"] <= limit]
    else:
        band = pool_set
    total_w = math.fsum(r["weight"] for r in band) or 1.0
    total_used = sum(pool_counts.values()) + 1
    def _rank(row: dict) -> tuple:
        pressure = (pool_counts.get(row["pool"], 0) / total_used) / (row["weight"] / total_w)
        if mode == "cost_first":
            return (row["calibrated_j"], pressure, row["pool"], row["model"])
        return (round(pressure, 6), row["calibrated_j"], row["pool"], row["model"])
    return min(band, key=_rank)


def _snapshot_for_decision(record: Mapping, explicit: Sequence[Mapping] | None,
                           prefix: Sequence[tuple[float, Mapping]]) -> tuple[list[Mapping], str]:
    decision = record.get("scheduling_decision")
    if isinstance(decision, Mapping):
        snap = decision.get("candidate_snapshot") or decision.get("candidate_snapshots")
        if isinstance(snap, Sequence) and not isinstance(snap, (str, bytes)) and snap:
            return [row for row in snap if isinstance(row, Mapping)], "record_snapshot"
    if explicit:
        return [row for row in explicit if isinstance(row, Mapping)], "explicit_snapshot"
    seen: dict[tuple[str, str], dict] = {}
    for _ts, item in prefix:
        pool, model = _non_empty_str(item.get("pool")), _non_empty_str(item.get("model"))
        if pool and model and (pool, model) not in seen:
            seen[(pool, model)] = {"backend_pool_id": pool, "model_id": model}
    return list(seen.values()), "telemetry_observed"


def _shannon_entropy(counts: Mapping[str, int]) -> float:
    total = sum(counts.values())
    if total <= 0 or len(counts) <= 1:
        return 0.0
    return round(-math.fsum((c / total) * math.log(c / total) for c in counts.values() if c > 0), 6)


def _summarize_full_replay(rows: Sequence[dict], pool_counts: Mapping[str, int],
                           snapshot_count: int) -> dict:
    replayed = [r for r in rows if r["replayed"]]
    def _pairs(a: str, b: str):
        return [(r[a], r[b]) for r in replayed if r[a] is not None and r[b] is not None]
    def _sum(items, idx: int):
        return round(math.fsum(p[idx] for p in items), 6) if items else None
    def _avg(items, idx: int):
        return round(math.fsum(p[idx] for p in items) / len(items), 6) if items else None
    cost = _pairs("baseline_cost_usd", "simulated_cost_usd")
    passed = _pairs("baseline_pass_rate", "simulated_pass_rate")
    timeout = _pairs("baseline_timeout_rate", "simulated_timeout_rate")
    free = _pairs("baseline_is_free", "simulated_is_free")
    total_rows, count = len(rows), len(replayed)
    return {
        "total_decisions": total_rows, "replayed_decisions": count,
        "unreplayable_decisions": total_rows - count,
        "snapshot_candidate_count": snapshot_count,
        "coverage_ratio": round(count / total_rows, 6) if total_rows else None,
        "pool_distribution": dict(sorted(pool_counts.items())),
        "pool_diversity_entropy": _shannon_entropy(pool_counts),
        "cost_paired": {"paired_count": len(cost), "baseline_cost_usd": _sum(cost, 0),
                        "simulated_cost_usd": _sum(cost, 1)},
        "pass_paired": {"paired_count": len(passed), "baseline_pass_rate": _avg(passed, 0),
                        "simulated_pass_rate": _avg(passed, 1)},
        "timeout_paired": {"paired_count": len(timeout),
                           "baseline_timeout_rate": _avg(timeout, 0),
                           "simulated_timeout_rate": _avg(timeout, 1)},
        "free_share_paired": {"paired_count": len(free),
                              "baseline_free_share": _avg(free, 0),
                              "simulated_free_share": _avg(free, 1)},
    }


def _replay_one_snapshot_decision(decision: Mapping, normalized, *, candidates,
                                  eff: Mapping, gates: Mapping, weights: Mapping,
                                  cal_policy: Mapping, pricing_table, public_prior,
                                  mode: str, eps: float, eps_abs: float,
                                  pool_counts: dict[str, int]) -> tuple[dict, int]:
    rec, ts_d, pid = decision["record"], decision["ts"], decision["project_id"]
    prefix = [(s, it) for s, it in normalized
              if s < ts_d and str(it.get("project_id") or "") == pid]
    snap, snap_source = _snapshot_for_decision(rec, candidates, prefix)
    role_kind, trait = _role_kind(rec), _task_trait(rec)
    cal = evaluate_online_calibration([it for _s, it in prefix], now_ts=int(ts_d), policy=cal_policy)
    scored = [
        item for cand in snap if _candidate_allowed(cand, role_kind, eff, gates)
        if (item := _score_candidate(
            cand, role_kind=role_kind, task_trait=trait, calibration=cal,
            cal_policy=cal_policy, pricing_table=pricing_table,
            public_prior=public_prior, weights=weights)) is not None
    ]
    chosen = _select_from_scored(scored, mode=mode, eps=eps, eps_abs=eps_abs, pool_counts=pool_counts)
    if chosen is not None:
        pool_counts[chosen["pool"]] = pool_counts.get(chosen["pool"], 0) + 1
    base_cost = _cost_sample(rec)
    base_pass, _ver = _pass_value(rec)
    sel_keys = ("role_kind", "task_trait", "pool", "model",
                "expected_total_cost_j", "calibrated_j", "ucb_bonus")
    row = {
        "project_id": pid, "dispatch_id": decision["dispatch_id"],
        "ts": ts_d, "attempt_index": decision["attempt_index"],
        "candidate_source": snap_source, "eligible_candidate_count": len(scored),
        "replayed": chosen is not None,
        "reason": None if chosen is not None else "no_eligible_scored_candidate",
        "selected": ({k: chosen[k] for k in sel_keys} if chosen is not None else None),
        "baseline_cost_usd": base_cost[0] if base_cost is not None else None,
        "baseline_is_free": (1.0 if base_cost[0] == 0.0 else 0.0) if base_cost is not None else None,
        "baseline_pass_rate": base_pass, "baseline_timeout_rate": _timeout_value(rec),
        "simulated_cost_usd": chosen["cost_usd"] if chosen else None,
        "simulated_is_free": (1.0 if chosen["is_free"] else 0.0) if chosen else None,
        "simulated_pass_rate": chosen["pass_rate"] if chosen else None,
        "simulated_timeout_rate": chosen["timeout_rate"] if chosen else None,
    }
    return row, len(snap)


def evaluate_full_candidate_replay(
    records: Sequence[Mapping] | None, *, candidates: Sequence[Mapping] | None = None,
    effective_config: Mapping | None = None, pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None, calibration_policy: Mapping | None = None,
) -> dict:
    """Walk-forward full-candidate snapshot replay using strict ts < ts_d calibration."""
    eff = dict(effective_config) if isinstance(effective_config, Mapping) else {}
    cal_policy = normalize_online_calibration_policy(
        calibration_policy if calibration_policy is not None
        else eff.get("online_calibration_policy"))
    gates = normalize_pool_gates(eff.get("pool_gates") or {})
    weights = eff.get("pool_usage_weights") or {}
    mode = str(eff.get("cost_balance_mode") or "free_first_weighted")
    eps = float(eff.get("cost_tolerance_ratio") if eff.get("cost_tolerance_ratio") is not None else 0.05)
    eps_abs = float(eff.get("cost_tolerance_abs") if eff.get("cost_tolerance_abs") is not None else 0.0)
    normalized = _normalize_records(records)
    rows: list[dict] = []
    pool_counts: dict[str, int] = {}
    max_snap = len(candidates) if candidates else 0
    for decision in _collect_decisions(normalized):
        row, snap_len = _replay_one_snapshot_decision(
            decision, normalized, candidates=candidates, eff=eff, gates=gates,
            weights=weights, cal_policy=cal_policy, pricing_table=pricing_table,
            public_prior=public_prior, mode=mode, eps=eps, eps_abs=eps_abs,
            pool_counts=pool_counts)
        rows.append(row)
        max_snap = max(max_snap, snap_len)
    payload = {
        "schema": FULL_CANDIDATE_REPLAY_SCHEMA, "method": FULL_CANDIDATE_REPLAY_METHOD,
        "disclaimer": SHADOW_REPLAY_DISCLAIMER, "read_only": True,
        "parameters": {"cost_balance_mode": mode, "cost_tolerance_ratio": eps,
                       "cost_tolerance_abs": eps_abs, "calibration_policy": cal_policy},
        "decisions": rows,
    }
    payload.update(_summarize_full_replay(rows, pool_counts, max_snap))
    return payload


def _point_dominates(a: Mapping, b: Mapping) -> bool:
    va = (a["simulated_cost_usd"], a["simulated_timeout_rate"], -a["simulated_pass_rate"])
    vb = (b["simulated_cost_usd"], b["simulated_timeout_rate"], -b["simulated_pass_rate"])
    return va[0] <= vb[0] and va[1] <= vb[1] and va[2] <= vb[2] and va != vb


def calibrate_cost_tolerance_band(
    records: Sequence[Mapping] | None,
    *,
    candidates: Sequence[Mapping] | None = None,
    effective_config: Mapping | None = None,
    pricing_table: Mapping | None = None,
    public_prior: Mapping | None = None,
    calibration_policy: Mapping | None = None,
    tolerance_grid: Sequence[float] = DEFAULT_TOLERANCE_BAND_GRID,
) -> dict:
    """Sweep cost_tolerance_ratio via full-candidate replay and recommend Pareto band."""
    eff_base = dict(effective_config) if isinstance(effective_config, Mapping) else {}
    grid = sorted({round(float(v), 6) for v in tolerance_grid if 0.0 <= float(v) <= 0.5})
    if not grid:
        raise ValueError("tolerance_grid_empty")
    points: list[dict] = []
    for ratio in grid:
        cfg = dict(eff_base)
        cfg["cost_balance_mode"] = "free_first_weighted"
        cfg["cost_tolerance_ratio"] = ratio
        replay = evaluate_full_candidate_replay(
            records, candidates=candidates, effective_config=cfg,
            pricing_table=pricing_table, public_prior=public_prior,
            calibration_policy=calibration_policy)
        points.append({
            "cost_tolerance_ratio": ratio,
            "replayed_decisions": replay["replayed_decisions"],
            "coverage_ratio": replay["coverage_ratio"],
            "simulated_cost_usd": replay["cost_paired"]["simulated_cost_usd"],
            "baseline_cost_usd": replay["cost_paired"]["baseline_cost_usd"],
            "simulated_pass_rate": replay["pass_paired"]["simulated_pass_rate"],
            "simulated_timeout_rate": replay["timeout_paired"]["simulated_timeout_rate"],
            "simulated_free_share": replay["free_share_paired"]["simulated_free_share"],
            "pool_diversity_entropy": replay["pool_diversity_entropy"],
            "pool_distribution": replay["pool_distribution"],
        })
    comparable = [p for p in points
                  if p["simulated_cost_usd"] is not None
                  and p["simulated_pass_rate"] is not None
                  and p["simulated_timeout_rate"] is not None]
    for point in points:
        if point not in comparable:
            point["pareto_optimal"] = False
            continue
        point["pareto_optimal"] = not any(
            _point_dominates(other, point) for other in comparable if other is not point)
    frontier = [p for p in points if p["pareto_optimal"]]
    recommended = (
        min(frontier, key=lambda p: (
            p["simulated_cost_usd"], -p["simulated_pass_rate"],
            -p["pool_diversity_entropy"], p["cost_tolerance_ratio"]))
        if frontier else None
    )
    return {
        "schema": TOLERANCE_BAND_CALIBRATION_SCHEMA,
        "read_only": True,
        "advisory_only": True,
        "disclaimer": SHADOW_REPLAY_DISCLAIMER,
        "grid_points": points,
        "recommended_cost_tolerance_ratio": (
            recommended["cost_tolerance_ratio"] if recommended is not None else None),
        "recommended_point": recommended,
    }

