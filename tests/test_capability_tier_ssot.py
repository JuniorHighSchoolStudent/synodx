"""Tier taxonomy v2 SSOT acceptance coverage (WP-TS-1)."""

import argparse
import ast
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.runtime.evidence import capability_evidence_catalog_cache as cache
from synodx.interfaces.cli import cli
from synodx.interfaces.cli import cli_commands
from synodx.interfaces.dashboard import dashboard_control_center_routes as routes
from synodx.interfaces.cli import dispatch_audit_wave as daw
from synodx.interfaces.cli import dispatch_command as dc
from synodx.interfaces.governance import dispatch_governance_gate as gate
from synodx.orchestration.dispatch import dispatch_seats as ds
from synodx.policy.config import layered_config_manager as lcm
from synodx.interfaces.remote import mcp_stdio_server
from synodx.orchestration.plan_review import plan_cross_review_engine as pcre
from synodx.orchestration.projects import project_capability_matrix as pcm
from synodx.runtime.discovery import runtime_model_probe as rmp
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.runtime.evidence.capability_evidence_tiers import AUDIT_RANK, CURRENT_TIER_TAXONOMY_VERSION, EXEC_RANK, ALL_TIERS, derive_tier, normalize_capability_tier, parse_tier_taxonomy_version, resolve_item_taxonomy_version
from synodx.policy.routing.cost_quota_policy import normalize_public_prior, resolve_public_prior_entry
from synodx.policy.routing.cost_routing_policy import normalize_model_credit_multipliers
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog, select_seats
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import validate_selection_policy

REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_GOVERNANCE_DIGEST = (
    "5bd4b463ee3789a42a0ac6f551fd7d3164f347570d2f580a5ea2a026d2d7197c"
)
_MIXED_GOVERNANCE_DIGEST = (
    "7ac8442db029f8b525fbb6c48caa4956d3de1acc8dea84b339c9b97dfe8648d8"
)
_LEGACY_MIN_TIER_DIGEST = (
    "1475d8c53e0cfde96349449e03952a6318ccfbc31adbaba7a3e57f958242bc3e"
)
_REQUIRE_PLAN_REVIEW_DIGEST = (
    "748f68ff32ed0487e0092ff94b90d20c5e83aa3b33e5d0669c478b52a0bbf17b"
)
_PROBE_FINISH_KEYS = {
    "pool", "status", "error", "models", "default_model",
    "probed_at", "duration_ms",
}


def _write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _degraded_effective():
    return {
        "tier_taxonomy_version": 2,
        "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
        "advisory_seats_enabled": True,
        "advisory_seat_count": 1,
        "degraded_audit_fallback_tiers": ["tier_s2"],
    }


def _shortage_decision(role, tier, profile_id, *, digest="d" * 64):
    return {
        "triggered": True,
        "strategy": "advisory_plus_2r1s_degraded",
        "effective_policy_digest": digest,
        "degraded_seats": [
            {"role": role, "tier": tier, "profile_id": profile_id},
        ],
    }


def _cache_spec(pool):
    return {
        "pool": pool,
        "source": {"kind": "text_file", "path": "missing.txt"},
        "parse": {"kind": "lines_regex", "pattern": "(.+)"},
    }


def _shard(spec, models, *, cached_at, version=None):
    shard = {
        "spec_sha256": cache.spec_digest(spec),
        "cached_at_epoch": cached_at,
        "result": {"pool": spec["pool"], "status": "ok", "models": models},
    }
    if version is not None:
        shard["tier_taxonomy_version"] = version
    return shard


class _TempProjectCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "project"
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".git").mkdir(exist_ok=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "USERPROFILE": str(self.home)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        cache_patch = mock.patch.dict(rmp._CACHE, {}, clear=True)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)

    def _runtime(self, root=None):
        base = Path(root) if root is not None else self.root
        return base / ".git" / "synodx"


class Layer1ImportIsolationTests(unittest.TestCase):
    def test_subprocess_prior_lookup_precedence_without_layer2_imports(self):
        code = (
            "import json, sys\n"
            "from synodx.runtime.evidence.capability_evidence_tiers import derive_tier\n"
            "forbidden = ('synodx.policy.routing.user_selection_policy', "
            "'synodx.policy.routing.cost_quota_policy')\n"
            "assert not [m for m in forbidden if m in sys.modules]\n"
            "prior = {\n"
            "  'schema': 'public-benchmark-pricing-prior/1',\n"
            "  'tier_taxonomy_version': 2,\n"
            "  'entries': {\n"
            "    'pool-a:model-x': {'prior_tier': 'tier_s1'},\n"
            "    'pool-a:*': {'prior_tier': 'tier_e2'},\n"
            "    'model-x': {'prior_tier': 'tier_e3'},\n"
            "  },\n"
            "}\n"
            "exact = derive_tier('model-x', pool='pool-a', prior=prior,\n"
            "                    allow_prior=True)\n"
            "del prior['entries']['pool-a:model-x']\n"
            "pool_wild = derive_tier('model-x', pool='pool-a', prior=prior,\n"
            "                        allow_prior=True)\n"
            "model_only = derive_tier('model-x', pool='pool-b', prior=prior,\n"
            "                         allow_prior=True)\n"
            "v1 = derive_tier('legacy', prior={'entries': {\n"
            "    'legacy': {'prior_tier': 'tier_s2'}}}, allow_prior=True)\n"
            "v2 = derive_tier('fresh', prior={\n"
            "    'tier_taxonomy_version': 2,\n"
            "    'entries': {'fresh': {'prior_tier': 'tier_s2'}}},\n"
            "    allow_prior=True)\n"
            "loaded = [m for m in forbidden if m in sys.modules]\n"
            "print(json.dumps({'exact': exact, 'pool_wild': pool_wild,\n"
            "  'model_only': model_only, 'v1': v1, 'v2': v2,\n"
            "  'loaded': loaded}))\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout.strip())
        self.assertEqual(payload["exact"], "tier_s1")
        self.assertEqual(payload["pool_wild"], "tier_e2")
        self.assertEqual(payload["model_only"], "tier_e3")
        self.assertEqual(payload["v1"], "tier_s3")
        self.assertEqual(payload["v2"], "tier_s2")
        self.assertEqual(payload["loaded"], [])


class PublicPriorExampleTests(unittest.TestCase):
    def test_example_prior_json_is_v2_and_rank1_migrated(self):
        path = REPO_ROOT / "examples" / "public-benchmark-pricing-prior.json"
        raw = _read_json(path)
        self.assertEqual(raw.get("tier_taxonomy_version"), 2)
        self.assertEqual(raw["schema"], "public-benchmark-pricing-prior/1")
        tiers = [entry.get("prior_tier") for entry in raw["entries"].values()]
        self.assertNotIn("tier_s2", tiers)
        self.assertNotIn("tier_s", tiers)
        normalized = normalize_public_prior(raw)
        self.assertEqual(normalized["tier_taxonomy_version"], 2)
        self.assertEqual(normalized["entries"]["gpt-4o"]["prior_tier"], "tier_s3")
        self.assertEqual(normalized["entries"]["minimax-m4"]["prior_tier"], "tier_e2")
        self.assertEqual(
            normalize_capability_tier("tier_s2", taxonomy_version=1), "tier_s3")
        self.assertEqual(parse_tier_taxonomy_version(2), 2)


class ConfigPatchTaxonomyTests(_TempProjectCase):
    def _paths(self, tag):
        return (
            self.tmp / f"global-{tag}.json",
            self.tmp / f"project-{tag}.json",
        )

    def _run_cli(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(argv)
        return code, buf.getvalue()

    def _assert_override_effective(self, gpath, ppath, tier):
        view = lcm.load_effective_config(
            self.root, global_config_path=gpath, project_config_path=ppath)
        overrides = view["effective"]["model_tier_overrides"]
        self.assertEqual(overrides.get("m"), tier)
        self.assertEqual(view["effective"]["tier_taxonomy_version"], 2)
        return view

    def test_unversioned_cli_patch_file_persists_v2_tier_s3(self):
        gpath, ppath = self._paths("patch-file")
        patch_file = self.tmp / "patch.json"
        _write_json(patch_file, {"model_tier_overrides": {"m": "tier_s2"}})
        out_file = self.tmp / "out.json"
        code, _text = self._run_cli([
            "config", "set", "--project", str(self.root),
            "--global-config", str(gpath), "--project-config", str(ppath),
            "--patch-file", str(patch_file), "--no-cas",
            "--output", str(out_file),
        ])
        self.assertEqual(code, 0)
        saved = _read_json(ppath)
        self.assertEqual(saved["tier_taxonomy_version"], 2)
        self.assertEqual(saved["model_tier_overrides"], {"m": "tier_s3"})
        view = self._assert_override_effective(gpath, ppath, "tier_s3")
        tier = view["effective"]["model_tier_overrides"]["m"]
        self.assertEqual(AUDIT_RANK[tier], 1)
        effective = _degraded_effective()
        decision = _shortage_decision("REVIEW-1", "tier_s3", "m")
        self.assertFalse(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", tier, shortage_decision=decision,
            profile_id="m", policy_digest="d" * 64))
        violations = []
        gate._parse_audit_seat(
            {"role": "REVIEW-1", "pool": "p", "model_id": "m",
             "family": "fam-a", "tier": tier,
             "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION},
            "WP-1", violations, degraded_tiers={"tier_s2", "tier_e1"},
            container_version=2,
        )
        self.assertTrue(any(v["code"] == "audit_tier_invalid" for v in violations))

    def test_unversioned_cli_json_and_mcp_patch_normalize_tier_s3(self):
        patch = {"model_tier_overrides": {"m": "tier_s2"}}
        gpath, ppath = self._paths("cli-json")
        out_file = self.tmp / "out-cli.json"
        code, _text = self._run_cli([
            "config", "set", "--project", str(self.root),
            "--global-config", str(gpath), "--project-config", str(ppath),
            "--patch-json", json.dumps(patch), "--no-cas",
            "--output", str(out_file),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(_read_json(ppath)["model_tier_overrides"], {"m": "tier_s3"})
        self.assertEqual(_read_json(ppath)["tier_taxonomy_version"], 2)
        self._assert_override_effective(gpath, ppath, "tier_s3")

        mcp_g, mcp_p = self._paths("mcp")
        tools = mcp_stdio_server.build_default_mcp_tools(
            self.root, global_config_path=mcp_g, project_config_path=mcp_p)
        preview = tools["handlers"]["coop_config_preview"]({
            "patch": patch, "target_scope": "project"})
        self.assertEqual(
            preview["next_effective"]["model_tier_overrides"]["m"], "tier_s3")
        self.assertFalse(mcp_p.exists())
        applied = tools["handlers"]["coop_config_apply"]({
            "patch": patch, "target_scope": "project", "require_cas": False})
        self.assertTrue(applied["applied"])
        self.assertEqual(_read_json(mcp_p)["model_tier_overrides"], {"m": "tier_s3"})
        self.assertEqual(_read_json(mcp_p)["tier_taxonomy_version"], 2)
        self._assert_override_effective(mcp_g, mcp_p, "tier_s3")

    def test_unversioned_preview_and_apply_library_normalize_tier_s3(self):
        patch = {"model_tier_overrides": {"m": "tier_s2"}}
        gpath, ppath = self._paths("library")
        paths = {"global_config_path": gpath, "project_config_path": ppath}
        preview = lcm.preview_config_patch(self.root, patch, **paths)
        self.assertEqual(
            preview["next_effective"]["model_tier_overrides"]["m"], "tier_s3")
        self.assertFalse(ppath.exists())
        applied = lcm.apply_config_patch(
            self.root, patch, expected_sha256=preview["base_sha256"], **paths)
        self.assertTrue(applied["applied"])
        saved = _read_json(ppath)
        self.assertEqual(saved["tier_taxonomy_version"], 2)
        self.assertEqual(saved["model_tier_overrides"], {"m": "tier_s3"})
        self._assert_override_effective(gpath, ppath, "tier_s3")

    def test_explicit_v2_patch_saves_tier_s2_rank2_and_degraded_review_accepts(self):
        patch = {
            "tier_taxonomy_version": 2,
            "model_tier_overrides": {"m": "tier_s2"},
        }
        gpath, ppath = self._paths("explicit-v2")
        paths = {"global_config_path": gpath, "project_config_path": ppath}
        preview = lcm.preview_config_patch(self.root, patch, **paths)
        self.assertEqual(
            preview["next_effective"]["model_tier_overrides"]["m"], "tier_s2")
        applied = lcm.apply_config_patch(
            self.root, patch, expected_sha256=preview["base_sha256"], **paths)
        self.assertTrue(applied["applied"])
        saved = _read_json(ppath)
        self.assertEqual(saved["tier_taxonomy_version"], 2)
        self.assertEqual(saved["model_tier_overrides"], {"m": "tier_s2"})
        view = self._assert_override_effective(gpath, ppath, "tier_s2")
        tier = view["effective"]["model_tier_overrides"]["m"]
        self.assertEqual(AUDIT_RANK[tier], 2)
        decision = _shortage_decision("REVIEW-1", "tier_s2", "m")
        self.assertTrue(dc._degraded_review_tier_allowed(
            _degraded_effective(), "REVIEW-1", tier,
            shortage_decision=decision, profile_id="m",
            policy_digest="d" * 64))
        violations = []
        seat = gate._parse_audit_seat(
            {"role": "REVIEW-1", "pool": "p", "model_id": "m",
             "family": "fam-a", "tier": tier, "tier_taxonomy_version": 2},
            "WP-1", violations, degraded_tiers={"tier_s2", "tier_e1"},
            container_version=2,
        )
        self.assertEqual(violations, [])
        self.assertEqual(seat["tier"], "tier_s2")

    def test_invalid_taxonomy_version_fails_closed(self):
        gpath, ppath = self._paths("invalid-version")
        paths = {"global_config_path": gpath, "project_config_path": ppath}
        for bad in (True, "2", 3, 0):
            with self.subTest(bad=bad):
                with self.assertRaises(lcm.LayeredConfigError) as caught:
                    lcm.preview_config_patch(
                        self.root, {"tier_taxonomy_version": bad}, **paths)
                self.assertEqual(
                    caught.exception.code, "tier_taxonomy_version_invalid")


class ShardedProbeCacheTaxonomyTests(_TempProjectCase):
    def _write_cache(self, payload):
        path = cache.catalog_cache_path(self.root)
        _write_json(path, payload)
        return path

    def test_fresh_ttl_hit_normalizes_without_disk_write(self):
        runtime = self._runtime()
        runtime.mkdir(parents=True, exist_ok=True)
        specs = [_cache_spec("A"), _cache_spec("B")]
        _write_json(runtime / "model-probes.json", {
            "schema": "model-probes/1", "probes": specs})
        now = time.time()
        payload = {
            "schema": cache.SCHEMA_V2,
            "cached_at_epoch": now,
            "pools": {
                "A": _shard(specs[0], [
                    {"model_id": "m-a", "capability_tier": "tier_s2"}],
                    cached_at=now),
                "B": _shard(specs[1], [
                    {"model_id": "m-b", "capability_tier": "tier_s2",
                     "tier_taxonomy_version": 2}],
                    cached_at=now, version=2),
            },
        }
        path = self._write_cache(payload)
        before_bytes = path.read_bytes()
        before_mtime = path.stat().st_mtime_ns
        sharded = cache.load_sharded_catalog_cache(
            self.root, specs=specs, ttl_sec=300)
        self.assertEqual(sharded["A"]["models"][0]["capability_tier"], "tier_s3")
        self.assertEqual(sharded["B"]["models"][0]["capability_tier"], "tier_s2")
        self.assertEqual(
            sharded["A"]["models"][0]["tier_taxonomy_version"], 2)
        loaded = cache.load_catalog_cache(
            self.root, specs=specs, ttl_sec=300)
        self.assertEqual(loaded["A"]["models"][0]["capability_tier"], "tier_s3")
        self.assertEqual(loaded["B"]["models"][0]["capability_tier"], "tier_s2")
        rmp._CACHE.clear()
        live, stale = rmp.read_cached_probe_models(self.root, ttl_sec=300)
        self.assertEqual(stale, {})
        self.assertEqual(live["A"][0]["capability_tier"], "tier_s3")
        self.assertEqual(live["B"][0]["capability_tier"], "tier_s2")
        rmp._CACHE.clear()
        probed = rmp.probe_all_pools(self.root, ttl_sec=300)
        self.assertEqual(
            probed["A"]["models"][0]["capability_tier"], "tier_s3")
        self.assertEqual(
            probed["B"]["models"][0]["capability_tier"], "tier_s2")
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(path.stat().st_mtime_ns, before_mtime)

    def test_shard_refresh_preserves_v2_and_migrates_explicit_v1(self):
        cases = (
            ("unmarked", None, "tier_s2", 2),
            ("explicit-v1", 1, "tier_s3", 1),
        )
        for label, a_version, expected_a, _rank in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "repo"
                home = Path(tmp) / "home"
                home.mkdir()
                (root / ".git" / "synodx").mkdir(parents=True)
                with mock.patch.dict(os.environ, {
                        "HOME": str(home), "USERPROFILE": str(home)}):
                    specs = [_cache_spec("A"), _cache_spec("B")]
                    shard_a = _shard(
                        specs[0],
                        [{"model_id": "m-a", "capability_tier": "tier_s2"}],
                        cached_at=100, version=a_version)
                    path = cache.catalog_cache_path(root)
                    _write_json(path, {
                        "schema": cache.SCHEMA_V2,
                        "tier_taxonomy_version": 2,
                        "cached_at_epoch": 100,
                        "pools": {"A": shard_a},
                    })
                    result_b = {
                        "pool": "B", "status": "ok", "models": [
                            {"model_id": "m-b", "capability_tier": "tier_s2",
                             "tier_taxonomy_version": 2}],
                    }
                    self.assertTrue(cache.save_sharded_catalog_cache(
                        root, specs=specs, results={"B": result_b}, now=200))
                    disk = _read_json(path)
                    self.assertEqual(disk["tier_taxonomy_version"], 2)
                    self.assertEqual(
                        disk["pools"]["A"]["tier_taxonomy_version"], 2)
                    self.assertEqual(
                        disk["pools"]["B"]["tier_taxonomy_version"], 2)
                    a_models = disk["pools"]["A"]["result"]["models"]
                    b_models = disk["pools"]["B"]["result"]["models"]
                    self.assertEqual(a_models[0]["capability_tier"], expected_a)
                    self.assertEqual(a_models[0]["tier_taxonomy_version"], 2)
                    self.assertEqual(b_models[0]["capability_tier"], "tier_s2")
                    self.assertEqual(b_models[0]["tier_taxonomy_version"], 2)
                    reloaded = cache.load_sharded_catalog_cache(
                        root, specs=specs, ttl_sec=300, now=250)
                    self.assertEqual(
                        reloaded["A"]["models"][0]["capability_tier"], expected_a)
                    self.assertEqual(
                        reloaded["B"]["models"][0]["capability_tier"], "tier_s2")
                    cached = rmp.cached_pool_models(root)
                    self.assertEqual(cached["A"][0]["capability_tier"], expected_a)
                    self.assertEqual(cached["B"][0]["capability_tier"], "tier_s2")

    def test_probe_finish_seven_keys_no_double_downgrade_and_idempotent(self):
        runtime = self._runtime()
        runtime.mkdir(parents=True, exist_ok=True)
        listing = self.tmp / "probe-models.json"
        _write_json(listing, {"items": [{"id": "M1"}, {"id": "M2"}]})
        spec = {
            "pool": "P",
            "source": {"kind": "json_file", "path": str(listing)},
            "parse": {"kind": "json_list", "list_key": "items", "id_key": "id"},
            "tier_rules": [
                {"contains": "m1", "tier": "tier_s"},
                {"contains": "m2", "tier": "tier_s2"},
            ],
        }
        result = rmp.probe_pool(spec)
        self.assertEqual(set(result), _PROBE_FINISH_KEYS)
        self.assertNotIn("tier_taxonomy_version", result)
        by_id = {row["model_id"]: row for row in result["models"]}
        self.assertEqual(by_id["M1"]["capability_tier"], "tier_s2")
        self.assertEqual(by_id["M2"]["capability_tier"], "tier_s3")
        for row in by_id.values():
            self.assertEqual(row["tier_taxonomy_version"], 2)
        path = cache.catalog_cache_path(self.root)
        _write_json(path, {
            "schema": cache.SCHEMA_V2,
            "cached_at_epoch": 100,
            "pools": {},
        })
        self.assertTrue(cache.save_sharded_catalog_cache(
            self.root, specs=[spec], results={"P": result}, now=200))
        disk = _read_json(path)
        self.assertEqual(disk["tier_taxonomy_version"], 2)
        self.assertEqual(disk["pools"]["P"]["tier_taxonomy_version"], 2)
        for attempt in range(2):
            reloaded = cache.load_sharded_catalog_cache(
                self.root, specs=[spec], ttl_sec=300, now=250)
            rows = {row["model_id"]: row for row in reloaded["P"]["models"]}
            self.assertEqual(
                rows["M1"]["capability_tier"], "tier_s2", f"attempt {attempt}")
            self.assertEqual(
                rows["M2"]["capability_tier"], "tier_s3", f"attempt {attempt}")
            self.assertEqual(AUDIT_RANK[rows["M1"]["capability_tier"]], 2)
            self.assertEqual(AUDIT_RANK[rows["M2"]["capability_tier"]], 1)
            for row in rows.values():
                self.assertEqual(row["tier_taxonomy_version"], 2)
            cached = rmp.cached_pool_models(self.root)
            cached_rows = {row["model_id"]: row for row in cached["P"]}
            self.assertEqual(cached_rows["M1"]["capability_tier"], "tier_s2")
            self.assertEqual(cached_rows["M2"]["capability_tier"], "tier_s3")

    def test_cached_pool_models_and_stale_fallback_normalize(self):
        specs = [_cache_spec("A")]
        path = cache.catalog_cache_path(self.root)
        _write_json(path, {
            "schema": cache.SCHEMA,
            "specs_sha256": cache.specs_digest(specs),
            "cached_at_epoch": time.time(),
            "results": {"A": {"pool": "A", "status": "ok", "models": [
                {"model_id": "m-v1", "capability_tier": "tier_s2"}]}},
        })
        legacy = rmp.cached_pool_models(self.root)
        self.assertEqual(legacy["A"][0]["capability_tier"], "tier_s3")
        self.assertEqual(legacy["A"][0]["tier_taxonomy_version"], 2)
        _write_json(path, {
            "schema": cache.SCHEMA_V2,
            "tier_taxonomy_version": 2,
            "cached_at_epoch": time.time(),
            "pools": {
                "A": _shard(specs[0], [
                    {"model_id": "m-v2", "capability_tier": "tier_s2"}],
                    cached_at=time.time()),
            },
        })
        v2 = rmp.cached_pool_models(self.root)
        self.assertEqual(v2["A"][0]["capability_tier"], "tier_s2")

        runtime = self._runtime()
        runtime.mkdir(parents=True, exist_ok=True)
        _write_json(runtime / "model-probes.json", {
            "schema": "model-probes/1", "probes": specs})
        stale_epoch = time.time() - 10000
        _write_json(path, {
            "schema": cache.SCHEMA_V2,
            "cached_at_epoch": stale_epoch,
            "pools": {
                "A": _shard(specs[0], [
                    {"model_id": "m-stale", "capability_tier": "tier_s2"}],
                    cached_at=stale_epoch),
            },
        })
        rmp._CACHE.clear()
        live, stale = rmp.read_cached_probe_models(self.root, ttl_sec=60)
        self.assertEqual(live, {})
        self.assertEqual(stale["A"][0]["capability_tier"], "tier_s3")

    def test_global_fallback_normalizes_and_probe_all_pools_reuses(self):
        root_b = self.tmp / "repo-b"
        (root_b / ".git" / "synodx").mkdir(parents=True)
        counter = self.tmp / "ran.txt"
        script = (
            "from pathlib import Path; "
            f"Path({json.dumps(str(counter))}).write_text('x', encoding='utf-8'); "
            "print('model 1')"
        )
        spec = {
            "pool": "G",
            "source": {"kind": "command", "argv": [sys.executable, "-c", script]},
            "parse": {"kind": "lines_regex", "pattern": r"model\s+(\S+)"},
        }
        specs_file = self.tmp / "fallback-specs.json"
        _write_json(specs_file, {"schema": "model-probes/1", "probes": [spec]})
        now = time.time()
        global_path = cache.global_catalog_cache_path(self.home)
        _write_json(global_path, {
            "schema": cache.SCHEMA_V2,
            "cached_at_epoch": now,
            "pools": {
                "G": _shard(spec, [
                    {"model_id": "m-global", "capability_tier": "tier_s2"}],
                    cached_at=now),
            },
        })
        loaded = cache.load_catalog_cache(
            root_b, specs=[spec], ttl_sec=300)
        self.assertEqual(loaded["G"]["models"][0]["capability_tier"], "tier_s3")
        rmp._CACHE.clear()
        probed = rmp.probe_all_pools(
            root_b, ttl_sec=300, fallback_paths=(specs_file,))
        self.assertEqual(probed["G"]["models"][0]["capability_tier"], "tier_s3")
        self.assertFalse(counter.exists())


class ConfigMultiplierTaxonomyTests(_TempProjectCase):
    def setUp(self):
        super().setUp()
        self.global_path = self.tmp / "global-config.json"
        self.project_path = self.tmp / "project-config.json"

    def _paths(self):
        return {
            "global_config_path": self.global_path,
            "project_config_path": self.project_path,
        }

    def _write_baseline(self):
        _write_json(self.global_path, {
            "schema": lcm.GLOBAL_USER_CONFIG_SCHEMA,
            "model_credit_multipliers": {"tier_s": 2.0, "tier_s2": 1.0},
        })
        _write_json(self.project_path, {
            "schema": lcm.PROJECT_COOP_CONFIG_SCHEMA,
            "tier_taxonomy_version": 2,
            "model_credit_multipliers": {"tier_s2": 0.5, "tier_s3": 0.25},
        })

    def _assert_cas_delete(self, patch, expected):
        self._write_baseline()
        paths = self._paths()
        preview = lcm.preview_config_patch(
            self.root, patch, target_scope="project", **paths)
        self.assertEqual(
            preview["next_effective"]["model_credit_multipliers"], expected)
        applied = lcm.apply_config_patch(
            self.root, patch, target_scope="project",
            expected_sha256=preview["base_sha256"], **paths)
        self.assertTrue(applied["applied"])
        self.assertEqual(
            applied["effective_config"]["effective"]["model_credit_multipliers"],
            expected)
        saved = _read_json(self.project_path)
        self.assertEqual(saved["tier_taxonomy_version"], 2)
        before = self.project_path.read_bytes()
        with self.assertRaises(lcm.LayeredConfigError) as stale:
            lcm.apply_config_patch(
                self.root, patch, target_scope="project",
                expected_sha256=preview["base_sha256"], **paths)
        self.assertEqual(stale.exception.code, "config_cas_conflict")
        self.assertEqual(self.project_path.read_bytes(), before)

    def test_unversioned_tier_s2_null_deletes_only_s3(self):
        self._assert_cas_delete(
            {"model_credit_multipliers": {"tier_s2": None}},
            {"tier_s2": 0.5, "tier_s3": 1.0},
        )

    def test_unversioned_tier_s_null_deletes_only_s2(self):
        self._assert_cas_delete(
            {"model_credit_multipliers": {"tier_s": None}},
            {"tier_s2": 2.0, "tier_s3": 0.25},
        )

    def test_explicit_v2_tier_s2_null_deletes_only_s2(self):
        self._assert_cas_delete(
            {"tier_taxonomy_version": 2,
             "model_credit_multipliers": {"tier_s2": None}},
            {"tier_s2": 2.0, "tier_s3": 0.25},
        )

    def test_v1_dual_tier_migration_cross_layer_and_zero_multiplier(self):
        _write_json(self.global_path, {
            "schema": lcm.GLOBAL_USER_CONFIG_SCHEMA,
            "model_credit_multipliers": {"tier_s": 2.0, "tier_s2": 1.0},
        })
        view = lcm.load_effective_config(self.root, **self._paths())
        self.assertEqual(view["effective"]["model_credit_multipliers"],
                         {"tier_s2": 2.0, "tier_s3": 1.0})
        _write_json(self.project_path, {
            "schema": lcm.PROJECT_COOP_CONFIG_SCHEMA,
            "tier_taxonomy_version": 2,
            "model_credit_multipliers": {"tier_s2": 0.5},
        })
        merged = lcm.load_effective_config(self.root, **self._paths())
        self.assertEqual(
            merged["effective"]["model_credit_multipliers"],
            {"tier_s2": 0.5, "tier_s3": 1.0})
        _write_json(self.project_path, {
            "schema": lcm.PROJECT_COOP_CONFIG_SCHEMA,
        })
        preview = lcm.preview_config_patch(
            self.root,
            {"tier_taxonomy_version": 2,
             "model_credit_multipliers": {"tier_s2": 0.0}},
            target_scope="project", **self._paths())
        self.assertEqual(
            preview["next_effective"]["model_credit_multipliers"]["tier_s2"],
            0.0)
        normalized = normalize_model_credit_multipliers(
            {"tier_s": 2.0, "tier_s2": 1.0}, taxonomy_version=1)
        self.assertEqual(normalized, {"tier_s2": 2.0, "tier_s3": 1.0})
        self.assertEqual(normalize_model_credit_multipliers(
            {"tier_s2": 0.0}, taxonomy_version=2), {"tier_s2": 0.0})

    def test_v2_same_patch_tier_alias_conflict_fails_closed(self):
        self._write_baseline()
        paths = self._paths()
        before = self.project_path.read_bytes()
        patch = {
            "tier_taxonomy_version": 2,
            "model_credit_multipliers": {"tier_s": 1.0, "tier_s2": 2.0},
        }
        with self.assertRaises(lcm.LayeredConfigError) as caught:
            lcm.preview_config_patch(
                self.root, patch, target_scope="project", **paths)
        self.assertEqual(
            caught.exception.code, "model_credit_multipliers_invalid")
        with self.assertRaises(lcm.LayeredConfigError) as applied:
            lcm.apply_config_patch(
                self.root, patch, target_scope="project",
                require_cas=False, **paths)
        self.assertEqual(
            applied.exception.code, "model_credit_multipliers_invalid")
        self.assertEqual(self.project_path.read_bytes(), before)


class DiscoveryMatrixAndAuditChainTests(_TempProjectCase):
    def test_summarize_discovered_candidates_handles_generation_matrix(self):
        unversioned = routes.summarize_discovered_candidates({
            "models": [
                {"pool": "p-u", "model_id": "m-s", "runtime": "p-u",
                 "capability_tier": "tier_s"},
                {"pool": "p-u", "model_id": "m-s2", "runtime": "p-u",
                 "capability_tier": "tier_s2"},
            ],
        })
        by_model = {row["model_id"]: row for row in unversioned}
        self.assertEqual(by_model["m-s"]["capability_tier"], "tier_s2")
        self.assertEqual(by_model["m-s2"]["capability_tier"], "tier_s3")
        for row in by_model.values():
            self.assertEqual(row["tier_taxonomy_version"], 2)

        top_v2 = routes.summarize_discovered_candidates({
            "tier_taxonomy_version": 2,
            "models": [
                {"pool": "p-t", "model_id": "m-top", "runtime": "p-t",
                 "capability_tier": "tier_s2"},
                {"pool": "p-t", "model_id": "m-mixed-v1", "runtime": "p-t",
                 "capability_tier": "tier_s2", "tier_taxonomy_version": 1},
            ],
        })
        top_map = {row["model_id"]: row for row in top_v2}
        self.assertEqual(top_map["m-top"]["capability_tier"], "tier_s2")
        self.assertEqual(top_map["m-mixed-v1"]["capability_tier"], "tier_s3")
        for row in top_map.values():
            self.assertEqual(row["tier_taxonomy_version"], 2)

        item_v2 = routes.summarize_discovered_candidates({
            "models": [
                {"pool": "p-i", "model_id": "m-item", "runtime": "p-i",
                 "capability_tier": "tier_s2", "tier_taxonomy_version": 2},
            ],
        })
        self.assertEqual(item_v2[0]["capability_tier"], "tier_s2")
        self.assertEqual(item_v2[0]["tier_taxonomy_version"], 2)

    def test_apply_probes_status_ok_preserves_generation_and_eligibility(self):
        listing = self.tmp / "probe-list.json"
        _write_json(listing, {"items": [{"id": "m-legacy-s"}, {"id": "m-legacy-s2"}]})
        spec = {
            "pool": "p-live",
            "source": {"kind": "json_file", "path": str(listing)},
            "parse": {"kind": "json_list", "list_key": "items", "id_key": "id"},
            "tier_rules": [
                {"contains": "legacy-s2", "tier": "tier_s2"},
                {"contains": "legacy-s", "tier": "tier_s"},
            ],
        }
        result = rmp.probe_pool(spec)
        rows, public = routes._apply_probes([], {"p-live": result})
        self.assertEqual(public["p-live"]["status"], "ok")
        by_model = {row["model_id"]: row for row in rows}
        self.assertEqual(by_model["m-legacy-s"]["capability_tier"], "tier_s2")
        self.assertEqual(by_model["m-legacy-s2"]["capability_tier"], "tier_s3")
        for row in by_model.values():
            self.assertEqual(row["source"], "live_probe")
            self.assertEqual(row["tier_taxonomy_version"], 2)
        self.assertEqual(AUDIT_RANK[by_model["m-legacy-s"]["capability_tier"]], 2)
        self.assertEqual(AUDIT_RANK[by_model["m-legacy-s2"]["capability_tier"]], 1)
        effective = _degraded_effective()
        sd = _shortage_decision("REVIEW-1", "tier_s2", "p-live:m-legacy-s")
        self.assertTrue(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", by_model["m-legacy-s"]["capability_tier"],
            shortage_decision=sd, profile_id="p-live:m-legacy-s",
            policy_digest="d" * 64))
        sd3 = _shortage_decision("REVIEW-1", "tier_s3", "p-live:m-legacy-s2")
        self.assertFalse(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", by_model["m-legacy-s2"]["capability_tier"],
            shortage_decision=sd3, profile_id="p-live:m-legacy-s2",
            policy_digest="d" * 64))

    def _seed_scan_project(self):
        runtime = self._runtime()
        runtime.mkdir(parents=True, exist_ok=True)
        _write_json(runtime / "discovered-models.json", {
            "tier_taxonomy_version": 2,
            "models": [
                {"pool": "p-exec", "model_id": "m-exec", "runtime": "p-exec",
                 "origin_family": "fam-exec", "capability_tier": "tier_e1"},
                {"pool": "p-author", "model_id": "m-author", "runtime": "p-author",
                 "origin_family": "fam-exec", "capability_tier": "tier_s1"},
                {"pool": "p-a", "model_id": "m-a", "runtime": "p-a",
                 "origin_family": "fam-a", "capability_tier": "tier_s1"},
                {"pool": "p-b", "model_id": "m-b", "runtime": "p-b",
                 "origin_family": "fam-b", "capability_tier": "tier_s1"},
                {"pool": "p-top", "model_id": "m-top", "runtime": "p-top",
                 "origin_family": "fam-t", "capability_tier": "tier_s2"},
                {"pool": "p-mixed", "model_id": "m-mixed", "runtime": "p-mixed",
                 "origin_family": "fam-m", "capability_tier": "tier_s2",
                 "tier_taxonomy_version": 1},
                {"pool": "p-legacy", "model_id": "m-legacy-s",
                 "runtime": "p-legacy", "origin_family": "fam-c",
                 "capability_tier": "tier_s1"},
                {"pool": "p-legacy", "model_id": "m-legacy-s2",
                 "runtime": "p-legacy", "origin_family": "fam-d",
                 "capability_tier": "tier_s1"},
            ],
        })
        candidates = self.tmp / "candidates.json"
        _write_json(candidates, {"candidates": [
            {"pool": "p-unv", "model_id": "m-unv", "runtime": "p-unv",
             "origin_family": "fam-u", "capability_tier": "tier_s"},
            {"pool": "p-item", "model_id": "m-item", "runtime": "p-item",
             "origin_family": "fam-i", "capability_tier": "tier_s2",
             "tier_taxonomy_version": 2},
            {"pool": "p-unv-s3", "model_id": "m-unv-s3", "runtime": "p-unv-s3",
             "origin_family": "fam-v", "capability_tier": "tier_s2"},
        ]})
        listing = self.tmp / "live-models.json"
        _write_json(listing, {"items": [{"id": "m-legacy-s"}, {"id": "m-legacy-s2"}]})
        probe_spec = {
            "pool": "p-legacy",
            "source": {"kind": "json_file", "path": str(listing)},
            "parse": {"kind": "json_list", "list_key": "items", "id_key": "id"},
            "tier_rules": [
                {"contains": "legacy-s2", "tier": "tier_s2"},
                {"contains": "legacy-s", "tier": "tier_s"},
            ],
        }
        _write_json(runtime / "model-probes.json", {
            "schema": "model-probes/1", "probes": [probe_spec]})
        return candidates

    def _select_chain(self, models, *, now_ts=1100):
        executors = []
        for row in build_selection_catalog(models):
            is_exec = row["backend_pool_id"] == "p-exec"
            executors.append({
                "pool": row["backend_pool_id"], "model_id": row["model_id"],
                "modes": ["work", "ask"] if is_exec else ["ask"],
                "declared_readonly": not is_exec,
                "argv_template": [sys.executable, "-c", ""],
            })
            record_evidence(
                self.root, pool=row["backend_pool_id"], model=row["model_id"],
                evidence_tier=("verified_isolated_write" if is_exec
                               else "verified_readonly_invocation"),
                now_ts=1000, ttl_seconds=5000)
        quota = {
            (row["backend_pool_id"], row["model_id"]):
                {"quota_exhausted": False, "credit_multiplier": 0.0}
            for row in build_selection_catalog(models)
        }
        policy = validate_selection_policy({
            "audit_role_min_tiers": {
                "REVIEW-1": "tier_s1", "REVIEW-2": "tier_s1",
                "SUP-1": "tier_s1",
            },
        })
        return select_seats(
            self.root, models=models, selection_policy=policy,
            executors=executors, exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            author_families=("fam-author",), now_ts=now_ts,
            quota_evidence=quota, model_credit_multipliers={},
            prober=lambda items, **kwargs: [],
            audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
            advisory_seats_enabled=True, advisory_seat_count=1,
            degraded_audit_fallback_tiers=("tier_s2",),
        )

    def test_scan_catalog_audit_end_to_end_live_probe_generations(self):
        candidates = self._seed_scan_project()
        rmp._CACHE.clear()
        scan = routes.run_control_center_scan(
            self.root, effective_config={"pool_gates": {}},
            candidates_path=candidates, force_probe=True)
        rows = {(row["pool"], row["model_id"]): row for row in scan["models"]}
        expected = {
            ("p-unv", "m-unv"): ("tier_s2", "summarize"),
            ("p-unv-s3", "m-unv-s3"): ("tier_s3", "summarize"),
            ("p-item", "m-item"): ("tier_s2", "summarize"),
            ("p-top", "m-top"): ("tier_s2", "summarize"),
            ("p-mixed", "m-mixed"): ("tier_s3", "summarize"),
            ("p-legacy", "m-legacy-s"): ("tier_s2", "live_probe"),
            ("p-legacy", "m-legacy-s2"): ("tier_s3", "live_probe"),
        }
        for key, (tier, _source) in expected.items():
            self.assertEqual(rows[key]["capability_tier"], tier, key)
            self.assertEqual(rows[key]["tier_taxonomy_version"], 2, key)
        live_rows = {(r["pool"], r["model_id"]): r for r in scan["models"]
                     if r.get("source") == "live_probe"}
        self.assertEqual(live_rows[("p-legacy", "m-legacy-s")]["capability_tier"],
                         "tier_s2")
        self.assertEqual(live_rows[("p-legacy", "m-legacy-s2")]["capability_tier"],
                         "tier_s3")
        catalog = build_selection_catalog(scan["models"])
        profile_map = {(p["backend_pool_id"], p["model_id"]): p for p in catalog}
        for key, (tier, _source) in expected.items():
            self.assertEqual(profile_map[key]["capability_tier"], tier, key)
            self.assertEqual(profile_map[key]["tier_taxonomy_version"], 2, key)
        selection = self._select_chain(scan["models"])
        self.assertTrue(selection["ok"], selection.get("hold"))
        audit = selection["audit_seats"]
        self.assertTrue(all(seat["tier"] in {"tier_s1", "tier_s2"}
                            for seat in audit))
        self.assertTrue(any(seat["tier"] == "tier_s2" for seat in audit))
        degraded = [
            seat for seat in audit
            if seat["pool"] == "p-legacy" and seat["model"] == "m-legacy-s2"]
        self.assertEqual(degraded, [])
        qsr = selection["quorum_shortage_resolution"]
        self.assertTrue(qsr["triggered"])
        self.assertEqual(qsr["degraded_seats"][0]["tier"], "tier_s2")

        only_s3 = [row for row in scan["models"]
                   if (row["pool"], row["model_id"]) not in {
                       ("p-unv", "m-unv"), ("p-item", "m-item"),
                       ("p-top", "m-top"), ("p-legacy", "m-legacy-s")}]
        rejected = self._select_chain(only_s3)
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected.get("audit_seats", []), [])

    def test_offline_matrix_metadata_index_and_persisted_models_fallback(self):
        matrix_path = resolve_project_matrix_path(self.root)
        document = {
            "tier_taxonomy_version": 2,
            "models": {
                encode_model_key("p", "m-top-v2"): {
                    "pool": "p", "model_id": "m-top-v2",
                    "probed_capability_tier": "tier_s2"},
                encode_model_key("p", "m-item-v1"): {
                    "pool": "p", "model_id": "m-item-v1",
                    "probed_capability_tier": "tier_s2",
                    "tier_taxonomy_version": 1},
                encode_model_key("p", "m-legacy"): {
                    "pool": "p", "model_id": "m-legacy",
                    "capability_tier": "tier_s2"},
            },
        }
        _write_json(matrix_path, document)
        index = pcm.load_model_metadata_index(self.root)
        self.assertEqual(index[("p", "m-top-v2")]["capability_tier"], "tier_s2")
        self.assertEqual(index[("p", "m-item-v1")]["capability_tier"], "tier_s3")
        self.assertEqual(index[("p", "m-legacy")]["capability_tier"], "tier_s2")
        for row in index.values():
            self.assertEqual(row["tier_taxonomy_version"], 2)

        unversioned_doc = {
            "models": {
                encode_model_key("p", "m1"): {
                    "pool": "p", "model_id": "m1",
                    "probed_capability_tier": "tier_s"},
                encode_model_key("p", "m2"): {
                    "pool": "p", "model_id": "m2",
                    "probed_capability_tier": "tier_s2"},
            },
        }
        persisted = pcm._persisted_models(unversioned_doc)
        self.assertEqual(persisted["p"][0]["capability_tier"], "tier_s2")
        self.assertEqual(persisted["p"][1]["capability_tier"], "tier_s3")
        for row in persisted["p"]:
            self.assertEqual(row["tier_taxonomy_version"], 2)


class AuditWaveAndGateTaxonomyTests(_TempProjectCase):
    def _model(self, pool, mid, family, tier="tier_s1", version=None):
        row = {
            "pool": pool, "model_id": mid, "runtime": pool,
            "origin_family": family, "capability_tier": tier,
        }
        if version is not None:
            row["tier_taxonomy_version"] = version
        return row

    def _seed_readonly(self, models):
        for row in models:
            record_evidence(
                self.root, pool=row["pool"], model=row["model_id"],
                evidence_tier="verified_readonly_invocation",
                now_ts=12245, ttl_seconds=5000)

    def _author_receipt(self, wp_id, family, profile_id):
        payload = {
            "schema": "dispatch-receipt/1",
            "dispatch_id": f"dsp-{wp_id}",
            "status": "dispatched",
            "code_anchor": "a" * 40,
            "prompt": {"task_file": f"{wp_id.lower()}-01.md",
                       "sha256": "a" * 64},
            "seats": {"execution": [{
                "family": family, "profile_id": profile_id,
                "role": "EXEC-E1"}]},
            "execution": {"exit_code": 0, "semantic_state": "ok",
                          "ran_seat_role": "EXEC-E1"},
        }
        path = self.tmp / "author-receipts" / f"{wp_id}.json"
        _write_json(path, payload)
        return path

    def _audit_request(self, wp_id, role, anchor, out_dir, policy_path):
        _write_json(out_dir / f"{wp_id}-task.md", {"task": wp_id})
        inline = out_dir / f"{wp_id}-{role}-inline.md"
        inline.write_text(f"inline {role}\n", encoding="utf-8")
        return SimpleNamespace(
            project_root=str(self.root), wp_id=wp_id, slice_id="slice-1",
            code_anchor=anchor, policy=str(policy_path),
            task_file=str(out_dir / f"{wp_id}-task.md"),
            inline_file=str(inline),
            raw_output=str(out_dir / f"{wp_id}-{role}-raw.txt"),
            receipt=str(out_dir / f"{wp_id}-{role}-dispatch.json"),
            wp_audit_receipt=str(out_dir / f"{wp_id}-{role}-wp.json"),
            audit_exec_seat=role, audit_seat_pool=None, audit_seat_model=None,
            json=True,
        )

    def _package(self, wp_id, author_path, policy_path):
        anchor = "a" * 40
        out_dir = self.tmp / "audit-out" / wp_id
        roles = ("REVIEW-1", "REVIEW-2", "SUP-1")
        requests = {
            role: self._audit_request(
                wp_id, role, anchor, out_dir, policy_path)
            for role in roles
        }
        raw = author_path.read_bytes()
        payload = _read_json(author_path)
        binding = {
            "receipt_sha256": __import__("hashlib").sha256(raw).hexdigest(),
            "prompt_sha256": payload["prompt"]["sha256"],
            "code_anchor": payload["code_anchor"],
        }
        return {
            "authors": [str(author_path)],
            "author_bindings": [binding],
            "extra_families": [],
            "requests": requests,
        }

    def _write_dispatch_receipt(self, args, seat):
        role = args.audit_exec_seat
        is_adv = role.startswith("ADVISORY")
        raw_text = f"{'ADVISORY_VERDICT' if is_adv else 'VERDICT'}: PASS\n"
        raw_path = Path(str(args.raw_output))
        raw_path.write_text(raw_text, encoding="utf-8")
        import hashlib
        raw_bytes = raw_path.read_bytes()
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        task_path = Path(str(args.task_file))
        task_bytes = task_path.read_bytes()
        task_sha = hashlib.sha256(task_bytes).hexdigest()
        seat_tier = seat.get("capability_tier", "tier_s1")
        seat_obj = {
            "role": role, "pool": seat["pool"],
            "model_id": seat["model_id"],
            "family": seat["origin_family"],
            "tier": seat_tier, "tier_taxonomy_version": 2,
            "profile_id": seat["profile_id"],
            "voting_weight": 0 if is_adv else 1,
            "advisory_only": is_adv,
        }
        dispatch_payload = {
            "schema": "dispatch-receipt/1", "dispatch_kind": "audit",
            "mode": "ask", "status": "dispatched",
            "prompt": {
                "task_file": str(task_path), "sha256": task_sha,
                "bytes": len(task_bytes),
            },
            "execution": {
                "exit_code": 0, "semantic_state": "ok",
                "executed_seat": seat_obj,
            },
            "output": {
                "file": str(raw_path), "bytes": len(raw_bytes),
                "sha256": raw_sha,
            },
        }
        view = dc._config_view_for_args(
            Path(str(args.project_root)).resolve(), args)
        wp_payload = {
            "schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2,
            "slice_id": args.slice_id, "wp_id": args.wp_id,
            "code_anchor_commit": args.code_anchor,
            "effective_policy_digest": daw._effective_policy_digest(view),
            "seat": seat_obj, "tier": seat_tier,
            "voting_weight": 0 if is_adv else 1, "advisory_only": is_adv,
            "verdict": "PASS", "open_blockers": 0,
            "raw_receipt_path": str(raw_path),
            "raw_receipt_sha256": raw_sha,
            "audit_dispatch_receipt_path": str(args.receipt),
        }
        _write_json(Path(str(args.wp_audit_receipt)), wp_payload)
        return dispatch_payload, 0

    def _write_wave_spec(self, policy_path):
        author = self._author_receipt("WP-7", "fam-exec", "p-exec:m-exec")
        package = self._package("WP-7", author, policy_path)
        requests = {
            role: {
                key: val for key, val in vars(req).items()
                if key in cli_commands._AUDIT_WAVE_REQ_KEYS
                and val is not None
            }
            for role, req in package["requests"].items()
        }
        spec_path = self.tmp / "wave-spec.json"
        _write_json(spec_path, {
            "schema": "audit-wave-spec/1",
            "project_root": str(self.root),
            "packages": {"WP-7": {
                "authors": package["authors"],
                "author_bindings": package["author_bindings"],
                "extra_families": [],
                "requests": requests,
            }},
        })
        return spec_path

    def _wave_selector(self, models, policy_dict):
        selection_policy = validate_selection_policy({
            "audit_role_min_tiers": {
                "REVIEW": "tier_s1", "SUP": "tier_s1"},
            "advisory_paid_cost_cap_ratio": 1.0,
        })
        quota = {
            (row["pool"], row["model_id"]):
                {"quota_exhausted": False, "credit_multiplier": 0.0}
            for row in models
        }
        executors = [{
            "pool": row["pool"], "model_id": row["model_id"],
            "modes": ["ask"], "declared_readonly": True,
        } for row in models]
        strategy = policy_dict.get(
            "audit_quorum_shortage_strategy", "strict_hold")
        fallback = tuple(policy_dict.get(
            "degraded_audit_fallback_tiers", ("tier_s2",)))

        def _select(_req, roles, excluded, busy, limits):
            token = ds.AUDIT_OCCUPANCY.set(
                (frozenset(busy or ()), dict(limits or {})))
            try:
                return ds.select_seats(
                    self.root, models=models,
                    selection_policy=selection_policy,
                    executors=executors, exec_roles=(),
                    audit_roles=tuple(roles),
                    author_families=tuple(excluded), now_ts=12345,
                    quota_evidence=quota, model_credit_multipliers={},
                    prober=lambda _items, **_kw: [],
                    pool_coverage_probe=False,
                    audit_quorum_shortage_strategy=strategy,
                    advisory_seats_enabled=True, advisory_seat_count=1,
                    degraded_audit_fallback_tiers=fallback,
                    formal_audit_families=frozenset(
                        daw._FORMAL_AUDIT_FAMILIES_CTX.get() or ()),
                    exclude_profiles=frozenset(
                        daw._EXCLUDE_PROFILES_CTX.get() or ()),
                    **daw._capability_select_kwargs(
                        roles, daw._ROLE_REQUIREMENTS_CTX.get()),
                )
            finally:
                ds.AUDIT_OCCUPANCY.reset(token)
        return _select

    def _recording_wave_dispatch(self, models):
        def _dispatch(args):
            row = next(
                item for item in models if item["pool"] == args.audit_seat_pool)
            ns = SimpleNamespace(**vars(args))
            for attr in ("project_root", "policy", "task_file",
                         "raw_output", "receipt", "wp_audit_receipt"):
                value = getattr(ns, attr, None)
                if value is not None:
                    setattr(ns, attr, str(value))
            seat = {
                "pool": args.audit_seat_pool, "model_id": args.audit_seat_model,
                "origin_family": row["origin_family"],
                "capability_tier": row["capability_tier"],
                "profile_id": f"{args.audit_seat_pool}:{args.audit_seat_model}",
            }
            return self._write_dispatch_receipt(ns, seat)
        return _dispatch

    def _run_cli_audit_wave(self, models, policy_dict):
        policy_path = self.tmp / "policy.json"
        _write_json(policy_path, policy_dict)
        spec_path = self._write_wave_spec(policy_path)
        out_path = self.tmp / "wave-output.json"
        orch = SimpleNamespace(
            root=self.root, models=list(models),
            pool_tracker=SimpleNamespace(
                effective_limits=lambda pool_ids, **kw: {
                    p: 3 - int((kw.get("active_in_flight") or {}).get(p, 0))
                    for p in pool_ids}),
            claim_manager=SimpleNamespace(global_max_parallel=4),
            _merged_in_flight=lambda: (frozenset(), {}),
            stage_status=lambda _sid: {"in_flight": (frozenset(), {})},
        )
        buf = io.StringIO()
        with mock.patch.object(
                cli_commands, "_build_audit_wave_orchestrator",
                return_value=orch), mock.patch.object(
                    daw, "_select_remaining",
                    side_effect=self._wave_selector(models, policy_dict)), \
             mock.patch.object(
                    dc, "_dispatch_audit",
                    side_effect=self._recording_wave_dispatch(models)), \
             contextlib.redirect_stdout(buf):
            code = cli.main([
                "audit-wave", "--project-root", str(self.root),
                "--spec", str(spec_path), "--output", str(out_path),
            ])
        payload = _read_json(out_path) if out_path.exists() else None
        return code, payload

    def _verify_reloaded_wave(self, payload, policy_dict):
        root = self.root
        wp = payload["packages"]["WP-7"]
        dec = payload["shortage_decisions"]["WP-7"]
        snap_path = root / "wave-snapshot.json"
        _write_json(snap_path, dec["capability_snapshot"])
        audit_records, advisory_records = [], []
        for role, entry in wp["seats"].items():
            seat = {
                "role": role, "pool": entry["pool"],
                "model_id": entry["model_id"],
                "family": entry["origin_family"], "tier": entry["tier"],
                "profile_id": entry["profile_id"],
            }
            if role.startswith("ADVISORY"):
                advisory_records.append({
                    "valid": True, "role": role, "seat": seat,
                    "profile_id": entry["profile_id"], "voting_weight": 0,
                    "execution_channel": "synodx_cli",
                    "shortage_eligible": True,
                })
            else:
                audit_records.append({
                    "valid": True, "role": role, "seat": seat,
                    "profile_id": entry["profile_id"],
                })
        att = {
            "wp_id": "WP-7", "strategy": dec["strategy"],
            "tier_taxonomy_version": 2,
            "effective_policy_digest": dec["effective_policy_digest"],
            "capability_snapshot_ref": "wave-snapshot.json",
            "capability_snapshot_digest":
                dec["capability_snapshot"]["capability_snapshot_digest"],
            "allocation_decision_id": dec["allocation_decision_id"],
            "effective_quorum": dec["effective_quorum"],
            "shortage_floor_quorum": dec["shortage_floor_quorum"],
            "degraded_fallback_tiers": dec.get("degraded_fallback_tiers"),
            "degraded_seats": dec.get("degraded_seats"),
        }
        policy_ctx = {"effective": {
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            **policy_dict,
        }}
        ctx = {
            "request_dir": root, "repo_root": root,
            "effective_digest": dec["effective_policy_digest"],
            "ref_ts": 12345, "disabled_pools": frozenset(),
        }
        violations = []
        effective_q = gate._verify_quorum_shortage_attestation(
            att, "WP-7", (2, 1), audit_records, advisory_records,
            policy_ctx, {"fam-exec"}, ctx, violations)
        return effective_q, violations

    def test_audit_wave_cli_output_disk_roundtrip_and_shortage_recheck(self):
        models = [
            self._model("p-a1", "m-a1", "fam-a", "tier_s1", 2),
            self._model("p-a2", "m-a2", "fam-a", "tier_s1", 2),
            self._model("p-b1", "m-b1", "fam-b", "tier_s1", 2),
        ]
        self._seed_readonly(models)
        policy_dict = {
            "tier_taxonomy_version": 2,
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "advisory_seats_enabled": True, "advisory_seat_count": 1,
            "advisory_paid_cost_cap_ratio": 1.0,
            "degraded_audit_fallback_tiers": ["tier_s2"],
        }
        code, payload = self._run_cli_audit_wave(models, policy_dict)
        self.assertEqual(code, 0, payload)
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload["tier_taxonomy_version"], 2)
        self.assertEqual(payload["status"], "completed")
        wp = payload["packages"]["WP-7"]
        self.assertTrue(wp["shortage_triggered"])
        for entry in wp["seats"].values():
            self.assertEqual(entry["tier_taxonomy_version"], 2)
            self.assertEqual(entry["status"], "completed")
        self.assertIn("shortage_decisions", payload)
        self.assertEqual(
            daw._seat_metadata({
                "pool": "p", "model_id": "m", "tier": "tier_s2",
                "tier_taxonomy_version": 2})["tier"], "tier_s2")
        self.assertEqual(
            daw._seat_metadata({
                "pool": "p", "model_id": "m", "tier": "tier_s2"})["tier"],
            "tier_s3")
        effective_q, violations = self._verify_reloaded_wave(
            payload, policy_dict)
        self.assertEqual(violations, [])
        self.assertEqual(
            tuple(effective_q),
            tuple(payload["shortage_decisions"]["WP-7"]["effective_quorum"]))

    def test_cli_candidates_top_level_version_propagation(self):
        data = {
            "tier_taxonomy_version": 2,
            "candidates": [
                {"pool": "p", "model_id": "m1", "capability_tier": "tier_s2"},
                {"pool": "p", "model_id": "m2", "capability_tier": "tier_s2",
                 "tier_taxonomy_version": 1},
            ],
        }
        propagated = cli_commands._propagate_candidates_taxonomy_version(data)
        self.assertEqual(propagated[0]["tier_taxonomy_version"], 2)
        self.assertEqual(propagated[1]["tier_taxonomy_version"], 1)
        no_version = cli_commands._propagate_candidates_taxonomy_version(
            {"candidates": [{"pool": "p", "model_id": "m"}]})
        self.assertNotIn("tier_taxonomy_version", no_version[0])

        project = self.root / "coordination" / "project-config.json"
        _write_json(project, {
            "schema": "project-coop-config/1", "project_id": "sample",
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
        })
        candidates = self.tmp / "candidates.json"
        _write_json(candidates, data)
        parser = argparse.ArgumentParser()
        cli_commands.register_product_subcommands(
            parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args([
            "allocate", "--candidates", str(candidates),
            "--project-root", str(self.root), "--now-ts", "1000",
            "--exec-roles", "EXEC-E1", "--audit-roles", "REVIEW-1",
        ])
        captured = {}

        def _fake_allocate(candidate_list, **kwargs):
            captured["candidates"] = candidate_list
            return {"exec_assignments": {}, "audit_assignments": {}}

        buf = io.StringIO()
        with mock.patch.object(
                cli_commands, "allocate_diverse_topology",
                side_effect=_fake_allocate), \
             contextlib.redirect_stdout(buf):
            code = cli_commands.execute_product_subcommand(args)
        self.assertEqual(code, 0, buf.getvalue())
        self.assertEqual(
            captured["candidates"][0]["tier_taxonomy_version"], 2)
        self.assertEqual(
            captured["candidates"][1]["tier_taxonomy_version"], 1)

    def test_gate_normal_flagship_rejects_s2_and_sup_never_degrades(self):
        violations = []
        gate._parse_audit_seat(
            {"role": "REVIEW-1", "pool": "p", "model_id": "m",
             "family": "fam-a", "tier": "tier_s2",
             "tier_taxonomy_version": 2},
            "WP-1", violations, container_version=2)
        self.assertTrue(any(v["code"] == "audit_tier_invalid"
                            for v in violations))
        for role in ("REVIEW-1", "SUP-1"):
            v = []
            gate._parse_audit_seat(
                {"role": role, "pool": "p", "model_id": "m",
                 "family": "fam-a", "tier": "tier_s2",
                 "tier_taxonomy_version": 2},
                "WP-1", v, degraded_tiers={"tier_s2", "tier_e1"},
                container_version=2)
            if role.startswith("SUP"):
                self.assertTrue(any(x["code"] == "audit_tier_invalid"
                                    for x in v))
            else:
                self.assertEqual(v, [])
        sd = _shortage_decision("SUP-1", "tier_s2", "p:m")
        self.assertFalse(dc._degraded_review_tier_allowed(
            _degraded_effective(), "SUP-1", "tier_s2",
            shortage_decision=sd, profile_id="p:m",
            policy_digest="d" * 64))

    def test_review_degraded_gate_requires_shortage_and_rejects_s3(self):
        effective = _degraded_effective()
        sd = _shortage_decision("REVIEW-1", "tier_s2", "p:m")
        self.assertFalse(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", "tier_s2", shortage_decision=None,
            profile_id="p:m", policy_digest="d" * 64))
        self.assertTrue(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", "tier_s2", shortage_decision=sd,
            profile_id="p:m", policy_digest="d" * 64))
        self.assertFalse(dc._degraded_review_tier_allowed(
            effective, "REVIEW-1", "tier_s3",
            shortage_decision=_shortage_decision(
                "REVIEW-1", "tier_s3", "p:m"),
            profile_id="p:m", policy_digest="d" * 64))
        v = []
        gate._parse_audit_seat(
            {"role": "REVIEW-1", "pool": "p", "model_id": "m",
             "family": "fam-a", "tier": "tier_s3",
             "tier_taxonomy_version": 2},
            "WP-1", v, degraded_tiers={"tier_s2", "tier_e1"},
            container_version=2)
        self.assertTrue(any(x["code"] == "audit_tier_invalid" for x in v))

    def test_disable_enforce_exec_le_audit_still_rejects_non_flagship_sup(self):
        runtime = self._runtime()
        runtime.mkdir(parents=True, exist_ok=True)
        script = self.tmp / "auditor.py"
        script.write_text(
            'import sys\nsys.stdin.buffer.read()\nprint("SUPPORT")\n',
            encoding="utf-8")
        model = {
            "pool": "pool-s", "model_id": "m-s2", "runtime": "pool-s",
            "origin_family": "fam-a", "capability_tier": "tier_s2",
            "tier_taxonomy_version": 2, "model_source": "official",
        }
        executor = {
            "pool": "pool-s", "model_id": "m-s2", "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [sys.executable, str(script)],
            "stdin_mode": "prompt",
        }
        _write_json(runtime / "discovered-models.json", {"models": [model]})
        _write_json(runtime / "turn-executors.json", {"executors": [executor]})
        _write_json(self.root / "coordination" / "project-config.json", {
            "schema": "project-coop-config/1", "project_id": "sample",
            "tier_taxonomy_version": 2,
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
            "capability_evidence_policy": {"enforce_exec_le_audit": False},
            "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
            "advisory_seats_enabled": True, "advisory_seat_count": 1,
            "degraded_audit_fallback_tiers": ["tier_s2"],
        })
        _write_json(self.root / "quota.json", {"entries": [{
            "pool": "pool-s", "model": "m-s2",
            "quota_exhausted": False, "credit_multiplier": 0.0}]})
        fingerprint = compute_executor_fingerprint(executor, mode="ask")
        record_evidence(
            self.root, pool="pool-s", model="m-s2",
            evidence_tier="verified_readonly_invocation",
            now_ts=12335, ttl_seconds=3600,
            executor_fingerprint=fingerprint,
            verified_tool_access="readonly_repo")
        task = self.tmp / "task.md"
        task.write_text("Audit task.\n", encoding="utf-8")
        parser = argparse.ArgumentParser()
        dc.register_dispatch_subcommand(
            parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(["dispatch",
            "--task-file", str(task), "--project-root", str(self.root),
            "--quota-evidence", str(self.root / "quota.json"),
            "--audit-exec-seat", "SUP-1",
            "--audit-seat-pool", "pool-s", "--audit-seat-model", "m-s2",
            "--author-family", "fam-author",
            "--raw-output", str(self.tmp / "raw.txt"),
            "--wp-audit-receipt", str(self.tmp / "wp.json"),
            "--wp-id", "WP-1", "--slice-id", "s1",
            "--code-anchor", "a" * 40,
            "--receipt", str(self.tmp / "disp.json"),
            "--now-ts", "12345", "--no-record-usage"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = dc.execute_dispatch_subcommand(args)
        self.assertEqual(code, 2, buf.getvalue())
        self.assertIn("audit_seat_tier_not_s1", buf.getvalue())
        self.assertFalse((self.tmp / "raw.txt").exists())
        self.assertTrue(self.root.exists())

    def test_r2_roster_v1_tier_s_matches_v2_tier_s2(self):
        roster_v1 = {
            "REVIEW-1": {
                "seat": "REVIEW-1", "origin_family": "fam-a",
                "capability_tier": "tier_s", "replacement": False,
            },
        }
        submission_v2 = {
            "seat": "REVIEW-1", "origin_family": "fam-a",
            "capability_tier": "tier_s2", "tier_taxonomy_version": 2,
            "replacement": False,
        }
        pcre._validate_r2_roster_claim(roster_v1, submission_v2)
        roster_v2 = {
            "REVIEW-1": {
                "seat": "REVIEW-1", "origin_family": "fam-a",
                "capability_tier": "tier_s2", "tier_taxonomy_version": 2,
                "replacement": False,
            },
        }
        submission_v1 = {
            "seat": "REVIEW-1", "origin_family": "fam-a",
            "capability_tier": "tier_s", "replacement": False,
        }
        pcre._validate_r2_roster_claim(roster_v2, submission_v1)
        with self.assertRaises(pcre.PlanCrossReviewEngineError) as caught:
            pcre._validate_r2_roster_claim(
                roster_v2,
                {**submission_v2, "capability_tier": "tier_s3"})
        self.assertEqual(caught.exception.code, "r2_seat_roster_mismatch")
        self.assertEqual(
            pcre._canonical_roster_tier_for_write(
                {"capability_tier": "tier_s"}), "tier_s2")
        self.assertEqual(
            pcre._canonical_roster_tier_for_write(
                {"capability_tier": "tier_s2", "tier_taxonomy_version": 2}),
            "tier_s2")


class EffectivePolicyDigestGoldenTests(_TempProjectCase):
    def setUp(self):
        super().setUp()
        self.effective = lcm.load_effective_config(
            self.root,
            global_config_path=self.tmp / "missing-global.json",
            project_config_path=self.tmp / "missing-project.json",
        )["effective"]

    def _payload(self, **overrides):
        data = copy.deepcopy(self.effective)
        data.update(overrides)
        return data

    def test_default_digest_golden(self):
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(self.effective),
            _DEFAULT_GOVERNANCE_DIGEST)

    def test_explicit_default_fallback_tiers_golden(self):
        v1 = self._payload(degraded_audit_fallback_tiers=["tier_s"])
        v1.pop("tier_taxonomy_version", None)
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v1),
            _DEFAULT_GOVERNANCE_DIGEST)
        v2 = self._payload(
            tier_taxonomy_version=2,
            degraded_audit_fallback_tiers=["tier_s2"])
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v2),
            _DEFAULT_GOVERNANCE_DIGEST)

    def test_mixed_fallback_tiers_golden(self):
        v1 = self._payload(
            degraded_audit_fallback_tiers=["tier_s", "tier_e1"])
        v1.pop("tier_taxonomy_version", None)
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v1),
            _MIXED_GOVERNANCE_DIGEST)
        v2 = self._payload(
            tier_taxonomy_version=2,
            degraded_audit_fallback_tiers=["tier_s2", "tier_e1"])
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v2),
            _MIXED_GOVERNANCE_DIGEST)

    def test_legacy_audit_role_min_tiers_golden(self):
        v1 = self._payload(
            degraded_audit_fallback_tiers=["tier_s"],
            audit_role_min_tiers={"REVIEW": "tier_s", "SUP": "tier_s"})
        v1.pop("tier_taxonomy_version", None)
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v1),
            _LEGACY_MIN_TIER_DIGEST)
        v2 = self._payload(
            tier_taxonomy_version=2,
            degraded_audit_fallback_tiers=["tier_s2"],
            audit_role_min_tiers={
                "REVIEW": "tier_s2", "SUP": "tier_s2"})
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(v2),
            _LEGACY_MIN_TIER_DIGEST)

    def test_require_plan_review_golden(self):
        with_plan = self._payload(require_plan_review=True)
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(with_plan),
            _REQUIRE_PLAN_REVIEW_DIGEST)
        without_plan = self._payload(require_plan_review=False)
        self.assertEqual(
            lcm.compute_effective_governance_policy_digest(without_plan),
            _DEFAULT_GOVERNANCE_DIGEST)


class PriorResolverVersionCombinationTests(unittest.TestCase):
    """TS1-R2-002: injected public prior resolver must not double-downgrade."""

    def test_resolve_public_prior_entry_then_derive_tier_no_double_downgrade(self):
        prior = {"m": {"prior_tier": "tier_s"}}
        self.assertEqual(
            derive_tier("m", prior=prior, allow_prior=True), "tier_s2")
        resolved = resolve_public_prior_entry(prior, "m")
        self.assertEqual(resolved["tier_taxonomy_version"],
                         CURRENT_TIER_TAXONOMY_VERSION)
        self.assertEqual(
            derive_tier(
                "m", prior=prior, allow_prior=True,
                prior_resolver=resolve_public_prior_entry),
            "tier_s2")


class MetaContractTests(unittest.TestCase):
    def test_all_functions_in_this_module_stay_within_100_lines(self):
        source = Path(__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines = node.end_lineno - node.lineno + 1
                self.assertLessEqual(
                    lines, 100,
                    f"{node.name} has {lines} physical lines")


if __name__ == "__main__":
    unittest.main()
