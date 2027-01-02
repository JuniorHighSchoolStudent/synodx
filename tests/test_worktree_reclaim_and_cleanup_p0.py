"""P0 regressions: managed ephemeral prefixes, safe external worktree reclaim, cleanup hooks."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli_gc_commands, dispatch_cmd_attempt_prep as prep
from synodx.interfaces.governance.slice_closeout import run_slice_closeout
from synodx.orchestration.dispatch.ephemeral_worktree import _snapshot_tree_state
from synodx.orchestration.dispatch.ephemeral_worktree_lease import (
    EPHEMERAL_WORKTREE_PREFIX,
    WAVE_WORKTREE_PREFIX,
    finalize_ephemeral_sandbox,
    normalize_worktree_key,
)
from synodx.orchestration.sessions.session_chain_service import (
    session_chain_ledger_path,
    summarize_session_chains,
)
from synodx.policy.lifecycle.session_chain_policy import SESSION_CHAIN_SCHEMA
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.gc.runtime_root_layout import (
    is_ephemeral_worktree_path,
    prune_orphan_ephemeral_worktrees,
    resolve_managed_runtime_layout,
)
from synodx.telemetry.gc.worktree_reclaim import (
    post_closeout_runtime_cleanup,
    prune_reclaimable_external_worktrees,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    )


def _init_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "p0@example.com")
    _git(repo, "config", "user.name", "P0 Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _dead_probe(_pid: int):
    return ("dead", None)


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
    return path


class ManagedPrefixAndFinalizeTests(unittest.TestCase):
    def test_wave_prefix_is_managed_and_orphan_pruned_but_dirty_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            self.assertTrue(is_ephemeral_worktree_path(
                Path("/tmp") / f"{EPHEMERAL_WORKTREE_PREFIX}abc" / "worktree"))
            wave_parent = Path(tempfile.mkdtemp(prefix=WAVE_WORKTREE_PREFIX, dir=base))
            wt = wave_parent / "worktree"
            _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
            manifest = _write_manifest(repo, "ewt-wave1", wt, harvest=True, write_set=())
            self.assertTrue(is_ephemeral_worktree_path(wt))

            dry = prune_orphan_ephemeral_worktrees(repo, apply=False, pid_probe_fn=_dead_probe)
            self.assertIn(normalize_worktree_key(wt),
                          {normalize_worktree_key(p) for p in dry["candidates"]})
            applied = prune_orphan_ephemeral_worktrees(repo, apply=True, pid_probe_fn=_dead_probe)
            self.assertEqual(len(applied["removed"]), 1)
            self.assertFalse(wt.exists())
            self.assertFalse(wave_parent.exists())
            self.assertFalse(manifest.exists())
            self.assertFalse(manifest.with_suffix(".lease").exists())

            dirty_parent = Path(tempfile.mkdtemp(prefix=WAVE_WORKTREE_PREFIX, dir=base))
            dirty_wt = dirty_parent / "worktree"
            _git(repo, "worktree", "add", "--detach", str(dirty_wt), "HEAD")
            baseline = _snapshot_tree_state(dirty_wt, ("src/app.py",))
            _write_manifest(repo, "ewt-wave2", dirty_wt, baseline=baseline, harvest=False)
            (dirty_wt / "src" / "app.py").write_text(
                "VALUE = 999  # unharvested\n", encoding="utf-8", newline="\n")
            blocked = prune_orphan_ephemeral_worktrees(repo, apply=True, pid_probe_fn=_dead_probe)
            self.assertEqual(blocked["removed"], [])
            self.assertTrue(dirty_wt.exists())
            self.assertEqual(blocked["protected_or_resumable"][0]["state_reason"],
                             "unharvested_ephemeral_edits_present")
            _git(repo, "worktree", "remove", "--force", str(dirty_wt))

    def test_finalize_returns_structured_status_and_removes_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            tmp_dir = Path(tempfile.mkdtemp(prefix=EPHEMERAL_WORKTREE_PREFIX, dir=base))
            wt = tmp_dir / "worktree"
            _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
            extra = tmp_dir / "readonly.txt"
            extra.write_text("keep", encoding="utf-8")
            os.chmod(extra, 0o444)
            lease_ctl = {
                "recovery_status": lambda: "no_delta",
                "persist_recovery": lambda *a: {},
                "should_preserve": lambda: False,
            }
            result = finalize_ephemeral_sandbox(
                repo, tmp_dir, wt, added=True, harvested=True, lease_ctl=lease_ctl,
                teardown_args=(),
            )
            self.assertTrue(result["cleanup_ok"], result)
            self.assertIsNone(result["cleanup_error"])
            self.assertTrue(result["removed"])
            self.assertTrue(result["worktree_removed"])
            self.assertTrue(result["temp_dir_removed"])
            self.assertFalse(tmp_dir.exists())

            keep_dir = Path(tempfile.mkdtemp(prefix=EPHEMERAL_WORKTREE_PREFIX, dir=base))
            keep_wt = keep_dir / "worktree"
            _git(repo, "worktree", "add", "--detach", str(keep_wt), "HEAD")
            preserved = finalize_ephemeral_sandbox(
                repo, keep_dir, keep_wt, added=True, harvested=True,
                lease_ctl={**lease_ctl, "should_preserve": lambda: True}, teardown_args=(),
            )
            self.assertFalse(preserved["removed"])
            self.assertFalse(preserved["cleanup_ok"])
            self.assertEqual(preserved["cleanup_error"], "worktree_preserved")
            self.assertTrue(keep_wt.is_dir())
            _git(repo, "worktree", "remove", "--force", str(keep_wt))


class ExternalWorktreeReclaimTests(unittest.TestCase):
    def _seed(self, base: Path):
        repo = _init_repo(base)
        out = base / "external"
        out.mkdir()
        wt_merged, wt_dirty, wt_unmerged = out / "wt-merged", out / "wt-dirty", out / "wt-unmerged"
        _git(repo, "branch", "feature-merged")
        _git(repo, "branch", "feature-dirty")
        _git(repo, "branch", "feature-unmerged")
        _git(repo, "worktree", "add", str(wt_merged), "feature-merged")
        _git(repo, "worktree", "add", str(wt_dirty), "feature-dirty")
        (wt_dirty / "src" / "app.py").write_text("DIRTY = 1\n", encoding="utf-8", newline="\n")
        _git(repo, "worktree", "add", str(wt_unmerged), "feature-unmerged")
        (wt_unmerged / "src" / "new.py").write_text("NEW = 1\n", encoding="utf-8", newline="\n")
        _git(wt_unmerged, "add", ".")
        _git(wt_unmerged, "commit", "-m", "unmerged work")
        return repo, wt_merged, wt_dirty, wt_unmerged

    def test_dry_run_and_apply_reclaim_clean_merged_and_protect_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt_merged, wt_dirty, wt_unmerged = self._seed(base)
            dry = prune_reclaimable_external_worktrees(repo, apply=False)
            self.assertTrue(dry["dry_run"])
            self.assertEqual({normalize_worktree_key(p) for p in dry["candidates"]},
                             {normalize_worktree_key(wt_merged)})
            self.assertEqual((dry["removed"], dry["deleted_branches"]), ([], []))
            self.assertTrue(wt_merged.is_dir())

            applied = prune_reclaimable_external_worktrees(
                repo, apply=True, delete_merged_branches=True)
            self.assertFalse(applied["dry_run"])
            self.assertEqual({normalize_worktree_key(p) for p in applied["removed"]},
                             {normalize_worktree_key(wt_merged)})
            self.assertEqual(applied["deleted_branches"], ["feature-merged"])
            self.assertFalse(wt_merged.exists())
            self.assertEqual(_git(repo, "branch", "--list", "feature-merged").stdout.strip(), "")
            self.assertTrue(wt_dirty.is_dir())
            self.assertTrue(wt_unmerged.is_dir())

    def test_apply_rechecks_dirty_unmerged_and_protected_branch_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, _wt_merged, wt_dirty, wt_unmerged = self._seed(base)
            current = _git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
            protected_name = "master" if current == "main" else "main"
            _git(repo, "branch", protected_name)
            wt_protected = base / "external" / "wt-protected"
            _git(repo, "worktree", "add", str(wt_protected), protected_name)
            stale_rows = [
                {"path": str(wt_dirty), "branch": "refs/heads/feature-dirty", "detached": False,
                 "lifecycle_state": "reclaimable_clean_worktree"},
                {"path": str(wt_unmerged), "branch": "refs/heads/feature-unmerged", "detached": False,
                 "lifecycle_state": "reclaimable_clean_worktree"},
                {"path": str(wt_protected), "branch": f"refs/heads/{protected_name}", "detached": False,
                 "lifecycle_state": "reclaimable_clean_worktree"},
            ]
            with mock.patch(
                "synodx.telemetry.gc.runtime_lifecycle_scan_collectors.discover_external_worktrees",
                return_value=stale_rows,
            ):
                res = prune_reclaimable_external_worktrees(
                    repo, apply=True, delete_merged_branches=True)
            self.assertEqual(res["removed"], [])
            reasons = {item["reason"] for item in res["skipped"]}
            self.assertEqual(reasons, {"dirty_worktree", "not_merged_into_base", "protected_branch"})
            self.assertTrue(wt_dirty.is_dir() and wt_unmerged.is_dir() and wt_protected.is_dir())

    def test_cli_prune_worktrees_parses_and_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, wt_merged, _dirty, _unmerged = self._seed(base)
            parser = argparse.ArgumentParser()
            sub = parser.add_subparsers(dest="command", required=True)
            cli_gc_commands.register_gc_subcommand(sub)
            dry_args = parser.parse_args(["gc", "prune-worktrees", str(repo), "--base-ref", "HEAD"])
            self.assertEqual(dry_args.gc_action, "prune-worktrees")
            self.assertFalse(dry_args.apply)
            self.assertFalse(dry_args.delete_merged_branches)
            args = parser.parse_args([
                "gc", "prune-worktrees", str(repo), "--apply", "--delete-merged-branches",
            ])
            self.assertTrue(args.apply and args.delete_merged_branches)
            out = io.StringIO()
            with mock.patch.object(cli_gc_commands, "_policy", return_value=None), \
                    contextlib.redirect_stdout(out):
                code = cli_gc_commands.execute_gc_subcommand(args)
            payload = json.loads(out.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(payload["schema"], "external-worktree-reclaim/1")
            self.assertEqual(len(payload["removed"]), 1)
            self.assertFalse(wt_merged.exists())


class AutoGcAndSessionChainTests(unittest.TestCase):
    def test_maybe_auto_gc_uses_zero_intrusion_receipt_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            layout = resolve_managed_runtime_layout(repo)
            self.assertEqual(layout["mode"], "zero_intrusion")
            fake_result = {
                "triggered": True, "reason": "auto_gc_applied",
                "plan": {"plan_id": "pid-1"}, "receipt": {"deleted_count": 2, "freed_bytes": 10},
            }
            with mock.patch.object(prep, "load_effective_config",
                                   return_value={"effective": {"runtime_gc_policy": {}}}), \
                    mock.patch.object(prep, "maybe_auto_gc_on_terminal", return_value=fake_result):
                out = prep._maybe_auto_gc(repo)
            receipt = Path(out["receipt_path"])
            self.assertEqual(receipt.parts[-4:],
                             (".git", "synodx", "gc-receipts", "auto-gc-pid-1.json"))
            self.assertEqual(out["deleted_count"], 2)

    def test_summarize_session_chains_excludes_expired_dead_chains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            ledger = session_chain_ledger_path(repo)
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(json.dumps({
                "schema": SESSION_CHAIN_SCHEMA,
                "chains": {
                    "c1": {"state": "escalation_required", "hold_active": False, "expires_at": 1000},
                    "c2": {"state": "escalation_required", "hold_active": True, "expires_at": 9999999999},
                    "c3": {"state": "armed", "hold_active": False, "expires_at": 1000},
                    "c4": {"state": "armed", "hold_active": False, "expires_at": 9999999999},
                },
            }), encoding="utf-8")
            summary = summarize_session_chains(repo, now_ts=2000)
            self.assertEqual(summary["stale_expired_count"], 2)
            self.assertEqual(summary["escalation_count"], 1)
            self.assertEqual(summary["hold_count"], 1)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["by_state"], {"escalation_required": 1, "armed": 1})


class PostCloseoutCleanupTests(unittest.TestCase):
    def test_closeout_commit_populates_nonfatal_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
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
                    repo, refresh_bindings=False, sync_projection=False,
                    run_audit=False, commit_message="test closeout",
                )
            cleanup = result["cleanup"]
            self.assertTrue(result["git"]["committed"])
            self.assertEqual(cleanup["schema"], "post-closeout-runtime-cleanup/1")
            self.assertTrue(cleanup["ok"])
            self.assertIsNone(cleanup["cleanup_error"])

    def test_post_closeout_reports_external_without_deleting_and_catches_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base)
            _git(repo, "branch", "feature-report")
            ext = base / "wt-report"
            _git(repo, "worktree", "add", str(ext), "feature-report")
            res = post_closeout_runtime_cleanup(repo)
            self.assertTrue(res["ok"])
            paths = {normalize_worktree_key(i["path"]) for i in res["reclaimable_external_worktrees"]}
            self.assertIn(normalize_worktree_key(ext), paths)
            self.assertTrue(res["cleanup_commands"])
            self.assertTrue(ext.is_dir())
            with mock.patch(
                "synodx.telemetry.gc.worktree_reclaim.prune_orphan_ephemeral_worktrees",
                side_effect=RuntimeError("cleanup boom"),
            ):
                failed = post_closeout_runtime_cleanup(repo)
            self.assertFalse(failed["ok"])
            self.assertIn("RuntimeError:cleanup boom", failed["cleanup_error"])


if __name__ == "__main__":
    unittest.main()
