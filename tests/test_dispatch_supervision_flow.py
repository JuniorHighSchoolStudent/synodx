"""Unit tests for the persistent dispatch-supervision flow."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.pipeline import rolling_feature as rf
from synodx.orchestration.pipeline.rolling_feature import RollingFeature
from synodx.orchestration.scheduler.dispatch_supervision import supervise_event


def _event(event_id="event-1", wave_id="wave-1", wp_id="WP-1", **overrides):
    event = {
        "event_id": event_id,
        "wave_id": wave_id,
        "wp_id": wp_id,
        "policy_digest": "policy-digest-" + wave_id,
        "lease_epoch": 1,
        "kind": "ready",
        "ready_since": 1000,
        "now": 1020,
        "deadline_sec": 10,
        "legitimate_wait": "none",
        "dispatched": False,
        "duplicate": False,
        "budget_exhausted": False,
        "free_skipped_unexplained": False,
        "prompt_path": "C:/private/prompt.txt",
        "raw_error": "sensitive raw error text",
    }
    event.update(overrides)
    return event


def _policy(**overrides):
    policy = {
        "enabled": True,
        "mode": "s3_then_s2",
        "max_calls": 2,
        "max_credit_multiplier": 1.0,
        "allow_paid": True,
    }
    policy.update(overrides)
    return policy


def _rules(status, reasons=()):
    return lambda event: {"status": status, "reasons": list(reasons)}


def _suspect(event):
    return {"status": "suspect", "reasons": ["dispatch_overdue_not_dispatched"]}


class DispatchSupervisionFlowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_clear_rules_never_invokes_model(self):
        calls = []

        def invoke(tier, payload):
            calls.append((tier, payload))
            return {"action": "clear"}

        result = supervise_event(
            self.root, _event(), policy=_policy(), invoke=invoke,
            evaluate=_rules("clear"))
        self.assertEqual(result, {"status": "clear", "reasons": [], "tiers": []})
        self.assertEqual(calls, [])

    def test_hard_hold_and_unknown_never_invoke_model(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "clear"}

        cases = (
            ("hold", "model_mismatch"),
            ("unknown", "missing_required_field"),
        )
        for status, reason in cases:
            with self.subTest(status=status):
                result = supervise_event(
                    self.root, _event(), policy=_policy(), invoke=invoke,
                    evaluate=_rules(status, [reason]))
                self.assertEqual(result["status"], "hold")
                self.assertIn(reason, result["reasons"])
                self.assertEqual(result["tiers"], [])
        self.assertEqual(calls, [])

    def test_rules_only_default_and_uncovered_modes(self):
        event = _event()
        cases = (
            (_policy(mode=None), ["rules_only_mode"]),
            (_policy(mode="rules_only"), ["rules_only_mode"]),
            (_policy(enabled=False), ["policy_disabled"]),
            (_policy(allow_paid=False), ["paid_not_allowed"]),
        )
        for policy, expected in cases:
            with self.subTest(policy=policy):
                normalized = {k: v for k, v in policy.items() if v is not None}
                result = supervise_event(
                    self.root, event, policy=normalized, invoke=lambda *_: None,
                    evaluate=_suspect)
                self.assertEqual(result["status"], "uncovered")
                self.assertEqual(result["reasons"], expected)
                self.assertEqual(result["tiers"], [])
        no_seat = supervise_event(
            self.root, event, policy=_policy(mode="s2", max_calls=1),
            invoke=None, evaluate=_suspect)
        self.assertEqual(no_seat["status"], "uncovered")
        self.assertEqual(no_seat["reasons"], ["no_qualified_seat"])

    def test_invalid_policy_never_invokes(self):
        calls = []
        bad_policies = (
            "not-a-mapping",
            {"enabled": True, "mode": "s2", "max_calls": 1, "unknown": 1},
            {"mode": "s2", "max_calls": 1},
            {"enabled": "yes", "mode": "s2", "max_calls": 1},
            {"enabled": True, "mode": "s9", "max_calls": 1},
            {"enabled": True, "mode": "s2", "max_calls": -1},
            {"enabled": True, "mode": "s2", "max_calls": "1"},
            {"enabled": True, "mode": "s2", "max_calls": 1,
             "max_credit_multiplier": 0},
            {"enabled": True, "mode": "s2", "max_calls": 1,
             "max_credit_multiplier": True},
            {"enabled": True, "mode": "s2", "max_calls": 1, "allow_paid": 1},
        )
        for policy in bad_policies:
            with self.subTest(policy=policy):
                result = supervise_event(
                    self.root, _event(), policy=policy,
                    invoke=lambda *_: calls.append(1) or {"action": "clear"},
                    evaluate=_suspect)
                self.assertEqual(result["status"], "hold")
                self.assertIn("policy_invalid", result["reasons"])
        self.assertEqual(calls, [])

    def test_s3_escalates_to_s2_once_with_sanitized_payload(self):
        calls = []

        def invoke(tier, payload):
            calls.append((tier, payload))
            return {"action": "escalate" if tier == "tier_s3" else "clear"}

        event = _event(
            raw_error="SECRET-RAW-ERROR", prompt_path="C:/private/secret.txt",
            credential="token-abc-123")
        result = supervise_event(
            self.root, event, policy=_policy(mode="s3_then_s2", max_calls=2),
            invoke=invoke, evaluate=_suspect)
        self.assertEqual(result["status"], "clear")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["tiers"], ["tier_s3", "tier_s2"])
        self.assertEqual([tier for tier, _ in calls], ["tier_s3", "tier_s2"])
        for tier, payload in calls:
            self.assertEqual(payload["tier"], tier)
            self.assertTrue(set(payload) <= {"tier", "reasons", "kind"})
            self.assertEqual(payload["kind"], "ready")
            self.assertIn(
                "dispatch_overdue_not_dispatched", payload["reasons"])
            rendered = repr(payload)
            for secret in ("SECRET-RAW-ERROR", "private", "secret.txt",
                           "token-abc-123", "sensitive"):
                self.assertNotIn(secret, rendered)

    def test_tier_actions_limits_and_invalid_responses(self):
        cases = (
            ("s3-clear", "s3_then_s2", "clear", 2, "clear", None,
             ["tier_s3"], None),
            ("s3-pause", "s3_then_s2", "pause", 2, "hold", "action_pause",
             ["tier_s3"], None),
            ("s3-reselect", "s3_then_s2", "reselect", 2, "hold",
             "reselect_suggested", ["tier_s3"], "reselect"),
            ("s2-clear", "s2", "clear", 1, "clear", None,
             ["tier_s2"], None),
            ("s2-escalate", "s2", "escalate", 2, "hold", "escalation_limit",
             ["tier_s2"], None),
        )
        for event_id, mode, action, max_calls, status, reason, tiers, suggested in cases:
            with self.subTest(event_id=event_id):
                calls = []
                result = supervise_event(
                    self.root, _event(event_id=event_id, wave_id="wave-" + event_id),
                    policy=_policy(mode=mode, max_calls=max_calls),
                    invoke=lambda tier, payload, a=action: calls.append(tier) or (
                        {"action": a}), evaluate=_suspect)
                self.assertEqual(result["status"], status)
                if reason is not None:
                    self.assertIn(reason, result["reasons"])
                self.assertEqual(result["tiers"], tiers)
                self.assertEqual(calls, tiers)
                if suggested is not None:
                    self.assertEqual(result.get("suggested_action"), suggested)

        calls = []
        result = supervise_event(
            self.root, _event(event_id="s3-budget", wave_id="wave-s3-budget"),
            policy=_policy(mode="s3_then_s2", max_calls=1),
            invoke=lambda tier, payload: calls.append(tier) or {
                "action": "escalate"}, evaluate=_suspect)
        self.assertEqual(result["status"], "hold")
        self.assertIn("escalation_budget_exhausted", result["reasons"])
        self.assertEqual(calls, ["tier_s3"])

        for index, raw in enumerate((None, {"action": "approve"}, ["clear"])):
            with self.subTest(invalid=raw):
                calls = []
                event_id = "bad-%d" % index
                result = supervise_event(
                    self.root, _event(event_id=event_id, wave_id="wave-" + event_id),
                    policy=_policy(mode="s2", max_calls=1),
                    invoke=lambda tier, payload, r=raw: calls.append(tier) or r,
                    evaluate=_suspect)
                self.assertEqual(result["status"], "hold")
                self.assertEqual(len(calls), 1)

    def test_idempotent_completed_result_and_digest_mismatch_hold(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "clear"}

        event = _event(event_id="evt-idem", wave_id="wave-idem")
        policy = _policy(mode="s2", max_calls=2)
        first = supervise_event(
            self.root, event, policy=policy, invoke=invoke, evaluate=_suspect)
        self.assertEqual(first["status"], "clear")
        self.assertEqual(calls, ["tier_s2"])

        replay_event = dict(event, lease_epoch=9, attempt=2, lease_id="lease-9")
        second = supervise_event(
            self.root, replay_event, policy=policy, invoke=invoke,
            evaluate=_rules("clear"))
        self.assertEqual(second, first)
        self.assertEqual(calls, ["tier_s2"])

        changed_input = dict(event, now=9999)
        third = supervise_event(
            self.root, changed_input, policy=policy, invoke=invoke,
            evaluate=_rules("clear"))
        self.assertEqual(third["status"], "hold")
        self.assertIn("input_digest_mismatch", third["reasons"])

        changed_auth = dict(event, policy_digest="other-policy-digest")
        fourth = supervise_event(
            self.root, changed_auth, policy=policy, invoke=invoke,
            evaluate=_rules("clear"))
        self.assertEqual(fourth["status"], "hold")
        self.assertIn("policy_digest_mismatch", fourth["reasons"])

        changed_policy = _policy(mode="s2", max_calls=5)
        fifth = supervise_event(
            self.root, event, policy=changed_policy, invoke=invoke,
            evaluate=_rules("clear"))
        self.assertEqual(fifth["status"], "hold")
        self.assertIn("policy_digest_mismatch", fifth["reasons"])
        self.assertEqual(calls, ["tier_s2"])

    def test_concurrent_duplicate_does_not_reenter(self):
        calls = []
        started = threading.Event()
        release = threading.Event()

        def invoke(tier, payload):
            calls.append(tier)
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return {"action": "clear"}

        event = _event(event_id="evt-concurrent")
        policy = _policy(mode="s2", max_calls=2)
        holder = {}

        def run():
            holder["result"] = supervise_event(
                self.root, event, policy=policy, invoke=invoke,
                evaluate=_suspect)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            second = supervise_event(
                self.root, event, policy=policy, invoke=invoke,
                evaluate=_suspect)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["tier_s2"])
        self.assertEqual(holder["result"]["status"], "clear")
        self.assertEqual(second["status"], "hold")
        self.assertIn("event_in_flight", second["reasons"])

    def test_wave_max_calls_shared_across_issues(self):
        calls = []
        started = threading.Event()
        release = threading.Event()

        def invoke(tier, payload):
            calls.append(tier)
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return {"action": "clear"}

        policy = _policy(mode="s2", max_calls=1)
        event_a = _event(event_id="evt-a", wave_id="wave-shared")
        event_b = _event(event_id="evt-b", wave_id="wave-shared")
        holder = {}

        def run():
            holder["result"] = supervise_event(
                self.root, event_a, policy=policy, invoke=invoke,
                evaluate=_suspect)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            second = supervise_event(
                self.root, event_b, policy=policy, invoke=invoke,
                evaluate=_suspect)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["tier_s2"])
        self.assertEqual(holder["result"]["status"], "clear")
        self.assertEqual(second["status"], "uncovered")
        self.assertIn("call_budget_exhausted", second["reasons"])

    def test_new_issue_cannot_raise_the_frozen_wave_budget(self):
        calls = []
        def observe(tier, event):
            calls.append(tier)
            return {"action": "clear"}
        for key, budget, expected in (("one", 1, "clear"), ("two", 2, "hold")):
            result = supervise_event(
                self.root, _event(key), policy=_policy(mode="s2", max_calls=budget),
                invoke=observe, evaluate=_suspect)
            self.assertEqual(result["status"], expected)
        self.assertEqual(calls, ["tier_s2"])

    def test_model_exception_and_crash_remain_held(self):
        calls = []

        def failing(tier, payload):
            calls.append(tier)
            raise RuntimeError("model failed")

        event = _event(event_id="evt-exception")
        policy = _policy(mode="s2", max_calls=5)
        first = supervise_event(
            self.root, event, policy=policy, invoke=failing,
            evaluate=_suspect)
        self.assertEqual(first["status"], "hold")
        self.assertIn("invoke_error", first["reasons"])
        replay = supervise_event(
            self.root, event, policy=policy,
            invoke=lambda *_: calls.append("again") or {"action": "clear"},
            evaluate=_suspect)
        self.assertEqual(replay["status"], "hold")
        self.assertIn("event_held_uncertain", replay["reasons"])
        self.assertEqual(calls, ["tier_s2"])

        class _Crash(BaseException):
            pass

        crash_calls = []

        def crashing(tier, payload):
            crash_calls.append(tier)
            raise _Crash()

        crash_event = _event(event_id="evt-crash", wave_id="wave-crash")
        with self.assertRaises(_Crash):
            supervise_event(
                self.root, crash_event, policy=policy, invoke=crashing,
                evaluate=_suspect)
        crash_replay = supervise_event(
            self.root, crash_event, policy=policy,
            invoke=lambda *_: crash_calls.append("again") or {
                "action": "clear"}, evaluate=_suspect)
        self.assertEqual(crash_replay["status"], "hold")
        self.assertIn("event_in_flight", crash_replay["reasons"])
        self.assertEqual(crash_calls, ["tier_s2"])

    def test_recursion_rejected_and_reentrant_call_blocked(self):
        calls = []
        for recursive_event in (
                _event(kind="supervision"),
                _event(recursive=True),
                _event(supervision_depth=1)):
            result = supervise_event(
                self.root, recursive_event, policy=_policy(),
                invoke=lambda *_: calls.append(1) or {"action": "clear"},
                evaluate=_rules("clear"))
            self.assertEqual(result["status"], "hold")
            self.assertIn(
                "supervision_recursion_forbidden", result["reasons"])
        self.assertEqual(calls, [])

        event = _event(event_id="evt-reentrant")
        policy = _policy(mode="s2", max_calls=2)
        inner = {}

        def invoke(tier, payload):
            calls.append(tier)
            inner["result"] = supervise_event(
                self.root, event, policy=policy,
                invoke=lambda *_: calls.append("inner") or {"action": "clear"},
                evaluate=_suspect)
            return {"action": "clear"}

        outer = supervise_event(
            self.root, event, policy=policy, invoke=invoke, evaluate=_suspect)
        self.assertEqual(outer["status"], "clear")
        self.assertEqual(inner["result"]["status"], "hold")
        self.assertIn("event_in_flight", inner["result"]["reasons"])
        self.assertEqual(calls, ["tier_s2"])

    def test_uncovered_does_not_consume_authorization(self):
        event = _event(event_id="evt-uncovered")
        first = supervise_event(
            self.root, event, policy=_policy(mode="rules_only"),
            invoke=lambda *_: self.fail("must not invoke"), evaluate=_suspect)
        self.assertEqual(first["status"], "uncovered")
        calls = []
        second = supervise_event(
            self.root, event, policy=_policy(mode="s2", max_calls=1),
            invoke=lambda tier, payload: calls.append(tier) or {
                "action": "clear"}, evaluate=_suspect)
        self.assertEqual(second["status"], "clear")
        self.assertEqual(calls, ["tier_s2"])

    def test_evaluator_failures_fail_closed(self):
        calls = []

        def invoke(tier, payload):
            calls.append(tier)
            return {"action": "clear"}

        def raising(event):
            raise RuntimeError("rule failure")

        cases = (
            (raising, "rule_evaluation_error"),
            (lambda event: None, "invalid_rule_result"),
            (lambda event: {"status": "maybe", "reasons": []},
             "invalid_rule_result"),
        )
        for evaluator, reason in cases:
            with self.subTest(reason=reason):
                result = supervise_event(
                    self.root, _event(), policy=_policy(), invoke=invoke,
                    evaluate=evaluator)
                self.assertEqual(result["status"], "hold")
                self.assertIn(reason, result["reasons"])
        self.assertEqual(calls, [])


class _ReceiptBarrier:
    def __init__(self, receipt, head, metadata):
        self.receipt = receipt
        self.head = head
        self.metadata = metadata
        self.saved = []

    def _load(self, wp, key):
        return self.receipt

    def _save(self, wp, key, value):
        self.saved.append((wp, key, value))

    def _metadata(self, wp, revision):
        return self.metadata

    def _anchor(self, wp):
        return "anchor"

    def _authors(self, summary, families):
        return ["worker"]


class RejectionRepairContradictionTests(unittest.TestCase):
    CODE = "ephemeral_worktree_writeset_violation"

    def _fixture(self, head, metadata):
        summary = {
            "qualified_stop_proven": True,
            "ok": False,
            "stop_unproven": False,
            "code": self.CODE,
            "wp_id": "wp-1",
            "applied_paths": [],
            "deleted_paths": [],
            "write_set": ["src/example.py"],
            "review_route": {"review_metadata": metadata},
        }
        receipt = {
            "status": "failed",
            "ok": False,
            "applied": False,
            "code": self.CODE,
            "head_commit": head,
            "applied_paths": [],
            "deleted_paths": [],
            "work_packages": [summary],
        }
        return receipt, summary

    def test_contradictory_zero_write_receipt_never_enters_repair(self):
        head = "head-commit"
        wp = {"wp_id": "wp-1", "declared_write_set": ["src/example.py"]}
        metadata = {"wp_id": "wp-1", "revision": 0}
        cases = (
            ("receipt_applied_paths", "receipt", "applied_paths"),
            ("receipt_deleted_paths", "receipt", "deleted_paths"),
            ("summary_applied_paths", "summary", "applied_paths"),
            ("summary_deleted_paths", "summary", "deleted_paths"),
        )
        for name, target, field in cases:
            with self.subTest(contradiction=name):
                receipt, summary = self._fixture(head, metadata)
                (summary if target == "summary" else receipt)[field] = [
                    "src/example.py"]
                barrier = _ReceiptBarrier(receipt, head, metadata)
                assess = mock.Mock(return_value="must not diagnose")
                feature = RollingFeature.__new__(RollingFeature)
                feature.barrier = barrier
                feature.assess_rejection = assess
                feature.plan = {"author_family": ["owner"]}
                feature.root = Path(".")
                feature.anchor = {}
                feature._active = lambda: True
                with mock.patch.object(
                        rf, "_eligible_paths", return_value=["src/example.py"]):
                    repaired = feature._repair_rejection(wp, 0, self.CODE)
                self.assertIs(repaired, False)
                assess.assert_not_called()
                self.assertEqual(barrier.saved, [])


if __name__ == "__main__":
    unittest.main()
