"""Decomposition and live-hook contracts for WP-P3S9-3 analytics v2 (Layer 3)."""

from __future__ import annotations

import ast
import builtins
import dataclasses
import inspect
import json
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog, dispatch_analytics as da
from synodx.storage import (
    analytics_cost_markdown,
    analytics_cost_report,
    analytics_plan_titles,
    analytics_pricing_catalog,
    analytics_record_filters,
    analytics_report_facts,
    analytics_report_strata,
    analytics_semantic_titles,
    analytics_slice_summary,
    analytics_summary_and_cost,
    analytics_task_classifier,
    analytics_telemetry_read,
    analytics_telemetry_write,
    analytics_timestamps,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STORAGE_DIR = REPO_ROOT / "synodx" / "storage"
FACADE_PATH = REPO_ROOT / "synodx" / "dispatch_analytics.py"
NEW_MODULES = {
    "analytics_record_filters.py": analytics_record_filters,
    "analytics_telemetry_write.py": analytics_telemetry_write,
    "analytics_telemetry_read.py": analytics_telemetry_read,
    "analytics_task_classifier.py": analytics_task_classifier,
    "analytics_slice_summary.py": analytics_slice_summary,
    "analytics_summary_and_cost.py": analytics_summary_and_cost,
}
LEGACY_MODULES = {
    "analytics_pricing_catalog.py": analytics_pricing_catalog,
    "analytics_report_facts.py": analytics_report_facts,
    "analytics_report_strata.py": analytics_report_strata,
    "analytics_cost_report.py": analytics_cost_report,
    "analytics_semantic_titles.py": analytics_semantic_titles,
    "analytics_plan_titles.py": analytics_plan_titles,
    "analytics_timestamps.py": analytics_timestamps,
    "analytics_cost_markdown.py": analytics_cost_markdown,
}
EXPECTED_DEPS = {
    "analytics_record_filters.py": set(),
    "analytics_telemetry_write.py": {"analytics_record_filters.py"},
    "analytics_telemetry_read.py": {"analytics_record_filters.py"},
    "analytics_task_classifier.py": {"analytics_record_filters.py"},
    "analytics_slice_summary.py": {
        "analytics_record_filters.py", "analytics_task_classifier.py"},
    "analytics_summary_and_cost.py": {
        "analytics_record_filters.py", "analytics_telemetry_read.py",
        "analytics_task_classifier.py", "analytics_slice_summary.py"},
}
FORBIDDEN_GOD_IMPORTS = (
    "synodx.dispatch_analytics",
    "synodx.capability_discovery_allocator",
    "synodx.dispatch_governance_gate",
)
LEGACY_STORAGE_CALLBACK_EXEMPTIONS = frozenset({
    "_resolve_report_pricing_inputs", "_slice_subunit_outcomes", "_group_by_key",
})
HOOK_FIELDS = frozenset({
    "locked_file", "resolve_local_pricing_context", "load_slice_pricing_context",
    "resolve_telemetry_project_id", "load_dispatch_telemetry", "get_task_turn",
})


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source: str, rel: str) -> set[str]:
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


def _target_layer_rank(fqn: str) -> int | None:
    parts = fqn.split(".")
    if len(parts) < 2 or parts[0] != "synodx":
        return None
    packages = arch_layer_catalog.PHYSICAL_LAYER_PACKAGES
    if parts[1] in packages:
        return packages[parts[1]]
    layer_id = arch_layer_catalog.classify_module_name(parts[-1])
    if layer_id is None:
        return None
    return int(layer_id.split("_")[0])


def _undefined_globals(rel: str) -> set[str]:
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    top = symtable.symtable(source, rel, "exec")
    defined = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__annotations__", "__path__", "__class__",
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


def _same_layer_acyclic(subpackage: str) -> bool:
    directory = REPO_ROOT / "synodx" / subpackage
    rels = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in directory.glob("*.py") if path.name != "__init__.py")
    fqn_to_rel = {
        Path(rel).with_suffix("").as_posix().replace("/", "."): rel for rel in rels}
    edges = {
        rel: [fqn_to_rel[t] for t in sorted(_import_targets(
            (REPO_ROOT / rel).read_text(encoding="utf-8"), rel)) if t in fqn_to_rel]
        for rel in rels
    }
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


def _subprocess_import_probe(order: str) -> subprocess.CompletedProcess:
    new_names = [f"synodx.storage.{name[:-3]}" for name in NEW_MODULES]
    if order == "modules_first":
        imports = "\n".join(f"import {name}" for name in new_names)
        imports += "\nimport synodx.dispatch_analytics"
    else:
        imports = "import synodx.dispatch_analytics\n"
        imports += "\n".join(f"import {name}" for name in new_names)
    check = (
        "from synodx import dispatch_analytics as da\n"
        "assert not [a for a in vars(da) if a.endswith('_impl')]\n"
        "assert da.resolve_local_pricing_context is "
        "synodx.storage.analytics_pricing_catalog.resolve_local_pricing_context\n"
        "assert da._report_strata is "
        "synodx.storage.analytics_report_strata._report_strata\n"
        "assert da.sanitize_semantic_title is "
        "synodx.storage.analytics_semantic_titles.sanitize_semantic_title\n"
        "assert da.normalize_telemetry_timestamps is "
        "synodx.storage.analytics_timestamps.normalize_telemetry_timestamps\n"
        "assert da.format_analytics_text is "
        "synodx.storage.analytics_cost_markdown.format_analytics_text\n"
        "assert da.parse_plan_wp_titles is "
        "synodx.storage.analytics_plan_titles.parse_plan_wp_titles\n"
        "assert isinstance(da._analytics_hooks(), "
        "synodx.storage.analytics_record_filters._AnalyticsHooks)\n"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", imports + "\n" + check],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)


def _append_telemetry(state_dir: Path, row: dict) -> Path:
    path = state_dir / "dispatch-telemetry.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    base = {
        "schema": da.DISPATCH_TELEMETRY_SCHEMA,
        "ts": 1000, "pool": "pool-a", "model": "model-a", "role": "EXEC-E1",
        "project_id": "proj-test", "attempt_index": 1, "ok": True,
        "task_terminal": True,
    }
    base.update(row)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(base, ensure_ascii=False) + "\n")
    return path


class DecompositionArchitectureTests(unittest.TestCase):
    def test_module_and_function_line_limits_and_hygiene(self) -> None:
        for filename in NEW_MODULES:
            path = STORAGE_DIR / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 380, f"{filename} exceeds 380L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, 100, f"{filename}:{name} exceeds 100L")
        facade_lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(facade_lines), 360, "dispatch_analytics.py exceeds 360L")
        for name, size in _function_line_spans(FACADE_PATH):
            self.assertLessEqual(size, 100, f"dispatch_analytics.py:{name} exceeds 100L")
        for path in (*[STORAGE_DIR / name for name in NEW_MODULES], FACADE_PATH):
            source = path.read_text(encoding="utf-8")
            self.assertTrue(source.endswith("\n") and not source.endswith("\n\n"), path)
            self.assertFalse(
                [line for line in source.splitlines() if line.rstrip() != line],
                f"trailing whitespace in {path}")

    def test_strict_layer_3_purity_and_zero_god_imports(self) -> None:
        for filename in NEW_MODULES:
            rel = f"synodx/storage/{filename}"
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            targets = _import_targets(source, rel)
            for target in sorted(targets):
                rank = _target_layer_rank(target)
                if rank is not None:
                    self.assertLessEqual(rank, 3, f"{filename} imports L{rank}: {target}")
                for forbidden in FORBIDDEN_GOD_IMPORTS:
                    self.assertFalse(
                        target == forbidden or target.startswith(forbidden + "."),
                        f"{filename} imports forbidden god module {target}")
            self.assertNotIn("mobile_task_turn_store", source, filename)
        read_source = (STORAGE_DIR / "analytics_telemetry_read.py").read_text(encoding="utf-8")
        self.assertNotIn("locked_file", read_source)
        audit = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(audit["aligned"], True, audit["dependency_violations"])
        self.assertTrue(_same_layer_acyclic("storage"))

    def test_six_module_dag_matches_frozen_partition(self) -> None:
        fqn_to_name = {
            f"synodx.storage.{name[:-3]}": name for name in NEW_MODULES}
        for filename in NEW_MODULES:
            rel = f"synodx/storage/{filename}"
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            deps = {
                fqn_to_name[target] for target in _import_targets(source, rel)
                if target in fqn_to_name}
            self.assertEqual(deps, EXPECTED_DEPS[filename], filename)

    def test_symtable_zero_undefined_globals(self) -> None:
        for filename in NEW_MODULES:
            rel = f"synodx/storage/{filename}"
            self.assertEqual(_undefined_globals(rel), set(), rel)
        self.assertEqual(_undefined_globals("synodx/dispatch_analytics.py"), set())

    def test_bidirectional_fresh_subprocess_imports(self) -> None:
        for order in ("modules_first", "facade_first"):
            with self.subTest(order=order):
                proc = _subprocess_import_probe(order)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_facade_zero_callback_hooks_leak_and_reexport_identity(self) -> None:
        self.assertFalse([attr for attr in vars(da) if attr.endswith("_impl")])
        new_fqns = {module.__name__ for module in NEW_MODULES.values()}
        self.assertEqual([
            attr for attr, value in vars(da).items()
            if inspect.isfunction(value)
            and (getattr(value, "__module__", "") or "") in new_fqns
        ], [])
        for attr, value in vars(da).items():
            if not callable(value):
                continue
            module_name = getattr(value, "__module__", "") or ""
            if not module_name.startswith("synodx.storage."):
                continue
            if attr in LEGACY_STORAGE_CALLBACK_EXEMPTIONS:
                continue
            params = inspect.signature(value).parameters
            bad = [p for p in params if p.endswith("_fn") or p in ("deps", "hooks")]
            self.assertEqual(bad, [], f"dispatch_analytics.{attr}")
        for name, module in LEGACY_MODULES.items():
            for attr, value in vars(module).items():
                if attr.startswith("__") or attr in ("_UNSET", "build_execution_cost_report"):
                    continue
                if attr in vars(da):
                    self.assertIs(getattr(da, attr), value, f"{name}:{attr}")
        self.assertIs(da._AnalyticsHooks, analytics_record_filters._AnalyticsHooks)

    def test_frozen_hooks_dataclass_contract(self) -> None:
        hooks_cls = analytics_record_filters._AnalyticsHooks
        self.assertTrue(hooks_cls.__dataclass_params__.frozen)
        self.assertEqual({field.name for field in dataclasses.fields(hooks_cls)}, HOOK_FIELDS)
        hooks = da._analytics_hooks()
        self.assertIsInstance(hooks, hooks_cls)
        for name in HOOK_FIELDS:
            self.assertTrue(callable(getattr(hooks, name)), name)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            hooks.locked_file = lambda *args, **kwargs: None


class LiveHookPenetrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"

    def _split_usage(self, inp: int = 1000, out: int = 500) -> dict:
        return {
            "usage_source": "runtime_reported",
            "input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
        }

    def test_locked_file_write_failure_and_read_path_never_locks(self) -> None:
        _append_telemetry(self.state, {
            "dispatch_id": "d-existing", "attempt_index": 1, "task_terminal": False})
        with mock.patch.object(
                da, "locked_file", side_effect=OSError("telemetry lock failed")) as locked:
            with self.assertRaises(OSError):
                da.record_dispatch_telemetry(
                    self.root, pool="pool-a", model="model-a", role="EXEC-E1",
                    ok=True, now_ts=1000, state_dir=self.state, dispatch_id="d-new")
            with self.assertRaises(OSError):
                da.finalize_dispatch_telemetry_task(
                    self.root, source_kind="cli_dispatch", dispatch_id="d-existing",
                    state_dir=self.state)
        self.assertGreaterEqual(locked.call_count, 2)
        with mock.patch.object(
                da, "locked_file", side_effect=AssertionError("read must not lock")) as locked:
            records, corrupt = da.load_dispatch_telemetry(self.root, state_dir=self.state)
            snapshot = da.read_dispatch_telemetry_records(
                self.root, state_dir=self.state)
        locked.assert_not_called()
        self.assertEqual(corrupt, 0)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(snapshot["records"]), 1)

    def test_mobile_turn_reconciliation_uses_hooks(self) -> None:
        _append_telemetry(self.state, {
            "ts": 1000, "ok": False, "source_kind": "mobile_turn",
            "turn_id": "t1", "dispatch_id": "turn:t1",
            "task_terminal": False, "semantic_state": "running",
            "project_id": None,
        })
        turn = {"turn_id": "t1", "project_id": "resolved-proj", "status": "completed"}
        with mock.patch(
            "synodx.mobile_task_turn_store.get_task_turn",
            return_value=turn,
        ) as get_turn, mock.patch.object(
            da, "resolve_telemetry_project_id", return_value="resolved-proj",
        ) as resolve_pid:
            summary = da.summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state, pricing_table=None)
        get_turn.assert_called()
        resolve_pid.assert_called()
        self.assertEqual(summary["task_summary"]["succeeded_tasks"], 1)
        self.assertEqual(summary["slice_task_summary"]["succeeded_tasks"], 1)
        with mock.patch.object(da, "_load_mobile_task_turn_getter", return_value=None):
            self.assertIsNone(
                da._reconcile_mobile_turn_terminal(self.root, self.state, "t1"))

    def test_load_slice_pricing_context_hook_penetrates(self) -> None:
        _append_telemetry(self.state, {
            "dispatch_id": "d-priced", "slice_id": "slice-p",
            "token_usage": self._split_usage(), "credit_multiplier": 1.0})
        table = {"pool-a:model-a": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}}
        with mock.patch.object(
            da, "_load_slice_pricing_context", return_value=(table, None, True),
        ) as loader:
            summary = da.summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state)
        loader.assert_called_once()
        breakdown = summary["slice_task_summary"]["cost_breakdown"]
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertAlmostEqual(breakdown["known_cost_usd"], 0.002)

    def test_watched_scan_secondary_read_goes_through_facade_hook(self) -> None:
        _append_telemetry(self.state, {"dispatch_id": "d-main", "ts": 1000})
        _append_telemetry(self.state, {
            "dispatch_id": "w-1", "source_kind": "watched_exec", "ts": 1000,
            "ok": True, "task_terminal": True, "duration_ms": 120})
        real_load = da.load_dispatch_telemetry
        calls: list[dict] = []

        def load_spy(*args, **kwargs):
            calls.append(dict(kwargs))
            return real_load(*args, **kwargs)

        with mock.patch.object(da, "load_dispatch_telemetry", side_effect=load_spy):
            summary = da.summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state, pricing_table=None)
        self.assertEqual(len(calls), 2)
        self.assertEqual([call.get("source_kind") for call in calls], ["all", "watched_exec"])
        self.assertIs(calls[1].get("include_watched_exec"), True)
        self.assertIsNone(calls[1].get("slice_id"))
        self.assertEqual(summary["watched_exec_runs"]["total"], 1)
        self.assertEqual(summary["watched_exec_runs"]["succeeded"], 1)


if __name__ == "__main__":
    unittest.main()
