"""WP-1 auto loop: empty terminal dirs, orphan worktrees, dispatch and dashboard sweeps."""

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard import dashboard_server
from synodx.interfaces.cli import dispatch_command
from synodx.policy.config import layered_config_manager
from synodx.telemetry.gc import runtime_gc_executor as executor
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server, serve_dashboard, start_periodic_auto_gc
from synodx.telemetry.gc.runtime_gc_admission import verify_archive_and_backup
from synodx.telemetry.gc.runtime_gc_executor import RuntimeGcExecutionError, _git_worktree_remove, apply_runtime_gc, maybe_auto_gc_on_terminal, plan_runtime_gc

NOW = time.time() + 3600
SKIP = {"require_archive_verification": False, "backup_mode": "local_only_exception",
        "local_only_reason": "wp-1 auto loop"}
AUTH = {"authorized": True}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _terminal_request(root: Path) -> None:
    _write(root / "coordination" / "requests" / "req-1" / "result.md",
           "状态: 已接收并快进合入 2026-01-01T00:00:00Z\n")


def _empty_terminal(root: Path) -> Path:
    _terminal_request(root)
    target = root / "coordination" / ".runtime" / "req-1"
    target.mkdir(parents=True)
    return target


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", check=True)


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    _git(root, "config", "user.email", "wp1@example.com")
    _git(root, "config", "user.name", "WP1")
    _write(root / ".gitignore", "coordination/\n")
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-m", "init")


def _global_config(root: Path, policy: dict) -> None:
    _write(root / "global.json",
           json.dumps({"schema": "user-global-config/1", "runtime_gc_policy": policy}))


def _load(root: Path) -> dict:
    return layered_config_manager.load_effective_config(
        root, global_config_path=Path(root) / "global.json")


def _plan(root: Path, **policy) -> dict:
    return plan_runtime_gc(root, policy={**policy}, now_ts=NOW)


def _apply(root: Path, plan: dict) -> dict:
    return apply_runtime_gc(root, plan, expected_plan_digest=plan["plan_digest"],
                            authorization=AUTH, now_ts=NOW)


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)


class EmptyTerminalDirTests(_TmpCase):
    def test_local_only_exception_cleans_empty_directory(self):
        target = _empty_terminal(self.root)
        plan = _plan(self.root, enabled=True, **SKIP)
        self.assertEqual(verify_archive_and_backup(self.root, plan["targets"][0], plan["policy"]),
                         (True, "archive_skipped_local_only_exception"))
        receipt = _apply(self.root, plan)
        self.assertEqual((receipt["deleted_count"], receipt["results"][0]["reason"]),
                         (1, "deleted"))
        self.assertFalse(target.exists())

    def test_missing_reason_or_default_archive_still_refused(self):
        _empty_terminal(self.root)
        spec = _plan(self.root, enabled=True, **SKIP)["targets"][0]
        self.assertEqual(verify_archive_and_backup(
            self.root, spec, {"require_archive_verification": False,
                              "backup_mode": "local_only_exception"}),
            (False, "local_only_reason_missing"))
        self.assertEqual(verify_archive_and_backup(
            self.root, spec, {"require_archive_verification": True,
                              "backup_mode": "local_only_exception",
                              "local_only_reason": "kept"}),
            (False, "archive_verification_failed"))


class OrphanWorktreeTests(_TmpCase):
    def setUp(self):
        super().setUp()
        _init_repo(self.root)

    def test_unregistered_orphan_dir_is_plainly_removed(self):
        orphan = self.root / "coordination" / ".runtime" / "worktrees" / "old-orphan"
        orphan.mkdir(parents=True)
        plan = _plan(self.root, enabled=True, allow_unlinked_runtime_dirs=True, **SKIP)
        self.assertIn("worktrees/old-orphan",
                      {item["entry_id"] for item in plan["targets"]})
        receipt = _apply(self.root, plan)
        self.assertEqual((receipt["deleted_count"], receipt["results"][0]["reason"]),
                         (1, "orphan_worktree_dir_removed"))
        self.assertFalse(orphan.exists())

    def test_registered_worktree_remove_failure_fails_closed(self):
        base = self.root / "coordination" / ".runtime" / "worktrees"
        base.mkdir(parents=True)
        live, stripped = base / "wt-live", base / "wt-stripped"
        _git(self.root, "worktree", "add", "-b", "wt-live", str(live), "HEAD")
        _git(self.root, "worktree", "add", "-b", "wt-stripped", str(stripped), "HEAD")
        (stripped / ".git").unlink()
        real_run = subprocess.run

        def failing(cmd, *args, **kwargs):
            if "worktree" in cmd and "remove" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "boom")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(executor.subprocess, "run", failing):
            for path in (live, stripped):
                self.assertEqual(_git_worktree_remove(self.root, path),
                                 (False, "git_worktree_remove_failed"))
        self.assertTrue(live.is_dir())


class AutoGcExecutorTests(_TmpCase):
    def test_no_candidates_writes_no_receipt(self):
        _terminal_request(self.root)
        result = maybe_auto_gc_on_terminal(
            self.root, policy={"enabled": True, "auto_gc_on_terminal": True, **SKIP},
            now_ts=NOW)
        self.assertEqual((result["triggered"], result["reason"], result["receipt"]),
                         (False, "no_reclaimable_targets", None))
        self.assertFalse((self.root / "coordination" / ".runtime" / "gc-receipts").exists())

    def test_candidates_persist_auto_gc_receipt(self):
        target = _empty_terminal(self.root)
        result = maybe_auto_gc_on_terminal(
            self.root, policy={"enabled": True, "auto_gc_on_terminal": True, **SKIP},
            now_ts=NOW)
        self.assertTrue(result["triggered"])
        path = (self.root / "coordination" / ".runtime" / "gc-receipts"
                / f"auto-gc-{result['plan']['plan_id']}.json")
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((stored["plan_digest"], stored["deleted_count"]),
                         (result["plan"]["plan_digest"], 1))
        self.assertFalse(target.exists())


class DispatchAutoGcTests(_TmpCase):
    def test_disabled_config_returns_auto_gc_disabled(self):
        with mock.patch.object(dispatch_command, "load_effective_config", _load):
            result = dispatch_command._maybe_auto_gc(self.root)
        self.assertEqual((result["triggered"], result["reason"]), (False, "auto_gc_disabled"))

    def test_enabled_project_config_cleans_terminal_entry(self):
        target = _empty_terminal(self.root)
        _global_config(self.root, {"enabled": True, "auto_gc_on_terminal": True, **SKIP})
        with mock.patch.object(dispatch_command, "load_effective_config", _load):
            result = dispatch_command._maybe_auto_gc(self.root)
        self.assertEqual((result["triggered"], result["reason"], result["deleted_count"]),
                         (True, "auto_gc_applied", 1))
        self.assertTrue(Path(result["receipt_path"]).is_file())
        self.assertFalse(target.exists())

    def test_injected_error_is_reported_not_raised(self):
        with mock.patch.object(dispatch_command, "load_effective_config", _load), \
                mock.patch.object(dispatch_command, "maybe_auto_gc_on_terminal",
                                  side_effect=RuntimeGcExecutionError("gc_boom")):
            result = dispatch_command._maybe_auto_gc(self.root)
        self.assertEqual((result["triggered"], result["reason"]),
                         (False, "auto_gc_error:gc_boom"))

    def test_no_candidates_returns_no_receipt_path(self):
        _terminal_request(self.root)
        _global_config(self.root, {"enabled": True, "auto_gc_on_terminal": True, **SKIP})
        with mock.patch.object(dispatch_command, "load_effective_config", _load):
            result = dispatch_command._maybe_auto_gc(self.root)
        self.assertEqual((result["triggered"], result["receipt_path"]), (False, None))


class DashboardAutoGcTests(_TmpCase):
    def setUp(self):
        super().setUp()
        self.target = _empty_terminal(self.root)
        _global_config(self.root, {"enabled": True, "auto_gc_on_terminal": True, **SKIP})
        self.server, _token = make_dashboard_server(
            self.root, 0, global_config_path=self.root / "global.json")
        self.addCleanup(self.server.server_close)

    def _wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_periodic_sweep_publishes_event_and_stops_cleanly(self):
        stop = start_periodic_auto_gc(self.server, self.root, interval_sec=0.05)
        last = lambda: self.server._state.get("last_auto_gc", {})
        self.assertTrue(self._wait(lambda: last().get("triggered") is True))
        self.assertFalse(self.target.exists())
        events = self.server.coop_state["cursor_buffer"].wait_for_after(0, timeout=0.1)
        self.assertIn("runtime_auto_gc", {item["event_type"] for item in events})
        stop.set()
        self.assertTrue(self._wait(lambda: not any(
            t.name == "coop-auto-gc" and t.is_alive() for t in threading.enumerate())))

    def test_serve_dashboard_joins_auto_gc_thread(self):
        captured = {}

        def fake_serve(server):
            captured["server"] = server
            time.sleep(0.1)

        with mock.patch.object(dashboard_server._DashboardServer,
                               "serve_forever", fake_serve), \
                mock.patch("builtins.print"):
            serve_dashboard(self.root, 0, registry_path=self.root / "registry.json",
                            auto_gc_interval_sec=0.05,
                            global_config_path=self.root / "global.json")
        self.assertFalse(captured["server"]._auto_gc_thread.is_alive())

    def test_serve_dashboard_waits_for_slow_sweep_over_2s_before_returning(self):
        sweep_started, release_sweep, sweep_finished, server_ready = (
            threading.Event(), threading.Event(), threading.Event(),
            threading.Event())
        self.addCleanup(release_sweep.set)

        def slow_sweep(_server, _root):
            sweep_started.set()
            release_sweep.wait(10.0)
            sweep_finished.set()
            return {"triggered": False, "reason": "slow_sweep_fixture"}

        real_serve = dashboard_server._DashboardServer.serve_forever
        captured = {}

        def fast_serve(server):
            captured["server"] = server
            server_ready.set()
            real_serve(server, poll_interval=0.01)

        def drive_shutdown():
            server_ready.wait(5.0)
            started = sweep_started.wait(5.0)
            if started:
                timer = threading.Timer(2.15, release_sweep.set)
                timer.daemon = True
                timer.start()
            try:
                captured.get("server").shutdown()
            finally:
                if not started:
                    release_sweep.set()

        threading.Thread(target=drive_shutdown, daemon=True).start()
        started_at = time.monotonic()
        with mock.patch.object(dashboard_server, "_auto_gc_cycle", slow_sweep), \
                mock.patch.object(dashboard_server._DashboardServer, "serve_forever", fast_serve), \
                mock.patch("builtins.print"):
            serve_dashboard(self.root, 0, registry_path=self.root / "registry.json",
                            auto_gc_interval_sec=0.05,
                            global_config_path=self.root / "global.json")
        elapsed = time.monotonic() - started_at
        self.assertTrue(sweep_finished.is_set())
        self.assertGreaterEqual(elapsed, 2.1)
        self.assertFalse(captured["server"]._auto_gc_thread.is_alive())

    def test_periodic_sweep_uses_snapshot_config_paths(self):
        _global_config(self.root, {"enabled": False})
        custom = self.root / "custom-global-config.json"
        _write(custom, json.dumps({"schema": "user-global-config/1",
                                   "runtime_gc_policy": {"enabled": True,
                                                         "auto_gc_on_terminal": True, **SKIP}}))
        server, _token = make_dashboard_server(
            self.root, 0, global_config_path=custom)
        self.addCleanup(server.server_close)
        stop = start_periodic_auto_gc(server, self.root, interval_sec=0.05)
        try:
            self.assertTrue(self._wait(
                lambda: server._state.get("last_auto_gc", {}).get("triggered") is True))
        finally:
            stop.set()
        self.assertFalse(self.target.exists())

    def test_periodic_error_publishes_event(self):
        with mock.patch.object(dashboard_server, "_auto_gc_cycle",
                               side_effect=RuntimeError("boom")):
            stop = start_periodic_auto_gc(self.server, self.root, interval_sec=0.05)
            try:
                events = self.server.coop_state["cursor_buffer"].wait_for_after(
                    0, timeout=2.0)
            finally:
                stop.set()
        failures = [e for e in events if e["event_type"] == "runtime_auto_gc"]
        self.assertTrue(failures)
        payload = failures[-1]["payload"]
        self.assertEqual((payload["triggered"], payload["reason"]),
                         (False, "auto_gc_error:RuntimeError"))
        self.assertIn("boom", payload["error"])
