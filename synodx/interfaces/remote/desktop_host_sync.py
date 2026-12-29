"""Layer 6: Non-destructive multi-Desktop host synchronizer (Antigravity, Codex, Claude Code)."""

from __future__ import annotations

import json
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

from synodx.interfaces.remote.desktop_plan_hook_runner import SUPPORTED_DESKTOP_HOOK_HOSTS
from synodx.runtime.io_primitives import atomic_write_bytes
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
from synodx.storage.ledgers.store_locked_json import atomic_write_json

MANAGED_BLOCK_START = "<!-- SYNODX-MANAGED-START -->"
MANAGED_BLOCK_END = "<!-- SYNODX-MANAGED-END -->"
_HOOK_MARKER = "-m synodx session desktop-hook --host "


def _guard_host_path(path: Path) -> None:
    try:
        reject_reparse_chain(path)
    except ValueError as exc:
        raise ValueError(f"reparse_host_config_forbidden:{path}") from exc
    if is_reparse_point(path):
        raise ValueError(f"reparse_host_config_forbidden:{path}")


def _atomic_write_host_text(target: Path, content: str) -> None:
    _guard_host_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, content.encode("utf-8"), prefix=f".{target.name}.")


def _atomic_write_host_json(target: Path, payload: dict) -> None:
    _guard_host_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, payload)


def _load_existing_json_strict(path: Path) -> dict:
    _guard_host_path(path)
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"corrupt_host_config:{path}")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"corrupt_host_config:{path}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"corrupt_host_config:{path}")
    return dict(loaded)


def _upsert_codex_mcp_toml(config_toml: Path, python_exe: str, *, dry_run: bool) -> bool:
    _guard_host_path(config_toml)
    existing = ""
    if config_toml.exists():
        if not config_toml.is_file():
            raise ValueError(f"corrupt_host_config:{config_toml}")
        try:
            existing = config_toml.read_text(encoding="utf-8-sig")
            parsed = tomllib.loads(existing)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"corrupt_host_config:{config_toml}") from exc
    else:
        parsed = {}
    mcp_tbl = parsed.get("mcp_servers")
    if mcp_tbl is not None and not isinstance(mcp_tbl, dict):
        raise ValueError(f"corrupt_host_config:{config_toml}")
    if isinstance((mcp_tbl or {}).get("synodx"), dict):
        return True
    escaped_exe = python_exe.replace("'", "''")
    section = f"\n[mcp_servers.synodx]\ncommand = '{escaped_exe}'\nargs = ['-m', 'synodx', 'mcp']\n"
    candidate = (existing.rstrip() + "\n" + section).lstrip()
    try:
        tomllib.loads(candidate)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"corrupt_host_config:{config_toml}") from exc
    if not dry_run:
        _atomic_write_host_text(config_toml, candidate)
    return True


def build_managed_host_rule_markdown(python_exe: str) -> str:
    """Build universal global rule block for Antigravity, Codex, and Claude Code."""
    return (
        f"{MANAGED_BLOCK_START}\n"
        f"# SynodX Unified Collaboration & Dual-Review Baseline\n\n"
        f"This workstation uses **SynodX** (`{python_exe} -m synodx` and the `synodx` 19-tool MCP server) as the unified multi-agent collaboration, multi-mode Desktop handshake (`discuss` / `plan` / `code` / `review` / `ui_verify`), heterogeneous model-pool router, ephemeral-worktree dispatcher, and 2-round cross-family review engine:\n\n"
        f"1. **Automatic Onboarded-Project Detection & Default Architecture Dual-Review**:\n"
        f"   - Whenever working in ANY repository that has `<workspace>/.git/synodx/project-config.json` (or is registered in `~/.synodx/onboarded-projects.json`), discussing or planning multi-file changes, module boundaries, or architecture (including inside Desktop frontend Plan modes: Antigravity `/plan` & `/grill-me`, Codex `@Plan` / ChatGPT discuss mode, Claude Code `Plan Mode` / `/brainstorm` / `/write-plan`) **automatically triggers SynodX dual-review by default**.\n"
        f"2. **Mandatory External Prior Grounding (No Closed-Door Design)**:\n"
        f"   - Architectural discussions and plan drafts MUST reference **latest community practices + official OpenAI + Google + Anthropic + DeepSeek technical documentation** and include an explicit prior-alignment summary (`external_priors`).\n"
        f"3. **Default Full 2-Round Cross-Family Plan Review (`R1 Blind + R2 Cross-Review`)**:\n"
        f"   - Before presenting a final plan for implementation approval, exiting Plan Mode, or offering a `wp_delegation` coding handshake, call `coop_review_plan` (`project_root=\"<workspace>\"`, `author_family=\"<your_family>\"`, `cross_review_mode=\"always\"`) or `{python_exe} -m synodx plan-review run --project \"<workspace>\" ...` to run **Round 1 Blind Review + Round 2 Cross-Review** across disjoint flagship model families and obtain `plan-approval-receipt/1`.\n"
        f"4. **Domain Authority Preservation**:\n"
        f"   - Always pass `--project \"<workspace>\"` / `\"project_root\": \"<workspace>\"` explicitly, and never let SynodX override a repository's own domain SSOT, safety invariants, or mandatory verification gates in `AGENTS.md` / `CLAUDE.md`.\n"
        f"{MANAGED_BLOCK_END}"
    )


def build_managed_synodx_skill_markdown(python_exe: str) -> str:
    """Build universal `synodx` SKILL.md synchronized across all Desktop hosts."""
    return (
        "---\n"
        "name: synodx\n"
        "description: Unified multi-agent collaboration, multi-mode Desktop MCP handshakes (Antigravity / Codex ChatGPT & @Plan & Code modes / Claude Code Plan Mode), 2-round (R1 Blind + R2 Cross-Review) cross-family architecture plan dual-review with community/OpenAI/Google/Anthropic/DeepSeek prior grounding, ephemeral worktree dispatch, and working-tree quorum review via SynodX (19 MCP tools + CLI).\n"
        "---\n\n"
        "# SynodX 跨工作区、跨 Desktop 与跨交互模式协同规程 (`synodx`)\n\n"
        f"统一采用 **SynodX**（`{python_exe} -m synodx` 及 `synodx` 19 工具 MCP 服务）协调 Antigravity、Codex、Claude Code 的方案讨论、前端 Plan 模式双审、脏工作区隔离派发与代码跨家族审监。运行态零侵入存放于 `<repo>/.git/synodx/`。\n\n"
        "## 1. 已导入项目讨论方案的默认异族两轮双审铁律（所有前端 Plan 模式必跑）\n\n"
        "只要当前工作区存在 `<repo>/.git/synodx/project-config.json`（已导入 SynodX 的项目），无论在普通对话还是各 Desktop 前端 Plan 功能（Antigravity `/plan` / `/grill-me`、Codex `@Plan` / ChatGPT 模式、Claude Code `Plan Mode` / `/brainstorm` / `/write-plan`）中讨论多文件或架构方案，**默认必须执行以下两步后方可定稿或进入编码**：\n\n"
        "1. **五大外部最新技术先验对标（拒绝闭门造车）**：\n"
        "   - 方案讨论必须参考并显式对照 **社区最新工程实践 (`community`) + OpenAI (`openai`) + Google (`google`) + Anthropic (`anthropic`) + DeepSeek (`deepseek`) 最新官方技术文档**（纯局部无关项显式注明 `N/A` 与理由）。\n"
        "2. **默认跑满 R1 独立盲审 + R2 交叉互评两轮异族双审（`coop_review_plan`）**：\n"
        "   - 在向用户请求实施确认（如 `@Plan` `Implement this plan?` 或 `ExitPlanMode`）或发编码握手单前，调用 MCP 工具 `coop_review_plan`：\n"
        "     ```json\n"
        "     {\n"
        "       \"project_root\": \"<workspace_root>\",\n"
        "       \"author_family\": \"<google-gemini | openai-gpt | anthropic-claude | deepseek>\",\n"
        "       \"plan_markdown\": \"<含五大外部先验对照的完整方案正文>\",\n"
        "       \"cross_review_mode\": \"always\"\n"
        "     }\n"
        "     ```\n"
        f"   - 若宿主常驻 MCP 尚未重载新工具，直接运行零差异 CLI：`{python_exe} -m synodx plan-review run --project \"<workspace_root>\" --author-family <family> --plan-file <plan.md> --cross-review-mode always`。\n"
        "   - 系统自动排除起草者家族，分配至少 2 席互不相交异族 `tier_s1` 旗舰模型跑完 **R1 盲审 → 密封解封 → R2 交叉质询收敛** 并签发 `plan-approval-receipt/1`。\n\n"
        "## 2. 跨 Desktop 模式登记与显式握手（`coop_session_*` / `coop_handshake_*`）\n\n"
        "- **登记窗口模式（`coop_session_register`）**：支持 `interaction_mode` 为 `discuss`、`plan`、`code`、`ui_verify`、`review`；返回值中的 `plan_review_policy` 实时声明当前项目的双审与先验要求。\n"
        "- **跨模式发单硬门禁（`coop_handshake_offer`）**：开启 `require_plan_review` 的项目发起 `kind: \"wp_delegation\"` 时，**必须传入 `plan_approval_receipt_path`**，否则服务端 fail-closed 拒 `blocked_by_plan_review`。\n"
        "- **长程桌面会话防腐接力（`coop_session_preflight` + `coop_session_rotate`）**：触及寿命上限收到 `desktop_session_rotation_required` 时，先执行四维防冲突预检并以未归档空闲态串行拉起干净续接窗口；跨会话等待统一用零 Token `coop_handshake_wait`。\n\n"
        "## 3. 五步标准端到端交付闭环\n\n"
        "1. **源池自检**：`coop_self_host_status`（`{\"project_root\": \"<workspace_root>\", \"sync\": true}`）。\n"
        "2. **架构先验与两轮方案双审**：`coop_review_plan`（默认 `cross_review_mode: \"always\"`，跑满 R1+R2）。\n"
        f"3. **隔离工作树委派（可选）**：`{python_exe} -m synodx dispatch --project \"<workspace_root>\" --ephemeral-worktree ...`。\n"
        "4. **未提交代码改动异族审监**：`coop_review_working_tree`（传 `project_root`、`author_family`、`write_set`、`task_markdown`）。\n"
        "5. **验证门禁与原子收口**：运行 `coop_verify_changed` 与原项目测试门禁后原子提交收口。\n"
    )


def _upsert_managed_markdown(target: Path, managed_block: str, *, dry_run: bool, replace_whole: bool = False) -> str:
    _guard_host_path(target)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    if replace_whole or not existing.strip():
        updated = managed_block.strip() + "\n"
    elif MANAGED_BLOCK_START in existing and MANAGED_BLOCK_END in existing:
        start = existing.index(MANAGED_BLOCK_START)
        end = existing.index(MANAGED_BLOCK_END) + len(MANAGED_BLOCK_END)
        updated = (existing[:start].rstrip() + "\n\n" + managed_block.strip() + "\n" + existing[end:].lstrip()).strip() + "\n"
    else:
        updated = existing.rstrip() + "\n\n" + managed_block.strip() + "\n"
    status = "unchanged" if existing == updated else ("would_update" if dry_run else "updated")
    if not dry_run and existing != updated:
        _atomic_write_host_text(target, updated)
    return status


def _hook_cmd(python_exe: str, host: str) -> str:
    return f'"{python_exe}" -X utf8 -m synodx session desktop-hook --host {host}'


def _merge_hook_group(groups: list, matcher: str | None, cmd: str, *, timeout_val: int) -> list:
    cleaned: list[dict] = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        hooks = [
            h for h in (grp.get("hooks") or ())
            if isinstance(h, dict) and _HOOK_MARKER not in str(h.get("command") or "")
        ]
        if hooks:
            cleaned.append({**grp, "hooks": hooks})
    handler = {"type": "command", "command": cmd, "timeout": timeout_val}
    entry = {"hooks": [handler]} if matcher is None else {"matcher": matcher, "hooks": [handler]}
    cleaned.append(entry)
    return cleaned


def _sync_antigravity(home: Path, python_exe: str, rule_md: str, skill_md: str, *, dry_run: bool) -> dict:
    plugin_dir = home / ".gemini" / "config" / "plugins" / "synodx"
    cmd = _hook_cmd(python_exe, "antigravity")
    hooks_doc = _load_existing_json_strict(plugin_dir / "hooks.json")
    hooks_doc["synodx-plan-dual-review"] = {
        "enabled": True,
        "SessionStart": [{"type": "command", "command": cmd, "timeout": 10}],
        "PreInvocation": [{"type": "command", "command": cmd, "timeout": 10}],
    }
    mcp_doc = _load_existing_json_strict(plugin_dir / "mcp_config.json")
    mcp_servers = dict(mcp_doc.get("mcpServers") or {}) if isinstance(mcp_doc.get("mcpServers"), dict) else {}
    prev_agy = mcp_servers.get("synodx") if isinstance(mcp_servers.get("synodx"), dict) else {}
    mcp_servers["synodx"] = {**prev_agy, "command": python_exe, "args": ["-m", "synodx", "mcp"]}
    mcp_doc["mcpServers"] = mcp_servers
    plugin_manifest = plugin_dir / "plugin.json"
    _guard_host_path(plugin_manifest)
    if not dry_run:
        if not plugin_manifest.is_file():
            _atomic_write_host_json(plugin_manifest, {"name": "synodx", "displayName": "SynodX Multi-Agent Collaboration", "version": "0.1.0"})
        _atomic_write_host_json(plugin_dir / "hooks.json", hooks_doc)
        _atomic_write_host_json(plugin_dir / "mcp_config.json", mcp_doc)
    r_stat = _upsert_managed_markdown(plugin_dir / "rules" / "AGENTS.md", rule_md, dry_run=dry_run, replace_whole=True)
    s_stat = _upsert_managed_markdown(plugin_dir / "skills" / "synodx" / "SKILL.md", skill_md, dry_run=dry_run, replace_whole=True)
    return {"host": "antigravity", "plugin_dir": str(plugin_dir), "rule": r_stat, "skill": s_stat, "hooks": "would_update" if dry_run else "updated"}


def _sync_codex(home: Path, python_exe: str, rule_md: str, skill_md: str, *, dry_run: bool) -> dict:
    codex_dir = home / ".codex"
    hooks_path = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"
    hooks_root = _load_existing_json_strict(hooks_path)
    if "hooks" in hooks_root and not isinstance(hooks_root["hooks"], dict):
        raise ValueError(f"corrupt_host_config:{hooks_path}")
    mcp_ok = _upsert_codex_mcp_toml(config_toml, python_exe, dry_run=dry_run)
    events = dict(hooks_root.get("hooks") or {})
    cmd = _hook_cmd(python_exe, "codex")
    events["SessionStart"] = _merge_hook_group(list(events.get("SessionStart") or ()), "startup|resume", cmd, timeout_val=10)
    events["UserPromptSubmit"] = _merge_hook_group(list(events.get("UserPromptSubmit") or ()), None, cmd, timeout_val=10)
    hooks_root["hooks"] = events
    if not dry_run:
        _atomic_write_host_json(hooks_path, hooks_root)
    r_stat = _upsert_managed_markdown(codex_dir / "AGENTS.md", rule_md, dry_run=dry_run)
    s_stat = _upsert_managed_markdown(codex_dir / "skills" / "synodx" / "SKILL.md", skill_md, dry_run=dry_run, replace_whole=True)
    return {"host": "codex", "codex_dir": str(codex_dir), "rule": r_stat, "skill": s_stat, "hooks_path": str(hooks_path), "mcp_registered": mcp_ok}


def _sync_claude(home: Path, python_exe: str, rule_md: str, skill_md: str, *, dry_run: bool) -> dict:
    claude_dir = home / ".claude"
    settings_path = claude_dir / "settings.json"
    claude_json = home / ".claude.json"
    settings_doc = _load_existing_json_strict(settings_path)
    if "hooks" in settings_doc and not isinstance(settings_doc["hooks"], dict):
        raise ValueError(f"corrupt_host_config:{settings_path}")
    cj_doc = _load_existing_json_strict(claude_json)
    if "mcpServers" in cj_doc and not isinstance(cj_doc["mcpServers"], dict):
        raise ValueError(f"corrupt_host_config:{claude_json}")
    events = dict(settings_doc.get("hooks") or {})
    cmd = _hook_cmd(python_exe, "claude")
    events["SessionStart"] = _merge_hook_group(list(events.get("SessionStart") or ()), "startup|resume|clear|compact", cmd, timeout_val=10)
    events["UserPromptSubmit"] = _merge_hook_group(list(events.get("UserPromptSubmit") or ()), None, cmd, timeout_val=10)
    events["PreToolUse"] = _merge_hook_group(list(events.get("PreToolUse") or ()), "ExitPlanMode", cmd, timeout_val=10)
    settings_doc["hooks"] = events
    servers = dict(cj_doc.get("mcpServers") or {})
    prev_srv = servers.get("synodx") if isinstance(servers.get("synodx"), dict) else {}
    preserved_env = dict(prev_srv["env"]) if isinstance(prev_srv.get("env"), dict) else {}
    servers["synodx"] = {**prev_srv, "type": "stdio", "command": python_exe, "args": ["-m", "synodx", "mcp"], "env": preserved_env}
    cj_doc["mcpServers"] = servers
    if not dry_run:
        _atomic_write_host_json(settings_path, settings_doc)
        _atomic_write_host_json(claude_json, cj_doc)
    r_stat = _upsert_managed_markdown(claude_dir / "CLAUDE.md", rule_md, dry_run=dry_run)
    s_stat = _upsert_managed_markdown(claude_dir / "skills" / "synodx" / "SKILL.md", skill_md, dry_run=dry_run, replace_whole=True)
    return {
        "host": "claude", "claude_dir": str(claude_dir), "rule": r_stat,
        "skill": s_stat, "settings_path": str(settings_path), "mcp_registered": True,
    }


def sync_desktop_hosts(
    *,
    home_dir: Path | None = None,
    python_exe: str | None = None,
    hosts: Sequence[str] = SUPPORTED_DESKTOP_HOOK_HOSTS,
    dry_run: bool = False,
) -> dict:
    """Synchronize SynodX rules, skills, MCP, and frontend Plan Mode hooks across Desktop hosts."""
    home = (Path(home_dir) if home_dir is not None else Path.home()).resolve()
    exe = str(python_exe or sys.executable).strip()
    wanted = [str(h).strip().lower() for h in hosts if str(h).strip()]
    unknown = [h for h in wanted if h not in SUPPORTED_DESKTOP_HOOK_HOSTS]
    if unknown:
        raise ValueError(f"unsupported_desktop_host:{','.join(unknown)}")
    rule_md = build_managed_host_rule_markdown(exe)
    skill_md = build_managed_synodx_skill_markdown(exe)
    results: list[dict] = []
    if "antigravity" in wanted:
        results.append(_sync_antigravity(home, exe, rule_md, skill_md, dry_run=dry_run))
    if "codex" in wanted:
        results.append(_sync_codex(home, exe, rule_md, skill_md, dry_run=dry_run))
    if "claude" in wanted:
        results.append(_sync_claude(home, exe, rule_md, skill_md, dry_run=dry_run))
    return {
        "schema": "desktop-host-sync-receipt/1",
        "ok": True,
        "dry_run": bool(dry_run),
        "home_dir": str(home),
        "python_exe": exe,
        "hosts": results,
    }
