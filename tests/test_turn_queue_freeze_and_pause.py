"""Queue config freeze, G4 observation fields and auto-pause after a failed predecessor."""
from __future__ import annotations

import json, sys, tempfile, unittest
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, cancel_task_turn, create_task_turn, get_task_turn, pause_queued_turns_after_failure, update_task_turn

FROZEN_FIELDS = ("frozen_model_id", "frozen_effort", "frozen_pool", "fanout_id", "assistant_role")


def _allow(root: Path) -> None:
    from tests._owner_auth_helper import write_active_test_config
    dest = root / "coordination" / "project-config.json"
    write_active_test_config(root, {
        "schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True,
        "pool_usage_weights": {"pool-a": 4, "pool-b": 2},
    }, config_path=dest)


def _executors(path: Path) -> None:
    rows = [
        {"pool": "pool-a", "modes": ["ask", "work"], "timeout_sec": 10,
         "skip_which_check": True, "argv_template": [sys.executable, "-c", "pass"]},
        {"pool": "pool-b", "modes": ["ask", "work"], "timeout_sec": 10,
         "skip_which_check": True, "argv_template": [sys.executable, "-c", "pass"]},
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")


class _TurnStoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-freeze-")
        self.root, self.state = Path(self._tmp.name), Path(self._tmp.name) / "state"
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _create(self, prompt: str, ts: float, **extra) -> dict:
        return create_task_turn(self.root, prompt=prompt, now_ts=ts, state_dir=self.state, **extra)

    def _status(self, turn: dict, status: str) -> dict:
        return update_task_turn(self.root, turn["turn_id"], {"status": status},
                                now_ts=float(turn["created_at"]) + 0.5, state_dir=self.state)


class FrozenConfigTests(_TurnStoreCase):
    def test_frozen_fields_are_written_once_and_never_merged(self):
        turn = self._create("frozen", 1, frozen_model_id="model-x", frozen_effort=" high ",
                            frozen_pool="pool-a", fanout_id="fan-1", assistant_role="reviewer",
                            revision="rev-1")
        self.assertEqual((turn["frozen_effort"], turn["revision"]), ("high", "rev-1"))
        patch = {name: "tampered" for name in FROZEN_FIELDS}
        patch.update({"revision": "rev-2"})
        merged = update_task_turn(self.root, turn["turn_id"], patch, now_ts=2, state_dir=self.state)
        self.assertEqual(merged["frozen_model_id"], "model-x")
        self.assertEqual((merged["frozen_effort"], merged["frozen_pool"]), ("high", "pool-a"))
        self.assertEqual((merged["fanout_id"], merged["assistant_role"]), ("fan-1", "reviewer"))
        self.assertEqual(merged["revision"], "rev-1")
        stored = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual(stored["frozen_pool"], "pool-a")
        self.assertEqual(stored["revision"], "rev-1")

    def test_blank_or_non_string_frozen_values_are_rejected(self):
        for extra in ({"frozen_pool": "   "}, {"fanout_id": ""}, {"assistant_role": 7}):
            with self.assertRaises(TaskTurnError) as ctx:
                self._create("bad", 1, **extra)
            self.assertEqual((ctx.exception.code, ctx.exception.status_code),
                             ("invalid_turn_field", 400))


class ObservationFieldTests(_TurnStoreCase):
    def test_g4_observation_fields_persist_through_update(self):
        turn = self._create("observe", 1)
        self.assertEqual((turn["observed_model_id"], turn["cli_path"], turn["stall_reason"]),
                         (None, None, None))
        merged = update_task_turn(self.root, turn["turn_id"], {
            "observed_model_id": "reported-model", "cli_path": "bin/cli",
            "stall_reason": "no_output_360s",
        }, now_ts=2, state_dir=self.state)
        stored = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        for row in (merged, stored):
            self.assertEqual(row["observed_model_id"], "reported-model")
            self.assertEqual(row["cli_path"], "bin/cli")
            self.assertEqual(row["stall_reason"], "no_output_360s")
            self.assertEqual(row["updated_at"], 2)


class AutoPauseTests(_TurnStoreCase):
    def test_failed_predecessor_pauses_only_later_unpaused_queued_turns(self):
        failed = self._status(self._create("failed", 1), "failed")
        earlier = self._create("earlier", 0.5)
        first, second = self._create("first", 2), self._create("second", 3)
        running = self._status(self._create("running", 4), "running")
        done = self._status(self._create("done", 5), "completed")
        cancelled = cancel_task_turn(self.root, self._create("cancel", 6)["turn_id"],
                                     now_ts=6.5, state_dir=self.state)
        paused = pause_queued_turns_after_failure(self.root, failed_turn_id=failed["turn_id"],
                                                  now_ts=10, state_dir=self.state)
        self.assertEqual([row["turn_id"] for row in paused], [first["turn_id"], second["turn_id"]])
        self.assertEqual([row["created_at"] for row in paused], [2, 3])
        for row in paused:
            self.assertEqual((row["status"], row["paused_deferred"]), ("queued", True))
            self.assertEqual((row["pause_reason"], row["paused_by_turn_id"]),
                             ("prior_turn_failed", failed["turn_id"]))
            self.assertEqual(row["updated_at"], 10)
        for untouched in (earlier, running, done, failed, cancelled):
            stored = get_task_turn(self.root, untouched["turn_id"], state_dir=self.state)
            self.assertFalse(stored["paused_deferred"])
            self.assertEqual(stored["status"], untouched["status"])
        again = pause_queued_turns_after_failure(self.root, failed_turn_id=failed["turn_id"],
                                                 reason="retry", now_ts=11, state_dir=self.state)
        self.assertEqual(again, [])

    def test_pause_is_bounded_by_failed_turn_fanout(self):
        failed = self._status(self._create("failed", 1, fanout_id="fan-1"), "failed")
        same = self._create("same", 2, fanout_id="fan-1")
        other = self._create("other", 3, fanout_id="fan-2")
        paused = pause_queued_turns_after_failure(self.root, failed_turn_id=failed["turn_id"],
                                                  now_ts=4, state_dir=self.state)
        self.assertEqual([row["turn_id"] for row in paused], [same["turn_id"]])
        stored = get_task_turn(self.root, other["turn_id"], state_dir=self.state)
        self.assertFalse(stored["paused_deferred"])

    def test_custom_reason_and_absent_failed_turn_is_noop(self):
        failed = self._status(self._create("failed", 1), "failed")
        turn = self._create("queued", 2)
        paused = pause_queued_turns_after_failure(self.root, failed_turn_id=failed["turn_id"],
                                                  reason="upstream_timeout", now_ts=3,
                                                  state_dir=self.state)
        self.assertEqual([row["pause_reason"] for row in paused], ["upstream_timeout"])
        self.assertEqual(pause_queued_turns_after_failure(
            self.root, failed_turn_id="trn-absent", now_ts=4, state_dir=self.state), [])
        with self.assertRaises(TaskTurnError) as ctx:
            pause_queued_turns_after_failure(self.root, failed_turn_id="../escape",
                                             state_dir=self.state)
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ("invalid_turn_id", 400))
        stored = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual((stored["paused_deferred"], stored["pause_reason"]),
                         (True, "upstream_timeout"))


class BridgeAutoPauseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge-auto-pause-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.exec_path = self.root / "executors.json"
        self.executed: list[str] = []
        self.events: list[tuple[str, dict]] = []
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        _allow(self.root)
        _executors(self.exec_path)

    def tearDown(self):
        self._tmp.cleanup()

    def _fake_executor(self, bound, prompt, root, cancel_event=None) -> dict:
        self.executed.append(prompt.splitlines()[-1])
        return {"ok": False, "cancelled": False, "reply_text": "", "exit_code": 1,
                "error_code": "exit_1", "stderr_excerpt": "boom", "duration_ms": 1}

    def _bridge(self) -> MobileTaskBridge:
        sink = lambda kind, payload: self.events.append((kind, dict(payload)))
        return MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                executor_fn=self._fake_executor, event_sink=sink,
                                poll_interval_sec=0.01)

    def test_failed_turn_pauses_successor_and_blocks_next_dispatch(self):
        first = create_task_turn(self.root, prompt="first-turn", preferred_pool="pool-a",
                                 now_ts=1, state_dir=self.state)
        second = create_task_turn(self.root, prompt="second-turn", now_ts=2, state_dir=self.state)
        bridge = self._bridge()
        picked = bridge._next_turn()
        self.assertEqual(picked["turn_id"], first["turn_id"])
        bridge._run_turn(picked)
        failed = get_task_turn(self.root, first["turn_id"], state_dir=self.state) or {}
        stored = get_task_turn(self.root, second["turn_id"], state_dir=self.state) or {}
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(stored["status"], "queued")
        self.assertTrue(stored["paused_deferred"])
        self.assertEqual(stored["pause_reason"], "prior_turn_failed")
        self.assertEqual(stored["paused_by_turn_id"], first["turn_id"])
        self.assertEqual(self.executed, ["first-turn"])
        self.assertIsNone(bridge._next_turn())
        self.assertEqual(self.executed, ["first-turn"])
        paused_events = [payload for kind, payload in self.events if kind == "turns_auto_paused"]
        self.assertEqual(len(paused_events), 1)
        self.assertEqual(paused_events[0]["failed_turn_id"], first["turn_id"])
        self.assertEqual(paused_events[0]["paused_turn_ids"], [second["turn_id"]])


if __name__ == "__main__":
    unittest.main()
