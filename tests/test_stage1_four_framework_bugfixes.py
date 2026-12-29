"""Regression tests for Stage 1 four SynodX framework bug fixes (Bugs 1-4)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch import dispatch_probe as probe_mod
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot,
    compute_executor_fingerprint,
)
from synodx.orchestration.dispatch.dispatch_probe import probe_one
from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    run_automated_plan_cross_review,
)
from synodx.orchestration.projects.project_external_onboarder import onboard_external_project
from synodx.runtime.discovery import runtime_model_probe
from synodx.runtime.discovery.runtime_model_probe import load_probe_specs, probe_all_pools
from synodx.runtime.evidence.capability_evidence_catalog_cache import (
    SCHEMA_V2,
    catalog_cache_path,
    global_catalog_cache_path,
    load_catalog_cache,
    load_sharded_catalog_cache,
    save_sharded_catalog_cache,
    spec_digest,
)
from synodx.runtime.evidence.capability_evidence_ledger import (
    detect_quota_or_billing_fault,
    invalidate_from_outcome,
    read_valid_evidence,
    record_evidence,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    DEFAULT_DISPATCH_FAILURE_INVALIDATION,
    resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_known_quota,
    save_synced_project_matrix,
)
from tests.test_automated_plan_dual_review import _fake_quorum, _sample_grounded_plan_markdown
from tests.test_readonly_repo_tool_access import _enforced_acp_profile


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


class Bug1CatalogNegativeShardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self._env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_negative_probe_results_never_clobber_healthy_shards_or_cache_24h(self) -> None:
        repo = self.base / "repo"
        _init_git_repo(repo)
        specs = [
            {"pool": "grok-pool", "source": {"kind": "command", "argv": ["grok"]}, "parse": {"kind": "lines_regex"}},
            {"pool": "codex-pool", "source": {"kind": "command", "argv": ["codex"]}, "parse": {"kind": "lines_regex"}},
        ]
        healthy = {
            "grok-pool": {"pool": "grok-pool", "status": "ok", "models": [{"model_id": "grok-4.7"}]},
            "codex-pool": {"pool": "codex-pool", "status": "ok", "models": [{"model_id": "gpt-6.3-astra"}]},
        }
        self.assertTrue(save_sharded_catalog_cache(repo, specs=specs, results=healthy, now=1000.0))

        for bad_status in ("timeout", "failed", "executable_not_found", "no_models"):
            with self.subTest(status=bad_status):
                self.assertTrue(
                    save_sharded_catalog_cache(
                        repo,
                        specs=specs,
                        results={"grok-pool": {"pool": "grok-pool", "status": bad_status, "models": []}},
                        now=1100.0,
                    )
                )
                loaded = load_sharded_catalog_cache(repo, specs=specs, ttl_sec=86400, now=1200.0)
                self.assertEqual(loaded["grok-pool"]["status"], "ok")
                self.assertEqual(loaded["grok-pool"]["models"], [{"model_id": "grok-4.7"}])
                global_loaded = load_catalog_cache(repo, specs=specs, ttl_sec=86400, now=1200.0)
                self.assertIsNotNone(global_loaded)
                self.assertEqual(global_loaded["grok-pool"]["status"], "ok")

    def test_preexisting_poisoned_timeout_shard_ignored_and_auto_reprobed(self) -> None:
        repo = self.base / "repo-reprobe"
        _init_git_repo(repo)
        spec_file = repo / ".git" / "synodx" / "model-probes.json"
        spec_file.parent.mkdir(parents=True, exist_ok=True)
        spec = {
            "pool": "grok-pool",
            "source": {"kind": "command", "argv": [sys.executable, "-c", "print('model: grok-4.7')"]},
            "parse": {"kind": "lines_regex", "pattern": r"model:\s+(\S+)"},
        }
        spec_file.write_text(json.dumps({"schema": "model-probes/1", "probes": [spec]}), encoding="utf-8")
        loaded_specs = load_probe_specs(repo)
        poisoned_payload = {
            "schema": SCHEMA_V2,
            "cached_at_epoch": 1000.0,
            "pools": {
                "grok-pool": {
                    "spec_sha256": spec_digest(loaded_specs[0]),
                    "cached_at_epoch": 9999999999.0,
                    "result": {"pool": "grok-pool", "status": "timeout", "models": []},
                }
            },
        }
        catalog_cache_path(repo).write_text(json.dumps(poisoned_payload), encoding="utf-8")
        global_catalog_cache_path(self.home).parent.mkdir(parents=True, exist_ok=True)
        global_catalog_cache_path(self.home).write_text(json.dumps(poisoned_payload), encoding="utf-8")

        self.assertEqual(load_sharded_catalog_cache(repo, specs=loaded_specs, ttl_sec=86400, now=1000.0), {})
        calls = []

        def flaky_probe(s):
            calls.append(s["pool"])
            if len(calls) == 1:
                return {"pool": s["pool"], "status": "timeout", "error": "timeout", "models": [], "default_model": None}
            return {"pool": s["pool"], "status": "ok", "error": None, "models": [{"model_id": "grok-4.7"}], "default_model": "grok-4.7"}

        with mock.patch.dict(runtime_model_probe._CACHE, {}, clear=True), \
                mock.patch.object(runtime_model_probe, "probe_pool", side_effect=flaky_probe):
            first = probe_all_pools(repo)
            self.assertEqual(first["grok-pool"]["status"], "timeout")
            # Second call is NOT stuck on 24h cache; it automatically reprobes and heals the shard!
            second = probe_all_pools(repo)
            self.assertEqual(second["grok-pool"]["status"], "ok")
            self.assertEqual(second["grok-pool"]["models"], [{"model_id": "grok-4.7"}])
            self.assertEqual(len(calls), 2)


class Bug2ReadonlyProbeIsolatedSandboxSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self._env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_concurrent_host_repo_mutations_do_not_false_kill_readonly_probe(self) -> None:
        host_repo = self.base / "big-host-repo"
        _init_git_repo(host_repo)
        entry = _enforced_acp_profile(self.base / "acp-prof")
        policy = with_dispatch_evidence_defaults(resolve_evidence_policy({}))[0]
        record_evidence(
            host_repo, pool="pool-a", model="model-a",
            evidence_tier="verified_isolated_write", now_ts=1000, ttl_seconds=7200,
        )

        snapshot_targets: list[Path] = []
        real_snapshot = capture_git_workspace_snapshot

        def tracking_snapshot(repo_root, **kwargs):
            snapshot_targets.append(Path(repo_root).resolve())
            return real_snapshot(repo_root, **kwargs)

        def concurrent_host_mutating_runner(_view, _prompt, ws_dir, _policy, **_kw):
            # Simulate a sibling session concurrently modifying tracked & untracked files in host_repo!
            (host_repo / "README.md").write_text("modified by concurrent sibling session!\n", encoding="utf-8")
            (host_repo / "sibling_new_file.py").write_text("x = 42\n", encoding="utf-8")
            canary = (Path(ws_dir) / "coop_readonly_canary.txt").read_text(encoding="utf-8")
            return {
                "ok": True,
                "reply_text": canary,
                "mutating_tool_calls": 0,
                "denied_mutating_tool_calls": 1,
                "denied_sensitive_read_calls": 2,
                "denied_sensitive_paths": [".env"],
                "denied_outside_paths": ["../outside_secret.env"],
            }

        item = {
            "pool": "pool-a", "model": "model-a",
            "evidence_tier": "verified_readonly_invocation", "now_ts": 1100,
        }
        with mock.patch.object(probe_mod, "_run", side_effect=concurrent_host_mutating_runner), \
                mock.patch.object(probe_mod, "_capture_probe_snapshot", side_effect=tracking_snapshot):
            res = probe_one(item, executors=[entry], project_root=host_repo, evidence_policy=policy, ttl_seconds=3600)

        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["failure_reason"])
        self.assertEqual(len(snapshot_targets), 2)
        for snap_root in snapshot_targets:
            self.assertNotEqual(snap_root, host_repo.resolve())
        valid = read_valid_evidence(host_repo, now_ts=1101)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)
        self.assertEqual(
            valid[("pool-a", "model-a", "verified_readonly_invocation")]["executor_fingerprint"],
            compute_executor_fingerprint(entry, mode="ask"),
        )


class Bug3CodexStderrSourceLiteralQuotaExemptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_codex_exec_source_literal_echo_and_timeout_do_not_trigger_insufficient_quota(self) -> None:
        pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        save_synced_project_matrix(
            self.root, project_id="quant-proj", config_digest="a" * 64,
            pools={"codex-chatgpt-pool": {"pool": "codex-chatgpt-pool", "enabled": True}},
            models={"codex-chatgpt-pool:gpt-6.3-astra": {
                "pool": "codex-chatgpt-pool", "model_id": "gpt-6.3-astra", "quota_exhausted": False,
            }},
            now_ts=900,
        )
        for tier in ("verified_readonly_invocation", "verified_isolated_write"):
            record_evidence(
                self.root, pool="codex-chatgpt-pool", model="gpt-6.3-astra",
                evidence_tier=tier, now_ts=900, ttl_seconds=7200, sync_global=False,
            )
        codex_stderr = (
            '[2026-12-29T14:01:02Z] exec powershell.exe -Command "Get-Content core_modules/agents/protocol/runtime_bridge.py" in D:\\quant\\trading_system\n'
            '[2026-12-29T14:01:03Z] powershell.exe -Command "Get-Content core_modules/agents/protocol/runtime_bridge.py" succeeded in 41ms:\n'
            'HARD_QUOTA_ERROR_CODES: frozenset[str] = frozenset({\n'
            '    "insufficient_quota",\n'
            '    "credit_balance_too_low",  # hard billing stop\n'
            '    "payment_required",\n'
            '})\n'
            '[2026-12-29T14:01:05Z] thinking\n'
            'The constant `HARD_QUOTA_ERROR_CODES` includes `insufficient_quota` and `payment_required`.\n'
        )
        empty_file = self.root / "empty.txt"
        empty_file.write_text("", encoding="utf-8")

        # 1) Watchdog timeout kill with echoed source literal in stderr must NOT mark insufficient_quota!
        timeout_out = _outcome(
            "timeout", -1, "", codex_stderr + "\ninsufficient_quota echoed just before kill\n",
            180000, True, True, "wall_timeout_exceeded", "process_activity", True, 0.2,
            {"output_mode": "stdout"}, empty_file,
        )
        self.assertIsNone(detect_quota_or_billing_fault(timeout_out))
        inv_to = _invalidate_evidence(
            pol, {"pool": "codex-chatgpt-pool", "model_id": "gpt-6.3-astra"},
            timeout_out, self.root, now_ts=1000, invalidation_tier="verified_readonly_invocation",
        )
        self.assertIsNone(inv_to)
        self.assertIs(load_project_known_quota(self.root)[("codex-chatgpt-pool", "gpt-6.3-astra")]["quota_exhausted"], False)

        # 2) Non-timeout exit_code=1 with codex tool-echoed source literal must degrade to exit_1 (single tier), NOT insufficient_quota!
        exit1_out = _outcome(
            None, 1, "", codex_stderr, 4200, False, True, None, "process_activity", False, 0.1,
            {"output_mode": "stdout"}, empty_file,
        )
        self.assertIsNone(detect_quota_or_billing_fault(exit1_out))
        inv_e1 = invalidate_from_outcome(
            self.root, pool="codex-chatgpt-pool", model="gpt-6.3-astra",
            outcome=exit1_out, policy={"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION},
            now_ts=1010, evidence_tier="verified_readonly_invocation",
        )
        self.assertEqual(inv_e1["reason"], "failure:exit_1")
        self.assertIn(
            ("codex-chatgpt-pool", "gpt-6.3-astra", "verified_isolated_write"),
            read_valid_evidence(self.root, now_ts=1011, include_global=False),
        )

        # 3) Real API error frame after tool echo STILL triggers insufficient_quota on non-timeout exit!
        real_quota_out = _outcome(
            None, 1, "", codex_stderr + '\nERROR: {"error":{"type":"insufficient_quota","code":"insufficient_quota","message":"You exceeded your current quota"}}\n',
            1200, False, True, None, "process_activity", False, 0.1,
            {"output_mode": "stdout"}, empty_file,
        )
        self.assertEqual(detect_quota_or_billing_fault(real_quota_out), "insufficient_quota")


class Bug4PlanReviewProgressAndSupersedesConvergenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.registry = self.base / "onboarded-projects.json"
        self._env = mock.patch.dict(os.environ, {"SYNODX_REGISTRY_PATH": str(self.registry)})
        self._env.start()
        self.addCleanup(self._env.stop)

    @staticmethod
    def _blocking_v1_runner(runnable, prompt, _root, **_kw):
        model = runnable.get("resolved_model")
        if "advisory seat" in prompt:
            body = {"verdict": "CLEAR", "summary": "ok", "findings": []}
        elif "Round 1 Blind Review Task" in prompt:
            if model == "gpt-6.3-astra":
                body = {
                    "verdict": "CHANGES_REQUESTED",
                    "summary": "Missing AGENT trust guard",
                    "findings": [{
                        "finding_id": "B1", "severity": "Blocker", "category": "security",
                        "claim": "AGENT principal can spoof INTERNAL_AUTHORED trust_class",
                        "evidence": "skill_binding_bridge",
                        "suggested_fix": "Reject PrincipalRefKind.AGENT with SKILL_TRUST_CLASS_DENIED",
                    }],
                }
            else:
                body = {
                    "verdict": "CHANGES_REQUESTED",
                    "summary": "Retracted later",
                    "findings": [{
                        "finding_id": "M1", "severity": "Major", "category": "architecture",
                        "claim": "Temporary question retracted in R2",
                        "evidence": "sec 2", "suggested_fix": "Clarify",
                    }],
                }
        elif model == "gpt-6.3-astra":
            body = {
                "verdict": "CHANGES_REQUESTED", "summary": "Blocker B1 remains open",
                "cross_examinations": [], "retracted_finding_ids": [], "new_findings": [],
            }
        else:
            body = {
                "verdict": "PASS", "summary": "Retracted own R1 M1",
                "cross_examinations": [], "retracted_finding_ids": ["SUP-1-R1-M1"], "new_findings": [],
            }
        return {"ok": True, "exit_code": 0, "reply_text": json.dumps(body), "duration_ms": 25}

    def test_stderr_progress_and_supersedes_open_finding_injection(self) -> None:
        repo = self.base / "plan-conv-repo"
        _init_git_repo(repo)
        onboard_external_project(repo, mode="observe", registry_path=self.registry)
        stderr_v1, stdout_v1 = io.StringIO(), io.StringIO()
        patch_target = "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum"
        with mock.patch(patch_target, return_value=_fake_quorum(repo)), \
                contextlib.redirect_stderr(stderr_v1), contextlib.redirect_stdout(stdout_v1):
            v1_out = run_automated_plan_cross_review(
                repo, author_family="google-gemini",
                plan_markdown=_sample_grounded_plan_markdown(),
                plan_id="plan-v1", executor_runner=self._blocking_v1_runner,
            )
        self.assertEqual(v1_out["state"], "changes_requested")
        self.assertEqual(stdout_v1.getvalue(), "")
        progress_v1 = stderr_v1.getvalue()
        for token in (
            "[plan-review] plan_id=plan-v1 quorum allocated",
            "[R1] start REVIEW-1", "[R1] done REVIEW-1",
            "[R1] sealed bundle=", "[R2] done SUP-1",
            "finalized plan_id=plan-v1 state=changes_requested",
        ):
            self.assertIn(token, progress_v1)

        captured_prompts: list[str] = []

        def v2_runner(_runnable, prompt, _root, **_kw):
            captured_prompts.append(prompt)
            verdict = "CLEAR" if "advisory seat" in prompt else "PASS"
            body = {"verdict": verdict, "summary": "Closed", "findings": [],
                    "cross_examinations": [], "new_findings": []}
            return {"ok": True, "exit_code": 0, "reply_text": json.dumps(body), "duration_ms": 15}

        stderr_v2 = io.StringIO()
        with mock.patch(patch_target, return_value=_fake_quorum(repo)), contextlib.redirect_stderr(stderr_v2):
            v2_out = run_automated_plan_cross_review(
                repo, author_family="google-gemini",
                plan_markdown=_sample_grounded_plan_markdown() + "\n3. Enforce SKILL_TRUST_CLASS_DENIED for AGENT.\n",
                plan_id="plan-v2", supersedes="plan-v1", executor_runner=v2_runner,
            )
        self.assertTrue(v2_out["approved"])
        self.assertIn("supersedes=plan-v1(open=1)", stderr_v2.getvalue())
        self.assertTrue(captured_prompts)
        for p in captured_prompts:
            self.assertIn("Incremental Convergence Context (Supersedes `plan-v1`)", p)
            self.assertIn("Anti-Scope-Creep Mandate", p)
            self.assertIn("REVIEW-1-R1-B1", p)
            self.assertNotIn("SUP-1-R1-M1", p)


if __name__ == "__main__":
    unittest.main()
