"""Layer 6: Non-destructive multi-Desktop host synchronizer (Antigravity, Codex, Claude Code)."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.interfaces.remote.desktop_plan_hook_runner import SUPPORTED_DESKTOP_HOOK_HOSTS
from synodx.runtime.io_primitives import atomic_write_bytes, canonical_digest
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


def build_mcp_surface_fingerprint(project_root: Path | str | None = None) -> dict:
    """Compute canonical per-tool and catalog SHA-256 fingerprint from live stdio MCP specs."""
    from synodx.interfaces.remote.mcp_stdio_server import build_default_mcp_tools
    specs = build_default_mcp_tools(Path(project_root or ".")).get("specs") or []
    tool_digests: dict[str, str] = {}
    for spec in specs:
        if not isinstance(spec, Mapping):
            continue
        name = str(spec.get("name") or "").strip()
        if not name:
            continue
        desc = str(spec.get("description") or "")
        schema = spec.get("inputSchema") if isinstance(spec.get("inputSchema"), Mapping) else {}
        tool_digests[name] = canonical_digest({"name": name, "description": desc, "schema": dict(schema)})
    names = sorted(tool_digests)
    return {
        "tool_count": len(names),
        "tool_names": names,
        "tool_digests": tool_digests,
        "catalog_sha256": canonical_digest([[n, tool_digests[n]] for n in names]),
    }


def _parse_cached_mcp_tool_file(path: Path) -> tuple[str, str]:
    doc = _load_existing_json_strict(path)
    name = doc.get("name")
    desc = doc.get("description", "")
    schema = doc["inputSchema"] if "inputSchema" in doc else doc.get("parameters")
    if not isinstance(name, str) or not name.strip() or not isinstance(desc, str) or not isinstance(schema, Mapping):
        raise ValueError("invalid_cached_mcp_tool_schema")
    clean_name = name.strip()
    return clean_name, canonical_digest({"name": clean_name, "description": desc, "schema": dict(schema)})


def inspect_antigravity_mcp_cache_drift(home_dir: Path | str, live_fingerprint: Mapping) -> dict:
    """Strictly read-only schema-level comparison between live MCP specs and Antigravity cache."""
    live_digests = dict(live_fingerprint.get("tool_digests") or {})
    live_names = sorted(live_digests)
    cache_dir = Path(home_dir) / ".gemini" / "antigravity" / "mcp" / "synodx_synodx"
    try:
        _guard_host_path(cache_dir)
        if not cache_dir.exists():
            return {
                "status": "missing", "cache_dir_exists": False, "cached_count": 0,
                "live_count": len(live_names), "missing_tools": live_names,
                "extra_tools": [], "changed_tools": [], "unreadable_files": [], "stale": True,
            }
        if not cache_dir.is_dir():
            return {
                "status": "unreadable", "cache_dir_exists": True, "cached_count": 0,
                "live_count": len(live_names), "missing_tools": live_names,
                "extra_tools": [], "changed_tools": [], "unreadable_files": [cache_dir.name], "stale": True,
            }
        with os.scandir(cache_dir) as entries:
            json_files = sorted(
                (Path(entry.path) for entry in entries if entry.name.endswith(".json")),
                key=lambda p: p.name,
            )
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return {
            "status": "unreadable", "cache_dir_exists": False, "cached_count": 0,
            "live_count": len(live_names), "missing_tools": live_names,
            "extra_tools": [], "changed_tools": [], "unreadable_files": [cache_dir.name], "stale": True,
        }
    cached_digests: dict[str, str] = {}
    unreadable: list[str] = []
    for item in json_files:
        try:
            name, digest = _parse_cached_mcp_tool_file(item)
            cached_digests[name] = digest
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError):
            unreadable.append(item.name)
    missing = sorted(set(live_digests) - set(cached_digests))
    extra = sorted(set(cached_digests) - set(live_digests))
    changed = sorted(n for n in (set(live_digests) & set(cached_digests)) if live_digests[n] != cached_digests[n])
    if unreadable:
        status, stale = "unreadable", True
    elif missing or extra or changed:
        status, stale = "drifted", True
    else:
        status, stale = "aligned", False
    return {
        "status": status, "cache_dir_exists": True, "cached_count": len(cached_digests),
        "live_count": len(live_names), "missing_tools": missing, "extra_tools": extra,
        "changed_tools": changed, "unreadable_files": sorted(unreadable), "stale": stale,
    }


def _resolve_live_tool_count(tool_count: int | None) -> int:
    if isinstance(tool_count, int) and tool_count > 0:
        return tool_count
    return int(build_mcp_surface_fingerprint()["tool_count"])


def build_managed_host_rule_markdown(python_exe: str, *, tool_count: int | None = None) -> str:
    """Build universal global rule block for Antigravity, Codex, and Claude Code."""
    cnt = _resolve_live_tool_count(tool_count)
    return (
        f"{MANAGED_BLOCK_START}\n"
        f"# SynodX Unified Collaboration & Dual-Review Baseline\n\n"
        f"This workstation uses **SynodX** (`{python_exe} -m synodx` and the `synodx` {cnt}-tool MCP server) as the unified multi-agent collaboration, multi-mode Desktop handshake (`discuss` / `plan` / `code` / `review` / `ui_verify`), heterogeneous model-pool router, ephemeral-worktree dispatcher, long-horizon lookback/handoff engine, and 2-round cross-family review engine:\n\n"
        f"1. **Automatic Onboarded-Project Detection & Default Architecture Dual-Review**:\n"
        f"   - Whenever working in ANY repository that has `<workspace>/.git/synodx/project-config.json` (or is registered in `~/.synodx/onboarded-projects.json`), proposing a new or changed architecture (including inside Desktop frontend Plan modes: Antigravity `/plan` & `/grill-me`, Codex `@Plan` / ChatGPT discuss mode, Claude Code `Plan Mode` / `/brainstorm` / `/write-plan`) **automatically triggers SynodX dual-review by default**.\n"
        f"2. **Mandatory External Prior Grounding (No Closed-Door Design)**:\n"
        f"   - Architectural discussions and plan drafts MUST reference **latest community practices + official OpenAI + Google + Anthropic + DeepSeek technical documentation** and include an explicit prior-alignment summary (`external_priors`).\n"
        f"3. **Default Full 2-Round Cross-Family Plan Review (`R1 Blind + R2 Cross-Review`)**:\n"
        f"   - For architecture only (review_metadata.kind=architecture_change), call `coop_review_plan` (`project_root=\"<workspace>\"`, `author_family=\"<your_family>\"`, `cross_review_mode=\"always\"`) or `{python_exe} -m synodx plan-review run --project \"<workspace>\" ...` to run **Round 1 Blind Review + Round 2 Cross-Review** across independent families under the project's `s1_review_mode` (new projects default to `dual_s1_or_mixed`: two S1 first, then one S1 and two S2 only on shortage) and obtain `plan-approval-receipt/1`. Reuse the bound parent via coop_dispatch_wave with review_metadata for implementation. Apply L0–L3 by stage without repeated plan reviews.\n"
        f"4. **Long-Horizon Look-Back, Handoff Packs, Session Chains & Domain Role Packs**:\n"
        f"   - At milestone boundaries or across multi-slice arcs, run `coop_lookback_audit` / `{python_exe} -m synodx lookback --project \"<workspace>\" --mode fast|full`; use `coop_handoff_pack`, `coop_session_chain_arm/watch`, optional `domain_roles.pack`, and `docs closeout` to keep cross-session continuity intact.\n"
        f"5. **Domain Authority Preservation**:\n"
        f"   - Always pass `--project \"<workspace>\"` / `\"project_root\": \"<workspace>\"` explicitly, and never let SynodX override a repository's own domain SSOT, safety invariants, or mandatory verification gates in `AGENTS.md` / `CLAUDE.md`.\n"
        f"{MANAGED_BLOCK_END}"
    )


def build_managed_synodx_skill_markdown(python_exe: str, *, tool_count: int | None = None) -> str:
    """Build universal `synodx` SKILL.md synchronized across all Desktop hosts."""
    cnt = _resolve_live_tool_count(tool_count)
    return (
        "---\n"
        "name: synodx\n"
        f"description: Unified multi-agent collaboration, multi-mode Desktop MCP handshakes (Antigravity / Codex ChatGPT & @Plan & Code modes / Claude Code Plan Mode), 2-round (R1 Blind + R2 Cross-Review) cross-family architecture plan dual-review with community/OpenAI/Google/Anthropic/DeepSeek prior grounding, long-horizon lookback/handoff/session-chain/role-pack workflows, ephemeral worktree dispatch, and working-tree quorum review via SynodX ({cnt} MCP tools + CLI).\n"
        "---\n\n"
        "# SynodX 跨工作区、跨 Desktop 与跨交互模式协同规程 (`synodx`)\n\n"
        f"统一采用 **SynodX**（`{python_exe} -m synodx` 及 `synodx` {cnt} 工具 MCP 服务）协调 Antigravity、Codex、Claude Code 的方案讨论、前端 Plan 模式双审、脏工作区隔离派发、长程交接/回头看与代码跨家族审监。运行态零侵入存放于 `<repo>/.git/synodx/`。\n\n"
        "## 1. 已导入项目讨论方案的默认异族两轮双审铁律（仅新架构或架构变更）\n\n"
        "只要当前工作区存在 `<repo>/.git/synodx/project-config.json`（已导入 SynodX 的项目），无论在普通对话还是各 Desktop 前端 Plan 功能（Antigravity `/plan` / `/grill-me`、Codex `@Plan` / ChatGPT 模式、Claude Code `Plan Mode` / `/brainstorm` / `/write-plan`）中提出新架构或变更架构，**默认必须执行以下两步后方可定稿或进入编码**：\n\n"
        "1. **五大外部最新技术先验对标（拒绝闭门造车）**：\n"
        "   - 方案讨论必须参考并显式对照 **社区最新工程实践 (`community`) + OpenAI (`openai`) + Google (`google`) + Anthropic (`anthropic`) + DeepSeek (`deepseek`) 最新官方技术文档**（纯局部无关项显式注明 `N/A` 与理由）。\n"
        "2. **默认跑满 R1 独立盲审 + R2 交叉互评两轮异族双审（`coop_review_plan`）**：\n"
        "   - 在向用户请求实施确认（如 `@Plan` `Implement this plan?` 或 `ExitPlanMode`）前，调用 MCP 工具 `coop_review_plan`：\n"
        "     ```json\n"
        "     {\n       \"project_root\": \"<workspace_root>\",\n"
        "       \"author_family\": \"<google-gemini | openai-gpt | anthropic-claude | deepseek>\",\n"
        "       \"review_metadata\": {\"kind\": \"architecture_change\"},\n"
        "       \"plan_markdown\": \"<含五大外部先验对照的完整方案正文>\",\n"
        "       \"cross_review_mode\": \"always\"\n"
        "     }\n"
        "     ```\n"
        f"   - 若宿主常驻 MCP 尚未重载新工具，直接运行零差异 CLI：`{python_exe} -m synodx plan-review run --project \"<workspace_root>\" --author-family <family> --plan-file <plan.md> --review-metadata '{{\"kind\":\"architecture_change\"}}' --cross-review-mode always`。\n"
        "   - 系统自动排除起草者家族，优先分配两名独立异族 S1，家族不足且项目启用混合模式时由一名 S1 和两名 S2 共同审核。新接入项目默认启用 `dual_s1_or_mixed`。同族不同型号不能兼占两席，禁止临时提升等级。中断后按原方案编号查询状态，使用原请求续跑缺席。架构方案跑完 **R1 盲审 → 密封解封 → R2 交叉质询收敛** 并签发 `plan-approval-receipt/1`。\n\n"
        "## 2. 跨 Desktop 模式登记、长程接力与回头看（`coop_session_*` / `coop_handshake_*` / `coop_lookback_audit`）\n\n"
        "- **登记窗口模式（`coop_session_register`）**：支持 `interaction_mode` 为 `discuss`、`plan`、`code`、`ui_verify`、`review`；返回值中的 `plan_review_policy` 实时声明当前项目的双审与先验要求。\n"
        "- **跨模式发单硬门禁（`coop_handshake_offer`）**：开启 `require_plan_review` 的项目发起 `kind: \"wp_delegation\"` 时，**必须传入 `plan_approval_receipt_path`**，否则服务端 fail-closed 拒 `blocked_by_plan_review`。\n"
        "- **长程会话接力与角色包**：使用 `coop_handoff_pack`（`synodx session handoff-pack`）、`coop_session_chain_arm` / `coop_session_chain_watch`（`synodx session chain-arm/watch`）、`coop_session_preflight` / `coop_session_rotate`、可选软插件 `domain_roles.pack` 及零 Token `coop_handshake_wait` 保持跨窗口连续性。\n"
        "- **里程碑回头看（`coop_lookback_audit`）**：跨多切片里程碑或横切变更后运行 `coop_lookback_audit` 或 `synodx lookback --project \"<workspace_root>\" --mode fast|full` 核验五轴完整度与三原则对齐。\n\n"
        "## 3. 五步标准端到端交付闭环\n\n"
        "1. **源池自检**：`coop_self_host_status`（`{\"project_root\": \"<workspace_root>\", \"sync\": true}`）。\n"
        "2. **架构先验与两轮方案双审**：`coop_review_plan`（默认 `cross_review_mode: \"always\"`，跑满 R1+R2）。\n"
        f"3. **父方案批准后由 Scheduler 按 review_metadata 拆包并发委派，按 L0–L3 分级，禁止每包重开方案**：`{python_exe} -m synodx dispatch --project \"<workspace_root>\" --ephemeral-worktree ...`。\n"
        "4. **未提交代码改动异族审监**：`coop_review_working_tree`（传 `project_root`、`author_family`、`write_set`、`task_markdown`）。\n"
        "5. **验证门禁、原子收口与里程碑回头看**：运行 `coop_verify_changed`、`docs closeout` 原子提交收口，并在里程碑节点执行 `coop_lookback_audit`。\n"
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


def _sync_antigravity(
    home: Path, python_exe: str, rule_md: str, skill_md: str, *,
    dry_run: bool, live_fingerprint: Mapping | None = None,
) -> dict:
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
    fp = live_fingerprint if isinstance(live_fingerprint, Mapping) else build_mcp_surface_fingerprint()
    drift = inspect_antigravity_mcp_cache_drift(home, fp)
    return {
        "host": "antigravity", "plugin_dir": str(plugin_dir), "rule": r_stat, "skill": s_stat,
        "hooks": "would_update" if dry_run else "updated",
        "mcp_surface": {"tool_count": fp["tool_count"], "catalog_sha256": fp["catalog_sha256"]},
        "mcp_cache_drift": drift,
    }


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
    live_fp = build_mcp_surface_fingerprint()
    rule_md = build_managed_host_rule_markdown(exe, tool_count=live_fp["tool_count"])
    skill_md = build_managed_synodx_skill_markdown(exe, tool_count=live_fp["tool_count"])
    results: list[dict] = []
    if "antigravity" in wanted:
        results.append(_sync_antigravity(home, exe, rule_md, skill_md, dry_run=dry_run, live_fingerprint=live_fp))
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
