"""Decomposition contract tests for WP-P3S5-4 (dispatch_wave facade slim)."""

from __future__ import annotations

import argparse
import ast
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx import dispatch_command as dc
from synodx import dispatch_seats as ds
from synodx import dispatch_wave as dw
from synodx import mobile_task_executor_render as mte
from synodx.interfaces import (
    dispatch_wave_policy as pol,
    dispatch_wave_validation as val,
    dispatch_wave_worker as wrk,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERFACES_DIR = REPO_ROOT / "synodx" / "interfaces"
MAIN_PATH = REPO_ROOT / "synodx" / "dispatch_wave.py"
MODULE_LINE_CAP = 380
MAIN_LINE_CAP = 230
FUNC_LINE_CAP = 100

_NEW_MODULES = {
    "dispatch_wave_validation.py": val,
    "dispatch_wave_policy.py": pol,
    "dispatch_wave_worker.py": wrk,
}
_MOVED_SYMBOLS = {
    val: (
        "WaveConfigDrift", "_WAVE_LOCK_ATTR", "_WaveLockGuard", "wave_lock",
        "_REQUIRED_STAGE_FIELDS", "_REQUIRED_ARG_ATTRS", "_sha256_file",
        "_sha256_text", "_is_full_commit", "_is_epoch_seconds",
        "_git_head_commit", "_atomic_write_new_json",
        "_resolve_wave_stage_write_set", "_validate_task_and_policy",
        "_validate_wave_inputs", "guard_launch",
    ),
    pol: (
        "_PreparedWavePolicy", "_strip_engine_owned_kwargs", "_executors_digest",
        "_candidates_digest", "_effective_policy_digest",
        "_validate_prepared_policy_snapshot", "_cooldown_pair_keys",
        "_filter_cooled_candidates", "_build_prepared_wave_policy",
        "prepare_dispatch_wave",
    ),
    wrk: (
        "_av_verification_ok", "_receipt_matches_claim", "_can_release",
        "_is_trusted_unstarted_claim_mismatch", "_run_stage_worker",
        "_run_dispatch_wave_locked", "run_dispatch_wave",
    ),
}
_FACADE_ALL = [
    "WaveConfigDrift", "apply_occupancy", "guard_launch",
    "prepare_dispatch_wave", "run_dispatch_wave", "wave_lock",
]
_EXPECTED_LATE_IMPORTS = sorted([
    ("_git_head_commit", 2, "mobile_task_executor_render"),
    ("_atomic_write_new_json", 2, "dispatch_prompt"),
    ("_validate_task_and_policy", 2, "plan_cross_review_engine"),
    ("_validate_wave_inputs", 2, "dispatch_command"),
    ("guard_launch", 2, "dispatch_command"),
    ("_strip_engine_owned_kwargs", 2, "business_dag_orchestrator"),
    ("_validate_prepared_policy_snapshot", 2, "dispatch_command"),
    ("prepare_dispatch_wave", 2, "dispatch_command"),
    ("prepare_dispatch_wave", 2, "dispatch_seats"),
    ("prepare_dispatch_wave", 2, "dispatch_analytics"),
    ("prepare_dispatch_wave", 2, "dispatch_seats"),
    ("_run_dispatch_wave_locked", 2, "dispatch_command"),
    ("_run_stage_worker", 2, "dispatch_command"),
])


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _late_imports(path: Path) -> list[tuple[str, int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int, str]] = []
    for top in tree.body:
        if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(top):
            if not isinstance(node, ast.ImportFrom):
                continue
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


class DispatchWaveDecompositionStructureTests(unittest.TestCase):
    def test_file_and_function_line_limits(self) -> None:
        for filename in _NEW_MODULES:
            path = INTERFACES_DIR / filename
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MODULE_LINE_CAP, f"{filename} exceeds {MODULE_LINE_CAP}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_LINE_CAP, f"{filename}:{name} exceeds {FUNC_LINE_CAP}L")
        main_lines = len(MAIN_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(main_lines, MAIN_LINE_CAP, f"dispatch_wave.py exceeds {MAIN_LINE_CAP}L")

    def test_facade_symbol_snapshot_count_and_identity(self) -> None:
        self.assertEqual(dw.__all__, _FACADE_ALL)
        moved_total = sum(len(symbols) for symbols in _MOVED_SYMBOLS.values())
        self.assertEqual(moved_total, 33)
        self.assertEqual(1 + 1 + 1 + moved_total, 36)
        self.assertIs(dw._ACTIVE_CLAIM_CTX, ds._ACTIVE_CLAIM_CTX)
        self.assertIs(dw.apply_occupancy, ds.apply_occupancy)
        for module, symbols in _MOVED_SYMBOLS.items():
            for symbol in symbols:
                self.assertIs(getattr(dw, symbol), getattr(module, symbol), symbol)
        self.assertIs(dw.WaveConfigDrift, val.WaveConfigDrift)
        self.assertIs(dw._WaveLockGuard, val._WaveLockGuard)
        self.assertIs(dw.wave_lock, val.wave_lock)

    def test_ast_no_source_backref_and_same_layer_acyclic(self) -> None:
        stems = {filename[:-3] for filename in _NEW_MODULES}
        edges: dict[str, set[str]] = {}
        for filename in _NEW_MODULES:
            path = INTERFACES_DIR / filename
            for level, module, names in _all_import_refs(path):
                self.assertNotEqual(module, "dispatch_wave", f"{filename} back-references source")
                self.assertNotEqual(module, "synodx.dispatch_wave", filename)
                if module == "":
                    self.assertNotIn("dispatch_wave", names, filename)
            refs = _all_import_refs(path)
            edges[filename[:-3]] = {
                stem for stem in stems if stem != filename[:-3]
                and any(f".{stem}" in module or module == stem for _lvl, module, _n in refs)
            }
        seen: set[str] = set()
        visiting: set[str] = set()

        def visit(node: str) -> None:
            if node in visiting:
                raise AssertionError(f"same-layer cycle at {node}")
            if node in seen:
                return
            visiting.add(node)
            for dep in edges[node]:
                visit(dep)
            visiting.remove(node)
            seen.add(node)

        for stem in edges:
            visit(stem)
        self.assertNotIn("dispatch_wave_policy", edges["dispatch_wave_validation"])
        self.assertNotIn("dispatch_wave_worker", edges["dispatch_wave_validation"])
        self.assertIn("dispatch_wave_validation", edges["dispatch_wave_policy"])
        self.assertIn("dispatch_wave_validation", edges["dispatch_wave_worker"])
        self.assertIn("dispatch_wave_policy", edges["dispatch_wave_worker"])

    def test_all_thirteen_late_imports_are_double_dot(self) -> None:
        actual: list[tuple[str, int, str]] = []
        for filename in _NEW_MODULES:
            actual.extend(_late_imports(INTERFACES_DIR / filename))
        actual.sort()
        self.assertEqual(len(actual), 13)
        self.assertTrue(all(level == 2 for _name, level, _target in actual))
        self.assertEqual(actual, _EXPECTED_LATE_IMPORTS)

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        assertions: list[str] = [
            "assert synodx.dispatch_wave._ACTIVE_CLAIM_CTX is "
            "synodx.dispatch_seats._ACTIVE_CLAIM_CTX",
            "assert synodx.dispatch_wave.apply_occupancy is "
            "synodx.dispatch_seats.apply_occupancy",
        ]
        for mod_key, module in _NEW_MODULES.items():
            stem = mod_key[:-3]
            for symbol in _MOVED_SYMBOLS[module]:
                assertions.append(
                    f"assert synodx.dispatch_wave.{symbol} is synodx.interfaces.{stem}.{symbol}"
                )
        first = (
            "import synodx.interfaces.dispatch_wave_validation, "
            "synodx.interfaces.dispatch_wave_policy, "
            "synodx.interfaces.dispatch_wave_worker, synodx.dispatch_wave"
        )
        second = (
            "import synodx.dispatch_wave\n"
            "import synodx.interfaces.dispatch_wave_validation\n"
            "import synodx.interfaces.dispatch_wave_policy\n"
            "import synodx.interfaces.dispatch_wave_worker"
        )
        for order in (first, second):
            with self.subTest(order=order[:56]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + "\n".join(assertions)],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class DispatchWaveDecompositionPatchPenetrationTests(unittest.TestCase):
    def test_git_head_commit_sees_patched_git_text(self) -> None:
        with mock.patch.object(mte, "_git_text", return_value="A" * 40) as patched:
            self.assertEqual(val._git_head_commit(Path(".")), "a" * 40)
        patched.assert_called_once()
        with mock.patch.object(mte, "_git_text", return_value="not-a-commit"):
            self.assertIsNone(val._git_head_commit(Path(".")))

    def test_validate_task_and_policy_sees_patched_plan_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / "task.md"
            task.write_text("prompt body", encoding="utf-8")
            args = SimpleNamespace(
                task_file=str(task), project_root=str(root), work_workspace=str(root),
                plan_approval_receipt="receipt.json", plan_id="plan-1",
                plan_anchor_digest="a" * 64,
            )
            stage_meta = {
                "worktree_root": str(root),
                "input_digest": hashlib.sha256(b"prompt body").hexdigest(),
                "policy_digest": "d" * 64,
                "write_set": [],
            }
            with mock.patch.object(dc, "_config_view_for_args", return_value={"effective": {}}), \
                    mock.patch.object(dc, "compute_effective_governance_policy_digest",
                                      return_value="d" * 64), \
                    mock.patch.object(val, "_resolve_wave_stage_write_set", return_value=[]), \
                    mock.patch("synodx.plan_cross_review_engine.check_plan_approval_gate",
                               return_value={"ok": True}) as gate:
                result = val._validate_task_and_policy("s1", stage_meta, args, dc)
                gate.assert_called_once_with(
                    receipt_path="receipt.json", plan_id="plan-1",
                    expected_plan_sha256="a" * 64,
                )
            self.assertEqual(result, (task.resolve(), root.resolve(),
                                      stage_meta["input_digest"]))

    def test_stage_worker_sees_patched_dispatch_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(
                receipt=str(root / "receipt.json"), output=str(root / "out.json"),
                work_workspace=str(root),
            )
            item = {
                "claim": {"claim_id": "c1", "epoch": 1},
                "exec_role": "EXEC-E1",
                "exec_profile": {"profile_id": "prof-1"},
            }
            orch = SimpleNamespace()
            with mock.patch.object(dc, "_dispatch", return_value=(None, 7)) as patched:
                outcome = wrk._run_stage_worker(orch, "s1", args, item)
            patched.assert_called_once()
            self.assertEqual(outcome["sid"], "s1")
            self.assertEqual(outcome["code"], 7)
            self.assertFalse(outcome["verified"])
            self.assertFalse(outcome["releasable"])


if __name__ == "__main__":
    unittest.main()
