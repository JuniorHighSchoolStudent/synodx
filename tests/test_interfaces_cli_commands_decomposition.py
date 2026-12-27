"""Decomposition contract tests for WP-P3S6-4 (cli_commands -> 4 L6 modules)."""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx import arch_layer_catalog, cli_commands, code_size_and_bloat_gate
from synodx.interfaces import (
    cli_analytics_bootstrap as bootstrap,
    cli_analytics_report as report,
    cli_exec_and_wave_spec as exec_spec,
    cli_json_and_parsers as json_parsers,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERFACES_DIR = REPO_ROOT / "synodx" / "interfaces"
CLI_COMMANDS_PATH = REPO_ROOT / "synodx" / "cli_commands.py"
MODULE_LINE_CAP = 380
CLI_COMMANDS_LINE_CAP = 700
FUNC_LINE_CAP = 100

_NEW_MODULES = {
    "cli_json_and_parsers.py": json_parsers,
    "cli_analytics_bootstrap.py": bootstrap,
    "cli_analytics_report.py": report,
    "cli_exec_and_wave_spec.py": exec_spec,
}

_NATIVE_SYMBOLS = (
    "PRODUCT_COMMANDS", "_P1_ALLOCATION_KEYS", "_execute_acp_exec",
    "_probe_driver", "_selection", "_weight_options", "_selection_options",
    "_discover_snapshot", "_policy_error", "_discover", "_allocate_audit_seats",
    "_allocate_options", "_propagate_candidates_taxonomy_version", "_allocate",
    "_PROJECTION_INPUT_FIELDS", "_project_status_root",
    "_validated_projection_input", "_project_status", "_watched_exec_repo_root",
    "_maybe_record_watched_telemetry", "_watched_exec",
    "_audit_wave_contract_ref", "_build_audit_wave_orchestrator",
    "_audit_wave", "execute_product_subcommand",
)

_MOVED_SYMBOLS = {
    json_parsers: (
        "_read_json", "_json_default", "_json_text", "_emit_json", "_roles",
        "_register_selection", "_register_discover", "_register_allocate",
        "_register_status", "_register_watched", "_register_analytics",
        "_register_patch_apply_exec", "_register_acp_exec",
        "_register_audit_wave", "register_product_subcommands",
    ),
    bootstrap: (
        "_analytics_bootstrap_emit", "_analytics_bootstrap_error",
        "_analytics_bootstrap_summary", "_analytics_lessons",
        "_analytics_bootstrap_ingest", "_analytics_eval_options",
        "_analytics_eval_holdout", "_analytics_eval_failure",
        "_analytics_l2_trial", "_analytics_l2_rollback",
    ),
    report: (
        "_analytics_validate_args", "_analytics_project_id",
        "_analytics_slice_map", "_analytics_report", "_analytics",
    ),
    exec_spec: (
        "_patch_apply_exec_error", "_execute_patch_apply_exec",
        "_acp_env_assignments", "_acp_exec_env_policy",
        "_emit_acp_policy_error", "_acp_result_exit", "_AUDIT_WAVE_TOP_KEYS",
        "_AUDIT_WAVE_PKG_KEYS", "_AUDIT_WAVE_REQ_KEYS",
        "_AUDIT_WAVE_REQUIRED_REQ_KEYS", "_AUDIT_WAVE_PATH_KEYS",
        "_atomic_write_new_json", "_build_audit_wave_request",
        "_parse_audit_wave_spec",
    ),
}

_EXPECTED_BOOTSTRAP_LATE_IMPORTS = sorted([
    ("_analytics_bootstrap_summary", 2, "bootstrap_optimization_engine"),
    ("_analytics_bootstrap_summary", 2, "store_bootstrap_lessons"),
    ("_analytics_lessons", 2, "store_bootstrap_lessons"),
    ("_analytics_bootstrap_ingest", 2, "bootstrap_optimization_engine"),
    ("_analytics_bootstrap_ingest", 2, "store_bootstrap_lessons"),
    ("_analytics_eval_options", 2, "bootstrap_eval_policy"),
    ("_analytics_eval_holdout", 2, "bootstrap_eval_policy"),
    ("_analytics_eval_holdout", 2, "bootstrap_optimization_engine"),
    ("_analytics_eval_holdout", 2, "store_bootstrap_lessons"),
    ("_analytics_l2_trial", 2, "bootstrap_eval_policy"),
    ("_analytics_l2_trial", 2, "store_bootstrap_lessons"),
    ("_analytics_l2_rollback", 2, "bootstrap_eval_policy"),
    ("_analytics_l2_rollback", 2, "store_bootstrap_lessons"),
])
_EXPECTED_REPORT_LATE_IMPORTS = sorted([
    ("_analytics_slice_map", 2, "trace_lane_registry"),
    ("_analytics", 2, "store_project_capability_matrix"),
])


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _top_level_defined_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return names


def _in_function_imports(path: Path) -> list[tuple[str, int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int, str]] = []
    for top in tree.body:
        if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(top):
            if isinstance(node, ast.ImportFrom):
                target = node.module or node.names[0].name
                found.append((top.name, node.level or 0, target))
    return sorted(found)


def _all_import_refs(path: Path) -> list[tuple[int, str, tuple[str, ...]]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    refs: list[tuple[int, str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            refs.append((node.level or 0, node.module or "",
                         tuple(alias.name for alias in node.names)))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                refs.append((0, alias.name, ()))
    return refs


def _subprocess_identity_assertions() -> list[str]:
    assertions: list[str] = []
    for module_key, module in _NEW_MODULES.items():
        stem = module_key[:-3]
        for symbol in _MOVED_SYMBOLS[module]:
            assertions.append(
                f"assert synodx.cli_commands.{symbol} is "
                f"synodx.interfaces.{stem}.{symbol}"
            )
    return assertions


def _trial_spec_payload(trial_id: str = "trial-cli-1") -> dict:
    return {
        "trial_id": trial_id,
        "candidate_params": {"pool_usage_weights": {"pool-a": 1.5}},
        "budget_cap": 1.0,
        "max_cost_per_sample": 0.4,
        "max_tokens_per_sample": 1000,
        "max_samples": 10,
        "ttl_seconds": 3600,
        "stop_on_regression": True,
        "baseline_snapshot": {"pool_usage_weights": {"pool-a": 1.0}},
    }


class CliCommandsDecompositionStructureTests(unittest.TestCase):
    def test_file_and_function_line_limits(self) -> None:
        for filename in _NEW_MODULES:
            path = INTERFACES_DIR / filename
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MODULE_LINE_CAP, f"{filename} exceeds {MODULE_LINE_CAP}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_LINE_CAP, f"{filename}:{name} exceeds {FUNC_LINE_CAP}L")
        cli_lines = len(CLI_COMMANDS_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(
            cli_lines, CLI_COMMANDS_LINE_CAP,
            f"cli_commands.py exceeds {CLI_COMMANDS_LINE_CAP}L")
        for name, size in _function_line_spans(CLI_COMMANDS_PATH):
            self.assertLessEqual(
                size, FUNC_LINE_CAP,
                f"cli_commands.py:{name} exceeds {FUNC_LINE_CAP}L")
        for name, size in _function_line_spans(Path(__file__)):
            self.assertLessEqual(
                size, FUNC_LINE_CAP,
                f"test file function {name} exceeds {FUNC_LINE_CAP}L")

    def test_native_retention_and_69_symbol_parity(self) -> None:
        self.assertEqual(
            _top_level_defined_names(CLI_COMMANDS_PATH), set(_NATIVE_SYMBOLS))
        self.assertEqual(len(_NATIVE_SYMBOLS), 25)
        moved_total = sum(len(symbols) for symbols in _MOVED_SYMBOLS.values())
        self.assertEqual(moved_total, 44)
        self.assertEqual(len(_NATIVE_SYMBOLS) + moved_total, 69)
        for symbol in _NATIVE_SYMBOLS:
            self.assertTrue(hasattr(cli_commands, symbol), symbol)
        for module, symbols in _MOVED_SYMBOLS.items():
            for symbol in symbols:
                self.assertTrue(hasattr(cli_commands, symbol), symbol)
                self.assertIs(getattr(cli_commands, symbol), getattr(module, symbol), symbol)

    def test_zero_back_references_and_l6_dag(self) -> None:
        stems = {filename[:-3] for filename in _NEW_MODULES}
        edges: dict[str, set[str]] = {}
        for filename in _NEW_MODULES:
            path = INTERFACES_DIR / filename
            refs = _all_import_refs(path)
            for _level, module, names in refs:
                self.assertNotIn("cli_commands", module, f"{filename} back-references source")
                if module == "":
                    self.assertNotIn("cli_commands", names, filename)
            stem = filename[:-3]
            edges[stem] = {
                dep for dep in stems if dep != stem
                and any(dep in module or dep in names for _lvl, module, names in refs)
            }
        self.assertNotIn("cli_commands", " ".join(
            module for filename in _NEW_MODULES
            for _lvl, module, _names in _all_import_refs(INTERFACES_DIR / filename)))
        self.assertEqual(edges["cli_json_and_parsers"], set())
        self.assertEqual(edges["cli_analytics_bootstrap"], {"cli_json_and_parsers"})
        self.assertEqual(edges["cli_exec_and_wave_spec"], {"cli_json_and_parsers"})
        self.assertEqual(
            edges["cli_analytics_report"],
            {"cli_json_and_parsers", "cli_analytics_bootstrap"})
        self.assertEqual(len(edges), 4)

    def test_exact_fifteen_double_dot_in_function_imports(self) -> None:
        actual: list[tuple[str, int, str]] = []
        for filename in _NEW_MODULES:
            actual.extend(_in_function_imports(INTERFACES_DIR / filename))
        self.assertEqual(len(actual), 15)
        self.assertTrue(all(level == 2 for _name, level, _target in actual), actual)
        self.assertEqual(
            _in_function_imports(INTERFACES_DIR / "cli_analytics_bootstrap.py"),
            _EXPECTED_BOOTSTRAP_LATE_IMPORTS)
        self.assertEqual(
            _in_function_imports(INTERFACES_DIR / "cli_analytics_report.py"),
            _EXPECTED_REPORT_LATE_IMPORTS)
        level_one = [item for item in actual if item[1] == 1]
        self.assertEqual(level_one, [])

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        assertions = "\n".join(_subprocess_identity_assertions())
        module_keys = sorted(_NEW_MODULES)
        first = (
            "import " + ", ".join(
                f"synodx.interfaces.{key[:-3]}" for key in module_keys)
            + ", synodx.cli_commands"
        )
        second = (
            "import synodx.cli_commands\n"
            + "\n".join(f"import synodx.interfaces.{key[:-3]}" for key in module_keys)
        )
        for order in (first, second):
            with self.subTest(order=order[:60]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + assertions],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_architecture_aligned_and_size_gate_ok(self) -> None:
        arch = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(arch["aligned"], arch.get("dependency_violations"))
        bloat = code_size_and_bloat_gate.audit_python_size_and_bloat(REPO_ROOT)
        self.assertTrue(bloat["ok"], bloat.get("violations"))


class CliCommandsDecompositionBehaviorTests(unittest.TestCase):
    def test_l2_trial_and_rollback_resolve_real_double_dot_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = root / "trial.json"
            spec_path.write_text(
                json.dumps(_trial_spec_payload()), encoding="utf-8")
            trial_args = SimpleNamespace(
                project_root=root, l2_trial=spec_path, as_json=True,
                format="json", output=None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_commands._analytics_l2_trial(trial_args)
            self.assertEqual(code, 0, out.getvalue())
            started = json.loads(out.getvalue())
            self.assertTrue(started["ok"])
            self.assertEqual(started["trial"]["trial_id"], "trial-cli-1")
            self.assertEqual(started["trial"]["status"], "active")

            rollback_args = SimpleNamespace(
                project_root=root, l2_rollback="trial-cli-1",
                reason="demo_rollback", as_json=True, format="json", output=None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_commands._analytics_l2_rollback(rollback_args)
            self.assertEqual(code, 0, out.getvalue())
            rolled = json.loads(out.getvalue())
            self.assertTrue(rolled["ok"])
            self.assertEqual(rolled["status"], "rolled_back")
            self.assertEqual(
                rolled["baseline_snapshot"],
                {"pool_usage_weights": {"pool-a": 1.0}})

    def test_l2_trial_invalid_spec_resolves_policy_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = root / "bad-trial.json"
            spec_path.write_text(json.dumps({}), encoding="utf-8")
            args = SimpleNamespace(
                project_root=root, l2_trial=spec_path, as_json=True,
                format="json", output=None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_commands._analytics_l2_trial(args)
            self.assertEqual(code, 2, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error_code"], "invalid_l2_trial_spec")

    def test_emit_json_patch_penetrates_watched_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                backend_pool=None, cmd=["--", "unused"], cwd=Path(tmp),
                no_scratch_cwd=False, idle_timeout=1.0, wall_timeout=2.0,
                protected_path=[], completion_artifact=None,
                liveness_mode="stdout_stream")
            fake_result = {
                "status": "completed", "returncode": 0,
                "stdout_bytes": b"ok", "stderr_bytes": b"", "elapsed_sec": 0.1,
            }
            with mock.patch.object(
                    cli_commands, "run_watched_headless_subprocess",
                    return_value=dict(fake_result)), \
                    mock.patch.object(cli_commands, "_emit_json") as emit:
                code = cli_commands._watched_exec(args)
            self.assertEqual(code, 0)
            emit.assert_called_once()
            emitted = emit.call_args.args[0]
            self.assertEqual(emitted["stdout"], "ok")
            self.assertEqual(emitted["stderr"], "")
            self.assertEqual(emitted["status"], "completed")


if __name__ == "__main__":
    unittest.main()
