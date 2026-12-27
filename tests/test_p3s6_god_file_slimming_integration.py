"""WP-P3S6-INTEGRATION: Phase 3 Slice 6 共享棘轮、精确文档绑定与端到端集成回归（AC-1..AC-5）。"""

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
    "user_selection_policy.py",
    "dispatch_executor_profile.py",
    "mobile_task_bridge_attempts.py",
    "cli_commands.py",
)
NEW_MODULES = {
    "2_scheduler_quorum_and_config": tuple(
        f"synodx/policy/{name}.py" for name in (
            "selection_policy_primitives", "selection_cascade_policy",
            "selection_pool_deficits", "selection_audit_and_roles",
            "selection_policy_evaluator",
        )),
    "4_pipeline_dag_and_execution": tuple(
        f"synodx/orchestration/{name}.py" for name in (
            "executor_profile_primitives", "executor_profile_capabilities",
            "executor_profile_env_paths", "executor_profile_resolution",
            "executor_profile_boundaries",
            "mobile_attempt_usage_agg", "mobile_attempt_telemetry",
            "mobile_attempt_lifecycle",
        )),
    "6_doc_governance_and_interfaces": tuple(
        f"synodx/interfaces/{name}.py" for name in (
            "cli_analytics_bootstrap", "cli_analytics_report",
            "cli_exec_and_wave_spec", "cli_json_and_parsers",
        )),
}
ALL_NEW_MODULES = tuple(rel for rels in NEW_MODULES.values() for rel in rels)
SOURCE_GOD_BY_MODULE = {
    **{rel: "user_selection_policy.py"
       for rel in NEW_MODULES["2_scheduler_quorum_and_config"]},
    **{rel: "dispatch_executor_profile.py"
       for rel in NEW_MODULES["4_pipeline_dag_and_execution"]
       if Path(rel).name.startswith("executor_profile_")},
    **{rel: "mobile_task_bridge_attempts.py"
       for rel in NEW_MODULES["4_pipeline_dag_and_execution"]
       if Path(rel).name.startswith("mobile_attempt_")},
    **{rel: "cli_commands.py"
       for rel in NEW_MODULES["6_doc_governance_and_interfaces"]},
}
SOURCE_CAPS = {
    "user_selection_policy.py": 63,
    "dispatch_executor_profile.py": 387,
    "mobile_task_bridge_attempts.py": 26,
    "cli_commands.py": 646,
}
SLICE6_BASELINE_LINES = 1050 + 1431 + 827 + 1400
TEST_FILES = (
    "tests/test_policy_user_selection_decomposition.py",
    "tests/test_orchestration_executor_profile_decomposition.py",
    "tests/test_orchestration_mobile_attempts_decomposition.py",
    "tests/test_interfaces_cli_commands_decomposition.py",
    "tests/test_p3s6_god_file_slimming_integration.py",
)
BRAND_TERMS = ("codex", "claude", "gemini", "qwen", "minimax", "deepseek",
               "openai", "gpt")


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


def _in_function_imports(rel: str) -> list[tuple[str, int, str]]:
    tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
    found: list[tuple[str, int, str]] = []
    for top in tree.body:
        if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(top):
            if isinstance(node, ast.ImportFrom):
                target = node.module or node.names[0].name
                found.append((top.name, node.level or 0, target))
    return sorted(found)


def _import_probe(order: str) -> subprocess.CompletedProcess:
    """独立解释器中按两种顺序验证双向导入与共享单态对象身份同一性。"""
    facades = [f"synodx.{name[:-3]}" for name in GOD_FILES]
    subpackages = [_fqn(rel) for rel in ALL_NEW_MODULES]
    staged, rest = ((facades, subpackages) if order == "facade_first"
                    else (subpackages, facades))
    imports = "\n".join(f"import {name}" for name in staged + rest)
    script = f"""
{imports}
from synodx import user_selection_policy as usp
from synodx.policy import selection_policy_primitives as spp
from synodx import dispatch_executor_profile as dep
from synodx.orchestration import executor_profile_primitives as epp
assert usp.SelectionPolicyError is spp.SelectionPolicyError
assert dep.DispatchProfileError is epp.DispatchProfileError
print('OK')
"""
    return subprocess.run([sys.executable, "-B", "-c", script],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)


class P3S6GodFileSlimmingIntegrationTests(unittest.TestCase):
    def test_ac1_physical_six_layers_and_seventeen_module_ownership(self):
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layers = {layer["layer_id"]: layer["modules"] for layer in report["layers"]}
        self.assertEqual(len(layers), 6)
        for layer_id, rels in NEW_MODULES.items():
            for rel in rels:
                self.assertIn(rel, layers[layer_id])
        self.assertEqual(len(ALL_NEW_MODULES), 17)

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

    def test_ac1_ast_zero_back_references_and_synthetic_negative(self):
        for rel in ALL_NEW_MODULES:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            targets = _import_targets(source, rel)
            self.assertEqual(_god_hits(targets, GOD_FILES), set(), rel)
            own_god = SOURCE_GOD_BY_MODULE[rel]
            self.assertEqual(_god_hits(targets, GOD_FILES) & {own_god}, set(), rel)
        for name in GOD_FILES:
            stem = name[:-3]
            probe = _import_targets(
                f"from .. import {stem}\n", "synodx/policy/fake.py")
            self.assertEqual(_god_hits(probe, GOD_FILES), {name})

    def test_ac1_exact_fifteen_double_dot_in_function_imports(self):
        bootstrap = _in_function_imports(
            "synodx/interfaces/cli_analytics_bootstrap.py")
        report = _in_function_imports(
            "synodx/interfaces/cli_analytics_report.py")
        actual: list[tuple[str, int, str]] = []
        for rel in ALL_NEW_MODULES:
            actual.extend(_in_function_imports(rel))
        self.assertEqual(len(bootstrap), 13)
        self.assertEqual(len(report), 2)
        self.assertEqual(len(actual), 15)
        self.assertTrue(all(level == 2 for _name, level, _target in actual), actual)
        self.assertEqual([item for item in actual if item[1] == 1], [])

    def test_ac1_undefined_globals_and_zero_brand_terms(self):
        backend_files = [f"synodx/{name}" for name in GOD_FILES] + list(ALL_NEW_MODULES)
        self.assertEqual(len(backend_files), 21)
        for rel in backend_files:
            self.assertEqual(_undefined_globals(rel), set(), rel)
        brand_files = [
            "synodx/user_selection_policy.py",
            *NEW_MODULES["2_scheduler_quorum_and_config"],
        ]
        self.assertEqual(len(brand_files), 6)
        for rel in brand_files:
            lowered = (REPO_ROOT / rel).read_text(encoding="utf-8").lower()
            for term in BRAND_TERMS:
                self.assertNotIn(term, lowered, f"{rel}:{term}")

    def test_ac1_bidirectional_subprocess_imports_and_error_identity(self):
        for order in ("facade_first", "submodule_first"):
            with self.subTest(order=order):
                result = _import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")

    def test_ac2_exact_caps_28_over_800_and_baseline_reduction(self):
        total = 0
        for name, cap in SOURCE_CAPS.items():
            lines = _physical_lines(f"synodx/{name}")
            self.assertEqual(lines, cap, name)
            self.assertLessEqual(lines, 800, name)
            self.assertEqual(bloat.LEGACY_LINE_CAPS[name], lines)
            total += lines
        self.assertGreaterEqual(SLICE6_BASELINE_LINES - total, 3108)
        self.assertLessEqual(
            sum(1 for cap in bloat.LEGACY_LINE_CAPS.values() if cap > 800), 28)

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

    def test_ac3_design_docs_describe_subpackages_within_limits(self):
        cases = (
            ("docs/design/scheduler/selection-and-cost.md",
             "synodx/policy/selection_{policy_primitives,cascade_policy,"
             "pool_deficits,audit_and_roles,policy_evaluator}.py",
             "synodx/user_selection_policy.py"),
            ("docs/design/scheduler/audit-capability-routing.md",
             "synodx/orchestration/executor_profile_{primitives,capabilities,"
             "env_paths,resolution,boundaries}.py",
             "synodx/orchestration/mobile_attempt_{usage_agg,telemetry,"
             "lifecycle}.py"),
        )
        for rel, first, second in cases:
            with self.subTest(doc=rel):
                text = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertLessEqual(len(text.encode("utf-8")), 16384)
                self.assertTrue(all(len(line) <= 420 for line in text.splitlines()))
                self.assertIn(first, text)
                self.assertIn(second, text)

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
