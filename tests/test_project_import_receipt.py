"""Tests for zero-intrusion allowlist receipts and native resume plans."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import synodx.orchestration.projects.project_import_receipt as receipt_module
from synodx.runtime.adapters.import_source_adapter import is_sensitive_relative_path as shared_is_sensitive
from synodx.orchestration.projects.project_import_receipt import IMPORT_RECEIPT_SCHEMA, RESUME_PLAN_SCHEMA, ZERO_INTRUSION_DISCLAIMER, build_native_resume_plan, capture_allowlist_snapshot, compare_allowlist_snapshots

_SENSITIVE_NAMES = (".credentials.json", "settings.json", "state_5.sqlite")


def _link_directory(link: Path, target: Path) -> None:
    if os.name == "nt":
        completed = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if completed.returncode != 0:
            raise OSError(f"mklink failed: {completed.returncode}")
        return
    os.symlink(target, link, target_is_directory=True)


class AllowlistSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "AGENTS.md").write_text("agents\n", encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs/design.md").write_text("design\n", encoding="utf-8")
        for name in _SENSITIVE_NAMES:
            (self.root / name).write_text("{}", encoding="utf-8")

    def _capture(self, *extra: str):
        return capture_allowlist_snapshot(
            self.root, ["AGENTS.md", "docs", *_SENSITIVE_NAMES, *extra])

    def test_unchanged_allowlist_reports_zero_intrusion(self) -> None:
        receipt = compare_allowlist_snapshots(self._capture(), self._capture())
        self.assertEqual(receipt["schema"], IMPORT_RECEIPT_SCHEMA)
        self.assertEqual(receipt["host_writes_by_coop"], 0)
        self.assertTrue(receipt["before_after_unchanged"])
        self.assertEqual(receipt["changed_entries"], [])
        self.assertEqual(receipt["disclaimer"], ZERO_INTRUSION_DISCLAIMER)

    def test_snapshot_hashes_only_allowlisted_readable_files(self) -> None:
        snapshot = self._capture()
        self.assertTrue(snapshot["exists"])
        self.assertEqual([entry["path"] for entry in snapshot["entries"]],
                         ["AGENTS.md", "docs/design.md"])
        self.assertTrue(all(entry["sha256"] for entry in snapshot["entries"]))

    def test_external_modification_marks_exact_changed_entry(self) -> None:
        before = self._capture()
        (self.root / "docs/design.md").write_text("design v2\n", encoding="utf-8")
        receipt = compare_allowlist_snapshots(before, self._capture())
        self.assertFalse(receipt["before_after_unchanged"])
        self.assertEqual([(item["path"], item["change"]) for item in receipt["changed_entries"]],
                         [("docs/design.md", "modified")])
        changed = receipt["changed_entries"][0]
        self.assertNotEqual(changed["before"]["sha256"], changed["after"]["sha256"])
        self.assertNotEqual(changed["before"]["size"], changed["after"]["size"])

    def test_added_and_removed_entries_are_reported(self) -> None:
        before = self._capture()
        (self.root / "docs/design.md").unlink()
        (self.root / "notes.md").write_text("notes\n", encoding="utf-8")
        receipt = compare_allowlist_snapshots(before, self._capture("notes.md"))
        self.assertEqual([(item["path"], item["change"]) for item in receipt["changed_entries"]],
                         [("docs/design.md", "removed"), ("notes.md", "added")])

    def test_sensitive_files_are_never_opened_or_hashed(self) -> None:
        opened: list[str] = []
        real_open = Path.open

        def spy(path: Path, *args, **kwargs):
            opened.append(path.as_posix())
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", spy):
            snapshot = self._capture()
        hashed = {entry["path"] for entry in snapshot["entries"]}
        for name in _SENSITIVE_NAMES:
            self.assertNotIn(name, hashed)
            self.assertIn(name, snapshot["excluded_sensitive"])
        self.assertFalse(any(opened_name.endswith(_SENSITIVE_NAMES) for opened_name in opened))

    def test_symlink_escape_is_excluded_without_reading(self) -> None:
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.mkdir()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "leak.jsonl").write_text("secret\n", encoding="utf-8")
        try:
            _link_directory(self.root / "linked-docs", outside)
        except OSError:
            self.skipTest("directory links not supported on this platform")
        snapshot = capture_allowlist_snapshot(self.root, ["AGENTS.md", "linked-docs"])
        self.assertIn("linked-docs", snapshot["excluded_symlink_escape"])
        self.assertEqual([entry["path"] for entry in snapshot["entries"]], ["AGENTS.md"])

    def test_nested_sensitive_entry_in_allowlisted_directory_is_excluded(self) -> None:
        (self.root / "docs" / ".env.local").write_text("TOKEN=1\n", encoding="utf-8")
        snapshot = self._capture()
        self.assertIn("docs/.env.local", snapshot["excluded_sensitive"])
        self.assertNotIn("docs/.env.local", {entry["path"] for entry in snapshot["entries"]})

    def test_missing_source_root_reports_not_exists(self) -> None:
        snapshot = capture_allowlist_snapshot(self.root / "absent", ["AGENTS.md"])
        self.assertFalse(snapshot["exists"])
        self.assertEqual(snapshot["entries"], [])

    def test_receipt_reuses_shared_sensitive_primitive(self) -> None:
        self.assertIs(receipt_module.is_sensitive_relative_path, shared_is_sensitive)
        snapshot = capture_allowlist_snapshot(
            self.root, ["AGENTS.md", "docs", "telemetry/events"])
        self.assertIn("telemetry/events", snapshot["excluded_sensitive"])

    def test_custom_checker_supplements_shared_patterns(self) -> None:
        (self.root / "docs" / "custom.flag").write_text("x", encoding="utf-8")
        snapshot = capture_allowlist_snapshot(
            self.root, ["AGENTS.md", ".env", "docs"],
            sensitive_checker=lambda rel: rel.endswith(".flag"))
        self.assertIn("docs/custom.flag", snapshot["excluded_sensitive"])
        self.assertIn(".env", snapshot["excluded_sensitive"])
        self.assertEqual([entry["path"] for entry in snapshot["entries"]],
                         ["AGENTS.md", "docs/design.md"])


class NativeResumePlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.root / "transcripts").mkdir()
        self.transcript = self.root / "transcripts" / "sid-1.jsonl"
        self.transcript.write_text("{}\n", encoding="utf-8")

    def _pointer(self, **overrides) -> dict:
        pointer = {
            "source_id": "claude-code", "session_id": "sid-1",
            "transcript_path": str(self.transcript),
            "resume_argv": ["claude", "-p", "--resume", "sid-1"],
            "canonical_root": str(self.project), "project_root": str(self.project),
        }
        pointer.update(overrides)
        return pointer

    def test_ready_pointer_returns_executable_plan(self) -> None:
        plan = build_native_resume_plan(self._pointer())
        self.assertEqual(plan["schema"], RESUME_PLAN_SCHEMA)
        self.assertEqual(plan["status"], "ready")
        self.assertTrue(plan["executable"])
        self.assertIsNone(plan["reason"])
        self.assertEqual(plan["argv"], ["claude", "-p", "--resume", "sid-1"])
        self.assertEqual(plan["cwd"], str(self.project))
        self.assertEqual(plan["source_id"], "claude-code")
        self.assertEqual(plan["external_native_tool_write_scope"],
                         "invoking_native_cli_writes_only_to_native_session_store")

    def test_missing_transcript_returns_pointer_missing(self) -> None:
        plan = build_native_resume_plan(
            self._pointer(transcript_path=str(self.root / "missing.jsonl")))
        self.assertEqual(plan["status"], "pointer_missing")
        self.assertFalse(plan["executable"])
        self.assertEqual(plan["reason"], "transcript_missing")
        self.assertIsNone(plan["argv"])
        self.assertIsNone(plan["cwd"])
        self.assertIsNone(plan["external_native_tool_write_scope"])

    def test_missing_project_root_returns_pointer_missing(self) -> None:
        plan = build_native_resume_plan(
            self._pointer(project_root=str(self.root / "absent")))
        self.assertEqual(plan["reason"], "missing_project_root")
        self.assertFalse(plan["executable"])

    def test_invalid_argv_returns_pointer_missing(self) -> None:
        plan = build_native_resume_plan(self._pointer(resume_argv=[]))
        self.assertEqual(plan["reason"], "missing_resume_argv")
        self.assertFalse(plan["executable"])

    def test_transcript_out_of_bounds_returns_pointer_missing(self) -> None:
        plan = build_native_resume_plan(
            self._pointer(transcript_path=str(self.root / "transcripts" / ".." / "sid-1.jsonl")))
        self.assertEqual(plan["reason"], "transcript_out_of_bounds")
        self.assertFalse(plan["executable"])


if __name__ == "__main__":
    unittest.main()
