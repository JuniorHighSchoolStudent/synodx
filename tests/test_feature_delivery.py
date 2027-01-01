"""Cross-client HTTP regression for approved feature state and reconnect recovery."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.remote.desktop_plan_hook_runner import evaluate_desktop_plan_hook
from synodx.orchestration.mobile.mobile_task_turn_store import iter_active_turns
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from tests.test_stage_approval_budget import _approved_plan_fixture

SESSION = "delivery-session"


def _bearer(token):
    return {"Authorization": "Bearer " + token}


class FeatureDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture, self.config_path = _approved_plan_fixture()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        self.ledger_path = fixture.ledger
        self.ledger_bytes = self.ledger_path.read_bytes()
        self.config_bytes = self.config_path.read_bytes()
        self.plan_sha = json.loads(self.ledger_bytes)["plans"]["plan-a"]["anchor"]["plan_sha256"]
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.other_root = base / "other-proj"
        self.other_root.mkdir()
        self.registry = base / "registry.json"
        register_onboarded_project("scope-demo", self.root, self.config_path, "active", 0, registry_path=self.registry)
        register_onboarded_project("other-proj", self.other_root, self.other_root / "missing.json", "observe", 0, registry_path=self.registry)
        self.artifacts = base / "artifacts"
        self.server, _token = make_dashboard_server(
            self.root, port=0, session_token=SESSION, device_ledger_path=base / "devices.json",
            enable_device_pairing=True, secure_transport=True, registry_path=self.registry,
            global_config_path=base / "global.json")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def _stop(self) -> None:
        self.server.coop_state["task_bridge"].stop(timeout_sec=3)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path, body=None, token=None, extra=None):
        headers, data = dict(extra or {}), None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        req = Request(self.base + path, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _pair(self, role: str, label: str) -> dict:
        status, raw = self.request("/api/v1/pair/challenge", {"role": role, "ttl_sec": 60}, SESSION)
        self.assertEqual(status, 200)
        challenge = json.loads(raw)
        status, raw = self.request("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": label,
        })
        self.assertEqual(status, 200)
        return json.loads(raw)

    def _command(self, actor, **overrides):
        body = {
            "project_id": "scope-demo",
            "task_id": "task-1",
            "command_id": "cmd-1",
            "expected_revision": 0,
            "action": "create",
            "payload": {"feature_id": "feat-1"},
            "expected_actor_id": actor["device_id"],
        }
        body.update(overrides)
        return body

    def _post(self, body, actor):
        return self.request("/api/v1/scheduler/feature-command", body, extra=_bearer(actor["device_token"]))

    def _get(self, actor, task_id="task-1", project="scope-demo", after=0):
        status, raw = self.request(
            f"/api/v1/scheduler/feature?project={project}&task_id={task_id}&after={after}",
            extra=_bearer(actor["device_token"]))
        return status, json.loads(raw)

    def test_two_clients_idempotency_stale_revision_and_reconnect_recovery(self) -> None:
        first, second = self._pair("owner", "owner-a"), self._pair("owner", "owner-b")
        status, raw = self._post(self._command(first), first)
        created = json.loads(raw)
        self.assertEqual((status, created["revision"], created["state"]), (200, 1, "active"))
        self.assertEqual(json.loads(self._post(self._command(first), first)[1]), created)
        conflict = json.loads(self._post(self._command(first, payload={"feature_id": "feat-2"}), first)[1])
        self.assertEqual((conflict["ok"], conflict["code"], conflict["revision"]),
                         (False, "feature_command_conflict", 1))
        bind = self._command(second, command_id="cmd-bind", expected_revision=1, action="bind_plan",
                             payload={"plan_id": "plan-a", "plan_sha256": self.plan_sha})
        status, raw = self._post(bind, second)
        bound = json.loads(raw)
        self.assertEqual((status, bound["revision"], bound["state"]), (200, 2, "plan_bound"))
        self.assertEqual(json.loads(self._post(bind, second)[1]), bound)
        stale = self._command(first, command_id="cmd-stale", expected_revision=1, action="pause", payload={})
        stale_result = json.loads(self._post(stale, first)[1])
        self.assertEqual((stale_result["ok"], stale_result["code"], stale_result["revision"]),
                         (False, "feature_revision_conflict", 2))
        for command_id, expected, action, actor, revision, state in (
            ("cmd-pause", 2, "pause", first, 3, "paused"),
            ("cmd-resume", 3, "resume", second, 4, "plan_bound"),
            ("cmd-accept", 4, "request_acceptance", first, 5, "acceptance_requested"),
        ):
            result = json.loads(self._post(self._command(
                actor, command_id=command_id, expected_revision=expected, action=action, payload={}), actor)[1])
            self.assertEqual((result["ok"], result["revision"], result["state"]), (True, revision, state))
        status, delta = self._get(second, after=2)
        self.assertEqual(status, 200)
        self.assertTrue(delta["ok"] and not delta["gap"])
        self.assertEqual([event["revision"] for event in delta["events"]], [3, 4, 5])
        self.assertEqual(delta["snapshot"]["state"], "acceptance_requested")
        self.assertTrue(delta["snapshot"]["acceptance_requested"])
        status, caught_up = self._get(second, after=5)
        self.assertEqual((status, caught_up["events"], caught_up["snapshot"]["revision"]), (200, [], 5))
        full = self._get(first, after=0)[1]
        self.assertEqual([event["revision"] for event in full["events"]], [1, 2, 3, 4, 5])
        self.assertEqual((full["events"][2:], full["snapshot"]), (delta["events"], delta["snapshot"]))
        projection_text = json.dumps(delta)
        self.assertNotIn("approved", projection_text)
        state_text = (resolve_project_runtime_dir(self.root) / "feature-lifecycle" / "task-1.json").read_text(encoding="utf-8")
        self.assertNotIn("approved", state_text)
        self.assertEqual(self.config_path.read_bytes(), self.config_bytes)
        self.assertEqual(self.ledger_path.read_bytes(), self.ledger_bytes)
        self.assertEqual(list(iter_active_turns(self.root)), [])
        self.assertIsNone(self.server.coop_state["scheduler_hub"].status().get("active_turn_id"))
        # evaluate_desktop_plan_hook is a test-only metadata adapter; it emits guidance, not real authorization.
        codex = evaluate_desktop_plan_hook("codex", {
            "hook_event_name": "UserPromptSubmit", "cwd": str(self.root),
            "permission_mode": "plan", "prompt": "let us design the settlement service",
        })
        antigravity = evaluate_desktop_plan_hook("antigravity", {
            "hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": "conv-test",
            "artifactDirectoryPath": str(self.artifacts), "workspacePaths": [str(self.root)],
            "lastUserInput": "/plan 讨论结算服务架构",
        })
        self.assertIn("coop_review_plan", codex["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(antigravity.get("injectSteps"))
        self.assertIn("coop_review_plan", json.dumps(antigravity, ensure_ascii=False))
        status, after_hook = self._get(second, after=5)
        self.assertEqual((status, after_hook["events"], after_hook["snapshot"]),
                         (200, [], caught_up["snapshot"]))
        self.assertEqual(self.ledger_path.read_bytes(), self.ledger_bytes)
        self.assertEqual(self.config_path.read_bytes(), self.config_bytes)
        self.assertEqual(list(iter_active_turns(self.root)), [])

    def test_cross_project_same_task_isolation_and_unauthorized_writes(self) -> None:
        owner, viewer = self._pair("owner", "owner-a"), self._pair("viewer", "viewer-a")
        status, raw = self._post(self._command(owner, command_id="cmd-own", payload={"feature_id": "feat-a"}), owner)
        self.assertEqual(status, 200)
        other = self._command(owner, project_id="other-proj", command_id="cmd-other",
                              payload={"feature_id": "feat-b"})
        status, raw = self._post(other, owner)
        self.assertEqual(status, 200)
        paused = json.loads(self._post(self._command(
            owner, command_id="cmd-pause", expected_revision=1, action="pause", payload={}), owner)[1])
        self.assertEqual((paused["revision"], paused["state"]), (2, "paused"))
        status, own = self._get(owner, after=0)
        status_other, foreign = self._get(owner, after=0, project="other-proj")
        self.assertEqual((status, own["snapshot"]["feature_id"], own["snapshot"]["revision"]), (200, "feat-a", 2))
        self.assertEqual((status_other, foreign["snapshot"]["feature_id"], foreign["snapshot"]["revision"],
                          foreign["snapshot"]["state"]), (200, "feat-b", 1, "active"))
        self.assertEqual([event["revision"] for event in foreign["events"]], [1])
        for actor, headers in ((viewer, _bearer(viewer["device_token"])), (None, {})):
            status, _raw = self.request("/api/v1/scheduler/feature-command",
                                        self._command(owner, task_id="denied-task"), extra=headers)
            self.assertEqual(status, 403)
            status, _raw = self.request(
                "/api/v1/scheduler/feature?project=scope-demo&task_id=denied-task&after=0", extra=headers)
            self.assertEqual(status, 403)
        status, missing = self._get(owner, task_id="denied-task")
        self.assertEqual((missing["ok"], missing["code"]), (False, "feature_not_found"))


if __name__ == "__main__":
    unittest.main()
