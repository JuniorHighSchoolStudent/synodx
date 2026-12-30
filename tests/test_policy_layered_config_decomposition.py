"""WP-P3S2-2: L2 策略层拆分 layered_config_manager 的闭包与回归契约。"""

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.config import layered_config_manager as manager
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.policy.config import config_alignment, config_patch_validators as validators

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = REPO_ROOT / "synodx/policy/config/config_patch_validators.py"
ALIGNMENT_PATH = REPO_ROOT / "synodx/policy/config/config_alignment.py"
MANAGER_PATH = REPO_ROOT / "synodx/policy/config/layered_config_manager.py"

VALIDATOR_FUNCS = (
    "_finite", "_degraded_fallback_tiers", "_merge_trait_min_ranks",
    "_parse_layer_taxonomy_version", "_resolve_patch_taxonomy_version",
    "_normalize_layer_tier_overrides", "_normalize_layer_audit_min_tiers",
    "_normalize_layer_tier_fields", "_validate_pool_allowed_roles_patch",
    "_prepare_credit_multiplier_patch", "_prepare_tier_value_patch",
    "_apply_credit_multiplier_mapping", "_apply_tier_value_mapping",
    "_apply_mapping", "_apply_patch", "_normalize_gate_entry",
    "_subvalue_matches_global", "_prune_project_redundant_overrides", "_changed",
)
ALIGNMENT_FUNCS = (
    "_alignment_config", "_alignment_allowed_roles", "_alignment_balance_mode",
    "_alignment_multipliers", "_alignment_add_model", "_alignment_normalize_tier",
    "_alignment_parse_model_item", "_alignment_pool_names", "_alignment_config_models",
    "_alignment_models_by_pool", "_alignment_model_list", "_alignment_model_entries",
    "_alignment_pool_row", "_alignment_public_prior_meta", "_alignment_roles",
    "build_config_alignment_preview_from_inputs",
)
ALLOWED_L2_IMPORTS = frozenset({
    "synodx.runtime.evidence.capability_evidence_tiers",
    "synodx.policy.routing.cost_routing_policy",
    "synodx.policy.config.model_selection_config_helper",
    "synodx.policy.routing.user_selection_policy",
    "synodx.policy.routing.pool_gate_policy",
    "synodx.policy.config.config_patch_validators",
    "synodx.policy.plan_review.routine_review_scope_policy",
})
FORBIDDEN_IO_ATTRS = frozenset({
    "resolve", "open", "read_text", "read_bytes", "write_text", "write_bytes", "is_file",
})


def _ast_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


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


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class PhysicalBudgetAndArchitectureTests(unittest.TestCase):
    def test_module_and_function_line_caps(self):
        for path in (VALIDATOR_PATH, ALIGNMENT_PATH):
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 380, path.name)
            for name, node in _functions(_ast_tree(path)).items():
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 100,
                                     f"{path.name}:{name}")
        manager_lines = MANAGER_PATH.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(manager_lines), 1470)
        self.assertGreaterEqual(1926 - len(manager_lines), 456)
        for name, node in _functions(_ast_tree(MANAGER_PATH)).items():
            self.assertLessEqual(node.end_lineno - node.lineno + 1, 100,
                                 f"layered_config_manager.py:{name}")

    def test_architecture_gate_and_layer_membership(self):
        report = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(report["aligned"])
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layer = next(item for item in report["layers"]
                     if item["layer_id"] == "2_scheduler_quorum_and_config")
        self.assertIn("synodx/policy/config/config_patch_validators.py", layer["modules"])
        self.assertIn("synodx/policy/config/config_alignment.py", layer["modules"])

    def test_l2_ast_purity_and_complete_closure(self):
        for path, expected in ((VALIDATOR_PATH, VALIDATOR_FUNCS),
                               (ALIGNMENT_PATH, ALIGNMENT_FUNCS)):
            tree = _ast_tree(path)
            defined = _functions(tree)
            for name in expected:
                self.assertIn(name, defined, f"{path.name}:{name}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("layered_config_manager", alias.name)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertNotIn("layered_config_manager", mod)
                    for alias in node.names:
                        self.assertNotIn("layered_config_manager", alias.name)
            for target in _import_targets(tree):
                if target.startswith("synodx."):
                    self.assertIn(target, ALLOWED_L2_IMPORTS, f"{path.name}:{target}")
            io_attrs = {
                node.attr for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IO_ATTRS
            }
            self.assertEqual(io_attrs, set(), f"{path.name}:{io_attrs}")
        self.assertNotIn("_alignment_discovered_rows", _functions(_ast_tree(ALIGNMENT_PATH)))
        self.assertIn("_alignment_discovered_rows", _functions(_ast_tree(MANAGER_PATH)))

    def test_bidirectional_independent_subprocess_imports(self):
        for first, second in (
            ("synodx.policy.config.config_patch_validators", "synodx.policy.config.layered_config_manager"),
            ("synodx.policy.config.config_alignment", "synodx.policy.config.layered_config_manager"),
            ("synodx.policy.config.layered_config_manager", "synodx.policy.config.config_alignment"),
        ):
            code = (
                "import importlib; "
                f"importlib.import_module({first!r}); "
                f"importlib.import_module({second!r}); "
                "m=importlib.import_module('synodx.policy.config.layered_config_manager'); "
                "v=importlib.import_module('synodx.policy.config.config_patch_validators'); "
                "a=importlib.import_module('synodx.policy.config.config_alignment'); "
                "assert m.LayeredConfigError is v.LayeredConfigError; "
                "assert m.EFFECTIVE_CONFIG_VIEW_SCHEMA is a.EFFECTIVE_CONFIG_VIEW_SCHEMA"
            )
            done = subprocess.run(
                [sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT),
                capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, f"{first} -> {second}: {done.stderr}")

    def test_shared_exception_and_constant_identity(self):
        self.assertIs(manager.LayeredConfigError, validators.LayeredConfigError)
        self.assertTrue(issubclass(validators.LayeredConfigError, ValueError))
        self.assertIs(manager._DEGRADED_FALLBACK_TIERS, validators._DEGRADED_FALLBACK_TIERS)
        self.assertIs(manager._DICT_FIELDS, validators._DICT_FIELDS)
        self.assertIs(manager._PRUNE_DELTA_DICT_FIELDS, validators._PRUNE_DELTA_DICT_FIELDS)
        self.assertIs(manager.EFFECTIVE_CONFIG_VIEW_SCHEMA,
                      config_alignment.EFFECTIVE_CONFIG_VIEW_SCHEMA)
        self.assertIs(manager._ALIGNMENT_IDENTITY_FIELDS,
                      config_alignment._ALIGNMENT_IDENTITY_FIELDS)
        self.assertIs(manager._ALIGNMENT_PROBE_FIELDS,
                      config_alignment._ALIGNMENT_PROBE_FIELDS)


class CreditMultiplierRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.global_path = self.home / ".synodx" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"
        self.home.mkdir(parents=True, exist_ok=True)
        self.project_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _load(self):
        return manager.load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=self.project_path)

    def _patch(self, patch, scope="project", **kwargs):
        return manager.preview_config_patch(
            self.root, patch, target_scope=scope,
            global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def _apply(self, patch, scope="project"):
        view = self._load()
        sha = view["global_sha256"] if scope == "global" else view["project_sha256"]
        return manager.apply_config_patch(
            self.root, patch, target_scope=scope, expected_sha256=sha,
            global_config_path=self.global_path,
            project_config_path=self.project_path)

    def test_load_modify_prune_with_credit_multipliers(self):
        _write(self.global_path, {
            "schema": manager.GLOBAL_USER_CONFIG_SCHEMA,
            "model_credit_multipliers": {"model-a": 0.5},
        })
        loaded = self._load()
        self.assertEqual(loaded["effective"]["model_credit_multipliers"], {"model-a": 0.5})
        self.assertEqual(loaded["provenance"]["model_credit_multipliers"], "global")
        patch = {"model_credit_multipliers": {"model-a": 0.5}}
        preview = self._patch(patch)
        self.assertEqual(preview["next_effective"]["model_credit_multipliers"],
                         {"model-a": 0.5})
        applied = self._apply(patch)
        self.assertEqual(applied["effective_config"]["effective_digest"],
                         preview["next_effective_digest"])
        self.assertNotIn("model_credit_multipliers",
                         json.loads(self.project_path.read_text(encoding="utf-8")))
        mod_patch = {"model_credit_multipliers": {"model-a": 0.75}}
        changed = self._apply(mod_patch)
        self.assertEqual(changed["effective_config"]["effective"]["model_credit_multipliers"],
                         {"model-a": 0.75})
        self.assertEqual(self._load()["effective"]["model_credit_multipliers"],
                         {"model-a": 0.75})
        with self.assertRaises(validators.LayeredConfigError) as caught:
            self._patch({"model_credit_multipliers": {"model-a": -1}})
        self.assertEqual(caught.exception.code, "model_credit_multipliers_invalid")

    def test_legal_and_unknown_field_acceptance_equivalence(self):
        _write(self.project_path, {
            "schema": manager.PROJECT_COOP_CONFIG_SCHEMA,
            "mode": "observe",
        })
        legal = self._patch({"cost_tolerance_ratio": 0.1})
        self.assertEqual(legal["next_effective"]["cost_tolerance_ratio"], 0.1)
        direct = validators._apply_patch(
            {"mode": "observe"}, {"cost_tolerance_ratio": 0.1},
            allowed_fields=manager._FIELDS, invoke_validator=manager._invoke)
        self.assertEqual(direct["cost_tolerance_ratio"], 0.1)
        for label, call in (
            ("preview", lambda: self._patch({"unknown_field_xyz": 1})),
            ("apply", lambda: self._apply({"unknown_field_xyz": 1})),
            ("direct", lambda: validators._apply_patch(
                {}, {"unknown_field_xyz": 1},
                allowed_fields=manager._FIELDS, invoke_validator=manager._invoke)),
        ):
            with self.assertRaises(validators.LayeredConfigError) as caught:
                call()
            self.assertEqual(caught.exception.code, "unknown_config_field", label)


class L2PureExecutionTests(unittest.TestCase):
    def test_zero_path_resolve_open_read_text_during_l2_calls(self):
        def _forbid(*_args, **_kwargs):
            raise AssertionError("L2 must not touch disk IO")

        config = {
            "pool_gates": {"pool-a": True},
            "pool_allowed_roles": {"pool-a": ["EXEC-E1"]},
            "cost_balance_mode": "free_first_weighted",
            "model_credit_multipliers": {"tier_e2": 1.5, "pool-a:m1": 0.5},
            "pool_include_models": {"pool-a": ["m1"]},
        }
        with mock.patch.object(Path, "resolve", _forbid), \
                mock.patch.object(Path, "open", _forbid), \
                mock.patch.object(Path, "read_text", _forbid):
            normalized = validators._normalize_layer_tier_fields(
                config, invoke_validator=lambda fn, value: fn(value))
            self.assertEqual(normalized["model_credit_multipliers"]["tier_e2"], 1.5)
            patched = validators._apply_patch(
                {}, {"model_credit_multipliers": {"tier_e2": 2.0}},
                allowed_fields=manager._FIELDS,
                invoke_validator=lambda fn, value: fn(value))
            self.assertEqual(patched["model_credit_multipliers"], {"tier_e2": 2.0})
            pruned = validators._prune_project_redundant_overrides(
                {"model_credit_multipliers": {"tier_e2": 1.5}}, config,
                invoke_validator=lambda fn, value: fn(value))
            self.assertEqual(pruned, {})
            bucket = config_alignment._alignment_models_by_pool(
                [], config, Path("unused-root"))
            self.assertEqual(bucket, {"pool-a": [{"model_id": "m1", "probed_tier": None}]})
            preview = config_alignment.build_config_alignment_preview_from_inputs(
                Path("unused-root"), config, models=[],
                discovered_rows_loader=None, public_prior_loader=lambda _r, _c: None)
            self.assertIn("pool-a", preview["pools"])


class AlignmentPreviewPatchPenetrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-a": True},
            "pool_include_models": {"pool-a": ["cfg-model"]},
            "model_credit_multipliers": {"pool-a:credit-model": 0.4},
            "cost_balance_mode": None,
            "public_prior_path": None,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_models_none_triggers_discovered_rows(self):
        fake_rows = [{"pool": "pool-a", "model_id": "discovered-model"}]
        with mock.patch.object(manager, "_alignment_discovered_rows",
                               return_value=fake_rows) as loader:
            preview = manager.build_config_alignment_preview(self.root, self.effective)
        loader.assert_called_once_with(self.root)
        ids = {row["model_id"] for row in preview["pools"]["pool-a"]["models"]}
        self.assertIn("discovered-model", ids)
        self.assertIn("cfg-model", ids)
        self.assertIn("credit-model", ids)

    def test_models_empty_never_triggers_loader_and_keeps_config_models(self):
        with mock.patch.object(manager, "_alignment_discovered_rows",
                               side_effect=AssertionError("must not load")) as loader:
            preview = manager.build_config_alignment_preview(
                self.root, self.effective, models=[])
        loader.assert_not_called()
        bucket = preview["pools"]["pool-a"]
        self.assertEqual(bucket["include_models"], ["cfg-model"])
        ids = {row["model_id"] for row in bucket["models"]}
        self.assertEqual(ids, {"cfg-model", "credit-model"})
        by_id = {row["model_id"]: row for row in bucket["models"]}
        self.assertEqual(by_id["credit-model"]["effective_credit"], 0.4)

    def test_load_public_prior_for_config_patch_penetrates(self):
        sentinel = {"prior_version": "patched-v9", "prior_sha256": "abc"}
        with mock.patch.object(manager, "_alignment_discovered_rows",
                               side_effect=AssertionError("must not load")), \
                mock.patch.object(manager, "load_public_prior_for_config",
                                  return_value=sentinel) as prior_loader:
            preview = manager.build_config_alignment_preview(
                self.root, self.effective, models=[])
        prior_loader.assert_called_once()
        self.assertTrue(preview["public_prior"]["loaded"])
        self.assertEqual(preview["public_prior"]["prior_version"], "patched-v9")
        self.assertEqual(preview["public_prior"]["prior_sha256"], "abc")


if __name__ == "__main__":
    unittest.main()
