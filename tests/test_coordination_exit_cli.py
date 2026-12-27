"""WP-P3-4: coordination exit orchestrator, double-lock runner, and CLI tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.gc import coordination_exit_orchestrator as exit_orch, request_archive_compressor as compressor
from synodx.storage.ledgers import store_locked_json, store_plan_cross_review as cross_review
from synodx.telemetry.gc import coordination_exit_runner as runner

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _age_tree(root: Path, age_hours: float) -> None:
    target_ts = time.time() - age_hours * 3600
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            os.utime(path, (target_ts, target_ts))


def _make_terminal_request(root: Path, rid: str, *, extra_files: int = 2,
                           age_hours: float = 48.0,
                           with_lock: bool = False) -> Path:
    req_dir = root / "coordination" / "requests" / rid
    req_dir.mkdir(parents=True, exist_ok=True)
    (req_dir / "result.md").write_text(
        "---\nstatus: merged\nterminal_exit: true\n---\n# Done\n", encoding="utf-8")
    ledger = cross_review.empty_plan_review_ledger()
    ledger["plans"][f"{rid}-v1"] = {
        "plan_id": f"{rid}-v1",
        "state": "approved",
        "anchor": {
            "plan_id": f"{rid}-v1",
            "plan_sha256": "a" * 64,
            "base_commit": "b" * 40,
            "goal_digest": "goal",
            "acceptance_criteria": ["criterion"],
        },
        "tainted_families": [],
        "required_seats": [],
        "cross_review_mode": "off",
        "r1_submissions": [],
        "r2_submissions": [],
    }
    cross_review.validate_plan_review_ledger(ledger)
    _write_json(req_dir / "plan-review-ledger.json", ledger)
    _write_json(req_dir / "plan-approval-receipt.json", {
        "schema": "plan-approval-receipt/1",
        "plan_id": f"{rid}-v1",
        "status": "approved",
        "plan_sha256": "a" * 64,
        "open_blocker_ids": [],
    })
    for idx in range(extra_files):
        raw = req_dir / "evidence" / f"raw-output-{idx}.txt"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text(f"payload-{rid}-{idx}\n" * 20, encoding="utf-8")
    _age_tree(req_dir, age_hours)
    if with_lock:
        lock_file = req_dir / "plan-review-ledger.json.lock"
        lock_file.write_text("held", encoding="utf-8")
        # Keep lock file brand-new to prove it does not skew active_window mtime.
        now = time.time()
        os.utime(lock_file, (now, now))
    return req_dir


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-m", "synodx", *args],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False,
    )


class CoordinationExitOrchestratorTests(unittest.TestCase):
    def test_non_standard_receipt_names_block_exit(self):
        cases = (
            ("wp.json", "CHANGES_REQUESTED"),
            ("worker-wp.json", "BLOCK"),
            ("nested/deep-sub.json", "CHANGES_REQUESTED"),
        )
        for rel, verdict in cases:
            with self.subTest(rel=rel, verdict=verdict):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    req_dir = _make_terminal_request(root, "slice-nonstd-20261001")
                    _write_json(req_dir / rel, {
                        "schema": "wp-audit-receipt/1",
                        "plan_id": "slice-nonstd-20261001-v1",
                        "seat": "REVIEW-1",
                        "verdict": verdict,
                        "open_blockers": 1,
                    })
                    plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
                    self.assertEqual(plan["eligible_request_ids"], [])
                    reasons = plan["protected_requests"][0]["reasons"]
                    self.assertTrue(any("unclosed_audit_receipt" in r for r in reasons), reasons)

    def test_corrupt_and_non_dict_json_are_protected(self):
        for name, content in (("bad.json", "{broken"), ("arr.json", "[1, 2, 3]")):
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    req_dir = _make_terminal_request(root, "slice-corrupt-20261002")
                    (req_dir / "evidence" / name).write_text(content, encoding="utf-8")
                    plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
                    self.assertEqual(plan["eligible_request_ids"], [])
                    reasons = plan["protected_requests"][0]["reasons"]
                    self.assertIn(f"unreadable_audit_receipt:evidence/{name}", reasons)

    def test_missing_authority_references_protect_request(self):
        keys = (
            ("audit_receipt_path", "evidence/missing-audit.json"),
            ("wp_audit_receipt_path", "evidence/missing-wp.json"),
            ("receipt_path", "evidence/missing-receipt.json"),
            ("superseded_audit_receipt_paths", ["evidence/missing-old.json"]),
        )
        for key, value in keys:
            with self.subTest(key=key):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    req_dir = _make_terminal_request(root, "slice-ref-20261003")
                    _write_json(req_dir / "dispatch-manifest.json", {
                        "schema": "slice-dispatch-manifest/1",
                        "final_code_audit": {"seats": {"REVIEW-1": {key: value}}},
                    })
                    plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
                    self.assertEqual(plan["eligible_request_ids"], [])
                    reasons = plan["protected_requests"][0]["reasons"]
                    self.assertTrue(
                        any("missing_referenced_receipt" in r for r in reasons), reasons)

    def test_formal_vs_advisory_distinction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_dir = _make_terminal_request(root, "slice-adv-20261004")
            _write_json(req_dir / "evidence" / "adv-1.json", {
                "schema": "wp-audit-receipt/1",
                "advisory_only": True,
                "verdict": "BLOCK",
                "open_blockers": 2,
            })
            _write_json(req_dir / "evidence" / "adv-2.json", {
                "schema": "wp-audit-receipt/1",
                "voting_weight": 0,
                "verdict": "CHANGES_REQUESTED",
                "open_blockers": 1,
            })
            _write_json(req_dir / "evidence" / "adv-3.json", {
                "schema": "wp-audit-receipt/1",
                "seat": "ADVISORY-1",
                "verdict": "BLOCK",
                "open_blockers": 1,
            })
            plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(plan["eligible_request_ids"], ["slice-adv-20261004"])

            _write_json(req_dir / "evidence" / "formal-block.json", {
                "schema": "wp-audit-receipt/1",
                "seat": "REVIEW-2",
                "voting_weight": 1,
                "verdict": "BLOCK",
                "open_blockers": 1,
            })
            blocked = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(blocked["eligible_request_ids"], [])

    def test_same_plan_valid_supersession_vs_cross_plan_fake(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-sup-20261005"
            req_dir = _make_terminal_request(root, rid)
            _write_json(req_dir / "evidence" / "r1-wp-audit.json", {
                "schema": "wp-audit-receipt/1",
                "receipt_id": "r1-audit",
                "plan_id": f"{rid}-v1",
                "seat": "REVIEW-1",
                "verdict": "CHANGES_REQUESTED",
                "open_blockers": 1,
                "superseded_by": "r2-audit",
            })
            _write_json(req_dir / "evidence" / "r2-wp-audit.json", {
                "schema": "wp-audit-receipt/1",
                "receipt_id": "r2-audit",
                "plan_id": f"{rid}-v1",
                "seat": "REVIEW-1",
                "verdict": "PASS",
                "open_blockers": 0,
                "supersedes": "r1-audit",
            })
            plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(plan["eligible_request_ids"], [rid])

            # Cross-plan unapproved successor must be rejected.
            _write_json(req_dir / "evidence" / "r2-wp-audit.json", {
                "schema": "wp-audit-receipt/1",
                "receipt_id": "r2-audit",
                "plan_id": "other-unapproved-plan-v9",
                "seat": "REVIEW-1",
                "verdict": "PASS",
                "open_blockers": 0,
                "supersedes": "r1-audit",
            })
            blocked = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(blocked["eligible_request_ids"], [])

    def test_empty_eligible_short_circuits_compression_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_terminal_request(root, "slice-recent-20261006")
            with mock.patch.object(
                compressor, "plan_request_archive_compression",
                side_effect=AssertionError("should not scan repo when eligible_ids is empty"),
            ):
                plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=10)
            self.assertEqual(plan["eligible_request_ids"], [])
            self.assertEqual(
                plan["compression_plan"]["skipped_reason"], "no_eligible_requests")


class CoordinationExitRunnerAndCliTests(unittest.TestCase):
    def test_real_archive_excludes_lock_file_and_keeps_it_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-archive-20261010"
            req_dir = _make_terminal_request(
                root, rid, extra_files=3, age_hours=72.0, with_lock=True)
            lock_path = req_dir / "plan-review-ledger.json.lock"
            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, min_age_hours=24.0, include_worktrees=False)
            self.assertEqual(plan["eligible_request_ids"], [rid])
            self.assertGreater(plan["reclaimable_bytes"], 0)
            for key in ("terminal_checks_ms", "active_window_ms",
                        "compression_plan_ms", "worktrees_ms"):
                self.assertIn(key, plan["stage_timings_ms"])
            entry = plan["compression_plan"]["entries"][0]
            cand_rels = [c["rel_path"] for c in entry["candidates"]]
            self.assertGreaterEqual(len(cand_rels), 2)
            self.assertFalse(any(rel.endswith(".lock") for rel in cand_rels))

            plan_file = root / "exit-plan.json"
            _write_json(plan_file, plan)
            receipt = runner.apply_coordination_exit_plan(
                root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                confirm=True, min_age_hours=24.0)
            self.assertEqual(receipt["archived_request_ids"], [rid])
            self.assertEqual(receipt["skipped_toctou"], [])
            self.assertTrue((req_dir / compressor.ARCHIVE_FILENAME).is_file())
            self.assertTrue((req_dir / compressor.MANIFEST_FILENAME).is_file())
            self.assertTrue(lock_path.is_file())
            self.assertEqual(lock_path.read_text(encoding="utf-8"), "held")
            self.assertTrue(Path(receipt["receipt_path"]).is_file())
            for rel in cand_rels:
                self.assertFalse((req_dir / rel).exists())

    def test_post_plan_blocker_is_skipped_toctou(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-toctou-20261011"
            req_dir = _make_terminal_request(root, rid, extra_files=2, age_hours=72.0)
            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, include_worktrees=False)
            self.assertEqual(plan["eligible_request_ids"], [rid])
            plan_file = root / "plan.json"
            _write_json(plan_file, plan)

            # Inject a new formal blocker between plan and apply.
            _write_json(req_dir / "evidence" / "late-block.json", {
                "schema": "wp-audit-receipt/1",
                "seat": "REVIEW-1",
                "verdict": "BLOCK",
                "open_blockers": 1,
            })
            receipt = runner.apply_coordination_exit_plan(
                root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                confirm=True)
            self.assertEqual(receipt["archived_request_ids"], [])
            self.assertEqual(len(receipt["skipped_toctou"]), 1)
            self.assertEqual(receipt["skipped_toctou"][0]["request_id"], rid)
            self.assertTrue((req_dir / "evidence" / "raw-output-0.txt").is_file())

    def test_external_blocker_triggers_pre_unlink_check_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-preunlink-20261012"
            req_dir = _make_terminal_request(root, rid, extra_files=2, age_hours=72.0)
            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, include_worktrees=False)
            plan_file = root / "plan.json"
            _write_json(plan_file, plan)

            orig_unlink = compressor._delete_one_verified_file
            injected = {"done": False}

            def _inject_then_delete(rdir, item):
                if not injected["done"]:
                    injected["done"] = True
                    _write_json(rdir / "evidence" / "injected-blocker.json", {
                        "schema": "wp-audit-receipt/1",
                        "seat": "SUPERVISOR-1",
                        "verdict": "BLOCK",
                        "open_blockers": 1,
                    })
                return orig_unlink(rdir, item)

            with mock.patch.object(
                compressor, "_delete_one_verified_file", side_effect=_inject_then_delete
            ):
                receipt = runner.apply_coordination_exit_plan(
                    root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                    confirm=True)
            self.assertEqual(receipt["archived_request_ids"], [])
            self.assertEqual(receipt["skipped_toctou"][0]["request_id"], rid)
            # Second raw file must remain undeleted because pre_unlink_check aborted.
            self.assertTrue((req_dir / "evidence" / "raw-output-1.txt").is_file())

    def test_fail_closed_guards_confirm_digest_and_active_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_terminal_request(root, "slice-guard-20261013", age_hours=72.0)
            with self.assertRaises(runner.CoordinationExitError) as ctx:
                runner.run_coordination_exit_plan(
                    root, keep_recent=0, min_age_hours=1.0, include_worktrees=False)
            self.assertEqual(ctx.exception.code, "active_window_below_minimum")

            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, min_age_hours=1.0,
                allow_short_active_window=True, include_worktrees=False)
            plan_file = root / "plan.json"
            _write_json(plan_file, plan)

            with self.assertRaises(runner.CoordinationExitError) as ctx:
                runner.apply_coordination_exit_plan(
                    root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                    confirm=False)
            self.assertEqual(ctx.exception.code, "confirm_required")

            with self.assertRaises(runner.CoordinationExitError) as ctx:
                runner.apply_coordination_exit_plan(
                    root, plan_path=plan_file, expected_digest="0" * 64,
                    confirm=True)
            self.assertEqual(ctx.exception.code, "plan_digest_mismatch")

            with self.assertRaises(runner.CoordinationExitError) as ctx:
                runner.apply_coordination_exit_plan(
                    root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                    confirm=True, min_age_hours=2.0)
            self.assertEqual(ctx.exception.code, "active_window_below_minimum")

    def test_future_mtime_protected_as_recent_active_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_dir = _make_terminal_request(root, "slice-future-20261014", age_hours=72.0)
            future = time.time() + 3600
            target = req_dir / "evidence" / "raw-output-0.txt"
            os.utime(target, (future, future))
            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, min_age_hours=24.0, include_worktrees=False)
            self.assertEqual(plan["eligible_request_ids"], [])
            protected = {item["request_id"]: item["reasons"]
                         for item in plan["protected_requests"]}
            self.assertIn("recent_active_window", protected["slice-future-20261014"])

    def test_cli_end_to_end_plan_apply_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-cli-20261015"
            _make_terminal_request(root, rid, extra_files=2, age_hours=72.0, with_lock=True)
            plan_out = root / "cli-plan.json"
            proc = _run_cli(
                "gc", "coordination-exit", "plan", str(root),
                "--keep-recent", "0", "--no-worktrees", "--output", str(plan_out))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            plan = json.loads(plan_out.read_text(encoding="utf-8"))
            self.assertEqual(plan["eligible_request_ids"], [rid])

            # Missing --confirm fails closed with exit code 2.
            bad = _run_cli(
                "gc", "coordination-exit", "apply", str(root),
                "--plan", str(plan_out), "--expected-digest", plan["plan_digest"])
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(json.loads(bad.stdout)["code"], "confirm_required")

            # Valid apply succeeds with exit code 0.
            apply_out = root / "cli-receipt.json"
            good = _run_cli(
                "gc", "coordination-exit", "apply", str(root),
                "--plan", str(plan_out), "--expected-digest", plan["plan_digest"],
                "--confirm", "--output", str(apply_out))
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            receipt = json.loads(apply_out.read_text(encoding="utf-8"))
            self.assertEqual(receipt["archived_request_ids"], [rid])


class FailClosedReceiptAndTransactionTests(unittest.TestCase):
    """Code Audit R1 B01/B02 fail-closed 回归。"""

    def test_unknown_schema_missing_verdict_and_open_blockers_protect(self):
        cases = (
            ("unknown.json", {"schema": "unknown/9"}, "unknown_json_schema:unknown.json:unknown/9"),
            ("no-verdict.json", {"schema": "wp-audit-receipt/1", "seat": "review-1"},
             "unverifiable_blocker_state:no-verdict.json"),
            ("open-ids.json", {"schema": "wp-audit-receipt/1", "verdict": "PASS",
                               "open_blocker_ids": ["B1"]},
             "unclosed_audit_receipt:open-ids.json:PASS:1"),
            ("bad-approval.json", {"schema": "plan-approval-receipt/1", "status": "withdrawn"},
             "invalid_plan_approval_receipt:bad-approval.json"),
            ("non-audit.json", {"schema": "coordination-exit-receipt/1", "open_blockers": 1},
             "unverifiable_blocker_state:non-audit.json"),
        )
        for name, payload, expected in cases:
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    req_dir = _make_terminal_request(root, "slice-fc-20261016")
                    _write_json(req_dir / name, payload)
                    plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
                    self.assertEqual(plan["eligible_request_ids"], [])
                    self.assertIn(expected, plan["protected_requests"][0]["reasons"])

    def test_valid_plan_approval_receipt_allows_exit_and_double_artifact_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-approved-20261019"
            req_dir = _make_terminal_request(root, rid, extra_files=2, age_hours=72.0)
            receipt = json.loads(
                (req_dir / "plan-approval-receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["schema"], "plan-approval-receipt/1")
            self.assertEqual(receipt["open_blocker_ids"], [])
            plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(plan["eligible_request_ids"], [rid])
            self.assertEqual(plan["protected_requests"], [])

            plan = runner.run_coordination_exit_plan(
                root, keep_recent=0, min_age_hours=24.0, include_worktrees=False)
            plan_file = root / "plan.json"
            _write_json(plan_file, plan)
            applied = runner.apply_coordination_exit_plan(
                root, plan_path=plan_file, expected_digest=plan["plan_digest"],
                confirm=True, min_age_hours=24.0)
            self.assertEqual(applied["archived_request_ids"], [rid])
            self.assertTrue((req_dir / compressor.ARCHIVE_FILENAME).is_file())
            self.assertTrue((req_dir / compressor.MANIFEST_FILENAME).is_file())

    def test_plan_approval_receipt_malformed_variants_protect(self):
        variants = (
            ("missing-open-blocker-ids", {}),
            ("null-open-blocker-ids", {"open_blocker_ids": None}),
            ("positive-open-blockers", {"open_blockers": 1}),
            ("block-verdict", {"verdict": "BLOCK"}),
            ("changes-requested-verdict", {"verdict": "CHANGES_REQUESTED"}),
        )
        for name, overrides in variants:
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    rid = "slice-plan-bad-20261020"
                    req_dir = _make_terminal_request(root, rid)
                    payload = {
                        "schema": "plan-approval-receipt/1",
                        "plan_id": f"{rid}-v1",
                        "plan_sha256": "a" * 64,
                        "status": "approved",
                        "open_blocker_ids": [],
                    }
                    payload.update(overrides)
                    if name == "missing-open-blocker-ids":
                        payload.pop("open_blocker_ids")
                    _write_json(req_dir / "plan-approval-receipt.json", payload)
                    plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
                    self.assertEqual(plan["eligible_request_ids"], [])
                    reasons = plan["protected_requests"][0]["reasons"]
                    self.assertIn(
                        "invalid_plan_approval_receipt:plan-approval-receipt.json", reasons)

    def test_dispatch_manifest_referenced_bad_plan_receipt_protects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-plan-ref-20261021"
            req_dir = _make_terminal_request(root, rid)
            bad_name = f"{rid}-bad-approval.json"
            bad_path = root / "shared" / bad_name
            _write_json(bad_path, {
                "schema": "plan-approval-receipt/1",
                "plan_id": f"{rid}-v1",
                "plan_sha256": "a" * 64,
                "status": "approved",
                "open_blocker_ids": [],
                "verdict": "BLOCK",
            })
            _write_json(req_dir / "dispatch-manifest.json", {
                "schema": "slice-dispatch-manifest/1",
                "final_code_audit": {"seats": {"REVIEW-1": {"receipt_path": str(bad_path)}}},
            })
            plan = exit_orch.plan_coordination_lifecycle_exit(root, keep_recent=0)
            self.assertEqual(plan["eligible_request_ids"], [])
            reasons = plan["protected_requests"][0]["reasons"]
            self.assertIn(f"invalid_plan_approval_receipt:shared/{bad_name}", reasons)

    def test_pre_unlink_check_verifies_registered_output_existence_and_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_dir = root / "coordination" / "requests" / "slice-tx-20261017"
            req_dir.mkdir(parents=True)
            (req_dir / "result.md").write_text("status: merged\n", encoding="utf-8")
            hook = runner._make_pre_unlink_check(root, {req_dir.name: {}}, set(), 1e12, 0)
            self.assertEqual(hook(req_dir, {}, ()), ["archive_output_missing"])
            self.assertEqual(hook(req_dir, {"a.json"}, ()), ["archive_output_missing"])
            self.assertEqual(hook(req_dir, {"a.json": "0" * 64}, ()),
                             ["archive_output_missing:a.json"])
            (req_dir / "a.json").write_text("hello", encoding="utf-8")
            self.assertEqual(hook(req_dir, {"a.json": "0" * 64}, ()),
                             ["archive_output_drifted:a.json"])

    def test_lock_two_failure_becomes_skipped_toctou(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_dir = _make_terminal_request(root, "slice-lock2-20261018")
            original = store_locked_json.locked_file

            def flaky(path, **kwargs):
                if path.name == "plan-review-ledger.json":
                    raise runner.CoordinationExitError("lock_failed")
                return original(path, **kwargs)

            with mock.patch.object(store_locked_json, "locked_file", side_effect=flaky):
                result = runner._apply_verified_locked(
                    root, [req_dir.name], {req_dir.name: {}}, set(), 1e12, 0)
            self.assertEqual(result["applied_request_ids"], [])
            self.assertEqual(result["results"], [{
                "request_id": req_dir.name, "status": "skipped_toctou",
                "reasons": ["lock_failed"]}])


if __name__ == "__main__":
    unittest.main()
