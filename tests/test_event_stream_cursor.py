"""Cursor SSE buffer tests: snapshot, replay, eviction, wakeup, and wire frames."""

import threading
import time
import unittest
from unittest import mock

from synodx.storage.ledgers.event_stream_cursor import CURSOR_STREAM_SCHEMA, EventCursorBuffer, format_sse_frame, parse_cursor_id


def _record_wait(buffer, after_seq, sink, errors, guard):
    try:
        found = buffer.wait_for_after(after_seq, timeout=2.0)
    except Exception as exc:
        with guard:
            errors.append(type(exc).__name__)
        return
    with guard:
        sink.append([item["seq"] for item in found])


def _append_batch(buffer, count):
    for index in range(count):
        buffer.append_event("tick", {"index": index}, state_revision="batch")


class ParseCursorIdTests(unittest.TestCase):
    def test_parse_cursor_id_boundaries(self):
        self.assertEqual(parse_cursor_id("ep-1:0"), ("ep-1", 0))
        self.assertEqual(parse_cursor_id("  pool_alpha-1:15"), ("pool_alpha-1", 15))
        self.assertEqual(parse_cursor_id("Ab_9:00"), ("Ab_9", 0))
        rejected = (
            None,
            15,
            "missing",
            "ep:1:2",
            ":1",
            "ep:",
            "ep:-1",
            "bad id:1",
            "ep:1x",
            "",
            "   ",
            "事件:1",
        )
        for raw in rejected:
            self.assertIsNone(parse_cursor_id(raw), raw)


class FormatSseFrameTests(unittest.TestCase):
    def test_object_frame_includes_retry_id_and_compact_json(self):
        frame = format_sse_frame(
            "state",
            {"msg": "你好", "n": 1},
            cursor_id="ep-1:3",
            retry_ms=1500,
        )
        self.assertIsInstance(frame, bytes)
        self.assertEqual(
            frame.decode("utf-8"),
            'retry: 1500\nid: ep-1:3\nevent: state\ndata: {"msg":"你好","n":1}\n\n',
        )

    def test_multiline_string_list_and_optional_field_rules(self):
        multiline = format_sse_frame("note", "alpha\nbeta")
        self.assertEqual(multiline, b"event: note\ndata: alpha\ndata: beta\n\n")
        listed = format_sse_frame(
            "batch",
            [1, "peer-device"],
            retry_ms=0,
            cursor_id="",
        )
        expected = 'retry: 0\nevent: batch\ndata: [1,"peer-device"]\n\n'
        self.assertEqual(listed, expected.encode("utf-8"))


class EventCursorBufferTests(unittest.TestCase):
    def test_missing_cursor_is_initial_snapshot(self):
        buffer = EventCursorBuffer(epoch_id="ep-snap", max_events=4)
        buffer.append_event("seed", {"n": 1}, timestamp=1)
        for raw in (None, "", "   "):
            report = buffer.resume_from_cursor(raw)
            self.assertEqual(report["mode"], "initial_snapshot")
            self.assertEqual(report["reason"], "no_cursor")
            self.assertEqual(report["events"], [])
            self.assertEqual(report["latest_cursor"], "ep-snap:1")

    def test_ordered_delta_replay_after_wakeup(self):
        buffer = EventCursorBuffer(epoch_id="ep-mobile", max_events=16)
        self.assertEqual(buffer.resume_from_cursor(None)["mode"], "initial_snapshot")
        first = buffer.append_event("sync", {"step": 1}, state_revision="r1", timestamp=1.5)
        buffer.append_event("sync", {"step": 2}, state_revision="r1", timestamp=2.5)
        third = buffer.append_event("sync", {"step": 3}, state_revision="r2", timestamp=3.25)
        report = buffer.resume_from_cursor(first["cursor_id"])
        self.assertEqual(report["mode"], "delta_replay")
        self.assertEqual(report["reason"], "replayed")
        self.assertEqual([item["seq"] for item in report["events"]], [2, 3])
        self.assertEqual(report["events"][0]["payload"], {"step": 2})
        self.assertEqual(report["events"][1]["cursor_id"], third["cursor_id"])
        self.assertEqual(report["events"][1]["state_revision"], "r2")
        self.assertEqual(report["latest_cursor"], buffer.latest_cursor())

    def test_caught_up_malformed_epoch_and_ahead(self):
        buffer = EventCursorBuffer(epoch_id="ep-home", max_events=4)
        buffer.append_event("seed", {"n": 1}, timestamp=1)
        malformed = buffer.resume_from_cursor("not-a-cursor")
        self.assertEqual(malformed["mode"], "resync_required")
        self.assertEqual(malformed["reason"], "malformed_cursor")
        self.assertEqual(malformed["events"], [])
        foreign = buffer.resume_from_cursor("ep-other:1")
        self.assertEqual(foreign["reason"], "epoch_mismatch")
        self.assertEqual(foreign["latest_cursor"], "ep-home:1")
        ahead = buffer.resume_from_cursor("ep-home:9")
        self.assertEqual(ahead["reason"], "cursor_ahead")
        self.assertEqual(ahead["events"], [])
        caught = buffer.resume_from_cursor("  ep-home:1  ")
        self.assertEqual(caught["mode"], "up_to_date")
        self.assertEqual(caught["reason"], "caught_up")
        self.assertEqual(caught["events"], [])

    def test_ring_eviction_predecessor_still_replays(self):
        buffer = EventCursorBuffer(epoch_id="ep-ring", max_events=4)
        for index in range(1, 7):
            buffer.append_event("tick", {"index": index}, timestamp=index)
        kept = buffer.resume_from_cursor("ep-ring:2")
        self.assertEqual(kept["mode"], "delta_replay")
        self.assertEqual(kept["reason"], "replayed")
        self.assertEqual([item["seq"] for item in kept["events"]], [3, 4, 5, 6])
        evicted = buffer.resume_from_cursor("ep-ring:1")
        self.assertEqual(evicted["mode"], "resync_required")
        self.assertEqual(evicted["reason"], "cursor_evicted")
        self.assertEqual(evicted["events"], [])
        partial = buffer.resume_from_cursor("ep-ring:4")
        self.assertEqual([item["seq"] for item in partial["events"]], [5, 6])

    def test_cursor_zero_replays_until_oldest_event_drops(self):
        buffer = EventCursorBuffer(epoch_id="ep-boot", max_events=4)
        buffer.append_event("tick", {"index": 1}, timestamp=1)
        buffer.append_event("tick", {"index": 2}, timestamp=2)
        early = buffer.resume_from_cursor("ep-boot:0")
        self.assertEqual(early["mode"], "delta_replay")
        self.assertEqual([item["seq"] for item in early["events"]], [1, 2])
        for index in range(3, 6):
            buffer.append_event("tick", {"index": index}, timestamp=index)
        late = buffer.resume_from_cursor("ep-boot:0")
        self.assertEqual(late["reason"], "cursor_evicted")
        border = buffer.resume_from_cursor("ep-boot:1")
        self.assertEqual([item["seq"] for item in border["events"]], [2, 3, 4, 5])

    def test_append_envelope_is_isolated_and_schema_bound(self):
        buffer = EventCursorBuffer(epoch_id="  ep-env  ", max_events=8)
        self.assertEqual(buffer.epoch_id, "ep-env")
        payload = {"text": "peer-device"}
        envelope = buffer.append_event(
            "note",
            payload,
            state_revision="rev-9",
            timestamp=12.3456,
        )
        self.assertEqual(envelope["schema"], CURSOR_STREAM_SCHEMA)
        self.assertEqual(CURSOR_STREAM_SCHEMA, "sse-cursor-stream/1")
        self.assertEqual(envelope["cursor_id"], "ep-env:1")
        self.assertEqual(envelope["timestamp"], 12.346)
        self.assertEqual(envelope["payload"], {"text": "peer-device"})
        payload["text"] = "caller-mutated"
        envelope["payload"]["text"] = "result-mutated"
        replay = buffer.resume_from_cursor("ep-env:0")
        self.assertEqual(replay["events"][0]["payload"]["text"], "peer-device")
        self.assertEqual(buffer.latest_seq, 1)
        self.assertEqual(buffer.latest_cursor(), "ep-env:1")

    def test_default_epoch_and_small_buffer_rejection(self):
        with self.assertRaises(ValueError):
            EventCursorBuffer(max_events=3)
        buffer = EventCursorBuffer(epoch_id="   ", max_events=4)
        self.assertEqual(buffer.max_events, 4)
        self.assertTrue(buffer.epoch_id.startswith("ep-"))
        self.assertNotEqual(buffer.epoch_id, "ep-")
        self.assertEqual(buffer.latest_seq, 0)
        self.assertEqual(buffer.latest_cursor(), f"{buffer.epoch_id}:0")
        with mock.patch("synodx.storage.ledgers.event_stream_cursor.time.time", return_value=123.5):
            stamped = buffer.append_event("tick", {"n": 1})
        self.assertEqual(stamped["state_revision"], "")
        self.assertEqual(stamped["timestamp"], 123.5)

    def test_wait_for_after_returns_buffered_tail_immediately(self):
        buffer = EventCursorBuffer(epoch_id="ep-ready", max_events=8)
        buffer.append_event("tick", {"n": 1}, timestamp=1)
        buffer.append_event("tick", {"n": 2}, timestamp=2)
        with mock.patch.object(buffer._cond, "wait", side_effect=AssertionError("buffered tail blocked")):
            found = buffer.wait_for_after(1, timeout=2.0)
        self.assertEqual([item["seq"] for item in found], [2])
        idle = EventCursorBuffer(epoch_id="ep-idle", max_events=4)
        with mock.patch.object(idle._cond, "wait") as wait, mock.patch(
                "synodx.storage.ledgers.event_stream_cursor.time.monotonic", side_effect=[10, 10, 11]):
            self.assertEqual(idle.wait_for_after(0, timeout=1), [])
        wait.assert_called_once_with(1)

    def test_concurrent_waiters_wake_on_append(self):
        buffer = EventCursorBuffer(epoch_id="ep-wake", max_events=8)
        sink, errors, guard = [], [], threading.Lock()
        threads = [
            threading.Thread(target=_record_wait, args=(buffer, 0, sink, errors, guard))
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.05)
        buffer.append_event("ping", {"ok": True}, state_revision="rev", timestamp=9)
        for thread in threads:
            thread.join(timeout=3)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(sink), [[1], [1], [1], [1]])

    def test_blocked_waiter_returns_only_newer_sequences(self):
        buffer = EventCursorBuffer(epoch_id="ep-tail", max_events=8)
        buffer.append_event("tick", {"n": 1}, timestamp=1)
        buffer.append_event("tick", {"n": 2}, timestamp=2)
        sink, errors, guard = [], [], threading.Lock()
        thread = threading.Thread(
            target=_record_wait, args=(buffer, 2, sink, errors, guard)
        )
        thread.start()
        time.sleep(0.05)
        buffer.append_event("tick", {"n": 3}, timestamp=3)
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sink, [[3]])

    def test_concurrent_appends_assign_unique_sequences(self):
        buffer = EventCursorBuffer(epoch_id="ep-threads", max_events=64)
        threads = [
            threading.Thread(target=_append_batch, args=(buffer, 10))
            for _ in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(buffer.latest_seq, 60)
        report = buffer.resume_from_cursor("ep-threads:0")
        self.assertEqual([item["seq"] for item in report["events"]], list(range(1, 61)))
        self.assertEqual(report["mode"], "delta_replay")


if __name__ == "__main__":
    unittest.main()
