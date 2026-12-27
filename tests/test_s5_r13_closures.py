"""S5 r13 closures: M17 hub (root, project_id) identity double-match on routing/dispatch and minor 3."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.dashboard import dashboard_scheduler_routes as routes
from synodx.interfaces.dashboard.dashboard_server import _DashboardHandler, make_dashboard_server
from synodx.orchestration.mobile.mobile_task_turn_store import iter_active_turns
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.telemetry.watchdog.scheduler_executor_inspector import hub_matches_project_identity
from synodx.policy.routing.scheduler_routing_policy import SchedulerRoutingError
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub


class _FakeHandler:
    def __init__(self, server, body, token):
        self.server, self.body = server, body
        self.path = "/api/v1/scheduler/dispatch"
        self.client_address = ("127.0.0.1", 9999)
        self.headers = {"Host": "127.0.0.1:8765", "X-Synodx-Session-Token": token}

    def _body(self):
        return self.body

    _resolve_target = _DashboardHandler._resolve_target


def _git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def _make_project(root: Path, registry: Path, project_id: str) -> None:
    root.mkdir()
    _git(root, "init", "-q")
    config = root / "coordination" / "project-config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"schema": "project-coop-config/1", "mode": "active",
                                  "enforce_pool_gates": False, "default_pool_enabled": True}), encoding="utf-8")
    executors = root / ".git" / "synodx" / "turn-executors.json"
    executors.parent.mkdir(parents=True)
    executors.write_text(json.dumps([{"pool": "pool-a", "modes": ["ask", "work"],
        "argv_template": ["python", "-c", "pass"], "skip_which_check": True,
        "declared_readonly": True}]), encoding="utf-8")
    (root / "README.md").write_text("# project\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    register_onboarded_project(project_id, root, config, "active", 0, registry_path=registry)


def _rebind(registry: Path, root: Path) -> None:
    config = root / "coordination" / "project-config.json"
    register_onboarded_project("beta", root, config, "active", 0, registry_path=registry)


@contextmanager
def _wake_spies(hub):
    alpha_bridge, beta_bridge = hub._projects["alpha"].bridge, hub._projects["beta"].bridge
    with patch.object(alpha_bridge, "wake", wraps=alpha_bridge.wake) as alpha_wake:
        with patch.object(beta_bridge, "wake", wraps=beta_bridge.wake) as beta_wake:
            yield alpha_wake, beta_wake


def _assert_blocked(case, server, token, hub, registry, dir_a, dir_b, body):
    _rebind(registry, dir_a)
    with case.assertRaises(SchedulerRoutingError) as caught:
        routes._routing_payload(_FakeHandler(server, {}, token), "beta")
    case.assertEqual((caught.exception.code, caught.exception.status_code),
                     ("project_hub_identity_mismatch", 409))
    with _wake_spies(hub) as (alpha_wake, beta_wake):
        with case.assertRaises(SchedulerRoutingError) as caught:
            routes._dispatch_turn(_FakeHandler(server, body, token))
    case.assertEqual((caught.exception.code, caught.exception.status_code),
                     ("project_not_registered_in_hub", 409))
    case.assertEqual((alpha_wake.call_count, beta_wake.call_count), (0, 0))
    case.assertEqual(list(iter_active_turns(dir_a)), [])
    case.assertEqual(list(iter_active_turns(dir_b)), [])


def _assert_restored(case, server, token, hub, registry, dir_a, dir_b, body):
    _rebind(registry, dir_b)
    payload = routes._routing_payload(_FakeHandler(server, {}, token), "beta")
    case.assertEqual(payload["project_id"], "beta")
    case.assertIn("beta", [row["project_id"] for row in payload["projects"]])
    with _wake_spies(hub) as (alpha_wake, beta_wake):
        result = routes._dispatch_turn(_FakeHandler(server, body, token))
    case.assertEqual((alpha_wake.call_count, beta_wake.call_count), (0, 1))
    case.assertEqual((result["ok"], result["deduplicated"]), (True, False))
    turn_id = result["turn"]["turn_id"]
    case.assertEqual(list(iter_active_turns(dir_a)), [])
    case.assertEqual([row["turn_id"] for row in iter_active_turns(dir_b)], [turn_id])
    return turn_id


def _assert_replay(case, server, token, dir_a, dir_b, body, turn_id):
    mismatch = UnifiedSchedulerHub(dir_a, project_entries=[
        {"project_id": "alpha", "target_root": str(dir_a)},
        {"project_id": "beta", "target_root": str(dir_a)}])
    server.coop_state["scheduler_hub"] = mismatch
    result = routes._dispatch_turn(_FakeHandler(server, body, token))
    case.assertEqual((result["ok"], result["deduplicated"], result["turn"]["turn_id"]),
                     (True, True, turn_id))
    case.assertEqual([row["turn_id"] for row in iter_active_turns(dir_b)], [turn_id])


class S5R13ClosureTests(unittest.TestCase):
    def test_m17_rebound_registry_same_head_blocks_routing_and_dispatch_while_preserving_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, registry = Path(tmp), Path(tmp) / "registry.json"
            dir_a, dir_b = base / "dir_a", base / "dir_b"
            _make_project(dir_a, registry, "alpha")
            _make_project(dir_b, registry, "beta")
            live = routes.live_revision(dir_a)
            self.assertEqual(live, routes.live_revision(dir_b))
            server, token = make_dashboard_server(dir_a, port=0, session_token="tok", registry_path=registry)
            self.addCleanup(server.server_close)
            hub = UnifiedSchedulerHub(dir_a, project_entries=[
                {"project_id": "alpha", "target_root": str(dir_a)},
                {"project_id": "beta", "target_root": str(dir_b)}])
            server.coop_state["scheduler_hub"] = hub
            body = {"project_id": "beta", "prompt": "beta task", "route": "direct_turn", "mode": "ask",
                    "idempotency_key": "m17-beta", "expected_revision": live}
            _assert_blocked(self, server, token, hub, registry, dir_a, dir_b, body)
            turn_id = _assert_restored(self, server, token, hub, registry, dir_a, dir_b, body)
            _assert_replay(self, server, token, dir_a, dir_b, body, turn_id)

    def test_hub_matches_project_identity_rejects_none_or_malformed_status(self):
        class _Hub:
            def __init__(self, status):
                self._status = status

            def status(self, project_root=None):
                return self._status

        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp), str(Path(tmp) / "beta")
            for malformed in (None, [], "bad", {}, {"projects": "bad"},
                              {"projects": [None, {"project_id": "beta"}]},
                              {"projects": [{"project_id": "beta", "project_root": ""}]}):
                self.assertFalse(hub_matches_project_identity(_Hub(malformed), root, project), malformed)


if __name__ == "__main__":
    unittest.main()
