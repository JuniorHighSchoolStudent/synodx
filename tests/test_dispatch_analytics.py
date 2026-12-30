"""Unit tests for synodx.storage.analytics.dispatch_analytics."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from synodx.interfaces.cli import cli, dispatch_command
from synodx.runtime.discovery import runtime_model_probe
from synodx.telemetry.trace import trace_lane_registry
from synodx.policy.routing.cost_quota_policy import COST_QUOTA_POLICY_SCHEMA, PRICING_CATALOG_SCHEMA, PUBLIC_PRIOR_SCHEMA
from synodx.storage.analytics.dispatch_analytics import DISPATCH_ANALYTICS_SCHEMA, DISPATCH_TELEMETRY_SCHEMA, FILTER_SOURCE_KINDS, RECORD_SOURCE_KINDS, _known_free_share, _reduce_slice_task_status, _slice_group_wall_duration_ms, build_execution_cost_report, decode_utf8_head_strict, extract_markdown_heading_from_head, finalize_dispatch_telemetry_task, format_analytics_text, format_execution_cost_report_markdown, load_dispatch_telemetry, normalize_telemetry_timestamps, parse_plan_wp_titles, percentile, read_dispatch_telemetry_records, record_dispatch_telemetry, resolve_dispatch_telemetry_path, resolve_local_pricing_context, resolve_telemetry_project_id, sanitize_semantic_title, summarize_dispatch_analytics
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_cost_quota_observability
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import resolve_turn_executors_path
from synodx.orchestration.mobile.mobile_task_turn_store import cancel_task_turn, create_task_turn, get_task_turn


class DispatchAnalyticsTests(unittest.TestCase):
    def test_resolve_path_conventions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                resolve_dispatch_telemetry_path(root),
                root / ".synodx" / "dispatch-telemetry.jsonl",
            )
            (root / ".git").mkdir()
            self.assertEqual(
                resolve_dispatch_telemetry_path(root),
                root / ".git" / "synodx" / "dispatch-telemetry.jsonl",
            )
            self.assertEqual(
                resolve_dispatch_telemetry_path(root, state_dir=root / "custom"),
                root / "custom" / "dispatch-telemetry.jsonl",
            )
            explicit = root / "explicit.jsonl"
            self.assertEqual(
                resolve_dispatch_telemetry_path(root, telemetry_path=explicit),
                explicit,
            )

    def test_linked_worktree_resolves_shared_runtime_dir(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = root / "main"
            wt = root / "wt"
            subprocess.run(["git", "init", str(main_repo)], check=True, capture_output=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(main_repo),
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "init",
                ],
                check=True,
                capture_output=True,
            )
            try:
                subprocess.run(
                    ["git", "-C", str(main_repo), "worktree", "add", "--detach", str(wt)],
                    check=True,
                    capture_output=True,
                )
                self.assertTrue((wt / ".git").is_file())
                expected_dir = (main_repo / ".git" / "synodx").resolve()
                self.assertEqual(
                    resolve_dispatch_telemetry_path(wt).resolve(),
                    expected_dir / "dispatch-telemetry.jsonl",
                )
                self.assertEqual(
                    resolve_dispatch_telemetry_path(wt).resolve(),
                    resolve_dispatch_telemetry_path(main_repo).resolve(),
                )
                self.assertEqual(
                    resolve_turn_executors_path(wt).resolve(),
                    expected_dir / "turn-executors.json",
                )
                self.assertEqual(
                    resolve_turn_executors_path(wt).resolve(),
                    resolve_turn_executors_path(main_repo).resolve(),
                )
                self.assertEqual(
                    runtime_model_probe._specs_path(wt).resolve(),
                    expected_dir / "model-probes.json",
                )
                self.assertEqual(
                    runtime_model_probe._specs_path(wt).resolve(),
                    runtime_model_probe._specs_path(main_repo).resolve(),
                )
            finally:
                if wt.exists():
                    subprocess.run(
                        ["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt)],
                        check=False,
                        capture_output=True,
                    )

    def test_record_and_load_with_corrupt_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = record_dispatch_telemetry(
                root,
                pool="pool-a",
                model="model-x",
                role="executor",
                ok=True,
                duration_ms=120,
                credit_multiplier=0,
                complexity="E3",
                dispatch_id="d-1",
                attempt_index=1,
                now_ts=1000,
            )
            self.assertEqual(rec["schema"], DISPATCH_TELEMETRY_SCHEMA)
            self.assertEqual(rec["ts"], 1000)
            path = resolve_dispatch_telemetry_path(root)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n{bad-json\n[1,2,3]\n")
            records, corrupt = load_dispatch_telemetry(root, now_ts=1000)
            self.assertEqual(len(records), 1)
            self.assertEqual(corrupt, 2)
            self.assertEqual(records[0]["dispatch_id"], "d-1")

    def test_window_days_cutoff_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 10_000_000
            record_dispatch_telemetry(
                root, pool="p1", model="m1", role="r1", ok=True, now_ts=now - 10 * 86400
            )
            record_dispatch_telemetry(
                root, pool="p1", model="m1", role="r1", ok=True, now_ts=now - 2 * 86400
            )
            recent, corrupt = load_dispatch_telemetry(root, window_days=5, now_ts=now)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["ts"], now - 2 * 86400)

    def test_percentile_helper(self) -> None:
        self.assertIsNone(percentile([], 50))
        self.assertEqual(percentile([42.0], 95), 42.0)
        self.assertEqual(percentile([10.0, 20.0, 30.0], 50), 20.0)
        self.assertEqual(percentile([10.0, 20.0], 50), 15.0)
        self.assertEqual(percentile([100.0, 200.0, 300.0, 400.0], 95), 385.0)

    def test_summarize_metrics_and_recommendations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 5_000_000
            # Pool A / Model 1: 2/2 success, 0 timeout, E3, zero credit -> increase_weight
            for dur in (100, 300):
                record_dispatch_telemetry(
                    root,
                    pool="pool-a",
                    model="m-fast",
                    role="executor",
                    ok=True,
                    timed_out=False,
                    duration_ms=dur,
                    credit_multiplier=0,
                    complexity="E3",
                    escalated=False,
                    now_ts=now,
                )
            # Pool B / Model 2: 0/2 success, 1 timeout, escalated -> cooldown & reduce_weight
            record_dispatch_telemetry(
                root,
                pool="pool-b",
                model="m-slow",
                role="reviewer",
                ok=False,
                timed_out=True,
                duration_ms=500,
                credit_multiplier=1.5,
                complexity="E2",
                escalated=True,
                now_ts=now,
            )
            record_dispatch_telemetry(
                root,
                pool="pool-b",
                model="m-slow",
                role="reviewer",
                ok=False,
                timed_out=False,
                duration_ms=700,
                credit_multiplier=1.5,
                complexity="E2",
                escalated=False,
                now_ts=now,
            )

            summary = summarize_dispatch_analytics(root, window_days=30, now_ts=now)
            self.assertEqual(summary["schema"], DISPATCH_ANALYTICS_SCHEMA)
            ov = summary["overall"]
            self.assertEqual(ov["attempts"], 4)
            self.assertEqual(ov["success_rate"], 0.5)
            self.assertEqual(ov["timeout_rate"], 0.25)
            self.assertEqual(ov["escalation_rate"], 0.25)
            self.assertEqual(ov["p50_duration_ms"], 400.0)
            self.assertEqual(ov["p95_duration_ms"], 670.0)
            self.assertEqual(ov["total_credit_units"], 3.0)
            self.assertEqual(ov["zero_credit_attempts"], 2)
            self.assertEqual(ov["zero_credit_share"], 0.5)

            self.assertEqual(len(summary["by_pool"]), 2)
            self.assertEqual(len(summary["by_model"]), 2)
            self.assertEqual(len(summary["by_role"]), 2)
            self.assertEqual(len(summary["by_complexity"]), 2)

            recs = summary["recommendations"]
            self.assertEqual(len(recs["cooldown_candidates"]), 1)
            self.assertEqual(recs["cooldown_candidates"][0]["profile_id"], "pool-b/m-slow")
            hints = {h["pool"]: h["hint"] for h in recs["weight_hints"]}
            self.assertEqual(hints["pool-a"], "increase_weight")
            self.assertEqual(hints["pool-b"], "reduce_weight")
            e3 = recs["e3_routing_summary"]
            self.assertEqual(e3["e3_attempts"], 2)
            self.assertEqual(e3["e3_success_rate"], 1.0)
            self.assertEqual(e3["zero_credit_share"], 1.0)

    def test_e3_summary_includes_real_exec_e3_telemetry(self) -> None:
        """dispatch_command.py emits role=EXEC-E3 with complexity=simple; these count as E3."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 5_000_000
            record_dispatch_telemetry(
                root,
                pool="pool-a",
                model="m-fast",
                role="EXEC-E3",
                initial_role="EXEC-E3",
                ok=True,
                timed_out=False,
                duration_ms=120,
                credit_multiplier=0,
                complexity="simple",
                escalated=False,
                dispatch_id="e3-real-1",
                attempt_index=1,
                now_ts=now,
            )
            summary = summarize_dispatch_analytics(root, window_days=30, now_ts=now)
            e3 = summary["recommendations"]["e3_routing_summary"]
            self.assertGreaterEqual(e3["e3_attempts"], 1)
            self.assertEqual(e3["e3_success_rate"], 1.0)
            self.assertGreaterEqual(e3["zero_credit_attempts"], 1)

    def test_record_rejects_bool_numeric_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = dict(pool="pool-a", model="m1", role="executor", ok=True)
            with self.assertRaises(ValueError):
                record_dispatch_telemetry(
                    root, credit_multiplier=True, now_ts=1000, **common
                )
            with self.assertRaises(ValueError):
                record_dispatch_telemetry(
                    root, duration_ms=False, now_ts=1000, **common
                )
            path = resolve_dispatch_telemetry_path(root)
            self.assertFalse(path.exists())

    def test_format_analytics_text_empty_and_populated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_summary = summarize_dispatch_analytics(root, now_ts=1000)
            empty_text = format_analytics_text(empty_summary)
            self.assertIn("attempts=0", empty_text)

            record_dispatch_telemetry(
                root,
                pool="pool-a",
                model="m1",
                role="executor",
                ok=True,
                duration_ms=50,
                now_ts=1000,
            )
            pop_summary = summarize_dispatch_analytics(root, now_ts=1000)
            pop_text = format_analytics_text(pop_summary)
            self.assertIn("By Pool:", pop_text)
            self.assertIn("pool-a/m1", pop_text)


def _git_init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com",
         "commit", "--allow-empty", "-m", "init"],
        check=True, capture_output=True)


def setUpModule():
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule():
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)


def _write_project_config(root: Path, extra: dict | None = None) -> Path:
    from tests._owner_auth_helper import write_active_test_config
    payload = {
        "schema": "project-coop-config/1", "project_id": "proj-test",
        "enforce_pool_gates": False, "default_pool_enabled": True,
    }
    payload.update(extra or {})
    if payload.get("mode") == "observe":
        path = root / "coordination" / "project-config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path
    return write_active_test_config(root, payload, project_id=str(payload.get("project_id") or "proj-test"))


class TelemetryProjectIdentityTests(unittest.TestCase):
    def test_plain_and_git_root_fallback_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            self.assertEqual(resolve_telemetry_project_id(plain), "plain")
            repo = Path(tmp) / "synodx"
            (repo / ".git").mkdir(parents=True)
            self.assertEqual(resolve_telemetry_project_id(repo), "synodx")

    def test_explicit_layers_override_default_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "worktree-name"
            (root / ".git").mkdir(parents=True)
            default_view = {
                "effective": {"project_id": "ignored"},
                "provenance": {"project_id": {"layer": "default"}},
            }
            self.assertEqual(
                resolve_telemetry_project_id(root, config_view=default_view), root.name)
            for layer in ("project", "global"):
                view = {
                    "effective": {"project_id": "  custom-proj  "},
                    "provenance": {"project_id": {"layer": layer}},
                }
                self.assertEqual(
                    resolve_telemetry_project_id(root, config_view=view), "custom-proj")

    def test_linked_worktree_uses_main_repo_name(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not available")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            main_repo, worktree = base / "main-repo", base / "linked-wt"
            _git_init_repo(main_repo)
            try:
                subprocess.run(
                    ["git", "-C", str(main_repo), "worktree", "add", "--detach", str(worktree)],
                    check=True, capture_output=True)
                self.assertTrue((worktree / ".git").is_file())
                default_view = {
                    "effective": {"project_id": "ignored"},
                    "provenance": {"project_id": {"layer": "default"}},
                }
                self.assertEqual(
                    resolve_telemetry_project_id(worktree, config_view=default_view),
                    "main-repo")
            finally:
                if worktree.exists():
                    subprocess.run(
                        ["git", "-C", str(main_repo), "worktree", "remove", "--force",
                         str(worktree)], check=False, capture_output=True)


class FinalizeDispatchTelemetryTests(unittest.TestCase):
    def _record(self, root: Path, **extra):
        payload = {
            "pool": "pool-a", "model": "m1", "role": "mobile_turn", "ok": False,
            "now_ts": 100, "dispatch_id": "d-1", "attempt_index": 1,
            "source_kind": "mobile_turn", "task_terminal": False,
        }
        payload.update(extra)
        return record_dispatch_telemetry(root, **payload)

    def test_finalize_upgrades_cancelled_error_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._record(root)
            self.assertTrue(finalize_dispatch_telemetry_task(
                root, source_kind="mobile_turn", dispatch_id="d-1",
                attempt_index=1, cancelled=True, error_code="stop_unproven_isolated"))
            records, _ = load_dispatch_telemetry(root)
            self.assertTrue(records[0]["task_terminal"])
            self.assertTrue(records[0]["cancelled"])
            self.assertEqual(records[0]["error_code"], "stop_unproven_isolated")
            self.assertFalse(finalize_dispatch_telemetry_task(
                root, source_kind="mobile_turn", dispatch_id="d-1",
                attempt_index=1, cancelled=True, error_code="stop_unproven_isolated"))

    def test_finalize_missing_and_latest_attempt_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(finalize_dispatch_telemetry_task(
                root, source_kind="mobile_turn", dispatch_id="missing"))
            self._record(root, attempt_index=1)
            self._record(root, attempt_index=2)
            self.assertTrue(finalize_dispatch_telemetry_task(
                root, source_kind="mobile_turn", dispatch_id="d-1",
                error_code="escalation_blocked"))
            records, _ = load_dispatch_telemetry(root)
            self.assertFalse(records[0]["task_terminal"])
            self.assertTrue(records[1]["task_terminal"])
            self.assertEqual(records[1]["error_code"], "escalation_blocked")
            self.assertFalse(finalize_dispatch_telemetry_task(
                root, source_kind="mobile_turn", dispatch_id="unknown"))


class TaskSummaryAndWatchedExecTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_path = _write_project_config(self.root)
        self.global_path = self.root / "missing-global.json"

    def _record(self, **extra):
        payload = {
            "pool": "pool-a", "model": "m1", "role": "EXEC-E2", "ok": True,
            "now_ts": 1000, "credit_multiplier": 0.5, "duration_ms": 50,
        }
        payload.update(extra)
        return record_dispatch_telemetry(self.root, **payload)

    def _summary(self, **extra):
        return summarize_dispatch_analytics(self.root, now_ts=1000, **extra)

    def _report(self, **extra):
        return build_execution_cost_report(
            self.root, now_ts=1000, window_days=7,
            global_config_path=self.global_path,
            project_config_path=self.config_path, **extra)

    def test_in_progress_and_retry_completed_durations(self) -> None:
        self._record(dispatch_id="retrying", attempt_index=1,
                     task_terminal=False, ok=False, duration_ms=10)
        self._record(dispatch_id="retrying", attempt_index=2,
                     task_terminal=False, ok=False, duration_ms=20)
        summary = self._summary()
        task = summary["task_summary"]
        self.assertEqual(task["in_progress_tasks"], 0)
        self.assertEqual(task["unknown_tasks"], 1)
        self.assertEqual(task["pending_tasks"], 0)
        self.assertEqual(task["completed_tasks"], 0)
        self.assertIsNone(task["task_success_rate"])
        self.assertIsNone(task["p50_task_duration_ms"])
        active = self._summary(
            activity_check=lambda rec, _now: (
                rec.get("dispatch_id") == "retrying"
                and rec.get("attempt_index") == 2))["task_summary"]
        self.assertEqual(active["in_progress_tasks"], 1)
        self.assertEqual(active["unknown_tasks"], 0)
        self._record(dispatch_id="retry-ok", attempt_index=1,
                     task_terminal=False, ok=False, duration_ms=100)
        self._record(dispatch_id="retry-ok", attempt_index=2,
                     task_terminal=True, ok=True, duration_ms=200)
        task = self._summary()["task_summary"]
        self.assertEqual(task["completed_tasks"], 1)
        self.assertEqual(task["succeeded_tasks"], 1)
        self.assertEqual(task["unknown_tasks"], 1)
        self.assertEqual(task["in_progress_tasks"], 0)
        self.assertEqual(task["task_success_rate"], 1.0)
        self.assertEqual(task["p50_task_duration_ms"], 300.0)

    def test_cancelled_legacy_and_audit_separation(self) -> None:
        self._record(dispatch_id="legacy", role="EXEC-E2")
        self._record(dispatch_id="cancel", task_terminal=True, cancelled=True,
                     ok=False, duration_ms=5)
        self._record(dispatch_id="audit-1", role="REVIEW-1", audit_verdict="PASS")
        task = self._summary()["task_summary"]
        self.assertEqual(task["completed_tasks"], 1)
        self.assertEqual(task["succeeded_tasks"], 1)
        self.assertEqual(task["cancelled_tasks"], 1)
        self.assertEqual(task["in_progress_tasks"], 0)
        self.assertEqual(task["task_success_rate"], 1.0)
        self.assertEqual(task["p50_task_duration_ms"], 50.0)
        self.assertEqual(task["audit_calls"], 1)
        self.assertEqual(task["audit_succeeded"], 1)
        self.assertEqual(task["audit_failed"], 0)

    def test_known_free_share_unknown_is_none(self) -> None:
        self._record(credit_multiplier=None, cost_estimate=None)
        task = self._summary()["task_summary"]
        self.assertEqual(task["free_share_total_known"], 0)
        self.assertIsNone(task["known_free_call_share"])
        self._record(credit_multiplier=0.0)
        self._record(credit_multiplier=2.0)
        task = self._summary()["task_summary"]
        self.assertEqual(task["free_share_known_count"], 1)
        self.assertEqual(task["free_share_total_known"], 2)
        self.assertEqual(task["known_free_call_share"], 0.5)

    def test_watched_exec_excluded_from_all_and_reported_separately(self) -> None:
        self._record(dispatch_id="cli-1")
        self._record(dispatch_id="watched-1", source_kind="watched_exec",
                     pool="local-exec", model="watched-exec", role="WATCHED-EXEC",
                     credit_multiplier=None, cost_estimate=None, task_terminal=True,
                     duration_ms=100)
        self._record(dispatch_id="watched-2", source_kind="watched_exec",
                     pool="local-exec", model="watched-exec", role="WATCHED-EXEC",
                     credit_multiplier=None, cost_estimate=None, task_terminal=True,
                     ok=False, timed_out=True, duration_ms=300)
        self._record(dispatch_id="watched-3", source_kind="watched_exec",
                     pool="local-exec", model="watched-exec", role="WATCHED-EXEC",
                     credit_multiplier=None, cost_estimate=None, task_terminal=True,
                     ok=False, cancelled=True, duration_ms=50)
        summary = self._summary(source_kind="all")
        self.assertEqual(summary["overall"]["attempts"], 1)
        self.assertEqual([row["pool"] for row in summary["by_pool"]], ["pool-a"])
        self.assertEqual(summary["task_summary"]["completed_tasks"], 1)
        self.assertEqual(summary["task_summary"]["cancelled_tasks"], 0)
        runs = summary["watched_exec_runs"]
        self.assertEqual(
            (runs["total"], runs["succeeded"], runs["failed"],
             runs["timed_out"], runs["cancelled"], runs["p50_duration_ms"]),
            (3, 1, 1, 1, 1, 100.0))
        report = self._report(source_kind="all")
        self.assertEqual(report["record_count"], 1)
        self.assertEqual(report["cost_summary"]["total_calls"], 1)
        self.assertEqual(report["watched_exec_runs"]["total"], 3)
        watched_only = self._summary(source_kind="watched_exec")
        self.assertEqual(watched_only["overall"]["attempts"], 3)
        self.assertEqual([row["pool"] for row in watched_only["by_pool"]], ["local-exec"])
        self.assertEqual(watched_only["task_summary"]["completed_tasks"], 2)
        self.assertEqual(watched_only["task_summary"]["cancelled_tasks"], 1)

    def test_project_id_filtering_keeps_legacy_and_matches_aliases(self) -> None:
        self._record(dispatch_id="p1", project_id="p1", source_kind="cli_dispatch")
        self._record(dispatch_id="alias", project_id="alias-1", source_kind="cli_dispatch")
        self._record(dispatch_id="p2", project_id="p2", source_kind="cli_dispatch")
        legacy = self._record(dispatch_id="legacy", source_kind="cli_dispatch")
        self.assertNotIn("project_id", legacy)
        self._record(dispatch_id="watched", project_id="p1", source_kind="watched_exec")
        records, _ = load_dispatch_telemetry(self.root, project_id="p1")
        self.assertEqual([r["dispatch_id"] for r in records], ["p1", "legacy"])
        records, _ = load_dispatch_telemetry(
            self.root, project_id="p1", project_id_aliases=["alias-1"])
        self.assertEqual([r["dispatch_id"] for r in records], ["p1", "alias", "legacy"])
        snapshot = read_dispatch_telemetry_records(
            self.root, project_id="p1", project_id_aliases=["alias-1"])
        ids = [r["dispatch_id"] for r in snapshot["records"]]
        self.assertEqual(ids, ["p1", "alias", "legacy"])
        legacy_row = next(r for r in snapshot["records"] if r["dispatch_id"] == "legacy")
        self.assertTrue(legacy_row["unlinked"])
        watched_snapshot = read_dispatch_telemetry_records(
            self.root, project_id="p1", include_watched_exec=True)
        self.assertIn("watched", [r["dispatch_id"] for r in watched_snapshot["records"]])


class TelemetryProducerRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".git").mkdir()
        _write_project_config(self.root)

    def test_cli_escalation_block_finalizes_telemetry(self) -> None:
        task = self.root / "task.md"
        task.write_text("请实现功能并总结变更。", encoding="utf-8")
        executors = self.root / "executors.json"
        executors.write_text(json.dumps({"executors": [
            {"pool": "pool-e3", "model_id": "model-e3", "modes": ["ask", "work"],
             "argv_template": [sys.executable, "-c", "pass"]},
            {"pool": "pool-e2", "model_id": "model-e2", "modes": ["ask", "work"],
             "argv_template": [sys.executable, "-c", "pass"]}]}), encoding="utf-8")
        parser = argparse.ArgumentParser()
        dispatch_command.register_dispatch_subcommand(
            parser.add_subparsers(dest="command", required=True))
        seats = [{"role": "EXEC-E3", "pool": "pool-e3", "model": "model-e3"}]
        selection = {
            "retests": [], "gate_summary": {"deselected": [], "disabled_pools": []},
            "skipped": {}, "cost_routing": None, "ok": True,
            "exec_seats": seats, "audit_seats": [], "allocation": {},
        }
        failed = {"ok": False, "exit_code": 1, "error_code": "timeout",
                  "duration_ms": 5, "stderr_excerpt": "", "reply_text": "",
                  "stdout": "", "stderr": ""}
        argv = ["dispatch", "--task-file", str(task), "--exec-roles", "auto",
                "--project-root", str(self.root), "--now-ts", "1000",
                "--audit-roles", "", "--executors", str(executors),
                "--wp-id", "WP-T1a"]
        out = io.StringIO()
        with mock.patch.object(dispatch_command, "run_control_center_scan",
                               return_value={"models": []}), \
             mock.patch.object(dispatch_command, "select_seats",
                               return_value=selection) as select_mock, \
             mock.patch.object(dispatch_command, "run_declarative_executor",
                               return_value=failed), \
             mock.patch.object(dispatch_command, "issue_bound_stop_proof",
                               return_value={"qualified_stop_proven": False,
                                             "checked_count": 0}), \
             contextlib.redirect_stdout(out):
            code = dispatch_command.execute_dispatch_subcommand(
                parser.parse_args(argv))
        self.assertEqual(code, 2)
        self.assertEqual(select_mock.call_count, 1)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertIs(records[0]["task_terminal"], True)
        self.assertEqual(records[0]["dispatch_id"],
                         json.loads(out.getvalue())["dispatch_id"])
        self.assertEqual(records[0]["source_kind"], "cli_dispatch")
        self.assertEqual(records[0]["wp_id"], "WP-T1a")
        self.assertIs(records[0]["cancelled"], False)

    def test_audit_three_seats_same_prompt_unique_dispatch_ids(self) -> None:
        now = 1_000_000
        config_view = {
            "effective": {"project_id": "proj-a"},
            "provenance": {"project_id": {"layer": "project"}},
            "selection_policy": {},
        }
        outcome = {"ok": True, "exit_code": 0, "error_code": None,
                   "reply_text": "VERDICT: PASS", "stdout": "", "stderr": "",
                   "duration_ms": 7}
        roles = ("REVIEW-1", "REVIEW-2", "SUP-1")
        for idx, role in enumerate(roles):
            fields = {
                "role": role, "expected": "PASS", "pool": f"pool-{idx}",
                "model": f"model-{idx}", "wp_id": "wp-1", "slice_id": "s1",
                "code_anchor": "a" * 40,
            }
            args = argparse.Namespace(
                now_ts=now, no_record_usage=False, project_root=self.root,
                task_file=None, inline_file=[],
                raw_output=self.root / f"raw-{idx}.txt")
            with mock.patch.object(dispatch_command, "_audit_request_fields",
                                   return_value=fields), \
                 mock.patch.object(dispatch_command, "_audit_config_view",
                                   return_value=config_view), \
                 mock.patch.object(dispatch_command, "compute_effective_governance_policy_digest",
                                   return_value="dig"), \
                 mock.patch.object(dispatch_command, "_audit_seat_and_profile",
                                   return_value=("fam", {"argv_template": ["python"]})), \
                 mock.patch.object(dispatch_command, "load_task_prompt", return_value={}), \
                 mock.patch.object(dispatch_command, "compose_prompt",
                                   return_value=("prompt", [])), \
                 mock.patch.object(dispatch_command, "prompt_record",
                                   return_value={"sha256": "h"}), \
                 mock.patch.object(dispatch_command, "resolve_evidence_policy",
                                   return_value={}), \
                 mock.patch.object(dispatch_command, "effective_entry",
                                   return_value=({}, {})), \
                 mock.patch.object(dispatch_command, "semantic_failure_patterns",
                                   return_value=[]), \
                 mock.patch.object(dispatch_command, "_audit_pricing_bundle",
                                   return_value={"policy": {}, "public_prior": None}), \
                 mock.patch.object(dispatch_command, "_audit_finish_receipt",
                                   return_value=({}, 0)), \
                 mock.patch.object(dispatch_command, "run_declarative_executor",
                                   return_value=outcome):
                dispatch_command._dispatch_audit(args)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 3)
        ids = {row["dispatch_id"] for row in records}
        self.assertEqual(len(ids), 3)
        self.assertTrue(all(row.startswith("audit-") for row in ids))
        self.assertEqual({row["project_id"] for row in records}, {"proj-a"})
        self.assertTrue(all(row["task_terminal"] is True for row in records))
        self.assertTrue(all(row["cancelled"] is False for row in records))
        self.assertTrue(all(row["wp_id"] == "wp-1" for row in records))
        self.assertTrue(all(row["ts"] == now for row in records))

    def _args_for_task(self, task, **extra):
        payload = {
            "task_file": task, "receipt": None, "plan_approval_receipt": None,
            "plan_id": None, "plan_anchor_digest": None,
        }
        payload.update(extra)
        return argparse.Namespace(**payload)

    def test_approved_plan_binding_requires_matching_cli_and_receipt(self) -> None:
        request_dir = self.root / "coordination" / "requests" / "r1"
        request_dir.mkdir(parents=True)
        task = request_dir / "task.md"
        task.write_text("task", encoding="utf-8")
        receipt = request_dir / "plan-approval-receipt.json"
        receipt.write_text(json.dumps({
            "status": "approved", "plan_id": "plan-1",
            "plan_sha256": "sha-1", "anchor_digest": "anchor-1",
        }), encoding="utf-8")
        matching = self._args_for_task(
            task, plan_id="plan-1", plan_anchor_digest="sha-1")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, matching),
            ("plan-1", "sha-1"))
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(
                self.root, self._args_for_task(task)),
            ("plan-1", "sha-1"))
        id_conflict = self._args_for_task(
            task, plan_id="other", plan_anchor_digest="sha-1")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, id_conflict),
            (None, None))
        digest_conflict = self._args_for_task(
            task, plan_id="plan-1", plan_anchor_digest="wrong")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, digest_conflict),
            (None, None))
        receipt.write_text(json.dumps({
            "status": "draft", "plan_id": "plan-1", "plan_sha256": "sha-1",
        }), encoding="utf-8")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(
                self.root, self._args_for_task(task)),
            (None, None))

    def test_missing_or_incomplete_receipt_never_uses_cli_fields(self) -> None:
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(
                self.root, self._args_for_task(
                    self.root / "task.md", plan_id="P", plan_anchor_digest="D")),
            (None, None))
        explicit_missing = self._args_for_task(
            self.root / "task.md", plan_id="P",
            plan_approval_receipt=self.root / "missing-receipt.json")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, explicit_missing),
            (None, None))
        request_dir = self.root / "coordination" / "requests" / "r2"
        request_dir.mkdir(parents=True)
        receipt = request_dir / "plan-approval-receipt.json"
        for payload in (
            {"status": "approved", "plan_id": "plan-1"},
            {"status": "approved", "plan_sha256": "sha-1"},
            {"status": "approved", "plan_id": "", "plan_sha256": "sha-1"},
            {"status": "draft", "plan_id": "plan-1", "plan_sha256": "sha-1"},
        ):
            receipt.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(
                dispatch_command._resolve_approved_plan_binding(
                    self.root, self._args_for_task(
                        request_dir / "task.md", plan_id="P",
                        plan_anchor_digest="D")),
                (None, None))

    def test_wrong_or_missing_request_dir_returns_no_binding(self) -> None:
        good_dir = self.root / "coordination" / "requests" / "good"
        good_dir.mkdir(parents=True)
        (good_dir / "plan-approval-receipt.json").write_text(json.dumps({
            "status": "approved", "plan_id": "plan-1", "plan_sha256": "sha-1",
        }), encoding="utf-8")
        other_dir = self.root / "coordination" / "requests" / "other"
        other_dir.mkdir(parents=True)
        other_task = other_dir / "task.md"
        other_task.write_text("task", encoding="utf-8")
        args = self._args_for_task(
            other_task, plan_id="plan-1", plan_anchor_digest="sha-1")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, args),
            (None, None))
        missing_task = self.root / "coordination" / "requests" / "absent" / "task.md"
        missing_args = self._args_for_task(
            missing_task, plan_id="plan-1", plan_anchor_digest="sha-1")
        self.assertEqual(
            dispatch_command._resolve_approved_plan_binding(self.root, missing_args),
            (None, None))


    def _dispatch_with_selection(self, argv, select_mock, executor_mock):
        parser = argparse.ArgumentParser()
        dispatch_command.register_dispatch_subcommand(
            parser.add_subparsers(dest="command", required=True))
        out = io.StringIO()
        with mock.patch.object(dispatch_command, "run_control_center_scan",
                               return_value={"models": []}), \
             mock.patch.object(dispatch_command, "select_seats", select_mock), \
             mock.patch.object(dispatch_command, "run_declarative_executor",
                               executor_mock), \
             mock.patch.object(dispatch_command, "issue_bound_stop_proof",
                               return_value={"qualified_stop_proven": True,
                                             "checked_count": 1}), \
             contextlib.redirect_stdout(out):
            code = dispatch_command.execute_dispatch_subcommand(
                parser.parse_args(argv))
        return code, out.getvalue()

    def _cli_fixture(self):
        task = self.root / "task.md"
        task.write_text("请实现功能并总结变更。", encoding="utf-8")
        executors = self.root / "executors.json"
        executors.write_text(json.dumps({"executors": [
            {"pool": "pool-e2", "model_id": "model-e2", "modes": ["ask", "work"],
             "argv_template": [sys.executable, "-c", "pass"]},
            {"pool": "pool-e3", "model_id": "model-e3", "modes": ["ask", "work"],
             "argv_template": [sys.executable, "-c", "pass"]}]}), encoding="utf-8")
        return task, executors

    def _selection(self, role, pool, model, ok=True, hold=None):
        seats = ([{"role": role, "pool": pool, "model": model}]
                 if ok else [])
        payload = {
            "retests": [], "gate_summary": {"deselected": [], "disabled_pools": []},
            "skipped": {}, "cost_routing": None, "ok": ok,
            "exec_seats": seats, "audit_seats": [], "allocation": {},
        }
        if hold is not None:
            payload["hold"] = hold
        return payload

    def test_cli_plan_args_without_receipt_produce_no_plan_binding(self) -> None:
        task, executors = self._cli_fixture()
        selection = self._selection("EXEC-E3", "pool-e3", "model-e3")
        failed = {"ok": False, "exit_code": 1, "error_code": "timeout",
                  "duration_ms": 5, "stderr_excerpt": "", "reply_text": "",
                  "stdout": "", "stderr": ""}
        argv = ["dispatch", "--task-file", str(task), "--exec-roles", "auto",
                "--no-auto-escalate", "--project-root", str(self.root),
                "--now-ts", "1000", "--audit-roles", "", "--executors",
                str(executors), "--plan-id", "P", "--plan-anchor-digest", "D"]
        code, _out = self._dispatch_with_selection(
            argv, mock.Mock(return_value=selection), mock.Mock(return_value=failed))
        self.assertEqual(code, 2)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertNotIn("plan_id", records[0])
        self.assertNotIn("plan_anchor_digest", records[0])

    def test_escalation_hold_closes_previous_failed_attempt(self) -> None:
        task, executors = self._cli_fixture()
        first = self._selection("EXEC-E2", "pool-e2", "model-e2")
        hold_selection = self._selection(
            "EXEC-E1", "", "", ok=False,
            hold={"code": "no_eligible_seats", "message": "hold", "gaps": []})
        failed = {"ok": False, "exit_code": 1, "error_code": "timeout",
                  "duration_ms": 5, "stderr_excerpt": "", "reply_text": "",
                  "stdout": "", "stderr": ""}
        argv = ["dispatch", "--task-file", str(task), "--exec-roles", "EXEC-E2",
                "--auto-escalate", "--project-root", str(self.root),
                "--now-ts", "1000", "--audit-roles", "", "--executors",
                str(executors)]
        select_mock = mock.Mock(side_effect=[first, hold_selection])
        executor_mock = mock.Mock(return_value=failed)
        code, out = self._dispatch_with_selection(argv, select_mock, executor_mock)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "hold")
        self.assertEqual(select_mock.call_count, 2)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertIs(records[0]["task_terminal"], True)
        summary = summarize_dispatch_analytics(self.root, now_ts=1000)
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(summary["task_summary"]["failed_tasks"], 1)

    def test_three_tier_escalation_hold_closes_executed_attempt(self) -> None:
        task, executors = self._cli_fixture()
        first = self._selection("EXEC-E3", "pool-e3", "model-e3")
        hold_e2 = self._selection(
            "EXEC-E2", "", "", ok=False,
            hold={"code": "no_eligible_seats", "message": "hold", "gaps": []})
        hold_e1 = self._selection(
            "EXEC-E1", "", "", ok=False,
            hold={"code": "no_eligible_seats", "message": "hold", "gaps": []})
        failed = {"ok": False, "exit_code": 1, "error_code": "timeout",
                  "duration_ms": 5, "stderr_excerpt": "", "reply_text": "",
                  "stdout": "", "stderr": ""}
        argv = ["dispatch", "--task-file", str(task), "--exec-roles", "EXEC-E3",
                "--auto-escalate", "--project-root", str(self.root),
                "--now-ts", "1000", "--audit-roles", "", "--executors",
                str(executors)]
        select_mock = mock.Mock(side_effect=[first, hold_e2, hold_e1])
        executor_mock = mock.Mock(return_value=failed)
        code, out = self._dispatch_with_selection(argv, select_mock, executor_mock)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "hold")
        self.assertEqual(select_mock.call_count, 3)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertIs(records[0]["task_terminal"], True)
        summary = summarize_dispatch_analytics(self.root, now_ts=1000)
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(summary["task_summary"]["failed_tasks"], 1)

    def test_first_attempt_hold_writes_no_telemetry(self) -> None:
        task, executors = self._cli_fixture()
        hold_selection = self._selection(
            "EXEC-E2", "", "", ok=False,
            hold={"code": "no_eligible_seats", "message": "hold", "gaps": []})
        argv = ["dispatch", "--task-file", str(task), "--exec-roles", "EXEC-E2",
                "--project-root", str(self.root), "--now-ts", "1000",
                "--audit-roles", "", "--executors", str(executors)]
        select_mock = mock.Mock(return_value=hold_selection)
        executor_mock = mock.Mock()
        code, out = self._dispatch_with_selection(argv, select_mock, executor_mock)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "hold")
        self.assertEqual(select_mock.call_count, 1)
        self.assertEqual(executor_mock.call_count, 0)
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(records, [])
        summary = summarize_dispatch_analytics(self.root, now_ts=1000)
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(summary["task_summary"]["failed_tasks"], 0)


class MobileTerminalTelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        _write_project_config(self.root)
        self.exec_path = self.root / "executors.json"
        self._write_executors([("pool-a", "model-a")])

    def _write_executors(self, pools) -> None:
        rows = [{
            "pool": pool, "model_id": model, "modes": ["ask", "work"],
            "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True,
        } for pool, model in pools]
        self.exec_path.write_text(json.dumps(rows), encoding="utf-8")

    def _turn_outcome(self, **extra):
        base = {
            "process_spawned": True, "ok": True, "cancelled": False,
            "qualified_stop_proven": True, "reply_text": "done", "exit_code": 0,
            "error_code": None, "stdout": "", "stderr": "", "stderr_excerpt": "",
            "duration_ms": 12,
        }
        base.update(extra)
        return base

    def _run(self, executor_fn, **kwargs):
        bridge = MobileTaskBridge(
            self.root, state_dir=self.state, executors_path=self.exec_path,
            executor_fn=executor_fn, global_config_path=self.root / "missing-global.json",
            **kwargs)
        turn = create_task_turn(self.root, prompt="task", state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        return get_task_turn(self.root, turn["turn_id"], state_dir=self.state)

    def _records_for(self, turn_id: str) -> list[dict]:
        snapshot = read_dispatch_telemetry_records(self.root, state_dir=self.state)
        return [row for row in snapshot["records"] if row.get("turn_id") == turn_id]

    def test_success_and_cancel_close_terminal(self) -> None:
        saved = self._run(lambda spec, prompt, root, **kw: self._turn_outcome())
        records = self._records_for(saved["turn_id"])
        self.assertEqual((saved["status"], records[0]["task_terminal"],
                          records[0]["cancelled"]), ("completed", True, False))

        def cancelled(spec, prompt, root, **kw):
            return self._turn_outcome(ok=False, cancelled=True, exit_code=-1,
                                      error_code="cancelled_by_user")

        saved = self._run(cancelled)
        records = self._records_for(saved["turn_id"])
        self.assertEqual((saved["status"], records[0]["task_terminal"],
                          records[0]["cancelled"]), ("cancelled", True, True))

    def test_stop_proof_failure_closes_terminal(self) -> None:
        def unproven(spec, prompt, root, **kw):
            return self._turn_outcome(ok=False, exit_code=1, error_code="executor_exit",
                                      qualified_stop_proven=False)

        saved = self._run(unproven)
        records = self._records_for(saved["turn_id"])
        self.assertEqual(saved["status"], "failed")
        self.assertTrue(records[0]["task_terminal"])
        self.assertFalse(records[0]["cancelled"])

    def test_failover_exhausted_closes_latest_attempt(self) -> None:
        self._write_executors([("pool-a", "model-a"), ("pool-b", "model-b")])

        def both_fail(spec, prompt, root, **kw):
            return self._turn_outcome(ok=False, exit_code=1, error_code="executor_timeout")

        saved = self._run(both_fail)
        records = self._records_for(saved["turn_id"])
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(len(records), 2)
        self.assertFalse(records[0]["task_terminal"])
        self.assertTrue(records[-1]["task_terminal"])
        self.assertFalse(records[-1]["cancelled"])

    def test_deferred_queued_attempt_remains_in_progress(self) -> None:
        self._write_executors([("pool-a", "model-a"), ("pool-b", "model-b")])

        def acquire(pool):
            return pool != "pool-b"

        def pool_a_fails(spec, prompt, root, **kw):
            if spec["pool"] == "pool-a":
                return self._turn_outcome(ok=False, exit_code=1, error_code="executor_timeout")
            return self._turn_outcome()

        saved = self._run(pool_a_fails, pool_acquirer=acquire,
                          pool_releaser=lambda _pool: None)
        self.assertEqual(saved["status"], "queued")
        records = self._records_for(saved["turn_id"])
        self.assertEqual(len(records), 1)
        self.assertIs(records[0]["task_terminal"], False)
        summary = summarize_dispatch_analytics(self.root, state_dir=self.state)
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(summary["task_summary"]["unknown_tasks"], 1)
        self.assertEqual(summary["task_summary"]["completed_tasks"], 0)

    def test_deferred_cancelled_turn_reconciles_into_cancelled_tasks(self) -> None:
        self._write_executors([("pool-a", "model-a"), ("pool-b", "model-b")])

        def acquire(pool):
            return pool != "pool-b"

        def pool_a_fails(spec, prompt, root, **kw):
            if spec["pool"] == "pool-a":
                return self._turn_outcome(ok=False, exit_code=1,
                                          error_code="executor_timeout")
            return self._turn_outcome()

        saved = self._run(pool_a_fails, pool_acquirer=acquire,
                          pool_releaser=lambda _pool: None)
        self.assertEqual(saved["status"], "queued")
        before = summarize_dispatch_analytics(self.root, state_dir=self.state)
        self.assertEqual(before["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(before["task_summary"]["unknown_tasks"], 1)
        self.assertEqual(before["task_summary"]["cancelled_tasks"], 0)
        cancel_task_turn(self.root, saved["turn_id"], state_dir=self.state)
        after = summarize_dispatch_analytics(self.root, state_dir=self.state)
        self.assertEqual(after["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(after["task_summary"]["unknown_tasks"], 0)
        self.assertEqual(after["task_summary"]["cancelled_tasks"], 1)


class WatchedExecTelemetryTests(unittest.TestCase):
    def test_watched_exec_telemetry_contract_and_scratch_isolation(self) -> None:
        from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git" / "synodx").mkdir(parents=True)
            parser = argparse.ArgumentParser()
            register_product_subcommands(parser.add_subparsers(dest="command", required=True))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = execute_product_subcommand(parser.parse_args([
                    "watched-exec", "--cwd", str(root), "--",
                    sys.executable, "-c", "print(1)"]))
            self.assertEqual(code, 0)
            records, _ = load_dispatch_telemetry(root, include_watched_exec=True)
            self.assertEqual(len(records), 1)
            row = records[0]
            self.assertEqual(
                (row["source_kind"], row["pool"], row["model"], row["role"],
                 row["task_terminal"], row["cancelled"]),
                ("watched_exec", "local-exec", "watched-exec", "WATCHED-EXEC",
                 True, False))
            self.assertEqual(row["attempt_index"], 1)
            self.assertTrue(row["dispatch_id"].startswith("watched-"))
            self.assertEqual(row["project_id"], root.name)
            self.assertIsNone(row["error_code"])
            self.assertFalse(row["timed_out"])
            # Default-safe consumers exclude watched_exec unless explicitly requested.
            self.assertEqual(load_dispatch_telemetry(root)[0], [])
            self.assertEqual(
                read_dispatch_telemetry_records(root)["records"], [])

            scratch_out = io.StringIO()
            with contextlib.redirect_stdout(scratch_out):
                code = execute_product_subcommand(parser.parse_args([
                    "watched-exec", "--", sys.executable, "-c", "print(1)"]))
            self.assertEqual(code, 0)
            records, _ = load_dispatch_telemetry(root, include_watched_exec=True)
            self.assertEqual(len(records), 1)


class SemanticTitleSanitizeTests(unittest.TestCase):
    def test_basic_and_leading_markup(self) -> None:
        self.assertIsNone(sanitize_semantic_title(None))
        self.assertIsNone(sanitize_semantic_title(123))
        self.assertIsNone(sanitize_semantic_title("   \n\t "))
        self.assertEqual(sanitize_semantic_title("#  标题\n\n  A   B"), "标题 A B")
        self.assertEqual(sanitize_semantic_title("- item"), "item")
        self.assertEqual(sanitize_semantic_title("* item"), "item")
        self.assertEqual(sanitize_semantic_title("## 标题"), "标题")

    def test_redacts_paths_and_secrets(self) -> None:
        self.assertEqual(
            sanitize_semantic_title(r"# C:\Users\dev\secret 修复问题"),
            "修复问题")
        self.assertEqual(
            sanitize_semantic_title("/home/me/secret 修复问题"), "修复问题")
        self.assertEqual(
            sanitize_semantic_title("/tmp/token123 修复问题"), "修复问题")
        self.assertEqual(
            sanitize_semantic_title(
                "sk-abcdefghij Bearer abc123 api_key=xyz token=qwerty 修复"),
            "修复")
        self.assertEqual(sanitize_semantic_title("sk-abc 修复"), "修复")
        self.assertIsNone(sanitize_semantic_title("/Users/june/secret"))

    def test_sk_boundary_preserves_ordinary_hyphenated_words(self) -> None:
        self.assertEqual(sanitize_semantic_title("task-file"), "task-file")
        self.assertEqual(sanitize_semantic_title("Disk-Verified"), "Disk-Verified")
        self.assertEqual(
            sanitize_semantic_title("watched-exec: task-runner.exe"),
            "watched-exec: task-runner.exe")

    def test_strips_quoted_and_unquoted_spaced_paths(self) -> None:
        self.assertEqual(
            sanitize_semantic_title(
                r'Build "C:\Program Files\Example\tool.exe" now'),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title(
                r"Build 'C:\Program Files\Example\tool.exe' now"),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title(
                r"Build C:\Program Files\Example\tool.exe now"),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title("/home/me/My Documents/file.txt 修复"),
            "修复")
        self.assertEqual(
            sanitize_semantic_title(
                r"Build C:\Program Files\Example\Audit Report.md now"),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title(
                "Build /home/me/My Documents/Audit Report.md now"),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title(r"Build C:\Program Files\My App now"),
            "Build now")

    def test_credentials_redacted_before_path_stripping_and_tail_boundary(self) -> None:
        # Credentials must be removed first, otherwise the path regex swallows
        # the "Bearer" prefix and leaks the secret value.
        self.assertEqual(
            sanitize_semantic_title("Build /tmp/cache Bearer sample123"),
            "Build")
        self.assertEqual(
            sanitize_semantic_title(
                r"Build C:\Program Files\My App Bearer sample123"),
            "Build")
        # A hyphenated identifier is not a path-tail continuation word.
        self.assertEqual(
            sanitize_semantic_title(
                r"Build C:\Program Files\My App Disk-Verified"),
            "Build Disk-Verified")
        # A later *.exe must not pull the tail past an earlier *.md.
        self.assertEqual(
            sanitize_semantic_title(
                "Build /home/me/My Documents/Audit Report.md task-file "
                "Disk-Verified watched-exec: task-runner.exe"),
            "Build task-file Disk-Verified watched-exec: task-runner.exe")
        # Existing extension-then-ordinary-word behaviour is preserved.
        self.assertEqual(
            sanitize_semantic_title(
                r"Build C:\Program Files\Example\Audit Report.md now"),
            "Build now")
        self.assertEqual(
            sanitize_semantic_title(
                "Build /home/me/My Documents/Audit Report.md now"),
            "Build now")

    def test_truncation(self) -> None:
        out = sanitize_semantic_title("A" * 130, max_len=120)
        self.assertEqual(out, "A" * 120 + "…")
        self.assertEqual(len(out), 121)
        self.assertEqual(sanitize_semantic_title("短标题"), "短标题")


class Utf8HeadExtractionTests(unittest.TestCase):
    def test_ascii_boundaries(self) -> None:
        for size in (4095, 4096, 4097):
            raw = b"# " + b"A" * (size - 2)
            self.assertEqual(len(raw), size)
            self.assertEqual(
                decode_utf8_head_strict(raw, truncated=False),
                "# " + "A" * (size - 2))
            self.assertEqual(
                decode_utf8_head_strict(raw, truncated=True),
                "# " + "A" * (size - 2))

    def test_chinese_head_truncated_at_4096(self) -> None:
        data = ("# 标题测试\n" + "文" * 1821 + "a").encode("utf-8")
        self.assertEqual(len(data), 5479)
        head = data[:4096]
        self.assertEqual(head[-1:], b"\xe6")
        with self.assertRaises(UnicodeDecodeError):
            decode_utf8_head_strict(head, truncated=False)
        text = decode_utf8_head_strict(head, truncated=True)
        self.assertTrue(text.startswith("# 标题测试"))
        self.assertEqual(
            extract_markdown_heading_from_head(head, truncated=True), "标题测试")
        self.assertIsNone(
            extract_markdown_heading_from_head(head, truncated=False))
        bad = b"# \xffbad\n" + b"a" * 4088
        with self.assertRaises(UnicodeDecodeError):
            decode_utf8_head_strict(bad, truncated=True)

    def test_exact_4096_incomplete_tail_rejected(self) -> None:
        raw = b"A" * 4095 + b"\xe5"
        self.assertEqual(len(raw), 4096)
        with self.assertRaises(UnicodeDecodeError):
            decode_utf8_head_strict(raw, truncated=False)
        self.assertEqual(
            decode_utf8_head_strict(raw, truncated=True), "A" * 4095)

    def test_frontmatter_paired_and_unclosed(self) -> None:
        paired = "---\ntitle: x\n---\n# 真正标题\n".encode("utf-8")
        self.assertEqual(
            extract_markdown_heading_from_head(paired, truncated=False),
            "真正标题")
        unclosed = "---\ntitle: x\n# 假标题\n".encode("utf-8")
        self.assertIsNone(
            extract_markdown_heading_from_head(unclosed, truncated=False))
        plain = "# 直接标题\n正文".encode("utf-8")
        self.assertEqual(
            extract_markdown_heading_from_head(plain, truncated=False),
            "直接标题")
        late = "正文第一行\n# 后面的标题".encode("utf-8")
        self.assertIsNone(
            extract_markdown_heading_from_head(late, truncated=False))


class BoundedHeadRealFileTests(unittest.TestCase):
    def test_real_file_4095_4096_4097_fstat_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for size in (4095, 4096, 4097):
                path = root / f"head-{size}.md"
                raw = b"# " + b"A" * (size - 2)
                path.write_bytes(raw)
                head = dispatch_command._safe_read_bounded_head(
                    path, root, max_bytes=4096)
                self.assertIsNotNone(head)
                self.assertEqual(len(head[0]), min(size, 4096))
                self.assertEqual(head[1], size > 4096)
                title = extract_markdown_heading_from_head(
                    head[0], truncated=head[1], max_len=size)
                self.assertEqual(title, "A" * (min(size, 4096) - 2))

    def test_exact_4096_incomplete_last_byte_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "incomplete.md"
            path.write_bytes(b"# " + b"A" * 4093 + b"\xe5")
            self.assertEqual(path.stat().st_size, 4096)
            head = dispatch_command._safe_read_bounded_head(
                path, root, max_bytes=4096)
            self.assertIsNotNone(head)
            self.assertFalse(head[1])
            self.assertIsNone(
                extract_markdown_heading_from_head(head[0], truncated=head[1]))
            args = argparse.Namespace(task_file=path)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP", slice_id="SLICE",
                plan_id=None, plan_anchor_digest=None)
            self.assertIsNone(titles["task_title"])


class SemanticTelemetryPersistenceTests(unittest.TestCase):
    def test_semantic_fields_persisted_and_backward_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "telemetry.jsonl"
            record_dispatch_telemetry(
                root, pool="p", model="m", role="r", ok=True,
                telemetry_path=path, dispatch_id="d1",
                task_title="#  任务  标题", wp_title="WP-X：演示（10 文件）")
            record_dispatch_telemetry(
                root, pool="p", model="m", role="r", ok=True,
                telemetry_path=path, dispatch_id="d2")
            rows, _ = load_dispatch_telemetry(root, telemetry_path=path)
            self.assertEqual(len(rows), 2)
            first = next(row for row in rows if row["dispatch_id"] == "d1")
            second = next(row for row in rows if row["dispatch_id"] == "d2")
            self.assertEqual(first["task_title"], "任务 标题")
            self.assertEqual(first["wp_title"], "WP-X：演示（10 文件）")
            self.assertNotIn("slice_title", first)
            for key in ("task_title", "wp_title", "slice_title"):
                self.assertNotIn(key, second)

    def test_audit_emit_telemetry_persists_plan_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(
                no_record_usage=False, task_file=None,
                task_title=None, wp_title=None, slice_title=None)
            fields = {
                "pool": "pool-a", "model": "model-a", "role": "REVIEW-1",
                "slice_id": "SLICE", "wp_id": "WP-S1",
            }
            dispatch_command._audit_emit_telemetry(
                args, root, fields, "family-a", "policy-digest", 1000,
                ok=True, semantic_state="ok", error_code=None, timed_out=False,
                duration_ms=5, audit_verdict="PASS", token_usage=None,
                cost_estimate=None, credit_multiplier=0, dispatch_id="audit-1",
                plan_id="plan-1", plan_anchor_digest="sha-plan-1")
            records, _ = load_dispatch_telemetry(root)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["plan_id"], "plan-1")
            self.assertEqual(records[0]["plan_anchor_digest"], "sha-plan-1")


class SemanticTitleResolutionTests(unittest.TestCase):
    def _plan_body(self, version: str, wp_title: str) -> str:
        return (
            f"# 冻结实施计划 {version}\n\n"
            f"## 二、工作包\n\n"
            f"### WP-S1：{wp_title}（10 文件）\n\n"
            f"### WP-S2：另一个包\n"
        )

    def _make_request(self, root, name, versions, *, receipt=None, manifest=None):
        req = root / "coordination" / "requests" / name
        req.mkdir(parents=True)
        digests = {}
        for tag, body in versions.items():
            path = req / f"plan-frozen-{tag}.md"
            path.write_text(body, encoding="utf-8")
            digests[tag] = hashlib.sha256(path.read_bytes()).hexdigest()
        if receipt is not None:
            (req / "plan-approval-receipt.json").write_text(
                json.dumps(receipt), encoding="utf-8")
        if manifest is not None:
            (req / "dispatch-manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8")
        return req, digests

    def _write_ledger(self, req, plans):
        payload = {
            "schema": "plan-cross-review-ledger/1",
            "plans": {
                plan_id: {
                    "plan_id": plan_id,
                    "anchor": {"plan_id": plan_id, "plan_sha256": digest},
                }
                for plan_id, digest in plans.items()
            },
            "receipts": {},
        }
        (req / "plan-review-ledger.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def test_multi_version_exact_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {
                    "v1.0": self._plan_body("v1.0", "旧标题"),
                    "v1.1": self._plan_body("v1.1", "新标题"),
                })
            self._write_ledger(req, {
                "demo-2026-v1.0": digests["v1.0"],
                "demo-2026-v1.1": digests["v1.1"],
            })
            result = dispatch_command._resolve_exact_plan_titles(
                root, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.1",
                plan_anchor_digest=digests["v1.1"])
            self.assertEqual(result, ("新标题", "冻结实施计划 v1.1"))

    def test_step2_ledger_mismatch_abstains_without_step3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {
                    "v1.0": self._plan_body("v1.0", "旧标题"),
                    "v1.3": self._plan_body("v1.3", "新标题"),
                })
            self._write_ledger(req, {
                "demo-2026-v1.0": digests["v1.0"],
                "demo-2026-v1.3": digests["v1.3"],
            })
            (req / "plan-approval-receipt.json").write_text(json.dumps({
                "status": "approved", "plan_id": "demo-2026-v1.3",
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(json.dumps({
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            result = dispatch_command._resolve_exact_plan_titles(
                root, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.3",
                plan_anchor_digest=digests["v1.0"])
            self.assertEqual(result, (None, None))

    def test_step3_conflict_abstains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "旧标题")})
            (req / "plan-approval-receipt.json").write_text(
                json.dumps({"status": "approved", "plan_id": "demo-2026-v1.0",
                            "plan_sha256": digests["v1.0"]}), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": "0" * 64}), encoding="utf-8")
            result = dispatch_command._resolve_exact_plan_titles(
                root, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.0", plan_anchor_digest="f" * 64)
            self.assertEqual(result, (None, None))

    def test_step3_aligned_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "旧标题")})
            (req / "plan-approval-receipt.json").write_text(
                json.dumps({"status": "approved", "plan_id": "demo-2026-v1.0",
                            "plan_sha256": digests["v1.0"]}), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": digests["v1.0"]}), encoding="utf-8")
            result = dispatch_command._resolve_exact_plan_titles(
                root, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.0", plan_anchor_digest=None)
            self.assertEqual(result, ("旧标题", "冻结实施计划 v1.0"))

    def test_step2_mismatch_never_falls_through_to_step3_via_semantic_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {
                    "v1.0": self._plan_body("v1.0", "旧标题"),
                    "v1.3": self._plan_body("v1.3", "新标题"),
                })
            self._write_ledger(req, {
                "demo-2026-v1.0": digests["v1.0"],
                "demo-2026-v1.3": digests["v1.3"],
            })
            (req / "plan-approval-receipt.json").write_text(json.dumps({
                "status": "approved", "plan_id": "demo-2026-v1.3",
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            args = argparse.Namespace(task_file=None)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.3",
                plan_anchor_digest=digests["v1.0"])
            self.assertIsNone(titles["wp_title"])
            self.assertIsNone(titles["slice_title"])

    def test_step3_single_side_manifest_binding_via_semantic_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "仅清单")})
            (req / "plan-approval-receipt.json").write_text(
                json.dumps({"status": "approved", "plan_id": "demo-2026-v1.0"}),
                encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": digests["v1.0"]}), encoding="utf-8")
            args = argparse.Namespace(task_file=None)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.0", plan_anchor_digest=None)
            self.assertEqual(titles["wp_title"], "仅清单")
            self.assertEqual(titles["slice_title"], "冻结实施计划 v1.0")

    def test_step3_receipt_manifest_conflict_via_semantic_titles_abstains(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "冲突")})
            (req / "plan-approval-receipt.json").write_text(json.dumps({
                "status": "approved", "plan_id": "demo-2026-v1.0",
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": "0" * 64}), encoding="utf-8")
            args = argparse.Namespace(task_file=None)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.0", plan_anchor_digest=None)
            self.assertIsNone(titles["wp_title"])
            self.assertIsNone(titles["slice_title"])

    def _production_args(self, req, **extra):
        payload = {
            "task_file": req / "task.md", "receipt": None,
            "plan_approval_receipt": None, "plan_id": None,
            "plan_anchor_digest": None, "task_title": None, "wp_title": None,
            "slice_title": None, "no_record_usage": False,
        }
        payload.update(extra)
        return argparse.Namespace(**payload)

    def _emit_audit(self, root, args, dispatch_id):
        fields = {
            "pool": "pool-a", "model": "model-a", "role": "REVIEW-1",
            "slice_id": "SLICE", "wp_id": "WP-S1",
        }
        plan_id, plan_digest = dispatch_command._resolve_approved_plan_binding(
            root, args)
        dispatch_command._audit_emit_telemetry(
            args, root, fields, "family-a", "policy-digest", 1000,
            ok=True, semantic_state="ok", error_code=None, timed_out=False,
            duration_ms=5, audit_verdict="PASS", token_usage=None,
            cost_estimate=None, credit_multiplier=0, dispatch_id=dispatch_id,
            plan_id=plan_id, plan_anchor_digest=plan_digest)
        rows, _ = load_dispatch_telemetry(root)
        return next(row for row in rows if row.get("dispatch_id") == dispatch_id)

    def test_production_manifest_only_binding_extracts_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "仅清单")})
            (req / "task.md").write_text("# 任务标题\n正文", encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": digests["v1.0"]}), encoding="utf-8")
            args = self._production_args(req, plan_id="demo-2026-v1.0")
            binding = dispatch_command._resolve_approved_plan_binding(root, args)
            self.assertEqual(binding, (None, None))
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id=binding[0], plan_anchor_digest=binding[1])
            self.assertEqual(titles["task_title"], "任务标题")
            self.assertEqual(titles["wp_title"], "仅清单")
            self.assertEqual(titles["slice_title"], "冻结实施计划 v1.0")
            row = self._emit_audit(root, args, "audit-manifest")
            self.assertEqual(row["wp_title"], "仅清单")
            self.assertEqual(row["slice_title"], "冻结实施计划 v1.0")
            self.assertNotIn("plan_id", row)
            self.assertNotIn("plan_anchor_digest", row)

    def test_production_manifest_slice_id_only_binding_extracts_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "切片清单")})
            (req / "dispatch-manifest.json").write_text(json.dumps({
                "plan_sha256": digests["v1.0"], "slice_id": "SLICE",
            }), encoding="utf-8")
            args = self._production_args(req)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id=None, plan_anchor_digest=None)
            self.assertEqual(titles["wp_title"], "切片清单")
            self.assertEqual(titles["slice_title"], "冻结实施计划 v1.0")

    def test_production_aligned_receipt_and_manifest_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "双侧一致")})
            self._write_ledger(req, {"demo-2026-v1.0": digests["v1.0"]})
            (req / "task.md").write_text("# 任务标题\n正文", encoding="utf-8")
            (req / "plan-approval-receipt.json").write_text(json.dumps({
                "status": "approved", "plan_id": "demo-2026-v1.0",
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": digests["v1.0"]}), encoding="utf-8")
            args = self._production_args(
                req, plan_id="demo-2026-v1.0",
                plan_anchor_digest=digests["v1.0"])
            binding = dispatch_command._resolve_approved_plan_binding(root, args)
            self.assertEqual(binding, ("demo-2026-v1.0", digests["v1.0"]))
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id=binding[0], plan_anchor_digest=binding[1])
            self.assertEqual(titles["wp_title"], "双侧一致")
            self.assertEqual(titles["slice_title"], "冻结实施计划 v1.0")
            row = self._emit_audit(root, args, "audit-aligned")
            self.assertEqual(row["plan_id"], "demo-2026-v1.0")
            self.assertEqual(row["wp_title"], "双侧一致")

    def test_production_receipt_manifest_conflict_abstains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "冲突")})
            self._write_ledger(req, {"demo-2026-v1.0": digests["v1.0"]})
            (req / "task.md").write_text("# 任务标题\n正文", encoding="utf-8")
            (req / "plan-approval-receipt.json").write_text(json.dumps({
                "status": "approved", "plan_id": "demo-2026-v1.0",
                "plan_sha256": digests["v1.0"],
            }), encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": "0" * 64}), encoding="utf-8")
            args = self._production_args(
                req, plan_id="demo-2026-v1.0",
                plan_anchor_digest=digests["v1.0"])
            binding = dispatch_command._resolve_approved_plan_binding(root, args)
            self.assertEqual(binding, ("demo-2026-v1.0", digests["v1.0"]))
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP-S1", slice_id="SLICE",
                plan_id=binding[0], plan_anchor_digest=binding[1])
            self.assertIsNone(titles["wp_title"])
            self.assertIsNone(titles["slice_title"])
            row = self._emit_audit(root, args, "audit-conflict")
            self.assertNotIn("wp_title", row)
            self.assertNotIn("slice_title", row)
            unbound = self._production_args(
                req, plan_id="demo-2026-v1.0", plan_anchor_digest="wrong")
            self.assertEqual(
                dispatch_command._resolve_approved_plan_binding(root, unbound),
                (None, None))
            fallback = dispatch_command._resolve_dispatch_semantic_titles(
                root, unbound, wp_id="WP-S1", slice_id="SLICE",
                plan_id=None, plan_anchor_digest=None)
            self.assertIsNone(fallback["wp_title"])
            self.assertIsNone(fallback["slice_title"])

    def test_no_inferred_fallback_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task.md").write_text("# 任务标题\n正文", encoding="utf-8")
            args = argparse.Namespace(task_file=root / "task.md")
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="__integration__", slice_id="SLICE",
                plan_id="missing", plan_anchor_digest="f" * 64)
            self.assertEqual(titles["task_title"], "任务标题")
            self.assertIsNone(titles["wp_title"])
            self.assertIsNone(titles["slice_title"])
            for banned in ("跨包集成联调与全链路验收", "开发实现", "任务派发"):
                self.assertNotIn(banned, str(titles))

    def test_step3_one_sided_manifest_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "仅清单")})
            (req / "plan-approval-receipt.json").write_text(
                json.dumps({"status": "approved", "plan_id": "demo-2026-v1.0"}),
                encoding="utf-8")
            (req / "dispatch-manifest.json").write_text(
                json.dumps({"plan_sha256": digests["v1.0"]}), encoding="utf-8")
            result = dispatch_command._resolve_exact_plan_titles(
                root, wp_id="WP-S1", slice_id="SLICE",
                plan_id="demo-2026-v1.0", plan_anchor_digest=None)
            self.assertEqual(result, ("仅清单", "冻结实施计划 v1.0"))

    def test_invalid_utf8_plan_and_unapproved_receipt_abstain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req, digests = self._make_request(
                root, "demo-2026", {"v1.0": self._plan_body("v1.0", "标题")})
            (req / "plan-frozen-bad.md").write_bytes(b"# \xff\xfe\n")
            bad = hashlib.sha256((req / "plan-frozen-bad.md").read_bytes()).hexdigest()
            self.assertEqual(
                dispatch_command._resolve_exact_plan_titles(
                    root, wp_id="WP-S1", slice_id="S",
                    plan_id="demo-2026-v1.0", plan_anchor_digest=bad),
                (None, None))
            (req / "plan-approval-receipt.json").write_text(
                json.dumps({"status": "draft", "plan_id": "demo-2026-v1.0",
                            "plan_sha256": digests["v1.0"]}), encoding="utf-8")
            self.assertEqual(
                dispatch_command._resolve_exact_plan_titles(
                    root, wp_id="WP-S1", slice_id="S",
                    plan_id="demo-2026-v1.0", plan_anchor_digest="f" * 64),
                (None, None))

    def test_explicit_titles_take_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task.md").write_text("# 任务标题\n正文", encoding="utf-8")
            args = argparse.Namespace(
                task_file=root / "task.md", task_title="显式任务",
                wp_title="显式WP", slice_title="显式切片")
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP", slice_id="SLICE",
                plan_id=None, plan_anchor_digest=None)
            self.assertEqual(titles, {
                "task_title": "显式任务", "wp_title": "显式WP",
                "slice_title": "显式切片"})

    def test_out_of_root_task_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            outside = Path(tmp) / "outside.md"
            outside.write_text("# 越界标题\n", encoding="utf-8")
            self.assertIsNone(dispatch_command._safe_read_bounded_head(
                outside, root, max_bytes=4096))
            args = argparse.Namespace(task_file=outside)
            titles = dispatch_command._resolve_dispatch_semantic_titles(
                root, args, wp_id="WP", slice_id="SLICE",
                plan_id=None, plan_anchor_digest=None)
            self.assertIsNone(titles["task_title"])

    def test_relative_task_file_uses_cwd_before_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            sub = root / "sub"
            sub.mkdir(parents=True)
            (root / "task.md").write_text("# 根标题\n", encoding="utf-8")
            (sub / "task.md").write_text("# 子目录标题\n", encoding="utf-8")
            previous = os.getcwd()
            try:
                os.chdir(sub)
                args = argparse.Namespace(task_file=Path("task.md"))
                titles = dispatch_command._resolve_dispatch_semantic_titles(
                    root, args, wp_id="WP", slice_id="SLICE",
                    plan_id=None, plan_anchor_digest=None)
            finally:
                os.chdir(previous)
            self.assertEqual(titles["task_title"], "子目录标题")

    def test_relative_task_file_outside_root_rejected_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "root"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "task.md").write_text("# 根标题\n", encoding="utf-8")
            (outside / "task.md").write_text("# 越界标题\n", encoding="utf-8")
            previous = os.getcwd()
            try:
                os.chdir(outside)
                args = argparse.Namespace(task_file=Path("task.md"))
                titles = dispatch_command._resolve_dispatch_semantic_titles(
                    root, args, wp_id="WP", slice_id="SLICE",
                    plan_id=None, plan_anchor_digest=None)
            finally:
                os.chdir(previous)
            self.assertIsNone(titles["task_title"])

    def test_relative_task_file_falls_back_to_root_when_cwd_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "root"
            empty = base / "empty"
            root.mkdir()
            empty.mkdir()
            (root / "task.md").write_text("# 根标题\n", encoding="utf-8")
            previous = os.getcwd()
            try:
                os.chdir(empty)
                args = argparse.Namespace(task_file=Path("task.md"))
                titles = dispatch_command._resolve_dispatch_semantic_titles(
                    root, args, wp_id="WP", slice_id="SLICE",
                    plan_id=None, plan_anchor_digest=None)
            finally:
                os.chdir(previous)
            self.assertEqual(titles["task_title"], "根标题")

    def test_safe_read_bounded_head_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.md"
            big.write_bytes(b"x" * 5000)
            head = dispatch_command._safe_read_bounded_head(
                big, root, max_bytes=4096)
            self.assertIsNotNone(head)
            self.assertEqual(len(head[0]), 4096)
            self.assertTrue(head[1])
            small = root / "small.md"
            small.write_bytes(b"y" * 100)
            head = dispatch_command._safe_read_bounded_head(
                small, root, max_bytes=4096)
            self.assertEqual(len(head[0]), 100)
            self.assertFalse(head[1])


class WatchedExecSemanticTitleTests(unittest.TestCase):
    def test_watched_exec_writes_safe_basename(self) -> None:
        from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git" / "synodx").mkdir(parents=True)
            parser = argparse.ArgumentParser()
            register_product_subcommands(
                parser.add_subparsers(dest="command", required=True))
            with contextlib.redirect_stdout(io.StringIO()):
                code = execute_product_subcommand(parser.parse_args([
                    "watched-exec", "--cwd", str(root), "--",
                    sys.executable, "-c", "print(1)"]))
            self.assertEqual(code, 0)
            rows, _ = load_dispatch_telemetry(root, include_watched_exec=True)
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0]["task_title"],
                f"watched-exec: {Path(sys.executable).name}")


class _ControlledLeaseProvider:
    """Test-only lease evidence provider verifying all WP-R boundary conditions."""

    def __init__(self, expected_project_id: str, leases: list[dict]) -> None:
        self.expected_project_id = expected_project_id
        self.leases = [dict(item) for item in leases]
        self.calls: list[tuple[dict, object]] = []

    def _positive_int(self, value: object) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        return value

    def _non_empty(self, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text or None

    def __call__(self, latest_record: dict, now_ts: int | float) -> bool:
        self.calls.append((dict(latest_record), now_ts))
        if isinstance(now_ts, bool) or not isinstance(now_ts, (int, float)):
            return False
        rec_pid = self._non_empty(latest_record.get("project_id"))
        rec_slice = self._non_empty(latest_record.get("slice_id"))
        rec_run = self._non_empty(latest_record.get("run_id"))
        rec_dispatch = self._non_empty(latest_record.get("dispatch_id"))
        rec_attempt = self._positive_int(latest_record.get("attempt_index"))
        if (rec_pid != self.expected_project_id or rec_slice is None
                or rec_run is None or rec_dispatch is None or rec_attempt is None):
            return False
        for lease in self.leases:
            lease_attempt = self._positive_int(lease.get("attempt_index"))
            expires_at = lease.get("expires_at")
            if (lease_attempt is None or isinstance(expires_at, bool)
                    or not isinstance(expires_at, (int, float))):
                continue
            if (self._non_empty(lease.get("project_id")) == self.expected_project_id
                    and self._non_empty(lease.get("slice_id")) == rec_slice
                    and self._non_empty(lease.get("run_id")) == rec_run
                    and self._non_empty(lease.get("dispatch_id")) == rec_dispatch
                    and lease_attempt == rec_attempt
                    and now_ts < expires_at):
                return True
        return False


class TaskSummaryActivityEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.config_path = _write_project_config(self.root, {"project_id": "proj-r", "mode": "observe"})
        self.global_path = self.root / "missing-global.json"

    def _append_raw(self, row: dict) -> None:
        path = resolve_dispatch_telemetry_path(self.root, state_dir=self.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        base = {
            "schema": DISPATCH_TELEMETRY_SCHEMA, "ts": 1000,
            "pool": "pool-a", "model": "m1", "role": "EXEC-E2",
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "attempt_index": 1, "ok": False, "timed_out": False,
        }
        base.update(row)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(base, ensure_ascii=False) + "\n")

    def _both_task_summaries(self, *, now_ts=1000, project_id="proj-r",
                             activity_check=None) -> tuple[dict, dict]:
        summary = summarize_dispatch_analytics(
            self.root, now_ts=now_ts, state_dir=self.state,
            project_id=project_id, activity_check=activity_check)
        report = build_execution_cost_report(
            self.root, now_ts=now_ts, window_days=7, state_dir=self.state,
            global_config_path=self.global_path,
            project_config_path=self.config_path,
            project_id=project_id, activity_check=activity_check)
        return summary["task_summary"], report["task_summary"]

    def test_r01_no_evidence_running_or_plain_non_terminal_is_unknown(self) -> None:
        self._append_raw({"dispatch_id": "d-run", "task_terminal": False,
                          "semantic_state": "running", "duration_ms": 50})
        self._append_raw({"dispatch_id": "d-plain", "task_terminal": False,
                          "semantic_state": None, "duration_ms": 60})
        for task in self._both_task_summaries():
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["unknown_tasks"], 2)
            self.assertEqual(task["pending_tasks"], 0)
            self.assertEqual(task["completed_tasks"], 0)
            self.assertIsNone(task["task_success_rate"])
            self.assertIsNone(task["p50_task_duration_ms"])

    def test_r02_retry_succeeds_deduplicates_and_sums_duration(self) -> None:
        self._append_raw({"dispatch_id": "d-retry", "attempt_index": 1,
                          "task_terminal": False, "ok": False, "timed_out": True,
                          "semantic_state": "timed_out", "error_code": "timeout",
                          "duration_ms": 120})
        self._append_raw({"dispatch_id": "d-retry", "attempt_index": 2,
                          "task_terminal": True, "ok": True,
                          "semantic_state": "ok", "duration_ms": 280})
        calls: list = []

        def never_call(rec, now):
            calls.append((rec, now))
            raise AssertionError("terminal retry must not call activity_check")

        for task in self._both_task_summaries(activity_check=never_call):
            self.assertEqual(task["completed_tasks"], 1)
            self.assertEqual(task["succeeded_tasks"], 1)
            self.assertEqual(task["failed_tasks"], 0)
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["pending_tasks"], 0)
            self.assertEqual(task["unknown_tasks"], 0)
            self.assertEqual(task["cancelled_tasks"], 0)
            self.assertEqual(task["task_success_rate"], 1.0)
            self.assertEqual(task["p50_task_duration_ms"], 400.0)
        self.assertEqual(calls, [])

    def test_r03_and_step1_mobile_terminal_overrides_conflicts_and_expired_lease(self) -> None:
        t_cancel = create_task_turn(
            self.root, prompt="cancel me", state_dir=self.state,
            extra_fields={"project_id": "proj-r"})
        cancel_task_turn(self.root, t_cancel["turn_id"], state_dir=self.state)
        t_done = create_task_turn(
            self.root, prompt="done", state_dir=self.state,
            extra_fields={"project_id": "proj-r"})
        from synodx.orchestration.mobile.mobile_task_turn_store import update_task_turn
        update_task_turn(self.root, t_done["turn_id"], {"status": "completed"},
                         state_dir=self.state)
        t_legacy_fail = create_task_turn(
            self.root, prompt="fail", state_dir=self.state,
            extra_fields={"project_id": "proj-r"})
        update_task_turn(self.root, t_legacy_fail["turn_id"], {"status": "failed"},
                         state_dir=self.state)
        t_foreign = create_task_turn(
            self.root, prompt="other", state_dir=self.state,
            extra_fields={"project_id": "proj-other"})
        cancel_task_turn(self.root, t_foreign["turn_id"], state_dir=self.state)

        self._append_raw({
            "source_kind": "mobile_turn", "turn_id": t_cancel["turn_id"],
            "dispatch_id": f"turn:{t_cancel['turn_id']}", "task_terminal": False,
            "ok": False, "timed_out": True, "semantic_state": "timed_out",
            "duration_ms": 99})
        self._append_raw({
            "source_kind": "mobile_turn", "turn_id": t_done["turn_id"],
            "dispatch_id": f"turn:{t_done['turn_id']}", "task_terminal": True,
            "ok": True, "cancelled": True, "semantic_state": "failed",
            "duration_ms": 50})
        self._append_raw({
            "source_kind": "mobile_turn", "turn_id": t_legacy_fail["turn_id"],
            "dispatch_id": f"turn:{t_legacy_fail['turn_id']}",
            "ok": True, "duration_ms": 70})
        self._append_raw({
            "source_kind": "mobile_turn", "turn_id": t_foreign["turn_id"],
            "dispatch_id": f"turn:{t_foreign['turn_id']}", "task_terminal": False,
            "ok": False, "semantic_state": "running"})

        expired = _ControlledLeaseProvider("proj-r", [{
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": f"turn:{t_cancel['turn_id']}",
            "attempt_index": 1, "expires_at": 900,
        }])
        for task in self._both_task_summaries(now_ts=1000, activity_check=expired):
            self.assertEqual(task["cancelled_tasks"], 1)
            self.assertEqual(task["completed_tasks"], 2)
            self.assertEqual(task["succeeded_tasks"], 1)
            self.assertEqual(task["failed_tasks"], 1)
            self.assertEqual(task["unknown_tasks"], 1)
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["task_success_rate"], 0.5)
            self.assertEqual(task["p50_task_duration_ms"], 60.0)
        called_ids = {rec["dispatch_id"] for rec, _now in expired.calls}
        self.assertEqual(called_ids, {f"turn:{t_foreign['turn_id']}"})

    def test_r04_wrong_attempt_and_provider_boundaries_both_entrypoints(self) -> None:
        self._append_raw({"dispatch_id": "d-valid", "attempt_index": 2,
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-wrong-attempt", "attempt_index": 1,
                          "task_terminal": False, "semantic_state": "timed_out",
                          "timed_out": True})
        self._append_raw({"dispatch_id": "d-wrong-attempt", "attempt_index": 2,
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-wrong-slice", "slice_id": "slice-other",
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-wrong-run", "run_id": "run-other",
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-missing-run", "run_id": None,
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-zero-attempt", "attempt_index": 0,
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-unlinked-pid", "project_id": None,
                          "task_terminal": False, "semantic_state": "running"})
        provider = _ControlledLeaseProvider("proj-r", [
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-valid", "attempt_index": 2, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-wrong-attempt", "attempt_index": 1, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-wrong-slice", "attempt_index": 1, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-wrong-run", "attempt_index": 1, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-missing-run", "attempt_index": 1, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-zero-attempt", "attempt_index": 0, "expires_at": 2000},
            {"project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
             "dispatch_id": "d-unlinked-pid", "attempt_index": 1, "expires_at": 2000},
        ])
        for task in self._both_task_summaries(now_ts=1500, activity_check=provider):
            self.assertEqual(task["in_progress_tasks"], 1)
            self.assertEqual(task["unknown_tasks"], 6)
            self.assertEqual(task["pending_tasks"], 0)
            self.assertEqual(task["completed_tasks"], 0)

    def test_fixed_clock_valid_and_exact_expiry_boundary_both_entrypoints(self) -> None:
        self._append_raw({"dispatch_id": "d-clock", "attempt_index": 1,
                          "task_terminal": False, "semantic_state": "running"})
        provider = _ControlledLeaseProvider("proj-r", [{
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": "d-clock", "attempt_index": 1, "expires_at": 2000,
        }])
        for task in self._both_task_summaries(now_ts=1999, activity_check=provider):
            self.assertEqual(task["in_progress_tasks"], 1)
            self.assertEqual(task["unknown_tasks"], 0)
        for task in self._both_task_summaries(now_ts=2000, activity_check=provider):
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["unknown_tasks"], 1)

    def test_fractional_now_ts_precision_both_entrypoints_and_default_clock(self) -> None:
        from synodx.storage.analytics import dispatch_analytics as da_mod

        self._append_raw({"dispatch_id": "d-frac", "attempt_index": 1, "ts": 1900,
                          "task_terminal": False, "semantic_state": "running"})
        lease = [{
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": "d-frac", "attempt_index": 1, "expires_at": 2000.5,
        }]
        for now_val, expected_live in ((2000.2, 1), (2000.5, 0), (2000.8, 0)):
            provider = _ControlledLeaseProvider("proj-r", lease)
            summary = summarize_dispatch_analytics(
                self.root, now_ts=now_val, state_dir=self.state,
                project_id="proj-r", activity_check=provider)
            report = build_execution_cost_report(
                self.root, now_ts=now_val, window_days=7, state_dir=self.state,
                global_config_path=self.global_path,
                project_config_path=self.config_path,
                project_id="proj-r", activity_check=provider)
            self.assertEqual(summary["generated_at"], 2000)
            self.assertEqual(report["generated_at"], 2000)
            self.assertEqual(report["since_ts"], 2000 - 7 * 86400)
            self.assertEqual([now for _rec, now in provider.calls], [now_val, now_val])
            for task in (summary["task_summary"], report["task_summary"]):
                self.assertEqual(task["in_progress_tasks"], expected_live)
                self.assertEqual(task["unknown_tasks"], 1 - expected_live)

        p_sum = _ControlledLeaseProvider("proj-r", lease)
        with mock.patch.object(da_mod.time, "time",
                               side_effect=[2000.8, 2009.0]) as tmock:
            summary = summarize_dispatch_analytics(
                self.root, state_dir=self.state, project_id="proj-r",
                activity_check=p_sum)
        self.assertEqual(tmock.call_count, 1)
        self.assertEqual(summary["generated_at"], 2000)
        self.assertEqual([now for _rec, now in p_sum.calls], [2000.8])
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(summary["task_summary"]["unknown_tasks"], 1)

        p_rep = _ControlledLeaseProvider("proj-r", lease)
        with mock.patch.object(da_mod.time, "time",
                               side_effect=[2000.8, 2009.0]) as tmock:
            report = build_execution_cost_report(
                self.root, window_days=7, state_dir=self.state,
                global_config_path=self.global_path,
                project_config_path=self.config_path,
                project_id="proj-r", activity_check=p_rep)
        self.assertEqual(tmock.call_count, 1)
        self.assertEqual(report["generated_at"], 2000)
        self.assertEqual(report["since_ts"], 2000 - 7 * 86400)
        self.assertEqual([now for _rec, now in p_rep.calls], [2000.8])
        self.assertEqual(report["task_summary"]["in_progress_tasks"], 0)
        self.assertEqual(report["task_summary"]["unknown_tasks"], 1)

    def test_single_clock_sampling_and_explicit_now_ts_priority(self) -> None:
        self._append_raw({"dispatch_id": "d-live", "attempt_index": 1, "ts": 1900,
                          "task_terminal": False, "semantic_state": "running"})
        self._append_raw({"dispatch_id": "w-1", "source_kind": "watched_exec",
                          "ts": 1900, "task_terminal": True, "ok": True})
        lease = [{
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": "d-live", "attempt_index": 1, "expires_at": 2000,
        }]
        from synodx.storage.analytics import dispatch_analytics as da_mod

        p1 = _ControlledLeaseProvider("proj-r", lease)
        with mock.patch.object(da_mod.time, "time",
                               side_effect=[1999.0, 2005.0, 2010.0]) as tmock:
            summary = summarize_dispatch_analytics(
                self.root, state_dir=self.state, project_id="proj-r",
                activity_check=p1)
        self.assertEqual(tmock.call_count, 1)
        self.assertEqual(summary["generated_at"], 1999)
        self.assertEqual([now for _rec, now in p1.calls], [1999])
        self.assertEqual(summary["task_summary"]["in_progress_tasks"], 1)

        p2 = _ControlledLeaseProvider("proj-r", lease)
        with mock.patch.object(da_mod.time, "time",
                               side_effect=[1999.0, 2005.0, 2010.0]) as tmock:
            report = build_execution_cost_report(
                self.root, window_days=7, state_dir=self.state,
                global_config_path=self.global_path,
                project_config_path=self.config_path,
                project_id="proj-r", activity_check=p2)
        self.assertEqual(tmock.call_count, 1)
        self.assertEqual(report["generated_at"], 1999)
        self.assertEqual(report["since_ts"], 1999 - 7 * 86400)
        self.assertEqual([now for _rec, now in p2.calls], [1999])
        self.assertEqual(report["task_summary"]["in_progress_tasks"], 1)

        p3 = _ControlledLeaseProvider("proj-r", lease)
        with mock.patch.object(da_mod.time, "time",
                               side_effect=AssertionError("must not call time.time")):
            s_exp, r_exp = self._both_task_summaries(now_ts=2000, activity_check=p3)
        self.assertEqual(s_exp["unknown_tasks"], 1)
        self.assertEqual(r_exp["unknown_tasks"], 1)

    def test_callback_non_strict_true_and_exception_isolation_both_entrypoints(self) -> None:
        for idx in range(5):
            self._append_raw({"dispatch_id": f"d-nonbool-{idx}",
                              "task_terminal": False, "semantic_state": "running"})
        returns = {
            "d-nonbool-0": 1, "d-nonbool-1": "true",
            "d-nonbool-2": {"active": True}, "d-nonbool-3": None,
            "d-nonbool-4": False,
        }
        for task in self._both_task_summaries(
                activity_check=lambda rec, _now: returns[rec["dispatch_id"]]):
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["unknown_tasks"], 5)

        self._append_raw({"dispatch_id": "d-boom", "task_terminal": False,
                          "semantic_state": "running"})
        self._append_raw({"dispatch_id": "d-after-boom", "task_terminal": False,
                          "semantic_state": "running"})

        def flaky(rec, _now):
            if rec["dispatch_id"] == "d-boom":
                raise RuntimeError("lease backend unavailable")
            return rec["dispatch_id"] == "d-after-boom"

        for task in self._both_task_summaries(activity_check=flaky):
            self.assertEqual(task["in_progress_tasks"], 1)
            self.assertEqual(task["unknown_tasks"], 6)

    def test_step2_dispatch_terminal_conflicts_and_legacy_compat(self) -> None:
        self._append_raw({"dispatch_id": "t-ok", "task_terminal": True,
                          "ok": True, "semantic_state": "ok", "duration_ms": 100})
        self._append_raw({"dispatch_id": "t-fail", "task_terminal": True,
                          "ok": False, "semantic_state": "failed", "duration_ms": 300})
        self._append_raw({"dispatch_id": "t-cancel", "task_terminal": True,
                          "ok": False, "cancelled": True, "duration_ms": 10})
        self._append_raw({"dispatch_id": "c-ok-cancel", "task_terminal": True,
                          "ok": True, "cancelled": True})
        self._append_raw({"dispatch_id": "c-ok-fail", "task_terminal": True,
                          "ok": True, "semantic_state": "failed"})
        self._append_raw({"dispatch_id": "c-false-ok", "task_terminal": True,
                          "ok": False, "semantic_state": "ok"})
        self._append_raw({"dispatch_id": "c-dup-attempt", "attempt_index": 1,
                          "task_terminal": True, "ok": True, "ts": 1000})
        self._append_raw({"dispatch_id": "c-dup-attempt", "attempt_index": 1,
                          "task_terminal": True, "ok": False, "ts": 1001})
        self._append_raw({"dispatch_id": "leg-ok", "ok": True, "duration_ms": 200})
        self._append_raw({"dispatch_id": "leg-fail", "ok": False, "duration_ms": 400})
        self._append_raw({"dispatch_id": "leg-cancel", "ok": False, "cancelled": True})

        calls: list = []

        def forbid_cb(rec, now):
            calls.append((rec, now))
            return True

        for task in self._both_task_summaries(activity_check=forbid_cb):
            self.assertEqual(task["completed_tasks"], 4)
            self.assertEqual(task["succeeded_tasks"], 2)
            self.assertEqual(task["failed_tasks"], 2)
            self.assertEqual(task["cancelled_tasks"], 2)
            self.assertEqual(task["unknown_tasks"], 4)
            self.assertEqual(task["pending_tasks"], 0)
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["task_success_rate"], 0.5)
            self.assertEqual(task["p50_task_duration_ms"], 250.0)
        self.assertEqual(calls, [])

    def test_verification_failure_terminal_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)

            def summarize_rows(name: str, rows: list[dict]) -> tuple[dict, dict]:
                root = base_dir / name
                state = root / "state"
                config = _write_project_config(root, {"project_id": "proj-v"})
                path = resolve_dispatch_telemetry_path(root, state_dir=state)
                path.parent.mkdir(parents=True, exist_ok=True)
                for row in rows:
                    payload = {
                        "schema": DISPATCH_TELEMETRY_SCHEMA, "ts": 1000,
                        "pool": "pool-a", "model": "m1", "role": "EXEC-E2",
                        "project_id": "proj-v", "slice_id": "slice-v",
                        "run_id": "run-v", "attempt_index": 1,
                        "timed_out": False, "task_terminal": True,
                    }
                    payload.update(row)
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                summary = summarize_dispatch_analytics(
                    root, now_ts=1000, state_dir=state, project_id="proj-v")
                report = build_execution_cost_report(
                    root, now_ts=1000, window_days=7, state_dir=state,
                    global_config_path=root / "missing-global.json",
                    project_config_path=config, project_id="proj-v")
                return summary["task_summary"], report

            real = {
                "dispatch_id": "verify-real", "ok": False,
                "semantic_state": "ok", "error_code": "verification_failed",
                "scheduling_decision": {
                    "invocation_ok": True, "verification_ok": False,
                },
            }
            task, report = summarize_rows("real", [real])
            self.assertEqual(task["completed_tasks"], 1)
            self.assertEqual(task["failed_tasks"], 1)
            self.assertEqual(task["unknown_tasks"], 0)
            self.assertEqual(
                report["runtime_failures"]["by_code"]["verification_failed"], 1)

            compact = {
                "dispatch_id": "verify-compact", "ok": False,
                "semantic_state": "ok", "error_code": "verification_failed",
            }
            task, _ = summarize_rows("compact", [compact])
            self.assertEqual((task["completed_tasks"], task["failed_tasks"],
                              task["unknown_tasks"]), (1, 1, 0))

            common = {"ok": False, "semantic_state": "ok",
                      "error_code": "verification_failed"}
            negatives = [
                {"dispatch_id": "neg-bare", "ok": False, "semantic_state": "ok"},
                {"dispatch_id": "neg-timeout", "ok": False,
                 "semantic_state": "ok", "error_code": "timeout"},
                {**common, "dispatch_id": "neg-decision-true",
                 "scheduling_decision": {"verification_ok": True}},
                {**common, "dispatch_id": "neg-decision-none",
                 "scheduling_decision": {"verification_ok": None}},
                {**common, "dispatch_id": "neg-top-true",
                 "verification_ok": True},
                {**common, "dispatch_id": "neg-completed",
                 "status": "completed"},
                {**common, "dispatch_id": "neg-cancel", "cancelled": True},
            ]
            for index, row in enumerate(negatives):
                task, _ = summarize_rows(f"neg-{index}", [row])
                self.assertEqual(
                    (task["completed_tasks"], task["failed_tasks"],
                     task["unknown_tasks"]), (0, 0, 1), msg=row["dispatch_id"])

    def test_step3_non_terminal_conflicts_and_failed_exit_skip_callback(self) -> None:
        self._append_raw({"dispatch_id": "nt-ok-true", "task_terminal": False,
                          "ok": True})
        self._append_raw({"dispatch_id": "nt-cancel", "task_terminal": False,
                          "ok": False, "cancelled": True})
        self._append_raw({"dispatch_id": "nt-timed-out", "task_terminal": False,
                          "ok": False, "timed_out": True})
        self._append_raw({"dispatch_id": "nt-failed-state", "task_terminal": False,
                          "ok": False, "semantic_state": "failed",
                          "error_code": "executor_exit"})
        self._append_raw({"dispatch_id": "nt-exit-code", "task_terminal": False,
                          "ok": False, "exit_code": 2})
        self._append_raw({"dispatch_id": "nt-wait-and-run", "task_terminal": False,
                          "ok": False, "semantic_state": "queued", "status": "running"})
        self._append_raw({"dispatch_id": "nt-paused-and-run", "task_terminal": False,
                          "ok": False, "paused_deferred": True,
                          "semantic_state": "running"})
        self._append_raw({"dispatch_id": "nt-same-attempt-split", "attempt_index": 1,
                          "task_terminal": False, "ok": False,
                          "semantic_state": "queued", "ts": 1000})
        self._append_raw({"dispatch_id": "nt-same-attempt-split", "attempt_index": 1,
                          "task_terminal": False, "ok": False,
                          "semantic_state": "running", "ts": 1001})

        called: list = []

        def always_true(rec, now):
            called.append((rec, now))
            return True

        for task in self._both_task_summaries(activity_check=always_true):
            self.assertEqual(task["unknown_tasks"], 8)
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["pending_tasks"], 0)
            self.assertEqual(task["completed_tasks"], 0)
            self.assertEqual(task["cancelled_tasks"], 0)
        self.assertEqual(called, [])

    def test_step4_pending_states_never_call_activity_check(self) -> None:
        self._append_raw({"dispatch_id": "p-queued", "task_terminal": False,
                          "ok": False, "semantic_state": "queued"})
        self._append_raw({"dispatch_id": "p-approval", "task_terminal": False,
                          "ok": False, "semantic_state": "awaiting_approval"})
        self._append_raw({"dispatch_id": "p-paused", "task_terminal": False,
                          "ok": False, "semantic_state": "paused"})
        self._append_raw({"dispatch_id": "p-paused-flag", "task_terminal": False,
                          "ok": False, "paused_deferred": True})
        called: list = []

        def always_true(rec, now):
            called.append((rec, now))
            return True

        for task in self._both_task_summaries(activity_check=always_true):
            self.assertEqual(task["pending_tasks"], 4)
            self.assertEqual(task["in_progress_tasks"], 0)
            self.assertEqual(task["unknown_tasks"], 0)
            self.assertEqual(task["completed_tasks"], 0)
            self.assertEqual(task["cancelled_tasks"], 0)
            self.assertIsNone(task["task_success_rate"])
            self.assertIsNone(task["p50_task_duration_ms"])
        self.assertEqual(called, [])

    def test_conservation_viewer_whitelist_no_raw_leak_and_no_trace_import(self) -> None:
        import ast
        from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_analytics_for_viewer

        self._append_raw({"dispatch_id": "g-ok", "task_terminal": True,
                          "ok": True, "duration_ms": 100})
        self._append_raw({"dispatch_id": "g-fail", "task_terminal": True,
                          "ok": False, "duration_ms": 500})
        self._append_raw({"dispatch_id": "g-cancel", "task_terminal": True,
                          "ok": False, "cancelled": True, "duration_ms": 1})
        self._append_raw({"dispatch_id": "g-wait", "task_terminal": False,
                          "ok": False, "semantic_state": "queued", "duration_ms": 2})
        self._append_raw({"dispatch_id": "g-live", "task_terminal": False,
                          "ok": False, "semantic_state": "running", "duration_ms": 3})
        self._append_raw({"dispatch_id": "g-unk", "task_terminal": False,
                          "ok": False, "semantic_state": "running", "duration_ms": 4})
        self._append_raw({"dispatch_id": "g-audit", "role": "REVIEW-1",
                          "audit_verdict": "PASS", "task_terminal": True, "ok": True})
        provider = _ControlledLeaseProvider("proj-r", [{
            "project_id": "proj-r", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": "g-live", "attempt_index": 1, "expires_at": 2000,
        }])
        summary = summarize_dispatch_analytics(
            self.root, now_ts=1500, state_dir=self.state,
            project_id="proj-r", activity_check=provider)
        report = build_execution_cost_report(
            self.root, now_ts=1500, window_days=7, state_dir=self.state,
            global_config_path=self.global_path,
            project_config_path=self.config_path,
            project_id="proj-r", activity_check=provider)
        for task in (summary["task_summary"], report["task_summary"]):
            self.assertEqual(task["completed_tasks"],
                             task["succeeded_tasks"] + task["failed_tasks"])
            total_groups = (
                task["completed_tasks"] + task["cancelled_tasks"]
                + task["pending_tasks"] + task["unknown_tasks"]
                + task["in_progress_tasks"])
            self.assertEqual(total_groups, 6)
            self.assertEqual(
                (task["succeeded_tasks"], task["failed_tasks"],
                 task["cancelled_tasks"], task["pending_tasks"],
                 task["unknown_tasks"], task["in_progress_tasks"]),
                (1, 1, 1, 1, 1, 1))
            self.assertEqual(task["task_success_rate"], 0.5)
            self.assertEqual(task["p50_task_duration_ms"], 300.0)
            serialized = json.dumps(task, ensure_ascii=False)
            for forbidden in ("g-live", "g-unk", "run-1", "expires_at"):
                self.assertNotIn(forbidden, serialized)

        redacted = redact_analytics_for_viewer(summary)
        self.assertEqual(set(redacted["task_summary"]), {
            "completed_tasks", "succeeded_tasks", "failed_tasks",
            "in_progress_tasks", "cancelled_tasks", "task_success_rate",
            "p50_task_duration_ms", "audit_calls", "audit_succeeded",
            "audit_failed", "free_share_known_count", "free_share_total_known",
            "known_free_call_share"})

        src = (Path(__file__).resolve().parents[1]
               / "synodx" / "storage" / "analytics" / "dispatch_analytics.py")
        tree = ast.parse(src.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(alias.name for alias in node.names)
        for name in imported:
            self.assertNotIn("trace", name.lower())

    def test_edge_cases_mixed_terminal_wrong_project_lease_corrupt_turn_and_window_clock(
        self,
    ) -> None:
        from synodx.storage.analytics import dispatch_analytics as da_mod
        from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir

        # Mixed task_terminal True/False on same latest attempt -> unknown, no callback.
        self._append_raw({"dispatch_id": "d-mixed-term", "attempt_index": 1,
                          "task_terminal": True, "ok": True, "ts": 700_000})
        self._append_raw({"dispatch_id": "d-mixed-term", "attempt_index": 1,
                          "task_terminal": False, "ok": False,
                          "semantic_state": "running", "ts": 700_001})
        # Lease belongs to another project -> provider rejects -> unknown.
        self._append_raw({"dispatch_id": "d-wrong-proj-lease", "attempt_index": 1,
                          "task_terminal": False, "ok": False,
                          "semantic_state": "running", "ts": 700_000})
        # Corrupt mobile turn JSON -> fails closed, does not fake terminal.
        turns_dir = resolve_turn_store_dir(self.root, self.state)
        turns_dir.mkdir(parents=True, exist_ok=True)
        (turns_dir / "trn-corrupt.json").write_text("{bad-json", encoding="utf-8")
        self._append_raw({"source_kind": "mobile_turn", "turn_id": "trn-corrupt",
                          "dispatch_id": "turn:trn-corrupt", "attempt_index": 1,
                          "task_terminal": False, "ok": False,
                          "semantic_state": "running", "ts": 700_000})
        # Boundary record right on cutoff (stamp - 7*86400) for both main and watched.
        stamp = 7 * 86400 + 700_000
        self._append_raw({"dispatch_id": "d-boundary", "attempt_index": 1,
                          "task_terminal": True, "ok": True, "ts": 700_000})
        self._append_raw({"dispatch_id": "w-boundary", "source_kind": "watched_exec",
                          "attempt_index": 1, "task_terminal": True,
                          "ok": True, "ts": 700_000})

        provider = _ControlledLeaseProvider("proj-r", [{
            "project_id": "proj-other", "slice_id": "slice-r", "run_id": "run-1",
            "dispatch_id": "d-wrong-proj-lease", "attempt_index": 1,
            "expires_at": stamp + 100,
        }])
        with mock.patch.object(da_mod.time, "time",
                               side_effect=[float(stamp), float(stamp + 10)]) as tmock:
            report = build_execution_cost_report(
                self.root, window_days=7, state_dir=self.state,
                global_config_path=self.global_path,
                project_config_path=self.config_path,
                project_id="proj-r", activity_check=provider)
        self.assertEqual(tmock.call_count, 1)
        self.assertEqual(report["watched_exec_runs"]["total"], 1)
        task = report["task_summary"]
        self.assertEqual(task["completed_tasks"], 1)
        self.assertEqual(task["succeeded_tasks"], 1)
        self.assertEqual(task["unknown_tasks"], 3)
        self.assertEqual(task["in_progress_tasks"], 0)
        self.assertEqual(task["pending_tasks"], 0)
        called_ids = {rec["dispatch_id"] for rec, _now in provider.calls}
        self.assertEqual(called_ids, {"d-wrong-proj-lease", "turn:trn-corrupt"})

        summary = summarize_dispatch_analytics(
            self.root, window_days=7, now_ts=stamp, state_dir=self.state,
            project_id="proj-r", activity_check=provider)
        self.assertEqual(summary["task_summary"]["completed_tasks"], 1)
        self.assertEqual(summary["task_summary"]["unknown_tasks"], 3)
        self.assertEqual(summary["watched_exec_runs"]["total"], 1)


class SemanticPlanTitlesAndSliceStatsTests(unittest.TestCase):
    """semantic_plan_titles_and_slice_stats@1.3 titles and dual-scope stats."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"
        _write_project_config(self.root)

    def _append_raw(self, row: dict) -> None:
        path = resolve_dispatch_telemetry_path(self.root, state_dir=self.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        base = {
            "schema": DISPATCH_TELEMETRY_SCHEMA, "ts": 1000,
            "pool": "pool-free", "model": "model-free", "role": "EXEC-E2",
            "project_id": "proj-test", "attempt_index": 1, "ok": True,
            "task_terminal": True, "credit_multiplier": 0.0,
        }
        base.update(row)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(base, ensure_ascii=False) + "\n")

    def _summary(self, **extra):
        return summarize_dispatch_analytics(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", **extra)

    def test_parse_plan_wp_titles_frontmatter_headings_and_redaction(self):
        text = (
            "---\ntitle: 冻结计划\n---\n"
            "### WP-OLD: 旧式底座说明\n"
            "### 2.1 `WP-ALPHA`（核心底座，2 文件）\n"
            "### 2.2 `WP-BETA` - 语义标题（3 文件）\n"
            "### 2.3 `WP-GAMMA`：脱敏Bearer sk-secret123 与 token=abc123（2 文件）\n"
            "### 3. `WP-DELTA` — 尾部文件数清理（3 files）\n"
        )
        parsed = parse_plan_wp_titles(text)
        self.assertEqual(parsed["WP-OLD"], "旧式底座说明")
        self.assertEqual(parsed["WP-ALPHA"], "核心底座")
        self.assertEqual(parsed["WP-BETA"], "语义标题")
        self.assertEqual(parsed["WP-DELTA"], "尾部文件数清理")
        self.assertEqual(parsed["WP-GAMMA"], "脱敏")
        for secret in ("sk-secret123", "token=abc123", "2 文件"):
            self.assertNotIn(secret, parsed["WP-GAMMA"])
        self.assertEqual(
            parse_plan_wp_titles("### WP-NOFM: 无头声明\n"),
            {"WP-NOFM": "无头声明"})
        self.assertEqual(parse_plan_wp_titles("---\nunclosed\n### WP-X: 标题"), {})

    def test_parse_plan_wp_titles_table_description_fallback(self):
        text = (
            "| WP ID | 说明 | 属性 |\n"
            "| --- | --- | --- |\n"
            "| `WP-TABLE-A` | 表格语义标题（2 文件） | domain_module |\n"
            "| `WP-TABLE-B` | synodx/foo.py, synodx/bar.py | test_scaffold |\n"
            "| WP-TABLE-C | 说明列回退 | adapter_integration |\n"
            "| `WP-TABLE-D` | 表格回退标题 | domain_module |\n"
            "### 1. `WP-TABLE-D`（头部语义标题，1 文件）\n"
        )
        parsed = parse_plan_wp_titles(text)
        self.assertEqual(parsed["WP-TABLE-A"], "表格语义标题")
        self.assertEqual(parsed["WP-TABLE-C"], "说明列回退")
        self.assertEqual(parsed["WP-TABLE-D"], "头部语义标题")
        self.assertNotIn("WP-TABLE-B", parsed)

    def test_parse_plan_wp_titles_table_skips_sha_and_headingless(self):
        sha = "a" * 64
        text = (
            "### WP-NO-TITLE\n"
            "### `WP-NO-TITLE-COLON`：\n"
            "### `WP-NO-TITLE-PATH` synodx/foo.py\n"
            f"### `WP-NO-TITLE-SHA` {sha}\n"
            "| WP ID | SHA-256 | 说明 |\n"
            "| --- | --- | --- |\n"
            f"| `WP-NO-TITLE` | `{sha}` | 无标题章节后的表格标题 |\n"
            f"| `WP-TABLE-SHA` | {sha} | SHA 列被跳过 |\n"
            f"| WP-NO-TITLE-COLON | {sha} | 仅冒号无标题章节后表格 |\n"
            f"| WP-NO-TITLE-PATH | {sha} | 纯路径无标题章节后表格 |\n"
            f"| WP-NO-TITLE-SHA | {sha} | 纯哈希无标题章节后表格 |\n"
        )
        parsed = parse_plan_wp_titles(text)
        self.assertEqual(parsed["WP-NO-TITLE"], "无标题章节后的表格标题")
        self.assertEqual(parsed["WP-TABLE-SHA"], "SHA 列被跳过")
        self.assertEqual(parsed["WP-NO-TITLE-COLON"], "仅冒号无标题章节后表格")
        self.assertEqual(parsed["WP-NO-TITLE-PATH"], "纯路径无标题章节后表格")
        self.assertEqual(parsed["WP-NO-TITLE-SHA"], "纯哈希无标题章节后表格")
        headerless = (
            f"| WP-HEADERLESS | {sha} | 无表头纯 SHA 回退 |\n"
        )
        parsed_headerless = parse_plan_wp_titles(headerless)
        self.assertEqual(
            parsed_headerless["WP-HEADERLESS"], "无表头纯 SHA 回退")

    def test_advisory_failure_without_verdict_isolated_and_counted(self):
        self._append_raw({
            "dispatch_id": "exec-ok", "slice_id": "slice-a",
            "wp_id": "WP-A", "duration_ms": 100,
        })
        self._append_raw({
            "dispatch_id": "adv-fail", "slice_id": "slice-a",
            "wp_id": "WP-B", "role": "ADVISORY-1", "ok": False,
            "task_terminal": True, "duration_ms": 9000,
        })
        summary = self._summary()
        task = summary["task_summary"]
        self.assertEqual(task["completed_tasks"], 1)
        self.assertEqual(task["succeeded_tasks"], 1)
        self.assertEqual(task["failed_tasks"], 0)
        self.assertEqual(task["unknown_tasks"], 0)
        self.assertEqual(task["p50_task_duration_ms"], 100.0)
        self.assertEqual(task["audit_calls"], 1)
        self.assertEqual(task["audit_failed"], 1)
        self.assertEqual(task["audit_succeeded"], 0)
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 1)
        self.assertEqual(slice_task["succeeded_tasks"], 1)
        self.assertEqual(slice_task["failed_tasks"], 0)
        self.assertEqual(slice_task["audit_calls"], 1)
        self.assertEqual(slice_task["p50_task_wall_duration_ms"], 100.0)

    def test_pure_audit_slice_zero_tasks_and_duration_ignored(self):
        rows = (
            ("audit-r1", "REVIEW-1", True, 1000),
            ("audit-sup", "SUP-1", True, 5000),
            ("audit-adv", "ADVISORY-1", False, 9000),
        )
        for dispatch_id, role, ok, duration_ms in rows:
            self._append_raw({
                "dispatch_id": dispatch_id, "slice_id": "slice-audit-only",
                "wp_id": "WP-A", "role": role, "ok": ok,
                "duration_ms": duration_ms,
            })
        summary = self._summary()
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 0)
        self.assertEqual(slice_task["completed_tasks"], 0)
        self.assertEqual(slice_task["failed_tasks"], 0)
        self.assertEqual(slice_task["unknown_tasks"], 0)
        self.assertEqual(slice_task["unattributed_dispatch_count"], 0)
        self.assertIsNone(slice_task["p50_task_wall_duration_ms"])
        self.assertEqual(slice_task["audit_calls"], 3)
        task = summary["task_summary"]
        self.assertEqual(task["completed_tasks"], 0)
        self.assertEqual(task["unknown_tasks"], 0)
        self.assertIsNone(task["p50_task_duration_ms"])
        self.assertEqual(task["audit_calls"], 3)
        self.assertEqual(task["audit_failed"], 1)

    def test_slice_id_filter_hits_dispatch_slice_map_records(self):
        self._append_raw({
            "dispatch_id": "d-mapped", "wp_id": "WP-A",
            "slice_id": None, "duration_ms": 20,
        })
        self._append_raw({
            "dispatch_id": "d-other", "wp_id": "WP-B",
            "slice_id": None, "duration_ms": 30,
        })
        summary = self._summary(
            slice_id="slice-mapped",
            dispatch_slice_map={"d-mapped": "slice-mapped"})
        self.assertEqual(summary["slice_id"], "slice-mapped")
        self.assertEqual(summary["overall"]["attempts"], 1)
        task = summary["task_summary"]
        self.assertEqual(task["completed_tasks"], 1)
        self.assertEqual(task["succeeded_tasks"], 1)
        self.assertEqual(task["failed_tasks"], 0)
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 1)
        self.assertEqual(slice_task["succeeded_tasks"], 1)
        self.assertEqual(slice_task["failed_tasks"], 0)
        self.assertEqual(slice_task["unattributed_dispatch_count"], 0)

    def test_multi_dispatch_same_wp_latest_success_reduces_succeeded(self):
        specs = (
            ("d-old-fail", 1000, False, 50),
            ("d-mid-fail", 2000, False, 70),
            ("d-new-ok", 3000, True, 90),
        )
        for dispatch_id, ts, ok, duration_ms in specs:
            self._append_raw({
                "dispatch_id": dispatch_id, "slice_id": "slice-retry",
                "wp_id": "WP-RETRY", "ok": ok, "task_terminal": True,
                "duration_ms": duration_ms, "ts": ts,
            })
        slice_task = self._summary()["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 1)
        self.assertEqual(slice_task["succeeded_tasks"], 1)
        self.assertEqual(slice_task["failed_tasks"], 0)
        self.assertEqual(slice_task["unknown_tasks"], 0)
        self.assertEqual(slice_task["task_success_rate"], 1.0)

    def test_retry_regression_old_failed_long_dispatch_then_ts_fast_success(self):
        self._append_raw({
            "dispatch_id": "d-old-fail-long", "slice_id": "slice-ts-retry",
            "wp_id": "WP-TS-RETRY", "ok": False, "task_terminal": True,
            "duration_ms": 1_000_000, "ts": 1000,
        })
        self._append_raw({
            "dispatch_id": "d-new-ok-fast", "slice_id": "slice-ts-retry",
            "wp_id": "WP-TS-RETRY", "ok": True, "task_terminal": True,
            "duration_ms": 10, "ts": 1100,
        })
        slice_task = self._summary()["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 1)
        self.assertEqual(slice_task["succeeded_tasks"], 1)
        self.assertEqual(slice_task["failed_tasks"], 0)
        self.assertEqual(slice_task["unknown_tasks"], 0)

    def test_reduce_slice_task_status_priority_order(self):
        self.assertEqual(_reduce_slice_task_status([]), "unknown")
        self.assertEqual(_reduce_slice_task_status(["failed", "in_progress",
                                                    "pending", "succeeded"]), "failed")
        self.assertEqual(_reduce_slice_task_status(["in_progress", "pending",
                                                    "succeeded"]), "in_progress")
        self.assertEqual(_reduce_slice_task_status(["pending", "succeeded"]), "pending")
        self.assertEqual(_reduce_slice_task_status(["cancelled", "cancelled"]), "cancelled")
        self.assertEqual(_reduce_slice_task_status(["succeeded", "succeeded"]), "succeeded")
        self.assertEqual(_reduce_slice_task_status(["succeeded", "unknown"]), "unknown")
        self.assertEqual(_reduce_slice_task_status(["cancelled", "succeeded"]), "unknown")

    def _seed_reduction_slices(self):
        def row(did, slice_id, wp_id, **extra):
            payload = {"dispatch_id": did, "slice_id": slice_id,
                       "wp_id": wp_id, "duration_ms": 20}
            payload.update(extra)
            self._append_raw(payload)

        row("d-fail-a", "slice-fail", "WP-A",
            cost_estimate={"usage_source": "runtime_reported",
                           "cost_source": "pricing_table", "cost_usd": 1.25},
            token_usage={"usage_source": "runtime_reported",
                         "input_tokens": 100, "output_tokens": 20,
                         "total_tokens": 120},
            credit_multiplier=0.5)
        row("d-fail-b", "slice-fail", "WP-B", ok=False)
        row("d-audit-1", "slice-fail", "WP-A", role="REVIEW-1",
            audit_verdict="PASS")
        row("d-audit-2", "slice-fail", "WP-B", role="SUP-1",
            audit_verdict="SUPPORT")
        row("d-ok-a", "slice-ok", "WP-A",
            cost_estimate={"usage_source": "unknown",
                           "cost_source": "free_tier_policy", "cost_usd": 0.0})
        row("d-ok-b", "slice-ok", "WP-B",
            token_usage={"usage_source": "runtime_reported",
                         "input_tokens": None, "output_tokens": None,
                         "total_tokens": 40})
        row("d-pend-a", "slice-pending", "WP-A")
        row("d-pend-b", "slice-pending", "WP-B", task_terminal=False,
            semantic_state="queued", ok=False)
        row("d-act-a", "slice-active", "WP-A")
        row("d-act-b", "slice-active", "WP-B", task_terminal=False,
            semantic_state="running", ok=False)
        row("d-can-a", "slice-cancel", "WP-A", ok=False, cancelled=True)
        row("d-can-b", "slice-cancel", "WP-B", ok=False, cancelled=True)
        row("d-unk-a", "slice-unknown", "WP-A")
        row("d-unk-b", "slice-unknown", "WP-B", error_code="E-BAD")

    def test_summarize_dispatch_analytics_dual_scope_and_reduction(self):
        self._seed_reduction_slices()
        summary = self._summary(
            activity_check=lambda rec, _now: rec["dispatch_id"] == "d-act-b",
            pricing_table={"pool-free:model-free": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}})
        task = summary["task_summary"]
        self.assertEqual(set(task), {
            "unit", "completed_tasks", "succeeded_tasks", "failed_tasks",
            "in_progress_tasks", "pending_tasks", "unknown_tasks",
            "cancelled_tasks", "task_success_rate", "p50_task_duration_ms",
            "audit_calls", "audit_succeeded", "audit_failed",
            "watched_exec_runs", "free_share_known_count",
            "free_share_total_known", "known_free_call_share",
        })
        self.assertEqual(task["unit"], "dispatch_group")
        self.assertEqual(task["audit_calls"], 2)
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["status_scope"], "execution_telemetry")
        self.assertEqual(slice_task["unit"], "slice_task")
        self.assertEqual(slice_task["total_tasks"], 6)
        self.assertEqual(slice_task["completed_tasks"], 2)
        self.assertEqual(slice_task["task_success_rate"], 0.5)
        self.assertEqual(slice_task["succeeded_tasks"], 1)
        self.assertEqual(slice_task["failed_tasks"], 1)
        self.assertEqual(slice_task["in_progress_tasks"], 1)
        self.assertEqual(slice_task["pending_tasks"], 1)
        self.assertEqual(slice_task["cancelled_tasks"], 1)
        self.assertEqual(slice_task["unknown_tasks"], 1)
        self.assertEqual(slice_task["audit_calls"], 2)
        self.assertEqual(slice_task["unattributed_dispatch_count"], 0)
        self.assertEqual(slice_task["avg_wps_per_task"], 2.0)
        bd = slice_task["cost_breakdown"]
        self.assertEqual(bd["priced_count"], 1)
        self.assertEqual(bd["free_tier_count"], 1)
        self.assertEqual(bd["total_tokens_unsplit_count"], 1)
        self.assertEqual(bd["unknown_count"], 11)
        self.assertEqual(bd["known_cost_usd"], 1.25)
        tokens = slice_task["token_totals"]
        self.assertEqual(tokens["input_tokens"], 100)
        self.assertEqual(tokens["output_tokens"], 20)
        self.assertEqual(tokens["total_tokens"], 160)
        self.assertEqual(tokens["token_covered_calls"], 2)
        self.assertEqual(tokens["total_calls"], 14)

    def test_slice_task_summary_dispatch_slice_map_and_unattributed(self):
        self._append_raw({"dispatch_id": "d-map-1", "wp_id": "WP-A",
                          "slice_id": None})
        self._append_raw({"dispatch_id": "d-map-2", "wp_id": "WP-B",
                          "slice_id": None})
        self._append_raw({"dispatch_id": "d-orphan", "wp_id": "WP-C",
                          "slice_id": None})
        self._append_raw({"dispatch_id": "d-conflict", "wp_id": "WP-D",
                          "slice_id": None})
        summary = self._summary(
            dispatch_slice_map={"d-map-1": "slice-mapped",
                                "d-map-2": "slice-mapped"})
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 3)
        self.assertEqual(slice_task["succeeded_tasks"], 3)
        self.assertEqual(slice_task["unattributed_dispatch_count"], 2)
        self.assertEqual(slice_task["avg_wps_per_task"], 1.33)

    def _write_conflict_manifest(
            self, name: str, *, run_id: str, slice_id: str,
            shared_did: str, only_did: str) -> None:
        req = self.root / "coordination" / "requests" / name
        _write_json_file(req / "shared.json", {"dispatch_id": shared_did})
        _write_json_file(req / "only.json", {"dispatch_id": only_did})
        _write_json_file(req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-test", "slice_id": slice_id,
            "run_id": run_id,
            "commits": [
                {"wp_id": "WP-SHARED", "commit": "1" * 40,
                 "receipt_path": "shared.json"},
                {"wp_id": f"WP-{only_did}", "commit": "2" * 40,
                 "receipt_path": "only.json"},
            ],
        })

    def test_cross_manifest_conflict_dispatch_counts_unattributed(self):
        from synodx.telemetry.trace.trace_lane_registry import build_verified_dispatch_slice_map

        self._write_conflict_manifest(
            "req-a", run_id="run-a", slice_id="slice-a",
            shared_did="d-shared", only_did="d-only-a")
        self._write_conflict_manifest(
            "req-b", run_id="run-b", slice_id="slice-b",
            shared_did="d-shared", only_did="d-only-b")
        for did in ("d-shared", "d-only-a", "d-only-b", "d-orphan"):
            self._append_raw({"dispatch_id": did, "wp_id": "WP-X",
                              "slice_id": None})
        mapping = build_verified_dispatch_slice_map(self.root, "proj-test")
        self.assertEqual(mapping, {
            "d-only-a": "slice-a", "d-only-b": "slice-b"})
        self.assertNotIn("d-shared", mapping)
        summary = self._summary(dispatch_slice_map=mapping)
        slice_task = summary["slice_task_summary"]
        self.assertEqual(slice_task["total_tasks"], 4)
        self.assertEqual(slice_task["succeeded_tasks"], 4)
        self.assertEqual(slice_task["unattributed_dispatch_count"], 2)


class CostReportConvergenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"
        self.global_cfg = self.root / "isolated-global" / "user-config.json"
        _write_json_file(self.global_cfg, {"schema": "user-global-config/1"})
        _write_project_config(self.root)

    def _append_row(self, row: dict) -> None:
        path = resolve_dispatch_telemetry_path(self.root, state_dir=self.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        base = {
            "schema": DISPATCH_TELEMETRY_SCHEMA,
            "ts": 1000,
            "pool": "pool-a",
            "model": "model-a",
            "role": "EXEC-E2",
            "project_id": "proj-test",
            "attempt_index": 1,
            "ok": True,
            "task_terminal": True,
            "credit_multiplier": 0.5,
        }
        base.update(row)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(base, ensure_ascii=False) + "\n")

    def _split_usage(self, inp: int = 1_000_000, out: int = 500_000) -> dict:
        return {
            "schema": "runtime-token-usage/1",
            "usage_source": "runtime_reported",
            "input_tokens": inp,
            "cached_input_tokens": 0,
            "output_tokens": out,
            "reasoning_tokens": 0,
            "total_tokens": inp + out,
        }

    def test_four_state_alignment_and_precision_between_report_and_summary(self):
        prior_path = self.root / "public-prior.json"
        _write_json_file(prior_path, {
            "schema": PUBLIC_PRIOR_SCHEMA,
            "prior_version": "v1",
            "published_at": "2026-12-23T00:00:00Z",
            "source_url": "https://example.com/prior",
            "entries": {"pool-free:model-free": {"free_tier": True, "credit_multiplier": 0.0}},
        })
        _write_project_config(self.root, {"public_prior_path": "public-prior.json"})
        self._append_row({"dispatch_id": "d-free", "pool": "pool-free", "model": "model-free", "credit_multiplier": 0.0})
        self._append_row({
            "dispatch_id": "d-unsplit",
            "token_usage": {
                "schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
                "input_tokens": None, "output_tokens": None, "total_tokens": 500,
            },
        })
        self._append_row({"dispatch_id": "d-unknown"})
        report = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        summary = summarize_dispatch_analytics(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(report["cost_breakdown"], summary["slice_task_summary"]["cost_breakdown"])
        self.assertEqual(report["cost_breakdown"]["free_tier_count"], 1)
        self.assertEqual(report["cost_breakdown"]["total_tokens_unsplit_count"], 1)
        self.assertEqual(report["cost_breakdown"]["unknown_count"], 1)

        _write_json_file(self.state / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "v1",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        })
        self._append_row({"dispatch_id": "d-priced", "token_usage": self._split_usage()})
        # 2 known (free + priced) out of 3? Wait: 4 rows total, unsplit & unknown are unknown -> 2/4 = 0.5;
        # add 1 more priced row so 3/5 = 0.6 or 2/3 via slice_id filter:
        self._append_row({"dispatch_id": "d-s1", "slice_id": "s-prec", "token_usage": self._split_usage()})
        self._append_row({"dispatch_id": "d-s2", "slice_id": "s-prec", "pool": "pool-free", "model": "model-free", "credit_multiplier": 0.0})
        self._append_row({"dispatch_id": "d-s3", "slice_id": "s-prec"})
        prec_rep = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, slice_id="s-prec",
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        prec_sum = summarize_dispatch_analytics(
            self.root, now_ts=1000, state_dir=self.state, slice_id="s-prec",
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(prec_rep["cost_breakdown"], prec_sum["slice_task_summary"]["cost_breakdown"])
        self.assertAlmostEqual(prec_rep["cost_breakdown"]["cost_coverage_ratio"], 2 / 3, places=12)
        self.assertEqual(prec_rep["cost_summary"]["cost_coverage_ratio"], 0.6667)

    def test_dispatch_slice_map_and_explicit_slice_id_align_across_entrypoints(self):
        _write_json_file(self.state / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "v1",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        })
        self._append_row({"dispatch_id": "d-explicit", "slice_id": "slice-target", "token_usage": self._split_usage()})
        self._append_row({"dispatch_id": "d-mapped", "slice_id": None, "token_usage": self._split_usage(500_000, 0)})
        self._append_row({"dispatch_id": "d-other", "slice_id": "slice-other", "token_usage": self._split_usage()})
        slice_map = {"d-mapped": "slice-target"}
        rep = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, slice_id="slice-target",
            project_id="proj-test", dispatch_slice_map=slice_map, global_config_path=self.global_cfg,
        )
        ana = summarize_dispatch_analytics(
            self.root, now_ts=1000, state_dir=self.state, slice_id="slice-target",
            project_id="proj-test", dispatch_slice_map=slice_map, global_config_path=self.global_cfg,
        )
        self.assertEqual(rep["record_count"], 2)
        self.assertEqual(rep["cost_breakdown"], ana["slice_task_summary"]["cost_breakdown"])
        self.assertEqual(rep["cost_breakdown"]["priced_count"], 2)
        self.assertAlmostEqual(rep["cost_breakdown"]["known_cost_usd"], 2.5)

    def test_corrupted_jsonl_lines_skipped_without_polluting_denominators(self):
        _write_json_file(self.state / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "v1",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        })
        self._append_row({"dispatch_id": "d-ok-1", "token_usage": self._split_usage()})
        t_path = resolve_dispatch_telemetry_path(self.root, state_dir=self.state)
        with t_path.open("a", encoding="utf-8") as handle:
            handle.write("{corrupted json line\n")
            handle.write("[1, 2, 3]\n")
        self._append_row({"dispatch_id": "d-ok-2"})
        rep = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(rep["record_count"], 2)
        self.assertEqual(rep["cost_summary"]["total_count"], 2)
        self.assertEqual(rep["cost_summary"]["cost_coverage_ratio"], 0.5)
        self.assertEqual(sum(row["calls"] for row in rep["by_seat"]), 2)

    def test_corrupted_pricing_catalog_blocks_prior_while_valid_policy_prices(self):
        prior_path = self.root / "public-prior.json"
        _write_json_file(prior_path, {
            "schema": PUBLIC_PRIOR_SCHEMA,
            "prior_version": "v1",
            "published_at": "2026-12-23T00:00:00Z",
            "source_url": "https://example.com/prior",
            "entries": {"pool-free:model-free": {"free_tier": True, "credit_multiplier": 0.0}},
        })
        _write_project_config(self.root, {"public_prior_path": "public-prior.json"})
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "pricing-catalog.json").write_text("{corrupt", encoding="utf-8")
        self._append_row({"dispatch_id": "d-free", "pool": "pool-free", "model": "model-free", "credit_multiplier": 0.0})

        blocked = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(blocked["config"]["pricing_catalog_status"], "load_error")
        self.assertEqual(blocked["cost_breakdown"]["priced_count"], 0)
        self.assertEqual(blocked["cost_breakdown"]["free_tier_count"], 0)
        self.assertEqual(blocked["cost_breakdown"]["unknown_count"], 1)

        _write_json_file(self.state / "cost-quota-policy.json", {
            "schema": COST_QUOTA_POLICY_SCHEMA,
            "model_pricing_table": {"pool-paid:model-paid": {"input_per_1m_usd": 2.0, "output_per_1m_usd": 4.0}},
        })
        self._append_row({"dispatch_id": "d-paid", "pool": "pool-paid", "model": "model-paid", "token_usage": self._split_usage()})
        mixed = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(mixed["config"]["pricing_catalog_status"], "load_error")
        self.assertEqual(mixed["cost_breakdown"]["priced_count"], 1)
        self.assertEqual(mixed["cost_breakdown"]["free_tier_count"], 0)
        self.assertEqual(mixed["cost_breakdown"]["unknown_count"], 1)
        self.assertAlmostEqual(mixed["cost_breakdown"]["known_cost_usd"], 4.0)

    def test_explicit_pricing_table_and_global_config_path_isolate_host_sentinels(self):
        fake_home = self.root / "fake-home"
        _write_json_file(fake_home / ".synodx" / "cost-quota-policy.json", {
            "schema": COST_QUOTA_POLICY_SCHEMA,
            "model_pricing_table": {"pool-a:model-a": {"input_per_1m_usd": 999.0, "output_per_1m_usd": 999.0}},
        })
        _write_json_file(fake_home / ".synodx" / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "sentinel",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 888.0, "output_per_1m_usd": 888.0}},
        })
        _write_json_file(self.global_cfg.parent / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "isolated",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 20.0}},
        })
        self._append_row({"dispatch_id": "d-iso", "token_usage": self._split_usage(inp=1000, out=500)})
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            rep_default = build_execution_cost_report(
                self.root, now_ts=1000, state_dir=self.state,
                project_id="proj-test", global_config_path=self.global_cfg,
            )
            ana_default = summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state,
                project_id="proj-test", global_config_path=self.global_cfg,
            )
            self.assertEqual(rep_default["cost_breakdown"]["priced_count"], 1)
            self.assertAlmostEqual(rep_default["cost_breakdown"]["known_cost_usd"], 0.02)
            self.assertEqual(ana_default["slice_task_summary"]["cost_breakdown"]["priced_count"], 1)
            self.assertAlmostEqual(ana_default["slice_task_summary"]["cost_breakdown"]["known_cost_usd"], 0.02)

            for explicit in (None, {}):
                with self.subTest(pricing_table=explicit):
                    with mock.patch(
                        "synodx.storage.analytics.dispatch_analytics._load_slice_pricing_context"
                    ) as mock_slice_ctx, mock.patch(
                        "synodx.storage.analytics.dispatch_analytics.resolve_local_pricing_context"
                    ) as mock_local_ctx:
                        rep = build_execution_cost_report(
                            self.root, now_ts=1000, state_dir=self.state,
                            project_id="proj-test", global_config_path=self.global_cfg,
                            pricing_table=explicit,
                        )
                        ana = summarize_dispatch_analytics(
                            self.root, now_ts=1000, state_dir=self.state,
                            project_id="proj-test", global_config_path=self.global_cfg,
                            pricing_table=explicit,
                        )
                        mock_slice_ctx.assert_not_called()
                        mock_local_ctx.assert_not_called()
                    self.assertEqual(rep["cost_breakdown"]["priced_count"], 0)
                    self.assertIsNone(rep["cost_breakdown"]["known_cost_usd"])
                    self.assertEqual(ana["slice_task_summary"]["cost_breakdown"]["priced_count"], 0)
                    self.assertIsNone(ana["slice_task_summary"]["cost_breakdown"]["known_cost_usd"])

    def test_by_seat_cost_usd_and_markdown_four_state_credit_tables(self):
        _write_json_file(self.state / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "v1",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        })
        self._append_row({"dispatch_id": "d-seat", "token_usage": self._split_usage()})
        rep = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg,
        )
        self.assertEqual(len(rep["by_seat"]), 1)
        self.assertAlmostEqual(rep["by_seat"][0]["cost_usd"], 2.0)
        md = format_execution_cost_report_markdown(rep)
        for token in (
            "cost_source", "priced_count", "free_tier_count",
            "total_tokens_unsplit_count", "unknown_count", "known_credit_units",
        ):
            self.assertIn(token, md)

    def test_relative_paths_resolve_local_pricing_context_and_analytics_align_with_absolute(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj_abs = base / "proj"
            cfg_abs = base / "cfg" / "user-config.json"
            state_abs = proj_abs / ".synodx"
            _write_project_config(proj_abs)
            _write_json_file(cfg_abs, {"schema": "user-global-config/1"})
            _write_json_file(cfg_abs.parent / "pricing-catalog.json", {
                "schema": PRICING_CATALOG_SCHEMA,
                "catalog_version": "rel-v1",
                "entries": {"pool-a:model-a": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 20.0}},
            })
            tpath = resolve_dispatch_telemetry_path(proj_abs, state_dir=state_abs)
            tpath.parent.mkdir(parents=True, exist_ok=True)
            tpath.write_text(json.dumps({
                "schema": DISPATCH_TELEMETRY_SCHEMA,
                "dispatch_id": "d-rel",
                "ts": 1000,
                "pool": "pool-a",
                "model": "model-a",
                "role": "EXEC-E2",
                "project_id": "proj-test",
                "attempt_index": 1,
                "ok": True,
                "task_terminal": True,
                "token_usage": self._split_usage(inp=1000, out=500),
            }) + "\n", encoding="utf-8")

            prev_cwd = os.getcwd()
            try:
                os.chdir(base)
                rel_proj = Path("proj")
                rel_cfg = Path("cfg/user-config.json")
                rel_ctx = resolve_local_pricing_context(rel_proj, global_config_path=rel_cfg)
                abs_ctx = resolve_local_pricing_context(proj_abs, global_config_path=cfg_abs)
                self.assertEqual(rel_ctx["pricing_catalog_status"], "loaded")
                self.assertEqual(rel_ctx, abs_ctx)

                rel_rep = build_execution_cost_report(rel_proj, now_ts=1000, global_config_path=rel_cfg)
                abs_rep = build_execution_cost_report(proj_abs, now_ts=1000, global_config_path=cfg_abs)
                self.assertEqual(rel_rep["config"]["pricing_catalog_status"], "loaded")
                self.assertEqual(rel_rep["cost_breakdown"]["priced_count"], 1)
                self.assertAlmostEqual(rel_rep["cost_breakdown"]["known_cost_usd"], 0.02)
                self.assertAlmostEqual(rel_rep["by_seat"][0]["cost_usd"], 0.02)
                self.assertEqual(rel_rep["cost_breakdown"], abs_rep["cost_breakdown"])
                self.assertEqual(rel_rep["by_seat"], abs_rep["by_seat"])

                rel_ana = summarize_dispatch_analytics(rel_proj, now_ts=1000, global_config_path=rel_cfg)
                abs_ana = summarize_dispatch_analytics(proj_abs, now_ts=1000, global_config_path=cfg_abs)
                self.assertEqual(rel_ana["slice_task_summary"]["cost_breakdown"]["priced_count"], 1)
                self.assertAlmostEqual(rel_ana["slice_task_summary"]["cost_breakdown"]["known_cost_usd"], 0.02)
                self.assertEqual(rel_ana["slice_task_summary"]["cost_breakdown"], abs_ana["slice_task_summary"]["cost_breakdown"])

                rel_obs = build_cost_quota_observability(rel_proj, since_ts=0, global_config_path=rel_cfg)
                abs_obs = build_cost_quota_observability(proj_abs, since_ts=0, global_config_path=cfg_abs)
                self.assertEqual(rel_obs["cost_breakdown"]["priced_count"], 1)
                self.assertAlmostEqual(rel_obs["cost_breakdown"]["known_cost_usd"], 0.02)
                self.assertEqual(rel_obs["cost_breakdown"], abs_obs["cost_breakdown"])

                (cfg_abs.parent / "pricing-catalog.json").write_text("{corrupt", encoding="utf-8")
                corrupt_ctx = resolve_local_pricing_context(rel_proj, global_config_path=rel_cfg)
                self.assertEqual(corrupt_ctx["pricing_catalog_status"], "load_error")
                self.assertFalse(corrupt_ctx["allow_prior_fallback"])
            finally:
                os.chdir(prev_cwd)

    def test_build_cost_quota_observability_accepts_mapping_proxy_dispatch_slice_map(self):
        _write_json_file(self.global_cfg.parent / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "proxy-v1",
            "entries": {"pool-a:model-a": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 20.0}},
        })
        self._append_row({
            "dispatch_id": "d-proxy-hit",
            "token_usage": self._split_usage(inp=1000, out=500),
        })
        self._append_row({
            "dispatch_id": "d-proxy-miss",
            "token_usage": self._split_usage(inp=1000, out=500),
        })
        obs = build_cost_quota_observability(
            self.root,
            since_ts=0,
            slice_id="slice-proxy",
            global_config_path=self.global_cfg,
            project_id="proj-test",
            dispatch_slice_map=MappingProxyType({"d-proxy-hit": "slice-proxy"}),
        )
        self.assertEqual(obs["cost_breakdown"]["total_count"], 1)
        self.assertEqual(obs["cost_breakdown"]["priced_count"], 1)
        self.assertAlmostEqual(obs["cost_breakdown"]["known_cost_usd"], 0.02)


    def test_stat03_pricing_catalog_digest_deterministic_and_null_without_catalog(self):
        empty = resolve_local_pricing_context(
            self.root, global_config_path=self.global_cfg)
        self.assertEqual(empty["pricing_catalog_status"], "not_configured")
        self.assertIsNone(empty["pricing_catalog_digest"])
        catalog = {
            "schema": PRICING_CATALOG_SCHEMA, "catalog_version": "v1",
            "entries": {"pool-a:model-a": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
        }
        _write_json_file(self.state / "pricing-catalog.json", catalog)
        first = resolve_local_pricing_context(
            self.root, global_config_path=self.global_cfg)
        second = resolve_local_pricing_context(
            self.root, global_config_path=self.global_cfg)
        self.assertEqual(first["pricing_catalog_status"], "loaded")
        self.assertTrue(first["allow_prior_fallback"])
        digest = first["pricing_catalog_digest"]
        self.assertEqual(digest, second["pricing_catalog_digest"])
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        _write_json_file(self.state / "pricing-catalog.json",
                         {**catalog, "catalog_version": "v2"})
        self.assertNotEqual(
            resolve_local_pricing_context(
                self.root, global_config_path=self.global_cfg
            )["pricing_catalog_digest"],
            digest,
        )
        (self.state / "pricing-catalog.json").write_text("{corrupt", encoding="utf-8")
        broken = resolve_local_pricing_context(
            self.root, global_config_path=self.global_cfg)
        self.assertEqual(broken["pricing_catalog_status"], "load_error")
        self.assertIsNone(broken["pricing_catalog_digest"])

    def test_stat04_cli_days_zero_slice_map_since_ts_and_negative_args(self):
        self._append_row({
            "dispatch_id": "d-old", "ts": 100, "slice_id": None,
            "token_usage": self._split_usage(),
        })
        self._append_row({
            "dispatch_id": "d-explicit", "ts": 200, "slice_id": "slice-stat04",
            "token_usage": self._split_usage(),
        })
        self._append_row({
            "dispatch_id": "d-watched", "ts": 300, "source_kind": "watched_exec",
            "token_usage": self._split_usage(),
        })
        with mock.patch(
            "synodx.policy.config.layered_config_manager.default_global_config_path",
            return_value=self.global_cfg,
        ), mock.patch.object(
            trace_lane_registry, "build_verified_dispatch_slice_map",
            return_value={"d-old": "slice-stat04"},
        ):
            def call(*extra):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = cli.main([
                        "analytics", "--project-root", str(self.root), *extra,
                    ])
                return code, out.getvalue()

            def call_report(*extra):
                target = self.root / ("report-" + str(len(list(self.root.glob("report-*.json")))) + ".json")
                code, _ = call("--report", "--format", "json",
                               "--output", str(target), *extra)
                return code, json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}

            code, text = call("--days", "0", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["overall"]["attempts"], 2)
            code, rep = call_report("--days", "0")
            self.assertEqual(code, 0)
            self.assertIsNone(rep["since_ts"])
            self.assertEqual(rep["record_count"], 2)
            self.assertEqual(rep["watched_exec_runs"]["total"], 1)

            code, text = call("--days", "0", "--slice-id", "slice-stat04", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["overall"]["attempts"], 2)
            code, rep = call_report("--days", "0", "--slice-id", "slice-stat04")
            self.assertEqual(code, 0)
            self.assertEqual(rep["record_count"], 2)

            code, text = call("--since-ts", "0", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["overall"]["attempts"], 2)
            code, rep = call_report("--since-ts", "0")
            self.assertEqual(code, 0)
            self.assertEqual(rep["since_ts"], 0)
            self.assertEqual(rep["record_count"], 2)

            for extra in (("--days", "-1"), ("--since-ts", "-5"),
                          ("--report", "--days", "-1"),
                          ("--report", "--since-ts", "-5")):
                with self.subTest(extra=extra):
                    self.assertNotEqual(call(*extra)[0], 0)

    def test_stat05_forged_and_ambiguous_estimates_degrade_consistently(self):
        from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
        catalog_table = {"pool-a:model-a": {
            "input_per_1m_usd": 1.0, "cached_input_per_1m_usd": 0.5,
            "output_per_1m_usd": 2.0,
        }}
        _write_json_file(self.state / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA, "catalog_version": "v1",
            "entries": catalog_table,
        })
        self._append_row({
            "dispatch_id": "d-valid", "credit_multiplier": 0.5,
            "token_usage": self._split_usage(100, 50),
            "cost_estimate": {"schema": "cost-estimate/1",
                              "usage_source": "runtime_reported",
                              "cost_source": "pricing_table", "cost_usd": 0.0002},
        })
        forged = {
            "dispatch_id": "d-forged", "credit_multiplier": 0.0,
            "cost_estimate": {"schema": "cost-estimate/1",
                              "usage_source": "runtime_reported",
                              "cost_source": "pricing_table", "cost_usd": 1.0},
        }
        ambiguous = {
            "dispatch_id": "d-ambiguous", "credit_multiplier": 0.0,
            "token_usage": {
                "schema": "runtime-token-usage/1",
                "usage_source": "runtime_reported",
                "input_tokens": 100, "cached_input_tokens": 40,
                "output_tokens": 0, "input_includes_cached": False,
                "input_includes_cached_known": False,
            },
            "cost_estimate": {"schema": "cost-estimate/1",
                              "usage_source": "runtime_reported",
                              "cost_source": "pricing_table", "cost_usd": 1.0},
        }
        for row in (forged, ambiguous):
            self._append_row(row)
            eff = resolve_effective_record_cost(row, pricing_table=catalog_table)
            self.assertEqual(eff["cost_source"], "unknown")
            self.assertIsNone(eff["cost_usd"])
        rows, _ = load_dispatch_telemetry(self.root, state_dir=self.state)
        self.assertEqual(_known_free_share(rows), (0, 1, 0.0))
        summary = summarize_dispatch_analytics(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg)
        report = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state,
            project_id="proj-test", global_config_path=self.global_cfg)
        breakdown = summary["slice_task_summary"]["cost_breakdown"]
        self.assertEqual(breakdown, report["cost_breakdown"])
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertEqual(breakdown["unknown_count"], 2)
        self.assertEqual(summary["task_summary"]["free_share_total_known"], 1)
        self.assertEqual(summary["task_summary"]["known_free_call_share"], 0.0)


    def test_r2_cross_entrypoint_partial_cost_and_token_truth_zero_double_count(self):
        from synodx.policy.trace.trace_timeline_contract import summarize_task_usage_and_cost

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=self.root, check=True,
                capture_output=True, text=True).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (self.root / "a.txt").write_text("a\n", encoding="utf-8")
        git("add", "a.txt")
        git("commit", "-qm", "c")
        sha = git("rev-parse", "HEAD")
        req = self.root / "coordination" / "requests" / "req-cost"
        req.mkdir(parents=True)
        for did in ("d-priced", "d-unpriced"):
            _write_json_file(req / f"rec-{did}.json", {"dispatch_id": did})
        _write_json_file(self.root / ".git" / "synodx" / "pricing-catalog.json", {
            "schema": PRICING_CATALOG_SCHEMA, "catalog_version": "v1",
            "entries": {"pool-a:model-a": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 0.0}},
        })
        _write_json_file(req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-test", "slice_id": "slice-cost",
            "run_id": "run-cost",
            "commits": [
                {"wp_id": "WP-A", "commit": sha, "receipt_path": "rec-d-priced.json"},
                {"wp_id": "WP-B", "commit": sha, "receipt_path": "rec-d-unpriced.json"},
            ],
        })
        usage = {
            "schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
            "input_tokens": 100, "cached_input_tokens": 0,
            "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 100,
        }
        for did, pool, model, wp, cost in (
            ("d-priced", "pool-a", "model-a", "WP-A", {
                "schema": "cost-estimate/1", "usage_source": "runtime_reported",
                "cost_source": "pricing_table", "cost_usd": 0.0001}),
            ("d-unpriced", "pool-b", "model-b", "WP-B", None),
        ):
            record_dispatch_telemetry(
                self.root, pool=pool, model=model, role="EXEC-E2", ok=True,
                credit_multiplier=0.0, now_ts=1000, slice_id="slice-cost",
                project_id="proj-test", dispatch_id=did, wp_id=wp,
                token_usage=usage, cost_estimate=cost)
        with mock.patch(
            "synodx.policy.config.layered_config_manager.default_global_config_path",
            return_value=self.global_cfg,
        ):
            report = build_execution_cost_report(
                self.root, now_ts=1000, since_ts=0, slice_id="slice-cost",
                project_id="proj-test")
            summary = summarize_dispatch_analytics(
                self.root, now_ts=1000, since_ts=0, slice_id="slice-cost",
                project_id="proj-test")
            timeline = trace_lane_registry.build_trace_timeline(
                self.root, project_id="proj-test")
            detail = trace_lane_registry.query_trace_tasks(
                self.root, project_id="proj-test",
                actor={"role": "owner", "actor_id": "o"}, mode="timeline",
                task_key="req-cost:slice-cost", run_version="run-cost", limit=50)
        spans = [s for s in timeline["spans"]
                 if s["source_kind"] == "cli_dispatch"]
        project_trace = summarize_task_usage_and_cost(spans)
        task_trace = detail["task"]["usage_summary"]
        for view in (report["cost_breakdown"],
                     summary["slice_task_summary"]["cost_breakdown"],
                     project_trace, task_trace):
            self.assertEqual(view["cost_source"], "partial")
            self.assertEqual(view["known_cost_usd"], 0.0001)
            self.assertEqual(view["cost_coverage_ratio"], 0.5)
        self.assertEqual(report["cost_summary"]["cost_source"], "partial")
        self.assertEqual(report["cost_summary"]["total_cost_usd"], 0.0001)
        self.assertEqual(report["cost_summary"]["cost_coverage_ratio"], 0.5)
        self.assertEqual(report["cost_summary"]["tokens"]["total_tokens"], 200)
        self.assertEqual(report["cost_summary"]["tokens"]["input_tokens"], 200)
        self.assertEqual(report["cost_summary"]["total_calls"], 2)
        for view in (project_trace, task_trace):
            self.assertEqual(view["total_tokens"], 200)
            self.assertEqual(view["input_tokens"], 200)
            self.assertEqual(view["total_model_calls"], 2)
        self.assertEqual(report["record_count"], 2)
        self.assertEqual(project_trace["total_model_calls"], 2)
        self.assertEqual(task_trace["total_model_calls"], 2)


class TelemetryTimestampNormalizationTests(unittest.TestCase):
    """TR-01: unified timestamp normalization and wall/window separation."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"
        _write_project_config(self.root)

    def _append(self, **fields) -> dict:
        path = resolve_dispatch_telemetry_path(self.root, state_dir=self.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema": DISPATCH_TELEMETRY_SCHEMA, "ts": 100,
            "pool": "pool-a", "model": "model-a", "role": "EXEC-E2",
            "project_id": "proj-test", "attempt_index": 1, "ok": True,
        }
        row.update(fields)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        return row

    def test_explicit_ms_normal_derived_and_inverted_fail_closed(self):
        normal = normalize_telemetry_timestamps({
            "started_at_ms": 1000, "finished_at_ms": 1500, "duration_ms": 200,
        })
        self.assertEqual(normal["timestamp_basis"], "explicit_ms")
        self.assertEqual((normal["started_at_ms"], normal["finished_at_ms"]), (1000, 1500))
        self.assertEqual((normal["display_ts_ms"], normal["duration_ms"]), (1000, 200))
        self.assertFalse(normal["clamped"])
        inverted = normalize_telemetry_timestamps({
            "started_at_ms": 1500, "finished_at_ms": 1000,
        })
        self.assertEqual(inverted["timestamp_basis"], "invalid_inverted")
        self.assertIsNone(inverted["started_at_ms"])
        self.assertIsNone(inverted["finished_at_ms"])
        self.assertIsNone(inverted["display_ts_ms"])
        derived = normalize_telemetry_timestamps({
            "started_at_ms": 1000, "duration_ms": 50,
        })
        self.assertEqual(derived["timestamp_basis"], "explicit_ms_derived")
        self.assertEqual(derived["finished_at_ms"], 1050)

    def test_legacy_ts_ms_uses_start_semantics(self):
        with_duration = normalize_telemetry_timestamps({
            "ts_ms": 1000, "duration_ms": 50,
        })
        self.assertEqual(with_duration["timestamp_basis"], "legacy_ts_ms")
        self.assertEqual(
            (with_duration["started_at_ms"], with_duration["finished_at_ms"]),
            (1000, 1050),
        )
        self.assertEqual(with_duration["display_ts_ms"], 1000)
        instant = normalize_telemetry_timestamps({"ts_ms": 1000})
        self.assertEqual(instant["timestamp_basis"], "legacy_ts_ms")
        self.assertEqual(instant["started_at_ms"], 1000)
        self.assertIsNone(instant["finished_at_ms"])

    def test_legacy_exec_ts_is_finish_instant_and_review_plan_is_start(self):
        exec_with_dur = normalize_telemetry_timestamps({
            "ts": 100, "duration_ms": 5000, "role": "EXEC-E2",
        })
        self.assertEqual(exec_with_dur["timestamp_basis"], "legacy_exec_finish_ts")
        self.assertEqual(
            (exec_with_dur["started_at_ms"], exec_with_dur["finished_at_ms"]),
            (95000, 100000),
        )
        exec_instant = normalize_telemetry_timestamps({
            "ts": 100, "role": "EXEC-E2",
        })
        self.assertEqual(
            exec_instant["timestamp_basis"], "legacy_exec_finish_ts_instant")
        self.assertIsNone(exec_instant["started_at_ms"])
        self.assertEqual(exec_instant["finished_at_ms"], 100000)
        for role in ("REVIEW-1", "PLAN-1"):
            with self.subTest(role=role):
                audit = normalize_telemetry_timestamps({
                    "ts": 100, "duration_ms": 5000, "role": role,
                })
                self.assertEqual(audit["timestamp_basis"], "legacy_audit_start_ts")
                self.assertEqual(
                    (audit["started_at_ms"], audit["finished_at_ms"]),
                    (100000, 105000),
                )
        serial_exec = self._append(ts=100, duration_ms=5000, role="EXEC-E2")
        serial_review = self._append(ts=100, duration_ms=5000, role="REVIEW-1")
        self.assertEqual(
            [(normalize_telemetry_timestamps(row)["started_at_ms"],
              normalize_telemetry_timestamps(row)["finished_at_ms"])
             for row in (serial_exec, serial_review)],
            [(95000, 100000), (100000, 105000)],
        )
        self.assertEqual(
            _slice_group_wall_duration_ms([(1, serial_exec), (2, serial_review)]),
            10000,
        )

    def test_mobile_watched_window_membership_and_wall_interval_separation(self):
        mobile = normalize_telemetry_timestamps({
            "ts": 100, "duration_ms": 5000, "source_kind": "mobile_turn",
        })
        watched = normalize_telemetry_timestamps({
            "ts": 100, "duration_ms": 5000, "source_kind": "watched_exec",
        })
        for label, norm in (("mobile", mobile), ("watched", watched)):
            with self.subTest(kind=label):
                self.assertEqual(norm["timestamp_basis"], "legacy_start_ts")
                self.assertEqual(
                    (norm["started_at_ms"], norm["finished_at_ms"]),
                    (100000, 105000),
                )
        self._append(ts=100, duration_ms=5000, role="EXEC-E2")
        self._append(ts=200, duration_ms=5000, role="EXEC-E2")
        all_rows, _ = load_dispatch_telemetry(
            self.root, state_dir=self.state, window_days=0, now_ts=1000)
        self.assertEqual([row["ts"] for row in all_rows], [100, 200])
        since_rows, _ = load_dispatch_telemetry(
            self.root, state_dir=self.state, since_ts=150)
        self.assertEqual([row["ts"] for row in since_rows], [200])
        raw_ts_members, _ = load_dispatch_telemetry(
            self.root, state_dir=self.state, since_ts=97)
        self.assertEqual([row["ts"] for row in raw_ts_members], [100, 200])
        wall = _slice_group_wall_duration_ms(
            [(idx, row) for idx, row in enumerate(all_rows, start=1)])
        self.assertEqual(wall, 105000)


def _write_json_file(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
