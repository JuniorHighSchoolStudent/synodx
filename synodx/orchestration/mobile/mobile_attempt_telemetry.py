"""Layer 4: mobile attempt telemetry, quota and dispatch record capture."""
from __future__ import annotations
import time
from collections.abc import Mapping
from synodx.policy.routing.cost_quota_policy import derive_usage_total_tokens
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry, resolve_telemetry_project_id
from synodx.orchestration.mobile.mobile_task_failover import selected_model as _selected_model
from synodx.orchestration.mobile.mobile_task_turn_store import get_task_turn, update_task_turn
from synodx.runtime.discovery.runtime_usage_extractor import extract_runtime_token_usage, unknown_usage
from synodx.storage.ledgers.store_cost_quota_ledger import load_cost_quota_policy_file, record_quota_consumption
from synodx.orchestration.mobile.mobile_attempt_usage_agg import _aggregate_cost_estimate, _aggregate_token_usage, _attempt_config_paths, _attempt_cost_estimate, _attempt_credit_multiplier, _attempt_policy_snapshot_from_meta, _attempt_pricing_context, _valid_number


def _outcome_timed_out(outcome: Mapping) -> bool:
    code = str(outcome.get("error_code") or "").lower()
    return bool(outcome.get("timed_out") is True or "timeout" in code)


def _outcome_semantic_state(outcome: Mapping) -> str:
    if outcome.get("cancelled") is True:
        return "cancelled"
    if outcome.get("ok") is True:
        return "ok"
    if _outcome_timed_out(outcome):
        return "timed_out"
    return "failed" if outcome.get("error_code") or outcome.get("ok") is False else "unknown"


def _ms_to_seconds(ms: int | None) -> float | int | None:
    if ms is None:
        return None
    return ms // 1000 if ms % 1000 == 0 else ms / 1000.0


def _attempt_times_ms(attempt_meta: Mapping, outcome: Mapping) -> tuple[int | None, int | None]:
    started_ms_raw = attempt_meta.get("attempt_started_ts_ms")
    for key in ("attempt_policy_snapshot", "policy_snapshot"):
        if _valid_number(started_ms_raw):
            break
        snapshot = attempt_meta.get(key)
        if isinstance(snapshot, Mapping):
            started_ms_raw = snapshot.get("attempt_started_ts_ms")
    if not _valid_number(started_ms_raw):
        started_ms_raw = attempt_meta.get("started_ts_ms")
    if _valid_number(started_ms_raw):
        started_ms = int(round(float(started_ms_raw)))
    else:
        started = attempt_meta.get("attempt_started_at")
        if not _valid_number(started):
            return None, None
        started_ms = int(round(float(started) * 1000))
    duration = outcome.get("duration_ms")
    finished_ms = (started_ms + int(round(float(duration)))
                   if _valid_number(duration) else started_ms)
    return started_ms, finished_ms


def _attempt_summary(outcome: Mapping, token_usage: dict, cost_estimate: dict,
                     attempt_meta: Mapping, index: int) -> dict:
    started_ms, finished_ms = _attempt_times_ms(attempt_meta, outcome)
    return {
        "attempt_index": index,
        "attempt_id": attempt_meta.get("attempt_id"),
        "attempt_started_at": _ms_to_seconds(started_ms),
        "attempt_finished_at": _ms_to_seconds(finished_ms),
        "started_ts_ms": started_ms,
        "finished_ts_ms": finished_ms,
        "pool": attempt_meta.get("pool") or "unknown",
        "model": attempt_meta.get("model") or "unknown",
        "ok": bool(outcome.get("ok")),
        "error_code": outcome.get("error_code"),
        **{k: outcome[k] for k in ("upstream_error", "quota_isolation") if k in outcome},
        "cancelled": bool(outcome.get("cancelled")),
        "timed_out": _outcome_timed_out(outcome),
        "duration_ms": outcome.get("duration_ms"),
        "process_spawned": outcome.get("process_spawned") is True,
        "token_usage": dict(token_usage),
        "cost_estimate": dict(cost_estimate),
    }


def _merge_attempt_telemetry(existing, summary: dict) -> list[dict]:
    items = ([dict(item) for item in existing if isinstance(item, Mapping)]
             if isinstance(existing, list) else [])
    index = summary.get("attempt_index")
    for position, item in enumerate(items):
        if item.get("attempt_index") == index:
            items[position] = summary
            return items
    items.append(summary)
    return items


def _persist_attempt_turn_telemetry(bridge, turn_id: str, summary: dict) -> None:
    try:
        current = get_task_turn(bridge._root, turn_id, state_dir=bridge._state_dir) or {}
        entries = _merge_attempt_telemetry(current.get("attempt_telemetry"), summary)
        aggregated_usage = _aggregate_token_usage(entries)
        aggregated_cost = _aggregate_cost_estimate(entries, aggregated_usage["usage_source"])
        update_task_turn(bridge._root, turn_id, {
            "attempt_telemetry": entries,
            "token_usage": aggregated_usage,
            "cost_estimate": aggregated_cost,
        }, state_dir=bridge._state_dir)
    except Exception:
        return


def _quota_unit_delta(unit, token_usage: dict, cost_estimate: dict,
                      credit_multiplier: float | None) -> float | None:
    if unit == "requests":
        raw = 1.0
    elif unit == "credits":
        raw = credit_multiplier
    elif unit == "usd":
        raw = (cost_estimate or {}).get("cost_usd")
    elif unit == "tokens":
        usage = token_usage if isinstance(token_usage, Mapping) else {}
        raw = derive_usage_total_tokens(usage)
    else:
        raw = None
    return float(raw) if _valid_number(raw) else None


def _record_attempt_quota(bridge, turn_id: str, pool: str, attempt_meta: Mapping,
                          token_usage: dict, cost_estimate: dict, index: int,
                          credit_multiplier: float | None,
                          policy_snapshot: Mapping | None = None) -> None:
    try:
        if isinstance(policy_snapshot, Mapping):
            pool_cfg = policy_snapshot.get("pool_quota_policy")
            if not isinstance(pool_cfg, Mapping):
                policy = policy_snapshot.get("cost_quota_policy")
                policies = policy.get("pool_quota_policies") if isinstance(policy, Mapping) else None
                pool_cfg = policies.get(pool) if isinstance(policies, Mapping) else None
        else:
            _, _, global_dir = _attempt_config_paths(bridge)
            bundle = load_cost_quota_policy_file(bridge._root, global_dir=global_dir)
            policy = bundle.get("policy") if isinstance(bundle, Mapping) else None
            policies = policy.get("pool_quota_policies") if isinstance(policy, Mapping) else None
            pool_cfg = policies.get(pool) if isinstance(policies, Mapping) else None
        if not isinstance(pool_cfg, Mapping):
            return
        delta = _quota_unit_delta(
            pool_cfg.get("period_unit"), token_usage, cost_estimate, credit_multiplier)
        if delta is None:
            return
        started = attempt_meta.get("attempt_started_at")
        started_at = int(started) if started is not None else int(time.time())
        period_key = time.strftime("%Y-%m", time.gmtime(started_at))
        record_quota_consumption(
            bridge._root, pool=pool, account_id=pool_cfg.get("account_id") or "default",
            period_key=period_key, dispatch_id=f"turn:{turn_id}",
            attempt_index=index, delta=delta)
    except Exception:
        return


def _record_attempt_dispatch_telemetry(bridge, turn_id: str, chosen: dict, outcome: Mapping,
                                       attempt_meta: Mapping, token_usage: dict,
                                       cost_estimate: dict, index: int,
                                       credit_multiplier: float | None) -> None:
    try:
        pool = str(attempt_meta.get("pool") or chosen.get("pool") or "")
        model = str(attempt_meta.get("model") or _selected_model(chosen) or "")
        role = str(attempt_meta.get("role") or "mobile_turn")
        started = attempt_meta.get("attempt_started_at")
        started_at = int(started) if started is not None else int(time.time())
        project_id = (getattr(bridge, "_project_id", None)
                      or resolve_telemetry_project_id(bridge._root))
        record_dispatch_telemetry(
            bridge._root, pool=pool or "unknown", model=model or "unknown", role=role,
            ok=bool(outcome.get("ok")), semantic_state=_outcome_semantic_state(outcome),
            error_code=outcome.get("error_code"), timed_out=_outcome_timed_out(outcome),
            duration_ms=outcome.get("duration_ms"), credit_multiplier=credit_multiplier,
            dispatch_id=f"turn:{turn_id}", turn_id=turn_id, attempt_index=index,
            now_ts=started_at, state_dir=getattr(bridge, "_state_dir", None),
            project_id=project_id,
            token_usage=token_usage, cost_estimate=cost_estimate, source_kind="mobile_turn",
            task_terminal=bool(outcome.get("ok") or outcome.get("cancelled") is True),
            cancelled=bool(outcome.get("cancelled") is True),
            task_id=attempt_meta.get("task_id"), stage_id=attempt_meta.get("stage_id"),
            tier=attempt_meta.get("tier"))
    except Exception:
        return


def _capture_attempt_telemetry(bridge, turn_id: str, chosen: Mapping, outcome: Mapping,
                               attempt_meta: Mapping) -> None:
    index = int(attempt_meta.get("attempt_index") or 1)
    pool = str(attempt_meta.get("pool") or chosen.get("pool") or "")
    model = str(attempt_meta.get("model") or _selected_model(dict(chosen)) or "")
    try:
        token_usage = extract_runtime_token_usage(outcome.get("stdout"), outcome.get("stderr"))
    except Exception:
        token_usage = unknown_usage()
    snapshot = _attempt_policy_snapshot_from_meta(attempt_meta)
    if snapshot is not None:
        raw_pricing = snapshot.get("pricing_snapshot")
        pricing_table = dict(raw_pricing) if isinstance(raw_pricing, Mapping) else {}
        raw_prior = snapshot.get("public_prior")
        prior = dict(raw_prior) if isinstance(raw_prior, Mapping) else None
        allow_prior = snapshot.get("allow_prior_fallback") is not False
        cost_estimate = _attempt_cost_estimate(
            model, pool, token_usage, pricing_table, prior, allow_prior)
        raw_credit = snapshot.get("credit_multiplier")
        credit = float(raw_credit) if _valid_number(raw_credit) else None
    else:
        effective, pricing_table, prior = _attempt_pricing_context(bridge)
        allow_prior = effective.get("allow_prior_fallback") is True
        cost_estimate = _attempt_cost_estimate(
            model, pool, token_usage, pricing_table, prior, allow_prior)
        credit = _attempt_credit_multiplier(dict(chosen), effective, pool, model, prior)
    summary = _attempt_summary(outcome, token_usage, cost_estimate, attempt_meta, index)
    _persist_attempt_turn_telemetry(bridge, turn_id, summary)
    if outcome.get("process_spawned") is not True:
        return
    _record_attempt_quota(
        bridge, turn_id, pool, attempt_meta, token_usage, cost_estimate, index, credit,
        policy_snapshot=snapshot)
    _record_attempt_dispatch_telemetry(
        bridge, turn_id, dict(chosen),
        outcome, {**dict(attempt_meta), "pool": pool, "model": model},
        token_usage, cost_estimate, index, credit)


def _complete_attempt_meta(bridge, turn_id: str, attempt_meta: Mapping) -> dict:
    """Forward millisecond start and task_id/stage_id persisted on the turn into attempt_meta."""
    meta = dict(attempt_meta)
    try:
        turn = get_task_turn(bridge._root, turn_id,
                             state_dir=getattr(bridge, "_state_dir", None)) or {}
    except Exception:
        turn = {}
    for field in ("task_id", "stage_id"):
        if not meta.get(field) and isinstance(turn.get(field), str) and turn[field].strip():
            meta[field] = turn[field].strip()
    if _valid_number(meta.get("attempt_started_ts_ms")) or not turn:
        return meta
    if turn.get("attempt_id") is not None and turn.get("attempt_id") != meta.get("attempt_id"):
        return meta
    sources = (
        meta.get("attempt_policy_snapshot"), turn,
        turn.get("attempt_policy_snapshot"),
        meta.get("policy_snapshot"), turn.get("policy_snapshot"))
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        started_ms = source.get("attempt_started_ts_ms")
        if _valid_number(started_ms):
            meta["attempt_started_ts_ms"] = started_ms
            return meta
    return meta


def record_attempt_telemetry_and_usage(bridge, turn_id: str, chosen, outcome,
                                       attempt_meta) -> None:
    """Persist turn aggregates first, then best-effort quota and JSONL telemetry."""
    try:
        normalized_chosen = chosen if isinstance(chosen, Mapping) else {}
        normalized_outcome = outcome if isinstance(outcome, Mapping) else {}
        normalized_meta = attempt_meta if isinstance(attempt_meta, Mapping) else {}
        normalized_meta = _complete_attempt_meta(bridge, turn_id, normalized_meta)
        _capture_attempt_telemetry(
            bridge, turn_id, normalized_chosen, normalized_outcome, normalized_meta)
    except Exception:
        return
