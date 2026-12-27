"""WP-P3S2-INTEGRATION: 纯后端棘轮、精确文档绑定与端到端集成回归（AC-1..AC-5）。"""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx import (
    arch_layer_catalog,
    code_size_and_bloat_gate as bloat,
    dispatch_prompt,
    verification,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SUBPACKAGES = ("policy", "storage", "orchestration")
GOD_FILES = (
    "capability_discovery_allocator.py",
    "dispatch_analytics.py",
    "dispatch_command.py",
    "layered_config_manager.py",
)
NEW_MODULES = {
    "2_scheduler_quorum_and_config": tuple(
        f"synodx/policy/{name}.py" for name in (
            "allocator_shortage_policy", "allocator_trait_stats",
            "allocator_work_diagnostics", "config_alignment", "config_patch_validators",
        )),
    "3_store_fencing_and_wal": tuple(
        f"synodx/storage/{name}.py" for name in (
            "analytics_cost_markdown", "analytics_plan_titles",
            "analytics_semantic_titles", "analytics_timestamps",
        )),
    "4_pipeline_dag_and_execution": tuple(
        f"synodx/orchestration/{name}.py" for name in (
            "dispatch_title_resolver", "escalation_handoff",
            "escalation_workspace", "plan_binding_verifier",
        )),
}
ALL_NEW_MODULES = tuple(rel for rels in NEW_MODULES.values() for rel in rels)
SLICE1_BASELINE_LINES = 6267 + 3799 + 2519 + 1926
RATCHET_CAPS = {
    "dispatch_command.py": 5550,
    "capability_discovery_allocator.py": 3250,
    "dispatch_analytics.py": 1880,
    "layered_config_manager.py": 1470,
}


def _physical_lines(rel: str, root: Path = REPO_ROOT) -> int:
    return len((root / rel).read_text(encoding="utf-8").splitlines())


def _fqn(rel: str) -> str:
    return Path(rel).with_suffix("").as_posix().replace("/", ".")


def _import_targets(source: str, rel: str) -> set[str]:
    """解析 AST 中绝对与相对导入，归一化为 synodx.* 完整限定名。"""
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


def _same_layer_acyclic(subpackage: str) -> bool:
    """同层子包全部模块依赖图三色 DFS 判环，确保为 DAG。"""
    rels = tuple(sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "synodx" / subpackage).glob("*.py")
        if path.name != "__init__.py"
    ))
    targets = {
        rel: _import_targets((REPO_ROOT / rel).read_text(encoding="utf-8"), rel)
        for rel in rels
    }
    fqn_to_rel = {_fqn(rel): rel for rel in rels}
    edges = {rel: [fqn_to_rel[t] for t in sorted(targets[rel]) if t in fqn_to_rel]
             for rel in rels}
    state: dict[str, int] = {}

    def visit(rel: str) -> bool:
        if state.get(rel) == 1:
            return False
        if state.get(rel) == 2:
            return True
        state[rel] = 1
        if not all(visit(target) for target in edges[rel]):
            return False
        state[rel] = 2
        return True

    return all(visit(rel) for rel in rels)


def _import_probe(order: str) -> subprocess.CompletedProcess:
    """在独立解释器中按指定顺序验证子包与源模块双向导入及身份同一性。"""
    subpackages = [_fqn(rel) for rel in ALL_NEW_MODULES]
    sources = [f"synodx.{name[:-3]}" for name in GOD_FILES]
    staged, rest = ((subpackages, sources) if order == "subpkg_first"
                    else (sources, subpackages))
    imports = "\n".join(f"import {name}" for name in staged + rest)
    script = f"""
{imports}
from synodx import dispatch_prompt
from synodx.policy.config_alignment import LayeredConfigError
from synodx.policy.allocator_shortage_policy import AllocationHoldError
from synodx.storage.analytics_semantic_titles import sanitize_semantic_title
assert LayeredConfigError is synodx.layered_config_manager.LayeredConfigError
assert AllocationHoldError is synodx.capability_discovery_allocator.AllocationHoldError
assert dispatch_prompt.DispatchPromptError is synodx.dispatch_command.DispatchPromptError
assert synodx.dispatch_analytics.sanitize_semantic_title is sanitize_semantic_title
print('OK')
"""
    return subprocess.run([sys.executable, "-B", "-c", script],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)


class P3S2GodFileSlimmingIntegrationTests(unittest.TestCase):
    def test_ac1_physical_six_layers_and_thirteen_module_ownership(self):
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

    def test_ac1_scale_and_ast_invariants(self):
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        god_rank = {name: index + 1 for index, layer in enumerate(report["layers"])
                    for name in GOD_FILES
                    if f"synodx/{name}" in layer["modules"]}
        self.assertEqual(len(god_rank), 4)
        targets: dict[str, set[str]] = {}
        for layer_id, rels in NEW_MODULES.items():
            src_rank = int(layer_id.split("_")[0])
            for rel in rels:
                source = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertLessEqual(_physical_lines(rel), 380, rel)
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertLessEqual(
                            node.end_lineno - node.lineno + 1, 100,
                            f"{rel}:{node.lineno} {node.name}")
                targets[rel] = _import_targets(source, rel)
                for name, rank in god_rank.items():
                    prefix = f"synodx.{name[:-3]}"
                    for hit in targets[rel]:
                        if hit == prefix or hit.startswith(prefix + "."):
                            self.assertLess(rank, src_rank, f"反向导入 {rel} -> {name}")
        probe = _import_targets("from .. import dispatch_command\n",
                                "synodx/orchestration/fake.py")
        self.assertIn("synodx.dispatch_command", probe)
        for subpackage in SUBPACKAGES:
            self.assertTrue(_same_layer_acyclic(subpackage), subpackage)
        flat = sorted(path.name for path in (REPO_ROOT / "synodx").glob("*.py"))
        self.assertLessEqual(len(flat), 363, "只减不增顶层平铺文件")
        for rel in ALL_NEW_MODULES:
            self.assertFalse(
                (REPO_ROOT / "synodx" / Path(rel).name).exists(), rel)

    def test_ac1_bidirectional_independent_subprocess_imports(self):
        for order in ("subpkg_first", "source_first"):
            with self.subTest(order=order):
                result = _import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")

    def test_ac2_slimming_and_four_ratchet_plus_one_counterexamples(self):
        total = 0
        for name, cap in RATCHET_CAPS.items():
            lines = _physical_lines(f"synodx/{name}")
            self.assertLessEqual(lines, cap, name)
            self.assertEqual(bloat.LEGACY_LINE_CAPS[name], lines)
            total += lines
        self.assertGreaterEqual(SLICE1_BASELINE_LINES - total, 2361)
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

    def test_ac4_docs_audit_and_frozenset_dogfooding(self):
        report = verification.run_repository_doc_audit(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertTrue(report["architecture"]["aligned"])
        self.assertTrue(report["code_doc_bindings"]["aligned"])
        self.assertTrue(report["code_governance_gate"]["ok"])
        self.assertTrue(report["links_and_assets"]["ok"])
        self.assertEqual(
            dispatch_prompt.dump_json_bytes({"keys": frozenset({2, 1})}),
            dispatch_prompt.dump_json_bytes({"keys": frozenset({1, 2})}),
        )


if __name__ == "__main__":
    unittest.main()
