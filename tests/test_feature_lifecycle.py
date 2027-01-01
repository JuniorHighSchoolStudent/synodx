"""Unit tests for the single-task feature lifecycle service."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.orchestration.scheduler.feature_lifecycle import (
    EVENT_RETENTION,
    apply_feature_command,
    read_feature,
)

SHA = "a" * 64
TASK = "task-1"


def _make_dir_link(link: Path, target: Path) -> bool:
    if os.name == "nt":
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        if done.returncode == 0 and link.exists():
            return True
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


class FeatureLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()

    def _state_file(self, task_id: str = TASK) -> Path:
        return self.root / ".synodx" / "feature-lifecycle" / f"{task_id}.json"

    def _apply(self, command_id: str, expected: int, action: str, payload=None, *, task_id=TASK):
        return apply_feature_command(
            self.root,
            task_id=task_id,
            command_id=command_id,
            expected_revision=expected,
            action=action,
            payload={} if payload is None else payload,
        )

    def _assert_envelope(self, result: dict) -> None:
        self.assertIsInstance(result, dict)
        for key in ("ok", "code", "revision"):
            self.assertIn(key, result)
        self.assertIsInstance(result["ok"], bool)
        self.assertIsInstance(result["code"], str)
        self.assertIsInstance(result["revision"], int)

    def test_create_read_and_lifecycle_transitions(self) -> None:
        missing = read_feature(self.root, task_id=TASK)
        self._assert_envelope(missing)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "feature_not_found")
        self.assertEqual(missing["revision"], 0)

        created = self._apply("cmd-1", 0, "create", {"feature_id": "feat-1"})
        self._assert_envelope(created)
        self.assertEqual(created, {"ok": True, "code": "ok", "revision": 1, "state": "active"})

        snap = read_feature(self.root, task_id=TASK)
        self._assert_envelope(snap)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["revision"], 1)
        self.assertFalse(snap["gap"])
        self.assertEqual(snap["snapshot"]["state"], "active")
        self.assertEqual(snap["snapshot"]["feature_id"], "feat-1")
        self.assertIsNone(snap["snapshot"]["plan"])
        self.assertFalse(snap["snapshot"]["acceptance_requested"])
        self.assertEqual([e["revision"] for e in snap["events"]], [1])
        self.assertNotIn("approved", snap["snapshot"])

        paused = self._apply("cmd-2", 1, "pause")
        self.assertEqual((paused["ok"], paused["revision"]), (True, 2))
        self.assertEqual(read_feature(self.root, task_id=TASK)["snapshot"]["state"], "paused")
        resumed = self._apply("cmd-3", 2, "resume")
        self.assertEqual((resumed["ok"], resumed["revision"]), (True, 3))
        self.assertEqual(read_feature(self.root, task_id=TASK)["snapshot"]["state"], "active")

        bound = self._apply("cmd-4", 3, "bind_plan", {"plan_id": "plan-1", "plan_sha256": SHA})
        self.assertEqual((bound["ok"], bound["revision"], bound["state"]), (True, 4, "plan_bound"))
        state = read_feature(self.root, task_id=TASK)
        self.assertEqual(state["snapshot"]["plan"], {"plan_id": "plan-1", "plan_sha256": SHA})
        self.assertEqual(state["snapshot"]["state"], "plan_bound")
        self.assertNotIn("approved", state["snapshot"])

        paused2 = self._apply("cmd-5", 4, "pause")
        self.assertTrue(paused2["ok"])
        resumed2 = self._apply("cmd-6", 5, "resume")
        self.assertTrue(resumed2["ok"])
        self.assertEqual(read_feature(self.root, task_id=TASK)["snapshot"]["state"], "plan_bound")

        requested = self._apply("cmd-7", 6, "request_acceptance")
        self.assertEqual((requested["ok"], requested["revision"], requested["state"]), (True, 7, "acceptance_requested"))
        final = read_feature(self.root, task_id=TASK)
        self.assertEqual(final["snapshot"]["state"], "acceptance_requested")
        self.assertTrue(final["snapshot"]["acceptance_requested"])
        self.assertNotIn("approved", final["snapshot"])
        self.assertNotIn("approved", final)

        terminal = self._apply("cmd-8", 7, "pause")
        self._assert_envelope(terminal)
        self.assertEqual((terminal["ok"], terminal["code"], terminal["revision"]), (False, "feature_invalid_transition", 7))

    def test_invalid_transitions_and_validation(self) -> None:
        bad = self._apply("cmd-1", 0, "resume")
        self.assertEqual((bad["ok"], bad["code"], bad["revision"]), (False, "feature_invalid_transition", 0))
        self.assertFalse(self._state_file().exists())

        unknown = self._apply("cmd-1", 0, "approve")
        self.assertEqual((unknown["ok"], unknown["code"]), (False, "feature_invalid_action"))
        for expected in (-1, True, "0", None):
            res = apply_feature_command(
                self.root, task_id=TASK, command_id="cmd-x",
                expected_revision=expected, action="create", payload={},
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "feature_invalid_expected_revision")

        self.assertTrue(self._apply("cmd-create", 0, "create")["ok"])
        self.assertEqual(self._apply("cmd-a", 1, "resume")["code"], "feature_invalid_transition")
        self.assertEqual(self._apply("cmd-a", 1, "create")["code"], "feature_invalid_transition")

    def test_idempotent_replay_and_digest_conflict(self) -> None:
        first = self._apply("cmd-1", 0, "create", {"feature_id": "feat-1"})
        self.assertTrue(first["ok"])
        raw_before = self._state_file().read_bytes()
        replay = self._apply("cmd-1", 0, "create", {"feature_id": "feat-1"})
        self.assertEqual(replay, first)
        self.assertEqual(self._state_file().read_bytes(), raw_before)

        second = self._apply("cmd-2", 1, "pause")
        self.assertTrue(second["ok"])
        raw_after_second = self._state_file().read_bytes()
        replay_old = self._apply("cmd-1", 0, "create", {"feature_id": "feat-1"})
        self.assertEqual(replay_old, first)
        self.assertEqual(self._state_file().read_bytes(), raw_after_second)

        conflict = self._apply("cmd-2", 1, "resume")
        self._assert_envelope(conflict)
        self.assertEqual((conflict["ok"], conflict["code"], conflict["revision"]), (False, "feature_command_conflict", 2))
        conflict_payload = self._apply("cmd-1", 0, "create", {"feature_id": "feat-2"})
        self.assertEqual((conflict_payload["ok"], conflict_payload["code"], conflict_payload["revision"]), (False, "feature_command_conflict", 2))
        self.assertEqual(read_feature(self.root, task_id=TASK)["revision"], 2)

    def test_revision_conflict_rejects_stale_writes(self) -> None:
        self.assertTrue(self._apply("cmd-1", 0, "create")["ok"])
        stale = self._apply("cmd-2", 0, "pause")
        self.assertEqual((stale["ok"], stale["code"], stale["revision"]), (False, "feature_revision_conflict", 1))
        ahead = self._apply("cmd-3", 5, "pause")
        self.assertEqual((ahead["ok"], ahead["code"], ahead["revision"]), (False, "feature_revision_conflict", 1))
        self.assertEqual(read_feature(self.root, task_id=TASK)["revision"], 1)

    def test_payload_whitelist_and_no_plan_approval(self) -> None:
        rejected_payloads = [
            ("create", {"feature_id": "ok", "text": "raw prompt"}),
            ("create", {"feature_id": "C:\\secret\\path"}),
            ("create", {"feature_id": "../escape"}),
            ("create", {"feature_id": "ok", "path": "/etc/passwd"}),
            ("bind_plan", {"plan_id": "plan-1"}),
            ("bind_plan", {"plan_id": "plan-1", "plan_sha256": "g" * 64}),
            ("bind_plan", {"plan_id": "plan-1", "plan_sha256": SHA, "approved": True}),
            ("bind_plan", {"plan_id": "plan/1", "plan_sha256": SHA}),
            ("pause", {"reason": "operator"}),
            ("resume", {"token": "secret"}),
            ("request_acceptance", {"note": "text"}),
        ]
        for action, payload in rejected_payloads:
            res = self._apply("cmd-bad", 0, action, payload)
            self.assertFalse(res["ok"], msg=(action, payload))
            self.assertIn(res["code"], {"feature_invalid_payload", "feature_invalid_transition"})
        self.assertFalse(self._state_file().exists())

        self.assertTrue(self._apply("cmd-1", 0, "create")["ok"])
        res = self._apply("cmd-2", 1, "pause", {"reason": "x"})
        self.assertEqual((res["ok"], res["code"]), (False, "feature_invalid_payload"))
        res = self._apply("cmd-3", 1, "bind_plan", {"plan_id": "plan-1", "plan_sha256": SHA, "raw": "x"})
        self.assertEqual((res["ok"], res["code"]), (False, "feature_invalid_payload"))
        self.assertEqual(read_feature(self.root, task_id=TASK)["revision"], 1)
        raw = self._state_file().read_text(encoding="utf-8")
        self.assertNotIn("raw prompt", raw)
        self.assertNotIn("secret", raw)
        self.assertNotIn("passwd", raw)

    def test_path_identifiers_and_reparse_points_rejected(self) -> None:
        bad_ids = ["../outside", "a/b", "a\\b", "", "..", ".", "x" * 65, "task.json", "-lead", None]
        for task_id in bad_ids:
            res = apply_feature_command(
                self.root, task_id=task_id, command_id="cmd-1",
                expected_revision=0, action="create", payload={},
            )
            self._assert_envelope(res)
            self.assertEqual(res["code"], "feature_invalid_task_id", msg=repr(task_id))
            read = read_feature(self.root, task_id=task_id)
            self.assertEqual(read["code"], "feature_invalid_task_id", msg=repr(task_id))
        self.assertFalse((self.root / ".synodx").exists())

        self.assertTrue(self._apply("cmd-1", 0, "create")["ok"])
        for command_id in ("../x", "a/b", "", "x" * 65, None):
            res = apply_feature_command(
                self.root, task_id=TASK, command_id=command_id,
                expected_revision=1, action="pause", payload={},
            )
            self.assertEqual(res["code"], "feature_invalid_command_id", msg=repr(command_id))

        file_root = Path(self._tmp.name) / "not-a-dir"
        file_root.write_text("x", encoding="utf-8")
        self.assertEqual(
            apply_feature_command(file_root, task_id=TASK, command_id="c", expected_revision=0, action="create", payload={})["code"],
            "feature_invalid_root",
        )
        self.assertEqual(read_feature(Path(self._tmp.name) / "missing", task_id=TASK)["code"], "feature_invalid_root")

        link_root = Path(self._tmp.name) / "link-root"
        target_root = Path(self._tmp.name) / "real-root"
        target_root.mkdir()
        self.assertTrue(_make_dir_link(link_root, target_root))
        res = apply_feature_command(link_root, task_id=TASK, command_id="cmd-1", expected_revision=0, action="create", payload={})
        self.assertEqual((res["ok"], res["code"], res["revision"]), (False, "feature_path_rejected", 0))

        reparse_root = Path(self._tmp.name) / "reparse-project"
        reparse_root.mkdir()
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        self.assertTrue(_make_dir_link(reparse_root / ".synodx", outside))
        res = apply_feature_command(reparse_root, task_id=TASK, command_id="cmd-1", expected_revision=0, action="create", payload={})
        self.assertEqual((res["ok"], res["code"]), (False, "feature_path_rejected"))
        read = read_feature(reparse_root, task_id=TASK)
        self.assertEqual(read["code"], "feature_path_rejected")
        self.assertFalse((outside / "feature-lifecycle").exists())

    def test_event_retention_gap_and_incremental_cursor(self) -> None:
        self.assertTrue(self._apply("cmd-0", 0, "create")["ok"])
        rev = 1
        for i in range(35):
            res = self._apply(f"pause-{i}", rev, "pause")
            self.assertTrue(res["ok"])
            rev += 1
            res = self._apply(f"resume-{i}", rev, "resume")
            self.assertTrue(res["ok"])
            rev += 1
        self.assertEqual(rev, 1 + 70)
        retained = read_feature(self.root, task_id=TASK, after=rev - EVENT_RETENTION)
        self.assertTrue(retained["ok"])
        self.assertFalse(retained["gap"])
        self.assertEqual(len(retained["events"]), EVENT_RETENTION)
        self.assertEqual(retained["events"][0]["revision"], rev - EVENT_RETENTION + 1)
        self.assertEqual(retained["events"][-1]["revision"], rev)
        self.assertEqual(retained["snapshot"]["revision"], rev)

        old = read_feature(self.root, task_id=TASK, after=0)
        self.assertTrue(old["ok"])
        self.assertTrue(old["gap"])
        self.assertIsInstance(old["snapshot"], dict)
        self.assertEqual(old["snapshot"]["revision"], rev)
        self.assertEqual(old["events"], [])

        boundary = read_feature(self.root, task_id=TASK, after=rev - EVENT_RETENTION)
        self.assertTrue(boundary["ok"])
        self.assertFalse(boundary["gap"])
        self.assertEqual(len(boundary["events"]), EVENT_RETENTION)
        self.assertEqual(boundary["events"][0]["revision"], rev - EVENT_RETENTION + 1)

        gap = read_feature(self.root, task_id=TASK, after=rev - EVENT_RETENTION - 1)
        self.assertTrue(gap["gap"])
        self.assertEqual(gap["events"], [])

        delta = read_feature(self.root, task_id=TASK, after=rev - 3)
        self.assertTrue(delta["ok"])
        self.assertFalse(delta["gap"])
        self.assertEqual([e["revision"] for e in delta["events"]], [rev - 2, rev - 1, rev])
        self.assertEqual(delta["snapshot"]["revision"], rev)

        empty = read_feature(self.root, task_id=TASK, after=rev)
        self.assertTrue(empty["ok"])
        self.assertFalse(empty["gap"])
        self.assertEqual(empty["events"], [])

        future = read_feature(self.root, task_id=TASK, after=rev + 1)
        self._assert_envelope(future)
        self.assertEqual((future["ok"], future["code"], future["revision"]), (False, "feature_cursor_ahead", rev))
        for cursor in (-1, True, "1", None):
            res = read_feature(self.root, task_id=TASK, after=cursor)
            self.assertEqual(res["code"], "feature_invalid_cursor", msg=repr(cursor))

    def test_wrong_action_type_and_cross_record_mismatch(self):
        self.assertEqual(self._apply("bad", 0, [])["code"], "feature_invalid_action")
        self.assertTrue(self._apply("init", 0, "create")["ok"])
        path = self._state_file()
        record = json.loads(path.read_bytes())
        record["events"][-1]["state"] = "plan_bound"
        path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(read_feature(self.root, task_id=TASK)["code"], "feature_corrupt")

    def test_corrupt_state_is_rejected_and_not_overwritten(self) -> None:
        self.assertTrue(self._apply("cmd-1", 0, "create")["ok"])
        target = self._state_file()
        broken = b"{not-json"
        target.write_bytes(broken)
        read = read_feature(self.root, task_id=TASK)
        self.assertEqual((read["ok"], read["code"], read["revision"]), (False, "feature_corrupt", 0))
        applied = self._apply("cmd-2", 1, "pause")
        self.assertEqual((applied["ok"], applied["code"], applied["revision"]), (False, "feature_corrupt", 0))
        self.assertEqual(target.read_bytes(), broken)

        other = "task-2"
        self.assertTrue(self._apply("cmd-1", 0, "create", task_id=other)["ok"])
        other_target = self._state_file(other)
        record = json.loads(other_target.read_text(encoding="utf-8"))
        record["events"] = []
        other_target.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(read_feature(self.root, task_id=other)["code"], "feature_corrupt")
        record = json.loads(other_target.read_text(encoding="utf-8"))
        record["events"] = [{"revision": 1, "command_id": "cmd-1", "action": "create", "state": "active"}]
        record["commands"]["cmd-1"]["receipt"]["ok"] = False
        other_target.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(read_feature(self.root, task_id=other)["code"], "feature_corrupt")
        self.assertFalse(self._apply("cmd-2", 1, "pause", task_id=other)["ok"])

    def test_concurrent_idempotent_and_competing_commands(self) -> None:
        self.assertTrue(self._apply("cmd-create", 0, "create")["ok"])
        workers = 8
        barrier = threading.Barrier(workers)

        def replay_one(_index: int) -> dict:
            barrier.wait(timeout=10)
            return self._apply("cmd-same", 1, "pause")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            receipts = list(pool.map(replay_one, range(workers)))
        self.assertTrue(all(r["ok"] and r["revision"] == 2 and r["state"] == "paused" for r in receipts))
        self.assertEqual(len({(r["code"], r["revision"], r["state"]) for r in receipts}), 1)
        snapshot = read_feature(self.root, task_id=TASK)
        self.assertEqual(snapshot["revision"], 2)
        self.assertEqual([e["revision"] for e in snapshot["events"]], [1, 2])

        self.assertTrue(self._apply("cmd-resume", 2, "resume")["ok"])
        barrier2 = threading.Barrier(workers)

        def race(index: int) -> dict:
            barrier2.wait(timeout=10)
            return self._apply(f"race-{index}", 3, "pause")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(race, range(workers)))
        winners = [r for r in outcomes if r["ok"]]
        losers = [r for r in outcomes if not r["ok"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual((winners[0]["revision"], winners[0]["state"]), (4, "paused"))
        self.assertEqual(len(losers), workers - 1)
        for loser in losers:
            self.assertEqual((loser["code"], loser["revision"]), ("feature_revision_conflict", 4))
        final = read_feature(self.root, task_id=TASK)
        self.assertEqual(final["revision"], 4)
        self.assertEqual(final["snapshot"]["state"], "paused")
        self.assertEqual([e["revision"] for e in final["events"]], [1, 2, 3, 4])

    def test_task_scoping_isolation(self) -> None:
        self.assertTrue(self._apply("cmd-1", 0, "create", {"feature_id": "feat-a"}, task_id="task-a")["ok"])
        self.assertTrue(self._apply("cmd-1", 0, "create", {"feature_id": "feat-b"}, task_id="task-b")["ok"])
        self.assertEqual(read_feature(self.root, task_id="task-a")["snapshot"]["feature_id"], "feat-a")
        self.assertEqual(read_feature(self.root, task_id="task-b")["snapshot"]["feature_id"], "feat-b")
        self.assertEqual(self._apply("cmd-2", 1, "pause", task_id="task-a")["revision"], 2)
        self.assertEqual(read_feature(self.root, task_id="task-b")["revision"], 1)


if __name__ == "__main__":
    unittest.main()
