"""S3-A2：会话线程账本（Layer 3）递归校验与同会话续接/跨执行器有界摘要（Layer 4）反例回归。"""

import hashlib
import json
import tempfile
import types
import unittest
from pathlib import Path

from synodx.session_thread_handoff import (
    HANDOFF_PLAN_SCHEMA,
    MAX_SUMMARY_BYTES,
    SessionHandoffError,
    build_bounded_handoff_summary,
    normalize_permission_set,
    permission_rank,
    plan_session_continuation,
)
from synodx.store_session_thread_ledger import (
    SESSION_LEDGER_SCHEMA,
    SessionThreadLedgerCorruptError,
    compute_canonical_digest,
    empty_session_ledger,
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
    validate_session_ledger,
)


def _record(**overrides):
    base = {
        "session_id": "sess-1", "project_id": "proj-1", "pool": "pool-alpha",
        "model": "model-a1", "permission_set": "readonly", "revision": "rev-1",
        "native_session_id": "native-alpha-1",
        "context_fingerprint": "a" * 64, "skill_bindings_digest": "b" * 64,
    }
    base.update(overrides)
    return base


def _payload() -> dict:
    payload = empty_session_ledger()
    payload["sessions"]["sess-1"] = _record()
    payload["links"].append({"sessions": ["sess-1", "sess-2"]})
    payload["messages"].append({
        "message_id": "m-1", "from_session_id": "sess-1", "to_session_id": "sess-2",
        "project_id": "proj-1", "body": "hi", "status": "queued",
        "created_at": 1, "ttl_seconds": 60, "hops": 1, "expires_at": 61,
        "body_sha256": hashlib.sha256(b"hi").hexdigest(),
    })
    payload["intents"].append({
        "intent_id": "i-1", "requester_session_id": "sess-1", "project_id": "proj-1",
        "permission_set": "readonly", "status": "pending_scheduler",
    })
    return payload


def _plan(**overrides):
    params = dict(
        session_record=_record(), target_pool="pool-alpha", target_model="model-a1",
        target_permission_set="readonly", target_revision="rev-1",
        allow_native_resume=True,
        current_context_fingerprint="a" * 64,
        adapter_capability={"supports_native_resume": True, "adapter": "alpha-a1"},
    )
    params.update(overrides)
    return plan_session_continuation(**params)


def _cross(**overrides):
    params = dict(target_pool="pool-beta", target_model="model-b1",
                  target_revision="rev-2", summary_text="handoff context")
    params.update(overrides)
    return _plan(**params)


class _CodeCase(unittest.TestCase):
    def assertCode(self, code, func, *args, **kwargs):
        with self.assertRaises(SessionHandoffError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Path(self._tmp.name) / "state" / "session-ledger.json"

    def test_missing_ledger_returns_empty_skeleton(self):
        skeleton = load_session_ledger(self.ledger)
        self.assertEqual(skeleton, empty_session_ledger())
        self.assertEqual((skeleton["schema"], skeleton["policy"]),
                         (SESSION_LEDGER_SCHEMA, None))
        self.assertFalse(self.ledger.exists())

    def test_save_then_load_round_trips(self):
        payload = _payload()
        save_session_ledger(self.ledger, payload)
        self.assertEqual(load_session_ledger(self.ledger), payload)

    def test_corrupt_json_preserves_original_bytes(self):
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_bytes(b"{broken")
        with self.assertRaises(SessionThreadLedgerCorruptError) as caught:
            load_session_ledger(self.ledger)
        self.assertEqual(caught.exception.code, "session_ledger_corrupt")
        self.assertEqual(self.ledger.read_bytes(), b"{broken")

    def test_nested_corruption_is_rejected_and_file_preserved(self):
        message = _payload()["messages"][0]
        cases = (
            {"sessions": {"a": {}}},
            {"sessions": {"sess-1": _record(session_id="other")}},
            {"sessions": {"sess-1": _record(registered_at=True)}},
            {"sessions": {"sess-1": _record(native_session_id={"x": 1})}},
            {"links": [["only-one"]]},
            {"links": [{"sessions": ["a"]}]},
            {"messages": [{}]},
            {"messages": [{**message, "hops": True}]},
            {"messages": [{**message, "ttl_seconds": "60"}]},
            {"messages": [{k: v for k, v in message.items() if k != "expires_at"}]},
            {"messages": [{**message, "body": "tampered"}]},
            {"intents": [{"intent_id": "i-1"}]},
            {"policy": "readonly"},
        )
        self.ledger.parent.mkdir(parents=True)
        for patch in cases:
            with self.subTest(patch=patch):
                raw = json.dumps({**_payload(), **patch}).encode("utf-8")
                self.ledger.write_bytes(raw)
                with self.assertRaises(SessionThreadLedgerCorruptError):
                    load_session_ledger(self.ledger)
                self.assertEqual(self.ledger.read_bytes(), raw)

    def test_message_integrity_codes_are_specific(self):
        message = _payload()["messages"][0]
        for code, patch in (
            ("session_ledger_invalid_message_expires_at",
             {k: v for k, v in message.items() if k != "expires_at"}),
            ("session_ledger_message_body_digest_mismatch", {**message, "body": "tampered"}),
        ):
            with self.assertRaises(SessionThreadLedgerCorruptError) as caught:
                validate_session_ledger({**_payload(), "messages": [patch]})
            self.assertEqual(str(caught.exception), code)

    def test_invalid_top_level_fields_fail_closed(self):
        for payload in ({"schema": SESSION_LEDGER_SCHEMA, "sessions": []},
                        {"schema": "other/1", "sessions": {}}, []):
            with self.assertRaises(SessionThreadLedgerCorruptError):
                validate_session_ledger(payload)

    def test_lock_guard_writes_through_file_lock(self):
        with locked_session_ledger(self.ledger):
            save_session_ledger(self.ledger, empty_session_ledger())
        self.assertTrue(self.ledger.is_file())
        self.assertEqual(compute_canonical_digest({"b": 1, "a": 2}),
                         compute_canonical_digest({"a": 2, "b": 1}))


class SummaryBudgetTests(_CodeCase):
    def test_chinese_text_is_truncated_within_4096_bytes(self):
        summary = build_bounded_handoff_summary("sess-1", summary_text="中" * 5000)
        carried = summary["summary_text"]
        self.assertLessEqual(len(carried.encode("utf-8")), MAX_SUMMARY_BYTES)
        self.assertEqual(summary["carried_bytes"], len(carried.encode("utf-8")))
        self.assertEqual(summary["original_chars"], 5000)
        self.assertTrue(summary["truncated"])
        self.assertEqual(summary["summary_sha256"],
                         hashlib.sha256(carried.encode("utf-8")).hexdigest())

    def test_emoji_truncation_never_splits_a_character(self):
        summary = build_bounded_handoff_summary("sess-1", summary_text="🙂" * 3000)
        self.assertLessEqual(summary["carried_bytes"], MAX_SUMMARY_BYTES)
        self.assertEqual(summary["summary_text"].encode("utf-8").decode("utf-8"),
                         summary["summary_text"])

    def test_byte_limit_must_stay_within_hard_cap(self):
        for bad in (5000, 0, -1, True, "4096"):
            self.assertCode("invalid_summary_byte_limit", build_bounded_handoff_summary,
                            "sess-1", summary_text="x", max_summary_bytes=bad)

    def test_char_limit_cannot_widen_the_byte_contract(self):
        summary = build_bounded_handoff_summary(
            "sess-1", summary_text="中" * 5000, max_summary_chars=10 ** 9)
        self.assertLessEqual(summary["carried_bytes"], MAX_SUMMARY_BYTES)
        clamped = build_bounded_handoff_summary(
            "sess-1", summary_text="abcdef", max_summary_chars=3)
        self.assertEqual((clamped["carried_chars"], clamped["truncated"]), (3, True))
        self.assertCode("invalid_max_summary_chars", build_bounded_handoff_summary,
                        "sess-1", summary_text="x", max_summary_chars=0)

    def test_whitespace_is_not_silently_stripped(self):
        text = "  leading and trailing  "
        summary = build_bounded_handoff_summary("sess-1", summary_text=text)
        self.assertEqual(summary["summary_text"], text)
        self.assertEqual(summary["carried_chars"], len(text))
        self.assertFalse(summary["truncated"])

    def test_blank_summary_is_rejected(self):
        for bad in ("", "   ", None):
            self.assertCode("handoff_summary_required", build_bounded_handoff_summary,
                            "sess-1", summary_text=bad)


class NativeResumeTests(_CodeCase):
    def test_verified_capability_binds_native_pointer_and_digest(self):
        capability = {"supports_native_resume": True, "adapter": "alpha-a1"}
        plan = _plan(adapter_capability=capability)
        self.assertEqual((plan["schema"], plan["mode"]),
                         (HANDOFF_PLAN_SCHEMA, "native_resume"))
        self.assertEqual(plan["native_session_id"], "native-alpha-1")
        self.assertEqual(plan["capability_digest"], compute_canonical_digest(capability))
        self.assertIsNone(plan["fallback_reason"])
        self.assertEqual(plan["plan_digest"],
                         compute_canonical_digest({k: v for k, v in plan.items()
                                                   if k != "plan_digest"}))
        proxy = types.MappingProxyType({"supports_native_resume": True, "adapter_id": "demo"})
        proxied = _plan(adapter_capability=proxy)
        self.assertEqual((proxied["mode"], proxied["capability_digest"]),
                         ("native_resume", compute_canonical_digest(dict(proxy))))

    def test_default_flag_is_fail_closed(self):
        self.assertCode("handoff_summary_required", _plan, allow_native_resume=False)
        plan = _plan(allow_native_resume=False, summary_text="ctx")
        self.assertEqual((plan["mode"], plan["fallback_reason"]),
                         ("cross_executor_handoff", None))

    def test_non_boolean_flag_is_rejected(self):
        for bad in ("false", "true", 1, 0, None):
            self.assertCode("invalid_boolean_flag", _plan, allow_native_resume=bad)

    def test_missing_capability_is_unverified(self):
        self.assertCode("native_capability_unverified", _plan, adapter_capability=None)
        plan = _plan(adapter_capability=None, summary_text="ctx")
        self.assertEqual((plan["mode"], plan["fallback_reason"]),
                         ("cross_executor_handoff", "native_capability_unverified"))
        self.assertIsNone(plan["capability_digest"])

    def test_unsupported_and_non_boolean_capability_never_claim_native(self):
        self.assertCode("native_resume_unsupported", _plan,
                        adapter_capability={"supports_native_resume": False})
        for value in ("yes", 1, None):
            self.assertCode("native_capability_unverified", _plan,
                            adapter_capability={"supports_native_resume": value})

    def test_revision_drift_and_missing_pointer(self):
        self.assertCode("different_executor", _plan, target_revision="rev-2")
        self.assertCode("native_pointer_missing", _plan,
                        session_record=_record(native_session_id="   "))


class CrossExecutorTests(_CodeCase):
    def test_source_and_target_revision_are_bound(self):
        plan = _cross()
        self.assertEqual((plan["source_revision"], plan["target_revision"],
                          plan["revision"]), ("rev-1", "rev-2", "rev-2"))
        self.assertEqual(plan["handoff"]["summary_text"], "handoff context")
        self.assertEqual(plan["plan_digest"],
                         compute_canonical_digest({k: v for k, v in plan.items()
                                                   if k != "plan_digest"}))

    def test_expected_source_revision_drift_is_rejected(self):
        self.assertEqual(_cross(expected_source_revision="rev-1")["source_revision"], "rev-1")
        self.assertCode("source_revision_mismatch", _cross, expected_source_revision="rev-0")

    def test_summary_content_binds_the_handoff_digest(self):
        first = _cross()["handoff"]["handoff_digest"]
        self.assertEqual(len(first), 64)
        self.assertEqual(first, _cross()["handoff"]["handoff_digest"])
        self.assertNotEqual(first, _cross(summary_text="other")["handoff"]["handoff_digest"])


class PermissionTests(_CodeCase):
    def test_single_rank_table_and_normalization(self):
        self.assertEqual([permission_rank(name) for name in (
            "readonly", "workspace_write", "network_write", "full_write")], [0, 1, 2, 3])
        self.assertEqual(normalize_permission_set("  readonly  "), "readonly")
        for bad in ("", "root_access", "readonly_zero_shell_zero_write", None, 1):
            self.assertCode("unknown_permission_set", permission_rank, bad)

    def test_escalation_is_always_denied(self):
        for target in ("workspace_write", "network_write", "full_write"):
            self.assertCode("permission_escalation_denied", _plan,
                            target_permission_set=target)
            self.assertCode("permission_escalation_denied", _cross,
                            target_permission_set=target)

    def test_same_level_and_downgrade_are_recorded(self):
        plan = _plan(session_record=_record(permission_set="full_write"),
                     target_permission_set="workspace_write")
        self.assertEqual((plan["source_permission"], plan["target_permission"]),
                         ("full_write", "workspace_write"))
        plan = _cross(session_record=_record(permission_set="network_write"),
                      target_permission_set="readonly")
        self.assertEqual(plan["target_permission"], "readonly")


if __name__ == "__main__":
    unittest.main()
