"""Slice TB-1 tests: atomic parallel multi-WP ephemeral worktree wave integrator."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from hashlib import sha256 as _sha256
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WAVE_WORKTREE_INTEGRATION_SCHEMA,
    integrate_parallel_worktree_wave,
    validate_wave_work_packages,
)
from synodx.orchestration.pipeline.stage_state import run_feature_steps as _run_feature_steps
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _init_repo(tc: unittest.TestCase, repo: Path, *, mode: str = "active") -> None:
    bind_testcase_owner_key(tc, repo)
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "tb1@example.com")
    _git(repo, "config", "user.name", "TB1 Test")
    for rel, text in (
        ("src/a.py", "A = 1\n"),
        ("src/b.py", "B = 1\n"),
        ("src/del_me.py", "OLD = True\n"),
    ):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    if mode == "active":
        write_active_test_config(repo, {"project_id": repo.name})


def _worktree_count(repo: Path) -> int:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    return sum(1 for line in out.splitlines() if line.startswith("worktree "))


class WaveWorktreeIntegratorTests(unittest.TestCase):
    def test_upfront_validation_rejects_overlap_and_bad_specs(self) -> None:
        noop = lambda _sb, _id, _ws: None
        with self.assertRaises(DispatchProfileError) as ctx:
            validate_wave_work_packages([
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": noop},
                {"wp_id": "WP-2", "declared_write_set": ["SRC/A.py"], "runner": noop},
            ])
        self.assertEqual(ctx.exception.code, "wave_writeset_overlap")
        with self.assertRaises(DispatchProfileError) as ctx2:
            validate_wave_work_packages([
                {"wp_id": "WP-1", "declared_write_set": ["src"], "runner": noop},
                {"wp_id": "WP-2", "declared_write_set": ["src/b.py"], "runner": noop},
            ])
        self.assertEqual(ctx2.exception.code, "wave_writeset_overlap")
        for bad in (
            [],
            [{"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": "not-callable"}],
            [{"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": noop},
             {"wp_id": "WP-1", "declared_write_set": ["src/b.py"], "runner": noop}],
            [{"wp_id": "WP-1", "declared_write_set": [".git/config"], "runner": noop}],
        ):
            with self.assertRaises(DispatchProfileError):
                validate_wave_work_packages(bad)

    def test_parallel_3wp_wave_applies_atomically_and_preserves_dirty_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            # Pre-existing uncommitted dirty edit inside WP-1's write-set MUST be preserved!
            (repo / "src/a.py").write_text("A = 1\nDIRTY_HUNK = 'keep'\n", encoding="utf-8", newline="\n")
            barrier = threading.Barrier(3, timeout=15)

            def run_wp1(sb: Path, _wp: str, _ws: list[str]) -> str:
                barrier.wait()
                cur = (sb / "src/a.py").read_text(encoding="utf-8")
                self.assertIn("DIRTY_HUNK = 'keep'", cur)
                (sb / "src/a.py").write_text(cur + "WP1_PATCH = 2\n", encoding="utf-8", newline="\n")
                return "wp1-done"

            def run_wp2(sb: Path, _wp: str, _ws: list[str]) -> str:
                barrier.wait()
                (sb / "src/new_c.py").write_text("C = 3\n", encoding="utf-8", newline="\n")
                return "wp2-done"

            def run_wp3(sb: Path, _wp: str, _ws: list[str]) -> str:
                barrier.wait()
                (sb / "src/del_me.py").unlink()
                return "wp3-done"

            res = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_wp1},
                {"wp_id": "WP-2", "declared_write_set": ["src/new_c.py"], "runner": run_wp2},
                {"wp_id": "WP-3", "declared_write_set": ["src/del_me.py"], "runner": run_wp3},
            ], max_workers=3)
            self.assertEqual(res["schema"], WAVE_WORKTREE_INTEGRATION_SCHEMA)
            self.assertTrue(res["ok"])
            self.assertTrue(res["applied"])
            self.assertEqual(res["applied_paths"], ["src/a.py", "src/new_c.py"])
            self.assertEqual(res["deleted_paths"], ["src/del_me.py"])
            self.assertIn("DIRTY_HUNK = 'keep'", (repo / "src/a.py").read_text(encoding="utf-8"))
            self.assertIn("WP1_PATCH = 2", (repo / "src/a.py").read_text(encoding="utf-8"))
            self.assertEqual((repo / "src/new_c.py").read_text(encoding="utf-8"), "C = 3\n")
            self.assertFalse((repo / "src/del_me.py").exists())
            self.assertEqual(_worktree_count(repo), 1)

    def test_single_wp_failure_or_writeset_violation_quiesces_and_aborts_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            slow_finished = threading.Event()

            def run_slow_ok(sb: Path, _wp: str, _ws: list[str]) -> None:
                time.sleep(0.15)
                (sb / "src/a.py").write_text("A = 999\n", encoding="utf-8", newline="\n")
                slow_finished.set()

            def run_violator(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/outside.py").write_text("BAD = 1\n", encoding="utf-8", newline="\n")

            res = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-OK", "declared_write_set": ["src/a.py"], "runner": run_slow_ok},
                {"wp_id": "WP-BAD", "declared_write_set": ["src/b.py"], "runner": run_violator},
            ], max_workers=2)
            self.assertTrue(slow_finished.is_set())
            self.assertFalse(res["ok"])
            self.assertFalse(res["applied"])
            self.assertEqual(res["code"], "ephemeral_worktree_writeset_violation")
            # Host completely untouched!
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertFalse((repo / "src/outside.py").exists())
            wp_ok = next(w for w in res["work_packages"] if w["wp_id"] == "WP-OK")
            self.assertTrue(Path(wp_ok["recovery_bundle_path"]).is_file())
            self.assertEqual(_worktree_count(repo), 1)

            # Runner raising an exception also aborts the entire wave with zero host mutations!
            res_exc = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-GOOD", "declared_write_set": ["src/a.py"], "runner": lambda sb, *_: (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")},
                {"wp_id": "WP-BOOM", "declared_write_set": ["src/b.py"], "runner": lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))},
            ], max_workers=2)
            self.assertFalse(res_exc["ok"])
            self.assertEqual(res_exc["code"], "wave_wp_runner_failed")
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertEqual(_worktree_count(repo), 1)

    def test_host_conflict_and_observe_only_abort_entire_wave_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo, mode="active")

            def run_wp1(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/a.py").write_text("A = 10\n", encoding="utf-8", newline="\n")

            def run_wp2_with_host_race(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/b.py").write_text("B = 20\n", encoding="utf-8", newline="\n")
                # Concurrent external host mutation on WP-2's file before harvest!
                (repo / "src/b.py").write_text("B = 777\n", encoding="utf-8", newline="\n")

            res = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_wp1},
                {"wp_id": "WP-2", "declared_write_set": ["src/b.py"], "runner": run_wp2_with_host_race},
            ], max_workers=2)
            self.assertFalse(res["ok"])
            self.assertFalse(res["applied"])
            self.assertEqual(res["code"], "ephemeral_worktree_host_conflict")
            # Neither WP-1 nor WP-2 applied -> zero partial wave state!
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertEqual((repo / "src/b.py").read_text(encoding="utf-8"), "B = 777\n")
            self.assertEqual(_worktree_count(repo), 1)

        with tempfile.TemporaryDirectory() as tmp2:
            repo2 = Path(tmp2)
            _init_repo(self, repo2, mode="observe")
            res2 = integrate_parallel_worktree_wave(repo2, [
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": lambda sb, *_: (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")},
            ])
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "project_observe_only")
            self.assertEqual((repo2 / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")


class FeatureStepsStateMachineTests(unittest.TestCase):
    def test_detached_worker_waits_for_resume_without_resubmission(self):
        from synodx.interfaces.remote import mcp_plan_review_tools as entry
        from synodx.orchestration.dispatch import work_dispatch_registration as registration
        from synodx.orchestration.scheduler import feature_lifecycle as feature

        steps = [{"status": "paused"}, {"status": "accepted"}]
        reads = [{"snapshot": {"state": value}} for value in ("paused", "plan_bound")]
        with mock.patch.object(registration, "run_approved_feature", side_effect=steps) as driver, \
                mock.patch.object(feature, "read_feature", side_effect=reads), \
                mock.patch.object(entry.time, "sleep") as sleep, mock.patch("builtins.print"):
            plan = {"plan_id": "test"}
            self.assertEqual(entry._run_confirmed(Path.cwd(), plan, wait_for_resume=True), 0)
            self.assertEqual(driver.call_count, 2)
            sleep.assert_called_once_with(2)

    def test_review_only_recovery_never_replays_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            def invoke(package, action, revision):
                calls.append((action, revision))
                if action == "execute":
                    return {"status": "verified"}
                if len(calls) == 2:
                    return {"status": "hold", "code": "feature_review_unproven"}
                return {"status": "accepted"}

            kwargs = dict(path=Path(tmp) / "state.json", identity="1" * 64,
                          max_workers=1, max_repairs=0, invoke=invoke, can_start=lambda: True)
            items = [{"wp_id": "A", "needs": []}]
            self.assertEqual(_run_feature_steps(items, **kwargs)["status"], "hold")
            self.assertEqual(_run_feature_steps(items, **kwargs)["status"], "hold")
            result = _run_feature_steps(items, **kwargs, can_recheck=lambda w, r: r == 0)
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(calls, [("execute", 0), ("review", 0), ("review", 0)])

    def _identity(self, label: str) -> str:
        return _sha256(label.encode("utf-8")).hexdigest()

    def test_slow_b_does_not_block_a_acceptance_releasing_c(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            c_started = threading.Event()
            b_saw_c = {}
            calls = []

            def invoke(pkg, action, revision):
                calls.append((pkg["wp_id"], action, revision))
                if pkg["wp_id"] == "B" and action == "execute":
                    b_saw_c["value"] = c_started.wait(3.0)
                if pkg["wp_id"] == "C" and action == "execute":
                    c_started.set()
                status = "verified" if action == "execute" else "accepted"
                return {"status": status, "code": "ok"}

            packages = [
                {"wp_id": "A", "needs": []},
                {"wp_id": "B", "needs": []},
                {"wp_id": "C", "needs": ["A"]},
            ]
            result = _run_feature_steps(
                packages, path=state_path, identity=self._identity("slow-b"),
                max_workers=2, max_repairs=0, invoke=invoke,
                can_start=lambda: True)
            self.assertTrue(b_saw_c.get("value"))
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(result["steps"]["A"]["status"], "accepted")
            self.assertEqual(result["steps"]["B"]["status"], "accepted")
            self.assertEqual(result["steps"]["C"]["status"], "accepted")
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted, result)
            self.assertEqual(len(calls), 6)

    def test_pause_drains_inflight_and_resume_continues_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            identity = self._identity("pause")
            barrier = threading.Barrier(2, timeout=5)
            allow = {"value": True}
            exec_counts = {}
            count_lock = threading.Lock()

            def invoke(pkg, action, revision):
                wp_id = pkg["wp_id"]
                if action == "execute":
                    with count_lock:
                        exec_counts[wp_id] = exec_counts.get(wp_id, 0) + 1
                    barrier.wait()
                    allow["value"] = False
                    return {"status": "verified", "code": "ok"}
                return {"status": "accepted", "code": "ok"}

            packages = [
                {"wp_id": "P1", "needs": []},
                {"wp_id": "P2", "needs": []},
            ]
            first = _run_feature_steps(
                packages, path=state_path, identity=identity,
                max_workers=2, max_repairs=0, invoke=invoke,
                can_start=lambda: allow["value"])
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["steps"]["P1"]["status"], "review_pending")
            self.assertEqual(first["steps"]["P2"]["status"], "review_pending")
            self.assertEqual(exec_counts, {"P1": 1, "P2": 1})

            second = _run_feature_steps(
                packages, path=state_path, identity=identity,
                max_workers=2, max_repairs=0, invoke=invoke,
                can_start=lambda: True)
            self.assertEqual(second["status"], "accepted")
            self.assertEqual(second["steps"]["P1"]["status"], "accepted")
            self.assertEqual(second["steps"]["P2"]["status"], "accepted")
            self.assertEqual(exec_counts, {"P1": 1, "P2": 1})

    def test_terminal_repeat_is_idempotent_without_reinvoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            calls = []

            def invoke(pkg, action, revision):
                calls.append((pkg["wp_id"], action, revision))
                status = "verified" if action == "execute" else "accepted"
                return {"status": status, "code": "ok"}

            packages = [{"wp_id": "ONLY", "needs": []}]
            kwargs = dict(path=state_path, identity=self._identity("repeat"),
                          max_workers=1, max_repairs=0, invoke=invoke,
                          can_start=lambda: True)
            first = _run_feature_steps(packages, **kwargs)
            self.assertEqual(first["status"], "accepted")
            self.assertEqual(len(calls), 2)
            second = _run_feature_steps(packages, **kwargs)
            self.assertEqual(second, first)
            self.assertEqual(len(calls), 2)

    def test_invalid_outcome_exception_and_repair_limit_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            calls = []

            def invoke(pkg, action, revision):
                wp_id = pkg["wp_id"]
                calls.append((wp_id, action, revision))
                if wp_id == "SELF":
                    return {"status": "accepted", "code": "self-approval"}
                if wp_id == "BOOM":
                    raise RuntimeError("boom")
                if action == "execute":
                    return {"status": "verified", "code": "ok"}
                return {"status": "repair", "code": "fix"}

            packages = [
                {"wp_id": "SELF", "needs": []},
                {"wp_id": "BOOM", "needs": []},
                {"wp_id": "REP", "needs": []},
            ]
            result = _run_feature_steps(
                packages, path=state_path, identity=self._identity("repair"),
                max_workers=3, max_repairs=1, invoke=invoke,
                can_start=lambda: True)
            self.assertEqual(result["status"], "hold")
            self.assertEqual(result["steps"]["SELF"]["status"], "hold")
            self.assertEqual(result["steps"]["BOOM"]["status"], "hold")
            self.assertEqual(result["steps"]["REP"]["status"], "hold")
            self.assertEqual(result["steps"]["REP"]["revision"], 1)
            rep_calls = [call for call in calls if call[0] == "REP"]
            self.assertEqual(rep_calls, [
                ("REP", "execute", 0),
                ("REP", "review", 0),
                ("REP", "execute", 1),
                ("REP", "review", 1),
            ])

    def test_crash_recovery_holds_inflight_and_rejects_bad_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            identity = self._identity("crash")
            packages = [
                {"wp_id": "DONE", "needs": []},
                {"wp_id": "RUN", "needs": []},
                {"wp_id": "REV", "needs": []},
                {"wp_id": "NEXT", "needs": ["DONE"]},
            ]
            state_path.write_text(json.dumps({
                "identity": identity,
                "status": "running",
                "steps": {
                    "DONE": {"status": "accepted", "revision": 0, "code": "ok"},
                    "RUN": {"status": "executing", "revision": 0, "code": None},
                    "REV": {"status": "reviewing", "revision": 1, "code": None},
                    "NEXT": {"status": "pending", "revision": 0, "code": None},
                },
            }), encoding="utf-8")
            calls = []

            def invoke(pkg, action, revision):
                calls.append((pkg["wp_id"], action, revision))
                status = "verified" if action == "execute" else "accepted"
                return {"status": status, "code": "ok"}

            result = _run_feature_steps(
                packages, path=state_path, identity=identity,
                max_workers=2, max_repairs=1, invoke=invoke,
                can_start=lambda: True)
            self.assertEqual(calls, [("NEXT", "execute", 0), ("NEXT", "review", 0)])
            self.assertEqual(result["status"], "hold")
            self.assertEqual(result["steps"]["DONE"]["status"], "accepted")
            self.assertEqual(result["steps"]["RUN"]["status"], "hold")
            self.assertEqual(result["steps"]["REV"]["status"], "hold")
            self.assertEqual(result["steps"]["NEXT"]["status"], "accepted")
            again = _run_feature_steps(
                packages, path=state_path, identity=identity,
                max_workers=2, max_repairs=1, invoke=invoke,
                can_start=lambda: True)
            self.assertEqual(again, result)
            self.assertEqual(len(calls), 2)
            with self.assertRaises(ValueError):
                _run_feature_steps(
                    packages, path=state_path, identity=self._identity("other"),
                    max_workers=2, max_repairs=1, invoke=invoke,
                    can_start=lambda: True)
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                _run_feature_steps(
                    packages, path=corrupt, identity=identity,
                    max_workers=2, max_repairs=1, invoke=invoke,
                    can_start=lambda: True)


if __name__ == "__main__":
    unittest.main()
