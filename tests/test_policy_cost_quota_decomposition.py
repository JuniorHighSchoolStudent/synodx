"""WP-P3S5-1: cost_quota_policy 物理子包拆解的闭包与行为等价契约。"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.runtime.evidence import capability_evidence_tiers
from synodx.policy.routing import cost_quota_policy as facade
from synodx.policy.routing import cost_pricing_catalog as pricing_catalog, cost_public_prior as public_prior, cost_quota_primitives as primitives, cost_record_summary as record_summary, cost_usage_estimator as usage_estimator

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "synodx/policy/routing/cost_quota_policy.py"
SUBMODULE_PATHS = {
    "cost_quota_primitives.py": REPO_ROOT / "synodx/policy/routing/cost_quota_primitives.py",
    "cost_public_prior.py": REPO_ROOT / "synodx/policy/routing/cost_public_prior.py",
    "cost_pricing_catalog.py": REPO_ROOT / "synodx/policy/routing/cost_pricing_catalog.py",
    "cost_usage_estimator.py": REPO_ROOT / "synodx/policy/routing/cost_usage_estimator.py",
    "cost_record_summary.py": REPO_ROOT / "synodx/policy/routing/cost_record_summary.py",
}
MODULE_CAP = 380
FACADE_CAP = 240
FUNC_CAP = 100
BRAND_TERMS = (
    "codex", "claude", "gemini", "qwen", "minimax", "deepseek", "openai", "gpt",
)

SYMBOL_OWNERS = {
    primitives: (
        "_tier_ssot", "ALL_TIERS", "CURRENT_TIER_TAXONOMY_VERSION",
        "normalize_capability_tier", "parse_tier_taxonomy_version",
        "resolve_item_taxonomy_version", "COST_QUOTA_POLICY_SCHEMA",
        "COST_ESTIMATE_SCHEMA", "PUBLIC_PRIOR_SCHEMA", "PRICING_CATALOG_SCHEMA",
        "PRICING_CATALOG_FILENAME", "VALID_COST_BALANCE_MODES",
        "DEFAULT_COST_BALANCE_MODE", "_PUBLIC_PRIOR_ENTRY_KEYS",
        "_PRICING_CATALOG_TOP_KEYS", "_CATALOG_META_KEYS", "_PRICING_KEYS",
        "_POOL_POLICY_KEYS", "_VALID_PERIOD_UNITS", "_STATUS_RANK",
        "CostQuotaPolicyError", "_is_finite_number", "_normalize_price",
        "_normalize_pricing_entry", "_normalize_pool_entry",
        "_normalize_named_table", "normalize_cost_quota_policy",
        "_quota_status_payload", "evaluate_pool_quota_status",
        "free_first_cost_bucket", "_normalize_named_key",
    ),
    public_prior: (
        "_normalize_public_prior_key", "_normalize_benchmark_scores",
        "_parse_prior_taxonomy_version", "_normalize_prior_tier",
        "_normalize_public_prior_entry", "normalize_public_prior",
        "_path_within", "_allowed_prior_roots", "_reject_duplicate_json_keys",
        "load_public_prior", "_public_prior_entries",
        "_resolved_entry_with_canonical_tier", "resolve_public_prior_entry",
    ),
    pricing_catalog: (
        "normalize_pricing_catalog", "_catalog_core",
        "_looks_like_pricing_catalog", "_looks_like_policy",
        "load_pricing_catalog", "_bare_pricing_table", "_table_from_source",
        "merge_pricing_tables", "_prior_entry_has_free_tier_conflict",
        "_resolve_prior_pricing", "_lookup_pricing_candidates",
        "resolve_model_pricing",
    ),
    usage_estimator: (
        "_token_count", "_unknown_estimate", "_lookup_pricing",
        "_is_zero_pricing_entry", "_inclusion_state",
        "derive_usage_total_tokens", "_usage_side_usd", "_usage_total_usd",
        "_unsplit_or_unknown_estimate", "estimate_usage_cost",
    ),
    record_summary: (
        "_cost_estimate_state", "_validated_existing_cost_estimate",
        "_record_model_key", "_existing_estimate_consistent",
        "resolve_effective_record_cost", "summarize_cost_estimates",
        "_breakdown_cost_estimate", "_add_valid_credit",
        "summarize_cost_breakdown",
    ),
}

EXPECTED_SYMBOL_COUNT = 75


def _ast_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class PhysicalBudgetAndDoorTests(unittest.TestCase):
    def test_module_and_function_line_caps(self):
        lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), FACADE_CAP, "cost_quota_policy.py")
        for node in ast.walk(_ast_tree(FACADE_PATH)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, FUNC_CAP)
        for name, path in SUBMODULE_PATHS.items():
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), MODULE_CAP, name)
            for node in ast.walk(_ast_tree(path)):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(span, FUNC_CAP, f"{name}:{node.name}")

    def test_facade_has_zero_static_synodx_imports_and_no_brands(self):
        source = FACADE_PATH.read_text(encoding="utf-8")
        lower = source.lower()
        for term in BRAND_TERMS:
            self.assertNotIn(term, lower, f"cost_quota_policy.py contains {term}")
        tree = _ast_tree(FACADE_PATH)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertFalse((node.module or "").startswith("synodx"))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("synodx"))
        imports = sorted(
            "." * node.level + (node.module or "")
            for node in tree.body if isinstance(node, ast.ImportFrom)
        ) + sorted(
            alias.name for node in tree.body if isinstance(node, ast.Import)
            for alias in node.names
        )
        self.assertEqual(imports, ["__future__", "importlib"])

    def test_symbol_snapshot_and_identity(self):
        total = sum(len(names) for names in SYMBOL_OWNERS.values())
        self.assertEqual(total, EXPECTED_SYMBOL_COUNT)
        for owner, names in SYMBOL_OWNERS.items():
            for name in names:
                self.assertTrue(hasattr(owner, name), f"{owner.__name__}:{name}")
                self.assertTrue(hasattr(facade, name), f"facade:{name}")
                self.assertIs(getattr(facade, name), getattr(owner, name),
                              f"identity mismatch: {name}")

    def test_shared_exception_and_tier_ssot_identity(self):
        self.assertIs(facade.CostQuotaPolicyError, primitives.CostQuotaPolicyError)
        self.assertTrue(issubclass(primitives.CostQuotaPolicyError, ValueError))
        self.assertIs(facade._tier_ssot, capability_evidence_tiers)
        self.assertIs(primitives._tier_ssot, capability_evidence_tiers)
        self.assertIs(facade.ALL_TIERS, capability_evidence_tiers.ALL_TIERS)
        self.assertIs(
            facade.normalize_capability_tier,
            capability_evidence_tiers.normalize_capability_tier,
        )

    def test_submodules_have_zero_back_reference_to_facade(self):
        def _references_facade(value: str) -> bool:
            return value == "cost_quota_policy" or value.endswith(
                ".cost_quota_policy")

        for name, path in SUBMODULE_PATHS.items():
            for node in ast.walk(_ast_tree(path)):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            _references_facade(alias.name), f"{name}:{alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    self.assertFalse(
                        _references_facade(node.module or ""), f"{name}:{node.module}")
                    for alias in node.names:
                        self.assertFalse(
                            _references_facade(alias.name), f"{name}:{alias.name}")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertFalse(
                        _references_facade(node.value), f"{name}:{node.value}")

    def test_bidirectional_independent_subprocess_imports(self):
        modules = [
            "synodx.policy.routing.cost_quota_primitives",
            "synodx.policy.routing.cost_public_prior",
            "synodx.policy.routing.cost_pricing_catalog",
            "synodx.policy.routing.cost_usage_estimator",
            "synodx.policy.routing.cost_record_summary",
        ]
        pairs = [("synodx.policy.routing.cost_quota_policy", mod) for mod in modules]
        pairs += [(mod, "synodx.policy.routing.cost_quota_policy") for mod in modules]
        for first, second in pairs:
            code = (
                "import importlib; "
                f"importlib.import_module({first!r}); "
                f"importlib.import_module({second!r}); "
                "m=importlib.import_module('synodx.policy.routing.cost_quota_policy'); "
                "p=importlib.import_module('synodx.policy.routing.cost_quota_primitives'); "
                "r=importlib.import_module('synodx.policy.routing.cost_record_summary'); "
                "assert m.CostQuotaPolicyError is p.CostQuotaPolicyError; "
                "assert m.summarize_cost_breakdown is r.summarize_cost_breakdown"
            )
            done = subprocess.run(
                [sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT),
                capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, f"{first} -> {second}: {done.stderr}")


class BehaviorEquivalenceTests(unittest.TestCase):
    ZERO_ENTRY = {
        "input_per_1m_usd": 0.0,
        "cached_input_per_1m_usd": 0.0,
        "output_per_1m_usd": 0.0,
        "reasoning_per_1m_usd": 0.0,
    }
    PAID_ENTRY = {"input_per_1m_usd": 2.0, "output_per_1m_usd": 6.0}

    def test_four_state_usage_estimation_behavior(self):
        table = {"pool-a:model-paid": self.PAID_ENTRY,
                 "pool-a:model-free": self.ZERO_ENTRY}
        reported = {
            "usage_source": "runtime_reported",
            "input_tokens": 1_000_000,
            "output_tokens": 500_000,
            "total_tokens": 1_500_000,
        }
        priced = facade.estimate_usage_cost(reported, "pool-a:model-paid", table)
        self.assertEqual(priced["cost_source"], "pricing_table")
        self.assertEqual(priced["cost_usd"], 5.0)
        unknown = facade.estimate_usage_cost(
            {"usage_source": "unknown"}, "pool-a:model-paid", table)
        self.assertEqual(unknown["cost_source"], "unknown")
        self.assertIsNone(unknown["cost_usd"])
        free = facade.estimate_usage_cost(
            {"usage_source": "unknown"}, "pool-a:model-free", table,
            allow_free_tier_policy=True)
        self.assertEqual(free["cost_source"], "free_tier_policy")
        self.assertEqual(free["cost_usd"], 0.0)
        unsplit = facade.estimate_usage_cost(
            {"usage_source": "runtime_reported", "total_tokens": 1000},
            "pool-a:model-paid", table)
        self.assertEqual(unsplit["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(unsplit["cost_usd"])
        ambiguous = dict(reported, usage_ambiguous=True)
        self.assertEqual(
            facade.estimate_usage_cost(ambiguous, "pool-a:model-paid", table),
            usage_estimator.estimate_usage_cost(
                ambiguous, "pool-a:model-paid", table))
        self.assertEqual(
            facade.derive_usage_total_tokens({
                "usage_source": "runtime_reported",
                "input_tokens": 10, "output_tokens": 5,
                "cached_input_tokens": 3,
            }), None)

    def test_public_prior_and_pricing_catalog_behavior(self):
        prior_doc = {
            "schema": facade.PUBLIC_PRIOR_SCHEMA,
            "tier_taxonomy_version": 2,
            "prior_version": "v1",
            "published_at": "2026-12-26T00:00:00Z",
            "source_url": "https://example.com/prior",
            "entries": {
                "pool-a:model-x": {
                    "prior_tier": "tier_s1",
                    "pricing": {"input_per_1m_usd": 1.0,
                                "output_per_1m_usd": 2.0},
                },
                "pool-a:*": {"prior_tier": "tier_e2", "free_tier": True},
            },
        }
        normalized = facade.normalize_public_prior(prior_doc)
        self.assertEqual(normalized, public_prior.normalize_public_prior(prior_doc))
        self.assertEqual(
            facade.resolve_public_prior_entry(
                normalized, "model-x", pool="pool-a")["prior_tier"],
            "tier_s1",
        )
        wildcard = facade.resolve_public_prior_entry(
            normalized, "other", pool="pool-a")
        self.assertEqual(wildcard["free_tier"], True)
        entry, source = facade.resolve_model_pricing(
            None, "other", pool="pool-a", prior=normalized)
        self.assertEqual(source, "public_prior_pricing")
        self.assertEqual(entry["input_per_1m_usd"], 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "prior.json", prior_doc)
            loaded = facade.load_public_prior(root, "prior.json")
            self.assertIn("prior_sha256", loaded)
            with self.assertRaises(facade.CostQuotaPolicyError) as caught:
                facade.load_public_prior(root, "../escape.json")
            self.assertEqual(caught.exception.code, "public_prior_path_forbidden")

    def test_pricing_catalog_merge_and_resolution_precedence(self):
        catalog_doc = {
            "schema": facade.PRICING_CATALOG_SCHEMA,
            "catalog_version": "c1",
            "currency": "USD",
            "entries": {
                "pool-a:model-x": {"input_per_1m_usd": 3.0,
                                   "output_per_1m_usd": 4.0},
                "pool-a:*": {"input_per_1m_usd": 9.0,
                             "output_per_1m_usd": 9.0},
            },
        }
        normalized = facade.normalize_pricing_catalog(catalog_doc)
        self.assertEqual(
            normalized, pricing_catalog.normalize_pricing_catalog(catalog_doc))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(root / "pricing-catalog.json", catalog_doc)
            loaded = facade.load_pricing_catalog(root, "pricing-catalog.json")
            self.assertIn("catalog_sha256", loaded)
            resolved = facade._catalog_core(loaded)
            self.assertEqual(resolved["entries"], normalized["entries"])
        merged = facade.merge_pricing_tables(
            {"model-x": {"input_per_1m_usd": 7.0, "output_per_1m_usd": 8.0}},
            catalog_doc,
        )
        self.assertEqual(merged["model-x"]["input_per_1m_usd"], 7.0)
        self.assertEqual(merged["pool-a:model-x"]["input_per_1m_usd"], 3.0)
        self.assertEqual(
            facade.merge_pricing_tables(catalog_doc, {
                "model-x": {"input_per_1m_usd": 7.0, "output_per_1m_usd": 8.0}}),
            pricing_catalog.merge_pricing_tables(catalog_doc, {
                "model-x": {"input_per_1m_usd": 7.0, "output_per_1m_usd": 8.0}}),
        )
        entry, source = facade.resolve_model_pricing(
            catalog_doc, "model-x", pool="pool-a")
        self.assertEqual(source, "pricing_table")
        self.assertEqual(entry["input_per_1m_usd"], 3.0)
        fallback_entry, fallback_source = facade.resolve_model_pricing(
            catalog_doc, "other", pool="pool-a")
        self.assertEqual(fallback_source, "pricing_table")
        self.assertEqual(fallback_entry["input_per_1m_usd"], 9.0)

    def test_quota_policy_and_status_behavior(self):
        policy = facade.normalize_cost_quota_policy({
            "schema": facade.COST_QUOTA_POLICY_SCHEMA,
            "model_pricing_table": {"model-x": self.PAID_ENTRY},
            "pool_quota_policies": {
                "pool-a": {
                    "period_limit": 100,
                    "period_unit": "requests",
                    "reserve_flagship_threshold": 0.2,
                    "account_id": "acct",
                },
            },
        })
        self.assertEqual(policy, primitives.normalize_cost_quota_policy(policy))
        quota = policy["pool_quota_policies"]["pool-a"]
        ok = facade.evaluate_pool_quota_status(
            "pool-a", policy_entry=quota, consumed=50)
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["remaining_ratio"], 0.5)
        low = facade.evaluate_pool_quota_status(
            "pool-a", policy_entry=quota, consumed=85)
        self.assertEqual(low["status"], "low")
        self.assertTrue(low["quota_low"])
        exhausted = facade.evaluate_pool_quota_status(
            "pool-a", policy_entry=quota, consumed=100)
        self.assertEqual(exhausted["status"], "exhausted")
        hard = facade.evaluate_pool_quota_status(
            "pool-a", policy_entry=None, consumed=1, hard_quota_exhausted=True)
        self.assertEqual(hard["status"], "hard_exhausted")
        unknown = facade.evaluate_pool_quota_status(
            "pool-a", policy_entry=None, consumed=1)
        self.assertEqual(unknown["status"], "unknown")
        self.assertEqual(
            [facade.free_first_cost_bucket(v) for v in (0, 0.01, None, -1)],
            [0, 1, 2, 2],
        )
        with self.assertRaises(facade.CostQuotaPolicyError) as caught:
            facade.evaluate_pool_quota_status(
                "pool-a", policy_entry=quota, consumed=-1)
        self.assertEqual(caught.exception.code, "quota_consumption_invalid")

    def test_record_cost_and_summaries_behavior(self):
        table = {"pool-a:m1": {"input_per_1m_usd": 1.0,
                               "output_per_1m_usd": 2.0}}
        record = {
            "pool": "pool-a",
            "model": "m1",
            "token_usage": {
                "usage_source": "runtime_reported",
                "input_tokens": 1_000_000,
                "output_tokens": 500_000,
                "total_tokens": 1_500_000,
            },
        }
        estimate = facade.resolve_effective_record_cost(record,
                                                        pricing_table=table)
        self.assertEqual(estimate["cost_source"], "pricing_table")
        self.assertEqual(estimate["cost_usd"], 2.0)
        self.assertEqual(
            estimate,
            record_summary.resolve_effective_record_cost(
                record, pricing_table=table))
        summary = facade.summarize_cost_estimates([
            dict(estimate, usage_source="runtime_reported"),
            {"usage_source": "unknown", "cost_source": "unknown",
             "cost_usd": None},
        ])
        self.assertEqual(summary["known_count"], 1)
        self.assertEqual(summary["total_count"], 2)
        self.assertEqual(summary["cost_source"], "partial")
        self.assertEqual(summary["known_cost_usd"], 2.0)
        self.assertEqual(summary["cost_coverage_ratio"], 0.5)
        breakdown = facade.summarize_cost_breakdown([
            {"cost_source": "pricing_table", "usage_source": "runtime_reported",
             "cost_usd": 1.25, "credit_multiplier": 0.0},
            {"cost_source": "free_tier_policy", "usage_source": "unknown",
             "cost_usd": 0.0, "credit_multiplier": 1.5},
            {"cost_estimate": {
                "schema": facade.COST_ESTIMATE_SCHEMA,
                "usage_source": "runtime_reported",
                "cost_source": "total_tokens_unsplit",
                "cost_usd": None,
            }},
            {"unrelated": True},
        ])
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["total_tokens_unsplit_count"], 1)
        self.assertEqual(breakdown["unknown_count"], 1)
        self.assertEqual(breakdown["known_credit_units"], 1.5)
        self.assertEqual(breakdown["zero_credit_count"], 1)
        self.assertEqual(breakdown["cost_coverage_ratio"], 0.5)
        self.assertEqual(breakdown["cost_source"], "partial")


if __name__ == "__main__":
    unittest.main()
