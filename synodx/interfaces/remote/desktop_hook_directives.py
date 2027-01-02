"""Layer 6: Zero-subprocess Desktop hook directives and SessionStart advisory notices."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.sessions.session_chain_service import summarize_session_chains
from synodx.policy.lifecycle.lookback_contract_policy import (
    LOOKBACK_PLUGIN_ID,
    LOOKBACK_REPORT_SCHEMA,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
from synodx.telemetry.bootstrap.lookback_plugin import load_latest_lookback_report

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_STOP_REVIEW_RE = re.compile(
    r"不要.{0,8}(?:重复|再|反复).{0,6}(?:双审|重审|审核|评审)"
    r"|别再?.{0,6}(?:双审|重审|反复审核)"
    r"|停止.{0,6}(?:双审|反复审核|循环)"
    r"|无休止.{0,8}(?:审核|双审|评审|审)"
    r"|(?:分析|排查|定位).{0,20}(?:反复|无休止|死循环).{0,8}(?:审核|双审|评审)"
    r"|不使用\s*synodx\w*"
    r"|(?:清理|回收).{0,8}worktree"
    r"|还.{0,6}在反复审核",
    re.IGNORECASE,
)
_EXPLICIT_ARCH_CMD_RE = re.compile(
    r"(?:/plan|/grill-me|/brainstorm|/write-plan|@plan)\b|(?<!最)新架构|架构变更|重新设计|redesign",
    re.IGNORECASE,
)
_EXEC_FIX_RE = re.compile(
    r"落地.{0,8}(?:修复|根治)|并行推进|按最新架构.{0,8}(?:修正|推进|实施)|执行.{0,6}安全清理",
    re.IGNORECASE,
)


def _safe_read_text(path: Path) -> str | None:
    try:
        reject_reparse_chain(path)
        if is_reparse_point(path) or not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except (OSError, ValueError):
        return None


def _resolve_worktree_git_dirs(project_root: Path) -> tuple[Path, Path] | None:
    dot_git = project_root / ".git"
    try:
        reject_reparse_chain(dot_git)
        if is_reparse_point(dot_git):
            return None
    except (OSError, ValueError):
        return None
    if dot_git.is_dir():
        return dot_git, dot_git
    raw = _safe_read_text(dot_git)
    if not raw or not raw.startswith("gitdir:"):
        return None
    gitdir_raw = raw.split(":", 1)[1].strip()
    if not gitdir_raw:
        return None
    wt_dir = Path(gitdir_raw) if Path(gitdir_raw).is_absolute() else (project_root / gitdir_raw).resolve()
    try:
        reject_reparse_chain(wt_dir)
        if is_reparse_point(wt_dir) or not wt_dir.is_dir():
            return None
    except (OSError, ValueError):
        return None
    common_dir = wt_dir
    common_raw = _safe_read_text(wt_dir / "commondir")
    if common_raw:
        cand = Path(common_raw) if Path(common_raw).is_absolute() else (wt_dir / common_raw).resolve()
        try:
            reject_reparse_chain(cand)
            if is_reparse_point(cand) or not cand.is_dir():
                return None
        except (OSError, ValueError):
            return None
        common_dir = cand
    return wt_dir, common_dir


def _lookup_packed_ref(common_dir: Path, ref_name: str) -> str | None:
    packed = _safe_read_text(common_dir / "packed-refs")
    if not packed:
        return None
    for line in packed.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("^"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == ref_name:
            cand = parts[0].strip().lower()
            if _HEX40_RE.fullmatch(cand):
                return cand
    return None


def read_worktree_head_no_subprocess(project_root: Path) -> str | None:
    """Resolve current per-worktree git HEAD purely from disk with zero subprocess calls."""
    dirs = _resolve_worktree_git_dirs(Path(project_root))
    if dirs is None:
        return None
    wt_dir, common_dir = dirs
    head_raw = _safe_read_text(wt_dir / "HEAD")
    if not head_raw:
        return None
    lowered = head_raw.lower()
    if _HEX40_RE.fullmatch(lowered):
        return lowered
    if not head_raw.startswith("ref:"):
        return None
    ref_name = head_raw.split(":", 1)[1].strip()
    if not ref_name or ref_name.startswith(("/", "\\")) or "\\" in ref_name or ".." in ref_name.split("/"):
        return None
    for base in (wt_dir, common_dir):
        val = _safe_read_text(base / ref_name)
        if val and _HEX40_RE.fullmatch(val.lower()):
            return val.lower()
    return _lookup_packed_ref(common_dir, ref_name)


def _evaluate_lookback_notice(project_root: Path, effective: Mapping) -> str | None:
    enabled = effective.get("enabled_plugins") or ()
    if not isinstance(enabled, (list, tuple, set, frozenset)) or LOOKBACK_PLUGIN_ID not in enabled:
        return None
    lh = effective.get("long_horizon_policy") if isinstance(effective.get("long_horizon_policy"), Mapping) else {}
    if str(lh.get("lookback_trigger_scope") or "milestone_and_long_horizon") == "manual":
        return None
    expected_pid = str(effective.get("project_id") or project_root.name)
    report = load_latest_lookback_report(project_root)
    if report is None:
        reason = "missing"
    elif not isinstance(report, Mapping) or report.get("status") == "corrupt":
        reason = "corrupt"
    elif report.get("schema") != LOOKBACK_REPORT_SCHEMA or str(report.get("project_id") or "") != expected_pid:
        reason = "schema_or_project_mismatch"
    elif report.get("status") != "pass":
        reason = f"status={report.get('status')}"
    else:
        anchor = str(report.get("code_anchor_commit") or "").strip().lower()
        live_head = read_worktree_head_no_subprocess(project_root)
        if not _HEX40_RE.fullmatch(anchor) or live_head is None:
            reason = "head_unverifiable"
        elif anchor != live_head:
            reason = f"stale_head_mismatch(anchor={anchor[:8]},head={live_head[:8]})"
        else:
            return None
    return (
        f"- Look-Back Advisory (`{reason}`): run `coop_lookback_audit` or "
        f"`python -m synodx lookback --project \"{project_root}\" --mode fast` at milestone boundaries."
    )


def _evaluate_session_chain_notice(project_root: Path) -> str | None:
    summary = summarize_session_chains(project_root)
    if not isinstance(summary, Mapping):
        return None
    if summary.get("status") == "corrupt":
        return "- Session-Chain Advisory (`corrupt`): `.git/synodx/handshakes/session-chains.json` is unreadable."
    by_state = summary.get("by_state") if isinstance(summary.get("by_state"), Mapping) else {}
    armed = int(by_state.get("armed") or 0)
    holds = int(summary.get("hold_count") or 0)
    escalations = int(summary.get("escalation_count") or 0)
    if armed <= 0 and holds <= 0 and escalations <= 0:
        return None
    return (
        f"- Session-Chain Advisory: armed={armed}, hold={holds}, escalation={escalations} "
        f"(read-only view: Dashboard `session_chains` / `coop_status_snapshot`; "
        f"advancing state requires `coop_session_chain_watch` or "
        f"`python -m synodx session chain-watch --project \"{project_root}\" --chain-id <id>`)."
    )


def build_session_start_long_horizon_notice(project_root: Path, effective: Mapping) -> str:
    """Build fail-isolated, zero-subprocess advisory notice for SessionStart hooks."""
    lines: list[str] = []
    try:
        lb_line = _evaluate_lookback_notice(project_root, effective)
        if lb_line:
            lines.append(lb_line)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        pass
    try:
        chain_line = _evaluate_session_chain_notice(project_root)
        if chain_line:
            lines.append(chain_line)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        pass
    if not lines:
        return ""
    return "[SynodX Long-Horizon & Look-Back Notice (Advisory, Non-Blocking)]\n" + "\n".join(lines)


def emit_session_start_only(host: str, text: str) -> dict:
    """Emit a standalone SessionStart advisory payload without dual-review text."""
    if not text:
        return {}
    if host == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def is_stop_review_or_cleanup_prompt(text: str) -> bool:
    """True when the user is stopping review or cleaning worktrees, unless a new architecture is explicit."""
    raw = text or ""
    if _EXPLICIT_ARCH_CMD_RE.search(raw):
        return False
    return _STOP_REVIEW_RE.search(raw) is not None


def execution_directive(payload, text):
    """Host text suggests a route only. Scheduler still checks every binding."""
    meta = payload.get("review_metadata")
    if meta is None and isinstance(payload.get("metadata"), Mapping):
        meta = payload["metadata"].get("review_metadata")
    if isinstance(meta, Mapping) and meta.get("kind") == "architecture_change":
        return ""
    if meta is None:
        raw_text = text or ""
        if re.search(r"(?:/plan|/grill-me|/brainstorm|/write-plan|@plan)\b|架构变更|重新设计|(?<!最)新架构|redesign", raw_text, re.I):
            return ""
        is_fix_route = _EXEC_FIX_RE.search(raw_text) is not None
        if not is_fix_route and re.search(r"(?<!最)新方案", raw_text, re.I):
            return ""
        if not is_fix_route and not re.search(
            r"按.{0,10}方案.{0,8}(执行|实施|推进|拆)|继续.{0,6}(P\d+|工作包|推进)|只补.{0,8}(席|票)|"
            r"阶段验收|阶段合包|最终回头看|交给\s*Scheduler|implement this plan|resume (the )?wave", raw_text, re.I
        ):
            return ""
    return (
        "SynodX Scheduler: 复用已批准父方案，传递 review_metadata，缺失绑定先核验，禁止自动开新方案。"
        "实施包走 coop_dispatch_wave，L0 确定性门禁，L1 小包，L2 阶段合包，L3 最终回头看。"
        "仅恢复原轮缺席，退回意见按影响范围处理。调度监督独立于审核。"
        "断线恢复不绑定单一 Desktop：工作包仍由 coop_dispatch_wave/CLI 交给同一个 Scheduler；"
        "MCP 未连接或工具目录过旧时，允许用 CLI 仅预检现有已授权 manifest，"
        "明确传入 --project、--wave-manifest、--slice-id、--wave-dry-run，"
        "保留原 task_id/stage_id/wp_id 与父摘要（plan_anchor_digest），并查询实际回执，不开启新双审。"
        "若请求可能已送达或停止状态不明，禁止重发或改键绕过；"
        "跨端续作必须先确认原租约已停止并完成授权交接，宿主不得自行改代码替代回执。"
    )


def build_plan_dual_review_directive(
    project_id: str,
    project_root: Path,
    policy: Mapping,
    *,
    long_horizon_notice: str = "",
) -> str:
    """Build the standard dual-review directive with optional SessionStart tail notice."""
    sources = ", ".join(policy.get("required_prior_sources") or ())
    req_flag = str(bool(policy.get("require_plan_review", True))).lower()
    mode_val = str(policy.get("plan_cross_review_mode") or "always")
    seat_mode = policy.get("s1_review_mode", "legacy")
    base = (
        f"[SynodX Onboarded Project Active: `{project_id}` ({project_root})]\n"
        f"- Dual-Review Policy: `require_plan_review={req_flag}`, `plan_cross_review_mode={mode_val}`, `s1_review_mode={seat_mode}` (2 full rounds: Blind R1 + Cross-Review R2).\n"
        f"- Mandatory Architecture Discussion & Frontend Plan Mode Rules:\n"
        f"  1. **External Prior Grounding (Pre-Proposal Gate)**: Before proposing a new architecture or modifying the approved design (even in plain discussion prior to calling `coop_review_plan`), you MUST perform live lookup against latest community practices plus official OpenAI, Google, Anthropic, and DeepSeek technical documentation ({sources}) and summarize the prior comparison.\n"
        f"  2. **2-Round Cross-Family Dual Review**: Only for a new or changed architecture (review_metadata.kind=architecture_change), you MUST invoke the `synodx` MCP tool `coop_review_plan` (`project_root=\"{project_root}\"`, `author_family=\"<your_model_family>\"`, `cross_review_mode=\"{mode_val}\"`) so the scheduler selects independent families under the project policy to execute Round 1 Blind Review + Round 2 Cross-Review and issue `plan-approval-receipt/1`.\n"
        f"     Keep the assigned tiers. For interrupted reviews, check status and resume the original plan ID with the original request.\n"
        f"  3. **Handshake Gate**: Reuse approved plans for implementation via coop_dispatch_wave with review_metadata. Never restart a plan for a milestone or final lookback. Pass `plan_approval_receipt_path` when calling `coop_handshake_offer(kind=\"wp_delegation\")`."
    )
    return f"{base}\n\n{long_horizon_notice}" if long_horizon_notice else base
