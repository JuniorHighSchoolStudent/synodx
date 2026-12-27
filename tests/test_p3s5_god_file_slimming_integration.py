"""WP-P3S5-INTEGRATION: Phase 3 Slice 5 共享棘轮、精确文档绑定与端到端集成回归（AC-1..AC-5）。"""

from __future__ import annotations

import ast
import builtins
import json
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path

from synodx import (
    arch_layer_catalog,
    code_size_and_bloat_gate as bloat,
    doc_truth_auditor,
    verification,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
GOD_FILES = (
    "cost_quota_policy.py",
    "session_rotation_coordinator.py",
    "store_bootstrap_lessons.py",
    "dispatch_wave.py",
)
NEW_MODULES = {
    "2_scheduler_quorum_and_config": tuple(
        f"synodx/policy/{name}.py" for name in (
            "cost_quota_primitives", "cost_public_prior", "cost_pricing_catalog",
            "cost_usage_estimator", "cost_record_summary",
        )),
    "3_store_fencing_and_wal": tuple(
        f"synodx/storage/{name}.py" for name in (
            "bootstrap_holdout_bindings", "bootstrap_l2_trials",
            "bootstrap_ledger_io", "bootstrap_lesson_records",
        )),
    "4_pipeline_dag_and_execution": tuple(
        f"synodx/orchestration/{name}.py" for name in (
            "session_rotation_validation", "session_rotation_turn_helpers",
        )),
    "6_doc_governance_and_interfaces": tuple(
        f"synodx/interfaces/{name}.py" for name in (
            "dispatch_wave_validation", "dispatch_wave_policy",
            "dispatch_wave_worker",
        )),
}
ALL_NEW_MODULES = tuple(rel for rels in NEW_MODULES.values() for rel in rels)
SOURCE_GOD_BY_MODULE = {
    **{rel: "cost_quota_policy.py"
       for rel in NEW_MODULES["2_scheduler_quorum_and_config"]},
    **{rel: "store_bootstrap_lessons.py"
       for rel in NEW_MODULES["3_store_fencing_and_wal"]},
    **{rel: "session_rotation_coordinator.py"
       for rel in NEW_MODULES["4_pipeline_dag_and_execution"]},
    **{rel: "dispatch_wave.py"
       for rel in NEW_MODULES["6_doc_governance_and_interfaces"]},
}
SOURCE_CAPS = {
    "cost_quota_policy.py": 101,
    "session_rotation_coordinator.py": 629,
    "store_bootstrap_lessons.py": 116,
    "dispatch_wave.py": 53,
}
SLICE5_BASELINE_LINES = 1112 + 984 + 908 + 842
TEST_FILES = ("tests/test_p3s5_god_file_slimming_integration.py",)


def _physical_lines(rel: str, root: Path = REPO_ROOT) -> int:
    return len((root / rel).read_text(encoding="utf-8").splitlines())


def _fqn(rel: str) -> str:
    return Path(rel).with_suffix("").as_posix().replace("/", ".")


def _function_spans(rel: str) -> list[tuple[str, int]]:
    tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source: str, rel: str) -> set[str]:
    """解析绝对与相对导入并归一化为 synodx.* 完整限定名。"""
    package_parts = Path(rel).with_suffix("").parts[:-1]
    targets: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_name = tuple(p for p in (node.module or "").split(".") if p)
            if node.level:
                base = package_parts[:len(package_parts) - (node.level - 1)]
                module_parts = base + module_name
            else:
                module_parts = module_name
            if module_parts and all(module_parts):
                targets.add(".".join(module_parts))
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(".".join(module_parts + (alias.name,)))
    return targets


def _god_hits(targets: set[str], god_names: tuple[str, ...]) -> set[str]:
    hits: set[str] = set()
    for name in god_names:
        prefix = f"synodx.{name.removesuffix('.py')}"
        for target in targets:
            if target == prefix or target.startswith(prefix + "."):
                hits.add(name)
    return hits


def _graph_is_acyclic(edges: dict[str, list[str]]) -> bool:
    """对任意内存依赖图做三色 DFS 判环；存在环返回 False。"""
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return False
        if state.get(node) == 2:
            return True
        state[node] = 1
        if not all(visit(target) for target in edges.get(node, ())):
            return False
        state[node] = 2
        return True

    return all(visit(node) for node in edges)


def _same_layer_acyclic(subpackage: str, root: Path = REPO_ROOT) -> bool:
    """同层子包 AST 依赖图判环；目录缺失时由调用方显式校验，绝不静默视为无环。"""
    directory = root / "synodx" / subpackage
    if not directory.is_dir():
        raise FileNotFoundError(f"subpackage directory missing: {directory}")
    rels = tuple(sorted(
        path.relative_to(root).as_posix()
        for path in directory.glob("*.py")
        if path.name != "__init__.py"
    ))
    fqn_to_rel = {_fqn(rel): rel for rel in rels}
    edges = {
        rel: [fqn_to_rel[t] for t in sorted(_import_targets(
            (root / rel).read_text(encoding="utf-8"), rel)) if t in fqn_to_rel]
        for rel in rels
    }
    return _graph_is_acyclic(edges)


def _undefined_globals(rel: str) -> set[str]:
    """symtable 检查模块内函数引用的非局部名均在顶层定义/导入或 builtins。"""
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    top = symtable.symtable(source, rel, "exec")
    defined = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__annotations__", "__path__",
    }
    for symbol in top.get_symbols():
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
            defined.add(symbol.get_name())
    undefined: set[str] = set()

    def visit(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            if (symbol.is_referenced() and symbol.is_global()
                    and not (symbol.is_assigned() or symbol.is_imported()
                             or symbol.is_parameter() or symbol.is_local())
                    and symbol.get_name() not in defined):
                undefined.add(symbol.get_name())
        for child in table.get_children():
            visit(child)

    visit(top)
    return undefined


def _import_probe(order: str) -> subprocess.CompletedProcess:
    """独立解释器中按两种顺序验证双向导入与共享单态对象身份同一性。"""
    subpackages = [_fqn(rel) for rel in ALL_NEW_MODULES]
    sources = [f"synodx.{name[:-3]}" for name in GOD_FILES]
    staged, rest = ((subpackages, sources) if order == "subpkg_first"
                    else (sources, subpackages))
    imports = "\n".join(f"import {name}" for name in staged + rest)
    script = f"""
{imports}
from synodx import cost_quota_policy as cqp
from synodx.policy import cost_quota_primitives as cqp_primitives
from synodx import session_rotation_coordinator as src
from synodx.orchestration import session_rotation_validation as srv
from synodx import store_bootstrap_lessons as sbl
from synodx.storage import bootstrap_ledger_io as bli
from synodx import dispatch_wave as dw
from synodx.interfaces import dispatch_wave_validation as dwv
from synodx import dispatch_seats
for _a, _b in (
    (cqp._tier_ssot, cqp_primitives._tier_ssot),
    (cqp.CostQuotaPolicyError, cqp_primitives.CostQuotaPolicyError),
    (src.SessionRotationError, srv.SessionRotationError),
    (sbl._WRITE_GUARD, bli._WRITE_GUARD),
    (sbl.BootstrapLedgerCorruptError, bli.BootstrapLedgerCorruptError),
    (sbl.BootstrapLedgerLockError, bli.BootstrapLedgerLockError),
    (dw.WaveConfigDrift, dwv.WaveConfigDrift),
    (dw._ACTIVE_CLAIM_CTX, dispatch_seats._ACTIVE_CLAIM_CTX),
    (dw.apply_occupancy, dispatch_seats.apply_occupancy),
):
    assert _a is _b
print('OK')
"""
    return subprocess.run([sys.executable, "-B", "-c", script],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)


class P3S5GodFileSlimmingIntegrationTests(unittest.TestCase):
    def test_ac1_physical_six_layers_and_fourteen_module_ownership(self):
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layers = {layer["layer_id"]: layer["modules"] for layer in report["layers"]}
        self.assertEqual(len(layers), 6)
        for layer_id, rels in NEW_MODULES.items():
            for rel in rels:
                self.assertIn(rel, layers[layer_id])
        self.assertEqual(len(ALL_NEW_MODULES), 14)

    def test_ac1_scale_ast_reverse_import_and_authoritative_subpackages_dag(self):
        for rel in ALL_NEW_MODULES:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertLessEqual(_physical_lines(rel), 380, rel)
            for name, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{name}")
            targets = _import_targets(source, rel)
            own_god = SOURCE_GOD_BY_MODULE[rel]
            self.assertEqual(_god_hits(targets, GOD_FILES) & {own_god}, set(), rel)
            self.assertEqual(_god_hits(targets, GOD_FILES), set(), rel)
            self.assertEqual(_undefined_globals(rel), set(), rel)
        for name in GOD_FILES:
            rel = f"synodx/{name}"
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")
            self.assertEqual(_undefined_globals(rel), set(), rel)
        for rel in TEST_FILES:
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")
        probe = _import_targets("from .. import cost_quota_policy\n",
                                "synodx/policy/fake.py")
        self.assertEqual(_god_hits(probe, GOD_FILES), {"cost_quota_policy.py"})
        real_packages: list[str] = []
        for package in arch_layer_catalog.PHYSICAL_LAYER_PACKAGES:
            directory = REPO_ROOT / "synodx" / package
            if package == "runtime":
                self.assertFalse(directory.is_dir(), "顶层 runtime.py 保留，不建 runtime 包")
                continue
            real_packages.append(package)
            self.assertTrue(directory.is_dir(), package)
            self.assertTrue(_same_layer_acyclic(package), package)
        self.assertEqual(len(real_packages), 5)
        for rel in ALL_NEW_MODULES:
            self.assertIn(Path(rel).parts[1], real_packages, rel)

    def test_ac1_same_layer_cycle_detector_rejects_bidirectional_cycle(self):
        """判环反例：合成同层双向环必须返回 False，缺失目录不得静默放行。"""
        self.assertFalse(_graph_is_acyclic({"a": ["b"], "b": ["a"]}))
        self.assertTrue(_graph_is_acyclic({"a": ["b"], "b": []}))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "synodx" / "policy"
            pkg.mkdir(parents=True)
            (pkg / "a.py").write_text("from . import b\n", encoding="utf-8")
            (pkg / "b.py").write_text("from . import a\n", encoding="utf-8")
            self.assertFalse(_same_layer_acyclic("policy", root=root))
            with self.assertRaises(FileNotFoundError):
                _same_layer_acyclic("nonexistent", root=root)

    def test_ac1_cost_quota_policy_zero_static_synodx_imports(self):
        rel = "synodx/cost_quota_policy.py"
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, node.lineno)
                module_name = node.module or ""
                self.assertFalse(module_name.startswith("synodx"), node.lineno)
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                self.assertFalse(name.startswith("synodx"), (node.lineno, name))
                self.assertFalse(name.startswith("."), (node.lineno, name))
        targets = _import_targets(source, rel)
        self.assertEqual({t for t in targets if t.startswith("synodx")}, set())
        self.assertEqual(_god_hits(targets, GOD_FILES), set())
        for module in ("cost_quota_primitives", "cost_public_prior",
                       "cost_pricing_catalog", "cost_usage_estimator",
                       "cost_record_summary"):
            self.assertIn(f".policy.{module}", source)
        self.assertIn("import_module", source)

    def test_ac1_bidirectional_subprocess_imports_and_identity(self):
        for order in ("subpkg_first", "source_first"):
            with self.subTest(order=order):
                result = _import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")

    def test_ac2_all_four_exit_800l_and_four_ratchet_plus_one_counterexamples(self):
        total = 0
        for name, cap in SOURCE_CAPS.items():
            lines = _physical_lines(f"synodx/{name}")
            self.assertLessEqual(lines, cap, name)
            self.assertLessEqual(lines, 800, name)
            self.assertEqual(bloat.LEGACY_LINE_CAPS[name], lines)
            total += lines
        self.assertGreaterEqual(SLICE5_BASELINE_LINES - total, 2496)
        self.assertLessEqual(
            sum(1 for cap in bloat.LEGACY_LINE_CAPS.values() if cap > 800), 32)
        for name in GOD_FILES:
            with self.subTest(file=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "synodx" / name
                target.parent.mkdir()
                target.write_text(
                    (REPO_ROOT / "synodx" / name).read_text(encoding="utf-8")
                    + "# +1L ratchet probe\n", encoding="utf-8")
                report = bloat.audit_python_size_and_bloat(root)
                self.assertIs(report["ok"], False)
                hits = [item for item in report["legacy_growth_violations"]
                        if item["path"] == f"synodx/{name}"]
                self.assertEqual([item["code"] for item in hits],
                                 ["legacy_god_file_grew"])

    def test_ac3_ac4_design_docs_describe_subpackage_facades_within_limits(self):
        cases = (
            ("docs/design/scheduler/selection-and-cost.md",
             "policy/cost_{quota_primitives,public_prior,pricing_catalog,"
             "usage_estimator,record_summary}.py",
             "cost_quota_policy.py"),
            ("docs/design/scheduler/wave-dag-and-trellis.md",
             "interfaces/dispatch_wave_{validation,policy,worker}.py",
             "dispatch_wave.py"),
        )
        for rel, subpackages, facade in cases:
            with self.subTest(doc=rel):
                text = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertLessEqual(len(text.encode("utf-8")), 16384)
                self.assertTrue(all(len(line) <= 420 for line in text.splitlines()))
                self.assertIn(subpackages, text)
                self.assertIn(facade, text)

    def test_ac5_audit_code_doc_bindings_and_size_bloat_green(self):
        manifest = json.loads(
            (REPO_ROOT / ".synodx/doc-code-bindings.json").read_text(
                encoding="utf-8"))
        binding_report = doc_truth_auditor.audit_code_doc_bindings(
            REPO_ROOT, manifest)
        self.assertIs(binding_report["aligned"], True,
                      binding_report["violations"])
        self.assertEqual(binding_report["violations"], [])
        bloat_report = bloat.audit_python_size_and_bloat(REPO_ROOT)
        self.assertIs(bloat_report["ok"], True)
        self.assertEqual(bloat_report["function_violations"], [])
        self.assertEqual(bloat_report["legacy_growth_violations"], [])
        self.assertEqual(bloat_report["file_hard_violations"], [])
        doc_report = verification.run_repository_doc_audit(REPO_ROOT)
        self.assertIs(doc_report["aligned"], True)
        self.assertTrue(doc_report["architecture"]["aligned"])
        self.assertTrue(doc_report["code_doc_bindings"]["aligned"])
        self.assertTrue(doc_report["code_governance_gate"]["ok"])
        self.assertTrue(doc_report["links_and_assets"]["ok"])


if __name__ == "__main__":
    unittest.main()
