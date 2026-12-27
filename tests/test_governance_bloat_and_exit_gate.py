"""防膨胀门禁与 coordination/ 退出编排定向单元测试。"""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import code_size_and_bloat_gate as bloat
from synodx import coordination_exit_orchestrator as exit_orch
from synodx import store_plan_cross_review as cross_review

ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_root(tmp: str | Path) -> Path:
    root = Path(tmp)
    (root / "synodx").mkdir(parents=True, exist_ok=True)
    (root / "coordination" / "requests").mkdir(parents=True, exist_ok=True)
    return root


def _python_with_function(func_lines: int, name: str = "big") -> str:
    body = ["    pass"] * (func_lines - 2)
    return "\n".join([f"def {name}():", *body, "    return None"]) + "\n"


def _valid_ledger(plan_id: str = "plan-v1", state: str = "approved", **extra) -> dict:
    ledger = cross_review.empty_plan_review_ledger()
    entry = {
        "plan_id": plan_id,
        "state": state,
        "anchor": {
            "plan_id": plan_id,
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
    entry.update(extra)
    ledger["plans"][plan_id] = entry
    return ledger


def _write_ledger(req_dir: Path, ledger: dict) -> None:
    cross_review.validate_plan_review_ledger(ledger)
    _write(req_dir / "plan-review-ledger.json", json.dumps(ledger, ensure_ascii=False))


def _terminal_result(status: str = "merged") -> str:
    return f"---\nstatus: {status}\n---\n# 结果\n已完成。\n"


class PythonSizeAndBloatGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bloat-gate-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _make_root(self._tmp.name)

    def test_detects_new_long_function_hard_file_and_soft_warning(self):
        _write(self.root / "synodx" / "long_func.py", _python_with_function(105))
        _write(self.root / "synodx" / "god_new.py", "# padding\n" * 805)
        _write(self.root / "synodx" / "soft_new.py", "# padding\n" * 410)
        report = bloat.audit_python_size_and_bloat(self.root)
        self.assertEqual(report["schema"], "code-size-and-bloat-gate/1")
        self.assertEqual(report["checked_files"], 3)
        self.assertFalse(report["ok"])
        self.assertEqual([item["code"] for item in report["function_violations"]],
                         ["function_exceeds_limit"])
        self.assertEqual(report["function_violations"][0]["lines"], 105)
        self.assertEqual([item["code"] for item in report["file_hard_violations"]],
                         ["new_file_exceeds_hard_limit"])
        self.assertEqual([item["code"] for item in report["soft_warnings"]],
                         ["new_file_soft_limit_warning"])
        (self.root / "synodx" / "long_func.py").unlink()
        (self.root / "synodx" / "god_new.py").unlink()
        soft_only = bloat.audit_python_size_and_bloat(self.root)
        self.assertTrue(soft_only["ok"])
        self.assertEqual(len(soft_only["soft_warnings"]), 1)

    def test_legacy_caps_inventory_does_not_block_but_growth_does(self):
        _write(self.root / "synodx" / "legacy.py", _python_with_function(100, "fn"))
        report = bloat.audit_python_size_and_bloat(
            self.root, legacy_line_caps={"legacy.py": 100},
            legacy_func_caps={"legacy.py:fn": 100})
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["legacy_function_inventory"]), 1)
        self.assertFalse(report["legacy_growth_violations"])
        _write(self.root / "synodx" / "legacy.py",
               _python_with_function(105, "fn") + "# extra\n" * 5)
        grown = bloat.audit_python_size_and_bloat(
            self.root, legacy_line_caps={"legacy.py": 100},
            legacy_func_caps={"legacy.py:fn": 100})
        self.assertFalse(grown["ok"])
        self.assertEqual([item["code"] for item in grown["legacy_growth_violations"]],
                         ["legacy_god_file_grew"])
        self.assertEqual([item["code"] for item in grown["function_violations"]],
                         ["legacy_function_grew"])

    def test_real_repo_baseline_has_zero_hard_violations(self):
        self.assertEqual(len(bloat.LEGACY_LINE_CAPS), 41)
        self.assertEqual(bloat.LEGACY_LINE_CAPS["trace_lane_registry.py"], 8030)
        self.assertEqual(bloat.LEGACY_LINE_CAPS["dispatch_command.py"], 5453)
        self.assertEqual(bloat.LEGACY_LINE_CAPS["dashboard_trace_ui.py"], 5285)
        self.assertEqual(bloat.LEGACY_LINE_CAPS["dashboard_control_center_routes.py"], 1367)
        self.assertLessEqual(bloat.LEGACY_LINE_CAPS["layered_config_manager.py"], 480)
        self.assertEqual(bloat.LEGACY_FUNC_LINE_CAPS, {})
        report = bloat.audit_python_size_and_bloat(ROOT)
        self.assertTrue(report["ok"])
        self.assertGreaterEqual(report["checked_files"], 355)
        self.assertEqual(report["function_violations"], [])
        self.assertEqual(report["legacy_growth_violations"], [])
        self.assertEqual(report["file_hard_violations"], [])


class CoordinationBloatAndUiReferenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bloat-evidence-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _make_root(self._tmp.name)

    def test_coordination_request_bloat_positive_and_negative(self):
        small = _write(self.root / "coordination" / "requests" / "r1" / "evidence" / "a.json",
                       "{}")
        big = _write(self.root / "coordination" / "requests" / "r2" / "evidence" / "b.json",
                     "x" * 300000)
        report = bloat.audit_coordination_request_bloat(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["max_bytes"], 262144)
        self.assertEqual(report["oversized_files"],
                         [{"path": "coordination/requests/r2/evidence/b.json",
                           "bytes": 300000}])
        tracked = bloat.audit_coordination_request_bloat(
            self.root, tracked_paths=[str(small.relative_to(self.root))],
            max_evidence_json_bytes=1000)
        self.assertTrue(tracked["ok"])
        self.assertEqual(tracked["oversized_files"], [])
        self.assertFalse(bloat.audit_coordination_request_bloat(
            self.root, tracked_paths=[big], max_evidence_json_bytes=1000)["ok"])

    def test_deprecated_api_ui_references_positive_and_negative(self):
        deprecated = {"/api/v1/snapshot": "GET /api/v1/workspace/overview"}
        _write(self.root / "synodx" / "dashboard_sample_ui.py",
               "url = '/api/v1/snapshot'\n")
        report = bloat.audit_deprecated_api_ui_references(
            self.root, deprecated_map=deprecated)
        self.assertFalse(report["ok"])
        self.assertEqual(report["hits"], [{
            "path": "synodx/dashboard_sample_ui.py",
            "deprecated_path": "/api/v1/snapshot",
            "replacement": "GET /api/v1/workspace/overview",
        }])
        _write(self.root / "synodx" / "dashboard_ui_assets.py",
               "const endpoint = '/api/v1/workspace/overview';\n")
        assets_only = bloat.audit_deprecated_api_ui_references(
            self.root, deprecated_map=deprecated,
            target_files=[self.root / "synodx" / "dashboard_ui_assets.py"])
        self.assertTrue(assets_only["ok"])
        self.assertEqual(assets_only["hits"], [])


class OffloadSchedulingDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="diag-offload-")
        self.addCleanup(self._tmp.cleanup)
        self.runtime_root = Path(self._tmp.name) / ".runtime"
        self.runtime_root.mkdir(parents=True)

    def test_atomic_write_and_sha256_readback(self):
        payload = {
            "selection_diagnostics": {"candidates": [1, 2, 3]},
            "allocation": {"pool": "pool-b"},
            "retests": [],
            "gate_summary": {"ok": True},
            "skipped": ["pool-a"],
            "uncovered_enabled_pools": [],
            "scheduling_decision": {"decision_id": "dec-20261225-001"},
            "noise": "must_not_be_offloaded",
        }
        result = exit_orch.offload_scheduling_diagnostics(
            payload, runtime_root=self.runtime_root, decision_id="dec-20261225-001")
        self.assertEqual(result["runtime_rel_path"],
                         ".runtime/dispatch-dumps/dec-20261225-001.json")
        target = self.runtime_root / "dispatch-dumps" / "dec-20261225-001.json"
        data = target.read_bytes()
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result["bytes"], len(data))
        body = json.loads(data.decode("utf-8"))
        self.assertNotIn("noise", body)
        self.assertEqual(body["selection_diagnostics"], {"candidates": [1, 2, 3]})
        self.assertEqual(body["scheduling_decision"], {"decision_id": "dec-20261225-001"})

    def test_rejects_invalid_decision_id(self):
        invalid = ["", "..", "a/b", "a\\b", "bad\nid", "bad\x00id", "a" * 129,
                   None, 123, "a b"]
        for value in invalid:
            with self.subTest(decision_id=value):
                with self.assertRaises(ValueError):
                    exit_orch.offload_scheduling_diagnostics(
                        {}, runtime_root=self.runtime_root, decision_id=value)

    def test_rejects_reparse_path_escape(self):
        try:
            os.symlink(Path(self._tmp.name), self.runtime_root / "dispatch-dumps",
                       target_is_directory=True)
        except OSError:
            with mock.patch.object(exit_orch.paths, "reject_reparse_chain",
                                   side_effect=ValueError("symlink or junction in path")):
                with self.assertRaises(ValueError):
                    exit_orch.offload_scheduling_diagnostics(
                        {"allocation": {}}, runtime_root=self.runtime_root,
                        decision_id="dec-escape-test")
            return
        with self.assertRaises(ValueError):
            exit_orch.offload_scheduling_diagnostics(
                {"allocation": {}}, runtime_root=self.runtime_root,
                decision_id="dec-escape-test")


class PlanCoordinationLifecycleExitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="exit-orch-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _make_root(self._tmp.name)
        self.requests = self.root / "coordination" / "requests"

    def _request(self, rid: str, result: str | None = None,
                 ledger: dict | None = None) -> Path:
        req_dir = self.requests / rid
        req_dir.mkdir(parents=True, exist_ok=True)
        if result is not None:
            _write(req_dir / "result.md", result)
        if ledger is not None:
            _write_ledger(req_dir, ledger)
        return req_dir

    def _protected(self, report: dict, rid: str) -> list[str]:
        return next(item["reasons"] for item in report["protected_requests"]
                    if item["request_id"] == rid)

    def test_blocks_in_progress_result_status(self):
        self._request("r-in-progress-20261201", _terminal_result("in_progress"))
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertIn("non_terminal_result_status:in_progress",
                      self._protected(report, "r-in-progress-20261201"))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_blocks_approved_plan_without_delivery(self):
        req = self._request("r-approved-20261201", ledger=_valid_ledger())
        _write(req / "plan-approval-receipt.json", "{}")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        reasons = self._protected(report, "r-approved-20261201")
        self.assertIn("missing_result_md", reasons)
        self.assertFalse(any("non_terminal_plan" in item for item in reasons))
        _write(req / "result.md", _terminal_result("draft"))
        again = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertIn("non_terminal_result_status:draft",
                      self._protected(again, "r-approved-20261201"))

    def test_blocks_missing_ledger_when_plan_review_applies(self):
        req = self._request("r-no-ledger-20261201", _terminal_result())
        _write(req / "plan-frozen-v1.6.md", "# frozen\n")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertIn("missing_plan_review_ledger",
                      self._protected(report, "r-no-ledger-20261201"))

    def test_blocks_free_prose_without_machine_declaration(self):
        self._request("r-prose-20261201", "# 结果\n本切片已经完成并合入主线。\n")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertIn("missing_machine_readable_exit_declaration",
                      self._protected(report, "r-prose-20261201"))

    def test_accepts_exit_status_and_terminal_exit_markers(self):
        self._request("r-exit-status-20261201", "---\nexit_status: accepted_archived\n---\n")
        self._request("r-terminal-flag-20261201", "# 结果\nterminal_exit: true\n")
        self._request("r-late-status-20261201",
                      "# 结果\n" + "正文\n" * 35 + "status: merged\n")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertEqual(report["protected_requests"], [
            {"request_id": "r-late-status-20261201",
             "reasons": ["missing_machine_readable_exit_declaration"]},
        ])

    def test_hold_markers_hold_ids_and_corrupt_ledger_fail_closed(self):
        self._request("r-hold-json-20261201", _terminal_result())
        _write(self.requests / "r-hold-json-20261201" / "archive-hold.json", "{}")
        self._request("r-hold-dot-20261201", _terminal_result())
        _write(self.requests / "r-hold-dot-20261201" / ".archive-hold", "")
        self._request("r-hold-id-20261201", _terminal_result())
        self._request("r-corrupt-20261201", _terminal_result())
        _write(self.requests / "r-corrupt-20261201" / "plan-review-ledger.json", "{bad")
        report = exit_orch.plan_coordination_lifecycle_exit(
            self.root, hold_ids=["r-hold-id-20261201"])
        self.assertIn("hold_marker:archive-hold.json",
                      self._protected(report, "r-hold-json-20261201"))
        self.assertIn("hold_marker:.archive-hold",
                      self._protected(report, "r-hold-dot-20261201"))
        self.assertIn("archive_hold", self._protected(report, "r-hold-id-20261201"))
        self.assertIn("unverifiable_blocker_state",
                      self._protected(report, "r-corrupt-20261201"))

    def test_blocks_non_terminal_plan_and_open_blockers_in_ledger(self):
        self._request("r-r2-20261201", _terminal_result(),
                      ledger=_valid_ledger(state="r2_cross"))
        self._request("r-blockers-20261201", _terminal_result(),
                      ledger=_valid_ledger(open_blocker_ids=["B-1"]))
        report = exit_orch.plan_coordination_lifecycle_exit(self.root)
        self.assertIn("non_terminal_plan:plan-v1:r2_cross",
                      self._protected(report, "r-r2-20261201"))
        self.assertIn("unclosed_plan_blockers:plan-v1",
                      self._protected(report, "r-blockers-20261201"))

    def _write_audit(self, req: Path, name: str, **fields) -> None:
        _write(req / "evidence" / f"{name}-wp-audit.json", json.dumps(fields))

    def test_audit_receipt_blocks_then_explicit_supersedes_allows(self):
        req = self._request("r-audit-20261201", _terminal_result(),
                            ledger=_valid_ledger())
        _write(req / "evidence" / "r1-wp-audit.json", json.dumps({
            "plan_id": "plan-v1", "receipt_id": "r1-wp-audit",
            "open_blockers": 2, "verdict": "BLOCK",
        }))
        blocked = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt" in reason
                            for reason in self._protected(blocked, "r-audit-20261201")))
        _write_ledger(req, _valid_ledger(state="approved",
                                         supersedes="r1-wp-audit"))
        allowed = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertEqual(allowed["protected_requests"], [])
        self.assertEqual(allowed["eligible_request_ids"], ["r-audit-20261201"])

    def test_audit_superseded_by_without_successor_original_is_protected(self):
        req = self._request("r-no-successor-20261201", _terminal_result(),
                            ledger=_valid_ledger())
        self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                            for reason in self._protected(report, "r-no-successor-20261201")))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_audit_superseded_substring_match_is_protected(self):
        req = self._request("r-substring-20261201", _terminal_result(),
                            ledger=_valid_ledger())
        self._write_audit(req, "r10", plan_id="plan-v1", receipt_id="r10-wp-audit",
                          open_blockers=2, verdict="BLOCK")
        self._write_audit(req, "r2", plan_id="plan-v2", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0, supersedes="r1")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt:r10-wp-audit.json" in reason
                            for reason in self._protected(report, "r-substring-20261201")))

    def test_audit_withdrawn_or_rejected_plan_successor_is_protected(self):
        for state in ("withdrawn", "rejected"):
            with self.subTest(state=state):
                rid = f"r-{state}-20261201"
                req = self._request(rid, _terminal_result(), ledger=_valid_ledger())
                self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                                  open_blockers=2, verdict="BLOCK",
                                  superseded_by="plan-v2")
                _write(req / "plan-approval-receipt.json", json.dumps({
                    "schema": "plan-approval-receipt/1", "plan_id": "plan-v2",
                    "status": state, "plan_sha256": "c" * 64,
                    "supersedes": "r1-wp-audit",
                }))
                report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
                self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                                    for reason in self._protected(report, rid)))
                (req / "plan-approval-receipt.json").unlink()

    def test_audit_blocking_or_open_blocker_successor_is_protected(self):
        for tag, verdict, blockers in (("block", "BLOCK", 0), ("open", "PASS", 2)):
            with self.subTest(tag=tag):
                rid = f"r-succ-{tag}-20261201"
                req = self._request(rid, _terminal_result(), ledger=_valid_ledger())
                self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                                  open_blockers=2, verdict="BLOCK")
                self._write_audit(req, "r2", plan_id="plan-v2", receipt_id="r2-wp-audit",
                                  verdict=verdict, open_blockers=blockers,
                                  supersedes="r1-wp-audit")
                report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
                self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                                    for reason in self._protected(report, rid)))

    def test_audit_one_way_superseded_by_without_successor_supersedes_is_protected(self):
        req = self._request("r-one-way-20261201", _terminal_result(),
                            ledger=_valid_ledger())
        self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        self._write_audit(req, "r2", plan_id="plan-v1", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0)
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                            for reason in self._protected(report, "r-one-way-20261201")))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_audit_unapproved_cross_plan_successor_is_protected(self):
        req = self._request("r-cross-unapproved-20261201", _terminal_result(),
                            ledger=_valid_ledger("plan-v1"))
        self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        self._write_audit(req, "r2", plan_id="plan-v2", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0,
                          supersedes="r1-wp-audit")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                            for reason in self._protected(report, "r-cross-unapproved-20261201")))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_audit_non_effective_status_successor_is_protected(self):
        for status in exit_orch.NON_EFFECTIVE_STATUSES:
            with self.subTest(status=status):
                rid = f"r-status-{status}-20261201"
                req = self._request(rid, _terminal_result(), ledger=_valid_ledger())
                self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                                  open_blockers=2, verdict="BLOCK",
                                  superseded_by="r2-wp-audit")
                self._write_audit(req, "r2", plan_id="plan-v1", receipt_id="r2-wp-audit",
                                  status=status, verdict="PASS", open_blockers=0,
                                  supersedes="r1-wp-audit")
                report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
                self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                                    for reason in self._protected(report, rid)))

    def test_audit_exact_approved_successor_allows_exit(self):
        ledger = _valid_ledger("plan-v1")
        ledger["plans"]["plan-v2"] = _valid_ledger("plan-v2")["plans"]["plan-v2"]
        same_plan_req = self._request("r-exact-same-plan-20261201", _terminal_result(),
                                      ledger=ledger)
        self._write_audit(same_plan_req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        self._write_audit(same_plan_req, "r2", plan_id="plan-v1", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0, supersedes="r1-wp-audit")
        cross_plan_req = self._request("r-exact-cross-plan-20261201", _terminal_result(),
                                       ledger=ledger)
        self._write_audit(cross_plan_req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        self._write_audit(cross_plan_req, "r2", plan_id="plan-v2", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0, supersedes="r1-wp-audit")
        plan_req = self._request("r-exact-plan-20261201", _terminal_result(),
                                 ledger=ledger)
        self._write_audit(plan_req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK", superseded_by="plan-v2")
        _write(plan_req / "plan-approval-receipt.json", json.dumps({
            "schema": "plan-approval-receipt/1", "plan_id": "plan-v2",
            "status": "approved", "plan_sha256": "d" * 64,
            "open_blocker_ids": [], "supersedes": "r1-wp-audit",
        }))
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertEqual(report["protected_requests"], [])
        self.assertEqual(report["eligible_request_ids"],
                         ["r-exact-cross-plan-20261201", "r-exact-plan-20261201",
                          "r-exact-same-plan-20261201"])

    def _approval_receipt_ledger_mismatch_case(self, rid: str,
                                               state: str | None) -> Path:
        ledger = _valid_ledger("plan-v1")
        if state is not None:
            ledger["plans"]["plan-v2"] = _valid_ledger(
                "plan-v2", state=state)["plans"]["plan-v2"]
        req = self._request(rid, _terminal_result())
        _write(req / "plan-review-ledger.json", json.dumps(ledger, ensure_ascii=False))
        self._write_audit(req, "r1", plan_id="plan-v1", receipt_id="r1-wp-audit",
                          open_blockers=2, verdict="BLOCK",
                          superseded_by="r2-wp-audit")
        self._write_audit(req, "r2", plan_id="plan-v2", receipt_id="r2-wp-audit",
                          verdict="PASS", open_blockers=0,
                          supersedes="r1-wp-audit")
        _write(req / "plan-approval-receipt.json", json.dumps({
            "schema": "plan-approval-receipt/1", "plan_id": "plan-v2",
            "status": "approved", "plan_sha256": "e" * 64,
            "open_blocker_ids": [], "supersedes": "r1-wp-audit",
        }))
        expected = {"plan-v1", "plan-v2"} if state == "approved" else {"plan-v1"}
        self.assertEqual(exit_orch._approved_plan_ids(req, ledger), expected)
        return req

    def test_approval_receipt_cannot_override_absent_ledger_plan(self):
        rid = "r-mismatch-absent-20261201"
        self._approval_receipt_ledger_mismatch_case(rid, None)
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(any("unclosed_audit_receipt:r1-wp-audit.json" in reason
                            for reason in self._protected(report, rid)))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_approval_receipt_cannot_override_withdrawn_ledger_plan(self):
        rid = "r-mismatch-withdrawn-20261201"
        self._approval_receipt_ledger_mismatch_case(rid, "withdrawn")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(self._protected(report, rid))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_approval_receipt_cannot_override_rejected_ledger_plan(self):
        rid = "r-mismatch-rejected-20261201"
        self._approval_receipt_ledger_mismatch_case(rid, "rejected")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertTrue(self._protected(report, rid))
        self.assertEqual(report["eligible_request_ids"], [])

    def test_approval_receipt_matches_approved_ledger_plan_allows_exit(self):
        rid = "r-mismatch-approved-20261201"
        self._approval_receipt_ledger_mismatch_case(rid, "approved")
        report = exit_orch.plan_coordination_lifecycle_exit(self.root, keep_recent=0)
        self.assertEqual(report["protected_requests"], [])
        self.assertEqual(report["eligible_request_ids"], [rid])

    def test_terminal_requests_enter_compression_plan_and_worktree_filter(self):
        for rid in ("r-old-20260101", "r-mid-20260102", "r-new-20260103"):
            self._request(rid, _terminal_result(), ledger=_valid_ledger())
        blocked = self._request("r-blocked-20260104", _terminal_result("blocked"))
        entries = [
            {"path": "/main", "is_main": True, "merged_into_main": True, "dirty": False},
            {"path": "/dirty", "is_main": False, "merged_into_main": True, "dirty": True},
            {"path": "/unmerged", "is_main": False, "merged_into_main": False, "dirty": False},
            {"path": "/protected", "is_main": False, "merged_into_main": True,
             "dirty": False, "request_id": blocked.name},
            {"path": "/protected-branch", "is_main": False, "merged_into_main": True,
             "dirty": False, "branch": f"codex/{blocked.name}"},
            {"path": "/prunable", "is_main": False, "merged_into_main": True,
             "dirty": False, "request_id": "r-old-20260101", "branch": "codex/done"},
        ]
        before = sorted(p.name for p in self.requests.iterdir())
        report = exit_orch.plan_coordination_lifecycle_exit(
            self.root, keep_recent=1, worktree_entries=entries)
        self.assertEqual(report["eligible_request_ids"],
                         ["r-old-20260101", "r-mid-20260102"])
        self.assertEqual({item["request_id"] for item in report["compression_plan"]["entries"]},
                         {"r-old-20260101", "r-mid-20260102"})
        self.assertEqual([item["path"] for item in report["prunable_worktrees"]],
                         ["/prunable"])
        self.assertEqual(sorted(p.name for p in self.requests.iterdir()), before)
        self.assertEqual(list(self.root.glob("**/*.tar.gz")), [])


if __name__ == "__main__":
    unittest.main()
