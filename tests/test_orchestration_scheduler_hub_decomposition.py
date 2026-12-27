"""Decomposition contract tests for WP-P3S7-3 unified scheduler hub."""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import unified_scheduler_hub as hub_module
from synodx.orchestration import (
    scheduler_hub_helpers as helpers,
    scheduler_hub_rotation as rotation,
)
from synodx.unified_scheduler_hub import UnifiedSchedulerHub

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "synodx"
ORCH_DIR = PKG_DIR / "orchestration"
HUB_PATH = PKG_DIR / "unified_scheduler_hub.py"
HELPERS_PATH = ORCH_DIR / "scheduler_hub_helpers.py"
ROTATION_PATH = ORCH_DIR / "scheduler_hub_rotation.py"
TEST_PATH = Path(__file__).resolve()

HELPER_SYMBOLS = (
    "HUB_SCHEMA", "DEFAULT_POOL_LIMIT", "DEFAULT_MAX_PROJECTS",
    "_LEASE_ERRORS", "_PRIORITY_POLICY_KEYS", "_LEDGER_IDENTITY_ERROR_CODES",
    "_TRANSIENT_ROTATION_LATCHES", "_extract_priority_policy",
    "_read_json_object", "_persisted_lease_epoch", "_has_persisted_lease_files",
    "_raw_priority_policy", "_normalize_priority_policy", "_PRIORITY_ALIASES",
    "_priority_item", "_session_ledger_path", "_Project",
)
ROTATION_METHODS = (
    "_latch_rotation_failure", "_clear_rotation_latch",
    "_reconcile_project_rotations", "rotation_decision", "_rotation_decide",
    "_context_ratio", "_rotation_session", "_rotation_turns",
    "_prepare_rotation_project", "_prepare_rotation_checkpoint",
    "_rotation_candidate", "_prepare_auto_rotations_phase_a",
    "_rotation_proof", "_rotation_commit", "_rotation_stop_failed",
    "_rotation_commit_proven", "_rotation_retry_nonce",
)
SLICE7_SOURCE_GOD_FILES = (
    "unified_scheduler_hub", "trace_lane_registry", "dispatch_command",
    "dispatch_analytics", "dashboard_session_routes",
    "dashboard_control_center_routes",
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
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            targets.add(node.module or "")
            targets.update(alias.name for alias in node.names)
    return targets


def _imported_from_names(path: Path, suffix: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_tree(path)):
        if not isinstance(node, ast.ImportFrom):
            continue
        if (node.module or "").endswith(suffix):
            names.update(alias.name for alias in node.names)
    return names


def _probe_script(first_import: str) -> str:
    return (
        "import importlib\n"
        f"importlib.import_module({first_import!r})\n"
        "import synodx.unified_scheduler_hub as hub\n"
        "import synodx.orchestration.scheduler_hub_helpers as helpers\n"
        "import synodx.orchestration.scheduler_hub_rotation as rotation\n"
        "assert issubclass(hub.UnifiedSchedulerHub, rotation.SchedulerHubRotationMixin)\n"
        f"for name in {HELPER_SYMBOLS!r}:\n"
        "    assert getattr(hub, name) is getattr(helpers, name), name\n"
        f"for name in {ROTATION_METHODS!r}:\n"
        "    assert hasattr(rotation.SchedulerHubRotationMixin, name), name\n"
    )


class SchedulerHubDecompositionStaticTests(unittest.TestCase):
    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(HUB_PATH.read_text(encoding="utf-8").splitlines()), 520)
        self.assertLessEqual(len(HELPERS_PATH.read_text(encoding="utf-8").splitlines()), 380)
        self.assertLessEqual(len(ROTATION_PATH.read_text(encoding="utf-8").splitlines()), 380)
        for path in (HUB_PATH, HELPERS_PATH, ROTATION_PATH, TEST_PATH):
            for name, lines in _function_spans(path):
                self.assertLessEqual(lines, 100, f"{path.name}:{name} {lines}")

    def test_helper_reexports_are_identity_identical(self) -> None:
        self.assertEqual(len(HELPER_SYMBOLS), 17)
        self.assertEqual(len(set(HELPER_SYMBOLS)), 17)
        for name in HELPER_SYMBOLS:
            self.assertTrue(hasattr(helpers, name), f"helpers:{name}")
            self.assertTrue(hasattr(hub_module, name), f"hub:{name}")
            self.assertIs(getattr(hub_module, name), getattr(helpers, name), name)
            owner = getattr(helpers, name)
            if hasattr(owner, "__module__"):
                self.assertEqual(owner.__module__, helpers.__name__, name)

    def test_rotation_mixin_owns_all_17_methods(self) -> None:
        self.assertEqual(len(ROTATION_METHODS), 17)
        self.assertEqual(len(set(ROTATION_METHODS)), 17)
        self.assertTrue(issubclass(UnifiedSchedulerHub, rotation.SchedulerHubRotationMixin))
        for name in ROTATION_METHODS:
            self.assertTrue(hasattr(rotation.SchedulerHubRotationMixin, name), name)
            self.assertNotIn(name, UnifiedSchedulerHub.__dict__, name)

    def test_effective_remains_native_and_imports_contract(self) -> None:
        tree = _tree(HUB_PATH)
        hub_class = next(
            node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "UnifiedSchedulerHub")
        methods = {
            node.name for node in hub_class.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn("_effective", methods)
        hub_priority = _imported_from_names(HUB_PATH, "scheduler_priority_queue")
        self.assertTrue({"SchedulerPriorityQueueError", "rank_scheduler_queue"} <= hub_priority)
        helper_priority = _imported_from_names(HELPERS_PATH, "scheduler_priority_queue")
        self.assertTrue({"SchedulerPriorityQueueError", "normalize_priority_queue_policy"}
                        <= helper_priority)


class SchedulerHubDecompositionImportTests(unittest.TestCase):
    def test_zero_source_back_references_and_helpers_dag_direction(self) -> None:
        for path in (HELPERS_PATH, ROTATION_PATH):
            targets = _import_targets(path)
            for god_file in SLICE7_SOURCE_GOD_FILES:
                self.assertNotIn(god_file, targets, f"{path.name}:{god_file}")
        helper_targets = _import_targets(HELPERS_PATH)
        self.assertNotIn("scheduler_hub_rotation", helper_targets)
        rotation_targets = _import_targets(ROTATION_PATH)
        self.assertIn("scheduler_hub_helpers", rotation_targets)

    def test_zero_process_tree_stop_proof_imports_across_three_files(self) -> None:
        for path in (HUB_PATH, HELPERS_PATH, ROTATION_PATH):
            targets = _import_targets(path)
            self.assertFalse(
                any("process_tree_stop_proof" in target for target in targets),
                path.name)
            self.assertNotIn("process_tree_stop_proof",
                             path.read_text(encoding="utf-8"), path.name)


class SchedulerHubDecompositionDynamicTests(unittest.TestCase):
    def test_bidirectional_fresh_subprocess_imports(self) -> None:
        for first in (
            "synodx.unified_scheduler_hub",
            "synodx.orchestration.scheduler_hub_helpers",
            "synodx.orchestration.scheduler_hub_rotation",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _probe_script(first)],
                cwd=str(REPO_ROOT), capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{first}: {proc.stderr}")

    def test_load_effective_config_patch_penetrates_effective(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = UnifiedSchedulerHub(Path(tmp), project_entries=[])
            effective = {"scheduler_routing": {"max_concurrent_projects": 7}}
            with mock.patch.object(
                    hub_module, "load_effective_config",
                    return_value={"effective": effective}) as loader:
                self.assertEqual(hub._effective(), effective)
            loader.assert_called_once()
            self.assertEqual(UnifiedSchedulerHub._effective.__module__, hub_module.__name__)

    def test_normalize_priority_policy_invalid_policy_fails_closed(self) -> None:
        expected = {"enabled": False, "aging_sec": 300, "max_aging_boost": 1}
        for raw in (["not-a-mapping"], {"unknown": True}, {"enabled": "yes"},
                    {"aging_sec": -1}, {"max_aging_boost": 1.5}):
            with self.subTest(raw=raw):
                self.assertEqual(helpers._normalize_priority_policy(raw), expected)
                self.assertEqual(hub_module._normalize_priority_policy(raw), expected)
        self.assertEqual(
            helpers._normalize_priority_policy({"enabled": True}),
            {"enabled": True, "aging_sec": 300, "max_aging_boost": 1})


if __name__ == "__main__":
    unittest.main()
