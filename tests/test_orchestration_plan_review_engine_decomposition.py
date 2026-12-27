"""Decomposition tests for plan_cross_review_engine -> 3 L4 orchestration modules."""

from __future__ import annotations

import ast
import builtins
import hashlib
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_command as dc_mod
from synodx import dispatch_wave
from synodx import plan_cross_review_engine as engine
from synodx.orchestration import (
    plan_review_gate_checker as gate_checker,
    plan_review_primitives as primitives,
    plan_review_roster_and_receipt as roster_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = REPO_ROOT / "synodx" / "orchestration"
ENGINE_PATH = REPO_ROOT / "synodx" / "plan_cross_review_engine.py"

SUBMODULES = {
    "plan_review_primitives.py": primitives,
    "plan_review_roster_and_receipt.py": roster_receipt,
    "plan_review_gate_checker.py": gate_checker,
}

OWNERS = {
    "plan_review_primitives.py": (
        "PlanCrossReviewEngineError", "_now_ts", "_require_text",
        "_normalized_roster_tier", "_canonical_roster_tier_for_write",
        "_validate_formal_submission_tiers", "_validate_r2_roster_tiers",
        "_formal_seat_tier_ok", "_normalize_required_seats",
        "_normalize_tainted_families", "_require_plan",
        "discover_project_config_for_plan_review", "_resolve_project_config_path",
        "resolve_plan_cross_review_mode", "_resolve_freeze_cross_review_mode",
    ),
    "plan_review_roster_and_receipt.py": (
        "_receipt_seat_refs", "_receipt_advisory_seat_refs",
        "_build_approval_receipt", "_advisory_reserved_finding_ids",
        "_formal_finding_ids", "_roster_assignment", "_r1_roster_assignments",
        "_build_r2_seat_roster", "_validate_r2_roster_claim",
    ),
    "plan_review_gate_checker.py": (
        "_blocked", "_family_set", "_record_status_blocked",
        "_validate_record_formal_tiers", "_validate_ledger_hash_bindings",
        "_validate_gate_formal_seats", "_validate_gate_advisory_seats",
        "_validate_gate_receipt", "_check_receipt_ledger",
        "check_plan_approval_gate",
    ),
}

STATE_MACHINE_ENTRIES = (
    "freeze_plan_candidate", "start_blind_round1", "submit_r1_review",
    "seal_r1_and_start_r2", "register_r2_replacement_seat",
    "submit_r2_cross_review", "submit_advisory_review",
    "finalize_plan_review", "supersede_plan_review",
    "get_visible_plan_review",
)

ALLOWED_EXTERNAL = {
    "plan_review_primitives.py": {
        "capability_evidence_tiers": {
            "normalize_capability_tier", "resolve_item_taxonomy_version"},
        "layered_config_manager": {
            "LayeredConfigError", "default_project_config_path",
            "load_effective_config", "read_project_layer_config"},
        "plan_cross_review_policy": {
            "CROSS_REVIEW_MODES", "reject_advisory_in_formal_seat"},
    },
    "plan_review_roster_and_receipt.py": {
        "capability_evidence_tiers": {"CURRENT_TIER_TAXONOMY_VERSION"},
        "plan_cross_review_policy": {
            "PLAN_APPROVAL_RECEIPT_SCHEMA", "VALID_ADVISORY_VERDICTS",
            "select_cross_review_seats"},
        "store_locked_json": {"canonical_digest"},
    },
    "plan_review_gate_checker.py": {
        "plan_cross_review_policy": {
            "PLAN_APPROVAL_RECEIPT_SCHEMA", "VALID_ADVISORY_VERDICTS",
            "is_advisory_seat_role"},
        "store_locked_json": {"canonical_digest"},
        "store_plan_cross_review": {
            "PlanCrossReviewCorruptError", "PlanCrossReviewLockError",
            "load_plan_approval_receipt", "load_plan_review_ledger"},
    },
}

ALLOWED_STDLIB = {
    "__future__": {"annotations"},
    "copy": {"deepcopy"},
    "time": {"time"},
    "pathlib": {"Path"},
}

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40


def _file_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _function_lines(path: Path) -> list[tuple[str, int, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    results = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            results.append((node.name, node.lineno, node.end_lineno))
    return results


def _import_from_nodes(path: Path) -> list[ast.ImportFrom]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]


class DecompositionStaticTests(unittest.TestCase):
    def test_all_34_migrated_symbols_are_identical(self) -> None:
        all_names = [n for names in OWNERS.values() for n in names]
        self.assertEqual(len(all_names), 34)
        self.assertEqual(len(set(all_names)), 34)
        for filename, names in OWNERS.items():
            module = SUBMODULES[filename]
            for name in names:
                self.assertTrue(hasattr(module, name), f"{filename}:{name}")
                self.assertTrue(hasattr(engine, name), f"engine:{name}")
                self.assertIs(
                    getattr(engine, name), getattr(module, name),
                    f"identity mismatch: {name}",
                )
                obj = getattr(module, name)
                self.assertEqual(
                    getattr(obj, "__module__", module.__name__),
                    module.__name__,
                    f"wrong definition owner: {name}",
                )

    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(_file_lines(ENGINE_PATH)), 680)
        for filename in SUBMODULES:
            path = ORCH_DIR / filename
            self.assertLessEqual(len(_file_lines(path)), 380, filename)
        for path in [ENGINE_PATH, *(ORCH_DIR / f for f in SUBMODULES)]:
            for name, start, end in _function_lines(path):
                self.assertLessEqual(
                    end - start + 1, 100, f"{path.name}:{name} {start}-{end}",
                )

    def test_engine_keeps_only_the_10_state_machine_entries(self) -> None:
        tree = ast.parse(ENGINE_PATH.read_text(encoding="utf-8"))
        defined = [
            n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        self.assertEqual(tuple(defined), STATE_MACHINE_ENTRIES)
        for name in STATE_MACHINE_ENTRIES:
            self.assertEqual(getattr(engine, name).__module__, engine.__name__)

    def test_ast_zero_back_references_and_same_layer_acyclic_dag(self) -> None:
        edges: dict[str, set[str]] = {f: set() for f in SUBMODULES}
        for filename in SUBMODULES:
            path = ORCH_DIR / filename
            for node in _import_from_nodes(path):
                mod = node.module or ""
                if "plan_cross_review_engine" in mod:
                    self.fail(f"back-reference in {filename}: {mod}")
                if node.level > 1:
                    continue
                if node.level == 1 and mod.startswith("plan_review_"):
                    self.assertIn(mod + ".py", SUBMODULES)
                    edges[filename].add(mod + ".py")
        self.assertEqual(edges["plan_review_primitives.py"], set())
        for filename, deps in edges.items():
            self.assertTrue(deps <= {"plan_review_primitives.py"}, filename)
            self.assertNotIn(filename, deps)
        # Topological check: primitives first, then its consumers.
        order = ["plan_review_primitives.py"]
        remaining = set(SUBMODULES) - set(order)
        while remaining:
            ready = [f for f in remaining if edges[f] <= set(order)]
            self.assertTrue(ready, "cycle detected in same-layer DAG")
            order.extend(sorted(ready))
            remaining -= set(ready)
        self.assertEqual(len(order), 3)

    def test_ast_external_imports_match_whitelist(self) -> None:
        for filename in SUBMODULES:
            for node in _import_from_nodes(ORCH_DIR / filename):
                names = {alias.name for alias in node.names}
                module = node.module or ""
                if node.level == 1 and module == "plan_review_primitives":
                    self.assertTrue(names <= set(OWNERS["plan_review_primitives.py"]))
                    continue
                if node.level == 0:
                    self.assertIn(module, ALLOWED_STDLIB, f"{filename}:{module}")
                    self.assertTrue(names <= ALLOWED_STDLIB[module])
                    continue
                self.assertEqual(node.level, 2, f"{filename}:{module}")
                self.assertIn(module, ALLOWED_EXTERNAL[filename], f"{filename}:{module}")
                self.assertTrue(names <= ALLOWED_EXTERNAL[filename][module])

    def test_ast_zero_undefined_global_symbols(self) -> None:
        builtin_names = set(dir(builtins)) | {
            "__name__", "__file__", "__doc__", "__package__", "__spec__",
            "__builtins__", "__annotations__",
        }
        for path in [ENGINE_PATH, *(ORCH_DIR / f for f in SUBMODULES)]:
            source = path.read_text(encoding="utf-8")
            table = symtable.symtable(source, str(path), "exec")
            module_bound = set(builtin_names)
            for sym in table.get_symbols():
                if sym.is_assigned() or sym.is_imported() or sym.is_namespace():
                    module_bound.add(sym.get_name())

            def collect(current, missing: list[str]) -> None:
                for sym in current.get_symbols():
                    if not sym.is_referenced():
                        continue
                    if (sym.is_local() or sym.is_parameter()
                            or sym.is_free() or sym.is_imported()):
                        continue
                    if sym.get_name() not in module_bound:
                        missing.append(f"{current.get_name()}:{sym.get_name()}")
                for child in current.get_children():
                    collect(child, missing)

            missing: list[str] = []
            collect(table, missing)
            self.assertEqual(missing, [], f"{path.name} undefined globals")


class DecompositionDynamicTests(unittest.TestCase):
    def _run_subprocess_check(self, first_import: str) -> None:
        script = (
            "import importlib\n"
            f"importlib.import_module({first_import!r})\n"
            "import synodx.plan_cross_review_engine as e\n"
            "import synodx.orchestration.plan_review_primitives as p\n"
            "import synodx.orchestration.plan_review_roster_and_receipt as r\n"
            "import synodx.orchestration.plan_review_gate_checker as g\n"
            "assert e.PlanCrossReviewEngineError is p.PlanCrossReviewEngineError\n"
            "assert e.check_plan_approval_gate is g.check_plan_approval_gate\n"
            "assert e._validate_r2_roster_claim is r._validate_r2_roster_claim\n"
            "assert e._canonical_roster_tier_for_write is p._canonical_roster_tier_for_write\n"
            "assert e.resolve_plan_cross_review_mode is p.resolve_plan_cross_review_mode\n"
            "assert e.discover_project_config_for_plan_review is p.discover_project_config_for_plan_review\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        self._run_subprocess_check("synodx.plan_cross_review_engine")
        self._run_subprocess_check("synodx.orchestration.plan_review_gate_checker")
        self._run_subprocess_check("synodx.orchestration.plan_review_primitives")
        self._run_subprocess_check("synodx.orchestration.plan_review_roster_and_receipt")

    def test_dispatch_wave_local_import_patch_penetration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / "task.md"
            task.write_text("prompt body", encoding="utf-8")
            args = mock.Mock(
                task_file=str(task),
                project_root=str(root),
                work_workspace=str(root),
                plan_approval_receipt="receipt.json",
                plan_id="plan-1",
                plan_anchor_digest=PLAN_SHA,
            )
            stage_meta = {
                "worktree_root": str(root),
                "input_digest": hashlib.sha256(b"prompt body").hexdigest(),
                "policy_digest": "d" * 64,
                "write_set": [],
            }
            with mock.patch.object(
                dc_mod, "_config_view_for_args", return_value={"effective": {}}
            ), mock.patch.object(
                dc_mod, "compute_effective_governance_policy_digest",
                return_value="d" * 64,
            ), mock.patch(
                "synodx.interfaces.dispatch_wave_validation._resolve_wave_stage_write_set",
                return_value=[],
            ), mock.patch(
                "synodx.plan_cross_review_engine.check_plan_approval_gate",
                return_value={"ok": True},
            ) as gate_mock:
                result = dispatch_wave._validate_task_and_policy(
                    "s1", stage_meta, args, dc_mod
                )
                gate_mock.assert_called_once_with(
                    receipt_path="receipt.json",
                    plan_id="plan-1",
                    expected_plan_sha256=PLAN_SHA,
                )
            self.assertEqual(result, (task.resolve(), root.resolve(), stage_meta["input_digest"]))

    def test_real_freeze_finalize_and_gate_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            receipt = Path(tmp) / "receipt.json"
            frozen = engine.freeze_plan_candidate(
                ledger,
                plan_id="plan-1",
                plan_sha256=PLAN_SHA,
                base_commit=BASE_COMMIT,
                goal_digest="goal-1",
                acceptance_criteria=["criterion-1"],
                required_seats=["REV-1", "REV-2"],
                tainted_families=["family-author"],
                cross_review_mode="on_disagreement",
                now_ts=100,
            )
            self.assertEqual(frozen["state"], "frozen")
            engine.start_blind_round1(ledger, plan_id="plan-1", now_ts=101)
            for seat, family in (("REV-1", "family-a"), ("REV-2", "family-b")):
                engine.submit_r1_review(
                    ledger,
                    plan_id="plan-1",
                    submission={
                        "seat": seat,
                        "origin_family": family,
                        "actor_id": f"actor-{seat.lower()}",
                        "capability_tier": "tier_s1",
                        "plan_sha256": PLAN_SHA,
                        "verdict": "PASS",
                        "findings": [],
                    },
                    now_ts=102,
                )
            sealed = engine.seal_r1_and_start_r2(ledger, plan_id="plan-1", now_ts=103)
            self.assertFalse(sealed["r2_triggered"])
            finalized = engine.finalize_plan_review(
                ledger, plan_id="plan-1", receipt_path=receipt, now_ts=104
            )
            self.assertEqual(finalized["state"], "approved")
            self.assertEqual(
                engine.check_plan_approval_gate(receipt_path=receipt)["ok"], True
            )
            self.assertEqual(engine.check_plan_approval_gate()["reason"], "plan_receipt_missing")
            self.assertIs(
                engine.check_plan_approval_gate,
                gate_checker.check_plan_approval_gate,
            )


if __name__ == "__main__":
    unittest.main()
