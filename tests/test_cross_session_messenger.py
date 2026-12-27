"""跨会话消息与 start-intent 加固反例：身份、策略放宽、隔离、幂等与零进程生成。"""

import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path

from synodx.cross_session_messenger import (
    CrossSessionError,
    configure_session_policy,
    link_sessions,
    list_visible_sessions,
    normalize_messaging_policy,
    read_session_messages,
    register_session_thread,
    send_session_message,
    submit_start_session_intent,
)
from synodx.store_session_thread_ledger import SessionThreadLedgerCorruptError


class MessengerBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"
        for sid, project in (("a", "p1"), ("b", "p1"), ("c", "p1"), ("x", "p2")):
            self.reg(sid, project)

    def reg(self, sid, project, perm="readonly", **kw):
        return register_session_thread(
            self.path, session_id=sid, project_id=project, pool="pool", model="m",
            context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
            permission_set=perm, revision="r1", **kw)

    def link(self, a, b, **kw):
        return link_sessions(self.path, session_a=a, session_b=b, **kw)

    def send(self, a, b, now, body="hi", **kw):
        return send_session_message(
            self.path, from_session_id=a, to_session_id=b, body=body, now_ts=now, **kw)

    def code(self, fn, *args, **kw):
        with self.assertRaises(CrossSessionError) as cm:
            fn(*args, **kw)
        return cm.exception.code

    def ids(self, who="a", **kw):
        r = list_visible_sessions(self.path, requester_session_id=who, **kw)
        return [s["session_id"] for s in r["visible_sessions"]]


class IdentityTests(MessengerBase):
    def test_reregister_cannot_change_immutable_identity(self):
        self.reg("a", "p1", native_session_id="n1")
        for case in (dict(project="p2"), dict(project="p1", perm="full_write"),
                     dict(project="p1", perm="workspace_write")):
            with self.subTest(case=case):
                self.assertEqual(self.code(self.reg, "a", **case), "session_identity_conflict")
        other = dict(context_fingerprint="a" * 64, skill_bindings_digest="b" * 64,
                     session_id="a", project_id="p1", pool="pool", model="m2",
                     permission_set="readonly", revision="r1")
        self.assertEqual(self.code(register_session_thread, self.path, **other),
                         "session_identity_conflict")
        other.update(model="m", revision="r2")
        self.assertEqual(self.code(register_session_thread, self.path, **other),
                         "session_identity_conflict")
        self.assertEqual(self.code(self.reg, "a", "p1", native_session_id="other"),
                         "session_identity_conflict")
        stored = json.loads(self.path.read_text(encoding="utf-8"))["sessions"]["a"]
        self.assertEqual((stored["project_id"], stored["native_session_id"]), ("p1", "n1"))

    def test_none_pointer_preserves_and_same_value_is_idempotent(self):
        first = self.reg("a", "p1", native_session_id="n1", now_ts=5)
        again = self.reg("a", "p1", now_ts=99)
        self.assertEqual((again["native_session_id"], again["registered_at"]),
                         ("n1", first["registered_at"]))
        self.assertEqual(self.reg("a", "p1", native_session_id="n1"), first)

    def test_first_pointer_binding_allowed_and_validation(self):
        self.assertEqual(self.reg("a", "p1", native_session_id="n9")["native_session_id"], "n9")
        for bad in ("", "  ", 5, ["n"]):
            self.assertEqual(self.code(self.reg, "z", "p1", native_session_id=bad),
                             "invalid_native_session_id")
        self.assertEqual(self.reg("z", "p1", perm=" FULL_write ")["permission_set"],
                         "full_write")
        self.assertEqual(self.code(self.reg, "y", "p1", perm="root"), "unknown_permission_set")

    def test_register_defaults_to_real_utc_seconds(self):
        before = int(time.time())
        stamp = self.reg("fresh", "p1")["registered_at"]
        self.assertTrue(before <= stamp <= int(time.time()))
        self.assertEqual(self.reg("fixed", "p1", now_ts=7)["registered_at"], 7)
        self.assertEqual(self.code(self.reg, "bad", "p1", now_ts=True), "invalid_now_ts")


class VisibilityTests(MessengerBase):
    def test_policy_validation(self):
        for policy, code in (({"bogus": 1}, "unknown_messaging_policy_field"),
                             ({"max_hops": 0}, "invalid_messaging_policy"),
                             ({"allow_cross_project": 1}, "invalid_messaging_policy")):
            self.assertEqual(self.code(normalize_messaging_policy, policy), code)

    def test_visibility_requires_link_and_hides_native_pointer(self):
        self.reg("a", "p1", native_session_id="secret")
        self.reg("b", "p1", native_session_id="bsecret")
        self.assertEqual(self.ids(), [])
        self.link("a", "b")
        r = list_visible_sessions(self.path, requester_session_id="a")
        self.assertEqual(set(r["visible_sessions"][0]), {
            "session_id", "project_id", "pool", "model", "permission_set", "revision",
            "registered_at", "context_fingerprint", "skill_bindings_digest"})
        self.assertNotIn("secret", json.dumps(r))
        self.assertEqual(self.ids(), ["b"])

    def test_denials_for_cross_project_self_and_unknown(self):
        self.assertEqual(self.code(self.link, "a", "x"), "cross_project_link_denied")
        self.assertEqual(self.code(self.link, "a", "a"), "self_link_denied")
        self.assertEqual(self.code(self.link, "a", "ghost"), "session_not_registered")
        self.assertEqual(self.code(self.send, "a", "x", 1), "cross_project_message_denied")
        self.assertEqual(self.code(self.send, "a", "a", 1), "self_message_denied")
        self.assertEqual(self.code(self.send, "ghost", "a", 1), "session_not_registered")
        self.assertEqual(self.code(self.ids, ["a"]), "invalid_session_id")

    def test_opt_in_via_authoritative_policy_still_needs_link(self):
        configure_session_policy(self.path, {"allow_cross_project": True})
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.code(self.send, "a", "x", 1), "session_not_linked")
        self.link("a", "x")
        self.assertEqual(self.send("a", "x", 1)["status"], "queued")
        self.assertEqual(self.ids(), ["x"])

    def test_link_optional_policy_and_link_idempotent(self):
        configure_session_policy(self.path, {"require_explicit_link": False})
        self.assertEqual(self.send("a", "c", 1)["status"], "queued")
        first = self.link("a", "b", now_ts=3)
        self.assertEqual(self.link("b", "a", now_ts=9)["linked_at"], first["linked_at"])


class MessageFlowTests(MessengerBase):
    def setUp(self):
        super().setUp()
        self.link("a", "b")
        configure_session_policy(self.path, {"ping_pong_limit": 99})

    def test_send_read_deliver_and_archive_metadata(self):
        msg = self.send("a", "b", 10)
        self.assertEqual(msg["expires_at"], 3610)
        self.assertEqual(msg["archive"], {
            "body_immutable": True, "delivery_state_mutable": True,
            "evidence_class": "session_message_body", "policy_digest": msg["policy_digest"],
            "from_project_id": "p1", "to_project_id": "p1", "body_sha256": msg["body_sha256"]})
        r = read_session_messages(self.path, session_id="b", now_ts=20)
        self.assertEqual((r["messages"][0]["status"], r["messages"][0]["delivered_at"]),
                         ("delivered", 20))

    def test_body_sha256_uses_raw_utf8_bytes(self):
        body = "中文 body"
        msg = self.send("a", "b", 1, body=body)
        self.assertEqual(msg["body_sha256"], hashlib.sha256(body.encode("utf-8")).hexdigest())
        self.assertNotEqual(msg["body_sha256"],
                            hashlib.sha256(json.dumps(body).encode("utf-8")).hexdigest())

    def test_default_timestamps_use_real_time(self):
        before = int(time.time())
        msg = send_session_message(self.path, from_session_id="a", to_session_id="b", body="t")
        self.assertTrue(before <= msg["created_at"] <= int(time.time()))
        r = read_session_messages(self.path, session_id="b")
        self.assertGreaterEqual(r["messages"][0]["delivered_at"], before)

    def test_expiry(self):
        self.send("a", "b", 10, policy={"message_ttl_seconds": 5})
        r = read_session_messages(self.path, session_id="b", now_ts=15)
        self.assertEqual((r["messages"], r["expired_count"]), ([], 1))
        r = read_session_messages(self.path, session_id="b", now_ts=15, include_expired=True)
        self.assertEqual(r["messages"][0]["status"], "expired")

    def test_body_limits(self):
        self.assertEqual(self.code(self.send, "a", "b", 1, body=" "), "message_body_invalid")
        self.assertEqual(self.code(self.send, "a", "b", 1, policy={"max_body_chars": 1}),
                         "message_body_too_long")

    def test_missing_expires_at_fails_closed_without_keyerror(self):
        self.send("a", "b", 10)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        payload["messages"][0].pop("expires_at")
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        for call in (lambda: self.send("a", "b", 20),
                     lambda: read_session_messages(self.path, session_id="b", now_ts=20)):
            with self.assertRaises(SessionThreadLedgerCorruptError):
                call()

    def test_tampered_body_fails_closed_on_read(self):
        self.send("a", "b", 10)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        payload["messages"][0]["body"] = "tampered"
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(SessionThreadLedgerCorruptError):
            read_session_messages(self.path, session_id="b", now_ts=20)


class LedgerHardeningTests(MessengerBase):
    # S3 结转 M1/M2/M4：消息摘要必填、建链归一化、权限与 intent 时间合法性。

    def setUp(self):
        super().setUp()
        self.link("a", "b")
        self.send("a", "b", 1)
        submit_start_session_intent(
            self.path, requester_session_id="a", project_id="p1", target_role="w",
            permission_set="readonly", prompt_summary="s", revision="r1", now_ts=5)
        self.clean = self.path.read_text(encoding="utf-8")

    def corrupt_code(self, mutate):
        payload = json.loads(self.clean)
        mutate(payload)
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(SessionThreadLedgerCorruptError) as caught:
            self.ids()
        return str(caught.exception)

    def test_message_digest_is_mandatory_and_archive_cross_checked(self):
        self.assertEqual(self.corrupt_code(lambda p: p["messages"][0].pop("body_sha256")),
                         "session_ledger_invalid_message_body_sha256")
        self.assertEqual(self.corrupt_code(
            lambda p: p["messages"][0]["archive"].update(body_sha256="0" * 64)),
            "session_ledger_archive_body_digest_mismatch")

    def test_links_normalize_to_sorted_dicts(self):
        for raw in ([["b", "a"]], [{"sessions": ["b", "a"], "linked_at": 1}]):
            payload = {**json.loads(self.clean), "links": raw}
            self.path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(self.ids(), ["b"])
            self.assertEqual(self.send("a", "b", 20)["status"], "queued")
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(stored["links"][0]["sessions"], ["a", "b"])

    def test_unknown_permission_and_intent_fields_are_corrupt(self):
        for mutate, code in (
                (lambda p: p["sessions"]["a"].update(permission_set="root"),
                 "session_ledger_invalid_session_permission_set"),
                (lambda p: p["intents"][0].update(permission_set="root"),
                 "session_ledger_invalid_intent_permission_set"),
                (lambda p: p["intents"][0].update(expires_at="soon"),
                 "session_ledger_invalid_intent_expires_at")):
            self.assertEqual(self.corrupt_code(mutate), code)


if __name__ == "__main__":
    unittest.main()
