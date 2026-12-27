"""Model allowlists, preferences, role bindings, and layered config preview."""

import sys
import tempfile
import types
import unittest
from pathlib import Path

_POLICY_TESTS = types.ModuleType("tests.test_user_selection_policy")
_POLICY_TESTS.__package__ = "tests"
sys.modules.setdefault("tests.test_user_selection_policy", _POLICY_TESTS)
_TESTS_PKG = sys.modules.get("tests")
if _TESTS_PKG is not None:
    setattr(_TESTS_PKG, "test_user_selection_policy",
            sys.modules["tests.test_user_selection_policy"])
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch, load_effective_config, preview_config_patch
from synodx.policy.config.model_selection_config_helper import MODEL_CONTROL_DEFAULTS, MODEL_DICT_FIELDS, MODEL_LIST_FIELDS, annotate_model_preferences, build_selection_policy_from_effective_config, normalize_pool_model_lists, normalize_pool_preferred_models, normalize_role_model_bindings, normalize_string_list, validate_model_control_config
from synodx.policy.routing.user_selection_policy import ALL_TIERS, SelectionPolicyError, apply_user_selection_policy, validate_selection_policy

def _exec(profile, model, pool, family="family-a", tier="tier_e1"):
    return {
        "profile_id": profile, "runtime_id": "runtime-a", "model_id": model,
        "permission_set_id": "verified_isolated_worktree_write", "origin_family": family,
        "backend_pool_id": pool, "tier": tier, "evidence_tier": "verified_isolated_write",
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 100, "credit_multiplier": 0.2,
    }

def _live(profile, model, pool="pool-alpha", family="family-a", tier="tier_e1"):
    row = _exec(profile, model, pool, family, tier)
    row["expires_at"] = 5000
    return row

class ModelSelectionConfigTests(unittest.TestCase):
    def test_list_and_mapping_normalization(self):
        self.assertEqual(MODEL_LIST_FIELDS, (
            "include_models", "exclude_models", "exclude_model_prefixes",
            "include_families", "exclude_families"))
        self.assertEqual(MODEL_DICT_FIELDS, (
            "model_tier_overrides", "pool_include_models", "pool_exclude_models",
            "pool_preferred_models", "role_model_bindings"))
        for field in MODEL_LIST_FIELDS:
            self.assertEqual(MODEL_CONTROL_DEFAULTS[field], [])
        for field in MODEL_DICT_FIELDS:
            self.assertEqual(MODEL_CONTROL_DEFAULTS[field], {})
        self.assertEqual(normalize_string_list([" m2 ", "m1", "m2"], "include_models"), ["m2", "m1"])
        self.assertEqual(normalize_string_list(("m1",), "exclude_models"), ["m1"])
        preferred = normalize_pool_preferred_models({" pool-a ": [" m1 ", "m1", "m2"]})
        self.assertEqual(preferred, {"pool-a": ["m1", "m2"]})
        bindings = normalize_role_model_bindings({" EXEC-E1 ": " model-keep "})
        self.assertEqual(bindings, {"EXEC-E1": "model-keep"})
        tiers = validate_model_control_config(
            {"model_tier_overrides": {" model-keep ": "tier_e1"}, "include_models": ["m1", "m1"]},
            ALL_TIERS)
        self.assertEqual(tiers["model_tier_overrides"], {"model-keep": "tier_e1"})
        self.assertEqual(tiers["include_models"], ["m1"])
        self.assertEqual(tiers["pool_preferred_models"], {})
    def test_invalid_model_controls_are_rejected(self):
        cases = (
            (lambda: normalize_string_list("model-a", "include_models"), "include_models_invalid"),
            (lambda: normalize_string_list(b"model-a", "exclude_models"), "exclude_models_invalid"),
            (lambda: normalize_string_list(["", "m1"], "exclude_model_prefixes"),
             "exclude_model_prefixes_invalid"),
            (lambda: normalize_string_list(["unknown"], "include_families"), "include_families_invalid"),
            (lambda: normalize_string_list([1], "exclude_families"), "exclude_families_invalid"),
            (lambda: normalize_pool_preferred_models(["pool"]), "pool_preferred_models_invalid"),
            (lambda: normalize_pool_preferred_models({"": ["m1"]}), "pool_preferred_models_invalid"),
            (lambda: normalize_pool_preferred_models({"pool": "m1"}), "pool_preferred_models_invalid"),
            (lambda: normalize_pool_preferred_models({"unknown": ["m1"]}), "pool_preferred_models_invalid"),
            (lambda: normalize_pool_preferred_models({"pool": ["unknown"]}), "pool_preferred_models_invalid"),
            (lambda: normalize_role_model_bindings(["role"]), "role_model_bindings_invalid"),
            (lambda: normalize_role_model_bindings({"": "m1"}), "role_model_bindings_invalid"),
            (lambda: normalize_role_model_bindings({"role": ""}), "role_model_bindings_invalid"),
            (lambda: normalize_role_model_bindings({"role": "unknown"}), "role_model_bindings_invalid"),
            (lambda: validate_model_control_config(
                {"model_tier_overrides": {"m1": "tier_nope"}}, ALL_TIERS),
             "model_tier_overrides_invalid"),
            (lambda: normalize_pool_model_lists({"pool": "m1"}, "pool_include_models"), "pool_include_models_invalid"),
            (lambda: normalize_pool_model_lists(["pool"], "pool_exclude_models"), "pool_exclude_models_invalid"),
        )
        for operation, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(ValueError) as caught:
                    operation()
                self.assertEqual(str(caught.exception), code)
        with self.assertRaises(SelectionPolicyError) as policy_error:
            validate_selection_policy({"pool_preferred_models": {"pool": "m1"}})
        self.assertEqual(policy_error.exception.code, "pool_preferred_models_invalid")
        with self.assertRaises(SelectionPolicyError) as binding_error:
            validate_selection_policy({"role_model_bindings": {"role": ""}})
        self.assertEqual(binding_error.exception.code, "role_model_bindings_invalid")
    def test_annotation_orders_same_tier_without_crossing_pools(self):
        rows = [
            {"model_id": "plain", "backend_pool_id": "pool-a", "tier": "tier_e1"},
            {"model_id": "other", "backend_pool_id": "pool-b", "tier": "tier_e1"},
            {"model_id": "second", "backend_pool_id": "pool-a", "tier": "tier_e1"},
            {"model_id": "first", "backend_pool_id": "pool-a", "tier": "tier_e1"},
            {"model_id": "weak", "backend_pool_id": "pool-a", "tier": "tier_s2"},
            {"model_id": "strong", "backend_pool_id": "pool-a", "tier": "tier_s1"},
        ]
        before = [dict(row) for row in rows]
        ordered = annotate_model_preferences(
            rows, {"pool-a": ["first", "second", "weak"]},
            {"EXEC-E2": "first", "REVIEW-SPEC": "first", "EXEC-E1": "plain"})
        self.assertEqual([row["model_id"] for row in ordered],
                         ["first", "other", "second", "plain", "weak", "strong"])
        self.assertEqual(ordered[0]["preferred_rank"], 0)
        self.assertEqual(ordered[0]["bound_roles"], ["EXEC-E2", "REVIEW-SPEC"])
        self.assertEqual(ordered[2]["preferred_rank"], 1)
        self.assertEqual(ordered[3]["bound_roles"], ["EXEC-E1"])
        self.assertIsNone(ordered[3]["preferred_rank"])
        self.assertEqual(ordered[4]["preferred_rank"], 2)
        self.assertEqual(rows, before)
    def test_apply_keeps_legacy_profiles_until_preferences_exist(self):
        kept = _exec("keep", "model-keep", "pool-alpha")
        dropped = _exec("drop", "model-drop", "pool-alpha", family="family-b")
        legacy = apply_user_selection_policy([kept, dropped], {"exclude_models": ["model-drop"]})
        self.assertEqual(legacy["selected_profiles"], [kept])
        self.assertNotIn("preferred_rank", legacy["selected_profiles"][0])
        self.assertEqual(legacy["deselected_profiles"][0]["deselection_reason"],
                         "excluded_by_model_filter")
        self.assertEqual(legacy["pool_preferred_models"], {})
        self.assertEqual(legacy["role_model_bindings"], {})
        ranked = apply_user_selection_policy(
            [kept, dropped], {"pool_preferred_models": {"pool-alpha": ["model-drop"]},
                              "role_model_bindings": {"EXEC-E1": "model-drop"}})
        self.assertEqual([row["model_id"] for row in ranked["selected_profiles"]],
                         ["model-drop", "model-keep"])
        self.assertEqual(ranked["selected_profiles"][0]["preferred_rank"], 0)
        self.assertEqual(ranked["selected_profiles"][0]["bound_roles"], ["EXEC-E1"])
        self.assertEqual(kept, _exec("keep", "model-keep", "pool-alpha"))
    def test_preferences_do_not_bypass_gates_or_audit_floor(self):
        profile = _exec("paused", "model-keep", "pool-paused")
        denied = apply_user_selection_policy([profile], {
            "pool_gates": {"pool-paused": {"enabled": False}},
            "pool_preferred_models": {"pool-paused": ["model-keep"]},
            "role_model_bindings": {"EXEC-E1": "model-keep"},
        })
        self.assertEqual(denied["selected_profiles"], [])
        self.assertEqual(denied["deselected_profiles"][0]["deselection_reason"],
                         "disabled_by_pool_gate")
        with self.assertRaises(SelectionPolicyError) as caught:
            validate_selection_policy({
                "audit_role_min_tiers": {"SUP": "tier_s2"},
                "pool_preferred_models": {"pool-alpha": ["model-keep"]},
            })
        self.assertEqual(caught.exception.code, "auditor_capability_floor_violation")
    def test_bindings_and_preferences_govern_allocation(self):
        pair = [_live("a-later", "model-a"), _live("b-earlier", "model-b")]
        kwargs = {"exec_roles": ("EXEC-E1",), "audit_roles": (), "now_ts": 0}
        plain = allocate_diverse_topology(pair, **kwargs)
        self.assertEqual(plain["exec_assignments"]["EXEC-E1"]["model_id"], "model-a")
        forced = allocate_diverse_topology(
            pair, role_model_bindings={"EXEC-E1": "model-b"}, **kwargs)
        self.assertEqual(forced["exec_assignments"]["EXEC-E1"]["model_id"], "model-b")
        policy = {"pool_preferred_models": {"pool-alpha": ["model-b", "model-a"]}}
        ranked = apply_user_selection_policy(pair, policy)["selected_profiles"]
        picked = allocate_diverse_topology(ranked, **kwargs)
        self.assertEqual(picked["exec_assignments"]["EXEC-E1"]["model_id"], "model-b")
    def test_role_binding_never_bypasses_security_gates(self):
        pair = [_live("a-later", "model-a"), _live("b-earlier", "model-b")]
        excluded = apply_user_selection_policy(
            pair, {"exclude_models": ["model-b"]})["selected_profiles"]
        gated = {"pool_gates": {"pool-alpha": False}}
        audit = _live("audit-low", "model-b", "pool-beta", "family-audit", "tier_s2")
        audit.update(permission_set_id="readonly_zero_shell_zero_write",
                     evidence_tier="verified_readonly_invocation")
        cases = (
            (excluded, ("EXEC-E1",), (), {"role_model_bindings": {"EXEC-E1": "model-b"}}),
            (pair, ("EXEC-E1",), (), {"pool_gate_policy": gated,
                                      "role_model_bindings": {"EXEC-E1": "model-b"}}),
            ([audit], (), ("SUP",), {"audit_role_min_rank": {"SUP": 3},
                                     "role_model_bindings": {"SUP": "model-b"}}),
        )
        for candidates, exec_roles, audit_roles, extra in cases:
            with self.subTest(audit_roles=audit_roles, fields=sorted(extra)):
                with self.assertRaises(AllocationHoldError) as caught:
                    allocate_diverse_topology(
                        candidates, exec_roles=exec_roles, audit_roles=audit_roles,
                        now_ts=0, **extra)
                self.assertEqual(caught.exception.code, "role_model_binding_unsatisfied")
    def test_pool_allowlist_and_denylist_filter_per_pool(self):
        self.assertEqual(normalize_pool_model_lists({" pool-a ": [" m1 ", "m1", "m2"]}, "pool_include_models"), {"pool-a": ["m1", "m2"]})
        config = validate_model_control_config({"pool_include_models": {"pool-a": ["model-keep"]}, "pool_exclude_models": {"pool-a": ["model-drop"]}}, ALL_TIERS)
        self.assertEqual((config["pool_include_models"], config["pool_exclude_models"]), ({"pool-a": ["model-keep"]}, {"pool-a": ["model-drop"]}))
        empty = validate_selection_policy(None)
        self.assertEqual((empty["pool_include_models"], empty["pool_exclude_models"]), ({}, {}))
        rows = [_exec("keep", "model-keep", "pool-alpha"), _exec("other", "model-other", "pool-alpha"), _exec("foreign", "model-other", "pool-beta"), _exec("denied", "model-drop", "pool-alpha")]
        result = apply_user_selection_policy(rows, {"pool_include_models": {"pool-alpha": ["model-keep", "model-drop"]}, "pool_exclude_models": {"pool-alpha": ["model-drop"]}, "pool_preferred_models": {"pool-alpha": ["model-other"]}})
        self.assertEqual([row["profile_id"] for row in result["selected_profiles"]], ["keep", "foreign"])
        reasons = {row["profile_id"]: row["deselection_reason"] for row in result["deselected_profiles"]}
        self.assertEqual((reasons["other"], reasons["denied"]), ("excluded_by_pool_model_allowlist", "excluded_by_pool_model_denylist"))
        blocked = apply_user_selection_policy([_exec("glob", "model-keep", "pool-alpha")], {"exclude_models": ["model-keep"], "pool_include_models": {"pool-alpha": ["model-keep"]}})
        self.assertEqual(blocked["deselected_profiles"][0]["deselection_reason"], "excluded_by_model_filter")
        self.assertEqual(result["pool_exclude_models"]["pool-alpha"], ["model-drop"])
        with self.assertRaises(SelectionPolicyError) as caught:
            validate_selection_policy({"pool_include_models": []})
        self.assertEqual(caught.exception.code, "pool_include_models_invalid")

class LayeredModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sample-repo"
        self.root.mkdir()
        self.global_path = Path(self._tmp.name) / "home" / ".synodx" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"
    def tearDown(self):
        self._tmp.cleanup()
    def _load(self):
        return load_effective_config(
            self.root, global_config_path=self.global_path, project_config_path=self.project_path)
    def _preview(self, patch, **kwargs):
        return preview_config_patch(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)
    def test_effective_defaults_and_policy_extract(self):
        view = self._load()
        effective = view["effective"]
        for field in MODEL_LIST_FIELDS:
            self.assertEqual(effective[field], [])
        for field in MODEL_DICT_FIELDS:
            self.assertEqual(effective[field], {})
        policy = view["selection_policy"]
        built = build_selection_policy_from_effective_config(effective)
        for field in (*MODEL_LIST_FIELDS, *MODEL_DICT_FIELDS):
            self.assertEqual(policy[field], built[field])
        self.assertEqual(policy["schema"], "user-model-selection-policy/1")
        self.assertNotIn("project_id", built)
    def test_preview_rejects_invalid_controls_without_writing(self):
        cases = (
            ({"include_models": "model-a"}, "include_models_invalid"),
            ({"pool_preferred_models": {"pool-alpha": "model-keep"}}, "pool_preferred_models_invalid"),
            ({"role_model_bindings": {"EXEC-E1": ""}}, "role_model_bindings_invalid"),
            ({"audit_role_min_tiers": {"SUP": "tier_s2"}}, "auditor_capability_floor_violation"),
        )
        for patch, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(LayeredConfigError) as caught:
                    self._preview(patch)
                self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.project_path.exists())
    def test_cas_preview_filters_prefers_and_records_bindings(self):
        base = self._load()["project_sha256"]
        patch = {
            "include_models": [" model-keep ", "model-keep", "model-other"],
            "exclude_models": ["model-drop"], "exclude_families": ["family-hidden"],
            "pool_preferred_models": {"pool-alpha": ["model-keep"]},
            "role_model_bindings": {"EXEC-E1": "model-keep"},
        }
        applied = apply_config_patch(
            self.root, patch, expected_sha256=base, global_config_path=self.global_path,
            project_config_path=self.project_path)
        effective = applied["effective_config"]["effective"]
        self.assertEqual(effective["include_models"], ["model-keep", "model-other"])
        self.assertEqual(effective["exclude_models"], ["model-drop"])
        policy = applied["effective_config"]["selection_policy"]
        self.assertEqual(policy["pool_preferred_models"], {"pool-alpha": ["model-keep"]})
        self.assertEqual(policy["role_model_bindings"], {"EXEC-E1": "model-keep"})
        kept = _exec("z-keep", "model-keep", "pool-alpha")
        dropped = _exec("a-drop", "model-drop", "pool-alpha", family="family-b")
        hidden = _exec("h-hide", "model-other", "pool-beta", family="family-hidden")
        preview = self._preview(
            {"ranking_preference": "capability_first"}, candidates=[dropped, hidden, kept],
            exec_roles=("EXEC-E1",), audit_roles=())
        self.assertEqual(preview["next_selection_policy"]["exclude_models"], ["model-drop"])
        assignment = preview["allocation_preview"]["allocation"]["exec_assignments"]["EXEC-E1"]
        self.assertTrue(preview["allocation_preview"]["ok"])
        self.assertEqual(assignment["model_id"], "model-keep")
        self.assertEqual(assignment["preferred_rank"], 0)
        self.assertEqual(assignment["bound_roles"], ["EXEC-E1"])
        held = self._preview({"pool_gates": {"pool-alpha": False}}, candidates=[kept],
                             exec_roles=("EXEC-E1",), audit_roles=())
        self.assertFalse(held["allocation_preview"]["ok"])
        self.assertIsNone(held["allocation_preview"]["allocation"])
    def test_preview_applies_role_model_bindings(self):
        pair = [_live("a-later", "model-a"), _live("b-earlier", "model-b")]
        preview = self._preview({"role_model_bindings": {"EXEC-E1": "model-b"}},
                                candidates=pair, exec_roles=("EXEC-E1",), audit_roles=())
        seat = preview["allocation_preview"]["allocation"]["exec_assignments"]["EXEC-E1"]
        self.assertTrue(preview["allocation_preview"]["ok"])
        self.assertEqual(seat["model_id"], "model-b")

if __name__ == "__main__":
    unittest.main()
