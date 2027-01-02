"""Layer 5: Historical session dry-run replay and counterfactual statistical evaluator.

Performs strictly read-only, zero-LLM, zero-mutation dry-run evaluation over:
1. Historical host agent sessions (Codex, Antigravity, Claude Code) — comparing
   legacy broad keyword triggers vs current Desktop Hook policy and quantifying
   multi-review loop sessions;
2. Historical project plan-review ledgers (live + compacted archives) — measuring
   ``supersedes`` lineage depth, stall-breaker counterfactuals, and scope
   auto-grading (``major -> routine/milestone``) seat savings;
3. Historical ``dispatch-telemetry.jsonl`` fault codes vs current cached model
   pool readiness.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.plan_review.plan_review_stall import evaluate_plan_review_stall
from synodx.policy.plan_review.routine_review_scope_policy import (
    resolve_minimum_required_review_scope,
)
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.runtime.adapters.historical_session_transcript_reader import (
    HISTORICAL_SESSION_SOURCES,
    scan_historical_sessions_for_dry_run,
)
from synodx.runtime.discovery.runtime_model_probe import cached_pool_models
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.analytics.dispatch_analytics import (
    load_dispatch_telemetry,
    resolve_telemetry_project_id,
)
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

HISTORICAL_SESSION_DRY_RUN_SCHEMA = "historical-session-dry-run/1"

# Pre-fix legacy broad keyword regex used ONLY as a dry-run counterfactual baseline.
_LEGACY_BROAD_PLAN_RE = re.compile(
    r"(?:^|\s)(?:/plan|/grill-me|/brainstorm|/write-plan|@plan)\b"
    r"|方案|架构|设计|规划|重构|双审|拆包|拆小包|工作包|dispatch[-_ ]wave"
    r"|\b(?:architecture|architectural|design\s+plan|implementation\s+plan|refactor\s+plan|rfc|adr|multi-file)\b",
    re.IGNORECASE,
)


def _default_turn_classifier(_source_id: str, prompt_text: str) -> dict:
    legacy_hit = bool(_LEGACY_BROAD_PLAN_RE.search(prompt_text))
    return {
        "current_route": "dual_review" if legacy_hit else "normal_chat",
        "suppressed_stop_or_diag": False,
        "legacy_broad_trigger": legacy_hit,
    }


def _score_single_session(sess: Mapping, classifier: Callable[[str, str], dict]) -> tuple[dict, dict]:
    src = str(sess.get("source_id") or "unknown")
    s_leg = s_dual = s_exec = s_sup = s_norm = 0
    for turn in sess.get("user_turns") or ():
        text = str(turn.get("prompt_text") or "")
        verdict = classifier(src, text)
        if bool(verdict.get("legacy_broad_trigger") or _LEGACY_BROAD_PLAN_RE.search(text)):
            s_leg += 1
        if bool(verdict.get("suppressed_stop_or_diag")):
            s_sup += 1
        route = str(verdict.get("current_route") or "normal_chat")
        if route == "dual_review":
            s_dual += 1
        elif route == "execution_route":
            s_exec += 1
        else:
            s_norm += 1
    rev_calls = int(sess.get("review_call_count") or 0)
    max_per_turn = int(sess.get("max_reviews_per_user_turn") or 0)
    max_consec = int(sess.get("max_consecutive_reviews") or 0)
    is_loop = max_per_turn >= 3 or max_consec >= 3 or rev_calls >= 4
    public_row = {
        "source_id": src,
        "session_ref": str(sess.get("session_ref") or ""),
        "updated_at": sess.get("updated_at"),
        "matched_project": bool(sess.get("matched_project")),
        "user_turn_count": int(sess.get("user_turn_count") or 0),
        "legacy_broad_triggers": s_leg,
        "current_dual_review_triggers": s_dual,
        "current_execution_triggers": s_exec,
        "suppressed_stop_or_diag_turns": s_sup,
        "review_call_count": rev_calls,
        "dispatch_call_count": int(sess.get("dispatch_call_count") or 0),
        "max_reviews_per_user_turn": max_per_turn,
        "max_consecutive_reviews": max_consec,
        "historical_hook_injections": int(sess.get("historical_hook_injections") or 0),
        "invocation_counts": dict(sess.get("invocation_counts") or {}),
        "is_review_loop_session": is_loop,
    }
    return public_row, {"normal_chat_turns": s_norm, "tokens": dict(sess.get("token_totals") or {})}


def _evaluate_session_turns(
    sessions: Sequence[Mapping], classifier: Callable[[str, str], dict],
) -> tuple[dict, list[dict], list[dict]]:
    totals = {
        "session_count": len(sessions), "user_turn_count": 0,
        "legacy_broad_hook_triggers": 0, "current_dual_review_triggers": 0,
        "current_execution_route_triggers": 0, "suppressed_stop_or_diag_turns": 0,
        "normal_chat_turns": 0, "false_positive_reduction_count": 0,
        "false_positive_reduction_rate": 0.0, "total_review_invocations": 0,
        "total_wave_dispatches": 0, "total_historical_hook_injections": 0,
        "review_loop_session_count": 0, "by_source": {},
    }
    per_session_rows: list[dict] = []
    loop_sessions: list[dict] = []
    for sess in sessions:
        row, extra = _score_single_session(sess, classifier)
        src = row["source_id"]
        sb = totals["by_source"].setdefault(src, {
            "sessions": 0, "user_turns": 0, "legacy_triggers": 0,
            "current_dual_review_triggers": 0, "suppressed_turns": 0,
            "review_calls": 0, "wave_dispatches": 0, "review_loop_sessions": 0,
            "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
        })
        sb["sessions"] += 1
        sb["user_turns"] += row["user_turn_count"]
        sb["legacy_triggers"] += row["legacy_broad_triggers"]
        sb["current_dual_review_triggers"] += row["current_dual_review_triggers"]
        sb["suppressed_turns"] += row["suppressed_stop_or_diag_turns"]
        sb["review_calls"] += row["review_call_count"]
        sb["wave_dispatches"] += row["dispatch_call_count"]
        tok = extra["tokens"]
        sb["input_tokens"] += int(tok.get("input_tokens") or 0)
        sb["output_tokens"] += int(tok.get("output_tokens") or 0)
        sb["cached_tokens"] += int(tok.get("cached_tokens") or 0)
        totals["user_turn_count"] += row["user_turn_count"]
        totals["legacy_broad_hook_triggers"] += row["legacy_broad_triggers"]
        totals["current_dual_review_triggers"] += row["current_dual_review_triggers"]
        totals["current_execution_route_triggers"] += row["current_execution_triggers"]
        totals["suppressed_stop_or_diag_turns"] += row["suppressed_stop_or_diag_turns"]
        totals["normal_chat_turns"] += extra["normal_chat_turns"]
        totals["total_review_invocations"] += row["review_call_count"]
        totals["total_wave_dispatches"] += row["dispatch_call_count"]
        totals["total_historical_hook_injections"] += row["historical_hook_injections"]
        per_session_rows.append(row)
        if row["is_review_loop_session"]:
            totals["review_loop_session_count"] += 1
            sb["review_loop_sessions"] += 1
            loop_sessions.append(row)
    reduced = max(0, totals["legacy_broad_hook_triggers"] - totals["current_dual_review_triggers"])
    totals["false_positive_reduction_count"] = reduced
    if totals["legacy_broad_hook_triggers"] > 0:
        totals["false_positive_reduction_rate"] = round(reduced / float(totals["legacy_broad_hook_triggers"]), 4)
    return totals, per_session_rows, loop_sessions


def _load_merged_historical_plans(rt_dir: Path) -> tuple[dict[str, dict], int]:
    plans: dict[str, dict] = {}
    archived_count = 0
    ledger_p = rt_dir / "plan-cross-review-ledger.json"
    if ledger_p.is_file() and not is_reparse_point(ledger_p):
        try:
            reject_reparse_chain(ledger_p)
            try:
                raw_plans = load_plan_review_ledger(ledger_p).get("plans") or {}
            except Exception:
                loaded_raw = json.loads(ledger_p.read_text(encoding="utf-8-sig"))
                raw_plans = (loaded_raw.get("plans") if isinstance(loaded_raw, Mapping) else None) or {}
            for pid, rec in raw_plans.items():
                if isinstance(rec, dict):
                    plans[pid] = rec
        except Exception:
            pass
    arch_p = rt_dir / "compacted-plan-reviews-archive.json"
    if arch_p.is_file() and not is_reparse_point(arch_p):
        try:
            reject_reparse_chain(arch_p)
            arch_raw = json.loads(arch_p.read_text(encoding="utf-8-sig"))
            for pid, entry in ((arch_raw.get("plans") if isinstance(arch_raw, Mapping) else None) or {}).items():
                rec = entry.get("record") if isinstance(entry, Mapping) else None
                if isinstance(rec, dict) and pid not in plans:
                    plans[pid] = rec
                    archived_count += 1
        except Exception:
            pass
    return plans, archived_count


def _evaluate_plan_ledger_dry_run(root: Path, rt_dir: Path, effective: Mapping) -> dict:
    plans, archived_count = _load_merged_historical_plans(rt_dir)
    by_state: dict[str, int] = {}
    superseded_targets = {
        str(rec.get("supersedes")) for rec in plans.values()
        if isinstance(rec.get("supersedes"), str) and rec.get("supersedes") in plans
    }
    heads = [pid for pid in sorted(plans) if pid not in superseded_targets]
    lh = effective.get("long_horizon_policy") if isinstance(effective.get("long_horizon_policy"), Mapping) else {}
    stall_limit = int(lh.get("max_review_stall_rounds") or 2)
    depths: list[int] = []
    chains_ge_3 = would_stall_break = missing_task_id = 0
    major_with_ws = regradable_routine = regradable_milestone = saved_seat_calls = 0

    for rec in plans.values():
        st = str(rec.get("state") or "unknown")
        by_state[st] = by_state.get(st, 0) + 1
        if not rec.get("task_id"):
            missing_task_id += 1
        ws = (rec.get("anchor") or {}).get("write_set") if isinstance(rec.get("anchor"), Mapping) else None
        if str(rec.get("review_scope") or "major") == "major" and isinstance(ws, list) and ws:
            major_with_ws += 1
            regraded = resolve_minimum_required_review_scope(effective, ws, project_root=root)
            eff_sc = regraded.get("effective_scope")
            if eff_sc in ("routine", "milestone"):
                if eff_sc == "routine":
                    regradable_routine += 1
                else:
                    regradable_milestone += 1
                saved_seat_calls += max(
                    0, len(rec.get("required_seats") or ()) * 2 - int(regraded.get("min_formal_seats") or 1)
                )

    for head_id in heads:
        depth, cur, seen = 0, head_id, set()
        while isinstance(cur, str) and cur in plans and cur not in seen:
            seen.add(cur)
            depth += 1
            if plans[cur].get("state") == "changes_requested":
                try:
                    if evaluate_plan_review_stall(plans, cur, max_review_stall_rounds=stall_limit).get("escalation_required"):
                        would_stall_break += 1
                except Exception:
                    pass
            cur = plans[cur].get("supersedes")
        if depth > 0:
            depths.append(depth)
            if depth >= 3:
                chains_ge_3 += 1

    return {
        "total_historical_plans": len(plans), "live_plans": len(plans) - archived_count,
        "archived_plans_included": archived_count, "by_state": by_state,
        "lineage_count": len(depths), "max_lineage_depth": max(depths, default=0),
        "lineages_ge_3_rounds": chains_ge_3, "configured_stall_threshold": stall_limit,
        "historical_nodes_exceeding_stall_threshold": would_stall_break,
        "legacy_plans_missing_task_id": missing_task_id,
        "scope_counterfactual": {
            "historical_major_plans_with_writeset": major_with_ws,
            "regradable_to_routine": regradable_routine,
            "regradable_to_milestone": regradable_milestone,
            "estimated_saved_seat_invocations": saved_seat_calls,
        },
    }


def _evaluate_telemetry_and_pools_dry_run(
    root: Path, effective: Mapping, *, window_days: int | float | None, now_ts: int,
) -> dict:
    try:
        rows, corrupt = load_dispatch_telemetry(
            root,
            window_days=window_days,
            now_ts=now_ts,
            project_id=resolve_telemetry_project_id(root),
            project_id_aliases=[str(effective.get("project_id") or ""), root.name],
        )
    except Exception:
        rows, corrupt = [], 0
    by_error: dict[str, int] = {}
    by_pool: dict[str, dict[str, int]] = {}
    ok_cnt = fail_cnt = 0
    for row in rows:
        if not isinstance(row, Mapping) or row.get("source_kind") == "watched_exec":
            continue
        pb = by_pool.setdefault(str(row.get("pool") or "unknown"), {"total": 0, "ok": 0, "failed": 0})
        pb["total"] += 1
        if row.get("ok") is True:
            ok_cnt += 1
            pb["ok"] += 1
        else:
            fail_cnt += 1
            pb["failed"] += 1
            err = str(row.get("error_code") or row.get("semantic_state") or "unknown_error")
            by_error[err] = by_error.get(err, 0) + 1

    ready_pools: list[str] = []
    tier_counts: dict[str, int] = {}
    s1_fams: set[str] = set()
    s2_fams: set[str] = set()
    for pool_name, models in sorted(cached_pool_models(root).items()):
        if not evaluate_pool_gate(pool_name, dict(effective))["allowed"]:
            continue
        if models:
            ready_pools.append(pool_name)
        for m in models:
            tier, fam = str(m.get("capability_tier") or "unclassified"), str(m.get("origin_family") or "unknown")
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
            if tier == "tier_s1" and fam != "unknown":
                s1_fams.add(fam)
            elif tier == "tier_s2" and fam != "unknown":
                s2_fams.add(fam)
    return {
        "historical_telemetry": {
            "total_model_dispatches": ok_cnt + fail_cnt, "ok_count": ok_cnt, "failed_count": fail_cnt,
            "corrupt_record_count": corrupt,
            "error_breakdown": dict(sorted(by_error.items(), key=lambda kv: (-kv[1], kv[0]))),
            "by_pool": by_pool,
        },
        "current_cached_pool_readiness": {
            "ready_pool_count": len(ready_pools), "ready_pools": ready_pools, "tier_counts": tier_counts,
            "distinct_s1_families": sorted(s1_fams), "distinct_s2_families": sorted(s2_fams),
        },
    }


def build_historical_session_dry_run_report(
    project_root: Path | str,
    *,
    turn_classifier_fn: Callable[[str, str], dict] | None = None,
    home_dir: Path | str | None = None,
    sources: Sequence[str] | None = None,
    window_days: int | float | None = 30,
    since_ts: int | None = None,
    now_ts: int | None = None,
    include_all_workspaces: bool = False,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    """Build a complete zero-write historical session dry-run statistical evaluation report."""
    root = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(root)
    eff_now = int(time.time()) if now_ts is None else int(now_ts)
    try:
        effective = dict(load_effective_config(
            root, global_config_path=global_config_path, project_config_path=project_config_path,
        )["effective"])
    except Exception:
        effective = {}
    scan = scan_historical_sessions_for_dry_run(
        root, home_dir=home_dir, sources=sources or HISTORICAL_SESSION_SOURCES,
        window_days=window_days, since_ts=since_ts, now_ts=eff_now,
        include_all_workspaces=include_all_workspaces,
    )
    turn_stats, session_rows, loop_rows = _evaluate_session_turns(
        scan["sessions"], turn_classifier_fn or _default_turn_classifier,
    )
    plan_stats = _evaluate_plan_ledger_dry_run(root, rt_dir, effective)
    pool_stats = _evaluate_telemetry_and_pools_dry_run(root, effective, window_days=window_days, now_ts=eff_now)
    return {
        "schema": HISTORICAL_SESSION_DRY_RUN_SCHEMA, "dry_run": True, "read_only": True,
        "zero_model_invocations": True, "project_id": str(effective.get("project_id") or root.name),
        "window_days": window_days, "evaluated_at": eff_now,
        "source_scan_summary": scan["source_scan_summary"],
        "hook_and_turn_replay": turn_stats,
        "review_loop_sessions": loop_rows[:25],
        "recent_sessions": session_rows[:30],
        "plan_ledger_counterfactual": plan_stats,
        **pool_stats,
    }


def format_historical_session_dry_run_markdown(report: Mapping) -> str:
    """Render a concise Markdown summary for ``historical-session-dry-run/1``."""
    ht = report.get("hook_and_turn_replay") or {}
    pl = report.get("plan_ledger_counterfactual") or {}
    sc = pl.get("scope_counterfactual") or {}
    tel = report.get("historical_telemetry") or {}
    pr = report.get("current_cached_pool_readiness") or {}
    pct = round(float(ht.get("false_positive_reduction_rate") or 0.0) * 100.0, 1)
    lines = [
        f"# Historical Session Dry-Run Report (`{report.get('schema')}`)", "",
        f"- **project_id**: `{report.get('project_id')}` | **window_days**: `{report.get('window_days')}` | **dry_run**: `{report.get('dry_run')}` (0 LLM calls, 0 writes)", "",
        "## 1. Host Session & Hook Trigger Counterfactual Replay",
        f"- Matched Sessions: **{ht.get('session_count', 0)}** | User Turns Replayed: **{ht.get('user_turn_count', 0)}**",
        f"- Legacy Broad Hook Triggers: **{ht.get('legacy_broad_hook_triggers', 0)}** -> Current Dual-Review Triggers: **{ht.get('current_dual_review_triggers', 0)}** (False-Positive Reduction: **-{ht.get('false_positive_reduction_count', 0)} / -{pct}%**)",
        f"- Suppressed Stop/Diagnosis Turns: **{ht.get('suppressed_stop_or_diag_turns', 0)}** | Execution-Route Turns: **{ht.get('current_execution_route_triggers', 0)}**",
        f"- Historical Review Invocations: **{ht.get('total_review_invocations', 0)}** | Multi-Review Loop Sessions (`>=3` streak or `>=4` total): **{ht.get('review_loop_session_count', 0)}**", "",
        "| Source | Sessions | User Turns | Legacy Triggers | Current Triggers | Suppressed | Review Calls | Loop Sessions |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for src, sb in sorted((ht.get("by_source") or {}).items()):
        lines.append(
            f"| `{src}` | {sb.get('sessions', 0)} | {sb.get('user_turns', 0)} | {sb.get('legacy_triggers', 0)} "
            f"| {sb.get('current_dual_review_triggers', 0)} | {sb.get('suppressed_turns', 0)} "
            f"| {sb.get('review_calls', 0)} | {sb.get('review_loop_sessions', 0)} |"
        )
    lines.extend([
        "", "## 2. Plan-Review Ledger & Archive Counterfactual",
        f"- Historical Plans (Live + Archived): **{pl.get('total_historical_plans', 0)}** (`live={pl.get('live_plans', 0)}`, `archived={pl.get('archived_plans_included', 0)}`)",
        f"- Lineages: **{pl.get('lineage_count', 0)}** | Max `supersedes` Depth: **{pl.get('max_lineage_depth', 0)}** | Lineages `>=3` Rounds: **{pl.get('lineages_ge_3_rounds', 0)}**",
        f"- Scope Auto-Grading Counterfactual: **{sc.get('historical_major_plans_with_writeset', 0)}** `major` plans with `write_set` -> **{sc.get('regradable_to_routine', 0)}** `routine`, **{sc.get('regradable_to_milestone', 0)}** `milestone` (Est. Saved Formal Seat Calls: **{sc.get('estimated_saved_seat_invocations', 0)}**)",
        "", "## 3. Historical Dispatch Telemetry vs Current Cached Pool Readiness",
        f"- Historical Dispatches: **{tel.get('total_model_dispatches', 0)}** (`ok={tel.get('ok_count', 0)}`, `failed={tel.get('failed_count', 0)}`) | Top Historical Errors: `{json.dumps(tel.get('error_breakdown') or {}, ensure_ascii=False)}`",
        f"- Current Ready Cached Pools (**{pr.get('ready_pool_count', 0)}**): `{', '.join(pr.get('ready_pools') or ())}`",
        f"- Current Cached Tier Distribution: `{json.dumps(pr.get('tier_counts') or {}, ensure_ascii=False)}` | S1 Families: `{', '.join(pr.get('distinct_s1_families') or ())}` | S2 Families: `{', '.join(pr.get('distinct_s2_families') or ())}`", "",
    ])
    return "\n".join(lines)
