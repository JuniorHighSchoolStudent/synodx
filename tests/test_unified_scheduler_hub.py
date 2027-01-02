"""Layer 4 调度枢纽与 Layer 5 巡检的验收测试（WP-S5-A2）。"""
from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors, run_declarative_executor
from synodx.orchestration.mobile.mobile_task_executor_render import canonical_prompt_sha256
from synodx.orchestration.mobile.mobile_task_turn_approval import build_approval_binding, transition_approval_turn
from synodx.orchestration.mobile.mobile_task_turn_isolation import get_active_isolation
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, resolve_turn_store_dir, update_task_turn
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors, redact_scheduler_routing_for_viewer
from synodx.orchestration.scheduler.unified_scheduler_hub import HubBridgeProxy, UnifiedSchedulerHub
from tests.test_unified_scheduler_hub_r3 import _outcome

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


class UnifiedSchedulerHubTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hub-", ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        fake_home = self.base / "_home"
        fake_home.mkdir(exist_ok=True)
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home),
               "SYNODX_REGISTRY_PATH": str(fake_home / "registry.json")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _hub(self, entries, executor, **kwargs) -> UnifiedSchedulerHub:
        hub = UnifiedSchedulerHub(Path(entries[0]["target_root"]), project_entries=entries,
                                  executor_fn=executor, poll_interval_sec=0.02, **kwargs)
        self.addCleanup(hub.stop, 0.5)
        return hub

    def _approval_turn(self, name: str):
        root, turn_id = Path(_project(self.base, name)["target_root"]), "trn-approve-1"
        chosen = load_turn_executors(root)[0]
        binding = build_approval_binding(root, turn_id=turn_id, project_id=name, session_id="s-1",
                                         revision="rev-1", mode="ask", prompt="hello",
                                         required_permission="readonly", chosen_executor=chosen,
                                         created_at=time.time())
        create_task_turn(root, prompt="hello", mode="ask", revision="rev-1", turn_id=turn_id,
                         frozen_pool=chosen["pool"], frozen_model_id=chosen["model_id"],
                         initial_status="awaiting_approval",
                         extra_fields={**binding, "approval_required": True, "project_id": name,
                                       "session_id": "s-1"})
        fake = _Recorder()
        hub = self._hub([{"project_id": name, "target_root": str(root)}], fake,
                        revision_fn=lambda _root: "rev-1")
        return root, turn_id, fake, hub

    def test_stop_proof_branches_are_mutually_exclusive(self):
        cases = [
            ("pre-spawn", [_outcome(process_spawned=False, ok=False, error_code="executor_not_started"),
                           _outcome()], "completed", 2, False),
            ("proven-ok", [_outcome()], "completed", 1, False),
            ("unproven-ok", [_outcome(qualified_stop_proven=False)], "completed", 1, True),
            ("unproven-fail", [_outcome(ok=False, error_code="executor_timeout",
                                        qualified_stop_proven=False)], "failed", 1, True)]
        for name, outcomes, status, calls, isolated in cases:
            with self.subTest(name):
                root = Path(_project(self.base, name, pools=("pool-a", "pool-b"))["target_root"])
                turn, fake = create_task_turn(root, prompt=name), _Recorder(outcomes)
                bridge = MobileTaskBridge(root, executor_fn=fake, hub_paced=True)
                bridge.start()
                bridge.run_next_turn_once()
                bridge.stop(timeout_sec=0.5)
                self.assertEqual(get_task_turn(root, turn["turn_id"])["status"], status)
                self.assertEqual(len(fake.calls), calls)
                self.assertEqual(get_active_isolation(resolve_turn_store_dir(root, None)) is not None, isolated)
    def test_observe_mode_and_frozen_pool_model_binding(self):
        observe = _project(self.base, "observe", readonly=False, mode="observe")
        root = Path(observe["target_root"])
        turn, fake = create_task_turn(root, prompt="observe"), _Recorder()
        self._hub([observe], fake).tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(root, turn["turn_id"])["status"] == "failed"))
        self.assertEqual((get_task_turn(root, turn["turn_id"])["error_code"], fake.calls), ("executor_readonly_not_declared", []))
        froot = Path(_project(self.base, "frozen", pools=("pool-a", "pool-b"))["target_root"])
        pinned = create_task_turn(froot, prompt="frozen", frozen_pool="pool-b", frozen_model_id="m-pool-b")
        fake2 = _Recorder()
        self._hub([{"project_id": "frozen", "target_root": str(froot)}], fake2).tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(froot, pinned["turn_id"])["status"] == "completed"))
        self.assertEqual((fake2.calls[0]["pool"], fake2.calls[0]["model"]), ("pool-b", "m-pool-b"))
    def test_pause_gate_defers_only_the_paused_project(self):
        paused, active = _project(self.base, "paused-proj"), _project(self.base, "active-proj")
        proot, aroot = Path(paused["target_root"]), Path(active["target_root"])
        state_file = proot / "coordination" / ".runtime" / "mobile_sync" / "inbox-state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"schema": "owner-action-inbox/1", "paused": True}), encoding="utf-8")
        held, ran = create_task_turn(proot, prompt="held"), create_task_turn(aroot, prompt="runs")
        hub = self._hub([paused, active], _Recorder())
        hub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(aroot, ran["turn_id"])["status"] == "completed"))
        self.assertEqual((get_task_turn(proot, held["turn_id"])["status"],
                          get_task_turn(proot, held["turn_id"])["paused_deferred"]), ("queued", True))
        state_file.write_text(json.dumps({"schema": "owner-action-inbox/1", "paused": False}), encoding="utf-8")
        hub.tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(proot, held["turn_id"])["status"] == "completed"))
    def test_dual_pool_capacity_is_order_independent_and_hot_adjustable(self):
        routing = {"default_route": "direct_turn", "allow_auto_failover": True, "max_concurrent_projects": 4}
        for order, limit in ((("b", "c", "d"), 2), (("d", "c", "b"), 2), (("b", "c"), 1)):
            base = Path(tempfile.mkdtemp(dir=self.base))
            global_cfg = base / "global-config.json"
            global_cfg.write_text(json.dumps({
                "schema": "user-global-config/1",
                "pool_concurrency_limits": {"pool-a": limit},
            }), encoding="utf-8")
            entries = [_project(base, "primary", scheduler_routing=routing)] + [_project(base, name) for name in order]
            roots = [Path(entry["target_root"]) for entry in entries[1:]]
            turns = [create_task_turn(root, prompt=name)["turn_id"] for root, name in zip(roots, order)]
            gate, fake = threading.Event(), _Recorder()
            fake.gate, hub = gate, self._hub(entries, fake, config_paths={"global_config_path": global_cfg})
            hub.tick_once()
            self.assertTrue(_wait(lambda: len(fake.calls) == limit), fake.calls)
            queued = [get_task_turn(root, tidy)["status"] == "queued" for root, tidy in zip(roots, turns)]
            self.assertEqual(queued.count(True), len(order) - limit)
            gate.set()
            time.sleep(0.2)
            self.assertEqual(len(fake.calls), limit)
    def test_full_scan_is_not_truncated_by_pagination(self):
        root = Path(_project(self.base, "bulk")["target_root"])
        oldest = create_task_turn(root, prompt="oldest-queued")
        for index in range(120):
            done = create_task_turn(root, prompt=f"done-{index}")
            update_task_turn(root, done["turn_id"], {"status": "completed"})
        fake = _Recorder()
        self._hub([{"project_id": "bulk", "target_root": str(root)}], fake).tick_once()
        self.assertTrue(_wait(lambda: get_task_turn(root, oldest["turn_id"])["status"] == "completed"))
        self.assertEqual(len(fake.calls), 1)
    def test_viewer_redaction_and_executor_inspection(self):
        root = Path(_project(self.base, "inspect", pools=("pool-a", "pool-b"))["target_root"])
        report = inspect_project_executors(root, {})
        self.assertEqual((report["configured"], report["executor_count"], report["ready_count"]), (True, 2, 2))
        self.assertEqual(report["executors"][0]["command_basename"], Path(sys.executable).name)
        payload = {"project_id": "inspect", "allowed_routes": ["direct_turn"],
                   "scheduler_routing": {"default_route": "direct_turn", "default_preferred_pool": "pool-a",
                                         "allow_auto_failover": False, "max_concurrent_projects": 3},
                   "projects_summary": [{"project_id": "inspect", "execution_mode": "active",
                                         "queued_turns": 2, "executors_configured": 1, "executor_count": 2}],
                   "executor_inspection": dict(report, executors=None),
                   "pending_counts": {"awaiting_approval": 1}, "pools": ["pool-a", "pool-b"]}
        view = redact_scheduler_routing_for_viewer(payload)
        text = json.dumps(view, ensure_ascii=False)
        for secret in ("default_preferred_pool", "pool-a", "m-pool", Path(sys.executable).name):
            self.assertNotIn(secret, text)
        self.assertEqual(view["executor_inspection"]["ready_count"], 2)
    def test_proxy_members_and_non_primary_cancel(self):
        primary, other = _project(self.base, "primary"), _project(self.base, "other")
        oroot = Path(other["target_root"])
        hub = self._hub([primary, other], _Recorder())
        proxy = HubBridgeProxy(hub, Path(primary["target_root"]))
        self.assertEqual([name for name in ("_root", "status", "wake", "cancel_turn", "stop")
                          if hasattr(proxy, name)], ["_root", "status", "wake", "cancel_turn", "stop"])
        turn = create_task_turn(oroot, prompt="other")
        hub.wake_project(oroot)
        self.assertTrue(hub.cancel_turn(oroot, turn["turn_id"])["cancel_requested"])
        self.assertEqual((get_task_turn(oroot, turn["turn_id"])["status"], proxy.status()["project_count"]),
                         ("cancelled", 1))
    def test_executor_and_approval_imports_are_bidirectional(self):
        executor = importlib.import_module("synodx.orchestration.mobile.mobile_task_executor")
        approval = importlib.import_module("synodx.orchestration.mobile.mobile_task_turn_approval")
        self.assertNotIn("run_declarative_executor", vars(approval))
        self.assertNotIn("verify_launch_binding", vars(executor))
    def test_prompt_file_stdin_and_argv_keep_frozen_bytes(self):
        script = ("import hashlib,sys\n"
                  "print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())\n"
                  "print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())\n"
                  "print(hashlib.sha256(sys.argv[2].encode('utf-8')).hexdigest())\n")
        executor = {"pool": "local", "modes": ["ask"], "stdin_mode": "prompt", "timeout_sec": 60,
                    "argv_template": [sys.executable, "-c", script, "{prompt_file}", "{prompt}"],
                    "skip_which_check": True}
        frozen = "project: x\nmode: ask\nguidance: 只读\nprompt:\n含中文内容\n"
        outcome = run_declarative_executor(executor, "ignored", self.base, frozen_prompt=frozen)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["reply_text"].split(), [canonical_prompt_sha256(frozen)] * 3)
    def test_approval_gate_zero_execution_and_launch_recheck(self):
        for name in ("approval", "approval-ok"):
            root, turn_id, fake, hub = self._approval_turn(name)
            hub.tick_once()
            self.assertTrue(_wait(lambda: not hub.status(root)["projects"][0]["busy"]))
            self.assertEqual((fake.calls, get_task_turn(root, turn_id)["status"]), ([], "awaiting_approval"))
            transition_approval_turn(
                resolve_turn_store_dir(root, None), turn_id=turn_id, action="allow_once", actor_id="owner",
                actor_role="owner", live_revision="rev-1",
                read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                    root, tid, strict_corrupt=strict_corrupt),
                update_turn=lambda tid, patch: update_task_turn(root, tid, patch))
            drift = mock.patch("synodx.orchestration.mobile.mobile_task_turn_approval.build_turn_prompt",
                               return_value="mutated workspace")
            with (drift if name == "approval" else contextlib.nullcontext()):
                hub.tick_once()
                self.assertTrue(_wait(lambda: get_task_turn(root, turn_id)["status"] in ("failed", "completed")))
            saved = get_task_turn(root, turn_id)
            if name == "approval":
                self.assertEqual((fake.calls, saved["status"], saved["error_code"]),
                                 ([], "failed", "approval_binding_drifted"))
            else:
                self.assertEqual(saved["status"], "completed")
                self.assertIn("prompt:\nhello", fake.calls[0]["frozen"])


if __name__ == "__main__":
    unittest.main()
