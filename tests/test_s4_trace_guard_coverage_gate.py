"""S4 tests: Three-layer Architecture-Update Synchronization Gate (Layers A, B, C) & Lookback bridge."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli.cli_trace_guard import project_viewer_surface
from synodx.interfaces.governance.trace_guard_coverage_gate import (
    audit_layer_a_io_and_thread_pools,
    audit_layer_b_capability_matrix,
    audit_trace_guard_coverage,
)
from synodx.interfaces.governance.trace_invariant_self_proofs import run_layer_c_dynamic_invariant_proofs
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.policy.lifecycle.lookback_contract_policy import LOOKBACK_PLUGIN_ID
from synodx.telemetry.bootstrap.lookback_trace_drills import run_lookback_golden_trace_guard


class TestS4TraceGuardCoverageGate(unittest.TestCase):
    def test_gate_is_not_in_core_gate_files(self) -> None:
        self.assertNotIn("synodx/interfaces/governance/trace_guard_coverage_gate.py", CORE_GATE_FILES)
        self.assertNotIn("synodx/interfaces/governance/trace_invariant_self_proofs.py", CORE_GATE_FILES)

    def test_repo_passes_all_three_layers_a_b_c(self) -> None:
        root = Path(".").resolve()
        rep = audit_trace_guard_coverage(root)
        self.assertTrue(rep["ok"], msg=rep)
        self.assertTrue(rep["layer_a_io_and_pools"]["ok"])
        self.assertTrue(rep["layer_b_capability_matrix"]["ok"])
        self.assertEqual(rep["layer_b_capability_matrix"]["covered_goldens"], 12)
        self.assertEqual(rep["layer_b_capability_matrix"]["covered_invariants"], 22)
        self.assertTrue(rep["layer_c_dynamic_proofs"]["ok"])
        self.assertEqual(rep["layer_c_dynamic_proofs"]["checked_invariants"], 22)

    def test_layer_a_catches_bare_thread_pool_and_unregistered_popen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "synodx" / "orchestration"
            pkg.mkdir(parents=True)
            (pkg / "rogue_worker.py").write_text(
                "import subprocess\nfrom concurrent.futures import ThreadPoolExecutor\n"
                "def f():\n    ThreadPoolExecutor(max_workers=2)\n    subprocess.Popen(['echo', 'hi'])\n",
                encoding="utf-8",
            )
            res = audit_layer_a_io_and_thread_pools(root)
            self.assertFalse(res["ok"])
            codes = {v["code"] for v in res["violations"]}
            self.assertIn("unpropagated_thread_pool_executor", codes)
            self.assertIn("unregistered_external_io_exit", codes)

    def test_layer_b_catches_missing_golden_bundle_and_has_zero_refactor_friction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dst = root / "synodx" / "runtime" / "data" / "golden_traces"
            dst.mkdir(parents=True)
            shutil.copy(
                Path("synodx/runtime/data/golden_traces/trace-guard-matrix.json"),
                dst / "trace-guard-matrix.json",
            )
            # Missing packaged golden bundles in synodx/runtime/data/golden_traces/ fails closed!
            res = audit_layer_b_capability_matrix(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any(v["code"] == "missing_packaged_golden_bundle" for v in res["violations"]))

    def test_layer_c_self_proofs_and_lookback_golden_guard(self) -> None:
        lc = run_layer_c_dynamic_invariant_proofs()
        self.assertTrue(lc["ok"])
        self.assertEqual(lc["checked_invariants"], 22)

        guard, findings = run_lookback_golden_trace_guard(
            replay_mode="no_subprocess_isolated_fs",
            viewer_projector_fn=project_viewer_surface,
        )
        self.assertTrue(guard["ok"])
        self.assertEqual(guard["passed"], 12)
        self.assertEqual(findings, [])

        # Disabled soft plugin cleanly skips with 0 findings
        dis, dis_findings = run_lookback_golden_trace_guard(
            effective_config={"plugin_configs": {LOOKBACK_PLUGIN_ID: {"enabled": False}}},
        )
        self.assertEqual(dis["trace_guard_state"], "disabled")
        self.assertEqual(dis_findings, [])


if __name__ == "__main__":
    unittest.main()
