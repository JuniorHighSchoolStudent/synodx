"""Integration tests for feature stage approval gating and dashboard feature routes."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_store import iter_active_turns
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.orchestration.scheduler.feature_lifecycle import apply_feature_command, read_feature
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from synodx.runtime.paths import resolve_project_runtime_dir
from tests import test_plan_shortage as plan_fixture
from tests.test_dashboard_scheduler_routes import SESSION, SchedulerRouteTests, _bearer
from tests.test_stage_review_budget import base_policy, base_state


def _approved_plan_fixture():
    fixture = plan_fixture.PlanShortageTests()
    fixture.setUp()
    config_path = fixture.ledger.parent / "project-config.json"
    data = json.loads(config_path.read_bytes())
    data["require_plan_review"] = True
    data["routine_package_review_policy"] = dict(
        enabled=True, milestone_enabled=True, min_formal_seats=1,
        milestone_min_formal_seats=1, routine_code_review_mode="formal",
        plan_cross_review_mode="on_disagreement")
    config_path.write_text(json.dumps(data), encoding="utf-8")
    current = plan_fixture._fake_quorum(fixture.root)
    for key in ("effective", "config_view", "policy_digest"):
        fixture.quorum[key] = current[key]
    fixture.quorum["shortage_decision"] = replace(
        fixture.quorum["shortage_decision"], policy_digest=current["policy_digest"])
    if not fixture.review().get("approved"):
        raise AssertionError("plan fixture did not approve")
    return fixture, config_path


class FeatureStageDecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture, self.config_path = _approved_plan_fixture()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        record = json.loads(self.fixture.ledger.read_bytes())
        self.anchor = record["plans"]["plan-a"]["anchor"]
        self.hub = UnifiedSchedulerHub(
            self.root,
            project_entries=[{
                "project_id": "scope-demo",
                "target_root": str(self.root),
                "config_path": str(self.config_path),
            }],
        )
        self.addCleanup(self.hub.stop, 0.2)

    def _bind(self, task_id: str = "plan-a", plan_id: str = "plan-a",
              plan_sha256: str | None = None) -> int:
        sha = plan_sha256 or self.anchor["plan_sha256"]
        commands = (
            ("create-1", 0, "create", {}),
            ("bind-1", 1, "bind_plan", {"plan_id": plan_id, "plan_sha256": sha}),
        )
        for command_id, expected, action, payload in commands:
            result = apply_feature_command(
                self.root, task_id=task_id, command_id=command_id,
                expected_revision=expected, action=action, payload=payload)
            self.assertTrue(result["ok"], result)
        return 2

    def _state_policy(self, version: int, **state_overrides):
        state = base_state(version=version, scope="scope-demo", **state_overrides)
        policy = base_policy(version=version, scope="scope-demo")
        return state, policy

    def test_verified_plan_allows_backend_budget_without_mutation(self) -> None:
        revision = self._bind()
        state, policy = self._state_policy(revision, plan_approved=False)
        before = dict(state)
        decision = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy, action="submit")
        self.assertEqual(decision, {"decision": "allow", "reason": "submit_allowed"})
        self.assertEqual(state, before)
        self.assertFalse(state["plan_approved"])
        approve = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy, action="approve")
        self.assertEqual(approve, {"decision": "allow", "reason": "approve_allowed"})
        raw = (resolve_project_runtime_dir(self.root) / "feature-lifecycle" / "plan-a.json").read_text(encoding="utf-8")
        self.assertNotIn("approved", raw)

    def test_cross_project_missing_parent_and_path_drift_hold(self) -> None:
        revision = self._bind()
        state, policy = self._state_policy(revision)
        with tempfile.TemporaryDirectory() as other:
            decision = self.hub.feature_stage_decision(
                Path(other), task_id="plan-a", paths=["src/app.py"],
                state=state, policy=policy, action="submit")
        self.assertEqual(decision, {"decision": "hold", "reason": "project_not_managed"})
        drift = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/other.py"],
            state=state, policy=policy, action="submit")
        self.assertEqual(drift["decision"], "hold")
        self.assertEqual(drift["reason"], "write_set_outside_approved_plan")
        missing_revision = self._bind(
            task_id="plan-missing", plan_id="plan-missing", plan_sha256="b" * 64)
        missing_state, missing_policy = self._state_policy(missing_revision)
        missing = self.hub.feature_stage_decision(
            self.root, task_id="plan-missing", paths=["src/app.py"],
            state=missing_state, policy=missing_policy, action="submit")
        self.assertEqual(missing["decision"], "hold")
        self.assertEqual(missing["reason"], "parent_anchor_mismatch")

    def test_task_mismatch_paused_stale_versions_and_unauthorized_hold(self) -> None:
        revision = self._bind()
        state, policy = self._state_policy(revision, user_authorized=False)
        unauthorized = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy, action="submit")
        self.assertEqual(unauthorized, {"decision": "hold", "reason": "user_authorization_missing"})
        stale_state, stale_policy = self._state_policy(revision - 1)
        self.assertEqual(self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=stale_state, policy=stale_policy, action="submit")["reason"], "state_version_mismatch")
        policy_stale = base_policy(version=revision - 1, scope="scope-demo")
        self.assertEqual(self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy_stale, action="submit")["reason"], "policy_version_mismatch")
        paused = apply_feature_command(
            self.root, task_id="plan-a", command_id="pause-1",
            expected_revision=revision, action="pause", payload={})
        self.assertTrue(paused["ok"], paused)
        paused_state, paused_policy = self._state_policy(paused["revision"])
        self.assertEqual(self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=paused_state, policy=paused_policy, action="submit"),
            {"decision": "hold", "reason": "feature_paused"})
        mismatch_revision = self._bind(task_id="task-other", plan_id="plan-a")
        mismatch_state, mismatch_policy = self._state_policy(mismatch_revision)
        self.assertEqual(self.hub.feature_stage_decision(
            self.root, task_id="task-other", paths=["src/app.py"],
            state=mismatch_state, policy=mismatch_policy, action="submit")["reason"],
            "task_plan_mismatch")

    def test_matching_inputs_from_another_project_are_not_authority(self):
        state, policy = self._state_policy(self._bind())
        state["scope"] = policy["scope"] = "other-project"
        result = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy, action="submit")
        self.assertEqual(result, {"decision": "hold", "reason": "project_scope_mismatch"})

    def test_forged_budget_state_or_ticket_holds(self) -> None:
        revision = self._bind()
        state, policy = self._state_policy(revision, blockers=["blocked"])
        blocked = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=state, policy=policy, action="approve")
        self.assertEqual(blocked, {"decision": "hold", "reason": "blocker_present"})
        forged = dict(state, blockers=[], approval_ticket="forged")
        ticket = self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=forged, policy=policy, action="submit")
        self.assertEqual(ticket, {"decision": "hold", "reason": "unknown_state_field"})
        no_auto = base_policy(version=revision, scope="scope-demo", auto_approval_enabled=False)
        clean_state, _ = self._state_policy(revision)
        self.assertEqual(self.hub.feature_stage_decision(
            self.root, task_id="plan-a", paths=["src/app.py"],
            state=clean_state, policy=no_auto, action="approve")["reason"],
            "auto_approval_disabled")


class SchedulerFeatureRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = SchedulerRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture._start()

    def _command(self, **overrides):
        body = {
            "project_id": "sched-proj",
            "task_id": "task-1",
            "command_id": "cmd-1",
            "expected_revision": 0,
            "action": "create",
            "payload": {"feature_id": "feat-1"},
            "expected_actor_id": "local-loopback",
        }
        body.update(overrides)
        return body

    def test_feature_command_and_read_lifecycle_without_side_effects(self) -> None:
        config_before = self.fixture.config.read_bytes()
        forged = self._command(policy=base_policy(), budget={"cost_limit": 999})
        status, raw = self.fixture.request(
            "/api/v1/scheduler/feature-command", forged, SESSION)
        self.assertEqual((status, json.loads(raw)["error"]), (400, "feature_invalid_fields"))
        missing = json.loads(self.fixture.request(
            "/api/v1/scheduler/feature?project=sched-proj&task_id=task-1&after=0",
            token=SESSION)[1])
        self.assertEqual(missing["code"], "feature_not_found")
        status, raw = self.fixture.request(
            "/api/v1/scheduler/feature-command", self._command(), SESSION)
        self.assertEqual(status, 200)
        created = json.loads(raw)
        self.assertEqual((created["ok"], created["revision"], created["state"]),
                         (True, 1, "active"))
        replay = json.loads(self.fixture.request(
            "/api/v1/scheduler/feature-command", self._command(), SESSION)[1])
        self.assertEqual(replay, created)
        bind = self._command(
            command_id="cmd-2", expected_revision=1, action="bind_plan",
            payload={"plan_id": "plan-1", "plan_sha256": "a" * 64})
        bound = json.loads(self.fixture.request(
            "/api/v1/scheduler/feature-command", bind, SESSION)[1])
        self.assertEqual((bound["ok"], bound["revision"], bound["state"]),
                         (True, 2, "plan_bound"))
        stale = self._command(command_id="cmd-stale", action="pause", payload={})
        stale_result = json.loads(self.fixture.request(
            "/api/v1/scheduler/feature-command", stale, SESSION)[1])
        self.assertEqual((stale_result["ok"], stale_result["code"], stale_result["revision"]),
                         (False, "feature_revision_conflict", 2))
        raw_payload = self._command(
            command_id="cmd-raw", expected_revision=2, action="pause",
            payload={"reason": "secret raw text"})
        rejected = json.loads(self.fixture.request(
            "/api/v1/scheduler/feature-command", raw_payload, SESSION)[1])
        self.assertEqual((rejected["ok"], rejected["code"]),
                         (False, "feature_invalid_payload"))
        status, raw = self.fixture.request(
            "/api/v1/scheduler/feature?project=sched-proj&task_id=task-1&after=1",
            token=SESSION)
        self.assertEqual(status, 200)
        projection = json.loads(raw)
        self.assertTrue(projection["ok"] and not projection["gap"])
        self.assertEqual([event["revision"] for event in projection["events"]], [2])
        self.assertEqual(projection["snapshot"]["state"], "plan_bound")
        self.assertNotIn("approved", projection)
        state_file = resolve_project_runtime_dir(self.fixture.root) / "feature-lifecycle" / "task-1.json"
        text = state_file.read_text(encoding="utf-8")
        self.assertNotIn("secret raw text", text)
        self.assertNotIn("approved", text)
        self.assertEqual(self.fixture.config.read_bytes(), config_before)
        self.assertEqual(list(iter_active_turns(self.fixture.root)), [])

    def test_owner_identity_validation_and_missing_hub(self) -> None:
        operator = self.fixture._pair("operator")
        status, _raw = self.fixture.request(
            "/api/v1/scheduler/feature-command", self._command(),
            extra=_bearer(operator["device_token"]))
        self.assertEqual(status, 403)
        status, _raw = self.fixture.request(
            "/api/v1/scheduler/feature?task_id=task-1", token=None,
            extra=_bearer(operator["device_token"]))
        self.assertEqual(status, 403)
        status, raw = self.fixture.request(
            "/api/v1/scheduler/feature-command",
            self._command(expected_actor_id="someone-else"), SESSION)
        self.assertEqual((status, json.loads(raw)["error"]), (409, "actor_conflict"))
        for path, expected in (
            ("/api/v1/scheduler/feature?project=sched-proj", (400, "feature_invalid_task_id")),
            ("/api/v1/scheduler/feature?project=sched-proj&task_id=task-1&after=-1",
             (400, "feature_invalid_cursor")),
            ("/api/v1/scheduler/feature?project=sched-proj&task_id=task-1&after=abc",
             (400, "feature_invalid_cursor")),
        ):
            status, raw = self.fixture.request(path, token=SESSION)
            self.assertEqual((status, json.loads(raw)["error"]), expected)
        late_root = Path(self.fixture.outside.name) / "late-proj"
        late_root.mkdir()
        late_config = Path(self.fixture.outside.name) / "late.json"
        late_config.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "late-proj",
            "mode": "observe", "enforce_pool_gates": False, "default_pool_enabled": True,
        }), encoding="utf-8")
        register_onboarded_project(
            "late-proj", late_root, late_config, "observe", 0,
            registry_path=self.fixture.registry)
        status, raw = self.fixture.request(
            "/api/v1/scheduler/feature-command",
            self._command(project_id="late-proj"), SESSION)
        self.assertEqual((status, json.loads(raw)["error"]), (409, "project_hub_identity_mismatch"))
        hub = self.fixture.server.coop_state["scheduler_hub"]
        self.fixture.server.coop_state["scheduler_hub"] = None
        try:
            status, raw = self.fixture.request(
                "/api/v1/scheduler/feature-command", self._command(), SESSION)
            self.assertEqual((status, json.loads(raw)["error"]), (503, "scheduler_hub_unavailable"))
            status, raw = self.fixture.request(
                "/api/v1/scheduler/feature?project=sched-proj&task_id=task-1&after=0",
                token=SESSION)
            self.assertEqual((status, json.loads(raw)["error"]), (503, "scheduler_hub_unavailable"))
        finally:
            self.fixture.server.coop_state["scheduler_hub"] = hub


if __name__ == "__main__":
    unittest.main()
