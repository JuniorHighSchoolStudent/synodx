"""Decomposition contract tests for WP-P3S3-1-POLICY-ROSTER-AUDIT."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

from synodx import dispatch_roster_audit as source
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.policy import (
    roster_audit_diagnostics as diagnostics,
    roster_audit_gates as gates,
    roster_audit_preferred as preferred,
    roster_audit_primitives as primitives,
    roster_audit_utilization as utilization,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "synodx" / "policy"
SOURCE_PATH = REPO_ROOT / "synodx" / "dispatch_roster_audit.py"
BASELINE_SOURCE_LINES = 1593
SOURCE_CAP = 550
NET_REDUCTION_MIN = 1043
MODULE_CAP = 380
FUNC_CAP = 100

_MODULES = {
    "roster_audit_primitives.py": primitives,
    "roster_audit_diagnostics.py": diagnostics,
    "roster_audit_gates.py": gates,
    "roster_audit_preferred.py": preferred,
    "roster_audit_utilization.py": utilization,
}

_EXPECTED_SIBLINGS = {
    "roster_audit_primitives.py": set(),
    "roster_audit_diagnostics.py": {"roster_audit_primitives"},
    "roster_audit_gates.py": {"roster_audit_primitives", "roster_audit_diagnostics"},
    "roster_audit_preferred.py": {"roster_audit_primitives"},
    "roster_audit_utilization.py": {"roster_audit_primitives"},
    "dispatch_roster_audit.py": {name[:-3] for name in _MODULES},
}

_OWNED_SYMBOLS = {
    "roster_audit_primitives.py": (
        "DispatchRosterAuditError", "_REASON_ORDER", "SKIP_REASONS",
        "_REASON_ALIASES", "_POOL_KEYS", "_MODEL_KEYS", "_FAMILY_KEYS",
        "_COST_KEYS", "_LOW_FLAG_KEYS", "_COST_TIER_KEYS",
        "_is_finite_number", "_text", "_first_text", "_decode_pair_key",
        "_row_pair", "_row_family", "_walk_mappings", "_normalize_skip_reason",
        "_row_reasons", "_first_sequence_field",
    ),
    "roster_audit_diagnostics.py": (
        "_iter_diagnostic_entries", "_add_reason", "_merge_metadata",
        "_is_reason_bucketed", "_collect_filtered_reasons", "_entry_inactive",
        "_collect_pair_reason_values", "_pool_value_active",
        "_collect_pool_string_value", "_collect_pool_reason_values",
    ),
    "roster_audit_gates.py": (
        "_GATE_ALLOWED", "_GATE_BLOCKED", "_PAIR_REASON_KEYS",
        "_POOL_REASON_KEYS", "_tainted_raw_is_false", "_add_tainted_pair",
        "_parse_tainted_mapping", "_parse_tainted_families",
        "_collect_family_map", "_gate_row_state", "_collect_pool_gate_states",
        "_collect_pool_gates", "_index_metadata", "_strip_reason_key_suffix",
        "_collect_diagnostics",
    ),
    "roster_audit_preferred.py": (
        "_META_KEYS", "_entry_declared_by", "_entry_declared_by_from_row",
        "_entry_from_model_item", "_entry_from_pair_string",
        "_parse_preferred_pool_value", "_parse_preferred_container",
        "_is_owner_marker", "_config_provenance_is_owner",
        "_collect_preferred_entries", "_selected_pairs", "_ordered_reasons",
        "_reasons_for_preferred",
    ),
    "roster_audit_utilization.py": (
        "_NON_DISPATCHED_STATUSES", "_first_cost_in_row", "_lookup_cost_table",
        "_extract_credit", "_is_low_cost", "_record_is_dispatched",
        "_identity_matches", "_record_ts", "_is_non_exec_telemetry",
        "_collect_dispatches", "_window_hits", "_utilization_summary",
    ),
}


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(tree: ast.AST) -> list[str]:
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            targets.append(("." * node.level) + (node.module or ""))
        elif isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
    return targets


def _sibling_imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for target in _import_targets(tree):
        tail = target.rsplit(".", 1)[-1]
        if tail.startswith("roster_audit_"):
            found.add(tail)
    return found


def _assert_acyclic(graph: dict[str, set[str]]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def walk(node: str) -> None:
        if node in visiting:
            raise AssertionError(f"cycle detected at {node}")
        if node in visited:
            return
        visiting.add(node)
        for child in sorted(graph[node]):
            walk(child)
        visiting.remove(node)
        visited.add(node)

    for node in graph:
        walk(node)


class DecompositionSizeAndBoundaryTests(unittest.TestCase):
    def test_module_and_function_line_limits_and_net_reduction(self) -> None:
        for filename in _MODULES:
            path = POLICY_DIR / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), MODULE_CAP, f"{filename} exceeds {MODULE_CAP}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{filename}:{name} exceeds {FUNC_CAP}L")
        source_lines = len(SOURCE_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(source_lines, SOURCE_CAP, "dispatch_roster_audit.py exceeds 550L")
        self.assertGreaterEqual(
            BASELINE_SOURCE_LINES - source_lines, NET_REDUCTION_MIN,
            "dispatch_roster_audit.py net reduction below 1043L",
        )
        for name, size in _function_line_spans(SOURCE_PATH):
            self.assertLessEqual(size, FUNC_CAP, f"source:{name} exceeds {FUNC_CAP}L")

    def test_architecture_alignment_and_l2_placement(self) -> None:
        arch = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(arch["aligned"], True)
        self.assertEqual(arch["unmapped_modules"], [])
        self.assertEqual(arch["dependency_violations"], [])
        l2_modules = next(
            layer["modules"] for layer in arch["layers"]
            if layer["layer_id"] == "2_scheduler_quorum_and_config"
        )
        for filename in _MODULES:
            self.assertIn(f"synodx/policy/{filename}", l2_modules)
        self.assertIn("synodx/dispatch_roster_audit.py", l2_modules)

    def test_ast_zero_source_backreference_and_strict_sibling_dag(self) -> None:
        graph: dict[str, set[str]] = {}
        for filename in (*_MODULES, "dispatch_roster_audit.py"):
            path = (SOURCE_PATH if filename == "dispatch_roster_audit.py"
                    else POLICY_DIR / filename)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for target in _import_targets(tree):
                self.assertNotIn("dispatch_roster_audit", target, f"{filename} back-references source")
            siblings = _sibling_imports(tree)
            self.assertEqual(siblings, _EXPECTED_SIBLINGS[filename], filename)
            graph[filename[:-3]] = {name for name in siblings}
        _assert_acyclic(graph)
        self.assertEqual(graph["roster_audit_primitives"], set())
        self.assertEqual(graph["roster_audit_gates"],
                         {"roster_audit_primitives", "roster_audit_diagnostics"})

    def test_owned_symbols_reexported_with_identity(self) -> None:
        for filename, names in _OWNED_SYMBOLS.items():
            owner = _MODULES[filename]
            for name in names:
                self.assertTrue(hasattr(owner, name), f"{filename} missing {name}")
                self.assertIs(getattr(source, name), getattr(owner, name), name)
        self.assertIs(source.DispatchRosterAuditError, primitives.DispatchRosterAuditError)
        self.assertIs(source.SKIP_REASONS, primitives.SKIP_REASONS)
        self.assertIs(source._REASON_ORDER, primitives._REASON_ORDER)
        self.assertEqual(primitives.SKIP_REASONS, frozenset(primitives._REASON_ORDER))
        self.assertTrue(issubclass(primitives.DispatchRosterAuditError, ValueError))
        self.assertEqual(preferred._META_KEYS,
                         frozenset((*primitives._COST_KEYS, *primitives._LOW_FLAG_KEYS,
                                 *primitives._COST_TIER_KEYS, *primitives._FAMILY_KEYS,
                                 *primitives._POOL_KEYS, *primitives._MODEL_KEYS,
                                 "declared_by", "source", "provenance", "profile_id",
                                 "tier", "capability_tier", "models", "preferred_models",
                                 "model_ids", "items", "entries", "enabled", "reason",
                                 "status")))


class IndependentImportOrderTests(unittest.TestCase):
    def test_bidirectional_subprocess_imports_and_shared_identity(self) -> None:
        check = (
            "src = importlib.import_module('synodx.dispatch_roster_audit')\n"
            "prim = importlib.import_module('synodx.policy.roster_audit_primitives')\n"
            "assert src.DispatchRosterAuditError is prim.DispatchRosterAuditError\n"
            "assert src.SKIP_REASONS is prim.SKIP_REASONS\n"
            "assert src._REASON_ORDER is prim._REASON_ORDER\n"
            "assert prim.SKIP_REASONS == frozenset(prim._REASON_ORDER)\n"
        )
        orders = (
            "importlib.import_module('synodx.policy.roster_audit_preferred'); "
            "importlib.import_module('synodx.policy.roster_audit_utilization')",
            "importlib.import_module('synodx.dispatch_roster_audit')",
        )
        for first in orders:
            for second in reversed(orders):
                if first == second:
                    continue
                with self.subTest(first=first, second=second):
                    proc = subprocess.run(
                        [sys.executable, "-B", "-c",
                         "import importlib\n" + first + "; " + second + "\n" + check],
                        cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)


class RealBehaviorRegressionTests(unittest.TestCase):
    @staticmethod
    def _telemetry() -> list[dict]:
        return [
            {
                "dispatch_id": f"d{i}", "pool": "pool-b", "model": f"m{i}",
                "status": "dispatched", "project_id": "proj", "anchor_id": "anchor",
            }
            for i in range(3)
        ]

    def test_normalize_roster_drift_policy_valid_and_fail_closed(self) -> None:
        self.assertEqual(source.normalize_roster_drift_policy(),
                         dict(source.DEFAULT_ROSTER_DRIFT_POLICY))
        custom = source.normalize_roster_drift_policy({
            "enabled": False, "zero_hit_window": 5, "max_low_cost_credit": 0.25,
        })
        self.assertEqual(custom, {"enabled": False, "zero_hit_window": 5,
                                  "max_low_cost_credit": 0.25})
        for raw, code in (
            ([], "roster_drift_policy_invalid"),
            ({"unknown": 1}, "roster_drift_policy_unknown_field"),
            ({"zero_hit_window": 0}, "roster_drift_policy_invalid"),
            ({"max_low_cost_credit": -1}, "roster_drift_policy_invalid"),
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(source.DispatchRosterAuditError) as ctx:
                    source.normalize_roster_drift_policy(raw)
                self.assertEqual(ctx.exception.code, code)

    def test_audit_owner_preferred_drift_and_unknown_provenance(self) -> None:
        config = {
            "pool_preferred_models": {"pool-a": ["model-free"]},
            "provenance": {"pool_preferred_models": "owner"},
            "model_credit_multipliers": {"model-free": 0.0},
        }
        diag = {"pool_disabled": ["pool-a"]}
        result = source.audit_preferred_roster_skips(
            diag, config, selected_profiles=[{"pool": "pool-b", "model": "m0"}],
            recent_telemetry=self._telemetry(), project_id="proj", anchor_id="anchor",
        )
        self.assertEqual(result["schema"], source.DISPATCH_ROSTER_AUDIT_SCHEMA)
        self.assertEqual(result["skipped_preferred_models"], [{
            "pool": "pool-a", "model": "model-free",
            "declared_by": "owner", "reasons": ["pool_disabled"],
        }])
        self.assertEqual(len(result["roster_drift_alerts"]), 1)
        alert = result["roster_drift_alerts"][0]
        self.assertEqual(alert["code"], "preferred_roster_underutilized")
        self.assertEqual(alert["window_dispatches"], 3)
        unknown = dict(config)
        unknown.pop("provenance")
        quiet = source.audit_preferred_roster_skips(
            diag, unknown, selected_profiles=[{"pool": "pool-b", "model": "m0"}],
            recent_telemetry=self._telemetry(), project_id="proj", anchor_id="anchor",
        )
        self.assertEqual(quiet["roster_drift_alerts"], [])
        self.assertEqual(quiet["skipped_preferred_models"][0]["declared_by"], "unknown")


if __name__ == "__main__":
    unittest.main()
