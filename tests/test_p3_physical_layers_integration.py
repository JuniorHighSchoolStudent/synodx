"""WP-P3-INTEGRATION: Phase 3 物理六层后端集成端到端回归（AC-1..AC-5）。"""

from __future__ import annotations

import ast
import contextlib
import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx import (
    api_response_envelope,
    coordination_exit_orchestrator as exit_orch,
    dispatch_analytics,
    dispatch_audit_wave,
    dispatch_command,
    dispatch_governance_gate,
    dispatch_prompt,
    request_archive_compressor as compressor,
    verification,
)
from synodx.interfaces import cli_dispatch_parser
from synodx.policy import api_deprecation_registry
from synodx.telemetry import coordination_exit_runner
from synodx.telemetry.dispatch_diagnostics_offload import (
    SCHEDULING_EVIDENCE_MAX_BYTES,
    compact_dispatch_receipt_diagnostics,
)
from tests.test_coordination_exit_cli import (
    _make_terminal_request, _run_cli, _write_json,
)
from tests.test_dispatch_diagnostics_offload import (
    REAL_RECEIPT, _governance_signature, _make_receipt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_COMMIT = "6fc6aedf"
SUBPACKAGES = ("policy", "storage", "orchestration", "telemetry", "interfaces")


def _json_bytes(value) -> int:
    return len(dispatch_prompt.dump_json_bytes(value))


_RECORDED_BASELINE_LINES = {
    "synodx/dispatch_analytics.py": 3677,
    "synodx/dispatch_command.py": 6361,
}


def _baseline_lines(rel_path: str) -> int:
    try:
        text = subprocess.check_output(
            ["git", "show", f"{BASE_COMMIT}:{rel_path}"],
            cwd=REPO_ROOT, text=True, encoding="utf-8", stderr=subprocess.DEVNULL,
        )
        return len(text.splitlines())
    except (OSError, subprocess.CalledProcessError):
        return _RECORDED_BASELINE_LINES[rel_path]


def _execute_and_capture(receipt: dict, root: Path) -> tuple[int, bytes, dict]:
    """驱动 execute_dispatch_subcommand 到 _emit 的真实集成点并捕获回执。"""
    receipt_path = root / "emitted-receipt.json"
    args = SimpleNamespace(project_root=root, receipt=receipt_path,
                           audit_exec_seat=None)
    captured = io.BytesIO()
    with mock.patch.object(sys, "stdout", mock.Mock(buffer=captured)), \
            mock.patch.object(dispatch_command, "_validate_execution_claim_args"), \
            mock.patch.object(dispatch_command, "_dispatch",
                              return_value=(copy.deepcopy(receipt), 0)):
        code = dispatch_command.execute_dispatch_subcommand(args)
    return code, captured.getvalue(), json.loads(receipt_path.read_text(encoding="utf-8"))


def _publish_targets(root: Path, rid: str) -> tuple[Path, dict, dict]:
    req_dir = root / "coordination" / "requests" / rid
    req_dir.mkdir(parents=True, exist_ok=True)
    final = {
        attr: req_dir / f"{attr}.json"
        for attr in ("raw_output", "wp_audit_receipt", "receipt")
    }
    staging = {
        attr: req_dir / f"staging-{attr}.json"
        for attr in ("raw_output", "wp_audit_receipt", "receipt")
    }
    return req_dir, staging, final


class PhysicalLayersIntegrationTests(unittest.TestCase):
    def test_docs_audit_all_gates_aligned(self):
        report = verification.run_repository_doc_audit(REPO_ROOT)
        self.assertTrue(report["aligned"], report.get("code_doc_bindings"))
        self.assertTrue(report["architecture"]["aligned"])
        self.assertTrue(report["code_doc_bindings"]["aligned"])
        self.assertTrue(report["code_governance_gate"]["ok"])
        self.assertTrue(report["links_and_assets"]["ok"])

    def test_baseline_slimming_and_subpackage_size_limits(self):
        self.assertGreaterEqual(
            _baseline_lines("synodx/dispatch_analytics.py")
            - len((REPO_ROOT / "synodx/dispatch_analytics.py").read_text(
                encoding="utf-8").splitlines()),
            800,
        )
        self.assertGreaterEqual(
            _baseline_lines("synodx/dispatch_command.py")
            - len((REPO_ROOT / "synodx/dispatch_command.py").read_text(
                encoding="utf-8").splitlines()),
            80,
        )
        self.assertLessEqual(
            len((REPO_ROOT / "synodx/interfaces/cli_dispatch_parser.py").read_text(
                encoding="utf-8").splitlines()),
            250,
        )
        checked = 0
        for pkg in SUBPACKAGES:
            for path in sorted((REPO_ROOT / "synodx" / pkg).rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                source = path.read_text(encoding="utf-8")
                self.assertLessEqual(len(source.splitlines()), 400, str(path))
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertLessEqual(
                            node.end_lineno - node.lineno + 1, 100,
                            f"{path}:{node.lineno} {node.name}",
                        )
                checked += 1
        self.assertGreaterEqual(checked, 12)
        self.assertTrue(
            dispatch_command.register_dispatch_subcommand
            is cli_dispatch_parser.register_dispatch_subcommand
        )

    def test_emit_large_receipt_offload_and_governance_equivalence(self):
        original = json.loads(REAL_RECEIPT.read_text(encoding="utf-8"))
        before = _json_bytes(original)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, emitted, written = _execute_and_capture(original, root)
            self.assertEqual(code, 0)
            compacted = json.loads(emitted)
            self.assertEqual(written, compacted)
            self.assertGreaterEqual(1.0 - _json_bytes(compacted) / before, 0.70)
            self.assertLessEqual(_json_bytes(compacted) / before, 0.30)
            self.assertIn("diagnostics_ref", compacted)
            self.assertIn("scheduling_evidence", compacted)
            evidence = compacted["scheduling_evidence"]
            self.assertLessEqual(_json_bytes(evidence), SCHEDULING_EVIDENCE_MAX_BYTES)
            ref = compacted["diagnostics_ref"]
            dump = root / ".synodx" / "dispatch-dumps" / f"{original['dispatch_id']}.json"
            self.assertTrue(dump.is_file())
            self.assertEqual(hashlib.sha256(dump.read_bytes()).hexdigest(), ref["sha256"])
            self.assertEqual(_governance_signature(original), _governance_signature(compacted))
            valid, reason = dispatch_audit_wave._validate_author_receipt_payload(
                compacted, "raw-dispatch.json", None)
            self.assertTrue(valid, reason)

    def test_emit_small_receipt_stays_inline(self):
        small = _make_receipt(large=False, decision_id="dsp-integration-small")
        before = _json_bytes(small)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _code, emitted, _written = _execute_and_capture(small, root)
            compacted = json.loads(emitted)
            self.assertNotIn("diagnostics_ref", compacted)
            self.assertNotIn("diagnostics_offload_error", compacted)
            self.assertEqual(compacted["selection_diagnostics"], small["selection_diagnostics"])
            self.assertEqual(compacted["retests"], small["retests"])
            self.assertIsNone(compacted["scheduling_evidence"]["full_diagnostics_ref"])
            self.assertEqual(_governance_signature(small), _governance_signature(compacted))
            self.assertFalse(
                (root / ".synodx" / "dispatch-dumps" / "dsp-integration-small.json").exists())

    def test_dispatch_command_and_audit_wave_share_archive_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _req_dir, staging, final = _publish_targets(root, "slice-lock-int-20261226")
            for path in staging.values():
                path.write_text('{"schema":"wp-audit-receipt/1","verdict":"PASS"}\n',
                                encoding="utf-8")
            outcome = {"_staging_paths": staging, "_final_paths": final}
            observed = []
            original_lock = compressor.request_archive_compression_lock

            @contextlib.contextmanager
            def tracking_lock(lock_root):
                with original_lock(lock_root):
                    observed.append(Path(lock_root).resolve())
                    yield

            with mock.patch.object(compressor, "request_archive_compression_lock",
                                   side_effect=tracking_lock):
                # 发布方被锁 1 阻塞，直到 apply 持有者释放。
                with original_lock(root):
                    cmd_done = threading.Event()
                    wave_done = threading.Event()
                    cmd_fn = lambda: (
                        dispatch_command._publish_with_archive_lock(
                            root, (final["receipt"],), lambda: cmd_done.set()),
                        cmd_done.set(),
                    )
                    wave_fn = lambda: (
                        dispatch_audit_wave._publish_terminal_seat_artifacts(outcome),
                        wave_done.set(),
                    )
                    t1 = threading.Thread(target=cmd_fn, daemon=True)
                    t2 = threading.Thread(target=wave_fn, daemon=True)
                    t1.start()
                    t2.start()
                    self.assertFalse(cmd_done.wait(0.2))
                    self.assertFalse(wave_done.wait(0.2))
                    self.assertEqual(observed, [])
                self.assertTrue(cmd_done.wait(3.0))
                self.assertTrue(wave_done.wait(3.0))
                t1.join(3.0)
                t2.join(3.0)
                self.assertEqual(observed, [root.resolve(), root.resolve()])
                for path in final.values():
                    self.assertTrue(path.is_file())

    def test_apply_plan_holds_same_lock_and_cli_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rid = "slice-cli-exit-20261226"
            req_dir = _make_terminal_request(root, rid, extra_files=2, with_lock=True)
            (req_dir / "plan-review-ledger.json.lock").write_text("held", encoding="utf-8")
            plan_result = _run_cli("gc", "coordination-exit", "plan", str(root),
                                   "--no-worktrees", "--keep-recent", "0")
            self.assertEqual(plan_result.returncode, 0, plan_result.stderr)
            plan = json.loads(plan_result.stdout)
            self.assertEqual(plan["eligible_request_ids"], [rid])
            self.assertIn("stage_timings_ms", plan)
            plan_path = root / "exit-plan.json"
            _write_json(plan_path, plan)
            digest = plan["plan_digest"]
            bad = _run_cli("gc", "coordination-exit", "apply", str(root),
                           "--plan", str(plan_path), "--expected-digest", digest)
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(json.loads(bad.stdout)["code"], "confirm_required")
            bad_digest = _run_cli("gc", "coordination-exit", "apply", str(root),
                                  "--plan", str(plan_path),
                                  "--expected-digest", "0" * 64, "--confirm")
            self.assertEqual(bad_digest.returncode, 2)
            self.assertEqual(json.loads(bad_digest.stdout)["code"], "plan_digest_mismatch")

            applied = _run_cli("gc", "coordination-exit", "apply", str(root),
                               "--plan", str(plan_path),
                               "--expected-digest", digest, "--confirm")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            receipt = json.loads(applied.stdout)
            self.assertEqual(receipt["verified_ids"], [rid])

            # 同进程复核 apply_coordination_exit_plan 确实持有锁 1。
            observed = []
            original_lock = compressor.request_archive_compression_lock

            @contextlib.contextmanager
            def tracking_lock(lock_root):
                with original_lock(lock_root):
                    observed.append(Path(lock_root).resolve())
                    yield

            with mock.patch.object(compressor, "request_archive_compression_lock",
                                   side_effect=tracking_lock):
                inproc = coordination_exit_runner.apply_coordination_exit_plan(
                    root, plan_path=plan_path, expected_digest=digest,
                    confirm=True, allow_short_active_window=True)
            self.assertEqual(observed, [root.resolve()])
            self.assertEqual(inproc["verified_ids"], [], "重复 apply 必须 fail-closed")
            self.assertTrue((req_dir / "plan-review-ledger.json.lock").is_file())
            self.assertTrue((req_dir / "archive-manifest.json").is_file())
            self.assertTrue((req_dir / "unlinked-archive.tar.gz").is_file())

    def test_real_repo_exit_plan_empty_candidates_under_five_seconds(self):
        before = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=REPO_ROOT, text=True, encoding="utf-8")
        started = time.perf_counter()
        plan = exit_orch.plan_coordination_lifecycle_exit(REPO_ROOT)
        elapsed = time.perf_counter() - started
        self.assertEqual(plan["eligible_request_ids"], [])
        self.assertLess(elapsed, 5.0)
        self.assertIn("compression_plan", plan)

        started = time.perf_counter()
        full = coordination_exit_runner.run_coordination_exit_plan(REPO_ROOT)
        full_elapsed = time.perf_counter() - started
        self.assertEqual(full["eligible_request_ids"], [])
        self.assertLess(full_elapsed, 5.0)
        self.assertTrue(full["worktrees"]["ok"])
        after = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=REPO_ROOT, text=True, encoding="utf-8")
        self.assertEqual(after, before)

    def test_core_evidence_budget_error_propagates_through_cli(self):
        """核心调度证据超预算必须沿 execute_dispatch_subcommand -> _compact -> _emit fail-closed。"""
        core_overflow = {
            "schema": "dispatch-receipt/1",
            "status": "dispatched",
            "dispatch_id": "dsp-core-budget",
            "seats": {"execution": [{"role": "EXEC-E1", "pool": "pool-a"}]},
            "execution": {"ran_seat_role": "EXEC-E1", "exit_code": 0},
            "policy_basis": {"effective_policy_digest": "sha256:" + "d" * 2200},
            "author_families": ["family-a"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            emitted_path = root / "emitted-receipt.json"
            args = SimpleNamespace(project_root=root, receipt=emitted_path,
                                   audit_exec_seat=None)
            captured = io.BytesIO()
            with mock.patch.object(sys, "stdout", mock.Mock(buffer=captured)), \
                    mock.patch.object(dispatch_command, "_validate_execution_claim_args"), \
                    mock.patch.object(dispatch_command, "_dispatch",
                                      return_value=(copy.deepcopy(core_overflow), 0)):
                code = dispatch_command.execute_dispatch_subcommand(args)
            self.assertEqual(code, 2)
            emitted = json.loads(captured.getvalue())
            self.assertEqual(emitted, json.loads(emitted_path.read_text(encoding="utf-8")))
            self.assertEqual(emitted["status"], "failed")
            self.assertEqual(emitted["scheduling_evidence_error"],
                             "scheduling_evidence_core_exceeds_budget")
            self.assertEqual(emitted["dispatch_id"], core_overflow["dispatch_id"])
            self.assertEqual(emitted["execution"], core_overflow["execution"])
            self.assertNotIn("diagnostics_offload_error", emitted)

    def test_cross_worktree_publish_locks_target_root(self):
        """跨工作树发布必须锁定实际目标所属根，且多根按确定性顺序加锁。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wt_root, main_root = base / "wt", base / "main"
            wt_root.mkdir()
            main_root.mkdir()
            target = main_root / "coordination" / "requests" / "req-x" / "receipt.json"
            target.parent.mkdir(parents=True)
            observed = []
            original_lock = compressor.request_archive_compression_lock

            @contextlib.contextmanager
            def tracking_lock(lock_root):
                with original_lock(lock_root):
                    observed.append(Path(lock_root).resolve())
                    yield

            with mock.patch.object(compressor, "request_archive_compression_lock",
                                   side_effect=tracking_lock):
                with original_lock(main_root):
                    done = threading.Event()
                    worker = threading.Thread(
                        target=lambda: dispatch_command._publish_with_archive_lock(
                            wt_root, (target,), lambda: done.set()),
                        daemon=True)
                    worker.start()
                    self.assertFalse(done.wait(0.2))
                    self.assertEqual(observed, [])
                self.assertTrue(done.wait(3.0))
                worker.join(3.0)
                self.assertEqual(observed, [main_root.resolve()])

            observed.clear()
            target_wt = wt_root / "coordination" / "requests" / "req-y" / "receipt.json"
            target_wt.parent.mkdir(parents=True)
            roots = dispatch_command._archive_lock_roots(
                (target, target_wt), root=wt_root)
            self.assertEqual(roots, sorted([main_root.resolve().as_posix(),
                                            wt_root.resolve().as_posix()]))
            with mock.patch.object(compressor, "request_archive_compression_lock",
                                   side_effect=tracking_lock):
                with dispatch_command._archive_lock_for_requests(
                        (target, target_wt), root=wt_root):
                    pass
            self.assertEqual(observed, [Path(rel) for rel in roots])

    def test_deprecation_map_single_source_of_truth(self):
        self.assertIs(verification.DEPRECATED_API_MAP,
                      api_deprecation_registry.DEPRECATED_API_MAP)
        self.assertEqual(dict(verification.DEPRECATED_API_MAP),
                         api_response_envelope.DEPRECATED_API_MAP)
        headers = api_deprecation_registry.deprecation_headers_for(
            "/api/v1/control-center/analytics")
        self.assertEqual(headers["X-Synodx-Deprecated"], "/api/v1/analytics")


if __name__ == "__main__":
    unittest.main()
