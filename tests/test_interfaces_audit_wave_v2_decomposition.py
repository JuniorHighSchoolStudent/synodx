"""Decomposition contract tests for WP-P3S8-4 audit wave interfaces split."""

from __future__ import annotations

import ast
import builtins
import dataclasses
import inspect
import subprocess
import symtable
import sys
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx import dispatch_audit_wave as daw
from synodx.interfaces import (
    audit_wave_advisory_plan as awap,
    audit_wave_artifacts as awart,
    audit_wave_dispatch_loop as awdl,
    audit_wave_execution as awex,
    audit_wave_failover as awfail,
    audit_wave_preflight as awpf,
    audit_wave_seat_selection as awss,
    audit_wave_shortage_dispatch as awsd,
    audit_wave_shortage_rebind as awsr,
    audit_wave_shortage_recovery as awsrc,
    audit_wave_subset_planning as awsp,
    audit_wave_validation as awval,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERFACES_DIR = REPO_ROOT / "synodx" / "interfaces"
MAIN_PATH = REPO_ROOT / "synodx" / "dispatch_audit_wave.py"
MODULE_LINE_CAP = 380
MAIN_LINE_CAP = 420
FUNC_LINE_CAP = 100
NEW_MODULES = (
    "audit_wave_seat_selection.py",
    "audit_wave_subset_planning.py",
    "audit_wave_execution.py",
    "audit_wave_preflight.py",
    "audit_wave_shortage_rebind.py",
    "audit_wave_shortage_recovery.py",
    "audit_wave_shortage_dispatch.py",
    "audit_wave_dispatch_loop.py",
)
ALL_MODULES = (
    "synodx.dispatch_audit_wave",
    "synodx.interfaces.audit_wave_seat_selection",
    "synodx.interfaces.audit_wave_subset_planning",
    "synodx.interfaces.audit_wave_execution",
    "synodx.interfaces.audit_wave_preflight",
    "synodx.interfaces.audit_wave_shortage_rebind",
    "synodx.interfaces.audit_wave_shortage_recovery",
    "synodx.interfaces.audit_wave_shortage_dispatch",
    "synodx.interfaces.audit_wave_dispatch_loop",
)
CONTEXT_VARS = (
    "_FORCE_STRICT_HOLD_CTX",
    "_ROLE_REQUIREMENTS_CTX",
    "_FORMAL_AUDIT_FAMILIES_CTX",
    "_EXCLUDE_PROFILES_CTX",
    "_ADVISORY_BUDGET_CTX",
)
HOOK_FIELDS = (
    "select_remaining",
    "select_remaining_strict",
    "select_for_state",
    "add_auto_advisory_requests",
    "build_role_requirements",
    "collect_occupancy",
    "plan_package_subset",
    "execute_single_audit",
    "try_wave_failure_recovery",
    "publish_terminal_seat_artifacts",
    "confirm_optional_cap",
    "plan_advisory_picks",
)
HOOK_TARGETS = {
    "select_remaining": "_select_remaining",
    "select_remaining_strict": "_select_remaining_strict",
    "select_for_state": "_select_for_state",
    "add_auto_advisory_requests": "_add_auto_advisory_requests",
    "build_role_requirements": "_build_role_requirements",
    "collect_occupancy": "_collect_occupancy",
    "plan_package_subset": "_plan_package_subset",
    "execute_single_audit": "_execute_single_audit",
    "try_wave_failure_recovery": "_try_wave_failure_recovery",
    "publish_terminal_seat_artifacts": "_publish_terminal_seat_artifacts",
    "confirm_optional_cap": "_confirm_optional_cap",
    "plan_advisory_picks": "_plan_advisory_picks",
}
EXPECTED_DEPS = {
    "audit_wave_seat_selection": set(),
    "audit_wave_subset_planning": {"audit_wave_seat_selection"},
    "audit_wave_execution": {
        "audit_wave_seat_selection", "audit_wave_subset_planning"},
    "audit_wave_preflight": {"audit_wave_seat_selection"},
    "audit_wave_shortage_rebind": {"audit_wave_seat_selection"},
    "audit_wave_shortage_recovery": {
        "audit_wave_seat_selection", "audit_wave_subset_planning",
        "audit_wave_shortage_rebind"},
    "audit_wave_shortage_dispatch": {
        "audit_wave_seat_selection", "audit_wave_execution",
        "audit_wave_shortage_recovery"},
    "audit_wave_dispatch_loop": {
        "audit_wave_seat_selection", "audit_wave_subset_planning",
        "audit_wave_execution", "audit_wave_shortage_rebind",
        "audit_wave_shortage_dispatch"},
}
FORBIDDEN_GOD_FILES = (
    "dispatch_audit_wave", "mobile_task_executor", "dispatch_probe",
    "dispatch_roster_audit", "dispatch_governance_gate", "dispatch_seats",
)


def _function_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source: str, rel: str) -> set[str]:
    package_parts = Path(rel).with_suffix("").parts[:-1]
    targets: set[str] = set()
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


def _god_hits(targets: set[str]) -> set[str]:
    hits: set[str] = set()
    for name in FORBIDDEN_GOD_FILES:
        prefix = f"synodx.{name}"
        for target in targets:
            if target == prefix or target.startswith(prefix + "."):
                hits.add(name)
    return hits


def _undefined_globals(path: Path) -> set[str]:
    rel = path.relative_to(REPO_ROOT).as_posix()
    source = path.read_text(encoding="utf-8")
    top = symtable.symtable(source, rel, "exec")
    defined = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__annotations__", "__path__",
    }
    for symbol in top.get_symbols():
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
            defined.add(symbol.get_name())
    undefined: set[str] = set()

    def visit(table: symtable.SymbolTable) -> None:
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


def _interfaces_acyclic() -> bool:
    directory = INTERFACES_DIR
    rels = tuple(sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in directory.glob("*.py") if path.name != "__init__.py"
    ))
    fqn_to_rel = {
        rel[:-3].replace("/", "."): rel for rel in rels
    }
    edges = {
        rel: [fqn_to_rel[t] for t in sorted(_import_targets(
            (REPO_ROOT / rel).read_text(encoding="utf-8"), rel)) if t in fqn_to_rel]
        for rel in rels
    }
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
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


class AuditWaveV2StructureTests(unittest.TestCase):
    def test_file_and_function_line_limits(self) -> None:
        for filename in NEW_MODULES:
            path = INTERFACES_DIR / filename
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MODULE_LINE_CAP, f"{filename} exceeds {MODULE_LINE_CAP}L")
            for name, size in _function_spans(path):
                self.assertLessEqual(size, FUNC_LINE_CAP, f"{filename}:{name} exceeds {FUNC_LINE_CAP}L")
        main_lines = len(MAIN_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(main_lines, MAIN_LINE_CAP)
        for name, size in _function_spans(MAIN_PATH):
            self.assertLessEqual(size, FUNC_LINE_CAP, f"dispatch_audit_wave.py:{name}")

    def test_unique_dispatch_seats_import_and_zero_god_backrefs(self) -> None:
        for filename in NEW_MODULES:
            rel = f"synodx/interfaces/{filename}"
            targets = _import_targets((REPO_ROOT / rel).read_text(encoding="utf-8"), rel)
            hits = _god_hits(targets)
            expected = {"dispatch_seats"} if filename == "audit_wave_seat_selection.py" else set()
            self.assertEqual(hits, expected, filename)
            for forbidden in ("dispatch_audit_wave", "mobile_task_executor", "dispatch_probe"):
                self.assertNotIn(forbidden, hits, filename)

    def test_new_module_dependency_dag_and_interfaces_acyclic(self) -> None:
        expected_stems = {name[:-3] for name in NEW_MODULES}
        for filename in NEW_MODULES:
            rel = f"synodx/interfaces/{filename}"
            targets = _import_targets((REPO_ROOT / rel).read_text(encoding="utf-8"), rel)
            deps = {
                stem for stem in expected_stems
                if stem != filename[:-3]
                and any(f".{stem}" in target for target in targets)
            }
            self.assertEqual(deps, EXPECTED_DEPS[filename[:-3]], filename)
        self.assertTrue(_interfaces_acyclic())

    def test_symtable_zero_undefined_globals(self) -> None:
        paths = [MAIN_PATH] + [INTERFACES_DIR / name for name in NEW_MODULES]
        for path in paths:
            self.assertEqual(_undefined_globals(path), set(), path.name)

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        interfaces = [_rel_fqn(name) for name in NEW_MODULES]
        existing = [
            "synodx.interfaces.audit_wave_validation",
            "synodx.interfaces.audit_wave_artifacts",
            "synodx.interfaces.audit_wave_advisory_plan",
            "synodx.interfaces.audit_wave_failover",
        ]
        check = """\
from synodx import dispatch_audit_wave as d
from synodx.interfaces import audit_wave_seat_selection as ss
from synodx.interfaces import audit_wave_execution as ex
from synodx.interfaces import audit_wave_preflight as pf
for name in ('_FORCE_STRICT_HOLD_CTX', '_ROLE_REQUIREMENTS_CTX',
             '_FORMAL_AUDIT_FAMILIES_CTX', '_EXCLUDE_PROFILES_CTX',
             '_ADVISORY_BUDGET_CTX'):
    assert getattr(d, name) is getattr(ss, name), name
assert d._AuditWaveHooks is ss._AuditWaveHooks
assert d._select_remaining is ss._select_remaining
assert d._execute_single_audit is ex._execute_single_audit
assert d._collect_occupancy is pf._collect_occupancy
print('OK')
"""
        orders = (
            "import " + ", ".join(interfaces + existing + ["synodx.dispatch_audit_wave"]),
            "import synodx.dispatch_audit_wave\n" + "\n".join(
                f"import {name}" for name in interfaces + existing),
        )
        for order in orders:
            with self.subTest(order=order[:50]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "OK")

    def test_contextvars_defined_uniquely_in_seat_selection(self) -> None:
        for name in CONTEXT_VARS:
            self.assertIs(getattr(daw, name), getattr(awss, name), name)
        for filename in NEW_MODULES:
            rel = f"synodx/interfaces/{filename}"
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(source)
            assigned = {
                target.id
                for node in tree.body
                if isinstance(node, (ast.Assign, ast.AnnAssign))
                for target in (node.targets if isinstance(node, ast.Assign)
                               else [node.target])
                if isinstance(target, ast.Name)
            }
            expected = set(CONTEXT_VARS) if filename == "audit_wave_seat_selection.py" else set()
            self.assertEqual(assigned & set(CONTEXT_VARS), expected, filename)

    def test_plan_advisory_picks_native_def_and_confirm_cap_signature(self) -> None:
        tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
        native = {
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn("_plan_advisory_picks", native)
        self.assertIn("_select_for_state", native)
        self.assertIn("_permanent_joint_feasible", native)
        spans = dict(_function_spans(MAIN_PATH))
        self.assertLessEqual(spans["_plan_advisory_picks"], FUNC_LINE_CAP)
        self.assertEqual(daw._plan_advisory_picks.__module__, "synodx.dispatch_audit_wave")
        self.assertEqual(
            list(inspect.signature(daw._confirm_optional_cap).parameters),
            ["state", "role", "excluded", "busy", "limits", "selection"],
        )
        self.assertIs(daw._extract_author_families, awval._extract_author_families)
        self.assertIs(daw._publish_terminal_seat_artifacts, awart._publish_terminal_seat_artifacts)
        self.assertIs(daw._handle_advisory_cap, awap._handle_advisory_cap)
        self.assertIs(daw._try_wave_failure_recovery, awfail._try_wave_failure_recovery)

    def test_no_unwrapped_callback_reexports_like_p3s3(self) -> None:
        excluded_prefixes = ("_ss_", "_sr_", "_hb_", "_av_", "_awap_")
        for attr, value in vars(daw).items():
            self.assertFalse(attr.endswith("_impl"), attr)
            if not callable(value):
                continue
            module_name = getattr(value, "__module__", "") or ""
            if not module_name.startswith(("synodx.policy.",
                                           "synodx.orchestration.",
                                           "synodx.interfaces.")):
                continue
            if attr == "SeatProbeDeps" or attr.startswith(excluded_prefixes):
                continue
            params = inspect.signature(value).parameters
            bad = [param for param in params
                   if param.endswith("_fn") or param == "deps"]
            self.assertEqual(bad, [], f"dispatch_audit_wave.{attr}")

    def test_wave_hooks_dataclass_fields_and_live_globals(self) -> None:
        self.assertIs(daw._AuditWaveHooks, awss._AuditWaveHooks)
        names = tuple(field.name for field in dataclasses.fields(awss._AuditWaveHooks))
        self.assertEqual(set(names), set(HOOK_FIELDS))
        hooks = daw._wave_hooks()
        for field_name, target_name in HOOK_TARGETS.items():
            self.assertIs(getattr(hooks, field_name), getattr(daw, target_name), field_name)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            hooks.select_remaining = None  # type: ignore[misc]
        sentinel = object()
        with mock.patch.object(daw, "_plan_advisory_picks", sentinel):
            self.assertIs(daw._wave_hooks().plan_advisory_picks, sentinel)


class AuditWaveV2PenetrationTests(unittest.TestCase):
    @staticmethod
    def _state() -> dict:
        return {
            "sample_req": SimpleNamespace(),
            "role_requirements": {},
            "selected_families": set(),
            "role_excluded_profiles": {},
            "formal_expected_cost": 0.0,
            "advisory_budget_remaining": 0.0,
            "advisory_role_sources": {},
            "reasons": [],
            "used_profiles": set(),
            "shortage_triggered": False,
        }

    def test_select_for_state_strict_and_nonstrict_hooks(self) -> None:
        state = self._state()
        non_strict = mock.Mock(return_value={"ok": True})
        strict = mock.Mock(return_value={"ok": True})
        with mock.patch.object(daw, "_select_remaining", non_strict), \
                mock.patch.object(daw, "_select_remaining_strict", strict):
            result = daw._select_for_state(state, ["REVIEW-1"], set(), set(), {})
            self.assertEqual(result, {"ok": True})
            non_strict.assert_called_once_with(state["sample_req"], ["REVIEW-1"], set(), set(), {})
            strict.assert_not_called()
            non_strict.reset_mock()
            daw._select_for_state(state, ["REVIEW-1"], set(), set(), {}, strict=True)
            strict.assert_called_once_with(state["sample_req"], ["REVIEW-1"], set(), set(), {})
            non_strict.assert_not_called()

    def test_select_remaining_strict_forces_ctx_and_uses_live_hook(self) -> None:
        seen = {}

        def fake_remaining(*args):
            seen["force"] = daw._FORCE_STRICT_HOLD_CTX.get()
            return {"ok": True}

        with mock.patch.object(daw, "_select_remaining", side_effect=fake_remaining):
            result = daw._select_remaining_strict(SimpleNamespace(), ["R"], set(), set(), {})
        self.assertEqual(result, {"ok": True})
        self.assertIs(seen["force"], True)
        self.assertIs(daw._FORCE_STRICT_HOLD_CTX.get(), False)

    def test_permanent_joint_feasible_nested_hook_capture(self) -> None:
        state = self._state()
        calls = []

        def fake_select(*args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                return {"ok": False}
            if len(calls) == 2:
                return {"ok": True, "audit_seats": [
                    {"role": "R1", "profile_id": "p1", "pool": "pool1", "family": "fam1"}]}
            return {"ok": True}

        with mock.patch.object(daw, "_select_for_state", side_effect=fake_select):
            feasible = daw._permanent_joint_feasible(state, ["R1"], {"fam-exec"})
            self.assertFalse(feasible)
            self.assertEqual(calls[-1][0][1:], (["R1"], {"fam-exec"}, set(), {}))
            self.assertIs(calls[-1][1]["strict"], True)
            calls.clear()
            picks, full_permanent = daw._plan_package_subset(
                state, ["R1", "R2"], {"fam-exec"}, set(), {}, set())
            self.assertFalse(full_permanent)
            self.assertEqual(len(picks), 1)
            self.assertEqual(picks[0][0], "R1")
            self.assertEqual(len(calls), 3)
            for _args, kwargs in calls:
                self.assertIs(kwargs["strict"], True)
            self.assertEqual(calls[2][0][1], ["R2"])
            self.assertIn("fam1", calls[2][0][2])

    def test_preflight_hooks_penetration(self) -> None:
        entry = {
            "spec": {"inherited_exec_cost": 0.5},
            "requests": {"REVIEW-1": SimpleNamespace()},
            "sample_req": SimpleNamespace(),
            "expected_roles": ["REVIEW-1"],
            "advisory_roles": [],
            "advisory_seats_enabled": False,
            "advisory_seat_count": 1,
            "author_families": {"fam-exec"},
            "selection_policy": {},
            "effective_policy_digest": "digest",
            "shortage_strategy": "strict_hold",
            "pool_concurrency_limits": {},
            "effective": {"audit_capability_policy": {}},
        }
        add_auto = mock.Mock()
        build_reqs = mock.Mock(return_value={"REVIEW-1": {"is_advisory": False}})
        with mock.patch.object(daw, "_add_auto_advisory_requests", add_auto), \
                mock.patch.object(daw, "_build_role_requirements", build_reqs), \
                mock.patch.object(daw.dc, "_audit_capability_policy", return_value={}):
            state = daw._build_wave_state("wp", entry, set())
        add_auto.assert_called_once()
        build_reqs.assert_called_once()
        self.assertEqual(state["role_requirements"], {"REVIEW-1": {"is_advisory": False}})

    def test_execution_submission_hook_penetration(self) -> None:
        submitted = []

        class FakeExecutor:
            def submit(self, fn, *args, **kwargs):
                submitted.append((fn, args, kwargs))
                return object()

        sentinel = object()
        req = SimpleNamespace()
        state = {
            "spec": {"requests": {"REVIEW-1": req}},
            "pool_concurrency_limits": {},
            "locked_formal_seats": {},
            "used_profiles": set(),
            "selected_families": set(),
            "author_families": {"fam-exec"},
            "role_requirements": {},
            "attempt_counts": {},
            "remaining_roles": ["REVIEW-1"],
            "remaining_advisory_roles": [],
        }
        picks = [("REVIEW-1", "p1", "pool1", "fam1",
                  {"profile_id": "p1", "pool": "pool1", "family": "fam1"})]
        with mock.patch.object(daw, "_execute_single_audit", sentinel):
            ok = daw._submit_audit_picks(
                FakeExecutor(), "wp", state, picks, 4, {}, set(), {}, set(), 0, {},
                is_advisory=False)
        self.assertTrue(ok)
        self.assertEqual(len(submitted), 1)
        self.assertIs(submitted[0][0], sentinel)
        self.assertEqual(submitted[0][1][:4], ("wp", "REVIEW-1", req, picks[0][4]))

    def test_failover_and_terminal_publication_hook_penetration(self) -> None:
        state = {"reasons": [], "shortage_triggered": False, "attempt_counts": {},
                 "locked_advisory_costs": {}}
        failed = Future()
        failed.set_result({"profile_id": "p1", "status": "failed", "receipt": "",
                           "reason": "transient"})
        active = {failed: ("wp", "REVIEW-1", "p1", "pool1")}
        with mock.patch.object(daw, "_try_wave_failure_recovery", return_value=True) as recover, \
                mock.patch.object(daw, "_publish_terminal_seat_artifacts") as publish:
            daw._handle_completed_futures(
                {failed}, active, set(), {}, set(), {"wp": {}}, {"wp": state}, {})
        recover.assert_called_once()
        publish.assert_not_called()

        done = Future()
        outcome = {"profile_id": "p1", "status": "completed", "receipt": "r.json",
                   "dispatch_id": "d1"}
        done.set_result(outcome)
        active_done = {done: ("wp", "REVIEW-1", "p1", "pool1")}
        state["failover_attempt_records"] = {}
        with mock.patch.object(daw, "_publish_terminal_seat_artifacts") as publish:
            daw._handle_completed_futures(
                {done}, active_done, set(), {}, set(), {"wp": {}}, {"wp": state}, {})
        publish.assert_called_once()
        self.assertEqual(publish.call_args[0][0]["status"], "completed")


def _rel_fqn(filename: str) -> str:
    return f"synodx.interfaces.{filename[:-3]}"


if __name__ == "__main__":
    unittest.main()
