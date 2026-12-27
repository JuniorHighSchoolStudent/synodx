"""Decomposition tests for session_rotation_coordinator -> 2 L4 modules."""

from __future__ import annotations

import ast
import contextlib
import importlib
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from synodx import session_rotation_coordinator as coordinator
from synodx.orchestration import (
    session_rotation_turn_helpers as turn_helpers,
    session_rotation_validation as validation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = REPO_ROOT / "synodx" / "orchestration"
COORDINATOR_PATH = REPO_ROOT / "synodx" / "session_rotation_coordinator.py"
VALIDATION_PATH = ORCH_DIR / "session_rotation_validation.py"
TURN_HELPERS_PATH = ORCH_DIR / "session_rotation_turn_helpers.py"
TEST_PATH = Path(__file__).resolve()

COORDINATOR_OWNERS = (
    "lookup_existing_rotation_intent", "_manifest_ref", "_build_rotation_envelope",
    "_read_session_snapshot", "_record_aborted_conflict", "_mark_ledger_rotation",
    "_compensate_ledger", "_cancel_rotation_turn_if_present", "_abort_rotation",
    "_advance_stage", "_read_existing_rotation_turn",
    "_read_rotation_turn_for_completion", "_sync_rotation_preparatory",
    "reconcile_rotation_intent", "_reconcile_completed_preparatory",
    "reconcile_pending_rotations", "recover_aborted_rotation",
    "_validate_retry_nonce", "plan_and_commit_session_rotation",
    "plan_and_commit_proactive_rotation", "_plan_and_commit_rotation_impl",
)
VALIDATION_OWNERS = (
    "_ACTIVE_OLD_STATUSES", "SessionRotationError", "_normalize_worktree",
    "_verify_intent_ledger_path", "_verify_injected_stop_proof",
    "_expected_attempt_id", "_old_session_is_active", "_prepare_checkpoint",
    "_is_confirmed_ledger_compensation", "_validate_old_session",
    "_derive_rotation_id", "_deterministic_ids", "_build_intent_record",
    "_stage_metadata", "_aborted_metadata", "_wrap_store_error", "_conflict_reason",
)
TURN_HELPERS_OWNERS = (
    "_new_session_record", "_drain_conflict", "_inherit_rotation_links",
    "_checked_enqueue_result", "_call_turn_enqueue", "_default_enqueue_rotation",
    "_verify_rotation_turn_for_completion",
)
BASELINE_SNAPSHOT = COORDINATOR_OWNERS + VALIDATION_OWNERS + TURN_HELPERS_OWNERS
MIGRATED = {
    "session_rotation_validation.py": (validation, VALIDATION_OWNERS),
    "session_rotation_turn_helpers.py": (turn_helpers, TURN_HELPERS_OWNERS),
}
HUB_SYMBOLS = (
    "SessionRotationError", "reconcile_pending_rotations",
    "plan_and_commit_proactive_rotation", "_drain_conflict",
    "_derive_rotation_id", "_verify_injected_stop_proof",
)
ALLOWED_STDLIB = {
    "__future__": {"annotations"},
    "copy": {"deepcopy"},
    "hashlib": {"sha256"},
    "inspect": {"signature", "Parameter"},
    "json": {"dumps"},
    "os": {"fspath", "normcase", "path"},
    "pathlib": {"Path"},
}
ALLOWED_EXTERNAL = {
    "session_rotation_validation.py": {
        "semantic_checkpoint_policy": {
            "SemanticCheckpointPolicyError", "normalize_semantic_checkpoint"},
        "session_intent_consumer": {"INTENT_ALLOWED_PERMISSIONS"},
        "session_thread_handoff": {
            "SessionHandoffError", "normalize_permission_set", "permission_rank"},
        "store_semantic_checkpoints": {"ProjectSemanticStoreError"},
    },
    "session_rotation_turn_helpers.py": {
        "mobile_task_turn_approval": {
            "ApprovalError", "resolve_rotation_handoff"},
        "session_intent_consumer": {"enqueue_rotation_turn"},
    },
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function_lines(path: Path) -> list[tuple[str, int, int]]:
    return [
        (node.name, node.lineno, node.end_lineno)
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_nodes(path: Path) -> list[ast.ImportFrom]:
    return [
        node for node in ast.walk(_tree(path))
        if isinstance(node, ast.ImportFrom)
    ]


def _probe_script(first_import: str) -> str:
    return (
        "import importlib\n"
        f"importlib.import_module({first_import!r})\n"
        "import synodx.session_rotation_coordinator as c\n"
        "import synodx.orchestration.session_rotation_validation as v\n"
        "import synodx.orchestration.session_rotation_turn_helpers as t\n"
        "assert c.SessionRotationError is v.SessionRotationError\n"
        "assert c._build_intent_record is v._build_intent_record\n"
        "assert c._derive_rotation_id is v._derive_rotation_id\n"
        "assert c._conflict_reason is v._conflict_reason\n"
        "assert c._drain_conflict is t._drain_conflict\n"
        "assert c._new_session_record is t._new_session_record\n"
        "assert c._default_enqueue_rotation is t._default_enqueue_rotation\n"
        "assert c._verify_rotation_turn_for_completion is t._verify_rotation_turn_for_completion\n"
    )


class DecompositionStaticTests(unittest.TestCase):
    def test_all_45_baseline_symbols_identity_snapshot(self) -> None:
        self.assertEqual(len(BASELINE_SNAPSHOT), 45)
        self.assertEqual(len(set(BASELINE_SNAPSHOT)), 45)
        defined = [
            node.name for node in _tree(COORDINATOR_PATH).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        self.assertEqual(tuple(defined), COORDINATOR_OWNERS)
        for name in COORDINATOR_OWNERS:
            obj = getattr(coordinator, name)
            self.assertEqual(obj.__module__, coordinator.__name__, name)
            for module, _ in MIGRATED.values():
                self.assertFalse(
                    hasattr(module, name), f"{name} leaked into {module.__name__}")
        for filename, (module, names) in MIGRATED.items():
            for name in names:
                self.assertTrue(hasattr(module, name), f"{filename}:{name}")
                self.assertTrue(hasattr(coordinator, name), f"coordinator:{name}")
                self.assertIs(
                    getattr(coordinator, name), getattr(module, name), name)
                self.assertEqual(
                    getattr(getattr(module, name), "__module__", module.__name__),
                    module.__name__, name)
        self.assertIs(coordinator.SessionRotationError, validation.SessionRotationError)
        self.assertTrue(issubclass(coordinator.SessionRotationError, ValueError))

    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(COORDINATOR_PATH.read_text(encoding="utf-8").splitlines()), 680)
        self.assertLessEqual(len(VALIDATION_PATH.read_text(encoding="utf-8").splitlines()), 380)
        self.assertLessEqual(len(TURN_HELPERS_PATH.read_text(encoding="utf-8").splitlines()), 380)
        for path in (COORDINATOR_PATH, VALIDATION_PATH, TURN_HELPERS_PATH, TEST_PATH):
            for name, start, end in _function_lines(path):
                self.assertLessEqual(
                    end - start + 1, 100, f"{path.name}:{name} {start}-{end}")

    def test_zero_source_back_reference_and_import_levels(self) -> None:
        for filename, (_, _) in MIGRATED.items():
            path = ORCH_DIR / filename
            for node in _import_nodes(path):
                module = node.module or ""
                self.assertNotIn("session_rotation_coordinator", module, filename)
                self.assertLessEqual(node.level, 4, f"{filename}:{module}")

    def test_import_contract_validation_no_same_layer_dependency(self) -> None:
        for node in _import_nodes(VALIDATION_PATH):
            module = node.module or ""
            names = {alias.name for alias in node.names}
            if node.level == 0:
                self.assertIn(module, ALLOWED_STDLIB, module)
                self.assertTrue(names <= ALLOWED_STDLIB[module], f"{module}:{names}")
            else:
                self.assertEqual(node.level, 2, f"validation:{module} level={node.level}")
                self.assertIn(module, ALLOWED_EXTERNAL[VALIDATION_PATH.name], module)
                allowed = ALLOWED_EXTERNAL[VALIDATION_PATH.name][module]
                self.assertTrue(names <= allowed, f"{module}:{names - allowed}")

    def test_import_contract_turn_helpers_dependencies(self) -> None:
        for node in _import_nodes(TURN_HELPERS_PATH):
            module = node.module or ""
            names = {alias.name for alias in node.names}
            if node.level == 0:
                self.assertIn(module, ALLOWED_STDLIB, module)
                self.assertTrue(names <= ALLOWED_STDLIB[module], f"{module}:{names}")
            elif node.level == 1:
                self.assertEqual(module, "session_rotation_validation", module)
                self.assertTrue(names <= set(VALIDATION_OWNERS), f"{names}")
            else:
                self.assertEqual(node.level, 2, f"turn_helpers:{module}")
                self.assertIn(module, ALLOWED_EXTERNAL[TURN_HELPERS_PATH.name], module)
                allowed = ALLOWED_EXTERNAL[TURN_HELPERS_PATH.name][module]
                self.assertTrue(names <= allowed, f"{module}:{names - allowed}")

    def test_coordinator_references_migrated_globals_for_patch_penetration(self) -> None:
        expected = {
            "_mark_ledger_rotation": {
                "_drain_conflict", "_old_session_is_active",
                "_new_session_record", "_inherit_rotation_links"},
            "reconcile_rotation_intent": {
                "_wrap_store_error", "_verify_intent_ledger_path",
                "_conflict_reason", "_is_confirmed_ledger_compensation",
                "_call_turn_enqueue", "_default_enqueue_rotation",
                "_verify_rotation_turn_for_completion"},
            "_abort_rotation": {"_aborted_metadata", "_wrap_store_error"},
            "_advance_stage": {"_stage_metadata", "_wrap_store_error"},
            "recover_aborted_rotation": {
                "_verify_intent_ledger_path", "_wrap_store_error"},
            "_validate_retry_nonce": {"_derive_rotation_id", "_wrap_store_error"},
            "plan_and_commit_session_rotation": {"_plan_and_commit_rotation_impl"},
            "plan_and_commit_proactive_rotation": {"_plan_and_commit_rotation_impl"},
            "_plan_and_commit_rotation_impl": {
                "_expected_attempt_id", "_verify_injected_stop_proof",
                "_prepare_checkpoint", "_validate_old_session",
                "_derive_rotation_id", "_deterministic_ids",
                "_build_intent_record", "_record_aborted_conflict",
                "_build_rotation_envelope", "_wrap_store_error"},
        }
        for name, required in expected.items():
            code_names = set(getattr(coordinator, name).__code__.co_names)
            self.assertTrue(required <= code_names, f"{name}: {required - code_names}")


class DecompositionDynamicTests(unittest.TestCase):
    def test_bidirectional_subprocess_imports(self) -> None:
        for first in (
            "synodx.session_rotation_coordinator",
            "synodx.orchestration.session_rotation_validation",
            "synodx.orchestration.session_rotation_turn_helpers",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _probe_script(first)],
                cwd=str(REPO_ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{first}: {proc.stderr}")

    def test_hub_imported_symbols_are_identical(self) -> None:
        hub = importlib.import_module("synodx.unified_scheduler_hub")
        for name in HUB_SYMBOLS:
            self.assertIs(getattr(hub, name), getattr(coordinator, name), name)
        self.assertIs(hub.SessionRotationError, validation.SessionRotationError)
        self.assertIs(hub._derive_rotation_id, validation._derive_rotation_id)
        self.assertIs(hub._verify_injected_stop_proof, validation._verify_injected_stop_proof)
        self.assertIs(hub._drain_conflict, turn_helpers._drain_conflict)

    def test_default_enqueue_rotation_double_dot_lazy_import(self) -> None:
        function = next(
            node for node in ast.walk(_tree(TURN_HELPERS_PATH))
            if isinstance(node, ast.FunctionDef)
            and node.name == "_default_enqueue_rotation"
        )
        imports = [
            node for node in ast.walk(function)
            if isinstance(node, ast.ImportFrom)
            and any(alias.name == "enqueue_rotation_turn" for alias in node.names)
        ]
        self.assertEqual(len(imports), 1)
        self.assertEqual(imports[0].level, 2)
        self.assertEqual(imports[0].module, "session_intent_consumer")
        for node in _import_nodes(TURN_HELPERS_PATH):
            if node.module == "session_intent_consumer":
                self.assertEqual(node.level, 2)
        with mock.patch(
            "synodx.session_intent_consumer.enqueue_rotation_turn",
            return_value={"action": "enqueued"},
        ) as enqueue:
            turn_helpers._default_enqueue_rotation("root", {"rotation_id": "r1"})
            enqueue.assert_called_once_with("root", {"rotation_id": "r1"})

    def test_build_intent_record_patch_penetrates_public_entry(self) -> None:
        checkpoint = {
            "checkpoint_id": "cp-1",
            "session_id": "old-1",
            "anchor_id": "anchor-1",
            "execution_anchor_digest": "d" * 64,
            "workspace_head": "head-1",
            "failed_fingerprints": [],
        }
        patches = [
            mock.patch.object(coordinator, "_expected_attempt_id", return_value="att-1"),
            mock.patch.object(coordinator, "_verify_injected_stop_proof", return_value=True),
            mock.patch.object(coordinator, "_prepare_checkpoint", return_value=checkpoint),
            mock.patch.object(
                coordinator, "_read_session_snapshot", return_value={"project_id": "proj-1"}),
            mock.patch.object(coordinator, "_validate_old_session", return_value="read"),
            mock.patch.object(
                coordinator, "_normalize_recent_failed_fingerprints", return_value=[]),
            mock.patch.object(coordinator, "canonical_digest", return_value="digest-1"),
            mock.patch.object(
                coordinator, "build_session_context_snapshot",
                return_value={
                    "context_fingerprint": "cf-1",
                    "skill_bindings_digest": "sb-1",
                },
            ),
        ]
        build_record = mock.patch.object(
            coordinator, "_build_intent_record",
            side_effect=RuntimeError("sentinel-build-intent"),
        )
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            build_mock = stack.enter_context(build_record)
            with self.assertRaisesRegex(RuntimeError, "sentinel-build-intent"):
                coordinator.plan_and_commit_session_rotation(
                    "root", "ledger", "old-1", "anchor-1",
                    checkpoint, {}, "read", "head-1", "wt-1",
                )
        build_mock.assert_called_once()
        kwargs = build_mock.call_args.kwargs
        self.assertEqual(kwargs["old_session_id"], "old-1")
        self.assertEqual(kwargs["worktree_path"], "wt-1")


if __name__ == "__main__":
    unittest.main()
