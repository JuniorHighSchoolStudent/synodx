"""Regression tests for Slice 2A-2a-2A: wave overflow recovery hardening."""

from __future__ import annotations

import argparse
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import audit_wave_execution as awe
from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import audit_wave_seat_selection as awss
from synodx.interfaces.cli import dispatch_cmd_audit_preflight as preflight
from synodx.interfaces.cli import dispatch_cmd_audit_runner as runner
from synodx.policy.routing import user_selection_policy as usp


def _base_state(policy: dict, role: str, role_req: dict, *, budget_max: int = 2) -> dict:
    return {
        "audit_capability_policy": dict(policy),
        "role_requirements": {role: role_req},
        "overflow_budget": preflight._OverflowBudget(budget_max) if budget_max is not None else None,
        "remaining_roles": [],
        "remaining_advisory_roles": [],
        "used_profiles": {"p1:m1"},
        "locked_formal_profiles": {role: "p1:m1"} if not role.startswith("ADVISORY-") else {},
        "locked_advisory_profiles": {role: "p1:m1"} if role.startswith("ADVISORY-") else {},
        "locked_formal_seats": {},
        "locked_advisory_seats": {},
        "selected_families": {"openai-gpt"},
        "reasons": [],
    }


def _policy(**overrides) -> dict:
    return {**usp.default_audit_capability_policy(), **overrides}


class Slice2A2a2aWaveRecoveryHardeningTests(unittest.TestCase):
    def test_ac1_tristate_process_spawned_exception_persistence_and_no_payload_safety(self) -> None:
        meta = {"profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt"}
        for raw_ps, want_ps, want_release in (
            ("MISSING", None, False),
            (None, None, False),
            (0, None, False),
            (True, True, False),
            (False, False, True),
        ):
            exc = ValueError("packaged_context_overflow_needs_reroute")
            exc.code = "packaged_context_overflow_needs_reroute"
            if raw_ps != "MISSING":
                exc._process_spawned = raw_ps
            outcome = awe._audit_exception_outcome(meta, 1, "r.json", "d1", exc, 5, {}, {})
            self.assertIs(outcome["process_spawned"], want_ps)
            self.assertEqual(outcome["error_code"], "packaged_context_overflow_needs_reroute")
            self.assertIs(awf._outcome_can_release_occupancy(outcome), want_release)
            rec = awf._build_failover_attempt_record("REVIEW-1", outcome, {"role_requirements": {}})
            self.assertIs(rec["process_spawned"], want_ps)

    def test_ac1_upstream_policy_blocked_exception_records_canonical_reason(self) -> None:
        pol = _policy(allow_auto_overflow_to_readonly_repo=False)
        req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}
        args = argparse.Namespace(_wave_scheduled_seat=True, _auto_preallocated_pool=False)
        with (
            mock.patch.object(runner, "_select_audit_seat_auto", return_value=("p1", "m1", False)),
            mock.patch.object(runner, "_audit_seat_and_profile", return_value=("openai-gpt", {"pool": "p1"})),
            mock.patch.object(runner, "_prepare_audit_prompt", return_value=("", [], None, "packaged_context_exceeds_byte_limit", True, False)),
            self.assertRaises(ValueError) as exc_ctx,
        ):
            runner._resolve_audit_attempt_context(
                Path("."), args, {}, {"audit_capability_policy": pol},
                {"role": "REVIEW-1", "pool": "p1", "model": "m1"},
                dict(req), {}, "explicit", 1000, None, "Review", [], preflight._OverflowBudget(2),
            )
        outcome = awe._audit_exception_outcome(
            {"profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt"},
            1, "r.json", "d1", exc_ctx.exception, 5, {}, {},
        )
        self.assertEqual(outcome["error_code"], "overflow_to_readonly_repo_blocked")
        self.assertIs(outcome["process_spawned"], False)
        role_req = dict(req)
        state = _base_state(pol, "REVIEW-1", role_req, budget_max=2)
        active_p, active_pools = {"p1:m1"}, {"p1": 1}
        self.assertFalse(
            awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", outcome, state, active_p, active_pools, set())
        )
        self.assertFalse(
            awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", outcome, state, active_p, active_pools, set())
        )
        self.assertEqual(state["reasons"], ["REVIEW-1:overflow_to_readonly_repo_blocked"])
        self.assertEqual(state["overflow_budget"].used, 0)
        self.assertEqual(active_p, {"p1:m1"})
        self.assertEqual(active_pools, {"p1": 1})
        self.assertEqual(state["remaining_roles"], [])
        self.assertEqual(role_req["effective_context_mode"], "packaged_repo")

    def test_ac1_governance_veto_blocks_release_and_recovery_even_when_unspawned_or_stopped(self) -> None:
        pol_true = _policy(allow_auto_overflow_to_readonly_repo=True)
        ro_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"}
        any_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}
        veto_payloads = [
            {"status": "readonly_violation", "execution": {"error_code": "audit_packaged_context_overflow", "qualified_stop_proven": True}},
            {"status": "working_tree_drifted", "execution": {"error_code": "audit_packaged_context_overflow", "qualified_stop_proven": True}},
            {"status": "failed", "evidence_invalidation": {"reason": "audit_workspace_mutated"}, "execution": {"error_code": "audit_packaged_context_overflow", "qualified_stop_proven": True}},
        ]
        for base_req in (ro_req, any_req):
            for p_base in veto_payloads:
                for ps_val in (False, True):
                    payload = {**p_base, "process_spawned": ps_val}
                    outcome = {
                        "profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt",
                        "status": "failed", "reason": "dispatch_failed:code=2",
                        "error_code": "audit_packaged_context_overflow",
                        "process_spawned": ps_val, "payload": payload,
                    }
                    role_req = dict(base_req)
                    state = _base_state(pol_true, "REVIEW-1", role_req, budget_max=2)
                    active_p, active_pools = {"p1:m1"}, {"p1": 1}
                    self.assertFalse(awf._outcome_can_release_occupancy(outcome))
                    self.assertFalse(
                        awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", outcome, state, active_p, active_pools, set())
                    )
                    self.assertEqual(state["overflow_budget"].used, 0)
                    self.assertEqual(active_p, {"p1:m1"})
                    self.assertEqual(role_req["effective_context_mode"], "packaged_repo")

    def test_ac1_execute_single_audit_return_receipt_projection_and_stop_proof_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req = argparse.Namespace(
                raw_output=str(root / "raw.md"),
                receipt=str(root / "receipt.json"),
                wp_audit_receipt=str(root / "wp.json"),
                task_file=str(root / "task.md"),
            )
            seat = {"profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt"}

            def _exec_return(payload_dict: dict) -> dict:
                with mock.patch.object(awe.dc, "_dispatch_audit", return_value=(payload_dict, 2)):
                    return awe._execute_single_audit("WP-1", "REVIEW-1", req, seat, attempt_idx=1)

            # 1) execution.error_code only + process_spawned=False -> projected, step 3 budget-free reuse.
            out_unspawned = _exec_return({
                "status": "failed",
                "process_spawned": False,
                "execution": {"error_code": "audit_packaged_context_overflow"},
            })
            self.assertIs(out_unspawned.get("process_spawned"), False)
            self.assertTrue(awf._is_overflow_outcome(out_unspawned))
            ro_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"}
            st1 = _base_state(_policy(allow_auto_overflow_to_readonly_repo=False), "REVIEW-1", ro_req, budget_max=0)
            self.assertTrue(awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", out_unspawned, st1, {"p1:m1"}, {"p1": 1}, set()))
            self.assertEqual(ro_req["effective_context_mode"], "readonly_repo")
            self.assertIs(ro_req["stripped_packaged_blocks"], True)
            self.assertNotIn("p1:m1", st1.get("role_excluded_profiles", {}).get("REVIEW-1", set()))

            # 2) Missing process_spawned & missing/False qualified_stop_proven -> fail-closed isolated.
            for qsp in (None, False):
                exec_block = {"error_code": "audit_packaged_context_overflow"}
                if qsp is not None:
                    exec_block["qualified_stop_proven"] = qsp
                out_unknown = _exec_return({"status": "failed", "execution": exec_block})
                self.assertNotIn("process_spawned", out_unknown)
                for base_req in (
                    {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"},
                    {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
                ):
                    st = _base_state(_policy(allow_auto_overflow_to_readonly_repo=True), "REVIEW-1", dict(base_req), budget_max=2)
                    ap, pools = {"p1:m1"}, {"p1": 1}
                    self.assertFalse(awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", out_unknown, st, ap, pools, set()))
                    self.assertEqual(st["overflow_budget"].used, 0)
                    self.assertEqual(ap, {"p1:m1"})
                    self.assertEqual(pools, {"p1": 1})

            # 3) Spawned with qualified_stop_proven=True -> step 4 reserves keyed budget, upgrades fields, excludes profile.
            out_stopped = _exec_return({
                "status": "failed",
                "process_spawned": True,
                "execution": {"error_code": "audit_packaged_context_overflow", "qualified_stop_proven": True},
            })
            self.assertIs(out_stopped.get("process_spawned"), True)
            any_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}
            st3 = _base_state(
                _policy(allow_auto_overflow_to_readonly_repo=True, allow_unmediated_readonly_overflow=True),
                "REVIEW-1", any_req, budget_max=1,
            )
            ap3, pools3 = {"p1:m1"}, {"p1": 1}
            self.assertTrue(awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", out_stopped, st3, ap3, pools3, set()))
            self.assertEqual(st3["overflow_budget"].used, 0)
            self.assertEqual(any_req["_overflow_budget_reservation_key"], "WP-1:REVIEW-1")
            self.assertFalse(st3["overflow_budget"].try_reserve("WP-2:REVIEW-1"))
            self.assertTrue(st3["overflow_budget"].commit("WP-1:REVIEW-1"))
            self.assertEqual(st3["overflow_budget"].used, 1)
            self.assertEqual(any_req["required_tool_access"], "readonly_repo")
            self.assertEqual(any_req["effective_context_mode"], "readonly_repo")
            self.assertIs(any_req["stripped_packaged_blocks"], True)
            self.assertIn("p1:m1", st3["role_excluded_profiles"]["REVIEW-1"])
            self.assertEqual(ap3, set())
            self.assertEqual(pools3, {"p1": 0})

    def test_ac2_step1_second_overflow_step4_budget_exhausted_and_advisory_exclusion(self) -> None:
        pol_true = _policy(allow_auto_overflow_to_readonly_repo=True)
        out_unspawned = {
            "profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt",
            "status": "failed", "reason": "packaged_context_overflow_needs_reroute",
            "error_code": "packaged_context_overflow_needs_reroute", "process_spawned": False,
        }
        # Step 1: post-switch readonly_repo / stripped_packaged_blocks exits early with budget > 0 untouched.
        ro_done = {"requested_context_mode": "auto", "effective_context_mode": "readonly_repo", "required_tool_access": "readonly_repo", "stripped_packaged_blocks": True}
        st_done = _base_state(pol_true, "REVIEW-1", ro_done, budget_max=2)
        self.assertFalse(awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", out_unspawned, st_done, {"p1:m1"}, {"p1": 1}, set()))
        self.assertEqual(st_done["overflow_budget"].used, 0)
        self.assertEqual(st_done["remaining_roles"], [])

        # Step 4: budget exhausted (0 or None) leaves role_req, occupancy, and queue untouched.
        for bmax in (0, None):
            any_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}
            st0 = _base_state(pol_true, "REVIEW-1", any_req, budget_max=bmax)
            ap0, pools0 = {"p1:m1"}, {"p1": 1}
            self.assertFalse(awf._try_wave_failure_recovery("WP-1", "REVIEW-1", "p1:m1", "p1", out_unspawned, st0, ap0, pools0, set()))
            self.assertEqual(any_req["required_tool_access"], "any")
            self.assertEqual(any_req["effective_context_mode"], "packaged_repo")
            self.assertEqual(ap0, {"p1:m1"})
            self.assertEqual(pools0, {"p1": 1})
            self.assertEqual(st0["remaining_roles"], [])

        # Advisory exclusion consumer in audit_wave_seat_selection._select_for_state_impl.
        seen_excl: list[set[str] | None] = []

        def _fake_select(_req, _roles, _excl, _busy, _limits):
            cur = awss._EXCLUDE_PROFILES_CTX.get()
            seen_excl.append(set(cur) if cur is not None else None)
            return {"advisory_seats": []}

        hooks = types.SimpleNamespace(select_remaining=_fake_select, select_remaining_strict=_fake_select)
        # 1) Confirmed unspawned readonly-floor advisor does NOT exclude p1:m1.
        adv_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"}
        st_adv_reuse = {
            **_base_state(pol_true, "ADVISORY-1", adv_req, budget_max=0),
            "sample_req": argparse.Namespace(), "formal_expected_cost": 1.0,
            "spent_advisory_cost": 0.0, "locked_advisory_cost": 0.0,
            "advisory_paid_cost_cap_ratio": 0.2, "advisory_role_sources": {"ADVISORY-1": "optional"},
        }
        self.assertTrue(awf._try_wave_failure_recovery("WP-1", "ADVISORY-1", "p1:m1", "p1", out_unspawned, st_adv_reuse, {"p1:m1"}, {"p1": 1}, set()))
        awss._select_for_state_impl(st_adv_reuse, (), set(), set(), None, advisory_role="ADVISORY-1", hooks=hooks)
        self.assertIsNone(seen_excl[-1])

        # 2) Spawned + qualified_stop_proven advisor DOES exclude p1:m1 and selector receives it.
        out_adv_stopped = {
            "profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "google-gemini",
            "status": "failed", "error_code": "audit_packaged_context_overflow", "process_spawned": True,
            "payload": {"status": "failed", "process_spawned": True, "execution": {"error_code": "audit_packaged_context_overflow", "qualified_stop_proven": True}},
        }
        adv_req2 = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"}
        st_adv_excl = {
            **_base_state(pol_true, "ADVISORY-1", adv_req2, budget_max=0),
            "sample_req": argparse.Namespace(), "formal_expected_cost": 1.0,
            "spent_advisory_cost": 0.0, "locked_advisory_cost": 0.0,
            "advisory_paid_cost_cap_ratio": 0.2, "advisory_role_sources": {"ADVISORY-1": "optional"},
        }
        self.assertTrue(awf._try_wave_failure_recovery("WP-1", "ADVISORY-1", "p1:m1", "p1", out_adv_stopped, st_adv_excl, {"p1:m1"}, {"p1": 1}, set()))
        awss._select_for_state_impl(st_adv_excl, (), set(), set(), None, advisory_role="ADVISORY-1", hooks=hooks)
        self.assertEqual(seen_excl[-1], {"p1:m1"})


if __name__ == "__main__":
    unittest.main()
