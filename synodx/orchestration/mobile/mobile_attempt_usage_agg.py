"""Layer 4: mobile attempt config, policy snapshot, token usage and cost aggregation."""
from __future__ import annotations
import copy
import math
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import derive_tier
from synodx.policy.routing.cost_quota_policy import COST_ESTIMATE_SCHEMA, derive_usage_total_tokens, resolve_effective_record_cost
from synodx.policy.routing.cost_routing_policy import resolve_config_credit
from synodx.storage.analytics.dispatch_analytics import resolve_local_pricing_context
from synodx.policy.config.layered_config_manager import load_effective_config, load_public_prior_for_config
from synodx.orchestration.mobile.mobile_task_failover import selected_model as _selected_model
from synodx.runtime.discovery.runtime_usage_extractor import USAGE_SCHEMA
from synodx.storage.ledgers.store_cost_quota_ledger import load_cost_quota_policy_file

_TOKEN_SUM_FIELDS = (
    "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_tokens", "total_tokens",
)


def _valid_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def _valid_token_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _attempt_effective_config(bridge) -> dict:
    paths = getattr(bridge, "_config_paths", None)
    paths = paths if isinstance(paths, dict) else {}
    try:
        view = load_effective_config(bridge._root, **paths)
    except Exception:
        return {}
    effective = view.get("effective") if isinstance(view, dict) else None
    return effective if isinstance(effective, dict) else {}


def _attempt_config_paths(bridge) -> tuple[dict, object | None, Path | None]:
    paths = getattr(bridge, "_config_paths", None)
    paths = paths if isinstance(paths, dict) else {}
    global_config_path = paths.get("global_config_path")
    global_dir = Path(global_config_path).parent if global_config_path else None
    return paths, global_config_path, global_dir


def _attempt_pricing_context(bridge) -> tuple[dict, dict, dict | None]:
    effective = dict(_attempt_effective_config(bridge))
    _, global_config_path, global_dir = _attempt_config_paths(bridge)
    pricing_table = {}
    bundle = None
    allow_prior = True
    catalog_status = "not_configured"
    catalog_digest = None
    try:
        bundle = load_cost_quota_policy_file(bridge._root, global_dir=global_dir)
        context = resolve_local_pricing_context(
            bridge._root, effective=effective,
            global_config_path=global_config_path, policy_file=bundle)
        pricing = context.get("pricing_table")
        if isinstance(pricing, Mapping):
            pricing_table = dict(pricing)
        allow_prior = context.get("allow_prior_fallback") is not False
        catalog_status = context.get("pricing_catalog_status") or "unknown"
        catalog_digest = context.get("pricing_catalog_digest")
    except Exception:
        allow_prior = False
        catalog_status = "load_error"
        policy = bundle.get("policy") if isinstance(bundle, Mapping) else None
        pricing = policy.get("model_pricing_table") if isinstance(policy, Mapping) else None
        if isinstance(pricing, Mapping):
            pricing_table = dict(pricing)
    effective.update(
        allow_prior_fallback=allow_prior,
        pricing_catalog_status=catalog_status,
        pricing_catalog_digest=catalog_digest)
    prior = None
    try:
        if effective.get("public_prior_path"):
            prior = load_public_prior_for_config(bridge._root, effective)
    except Exception:
        prior = None
    return effective, pricing_table, prior


def _attempt_policy_snapshot(bridge, executor: Mapping) -> dict:
    degraded: list[str] = []
    paths, global_config_path, global_dir = _attempt_config_paths(bridge)
    effective: dict = {}
    try:
        view = load_effective_config(bridge._root, **paths)
        raw_effective = view.get("effective") if isinstance(view, dict) else None
        if isinstance(raw_effective, dict):
            effective = copy.deepcopy(dict(raw_effective))
        else:
            degraded.append("effective_config")
    except Exception:
        degraded.append("effective_config")
    prior = None
    try:
        if effective.get("public_prior_path"):
            loaded_prior = load_public_prior_for_config(bridge._root, effective)
            if isinstance(loaded_prior, Mapping):
                prior = copy.deepcopy(dict(loaded_prior))
    except Exception:
        degraded.append("public_prior")
    policy = None
    bundle = None
    try:
        bundle = load_cost_quota_policy_file(bridge._root, global_dir=global_dir)
        raw_policy = bundle.get("policy") if isinstance(bundle, Mapping) else None
        if isinstance(raw_policy, Mapping):
            policy = copy.deepcopy(dict(raw_policy))
        if not isinstance(bundle, Mapping) or bundle.get("loaded") is not True:
            source = bundle.get("source") if isinstance(bundle, Mapping) else "unreadable"
            degraded.append(f"cost_quota_policy:{source}")
    except Exception:
        degraded.append("cost_quota_policy:error")
    pricing_snapshot: dict = {}
    allow_prior = True
    catalog_status = "not_configured"
    catalog_digest = None
    try:
        policy_file = (bundle if isinstance(bundle, Mapping)
                       else {"loaded": False, "policy": None})
        context = resolve_local_pricing_context(
            bridge._root, effective=effective,
            global_config_path=global_config_path, policy_file=policy_file)
        raw_pricing = context.get("pricing_table")
        if isinstance(raw_pricing, Mapping):
            pricing_snapshot = copy.deepcopy(dict(raw_pricing))
        allow_prior = context.get("allow_prior_fallback") is not False
        catalog_status = context.get("pricing_catalog_status")
        catalog_digest = context.get("pricing_catalog_digest")
    except Exception:
        degraded.append("pricing_context")
        allow_prior = False
        catalog_status = "load_error"
        catalog_digest = None
        raw_pricing = policy.get("model_pricing_table") if isinstance(policy, Mapping) else None
        if isinstance(raw_pricing, Mapping):
            pricing_snapshot = copy.deepcopy(dict(raw_pricing))
    pools = policy.get("pool_quota_policies") if isinstance(policy, Mapping) else None
    pool = str(executor.get("pool") or "")
    pool_cfg = pools.get(pool) if isinstance(pools, Mapping) else None
    pool_snapshot = copy.deepcopy(dict(pool_cfg)) if isinstance(pool_cfg, Mapping) else None
    model = str(_selected_model(dict(executor)) or "")
    credit = _attempt_credit_multiplier(dict(executor), effective, pool, model, prior)
    return {
        "schema": "attempt-policy-snapshot/1", "pool": pool, "model": model,
        "cost_quota_policy": policy, "credit_multiplier": credit,
        "pricing_snapshot": pricing_snapshot, "pool_quota_policy": pool_snapshot,
        "allow_prior_fallback": allow_prior,
        "pricing_catalog_status": catalog_status,
        "pricing_catalog_digest": catalog_digest,
        "public_prior": prior, "degraded": bool(degraded),
        "degraded_parts": degraded, "frozen_at": round(time.time(), 3),
    }


def _attempt_policy_snapshot_from_meta(attempt_meta: Mapping) -> dict | None:
    nested = attempt_meta.get("policy_snapshot")
    if isinstance(nested, Mapping):
        return dict(nested)
    keys = ("cost_quota_policy", "credit_multiplier", "pricing_snapshot",
            "pool_quota_policy", "policy_snapshot_frozen",
            "allow_prior_fallback", "pricing_catalog_status",
            "pricing_catalog_digest")
    if any(key in attempt_meta for key in keys):
        return {
            "cost_quota_policy": attempt_meta.get("cost_quota_policy"),
            "credit_multiplier": attempt_meta.get("credit_multiplier"),
            "pricing_snapshot": attempt_meta.get("pricing_snapshot"),
            "pool_quota_policy": attempt_meta.get("pool_quota_policy"),
            "public_prior": attempt_meta.get("public_prior"),
            "allow_prior_fallback": attempt_meta.get("allow_prior_fallback"),
            "pricing_catalog_status": attempt_meta.get("pricing_catalog_status"),
            "pricing_catalog_digest": attempt_meta.get("pricing_catalog_digest"),
        }
    return None


def _attempt_cost_estimate(model: str, pool: str, token_usage: dict,
                           pricing_table: dict, prior: dict | None,
                           allow_prior_fallback: bool = True) -> dict:
    """Use the single cost-policy entry point so Mobile matches dispatch_analytics."""
    try:
        return resolve_effective_record_cost(
            {"pool": pool, "model": model, "token_usage": token_usage},
            pricing_table=pricing_table, prior=prior,
            allow_prior_fallback=allow_prior_fallback)
    except Exception:
        return {
            "schema": COST_ESTIMATE_SCHEMA, "usage_source": "unknown",
            "cost_source": "unknown", "cost_usd": None,
        }


def _attempt_credit_multiplier(chosen: dict, effective: dict, pool: str,
                               model: str, prior: dict | None) -> float | None:
    raw = chosen.get("resolved_model_credit") if isinstance(chosen, Mapping) else None
    if _valid_number(raw):
        return float(raw)
    try:
        tier = derive_tier(
            model or "", model_tier_overrides=effective.get("model_tier_overrides"),
            pool=pool, prior=prior)
    except Exception:
        tier = None
    try:
        credit, _source = resolve_config_credit(
            effective.get("model_credit_multipliers"), model or "", tier,
            pool=pool, prior=prior)
    except Exception:
        return None
    return credit if _valid_number(credit) else None


def _executed_attempt_usages(entries: list) -> list[tuple[Mapping, Mapping]]:
    executed: list[tuple[Mapping, Mapping]] = []
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        raw_usage = entry.get("token_usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        if (entry.get("process_spawned") is True
                or usage.get("usage_source") == "runtime_reported"):
            executed.append((entry, usage))
    return executed


def _aggregate_inclusion_semantics(
    executed: list[tuple[Mapping, Mapping]], count_field: str, flag: str,
) -> tuple[bool, bool]:
    states: list[bool | None] = []
    for _entry, usage in executed:
        count = usage.get(count_field)
        if not (_valid_token_int(count) and count > 0):
            continue
        known = usage.get(flag + "_known") is True
        value = usage.get(flag)
        states.append(value if known and isinstance(value, bool) else None)
    if not states or states[0] is None:
        return False, False
    if all(state == states[0] for state in states):
        return states[0], True
    return False, False


def _aggregate_token_usage(entries: list) -> dict:
    executed = _executed_attempt_usages(entries)
    totals = {key: None for key in _TOKEN_SUM_FIELDS}
    usage_source = "unknown"
    for _entry, usage in executed:
        if usage.get("usage_source") == "runtime_reported":
            usage_source = "runtime_reported"
        for key in _TOKEN_SUM_FIELDS:
            if key == "total_tokens":
                continue
            value = usage.get(key)
            if _valid_token_int(value):
                totals[key] = value if totals[key] is None else totals[key] + value
    if executed:
        derived = [derive_usage_total_tokens(usage) for _entry, usage in executed]
        if all(_valid_token_int(value) for value in derived):
            totals["total_tokens"] = sum(derived)
    cached, cached_known = _aggregate_inclusion_semantics(
        executed, "cached_input_tokens", "input_includes_cached")
    reasoning, reasoning_known = _aggregate_inclusion_semantics(
        executed, "reasoning_tokens", "output_includes_reasoning")
    return {
        "schema": USAGE_SCHEMA,
        "usage_source": usage_source,
        **totals,
        "input_includes_cached": cached,
        "input_includes_cached_known": cached_known,
        "output_includes_reasoning": reasoning,
        "output_includes_reasoning_known": reasoning_known,
    }


def _cost_entry_state(entry: object) -> tuple[str, float | None]:
    estimate = entry.get("cost_estimate") if isinstance(entry, Mapping) else None
    if not isinstance(estimate, Mapping):
        return "unknown", None
    source = estimate.get("cost_source")
    cost = estimate.get("cost_usd")
    if source == "free_tier_policy":
        if _valid_number(cost) and float(cost) == 0.0:
            return source, 0.0
        return "unknown", None
    if source in ("pricing_table", "public_prior_pricing"):
        if _valid_number(cost):
            return source, float(cost)
        return "unknown", None
    if source == "total_tokens_unsplit" and cost is None:
        return source, None
    return "unknown", None


def _aggregate_cost_estimate(entries: list, usage_source: str) -> dict:
    raw = entries if isinstance(entries, (list, tuple)) else []
    items = [entry for entry in raw
             if not (isinstance(entry, Mapping) and entry.get("process_spawned") is False)]
    states = [_cost_entry_state(entry) for entry in items]
    sources = [source for source, _amount in states]
    known_values = [amount for _source, amount in states if amount is not None]

    def build(source: str, cost_usd: float | None) -> dict:
        return {
            "schema": COST_ESTIMATE_SCHEMA, "usage_source": usage_source,
            "cost_source": source, "cost_usd": cost_usd,
        }

    if not items:
        return build("unknown", None)
    for source in ("free_tier_policy", "pricing_table", "public_prior_pricing"):
        if all(item_source == source for item_source in sources):
            return build(source, round(sum(known_values), 8))
    if all(item_source == "total_tokens_unsplit" for item_source in sources):
        return build("total_tokens_unsplit", None)
    if known_values:
        return build("partial", round(sum(known_values), 8))
    if all(item_source == "unknown" for item_source in sources):
        return build("unknown", None)
    return build("partial", None)
