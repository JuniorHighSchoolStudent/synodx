"""WP-P3S9-2: dispatch_governance_gate v2 decomposition contract tests."""

from __future__ import annotations

import ast
import builtins
import inspect
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog
from synodx import dispatch_governance_gate as gate
from synodx.interfaces import (
    gate_audit_dispatch_check as gad,
    gate_formal_seat_groups as gfs,
    gate_manifest_runner as gmr,
    gate_material_digest as gmd,
    gate_plan_and_policy as gpp,
    gate_receipt_integrity as gri,
    gate_scope_and_entry as gse,
    gate_superseded_receipts as gsr,
    gate_taint_and_bridge as gtb,
)
from synodx.policy import selection_policy_primitives as spp

ROOT = Path(__file__).resolve().parents[1]
INTERFACES = ROOT / "synodx" / "interfaces"
MAIN_PATH = ROOT / "synodx" / "dispatch_governance_gate.py"
TEST_PATH = Path(__file__).resolve()
MODULE_CAP = 380
MAIN_CAP = 460
FUNC_CAP = 100
NEW_MODULES = {
    "synodx/interfaces/gate_material_digest.py": gmd,
    "synodx/interfaces/gate_taint_and_bridge.py": gtb,
    "synodx/interfaces/gate_scope_and_entry.py": gse,
    "synodx/interfaces/gate_plan_and_policy.py": gpp,
    "synodx/interfaces/gate_receipt_integrity.py": gri,
    "synodx/interfaces/gate_superseded_receipts.py": gsr,
    "synodx/interfaces/gate_audit_dispatch_check.py": gad,
    "synodx/interfaces/gate_formal_seat_groups.py": gfs,
    "synodx/interfaces/gate_manifest_runner.py": gmr,
}
ALL_PATHS = (MAIN_PATH, *(ROOT / rel for rel in NEW_MODULES))
FORBIDDEN_IMPORT_STEMS = frozenset({
    "dispatch_governance_gate",
    "capability_discovery_allocator",
    "dispatch_analytics",
})
NEW_MODULE_NAMES = tuple(module.__name__ for module in NEW_MODULES.values())


def _function_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_targets(source: str, rel: str) -> set[str]:
    """Normalize absolute and relative imports to full ``synodx.*`` names."""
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


def _graph_is_acyclic(edges: dict[str, list[str]]) -> bool:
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


def _interfaces_acyclic() -> bool:
    rels = tuple(sorted(
        path.relative_to(ROOT).as_posix()
        for path in INTERFACES.glob("*.py")
        if path.name != "__init__.py"
    ))
    fqn_to_rel = {rel[:-3].replace("/", "."): rel for rel in rels}
    edges = {
        rel: [
            fqn_to_rel[target]
            for target in sorted(_import_targets(
                (ROOT / rel).read_text(encoding="utf-8"), rel))
            if target in fqn_to_rel
        ]
        for rel in rels
    }
    return _graph_is_acyclic(edges)


def _undefined_globals(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    top = symtable.symtable(source, str(path), "exec")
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


def _import_probe_orders() -> dict[str, list[str]]:
    submodules = [
        f"synodx.interfaces.{rel.split('/')[-1][:-3]}"
        for rel in NEW_MODULES
    ]
    facade = "synodx.dispatch_governance_gate"
    return {
        "facade_first": [facade, *submodules],
        "submodule_first": [*submodules, facade],
    }


def _import_probe_check() -> str:
    return (
        "from synodx import dispatch_governance_gate as g\n"
        "from synodx.interfaces import gate_material_digest as gmd\n"
        "from synodx.interfaces import gate_taint_and_bridge as gtb\n"
        "from synodx.interfaces import gate_scope_and_entry as gse\n"
        "from synodx.interfaces import gate_plan_and_policy as gpp\n"
        "from synodx.interfaces import gate_receipt_integrity as gri\n"
        "from synodx.interfaces import gate_superseded_receipts as gsr\n"
        "from synodx.interfaces import gate_audit_dispatch_check as gad\n"
        "from synodx.interfaces import gate_formal_seat_groups as gfs\n"
        "from synodx.interfaces import gate_manifest_runner as gmr\n"
        "from synodx.policy import selection_policy_primitives as spp\n"
        "for name, module in (('_gmd', gmd), ('_gtb', gtb), ('_gse', gse),\n"
        "                     ('_gpp', gpp), ('_gri', gri), ('_gsr', gsr),\n"
        "                     ('_gad', gad), ('_gfs', gfs), ('_gmr', gmr)):\n"
        "    assert getattr(g, name) is module, name\n"
        "assert g._GateHooks is gmd._GateHooks\n"
        "assert g._extract_structured_write_set is gse._extract_structured_write_set\n"
        "assert g._parse_audit_seat is gad._parse_audit_seat\n"
        "assert g._resolve_scope_quorum is gmr._resolve_scope_quorum\n"
        "assert g._validate_wp_mapping is gri._validate_wp_mapping\n"
        "assert g._collect_wp_taints is gsr._collect_wp_taints\n"
        "assert g._receipt_tainted is gtb._receipt_tainted\n"
        "assert g._check_wp_disabled_pools is gpp._check_wp_disabled_pools\n"
        "assert g._check_remediation is gse._check_remediation\n"
        "assert gri.ADVISORY_ROLE_RE is spp.ADVISORY_ROLE_RE\n"
        "print('OK')\n"
    )


class StaticSizeAndBoundaryTests(unittest.TestCase):
    def test_module_and_function_caps_and_file_hygiene(self) -> None:
        for path in ALL_PATHS:
            cap = MAIN_CAP if path == MAIN_PATH else MODULE_CAP
            self.assertLessEqual(
                len(path.read_text(encoding="utf-8").splitlines()), cap, path.name)
        for path in (*ALL_PATHS, TEST_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(
                text.endswith("\n") and not text.endswith("\n\n"), path.name)
            self.assertTrue(
                all(line == line.rstrip(" \t") for line in text.splitlines()),
                path.name)
            for name, size in _function_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{path.name}:{name}")

    def test_zero_forbidden_imports_and_advisory_regex_identity(self) -> None:
        for rel in NEW_MODULES:
            targets = _import_targets(
                (ROOT / rel).read_text(encoding="utf-8"), rel)
            hits = {
                part
                for target in targets
                for part in target.split(".")
                if part in FORBIDDEN_IMPORT_STEMS
            }
            self.assertEqual(hits, set(), rel)
        self.assertIs(gri.ADVISORY_ROLE_RE, spp.ADVISORY_ROLE_RE)

    def test_interfaces_layer_acyclic_and_architecture_aligned(self) -> None:
        self.assertFalse(_graph_is_acyclic({"a": ["b"], "b": ["a"]}))
        self.assertTrue(_graph_is_acyclic({"a": ["b"], "b": []}))
        self.assertTrue(_interfaces_acyclic())
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(ROOT)
        self.assertIs(report["aligned"], True)
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])

    def test_symtable_zero_undefined_globals_across_ten_files(self) -> None:
        for path in ALL_PATHS:
            self.assertEqual(_undefined_globals(path), set(), path.name)

    def test_bidirectional_fresh_subprocess_import_probes(self) -> None:
        check = _import_probe_check()
        for label, order in _import_probe_orders().items():
            with self.subTest(order=label):
                imports = "\n".join(f"import {name}" for name in order)
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", imports + "\n" + check],
                    cwd=str(ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "OK")

    def test_zero_callback_reexports_expose_injection_params(self) -> None:
        checked = 0
        for attr, value in vars(gate).items():
            if not callable(value):
                continue
            module_name = getattr(value, "__module__", "") or ""
            if not any(module_name == name or module_name.startswith(name + ".")
                       for name in NEW_MODULE_NAMES):
                continue
            checked += 1
            params = inspect.signature(value).parameters
            bad = [
                param for param in params
                if param.endswith("_fn") or param in ("deps", "hooks")
            ]
            self.assertEqual(bad, [], f"dispatch_governance_gate.{attr}")
        self.assertGreater(checked, 0)


class LiveMonkeypatchPenetrationTests(unittest.TestCase):
    def test_prompt_digest_ok_penetrates_check_task_scope_both_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task.md").write_text("Task\n", encoding="utf-8")
            (root / "auth-task.md").write_text("Auth task\n", encoding="utf-8")
            entry = {
                "task_file": "task.md", "commit": "a" * 40,
                "files": [{"path": "a.py"}],
            }
            receipt = {
                "declared_write_set": ["a.py"],
                "prompt": {"task_file": "task.md"},
            }
            with mock.patch.object(
                    gate, "_prompt_digest_ok", return_value=True) as patched:
                self.assertTrue(gate._check_task_scope(
                    entry, receipt, [], False, root, root, []))
            patched.assert_called_once()
            self.assertEqual(patched.call_args.args[0].name, "task.md")
            self.assertIs(patched.call_args.args[1], receipt)
            self.assertIs(patched.call_args.kwargs["normalize"], True)

            auth = {"declared_write_set": ["b.py"]}
            entry_fallback = {
                "commit": "b" * 40, "files": [{"path": "b.py"}],
                "authoring_task_file": "auth-task.md",
            }
            violations: list[dict] = []
            with mock.patch.object(
                    gate, "_prompt_digest_ok", return_value=True) as patched:
                self.assertTrue(gate._check_task_scope(
                    entry_fallback, {}, [auth], False, root, root, violations))
            self.assertEqual(violations, [])
            patched.assert_called_once()
            self.assertEqual(patched.call_args.args[0].name, "auth-task.md")
            self.assertIs(patched.call_args.args[1], auth)

    def test_load_json_penetrates_authoring_and_check_disabled_pools(self) -> None:
        class _LoadIntercept(Exception):
            pass

        def _boom(*args, **kwargs):
            raise _LoadIntercept("load_json intercepted")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "authoring-receipt.json").write_text(
                "{}", encoding="utf-8")
            (root / "policy.json").write_text("{}", encoding="utf-8")
            entry = {
                "commit": "a" * 40,
                "authoring_receipt_path": "authoring-receipt.json",
            }
            with mock.patch.object(
                    gate, "_load_json", side_effect=_boom) as patched:
                with self.assertRaises(_LoadIntercept):
                    gate._authoring(entry, root, root, None, [])
            patched.assert_called_once()
            with mock.patch.object(
                    gate, "_load_json", side_effect=_boom) as patched:
                with self.assertRaises(_LoadIntercept):
                    gate._check_disabled_pools(
                        root / "policy.json", {}, [], [], [], [])
            patched.assert_called_once()
            self.assertEqual(patched.call_args.args[0], root / "policy.json")

    def test_run_git_penetrates_check_manifest_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = {"code_anchor_commit": "c" * 40}
            violations: list[dict] = []
            with mock.patch.object(
                    gate, "_run_git", return_value=b"") as patched:
                gate._check_manifest_anchors(
                    root, manifest, [], violations, "a" * 40, "b" * 40)
            patched.assert_called_once()
            self.assertEqual(patched.call_args.args[0], root)
            self.assertEqual(patched.call_args.args[1][:2], ["diff", "--name-only"])
            self.assertEqual(violations, [])

    def test_resolve_confined_ref_penetrates_receipt_prompt_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = {"prompt": {"task_file": "task.md"}}
            violations: list[dict] = []
            with mock.patch.object(
                    gate, "_resolve_confined_ref", return_value=None) as patched:
                ok, out_sha = gate._validate_receipt_prompt_and_output(
                    data, root, root, violations,
                    invalid_code="bad_receipt", require_prompt=True,
                    require_output=False, allow_empty_output=False)
            patched.assert_called_once_with(root, root, "task.md")
            self.assertIs(ok, False)
            self.assertIsNone(out_sha)
            self.assertEqual(violations[0]["code"], "bad_receipt")
            self.assertEqual(violations[0]["reason"], "prompt_missing")

    def test_load_wp_audit_receipt_penetrates_validate_seat_group(self) -> None:
        class _ReceiptIntercept(Exception):
            pass

        def _boom(*args, **kwargs):
            raise _ReceiptIntercept("load_wp_audit_receipt intercepted")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = {
                "role": "REVIEW-1",
                "audit_receipt_path": "wp-audit.json",
            }
            ctx = {
                "request_dir": root, "repo_root": root, "violations": [],
                "manifest": {}, "expected_anchor": "a" * 40,
                "effective_digest": "d" * 64, "allow_manual": False,
                "known_families": {},
            }
            with mock.patch.object(
                    gate, "_load_wp_audit_receipt", side_effect=_boom) as patched:
                with self.assertRaises(_ReceiptIntercept):
                    gate._validate_seat_group(
                        [entry], {"WP-1"}, "WP-1", "WP-1", set(), ctx)
            patched.assert_called_once_with(
                entry, root, root, "WP-1", ctx["violations"])


if __name__ == "__main__":
    unittest.main()
