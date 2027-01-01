"""Fault-matrix acceptance tests for public dispatch-supervision entries."""

import copy
import tempfile
import threading
import unittest
from pathlib import Path

from synodx.orchestration.scheduler.dispatch_supervision import supervise_event
from synodx.policy.quorum.dispatch_supervision import evaluate_dispatch
from tests.test_dispatch_supervision_flow import _event, _policy
from tests.test_dispatch_supervision_rules import _result_event


def _result_for(wave_id="wave-matrix", event_id="evt-result",
                wp_id="wp-matrix", **overrides):
    event = _result_event(event_id=event_id, **overrides)
    event.update({
        "wave_id": wave_id,
        "wp_id": wp_id,
        "policy_digest": "policy-digest-" + wave_id,
        "lease_epoch": 1,
    })
    return event


class DispatchSupervisionFaultMatrixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_duplicate_delivery_replay_and_concurrent_no_extra_call(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "clear"}

        event = _event(event_id="evt-replay", wave_id="wave-replay")
        policy = _policy(mode="s2", max_calls=2)
        first = supervise_event(
            self.root, event, policy=policy, invoke=invoke)
        self.assertEqual(first["status"], "clear")
        self.assertEqual(calls, ["tier_s2"])

        replay = dict(event, lease_id="lease-retry", attempt=3,
                      lease_epoch=9, run_generation=4)
        second = supervise_event(
            self.root, replay, policy=policy,
            invoke=lambda *_: calls.append("retry") or {"action": "clear"})
        self.assertEqual(second, first)
        self.assertEqual(calls, ["tier_s2"])

        started = threading.Event()
        release = threading.Event()
        concurrent_calls = []
        holder = {}
        concurrent_event = _event(
            event_id="evt-concurrent", wave_id="wave-concurrent")

        def blocking_invoke(tier, payload):
            concurrent_calls.append(tier)
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return {"action": "clear"}

        def run_first():
            holder["result"] = supervise_event(
                self.root, concurrent_event, policy=policy,
                invoke=blocking_invoke)

        thread = threading.Thread(target=run_first)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            duplicate = supervise_event(
                self.root, concurrent_event, policy=policy,
                invoke=blocking_invoke)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(concurrent_calls, ["tier_s2"])
        self.assertEqual(holder["result"]["status"], "clear")
        self.assertEqual(duplicate["status"], "hold")
        self.assertIn("event_in_flight", duplicate["reasons"])

    def test_cross_event_same_issue_repeat_is_bounded(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "clear"}

        policy = _policy(mode="s2", max_calls=1)
        event_a = _event(
            event_id="evt-first", wave_id="wave-repeat", wp_id="WP-1")
        event_b = _event(
            event_id="evt-retry", wave_id="wave-repeat", wp_id="WP-1")
        first = supervise_event(
            self.root, event_a, policy=policy, invoke=invoke)
        second = supervise_event(
            self.root, event_b, policy=policy, invoke=invoke)
        self.assertEqual(first["status"], "clear")
        self.assertEqual(second["status"], "uncovered")
        self.assertIn("call_budget_exhausted", second["reasons"])
        self.assertEqual(calls, ["tier_s2"])

        started = threading.Event()
        release = threading.Event()
        concurrent_calls = []
        holder = {}
        concurrent_wave = "wave-repeat-concurrent"
        concurrent_a = _event(
            event_id="evt-a", wave_id=concurrent_wave, wp_id="WP-1")
        concurrent_b = _event(
            event_id="evt-b", wave_id=concurrent_wave, wp_id="WP-1")

        def blocking_invoke(tier, payload):
            concurrent_calls.append(tier)
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return {"action": "clear"}

        def run_first():
            holder["result"] = supervise_event(
                self.root, concurrent_a, policy=policy,
                invoke=blocking_invoke)

        thread = threading.Thread(target=run_first)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            other = supervise_event(
                self.root, concurrent_b, policy=policy,
                invoke=blocking_invoke)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(concurrent_calls, ["tier_s2"])
        self.assertEqual(holder["result"]["status"], "clear")
        self.assertEqual(other["status"], "uncovered")
        self.assertIn("call_budget_exhausted", other["reasons"])

    def test_overdue_dispatch_is_separated_from_legitimate_wait(self):
        policy = _policy(mode="s2", max_calls=1)
        cases = (
            ("overdue", {"legitimate_wait": "none"}, ["tier_s2"]),
            ("authorization", {"legitimate_wait": "authorization"}, []),
            ("dependency", {"legitimate_wait": "dependency"}, []),
            ("capacity", {"legitimate_wait": "capacity"}, []),
            (
                "already-dispatched",
                {"legitimate_wait": "none", "dispatched": True},
                [],
            ),
        )
        for label, overrides, expected_calls in cases:
            with self.subTest(label=label):
                calls = []
                event = _event(
                    event_id="evt-" + label, wave_id="wave-" + label,
                    ready_since=1000, now=2000, deadline_sec=10,
                    **overrides)
                result = supervise_event(
                    self.root, event, policy=policy,
                    invoke=lambda tier, payload, c=calls: (
                        c.append(tier) or {"action": "clear"}))
                self.assertEqual(calls, expected_calls)
                self.assertEqual(result["status"], "clear")
                verdict = evaluate_dispatch(event)
                if expected_calls:
                    self.assertEqual(verdict["status"], "suspect")
                    self.assertIn(
                        "dispatch_overdue_not_dispatched", verdict["reasons"])
                else:
                    self.assertEqual(verdict, {"status": "clear", "reasons": []})

    def test_s3_suspect_escalates_to_s2_within_total_budget(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "escalate" if tier == "tier_s3" else "clear"}

        event = _event(event_id="evt-escalate", wave_id="wave-escalate")
        policy = _policy(mode="s3_then_s2", max_calls=2)
        result = supervise_event(
            self.root, event, policy=policy, invoke=invoke)
        self.assertEqual(result["status"], "clear")
        self.assertEqual(result["tiers"], ["tier_s3", "tier_s2"])
        self.assertEqual(calls, ["tier_s3", "tier_s2"])

        replay = dict(event, lease_epoch=7, attempt=2, lease_id="lease-7")
        again = supervise_event(
            self.root, replay, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(again, result)
        self.assertEqual(calls, ["tier_s3", "tier_s2"])

        followup = _event(
            event_id="evt-escalate-next", wave_id="wave-escalate")
        denied = supervise_event(
            self.root, followup, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(denied["status"], "uncovered")
        self.assertIn("call_budget_exhausted", denied["reasons"])
        self.assertEqual(calls, ["tier_s3", "tier_s2"])

    def test_s3_escalation_stopped_by_total_budget(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "escalate"}

        event = _event(event_id="evt-budget", wave_id="wave-budget")
        policy = _policy(mode="s3_then_s2", max_calls=1)
        result = supervise_event(
            self.root, event, policy=policy, invoke=invoke)
        self.assertEqual(result["status"], "hold")
        self.assertIn("escalation_budget_exhausted", result["reasons"])
        self.assertEqual(result["tiers"], ["tier_s3"])
        self.assertEqual(calls, ["tier_s3"])

        replay = supervise_event(
            self.root, event, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(replay, result)
        self.assertEqual(calls, ["tier_s3"])

        s2_event = _event(
            event_id="evt-s2-limit", wave_id="wave-s2-limit")
        s2_result = supervise_event(
            self.root, s2_event,
            policy=_policy(mode="s2", max_calls=2),
            invoke=lambda tier, payload: {"action": "escalate"})
        self.assertEqual(s2_result["status"], "hold")
        self.assertIn("escalation_limit", s2_result["reasons"])

    def test_result_faults_block_model_override(self):
        cases = (
            ("stop-unproven", {"qualified_stop_proven": False},
             "qualified_stop_not_proven"),
            ("model-mismatch", {"actual_model": "model-b"},
             "model_mismatch"),
            ("budget-exhausted", {"budget_exhausted": True},
             "budget_exhausted"),
            ("unverified", {"verified": False}, "result_unverified"),
            ("execution-failed", {"execution_ok": False},
             "execution_failed"),
        )
        for label, overrides, expected_reason in cases:
            with self.subTest(label=label):
                calls = []
                event = _result_for(
                    wave_id="wave-" + label, event_id="evt-" + label,
                    **overrides)
                result = supervise_event(
                    self.root, event,
                    policy=_policy(mode="s2", max_calls=3),
                    invoke=lambda tier, payload, c=calls: (
                        c.append(tier) or {"action": "clear"}))
                self.assertEqual(result["status"], "hold")
                self.assertIn(expected_reason, result["reasons"])
                self.assertEqual(calls, [])

    def test_insufficient_call_budget_never_invokes_model(self):
        calls = []
        event = _event(event_id="evt-zero-budget", wave_id="wave-zero-budget")
        result = supervise_event(
            self.root, event,
            policy=_policy(mode="s2", max_calls=0),
            invoke=lambda tier, payload: (
                calls.append(tier) or {"action": "clear"}))
        self.assertEqual(result["status"], "uncovered")
        self.assertEqual(result["reasons"], ["call_budget_exhausted"])
        self.assertEqual(calls, [])

    def test_reselect_is_suggestion_only_without_writeback(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "reselect"}

        event = _result_for(
            wave_id="wave-reselect", event_id="evt-reselect",
            free_skipped_unexplained=True)
        snapshot = copy.deepcopy(event)
        policy = _policy(mode="s2", max_calls=1)
        result = supervise_event(
            self.root, event, policy=policy, invoke=invoke)
        self.assertEqual(event, snapshot)
        self.assertEqual(result["status"], "hold")
        self.assertIn("reselect_suggested", result["reasons"])
        self.assertEqual(result.get("suggested_action"), "reselect")
        self.assertEqual(result["tiers"], ["tier_s2"])
        self.assertTrue(
            set(result) <= {"status", "reasons", "tiers", "suggested_action"})
        self.assertEqual(calls, ["tier_s2"])

        replay = dict(event, lease_id="lease-again", attempt=2, lease_epoch=4)
        repeated = supervise_event(
            self.root, replay, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(repeated, result)
        self.assertEqual(calls, ["tier_s2"])

        repaired = dict(event, free_skipped_unexplained=False)
        self_repair = supervise_event(
            self.root, repaired, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(self_repair["status"], "hold")
        self.assertIn("input_digest_mismatch", self_repair["reasons"])
        self.assertEqual(calls, ["tier_s2"])

        new_event = _event(
            event_id="evt-reselect-again", wave_id="wave-reselect",
            wp_id="wp-matrix")
        new_attempt = supervise_event(
            self.root, new_event, policy=policy,
            invoke=lambda *_: calls.append("extra") or {"action": "clear"})
        self.assertEqual(new_attempt["status"], "uncovered")
        self.assertIn("call_budget_exhausted", new_attempt["reasons"])
        self.assertEqual(calls, ["tier_s2"])



class FreshCooldownWaveTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from synodx.storage.ledgers.store_role_handshakes import scheduler_write_claim_scope
        from synodx.interfaces.cli import dispatch_cmd_escalation_prep as prep
        from synodx.orchestration.dispatch import dispatch_executor_profile as profiles
        from synodx.storage.ledgers import store_project_capability_matrix as matrix

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paths = ["a.py"]
        self.wave = {}
        self.enterContext(scheduler_write_claim_scope(self.root, self.paths, wave_control=self.wave))
        self.args = SimpleNamespace(_parent_scheduler_lease_id=self.wave["lease_id"])
        self.select = self.enterContext(patch.object(prep, "_select_for_step"))
        self.cached = self.enterContext(patch.object(prep, "_take_prefetched_selection"))
        self.active = self.enterContext(patch.object(matrix, "load_project_active_cooldowns"))
        self.enterContext(patch.object(profiles, "match_executor_profile", return_value={"id": "worker"}))
        self.enterContext(patch.object(profiles, "compute_executor_fingerprint", return_value="verified"))
        self.active.return_value = self.cooldowns()
        self.cfg = dict(plugin_configs={"dispatch_supervision":{"enabled":True}})
        self.state = dict(args=self.args,root=self.root, resolved_ws=self.paths, executors=[],
                          config_view={},effective=self.cfg,failed_attempts=[],scan={},audit_roles=[],
                          policy={},quota={},prior_usage={},prior_audit={},quota_low_pools=[],probe_budget_state={})
        self.cached.return_value = self.seat("initial")
        self.select.return_value = self.seat("free")

    def cooldowns(self, fingerprint="verified", candidate="initial"):
        value = dict(pool="pool",model_id=candidate,evidence_tier="work",fingerprint=fingerprint)
        return {("pool",candidate,"work",fingerprint):value}

    def seat(self, model, cost=0.0):
        return dict(ok=True, exec_seats=[dict(role="EXEC-E2",pool="pool",model=model,profile_id="pool:"+model,
                                            evidence={"evidence_tier":"work"},credit_multiplier=cost)])

    def choose(self):
        from synodx.interfaces.cli.dispatch_cmd_escalation_prep import _attempt_selection
        return _attempt_selection(self.state, ("EXEC-E2",), {}, self.cfg, 3, 100, {}, 1, {"author"})

    def test_bound_wave_reselects_once_without_probing(self):
        result = self.choose()
        self.assertEqual(result["exec_seats"][0]["model"], "free")
        self.assertEqual(self.select.call_args.kwargs["probe_budget"],0)
        self.assertEqual(self.select.call_args.kwargs["author_families"],{"author"})
        self.assertTrue(result["selection_diagnostics"]["selection_correction"]["attempted"])
        self.assertEqual(self.choose()["hold"]["code"], "fresh_cooldown_limit")
        self.assertEqual(self.select.call_count,1)

    def test_normal_choice_is_rechecked_after_allocation(self):
        self.cached.return_value = None
        self.select.side_effect = [self.seat("initial"),self.seat("free")]
        self.assertEqual(self.choose()["exec_seats"][0]["model"],"free")
        self.assertEqual([c.kwargs["probe_budget"] for c in self.select.call_args_list],[3,0])

    def test_intervening_cooldown_blocks_second_target(self):
        self.active.side_effect = [self.cooldowns(), self.cooldowns(), self.cooldowns(candidate="free")]
        self.assertEqual(self.choose()["hold"]["code"],"fresh_cooldown_unavailable")

    def test_inactive_supervision_unrelated_identity_and_locks(self):
        self.active.return_value = self.cooldowns("different")
        self.assertIs(self.choose(), self.cached.return_value)
        self.active.return_value = self.cooldowns()
        self.args.expected_exec_profile = "pool:initial"
        self.assertEqual(self.choose()["hold"]["code"],"fresh_cooldown_locked")
        self.cfg["plugin_configs"]["dispatch_supervision"]["enabled"] = False
        self.assertIs(self.choose(), self.cached.return_value)
        self.args._parent_scheduler_lease_id = None
        self.assertIs(self.choose(), self.cached.return_value)
        self.select.assert_not_called()

    def test_different_role_and_stale_lease_cannot_replace(self):
        changed = self.seat("other")
        changed["exec_seats"][0]["role"] = "EXEC-E1"
        self.select.return_value = changed
        self.assertEqual(self.choose()["hold"]["code"], "fresh_cooldown_role_mismatch")
        self.assertEqual(self.choose()["hold"]["code"], "fresh_cooldown_limit")
        self.select.assert_called_once()
        self.state["fresh_cooldown_reselected"] = False
        self.args._parent_scheduler_lease_id = "nonexistent"
        self.assertIs(self.choose(), self.cached.return_value)
        self.select.assert_called_once()

    def test_role_binding_and_already_started(self):
        self.cfg["role_model_bindings"] = {"EXEC-E2": "initial"}
        self.assertEqual(self.choose()["hold"]["code"], "fresh_cooldown_locked")
        self.cfg.pop("role_model_bindings")
        self.state["attempt_started"] = True
        self.assertIs(self.choose(), self.cached.return_value)
        self.select.assert_not_called()

    def test_paid_unknown_and_no_candidate_fail_closed(self):
        for result in [self.seat("paid",0.3),self.seat("unknown",None),dict(ok=False)]:
            self.state.pop("fresh_cooldown_reselected",None)
            self.select.return_value = result
            self.assertFalse(self.choose()["ok"])


if __name__ == "__main__":
    unittest.main()
