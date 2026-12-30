"""S6 Wave 1B: allow_session grants, effort slots, bridge lease fence and grant scan isolation."""
from __future__ import annotations
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from synodx.orchestration.mobile import mobile_task_executor_render as render
from synodx.orchestration.mobile import mobile_task_turn_approval as ap
from synodx.orchestration.mobile import mobile_task_turn_approval_session as aps
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, iter_active_turns, resolve_turn_store_dir, update_task_turn
from synodx.storage.ledgers.store_session_grants import grants_state_path, issue_session_grant, revoke_session_grant

_OK = {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0, "error_code": None,
       "stderr_excerpt": "", "duration_ms": 1, "process_spawned": True, "qualified_stop_proven": True}

def _executor(pool="pool-a", model="model-a", **over) -> dict:
    return {"pool": pool, "modes": ["ask", "work"], "argv_template": ["run"],
            "stdin_mode": "prompt", "output_mode": "stdout", "timeout_sec": 30,
            "idle_timeout_sec": 10, "liveness_mode": "process_activity",
            "graceful_stop_sec": 3.0, "declared_readonly": True, "cwd_override": None,
            "resolved_model": model, "model_id": model, **over}

def _binding(root, turn_id, *, executor=None, revision="rev-1", frozen_effort="") -> dict:
    return ap.build_approval_binding(
        root, turn_id=turn_id, project_id="p", session_id="s", revision=revision, mode="ask",
        prompt="hello", required_permission="readonly", chosen_executor=executor or _executor(),
        created_at=1000, frozen_effort=frozen_effort)

def _expand(spec: dict) -> list[str]:
    return render._expand_argv(spec, "prompt", Path("p.md"), Path("o.txt"), Path("root"))

class GrantCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="s6-grants-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.turns = resolve_turn_store_dir(self.root, self.state)
    def tearDown(self):
        self._tmp.cleanup()
    def _read(self, turn_id, strict_corrupt=False):
        return get_task_turn(self.root, turn_id, state_dir=self.state, strict_corrupt=strict_corrupt)
    def _update(self, turn_id, fields):
        return update_task_turn(self.root, turn_id, fields, state_dir=self.state)
    def _awaiting(self, turn_id, binding, *, frozen_effort=None):
        extra = {"approval_required": True, "project_id": "p", "session_id": "s", **binding}
        return create_task_turn(
            self.root, prompt="hello", state_dir=self.state, turn_id=turn_id,
            initial_status="awaiting_approval", revision=binding["revision"],
            frozen_effort=frozen_effort, extra_fields=extra, now_ts=1000)
    def _prepare_session_grant(self, executor, turn_id="trn-1", *, frozen_effort="",
                               transition_ts=1001, ttl_sec=1800, max_uses=20):
        binding = _binding(self.root, turn_id, executor=executor, frozen_effort=frozen_effort)
        self._awaiting(turn_id, binding, frozen_effort=frozen_effort or None)
        session_turn = aps.transition_approval_with_session_grant(
            self.turns, turn_id=turn_id, action="allow_session", actor_id="owner",
            actor_role="owner", live_revision="rev-1", read_turn=self._read,
            update_turn=self._update, now_ts=transition_ts, grant_ttl_sec=ttl_sec,
            grant_max_uses=max_uses)
        return binding, session_turn
    def _auto(self, turn_id, binding, *, live_revision="rev-1", now_ts=1010, apply=True):
        result = aps.try_auto_approve_with_grant(
            self.turns, turn_id=turn_id, project_id="p", session_id="s", mode="ask",
            required_permission="readonly", live_revision=live_revision,
            binding={**binding, "frozen_effort": binding.get("frozen_effort", "")}, now_ts=now_ts)
        if apply and result.get("approved"):
            self._update(turn_id, {**result["extra_fields"], "status": "queued"})
        return result
    def _assert_fallback(self, turn_id, binding, reason, **kwargs):
        result = self._auto(turn_id, binding, **kwargs)
        self.assertEqual((result["approved"], result["reason"]), (False, reason))
        self.assertEqual(self._read(turn_id)["status"], "awaiting_approval")
    def _verify(self, turn, executor, *, now_ts=1005, grant_validator=None):
        return ap.verify_launch_binding(
            self.root, turn, chosen_executor=executor, live_revision="rev-1",
            now_ts=now_ts, grant_validator=grant_validator)
    def _grant(self, grant_id):
        return json.loads(grants_state_path(self.turns).read_text(encoding="utf-8"))["grants"][grant_id]

class SessionGrantTests(GrantCase):
    def test_allow_session_issues_and_auto_approves_once(self):
        executor = _executor()
        _binding_obj, session_turn = self._prepare_session_grant(executor)
        grant_id = session_turn.get("session_grant_id")
        self.assertEqual((session_turn["status"], session_turn["approval_action"]),
                         ("queued", "allow_session"))
        self.assertTrue(isinstance(grant_id, str) and grant_id.startswith("sgr-"))
        grant = self._grant(grant_id)
        self.assertEqual((grant["used_count"], grant["consumed_turn_ids"]), (0, []))
        self.assertEqual((grant["approved_pool"], grant["approved_model"], grant["revision"]),
                         ("pool-a", "model-a", "rev-1"))
        auto_binding = _binding(self.root, "trn-auto")
        self._awaiting("trn-auto", auto_binding)
        result = self._auto("trn-auto", auto_binding)
        self.assertTrue(result["approved"])
        self.assertEqual(result["extra_fields"]["session_grant_id"], grant_id)
        self.assertEqual(result["extra_fields"]["auto_approved_by_grant"], True)
        saved = self._read("trn-auto")
        self.assertEqual((saved["status"], saved["approval_action"], saved["approved_by"]),
                         ("queued", "allow_session", "owner"))
        consumed = self._grant(grant_id)
        self.assertEqual((consumed["used_count"], consumed["consumed_turn_ids"]), (1, ["trn-auto"]))
        replay = self._auto("trn-auto", auto_binding, now_ts=1011, apply=False)
        self.assertTrue(replay["approved"])
        again = self._grant(grant_id)
        self.assertEqual((again["used_count"], again["consumed_turn_ids"]), (1, ["trn-auto"]))
    def test_revoke_after_consume_keeps_used_count_and_rejects_later(self):
        executor = _executor()
        _binding_obj, session_turn = self._prepare_session_grant(executor)
        grant_id = session_turn["session_grant_id"]
        first = _binding(self.root, "trn-used")
        self._awaiting("trn-used", first)
        self.assertTrue(self._auto("trn-used", first)["approved"])
        revoked = revoke_session_grant(self.turns, grant_id=grant_id, actor_id="owner",
                                       reason="owner_revoked", now_ts=1020)
        self.assertEqual((revoked["used_count"], revoked["consumed_turn_ids"]), (1, ["trn-used"]))
        later = _binding(self.root, "trn-later")
        self._awaiting("trn-later", later)
        self._assert_fallback("trn-later", later, "grant_revoked", now_ts=1021)
    def test_expired_grant_falls_back_to_awaiting(self):
        self._prepare_session_grant(_executor(), ttl_sec=10, transition_ts=1001)
        target = _binding(self.root, "trn-exp")
        self._awaiting("trn-exp", target)
        self._assert_fallback("trn-exp", target, "grant_expired", now_ts=1012)
    def test_exhausted_grant_falls_back_to_awaiting(self):
        self._prepare_session_grant(_executor(), max_uses=1)
        first = _binding(self.root, "trn-one")
        self._awaiting("trn-one", first)
        self.assertTrue(self._auto("trn-one", first)["approved"])
        second = _binding(self.root, "trn-two")
        self._awaiting("trn-two", second)
        self._assert_fallback("trn-two", second, "grant_exhausted")
    def test_head_and_fingerprint_drift_fall_back(self):
        self._prepare_session_grant(_executor())
        head = _binding(self.root, "trn-head")
        self._awaiting("trn-head", head)
        self._assert_fallback("trn-head", head, "grant_binding_mismatch", live_revision="rev-2")
        fingerprint = _binding(self.root, "trn-fp")
        self._awaiting("trn-fp", fingerprint)
        self._assert_fallback("trn-fp", {**fingerprint, "executor_fingerprint": "0" * 64},
                              "grant_binding_mismatch")
    def test_effort_drift_falls_back_to_awaiting(self):
        _binding_obj, session_turn = self._prepare_session_grant(
            _executor(), turn_id="trn-eff", frozen_effort="high")
        self.assertEqual(self._grant(session_turn["session_grant_id"])["frozen_effort"], "high")
        target = _binding(self.root, "trn-eff-2")
        self._awaiting("trn-eff-2", target)
        self._assert_fallback("trn-eff-2", {**target, "frozen_effort": "low"},
                              "grant_binding_mismatch")

class LaunchGrantValidationTests(GrantCase):
    def test_revoked_grant_rejects_queued_launch_binding(self):
        executor = _executor()
        self._prepare_session_grant(executor, "trn-queued")
        turn = self._read("trn-queued")
        validator = aps.build_grant_launch_validator(self.turns)
        ok, code, rendered = self._verify(turn, executor, grant_validator=validator)
        self.assertEqual((ok, code), (True, None))
        self.assertTrue(rendered)
        revoke_session_grant(self.turns, grant_id=turn["session_grant_id"], actor_id="owner",
                             now_ts=1006)
        self.assertEqual(self._verify(turn, executor, now_ts=1007, grant_validator=validator),
                         (False, "approval_binding_drifted", None))
    def test_missing_grant_validator_fails_closed(self):
        executor = _executor()
        self._prepare_session_grant(executor, "trn-nov")
        turn = self._read("trn-nov")
        self.assertEqual(self._verify(turn, executor),
                         (False, "approval_binding_drifted", None))
        legacy = {**turn, "approval_action": "allow_once"}
        self.assertEqual(self._verify(legacy, executor),
                         (False, "approval_binding_drifted", None))

class EffortSlotTests(unittest.TestCase):
    def test_effort_slot_expands_allowed_values(self):
        for effort in ("low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                spec = {"argv_template": ["agent", "--effort", "{effort}"], "resolved_effort": effort}
                self.assertEqual(_expand(spec), ["agent", "--effort", effort])
                frozen = {"argv_template": ["agent", "{effort}"], "frozen_effort": effort}
                self.assertEqual(_expand(frozen), ["agent", effort])
    def test_invalid_effort_raises_effort_error_400(self):
        for effort in ("turbo", "max", "very-high"):
            with self.subTest(effort=effort):
                spec = {"argv_template": ["agent", "{effort}"], "resolved_effort": effort}
                with self.assertRaises(render.EffortError) as caught:
                    _expand(spec)
                self.assertEqual((caught.exception.code, caught.exception.status_code),
                                 ("invalid_effort", 400))
    def test_empty_effort_keeps_s5_command_digest_bytes(self):
        turn = {"project_id": "p", "mode": "ask", "approved_pool": "pool-a",
                "approved_model": "model-a", "required_permission": "readonly",
                "executor_fingerprint": "fp", "frozen_prompt_sha256": "sha"}
        keys = ("project_id", "mode", "approved_pool", "approved_model", "required_permission",
                "executor_fingerprint", "frozen_prompt_sha256")
        payload = {key: turn[key] for key in keys}
        expected = hashlib.sha256(json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(ap._command_digest(turn), expected)
        self.assertEqual(ap._command_digest({**turn, "frozen_effort": ""}), expected)
        self.assertNotEqual(ap._command_digest({**turn, "frozen_effort": "high"}), expected)
        empty = {"argv_template": ["{effort}"], "resolved_effort": ""}
        self.assertEqual(_expand(empty), [""])

class BridgeFenceAndScanTests(GrantCase):
    def setUp(self):
        super().setUp()
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.root)
        cfg = self.root / "coordination" / "project-config.json"
        write_active_test_config(self.root, {
            "schema": "project-coop-config/1", "enforce_pool_gates": False,
            "default_pool_enabled": True, "pool_usage_weights": {}}, config_path=cfg)
        self.exec_path = self.root / "executors.json"
        self.exec_path.write_text(json.dumps([{
            "pool": "pool-a", "model_id": "model-a", "modes": ["ask", "work"],
            "argv_template": ["run"], "skip_which_check": True}]), encoding="utf-8")
    def test_bridge_fence_blocks_start_then_passes_effort(self):
        turn = create_task_turn(self.root, prompt="fence", state_dir=self.state, frozen_effort="high")
        gate, acquired, released, calls = {"open": False}, [], [], []
        hook = lambda _proc: None
        fence = lambda: gate["open"]
        def fake(spec, prompt, root, cancel_event=None, frozen_prompt=None,
                 lease_fence_fn=None, child_process_hook=None):
            calls.append((dict(spec), lease_fence_fn, child_process_hook))
            return dict(_OK)
        bridge = MobileTaskBridge(
            self.root, state_dir=self.state, executors_path=self.exec_path, executor_fn=fake,
            lease_fence_fn=fence, child_process_hook=hook,
            pool_acquirer=lambda pool: acquired.append(pool) or True,
            pool_releaser=lambda pool: released.append(pool), poll_interval_sec=0.05)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(calls, [])
        blocked = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual((blocked["status"], blocked.get("selected_pool")), ("queued", None))
        self.assertEqual((acquired, released), (["pool-a"], ["pool-a"]))
        gate["open"] = True
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(len(calls), 1)
        spec, seen_fence, seen_hook = calls[0]
        self.assertEqual((spec["frozen_effort"], spec["resolved_effort"]), ("high", "high"))
        self.assertIs(seen_fence, fence)
        self.assertIs(seen_hook, hook)
        self.assertEqual(get_task_turn(self.root, turn["turn_id"], state_dir=self.state)["status"],
                         "completed")
    def test_grants_state_file_not_scanned_as_corrupt_turn(self):
        issue_session_grant(
            self.turns, project_id="p", session_id="s", actor_id="owner", mode="ask",
            approved_pool="pool-a", approved_model="model-a", executor_fingerprint="fp",
            required_permission="readonly", revision="rev-1", now_ts=1000)
        state_path = grants_state_path(self.turns)
        self.assertTrue(state_path.is_file())
        self.assertEqual(state_path.parent.name, "grants")
        turn = create_task_turn(self.root, prompt="scan", state_dir=self.state)
        rows = iter_active_turns(self.root, state_dir=self.state, strict_corrupt=True)
        self.assertEqual([row["turn_id"] for row in rows], [turn["turn_id"]])

if __name__ == "__main__":
    unittest.main()
