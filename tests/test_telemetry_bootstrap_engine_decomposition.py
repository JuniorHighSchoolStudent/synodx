"""WP-P3S4-2: bootstrap optimization engine 3 模块 telemetry 拆解契约测试。"""

from __future__ import annotations

import ast
import builtins
import inspect
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog
from synodx import bootstrap_optimization_engine as engine
from synodx import code_size_and_bloat_gate as bloat
from synodx.telemetry import (
    bootstrap_cost_upper_bound as bcub,
)
from synodx.telemetry import (
    bootstrap_holdout_evaluator as bhe,
)
from synodx.telemetry import (
    bootstrap_observation_collectors as boc,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "synodx/bootstrap_optimization_engine.py"
SOURCE_CAP = 660
MODULE_CAP = 380
FUNC_CAP = 100

NEW_MODULES = {
    "synodx/telemetry/bootstrap_observation_collectors.py": boc,
    "synodx/telemetry/bootstrap_holdout_evaluator.py": bhe,
    "synodx/telemetry/bootstrap_cost_upper_bound.py": bcub,
}

REEXPORT_OWNERS = {
    "_PRICING_KEYS": bcub, "_policy_views": bcub, "_pricing_entry_like": bcub,
    "_extract_cost_context": bcub, "_candidate_model": bcub,
    "_candidate_pool": bcub, "_valid_max_rates": bcub,
    "_explicit_free_cost": bcub, "_resolve_candidate_rates": bcub,
    "_unknown_upper_bound": bcub, "_validated_prompt_bytes": bcub,
    "_candidate_worst_cost": bcub, "_prompt_exceeds_cap_bound": bcub,
    "_unenforced_token_cap_bound": bcub,
    "estimate_predispatch_cost_upper_bound": bcub,
    "_HEX64_RE": bhe, "_read_bytes": bhe, "_read_json_file": bhe,
    "_receipt_family": bhe, "_load_dispatch_receipt": bhe,
    "_evaluator_material_digests": bhe, "_pick_field": bhe,
    "_normalize_digest": bhe, "_build_holdout_spec": bhe,
    "_validate_bound_artifacts": bhe, "_precheck_improver_receipt_reuse": bhe,
    "run_offline_holdout_eval": bhe,
    "_SLOW_SPAN_MS": boc, "_TRACE_SOURCE_FILTER": boc,
    "_stable_fingerprint": boc, "_make_observation": boc,
    "_telemetry_tokens": boc, "_telemetry_cost": boc,
    "_semantic_observations": boc, "_project_id_for_trace": boc,
    "_span_error_code": boc,
}

WRAPPERS = ("_telemetry_observations", "_collect_trace_spans", "_trace_observations")

BASELINE_SIGNATURES = {
    "_telemetry_observations": "(project_root, diagnostics: 'list') -> 'list[dict]'",
    "_collect_trace_spans":
        "(project_root, project_id: 'str', diagnostics: 'list') -> 'list'",
    "_trace_observations": "(project_root, diagnostics: 'list') -> 'list[dict]'",
}

CALLBACK_CONTRACTS = (
    ("_telemetry_observations", boc, "read_dispatch_telemetry_records_fn",
     "read_dispatch_telemetry_records_fn_required"),
    ("_collect_trace_spans", boc, "build_trace_timeline_fn",
     "build_trace_timeline_fn_required"),
    ("_trace_observations", boc, "build_trace_timeline_fn",
     "build_trace_timeline_fn_required"),
)

_BUILTIN_GLOBALS = set(dir(builtins)) | {
    "__name__", "__file__", "__doc__", "__package__", "__builtins__",
    "__spec__", "__loader__", "__annotations__",
}


def _lines(rel: str) -> list[str]:
    return (ROOT / rel).read_text(encoding="utf-8").splitlines()


def _func_spans(rel: str) -> list[tuple[str, int]]:
    tree = ast.parse("\n".join(_lines(rel)), filename=rel)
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


def _undefined_globals(rel: str) -> list[str]:
    source = "\n".join(_lines(rel))
    top = __import__("symtable").symtable(source, rel, "exec")
    defined = {
        sym.get_name() for sym in top.get_symbols()
        if sym.is_assigned() or sym.is_imported() or sym.is_namespace()
    }
    missing: list[str] = []

    def visit(table) -> None:
        for sym in table.get_symbols():
            if (sym.is_referenced() and sym.is_global()
                    and sym.get_name() not in defined
                    and sym.get_name() not in _BUILTIN_GLOBALS):
                missing.append(f"{table.get_name()}:{sym.get_name()}")
        for child in table.get_children():
            visit(child)

    visit(top)
    return missing


class DecompositionStructureTests(unittest.TestCase):
    def test_module_and_function_limits(self) -> None:
        for rel in NEW_MODULES:
            self.assertLessEqual(len(_lines(rel)), MODULE_CAP, rel)
            for name, size in _func_spans(rel):
                self.assertLessEqual(size, FUNC_CAP, f"{rel}:{name}")
        self.assertLessEqual(len(_lines(SOURCE)), SOURCE_CAP)
        for name, size in _func_spans(SOURCE):
            self.assertLessEqual(size, FUNC_CAP, f"{SOURCE}:{name}")

    def test_ast_zero_backreference_and_same_layer_independence(self) -> None:
        sibling_stems = {Path(rel).stem for rel in NEW_MODULES}
        for rel, module in NEW_MODULES.items():
            targets = _import_targets("\n".join(_lines(rel)), rel)
            for target in targets:
                self.assertNotIn("bootstrap_optimization_engine", target, rel)
                for stem in sibling_stems:
                    if stem != Path(rel).stem:
                        self.assertNotIn(stem, target, rel)
            source_text = "\n".join(_lines(rel))
            for literal in ("dispatch_analytics", "trace_lane_registry"):
                if module is boc:
                    self.assertNotIn(literal, source_text)
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(report["aligned"])
        self.assertEqual(report["dependency_violations"], [])
        size = bloat.audit_python_size_and_bloat(ROOT)
        self.assertTrue(size["ok"])
        self.assertEqual(size["function_violations"], [])
        self.assertEqual(size["file_hard_violations"], [])

    def test_zero_undefined_global_symbols(self) -> None:
        for rel in (SOURCE, *NEW_MODULES):
            self.assertEqual(_undefined_globals(rel), [], rel)

    def test_reexport_identity_and_no_leaked_callback_params(self) -> None:
        self.assertEqual(len(REEXPORT_OWNERS), 36)
        for name, owner in REEXPORT_OWNERS.items():
            self.assertIs(getattr(engine, name), getattr(owner, name), name)
        for name in WRAPPERS:
            self.assertIsNot(getattr(engine, name), getattr(boc, name), name)
            sig = inspect.signature(getattr(engine, name))
            for param in sig.parameters:
                self.assertFalse(param.endswith("_fn"), f"{name}:{param}")
        for name in ("run_offline_holdout_eval",
                     "estimate_predispatch_cost_upper_bound"):
            self.assertIs(getattr(engine, name), getattr(REEXPORT_OWNERS[name], name))

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        names = ", ".join(repr(name) for name in sorted(REEXPORT_OWNERS))
        short_names = {boc: "boc", bhe: "bhe", bcub: "bcub"}
        owner_names = ", ".join(
            f"{name!r}: {short_names[owner]!r}"
            for name, owner in sorted(REEXPORT_OWNERS.items()))
        script = (
            "from synodx import bootstrap_optimization_engine as e\n"
            "from synodx.telemetry import bootstrap_observation_collectors as boc\n"
            "from synodx.telemetry import bootstrap_holdout_evaluator as bhe\n"
            "from synodx.telemetry import bootstrap_cost_upper_bound as bcub\n"
            "names = {'boc': boc, 'bhe': bhe, 'bcub': bcub}\n"
            "owners = {" + owner_names + "}\n"
            "owners = {k: names[v] for k, v in owners.items()}\n"
            "for name in (" + names + "):\n"
            "    assert getattr(e, name) is getattr(owners[name], name), name\n"
            "for name in ('_telemetry_observations', '_collect_trace_spans', '_trace_observations'):\n"
            "    assert getattr(e, name) is not getattr(boc, name), name\n"
            "assert e._telemetry_observations.__code__.co_argcount == 2\n"
            "print('OK')\n"
        )
        orders = (
            script,
            "import synodx.telemetry.bootstrap_observation_collectors\n"
            "import synodx.telemetry.bootstrap_holdout_evaluator\n"
            "import synodx.telemetry.bootstrap_cost_upper_bound\n" + script,
        )
        for code in orders:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code], cwd=ROOT,
                capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "OK")


class CallbackPenetrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_wrapper_signatures_match_baseline(self) -> None:
        for name, expected in BASELINE_SIGNATURES.items():
            self.assertEqual(str(inspect.signature(getattr(engine, name))), expected)

    def test_mock_patch_telemetry_and_trace_pagination_penetrates(self) -> None:
        telemetry_calls: list[tuple] = []
        timeline_calls: list[dict] = []

        def fake_telemetry(root, **kwargs):
            telemetry_calls.append((root, kwargs))
            return {"records": [{
                "dispatch_id": "dsp-1", "ok": False, "error_code": "failed",
                "slice_id": "slice-1", "ts": 10,
            }], "diagnostics": {}}

        def fake_timeline(root, **kwargs):
            timeline_calls.append(kwargs)
            cursor = kwargs.get("cursor")
            if cursor is None:
                return {"spans": [{"span_id": "span-ok", "status": "ok",
                                   "duration_ms": 5}],
                        "pagination": {"next_cursor": "cursor-1"}}
            if cursor == "cursor-1":
                return {"spans": [{"span_id": "span-slow", "status": "ok",
                                   "duration_ms": 60000}],
                        "pagination": {"next_cursor": None}}
            raise AssertionError(f"unexpected cursor {cursor}")

        with mock.patch(
                "synodx.bootstrap_optimization_engine."
                "read_dispatch_telemetry_records",
                side_effect=fake_telemetry) as reader, mock.patch(
                "synodx.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=fake_timeline) as builder:
            result = engine.ingest_runtime_observations(self.root, now_ts=200)
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(builder.call_count, 2)
        self.assertEqual(telemetry_calls[0][0], self.root)
        self.assertEqual(telemetry_calls[0][1]["include_watched_exec"], False)
        self.assertEqual(telemetry_calls[0][1]["exclude_source_kinds"],
                         ("watched_exec",))
        self.assertEqual([call["cursor"] for call in timeline_calls],
                         [None, "cursor-1"])
        self.assertEqual(timeline_calls[0]["project_id"],
                         boc._project_id_for_trace(self.root))
        self.assertEqual(timeline_calls[0]["source_filter"],
                         boc._TRACE_SOURCE_FILTER)
        self.assertEqual(result["observed_candidates"], 2)
        self.assertEqual([diag["code"] for diag in result["diagnostics"]], [])

    def test_compat_builder_without_source_filter_pagination(self) -> None:
        calls: list[dict] = []

        def compat_timeline(root, *, project_id, cursor=None):
            calls.append({"project_id": project_id, "cursor": cursor})
            if cursor is None:
                return {"spans": [{"span_id": "s1"}], "next_cursor": "c2"}
            return {"spans": [{"span_id": "s2", "status": "failed"}],
                    "next_cursor": None}

        with mock.patch(
                "synodx.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=compat_timeline):
            observations = engine._trace_observations(self.root, [])
        self.assertEqual([call["cursor"] for call in calls], [None, "c2"])
        self.assertEqual([call["project_id"] for call in calls],
                         [boc._project_id_for_trace(self.root)] * 2)
        self.assertEqual([item["source_record_id"] for item in observations], ["s2"])

    def test_telemetry_oserror_reaches_original_diagnostics(self) -> None:
        diagnostics: list[dict] = []
        with mock.patch(
                "synodx.bootstrap_optimization_engine."
                "read_dispatch_telemetry_records",
                side_effect=OSError("disk down")):
            observations = engine._telemetry_observations(self.root, diagnostics)
        self.assertEqual(observations, [])
        self.assertEqual(diagnostics, [{
            "code": "dispatch_telemetry_unreadable", "error": "OSError",
        }])
        direct: list[dict] = []
        with mock.patch(
                "synodx.bootstrap_optimization_engine."
                "read_dispatch_telemetry_records",
                side_effect=OSError("disk down")) as reader:
            self.assertEqual(boc._telemetry_observations(
                self.root, direct,
                read_dispatch_telemetry_records_fn=reader), [])
        self.assertEqual(direct[0]["code"], "dispatch_telemetry_unreadable")

    def test_trace_runtime_error_reaches_original_diagnostics(self) -> None:
        diagnostics: list[dict] = []
        with mock.patch(
                "synodx.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=RuntimeError("timeline down")):
            observations = engine._trace_observations(self.root, diagnostics)
        self.assertEqual(observations, [])
        self.assertEqual(diagnostics, [{
            "code": "trace_timeline_unreadable", "error": "RuntimeError",
        }])
        with mock.patch(
                "synodx.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=RuntimeError("timeline down")):
            result = engine.ingest_runtime_observations(self.root, now_ts=200)
        self.assertIn({"code": "trace_timeline_unreadable",
                       "error": "RuntimeError"}, result["diagnostics"])

    def test_explicit_project_id_penetrates_collect_trace_spans(self) -> None:
        calls: list[dict] = []

        def fake_timeline(root, **kwargs):
            calls.append(kwargs)
            return {"spans": [], "pagination": {"next_cursor": None}}

        with mock.patch(
                "synodx.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=fake_timeline):
            engine._collect_trace_spans(self.root, "explicit-project", [])
            self.assertEqual(calls[0]["project_id"], "explicit-project")
            calls.clear()
            boc._collect_trace_spans(
                self.root, "other-project", [],
                build_trace_timeline_fn=fake_timeline)
        self.assertEqual(calls[0]["project_id"], "other-project")
        self.assertEqual(calls[0]["source_filter"], boc._TRACE_SOURCE_FILTER)

    def test_missing_callback_fails_closed_before_business_io(self) -> None:
        for name, module, param, code in CALLBACK_CONTRACTS:
            with self.subTest(function=name):
                diagnostics: list[dict] = []
                args = (self.root, "proj", diagnostics) if name == (
                    "_collect_trace_spans") else (self.root, diagnostics)
                with mock.patch(
                        "synodx.bootstrap_optimization_engine."
                        "read_dispatch_telemetry_records") as reader, mock.patch(
                        "synodx.bootstrap_optimization_engine."
                        "build_trace_timeline") as builder:
                    with self.assertRaises(ValueError) as ctx:
                        getattr(module, name)(*args)
                    self.assertEqual(str(ctx.exception), code)
                    diagnostics.clear()
                    with self.assertRaises(ValueError) as ctx_none:
                        getattr(module, name)(*args, **{param: None})
                    self.assertEqual(str(ctx_none.exception), code)
                    reader.assert_not_called()
                    builder.assert_not_called()
                self.assertEqual(diagnostics, [])


if __name__ == "__main__":
    unittest.main()
