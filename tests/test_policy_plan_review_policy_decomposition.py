"""Decomposition contract tests for WP-P3S4-4 plan cross-review policy slimming."""

from __future__ import annotations

import ast
import builtins
import subprocess
import sys
import unittest
from pathlib import Path

from synodx import plan_cross_review_policy as source
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.code_size_and_bloat_gate import audit_python_size_and_bloat
from synodx.policy import (
    plan_review_convergence as convergence,
    plan_review_policy_primitives as primitives,
    plan_review_r2_submissions as r2_submissions,
    plan_review_submissions as submissions,
    plan_review_visibility_and_seats as visibility_and_seats,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "synodx" / "policy"
SOURCE_PATH = REPO_ROOT / "synodx" / "plan_cross_review_policy.py"
BASELINE_SOURCE_LINES = 1150
SOURCE_CAP = 280
MODULE_CAP = 380
FUNC_CAP = 100

_MODULES = {
    "plan_review_policy_primitives.py": primitives,
    "plan_review_submissions.py": submissions,
    "plan_review_r2_submissions.py": r2_submissions,
    "plan_review_convergence.py": convergence,
    "plan_review_visibility_and_seats.py": visibility_and_seats,
}

_EXPECTED_SIBLINGS = {
    "plan_review_policy_primitives.py": set(),
    "plan_review_submissions.py": {"plan_review_policy_primitives"},
    "plan_review_r2_submissions.py": {"plan_review_policy_primitives"},
    "plan_review_convergence.py": {"plan_review_policy_primitives"},
    "plan_review_visibility_and_seats.py": {
        "plan_review_policy_primitives", "plan_review_convergence",
    },
    "plan_cross_review_policy.py": {name[:-3] for name in _MODULES},
}

_BASELINE_SYMBOLS = {
    "plan_review_policy_primitives.py": (
        "PLAN_REVIEW_SCHEMA", "SEMANTIC_ANCHOR_SCHEMA", "PLAN_APPROVAL_RECEIPT_SCHEMA",
        "PLAN_STATES", "TERMINAL_STATES", "ALLOWED_TRANSITIONS", "CROSS_REVIEW_MODES",
        "VALID_SEVERITIES", "VALID_STANCES", "VALID_VERDICTS", "VALID_ADVISORY_VERDICTS",
        "VALID_ROLES", "ALLOWED_OWNER_RESOLUTION_ACTIONS", "_AUDITOR_TIERS", "_HEX64",
        "_HEX40", "_SEALED_STATES", "_RESOLVED_WORDS", "_RETRACTION_FIELDS",
        "_ROSTER_INTENT_DECLARERS", "PlanCrossReviewPolicyError", "_fail",
        "_record_taxonomy_version", "_canonical_audit_tier", "_record_audit_tier",
        "is_advisory_seat_role", "reject_advisory_in_formal_seat", "_require_mapping",
        "_require_text", "_require_text_list", "_require_string_list", "_require_hex",
        "validate_state_transition", "normalize_finding",
    ),
    "plan_review_submissions.py": (
        "_normalize_roster_intent", "normalize_semantic_anchor", "normalize_r1_submission",
        "normalize_advisory_submission", "should_trigger_r2",
    ),
    "plan_review_r2_submissions.py": (
        "_r1_context", "_cross_exam_author", "_validate_r2_family",
        "_normalize_cross_examinations", "_normalize_r2_new_findings",
        "normalize_r2_submission",
    ),
    "plan_review_convergence.py": (
        "_ordered_unique", "_submissions_by_seat", "_collect_plan_findings",
        "_finding_id_from", "_explicit_retracted_ids", "_author_resolved_finding",
        "normalize_owner_resolution", "_owner_resolution_records",
        "_owner_resolution_covers", "evaluate_plan_convergence",
    ),
    "plan_review_visibility_and_seats.py": (
        "_record_r1_submissions", "_record_advisory_submissions",
        "_viewer_sealed_projection", "_blind_progress_projection",
        "_reviewer_blind_projection", "_advisor_blind_projection",
        "is_r1_actually_sealed", "round_visibility", "_default_min_tier",
        "_candidate_tier", "_assignment_identity", "_resolve_min_tier",
        "_pick_replacement", "select_cross_review_seats",
    ),
}

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
BUNDLE_SHA = "c" * 64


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
        if tail.startswith("plan_review_"):
            found.add(tail)
    return found


def _undefined_globals(tree: ast.AST) -> set[str]:
    globs = set(dir(builtins))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            globs.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    globs.add(target.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                globs.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                globs.add(alias.asname or alias.name.split(".")[0])
    unresolved: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
        if fn.args.vararg:
            local.add(fn.args.vararg.arg)
        if fn.args.kwarg:
            local.add(fn.args.kwarg.arg)
        for sub in ast.walk(fn):
            if isinstance(sub, (ast.FunctionDef, ast.Lambda)):
                local |= {a.arg for a in sub.args.args}
                if isinstance(sub, ast.FunctionDef):
                    local.add(sub.name)
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                local.add(sub.id)
            if isinstance(sub, ast.comprehension):
                for target in ast.walk(sub.target):
                    if isinstance(target, ast.Name):
                        local.add(target.id)
            if isinstance(sub, ast.ExceptHandler) and sub.name:
                local.add(sub.name)
            if isinstance(sub, ast.withitem) and isinstance(sub.optional_vars, ast.Name):
                local.add(sub.optional_vars.id)
        for sub in ast.walk(fn):
            if (isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                    and sub.id not in globs and sub.id not in local):
                unresolved.add(sub.id)
    return unresolved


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


def _finding(finding_id: str = "F1", severity: str = "Blocker") -> dict:
    return {
        "finding_id": finding_id,
        "severity": severity,
        "category": "contract",
        "claim": "missing guard",
        "evidence": "line 1",
        "suggested_fix": "add guard",
    }


def _r1(seat: str = "REVIEW-1", family: str = "family-a",
        verdict: str = "PASS", findings: list[dict] | None = None) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "verdict": verdict,
        "findings": findings or [],
    }


def _r2(seat: str = "REVIEW-1", family: str = "family-a",
        verdict: str = "PASS", cross: list[dict] | None = None,
        new_findings: list[dict] | None = None) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat}",
        "capability_tier": "tier_s1",
        "plan_sha256": PLAN_SHA,
        "r1_bundle_sha256": BUNDLE_SHA,
        "verdict": verdict,
        "cross_examinations": cross or [],
        "new_findings": new_findings or [],
    }


class DecompositionSizeAndBoundaryTests(unittest.TestCase):
    def test_module_and_function_line_limits_and_net_reduction(self) -> None:
        for filename in _MODULES:
            path = POLICY_DIR / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), MODULE_CAP, f"{filename} exceeds {MODULE_CAP}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{filename}:{name} exceeds {FUNC_CAP}L")
        source_lines = len(SOURCE_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(source_lines, SOURCE_CAP, "source exceeds 280L")
        self.assertGreaterEqual(
            BASELINE_SOURCE_LINES - source_lines, 800, "net reduction below 800L")
        for name, size in _function_line_spans(SOURCE_PATH):
            self.assertLessEqual(size, FUNC_CAP, f"source:{name} exceeds {FUNC_CAP}L")

    def test_architecture_alignment_and_l2_placement(self) -> None:
        arch = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertIs(arch["aligned"], True)
        self.assertEqual(arch["unmapped_modules"], [])
        self.assertEqual(arch["dependency_violations"], [])
        size = audit_python_size_and_bloat(REPO_ROOT)
        self.assertTrue(size["ok"])
        self.assertEqual(size["function_violations"], [])
        self.assertEqual(size["legacy_growth_violations"], [])
        self.assertEqual(size["file_hard_violations"], [])
        l2_modules = next(
            layer["modules"] for layer in arch["layers"]
            if layer["layer_id"] == "2_scheduler_quorum_and_config"
        )
        for filename in _MODULES:
            self.assertIn(f"synodx/policy/{filename}", l2_modules)
        self.assertIn("synodx/plan_cross_review_policy.py", l2_modules)

    def test_ast_zero_backreference_acyclic_dag_and_no_undefined_globals(self) -> None:
        graph: dict[str, set[str]] = {}
        for filename, expected in _EXPECTED_SIBLINGS.items():
            path = (SOURCE_PATH if filename == "plan_cross_review_policy.py"
                    else POLICY_DIR / filename)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for target in _import_targets(tree):
                self.assertNotIn("plan_cross_review_policy", target,
                                 f"{filename} back-references source")
            siblings = _sibling_imports(tree)
            self.assertEqual(siblings, expected, filename)
            self.assertEqual(_undefined_globals(tree), set(), filename)
            graph[filename[:-3]] = {name for name in siblings}
        _assert_acyclic(graph)
        self.assertEqual(graph["plan_review_policy_primitives"], set())
        self.assertEqual(graph["plan_review_visibility_and_seats"],
                         {"plan_review_policy_primitives", "plan_review_convergence"})

    def test_all_69_baseline_symbols_reexported_with_identity(self) -> None:
        all_owned = [name for names in _BASELINE_SYMBOLS.values() for name in names]
        self.assertEqual(len(all_owned), 69)
        self.assertEqual(len(set(all_owned)), 69)
        for filename, names in _BASELINE_SYMBOLS.items():
            owner = _MODULES[filename]
            for name in names:
                with self.subTest(module=filename, symbol=name):
                    self.assertTrue(hasattr(owner, name), f"{filename} missing {name}")
                    self.assertIs(getattr(source, name), getattr(owner, name), name)
        for name in (
            "PlanCrossReviewPolicyError", "PLAN_STATES", "TERMINAL_STATES",
            "ALLOWED_TRANSITIONS", "CROSS_REVIEW_MODES", "VALID_ADVISORY_VERDICTS",
            "_AUDITOR_TIERS", "_default_min_tier",
        ):
            self.assertTrue(hasattr(source, name), name)
        self.assertIs(source.PlanCrossReviewPolicyError, primitives.PlanCrossReviewPolicyError)
        self.assertIs(source._default_min_tier, visibility_and_seats._default_min_tier)
        self.assertTrue(issubclass(source.PlanCrossReviewPolicyError, ValueError))
        self.assertIs(source.PLAN_STATES, primitives.PLAN_STATES)
        self.assertEqual(set(source.ALLOWED_TRANSITIONS), source.PLAN_STATES)
        self.assertTrue(source.TERMINAL_STATES.issubset(source.PLAN_STATES))


class IndependentImportOrderTests(unittest.TestCase):
    def test_bidirectional_subprocess_imports_and_shared_identity(self) -> None:
        check = (
            "src = importlib.import_module('synodx.plan_cross_review_policy')\n"
            "prim = importlib.import_module('synodx.policy.plan_review_policy_primitives')\n"
            "vis = importlib.import_module('synodx.policy.plan_review_visibility_and_seats')\n"
            "assert src.PlanCrossReviewPolicyError is prim.PlanCrossReviewPolicyError\n"
            "assert src.PLAN_STATES is prim.PLAN_STATES\n"
            "assert src._default_min_tier is vis._default_min_tier\n"
            "assert src.round_visibility is vis.round_visibility\n"
        )
        orders = (
            "importlib.import_module('synodx.plan_cross_review_policy')",
            "importlib.import_module('synodx.policy.plan_review_policy_primitives')",
            "importlib.import_module('synodx.policy.plan_review_submissions')",
            "importlib.import_module('synodx.policy.plan_review_r2_submissions')",
            "importlib.import_module('synodx.policy.plan_review_convergence')",
            "importlib.import_module('synodx.policy.plan_review_visibility_and_seats')",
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
    def test_r1_semantic_anchor_and_trigger_paths(self) -> None:
        anchor = source.normalize_semantic_anchor({
            "plan_id": "plan-1",
            "plan_sha256": PLAN_SHA,
            "base_commit": BASE_COMMIT,
            "goal_digest": "d" * 64,
            "acceptance_criteria": ["all gates pass"],
        })
        self.assertEqual(anchor["schema"], "semantic-anchor/1")
        self.assertEqual(anchor["acceptance_criteria"], ["all gates pass"])
        r1 = source.normalize_r1_submission(
            _r1(findings=[_finding()]),
            expected_plan_sha256=PLAN_SHA,
            tainted_families=frozenset({"author-family"}),
            existing_submissions=[],
            required_seats=("REVIEW-1", "REVIEW-2"),
        )
        self.assertEqual(r1["capability_tier"], "tier_s1")
        self.assertEqual(len(r1["findings"]), 1)
        with self.assertRaises(source.PlanCrossReviewPolicyError) as ctx:
            source.normalize_r1_submission(
                _r1(seat="ADVISORY-1", findings=[]),
                expected_plan_sha256=PLAN_SHA,
                tainted_families=frozenset(),
                existing_submissions=[],
                required_seats=("REVIEW-1", "ADVISORY-1"),
            )
        self.assertEqual(ctx.exception.code, "advisory_seat_forbidden_in_formal_quorum")
        self.assertEqual(source.should_trigger_r2([r1], "always"), (True, "mode_always"))
        self.assertEqual(source.should_trigger_r2([r1], "off"), (False, "mode_off"))
        self.assertEqual(
            source.should_trigger_r2([_r1(findings=[])], "on_disagreement"),
            (False, "unanimous_clean_r1"),
        )

    def test_r2_and_advisory_submission_paths(self) -> None:
        r1 = _r1(findings=[_finding("F1", "Major")])
        r2 = source.normalize_r2_submission(
            _r2(seat="REVIEW-2", family="family-b",
                cross=[{
                    "finding_ref": "F1",
                    "stance": "endorse",
                    "rationale": "confirmed",
                    "author_seat": "REVIEW-1",
                }],
                new_findings=[_finding("F2", "Minor")]),
            expected_plan_sha256=PLAN_SHA,
            expected_r1_bundle_sha256=BUNDLE_SHA,
            known_finding_ids={"F1"},
            r1_seat_owners={"REVIEW-1": "family-a", "REVIEW-2": "family-b"},
            tainted_families=frozenset({"author-family"}),
            existing_r2=[],
            allowed_seats=("REVIEW-1", "REVIEW-2"),
        )
        self.assertEqual(r2["cross_examinations"][0]["stance"], "endorse")
        self.assertEqual(r2["new_findings"][0]["finding_id"], "F2")
        with self.assertRaises(source.PlanCrossReviewPolicyError) as ctx:
            source.normalize_r2_submission(
                _r2(seat="REVIEW-2", family="family-b",
                    cross=[{"finding_ref": "F1", "stance": "challenge",
                            "rationale": "self", "author_seat": "REVIEW-2"}]),
                expected_plan_sha256=PLAN_SHA,
                expected_r1_bundle_sha256=BUNDLE_SHA,
                known_finding_ids={"F1"},
                r1_seat_owners={"REVIEW-1": "family-a", "REVIEW-2": "family-b"},
                tainted_families=frozenset(),
                existing_r2=[],
                allowed_seats=("REVIEW-1", "REVIEW-2"),
            )
        self.assertEqual(ctx.exception.code, "self_cross_examination_forbidden")
        advisory = source.normalize_advisory_submission(
            {
                "seat": "ADVISORY-1", "origin_family": "family-c", "actor_id": "a1",
                "capability_tier": "tier_s1", "plan_sha256": PLAN_SHA,
                "verdict": "CONCERNS", "findings": [],
            },
            expected_plan_sha256=PLAN_SHA,
            existing_advisory_submissions=[],
            existing_formal_finding_ids={"F1", "F2"},
            allowed_formal_seats=("REVIEW-1", "REVIEW-2"),
        )
        self.assertEqual(advisory["voting_weight"], 0)
        self.assertIs(advisory["advisory_only"], True)
        self.assertIsInstance(r1, dict)

    def test_convergence_and_owner_resolution_paths(self) -> None:
        resolution = source.normalize_owner_resolution({
            "action": "retracted_with_counter_evidence",
            "finding_id": "F1",
            "evidence": "counter proof",
        })
        self.assertEqual(resolution["finding_ids"], ["F1"])
        convergent = source.evaluate_plan_convergence({
            "required_seats": ["REVIEW-1", "REVIEW-2"],
            "r1_submissions": [
                _r1("REVIEW-1", "family-a", findings=[_finding("F1", "Blocker")]),
                _r1("REVIEW-2", "family-b"),
            ],
            "r2_submissions": [
                _r2("REVIEW-1", "family-a", cross=[{
                    "finding_ref": "F1", "stance": "retract", "rationale": "proven",
                }]),
                _r2("REVIEW-2", "family-b"),
            ],
            "owner_resolution": resolution,
        })
        self.assertEqual(convergent["converged_status"], "approved")
        self.assertEqual(convergent["open_blocker_ids"], [])
        self.assertTrue(convergent["all_required_seats_voted"])
        dissent = source.evaluate_plan_convergence({
            "required_seats": ["REVIEW-1", "REVIEW-2", "SUP-1"],
            "r1_submissions": [
                _r1("REVIEW-1", "family-a", "HOLD"),
                _r1("REVIEW-2", "family-b"),
                _r1("SUP-1", "family-c"),
            ],
            "r2_submissions": [],
        })
        self.assertEqual(dissent["converged_status"], "changes_requested")
        self.assertTrue(dissent["majority_override_blocked"])

    def test_visibility_and_seat_replacement_paths(self) -> None:
        record = {
            "plan_id": "plan-1",
            "plan_sha256": PLAN_SHA,
            "state": "r1_blind",
            "required_seats": ["REVIEW-1", "REVIEW-2"],
            "r1_submissions": [_r1("REVIEW-1", "family-a")],
            "advisory_submissions": [{"seat": "ADVISORY-1", "verdict": "CLEAR"}],
        }
        self.assertFalse(source.is_r1_actually_sealed(record))
        viewer = source.round_visibility(record, actor_role="viewer")
        self.assertTrue(viewer["blind_isolated"])
        self.assertEqual(viewer["advisory_count"], 1)
        owner = source.round_visibility(record, actor_role="owner")
        self.assertEqual(owner["r1_pending_seats"], ["REVIEW-2"])
        sealed = dict(record, state="r2_cross", r2_submissions=[])
        self.assertTrue(source.is_r1_actually_sealed(sealed))
        sealed_viewer = source.round_visibility(sealed, actor_role="viewer")
        self.assertEqual(sealed_viewer["r1_count"], 1)
        self.assertEqual(sealed_viewer["converged_status"], "changes_requested")
        self.assertEqual(source._default_min_tier("REVIEW-1"), "tier_s1")
        seats = source.select_cross_review_seats(
            [
                {"seat": "REVIEW-1", "origin_family": "family-a", "capability_tier": "tier_s1"},
                {"seat": "REVIEW-2", "origin_family": "family-b", "capability_tier": "tier_s1"},
            ],
            [{"origin_family": "family-c", "capability_tier": "tier_s1", "available": True}],
            tainted_families=frozenset({"author-family"}),
            unavailable_seats=frozenset({"REVIEW-2"}),
        )
        self.assertEqual(seats["kept_seats"], ["REVIEW-1"])
        self.assertEqual(seats["replaced_seats"], ["REVIEW-2"])
        self.assertEqual(seats["seats"][1]["origin_family"], "family-c")
        self.assertIs(seats["seats"][1]["replacement"], True)


if __name__ == "__main__":
    unittest.main()
