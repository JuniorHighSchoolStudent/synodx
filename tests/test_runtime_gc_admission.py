"""§5.2.5 admission: leases, archive/backup read-back, object fence and lock race."""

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

from synodx.orchestration.scheduler import owner_intent_gateway as gateway
from synodx.telemetry.gc import runtime_gc_admission as admission
from synodx.telemetry.gc import runtime_lifecycle_scanner as scanner
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.telemetry.gc.runtime_gc_admission import GcAdmissionError, acquire_object_fence, acquire_plan_lock_safe, create_verified_runtime_archive, probe_pid_liveness, release_object_fence, release_plan_lock_safe, verify_target_gc_admission
from synodx.telemetry.gc.runtime_gc_executor import RuntimeGcExecutionError, apply_runtime_gc, compute_plan_digest, plan_runtime_gc
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle

NOW = time.time() + 3600
POLICY = {"enabled": True}
AUTH = {"authorized": True}


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                    encoding="utf-8")


def make_project(root):
    runtime = root / "coordination" / ".runtime"
    _write(root / "coordination" / "requests" / "req-1" / "result.md",
           "状态: 已接收并快进合入 2026-01-01T00:00:00Z\n")
    target = runtime / "req-1"
    _write(target / "run.log", "x" * 32)
    return runtime, target


def plan(root, **policy):
    return plan_runtime_gc(root, policy={**POLICY, **policy}, now_ts=NOW)


def apply_first(root, sealed):
    receipt = apply_runtime_gc(root, sealed, authorization=AUTH, now_ts=NOW)
    return receipt, receipt["results"][0]


def lock_token_of(lock):
    return json.loads(lock.read_text(encoding="utf-8"))["lock_token"]


class PidLivenessAndCorruptLockTests(unittest.TestCase):
    def test_nonpositive_pid_is_unknown_never_dead(self):
        self.assertEqual(probe_pid_liveness(0), "unknown")
        self.assertEqual(probe_pid_liveness(-5), "unknown")

    def test_corrupt_nonpositive_pid_lock_is_never_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "lock.lock"
            for pid in (0, -1):
                with self.subTest(pid=pid):
                    payload = {"pid": pid, "plan_id": "plan-x",
                               "plan_digest": "d" * 64, "lock_token": "stale"}
                    lock.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(GcAdmissionError) as caught:
                        acquire_plan_lock_safe(lock, "plan-x", "d" * 64)
                    self.assertEqual(caught.exception.code, "plan_lock_in_use")
                    self.assertEqual(json.loads(lock.read_text(encoding="utf-8")), payload)


class TerminalVerdictTests(unittest.TestCase):
    def test_wrong_request_id_and_superseded_by_are_not_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "coordination/requests/req-a/result.json",
                   {"request_id": "req-other", "status": "merged_to_main",
                    "terminal_at": "2026-12-12T00:00:00Z"})
            _write(root / "coordination/requests/req-b/result.json",
                   {"request_id": "req-b", "superseded_by": "req-z",
                    "status": "merged_to_main", "terminal_at": "2026-12-12T00:00:00Z"})
            self.assertEqual(scanner._request_terminal(root, "req-a"), (False, None))
            self.assertEqual(scanner._request_terminal(root, "req-b"), (False, None))

    def test_conflicting_status_lines_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "coordination/requests/req-c/result.md",
                   "status: closed 2026-12-12\nstatus: BLOCK 2026-12-12\n")
            self.assertEqual(scanner._request_terminal(root, "req-c"), (False, None))

    def test_corrupt_result_json_does_not_fallback_to_result_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "coordination" / "requests" / "req-corrupt"
            _write(base / "result.json", "{not-valid-json")
            _write(base / "result.md", "status: closed 2026-12-12\n")
            self.assertEqual(scanner._request_terminal(root, "req-corrupt"), (False, None))

    def test_backticked_or_starred_superseded_by_is_not_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(Path(tmp) / "coordination/requests/req-bt/result.md",
                   "status: closed 2026-01-01\n`superseded_by`: result-r7.md\n"
                   "**superseded_by**: result-r8.md\n")
            self.assertEqual(scanner._request_terminal(Path(tmp), "req-bt"), (False, None))

    def test_result_md_with_superseded_by_is_not_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "coordination/requests/req-r7/result.md",
                   "status: closed 2026-01-01\nsuperseded_by: result-r7.md\n")
            self.assertEqual(scanner._request_terminal(root, "req-r7"), (False, None))
            _write(root / "coordination/requests/req-r8/result.md",
                   "status: closed 2026-01-01\nsuperseded_by: none\n")
            self.assertEqual(scanner._request_terminal(root, "req-r8")[0], True)


class PersistentStoreTests(unittest.TestCase):
    def test_sqlite_directory_is_persistent_store_and_never_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            _write(target / "state.sqlite", "db")
            scan = scan_runtime_lifecycle(root, policy=POLICY, now_ts=NOW)
            entry = {item["entry_id"]: item for item in scan["entries"]}["req-1"]
            self.assertEqual(entry["evidence_class"], "persistent_store")
            self.assertEqual((entry["lifecycle_state"], entry["state_reason"]),
                             ("protected_by_policy_or_hold", "evidence_class_not_reclaimable"))
            self.assertNotIn("req-1", {item["entry_id"] for item in scan["gc_candidates"]})

    def test_nested_sqlite_classified_persistent_store_and_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            _write(target / "nested" / "sub" / "state.db", "db")
            scan = scan_runtime_lifecycle(root, policy=POLICY, now_ts=NOW)
            entry = {item["entry_id"]: item for item in scan["entries"]}["req-1"]
            self.assertEqual(entry["evidence_class"], "persistent_store")
            self.assertEqual((entry["lifecycle_state"], entry["state_reason"]),
                             ("protected_by_policy_or_hold", "evidence_class_not_reclaimable"))
            self.assertNotIn("req-1", {item["entry_id"] for item in scan["gc_candidates"]})


class LeaseAndConsumerTests(unittest.TestCase):
    def test_unexpired_gc_lease_blocks_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            _write(target / ".gc-lease", {"expires_at": NOW + 600})
            _, result = apply_first(root, plan(root))
            self.assertEqual((result["status"], result["reason"]), ("skipped", "active_read_lease"))
            self.assertTrue(target.exists())

    def test_unreleased_consumer_reference_blocks_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            _write(target / ".consumer-ref", {"released": False})
            _, result = apply_first(root, plan(root))
            self.assertEqual((result["status"], result["reason"]),
                             ("skipped", "active_consumer_reference"))
            self.assertTrue(target.exists())


class ArchiveAndBackupAdmissionTests(unittest.TestCase):
    def test_missing_archive_receipt_blocks_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            _, result = apply_first(root, plan(root))
            self.assertEqual(result["reason"], "archive_verification_failed")
            self.assertTrue(target.exists())

    def test_tampered_archive_bytes_block_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            sealed = plan(root)
            spec = sealed["targets"][0]
            receipt = create_verified_runtime_archive(
                root, spec["entry_id"], target, spec["target_fingerprint"],
                backup_dir=root / "backup")
            Path(receipt["archive_path"]).write_bytes(b"tampered")
            _, result = apply_first(root, sealed)
            self.assertEqual(result["reason"], "archive_verification_failed")
            self.assertTrue(target.exists())

    def test_backup_mismatch_and_same_dir_backup_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            spec = plan(root)["targets"][0]
            archives = root / "coordination" / ".runtime" / "gc-archives"
            with self.assertRaises(GcAdmissionError) as caught:
                create_verified_runtime_archive(
                    root, spec["entry_id"], target, spec["target_fingerprint"],
                    backup_dir=archives)
            self.assertEqual(caught.exception.code, "backup_location_not_distinct")
            corrupt_copy = lambda _src, dst: Path(dst).write_bytes(b"corrupt")
            with mock.patch.object(admission.shutil, "copyfile", side_effect=corrupt_copy):
                with self.assertRaises(GcAdmissionError) as caught:
                    create_verified_runtime_archive(
                        root, spec["entry_id"], target, spec["target_fingerprint"],
                        backup_dir=root / "external-backups")
            self.assertEqual(caught.exception.code, "backup_archive_mismatch")

    def test_missing_backup_receipt_blocks_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            sealed = plan(root)
            spec = sealed["targets"][0]
            create_verified_runtime_archive(
                root, spec["entry_id"], target, spec["target_fingerprint"])
            _, result = apply_first(root, sealed)
            self.assertEqual(result["reason"], "backup_verification_failed")
            self.assertTrue(target.exists())

    def test_split_archive_sha256_and_non_tar_fake_archive_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            spec = plan(root)["targets"][0]
            receipt = create_verified_runtime_archive(
                root, spec["entry_id"], target, spec["target_fingerprint"],
                backup_dir=root / "backup")
            self.assertTrue(receipt["artifact_manifest"])
            receipt_file = Path(receipt["archive_path"]).with_suffix(".json")
            bound = {"entry_id": "req-1", "target_fingerprint": spec["target_fingerprint"]}
            split = {**receipt, "sha256": "0" * 64}
            receipt_file.write_text(json.dumps(split), encoding="utf-8")
            self.assertFalse(admission._artifact_ok(split, "archive"))
            self.assertEqual(admission.verify_archive_and_backup(root, bound, dict(POLICY)),
                             (False, "archive_verification_failed"))
            fake = root / "fake-archive.tar"
            fake.write_bytes(b"plain text, not a tar archive")
            digest, size = admission._sha256(fake)
            fake_receipt = {**receipt, "archive_path": str(fake), "sha256": digest,
                            "archive_sha256": digest, "archive_size_bytes": size}
            receipt_file.write_text(json.dumps(fake_receipt), encoding="utf-8")
            self.assertFalse(admission._artifact_ok(fake_receipt, "archive"))
            self.assertEqual(admission.verify_archive_and_backup(root, bound, dict(POLICY)),
                             (False, "archive_verification_failed"))

    def test_non_tar_archive_without_stored_manifest_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "fake.tar"
            fake.write_bytes(b"not a tar")
            digest, size = admission._sha256(fake)
            stripped = {"entry_id": "req-1", "schema": "runtime-gc-archive-receipt/1", "sha256": digest,
                        "archive_path": str(fake), "archive_sha256": digest, "archive_size_bytes": size}
            self.assertFalse(admission._artifact_ok(stripped, "archive"))
            self.assertEqual(admission.verify_archive_and_backup(root, stripped, dict(POLICY)),
                             (False, "archive_verification_failed"))

    def test_unrelated_tar_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            spec = plan(root)["targets"][0]
            other = root / "other" / "req-1"
            _write(other / "run.log", "z" * 64)
            create_verified_runtime_archive(root, spec["entry_id"], other, spec["target_fingerprint"])
            self.assertEqual(admission.verify_archive_and_backup(root, spec, dict(POLICY)),
                             (False, "archive_verification_failed"))

    def test_unreadable_live_source_fails_closed_instead_of_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            spec = plan(root)["targets"][0]
            create_verified_runtime_archive(
                root, spec["entry_id"], target, spec["target_fingerprint"],
                backup_dir=root / "backup")
            bound = {"entry_id": "req-1", "target_fingerprint": spec["target_fingerprint"],
                     "rel_path": spec["rel_path"], "evidence_class": "scratch_runtime",
                     "backup_receipt": str(next((root / "backup").glob("*.backup.json")))}
            self.assertEqual(admission.verify_archive_and_backup(root, bound, dict(POLICY)),
                             (True, "archive_and_backup_verified"))
            with mock.patch.object(admission, "_sha256", side_effect=PermissionError("denied")):
                self.assertEqual(admission._expected_manifest(root, bound), ("error", None))
                self.assertEqual(admission.verify_archive_and_backup(root, bound, dict(POLICY)),
                                 (False, "archive_verification_failed"))

    def test_local_only_exception_without_reason_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            ok, reason = verify_target_gc_admission(
                root, {"entry_id": "req-1", "evidence_class": "scratch_runtime",
                       "target_fingerprint": "-"}, target,
                {"require_archive_verification": False,
                 "backup_mode": "local_only_exception"}, NOW)
            self.assertEqual((ok, reason), (False, "local_only_reason_missing"))
            self.assertTrue(target.exists())


class VerifiedArchiveRoundTripTests(unittest.TestCase):
    def test_archive_and_backup_readback_allow_deletion_and_keep_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            sealed = plan(root)
            spec = sealed["targets"][0]
            backup = root / "external-backups"
            receipt = create_verified_runtime_archive(
                root, spec["entry_id"], target, spec["target_fingerprint"],
                backup_dir=backup)
            self.assertTrue(receipt["readback_verified"])
            backup_receipt = next(backup.glob("*.backup.json"))
            spec["backup_receipt"] = str(backup_receipt)
            sealed["plan_digest"] = compute_plan_digest(sealed)
            full, result = apply_first(root, sealed)
            self.assertEqual((result["status"], result["freed_bytes"]),
                             ("deleted", spec["size_bytes"]))
            self.assertEqual(full["deleted_count"], 1)
            self.assertFalse(target.exists())
            archive = Path(receipt["archive_path"])
            backups = sorted(backup.glob("backup-*.tar"))
            self.assertEqual(len(backups), 1)
            self.assertTrue(archive.is_file())
            self.assertEqual(archive.read_bytes(), backups[0].read_bytes())
            self.assertEqual(len(list(backup.glob("*.backup.json"))), 1)


class ObjectFenceTests(unittest.TestCase):
    def test_writer_held_fence_skips_object_without_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            sealed = plan(root)
            spec = sealed["targets"][0]
            fence, token = acquire_object_fence(
                root, spec["rel_path"], owner_id="external-writer",
                plan_id=sealed["plan_id"], plan_digest=sealed["plan_digest"])
            try:
                _, result = apply_first(root, sealed)
                self.assertEqual((result["status"], result["reason"]),
                                 ("skipped", "object_fenced_in_use"))
                self.assertTrue(target.exists())
            finally:
                release_object_fence(fence, token)

    def test_archive_respects_object_fence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            sealed = plan(root)
            spec = sealed["targets"][0]
            fence, token = acquire_object_fence(
                root, spec["rel_path"], owner_id="external-writer",
                plan_id=sealed["plan_id"], plan_digest=sealed["plan_digest"])
            try:
                with self.assertRaises(GcAdmissionError) as caught:
                    create_verified_runtime_archive(
                        root, spec["entry_id"], target, spec["target_fingerprint"],
                        backup_dir=root / "external-backups")
                self.assertEqual(caught.exception.code, "object_fenced_in_use")
                self.assertTrue(target.exists())
            finally:
                release_object_fence(fence, token)


class PlanLockRaceTests(unittest.TestCase):
    def test_kernel_reclaim_mutex_blocks_second_acquirer_without_deleting_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock, reclaim = Path(tmp) / "lock.lock", Path(tmp) / "lock.lock.reclaim"
            lock.write_text(json.dumps({"pid": 999999, "plan_id": "plan-x",
                                        "plan_digest": "d" * 64, "lock_token": "old"}),
                            encoding="utf-8")
            fd = admission._acquire_reclaim_mutex(reclaim, "plan_lock_in_use")
            try:
                with self.assertRaises(GcAdmissionError) as caught:
                    acquire_plan_lock_safe(lock, "plan-x", "d" * 64,
                                           probe_fn=lambda _pid: "dead")
                self.assertEqual(caught.exception.code, "plan_lock_in_use")
                self.assertEqual(lock_token_of(lock), "old")
                self.assertTrue(reclaim.is_file())
                admission._release_lock(lock, "lock_token", "old")
                self.assertTrue(lock.exists())
                self.assertTrue(reclaim.is_file())
            finally:
                admission._release_reclaim_mutex(fd)
            token = acquire_plan_lock_safe(lock, "plan-x", "d" * 64, probe_fn=lambda _pid: "dead")
            self.assertEqual(lock_token_of(lock), token)
            self.assertTrue(reclaim.is_file())

    def test_dead_pid_lock_is_taken_over_inside_kernel_mutex(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "lock.lock"
            lock.write_text(json.dumps({"pid": 999999, "plan_id": "plan-x",
                                        "plan_digest": "d" * 64, "lock_token": "old"}),
                            encoding="utf-8")
            token = acquire_plan_lock_safe(lock, "plan-x", "d" * 64, probe_fn=lambda _pid: "dead")
            self.assertEqual(lock_token_of(lock), token)
            reclaim = lock.with_name("lock.lock.reclaim")
            self.assertTrue(reclaim.is_file())
            release_plan_lock_safe(lock, token)
            self.assertFalse(lock.exists())
            self.assertTrue(reclaim.is_file())

    def test_kernel_mutex_is_freed_by_close_and_never_unlinked(self):
        with tempfile.TemporaryDirectory() as tmp:
            reclaim = Path(tmp) / "lock.lock.reclaim"
            os.close(admission._acquire_reclaim_mutex(reclaim, "plan_lock_in_use"))
            fd = admission._acquire_reclaim_mutex(reclaim, "plan_lock_in_use")
            admission._release_reclaim_mutex(fd)
            self.assertTrue(reclaim.is_file())


class GcArchiveCliTests(unittest.TestCase):
    def test_gc_archive_cli_emits_readback_verified_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, target = make_project(root)
            parser = argparse.ArgumentParser()
            register_product_subcommands(
                parser.add_subparsers(dest="command", required=True))
            backup, output = root / "backup", root / "archive.json"
            args = parser.parse_args([
                "gc", "archive", str(root), "--entry-id", "req-1",
                "--backup-dir", str(backup), "--output", str(output)])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(execute_product_subcommand(args), 0)
            receipt = json.loads(output.read_text(encoding="utf-8"))["archive_receipt"]
            self.assertTrue(receipt["readback_verified"])
            self.assertTrue(Path(receipt["archive_path"]).is_file())
            self.assertEqual(len(list(backup.glob("backup-*.tar"))), 1)
            self.assertTrue(target.is_dir())


class OwnerIntentFenceTests(unittest.TestCase):
    def test_owner_intent_gateway_shares_object_fence_with_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "coordination").mkdir()
            rel = "coordination/.runtime/mobile_sync"
            fence, token = acquire_object_fence(
                root, rel, owner_id="gc-runner", plan_id="plan-owner",
                plan_digest="d" * 64)
            try:
                with self.assertRaises(gateway.OwnerIntentError) as caught:
                    gateway.submit_owner_help_request(
                        root, work_ref="work-1", role_id="role-a",
                        title="Choose", question="Which?")
                self.assertEqual((caught.exception.code, caught.exception.status_code),
                                 ("runtime_object_fenced", 409))
            finally:
                release_object_fence(fence, token)
            item = gateway.submit_owner_help_request(
                root, work_ref="work-1", role_id="role-a", title="Choose", question="Which?")
            self.assertEqual(item["status"], "open")
            inbox = root / "coordination" / ".runtime" / "mobile_sync" / "inbox-state.json"
            self.assertTrue(inbox.is_file())

    def test_fence_covers_new_and_atomic_writes_without_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, rel = Path(tmp), Path("coordination/.runtime/mobile_sync")
            (root / "coordination").mkdir()
            fence, token = acquire_object_fence(root, rel.as_posix(), owner_id="gc",
                                                plan_id="plan-a", plan_digest="d" * 64)
            try:
                with self.assertRaises(gateway.OwnerIntentError) as caught:
                    gateway.append_communication_record(root, {"comm_id": "com-r8"})
                self.assertEqual((caught.exception.code, caught.exception.status_code), ("runtime_object_fenced", 409))
                self.assertFalse((root / rel / "communications" / "com-r8.json").exists())
            finally:
                release_object_fence(fence, token)
            with mock.patch.object(gateway.tempfile, "mkstemp", side_effect=OSError("x")):
                self.assertRaises(OSError, gateway._atomic_write_json, root / rel / "inbox-state.json",
                                  {"inbox_revision": 2})
            self.assertFalse((root / rel / "inbox-state.json").exists())
            leftovers = [path.name for path in (root / rel.parent / "gc-fences").iterdir()
                         if not path.name.endswith(".fence.reclaim")]
            self.assertEqual(leftovers, [])


class FailClosedAdmissionTests(unittest.TestCase):
    def test_unreadable_central_lease_dir_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (root := Path(tmp)).joinpath("coordination/.runtime/gc-leases").mkdir(parents=True)
            with mock.patch.object(admission.os, "scandir", side_effect=PermissionError):
                self.assertEqual(admission.check_leases_and_consumers(
                    root, "req-1", root, NOW), (False, "lease_dir_unreadable"))

    def test_non_list_top_level_targets_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            sealed = {**plan(root := Path(tmp)), "targets": {"bad": 1}}
            sealed["plan_digest"] = compute_plan_digest(sealed)
            with self.assertRaises(RuntimeGcExecutionError) as caught:
                apply_runtime_gc(root, sealed, authorization=AUTH)
            self.assertEqual(caught.exception.code, "plan_targets_invalid")

if __name__ == "__main__":
    unittest.main()
