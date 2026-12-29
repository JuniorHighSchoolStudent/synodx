"""Layer 2 pure computation: Pareto calibration, HarnessTax, shadow replay.

Zero I/O, zero wall-clock access, zero imports from other synodx layers.
Unknown cost or metric values remain ``None`` and are never fabricated.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

PARETO_SCHEMA = "pareto-calibration/1"
SHADOW_REPLAY_SCHEMA = "shadow-replay/1"
SHADOW_REPLAY_METHOD = "historical_observation_walk_forward_simulation"
SHADOW_REPLAY_DISCLAIMER = "counterfactual_estimate_not_measured_savings_terminal_attempt_only"
_CACHE_READ_DISCOUNT, _EQUIV_PASS_MARGIN = 0.10, 0.10
_ARM_FIELDS = (
    "role_kind", "pool", "model", "task_trait", "record_count", "weight_sum",
    "effective_pass_rate", "pass_rate_verified_weight_share", "timeout_rate",
    "p50_latency_sec", "p90_latency_sec", "mean_in_out_ratio", "harness_tax_factor",
    "harness_tax_source", "token_ratio_sample_count", "mean_observed_cost_usd",
    "adjusted_cost_usd", "cost_known", "cost_sample_count", "eff_lambda", "expected_total_cost_j",
)
def _finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None
def _non_empty_str(value) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None
def _attempt_index(record: Mapping) -> int:
    try:
        return int(record.get("attempt_index") or 0)
    except (TypeError, ValueError):
        return 0
def _role_kind(record: Mapping) -> str:
    role = str(record.get("role") or "").strip().upper()
    if role.startswith("EXEC") or role == "WORK":
        return "exec"
    audit = role.startswith(("REVIEW", "SUP", "ADVISORY"))
    kind = str(record.get("dispatch_kind") or "").strip().lower()
    return "audit" if audit or kind == "audit" else "other"
def _task_trait(record: Mapping) -> str:
    return _non_empty_str(record.get("task_trait")) or "unknown"
def _normalize_records(records: Sequence[Mapping] | None) -> list[tuple[float, Mapping]]:
    normalized: list[tuple[float, Mapping]] = []
    for record in records or ():
        if not isinstance(record, Mapping):
            continue
        pool, model = _non_empty_str(record.get("pool")), _non_empty_str(record.get("model"))
        stamp = _finite_number(record.get("ts"))
        if pool and model and stamp is not None:
            normalized.append((stamp, record))
    normalized.sort(key=lambda item: (
        item[0], str(item[1].get("dispatch_id") or ""), _attempt_index(item[1]),
        _non_empty_str(item[1].get("pool")) or "", _non_empty_str(item[1].get("model")) or ""))
    return normalized
def resolve_default_now_ts(records: Sequence[Mapping] | None, fallback_ts: int) -> int:
    """Return max valid record timestamp, or fallback when none are valid."""
    normalized = _normalize_records(records)
    return int(max(stamp for stamp, _r in normalized)) if normalized else int(fallback_ts)
def _weighted_mean(weighted_values: Sequence[tuple[float, float]]) -> float | None:
    weight_sum = math.fsum(weight for weight, _v in weighted_values)
    if weight_sum <= 0.0:
        return None
    return math.fsum(w * v for w, v in weighted_values) / weight_sum
def _weighted_quantile(weighted_values, q: float) -> float | None:
    total_weight = math.fsum(weight for weight, _v in weighted_values)
    if total_weight <= 0.0:
        return None
    ordered = sorted(weighted_values, key=lambda item: item[1])
    threshold, seen = q * total_weight - 1e-12, []
    for weight, value in ordered:
        seen.append(weight)
        if math.fsum(seen) >= threshold:
            return value
    return ordered[-1][1]
def _pass_value(record: Mapping) -> tuple[float | None, bool]:
    verification = record.get("verification_ok")
    if verification is not None:
        return (float(verification), True) if type(verification) is bool else (None, False)
    ok = record.get("ok")
    return (float(ok), False) if type(ok) is bool else (None, False)
def _timeout_value(record: Mapping) -> float:
    return 1.0 if (record.get("timed_out") is True or record.get("fault_kind") == "timeout") else 0.0
def _latency_sample(record: Mapping) -> float | None:
    raw = record.get("duration_ms")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) / 1000.0 if math.isfinite(raw) and raw > 0 else None
def _token_ratio_sample(record: Mapping) -> float | None:
    usage = record.get("token_usage")
    if not isinstance(usage, Mapping):
        return None
    inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
    if (isinstance(inputs, bool) or not isinstance(inputs, int)
            or isinstance(outputs, bool) or not isinstance(outputs, int)
            or inputs < 0 or outputs <= 0):
        return None
    cached = usage.get("cached_input_tokens")
    eff_in = float(inputs)
    if not isinstance(cached, bool) and isinstance(cached, int) and cached > 0:
        inc = usage.get("input_includes_cached")
        if inc is True:
            used_cache = min(inputs, cached)
            eff_in = max(0, inputs - used_cache) + _CACHE_READ_DISCOUNT * used_cache
        elif inc is False and usage.get("input_includes_cached_known") is True:
            eff_in = inputs + _CACHE_READ_DISCOUNT * cached
    return eff_in / outputs
def _cost_sample(record: Mapping) -> tuple[float, str] | None:
    estimate = record.get("cost_estimate")
    if not isinstance(estimate, Mapping):
        return None
    source, raw = estimate.get("cost_source"), estimate.get("cost_usd")
    if source == "free_tier_policy":
        return 0.0, source
    if source not in ("pricing_table", "public_prior_pricing", "unit_estimate"):
        return None
    if (isinstance(raw, bool) or not isinstance(raw, (int, float))
            or not math.isfinite(raw) or raw < 0):
        return None
    return float(raw), source
def _build_params(**values) -> dict:
    result = {key: _finite_number(value) for key, value in values.items()}
    if any(value is None for value in result.values()):
        raise ValueError("parameters must be finite numbers")
    if result["half_life_sec"] <= 0.0 or result["p_min"] <= 0.0:
        raise ValueError("half_life_sec and p_min must be positive")
    return result
def _cost_metrics(entries, harness_factor) -> tuple[float | None, float | None, bool, int]:
    rows = []
    for weight, record in entries:
        sample = _cost_sample(record)
        if sample is not None:
            cost, source = sample
            rows.append((weight, cost, harness_factor if source == "unit_estimate" else 1.0))
    weight_sum = math.fsum(w for w, _c, _m in rows)
    if weight_sum <= 0.0:
        return None, None, False, len(rows)
    return (math.fsum(w * c for w, c, _m in rows) / weight_sum,
            math.fsum(w * c * m for w, c, m in rows) / weight_sum, True, len(rows))
def _build_arm(key, entries, params) -> dict:
    pass_pairs, verified, timeout_pairs, latency_pairs, ratio_pairs = [], [], [], [], []
    ratio_count = 0
    for weight, record in entries:
        pass_value, from_verification = _pass_value(record)
        if pass_value is not None:
            pass_pairs.append((weight, pass_value))
            verified.extend([weight] if from_verification else [])
        timeout_pairs.append((weight, _timeout_value(record)))
        if (latency := _latency_sample(record)) is not None:
            latency_pairs.append((weight, latency))
        if (ratio := _token_ratio_sample(record)) is not None:
            ratio_pairs.append((weight, ratio))
            ratio_count += 1
    effective_pass_rate = _weighted_mean(pass_pairs)
    pass_weight_sum = math.fsum(w for w, _v in pass_pairs)
    verified_share = math.fsum(verified) / pass_weight_sum if pass_weight_sum > 0.0 else None
    timeout_rate = _weighted_mean(timeout_pairs)
    p90, mean_ratio = _weighted_quantile(latency_pairs, 0.9), _weighted_mean(ratio_pairs)
    empirical = ratio_count > 0 and mean_ratio is not None
    tax_factor = min(5.0, max(0.5, mean_ratio / 10.0)) if empirical else 1.0
    mean_cost, adjusted_cost, cost_known, cost_count = _cost_metrics(entries, tax_factor)
    eff_lambda = (params["lambda_t_timeout"]
                  if timeout_rate is not None and timeout_rate > params["timeout_threshold"]
                  else params["lambda_t_normal"])
    expected_j = None
    if cost_known and effective_pass_rate is not None and p90 is not None:
        expected_j = (adjusted_cost + eff_lambda * p90
                      + (1.0 - effective_pass_rate) * params["c_escalate_usd"]
                      ) / max(effective_pass_rate, params["p_min"])
    values = (key[0], key[1], key[2], key[3], len(entries),
              math.fsum(w for w, _r in entries), effective_pass_rate, verified_share,
              timeout_rate, _weighted_quantile(latency_pairs, 0.5), p90, mean_ratio,
              tax_factor, "empirical" if empirical else "declared_prior", ratio_count,
              mean_cost, adjusted_cost, cost_known, cost_count, eff_lambda, expected_j)
    return dict(zip(_ARM_FIELDS, values))
def _incomparable_reason(arm: Mapping) -> str | None:
    if not arm["cost_known"] or arm["adjusted_cost_usd"] is None or arm["mean_observed_cost_usd"] is None:
        return "unknown_cost"
    if arm["expected_total_cost_j"] is None or arm["p90_latency_sec"] is None or arm["effective_pass_rate"] is None:
        return "missing_metrics"
    return None
def _pareto_key(arm: Mapping) -> tuple:
    return (arm["expected_total_cost_j"], arm["p90_latency_sec"], -arm["effective_pass_rate"], arm["pool"], arm["model"])
def _dominates(first: Mapping, second: Mapping) -> bool:
    a = (first["expected_total_cost_j"], first["p90_latency_sec"], -first["effective_pass_rate"])
    b = (second["expected_total_cost_j"], second["p90_latency_sec"], -second["effective_pass_rate"])
    return a[0] <= b[0] and a[1] <= b[1] and a[2] <= b[2] and a != b
def _classify_arms(arms: Sequence[Mapping]) -> tuple[list, list, list]:
    frontier, dominated, incomparable, buckets = [], [], [], {}
    for arm in arms:
        reason = _incomparable_reason(arm)
        if reason is not None:
            incomparable.append({**arm, "reason": reason})
        else:
            buckets.setdefault((arm["role_kind"], arm["task_trait"]), []).append(arm)
    for bucket_arms in buckets.values():
        for arm in bucket_arms:
            dominators = sorted((o for o in bucket_arms if o is not arm and _dominates(o, arm)), key=_pareto_key)
            if not dominators:
                frontier.append(dict(arm))
            else:
                dominated.append({**arm, "dominated_by": [{"pool": o["pool"], "model": o["model"]} for o in dominators]})
    frontier.sort(key=_pareto_key)
    dominated.sort(key=_pareto_key)
    incomparable.sort(key=lambda a: (a["role_kind"], a["task_trait"], a["pool"], a["model"]))
    return frontier, dominated, incomparable
def _annotate_cross_harness_tax(arms: list[dict]) -> list[dict]:
    """Compute paired same-model cross-pool HarnessTax ratios (arXiv:2612.05657)."""
    by_model: dict[tuple[str, str, str], list[dict]] = {}
    for arm in arms:
        arm["paired_harness_tax_ratio"] = None
        cost, rate = arm["mean_observed_cost_usd"], arm["effective_pass_rate"]
        if arm["cost_known"] and cost is not None and cost > 0.0 and rate is not None:
            by_model.setdefault((arm["role_kind"], arm["task_trait"], arm["model"]), []).append(arm)
    comparisons: list[dict] = []
    for (role_kind, trait, model), group in sorted(by_model.items()):
        if len({a["pool"] for a in group}) < 2:
            continue
        for arm in group:
            equiv = [o for o in group if abs(o["effective_pass_rate"] - arm["effective_pass_rate"]) <= _EQUIV_PASS_MARGIN + 1e-9]
            if len({o["pool"] for o in equiv}) < 2:
                continue
            cheapest = min(equiv, key=lambda o: (o["mean_observed_cost_usd"], o["pool"]))
            ratio = round(arm["mean_observed_cost_usd"] / cheapest["mean_observed_cost_usd"], 6)
            arm["paired_harness_tax_ratio"] = ratio
            if cheapest["pool"] != arm["pool"] and ratio > 1.0:
                comparisons.append({
                    "role_kind": role_kind, "task_trait": trait, "model": model,
                    "pricier_pool": arm["pool"], "cheaper_pool": cheapest["pool"],
                    "harness_tax_ratio": ratio,
                    "pass_rate_gap": round(arm["effective_pass_rate"] - cheapest["effective_pass_rate"], 6),
                })
    comparisons.sort(key=lambda c: (-c["harness_tax_ratio"], c["model"], c["pricier_pool"]))
    return comparisons
def _evaluate_normalized(normalized, now_ts, params) -> dict:
    groups, half_life = {}, params["half_life_sec"]
    for stamp, record in normalized:
        age = max(0.0, float(now_ts - stamp))
        key = (_role_kind(record), _non_empty_str(record.get("pool")) or "",
               _non_empty_str(record.get("model")) or "", _task_trait(record))
        groups.setdefault(key, []).append((0.5 ** (age / half_life), record))
    arms = sorted((_build_arm(key, groups[key], params) for key in sorted(groups)),
                  key=lambda arm: ((0, *_pareto_key(arm))
                                   if _incomparable_reason(arm) is None
                                   else (1, 0.0, 0.0, 0.0, arm["pool"], arm["model"],
                                         arm["role_kind"], arm["task_trait"])))
    cross_harness = _annotate_cross_harness_tax(arms)
    frontier, dominated, incomparable = _classify_arms(arms)
    best = {}
    for arm in frontier:
        bucket = (arm["role_kind"], arm["task_trait"])
        if bucket not in best or _pareto_key(arm) < _pareto_key(best[bucket]):
            best[bucket] = arm
    rec_keys = ("role_kind", "task_trait", "pool", "model",
                "expected_total_cost_j", "p90_latency_sec", "effective_pass_rate")
    recs = [{**{key: arm[key] for key in rec_keys}, "advisory_only": True,
             "recommendation": "prefer_pareto_frontier_min_expected_total_cost_j"}
            for arm in sorted(best.values(), key=_pareto_key)]
    return {"schema": PARETO_SCHEMA, "read_only": True, "now_ts": now_ts,
            "parameters": dict(params), "arm_count": len(arms), "arms": arms,
            "frontier": frontier, "dominated_arms": dominated,
            "incomparable_arms": incomparable, "cross_harness_comparisons": cross_harness,
            "advisory_recommendations": recs}
def evaluate_pareto_calibration(
    records: Sequence[Mapping] | None, *, now_ts: int,
    half_life_sec: float = 259200.0, c_escalate_usd: float = 0.05,
    lambda_t_normal: float = 0.0005, lambda_t_timeout: float = 0.005,
    timeout_threshold: float = 0.30, p_min: float = 0.05,
) -> dict:
    """Build a pure, read-only weighted Pareto calibration payload."""
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise ValueError("now_ts must be an integer")
    params = _build_params(half_life_sec=half_life_sec, c_escalate_usd=c_escalate_usd,
                           lambda_t_normal=lambda_t_normal, lambda_t_timeout=lambda_t_timeout,
                           timeout_threshold=timeout_threshold, p_min=p_min)
    return _evaluate_normalized(_normalize_records(records), now_ts, params)
def _collect_decisions(normalized) -> list[dict]:
    selected = {}
    for index, (stamp, record) in enumerate(normalized):
        project_id = str(record.get("project_id") or "")
        raw_dispatch = record.get("dispatch_id")
        dispatch_id = str(raw_dispatch).strip() if raw_dispatch is not None else ""
        key = (project_id, dispatch_id) if dispatch_id else (project_id, "", index)
        attempt = _attempt_index(record)
        rank = (stamp, attempt, index)
        if key in selected and selected[key]["rank"] >= rank:
            continue
        selected[key] = {"rank": rank, "ts": stamp, "attempt_index": attempt,
                         "record": record, "project_id": project_id,
                         "dispatch_id": dispatch_id or None}
    return sorted(selected.values(), key=lambda item: (
        item["ts"], item["project_id"], item["dispatch_id"] or "", item["attempt_index"]))
def _select_prefix_arm(prefix, ts_d, decision_record, params) -> dict | None:
    if not prefix:
        return None
    evaluation = _evaluate_normalized(prefix, ts_d, params)
    role_kind, task_trait = _role_kind(decision_record), _task_trait(decision_record)
    candidates = [arm for arm in evaluation["frontier"]
                  if arm["role_kind"] == role_kind and arm["task_trait"] == task_trait]
    return min(candidates, key=_pareto_key) if candidates else None
def _replay_one_decision(decision: dict, normalized, params) -> dict:
    record, ts_d, project_id = decision["record"], decision["ts"], decision["project_id"]
    prefix = [(stamp, item) for stamp, item in normalized
              if stamp < ts_d and str(item.get("project_id") or "") == project_id]
    selected = _select_prefix_arm(prefix, ts_d, record, params)
    sample, pass_pair = _cost_sample(record), _pass_value(record)
    simulated = (selected["mean_observed_cost_usd"] if selected else None,
                 selected["effective_pass_rate"] if selected else None,
                 selected["timeout_rate"] if selected else None)
    return {
        "project_id": project_id, "dispatch_id": decision["dispatch_id"],
        "ts": ts_d, "attempt_index": decision["attempt_index"],
        "replayed": selected is not None,
        "reason": None if selected is not None else "no_prefix_frontier",
        "selected": ({key: selected[key] for key in (
            "role_kind", "task_trait", "pool", "model", "expected_total_cost_j")}
            if selected is not None else None),
        "baseline_cost_usd": sample[0] if sample is not None else None,
        "baseline_pass_rate": pass_pair[0], "baseline_timeout_rate": _timeout_value(record),
        "simulated_cost_usd": simulated[0], "simulated_pass_rate": simulated[1],
        "simulated_timeout_rate": simulated[2],
    }
def _summarize_replay(rows: Sequence[dict]) -> dict:
    replayed = [row for row in rows if row["replayed"]]
    pairs = lambda b, s: [(r[b], r[s]) for r in replayed if r[b] is not None and r[s] is not None]
    total = lambda items, idx: math.fsum(p[idx] for p in items) if items else None
    mean = lambda items, idx: total(items, idx) / len(items) if items else None
    cost = pairs("baseline_cost_usd", "simulated_cost_usd")
    passed = pairs("baseline_pass_rate", "simulated_pass_rate")
    timeout = pairs("baseline_timeout_rate", "simulated_timeout_rate")
    total_rows, count = len(rows), len(replayed)
    return {
        "total_decisions": total_rows, "replayed_decisions": count,
        "unreplayable_decisions": total_rows - count,
        "unknown_cost_decisions": sum(r["baseline_cost_usd"] is None for r in replayed),
        "coverage_ratio": count / total_rows if total_rows else None,
        "cost_paired": {"paired_count": len(cost), "baseline_cost_usd": total(cost, 0), "simulated_cost_usd": total(cost, 1)},
        "pass_paired": {"paired_count": len(passed), "baseline_pass_rate": mean(passed, 0), "simulated_pass_rate": mean(passed, 1)},
        "timeout_paired": {"paired_count": len(timeout), "baseline_timeout_rate": mean(timeout, 0), "simulated_timeout_rate": mean(timeout, 1)},
    }
def evaluate_shadow_replay(
    records: Sequence[Mapping] | None, *,
    half_life_sec: float = 259200.0, c_escalate_usd: float = 0.05,
    lambda_t_normal: float = 0.0005, lambda_t_timeout: float = 0.005,
    timeout_threshold: float = 0.30, p_min: float = 0.05,
) -> dict:
    """Replay terminal decisions against strictly earlier prefix frontiers."""
    params = _build_params(half_life_sec=half_life_sec, c_escalate_usd=c_escalate_usd,
                           lambda_t_normal=lambda_t_normal, lambda_t_timeout=lambda_t_timeout,
                           timeout_threshold=timeout_threshold, p_min=p_min)
    normalized = _normalize_records(records)
    rows = [_replay_one_decision(decision, normalized, params)
            for decision in _collect_decisions(normalized)]
    payload = {"schema": SHADOW_REPLAY_SCHEMA, "method": SHADOW_REPLAY_METHOD,
               "disclaimer": SHADOW_REPLAY_DISCLAIMER, "read_only": True,
               "parameters": dict(params), "decisions": rows}
    payload.update(_summarize_replay(rows))
    return payload
def _format_value(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    return f"{value:.6g}" if isinstance(value, float) else str(value).replace("|", "\\|").replace("\n", " ").strip()
def format_pareto_markdown(payload: Mapping) -> str:
    """Render a read-only Pareto calibration payload as Markdown."""
    lines = [f"# Pareto Calibration ({payload.get('schema')})", "",
             f"- now_ts: {payload.get('now_ts')}", f"- arms: {payload.get('arm_count')}",
             f"- frontier: {len(payload.get('frontier') or [])}"]
    for title, key in (("Arms", "arms"), ("Pareto Frontier", "frontier"),
                       ("Dominated Arms", "dominated_arms"), ("Incomparable Arms", "incomparable_arms")):
        lines.extend(["", f"## {title}"])
        for arm in payload.get(key) or []:
            lines.append(
                f"- {arm.get('role_kind')}/{arm.get('task_trait')} {arm.get('pool')}/{arm.get('model')}: "
                f"pass={_format_value(arm.get('effective_pass_rate'))} p90={_format_value(arm.get('p90_latency_sec'))} "
                f"J={_format_value(arm.get('expected_total_cost_j'))} cost={_format_value(arm.get('mean_observed_cost_usd'))} "
                f"h_tax={_format_value(arm.get('harness_tax_factor'))}({arm.get('harness_tax_source')}) "
                f"paired_tax={_format_value(arm.get('paired_harness_tax_ratio'))} reason={arm.get('reason') or '-'}")
    lines.extend(["", "## Advisory Recommendations"])
    for item in payload.get("advisory_recommendations") or []:
        lines.append(f"- {item.get('role_kind')}/{item.get('task_trait')} {item.get('pool')}/{item.get('model')}: "
                     f"J={_format_value(item.get('expected_total_cost_j'))}")
    return "\n".join(lines) + "\n"
def format_shadow_replay_markdown(payload: Mapping) -> str:
    """Render a read-only walk-forward shadow replay payload as Markdown."""
    lines = [f"# Shadow Replay ({payload.get('schema')})", "",
             f"- method: {payload.get('method')}", f"- disclaimer: {payload.get('disclaimer')}"]
    for key in ("total_decisions", "replayed_decisions", "unreplayable_decisions",
                "unknown_cost_decisions", "coverage_ratio"):
        lines.append(f"- {key}: {_format_value(payload.get(key))}")
    lines.extend(["", "## Paired Statistics"])
    for key in ("cost_paired", "pass_paired", "timeout_paired"):
        block = payload.get(key) or {}
        lines.append(f"- {key}: " + ", ".join(f"{n}={_format_value(v)}" for n, v in block.items()))
    return "\n".join(lines) + "\n"

format_pareto_report_markdown = format_pareto_markdown
format_shadow_replay_report_markdown = format_shadow_replay_markdown
