"""Tests for Track B Phase 2: online calibration, full-candidate replay, impact analysis, pricing-catalog/1."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli import cli
from synodx.interfaces.dashboard.dashboard_snapshot_service import preview_dashboard_config
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.governance.code_size_and_bloat_gate import audit_python_size_and_bloat
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.policy.config.config_impact_analysis import (
    CONFIG_IMPACT_ANALYSIS_SCHEMA,
    build_config_impact_analysis,
)
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config, preview_config_patch
from synodx.policy.routing.cost_pricing_catalog import load_pricing_catalog
from synodx.policy.routing.full_candidate_replay import (
    FULL_CANDIDATE_REPLAY_SCHEMA,
    TOLERANCE_BAND_CALIBRATION_SCHEMA,
    calibrate_cost_tolerance_band,
    evaluate_full_candidate_replay,
)
from synodx.policy.routing.online_calibration_policy import (
    ONLINE_CALIBRATION_SCHEMA,
    OnlineCalibrationPolicyError,
    evaluate_online_calibration,
    lookup_arm_calibration,
    normalize_online_calibration_policy,
)
from synodx.storage.analytics.analytics_pricing_catalog import resolve_local_pricing_context
from synodx.storage.analytics.dispatch_analytics import (
    build_full_candidate_replay_report,
    build_pareto_calibration_report,
    build_scheduler_v2_calibration_report,
    resolve_dispatch_telemetry_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _cand(pool: str, model: str, family: str, *, tier: str = "tier_e2",
          credit: float = 0.2, perm: str = "verified_isolated_worktree_write",
          ev_tier: str = "verified_isolated_write") -> dict:
    return {
        "profile_id": f"{pool}:{model}:{perm}",
        "backend_pool_id": pool,
        "account_group_id": pool,
        "runtime_id": pool,
        "model_id": model,
        "exact_model_id": model,
        "origin_family": family,
        "declared_family": family,
        "tier": tier,
        "capability_tier": tier,
        "tier_taxonomy_version": 2,
        "credit_multiplier": credit,
        "permission_set_id": perm,
        "evidence_tier": ev_tier,
        "handshake_passed": True,
        "expires_at": 10**12,
        "available": True,
        "quota_exhausted": False,
        "source_type": "official",
        "tool_access": "workspace_rw" if "write" in perm else "readonly_only",
        "sensitive_read_isolation": "readonly" in perm,
    }


def _rec(ts: int, *, dispatch_id: str, pool: str, model: str, role: str = "EXEC-E2",
         trait: str = "logic", ok: bool = True, verification_ok: bool | None = True,
         timed_out: bool = False, duration_ms: int = 10000, cost_source: str | None = "pricing_table",
         cost_usd: float | None = 0.05, in_tok: int = 20000, out_tok: int = 2000,
         project_id: str = "proj") -> dict:
    row = {
        "ts": ts, "dispatch_id": dispatch_id, "attempt_index": 0,
        "role": role, "pool": pool, "model": model, "task_trait": trait,
        "ok": ok, "timed_out": timed_out, "duration_ms": duration_ms,
        "project_id": project_id,
        "token_usage": {
            "usage_source": "runtime_reported",
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        },
    }
    if verification_ok is not None:
        row["verification_ok"] = verification_ok
    if cost_source is not None:
        row["cost_estimate"] = {"cost_source": cost_source, "cost_usd": cost_usd}
    return row


def _cli(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class OnlineCalibrationPolicyTests(unittest.TestCase):
    def test_hierarchical_bayes_ucb_and_timeout_backoff(self):
        rows = [
            _rec(100, dispatch_id="d1", pool="pool-fast", model="m-fast", verification_ok=True, cost_usd=0.02),
            _rec(200, dispatch_id="d2", pool="pool-fast", model="m-fast", verification_ok=True, cost_usd=0.02),
            _rec(300, dispatch_id="d3", pool="pool-slow", model="m-slow", verification_ok=False, timed_out=True, duration_ms=120000, cost_usd=0.10),
            _rec(400, dispatch_id="d4", pool="pool-slow", model="m-slow", verification_ok=False, timed_out=True, duration_ms=120000, cost_usd=0.10),
            _rec(500, dispatch_id="d5", pool="pool-slow", model="m-slow", verification_ok=False, timed_out=True, duration_ms=120000, cost_usd=0.10),
            _rec(600, dispatch_id="d6", pool="pool-slow", model="m-slow", verification_ok=True, timed_out=False, duration_ms=40000, cost_usd=0.10),
        ]
        cal = evaluate_online_calibration(rows, now_ts=600)
        self.assertEqual(cal["schema"], ONLINE_CALIBRATION_SCHEMA)
        fast = lookup_arm_calibration(cal, role_kind="exec", pool="pool-fast", model="m-fast", task_trait="logic")
        slow = lookup_arm_calibration(cal, role_kind="exec", pool="pool-slow", model="m-slow", task_trait="logic")
        self.assertIsNotNone(fast)
        self.assertIsNotNone(slow)
        self.assertGreater(fast["posterior_pass_rate"], slow["posterior_pass_rate"])
        self.assertGreater(fast["ucb_bonus"], slow["ucb_bonus"])  # fewer samples => higher UCB exploration bonus
        self.assertFalse(fast["timeout_backoff_active"])
        self.assertTrue(slow["timeout_backoff_active"])
        self.assertIsNotNone(slow["recommended_cooldown_sec"])
        self.assertEqual(len(cal["timeout_backoffs"]), 1)

        # Fallback from unseen task_trait to arm-role calibration
        fallback = lookup_arm_calibration(cal, role_kind="exec", pool="pool-fast", model="m-fast", task_trait="unseen_trait")
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback["task_trait"], "*")

    def test_online_calibration_policy_validation_fails_closed(self):
        with self.assertRaises(OnlineCalibrationPolicyError):
            normalize_online_calibration_policy({"enabled": "yes"})
        with self.assertRaises(OnlineCalibrationPolicyError):
            normalize_online_calibration_policy({"timeout_backoff_base_sec": 600, "timeout_backoff_max_sec": 300})
        with self.assertRaises(OnlineCalibrationPolicyError):
            normalize_online_calibration_policy({"unknown_key": 1})

    def test_allocator_opt_in_online_calibration_avoids_timeout_backed_off_arm(self):
        cands = [
            _cand("pool-a", "m-a", "fam-a", tier="tier_e2", credit=0.1),
            _cand("pool-b", "m-b", "fam-b", tier="tier_e2", credit=0.1),
            _cand("pool-r1", "r1", "fam-r1", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool-r2", "r2", "fam-r2", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool-s1", "s1", "fam-s1", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
        ]
        # pool-a has 4 timeouts; pool-b has 4 verified successes
        records = [
            *[_rec(100 + i, dispatch_id=f"a{i}", pool="pool-a", model="m-a",
                   verification_ok=False, timed_out=True) for i in range(4)],
            *[_rec(200 + i, dispatch_id=f"b{i}", pool="pool-b", model="m-b",
                   verification_ok=True, timed_out=False) for i in range(4)],
        ]
        alloc = allocate_diverse_topology(
            cands, exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            now_ts=300, cost_balance_mode="cost_first", explicit_cost_balance_mode=True,
            recent_records=records, project_id="proj", task_trait="logic",
            online_calibration_policy={"enabled": True, "ucb_exploration_weight": 0.05},
        )
        self.assertEqual(alloc["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "pool-b")
        online_diag = alloc["selection_diagnostics"]["online_calibration"]
        self.assertTrue(online_diag["enabled"])
        self.assertEqual(online_diag["timeout_backoff_seats"], [])


class FullCandidateReplayAndPricingTests(unittest.TestCase):
    def test_example_pricing_catalog_validates_and_enriches_pareto_and_replay(self):
        loaded = load_pricing_catalog(REPO_ROOT, "examples/pricing-catalog.example.json")
        self.assertEqual(loaded["schema"], "pricing-catalog/1")
        self.assertIn("free-exec-pool:*", loaded["entries"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            (root / "coordination").mkdir(parents=True)
            cat_path = root / "coordination" / "pricing-catalog.json"
            cat_path.write_text(json.dumps({
                "schema": "pricing-catalog/1",
                "catalog_version": "test.1",
                "currency": "USD",
                "entries": {
                    "pool-free:*": {"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0},
                    "pool-paid:m-paid": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 4.0},
                },
            }), encoding="utf-8")
            proj_cfg = root / "coordination" / "project-config.json"
            proj_cfg.write_text(json.dumps({
                "schema": "project-coop-config/1",
                "project_id": "proj",
                "cost_balance_mode": "free_first_weighted",
                "pricing_catalog_path": "coordination/pricing-catalog.json",
                "online_calibration_policy": {"enabled": True, "ucb_exploration_weight": 0.08},
            }), encoding="utf-8")
            global_cfg = root / "global-config.json"
            view = load_effective_config(root, global_config_path=global_cfg, project_config_path=proj_cfg)
            self.assertEqual(view["effective"]["pricing_catalog_path"], "coordination/pricing-catalog.json")
            self.assertTrue(view["effective"]["online_calibration_policy"]["enabled"])

            pctx = resolve_local_pricing_context(
                root, effective=view["effective"],
                global_config_path=global_cfg, project_config_path=proj_cfg)
            self.assertEqual(pctx["pricing_catalog_status"], "loaded")
            self.assertIsNotNone(pctx["pricing_catalog_digest"])

            # Write telemetry with unknown cost_estimate -> local pricing-catalog/1 enriches it!
            tpath = resolve_dispatch_telemetry_path(root)
            tpath.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                _rec(1000, dispatch_id="d1", pool="pool-paid", model="m-paid", cost_source=None, cost_usd=None),
                _rec(2000, dispatch_id="d2", pool="pool-free", model="m-free", cost_source=None, cost_usd=None),
                _rec(3000, dispatch_id="d3", pool="pool-paid", model="m-paid", cost_source=None, cost_usd=None),
            ]
            tpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            pareto = build_pareto_calibration_report(
                root, project_id="proj", now_ts=3500,
                global_config_path=global_cfg, project_config_path=proj_cfg)
            self.assertEqual(pareto["pricing_catalog_status"], "loaded")
            self.assertEqual(pareto["incomparable_arms"], [])
            self.assertGreaterEqual(len(pareto["frontier"]), 1)

            snap = [
                _cand("pool-free", "m-free", "fam-f", credit=0.0),
                _cand("pool-paid", "m-paid", "fam-p", credit=0.5),
            ]
            replay = build_full_candidate_replay_report(
                root, candidates=snap, project_id="proj",
                global_config_path=global_cfg, project_config_path=proj_cfg)
            self.assertEqual(replay["schema"], FULL_CANDIDATE_REPLAY_SCHEMA)
            self.assertEqual(replay["replayed_decisions"], 3)
            self.assertEqual(replay["pricing_catalog_status"], "loaded")
            self.assertEqual(replay["pool_distribution"].get("pool-free"), 3)

            cal_bundle = build_scheduler_v2_calibration_report(
                root, candidates=snap, project_id="proj", now_ts=3500,
                global_config_path=global_cfg, project_config_path=proj_cfg)
            self.assertEqual(cal_bundle["schema"], "scheduler-v2-calibration/1")
            self.assertEqual(cal_bundle["tolerance_band_calibration"]["schema"],
                             TOLERANCE_BAND_CALIBRATION_SCHEMA)
            self.assertIsNotNone(
                cal_bundle["tolerance_band_calibration"]["recommended_cost_tolerance_ratio"])

    def test_full_candidate_replay_and_tolerance_band_calibration_pure(self):
        snap = [
            _cand("pool-a", "m-a", "fam-a", credit=0.1),
            _cand("pool-b", "m-b", "fam-b", credit=0.11),
            _cand("pool-c", "m-c", "fam-c", credit=0.5),
        ]
        rows = [
            _rec(100, dispatch_id="d1", pool="pool-c", model="m-c", cost_usd=0.25, verification_ok=True),
            _rec(200, dispatch_id="d2", pool="pool-c", model="m-c", cost_usd=0.25, verification_ok=True),
            _rec(300, dispatch_id="d3", pool="pool-c", model="m-c", cost_usd=0.25, verification_ok=True),
        ]
        replay = evaluate_full_candidate_replay(
            rows, candidates=snap,
            effective_config={"cost_balance_mode": "free_first_weighted",
                              "cost_tolerance_ratio": 0.15,
                              "pool_gates": {"pool-c": False}},
        )
        self.assertEqual(replay["replayed_decisions"], 3)
        self.assertNotIn("pool-c", replay["pool_distribution"])
        self.assertLess(replay["cost_paired"]["simulated_cost_usd"],
                        replay["cost_paired"]["baseline_cost_usd"])

        sweep = calibrate_cost_tolerance_band(
            rows, candidates=snap, tolerance_grid=(0.0, 0.05, 0.20))
        self.assertEqual(len(sweep["grid_points"]), 3)
        self.assertIn(sweep["recommended_cost_tolerance_ratio"], (0.0, 0.05, 0.20))

    def test_cli_analytics_full_replay_and_calibrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            tpath = resolve_dispatch_telemetry_path(root)
            tpath.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                _rec(100, dispatch_id="d1", pool="pool-a", model="m-a", project_id="proj"),
                _rec(200, dispatch_id="d2", pool="pool-b", model="m-b", project_id="proj"),
            ]
            tpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            cands_path = root / "cands.json"
            cands_path.write_text(json.dumps([
                _cand("pool-a", "m-a", "fam-a", credit=0.0),
                _cand("pool-b", "m-b", "fam-b", credit=0.2),
            ]), encoding="utf-8")
            code1, out1, err1 = _cli([
                "analytics", "--project-root", str(root), "--full-replay",
                "--candidates", str(cands_path), "--json",
            ])
            self.assertEqual(code1, 0, err1)
            self.assertEqual(json.loads(out1)["schema"], FULL_CANDIDATE_REPLAY_SCHEMA)

            code2, out2, err2 = _cli([
                "analytics", "--project-root", str(root), "--calibrate",
                "--candidates", str(cands_path), "--now-ts", "250", "--json",
            ])
            self.assertEqual(code2, 0, err2)
            self.assertEqual(json.loads(out2)["schema"], "scheduler-v2-calibration/1")


class ConfigImpactAnalysisTests(unittest.TestCase):
    def test_impact_analysis_detects_blocking_quorum_regression_and_free_pool_disable(self):
        cands = [
            _cand("pool-free", "m-free", "fam-f", tier="tier_e1", credit=0.0),
            _cand("pool-paid", "m-paid", "fam-p", tier="tier_e1", credit=0.4),
            _cand("pool-r1", "r1", "fam-r1", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool-r2", "r2", "fam-r2", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool-s1", "s1", "fam-s1", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            cands_file = root / "cands.json"
            cands_file.write_text(json.dumps(cands), encoding="utf-8")
            global_cfg = root / "global.json"
            proj_cfg = root / "project.json"
            # Disabling pool-free AND pool-r1 causes quorum regression (ok->hold) + free exec disabled
            preview = preview_dashboard_config(
                root, {"pool_gates": {"pool-free": False, "pool-r1": False}},
                global_config_path=global_cfg, project_config_path=proj_cfg,
                candidates_path=cands_file,
            )
            impact = preview["impact_analysis"]
            self.assertEqual(impact["schema"], CONFIG_IMPACT_ANALYSIS_SCHEMA)
            self.assertEqual(impact["risk_level"], "blocking")
            self.assertIn("quorum_regression_to_hold", impact["warnings"])
            self.assertIn("all_free_exec_pools_disabled", impact["warnings"])
            self.assertEqual(impact["seat_allocation_diff"]["status_transition"], "ok->hold")

            # CLI config preview --impact
            code, out, err = _cli([
                "config", "preview", str(root),
                "--global-config", str(global_cfg), "--project-config", str(proj_cfg),
                "--candidates", str(cands_file),
                "--patch-json", json.dumps({"pool_gates": {"pool-free": False}}),
                "--impact",
            ])
            self.assertEqual(code, 0, err)
            cli_payload = json.loads(out)
            self.assertEqual(cli_payload["impact_analysis"]["schema"], CONFIG_IMPACT_ANALYSIS_SCHEMA)
            self.assertIn("all_free_exec_pools_disabled",
                          cli_payload["impact_analysis"]["warnings"])

    def test_layer2_purity_and_governance_gates_pass(self):
        l2_files = [
            REPO_ROOT / "synodx/policy/routing/online_calibration_policy.py",
            REPO_ROOT / "synodx/policy/routing/full_candidate_replay.py",
            REPO_ROOT / "synodx/policy/config/config_impact_analysis.py",
        ]
        for path in l2_files:
            text = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), 400, path.name)
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    mod = getattr(node, "module", "") or ""
                    self.assertNotIn("time", mod.split("."))
        arch = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(arch["aligned"], arch)
        size = audit_python_size_and_bloat(REPO_ROOT)
        self.assertTrue(size["ok"], size)


if __name__ == "__main__":
    unittest.main()
