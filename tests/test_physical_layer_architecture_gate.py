"""Phase 3 物理六层架构、重复身份与递归规模门禁合同测试。"""

import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.governance import arch_layer_catalog as catalog
from synodx.interfaces.governance import code_size_and_bloat_gate as bloat
from synodx.interfaces.api.api_response_envelope import DEPRECATED_API_MAP as ENVELOPE_MAP
from synodx.policy.lifecycle.api_deprecation_registry import DEPRECATED_API_MAP, deprecation_headers_for

ROOT = Path(__file__).resolve().parent.parent
SUBPACKAGES = {
    "runtime": 1, "policy": 2, "storage": 3,
    "orchestration": 4, "telemetry": 5, "interfaces": 6,
}


def _write_in(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_root(tmp: str | Path) -> Path:
    root = Path(tmp)
    (root / "synodx").mkdir(parents=True, exist_ok=True)
    return root


def _find_violation(result: dict, code: str, **extra):
    return next((item for item in result["dependency_violations"]
                 if item["code"] == code
                 and all(item.get(key) == value for key, value in extra.items())), None)


def _python_with_function(func_lines: int, name: str = "big") -> str:
    body = ["    pass"] * (func_lines - 2)
    return "\n".join([f"def {name}():", *body, "    return None"]) + "\n"


class RuntimeSubpackageImportTests(unittest.TestCase):
    def test_new_process_imports_runtime_and_checks(self):
        code = (
            "import json\n"
            "import synodx.runtime.execution.runtime as rt\n"
            "import synodx.interfaces.governance.checks as checks\n"
            "print(json.dumps({'runtime': rt.__file__, 'checks': checks.__file__, "
            "'symbols': all(hasattr(rt, n) for n in "
            "('run_bounded', 'invoke', '_build_env'))}))\n"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(ROOT),
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["symbols"])
        self.assertEqual(Path(data["runtime"]).resolve(),
                         (ROOT / "synodx" / "runtime" / "execution" / "runtime.py").resolve())
        self.assertEqual(Path(data["checks"]).resolve(),
                         (ROOT / "synodx" / "interfaces" / "governance" / "checks.py").resolve())


class LayerSubpackageCatalogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="layer-catalog-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _make_root(self._tmp.name)

    def test_real_repository_physical_layers_and_dual_counts(self):
        self.assertEqual(catalog.PHYSICAL_LAYER_PACKAGES,
                         {"runtime": 1, "policy": 2, "storage": 3,
                          "orchestration": 4, "telemetry": 5, "interfaces": 6})
        self.assertTrue((ROOT / "synodx" / "runtime").is_dir())
        top_level = len(list((ROOT / "synodx").glob("*.py")))
        self.assertEqual(top_level, 2)
        result = catalog.audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        subpackage_modules = [
            path for path in (ROOT / "synodx").rglob("*.py")
            if path.parent != ROOT / "synodx"
            and "__pycache__" not in path.parts
            and "dashboard_static" not in path.parts
        ]
        self.assertEqual(result["total_modules"],
                         top_level + len(subpackage_modules))
        self.assertEqual(sum(layer["module_count"] for layer in result["layers"]),
                         result["total_modules"])
        for subpkg, rank in SUBPACKAGES.items():
            module = importlib.import_module(f"synodx.{subpkg}")
            self.assertEqual((module.LAYER_RANK, module.LAYER_ID),
                             (rank, catalog.ARCHITECTURE_LAYERS[rank - 1]["layer_id"]))
            self.assertIn(f"synodx/{subpkg}/__init__.py",
                          result["layers"][rank - 1]["modules"])

    def test_duplicate_module_identity_flat_and_subpackage(self):
        _write_in(self.root, "synodx/store.py")
        _write_in(self.root, "synodx/store/__init__.py")
        _write_in(self.root, "synodx/policy/foo.py")
        _write_in(self.root, "synodx/policy/foo/__init__.py")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "code": "duplicate_module_identity", "module": "synodx.store",
            "paths": ["synodx/store.py", "synodx/store/__init__.py"],
        }, result["dependency_violations"])
        self.assertIn({
            "code": "duplicate_module_identity", "module": "synodx.policy.foo",
            "paths": ["synodx/policy/foo.py", "synodx/policy/foo/__init__.py"],
        }, result["dependency_violations"])

    def test_upward_layer_import_subpackage_to_higher_subpackage(self):
        _write_in(self.root, "synodx/policy/a.py",
                  "from synodx.telemetry import metrics\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/policy/a.py",
            "imported": "synodx/telemetry/__init__.py",
            "code": "upward_layer_import", "importer_rank": 2, "imported_rank": 5,
        }, result["dependency_violations"])

    def test_upward_layer_import_subpackage_to_higher_flat(self):
        _write_in(self.root, "synodx/policy/a.py",
                  "import synodx.interfaces.governance.verification\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/policy/a.py",
            "imported": "synodx/interfaces/governance/verification.py",
            "code": "upward_layer_import", "importer_rank": 2, "imported_rank": 6,
        }, result["dependency_violations"])
        self.assertIsNone(_find_violation(result, "core_imports_outer_interface"))

    def test_upward_layer_import_flat_to_higher_subpackage(self):
        _write_in(self.root, "synodx/store.py",
                  "from synodx.orchestration import runner\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/store.py",
            "imported": "synodx/orchestration/__init__.py",
            "code": "upward_layer_import", "importer_rank": 3, "imported_rank": 4,
        }, result["dependency_violations"])

    def test_upward_layer_import_relative_import(self):
        _write_in(self.root, "synodx/policy/a.py",
                  "from ..telemetry import metrics\nfrom .. import storage\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        upward = [item for item in result["dependency_violations"]
                  if item["code"] == "upward_layer_import"]
        self.assertEqual({(item["imported"], item["imported_rank"]) for item in upward},
                         {("synodx/telemetry/__init__.py", 5),
                          ("synodx/storage/__init__.py", 3)})

    def test_relative_import_paths_from_physical_subpackage_is_allowed(self):
        _write_in(self.root, "synodx/__init__.py")
        _write_in(self.root, "synodx/paths.py")
        _write_in(self.root, "synodx/storage/facts.py", "from .. import paths\n")
        _write_in(self.root, "synodx/telemetry/offload.py",
                  "from .. import paths\nimport synodx\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["dependency_violations"], [])
        self.assertIsNone(_find_violation(result, "upward_layer_import"))

    def test_relative_import_outer_interface_from_physical_subpackage_blocked(self):
        _write_in(self.root, "synodx/storage/facts.py",
                  "from .. import dashboard_server\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/storage/facts.py",
            "imported": "synodx/dashboard_server.py",
            "code": "core_imports_outer_interface",
        }, result["dependency_violations"])
        self.assertIn({
            "importer": "synodx/storage/facts.py",
            "imported": "synodx/dashboard_server.py",
            "code": "upward_layer_import", "importer_rank": 3, "imported_rank": 6,
        }, result["dependency_violations"])
        self.assertIsNone(_find_violation(
            result, "upward_layer_import", imported="synodx/__init__.py"))

    def test_relative_import_higher_subpackage_from_physical_subpackage_blocked(self):
        _write_in(self.root, "synodx/storage/facts.py",
                  "from ..telemetry import metrics\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/storage/facts.py",
            "imported": "synodx/telemetry/__init__.py",
            "code": "upward_layer_import", "importer_rank": 3, "imported_rank": 5,
        }, result["dependency_violations"])

    def test_local_and_conditional_imports_are_detected(self):
        source = (
            "def helper():\n"
            "    if True:\n"
            "        from synodx.telemetry import metrics\n"
            "    import synodx.storage as st\n"
            "    return st, metrics\n"
        )
        _write_in(self.root, "synodx/policy/a.py", source)
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        upward = [item for item in result["dependency_violations"]
                  if item["code"] == "upward_layer_import"]
        self.assertEqual({item["imported"] for item in upward},
                         {"synodx/telemetry/__init__.py",
                          "synodx/storage/__init__.py"})

    def test_core_imports_outer_interface_from_subpackage(self):
        _write_in(self.root, "synodx/policy/a.py", "import synodx.interfaces.cli.cli\n")
        _write_in(self.root, "synodx/interfaces/b.py", "import synodx.interfaces.cli.cli\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertIn({
            "importer": "synodx/policy/a.py",
            "imported": "synodx/interfaces/cli/cli.py",
            "code": "core_imports_outer_interface",
        }, result["dependency_violations"])
        self.assertIsNone(_find_violation(
            result, "upward_layer_import", importer="synodx/interfaces/b.py"))

    def test_flat_l6_internal_governance_module_cannot_import_outer_interface(self):
        """平铺 L6 内部治理模块与外层接口同层，仍须检出 core_imports_outer_interface。"""
        _write_in(self.root, "synodx/verification.py", "from . import dashboard_server\n")
        _write_in(self.root, "synodx/checks.py", "from . import dashboard_server\n")
        _write_in(self.root, "synodx/telemetry/offload.py", "from .. import paths\n")
        _write_in(self.root, "synodx/paths.py")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        for importer in ("synodx/verification.py", "synodx/checks.py"):
            self.assertIn({
                "importer": importer,
                "imported": "synodx/dashboard_server.py",
                "code": "core_imports_outer_interface",
            }, result["dependency_violations"])
        self.assertIsNone(_find_violation(
            result, "upward_layer_import", imported="synodx/dashboard_server.py"))
        self.assertIsNone(_find_violation(
            result, "core_imports_outer_interface", imported="synodx/paths.py"))
        self.assertIsNone(_find_violation(
            result, "upward_layer_import", imported="synodx/paths.py"))

    def test_unknown_subpackage_and_skipped_directories(self):
        _write_in(self.root, "synodx/mystery/foo.py")
        _write_in(self.root, "synodx/dashboard_static/ignored.py")
        _write_in(self.root, "synodx/__pycache__/ignored.py")
        _write_in(self.root, "synodx/.hidden/ignored.py")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertFalse(result["aligned"])
        self.assertEqual(result["unmapped_modules"], ["synodx/mystery/foo.py"])
        self.assertEqual(result["total_modules"], 1)

    def test_same_name_modules_across_subpackages_and_downward_imports(self):
        _write_in(self.root, "synodx/policy/common.py")
        _write_in(self.root, "synodx/storage/common.py",
                  "from synodx.policy.common import VALUE\n")
        result = catalog.audit_architecture_catalog_and_imports(self.root)
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["dependency_violations"], [])
        self.assertEqual(result["total_modules"], 2)

    def test_empty_package_keeps_original_structure(self):
        expected = {
            "aligned": False, "total_modules": 0, "unmapped_modules": [],
            "dependency_violations": [{"code": "missing_package_dir"}], "layers": [],
        }
        self.assertEqual(catalog.audit_architecture_catalog_and_imports(self.root), expected)
        self.assertEqual(catalog.audit_architecture_catalog_and_imports(self.root), expected)


class RecursiveSizeAndBloatGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="recursive-bloat-")
        self.addCleanup(self._tmp.cleanup)
        self.root = _make_root(self._tmp.name)

    def test_recursive_scan_catches_subpackage_size_and_function(self):
        _write_in(self.root, "synodx/policy/huge.py", "# pad\n" * 405)
        _write_in(self.root, "synodx/storage/longfunc.py",
                  _python_with_function(105))
        _write_in(self.root, "synodx/dashboard_static/ignored.py", "# pad\n" * 900)
        report = bloat.audit_python_size_and_bloat(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["checked_files"], 2)
        self.assertEqual([item["code"] for item in report["file_hard_violations"]],
                         ["subpackage_file_exceeds_limit"])
        self.assertEqual(report["file_hard_violations"][0]["limit"], 400)
        self.assertEqual([item["code"] for item in report["function_violations"]],
                         ["function_exceeds_limit"])

    def test_subpackage_same_name_cannot_inherit_legacy_exemption(self):
        _write_in(self.root, "synodx/dispatch_command.py", "# pad\n" * 500)
        _write_in(self.root, "synodx/storage/dispatch_command.py",
                  _python_with_function(105, "sub_fn") + "# pad\n" * 400)
        report = bloat.audit_python_size_and_bloat(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["function_violations"], [{
            "path": "synodx/storage/dispatch_command.py",
            "function": "sub_fn", "lines": 105, "limit": 100,
            "code": "function_exceeds_limit",
        }])
        self.assertEqual([item["code"] for item in report["file_hard_violations"]],
                         ["subpackage_file_exceeds_limit"])
        self.assertEqual(report["file_hard_violations"][0]["path"],
                         "synodx/storage/dispatch_command.py")

    def test_legacy_cap_matches_only_normalized_posix_rel_path(self):
        _write_in(self.root, "synodx/dispatch_command.py", "# pad\n" * 510)
        _write_in(self.root, "synodx/storage/dispatch_command.py", "# pad\n" * 510)
        report = bloat.audit_python_size_and_bloat(
            self.root, legacy_line_caps={"dispatch_command.py": 500})
        self.assertEqual([item["code"] for item in report["legacy_growth_violations"]],
                         ["legacy_god_file_grew"])
        self.assertEqual(report["legacy_growth_violations"][0]["path"],
                         "synodx/dispatch_command.py")
        self.assertEqual([item["code"] for item in report["file_hard_violations"]],
                         ["subpackage_file_exceeds_limit"])


class DeprecationRegistryTests(unittest.TestCase):
    def test_deprecated_api_map_matches_envelope_and_headers(self):
        self.assertEqual(dict(DEPRECATED_API_MAP), ENVELOPE_MAP)
        self.assertEqual(DEPRECATED_API_MAP,
                         {"/api/v1/control-center/analytics": "/api/v1/analytics"})
        self.assertEqual(
            deprecation_headers_for("/api/v1/control-center/analytics"),
            {"Deprecation": "true", "X-Synodx-Deprecated": "/api/v1/analytics"})
        self.assertEqual(deprecation_headers_for("/api/v1/analytics"), {})
        with self.assertRaises(TypeError):
            DEPRECATED_API_MAP["/api/v1/new"] = "/api/v1/other"


if __name__ == "__main__":
    unittest.main()
