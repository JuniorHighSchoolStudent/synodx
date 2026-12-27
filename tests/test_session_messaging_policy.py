"""跨会话消息策略与门禁测试：权威防放宽、限流、跳数、乒乓、队列与 start-intent 意图。"""

import json
import time
import unittest
from unittest import mock

from synodx.orchestration.sessions.cross_session_messenger import configure_session_policy, read_session_messages, submit_start_session_intent
from tests.test_cross_session_messenger import MessengerBase


class PolicyAuthorityTests(MessengerBase):
    def test_configure_persists_revision_and_digest(self):
        first = configure_session_policy(self.path, {"max_hops": 2})
        second = configure_session_policy(self.path, {"max_hops": 2, "max_body_chars": 9})
        self.assertEqual((first["policy_revision"], second["policy_revision"]), (1, 2))
        stored = json.loads(self.path.read_text(encoding="utf-8"))["policy"]
        self.assertEqual(stored["policy_digest"], second["policy_digest"])
        self.assertEqual(len(stored["policy_digest"]), 64)

    def test_single_call_relaxation_denied_everywhere(self):
        self.link("a", "b")
        relaxations = ({"allow_cross_project": True}, {"require_explicit_link": False},
                       {"max_messages_per_window": 11}, {"max_hops": 4},
                       {"max_body_chars": 4001}, {"max_pending_per_recipient": 51},
                       {"ping_pong_limit": 5}, {"message_ttl_seconds": 3601},
                       {"rate_window_seconds": 59}, {"ping_pong_window_seconds": 299})
        for policy in relaxations:
            with self.subTest(policy=policy):
                for call in (lambda: self.link("a", "b", policy=policy),
                             lambda: self.ids(policy=policy),
                             lambda: self.send("a", "b", 1, policy=policy),
                             lambda: read_session_messages(
                                 self.path, session_id="b", now_ts=1, policy=policy)):
                    self.assertEqual(self.code(call), "policy_relaxation_denied")

    def test_tightening_is_allowed_and_relative_to_stored_policy(self):
        configure_session_policy(self.path, {"max_hops": 9, "ping_pong_limit": 99})
        self.link("a", "b")
        self.assertEqual(self.send("a", "b", 1, policy={"max_hops": 2})["status"], "queued")
        self.assertEqual(self.code(self.send, "a", "b", 2, policy={"max_hops": 10}),
                         "policy_relaxation_denied")
        configure_session_policy(self.path, {"max_hops": 3})
        self.assertEqual(self.code(self.send, "a", "b", 2, policy={"max_hops": 9}),
                         "policy_relaxation_denied")

    def test_policy_digest_is_written_to_message_and_archive(self):
        self.link("a", "b")
        stored = configure_session_policy(self.path, {"ping_pong_limit": 9})
        msg = self.send("a", "b", 1)
        self.assertEqual(msg["archive"]["policy_digest"], stored["policy_digest"])
        self.assertEqual(msg["policy_digest"], stored["policy_digest"])


class PolicyLimitTests(MessengerBase):
    def setUp(self):
        super().setUp()
        self.link("a", "b")
        configure_session_policy(self.path, {"ping_pong_limit": 99})

    def test_rate_limit_configurable(self):
        configure_session_policy(self.path, {"max_messages_per_window": 2, "ping_pong_limit": 99})
        self.send("a", "b", 1)
        self.send("a", "b", 2)
        self.assertEqual(self.code(self.send, "a", "b", 3), "rate_limit_exceeded")
        self.assertEqual(self.send("a", "b", 100)["status"], "queued")

    def test_hop_limit_and_opaque_parent(self):
        configure_session_policy(self.path, {"max_hops": 2, "ping_pong_limit": 99})
        m1 = self.send("a", "b", 1)
        m2 = self.send("b", "a", 2, parent_message_id=m1["message_id"])
        self.assertEqual(m2["hops"], 2)
        self.assertEqual(self.code(self.send, "a", "b", 3, parent_message_id=m2["message_id"]),
                         "hop_limit_exceeded")
        self.assertEqual(self.code(self.send, "a", "b", 3, parent_message_id="nope"),
                         "invalid_parent_message")

    def test_parent_from_other_pair_or_project_is_indistinguishable(self):
        self.link("a", "c")
        other = self.send("a", "c", 1)
        configure_session_policy(self.path, {"allow_cross_project": True, "ping_pong_limit": 99})
        self.link("a", "x")
        cross = self.send("a", "x", 2)
        for parent in (other["message_id"], cross["message_id"], "msg-missing", 7):
            self.assertEqual(self.code(self.send, "a", "b", 3, parent_message_id=parent),
                             "invalid_parent_message")
        self.assertEqual(self.send("a", "b", 4)["hops"], 1)

    def test_ping_pong_and_queue_full(self):
        configure_session_policy(self.path, {"ping_pong_limit": 4})
        self.send("a", "b", 1)
        self.send("b", "a", 2)
        self.send("a", "b", 3)
        self.assertEqual(self.code(self.send, "b", "a", 4), "ping_pong_circuit_open")
        configure_session_policy(self.path, {"ping_pong_limit": 99, "max_pending_per_recipient": 1})
        self.assertEqual(self.code(self.send, "a", "b", 5), "recipient_queue_full")


class StartIntentTests(MessengerBase):
    def intent(self, **kw):
        args = dict(requester_session_id="a", project_id="p1", target_role="worker",
                    permission_set="readonly", prompt_summary="do", revision="r1", now_ts=5)
        args.update(kw)
        return submit_start_session_intent(self.path, **args)

    def test_pending_only_and_no_process_spawn(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("spawn")) as popen, \
                mock.patch("os.system", side_effect=AssertionError("spawn")):
            it = self.intent()
        popen.assert_not_called()
        self.assertEqual((it["status"], it["process_spawned"], it["scheduler_decided"]),
                         ("pending_scheduler", False, False))
        self.assertNotEqual(self.intent()["intent_id"], it["intent_id"])

    def test_escalation_and_cross_project(self):
        self.assertEqual(self.code(self.intent, permission_set="workspace_write"),
                         "permission_escalation_denied")
        self.assertEqual(self.code(self.intent, project_id="p2"), "cross_project_intent_denied")
        configure_session_policy(self.path, {"allow_cross_project": True})
        self.assertEqual(self.intent(project_id="p2")["project_id"], "p2")

    def test_full_write_requester_is_safe_but_full_write_target_denied(self):
        self.reg("fw", "p1", perm="full_write")
        ok = self.intent(requester_session_id="fw", permission_set="network_write")
        self.assertEqual(ok["permission_set"], "network_write")
        self.assertEqual(self.code(self.intent, requester_session_id="fw",
                                   permission_set="full_write"),
                         "permission_not_allowed_for_intent")
        self.assertEqual(self.code(self.intent, permission_set="bogus"), "unknown_permission_set")

    def test_non_string_requester_is_contract_error(self):
        for bad in (["a"], {"a": 1}, None, ""):
            self.assertEqual(self.code(self.intent, requester_session_id=bad),
                             "invalid_session_id")

    def test_summary_byte_limit(self):
        self.assertEqual(self.code(self.intent, prompt_summary="中" * 1366),
                         "intent_summary_too_large")
        self.assertEqual(self.intent(prompt_summary="中" * 1365)["status"], "pending_scheduler")

    def test_idempotency_key_deduplicates_per_requester(self):
        first = self.intent(idempotency_key="k1")
        again = self.intent(idempotency_key="k1", now_ts=6)
        self.assertEqual((again["intent_id"], again["deduplicated"]), (first["intent_id"], True))
        self.assertNotIn("deduplicated", first)
        other = self.intent(requester_session_id="b", idempotency_key="k1")
        self.assertNotEqual(other["intent_id"], first["intent_id"])
        ledger = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["intents"]), 2)

    def test_queue_full_counts_only_unexpired_pending(self):
        self.intent(max_pending_intents=2, ttl_seconds=10)
        self.intent(max_pending_intents=2, ttl_seconds=100)
        self.assertEqual(self.code(self.intent, max_pending_intents=2), "intent_queue_full")
        self.assertEqual(self.intent(max_pending_intents=2, now_ts=20)["status"],
                         "pending_scheduler")
        self.assertEqual(self.code(self.intent, ttl_seconds=0), "invalid_ttl_seconds")

    def test_default_now_ts_is_real_time(self):
        before = int(time.time())
        created = submit_start_session_intent(
            self.path, requester_session_id="a", project_id="p1", target_role="w",
            permission_set="readonly", prompt_summary="s", revision="r1")["created_at"]
        self.assertTrue(before <= created <= int(time.time()))


if __name__ == "__main__":
    unittest.main()
