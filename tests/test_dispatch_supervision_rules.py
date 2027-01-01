"""Unit tests for the pure dispatch-supervision event evaluator."""

import copy
import unittest

from synodx.policy.quorum import dispatch_supervision as rules


def _ready_event(**overrides):
    event = {
        "kind": "ready",
        "event_id": "wave:wp-1:ready:issue-1",
        "ready_since": 1000,
        "now": 1005,
        "deadline_sec": 10,
        "legitimate_wait": "none",
        "dispatched": False,
        "expected_model": "model-a",
        "actual_model": "model-a",
        "qualified_stop_proven": True,
        "execution_ok": True,
        "verified": True,
        "duplicate": False,
        "budget_exhausted": False,
        "free_skipped_unexplained": False,
    }
    event.update(overrides)
    return event


def _result_event(**overrides):
    event = {
        "kind": "result",
        "event_id": "wave:wp-1:result:issue-1",
        "ready_since": 1000,
        "now": 1020,
        "deadline_sec": 10,
        "legitimate_wait": "none",
        "dispatched": True,
        "expected_model": "model-a",
        "actual_model": "model-a",
        "qualified_stop_proven": True,
        "execution_ok": True,
        "verified": True,
        "duplicate": False,
        "budget_exhausted": False,
        "free_skipped_unexplained": False,
    }
    event.update(overrides)
    return event


class DispatchSupervisionReadyTests(unittest.TestCase):
    def test_not_yet_due_and_undispatched_is_clear(self):
        result = rules.evaluate_dispatch(_ready_event(now=1005, deadline_sec=10))
        self.assertEqual(result, {"status": "clear", "reasons": []})

    def test_dispatched_past_deadline_is_clear(self):
        result = rules.evaluate_dispatch(_ready_event(now=1020, dispatched=True))
        self.assertEqual(result, {"status": "clear", "reasons": []})

    def test_overdue_undispatched_without_wait_is_suspect(self):
        for wait in ("none", None, ""):
            with self.subTest(wait=wait):
                result = rules.evaluate_dispatch(
                    _ready_event(now=1010, deadline_sec=10, legitimate_wait=wait)
                )
                self.assertEqual(result["status"], "suspect")
                self.assertIn(rules.REASON_OVERDUE_NOT_DISPATCHED, result["reasons"])

    def test_overdue_with_authorization_wait_is_clear(self):
        result = rules.evaluate_dispatch(
            _ready_event(now=2000, deadline_sec=10, legitimate_wait="authorization")
        )
        self.assertEqual(result, {"status": "clear", "reasons": []})

    def test_overdue_with_dependency_wait_is_clear(self):
        result = rules.evaluate_dispatch(
            _ready_event(now=2000, deadline_sec=10, legitimate_wait="dependency")
        )
        self.assertEqual(result, {"status": "clear", "reasons": []})

    def test_exact_deadline_boundary_counts_as_due(self):
        result = rules.evaluate_dispatch(_ready_event(now=1010, deadline_sec=10))
        self.assertEqual(result["status"], "suspect")

    def test_unknown_wait_reason_is_not_clear(self):
        result = rules.evaluate_dispatch(
            _ready_event(now=2000, deadline_sec=10, legitimate_wait="busy")
        )
        self.assertEqual(result["status"], "unknown")
        self.assertIn(rules.REASON_UNKNOWN_WAIT_REASON, result["reasons"])

    def test_unexplained_free_candidate_skip_is_suspect(self):
        result = rules.evaluate_dispatch(
            _ready_event(now=1000, free_skipped_unexplained=True)
        )
        self.assertEqual(result["status"], "suspect")
        self.assertIn(rules.REASON_FREE_CANDIDATE_SKIPPED, result["reasons"])

    def test_explained_free_candidate_skip_is_clear(self):
        result = rules.evaluate_dispatch(
            _ready_event(now=1000, free_skipped_unexplained=False)
        )
        self.assertEqual(result["status"], "clear")

    def test_invalid_timestamp_and_deadline_are_unknown(self):
        cases = (
            _ready_event(ready_since=1005, now=1000),
            _ready_event(deadline_sec=-1),
            _ready_event(now=float("nan")),
            _ready_event(deadline_sec=float("inf")),
        )
        for event in cases:
            with self.subTest(event=event):
                self.assertEqual(rules.evaluate_dispatch(event)["status"], "unknown")


class DispatchSupervisionResultTests(unittest.TestCase):
    def test_valid_result_is_clear(self):
        result = rules.evaluate_dispatch(_result_event())
        self.assertEqual(result, {"status": "clear", "reasons": []})

    def test_model_mismatch_holds(self):
        result = rules.evaluate_dispatch(_result_event(actual_model="model-b"))
        self.assertEqual(result["status"], "hold")
        self.assertIn(rules.REASON_MODEL_MISMATCH, result["reasons"])

    def test_duplicate_dispatch_holds(self):
        for build in (_result_event, _ready_event):
            with self.subTest(kind=build.__name__):
                result = rules.evaluate_dispatch(build(duplicate=True))
                self.assertEqual(result["status"], "hold")
                self.assertIn(rules.REASON_DUPLICATE_DISPATCH, result["reasons"])

    def test_budget_exhausted_holds(self):
        for build in (_result_event, _ready_event):
            with self.subTest(kind=build.__name__):
                result = rules.evaluate_dispatch(build(budget_exhausted=True))
                self.assertEqual(result["status"], "hold")
                self.assertIn(rules.REASON_BUDGET_EXHAUSTED, result["reasons"])

    def test_unproven_stop_unverified_or_failed_execution_holds(self):
        cases = (
            ({"qualified_stop_proven": False}, rules.REASON_STOP_NOT_PROVEN),
            ({"verified": False}, rules.REASON_RESULT_UNVERIFIED),
            ({"execution_ok": False}, rules.REASON_EXECUTION_FAILED),
        )
        for overrides, expected_reason in cases:
            with self.subTest(overrides=overrides):
                result = rules.evaluate_dispatch(_result_event(**overrides))
                self.assertEqual(result["status"], "hold")
                self.assertIn(expected_reason, result["reasons"])

    def test_result_without_dispatch_is_not_clear(self):
        result = rules.evaluate_dispatch(_result_event(dispatched=False))
        self.assertEqual(result["status"], "unknown")
        self.assertIn(rules.REASON_RESULT_WITHOUT_DISPATCH, result["reasons"])
        self.assertNotEqual(result["status"], "clear")


class DispatchSupervisionUnknownAndPriorityTests(unittest.TestCase):
    def test_missing_required_fields_are_unknown_per_kind(self):
        ready_required = (
            "kind", "event_id", "now", "ready_since", "deadline_sec",
            "legitimate_wait", "dispatched", "duplicate", "budget_exhausted",
            "free_skipped_unexplained",
        )
        result_required = (
            "kind", "event_id", "now", "dispatched", "expected_model",
            "actual_model", "qualified_stop_proven", "execution_ok", "verified",
            "duplicate", "budget_exhausted", "free_skipped_unexplained",
        )
        for field in ready_required:
            event = _ready_event()
            event.pop(field)
            with self.subTest(kind="ready", field=field):
                result = rules.evaluate_dispatch(event)
                self.assertEqual(result["status"], "unknown")
                self.assertIn(rules.REASON_MISSING_REQUIRED_FIELD, result["reasons"])
        for field in result_required:
            event = _result_event()
            event.pop(field)
            with self.subTest(kind="result", field=field):
                result = rules.evaluate_dispatch(event)
                self.assertEqual(result["status"], "unknown")
                self.assertIn(rules.REASON_MISSING_REQUIRED_FIELD, result["reasons"])

    def test_critical_fields_require_strict_bool(self):
        bool_fields = (
            "dispatched", "duplicate", "budget_exhausted",
            "free_skipped_unexplained", "qualified_stop_proven",
            "execution_ok", "verified",
        )
        for field in bool_fields:
            for bad_value in (0, 1, "false", "true", None):
                event = _result_event(**{field: bad_value})
                with self.subTest(field=field, value=bad_value):
                    result = rules.evaluate_dispatch(event)
                    self.assertEqual(result["status"], "unknown")
                    self.assertNotEqual(result["status"], "clear")

    def test_unknown_cost_state_never_passes(self):
        result = rules.evaluate_dispatch(_result_event(budget_exhausted=None))
        self.assertEqual(result["status"], "unknown")
        self.assertIn(rules.REASON_BUDGET_STATE_UNKNOWN, result["reasons"])

    def test_unknown_model_identity_is_unknown(self):
        for value in ("unknown", "", "N/A"):
            with self.subTest(value=value):
                result = rules.evaluate_dispatch(_result_event(actual_model=value))
                self.assertEqual(result["status"], "unknown")
                self.assertIn(rules.REASON_UNKNOWN_MODEL, result["reasons"])

    def test_explicit_violation_takes_priority_over_missing_fields(self):
        event = _result_event(duplicate=True, actual_model="model-b")
        for field in ("verified", "execution_ok", "budget_exhausted"):
            event.pop(field)
        result = rules.evaluate_dispatch(event)
        self.assertEqual(result["status"], "hold")
        self.assertIn(rules.REASON_DUPLICATE_DISPATCH, result["reasons"])
        self.assertIn(rules.REASON_MODEL_MISMATCH, result["reasons"])
        self.assertIn(rules.REASON_MISSING_REQUIRED_FIELD, result["reasons"])

    def test_non_mapping_and_invalid_kind_are_unknown(self):
        self.assertEqual(
            rules.evaluate_dispatch(None)["status"], "unknown"
        )
        result = rules.evaluate_dispatch(_ready_event(kind="other"))
        self.assertEqual(result["status"], "unknown")
        self.assertIn(rules.REASON_UNKNOWN_EVENT_KIND, result["reasons"])

    def test_explicit_violation_holds_even_with_invalid_kind(self):
        result = rules.evaluate_dispatch(_ready_event(kind="other", duplicate=True))
        self.assertEqual(result["status"], "hold")
        self.assertIn(rules.REASON_DUPLICATE_DISPATCH, result["reasons"])

    def test_output_is_stable_enum_only_and_does_not_echo_event_text(self):
        event = _result_event(
            actual_model="other-model",
            verified=False,
            prompt_path="C:/private/prompt.txt",
            raw_error="sensitive raw error text",
        )
        snapshot = copy.deepcopy(event)
        first = rules.evaluate_dispatch(event)
        second = rules.evaluate_dispatch(event)
        self.assertEqual(event, snapshot)
        self.assertEqual(first, second)
        allowed = rules.HOLD_REASONS | rules.SUSPECT_REASONS | rules.UNKNOWN_REASONS
        self.assertTrue(set(first["reasons"]) <= allowed)
        serialized = repr(first)
        self.assertNotIn("private", serialized)
        self.assertNotIn("sensitive", serialized)
        self.assertNotIn("prompt.txt", serialized)




class CooldownIdentityTests(unittest.TestCase):
    def test_malformed_cache_entries_never_authorize_reselection(self):
        from synodx.interfaces.cli.dispatch_cmd_escalation_prep import _cooling_status
        seat = dict(pool="pool", model="model")
        for active in (None, {"invalid":{}}, {("pool","model"):{}}, {("pool","model"):{"fingerprint":"bad"}}):
            with self.subTest(active=active):
                self.assertEqual(_cooling_status({"executors":[]}, seat, active), "unknown")
        self.assertEqual(_cooling_status({}, seat, {}), "clear")


if __name__ == "__main__":
    unittest.main()
