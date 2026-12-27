"""S6 Wave 1A: distributed lease, stop proof, executor process fences, scan isolation."""
from __future__ import annotations
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from synodx.telemetry.watchdog import mobile_task_executor_process as mep
from synodx.storage.fencing import scheduler_instance_lease as lease
from synodx.storage.fencing.epoch_authority_registry import shared_advance_epoch, shared_max_epoch
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.telemetry.watchdog.mobile_task_executor_process import launch_executor_process
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, iter_active_turns, recover_interrupted_turns, resolve_turn_store_dir
from synodx.telemetry.watchdog.process_tree_stop_proof import ProcessSnapshotError, verify_or_terminate_process_set
from synodx.orchestration.scheduler.scheduler_hub_capacity import scan_project_occupancy
def _acquire(turns, instance="a", *, pid=100, now=100.0, ttl=15.0, alive=None,
             create=None, platform=None):
    return lease.acquire_or_renew_lease(
        turns, project_id="p", instance_id=instance, owner_pid=pid,
        owner_create_time_ns=1, ttl_sec=ttl, now_ts=now,
        alive_fn=alive, create_time_fn=create, platform_name=platform)
class _FakeProc:
    stdin = None
    def __init__(self, pid, code=0):
        self.pid, self.returncode = pid, code
    def poll(self):
        return self.returncode
class LeaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-lease-")
        self.addCleanup(self._tmp.cleanup)
        self.turns = Path(self._tmp.name) / "turns"
    def test_acquire_renew_conflict_and_release(self):
        owner = os.getpid()
        first = _acquire(self.turns, pid=owner, alive=lambda p: p == owner)
        self.assertEqual(first["epoch"], 1)
        self.assertEqual(lease.read_lease_state(self.turns, project_id="p")["state"], "active")
        self.assertTrue(lease.is_lease_current(
            self.turns, project_id="p", instance_id="a", epoch=1, now_ts=105.0))
        renewed = _acquire(self.turns, pid=owner, now=110.0, alive=lambda p: p == owner)
        self.assertEqual((renewed["epoch"], renewed["lease_expires_at"]), (1, 125.0))
        with self.assertRaises(lease.LeaseConflictError) as conflict:
            _acquire(self.turns, instance="b", pid=999, now=111.0, alive=lambda p: True)
        self.assertEqual((conflict.exception.code, conflict.exception.status_code),
                         ("lease_owner_still_active", 409))
        self.assertTrue(lease.release_lease(self.turns, project_id="p", instance_id="a", epoch=1))
        self.assertEqual(lease.read_lease_state(self.turns, project_id="p")["state"], "released")
    def test_non_windows_fencing_and_corrupt_state(self):
        with self.assertRaises(lease.LeaseFencingError) as fenced:
            _acquire(self.turns, platform="posix")
        self.assertEqual((fenced.exception.code, fenced.exception.status_code),
                         ("unsupported_platform_fencing", 501))
        proof = lambda records: {"qualified_stop_proven": True, "unproven_pids": []}
        with self.assertRaises(lease.LeaseFencingError):
            lease.takeover_stale_lease(
                self.turns, project_id="p", new_instance_id="b", new_owner_pid=1,
                new_owner_create_time_ns=2, stop_proof_fn=proof, platform_name="posix")
        path = lease.lease_state_path(self.turns)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(lease.LeaseCorruptError) as corrupt:
            lease.read_lease_state(self.turns, project_id="p")
        self.assertEqual((corrupt.exception.code, corrupt.exception.status_code),
                         ("lease_corrupt", 500))
class DualFileRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-recover-")
        self.addCleanup(self._tmp.cleanup)
        self.turns = Path(self._tmp.name) / "turns"
    def test_epoch_diverged_stale_rejects_old_writer_and_allows_takeover(self):
        owner = os.getpid()
        first = _acquire(self.turns, pid=owner, alive=lambda p: p == owner)
        journal = lease.lease_journal_dir(self.turns)
        new_epoch, _scope = shared_advance_epoch(
            journal, "scheduler-hub:p", "claim-crash", "instance-b",
            min_base_epoch=first["epoch"], require_owner_match=False)
        self.assertEqual(new_epoch, 2)
        state = lease.read_lease_state(self.turns, project_id="p")
        self.assertEqual(state["state"], "epoch_diverged_stale")
        self.assertFalse(lease.is_lease_current(
            self.turns, project_id="p", instance_id="a", epoch=1, now_ts=105.0))
        with self.assertRaises(lease.LeaseConflictError) as stale:
            lease.record_child_process(
                self.turns, project_id="p", instance_id="a", epoch=1,
                turn_id="t1", pid=4242, create_time_ns=99)
        self.assertEqual(stale.exception.code, "epoch_diverged_stale")
        seen = []
        def proof(records):
            seen.append(records)
            return {"qualified_stop_proven": True, "reason": "verified_stopped", "unproven_pids": []}
        result = lease.takeover_stale_lease(
            self.turns, project_id="p", new_instance_id="c", new_owner_pid=200,
            new_owner_create_time_ns=5, stop_proof_fn=proof, now_ts=106.0,
            alive_fn=lambda p: False)
        self.assertTrue(result["taken_over"])
        self.assertEqual((result["previous_epoch"], result["epoch"]), (2, 3))
        self.assertEqual(lease.read_lease_state(self.turns, project_id="p")["instance_id"], "c")
        self.assertEqual(seen, [[]])
class ProcessTreeStopProofTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-proof-")
        self.addCleanup(self._tmp.cleanup)
        self.turns = Path(self._tmp.name) / "turns"
    def test_exited_reused_pid_and_unknown_identity_refuses_blind_kill(self):
        terminated = []
        dead = verify_or_terminate_process_set(
            [{"pid": 10, "create_time_ns": 5}], alive_fn=lambda pid: False,
            create_time_fn=lambda pid: 5, descendants_fn=lambda pid: [],
            terminate_pid_fn=terminated.append)
        self.assertEqual((dead["qualified_stop_proven"], dead["reason"], dead["checked_count"]),
                         (True, "verified_stopped", 1))
        reused = verify_or_terminate_process_set(
            [{"pid": 11, "create_time_ns": 5}], alive_fn=lambda pid: True,
            create_time_fn=lambda pid: 999, descendants_fn=lambda pid: [],
            terminate_pid_fn=terminated.append)
        self.assertEqual((reused["qualified_stop_proven"], reused["reason"]),
                         (True, "verified_stopped"))
        blocked = verify_or_terminate_process_set(
            [{"pid": 12, "create_time_ns": None}], alive_fn=lambda pid: True,
            create_time_fn=lambda pid: 7, descendants_fn=lambda pid: [],
            terminate_pid_fn=terminated.append)
        self.assertEqual((blocked["qualified_stop_proven"], blocked["reason"]),
                         (False, "unknown_process_identity"))
        self.assertEqual(blocked["unproven_pids"], [12])
        self.assertEqual(terminated, [])
    def test_descendant_still_alive_blocks_takeover_without_epoch_advance(self):
        acquired = _acquire(self.turns, pid=500, alive=lambda p: False)
        lease.record_child_process(
            self.turns, project_id="p", instance_id="a", epoch=acquired["epoch"],
            turn_id="t1", pid=600, create_time_ns=5)
        journal = lease.lease_journal_dir(self.turns)
        before = shared_max_epoch(journal, "scheduler-hub:p")
        def proof(records):
            return verify_or_terminate_process_set(
                records, alive_fn=lambda pid: pid == 600, create_time_fn=lambda pid: 5,
                descendants_fn=lambda pid: [], terminate_pid_fn=lambda pid: None)
        result = lease.takeover_stale_lease(
            self.turns, project_id="p", new_instance_id="b", new_owner_pid=700,
            new_owner_create_time_ns=7, stop_proof_fn=proof, now_ts=120.0,
            alive_fn=lambda p: False)
        self.assertEqual((result["taken_over"], result["blocked"], result["reason"]),
                         (False, True, "descendant_still_alive"))
        self.assertEqual(result["unproven_children"], [600])
        self.assertEqual(shared_max_epoch(journal, "scheduler-hub:p"), before)
class ExecutorProcessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-exec-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {
            "SYNODX_WATCHDOG_TELEMETRY_PATH": str(self.root / "telemetry.json")})
        env.start()
        self.addCleanup(env.stop)
    def _launch(self, **overrides):
        watched = (self.root / "stdout.txt", self.root / "stderr.txt", self.root / "reply.txt")
        options = {
            "executor": {"pool": "p", "argv_template": ["x"], "timeout_sec": 5},
            "argv": ["x"], "project_root": self.root, "prompt_text": "prompt",
            "cancel_event": None, "started": time.monotonic(), "timeout": 5.0,
            "idle": None, "watched": watched,
        }
        options.update(overrides)
        return launch_executor_process(**options)
    def test_lease_fence_false_never_spawns_and_public_path_forwards(self):
        expected = {"ok": False, "error_code": "lease_fenced", "process_spawned": False,
                    "qualified_stop_proven": True, "reply_text": "", "stderr_excerpt": "",
                    "exit_code": None, "duration_ms": 0}
        with mock.patch.object(mep.subprocess, "Popen",
                               side_effect=AssertionError("must not spawn")):
            outcome = self._launch(lease_fence_fn=lambda: False)
        self.assertEqual(outcome, expected)
        executor = {"pool": "p", "argv_template": ["x"], "timeout_sec": 5}
        with mock.patch.object(mep.subprocess, "Popen",
                               side_effect=AssertionError("must not spawn")):
            result = run_declarative_executor(
                executor, "prompt", self.root, lease_fence_fn=lambda: False)
        self.assertEqual((result["error_code"], result["process_spawned"],
                          result["qualified_stop_proven"]), ("lease_fenced", False, True))
    def test_register_failure_cleans_up_and_returns_unproven_when_cleanup_fails(self):
        proc, hooks, proofs = _FakeProc(4343, None), [], []
        def hook(action, **kwargs):
            hooks.append((action, kwargs))
            if action == "register":
                raise RuntimeError("register failed")
        def proof(records):
            proofs.append(records)
            return {"qualified_stop_proven": False, "reason": "descendant_still_alive",
                    "unproven_pids": [4343]}
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=777):
            outcome = self._launch(spawn_fn=lambda *args: proc, child_process_hook=hook,
                                   stop_proof_fn=proof)
        self.assertEqual((outcome["error_code"], outcome["process_spawned"],
                          outcome["qualified_stop_proven"]),
                         ("post_spawn_register_failed", True, False))
        self.assertEqual(hooks[0][0], "register")
        self.assertEqual(hooks[0][1], {"pid": 4343, "create_time_ns": 777})
        self.assertEqual(proofs, [[{"pid": 4343, "create_time_ns": 777}]])
        self.assertNotIn("unregister", [action for action, _ in hooks])
    def test_exited_parent_with_live_descendant_is_unproven_and_not_unregistered(self):
        proc, hooks, proofs = _FakeProc(4444, 0), [], []
        def hook(action, **kwargs):
            hooks.append((action, kwargs))
        def descendants(pid):
            return [{"pid": 5555, "create_time_ns": 88}, {"pid": 5555, "create_time_ns": 88}]
        def proof(records):
            proofs.append(records)
            return {"qualified_stop_proven": False, "reason": "descendant_still_alive",
                    "unproven_pids": [5555]}
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=111):
            packed = self._launch(spawn_fn=lambda *args: proc, child_process_hook=hook,
                                  descendants_fn=descendants, stop_proof_fn=proof)
        self.assertIs(packed[6], False)
        self.assertEqual(proofs, [[{"pid": 5555, "create_time_ns": 88}]])
        self.assertEqual([action for action, _ in hooks], ["register"])
        self.assertEqual(hooks[0][1], {"pid": 4444, "create_time_ns": 111})
    def test_snapshot_failure_forces_stop_unproven(self):
        proc, hooks = _FakeProc(4646, 0), []
        def hook(action, **kwargs):
            hooks.append((action, kwargs))
        def descendants(pid):
            raise ProcessSnapshotError("process_snapshot_unavailable")
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=222):
            packed = self._launch(spawn_fn=lambda *args: proc, child_process_hook=hook,
                                  descendants_fn=descendants)
        self.assertEqual((packed[0], packed[1], packed[6]), ("exited", 0, False))
        self.assertEqual([action for action, _ in hooks], ["register"])
class TurnsSubdirScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-scan-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        (self.root / "coordination").mkdir(parents=True)
    def test_lease_and_journal_subdirs_do_not_corrupt_turn_scans(self):
        turns = resolve_turn_store_dir(self.root, None)
        acquired = _acquire(turns, pid=os.getpid(), alive=lambda p: p == os.getpid())
        self.assertTrue(lease.lease_state_path(turns).is_file())
        self.assertTrue((lease.lease_journal_dir(turns) / "epochs.json").is_file())
        created = create_task_turn(self.root, prompt="hello")
        active = iter_active_turns(self.root, strict_corrupt=True)
        self.assertEqual([row["turn_id"] for row in active], [created["turn_id"]])
        self.assertEqual(recover_interrupted_turns(self.root, strict_corrupt=True), [])
        scan = scan_project_occupancy("p", self.root)
        self.assertEqual((scan["persist_failed"], [row["turn_id"] for row in scan["rows"]]),
                         (False, [created["turn_id"]]))
        self.assertGreaterEqual(acquired["epoch"], 1)
if __name__ == "__main__":
    unittest.main()
