import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile import mobile_task_turn_store as turns
from synodx.orchestration.sessions import session_intent_consumer as consumer
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.scheduler.scheduler_hub_capacity import has_runnable_rows
from synodx.storage.ledgers.store_session_thread_ledger import empty_session_ledger, load_session_ledger, save_session_ledger


class Hub:
    def __init__(self):
        self.wakes = []

    def matches_project_identity(self, root, project_id):
        return project_id == "p"

    def wake_project(self, root):
        self.wakes.append(root)


class SingleIntentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "ledger.json"
        self.hub = Hub()
        self.row = dict(project_id="p", requester_session_id="s", intent_id="i",
                        intent_digest="d", permission_set="readonly", revision="r",
                        status="pending_scheduler", prompt_summary="go", created_at=1,
                        expires_at=10, ttl_seconds=9)
        self.save([self.row])

    def save(self, rows):
        ledger = empty_session_ledger()
        ledger["intents"] = rows
        save_session_ledger(self.path, ledger)

    def consume(self, **changes):
        args = dict(project_id="p", requester_session_id="s", intent_id="i",
                    intent_digest="d", project_resolver=lambda _: {"project_root": self.root},
                    live_revision_fn=lambda _: "r", hub=self.hub, now_ts=5)
        args.update(changes)
        return consumer.consume_one_session_intent(self.path, **args)

    def test_readonly_and_replay(self):
        first = self.consume()
        self.assertEqual((first["status"], first["turn_status"], first["replayed"]),
                         ("enqueued", "queued", False))
        self.assertTrue(self.consume()["replayed"])
        self.assertEqual(len(self.hub.wakes), 1)

    def test_validation_and_visibility_before_ledger(self):
        for value in (None, "", " ", "a\nb"):
            with self.subTest(value=value), self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume(intent_id=value)
            self.assertEqual(error.exception.code, "invalid_request")
        with self.assertRaises(consumer.IntentConsumerError) as error:
            self.consume(intent_digest="wrong", project_resolver=lambda _: None)
        self.assertEqual(error.exception.code, "intent_not_found")

    def test_expiration_and_revision_rejection(self):
        self.assertEqual(self.consume(now_ts=11)["reason"], "intent_expired")
        self.assertTrue(self.consume(now_ts=12)["replayed"])
        self.save([self.row])
        result = self.consume(live_revision_fn=lambda _: "other")
        self.assertEqual((result["status"], result["reason"]), ("rejected", "revision_conflict"))
        self.assertEqual(self.hub.wakes, [])

    def test_rejected_replay_never_decides(self):
        self.save([{**self.row, "status": "rejected", "decision_reason": "unsafe\ntext"}])
        with mock.patch.object(consumer, "_decide_intent", side_effect=AssertionError):
            result = self.consume()
        self.assertEqual((result["reason"], result["replayed"]), ("intent_rejected", True))

    def test_only_selected_and_expiry_boundary(self):
        others = [{**self.row, "intent_id": "other", "requester_session_id": "other", "expires_at": 1},
                  {**self.row, "intent_id": "third", "project_id": "p2", "expires_at": 1}]
        self.save([self.row, *others])
        result = self.consume(now_ts=10)
        self.assertEqual(result["status"], "enqueued")
        self.assertEqual(load_session_ledger(self.path)["intents"][1:], others)

    def test_missing_hub_mismatch_and_duplicate(self):
        for changes, code in (({"hub": None}, "scheduler_hub_unavailable"),
                              ({"intent_digest": "bad"}, "intent_digest_mismatch")):
            before = self.path.read_bytes()
            with self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume(**changes)
            self.assertEqual(error.exception.code, code)
            self.assertEqual(self.path.read_bytes(), before)
        self.save([self.row, {**self.row, "intent_digest": "other"}])
        with self.assertRaises(consumer.IntentConsumerError) as error:
            self.consume()
        self.assertEqual(error.exception.code, "intent_state_changed")

    def test_staged_window_and_conflict_cancels_orphan(self):
        commit = consumer._single_commit
        seen = []
        def conflict(*args, **kwargs):
            rows = turns.list_task_turns(self.root)
            seen.extend(rows)
            self.assertFalse(has_runnable_rows(rows))
            self.save([{**self.row, "status": "expired"}])
            return commit(*args, **kwargs)
        with mock.patch.object(consumer, "_single_commit", side_effect=conflict):
            with self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume()
        self.assertEqual(error.exception.code, "intent_state_changed")
        self.assertEqual(turns.get_task_turn(self.root, seen[0]["turn_id"])["status"], "cancelled")
        self.assertEqual(self.hub.wakes, [])

    def test_concurrent_calls_release_once(self):
        barrier = threading.Barrier(2)
        decide = consumer._single_readonly_decision
        results, errors = [], []
        def synchronized(*args, **kwargs):
            result = decide(*args, **kwargs)
            barrier.wait(timeout=10)
            return result
        def invoke():
            try:
                results.append(self.consume())
            except Exception as error:
                errors.append(error)
        with mock.patch.object(consumer, "_single_readonly_decision", side_effect=synchronized):
            threads = [threading.Thread(target=invoke) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(15)
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual({row["turn_id"] for row in results}, {results[0]["turn_id"]})
        self.assertEqual(sorted(row["replayed"] for row in results), [False, True])
        self.assertEqual(len(self.hub.wakes), 1)

    def test_replay_corrupt_or_foreign_turn_fails_closed(self):
        result = self.consume()
        path = turns._turn_path(turns.resolve_turn_store_dir(self.root), result["turn_id"])
        for payload in ('{', '{"turn_id":"x","project_id":"foreign","intent_id":"i"}'):
            path.write_text(payload, encoding="utf-8")
            with self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume()
            self.assertEqual(error.exception.code, "intent_state_changed")
        self.assertEqual(len(self.hub.wakes), 1)

    def test_no_resolver_or_turn_access_under_ledger_lock(self):
        real_lock = consumer.locked_session_ledger
        active = [False]
        @contextlib.contextmanager
        def lock(path):
            with real_lock(path):
                active[0] = True
                try:
                    yield
                finally:
                    active[0] = False
        def resolver(_):
            self.assertFalse(active[0])
            return {"project_root": self.root}
        original = consumer._create_intent_turn
        def create(*args, **kwargs):
            self.assertFalse(active[0])
            return original(*args, **kwargs)
        with mock.patch.object(consumer, "locked_session_ledger", side_effect=lock), \
             mock.patch.object(consumer, "_create_intent_turn", side_effect=create):
            self.assertEqual(self.consume(project_resolver=resolver)["status"], "enqueued")

    def test_rejected_local_decision_converges_to_concurrent_enqueue(self):
        decision_fn = consumer._single_readonly_decision
        def concurrent(intent, **kwargs):
            decision = decision_fn(intent, **kwargs)
            row = {**self.row, "status": "enqueued", "enqueued_turn_id": decision["turn_id"]}
            self.save([row])
            return {"action": "rejected", "reason": "revision_conflict"}
        with mock.patch.object(consumer, "_single_readonly_decision", side_effect=concurrent):
            result = self.consume()
        self.assertEqual((result["status"], result["replayed"]), ("enqueued", True))
        self.assertEqual(len(self.hub.wakes), 1)

    def test_duplicate_during_commit_preserves_referenced_turn(self):
        commit = consumer._single_commit
        def race(path, pid, sid, iid, digest, decision, stamp):
            accepted = {**self.row, "status": "enqueued", "enqueued_turn_id": decision["turn_id"]}
            self.save([accepted, {**self.row, "intent_digest": "other"}])
            return commit(path, pid, sid, iid, digest, decision, stamp)
        with mock.patch.object(consumer, "_single_commit", side_effect=race):
            with self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume()
        self.assertEqual(error.exception.code, "intent_state_changed")
        self.assertEqual(turns.list_task_turns(self.root)[0]["status"], "queued")
        self.assertEqual(self.hub.wakes, [])

    def test_replay_releases_staging_once_and_preserves_other_pause(self):
        decision = consumer._single_readonly_decision(
            self.row, project_resolver=lambda _: {"project_root": self.root},
            live_revision_fn=lambda _: "r", hub=self.hub, selector=None, stamp=5, state_dir=None)
        tid = decision["turn_id"]
        self.save([{**self.row, "status": "enqueued", "enqueued_turn_id": tid}])
        self.assertTrue(self.consume()["replayed"])
        self.assertTrue(self.consume()["replayed"])
        self.assertEqual(len(self.hub.wakes), 1)
        turns.update_task_turn(self.root, tid, {"paused_deferred": True, "pause_reason": "prior_turn_failed"})
        self.consume()
        turn = turns.get_task_turn(self.root, tid)
        self.assertEqual((turn["paused_deferred"], turn["pause_reason"]), (True, "prior_turn_failed"))
        self.assertEqual(len(self.hub.wakes), 1)

    def test_write_requires_approval_and_never_wakes(self):
        self.save([{**self.row, "permission_set": "workspace_write"}])
        binding = {"approval_digest": "digest", "approved_pool": "pool", "approved_model": "model"}
        with mock.patch.object(consumer, "_work_binding", return_value=binding):
            result = self.consume()
        self.assertEqual((result["status"], result["turn_status"]), ("enqueued", "awaiting_approval"))
        self.assertEqual(self.hub.wakes, [])

    def test_observe_failure_matches_existing_decision(self):
        resolver = lambda _: {"project_root": self.root, "effective_config": {"mode": "observe"}}
        def selector(*args, **kwargs):
            raise RuntimeError("no executor")
        expected = consumer._decide_intent(
            self.row, project_resolver=resolver, live_revision_fn=lambda _: "r", hub=self.hub,
            selector=selector, stamp=5, state_dir=None)
        actual = self.consume(project_resolver=resolver, executor_selector=selector)
        self.assertEqual(actual["reason"], expected["reason"])
        self.assertEqual(turns.list_task_turns(self.root), [])

    def test_duplicate_during_commit_cancels_unreferenced_turn(self):
        commit = consumer._single_commit
        def race(*args, **kwargs):
            self.save([self.row, {**self.row, "intent_digest": "other"}])
            return commit(*args, **kwargs)
        with mock.patch.object(consumer, "_single_commit", side_effect=race):
            with self.assertRaises(consumer.IntentConsumerError):
                self.consume()
        self.assertEqual(turns.list_task_turns(self.root)[0]["status"], "cancelled")
        self.assertEqual(self.hub.wakes, [])

    def test_daemon_commits_staged_turn_before_replay_and_owner(self):
        commit = consumer._single_commit
        observed = {}

        def interleave(*args, **kwargs):
            staged = turns.list_task_turns(self.root)[0]
            self.assertTrue(staged["paused_deferred"])
            observed["daemon"] = consumer.consume_pending_session_intents(
                self.path, project_resolver=lambda _: {"project_root": self.root},
                live_revision_fn=lambda _: "r", hub=self.hub, now_ts=5)
            self.assertEqual(len(self.hub.wakes), 1)
            observed["replay"] = self.consume()
            self.assertEqual(len(self.hub.wakes), 1)
            return commit(*args, **kwargs)

        with mock.patch.object(consumer, "_single_commit", side_effect=interleave):
            owner = self.consume()
        daemon_row = observed["daemon"]["enqueued"][0]
        self.assertTrue(daemon_row["deduplicated"])
        self.assertEqual(owner["turn_id"], daemon_row["turn_id"])
        self.assertEqual(observed["replay"]["turn_id"], owner["turn_id"])
        self.assertTrue(observed["replay"]["replayed"])
        self.assertTrue(owner["replayed"])
        self.assertFalse(turns.get_task_turn(self.root, owner["turn_id"])["paused_deferred"])
        self.assertEqual(len(turns.list_task_turns(self.root)), 1)
        self.assertEqual(len(self.hub.wakes), 1)

    def test_daemon_creates_turn_before_single_decision(self):
        decide = consumer._single_readonly_decision
        observed = {}

        def interleave(*args, **kwargs):
            observed["daemon"] = consumer.consume_pending_session_intents(
                self.path, project_resolver=lambda _: {"project_root": self.root},
                live_revision_fn=lambda _: "r", hub=self.hub, now_ts=5)
            decision = decide(*args, **kwargs)
            self.assertTrue(decision["deduplicated"])
            return decision

        with mock.patch.object(consumer, "_single_readonly_decision", side_effect=interleave):
            result = self.consume()
        daemon_row = observed["daemon"]["enqueued"][0]
        self.assertFalse(daemon_row["deduplicated"])
        self.assertEqual(result["turn_id"], daemon_row["turn_id"])
        self.assertTrue(result["replayed"])
        self.assertEqual(len(turns.list_task_turns(self.root)), 1)
        self.assertEqual(len(self.hub.wakes), 1)

    def test_bridge_filters_staged_turn_before_commit(self):
        commit = consumer._single_commit
        bridge = MobileTaskBridge(self.root, project_id="p", hub_paced=True)

        def inspect(*args, **kwargs):
            staged = turns.list_task_turns(self.root)
            self.assertEqual(len(staged), 1)
            self.assertEqual((staged[0]["paused_deferred"], staged[0]["pause_reason"]),
                             (True, "intent_pending_commit"))
            with mock.patch("synodx.orchestration.mobile.mobile_task_bridge.get_mobile_sync_summary",
                            return_value={"dispatch_state": "running"}):
                self.assertIsNone(bridge._next_turn())
            self.assertEqual(self.hub.wakes, [])
            return commit(*args, **kwargs)

        with mock.patch.object(consumer, "_single_commit", side_effect=inspect):
            self.assertEqual(self.consume()["status"], "enqueued")

    def test_orphan_cleanup_preserves_missing_or_foreign_intent_owner(self):
        commit = consumer._single_commit
        for field, owner in (("intent_id", None), ("intent_id", "other"),
                             ("project_id", "other")):
            with self.subTest(field=field, owner=owner):
                self.save([self.row])
                def conflict(*args, **kwargs):
                    turn = turns.list_task_turns(self.root)[-1]
                    path = turns._turn_path(turns.resolve_turn_store_dir(self.root), turn["turn_id"])
                    if owner is None:
                        turn.pop(field)
                    else:
                        turn[field] = owner
                    path.write_text(json.dumps(turn), encoding="utf-8")
                    self.save([{**self.row, "status": "expired"}])
                    return commit(*args, **kwargs)

                with mock.patch.object(consumer, "_single_commit", side_effect=conflict):
                    with self.assertRaises(consumer.IntentConsumerError) as error:
                        self.consume()
                self.assertEqual(error.exception.status_code, 409)
                self.assertEqual(turns.list_task_turns(self.root)[-1]["status"], "queued")
                self.assertEqual(self.hub.wakes, [])
                turns._turn_path(turns.resolve_turn_store_dir(self.root),
                                 turns.list_task_turns(self.root)[-1]["turn_id"]).unlink()

    def test_divergent_ledger_turn_never_releases_or_wakes(self):
        commit = consumer._single_commit
        def conflict(*args, **kwargs):
            self.save([{**self.row, "status": "enqueued", "enqueued_turn_id": "different"}])
            return commit(*args, **kwargs)

        with mock.patch.object(consumer, "_single_commit", side_effect=conflict), \
             mock.patch.object(consumer, "_single_release", wraps=consumer._single_release) as release:
            with self.assertRaises(consumer.IntentConsumerError) as error:
                self.consume()
        self.assertEqual((error.exception.code, error.exception.status_code),
                         ("intent_state_changed", 409))
        release.assert_not_called()
        self.assertEqual(self.hub.wakes, [])

    def test_enqueued_turn_status_invalid_values_are_unknown(self):
        result = self.consume()
        path = turns._turn_path(turns.resolve_turn_store_dir(self.root), result["turn_id"])
        turn = json.loads(path.read_text(encoding="utf-8"))
        for value in (None, 12, "", "unsafe\nstatus", "A" * 129):
            with self.subTest(value=value):
                path.write_text(json.dumps({**turn, "status": value}), encoding="utf-8")
                self.assertEqual(self.consume()["turn_status"], "unknown")
        self.assertEqual(len(self.hub.wakes), 1)
