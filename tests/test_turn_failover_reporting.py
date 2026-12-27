"""Traceable executor failover reports for mobile turns (WP-A r2b)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js
from synodx.mobile_task_bridge import MobileTaskBridge, _bridge_error
from synodx.mobile_task_turn_isolation import get_active_isolation
from synodx.mobile_task_turn_store import (
    create_task_turn, get_task_turn, recover_interrupted_turns, resolve_turn_store_dir,
    update_task_turn)
from synodx.owner_intent_gateway import (
    append_communication_record, get_action_inbox, submit_owner_help_request)


def _ok(reply: str = "done") -> dict:
    return {"ok": True, "cancelled": False, "reply_text": reply, "exit_code": 0, "error_code": None,
            "stderr_excerpt": "", "duration_ms": 1, "process_spawned": True, "qualified_stop_proven": True}


def _fail(code: str = "executor_idle_timeout", stderr: str = "") -> dict:
    return {"ok": False, "cancelled": False, "reply_text": "", "exit_code": -1, "error_code": code,
            "stderr_excerpt": stderr, "duration_ms": 1, "process_spawned": True,
            "qualified_stop_proven": True}


def _wait(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


class _ScriptedExecutor:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def __call__(self, spec, prompt, root, cancel_event=None):
        self.calls.append(dict(spec))
        outcome = self.outcomes.pop(0) if self.outcomes else _ok()
        return dict(outcome(self, spec, cancel_event) if callable(outcome) else outcome)


class FailoverReportingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="failover-report-")
        self.root, self.state, self.exec_path = Path(self._tmp.name), Path(self._tmp.name) / "state", Path(self._tmp.name) / "executors.json"
        cfg = self.root / "coordination" / "project-config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"schema": "project-coop-config/1", "enforce_pool_gates": False,
                                   "default_pool_enabled": True, "pool_usage_weights": {}}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _executors(self, pools=("pool-a", "pool-b", "pool-c")) -> None:
        rows = [{"pool": pool, "model_id": "model-" + pool, "modes": ["ask", "work"],
                 "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True} for pool in pools]
        self.exec_path.write_text(json.dumps(rows), encoding="utf-8")

    def _turn(self, turn_id: str) -> dict:
        return get_task_turn(self.root, turn_id, state_dir=self.state) or {}

    def _run(self, outcomes, *, mode="ask", pools=("pool-a", "pool-b", "pool-c"), limit=3,
             preferred_pool=None, exec_tier=None, on_event=None):
        self._executors(pools)
        fake, events, holder = _ScriptedExecutor(outcomes), [], {}
        turn = create_task_turn(self.root, prompt="failover-task", mode=mode,
                                preferred_pool=preferred_pool, exec_tier=exec_tier,
                                state_dir=self.state)
        holder["turn_id"] = turn["turn_id"]

        def sink(kind, payload):
            snapshot = get_task_turn(self.root, payload.get("turn_id", ""), state_dir=self.state)
            events.append((kind, dict(payload), snapshot))
            if on_event is not None:
                on_event(kind, payload, holder.get("bridge"))

        bridge = MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                  executor_fn=fake, event_sink=sink, poll_interval_sec=0.03,
                                  max_failover_attempts=limit)
        holder["bridge"] = bridge
        bridge.start()
        try:
            done = lambda: self._turn(turn["turn_id"]).get("status") in {"completed", "failed", "cancelled"}
            self.assertTrue(_wait(done), self._turn(turn["turn_id"]))
            saved = self._turn(turn["turn_id"])
        finally:
            bridge.stop(timeout_sec=5)
        return saved, events, fake

    def test_turn_exec_tier_routes_lowest_credit_across_failover(self):
        cfg = self.root / "coordination" / "project-config.json"
        cfg.write_text(json.dumps({
            "schema": "project-coop-config/1", "enforce_pool_gates": False,
            "default_pool_enabled": True, "pool_usage_weights": {},
            "model_tier_overrides": {"model-pool-a": "tier_e2",
                                     "model-pool-b": "tier_e2",
                                     "model-pool-c": "tier_e3"},
            "model_credit_multipliers": {"model-pool-a": 0.5,
                                          "model-pool-b": 0.2,
                                          "model-pool-c": 0.01}}), encoding="utf-8")
        saved, _events, fake = self._run([_fail(), _ok("tier reply")], exec_tier="tier_e2")
        self.assertEqual([call["resolved_model"] for call in fake.calls],
                         ["model-pool-b", "model-pool-a"])
        self.assertEqual(saved["exec_tier"], "tier_e2")
        self.assertEqual(saved["selected_model"], "model-pool-a")
        self.assertEqual(saved["reply_text"], "tier reply")

    def test_event_publishes_after_store_has_running_target_and_trail(self):
        saved, events, fake = self._run([_fail(), _ok("recovered")])
        kinds = [kind for kind, _payload, _snap in events]
        self.assertEqual(kinds, ["turn_started", "turn_failover", "turn_completed"])
        kind, payload, snapshot = events[1]
        self.assertEqual((kind, payload["from_pool"], payload["to_pool"]), ("turn_failover", "pool-a", "pool-b"))
        self.assertEqual((payload["from_model"], payload["to_model"]), ("model-pool-a", "model-pool-b"))
        self.assertEqual((payload["switch_seq"], payload["reason"]), (1, "executor_idle_timeout"))
        self.assertIsInstance(payload["at"], float)
        self.assertEqual((snapshot["status"], snapshot["selected_pool"]), ("running", "pool-b"))
        self.assertEqual(snapshot["failover_switches"][0]["to_pool"], "pool-b")
        self.assertEqual([(item["switch_seq"], item["from_pool"], item["to_pool"]) for item in saved["failover_switches"]],
                         [(1, "pool-a", "pool-b")])
        self.assertEqual([(item["pool"], item["error_code"]) for item in saved["attempted_pools"]],
                         [("pool-a", "executor_idle_timeout")])
        self.assertEqual(saved["stderr_excerpt"], "")
        self.assertEqual(len(fake.calls), 2)
        inbox = get_action_inbox(self.root, include_diff=False, state_dir=self.state)
        records = [item for item in inbox["communications"] if item.get("kind") == "turn_failover"]
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["turn_id"], records[0]["switch_seq"], records[0]["to_pool"]),
                         (saved["turn_id"], 1, "pool-b"))
        self.assertFalse(records[0]["requires_owner_action"])

    def test_no_backup_pool_emits_exhausted_and_requires_owner_action(self):
        saved, events, fake = self._run([_fail("executor_idle_timeout", "stderr-kept")], pools=("pool-a",))
        kinds = [kind for kind, _payload, _snap in events]
        self.assertNotIn("turn_failover", kinds)
        self.assertIn("turn_failover_exhausted", kinds)
        exhausted = next(item for kind, item, _snap in events if kind == "turn_failover_exhausted")
        self.assertEqual((exhausted["reason"], exhausted["switch_seq"]), ("no_eligible_executor", 1))
        self.assertEqual(saved["status"], "failed")
        self.assertTrue(saved["failover_exhausted"])
        self.assertEqual(saved["stderr_excerpt"], "stderr-kept")
        self.assertEqual([item["pool"] for item in saved["attempted_pools"]], ["pool-a"])
        inbox = get_action_inbox(self.root, include_diff=False, state_dir=self.state)
        failover = [item for item in inbox["communications"] if item.get("kind") == "turn_failover_exhausted"]
        self.assertEqual(len(failover), 1)
        self.assertTrue(failover[0]["requires_owner_action"])
        open_helps = [item for item in inbox["help_requests"] if item["status"] == "open"]
        self.assertEqual(len(open_helps), 1)
        self.assertEqual(open_helps[0]["work_ref"], saved["turn_id"])
        self.assertEqual(len(fake.calls), 1)

    def test_multi_hop_exhaustion_keeps_every_switch(self):
        saved, events, fake = self._run([_fail("executor_timeout"), _fail("executor_idle_timeout"),
                                         _fail("executor_timeout")], limit=3)
        switches = saved["failover_switches"]
        self.assertEqual([(item["switch_seq"], item["from_pool"], item["to_pool"]) for item in switches],
                         [(1, "pool-a", "pool-b"), (2, "pool-b", "pool-c")])
        self.assertTrue(saved["failover_exhausted"])
        self.assertEqual((saved["status"], saved["selected_pool"]), ("failed", "pool-c"))
        exhausted = next(item for kind, item, _snap in events if kind == "turn_failover_exhausted")
        self.assertEqual(exhausted["reason"], "attempt_limit_reached")
        self.assertEqual(len(fake.calls), 3)

    def test_cancel_between_attempts_never_starts_backup_executor(self):
        self._executors(("pool-a", "pool-b"))
        holder, calls = {}, []

        def scripted(spec, prompt, root, cancel_event=None):
            calls.append(spec["pool"])
            holder["bridge"].cancel_turn(holder["turn_id"])
            return _fail()

        turn = create_task_turn(self.root, prompt="cancel-between", state_dir=self.state)
        holder.update(turn_id=turn["turn_id"])
        bridge = MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                  executor_fn=scripted, poll_interval_sec=0.03, max_failover_attempts=3)
        holder["bridge"] = bridge
        bridge.start()
        try:
            done = lambda: self._turn(turn["turn_id"]).get("status") in {"completed", "failed", "cancelled"}
            self.assertTrue(_wait(done), self._turn(turn["turn_id"]))
            saved = self._turn(turn["turn_id"])
        finally:
            bridge.stop(timeout_sec=5)
        self.assertEqual(saved["status"], "cancelled")
        self.assertTrue(saved["cancel_requested"])
        self.assertEqual(saved.get("failover_switches"), [])
        self.assertEqual(calls, ["pool-a"])

    def test_cancel_after_switch_cancels_before_backup_runs(self):
        def cancel_after_switch(kind, payload, bridge):
            if kind == "turn_failover":
                bridge.cancel_turn(payload["turn_id"])

        saved, events, fake = self._run([_fail(), _ok()], on_event=cancel_after_switch)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(len(saved["failover_switches"]), 1)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual([kind for kind, _payload, _snap in events][-2:], ["turn_failover", "turn_cancelled"])

    def test_switch_record_write_failure_blocks_backup_executor(self):
        self._executors(("pool-a", "pool-b"))
        fake, events = _ScriptedExecutor([_fail(), _ok("must-not-run")]), []
        turn = create_task_turn(self.root, prompt="record-failure", state_dir=self.state)
        bridge = MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                  executor_fn=fake, event_sink=lambda kind, payload: events.append(kind),
                                  poll_interval_sec=0.03, max_failover_attempts=3)
        with mock.patch("synodx.mobile_task_bridge.append_communication_record",
                        side_effect=OSError("disk-full")):
            bridge.start()
            try:
                done = lambda: self._turn(turn["turn_id"]).get("status") in {"completed", "failed", "cancelled"}
                self.assertTrue(_wait(done), self._turn(turn["turn_id"]))
                saved = self._turn(turn["turn_id"])
            finally:
                bridge.stop(timeout_sec=5)
        self.assertNotIn("turn_failover", events)
        self.assertIn("turn_failover_blocked", events)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual((saved["status"], saved["selected_pool"]), ("failed", "pool-a"))
        self.assertEqual(saved.get("failover_switches"), [])
        self.assertEqual([item["pool"] for item in saved["attempted_pools"]], ["pool-a"])
        self.assertTrue(saved["failure_reason"].startswith("failover_record_unavailable"))
        self.assertEqual(saved["reply_text"], "")
        self.assertEqual(get_action_inbox(self.root, include_diff=False, state_dir=self.state)["communications"], [])

    def test_cancel_requested_after_success_keeps_completed_status(self):
        self._executors(("pool-a",))
        events, holder = [], {}

        def scripted(spec, prompt, root, cancel_event=None):
            holder["bridge"].cancel_turn(holder["turn_id"])
            return _ok("answered")

        turn = create_task_turn(self.root, prompt="late-cancel", state_dir=self.state)
        holder["turn_id"] = turn["turn_id"]
        bridge = MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                  executor_fn=scripted, event_sink=lambda kind, payload: events.append(kind),
                                  poll_interval_sec=0.03)
        holder["bridge"] = bridge
        bridge.start()
        try:
            done = lambda: self._turn(turn["turn_id"]).get("status") in {"completed", "failed", "cancelled"}
            self.assertTrue(_wait(done), self._turn(turn["turn_id"]))
            saved = self._turn(turn["turn_id"])
        finally:
            bridge.stop(timeout_sec=5)
        self.assertEqual((saved["status"], saved["reply_text"]), ("completed", "answered"))
        self.assertTrue(saved["cancel_requested"])
        self.assertIn("turn_completed", events)
        self.assertNotIn("turn_cancelled", events)

    def test_work_mode_non_retryable_error_reports_partial_write_risk(self):
        saved, events, fake = self._run([_fail("exit_2"), _ok()], mode="work")
        self.assertEqual((saved["status"], saved["error_code"]), ("failed", "exit_2"))
        self.assertEqual(saved["failure_reason"], "work 模式可能已产生部分写入")
        self.assertEqual(saved.get("failover_switches"), [])
        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn("turn_failover", [kind for kind, _payload, _snap in events])

    def test_work_mode_retryable_error_still_fails_over(self):
        saved, _events, fake = self._run([_fail("executor_idle_timeout"), _ok()], mode="work")
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(len(saved["failover_switches"]), 1)
        self.assertEqual(len(fake.calls), 2)

    def test_unproven_stop_isolates_and_forbids_failover(self):
        unproven = {**_fail("executor_timeout"), "qualified_stop_proven": False}
        saved, events, fake = self._run([unproven, _ok("must-not-run")])
        self.assertEqual((saved["status"], saved["error_code"]), ("failed", "stop_unproven_isolated"))
        self.assertFalse(saved["qualified_stop_proven"])
        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn("turn_failover", [kind for kind, _payload, _snap in events])
        isolation = get_active_isolation(resolve_turn_store_dir(self.root, self.state))
        self.assertIsNotNone(isolation)
        self.assertEqual((isolation["turn_id"], isolation["reason"]),
                         (saved["turn_id"], "stop_unproven_isolated"))

    def test_restart_recovery_preserves_switch_records_and_old_records(self):
        turn = create_task_turn(self.root, prompt="restart-me", state_dir=self.state)
        switches = [{"turn_id": turn["turn_id"], "switch_seq": 1, "from_pool": "pool-a", "from_model": "m-a",
                     "to_pool": "pool-b", "to_model": "m-b", "reason": "executor_timeout", "at": 1.0}]
        update_task_turn(self.root, turn["turn_id"], {"status": "running", "failover_switches": switches},
                         state_dir=self.state)
        saved = recover_interrupted_turns(self.root, now_ts=2.0, state_dir=self.state)[0]
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["failover_switches"], switches)
        old_id = "trn-oldrecord"
        old = {"schema": "mobile-task-turn/1", "turn_id": old_id, "status": "running", "mode": "ask",
               "prompt": "legacy", "created_at": 0.0, "cancel_requested": False}
        (self.state / "turns").mkdir(parents=True, exist_ok=True)
        (self.state / "turns" / f"{old_id}.json").write_text(json.dumps(old), encoding="utf-8")
        recovered = recover_interrupted_turns(self.root, now_ts=3.0, state_dir=self.state)
        self.assertIn(old_id, [item["turn_id"] for item in recovered])
        legacy = self._turn(old_id)
        self.assertEqual(legacy["status"], "failed")
        self.assertNotIn("failover_switches", legacy)

    def test_inbox_channel_dedupes_switch_and_exhausted_records(self):
        record = {"schema": "communication-record/1", "comm_id": "com-fail-dup", "kind": "turn_failover",
                  "work_ref": "trn-dup", "turn_id": "trn-dup", "switch_seq": 1, "from_pool": "pool-a",
                  "to_pool": "pool-b", "reason": "executor_timeout", "recorded_at": 1.0,
                  "source_channel": "mobile_task_bridge", "requires_owner_action": False}
        first = append_communication_record(self.root, record, state_dir=self.state)
        second = append_communication_record(self.root, record, state_dir=self.state)
        self.assertEqual((first["deduplicated"], second["deduplicated"]), (False, True))
        self.assertEqual(len(list((self.state / "communications").glob("com-fail-dup.json"))), 1)
        key = "turn_failover_exhausted:trn-dup:1"
        one = submit_owner_help_request(self.root, work_ref="trn-dup", role_id="mobile-task-bridge",
                                        title="耗尽", question="无法继续切换", dedup_key=key, state_dir=self.state)
        two = submit_owner_help_request(self.root, work_ref="trn-dup", role_id="mobile-task-bridge",
                                        title="耗尽", question="无法继续切换", dedup_key=key, state_dir=self.state)
        self.assertEqual((one["deduplicated"], two["deduplicated"]), (False, True))
        self.assertEqual(one["help_id"], two["help_id"])
        inbox = get_action_inbox(self.root, include_diff=False, state_dir=self.state)
        self.assertEqual(len(inbox["help_requests"]), 1)

    def test_bridge_error_keeps_full_stderr_and_truncated_excerpt(self):
        exc = OSError("launch failed: " + "x" * 900)
        outcome = _bridge_error(exc)
        self.assertEqual(outcome["error_code"], "executor_not_started")
        self.assertEqual(outcome["stdout"], "")
        self.assertEqual(outcome["stderr"], str(exc))
        self.assertEqual(outcome["stderr_excerpt"], str(exc)[-600:])
        self.assertEqual(set(outcome), {
            "ok", "cancelled", "reply_text", "exit_code", "error_code",
            "stdout", "stderr", "stderr_excerpt", "duration_ms"})
        generic = _bridge_error(RuntimeError("boom"))
        self.assertEqual((generic["error_code"], generic["stderr"], generic["stdout"]),
                         ("bridge_error", "boom", ""))
        self.assertEqual(generic["stderr_excerpt"], "boom")


class FailoverFrontendTests(unittest.TestCase):
    def _failover_note(self) -> str:
        source = get_mobile_pwa_client_js()
        start = source.index("  function failoverNote(turn) {")
        end = source.index("  function turnCard(turn) {", start)
        return source[start:end]

    def _node_eval(self, expression: str) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH; frontend failover rendering is not executed")
        escape = ("function esc(value) { return String(value == null ? \"\" : value).replace(/[&<>\"']/g, "
                  "(ch) => ({\"&\": \"&amp;\", \"<\": \"&lt;\", \">\": \"&gt;\", '\"': \"&quot;\", \"'\": \"&#39;\"}[ch])); }\n")
        source = escape + self._failover_note() + "\nconsole.log(" + expression + ");\n"
        path = Path(tempfile.mkdtemp(prefix="failover-note-")) / "note.js"
        path.write_text(source, encoding="utf-8")
        try:
            result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=10)
        finally:
            shutil.rmtree(path.parent, ignore_errors=True)
        if result.returncode != 0:
            raise AssertionError(result.stderr or result.stdout)
        return result.stdout.strip()

    def test_completed_switch_and_escaped_pools(self):
        text = self._node_eval(
            "failoverNote({status: \"completed\", failover_switches: [{switch_seq: 1, "
            "from_pool: \"<pool-a>\", from_model: \"m-a\", to_pool: \"pool-b\", to_model: \"m-b\"}]})")
        self.assertIn("执行器自动切换 1 次", text)
        self.assertIn("&lt;pool-a&gt;", text)
        self.assertNotIn("<pool-a>", text)
        self.assertIn("pool-b", text)
        self.assertIn("已切换并完成", text)

    def test_exhausted_and_legacy_records(self):
        exhausted = self._node_eval(
            "failoverNote({status: \"failed\", failover_exhausted: true, failover_switches: [{switch_seq: 1, "
            "from_pool: \"pool-a\", to_pool: \"pool-b\"}]})")
        self.assertIn("自动切换后仍未成功", exhausted)
        legacy = self._node_eval("failoverNote({status: \"failed\", attempted_pools: [{pool: \"pool-a\"}]})")
        self.assertEqual(legacy, "")

    def test_failed_after_switch_is_not_shown_as_running(self):
        text = self._node_eval(
            "failoverNote({status: \"failed\", failover_switches: [{switch_seq: 1, "
            "from_pool: \"pool-a\", to_pool: \"pool-b\"}]})")
        self.assertIn("切换后执行失败", text)
        self.assertNotIn("已切换，执行中", text)


if __name__ == "__main__":
    unittest.main()
