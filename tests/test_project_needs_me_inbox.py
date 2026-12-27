"""“需要我”优先收件箱、实调模型可见与 Turn Island 绑定批准校验。"""
from __future__ import annotations

import unittest

from synodx.project_needs_me_inbox import (
    ALLOWED_APPROVAL_ACTIONS,
    APPROVAL_DECISION_SCHEMA,
    BUCKET_ORDER,
    INBOX_SCHEMA,
    InboxApprovalError,
    build_needs_me_inbox,
    extract_stalled_reason,
    format_observed_model_label,
    validate_approval_decision,
)


def _turn(turn_id: str, status: str, **extra: object) -> dict:
    payload = {
        "turn_id": turn_id,
        "status": status,
        "project_root": "D:/work/demo",
        "updated_at": 100.0,
        "cli_path": "codebuddy",
        "fanout_id": "fan-1",
        "assistant_role": "reviewer",
    }
    payload.update(extra)
    return payload


def _pending(revision: str = "rev-7", **extra: object) -> dict:
    payload = {
        "approval_id": "apr-1",
        "turn_id": "t-1",
        "session_id": "s-1",
        "revision": revision,
        "command_digest": "digest-a",
        "status": "pending",
        "updated_at": 50.0,
    }
    payload.update(extra)
    return payload


def _decision(action: str = "allow_once", **extra: object) -> dict:
    payload = {
        "action": action,
        "turn_id": "t-1",
        "session_id": "s-1",
        "revision": "rev-7",
        "command_digest": "digest-a",
        "actor_id": "owner",
        "via_cross_session_message": False,
    }
    payload.update(extra)
    return payload


class ObservedModelLabelTests(unittest.TestCase):
    def test_observed_model_reported_as_observed(self) -> None:
        self.assertEqual(
            format_observed_model_label({"observed_model_id": " model-x "}),
            "observed_model: model-x",
        )

    def test_observed_model_differs_from_configured(self) -> None:
        label = format_observed_model_label(
            {"observed_model_id": "model-x", "configured_model_id": "model-y"}
        )
        self.assertEqual(label, "observed_model: model-x (configured: model-y)")

    def test_missing_observed_model_marks_unknown_with_configured(self) -> None:
        label = format_observed_model_label({"selected_model": "model-y"})
        self.assertEqual(label, "observed_model: unknown (configured: model-y)")

    def test_unknown_sentinel_never_faked_from_frozen_model(self) -> None:
        self.assertEqual(
            format_observed_model_label({"observed_model_id": "UNKNOWN"}),
            "observed_model: unknown (configured: unknown)",
        )
        self.assertEqual(
            format_observed_model_label({"frozen_model_id": "model-z"}),
            "observed_model: unknown (configured: model-z)",
        )


class StalledReasonTests(unittest.TestCase):
    def test_stall_reason_passthrough_wins(self) -> None:
        record = {"stall_reason": " stdout_silent ", "error_code": "executor_timeout"}
        self.assertEqual(extract_stalled_reason(record), "stdout_silent")

    def test_known_error_codes_map(self) -> None:
        self.assertEqual(
            extract_stalled_reason({"error_code": "executor_idle_timeout"}), "stdout_silent"
        )
        self.assertEqual(
            extract_stalled_reason({"error_code": "executor_timeout"}), "wall_timeout_exceeded"
        )

    def test_unknown_codes_not_fabricated(self) -> None:
        self.assertIsNone(extract_stalled_reason({"error_code": "executor_crashed"}))
        self.assertIsNone(extract_stalled_reason({}))


class InboxTests(unittest.TestCase):
    def test_bucket_priority_is_strict(self) -> None:
        turns = [
            _turn("turn-done", "completed", updated_at=900.0),
            _turn("turn-queued", "queued", updated_at=500.0),
            _turn("turn-running", "running", updated_at=400.0),
            _turn("turn-failed", "failed"),
            _turn("turn-paused", "queued", paused_deferred=True, pause_reason="prior_turn_failed"),
            _turn("turn-stalled", "running", error_code="executor_idle_timeout"),
            _turn("turn-weird", "mystery"),
        ]
        inbox = build_needs_me_inbox(
            turns,
            help_requests=[{"help_id": "help-1", "status": "open", "updated_at": 60.0}],
            approvals=[_pending()],
            now_ts=1234.5,
        )
        self.assertEqual(inbox["schema"], INBOX_SCHEMA)
        self.assertEqual(inbox["generated_at"], 1234.5)
        self.assertEqual(
            inbox["counts"], {"needs_me": 6, "running": 1, "queued": 1, "done": 1, "total": 9}
        )
        self.assertEqual(
            [item["bucket"] for item in inbox["items"]],
            ["needs_me"] * 6 + ["running", "queued", "done"],
        )
        self.assertEqual(
            [item["id"] for item in inbox["items"]][:6],
            ["turn-failed", "turn-paused", "turn-stalled", "turn-weird", "help-1", "apr-1"],
        )
        ranks = [BUCKET_ORDER.index(item["bucket"]) for item in inbox["items"]]
        self.assertEqual(ranks, sorted(ranks))

    def test_cards_expose_binding_and_g4_fields(self) -> None:
        inbox = build_needs_me_inbox(
            [_turn("turn-1", "queued", observed_model_id="model-x", configured_model_id="model-y")],
            approvals=[_pending()],
            now_ts=1.0,
        )
        approval, turn = inbox["items"]
        self.assertEqual(approval["item_kind"], "approval")
        self.assertEqual(approval["bucket_rank"], 0)
        self.assertEqual(
            approval["approval_binding"],
            {"turn_id": "t-1", "session_id": "s-1", "revision": "rev-7", "command_digest": "digest-a"},
        )
        self.assertEqual(turn["item_kind"], "turn")
        self.assertEqual(turn["bucket_rank"], 2)
        self.assertEqual(turn["project_root"], "D:/work/demo")
        self.assertEqual(turn["observed_model_label"], "observed_model: model-x (configured: model-y)")
        self.assertEqual(turn["cli_path"], "codebuddy")
        self.assertEqual(turn["fanout_id"], "fan-1")
        self.assertEqual(turn["assistant_role"], "reviewer")
        self.assertIsNone(turn["approval_binding"])

    def test_paused_and_stalled_fields_surface_on_card(self) -> None:
        inbox = build_needs_me_inbox(
            [_turn("turn-paused", "queued", paused_deferred=True, pause_reason="prior_turn_failed")],
            now_ts=1.0,
        )
        card = inbox["items"][0]
        self.assertEqual(card["bucket"], "needs_me")
        self.assertEqual(card["pause_reason"], "prior_turn_failed")
        self.assertIsNone(card["stalled_reason"])

    def test_closed_help_and_decided_approvals_excluded(self) -> None:
        inbox = build_needs_me_inbox(
            [],
            help_requests=[{"help_id": "help-done", "status": "closed"}],
            approvals=[_pending(status="approved")],
            now_ts=1.0,
        )
        self.assertEqual(inbox["items"], [])
        self.assertEqual(inbox["counts"]["total"], 0)

    def test_terminal_status_wins_over_residual_stall_reason(self) -> None:
        inbox = build_needs_me_inbox(
            [
                _turn("turn-done", "completed", stall_reason="stdout_silent"),
                _turn("turn-cancel", "cancelled", paused_deferred=True, pause_reason="prior"),
            ],
            now_ts=1.0,
        )
        self.assertEqual([item["bucket"] for item in inbox["items"]], ["done", "done"])

    def test_unreported_model_turn_shows_unknown_label(self) -> None:
        inbox = build_needs_me_inbox(
            [_turn("turn-1", "running", selected_model="model-y")], now_ts=1.0
        )
        self.assertEqual(
            inbox["items"][0]["observed_model_label"],
            "observed_model: unknown (configured: model-y)",
        )


class ApprovalBindingTests(unittest.TestCase):
    def _assert_code(self, pending: dict, decision: dict, code: str) -> None:
        with self.assertRaises(InboxApprovalError) as ctx:
            validate_approval_decision(pending, decision)
        self.assertEqual(ctx.exception.code, code)

    def test_allow_once_returns_normalized_decision(self) -> None:
        result = validate_approval_decision(_pending(), _decision())
        self.assertEqual(
            result,
            {
                "schema": APPROVAL_DECISION_SCHEMA,
                "approved": True,
                "action": "allow_once",
                "turn_id": "t-1",
                "session_id": "s-1",
                "revision": "rev-7",
                "command_digest": "digest-a",
                "actor_id": "owner",
            },
        )
        self.assertIn(result["action"], ALLOWED_APPROVAL_ACTIONS)

    def test_deny_is_not_approved(self) -> None:
        self.assertFalse(validate_approval_decision(_pending(), _decision("deny"))["approved"])

    def test_cross_session_approval_forbidden(self) -> None:
        self._assert_code(
            _pending(),
            _decision(via_cross_session_message=True),
            "cross_session_approval_forbidden",
        )
        self._assert_code(
            _pending(),
            _decision(via_cross_session_message=None),
            "cross_session_approval_forbidden",
        )

    def test_missing_cross_session_flag_rejected(self) -> None:
        decision = _decision()
        del decision["via_cross_session_message"]
        self._assert_code(_pending(), decision, "cross_session_approval_forbidden")

    def test_invalid_action_rejected(self) -> None:
        self._assert_code(_pending(), _decision("auto_approve"), "invalid_approval_action")

    def test_missing_binding_rejected(self) -> None:
        incomplete = _decision()
        del incomplete["command_digest"]
        self._assert_code(_pending(), incomplete, "missing_binding")
        self._assert_code(_pending(session_id=""), _decision(), "missing_binding")

    def test_turn_and_session_mismatch_rejected(self) -> None:
        self._assert_code(_pending(), _decision(turn_id="t-2"), "binding_mismatch")
        self._assert_code(_pending(), _decision(session_id="s-2"), "binding_mismatch")

    def test_stale_revision_rejected(self) -> None:
        self._assert_code(_pending(), _decision(revision="rev-6"), "stale_revision")

    def test_digest_mismatch_rejected(self) -> None:
        self._assert_code(_pending(), _decision(command_digest="digest-b"), "digest_mismatch")


if __name__ == "__main__":
    unittest.main()
