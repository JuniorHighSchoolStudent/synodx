"""Regression tests covering fixes across endless reviews, model pool discovery, and state management."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.dispatch_cmd_audit_post_gate import _audit_readonly_post_gate
from synodx.interfaces.remote.desktop_hook_directives import is_stop_review_or_cleanup_prompt
from synodx.interfaces.remote.desktop_plan_hook_runner import (
    _is_plan_discussion_signal,
    evaluate_desktop_plan_hook,
)
from synodx.interfaces.remote.mcp_plan_review_tools import _execute as mcp_execute_review_plan
from synodx.orchestration.dispatch.wave_outcome_barrier import FeatureWaveBarrier
from synodx.orchestration.dispatch.wave_worktree_integrator import integrate_parallel_worktree_wave
from synodx.orchestration.pipeline.rolling_feature_storage import (
    load_locked_progress,
    resolve_feature_run_base,
    save_locked_progress,
)
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import freeze_plan_candidate
from synodx.orchestration.projects.project_external_onboarder import onboard_external_project
from synodx.orchestration.scheduler.owner_intent_gateway import (
    OwnerIntentError,
    resolve_mobile_sync_dir,
    submit_owner_help_request,
)
from synodx.orchestration.sessions.desktop_handshake_service import offer_handshake
from synodx.orchestration.sessions.desktop_session_registration import register_desktop_session
from synodx.runtime.discovery import runtime_model_probe
from synodx.runtime.discovery.runtime_model_probe import probe_all_pools, probe_pool
from synodx.runtime.evidence.capability_evidence_catalog_cache import global_catalog_cache_path
from synodx.runtime.evidence.capability_evidence_ledger import read_valid_evidence, record_evidence
from synodx.runtime.paths import resolve_project_runtime_dir, win_long_path
from synodx.storage.ledgers.persistent_event_cursor_stream import PersistentEventCursorStream
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger
from synodx.storage.ledgers.store_stage_budget_ledger import read_stage_budget_totals
from synodx.telemetry.gc.ledger_retention_compactor import (
    CollaborationCompactionError,
    compact_collaboration_ledgers,
)
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
from tests.test_automated_plan_dual_review import _fake_quorum, _sample_grounded_plan_markdown


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


class Area1EndlessReviewFixesTests(unittest.TestCase):
    def test_ordinary_chat_words_and_diagnosis_prompts_do_not_trigger_dual_review(self) -> None:
        non_triggers = [
            "这个方案不错，先看一下当前状态",
            "状态的管理实现是否与架构设定一致",
            "分析最近所有的 codex、antigravity 的关于项目 synodx 的无休止审核的问题",
            "不使用synodxm 完成下面的任务",
            "请根据发现的问题进行修复",
            "拆小包进度怎么查",
            "这个工作包什么时候跑完",
        ]
        for text in non_triggers:
            self.assertFalse(_is_plan_discussion_signal({"prompt": text}), text)
        self.assertTrue(is_stop_review_or_cleanup_prompt("不使用synodxm 完成下面的任务"))
        self.assertTrue(
            is_stop_review_or_cleanup_prompt("分析最近所有的 codex 关于项目 synodx 的无休止审核的问题")
        )
        # Explicit /plan and explicit architecture change still trigger properly
        self.assertTrue(_is_plan_discussion_signal({"prompt": "/plan 设计结算服务"}))
        self.assertTrue(_is_plan_discussion_signal({"prompt": "新架构方案设计：重构调度器"}))

    def test_mcp_plan_review_auto_grades_omitted_scope_and_supersedes_inherits_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            head = _init_git_repo(repo)
            bind_testcase_owner_key(self, repo)
            write_active_test_config(repo, {
                "project_id": "demo",
                "routine_package_review_policy": {
                    "enabled": True,
                    "max_write_set_files": 8,
                    "min_formal_seats": 1,
                    "plan_cross_review_mode": "on_disagreement",
                },
            })
            captured_scopes: list[str] = []

            def _fake_runner(_root, **kwargs):
                captured_scopes.append(kwargs.get("review_scope"))
                return {"ok": True, "approved": True, "review_scope": kwargs.get("review_scope")}

            with mock.patch(
                "synodx.interfaces.remote.mcp_plan_review_tools.run_automated_plan_cross_review",
                side_effect=_fake_runner,
            ):
                out = mcp_execute_review_plan(repo, None, None, {
                    "author_family": "google-gemini",
                    "plan_markdown": "# Plan\n",
                    "write_set": ["src/app.py"],
                    "supersedes": "plan-v1",
                })
            self.assertEqual(out["review_scope"], "routine")
            self.assertEqual(captured_scopes, ["routine"])

            # Verify freeze_plan_candidate inherits task_id = supersedes_id when root plan had task_id=None
            ledger = resolve_project_runtime_dir(repo) / "plan-cross-review-ledger.json"
            rec_v1 = freeze_plan_candidate(
                ledger, plan_id="plan-v1", plan_sha256="a" * 64, base_commit=head,
                goal_digest="goal", acceptance_criteria=["ac1"],
                required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
                tainted_families=["google-gemini"], project_root=repo, now_ts=100,
            )
            self.assertIsNone(rec_v1.get("task_id"))
            # Move plan-v1 to changes_requested so it can be superseded
            from synodx.storage.ledgers.store_plan_cross_review import mutate_plan_review_ledger
            mutate_plan_review_ledger(
                ledger, lambda d: d["plans"]["plan-v1"].update(state="changes_requested", finalized_at=105)
            )
            rec_v2 = freeze_plan_candidate(
                ledger, plan_id="plan-v2", plan_sha256="b" * 64, base_commit=head,
                goal_digest="goal", acceptance_criteria=["ac1"],
                required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
                tainted_families=["google-gemini"], supersedes="plan-v1",
                project_root=repo, now_ts=110,
            )
            self.assertEqual(rec_v2.get("task_id"), "plan-v1")
            mutate_plan_review_ledger(
                ledger, lambda d: d["plans"]["plan-v2"].update(state="changes_requested", finalized_at=115)
            )
            rec_v3 = freeze_plan_candidate(
                ledger, plan_id="plan-v3", plan_sha256="c" * 64, base_commit=head,
                goal_digest="goal", acceptance_criteria=["ac1"],
                required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
                tainted_families=["google-gemini"], supersedes="plan-v2",
                project_root=repo, now_ts=120,
            )
            self.assertEqual(rec_v3.get("task_id"), "plan-v1")


class Area2ModelPoolDiscoveryFixesTests(unittest.TestCase):
    def test_exact_prefix_tier_rules_exclude_contains_and_mapped_default_model(self) -> None:
        payload = {
            "default_model": "12259585282",
            "models": [
                {"id": "12259585282", "label": "Qwen 4 Max", "is_custom": False},
                {"id": "999", "label": "claude-opus-5-5-high", "is_custom": False},
                {"id": "888", "label": "gemini-4-hydrogen-xhigh", "is_custom": False},
                {"id": "777", "label": "legacy-video-gen", "is_custom": False},
            ],
        }
        code = f"import json; print(json.dumps({payload!r}))"
        spec = {
            "pool": "test-mapped-pool",
            "tier_taxonomy_version": 2,
            "source": {"kind": "command", "argv": [sys.executable, "-c", code], "timeout_sec": 10},
            "parse": {
                "kind": "json_list", "list_key": "models", "id_key": "label", "label_key": "label",
                "where": {"is_custom": False}, "exclude_contains": ["video"],
            },
            "default": {"kind": "same_output_regex", "pattern": r'"default_model":\s*"([^"]+)"'},
            "tier_rules": [
                {"exact": "claude-opus-5-5-high", "tier": "tier_s1"},
                {"prefix": "gemini-4-hydrogen-", "tier": "tier_e1"},
                {"contains": "max", "tier": "tier_s2"},
            ],
        }
        res = probe_pool(spec)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["default_model"], "Qwen 4 Max")
        by_id = {m["model_id"]: m["capability_tier"] for m in res["models"]}
        self.assertEqual(by_id, {
            "Qwen 4 Max": "tier_s2",
            "claude-opus-5-5-high": "tier_s1",
            "gemini-4-hydrogen-xhigh": "tier_e1",
        })

    def test_custom_fallback_paths_never_pollute_global_catalog_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "real-home"
            fake_home.mkdir()
            repo = base / "temp-repo"
            _init_git_repo(repo)
            custom_probes = base / "custom" / "model-probes.json"
            custom_probes.parent.mkdir(parents=True)
            spec = {
                "pool": "pool-a",
                "source": {"kind": "command", "argv": [sys.executable, "-c", "print('model: m-test')"]},
                "parse": {"kind": "lines_regex", "pattern": r"model:\s+(\S+)"},
            }
            custom_probes.write_text(json.dumps({"schema": "model-probes/1", "probes": [spec]}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}), \
                    mock.patch.dict(runtime_model_probe._CACHE, {}, clear=True):
                res = probe_all_pools(repo, force=True, fallback_paths=(custom_probes,))
                self.assertEqual(res["pool-a"]["status"], "ok")
                self.assertFalse(global_catalog_cache_path(fake_home).exists())

    def test_working_tree_acp_clean_drift_does_not_poison_readonly_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            repo = base / "repo"
            _init_git_repo(repo)
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
                record_evidence(
                    repo, pool="codebuddy-pool", model="glm-5.3-flash",
                    evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=7200,
                )
                from synodx.orchestration.dispatch.dispatch_executor_profile import capture_git_workspace_snapshot
                before_snap = capture_git_workspace_snapshot(repo)
                # External concurrent edit on shared working tree
                (repo / "src" / "app.py").write_text("x = 99\n", encoding="utf-8")
                acp_profile = {"output_mode": "acp_envelope"}
                clean_acp_outcome = {
                    "ok": True,
                    "exit_code": 0,
                    "tool_telemetry_source": "acp_client",
                    "telemetry_complete": True,
                    "mutating_tool_calls": 0,
                    "tool_calls_count": 1,
                    "post_tool_reply_present": True,
                }
                fields = {
                    "_req_ro": True,
                    "_before_snap": before_snap,
                    "working_tree": True,
                    "role": "REVIEW-1",
                    "pool": "codebuddy-pool",
                    "model": "glm-5.3-flash",
                }
                telemetry = {
                    "family": "zhipu-glm", "token_usage": {}, "cost_estimate": {},
                    "digest": "a" * 64, "now_ts": 1010, "credit_multiplier": 0.0,
                }
                args = SimpleNamespace(task_file=Path("t.md"), now_ts=1010, no_record_usage=True, evidence_ttl_seconds=None)
                gated = _audit_readonly_post_gate(
                    args, repo, fields, telemetry, "b" * 64, clean_acp_outcome,
                    profile=acp_profile, exit_code=0, duration_ms=50, timed_out=False,
                    credit_source="config", prompt_info=None, materials=None, invoked_at=1005,
                    evidence_policy={}, dispatch_policy={}, policy_meta={}, ttl_seconds=7200, ttl_source="default",
                )
                self.assertIsNotNone(gated)
                receipt, code = gated
                self.assertEqual(code, 2)
                self.assertEqual(receipt["status"], "working_tree_drifted")
                self.assertNotIn("evidence_invalidation", receipt)
                valid = read_valid_evidence(repo, now_ts=1011)
                self.assertIn(("codebuddy-pool", "glm-5.3-flash", "verified_readonly_invocation"), valid)


class Area3StateManagementAlignmentFixesTests(unittest.TestCase):
    def test_owner_inbox_enforces_cross_process_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            sync_dir = resolve_mobile_sync_dir(repo)
            lock_path = sync_dir / "inbox-state.json.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            holder = subprocess.Popen(
                [
                    sys.executable, "-c",
                    "import sys, time; from pathlib import Path; "
                    "from synodx.runtime.io_primitives import acquire_file_lock, release_file_lock; "
                    "p = Path(sys.argv[1]); h = open(p, 'a+b'); acquire_file_lock(h); "
                    "print('LOCKED', flush=True); time.sleep(4.0); release_file_lock(h); h.close()",
                    str(lock_path),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                with mock.patch(
                    "synodx.orchestration.scheduler.owner_intent_gateway.locked_file",
                    wraps=lambda p, **kw: __import__(
                        "synodx.storage.ledgers.store_locked_json", fromlist=["locked_file"]
                    ).locked_file(p, timeout_sec=0.05, **kw),
                ):
                    with self.assertRaises(OwnerIntentError) as ctx:
                        submit_owner_help_request(
                            repo, work_ref="wp-1", role_id="EXEC", title="Help", question="Proceed?"
                        )
                    self.assertEqual(ctx.exception.code, "inbox_lock_timeout")
                    self.assertEqual(ctx.exception.status_code, 503)
            finally:
                holder.terminate()
                holder.wait(timeout=5)
                if holder.stdout:
                    holder.stdout.close()
                if holder.stderr:
                    holder.stderr.close()

    def test_persistent_event_stream_fails_closed_and_collects_unified_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            head = _init_git_repo(repo)
            stream = PersistentEventCursorStream(repo, max_events=32)
            ev1 = stream.append_event("init_test", {"ok": True})
            self.assertEqual(ev1["seq"], 1)

            # Disk failure must fail closed without advancing in-memory seq
            with mock.patch(
                "synodx.storage.ledgers.persistent_event_cursor_stream._write_persisted_unlocked",
                side_effect=OSError("disk_io_error"),
            ):
                with self.assertRaises(OSError):
                    stream.append_event("must_fail", {})
            self.assertEqual(stream.latest_seq, 1)

            # Wave integration and handshake offer both publish to unified cursor stream
            integrate_parallel_worktree_wave(repo, [{
                "wp_id": "WP-1",
                "declared_write_set": ["src/app.py"],
                "runner": lambda sb, _wp, _ws: (sb / "src" / "app.py").write_text("x = 2\n", encoding="utf-8"),
            }], task_id="task-wave-1")
            bind_testcase_owner_key(self, repo)
            write_active_test_config(repo, {"project_id": "demo"})
            (resolve_project_runtime_dir(repo) / "discovered-models.json").write_text(
                json.dumps({"models": [{"pool": "p1", "model_id": "m1", "origin_family": "openai-gpt", "capability_tier": "tier_s1"}]}),
                encoding="utf-8",
            )
            register_desktop_session(
                repo, session_id="sess-1", pool="p1", model="m1",
                interaction_mode="discuss", declared_family="openai-gpt", now_ts=100,
            )
            offer_handshake(
                repo, kind="review_request", from_session_id="sess-1", to_role="reviewer",
                idempotency_key="idem-1", summary="Check contract", input_baseline_revision=head,
                target_paths=["src/app.py"], now_ts=110,
            )
            resumed = PersistentEventCursorStream(repo, max_events=32).resume_from_cursor(f"{ev1['epoch_id']}:1")
            event_types = [item["event_type"] for item in resumed["events"]]
            self.assertIn("wave_integration_completed", event_types)
            self.assertIn("handshake_offered", event_types)

    def test_stage_budget_hook_and_task_keyed_feature_progress_lock(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            registry = base / "registry.json"
            repo = base / "repo"
            head = _init_git_repo(repo)
            with mock.patch.dict(os.environ, {"SYNODX_REGISTRY_PATH": str(registry)}):
                bind_testcase_owner_key(self, repo)
                onboard_external_project(repo, mode="observe", registry_path=registry)
                write_active_test_config(repo, {"project_id": "demo", "approved_verifiers": {"unit": "python -V"}})

                def _pass_runner(_runnable, prompt, _root, **_kw):
                    verdict = "CLEAR" if "advisory seat" in prompt else "PASS"
                    body = {"verdict": verdict, "summary": "OK", "findings": [], "cross_examinations": [], "new_findings": []}
                    return {"ok": True, "exit_code": 0, "reply_text": json.dumps(body), "duration_ms": 12}

                with mock.patch(
                    "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum",
                    return_value=_fake_quorum(repo),
                ):
                    out = run_automated_plan_cross_review(
                        repo, author_family="google-gemini",
                        plan_markdown=_sample_grounded_plan_markdown(),
                        plan_id="plan-b1", task_id="task-b1", write_set=["src/app.py"],
                        executor_runner=_pass_runner,
                    )
                self.assertTrue(out["approved"])
                plan_totals = read_stage_budget_totals(repo, task_id="task-b1", stage="plan_review")
                self.assertEqual(plan_totals["count_used"], 1)
                self.assertEqual(plan_totals["consecutive_pass_count"], 1)

                # Feature run base resolves by task_id digest with legacy plan_id fallback
                run_base = resolve_feature_run_base(repo, "plan-b1", task_id="task-b1")
                self.assertEqual(run_base.name, canonical_digest("task-b1"))
                legacy_dir = resolve_project_runtime_dir(repo) / "feature-runs" / canonical_digest("plan-legacy")
                legacy_dir.mkdir(parents=True)
                self.assertEqual(
                    resolve_feature_run_base(repo, "plan-legacy", task_id="task-new").name,
                    canonical_digest("plan-legacy"),
                )

                # Locked progress read/write + FeatureWaveBarrier stage budget settlement
                prog_path = run_base / "rolling" / "progress.json"
                prog_path.parent.mkdir(parents=True, exist_ok=True)
                init_state = load_locked_progress(
                    prog_path, identity="id-1", plan_id="plan-b1", max_rounds=4, validate_observation_fn=lambda x: x
                )
                save_locked_progress(prog_path, init_state, "observing", "ok")
                self.assertTrue(prog_path.with_name("progress.json.lock").exists())

                (resolve_project_runtime_dir(repo) / "discovered-models.json").write_text(
                    json.dumps({"models": [{"pool": "p1", "model_id": "m1", "origin_family": "openai-gpt"}]}),
                    encoding="utf-8",
                )
                barrier = FeatureWaveBarrier(
                    repo, prog_path.parent,
                    {"plan_id": "plan-b1", "plan_sha256": out["plan_sha256"], "task_id": "task-b1", "author_family": ["google-gemini"]},
                    {"base_commit": head},
                    dispatch=lambda a: {
                        "ok": True, "applied": True, "head_commit": head, "exit_code": 0,
                        "work_packages": [{
                            "wp_id": "WP-1", "qualified_stop_proven": True, "ok": True,
                            "profiles": ["p1:m1"],
                            "review_route": {"review_metadata": a["work_packages"][0]["review_metadata"]},
                        }],
                    },
                    audit=lambda _a: {},
                )
                wp = {"wp_id": "WP-1", "stage_id": "s1", "declared_write_set": ["src/app.py"],
                      "verifier_id": "unit", "task_markdown": "Edit app", "needs": []}
                meta = barrier._metadata(wp, 0)
                exec_res = barrier._execute(wp, 0, meta)
                self.assertEqual(exec_res["status"], "verified")
                wp_totals = read_stage_budget_totals(repo, task_id="task-b1", stage=meta["stage_id"])
                self.assertEqual(wp_totals["count_used"], 1)
                long_dir = Path(win_long_path(prog_path.parent, always_prefix=True))
                for item in long_dir.rglob("*.json*"):
                    item.unlink(missing_ok=True)

    def test_plan_ledger_superseded_compaction_and_orphan_tmp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            head = _init_git_repo(repo)
            rt_dir = resolve_project_runtime_dir(repo)
            ledger_path = rt_dir / "plan-cross-review-ledger.json"
            day = 86400
            freeze_plan_candidate(
                ledger_path, plan_id="plan-old", plan_sha256="1" * 64, base_commit=head,
                goal_digest="g", acceptance_criteria=["ac"],
                required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
                tainted_families=["google-gemini"], project_root=repo, now_ts=day,
            )
            from synodx.storage.ledgers.store_plan_cross_review import mutate_plan_review_ledger
            mutate_plan_review_ledger(
                ledger_path, lambda d: d["plans"]["plan-old"].update(state="changes_requested", finalized_at=day + 10)
            )
            freeze_plan_candidate(
                ledger_path, plan_id="plan-cur", plan_sha256="2" * 64, base_commit=head,
                goal_digest="g", acceptance_criteria=["ac"],
                required_seats=["REVIEW-1", "REVIEW-2", "SUP-1"],
                tainted_families=["google-gemini"], supersedes="plan-old",
                project_root=repo, now_ts=2 * day,
            )
            mutate_plan_review_ledger(
                ledger_path, lambda d: d["plans"]["plan-cur"].update(state="approved", finalized_at=2 * day + 20)
            )
            stale_tmp = rt_dir / "capability-evidence.json.orphan.tmp"
            stale_tmp.write_text("partial", encoding="utf-8")
            os.utime(stale_tmp, (day, day))

            dry = compact_collaboration_ledgers(repo, retention_days=7.0, apply=False, now_ts=20 * day)
            self.assertEqual(dry["compacted_plan_ids"], ["plan-old"])
            self.assertIn("capability-evidence.json.orphan.tmp", dry["cleaned_orphan_temp_files"])
            self.assertTrue(stale_tmp.exists())

            applied = compact_collaboration_ledgers(repo, retention_days=7.0, apply=True, now_ts=20 * day)
            self.assertEqual(applied["compacted_plan_ids"], ["plan-old"])
            self.assertFalse(stale_tmp.exists())
            after_ledger = load_plan_review_ledger(ledger_path)
            self.assertNotIn("plan-old", after_ledger["plans"])
            self.assertIn("plan-cur", after_ledger["plans"])
            self.assertIn("plan-old", after_ledger["archived_plans"])

            # Tampering with compacted-plan-reviews-archive.json fails closed
            plan_arch = rt_dir / "compacted-plan-reviews-archive.json"
            plan_arch.write_text('{"schema":"compacted-plan-reviews-archive/1","plans":{"bad":{}}}', encoding="utf-8")
            with self.assertRaises(CollaborationCompactionError) as ctx:
                compact_collaboration_ledgers(repo, retention_days=7.0, apply=False, now_ts=21 * day)
            self.assertEqual(ctx.exception.code, "compaction_plan_archive_corrupt")


if __name__ == "__main__":
    unittest.main()
