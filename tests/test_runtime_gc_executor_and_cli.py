"""End-to-end checks for controlled runtime GC, CLI and dashboard wiring."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.telemetry.gc.runtime_gc_admission import create_verified_runtime_archive
from synodx.telemetry.gc.runtime_gc_executor import RuntimeGcExecutionError, apply_runtime_gc, compute_plan_digest, maybe_auto_gc_on_terminal, plan_runtime_gc
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle, summarize_runtime_lifecycle

FUTURE = time.time() + 3600
ENABLED = {"enabled": True, "require_archive_verification": False,
           "backup_mode": "local_only_exception", "local_only_reason": "local archive only"}
AUTH = {"authorized": True}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def init_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init")
    git(root, "config", "user.email", "gc-test@example.com")
    git(root, "config", "user.name", "GC Test")
    (root / "README.md").write_text("init\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-m", "init")


def make_project(root, request_terminal=True):
    runtime = root / "coordination" / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    request = root / "coordination" / "requests" / "req-1"
    request.mkdir(parents=True, exist_ok=True)
    text = ("状态: 已接收并快进合入 2026-01-01T00:00:00Z\n" if request_terminal
            else "状态: 未决 block: pending\n")
    (request / "result.md").write_text(text, encoding="utf-8")
    target = runtime / "req-1"
    target.mkdir()
    (target / "run.log").write_text("x" * 32, encoding="utf-8")
    for name in ("gc-receipts", "toolchains"):
        (runtime / name).mkdir()
        (runtime / name / "keep.txt").write_text("keep", encoding="utf-8")
    return runtime, target


def make_junction(link, target):
    if os.name == "nt":
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True, errors="replace")
        if done.returncode != 0:
            raise AssertionError(f"mklink /J failed: {done.stdout}{done.stderr}")
        return Path(link)
    Path(link).symlink_to(target, target_is_directory=True)
    return Path(link)


def add_worktree(root, runtime, name="wt-clean"):
    path = runtime / "worktrees" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-b", name, str(path), "HEAD")
    return path


def archive_all(root, plan):
    """Real backup receipts land in `gc-archives`; the sealed plan is never hand-patched."""
    for item in plan["targets"]:
        create_verified_runtime_archive(
            root, item["entry_id"], root / item["rel_path"], item["target_fingerprint"],
            backup_dir=root / "external-backups")


class RuntimeGcExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def plan(self, **kwargs):
        kwargs.setdefault("policy", ENABLED)
        return plan_runtime_gc(self.root, now_ts=FUTURE, **kwargs)

    def make_project_and_plan(self):
        return (*make_project(self.root), self.plan())

    def test_plan_and_apply_clean_worktree_and_terminal_dir(self):
        init_repo(self.root)
        runtime, target = make_project(self.root)
        worktree = add_worktree(self.root, runtime, "req-1")
        plan = self.plan(policy={"enabled": True})
        ids = {item["entry_id"] for item in plan["targets"]}
        self.assertIn("req-1", ids)
        self.assertIn("worktrees/req-1", ids)
        self.assertEqual(plan["schema"], "runtime-gc-plan/1")
        self.assertEqual(plan["plan_digest"], compute_plan_digest(plan))
        self.assertTrue(all(len(item["target_fingerprint"]) == 64 for item in plan["targets"]))
        archive_all(self.root, plan)
        receipt = apply_runtime_gc(
            self.root, plan, expected_plan_digest=plan["plan_digest"],
            authorization=AUTH, now_ts=FUTURE)
        self.assertEqual(receipt["schema"], "runtime-gc-receipt/1")
        self.assertEqual(receipt["deleted_count"], 2)
        self.assertEqual(receipt["failed_count"], 0)
        self.assertFalse(target.exists())
        self.assertFalse(worktree.exists())
        listing = git(self.root, "worktree", "list", "--porcelain")
        self.assertNotIn("req-1", listing)
        receipts = runtime / "gc-receipts"
        self.assertTrue((receipts / f"intent-{plan['plan_id']}.json").is_file())
        self.assertTrue((receipts / f"receipt-{plan['plan_id']}.json").is_file())
        self.assertTrue((runtime / "toolchains" / "keep.txt").is_file())

    def test_plan_defaults_to_disabled_policy(self):
        make_project(self.root)
        self.assertEqual(plan_runtime_gc(self.root, now_ts=FUTURE)["targets"], [])

    def test_apply_preserves_hold_dirty_and_protected(self):
        init_repo(self.root)
        runtime, target = make_project(self.root)
        held = runtime / "held"
        held.mkdir()
        (held / ".gc-hold").write_text("", encoding="utf-8")
        (held / "data.txt").write_text("hold", encoding="utf-8")
        dirty = add_worktree(self.root, runtime, "wt-dirty")
        (dirty / "pending.txt").write_text("unsaved", encoding="utf-8")
        plan = self.plan()
        ids = {item["entry_id"] for item in plan["targets"]}
        self.assertEqual(ids, {"req-1"})
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertFalse(target.exists())
        self.assertEqual((held.is_dir(), dirty.is_dir(),
                          (runtime / "toolchains" / "keep.txt").is_file()), (True, True, True))

    def test_tampered_plan_and_expected_digest_rejected(self):
        make_project(self.root)
        plan = self.plan()
        plan["targets"][0]["rel_path"] = "coordination/.runtime/tampered"
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, plan, authorization=AUTH)
        self.assertEqual(caught.exception.code, "plan_digest_mismatch")
        clean = self.plan()
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, clean, expected_plan_digest="0" * 64,
                             authorization=AUTH)
        self.assertEqual(caught.exception.code, "plan_digest_mismatch")
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root / "other", clean,
                             expected_plan_digest=clean["plan_digest"], authorization=AUTH)
        self.assertEqual(caught.exception.code, "plan_project_root_mismatch")

    def test_recheck_drift_skips_and_never_deletes(self):
        init_repo(self.root)
        runtime, target = make_project(self.root)
        worktree = add_worktree(self.root, runtime, "req-1")
        plan = self.plan()
        (target / ".gc-hold").write_text("", encoding="utf-8")
        (worktree / "late.txt").write_text("dirty", encoding="utf-8")
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        by_id = {item["entry_id"]: item for item in receipt["results"]}
        self.assertEqual(by_id["req-1"]["reason"], "recheck_not_eligible")
        self.assertEqual(by_id["worktrees/req-1"]["reason"], "recheck_not_eligible")
        self.assertEqual(receipt["deleted_count"], 0)
        self.assertTrue(target.exists())
        self.assertTrue(worktree.exists())

    def test_same_size_swap_and_added_file_skip_without_deleting(self):
        runtime, target, plan = self.make_project_and_plan()
        log, before = target / "run.log", (target / "run.log").read_bytes()
        log.write_bytes(b"y" * len(before))
        self.assertEqual((len(log.read_bytes()), log.read_bytes() == before),
                         (len(before), False))
        (target / "late.log").write_text("late", encoding="utf-8")
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        self.assertEqual((receipt["deleted_count"], receipt["results"][0]["status"],
                          receipt["results"][0]["reason"]),
                         (0, "skipped", "target_fingerprint_changed"))
        self.assertTrue(target.is_dir())

    def test_plan_id_with_path_traversal_is_rejected(self):
        make_project(self.root)
        plan = self.plan()
        plan["plan_id"] = "../escape"
        plan["plan_digest"] = compute_plan_digest(plan)
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, plan, authorization=AUTH)
        self.assertEqual(caught.exception.code, "plan_id_invalid")

    def test_malformed_plan_targets_are_rejected(self):
        make_project(self.root)
        first = self.plan()["targets"][0]
        cases = ({**first, "size_bytes": "bad"}, {**first, "is_worktree": "yes"},
                 {**first, "lifecycle_state": 3}, {**first, "gc_reason": None},
                 {"bad": 1}, ["not-a-target"], [{"entry_id": "req-1"}])
        for targets in cases:
            with self.subTest(targets=targets):
                plan = self.plan()
                plan["targets"] = [targets] if isinstance(targets, dict) else targets
                plan["plan_digest"] = compute_plan_digest(plan)
                with self.assertRaises(RuntimeGcExecutionError) as caught:
                    apply_runtime_gc(self.root, plan, authorization=AUTH)
                self.assertEqual(caught.exception.code, "plan_targets_invalid")

    def test_concurrent_lock_file_blocks_second_apply(self):
        runtime, target, plan = self.make_project_and_plan()
        receipts = runtime / "gc-receipts"
        receipts.mkdir(parents=True, exist_ok=True)
        (receipts / f"lock-{plan['plan_id']}.lock").write_text("held", encoding="utf-8")
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        self.assertEqual(caught.exception.code, "plan_execution_in_progress")
        self.assertTrue(target.is_dir())
        self.assertTrue((receipts / "keep.txt").is_file())

    def test_journal_recovery_requires_matching_digest_and_fingerprint(self):
        runtime, target, plan = self.make_project_and_plan()
        target_spec = plan["targets"][0]
        for child in target.iterdir():
            child.unlink()
        target.rmdir()
        good = {"plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"],
                "entry_id": target_spec["entry_id"],
                "target_fingerprint": target_spec["target_fingerprint"],
                "status": "deleted", "reason": "deleted", "freed_bytes": 32}
        wrong_fingerprint = {**good, "target_fingerprint": "0" * 64}
        wrong_digest = {**good, "plan_digest": "0" * 64, "status": "skipped",
                        "reason": "stale"}
        journal = runtime / "gc-receipts" / f"journal-{plan['plan_id']}.jsonl"
        journal.write_text("\n".join(json.dumps(row) for row in (
            wrong_fingerprint, wrong_digest, good)) + "\n", encoding="utf-8")
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        recovered = {item["entry_id"]: item for item in receipt["results"]}[target_spec["entry_id"]]
        self.assertTrue(recovered.get("recovered_from_journal"))
        self.assertEqual(recovered["status"], "deleted")
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertFalse(target.exists())

    def test_authorization_false_is_rejected(self):
        runtime, target, plan = self.make_project_and_plan()
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, plan, authorization={"authorized": False})
        self.assertEqual(caught.exception.code, "cleanup_not_authorized")
        self.assertTrue(target.is_dir())

    def test_authorization_missing_is_rejected(self):
        runtime, target, plan = self.make_project_and_plan()
        with self.assertRaises(RuntimeGcExecutionError) as caught:
            apply_runtime_gc(self.root, plan, now_ts=FUTURE)
        self.assertEqual(caught.exception.code, "cleanup_not_authorized")
        self.assertTrue(target.is_dir())

    def test_dead_pid_lock_is_reclaimed_and_partial_journal_resumes(self):
        runtime, target, plan = self.make_project_and_plan()
        spec = plan["targets"][0]
        receipts = runtime / "gc-receipts"
        receipts.mkdir(parents=True, exist_ok=True)
        (receipts / f"lock-{plan['plan_id']}.lock").write_text(json.dumps({
            "pid": 999999, "plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"],
            "lock_token": "stale-token"}), encoding="utf-8")
        for child in target.iterdir():
            child.unlink()
        target.rmdir()
        (receipts / f"journal-{plan['plan_id']}.jsonl").write_text(json.dumps({
            "plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"],
            "entry_id": spec["entry_id"], "target_fingerprint": spec["target_fingerprint"],
            "status": "deleted", "reason": "deleted", "freed_bytes": 32}) + "\n",
            encoding="utf-8")
        with mock.patch("synodx.telemetry.gc.runtime_gc_admission.probe_pid_liveness",
                        return_value="dead"):
            receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        recovered = {item["entry_id"]: item for item in receipt["results"]}[spec["entry_id"]]
        self.assertTrue(recovered["recovered_from_journal"])
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertFalse((receipts / f"lock-{plan['plan_id']}.lock").exists())

    def test_idempotent_replay_preserves_immutable_receipt(self):
        runtime, target, plan = self.make_project_and_plan()
        first = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        receipt_file = runtime / "gc-receipts" / f"receipt-{plan['plan_id']}.json"
        original = receipt_file.read_text(encoding="utf-8")
        replay = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["deleted_count"], first["deleted_count"])
        self.assertEqual(replay["results"][0]["status"], "deleted")
        self.assertFalse(target.exists())
        self.assertEqual(receipt_file.read_text(encoding="utf-8"), original)

    def test_path_safety_blocks_outside_runtime(self):
        make_project(self.root)
        plan = self.plan()
        outside = self.root / "coordination" / "outside.txt"
        outside.write_text("official evidence", encoding="utf-8")
        plan["targets"][0]["rel_path"] = "coordination/outside.txt"
        plan["plan_digest"] = compute_plan_digest(plan)
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        self.assertEqual(receipt["results"][0]["reason"], "path_safety_violation")
        self.assertTrue(outside.is_file())

    def test_junction_escape_blocked_and_outside_preserved(self):
        runtime, target = make_project(self.root)
        outside = self.root / "evidence-keep"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        plan = self.plan()
        (target / "run.log").unlink()
        target.rmdir()
        make_junction(target, outside)
        try:
            receipt = apply_runtime_gc(self.root, plan, authorization=AUTH, now_ts=FUTURE)
        finally:
            with contextlib.suppress(OSError):
                os.rmdir(target)
        self.assertEqual(receipt["results"][0]["reason"], "path_safety_violation")
        self.assertFalse(target.exists())
        self.assertTrue((outside / "keep.txt").is_file())

    def test_maybe_auto_gc_off_then_explicit_on(self):
        init_repo(self.root)
        runtime, target = make_project(self.root)
        dirty = add_worktree(self.root, runtime, "wt-dirty")
        (dirty / "pending.txt").write_text("unsaved", encoding="utf-8")
        off = maybe_auto_gc_on_terminal(self.root, now_ts=FUTURE)
        self.assertFalse(off["triggered"])
        self.assertEqual(off["reason"], "auto_gc_disabled")
        self.assertTrue(target.exists())
        policy = {"enabled": True, "auto_gc_on_terminal": True,
                  "require_archive_verification": False,
                  "backup_mode": "local_only_exception", "local_only_reason": "auto gc"}
        on = maybe_auto_gc_on_terminal(self.root, policy=policy, now_ts=FUTURE)
        self.assertTrue(on["triggered"])
        self.assertEqual(on["reason"], "auto_gc_applied")
        self.assertFalse(target.exists())
        self.assertTrue(dirty.is_dir())

    def test_scan_and_resume_share_one_source(self):
        make_project(self.root)
        scan = scan_runtime_lifecycle(self.root, now_ts=FUTURE)
        self.assertIn("runtime_health", scan)
        self.assertEqual(scan["runtime_health"]["metrics_status"], "complete")
        self.assertEqual(scan["runtime_health"]["resumable_count"],
                         len(scan["resumable_items"]))


class RuntimeGcCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser = parser

    def run_cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def test_scan_resume_plan_apply_end_to_end(self):
        runtime, target = make_project(self.root)
        code, scan = self.run_cli("gc", "scan", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(scan["schema"], "runtime-lifecycle-scan/1")
        code, resume = self.run_cli("gc", "resume", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(set(resume), {"resumable_items", "resumable_count", "runtime_health", "external_worktrees", "external_resumable_worktrees", "external_clean_worktrees"})
        code, disabled = self.run_cli("gc", "plan", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(disabled["targets"], [])
        plan_path = self.root / "plan.json"
        code, plan = self.run_cli(
            "gc", "plan", str(self.root), "--retention-days", "0", "--enable",
            "--output", str(plan_path))
        self.assertEqual(code, 0)
        self.assertIsNone(plan)
        sealed = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(sealed["plan_digest"], compute_plan_digest(sealed))
        self.assertEqual(sealed["policy"]["enabled"], True)
        self.assertNotIn("backup_receipt", sealed["targets"][0])
        code, archived = self.run_cli("gc", "archive", str(self.root), "--entry-id", "req-1",
                                      "--backup-dir", str(self.root / "ext-backups"))
        self.assertEqual((code, archived["archive_receipt"]["readback_verified"]), (0, True))
        code, receipt = self.run_cli(
            "gc", "apply", str(self.root), "--plan", str(plan_path),
            "--expected-digest", sealed["plan_digest"])
        self.assertEqual(code, 0)
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertFalse(target.exists())
        self.assertTrue((runtime / "gc-receipts").is_dir())
        for directory in (runtime / "gc-archives", self.root / "ext-backups"):
            self.assertEqual(len(list(directory.glob("*.backup.json"))), 1)

    def test_apply_digest_error_is_structured(self):
        make_project(self.root)
        plan_path = self.root / "plan.json"
        code, _ = self.run_cli(
            "gc", "plan", str(self.root), "--enable", "--output", str(plan_path))
        self.assertEqual(code, 0)
        code, error = self.run_cli(
            "gc", "apply", str(self.root), "--plan", str(plan_path),
            "--expected-digest", "f" * 64)
        self.assertEqual(code, 2)
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["code"], "plan_digest_mismatch")


class RuntimeGcIntegrationTests(unittest.TestCase):
    def test_dashboard_snapshot_exposes_runtime_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root)
            snapshot = build_dashboard_snapshot(root, global_config_path=root / "global.json",
                                                project_config_path=root / "project.json")
            over = summarize_runtime_lifecycle(root, fast_mode=True, fast_file_budget=0)
        lifecycle = snapshot["runtime_lifecycle"]
        health, capped = lifecycle["runtime_health"], over["runtime_health"]
        self.assertTrue(health["fast_mode"])
        self.assertNotIn("scanned_at", lifecycle)
        self.assertEqual(health["metrics_status"], "complete")
        self.assertIs(health["deep_scan_skipped"], False)
        self.assertIs(health["bloat_warning"], False)
        self.assertGreater(health["total_bytes"], 0)  # 实测 40 字节
        self.assertIsInstance(lifecycle["resumable_items"], list)
        self.assertEqual(len(lifecycle["resumable_items"]), health["resumable_count"])
        self.assertEqual(capped["metrics_status"], "unknown_budget_exceeded")
        self.assertIs(capped["deep_scan_skipped"], True)
        self.assertIs(capped["bloat_warning"], True)
        self.assertIsNone(capped["total_bytes"])
        self.assertIsNone(capped["reclaimable_bytes"])
        self.assertIsNone(capped["resumable_count"])

    def test_fast_scan_stream_budget_and_read_error_fail_closed(self):
        counter = [0]

        def fake_scandir(path):
            def gen():
                for index in range(10000):
                    counter[0] += 1
                    yield mock.Mock(path=str(Path(path) / f"item-{index}"))
            return contextlib.closing(gen())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coordination" / ".runtime").mkdir(parents=True)
            target = "synodx.telemetry.gc.runtime_lifecycle_scanner.os.scandir"
            with mock.patch(target, side_effect=fake_scandir):
                streamed = summarize_runtime_lifecycle(root, fast_file_budget=1)["runtime_health"]
            with mock.patch(target, side_effect=PermissionError("denied")):
                denied = summarize_runtime_lifecycle(root, fast_file_budget=2000)["runtime_health"]
        self.assertLessEqual(counter[0], 3)
        self.assertEqual((streamed["metrics_status"], streamed["total_bytes"],
                          streamed["bloat_warning"]), ("unknown_budget_exceeded", None, True))
        self.assertEqual((denied["metrics_status"], denied["total_bytes"],
                          denied["resumable_count"], denied["bloat_warning"]),
                         ("unknown_read_error", None, None, True))

    def test_fast_nested_budget_exhaustion_propagates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "coordination" / ".runtime" / "worktrees" / "wt1"
            worktree.mkdir(parents=True)
            (worktree / "run.log").write_text("x" * 32, encoding="utf-8")
            health = summarize_runtime_lifecycle(
                root, fast_mode=True, fast_file_budget=1)["runtime_health"]
        self.assertEqual((health["metrics_status"], health["total_bytes"],
                          health["bloat_warning"]), ("unknown_budget_exceeded", None, True))

    def test_arch_catalog_has_no_orphans_or_reverse_imports(self):
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        modules = {layer["layer_id"]: layer["modules"] for layer in result["layers"]}
        self.assertIn("synodx/policy/lifecycle/runtime_gc_policy.py",
                      modules["2_scheduler_quorum_and_config"])
        self.assertIn("synodx/telemetry/gc/runtime_lifecycle_scanner.py",
                      modules["5_watchdog_monitor_and_resources"])
        self.assertIn("synodx/telemetry/gc/runtime_gc_executor.py",
                      modules["5_watchdog_monitor_and_resources"])
        self.assertIn("synodx/interfaces/cli/cli_gc_commands.py",
                      modules["6_doc_governance_and_interfaces"])
