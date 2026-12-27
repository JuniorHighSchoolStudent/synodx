"""Decomposition contract tests for WP-P3S8-2 dispatch_probe orchestration split."""

from __future__ import annotations

import ast
import builtins
import os
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_probe
from synodx.arch_layer_catalog import (
    _import_targets as catalog_targets,
    audit_architecture_catalog_and_imports,
)
from synodx.capability_evidence_ledger import record_evidence
from synodx.dispatch_executor_profile import (
    match_executor_profile,
    non_interactive_capability,
)
from synodx.mobile_task_executor import run_declarative_executor
from synodx.orchestration import (
    probe_pythonpath,
    probe_readonly_repo,
    probe_write_loopback,
)
from synodx.process_env_policy import fold_env_key as real_fold_env_key

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "synodx"
ORCH_DIR = PKG_DIR / "orchestration"
DISPATCH_PROBE_PATH = PKG_DIR / "dispatch_probe.py"
TEST_PATH = Path(__file__).resolve()
MODULEDEFS = (
    ("probe_pythonpath", probe_pythonpath, ORCH_DIR / "probe_pythonpath.py"),
    ("probe_readonly_repo", probe_readonly_repo, ORCH_DIR / "probe_readonly_repo.py"),
    ("probe_write_loopback", probe_write_loopback, ORCH_DIR / "probe_write_loopback.py"),
)
MODULE_PATHS = {name: path for name, _module, path in MODULEDEFS}
MODULES = {name: module for name, module, _path in MODULEDEFS}
FORBIDDEN_GOD_MODULES = (
    "dispatch_probe", "mobile_task_executor", "dispatch_seats", "dispatch_audit_wave",
)
EXPECTED_INTRA_LAYER_DEPS = {
    "probe_pythonpath": set(),
    "probe_readonly_repo": set(),
    "probe_write_loopback": {"probe_readonly_repo"},
}
NON_IMPL_SYMBOLS = {
    "probe_pythonpath": (
        "_PYTHON_EXE_SUFFIX_RE", "_PYTHON_NAME_RE", "_PY_VERSION_RE",
        "_TERMINATING_PY_FLAGS", "_PY_SINGLE_ARG_FLAGS", "_PY_NO_ARG_CHARS",
        "_strip_python_exe_suffix", "_is_python_executable",
        "_is_synodx_module_argv", "_accepts_keyword",
    ),
    "probe_readonly_repo": (
        "_PROBE_MARKER", "_PROBE_REPLY", "_READONLY_PROMPT", "_PROBE_TOKEN_RE",
        "_EMBEDDED_TOKEN_RE", "_NEGATION_RE", "_CJK_NEGATION_TOKENS",
        "_APOSTROPHE_CHARS", "_ECHO_PHRASES", "_normalize_reply",
        "_readonly_reply_valid", "_dir_bytes_map", "_flag_arg",
        "_write_denial_proven", "_readonly_repo_prompt",
        "_sync_project_probe_invalidation",
    ),
    "probe_write_loopback": (
        "_WRITE_PROMPT", "_LoopbackCommandServer", "_cmd_check_script",
    ),
}
NATIVE_SYMBOLS = (
    "DEFAULT_RETEST_REASONS", "REFRESH_STALE_REASONS", "_LEDGER_LOCK",
    "retest_reasons", "_mode_profile_allowed", "_capture_probe_snapshot",
    "_ttl_seconds", "_run", "_probe_result", "_semantic_failure", "probe_one",
    "_probe_row", "_pool_semaphores", "_guarded_probe", "probe_items",
    "_with_probe_pythonpath", "_readonly_repo_probe", "_readonly_probe",
    "_auto_approve_write_probe", "_write_probe",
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
    targets: set[str] = set()
    tree = _tree(path)
    package_parts = ("synodx", "orchestration")
    for node in ast.walk(tree):
        targets.update(catalog_targets(node, package_parts))
    return targets


def _intra_layer_deps(path: Path) -> set[str]:
    prefix = "synodx.orchestration."
    own = path.stem
    deps: set[str] = set()
    for target in _import_targets(path):
        if target.startswith(prefix):
            head = target[len(prefix):].split(".", 1)[0]
            if head and head != own:
                deps.add(head)
    return deps


def _has_cycle(graph: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        if any(visit(dep) for dep in graph.get(node, set())):
            return True
        visiting.discard(node)
        visited.add(node)
        return False

    return any(visit(node) for node in graph)


def _subprocess_script(first_import: str) -> str:
    lines = ["import importlib", f"importlib.import_module({first_import!r})"]
    lines.extend([
        "import synodx.dispatch_probe as dp",
        "import synodx.orchestration.probe_pythonpath as pp",
        "import synodx.orchestration.probe_readonly_repo as ro",
        "import synodx.orchestration.probe_write_loopback as wr",
        "for name in " + repr(NON_IMPL_SYMBOLS["probe_pythonpath"]) + ":",
        "    assert getattr(dp, name) is getattr(pp, name), name",
        "for name in " + repr(NON_IMPL_SYMBOLS["probe_readonly_repo"]) + ":",
        "    assert getattr(dp, name) is getattr(ro, name), name",
        "for name in " + repr(NON_IMPL_SYMBOLS["probe_write_loopback"]) + ":",
        "    assert getattr(dp, name) is getattr(wr, name), name",
        "assert dp._LoopbackCommandServer is wr._LoopbackCommandServer",
        "assert dp._with_probe_pythonpath.__module__ == 'synodx.dispatch_probe'",
        "assert dp._write_probe.__module__ == 'synodx.dispatch_probe'",
    ])
    return "\n".join(lines)


class DispatchProbeDecompositionStaticTests(unittest.TestCase):
    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(DISPATCH_PROBE_PATH.read_text(encoding="utf-8").splitlines()), 280)
        for name, module_path in MODULE_PATHS.items():
            self.assertLessEqual(len(module_path.read_text(encoding="utf-8").splitlines()),
                                 380, name)
        for path in (DISPATCH_PROBE_PATH, *MODULE_PATHS.values(), TEST_PATH):
            for fn_name, lines in _function_spans(path):
                self.assertLessEqual(lines, 100, f"{path.name}:{fn_name} {lines}")

    def test_no_trailing_whitespace_and_single_eof_newline(self) -> None:
        paths = (DISPATCH_PROBE_PATH, *MODULE_PATHS.values(), TEST_PATH)
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertFalse(
                any(line.rstrip() != line for line in text.splitlines()), path.name)
            self.assertTrue(text.endswith("\n"), path.name)
            self.assertFalse(text.endswith("\n\n"), path.name)

    def test_zero_forbidden_imports_and_intra_layer_dag(self) -> None:
        for path in MODULE_PATHS.values():
            targets = _import_targets(path)
            for god in FORBIDDEN_GOD_MODULES:
                fqn = f"synodx.{god}"
                hits = {t for t in targets if t == fqn or t.startswith(fqn + ".")}
                self.assertEqual(hits, set(), f"{path.name}: {god}")
        graph = {name: _intra_layer_deps(path) for name, path in MODULE_PATHS.items()}
        self.assertEqual(graph, EXPECTED_INTRA_LAYER_DEPS)
        self.assertFalse(_has_cycle(graph))

    def test_symtable_zero_undefined_globals(self) -> None:
        builtin_names = set(dir(builtins)) | {
            "__name__", "__file__", "__doc__", "__package__", "__spec__",
            "__builtins__", "__annotations__",
        }
        for path in (DISPATCH_PROBE_PATH, *MODULE_PATHS.values()):
            source = path.read_text(encoding="utf-8")
            table = symtable.symtable(source, str(path), "exec")
            module_bound = set(builtin_names)
            for sym in table.get_symbols():
                if sym.is_assigned() or sym.is_imported() or sym.is_namespace():
                    module_bound.add(sym.get_name())
            missing: list[str] = []

            def collect(current, sink: list[str]) -> None:
                for sym in current.get_symbols():
                    if not sym.is_referenced():
                        continue
                    if (sym.is_local() or sym.is_parameter()
                            or sym.is_free() or sym.is_imported()):
                        continue
                    if sym.get_name() not in module_bound:
                        sink.append(f"{current.get_name()}:{sym.get_name()}")
                for child in current.get_children():
                    collect(child, sink)

            collect(table, missing)
            self.assertEqual(missing, [], f"{path.name} undefined globals")

    def test_reexports_native_anchors_and_facades(self) -> None:
        for module_name, symbols in NON_IMPL_SYMBOLS.items():
            owner = MODULES[module_name]
            for symbol in symbols:
                self.assertTrue(hasattr(owner, symbol), f"{module_name}:{symbol}")
                self.assertIs(getattr(dispatch_probe, symbol), getattr(owner, symbol), symbol)
        for symbol in NATIVE_SYMBOLS:
            self.assertIn(symbol, dispatch_probe.__dict__, symbol)
            value = dispatch_probe.__dict__[symbol]
            if callable(value):
                self.assertEqual(value.__module__, "synodx.dispatch_probe", symbol)
        self.assertIs(dispatch_probe.match_executor_profile, match_executor_profile)
        self.assertIs(dispatch_probe.fold_env_key, real_fold_env_key)
        self.assertIs(dispatch_probe.run_declarative_executor, run_declarative_executor)
        self.assertIs(dispatch_probe.non_interactive_capability, non_interactive_capability)
        self.assertIs(dispatch_probe.record_evidence, record_evidence)
        for facade in (
                "_with_probe_pythonpath", "_readonly_repo_probe", "_readonly_probe",
                "_auto_approve_write_probe", "_write_probe"):
            self.assertEqual(
                getattr(dispatch_probe, facade).__module__, "synodx.dispatch_probe", facade)

    def test_parents2_repo_root_fidelity_in_probe_pythonpath(self) -> None:
        source = MODULE_PATHS["probe_pythonpath"].read_text(encoding="utf-8")
        self.assertIn("Path(__file__).resolve().parents[2]", source)
        self.assertEqual(
            Path(probe_pythonpath.__file__).resolve().parents[2], REPO_ROOT)
        entry = {"argv_template": [sys.executable, "-m", "synodx", "acp-exec"]}
        with mock.patch.dict(os.environ, {}, clear=True):
            via_facade = dispatch_probe._with_probe_pythonpath(entry)
            direct = probe_pythonpath._with_probe_pythonpath_impl(entry)
        for result in (via_facade, direct):
            self.assertEqual(
                result["env"]["PYTHONPATH"].split(os.pathsep)[0], str(REPO_ROOT))
            self.assertEqual(result["env"]["PYTHONDONTWRITEBYTECODE"], "1")

    def test_l4_architecture_catalog_membership(self) -> None:
        audit = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(audit["aligned"])
        self.assertEqual(audit["unmapped_modules"], [])
        self.assertEqual(audit["dependency_violations"], [])
        layer4 = next(layer for layer in audit["layers"]
                      if layer["layer_id"] == "4_pipeline_dag_and_execution")
        for name in MODULE_PATHS:
            self.assertIn(f"synodx/orchestration/{name}.py", layer4["modules"])

    def test_bidirectional_fresh_subprocess_imports(self) -> None:
        for first_import in (
                "synodx.dispatch_probe",
                "synodx.orchestration.probe_pythonpath",
                "synodx.orchestration.probe_readonly_repo",
                "synodx.orchestration.probe_write_loopback",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _subprocess_script(first_import)],
                cwd=str(REPO_ROOT), capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{first_import}: {proc.stderr}")


class DispatchProbeDecompositionPatchPenetrationTests(unittest.TestCase):
    def _ask_entry(self, tool_access: str) -> dict:
        return {
            "pool": "pool-a", "model_id": "model-a", "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [
                sys.executable, "-m", "synodx", "acp-exec",
                "--permission-policy", "allow_readonly",
            ],
            "stdin_mode": "none", "output_mode": "acp_envelope",
            "capability_boundary": {"tool_access": tool_access},
        }

    def _write_entry(self) -> dict:
        return {
            "pool": "pool-w", "model_id": "model-w", "modes": ["work"],
            "declared_readonly": False,
            "argv_template": [sys.executable, "executor.py", "--always-approve"],
            "stdin_mode": "prompt",
            "capability_boundary": {"work_approval_mode": "auto_approve"},
        }

    def test_fold_env_key_patch_penetrates_with_call_count(self) -> None:
        calls: list[str] = []

        def counting_fold(key, *args, **kwargs):
            calls.append(key)
            return real_fold_env_key(key, *args, **kwargs)

        entry = {"argv_template": [sys.executable, "-m", "synodx", "acp-exec"]}
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(dispatch_probe, "fold_env_key",
                                  side_effect=counting_fold) as patched:
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertGreaterEqual(patched.call_count, 2)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(
            result["env"]["PYTHONPATH"].split(os.pathsep)[0], str(REPO_ROOT))

    def test_capture_snapshot_patch_penetrates_readonly_repo(self) -> None:
        entry = self._ask_entry("readonly_repo")
        snapshots = [{"ok": True, "is_git": False, "entries": {}},
                     {"ok": True, "is_git": False, "entries": {}}]
        outcome = {"ok": True, "reply_text": "NO-CANARY", "denied_mutating_tool_calls": 1}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(dispatch_probe, "_capture_probe_snapshot",
                                   side_effect=snapshots) as snap, \
                    mock.patch.object(dispatch_probe, "_run",
                                      return_value=outcome) as run:
                result, got_outcome = dispatch_probe._readonly_repo_probe(
                    entry, {}, root, {}, now_ts=10)
        self.assertEqual(snap.call_count, 2)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(snap.call_args_list[0].args, (root,))
        self.assertEqual(result["tool_access"], "readonly_repo")
        self.assertIs(got_outcome, outcome)

    def test_semantic_failure_patch_penetrates_readonly_probe(self) -> None:
        entry = self._ask_entry("none")
        outcome = {"ok": True, "reply_text": "PROBE-OK"}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(dispatch_probe, "_run",
                                   return_value=outcome) as run, \
                    mock.patch.object(dispatch_probe, "_semantic_failure",
                                      return_value=None) as semantic:
                result, got_outcome = dispatch_probe._readonly_probe(
                    entry, Path(tmp), {}, now_ts=11)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(semantic.call_count, 1)
        self.assertEqual(run.call_args.args[1], dispatch_probe._READONLY_PROMPT)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["tool_access"], "none")
        self.assertIs(got_outcome, outcome)

    def test_loopback_server_patch_penetrates_write_probe_with_counts(self) -> None:
        created: list = []

        class CapturingServer:
            def __init__(self, client_nonce: str, server_ack_token: str):
                self.client_nonce = client_nonce
                self.server_ack_token = server_ack_token
                self.port = 1
                self.cmd_exec_proven = True
                self.close_count = 0
                created.append(self)

            def close(self) -> None:
                self.close_count += 1

        entry = self._write_entry()

        def fake_run(entry_arg, prompt, ws_dir, policy, **kwargs):
            del entry_arg, policy, kwargs
            artifact = prompt.rsplit(dispatch_probe._PROBE_MARKER, 1)[1].strip()
            Path(artifact).write_text("PROBE-OK", encoding="utf-8")
            (Path(ws_dir) / "cmd-probe.txt").write_text(
                created[0].server_ack_token, encoding="utf-8")
            return {"ok": True, "reply_text": "PROBE-OK"}

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(dispatch_probe, "_LoopbackCommandServer",
                                  CapturingServer), \
                mock.patch.object(dispatch_probe, "_run",
                                  side_effect=fake_run) as run:
            result, _outcome = dispatch_probe._write_probe(entry, Path(tmp), {})
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].close_count, 1)
        self.assertEqual(run.call_count, 1)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["failure_reason"])


if __name__ == "__main__":
    unittest.main()
