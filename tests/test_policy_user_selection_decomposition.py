"""Decomposition contract tests for the user selection policy facade and policy modules."""
import ast
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FACADE = "synodx/user_selection_policy.py"
SUBMODULES = {
    "primitives": "synodx/policy/selection_policy_primitives.py",
    "cascade": "synodx/policy/selection_cascade_policy.py",
    "deficits": "synodx/policy/selection_pool_deficits.py",
    "audit_and_roles": "synodx/policy/selection_audit_and_roles.py",
    "evaluator": "synodx/policy/selection_policy_evaluator.py",
}
MODULE_SPECS = {
    "primitives": (
        "SELECTION_POLICY_SCHEMA", "SELECTION_RESULT_SCHEMA",
        "UNKNOWN_FAMILY_SENTINELS", "resolve_effective_family",
        "RANKING_PREFERENCES", "_FILTER_FIELDS", "SelectionPolicyError",
        "DEFAULT_TRAIT_MIN_EXEC_RANKS", "VALID_TASK_TRAITS", "HARD_FLOOR_TRAITS",
        "_DEFAULT_COST_TOLERANCE_RATIO", "_DEFAULT_COST_TOLERANCE_ABS",
        "_DEFAULT_ADVISORY_PAID_COST_CAP_RATIO",
        "_DEFAULT_DEFICIT_DECAY_HALF_LIFE_SEC", "_DEFAULT_DEFICIT_CLAMP_MAX",
        "_POLICY_FLOAT_DEFAULTS", "_POLICY_FLOAT_RANGES", "_is_nonbool_int",
        "is_protected_audit_seat", "_string", "_strings",
        "_parse_policy_taxonomy_version", "_tier_mapping", "ADVISORY_ROLE_RE",
        "_ADVISORY_ROLE_RE", "_FAMILY_TOKEN_RE", "normalize_family_tokens",
        "normalize_cost_balance_mode", "_normalize_public_prior_path",
    ),
    "cascade": (
        "_CASCADE_POLICY_FIELDS", "_BOOL_CASCADE_FIELDS", "_COMPLEXITY_MIN_RANKS",
        "default_cascade_routing_policy", "_cascade_invalid",
        "_normalize_cascade_traits", "_normalize_cascade_ranks",
        "normalize_cascade_routing_policy", "_cascade_policy_body",
        "resolve_trait_min_rank", "_complexity_rank", "resolve_cascade_floor_plan",
        "_fingerprint_changed", "evaluate_free_trial_circuit",
    ),
    "deficits": (
        "normalize_pool_usage_weights", "normalize_prior_pool_usage",
        "pool_pressure_metrics", "_clip_deficit", "_finite_deficit_number",
        "_deficit_entry", "decay_pool_deficits", "update_pool_deficits",
    ),
    "audit_and_roles": (
        "VALID_AUDIT_PURPOSES", "VALID_AUDIT_CONTEXT_MODES",
        "INLINE_FIRST_AUDIT_PURPOSES", "VALID_REQUIRED_TOOL_ACCESS",
        "VALID_ADVISORY_SEAT_TOOL_ACCESS", "_AUDIT_CAPABILITY_POLICY_CHOICES",
        "_AUDIT_CAPABILITY_POLICY_INT_RANGES", "_AUDIT_CAPABILITY_POLICY_BOOL_FIELDS",
        "_AUDIT_CAPABILITY_POLICY_FIELDS", "default_audit_capability_policy",
        "_audit_capability_invalid", "normalize_audit_capability_policy",
        "resolve_audit_capability_requirement", "_valid_role_rule",
        "normalize_pool_allowed_roles", "_role_rule_matches",
        "evaluate_pool_role_allowed", "resolve_audit_role_min_rank",
    ),
    "evaluator": (
        "_check_pool_controls_conflict", "_model_preferences",
        "validate_selection_policy", "_digest", "_explicit_pool_bound_roles",
        "_filtered", "_reason", "_partition", "_with_preferences",
        "_selection_result", "apply_user_selection_policy", "_str_set",
        "_pool_lists", "_pool_weight_blocked", "evaluate_model_selection_block",
    ),
}
BRAND_TERMS = ("codex", "claude", "gemini", "qwen", "minimax", "deepseek",
               "openai", "gpt")


def _module_name(key: str) -> str:
    return SUBMODULES[key][:-3].replace("/", ".")


def _functions_over_limit(path: Path, limit: int = 100) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines = node.end_lineno - node.lineno + 1
            if lines > limit:
                offenders.append(f"{path}:{node.name}={lines}")
    return offenders


class DecompositionFileLayoutTests(unittest.TestCase):
    def test_file_size_caps(self):
        lines = len(Path(FACADE).read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(lines, 220, f"{FACADE} has {lines} lines")
        for key, rel in SUBMODULES.items():
            count = len((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(count, 380, f"{rel} ({key}) has {count} lines")

    def test_function_size_caps_in_policy_files(self):
        paths = [REPO_ROOT / FACADE] + [REPO_ROOT / rel for rel in SUBMODULES.values()]
        offenders = []
        for path in paths:
            offenders.extend(_functions_over_limit(path))
        self.assertEqual(offenders, [])

    def test_test_module_functions_within_cap(self):
        offenders = _functions_over_limit(Path(__file__))
        self.assertEqual(offenders, [])


class SymbolParityTests(unittest.TestCase):
    def test_every_baseline_symbol_is_reexported_and_identical(self):
        import synodx.user_selection_policy as facade
        total = 0
        for key, symbols in MODULE_SPECS.items():
            module = __import__(_module_name(key), fromlist=["*"])
            for symbol in symbols:
                total += 1
                with self.subTest(module=key, symbol=symbol):
                    self.assertTrue(hasattr(facade, symbol), symbol)
                    self.assertTrue(hasattr(module, symbol), symbol)
                    self.assertIs(getattr(facade, symbol), getattr(module, symbol))
        self.assertEqual(total, 84)

    def test_error_and_advisory_identities(self):
        import synodx.user_selection_policy as facade
        from synodx.policy import selection_audit_and_roles, selection_policy_primitives
        self.assertIs(facade.SelectionPolicyError,
                      selection_policy_primitives.SelectionPolicyError)
        self.assertIs(facade.ADVISORY_ROLE_RE,
                      selection_policy_primitives.ADVISORY_ROLE_RE)
        self.assertIs(facade._ADVISORY_ROLE_RE, facade.ADVISORY_ROLE_RE)
        self.assertIs(selection_audit_and_roles._ADVISORY_ROLE_RE,
                      selection_policy_primitives.ADVISORY_ROLE_RE)


class BoundaryAndImportTests(unittest.TestCase):
    def test_zero_brand_terms_in_policy_files(self):
        paths = [REPO_ROOT / FACADE] + [REPO_ROOT / rel for rel in SUBMODULES.values()]
        for path in paths:
            lower = path.read_text(encoding="utf-8").lower()
            for term in BRAND_TERMS:
                with self.subTest(path=str(path), term=term):
                    self.assertNotIn(term, lower)

    def test_no_back_reference_to_facade_in_submodules(self):
        for key, rel in SUBMODULES.items():
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    with self.subTest(module=key, node=ast.dump(node)):
                        self.assertNotEqual(
                            (node.module or "").split(".")[-1],
                            "user_selection_policy")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        with self.subTest(module=key, alias=alias.name):
                            self.assertNotEqual(
                                alias.name.split(".")[-1], "user_selection_policy")
                elif isinstance(node, ast.Name):
                    self.assertNotEqual(node.id, "user_selection_policy")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn("user_selection_policy", node.value)

    def test_submodule_imports_respect_l2_layer(self):
        allowed_prefixes = (
            "synodx.policy.", "__future__",
        )
        allowed_relative = {
            "capability_evidence_tiers", "cost_quota_policy",
            "model_family_generation", "model_selection_config_helper",
            "pool_gate_policy",
        }
        stdlib = set(sys.stdlib_module_names)
        for key, rel in SUBMODULES.items():
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    with self.subTest(module=key, target=mod):
                        if node.level == 2:
                            self.assertIn(mod, allowed_relative)
                        elif node.level == 1:
                            self.assertTrue(mod.startswith("selection_"))
                        else:
                            root = mod.split(".")[0]
                            self.assertTrue(
                                root in stdlib or mod.startswith(allowed_prefixes),
                                f"unexpected import {mod}")

    def _run_fresh(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60)

    def test_fresh_subprocess_imports_both_orders(self):
        facade_script = (
            "import synodx.user_selection_policy as f; "
            "from synodx.policy.selection_policy_primitives import SelectionPolicyError; "
            "assert f.SelectionPolicyError is SelectionPolicyError; "
            "assert f.apply_user_selection_policy is not None; print('ok')"
        )
        result = self._run_fresh(facade_script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")
        for key in MODULE_SPECS:
            script = (
                f"import {_module_name(key)} as m; "
                "import synodx.user_selection_policy as f; "
                "from synodx.policy.selection_policy_primitives import SelectionPolicyError; "
                "assert f.SelectionPolicyError is SelectionPolicyError; "
                "assert m is not None; print('ok')"
            )
            result = self._run_fresh(script)
            with self.subTest(module=key):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "ok")


class BehavioralParityTests(unittest.TestCase):
    def setUp(self):
        from synodx import user_selection_policy as usp
        self.usp = usp

    def test_validate_selection_policy_behavior(self):
        usp = self.usp
        defaults = usp.validate_selection_policy(None)
        self.assertEqual(defaults["cost_balance_mode"], "weighted_then_cost")
        self.assertEqual(defaults["ranking_preference"], "capability_first")
        self.assertEqual(defaults["cascade_routing_policy"],
                         usp.default_cascade_routing_policy())
        unknown = {"schema": "wrong/1"}
        with self.assertRaises(usp.SelectionPolicyError) as caught:
            usp.validate_selection_policy(unknown)
        self.assertEqual(caught.exception.code, "invalid_selection_policy")
        with self.assertRaises(usp.SelectionPolicyError) as caught:
            usp.validate_selection_policy({"not_a_field": 1})
        self.assertEqual(caught.exception.code, "unknown_selection_policy_field")
        norm = usp.validate_selection_policy({
            "include_models": ["m1", " m2 "],
            "cost_tolerance_ratio": 0.25,
            "pool_allowed_roles": {"pool-a": ["EXEC", "REVIEW-1"]},
        })
        self.assertEqual(norm["include_models"], frozenset({"m1", "m2"}))
        self.assertEqual(norm["cost_tolerance_ratio"], 0.25)
        self.assertEqual(len(usp._digest(norm)), 64)

    def test_normalize_cascade_routing_policy_behavior(self):
        usp = self.usp
        default = usp.normalize_cascade_routing_policy(None)
        self.assertEqual(default, usp.default_cascade_routing_policy())
        custom = usp.normalize_cascade_routing_policy({
            "free_first_try_traits": ["test_scaffold"],
            "trait_min_exec_ranks": {"domain_module": 3},
            "max_free_trials_per_dispatch": 0,
        })
        self.assertEqual(custom["free_first_try_traits"], ["test_scaffold"])
        self.assertEqual(custom["trait_min_exec_ranks"]["domain_module"], 3)
        self.assertEqual(custom["trait_min_exec_ranks"]["core_architecture"], 3)
        self.assertEqual(custom["max_free_trials_per_dispatch"], 0)
        for bad, code in (
            ({"unknown": 1}, "cascade_routing_policy_unknown_field"),
            ({"free_first_try_traits": ["core_architecture"]},
             "cascade_routing_policy_invalid"),
            ({"handoff_max_chars": 10}, "cascade_routing_policy_invalid"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(usp.SelectionPolicyError) as caught:
                    usp.normalize_cascade_routing_policy(bad)
                self.assertEqual(caught.exception.code, code)
        plan = usp.resolve_cascade_floor_plan(
            task_trait="domain_module", cost_balance_mode="free_first_weighted",
            auto_escalate=True, explicit_complexity=None,
            prompt_declared_complexity=None, explicit_exec_roles=None)
        self.assertTrue(plan["free_trial_eligible"])
        self.assertEqual(plan["free_trial_reason"], "free_first_try_trait")

    def test_update_pool_deficits_behavior(self):
        usp = self.usp
        store, deltas = usp.update_pool_deficits(
            None, ["pool-a", "pool-b"], "pool-a", {"pool-a": 1.0, "pool-b": 3.0},
            now_ts=1000)
        self.assertAlmostEqual(deltas["pool-a"], 0.25 - 1.0)
        self.assertAlmostEqual(deltas["pool-b"], 0.75)
        self.assertAlmostEqual(store["pool-a"]["deficit"], -0.75)
        self.assertAlmostEqual(store["pool-b"]["deficit"], 0.75)
        self.assertEqual(store["pool-a"]["updated_at"], 1000)
        decayed = usp.decay_pool_deficits(store, now_ts=1000 + 86400)
        self.assertAlmostEqual(decayed["pool-a"], -0.375)
        with self.assertRaises(usp.SelectionPolicyError) as caught:
            usp.update_pool_deficits(
                None, ["pool-a"], "pool-b", None, now_ts=0)
        self.assertEqual(caught.exception.code, "deficit_selected_pool_not_eligible")
        with self.assertRaises(usp.SelectionPolicyError) as caught:
            usp.decay_pool_deficits({"pool-a": float("nan")}, now_ts=0)
        self.assertEqual(caught.exception.code, "deficit_policy_invalid")

    def test_resolve_audit_capability_requirement_behavior(self):
        usp = self.usp
        base = usp.resolve_audit_capability_requirement("REVIEW-1")
        self.assertEqual(base["effective_context_mode"], "inline")
        self.assertFalse(base["is_advisory"])
        audit = usp.resolve_audit_capability_requirement(
            "ADVISORY-1", audit_purpose="plan_review",
            cli_require_readonly_repo=True, is_wave_or_batch=True,
            audit_policy={"advisory_seat_tool_access": "any"})
        self.assertTrue(audit["is_advisory"])
        self.assertEqual(audit["required_tool_access"], "any")
        self.assertEqual(audit["effective_source"], "advisory_cli_ro_decoupled")
        sri = usp.resolve_audit_capability_requirement(
            "REVIEW-1", cli_require_sri=True)
        self.assertEqual(sri["required_tool_access"], "readonly_repo")
        self.assertTrue(sri["require_sensitive_read_isolation"])
        self.assertEqual(sri["effective_source"], "cli_sri")
        with self.assertRaises(usp.SelectionPolicyError) as caught:
            usp.resolve_audit_capability_requirement(
                "REVIEW-1", audit_purpose="bogus")
        self.assertEqual(caught.exception.code, "audit_purpose_invalid")

    def test_apply_user_selection_policy_behavior(self):
        usp = self.usp
        profiles = [
            {"profile_id": "p1", "model_id": "m1", "backend_pool_id": "pool-a",
             "origin_family": "fam-a", "model_source": "official", "tier": "tier_e2"},
            {"profile_id": "p2", "model_id": "m2", "backend_pool_id": "pool-b",
             "origin_family": "fam-b", "model_source": "official", "tier": "tier_e3"},
        ]
        result = usp.apply_user_selection_policy(
            profiles, {"exclude_models": ["m2"], "ranking_preference": "cost_first"},
            audit_roles=())
        self.assertEqual([row["profile_id"] for row in result["selected_profiles"]],
                         ["p1"])
        self.assertEqual(result["deselected_profiles"][0]["deselection_reason"],
                         "excluded_by_model_filter")
        self.assertFalse(result["prefer_higher_capability"])
        self.assertEqual(result["schema"], "user-model-selection-result/1")
        again = usp.apply_user_selection_policy(
            profiles, {"exclude_models": ["m2"], "ranking_preference": "cost_first"},
            audit_roles=())
        self.assertEqual(result["selection_policy_digest"],
                         again["selection_policy_digest"])
        blocked = usp.evaluate_model_selection_block(
            "pool-a", "m1", {"pool_usage_weights": {"pool-a": 0.0}})
        self.assertEqual(blocked, "excluded_by_zero_pool_weight")


if __name__ == "__main__":
    unittest.main()
