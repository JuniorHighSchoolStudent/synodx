"""WP-P3S8-3: dispatch_seats v2 decomposition contract tests."""

from __future__ import annotations

import ast
import builtins
import contextvars
import hashlib
import inspect
import subprocess
import symtable
import sys
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_seats as ds
from synodx.orchestration import (
    seat_allocation_runner as sar,
    seat_catalog_and_targets as scat,
    seat_coverage_probes as cov,
    seat_coverage_runtime as scr,
    seat_evidence_and_quota as sev,
    seat_selection_context as ssc,
    seat_selection_diagnostics as diag,
)

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "synodx" / "orchestration"
SOURCE = ROOT / "synodx" / "dispatch_seats.py"
TEST_PATH = Path(__file__).resolve()
NEW_MODULES = {
    "seat_allocation_runner.py": sar,
    "seat_catalog_and_targets.py": scat,
    "seat_coverage_runtime.py": scr,
    "seat_evidence_and_quota.py": sev,
    "seat_selection_context.py": ssc,
}
SIX_FILES = (SOURCE, *(ORCH / name for name in NEW_MODULES))
MODULE_CAP = 380
SOURCE_CAP = 520
FUNC_CAP = 100
SELECT_SEATS_SHA256 = (
    "34b393cf3a5904355913b2c0562e6762ec2261e4c3e7c79244b8be32b2eb76b9"
)
FORBIDDEN_IMPORT_STEMS = frozenset({
    "dispatch_seats",
    "dispatch_probe",
    "mobile_task_executor",
    "dispatch_audit_wave",
})
CALLBACK_EXCLUDED_PREFIXES = ("_ss_", "_sr_", "_hb_", "_av_", "_awap_")
SUBPACKAGE_PREFIX = "synodx.orchestration."


def _function_spans(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source, rel):
    """Normalize absolute and relative imports to full ``synodx.*`` names."""
    package_parts = Path(rel).with_suffix("").parts[:-1]
    targets = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_name = tuple(p for p in (node.module or "").split(".") if p)
            if node.level:
                base = package_parts[:len(package_parts) - (node.level - 1)]
                module_parts = base + module_name
            else:
                module_parts = module_name
            if module_parts and all(module_parts):
                targets.add(".".join(module_parts))
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(".".join(module_parts + (alias.name,)))
    return targets


def _graph_is_acyclic(edges):
    state = {}

    def visit(node):
        if state.get(node) == 1:
            return False
        if state.get(node) == 2:
            return True
        state[node] = 1
        if not all(visit(target) for target in edges.get(node, ())):
            return False
        state[node] = 2
        return True

    return all(visit(node) for node in edges)


def _same_layer_acyclic(directory):
    rels = sorted(
        path.relative_to(ROOT).as_posix()
        for path in directory.glob("*.py")
        if path.name != "__init__.py"
    )
    fqn_to_rel = {rel[:-3].replace("/", "."): rel for rel in rels}
    edges = {
        rel: sorted(
            target
            for target in _import_targets(
                (ROOT / rel).read_text(encoding="utf-8"), rel)
            if target in fqn_to_rel
        )
        for rel in rels
    }
    return _graph_is_acyclic(edges)


def _undefined_globals(path):
    source = path.read_text(encoding="utf-8")
    top = symtable.symtable(source, str(path), "exec")
    defined = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__annotations__", "__path__",
    }
    for symbol in top.get_symbols():
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
            defined.add(symbol.get_name())
    undefined = set()

    def visit(table):
        for symbol in table.get_symbols():
            if (symbol.is_referenced() and symbol.is_global()
                    and not (symbol.is_assigned() or symbol.is_imported()
                             or symbol.is_parameter() or symbol.is_local())
                    and symbol.get_name() not in defined):
                undefined.add(symbol.get_name())
        for child in table.get_children():
            visit(child)

    visit(top)
    return undefined


class StaticBoundaryAndSizeTests(unittest.TestCase):
    def test_module_and_function_line_caps_and_file_hygiene(self):
        for filename in NEW_MODULES:
            path = ORCH / filename
            self.assertLessEqual(
                len(path.read_text(encoding="utf-8").splitlines()),
                MODULE_CAP, filename)
        self.assertLessEqual(
            len(SOURCE.read_text(encoding="utf-8").splitlines()), SOURCE_CAP)
        for path in (*SIX_FILES, TEST_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"),
                            path.name)
            self.assertTrue(
                all(line == line.rstrip(" \t") for line in text.splitlines()),
                path.name)
            for name, size in _function_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{path.name}:{name}")

    def test_zero_forbidden_imports_in_new_seat_modules(self):
        for filename in NEW_MODULES:
            path = ORCH / filename
            rel = path.relative_to(ROOT).as_posix()
            targets = _import_targets(
                path.read_text(encoding="utf-8"), rel)
            hits = {
                target for target in targets
                if any(part in FORBIDDEN_IMPORT_STEMS
                       for part in target.split("."))
            }
            self.assertEqual(hits, set(), filename)

    def test_orchestration_intra_layer_dag_is_acyclic(self):
        self.assertFalse(_graph_is_acyclic({"a": ["b"], "b": ["a"]}))
        self.assertTrue(_graph_is_acyclic({"a": ["b"], "b": []}))
        self.assertTrue(_same_layer_acyclic(ORCH))

    def test_symtable_zero_undefined_globals_across_six_files(self):
        for path in SIX_FILES:
            self.assertEqual(_undefined_globals(path), set(), path.name)

    def test_select_seats_exact_sha256_unchanged(self):
        source_lines = SOURCE.read_text(encoding="utf-8").splitlines()
        tree = ast.parse("\n".join(source_lines))
        select = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "select_seats"
        )
        segment = "\n".join(
            source_lines[select.lineno - 1:select.end_lineno])
        self.assertEqual(
            hashlib.sha256(segment.encode("utf-8")).hexdigest(),
            SELECT_SEATS_SHA256)

    def test_p3s3_callback_reexport_gate(self):
        checked = 0
        for attr, value in vars(ds).items():
            if not callable(value):
                continue
            module_name = getattr(value, "__module__", "") or ""
            if not module_name.startswith(SUBPACKAGE_PREFIX):
                continue
            if (attr == "SeatProbeDeps"
                    or attr.startswith(CALLBACK_EXCLUDED_PREFIXES)):
                continue
            checked += 1
            params = inspect.signature(value).parameters
            bad = [
                param for param in params
                if param.endswith("_fn") or param == "deps"
            ]
            self.assertEqual(bad, [], f"dispatch_seats.{attr}")
        self.assertGreater(checked, 0)

    def test_bidirectional_fresh_subprocess_imports(self):
        module_names = [
            f"synodx.orchestration.{name[:-3]}" for name in NEW_MODULES]
        facade = "synodx.dispatch_seats"
        orders = {
            "facade_first": [facade, *module_names],
            "submodule_first": [*module_names, facade],
        }
        check = (
            "from synodx import dispatch_seats as ds\n"
            "from synodx.orchestration import seat_allocation_runner as sar\n"
            "from synodx.orchestration import seat_catalog_and_targets as scat\n"
            "from synodx.orchestration import seat_coverage_runtime as scr\n"
            "from synodx.orchestration import seat_evidence_and_quota as sev\n"
            "from synodx.orchestration import seat_selection_context as ssc\n"
            "from synodx.orchestration import seat_selection_diagnostics as diag\n"
            "from synodx.orchestration import seat_coverage_probes as cov\n"
            "assert ds._sar is sar and ds._scat is scat and ds._scr is scr\n"
            "assert ds._sev is sev and ds._ssc is ssc\n"
            "assert ds.AUDIT_OCCUPANCY is diag.AUDIT_OCCUPANCY\n"
            "assert ds._EXEC_ROLE_RANK is cov._EXEC_ROLE_RANK\n"
            "assert callable(sar._run_allocation_impl)\n"
            "assert callable(scat._filter_cooldowns_impl)\n"
            "assert callable(scr._coverage_usable_impl)\n"
            "assert callable(sev._quota_gated_impl)\n"
            "assert callable(ssc._build_select_context_impl)\n"
        )
        for label, order in orders.items():
            imports = "\n".join(f"import {name}" for name in order)
            proc = subprocess.run(
                [sys.executable, "-B", "-c", imports + "\n" + check],
                cwd=str(ROOT), capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{label}: {proc.stderr}")


class LiveMonkeypatchPenetrationTests(unittest.TestCase):
    def test_allocate_diverse_topology_patch_penetrates_run_allocation(self):
        sentinel = {"exec_assignments": {}, "audit_assignments": {}}
        with mock.patch.object(
                ds, "allocate_diverse_topology", return_value=sentinel) as patched:
            out = ds._run_allocation([], {"now_ts": 1000}, package=None)
        patched.assert_called_once()
        self.assertEqual(patched.call_args.args[0], [])
        self.assertIs(out, sentinel)

    def test_run_allocation_patch_penetrates_allocate_seats(self):
        fake_allocation = {"exec_assignments": {}, "audit_assignments": {}}
        selection = {
            "audit_role_min_rank": {},
            "pool_usage_weights": {},
            "pool_gate_policy": {},
        }
        with mock.patch.object(
                ds, "_run_allocation", return_value=fake_allocation) as patched:
            result = ds._allocate_seats(
                [], exec_roles=(), audit_roles=(), author_families=(),
                now_ts=1000, selection=selection, evidence_policy={},
                enforce=False, body={}, usable={})
        patched.assert_called_once()
        self.assertEqual(patched.call_args.kwargs["package"], None)
        self.assertIs(result["allocation"], fake_allocation)
        self.assertIs(result["ok"], True)

    def test_active_claim_ctx_patch_penetrates_apply_occupancy(self):
        class _Tracker:
            def __init__(self):
                self.kwargs = None

            def effective_limits(self, *, pool_ids, now_ts, active_in_flight):
                self.kwargs = {
                    "pool_ids": pool_ids,
                    "now_ts": now_ts,
                    "active_in_flight": dict(active_in_flight),
                }
                return {"pool-a": 1, "pool-b": 2}

        class _Orchestrator:
            _lock = None

            def __init__(self):
                self.pool_tracker = _Tracker()

            def _merged_in_flight(self):
                return (["self", "busy"], {"pool-a": 2, "pool-b": 1})

        orchestrator = _Orchestrator()
        fake_ctx = contextvars.ContextVar("p3s8_fake_claim", default=None)
        token = fake_ctx.set((
            orchestrator, "S1",
            {"profile_id": "self", "backend_pool_id": "pool-a"}))
        base_kwargs = {}
        try:
            with mock.patch.object(ds, "_ACTIVE_CLAIM_CTX", fake_ctx):
                ds.apply_occupancy(base_kwargs)
        finally:
            fake_ctx.reset(token)
        self.assertEqual(
            base_kwargs["denylisted_profiles"], frozenset({"busy"}))
        self.assertEqual(
            base_kwargs["pool_concurrency_limits"],
            {"pool-a": 1, "pool-b": 2})
        self.assertEqual(
            orchestrator.pool_tracker.kwargs["pool_ids"],
            ("pool-a", "pool-b"))
        self.assertEqual(
            orchestrator.pool_tracker.kwargs["active_in_flight"],
            {"pool-a": 1, "pool-b": 1})


if __name__ == "__main__":
    unittest.main()
