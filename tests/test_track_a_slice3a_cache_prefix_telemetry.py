"""Tests for Track A Slice 3A: cache-first model probe, effort rules, prefix byte-identity, telemetry & quota origin."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    build_plan_r1_blind_prompt,
    build_plan_r2_cross_prompt,
    build_plan_review_shared_prefix,
    compute_shared_prefix_sha256,
    verify_r1_r2_prefix_byte_identity,
)
from synodx.policy.plan_review.plan_review_policy_primitives import (
    PlanCrossReviewPolicyError,
)
from synodx.runtime.discovery import runtime_model_probe as rmp
from synodx.runtime.discovery.runtime_model_probe_io import (
    _matched_supported_efforts,
    _models,
)
from synodx.runtime.evidence.capability_evidence_catalog_cache import (
    SCHEMA_V2,
    catalog_cache_path,
    spec_digest,
)
from synodx.storage.analytics.dispatch_analytics import (
    load_dispatch_telemetry,
    record_dispatch_telemetry,
)
from synodx.storage.ledgers.store_capability_matrix_io import load_project_known_quota


def _write_probe_specs(root: Path, probes: list[dict]) -> None:
    folder = root / ".git" / "synodx"
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "model-probes/1", "probes": probes}
    (folder / "model-probes.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_v2_cache(root: Path, entries: dict[str, tuple[dict, float, dict]]) -> None:
    path = catalog_cache_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    pools = {}
    for pool, (spec, cached_at, result) in entries.items():
        pools[pool] = {
            "spec_sha256": spec_digest(spec),
            "cached_at_epoch": cached_at,
            "result": result,
            "tier_taxonomy_version": 2,
        }
    payload = {"schema": SCHEMA_V2, "tier_taxonomy_version": 2, "pools": pools}
    path.write_text(json.dumps(payload), encoding="utf-8")


class EffortRuleDiscoveryTests(unittest.TestCase):
    def test_effort_rules_prefix_contains_fallback_and_exact_six_keys(self) -> None:
        spec = {
            "pool": "p1",
            "supported_efforts": ["low", "MEDIUM", "invalid", "low"],
            "effort_rules": [
                {"prefix": "gpt-6", "supported_efforts": ["HIGH", "xhigh", "high", "bogus"]},
                {"contains": "mini", "efforts": ["low", "medium"]},
                {"prefix": "legacy-", "supported_efforts": []},
            ],
        }
        rows = _models([
            ("GPT-6.3-astra", "Astra"),
            ("fast-mini-1", "Mini"),
            ("legacy-v1", "Legacy"),
            ("other-model", "Other"),
        ], spec)
        by_id = {row["model_id"]: row for row in rows}
        self.assertEqual(by_id["GPT-6.3-astra"]["supported_efforts"], ["high", "xhigh"])
        self.assertEqual(by_id["fast-mini-1"]["supported_efforts"], ["low", "medium"])
        self.assertNotIn("supported_efforts", by_id["legacy-v1"])
        self.assertEqual(by_id["other-model"]["supported_efforts"], ["low", "medium"])

        plain_rows = _models([("plain-1", "Plain")], {"pool": "p2"})
        self.assertEqual(
            set(plain_rows[0].keys()),
            {"model_id", "label", "origin_family", "capability_tier", "tier_taxonomy_version", "model_source"},
        )
        self.assertIsNone(_matched_supported_efforts("plain-1", {"supported_efforts": "high"}))


class CacheFirstProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.root = self.base / "repo"
        (self.root / ".git").mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)
        rmp._CACHE.clear()
        self.addCleanup(rmp._CACHE.clear)

    def _spec(self, pool: str, cmd: str = "echo") -> dict:
        return {
            "pool": pool,
            "source": {"kind": "command", "argv": [cmd, pool]},
            "parse": {"kind": "lines_regex", "pattern": r"(.+)"},
        }

    def _ok_result(self, pool: str, model_id: str) -> dict:
        return {
            "pool": pool,
            "status": "ok",
            "error": None,
            "models": [{"model_id": model_id, "label": model_id, "origin_family": "fam-a", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "model_source": "official"}],
            "default_model": model_id,
        }

    def test_memory_disk_live_and_partial_live_origins(self) -> None:
        spec_a, spec_b = self._spec("pool-a"), self._spec("pool-b")
        _write_probe_specs(self.root, [spec_a, spec_b])
        calls: list[str] = []

        def fake_probe(spec: dict) -> dict:
            calls.append(spec["pool"])
            return self._ok_result(spec["pool"], f"m-{spec['pool']}")

        with mock.patch.object(rmp, "probe_pool", side_effect=fake_probe):
            res1, origin1 = rmp.probe_all_pools_cache_first(self.root)
            self.assertEqual(origin1, "live_probe")
            self.assertEqual(sorted(calls), ["pool-a", "pool-b"])
            self.assertEqual(sorted(res1.keys()), ["pool-a", "pool-b"])

            res2, origin2 = rmp.probe_all_pools_cache_first(self.root)
            self.assertEqual(origin2, "memory_cache")
            self.assertIs(res2, res1)
            self.assertEqual(len(calls), 2)

            rmp._CACHE.clear()
            res3, origin3 = rmp.probe_all_pools_cache_first(self.root)
            self.assertEqual(origin3, "disk_cache")
            self.assertEqual(len(calls), 2)
            self.assertEqual(res3["pool-a"]["default_model"], "m-pool-a")

            res4, origin4 = rmp.probe_all_pools_cache_first(self.root)
            self.assertEqual(origin4, "memory_cache")
            self.assertEqual(len(calls), 2)

            # Expire only pool-b on disk to exercise live_partial_probe
            rmp._CACHE.clear()
            _write_v2_cache(self.root, {
                "pool-a": (spec_a, 9e9, self._ok_result("pool-a", "cached-a")),
                "pool-b": (spec_b, 1.0, self._ok_result("pool-b", "expired-b")),
            })
            res5, origin5 = rmp.probe_all_pools_cache_first(self.root, ttl_sec=60)
            self.assertEqual(origin5, "live_partial_probe")
            self.assertEqual(calls, ["pool-a", "pool-b", "pool-b"])
            self.assertEqual(res5["pool-a"]["default_model"], "cached-a")
            self.assertEqual(res5["pool-b"]["default_model"], "m-pool-b")

    def test_no_live_probe_stale_partial_miss_and_spec_digest_guard(self) -> None:
        spec_a, spec_b = self._spec("pool-a"), self._spec("pool-b")
        _write_probe_specs(self.root, [spec_a, spec_b])

        with mock.patch.object(rmp, "probe_pool", side_effect=AssertionError("must not spawn")):
            # Empty cache -> cache_miss_no_live_probe
            res0, origin0 = rmp.probe_all_pools_cache_first(
                self.root, allow_live_probe=False, allow_stale_fallback=True,
            )
            self.assertEqual((res0, origin0), ({}, "cache_miss_no_live_probe"))

            # Stale pool-a + fresh pool-b -> stale_cache when fallback enabled, partial when disabled
            _write_v2_cache(self.root, {
                "pool-a": (spec_a, 1.0, self._ok_result("pool-a", "stale-a")),
                "pool-b": (spec_b, 9e9, self._ok_result("pool-b", "fresh-b")),
            })
            res_partial, origin_partial = rmp.probe_all_pools_cache_first(
                self.root, ttl_sec=60, allow_live_probe=False, allow_stale_fallback=False,
            )
            self.assertEqual(origin_partial, "partial_cache_no_live_probe")
            self.assertEqual(list(res_partial.keys()), ["pool-b"])

            res_stale, origin_stale = rmp.probe_all_pools_cache_first(
                self.root, ttl_sec=60, allow_live_probe=False, allow_stale_fallback=True,
            )
            self.assertEqual(origin_stale, "stale_cache")
            self.assertEqual(res_stale["pool-a"]["default_model"], "stale-a")
            self.assertEqual(res_stale["pool-b"]["default_model"], "fresh-b")
            # Stale fallback must NEVER be cached into in-memory fresh _CACHE
            self.assertEqual(rmp._CACHE, {})

            # Changing spec_a invalidates stale shard via spec_sha256
            changed_a = self._spec("pool-a", cmd="other-bin")
            _write_probe_specs(self.root, [changed_a, spec_b])
            res_changed, origin_changed = rmp.probe_all_pools_cache_first(
                self.root, ttl_sec=60, allow_live_probe=False, allow_stale_fallback=True,
            )
            self.assertEqual(origin_changed, "partial_cache_no_live_probe")
            self.assertEqual(list(res_changed.keys()), ["pool-b"])

            # Disabled pool via pool_gates is excluded from stale fallback too
            _write_probe_specs(self.root, [spec_a, spec_b])
            cfg = {"pool_gates": {"pool-a": {"enabled": False}}}
            res_gated, origin_gated = rmp.probe_all_pools_cache_first(
                self.root, ttl_sec=60, effective_config=cfg,
                allow_live_probe=False, allow_stale_fallback=True,
            )
            self.assertEqual(origin_gated, "disk_cache")
            self.assertEqual(list(res_gated.keys()), ["pool-b"])


class PrefixByteIdentityTests(unittest.TestCase):
    def test_r1_and_r2_prompts_preserve_exact_utf8_prefix_and_reject_drift(self) -> None:
        prefix = build_plan_review_shared_prefix(
            project_id="synodx",
            plan_id="plan-3a-test",
            plan_sha256="a" * 64,
            base_commit="b" * 40,
            goal_digest="中文目标摘要 + UTF-8 prefix verification",
            acceptance_criteria=["AC-1 校验通过"],
            write_set=["synodx/a.py"],
            external_priors={
                "community": "community prior summary ok",
                "openai": "openai prompt caching doc",
                "google": "google gemini caching doc",
                "anthropic": "anthropic caching guide",
                "deepseek": "deepseek kv cache guide",
            },
            plan_markdown="# 方案标题\n\n正文内容",
        )
        r1 = build_plan_r1_blind_prompt(prefix, seat="REVIEW-1")
        r2 = build_plan_r2_cross_prompt(
            prefix, seat="REVIEW-1", r1_bundle_sha256="c" * 64,
            own_r1={"verdict": "PASS", "findings": []}, peer_r1_submissions=[],
        )
        expected = hashlib.sha256(prefix.encode("utf-8")).hexdigest()
        self.assertEqual(compute_shared_prefix_sha256(prefix), expected)
        self.assertEqual(verify_r1_r2_prefix_byte_identity(r1, r2, prefix), expected)

        with self.assertRaises(PlanCrossReviewPolicyError) as empty_err:
            compute_shared_prefix_sha256("")
        self.assertEqual(empty_err.exception.code, "invalid_plan_review_prefix")

        with self.assertRaises(PlanCrossReviewPolicyError) as r1_drift:
            verify_r1_r2_prefix_byte_identity(" " + r1, r2, prefix)
        self.assertEqual(r1_drift.exception.code, "plan_review_prefix_drift")

        with self.assertRaises(PlanCrossReviewPolicyError) as r2_drift:
            verify_r1_r2_prefix_byte_identity(r1, r2.replace("中文目标", "中文目漂"), prefix)
        self.assertEqual(r2_drift.exception.code, "plan_review_prefix_drift")


class TelemetryAndKnownQuotaOriginTests(unittest.TestCase):
    def test_optional_telemetry_fields_and_false_quota_exhausted_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_min = record_dispatch_telemetry(
                root, pool="p1", model="m1", role="REVIEW-1", ok=True, now_ts=1700000000,
            )
            for key in ("review_scope", "reasoning_effort", "prefix_cache_sha256", "quota_origin", "overflow_promoted"):
                self.assertNotIn(key, rec_min)

            rec_full = record_dispatch_telemetry(
                root, pool="p1", model="m1", role="REVIEW-1", ok=True, now_ts=1700000001,
                review_scope="routine",
                reasoning_effort="high",
                prefix_cache_sha256="d" * 64,
                quota_origin="matrix_persisted",
                overflow_promoted=False,
                scheduling_decision={"quota_exhausted": False, "quota_origin": "matrix_persisted"},
            )
            self.assertEqual(rec_full["review_scope"], "routine")
            self.assertEqual(rec_full["reasoning_effort"], "high")
            self.assertEqual(rec_full["prefix_cache_sha256"], "d" * 64)
            self.assertEqual(rec_full["quota_origin"], "matrix_persisted")
            self.assertIs(rec_full["overflow_promoted"], False)
            self.assertIs(rec_full["scheduling_decision"]["quota_exhausted"], False)

            loaded, corrupt = load_dispatch_telemetry(root, window_days=None, now_ts=1700000010)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(loaded), 2)
            self.assertIs(loaded[1]["overflow_promoted"], False)
            self.assertIs(loaded[1]["scheduling_decision"]["quota_exhausted"], False)

            with self.assertRaises(ValueError):
                record_dispatch_telemetry(
                    root, pool="p1", model="m1", role="REVIEW-1", ok=True,
                    now_ts=1700000002, overflow_promoted="yes",  # type: ignore[arg-type]
                )

    def test_load_project_known_quota_origin_opt_in_only(self) -> None:
        doc = {
            "pools": {"p1": {"enabled": True}},
            "models": {
                "p1::m1": {
                    "pool": "p1",
                    "model_id": "m1",
                    "quota_exhausted": False,
                    "quota_updated_at": 100,
                    "credit_multiplier": 1.0,
                    "cost_source": "declared",
                },
            },
            "historical_quotas": {},
        }
        default_q = load_project_known_quota(Path("."), document=doc)
        self.assertEqual(set(default_q[("p1", "m1")].keys()), {"quota_exhausted", "credit_multiplier"})

        credit_q = load_project_known_quota(Path("."), document=doc, include_credit_metadata=True)
        self.assertEqual(
            set(credit_q[("p1", "m1")].keys()),
            {"quota_exhausted", "credit_multiplier", "cost_source", "credit_origin"},
        )

        origin_q = load_project_known_quota(Path("."), document=doc, include_quota_origin=True)
        self.assertEqual(origin_q[("p1", "m1")]["quota_origin"], "matrix_persisted")
        self.assertEqual(
            set(origin_q[("p1", "m1")].keys()),
            {"quota_exhausted", "credit_multiplier", "quota_origin"},
        )


if __name__ == "__main__":
    unittest.main()
