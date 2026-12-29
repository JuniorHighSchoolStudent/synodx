"""Tests for Scheduler v2 Phase 3 algorithms & HarnessTax (arXiv:2612.05657) priors."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as dcab
from synodx.orchestration.dispatch.business_dag_orchestrator import BusinessDagOrchestrator
from synodx.orchestration.dispatch.escalation_handoff import _rebuild_handoff_prompt, _truncate_head_tail
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn
from synodx.orchestration.scheduler import unified_scheduler_hub
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.policy.lifecycle.session_rotation_policy import (
    DEFAULT_SAFE_REQUEST_BYTE_CAP,
    SessionRotationPolicyError,
    evaluate_harness_compaction_priors,
    evaluate_rotation_trigger,
    normalize_session_rotation_policy,
)
from synodx.policy.routing import pareto_harness_tax as pht
from synodx.policy.routing.online_calibration_policy import smooth_ucb_discount
from synodx.policy.routing.scheduler_priority_queue import (
    SchedulerPriorityQueueError,
    rank_scheduler_queue,
)
from synodx.runtime.discovery.live_capability_scanner import (
    AdaptivePoolConcurrencyTracker,
    CapabilityParameterError,
)


def _ref(tag: str, ch: str) -> dict:
    return {"artifact_id": tag, "sha256": ch * 64}


def _cand(pool: str, model: str, family: str, *, tier: str = "tier_e3",
          credit: float = 0.0, perm: str = "verified_isolated_worktree_write",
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
        "tool_access": "workspace_rw" if "write" in perm else "readonly_repo",
        "sensitive_read_isolation": "enforced",
    }


def _rec(ts: int, *, dispatch_id: str, pool: str, model: str, role: str = "EXEC-E3",
         trait: str = "domain_module", verification_ok: bool = True,
         timed_out: bool = False, duration_ms: int = 8000,
         cost_usd: float = 0.0, cost_source: str = "free_tier_policy",
         in_tok: int = 10000, out_tok: int = 1000,
         cached_in_tok: int | None = None, includes_cached: bool | None = None,
         includes_cached_known: bool = False) -> dict:
    usage: dict = {
        "usage_source": "runtime_reported",
        "input_tokens": in_tok,
        "output_tokens": out_tok,
    }
    if cached_in_tok is not None:
        usage["cached_input_tokens"] = cached_in_tok
    if includes_cached is not None:
        usage["input_includes_cached"] = includes_cached
    if includes_cached_known:
        usage["input_includes_cached_known"] = True
    return {
        "ts": ts, "dispatch_id": dispatch_id, "attempt_index": 0,
        "role": role, "pool": pool, "model": model, "task_trait": trait,
        "ok": verification_ok, "verification_ok": verification_ok,
        "timed_out": timed_out, "duration_ms": duration_ms,
        "project_id": "proj", "token_usage": usage,
        "cost_estimate": {"cost_source": cost_source, "cost_usd": cost_usd},
    }


class HrrnPriorityQueueAndHubFairnessTests(unittest.TestCase):
    def test_hrrn_eliminates_cross_class_starvation_while_preserving_p0_preemption(self):
        items = [
            {"id": "p1-fresh", "priority_class": "checkpoint_resume", "enqueued_at": 1000},
            {"id": "wave-starved", "priority_class": "execution_wave", "enqueued_at": 100},
            {"id": "gc-starved", "priority_class": "background_gc", "enqueued_at": 0},
            {"id": "p0-fresh", "priority_class": "human_unblock", "enqueued_at": 1000},
        ]
        ranked = rank_scheduler_queue(items, now_ts=1000)
        # P0 always stays first; starved P2 (wait=900s, R=8.0) overtakes fresh P1 (wait=0s, R=4.0);
        # starved P3 (wait=1000s, eff=1, R=4.333) also overtakes fresh P1!
        self.assertEqual([r["id"] for r in ranked],
                         ["p0-fresh", "wave-starved", "gc-starved", "p1-fresh"])
        by_id = {r["id"]: r for r in ranked}
        self.assertEqual(by_id["gc-starved"]["effective_priority_rank"], 1)
        self.assertGreater(by_id["wave-starved"]["hrrn_response_ratio"],
                           by_id["p1-fresh"]["hrrn_response_ratio"])
        self.assertGreater(by_id["gc-starved"]["hrrn_response_ratio"],
                           by_id["p1-fresh"]["hrrn_response_ratio"])

    def test_hrrn_favors_shorter_estimated_service_time_at_equal_wait(self):
        items = [
            {"id": "heavy", "priority_class": "execution_wave", "enqueued_at": 850,
             "estimated_service_sec": 600},
            {"id": "quick", "priority_class": "execution_wave", "enqueued_at": 850,
             "estimated_service_sec": 30},
        ]
        ranked = rank_scheduler_queue(items, now_ts=1000)
        self.assertEqual([r["id"] for r in ranked], ["quick", "heavy"])
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue([{"estimated_service_sec": 0}], now_ts=100)
        with self.assertRaises(SchedulerPriorityQueueError):
            rank_scheduler_queue([{"fairness_wait_bonus_sec": -1}], now_ts=100)

    def test_real_task_turn_created_at_and_approved_at_bridge_to_hrrn_aging(self):
        with tempfile.TemporaryDirectory(prefix="turn-aging-") as tmp:
            root = Path(tmp)
            # Real production turns created without explicit enqueued_at
            old_wave = create_task_turn(root, prompt="old wave", now_ts=1000,
                                        extra_fields={"priority_class": "execution_wave"})
            approved_wave = create_task_turn(root, prompt="approved wave", now_ts=500,
                                             extra_fields={"priority_class": "execution_wave"})
            update_task_turn(root, approved_wave["turn_id"], {"approved_at": 4950})
            fresh_p1 = create_task_turn(root, prompt="fresh p1", now_ts=5000,
                                        extra_fields={"priority_class": "checkpoint_resume"})
            bridge = MobileTaskBridge(root)
            pol = {"enabled": True, "aging_sec": 300, "max_aging_boost": 2}
            with mock.patch("synodx.orchestration.mobile.mobile_task_bridge_lifecycle_mixin.load_effective_config",
                            return_value={"effective": {"scheduler_priority_queue": pol}}), \
                 mock.patch("synodx.orchestration.mobile.mobile_task_bridge_lifecycle_mixin.time.time",
                            return_value=5000.0):
                first = bridge._next_turn()
                update_task_turn(root, first["turn_id"], {"status": "completed"})
                second = bridge._next_turn()
            # old_wave waited 4000s (R=28.67) > fresh_p1 (R=4.0); approved_wave waited only 50s since approval!
            self.assertEqual(first["turn_id"], old_wave["turn_id"])
            self.assertEqual(second["turn_id"], fresh_p1["turn_id"])

    def test_hub_inter_project_deficit_fairness_breaks_monopoly(self):
        with tempfile.TemporaryDirectory(prefix="hub-fair-") as tmp:
            base = Path(tmp)
            entries = []
            for name in ("proj-heavy", "proj-starved"):
                root = base / name
                (root / "coordination").mkdir(parents=True)
                cfg = {
                    "schema": "project-coop-config/1", "enforce_pool_gates": False,
                    "default_pool_enabled": True, "mode": "active",
                    "scheduler_routing": {"default_route": "direct_turn",
                                          "default_preferred_pool": None,
                                          "allow_auto_failover": False,
                                          "max_concurrent_projects": 1},
                }
                cpath = root / "coordination" / "project-config.json"
                cpath.write_text(__import__("json").dumps(cfg), encoding="utf-8")
                (root / ".synodx").mkdir()
                (root / ".synodx" / "turn-executors.json").write_text(
                    __import__("json").dumps([{
                        "pool": "pool-a", "model_id": "m-a", "modes": ["ask", "work"],
                        "declared_readonly": True,
                        "argv_template": [sys.executable, "-c", "pass"],
                        "skip_which_check": True,
                    }]), encoding="utf-8")
                entries.append({"project_id": name, "target_root": str(root),
                                "mode": "active", "config_path": str(cpath)})
            now = 5000.0
            # proj-heavy enqueued slightly earlier (4980 vs 4990), but already had 4 dispatches
            create_task_turn(base / "proj-heavy", prompt="h", now_ts=4980,
                             extra_fields={"priority_class": "execution_wave"})
            create_task_turn(base / "proj-starved", prompt="s", now_ts=4990,
                             extra_fields={"priority_class": "execution_wave"})
            hub = UnifiedSchedulerHub(
                base / "proj-heavy", project_entries=entries,
                executor_fn=lambda *_a, **_kw: {
                    "ok": True, "cancelled": False, "reply_text": "ok",
                    "exit_code": 0, "error_code": None, "stderr_excerpt": "",
                    "duration_ms": 1, "process_spawned": True, "qualified_stop_proven": True,
                },
                poll_interval_sec=0.05,
            )
            self.addCleanup(hub.stop, 0.5)
            hub._project_dispatches["proj-heavy"] = 4
            eff = {"scheduler_routing": {"max_concurrent_projects": 1},
                   "scheduler_priority_queue": {"enabled": True, "aging_sec": 300, "max_aging_boost": 2}}
            with mock.patch.object(unified_scheduler_hub, "load_effective_config",
                                   return_value={"effective": eff}), \
                 mock.patch("synodx.orchestration.scheduler.unified_scheduler_hub_policy_mixin.time.time",
                            return_value=now):
                res = hub.tick_once()
                deadline = __import__("time").monotonic() + 5.0
                while any(hub._busy.values()) and __import__("time").monotonic() < deadline:
                    __import__("time").sleep(0.02)
            hub.stop(0.5)
            self.assertEqual(res["started"], ["proj-starved"])


class HeftDagCriticalPathTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="heft-dag-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_heft_prioritizes_critical_path_root_over_earlier_declared_leaves(self):
        # leaf_1 and leaf_2 are declared BEFORE crit_root, all domain_module (rank 2).
        # crit_root -> crit_mid -> crit_tail has upward_rank = 6.0 vs leaf = 2.0.
        stage_defs = [
            ("leaf_1", ()),
            ("leaf_2", ()),
            ("crit_root", ()),
            ("crit_mid", ("crit_root",)),
            ("crit_tail", ("crit_mid",)),
        ]
        stages = [
            {
                "id": sid, "slot": f"slot_{sid}", "depends_on": list(deps),
                "coverage_ids": ["cov-1"] if sid == "crit_root" else [],
                "input_contract_refs": [_ref(f"in-{sid}", "b")],
                "output_contract_refs": [_ref(f"out-{sid}", "c")],
            }
            for sid, deps in stage_defs
        ]
        workflow = {
            "schema": "stage-contracts/1", "workflow_id": "wf-heft", "revision": 1,
            "stages": stages,
            "workflow_bindings": {f"slot_{sid}": f"role_{sid}" for sid, _ in stage_defs},
            "coverage_requirements": [{
                "coverage_id": "cov-1", "contract_ref": _ref("req", "a"),
                "required_stage_ids": ["crit_root"],
            }],
        }
        roles = {
            f"role_{sid}": {"contract_ref": _ref(f"rc-{sid}", "d"),
                            "profile_ref": _ref(f"pc-{sid}", "e"),
                            "requires": [], "independent_from": []}
            for sid, _ in stage_defs
        }
        specs = {}
        for sid, _ in stage_defs:
            wt = os.path.join(self._root, f"wt_{sid}")
            os.makedirs(wt, exist_ok=True)
            specs[sid] = {
                "task_trait": "domain_module", "write_set": [f"src/{sid}.py"],
                "worktree_id": f"wt_{sid}", "worktree_root": wt,
                "input_digest": f"in-{sid}", "policy_digest": f"pol-{sid}",
                "decision_gate_required": False,
            }
        tracker = AdaptivePoolConcurrencyTracker(
            configured_limits={"pool_exec": 1, "pool_a1": 4, "pool_a2": 4, "pool_a3": 4})
        orch = BusinessDagOrchestrator(
            workflow, roles, specs, pool_tracker=tracker,
            global_max_parallel=4, audit_seats=("REVIEW-1", "REVIEW-2", "SUP-1"))
        ranks = orch.critical_path_ranks()
        self.assertEqual(ranks["crit_root"]["upward_rank"], 6.0)
        self.assertEqual(ranks["leaf_1"]["upward_rank"], 2.0)

        cands = [
            _cand("pool_exec", "m-e1", "fam-e1", tier="tier_e2", credit=0.2),
            _cand("pool_exec", "m-e2", "fam-e2", tier="tier_e2", credit=0.2),
            _cand("pool_a1", "r1", "fam-a1", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool_a2", "r2", "fam-a2", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("pool_a3", "s1", "fam-a3", tier="tier_s1", credit=0.2,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
        ]
        wave = orch.dispatch_ready_wave(cands, now_ts=1000)
        # Only 1 slot on pool_exec: HEFT must pick crit_root instead of leaf_1!
        self.assertEqual([d["stage_id"] for d in wave["dispatched"]], ["crit_root"])
        self.assertEqual(wave["dispatched"][0]["heft_upward_rank"], 6.0)
        self.assertEqual(wave["deferred"]["leaf_1"], "pool_concurrency_busy")


class LatencyGradientConcurrencyTests(unittest.TestCase):
    def test_gradient2_proactive_step_down_and_state_snapshot_roundtrip(self):
        tracker = AdaptivePoolConcurrencyTracker(
            configured_limits={"pool-g": 4}, recovery_threshold=2,
            gradient_threshold=0.45, min_latency_samples=3,
        )
        # Warmup baseline around 1000ms
        self.assertEqual(tracker.record_success("pool-g", now_ts=10, duration_ms=1000), 4)
        self.assertEqual(tracker.record_success("pool-g", now_ts=20, duration_ms=1000), 4)
        # Sudden queueing spike to 6000ms -> gradient drops below 0.45 -> proactive step down 4 -> 3!
        self.assertEqual(tracker.record_success("pool-g", now_ts=30, duration_ms=6000), 3)
        # Timeout gently steps down 3 -> 2 without hard pause
        t_res = tracker.record_timeout("pool-g", now_ts=35)
        self.assertEqual(t_res["adaptive_limit"], 2)
        self.assertEqual(tracker.limit_for_pool("pool-g", now_ts=36), 2)

        snap = tracker.export_state()
        restored = AdaptivePoolConcurrencyTracker(configured_limits={"pool-g": 3})
        restored.restore_state(snap)
        self.assertEqual(restored.limit_for_pool("pool-g", now_ts=36), 2)
        self.assertLess(restored.export_state()["pool-g"]["last_gradient"], 0.45)
        # Atomic fail-closed restore: partial invalid second pool must not mutate first pool
        with self.assertRaises(CapabilityParameterError):
            restored.restore_state({
                "pool-g": {"adaptive_limit": 1},
                "pool-bad": {"adaptive_limit": 0},
            })
        self.assertEqual(restored.limit_for_pool("pool-g", now_ts=36), 2)


class OnlineCalibrationAndHarnessTaxPriorTests(unittest.TestCase):
    def test_online_calibration_differentiates_zero_cost_free_arms_and_audit_timeouts(self):
        cands = [
            _cand("free-good", "m-fg", "fam-fg", tier="tier_e3", credit=0.0),
            _cand("free-flaky", "m-ff", "fam-ff", tier="tier_e3", credit=0.0),
            _cand("aud-bad", "r-bad", "fam-r1", tier="tier_s1", credit=0.1,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("aud-ok1", "r-ok1", "fam-r1", tier="tier_s1", credit=0.12,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("aud-ok2", "r-ok2", "fam-r2", tier="tier_s1", credit=0.12,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
            _cand("aud-sup", "s-ok", "fam-s1", tier="tier_s1", credit=0.12,
                  perm="readonly_zero_shell_zero_write", ev_tier="verified_readonly_invocation"),
        ]
        records = [
            *[_rec(100 + i, dispatch_id=f"g{i}", pool="free-good", model="m-fg",
                   verification_ok=True, duration_ms=5000) for i in range(6)],
            *[_rec(200 + i, dispatch_id=f"f{i}", pool="free-flaky", model="m-ff",
                   verification_ok=(i == 0), duration_ms=60000) for i in range(6)],
            # Formal audit pool aud-bad has 4 timeouts -> timeout_backoff_active!
            *[_rec(300 + i, dispatch_id=f"ab{i}", pool="aud-bad", model="r-bad",
                   role="REVIEW-1", verification_ok=False, timed_out=True,
                   duration_ms=180000, cost_usd=0.1, cost_source="pricing_table")
              for i in range(4)],
        ]
        alloc = allocate_diverse_topology(
            cands, exec_roles=("EXEC-E3",), audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            now_ts=500, cost_balance_mode="free_first_weighted",
            explicit_cost_balance_mode=True, recent_records=records,
            project_id="proj", task_trait="domain_module",
            online_calibration_policy={"enabled": True, "ucb_exploration_weight": 0.05},
        )
        self.assertEqual(alloc["exec_assignments"]["EXEC-E3"]["backend_pool_id"], "free-good")
        audit_pools = {c["backend_pool_id"] for c in alloc["audit_assignments"].values()}
        self.assertNotIn("aud-bad", audit_pools)

    def test_cache_discounted_token_ratio_and_paired_cross_harness_tax(self):
        # 50,000 input tokens with 45,000 cached (input_includes_cached=True) and 1,000 output:
        # effective input = 5,000 + 0.1 * 45,000 = 9,500 -> ratio = 9.5 -> harness_tax_factor = 0.95 (not 5.0!)
        rows = [
            _rec(100, dispatch_id="pi-1", pool="lean-pi", model="same-model",
                 cost_source="pricing_table", cost_usd=0.05, verification_ok=True,
                 in_tok=50000, out_tok=1000, cached_in_tok=45000, includes_cached=True),
            _rec(110, dispatch_id="heavy-1", pool="bloated-harness", model="same-model",
                 cost_source="pricing_table", cost_usd=0.15, verification_ok=True,
                 in_tok=50000, out_tok=1000),
        ]
        cal = pht.evaluate_pareto_calibration(rows, now_ts=120)
        by_pool = {a["pool"]: a for a in cal["arms"]}
        self.assertAlmostEqual(by_pool["lean-pi"]["mean_in_out_ratio"], 9.5)
        self.assertAlmostEqual(by_pool["lean-pi"]["harness_tax_factor"], 0.95)
        self.assertAlmostEqual(by_pool["lean-pi"]["paired_harness_tax_ratio"], 1.0)
        self.assertAlmostEqual(by_pool["bloated-harness"]["paired_harness_tax_ratio"], 3.0)
        self.assertEqual(len(cal["cross_harness_comparisons"]), 1)
        comp = cal["cross_harness_comparisons"][0]
        self.assertEqual(comp["pricier_pool"], "bloated-harness")
        self.assertEqual(comp["cheaper_pool"], "lean-pi")
        self.assertAlmostEqual(comp["harness_tax_ratio"], 3.0)
        # Non-equivalent pass-rate pools (> 0.10 gap) keep paired_harness_tax_ratio=None
        non_eq = pht.evaluate_pareto_calibration([
            _rec(100, dispatch_id="ne1", pool="p1", model="m-gap",
                 cost_source="pricing_table", cost_usd=0.05, verification_ok=False),
            _rec(110, dispatch_id="ne2", pool="p2", model="m-gap",
                 cost_source="pricing_table", cost_usd=0.15, verification_ok=True),
        ], now_ts=120)
        for arm in non_eq["arms"]:
            self.assertIsNone(arm["paired_harness_tax_ratio"])
        # Smooth UCB discount strict monotonicity across 0.05 inflection boundary
        vals = [smooth_ucb_discount(x, 0.10) for x in (0.0, 0.01, 0.05, 0.10, 1.0)]
        self.assertEqual(vals[0], 0.0)
        self.assertTrue(all(vals[i] < vals[i + 1] for i in range(len(vals) - 1)))
        self.assertGreater(smooth_ucb_discount(0.02, 0.05), smooth_ucb_discount(0.02, 0.15))


class HarnessExecutionPriorsTests(unittest.TestCase):
    def test_request_byte_cap_escape_valve_and_compaction_sawtooth_warnings(self):
        # Token ratio comfortable (0.35), but multimodal payload bytes hit 25 MiB >= 24 MiB cap
        trig = evaluate_rotation_trigger(
            {"status": "active", "turns": 5, "context_ratio": 0.35,
             "request_bytes": DEFAULT_SAFE_REQUEST_BYTE_CAP + 1024},
            None, {"enabled": True},
        )
        self.assertTrue(trig["should_rotate"])
        self.assertEqual(trig["reasons"], ["request_byte_limit"])

        custom = normalize_session_rotation_policy({
            "enabled": True, "max_request_bytes": 10 * 1024 * 1024,
            "max_context_ratio": 0.45, "max_session_turns": 20,
        })
        self.assertEqual(custom["max_request_bytes"], 10 * 1024 * 1024)
        warnings = evaluate_harness_compaction_priors(custom)
        self.assertEqual(warnings, [
            "early_compaction_sawtooth_risk",
            "early_turn_rotation_cache_invalidation_risk",
        ])
        healthy = evaluate_harness_compaction_priors({"enabled": True})
        self.assertEqual(healthy, [])
        with self.assertRaises(SessionRotationPolicyError):
            normalize_session_rotation_policy({"max_request_bytes": 100})
        # Exact char-count boundary and room<=0 safety in _truncate_head_tail
        self.assertEqual(_truncate_head_tail("abcdef", 0, tail_ratio=0.75), "")
        body_198 = "H" * 60 + "M" * 78 + "T" * 60
        trunc_100 = _truncate_head_tail(body_198, 100, tail_ratio=0.75)
        self.assertEqual(len(trunc_100), 100)

    def test_asymmetric_head_tail_truncation_in_escalation_handoff(self):
        head_marker = "CMD_HEADER_FIRST_FAILURE_LINE\n"
        middle_noise = "noisy log line 1234567890\n" * 400
        tail_marker = "\nFINAL_TRACEBACK_ASSERTION_VERDICT"
        state = {
            "base_prompt": "Fix bug",
            "cascade_policy": {"handoff_max_chars": 600},
            "handoff_summaries": ["- Attempt 0: EXEC-E3 p:m failed"],
        }
        receipt = {"verification": {"output_excerpt": head_marker + middle_noise + tail_marker}}
        block = _rebuild_handoff_prompt(state, set(), receipt, {})
        self.assertLessEqual(len(block), 600)
        self.assertIn("CMD_HEADER_FIRST_FAILURE_LINE", block)
        self.assertIn("FINAL_TRACEBACK_ASSERTION_VERDICT", block)
        self.assertIn("...[truncated ", block)

    def test_stop_refusal_eligible_for_readonly_audit_failover(self):
        self.assertIn("stop_refusal", dcab._TRANSIENT_FAILOVER_ERROR_CODES)
        self.assertTrue(dcab._audit_can_failover(
            {"status": "failed"}, 1,
            {"qualified_stop_proven": True, "error_code": "stop_refusal", "cancelled": False},
            "auto", {"audit_auto_failover_enabled": True},
        ))
        self.assertTrue(awf._is_transient_failover_outcome({
            "payload": {
                "status": "failed",
                "execution": {"qualified_stop_proven": True, "error_code": "stop_refusal"},
            },
        }))
        # Security invariant: readonly_violation still never fails over even with stop_refusal
        self.assertFalse(awf._is_transient_failover_outcome({
            "payload": {
                "status": "readonly_violation",
                "execution": {"qualified_stop_proven": True, "error_code": "stop_refusal"},
            },
        }))


if __name__ == "__main__":
    unittest.main()
