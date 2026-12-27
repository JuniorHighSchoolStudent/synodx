"""End-to-end tests for the `plan-review` CLI subcommand."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli import cli

PLAN_SHA = "a" * 64
ALT_PLAN_SHA = "c" * 64
BASE_COMMIT = "b" * 40
ALT_BASE_COMMIT = "d" * 40
GOAL_DIGEST = "goal-digest-1"


class PlanReviewCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "ledger.json"
        self.plan_id = "plan-cli"

    def _run(self, *argv: str):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["plan-review", *argv])
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def _write_spec(self, name: str, payload: dict) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _freeze(self, **overrides: object):
        spec = {
            "plan_id": self.plan_id,
            "plan_sha256": PLAN_SHA,
            "base_commit": BASE_COMMIT,
            "goal_digest": GOAL_DIGEST,
            "acceptance_criteria": ["criterion-1"],
            "required_seats": ["REV-1", "REV-2"],
            "tainted_families": ["family-author"],
            "non_goals": ["non-goal-1"],
            "cross_review_mode": "always",
        }
        spec.update(overrides)
        path = self._write_spec("freeze.json", spec)
        return self._run("freeze", "--ledger", str(self.ledger),
                         "--spec", str(path), "--now-ts", "100")

    def _r1_submission(self, seat: str, family: str) -> dict:
        return {
            "seat": seat,
            "origin_family": family,
            "actor_id": f"actor-{seat.lower()}",
            "capability_tier": "tier_s1",
            "plan_sha256": PLAN_SHA,
            "verdict": "PASS",
            "findings": [],
        }

    def _r2_submission(self, seat: str, family: str, bundle_sha: str) -> dict:
        return {
            "seat": seat,
            "origin_family": family,
            "capability_tier": "tier_s1",
            "plan_sha256": PLAN_SHA,
            "r1_bundle_sha256": bundle_sha,
            "verdict": "PASS",
            "cross_examinations": [],
            "new_findings": [],
        }

    def _submit(self, action: str, payload: dict, now_ts: str):
        spec = self._write_spec(f"{action}-{payload['seat']}.json", payload)
        return self._run(action, "--ledger", str(self.ledger),
                         "--plan-id", self.plan_id, "--spec", str(spec),
                         "--now-ts", now_ts)

    def _status(self, *extra: str):
        return self._run("status", "--ledger", str(self.ledger),
                         "--plan-id", self.plan_id, *extra)

    def test_full_workflow_blind_visibility_receipt_and_gate(self) -> None:
        code, frozen = self._freeze()
        self.assertEqual((code, frozen["state"]), (0, "frozen"))
        code, started = self._run("start-r1", "--ledger", str(self.ledger),
                                  "--plan-id", self.plan_id, "--now-ts", "101")
        self.assertEqual((code, started["state"]), (0, "r1_blind"))
        self.assertEqual(
            self._submit("submit-r1", self._r1_submission("REV-1", "family-a"), "102")[0], 0)
        self.assertEqual(
            self._submit("submit-r1", self._r1_submission("REV-2", "family-b"), "103")[0], 0)

        code, reviewer = self._status("--actor-role", "reviewer",
                                      "--actor-family", "family-a", "--actor-seat", "REV-1")
        self.assertEqual(code, 0)
        self.assertTrue(reviewer["blind_isolated"])
        self.assertEqual([row["seat"] for row in reviewer["r1_submissions"]], ["REV-1"])
        code, viewer = self._status("--actor-role", "viewer")
        self.assertEqual(code, 0)
        self.assertTrue(viewer["blind_isolated"])
        self.assertNotIn("r1_submissions", viewer)
        self.assertEqual((viewer["r1_count"], viewer["required_seat_count"]), (2, 2))

        code, sealed = self._run("seal-r1", "--ledger", str(self.ledger),
                                 "--plan-id", self.plan_id, "--now-ts", "104")
        self.assertEqual((code, sealed["state"], sealed["r2_triggered"]), (0, "r2_cross", True))
        bundle_sha = sealed["r1_bundle_sha256"]
        self.assertEqual(self._submit(
            "submit-r2", self._r2_submission("REV-1", "family-a", bundle_sha), "105")[0], 0)
        self.assertEqual(self._submit(
            "submit-r2", self._r2_submission("REV-2", "family-b", bundle_sha), "106")[0], 0)

        receipt_path = self.root / "plan-approval-receipt.json"
        code, finalized = self._run(
            "finalize", "--ledger", str(self.ledger), "--plan-id", self.plan_id,
            "--receipt-output", str(receipt_path), "--now-ts", "107")
        self.assertEqual((code, finalized["state"]), (0, "approved"))
        self.assertTrue(receipt_path.exists())
        code, passed = self._run(
            "check-gate", "--receipt", str(receipt_path), "--plan-id", self.plan_id,
            "--expected-plan-sha256", PLAN_SHA, "--expected-base-commit", BASE_COMMIT)
        self.assertEqual((code, passed["ok"], passed["plan_id"]), (0, True, self.plan_id))
        code, stale_sha = self._run(
            "check-gate", "--receipt", str(receipt_path), "--plan-id", self.plan_id,
            "--expected-plan-sha256", ALT_PLAN_SHA, "--expected-base-commit", BASE_COMMIT)
        self.assertEqual((code, stale_sha["ok"], stale_sha["code"]),
                         (2, False, "blocked_by_plan_review"))
        code, stale_base = self._run(
            "check-gate", "--receipt", str(receipt_path), "--plan-id", self.plan_id,
            "--expected-plan-sha256", PLAN_SHA, "--expected-base-commit", ALT_BASE_COMMIT)
        self.assertEqual((code, stale_base["ok"], stale_base["code"]),
                         (2, False, "blocked_by_plan_review"))

    def test_invalid_transition_returns_structured_error_exit_1(self) -> None:
        self.assertEqual(self._freeze()[0], 0)
        code, body = self._submit(
            "submit-r1", self._r1_submission("REV-1", "family-a"), "102")
        self.assertEqual(code, 1)
        self.assertEqual(body["schema"], "plan-review-cli-error/1")
        self.assertIs(body["ok"], False)
        self.assertEqual(body["code"], "plan_not_in_r1_blind")
        self.assertTrue(body["error"])

    def test_status_rejects_unknown_role_and_output_file_option(self) -> None:
        self.assertEqual(self._freeze()[0], 0)
        code, body = self._status("--actor-role", "unknown-role")
        self.assertEqual((code, body["schema"], body["code"]),
                         (1, "plan-review-cli-error/1", "invalid_actor_role"))
        output_path = self.root / "status-out.json"
        code, printed = self._status("--actor-role", "viewer", "--output", str(output_path))
        self.assertEqual((code, printed), (0, None))
        payload = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["plan_id"], self.plan_id)
        self.assertEqual(payload["state"], "frozen")


if __name__ == "__main__":
    unittest.main()
