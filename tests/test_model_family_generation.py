"""Brand-neutral generation ranking for model families."""

import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance import arch_layer_catalog
from synodx.interfaces.dashboard import dashboard_control_center_routes as routes
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.policy.config.model_family_generation import UNKNOWN_GENERATION_FAMILIES, annotate_family_generations, format_generation_version, generation_sort_key, is_fast_variant, parse_model_generation
from synodx.policy.config.model_selection_config_helper import annotate_model_preferences
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy


def _model(model_id, family, pool="pool-alpha", tier="tier-e1"):
    return {
        "model_id": model_id,
        "origin_family": family,
        "backend_pool_id": pool,
        "pool": pool,
        "runtime": pool,
        "tier": tier,
    }


class FastVariantTests(unittest.TestCase):
    def test_generic_speed_tokens(self):
        for token in ("flash", "flashx", "fast", "lite", "turbo", "mini",
                      "highspeed", "high-speed", "nano", "light", "low"):
            with self.subTest(token=token):
                self.assertTrue(is_fast_variant("alpha-v4-%s" % token))
        for cjk in ("高速", "极速", "轻量"):
            with self.subTest(cjk=cjk):
                self.assertTrue(is_fast_variant("alpha-%s-v4" % cjk))

    def test_fast_tokens_are_case_insensitive_and_bounded(self):
        self.assertTrue(is_fast_variant("alpha-v4-FLASH"))
        self.assertTrue(is_fast_variant("alpha-flash-x"))
        self.assertFalse(is_fast_variant("alpha-v4-pro"))
        self.assertFalse(is_fast_variant("workflow-model"))
        self.assertFalse(is_fast_variant("hyperflash-model"))
        self.assertFalse(is_fast_variant("alphafastlane"))


class ParseGenerationTests(unittest.TestCase):
    def test_dotted_versions(self):
        cases = {
            "alpha-v4.1-flash": (4, 1),
            "alpha-v4-pro": (4,),
            "alpha-v3.8-pro": (3, 8),
            "hy4.1": (4, 1),
            "k3.1": (3, 1),
            "m3.1": (3, 1),
            "5.4": (5, 4),
            "6.2": (6, 2),
            "4.7": (4, 7),
            "2.2": (2, 2),
        }
        for model_id, expected in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(parse_model_generation(model_id), expected)

    def test_hyphen_and_major_versions(self):
        cases = {
            "beta-5-5-high": (5, 5),
            "beta-4-6": (4, 6),
            "k3-2": (3, 2),
            "gamma-m4": (4,),
            "gamma-m4-fast": (4,),
            "gamma-m3-pay": (3,),
            "delta-4std": (4,),
            "delta-4flash-free": (4,),
            "v4": (4,),
            "step-5": (5,),
            "model 4 max": (4,),
            "x-6-astra": (6,),
            "g-4-high": (4,),
        }
        for model_id, expected in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(parse_model_generation(model_id), expected)

    def test_noise_and_unversioned(self):
        self.assertEqual(parse_model_generation("m-20261217-8b-32k-4.1"), (4, 1))
        self.assertIsNone(parse_model_generation("omega-core"))
        self.assertIsNone(parse_model_generation("v0"))
        self.assertIsNone(parse_model_generation("550e8400-e29b-41d4-a716-446655440000"))
        self.assertIsNone(parse_model_generation("workflow-model"))
        self.assertIsNone(parse_model_generation(""))

    def test_format_and_sort_helpers(self):
        self.assertEqual(format_generation_version((4, 1, 2)), "4.1.2")
        self.assertIsNone(format_generation_version(None))
        flagship = {"generation_rank": 2, "generation_status": "latest_flagship"}
        fast = {"generation_rank": 2, "generation_status": "latest_fast"}
        unversioned = {"generation_rank": 1, "generation_status": "unversioned"}
        legacy = {"generation_rank": 0, "generation_status": "legacy"}
        rows = [legacy, unversioned, fast, flagship]
        self.assertEqual(sorted(rows, key=generation_sort_key),
                         [flagship, fast, unversioned, legacy])


class FamilyAnnotationTests(unittest.TestCase):
    def test_flagship_and_fast_beat_previous_generation(self):
        rows = [
            _model("alpha-v3.8-pro", "alpha"),
            _model("alpha-v4.1-flash", "alpha"),
            _model("alpha-v4-pro", "alpha"),
        ]
        before = [dict(row) for row in rows]
        annotated = annotate_family_generations(rows)
        self.assertEqual(rows, before)
        by_id = {row["model_id"]: row for row in annotated}
        self.assertEqual(by_id["alpha-v4-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["alpha-v4-pro"]["generation_rank"], 2)
        self.assertEqual(by_id["alpha-v4.1-flash"]["generation_status"], "latest_fast")
        self.assertEqual(by_id["alpha-v4.1-flash"]["generation_rank"], 2)
        self.assertEqual(by_id["alpha-v4.1-flash"]["generation_version"], "4.1")
        self.assertEqual(by_id["alpha-v3.8-pro"]["generation_status"], "legacy")
        self.assertEqual(by_id["alpha-v3.8-pro"]["generation_rank"], 0)
        for row in annotated:
            self.assertEqual(row["family_latest_version"], "4.1")

    def test_lower_patch_and_fast_patch_are_legacy(self):
        rows = [
            _model("beta-5.4", "beta"),
            _model("beta-5.3", "beta"),
            _model("beta-5.3-flash", "beta"),
            _model("beta-5.2", "beta"),
        ]
        by_id = {row["model_id"]: row for row in annotate_family_generations(rows)}
        self.assertEqual(by_id["beta-5.4"]["generation_status"], "latest_flagship")
        for model_id in ("beta-5.3", "beta-5.3-flash", "beta-5.2"):
            self.assertEqual(by_id[model_id]["generation_status"], "legacy")
            self.assertEqual(by_id[model_id]["generation_rank"], 0)
        self.assertEqual(by_id["beta-5.3-flash"]["is_fast_variant"], True)

    def test_major_only_and_multi_generation_flags(self):
        gamma = annotate_family_generations([
            _model("gamma-m4", "gamma"),
            _model("gamma-m4-fast", "gamma"),
            _model("gamma-m3-pay", "gamma"),
        ])
        by_id = {row["model_id"]: row for row in gamma}
        self.assertEqual(by_id["gamma-m4"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["gamma-m4-fast"]["generation_status"], "latest_fast")
        self.assertEqual(by_id["gamma-m3-pay"]["generation_status"], "legacy")

        eps = annotate_family_generations([
            _model("eps-6.2-pro", "eps"),
            _model("eps-6.1-pro", "eps"),
            _model("eps-6-pro", "eps"),
            _model("eps-5.6-lite", "eps"),
        ])
        by_id = {row["model_id"]: row for row in eps}
        self.assertEqual(by_id["eps-6.2-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["eps-6-pro"]["generation_rank"], 0)
        self.assertEqual(by_id["eps-5.6-lite"]["generation_status"], "legacy")

    def test_unknown_family_is_unversioned(self):
        rows = [_model("omega-core", "unknown"), _model("omega-core", "configured-pool")]
        for row in annotate_family_generations(rows):
            self.assertEqual(row["generation_status"], "unversioned")
            self.assertEqual(row["generation_rank"], 1)
            self.assertIsNone(row["family_latest_version"])
        self.assertEqual(UNKNOWN_GENERATION_FAMILIES,
                         frozenset({"", "unknown", "local-runtime", "configured-pool"}))

    def test_grouping_can_ignore_pools(self):
        rows = [
            _model("alpha-v3-pro", "alpha", pool="pool-a"),
            _model("alpha-v4-pro", "alpha", pool="pool-b"),
        ]
        grouped = {row["model_id"]: row for row in annotate_family_generations(rows)}
        self.assertEqual(grouped["alpha-v4-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(grouped["alpha-v3-pro"]["generation_status"], "latest_flagship")
        flat = {row["model_id"]: row for row in
                annotate_family_generations(rows, group_by_pool=False)}
        self.assertEqual(flat["alpha-v4-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(flat["alpha-v3-pro"]["generation_status"], "legacy")


class PreferenceWiringTests(unittest.TestCase):
    def test_generation_rank_does_not_override_explicit_preference(self):
        rows = [
            _model("alpha-v3-pro", "alpha"),
            _model("alpha-core", "alpha"),
            _model("alpha-v4-pro", "alpha"),
            _model("alpha-v4.1-flash", "alpha"),
        ]
        ordered = annotate_model_preferences(rows, {}, {})
        self.assertEqual([row["model_id"] for row in ordered],
                         ["alpha-v4-pro", "alpha-v4.1-flash", "alpha-core", "alpha-v3-pro"])
        for row in ordered:
            self.assertIn("generation_status", row)
            self.assertIn("generation_rank", row)

        preferred = annotate_model_preferences(rows, {"pool-alpha": ["alpha-v3-pro"]}, {})
        self.assertEqual(preferred[0]["model_id"], "alpha-v3-pro")
        self.assertEqual(preferred[0]["preferred_rank"], 0)


class ScanWiringTests(unittest.TestCase):
    def test_scan_attaches_generation_metadata(self):
        snapshot = {
            "dispatchable_profiles": [
                _model("alpha-v3-pro", "alpha"),
                _model("alpha-v4-pro", "alpha"),
                _model("alpha-v4.1-flash", "alpha"),
            ],
            "runtimes": [],
        }
        with mock.patch.object(routes, "_discovery_snapshot", return_value=snapshot), \
                mock.patch.object(routes, "probe_all_pools", return_value={}), \
                mock.patch.object(routes, "inspect_environment_readiness", return_value={}):
            result = routes.run_control_center_scan(
                Path("unused-project"), effective_config={})
        by_id = {row["model_id"]: row for row in result["models"]}
        self.assertEqual(by_id["alpha-v4-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["alpha-v4-pro"]["generation_rank"], 2)
        self.assertEqual(by_id["alpha-v4.1-flash"]["generation_status"], "latest_fast")
        self.assertEqual(by_id["alpha-v3-pro"]["generation_status"], "legacy")
        for row in result["models"]:
            self.assertIn("generation_version", row)
            self.assertIn("is_fast_variant", row)
            self.assertIn("family_latest_version", row)


class CatalogTests(unittest.TestCase):
    def test_module_registered_in_layer_two(self):
        self.assertEqual(
            arch_layer_catalog.classify_module_name("model_family_generation"),
            "2_scheduler_quorum_and_config")


class GenerationRankingRegressionTests(unittest.TestCase):
    @staticmethod
    def _entry(model, family="alpha", pool="pool-alpha"):
        return {
            "profile_id": model,
            "runtime_id": "runtime-alpha",
            "model_id": model,
            "permission_set_id": "verified_isolated_worktree_write",
            "origin_family": family,
            "backend_pool_id": pool,
            "tier": "tier_e1",
            "evidence_tier": "verified_isolated_write",
            "handshake_passed": True,
            "available": True,
            "quota_exhausted": False,
            "expires_at": 2000,
            "credit_multiplier": 0.2,
            "supported_efforts": ["high"],
        }

    def test_allocator_prefers_latest_generation_in_same_pool_tier_cost(self):
        for newer in ("alpha-v4-pro", "alpha-v4.1-flash"):
            with self.subTest(newer=newer):
                candidates = [self._entry("alpha-v3-pro"), self._entry(newer)]
                result = allocate_diverse_topology(
                    candidates, exec_roles=("EXEC-E1",), audit_roles=(), now_ts=0)
                chosen = result["exec_assignments"]["EXEC-E1"]
                self.assertEqual(chosen["model_id"], newer)
                self.assertEqual(chosen["generation_rank"], 2)

    def test_default_auto_policy_annotates_generations(self):
        profiles = [_model("alpha-v3-pro", "alpha"), _model("alpha-v4-pro", "alpha")]
        result = apply_user_selection_policy(
            profiles, {"pool_preferred_models": {}, "role_model_bindings": {}})
        by_id = {row["model_id"]: row for row in result["selected_profiles"]}
        self.assertEqual(by_id["alpha-v4-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["alpha-v4-pro"]["generation_rank"], 2)
        self.assertEqual(by_id["alpha-v3-pro"]["generation_status"], "legacy")
        self.assertEqual(by_id["alpha-v3-pro"]["generation_rank"], 0)

    def test_account_group_id_isolates_generations_per_pool(self):
        rows = [
            {"model_id": "alpha-v4-pro", "origin_family": "alpha",
             "account_group_id": "pool-a"},
            {"model_id": "alpha-v3-pro", "origin_family": "alpha",
             "account_group_id": "pool-b"},
        ]
        by_id = {row["model_id"]: row
                 for row in annotate_family_generations(rows, group_by_pool=True)}
        self.assertEqual(by_id["alpha-v3-pro"]["generation_status"], "latest_flagship")
        self.assertEqual(by_id["alpha-v3-pro"]["generation_rank"], 2)
        self.assertEqual(by_id["alpha-v4-pro"]["generation_status"], "latest_flagship")

    def test_compact_digit_prefixed_fast_variant(self):
        by_id = {row["model_id"]: row for row in annotate_family_generations([
            _model("delta-4flash-free", "delta"), _model("delta-4std", "delta")])}
        self.assertTrue(by_id["delta-4flash-free"]["is_fast_variant"])
        self.assertEqual(by_id["delta-4flash-free"]["generation_status"], "latest_fast")


if __name__ == "__main__":
    unittest.main()
