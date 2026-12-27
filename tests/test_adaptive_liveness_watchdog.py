"""Adaptive liveness watchdog: process-tree probe, wall-vs-idle semantics, default idle."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_command
from synodx.orchestration.mobile import mobile_task_executor
from synodx.telemetry.watchdog import headless_subprocess_watchdog as hdw
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import is_pid_alive

TELEMETRY_ENV = "SYNODX_WATCHDOG_TELEMETRY_PATH"
BUSY = (
    "import sys, time\n"
    "end = time.monotonic() + float(sys.argv[1])\n"
    "total = 0\n"
    "while time.monotonic() < end:\n"
    "    for i in range(20000):\n"
    "        total += i\n"
    "print('BUSY_DONE')\n")
_BURN = "import time\nend = time.monotonic() + 8\nwhile time.monotonic() < end:\n    pass\n"
IGNORING_TREE = (
    "import signal, subprocess, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(120)\n")
QUIET_PARENT = (
    "import subprocess, sys, time\n"
    f"kid = subprocess.Popen([sys.executable, '-c', {_BURN!r}])\n"
    "print('READY', flush=True)\n"
    "time.sleep(30)\n")


def _wait_dead(pid: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


def _kill_tree(proc) -> None:
    try:
        hdw.terminate_process_tree(proc, graceful_sec=0.0)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.stdout is not None:
        proc.stdout.close()


def _spawn(program: str) -> subprocess.Popen:
    flags = ({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
             if os.name == "nt" else {"start_new_session": True})
    return subprocess.Popen([sys.executable, "-c", program], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **flags)


class _LivenessCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {TELEMETRY_ENV: str(self.root / "telemetry.json")})
        patcher.start()
        self.addCleanup(patcher.stop)


class ProcessTreeLivenessTests(_LivenessCase):
    def test_terminate_process_tree_graceful_and_forceful_escalation(self):
        clean = _spawn("import time; time.sleep(60)")
        self.addCleanup(_kill_tree, clean)
        calls, real_run = [], hdw.subprocess.run
        signals, real_killpg = [], hdw.os.killpg if os.name != "nt" else None

        def record_run(*args, **kwargs):
            calls.append(list(args[0]))
            return real_run(*args, **kwargs)

        def record_killpg(pid, sig):
            signals.append(sig)
            return real_killpg(pid, sig)

        if os.name == "nt":
            with mock.patch.object(hdw.subprocess, "run", side_effect=record_run):
                self.assertEqual(hdw.terminate_process_tree(clean, graceful_sec=0.5),
                                 (True, True))
            self.assertEqual(calls[0][0], "taskkill")
            self.assertNotIn("/F", calls[0])
        else:
            with mock.patch.object(hdw.os, "killpg", side_effect=record_killpg):
                self.assertEqual(hdw.terminate_process_tree(clean, graceful_sec=0.5),
                                 (True, True))
            self.assertEqual(signals[0], signal.SIGTERM)

        parent = _spawn(IGNORING_TREE)
        self.addCleanup(_kill_tree, parent)
        grandchild = int(parent.stdout.readline().split()[0])
        self.assertEqual(hdw.terminate_process_tree(parent, graceful_sec=0.5), (True, True))
        self.assertTrue(_wait_dead(parent.pid))
        self.assertTrue(_wait_dead(grandchild))

    def test_terminate_process_tree_posix_escalates_sigkill_when_descendant_survives_sigterm(self):
        proc = mock.Mock(pid=4242)
        proc.poll.side_effect = [None, 0, 0]
        proc.wait.return_value = 0
        signals, killed = [], []
        kill_sig = getattr(signal, "SIGKILL", 9)

        def killpg(pid, sig):
            signals.append((pid, sig))
            if killed or sig == kill_sig:
                killed.append(sig)
                raise ProcessLookupError

        with mock.patch.object(hdw.os, "name", "posix"), \
                mock.patch.object(hdw.os, "killpg", side_effect=killpg, create=True), \
                mock.patch.object(hdw.signal, "SIGKILL", kill_sig, create=True):
            self.assertEqual(hdw.terminate_process_tree(proc, graceful_sec=0.2), (True, True))
        self.assertEqual([sig for _, sig in signals], [signal.SIGTERM, 0, kill_sig, 0])

    def test_terminate_process_tree_posix_unproven_when_group_survives_sigkill(self):
        proc = mock.Mock(pid=4343)
        proc.poll.return_value = None
        proc.wait.return_value = 0
        kill_sig = getattr(signal, "SIGKILL", 9)
        signals = []

        def killpg(pid, sig):
            signals.append(sig)  # never raises: group never clears
            if sig == kill_sig:
                proc.poll.return_value = 0

        with mock.patch.object(hdw.os, "name", "posix"), \
                mock.patch.object(hdw.os, "killpg", side_effect=killpg, create=True), \
                mock.patch.object(hdw.signal, "SIGKILL", kill_sig, create=True):
            self.assertEqual(hdw.terminate_process_tree(proc, graceful_sec=0.1), (True, False))
        self.assertIn(kill_sig, signals)
        self.assertIn(0, signals)

    def test_sample_process_tree_activity_aggregates_descendant_cpu(self):
        parent = _spawn(QUIET_PARENT)
        self.addCleanup(_kill_tree, parent)
        self.assertEqual(parent.stdout.readline().strip().decode(), "READY")
        first = hdw.sample_process_tree_activity(parent.pid)
        time.sleep(0.25)
        second = hdw.sample_process_tree_activity(parent.pid)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertGreater(second[0], first[0])


class WatchdogWallVersusIdleTests(_LivenessCase):
    def test_watched_subprocess_classifies_wall_timeout_while_active_vs_idle_stalled(self):
        busy = hdw.run_watched_headless_subprocess(
            argv=[sys.executable, "-c", BUSY, "3"], liveness_mode="process_activity",
            idle_timeout_sec=0.5, wall_timeout_sec=0.8, poll_interval_sec=0.05)
        self.assertEqual(busy["status"], "wall_timed_out")
        self.assertEqual(busy["stall_reason"], "wall_timeout_while_active")
        self.assertIs(busy["was_active_at_timeout"], True)
        sleeping = hdw.run_watched_headless_subprocess(
            argv=[sys.executable, "-c", "import time; time.sleep(60)"],
            liveness_mode="process_activity", idle_timeout_sec=0.4,
            wall_timeout_sec=5.0, poll_interval_sec=0.05)
        self.assertEqual(sleeping["status"], "idle_stalled")
        self.assertIs(sleeping["was_active_at_timeout"], False)


class ExecutorAdaptiveLivenessTests(_LivenessCase):
    def test_declarative_executor_process_activity_keeps_silent_busy_child_alive(self):
        outcome = run_declarative_executor(
            {"pool": "p", "argv_template": [sys.executable, "-c", BUSY, "0.85"],
             "timeout_sec": 4.0, "idle_timeout_sec": 0.35,
             "liveness_mode": "process_activity"}, "prompt", self.root)
        self.assertIs(outcome["ok"], True)
        self.assertEqual(outcome["reply_text"], "BUSY_DONE")

    def test_declarative_executor_wall_timeout_while_active_and_dispatch_block(self):
        executor = {"pool": "p", "argv_template": [sys.executable, "-c", BUSY, "3"],
                    "timeout_sec": 0.8, "idle_timeout_sec": 0.5,
                    "graceful_stop_sec": 0.2, "liveness_mode": "process_activity"}
        outcome = run_declarative_executor(executor, "prompt", self.root)
        self.assertEqual(outcome["error_code"], "executor_timeout")
        self.assertEqual(outcome["stall_reason"], "wall_timeout_while_active")
        self.assertIs(outcome["was_active_at_timeout"], True)
        self.assertIs(outcome["killed_tree"], True)
        block = dispatch_command._execution_block(
            {"status": "dispatched", "capability": {}, "patterns": [], "outcome": outcome},
            {"role": "exec"})
        self.assertEqual(block["liveness_mode"], "process_activity")
        self.assertIs(block["was_active_at_timeout"], True)
        self.assertIsNotNone(block["last_activity_age_sec"])

    def test_declarative_executor_wall_only_ignores_idle_timeout(self):
        executor = {"pool": "p", "argv_template": [sys.executable, "-c", "import time; time.sleep(1.0)"],
                    "timeout_sec": 0.7, "idle_timeout_sec": 0.2,
                    "graceful_stop_sec": 0.1, "liveness_mode": "wall_only"}
        outcome = run_declarative_executor(executor, "prompt", self.root)
        self.assertEqual(outcome["error_code"], "executor_timeout")
        self.assertEqual(outcome["stall_reason"], "wall_timeout_exceeded")
        self.assertIs(outcome["was_active_at_timeout"], False)

    def test_declarative_executor_telemetry_records_wall_timeout_while_active(self):
        executor = {"pool": "p", "argv_template": [sys.executable, "-c", BUSY, "3"],
                    "timeout_sec": 0.8, "idle_timeout_sec": 0.5,
                    "graceful_stop_sec": 0.2, "liveness_mode": "process_activity"}
        outcome = run_declarative_executor(executor, "prompt", self.root)
        self.assertEqual(outcome["stall_reason"], "wall_timeout_while_active")
        state = json.loads((self.root / "telemetry.json").read_text(encoding="utf-8"))
        self.assertEqual(state["recent_events"][-1]["stall_reason"], "wall_timeout_while_active")

    def test_declarative_executor_arms_default_idle_for_long_wall_timeout(self):
        captured = {}

        def fake_launch(executor, argv, root, prompt, cancel, started, timeout, idle, watched):
            captured["idle"] = idle
            captured["mode"] = executor.get("liveness_mode")
            return ("exited", 0, "OK", "", 5, False, True, None,
                    "process_activity", False, None)

        with mock.patch.object(mobile_task_executor, "_launch", side_effect=fake_launch):
            outcome = run_declarative_executor(
                {"pool": "p", "argv_template": ["x"], "timeout_sec": 180},
                "prompt", self.root)
        self.assertEqual(captured["idle"], 120.0)
        self.assertEqual(captured["mode"], "process_activity")
        self.assertIs(outcome["ok"], True)


if __name__ == "__main__":
    unittest.main()
