"""Decomposition contract tests for WP-P3S3-3-INTERFACES-AUDIT-WAVE."""

from __future__ import annotations

import ast
import contextlib
import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog, code_size_and_bloat_gate, dispatch_audit_wave as daw
from synodx import dispatch_command as dc
from synodx.interfaces import (
    audit_wave_advisory_plan as awap,
    audit_wave_artifacts as awart,
    audit_wave_failover as awfail,
    audit_wave_validation as awval,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERFACES_DIR = REPO_ROOT / "synodx" / "interfaces"
MAIN_PATH = REPO_ROOT / "synodx" / "dispatch_audit_wave.py"
BASELINE_MAIN_LINES = 3040
MAIN_LINE_CAP = 2220
NET_REDUCTION_MIN = 820
MODULE_LINE_CAP = 380
FUNC_LINE_CAP = 100

_NEW_MODULES = {
    "audit_wave_validation.py": awval,
    "audit_wave_artifacts.py": awart,
    "audit_wave_advisory_plan.py": awap,
    "audit_wave_failover.py": awfail,
}

_MOVED_SYMBOLS = {
    awval: (
        "_HEX40_RE", "_REQUIRED_REQ_ATTRS", "_VALID_EXEC_ROLES",
        "_sha256_file", "_normalize_family", "_req_attr", "_has_preset_pool_or_model",
        "_validate_request_entry", "_validate_package_entry", "_task_file_matches_wp",
        "_author_receipt_wp_matches", "_validate_author_receipt_payload",
        "_validate_author_binding", "_validate_author_bindings", "_extract_author_families",
    ),
    awart: (
        "_validate_advisory_receipt_contract", "_verify_audit_receipts", "_seat_metadata",
        "_new_wave_id", "_logical_audit_id", "_fallback_attempt_dispatch_id",
        "_payload_dispatch_id", "_payload_execution", "_payload_duration_ms",
        "_payload_error_code", "_staging_paths_for_attempt", "_cleanup_staging_paths",
        "_rebind_json_paths", "_read_json_mapping", "_write_json_atomic_staging",
        "_stamp_json_metadata", "_fallback_dispatch_id", "_publication_metadata",
        "_publish_terminal_seat_artifacts",
    ),
    awap: (
        "_advisory_allowed_roles", "_effective_policy_digest", "_set_req_attr",
        "_read_task_summary", "_plan_advisory_task_file", "_write_advisory_task_file",
        "_materialize_advisory_task_files", "_clone_request_for_advisory",
        "_add_auto_advisory_requests", "_update_formal_expected_cost",
        "_advisory_budget_remaining", "_record_advisory_attempt_settlement",
        "_cap_exceeded", "_optional_cap_omitted", "_handle_advisory_cap",
    ),
    awfail: (
        "_NON_FAILOVER_INVALIDATION_REASONS", "_NON_FAILOVER_STATUSES",
        "_is_overflow_outcome", "_is_transient_failover_outcome",
        "_release_failed_attempt_occupancy", "_build_failover_attempt_record",
        "_try_wave_failure_recovery", "_merge_failover_records",
        "_update_wave_attempt_counter", "_seat_entry_from_outcome",
        "_record_advisory_warning",
    ),
}


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _import_module_targets(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            targets.append(node.module or "")
        elif isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
    return targets


class AuditWaveDecompositionStructureTests(unittest.TestCase):
    def test_file_and_function_line_limits(self) -> None:
        for filename in _NEW_MODULES:
            path = INTERFACES_DIR / filename
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MODULE_LINE_CAP, f"{filename} exceeds {MODULE_LINE_CAP}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, FUNC_LINE_CAP, f"{filename}:{name} exceeds {FUNC_LINE_CAP}L")
        main_lines = len(MAIN_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(main_lines, MAIN_LINE_CAP, f"dispatch_audit_wave.py exceeds {MAIN_LINE_CAP}L")
        self.assertGreaterEqual(
            BASELINE_MAIN_LINES - main_lines, NET_REDUCTION_MIN,
            f"dispatch_audit_wave.py net reduction < {NET_REDUCTION_MIN}L",
        )
        main_spans = dict(_function_line_spans(MAIN_PATH))
        for name, size in main_spans.items():
            self.assertLessEqual(size, FUNC_LINE_CAP, f"dispatch_audit_wave.py:{name} exceeds {FUNC_LINE_CAP}L")
        self.assertLessEqual(main_spans["_plan_advisory_picks"], FUNC_LINE_CAP)

    def test_architecture_directory_aligned_and_size_gate_ok(self) -> None:
        arch = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(arch["aligned"], arch.get("violations"))
        self.assertTrue(code_size_and_bloat_gate.audit_python_size_and_bloat(REPO_ROOT)["ok"])

    def test_ast_no_source_backref_and_same_layer_acyclic(self) -> None:
        stems = set(_NEW_MODULES)
        edges: dict[str, set[str]] = {}
        for filename in _NEW_MODULES:
            targets = _import_module_targets(INTERFACES_DIR / filename)
            for target in targets:
                self.assertNotIn("dispatch_audit_wave", target, f"{filename} back-references source")
            edges[filename[:-3]] = {
                stem for stem in stems if stem != filename[:-3]
                and any(f".{stem}" in target for target in targets)
            }
        seen: set[str] = set()
        visiting: set[str] = set()

        def visit(node: str) -> None:
            if node in visiting:
                raise AssertionError(f"same-layer cycle at {node}")
            if node in seen:
                return
            visiting.add(node)
            for dep in edges[node]:
                visit(dep)
            visiting.remove(node)
            seen.add(node)

        for stem in edges:
            visit(stem)

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        imports = (
            "import synodx.interfaces.audit_wave_validation, "
            "synodx.interfaces.audit_wave_artifacts, "
            "synodx.interfaces.audit_wave_advisory_plan, "
            "synodx.interfaces.audit_wave_failover, "
            "synodx.dispatch_audit_wave"
        )
        check = """\
assert synodx.dispatch_audit_wave._extract_author_families is synodx.interfaces.audit_wave_validation._extract_author_families
assert synodx.dispatch_audit_wave._publish_terminal_seat_artifacts is synodx.interfaces.audit_wave_artifacts._publish_terminal_seat_artifacts
assert synodx.dispatch_audit_wave._handle_advisory_cap is synodx.interfaces.audit_wave_advisory_plan._handle_advisory_cap
assert synodx.dispatch_audit_wave._try_wave_failure_recovery is synodx.interfaces.audit_wave_failover._try_wave_failure_recovery
"""
        orders = (
            imports,
            "import synodx.dispatch_audit_wave\n" + "\n".join(
                f"import synodx.interfaces.{stem[:-3]}" for stem in _NEW_MODULES
            ),
        )
        for order in orders:
            with self.subTest(order=order[:60]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_reexport_identity_and_callback_signatures(self) -> None:
        for module, symbols in _MOVED_SYMBOLS.items():
            for symbol in symbols:
                self.assertIs(getattr(daw, symbol), getattr(module, symbol), symbol)
        self.assertEqual(
            list(inspect.signature(daw._confirm_optional_cap).parameters),
            ["state", "role", "excluded", "busy", "limits", "selection"],
        )
        sub_params = inspect.signature(awap._confirm_optional_cap).parameters
        self.assertIn("select_for_state_fn", sub_params)
        self.assertIsNone(sub_params["select_for_state_fn"].default)
        self.assertEqual(sub_params["select_for_state_fn"].kind, inspect.Parameter.KEYWORD_ONLY)


class AuditWaveDecompositionBehaviorTests(unittest.TestCase):
    def test_confirm_optional_cap_short_circuit_and_probe_branches(self) -> None:
        state = {"advisory_role_sources": {"ADVISORY-1": "optional"}}
        role = "ADVISORY-1"
        probes: list[dict] = []

        def fake_select(probe_state, roles, excluded, busy, limits, **kwargs):
            del roles, excluded, busy, limits
            probes.append({"state": probe_state, "kwargs": kwargs})
            return {"hold": "advisory_paid_cost_cap_exceeded"} if len(probes) == 1 else {}

        with mock.patch.object(daw, "_select_for_state", side_effect=fake_select) as patched:
            self.assertTrue(daw._confirm_optional_cap(
                state, role, (), set(), {}, {"selection_diagnostics": {"advisory_cap_omitted": True}}))
            self.assertTrue(daw._confirm_optional_cap(
                state, role, (), set(), {}, {"hold": "advisory_paid_cost_cap_exceeded"}))
            patched.assert_not_called()
            self.assertTrue(daw._confirm_optional_cap(state, role, (), set(), {}, {}))
            self.assertFalse(daw._confirm_optional_cap(state, role, (), set(), {}, {}))
            self.assertEqual(patched.call_count, 2)

        self.assertEqual(len(probes), 2)
        for probe in probes:
            self.assertIsNot(probe["state"], state)
            self.assertEqual(probe["state"]["advisory_role_sources"][role], "explicit_required")
            self.assertEqual(probe["kwargs"], {"strict": True, "advisory_role": role})
        self.assertEqual(state["advisory_role_sources"], {"ADVISORY-1": "optional"})

    def test_submodule_confirm_optional_cap_fail_closed(self) -> None:
        state = {"advisory_role_sources": {"ADVISORY-1": "optional"}}
        with self.assertRaises(ValueError):
            awap._confirm_optional_cap(state, "ADVISORY-1", (), set(), {}, {})
        self.assertEqual(state["advisory_role_sources"], {"ADVISORY-1": "optional"})

    def test_confirm_optional_cap_short_circuit_callback_integrity(self) -> None:
        """R1-B02: 命中业务短路时仍须先校验回调存在，且有效回调短路零调用。"""
        state = {"advisory_role_sources": {"ADVISORY-1": "optional"}}
        selections = (
            ("cap_exceeded", {"hold": "advisory_paid_cost_cap_exceeded"}),
            ("cap_omitted", {"selection_diagnostics": {"advisory_cap_omitted": True}}),
        )
        with mock.patch.object(daw, "_select_for_state",
                               side_effect=AssertionError("callback must not be invoked")) as cb:
            for name, selection in selections:
                for mode in ("omitted", "explicit_none"):
                    with self.subTest(short_circuit=name, callback=mode):
                        with self.assertRaises(ValueError) as ctx:
                            if mode == "omitted":
                                awap._confirm_optional_cap(
                                    state, "ADVISORY-1", (), set(), {}, selection)
                            else:
                                awap._confirm_optional_cap(
                                    state, "ADVISORY-1", (), set(), {}, selection,
                                    select_for_state_fn=None)
                        self.assertEqual(str(ctx.exception), "select_for_state_fn_required")
                        self.assertEqual(state["advisory_role_sources"],
                                         {"ADVISORY-1": "optional"})
            for name, selection in selections:
                with self.subTest(valid_callback_short_circuit=name):
                    self.assertTrue(awap._confirm_optional_cap(
                        state, "ADVISORY-1", (), set(), {}, selection,
                        select_for_state_fn=cb))
            cb.assert_not_called()

    def test_handle_advisory_cap_direct_reexport(self) -> None:
        self.assertIs(daw._handle_advisory_cap, awap._handle_advisory_cap)
        self.assertEqual(
            list(inspect.signature(awap._handle_advisory_cap).parameters),
            ["state", "role"],
        )
        state = {
            "advisory_role_sources": {"ADVISORY-1": "optional", "ADVISORY-2": "explicit_required"},
            "remaining_advisory_roles": ["ADVISORY-1", "ADVISORY-2"],
            "omitted_optional_advisory_roles": [],
            "advisory_cap_hold": None,
            "reasons": [],
        }
        daw._handle_advisory_cap(state, "ADVISORY-1")
        self.assertEqual(state["omitted_optional_advisory_roles"], ["ADVISORY-1"])
        self.assertNotIn("ADVISORY-1", state["remaining_advisory_roles"])
        daw._handle_advisory_cap(state, "ADVISORY-2")
        self.assertEqual(state["advisory_cap_hold"], "advisory_paid_cost_cap_exceeded")
        self.assertEqual(state["reasons"], ["advisory_paid_cost_cap_exceeded"])

    def test_publish_terminal_seat_artifacts_archive_lock_and_replace_fallback(self) -> None:
        source = inspect.getsource(awart._publish_terminal_seat_artifacts)
        self.assertIn("with dc._archive_lock_for_requests(final.values()):", source)
        self.assertNotIn("_publish_with_archive_lock", source)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stage = base / "stage"
            final = base / "final"
            stage.mkdir()
            final.mkdir()
            raw_final = final / "raw.json"
            receipt_final = final / "receipt.json"
            wp_final = final / "wp.json"
            raw_stage = stage / "raw.json"
            receipt_stage = stage / "receipt.json"
            wp_stage = stage / "wp.json"
            raw_stage.write_text("raw-bytes", encoding="utf-8")
            receipt_stage.write_text(json.dumps({"output": {"file": "stale"}}), encoding="utf-8")
            wp_stage.write_text(json.dumps({"wp_id": "wp-test"}), encoding="utf-8")

            events: list[str] = []
            locked_targets: list[tuple[Path, ...]] = []

            @contextlib.contextmanager
            def fake_lock(targets, root=None):
                del root
                locked_targets.append(tuple(targets))
                events.append("lock-enter")
                self.assertTrue(raw_stage.exists())
                self.assertFalse(raw_final.exists())
                yield
                events.append("lock-exit")

            real_replace = Path.replace

            def failing_replace(self_path, target):
                if self_path == wp_stage:
                    raise OSError("cross-device replace")
                return real_replace(self_path, target)

            outcome = {
                "dispatch_id": "audit-d1",
                "attempt_index": 1,
                "_staging_paths": {"raw_output": raw_stage, "receipt": receipt_stage,
                                   "wp_audit_receipt": wp_stage},
                "_final_paths": {"raw_output": raw_final, "receipt": receipt_final,
                                 "wp_audit_receipt": wp_final},
            }
            with mock.patch.object(dc, "_archive_lock_for_requests", side_effect=fake_lock), \
                    mock.patch.object(Path, "replace", autospec=True, side_effect=failing_replace), \
                    mock.patch.object(Path, "write_bytes", autospec=True,
                                      wraps=Path.write_bytes) as write_bytes:
                awart._publish_terminal_seat_artifacts(outcome, [])

            self.assertEqual(len(locked_targets), 1)
            self.assertEqual(set(locked_targets[0]), {raw_final, receipt_final, wp_final})
            self.assertEqual(events, ["lock-enter", "lock-exit"])
            write_bytes.assert_called_once()
            self.assertEqual(raw_final.read_text(encoding="utf-8"), "raw-bytes")
            self.assertEqual(json.loads(receipt_final.read_text(encoding="utf-8"))["output"]["file"],
                             str(raw_final))
            self.assertEqual(json.loads(wp_final.read_text(encoding="utf-8"))["dispatch_id"],
                             "audit-d1")
            self.assertFalse(raw_stage.exists())
            self.assertFalse(receipt_stage.exists())
            self.assertFalse(wp_stage.exists())


if __name__ == "__main__":
    unittest.main()
