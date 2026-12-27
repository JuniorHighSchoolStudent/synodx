"""`session` CLI 子命令端到端测试：登记/连接/消息/续接/派发意图与错误码。"""

import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from synodx.interfaces.cli import cli
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.orchestration.sessions.session_context_snapshot import build_session_context_snapshot

SESSION = {"session_id": "s-a", "project_id": "p1", "pool": "poolx", "model": "m1",
           "permission_set": "readonly", "revision": "r1", "native_session_id": "native-a"}


class SessionCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "ledger.json"
        self.parser = cli.parser()

    def run_cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.execute(self.parser.parse_args(list(argv)))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def spec(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def register(self, session_id="s-a", project_id="p1", now_ts="0", **over):
        payload = dict(SESSION, session_id=session_id, project_id=project_id, **over)
        spec = self.spec(f"reg-{session_id}.json", payload)
        return self.run_cli("session", "register", "--ledger", str(self.ledger),
                            "--spec", str(spec), "--now-ts", now_ts)

    def link(self, left="s-a", right="s-b"):
        return self.run_cli("session", "link", "--ledger", str(self.ledger),
                            "--session-a", left, "--session-b", right, "--now-ts", "5")

    def send(self, sender="s-a", recipient="s-b", body="hi", *extra):
        return self.run_cli("session", "send", "--ledger", str(self.ledger),
                            "--from", sender, "--to", recipient, "--body", body,
                            "--now-ts", "10", *extra)

    def test_register_link_list_send_read_flow(self):
        code, record = self.register()
        self.assertEqual((code, record["session_id"], record["revision"]), (0, "s-a", "r1"))
        self.assertEqual(self.register("s-b")[0], 0)
        visible = self.run_cli("session", "list", "--ledger", str(self.ledger),
                               "--session-id", "s-a")
        self.assertEqual((visible[0], visible[1]["visible_sessions"]), (0, []))
        self.assertEqual(self.link()[0], 0)
        visible = self.run_cli("session", "list", "--ledger", str(self.ledger),
                               "--session-id", "s-a")
        self.assertEqual([row["session_id"] for row in visible[1]["visible_sessions"]], ["s-b"])
        code, message = self.send()
        self.assertEqual((code, message["status"], message["expires_at"]), (0, "queued", 3610))
        code, read = self.run_cli("session", "read", "--ledger", str(self.ledger),
                                  "--session-id", "s-b", "--now-ts", "20")
        self.assertEqual(code, 0)
        self.assertEqual(read["messages"][0]["status"], "delivered")
        self.assertEqual(read["messages"][0]["delivered_at"], 20)

    def test_read_expired_and_no_mark_delivered(self):
        self.register()
        self.register("s-b")
        self.link()
        self.run_cli("session", "send", "--ledger", str(self.ledger), "--from", "s-a",
                     "--to", "s-b", "--body", "hi", "--now-ts", "10",
                     "--policy", str(self.spec("ttl.json", {"message_ttl_seconds": 5})))
        code, read = self.run_cli("session", "read", "--ledger", str(self.ledger),
                                  "--session-id", "s-b", "--now-ts", "20",
                                  "--no-mark-delivered", "--include-expired")
        self.assertEqual(code, 0)
        self.assertEqual((read["messages"][0]["status"], read["expired_count"]), ("expired", 1))

    def test_send_to_unlinked_session_exits_2(self):
        self.register()
        self.register("s-b")
        code, body = self.send()
        self.assertEqual((code, body["schema"], body["code"]),
                         (2, "session-cli-error/1", "session_not_linked"))

    def test_corrupt_ledger_fails_closed_with_exit_2(self):
        self.ledger.write_bytes(b"{broken")
        code, body = self.register()
        self.assertEqual(code, 2)
        self.assertEqual(body["schema"], "session-cli-error/1")
        self.assertEqual(body["code"], "session_ledger_corrupt")
        self.assertEqual(self.ledger.read_bytes(), b"{broken")

    def test_continue_native_resume_and_cross_executor_summary(self):
        code, record = self.register()
        self.assertEqual(code, 0)
        spec = self.spec("continue-native.json", {
            "session_record": record, "target_pool": "poolx", "target_model": "m1",
            "target_permission_set": "readonly", "revision": "r1",
            "allow_native_resume": True,
            "adapter_capability": {"supports_native_resume": True}})
        code, plan = self.run_cli("session", "continue", "--spec", str(spec))
        self.assertEqual((code, plan["mode"]), (0, "native_resume"))
        self.assertEqual(plan["native_session_id"], "native-a")
        spec = self.spec("continue-unverified.json", {
            "session_record": SESSION, "target_pool": "poolx", "target_model": "m1",
            "target_permission_set": "readonly", "revision": "r1",
            "allow_native_resume": True})
        code, body = self.run_cli("session", "continue", "--spec", str(spec))
        self.assertEqual((code, body["code"]), (2, "native_capability_unverified"))
        spec = self.spec("continue-cross.json", {
            "session_record": SESSION, "target_pool": "pooly", "target_model": "m2",
            "target_permission_set": "readonly", "revision": "r2",
            "summary_text": "handoff", "max_summary_chars": 3})
        code, plan = self.run_cli("session", "continue", "--spec", str(spec))
        self.assertEqual((code, plan["mode"], plan["handoff"]["carried_chars"]),
                         (0, "cross_executor_handoff", 3))

    def test_continue_uses_record_permission_unless_target_is_explicit(self):
        manifest = self.spec("skills.json", {
            "schema": "skill-binding-manifest/1", "bindings": [{
                "skill_id": "build", "version": "1", "source_kind": "project_declared",
                "enabled": True, "content_sha256": "a" * 64, "effective_scope": "workspace_write",
                "external_state": "verified_enabled"}]})
        context = dict(project_root=str(self.root), skill_manifest_path=manifest.name)
        code, record = self.register(permission_set="workspace_write", **context)
        self.assertEqual(code, 0)
        payload = dict(context, session_record=record, target_pool="poolx", target_model="m1",
                       revision="r1", allow_native_resume=True,
                       adapter_capability={"supports_native_resume": True})
        args = ("session", "continue", "--spec")
        code, plan = self.run_cli(*args, str(self.spec("inherit.json", payload)))
        self.assertEqual((code, plan.get("mode"), plan.get("permission_set")),
                         (0, "native_resume", "workspace_write"))
        for change in ({"target_permission_set": "readonly"}, {"session_record": ["invalid"]}):
            spec = self.spec("restricted.json", {**payload, **change})
            code, error = self.run_cli(*args, str(spec))
            self.assertEqual((code, error["code"]), (2, "skill_scope_exceeds_role_permission"))

    def test_empty_project_live_registration_continue_and_drift(self):
        project = self.root / "empty"
        project.mkdir()
        snapshot = build_session_context_snapshot(project)
        fingerprint = snapshot["context_fingerprint"]
        expected = ("--expected-context-fingerprint", fingerprint)
        reg = self.spec("register.json", dict(SESSION, project_root="missing",
                        context_fingerprint=fingerprint, skill_bindings_digest=snapshot["skill_bindings_digest"]))
        code, record = self.run_cli("session", "register", "--ledger", str(self.ledger),
                                    "--project", str(project), "--spec", str(reg), *expected)
        self.assertEqual(code, 0)
        for key in ("context_fingerprint", "skill_bindings_digest"):
            self.assertEqual(record[key], snapshot[key])
        payload = dict(session_record=record, project_root=str(project), target_pool="poolx",
                       target_model="m1", target_permission_set="readonly", revision="r1",
                       allow_native_resume=True, adapter_capability={"supports_native_resume": True})
        args = ("session", "continue", "--spec", str(self.spec("next.json", payload)))
        code, plan = self.run_cli(*args, *expected)
        self.assertEqual((code, plan["mode"], plan["current_context_fingerprint"]),
                         (0, "native_resume", fingerprint))
        (project / "AGENTS.md").write_bytes(b"changed")
        code, body = self.run_cli(*args, "--project", str(project), *expected)
        self.assertEqual((code, body["code"]), (2, "expected_context_fingerprint_mismatch"))
        code, body = self.run_cli(*args)
        self.assertEqual((code, body["code"]), (2, "context_fingerprint_drifted"))
        self.spec("next.json", dict(payload, current_context_fingerprint=fingerprint))
        code, body = self.run_cli(*args)
        self.assertEqual((code, body["code"]), (2, "expected_context_fingerprint_mismatch"))

    def test_register_digest_assertions_never_override_live_snapshot(self):
        for fields, flags in (({"context_fingerprint": None}, ()),
                              ({"skill_bindings_digest": "a" * 64}, ()),
                              ({}, ("--expected-context-fingerprint", "b" * 64))):
            with self.subTest(fields=fields, flags=flags):
                spec = self.spec("reg.json", dict(SESSION, **fields))
                code, body = self.run_cli("session", "register", "--ledger", str(self.ledger),
                                          "--spec", str(spec), "--project", str(self.root), *flags)
                self.assertEqual((code, body["code"]), (2, "expected_context_fingerprint_mismatch"))
                self.assertFalse(self.ledger.exists())

    def test_escalation_denied_exits_2(self):
        spec = self.spec("continue-escalate.json", {
            "session_record": SESSION, "target_pool": "pooly", "target_model": "m2",
            "target_permission_set": "full_write", "revision": "r2",
            "summary_text": "handoff"})
        code, body = self.run_cli("session", "continue", "--spec", str(spec))
        self.assertEqual((code, body["code"]), (2, "permission_escalation_denied"))
        self.register()
        spec = self.spec("intent-escalate.json", {
            "requester_session_id": "s-a", "project_id": "p1", "target_role": "worker",
            "permission_set": "workspace_write", "prompt_summary": "go", "revision": "r1"})
        code, body = self.run_cli("session", "start-intent", "--ledger", str(self.ledger),
                                  "--spec", str(spec))
        self.assertEqual((code, body["code"]), (2, "permission_escalation_denied"))

    def test_start_intent_is_pending_only(self):
        self.register()
        spec = self.spec("intent.json", {
            "requester_session_id": "s-a", "project_id": "p1", "target_role": "worker",
            "permission_set": "readonly", "prompt_summary": "go", "revision": "r1"})
        code, intent = self.run_cli("session", "start-intent", "--ledger", str(self.ledger),
                                    "--spec", str(spec), "--now-ts", "7")
        self.assertEqual((code, intent["status"], intent["process_spawned"]),
                         (0, "pending_scheduler", False))
        self.assertTrue(intent["intent_id"].startswith("intent-"))

    def test_continue_rejects_non_bool_and_true_allow_escalation(self):
        base = {"session_record": SESSION, "target_pool": "pooly", "target_model": "m2",
                "target_permission_set": "readonly", "revision": "r2", "summary_text": "h"}
        for flag, code in (("false", "invalid_boolean_flag"), (1, "invalid_boolean_flag"),
                           (True, "permission_escalation_denied")):
            spec = self.spec("esc.json", dict(base, allow_escalation=flag))
            result = self.run_cli("session", "continue", "--spec", str(spec))
            self.assertEqual((result[0], result[1]["schema"], result[1]["code"]),
                             (2, "session-cli-error/1", code))
        spec = self.spec("esc.json", dict(base, allow_escalation=False))
        self.assertEqual(self.run_cli("session", "continue", "--spec", str(spec))[0], 0)

    def test_start_intent_list_requester_is_cli_error_not_traceback(self):
        self.register()
        spec = self.spec("bad.json", {
            "requester_session_id": ["s-a"], "project_id": "p1", "target_role": "w",
            "permission_set": "readonly", "prompt_summary": "go", "revision": "r1"})
        code, body = self.run_cli("session", "start-intent", "--ledger", str(self.ledger),
                                  "--spec", str(spec))
        self.assertEqual((code, body["schema"], body["code"]),
                         (2, "session-cli-error/1", "invalid_session_id"))

    def test_start_intent_forwards_idempotency_and_oversize_summary(self):
        self.register()
        payload = {"requester_session_id": "s-a", "project_id": "p1", "target_role": "w",
                   "permission_set": "readonly", "prompt_summary": "go", "revision": "r1",
                   "idempotency_key": "k", "ttl_seconds": 50}
        args = ("session", "start-intent", "--ledger", str(self.ledger), "--spec")
        first = self.run_cli(*args, str(self.spec("i.json", payload)), "--now-ts", "7")[1]
        again = self.run_cli(*args, str(self.spec("i.json", payload)), "--now-ts", "8")[1]
        self.assertEqual((first["expires_at"], again["deduplicated"]), (57, True))
        payload.update(idempotency_key="k2", prompt_summary="x" * 4097)
        code, body = self.run_cli(*args, str(self.spec("big.json", payload)))
        self.assertEqual((code, body["code"]), (2, "intent_summary_too_large"))

    def test_nested_corrupt_ledger_fails_closed_with_exit_2(self):
        raw = json.dumps({"schema": "session-thread-ledger/1", "sessions": {"a": {}}}).encode()
        self.ledger.write_bytes(raw)
        code, body = self.register()
        self.assertEqual((code, body["schema"], body["code"]),
                         (2, "session-cli-error/1", "session_ledger_corrupt"))
        self.assertEqual(self.ledger.read_bytes(), raw)

    def test_output_is_atomic_and_leaves_no_temp_files(self):
        self.register()
        out = self.root / "nested" / "out.json"
        out.parent.mkdir()
        out.write_text("stale", encoding="utf-8")
        code, printed = self.run_cli("session", "list", "--ledger", str(self.ledger),
                                     "--session-id", "s-a", "--output", str(out))
        self.assertEqual((code, printed), (0, None))
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["visible_sessions"], [])
        self.assertEqual([p.name for p in out.parent.iterdir()], ["out.json"])
        code, _ = self.run_cli("session", "list", "--ledger", str(self.ledger),
                               "--session-id", "ghost", "--output", str(out))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["code"],
                         "session_not_registered")

    def test_error_codes_not_registered_self_link_and_self_message(self):
        self.register()
        self.assertEqual(self.link("s-a", "ghost")[1]["code"], "session_not_registered")
        self.assertEqual(self.link("s-a", "s-a")[1]["code"], "self_link_denied")
        self.assertEqual(self.send("s-a", "s-a")[1]["code"], "self_message_denied")
        self.assertEqual(self.send("ghost", "s-a")[1]["code"], "session_not_registered")

    def test_omitted_now_ts_uses_real_utc_seconds(self):
        before = int(time.time())
        spec = self.spec("real.json", dict(SESSION, session_id="s-r"))
        code, record = self.run_cli("session", "register", "--ledger", str(self.ledger),
                                    "--spec", str(spec))
        self.assertEqual(code, 0)
        self.assertTrue(before <= record["registered_at"] <= int(time.time()))
        code, fixed = self.register("s-f", now_ts="1000")
        self.assertEqual(fixed["registered_at"], 1000)

    def test_reregister_identity_conflict_exits_2(self):
        self.register()
        code, body = self.register(permission_set="workspace_write")
        self.assertEqual((code, body["code"]), (2, "session_identity_conflict"))

    def test_architecture_catalog_is_aligned_at_307_modules(self):
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        pkg = root / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        self.assertEqual(result["total_modules"], expected_count)


if __name__ == "__main__":
    unittest.main()
