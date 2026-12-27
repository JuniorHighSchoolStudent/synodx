"""WP-S2-1: unified pool model controls, default 2R+1S quorum, P1 policy and deficits."""

import json
import tempfile
import unittest
from pathlib import Path

from synodx.policy.config.layered_config_manager import DEFAULT_QUORUM_MIN_REVIEWERS, DEFAULT_QUORUM_MIN_SUPERVISORS, GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, LayeredConfigError, apply_config_patch, load_effective_config, preview_config_patch, resolve_advisory_and_shortage_policy
from synodx.policy.config.model_selection_config_helper import binding_explicitly_targets_pool, filter_role_bound_options, normalize_pool_model_controls, pool_control_forbids_model, resolve_effective_pool_model_controls
from synodx.orchestration.projects.project_external_onboarder import onboard_external_project
from synodx.policy.routing.user_selection_policy import SelectionPolicyError, _digest, apply_user_selection_policy, decay_pool_deficits, evaluate_model_selection_block, normalize_family_tokens, update_pool_deficits, validate_selection_policy


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _profile(profile_id: str, model_id: str, pool: str) -> dict:
    return {
        "profile_id": profile_id, "runtime_id": "runtime-a", "model_id": model_id,
        "permission_set_id": "verified_isolated_worktree_write",
        "origin_family": "family-a", "backend_pool_id": pool,
        "tier": "tier_e1", "evidence_tier": "verified_isolated_write",
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 5000, "credit_multiplier": 0.2,
    }


class _ConfigFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self.global_path = Path(self._tmp.name) / "home" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def write_global(self, payload: dict) -> None:
        _write(self.global_path, {"schema": GLOBAL_USER_CONFIG_SCHEMA, **payload})

    def write_project(self, payload: dict) -> None:
        _write(self.project_path, {"schema": PROJECT_COOP_CONFIG_SCHEMA, **payload})

    def load(self) -> dict:
        return load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=self.project_path)

    def preview(self, patch: dict, **kwargs) -> dict:
        return preview_config_patch(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def apply(self, patch: dict, **kwargs) -> dict:
        kwargs.setdefault("require_cas", False)
        return apply_config_patch(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)


class DefaultQuorumTests(_ConfigFixture):
    def test_default_quorum_is_configurable_2r1s(self):
        eff = self.load()["effective"]
        self.assertEqual((eff["quorum_min_reviewers"], eff["quorum_min_supervisors"]), (2, 1))
        self.assertEqual((DEFAULT_QUORUM_MIN_REVIEWERS, DEFAULT_QUORUM_MIN_SUPERVISORS), (2, 1))
        advisory = resolve_advisory_and_shortage_policy({})
        self.assertEqual(advisory["quorum_shortage_min_reviewers"], 1)
        self.assertEqual(advisory["quorum_shortage_min_supervisors"], 1)
        for reviewers, supervisors in ((3, 2), (4, 2)):
            with self.subTest(reviewers=reviewers, supervisors=supervisors):
                applied = self.apply({"quorum_min_reviewers": reviewers,
                                      "quorum_min_supervisors": supervisors})
                eff = applied["effective_config"]["effective"]
                self.assertEqual((eff["quorum_min_reviewers"],
                                  eff["quorum_min_supervisors"]), (reviewers, supervisors))

    def test_quorum_below_lower_bounds_fails_closed(self):
        for patch in ({"quorum_min_reviewers": 1}, {"quorum_min_supervisors": 0}):
            with self.subTest(patch=patch):
                with self.assertRaises(LayeredConfigError) as caught:
                    self.preview(patch)
                self.assertEqual(caught.exception.code, "quorum_invalid")

    def test_shortage_strategies_default_and_explicit(self):
        self.assertEqual(self.load()["effective"]["audit_quorum_shortage_strategy"],
                         "strict_hold")
        for strategy in ("advisory_plus_1r1s", "advisory_plus_2r1s_degraded"):
            with self.subTest(strategy=strategy):
                applied = self.apply({"audit_quorum_shortage_strategy": strategy})
                self.assertEqual(
                    applied["effective_config"]["effective"]["audit_quorum_shortage_strategy"],
                    strategy)
        with self.assertRaises(LayeredConfigError) as caught:
            self.preview({"audit_quorum_shortage_strategy": "unknown_strategy"})
        self.assertEqual(caught.exception.code, "audit_quorum_shortage_strategy_invalid")

    def test_onboarder_new_project_inherits_default_quorum(self):
        repo = Path(self._tmp.name) / "external-repo"
        repo.mkdir()
        (repo / "README.md").write_text("# sample\n", encoding="utf-8")
        receipt = onboard_external_project(repo, mode="observe", state_dir=self.root / "state")
        cfg = receipt["project_config"]
        self.assertEqual((cfg["quorum_min_reviewers"], cfg["quorum_min_supervisors"]), (2, 1))


class PoolControlsNormalizationTests(unittest.TestCase):
    def test_normalize_pool_model_controls_defaults_and_dedup(self):
        result = normalize_pool_model_controls({
            " pool-a ": {"denied_models": [" m1 ", "m1"], "allowed_models": ["m2"]},
            "pool-b": {},
        })
        self.assertEqual(result, {
            "pool-a": {"denied_models": ["m1"], "allowed_models": ["m2"],
                       "default_auto_call": True},
            "pool-b": {"denied_models": [], "allowed_models": [],
                       "default_auto_call": True},
        })

    def test_normalize_pool_model_controls_invalid(self):
        cases = (
            ["pool-a"],
            {"": {"denied_models": []}},
            {"unknown": {"denied_models": []}},
            {"pool-a": ["m1"]},
            {"pool-a": {"unknown_field": True}},
            {"pool-a": {"denied_models": "m1"}},
            {"pool-a": {"allowed_models": [""]}},
            {"pool-a": {"denied_models": ["unknown"]}},
            {"pool-a": {"default_auto_call": "false"}},
        )
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    normalize_pool_model_controls(value)
                self.assertEqual(str(caught.exception), "pool_model_controls_invalid")

    def test_resolve_effective_combines_legacy_and_new_fields(self):
        config = {
            "exclude_models": ["global-ban"],
            "pool_exclude_models": {"pool-a": ["pool-ban"]},
            "pool_include_models": {"pool-a": ["m1", "m2"]},
            "pool_model_controls": {
                "pool-a": {"denied_models": ["ctrl-ban"], "allowed_models": ["m2", "m3"],
                           "default_auto_call": False},
                "pool-b": {"default_auto_call": False},
            },
        }
        result = resolve_effective_pool_model_controls(config)
        self.assertEqual(result["pool-a"], {
            "denied_models": ["global-ban", "pool-ban", "ctrl-ban"],
            "allowed_models": ["m2"], "default_auto_call": False,
            "explicit_control": True,
        })
        self.assertIs(result["pool-b"]["default_auto_call"], False)
        self.assertTrue(result["pool-b"]["explicit_control"])

    def test_resolve_effective_conflicts(self):
        overlap = {"pool_model_controls": {"pool-a": {
            "denied_models": ["m1"], "allowed_models": ["m1"]}}}
        empty_intersection = {
            "pool_include_models": {"pool-a": ["m1"]},
            "pool_model_controls": {"pool-a": {"allowed_models": ["m2"]}},
        }
        for config in (overlap, empty_intersection):
            with self.subTest(config=config):
                with self.assertRaises(ValueError) as caught:
                    resolve_effective_pool_model_controls(config)
                self.assertEqual(str(caught.exception), "pool_model_controls_conflict")


class CrossLayerMergeTests(_ConfigFixture):
    def test_monotonic_merge_across_global_and_project(self):
        self.write_global({"pool_model_controls": {"pool-a": {
            "denied_models": ["m-global"], "allowed_models": ["m1", "m2"],
            "default_auto_call": False,
        }}})
        self.write_project({"pool_model_controls": {"pool-a": {
            "denied_models": ["m-project"], "allowed_models": ["m2", "m3"],
            "default_auto_call": True,
        }}})
        row = self.load()["effective"]["pool_model_controls"]["pool-a"]
        self.assertEqual(row["denied_models"], ["m-global", "m-project"])
        self.assertEqual(row["allowed_models"], ["m2"])
        self.assertIs(row["default_auto_call"], False)
        relaxed = self.preview(
            {"pool_model_controls": {"pool-a": {"default_auto_call": True}}})
        self.assertIs(relaxed["next_effective"]["pool_model_controls"]["pool-a"]
                      ["default_auto_call"], False)

    def test_allowed_models_empty_intersection_conflicts(self):
        self.write_global({"pool_model_controls": {"pool-a": {"allowed_models": ["m1"]}}})
        with self.assertRaises(LayeredConfigError) as caught:
            self.preview({"pool_model_controls": {"pool-a": {"allowed_models": ["m2"]}}})
        self.assertEqual(caught.exception.code, "pool_model_controls_conflict")

    def test_invalid_pool_controls_fail_closed_on_all_entries(self):
        bad = {"pool_model_controls": {"pool-a": {"unknown_key": 1}}}
        self.write_project(bad)
        for operation in (self.load, lambda: self.preview(bad),
                          lambda: self.apply(bad, require_cas=False)):
            with self.subTest(operation=operation):
                with self.assertRaises(LayeredConfigError) as caught:
                    operation()
                self.assertEqual(caught.exception.code, "pool_model_controls_invalid")

    def test_conflict_with_preferred_and_pool_bound_bindings(self):
        # wp-s2-1b: only the frozen ``profile:<pool>:<model>`` identity is an
        # explicit pool binding; a legacy bare ``<pool>:<model>`` token is not
        # counted by the strict binding-conflict predicate (see truth-table
        # tests below and the layered_config_manager parser ownership).
        for extra in (
            {"pool_preferred_models": {"pool-a": ["m1"]}},
            {"role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"}},
        ):
            with self.subTest(extra=extra):
                self.write_project({"pool_model_controls": {"pool-a": {
                    "denied_models": ["m1"]}}, **extra})
                with self.assertRaises(LayeredConfigError) as caught:
                    self.load()
                self.assertEqual(caught.exception.code, "pool_model_controls_conflict")
                self.write_project({})

    def test_denied_and_allowed_overlap_conflicts(self):
        self.write_project({"pool_model_controls": {"pool-a": {
            "denied_models": ["m1"], "allowed_models": ["m1"]}}})
        with self.assertRaises(LayeredConfigError) as caught:
            self.load()
        self.assertEqual(caught.exception.code, "pool_model_controls_conflict")

    def test_pure_legacy_config_backward_compatible_with_preview_warning(self):
        self.write_project({
            "pool_exclude_models": {"pool-a": ["m1"]},
            "pool_preferred_models": {"pool-a": ["m1", "m2"]},
        })
        view = self.load()
        self.assertEqual(view["effective"]["pool_model_controls"], {})
        self.assertEqual(view["effective"]["pool_preferred_models"], {"pool-a": ["m1", "m2"]})
        preview = self.preview({"mode": "active"})
        self.assertEqual(preview["control_conflicts"], [
            {"pool": "pool-a", "model": "m1", "source": "pool_preferred_models"}])


class PoolBindingAndSelectionTests(unittest.TestCase):
    def test_binding_explicitly_targets_pool_role_map_form(self):
        bindings = {"EXEC-E1": "profile:pool-a:m1", "EXEC-E2": "model:m1",
                    "EXEC-E3": "m1", "REVIEW-1": "profile:pool-b:m2",
                    "REVIEW-BARE": "pool-b:m2"}
        self.assertTrue(binding_explicitly_targets_pool(
            "EXEC-E1", "pool-a", "m1", bindings))
        self.assertFalse(binding_explicitly_targets_pool(
            "EXEC-E1", "pool-a", "m2", bindings))
        self.assertFalse(binding_explicitly_targets_pool(
            "EXEC-E1", "pool-b", "m1", bindings))
        self.assertFalse(binding_explicitly_targets_pool(
            "REVIEW-1", "pool-a", "m1", bindings))
        self.assertTrue(binding_explicitly_targets_pool(
            "REVIEW-1", "pool-b", "m2", bindings))
        # Frozen grammar: a bare ``<pool>:<model>`` is not pool identity.
        self.assertFalse(binding_explicitly_targets_pool(
            "REVIEW-BARE", "pool-b", "m2", bindings))
        for role, pool in (("EXEC-E2", "pool-a"), ("EXEC-E3", "pool-a"),
                           ("UNKNOWN-ROLE", "pool-a"), ("", "pool-a")):
            with self.subTest(role=role, pool=pool):
                self.assertFalse(binding_explicitly_targets_pool(
                    role, pool, "m1", bindings))

    def test_frozen_direct_signature_truth_table(self):
        # plan-frozen-v1.2.md §1.3 frozen cases, direct ``(binding, pool)`` form.
        self.assertTrue(binding_explicitly_targets_pool(
            "profile:pool-a:m1", "pool-a"))
        self.assertFalse(binding_explicitly_targets_pool(
            "pool-a:m1", "pool-a"))
        self.assertFalse(binding_explicitly_targets_pool(
            "model:m1", "pool-a"))
        self.assertTrue(binding_explicitly_targets_pool(
            {"pool": "pool-a", "model": "m1"}, "pool-a"))
        self.assertTrue(binding_explicitly_targets_pool(
            None, "pool-a", explicit_pool="pool-a"))
        # Mapping aliases / nested profile and fail-closed multi-pool fields.
        self.assertTrue(binding_explicitly_targets_pool(
            {"backend_pool_id": "pool-a"}, "pool-a"))
        self.assertTrue(binding_explicitly_targets_pool(
            {"profile": "profile:pool-a:m1"}, "pool-a"))
        self.assertFalse(binding_explicitly_targets_pool(
            {"pools": ["pool-a", "pool-b"]}, "pool-a"))
        self.assertFalse(binding_explicitly_targets_pool(
            {"pool": "pool-b"}, "pool-a"))
        self.assertFalse(binding_explicitly_targets_pool(
            "profile:pool-b:m1", "pool-a"))
        # explicit_pool is an alternative proof (OR); a mismatch neither vetoes
        # an independently matching profile binding nor rescues a non-pool token.
        self.assertTrue(binding_explicitly_targets_pool(
            "profile:pool-a:m1", "pool-a", explicit_pool="pool-b"))
        self.assertFalse(binding_explicitly_targets_pool(
            "model:m1", "pool-a", explicit_pool="pool-b"))
        for empty in ("", None, "profile:", "profile:pool-a:", 123, ["pool-a"]):
            with self.subTest(binding=empty):
                self.assertFalse(binding_explicitly_targets_pool(empty, "pool-a"))

    def test_default_auto_call_false_blocks_bare_pool_model_binding(self):
        config = {"pool_model_controls": {"pool-a": {"default_auto_call": False}}}
        bindings = {"EXEC-E1": "pool-a:m1"}
        explicit = binding_explicitly_targets_pool(
            "EXEC-E1", "pool-a", "m1", bindings)
        self.assertFalse(explicit)
        self.assertEqual(
            evaluate_model_selection_block(
                "pool-a", "m1", config, explicit_binding=explicit),
            "excluded_by_pool_default_auto_call_disabled")
        rows = [_profile("pool-a:m1", "m1", "pool-a")]
        rows[0]["default_auto_call_disabled"] = True
        options = filter_role_bound_options(
            "EXEC-E1", rows, bindings, all_candidates=rows)
        self.assertEqual(options, [])
        # The frozen ``profile:`` form remains the sole string auto-gate bypass;
        # denied/allowed model controls are still enforced downstream.
        profile_bindings = {"EXEC-E1": "profile:pool-a:m1"}
        self.assertTrue(binding_explicitly_targets_pool(
            "EXEC-E1", "pool-a", "m1", profile_bindings))
        self.assertIsNone(evaluate_model_selection_block(
            "pool-a", "m1", config, explicit_binding=True))

    def test_evaluate_model_selection_block_default_auto_call_and_deny_allow(self):
        config = {"pool_model_controls": {"pool-a": {
            "denied_models": ["m-denied"], "allowed_models": ["m1", "m2"],
            "default_auto_call": False,
        }}}
        self.assertEqual(evaluate_model_selection_block("pool-a", "m3", config),
                         "excluded_by_pool_model_allowlist")
        self.assertEqual(evaluate_model_selection_block("pool-a", "m1", config),
                         "excluded_by_pool_default_auto_call_disabled")
        self.assertIsNone(evaluate_model_selection_block(
            "pool-a", "m1", config, explicit_binding=True))
        for model in ("m-denied", "m3"):
            with self.subTest(model=model):
                self.assertIsNotNone(evaluate_model_selection_block(
                    "pool-a", model, config, explicit_binding=True))
        self.assertIsNone(evaluate_model_selection_block("pool-b", "m1", config))

    def test_selection_policy_consumes_pool_controls_and_keeps_digest_stable(self):
        base = validate_selection_policy(None)
        self.assertEqual(_digest(base), _digest(validate_selection_policy({
            "pool_model_controls": {},
            "cost_tolerance_ratio": 0.05, "cost_tolerance_abs": 0.0,
            "advisory_paid_cost_cap_ratio": 0.20,
            "deficit_decay_half_life_sec": 86400.0, "deficit_clamp_max": 2.0,
        })))
        policy = {"pool_model_controls": {"pool-a": {
            "denied_models": [], "allowed_models": [], "default_auto_call": False,
        }}, "role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"}}
        rows = [_profile("p1", "m1", "pool-a"), _profile("p2", "m2", "pool-a")]
        result = apply_user_selection_policy(rows, policy)
        self.assertEqual([row["profile_id"] for row in result["selected_profiles"]], ["p1"])
        selected = result["selected_profiles"][0]
        self.assertEqual(selected["explicit_pool_bound_roles"], ["EXEC-E1"])
        self.assertIs(selected["default_auto_call_disabled"], True)
        self.assertEqual(result["deselected_profiles"][0]["deselection_reason"],
                         "excluded_by_pool_default_auto_call_disabled")
        self.assertEqual(result["pool_model_controls"], policy["pool_model_controls"])

    def test_conflicting_pool_model_controls_fail_closed_in_policy(self):
        cases = (
            {"pool_model_controls": {"pool-a": {
                "allowed_models": ["m1", "m2"], "denied_models": ["m1"]}}},
            {"exclude_models": ["m1"],
             "pool_model_controls": {"pool-a": {"allowed_models": ["m1"]}}},
            {"pool_exclude_models": {"pool-a": ["m1"]},
             "pool_model_controls": {"pool-a": {"allowed_models": ["m1"]}}},
            {"pool_include_models": {"pool-a": ["m1"]},
             "pool_model_controls": {"pool-a": {"allowed_models": ["m2"]}}},
        )
        for policy in cases:
            with self.subTest(policy=policy):
                for invoke in (validate_selection_policy,
                               lambda p: apply_user_selection_policy([], p)):
                    with self.assertRaises(SelectionPolicyError) as caught:
                        invoke(policy)
                    self.assertEqual(caught.exception.code, "pool_model_controls_conflict")

    def test_evaluate_model_selection_block_rejects_falsy_controls(self):
        for bad in ([], "", False, 0):
            with self.subTest(bad=bad):
                with self.assertRaises(SelectionPolicyError) as caught:
                    evaluate_model_selection_block(
                        "pool-a", "m1", {"pool_model_controls": bad})
                self.assertEqual(caught.exception.code, "pool_model_controls_invalid")
        self.assertIsNone(evaluate_model_selection_block(
            "pool-a", "m1", {"pool_model_controls": None}))


class DefaultAutoCallBindingIsolationTests(_ConfigFixture):
    def test_disabled_pool_binding_cannot_be_borrowed_by_other_roles(self):
        patch = {
            "pool_model_controls": {"pool-a": {"default_auto_call": False}},
            "role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"},
        }
        rows = [_profile("pool-a:m1", "m1", "pool-a"),
                _profile("pool-b:m2", "m2", "pool-b")]
        for binding in (None, "model:m1", "m1"):
            with self.subTest(binding=binding):
                policy = dict(patch)
                if binding is not None:
                    policy["role_model_bindings"] = {
                        **patch["role_model_bindings"], "EXEC-E2": binding}
                selected = apply_user_selection_policy(rows, policy)["selected_profiles"]
                row = next(item for item in selected if item["model_id"] == "m1")
                self.assertIs(row.get("default_auto_call_disabled"), True)
                self.assertEqual(row.get("explicit_pool_bound_roles"), ["EXEC-E1"])
                bindings = policy["role_model_bindings"]
                for seat in ("EXEC-E2", "REVIEW-SPEC", "REVIEW-QUALITY", "SUP"):
                    opts = filter_role_bound_options(
                        seat, selected, bindings, all_candidates=selected)
                    self.assertNotIn("pool-a:m1", [item["profile_id"] for item in opts])
                preview = self.preview(policy, candidates=rows,
                                       exec_roles=("EXEC-E1", "EXEC-E2"), audit_roles=())
                allocation = preview["allocation_preview"]
                if allocation["ok"]:
                    assigned = allocation["allocation"]["exec_assignments"]["EXEC-E2"]
                    self.assertNotEqual((assigned["backend_pool_id"], assigned["model_id"]),
                                        ("pool-a", "m1"))
                else:
                    self.assertIsNotNone(allocation["hold_reason"])

    def test_global_exclude_models_rejects_unlisted_pool_and_preview_conflict(self):
        cfg = {"exclude_models": ["m1"]}
        self.assertTrue(pool_control_forbids_model(cfg, "pool-a", "m1"))
        self.assertFalse(pool_control_forbids_model(cfg, "pool-a", "m2"))
        preview = self.preview({"exclude_models": ["m1"],
                                "pool_preferred_models": {"pool-a": ["m1"]}})
        self.assertEqual(preview["control_conflicts"], [
            {"pool": "pool-a", "model": "m1", "source": "pool_preferred_models"}])


class FamilyAndDeficitPolicyTests(unittest.TestCase):
    def test_normalize_family_tokens(self):
        self.assertEqual(normalize_family_tokens(None), [])
        self.assertEqual(normalize_family_tokens(" b, a ,b, c "), ["a", "b", "c"])
        self.assertEqual(normalize_family_tokens(["a,b", " c ", "a"]), ["a", "b", "c"])
        for bad in ("", ",", "a,,b", "unknown", "UNKNOWN", ["a", "bad token"],
                    ["a;b"], ["a", ""], 123):
            with self.subTest(bad=bad):
                with self.assertRaises(SelectionPolicyError) as caught:
                    normalize_family_tokens(bad)
                self.assertEqual(caught.exception.code, "invalid_family_token")

    def test_policy_float_fields_defaults_validation_and_passthrough(self):
        base = validate_selection_policy(None)
        self.assertEqual((base["cost_tolerance_ratio"], base["cost_tolerance_abs"],
                          base["advisory_paid_cost_cap_ratio"],
                          base["deficit_decay_half_life_sec"], base["deficit_clamp_max"]),
                         (0.05, 0.0, 0.20, 86400.0, 2.0))
        cases = (
            ({"cost_tolerance_ratio": -0.1}, "cost_tolerance_invalid"),
            ({"cost_tolerance_ratio": 0.51}, "cost_tolerance_invalid"),
            ({"cost_tolerance_abs": 10.1}, "cost_tolerance_invalid"),
            ({"advisory_paid_cost_cap_ratio": 1.1}, "advisory_paid_cost_cap_invalid"),
            ({"deficit_decay_half_life_sec": 59.0}, "deficit_policy_invalid"),
            ({"deficit_clamp_max": 0.05}, "deficit_policy_invalid"),
        )
        for patch, code in cases:
            with self.subTest(patch=patch):
                with self.assertRaises(SelectionPolicyError) as caught:
                    validate_selection_policy(patch)
                self.assertEqual(caught.exception.code, code)
        custom = {"cost_tolerance_ratio": 0.1, "cost_tolerance_abs": 1.0,
                  "advisory_paid_cost_cap_ratio": 0.3,
                  "deficit_decay_half_life_sec": 3600.0, "deficit_clamp_max": 3.0}
        self.assertNotEqual(_digest(base), _digest(validate_selection_policy(custom)))

    def test_decay_pool_deficits(self):
        self.assertEqual(decay_pool_deficits(None, now_ts=0), {})
        store = {"A": {"deficit": 1.0, "updated_at": 0}, "B": 2.0}
        decayed = decay_pool_deficits(store, now_ts=86400.0)
        self.assertEqual(decayed, {"A": 0.5, "B": 2.0})
        clipped = decay_pool_deficits(
            {"A": {"deficit": 5.0, "updated_at": 0}},
            now_ts=0, half_life_sec=60.0, clamp_max=2.0)
        self.assertEqual(clipped, {"A": 2.0})

    def test_decay_pool_deficits_rejects_nonfinite_and_bool(self):
        store = {"A": {"deficit": 1.0, "updated_at": 0}}
        bad_kwargs = (
            {"now_ts": float("nan")}, {"now_ts": float("inf")}, {"now_ts": True},
            {"half_life_sec": float("nan")}, {"half_life_sec": False},
            {"clamp_max": float("inf")}, {"clamp_max": True},
        )
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    decay_pool_deficits(store, **{"now_ts": 100, **kwargs})
        for entry in (float("nan"), float("inf"), True,
                      {"deficit": float("nan"), "updated_at": 0},
                      {"deficit": 1.0, "updated_at": False}):
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    decay_pool_deficits({"A": entry}, now_ts=100)

    def test_update_pool_deficits_equal_weight_zero_drift(self):
        store, deltas = update_pool_deficits(
            None, ["A", "B", "C"], "A", None, now_ts=100)
        self.assertAlmostEqual(sum(deltas.values()), 0.0, places=9)
        self.assertEqual(round(sum(row["deficit"] for row in store.values()), 6), 0.0)
        self.assertAlmostEqual(deltas["A"], -2.0 / 3.0, places=9)
        self.assertAlmostEqual(deltas["B"], 1.0 / 3.0, places=9)

    def test_update_pool_deficits_decayed_base_and_untouched_pools(self):
        prev = {"A": {"deficit": 1.0, "updated_at": 0},
                "D": {"deficit": -0.75, "updated_at": 0}}
        keep_d = dict(prev["D"])
        updated, deltas = update_pool_deficits(
            prev, ["A"], "A", {"A": 1.0, "B": 0.0}, now_ts=86400.0)
        self.assertEqual(deltas, {"A": 0.0})
        self.assertEqual(updated["A"], {"deficit": 0.5, "updated_at": 86400.0})
        self.assertEqual(updated["D"], keep_d)

    def test_update_pool_deficits_saturation_and_ineligible_selection(self):
        prev = {"A": {"deficit": 2.0, "updated_at": 0},
                "B": {"deficit": 2.0, "updated_at": 0}}
        updated, deltas = update_pool_deficits(
            prev, ["A", "B"], "A", None, now_ts=0, clamp_max=2.0)
        self.assertEqual(deltas["A"], -0.5)
        self.assertEqual(updated["A"]["deficit"], 1.5)
        self.assertEqual(updated["B"]["deficit"], 2.0)
        with self.assertRaises(SelectionPolicyError) as caught:
            update_pool_deficits(prev, ["A", "B"], "D", None, now_ts=0)
        self.assertEqual(caught.exception.code, "deficit_selected_pool_not_eligible")


if __name__ == "__main__":
    unittest.main()
