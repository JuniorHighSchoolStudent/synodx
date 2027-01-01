"""Inventory must reconcile current scope, not merely trust a non-empty matrix."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.orchestration.plan_review import automated_plan_review_seats as seats
from synodx.orchestration.projects import project_capability_matrix as matrix
from synodx.policy.config import layered_config_manager as config


class InventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.g = self.root / "global.json"
        self.paths = dict(global_config_path=self.g, project_config_path=self.root / "project.json")
        self.g.write_text(json.dumps({
            "tier_taxonomy_version": 2,
            "model_tier_overrides": {"@implicit_s1": "tier_s2", "current": "tier_s2"},
            "model_credit_multipliers": {"tier_s2": 0.6, "tier_s3": 0.3},
        }), encoding="utf-8")
        self.view = config.load_effective_config(self.root, **self.paths)
        self.model = {"pool": "pool", "model_id": "current", "origin_family": "family",
                      "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "source": "live_probe"}

    def test_reject_ambiguous_edits_to_versioned_target_before_cas_write(self):
        initial = self.g.read_bytes()
        for body in ({"model_tier_overrides": {"current": "tier_s2"}},
                     {"model_credit_multipliers": {"tier_s2": 0.5}}):
            with self.assertRaisesRegex(ValueError, "tier_taxonomy_version_required"):
                config.apply_config_patch(self.root, body, target_scope="global", require_cas=False, **self.paths)
            self.assertEqual(self.g.read_bytes(), initial)
        for ver, expected in ((1, "tier_s3"), (2, "tier_s2")):
            doc = config.preview_config_patch(
                self.root, {"tier_taxonomy_version": ver, "model_tier_overrides": {"current": "tier_s2"}},
                target_scope="global", **self.paths)
            self.assertEqual(doc["next_effective"]["model_tier_overrides"]["current"], expected)

    def test_nonempty_matrix_cannot_mask_policy_or_model_changes(self):
        existing = {"models": {"pool:current": dict(self.model)}, "config_digest": "outdated"}
        with patch.object(seats, "resolve_project_matrix_path", return_value=self.g), \
             patch.object(seats, "load_project_capability_matrix", return_value=existing), \
             patch.object(seats, "sync_project_capability_matrix") as sync:
            seats._ensure_matrix_synced(self.root, self.view, scanned_models=[self.model], **self.paths)
            sync.assert_called_once()
            existing["config_digest"] = self.view["effective_digest"]
            sync.reset_mock()
            seats._ensure_matrix_synced(self.root, self.view, scanned_models=[self.model], **self.paths)
            sync.assert_called_once()

    def test_exact_catalog_supersedes_retired_ids_only_in_successful_pools(self):
        old = {"pool": [{"model_id": "retired"}], "other": [{"model_id": "keep"}]}
        result, _ = matrix._sync_models_by_pool(
            self.root, None, old, {"pool": [self.model]}, {}, {}, {}, True, self.root / "none")
        self.assertEqual([r["model_id"] for r in result["pool"]], ["current"])
        self.assertEqual(result["other"][0]["model_id"], "keep")

    def test_drift_details_on_unmapped_family_price_and_tier(self):
        previous = {"config_digest": self.view["effective_digest"], "models": {
            "pool:current": dict(self.model, credit_multiplier=0.8, cost_source="config_tier")}}
        scan = [dict(self.model, origin_family="unknown")]
        result = matrix.inspect_model_alignment(previous, self.view, scan, prior=None)
        self.assertEqual(result["changed"]["pool:current"], ["origin_family", "capability_tier", "credit_multiplier"])
        self.assertIn("pool:current", result["unresolved"])
        self.assertFalse(result["aligned"])

    def test_failed_refresh_never_silently_reuses_old_prices(self):
        old = {"models": {"pool:current": self.model}, "config_digest": "obsolete"}
        with patch.object(seats, "resolve_project_matrix_path", return_value=self.g), \
             patch.object(seats, "load_project_capability_matrix", return_value=old), \
             patch.object(seats, "sync_project_capability_matrix", side_effect=OSError):
            with self.assertRaisesRegex(ValueError, "plan_review_matrix_refresh_failed"):
                seats._ensure_matrix_synced(self.root, self.view, scanned_models=[self.model], **self.paths)

    def test_current_prices_and_disabled_models_remain_stable(self):
        doc = {"config_digest": self.view["effective_digest"], "models": {
            "pool:current": dict(self.model, capability_tier="tier_s2", credit_multiplier=0.6,
                                 cost_source="config_tier")}}
        aligned = matrix.inspect_model_alignment(doc, self.view, [self.model], prior=None)
        self.assertTrue(aligned["aligned"], aligned)
        doc["models"]["pool:current"]["block_reason"] = "executor_model_mismatch"
        drift = matrix.inspect_model_alignment(doc, self.view, [self.model], prior=None)
        self.assertEqual(drift["unresolved"], {"pool:current": ["executor_model_mismatch"]})

    def test_successful_empty_scan_does_not_revive_catalog(self):
        runtime = self.root / ".synodx"
        runtime.mkdir(exist_ok=True)
        (runtime / "discovered-models.json").write_text(json.dumps({"models": [self.model]}), encoding="utf8")
        doc = matrix.sync_project_capability_matrix(
            self.root, effective_config=self.view, scanned_models=[], allow_live_probe=False,
            scanned_probes={"pool": {"status": "ok", "model_count": 0}}, use_global_fallbacks=False)
        self.assertNotIn("pool:current", doc["models"])

    def test_refresh_keeps_catalog_credit_but_drops_stale_derived_costs(self):
        row = dict(self.model, quota_known=True, credit_multiplier=0.5)
        def price(info, rates):
            return matrix._model_pricing("pool", "current", info, self.view["effective"], rates, None)[2:]
        self.assertEqual(price(row, {}), (0.5, "declared"))
        self.assertEqual(price(row, {"current": 0.0}), (0.0, "config_model"))
        self.assertEqual(price(dict(row, cost_source="config_tier"), {}), (None, None))
        self.assertEqual(price(dict(row, credit_multiplier=False), {}), (None, None))
        self.assertEqual(price(dict(row, quota_known=False), {}), (None, None))
