"""Unit tests for crash-safe and compaction-safe commit-event deduplication (Slice 1B-1)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.storage.ledgers.store_handshake_events import (
    HANDSHAKE_EVENT_META_SCHEMA,
    HANDSHAKE_EVENT_SCHEMA,
    HandshakeEventLogError,
    _meta_path_for,
    append_commit_event_if_missing,
    append_handshake_event,
    default_handshake_events_path,
    publish_commit_event_if_missing_best_effort,
    read_handshake_events,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


class CommitEventDedupStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name).resolve()
        (self.root / ".git").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_injective_meta_paths_and_reserved_name_rejection(self):
        base = self.root / ".git" / "synodx" / "handshakes"
        self.assertEqual(_meta_path_for(base / "events.jsonl"), base / "events-meta.json")
        self.assertEqual(_meta_path_for(base / "events.txt"), base / "events.txt.meta.json")
        self.assertEqual(_meta_path_for(base / "custom.jsonl"), base / "custom.jsonl.meta.json")
        self.assertNotEqual(_meta_path_for(base / "events.jsonl"), _meta_path_for(base / "events.txt"))
        for bad in ("events-meta.json", "EVENTS-META.JSON", "foo.meta.json", "foo.META.JSON", "events.jsonl.lock", "foo.LOCK"):
            with self.assertRaises(HandshakeEventLogError) as ctx:
                _meta_path_for(base / bad)
            self.assertEqual(ctx.exception.code, "invalid_events_path")

    def test_idempotent_commit_dedup_survives_compaction_and_legacy_4_field_meta(self):
        ev_path = default_handshake_events_path(self.root)
        meta_path = _meta_path_for(ev_path)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        # Seed legacy 4-field events-meta.json without seen_commit_events
        meta_path.write_text(json.dumps({
            "schema": HANDSHAKE_EVENT_META_SCHEMA, "last_seq": 0, "oldest_seq": 0, "compacted_through_seq": 0,
        }), encoding="utf-8")
        rec1, created1 = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A, max_events=2,
        )
        self.assertTrue(created1)
        self.assertEqual(rec1["seq"], 1)
        # Live duplicate returns existing row and created=False
        rec_dup, created_dup = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A, max_events=2,
        )
        self.assertFalse(created_dup)
        self.assertEqual(rec_dup["seq"], 1)
        # Distinct event_type on same commit_sha is NOT deduped
        rec_close, created_close = append_commit_event_if_missing(
            self.root, event_type="slice_closeout_committed", project_id="proj-1", commit_sha=SHA_A, max_events=2,
        )
        self.assertTrue(created_close)
        self.assertEqual(rec_close["seq"], 2)
        # Push seq=1 out via ordinary compaction
        append_handshake_event(self.root, event_type="handshake_offered", project_id="proj-1", max_events=2)
        append_handshake_event(self.root, event_type="handshake_acked", project_id="proj-1", max_events=2)
        batch = read_handshake_events(self.root)
        self.assertEqual([e["seq"] for e in batch["events"]], [3, 4])
        # Compacted commit event STILL deduplicates cleanly!
        rec_after, created_after = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A, max_events=2,
        )
        self.assertIsNone(rec_after)
        self.assertFalse(created_after)

    def test_pre_flush_crash_and_post_jsonl_crash_recovery(self):
        # 1. Crash BEFORE events.jsonl rewrite: retry must still write once!
        with mock.patch("synodx.storage.ledgers.store_handshake_events.open", side_effect=OSError("disk crash")):
            with self.assertRaises(OSError):
                append_commit_event_if_missing(
                    self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A,
                )
        rec, created = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A,
        )
        self.assertTrue(created)
        self.assertEqual(rec["seq"], 1)
        # 2. Crash AFTER events.jsonl append (before final meta flush), then ordinary compaction runs:
        # pre_seen backfill MUST persist SHA_B before compacting events.jsonl so retry deduplicates!
        real_write_meta = __import__(
            "synodx.storage.ledgers.store_handshake_events", fromlist=["_write_meta_unlocked"]
        )._write_meta_unlocked
        fail_once = {"done": False}

        def flaky_meta(*args, **kwargs):
            if not fail_once["done"]:
                fail_once["done"] = True
                raise OSError("meta crash after jsonl append")
            return real_write_meta(*args, **kwargs)

        with mock.patch("synodx.storage.ledgers.store_handshake_events._write_meta_unlocked", side_effect=flaky_meta):
            with self.assertRaises(OSError):
                append_commit_event_if_missing(
                    self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_B, max_events=10,
                )
        # Now compact down to max_events=1 via ordinary event
        append_handshake_event(self.root, event_type="handshake_offered", project_id="proj-1", max_events=1)
        rec_b, created_b = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_B, max_events=1,
        )
        self.assertFalse(created_b)
        self.assertIsNone(rec_b)

    def test_missing_trailing_newline_and_malformed_historical_event_type(self):
        ev_path = default_handshake_events_path(self.root)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        # Historical line with non-string event_type=[] and NO trailing newline
        line = json.dumps({
            "schema": HANDSHAKE_EVENT_SCHEMA, "seq": 1, "event_type": ["weird"],
            "project_id": "proj-1", "commit_sha": SHA_A, "timestamp": 1,
        })
        ev_path.write_bytes(line.encode("utf-8"))
        rec, created = append_commit_event_if_missing(
            self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A,
        )
        self.assertTrue(created)
        self.assertEqual(rec["seq"], 2)
        self.assertTrue(ev_path.read_bytes().endswith(b"\n"))

    def test_strict_lstat_permission_error_and_input_validation_and_best_effort(self):
        ev_path = default_handshake_events_path(self.root)
        meta_path = _meta_path_for(ev_path)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        ev_path.write_text("", encoding="utf-8")
        # Invalid inputs rejected fail-closed
        for kwargs, code in (
            ({"event_type": "other", "project_id": "p", "commit_sha": SHA_A}, "invalid_commit_event_type"),
            ({"event_type": "git_head_advanced", "project_id": " p ", "commit_sha": SHA_A}, "invalid_project_id"),
            ({"event_type": "git_head_advanced", "project_id": "p", "commit_sha": "BAD"}, "invalid_commit_sha"),
            ({"event_type": "git_head_advanced", "project_id": "p", "commit_sha": SHA_A, "max_events": False}, "invalid_max_events"),
        ):
            with self.assertRaises(HandshakeEventLogError) as ctx:
                append_commit_event_if_missing(self.root, **kwargs)
            self.assertEqual(ctx.exception.code, code)
            r, c, err = publish_commit_event_if_missing_best_effort(self.root, **kwargs)
            self.assertIsNone(r)
            self.assertFalse(c)
            self.assertEqual(err, code)
        # os.lstat PermissionError on events.jsonl or events-meta.json leaves disk untouched
        real_lstat = os.lstat

        def deny_meta(path, *a, **kw):
            if Path(path) == meta_path:
                raise PermissionError("locked meta")
            return real_lstat(path, *a, **kw)

        with mock.patch("synodx.storage.ledgers.store_handshake_events.os.lstat", side_effect=deny_meta):
            with self.assertRaises(HandshakeEventLogError) as ctx:
                append_commit_event_if_missing(
                    self.root, event_type="git_head_advanced", project_id="p", commit_sha=SHA_A,
                )
            self.assertEqual(ctx.exception.code, "handshake_event_meta_corrupt")
        self.assertEqual(ev_path.read_text(encoding="utf-8"), "")

    def test_bounded_seen_commit_events_eviction_and_compaction_cursor_gap(self):
        from synodx.storage.ledgers import store_handshake_events as mod

        shas = [f"{i:040x}" for i in range(1, 6)]
        with mock.patch.object(mod, "DEFAULT_MAX_SEEN_COMMIT_EVENTS", 3):
            for sha in shas:
                rec, created = append_commit_event_if_missing(
                    self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=sha, max_events=2,
                )
                self.assertTrue(created)
                self.assertIsNotNone(rec)
        meta_path = _meta_path_for(default_handshake_events_path(self.root))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(len(meta["seen_commit_events"]), 3)
        self.assertEqual(
            meta["seen_commit_events"],
            [f"proj-1:git_head_advanced:{sha}" for sha in shas[-3:]],
        )
        batch = read_handshake_events(self.root, after_seq=1)
        self.assertTrue(batch["cursor_gap"])
        self.assertGreaterEqual(batch["compacted_through_seq"], 1)

    def test_concurrent_append_commit_event_idempotency(self):
        from concurrent.futures import ThreadPoolExecutor

        def _worker(_idx: int):
            return append_commit_event_if_missing(
                self.root, event_type="git_head_advanced", project_id="proj-1", commit_sha=SHA_A,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_worker, range(8)))
        self.assertEqual(sum(1 for _, created in results if created), 1)
        self.assertEqual(sum(1 for _, created in results if not created), 7)
        batch = read_handshake_events(self.root)
        self.assertEqual(len(batch["events"]), 1)
        self.assertEqual(batch["events"][0]["commit_sha"], SHA_A)


if __name__ == "__main__":
    unittest.main()
