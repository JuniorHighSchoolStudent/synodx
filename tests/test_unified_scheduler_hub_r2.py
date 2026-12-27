"""S5 r2 回归：切池容量等待、取消槽位与精确解除、偏好池切换及空闲项目公平性。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile.mobile_task_turn_isolation import get_active_isolation
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, resolve_turn_store_dir
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub


def _project(base: Path, name: str, *, pools=("pool-a",), readonly=True, mode="active", **overrides) -> dict:
    root = base / name
    (root / "coordination").mkdir(parents=True, exist_ok=True)
    config = {"schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True,
              "pool_usage_weights": {}, "mode": mode, **overrides}
    config_path = root / "coordination" / "project-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    rows = [{"pool": pool, "model_id": "m-" + pool, "modes": ["ask", "work"], "declared_readonly": readonly,
             "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True} for pool in pools]
    (root / ".synodx").mkdir(exist_ok=True)
    (root / ".synodx" / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")
    return {"project_id": name, "target_root": str(root), "mode": mode, "config_path": str(config_path)}

def _wait(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False
def _outcome(**fields) -> dict:
    base = {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0, "error_code": None, "stderr_excerpt": "",
            "duration_ms": 1, "process_spawned": True, "qualified_stop_proven": True}
    return {**base, **fields}


class _Recorder:
    """记录每次执行器调用的池/模型/冻结 prompt；可让调用阻塞在门闩上。"""

    def __init__(self, outcomes=None, gate=None):
        self.outcomes, self.calls, self.gate = list(outcomes or []), [], gate

    def __call__(self, spec, prompt, root, frozen_prompt=None, **kwargs):
        self.calls.append({"pool": spec.get("pool"), "model": spec.get("resolved_model"),
                           "frozen": frozen_prompt})
        if self.gate is not None:
            self.gate.wait(8.0)
        return dict(self.outcomes.pop(0)) if self.outcomes else _outcome()


class UnifiedSchedulerHubR2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hub-r2-")
        self.base = Path(self._tmp.name)
        fake_home = self.base / "_home"
        fake_home.mkdir(exist_ok=True)
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home),
               "SYNODX_REGISTRY_PATH": str(fake_home / "registry.json")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _hub(self, entries, executor, **kwargs) -> UnifiedSchedulerHub:
        hub = UnifiedSchedulerHub(Path(entries[0]["target_root"]), project_entries=entries,
                                  executor_fn=executor, poll_interval_sec=0.02, **kwargs)
        self.addCleanup(hub.stop, 0.5)
        return hub

    def _setup(self, name: str, outcomes, turn_kwargs=None, **project):
        """建独立项目、排队回合与枢纽；返回 ``(根, 回合, 记录器, 枢纽)``。"""
        root = Path(_project(self.base, name, **project)["target_root"])
        turn, fake = create_task_turn(root, prompt=name, **(turn_kwargs or {})), _Recorder(outcomes)
        return root, turn, fake, self._hub([{"project_id": name, "target_root": str(root)}], fake)

    def test_failover_waits_when_target_pool_is_full(self):
        root, turn, fake, hub = self._setup(
            "swap", [_outcome(ok=False, error_code="executor_timeout")], pools=("pool-a", "pool-b"),
            turn_kwargs={"preferred_pool": "pool-a", "extra_fields": {"pool_pinned": False}})
        real, acquired, allow_b = hub._acquire, [], {"ok": False}

        def guarded(project_id, pool):
            acquired.append(pool)
            if pool == "pool-b" and not allow_b["ok"]:
                return False
            return real(project_id, pool)

        hub._acquire = guarded
        for _ in range(5):
            hub.tick_once()
            self.assertTrue(_wait(lambda: not hub.status(root)["projects"][0]["busy"]))
            saved = get_task_turn(root, turn["turn_id"])
            self.assertEqual(saved["status"], "queued")
            self.assertEqual(len(saved["attempted_pools"]), 1)
            active_id = hub.status(root)["projects"][0]["bridge"]["active_turn_id"]
            self.assertIsNone(active_id)
        self.assertEqual([call["pool"] for call in fake.calls], ["pool-a"])
        self.assertEqual(acquired.count("pool-b"), 5)
        allow_b["ok"] = True
        hub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(root, turn["turn_id"])["status"] == "completed"))
        self.assertEqual([call["pool"] for call in fake.calls], ["pool-a", "pool-b"])
        self.assertEqual(acquired.count("pool-b"), 6)

    def test_global_project_limit_blocks_busy_claim_window(self):
        routing = {"default_route": "direct_turn", "allow_auto_failover": False, "max_concurrent_projects": 1}
        entries = [_project(self.base, "one", scheduler_routing=routing),
                   _project(self.base, "two", scheduler_routing=routing)]
        roots = [Path(entry["target_root"]) for entry in entries]
        turns = [create_task_turn(root, prompt=entry["project_id"]) for root, entry in zip(roots, entries)]
        gate, fake = threading.Event(), _Recorder()
        fake.gate, hub = gate, self._hub(entries, fake)
        hub.tick_once()
        self.assertTrue(_wait(lambda: len(fake.calls) == 1))
        self.assertEqual(hub.tick_once()["started"], [])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(sum(1 for busy in hub._busy.values() if busy), 1)
        self.assertEqual(get_task_turn(roots[1], turns[1]["turn_id"])["status"], "queued")
        gate.set()
        self.assertTrue(_wait(lambda: not any(hub._busy.values())))
        hub.tick_once()
        self.assertTrue(_wait(lambda: all(get_task_turn(root, turn["turn_id"])["status"] == "completed"
                                          for root, turn in zip(roots, turns))))
    def test_cancel_release_single_slot_count_and_clear(self):
        root, turn, _, hub = self._setup("proven", [_outcome(ok=False, cancelled=True)], pools=("pool-a",))
        hub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(root, turn["turn_id"])["status"] == "cancelled"))
        self.assertEqual((hub._scan()["total"], get_active_isolation(resolve_turn_store_dir(root, None))),
                         ({}, None))
        uroot, uturn, _, uhub = self._setup(
            "unproven", [_outcome(ok=False, cancelled=True, qualified_stop_proven=False)], pools=("pool-a",))
        follow = create_task_turn(uroot, prompt="after-unproven", now_ts=time.time() + 1)
        uhub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(uroot, uturn["turn_id"])["status"] == "failed"))
        failed = get_task_turn(uroot, uturn["turn_id"])
        self.assertEqual((failed["status"], failed["error_code"]),
                         ("failed", "stop_unproven_isolated"))
        active = get_active_isolation(resolve_turn_store_dir(uroot, None))
        self.assertEqual((active["reason"], active["unknown_pool_occupancy"]),
                         ("stop_unproven_isolated", False))
        self.assertEqual(uhub._scan()["total"], {"pool-a": 1})
        follower = get_task_turn(uroot, follow["turn_id"])
        self.assertEqual((follower["status"], follower["paused_deferred"], follower["pause_reason"]),
                         ("queued", True, "prior_turn_failed"))
        cleared = uhub.clear_isolation(
            uroot, isolation_id=active["isolation_id"], attempt_id=active["attempt_id"],
            expected_revision=active["isolation_revision"], actor_id="owner",
            idempotency_key="k-clear", reason="owner verified")
        self.assertEqual((cleared["ok"], uhub._scan()["total"]), (True, {}))
    def test_preferred_pool_first_attempt_then_failover_switches(self):
        root, turn, fake, hub = self._setup(
            "prefer", [_outcome(ok=False, error_code="executor_timeout"), _outcome()],
            pools=("pool-a", "pool-b"),
            turn_kwargs={"preferred_pool": "pool-a", "extra_fields": {"pool_pinned": False}})
        hub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(root, turn["turn_id"])["status"] == "completed"))
        self.assertEqual([call["pool"] for call in fake.calls], ["pool-a", "pool-b"])
    def test_idle_projects_do_not_starve_a_queued_project(self):
        routing = {"default_route": "direct_turn", "allow_auto_failover": True, "max_concurrent_projects": 2}
        entries = [_project(self.base, "idle-a", scheduler_routing=routing), _project(self.base, "idle-b"),
                   _project(self.base, "busy", pools=("pool-a", "pool-b"))]
        root = Path(entries[2]["target_root"])
        turn, fake = create_task_turn(root, prompt="busy"), _Recorder()
        self.assertEqual(self._hub(entries, fake).tick_once()["started"], ["busy"])
        self.assertTrue(_wait(lambda: get_task_turn(root, turn["turn_id"])["status"] == "completed"))
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
