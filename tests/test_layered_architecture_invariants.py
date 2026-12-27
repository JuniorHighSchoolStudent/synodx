"""Authoritative 6-layer physical package and anti-bloat invariant tests."""
from __future__ import annotations

import importlib
import unittest
from pathlib import Path

from synodx import PACKAGE_ROOT, REPO_ROOT
from synodx.interfaces.governance import (
    arch_layer_catalog as catalog,
    code_size_and_bloat_gate as bloat,
)
from synodx.interfaces.governance.legacy_upward_edges import LEGACY_UPWARD_EDGES
from synodx.interfaces.governance.verification import run_repository_doc_audit


class LayeredArchitectureInvariantTests(unittest.TestCase):
    def test_root_package_contains_only_minimal_entrypoints(self) -> None:
        top_py = sorted(p.name for p in PACKAGE_ROOT.glob("*.py"))
        self.assertEqual(top_py, ["__init__.py", "__main__.py"])

    def test_all_six_physical_layer_packages_exist_and_expose_metadata(self) -> None:
        for pkg_name, rank in catalog.PHYSICAL_LAYER_PACKAGES.items():
            pkg_dir = PACKAGE_ROOT / pkg_name
            self.assertTrue(pkg_dir.is_dir(), pkg_name)
            mod = importlib.import_module(f"synodx.{pkg_name}")
            self.assertEqual(mod.LAYER_RANK, rank)
            self.assertEqual(mod.LAYER_ID, catalog.ARCHITECTURE_LAYERS[rank - 1]["layer_id"])

    def test_architecture_catalog_zero_unmapped_zero_violations(self) -> None:
        report = catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(report["aligned"], report)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        self.assertEqual(
            sum(layer["module_count"] for layer in report["layers"]),
            report["total_modules"],
        )

    def test_legacy_upward_edges_ratchet_contains_no_missing_files(self) -> None:
        for src, dst in LEGACY_UPWARD_EDGES:
            self.assertTrue((REPO_ROOT / src).is_file(), f"stale ratchet src: {src}")
            self.assertTrue((REPO_ROOT / dst).is_file(), f"stale ratchet dst: {dst}")

    def test_code_size_and_bloat_gate_passes_cleanly(self) -> None:
        report = bloat.audit_python_size_and_bloat(REPO_ROOT)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["function_violations"], [])
        self.assertEqual(report["legacy_growth_violations"], [])
        self.assertEqual(report["file_hard_violations"], [])

    def test_repository_doc_audit_aligned(self) -> None:
        audit = run_repository_doc_audit(REPO_ROOT)
        self.assertTrue(audit["aligned"], audit)


if __name__ == "__main__":
    unittest.main()
