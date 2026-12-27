"""Unified multi-project analytics service sharing trace cost/usage semantics."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import time

from synodx.policy.routing.cost_quota_policy import summarize_cost_breakdown
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, normalize_telemetry_timestamps
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.policy.trace.trace_timeline_contract import summarize_task_usage_and_cost

ANALYTICS_UNIFIED_SCHEMA = "synodx-analytics-unified/2"
_STAGE_KEYS = ("exec", "review", "supervisor", "advisory", "other")
_STATUS_GROUPS = (
    ("in_progress", {"running", "in_progress", "pending", "queued", "started", "active"}),
    ("paused", {"paused", "waiting", "suspended"}),
    ("cancelled", {"cancelled", "canceled", "aborted", "stopped", "timeout_cancelled"}),
    ("failed", {"failed", "error", "blocked", "timeout", "timed_out"}),
    ("succeeded", {"succeeded", "success", "ok", "completed", "done", "passed", "pass"}),
)
_STAGE_TOKENS = (
    ("supervisor", ("supervis", "oversight", "watchdog")),
    ("review", ("review", "audit", "critic")),
    ("advisory", ("advis", "consult", "plan")),
    ("exec", ("exec", "worker", "impl", "author", "build")),
)
_OPTIONAL_SECTIONS = {
    "summary", "efficiency", "stage_latency",
    "cost_and_tokens", "by_project", "daily_trends", "by_pool",
}
_SAFE_CODE_RE = re.compile(r"[^a-zA-Z0-9_.:-]+")
_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"']*|(?<!\w)/(?:[A-Za-z0-9._-]+/){2,}[A-Za-z0-9._-]*")


def _validate_inputs(scope: str, window_days: int) -> None:
    if scope not in ("project", "all"):
        raise ValueError("invalid_analytics_scope")
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 0:
        raise ValueError("invalid_window_days")


def _normalize_allowed_set(allowed_project_ids: Sequence[str] | None) -> set[str] | None:
    if allowed_project_ids is None:
        return None
    return {item.strip() for item in allowed_project_ids if isinstance(item, str) and item.strip()}


def _select_target_projects(
    primary_root: Path, scope: str, project_id: str | None,
    allowed_set: set[str] | None, registry_path: Path | None,
) -> list[dict]:
    wanted = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    if allowed_set is not None and wanted is not None and wanted not in allowed_set:
        raise PermissionError("project_access_denied")
    registered = list_registered_projects(registry_path=registry_path, primary_root=primary_root)
    if scope == "all":
        return list(registered) if allowed_set is None else [e for e in registered if e.get("project_id") in allowed_set]
    if wanted is not None:
        return next(([e] for e in registered if e.get("project_id") == wanted), [{"project_id": wanted, "target_root": ""}])
    if not registered:
        return []
    if allowed_set is not None and registered[0].get("project_id") not in allowed_set:
        raise PermissionError("project_access_denied")
    return [registered[0]]


def _source_kind(record: Mapping) -> str:
    return str(record.get("source_kind") or "cli_dispatch").strip() or "cli_dispatch"


def _is_non_model_call(record: Mapping, source_kind: str) -> bool:
    return record.get("is_model_call") is False or source_kind == "watched_exec"


def _record_ts_sec(record: Mapping) -> float:
    norm = normalize_telemetry_timestamps(record)
    for key in ("finished_at_ms", "display_ts_ms", "started_at_ms"):
        val = norm.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val) / 1000.0
    raw = record.get("ts")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    return 0.0


def _in_analytics_window(ts_sec: float, lower: int | None, upper: int) -> bool:
    """Closed-interval clipping on the single normalized second-based time basis."""
    return ts_sec <= upper and (lower is None or ts_sec >= lower)


def _dedupe_records(records: Sequence[tuple[str, dict]]) -> list[tuple[str, dict]]:
    winners: dict[tuple, tuple[float, int, str, dict]] = {}
    for seq_idx, (pid, rec) in enumerate(records):
        raw_did = rec.get("dispatch_id")
        if isinstance(raw_did, str) and raw_did.strip():
            raw_att = rec.get("attempt_index", rec.get("attempt", 0))
            attempt = raw_att if isinstance(raw_att, int) and not isinstance(raw_att, bool) else 0
            key: tuple = (pid, _source_kind(rec), raw_did.strip(), attempt)
        else:
            key = ("anon", pid, seq_idx)
        ts_sec = _record_ts_sec(rec)
        cur = winners.get(key)
        if cur is None or (ts_sec, seq_idx) >= (cur[0], cur[1]):
            winners[key] = (ts_sec, seq_idx, pid, rec)
    return [(pid, rec) for _ts, _seq, pid, rec in sorted(winners.values(), key=lambda x: (x[0], x[1]))]


def _classify_status(record: Mapping) -> str:
    state = str(record.get("semantic_state") or record.get("status") or "").strip().lower()
    if record.get("cancelled") is True:
        return "cancelled"
    for label, members in _STATUS_GROUPS:
        if state in members:
            return label
    if record.get("ok") is True:
        return "succeeded"
    if record.get("ok") is False:
        return "failed"
    return "in_progress"


def _classify_stage(record: Mapping) -> str:
    role = str(record.get("role") or record.get("stage") or "").strip().lower()
    for label, tokens in _STAGE_TOKENS:
        if any(token in role for token in tokens):
            return label
    return "other"


def _latency_bucket(values: list[float]) -> dict:
    if not values:
        return {"sample_count": 0, "p50_ms": None, "p95_ms": None, "avg_ms": None}
    ordered = sorted(values)

    def _pct(pct: float) -> float:
        rank = (len(ordered) - 1) * pct
        low, high = math.floor(rank), math.ceil(rank)
        val = ordered[low] if low == high else ordered[low] + (ordered[high] - ordered[low]) * (rank - low)
        return round(val, 2)

    return {
        "sample_count": len(ordered),
        "p50_ms": _pct(0.50),
        "p95_ms": _pct(0.95),
        "avg_ms": round(sum(ordered) / len(ordered), 2),
    }


def _resolve_cost_source(model_records: Sequence[Mapping], breakdown: Mapping) -> str:
    raw_source = str(breakdown.get("cost_source") or "unknown")
    if raw_source != "pricing_table":
        return raw_source
    seen = {
        str(rec["cost_estimate"]["cost_source"])
        for rec in model_records
        if isinstance(rec.get("cost_estimate"), Mapping) and rec["cost_estimate"].get("cost_source")
    }
    return "public_prior_pricing" if seen == {"public_prior_pricing"} else raw_source


def _build_cost_and_tokens(model_items: Sequence[tuple[str, dict]]) -> dict:
    model_records = [rec for _pid, rec in model_items]
    spans = [
        {
            "project_id": pid, "source_kind": _source_kind(rec), "is_model_call": True,
            "token_usage": dict(rec["token_usage"]) if isinstance(rec.get("token_usage"), Mapping) else {},
            "cost_estimate": dict(rec["cost_estimate"]) if isinstance(rec.get("cost_estimate"), Mapping) else None,
            "credit_multiplier": rec.get("credit_multiplier"),
        }
        for pid, rec in model_items
    ]
    usage, breakdown = summarize_task_usage_and_cost(spans), summarize_cost_breakdown(model_records)
    calls = int(usage["total_model_calls"])
    tokens_cov, cost_cov = int(usage["total_tokens_covered_count"]), int(breakdown["known_count"])
    return {
        "model_call_count": calls,
        "priced_count": int(breakdown["priced_count"]),
        "free_tier_count": int(breakdown["free_tier_count"]),
        "total_tokens_unsplit_count": int(breakdown["total_tokens_unsplit_count"]),
        "unknown_count": int(breakdown["unknown_count"]),
        "cost_source": _resolve_cost_source(model_records, breakdown),
        "known_total_tokens_subtotal": usage["known_total_tokens_subtotal"],
        "total_tokens_covered_count": tokens_cov,
        "total_tokens_coverage_ratio": usage["total_tokens_coverage_ratio"],
        "token_covered_count": int(usage["token_covered_count"]),
        "token_coverage_ratio": usage["token_coverage_ratio"],
        "cost_covered_count": cost_cov,
        "cost_coverage_ratio": breakdown["cost_coverage_ratio"],
        "known_credit_units": breakdown["known_credit_units"],
        "zero_credit_count": int(breakdown["zero_credit_count"]),
        "partial": bool(calls > 0 and (tokens_cov < calls or cost_cov < calls)),
        "estimated_cost_usd": breakdown["known_cost_usd"],
        "usage_source": breakdown["usage_source"],
    }


def _sanitize_code(raw: object, *, viewer: bool) -> str:
    text = str(raw or "").strip()
    if not text:
        return "unspecified"
    if viewer:
        text = _PATH_RE.sub("[redacted]", text)
        text = _SAFE_CODE_RE.sub("_", text).strip("_") or "redacted"
    return text[:64]


def _task_group_key(pid: str, rec: Mapping, idx: int) -> tuple[str, str]:
    for field in ("task_id", "slice_id", "dispatch_id"):
        value = rec.get(field)
        if isinstance(value, str) and value.strip():
            return (pid, f"{field}:{value.strip()}")
    return (pid, f"anon:{idx}")


def _build_summary_and_efficiency(
    items: Sequence[tuple[str, dict]],
    *,
    excluded_non_model: int,
    model_call_count: int,
    viewer: bool,
) -> tuple[dict, dict]:
    counts: Counter[str] = Counter()
    tasks: dict[tuple[str, str], list[str]] = defaultdict(list)
    block_reasons: Counter[str] = Counter()
    audit_total = audit_blocked = 0
    for idx, (pid, rec) in enumerate(items):
        status = _classify_status(rec)
        counts[status] += 1
        tasks[_task_group_key(pid, rec, idx)].append(status)
        if _classify_stage(rec) in ("review", "supervisor"):
            audit_total += 1
            audit_blocked += int(status == "failed")
        if status == "failed":
            reason = rec.get("error_code") or rec.get("block_reason") or "failed"
            block_reasons[_sanitize_code(reason, viewer=viewer)] += 1
    task_total = len(tasks)
    completed = sum(1 for st in tasks.values() if "succeeded" in st or "failed" in st)
    first_pass = sum(1 for st in tasks.values() if st == ["succeeded"])
    rework_sum = sum(max(0, len(st) - 1) for st in tasks.values())
    summary = {
        "task_total": task_total,
        **{key: int(counts[key]) for key in ("succeeded", "failed", "in_progress", "paused", "cancelled")},
        "model_call_count": model_call_count,
        "excluded_non_model_count": excluded_non_model,
    }
    efficiency = {
        "first_pass_rate": round(first_pass / completed, 4) if completed else None,
        "avg_rework_rounds": round(rework_sum / task_total, 4) if task_total else None,
        "audit_block_rate": round(audit_blocked / audit_total, 4) if audit_total else None,
        "top_block_reasons": [
            {"reason_code": code, "count": count}
            for code, count in sorted(block_reasons.items(), key=lambda pair: (-pair[1], pair[0]))[:10]
        ],
    }
    return summary, efficiency


def _build_stage_latency(items: Sequence[tuple[str, dict]]) -> dict:
    overall: list[float] = []
    buckets: dict[str, list[float]] = {key: [] for key in _STAGE_KEYS}
    for _pid, rec in items:
        if _classify_status(rec) == "in_progress":
            continue
        raw = rec.get("duration_ms")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        value = float(raw)
        if not math.isfinite(value) or value < 0:
            continue
        overall.append(value)
        buckets[_classify_stage(rec)].append(value)
    return {
        "end_to_end": _latency_bucket(overall),
        "by_stage": {key: _latency_bucket(buckets[key]) for key in _STAGE_KEYS},
    }


def _group_row(recs: Sequence[tuple[str, dict]], model_recs: Sequence[tuple[str, dict]]) -> dict:
    ct = _build_cost_and_tokens(model_recs)
    statuses = [_classify_status(rec) for _pid, rec in recs]
    task_total = len({_task_group_key(pid, rec, idx) for idx, (pid, rec) in enumerate(recs)})
    return {
        "task_total": task_total,
        "succeeded": statuses.count("succeeded"),
        "failed": statuses.count("failed"),
        "model_call_count": ct["model_call_count"],
        "known_total_tokens_subtotal": ct["known_total_tokens_subtotal"],
        "total_tokens_covered_count": ct["total_tokens_covered_count"],
        "total_tokens_coverage_ratio": ct["total_tokens_coverage_ratio"],
        "estimated_cost_usd": ct["estimated_cost_usd"],
        "cost_source": ct["cost_source"],
        "partial": ct["partial"],
    }


def _build_breakdowns(
    items: Sequence[tuple[str, dict]], model_items: Sequence[tuple[str, dict]],
    project_order: Sequence[str], degraded_ids: set[str],
) -> tuple[list[dict], list[dict], list[dict]]:
    by_proj_all: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    by_proj_model: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    daily_all: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    daily_model: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    pools: dict[str, list[str]] = defaultdict(list)
    for pid, rec in items:
        by_proj_all[pid].append((pid, rec))
        daily_all[datetime.fromtimestamp(_record_ts_sec(rec), tz=timezone.utc).strftime("%Y-%m-%d")].append((pid, rec))
        pools[str(rec.get("pool") or rec.get("backend_pool_id") or "unassigned").strip() or "unassigned"].append(_classify_status(rec))
    for pid, rec in model_items:
        by_proj_model[pid].append((pid, rec))
        daily_model[datetime.fromtimestamp(_record_ts_sec(rec), tz=timezone.utc).strftime("%Y-%m-%d")].append((pid, rec))
    by_project = [{"project_id": pid, **_group_row(by_proj_all[pid], by_proj_model[pid])} for pid in project_order if pid not in degraded_ids]
    daily_trends = [{"date": day, **_group_row(daily_all[day], daily_model[day])} for day in sorted(daily_all)]
    by_pool = [
        {
            "pool_id": pool_id,
            "call_count": len(st),
            "succeeded_count": (succ := st.count("succeeded")),
            "failed_count": (fail := st.count("failed")),
            "success_rate": round(succ / (succ + fail), 4) if (succ + fail) else None,
        }
        for pool_id, st in sorted(pools.items())
    ]
    return by_project, daily_trends, by_pool


def build_unified_analytics(
    primary_root: Path, *, scope: str = "project", project_id: str | None = None,
    allowed_project_ids: Sequence[str] | None = None, window_days: int = 30,
    now_ts: int | None = None, include: Sequence[str] | None = None,
    registry_path: Path | None = None, global_config_path: Path | None = None,
    viewer: bool = False,
) -> dict:
    """Aggregate unified four-dimensional analytics across visible projects."""
    del global_config_path
    _validate_inputs(scope, window_days)
    targets = _select_target_projects(
        Path(primary_root), scope, project_id, _normalize_allowed_set(allowed_project_ids), registry_path,
    )
    effective_now = int(now_ts) if now_ts is not None else int(time.time())
    window_start = 0 if window_days == 0 else effective_now - window_days * 86400
    raw_items: list[tuple[str, dict]] = []
    degraded: list[dict] = []
    degraded_ids: set[str] = set()
    project_order = [str(entry["project_id"]) for entry in targets]
    for entry in targets:
        pid, raw_root = str(entry["project_id"]), str(entry.get("target_root") or "")
        root = Path(raw_root) if raw_root else None
        if root is None or not root.exists() or not root.is_dir():
            degraded.append({"project_id": pid, "reason_code": "project_root_missing"})
            degraded_ids.add(pid)
            continue
        try:
            loaded, _corrupt = load_dispatch_telemetry(root, project_id=pid, include_watched_exec=True)
        except (OSError, PermissionError):
            degraded.append({"project_id": pid, "reason_code": "telemetry_unreadable"})
            degraded_ids.add(pid)
            continue
        raw_items.extend((pid, rec) for rec in loaded)
    lower = None if window_days == 0 else window_start
    qualified = [
        (pid, rec) for pid, rec in raw_items
        if _in_analytics_window(_record_ts_sec(rec), lower, effective_now)
    ]
    deduped = _dedupe_records(qualified)
    model_items = [(pid, rec) for pid, rec in deduped if not _is_non_model_call(rec, _source_kind(rec))]
    cost_and_tokens = _build_cost_and_tokens(model_items)
    summary, efficiency = _build_summary_and_efficiency(
        deduped, excluded_non_model=len(deduped) - len(model_items),
        model_call_count=cost_and_tokens["model_call_count"], viewer=bool(viewer),
    )
    by_project, daily_trends, by_pool = _build_breakdowns(deduped, model_items, project_order, degraded_ids)
    payload = {
        "schema": ANALYTICS_UNIFIED_SCHEMA, "scope": scope, "project_ids": project_order,
        "window_days": window_days, "window_start_ts": window_start, "now_ts": effective_now,
        "viewer_redacted": bool(viewer), "summary": summary, "efficiency": efficiency,
        "stage_latency": _build_stage_latency(deduped), "cost_and_tokens": cost_and_tokens,
        "by_project": by_project, "daily_trends": daily_trends, "by_pool": by_pool,
        "degraded_projects": degraded,
        "empty_state": None if deduped else {
            "code": "no_analytics_records", "title": "当前筛选范围暂无统计数据",
            "hint": "发起派发或切换项目/时间窗口后将呈现统计结果", "action": "switch_project_or_window",
        },
    }
    if include:
        wanted = {str(k).strip() for k in include if str(k).strip()}
        for key in _OPTIONAL_SECTIONS - wanted:
            payload.pop(key, None)
    return payload
