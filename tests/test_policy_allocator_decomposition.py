"""Decomposition contract tests for WP-P3S2-4-POLICY-ALLOCATOR-SPLIT."""

from __future__ import annotations

import ast
import builtins
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from synodx import capability_discovery_allocator as cda
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.code_size_and_bloat_gate import audit_python_size_and_bloat
from synodx.policy import (
    allocator_shortage_policy as sp,
    allocator_trait_stats as ts,
    allocator_work_diagnostics as wd,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "synodx" / "policy"
SOURCE_PATH = REPO_ROOT / "synodx" / "capability_discovery_allocator.py"
BASELINE_SOURCE_LINES = 3799
SOURCE_CAP = 3250
NET_REDUCTION_MIN = 549
MODULE_CAP = 380
FUNC_CAP = 100

_MODULES = {
    "allocator_shortage_policy.py": sp,
    "allocator_trait_stats.py": ts,
    "allocator_work_diagnostics.py": wd,
}

_SHARED_CONSTANTS = {
    "allocator_shortage_policy.py": (
        "AllocationHoldError", "EXECUTION_RANK", "ROLE_RANK",
        "ADVISORY_ROLE_PREFIX", "VALID_QUORUM_SHORTAGE_STRATEGIES",
        "P1_OBJECTIVE_DEFAULTS", "_P1_OBJECTIVE_KEYS",
        "_ALLOWED_DEGRADED_TIERS", "_CAPABILITY_CANDIDATE_FIELDS",
    ),
    "allocator_trait_stats.py": (
        "_PACKAGE_CANCELLED_CODES", "_PACKAGE_CANCELLED_STATES",
        "_PACKAGE_NON_EXECUTED_STATES", "_SAMPLE_SCOPE_MERGED_EXEC_ROLES",
    ),
    "allocator_work_diagnostics.py": ("_FILTER_REASON_ORDER",),
}

_MIGRATED_FUNCTIONS = {
    "allocator_shortage_policy.py": (
        "execution_rank", "_is_audit", "_profile_id", "_tier", "_stripped_set",
        "_configured_quorum_pair", "_has_capability_context",
        "_normalized_role_requirements", "_capability_snapshot_context",
        "_snapshot_digest", "_decision_id", "_advisory_summary_rows",
        "_validate_degraded_fallback_tiers", "_validate_shortage_preconditions",
        "_build_shortage_result", "_digest_capability_kwargs",
        "_shortage_effective_tainted", "_qualified_s1_families",
        "_shortage_forward_kwargs", "_shortage_effective_quorum",
    ),
    "allocator_trait_stats.py": (
        "_diag_family", "_diag_key", "_diag_model", "_diag_pool", "_diag_tier",
        "_public_coding_score", "_public_coding_fallback_reason", "_record_role",
        "_is_recent_execution_record", "_record_timestamp", "_record_task_trait",
        "_record_effective_ok", "_record_verification", "_record_fingerprint",
        "_ordered_recent_samples", "_candidate_trait_stats", "_recent_success_stats",
        "_recent_success_rate", "_package_weights", "_package_prior_audit",
        "_combo_selection", "_prior_version", "_work_score", "_plan_score",
        "_routing_entry", "_routing",
    ),
    "allocator_work_diagnostics.py": (
        "_is_work_row", "_work_row_permitted_roles", "_package_work_tier_mismatches",
        "_merge_work_reason_diag", "_merge_work_tier_mismatch_diag", "_circuit_event",
        "_filter_work_combos", "_merge_work_circuit_diag", "_merge_work_diagnostics",
    ),
}

_FORBIDDEN_IMPORT_TOKENS = (
    "capability_discovery_allocator", "dispatch_analytics", "dispatch_command",
    "layered_config_manager", "storage", "orchestration", "telemetry", "interfaces",
)


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _imported_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.append(("." * node.level) + (node.module or ""))
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return names


def _undefined_globals(path: Path, tree: ast.AST) -> set[str]:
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


def _row(profile: str, family: str, *, pool: str, model: str,
         tier: str = "tier_e1", cost: float = 0.0, work: bool = True) -> dict:
    return {
        "profile_id": profile, "runtime_id": "runtime", "model_id": model,
        "permission_set_id": ("verified_isolated_worktree_write" if work
                              else "readonly_zero_shell_zero_write"),
        "evidence_tier": ("verified_isolated_write" if work
                          else "verified_readonly_invocation"),
        "origin_family": family, "backend_pool_id": pool, "tier": tier,
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 2000, "credit_multiplier": cost,
        "supported_efforts": ["high"],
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
        self.assertLessEqual(source_lines, SOURCE_CAP, "capability_discovery_allocator.py exceeds 3250L")
        self.assertGreaterEqual(
            BASELINE_SOURCE_LINES - source_lines, NET_REDUCTION_MIN,
            "capability_discovery_allocator.py net reduction below 549L",
        )
        for name, size in _function_line_spans(SOURCE_PATH):
            self.assertLessEqual(size, FUNC_CAP, f"source:{name} exceeds {FUNC_CAP}L")

    def test_architecture_and_size_gates_all_green(self) -> None:
        arch = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(arch["aligned"])
        self.assertEqual(arch["unmapped_modules"], [])
        self.assertEqual(arch["dependency_violations"], [])
        l2_modules = next(
            layer["modules"] for layer in arch["layers"]
            if layer["layer_id"] == "2_scheduler_quorum_and_config"
        )
        for filename in _MODULES:
            self.assertIn(f"synodx/policy/{filename}", l2_modules)
        size = audit_python_size_and_bloat(REPO_ROOT)
        self.assertTrue(size["ok"])
        self.assertEqual(size["function_violations"], [])
        self.assertEqual(size["legacy_growth_violations"], [])
        self.assertEqual(size["file_hard_violations"], [])

    def test_ast_no_backreference_no_l3plus_imports_and_no_undefined_globals(self) -> None:
        for filename in _MODULES:
            path = POLICY_DIR / filename
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for imp in _imported_names(tree):
                for token in _FORBIDDEN_IMPORT_TOKENS:
                    self.assertNotIn(token, imp, f"{filename} forbidden import {imp}")
                self.assertNotIn("Path.resolve", path.read_text(encoding="utf-8"))
            self.assertEqual(_undefined_globals(path, tree), set(), filename)
            for name in _MIGRATED_FUNCTIONS[filename]:
                self.assertTrue(hasattr(cda, name), f"source missing {name}")
                self.assertTrue(hasattr(_MODULES[filename], name), f"owner missing {name}")

    def test_reexport_identity_for_shared_constants_and_functions(self) -> None:
        for filename, names in _SHARED_CONSTANTS.items():
            owner = _MODULES[filename]
            for name in names:
                self.assertIs(getattr(cda, name), getattr(owner, name), name)
        # 直接重导出的一对一函数保持 is 同一性；注入回调的薄包装在下方单独验证。
        wrappers = {
            "_is_audit", "_capability_snapshot_context", "_normalized_role_requirements",
            "_snapshot_digest", "_build_shortage_result",
            "_shortage_effective_tainted", "_qualified_s1_families",
            "_work_score", "_package_work_tier_mismatches", "_filter_work_combos",
        }
        for filename, names in _MIGRATED_FUNCTIONS.items():
            owner = _MODULES[filename]
            for name in names:
                if name not in wrappers:
                    self.assertIs(getattr(cda, name), getattr(owner, name), name)

    def test_independent_import_orders_in_fresh_subprocesses(self) -> None:
        orders = (
            "import synodx.policy.allocator_shortage_policy; "
            "import synodx.policy.allocator_trait_stats; "
            "import synodx.policy.allocator_work_diagnostics; "
            "import synodx.capability_discovery_allocator",
            "import synodx.capability_discovery_allocator; "
            "import synodx.policy.allocator_work_diagnostics; "
            "import synodx.policy.allocator_trait_stats; "
            "import synodx.policy.allocator_shortage_policy",
        )
        check = (
            "import synodx.capability_discovery_allocator as cda\n"
            "from synodx.policy import allocator_shortage_policy as sp\n"
            "from synodx.policy import allocator_trait_stats as ts\n"
            "from synodx.policy import allocator_work_diagnostics as wd\n"
            "assert cda.AllocationHoldError is sp.AllocationHoldError\n"
            "assert cda.ROLE_RANK is sp.ROLE_RANK\n"
            "assert cda.P1_OBJECTIVE_DEFAULTS is sp.P1_OBJECTIVE_DEFAULTS\n"
            "assert cda._candidate_trait_stats is ts._candidate_trait_stats\n"
            "assert cda._merge_work_diagnostics is wd._merge_work_diagnostics\n"
            "assert cda._decision_id is sp._decision_id\n"
        )
        for order in orders:
            with self.subTest(order=order):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_thin_wrappers_execute_real_callback_paths(self) -> None:
        candidate = _row("work", "f_exec", pool="pool_a", model="m_a", cost=0.0)
        audit = _row("audit", "f_audit", pool="pool_b", model="m_b",
                     tier="tier_s1", work=False)
        self.assertTrue(cda._is_audit(audit, frozenset(), req=3))
        self.assertFalse(cda._is_audit(candidate, frozenset(), req=3))
        ctx = cda._capability_snapshot_context(
            [audit], audit_roles=("REVIEW-1",), advisory_seat_count=1,
            audit_role_requirements={"REVIEW-1": {"required_tool_access": "readonly_repo"}},
        )
        self.assertEqual(ctx["schema_version"], 2)
        self.assertIn("REVIEW-1", ctx["audit_role_requirements"])
        audits = [
            _row(f"audit_{i}", f"f_audit_{i}", pool=f"pool_{i}",
                 model=f"m_{i}", tier="tier_s1", work=False)
            for i in range(3)
        ]
        tainted = cda._shortage_effective_tainted(
            [candidate, *audits], ("EXEC-E1",), ("REVIEW-1",), ("SUP-1",),
            {"max_credit_multiplier": 0.85})
        self.assertIn("f_exec", tainted)
        kept, open_rows, events = cda._filter_work_combos(
            [("EXEC-E1", candidate)],
            {"cost_balance_mode": "weighted_then_cost"}, (), "proj", None)
        self.assertEqual(kept, [("EXEC-E1", candidate)])
        self.assertEqual(open_rows, [])
        self.assertEqual(events, [])


class R1B01CallbackInjectionRegressionTests(unittest.TestCase):
    """R1-B01：兼容包装默认注入 _role_audit_requirement，消除 v2 shortage TypeError。"""

    def test_direct_calls_inject_role_audit_requirement_callback(self) -> None:
        pool = [_row("audit_1", "f_audit_1", pool="pool_b", model="m_b",
                     tier="tier_s1", work=False)]
        role_reqs = {"REVIEW-1": {"required_tool_access": "readonly_repo"}}
        digest = cda._snapshot_digest(pool, [], audit_role_requirements=role_reqs)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        expected = sp._snapshot_digest(
            pool, [], audit_role_requirements=role_reqs,
            role_audit_requirement_fn=cda._role_audit_requirement)
        self.assertEqual(digest, expected)
        requirements = cda._normalized_role_requirements(
            role_reqs, ("REVIEW-1",), 0, "any", "any", False, None)
        self.assertEqual(requirements["REVIEW-1"]["required_tool_access"], "readonly_repo")
        self.assertEqual(requirements, sp._normalized_role_requirements(
            role_reqs, ("REVIEW-1",), 0, "any", "any", False, None,
            role_audit_requirement_fn=cda._role_audit_requirement))

    def test_dispatch_seats_shortage_snapshot_v2_for_both_strategies(self) -> None:
        from synodx import dispatch_seats
        role_reqs = {"REVIEW-1": {"required_tool_access": "readonly_repo"}}
        candidates = [_row("audit_1", "f_audit_1", pool="pool_b", model="m_b",
                           tier="tier_s1", work=False)]
        base_kwargs = {"now_ts": 1000, "max_credit_multiplier": 0.85}
        selection = {"cost_balance_mode": "weighted_then_cost"}
        prepared = cda._prepare_pool(
            cda._ensure_generation_ranks(candidates), 1000, 0.85, (), (), None)
        digest = cda._snapshot_digest(prepared, ["f_exec"], audit_role_requirements=role_reqs)
        for strategy in ("advisory_plus_1r1s", "advisory_plus_2r1s_degraded"):
            with self.subTest(strategy=strategy):
                allocation = {"quorum_shortage_resolution": {
                    "triggered": True, "schema_version": 2, "strategy": strategy,
                    "tainted_families": ["f_exec"], "audit_role_requirements": role_reqs,
                    "capability_snapshot_digest": digest, "allocation_decision_id": "alloc-1",
                }}
                snapshot = dispatch_seats._build_shortage_capability_snapshot(
                    allocation, candidates, base_kwargs, selection)
                self.assertEqual(snapshot["schema_version"], 2)
                self.assertEqual(snapshot["capability_snapshot_digest"], digest)


class FreeTrialCircuitPatchPenetrationTests(unittest.TestCase):
    """§3.6 第 7 行：patch 源模块 evaluate_free_trial_circuit 穿透真实筛选路径。"""

    def _combos(self) -> list[tuple[str, dict]]:
        return [
            ("EXEC-E1", _row("free_e1", "f_free", pool="free_pool",
                             model="m_free", cost=0.0)),
            ("EXEC-E1", _row("paid_e1", "f_paid", pool="paid_pool",
                             model="m_paid", cost=0.4)),
        ]

    def test_patch_penetrates_filter_work_combos_real_filtering_path(self) -> None:
        combos = self._combos()
        kwargs = {
            "cost_balance_mode": "free_first_weighted",
            "task_trait": "trait-a",
            "now_ts": 1000,
            "cascade_routing_policy": {"circuit_breaker_enabled": True},
        }
        circuit = {
            "state": "open", "skip_free_trial": True, "sample_count": 5,
            "pass_count": 0, "pass_rate": 0.0, "reason": "patched_circuit_open",
        }
        with mock.patch(
            "synodx.capability_discovery_allocator.evaluate_free_trial_circuit",
            return_value=circuit,
        ) as patched:
            kept, open_rows, events = cda._filter_work_combos(
                combos, kwargs, (), "proj", None)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(kept, [combos[1]])
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]["profile_id"], "free_e1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["state"], "open")
        self.assertEqual(events[0]["reason"], "patched_circuit_open")

    def test_patch_penetrates_allocate_package_topology_end_to_end(self) -> None:
        audits = [
            _row(f"audit_{i}", f"f{i}", pool=f"audit_pool_{i}",
                 model=f"m_audit_{i}", tier="tier_s1", cost=0.0, work=False)
            for i in range(4)
        ]
        candidates = audits + [
            _row("free_e1", "f_free", pool="free_pool", model="m_free", cost=0.0),
            _row("paid_e1", "f_paid", pool="paid_pool", model="m_paid", cost=0.4),
        ]
        circuit = {
            "state": "open", "skip_free_trial": True, "sample_count": 5,
            "pass_count": 0, "pass_rate": 0.0, "reason": "patched_e2e",
        }
        with mock.patch(
            "synodx.capability_discovery_allocator.evaluate_free_trial_circuit",
            return_value=circuit,
        ) as patched:
            result = cda.allocate_package_topology(
                candidates, eligible_exec_roles=("EXEC-E1",),
                cost_balance_mode="free_first_weighted", task_trait="trait-a",
                cascade_routing_policy={"circuit_breaker_enabled": True},
                project_id="proj",
            )
        self.assertGreaterEqual(patched.call_count, 1)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "paid_e1")
        self.assertIn("free_trial_circuit_open", {
            reason for row in result["selection_diagnostics"]["filtered_out"]
            for reason in row["reasons"]
        })


if __name__ == "__main__":
    unittest.main()
