"""Layer 2 纯计算：低成本判定、派发记录归一与利用率窗口统计。"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.quorum.roster_audit_primitives import _COST_KEYS, _COST_TIER_KEYS, _LOW_FLAG_KEYS, _MODEL_KEYS, _POOL_KEYS, _first_text, _is_finite_number, _text


_NON_DISPATCHED_STATUSES = frozenset((
    "hold", "held", "quorum_hold", "selection_hold", "hold_pending", "blocked",
    "blocked_by_hold", "skipped", "queued", "pending", "planned",
    "not_dispatched", "non_dispatched", "undispatched", "not_started",
    "not_executed", "unexecuted", "suppressed", "deferred",
    "cancelled", "canceled", "rejected", "waiting", "awaiting_dispatch",
))


def _first_cost_in_row(row):
    if not isinstance(row, Mapping):
        return None, False
    for key in _LOW_FLAG_KEYS:
        if row.get(key) is True:
            return 0.0, True
    for key in _COST_TIER_KEYS:
        value = _text(row.get(key))
        if value and value.lower() in {"low", "zero", "free", "cheap"}:
            return 0.0, True
    for key in _COST_KEYS:
        value = row.get(key)
        if _is_finite_number(value) and value >= 0:
            return float(value), True
    return None, False


def _lookup_cost_table(table, pool: str, model: str, entry: Mapping,
                       state):
    if not isinstance(table, Mapping):
        return None
    keys = [model, f"{pool}:{model}", f"{pool}/{model}"]
    meta = entry.get("meta")
    if isinstance(meta, Mapping):
        profile_id = _text(meta.get("profile_id"))
        if profile_id:
            keys.append(profile_id)
    for key in keys:
        value = table.get(key)
        if _is_finite_number(value) and value >= 0:
            return float(value)
    for source in (meta,
                   state["pair_meta"].get((pool, model)),
                   state["model_meta"].get(model)):
        if not isinstance(source, Mapping):
            continue
        tier = _first_text(source, ("tier", "capability_tier", "model_tier"))
        if tier:
            value = table.get(tier)
            if _is_finite_number(value) and value >= 0:
                return float(value)
    return None


def _extract_credit(entry, pool: str, model: str, state,
                    effective_config, diagnostics):
    meta = entry.get("meta")
    cost, found = _first_cost_in_row(meta)
    if found:
        return cost
    for source in (state["pair_meta"].get((pool, model)),
                   state["model_meta"].get(model)):
        cost, found = _first_cost_in_row(source)
        if found:
            return cost
    for config in (effective_config, diagnostics):
        if not isinstance(config, Mapping):
            continue
        containers = [config]
        nested = config.get("effective")
        if isinstance(nested, Mapping):
            containers.append(nested)
        for container in containers:
            for table_key in ("model_credit_multipliers", "credit_multipliers",
                              "model_credit_costs", "credit_cost_overrides"):
                cost = _lookup_cost_table(
                    container.get(table_key), pool, model, entry, state)
                if cost is not None:
                    return cost
    return None


def _is_low_cost(entry, pool: str, model: str, state, effective_config,
                 diagnostics, policy) -> bool:
    meta = entry.get("meta")
    if isinstance(meta, Mapping):
        for key in _LOW_FLAG_KEYS:
            if meta.get(key) is True:
                return True
        for key in _COST_TIER_KEYS:
            value = _text(meta.get(key))
            if value and value.lower() in {"low", "zero", "free", "cheap"}:
                return True
    cost = _extract_credit(entry, pool, model, state, effective_config,
                           diagnostics)
    if cost is None:
        return False
    return 0 <= cost <= policy["max_low_cost_credit"]


def _record_is_dispatched(record) -> bool:
    if not isinstance(record, Mapping):
        return False
    hold = record.get("hold")
    if isinstance(hold, Mapping):
        if hold:
            return False
    elif isinstance(hold, str):
        if hold.strip() and hold.strip().lower() not in {"none", "false", "0"}:
            return False
    elif hold:
        return False
    for key in ("held", "is_hold", "skipped"):
        if record.get(key) is True:
            return False
    for key in ("dispatched", "executed", "attempted"):
        if record.get(key) is False:
            return False
    for key in ("status", "state", "outcome", "disposition", "result",
                "event", "kind", "phase"):
        value = record.get(key)
        if not isinstance(value, str):
            continue
        text = value.strip().lower()
        if text in _NON_DISPATCHED_STATUSES:
            return False
        if text.startswith("hold") or "hold" in text.split("_"):
            return False
    return True


def _identity_matches(record, wanted_project, wanted_anchor) -> bool:
    if wanted_project is not None:
        if _text(record.get("project_id")) != wanted_project:
            return False
    if wanted_anchor is not None:
        anchor_id = (_text(record.get("anchor_id"))
                     or _text(record.get("execution_anchor_id")))
        if anchor_id != wanted_anchor:
            return False
    return True


def _record_ts(record):
    for key in ("ts", "timestamp", "finished_at", "started_at"):
        value = record.get(key)
        if _is_finite_number(value):
            return float(value)
    return None


def _is_non_exec_telemetry(record: Mapping) -> bool:
    """Identify watched exec and audit rows that never occupy an EXEC seat."""
    if str(record.get("source_kind") or "").strip().lower() == "watched_exec":
        return True
    if record.get("audit_verdict"):
        return True
    role = str(record.get("role") or "").strip().upper()
    return role.startswith("REVIEW") or role.startswith("SUP")


def _collect_dispatches(recent_telemetry, project_id, anchor_id) -> dict:
    raw: list = []
    if isinstance(recent_telemetry, Mapping):
        raw = [recent_telemetry]
    elif isinstance(recent_telemetry, (list, tuple)):
        raw = list(recent_telemetry)
    elif recent_telemetry is not None and not isinstance(recent_telemetry, (str, bytes)):
        try:
            raw = list(recent_telemetry)
        except TypeError:
            raw = []
    wanted_project = _text(project_id)
    wanted_anchor = _text(anchor_id)
    scanned = 0
    filtered_out = 0
    hold_excluded = 0
    executed = []
    for index, record in enumerate(raw):
        if not isinstance(record, Mapping):
            continue
        scanned += 1
        if _is_non_exec_telemetry(record):
            filtered_out += 1
            continue
        if not _identity_matches(record, wanted_project, wanted_anchor):
            filtered_out += 1
            continue
        if not _record_is_dispatched(record):
            hold_excluded += 1
            continue
        executed.append((index, record))
    if executed and all(_record_ts(record) is not None for _, record in executed):
        executed.sort(key=lambda pair: (_record_ts(pair[1]), pair[0]))
    dispatches: dict[tuple, dict] = {}
    duplicate_attempts = 0
    for index, record in executed:
        dispatch_id = _text(record.get("dispatch_id"))
        key = ("id", dispatch_id) if dispatch_id else ("record", index)
        if key in dispatches:
            duplicate_attempts += 1
        else:
            dispatches[key] = {
                "dispatch_id": dispatch_id,
                "pairs": set(),
                "attempts": 0,
            }
        entry = dispatches[key]
        entry["attempts"] += 1
        pool = _first_text(record, _POOL_KEYS)
        model = _first_text(record, _MODEL_KEYS)
        if pool and model:
            entry["pairs"].add((pool, model))
    return {
        "ordered": list(dispatches.values()),
        "scanned": scanned,
        "filtered_out": filtered_out,
        "hold_excluded": hold_excluded,
        "duplicate_attempts": duplicate_attempts,
    }


def _window_hits(ordered: list[dict], window_size: int):
    window = ordered[-window_size:] if window_size > 0 else []
    hits: dict[tuple[str, str], int] = {}
    for dispatch in window:
        for pair in dispatch["pairs"]:
            hits[pair] = hits.get(pair, 0) + 1
    return window, hits


def _utilization_summary(drift: Mapping, project_id, anchor_id,
                         dispatch_stats: Mapping, window: list[dict],
                         hits: Mapping) -> dict:
    ordered = dispatch_stats["ordered"]
    return {
        "zero_hit_window": drift["zero_hit_window"],
        "project_id": project_id,
        "anchor_id": anchor_id,
        "records_scanned": dispatch_stats["scanned"],
        "records_filtered_out": dispatch_stats["filtered_out"],
        "hold_or_nondispatched_excluded": dispatch_stats["hold_excluded"],
        "duplicate_attempts_collapsed": dispatch_stats["duplicate_attempts"],
        "unique_executed_dispatches": len(ordered),
        "unique_dispatches": len(ordered),
        "window_dispatches": len(window),
        "dispatches_in_window": len(window),
        "window_dispatch_ids": [dispatch.get("dispatch_id") for dispatch in window],
        "hits_by_model": [
            {"pool": pool, "model": model, "hits": count}
            for (pool, model), count in sorted(hits.items())
        ],
    }
