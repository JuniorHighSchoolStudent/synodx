"""Targeted unit tests for unified API envelope and domain routers (WP-B3)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synodx.interfaces.api import api_analytics_unified_routes as analytics_routes
from synodx.interfaces.api import api_projects_routes as projects_routes
from synodx.interfaces.api import api_response_envelope as envelope
from synodx.interfaces.api import api_trace_unified_routes as trace_routes
from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.orchestration.projects.project_external_onboarder import ExternalOnboardingError


class FakeHandler:
    def __init__(self, root, *, body=None, path="/api/v1/projects", state=None, port=8765):
        self.server = SimpleNamespace(
            server_port=port,
            coop_state={
                "root": root,
                "registry_path": root / "registry.json",
                "version": 7,
                "config": {"pool_gates": {"pool-a": True, "pool-b": False}},
                **(state or {}),
            },
        )
        self.path = path
        self.body = body if body is not None else {}
        self.responses = []
        self.extra_headers = []
        self.body_reads = 0

    def _send(self, status, payload, *, extra=()):
        self.responses.append((status, payload))
        self.extra_headers.append(tuple(extra or ()))

    _json = _send

    def _body(self):
        self.body_reads += 1
        return self.body

    def _drain_unread_body(self):
        pass

    def _resolve_target(self, selector):
        state = self.server.coop_state
        return state["root"], {"project_id": state["root"].name}, {}, {}


def _project_entries(root, ids=("alpha", "beta")):
    return [
        {
            "project_id": pid,
            "display_name": pid.upper(),
            "mode": "observe",
            "target_root": str(root / pid),
            "config_path": str(root / pid / "coop.json"),
        }
        for pid in ids
    ]


class EnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.handler = FakeHandler(self.root)

    def test_ok_and_error_envelopes(self):
        ok = envelope.ok_envelope(
            {"items": [1]}, schema="synodx-projects-list/2", revision=42,
            project_scope={"mode": "all", "project_ids": ["alpha"]},
            empty_state={"code": "no_items"})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["schema"], "synodx-projects-list/2")
        self.assertEqual(ok["revision"], 42)
        self.assertEqual(ok["data"], {"items": [1]})
        self.assertEqual(ok["project_scope"]["project_ids"], ["alpha"])
        self.assertFalse(ok["viewer_redacted"])
        self.assertEqual(ok["empty_state"], {"code": "no_items"})
        self.assertTrue(ok["generated_at"].endswith("Z"))

        err = envelope.error_envelope(
            "project_access_denied", "denied", retryable=True, details={"scope": "project"})
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "project_access_denied")
        self.assertEqual(err["error"]["message"], "denied")
        self.assertTrue(err["error"]["retryable"])
        self.assertEqual(err["error"]["details"], {"scope": "project"})

    def test_deprecated_api_map_and_headers(self):
        self.assertEqual(
            envelope.DEPRECATED_API_MAP,
            {"/api/v1/control-center/analytics": "/api/v1/analytics"})
        self.assertEqual(
            envelope.deprecated_headers("/api/v1/control-center/analytics"),
            (("Deprecation", "true"), ("X-Synodx-Deprecated", "/api/v1/analytics")))
        self.assertEqual(envelope.deprecated_headers("/api/v1/analytics"), ())
        envelope.send_permission_denied(self.handler)
        self.assertEqual(self.handler.responses[0][0], 403)
        self.assertEqual(self.handler.responses[0][1]["error"]["code"], "project_access_denied")

    def test_resolve_read_actor_role_direct_unpaired(self):
        with patch.object(envelope, "is_direct_loopback_request", return_value=True), \
             patch.object(envelope, "is_tunnel_active", return_value=False), \
             patch.object(envelope, "resolve_actor") as resolve:
            role = envelope.resolve_read_actor_role(self.handler)
        self.assertEqual(role, "owner")
        resolve.assert_not_called()
        self.assertFalse(envelope.is_viewer_role(role))

    def test_resolve_read_actor_role_paired_viewer_and_owner(self):
        self.handler.server.coop_state["enable_device_pairing"] = True
        with patch.object(envelope, "resolve_actor", return_value={"role": "viewer"}), \
             patch.object(envelope, "is_viewer_role", wraps=envelope.is_viewer_role) as check:
            role = envelope.resolve_read_actor_role(self.handler)
            self.assertTrue(check(role))
        self.assertEqual(role, "viewer")
        with patch.object(envelope, "resolve_actor", return_value={"role": "owner"}):
            self.assertEqual(envelope.resolve_read_actor_role(self.handler), "owner")

    def test_resolve_read_actor_role_fail_closed(self):
        self.handler.server.coop_state["enable_device_pairing"] = True
        for exc in (AuthDenied("forbidden"), DevicePairingError("invalid_token"),
                    ValueError("bad"), KeyError("role"), AttributeError("missing")):
            with patch.object(envelope, "resolve_actor", side_effect=exc):
                self.assertEqual(envelope.resolve_read_actor_role(self.handler), "viewer")

    def test_server_allowed_project_ids_only_from_state(self):
        self.handler.path = "/api/v1/projects?allowed_project_ids=evil"
        self.assertIsNone(envelope.resolve_server_allowed_project_ids(self.handler))
        self.handler.server.coop_state["allowed_project_ids"] = [" alpha ", "beta"]
        self.assertEqual(
            envelope.resolve_server_allowed_project_ids(self.handler), ("alpha", "beta"))


class ProjectsRoutesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.handler = FakeHandler(self.root)

    def _viewer_mode(self):
        self.handler.server.coop_state["enable_device_pairing"] = True
        return (
            patch.object(envelope, "is_direct_loopback_request", return_value=False),
            patch.object(envelope, "resolve_actor", return_value={"role": "viewer"}),
        )

    def test_projects_get_unauthorized(self):
        with patch.object(projects_routes, "authorize_read", return_value=False):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/projects", {}, None))
        self.assertEqual(self.handler.responses, [])

    def test_projects_get_viewer_redaction(self):
        entries = _project_entries(self.root)
        direct, actor = self._viewer_mode()
        with direct, actor, \
             patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries) as listed:
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/projects", {}, "beta"))
        listed.assert_called_once()
        status, payload = self.handler.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema"], "synodx-projects-list/2")
        self.assertTrue(payload["viewer_redacted"])
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(payload["data"]["active_project_id"], "beta")
        for item in payload["data"]["projects"]:
            self.assertIsNone(item["target_root"])
            self.assertIsNone(item["config_path"])
        self.assertIn("is_primary", payload["data"]["projects"][0])

    def test_projects_get_owner_and_allowed_prefilter(self):
        entries = _project_entries(self.root)
        primary = self.root.name
        self.handler.server.coop_state["allowed_project_ids"] = (primary, "alpha")
        with patch.object(envelope, "is_direct_loopback_request", return_value=True), \
             patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries):
            projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/projects", {}, None)
        status, payload = self.handler.responses[0]
        self.assertEqual(status, 200)
        self.assertFalse(payload["viewer_redacted"])
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(payload["data"]["projects"][0]["project_id"], "alpha")
        self.assertEqual(payload["data"]["projects"][0]["target_root"], str(self.root / "alpha"))

    def test_workspace_overview_unauthorized_and_viewer(self):
        entries = _project_entries(self.root)
        direct, actor = self._viewer_mode()
        with patch.object(projects_routes, "authorize_read", return_value=False):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/workspace/overview", {}, None))
        self.assertEqual(self.handler.responses, [])
        with direct, actor, \
             patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/workspace/overview", {}, None))
        status, payload = self.handler.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema"], "synodx-workspace-overview/1")
        self.assertTrue(payload["viewer_redacted"])
        data = payload["data"]
        self.assertEqual(set(data) - {"empty_state"},
                         {"projects", "active_project", "pools_summary", "queue_summary", "revision"})
        self.assertNotIn("enabled", data["pools_summary"])
        self.assertEqual(data["revision"], 7)

    def test_workspace_overview_allowed_denies_selector(self):
        self.handler.server.coop_state["allowed_project_ids"] = ("alpha",)
        with patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(projects_routes, "list_registered_projects", return_value=_project_entries(self.root)):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                self.handler, "/api/v1/workspace/overview", {}, "beta"))
        self.assertEqual(self.handler.responses[0][0], 403)
        self.assertEqual(self.handler.responses[0][1]["error"]["code"], "project_access_denied")

    def test_batch_import_owner_required_zero_side_effect(self):
        self.handler.body = {"items": [{"target_root": str(self.root)}]}
        with patch.object(projects_routes, "resolve_actor", side_effect=AuthDenied("forbidden")):
            self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                self.handler, "/api/v1/projects/batch-import"))
        self.assertEqual(self.handler.responses[0][0], 403)
        self.assertEqual(self.handler.responses[0][1]["error"]["code"], "owner_required")
        self.assertEqual(self.handler.body_reads, 0)

    def test_batch_import_items_bounds(self):
        with patch.object(projects_routes, "resolve_actor", return_value={"role": "owner"}), \
             patch.object(projects_routes, "_global_import_policy", return_value=([], [])):
            for items in ([], [{}] * 21):
                handler = FakeHandler(self.root, body={"items": items})
                self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                    handler, "/api/v1/projects/batch-import"))
                self.assertEqual(handler.responses[0][0], 400)
            handler = FakeHandler(self.root, body={"items": [{}] * 20})
            self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                handler, "/api/v1/projects/batch-import"))
        self.assertEqual(handler.responses[0][0], 200)
        self.assertEqual(len(handler.responses[0][1]["failed"]), 20)
        self.assertEqual(handler.responses[0][1]["schema"], "synodx-projects-batch-import/1")

    def test_batch_import_whitelist_and_initial_active_rejected(self):
        self.handler.body = {"items": [
            {"target_root": str(self.root / "alpha")},
            {"target_root": str(self.root / "beta"), "mode": "active"},
        ]}
        with patch.object(projects_routes, "resolve_actor", return_value={"role": "owner"}), \
             patch.object(projects_routes, "_global_import_policy", return_value=([], [])), \
             patch.object(projects_routes, "inspect_allowed_project",
                          side_effect=ExternalOnboardingError("target_root_outside_allowed_roots")) as inspect, \
             patch.object(projects_routes, "onboard_external_project") as onboard:
            self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                self.handler, "/api/v1/projects/batch-import"))
        status, payload = self.handler.responses[0]
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "initial_onboard_must_be_observe")
        self.assertEqual(
            payload["error"]["details"]["violations"],
            [{"index": 1, "reason_code": "initial_onboard_must_be_observe"}])
        inspect.assert_not_called()
        onboard.assert_not_called()

    def test_batch_import_per_item_isolation_no_raw_exception(self):
        self.handler.body = {"items": [
            "not-an-object",
            {"target_root": str(self.root / "bad")},
            {"target_root": str(self.root / "ioerr")},
            {"target_root": str(self.root / "good")},
        ]}
        with patch.object(projects_routes, "resolve_actor", return_value={"role": "owner"}), \
             patch.object(projects_routes, "_global_import_policy", return_value=([], [])), \
             patch.object(projects_routes, "inspect_allowed_project", side_effect=[
                 ExternalOnboardingError("reparse_point_rejected"), None, None]), \
             patch.object(projects_routes, "onboard_external_project",
                          side_effect=[OSError(f"cannot access {self.root / 'secret'}"),
                                       {"project_id": "good"}]):
            self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                self.handler, "/api/v1/projects/batch-import"))
        status, payload = self.handler.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload["failed"][0], {"index": 0, "reason_code": "invalid_batch_import_item"})
        self.assertEqual(payload["failed"][1], {"index": 1, "reason_code": "reparse_point_rejected"})
        self.assertEqual(payload["failed"][2], {"index": 2, "reason_code": "local_import_failed"})
        for failed in payload["failed"]:
            self.assertEqual(set(failed), {"index", "reason_code"})
        self.assertNotIn(str(self.root / "secret"), json.dumps(payload))
        self.assertEqual(payload["imported"], ["good"])

    def test_batch_import_remote_active_rejected_403_zero_side_effect(self):
        self.handler.body = {"items": [
            {"repo_url": "https://example.com/repo.git",
             "dest_parent": str(self.root), "mode": "active"},
        ]}
        with patch.object(projects_routes, "resolve_actor", return_value={"role": "owner"}), \
             patch.object(projects_routes, "_global_import_policy", return_value=([], [])), \
             patch.object(projects_routes, "import_remote_project") as remote:
            self.assertTrue(projects_routes.handle_projects_and_workspace_post(
                self.handler, "/api/v1/projects/batch-import"))
        self.assertEqual(self.handler.responses[0][0], 403)
        self.assertEqual(
            self.handler.responses[0][1]["error"]["code"], "initial_onboard_must_be_observe")
        remote.assert_not_called()

    def test_workspace_overview_n03_loads_effective_pool_gates_and_honest_unknown(self):
        entries = _project_entries(self.root)
        handler = FakeHandler(self.root, state={"config": {}})
        with patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "is_direct_loopback_request", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries), \
             patch.object(projects_routes, "load_effective_config",
                          return_value={"effective": {"pool_gates": {"p1": True, "p2": False}}}):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                handler, "/api/v1/workspace/overview", {}, None))
        data = handler.responses[0][1]["data"]
        self.assertEqual(data["pools_summary"]["enabled_count"], 1)
        self.assertEqual(data["pools_summary"]["disabled_count"], 1)
        self.assertEqual(data["queue_summary"]["status"], "unknown")
        self.assertIsNone(data["queue_summary"]["active"])

        handler2 = FakeHandler(self.root, state={"config": {}})
        with patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "is_direct_loopback_request", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries), \
             patch.object(projects_routes, "load_effective_config", side_effect=OSError("boom")):
            self.assertTrue(projects_routes.handle_projects_and_workspace_get(
                handler2, "/api/v1/workspace/overview", {}, None))
        pools = handler2.responses[0][1]["data"]["pools_summary"]
        self.assertEqual(pools["status"], "unknown")
        self.assertIsNone(pools["enabled_count"])
        self.assertIsNone(pools["disabled_count"])


class R1CodeM06SelectorRegressionTests(unittest.TestCase):
    """Exact project_id must never be hijacked by an earlier project's alias."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    @staticmethod
    def _entries(root, pairs):
        return [
            {
                "project_id": pid, "display_name": pid.upper(), "mode": "observe",
                "target_root": str(root / rel),
                "config_path": str(root / rel / "coop.json"),
            }
            for pid, rel in pairs
        ]

    def _get(self, entries, selector, *, allowed=None):
        handler = FakeHandler(self.root)
        if allowed is not None:
            handler.server.coop_state["allowed_project_ids"] = allowed
        with patch.object(projects_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch.object(projects_routes, "list_registered_projects", return_value=entries):
            projects_routes.handle_projects_and_workspace_get(
                handler, "/api/v1/projects", {}, selector)
        return handler.responses[0]

    def test_exact_project_id_beats_earlier_alias_and_enforces_visibility(self):
        entries = self._entries(self.root, [
            ("alpha", "repos/beta"), ("beta", "other/beta")])
        for allowed in (("alpha", "beta"), ("beta",)):
            status, payload = self._get(entries, "beta", allowed=allowed)
            self.assertEqual(status, 200)
            self.assertEqual(payload["data"]["active_project_id"], "beta")
        status, payload = self._get(entries, "beta", allowed=("alpha",))
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "project_access_denied")

    def test_unique_alias_still_resolves(self):
        entries = self._entries(self.root, [
            ("alpha", "repos/beta"), ("beta", "other/beta")])
        status, payload = self._get(
            entries, str(self.root / "repos" / "beta"), allowed=("alpha", "beta"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["active_project_id"], "alpha")

    def test_ambiguous_alias_rejected(self):
        entries = self._entries(self.root, [
            ("p1", "shared/app"), ("p2", "other/app")])
        status, payload = self._get(entries, "app", allowed=("p1", "p2"))
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "ambiguous_project_selector")


class TraceUnifiedRoutesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def _handler(self, path):
        return FakeHandler(self.root, path=path)

    def test_non_unified_passthrough(self):
        handler = self._handler("/api/v1/trace/tasks?limit=10")
        self.assertFalse(trace_routes.handle_trace_unified_get(handler, "/api/v1/trace/tasks", {}, None))
        self.assertFalse(trace_routes.handle_trace_unified_get(handler, "/api/v1/sessions", {}, None))
        self.assertEqual(handler.responses, [])

    def test_strict_query_validation(self):
        bad_queries = (
            "/api/v1/trace/tasks?format=unified&unknown=1",
            "/api/v1/trace/tasks?format=unified&project=alpha&project=beta",
            "/api/v1/trace/timeline?format=unified&scope=project&scope=all",
            "/api/v1/trace/tasks?format=unified&project=alpha&project_id=beta",
            "/api/v1/trace/tasks?format=unified&limit=0",
        )
        for raw in bad_queries:
            handler = self._handler(raw)
            with patch.object(trace_routes, "authorize_read", return_value=True):
                self.assertTrue(trace_routes.handle_trace_unified_get(
                    handler, "/api/v1/trace/tasks" if "tasks" in raw else "/api/v1/trace/timeline",
                    {}, None), raw)
            expected = ("conflicting_project_selector"
                        if "project=alpha&project_id=beta" in raw else "invalid_trace_query")
            self.assertEqual(handler.responses[0][0], 400, raw)
            self.assertEqual(handler.responses[0][1]["error"]["code"], expected, raw)

    def test_authorize_and_server_allowed_guard(self):
        handler = self._handler("/api/v1/trace/tasks?format=unified")
        with patch.object(trace_routes, "authorize_read", return_value=False):
            self.assertTrue(trace_routes.handle_trace_unified_get(
                handler, "/api/v1/trace/tasks", {}, None))
        self.assertEqual(handler.responses, [])
        handler.server.coop_state["allowed_project_ids"] = ("other",)
        with patch.object(trace_routes, "authorize_read", return_value=True), \
             patch.object(trace_routes, "resolve_read_actor_role", return_value="owner"):
            self.assertTrue(trace_routes.handle_trace_unified_get(
                handler, "/api/v1/trace/tasks", {}, None))
        self.assertEqual(handler.responses[0][0], 403)
        self.assertEqual(handler.responses[0][1]["error"]["code"], "project_access_denied")

    def test_explicit_scheduling_map_identity_and_attempt_semantics(self):
        a1 = {"reason_code": "a1"}
        a2 = {"reason_code": "a2"}
        b1 = {"reason_code": "b1"}
        lone = {"reason_code": "lone"}
        records = [
            {"source_kind": "cli_dispatch", "dispatch_id": "d1", "attempt_index": 1, "scheduling_decision": a1},
            {"source_kind": "cli_dispatch", "dispatch_id": "d1", "attempt_index": 2, "scheduling_decision": a2},
            {"source_kind": "audit", "dispatch_id": "d1", "attempt_index": 1, "scheduling_decision": b1},
            {"source_kind": "cli_dispatch", "dispatch_id": "d2", "scheduling_decision": lone},
            {"source_kind": "cli_dispatch", "dispatch_id": "d3", "scheduling_decision": {"reason_code": "x"}},
            {"source_kind": "cli_dispatch", "dispatch_id": "d3", "scheduling_decision": {"reason_code": "y"}},
            {"source_kind": "cli_dispatch", "dispatch_id": "d4", "attempt_index": 1, "scheduling_decision": {"reason_code": "z"}},
            {"source_kind": "cli_dispatch", "dispatch_id": "d4", "scheduling_decision": {"reason_code": "w"}},
            {"source_kind": "cli_dispatch", "dispatch_id": "d5", "scheduling_decision": {}},
        ]
        result = trace_routes._build_explicit_scheduling_map(records)
        self.assertEqual(result[("cli_dispatch", "d1", 1)], a1)
        self.assertEqual(result[("cli_dispatch", "d1", 2)], a2)
        self.assertEqual(result[("audit", "d1", 1)], b1)
        self.assertEqual(result[("cli_dispatch", "d2", None)], lone)
        self.assertTrue(result[("cli_dispatch", "d3", None)]["ambiguous"])
        self.assertTrue(result[("cli_dispatch", "d4", None)]["ambiguous"])
        self.assertNotIn(("cli_dispatch", "d5", None), result)

    def test_explicit_scheduling_map_fail_closed_on_missing_attempt(self):
        decision = {"reason_code": "real_attempt_selected"}
        missing_decision = {"reason_code": "missing_attempt_selected"}
        records = [
            {"source_kind": "cli_dispatch", "dispatch_id": "d-real", "attempt_index": 1,
             "scheduling_decision": decision},
            {"source_kind": "cli_dispatch", "dispatch_id": "d-real",
             "scheduling_decision": missing_decision},
            {"source_kind": "cli_dispatch", "dispatch_id": "d-real", "attempt_index": 2},
            {"source_kind": "cli_dispatch", "dispatch_id": "d-lone",
             "scheduling_decision": decision},
            {"source_kind": "cli_dispatch", "dispatch_id": "d-no-decision", "attempt_index": 1},
        ]
        result = trace_routes._build_explicit_scheduling_map(records)
        self.assertEqual(result, {
            ("cli_dispatch", "d-real", None): {"ambiguous": True},
            ("cli_dispatch", "d-lone", None): decision,
        })
        self.assertNotIn(("cli_dispatch", "d-real", 1), result)
        self.assertNotIn(("cli_dispatch", "d-no-decision", 1), result)

    def test_timeline_wires_explicit_map_to_dto_readonly(self):
        handler = self._handler("/api/v1/trace/timeline?format=unified")
        decision = {"reason_code": "free_first_weighted_selected"}
        records = [{"source_kind": "cli_dispatch", "dispatch_id": "d1",
                    "attempt_index": 1, "scheduling_decision": decision}]
        projected = {"schema": "synodx-trace-unified/2", "spans": [], "flows": []}
        with patch.object(trace_routes, "authorize_read", return_value=True), \
             patch.object(trace_routes, "resolve_read_actor_role", return_value="owner"), \
             patch.object(trace_routes, "_load_telemetry_records", return_value=records) as load, \
             patch.object(trace_routes, "_project_trace_timeline", return_value=projected) as project, \
             patch("synodx.telemetry.trace.trace_lane_registry.build_trace_timeline", return_value={"spans": []}):
            self.assertTrue(trace_routes.handle_trace_unified_get(
                handler, "/api/v1/trace/timeline", {}, None))
        self.assertEqual(handler.responses[0], (200, projected))
        load.assert_called_once()
        self.assertEqual(load.call_args.args, (self.root, self.root.name, []))
        self.assertEqual(project.call_args.kwargs["explicit_map"],
                         {("cli_dispatch", "d1", 1): decision})

    def test_load_telemetry_read_params(self):
        with patch("synodx.storage.analytics.dispatch_analytics.load_dispatch_telemetry",
                   return_value=([{"scheduling_decision": {"reason_code": "r"}}], 0)) as load:
            recs = trace_routes._load_telemetry_records(self.root, "alpha", ["alias"])
        self.assertEqual(len(recs), 1)
        self.assertEqual(load.call_args.kwargs, {
            "project_id": "alpha", "project_id_aliases": ["alias"],
            "include_watched_exec": True})

    def test_project_aliases_includes_canonical_telemetry_id(self):
        with patch("synodx.storage.analytics.dispatch_analytics.resolve_telemetry_project_id",
                   return_value="canonical-proj"), \
             patch.object(trace_routes, "list_registered_projects", return_value=[]):
            aliases = trace_routes._project_aliases(self.root, {}, self.root.name)
        self.assertIn("canonical-proj", aliases)


class AnalyticsUnifiedRoutesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_analytics_non_unified_passthrough(self):
        handler = FakeHandler(self.root, path="/api/v1/analytics?days=7")
        self.assertFalse(analytics_routes.handle_analytics_unified_get(
            handler, "/api/v1/analytics", {}, None))
        self.assertEqual(handler.responses, [])

    def test_deprecated_control_center_legacy_compat_headers(self):
        handler = FakeHandler(
            self.root, path="/api/v1/control-center/analytics?days=7")
        def legacy(_handler, _query, _selector):
            _handler._json(200, {"ok": True, "legacy": True})
        with patch.object(analytics_routes, "authorize_read", return_value=True), \
             patch.object(analytics_routes, "resolve_read_actor_role", return_value="owner"), \
             patch("synodx.interfaces.dashboard.dashboard_control_center_routes.get_control_center_analytics", side_effect=legacy):
            self.assertTrue(analytics_routes.handle_analytics_unified_get(
                handler, "/api/v1/control-center/analytics", {}, None))
        self.assertEqual(handler.responses[0], (200, {"ok": True, "legacy": True}))
        self.assertEqual(handler.extra_headers[0],
                         (("Deprecation", "true"), ("X-Synodx-Deprecated", "/api/v1/analytics")))
        self.assertEqual(handler._json, handler._send)

    def test_unified_analytics_on_both_paths_with_deprecation_and_viewer(self):
        payload = {"schema": "synodx-analytics-unified/2", "project_ids": ["alpha"], "summary": {}}
        self.root.mkdir(exist_ok=True)
        for path in ("/api/v1/analytics", "/api/v1/control-center/analytics"):
            handler = FakeHandler(self.root, path=f"{path}?format=unified")
            with patch.object(analytics_routes, "authorize_read", return_value=True), \
                 patch.object(analytics_routes, "resolve_read_actor_role", return_value="viewer"), \
                 patch.object(analytics_routes, "_build_unified_analytics", return_value=payload) as build:
                self.assertTrue(analytics_routes.handle_analytics_unified_get(
                    handler, path, {}, None))
            status, envelope_out = handler.responses[0]
            self.assertEqual(status, 200)
            self.assertTrue(envelope_out["viewer_redacted"])
            self.assertEqual(envelope_out["schema"], "synodx-analytics-unified/2")
            self.assertEqual(envelope_out["data"], payload)
            self.assertTrue(build.call_args.kwargs["viewer"])
            expected_headers = analytics_routes.deprecated_headers(path)
            self.assertEqual(handler.extra_headers[0], expected_headers)

    def test_same_auth_gate_on_both_paths(self):
        for path in ("/api/v1/analytics", "/api/v1/control-center/analytics"):
            handler = FakeHandler(self.root, path=f"{path}?format=unified")
            with patch.object(analytics_routes, "authorize_read", return_value=False):
                self.assertTrue(analytics_routes.handle_analytics_unified_get(handler, path, {}, None))
            self.assertEqual(handler.responses, [])
            handler.server.coop_state["allowed_project_ids"] = ("alpha",)
            denied = FakeHandler(self.root, path=f"{path}?format=unified&project_id=beta")
            denied.server.coop_state["allowed_project_ids"] = ("alpha",)
            with patch.object(analytics_routes, "authorize_read", return_value=True), \
                 patch.object(analytics_routes, "resolve_read_actor_role", return_value="viewer"):
                self.assertTrue(analytics_routes.handle_analytics_unified_get(
                    denied, path, {}, None))
            self.assertEqual(denied.responses[0][0], 403)
            self.assertEqual(denied.responses[0][1]["error"]["code"], "project_access_denied")

    def test_b02_deprecated_alias_selector_conflicts_and_error_headers(self):
        entries = _project_entries(self.root)
        expected_dep = (("Deprecation", "true"), ("X-Synodx-Deprecated", "/api/v1/analytics"))
        seen_selectors = []

        def legacy(_handler, _query, sel):
            seen_selectors.append(sel)
            _handler._json(200, {"ok": True, "selector": sel})

        h_pid = FakeHandler(self.root, path="/api/v1/control-center/analytics?project_id=beta")
        with patch.object(analytics_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries), \
             patch("synodx.interfaces.dashboard.dashboard_control_center_routes.get_control_center_analytics", side_effect=legacy):
            self.assertTrue(analytics_routes.handle_analytics_unified_get(
                h_pid, "/api/v1/control-center/analytics", {}, None))
        self.assertEqual(seen_selectors, ["beta"])
        self.assertEqual(h_pid.responses[0][0], 200)
        self.assertEqual(h_pid.extra_headers[0], expected_dep)

        h_conflict = FakeHandler(
            self.root, path="/api/v1/control-center/analytics?project=alpha&project_id=beta")
        with patch.object(analytics_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries):
            self.assertTrue(analytics_routes.handle_analytics_unified_get(
                h_conflict, "/api/v1/control-center/analytics", {}, None))
        self.assertEqual(h_conflict.responses[0][0], 400)
        self.assertEqual(h_conflict.responses[0][1]["error"]["code"], "conflicting_project_selector")
        self.assertEqual(h_conflict.extra_headers[0], expected_dep)

        h_denied = FakeHandler(
            self.root, path="/api/v1/control-center/analytics",
            state={"allowed_project_ids": ("beta",)})
        with patch.object(analytics_routes, "authorize_read", return_value=True), \
             patch.object(envelope, "_registered_project_entries", return_value=entries):
            self.assertTrue(analytics_routes.handle_analytics_unified_get(
                h_denied, "/api/v1/control-center/analytics", {}, None))
        self.assertEqual(h_denied.responses[0][0], 403)
        self.assertEqual(h_denied.responses[0][1]["error"]["code"], "project_access_denied")
        self.assertEqual(h_denied.extra_headers[0], expected_dep)


if __name__ == "__main__":
    unittest.main()
