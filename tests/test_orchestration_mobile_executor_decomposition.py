"""Decomposition tests for mobile_task_executor -> 2 L4 orchestration modules."""

from __future__ import annotations

import ast
import builtins
import inspect
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import mobile_task_executor as facade
from synodx.orchestration import (
    mobile_executor_outcomes as outcomes,
    mobile_executor_selection as selection,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "synodx" / "mobile_task_executor.py"
SELECTION_PATH = REPO_ROOT / "synodx" / "orchestration" / "mobile_executor_selection.py"
OUTCOMES_PATH = REPO_ROOT / "synodx" / "orchestration" / "mobile_executor_outcomes.py"
TEST_PATH = Path(__file__).resolve()
PATH_CAPS = {SELECTION_PATH: 380, OUTCOMES_PATH: 380, FACADE_PATH: 280}
NEW_MODULE_PATHS = (SELECTION_PATH, OUTCOMES_PATH)
SLICE8_GOD_FILES = (
    "mobile_task_executor", "dispatch_probe", "dispatch_seats", "dispatch_audit_wave",
)
SELECTION_SYMBOLS = (
    "_SPEC", "resolve_turn_executors_path", "load_turn_executors", "_str_set",
    "_named_model", "_credit_multipliers", "_tier_overrides", "_probed_tiers",
    "_effective_role", "_cost_balance_mode", "_public_prior", "_pool_model_list",
    "_binding_for_role", "_binding_matches", "_model_tier", "_global_excluded",
    "_exec_tier_ok", "_uses_model_slot", "_candidate_list", "resolve_pool_model",
    "_with_resolved_model", "_annotate_cost", "_command_ready",
    "_resolve_turn_mode_entry", "_eligible", "_credit_keys", "_exhausted_models",
    "select_turn_executor",
)
OUTCOMES_SYMBOLS = (
    "_ACP_TOOL_COUNTERS", "_ACP_PATH_LISTS", "_STREAM_EVENT_TYPES", "_HEARTBEAT_LINE_RE",
    "_TRANSIENT_CAPACITY_RE", "_STREAM_OK_STATUSES", "_STREAM_FAULT_TEXT_KEYS",
    "_fragment", "_message_text", "_jsonl_text", "_reply_text",
    "_annotate_transient_capacity_fault", "_try_json_dict", "_parse_json_frames",
    "_extract_observed_model", "_layer_has_stream_error", "_frame_reply_text",
    "_extract_stream_terminal_fault", "_is_stream_terminal_error",
    "_stream_delta_fallback", "_json_response_outcome", "_validate_acp_telemetry",
    "_acp_envelope_outcome", "_outcome", "_positive",
)
OWNERS = {
    SELECTION_PATH: SELECTION_SYMBOLS,
    OUTCOMES_PATH: OUTCOMES_SYMBOLS,
}
ALL_MOVED_SYMBOLS = SELECTION_SYMBOLS + OUTCOMES_SYMBOLS
NATIVE_SYMBOLS = (
    "_stop_tree", "_launch", "_invalidate_evidence", "_format_invalidation",
    "_infer_runtime_mode", "_resolve_runtime_executor", "_infer_invalidation_tier",
    "_recheck_runtime_boundary", "run_declarative_executor", "run_turn_executor",
)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function_spans(path: Path) -> list[tuple[str, int]]:
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(path: Path) -> set[str]:
    rel = path.relative_to(REPO_ROOT)
    package_parts = rel.with_suffix("").parts[:-1]
    targets: set[str] = set()
    for node in ast.walk(_tree(path)):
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
    return targets


def _imported_from_names(path: Path, suffix: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(suffix):
            names.update(alias.name for alias in node.names)
    return names


def _god_hits(targets: set[str]) -> set[str]:
    hits: set[str] = set()
    for name in SLICE8_GOD_FILES:
        prefix = f"synodx.{name}"
        if any(target == prefix or target.startswith(prefix + ".") for target in targets):
            hits.add(name)
    return hits


def _sibling_targets(targets: set[str]) -> set[str]:
    return {
        target for target in targets
        if target == "synodx.orchestration"
        or target.startswith("synodx.orchestration.")
    }


def _undefined_globals(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    top = symtable.symtable(source, str(path), "exec")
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


def _probe_script(order: str) -> str:
    facades = ["synodx.mobile_task_executor"]
    submodules = [
        "synodx.orchestration.mobile_executor_selection",
        "synodx.orchestration.mobile_executor_outcomes",
    ]
    staged, rest = ((facades, submodules) if order == "facade_first"
                    else (submodules, facades))
    imports = "\n".join(f"import importlib; importlib.import_module({name!r})"
                        for name in staged + rest)
    return (
        imports + "\n"
        "import sys\n"
        "import synodx.mobile_task_executor as f\n"
        "from synodx.orchestration import mobile_executor_selection as s\n"
        "from synodx.orchestration import mobile_executor_outcomes as o\n"
        "assert f.time is sys.modules['time']\n"
        "assert f.run_turn_executor is f.run_declarative_executor\n"
        f"for name in {NATIVE_SYMBOLS!r}:\n"
        "    assert getattr(f, name).__module__ == 'synodx.mobile_task_executor', name\n"
        f"for name in {SELECTION_SYMBOLS!r}:\n"
        "    assert getattr(f, name) is getattr(s, name), name\n"
        f"for name in {OUTCOMES_SYMBOLS!r}:\n"
        "    assert getattr(f, name) is getattr(o, name), name\n"
        "print('OK')\n"
    )


class MobileExecutorDecompositionStaticTests(unittest.TestCase):
    def test_line_and_function_limits(self) -> None:
        for path, cap in PATH_CAPS.items():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, cap, path.name)
        for path in (*PATH_CAPS, TEST_PATH):
            for name, size in _function_spans(path):
                self.assertLessEqual(size, 100, f"{path.name}:{name} {size}")

    def test_clean_eof_and_no_trailing_whitespace(self) -> None:
        for path in (*PATH_CAPS, TEST_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"), path.name)
            self.assertFalse(text.endswith("\n\n"), path.name)
            self.assertEqual(text, text.rstrip() + "\n", path.name)
            for number, line in enumerate(text.splitlines(), 1):
                self.assertEqual(line, line.rstrip(), f"{path.name}:{number}")

    def test_reexport_symbol_completeness_and_ownership(self) -> None:
        self.assertEqual(len(ALL_MOVED_SYMBOLS), 53)
        self.assertEqual(len(set(ALL_MOVED_SYMBOLS)), 53)
        modules = {SELECTION_PATH: selection, OUTCOMES_PATH: outcomes}
        for path, names in OWNERS.items():
            module = modules[path]
            for name in names:
                self.assertTrue(hasattr(module, name), f"{path.name}:{name}")
                self.assertTrue(hasattr(facade, name), f"facade:{name}")
                value = getattr(module, name)
                self.assertIs(getattr(facade, name), value, name)
                if inspect.isfunction(value):
                    self.assertEqual(value.__module__, module.__name__, name)

    def test_zero_slice8_god_imports_and_zero_sibling_dependencies(self) -> None:
        for path in NEW_MODULE_PATHS:
            targets = _import_targets(path)
            self.assertEqual(_god_hits(targets), set(), path.name)
            self.assertEqual(_sibling_targets(targets), set(), path.name)
        self.assertNotIn("mobile_executor_outcomes", _import_targets(SELECTION_PATH))
        self.assertNotIn("mobile_executor_selection", _import_targets(OUTCOMES_PATH))

    def test_native_symbols_and_required_imports_retained(self) -> None:
        tree = _tree(FACADE_PATH)
        top_defs = {
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        native_defs = {name for name in NATIVE_SYMBOLS if name != "run_turn_executor"}
        self.assertTrue(native_defs <= top_defs, top_defs)
        for name in native_defs:
            self.assertEqual(getattr(facade, name).__module__, facade.__name__, name)
        self.assertIs(facade.run_turn_executor, facade.run_declarative_executor)
        self.assertIs(facade.time, sys.modules["time"])
        self.assertIn("time", _import_targets(FACADE_PATH))
        ledger_names = _imported_from_names(FACADE_PATH, "capability_evidence_ledger")
        self.assertIn("invalidate_from_outcome", ledger_names)
        watchdog_names = _imported_from_names(FACADE_PATH, "headless_subprocess_watchdog")
        self.assertIn("terminate_process_tree", watchdog_names)
        process_names = _imported_from_names(FACADE_PATH, "mobile_task_executor_process")
        self.assertTrue({
            "launch_executor_process", "_spawn", "_wait_reason", "_arm_telemetry",
        } <= process_names, process_names)
        runtime_names = _imported_from_names(FACADE_PATH, "watchdog_runtime_telemetry")
        self.assertTrue({
            "record_watched_start", "record_watched_finish",
        } <= runtime_names, runtime_names)

    def test_symtable_zero_undefined_globals(self) -> None:
        for path in (FACADE_PATH, SELECTION_PATH, OUTCOMES_PATH):
            self.assertEqual(_undefined_globals(path), set(), path.name)


class MobileExecutorDecompositionDynamicTests(unittest.TestCase):
    def test_bidirectional_fresh_subprocess_imports(self) -> None:
        for order in ("facade_first", "submodule_first"):
            with self.subTest(order=order):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", _probe_script(order)],
                    cwd=str(REPO_ROOT), capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "OK")

    def test_live_monkeypatch_penetration_on_launch(self) -> None:
        sentinel = {"ok": True, "reply_text": "patched", "process_spawned": True}
        with tempfile.TemporaryDirectory() as tmp:
            executor = {
                "pool": "pool-x",
                "argv_template": [sys.executable, "-c", "pass"],
                "skip_which_check": True,
            }
            with mock.patch.object(facade, "_launch", return_value=sentinel) as launch:
                outcome = facade.run_declarative_executor(executor, "prompt", Path(tmp))
        launch.assert_called_once()
        self.assertIs(outcome, sentinel)
        self.assertEqual(facade._launch.__module__, facade.__name__)

    def test_live_monkeypatch_penetration_on_stop_tree(self) -> None:
        proc = object()
        with mock.patch.object(
                facade, "terminate_process_tree", return_value=(True, True)) as term:
            result = facade._stop_tree(proc)
        term.assert_called_once_with(proc, graceful_sec=3.0)
        self.assertEqual(result, (True, True))
        self.assertEqual(facade._stop_tree.__module__, facade.__name__)

    def test_live_monkeypatch_penetration_on_invalidate_from_outcome(self) -> None:
        sentinel = {"invalidated": True, "attempted": True, "reason": "patched"}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                    facade, "invalidate_from_outcome", return_value=sentinel) as spy:
                result = facade._invalidate_evidence(
                    {"failure_invalidation": {}},
                    {"pool": "pool-x", "model_id": "model-x"},
                    {"ok": False, "error_code": "exit_1"},
                    tmp, now_ts=42, invalidation_tier="verified_isolated_write",
                )
        spy.assert_called_once()
        self.assertIs(result, sentinel)
        kwargs = spy.call_args.kwargs
        self.assertEqual(kwargs["pool"], "pool-x")
        self.assertEqual(kwargs["now_ts"], 42)
        self.assertEqual(kwargs["evidence_tier"], "verified_isolated_write")

    def test_live_monkeypatch_penetration_on_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                    "synodx.mobile_task_executor.time.time",
                    return_value=1700000123.0,
            ), mock.patch.object(facade, "invalidate_from_outcome", return_value=None) as spy:
                facade._invalidate_evidence(
                    {"failure_invalidation": {}},
                    {"pool": "pool-x", "model_id": "model-x"},
                    {"ok": True}, tmp,
                )
        self.assertEqual(spy.call_args.kwargs["now_ts"], 1700000123)
        self.assertIs(facade.time, sys.modules["time"])


if __name__ == "__main__":
    unittest.main()
