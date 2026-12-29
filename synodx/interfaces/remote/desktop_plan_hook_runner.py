"""Layer 6: Deterministic lifecycle hook processor across Antigravity, Codex, and Claude Code plan modes."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path,
)
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.orchestration.sessions.desktop_session_registration import (
    resolve_project_plan_review_policy,
)
from synodx.policy.config.layered_config_manager import (
    compute_effective_governance_policy_digest,
    default_project_config_path,
    load_effective_config,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

SUPPORTED_DESKTOP_HOOK_HOSTS = ("antigravity", "codex", "claude")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PLAN_INTENT_RE = re.compile(
    r"(?:^|\s)(?:/plan|/grill-me|/brainstorm|/write-plan|@plan)\b"
    r"|方案|架构|设计|规划|重构|双审|拆包"
    r"|\b(?:architecture|architectural|design\s+plan|implementation\s+plan|refactor\s+plan|rfc|adr|multi-file)\b",
    re.IGNORECASE,
)


def _extract_workspace_candidate(payload: Mapping) -> Path | None:
    ws_list = payload.get("workspacePaths")
    if isinstance(ws_list, list) and ws_list:
        first = ws_list[0]
        if isinstance(first, str) and first.strip():
            return Path(first.strip())
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd.strip())
    return None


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


def _build_plan_dual_review_directive(project_id: str, project_root: Path, policy: Mapping) -> str:
    sources = ", ".join(policy.get("required_prior_sources") or ())
    req_flag = str(bool(policy.get("require_plan_review", True))).lower()
    mode_val = str(policy.get("plan_cross_review_mode") or "always")
    return (
        f"[SynodX Onboarded Project Active: `{project_id}` ({project_root})]\n"
        f"- Dual-Review Policy: `require_plan_review={req_flag}`, `plan_cross_review_mode={mode_val}` (2 full rounds: Blind R1 + Cross-Review R2).\n"
        f"- Mandatory Architecture Discussion & Frontend Plan Mode Rules:\n"
        f"  1. **External Prior Grounding**: For any multi-file or architectural plan discussion, you MUST reference latest community practices plus official OpenAI, Google, Anthropic, and DeepSeek technical documentation ({sources}), and record the prior comparison in the plan draft.\n"
        f"  2. **2-Round Cross-Family Dual Review**: Before finalizing a plan for user implementation approval, exiting Plan Mode (pass matching `plan` markdown or `plan_id` to `ExitPlanMode`), or offering a `wp_delegation` coding handshake, you MUST invoke the `synodx` MCP tool `coop_review_plan` (`project_root=\"{project_root}\"`, `author_family=\"<your_model_family>\"`, `cross_review_mode=\"{mode_val}\"`) so disjoint heterogeneous flagship models execute Round 1 Blind Review + Round 2 Cross-Review and issue `plan-approval-receipt/1`.\n"
        f"  3. **Handshake Gate**: Pass `plan_approval_receipt_path` when calling `coop_handshake_offer(kind=\"wp_delegation\")`."
    )


def _is_plan_discussion_signal(payload: Mapping) -> bool:
    perm = str(payload.get("permission_mode") or payload.get("permissionMode") or "").strip().lower()
    if perm == "plan":
        return True
    text = str(
        payload.get("prompt")
        or payload.get("lastUserInput")
        or payload.get("user_prompt")
        or ""
    ).strip()
    return bool(text and _PLAN_INTENT_RE.search(text))


def _antigravity_debounced(payload: Mapping) -> bool:
    art_dir = payload.get("artifactDirectoryPath")
    conv_id = str(payload.get("conversationId") or "").strip()
    if not (isinstance(art_dir, str) and art_dir.strip() and conv_id):
        return False
    state_file = Path(art_dir.strip()) / "scratch" / ".synodx_plan_hook_state.json"
    try:
        existing = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        existing = {}
    if isinstance(existing, dict) and existing.get(conv_id) is True:
        return True
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        updated = dict(existing) if isinstance(existing, dict) else {}
        updated[conv_id] = True
        state_file.write_text(json.dumps(updated), encoding="utf-8")
    except OSError:
        pass
    return False


def _is_claude_exit_plan_mode_call(host: str, payload: Mapping) -> bool:
    if host != "claude":
        return False
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    if event not in ("PreToolUse", "PermissionRequest"):
        return False
    tool_name = str(
        payload.get("tool_name")
        or payload.get("toolName")
        or ((payload.get("toolCall") or {}).get("name") if isinstance(payload.get("toolCall"), Mapping) else "")
        or ""
    ).strip()
    return tool_name == "ExitPlanMode"


def _claude_deny(event: str, reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": event or "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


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
    if str(effective.get("plan_cross_review_mode") or "") == "always":
        req_seats = set(rec.get("required_seats") or ())
        r2_seats = {str(s.get("seat") or "") for s in (rec.get("r2_submissions") or ()) if isinstance(s, Mapping)}
        if not req_seats or not req_seats.issubset(r2_seats):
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
    if event == "PreInvocation":
        inv_num = payload.get("invocationNum", 0)
        if inv_num == 0 and _is_plan_discussion_signal(payload) and not _antigravity_debounced(payload):
            return {
                "injectSteps": [{"systemMessage": {"systemMessage": directive}}],
                "terminationBehavior": "",
            }
    return {}


def _handle_codex_hook(event: str, payload: Mapping, directive: str) -> dict:
    if event == "SessionStart" or (event == "UserPromptSubmit" and _is_plan_discussion_signal(payload)):
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": directive,
            }
        }
    return {}


def _handle_claude_hook(
    event: str, payload: Mapping, directive: str, project_id: str, project_root: Path, policy: Mapping, effective: Mapping,
) -> dict:
    if event == "SessionStart" or (event == "UserPromptSubmit" and _is_plan_discussion_signal(payload)):
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": directive,
            }
        }
    if event in ("PreToolUse", "PermissionRequest"):
        tool_name = str(
            payload.get("tool_name")
            or payload.get("toolName")
            or ((payload.get("toolCall") or {}).get("name") if isinstance(payload.get("toolCall"), Mapping) else "")
            or ""
        ).strip()
        if tool_name == "ExitPlanMode" and policy.get("trigger_for_architecture_discussion"):
            try:
                approved_now = _has_current_approved_plan_in_ledger(project_root, payload, effective)
            except Exception:
                approved_now = False
            if not approved_now:
                reason = (
                    f"SynodX dual-review gate for onboarded project '{project_id}': before exiting Plan Mode, "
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
    if not policy.get("trigger_for_architecture_discussion"):
        return {}
    project_id = str(eff.get("project_id") or project_root.name)
    directive = _build_plan_dual_review_directive(project_id, project_root, policy)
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
