"""End-to-end tests for automated 2-round cross-family plan dual-review, prior grounding, and Desktop plan hooks."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.remote.desktop_host_sync import MANAGED_BLOCK_START, sync_desktop_hosts
from synodx.interfaces.remote.desktop_plan_hook_runner import evaluate_desktop_plan_hook
from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    run_automated_plan_cross_review,
)
from synodx.orchestration.projects.project_external_onboarder import onboard_external_project
from synodx.orchestration.sessions.desktop_handshake_service import (
    offer_handshake,
    register_desktop_session,
)
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    parse_plan_r1_reply,
    parse_plan_r2_reply,
    validate_architecture_external_priors,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError


def _init_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Tester"], check=True)
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def _sample_grounded_plan_markdown() -> str:
    return (
        "# Cross-Service Trading Signal Router Architecture Plan\n\n"
        "## External Prior Grounding\n"
        "- Community best practices: AAIF A2A/MCP separation and Docs-as-Code immutable receipts.\n"
        "- OpenAI technical docs: Agents SDK input/output guardrails, Typed Handoffs, and Codex `permission_mode=plan` hooks.\n"
        "- Google technical docs: ADK isolated critic loop and Antigravity plugin lifecycle `hooks.json`.\n"
        "- Anthropic technical docs: Claude Code `ExitPlanMode` deterministic hook gate and blind R1 spec harness.\n"
        "- DeepSeek technical docs: strip raw `<think>` blocks across agent handoff boundaries and keep Prefix-Cache static prefix.\n\n"
        "## Proposed Design\n"
        "1. Enforce 2-round cross-family plan dual-review before coding delegation.\n"
        "2. Bind `plan-approval-receipt/1` to `wp_delegation` handshakes.\n"
    )


def _fake_quorum(repo: Path | None = None) -> dict:
    from synodx.policy.config.layered_config_manager import (
        compute_effective_governance_policy_digest,
        load_effective_config,
    )

    if repo is not None:
        eff = load_effective_config(repo)["effective"]
        digest = compute_effective_governance_policy_digest(eff)
    else:
        eff = {"project_id": "trade-demo", "require_plan_review": True, "plan_cross_review_mode": "always"}
        digest = "a" * 64
    return {
        "config_view": {"effective": eff},
        "effective": eff,
        "policy_digest": digest,
        "evidence_policy": {},
        "executors": [
            {
                "pool": "codex-pool",
                "modes": ["ask"],
                "declared_readonly": True,
                "capability_boundary": {"tool_access": "readonly_repo", "execution_style": "interactive_tools"},
                "argv_template": ["echo", "{model}"],
            },
            {
                "pool": "grok-pool",
                "modes": ["ask"],
                "declared_readonly": True,
                "capability_boundary": {"tool_access": "readonly_repo", "execution_style": "interactive_tools"},
                "argv_template": ["echo", "{model}"],
            },
            {
                "pool": "gemini-pool",
                "modes": ["ask"],
                "declared_readonly": True,
                "capability_boundary": {"tool_access": "readonly_repo", "execution_style": "interactive_tools"},
                "argv_template": ["echo", "{model}"],
            },
        ],
        "formal_seats": [
            {
                "seat": "REVIEW-1",
                "pool": "codex-pool",
                "model": "gpt-6.3-astra",
                "origin_family": "openai-gpt",
                "capability_tier": "tier_s1",
                "credit_multiplier": 0.8,
                "is_advisory": False,
            },
            {
                "seat": "SUP-1",
                "pool": "grok-pool",
                "model": "grok-4.7",
                "origin_family": "xai-grok",
                "capability_tier": "tier_s1",
                "credit_multiplier": 0.8,
                "is_advisory": False,
            },
        ],
        "advisory_seats": [
            {
                "seat": "ADVISORY-1",
                "pool": "gemini-pool",
                "model": "gemini-4-carbon-high",
                "origin_family": "google-gemini",
                "capability_tier": "tier_s1",
                "credit_multiplier": 0.0,
                "is_advisory": True,
            }
        ],
        "selection": {"ok": True},
    }


class ExternalPriorAndParserTests(unittest.TestCase):
    def test_external_priors_enforce_all_five_sources(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError) as ctx:
            validate_architecture_external_priors("# Plan without external priors\nOnly OpenAI mentioned here.")
        self.assertEqual(ctx.exception.code, "missing_architecture_external_priors")
        self.assertIn("deepseek", str(ctx.exception))

        verified = validate_architecture_external_priors(_sample_grounded_plan_markdown())
        self.assertTrue(verified["verified"])
        self.assertEqual(len(verified["covered_sources"]), 5)
        self.assertNotEqual(verified["entries"]["community"], verified["entries"]["google"])
        self.assertIn("Google", verified["entries"]["google"])

    def test_parsers_strip_think_blocks_and_filter_self_cross_exam(self) -> None:
        r1_raw = (
            "<think>internal reasoning chain</think>\n"
            "```json\n"
            '{"verdict": "PASS", "summary": "Solid boundary", "findings": ['
            '{"finding_id": "F1", "severity": "Minor", "category": "architecture", '
            '"claim": "Add metric", "evidence": "sec 2", "suggested_fix": "log counter"}'
            "]}\n```"
        )
        r1 = parse_plan_r1_reply(r1_raw, seat="REVIEW-1")
        self.assertEqual(r1["verdict"], "PASS")
        self.assertEqual(r1["findings"][0]["finding_id"], "REVIEW-1-R1-F1")

        r2_raw = json.dumps({
            "verdict": "PASS",
            "summary": "Converged",
            "cross_examinations": [
                {"finding_ref": "REVIEW-1-R1-F1", "stance": "endorse", "rationale": "self should be dropped"},
                {"finding_ref": "SUP-1-R1-F1", "stance": "endorse", "rationale": "valid peer finding"},
            ],
            "retracted_finding_ids": ["REVIEW-1-R1-F1"],
            "new_findings": [],
        })
        r2 = parse_plan_r2_reply(
            r2_raw, seat="REVIEW-1", peer_finding_ids=["SUP-1-R1-F1"], own_finding_ids=["REVIEW-1-R1-F1"]
        )
        self.assertEqual(len(r2["cross_examinations"]), 1)
        self.assertEqual(r2["cross_examinations"][0]["finding_ref"], "SUP-1-R1-F1")
        self.assertEqual(r2["retracted_finding_ids"], ["REVIEW-1-R1-F1"])


class AutomatedTwoRoundPlanReviewAndHandshakeGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.base)
        self.registry = self.base / "onboarded-projects.json"
        self._saved_reg = os.environ.get("SYNODX_REGISTRY_PATH")
        os.environ["SYNODX_REGISTRY_PATH"] = str(self.registry)
        self.addCleanup(self._restore_reg)

    def _restore_reg(self) -> None:
        if self._saved_reg is None:
            os.environ.pop("SYNODX_REGISTRY_PATH", None)
        else:
            os.environ["SYNODX_REGISTRY_PATH"] = self._saved_reg

    def test_onboard_defaults_enable_two_round_plan_review(self) -> None:
        repo = self.base / "trade-repo"
        _init_git_repo(repo)
        receipt = onboard_external_project(repo, mode="observe", registry_path=self.registry)
        cfg = receipt["project_config"]
        self.assertIs(cfg["require_plan_review"], True)
        self.assertEqual(cfg["plan_cross_review_mode"], "always")
        self.assertEqual(cfg["s1_review_mode"], "dual_s1_or_mixed")
        path = Path(receipt["config_path"])
        for mode in ("dual_s1", "legacy", None):
            old = dict(cfg, s1_review_mode=mode)
            if mode is None:
                del old["s1_review_mode"]
            path.write_text(json.dumps(old), encoding="utf-8")
            reused = onboard_external_project(repo, registry_path=self.registry)
            self.assertEqual(reused["project_config"], old)
            self.assertEqual(json.loads(path.read_bytes()), old)

    def test_automated_two_round_review_mints_receipt_and_unlocks_handshake_gate(self) -> None:
        repo = self.base / "trade-active"
        head = _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        cfg_path = repo / ".git" / "synodx" / "project-config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(repo, cfg_data, config_path=cfg_path, project_id=cfg_data.get("project_id"))

        reg = register_desktop_session(
            repo, session_id="agy-plan-1", pool="gemini-pool", model="gemini-4-carbon-high",
            interaction_mode="plan", permission_set="workspace_write",
            declared_family="google-gemini", revision=head,
        )
        self.assertIs(reg["plan_review_policy"]["require_plan_review"], True)
        self.assertEqual(reg["plan_review_policy"]["default_rounds"], 2)
        self.assertEqual(reg["plan_review_policy"]["mcp_tool"], "coop_review_plan")

        # Offering wp_delegation without plan-approval-receipt/1 must fail closed!
        with self.assertRaises(RoleHandshakePolicyError) as blocked:
            offer_handshake(
                repo, kind="wp_delegation", from_session_id="agy-plan-1", to_role="implementer",
                idempotency_key="idem-no-plan", summary="implement router without plan review",
                input_baseline_revision=head, write_set=["src/app.py"],
            )
        self.assertEqual(blocked.exception.code, "blocked_by_plan_review")

        def _fake_runner(runnable, prompt, _root, **_kwargs):
            model = runnable.get("resolved_model")
            if "Round 1 Blind Review Task" in prompt:
                if model == "gemini-4-carbon-high":
                    body = {"verdict": "CLEAR", "summary": "Advisory ok", "findings": []}
                elif model == "gpt-6.3-astra":
                    body = {
                        "verdict": "PASS",
                        "summary": "R1 pass with minor note",
                        "findings": [{
                            "finding_id": "M1", "severity": "Minor", "category": "external_priors",
                            "claim": "Pin SDK version", "evidence": "Prior list", "suggested_fix": "Pin tag",
                        }],
                    }
                else:
                    body = {"verdict": "PASS", "summary": "R1 supervisor pass", "findings": []}
            else:
                if model == "grok-4.7":
                    body = {
                        "verdict": "PASS", "summary": "R2 endorse",
                        "cross_examinations": [
                            {"finding_ref": "REVIEW-1-R1-M1", "stance": "endorse", "rationale": "Good minor note"}
                        ],
                        "new_findings": [],
                    }
                else:
                    body = {"verdict": "PASS", "summary": "R2 converged", "cross_examinations": [], "new_findings": []}
            return {"ok": True, "exit_code": 0, "reply_text": json.dumps(body), "duration_ms": 42}

        with mock.patch(
            "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum",
            return_value=_fake_quorum(repo),
        ):
            outcome = run_automated_plan_cross_review(
                repo,
                author_family="google-gemini",
                plan_markdown=_sample_grounded_plan_markdown(),
                plan_id="plan-router-v1",
                write_set=["src/app.py"],
                executor_runner=_fake_runner,
            )

        self.assertTrue(outcome["approved"])
        self.assertEqual(outcome["rounds_executed"], 2)
        self.assertEqual(outcome["state"], "approved")
        self.assertTrue(Path(outcome["approval_receipt_path"]).is_file())
        self.assertEqual(
            hashlib.sha256(Path(outcome["frozen_plan_path"]).read_bytes()).hexdigest(),
            outcome["plan_sha256"],
        )

        # Out-of-scope write_set against approved plan write_set must fail closed!
        (repo / "src" / "other.py").write_text("y = 2\n", encoding="utf-8")
        with self.assertRaises(RoleHandshakePolicyError) as ws_err:
            offer_handshake(
                repo, kind="wp_delegation", from_session_id="agy-plan-1", to_role="implementer",
                idempotency_key="idem-out-of-scope", summary="touch unapproved file",
                input_baseline_revision=head, write_set=["src/other.py"],
                plan_approval_receipt_path=outcome["approval_receipt_path"],
            )
        self.assertEqual(ws_err.exception.code, "blocked_by_plan_review")

        # Now wp_delegation handshake succeeds with the verified plan approval receipt!
        offered = offer_handshake(
            repo, kind="wp_delegation", from_session_id="agy-plan-1", to_role="implementer",
            idempotency_key="idem-with-plan", summary="implement router after 2-round dual-review",
            input_baseline_revision=head, write_set=["src/app.py"],
            plan_approval_receipt_path=outcome["approval_receipt_path"],
        )
        self.assertEqual(offered["state"], "offered")
        self.assertEqual(offered["plan_approval_binding"]["plan_id"], "plan-router-v1")

    def test_governed_project_blocks_external_priors_downgrade(self) -> None:
        repo = self.base / "governed-no-downgrade"
        _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        with self.assertRaises(PlanCrossReviewPolicyError) as down_err:
            run_automated_plan_cross_review(
                repo,
                author_family="google-gemini",
                plan_markdown="# Unchecked closed-door draft",
                require_external_priors=False,
            )
        self.assertEqual(down_err.exception.code, "external_priors_downgrade_forbidden")

    def test_mcp_coop_review_plan_is_registered(self) -> None:
        resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            project_root=self.base,
        )
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertIn("coop_review_plan", names)

    def test_real_allocate_plan_review_quorum_uses_global_fallback_paths(self) -> None:
        from synodx.orchestration.plan_review.automated_plan_review_seats import (
            allocate_plan_review_quorum,
        )
        from synodx.runtime.evidence.capability_evidence_ledger import record_evidence

        repo = self.base / "alloc-repo"
        _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        g_dir = self.base / "global-synodx"
        g_dir.mkdir(parents=True)
        g_cfg = g_dir / "user-config.json"
        g_cfg.write_text("{}", encoding="utf-8")
        (g_dir / "model-probes.json").write_text('{"probes": []}', encoding="utf-8")
        (g_dir / "turn-executors.json").write_text(
            json.dumps({
                "executors": [
                    {
                        "pool": p, "modes": ["ask"], "declared_readonly": True,
                        "skip_which_check": True, "stdin_mode": "prompt",
                        "argv_template": ["python", "-c", "print('ok')"],
                    }
                    for p in ("pool-a", "pool-b", "pool-c")
                ]
            }),
            encoding="utf-8",
        )
        cfg_file = repo / ".git" / "synodx" / "project-config.json"
        cfg_doc = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg_doc["default_pool_enabled"] = False
        cfg_doc["pool_gates"] = {p: {"enabled": True} for p in ("pool-a", "pool-b", "pool-c")}
        cfg_doc["advisory_seats_enabled"] = False
        cfg_doc["advisory_seat_count"] = 0
        cfg_doc["model_credit_multipliers"] = {
            "sample-1": 0.5,
            "sample-2": 0.5,
            "sample-3": 0.5,
        }
        cfg_file.write_text(json.dumps(cfg_doc), encoding="utf-8")
        models = [
            ("pool-a", "sample-1", "family-a"),
            ("pool-b", "sample-2", "family-b"),
            ("pool-c", "sample-3", "family-c"),
        ]
        (repo / ".git" / "synodx" / "discovered-models.json").write_text(
            json.dumps({
                "models": [
                    {"pool": p, "runtime": p, "model_id": m, "origin_family": f, "capability_tier": "tier_s1", "available": True}
                    for p, m, f in models
                ]
            }),
            encoding="utf-8",
        )
        for pool_id, model_id, _fam in models:
            record_evidence(
                repo, pool=pool_id, model=model_id,
                evidence_tier="verified_readonly_invocation",
                now_ts=1700000000, ttl_seconds=86400, status="valid",
                verified_tool_access="readonly_repo", sync_global=False,
            )
        allocated = allocate_plan_review_quorum(
            repo, tainted_families=["author"], probe_budget=0,
            now_ts=1700000100, global_config_path=g_cfg, project_config_path=cfg_file,
        )
        fams = {s["origin_family"] for s in allocated["formal_seats"]}
        self.assertEqual(len(fams), 2)
        self.assertEqual({s["seat"] for s in allocated["formal_seats"]}, {"REVIEW-1", "REVIEW-2"})
        self.assertFalse(allocated["shortage_decision"].mixed)
        cfg_doc["s1_review_mode"] = "legacy"
        cfg_file.write_text(json.dumps(cfg_doc), encoding="utf-8")
        legacy = allocate_plan_review_quorum(
            repo, tainted_families=["author"], probe_budget=0,
            now_ts=1700000100, global_config_path=g_cfg, project_config_path=cfg_file,
        )
        self.assertEqual({s["origin_family"] for s in legacy["formal_seats"]},
                         {"family-a", "family-b", "family-c"})


class DesktopPlanHooksAndHostSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.base)
        self.registry = self.base / "onboarded-projects.json"
        self._saved_reg = os.environ.get("SYNODX_REGISTRY_PATH")
        os.environ["SYNODX_REGISTRY_PATH"] = str(self.registry)
        self.addCleanup(self._restore_reg)

    def _restore_reg(self) -> None:
        if self._saved_reg is None:
            os.environ.pop("SYNODX_REGISTRY_PATH", None)
        else:
            os.environ["SYNODX_REGISTRY_PATH"] = self._saved_reg

    def test_hooks_fire_on_onboarded_project_across_all_three_desktops(self) -> None:
        unmanaged = self.base / "plain-dir"
        unmanaged.mkdir()
        self.assertEqual(
            evaluate_desktop_plan_hook("antigravity", {"hookEventName": "SessionStart", "cwd": str(unmanaged)}),
            {},
        )

        repo = self.base / "onboarded-trade"
        _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        art_dir = self.base / "agy-artifacts"

        # 1. Antigravity SessionStart & debounced PreInvocation
        agy_start = evaluate_desktop_plan_hook(
            "antigravity", {"hookEventName": "SessionStart", "workspacePaths": [str(repo)]}
        )
        self.assertIn("coop_review_plan", agy_start["injectSteps"][0]["systemMessage"]["systemMessage"])

        agy_inv1 = evaluate_desktop_plan_hook(
            "antigravity",
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(art_dir),
                "workspacePaths": [str(repo)],
                "lastUserInput": "/plan 讨论交易路由重构方案",
            },
        )
        self.assertTrue(agy_inv1.get("injectSteps"))
        # Same prompt within 30s debounce window is suppressed; distinct new prompt re-injects.
        agy_inv_dup = evaluate_desktop_plan_hook(
            "antigravity",
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(art_dir),
                "workspacePaths": [str(repo)],
                "lastUserInput": "/plan 讨论交易路由重构方案",
            },
        )
        self.assertEqual(agy_inv_dup, {})
        agy_inv2 = evaluate_desktop_plan_hook(
            "antigravity",
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(art_dir),
                "workspacePaths": [str(repo)],
                "lastUserInput": "/plan 继续讨论架构",
            },
        )
        self.assertTrue(agy_inv2.get("injectSteps"))

        # 2. Codex @Plan permission_mode == "plan"
        codex_plan = evaluate_desktop_plan_hook(
            "codex",
            {
                "hook_event_name": "UserPromptSubmit",
                "cwd": str(repo),
                "permission_mode": "plan",
                "prompt": "let us design the settlement service",
            },
        )
        self.assertIn("coop_review_plan", codex_plan["hookSpecificOutput"]["additionalContext"])

        # 3. Claude Code ExitPlanMode blocked before dual-review!
        claude_exit = evaluate_desktop_plan_hook(
            "claude",
            {
                "hook_event_name": "PreToolUse",
                "cwd": str(repo),
                "tool_name": "ExitPlanMode",
            },
        )
        self.assertEqual(claude_exit["hookSpecificOutput"]["permissionDecision"], "deny")
        for result in (agy_start, codex_plan, claude_exit):
            self.assertIn("s1_review_mode=dual_s1_or_mixed", json.dumps(result))
        self.assertIn("coop_review_plan", claude_exit["hookSpecificOutput"]["permissionDecisionReason"])

    def test_host_sync_non_destructively_updates_antigravity_codex_and_claude(self) -> None:
        fake_home = self.base / "home"
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "AGENTS.md").write_text("# Existing Codex Rule\nKeep me.\n", encoding="utf-8")
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude" / "CLAUDE.md").write_text("# Existing Claude Rule\nKeep me.\n", encoding="utf-8")
        (fake_home / ".claude" / "settings.json").write_text(
            json.dumps({"model": "opus", "permissions": {"allow": ["Read"]}}), encoding="utf-8"
        )
        (fake_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

        res = sync_desktop_hosts(home_dir=fake_home, python_exe="python3")
        self.assertTrue(res["ok"])
        self.assertTrue((fake_home / ".gemini" / "config" / "plugins" / "synodx" / "hooks.json").is_file())
        codex_agents = (fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Keep me.", codex_agents)
        self.assertIn(MANAGED_BLOCK_START, codex_agents)
        self.assertTrue((fake_home / ".codex" / "skills" / "synodx" / "SKILL.md").is_file())
        claude_settings = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_settings["model"], "opus")
        self.assertIn("PreToolUse", claude_settings["hooks"])
        claude_mcp = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("synodx", claude_mcp["mcpServers"])
        codex_toml = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.synodx]", codex_toml)

        # Corrupt existing settings.json must fail closed instead of clobbering user config!
        (fake_home / ".claude" / "settings.json").write_text("{corrupt-json", encoding="utf-8")
        with self.assertRaises(ValueError) as bad_sync:
            sync_desktop_hosts(home_dir=fake_home, python_exe="python3")
        self.assertIn("corrupt_host_config", str(bad_sync.exception))
        self.assertEqual((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"), "{corrupt-json")

    def test_host_sync_preserves_claude_mcp_env_and_quoted_codex_toml(self) -> None:
        import tomllib

        fake_home = self.base / "home-merge"
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "config.toml").write_text(
            '[mcp_servers."synodx"]\ncommand = "python3"\nargs = ["-m", "synodx", "mcp"]\n',
            encoding="utf-8",
        )
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"synodx": {"env": {"KEEP_ENV": "1"}, "timeout": 30}}}),
            encoding="utf-8",
        )
        sync_desktop_hosts(home_dir=fake_home, python_exe="python3")
        parsed_toml = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(parsed_toml["mcp_servers"]["synodx"]["command"], "python3")
        claude_mcp = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_mcp["mcpServers"]["synodx"]["env"], {"KEEP_ENV": "1"})
        self.assertEqual(claude_mcp["mcpServers"]["synodx"]["timeout"], 30)

    def test_unclosed_think_conflicting_json_and_trivial_vendor_list_rejected(self) -> None:
        with self.assertRaises(PlanCrossReviewPolicyError):
            parse_plan_r1_reply('<think>{"verdict": "PASS", "summary": "draft", "findings": []}', seat="REVIEW-1")
        with self.assertRaises(PlanCrossReviewPolicyError):
            parse_plan_r1_reply(
                '{"verdict": "HOLD", "summary": "wait", "findings": []}\n'
                '```json\n{"verdict": "PASS", "summary": "ok", "findings": []}\n```',
                seat="REVIEW-1",
            )
        trivial = (
            "# Feature Toggles\n"
            "- Enable Community Edition badge in settings\n"
            "- Add OpenAI and Claude provider toggle switches\n"
            "- Add Gemini and DeepSeek button icons in toolbar\n"
        )
        with self.assertRaises(PlanCrossReviewPolicyError) as err:
            validate_architecture_external_priors(trivial)
        self.assertEqual(err.exception.code, "missing_architecture_external_priors")

    def test_large_plan_tier_s1_guard_path_confinement_and_exit_plan_binding(self) -> None:
        from synodx.orchestration.plan_review.automated_plan_review_seats import _extract_allocated_plan_seats
        from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError

        with self.assertRaises(PlanCrossReviewEngineError):
            _extract_allocated_plan_seats({
                "ok": True,
                "audit_seats": [
                    {"role": "REVIEW-1", "pool": "p1", "model": "m1", "family": "openai-gpt", "tier": "tier_s1"},
                    {"role": "SUP-1", "pool": "p2", "model": "m2", "family": "xai-grok", "tier": "tier_s2"},
                ],
            })

        repo = self.base / "hardened-repo"
        head = _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        cfg_file = repo / ".git" / "synodx" / "project-config.json"
        cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(repo, cfg_data, config_path=cfg_file, project_id=cfg_data.get("project_id"))
        register_desktop_session(
            repo, session_id="s-1", pool="gemini-pool", model="carbon",
            interaction_mode="plan", permission_set="workspace_write",
            declared_family="google-gemini", revision=head,
        )
        big_plan = _sample_grounded_plan_markdown() + ("\n## Detailed Section\n" + ("Architecture notes. " * 260))
        self.assertGreater(len(big_plan.encode("utf-8")), 5000)

        def _ok_runner(_runnable, prompt, _root, **_kw):
            verdict = "CLEAR" if "advisory seat" in prompt else "PASS"
            body = {"verdict": verdict, "summary": "ok", "findings": [], "cross_examinations": [], "new_findings": []}
            return {"ok": True, "exit_code": 0, "reply_text": json.dumps(body), "duration_ms": 10}

        with mock.patch(
            "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum",
            return_value=_fake_quorum(repo),
        ):
            with self.assertRaises(PlanCrossReviewEngineError):
                run_automated_plan_cross_review(
                    repo, author_family="google-gemini", plan_markdown=big_plan,
                    plan_id="..", executor_runner=_ok_runner,
                )
            with self.assertRaises(PlanCrossReviewEngineError):
                run_automated_plan_cross_review(
                    repo, author_family="google-gemini", plan_markdown=big_plan,
                    receipt_output=self.base / "outside-receipt.json", executor_runner=_ok_runner,
                )
            approved_no_ws = run_automated_plan_cross_review(
                repo, author_family="google-gemini", plan_markdown=big_plan,
                plan_id="plan-big-no-ws", executor_runner=_ok_runner,
            )

        self.assertTrue(approved_no_ws["approved"])
        # Unscoped plan receipt cannot authorize non-empty wp_delegation write_set!
        with self.assertRaises(RoleHandshakePolicyError) as ws_miss:
            offer_handshake(
                repo, kind="wp_delegation", from_session_id="s-1", to_role="implementer",
                idempotency_key="k1", summary="delegate write", input_baseline_revision=head,
                write_set=["src/app.py"], plan_approval_receipt_path=approved_no_ws["approval_receipt_path"],
            )
        self.assertEqual(ws_miss.exception.code, "blocked_by_plan_review")

        # Claude ExitPlanMode allows ONLY the approved plan text/id, and denies unreviewed Plan B!
        allow_a = evaluate_desktop_plan_hook("claude", {
            "hook_event_name": "PreToolUse", "cwd": str(repo),
            "tool_name": "ExitPlanMode", "tool_input": {"plan": big_plan},
        })
        self.assertEqual(allow_a, {})
        deny_b = evaluate_desktop_plan_hook("claude", {
            "hook_event_name": "PreToolUse", "cwd": str(repo),
            "tool_name": "ExitPlanMode", "tool_input": {"plan": "# Unreviewed Plan B"},
        })
        self.assertEqual(deny_b["hookSpecificOutput"]["permissionDecision"], "deny")
        deny_empty = evaluate_desktop_plan_hook("claude", {
            "hook_event_name": "PreToolUse", "cwd": str(repo), "tool_name": "ExitPlanMode",
        })
        self.assertEqual(deny_empty["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
