"""Tests for Slice 1A: MCP schema drift diagnostics, dynamic host-sync, and zero-subprocess SessionStart notice."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.remote.desktop_hook_directives import (
    build_session_start_long_horizon_notice,
    read_worktree_head_no_subprocess,
)
from synodx.interfaces.remote.desktop_host_sync import (
    build_managed_host_rule_markdown,
    build_managed_synodx_skill_markdown,
    build_mcp_surface_fingerprint,
    inspect_antigravity_mcp_cache_drift,
    sync_desktop_hosts,
)
from synodx.interfaces.remote.desktop_plan_hook_runner import evaluate_desktop_plan_hook
from synodx.interfaces.remote.mcp_stdio_server import build_default_mcp_tools
from synodx.policy.lifecycle.lookback_contract_policy import LOOKBACK_PLUGIN_ID, LOOKBACK_REPORT_SCHEMA
from synodx.storage.ledgers.store_locked_json import atomic_write_json


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    return res.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD").lower()


def _write_project_cfg(repo: Path, extra: dict | None = None) -> None:
    cfg = {
        "schema": "project-coop-config/1",
        "project_id": "demo-proj",
        "mode": "observe",
        "require_plan_review": True,
        "plan_cross_review_mode": "always",
        "enabled_plugins": [LOOKBACK_PLUGIN_ID],
    }
    if extra:
        cfg.update(extra)
    atomic_write_json(repo / ".git" / "synodx" / "project-config.json", cfg)


def _write_lookback_report(rt_dir: Path, payload: dict) -> None:
    atomic_write_json(rt_dir / "lookback" / "latest-report.json", payload)


def _write_chains(rt_dir: Path, chains: dict) -> None:
    atomic_write_json(rt_dir / "handshakes" / "session-chains.json", {"schema": "session-chain/1", "chains": chains})


def _reverse_nested(obj):
    if isinstance(obj, dict):
        return {k: _reverse_nested(obj[k]) for k in reversed(list(obj.keys()))}
    if isinstance(obj, list):
        return [_reverse_nested(x) for x in obj]
    return obj


class TestSelfHostSurfaceSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mcp_cache_drift_canonical_alignment_and_precedence(self) -> None:
        fp = build_mcp_surface_fingerprint(self.base)
        live_specs = build_default_mcp_tools(self.base)["specs"]
        self.assertEqual(fp["tool_count"], len(live_specs))
        self.assertGreaterEqual(fp["tool_count"], 23)

        home = self.base / "home"
        missing_res = inspect_antigravity_mcp_cache_drift(home, fp)
        self.assertEqual(missing_res["status"], "missing")
        self.assertTrue(missing_res["stale"])

        cache_dir = home / ".gemini" / "antigravity" / "mcp" / "synodx_synodx"
        cache_dir.mkdir(parents=True, exist_ok=True)
        for spec in live_specs:
            # Write Antigravity on-disk format (`parameters` instead of `inputSchema`) with reversed key order.
            cached = _reverse_nested({
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["inputSchema"],
            })
            (cache_dir / f"{spec['name']}.json").write_text(
                json.dumps(cached, ensure_ascii=False), encoding="utf-8",
            )
        aligned = inspect_antigravity_mcp_cache_drift(home, fp)
        self.assertEqual(aligned["status"], "aligned")
        self.assertFalse(aligned["stale"])
        self.assertEqual(aligned["changed_tools"], [])

        # Modify one tool's schema while preserving name and tool count -> drifted.
        first_spec = live_specs[0]
        mutated_params = dict(first_spec["inputSchema"])
        mutated_params["required"] = ["brand_new_required_param"]
        (cache_dir / f"{first_spec['name']}.json").write_text(
            json.dumps({"name": first_spec["name"], "description": first_spec["description"], "parameters": mutated_params}),
            encoding="utf-8",
        )
        drifted = inspect_antigravity_mcp_cache_drift(home, fp)
        self.assertEqual(drifted["status"], "drifted")
        self.assertTrue(drifted["stale"])
        self.assertEqual(drifted["changed_tools"], [first_spec["name"]])

        # Structural corruptions (`null`, `[]`, string, non-Mapping schema, bad JSON) beat `drifted` -> `unreadable`.
        for idx, raw_payload in enumerate(["null", "[]", '"scalar"', '{"name":"x","parameters":123}', "{bad"]):
            bad_file = cache_dir / f"corrupt_{idx}.json"
            bad_file.write_text(raw_payload, encoding="utf-8")
        unreadable = inspect_antigravity_mcp_cache_drift(home, fp)
        self.assertEqual(unreadable["status"], "unreadable")
        self.assertTrue(unreadable["stale"])
        self.assertEqual(len(unreadable["unreadable_files"]), 5)
        self.assertEqual(unreadable["changed_tools"], [first_spec["name"]])

        # Corrupt cache MUST NOT abort sync_desktop_hosts across Antigravity/Codex/Claude, and cache remains untouched.
        before_bytes = (cache_dir / "corrupt_0.json").read_bytes()
        receipt = sync_desktop_hosts(home_dir=home, python_exe="python", hosts=["antigravity", "codex", "claude"])
        self.assertTrue(receipt["ok"])
        self.assertEqual([h["host"] for h in receipt["hosts"]], ["antigravity", "codex", "claude"])
        self.assertEqual(receipt["hosts"][0]["mcp_cache_drift"]["status"], "unreadable")
        self.assertEqual(receipt["hosts"][0]["mcp_surface"]["tool_count"], fp["tool_count"])
        self.assertEqual((cache_dir / "corrupt_0.json").read_bytes(), before_bytes)

        # Directory enumeration PermissionError (swallowed by Path.glob, raised by os.scandir) -> unreadable, not drifted.
        with mock.patch("synodx.interfaces.remote.desktop_host_sync.os.scandir", side_effect=PermissionError("denied")):
            perm_err = inspect_antigravity_mcp_cache_drift(home, fp)
            self.assertEqual(perm_err["status"], "unreadable")
            self.assertTrue(perm_err["stale"])
            self.assertEqual(perm_err["unreadable_files"], ["synodx_synodx"])
            perm_receipt = sync_desktop_hosts(home_dir=home, python_exe="python", hosts=["antigravity", "codex", "claude"])
            self.assertTrue(perm_receipt["ok"])
            self.assertEqual([h["host"] for h in perm_receipt["hosts"]], ["antigravity", "codex", "claude"])
            self.assertEqual(perm_receipt["hosts"][0]["mcp_cache_drift"]["status"], "unreadable")

        rule_md = build_managed_host_rule_markdown("python")
        skill_md = build_managed_synodx_skill_markdown("python")
        self.assertIn(f"{fp['tool_count']}-tool MCP server", rule_md)
        self.assertIn(f"{fp['tool_count']} 工具 MCP 服务", skill_md)
        self.assertIn("coop_lookback_audit", rule_md)
        self.assertIn("coop_session_chain_arm", skill_md)

    def test_session_start_decoupled_chains_lookback_and_zero_subprocess_latency(self) -> None:
        repo = self.base / "repo"
        head_main = _init_repo(repo)
        rt_dir = repo / ".git" / "synodx"
        _write_project_cfg(repo)

        # 1) Missing lookback report + armed-only chain -> both reported without subprocess.
        _write_chains(rt_dir, {"c1": {"chain_id": "c1", "state": "armed", "hold_active": False}})
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess in hook")):
            out = evaluate_desktop_plan_hook("antigravity", {"hookEventName": "SessionStart", "workspacePaths": [str(repo)]})
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Look-Back Advisory (`missing`)", msg)
            self.assertIn("armed=1, hold=0, escalation=0", msg)
            self.assertIn("read-only view: Dashboard `session_chains`", msg)
            self.assertIn("advancing state requires `coop_session_chain_watch`", msg)
            self.assertIn("--chain-id <id>", msg)
            self.assertNotIn("inspect via `coop_session_chain_watch`", msg)
            # PreInvocation must NOT inject long-horizon notice.
            pre = evaluate_desktop_plan_hook("antigravity", {
                "hookEventName": "PreInvocation", "workspacePaths": [str(repo)],
                "prompt": "请帮我设计多文件重构方案", "invocationNum": 0,
            })
            self.assertNotIn("Long-Horizon & Look-Back Notice", pre["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 2) Corrupt lookback report checked BEFORE project_id.
        (rt_dir / "lookback").mkdir(parents=True, exist_ok=True)
        (rt_dir / "lookback" / "latest-report.json").write_text("{corrupt", encoding="utf-8")
        _write_chains(rt_dir, {"c2": {"chain_id": "c2", "state": "advanced", "hold_active": False}})
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess in hook")):
            notice = build_session_start_long_horizon_notice(repo, {"project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID]})
            self.assertIn("Look-Back Advisory (`corrupt`)", notice)
            self.assertNotIn("Session-Chain Advisory", notice)

        # 3) schema_or_project_mismatch vs status=drift vs manual scope (manual suppresses lookback, NOT chains).
        _write_lookback_report(rt_dir, {"schema": LOOKBACK_REPORT_SCHEMA, "project_id": "other", "status": "pass", "code_anchor_commit": head_main})
        self.assertIn("schema_or_project_mismatch", build_session_start_long_horizon_notice(repo, {"project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID]}))
        _write_lookback_report(rt_dir, {"schema": LOOKBACK_REPORT_SCHEMA, "project_id": "demo-proj", "status": "drift", "code_anchor_commit": head_main})
        self.assertIn("status=drift", build_session_start_long_horizon_notice(repo, {"project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID]}))
        _write_chains(rt_dir, {"c3": {"chain_id": "c3", "state": "advancing", "hold_active": True}})
        manual_notice = build_session_start_long_horizon_notice(repo, {
            "project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID],
            "long_horizon_policy": {"lookback_trigger_scope": "manual"},
        })
        self.assertNotIn("Look-Back Advisory", manual_notice)
        self.assertIn("armed=0, hold=1, escalation=0", manual_notice)

        # 4) trigger_for_architecture_discussion=False still emits standalone SessionStart notice (and {} when clean).
        _write_project_cfg(repo, {"require_plan_review": False})
        _write_lookback_report(rt_dir, {"schema": LOOKBACK_REPORT_SCHEMA, "project_id": "demo-proj", "status": "pass", "code_anchor_commit": head_main})
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess in hook")):
            standalone = evaluate_desktop_plan_hook("antigravity", {"hookEventName": "SessionStart", "workspacePaths": [str(repo)]})
            text = standalone["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Session-Chain Advisory", text)
            self.assertNotIn("Dual-Review Policy", text)
            _write_chains(rt_dir, {})
            self.assertEqual(evaluate_desktop_plan_hook("antigravity", {"hookEventName": "SessionStart", "workspacePaths": [str(repo)]}), {})

        # 5) Exception in notice helper never drops base dual-review directive.
        _write_project_cfg(repo, {"require_plan_review": True})
        with mock.patch("synodx.interfaces.remote.desktop_plan_hook_runner.build_session_start_long_horizon_notice", side_effect=RuntimeError("boom")):
            kept = evaluate_desktop_plan_hook("antigravity", {"hookEventName": "SessionStart", "workspacePaths": [str(repo)]})
            self.assertIn("Dual-Review Policy", kept["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 6) Linked worktree with relative gitdir + branch tip ONLY in commondir/packed-refs.
        wt = self.base / "linked-wt"
        _git(repo, "worktree", "add", "-b", "feat-linked", str(wt), "HEAD")
        (wt / "extra.txt").write_text("x\n", encoding="utf-8")
        _git(wt, "add", "extra.txt")
        _git(wt, "commit", "-m", "linked commit")
        head_linked = _git(wt, "rev-parse", "HEAD").lower()
        self.assertNotEqual(head_main, head_linked)
        _git(repo, "pack-refs", "--all", "--prune")
        # Force relative gitdir in linked worktree `.git` file (Windows sets hidden attribute on `.git`).
        wt_git_file = wt / ".git"
        abs_gitdir = wt_git_file.read_text(encoding="utf-8").split(":", 1)[1].strip()
        rel_gitdir = Path("..") / Path(abs_gitdir).relative_to(self.base)
        wt_git_file.unlink()
        wt_git_file.write_text(f"gitdir: {rel_gitdir.as_posix()}\n", encoding="utf-8")
        self.assertEqual(read_worktree_head_no_subprocess(wt), head_linked)
        self.assertEqual(read_worktree_head_no_subprocess(repo), head_main)
        _write_lookback_report(rt_dir, {"schema": LOOKBACK_REPORT_SCHEMA, "project_id": "demo-proj", "status": "pass", "code_anchor_commit": head_main})
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess in hook")):
            # Main worktree is aligned (silent), linked worktree sees stale_head_mismatch.
            self.assertEqual(build_session_start_long_horizon_notice(repo, {"project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID]}), "")
            wt_notice = build_session_start_long_horizon_notice(wt, {"project_id": "demo-proj", "enabled_plugins": [LOOKBACK_PLUGIN_ID]})
            self.assertIn("stale_head_mismatch", wt_notice)

            # Warmed median-of-5 latency benchmark (< 30ms) with active chain + linked worktree.
            _write_chains(rt_dir, {"c4": {"chain_id": "c4", "state": "escalation_required", "hold_active": False}})
            payload = {"hookEventName": "SessionStart", "workspacePaths": [str(wt)]}
            evaluate_desktop_plan_hook("antigravity", payload)  # warmup
            samples_ms: list[float] = []
            for _ in range(5):
                t0 = time.perf_counter()
                res = evaluate_desktop_plan_hook("antigravity", payload)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertIn("stale_head_mismatch", res["injectSteps"][0]["systemMessage"]["systemMessage"])
            samples_ms.sort()
            self.assertLess(samples_ms[2], 30.0, f"median SessionStart latency {samples_ms[2]:.2f}ms >= 30ms")


if __name__ == "__main__":
    unittest.main()
