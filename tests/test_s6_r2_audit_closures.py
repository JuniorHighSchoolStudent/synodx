"""S6 R2 审计闭合：授权次数耗尽、``observe`` 意图门禁、请求体与 TTL 边界。"""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard import dashboard_fanout_intent_routes as routes
from synodx.orchestration.mobile import mobile_task_turn_approval_session as aps
from synodx.orchestration.mobile.mobile_task_turn_approval import compute_executor_fingerprint
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.orchestration.sessions.session_intent_consumer import IntentConsumerError, _decide_intent
from synodx.storage.ledgers.store_session_grants import is_session_grant_valid, issue_session_grant, match_and_consume_session_grant

_CTX = {"project_id": "p", "session_id": "s", "mode": "ask", "approved_pool": "pool-a",
        "approved_model": "model-a", "required_permission": "readonly", "revision": "rev-1"}


class GrantExhaustionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="s6r2-grant-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.turns = resolve_turn_store_dir(self.root, self.root / "state")
        self.executor = {"pool": "pool-a", "model_id": "model-a", "resolved_model": "model-a",
                         "modes": ["ask", "work"], "argv_template": ["run"]}
        self.fp = compute_executor_fingerprint(self.executor)

    def _issue(self, max_uses=1):
        return issue_session_grant(self.turns, actor_id="owner", executor_fingerprint=self.fp,
                                   max_uses=max_uses, now_ts=1000, **_CTX)

    def _consume(self, turn_id):
        return match_and_consume_session_grant(self.turns, turn_id=turn_id, now_ts=1005,
                                               executor_fingerprint=self.fp, **_CTX)

    def _valid(self, grant_id):
        return is_session_grant_valid(self.turns, grant_id=grant_id, now_ts=1005,
                                      executor_fingerprint=self.fp, **_CTX)

    def _turn(self, turn_id, **over):
        return {"turn_id": turn_id, "frozen_effort": "", **_CTX, **over}

    def test_exhausted_grant_invalid_for_generic_query(self):
        grant = self._issue(max_uses=2)
        self.assertTrue(self._consume("trn-a")["matched"])
        self.assertTrue(self._valid(grant["grant_id"]))
        self.assertTrue(self._consume("trn-b")["matched"])
        self.assertFalse(self._valid(grant["grant_id"]))

    def test_launch_validator_distinguishes_consumed_initial_and_forged(self):
        grant_id = self._issue(max_uses=1)["grant_id"]
        self.assertTrue(self._consume("trn-auto")["matched"])
        self.assertFalse(self._valid(grant_id))
        validator = aps.build_grant_launch_validator(self.turns)
        consumed = self._turn("trn-auto", session_grant_id=grant_id, auto_approved_by_grant=True)
        self.assertTrue(validator(consumed, self.executor, "rev-1", 1005))
        initial = self._turn("trn-owner", session_grant_id=grant_id)
        self.assertTrue(validator(initial, self.executor, "rev-1", 1005))
        forged = self._turn("trn-forged", session_grant_id=grant_id, auto_approved_by_grant=True)
        self.assertFalse(validator(forged, self.executor, "rev-1", 1005))


class ObserveIntentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="s6r2-observe-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        self.calls = []

    def _selector(self, root, *, mode, effective_config):
        self.calls.append((mode, effective_config))
        return {"pool": "pool-a", "model_id": "model-a"}

    def _boom(self, *_args, **_kwargs):
        raise IntentConsumerError("readonly_executor_unavailable", status_code=409)

    def _decide(self, perm, cfg, selector):
        hub = mock.Mock()
        hub.matches_project_identity.return_value = True
        intent = {"intent_id": "i-1", "intent_digest": "d-1", "project_id": "p1",
                  "permission_set": perm, "revision": "r" * 4, "requester_session_id": "s-a",
                  "prompt_summary": "go"}
        return _decide_intent(
            intent, project_resolver=lambda _pid: {"project_root": self.root,
                                                   "effective_config": cfg},
            live_revision_fn=lambda _root: "r" * 4, hub=hub, selector=selector,
            stamp=100, state_dir=self.root / "state")

    def test_observe_rejects_write_permission(self):
        result = self._decide("workspace_write", {"mode": "observe"}, self._selector)
        self.assertEqual((result["action"], result["reason"]), ("rejected", "project_observe_only"))
        self.assertEqual(self.calls, [])

    def test_observe_readonly_validates_executor_and_surfaces_error(self):
        blocked = self._decide("readonly", {"mode": "observe"}, self._boom)
        self.assertEqual((blocked["action"], blocked["reason"]),
                         ("rejected", "readonly_executor_unavailable"))
        cfg = {"mode": "observe"}
        allowed = self._decide("readonly", cfg, self._selector)
        self.assertEqual(allowed["action"], "enqueued")
        self.assertEqual(self.calls, [("ask", cfg)])

    def test_non_observe_readonly_keeps_selector_untouched(self):
        result = self._decide("readonly", {}, self._selector)
        self.assertEqual((result["action"], self.calls), ("enqueued", []))


class RouteBoundaryTests(unittest.TestCase):
    def _handler(self, body, length=None):
        handler = type("FakeHandler", (), {})()
        handler.headers = {} if length is None else {"Content-Length": str(length)}
        handler._post_body_read = False
        handler._drain_unread_body = lambda: None
        handler.reads, handler.sent = [], []
        handler._send = lambda status, payload: handler.sent.append((status, payload))
        handler._body = lambda: handler.reads.append(body) or body
        return handler

    def test_oversized_content_length_rejected_before_read(self):
        handler = self._handler({"proposal": {}}, length=262145)
        routes._guarded(handler, lambda: routes._bounded_body(handler))
        self.assertEqual(handler.sent, [(413, {"error": "payload_too_large"})])
        self.assertEqual(handler.reads, [])
        allowed = self._handler({"proposal": {}}, length=10)
        self.assertEqual(routes._bounded_body(allowed), {"proposal": {}})

    def test_invalid_ttl_maps_to_400(self):
        for raw in (0, 86401, True, "1800", 1.5, -1):
            with self.subTest(raw=raw):
                handler = self._handler({})
                routes._guarded(handler, lambda: routes._parse_fanout_ttl(raw))
                self.assertEqual(handler.sent, [(400, {"error": "invalid_fanout_ttl"})])
        self.assertEqual(routes._parse_fanout_ttl(None), 1800)
        self.assertEqual(routes._parse_fanout_ttl(86400), 86400)


if __name__ == "__main__":
    unittest.main()
