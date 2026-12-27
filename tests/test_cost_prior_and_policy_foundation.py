"""WP-D1 foundation: public prior, cost/tier precedence, role ACL, alignment preview."""

import ast
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.runtime.evidence.capability_evidence_tiers import derive_tier
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.routing.cost_quota_policy import COST_QUOTA_POLICY_SCHEMA, DEFAULT_COST_BALANCE_MODE, PRICING_CATALOG_SCHEMA, PUBLIC_PRIOR_SCHEMA, VALID_COST_BALANCE_MODES, CostQuotaPolicyError, estimate_usage_cost, free_first_cost_bucket, load_pricing_catalog, load_public_prior, merge_pricing_tables, normalize_pricing_catalog, normalize_public_prior, resolve_effective_record_cost, resolve_model_pricing, resolve_public_prior_entry, summarize_cost_breakdown
from synodx.runtime.discovery.runtime_usage_extractor import unknown_usage
from synodx.policy.routing.cost_routing_policy import COST_SOURCE_MODEL, COST_SOURCE_POOL_DEFAULT, COST_SOURCE_POOL_MODEL, COST_SOURCE_PUBLIC_PRIOR, COST_SOURCE_TIER, order_models_by_credit, resolve_config_credit
from synodx.policy.config.layered_config_manager import GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, _GOVERNANCE_DIGEST_KEYS, _PRUNE_DELTA_DICT_FIELDS, LayeredConfigError, apply_config_patch, attach_preview_allocation, build_config_alignment_preview, load_effective_config, load_public_prior_for_config, preview_config_patch
from synodx.policy.config.model_selection_config_helper import MODEL_DICT_FIELDS, MODEL_LIST_FIELDS, build_selection_policy_from_effective_config
from synodx.policy.routing.user_selection_policy import SelectionPolicyError, apply_user_selection_policy, evaluate_pool_role_allowed, normalize_cost_balance_mode, normalize_pool_allowed_roles, validate_selection_policy

REPO_ROOT = Path(__file__).resolve().parents[1]


def _prior() -> dict:
    return {
        "schema": PUBLIC_PRIOR_SCHEMA,
        "prior_version": "v1",
        "published_at": "2026-12-18T00:00:00Z",
        "source_url": "https://example.com/prior",
        "entries": {
            "model-a": {
                "prior_tier": "tier_e2",
                "credit_multiplier": 1.5,
                "pricing": {
                    "input_per_1m_usd": 1.0,
                    "output_per_1m_usd": 2.0,
                },
                "benchmark_scores": {"coding": 80},
                "notes": " note ",
            },
            "pool-a:model-b": {
                "free_tier": True,
                "credit_multiplier": 0.0,
                "prior_tier": "tier_e3",
            },
            "pool-a:*": {
                "credit_multiplier": 0.25,
                "prior_tier": "tier_e1",
            },
            "pool-b:model-c": {
                "pricing": {
                    "input_per_1m_usd": 0.5,
                    "cached_input_per_1m_usd": 0.1,
                    "output_per_1m_usd": 1.5,
                    "reasoning_per_1m_usd": 1.5,
                }
            },
        },
    }


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _base_config() -> dict:
    return {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_concurrency_limits": {},
        "allowed_model_sources": None, "model_credit_multipliers": {},
        "pool_allowed_roles": {}, "cost_balance_mode": "weighted_then_cost",
        "public_prior_path": None, "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
        "capability_evidence_policy": {}, "ranking_preference": "capability_first",
        "include_models": [], "exclude_models": [], "exclude_model_prefixes": [],
        "include_families": [], "exclude_families": [],
        "model_tier_overrides": {}, "pool_include_models": {}, "pool_exclude_models": {},
        "pool_preferred_models": {}, "role_model_bindings": {},
    }


def _exec_candidate(profile, model, pool, family, cost=0.0) -> dict:
    return {
        "profile_id": profile, "runtime_id": "pool-pick", "model_id": model,
        "permission_set_id": "verified_isolated_worktree_write", "origin_family": family,
        "backend_pool_id": pool, "tier": "tier_e1", "evidence_tier": "verified_isolated_write",
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 5000, "credit_multiplier": cost,
    }


def _audit_candidate(profile, model, pool, family, tier="tier_s", cost=0.3) -> dict:
    return {
        "profile_id": profile, "runtime_id": "pool-pick", "model_id": model,
        "permission_set_id": "readonly_zero_shell_zero_write", "origin_family": family,
        "backend_pool_id": pool, "tier": tier, "evidence_tier": "verified_readonly_invocation",
        "handshake_passed": True, "available": True, "quota_exhausted": False,
        "expires_at": 5000, "credit_multiplier": cost,
    }


class PublicPriorNormalizationTests(unittest.TestCase):
    def test_normalize_valid_prior(self):
        normalized = normalize_public_prior(_prior())
        self.assertEqual(normalized["schema"], PUBLIC_PRIOR_SCHEMA)
        self.assertEqual(normalized["prior_version"], "v1")
        entry = normalized["entries"]["model-a"]
        self.assertEqual(entry["credit_multiplier"], 1.5)
        self.assertEqual(entry["notes"], "note")
        self.assertEqual(entry["benchmark_scores"], {"coding": 80.0})
        self.assertEqual(
            entry["pricing"],
            {"input_per_1m_usd": 1.0, "cached_input_per_1m_usd": None,
             "output_per_1m_usd": 2.0, "reasoning_per_1m_usd": None})
        self.assertEqual(list(normalized["entries"]), sorted(normalized["entries"]))

    def test_normalize_rejects_document_shape(self):
        base = _prior()
        cases = [None, [], "x", {**_prior(), "schema": "other/1"}]
        for field in ("prior_version", "published_at", "source_url"):
            for bad in (None, "", "   ", 1):
                payload = copy.deepcopy(base)
                payload[field] = bad
                cases.append(payload)
        for bad_entries in (None, [], "x", 1):
            payload = copy.deepcopy(base)
            payload["entries"] = bad_entries
            cases.append(payload)
        for bad in cases:
            with self.subTest(bad=bad):
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    normalize_public_prior(bad)
                self.assertEqual(caught.exception.code, "public_prior_invalid")

    def test_normalize_rejects_empty_entries_mapping(self):
        payload = _prior()
        payload["entries"] = {}
        with self.assertRaises(CostQuotaPolicyError) as caught:
            normalize_public_prior(payload)
        self.assertEqual(caught.exception.code, "public_prior_invalid")

    def test_normalize_rejects_bad_entry_keys(self):
        for bad_key in (":m", "p:", "p:m:x", "unknown", "unknown:m", "p:unknown"):
            payload = _prior()
            payload["entries"] = {bad_key: {"free_tier": True}}
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    normalize_public_prior(payload)
                self.assertEqual(caught.exception.code, "public_prior_invalid")
        duplicate = _prior()
        duplicate["entries"] = {" a:b ": {}, "a:b": {}}
        with self.assertRaises(CostQuotaPolicyError) as caught:
            normalize_public_prior(duplicate)
        self.assertEqual(caught.exception.code, "public_prior_invalid")
        spaced = _prior()
        spaced["entries"] = {" p : m ": {"free_tier": True}}
        normalized = normalize_public_prior(spaced)
        self.assertIn("p:m", normalized["entries"])

    def test_normalize_rejects_bad_entry_fields_and_conflicts(self):
        bad_entries = [
            {"unknown_key": 1},
            {"prior_tier": "tier_x"},
            {"prior_tier": None},
            {"credit_multiplier": -0.1},
            {"credit_multiplier": float("nan")},
            {"credit_multiplier": True},
            {"credit_multiplier": "1"},
            {"free_tier": 1},
            {"pricing": {"input_per_1m_usd": 1.0}},
            {"pricing": {"input_per_1m_usd": 1.0, "output_per_1m_usd": -1.0}},
            {"benchmark_scores": []},
            {"benchmark_scores": {"": 1.0}},
            {"benchmark_scores": {"x": True}},
            {"benchmark_scores": {"x": -1.0}},
            {"benchmark_scores": {"x": float("inf")}},
            {"notes": 123},
        ]
        for entry in bad_entries:
            payload = _prior()
            payload["entries"] = {"model-x": entry}
            expected_code = ("model_pricing_invalid" if "pricing" in entry
                             else "public_prior_invalid")
            with self.subTest(entry=entry):
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    normalize_public_prior(payload)
                self.assertEqual(caught.exception.code, expected_code)
        conflicts = [
            {"free_tier": True, "credit_multiplier": 0.1},
            {"free_tier": True, "pricing": {"input_per_1m_usd": 0.1, "output_per_1m_usd": 0.0}},
            {"free_tier": True, "pricing": {"input_per_1m_usd": 0.0, "output_per_1m_usd": 2.0}},
        ]
        for entry in conflicts:
            payload = _prior()
            payload["entries"] = {"model-x": entry}
            with self.subTest(entry=entry):
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    normalize_public_prior(payload)
                self.assertEqual(caught.exception.code, "public_prior_free_tier_conflict")
        ok = _prior()
        ok["entries"] = {"model-x": {
            "free_tier": True, "credit_multiplier": 0.0,
            "pricing": {"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}}}
        self.assertTrue(normalize_public_prior(ok)["entries"]["model-x"]["free_tier"])


class PublicPriorLoadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()

    def test_load_relative_absolute_and_metadata(self):
        prior_path = self.root / "coordination" / "prior.json"
        _write_json(prior_path, _prior())
        raw = prior_path.read_bytes()
        loaded = load_public_prior(self.root, "coordination/prior.json")
        self.assertEqual(loaded["prior_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(loaded["resolved_path"], str(prior_path.resolve()))
        self.assertEqual(loaded["prior_version"], "v1")
        absolute = load_public_prior(self.root, prior_path)
        self.assertEqual(absolute["prior_sha256"], loaded["prior_sha256"])
        self.assertIsNone(load_public_prior(self.root, None))

    def test_load_rejects_invalid_paths_and_files(self):
        for bad in ("", "   ", 1, []):
            with self.subTest(bad=bad):
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    load_public_prior(self.root, bad)
                self.assertEqual(caught.exception.code, "public_prior_path_invalid")
        outside = self.base / "outside.json"
        _write_json(outside, _prior())
        with self.assertRaises(CostQuotaPolicyError) as caught:
            load_public_prior(self.root, outside)
        self.assertEqual(caught.exception.code, "public_prior_path_forbidden")
        with self.assertRaises(CostQuotaPolicyError) as caught:
            load_public_prior(self.root, "../outside.json")
        self.assertEqual(caught.exception.code, "public_prior_path_forbidden")
        loaded = load_public_prior(self.root, outside, allowed_import_roots=[self.base])
        self.assertEqual(loaded["prior_version"], "v1")
        with self.assertRaises(CostQuotaPolicyError) as caught:
            load_public_prior(self.root, "missing.json")
        self.assertEqual(caught.exception.code, "public_prior_unreadable")
        broken = self.root / "broken.json"
        broken.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(CostQuotaPolicyError) as caught:
            load_public_prior(self.root, "broken.json")
        self.assertEqual(caught.exception.code, "public_prior_invalid")
        wrong = self.root / "wrong.json"
        _write_json(wrong, {"schema": "other/1", "entries": {}})
        with self.assertRaises(CostQuotaPolicyError) as caught:
            load_public_prior(self.root, "wrong.json")
        self.assertEqual(caught.exception.code, "public_prior_invalid")

    def test_load_rejects_duplicate_json_keys(self):
        header = (
            '"schema": "public-benchmark-pricing-prior/1",'
            '"prior_version": "v1",'
            '"published_at": "2026-12-18T00:00:00Z",'
            '"source_url": "https://example.com/prior",'
        )
        cases = {
            "exact": ('"entries": {"p:m": {"credit_multiplier": 3},'
                      '"p:m": {"free_tier": true}}'),
            "nested": ('"entries": {"p:m": {"pricing": {"input_per_1m_usd": 1,'
                       '"input_per_1m_usd": 2}}}'),
            "stripped": ('"entries": {"p:m": {"free_tier": true},'
                         '" p:m ": {"credit_multiplier": 3}}'),
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                path = self.root / f"duplicate-{label}.json"
                path.write_text("{" + header + body + "}", encoding="utf-8")
                with self.assertRaises(CostQuotaPolicyError) as caught:
                    load_public_prior(self.root, path)
                self.assertEqual(caught.exception.code, "public_prior_invalid")

    def test_repository_example_prior_is_valid_and_realistic(self):
        loaded = load_public_prior(REPO_ROOT, "examples/public-benchmark-pricing-prior.json")
        self.assertEqual(loaded["schema"], PUBLIC_PRIOR_SCHEMA)
        entries = loaded["entries"]
        self.assertTrue(entries["gemini-web-pool:*"]["free_tier"])
        self.assertEqual(entries["gemini-web-pool:*"]["credit_multiplier"], 0.0)
        codebuddy = entries["codebuddy-pool:hy4flash-free"]
        self.assertTrue(codebuddy["free_tier"])
        self.assertEqual(codebuddy["credit_multiplier"], 0.0)
        self.assertEqual(codebuddy["prior_tier"], "tier_e3")
        standard = entries["minimax-m4"]["pricing"]["input_per_1m_usd"]
        highspeed = entries["minimax-m4-highspeed"]["pricing"]["input_per_1m_usd"]
        self.assertLess(standard, highspeed)
        self.assertGreater(len(entries), 5)


class CostPrecedenceTests(unittest.TestCase):
    def setUp(self):
        self.prior = normalize_public_prior(_prior())

    def test_resolve_config_credit_precedence(self):
        multipliers = {
            "pool-a:model-a": 1.0, "pool-a:*": 2.0, "model-a": 3.0, "tier_e2": 5.0,
        }
        self.assertEqual(resolve_config_credit(
            multipliers, "model-a", "tier_e2", pool="pool-a", prior=self.prior),
            (1.0, COST_SOURCE_POOL_MODEL))
        multipliers.pop("pool-a:model-a")
        self.assertEqual(resolve_config_credit(
            multipliers, "model-a", "tier_e2", pool="pool-a", prior=self.prior),
            (2.0, COST_SOURCE_POOL_DEFAULT))
        multipliers.pop("pool-a:*")
        self.assertEqual(resolve_config_credit(
            multipliers, "model-a", "tier_e2", pool="pool-a", prior=self.prior),
            (3.0, COST_SOURCE_MODEL))
        multipliers.pop("model-a")
        self.assertEqual(resolve_config_credit(
            multipliers, "model-a", "tier_e2", pool="pool-a", prior=self.prior),
            (0.25, COST_SOURCE_PUBLIC_PRIOR))
        self.assertEqual(resolve_config_credit(
            multipliers, "model-a", "tier_e2", pool="pool-c", prior=self.prior),
            (1.5, COST_SOURCE_PUBLIC_PRIOR))
        multipliers = {"tier_e2": 5.0}
        self.assertEqual(resolve_config_credit(
            multipliers, "fresh-model", "tier_e2", pool="pool-a"),
            (5.0, COST_SOURCE_TIER))
        self.assertEqual(resolve_config_credit(
            multipliers, "unknown-model", "tier_missing", pool="pool-a"),
            (None, None))
        self.assertEqual(resolve_config_credit(
            multipliers, "unknown-model", pool="pool-a"), (None, None))
        self.assertEqual(resolve_config_credit(
            {}, "model-b", pool="pool-a", prior=self.prior),
            (0.0, COST_SOURCE_PUBLIC_PRIOR))
        self.assertEqual(resolve_config_credit({}, "other", pool="pool-c", prior=self.prior),
                         (None, None))

    def test_order_models_by_credit_pool_and_prior(self):
        multipliers = {"tier_e2": 0.5, "pool-a:m1": 1.0, "m2": 2.0}
        overrides = {"pool-a:m1": "tier_e2", "m2": "tier_e2"}
        self.assertEqual(
            order_models_by_credit(["m2", "m1", "m3"], multipliers, overrides, pool="pool-a"),
            ["m1", "m2", "m3"])
        self.assertEqual(
            order_models_by_credit(
                ["model-b", "model-a"], {}, pool="pool-a", prior=self.prior),
            ["model-b", "model-a"])
        prior = normalize_public_prior(_prior())
        prior["entries"]["model-x"] = {"credit_multiplier": 0.01}
        self.assertEqual(order_models_by_credit(
            ["model-a", "model-x"], {"model-a": 1.0}, prior=prior),
            ["model-x", "model-a"])

    def test_resolve_public_prior_entry_and_pricing(self):
        entries = self.prior["entries"]
        self.assertEqual(resolve_public_prior_entry(self.prior, "model-a")["prior_tier"], "tier_e2")
        self.assertEqual(
            resolve_public_prior_entry(self.prior, "model-b", pool="pool-a")["free_tier"], True)
        self.assertEqual(
            resolve_public_prior_entry(entries, "model-b", pool="pool-a")["free_tier"], True)
        self.assertEqual(
            resolve_public_prior_entry(self.prior, "other", pool="pool-a")["prior_tier"], "tier_e1")
        self.assertIsNone(resolve_public_prior_entry(self.prior, "other", pool="pool-c"))
        pricing_table = {
            "pool-a:model-a": {"input_per_1m_usd": 9.0, "output_per_1m_usd": 9.0},
            "model-a": {"input_per_1m_usd": 8.0, "output_per_1m_usd": 8.0},
        }
        entry, source = resolve_model_pricing(
            pricing_table, "model-a", pool="pool-a", prior=self.prior)
        self.assertEqual((entry["input_per_1m_usd"], source), (9.0, "pricing_table"))
        entry, source = resolve_model_pricing(
            pricing_table, "model-a", pool="pool-b", prior=self.prior)
        self.assertEqual((entry["input_per_1m_usd"], source), (8.0, "pricing_table"))
        entry, source = resolve_model_pricing({}, "model-a", pool="pool-c", prior=self.prior)
        self.assertEqual((entry["input_per_1m_usd"], source), (1.0, "public_prior_pricing"))
        self.assertEqual(
            resolve_model_pricing({}, "model-a", pool="pool-a", prior=self.prior),
            (None, "unknown"))
        entry, source = resolve_model_pricing({}, "model-c", pool="pool-b", prior=self.prior)
        self.assertEqual((entry["input_per_1m_usd"], source), (0.5, "public_prior_pricing"))
        entry, source = resolve_model_pricing({}, "model-b", pool="pool-a", prior=self.prior)
        self.assertEqual(source, "public_prior_pricing")
        self.assertEqual(entry, {
            "input_per_1m_usd": 0.0, "cached_input_per_1m_usd": 0.0,
            "output_per_1m_usd": 0.0, "reasoning_per_1m_usd": 0.0})
        self.assertEqual(
            resolve_model_pricing({}, "missing", prior=self.prior), (None, "unknown"))
        estimate = estimate_usage_cost(
            {"usage_source": "runtime_reported", "input_tokens": 1_000_000,
             "output_tokens": 0},
            "model-a", {"model-a": entry})
        self.assertEqual(estimate["cost_source"], "pricing_table")

    def test_balance_mode_and_bucket_contracts(self):
        self.assertEqual(VALID_COST_BALANCE_MODES,
                         frozenset({"weighted_then_cost", "free_first_weighted", "cost_first"}))
        self.assertEqual(DEFAULT_COST_BALANCE_MODE, "weighted_then_cost")
        self.assertEqual(free_first_cost_bucket(0), 0)
        self.assertEqual(free_first_cost_bucket(0.0), 0)
        self.assertEqual(free_first_cost_bucket(1.5), 1)
        for bad in (None, -1, float("nan"), float("inf"), True, "0", []):
            self.assertEqual(free_first_cost_bucket(bad), 2)
        from synodx.policy.routing import cost_routing_policy
        for name in ("VALID_COST_BALANCE_MODES", "DEFAULT_COST_BALANCE_MODE",
                     "free_first_cost_bucket"):
            self.assertTrue(hasattr(cost_routing_policy, name))


class TierDerivationTests(unittest.TestCase):
    def test_derive_tier_precedence_and_prior_switch(self):
        prior = normalize_public_prior(_prior())
        overrides = {"pool-a:model-a": "tier_e2", "model-a": "tier_e1"}
        self.assertEqual(derive_tier(
            "model-a", model_tier_overrides=overrides, probed_tier="tier_e3",
            pool="pool-a", prior=prior), "tier_e2")
        self.assertEqual(derive_tier(
            "model-a", model_tier_overrides={"model-a": "tier_e1"},
            probed_tier="tier_e3", pool="pool-a", prior=prior), "tier_e1")
        self.assertEqual(derive_tier(
            "model-a", probed_tier="tier_e3", pool="pool-c", prior=prior), "tier_e3")
        self.assertEqual(derive_tier(
            "model-a", probed_tier="unknown", pool="pool-c", prior=prior), "tier_e2")
        self.assertIsNone(derive_tier(
            "model-a", pool="pool-c", prior=prior, allow_prior=False))
        self.assertEqual(derive_tier(
            "model-a", pool="pool-a", prior=prior), "tier_e1")
        self.assertEqual(derive_tier(
            "model-b", pool="pool-a", prior=prior), "tier_e3")
        self.assertIsNone(derive_tier(
            "model-b", pool="pool-a", prior=prior, allow_prior=False))
        self.assertEqual(derive_tier(
            "other", model_tier_overrides={"other": "tier_s1"}, pool="pool-a",
            prior=prior, allow_prior=False), "tier_s1")
        self.assertIsNone(derive_tier("none", prior=prior))
        with self.assertRaises(ValueError) as caught:
            derive_tier("bad", model_tier_overrides={"bad": "tier_nope"})
        self.assertEqual(str(caught.exception), "model_tier_overrides_invalid")


class PoolRolePolicyTests(unittest.TestCase):
    def test_normalize_pool_allowed_roles(self):
        self.assertEqual(normalize_pool_allowed_roles(None), {})
        self.assertEqual(normalize_pool_allowed_roles({}), {})
        normalized = normalize_pool_allowed_roles({
            " pool-a ": [" EXEC-E1 ", "REVIEW", "SUP-1", "AUDIT", "EXEC", "REVIEW-1", "EXEC-E1"],
            "pool-b": [],
        })
        self.assertEqual(normalized, {
            "pool-a": ["EXEC-E1", "REVIEW", "SUP-1", "AUDIT", "EXEC", "REVIEW-1"],
            "pool-b": [],
        })
        bad_values = [["EXEC-E4"], ["REVIEW-"], ["SUP-"], ["BAD"], [1], [""], "EXEC-E1", ("EXEC",)]
        for roles in bad_values:
            with self.subTest(roles=roles):
                with self.assertRaises(SelectionPolicyError) as caught:
                    normalize_pool_allowed_roles({"pool-a": roles})
                self.assertEqual(caught.exception.code, "pool_allowed_roles_invalid")
        for pools in (["pool-a"], {"": ["EXEC"]}, {"unknown": ["EXEC"]},
                      {" pool ": ["EXEC"], "pool": ["REVIEW"]}):
            with self.subTest(pools=pools):
                with self.assertRaises(SelectionPolicyError) as caught:
                    normalize_pool_allowed_roles(pools)
                self.assertEqual(caught.exception.code, "pool_allowed_roles_invalid")

    def test_evaluate_pool_role_allowed_matching_and_fail_closed(self):
        policy = {"pool_allowed_roles": {
            "pool-exec": ["EXEC", "AUDIT"],
            "pool-review": ["REVIEW-1"],
            "pool-sup": ["SUP"],
            "pool-bare": ["REVIEW"],
            "pool-empty": [],
        }}
        self.assertTrue(evaluate_pool_role_allowed("pool-unlisted", "EXEC-E1", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-unlisted", None, policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-empty", None, policy))
        self.assertFalse(evaluate_pool_role_allowed("pool-exec", None, policy))
        self.assertFalse(evaluate_pool_role_allowed("pool-exec", "   ", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "EXEC-E1", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "EXEC-E3", policy))
        self.assertFalse(evaluate_pool_role_allowed("pool-exec", "AUDIT", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "REVIEW", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "REVIEW-2", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "SUP", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "SUP-1", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-exec", "REVIEW-1", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-review", "REVIEW-1", policy))
        self.assertFalse(evaluate_pool_role_allowed("pool-review", "REVIEW-2", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-sup", "SUP-1", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-sup", "SUP", policy))
        self.assertFalse(evaluate_pool_role_allowed("pool-sup", "REVIEW", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-bare", "REVIEW", policy))
        self.assertTrue(evaluate_pool_role_allowed("pool-bare", "REVIEW-9", policy))
        norm = validate_selection_policy({
            "pool_allowed_roles": {"pool-x": ["EXEC-E3"]},
            "cost_balance_mode": "free_first_weighted",
            "public_prior_path": " prior.json ",
        })
        self.assertTrue(evaluate_pool_role_allowed("pool-x", "EXEC-E3", norm))
        self.assertFalse(evaluate_pool_role_allowed("pool-x", None, norm))
        self.assertEqual(norm["public_prior_path"], "prior.json")

    def test_audit_rule_rejects_empty_suffix_roles(self):
        policy = {"pool_allowed_roles": {"pool-a": ["AUDIT"]}}
        for role in ("REVIEW-", "SUP-"):
            with self.subTest(role=role):
                self.assertFalse(evaluate_pool_role_allowed("pool-a", role, policy))
        for role in ("REVIEW", "SUP", "REVIEW-1", "SUP-1"):
            with self.subTest(role=role):
                self.assertTrue(evaluate_pool_role_allowed("pool-a", role, policy))

    def test_selection_result_forwards_explicit_pool_roles_and_cost_mode(self):
        candidate = _exec_candidate("pooled", "m1", "pool-a", "fam-a")
        explicit = apply_user_selection_policy(
            [candidate],
            {"pool_allowed_roles": {"pool-a": ["EXEC", "REVIEW"]},
             "cost_balance_mode": "free_first_weighted"},
            audit_roles=())
        self.assertEqual(explicit["pool_allowed_roles"], {"pool-a": ["EXEC", "REVIEW"]})
        self.assertEqual(explicit["cost_balance_mode"], "free_first_weighted")
        self.assertTrue(explicit["explicit_pool_allowed_roles"])
        self.assertTrue(explicit["explicit_cost_balance_mode"])
        explicit["pool_allowed_roles"]["pool-a"].append("SUP")
        explicit["pool_allowed_roles"]["pool-b"] = []
        self.assertEqual(explicit["pool_allowed_roles"]["pool-b"], [])

    def test_selection_result_defaults_mark_unspecified_fields_non_explicit(self):
        candidate = _exec_candidate("pooled", "m1", "pool-a", "fam-a")
        for policy in (None, {}, {"exclude_models": ["other"]}):
            with self.subTest(policy=policy):
                result = apply_user_selection_policy([candidate], policy, audit_roles=())
                self.assertEqual(result["pool_allowed_roles"], {})
                self.assertEqual(result["cost_balance_mode"], "weighted_then_cost")
                self.assertFalse(result["explicit_pool_allowed_roles"])
                self.assertFalse(result["explicit_cost_balance_mode"])

    def test_cost_balance_mode_and_selection_policy_validation(self):
        self.assertEqual(normalize_cost_balance_mode(None), "weighted_then_cost")
        for mode in VALID_COST_BALANCE_MODES:
            self.assertEqual(normalize_cost_balance_mode(mode), mode)
        for bad in ("bad", "", " weighted_then_cost", 1, True, []):
            with self.subTest(bad=bad):
                with self.assertRaises(SelectionPolicyError) as caught:
                    normalize_cost_balance_mode(bad)
                self.assertEqual(caught.exception.code, "cost_balance_mode_invalid")
        defaults = validate_selection_policy(None)
        self.assertEqual(defaults["pool_allowed_roles"], {})
        self.assertEqual(defaults["cost_balance_mode"], "weighted_then_cost")
        self.assertIsNone(defaults["public_prior_path"])
        for bad in ("", "   ", 1, []):
            with self.assertRaises(SelectionPolicyError) as caught:
                validate_selection_policy({"public_prior_path": bad})
            self.assertEqual(caught.exception.code, "public_prior_path_invalid")


class LayeredAlignmentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.global_path = self.base / "home" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def _paths(self):
        return {"global_config_path": self.global_path,
                "project_config_path": self.project_path}

    def _write_prior(self):
        prior_path = self.root / "prior.json"
        _write_json(prior_path, _prior())
        return prior_path

    def test_layered_defaults_merge_provenance_and_validation(self):
        view = load_effective_config(self.root, **self._paths())
        self.assertEqual(view["effective"]["pool_allowed_roles"], {})
        self.assertEqual(view["effective"]["cost_balance_mode"], "weighted_then_cost")
        self.assertIsNone(view["effective"]["public_prior_path"])
        self.assertIn("pool_allowed_roles", view["selection_policy"])
        self._write_prior()
        _write_json(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "public_prior_path": "prior.json",
        })
        _write_json(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "pool_allowed_roles": {"pool-a": ["EXEC"], "pool-b": ["REVIEW"]},
            "cost_balance_mode": "cost_first",
        })
        merged = load_effective_config(self.root, **self._paths())
        eff = merged["effective"]
        self.assertEqual(eff["pool_allowed_roles"],
                         {"pool-a": ["EXEC"], "pool-b": ["REVIEW"]})
        self.assertEqual(eff["cost_balance_mode"], "cost_first")
        self.assertEqual(eff["public_prior_path"], "prior.json")
        self.assertEqual(merged["provenance"]["pool_allowed_roles"], "project")
        self.assertEqual(merged["provenance"]["cost_balance_mode"], "project")
        self.assertEqual(merged["provenance"]["public_prior_path"], "global")
        loaded = load_public_prior_for_config(self.root, eff)
        self.assertEqual(loaded["prior_version"], "v1")
        for patch, code in (
            ({"pool_allowed_roles": {"pool-a": ["BAD"]}}, "pool_allowed_roles_invalid"),
            ({"cost_balance_mode": "bad"}, "cost_balance_mode_invalid"),
            ({"public_prior_path": "   "}, "public_prior_path_invalid"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(LayeredConfigError) as caught:
                    preview_config_patch(self.root, patch, **self._paths())
                self.assertEqual(caught.exception.code, code)
        preview = preview_config_patch(
            self.root, {"public_prior_path": "prior.json",
                        "pool_allowed_roles": {"pool-c": []}},
            **self._paths())
        applied = apply_config_patch(
            self.root, {"public_prior_path": "prior.json",
                        "pool_allowed_roles": {"pool-c": []}},
            expected_sha256=preview["base_sha256"], **self._paths())
        self.assertEqual(applied["effective_config"]["effective"]["pool_allowed_roles"],
                         {"pool-a": ["EXEC"], "pool-b": ["REVIEW"], "pool-c": []})
        _write_json(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "pool_allowed_roles": {"pool-a": ["EXEC"]},
        })
        with self.assertRaises(LayeredConfigError) as project_only_err:
            load_effective_config(self.root, **self._paths())
        self.assertEqual(project_only_err.exception.code,
                         "project_only_field_in_global_config")

    def test_public_prior_config_errors_mapping(self):
        _write_json(self.global_path, {"public_prior_path": "../outside.json"})
        view = load_effective_config(self.root, **self._paths())
        with self.assertRaises(LayeredConfigError) as caught:
            load_public_prior_for_config(self.root, view["effective"])
        self.assertEqual(caught.exception.code, "public_prior_path_forbidden")
        _write_json(self.global_path, {"public_prior_path": "missing.json"})
        view = load_effective_config(self.root, **self._paths())
        with self.assertRaises(LayeredConfigError) as caught:
            load_public_prior_for_config(self.root, view["effective"])
        self.assertEqual(caught.exception.code, "public_prior_unreadable")
        self.assertIsNone(load_public_prior_for_config(
            self.root, {"public_prior_path": None}))

    def test_build_config_alignment_preview(self):
        self._write_prior()
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-a": True, "pool-b": False},
            "pool_usage_weights": {"pool-a": 2.0},
            "pool_allowed_roles": {"pool-a": ["EXEC-E3", "REVIEW"]},
            "cost_balance_mode": "free_first_weighted",
            "public_prior_path": "prior.json",
            "allowed_import_roots": [],
            "pool_include_models": {"pool-a": ["m1"], "pool-b": ["m4"]},
            "pool_exclude_models": {"pool-a": ["m-drop"]},
            "model_tier_overrides": {"pool-a:m1": "tier_e2"},
            "model_credit_multipliers": {
                "pool-a:m1": 0.5, "tier_e2": 1.5, "m3": 3.0,
            },
        }
        models = [
            {"pool": "pool-a", "model_id": "m1"},
            {"pool": "pool-a", "model_id": "model-b"},
            {"pool": "pool-b", "model_id": "m3", "capability_tier": "tier_e1"},
            {"pool": "pool-b", "model_id": "m4"},
        ]
        preview = build_config_alignment_preview(
            self.root, effective, audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            models=models)
        self.assertEqual(preview["cost_balance_mode"], "free_first_weighted")
        self.assertEqual(preview["audit_roles"], ["REVIEW-1", "REVIEW-2", "SUP-1"])
        self.assertEqual(preview["roles"],
                         ["EXEC-E1", "EXEC-E2", "EXEC-E3", "REVIEW-1", "REVIEW-2", "SUP-1"])
        prior_meta = preview["public_prior"]
        self.assertTrue(prior_meta["loaded"])
        self.assertEqual(prior_meta["prior_version"], "v1")
        self.assertEqual(len(prior_meta["prior_sha256"]), 64)
        self.assertEqual(prior_meta["published_at"], "2026-12-18T00:00:00Z")
        self.assertEqual(prior_meta["source_url"], "https://example.com/prior")
        pool_a = preview["pools"]["pool-a"]
        self.assertTrue(pool_a["enabled"])
        self.assertEqual(pool_a["usage_weight"], 2.0)
        self.assertEqual(pool_a["allowed_roles"], ["EXEC-E3", "REVIEW"])
        self.assertFalse(pool_a["role_eligibility"]["EXEC-E1"])
        self.assertTrue(pool_a["role_eligibility"]["EXEC-E3"])
        self.assertTrue(pool_a["role_eligibility"]["REVIEW-1"])
        self.assertTrue(pool_a["role_eligibility"]["REVIEW-2"])
        self.assertFalse(pool_a["role_eligibility"]["SUP-1"])
        self.assertEqual(pool_a["include_models"], ["m1"])
        self.assertEqual(pool_a["exclude_models"], ["m-drop"])
        by_model = {row["model_id"]: row for row in pool_a["models"]}
        self.assertEqual(by_model["m1"]["tier"], "tier_e2")
        self.assertEqual(by_model["m1"]["effective_credit"], 0.5)
        self.assertEqual(by_model["m1"]["cost_source"], "config_pool_model")
        self.assertEqual(by_model["m1"]["cost_source_label"], "config_pool_model")
        self.assertEqual(by_model["model-b"]["tier"], "tier_e3")
        self.assertEqual(by_model["model-b"]["effective_credit"], 0.0)
        self.assertEqual(by_model["model-b"]["cost_source"], "public_prior")
        self.assertEqual(by_model["model-b"]["cost_source_label"], "public_prior")
        pool_b = preview["pools"]["pool-b"]
        self.assertFalse(pool_b["enabled"])
        self.assertEqual(pool_b["allowed_roles"], [])
        self.assertTrue(all(pool_b["role_eligibility"].values()))
        rows_b = {row["model_id"]: row for row in pool_b["models"]}
        self.assertEqual(rows_b["m3"]["tier"], "tier_e1")
        self.assertEqual(rows_b["m3"]["effective_credit"], 3.0)
        self.assertEqual(rows_b["m3"]["cost_source"], "config_model")
        self.assertIsNone(rows_b["m4"]["effective_credit"])
        self.assertIsNone(rows_b["m4"]["cost_source"])
        self.assertEqual(rows_b["m4"]["cost_source_label"], "unknown")

    def test_build_config_alignment_preview_without_models_or_prior(self):
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-a": True},
            "pool_allowed_roles": {},
            "cost_balance_mode": None,
            "public_prior_path": None,
            "pool_include_models": {"pool-a": ["m1"]},
        }
        preview = build_config_alignment_preview(self.root, effective)
        self.assertEqual(preview["cost_balance_mode"], "weighted_then_cost")
        self.assertFalse(preview["public_prior"]["loaded"])
        self.assertIsNone(preview["public_prior"]["prior_sha256"])
        pool = preview["pools"]["pool-a"]
        self.assertEqual([row["model_id"] for row in pool["models"]], ["m1"])
        self.assertEqual(pool["models"][0]["cost_source_label"], "unknown")
        view_shape = {
            "schema": "effective-layered-config/1",
            "effective": effective,
        }
        wrapped = build_config_alignment_preview(self.root, view_shape)
        self.assertEqual(wrapped["pools"]["pool-a"]["models"][0]["model_id"], "m1")

    def test_alignment_preview_preserves_model_identity_and_source_fields(self):
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-a": True},
            "pool_allowed_roles": {},
            "cost_balance_mode": "weighted_then_cost",
            "public_prior_path": None,
            "pool_include_models": {"pool-a": ["m1"]},
        }
        models = [{
            "pool": "pool-a", "model_id": "m1",
            "capability_tier": "tier_e1",
            "observed_model_id": "m1-observed",
            "origin_family": "fam-a",
            "declared_family": "fam-d",
            "model_source": "custom",
        }]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        row = preview["pools"]["pool-a"]["models"][0]
        self.assertEqual(row["observed_model_id"], "m1-observed")
        self.assertEqual(row["origin_family"], "fam-a")
        self.assertEqual(row["declared_family"], "fam-d")
        self.assertEqual(row["model_source"], "custom")
        _write_json(
            self.root / ".synodx" / "discovered-models.json",
            {"models": [{
                "pool": "pool-a", "model_id": "m2",
                "capability_tier": "tier_e2",
                "observed_model_id": "m2-observed",
                "origin_family": "fam-b",
                "declared_family": "fam-b",
                "model_source": "official",
            }]})
        discovered = build_config_alignment_preview(self.root, effective)
        rows = {row["model_id"]: row
                for row in discovered["pools"]["pool-a"]["models"]}
        self.assertEqual(rows["m2"]["observed_model_id"], "m2-observed")
        self.assertEqual(rows["m2"]["origin_family"], "fam-b")
        self.assertEqual(rows["m2"]["declared_family"], "fam-b")
        self.assertEqual(rows["m2"]["model_source"], "official")

    def test_alignment_merges_discovered_probe_tier_into_config_placeholder(self):
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-p": True},
            "pool_allowed_roles": {},
            "cost_balance_mode": "weighted_then_cost",
            "public_prior_path": None,
            "pool_include_models": {"pool-p": ["shared-model"]},
            "model_credit_multipliers": {"tier_e2": 1.5},
        }
        models = [{
            "pool": "pool-p", "model_id": "shared-model",
            "capability_tier": "tier_e2", "origin_family": "fam-p",
            "model_source": "probe",
        }]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        row = preview["pools"]["pool-p"]["models"][0]
        self.assertEqual(row["model_id"], "shared-model")
        self.assertEqual(row["tier"], "tier_e2")
        self.assertEqual(row["effective_credit"], 1.5)
        self.assertEqual(row["cost_source"], "config_tier")

    def test_alignment_runtime_pool_does_not_broadcast_probe_tier(self):
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-k": True, "pool-b": True},
            "pool_allowed_roles": {},
            "cost_balance_mode": "weighted_then_cost",
            "public_prior_path": None,
            "pool_include_models": {"pool-k": ["shared-m"], "pool-b": ["shared-m"]},
            "model_credit_multipliers": {"tier_e2": 1.5},
        }
        models = [
            {"runtime": "pool-k", "model_id": "shared-m", "capability_tier": "tier_e2"},
            {"model_id": "orphan-m", "capability_tier": "tier_e3"},
        ]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        resolved = {row["model_id"]: row
                    for row in preview["pools"]["pool-k"]["models"]}
        self.assertEqual(resolved["shared-m"]["tier"], "tier_e2")
        self.assertEqual(resolved["shared-m"]["effective_credit"], 1.5)
        self.assertEqual(resolved["shared-m"]["cost_source"], "config_tier")
        untouched = {row["model_id"]: row
                     for row in preview["pools"]["pool-b"]["models"]}
        self.assertIsNone(untouched["shared-m"]["tier"])
        self.assertIsNone(untouched["shared-m"]["effective_credit"])
        self.assertIsNone(untouched["shared-m"]["cost_source"])
        self.assertEqual(untouched["shared-m"]["cost_source_label"], "unknown")
        for pool in ("pool-k", "pool-b"):
            self.assertNotIn("orphan-m", {
                row["model_id"] for row in preview["pools"][pool]["models"]})

    def _tier_preview_config(self, **overrides):
        effective = {
            "enforce_pool_gates": True, "default_pool_enabled": True,
            "pool_gates": {"pool-p": True},
            "pool_allowed_roles": {},
            "cost_balance_mode": "weighted_then_cost",
            "public_prior_path": None,
            "allowed_import_roots": [],
        }
        effective.update(overrides)
        return effective

    def test_alignment_preview_emits_probed_tier_and_source(self):
        effective = self._tier_preview_config()
        models = [{
            "pool": "pool-p", "model_id": "probed-m",
            "capability_tier": "tier_s1",
        }]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        row = preview["pools"]["pool-p"]["models"][0]
        self.assertEqual(row["tier"], "tier_s1")
        self.assertEqual(row["probed_tier"], "tier_s1")
        self.assertEqual(row["tier_source"], "probed")

    def test_alignment_preview_public_prior_never_populates_probed_tier(self):
        _write_json(self.root / "prior.json", {
            "schema": PUBLIC_PRIOR_SCHEMA,
            "prior_version": "v1",
            "published_at": "2026-12-18T00:00:00Z",
            "source_url": "https://example.com/prior",
            "entries": {
                "pool-p:prior-m": {"prior_tier": "tier_s1"},
                "pool-p:flagged-m": {"prior_tier": "tier_s1"},
            },
        })
        effective = self._tier_preview_config(public_prior_path="prior.json")
        models = [
            {"pool": "pool-p", "model_id": "prior-m"},
            {"pool": "pool-p", "model_id": "flagged-m",
             "tier": "tier_s1", "tier_source": "public_prior"},
        ]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        rows = {row["model_id"]: row
                for row in preview["pools"]["pool-p"]["models"]}
        for model_id in ("prior-m", "flagged-m"):
            with self.subTest(model_id=model_id):
                self.assertEqual(rows[model_id]["tier"], "tier_s1")
                self.assertIsNone(rows[model_id]["probed_tier"])
                self.assertEqual(rows[model_id]["tier_source"], "public_prior")

    def test_alignment_preview_override_tier_source_keeps_raw_probe(self):
        effective = self._tier_preview_config(
            model_tier_overrides={
                "pool-p:override-m": "tier_e3",
                "pool-p:no-probe-m": "tier_e2",
            })
        models = [
            {"pool": "pool-p", "model_id": "override-m",
             "capability_tier": "tier_s1"},
            {"pool": "pool-p", "model_id": "no-probe-m"},
        ]
        preview = build_config_alignment_preview(self.root, effective, models=models)
        rows = {row["model_id"]: row
                for row in preview["pools"]["pool-p"]["models"]}
        self.assertEqual(rows["override-m"]["tier"], "tier_e3")
        self.assertEqual(rows["override-m"]["probed_tier"], "tier_s1")
        self.assertEqual(rows["override-m"]["tier_source"], "override")
        self.assertEqual(rows["no-probe-m"]["tier"], "tier_e2")
        self.assertIsNone(rows["no-probe-m"]["probed_tier"])
        self.assertEqual(rows["no-probe-m"]["tier_source"], "override")

    def test_alignment_preview_explicit_empty_probed_tier_not_backfilled(self):
        item = {
            "pool": "pool-p", "model_id": "m",
            "capability_tier": "tier_s1", "probed_tier": None,
            "tier_source": "public_prior",
        }
        for prior_tier, expected_source in ((None, None), ("tier_s1", "public_prior")):
            with self.subTest(prior_tier=prior_tier):
                entries = ({"pool-p:m": {"prior_tier": prior_tier}}
                           if prior_tier is not None
                           else {"pool-p:other": {"prior_tier": "tier_s1"}})
                _write_json(self.root / "prior.json", {
                    "schema": PUBLIC_PRIOR_SCHEMA,
                    "prior_version": "v1",
                    "published_at": "2026-12-18T00:00:00Z",
                    "source_url": "https://example.com/prior",
                    "entries": entries,
                })
                effective = self._tier_preview_config(public_prior_path="prior.json")
                preview = build_config_alignment_preview(
                    self.root, effective, models=[dict(item)])
                row = preview["pools"]["pool-p"]["models"][0]
                self.assertIsNone(row["probed_tier"])
                self.assertNotEqual(row["tier_source"], "probed")
                self.assertEqual(row["tier_source"], expected_source)
        effective = self._tier_preview_config()
        preview = build_config_alignment_preview(self.root, effective, models=[{
            "pool": "pool-p", "model_id": "m",
            "capability_tier": "tier_s1", "probed_tier": None,
        }])
        row = preview["pools"]["pool-p"]["models"][0]
        self.assertIsNone(row["probed_tier"])


class PreviewAllocationPolicyForwardingTests(unittest.TestCase):
    """preview_config_patch -> attach_preview_allocation forwards both policy fields."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.global_path = self.base / "home" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def _preview(self, patch, candidates):
        return preview_config_patch(
            self.root, patch, candidates=candidates,
            exec_roles=("EXEC-E1",), audit_roles=(),
            global_config_path=self.global_path, project_config_path=self.project_path)

    def test_preview_enforces_pool_allowed_roles_for_exec_assignments(self):
        candidates = [
            _exec_candidate("restricted", "restricted-m", "pool-restricted", "fam-r", 0.0),
            _exec_candidate("open", "open-m", "pool-open", "fam-o", 0.5),
        ]
        preview = self._preview(
            {"pool_allowed_roles": {"pool-restricted": ["EXEC-E3"]}}, candidates)
        result = preview["allocation_preview"]
        self.assertTrue(result["ok"], result)
        seat = result["allocation"]["exec_assignments"]["EXEC-E1"]
        self.assertEqual(seat["backend_pool_id"], "pool-open")
        self.assertEqual(seat["model_id"], "open-m")

    def test_preview_enforces_free_first_weighted_over_pool_pressure(self):
        candidates = [
            _exec_candidate("free", "free-m", "pool-high", "fam-f", 0.0),
            _exec_candidate("paid", "paid-m", "pool-low", "fam-p", 0.5),
        ]
        preview = self._preview(
            {"cost_balance_mode": "free_first_weighted",
             "pool_usage_weights": {"pool-high": 1.0, "pool-low": 4.0}},
            candidates)
        result = preview["allocation_preview"]
        self.assertTrue(result["ok"], result)
        seat = result["allocation"]["exec_assignments"]["EXEC-E1"]
        self.assertEqual(seat["model_id"], "free-m")
        self.assertEqual(seat["backend_pool_id"], "pool-high")

    def _formal_select(self, preview, *, models, executors, exec_roles, audit_roles, quota):
        return select_seats(
            self.root, models=models, selection_policy=preview["next_selection_policy"],
            executors=executors, exec_roles=exec_roles, audit_roles=audit_roles,
            now_ts=1000, quota_evidence=quota,
            evidence_policy=preview["next_effective"]["capability_evidence_policy"],
            enforce_exec_le_audit_default=True, ondemand_probe=False)

    def test_preview_and_dispatch_agree_on_family_keep_per_tier(self):
        models = [
            {"pool": "pool-judge", "model_id": "judge-1",
             "origin_family": "fam-judge", "capability_tier": "tier_e1"},
            {"pool": "pool-judge", "model_id": "judge-2",
             "origin_family": "fam-judge", "capability_tier": "tier_e1"},
        ]
        for model in models:
            record_evidence(
                self.root, pool=model["pool"], model=model["model_id"],
                evidence_tier="verified_isolated_write", now_ts=1000, ttl_seconds=3600)
        executors = [{"pool": "pool-judge", "model_id": model["model_id"],
                      "modes": ["work"]} for model in models]
        quota = {(model["pool"], model["model_id"]): {
            "quota_exhausted": False, "credit_multiplier": 0.2} for model in models}
        candidates = [
            _exec_candidate("judge-1", "judge-1", "pool-judge", "fam-judge", 0.2),
            _exec_candidate("judge-2", "judge-2", "pool-judge", "fam-judge", 0.2),
        ]
        for mode in ("free_first_weighted", "cost_first"):
            with self.subTest(mode=mode):
                preview = self._preview(
                    {"cost_balance_mode": mode,
                     "capability_evidence_policy": {"family_keep_per_tier": 1}},
                    candidates)
                result = preview["allocation_preview"]
                self.assertTrue(result["ok"], result)
                seat = result["allocation"]["exec_assignments"]["EXEC-E1"]
                self.assertEqual(seat["model_id"], "judge-1")
                formal = self._formal_select(
                    preview, models=models, executors=executors,
                    exec_roles=("EXEC-E1",), audit_roles=(), quota=quota)
                self.assertTrue(formal["ok"], formal)
                self.assertEqual(formal["exec_seats"][0]["model"], seat["model_id"])

    def test_preview_and_dispatch_agree_on_exec_le_audit_enforcement(self):
        exec_model = {"pool": "pool-exec", "model_id": "exec-m",
                      "origin_family": "fam-exec", "capability_tier": "tier_e1"}
        audit_model = {"pool": "pool-audit", "model_id": "audit-m",
                       "origin_family": "fam-audit", "capability_tier": "tier_s"}
        record_evidence(
            self.root, pool="pool-exec", model="exec-m",
            evidence_tier="verified_isolated_write", now_ts=1000, ttl_seconds=3600)
        record_evidence(
            self.root, pool="pool-audit", model="audit-m",
            evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=3600)
        models = [exec_model, audit_model]
        executors = [
            {"pool": "pool-exec", "model_id": "exec-m", "modes": ["work"]},
            {"pool": "pool-audit", "model_id": "audit-m",
             "modes": ["ask"], "declared_readonly": True},
        ]
        quota = {
            ("pool-exec", "exec-m"): {"quota_exhausted": False, "credit_multiplier": 0.2},
            ("pool-audit", "audit-m"): {"quota_exhausted": False, "credit_multiplier": 0.3},
        }
        candidates = [
            _exec_candidate("exec", "exec-m", "pool-exec", "fam-exec", 0.2),
            _audit_candidate("audit", "audit-m", "pool-audit", "fam-audit"),
        ]
        for mode in ("free_first_weighted", "cost_first"):
            with self.subTest(mode=mode):
                base = {"cost_balance_mode": mode,
                        "audit_role_min_tiers": {"REVIEW": "tier_s", "SUP": "tier_s"}}
                preview = preview_config_patch(
                    self.root, base, candidates=candidates,
                    exec_roles=("EXEC-E1",), audit_roles=("REVIEW",),
                    global_config_path=self.global_path, project_config_path=self.project_path)
                result = preview["allocation_preview"]
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["hold_reason"], "exec_exceeds_audit")
                formal = self._formal_select(
                    preview, models=models, executors=executors,
                    exec_roles=("EXEC-E1",), audit_roles=("REVIEW",), quota=quota)
                self.assertFalse(formal["ok"], formal)
                self.assertEqual(formal["hold"]["code"], result["hold_reason"])
                allowed_patch = {
                    **base,
                    "capability_evidence_policy": {"enforce_exec_le_audit": False}}
                allowed = preview_config_patch(
                    self.root, allowed_patch, candidates=candidates,
                    exec_roles=("EXEC-E1",), audit_roles=("REVIEW",),
                    global_config_path=self.global_path, project_config_path=self.project_path)
                allowed_result = allowed["allocation_preview"]
                self.assertTrue(allowed_result["ok"], allowed_result)
                seat = allowed_result["allocation"]["exec_assignments"]["EXEC-E1"]
                formal_allowed = self._formal_select(
                    allowed, models=models, executors=executors,
                    exec_roles=("EXEC-E1",), audit_roles=("REVIEW",), quota=quota)
                self.assertTrue(formal_allowed["ok"], formal_allowed)
                self.assertEqual(formal_allowed["exec_seats"][0]["model"], seat["model_id"])


class PoolModelTierOverridePrecedenceTests(unittest.TestCase):
    """Pool-scoped override (``pool:model``) outranks the model-wide override.

    Both ``apply_user_selection_policy`` (selection) and
    ``attach_preview_allocation`` (preview allocation) must agree with
    ``derive_tier(..., pool=pool)`` and ``build_config_alignment_preview``.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.global_path = self.base / "home" / "user-config.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    @staticmethod
    def _candidate():
        return _exec_candidate("pooled", "m", "p", "fam-p")

    def _selected_tier(self, overrides):
        selected = apply_user_selection_policy(
            [self._candidate()], {"model_tier_overrides": overrides},
            audit_roles=())["selected_profiles"]
        self.assertEqual(len(selected), 1)
        return selected[0]

    def _preview_allocation(self, overrides):
        preview = preview_config_patch(
            self.root, {"model_tier_overrides": overrides},
            global_config_path=self.global_path, project_config_path=self.project_path)
        return attach_preview_allocation(
            preview, [self._candidate()], exec_roles=("EXEC-E1",),
            audit_roles=())["allocation_preview"]

    def test_pool_override_downranks_model_override_and_blocks_exec_e1(self):
        overrides = {"m": "tier_e1", "p:m": "tier_e3"}
        selected = self._selected_tier(overrides)
        self.assertEqual(selected["tier"], "tier_e3")
        self.assertEqual(selected["capability_tier"], "tier_e3")
        result = self._preview_allocation(overrides)
        assignments = (result["allocation"] or {}).get("exec_assignments", {})
        self.assertNotIn("EXEC-E1", assignments)

    def test_pool_override_upranks_model_override_and_allows_exec_e1(self):
        overrides = {"m": "tier_e3", "p:m": "tier_e1"}
        selected = self._selected_tier(overrides)
        self.assertEqual(selected["tier"], "tier_e1")
        self.assertEqual(selected["capability_tier"], "tier_e1")
        result = self._preview_allocation(overrides)
        self.assertTrue(result["ok"], result)
        seat = result["allocation"]["exec_assignments"]["EXEC-E1"]
        self.assertEqual(seat["model_id"], "m")
        self.assertEqual(seat["backend_pool_id"], "p")


class CompatibilityAndGuardrailTests(unittest.TestCase):
    def test_protected_constants_and_legacy_policy_defaults(self):
        self.assertEqual(MODEL_LIST_FIELDS, (
            "include_models", "exclude_models", "exclude_model_prefixes",
            "include_families", "exclude_families"))
        self.assertEqual(MODEL_DICT_FIELDS, (
            "model_tier_overrides", "pool_include_models", "pool_exclude_models",
            "pool_preferred_models", "role_model_bindings"))
        self.assertEqual(_PRUNE_DELTA_DICT_FIELDS, (
            "pool_gates", "pool_usage_weights", "pool_concurrency_limits",
            "model_credit_multipliers", "model_tier_overrides", "pool_preferred_models"))
        self.assertEqual(_GOVERNANCE_DIGEST_KEYS, (
            "pool_gates", "default_pool_enabled", "enforce_pool_gates",
            "quorum_min_reviewers", "quorum_min_supervisors",
            "allowed_audit_granularities", "allow_manual_audit_receipts",
            "audit_role_min_tiers"))
        legacy = _base_config()
        for key in ("pool_allowed_roles", "cost_balance_mode", "public_prior_path"):
            legacy.pop(key)
        policy = build_selection_policy_from_effective_config(legacy)
        self.assertEqual(policy["pool_allowed_roles"], {})
        self.assertEqual(policy["cost_balance_mode"], "weighted_then_cost")
        self.assertIsNone(policy["public_prior_path"])
        self.assertEqual(policy["include_models"], [])
        with self.assertRaises(KeyError):
            build_selection_policy_from_effective_config({"include_models": []})

    def test_kernel_module_imports_and_function_sizes(self):
        kernel_files = [
            "synodx/policy/routing/cost_quota_policy.py", "synodx/policy/routing/cost_routing_policy.py",
            "synodx/runtime/evidence/capability_evidence_tiers.py", "synodx/policy/routing/user_selection_policy.py",
            "synodx/policy/config/model_selection_config_helper.py",
            "synodx/policy/config/layered_config_manager.py",
            "tests/test_cost_prior_and_policy_foundation.py",
        ]
        brand_terms = ("codex", "claude", "gemini", "qwen", "minimax", "deepseek",
                       "openai", "gpt")
        quota_tree = None
        for rel in kernel_files:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            if rel.startswith("synodx/"):
                lower = source.lower()
                for term in brand_terms:
                    self.assertNotIn(term, lower, f"{rel} contains brand term {term}")
            tree = ast.parse(source)
            if rel.endswith("cost_quota_policy.py"):
                quota_tree = tree
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    lines = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(
                        lines, 100, f"{rel}:{node.name} has {lines} physical lines")
        self.assertIsNotNone(quota_tree)
        for node in ast.walk(quota_tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertFalse((node.module or "").startswith("synodx"))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("synodx"))
        for name in (
                "VALID_COST_BALANCE_MODES", "DEFAULT_COST_BALANCE_MODE",
                "free_first_cost_bucket", "PUBLIC_PRIOR_SCHEMA", "normalize_public_prior",
                "load_public_prior", "resolve_public_prior_entry", "resolve_model_pricing"):
            module = __import__("synodx.policy.routing.cost_quota_policy", fromlist=[name])
            self.assertTrue(hasattr(module, name))


class CostFourStateSingleExitTests(unittest.TestCase):
    """cost_four_state_and_task_usage_contract@1.3 single exit and prior precedence."""

    ZERO_ENTRY = {
        "input_per_1m_usd": 0.0,
        "cached_input_per_1m_usd": 0.0,
        "output_per_1m_usd": 0.0,
        "reasoning_per_1m_usd": 0.0,
    }
    PAID_ENTRY = {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}

    def _reported(self, **overrides) -> dict:
        usage = {
            "usage_source": "runtime_reported",
            "input_tokens": 1_000_000,
            "output_tokens": 500_000,
            "total_tokens": 1_500_000,
        }
        usage.update(overrides)
        return usage

    def test_estimate_usage_cost_zero_pricing_dual_layer(self):
        zero_table = {"pool-free:model-free": dict(self.ZERO_ENTRY)}
        priced = estimate_usage_cost(
            self._reported(), "pool-free:model-free", zero_table)
        self.assertEqual(priced["cost_source"], "pricing_table")
        self.assertEqual(priced["cost_usd"], 0.0)
        self.assertEqual(priced["usage_source"], "runtime_reported")
        for usage in (
            unknown_usage(),
            {"usage_source": "unknown", "input_tokens": None,
             "output_tokens": None},
        ):
            with self.subTest(usage=usage):
                default_est = estimate_usage_cost(
                    usage, "pool-free:model-free", zero_table)
                self.assertEqual(default_est["cost_source"], "unknown")
                self.assertIsNone(default_est["cost_usd"])
                self.assertEqual(default_est["usage_source"], "unknown")
                explicit_false = estimate_usage_cost(
                    usage, "pool-free:model-free", zero_table,
                    allow_free_tier_policy=False)
                self.assertEqual(explicit_false, default_est)
                est = estimate_usage_cost(
                    usage, "pool-free:model-free", zero_table,
                    allow_free_tier_policy=True)
                self.assertEqual(est["cost_source"], "free_tier_policy")
                self.assertEqual(est["cost_usd"], 0.0)
                self.assertEqual(est["usage_source"], "unknown")
        missing_split = estimate_usage_cost(
            self._reported(input_tokens=None, output_tokens=None,
                           total_tokens=None),
            "pool-free:model-free", zero_table)
        self.assertEqual(missing_split["cost_source"], "unknown")
        self.assertIsNone(missing_split["cost_usd"])
        self.assertEqual(missing_split["usage_source"], "runtime_reported")
        missing_split_free = estimate_usage_cost(
            self._reported(input_tokens=None, output_tokens=None,
                           total_tokens=None),
            "pool-free:model-free", zero_table, allow_free_tier_policy=True)
        self.assertEqual(missing_split_free["cost_source"], "free_tier_policy")
        self.assertEqual(missing_split_free["cost_usd"], 0.0)
        self.assertEqual(missing_split_free["usage_source"], "runtime_reported")
        total_only = self._reported(
            input_tokens=None, output_tokens=None, total_tokens=1_500_000)
        unsplit = estimate_usage_cost(
            total_only, "pool-free:model-free", zero_table)
        self.assertEqual(unsplit["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(unsplit["cost_usd"])
        promoted = estimate_usage_cost(
            total_only, "pool-free:model-free", zero_table,
            allow_free_tier_policy=True)
        self.assertEqual(promoted["cost_source"], "free_tier_policy")
        self.assertEqual(promoted["cost_usd"], 0.0)
        self.assertEqual(promoted["usage_source"], "runtime_reported")

    def test_estimate_usage_cost_unsplit_and_single_sided_missing(self):
        paid_table = {"pool-paid:model-paid": dict(self.PAID_ENTRY)}
        unsplit = estimate_usage_cost(
            self._reported(input_tokens=None, output_tokens=None,
                           total_tokens=1_500_000),
            "pool-paid:model-paid", paid_table)
        self.assertEqual(unsplit["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(unsplit["cost_usd"])
        self.assertEqual(unsplit["usage_source"], "runtime_reported")
        for field in ("input_tokens", "output_tokens"):
            with self.subTest(missing=field):
                partial = estimate_usage_cost(
                    self._reported(**{field: None, "total_tokens": None}),
                    "pool-paid:model-paid", paid_table)
                self.assertEqual(partial["cost_source"], "unknown")
                self.assertIsNone(partial["cost_usd"])

    def test_resolve_effective_record_cost_prior_promotion(self):
        free_prior = {"entries": {"pool-free:model-free": {"free_tier": True}}}
        free_rec = {
            "pool": "pool-free", "model": "model-free",
            "token_usage": self._reported(),
        }
        promoted = resolve_effective_record_cost(free_rec, prior=free_prior)
        self.assertEqual(promoted["cost_source"], "public_prior_pricing")
        self.assertEqual(promoted["cost_usd"], 0.0)
        self.assertEqual(promoted["usage_source"], "runtime_reported")
        paid_prior = {"entries": {"pool-paid:model-paid": {
            "pricing": dict(self.PAID_ENTRY),
        }}}
        paid_rec = {
            "pool": "pool-paid", "model": "model-paid",
            "token_usage": self._reported(),
        }
        paid = resolve_effective_record_cost(paid_rec, prior=paid_prior)
        self.assertEqual(paid["cost_source"], "public_prior_pricing")
        self.assertEqual(paid["cost_usd"], 2.0)
        free_unknown = resolve_effective_record_cost(
            {**free_rec, "token_usage": unknown_usage()}, prior=free_prior)
        self.assertEqual(free_unknown["cost_source"], "free_tier_policy")
        self.assertEqual(free_unknown["cost_usd"], 0.0)
        self.assertEqual(free_unknown["usage_source"], "unknown")

    def test_pricing_table_overrides_free_tier_prior_and_rejects_conflict(self):
        free_prior = {"entries": {"pool-free:model-free": {"free_tier": True}}}
        rec = {
            "pool": "pool-free", "model": "model-free",
            "token_usage": self._reported(),
        }
        overridden = resolve_effective_record_cost(
            rec, pricing_table={"pool-free:model-free": dict(self.PAID_ENTRY)},
            prior=free_prior)
        self.assertEqual(overridden["cost_source"], "pricing_table")
        self.assertEqual(overridden["cost_usd"], 2.0)
        conflict = {"entries": {"pool-free:model-free": {
            "free_tier": True, "pricing": dict(self.PAID_ENTRY),
        }}}
        with self.assertRaises(CostQuotaPolicyError) as raised:
            normalize_public_prior(dict(_prior(), entries=conflict["entries"]))
        self.assertEqual(raised.exception.code, "public_prior_free_tier_conflict")
        rejected = resolve_effective_record_cost(rec, prior=conflict)
        self.assertEqual(rejected["cost_source"], "unknown")
        self.assertIsNone(rejected["cost_usd"])

    def test_zero_credit_alone_and_invalid_legacy_estimate_fail_closed(self):
        credit_prior = {"entries": {"pool-free:model-free": {
            "credit_multiplier": 0.0,
        }}}
        rec = {
            "pool": "pool-free", "model": "model-free",
            "token_usage": self._reported(), "credit_multiplier": 0.0,
        }
        credit_only = resolve_effective_record_cost(rec, prior=credit_prior)
        self.assertEqual(credit_only["cost_source"], "unknown")
        self.assertIsNone(credit_only["cost_usd"])
        paid_base = {
            "pool": "pool-paid", "model": "model-paid",
            "token_usage": self._reported(),
        }
        pricing = {"pool-paid:model-paid": dict(self.PAID_ENTRY)}
        for bad in (
            {"cost_source": "unknown", "cost_usd": 0},
            {"cost_source": "pricing_table", "usage_source": "unknown",
             "cost_usd": 0.1},
            {"schema": "wrong/1", "cost_source": "free_tier_policy",
             "usage_source": "runtime_reported", "cost_usd": 0.0},
        ):
            with self.subTest(bad=bad):
                recomputed = resolve_effective_record_cost(
                    {**paid_base, "cost_estimate": bad}, pricing_table=pricing)
                self.assertEqual(recomputed["cost_source"], "pricing_table")
                self.assertEqual(recomputed["cost_usd"], 2.0)

    def test_poisoned_priced_estimate_without_split_tokens_is_rejected(self):
        free_prior = {"entries": {"pool-free:model-free": {"free_tier": True}}}
        poisoned = {
            "schema": "cost-estimate/1",
            "usage_source": "runtime_reported",
            "cost_source": "public_prior_pricing",
            "cost_usd": 0.0,
        }
        total_only = {
            "usage_source": "runtime_reported",
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": 500,
        }
        record = {
            "pool": "pool-free", "model": "model-free",
            "cost_estimate": poisoned, "token_usage": total_only,
        }
        resolved = resolve_effective_record_cost(record, prior=free_prior)
        self.assertEqual(resolved["cost_source"], "free_tier_policy")
        self.assertEqual(resolved["cost_usd"], 0.0)
        self.assertEqual(resolved["usage_source"], "runtime_reported")
        paid = resolve_effective_record_cost(
            record, pricing_table={"pool-free:model-free": dict(self.PAID_ENTRY)})
        self.assertEqual(paid["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(paid["cost_usd"])
        split_record = {
            **record,
            "token_usage": self._reported(),
        }
        kept = resolve_effective_record_cost(split_record, prior=free_prior)
        self.assertEqual(kept["cost_source"], "public_prior_pricing")
        self.assertEqual(kept["cost_usd"], 0.0)


class PricingCatalogAndMergeTests(unittest.TestCase):
    def _catalog_doc(self) -> dict:
        return {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": "2026-12-23",
            "currency": "USD",
            "updated_at": "2026-12-23T00:00:00Z",
            "notes": " local catalog ",
            "entries": {
                "model-x": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0},
                "pool-a:model-x": {"input_per_1m_usd": 0.5, "output_per_1m_usd": 1.5},
                "pool-b:*": {"input_per_1m_usd": 0.25, "output_per_1m_usd": 0.75},
            },
        }

    def test_load_and_normalize_pricing_catalog_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            root = tmp_root / "project"
            root.mkdir()
            cat_path = root / "pricing-catalog.json"
            raw_bytes = json.dumps(self._catalog_doc()).encode("utf-8")
            cat_path.write_bytes(raw_bytes)
            loaded = load_pricing_catalog(root, "pricing-catalog.json")
            self.assertEqual(loaded["schema"], PRICING_CATALOG_SCHEMA)
            self.assertEqual(loaded["catalog_sha256"], hashlib.sha256(raw_bytes).hexdigest())
            self.assertEqual(loaded["resolved_path"], str(cat_path.resolve()))
            self.assertIn("pool-a:model-x", loaded["entries"])

            for blank_path in ("", "   "):
                with self.assertRaises(CostQuotaPolicyError) as bad_path:
                    load_pricing_catalog(root, blank_path)
                self.assertEqual(bad_path.exception.code, "pricing_catalog_path_invalid")

            with self.assertRaises(CostQuotaPolicyError) as missing:
                load_pricing_catalog(root, "missing-catalog.json")
            self.assertEqual(missing.exception.code, "pricing_catalog_unreadable")

            outside = tmp_root / "outside.json"
            outside.write_text(json.dumps(self._catalog_doc()), encoding="utf-8")
            with self.assertRaises(CostQuotaPolicyError) as esc:
                load_pricing_catalog(root, outside)
            self.assertEqual(esc.exception.code, "pricing_catalog_path_forbidden")

            dup_path = root / "dup.json"
            dup_path.write_text(
                '{"schema":"pricing-catalog/1","catalog_version":"v1",'
                '"entries":{"m":{"input_per_1m_usd":1,"output_per_1m_usd":2},'
                '"m":{"input_per_1m_usd":2,"output_per_1m_usd":3}}}',
                encoding="utf-8",
            )
            with self.assertRaises(CostQuotaPolicyError) as dup:
                load_pricing_catalog(root, dup_path)
            self.assertEqual(dup.exception.code, "pricing_catalog_invalid")

        for bad_doc, expected_code in (
            ({**self._catalog_doc(), "currency": "EUR"}, "pricing_catalog_currency_unsupported"),
            ({**self._catalog_doc(), "extra_top_key": 1}, "pricing_catalog_invalid"),
            ({**self._catalog_doc(), "entries": {"m": {"input_per_1m_usd": 1.0}}}, "model_pricing_invalid"),
            ({**self._catalog_doc(), "entries": {"m": {"input_per_1m_usd": -1.0, "output_per_1m_usd": 2.0}}}, "model_pricing_invalid"),
            ({**self._catalog_doc(), "entries": {"m": {"input_per_1m_usd": True, "output_per_1m_usd": 2.0}}}, "model_pricing_invalid"),
        ):
            with self.subTest(expected_code=expected_code, bad_doc=bad_doc):
                with self.assertRaises(CostQuotaPolicyError) as raised:
                    normalize_pricing_catalog(bad_doc)
                self.assertEqual(raised.exception.code, expected_code)

    def test_merge_pricing_tables_validates_and_applies_precedence(self):
        bare = {"m-1": {"input_per_1m_usd": 10.0, "output_per_1m_usd": 20.0}}
        catalog = self._catalog_doc()
        policy = {
            "schema": COST_QUOTA_POLICY_SCHEMA,
            "model_pricing_table": {
                "model-x": {"input_per_1m_usd": 9.0, "output_per_1m_usd": 18.0},
                "m-policy": {"input_per_1m_usd": 3.0, "output_per_1m_usd": 6.0},
            },
        }
        merged = merge_pricing_tables(policy, catalog, bare)
        self.assertEqual(merged["model-x"]["input_per_1m_usd"], 9.0)
        self.assertEqual(merged["pool-a:model-x"]["input_per_1m_usd"], 0.5)
        self.assertEqual(merged["m-1"]["input_per_1m_usd"], 10.0)
        self.assertEqual(merged["m-policy"]["input_per_1m_usd"], 3.0)

        with self.assertRaises(CostQuotaPolicyError) as bad_merge:
            merge_pricing_tables(
                bare,
                {**catalog, "currency": "JPY"},
            )
        self.assertEqual(bad_merge.exception.code, "pricing_catalog_currency_unsupported")

    def test_resolve_model_pricing_precedence_corrupt_stop_and_prior_flag(self):
        table = {
            "pool-a:model-x": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0},
            "pool-a:*": {"input_per_1m_usd": 3.0, "output_per_1m_usd": 4.0},
            "model-x": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 6.0},
        }
        prior = {"entries": {
            "model-y": {"free_tier": True},
            "pool-other:model-z": {"pricing": {"input_per_1m_usd": 7.0, "output_per_1m_usd": 8.0}},
        }}
        self.assertEqual(resolve_model_pricing(table, "model-x", pool="pool-a", prior=prior)[0]["input_per_1m_usd"], 1.0)
        self.assertEqual(resolve_model_pricing(table, "other", pool="pool-a", prior=prior)[0]["input_per_1m_usd"], 3.0)
        self.assertEqual(resolve_model_pricing(table, "model-x", pool="pool-other", prior=prior)[0]["input_per_1m_usd"], 5.0)
        self.assertEqual(resolve_model_pricing(table, "model-z", pool="pool-other", prior=prior)[1], "public_prior_pricing")

        pool_vs_bare = {
            "pool-a:*": {"input_per_1m_usd": 3.0, "output_per_1m_usd": 6.0},
            "shared-model": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 10.0},
        }
        resolved_pool_star, source_pool_star = resolve_model_pricing(
            pool_vs_bare, "shared-model", pool="pool-a"
        )
        self.assertEqual(source_pool_star, "pricing_table")
        self.assertEqual(resolved_pool_star["input_per_1m_usd"], 3.0)
        self.assertEqual(resolved_pool_star["output_per_1m_usd"], 6.0)

        corrupt_table = {"pool-a:model-x": {"input_per_1m_usd": -1.0, "output_per_1m_usd": 2.0}, "model-x": {"input_per_1m_usd": 5.0, "output_per_1m_usd": 6.0}}
        self.assertEqual(resolve_model_pricing(corrupt_table, "model-x", pool="pool-a", prior=prior), (None, "unknown"))
        self.assertEqual(resolve_model_pricing({}, "model-y", pool="pool-free", prior=prior, allow_prior_fallback=False), (None, "unknown"))

    def test_end_to_end_catalog_cost_breakdown_and_no_catalog_unknown(self):
        usage = {
            "schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
            "input_tokens": 1_000_000, "cached_input_tokens": 0,
            "output_tokens": 500_000, "reasoning_tokens": 0, "total_tokens": 1_500_000,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "pricing-catalog.json", self._catalog_doc())
            catalog = load_pricing_catalog(root, "pricing-catalog.json")
            rec = {"pool": "pool-a", "model": "model-x", "token_usage": usage}
            priced = resolve_effective_record_cost(rec, pricing_table=catalog)
            self.assertEqual(priced["cost_source"], "pricing_table")
            self.assertAlmostEqual(priced["cost_usd"], 1.25)
            bd = summarize_cost_breakdown([priced])
            self.assertEqual(bd["priced_count"], 1)
            self.assertAlmostEqual(bd["known_cost_usd"], 1.25)

            unpriced = resolve_effective_record_cost(rec, pricing_table=None)
            self.assertEqual(unpriced["cost_source"], "unknown")
            self.assertIsNone(unpriced["cost_usd"])
            bd_unknown = summarize_cost_breakdown([unpriced])
            self.assertEqual(bd_unknown["priced_count"], 0)
            self.assertIsNone(bd_unknown["known_cost_usd"])


if __name__ == "__main__":
    unittest.main()
