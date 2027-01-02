"""Markdown and text rendering for execution cost and analytics reports (Layer 3)."""

from __future__ import annotations

import math
from collections.abc import Mapping

from synodx.storage.analytics.analytics_report_facts import _is_audit_role


def _md_cell(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return str(value)


def _md_table(lines: list[str], headers, rows) -> None:
    lines.append("| " + " | ".join(str(h) for h in headers) + " |")
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(value) for value in row) + " |")
    lines.append("")


def _format_cost_summary_md(report: Mapping) -> list[str]:
    summary = report.get("cost_summary") or {}
    lines = ["## 汇总", ""]
    _md_table(lines, ("指标", "数值"), (
        ("总调用数", summary.get("total_calls")),
        ("执行席调用", summary.get("exec_calls")),
        ("审计席调用", summary.get("audit_calls")),
        ("零倍率调用 (0.0 项目计量)", summary.get("free_calls")),
        ("正倍率调用 (>0 项目计量)", summary.get("paid_calls")),
        ("倍率未知调用 (项目计量)", summary.get("unknown_cost_calls")),
        ("零倍率调用占比", summary.get("free_call_ratio")),
        ("相对倍率合计 (known_credit_units)", summary.get("known_credit_units")),
        ("token 覆盖率", summary.get("token_coverage_ratio")),
        ("成本覆盖率", summary.get("cost_coverage_ratio")),
        ("已知成本合计 (USD)", summary.get("total_cost_usd")),
        ("成本口径状态 (cost_source)", summary.get("cost_source")),
        ("已定价调用 (priced_count)", summary.get("priced_count")),
        ("免费策略调用 (free_tier_count)", summary.get("free_tier_count")),
        ("未拆分 Token 调用 (total_tokens_unsplit_count)", summary.get("total_tokens_unsplit_count")),
        ("实际费用未知调用 (unknown_count)", summary.get("unknown_count")),
    ))
    tokens = summary.get("tokens") or {}
    _md_table(lines, ("Token 指标", "合计"), tuple(tokens.items()))
    return lines


def _format_strata_md(report: Mapping) -> list[str]:
    lines = ["## 分层配置对齐", ""]
    rows = []
    for name, stratum in (report.get("strata") or {}).items():
        targets = stratum.get("target_share") or {}
        actuals = stratum.get("actual_share") or {}
        for pool, target in targets.items():
            actual = actuals.get(pool)
            rows.append((
                name, pool, target, actual,
                round(float(actual or 0) - float(target or 0), 4),
                stratum.get("calls"),
                "是" if stratum.get("weight_drift_alert") else "否",
                stratum.get("attribution") or "—",
            ))
    _md_table(lines, ("分层", "源池", "目标占比", "实际占比", "漂移", "调用数", "漂移告警", "归因"), rows)
    return lines


def _format_seats_md(report: Mapping) -> list[str]:
    lines = ["## 席位明细", ""]
    by_seat = report.get("by_seat") or []
    headers = ("源池", "模型", "角色", "调用", "成功率", "超时率", "平均耗时(ms)", "付费信用", "成本(USD)")
    for title, want_audit in (("执行席 EXEC-*", False), ("审计席 REVIEW-*/SUP-*", True)):
        rows = [
            (r.get("pool"), r.get("model"), r.get("role"), r.get("calls"),
             r.get("ok_rate"), r.get("timeout_rate"), r.get("avg_duration_ms"),
             r.get("paid_credit"), r.get("cost_usd"))
            for r in by_seat if _is_audit_role(r.get("role")) is want_audit
        ]
        lines.extend((f"### {title}", ""))
        _md_table(lines, headers, rows)
    return lines


def _format_verdicts_md(report: Mapping) -> list[str]:
    lines = ["## 审计结论与运行时失败", ""]
    rows = [
        ("审计结论", name, count)
        for name, count in (report.get("audit_verdicts") or {}).items()
    ]
    rows.append(("审计拒绝合计", "CHANGES_REQUESTED+BLOCK", report.get("audit_rejections")))
    failures = report.get("runtime_failures") or {}
    rows.append(("运行时失败", "合计", failures.get("total")))
    rows.append(("运行时失败", "超时", failures.get("timeouts")))
    rows.extend(
        ("运行时失败", code, count)
        for code, count in (failures.get("by_code") or {}).items()
    )
    _md_table(lines, ("类别", "项", "数量"), rows)
    return lines


def _call_md_row(tid: str, call: Mapping) -> tuple:
    stage_wp = "/".join(x for x in (call.get("stage_id"), call.get("wp_id")) if x) or "—"
    role_tier = f"{call.get('role') or '—'} ({call.get('tier') or '—'})"
    profile = f"{call.get('pool') or '—'}:{call.get('model') or '—'}"
    verdict = call.get("audit_verdict") or call.get("error_code") or call.get("semantic_state")
    outcome = ("OK" if call.get("ok") is True else ("FAIL" if call.get("ok") is False else "—"))
    if verdict and verdict != "ok":
        outcome = f"{outcome}:{verdict}"
    tok_parts = (_md_cell(call.get("input_tokens")), _md_cell(call.get("output_tokens")), _md_cell(call.get("total_tokens")))
    tok_cell = "/".join(tok_parts) if any(p != "—" for p in tok_parts) else "—"
    fee = f"{_md_cell(call.get('cost_usd'))} ({call.get('cost_source') or 'unknown'})"
    return (
        call.get("call_id") or "—", tid, stage_wp, role_tier, profile,
        outcome, call.get("duration_ms"), tok_cell, call.get("credit_multiplier"), fee,
    )


def _format_tasks_md(report: Mapping) -> list[str]:
    by_task = report.get("by_task")
    if not isinstance(by_task, Mapping):
        return []
    lines = [
        "## 按任务消耗明细 (task_id 粒度)",
        "",
        f"- 具名任务数: {by_task.get('task_count', 0)} | 显式归属调用: {by_task.get('explicit_task_id_count', 0)}"
        f" | 未归属调用: {by_task.get('unattributed_call_count', 0)}"
        f" | task_id 覆盖率: {_md_cell(by_task.get('task_id_coverage_ratio'))}"
        f" | 去重丢弃: {by_task.get('duplicate_dropped_count', 0)}",
        "",
    ]
    rows, call_rows, omitted_unattr = [], [], 0
    focused = bool(report.get("task_id"))
    for row in by_task.get("tasks") or []:
        explicit = row.get("attribution_source") == "explicit"
        tid = str(row.get("task_id")) if explicit else "unattributed"
        tok = (row.get("tokens") or {}).get("total_tokens")
        rows.append((
            tid, row.get("attribution_source"), row.get("total_calls"),
            f"{row.get('exec_calls', 0)}/{row.get('plan_calls', 0)}/{row.get('audit_calls', 0)}/{row.get('supervision_calls', 0)}",
            row.get("free_calls"), row.get("paid_calls"), tok,
            row.get("known_credit_units"), row.get("known_cost_usd"), row.get("total_duration_ms"),
        ))
        calls = list(row.get("calls") or ())
        if not calls:
            continue
        cap = len(calls) if (focused or explicit) else 30
        shown = calls[-cap:] if len(calls) > cap else calls
        if not focused and not explicit and len(calls) > cap:
            omitted_unattr += len(calls) - cap
        call_rows.extend(_call_md_row(tid, c) for c in shown if isinstance(c, Mapping))
    _md_table(
        lines,
        ("任务 (task_id)", "归属", "总调用", "执/方/审/监", "零倍率", "正倍率", "Token", "倍率合计", "已知成本(USD)", "总耗时(ms)"),
        rows,
    )
    lines.extend(("### 逐次调用与消耗明细", ""))
    if omitted_unattr:
        lines.extend((f"- 注: 未归属历史调用仅展示最近 30 条（其余 {omitted_unattr} 条已折叠；指定 `--task-id` 可查看任务全量调用）。", ""))
    _md_table(
        lines,
        ("调用标识", "任务 (task_id)", "阶段/包", "角色(档位)", "源池:模型", "状态/结论", "耗时(ms)", "入/出/总Token", "项目倍率", "费用(USD/口径)"),
        call_rows,
    )
    return lines


def format_execution_cost_report_markdown(report: Mapping) -> str:
    """Render the execution-cost report as readable Chinese Markdown tables."""
    source = report if isinstance(report, Mapping) else {}
    cfg = source.get("config") if isinstance(source.get("config"), Mapping) else {}
    lines = [
        "# 执行成本报告",
        "",
        f"- 生成时间: {source.get('generated_at')}",
        f"- 起始时间: {source.get('since_ts')}",
        f"- 任务: {source.get('task_id') or '全部'}",
        f"- 切片: {source.get('slice_id') or '全部'}",
        f"- 窗口天数: {source.get('window_days')}",
        f"- 定价目录: {cfg.get('pricing_catalog_status') or 'unknown'} ({cfg.get('pricing_catalog_digest') or '—'})",
        "",
    ]
    for section in (
        _format_cost_summary_md(source),
        _format_tasks_md(source),
        _format_strata_md(source),
        _format_seats_md(source),
        _format_verdicts_md(source),
    ):
        lines.extend(section)
    return "\n".join(lines).rstrip() + "\n"


def percentile(values: list[float], p: float) -> float | None:
    """Compute linear-interpolated percentile (0-100) rounded to 1 decimal place."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    rank = (len(ordered) - 1) * (p / 100.0)
    low = int(math.floor(rank))
    high = min(low + 1, len(ordered) - 1)
    interpolated = ordered[low] + (rank - low) * (ordered[high] - ordered[low])
    return round(interpolated, 1)


def _compute_group_metrics(records: list[dict]) -> dict:
    attempts = len(records)
    successes = sum(1 for r in records if r.get("ok"))
    failures = attempts - successes
    timeouts = sum(1 for r in records if r.get("timed_out"))
    escalations = sum(1 for r in records if r.get("escalated"))
    durations = [float(r["duration_ms"]) for r in records if r.get("duration_ms") is not None]
    credits = [
        float(r["credit_multiplier"]) for r in records if r.get("credit_multiplier") is not None
    ]
    zero_credit = sum(1 for c in credits if c == 0.0)
    return {
        "attempts": attempts,
        "successes": successes,
        "failures": failures,
        "timeouts": timeouts,
        "escalations": escalations,
        "success_rate": round(successes / attempts, 4) if attempts else 0.0,
        "timeout_rate": round(timeouts / attempts, 4) if attempts else 0.0,
        "escalation_rate": round(escalations / attempts, 4) if attempts else 0.0,
        "p50_duration_ms": percentile(durations, 50.0),
        "p95_duration_ms": percentile(durations, 95.0),
        "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        "total_credit_units": round(sum(credits), 2),
        "avg_credit_multiplier": round(sum(credits) / len(credits), 3) if credits else None,
        "zero_credit_attempts": zero_credit,
        "zero_credit_share": round(zero_credit / attempts, 4) if attempts else 0.0,
    }


def _group_by_key(records: list[dict], key_fn, extra_fields_fn) -> list[dict]:
    buckets: dict[tuple, list[dict]] = {}
    for rec in records:
        key = key_fn(rec)
        buckets.setdefault(key, []).append(rec)
    rows = []
    for key in sorted(buckets):
        group = buckets[key]
        row = extra_fields_fn(key, group)
        row.update(_compute_group_metrics(group))
        rows.append(row)
    return rows


def _build_recommendations(
    records: list[dict], by_pool: list[dict], by_model: list[dict]
) -> dict:
    cooldown_candidates = []
    for m in by_model:
        if m["attempts"] >= 2 and (m["timeout_rate"] >= 0.30 or m["success_rate"] < 0.50):
            reasons = []
            if m["timeout_rate"] >= 0.30:
                reasons.append(f"timeout_rate={m['timeout_rate']:.2f}")
            if m["success_rate"] < 0.50:
                reasons.append(f"success_rate={m['success_rate']:.2f}")
            cooldown_candidates.append(
                {
                    "profile_id": m["profile_id"],
                    "timeout_rate": m["timeout_rate"],
                    "success_rate": m["success_rate"],
                    "reason": ", ".join(reasons),
                }
            )
    weight_hints = []
    for p in by_pool:
        if p["attempts"] < 2:
            continue
        if p["success_rate"] >= 0.85 and p["timeout_rate"] <= 0.10:
            hint = "increase_weight"
        elif p["success_rate"] < 0.60 or p["timeout_rate"] >= 0.30:
            hint = "reduce_weight"
        else:
            hint = "keep"
        weight_hints.append(
            {
                "pool": p["pool"],
                "hint": hint,
                "attempts": p["attempts"],
                "success_rate": p["success_rate"],
                "timeout_rate": p["timeout_rate"],
            }
        )
    e3_records = [
        r
        for r in records
        if str(r.get("role") or "").upper() == "EXEC-E3"
        or str(r.get("initial_role") or "").upper() == "EXEC-E3"
        or str(r.get("complexity") or "").upper() == "E3"
    ]
    e3_metrics = _compute_group_metrics(e3_records)
    return {
        "cooldown_candidates": cooldown_candidates,
        "weight_hints": weight_hints,
        "e3_routing_summary": {
            "e3_attempts": e3_metrics["attempts"],
            "e3_success_rate": e3_metrics["success_rate"],
            "e3_escalation_rate": e3_metrics["escalation_rate"],
            "zero_credit_attempts": e3_metrics["zero_credit_attempts"],
            "zero_credit_share": e3_metrics["zero_credit_share"],
        },
    }


def format_analytics_text(summary: dict) -> str:
    """Format analytics summary as a concise human-readable CLI report."""
    ov = summary.get("overall", {})
    lines = [
        f"Dispatch Analytics Summary (window_days={summary.get('window_days')}, "
        f"corrupt_lines={summary.get('corrupt_lines', 0)})",
        f"Overall: attempts={ov.get('attempts', 0)} "
        f"success_rate={ov.get('success_rate', 0.0):.1%} "
        f"timeout_rate={ov.get('timeout_rate', 0.0):.1%} "
        f"escalation_rate={ov.get('escalation_rate', 0.0):.1%} "
        f"p50={ov.get('p50_duration_ms')}ms p95={ov.get('p95_duration_ms')}ms "
        f"credits={ov.get('total_credit_units', 0.0)}",
    ]
    by_pool = summary.get("by_pool") or []
    if by_pool:
        lines.append("By Pool:")
        for row in by_pool:
            lines.append(
                f"  - {row['pool']}: attempts={row['attempts']} "
                f"success={row['success_rate']:.1%} timeout={row['timeout_rate']:.1%} "
                f"p50={row['p50_duration_ms']}ms"
            )
    by_model = sorted(
        summary.get("by_model") or [], key=lambda m: m.get("attempts", 0), reverse=True
    )[:5]
    if by_model:
        lines.append("Top Models:")
        for row in by_model:
            lines.append(
                f"  - {row['profile_id']}: attempts={row['attempts']} "
                f"success={row['success_rate']:.1%} timeout={row['timeout_rate']:.1%}"
            )
    by_task = summary.get("by_task") if isinstance(summary.get("by_task"), Mapping) else {}
    if by_task:
        lines.append(
            f"By Task (task_id): tasks={by_task.get('task_count', 0)} "
            f"explicit_calls={by_task.get('explicit_task_id_count', 0)} "
            f"unattributed_calls={by_task.get('unattributed_call_count', 0)}"
        )
        for trow in (by_task.get("tasks") or ())[:10]:
            label = trow.get("task_id") if trow.get("attribution_source") == "explicit" else "unattributed"
            tok = (trow.get("tokens") or {}).get("total_tokens")
            lines.append(
                f"  - {label}: calls={trow.get('total_calls', 0)} "
                f"(E/P/A/S={trow.get('exec_calls', 0)}/{trow.get('plan_calls', 0)}/"
                f"{trow.get('audit_calls', 0)}/{trow.get('supervision_calls', 0)}) "
                f"zero_mult={trow.get('free_calls', 0)} pos_mult={trow.get('paid_calls', 0)} "
                f"tokens={tok} credits={trow.get('known_credit_units')} usd={trow.get('known_cost_usd')}"
            )
    recs = summary.get("recommendations") or {}
    cooldowns = recs.get("cooldown_candidates") or []
    hints = recs.get("weight_hints") or []
    if cooldowns or hints:
        lines.append("Recommendations (read-only):")
        for c in cooldowns:
            lines.append(f"  - cooldown {c['profile_id']} ({c['reason']})")
        for h in hints:
            lines.append(f"  - pool {h['pool']}: {h['hint']}")
    return "\n".join(lines)
