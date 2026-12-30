"""Slice 2A-2a-3B tests: pre-lock isolation, sibling-safe atomic publish & finally cleanup."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import audit_wave_artifacts as awart
from synodx.orchestration.dispatch.dispatch_executor_profile import capture_git_workspace_snapshot


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    )
    return proc.stdout


def _init_repo(repo: Path, *, separate_git_dir: Path | None = None) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    cmd = ["init"]
    if separate_git_dir is not None:
        cmd.append(f"--separate-git-dir={separate_git_dir}")
    _git(repo, *cmd)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


def _make_stage_and_final(stage_root: Path, final_dir: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    stage_dir = stage_root / "coop-wave-attempt-1-test"
    stage_dir.mkdir(parents=True, exist_ok=True)
    final_dir.mkdir(parents=True, exist_ok=True)
    staging = {
        "raw_output": stage_dir / "raw.md",
        "receipt": stage_dir / "receipt.json",
        "wp_audit_receipt": stage_dir / "wp.json",
    }
    final = {
        "raw_output": final_dir / "raw.md",
        "receipt": final_dir / "receipt.json",
        "wp_audit_receipt": final_dir / "wp.json",
    }
    staging["raw_output"].write_text("VERDICT: PASS\n", encoding="utf-8")
    staging["receipt"].write_text(json.dumps({"output": {"file": str(staging["raw_output"])}}), encoding="utf-8")
    staging["wp_audit_receipt"].write_text(json.dumps({"wp_id": "WP-1"}), encoding="utf-8")
    return staging, final


def _link_dir(link_path: Path, target_dir: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            check=True, capture_output=True, text=True,
        )


class Slice2A2a3BWaveAtomicPublishTests(unittest.TestCase):
    """AC-1, AC-2, AC-3 for sibling-isolated atomic publish and pre-lock containment."""

    def test_ac1_standard_repo_exdev_sibling_snapshot_and_publish_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_repo(repo)
            staging, final = _make_stage_and_final(base / "ext-stage", repo / "artifacts")
            excl = tuple(p.relative_to(repo).as_posix() for p in final.values())
            baseline_snap = capture_git_workspace_snapshot(repo, exclude_rel_paths=excl)
            seen_order: list[str] = []
            real_replace = os.replace

            def _spy_os_replace(src: str, dst: str) -> None:
                dst_p = Path(dst)
                if dst_p in final.values():
                    # Temp lives under .git/synodx/wave-publish-staging; raw git status has zero .tmp.
                    self.assertIn("wave-publish-staging", Path(src).as_posix())
                    raw_status = _git(repo, "status", "-uall", "--ignored=matching", "--porcelain")
                    self.assertNotIn(".tmp", raw_status)
                    self.assertNotIn(".wave-pub-", raw_status)
                    snap = capture_git_workspace_snapshot(repo, exclude_rel_paths=excl)
                    self.assertEqual(snap, baseline_snap)
                    seen_order.append(dst_p.name)
                real_replace(src, dst)

            with (
                mock.patch.object(
                    Path, "replace",
                    side_effect=OSError(errno.EXDEV, "Invalid cross-device link"),
                ),
                mock.patch("synodx.runtime.io_primitives.os.replace", side_effect=_spy_os_replace),
            ):
                awart._publish_terminal_seat_artifacts(
                    {"dispatch_id": "d1", "attempt_index": 1, "_staging_paths": staging, "_final_paths": final},
                    [],
                )
            self.assertEqual(seen_order, ["raw.md", "wp.json", "receipt.json"])
            self.assertEqual(final["raw_output"].read_text(encoding="utf-8"), "VERDICT: PASS\n")
            self.assertEqual(json.loads(final["receipt"].read_text(encoding="utf-8"))["dispatch_id"], "d1")
            self.assertFalse(staging["raw_output"].parent.exists())

    def test_ac1_separate_git_dir_outside_and_inside_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1) Separate git-dir outside worktree -> succeeds with zero sibling snapshot drift.
            repo_out = base / "repo-out"
            _init_repo(repo_out, separate_git_dir=base / "ext-git-dir")
            staging_o, final_o = _make_stage_and_final(base / "st-out", repo_out / "out")
            excl_o = tuple(p.relative_to(repo_out).as_posix() for p in final_o.values())
            snap_o = capture_git_workspace_snapshot(repo_out, exclude_rel_paths=excl_o)
            with mock.patch.object(Path, "replace", side_effect=OSError(errno.EXDEV, "exdev")):
                awart._publish_terminal_seat_artifacts(
                    {"dispatch_id": "d-sep", "_staging_paths": staging_o, "_final_paths": final_o}, [],
                )
            self.assertEqual(capture_git_workspace_snapshot(repo_out, exclude_rel_paths=excl_o), snap_o)
            self.assertTrue(final_o["receipt"].is_file())

            # 2) Separate git-dir inside visible worktree subdir -> rejected BEFORE creating staging dir.
            repo_in = base / "repo-in"
            inner_git = repo_in / "visible-git-meta"
            _init_repo(repo_in, separate_git_dir=inner_git)
            staging_i, final_i = _make_stage_and_final(base / "st-in", repo_in / "out")
            with self.assertRaisesRegex(OSError, "wave_publish_staging_visible_in_worktree"):
                awart._publish_terminal_seat_artifacts(
                    {"_staging_paths": staging_i, "_final_paths": final_i}, [],
                )
            self.assertFalse((inner_git / "synodx" / "wave-publish-staging").exists())
            self.assertFalse(staging_i["raw_output"].parent.exists())

    def test_ac1_redirected_synodx_and_locks_only_rejected_before_archive_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1) Entire .git/synodx redirected into <repo>/visible.
            repo1 = base / "repo-meta"
            _init_repo(repo1)
            vis1 = repo1 / "visible"
            _link_dir(repo1 / ".git" / "synodx", vis1)
            st1, fin1 = _make_stage_and_final(base / "st1", repo1 / "coordination" / "requests" / "req-1")
            with self.assertRaisesRegex(OSError, "wave_publish_staging_visible_in_worktree"):
                awart._publish_terminal_seat_artifacts({"_staging_paths": st1, "_final_paths": fin1}, [])
            self.assertFalse((vis1 / "wave-publish-staging").exists())
            self.assertFalse((vis1 / "locks" / "request-archive-compressor.lock").exists())

            # 2) ONLY .git/synodx/locks redirected into <repo>/visible (staging dir normal; direct replace works).
            repo2 = base / "repo-locks"
            _init_repo(repo2)
            vis2 = repo2 / "visible"
            (repo2 / ".git" / "synodx" / "wave-publish-staging").mkdir(parents=True, exist_ok=True)
            _link_dir(repo2 / ".git" / "synodx" / "locks", vis2)
            st2, fin2 = _make_stage_and_final(base / "st2", repo2 / "coordination" / "requests" / "req-2")
            excl2 = tuple(p.relative_to(repo2).as_posix() for p in fin2.values())
            snap2 = capture_git_workspace_snapshot(repo2, exclude_rel_paths=excl2)
            with self.assertRaisesRegex(OSError, "wave_publish_archive_lock_visible_in_worktree"):
                awart._publish_terminal_seat_artifacts({"_staging_paths": st2, "_final_paths": fin2}, [])
            self.assertFalse((vis2 / "request-archive-compressor.lock").exists())
            self.assertEqual(capture_git_workspace_snapshot(repo2, exclude_rel_paths=excl2), snap2)
            self.assertFalse(st2["raw_output"].parent.exists())

    def test_ac2_outside_repo_missing_common_dir_and_cross_drive_exdev(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Outside any Git repo -> delegates cleanly to atomic_write_bytes(temp_dir=None).
            ext_target = base / "outside" / "file.bin"
            awart._write_bytes_isolated_atomic(ext_target, b"ok-outside")
            self.assertEqual(ext_target.read_bytes(), b"ok-outside")

            # Inside Git repo with resolve_git_common_dir -> None -> fail-closed.
            repo = base / "repo"
            _init_repo(repo)
            with (
                mock.patch.object(awart, "resolve_git_common_dir", return_value=None),
                self.assertRaisesRegex(OSError, "git_common_dir_unavailable"),
            ):
                awart._write_bytes_isolated_atomic(repo / "out.bin", b"data")
            self.assertFalse((repo / "out.bin").exists())

            # Inside Git repo when os.replace raises EXDEV -> unlinks temp, no write_bytes, re-raises.
            with (
                mock.patch("synodx.runtime.io_primitives.os.replace", side_effect=OSError(errno.EXDEV, "exdev")),
                mock.patch.object(Path, "write_bytes", side_effect=AssertionError("must not call write_bytes")),
                self.assertRaises(OSError) as ctx,
            ):
                awart._write_bytes_isolated_atomic(repo / "out.bin", b"data")
            self.assertEqual(ctx.exception.errno, errno.EXDEV)
            stage_dir = repo / ".git" / "synodx" / "wave-publish-staging"
            self.assertEqual(list(stage_dir.iterdir()), [])
            self.assertFalse((repo / "out.bin").exists())

    def test_ac3_partial_failure_2nd_and_3rd_artifact_cleans_staging_and_observes_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for fail_attr, want_present in (
                ("wp_audit_receipt", ("raw_output",)),
                ("receipt", ("raw_output", "wp_audit_receipt")),
            ):
                with self.subTest(fail_attr=fail_attr):
                    staging, final = _make_stage_and_final(base / f"s-{fail_attr}", base / f"f-{fail_attr}")
                    real_replace = Path.replace

                    def _fail_on(self_path: Path, target: Path, _fa: str = fail_attr, _st: dict[str, Path] = staging):
                        if self_path == _st[_fa]:
                            raise OSError("disk-full")
                        return real_replace(self_path, target)

                    real_isolated = awart._write_bytes_isolated_atomic

                    def _fail_iso(target: Path, data: bytes, _fa: str = fail_attr, _fn: dict[str, Path] = final):
                        if target == _fn[_fa]:
                            raise OSError("disk-full")
                        return real_isolated(target, data)

                    with (
                        mock.patch.object(Path, "replace", autospec=True, side_effect=_fail_on),
                        mock.patch.object(awart, "_write_bytes_isolated_atomic", side_effect=_fail_iso),
                        self.assertRaises(OSError),
                    ):
                        awart._publish_terminal_seat_artifacts(
                            {"_staging_paths": staging, "_final_paths": final}, [],
                        )
                    for attr in ("raw_output", "wp_audit_receipt", "receipt"):
                        self.assertEqual(final[attr].exists(), attr in want_present)
                    self.assertFalse(staging["raw_output"].parent.exists())


if __name__ == "__main__":
    unittest.main()
