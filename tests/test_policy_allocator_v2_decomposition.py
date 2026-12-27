"""WP-P3S9-1: capability_discovery_allocator 十二模块 L2 纯策略层拆分契约。"""

from __future__ import annotations

import ast
import builtins
import inspect
import subprocess
import symtable
import sys
import unittest
from pathlib import Path
from unittest import mock

from synodx import capability_discovery_allocator as cda
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.policy import (
    allocator_advisory_select, allocator_catalog, allocator_diverse_prep,
    allocator_p1_scoring, allocator_p1_select, allocator_package_plans,
    allocator_package_work, allocator_pool_prep, allocator_search,
    allocator_selection_diag, allocator_shortage_resolve, allocator_topology_band,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "synodx" / "policy"
SOURCE_PATH = REPO_ROOT / "synodx" / "capability_discovery_allocator.py"
TEST_PATH = Path(__file__).resolve()
MODULE_CAP = 380
SOURCE_CAP = 480
FUNC_CAP = 100
TARGET_MODULES = (
    "allocator_catalog", "allocator_search", "allocator_topology_band",
    "allocator_pool_prep", "allocator_advisory_select", "allocator_selection_diag",
    "allocator_p1_scoring", "allocator_p1_select", "allocator_shortage_resolve",
    "allocator_diverse_prep", "allocator_package_plans", "allocator_package_work",
)
MODULE_OBJECTS = (
    allocator_catalog, allocator_search, allocator_topology_band,
    allocator_pool_prep, allocator_advisory_select, allocator_selection_diag,
    allocator_p1_scoring, allocator_p1_select, allocator_shortage_resolve,
    allocator_diverse_prep, allocator_package_plans, allocator_package_work,
)
MODULE_PATHS = {name: POLICY_DIR / f"{name}.py" for name in TARGET_MODULES}
FORBIDDEN_IMPORT_TOKENS = (
    "capability_discovery_allocator", "dispatch_governance_gate", "dispatch_analytics",
)
FORBIDDEN_PARAM_NAMES = frozenset({"deps", "hooks"})
REPRESENTATIVE_IDENTITIES = (
    ("allocator_catalog", "_AllocatorHooks"),
    ("allocator_search", "_ranking"),
    ("allocator_topology_band", "_family_set"),
    ("allocator_pool_prep", "_prepare_pool"),
    ("allocator_advisory_select", "select_advisory_seats"),
    ("allocator_selection_diag", "_record_pool_stage"),
    ("allocator_p1_scoring", "_p1_params"),
    ("allocator_p1_select", "_p1_band"),
    ("allocator_shortage_resolve", "_pick_degraded_review"),
    ("allocator_diverse_prep", "_diverse_capability_diagnostics"),
    ("allocator_package_plans", "_package_request"),
    ("allocator_package_work", "_p1_band_pool_shares"),
)


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _imported_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.append(("." * node.level) + (node.module or ""))
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return names


def _policy_import_graph() -> dict[str, list[str]]:
    stems = {path.stem for path in POLICY_DIR.glob("*.py")}
    graph: dict[str, list[str]] = {}
    for path in sorted(POLICY_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                candidates = [node.module.split(".")[0]] if node.module else []
                candidates.extend(alias.name.split(".")[0] for alias in node.names)
                deps.update(name for name in candidates if name in stems)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if (len(parts) >= 3 and parts[:2] == ["synodx", "policy"]
                            and parts[2] in stems):
                        deps.add(parts[2])
        graph[path.stem] = sorted(deps)
    return graph


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    color = {node: 0 for node in graph}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = 1
        stack.append(node)
        for dep in graph.get(node, ()):
            if color.get(dep, 0) == 0:
                found = visit(dep)
                if found:
                    return found
            elif color.get(dep) == 1:
                return stack[stack.index(dep):] + [dep]
        stack.pop()
        color[node] = 2
        return None

    for node in sorted(graph):
        if color[node] == 0:
            found = visit(node)
            if found:
                return found
    return None


def _undefined_globals(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    table = symtable.symtable(source, str(path), "exec")
    defined = set(dir(builtins))
    for symbol in table.get_symbols():
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
            defined.add(symbol.get_name())
    missing: set[str] = set()

    def walk(current: symtable.SymbolTable) -> None:
        for symbol in current.get_symbols():
            name = symbol.get_name()
            if (symbol.is_referenced() and symbol.is_global()
                    and not symbol.is_assigned() and not symbol.is_imported()
                    and name not in defined):
                missing.add(name)
        for child in current.get_children():
            walk(child)

    walk(table)
    return missing


def _row(profile: str, family: str, *, pool: str, model: str,
         tier: str = "tier_e1", cost: float = 0.0, work: bool = True) -> dict:
    return {
        "profile_id": profile, "runtime_id": "runtime", "model_id": model,
        "permission_set_id": ("verified_isolated_worktree_write" if work
                              else "readonly_zero_shell_zero_write"),
        "evidence_tier": ("verified_isolated_write" if work
                          else "verified_readonly_invocation"),
        "origin_family": family, "backend_pool_id": pool, "tier": tier,
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 2000, "credit_multiplier": cost,
        "supported_efforts": ["high"],
    }


def _identity_check_code() -> str:
    lines = ["import importlib",
             "cda = importlib.import_module('synodx.capability_discovery_allocator')"]
    for module_name, attr in REPRESENTATIVE_IDENTITIES:
        lines.append(
            f"assert getattr(cda, {attr!r}) is getattr("
            f"importlib.import_module('synodx.policy.{module_name}'), {attr!r})")
    return "\n".join(lines) + "\n"


class PhysicalBudgetAndPurityTests(unittest.TestCase):
    def test_target_modules_and_source_within_size_and_function_caps(self) -> None:
        for filename in TARGET_MODULES:
            path = MODULE_PATHS[filename]
            self.assertTrue(path.is_file(), filename)
            text = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), MODULE_CAP, filename)
            self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"), filename)
            self.assertTrue(all(line == line.rstrip(" \t")
                                for line in text.splitlines()), filename)
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{filename}:{name} exceeds {FUNC_CAP}L")
        source_text = SOURCE_PATH.read_text(encoding="utf-8")
        self.assertLessEqual(len(source_text.splitlines()), SOURCE_CAP)
        self.assertTrue(source_text.endswith("\n") and not source_text.endswith("\n\n"))
        for name, size in _function_line_spans(SOURCE_PATH):
            self.assertLessEqual(size, FUNC_CAP, f"source:{name} exceeds {FUNC_CAP}L")
        test_text = TEST_PATH.read_text(encoding="utf-8")
        self.assertTrue(test_text.endswith("\n") and not test_text.endswith("\n\n"))
        self.assertTrue(all(line == line.rstrip(" \t")
                            for line in test_text.splitlines()))
        for name, size in _function_line_spans(TEST_PATH):
            self.assertLessEqual(size, FUNC_CAP, f"test:{name} exceeds {FUNC_CAP}L")

    def test_architecture_catalog_and_import_gates_are_green(self) -> None:
        report = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layer = next(
            item for item in report["layers"]
            if item["layer_id"] == "2_scheduler_quorum_and_config")
        for filename in TARGET_MODULES:
            rel = MODULE_PATHS[filename].relative_to(REPO_ROOT).as_posix()
            self.assertIn(rel, layer["modules"], filename)

    def test_no_forbidden_imports_across_twelve_modules(self) -> None:
        for filename in TARGET_MODULES:
            path = MODULE_PATHS[filename]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for imported in _imported_names(tree):
                for token in FORBIDDEN_IMPORT_TOKENS:
                    self.assertNotIn(token, imported, f"{filename}:{imported}")

    def test_reexported_callables_expose_no_injection_parameters(self) -> None:
        checked = 0
        for module in MODULE_OBJECTS:
            for name, value in vars(module).items():
                if name.startswith("__") or not callable(value):
                    continue
                if getattr(cda, name, None) is not value:
                    continue
                try:
                    signature = inspect.signature(value)
                except (TypeError, ValueError):
                    continue
                checked += 1
                for parameter in signature.parameters.values():
                    pname = parameter.name
                    self.assertFalse(
                        pname.endswith("_fn") or pname in FORBIDDEN_PARAM_NAMES,
                        f"{module.__name__}.{name} exposes {pname}")
        self.assertGreater(checked, 20)

    def test_policy_intra_layer_import_dag_is_acyclic(self) -> None:
        graph = _policy_import_graph()
        for filename in TARGET_MODULES:
            self.assertIn(filename, graph)
        self.assertIsNone(_find_cycle(graph))

    def test_symtable_closure_zero_undefined_globals_for_all_thirteen_files(self) -> None:
        paths = [MODULE_PATHS[name] for name in TARGET_MODULES] + [SOURCE_PATH]
        self.assertEqual(len(paths), 13)
        for path in paths:
            self.assertEqual(_undefined_globals(path), set(), path.name)

    def test_bidirectional_fresh_subprocess_import_probes(self) -> None:
        check = _identity_check_code()
        for filename in TARGET_MODULES:
            module_name = f"synodx.policy.{filename}"
            for first, second in (
                (module_name, "synodx.capability_discovery_allocator"),
                ("synodx.capability_discovery_allocator", module_name),
            ):
                with self.subTest(first=first, second=second):
                    code = ("import importlib\n"
                            f"importlib.import_module({first!r})\n"
                            f"importlib.import_module({second!r})\n" + check)
                    done = subprocess.run(
                        [sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT),
                        capture_output=True, text=True, check=False)
                    self.assertEqual(done.returncode, 0, done.stderr)


class LiveMonkeypatchPenetrationTests(unittest.TestCase):
    def test_select_advisory_seats_patch_penetrates_shortage_advisory_assignments(
            self) -> None:
        sentinel = [{"profile_id": "patched-advisory"}]
        with mock.patch.object(
            cda, "select_advisory_seats", return_value=sentinel,
        ) as patched:
            result = cda._shortage_advisory_assignments([], {}, 1, set(), set(), {})
        self.assertIs(result, sentinel)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(patched.call_args.kwargs["count"], 1)

    def test_evaluate_free_trial_circuit_patch_penetrates_allocate_package_topology(
            self) -> None:
        audits = [
            _row(f"audit_{i}", f"f{i}", pool=f"audit_pool_{i}",
                 model=f"m_audit_{i}", tier="tier_s1", cost=0.0, work=False)
            for i in range(4)
        ]
        candidates = audits + [
            _row("free_e1", "f_free", pool="free_pool", model="m_free", cost=0.0),
            _row("paid_e1", "f_paid", pool="paid_pool", model="m_paid", cost=0.4),
        ]
        circuit = {
            "state": "open", "skip_free_trial": True, "sample_count": 5,
            "pass_count": 0, "pass_rate": 0.0, "reason": "patched_e2e",
        }
        with mock.patch.object(
            cda, "evaluate_free_trial_circuit", return_value=circuit,
        ) as patched:
            result = cda.allocate_package_topology(
                candidates, eligible_exec_roles=("EXEC-E1",),
                cost_balance_mode="free_first_weighted", task_trait="trait-a",
                cascade_routing_policy={"circuit_breaker_enabled": True},
                project_id="proj",
            )
        self.assertGreaterEqual(patched.call_count, 1)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "paid_e1")
        self.assertIn("free_trial_circuit_open", {
            reason for row in result["selection_diagnostics"]["filtered_out"]
            for reason in row["reasons"]
        })

    def test_candidate_trait_stats_patch_penetrates_p1_topology_rows(self) -> None:
        rows = [
            _row("e1", "f1", pool="A", model="m1", cost=0.0),
            _row("e2", "f2", pool="B", model="m2", cost=0.8),
            _row("e3", "f3", pool="C", model="m3", cost=0.1),
        ]
        probabilities = {"A": 0.8, "B": 0.5, "C": 0.25}

        def stats(candidate, *args, **kwargs):
            return probabilities[candidate["backend_pool_id"]], {}, []

        with mock.patch.object(
            cda, "_candidate_trait_stats", side_effect=stats,
        ) as patched:
            selected = tuple(rows[:2])
            topology = cda._p1_topology_rows(
                [selected], rows, 2, set(), set(), {"public_prior": {}},
                cda._p1_params({}))[0]
        self.assertEqual(patched.call_count, 2)
        self.assertAlmostEqual(topology["c_formal"], 2.0)
        self.assertAlmostEqual(topology["c_e"], 0.8)

    def test_allocate_diverse_topology_patch_penetrates_allocate_work(self) -> None:
        work_row = _row("w-a", "fa", pool="A", model="m-a", cost=0.0)
        audit_r = _row("a-r", "fr", pool="R", model="m-r", tier="tier_s1", work=False)
        audit_s = _row("a-s", "fs", pool="S", model="m-s", tier="tier_s1", work=False)
        candidates = [work_row, audit_r, audit_s]
        call_kwargs = {"cost_balance_mode": "cost_first",
                       "audit_roles": ("REVIEW-1", "SUP-1")}
        matching = {
            "exec_assignments": {"EXEC-E1": work_row},
            "audit_assignments": {"REVIEW-1": audit_r, "SUP-1": audit_s},
            "selection_diagnostics": {},
        }
        with mock.patch.object(
            cda, "allocate_diverse_topology", return_value=matching,
        ) as patched:
            result = cda._allocate_work(
                candidates, ("EXEC-E1",), 1, (set(), set()), (), None,
                "proj", call_kwargs)
        self.assertIs(result, matching)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(patched.call_args.kwargs["exec_roles"], ("EXEC-E1",))
        self.assertIn("package_routing", result)


if __name__ == "__main__":
    unittest.main()
