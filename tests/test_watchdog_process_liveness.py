import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.telemetry.watchdog.headless_subprocess_watchdog import WatchdogConfigError, run_watched_headless_subprocess

# Silent on stdout/stderr for ~1.5s while burning CPU and rewriting a file.
BUSY_PROGRAM = (
    "import pathlib,sys,time\n"
    "deadline=time.monotonic()+1.5\n"
    "target=pathlib.Path(sys.argv[1])\n"
    "total=0\n"
    "while time.monotonic()<deadline:\n"
    "    for i in range(30000): total+=i\n"
    "    target.write_bytes(b'x'*4096)\n"
)


class WatchdogProcessLivenessTests(unittest.TestCase):
    def test_silent_busy_process_completes_for_activity_and_wall_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = [sys.executable, "-c", BUSY_PROGRAM, str(Path(tmp) / "sink.bin")]
            for mode in ("process_activity", "wall_only"):
                with self.subTest(mode=mode):
                    outcome = run_watched_headless_subprocess(
                        argv=argv, liveness_mode=mode, idle_timeout_sec=0.5,
                        wall_timeout_sec=20.0, poll_interval_sec=0.05,
                    )
                    self.assertEqual(outcome["status"], "completed")
                    self.assertEqual(outcome["returncode"], 0)
                    self.assertEqual(outcome["stdout_bytes"], b"")
            stalled = run_watched_headless_subprocess(
                argv=argv, liveness_mode="stdout_stream", idle_timeout_sec=0.5,
                wall_timeout_sec=20.0, poll_interval_sec=0.05,
            )
            self.assertEqual(stalled["status"], "idle_stalled")
            self.assertEqual(stalled["stall_reason"], "stdout_silent")
            self.assertLess(stalled["elapsed_sec"], 1.4)
            self.assertIs(stalled["killed_tree"], True)
            self.assertIs(stalled["qualified_stop_proven"], True)

    def test_hung_sleep_process_stalls_under_process_activity(self):
        outcome = run_watched_headless_subprocess(
            argv=[sys.executable, "-c", "import time; time.sleep(60)"],
            liveness_mode="process_activity", idle_timeout_sec=0.5,
            wall_timeout_sec=20.0, poll_interval_sec=0.05,
        )
        self.assertEqual(outcome["status"], "idle_stalled")
        self.assertEqual(outcome["stall_reason"], "stdout_and_process_inactive")
        self.assertEqual(outcome["liveness_mode"], "process_activity")
        self.assertLess(outcome["elapsed_sec"], 10.0)
        self.assertIs(outcome["killed_tree"], True)
        self.assertIs(outcome["qualified_stop_proven"], True)

    def test_activity_probe_unavailable_stalls_as_idle(self):
        with patch("synodx.telemetry.watchdog.headless_subprocess_watchdog._sample_process_activity",
                   return_value=None):
            outcome = run_watched_headless_subprocess(
                argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                liveness_mode="process_activity", idle_timeout_sec=0.5,
                wall_timeout_sec=20.0, poll_interval_sec=0.05,
            )
        self.assertEqual(outcome["status"], "idle_stalled")
        self.assertEqual(outcome["activity_probe_status"], "unavailable")
        self.assertEqual(outcome["stall_reason"], "activity_probe_unavailable")
        self.assertIs(outcome["killed_tree"], True)

    def test_invalid_liveness_mode_raises_watchdog_config_error(self):
        argv = [sys.executable, "-c", "pass"]
        for mode in (None, "", "STDOUT_STREAM", "stdout", 1, True):
            with self.subTest(mode=mode), self.assertRaises(WatchdogConfigError) as caught:
                run_watched_headless_subprocess(argv=argv, liveness_mode=mode)
            self.assertEqual(caught.exception.code, "invalid_liveness_mode")

    def test_watched_exec_cli_parses_and_forwards_liveness_mode(self):
        from synodx.interfaces.cli import cli, cli_commands

        parser = cli.parser()
        parsed = parser.parse_args(
            ["watched-exec", "--liveness-mode", "process_activity",
             "--idle-timeout", "1.5", "echo", "hello"])
        self.assertEqual(parsed.command, "watched-exec")
        self.assertEqual(parsed.liveness_mode, "process_activity")
        self.assertEqual(parsed.idle_timeout, 1.5)
        self.assertEqual(parsed.wall_timeout, 300.0)
        self.assertEqual(parsed.cmd, ["echo", "hello"])
        self.assertEqual(
            parser.parse_args(["watched-exec", "echo"]).liveness_mode, "stdout_stream")

        captured = {}

        def fake_run(command, **kwargs):
            captured["command"] = list(command)
            captured.update(kwargs)
            return {"status": "completed", "returncode": 0, "stdout_bytes": b"",
                    "stderr_bytes": b"", "elapsed_sec": 0.0, "killed_tree": False,
                    "reaped_after_artifact": False, "qualified_stop_proven": True,
                    "argv": list(command), "scratch_cwd": None,
                    "liveness_mode": kwargs.get("liveness_mode"), "stall_reason": None}

        with patch.object(cli_commands, "run_watched_headless_subprocess", fake_run), \
                patch.object(cli_commands, "_emit_json", lambda *a, **k: None):
            self.assertEqual(cli_commands.execute_product_subcommand(parsed), 0)
        self.assertEqual(captured["command"], ["echo", "hello"])
        self.assertEqual(captured["liveness_mode"], "process_activity")
        self.assertEqual(captured["idle_timeout_sec"], 1.5)

        with unittest.mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["watched-exec", "--liveness-mode", "bogus", "echo"])


if __name__ == "__main__":
    unittest.main()
