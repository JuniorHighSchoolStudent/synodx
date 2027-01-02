"""Layer 1: Workspace path matcher and SynodX tool/CLI invocation classifier for dry-run analytics.

Provides fast cached canonical repository matching and zero-false-positive
classification of MCP tool calls, shell CLI subcommands, and Codex JS ``exec``
invocations without counting source-file edits or text searches.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.adapters.import_source_adapter import resolve_canonical_repo_identity

HISTORICAL_SESSION_SOURCES = ("codex", "antigravity", "claude-code")
REVIEW_INVOCATION_KINDS = frozenset({"plan_review", "working_tree_review", "audit_wave"})
_SHELL_TOOL_NAMES = frozenset({
    "run_command", "exec_command", "shell_command", "shell", "local_shell", "bash", "exec",
})
_PATH_ARG_KEYS = ("Path", "DirectoryPath", "SearchPath", "TargetFile", "project_root", "workspace", "cwd")
_JS_MCP_CALL_RE = re.compile(
    r"tools(?:\.[a-z0-9_]*|\[\s*[\"'][a-z0-9_]*)?(coop_[a-z0-9_]+)(?:[\"']\s*\])?\s*\(",
    re.IGNORECASE,
)
_SYNODX_SUBCMD_RE = re.compile(
    r"(?:-m\s+synodx(?:\.interfaces\.remote\.mcp_plan_review_tools)?|(?:^|[;&|\s\"'\\/`])synodx(?:\.exe)?)"
    r"\s+(--execute-approved|[a-z][a-z0-9_-]*)(?:\s+([^\r\n;|&`]*))?",
    re.IGNORECASE,
)


def unwrap_json_str(val: object) -> str:
    """Unquote a JSON-encoded string scalar if wrapped in literal double quotes."""
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed.strip()
        except ValueError:
            return s.strip('"')
    return s


def norm_path_key(raw: str | Path | None, norm_cache: dict[str, str] | None = None) -> str:
    """Normalize a path string into a case-folded comparison key with optional memoization."""
    text = unwrap_json_str(raw) if isinstance(raw, str) else (str(raw).strip() if raw is not None else "")
    text = text.strip('"').strip("'")
    if not text:
        return ""
    if norm_cache is not None and text in norm_cache:
        return norm_cache[text]
    fast = os.path.normcase(os.path.normpath(os.path.expanduser(text))).rstrip("\\/")
    if norm_cache is not None:
        norm_cache[text] = fast
    return fast


def _has_linked_worktree_gitfile(norm_path: str) -> bool:
    try:
        cur = Path(norm_path)
        if not cur.exists():
            return False
        for cand in (cur, *cur.parents):
            dot_git = cand / ".git"
            if dot_git.is_file():
                return True
            if dot_git.is_dir():
                return False
    except OSError:
        return False
    return False


def build_target_project_keys(
    project_root: Path | str, id_cache: dict[str, set[str]], norm_cache: dict[str, str],
) -> set[str]:
    """Resolve canonical identity keys for ``project_root`` once per dry-run scan."""
    norm = norm_path_key(project_root, norm_cache)
    keys = {norm}
    try:
        resolved = os.path.normcase(str(Path(project_root).expanduser().resolve(strict=False))).rstrip("\\/")
        if resolved:
            keys.add(resolved)
    except (OSError, RuntimeError, ValueError):
        pass
    ident = resolve_canonical_repo_identity(norm or str(project_root))
    for field in ("canonical_root", "git_common_dir", "worktree_root"):
        val = norm_path_key(ident.get(field), norm_cache)
        if val:
            keys.add(val)
    id_cache[norm] = set(keys)
    return keys


def matches_target_project(
    candidate_raw: str | Path | None,
    target_keys: set[str],
    id_cache: dict[str, set[str]],
    norm_cache: dict[str, str] | None = None,
) -> bool:
    """Return True if ``candidate_raw`` belongs to the target repository or any of its worktrees."""
    norm = norm_path_key(candidate_raw, norm_cache)
    if not norm:
        return False
    if norm in target_keys or any(
        norm.startswith(tk + os.sep) or norm.startswith(tk + "\\") for tk in target_keys if tk
    ):
        return True
    if norm not in id_cache:
        keys = {norm}
        if _has_linked_worktree_gitfile(norm):
            ident = resolve_canonical_repo_identity(norm)
            for field in ("canonical_root", "git_common_dir", "worktree_root"):
                val = norm_path_key(ident.get(field), norm_cache)
                if val:
                    keys.add(val)
        id_cache[norm] = keys
    cand_keys = id_cache[norm]
    if cand_keys & target_keys:
        return True
    return any(
        ck.startswith(tk + os.sep) or ck.startswith(tk + "\\")
        for ck in cand_keys for tk in target_keys if tk
    )


def parse_args_mapping(raw_args: object) -> Mapping | None:
    """Parse tool arguments if supplied as a dict or JSON object string."""
    if isinstance(raw_args, Mapping):
        return raw_args
    if isinstance(raw_args, str) and raw_args.lstrip().startswith("{"):
        try:
            parsed = json.loads(raw_args)
            return parsed if isinstance(parsed, Mapping) else None
        except ValueError:
            return None
    return None


def agy_tool_matches_project(
    raw_args: object,
    target_keys: set[str],
    id_cache: dict[str, set[str]],
    norm_cache: dict[str, str],
) -> bool:
    """Check whether an Antigravity tool call references a path inside ``target_keys``."""
    args_map = parse_args_mapping(raw_args)
    if args_map is None:
        return False
    for key in _PATH_ARG_KEYS:
        val = args_map.get(key)
        if isinstance(val, str) and matches_target_project(val, target_keys, id_cache, norm_cache):
            return True
    inner = parse_args_mapping(unwrap_json_str(args_map.get("Arguments"))) if "Arguments" in args_map else None
    if inner is None:
        return False
    return any(
        isinstance(inner.get(k), str) and matches_target_project(inner.get(k), target_keys, id_cache, norm_cache)
        for k in ("project_root", "workspace")
    )


def prompt_digest12(text: str) -> str:
    """Compute a 12-hex SHA-256 fingerprint of normalized prompt whitespace without storing raw text."""
    norm = "\n".join(
        " ".join(ln.split()) for ln in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    ).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12] if norm else ""


def _classify_mcp_name(mcp_tool: str) -> str | None:
    if "coop_review_plan" in mcp_tool:
        return "plan_review"
    if "coop_review_working_tree" in mcp_tool:
        return "working_tree_review"
    if "coop_lookback_audit" in mcp_tool:
        return "audit_wave"
    if "coop_dispatch_wave" in mcp_tool:
        return "wave_dispatch"
    if any(k in mcp_tool for k in (
        "coop_verify_changed", "coop_docs_audit", "coop_self_host_status", "coop_status_snapshot",
    )):
        return "verify_or_status"
    return None


def classify_synodx_invocation(tool_name: object, raw_args: object) -> str | None:
    """Classify an MCP tool call or shell/JS CLI execution into a canonical SynodX dry-run category."""
    name = unwrap_json_str(tool_name).lower() if isinstance(tool_name, str) else str(tool_name or "").strip().lower()
    if not name:
        return None
    args_map = parse_args_mapping(raw_args)
    mcp_tool = ""
    if name == "call_mcp_tool" and args_map is not None:
        mcp_tool = unwrap_json_str(args_map.get("ToolName") or args_map.get("tool_name") or "").lower()
    elif "coop_" in name:
        mcp_tool = name
    if mcp_tool:
        return _classify_mcp_name(mcp_tool)

    base_name = name.rsplit(":", 1)[-1].rsplit("__", 1)[-1]
    if base_name not in _SHELL_TOOL_NAMES:
        return None
    cmd_text = ""
    if args_map is not None:
        for key in ("CommandLine", "command", "cmd"):
            val = args_map.get(key)
            if isinstance(val, str) and val.strip():
                cmd_text = unwrap_json_str(val)
                break
            if isinstance(val, (list, tuple)):
                cmd_text = " ".join(str(x) for x in val if x is not None)
                break
    elif isinstance(raw_args, str):
        cmd_text = raw_args
    js_mcp = _JS_MCP_CALL_RE.search(cmd_text)
    if js_mcp:
        mapped = _classify_mcp_name(js_mcp.group(1).lower())
        if mapped:
            return mapped
    match = _SYNODX_SUBCMD_RE.search(cmd_text)
    if not match:
        return None
    subcmd, rest = match.group(1).lower(), (match.group(2) or "").lower()
    if "--help" in rest or f" {rest} ".find(" -h ") >= 0:
        return None
    if subcmd == "plan-review":
        return "plan_review"
    if subcmd in ("audit-wave", "lookback"):
        return "audit_wave"
    if subcmd == "--execute-approved":
        return "wave_dispatch"
    if subcmd == "dispatch":
        return "working_tree_review" if ("--working-tree-audit" in rest or "--audit-exec-seat" in rest) else "wave_dispatch"
    if subcmd in ("verify", "project-status") or (subcmd == "docs" and "audit" in rest):
        return "verify_or_status"
    return None
