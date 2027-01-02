"""Regression tests for historical session dry-run statistical analytics (`--session-dry-run`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli.cli_session_dry_run import classify_turn_with_desktop_hook
from synodx.runtime.adapters.historical_session_transcript_reader import (
    classify_synodx_invocation,
    scan_historical_sessions_for_dry_run,
)
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
from synodx.telemetry.trace.historical_session_dry_run_evaluator import (
    HISTORICAL_SESSION_DRY_RUN_SCHEMA,
    build_historical_session_dry_run_report,
    format_historical_session_dry_run_markdown,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    path.write_text(text, encoding="utf-8")


class HistoricalSessionDryRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.project_root = self.base / "target_repo"
        self.other_root = self.base / "other_repo"
        self.home_dir = self.base / "fake_home"
        self.project_root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(self.project_root), "init", "-q"], check=True, capture_output=True)
        (self.project_root / ".git" / "synodx").mkdir(parents=True, exist_ok=True)
        self.other_root.mkdir(parents=True, exist_ok=True)
        self.now_ts = 1_800_000_000
        self._seed_project_ledgers()
        self._seed_host_sessions()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_project_ledgers(self) -> None:
        bind_testcase_owner_key(self, self.base)
        write_active_test_config(self.project_root, {
            "project_id": "synodx-test",
            "long_horizon_policy": {"max_review_stall_rounds": 2},
            "routine_package_review_policy": {
                "enabled": True,
                "max_write_set_files": 8,
                "min_formal_seats": 1,
            },
        })
        rt_dir = self.project_root / ".git" / "synodx"
        # Live ledger: p3 -> p2 -> p1 (archive) lineage of depth 3 + a routine single-file major plan
        live_ledger = {
            "schema": "plan-cross-review-ledger/1",
            "plans": {
                "plan-002": {
                    "plan_id": "plan-002",
                    "state": "superseded",
                    "supersedes": "plan-001",
                    "superseded_by": "plan-003",
                    "review_scope": "major",
                    "required_seats": ["REVIEW-A", "REVIEW-B"],
                    "anchor": {"write_set": ["synodx/policy/foo.py"]},
                },
                "plan-003": {
                    "plan_id": "plan-003",
                    "task_id": "task-alpha",
                    "state": "changes_requested",
                    "supersedes": "plan-002",
                    "superseded_by": None,
                    "review_scope": "major",
                    "required_seats": ["REVIEW-A", "REVIEW-B"],
                    "anchor": {"write_set": ["docs/notes.md"]},
                    "round2": {
                        "reviews": {
                            "REVIEW-A": {"findings": [{"severity": "blocking", "category": "spec", "summary": "fix x"}]},
                        }
                    },
                },
            },
            "archived_plans": {"plan-001": {"state": "superseded", "superseded_by": "plan-002"}},
        }
        (rt_dir / "plan-cross-review-ledger.json").write_text(
            json.dumps(live_ledger, ensure_ascii=False), encoding="utf-8",
        )
        archive = {
            "schema": "compacted-plan-reviews-archive/1",
            "plans": {
                "plan-001": {
                    "archived_at": self.now_ts - 600,
                    "record_sha256": "0" * 64,
                    "record": {
                        "plan_id": "plan-001",
                        "state": "superseded",
                        "supersedes": None,
                        "superseded_by": "plan-002",
                        "review_scope": "major",
                        "required_seats": ["REVIEW-A", "REVIEW-B"],
                        "anchor": {"write_set": ["tests/test_sample.py"]},
                    },
                }
            },
        }
        (rt_dir / "compacted-plan-reviews-archive.json").write_text(
            json.dumps(archive, ensure_ascii=False), encoding="utf-8",
        )
        record_dispatch_telemetry(
            self.project_root,
            pool="codex-pool",
            model="gpt-6.3-astra",
            role="EXEC-E1",
            ok=True,
            dispatch_id="disp-1",
            attempt_index=1,
            now_ts=self.now_ts - 300,
            project_id="synodx-test",
        )
        record_dispatch_telemetry(
            self.project_root,
            pool="agy-pool",
            model="gemini-4-carbon-high",
            role="REVIEW-1",
            ok=False,
            error_code="audit_workspace_mutated",
            dispatch_id="disp-2",
            attempt_index=1,
            now_ts=self.now_ts - 200,
            project_id="synodx-test",
        )

    def _seed_host_sessions(self) -> None:
        self._seed_codex_sessions()
        self._seed_antigravity_and_claude_sessions()

    def _seed_codex_sessions(self) -> None:
        codex_file = self.home_dir / ".codex" / "sessions" / "2026" / "12" / "30" / "rollout-codex-loop01.jsonl"
        _write_jsonl(codex_file, [
            {"timestamp": "2026-12-30T10:00:00Z", "type": "session_meta",
             "payload": {"session_id": "codex-sess-0001", "cwd": str(self.project_root)}},
            {"timestamp": "2026-12-30T10:00:01Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [
                 {"type": "input_text", "text": "# AGENTS.md instructions for repo\n架构方案双审"},
                 {"type": "input_text", "text": "<environment_context>\ncwd\n</environment_context>"},
             ]}},
            {"timestamp": "2026-12-30T10:00:05Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [
                 {"type": "input_text", "text": "状态的管理实现是否与架构设定一致 SECRET_CODEX_PROMPT_TOKEN"},
             ]}},
            {"timestamp": "2026-12-30T10:00:10Z", "type": "response_item",
             "payload": {"type": "function_call", "name": "mcp__synodx__coop_review_plan",
                         "arguments": json.dumps({"project_root": str(self.project_root)})}},
            {"timestamp": "2026-12-30T10:00:20Z", "type": "response_item",
             "payload": {"type": "function_call", "name": "mcp__synodx__coop_review_working_tree",
                         "arguments": json.dumps({"project_root": str(self.project_root)})}},
            {"timestamp": "2026-12-30T10:00:30Z", "type": "response_item",
             "payload": {"type": "function_call", "name": "exec_command",
                         "arguments": json.dumps({"cmd": "python -m synodx plan-review run --project ."})}},
            {"timestamp": "2026-12-30T10:00:35Z", "type": "response_item",
             "payload": {"type": "custom_tool_call", "name": "apply_patch",
                         "input": "*** Update File: foo.py\n+coop_review_plan\n"}},
            {"timestamp": "2026-12-30T10:00:40Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {"total_token_usage": {
                 "input_tokens": 1200, "output_tokens": 300, "cached_input_tokens": 800,
             }}}},
        ])
        os.utime(codex_file, (self.now_ts - 100, self.now_ts - 100))

        other_codex = self.home_dir / ".codex" / "sessions" / "2026" / "12" / "30" / "rollout-other-ws.jsonl"
        _write_jsonl(other_codex, [
            {"timestamp": "2026-12-30T11:00:00Z", "type": "session_meta",
             "payload": {"session_id": "codex-other-9999", "cwd": str(self.other_root)}},
            {"timestamp": "2026-12-30T11:00:05Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "/plan 设计新系统"}]}},
        ])
        os.utime(other_codex, (self.now_ts - 90, self.now_ts - 90))

    def _seed_antigravity_and_claude_sessions(self) -> None:
        agy_file = (
            self.home_dir / ".gemini" / "antigravity" / "brain"
            / "agy-conv-123456" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        _write_jsonl(agy_file, [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-12-30T12:00:00Z",
             "content": f"Active Workspaces:\n- {self.project_root}\nCommand Working Directory: {self.project_root}"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-12-30T12:00:01Z",
             "content": "The following system message was injected by a PreInvocation hook:\n<system_message>hook</system_message>"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-30T12:00:02Z",
             "content": "<USER_REQUEST>\n不使用synodxm 分析最近所有的无休止审核的问题并检查架构\n</USER_REQUEST>"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-30T12:05:00Z",
             "content": "<USER_REQUEST>\n/plan 设计跨进程状态流架构改造方案\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-30T12:05:10Z",
             "input_tokens": 500, "output_tokens": 120, "cache_read_tokens": 300,
             "tool_calls": [
                 {"name": "call_mcp_tool",
                  "args": {"ServerName": "synodx_synodx", "ToolName": "coop_dispatch_wave", "Arguments": {}}},
                 {"name": "edit_file",
                  "args": {"Path": "foo.py", "Target": "coop_review_plan", "Replacement": "bar"}},
             ]},
        ])
        os.utime(agy_file, (self.now_ts - 80, self.now_ts - 80))

        claude_file = self.home_dir / ".claude" / "projects" / "target" / "claude-sess-77.jsonl"
        _write_jsonl(claude_file, [
            {"timestamp": "2026-12-30T13:00:00Z", "sessionId": "claude-sess-77", "cwd": str(self.project_root),
             "type": "user", "message": {"role": "user", "content": "这个方案不错，我看一下文档"}},
            {"timestamp": "2026-12-30T13:00:10Z", "type": "assistant",
             "message": {"role": "assistant", "usage": {"input_tokens": 200, "output_tokens": 50},
                         "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python -m synodx verify --changed"}}]}},
        ])
        os.utime(claude_file, (self.now_ts - 70, self.now_ts - 70))

        sensitive_claude = self.home_dir / ".claude" / "projects" / "credentials-secret.jsonl"
        _write_jsonl(sensitive_claude, [
            {"timestamp": "2026-12-30T13:00:00Z", "cwd": str(self.project_root), "type": "user", "content": "/plan leaked"},
        ])
        os.utime(sensitive_claude, (self.now_ts - 60, self.now_ts - 60))

    def test_invocation_classifier_ignores_file_edits_and_greps(self) -> None:
        self.assertIsNone(classify_synodx_invocation("edit_file", {"Target": "coop_review_plan"}))
        self.assertIsNone(classify_synodx_invocation("apply_patch", "coop_review_working_tree"))
        self.assertIsNone(classify_synodx_invocation("run_command", {"CommandLine": "rg plan-review synodx/"}))
        self.assertIsNone(classify_synodx_invocation("exec", "python -m synodx plan-review run --help"))
        self.assertEqual(
            classify_synodx_invocation("call_mcp_tool", {"ToolName": '"coop_review_plan"'}),
            "plan_review",
        )
        self.assertEqual(
            classify_synodx_invocation("exec", "await tools.mcp__synodx__coop_review_working_tree({project_root:'.'})"),
            "working_tree_review",
        )
        self.assertEqual(
            classify_synodx_invocation("run_command", {"CommandLine": "python -X utf8 -m synodx dispatch --working-tree-audit"}),
            "working_tree_review",
        )

    def test_end_to_end_dry_run_report_counterfactuals_and_zero_leakage(self) -> None:
        scan_filtered = scan_historical_sessions_for_dry_run(
            self.project_root, home_dir=self.home_dir, window_days=3650, now_ts=self.now_ts,
        )
        self.assertEqual(len(scan_filtered["sessions"]), 3)
        scan_all = scan_historical_sessions_for_dry_run(
            self.project_root, home_dir=self.home_dir, window_days=3650, now_ts=self.now_ts,
            include_all_workspaces=True,
        )
        self.assertEqual(len(scan_all["sessions"]), 4)

        report = build_historical_session_dry_run_report(
            self.project_root,
            turn_classifier_fn=classify_turn_with_desktop_hook,
            home_dir=self.home_dir,
            window_days=3650,
            now_ts=self.now_ts,
        )
        self.assertEqual(report["schema"], HISTORICAL_SESSION_DRY_RUN_SCHEMA)
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["read_only"])

        ht = report["hook_and_turn_replay"]
        self.assertEqual(ht["session_count"], 3)
        # Codex (1 real turn; boilerplate skipped) + Antigravity (2 turns) + Claude (1 turn) = 4 user turns
        self.assertEqual(ht["user_turn_count"], 4)
        # All 4 turns hit legacy broad keywords ("架构", "无休止审核...架构", "/plan ...架构", "方案"),
        # while ONLY the explicit "/plan ..." turn triggers current dual_review!
        self.assertEqual(ht["legacy_broad_hook_triggers"], 4)
        self.assertEqual(ht["current_dual_review_triggers"], 1)
        self.assertEqual(ht["false_positive_reduction_count"], 3)
        self.assertEqual(ht["suppressed_stop_or_diag_turns"], 1)
        self.assertEqual(ht["total_review_invocations"], 3)
        self.assertEqual(ht["total_wave_dispatches"], 1)
        self.assertEqual(ht["review_loop_session_count"], 1)

        pl = report["plan_ledger_counterfactual"]
        self.assertEqual(pl["total_historical_plans"], 3)
        self.assertEqual(pl["archived_plans_included"], 1)
        self.assertEqual(pl["max_lineage_depth"], 3)
        self.assertEqual(pl["lineages_ge_3_rounds"], 1)
        self.assertGreaterEqual(pl["scope_counterfactual"]["regradable_to_routine"], 2)
        self.assertGreater(pl["scope_counterfactual"]["estimated_saved_seat_invocations"], 0)

        tel = report["historical_telemetry"]
        self.assertEqual(tel["total_model_dispatches"], 2)
        self.assertEqual(tel["error_breakdown"].get("audit_workspace_mutated"), 1)

        # Strict privacy invariant: raw prompt text must NEVER appear in JSON or Markdown output
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("SECRET_CODEX_PROMPT_TOKEN", serialized)
        md = format_historical_session_dry_run_markdown(report)
        self.assertIn("Historical Session Dry-Run Report", md)
        self.assertNotIn("SECRET_CODEX_PROMPT_TOKEN", md)

    def test_cli_session_dry_run_json_markdown_and_error_codes(self) -> None:
        repo_cwd = Path(__file__).resolve().parents[1]
        out_json = self.base / "out.json"
        res = subprocess.run(
            [
                sys.executable, "-X", "utf8", "-B", "-m", "synodx",
                "analytics", "--session-dry-run",
                "--project-root", str(self.project_root),
                "--home-dir", str(self.home_dir),
                "--days", "3650",
                "--now-ts", str(self.now_ts),
                "--json",
                "--output", str(out_json),
            ],
            cwd=repo_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
        loaded = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(loaded["schema"], HISTORICAL_SESSION_DRY_RUN_SCHEMA)
        self.assertEqual(loaded["hook_and_turn_replay"]["false_positive_reduction_count"], 3)

        conflict = subprocess.run(
            [
                sys.executable, "-X", "utf8", "-B", "-m", "synodx",
                "analytics", "--session-dry-run", "--report", "--json",
            ],
            cwd=repo_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(conflict.returncode, 2)
        self.assertEqual(json.loads(conflict.stdout)["error_code"], "conflicting_analytics_modes")

        bad_src = subprocess.run(
            [
                sys.executable, "-X", "utf8", "-B", "-m", "synodx",
                "analytics", "--session-dry-run", "--sources", "unknown-ide", "--json",
            ],
            cwd=repo_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(bad_src.returncode, 2)
        self.assertEqual(json.loads(bad_src.stdout)["error_code"], "invalid_session_sources")


if __name__ == "__main__":
    unittest.main()
