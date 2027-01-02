"""S3 tests: 12 Golden Trace Matrix (no_subprocess + hermetic_local_git) & CLI analytics trace modes."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from synodx.interfaces.cli.cli import main as cli_main
from synodx.interfaces.cli.cli_trace_guard import project_viewer_surface
from synodx.orchestration.pipeline.trace_e2e_dry_run_harness import GOLDEN_IDS, HERMETIC_GIT_GOLDENS
from synodx.storage.ledgers.store_replay_bundles import load_replay_bundle
from synodx.telemetry.trace.trace_e2e_coordinator import (
    builtin_golden_traces_dir,
    load_builtin_golden_bundles,
    run_and_audit_golden,
    run_golden_matrix,
)
from synodx.telemetry.trace.trace_invariant_auditor import audit_trace


class TestS3GoldenTraceMatrix(unittest.TestCase):
    def test_all_12_goldens_pass_no_subprocess_isolated_fs(self) -> None:
        matrix = run_golden_matrix(mode="no_subprocess_isolated_fs", viewer_projector_fn=project_viewer_surface)
        self.assertEqual(matrix["total"], 12)
        self.assertTrue(matrix["ok"], msg=json.dumps(matrix["reports"], indent=2))
        self.assertEqual(matrix["passed"], 12)
        self.assertEqual(matrix["failed"], 0)

    def test_six_goldens_pass_hermetic_local_git(self) -> None:
        matrix = run_golden_matrix(
            golden_ids=sorted(HERMETIC_GIT_GOLDENS),
            mode="hermetic_local_git",
            viewer_projector_fn=project_viewer_surface,
        )
        self.assertEqual(matrix["total"], 6)
        self.assertTrue(matrix["ok"], msg=json.dumps(matrix["reports"], indent=2))

    def test_missing_l6_viewer_callback_returns_blocked_indeterminate(self) -> None:
        rep = run_and_audit_golden("G-01", mode="no_subprocess_isolated_fs", viewer_projector_fn=None)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["overall_status"], "blocked_indeterminate")
        self.assertIn("INV-17", rep["audit"]["indeterminate_invariants"])

    def test_packaged_12_builtin_golden_bundles_load_and_audit_clean(self) -> None:
        folder = builtin_golden_traces_dir()
        bundles = load_builtin_golden_bundles()
        self.assertEqual(len(bundles), 12)
        for gid in GOLDEN_IDS:
            loaded = load_replay_bundle(folder / f"{gid}.json")
            rep = audit_trace(loaded)
            self.assertTrue(rep["ok"], msg=f"{gid} failed: {rep}")

    def test_cli_analytics_trace_audit_diff_fleet_and_mutual_exclusion(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_conflict = cli_main(["analytics", "--trace-audit", "--trace-diff", "--json"])
        self.assertEqual(rc_conflict, 2)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc_audit = cli_main(["analytics", "--trace-audit", "--golden-id", "G-01", "--json"])
        self.assertEqual(rc_audit, 0)
        self.assertTrue(json.loads(buf2.getvalue())["ok"])

        folder = builtin_golden_traces_dir()
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc_diff = cli_main([
                "analytics", "--trace-diff",
                "--baseline", str(folder / "G-01.json"),
                "--candidate", str(folder / "G-01.json"),
                "--json",
            ])
        self.assertEqual(rc_diff, 0)
        self.assertTrue(json.loads(buf3.getvalue())["equivalent"])

        buf4 = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            with redirect_stdout(buf4):
                rc_fleet = cli_main(["analytics", "--project-root", td, "--trace-fleet", "--json"])
        self.assertEqual(rc_fleet, 0)
        self.assertEqual(json.loads(buf4.getvalue())["run_count"], 12)


if __name__ == "__main__":
    unittest.main()
