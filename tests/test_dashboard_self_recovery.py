"""Unit and subprocess tests for dashboard code-drift self-recovery."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard.dashboard_self_recovery import (
    CHILD_ENV_VAR,
    SELF_RECOVERY_RESTART_EXIT_CODE,
    CodeDriftWatcher,
    attach_self_recovery_watcher,
    capture_code_fingerprint,
    maybe_trigger_self_recovery_on_error,
    run_dashboard_supervisor,
)
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.config.layered_config_manager import LayeredConfigError


class DashboardSelfRecoveryTests(unittest.TestCase):
    def test_capture_code_fingerprint_detects_edit_add_delete_and_ignores_pycache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "sample.py"
            mod.write_text("VALUE = 1\n", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "dashboard_static").mkdir()

            fp1 = capture_code_fingerprint(root)
            self.assertEqual(fp1[0], 1)

            # Ignored directories must not trigger drift.
            (root / "__pycache__" / "sample.pyc").write_bytes(b"abc")
            (root / "dashboard_static" / "ignored.py").write_text("X = 1\n", encoding="utf-8")
            self.assertEqual(capture_code_fingerprint(root), fp1)

            # Editing a tracked .py file changes fingerprint.
            mod.write_text("VALUE = 200\n", encoding="utf-8")
            fp2 = capture_code_fingerprint(root)
            self.assertNotEqual(fp2, fp1)

            # Adding and deleting a .py file changes count & digest.
            extra = root / "extra.py"
            extra.write_text("Y = 1\n", encoding="utf-8")
            fp3 = capture_code_fingerprint(root)
            self.assertEqual(fp3[0], 2)
            self.assertNotEqual(fp3, fp2)

            extra.unlink()
            fp4 = capture_code_fingerprint(root)
            self.assertEqual(fp4[0], 1)
            self.assertNotEqual(fp4, fp3)

    def test_code_drift_watcher_triggers_once_after_settle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "cfg.py"
            mod.write_text("A = 1\n", encoding="utf-8")
            triggered: list[str] = []
            done = threading.Event()

            def _on_drift(reason: str) -> None:
                triggered.append(reason)
                done.set()

            watcher = CodeDriftWatcher(
                _on_drift, watch_root=root, poll_interval_sec=0.05, settle_sec=0.05,
            )
            watcher.start()
            try:
                mod.write_text("A = 12345\n", encoding="utf-8")
                self.assertTrue(done.wait(timeout=3.0))
                self.assertEqual(triggered, ["periodic_code_drift"])
                # Subsequent calls must be idempotent.
                self.assertFalse(watcher.trigger_if_drifted("second", wait_settle=False))
                self.assertEqual(len(triggered), 1)
            finally:
                watcher.stop()

    def test_error_hook_only_triggers_when_code_actually_drifted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "schema.py"
            mod.write_text("FIELDS = ('a',)\n", encoding="utf-8")

            shutdown_called = threading.Event()

            class _FakeServer:
                def __init__(self):
                    self.coop_state = {}

                def shutdown(self):
                    shutdown_called.set()

            server = _FakeServer()
            watcher = attach_self_recovery_watcher(
                server, watch_root=root, poll_interval_sec=60.0, settle_sec=0.0,
            )
            try:
                # Without code drift, config errors MUST remain fail-closed (no restart).
                err = LayeredConfigError("routine_package_review_policy_invalid")
                self.assertFalse(maybe_trigger_self_recovery_on_error(server, err))
                self.assertFalse(server.coop_state.get("self_recovery_restart", False))
                self.assertFalse(shutdown_called.is_set())

                # After code changes on disk, non-config errors still do not trigger reactive hook.
                mod.write_text("FIELDS = ('a', 'b')\n", encoding="utf-8")
                self.assertFalse(maybe_trigger_self_recovery_on_error(server, ValueError("not_found")))
                self.assertFalse(shutdown_called.is_set())

                # Config schema error with code drift immediately triggers self-recovery.
                self.assertTrue(maybe_trigger_self_recovery_on_error(server, err))
                self.assertTrue(server.coop_state.get("self_recovery_restart"))
                self.assertTrue(shutdown_called.wait(timeout=2.0))
            finally:
                watcher.stop()

    def test_supervisor_restarts_on_exit_75_and_stops_on_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counter = root / "runs.txt"
            script = root / "worker.py"
            script.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                f"p = Path({str(counter)!r})\n"
                "lines = p.read_text(encoding='utf-8').splitlines() if p.exists() else []\n"
                f"lines.append(os.environ.get({CHILD_ENV_VAR!r}, ''))\n"
                "p.write_text('\\n'.join(lines) + '\\n', encoding='utf-8')\n"
                f"sys.exit({SELF_RECOVERY_RESTART_EXIT_CODE} if len(lines) == 1 else 0)\n",
                encoding="utf-8",
            )
            code = run_dashboard_supervisor(
                [sys.executable, "-B", str(script)],
                max_restarts=3,
                window_sec=60.0,
                restart_backoff_sec=0.01,
            )
            self.assertEqual(code, 0)
            self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["1", "1"])

    def test_supervisor_circuit_breaker_and_crash_propagation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_script = root / "always_restart.py"
            loop_script.write_text(
                f"import sys; sys.exit({SELF_RECOVERY_RESTART_EXIT_CODE})\n",
                encoding="utf-8",
            )
            code = run_dashboard_supervisor(
                [sys.executable, "-B", str(loop_script)],
                max_restarts=2,
                window_sec=60.0,
                restart_backoff_sec=0.01,
            )
            self.assertEqual(code, 1)

            crash_script = root / "crash.py"
            crash_script.write_text("import sys; sys.exit(2)\n", encoding="utf-8")
            crash_code = run_dashboard_supervisor(
                [sys.executable, "-B", str(crash_script)],
                max_restarts=2,
                window_sec=60.0,
                restart_backoff_sec=0.01,
            )
            self.assertEqual(crash_code, 2)

    def test_live_server_returns_503_and_shuts_down_on_config_error_after_code_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            (proj / ".synodx").mkdir(parents=True)
            (proj / ".synodx" / "project-config.json").write_text(
                json.dumps({
                    "schema": "project-coop-config/1",
                    "project_id": "proj",
                    "mode": "observe",
                    "future_unknown_field": True,
                }),
                encoding="utf-8",
            )
            watch_dir = root / "pkg"
            watch_dir.mkdir()
            watched = watch_dir / "policy.py"
            watched.write_text("V = 1\n", encoding="utf-8")

            server, _token = make_dashboard_server(proj, 0, registry_path=root / "reg.json")
            watcher = attach_self_recovery_watcher(
                server, watch_root=watch_dir, poll_interval_sec=60.0, settle_sec=0.0,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/v1/snapshot"
                # Before code drift, unknown_config_field fails closed with 400 and does NOT shut down.
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(url, timeout=3.0)
                self.assertEqual(ctx_400.exception.code, 400)
                self.assertFalse(server.coop_state.get("self_recovery_restart", False))
                self.assertTrue(thread.is_alive())

                # After code drifts on disk, the same config error triggers 503 + graceful self-recovery shutdown.
                watched.write_text("V = 2\n", encoding="utf-8")
                with self.assertRaises(urllib.error.HTTPError) as ctx_503:
                    urllib.request.urlopen(url, timeout=3.0)
                self.assertEqual(ctx_503.exception.code, 503)
                body = json.loads(ctx_503.exception.read().decode("utf-8"))
                self.assertEqual(body["error"], "dashboard_reloading_for_code_update")
                thread.join(timeout=3.0)
                self.assertFalse(thread.is_alive())
                self.assertTrue(server.coop_state.get("self_recovery_restart"))
            finally:
                watcher.stop()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
