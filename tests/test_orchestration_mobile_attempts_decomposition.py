"""Decomposition tests for mobile_task_bridge_attempts -> 3 L4 orchestration modules."""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import mobile_task_bridge_attempts as facade
from synodx import mobile_task_failover as failover
from synodx.orchestration import (
    mobile_attempt_lifecycle as lifecycle,
    mobile_attempt_telemetry as telemetry,
    mobile_attempt_usage_agg as usage_agg,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "synodx" / "mobile_task_bridge_attempts.py"
MODULE_PATHS = {
    "synodx/orchestration/mobile_attempt_usage_agg.py": usage_agg,
    "synodx/orchestration/mobile_attempt_telemetry.py": telemetry,
    "synodx/orchestration/mobile_attempt_lifecycle.py": lifecycle,
}
TEST_PATH = Path(__file__).resolve()

USAGE_AGG_SYMBOLS = (
    "_TOKEN_SUM_FIELDS", "_valid_number", "_valid_token_int", "_attempt_effective_config",
    "_attempt_config_paths", "_attempt_pricing_context", "_attempt_policy_snapshot",
    "_attempt_policy_snapshot_from_meta", "_attempt_cost_estimate",
    "_attempt_credit_multiplier", "_executed_attempt_usages",
    "_aggregate_inclusion_semantics", "_aggregate_token_usage", "_cost_entry_state",
    "_aggregate_cost_estimate",
)
TELEMETRY_SYMBOLS = (
    "_outcome_timed_out", "_outcome_semantic_state", "_ms_to_seconds", "_attempt_times_ms",
    "_attempt_summary", "_merge_attempt_telemetry", "_persist_attempt_turn_telemetry",
    "_quota_unit_delta", "_record_attempt_quota", "_record_attempt_dispatch_telemetry",
    "_capture_attempt_telemetry", "_complete_attempt_meta",
    "record_attempt_telemetry_and_usage",
)
LIFECYCLE_SYMBOLS = (
    "build_begin_fields", "build_finish_fields", "_finalize_turn_telemetry",
    "_CHECKPOINT_TERMINAL_STATES", "_record_turn_checkpoint_safe", "begin_turn_attempt",
    "finish_turn_attempt", "settle_stop_proof_outcome", "record_failover_exhausted",
    "commit_start_attempt", "switch_to_attempt",
)
OWNERS = {
    "synodx/orchestration/mobile_attempt_usage_agg.py": USAGE_AGG_SYMBOLS,
    "synodx/orchestration/mobile_attempt_telemetry.py": TELEMETRY_SYMBOLS,
    "synodx/orchestration/mobile_attempt_lifecycle.py": LIFECYCLE_SYMBOLS,
}
ALL_SYMBOLS = USAGE_AGG_SYMBOLS + TELEMETRY_SYMBOLS + LIFECYCLE_SYMBOLS


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function_lines(path: Path) -> list[tuple[str, int, int]]:
    return [
        (node.name, node.lineno, node.end_lineno)
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _probe_script(first_import: str) -> str:
    return (
        "import importlib\n"
        f"importlib.import_module({first_import!r})\n"
        "import synodx.mobile_task_bridge_attempts as f\n"
        "from synodx.orchestration import mobile_attempt_usage_agg as u\n"
        "from synodx.orchestration import mobile_attempt_telemetry as t\n"
        "from synodx.orchestration import mobile_attempt_lifecycle as l\n"
        "assert f._aggregate_token_usage is u._aggregate_token_usage\n"
        "assert f.record_attempt_telemetry_and_usage is t.record_attempt_telemetry_and_usage\n"
        "assert f.build_begin_fields is l.build_begin_fields\n"
        "assert f._CHECKPOINT_TERMINAL_STATES is l._CHECKPOINT_TERMINAL_STATES\n"
        "assert f.time is __import__('time')\n"
    )


class DecompositionStaticTests(unittest.TestCase):
    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(FACADE_PATH.read_text(encoding="utf-8").splitlines()), 180)
        for rel, _module in MODULE_PATHS.items():
            path = REPO_ROOT / rel
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 380, rel)
        paths = [FACADE_PATH, TEST_PATH] + [REPO_ROOT / rel for rel in MODULE_PATHS]
        for path in paths:
            for name, start, end in _function_lines(path):
                self.assertLessEqual(
                    end - start + 1, 100, f"{path.name}:{name} {start}-{end}")

    def test_all_39_baseline_symbols_identity_snapshot(self) -> None:
        self.assertEqual(len(ALL_SYMBOLS), 39)
        self.assertEqual(len(set(ALL_SYMBOLS)), 39)
        for rel, names in OWNERS.items():
            module = MODULE_PATHS[rel]
            for name in names:
                self.assertTrue(hasattr(module, name), f"{rel}:{name}")
                self.assertTrue(hasattr(facade, name), f"facade:{name}")
                self.assertIs(getattr(facade, name), getattr(module, name), name)
                owner = getattr(getattr(module, name), "__module__", module.__name__)
                self.assertEqual(owner, module.__name__, name)

    def test_compat_aliases_and_time_bindings(self) -> None:
        self.assertIs(facade._bridge_error, failover.bridge_error)
        self.assertIs(facade._selected_model, failover.selected_model)
        self.assertIs(facade._settled, failover.settled_turn)
        self.assertIs(facade.time, sys.modules["time"])
        for module in MODULE_PATHS.values():
            self.assertIs(module.time, sys.modules["time"], module.__name__)

    def test_zero_back_references_in_orchestration_modules(self) -> None:
        for rel in MODULE_PATHS:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("mobile_task_bridge_attempts", source, rel)
            tree = ast.parse(source, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn(
                        "mobile_task_bridge_attempts", node.module or "", rel)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(
                            "mobile_task_bridge_attempts", alias.name, rel)


class DecompositionDynamicTests(unittest.TestCase):
    def test_bidirectional_subprocess_imports(self) -> None:
        for first in (
            "synodx.mobile_task_bridge_attempts",
            "synodx.orchestration.mobile_attempt_usage_agg",
            "synodx.orchestration.mobile_attempt_telemetry",
            "synodx.orchestration.mobile_attempt_lifecycle",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _probe_script(first)],
                cwd=str(REPO_ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{first}: {proc.stderr}")

    def test_time_patch_penetrates_begin_and_finish_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "synodx.mobile_task_bridge_attempts.time.time",
                return_value=1700000123.0,
            ):
                begin = lifecycle.build_begin_fields(
                    tmp, {"pool": "pool-a", "model_id": "model-a"})
                event, finish = facade.build_finish_fields(
                    {"ok": True, "reply_text": "done"}, None, {})
                self.assertIs(facade.build_finish_fields, lifecycle.build_finish_fields)
        self.assertEqual(begin["attempt_started_at"], 1700000123)
        self.assertEqual(begin["attempt_started_ts_ms"], 1700000123000)
        self.assertEqual(begin["launch_intent_at"], 1700000123.0)
        self.assertEqual(begin["started_at"], 1700000123.0)
        self.assertEqual(event, "turn_completed")
        self.assertEqual(finish["finished_at"], 1700000123.0)


if __name__ == "__main__":
    unittest.main()
