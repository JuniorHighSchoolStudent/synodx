"""Slice TB-1 tests: atomic parallel multi-WP ephemeral worktree wave integrator."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WAVE_WORKTREE_INTEGRATION_SCHEMA,
    integrate_parallel_worktree_wave,
    validate_wave_work_packages,
)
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


if __name__ == "__main__":
    unittest.main()
