"""Decomposition contract tests for WP-P3S3-4-ORCHESTRATION-DISPATCH-SEATS."""

import ast
import builtins
import hashlib
import inspect
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_seats as ds
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.capability_discovery_allocator import (
    allocate_diverse_topology, allocate_package_topology,
)
from synodx.code_size_and_bloat_gate import audit_python_size_and_bloat
from synodx.orchestration import (
    seat_coverage_probes as cov,
    seat_free_first_probe as ff,
    seat_probe_cooldown as cd,
    seat_probe_simulation as sim,
    seat_selection_diagnostics as diag,
)

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "synodx" / "orchestration"
SOURCE = ROOT / "synodx" / "dispatch_seats.py"
BASELINE_LINES = 2801
SOURCE_CAP = 1880
MIN_NET_REDUCTION = 921
MODULE_CAP = 380
FUNC_CAP = 100
SELECT_SEATS_SHA256 = "34b393cf3a5904355913b2c0562e6762ec2261e4c3e7c79244b8be32b2eb76b9"

_MODULES = {
    "seat_selection_diagnostics.py": diag,
    "seat_probe_simulation.py": sim,
    "seat_probe_cooldown.py": cd,
    "seat_free_first_probe.py": ff,
    "seat_coverage_probes.py": cov,
}
_DIAG_FUNCS = (
    "_invoke_allocator", "_seat_row", "_hold_gaps", "_enforce_flag",
    "_skip_diagnostic_reason", "_diagnostic_rows_from_skipped",
    "_merge_diagnostic_rows", "_without_prior_usage_winner", "_sorted_names",
    "_build_selection_diagnostics", "_apply_audit_occupancy",
    "_normalize_degraded_fallback_tiers", "_resolve_advisory_policy",
    "_package_gap_roles", "_pool_pressure_key", "_probe_candidate_order",
)
_SIM_FUNCS = (
    "_normalize_budget_state", "_probe_budget_summary",
    "_enabled_positive_weight_pools", "_sim_candidate_potential_fields",
    "_sim_candidate", "_simulate_allocation", "_is_pure_advisory_request",
    "_allocation_satisfies_request", "_simulate_ok",
    "_p1_audit_role_requirements", "_p1_candidate_matches_any_audit_role",
    "_priority1_candidates", "_priority1_order", "_minimal_probe_subset",
    "_greedy_pruned_keys", "_matched_binding_roles", "_collapse_probe_classes",
)
_CD_FUNCS = (
    "_find_probe_failure_row", "_claim_half_open_probe",
    "_release_half_open_claims", "_probe_failure_cooldown",
    "_has_probe_failed_cooldown", "_clear_probe_cooldown",
    "_apply_probe_side_effects",
)
_FF_FUNCS = (
    "_free_first_work_mode", "_circuit_broken_free_keys",
    "_circuit_eval_candidates", "_wanted_sim_candidates",
    "_eligible_sim_candidates", "_append_circuit_broken_skips",
    "_item_is_broken_work", "_entry_is_broken_work", "_free_seat_count",
    "_selected_work_is_free", "_simulation_selects_free", "_is_free_work_entry",
    "_free_first_probe_order", "_minimal_free_subset",
    "_free_first_probe_subset",
)
_COV_FUNCS = (
    "_coverage_audit_roles", "_item_matches_audit_role",
    "_coverage_item_allowed", "_priority1_missing_keys",
    "_plan_coverage_probes",
)
_MIGRATED = {
    "seat_selection_diagnostics.py": _DIAG_FUNCS,
    "seat_probe_simulation.py": _SIM_FUNCS,
    "seat_probe_cooldown.py": _CD_FUNCS,
    "seat_free_first_probe.py": _FF_FUNCS,
    "seat_coverage_probes.py": _COV_FUNCS,
}
_DEPS_FUNCS = {
    "seat_probe_simulation.py": (
        "_sim_candidate", "_simulate_allocation", "_simulate_ok",
        "_priority1_candidates", "_minimal_probe_subset", "_greedy_pruned_keys",
    ),
    "seat_probe_cooldown.py": (
        "_claim_half_open_probe", "_probe_failure_cooldown",
        "_clear_probe_cooldown", "_apply_probe_side_effects",
    ),
    "seat_free_first_probe.py": (
        "_circuit_broken_free_keys", "_circuit_eval_candidates",
        "_wanted_sim_candidates", "_eligible_sim_candidates",
        "_append_circuit_broken_skips", "_simulation_selects_free",
        "_is_free_work_entry", "_free_first_probe_order",
        "_minimal_free_subset", "_free_first_probe_subset",
    ),
    "seat_coverage_probes.py": (
        "_priority1_missing_keys", "_plan_coverage_probes",
    ),
}
_EXPECTED_SIBLINGS = {
    "seat_selection_diagnostics.py": set(),
    "seat_probe_simulation.py": {"seat_selection_diagnostics"},
    "seat_probe_cooldown.py": {"seat_selection_diagnostics"},
    "seat_free_first_probe.py": {"seat_selection_diagnostics", "seat_probe_simulation"},
    "seat_coverage_probes.py": {
        "seat_selection_diagnostics", "seat_probe_simulation",
        "seat_probe_cooldown", "seat_free_first_probe",
    },
}


def _function_spans(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _assigned_names(target):
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return {name for elt in target.elts for name in _assigned_names(elt)}
    return set()


def _undefined_globals(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    globs = set(dir(builtins))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            globs.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                globs |= _assigned_names(target)
        elif isinstance(node, ast.AnnAssign):
            globs |= _assigned_names(node.target)
        elif isinstance(node, ast.ImportFrom):
            globs.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            globs.update(alias.asname or alias.name.split(".")[0] for alias in node.names)

    def collect_locals(fn):
        local = {
            a.arg for a in (
                [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
                + ([fn.args.vararg] if fn.args.vararg else [])
                + ([fn.args.kwarg] if fn.args.kwarg else [])
            )
        }
        for sub in ast.walk(fn):
            if isinstance(sub, (ast.FunctionDef, ast.Lambda)):
                local.update(a.arg for a in sub.args.args)
                local.update(a.arg for a in sub.args.kwonlyargs)
                if isinstance(sub, ast.FunctionDef):
                    local.add(sub.name)
                if sub.args.vararg:
                    local.add(sub.args.vararg.arg)
                if sub.args.kwarg:
                    local.add(sub.args.kwarg.arg)
            elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                local.add(sub.id)
            elif isinstance(sub, ast.comprehension):
                for target in ast.walk(sub.target):
                    if isinstance(target, ast.Name):
                        local.add(target.id)
            elif isinstance(sub, ast.ExceptHandler) and sub.name:
                local.add(sub.name)
            elif isinstance(sub, ast.withitem) and isinstance(sub.optional_vars, ast.Name):
                local.add(sub.optional_vars.id)
        return local

    def check_fn(fn, enclosing_locals):
        local = enclosing_locals | collect_locals(fn)
        for child in ast.iter_child_nodes(fn):
            for sub in ast.walk(child):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if (isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                        and sub.id not in globs and sub.id not in local):
                    unresolved.add(sub.id)
        for sub in ast.walk(fn):
            if sub is not fn and isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_fn(sub, local)

    unresolved = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_fn(node, set())
    return unresolved


def _item(pool, model, *, kind="exec", family="fam-a", tier="tier_e1"):
    return {
        "pool": pool, "model": model,
        "evidence_tier": ds._WRITE if kind == "exec" else ds._READONLY,
        "kind": kind, "family": family, "tier": tier, "runtime_id": "rt1",
    }


def _coverage_ctx(*, free_first=False, package_mode=False, audit_only=False):
    wanted = {}
    quota = {}
    if audit_only:
        items = (_item("P1", "A1", kind="audit", family="fam-a", tier="tier_s1"),
                 _item("P2", "A2", kind="audit", family="fam-b", tier="tier_s1"))
        audit_roles = ("REVIEW-1", "REVIEW-2")
        exec_roles = ()
    else:
        items = (_item("P1", "M1"), _item("P2", "M2"))
        audit_roles = ()
        exec_roles = ("EXEC-E1",)
    for item in items:
        key = (item["pool"], item["model"], item["evidence_tier"])
        wanted[key] = item
        quota[(item["pool"], item["model"])] = {
            "quota_exhausted": False, "credit_multiplier": 0.0}
    selection = {
        "cost_balance_mode": "free_first_weighted" if free_first else "weighted_then_cost",
        "audit_role_min_rank": {}, "pool_usage_weights": {},
        "pool_gate_policy": {}, "advisory_seats_enabled": False,
        "advisory_seat_count": 0,
    }
    return {
        "selection": selection, "exec_roles": exec_roles,
        "audit_roles": audit_roles, "author_families": frozenset(),
        "now_ts": 1000, "max_credit_multiplier": None,
        "prior_usage": {}, "prior_audit": {},
        "pool_concurrency_limits": None, "wave_scoped_concurrency": True,
        "raw_profiles": [], "evidence_policy": {}, "enforce": False,
        "quota_low_pools": frozenset(), "wanted_map": wanted,
        "quota_evidence": quota, "hard_quota": {}, "multipliers": {},
        "budget_state": {"remaining": 5, "p1_used": 0, "p23_used": 0,
                         "probed_keys": set(), "failed_pools": set()},
        "prior_exec": {},
        "enabled_pools": ["P1", "P2"], "catalog_pools": {"P1", "P2"},
        "eager_background_probe": True, "package_mode": package_mode,
        "purpose": "work", "eligible_exec_roles": (),
        "min_exec_rank": 1, "recent_records": (), "project_id": None,
        "failed_attempts": (), "task_trait": "coding" if free_first else None,
    }


class SingletonAndSignatureContractTests(unittest.TestCase):
    def test_singleton_state_identity_and_unique_definition(self):
        self.assertIs(ds.AUDIT_OCCUPANCY, diag.AUDIT_OCCUPANCY)
        self.assertIs(ds._HALF_OPEN_LOCK, cd._HALF_OPEN_LOCK)
        self.assertIs(ds._HALF_OPEN_INFLIGHT, cd._HALF_OPEN_INFLIGHT)
        self.assertIs(ds._EXEC_ROLE_RANK, cov._EXEC_ROLE_RANK)
        self.assertIs(ds._QUARANTINE_FAILURES, cd._QUARANTINE_FAILURES)
        owners = {"AUDIT_OCCUPANCY": diag, "_HALF_OPEN_LOCK": cd,
                  "_HALF_OPEN_INFLIGHT": cd, "_EXEC_ROLE_RANK": cov}
        for name, owner in owners.items():
            hits = []
            for path in [SOURCE] + [ORCH / fn for fn in _MODULES]:
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in tree.body:
                    targets = []
                    if isinstance(node, ast.Assign):
                        for t in node.targets:
                            targets.extend(_assigned_names(t))
                    elif isinstance(node, ast.AnnAssign):
                        targets.extend(_assigned_names(node.target))
                    if name in targets:
                        hits.append(path.name)
            self.assertEqual(hits, [owner.__name__.split(".")[-1] + ".py"], name)

    def test_22_plus_1_source_wrappers_preserve_old_signatures(self):
        all_deps = [name for names in _DEPS_FUNCS.values() for name in names]
        self.assertEqual(len(all_deps), 22)
        for filename, names in _DEPS_FUNCS.items():
            owner = _MODULES[filename]
            for name in names:
                src_sig = inspect.signature(getattr(ds, name))
                mod_sig = inspect.signature(getattr(owner, name))
                self.assertNotIn("deps", src_sig.parameters, name)
                self.assertIn("deps", mod_sig.parameters, name)
                stripped = mod_sig.replace(
                    parameters=[p for p in mod_sig.parameters.values() if p.name != "deps"])
                self.assertEqual(str(src_sig), str(stripped), name)
        src_sig = inspect.signature(ds._without_prior_usage_winner)
        mod_sig = inspect.signature(diag._without_prior_usage_winner)
        self.assertNotIn("allocate_diverse_topology_fn", src_sig.parameters)
        self.assertIn("allocate_diverse_topology_fn", mod_sig.parameters)
        stripped = mod_sig.replace(
            parameters=[p for p in mod_sig.parameters.values()
                        if p.name != "allocate_diverse_topology_fn"])
        self.assertEqual(str(src_sig), str(stripped))

    def test_direct_reexport_identity_for_non_deps_migrated_functions(self):
        deps_set = {name for names in _DEPS_FUNCS.values() for name in names}
        deps_set.add("_without_prior_usage_winner")
        for filename, names in _MIGRATED.items():
            owner = _MODULES[filename]
            for name in names:
                self.assertTrue(hasattr(ds, name), name)
                self.assertTrue(hasattr(owner, name), name)
                if name not in deps_set:
                    self.assertIs(getattr(ds, name), getattr(owner, name), name)


class CallbackPenetrationTests(unittest.TestCase):
    def test_priority1_candidates_hits_both_branches(self):
        ctx = _coverage_ctx(free_first=True)
        valid_key = ("P1", "M1", ds._WRITE)
        missing_key = ("P2", "M2", ds._WRITE)
        with mock.patch.object(ds, "_candidate", wraps=ds._candidate) as cand, \
                mock.patch.object(ds, "_resolve_cost", wraps=ds._resolve_cost) as cost:
            base, missing = ds._priority1_candidates(
                ctx, {valid_key: {"expires_at": 1001}}, {valid_key}, ctx["wanted_map"])
        self.assertEqual(len(base), 1)
        self.assertEqual([key for key, _row in missing], [missing_key])
        self.assertEqual(cand.call_count, 2)
        self.assertEqual(cost.call_count, 2)

    def test_apply_probe_side_effects_hits_clear_and_failure_branches(self):
        ok_item = _item("P1", "M1")
        bad_item = _item("P2", "M2")
        key_ok = ("P1", "M1", ds._WRITE)
        key_bad = ("P2", "M2", ds._WRITE)
        with tempfile.TemporaryDirectory() as tmp:
            ctx = {"budget_state": {"probed_keys": set(), "failed_pools": set()},
                   "expected_fps": {key_ok: "fp-1", key_bad: "fp-2"},
                   "project_root": Path(tmp), "now_ts": 1000}
            probes = {key_ok: {"ok": True}, key_bad: {"ok": False, "failure_reason": "timeout"}}
            with mock.patch.object(ds, "_extract_fingerprint_str",
                                   wraps=ds._extract_fingerprint_str) as fp:
                warning_map = ds._apply_probe_side_effects(
                    [ok_item, bad_item], probes, ctx, [])
        self.assertEqual(fp.call_count, 2)
        self.assertEqual(ctx["budget_state"]["probed_keys"], {key_ok, key_bad})
        self.assertIn("P2", ctx["budget_state"]["failed_pools"])
        self.assertEqual(warning_map, {})

    def test_append_circuit_broken_skips_hits_resolve_cost_and_fingerprint(self):
        ctx = _coverage_ctx(free_first=True, package_mode=True)
        wanted = ctx["wanted_map"]
        skipped = {}
        with mock.patch.object(ds, "_resolve_cost", wraps=ds._resolve_cost) as cost, \
                mock.patch.object(ds, "_extract_fingerprint_str",
                                  wraps=ds._extract_fingerprint_str) as fp:
            ds._append_circuit_broken_skips(ctx, wanted, skipped, {})
        self.assertEqual(cost.call_count, 2)
        self.assertGreaterEqual(fp.call_count, 2)

    def test_priority1_missing_keys_three_branches_penetrate_allocators(self):
        cases = (
            ("ordinary", {}, "allocate_diverse_topology"),
            ("free_first", {"free_first": True}, "allocate_diverse_topology"),
            ("package", {"package_mode": True, "free_first": True},
             "allocate_package_topology"),
        )
        for label, flags, alloc_name in cases:
            with self.subTest(branch=label):
                ctx = _coverage_ctx(**flags)
                eligible = dict(ctx["wanted_map"])
                with mock.patch(
                        f"synodx.dispatch_seats.{alloc_name}",
                        wraps=(allocate_diverse_topology if alloc_name.endswith("diverse_topology")
                               else allocate_package_topology)) as alloc:
                    out = ds._priority1_missing_keys(ctx, {}, set(), eligible)
                self.assertGreater(alloc.call_count, 0, label)
                self.assertIsInstance(out, list)
        ctx = _coverage_ctx(audit_only=True)
        with mock.patch("synodx.dispatch_seats.allocate_diverse_topology",
                        wraps=allocate_diverse_topology) as alloc:
            out = ds._priority1_missing_keys(ctx, {}, set(), dict(ctx["wanted_map"]))
        self.assertGreater(alloc.call_count, 0)
        self.assertEqual(len(out), 2)

    def test_without_prior_usage_winner_dynamic_patch_penetration(self):
        item = _item("P1", "M1")
        key = (item["pool"], item["model"])
        cand = ds._candidate(item, {"expires_at": 1001},
                             {"quota_exhausted": False, "credit_multiplier": 0.0},
                             0.0, "declared")
        kwargs = {"prior_pool_usage": None, "now_ts": 1000,
                  "max_credit_multiplier": 0.85, "audit_role_min_rank": {},
                  "pool_usage_weights": None, "pool_gate_policy": {},
                  "cost_balance_mode": "weighted_then_cost", "audit_roles": (),
                  "exec_roles": ("EXEC-E1",)}
        with mock.patch("synodx.dispatch_seats.allocate_diverse_topology",
                        wraps=allocate_diverse_topology) as alloc:
            winner = ds._without_prior_usage_winner([cand], kwargs, ("EXEC-E1",))
        self.assertEqual(alloc.call_count, 1)
        self.assertEqual(winner, {"pool": key[0], "model_id": key[1]})

    def test_without_prior_usage_winner_requires_allocator_callback_fail_closed(self):
        """R1-B01: 缺失回调必须 fail-closed，绝不回退全局分配器。"""
        item = _item("P1", "M1")
        cand = ds._candidate(item, {"expires_at": 1001},
                             {"quota_exhausted": False, "credit_multiplier": 0.0},
                             0.0, "declared")
        kwargs = {"prior_pool_usage": None, "now_ts": 1000,
                  "max_credit_multiplier": 0.85, "audit_role_min_rank": {},
                  "pool_usage_weights": None, "pool_gate_policy": {},
                  "cost_balance_mode": "weighted_then_cost", "audit_roles": (),
                  "exec_roles": ("EXEC-E1",)}
        with mock.patch(
                "synodx.capability_discovery_allocator.allocate_diverse_topology",
                wraps=allocate_diverse_topology) as alloc:
            with self.subTest(case="omitted_callback"):
                with self.assertRaises(ValueError) as ctx:
                    diag._without_prior_usage_winner([cand], kwargs, ("EXEC-E1",))
                self.assertEqual(str(ctx.exception),
                                 "allocate_diverse_topology_fn_required")
            with self.subTest(case="explicit_none_callback"):
                with self.assertRaises(ValueError) as ctx:
                    diag._without_prior_usage_winner(
                        [cand], kwargs, ("EXEC-E1",),
                        allocate_diverse_topology_fn=None)
                self.assertEqual(str(ctx.exception),
                                 "allocate_diverse_topology_fn_required")
            self.assertEqual(alloc.call_count, 0)


class FailClosedAndStaticBoundaryTests(unittest.TestCase):
    def test_submodule_deps_none_fail_closed_for_all_22_functions(self):
        total = 0
        for filename, names in _DEPS_FUNCS.items():
            owner = _MODULES[filename]
            for name in names:
                sig = inspect.signature(getattr(owner, name))
                args = [None] * sum(
                    1 for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                  inspect.Parameter.POSITIONAL_OR_KEYWORD))
                with self.subTest(module=filename, function=name):
                    with self.assertRaises(ValueError) as ctx:
                        getattr(owner, name)(*args, deps=None)
                    self.assertEqual(str(ctx.exception), "seat_probe_deps_required")
                total += 1
        self.assertEqual(total, 22)

    def test_size_limits_and_select_seats_zero_change(self):
        for filename in _MODULES:
            path = ORCH / filename
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()),
                                 MODULE_CAP, filename)
            for name, size in _function_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{filename}:{name}")
        cov_tree = ast.parse((ORCH / "seat_coverage_probes.py").read_text(encoding="utf-8"))
        plan = next(n for n in cov_tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "_plan_coverage_probes")
        self.assertLessEqual(plan.end_lineno - plan.lineno + 1, 96)
        source_lines = SOURCE.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(source_lines), SOURCE_CAP)
        self.assertGreaterEqual(BASELINE_LINES - len(source_lines), MIN_NET_REDUCTION)
        for name, size in _function_spans(SOURCE):
            self.assertLessEqual(size, FUNC_CAP, f"dispatch_seats:{name}")
        src_tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        select = next(n for n in src_tree.body if isinstance(n, ast.FunctionDef)
                      and n.name == "select_seats")
        self.assertEqual(select.end_lineno - select.lineno + 1, 100)
        segment = "\n".join(source_lines[select.lineno - 1:select.end_lineno])
        self.assertEqual(hashlib.sha256(segment.encode("utf-8")).hexdigest(),
                         SELECT_SEATS_SHA256)

    def test_architecture_aligned_and_gates_green(self):
        arch = audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(arch["aligned"])
        self.assertEqual(arch["unmapped_modules"], [])
        self.assertEqual(arch["dependency_violations"], [])
        l4 = next(layer["modules"] for layer in arch["layers"]
                  if layer["layer_id"] == "4_pipeline_dag_and_execution")
        for filename in _MODULES:
            self.assertIn(f"synodx/orchestration/{filename}", l4)
        size = audit_python_size_and_bloat(ROOT)
        self.assertTrue(size["ok"])
        self.assertEqual(size["function_violations"], [])
        self.assertEqual(size["legacy_growth_violations"], [])
        self.assertEqual(size["file_hard_violations"], [])

    def test_ast_zero_backreference_acyclic_sibling_dag_and_no_undefined_globals(self):
        siblings = {}
        module_stems = {name[:-3] for name in _MODULES}
        for filename in _MODULES:
            path = ORCH / filename
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
            self.assertNotIn("dispatch_seats", text, filename)
            self.assertEqual(_undefined_globals(path), set(), filename)
            found = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                    stem = node.module.split(".")[-1]
                    if stem in module_stems and stem != filename[:-3]:
                        found.add(stem)
            siblings[filename[:-3]] = found
        self.assertEqual(siblings, {k[:-3]: v for k, v in _EXPECTED_SIBLINGS.items()})
        visiting, visited = set(), set()

        def visit(name):
            self.assertNotIn(name, visiting, f"sibling cycle at {name}")
            if name in visited:
                return
            visiting.add(name)
            for dep in siblings[name]:
                visit(dep)
            visiting.remove(name)
            visited.add(name)

        for name in siblings:
            visit(name)

    def test_bidirectional_independent_subprocess_imports(self):
        order_a = (
            "import synodx.orchestration.seat_selection_diagnostics; "
            "import synodx.orchestration.seat_probe_simulation; "
            "import synodx.orchestration.seat_probe_cooldown; "
            "import synodx.orchestration.seat_free_first_probe; "
            "import synodx.orchestration.seat_coverage_probes; "
            "import synodx.dispatch_seats"
        )
        order_b = (
            "import synodx.dispatch_seats; "
            "import synodx.orchestration.seat_coverage_probes; "
            "import synodx.orchestration.seat_free_first_probe; "
            "import synodx.orchestration.seat_probe_cooldown; "
            "import synodx.orchestration.seat_probe_simulation; "
            "import synodx.orchestration.seat_selection_diagnostics"
        )
        check = (
            "from synodx import dispatch_seats as ds\n"
            "from synodx.orchestration import seat_selection_diagnostics as sd\n"
            "from synodx.orchestration import seat_probe_cooldown as cd\n"
            "from synodx.orchestration import seat_coverage_probes as cov\n"
            "assert ds.AUDIT_OCCUPANCY is sd.AUDIT_OCCUPANCY\n"
            "assert ds._HALF_OPEN_LOCK is cd._HALF_OPEN_LOCK\n"
            "assert ds._HALF_OPEN_INFLIGHT is cd._HALF_OPEN_INFLIGHT\n"
            "assert ds._EXEC_ROLE_RANK is cov._EXEC_ROLE_RANK\n"
            "assert ds._build_selection_diagnostics is sd._build_selection_diagnostics\n"
            "assert ds._coverage_audit_roles is cov._coverage_audit_roles\n"
            "assert ds._plan_coverage_probes is not cov._plan_coverage_probes\n"
        )
        for order in (order_a, order_b):
            with self.subTest(order=order[:40]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
