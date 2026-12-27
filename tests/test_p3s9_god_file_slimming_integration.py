"""WP-P3S9-INTEGRATION: Phase 3 Slice 9 棘轮、四槽位六摘要文档绑定与端到端集成回归（AC-1..AC-5）。"""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib
import inspect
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
from synodx.doc_truth_auditor import compute_code_binding_digest

REPO_ROOT = Path(__file__).resolve().parent.parent
GOD_FILES = (
    "capability_discovery_allocator.py",
    "dispatch_governance_gate.py",
    "dispatch_analytics.py",
)
NEW_MODULES = {
    "2_scheduler_quorum_and_config": tuple(
        f"synodx/policy/allocator_{name}.py" for name in (
            "catalog", "search", "topology_band", "pool_prep",
            "advisory_select", "selection_diag", "p1_scoring", "p1_select",
            "shortage_resolve", "diverse_prep", "package_plans",
            "package_work",
        )),
    "3_store_fencing_and_wal": tuple(
        f"synodx/storage/analytics_{name}.py" for name in (
            "record_filters", "telemetry_write", "telemetry_read",
            "task_classifier", "slice_summary", "summary_and_cost",
        )),
    "6_doc_governance_and_interfaces": tuple(
        f"synodx/interfaces/gate_{name}.py" for name in (
            "material_digest", "taint_and_bridge", "scope_and_entry",
            "plan_and_policy", "receipt_integrity", "superseded_receipts",
            "audit_dispatch_check", "formal_seat_groups", "manifest_runner",
        )),
}
ALL_NEW_MODULES = tuple(rel for rels in NEW_MODULES.values() for rel in rels)
SOURCE_CAPS = {
    "capability_discovery_allocator.py": 418,
    "dispatch_governance_gate.py": 401,
    "dispatch_analytics.py": 359,
}
SLICE9_BASELINE_LINES = 3001 + 2616 + 1694
SLICE9_MIN_REDUCTION = 6011
TEST_FILES = (
    "tests/test_policy_allocator_v2_decomposition.py",
    "tests/test_interfaces_governance_gate_v2_decomposition.py",
    "tests/test_storage_analytics_v2_decomposition.py",
    "tests/test_p3s9_god_file_slimming_integration.py",
)
TARGET_BINDING_SLOTS = (
    "design_scheduler_selection_cost",
    "design_governance_index",
    "design_governance_archive",
    "design_analytics_trace",
)
P3S3_EXCLUDED_PREFIXES = ("_ss_", "_sr_", "_hb_", "_av_", "_awap_")
P3S3_SUBPACKAGE_PREFIXES = (
    "synodx.policy.", "synodx.orchestration.", "synodx.interfaces.",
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


def _target_layer(target: str, ranks: dict[str, int]) -> int | None:
    parts = target.split(".")
    while len(parts) >= 2:
        rank = ranks.get(".".join(parts))
        if rank is not None:
            return rank
        parts = parts[:-1]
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


def _leaked_params(value: object) -> list[str]:
    try:
        parameters = inspect.signature(value).parameters
    except (TypeError, ValueError):
        return []
    return [
        name for name in parameters
        if name.endswith("_fn") or name in {"deps", "hooks"}
    ]


def _import_probe(order: str) -> subprocess.CompletedProcess:
    """独立解释器中按两种顺序验证双向导入与共享钩子对象身份同一性。"""
    facades = [f"synodx.{name[:-3]}" for name in GOD_FILES]
    subpackages = [_fqn(rel) for rel in ALL_NEW_MODULES]
    staged, rest = ((facades, subpackages) if order == "facade_first"
                    else (subpackages, facades))
    imports = "\n".join(f"import {name}" for name in staged + rest)
    script = f"""
{imports}
from synodx import capability_discovery_allocator as cda
from synodx import dispatch_governance_gate as gate
from synodx import dispatch_analytics as da
from synodx.policy import allocator_catalog as ac
from synodx.interfaces import gate_material_digest as gmd
from synodx.storage import analytics_record_filters as arf
assert cda._AllocatorHooks is ac._AllocatorHooks
assert gate._GateHooks is gmd._GateHooks
assert da._AnalyticsHooks is arf._AnalyticsHooks
print('OK')
"""
    return subprocess.run([sys.executable, "-B", "-c", script],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)


class P3S9GodFileSlimmingIntegrationTests(unittest.TestCase):
    def test_ac1_architecture_catalog_and_exact_twenty_seven_layer_mapping(self):
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layers = {layer["layer_id"]: layer["modules"] for layer in report["layers"]}
        self.assertEqual(len(layers), 6)
        self.assertEqual(len(NEW_MODULES["2_scheduler_quorum_and_config"]), 12)
        self.assertEqual(len(NEW_MODULES["3_store_fencing_and_wal"]), 6)
        self.assertEqual(len(NEW_MODULES["6_doc_governance_and_interfaces"]), 9)
        for layer_id, rels in NEW_MODULES.items():
            for rel in rels:
                self.assertIn(rel, layers[layer_id], rel)
        self.assertEqual(len(ALL_NEW_MODULES), 27)

    def test_ac1_scale_function_caps_for_modules_sources_and_tests(self):
        for rel in ALL_NEW_MODULES:
            self.assertLessEqual(_physical_lines(rel), 380, rel)
            for name, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{name}")
        for name in GOD_FILES:
            rel = f"synodx/{name}"
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")
        self.assertEqual(len(TEST_FILES), 4)
        for rel in TEST_FILES:
            self.assertTrue((REPO_ROOT / rel).is_file(), rel)
            for func, size in _function_spans(rel):
                self.assertLessEqual(size, 100, f"{rel}:{func}")

    def test_ac1_strict_l2_and_l3_purity_zero_upward_imports(self):
        ranks = _module_rank_map()
        for rel in NEW_MODULES["2_scheduler_quorum_and_config"]:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for target in sorted(_import_targets(source, rel)):
                rank = _target_layer(target, ranks)
                if rank is not None:
                    self.assertLessEqual(rank, 2, f"{rel} imports L{rank}: {target}")
        for rel in NEW_MODULES["3_store_fencing_and_wal"]:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for target in sorted(_import_targets(source, rel)):
                rank = _target_layer(target, ranks)
                if rank is not None:
                    self.assertLessEqual(rank, 3, f"{rel} imports L{rank}: {target}")

    def test_ac1_all_physical_subpackages_acyclic_and_negative_cases(self):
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
        self.assertEqual(set(real_packages), {
            "policy", "storage", "orchestration", "telemetry", "interfaces"})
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

    def test_ac1_full_eighty_one_edge_import_matrix_is_zero(self):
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
        self.assertEqual(len(ALL_NEW_MODULES) * len(GOD_FILES), 81)
        self.assertEqual(actual, set())
        for rel in ALL_NEW_MODULES:
            for god in GOD_FILES:
                stem = Path(god).stem
                self.assertIs(stem in hits_by_module[rel], False, f"{rel} -> {stem}")

    def test_ac1_synthetic_backref_into_god_file_is_detected(self):
        synthetic_rel = "synodx/policy/allocator_catalog.py"
        sources = (
            "from .. import capability_discovery_allocator\n",
            "from synodx import dispatch_governance_gate\n",
            "from synodx.dispatch_analytics import load_dispatch_telemetry\n",
        )
        for source in sources:
            with self.subTest(source=source):
                hits = _god_hits(_import_targets(source, synthetic_rel), GOD_FILES)
                self.assertEqual(len(hits), 1)
        sibling = _god_hits(
            _import_targets("from . import allocator_search\n", synthetic_rel),
            GOD_FILES)
        self.assertEqual(sibling, set())

    def test_ac1_facade_reexports_expose_zero_callback_or_hook_params(self):
        new_module_names = {_fqn(rel) for rel in ALL_NEW_MODULES}
        checked = 0
        for god in GOD_FILES:
            module = importlib.import_module(f"synodx.{god[:-3]}")
            for attr, value in vars(module).items():
                if not callable(value):
                    continue
                module_name = getattr(value, "__module__", "") or ""
                from_new = any(
                    module_name == name or module_name.startswith(name + ".")
                    for name in new_module_names)
                p3s3_checked = (
                    module_name.startswith(P3S3_SUBPACKAGE_PREFIXES)
                    and attr != "SeatProbeDeps"
                    and not attr.startswith(P3S3_EXCLUDED_PREFIXES))
                if not (from_new or p3s3_checked):
                    continue
                checked += 1
                self.assertEqual(_leaked_params(value), [], f"{god}.{attr}")
        self.assertGreater(checked, 0)
        self.assertEqual(_leaked_params(lambda deps: None), ["deps"])
        self.assertEqual(_leaked_params(lambda hooks: None), ["hooks"])
        self.assertEqual(_leaked_params(lambda run_fn: None), ["run_fn"])

    def test_ac1_hooks_keyword_only_and_facades_expose_zero_impl(self):
        hooks_checked = 0
        for rel in ALL_NEW_MODULES:
            tree = ast.parse(
                (REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                args = node.args
                positional = {a.arg for a in (*args.posonlyargs, *args.args)}
                keyword_only = {a.arg for a in args.kwonlyargs}
                self.assertNotIn("hooks", positional, f"{rel}:{node.name}")
                if "hooks" in positional or "hooks" in keyword_only:
                    hooks_checked += 1
                    self.assertIn("hooks", keyword_only, f"{rel}:{node.name}")
        self.assertGreaterEqual(hooks_checked, 34)
        for god in GOD_FILES:
            module = importlib.import_module(f"synodx.{god[:-3]}")
            leaked = sorted(
                attr for attr in vars(module) if attr.endswith("_impl"))
            self.assertEqual(leaked, [], god)

    def test_ac1_symtable_zero_undefined_globals_and_top_level_bound(self):
        backend_files = [f"synodx/{name}" for name in GOD_FILES]
        backend_files += list(ALL_NEW_MODULES)
        self.assertEqual(len(backend_files), 30)
        for rel in backend_files:
            self.assertEqual(_undefined_globals(rel), set(), rel)
        top_level = sorted((REPO_ROOT / "synodx").glob("*.py"))
        self.assertLessEqual(len(top_level), 363)

    def test_ac1_bidirectional_subprocess_imports_and_shared_identity(self):
        for order in ("facade_first", "submodule_first"):
            with self.subTest(order=order):
                result = _import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")

    def test_ac2_exact_caps_reduction_and_over_800_ratchet(self):
        total = 0
        for name, expected in SOURCE_CAPS.items():
            lines = _physical_lines(f"synodx/{name}")
            self.assertEqual(lines, expected, name)
            self.assertLessEqual(lines, 800, name)
            self.assertEqual(bloat.LEGACY_LINE_CAPS[name], lines)
            total += lines
        self.assertEqual(SOURCE_CAPS, {
            "capability_discovery_allocator.py": 418,
            "dispatch_governance_gate.py": 401,
            "dispatch_analytics.py": 359,
        })
        self.assertEqual(SLICE9_BASELINE_LINES, 7311)
        self.assertGreaterEqual(SLICE9_BASELINE_LINES - total, SLICE9_MIN_REDUCTION)
        over_800 = sum(
            1 for cap in bloat.LEGACY_LINE_CAPS.values() if cap > 800)
        self.assertLessEqual(over_800, 17)

    def test_ac2_three_ratchet_plus_one_counterexamples(self):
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

    def test_ac3_four_slot_binding_digests_match_current_sources(self):
        bindings = json.loads(
            (REPO_ROOT / ".synodx" / "doc-code-bindings.json").read_text(
                encoding="utf-8"))
        documents = {item["doc_slot"]: item for item in bindings["documents"]}
        for slot in TARGET_BINDING_SLOTS:
            item = documents[slot]
            self.assertEqual(
                item["bound_code_digest"],
                compute_code_binding_digest(REPO_ROOT, item["bound_code_paths"]),
                slot)
            doc_path = REPO_ROOT / item["path"]
            self.assertEqual(
                item["doc_sha256"],
                hashlib.sha256(doc_path.read_bytes()).hexdigest(),
                slot)

    def test_ac4_docs_audit_subprocess_rc_zero_and_all_gates_green(self):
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
        self.assertEqual(len(report["links_and_assets"]["failures"]), 0)


if __name__ == "__main__":
    unittest.main()
