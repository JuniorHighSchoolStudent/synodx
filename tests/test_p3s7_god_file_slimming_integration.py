"""WP-P3S7-INTEGRATION: Phase 3 Slice 7 共享棘轮、精确文档绑定与端到端集成回归（AC-1..AC-5）。"""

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
)

REPO_ROOT = Path(__file__).resolve().parent.parent
GOD_FILES = (
    "layered_config_manager.py",
    "doc_hygiene_auditor.py",
    "unified_scheduler_hub.py",
    "project_external_onboarder.py",
)
POLICY_CONFIG_MODULES = tuple(
    f"synodx/policy/config_{name}.py" for name in (
        "schema_and_merge", "field_primitives",
        "effective_validator", "governance_digest",
    ))
NEW_MODULES = {
    "2_scheduler_quorum_and_config": POLICY_CONFIG_MODULES,
    "6_doc_governance_and_interfaces": tuple(
        f"synodx/interfaces/doc_hygiene_{name}.py" for name in (
            "checks", "markdown_tables", "policy", "scanner",
        )),
    "4_pipeline_dag_and_execution": tuple(
        f"synodx/orchestration/{name}.py" for name in (
            "scheduler_hub_helpers", "scheduler_hub_rotation",
            "external_onboard_inspect", "external_onboard_publish",
            "external_onboard_remote",
        )),
}
ALL_NEW_MODULES = tuple(rel for rels in NEW_MODULES.values() for rel in rels)
SOURCE_CAPS = {
    "layered_config_manager.py": 426,
    "doc_hygiene_auditor.py": 86,
    "unified_scheduler_hub.py": 420,
    "project_external_onboarder.py": 88,
}
SLICE7_BASELINE_LINES = 1274 + 1096 + 853 + 819
EXPECTED_DOWNWARD_EDGES = frozenset({
    ("synodx/interfaces/doc_hygiene_policy.py", "layered_config_manager"),
    ("synodx/orchestration/external_onboard_publish.py", "layered_config_manager"),
})
TEST_FILES = (
    "tests/test_policy_layered_config_decomposition.py",
    "tests/test_policy_layered_config_v2_decomposition.py",
    "tests/test_interfaces_doc_hygiene_decomposition.py",
    "tests/test_orchestration_scheduler_hub_decomposition.py",
    "tests/test_orchestration_external_onboarder_decomposition.py",
)
FORBIDDEN_IO_ATTRS = frozenset({
    "resolve", "open", "read_text", "read_bytes", "write_text", "write_bytes", "is_file",
})
SCHEDULER_HUB_FILES = (
    "synodx/unified_scheduler_hub.py",
    "synodx/orchestration/scheduler_hub_helpers.py",
    "synodx/orchestration/scheduler_hub_rotation.py",
)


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


def _module_rank_map() -> dict[str, int]:
    report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
    ranks: dict[str, int] = {}
    for index, layer in enumerate(report["layers"], 1):
        for rel in layer["modules"]:
            fqn = rel[:-3].replace("/", ".")
            if fqn.endswith(".__init__"):
                fqn = fqn[:-len(".__init__")]
            ranks[fqn] = index
    return ranks


def _rank_for_target(target: str, ranks: dict[str, int]) -> int | None:
    parts = target.split(".")
    while parts:
        candidate = ".".join(parts)
        if candidate in ranks:
            return ranks[candidate]
        parts.pop()
    return None


def _god_hits(targets: set[str], god_names: tuple[str, ...]) -> set[str]:
    hits: set[str] = set()
    for name in god_names:
        stem = name.removesuffix(".py")
        prefix = f"synodx.{stem}"
        for target in targets:
            if target == prefix or target.startswith(prefix + "."):
                hits.add(stem)
    return hits


def _edge_is_strictly_downward(
    src_rel: str, target_file: str, ranks: dict[str, int],
) -> bool:
    src_rank = ranks.get(_fqn(src_rel))
    target_rank = ranks.get(f"synodx.{Path(target_file).stem}")
    if src_rank is None or target_rank is None:
        return False
    return target_rank < src_rank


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
    """独立解释器中按两种顺序验证双向导入与共享异常类身份同一性。"""
    facades = [f"synodx.{name[:-3]}" for name in GOD_FILES]
    subpackages = [_fqn(rel) for rel in ALL_NEW_MODULES]
    staged, rest = ((facades, subpackages) if order == "facade_first"
                    else (subpackages, facades))
    imports = "\n".join(f"import {name}" for name in staged + rest)
    script = f"""
{imports}
from synodx import layered_config_manager as lcm
from synodx import doc_hygiene_auditor as dha
from synodx import unified_scheduler_hub as ush
from synodx import project_external_onboarder as peo
from synodx.policy import config_schema_and_merge as csm
from synodx.policy import config_patch_validators as cpv
from synodx.orchestration import external_onboard_inspect as eoi
from synodx.orchestration import external_onboard_publish as eop
assert lcm.LayeredConfigError is cpv.LayeredConfigError
assert lcm.LayeredConfigError is csm.LayeredConfigError
assert peo.ExternalOnboardingError is eoi.ExternalOnboardingError
assert peo.ExternalOnboardingError is eop.ExternalOnboardingError
assert dha is not None and ush is not None
print('OK')
"""
    return subprocess.run([sys.executable, "-B", "-c", script],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)


class P3S7GodFileSlimmingIntegrationTests(unittest.TestCase):
    def test_ac1_physical_layers_and_thirteen_module_ownership(self):
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layers = {layer["layer_id"]: layer["modules"] for layer in report["layers"]}
        self.assertEqual(len(layers), 6)
        for layer_id, rels in NEW_MODULES.items():
            for rel in rels:
                self.assertIn(rel, layers[layer_id])
        self.assertEqual(len(ALL_NEW_MODULES), 13)

    def test_ac1_scale_function_caps_for_modules_sources_and_tests(self):
        for rel in ALL_NEW_MODULES:
            self.assertLessEqual(_physical_lines(rel), 380, rel)
            for name, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{name}")
        for name in GOD_FILES:
            rel = f"synodx/{name}"
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")
        for rel in TEST_FILES:
            self.assertTrue((REPO_ROOT / rel).is_file(), rel)
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")

    def test_ac1_authoritative_subpackages_dag_and_negative_cases(self):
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

    def test_ac1_full_fifty_two_edge_ast_only_two_downward_edges(self):
        ranks = _module_rank_map()
        hits_by_module = {
            rel: _god_hits(
                _import_targets((REPO_ROOT / rel).read_text(encoding="utf-8"), rel),
                GOD_FILES)
            for rel in ALL_NEW_MODULES
        }
        actual = {
            (rel, god)
            for rel, hits in hits_by_module.items()
            for god in hits
        }
        self.assertEqual(actual, set(EXPECTED_DOWNWARD_EDGES))
        self.assertEqual(len(ALL_NEW_MODULES) * len(GOD_FILES), 52)
        for rel, god in EXPECTED_DOWNWARD_EDGES:
            self.assertTrue(_edge_is_strictly_downward(rel, god, ranks), (rel, god))
        zero_pairs = 0
        for rel in ALL_NEW_MODULES:
            for god in GOD_FILES:
                stem = Path(god).stem
                expected = (rel, stem) in EXPECTED_DOWNWARD_EDGES
                self.assertEqual(stem in hits_by_module[rel], expected,
                                 f"{rel} -> {stem}")
                if not expected:
                    zero_pairs += 1
        self.assertEqual(zero_pairs, 50)

    def test_ac1_synthetic_self_backref_same_layer_and_upward_rejected(self):
        ranks = _module_rank_map()

        def _edges(rel: str, source: str) -> set[tuple[str, str]]:
            hits = _god_hits(_import_targets(source, rel), GOD_FILES)
            return {(rel, god) for god in hits}

        self_backref = _edges(
            "synodx/orchestration/external_onboard_inspect.py",
            "from .. import project_external_onboarder\n")
        self.assertEqual(self_backref, {
            ("synodx/orchestration/external_onboard_inspect.py",
             "project_external_onboarder")})
        self.assertFalse(_edge_is_strictly_downward(
            "synodx/orchestration/external_onboard_inspect.py",
            "project_external_onboarder.py", ranks))
        self.assertTrue(_edges(
            "synodx/interfaces/doc_hygiene_checks.py",
            "from .. import doc_hygiene_auditor\n"))
        self.assertFalse(_edge_is_strictly_downward(
            "synodx/interfaces/doc_hygiene_checks.py",
            "doc_hygiene_auditor.py", ranks))
        self.assertTrue(_edges(
            "synodx/policy/fake_config.py",
            "from .. import doc_hygiene_auditor\n"))
        self.assertFalse(_edge_is_strictly_downward(
            "synodx/policy/fake_config.py", "doc_hygiene_auditor.py", ranks))
        self.assertTrue(_edges(
            "synodx/interfaces/doc_hygiene_policy.py",
            "from .. import layered_config_manager\n"))
        self.assertTrue(_edge_is_strictly_downward(
            "synodx/interfaces/doc_hygiene_policy.py",
            "layered_config_manager.py", ranks))

    def test_ac1_undefined_globals_across_seventeen_backend_files(self):
        backend_files = [f"synodx/{name}" for name in GOD_FILES]
        backend_files += list(ALL_NEW_MODULES)
        self.assertEqual(len(backend_files), 17)
        for rel in backend_files:
            self.assertEqual(_undefined_globals(rel), set(), rel)

    def test_ac1_config_modules_zero_io_and_zero_high_layer_imports(self):
        ranks = _module_rank_map()
        self.assertEqual(len(POLICY_CONFIG_MODULES), 4)
        for rel in POLICY_CONFIG_MODULES:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
            io_attrs = {
                node.attr for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IO_ATTRS
            }
            self.assertEqual(io_attrs, set(), f"{rel}:{io_attrs}")
            for target in _import_targets(source, rel):
                if not (target == "synodx" or target.startswith("synodx.")):
                    continue
                rank = _rank_for_target(target, ranks)
                self.assertIsNotNone(rank, f"{rel}:{target}")
                self.assertLessEqual(rank, 2, f"{rel}:{target}:rank={rank}")

    def test_ac1_scheduler_hub_zero_process_tree_stop_proof_imports(self):
        for rel in SCHEDULER_HUB_FILES:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("process_tree_stop_proof", source, rel)
            targets = _import_targets(source, rel)
            self.assertFalse(
                any("process_tree_stop_proof" in target for target in targets), rel)

    def test_ac1_bidirectional_subprocess_imports_and_error_identity(self):
        from synodx import layered_config_manager as lcm
        from synodx import project_external_onboarder as peo
        from synodx.orchestration import external_onboard_inspect as eoi
        from synodx.policy import config_patch_validators as cpv

        self.assertIs(lcm.LayeredConfigError, cpv.LayeredConfigError)
        self.assertIs(peo.ExternalOnboardingError, eoi.ExternalOnboardingError)
        for order in ("facade_first", "submodule_first"):
            with self.subTest(order=order):
                result = _import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")

    def test_ac2_exact_caps_reduction_and_24_over_800(self):
        total = 0
        for name, cap in SOURCE_CAPS.items():
            lines = _physical_lines(f"synodx/{name}")
            self.assertEqual(lines, cap, name)
            self.assertLessEqual(lines, 800, name)
            self.assertEqual(bloat.LEGACY_LINE_CAPS[name], lines)
            total += lines
        self.assertEqual(SLICE7_BASELINE_LINES, 4042)
        self.assertGreaterEqual(SLICE7_BASELINE_LINES - total, 2722)
        self.assertLessEqual(
            sum(1 for cap in bloat.LEGACY_LINE_CAPS.values() if cap > 800), 24)

    def test_ac2_four_ratchet_plus_one_counterexamples(self):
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

    def test_ac4_audit_subprocess_rc_zero_and_all_gates_green(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "synodx", "docs", "audit"],
            cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        self.assertIs(report["aligned"], True)
        self.assertIs(report["architecture"]["aligned"], True)
        self.assertIs(report["code_doc_bindings"]["aligned"], True)
        self.assertIs(report["code_governance_gate"]["ok"], True)
        self.assertIs(report["links_and_assets"]["ok"], True)


if __name__ == "__main__":
    unittest.main()
