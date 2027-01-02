"""Stratified execution-cost report assembly with call-time injection (Layer 3)."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError, summarize_cost_breakdown
from synodx.policy.config.layered_config_manager import LayeredConfigError, compute_effective_governance_policy_digest, load_public_prior_for_config
from synodx.storage.analytics.analytics_pricing_catalog import _load_slice_pricing_context, resolve_local_pricing_context
from synodx.storage.analytics.analytics_report_facts import _is_audit_role, _record_credit, _report_enabled_pools
from synodx.storage.analytics.analytics_report_strata import _report_strata
from synodx.storage.analytics.analytics_task_cost import build_task_cost_summary

_EXECUTION_COST_REPORT_SCHEMA = "execution-cost-report/1"
from synodx.runtime.usage_vocab import (
    AUDIT_VERDICTS as _AUDIT_VERDICTS,
    TOKEN_USAGE_KEYS as _TOKEN_TOTAL_KEYS,
)
_UNSET = object()
_REQUIRED_INJECTIONS = (
    "_report_records_fn", "_build_task_summary_fn", "_enrich_records_with_cost_fn",
    "_validate_source_filter_fn", "_summarize_watched_exec_runs_fn",
)

def _report_effective_config(project_root, global_config_path,
                             project_config_path) -> tuple[dict, dict | None]:
    from synodx.policy.config.layered_config_manager import load_effective_config
    view = load_effective_config(
        Path(project_root), global_config_path=global_config_path,
        project_config_path=project_config_path,
    )
    effective = view.get("effective") if isinstance(view, dict) else None
    return (effective if isinstance(effective, dict) else {}), view

def _report_public_prior(project_root, effective: Mapping) -> dict | None:
    return load_public_prior_for_config(Path(project_root), effective)

def _report_public_prior_safe(project_root, effective: Mapping) -> tuple[dict | None, str, str | None]:
    if not isinstance(effective, Mapping) or not effective.get("public_prior_path"):
        return None, "not_configured", None
    try:
        prior = load_public_prior_for_config(Path(project_root), effective)
    except (CostQuotaPolicyError, LayeredConfigError, OSError, ValueError) as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        return None, "load_error", str(code)
    if prior is None:
        return None, "not_configured", None
    return prior, "loaded", None

def _report_public_prior_strict(project_root, effective: Mapping) -> tuple[dict | None, str, str | None]:
    """Fail-closed loader: a configured-but-broken prior propagates the load error."""
    if not isinstance(effective, Mapping) or not effective.get("public_prior_path"):
        return None, "not_configured", None
    prior = _report_public_prior(project_root, effective)
    if prior is None:
        return None, "not_configured", None
    return prior, "loaded", None

def _report_policy_digest(effective: Mapping) -> str | None:
    try:
        return compute_effective_governance_policy_digest(effective)
    except Exception:
        return None

def _report_verdicts_and_failures(records: list[dict]) -> dict:
    verdicts = {name: 0 for name in _AUDIT_VERDICTS}
    failures: dict = {"total": 0, "by_code": {}, "timeouts": 0}
    for record in records:
        verdict = record.get("audit_verdict")
        if verdict in _AUDIT_VERDICTS:
            verdicts[verdict] += 1
        if record.get("ok") is False:
            failures["total"] += 1
            code = str(record.get("error_code") or record.get("semantic_state") or "unknown")
            failures["by_code"][code] = failures["by_code"].get(code, 0) + 1
            if record.get("timed_out"):
                failures["timeouts"] += 1
    return {
        "audit_verdicts": verdicts,
        "runtime_failures": failures,
        "audit_rejections": verdicts["CHANGES_REQUESTED"] + verdicts["BLOCK"],
    }

def _report_token_sums(records: list[dict]) -> tuple[dict, int]:
    totals: dict[str, int | None] = {key: None for key in _TOKEN_TOTAL_KEYS}
    covered = 0
    for record in records:
        usage = record.get("token_usage")
        if not isinstance(usage, Mapping) or usage.get("usage_source") != "runtime_reported":
            continue
        covered += 1
        for key in _TOKEN_TOTAL_KEYS:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                current = totals[key]
                totals[key] = value if current is None else current + value
    return totals, covered

def _report_cost_summary(records: list[dict], *, cost_breakdown: Mapping | None = None) -> dict:
    breakdown = (
        dict(cost_breakdown) if isinstance(cost_breakdown, Mapping)
        else summarize_cost_breakdown(records)
    )
    free = paid = unknown = exec_calls = audit_calls = 0
    for record in records:
        credit = _record_credit(record)
        if credit == 0.0:
            free += 1
        elif credit is not None and credit > 0:
            paid += 1
        elif credit is None:
            unknown += 1
        if _is_audit_role(record.get("role")):
            audit_calls += 1
        else:
            exec_calls += 1
    tokens, token_covered = _report_token_sums(records)
    total = len(records)
    raw_cost_cov = breakdown.get("cost_coverage_ratio")
    return {
        "total_calls": total,
        "exec_calls": exec_calls,
        "audit_calls": audit_calls,
        "free_calls": free,
        "paid_calls": paid,
        "unknown_cost_calls": unknown,
        "free_call_ratio": round(free / total, 4) if total else None,
        "tokens": tokens,
        "token_covered_count": token_covered,
        "token_coverage_ratio": round(token_covered / total, 4) if total else None,
        "total_cost_usd": breakdown.get("known_cost_usd"),
        "cost_coverage_ratio": round(raw_cost_cov, 4) if raw_cost_cov is not None else None,
        "cost_source": breakdown.get("cost_source"),
        "usage_source": breakdown.get("usage_source"),
        "known_count": breakdown.get("known_count"),
        "total_count": breakdown.get("total_count"),
        "priced_count": breakdown.get("priced_count"),
        "free_tier_count": breakdown.get("free_tier_count"),
        "total_tokens_unsplit_count": breakdown.get("total_tokens_unsplit_count"),
        "unknown_count": breakdown.get("unknown_count"),
        "known_credit_units": breakdown.get("known_credit_units"),
        "credit_known_count": breakdown.get("credit_known_count"),
        "zero_credit_count": breakdown.get("zero_credit_count"),
    }

def _report_seat_row(pool: str, model: str, role: str, group: list[dict]) -> dict:
    calls = len(group)
    oks = sum(1 for r in group if r.get("ok") is True)
    timeouts = sum(1 for r in group if r.get("timed_out"))
    durations = [
        float(r["duration_ms"]) for r in group
        if not isinstance(r.get("duration_ms"), bool)
        and isinstance(r.get("duration_ms"), (int, float))
    ]
    free_credit = paid_credit = total_cost = 0.0
    cost_known = free_calls = paid_calls = 0
    verdicts = {name: 0 for name in _AUDIT_VERDICTS}
    for record in group:
        credit = _record_credit(record)
        if credit == 0.0:
            free_calls += 1
        elif credit is not None and credit > 0:
            paid_calls += 1
            paid_credit += credit
        estimate = record.get("cost_estimate")
        cost_source = estimate.get("cost_source") if isinstance(estimate, Mapping) else None
        cost = estimate.get("cost_usd") if isinstance(estimate, Mapping) else None
        if (cost_source in ("pricing_table", "public_prior_pricing", "free_tier_policy")
                and isinstance(cost, (int, float)) and not isinstance(cost, bool)
                and math.isfinite(cost) and cost >= 0):
            cost_known += 1
            total_cost += float(cost)
        if record.get("audit_verdict") in _AUDIT_VERDICTS:
            verdicts[record["audit_verdict"]] += 1
    tokens, _covered = _report_token_sums(group)
    return {
        "pool": pool, "model": model, "role": role, "calls": calls,
        "ok_rate": round(oks / calls, 4) if calls else None,
        "timeout_rate": round(timeouts / calls, 4) if calls else None,
        "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        "total_duration_ms": round(sum(durations), 1) if durations else None,
        "free_calls": free_calls, "paid_calls": paid_calls,
        "free_credit": round(free_credit, 2), "paid_credit": round(paid_credit, 2),
        "tokens": tokens,
        "cost_usd": round(total_cost, 8) if cost_known else None,
        "audit_verdicts": verdicts,
    }

def _report_by_seat(records: list[dict]) -> list[dict]:
    buckets: dict[tuple[str, str, str], list[dict]] = {}
    for record in records:
        key = (
            str(record.get("pool") or "unknown"),
            str(record.get("model") or "unknown"),
            str(record.get("role") or "unknown"),
        )
        buckets.setdefault(key, []).append(record)
    return [
        _report_seat_row(pool, model, role, buckets[(pool, model, role)])
        for pool, model, role in sorted(buckets)
    ]

def _resolve_report_pricing_inputs(
    project_root: str | Path,
    *,
    effective: Mapping,
    pricing_table,
    allow_prior_fallback: bool | None,
    global_config_path: Path | None,
    project_config_path: Path | None,
    _resolve_pricing_fn=None,
    _load_slice_pricing_fn=None,
    _unset_sentinel=None,
) -> tuple[Mapping | None, str, str | None, bool]:
    """Distinguish unset vs explicit None via _unset_sentinel."""
    unset = _UNSET if _unset_sentinel is None else _unset_sentinel
    resolved_allow = True if allow_prior_fallback is None else bool(allow_prior_fallback)
    if pricing_table is not unset:
        return pricing_table, "not_configured", None, resolved_allow
    if _resolve_pricing_fn is None and _load_slice_pricing_fn is not None:
        table, _prior, allow = _load_slice_pricing_fn(
            project_root,
            global_config_path=global_config_path,
            project_config_path=project_config_path,
        )
        return table, "not_configured", None, (
            allow if allow_prior_fallback is None else resolved_allow)
    resolver = _resolve_pricing_fn or resolve_local_pricing_context
    pricing_ctx = resolver(
        project_root,
        effective=effective,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
    )
    return (
        pricing_ctx["pricing_table"],
        pricing_ctx["pricing_catalog_status"],
        pricing_ctx["pricing_catalog_error"],
        pricing_ctx["allow_prior_fallback"]
        if allow_prior_fallback is None else resolved_allow,
    )

def _require_injected_callbacks(injections: Mapping) -> None:
    for name, fn in injections.items():
        if not callable(fn):
            raise ValueError(f"build_execution_cost_report requires injected callable: {name}")

def _collect_report_records(
    project_root, *, since_ts, slice_id, window_days, stamp, state_dir,
    telemetry_path, source_kind, project_id, dispatch_slice_map,
    _report_records_fn, _summarize_watched_exec_runs_fn, task_id=None,
) -> tuple[list[dict], int | None, dict]:
    include_watched = source_kind == "watched_exec"
    extra = {"task_id": task_id} if task_id is not None else {}
    records, cutoff = _report_records_fn(
        project_root, since_ts=since_ts, slice_id=slice_id, window_days=window_days,
        now_ts=stamp, state_dir=state_dir, telemetry_path=telemetry_path,
        source_kind=source_kind, project_id=project_id,
        include_watched_exec=include_watched, dispatch_slice_map=dispatch_slice_map, **extra,
    )
    watched_records, _watched_cutoff = _report_records_fn(
        project_root, since_ts=since_ts, slice_id=slice_id, window_days=window_days,
        now_ts=stamp, state_dir=state_dir, telemetry_path=telemetry_path,
        source_kind="watched_exec", project_id=project_id,
        include_watched_exec=True, dispatch_slice_map=dispatch_slice_map, **extra,
    )
    return records, cutoff, _summarize_watched_exec_runs_fn(watched_records)

def build_execution_cost_report(
    project_root: str | Path,
    *,
    since_ts: int | None = None,
    slice_id: str | None = None,
    task_id: str | None = None,
    source_kind: str = "all",
    window_days: int = 7,
    now_ts: int | float | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    state_dir: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    strict_public_prior: bool = True,
    project_id: str | None = None,
    activity_check=None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    pricing_table=_UNSET,
    allow_prior_fallback: bool | None = None,
    _report_records_fn=None,
    _build_task_summary_fn=None,
    _enrich_records_with_cost_fn=None,
    _validate_source_filter_fn=None,
    _summarize_watched_exec_runs_fn=None,
    _resolve_pricing_fn=None,
    _load_slice_pricing_fn=None,
    _unset_sentinel=None,
) -> dict:
    """Build a stratified execution-cost and config-alignment report from telemetry."""
    _require_injected_callbacks({
        "_report_records_fn": _report_records_fn, "_build_task_summary_fn": _build_task_summary_fn,
        "_enrich_records_with_cost_fn": _enrich_records_with_cost_fn,
        "_validate_source_filter_fn": _validate_source_filter_fn,
        "_summarize_watched_exec_runs_fn": _summarize_watched_exec_runs_fn,
    })
    source_kind = "all" if source_kind is None else source_kind
    _validate_source_filter_fn(source_kind)
    raw_now = time.time() if now_ts is None else now_ts
    stamp = int(raw_now)
    records, cutoff, watched_exec_runs = _collect_report_records(
        project_root, since_ts=since_ts, slice_id=slice_id, window_days=window_days,
        stamp=stamp, state_dir=state_dir, telemetry_path=telemetry_path,
        source_kind=source_kind, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map, _report_records_fn=_report_records_fn,
        _summarize_watched_exec_runs_fn=_summarize_watched_exec_runs_fn, task_id=task_id,
    )
    turn_root = None if (telemetry_path is not None and state_dir is None) else project_root
    task_summary = _build_task_summary_fn(
        records, watched_exec_runs, project_root=turn_root, state_dir=state_dir,
        project_id=project_id, activity_check=activity_check, now_ts=raw_now,
    )
    effective, _view = _report_effective_config(project_root, global_config_path, project_config_path)
    prior_loader = _report_public_prior_strict if strict_public_prior else _report_public_prior_safe
    prior, prior_status, prior_error = prior_loader(project_root, effective)
    resolved_pricing, catalog_status, catalog_error, resolved_allow_prior = (
        _resolve_report_pricing_inputs(
            project_root, effective=effective, pricing_table=pricing_table,
            allow_prior_fallback=allow_prior_fallback, global_config_path=global_config_path,
            project_config_path=project_config_path, _resolve_pricing_fn=_resolve_pricing_fn,
            _load_slice_pricing_fn=_load_slice_pricing_fn, _unset_sentinel=_unset_sentinel,
        )
    )
    catalog_digest = None
    if catalog_status == "loaded" and pricing_table is (_UNSET if _unset_sentinel is None else _unset_sentinel):
        catalog_digest = (_resolve_pricing_fn or resolve_local_pricing_context)(
            project_root, effective=effective, global_config_path=global_config_path,
            project_config_path=project_config_path,
        ).get("pricing_catalog_digest")
    enriched, cost_breakdown = _enrich_records_with_cost_fn(
        records, pricing_table=resolved_pricing, prior=prior,
        allow_prior_fallback=resolved_allow_prior,
    )
    verdicts = _report_verdicts_and_failures(records)
    return {
        "schema": _EXECUTION_COST_REPORT_SCHEMA, "generated_at": stamp,
        "since_ts": cutoff, "slice_id": slice_id, "task_id": task_id,
        "source_kind": source_kind, "window_days": window_days,
        "record_count": len(records),
        "config": {
            "policy_digest": _report_policy_digest(effective),
            "public_prior_loaded": prior is not None,
            "public_prior_status": prior_status, "public_prior_error": prior_error,
            "pricing_catalog_status": catalog_status,
            "pricing_catalog_error": catalog_error,
            "pricing_catalog_digest": catalog_digest,
            "enabled_pools": sorted(_report_enabled_pools(effective)),
        },
        "cost_summary": _report_cost_summary(enriched, cost_breakdown=cost_breakdown),
        "cost_breakdown": cost_breakdown,
        "strata": _report_strata(records, effective, prior, project_root=project_root),
        "audit_verdicts": verdicts["audit_verdicts"],
        "runtime_failures": verdicts["runtime_failures"],
        "audit_rejections": verdicts["audit_rejections"],
        "by_seat": _report_by_seat(enriched),
        "by_task": build_task_cost_summary(enriched, include_calls=True),
        "task_summary": task_summary,
        "watched_exec_runs": watched_exec_runs,
    }
