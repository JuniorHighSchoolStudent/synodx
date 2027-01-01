"""Real temporary-repository tests for fail-closed plan lineage verification."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.plan_review import plan_lineage as lineage

TOKEN = "synodx:parent-scope/disjoint-linear-v1"


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], input=input_bytes,
                          capture_output=True, check=True)
    return proc.stdout


def _rev(repo: Path, rev: str = "HEAD") -> str:
    return _git(repo, "rev-parse", rev).decode("ascii").strip()


def _write(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str, *, add: bool = True) -> str:
    if add:
        _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _rev(repo)


def _hash_blob(repo: Path, content: bytes) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", input_bytes=content).decode().strip()


def _anchor(base: str, write_set=None, criteria=None) -> dict:
    return {
        "base_commit": base,
        "write_set": ["src/parent.py", "src/child.py"] if write_set is None else write_set,
        "acceptance_criteria": [TOKEN] if criteria is None else criteria,
    }


class PlanLineageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="synodx-plan-lineage-")))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        _git(self.repo, "config", "user.name", "Lineage Tester")
        _write(self.repo, "src/parent.py", "parent = 1\n")
        _write(self.repo, "src/child.py", "child = 1\n")
        _write(self.repo, "src/other.py", "other = 1\n")
        self.base = _commit(self.repo, "base")

    def verify(self, write_set=None, paths=("src/parent.py",), criteria=None, base=None, **kw):
        anchor = _anchor(base or self.base, write_set, criteria)
        return lineage.verify_plan_lineage(self.repo, anchor, list(paths), **kw)

    def reset(self):
        _git(self.repo, "reset", "--hard", "-q", self.base)

    def test_same_head_passes_and_untracked_target_allowed(self):
        _write(self.repo, "src/new_target.py", "new = 1\n")
        ws = ["src/parent.py", "src/new_target.py", "src/absent.py"]
        result = self.verify(write_set=ws, paths=["src/new_target.py", "src/absent.py"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["base_commit"], self.base)
        self.assertEqual(result["execution_head"], self.base)
        self.assertEqual(result["commit_count"], 0)
        tree = _rev(self.repo, self.base + "^{tree}")
        expected = hashlib.sha256(f"{self.base} {tree}\n".encode("ascii")).hexdigest()
        self.assertEqual(result["tree_sha256"], expected)

    def test_advanced_requires_token_and_reports_linear_chain(self):
        _write(self.repo, "src/parent.py", "parent = 2\n")
        first = _commit(self.repo, "first")
        _write(self.repo, "src/parent.py", "parent = 3\n")
        second = _commit(self.repo, "second")
        ws = ["src/parent.py", "src/child.py"]
        denied = self.verify(write_set=ws, paths=["src/child.py"], criteria=[])
        self.assertEqual((denied["ok"], denied["code"]), (False, "base_commit_changed"))
        result = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["commit_count"], 2)
        self.assertEqual(result["execution_head"], second)
        base_tree = _rev(self.repo, self.base + "^{tree}")
        payload = (
            f"{self.base} {base_tree}\n{first} {_rev(self.repo, first + '^{tree}')}\n"
            f"{second} {_rev(self.repo, second + '^{tree}')}\n"
        )
        self.assertEqual(result["tree_sha256"], hashlib.sha256(payload.encode()).hexdigest())

    def test_child_touch_and_revert_rejected_read_only_allows(self):
        ws = ["src/parent.py", "src/child.py"]
        _write(self.repo, "src/child.py", "child = 2\n")
        _commit(self.repo, "touch child")
        result = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "child_write_set_changed"))
        _write(self.repo, "src/child.py", "child = 1\n")
        _commit(self.repo, "revert child")
        result = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "child_write_set_changed"))
        allowed = self.verify(write_set=ws, paths=["src/child.py"], read_only=True)
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(allowed["commit_count"], 2)
        self.reset()
        _write(self.repo, "src/other.py", "other = 2\n")
        _commit(self.repo, "outside scope")
        denied = self.verify(write_set=ws, paths=["src/child.py"], read_only=True)
        self.assertEqual((denied["ok"], denied["code"]), (False, "unapproved_path_changed"))

    def test_unapproved_path_and_rename_both_ends(self):
        ws = ["src/parent.py", "src/child.py"]
        _write(self.repo, "src/other.py", "other = 2\n")
        _commit(self.repo, "unapproved")
        denied = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertEqual((denied["ok"], denied["code"]), (False, "unapproved_path_changed"))
        self.reset()
        _git(self.repo, "mv", "src/parent.py", "src/renamed.py")
        _commit(self.repo, "rename out")
        denied = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertEqual((denied["ok"], denied["code"]), (False, "unapproved_path_changed"))
        self.reset()
        _git(self.repo, "mv", "src/child.py", "src/moved.py")
        _commit(self.repo, "rename child side")
        denied = self.verify(write_set=["src/parent.py", "src/child.py", "src/moved.py"],
                             paths=["src/child.py"])
        self.assertEqual((denied["ok"], denied["code"]), (False, "child_write_set_changed"))

    def test_rename_both_approved_passes(self):
        _git(self.repo, "mv", "src/parent.py", "src/moved.py")
        _commit(self.repo, "rename approved")
        result = self.verify(write_set=["src/parent.py", "src/child.py", "src/moved.py"],
                             paths=["src/child.py"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["commit_count"], 1)

    def test_merge_non_ancestor_and_commit_limit(self):
        main = _git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
        _git(self.repo, "checkout", "-q", "-b", "side", self.base)
        _write(self.repo, "src/child.py", "child = 2\n")
        side_commit = _commit(self.repo, "side")
        _git(self.repo, "checkout", "-q", main)
        _write(self.repo, "src/parent.py", "parent = 2\n")
        main_commit = _commit(self.repo, "main")
        _git(self.repo, "merge", "--no-ff", "-q", "-m", "merge", "side")
        ws = ["src/parent.py", "src/child.py"]
        merged = self.verify(write_set=ws, paths=["src/other.py"])
        self.assertEqual((merged["ok"], merged["code"]), (False, "path_outside_write_set"))
        merged = self.verify(write_set=ws + ["src/other.py"], paths=["src/other.py"])
        self.assertEqual((merged["ok"], merged["code"]), (False, "merge_commit_forbidden"))
        _git(self.repo, "reset", "--hard", "-q", main_commit)
        non_ancestor = self.verify(write_set=ws, paths=["src/child.py"], base=side_commit)
        self.assertEqual((non_ancestor["ok"], non_ancestor["code"]), (False, "base_not_ancestor"))
        self.reset()
        for index in range(3):
            _write(self.repo, "src/parent.py", f"parent = {index + 10}\n")
            _commit(self.repo, f"linear {index}")
        with mock.patch.object(lineage, "_MAX_COMMITS", 2):
            result = self.verify(write_set=ws, paths=["src/child.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "commit_limit_exceeded"))

    def test_path_validation_rejects_bad_inputs(self):
        cases = [
            (["src/*.py"], ["src/*.py"], "invalid_path"),
            (["src"], ["src"], "directory_not_allowed"),
            (["../escape.py"], ["../escape.py"], "invalid_path"),
            ([str(self.repo / "src/parent.py")], ["src/parent.py"], "invalid_path"),
            (["src/PARENT.py"], ["src/PARENT.py"], "path_case_alias"),
            (["src/parent.py"], ["src/other.py"], "path_outside_write_set"),
        ]
        for write_set, paths, expected in cases:
            with self.subTest(paths=paths):
                result = self.verify(write_set=write_set, paths=paths)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], expected)
        link = self.repo / "src" / "link.py"
        try:
            os.symlink(self.repo / "src" / "parent.py", link)
        except OSError:
            pass
        else:
            result = self.verify(write_set=["src/link.py"], paths=["src/link.py"])
            self.assertEqual((result["ok"], result["code"]), (False, "path_link_or_reparse_forbidden"))

    def test_symlink_gitlink_and_mode_change_rejected(self):
        blob = _hash_blob(self.repo, b"target\n")
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},src/link.py")
        _commit(self.repo, "symlink", add=False)
        result = self.verify(write_set=["src/parent.py", "src/link.py"], paths=["src/parent.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "symlink_mode_forbidden"))
        self.reset()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},src/sub")
        _commit(self.repo, "gitlink", add=False)
        result = self.verify(write_set=["src/parent.py", "src/sub"], paths=["src/parent.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "gitlink_mode_forbidden"))
        self.reset()
        parent_blob = _rev(self.repo, f"{self.base}:src/parent.py")
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"100755,{parent_blob},src/parent.py")
        _commit(self.repo, "mode change", add=False)
        result = self.verify(write_set=["src/parent.py", "src/child.py"], paths=["src/child.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "mode_change_forbidden"))

    def test_git_metadata_and_reparse_paths_rejected(self):
        result = self.verify(write_set=[".git/config"], paths=[".git/config"])
        self.assertEqual((result["ok"], result["code"]), (False, "invalid_path"))
        target = self.repo / "src" / "target_dir"
        target.mkdir()
        _write(self.repo, "src/target_dir/target.py", "target = 1\n")
        link = self.repo / "src" / "reparse_dir"
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            os.symlink(target, link, target_is_directory=True)
        result = self.verify(
            write_set=["src/reparse_dir/target.py"],
            paths=["src/reparse_dir/target.py"],
        )
        self.assertEqual((result["ok"], result["code"]), (False, "path_link_or_reparse_forbidden"))

    def test_grafts_shallow_replace_and_timeout(self):
        _write(self.repo, "src/other.py", "other = 2\n")
        real = _commit(self.repo, "real unapproved")
        graft = self.repo / ".git" / "info" / "grafts"
        graft.parent.mkdir(parents=True, exist_ok=True)
        graft.write_text(f"{real}\n", encoding="utf-8")
        try:
            result = self.verify(write_set=["src/parent.py", "src/child.py"], paths=["src/child.py"])
            self.assertEqual((result["ok"], result["code"]), (False, "grafts_forbidden"))
        finally:
            graft.unlink()
        shallow = self.repo / ".git" / "shallow"
        shallow.write_text(f"{self.base}\n", encoding="utf-8")
        try:
            result = self.verify(write_set=["src/parent.py", "src/child.py"], paths=["src/child.py"])
            self.assertEqual((result["ok"], result["code"]), (False, "shallow_history_forbidden"))
        finally:
            shallow.unlink()
        fake = _git(self.repo, "commit-tree", _rev(self.repo, self.base + "^{tree}"),
                    "-p", self.base, "-m", "fake").decode().strip()
        _git(self.repo, "replace", real, fake)
        result = self.verify(write_set=["src/parent.py", "src/child.py"], paths=["src/child.py"])
        self.assertEqual((result["ok"], result["code"]), (False, "unapproved_path_changed"))
        with mock.patch.object(lineage.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("git", 1)):
            timed = self.verify(write_set=["src/parent.py", "src/child.py"], paths=["src/child.py"])
        self.assertEqual((timed["ok"], timed["code"]), (False, "git_timeout"))


if __name__ == "__main__":
    unittest.main()
