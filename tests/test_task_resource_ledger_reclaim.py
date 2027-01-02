"""Per-task resource state ledger: auto-registration, quarantine, and fail-closed reclaim."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli_gc_commands
from synodx.interfaces.governance.slice_closeout import run_slice_closeout
from synodx.orchestration.dispatch.ephemeral_worktree import _snapshot_tree_state
from synodx.orchestration.dispatch.ephemeral_worktree_lease import normalize_worktree_key
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WaveWpStopUnprovenError,
    integrate_parallel_worktree_wave,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_task_resources import (
    TASK_RESOURCE_SCHEMA,
    TaskResourceLedgerError,
    list_task_resource_tables,
    load_task_resource_table,
    normalize_task_resource_id,
    register_task_resource,
    transition_task_resource,
)
from synodx.telemetry.gc.worktree_reclaim import reclaim_task_resources
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _init_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "tr@example.com")
    _git(repo, "config", "user.name", "Task Resource Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _dead_probe(_pid: int):
    return ("dead", None)


def _mixed_probe(pid: int):
    return ("alive", None) if pid == os.getpid() else ("dead", None)


def _write_manifest(repo: Path, sandbox_id: str, wt: Path, *, baseline=None, harvest=True,
                    write_set=("src/app.py",)) -> Path:
    sb_dir = resolve_project_runtime_dir(repo) / "ephemeral-sandboxes"
    sb_dir.mkdir(parents=True, exist_ok=True)
    digests, specials = baseline if baseline is not None else ({}, {})
    path = sb_dir / f"{sandbox_id}.json"
    path.write_text(json.dumps({
        "schema": "ephemeral-worktree-manifest/1", "sandbox_id": sandbox_id,
        "worktree_path": str(wt), "norm_worktree_path": normalize_worktree_key(wt),
        "owner_pid": 999991, "create_time_ns": 111, "repo_write_set": list(write_set),
        "baseline_digests": digests, "baseline_specials": specials,
        "harvest_completed": harvest, "created_at": 100,
    }), encoding="utf-8")
    path.with_suffix(".lease").write_text("", encoding="utf-8")
    return path


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    cli_gc_commands.register_gc_subcommand(sub)
    args = parser.parse_args(argv)
    out = io.StringIO()
    with mock.patch.object(cli_gc_commands, "_policy", return_value=None), \
            contextlib.redirect_stdout(out):
        code = cli_gc_commands.execute_gc_subcommand(args)
    return code, json.loads(out.getvalue())


class TaskResourceLedgerTests(unittest.TestCase):
    def test_normalize_register_transition_and_list(self) -> None:
        self.assertEqual(normalize_task_resource_id(None), "unscoped")
        self.assertEqual(normalize_task_resource_id("   "), "unscoped")
        self.assertEqual(normalize_task_resource_id("task/with space"), "task_with_space")
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            path = Path(tmp) / "custom-dir" / "wt"
            row = register_task_resource(
                repo, "task-a", resource_id="res-1", kind="linked_worktree", path=path,
                parent_dir=path.parent, branch="feature-a", owner_pid=10, create_time_ns=20)
            self.assertEqual((row["state"], row["kind"], row["cleanup_ok"]), ("active", "linked_worktree", False))
            table = load_task_resource_table(repo, "task-a")
            self.assertEqual(table["schema"], TASK_RESOURCE_SCHEMA)
            self.assertEqual(table["task_id"], "task-a")
            self.assertEqual(table["resources"]["res-1"]["norm_path"],
                             os.path.normcase(os.fspath(path.resolve(strict=False))))
            updated = transition_task_resource(
                repo, "task-a", "res-1", "quarantined", reason="hold", cleanup_ok=False)
            self.assertEqual((updated["state"], updated["reason"]), ("quarantined", "hold"))
            self.assertIsNone(transition_task_resource(repo, "task-a", "missing", "harvested"))
            tables = list_task_resource_tables(repo)
            self.assertEqual([t["task_id"] for t in tables], ["task-a"])
            unscoped = register_task_resource(
                repo, "", resource_id="res-u", kind="temp_dir", path=path)
            self.assertEqual(load_task_resource_table(repo, "unscoped")["resources"]["res-u"]["resource_id"],
                             unscoped["resource_id"])
            with self.assertRaises(TaskResourceLedgerError):
                register_task_resource(repo, "task-a", resource_id="bad", kind="bogus", path=path)

    def test_custom_named_worktree_reclaimed_without_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            parent = base / "custom-build-area"
            parent.mkdir()
            wt = parent / "checkout-dir"
            _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
            manifest = _write_manifest(repo, "custom-sbx", wt, harvest=True)
            register_task_resource(
                repo, "task-custom", resource_id="custom-res", kind="ephemeral_worktree",
                path=wt, parent_dir=parent, manifest_path=manifest,
                lease_path=manifest.with_suffix(".lease"), owner_pid=999991, create_time_ns=111)
            dry = reclaim_task_resources(repo, task_id="task-custom", apply=False, pid_probe_fn=_dead_probe)
            self.assertEqual(dry["schema"], "task-resource-reclaim/1")
            self.assertTrue(dry["dry_run"])
            self.assertEqual([r["resource_id"] for r in dry["candidates"]], ["custom-res"])
            self.assertTrue(wt.is_dir())
            applied = reclaim_task_resources(repo, task_id="task-custom", apply=True, pid_probe_fn=_dead_probe)
            self.assertEqual(applied["task_ids"], ["task-custom"])
            self.assertEqual([r["resource_id"] for r in applied["reclaimed"]], ["custom-res"])
            self.assertFalse(wt.exists())
            self.assertFalse(parent.exists())
            self.assertFalse(manifest.exists())
            self.assertFalse(manifest.with_suffix(".lease").exists())
            entry = load_task_resource_table(repo, "task-custom")["resources"]["custom-res"]
            self.assertEqual((entry["state"], entry["cleanup_ok"], entry["cleanup_error"]),
                             ("reclaimed", True, None))


class TaskResourceProtectionTests(unittest.TestCase):
    def test_unharvested_wave_and_dirty_linked_and_temp_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            wt_dirty = base / "wave-dirty" / "worktree"
            wt_dirty.parent.mkdir()
            _git(repo, "worktree", "add", "--detach", str(wt_dirty), "HEAD")
            baseline = _snapshot_tree_state(wt_dirty, ("src/app.py",))
            manifest = _write_manifest(
                repo, "sbx-dirty", wt_dirty, baseline=baseline, harvest=False)
            (wt_dirty / "src" / "app.py").write_text("VALUE = 99\n", encoding="utf-8", newline="\n")
            register_task_resource(
                repo, "task-dirty", resource_id="unharvested", kind="wave_worktree",
                path=wt_dirty, manifest_path=manifest, owner_pid=999991, create_time_ns=111)
            _git(repo, "branch", "feature-linked-dirty")
            wt_linked = base / "linked-dirty"
            _git(repo, "worktree", "add", str(wt_linked), "feature-linked-dirty")
            (wt_linked / "src" / "app.py").write_text("DIRTY = 1\n", encoding="utf-8", newline="\n")
            register_task_resource(
                repo, "task-dirty", resource_id="dirty-linked", kind="linked_worktree",
                path=wt_linked, branch="feature-linked-dirty")
            temp_dir = Path(tempfile.mkdtemp(prefix="custom-temp-res-", dir=base))
            register_task_resource(
                repo, "task-dirty", resource_id="live-temp", kind="temp_dir",
                path=temp_dir, owner_pid=os.getpid(), create_time_ns=1)
            res = reclaim_task_resources(repo, task_id="task-dirty", apply=True, pid_probe_fn=_mixed_probe)
            reasons = {item["resource_id"]: item["reason"] for item in res["protected"]}
            self.assertEqual(reasons, {
                "unharvested": "unharvested_edits_present",
                "dirty-linked": "dirty_worktree",
                "live-temp": "owner_pid_alive",
            })
            self.assertEqual(res["reclaimed"], [])
            self.assertTrue(wt_dirty.is_dir() and wt_linked.is_dir() and temp_dir.is_dir())
            _git(repo, "worktree", "remove", "--force", str(wt_dirty))
            _git(repo, "worktree", "remove", "--force", str(wt_linked))

    def test_merged_linked_and_dead_temp_dir_reclaimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            _git(repo, "branch", "feature-merged")
            wt_merged = base / "merged-custom"
            _git(repo, "worktree", "add", str(wt_merged), "feature-merged")
            dead_temp = Path(tempfile.mkdtemp(prefix="dead-temp-res-", dir=base))
            (dead_temp / "file.txt").write_text("x", encoding="utf-8")
            register_task_resource(
                repo, "task-merge", resource_id="linked-ok", kind="linked_worktree",
                path=wt_merged, branch="refs/heads/feature-merged")
            register_task_resource(
                repo, "task-merge", resource_id="temp-ok", kind="temp_dir",
                path=dead_temp, owner_pid=999992, create_time_ns=5)
            res = reclaim_task_resources(
                repo, task_id="task-merge", apply=True,
                delete_merged_branches=True, pid_probe_fn=_dead_probe)
            self.assertEqual({r["resource_id"] for r in res["reclaimed"]}, {"linked-ok", "temp-ok"})
            self.assertEqual(res["deleted_branches"], ["feature-merged"])
            self.assertFalse(wt_merged.exists())
            self.assertFalse(dead_temp.exists())
            self.assertEqual(_git(repo, "branch", "--list", "feature-merged").stdout.strip(), "")


class WaveIntegrationLedgerTests(unittest.TestCase):
    def _init_wave_repo(self, base: Path) -> Path:
        repo = base / "wave-repo"
        repo.mkdir()
        bind_testcase_owner_key(self, base)
        _git(repo, "init")
        _git(repo, "config", "core.autocrlf", "false")
        _git(repo, "config", "user.email", "wave@example.com")
        _git(repo, "config", "user.name", "Wave Test")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        write_active_test_config(repo, {"project_id": repo.name})
        return repo

    def test_wave_success_reclaims_and_stop_unproven_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_wave_repo(Path(tmp))
            res = integrate_parallel_worktree_wave(
                repo,
                [{"wp_id": "WP-1", "declared_write_set": ["src/app.py"],
                  "runner": lambda sb, *_: (sb / "src" / "app.py").write_text(
                      "VALUE = 2\n", encoding="utf-8", newline="\n")}],
                max_workers=1, task_id="task-wave-1",
            )
            self.assertTrue(res["ok"], res)
            table = load_task_resource_table(repo, "task-wave-1")
            rows = list(table["resources"].values())
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["kind"], rows[0]["state"], rows[0]["cleanup_ok"]),
                             ("wave_worktree", "reclaimed", True))

            def stop_unproven(*_args):
                raise WaveWpStopUnprovenError("wave_wp_stop_unproven")

            iso = integrate_parallel_worktree_wave(
                repo,
                [{"wp_id": "WP-ISO", "declared_write_set": ["src/app.py"],
                  "runner": stop_unproven}],
                max_workers=1, task_id="task-wave-iso",
            )
            self.assertEqual((iso["status"], iso["code"]), ("worktree_isolated", "wave_wp_stop_unproven"))
            iso_rows = list(load_task_resource_table(repo, "task-wave-iso")["resources"].values())
            self.assertEqual(len(iso_rows), 1)
            self.assertEqual(iso_rows[0]["state"], "quarantined")
            self.assertEqual(iso_rows[0]["reason"], "wave_wp_stop_unproven")
            preserved = Path(iso["work_packages"][0]["preserved_sandbox_path"])
            self.assertTrue(preserved.is_dir())
            reclaim = reclaim_task_resources(
                repo, task_id="task-wave-iso", apply=True, pid_probe_fn=_dead_probe)
            self.assertEqual(reclaim["reclaimed"], [])
            self.assertEqual(reclaim["protected"][0]["reason"], "quarantined")
            self.assertTrue(preserved.is_dir())
            _git(repo, "worktree", "remove", "--force", str(preserved))
            shutil.rmtree(preserved.parent, ignore_errors=True)


class CliAndCloseoutLedgerTests(unittest.TestCase):
    def test_cli_register_worktree_and_reclaim_task_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            _git(repo, "branch", "feature-cli")
            wt = base / "cli-worktree"
            _git(repo, "worktree", "add", str(wt), "feature-cli")
            code, payload = _run_cli([
                "gc", "register-worktree", str(repo), "--task-id", "task-cli",
                "--worktree-path", str(wt), "--branch", "feature-cli",
                "--kind", "linked_worktree",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(payload["schema"], "task-resource-registration/1")
            self.assertEqual((payload["task_id"], payload["state"]), ("task-cli", "active"))
            code, applied = _run_cli([
                "gc", "reclaim-task", str(repo), "--task-id", "task-cli",
                "--apply", "--delete-merged-branches",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(applied["schema"], "task-resource-reclaim/1")
            self.assertEqual(len(applied["reclaimed"]), 1)
            self.assertEqual(applied["deleted_branches"], ["feature-cli"])
            self.assertFalse(wt.exists())
            self.assertEqual(_git(repo, "branch", "--list", "feature-cli").stdout.strip(), "")
            entry = next(iter(load_task_resource_table(repo, "task-cli")["resources"].values()))
            self.assertEqual((entry["state"], entry["cleanup_ok"]), ("reclaimed", True))

    def test_closeout_passes_slice_id_to_reclaim_and_reports_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            wt = base / "slice-worktree"
            _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
            manifest = _write_manifest(repo, "slice-sbx", wt, harvest=True)
            register_task_resource(
                repo, "slice-42", resource_id="res-slice", kind="ephemeral_worktree",
                path=wt, manifest_path=manifest, lease_path=manifest.with_suffix(".lease"),
                owner_pid=999991, create_time_ns=111)
            fake_git = {"committed": True, "branch": "main", "commit_sha": "abc123",
                        "pushed": False, "remote": None}
            audited = {"aligned": True, "architecture": {"aligned": True},
                       "code_doc_bindings": {"aligned": True},
                       "doc_hygiene": {"ok": True}, "links": {"ok": True}}
            with mock.patch(
                "synodx.interfaces.governance.slice_closeout._commit_and_optional_push",
                return_value=fake_git,
            ), mock.patch(
                "synodx.interfaces.governance.verification.run_repository_doc_audit",
                return_value=audited,
            ), mock.patch(
                "synodx.interfaces.governance.slice_closeout.publish_handshake_event_best_effort",
            ):
                result = run_slice_closeout(
                    repo, slice_id="slice-42", refresh_bindings=False,
                    sync_projection=False, run_audit=False, commit_message="closeout",
                )
            cleanup = result["cleanup"]
            self.assertTrue(cleanup["ok"])
            self.assertEqual(cleanup["task_resource_reclaim"]["task_ids"], ["slice-42"])
            self.assertEqual(
                [r["resource_id"] for r in cleanup["task_resource_reclaim"]["reclaimed"]],
                ["res-slice"])
            self.assertFalse(wt.exists())
            entry = load_task_resource_table(repo, "slice-42")["resources"]["res-slice"]
            self.assertEqual(entry["state"], "reclaimed")

    def test_security_and_idempotency_guards_on_ledger_and_reclaim(self) -> None:
        from synodx.runtime.io_primitives import release_nonblocking_lease, try_acquire_nonblocking_lease
        from synodx.storage.ledgers.store_task_resources import TaskResourceLedgerError, task_resource_ledger_path

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            # 1. Active lease blocks reclaim atomically; 2. missing lease dir fails closed; 3. missing manifest fails closed
            wt_live = base / "wt-live"
            wt_nodir = base / "wt-nodir"
            wt_noman = base / "wt-noman"
            for w in (wt_live, wt_nodir, wt_noman):
                _git(repo, "worktree", "add", "--detach", str(w), "HEAD")
            man_live = _write_manifest(repo, "sbx-live", wt_live, harvest=True)
            lease_live = man_live.with_suffix(".lease")
            handle = try_acquire_nonblocking_lease(lease_live)
            self.assertIsNotNone(handle)
            try:
                register_task_resource(repo, "task-sec", resource_id="r-live", kind="ephemeral_worktree",
                                       path=wt_live, manifest_path=man_live, lease_path=lease_live, owner_pid=999991)
                register_task_resource(repo, "task-sec", resource_id="r-nodir", kind="ephemeral_worktree",
                                       path=wt_nodir, manifest_path=man_live, lease_path=base / "missing-dir" / "x.lease", owner_pid=999991)
                register_task_resource(repo, "task-sec", resource_id="r-noman", kind="ephemeral_worktree",
                                       path=wt_noman, owner_pid=999991)
                register_task_resource(repo, "task-sec", resource_id="r-outside", kind="temp_dir",
                                       path=repo, owner_pid=999991)
                res = reclaim_task_resources(repo, task_id="task-sec", apply=True, pid_probe_fn=lambda _p: ("dead", None))
                by_id = {row["resource_id"]: row["reason"] for row in res["protected"]}
                self.assertEqual(by_id["r-live"], "lease_active")
                self.assertEqual(by_id["r-nodir"], "lease_dir_missing")
                self.assertEqual(by_id["r-noman"], "missing_ephemeral_baseline_manifest")
                self.assertEqual(by_id["r-outside"], "path_outside_temp_or_runtime")
                self.assertTrue(wt_live.exists() and wt_nodir.exists() and wt_noman.exists())
            finally:
                release_nonblocking_lease(handle, lease_live, unlink=False)
            # Reclaiming after lease release succeeds, and second call is idempotent (already_reclaimed)
            res2 = reclaim_task_resources(repo, task_id="task-sec", apply=True, pid_probe_fn=lambda _p: ("dead", None))
            self.assertEqual([r["resource_id"] for r in res2["reclaimed"]], ["r-live"])
            res3 = reclaim_task_resources(repo, task_id="task-sec", apply=True, pid_probe_fn=lambda _p: ("dead", None))
            self.assertIn("r-live", [r["resource_id"] for r in res3["skipped"] if r.get("reason") == "already_reclaimed"])
            # Corrupt ledger fails closed on write
            corrupt = task_resource_ledger_path(repo, "task-corrupt")
            corrupt.parent.mkdir(parents=True, exist_ok=True)
            corrupt.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(TaskResourceLedgerError):
                register_task_resource(repo, "task-corrupt", resource_id="x", kind="temp_dir", path=base)


if __name__ == "__main__":
    unittest.main()
