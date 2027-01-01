"""Quota evidence and safe reassignment at the native, matrix and audit boundaries."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from synodx.interfaces.cli import dispatch_command as dc, dispatch_cmd_entrypoint as entry
from synodx.orchestration.mobile import mobile_task_executor as mobile
from synodx.runtime.adapters.codebuddy_adapter import acp_failure
from synodx.runtime.paths import win_long_path
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.evidence_invalidation import detect_quota_or_billing_fault
from synodx.runtime.evidence.provider_errors import attach_failure, terminal_error
from synodx.storage.ledgers.store_project_capability_matrix import load_project_known_quota, mark_project_model_quota
from tests import test_audit_capability_routing_and_packaged_context as fixtures


def native_failure():
    return {"status": 429, "code": 14018, "message": "429 额度已用尽，请访问 https://example.invalid/private",
            "isRetryable": False, "isNetworkError": False, "isStreamTimeout": False}


def failed_turn():
    record = terminal_error({"providerData": {"error": native_failure()}}, origin="acp.result")
    return attach_failure(dict(ok=False, exit_code=1, error_code="stop_refusal", stop_reason="refusal",
                               qualified_stop_proven=True, duration_ms=12, reply_text="", stdout="", stderr=""), record)


class NativeErrorTests(unittest.TestCase):
    def test_terminal_bound_to_session_workspace_user_and_creation(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, "home", return_value=Path(td)):
            root = Path(td).resolve()
            sid = "00000000-0000-0000-0000-000000000001"
            slug = re.sub(r"[:/\\]+", "-", os.path.normcase(str(root)))
            path = root / ".codebuddy" / "projects" / slug / (sid + ".jsonl")
            path = Path(win_long_path(path))
            path.parent.mkdir(parents=True)
            common = dict(type="message", sessionId=sid, cwd=str(root))
            user = dict(common, role="user", content=[{"type": "input_text", "text": "request"}], timestamp=10)
            final = dict(common, role="assistant", status="incomplete", timestamp=11,
                         providerData={"error": native_failure()})
            def capture(prompt="request", started=10):
                return acp_failure(["codebuddy.cmd"], root, sid, prompt, started)
            path.write_text(json.dumps(user) + "\n" + json.dumps(final), encoding="utf8")
            err = capture()
            self.assertEqual((err["code"], err["status"], err["isRetryable"]), (14018, 429, False))
            self.assertEqual(err["session_sha256"], hashlib.sha256(sid.encode()).hexdigest())
            self.assertNotIn("private", str(err))
            self.assertIsNone(capture(prompt="unrelated"))
            self.assertIsNone(capture(started=12))
            self.assertIsNone(acp_failure(["other"], root, sid, "request", 10))
            self.assertIsNone(acp_failure(["codebuddy"], root, "../other", "request", 10))
            for change in (dict(role="user"), dict(sessionId="other"), dict(cwd="elsewhere"), dict(status="ok")):
                path.write_text(json.dumps(user) + "\n" + json.dumps(dict(final, **change)), encoding="utf8")
                self.assertIsNone(capture())
            path.unlink()

    def test_no_billing_inference_from_refusal_429_or_successful_text(self):
        for item in ({"error_code": "stop_refusal"}, {"fault_kind": "429", "retryable": True},
                     {"ok": True, "reply_text": "额度已用尽"}, {"error_code": "executor_timeout"},
                     {"cancelled": True, "fault_kind": "quota_exceeded"}):
            self.assertIsNone(detect_quota_or_billing_fault(item))
        for value in ({"status": 429, "message": "Too many requests"},
                      {"status": 429, "isRetryable": True, "message": "quota exceeded"},
                      {"message": "src/test.py:42: HTTP 402 payment required"}):
            outcome = attach_failure({"ok": False, "error_code": "stop_refusal"},
                                     terminal_error({"error": value}, origin="acp.result"))
            self.assertIsNone(detect_quota_or_billing_fault(outcome))

    def test_cross_provider_structured_quota(self):
        for mode in ("stream_json", "json_response", "jsonl_last_text", "stdout"):
            for error in (native_failure(), {"status": 402, "code": "insufficient_credits"}):
                with self.subTest(mode=mode, error=error["code"]):
                    data = json.dumps({"type": "result", "is_error": True, "error": error})
                    out = mobile._outcome("exited", 1, data, "", 1, False, True, None, "wall_only",
                                          False, 0, {"output_mode": mode}, None)
                    self.assertIsNotNone(detect_quota_or_billing_fault(out))
                    self.assertEqual(out["upstream_error"]["code"], error["code"])

    def test_structured_rpc_error_keeps_upstream_code_and_redacts_diagnostic(self):
        from synodx.runtime.evidence.provider_errors import envelope_error, error_record
        detail = dict(native_failure(), message="额度已用尽 Authorization: Bearer private-value")
        evidence = error_record({"code": -32000, "data": {"error": detail}}, origin="acp.transport")
        reduced = envelope_error({"upstream_error": evidence})
        self.assertEqual((reduced["rpc_code"], reduced["status"], reduced["code"]), (-32000, 429, 14018))
        self.assertNotIn("private-value", json.dumps(reduced))
        self.assertEqual(attach_failure({"ok": False}, reduced)["fault_kind"], "quota_exceeded")

    def test_pool_scope_and_recovery_watermark(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for pool, model in (("any", "one"), ("any", "two"), ("other", "one")):
                mark_project_model_quota(root, pool, model, quota_exhausted=False, now_ts=5, source="live_probe")
            policy = with_dispatch_evidence_defaults(resolve_evidence_policy({}))[0]
            out = failed_turn()
            out["upstream_error"]["scope"] = "account"
            mobile._invalidate_evidence(policy, dict(pool="any", resolved_model="one"), out, root, 8)
            known = load_project_known_quota(root)
            self.assertEqual({k for k, v in known.items() if v["quota_exhausted"]}, {("any","one"), ("any","two")})
            for stamp in (7, 8, 9):
                row = mark_project_model_quota(root, "any", "one", quota_exhausted=False,
                                               now_ts=stamp, source="live_probe")
                self.assertEqual(row["quota_exhausted"], stamp <= 8)
            self.assertTrue(load_project_known_quota(root)["any","two"]["quota_exhausted"])


class FailoverTests(unittest.TestCase):
    def exercise(self, outcome, auto=True):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, task = fixtures.SingleSeatSelectionAndFailoverTests()._base_env(root)
            parser = argparse.ArgumentParser()
            dc.register_dispatch_subcommand(parser.add_subparsers(dest="command", required=True))
            args = parser.parse_args(("dispatch", "--project-root", str(root), "--task-file", str(task),
                "--quota-evidence", str(root / "quota.json"), "--audit-exec-seat", "REVIEW-1",
                "--audit-seat-pool", "pool-a", "--audit-seat-model", "m-a", "--author-family", "fam-author",
                "--raw-output", str(root / "raw.txt"), "--wp-audit-receipt", str(root / "wp.json"),
                "--wp-id", "sample", "--slice-id", "s1", "--code-anchor", "a"*40,
                "--receipt", str(root / "dispatch.json"), "--now-ts", "12345"))
            args._auto_preallocated_pool = auto
            args.logical_audit_id, args.wave_id = "original-seat", "original-wave"
            selected = []
            def invoke(profile, prompt, workspace, **kwargs):
                selected.append(profile["pool"])
                if len(selected) == 1:
                    mobile._invalidate_evidence(kwargs["evidence_policy"], profile, outcome, root, 12345)
                    return outcome
                return dict(ok=True, exit_code=0, qualified_stop_proven=True, reply_text="VERDICT: PASS\n",
                            duration_ms=10, stdout="VERDICT: PASS\n", stderr="")
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}), \
                    mock.patch.object(dc, "run_declarative_executor", side_effect=invoke):
                receipt, code = entry._dispatch_audit(args)
            return selected, receipt, code

    def test_scheduler_reservation_switches_without_changing_seat(self):
        calls, receipt, code = self.exercise(failed_turn())
        self.assertEqual(calls, ["pool-a", "pool-b"], receipt)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["logical_audit_id"], "original-seat")
        self.assertEqual(receipt["wave_id"], "original-wave")
        self.assertEqual(receipt["attempt_index"], 2)
        failure, = receipt["failover_attempts"]
        self.assertEqual(failure["upstream_error"]["code"], 14018)
        self.assertEqual(failure["quota_isolation"]["state"], "blocked")
        self.assertEqual(failure["error_code"], "stop_refusal")

    def test_explicit_binding_and_unknown_stop_hold(self):
        for auto, stopped in ((False, True), (True, False)):
            calls, receipt, code = self.exercise(dict(failed_turn(), qualified_stop_proven=stopped), auto)
            self.assertEqual(calls, ["pool-a"])
            self.assertNotEqual(code, 0)
            self.assertEqual(receipt["execution"]["upstream_error"]["status"], 429)

    def test_retry_respects_frozen_public_prior_when_no_direct_price_exists(self):
        from types import SimpleNamespace
        from synodx.interfaces.cli.dispatch_cmd_audit_staging import quota_replacement
        prior = {"pool-a:m-a": {"credit_multiplier": 1}, "pool-b:m-b": {"credit_multiplier": 1},
                 "pool-c:m-c": {"credit_multiplier": 2}}
        args = SimpleNamespace(_audit_public_prior=prior, audit_seat_model="m-a")
        first = {"pool": "pool-a", "model": "m-a"}
        retry = quota_replacement(args, first, failed_turn(), {"status": "dispatched"}, {}, args)
        self.assertEqual(retry.max_credit_multiplier, 1)
        entry._retry_context(retry, {"pool": "pool-b", "model": "m-b"}, "fam-b", None, None, {"effective": {}})
        with self.assertRaisesRegex(ValueError, "credit_exceeded"):
            entry._retry_context(retry, {"pool": "pool-c", "model": "m-c"}, "fam-c", None, None, {"effective": {}})

    def test_parallel_replacements_reserve_different_families(self):
        from concurrent.futures import ThreadPoolExecutor
        from synodx.interfaces.cli.dispatch_cmd_audit_staging import reserve_retry_family
        guard = threading.Lock(), set()
        rendezvous = threading.Barrier(2, timeout=10)
        authors = {"formal_exclude_families": {"author"}}

        def resolve(context):
            excluded = context["formal_exclude_families"]
            self.assertIn("author", excluded)
            if "first" not in excluded:
                rendezvous.wait()
                return {}, None, "first"
            return {}, None, "second"

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(reserve_retry_family, guard, authors, resolve, None) for _ in range(2)]
            self.assertEqual({future.result()[2] for future in jobs}, {"first", "second"})

    def test_retry_cost_limit_respects_user_ceiling(self):
        from synodx.orchestration.dispatch.dispatch_plan_draft import quota_retry_limit
        self.assertEqual(quota_retry_limit(None, None), 0)
        self.assertEqual(quota_retry_limit(None, 0.25), 0.25)
        self.assertEqual(quota_retry_limit(0, 1), 0)
        self.assertEqual(quota_retry_limit(1, 0.25), 0.25)

    def test_cached_wave_respects_quota_even_without_cooldown(self):
        from synodx.interfaces.cli.dispatch_cmd_escalation_prep import _cooling_status
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mark_project_model_quota(root, "pool", "one", quota_exhausted=True, now_ts=5)
            state = {"root": root}
            self.assertEqual(_cooling_status(state, {"pool": "pool", "model": "one"}, {}), "cooled")
            self.assertEqual(_cooling_status(state, {"pool": "pool", "model": "other"}, {}), "clear")

    def test_failed_pool_missing_replacement_retains_original_receipt(self):
        from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as bridge
        with mock.patch.object(bridge, "select_seats", return_value={"ok": False}):
            calls, receipt, code = self.exercise(failed_turn())
        self.assertEqual(calls, ["pool-a"])
        self.assertNotEqual(code, 0)
        self.assertIn("replacement_hold", receipt)
        self.assertEqual(receipt["execution"]["quota_isolation"]["state"], "blocked")

    def test_readonly_plan_automatically_reselects_and_never_votes(self):
        from synodx.orchestration.dispatch import dispatch_plan_draft as drafts
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, task = fixtures.SingleSeatSelectionAndFailoverTests()._base_env(root)
            calls = []

            def invoke(profile, prompt, workspace, **kwargs):
                calls.append(profile["pool"])
                if len(calls) == 1:
                    out = failed_turn()
                    mobile._invalidate_evidence(kwargs["evidence_policy"], profile, out, root, 12345)
                    return out
                return dict(ok=True, exit_code=0, qualified_stop_proven=True,
                            duration_ms=9, reply_text="new draft", stdout="new draft", stderr="")

            with mock.patch.object(drafts, "run_declarative_executor", side_effect=invoke):
                code, stdout, stderr = fixtures._run_dispatch(("--project-root", str(root),
                    "--plan-draft", "--task-file", str(task), "--quota-evidence", str(root / "quota.json"),
                    "--author-family", "fam-author", "--now-ts", "12345", "--output", str(root / "draft.md"),
                    "--receipt", str(root / "receipt.json")), home)
            self.assertEqual(code, 0, stdout + stderr)
            self.assertEqual(set(calls), {"pool-a", "pool-b"})
            receipt = json.loads((root / "receipt.json").read_bytes())
            self.assertEqual(receipt["votes"], [])
            self.assertIsNone(receipt["approval"])
            self.assertEqual(receipt["failover_attempts"][0]["output"]["upstream_error"]["status"], 429)

    def test_no_failover_on_vote_or_mutation(self):
        for extras in ({"mutating_tool_calls": 1}, {"reply_text": "VERDICT: CHANGES_REQUESTED\n"}):
            calls, _, code = self.exercise(dict(failed_turn(), **extras))
            self.assertEqual(calls, ["pool-a"])
            self.assertNotEqual(code, 0)
