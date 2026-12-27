"""WP-C1D: persisted launch registry and bound stop proof issuer."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.watchdog import mobile_task_executor_process as mep
from synodx.telemetry.watchdog import process_tree_stop_proof as pts
from synodx.telemetry.watchdog.mobile_task_executor_process import ACTIVE_ATTEMPTS_DIRNAME, REGISTERED_LAUNCH_SCHEMA, launch_executor_process, load_registered_attempt_launch, mark_attempt_launch_terminated, register_attempt_launch, resolve_attempt_launch_path
from synodx.telemetry.watchdog.process_tree_stop_proof import BOUND_STOP_PROOF_SCHEMA, issue_bound_stop_proof, validate_bound_stop_proof, verify_or_terminate_process_set


class _FakeProc:
    stdin = None

    def __init__(self, pid, code=0):
        self.pid = pid
        self.returncode = code

    def poll(self):
        return self.returncode


class LaunchRegistryPathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="c1d-reg-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_windows_safe_filename_for_colon_attempt_id(self):
        first = resolve_attempt_launch_path(self.root, "dsp-abc:a1")
        second = resolve_attempt_launch_path(self.root, "dsp-abc:a1")
        self.assertEqual(first, second)
        self.assertEqual(first.parent.name, ACTIVE_ATTEMPTS_DIRNAME)
        self.assertNotIn(":", first.name)
        self.assertTrue(first.name.startswith("dsp-abc_a1-"))
        self.assertTrue(first.name.endswith(".json"))
        record = register_attempt_launch(
            self.root, attempt_id="dsp-abc:a1", owner_pid=1234, create_time_ns=99,
            worktree_path=str(self.root), session_id="s1", lease_epoch=2, started_at=10)
        self.assertTrue(first.is_file())
        self.assertEqual(record["schema"], REGISTERED_LAUNCH_SCHEMA)
        self.assertEqual(load_registered_attempt_launch(self.root, "dsp-abc:a1"), record)

    def test_path_traversal_and_unsafe_attempt_ids_rejected(self):
        for bad in ("../evil", "a/b", "a\\b", "", "   ", "bad\x00id", "x..y"):
            with self.subTest(attempt_id=bad):
                with self.assertRaises(ValueError):
                    resolve_attempt_launch_path(self.root, bad)
                self.assertIsNone(load_registered_attempt_launch(self.root, bad))

    def test_terminated_mark_keeps_record_readable(self):
        register_attempt_launch(
            self.root, attempt_id="dsp-abc:a1", owner_pid=1234, create_time_ns=99,
            worktree_path=str(self.root), lease_epoch=2, started_at=10)
        marked = mark_attempt_launch_terminated(
            self.root, "dsp-abc:a1", exit_code=0, finished_at=55)
        self.assertTrue(marked["terminated"])
        self.assertEqual((marked["exit_code"], marked["finished_at"]), (0, 55))
        loaded = load_registered_attempt_launch(self.root, "dsp-abc:a1")
        self.assertEqual(loaded, marked)
        self.assertIsNone(mark_attempt_launch_terminated(self.root, "missing"))


class BoundStopProofTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="c1d-proof-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.inspector = {
            "alive_fn": lambda pid: False,
            "create_time_fn": lambda pid: 555,
            "descendants_fn": lambda pid: [],
            "terminate_pid_fn": lambda pid: None,
        }

    def _register(self, attempt_id="dsp-abc:a1", lease_epoch=3):
        return register_attempt_launch(
            self.root, attempt_id=attempt_id, owner_pid=43210, create_time_ns=555,
            worktree_path=str(self.worktree), session_id="sess-1",
            lease_epoch=lease_epoch, started_at=10)

    def test_missing_launch_record_fails_closed_even_with_dead_pid(self):
        proof = issue_bound_stop_proof(
            self.root, "dsp-abc:a1", expected_lease_epoch=3,
            expected_worktree=str(self.worktree), inspector=self.inspector)
        self.assertEqual(proof["schema"], BOUND_STOP_PROOF_SCHEMA)
        self.assertFalse(proof["qualified_stop_proven"])
        self.assertEqual(proof["reason"], "launch_record_missing")
        self.assertEqual(proof["checked_count"], 0)
        self.assertIsNone(proof["bound_identity"])
        valid, reason = validate_bound_stop_proof(
            proof, expected_attempt_id="dsp-abc:a1")
        self.assertFalse(valid)
        self.assertEqual(reason, "stop_not_proven")

    def test_zero_checked_count_always_fails_closed(self):
        self._register()
        fake_raw = {"qualified_stop_proven": True, "checked_count": 0,
                    "reason": "verified_stopped", "unproven_pids": []}
        with mock.patch.object(pts, "verify_or_terminate_process_set", return_value=fake_raw):
            proof = issue_bound_stop_proof(self.root, "dsp-abc:a1", inspector=self.inspector)
        self.assertFalse(proof["qualified_stop_proven"])
        self.assertEqual(proof["checked_count"], 0)
        self.assertEqual(proof["reason"], "checked_count_zero")
        self.assertFalse(validate_bound_stop_proof(proof, expected_attempt_id="dsp-abc:a1")[0])

    def test_lease_epoch_and_worktree_mismatch_fail_closed(self):
        self._register(lease_epoch=3)
        wrong_epoch = issue_bound_stop_proof(
            self.root, "dsp-abc:a1", expected_lease_epoch=4, inspector=self.inspector)
        self.assertFalse(wrong_epoch["qualified_stop_proven"])
        self.assertEqual(wrong_epoch["reason"], "lease_epoch_mismatch")
        self.assertEqual(wrong_epoch["checked_count"], 0)
        wrong_tree = issue_bound_stop_proof(
            self.root, "dsp-abc:a1", expected_worktree=str(self.root / "other"),
            inspector=self.inspector)
        self.assertFalse(wrong_tree["qualified_stop_proven"])
        self.assertEqual(wrong_tree["reason"], "worktree_mismatch")
        self.assertEqual(wrong_tree["checked_count"], 0)
        other = str(self.root / "other")
        self.assertEqual(
            validate_bound_stop_proof(
                {"schema": BOUND_STOP_PROOF_SCHEMA, "attempt_id": "dsp-abc:a1",
                 "qualified_stop_proven": True, "checked_count": 1, "owner_pid": 43210,
                 "create_time_ns": 555, "lease_epoch": 3, "worktree_path": str(self.worktree)},
                expected_attempt_id="dsp-abc:a1", expected_worktree=other)[1],
            "worktree_mismatch")

    def test_registered_launch_yields_full_bound_identity(self):
        self._register(lease_epoch=3)
        proof = issue_bound_stop_proof(
            self.root, "dsp-abc:a1", expected_lease_epoch=3,
            expected_worktree=str(self.worktree), inspector=self.inspector)
        self.assertTrue(proof["qualified_stop_proven"])
        self.assertEqual(proof["reason"], "verified_stopped")
        self.assertGreaterEqual(proof["checked_count"], 1)
        self.assertEqual(proof["unproven_pids"], [])
        self.assertEqual(
            (proof["attempt_id"], proof["owner_pid"], proof["create_time_ns"],
             proof["lease_epoch"], proof["session_id"]),
            ("dsp-abc:a1", 43210, 555, 3, "sess-1"))
        self.assertEqual(Path(proof["worktree_path"]).resolve(), self.worktree.resolve())
        self.assertEqual(proof["bound_identity"]["owner_pid"], 43210)
        self.assertIsNotNone(proof["registered_launch_digest"])
        self.assertEqual(
            validate_bound_stop_proof(
                proof, expected_attempt_id="dsp-abc:a1", expected_lease_epoch=3,
                expected_worktree=str(self.worktree)),
            (True, "valid"))

    def test_existing_verify_api_remains_backward_compatible(self):
        dead = verify_or_terminate_process_set(
            [{"pid": 10, "create_time_ns": 5}], alive_fn=lambda pid: False,
            create_time_fn=lambda pid: 5, descendants_fn=lambda pid: [],
            terminate_pid_fn=lambda pid: None)
        self.assertEqual(
            (dead["qualified_stop_proven"], dead["reason"], dead["checked_count"]),
            (True, "verified_stopped", 1))
        terminated = []
        live = verify_or_terminate_process_set(
            [{"pid": 11, "create_time_ns": 5}], alive_fn=lambda pid: True,
            create_time_fn=lambda pid: 5, descendants_fn=lambda pid: [],
            terminate_pid_fn=terminated.append, terminate=False)
        self.assertFalse(live["qualified_stop_proven"])
        self.assertEqual((live["reason"], live["unproven_pids"]),
                         ("descendant_still_alive", [11]))
        self.assertEqual(terminated, [])


class LaunchExecutorBindingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="c1d-exec-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {
            "SYNODX_WATCHDOG_TELEMETRY_PATH": str(self.root / "telemetry.json")})
        env.start()
        self.addCleanup(env.stop)

    def _launch(self, **overrides):
        watched = (self.root / "stdout.txt", self.root / "stderr.txt", self.root / "reply.txt")
        options = {
            "executor": {"pool": "p", "argv_template": ["x"], "timeout_sec": 5},
            "argv": ["x"], "project_root": self.root, "prompt_text": "prompt",
            "cancel_event": None, "started": time.monotonic(), "timeout": 5.0,
            "idle": None, "watched": watched,
            "descendants_fn": lambda pid: [],
            "stop_proof_fn": lambda records: {
                "qualified_stop_proven": True, "reason": "verified_stopped",
                "unproven_pids": [], "checked_count": len(records)},
        }
        options.update(overrides)
        return launch_executor_process(**options)

    def test_launch_persists_registration_and_marks_terminated(self):
        proc = _FakeProc(43210, 0)
        binding = {"attempt_id": "dsp-abc:a1", "project_root": str(self.root),
                   "worktree_path": str(self.root), "session_id": "s1",
                   "lease_epoch": 5, "started_at": 77}
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=888):
            outcome = self._launch(spawn_fn=lambda *args: proc,
                                   attempt_launch_record=binding)
        self.assertEqual((outcome[0], outcome[1]), ("exited", 0))
        record = load_registered_attempt_launch(self.root, "dsp-abc:a1")
        self.assertIsNotNone(record)
        self.assertEqual(
            (record["owner_pid"], record["create_time_ns"], record["lease_epoch"],
             record["session_id"], record["worktree_path"]),
            (43210, 888, 5, "s1", str(self.root)))
        self.assertTrue(record["terminated"])
        self.assertEqual(record["exit_code"], 0)
        self.assertIsNotNone(record["finished_at"])

    def test_alias_binding_and_backward_compatible_default_launch(self):
        proc = _FakeProc(43211, 0)
        alias = {"attempt_id": "dsp-abc:a2", "cwd": str(self.root),
                 "worktree": str(self.root)}
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=999):
            self._launch(spawn_fn=lambda *args: proc, launch_binding=alias)
        self.assertIsNotNone(load_registered_attempt_launch(self.root, "dsp-abc:a2"))
        legacy_proc = _FakeProc(43212, 0)
        with mock.patch.object(mep, "_pid_create_time_ns", return_value=1000):
            outcome = self._launch(spawn_fn=lambda *args: legacy_proc)
        self.assertEqual((outcome[0], outcome[1]), ("exited", 0))
        before = {path.name for path in self.root.rglob("*")}
        self.assertNotIn("dsp-abc_default", " ".join(before))


if __name__ == "__main__":
    unittest.main()
