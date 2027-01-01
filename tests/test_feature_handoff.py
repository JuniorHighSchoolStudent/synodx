"""Unit tests for the single-use trusted wave write-back handoff barrier."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from synodx.orchestration.scheduler.feature_handoff import WaveHandoff
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_role_handshakes import scheduler_write_claim_scope


class WaveHandoffTests(unittest.TestCase):
    PATHS = ("src/a.py", "src/b.py")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "project"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
        (self.root / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _digest(self, label: str) -> str:
        return hashlib.sha256(label.encode("utf-8")).hexdigest()

    def _handoff(
        self, key: str, *, payload: str | None = None, paths=None,
    ) -> WaveHandoff:
        return WaveHandoff(
            self.root,
            wave_key=key,
            payload_digest=payload or self._digest("payload"),
            paths=self.PATHS if paths is None else paths,
        )

    def _record(self, key: str) -> dict:
        path = resolve_project_runtime_dir(self.root) / "wave-handoff" / f"{key}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_reserve_duplicate_digest_conflict_and_projection(self) -> None:
        key, payload = self._digest("reserve"), self._digest("payload-r")
        with self.assertRaises(ValueError):
            WaveHandoff(self.root, wave_key="bad", payload_digest=payload, paths=self.PATHS)
        with self.assertRaises(ValueError):
            WaveHandoff(
                self.root, wave_key=key, payload_digest="A" * 64, paths=self.PATHS,
            )
        with self.assertRaises(ValueError):
            WaveHandoff(
                self.root, wave_key=key, payload_digest=payload, paths=["../escape.py"],
            )
        first = self._handoff(key, payload=payload)
        self.assertEqual(first.reserve(), {
            "ok": True, "code": "ok", "state": "reserved", "generation": 1,
        })
        duplicate = first.reserve()
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["code"], "wave_handoff_hold")
        self.assertEqual(duplicate["status"], "hold")
        second = self._handoff(key, payload=payload)
        self.assertEqual(second.reserve()["code"], "wave_handoff_hold")
        record = self._record(key)
        self.assertEqual(record["generation"], 1)
        self.assertEqual(len(record["nonce"]), 64)
        raw_text = (resolve_project_runtime_dir(self.root) / "wave-handoff" / f"{key}.json").read_text(
            encoding="utf-8",
        )
        self.assertNotIn(str(self.root), raw_text)
        for forbidden in ("command", "prompt", "log"):
            self.assertNotIn(forbidden, record)
        wrong = self._handoff(key, payload=self._digest("payload-other"))
        rejected = wrong.reserve()
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "wave_handoff_payload_digest_conflict")
        self.assertEqual(self._record(key)["nonce"], record["nonce"])
        other_paths = self._handoff(
            key, payload=payload, paths=("src/a.py", "src/c.py"),
        )
        self.assertEqual(other_paths.reserve()["code"], "wave_handoff_paths_conflict")

    def test_bind_requires_active_covering_scheduler_lease(self) -> None:
        key = self._digest("bind")
        handoff = self._handoff(key)
        self.assertTrue(handoff.reserve()["ok"])
        early = handoff.publish(lambda: (None, ["src/a.py"], []))
        self.assertIsInstance(early[0], dict)
        self.assertTrue(early[0]["code"])
        self.assertEqual((early[1], early[2]), ([], []))
        missing = handoff.bind("sched-missing")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "wave_handoff_lease_not_active")
        partial_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, ["src/other.py"], wave_control=partial_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            partial = handoff.bind(partial_ctl["lease_id"])
            self.assertFalse(partial["ok"])
            self.assertEqual(partial["code"], "wave_handoff_lease_not_active")
        lease_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, ["src"], wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            bound = handoff.bind(lease_ctl["lease_id"])
            self.assertEqual(bound, {"ok": True, "code": "ok", "state": "running"})
            again = handoff.bind(lease_ctl["lease_id"])
            self.assertFalse(again["ok"])
            self.assertEqual(again["code"], "wave_handoff_state_not_reserved")
            published = handoff.publish(lambda: (None, ["src/a.py"], []))
            self.assertEqual(published, (None, ["src/a.py"], []))

    def test_publish_success_once_projection_and_replay_hold(self) -> None:
        key = self._digest("publish-once")
        handoff = self._handoff(key)
        self.assertTrue(handoff.reserve()["ok"])
        calls: list[int] = []
        changed, deleted = ["src/a.py"], ["src/b.py"]

        def writeback() -> tuple:
            calls.append(1)
            return None, changed, deleted

        lease_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(handoff.bind(lease_ctl["lease_id"])["ok"])
            result = handoff.publish(writeback)
            self.assertEqual(result, (None, changed, deleted))
            self.assertIs(result[1], changed)
            self.assertIs(result[2], deleted)
            self.assertEqual(calls, [1])
            replay = handoff.publish(writeback)
            self.assertFalse(replay[0] is None)
            self.assertEqual((replay[1], replay[2]), ([], []))
            self.assertEqual(calls, [1])
            record = self._record(key)
            self.assertEqual(record["state"], "completed")
            self.assertEqual(record["changed"], changed)
            self.assertEqual(record["deleted"], deleted)
        late = self._handoff(key)
        late_reserve = late.reserve()
        self.assertFalse(late_reserve["ok"])
        self.assertEqual(late_reserve["code"], "wave_handoff_hold")
        self.assertEqual(late_reserve["state"], "completed")
        self.assertEqual(late_reserve["projection"], {
            "changed": changed, "deleted": deleted,
        })
        late_publish = late.publish(lambda: (None, ["src/a.py"], []))
        self.assertIsInstance(late_publish[0], dict)

    def test_cancel_blocks_publish_and_serializes_with_writeback(self) -> None:
        key = self._digest("cancel")
        handoff = self._handoff(key)
        self.assertTrue(handoff.reserve()["ok"])
        lease_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(handoff.bind(lease_ctl["lease_id"])["ok"])
            self.assertEqual(handoff.cancel(), {
                "ok": True, "code": "ok", "state": "hold", "cancelled": True,
            })
            called: list[int] = []
            rejected = handoff.publish(lambda: (called.append(1), [], [])[0])
            self.assertFalse(rejected[0] is None)
            self.assertEqual((rejected[1], rejected[2]), ([], []))
            self.assertEqual(called, [])
            self.assertFalse(handoff.cancel()["ok"])
            self.assertEqual(self._record(key)["state"], "hold")

        serial_key = self._digest("serial")
        serial = self._handoff(serial_key)
        self.assertTrue(serial.reserve()["ok"])
        started, release, cancel_entered = (
            threading.Event(), threading.Event(), threading.Event(),
        )
        counts = {"calls": 0}
        publish_result: list[tuple] = []
        cancel_result: list[dict] = []

        def callback() -> tuple:
            counts["calls"] += 1
            started.set()
            self.assertTrue(release.wait(timeout=10))
            return None, ["src/a.py"], []

        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(serial.bind(lease_ctl["lease_id"])["ok"])
            pub_thread = threading.Thread(
                target=lambda: publish_result.append(serial.publish(callback)),
            )
            cancel_thread = threading.Thread(
                target=lambda: (
                    cancel_entered.set(), cancel_result.append(serial.cancel()),
                ),
            )
            pub_thread.start()
            self.assertTrue(started.wait(timeout=10))
            cancel_thread.start()
            self.assertTrue(cancel_entered.wait(timeout=10))
            time.sleep(0.05)
            release.set()
            pub_thread.join(timeout=10)
            cancel_thread.join(timeout=10)
            self.assertFalse(pub_thread.is_alive())
            self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(publish_result, [(None, ["src/a.py"], [])])
        self.assertEqual(counts["calls"], 1)
        self.assertEqual(len(cancel_result), 1)
        self.assertFalse(cancel_result[0]["ok"])
        self.assertEqual(cancel_result[0]["code"], "wave_handoff_not_cancellable")
        self.assertEqual(self._record(serial_key)["state"], "completed")

    def test_callback_exception_quarantines_and_no_retry(self) -> None:
        key = self._digest("exception")
        handoff = self._handoff(key)
        self.assertTrue(handoff.reserve()["ok"])
        lease_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(handoff.bind(lease_ctl["lease_id"])["ok"])
            calls: list[int] = []

            def failing() -> tuple:
                calls.append(1)
                raise RuntimeError("writeback failed")

            first = handoff.publish(failing)
            self.assertIsInstance(first[0], dict)
            self.assertEqual(first[0]["code"], "wave_handoff_callback_exception")
            self.assertEqual((first[1], first[2]), ([], []))
            second = handoff.publish(failing)
            self.assertIsInstance(second[0], dict)
            self.assertEqual((second[1], second[2]), ([], []))
            self.assertEqual(calls, [1])
            self.assertEqual(self._record(key)["state"], "quarantine")

    def test_lost_lease_callback_conflict_and_concurrent_reserve(self) -> None:
        lost_key = self._digest("lost-lease")
        lost = self._handoff(lost_key)
        self.assertTrue(lost.reserve()["ok"])
        lease_ctl: dict = {}
        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(lost.bind(lease_ctl["lease_id"])["ok"])
        called: list[int] = []
        no_lease = lost.publish(lambda: (called.append(1), [], [])[0])
        self.assertEqual(no_lease[0]["code"], "wave_handoff_lease_not_active")
        self.assertEqual((no_lease[1], no_lease[2]), ([], []))
        self.assertEqual(called, [])
        self.assertEqual(self._record(lost_key)["state"], "quarantine")
        self.assertFalse(lost.publish(lambda: (None, [], []))[0] is None)

        conflict_key = self._digest("callback-conflict")
        conflict_handoff = self._handoff(conflict_key)
        self.assertTrue(conflict_handoff.reserve()["ok"])
        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(conflict_handoff.bind(lease_ctl["lease_id"])["ok"])
            calls = []
            returned = conflict_handoff.publish(
                lambda: ({"code": "merge_conflict", "detail": "kept"}, ["x"], []),
            )
            self.assertEqual(returned, ({"code": "merge_conflict", "detail": "kept"}, [], []))
            self.assertEqual(self._record(conflict_key)["state"], "hold")
            repeated = conflict_handoff.publish(lambda: (calls.append(1), [], [])[0])
            self.assertFalse(repeated[0] is None)
            self.assertEqual(calls, [])

        concurrent_key = self._digest("concurrent-reserve")
        workers = 6
        barrier = threading.Barrier(workers)
        results: list[tuple[int, dict]] = []
        instances = [self._handoff(concurrent_key) for _ in range(workers)]
        lock = threading.Lock()

        def reserve_one(index: int) -> None:
            barrier.wait(timeout=10)
            outcome = instances[index].reserve()
            with lock:
                results.append((index, outcome))

        threads = [
            threading.Thread(target=reserve_one, args=(i,)) for i in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        winners = [index for index, outcome in results if outcome["ok"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(results), workers)
        self.assertEqual(
            sorted(outcome["code"] for _, outcome in results if not outcome["ok"]),
            ["wave_handoff_hold"] * (workers - 1),
        )
        self.assertEqual(self._record(concurrent_key)["generation"], 1)

    def test_concurrent_publish_runs_callback_once(self) -> None:
        key = self._digest("concurrent-publish")
        handoff = self._handoff(key)
        self.assertTrue(handoff.reserve()["ok"])
        lease_ctl: dict = {}
        barrier = threading.Barrier(4)
        counts = {"calls": 0}
        outcomes: list[tuple] = []
        lock = threading.Lock()

        def callback() -> tuple:
            with lock:
                counts["calls"] += 1
            time.sleep(0.01)
            return None, ["src/a.py"], []

        def publish_one() -> None:
            barrier.wait(timeout=10)
            outcome = handoff.publish(callback)
            with lock:
                outcomes.append(outcome)

        with scheduler_write_claim_scope(
            self.root, list(self.PATHS), wave_control=lease_ctl,
        ) as conflict:
            self.assertIsNone(conflict)
            self.assertTrue(handoff.bind(lease_ctl["lease_id"])["ok"])
            threads = [threading.Thread(target=publish_one) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
        self.assertEqual(counts["calls"], 1)
        self.assertEqual(len(outcomes), 4)
        successes = [item for item in outcomes if item[0] is None]
        rejections = [item for item in outcomes if item[0] is not None]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(rejections), 3)
        self.assertTrue(all(item[0]["code"] for item in rejections))
        self.assertTrue(all((item[1], item[2]) == ([], []) for item in rejections))
        self.assertEqual(self._record(key)["state"], "completed")


if __name__ == "__main__":
    unittest.main()
