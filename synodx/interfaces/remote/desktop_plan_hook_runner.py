"""Layer 6: Deterministic lifecycle hook processor across Antigravity, Codex, and Claude Code plan modes."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.remote.desktop_hook_directives import (
    build_plan_dual_review_directive, execution_directive, is_stop_review_or_cleanup_prompt,
    build_session_start_long_horizon_notice,
    emit_session_start_only,
)
from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.orchestration.plan_review.automated_plan_review_runner import default_plan_review_ledger_path
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.orchestration.sessions.desktop_session_registration import resolve_project_plan_review_policy
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest, default_project_config_path, load_effective_config,
)
from synodx.runtime.io_primitives import atomic_write_compact_json
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

SUPPORTED_DESKTOP_HOOK_HOSTS = ("antigravity", "codex", "claude")
ANTIGRAVITY_SAME_PROMPT_DEBOUNCE_SEC = 30
ANTIGRAVITY_LOCK_TIMEOUT_SEC = 0.015
_APPROVED_ROLLING_HINT = " 已批准实施可走 `feature-execution/2` 滚动执行：本地确认一次后由 Scheduler 按成果滚动派发各轮工作包；用 `python -m synodx.interfaces.remote.mcp_plan_review_tools --project . --execute-approved <plan.json>`（可加 `--foreground`）交给同一 Scheduler。本提示仅引导，不执行任何任务。"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PLAN_INTENT_RE = re.compile(
    r"(?:^|\s)(?:/plan|/grill-me|/brainstorm|/write-plan|@plan)\b"
    r"|架构(?:变更|设计|方案|改造|重构|评审|双审)|(?<!最)新架构|重新设计|重构(?:方案|架构|设计)|多文件重构|跨模块重构|dispatch[-_ ]wave"
    r"|\b(?:architecture\s+(?:plan|design|change|review|proposal)|architectural\s+(?:change|plan|design)|design\s+plan|implementation\s+plan|refactor\s+plan|rfc|adr)\b",
    re.IGNORECASE,
)
_PERF_TOPIC_RE = re.compile(
    r"并发|波次|性能|瓶颈|调度|延迟|吞吐|\b(?:worktree|parallel|latency|throughput)\b",
    re.IGNORECASE,
)
_PERF_ACTION_RE = re.compile(
    r"优化|改造|改进|降低|减少|缩短|加速|修复|解决|拆分|切分|排查|治理"
    r"|\b(?:improve|optimi[sz]e|refactor|implement|fix|slow|bottleneck|speed\s*up)\b",
    re.IGNORECASE,
)
_SLOW_DIAG_RE = re.compile(r"为什么.{0,24}慢", re.IGNORECASE)
_SLOW_CONTEXT_RE = re.compile(r"session|会话|任务|审核|评审", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")


def _extract_workspace_candidate(payload: Mapping) -> Path | None:
    ws_list = payload.get("workspacePaths")
    if isinstance(ws_list, list) and ws_list and isinstance(ws_list[0], str) and ws_list[0].strip():
        return Path(ws_list[0].strip())
    cwd = payload.get("cwd")
    return Path(cwd.strip()) if isinstance(cwd, str) and cwd.strip() else None


def detect_onboarded_project_from_path(start_path: Path | None) -> tuple[Path, Path | None] | None:
    """Walk upward from ``start_path`` to locate an onboarded SynodX repository."""
    if start_path is None:
        return None
    try:
        resolved = start_path.resolve()
    except OSError:
        return None
    current = resolved if resolved.is_dir() else resolved.parent
    for candidate in (current, *current.parents):
        try:
            cfg = default_project_config_path(candidate)
        except Exception:
            cfg = None
        if cfg is not None and cfg.is_file():
            return candidate, cfg
        if (candidate / ".git").exists():
            break
    try:
        for row in list_registered_projects(primary_root=None):
            t_raw = row.get("target_root")
            if isinstance(t_raw, str) and t_raw.strip():
                t_root = Path(t_raw.strip()).resolve()
                if current == t_root or current.is_relative_to(t_root):
                    c_raw = row.get("config_path")
                    c_path = Path(c_raw) if isinstance(c_raw, str) and c_raw.strip() and Path(c_raw).is_file() else None
                    return t_root, c_path
    except Exception:
        return None
    return None


def _extract_prompt_text(payload: Mapping) -> str:
    raw = payload.get("prompt") or payload.get("lastUserInput") or payload.get("user_prompt") or ""
    return str(raw).strip() if isinstance(raw, str) else ""


def _strip_quoted_and_code_blocks(text: str) -> list[str]:
    out: list[str] = []
    fence_char, fence_len = "", 0
    for raw_ln in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        if fence_char:
            s = raw_ln.strip()
            if len(s) >= fence_len and set(s) == {fence_char} and len(raw_ln) - len(raw_ln.lstrip(" ")) <= 3:
                fence_char, fence_len = "", 0
            continue
        m = _FENCE_OPEN_RE.match(raw_ln)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence_char, fence_len = m.group(1)[0], len(m.group(1))
            continue
        stripped = raw_ln.strip()
        if stripped and not stripped.startswith(">"):
            out.append(stripped)
    return out


def _line_has_perf_cooccurrence(line: str) -> bool:
    topics = list(_PERF_TOPIC_RE.finditer(line))
    if topics:
        actions = list(_PERF_ACTION_RE.finditer(line))
        if any(
            (tm.end() <= am.start() and (am.start() - tm.end()) <= 40)
            or (am.end() <= tm.start() and (tm.start() - am.end()) <= 40)
            for tm in topics for am in actions
        ):
            return True
    return bool(_SLOW_DIAG_RE.search(line) and (topics or _SLOW_CONTEXT_RE.search(line)))


def _is_plan_discussion_signal(payload: Mapping) -> bool:
    perm = str(payload.get("permission_mode") or payload.get("permissionMode") or "").strip().lower()
    if perm == "plan" or execution_directive(payload, _extract_prompt_text(payload)) or payload.get("review_metadata"):
        return True
    text = _extract_prompt_text(payload)
    if not text or is_stop_review_or_cleanup_prompt(text):
        return False
    return any(_PLAN_INTENT_RE.search(ln) or _line_has_perf_cooccurrence(ln) for ln in _strip_quoted_and_code_blocks(text))


def _prompt_sha256(text: str) -> str:
    lines = [" ".join(ln.split()) for ln in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
    norm = "\n".join(lines).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest() if norm else ""


def _normalize_conv_state(raw: object) -> dict:
    if raw is True:
        return {"last_seen_prompt_sha256": "", "last_injected_prompt_sha256": "", "last_injected_ts": 0, "count": 1}
    if isinstance(raw, Mapping):
        return {
            "last_seen_prompt_sha256": str(raw.get("last_seen_prompt_sha256") or ""),
            "last_injected_prompt_sha256": str(raw.get("last_injected_prompt_sha256") or ""),
            "last_injected_ts": int(raw.get("last_injected_ts") or 0),
            "count": int(raw.get("count") or 0),
        }
    return {"last_seen_prompt_sha256": "", "last_injected_prompt_sha256": "", "last_injected_ts": 0, "count": 0}


def _evaluate_antigravity_turn_state(
    entry: dict, *, is_signal: bool, prompt_sha: str, inv_num: int, now_ts: int,
) -> tuple[bool, bool, dict]:
    """Return (should_inject, should_persist, updated_entry)."""
    prev_seen, prev_inj = entry["last_seen_prompt_sha256"], entry["last_injected_prompt_sha256"]
    prev_ts, count = entry["last_injected_ts"], entry["count"]
    if not is_signal:
        if prompt_sha and prompt_sha != prev_seen:
            return False, True, {**entry, "last_seen_prompt_sha256": prompt_sha}
        return False, False, entry
    if prompt_sha:
        if prompt_sha != prev_inj or prev_seen != prompt_sha:
            return True, True, {
                "last_seen_prompt_sha256": prompt_sha, "last_injected_prompt_sha256": prompt_sha,
                "last_injected_ts": now_ts, "count": count + 1,
            }
        if inv_num > 0 or (now_ts - prev_ts) < ANTIGRAVITY_SAME_PROMPT_DEBOUNCE_SEC:
            return False, False, entry
        return True, True, {**entry, "last_injected_ts": now_ts, "count": count + 1}
    if inv_num == 0 and (now_ts - prev_ts) >= ANTIGRAVITY_SAME_PROMPT_DEBOUNCE_SEC:
        return True, True, {**entry, "last_injected_ts": now_ts, "count": count + 1}
    return False, False, entry


def _antigravity_should_inject(payload: Mapping, *, is_signal: bool) -> bool:
    prompt_sha = _prompt_sha256(_extract_prompt_text(payload))
    raw_inv = payload.get("invocationNum", 0)
    inv_num = int(raw_inv) if isinstance(raw_inv, int) and not isinstance(raw_inv, bool) else 0
    art_raw, conv_id = payload.get("artifactDirectoryPath"), str(payload.get("conversationId") or "").strip()
    if not (isinstance(art_raw, str) and art_raw.strip() and conv_id):
        return is_signal and inv_num == 0
    art_dir = Path(art_raw.strip())
    state_file = art_dir / "scratch" / ".synodx_plan_hook_state.json"
    lock_file = state_file.with_name(state_file.name + ".lock")
    try:
        for raw_p in (art_dir, state_file, lock_file):
            reject_reparse_chain(raw_p)
            if is_reparse_point(raw_p):
                raise ValueError("reparse_point_rejected")
        with locked_file(state_file, lock_error_factory=TimeoutError, timeout_sec=ANTIGRAVITY_LOCK_TIMEOUT_SEC):
            reject_reparse_chain(state_file)
            if is_reparse_point(state_file):
                raise ValueError("reparse_point_rejected")
            existing = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
            if not isinstance(existing, dict):
                raise ValueError("corrupt_hook_state")
            entry = _normalize_conv_state(existing.get(conv_id))
            should_inject, should_persist, next_entry = _evaluate_antigravity_turn_state(
                entry, is_signal=is_signal, prompt_sha=prompt_sha, inv_num=inv_num, now_ts=int(time.time()),
            )
            if should_persist:
                atomic_write_compact_json(state_file, {**existing, conv_id: next_entry})
            return should_inject
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError, TimeoutError):
        return is_signal


def _extract_claude_tool_name(payload: Mapping) -> str:
    tc = payload.get("toolCall")
    return str(payload.get("tool_name") or payload.get("toolName") or (tc.get("name") if isinstance(tc, Mapping) else "") or "").strip()


def _is_claude_exit_plan_mode_call(host: str, payload: Mapping) -> bool:
    if host != "claude":
        return False
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    return event in ("PreToolUse", "PermissionRequest") and _extract_claude_tool_name(payload) == "ExitPlanMode"


def _claude_deny(event: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event or "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def _strip_frozen_stamp_body(frozen_text: str) -> str:
    lines = frozen_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    idx = 0
    while idx < len(lines) and (
        not lines[idx].strip()
        or lines[idx].startswith("effective_policy_digest:")
        or lines[idx].startswith("external_priors_sha256:")
    ):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def _verify_frozen_candidate(project_root: Path, pid: str, rec: Mapping, effective: Mapping) -> str | None:
    anchor = rec.get("anchor") if isinstance(rec.get("anchor"), Mapping) else {}
    exp_sha = str(anchor.get("plan_sha256") or "").strip().lower()
    frozen_file = resolve_project_runtime_dir(project_root) / "plan-reviews" / pid / "frozen-plan.md"
    reject_reparse_chain(frozen_file)
    if is_reparse_point(frozen_file) or not frozen_file.is_file():
        return None
    raw = frozen_file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != exp_sha:
        return None
    text = raw.decode("utf-8", errors="replace")
    exp_digest = compute_effective_governance_policy_digest(effective).lower()
    digests = [
        ln.split(":", 1)[1].strip().lower()
        for ln in text.splitlines()[:8]
        if ln.strip().lower().startswith("effective_policy_digest:")
    ]
    if len(digests) != 1 or digests[0] != exp_digest:
        return None
    from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
    from synodx.orchestration.plan_review.plan_review_scope_binding import verify_plan_record_live_scope_policy
    if verify_plan_record_live_scope_policy(
        rec, effective, project_root=project_root, core_gate_files=CORE_GATE_FILES,
    ) is not None:
        return None
    return _strip_frozen_stamp_body(text)


def _has_current_approved_plan_in_ledger(project_root: Path, payload: Mapping, effective: Mapping) -> bool:
    ledger_file = default_plan_review_ledger_path(project_root)
    reject_reparse_chain(ledger_file)
    if is_reparse_point(ledger_file) or not ledger_file.is_file():
        return False
    live_head = _git_text(project_root, ["rev-parse", "HEAD"]).strip().lower()
    if not _HEX40_RE.fullmatch(live_head) or live_head == "0" * 40:
        return False
    ledger = load_plan_review_ledger(ledger_file)
    plans = ledger.get("plans") if isinstance(ledger, Mapping) else None
    if not isinstance(plans, Mapping) or not plans:
        return False
    tool_in = payload.get("tool_input") if isinstance(payload.get("tool_input"), Mapping) else {}
    target_pid = str(tool_in.get("plan_id") or "").strip()
    raw_plan = tool_in.get("plan") or tool_in.get("plan_markdown")
    norm_plan = str(raw_plan).replace("\r\n", "\n").replace("\r", "\n").strip() if isinstance(raw_plan, str) else ""
    if not target_pid and not norm_plan:
        return False
    candidates = [(target_pid, plans.get(target_pid))] if target_pid else list(plans.items())
    for pid, rec in candidates:
        if not isinstance(pid, str) or not isinstance(rec, Mapping) or rec.get("superseded_by") is not None:
            continue
        anchor = rec.get("anchor") if isinstance(rec.get("anchor"), Mapping) else {}
        if anchor.get("base_commit") != live_head or rec.get("state") != "approved" or not rec.get("approval_receipt_digest"):
            continue
        frozen_body = _verify_frozen_candidate(project_root, pid, rec, effective)
        if frozen_body is None:
            continue
        if norm_plan and frozen_body != norm_plan:
            continue
        return True
    return False


def _handle_antigravity_hook(event: str, payload: Mapping, directive: str) -> dict:
    if event == "SessionStart":
        return {"injectSteps": [{"systemMessage": {"systemMessage": directive}}]}
    if event == "PreInvocation" and _antigravity_should_inject(payload, is_signal=_is_plan_discussion_signal(payload)):
        return {"injectSteps": [{"systemMessage": {"systemMessage": directive}}], "terminationBehavior": ""}
    return {}


def _handle_codex_hook(event: str, payload: Mapping, directive: str) -> dict:
    if event == "SessionStart" or (event == "UserPromptSubmit" and _is_plan_discussion_signal(payload)):
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": directive}}
    return {}


def _handle_claude_hook(
    event: str, payload: Mapping, directive: str, project_id: str, project_root: Path, policy: Mapping, effective: Mapping,
) -> dict:
    if event == "SessionStart" or (event == "UserPromptSubmit" and _is_plan_discussion_signal(payload)):
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": directive}}
    if event in ("PreToolUse", "PermissionRequest"):
        if _extract_claude_tool_name(payload) == "ExitPlanMode" and policy.get("trigger_for_architecture_discussion"):
            try:
                approved_now = _has_current_approved_plan_in_ledger(project_root, payload, effective)
            except Exception:
                approved_now = False
            if not approved_now:
                reason = (
                    f"SynodX dual-review gate for onboarded project '{project_id}' (`s1_review_mode={policy.get('s1_review_mode', 'legacy')}`). Before exiting Plan Mode, "
                    f"ground architecture decisions against latest community + OpenAI/Google/Anthropic/DeepSeek docs "
                    f"and call `coop_review_plan` (`project_root=\"{project_root}\"`, `cross_review_mode=\"always\"`) "
                    f"to complete Round 1 Blind Review + Round 2 Cross-Review on the current HEAD candidate."
                )
                return _claude_deny(event, reason)
    return {}


def evaluate_desktop_plan_hook(host: str, payload: Mapping) -> dict:
    """Evaluate one Desktop lifecycle hook event in <30ms with zero external calls."""
    clean_host = str(host or "").strip().lower()
    if clean_host not in SUPPORTED_DESKTOP_HOOK_HOSTS or not isinstance(payload, Mapping):
        return {}
    detected = detect_onboarded_project_from_path(_extract_workspace_candidate(payload))
    if detected is None:
        return {}
    project_root, cfg_path = detected
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    try:
        eff = load_effective_config(project_root, project_config_path=cfg_path)["effective"]
        policy = resolve_project_plan_review_policy(project_root, eff, project_config_path=cfg_path)
    except Exception:
        if _is_claude_exit_plan_mode_call(clean_host, payload):
            return _claude_deny(event, f"SynodX policy unreadable for onboarded project at '{project_root}'; failing closed on ExitPlanMode.")
        return {}
    notice = ""
    if event == "SessionStart":
        try:
            notice = build_session_start_long_horizon_notice(project_root, eff)
        except Exception:
            notice = ""
    if not policy.get("trigger_for_architecture_discussion"):
        return emit_session_start_only(clean_host, notice) if event == "SessionStart" else {}
    project_id = str(eff.get("project_id") or project_root.name)
    exec_text = execution_directive(payload, _extract_prompt_text(payload))
    directive = (exec_text + _APPROVED_ROLLING_HINT) if exec_text else build_plan_dual_review_directive(
        project_id, project_root, policy, long_horizon_notice=notice if event == "SessionStart" else "",
    )
    if clean_host == "antigravity":
        return _handle_antigravity_hook(event, payload, directive)
    if clean_host == "codex":
        return _handle_codex_hook(event, payload, directive)
    return _handle_claude_hook(event, payload, directive, project_id, project_root, policy, eff)


def run_desktop_plan_hook_from_io(host: str, *, payload_json: str | None = None, stdin_stream=None) -> dict:
    """Fail-open IO wrapper for host lifecycle hook subprocess execution (UTF-8 safe on Windows)."""
    try:
        if isinstance(payload_json, str) and payload_json.strip():
            raw = payload_json
        else:
            stream = sys.stdin if stdin_stream is None else stdin_stream
            if hasattr(stream, "isatty") and stream.isatty():
                raw = "{}"
            elif hasattr(stream, "buffer"):
                raw = stream.buffer.read().decode("utf-8-sig", errors="replace")
            else:
                raw = stream.read()
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        if not isinstance(parsed, Mapping):
            return {}
        return evaluate_desktop_plan_hook(host, parsed)
    except Exception:
        return {}
