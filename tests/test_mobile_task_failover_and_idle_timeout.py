"""Idle-timeout stall detection and automatic pool failover for mobile turns."""
from __future__ import annotations

import json, sys, tempfile, time, unittest
from pathlib import Path

from tests.performance import measure
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn

_TICK = (
    "import sys,time\n"
    "end=time.monotonic()+1.0\n"
    "while time.monotonic()<end:\n"
    " print('tick',flush=True)\n"
    " time.sleep(0.25)\n"
)
_HANG = "import time; time.sleep(30)"
_REPLY = "import sys; sys.stdout.write('recovered reply')"


def _wait(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _allow(root: Path) -> None:
    from tests._owner_auth_helper import write_active_test_config
    dest = root / "coordination" / "project-config.json"
    write_active_test_config(root, {
        "schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True,
        "pool_usage_weights": {"pool-a": 4, "pool-b": 2},
    }, config_path=dest)


def _executors(path: Path) -> None:
    rows = [
        {"pool": "pool-a", "modes": ["ask", "work"], "timeout_sec": 10, "idle_timeout_sec": 0.5,
         "skip_which_check": True, "argv_template": [sys.executable, "-c", _HANG]},
        {"pool": "pool-b", "modes": ["ask", "work"], "timeout_sec": 10, "skip_which_check": True,
         "argv_template": [sys.executable, "-c", _REPLY]},
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")


class IdleTimeoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="idle-timeout-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_idle_timeout_kills_silent_hung_subprocess(self):
        with measure("idle_stop"):
            result = run_declarative_executor(
                {"pool": "local", "idle_timeout_sec": 0.6, "timeout_sec": 10,
                 "argv_template": [sys.executable, "-c", "import time; time.sleep(10)"]},
                "x", self.root)
        self.assertEqual((result["ok"], result["cancelled"], result["exit_code"]), (False, False, -1))
        self.assertEqual(result["error_code"], "executor_idle_timeout")
        self.assertTrue(result["process_spawned"])
        self.assertEqual(result["stall_reason"], "output_idle_exceeded")
        self.assertFalse(result["was_active_at_timeout"])
        self.assertTrue(result["killed_tree"])
        self.assertTrue(result["qualified_stop_proven"])

    def test_active_output_resets_idle_timer(self):
        result = run_declarative_executor(
            {"pool": "local", "idle_timeout_sec": 0.7, "timeout_sec": 10,
             "argv_template": [sys.executable, "-c", _TICK]},
            "x", self.root)
        self.assertEqual((result["ok"], result["error_code"], result["exit_code"]), (True, None, 0))
        self.assertIn("tick", result["reply_text"])


class PoolFailoverTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pool-failover-")
        self.root = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.state = self.root / "state"
        self.exec_path = self.root / "executors.json"
        self.events = []
        _allow(self.root)
        _executors(self.exec_path)

    def tearDown(self):
        self._tmp.cleanup()

    def _bridge(self) -> MobileTaskBridge:
        sink = lambda kind, payload: self.events.append((kind, dict(payload)))
        return MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                event_sink=sink, poll_interval_sec=0.05)

    def _settle(self, **turn_kwargs) -> dict:
        bridge = self._bridge()
        bridge.start()
        try:
            turn = create_task_turn(self.root, prompt="recover-me", state_dir=self.state, **turn_kwargs)
            turn_id = turn["turn_id"]
            done = lambda: (get_task_turn(self.root, turn_id, state_dir=self.state) or {}).get("status") in {
                "completed", "failed", "cancelled"}
            self.assertTrue(_wait(done))
            return get_task_turn(self.root, turn_id, state_dir=self.state) or {}
        finally:
            bridge.stop(timeout_sec=5)

    def test_bridge_auto_failover_from_stalled_pool_to_healthy_pool(self):
        saved = self._settle()
        kinds = [kind for kind, _payload in self.events]
        self.assertIn("turn_failover", kinds)
        self.assertLess(kinds.index("turn_failover"), kinds.index("turn_completed"))
        payload = next(item for kind, item in self.events if kind == "turn_failover")
        self.assertEqual((payload["from_pool"], payload["to_pool"]), ("pool-a", "pool-b"))
        self.assertEqual((payload["reason"], payload["switch_seq"]), ("executor_idle_timeout", 1))
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["selected_pool"], "pool-b")
        self.assertEqual(saved["reply_text"], "recovered reply")
        self.assertNotIn("attempted_pools", saved["stderr_excerpt"])
        trail = saved.get("attempted_pools")
        self.assertEqual([(item["pool"], item["error_code"]) for item in trail], [("pool-a", "executor_idle_timeout")])
        switches = saved.get("failover_switches")
        self.assertEqual([(item["switch_seq"], item["from_pool"], item["to_pool"], item["reason"]) for item in switches],
                         [(1, "pool-a", "pool-b", "executor_idle_timeout")])
        self.assertIsInstance(switches[0]["at"], float)

    def test_bridge_does_not_failover_when_pool_is_pinned(self):
        saved = self._settle(preferred_pool="pool-a")
        kinds = [kind for kind, _payload in self.events]
        self.assertNotIn("turn_failover", kinds)
        self.assertNotIn("turn_failover_exhausted", kinds)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["error_code"], "executor_idle_timeout")
        self.assertEqual(saved["selected_pool"], "pool-a")
        self.assertEqual([item["pool"] for item in saved.get("attempted_pools") or []], ["pool-a"])
        self.assertEqual(saved.get("failover_switches"), [])
        self.assertNotIn("pool-b", saved.get("reply_text") or "")
