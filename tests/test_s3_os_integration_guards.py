"""S3 real OS integration tests: G-08-OS (real process tree kill) & G-09-OS (2-process lock race)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from synodx.telemetry.watchdog.headless_watchdog_helpers import terminate_process_tree
from synodx.telemetry.watchdog.watchdog_runtime_telemetry_helpers import is_pid_alive


class TestS3OsIntegrationGuards(unittest.TestCase):
    def test_g08_os_real_subprocess_and_grandchild_tree_kill(self) -> None:
        """G-08-OS: Real headless parent + grandchild OS process tree is cleanly terminated."""
        with tempfile.TemporaryDirectory(prefix="synodx-g08-os-") as td:
            pid_file = Path(td) / "grandchild.pid"
            child_script = (
                "import pathlib, subprocess, sys, time\n"
                f"pf = pathlib.Path({str(pid_file)!r})\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "pf.write_text(str(gc.pid), encoding='utf-8')\n"
                "time.sleep(60)\n"
            )
            kwargs = {"start_new_session": True} if sys.platform != "win32" else {}
            parent = subprocess.Popen(
                [sys.executable, "-c", child_script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not pid_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.is_file(), "grandchild did not start in time")
                grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
                self.assertTrue(is_pid_alive(parent.pid))
                self.assertTrue(is_pid_alive(grandchild_pid))

                killed, proven = terminate_process_tree(parent, graceful_sec=0.2)
                self.assertTrue(killed)
                self.assertTrue(proven)
                # Poll briefly for OS table flush
                end = time.monotonic() + 3.0
                while is_pid_alive(grandchild_pid) and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertFalse(is_pid_alive(parent.pid))
                self.assertFalse(is_pid_alive(grandchild_pid))
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_g09_os_two_real_processes_exclusive_write_lock_and_crash_recovery(self) -> None:
        """G-09-OS: Two real OS Python processes enforce exclusive write-claim lock and recover after crash."""
        with tempfile.TemporaryDirectory(prefix="synodx-g09-os-") as td:
            root = Path(td)
            ledger = root / ".runtime" / "handshakes" / "ledger.json"
            events_log = root / "race.jsonl"
            worker_code = (
                "import json, pathlib, sys, time\n"
                "from synodx.storage.ledgers.store_locked_json import locked_file\n"
                "ledger = pathlib.Path(sys.argv[1])\n"
                "log_p = pathlib.Path(sys.argv[2])\n"
                "wid = sys.argv[3]\n"
                "with locked_file(ledger, lock_error_factory=lambda: RuntimeError('lock_fail'), timeout_sec=10.0):\n"
                "    t0 = time.monotonic_ns()\n"
                "    time.sleep(0.15)\n"
                "    t1 = time.monotonic_ns()\n"
                "    with log_p.open('a', encoding='utf-8') as f:\n"
                "        f.write(json.dumps({'wid': wid, 'start': t0, 'end': t1}) + '\\n')\n"
            )
            p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(ledger), str(events_log), "proc-1"])
            p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(ledger), str(events_log), "proc-2"])
            self.assertEqual(p1.wait(timeout=15), 0)
            self.assertEqual(p2.wait(timeout=15), 0)
            rows = [json.loads(line) for line in events_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 2)
            rows.sort(key=lambda r: r["start"])
            # Strict OS-level mutual exclusion: first process finished before second entered!
            self.assertLessEqual(rows[0]["end"], rows[1]["start"])

            # Crash recovery: kill a holder abruptly, then verify a subsequent process immediately acquires the lock!
            crash_code = (
                "import pathlib, sys, time\n"
                "from synodx.storage.ledgers.store_locked_json import locked_file\n"
                "ledger = pathlib.Path(sys.argv[1])\n"
                "ready = pathlib.Path(sys.argv[2])\n"
                "with locked_file(ledger, lock_error_factory=lambda: RuntimeError('lock_fail'), timeout_sec=5.0):\n"
                "    ready.write_text('held', encoding='utf-8')\n"
                "    time.sleep(30)\n"
            )
            ready_file = root / "holder.ready"
            holder = subprocess.Popen([sys.executable, "-c", crash_code, str(ledger), str(ready_file)])
            deadline = time.monotonic() + 10.0
            while not ready_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_file.is_file())
            holder.kill()
            holder.wait(timeout=5)
            p3 = subprocess.Popen([sys.executable, "-c", worker_code, str(ledger), str(events_log), "proc-recovered"])
            self.assertEqual(p3.wait(timeout=15), 0)


if __name__ == "__main__":
    unittest.main()
