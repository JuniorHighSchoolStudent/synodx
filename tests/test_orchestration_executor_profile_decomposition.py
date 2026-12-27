"""Decomposition contract tests for WP-P3S6-2 executor profile modules."""

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_executor_profile as dep
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.orchestration import (
    executor_profile_boundaries as bnd,
    executor_profile_capabilities as cap,
    executor_profile_env_paths as envp,
    executor_profile_primitives as prim,
    executor_profile_resolution as res,
)

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "synodx" / "orchestration"
SOURCE = ROOT / "synodx" / "dispatch_executor_profile.py"
MODULE_CAP = 380
SOURCE_CAP = 500
FUNC_CAP = 100

NATIVE_SYMBOLS = (
    "_IGNORED_SNAPSHOT_CAP", "_IGNORED_SNAPSHOT_MAX_FILES", "_run_git_bytes",
    "_file_sha_strict", "_git_meta_files", "_capture_git_meta_digest",
    "_norm_rel", "_is_excluded_rel", "_record_ignored_file",
    "_collect_ignored_dir_files", "_parse_porcelain_status",
    "_resolve_git_excludes", "capture_git_workspace_snapshot",
    "_entries_confirmed_differ", "snapshots_content_differ",
)
PRIMITIVES_SYMBOLS = (
    "_UNSUPPORTED", "_SUPPORTED", "_UNKNOWN", "_FORBIDDEN_READONLY_SUBSTRINGS",
    "_AUTO_APPROVE_MARKERS", "_ALLOWED_AGENT_PROFILE_TOOLS", "_TOOLS_LINE_RE",
    "_YAML_ITEM_RE", "_RUNTIME_PLACEHOLDERS", "_POLICY_PATH_FLAGS",
    "_POLICY_VAR_RE", "_has_runtime_placeholder", "DispatchProfileError",
    "non_interactive_capability", "semantic_failure_patterns",
    "effective_entry", "_supports_mode", "_MODE_OVERRIDE_NAMES",
    "_CONTRACT_CAPABILITY_KEYS", "_merge_capability_boundary",
    "validate_mode_overrides", "_CAPABILITY_KEY_GROUPS",
)
CAPABILITIES_SYMBOLS = (
    "_MISSING", "_VALID_EXECUTION_STYLES", "_ATTACHMENT_DELIVERY_FIELDS",
    "_ATTACHMENT_DELIVERY_POSITIVE_INTS", "_cap_values_equal",
    "_extract_layer_capability_keys", "_validate_layer_capability_keys",
    "_resolved_capability_view", "resolve_executor_execution_style",
    "_role_fit_tuple", "resolve_executor_role_fit", "_positive_int_or_missing",
    "_nonempty_str_or_missing", "_normalize_attachment_delivery",
    "resolve_executor_input_limits",
)
ENV_PATHS_SYMBOLS = (
    "_stripped", "_raw_text", "_string_list", "_json_safe",
    "_normalized_non_interactive", "_explicit_env_value",
    "_explicit_home_override", "_policy_home_from_env", "_expand_policy_home",
    "_expand_policy_text", "_resolved_policy_mode", "_policy_path_text",
    "_entry_blocked_env_keys", "_expand_policy_path", "_entry_policy_env",
    "_checked_policy_path", "_expanded_policy_flag_value",
    "expand_policy_flag_argv", "_validate_external_policy_files",
    "_effective_argv", "_flag_values", "_flag_value",
)
RESOLUTION_SYMBOLS = (
    "has_permission_boundary_marker", "resolve_entry_for_mode", "_model_of",
    "_mode_resolved_view", "_resolved_match", "match_executor_profile",
    "_hit", "evaluate_semantic_state", "validate_executor_model_identity",
    "_external_policy_digests", "compute_executor_fingerprint",
)
BOUNDARIES_SYMBOLS = (
    "_has_forbidden_readonly_token", "_validate_readonly_settings_file",
    "_parse_agent_profile_tools", "_validate_readonly_agent_profile",
    "_validate_readonly_repo_boundary", "_validate_argv_policy_files",
    "validate_host_hook_isolation", "resolve_host_hook_isolation",
    "validate_readonly_tool_access", "resolve_sensitive_read_isolation",
    "_has_auto_approve_marker", "validate_work_approval_mode",
    "infer_work_approval_mode",
)
MODULES = {
    "executor_profile_primitives.py": prim,
    "executor_profile_capabilities.py": cap,
    "executor_profile_env_paths.py": envp,
    "executor_profile_resolution.py": res,
    "executor_profile_boundaries.py": bnd,
}
MOVED_SYMBOLS = {
    "executor_profile_primitives.py": PRIMITIVES_SYMBOLS,
    "executor_profile_capabilities.py": CAPABILITIES_SYMBOLS,
    "executor_profile_env_paths.py": ENV_PATHS_SYMBOLS,
    "executor_profile_resolution.py": RESOLUTION_SYMBOLS,
    "executor_profile_boundaries.py": BOUNDARIES_SYMBOLS,
}
EXPECTED_SIBLINGS = {
    "executor_profile_primitives.py": set(),
    "executor_profile_capabilities.py": {"executor_profile_primitives"},
    "executor_profile_env_paths.py": {"executor_profile_primitives"},
    "executor_profile_resolution.py": {
        "executor_profile_primitives", "executor_profile_capabilities",
        "executor_profile_env_paths",
    },
    "executor_profile_boundaries.py": {
        "executor_profile_primitives", "executor_profile_env_paths",
        "executor_profile_resolution",
    },
}


def _function_spans(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _top_level_defined_names(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


class SizeAndLayoutTests(unittest.TestCase):
    def test_module_and_function_size_limits(self):
        for filename in MODULES:
            path = ORCH / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), MODULE_CAP, filename)
            for name, size in _function_spans(path):
                self.assertLessEqual(size, FUNC_CAP, f"{filename}:{name}")
        source_lines = SOURCE.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(source_lines), SOURCE_CAP)
        for name, size in _function_spans(SOURCE):
            self.assertLessEqual(size, FUNC_CAP, f"dispatch_executor_profile:{name}")

    def test_architecture_catalog_l4_membership(self):
        audit = audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(audit["aligned"])
        self.assertEqual(audit["unmapped_modules"], [])
        self.assertEqual(audit["dependency_violations"], [])
        l4 = next(layer["modules"] for layer in audit["layers"]
                  if layer["layer_id"] == "4_pipeline_dag_and_execution")
        for filename in MODULES:
            self.assertIn(f"synodx/orchestration/{filename}", l4)

    def test_zero_backreferences_acyclic_dag(self):
        module_stems = {name[:-3] for name in MODULES}
        siblings = {}
        for filename in MODULES:
            path = ORCH / filename
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("dispatch_executor_profile", text, filename)
            tree = ast.parse(text, filename=str(path))
            found = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                    stem = node.module.split(".")[-1]
                    self.assertNotEqual(stem, "dispatch_executor_profile", filename)
                    if stem in module_stems and stem != filename[:-3]:
                        found.add(stem)
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        self.assertNotIn("dispatch_executor_profile", alias.name, filename)
            siblings[filename[:-3]] = found
        self.assertEqual(
            siblings,
            {k[:-3]: v for k, v in EXPECTED_SIBLINGS.items()},
        )
        visiting, visited = set(), set()

        def visit(name):
            self.assertNotIn(name, visiting, f"sibling cycle at {name}")
            if name in visited:
                return
            visiting.add(name)
            for dependency in siblings[name]:
                visit(dependency)
            visiting.remove(name)
            visited.add(name)

        for name in siblings:
            visit(name)


class SymbolParityTests(unittest.TestCase):
    def test_98_baseline_symbols_and_83_moved_identity(self):
        self.assertEqual(len(NATIVE_SYMBOLS), 15)
        self.assertEqual(len(PRIMITIVES_SYMBOLS), 22)
        self.assertEqual(len(CAPABILITIES_SYMBOLS), 15)
        self.assertEqual(len(ENV_PATHS_SYMBOLS), 22)
        self.assertEqual(len(RESOLUTION_SYMBOLS), 11)
        self.assertEqual(len(BOUNDARIES_SYMBOLS), 13)
        moved = [name for names in MOVED_SYMBOLS.values() for name in names]
        self.assertEqual(len(moved), 83)
        self.assertEqual(len(set(moved)), 83)
        self.assertEqual(len(set(NATIVE_SYMBOLS) | set(moved)), 98)
        for name in (*NATIVE_SYMBOLS, *moved):
            self.assertTrue(hasattr(dep, name), name)
        for filename, names in MOVED_SYMBOLS.items():
            owner = MODULES[filename]
            for name in names:
                self.assertTrue(hasattr(owner, name), f"{filename}:{name}")
                self.assertIs(getattr(dep, name), getattr(owner, name), name)
        self.assertIs(dep.DispatchProfileError, prim.DispatchProfileError)
        self.assertTrue(issubclass(prim.DispatchProfileError, ValueError))

    def test_native_15_defined_in_main_and_moved_not_defined_there(self):
        defined = _top_level_defined_names(SOURCE)
        self.assertEqual(defined, set(NATIVE_SYMBOLS))
        moved = {name for names in MOVED_SYMBOLS.values() for name in names}
        self.assertEqual(defined & moved, set())
        for filename, names in MOVED_SYMBOLS.items():
            self.assertGreater(len(names), 0, filename)


class FreshImportTests(unittest.TestCase):
    def test_bidirectional_fresh_subprocess_imports(self):
        order_a = (
            "import synodx.orchestration.executor_profile_primitives; "
            "import synodx.orchestration.executor_profile_capabilities; "
            "import synodx.orchestration.executor_profile_env_paths; "
            "import synodx.orchestration.executor_profile_resolution; "
            "import synodx.orchestration.executor_profile_boundaries; "
            "import synodx.dispatch_executor_profile"
        )
        order_b = (
            "import synodx.dispatch_executor_profile; "
            "import synodx.orchestration.executor_profile_boundaries; "
            "import synodx.orchestration.executor_profile_resolution; "
            "import synodx.orchestration.executor_profile_env_paths; "
            "import synodx.orchestration.executor_profile_capabilities; "
            "import synodx.orchestration.executor_profile_primitives"
        )
        check = (
            "from synodx import dispatch_executor_profile as dep\n"
            "from synodx.orchestration import executor_profile_primitives as prim\n"
            "from synodx.orchestration import executor_profile_capabilities as cap\n"
            "from synodx.orchestration import executor_profile_env_paths as envp\n"
            "from synodx.orchestration import executor_profile_resolution as res\n"
            "from synodx.orchestration import executor_profile_boundaries as bnd\n"
            "assert dep.DispatchProfileError is prim.DispatchProfileError\n"
            "assert dep.expand_policy_flag_argv is envp.expand_policy_flag_argv\n"
            "assert dep.compute_executor_fingerprint is res.compute_executor_fingerprint\n"
            "assert dep.resolve_executor_input_limits is cap.resolve_executor_input_limits\n"
            "assert dep.validate_work_approval_mode is bnd.validate_work_approval_mode\n"
            "assert dep.capture_git_workspace_snapshot is not None\n"
            "assert not hasattr(prim, '_run_git_bytes')\n"
        )
        for order in (order_a, order_b):
            with self.subTest(order=order[:42]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class NativePatchPenetrationTests(unittest.TestCase):
    def _ignored_dir_fixture(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        ignored = root / "ign"
        ignored.mkdir()
        for index in range(3):
            (ignored / f"f{index}.log").write_text(f"v{index}\n", encoding="utf-8")
        return tmp, root

    def test_ignored_snapshot_cap_patch_penetrates(self):
        tmp, root = self._ignored_dir_fixture()
        self.addCleanup(tmp.cleanup)
        raw = b"!! ign/\x00"
        entries, ignored, error = dep._parse_porcelain_status(root, raw, ())
        self.assertIsNone(error)
        self.assertEqual(len(ignored), 3)
        with mock.patch.object(dep, "_IGNORED_SNAPSHOT_CAP", 1):
            entries, ignored, error = dep._parse_porcelain_status(root, raw, ())
        self.assertIsNone(error)
        self.assertEqual(len(ignored), 2)
        self.assertEqual(ignored["__overflow_digest__"][0], "overflow_sha256")
        self.assertEqual(ignored["__overflow_digest__"][1], 2)

    def test_ignored_snapshot_max_files_patch_penetrates(self):
        tmp, root = self._ignored_dir_fixture()
        self.addCleanup(tmp.cleanup)
        raw = b"!! ign/\x00"
        with mock.patch.object(dep, "_IGNORED_SNAPSHOT_MAX_FILES", 1):
            entries, ignored, error = dep._parse_porcelain_status(root, raw, ())
        self.assertEqual(error, "ignored_snapshot_incomplete")
        self.assertIsNone(ignored)

    def test_run_git_bytes_patch_penetrates_capture_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                    dep, "_run_git_bytes", return_value=(-1, b"", "TimeoutExpired"),
            ) as spy:
                result = dep.capture_git_workspace_snapshot(tmp)
        self.assertGreaterEqual(spy.call_count, 1)
        self.assertIs(result["is_git"], None)
        self.assertIs(result["ok"], False)
        self.assertIn("TimeoutExpired", result["error"])


class FingerprintAndBoundaryParityTests(unittest.TestCase):
    def test_fingerprint_parity_and_sensitivity(self):
        entry = {
            "pool": "pool-a", "model_id": "model-a", "resolved_model": "model-a",
            "argv_template": ["--flag"], "env": {"B": "2", "A": "1"},
            "modes": ["ask", "work"],
            "capability_boundary": {"execution_style": "interactive_tools"},
        }
        fingerprint = dep.compute_executor_fingerprint(entry)
        self.assertEqual(len(fingerprint), 64)
        self.assertEqual(
            fingerprint, res.compute_executor_fingerprint(entry))
        noisy = {**entry, "timeout_seconds": 99, "description": "cosmetic"}
        self.assertEqual(fingerprint, dep.compute_executor_fingerprint(noisy))
        changed = {**entry, "model_id": "model-b"}
        self.assertNotEqual(fingerprint, dep.compute_executor_fingerprint(changed))
        override = {**entry, "mode_overrides": {"ask": {"argv_template": ["--ask"]}}}
        self.assertNotEqual(
            dep.compute_executor_fingerprint(override, mode="ask"),
            dep.compute_executor_fingerprint(override, mode="work"),
        )

    def test_fingerprint_external_policy_digest_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "settings.json"
            policy.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
            entry = {
                "pool": "pool-a", "model_id": "model-a",
                "argv_template": ["--settings", str(policy)],
            }
            first = dep.compute_executor_fingerprint(entry)
            _, digests = res._external_policy_digests(
                entry, entry["argv_template"])
            self.assertEqual(set(digests), {str(policy)})
            self.assertEqual(first, res.compute_executor_fingerprint(entry))
            policy.write_text('{"permissions": {"deny": ["write_file"]}}',
                              encoding="utf-8")
            second = dep.compute_executor_fingerprint(entry)
        self.assertNotEqual(first, second)

    def test_boundary_validation_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "agent.yaml"
            profile.write_text("tools:\n  - read_file\n  - grep\n", encoding="utf-8")
            valid = {
                "pool": "p", "model_id": "m", "modes": ["ask"],
                "declared_readonly": True,
                "argv_template": ["--agent-profile", str(profile)],
                "capability_boundary": {
                    "tool_access": "readonly_repo",
                    "sensitive_read_isolation": "unverified_host_user",
                },
            }
            self.assertEqual(dep.validate_readonly_tool_access(valid), "readonly_repo")
            self.assertEqual(
                dep.validate_readonly_tool_access(valid),
                bnd.validate_readonly_tool_access(valid),
            )
            self.assertEqual(
                dep.resolve_sensitive_read_isolation(valid),
                "unverified_host_user",
            )
            bad_flag = {**valid, "argv_template": [
                "--agent-profile", str(profile), "--yolo"]}
            with self.assertRaises(prim.DispatchProfileError) as ctx:
                dep.validate_readonly_tool_access(bad_flag)
            self.assertEqual(ctx.exception.code, "readonly_forbidden_flag")
            profile.write_text("tools:\n  - bash\n", encoding="utf-8")
            with self.assertRaises(prim.DispatchProfileError) as ctx:
                dep.validate_readonly_tool_access(valid)
            self.assertEqual(ctx.exception.code, "readonly_agent_profile_invalid")

    def test_work_approval_mode_parity(self):
        auto = {
            "pool": "p", "model_id": "m", "modes": ["work"],
            "argv_template": ["--always-approve"],
            "capability_boundary": {"work_approval_mode": "auto_approve"},
        }
        self.assertEqual(dep.validate_work_approval_mode(auto), "auto_approve")
        self.assertEqual(
            dep.validate_work_approval_mode(auto),
            bnd.validate_work_approval_mode(auto),
        )
        self.assertEqual(dep.infer_work_approval_mode(auto), "auto_approve")
        missing = {**auto, "argv_template": ["--prompt"]}
        with self.assertRaises(prim.DispatchProfileError) as ctx:
            dep.validate_work_approval_mode(missing)
        self.assertEqual(ctx.exception.code, "work_auto_approve_flag_missing")
        conflict = {**auto, "declared_readonly": True}
        with self.assertRaises(prim.DispatchProfileError) as ctx:
            dep.validate_work_approval_mode(conflict)
        self.assertEqual(ctx.exception.code, "work_declared_readonly_conflict")
        unspecified = {**auto, "capability_boundary": {}}
        self.assertEqual(
            dep.validate_work_approval_mode(unspecified), "unspecified")
        self.assertEqual(dep.infer_work_approval_mode(unspecified), "auto_approve")
        inferred_unknown = {**unspecified, "argv_template": ["--prompt"]}
        self.assertEqual(dep.infer_work_approval_mode(inferred_unknown), "unknown")


if __name__ == "__main__":
    unittest.main()
