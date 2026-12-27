"""WP-1: subprocess stdin EOF, process-tree termination, telemetry and orphan reaping."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.dashboard import dashboard_server
from synodx.interfaces.cli import dispatch_command
from synodx.orchestration.mobile import mobile_task_executor
from synodx.telemetry.watchdog import watchdog_runtime_telemetry
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.runtime.execution.runtime import run_bounded
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import is_pid_alive, reap_stale_active_processes
from synodx.interfaces.dashboard.dashboard_server import _auto_gc_cycle

TELEMETRY_ENV = "SYNODX_WATCHDOG_TELEMETRY_PATH"
SCHEMA = "watchdog-runtime-telemetry/1"


def _wait_dead(pid: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


def _kill_quietly(proc) -> None:
    try:
        proc.kill()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


class _StuckProc:
    pid = 4242
    stdin = None
    returncode = None

    def poll(self):
        return None


class _KilledProc:
    pid = 4343
    stdin = None
    returncode = None

    def __init__(self):
        self.killed = False

    def poll(self):
        return 0 if self.killed else None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class _ExecutorCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.telemetry = self.root / "telemetry.json"
        patcher = mock.patch.dict(os.environ, {TELEMETRY_ENV: str(self.telemetry)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, program: str, **extra) -> dict:
        executor = {"pool": "p", "argv_template": [sys.executable, "-c", program],
                    "timeout_sec": 10, **extra}
        return run_declarative_executor(executor, "prompt", self.root)

    def _telemetry_events(self) -> list:
        return json.loads(self.telemetry.read_text(encoding="utf-8"))["recent_events"]


class ExecutorStdinTests(_ExecutorCase):
    def test_declarative_executor_non_prompt_uses_devnull_stdin_no_hang(self):
        outcome = self._run("import sys\nsys.stdin.read()\nprint('EOF_OK')")
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["reply_text"], "EOF_OK")
        self.assertIs(outcome["killed_tree"], False)
        self.assertIsNone(outcome["stall_reason"])
        self.assertIsNone(outcome["error_code"])

    def test_runtime_run_bounded_uses_devnull_stdin_no_hang(self):
        (self.root / ".synodx-sample").write_text("", encoding="utf-8")
        runtime_base = self.root / ".runtime"
        runtime_base.mkdir()
        result = run_bounded(
            argv=[sys.executable, "-c", "import sys\nsys.stdin.read()\nprint('BOUNDED_EOF')"],
            cwd=str(self.root), log_dir=str(runtime_base / "logs"),
            timeout_seconds=20, output_limit_bytes=1_000_000)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"].strip(), "BOUNDED_EOF")


class ExecutorWatchdogTests(_ExecutorCase):
    TREE_PROGRAM = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(os.getpid(), child.pid, flush=True)\n"
        "time.sleep(120)\n")

    def test_declarative_executor_timeout_kills_process_tree_and_records_telemetry(self):
        outcome = self._run(self.TREE_PROGRAM, timeout_sec=0.6)
        parent_pid, grandchild_pid = (int(part) for part in outcome["stdout"].split())
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["error_code"], "executor_timeout")
        self.assertIs(outcome["killed_tree"], True)
        self.assertIs(outcome["qualified_stop_proven"], True)
        self.assertEqual(outcome["stall_reason"], "wall_timeout_exceeded")
        self.assertTrue(_wait_dead(parent_pid))
        self.assertTrue(_wait_dead(grandchild_pid))
        finish = [event for event in self._telemetry_events()
                  if event.get("status") == "wall_timed_out"]
        self.assertTrue(finish)
        self.assertIs(finish[-1]["qualified_stop_proven"], True)

    def test_declarative_executor_idle_timeout_kills_tree_and_records_telemetry(self):
        program = "import time\nprint('START', flush=True)\ntime.sleep(120)\n"
        outcome = self._run(program, timeout_sec=5.0, idle_timeout_sec=0.4)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["error_code"], "executor_idle_timeout")
        self.assertIs(outcome["killed_tree"], True)
        self.assertIs(outcome["qualified_stop_proven"], True)
        self.assertEqual(outcome["stall_reason"], "output_idle_exceeded")
        finish = [event for event in self._telemetry_events()
                  if event.get("status") == "idle_stalled"]
        self.assertTrue(finish)

    def test_launch_keeps_active_telemetry_when_proc_remains_alive(self):
        watched = (self.root / "o.txt", self.root / "e.txt", self.root / "r.txt")
        with mock.patch.object(mobile_task_executor, "_spawn", return_value=_StuckProc()), \
                mock.patch.object(mobile_task_executor, "_wait_reason", return_value="timeout"), \
                mock.patch.object(mobile_task_executor, "_stop_tree", return_value=(False, False)), \
                mock.patch.object(mobile_task_executor, "record_watched_start"), \
                mock.patch.object(mobile_task_executor, "record_watched_finish") as finish:
            packed = mobile_task_executor._launch(
                {}, ["x"], self.root, "p", None, time.monotonic(), 1.0, None, watched)
        finish.assert_not_called()
        self.assertIs(packed[5], False)
        self.assertIs(packed[6], False)

    def test_stop_tree_falls_back_to_proc_kill_when_terminate_tree_raises(self):
        proc = _KilledProc()
        with mock.patch.object(mobile_task_executor, "terminate_process_tree",
                               side_effect=OSError("boom")):
            killed, proven = mobile_task_executor._stop_tree(proc)
        self.assertTrue(proc.killed)
        self.assertEqual((killed, proven), (True, False))


class DispatchExecutionBlockTests(unittest.TestCase):
    def test_dispatch_execution_block_forwards_watchdog_fields(self):
        outcome = {"ok": True, "reply_text": "done", "stdout": "done", "stderr": "",
                   "stderr_excerpt": "", "exit_code": 0, "error_code": None,
                   "duration_ms": 12, "killed_tree": True,
                   "qualified_stop_proven": True, "stall_reason": "output_idle_exceeded"}
        dispatched = dispatch_command._execution_block(
            {"status": "dispatched", "capability": {}, "patterns": [], "outcome": outcome},
            {"role": "exec"})
        self.assertIs(dispatched["killed_tree"], True)
        self.assertIs(dispatched["qualified_stop_proven"], True)
        self.assertEqual(dispatched["stall_reason"], "output_idle_exceeded")
        unsupported = dispatch_command._execution_block(
            {"status": "non_interactive_unsupported", "capability": {}}, {"role": "exec"})
        self.assertIs(unsupported["killed_tree"], False)
        self.assertIs(unsupported["qualified_stop_proven"], False)
        self.assertIsNone(unsupported["stall_reason"])


class StaleReapTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "telemetry.json"

    def _sleeping(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(_kill_quietly, proc)
        return proc

    def _write(self, active: list) -> None:
        blob = {"schema": SCHEMA, "recent_events": [], "active": active}
        self.path.write_text(json.dumps(blob), encoding="utf-8")

    def _expired(self, run_id: str, pid: int, cwd="", **extra) -> dict:
        base = {"run_id": run_id, "pid": pid, "cwd": str(cwd), "started_at": time.time() - 60.0,
                "idle_timeout_sec": 1.0, "wall_timeout_sec": 1.0}
        return {**base, **extra}

    def _stored(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_reap_stale_active_processes_kills_expired_orphan_and_preserves_fresh(self):
        expired, fresh = self._sleeping(), self._sleeping()
        now = time.time()
        state = {"schema": SCHEMA, "recent_events": [], "active": [
            {"run_id": "old", "pid": expired.pid, "started_at": now - 60.0,
             "idle_timeout_sec": 1.0, "wall_timeout_sec": 1.0},
            {"run_id": "new", "pid": fresh.pid, "started_at": now,
             "idle_timeout_sec": 300.0, "wall_timeout_sec": 300.0},
        ]}
        self.path.write_text(json.dumps(state), encoding="utf-8")
        result = reap_stale_active_processes(telemetry_path=self.path, grace_sec=0.0)
        self.assertEqual(result["reaped_count"], 1)
        self.assertEqual(result["reaped_pids"], [expired.pid])
        self.assertEqual(result["still_active_count"], 1)
        self.assertTrue(_wait_dead(expired.pid))
        self.assertTrue(is_pid_alive(fresh.pid))
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([entry["run_id"] for entry in stored["active"]], ["new"])
        reaped = [event for event in stored["recent_events"]
                  if event.get("run_id") == "old"]
        self.assertEqual(reaped[-1]["status"], "stale_orphan_reaped")
        self.assertIs(reaped[-1]["qualified_stop_proven"], True)

    def test_reap_nonzero_taskkill_sets_qualified_stop_proven_false(self):
        self._write([self._expired("t1", 55555, process_create_time_ns=12345)])
        alive = mock.patch.object(watchdog_runtime_telemetry, "is_pid_alive",
                                  side_effect=[True, True, False, False])
        with alive, \
                mock.patch.object(os, "name", "nt"), \
                mock.patch.object(watchdog_runtime_telemetry, "_pid_create_time_ns",
                                  return_value=12345), \
                mock.patch.object(watchdog_runtime_telemetry.subprocess, "run",
                                  return_value=SimpleNamespace(returncode=1)) as runner:
            result = reap_stale_active_processes(telemetry_path=self.path, grace_sec=0.0)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][0], "taskkill")
        self.assertEqual(result["reaped_count"], 1)
        event = self._stored()["recent_events"][-1]
        self.assertEqual(event["status"], "stale_orphan_reaped")
        self.assertIs(event["qualified_stop_proven"], False)

    def test_reap_filters_by_project_root_and_skips_reused_pid(self):
        my, other = self.path.parent / "my", self.path.parent / "other"
        for folder in (my, other):
            folder.mkdir()
        self._write([self._expired("other_alive", 40001, other),
                     self._expired("other_dead", 40002, other),
                     self._expired("mine", 40003, my, process_create_time_ns=1000)])
        with mock.patch.object(watchdog_runtime_telemetry, "is_pid_alive",
                               side_effect=[True, False, True]), \
                mock.patch.object(watchdog_runtime_telemetry, "_pid_create_time_ns",
                                  return_value=9999), \
                mock.patch.object(watchdog_runtime_telemetry, "_kill_orphan") as killer:
            result = reap_stale_active_processes(
                telemetry_path=self.path, grace_sec=0.0, project_root=my)
        killer.assert_not_called()
        stored = self._stored()
        self.assertEqual([entry["run_id"] for entry in stored["active"]],
                         ["other_alive", "other_dead"])
        event = stored["recent_events"][-1]
        self.assertEqual(event["status"], "pid_reused_skipped")
        self.assertIs(event["qualified_stop_proven"], False)
        self.assertEqual(event["stall_reason"], "pid_identity_mismatch")
        self.assertEqual(result["reaped_count"], 0)


class _FakeServer:
    def __init__(self):
        self._state = {"snapshot_options": {}}
        self.coop_state = {"cursor_buffer": EventCursorBuffer(), "version": 0,
                           "changed": threading.Condition()}


class DashboardOrphanReapTests(unittest.TestCase):
    def test_dashboard_auto_gc_cycle_triggers_orphan_reap_and_publishes_sse(self):
        server = _FakeServer()
        reap = {"reaped_count": 1, "reaped_pids": [99999], "still_active_count": 0}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(dashboard_server, "reap_stale_active_processes",
                                  return_value=dict(reap)) as reaper, \
                mock.patch.object(dashboard_server, "maybe_auto_gc_on_terminal",
                                  return_value={"triggered": False, "reason": "disabled"}):
            _auto_gc_cycle(server, Path(tmp))
        reaper.assert_called_once_with(project_root=Path(tmp))
        events = server.coop_state["cursor_buffer"].wait_for_after(0, timeout=0.2)
        orphan = [event for event in events
                  if event["event_type"] == "watchdog_orphan_reap"]
        self.assertTrue(orphan)
        self.assertEqual(orphan[-1]["payload"]["reaped_pids"], [99999])


if __name__ == "__main__":
    unittest.main()
