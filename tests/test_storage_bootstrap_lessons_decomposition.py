"""Decomposition contract tests for WP-P3S5-3 bootstrap lesson store."""

from __future__ import annotations

import ast
import hashlib
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from synodx import store_bootstrap_lessons as facade
from synodx.bootstrap_eval_policy import (
    HOLDOUT_EVAL_SCHEMA,
    LESSON_SCHEMA,
    OBSERVATION_SCHEMA,
)
from synodx.storage import (
    bootstrap_holdout_bindings,
    bootstrap_l2_trials,
    bootstrap_ledger_io,
    bootstrap_lesson_records,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STORAGE_DIR = REPO_ROOT / "synodx" / "storage"

_SUBMODULES = {
    "bootstrap_ledger_io.py": bootstrap_ledger_io,
    "bootstrap_lesson_records.py": bootstrap_lesson_records,
    "bootstrap_holdout_bindings.py": bootstrap_holdout_bindings,
    "bootstrap_l2_trials.py": bootstrap_l2_trials,
}

_LEDGER_IO_SYMBOLS = (
    "BOOTSTRAP_LESSON_STORE_SCHEMA", "_LEDGER_FILENAME",
    "BootstrapLedgerCorruptError", "BootstrapLedgerLockError",
    "bootstrap_ledger_path", "_empty_ledger", "_HEX64_RE", "_WRITE_GUARD",
    "_BUDGET_EPSILON", "_EVAL_DIGEST_FIELDS", "_REQUIRED_TRIAL_FIELDS",
    "_coerce_ledger", "_require_ledger_number", "_require_ledger_int",
    "_validate_trial_shape", "_validate_ledger_shape",
    "read_bootstrap_ledger", "_ledger_lock", "_write_lock", "_save_ledger",
    "_now", "_pending", "_require_text", "_require_finite",
)
_RECORD_SYMBOLS = (
    "append_observations", "mark_evidence_consumed", "upsert_lesson",
    "transition_lesson_state", "list_lessons",
)
_HOLDOUT_SYMBOLS = (
    "_extract_pass_rate", "_extract_effective_cost",
    "_validate_promoted_cost", "_validate_promoted_evidence",
    "_validate_eval_record", "_validate_promotion_binding",
    "_validate_candidate_binding_fields", "bind_lesson_candidate",
    "_promote_or_bind_lesson", "check_and_record_holdout_eval",
)
_TRIAL_SYMBOLS = (
    "start_l2_trial", "get_active_l2_trial", "_trial_expired",
    "reserve_l2_trial_slot", "settle_l2_trial_slot",
    "stop_or_rollback_l2_trial", "_trial_summary", "get_bootstrap_summary",
)
_ALL_SYMBOLS = (
    _LEDGER_IO_SYMBOLS + _RECORD_SYMBOLS + _HOLDOUT_SYMBOLS + _TRIAL_SYMBOLS
)


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _observation() -> dict:
    return {
        "schema": OBSERVATION_SCHEMA,
        "source_kind": "verify",
        "source_record_id": "rec-1",
        "failed_fingerprint": "fp-1",
        "slice_id": "slice-1",
        "wp_id": "WP-T1",
        "summary": "observed failure",
        "cost_usd": 0.25,
        "tokens": 100,
        "observed_at": 1700000000,
        "citation_only": False,
    }


def _lesson() -> dict:
    return {
        "schema": LESSON_SCHEMA,
        "lesson_id": "lesson-1",
        "title": "lesson title",
        "level": "L2",
        "state": "draft",
        "summary": "lesson summary",
        "evidence_event_ids": [_sha("event-1")],
        "citation_only": False,
        "created_at": "2026-12-19T00:00:00Z",
        "updated_at": "2026-12-19T00:00:00Z",
    }


def _holdout_record() -> dict:
    candidate_digest = _sha("candidate-output")
    result_digest = _sha("evaluator-result")
    return {
        "schema": HOLDOUT_EVAL_SCHEMA,
        "lesson_id": "lesson-1",
        "candidate_lesson_id": "lesson-1",
        "improver_family": "Family-A",
        "evaluator_family": "family-b",
        "improver_receipt_sha256": _sha("receipt-1"),
        "improver_output_sha256": candidate_digest,
        "candidate_digest": candidate_digest,
        "evaluator_receipt_sha256": _sha("receipt-eval"),
        "evaluator_output_sha256": result_digest,
        "result_digest": result_digest,
        "holdout_digest": _sha("holdout-1"),
        "holdout_bound_in_evaluator_materials": True,
        "candidate_bound_in_evaluator_materials": True,
        "baseline_version": "base-v1",
        "candidate_version": "cand-v1",
        "candidate_version_from_artifact": "cand-v1",
        "scorer_version": "scorer-v1",
        "runtime_env_version": "env-v1",
        "sample_count": 10,
        "trial_count": 2,
        "baseline_metrics": {"pass_rate": 0.7, "effective_cost_usd": 1.0},
        "candidate_metrics": {"pass_rate": 0.8, "effective_cost_usd": 0.9},
        "quality_regressions": 0,
        "claim_cost_improvement": False,
        "promoted": True,
    }


def _trial_spec() -> dict:
    return {
        "trial_id": "trial-1",
        "candidate_params": {"pool_usage_weights": {"pool-a": 1.5}},
        "budget_cap": 1.0,
        "max_cost_per_sample": 0.4,
        "max_tokens_per_sample": 1000,
        "max_samples": 10,
        "ttl_seconds": 3600,
        "stop_on_regression": True,
        "baseline_snapshot": {"pool_usage_weights": {"pool-a": 1.0}},
    }


class DecompositionBoundaryTests(unittest.TestCase):
    def test_module_and_function_line_limits(self) -> None:
        self.assertEqual(len(_ALL_SYMBOLS), 47)
        facade_path = REPO_ROOT / "synodx" / "store_bootstrap_lessons.py"
        self.assertLessEqual(_line_count(facade_path), 200,
                             "store_bootstrap_lessons.py exceeds 200L")
        for name, size in _function_line_spans(facade_path):
            self.assertLessEqual(size, 100, f"facade:{name} exceeds 100L")
        for filename in _SUBMODULES:
            path = STORAGE_DIR / filename
            self.assertLessEqual(_line_count(path), 380,
                                 f"{filename} exceeds 380L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, 100, f"{filename}:{name} exceeds 100L")
        test_path = Path(__file__)
        for name, size in _function_line_spans(test_path):
            self.assertLessEqual(size, 100, f"test:{name} exceeds 100L")

    def test_reexport_identity_single_lock_and_exceptions(self) -> None:
        groups = {
            bootstrap_ledger_io: _LEDGER_IO_SYMBOLS,
            bootstrap_lesson_records: _RECORD_SYMBOLS,
            bootstrap_holdout_bindings: _HOLDOUT_SYMBOLS,
            bootstrap_l2_trials: _TRIAL_SYMBOLS,
        }
        for module, symbols in groups.items():
            for symbol in symbols:
                self.assertTrue(hasattr(module, symbol), symbol)
                self.assertIs(getattr(facade, symbol), getattr(module, symbol), symbol)
        self.assertEqual(set(facade.__all__), set(_ALL_SYMBOLS))
        guard = bootstrap_ledger_io._WRITE_GUARD
        self.assertIs(facade._WRITE_GUARD, guard)
        self.assertIs(type(guard), type(threading.RLock()))
        for module in (bootstrap_lesson_records, bootstrap_holdout_bindings,
                       bootstrap_l2_trials):
            self.assertFalse(hasattr(module, "_WRITE_GUARD"))
            self.assertIs(module._write_lock, facade._write_lock)
        for name in ("BootstrapLedgerCorruptError", "BootstrapLedgerLockError"):
            self.assertIs(getattr(facade, name), getattr(bootstrap_ledger_io, name))

    def test_no_back_reference_and_dependency_direction(self) -> None:
        for filename, module in _SUBMODULES.items():
            tree = ast.parse((STORAGE_DIR / filename).read_text(encoding="utf-8"))
            imports: list[tuple[int, str]] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imports.append((node.level, node.module or ""))
                elif isinstance(node, ast.Import):
                    imports.extend((0, alias.name) for alias in node.names)
            for level, name in imports:
                self.assertNotIn("store_bootstrap_lessons", name, filename)
                if level == 0:
                    self.assertFalse(name.startswith("synodx"), (filename, name))
            if module is bootstrap_ledger_io:
                same_layer = [name for level, name in imports if level == 1]
                self.assertEqual(same_layer, [], "ledger_io must have no same-layer deps")

    def test_bidirectional_subprocess_imports(self) -> None:
        orders = (
            "import synodx.store_bootstrap_lessons as facade; "
            "import synodx.storage.bootstrap_l2_trials as trials",
            "import synodx.storage.bootstrap_l2_trials as trials; "
            "import synodx.store_bootstrap_lessons as facade",
        )
        check = (
            "from synodx.storage import bootstrap_ledger_io as io\n"
            "from synodx.storage import bootstrap_holdout_bindings as holdout\n"
            "assert facade._WRITE_GUARD is io._WRITE_GUARD\n"
            "assert facade.BootstrapLedgerCorruptError is io.BootstrapLedgerCorruptError\n"
            "assert facade.BootstrapLedgerLockError is io.BootstrapLedgerLockError\n"
            "assert facade.reserve_l2_trial_slot is trials.reserve_l2_trial_slot\n"
            "assert facade.check_and_record_holdout_eval is "
            "holdout.check_and_record_holdout_eval\n"
        )
        for order in orders:
            with self.subTest(order=order):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class DecompositionBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_observation_lesson_and_holdout_closed_loop(self) -> None:
        observed = facade.append_observations(
            self.root, [_observation()], now_ts=1000)
        self.assertEqual(observed["added"], 1)
        duplicate = facade.append_observations(
            self.root, [_observation()], now_ts=1001)
        self.assertEqual(duplicate["skipped_duplicates"], 1)
        ingested = observed["ingested_evidence_digest"]
        consumed = facade.mark_evidence_consumed(
            self.root, ingested, now_ts=1002)
        self.assertEqual(consumed["consumed_evidence_digest"], ingested)
        self.assertFalse(consumed["has_pending_evidence"])

        created = facade.upsert_lesson(self.root, _lesson(), now_ts=1003)
        self.assertEqual(created["state"], "draft")
        self.assertTrue(created["citation_only"])
        bound = facade.bind_lesson_candidate(
            self.root, "lesson-1", candidate_version="cand-v1",
            improver_family="Family-A",
            improver_receipt_sha256=_sha("receipt-1"), now_ts=1004)
        self.assertEqual(bound["candidate_version"], "cand-v1")
        record = _holdout_record()
        result = facade.check_and_record_holdout_eval(
            self.root, record, promote_lesson=True, now_ts=1005)
        self.assertTrue(result["lesson_promoted"])
        self.assertEqual(result["lesson_state"], "verified")

        verified = facade.list_lessons(self.root, state="verified")
        self.assertEqual([item["lesson_id"] for item in verified], ["lesson-1"])
        ledger = bootstrap_ledger_io.read_bootstrap_ledger(self.root)
        self.assertEqual(len(ledger["observations"]), 1)
        self.assertEqual(len(ledger["holdout_evals"]), 1)
        self.assertEqual(record["improver_receipt_sha256"],
                         _sha("receipt-1"))
        self.assertEqual(ledger["used_improver_receipts"][_sha("receipt-1")][
            "candidate_version"], "cand-v1")
        summary = bootstrap_l2_trials.get_bootstrap_summary(
            self.root, now_ts=1006)
        self.assertEqual(summary["observation_count"], 1)
        self.assertEqual(summary["lesson_counts"]["verified"], 1)
        self.assertEqual(summary["holdout_promoted_count"], 1)
        self.assertEqual(summary["holdout_pass_rate"], 1.0)

    def test_l2_trial_slot_read_write_closed_loop(self) -> None:
        started = facade.start_l2_trial(self.root, _trial_spec(), now_ts=100)
        self.assertEqual(started["trial_id"], "trial-1")
        active = facade.get_active_l2_trial(self.root)
        self.assertIsNotNone(active)
        reserved = facade.reserve_l2_trial_slot(
            self.root, "trial-1", reserved_cost=0.4, now_ts=101)
        self.assertTrue(reserved["reserved"])
        self.assertEqual(reserved["trial"]["reserved_samples"], 1)
        settled = facade.settle_l2_trial_slot(
            self.root, "trial-1", reserved["reservation_id"],
            actual_cost=0.25, regressed=False, now_ts=102)
        self.assertEqual(settled["cost_accounting"], "actual")
        self.assertEqual(settled["budget_used"], 0.25)
        self.assertEqual(settled["samples_used"], 1)
        self.assertEqual(settled["status"], "active")

        summary = facade.get_bootstrap_summary(self.root, now_ts=103)
        self.assertEqual(summary["active_trial_id"], "trial-1")
        self.assertEqual(summary["trial_count"], 1)
        self.assertEqual(summary["historical_trials"], [])
        self.assertFalse(summary["has_pending_evidence"])

        stopped = facade.stop_or_rollback_l2_trial(
            self.root, "trial-1", reason="manual rollback",
            rollback=True, now_ts=104)
        self.assertEqual(stopped["status"], "rolled_back")
        self.assertEqual(stopped["baseline_snapshot"],
                         {"pool_usage_weights": {"pool-a": 1.0}})
        self.assertIsNone(facade.get_active_l2_trial(self.root))
        final_summary = facade.get_bootstrap_summary(self.root, now_ts=105)
        self.assertIsNone(final_summary["active_trial"])
        self.assertEqual(len(final_summary["historical_trials"]), 1)


if __name__ == "__main__":
    unittest.main()
