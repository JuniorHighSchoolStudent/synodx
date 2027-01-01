"""WP-P3S7-1: layered_config_manager 四模块 L2 纯策略层拆分契约。"""

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.config import layered_config_manager as manager
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.policy.config import config_alignment, config_effective_validator, config_field_primitives, config_governance_digest, config_patch_validators, config_schema_and_merge

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_PATH = Path(__file__).resolve()
MODULE_PATHS = {
    "schema": REPO_ROOT / "synodx/policy/config/config_schema_and_merge.py",
    "primitives": REPO_ROOT / "synodx/policy/config/config_field_primitives.py",
    "effective": REPO_ROOT / "synodx/policy/config/config_effective_validator.py",
    "governance": REPO_ROOT / "synodx/policy/config/config_governance_digest.py",
}
MANAGER_PATH = REPO_ROOT / "synodx/policy/config/layered_config_manager.py"

FORBIDDEN_IO_ATTRS = frozenset({
    "resolve", "open", "read_text", "read_bytes", "write_text", "write_bytes", "is_file",
})
FORBIDDEN_IMPORT_STEMS = frozenset({
    "layered_config_manager", "project_swimlane_topology", "store_locked_json",
    "layered_config_persistence", "paths",
})

SCHEMA_SYMBOLS = (
    "GLOBAL_USER_CONFIG_SCHEMA", "PROJECT_COOP_CONFIG_SCHEMA",
    "GLOBAL_ONLY_SECURITY_FIELDS", "_GLOBAL_ONLY_SECURITY_FIELDS",
    "PROJECT_ONLY_CONFIG_FIELDS", "GLOBAL_ONLY_CONFIG_FIELDS",
    "_PLUGIN_ID_RE", "_HOST_LABEL_RE", "_HOST_CHARS", "_POLICY_ERRORS",
    "_HOLD_ERRORS", "_SOURCES", "_MODES", "_PREFS", "_AUDIT_GRANULARITIES",
    "_PLAN_CROSS_REVIEW_MODES", "_QUORUM_SHORTAGE_STRATEGIES",
    "_DEFAULT_PLAN_CROSS_REVIEW_MODE", "_DEFAULT_QUORUM_SHORTAGE_STRATEGY",
    "DEFAULT_QUORUM_MIN_REVIEWERS", "DEFAULT_QUORUM_MIN_SUPERVISORS",
    "DEFAULT_ADVISORY_SEATS_ENABLED", "DEFAULT_ADVISORY_SEAT_COUNT",
    "_DEFAULT_COST_TOLERANCE_RATIO", "_DEFAULT_COST_TOLERANCE_ABS",
    "_DEFAULT_ADVISORY_PAID_COST_CAP_RATIO",
    "_DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC", "_DEFAULT_DEFICIT_CLAMP_MAX",
    "_IN_FLIGHT", "_GOVERNANCE_DIGEST_KEYS", "_FIELDS",
    "_digest", "_canonical_digest", "_merge_denylist", "_merge_pool_denylists",
    "_gate_enabled_flag", "_merge_pool_control_entry", "_dedup_control_models",
    "_merge_pool_model_controls", "_merge_pool_gates",
    "_merge_cascade_policy_layer", "_project_gate_lock", "_project_relaxes_gate",
    "_merge_layer", "_invoke", "_prune_project_redundant_overrides",
    "_validate_scope_fields",
)
PRIMITIVE_SYMBOLS = (
    "_limits", "_sources", "_token", "_argv", "_rel", "_paths", "_timeouts",
    "_int_low", "_int_range", "_port", "_text", "_choice", "_public_prior_path",
    "_float_range", "_validate_float_policy", "_plugin_id", "_enabled_plugins",
    "_plugin_configs", "_audit_granularities", "_bool_field", "_has_control_chars",
    "_valid_hostname", "_allowed_hosts",
)
EFFECTIVE_SYMBOLS = (
    "_pool_controls", "_binding_pool_model", "_bound_forbidden_models",
    "_validate_pool_control_conflicts", "_legacy_control_conflicts",
    "_selection_policy", "_validate_effective",
)
GOVERNANCE_SYMBOLS = (
    "_governance_payload", "_advisory_policy_values",
    "resolve_advisory_and_shortage_policy",
    "compute_effective_governance_policy_digest", "_allocation", "_preview_body",
    "attach_preview_allocation", "_dump_scope", "_sanitize_cross_field_probe",
)
MOVED_SPECS = (
    ("schema", config_schema_and_merge, SCHEMA_SYMBOLS),
    ("primitives", config_field_primitives, PRIMITIVE_SYMBOLS),
    ("effective", config_effective_validator, EFFECTIVE_SYMBOLS),
    ("governance", config_governance_digest, GOVERNANCE_SYMBOLS),
)
RETAINED_SYMBOLS = (
    "_defaults", "_read_layer", "_allowed_roots", "_swimlanes_cfg", "_compose",
    "_view", "default_global_config_path", "default_project_config_path",
    "_locate", "load_effective_config", "read_project_layer_config", "_scope_body",
    "_scope_pair", "preview_config_patch", "_validate_patch_before_cas",
    "_apply_locked_patch", "_same_lock_path", "apply_config_patch",
    "load_public_prior_for_config", "_alignment_discovered_rows",
    "build_config_alignment_preview",
)


def _ast_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _defined_names(tree: ast.Module) -> set[str]:
    names = set(_functions(tree))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets
                         if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _import_targets(tree: ast.Module) -> set[str]:
    targets = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                base = "synodx.policy" if node.level == 1 else "synodx"
                targets.add(f"{base}.{module}" if module else base)
            else:
                targets.add(module)
    return targets


def _module_rank_map() -> dict[str, int]:
    report = audit_architecture_catalog_and_imports(REPO_ROOT)
    ranks = {}
    for index, layer in enumerate(report["layers"], 1):
        for rel in layer["modules"]:
            fqn = rel[:-3].replace("/", ".")
            if fqn.endswith(".__init__"):
                fqn = fqn[: -len(".__init__")]
            ranks[fqn] = index
    return ranks


def _moved_baseline_symbols() -> list[str]:
    names = []
    for _key, _module, symbols in MOVED_SPECS:
        names.extend(name for name in symbols if name != "_validate_effective")
    return names


class PhysicalBudgetAndPurityTests(unittest.TestCase):
    def test_module_and_function_line_caps_and_clean_eof(self):
        for key, path in MODULE_PATHS.items():
            text = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), 380, key)
            self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"), key)
            self.assertTrue(all(line == line.rstrip(" \t") for line in text.splitlines()), key)
        manager_text = MANAGER_PATH.read_text(encoding="utf-8")
        self.assertLessEqual(len(manager_text.splitlines()), 480)
        self.assertTrue(manager_text.endswith("\n") and not manager_text.endswith("\n\n"))
        self.assertTrue(all(line == line.rstrip(" \t")
                            for line in manager_text.splitlines()))
        for path in (*MODULE_PATHS.values(), MANAGER_PATH, TEST_PATH):
            tree = _ast_tree(path)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 100,
                                         f"{path.name}:{node.name}")
        validate_node = _functions(_ast_tree(MANAGER_PATH))["_validate"]
        self.assertEqual(validate_node.end_lineno - validate_node.lineno + 1, 2)

    def test_ast_purity_zero_io_forbidden_imports_and_zero_backrefs(self):
        ranks = _module_rank_map()
        for key, path in MODULE_PATHS.items():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("layered_config_manager", text, key)
            tree = _ast_tree(path)
            io_attrs = {
                node.attr for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IO_ATTRS
            }
            self.assertEqual(io_attrs, set(), f"{key}:{io_attrs}")
            for target in _import_targets(tree):
                self.assertFalse(
                    any(stem in target.split(".") for stem in FORBIDDEN_IMPORT_STEMS),
                    f"{key}:{target}")
                rank = ranks.get(target)
                if rank is not None:
                    self.assertLessEqual(rank, 2, f"{key}:{target}:rank={rank}")

    def test_architecture_gate_reports_aligned_with_new_modules(self):
        report = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(report["aligned"])
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layer = next(item for item in report["layers"]
                     if item["layer_id"] == "2_scheduler_quorum_and_config")
        for path in MODULE_PATHS.values():
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertIn(rel, layer["modules"])

    def test_symbol_allocation_re_exports_and_identities(self):
        baseline = [*RETAINED_SYMBOLS, *_moved_baseline_symbols(), "_validate"]
        self.assertEqual(len(baseline), 107)
        for name in baseline:
            self.assertTrue(hasattr(manager, name), name)
        moved_baseline = _moved_baseline_symbols()
        self.assertEqual(len(moved_baseline), 85)
        for key, module, symbols in MOVED_SPECS:
            defined = _defined_names(_ast_tree(MODULE_PATHS[key]))
            for name in symbols:
                self.assertIn(name, defined, f"{key}:{name}")
                self.assertTrue(hasattr(module, name), f"{key}:{name}")
                self.assertIs(getattr(manager, name), getattr(module, name),
                              f"{key}:{name}")
        retained_defined = _defined_names(_ast_tree(MANAGER_PATH))
        for name in (*RETAINED_SYMBOLS, "_validate"):
            self.assertIn(name, retained_defined)
        self.assertIs(manager.LayeredConfigError, config_patch_validators.LayeredConfigError)
        self.assertIs(manager.EFFECTIVE_CONFIG_VIEW_SCHEMA,
                      config_alignment.EFFECTIVE_CONFIG_VIEW_SCHEMA)
        self.assertIs(manager._FIELDS, config_schema_and_merge._FIELDS)
        self.assertIsInstance(manager._FIELDS, frozenset)
        self.assertEqual(manager._FIELDS,
                         frozenset(manager._defaults(Path(".")).keys()) | {"mode_authorization"})
        self.assertIn('s1_review_mode', manager._FIELDS)
        self.assertEqual(len(manager._FIELDS), 69)

    def test_bidirectional_fresh_subprocess_imports(self):
        module_names = (
            "synodx.policy.config.config_schema_and_merge",
            "synodx.policy.config.config_field_primitives",
            "synodx.policy.config.config_effective_validator",
            "synodx.policy.config.config_governance_digest",
        )
        for module_name in module_names:
            for first, second in (
                (module_name, "synodx.policy.config.layered_config_manager"),
                ("synodx.policy.config.layered_config_manager", module_name),
            ):
                code = (
                    "import importlib; "
                    f"importlib.import_module({first!r}); "
                    f"importlib.import_module({second!r}); "
                    "m=importlib.import_module('synodx.policy.config.layered_config_manager'); "
                    "v=importlib.import_module('synodx.policy.config.config_patch_validators'); "
                    "a=importlib.import_module('synodx.policy.config.config_alignment'); "
                    "s=importlib.import_module('synodx.policy.config.config_schema_and_merge'); "
                    "e=importlib.import_module('synodx.policy.config.config_effective_validator'); "
                    "assert m.LayeredConfigError is v.LayeredConfigError; "
                    "assert m.EFFECTIVE_CONFIG_VIEW_SCHEMA is a.EFFECTIVE_CONFIG_VIEW_SCHEMA; "
                    "assert m._FIELDS is s._FIELDS; "
                    "assert m._validate_effective is e._validate_effective"
                )
                done = subprocess.run(
                    [sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT),
                    capture_output=True, text=True, check=False)
                self.assertEqual(done.returncode, 0,
                                 f"{first} -> {second}: {done.stderr}")


class ManagerWrapperAndPatchPenetrationTests(unittest.TestCase):
    def test_validate_wrapper_delegates_with_retained_callbacks(self):
        raw = manager._defaults(Path("."))
        normalized = manager._validate(raw)
        direct = manager._validate_effective(
            raw, swimlanes_validator=manager._swimlanes_cfg,
            allowed_roots_validator=manager._allowed_roots)
        self.assertEqual(normalized, direct)
        self.assertIs(manager._validate_effective,
                      config_effective_validator._validate_effective)

    def test_default_global_config_path_patch_penetrates_locate(self):
        custom = Path("patched-global-config.json")
        with mock.patch.object(manager, "default_global_config_path",
                               return_value=custom) as patched:
            root, g_path, p_path = manager._locate(
                Path("."), None, Path("project-config.json"))
        patched.assert_called_once_with()
        self.assertEqual(g_path, custom)
        self.assertEqual(root, Path("."))
        self.assertEqual(p_path, Path("project-config.json"))

    def test_load_effective_config_patch_penetrates_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_path = root / "home" / ".synodx" / "user-config.json"
            p_path = root / "coordination" / "project-config.json"
            view = manager.load_effective_config(
                root, global_config_path=g_path, project_config_path=p_path)
            with mock.patch.object(manager, "load_effective_config",
                                   return_value=view) as patched:
                preview = manager.preview_config_patch(
                    root, {"mode": "active"},
                    global_config_path=g_path, project_config_path=p_path)
        patched.assert_called_once_with(
            root, global_config_path=g_path, project_config_path=p_path)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["next_effective"]["mode"], "active")

    def test_alignment_discovered_rows_patch_penetrates(self):
        root = Path("unused-root")
        effective = self._alignment_effective()
        fake_rows = [{"pool": "pool-a", "model_id": "discovered-model"}]
        with mock.patch.object(manager, "_alignment_discovered_rows",
                               return_value=fake_rows) as loader:
            preview = manager.build_config_alignment_preview(root, effective)
        loader.assert_called_once_with(root)
        ids = {row["model_id"] for row in preview["pools"]["pool-a"]["models"]}
        self.assertIn("discovered-model", ids)

    def test_public_prior_loader_patch_penetrates(self):
        sentinel = {"prior_version": "patched-v9", "prior_sha256": "abc"}
        with mock.patch.object(manager, "load_public_prior_for_config",
                               return_value=sentinel) as prior_loader:
            preview = manager.build_config_alignment_preview(
                Path("unused-root"), self._alignment_effective(), models=[])
        prior_loader.assert_called_once()
        self.assertTrue(preview["public_prior"]["loaded"])
        self.assertEqual(preview["public_prior"]["prior_version"], "patched-v9")
        self.assertEqual(preview["public_prior"]["prior_sha256"], "abc")

    def _alignment_effective(self) -> dict:
        return {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-a": True},
            "pool_include_models": {"pool-a": ["cfg-model"]},
            "model_credit_multipliers": {"pool-a:credit-model": 0.4},
            "cost_balance_mode": None, "public_prior_path": None,
        }


class GovernanceDigestParityTests(unittest.TestCase):
    def test_governance_digest_and_advisory_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            view = manager.load_effective_config(
                root, global_config_path=root / "g.json",
                project_config_path=root / "p.json")
        effective = view["effective"]
        digest = manager.compute_effective_governance_policy_digest(view)
        self.assertEqual(
            digest,
            config_governance_digest.compute_effective_governance_policy_digest(effective))
        self.assertEqual(
            digest,
            manager.compute_effective_governance_policy_digest(effective))
        governance_changed = dict(effective, quorum_min_reviewers=3)
        self.assertNotEqual(
            digest,
            manager.compute_effective_governance_policy_digest(governance_changed))
        non_governance_changed = dict(effective, project_id="other-project")
        self.assertEqual(
            digest,
            manager.compute_effective_governance_policy_digest(non_governance_changed))
        self.assertEqual(
            manager.resolve_advisory_and_shortage_policy(view),
            config_governance_digest.resolve_advisory_and_shortage_policy(effective))


if __name__ == "__main__":
    unittest.main()
