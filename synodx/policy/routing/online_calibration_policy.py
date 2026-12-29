"""Layer 2 pure computation: online closed-loop calibration, hierarchical Bayes & UCB.

Zero I/O, zero wall-clock access, zero brand literals, and strict Layer 2 purity.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.policy.routing.pareto_harness_tax import (
    _cost_metrics,
    _finite_number,
    _latency_sample,
    _non_empty_str,
    _normalize_records,
    _pass_value,
    _role_kind,
    _task_trait,
    _timeout_value,
    _token_ratio_sample,
    _weighted_mean,
    _weighted_quantile,
)

ONLINE_CALIBRATION_SCHEMA = "online-calibration/1"
DEFAULT_ONLINE_CALIBRATION_POLICY = {
    "enabled": False,
    "ucb_exploration_weight": 0.05,
    "max_ucb_bonus": 0.25,
    "half_life_sec": 259200.0,
    "prior_strength": 2.0,
    "unverified_ok_weight": 0.7,
    "timeout_backoff_threshold": 0.30,
    "timeout_backoff_base_sec": 120.0,
    "timeout_backoff_max_sec": 1800.0,
    "min_samples_for_backoff": 3.0,
    "c_escalate_usd": 0.05,
    "lambda_t_normal": 0.0005,
    "lambda_t_timeout": 0.005,
    "p_min": 0.05,
}
_POLICY_KEYS = frozenset(DEFAULT_ONLINE_CALIBRATION_POLICY)
_FLOAT_BOUNDS = {
    "ucb_exploration_weight": (0.0, 2.0),
    "max_ucb_bonus": (0.0, 2.0),
    "half_life_sec": (60.0, 2592000.0),
    "prior_strength": (0.1, 100.0),
    "unverified_ok_weight": (0.1, 1.0),
    "timeout_backoff_threshold": (0.05, 0.95),
    "timeout_backoff_base_sec": (10.0, 3600.0),
    "timeout_backoff_max_sec": (30.0, 86400.0),
    "min_samples_for_backoff": (1.0, 100.0),
    "c_escalate_usd": (0.0, 10.0),
    "lambda_t_normal": (0.0, 0.1),
    "lambda_t_timeout": (0.0, 0.5),
    "p_min": (0.01, 0.5),
}


class OnlineCalibrationPolicyError(ValueError):
    """Fail-closed validation error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def default_online_calibration_policy() -> dict:
    """Return a fresh copy of the default online calibration policy."""
    return dict(DEFAULT_ONLINE_CALIBRATION_POLICY)


def normalize_online_calibration_policy(raw: Mapping | None) -> dict:
    """Validate and normalize an ``online_calibration_policy`` mapping."""
    if raw is None:
        return default_online_calibration_policy()
    if not isinstance(raw, Mapping) or set(raw) - _POLICY_KEYS:
        raise OnlineCalibrationPolicyError("online_calibration_policy_invalid")
    merged = default_online_calibration_policy()
    for key, value in raw.items():
        if key == "enabled":
            if type(value) is not bool:
                raise OnlineCalibrationPolicyError("online_calibration_policy_invalid")
            merged["enabled"] = value
            continue
        low, high = _FLOAT_BOUNDS[key]
        num = _finite_number(value)
        if num is None or not low <= num <= high:
            raise OnlineCalibrationPolicyError("online_calibration_policy_invalid")
        merged[key] = num
    if merged["timeout_backoff_max_sec"] < merged["timeout_backoff_base_sec"]:
        raise OnlineCalibrationPolicyError("online_calibration_policy_invalid")
    return merged


def _weighted_obs(entries, unverified_weight: float) -> tuple[float, float, float, float]:
    """Return (success_w, failure_w, verified_w, total_pass_w) for weighted entries."""
    succ, fail, verified = [], [], []
    for weight, record in entries:
        pass_val, from_ver = _pass_value(record)
        if pass_val is None:
            continue
        eff_w = weight if from_ver else weight * unverified_weight
        if pass_val >= 0.5:
            succ.append(eff_w)
        else:
            fail.append(eff_w)
        if from_ver:
            verified.append(eff_w)
    s_sum, f_sum = math.fsum(succ), math.fsum(fail)
    return s_sum, f_sum, math.fsum(verified), s_sum + f_sum


def _beta_posterior(prior_mean: float, prior_strength: float,
                    succ_w: float, fail_w: float) -> tuple[float, float, float]:
    alpha = prior_mean * prior_strength + succ_w
    beta = (1.0 - prior_mean) * prior_strength + fail_w
    denom = alpha + beta
    return alpha, beta, (alpha / denom if denom > 0.0 else prior_mean)


def _timeout_backoff(timeout_rate: float | None, n_eff: float,
                     policy: Mapping) -> tuple[bool, float | None]:
    if timeout_rate is None or n_eff < policy["min_samples_for_backoff"]:
        return False, None
    threshold = policy["timeout_backoff_threshold"]
    if timeout_rate <= threshold:
        return False, None
    excess = max(0.0, timeout_rate - threshold)
    steps = min(6.0, excess / 0.10)
    cooldown = min(
        policy["timeout_backoff_max_sec"],
        policy["timeout_backoff_base_sec"] * (2.0 ** steps),
    )
    return True, round(cooldown, 2)


def smooth_ucb_discount(base_cost: float, bonus: float) -> float:
    """Strictly positive, monotonic UCB discount preventing zero-cost free-arm collapse."""
    if base_cost <= 0.0 or bonus <= 0.0:
        return max(0.0, base_cost)
    return base_cost / (1.0 + bonus / max(base_cost, 0.05))


def _ucb_bonus(n_eff: float, n_total: float, policy: Mapping) -> float:
    weight = policy["ucb_exploration_weight"]
    if weight <= 0.0:
        return 0.0
    raw = weight * math.sqrt(math.log(1.0 + max(0.0, n_total)) / (1.0 + max(0.0, n_eff)))
    return min(policy["max_ucb_bonus"], raw)


def _calibrate_group(key: tuple[str, str, str, str], entries, *,
                     parent_mean: float, n_total: float, policy: Mapping) -> dict:
    role_kind, pool, model, trait = key
    succ_w, fail_w, ver_w, pass_w = _weighted_obs(entries, policy["unverified_ok_weight"])
    n_eff = math.fsum(w for w, _r in entries)
    alpha, beta, post_pass = _beta_posterior(
        parent_mean, policy["prior_strength"], succ_w, fail_w)
    timeout_pairs = [(w, _timeout_value(r)) for w, r in entries]
    latency_pairs = [(w, lat) for w, r in entries
                     if (lat := _latency_sample(r)) is not None]
    ratio_pairs = [(w, rat) for w, r in entries
                   if (rat := _token_ratio_sample(r)) is not None]
    timeout_rate = _weighted_mean(timeout_pairs)
    p50 = _weighted_quantile(latency_pairs, 0.5)
    p90 = _weighted_quantile(latency_pairs, 0.9)
    mean_ratio = _weighted_mean(ratio_pairs)
    empirical = bool(ratio_pairs) and mean_ratio is not None
    tax_factor = min(5.0, max(0.5, mean_ratio / 10.0)) if empirical else 1.0
    mean_cost, adj_cost, cost_known, cost_count = _cost_metrics(entries, tax_factor)
    backoff_active, cooldown_sec = _timeout_backoff(timeout_rate, n_eff, policy)
    eff_lambda = (policy["lambda_t_timeout"]
                  if timeout_rate is not None
                  and timeout_rate > policy["timeout_backoff_threshold"]
                  else policy["lambda_t_normal"])
    expected_j = None
    if cost_known and p90 is not None:
        expected_j = (
            adj_cost + eff_lambda * p90
            + (1.0 - post_pass) * policy["c_escalate_usd"]
        ) / max(post_pass, policy["p_min"])
    bonus = _ucb_bonus(n_eff, n_total, policy)
    calibrated_j = smooth_ucb_discount(expected_j, bonus) if expected_j is not None else None
    return {
        "role_kind": role_kind, "pool": pool, "model": model, "task_trait": trait,
        "record_count": len(entries), "n_eff": round(n_eff, 6),
        "alpha": round(alpha, 6), "beta": round(beta, 6),
        "posterior_pass_rate": round(post_pass, 6),
        "verified_weight_share": (round(ver_w / pass_w, 6) if pass_w > 0.0 else None),
        "timeout_rate": round(timeout_rate, 6) if timeout_rate is not None else None,
        "timeout_backoff_active": backoff_active,
        "recommended_cooldown_sec": cooldown_sec,
        "p50_latency_sec": round(p50, 6) if p50 is not None else None,
        "p90_latency_sec": round(p90, 6) if p90 is not None else None,
        "harness_tax_factor": round(tax_factor, 6),
        "harness_tax_source": "empirical" if empirical else "declared_prior",
        "mean_observed_cost_usd": round(mean_cost, 6) if mean_cost is not None else None,
        "adjusted_cost_usd": round(adj_cost, 6) if adj_cost is not None else None,
        "cost_known": cost_known, "cost_sample_count": cost_count,
        "expected_total_cost_j": round(expected_j, 6) if expected_j is not None else None,
        "ucb_bonus": round(bonus, 6),
        "calibrated_j": round(calibrated_j, 6) if calibrated_j is not None else None,
    }


def evaluate_online_calibration(
    records: Sequence[Mapping] | None,
    *,
    now_ts: int,
    policy: Mapping | None = None,
    global_prior_pass_rate: float = 0.5,
) -> dict:
    """Compute hierarchical time-decayed Beta posteriors, UCB bonuses, and backoff."""
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise ValueError("now_ts must be an integer")
    cfg = normalize_online_calibration_policy(policy)
    normalized = _normalize_records(records)
    half_life = cfg["half_life_sec"]
    by_role: dict[str, list[tuple[float, Mapping]]] = {}
    by_arm_role: dict[tuple[str, str, str], list[tuple[float, Mapping]]] = {}
    by_arm_trait: dict[tuple[str, str, str, str], list[tuple[float, Mapping]]] = {}
    for stamp, record in normalized:
        weight = 0.5 ** (max(0.0, float(now_ts - stamp)) / half_life)
        role_kind = _role_kind(record)
        pool = _non_empty_str(record.get("pool")) or ""
        model = _non_empty_str(record.get("model")) or ""
        trait = _task_trait(record)
        by_role.setdefault(role_kind, []).append((weight, record))
        by_arm_role.setdefault((role_kind, pool, model), []).append((weight, record))
        by_arm_trait.setdefault((role_kind, pool, model, trait), []).append((weight, record))

    role_means: dict[str, float] = {}
    role_totals: dict[str, float] = {}
    for role_kind, entries in by_role.items():
        s_w, f_w, _vw, _pw = _weighted_obs(entries, cfg["unverified_ok_weight"])
        _a, _b, mean = _beta_posterior(
            global_prior_pass_rate, cfg["prior_strength"], s_w, f_w)
        role_means[role_kind] = mean
        role_totals[role_kind] = math.fsum(w for w, _r in entries)

    arm_role_rows: list[dict] = []
    arm_role_means: dict[tuple[str, str, str], float] = {}
    for key in sorted(by_arm_role):
        role_kind, pool, model = key
        parent = role_means.get(role_kind, global_prior_pass_rate)
        row = _calibrate_group(
            (role_kind, pool, model, "*"), by_arm_role[key],
            parent_mean=parent, n_total=role_totals.get(role_kind, 0.0), policy=cfg)
        arm_role_rows.append(row)
        arm_role_means[key] = row["posterior_pass_rate"]

    arm_trait_rows = [
        _calibrate_group(
            key, by_arm_trait[key],
            parent_mean=arm_role_means.get(key[:3], role_means.get(key[0], global_prior_pass_rate)),
            n_total=role_totals.get(key[0], 0.0), policy=cfg)
        for key in sorted(by_arm_trait)
    ]
    arm_trait_rows.sort(key=lambda r: (
        r["role_kind"], r["task_trait"],
        0 if r["calibrated_j"] is not None else 1,
        r["calibrated_j"] if r["calibrated_j"] is not None else 0.0,
        r["pool"], r["model"],
    ))
    backoffs = [
        {
            "role_kind": r["role_kind"], "pool": r["pool"], "model": r["model"],
            "task_trait": r["task_trait"], "timeout_rate": r["timeout_rate"],
            "n_eff": r["n_eff"], "recommended_cooldown_sec": r["recommended_cooldown_sec"],
        }
        for r in arm_role_rows if r["timeout_backoff_active"]
    ]
    return {
        "schema": ONLINE_CALIBRATION_SCHEMA,
        "read_only": True,
        "now_ts": now_ts,
        "policy": cfg,
        "role_priors": {k: round(v, 6) for k, v in sorted(role_means.items())},
        "arm_role_count": len(arm_role_rows),
        "arm_trait_count": len(arm_trait_rows),
        "arm_role_calibrations": arm_role_rows,
        "arm_trait_calibrations": arm_trait_rows,
        "timeout_backoffs": backoffs,
    }


def lookup_arm_calibration(
    calibration_payload: Mapping | None,
    *,
    role_kind: str,
    pool: str,
    model: str,
    task_trait: str | None = None,
) -> dict | None:
    """Resolve calibrated stats with hierarchical fallback: trait -> arm-role -> None."""
    if not isinstance(calibration_payload, Mapping):
        return None
    norm_trait = _non_empty_str(task_trait) or "unknown"
    for row in calibration_payload.get("arm_trait_calibrations") or ():
        if (row.get("role_kind") == role_kind and row.get("pool") == pool
                and row.get("model") == model and row.get("task_trait") == norm_trait):
            return dict(row)
    for row in calibration_payload.get("arm_role_calibrations") or ():
        if (row.get("role_kind") == role_kind and row.get("pool") == pool
                and row.get("model") == model):
            return dict(row)
    return None


def format_online_calibration_markdown(payload: Mapping) -> str:
    """Render an online-calibration/1 payload as concise Markdown."""
    lines = [
        f"# Online Calibration ({payload.get('schema')})", "",
        f"- now_ts: {payload.get('now_ts')}",
        f"- arm_role_count: {payload.get('arm_role_count')}",
        f"- arm_trait_count: {payload.get('arm_trait_count')}",
        f"- timeout_backoffs: {len(payload.get('timeout_backoffs') or ())}",
        "", "## Arm Role Calibrations",
    ]
    for row in payload.get("arm_role_calibrations") or ():
        lines.append(
            f"- {row.get('role_kind')} {row.get('pool')}/{row.get('model')}: "
            f"p_post={row.get('posterior_pass_rate')} n_eff={row.get('n_eff')} "
            f"ucb={row.get('ucb_bonus')} cal_j={row.get('calibrated_j')} "
            f"backoff={row.get('timeout_backoff_active')}"
        )
    return "\n".join(lines) + "\n"


def format_full_candidate_replay_markdown(payload: Mapping) -> str:
    """Render full-candidate-replay/1 payload as Markdown."""
    lines = [
        f"# Full Candidate Replay ({payload.get('schema')})", "",
        f"- method: {payload.get('method')} | disclaimer: {payload.get('disclaimer')}",
        f"- decisions: {payload.get('replayed_decisions')}/{payload.get('total_decisions')} "
        f"(candidates={payload.get('snapshot_candidate_count')}, entropy={payload.get('pool_diversity_entropy')})",
        "", "## Paired Statistics",
    ]
    for key in ("cost_paired", "pass_paired", "timeout_paired", "free_share_paired"):
        block = payload.get(key) or {}
        lines.append(f"- {key}: " + ", ".join(f"{k}={v}" for k, v in block.items()))
    return "\n".join(lines) + "\n"


def format_tolerance_band_calibration_markdown(payload: Mapping) -> str:
    """Render tolerance-band-calibration/1 payload as Markdown."""
    lines = [
        f"# Cost Tolerance Band Calibration ({payload.get('schema')})", "",
        f"- recommended_cost_tolerance_ratio: {payload.get('recommended_cost_tolerance_ratio')} "
        f"(advisory_only={payload.get('advisory_only')})", "", "## Sweep Points",
    ]
    for pt in payload.get("grid_points") or ():
        lines.append(
            f"- ratio={pt.get('cost_tolerance_ratio')}: cost={pt.get('simulated_cost_usd')} "
            f"pass={pt.get('simulated_pass_rate')} timeout={pt.get('simulated_timeout_rate')} "
            f"entropy={pt.get('pool_diversity_entropy')} pareto={pt.get('pareto_optimal')}"
        )
    return "\n".join(lines) + "\n"
