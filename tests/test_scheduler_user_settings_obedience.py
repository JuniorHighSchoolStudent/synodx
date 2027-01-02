"""Regression tests proving the scheduler strictly obeys every user setting."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_cmd_attempt_finish as attempt_finish
from synodx.interfaces.cli import dispatch_wave_supervision as wave_sup
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.orchestration.dispatch.dispatch_plan_draft import _resolve_plan_seat
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_evidence_and_quota import _resolve_cost
from synodx.orchestration.mobile.mobile_executor_selection import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.policy.allocator import capability_discovery_allocator as allocator
from synodx.policy.routing.cost_routing_policy import satisfies_exec_tier
from synodx.policy.routing.user_selection_policy import validate_selection_policy
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_known_quota,
    record_project_model_cooldown,
    save_synced_project_matrix,
)

_PY = sys.executable
_ECHO = "import sys; sys.stdout.write('ok')"


def _isolated_env(case: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    base = Path(tmp.name)
    root = base / "proj"
    root.mkdir()
    fake_home = base / "_home"
    fake_home.mkdir()
    patcher = mock.patch.dict(
        os.environ,
        {
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "SYNODX_REGISTRY_PATH": str(fake_home / "registry.json"),
        },
    )
    patcher.start()
    case.addCleanup(patcher.stop)
    return root


class SchedulerUserSettingsObedienceTests(unittest.TestCase):
    def test_p0_1_stale_matrix_price_never_shadows_live_model_credit_multipliers(self) -> None:
        root = _isolated_env(self)
        save_synced_project_matrix(
            root,
            project_id="proj",
            config_digest="a" * 64,
            pools={"pool-a": {"enabled": True}},
            models={
                "pool-a:m-free": {
                    "pool": "pool-a",
                    "model_id": "m-free",
                    "origin_family": "fam-a",
                    "capability_tier": "tier_s1",
                    "quota_exhausted": False,
                    "credit_multiplier": 0.9,
                },
            },
            now_ts=1000,
        )
        # Even when caller omits include_credit_metadata=True, matrix_persisted must not shadow live multipliers.
        quota_without_meta = load_project_known_quota(root, include_quota_origin=True)
        cost, src = _resolve_cost(
            quota_without_meta[("pool-a", "m-free")],
            {"pool-a:m-free": 0.0},
            {"pool": "pool-a", "model": "m-free", "tier": "tier_s1"},
        )
        self.assertEqual((cost, src), (0.0, "config_pool_model"))
        # Explicit caller-declared quota (no matrix_persisted origin) still wins.
        cost_decl, src_decl = _resolve_cost(
            {"quota_exhausted": False, "credit_multiplier": 0.3},
            {"pool-a:m-free": 0.9},
            {"pool": "pool-a", "model": "m-free", "tier": "tier_s1"},
        )
        self.assertEqual((cost_decl, src_decl), (0.3, "declared"))

    def test_p0_2_work_dispatch_fingerprint_uses_work_mode_for_mode_overrides(self) -> None:
        root = _isolated_env(self)
        entry = {
            "pool": "pool-dual",
            "model_id": "m-work",
            "modes": ["ask", "work"],
            "argv_template": [_PY, "-c", _ECHO],
            "mode_overrides": {
                "ask": {"declared_readonly": True, "argv_template": [_PY, "-c", _ECHO, "--ask"]},
                "work": {"declared_readonly": False, "argv_template": [_PY, "-c", _ECHO, "--work"]},
            },
        }
        expected_work_fp = compute_executor_fingerprint(entry, mode="work")
        base_fp = compute_executor_fingerprint(entry)
        self.assertNotEqual(expected_work_fp, base_fp)
        fake_outcome = {"ok": True, "exit_code": 0, "reply_text": "done", "stderr": ""}
        with (
            mock.patch.object(attempt_finish, "run_declarative_executor", return_value=fake_outcome),
            mock.patch("synodx.policy.config.layered_config_manager.load_effective_config", return_value={"effective": {"mode": "active"}}),
        ):
            task = attempt_finish._run_task(
                {"pool": "pool-dual", "model": "m-work"},
                [entry],
                "do work",
                root,
                {},
            )
        self.assertEqual(task["executor_fingerprint"], expected_work_fp)

    def test_p0_3_wave_supervision_resolve_tier_seat_runs_real_select_seats(self) -> None:
        root = _isolated_env(self)
        exec_entry = {
            "pool": "pool-sup",
            "model_id": "m-sup",
            "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [_PY, "-c", _ECHO],
            "capability_boundary": {"tool_access": "none"},
        }
        fp = compute_executor_fingerprint(exec_entry, mode="ask")
        record_evidence(
            root,
            pool="pool-sup",
            model="m-sup",
            evidence_tier="verified_readonly_invocation",
            now_ts=1000,
            ttl_seconds=3600,
            executor_fingerprint=fp,
        )
        save_synced_project_matrix(
            root,
            project_id="proj",
            config_digest="b" * 64,
            pools={"pool-sup": {"enabled": True}},
            models={
                "pool-sup:m-sup": {
                    "pool": "pool-sup",
                    "model_id": "m-sup",
                    "origin_family": "fam-sup",
                    "capability_tier": "tier_s3",
                    "quota_exhausted": False,
                    "credit_multiplier": 0.9,
                }
            },
            now_ts=1000,
        )
        from synodx.policy.config.layered_config_manager import load_effective_config
        effective = {
            **load_effective_config(root, global_config_path=root / "_missing_global.json")["effective"],
            "cost_balance_mode": "weighted_then_cost",
            "ranking_preference": "capability_first",
            "model_credit_multipliers": {"pool-sup:m-sup": 0.0},
            "pool_gates": {"pool-sup": True},
        }
        scanned = [
            {
                "pool": "pool-sup",
                "model_id": "m-sup",
                "origin_family": "fam-sup",
                "capability_tier": "tier_s3",
                "tier_taxonomy_version": 2,
            }
        ]
        with (
            mock.patch.object(wave_sup, "_discover_models_for_plan_review", return_value=scanned),
            mock.patch.object(wave_sup, "_load_executors_with_fallback", return_value=[exec_entry]),
        ):
            chosen = wave_sup._resolve_tier_seat(
                root,
                effective,
                {"allow_paid": False, "max_credit_multiplier": 0.0},
                tier="tier_s3",
                now_ts=1000,
                global_config_path=None,
            )
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["pool"], "pool-sup")
        self.assertEqual(chosen["model"], "m-sup")
        self.assertEqual(chosen["credit_multiplier"], 0.0)
        self.assertEqual(chosen["cost_balance_mode"], "cost_first")

    def test_p0_4_select_seats_forwards_online_calibration_policy(self) -> None:
        root = _isolated_env(self)
        models = [
            {"pool": "pool-slow", "model_id": "m-slow", "origin_family": "fam-a", "capability_tier": "tier_e2"},
            {"pool": "pool-fast", "model_id": "m-fast", "origin_family": "fam-b", "capability_tier": "tier_e2"},
        ]
        executors = [
            {"pool": m["pool"], "model_id": m["model_id"], "modes": ["work"], "argv_template": [_PY, "-c", _ECHO]}
            for m in models
        ]
        for m in models:
            record_evidence(
                root,
                pool=m["pool"],
                model=m["model_id"],
                evidence_tier="verified_isolated_write",
                now_ts=2000,
                ttl_seconds=3600,
            )
        quota = {(m["pool"], m["model_id"]): {"quota_exhausted": False, "credit_multiplier": 0.2} for m in models}
        recent_records = [
            {
                "pool": "pool-slow",
                "model": "m-slow",
                "role": "EXEC-E2",
                "ok": False,
                "timed_out": True,
                "duration_ms": 120000,
                "ts": 1990 - i,
            }
            for i in range(4)
        ] + [
            {
                "pool": "pool-fast",
                "model": "m-fast",
                "role": "EXEC-E2",
                "ok": True,
                "verification_ok": True,
                "timed_out": False,
                "duration_ms": 2000,
                "ts": 1990 - i,
            }
            for i in range(4)
        ]
        result = select_seats(
            root,
            models=models,
            selection_policy=validate_selection_policy({"cost_balance_mode": "cost_first"}),
            executors=executors,
            exec_roles=("EXEC-E2",),
            audit_roles=(),
            now_ts=2000,
            quota_evidence=quota,
            ondemand_probe=False,
            recent_records=recent_records,
            online_calibration_policy={"enabled": True, "ucb_exploration_weight": 0.0},
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["exec_seats"][0]["pool"], "pool-fast")
        self.assertTrue(
            result["allocation"]["selection_diagnostics"]["online_calibration"]["enabled"]
        )

    def test_p0_5_p1_pure_audit_free_bucket_and_ranking_preference(self) -> None:
        # Pure audit free_first_weighted must keep all-free audit topology in free bucket even with cost_tolerance_abs > 0.
        free_row = {
            "profile_id": "free-pool:m-free",
            "runtime_id": "free-pool",
            "model_id": "m-free",
            "permission_set_id": "readonly_zero_shell_zero_write",
            "origin_family": "fam-free",
            "backend_pool_id": "free-pool",
            "tier": "tier_s1",
            "capability_tier": "tier_s1",
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True,
            "available": True,
            "quota_exhausted": False,
            "expires_at": 5000,
            "credit_multiplier": 0.0,
            "supported_efforts": ["high"],
        }
        paid_row = {
            **free_row,
            "profile_id": "paid-pool:m-paid",
            "runtime_id": "paid-pool",
            "model_id": "m-paid",
            "origin_family": "fam-paid",
            "backend_pool_id": "paid-pool",
            "credit_multiplier": 0.15,
        }
        alloc = allocator.allocate_diverse_topology(
            [free_row, paid_row],
            exec_roles=(),
            audit_roles=("REVIEW-1",),
            cost_balance_mode="free_first_weighted",
            explicit_cost_balance_mode=True,
            cost_tolerance_abs=0.5,
            prior_audit_deficits={"paid-pool": 2.0, "free-pool": 0.0},
        )
        self.assertEqual(alloc["audit_assignments"]["REVIEW-1"]["backend_pool_id"], "free-pool")

        # Under weighted_then_cost + explicit P1 mode: ranking_preference differentiates capability_first vs cost_first.
        pref_costly = {
            **free_row,
            "profile_id": "pool-a:m-pref",
            "runtime_id": "pool-a",
            "model_id": "m-pref",
            "origin_family": "fam-a",
            "backend_pool_id": "pool-a",
            "credit_multiplier": 0.8,
            "preferred_rank": 0,
        }
        cheap_unpref = {
            **pref_costly,
            "profile_id": "pool-a:m-cheap",
            "model_id": "m-cheap",
            "origin_family": "fam-b",
            "credit_multiplier": 0.2,
            "preferred_rank": None,
        }
        cap_first = allocator.allocate_diverse_topology(
            [cheap_unpref, pref_costly],
            exec_roles=(),
            audit_roles=("REVIEW-1",),
            cost_balance_mode="weighted_then_cost",
            explicit_cost_balance_mode=True,
            prefer_higher_capability=True,
        )
        self.assertEqual(cap_first["audit_assignments"]["REVIEW-1"]["model_id"], "m-pref")
        cost_first_pref = allocator.allocate_diverse_topology(
            [cheap_unpref, pref_costly],
            exec_roles=(),
            audit_roles=("REVIEW-1",),
            cost_balance_mode="weighted_then_cost",
            explicit_cost_balance_mode=True,
            prefer_higher_capability=False,
        )
        self.assertEqual(cost_first_pref["audit_assignments"]["REVIEW-1"]["model_id"], "m-cheap")

    def test_p0_6_select_turn_executor_obeys_s_tier_audit_floor_cooldown_and_cost_pref(self) -> None:
        root = _isolated_env(self)
        self.assertTrue(satisfies_exec_tier("tier_s1", "tier_e1"))
        self.assertTrue(satisfies_exec_tier("tier_s2", "tier_e2"))
        self.assertFalse(satisfies_exec_tier("tier_s3", "tier_e2"))

        slotted = {
            "pool": "pool-x",
            "model_id": "m-s1",
            "skip_which_check": True,
            "modes": ["ask", "work"],
            "declared_readonly": True,
            "argv_template": [_PY, "-c", _ECHO, "{model}"],
        }
        # 1. S1 work-capable model satisfies exec_tier=tier_e1.
        work_entry = {**slotted, "declared_readonly": False}
        chosen_work = select_turn_executor(
            root,
            mode="work",
            executors=[work_entry],
            effective_config={
                "pool_preferred_models": {"pool-x": ["m-s1"]},
                "model_tier_overrides": {"m-s1": "tier_s1"},
                "model_credit_multipliers": {"m-s1": 0.4},
            },
            exec_tier="tier_e1",
        )
        self.assertEqual(chosen_work["resolved_model"], "m-s1")

        # 2. audit_role_min_tiers enforced in ask mode for REVIEW-1 (rejects tier_e3, selects tier_s1).
        chosen_audit = select_turn_executor(
            root,
            mode="ask",
            executors=[slotted],
            effective_config={
                "pool_preferred_models": {"pool-x": ["m-e3", "m-s1"]},
                "model_tier_overrides": {"m-e3": "tier_e3", "m-s1": "tier_s1"},
                "audit_role_min_tiers": {"REVIEW": "tier_s1"},
            },
            role="REVIEW-1",
        )
        self.assertEqual(chosen_audit["resolved_model"], "m-s1")

        # 3. ranking_preference=cost_first orders by credit even under weighted_then_cost with exec_tier=None.
        chosen_cheap = select_turn_executor(
            root,
            mode="ask",
            executors=[slotted],
            effective_config={
                "cost_balance_mode": "weighted_then_cost",
                "ranking_preference": "cost_first",
                "pool_preferred_models": {"pool-x": ["m-expensive", "m-cheap"]},
                "model_credit_multipliers": {"m-expensive": 1.0, "m-cheap": 0.1},
            },
        )
        self.assertEqual(chosen_cheap["resolved_model"], "m-cheap")
        self.assertEqual(chosen_cheap["resolved_model_credit"], 0.1)

        # 4. Active model cooldown skips cooled-down model.
        save_synced_project_matrix(
            root,
            project_id="proj",
            config_digest="c" * 64,
            pools={"pool-x": {"enabled": True}},
            models={
                "pool-x:m-cooled": {"pool": "pool-x", "model_id": "m-cooled", "origin_family": "fam-x", "capability_tier": "tier_s1"},
                "pool-x:m-healthy": {"pool": "pool-x", "model_id": "m-healthy", "origin_family": "fam-x", "capability_tier": "tier_s1"},
            },
            now_ts=1000,
        )
        record_project_model_cooldown(
            root,
            "pool-x",
            "m-cooled",
            reason="probe_failed",
            duration_sec=3600,
            evidence_tier="verified_readonly_invocation",
        )
        chosen_healthy = select_turn_executor(
            root,
            mode="ask",
            executors=[slotted],
            effective_config={"pool_preferred_models": {"pool-x": ["m-cooled", "m-healthy"]}},
        )
        self.assertEqual(chosen_healthy["resolved_model"], "m-healthy")

        with self.assertRaises(TaskTurnError):
            select_turn_executor(
                root,
                mode="ask",
                executors=[slotted],
                effective_config={"pool_preferred_models": {"pool-x": ["m-cooled"]}},
                candidate_models=["m-cooled"],
            )

    def test_p0_7_plan_draft_forwards_advisory_disabled_and_deficits(self) -> None:
        root = _isolated_env(self)
        captured: dict = {}

        def fake_select(project_root, **kwargs):
            captured.update(kwargs)
            return {"ok": False}

        ctx = {
            "root": root,
            "scan": {"models": []},
            "config_view": {"selection_policy": {}},
            "effective": {
                "advisory_seats_enabled": False,
                "advisory_seat_count": 0,
                "online_calibration_policy": {"enabled": True},
            },
            "executors": [],
            "author_families": (),
            "now_ts": 1000,
            "refresh_stale": False,
            "ttl_seconds": 3600,
            "dispatch_policy": {},
            "quota": {},
            "prior_usage": {},
            "enforce_exec_le_audit_default": False,
            "prior_audit": {},
            "active_cooldowns": {},
            "quota_low_pools": frozenset(),
            "probe_budget": 0,
            "probe_budget_state": {},
            "public_prior": None,
            "explicit_now_ts": True,
            "recent_records": (),
            "project_id": "p",
            "prior_audit_deficits": {"pool-a": {"deficit": 0.5, "updated_at": 1000}},
        }
        with mock.patch("synodx.orchestration.dispatch.dispatch_plan_draft.select_seats", side_effect=fake_select):
            _resolve_plan_seat(None, ctx)
        self.assertIs(captured["advisory_seats_enabled"], False)
        self.assertEqual(captured["advisory_seat_count"], 0)
        self.assertEqual(captured["prior_audit_deficits"], {"pool-a": {"deficit": 0.5, "updated_at": 1000}})
        self.assertEqual(captured["online_calibration_policy"], {"enabled": True})


if __name__ == "__main__":
    unittest.main()
