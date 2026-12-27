"""WP-1 field-gap regressions: metadata tree fingerprints, terminal mtime and opt-in cleanup."""

import argparse
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.gc import runtime_gc_executor as gc_executor
from synodx.telemetry.gc import runtime_lifecycle_scanner as scanner
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.telemetry.gc.runtime_gc_executor import apply_runtime_gc, plan_runtime_gc
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle

NOW = time.time() + 3600
SKIP = {"require_archive_verification": False, "backup_mode": "local_only_exception",
        "local_only_reason": "cleanup obsolete scratch"}
AUTH = {"authorized": True}


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                    encoding="utf-8")


def _terminal_md(root: Path, request_id: str) -> Path:
    path = root / "coordination" / "requests" / request_id / "result.md"
    _write(path, "状态: 已接收并快进合入\n")
    return path


class _CliCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser, self.plan_path = parser, self.root / "plan.json"

    def cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def plan(self, *extra):
        code, _ = self.cli("gc", "plan", str(self.root), *extra, "--output",
                           str(self.plan_path))
        self.assertEqual(code, 0)
        return json.loads(self.plan_path.read_text(encoding="utf-8"))


class LargeDirectoryFingerprintTests(_CliCase):
    def test_meta_tree_fingerprint_candidate_and_drift_rejection(self):
        _terminal_md(self.root, "req-big")
        target = self.root / "coordination" / ".runtime" / "req-big"
        for index in range(250):
            _write(target / f"f{index:03d}.log", "x")
        scan = scan_runtime_lifecycle(self.root, policy={"enabled": True}, now_ts=NOW)
        entry = {item["entry_id"]: item for item in scan["entries"]}["req-big"]
        self.assertTrue(entry["content_sha256"].startswith("meta-v1:"))
        self.assertFalse(entry["fingerprint_capped"])
        self.assertEqual((entry["lifecycle_state"], entry["state_reason"]),
                         ("reclaimable_terminal", "terminal_or_orphan"))
        self.assertIn("req-big", {item["entry_id"] for item in scan["gc_candidates"]})
        plan = plan_runtime_gc(self.root, policy={"enabled": True, **SKIP}, now_ts=NOW)
        self.assertIn("req-big", {item["entry_id"] for item in plan["targets"]})
        _write(target / "f000.log", "modified")
        receipt = apply_runtime_gc(self.root, plan, expected_plan_digest=plan["plan_digest"],
                                   authorization=AUTH, now_ts=NOW)
        self.assertEqual((receipt["deleted_count"], receipt["results"][0]["reason"]),
                         (0, "target_fingerprint_changed"))
        self.assertTrue(target.is_dir())

    def test_explicit_low_cap_still_fails_closed(self):
        _terminal_md(self.root, "req-big")
        target = self.root / "coordination" / ".runtime" / "req-big"
        for index in range(3):
            _write(target / f"f{index}.log", "x")
        scan = scan_runtime_lifecycle(self.root, policy={"enabled": True}, now_ts=NOW,
                                      max_hash_files=2)
        entry = {item["entry_id"]: item for item in scan["entries"]}["req-big"]
        self.assertEqual((entry["fingerprint_capped"], entry["lifecycle_state"],
                          entry["state_reason"]),
                         (True, "unknown_protected", "fingerprint_cap_exceeded"))
        self.assertEqual(scan["gc_candidates"], [])


class TerminalMtimeFallbackTests(_CliCase):
    def test_terminal_result_md_without_date_uses_mtime(self):
        result_md = _terminal_md(self.root, "req-stamp")
        stamp = time.time() - 600
        os.utime(result_md, (stamp, stamp))
        _write(self.root / "coordination" / ".runtime" / "req-stamp" / "run.log", "x")
        terminal, terminal_ts = scanner._request_terminal(self.root, "req-stamp")
        self.assertIs(terminal, True)
        self.assertAlmostEqual(terminal_ts, stamp, places=2)
        plan = self.plan("--enable", "--retention-days", "0")
        self.assertEqual({item["entry_id"] for item in plan["targets"]}, {"req-stamp"})


class DefaultFailClosedTests(_CliCase):
    def _seed(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-scratch" / "note.txt", "obsolete")
        _write(runtime / "stale-db" / "nested" / "state.db", "db")
        _write(runtime / "toolchains" / "tool.bin", "keep")
        return runtime

    def test_default_plan_refuses_unlinked_and_nested_store(self):
        runtime = self._seed()
        self.assertEqual(self.plan("--enable")["targets"], [])
        scan = scan_runtime_lifecycle(self.root, policy={"enabled": True}, now_ts=NOW)
        entries = {item["entry_id"]: item for item in scan["entries"]}
        self.assertEqual((entries["stale-scratch"]["evidence_class"],
                          entries["stale-scratch"]["state_reason"]),
                         ("unknown", "evidence_class_not_reclaimable"))
        self.assertEqual(entries["stale-db"]["evidence_class"], "persistent_store")
        self.assertEqual(scan["gc_candidates"], [])
        self.assertTrue(runtime.is_dir())

    def test_allow_unlinked_includes_scratch_but_protects_store_and_toolchains(self):
        self._seed()
        plan = self.plan("--enable", "--allow-unlinked", "--retention-days", "0")
        self.assertEqual({item["entry_id"] for item in plan["targets"]}, {"stale-scratch"})


class LegacyUnlinkedStoreTests(_CliCase):
    def _seed(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-db" / "nested" / "state.db", "db")
        _write(runtime / "toolchains" / "tool.bin", "keep")
        _write(runtime / "live-scratch" / "agent.pid", str(os.getpid()))
        return runtime

    def test_opt_in_cleans_legacy_store_and_preserves_protected(self):
        runtime = self._seed()
        plan = self.plan("--enable", "--allow-unlinked", "--allow-legacy-unlinked-stores",
                         "--skip-archive-reason", "cleanup obsolete scratch",
                         "--retention-days", "0")
        self.assertIn("stale-db", {item["entry_id"] for item in plan["targets"]})
        self.assertIn("legacy_unlinked_store",
                      plan["policy"]["allowed_evidence_classes"])
        code, receipt = self.cli("gc", "apply", str(self.root), "--plan",
                                 str(self.plan_path), "--expected-digest",
                                 plan["plan_digest"])
        self.assertEqual((code, receipt["deleted_count"]), (0, 1))
        self.assertFalse((runtime / "stale-db").exists())
        self.assertTrue((runtime / "toolchains" / "tool.bin").is_file())
        self.assertTrue((runtime / "live-scratch" / "agent.pid").is_file())

    def test_legacy_flag_requires_allow_unlinked(self):
        self._seed()
        code, error = self.cli("gc", "plan", str(self.root), "--enable",
                               "--allow-legacy-unlinked-stores")
        self.assertEqual(code, 2)
        self.assertEqual(error["code"], "legacy_unlinked_stores_requires_allow_unlinked")


class TraversalFailClosedTests(_CliCase):
    def test_walk_error_beside_store_stays_unknown(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-db" / "nested" / "state.db", "db")
        real_walk = os.walk

        def broken_walk(top, *, onerror=None, **kwargs):
            if onerror is not None:
                onerror(PermissionError("walk denied"))
            yield from real_walk(top, onerror=onerror, **kwargs)

        with mock.patch.object(scanner.os, "walk", broken_walk):
            plan = self.plan("--enable", "--allow-unlinked", "--allow-legacy-unlinked-stores",
                             "--skip-archive-reason", "cleanup obsolete scratch",
                             "--retention-days", "0")
            scan = scan_runtime_lifecycle(self.root, policy=plan["policy"], now_ts=NOW)
        entry = {item["entry_id"]: item for item in scan["entries"]}["stale-db"]
        self.assertEqual(entry["evidence_class"], "unknown")
        self.assertEqual(entry["lifecycle_state"], "unknown_protected")
        self.assertEqual(plan["targets"], [])

    def test_file_lstat_error_yields_no_fingerprint(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-scratch" / "secret.txt", "obsolete")
        real_lstat = Path.lstat

        def flaky_lstat(path):
            if path.name == "secret.txt":
                raise PermissionError("denied")
            return real_lstat(path)

        with mock.patch.object(Path, "lstat", flaky_lstat):
            plan = self.plan("--enable", "--allow-unlinked", "--retention-days", "0")
            scan = scan_runtime_lifecycle(self.root, policy=plan["policy"], now_ts=NOW)
        entry = {item["entry_id"]: item for item in scan["entries"]}["stale-scratch"]
        self.assertIsNone(entry["content_sha256"])
        self.assertIs(entry["fingerprint_capped"], True)
        self.assertEqual(entry["lifecycle_state"], "unknown_protected")
        self.assertEqual(plan["targets"], [])

    def test_unreadable_store_content_stays_unknown_protected(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-db" / "state.db", "db")
        real_read = Path.read_bytes

        def denied(path):
            if path.name == "state.db":
                raise PermissionError("content denied")
            return real_read(path)

        with mock.patch.object(Path, "read_bytes", denied):
            plan = self.plan("--enable", "--allow-unlinked", "--allow-legacy-unlinked-stores",
                             "--skip-archive-reason", "cleanup obsolete scratch",
                             "--retention-days", "0")
            scan = scan_runtime_lifecycle(self.root, policy=plan["policy"], now_ts=NOW)
        entry = {item["entry_id"]: item for item in scan["entries"]}["stale-db"]
        self.assertIsNone(entry["content_sha256"])
        self.assertEqual(entry["lifecycle_state"], "unknown_protected")
        self.assertIs(entry["gc_eligible"], False)
        self.assertNotIn("stale-db", {item["entry_id"] for item in plan["targets"]})


class PolicyExceptionReceiptTests(_CliCase):
    def test_receipt_records_local_only_policy_exceptions(self):
        runtime = self.root / "coordination" / ".runtime"
        _write(runtime / "stale-scratch" / "note.txt", "obsolete")
        plan = self.plan("--enable", "--allow-unlinked", "--skip-archive-reason",
                         "cleanup obsolete scratch", "--retention-days", "0")
        code, receipt = self.cli("gc", "apply", str(self.root), "--plan",
                                 str(self.plan_path), "--expected-digest",
                                 plan["plan_digest"])
        self.assertEqual(code, 0)
        exceptions = receipt["policy_exceptions"]
        self.assertEqual(exceptions["local_only_reason"], "cleanup obsolete scratch")
        self.assertIs(exceptions["require_archive_verification"], False)
        self.assertEqual(exceptions["backup_mode"], "local_only_exception")


class WinLongPathTests(unittest.TestCase):
    def _long_path(self, raw, *, always_prefix: bool = False):
        with mock.patch.object(gc_executor.os, "name", "nt"), \
                mock.patch.object(gc_executor.os.path, "abspath", lambda p: p):
            return gc_executor._win_long_path(raw, always_prefix=always_prefix)

    def test_long_standard_path_gets_prefix(self):
        raw = "C:\\" + "a" * 250
        self.assertEqual(self._long_path(raw), "\\\\?\\" + raw)

    def test_long_unc_path_gets_unc_prefix(self):
        raw = "\\\\server\\share\\" + "b" * 250
        self.assertEqual(self._long_path(raw), "\\\\?\\UNC\\server\\share\\" + "b" * 250)

    def test_already_prefixed_path_is_unchanged(self):
        raw = "\\\\?\\C:\\" + "c" * 250
        self.assertEqual(self._long_path(raw), raw)

    def test_short_path_is_unchanged(self):
        raw = "C:\\short\\path.txt"
        self.assertEqual(self._long_path(raw), raw)

    def test_short_path_gets_prefix_when_always_prefix_enabled(self):
        self.assertEqual(
            self._long_path("C:\\short\\path", always_prefix=True),
            "\\\\?\\C:\\short\\path",
        )
        self.assertEqual(
            self._long_path("\\\\server\\share", always_prefix=True),
            "\\\\?\\UNC\\server\\share",
        )
        self.assertEqual(
            self._long_path("\\\\?\\C:\\short\\path", always_prefix=True),
            "\\\\?\\C:\\short\\path",
        )

    def test_remove_path_passes_always_prefix_to_rmtree(self):
        raw = "C:\\short\\root"
        expected = "\\\\?\\" + raw
        with mock.patch.object(gc_executor.os, "name", "nt"), \
                mock.patch.object(gc_executor.os.path, "abspath", lambda p: p), \
                mock.patch.object(gc_executor.os.path, "islink", return_value=False) as islink, \
                mock.patch.object(gc_executor.os.path, "isdir", return_value=True) as isdir, \
                mock.patch.object(gc_executor.shutil, "rmtree") as rmtree:
            gc_executor._remove_path(Path(raw))
        islink.assert_called_once_with(expected)
        isdir.assert_called_once_with(expected)
        rmtree.assert_called_once()
        self.assertEqual(rmtree.call_args.args[0], expected)

    def test_remove_path_deletes_short_root_with_deep_long_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            short_root = Path(tmp) / "short_root"
            self.assertLess(len(os.path.abspath(str(short_root))), 240)
            deep_dir = short_root
            index = 0
            while len(os.path.abspath(str(deep_dir / "leaf.txt"))) <= 270:
                deep_dir = deep_dir / f"nested_{index:02d}_{'x' * 24}"
                index += 1
            deep_file = deep_dir / "leaf.txt"
            self.assertGreater(len(os.path.abspath(str(deep_file))), 270)
            long_dir = gc_executor._win_long_path(deep_dir, always_prefix=True)
            long_file = gc_executor._win_long_path(deep_file, always_prefix=True)
            os.makedirs(long_dir, exist_ok=True)
            with open(long_file, "w", encoding="utf-8") as handle:
                handle.write("deep payload")
            self.assertTrue(os.path.isfile(long_file))
            gc_executor._remove_path(short_root)
            self.assertFalse(short_root.exists())

    def test_nested_link_passes_always_prefix_and_fails_closed_on_walk_error(self):
        captured = []

        def broken_walk(top, *, onerror=None, **kwargs):
            captured.append(top)
            if onerror is not None:
                onerror(OSError("denied"))
            return iter(())

        with mock.patch.object(gc_executor.os, "name", "nt"), \
                mock.patch.object(gc_executor.os.path, "abspath", lambda p: p), \
                mock.patch.object(gc_executor.os.path, "isdir", return_value=True), \
                mock.patch.object(gc_executor, "_is_reparse_or_link", return_value=False), \
                mock.patch.object(gc_executor.os, "walk", broken_walk):
            result = gc_executor._nested_link(Path("C:\\short\\dir"))
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].startswith("\\\\?\\"))
        self.assertTrue(result)

    def test_nested_link_accepts_unprefixed_short_root_with_deep_long_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            short_root = Path(tmp) / "short_root"
            self.assertLess(len(os.path.abspath(str(short_root))), 240)
            deep_dir = short_root
            index = 0
            while len(os.path.abspath(str(deep_dir / "leaf.txt"))) <= 270:
                deep_dir = deep_dir / f"nested_{index:02d}_{'x' * 24}"
                index += 1
            deep_file = deep_dir / "leaf.txt"
            self.assertGreater(len(os.path.abspath(str(deep_file))), 270)
            long_dir = gc_executor._win_long_path(deep_dir, always_prefix=True)
            long_file = gc_executor._win_long_path(deep_file, always_prefix=True)
            os.makedirs(long_dir, exist_ok=True)
            with open(long_file, "w", encoding="utf-8") as handle:
                handle.write("deep payload")
            self.assertTrue(os.path.isfile(long_file))
            self.assertFalse(gc_executor._nested_link(short_root))
            gc_executor._remove_path(short_root)
            self.assertFalse(short_root.exists())


class RegularRuntimeFileGcTests(_CliCase):
    def test_apply_reclaims_regular_runtime_file_without_nested_link_false_positive(self):
        result_md = self.root / "coordination" / "requests" / "req-file-gc" / "result.md"
        _write(result_md, "状态: 已接收并快进合入 2026-12-01\n")
        runtime_file = self.root / "coordination" / ".runtime" / "req-file-gc"
        _write(runtime_file, "log\n")
        self.assertFalse(gc_executor._nested_link(runtime_file))
        policy = {"enabled": True, "terminal_retention_days": 0,
                  "backup_mode": "local_only_exception",
                  "require_archive_verification": False, "local_only_reason": "test"}
        plan = plan_runtime_gc(self.root, policy=policy)
        self.assertIn("req-file-gc", {item["entry_id"] for item in plan["targets"]})
        receipt = apply_runtime_gc(self.root, plan, authorization=AUTH)
        self.assertEqual((receipt["deleted_count"], receipt["failed_count"]), (1, 0))
        self.assertFalse(runtime_file.exists())


class ExternalWorktreeResumeTests(_CliCase):
    def _mock_scan(self, external):
        return {"resumable_items": [{"entry_id": "r1"}],
                "runtime_health": {"resumable_count": 1},
                "external_worktrees": external}

    def test_resume_partitions_external_worktrees(self):
        from synodx.interfaces.cli import cli_gc_commands
        external = [
            {"entry_id": "e1", "lifecycle_state": "resumable_dirty_or_unmerged"},
            {"entry_id": "e2", "lifecycle_state": "unknown_protected"},
            {"entry_id": "e3", "lifecycle_state": "reclaimable_clean_worktree"},
            {"entry_id": "e4", "lifecycle_state": "missing_prunable"},
            {"entry_id": "e5", "lifecycle_state": "protected_by_policy_or_hold"},
        ]
        with mock.patch.object(cli_gc_commands, "scan_runtime_lifecycle",
                               return_value=self._mock_scan(external)):
            code, payload = self.cli("gc", "resume", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(payload["resumable_items"], [{"entry_id": "r1"}])
        self.assertEqual(payload["resumable_count"], 1)
        self.assertEqual(payload["external_worktrees"], external)
        self.assertEqual([item["entry_id"] for item in payload["external_resumable_worktrees"]],
                         ["e1", "e2"])
        self.assertEqual([item["entry_id"] for item in payload["external_clean_worktrees"]],
                         ["e3", "e4"])

    def test_resume_real_scan_exposes_base_keys(self):
        code, payload = self.cli("gc", "resume", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(set(payload), {"resumable_items", "resumable_count", "runtime_health", "external_worktrees", "external_resumable_worktrees", "external_clean_worktrees"})

    def test_resume_empty_external_list_still_exposes_keys(self):
        from synodx.interfaces.cli import cli_gc_commands
        with mock.patch.object(cli_gc_commands, "scan_runtime_lifecycle",
                               return_value=self._mock_scan([])):
            code, payload = self.cli("gc", "resume", str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(payload["external_worktrees"], [])
        self.assertEqual(payload["external_resumable_worktrees"], [])
        self.assertEqual(payload["external_clean_worktrees"], [])


class CommittedWalBackupPruningTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_committed_overwrite_prunes_backup_while_prepared_retains_it(self):
        from synodx.storage.fencing.fenced_workspace_commit import FencedEpochCoordinator
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wt, jdir = base / "wt", base / "jdir"
            wt.mkdir()
            jdir.mkdir()
            (wt / "target.txt").write_bytes(b"original")
            coord = FencedEpochCoordinator(journal_dir=jdir)
            coord.set_initial_token("w1", "c1", 1)
            coord.set_initial_token("w2", "c2", 1)
            result = coord.write_file(
                wt, jdir, intent_id="jseq-1", work_ref="w1", claim_id="c1",
                epoch=1, rel_path="target.txt", content_bytes=b"committed")
            self.assertEqual(result["intent_id"], "jseq-1")
            self.assertEqual((wt / "target.txt").read_bytes(), b"committed")
            self.assertFalse((jdir / "jseq-1.backup").exists())

            def crash(_point):
                raise RuntimeError("injected crash")

            with self.assertRaises(RuntimeError):
                coord.write_file(
                    wt, jdir, intent_id="jseq-2", work_ref="w2", claim_id="c2",
                    epoch=1, rel_path="target.txt", content_bytes=b"prepared",
                    fault_hook=crash)
            backup = jdir / "jseq-2.backup"
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_bytes(), b"committed")


if __name__ == "__main__":
    unittest.main()
