"""Task-ID granular per-call deduplication and cost/token aggregation (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from synodx.policy.routing.cost_quota_policy import summarize_cost_breakdown
from synodx.runtime.usage_vocab import TOKEN_USAGE_KEYS as _TOKEN_USAGE_KEYS
from synodx.storage.analytics.analytics_pricing_catalog import _optional_str
from synodx.storage.analytics.analytics_record_filters import _record_source_kind
from synodx.storage.analytics.analytics_report_facts import _record_credit


def _attempt_index_int(value: object) -> int:
    if isinstance(value, bool):
        return 1
    try:
        idx = int(value) if value is not None else 1
    except (TypeError, ValueError):
        return 1
    return idx if idx >= 1 else 1


def _call_identity(record: Mapping, seq_idx: int) -> tuple:
    dispatch_id = _optional_str(record.get("dispatch_id"))
    if dispatch_id is not None:
        return ("call", _record_source_kind(record), dispatch_id, _attempt_index_int(record.get("attempt_index")))
    return ("anon", seq_idx)


def dedupe_telemetry_calls(records: Sequence[Mapping]) -> tuple[list[dict], int]:
    """Deduplicate telemetry calls by (source_kind, dispatch_id, attempt_index)."""
    winners: dict[tuple, tuple[int, dict]] = {}
    dropped = 0
    for seq_idx, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            continue
        key = _call_identity(rec, seq_idx)
        if key in winners:
            dropped += 1
        winners[key] = (seq_idx, dict(rec))
    ordered = [row for _seq, row in sorted(winners.values(), key=lambda pair: pair[0])]
    return ordered, dropped


def classify_call_category(role: object) -> str:
    """Classify a telemetry role into plan / supervision / audit / exec."""
    upper = str(role or "").strip().upper()
    if upper == "PLAN" or upper.startswith("PLAN-") or upper.startswith("PLAN_"):
        return "plan"
    if upper == "MONITOR" or "SUPERVISION" in upper or upper.startswith("MONITOR-"):
        return "supervision"
    if upper.startswith(("REVIEW", "SUP", "ADVISORY")):
        return "audit"
    return "exec"


def _finite_nonneg(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) and val >= 0 else None


def _group_token_totals(group: Sequence[Mapping]) -> tuple[dict, int]:
    totals: dict[str, int | None] = {key: None for key in _TOKEN_USAGE_KEYS}
    covered = 0
    for record in group:
        usage = record.get("token_usage")
        if not isinstance(usage, Mapping) or usage.get("usage_source") != "runtime_reported":
            continue
        covered += 1
        for key in _TOKEN_USAGE_KEYS:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                totals[key] = value if totals[key] is None else totals[key] + value
    return totals, covered


def _nonneg_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _sanitized_call_row(record: Mapping) -> dict:
    dispatch_id = _optional_str(record.get("dispatch_id"))
    source_kind = _record_source_kind(record)
    attempt_idx = _attempt_index_int(record.get("attempt_index"))
    call_id = f"{source_kind}:{dispatch_id}:{attempt_idx}" if dispatch_id else None
    est = record.get("cost_estimate") if isinstance(record.get("cost_estimate"), Mapping) else {}
    usage = record.get("token_usage") if isinstance(record.get("token_usage"), Mapping) else {}
    role = _optional_str(record.get("role"))
    return {
        "call_id": call_id, "source_kind": source_kind, "dispatch_id": dispatch_id,
        "attempt_index": attempt_idx, "ts": record.get("ts"),
        "started_at_ms": record.get("started_at_ms"), "finished_at_ms": record.get("finished_at_ms"),
        "task_id": _optional_str(record.get("task_id")),
        "stage_id": _optional_str(record.get("stage_id")), "wp_id": _optional_str(record.get("wp_id")),
        "plan_id": _optional_str(record.get("plan_id")), "wave_id": _optional_str(record.get("wave_id")),
        "role": role, "category": classify_call_category(role),
        "tier": _optional_str(record.get("tier")), "pool": _optional_str(record.get("pool")),
        "model": _optional_str(record.get("model")), "origin_family": _optional_str(record.get("origin_family")),
        "ok": bool(record.get("ok")) if isinstance(record.get("ok"), bool) else None,
        "semantic_state": _optional_str(record.get("semantic_state")),
        "audit_verdict": _optional_str(record.get("audit_verdict")),
        "error_code": _optional_str(record.get("error_code")),
        "timed_out": bool(record.get("timed_out")), "escalated": bool(record.get("escalated")),
        "duration_ms": _finite_nonneg(record.get("duration_ms")),
        "usage_source": _optional_str(usage.get("usage_source")) or "unknown",
        "input_tokens": _nonneg_int(usage.get("input_tokens")),
        "cached_input_tokens": _nonneg_int(usage.get("cached_input_tokens")),
        "output_tokens": _nonneg_int(usage.get("output_tokens")),
        "reasoning_tokens": _nonneg_int(usage.get("reasoning_tokens")),
        "total_tokens": _nonneg_int(usage.get("total_tokens")),
        "credit_multiplier": _record_credit(record),
        "cost_source": _optional_str(est.get("cost_source")) or _optional_str(record.get("cost_source")) or "unknown",
        "cost_usd": _finite_nonneg(est.get("cost_usd")),
        "cost_balance_mode": _optional_str(record.get("cost_balance_mode")),
        "review_scope": _optional_str(record.get("review_scope")),
    }


def _summarize_task_bucket(task_id: str | None, group: list[dict], *, include_calls: bool) -> dict:
    cats = {"exec": 0, "plan": 0, "audit": 0, "supervision": 0}
    free_calls = paid_calls = unknown_cost = ok_calls = failed_calls = 0
    durations: list[float] = []
    stages: set[str] = set()
    pools: set[str] = set()
    models: set[str] = set()
    for rec in group:
        cats[classify_call_category(rec.get("role"))] += 1
        credit = _record_credit(rec)
        if credit == 0.0:
            free_calls += 1
        elif credit is not None and credit > 0:
            paid_calls += 1
        else:
            unknown_cost += 1
        if rec.get("ok") is True:
            ok_calls += 1
        elif rec.get("ok") is False:
            failed_calls += 1
        dur = _finite_nonneg(rec.get("duration_ms"))
        if dur is not None:
            durations.append(dur)
        stage = _optional_str(rec.get("stage_id"))
        if stage:
            stages.add(stage)
        pool = _optional_str(rec.get("pool"))
        if pool:
            pools.add(pool)
        model = _optional_str(rec.get("model"))
        if model:
            models.add(model)
    tokens, token_covered = _group_token_totals(group)
    breakdown = summarize_cost_breakdown(group)
    total = len(group)
    row = {
        "task_id": task_id,
        "attribution_source": "explicit" if task_id is not None else "unattributed",
        "total_calls": total,
        "exec_calls": cats["exec"],
        "plan_calls": cats["plan"],
        "audit_calls": cats["audit"],
        "supervision_calls": cats["supervision"],
        "free_calls": free_calls,
        "paid_calls": paid_calls,
        "unknown_cost_calls": unknown_cost,
        "ok_calls": ok_calls,
        "failed_calls": failed_calls,
        "total_duration_ms": round(sum(durations), 1) if durations else None,
        "tokens": tokens,
        "token_covered_count": token_covered,
        "token_coverage_ratio": round(token_covered / total, 4) if total else None,
        "known_cost_usd": breakdown.get("known_cost_usd"),
        "cost_source": breakdown.get("cost_source"),
        "priced_count": breakdown.get("priced_count"),
        "free_tier_count": breakdown.get("free_tier_count"),
        "total_tokens_unsplit_count": breakdown.get("total_tokens_unsplit_count"),
        "unknown_count": breakdown.get("unknown_count"),
        "known_credit_units": breakdown.get("known_credit_units"),
        "stages": sorted(stages),
        "pools": sorted(pools),
        "models": sorted(models),
    }
    if include_calls:
        row["calls"] = [_sanitized_call_row(rec) for rec in group]
    return row


def build_task_cost_summary(
    records: Sequence[Mapping], *, include_calls: bool = False,
) -> dict:
    """Aggregate deduplicated calls strictly by explicit task_id vs unattributed."""
    deduped, dropped = dedupe_telemetry_calls(records)
    buckets: dict[str | None, list[dict]] = {}
    explicit_count = 0
    for rec in deduped:
        tid = _optional_str(rec.get("task_id"))
        if tid is not None:
            explicit_count += 1
        buckets.setdefault(tid, []).append(rec)
    explicit_keys = sorted(k for k in buckets if k is not None)
    ordered_keys: list[str | None] = list(explicit_keys)
    if None in buckets:
        ordered_keys.append(None)
    tasks = [
        _summarize_task_bucket(key, buckets[key], include_calls=include_calls)
        for key in ordered_keys
    ]
    total = len(deduped)
    return {
        "unit": "task_id",
        "total_calls": total,
        "duplicate_dropped_count": dropped,
        "explicit_task_id_count": explicit_count,
        "unattributed_call_count": total - explicit_count,
        "task_id_coverage_ratio": round(explicit_count / total, 4) if total else None,
        "task_count": len(explicit_keys),
        "tasks": tasks,
    }


def resolve_plan_explicit_task_id(project_root: object, plan_id: object) -> str | None:
    """Look up an explicitly persisted task_id bound to plan_id; never fabricate from plan_id."""
    pid = _optional_str(plan_id)
    if not pid or project_root is None:
        return None
    import json
    from pathlib import Path
    from synodx.runtime.paths import resolve_project_runtime_dir

    try:
        base = Path(project_root)
        rt = resolve_project_runtime_dir(base)
    except (OSError, TypeError, ValueError):
        return None
    for name in ("plan-cross-review-ledger.json", "plan-advisory-approvals-ledger.json"):
        for cand in (rt / name, base / ".synodx" / name):
            try:
                if not cand.is_file():
                    continue
                doc = json.loads(cand.read_text(encoding="utf-8-sig"))
                rec = (doc.get("plans") or {}).get(pid) if isinstance(doc, Mapping) else None
                tid = _optional_str(rec.get("task_id")) if isinstance(rec, Mapping) else None
                if tid:
                    return tid
            except (OSError, ValueError):
                continue
    feat_dir = rt / "features"
    try:
        if feat_dir.is_dir():
            for fp in sorted(feat_dir.glob("*.json")):
                doc = json.loads(fp.read_text(encoding="utf-8-sig"))
                if not isinstance(doc, Mapping):
                    continue
                plan = doc.get("plan") if isinstance(doc.get("plan"), Mapping) else {}
                if _optional_str(plan.get("plan_id")) == pid:
                    tid = _optional_str(doc.get("task_id"))
                    if tid:
                        return tid
    except (OSError, ValueError):
        return None
    return None


def extract_review_task_context(
    args: object, *, root: object = None, plan_id: object = None,
) -> tuple[str | None, str | None]:
    """Resolve explicit (task_id, stage_id), inheriting persisted plan task_id without fabricating."""
    raw_meta = getattr(args, "review_metadata", None)
    meta: Mapping | None = None
    if isinstance(raw_meta, Mapping):
        meta = raw_meta
    elif isinstance(raw_meta, str) and raw_meta.strip():
        import json
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, Mapping):
                meta = parsed
        except ValueError:
            meta = None
    task_id = (
        (_optional_str(meta.get("task_id")) if meta else None)
        or _optional_str(getattr(args, "task_id", None))
    )
    if task_id is None and root is not None:
        cand_pid = (
            _optional_str(plan_id)
            or (_optional_str(meta.get("parent_plan_id")) if meta else None)
            or _optional_str(getattr(args, "plan_id", None))
        )
        if cand_pid:
            task_id = resolve_plan_explicit_task_id(root, cand_pid)
    stage_id = (
        (_optional_str(meta.get("stage_id")) if meta else None)
        or _optional_str(getattr(args, "stage_id", None))
    )
    return task_id, stage_id


def extract_outcome_usage_and_cost(
    project_root: object, *, pool: str, model: str, outcome: object,
) -> tuple[dict, dict | None]:
    """Unified Layer-3 helper to extract token_usage and frozen local cost_estimate."""
    from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
    from synodx.runtime.discovery.runtime_usage_extractor import (
        extract_runtime_token_usage,
        unknown_usage,
    )
    from synodx.storage.analytics.analytics_pricing_catalog import _load_slice_pricing_context

    out = outcome if isinstance(outcome, Mapping) else {}
    existing = out.get("token_usage")
    if isinstance(existing, Mapping) and existing.get("usage_source") == "runtime_reported":
        usage = dict(existing)
    else:
        try:
            usage = extract_runtime_token_usage(out.get("stdout"), out.get("stderr"))
        except Exception:
            usage = unknown_usage()
    try:
        table, prior, allow_prior = _load_slice_pricing_context(project_root)
        est = resolve_effective_record_cost(
            {"pool": pool, "model": model, "token_usage": usage},
            pricing_table=table, prior=prior, allow_prior_fallback=allow_prior,
        )
    except Exception:
        est = None
    return usage, est


def record_supervision_call_telemetry(
    root: object, *, seat: Mapping, tier: str, outcome: object,
    started_ms: int, finished_ms: int, wave_id: str | None = None,
    project_id: str | None = None, task_id: str | None = None,
) -> None:
    """Best-effort telemetry recorder for S3/S2 dispatch-supervision model calls."""
    try:
        from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
        out = outcome if isinstance(outcome, Mapping) else {}
        usage, cost = extract_outcome_usage_and_cost(
            root, pool=seat["pool"], model=seat["model"], outcome=out)
        to = bool(out.get("timed_out") or out.get("killed_tree") or out.get("stall_reason"))
        ok = (not to and not out.get("error_code")
              and out.get("ok") is not False and out.get("exit_code") in (None, 0))
        dur = out.get("duration_ms")
        record_dispatch_telemetry(
            root, pool=seat["pool"], model=seat["model"], role="MONITOR", ok=ok,
            semantic_state=out.get("semantic_state") or ("ok" if ok else "failed"),
            error_code=out.get("error_code"), timed_out=to,
            duration_ms=dur if dur is not None else max(0, finished_ms - started_ms),
            credit_multiplier=seat.get("credit_multiplier"), dispatch_id=out.get("dispatch_id"),
            attempt_index=1, now_ts=int(finished_ms // 1000), project_id=project_id,
            token_usage=usage, cost_estimate=cost, cost_source=(cost or {}).get("cost_source"),
            source_kind="cli_dispatch", wave_id=wave_id, task_terminal=True,
            cost_balance_mode=_optional_str(seat.get("cost_balance_mode")),
            started_at_ms=started_ms, finished_at_ms=finished_ms, task_id=task_id,
            stage_id="dispatch_supervision", tier=tier)
    except Exception:
        return


