"""WP-S5-DASHBOARD-ADVISORY-UI: advisory config, plan review and trace UI tests."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.telemetry.trace import trace_lane_registry as trace_registry
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_sse_envelope_for_viewer, redact_summary_for_viewer
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.plan_review.plan_cross_review_engine import freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_advisory_review, submit_r1_review
from synodx.telemetry.trace.trace_lane_registry import build_trace_timeline
from synodx.policy.trace.trace_timeline_contract import TRACE_TIMELINE_SCHEMA, export_chrome_trace_from_task_graph, export_chrome_trace_json, normalize_trace_span, paginate_trace_task_graph, redact_trace_timeline_for_viewer

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc


def _empty_topology(project_id: str = "proj-a") -> dict:
    return {
        "schema": "project-swimlane-topology/1",
        "project_id": project_id,
        "topology_source": "test_topology",
        "nodes": [],
        "edges": [],
    }


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _http_request(base: str, path: str, body=None, token=None):
    headers, data = {}, None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token is not None:
        headers["X-Synodx-Session-Token"] = token
    request = Request(base + path, data=data, headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


def _plan_ledger(root: Path, *, plan_id: str, sha: str, state: str,
                 now_ts: int, advisory_submissions=None,
                 secret_claim: str | None = None,
                 cross_review_mode: str = "on_disagreement"):
    req_dir = root / "coordination" / "requests" / ("req-" + plan_id)
    req_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = req_dir / "plan-review-ledger.json"
    freeze_plan_candidate(
        ledger_path, plan_id=plan_id, plan_sha256=sha,
        base_commit="b" * 40, goal_digest="d" * 64,
        acceptance_criteria=["all gates pass"],
        required_seats=["REVIEW-1", "REVIEW-2"],
        tainted_families=[], non_goals=["none"],
        cross_review_mode=cross_review_mode, now_ts=now_ts - 200,
    )
    start_blind_round1(ledger_path, plan_id=plan_id, now_ts=now_ts - 199)
    if state == "sealed":
        for index, seat in enumerate(("REVIEW-1", "REVIEW-2")):
            submission = {
                "seat": seat, "origin_family": "family-" + seat.lower(),
                "actor_id": "actor-" + seat.lower(), "capability_tier": "tier_s1",
                "plan_sha256": sha, "verdict": "PASS", "findings": [],
            }
            submit_r1_review(
                ledger_path, plan_id=plan_id, submission=submission,
                now_ts=now_ts - 150 + index)
        seal_r1_and_start_r2(ledger_path, plan_id=plan_id, now_ts=now_ts - 100)
    else:
        submission = {
            "seat": "REVIEW-1", "origin_family": "family-r1",
            "actor_id": "actor-review-1", "capability_tier": "tier_s1",
            "plan_sha256": sha, "verdict": "CHANGES_REQUESTED",
            "findings": [{
                "finding_id": "F-BLIND", "severity": "Blocker",
                "category": "contract", "claim": secret_claim or "blind claim",
                "evidence": "line 1", "suggested_fix": "fix",
            }],
        }
        submit_r1_review(ledger_path, plan_id=plan_id,
                         submission=submission, now_ts=now_ts - 150)
    if advisory_submissions is not None:
        for index, raw_item in enumerate(advisory_submissions):
            item = dict(raw_item)
            item.setdefault("capability_tier", "tier_s1")
            item.setdefault("plan_sha256", sha)
            item.setdefault("voting_weight", 0)
            item.setdefault("advisory_only", True)
            submit_advisory_review(
                ledger_path, plan_id=plan_id, submission=item,
                now_ts=now_ts - 140 + index)
    return ledger_path


class AdvisoryConfigHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "project-a"
        (self.root / "coordination").mkdir(parents=True)
        self.global_path = Path(self._tmp.name) / "global.json"
        self.project_path = self.root / "coordination" / "project-config.json"
        self.registry = Path(self._tmp.name) / "registry.json"
        _write_json(self.global_path, {"schema": "user-global-config/1"})
        _write_json(self.project_path, {
            "schema": "project-coop-config/1", "project_id": "project-a",
        })
        self.server, self.token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_path, session_token="adv-test",
            registry_path=self.registry,
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _preview(self, patch, scope="project"):
        return _http_request(self.base, "/api/v1/config/preview", {
            "patch": patch, "target_scope": scope,
        }, self.token)

    def _apply(self, patch, sha, scope="project"):
        return _http_request(self.base, "/api/v1/config/apply", {
            "patch": patch, "target_scope": scope, "expected_sha256": sha,
        }, self.token)

    def test_project_level_cas_roundtrip_and_invalid_values(self):
        patch = {
            "advisory_seats_enabled": True,
            "advisory_seat_count": 2,
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "plan_cross_review_mode": "always",
        }
        status, preview = self._preview(patch)
        self.assertEqual(status, 200, preview)
        for key, value in patch.items():
            self.assertEqual(preview["next_effective"][key], value)
        status, applied = self._apply(patch, preview["base_sha256"])
        self.assertEqual(status, 200, applied)
        self.assertTrue(applied["applied"])
        status, summary = _http_request(
            self.base, "/api/v1/control-center/summary", token=self.token)
        self.assertEqual(status, 200, summary)
        effective = summary["effective_config"]
        for key, value in patch.items():
            self.assertEqual(effective[key], value)
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        for key, value in patch.items():
            self.assertEqual(saved[key], value)
        for bad in (5, -1, 1.5, True):
            status, rejected = self._preview({"advisory_seat_count": bad})
            self.assertEqual(status, 400, (bad, rejected))
            self.assertEqual(rejected.get("error"), "advisory_seat_count_invalid")

    def test_global_scope_rejection_and_cas_conflict(self):
        for field, value in (
            ("advisory_seats_enabled", True),
            ("advisory_seat_count", 1),
            ("audit_quorum_shortage_strategy", "strict_hold"),
            ("plan_cross_review_mode", "always"),
        ):
            status, rejected = self._preview({field: value}, scope="global")
            self.assertEqual(status, 400, (field, rejected))
            self.assertEqual(
                rejected.get("error"), "project_only_field_in_global_config")
        patch = {"plan_cross_review_mode": "always"}
        status, preview = self._preview(patch)
        self.assertEqual(status, 200, preview)
        status, stale = self._apply(patch, "0" * 64)
        self.assertEqual(status, 409, stale)
        self.assertEqual(stale.get("error"), "config_cas_conflict")
        status, applied = self._apply(patch, preview["base_sha256"])
        self.assertEqual(status, 200, applied)
        self.assertTrue(applied["applied"])


class AdvisoryViewerRedactionTests(unittest.TestCase):
    def _rich_summary(self, project_id: str = "project-a") -> dict:
        return {
            "schema": "dashboard-snapshot/1",
            "project_id": project_id,
            "effective_config": {
                "project_id": project_id, "mode": "active",
                "quorum_min_reviewers": 3, "quorum_min_supervisors": 2,
                "advisory_seats_enabled": True, "advisory_seat_count": 4,
                "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                "plan_cross_review_mode": "always",
                "pool": "pool-secret", "model": "model-secret",
                "origin_family": "family-secret", "actor_id": "actor-secret",
                "raw_detail": {"secret": True},
                "host_attestation_ref": "attest-secret",
                "host_attestation_proof_path": "C:/secret/proof.json",
                "host_attestation_proof_sha256": "f" * 64,
            },
            "pool": "pool-top-secret", "model": "model-top-secret",
            "origin_family": "family-top-secret", "actor_id": "actor-top-secret",
            "raw_detail": {"secret": True},
            "host_attestation_ref": "attest-top-secret",
            "host_attestation_proof_path": "C:/secret/top.json",
            "host_attestation_proof_sha256": "e" * 64,
        }

    def _trace_payload(self, project_id: str = "project-a") -> dict:
        advisory = {
            "span_id": "dispatch:adv:1", "track_id": "cli_dispatch:advisory",
            "source_kind": "cli_dispatch", "source_record_id": "adv-1",
            "label": "ADVISORY-1 secret-model", "status": "ok", "ts_ms": 10,
            "duration_ms": 5, "advisory_only": True, "voting_weight": 0,
            "role_label": "顾问席（0 票权）", "audit_verdict": "CONCERNS",
            "pool": "pool-secret", "model": "model-secret",
            "raw_detail": {
                "role": "ADVISORY-1", "origin_family": "family-secret",
                "actor_id": "actor-secret", "host_attestation_ref": "attest",
            },
        }
        regular = {
            "span_id": "dispatch:exec:1", "track_id": "cli_dispatch:exec",
            "source_kind": "cli_dispatch", "source_record_id": "exec-1",
            "label": "EXEC-E2 secret-model", "status": "ok", "ts_ms": 20,
            "duration_ms": 5, "role_label": "开发实现",
            "pool": "pool-regular", "model": "model-regular",
            "raw_detail": {"role": "EXEC-E2", "actor_id": "actor-regular"},
        }
        return {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": project_id,
            "projection_revision": "rev-" + project_id,
            "tracks": [
                {"track_id": "cli_dispatch:advisory", "label": "CLI Advisory",
                 "plugin_id": "builtin.dispatch_telemetry", "kind": "source",
                 "display_label": "顾问席（0 票权）"},
                {"track_id": "cli_dispatch:exec", "label": "CLI Execution",
                 "plugin_id": "builtin.dispatch_telemetry", "kind": "source",
                 "display_label": "开发实现"},
            ],
            "spans": [advisory, regular], "flows": [], "markers": [],
            "pagination": {"limit": 50, "offset": 0, "total": 2,
                           "next_cursor": None, "drifted": False,
                           "drift_reason": None},
            "diagnostics": {},
        }

    def test_summary_strict_guards_idempotence_and_project_switch(self):
        redacted = redact_summary_for_viewer(self._rich_summary("project-a"))
        cfg = redacted["effective_config"]
        self.assertIs(cfg["advisory_seats_enabled"], True)
        self.assertEqual(cfg["advisory_seat_count"], 4)
        self.assertEqual(cfg["audit_quorum_shortage_strategy"],
                         "advisory_plus_2r1s_degraded")
        self.assertEqual(cfg["plan_cross_review_mode"], "always")
        dumped = json.dumps(redacted)
        for secret in ("pool-secret", "model-secret", "family-secret",
                       "actor-secret", "attest-secret", "C:/secret"):
            self.assertNotIn(secret, dumped)
        self.assertEqual(redact_summary_for_viewer(redacted), redacted)
        other = redact_summary_for_viewer(self._rich_summary("project-b"))
        self.assertEqual(other["project_id"], "project-b")
        self.assertNotIn("project-a", json.dumps(other))
        invalid = redact_summary_for_viewer({
            "effective_config": {
                "advisory_seats_enabled": "yes",
                "advisory_seat_count": False,
                "audit_quorum_shortage_strategy": "auto",
                "plan_cross_review_mode": "off",
            },
        })["effective_config"]
        for key in ("advisory_seats_enabled", "advisory_seat_count",
                    "audit_quorum_shortage_strategy", "plan_cross_review_mode"):
            self.assertIsNone(invalid[key])

    def test_trace_redaction_advisory_preservation_and_export_idempotence(self):
        payload = self._trace_payload()
        redacted = redact_trace_timeline_for_viewer(payload)
        dumped = json.dumps(redacted)
        for secret in ("pool-secret", "model-secret", "family-secret",
                       "actor-secret", "pool-regular", "model-regular",
                       "actor-regular", "attest"):
            self.assertNotIn(secret, dumped)
        by_id = {span["span_id"]: span for span in redacted["spans"]}
        self.assertIs(by_id["dispatch:adv:1"]["advisory_only"], True)
        self.assertEqual(by_id["dispatch:adv:1"]["voting_weight"], 0)
        self.assertEqual(by_id["dispatch:adv:1"]["label"], "ADVISORY")
        self.assertNotIn("advisory_only", by_id["dispatch:exec:1"])
        self.assertNotIn("voting_weight", by_id["dispatch:exec:1"])
        self.assertEqual(by_id["dispatch:exec:1"]["label"], "EXEC")
        tracks = {t["track_id"]: t for t in redacted["tracks"]}
        self.assertEqual(tracks["cli_dispatch:advisory"]["display_label"],
                         "顾问席（0 票权）")
        self.assertEqual(redact_trace_timeline_for_viewer(redacted), redacted)
        viewer_export = export_chrome_trace_json(payload, actor_role="viewer")
        self.assertEqual(
            viewer_export,
            export_chrome_trace_json(redacted, actor_role="viewer"))
        self.assertNotIn("pool-secret", json.dumps(viewer_export))
        envelope = {"payload": {
            "safe": "ok", "host_attestation_ref": "attest-secret",
            "raw_detail": {"secret": True}, "actor_id": "actor-secret",
        }}
        safe = redact_sse_envelope_for_viewer(envelope)["payload"]
        self.assertEqual(safe.get("safe"), "ok")
        for key in ("host_attestation_ref", "raw_detail", "actor_id"):
            self.assertNotIn(key, safe)


class AdvisoryTraceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "proj-a"
        (self.root / ".git").mkdir(parents=True)
        (self.root / "coordination" / "requests").mkdir(parents=True)
        runtime = resolve_project_runtime_dir(self.root)
        runtime.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        self.now = now
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-exec", role="EXEC-E2",
            ok=True, dispatch_id="exec-1", now_ts=now - 20,
            project_id="proj-a", duration_ms=10,
        )
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-adv", role="ADVISORY-1",
            ok=True, dispatch_id="adv-1", now_ts=now - 10,
            project_id="proj-a", duration_ms=5, audit_verdict="CONCERNS",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _timeline(self, role: str = "operator") -> dict:
        return build_trace_timeline(
            self.root, project_id="proj-a", actor_role=role,
            topology=_empty_topology("proj-a"),
        )

    def test_regular_timeline_advisory_track_and_viewer_redaction(self):
        owner = self._timeline()
        tracks = {t["track_id"]: t for t in owner["tracks"]}
        self.assertEqual(tracks["cli_dispatch:advisory"]["label"], "CLI Advisory")
        self.assertEqual(tracks["cli_dispatch:advisory"]["display_label"],
                         "顾问席（0 票权）")
        spans = {s["source_record_id"]: s for s in owner["spans"]}
        advisory = spans["adv-1"]
        self.assertIs(advisory["advisory_only"], True)
        self.assertEqual(advisory["voting_weight"], 0)
        self.assertEqual(advisory["track_id"], "cli_dispatch:advisory")
        self.assertEqual(advisory["role_label"], "顾问席（0 票权）")
        self.assertEqual(advisory["audit_verdict"], "CONCERNS")
        self.assertNotIn("advisory_only", spans["exec-1"])
        self.assertNotIn("voting_weight", spans["exec-1"])
        viewer = self._timeline("viewer")
        viewer_spans = {s["source_record_id"]: s for s in viewer["spans"]}
        v_adv = viewer_spans["adv-1"]
        self.assertIs(v_adv["advisory_only"], True)
        self.assertEqual(v_adv["voting_weight"], 0)
        self.assertEqual(v_adv["label"], "ADVISORY")
        self.assertNotIn("advisory_only", viewer_spans["exec-1"])
        self.assertNotIn("voting_weight", viewer_spans["exec-1"])
        dumped = json.dumps(viewer)
        for forbidden in ("pool-a", "model-adv", "model-exec", "audit_verdict",
                          "role_label", "raw_detail", "origin_family"):
            self.assertNotIn(forbidden, dumped)
        self.assertEqual(redact_trace_timeline_for_viewer(viewer), viewer)
        exported = export_chrome_trace_json(owner, actor_role="viewer")
        self.assertNotIn("model-adv", json.dumps(exported))

    def test_plan_artifacts_advisory_sealed_and_unsealed_superseded(self):
        record = {
            "plan_id": "plan-adv", "plan_sha256": "a" * 64, "state": "r2_cross",
            "finalized_at": 1000, "r1_bundle_sha256": "b" * 64,
            "r1_submissions": [], "r2_submissions": [],
        }
        visibility = {
            "r1_submissions": [], "r2_submissions": [],
            "advisory_submissions": [
                {"seat": "ADVISORY-1", "origin_family": "fam-adv",
                 "actor_id": "actor-adv", "verdict": "CLEAR",
                 "submitted_at": 900, "findings": []},
                {"seat": "ADVISORY-2", "origin_family": "fam-adv-2",
                 "actor_id": "actor-adv-2", "verdict": "CONCERNS",
                 "submitted_at": 910, "findings": [{
                     "finding_id": "ADV-F1", "severity": "Minor",
                     "claim": "ADV-CLAIM-SECRET",
                 }]},
            ],
        }
        context = {"project_id": "proj-a", "semantic_catalog": {}}
        spans, flows, _markers = trace_registry._plan_artifacts(
            "plan-adv", record, visibility, context)
        advisory_spans = [s for s in spans
                          if s["raw_detail"].get("seat", "").startswith("ADVISORY")]
        self.assertEqual(len(advisory_spans), 2)
        verdicts = {s["raw_detail"]["verdict"]: s for s in advisory_spans}
        self.assertEqual(verdicts["CLEAR"]["audit_verdict"], "CLEAR")
        self.assertEqual(verdicts["CONCERNS"]["audit_verdict"], "CONCERNS")
        for span in advisory_spans:
            self.assertIs(span["advisory_only"], True)
            self.assertEqual(span["voting_weight"], 0)
            self.assertEqual(span["role_label"], "顾问席（0 票权）")
            self.assertEqual(span["track_id"], "plan_cross_review")
        root_id = spans[0]["span_id"]
        review_flows = [f for f in flows
                        if f["from_endpoint_id"] == root_id
                        and f["relation_type"] == "reviews"]
        self.assertEqual(
            {f["to_endpoint_id"] for f in review_flows},
            {s["span_id"] for s in advisory_spans})
        normalized = [normalize_trace_span(s) for s in spans]
        for span in normalized:
            if span["span_id"] in {s["span_id"] for s in advisory_spans}:
                self.assertIs(span["advisory_only"], True)
                self.assertEqual(span["voting_weight"], 0)
            else:
                self.assertNotIn("advisory_only", span)
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev-plan", "tracks": [
                trace_registry._track("plan_cross_review", "Plan Cross Review",
                                      "builtin.plan_cross_review")],
            "spans": normalized, "flows": flows,
            "markers": [{"marker_id": "m1", "label": "M", "ts_ms": 1,
                         "severity": "info"}],
            "pagination": {"limit": 50, "offset": 0, "total": len(normalized),
                           "next_cursor": None, "drifted": False,
                           "drift_reason": None},
            "diagnostics": {},
        }
        redacted = redact_trace_timeline_for_viewer(payload)
        dumped = json.dumps(redacted)
        for secret in ("plan-adv", "fam-adv", "actor-adv", "ADV-CLAIM-SECRET"):
            self.assertNotIn(secret, dumped)
        for span in redacted["spans"]:
            if span["span_id"] in {s["span_id"] for s in advisory_spans}:
                self.assertIs(span["advisory_only"], True)
                self.assertEqual(span["voting_weight"], 0)
        unsealed = dict(record, state="superseded")
        unsealed.pop("r1_bundle_sha256", None)
        spans_u, flows_u, markers_u = trace_registry._plan_artifacts(
            "plan-adv", unsealed, visibility, context)
        self.assertEqual(len(spans_u), 1)
        self.assertEqual(flows_u, [])
        self.assertNotIn("advisory_submissions", json.dumps(spans_u))
        self.assertNotIn("ADV-CLAIM-SECRET", json.dumps((spans_u, flows_u, markers_u)))
        self.assertNotIn("ADVISORY-1", json.dumps(spans_u))

    def test_task_graph_advisory_seat_and_viewer_projection(self):
        req_dir = self.root / "coordination" / "requests" / "req-adv"
        req_dir.mkdir(parents=True, exist_ok=True)
        _write_json(req_dir / "exec-receipt.json", {"dispatch_id": "exec-1"})
        anchor = "a" * 40
        for filename, role in (
            ("adv-receipt.json", "ADVISORY-1"),
            ("adv-receipt-compat.json", "ADVISORY-2"),
        ):
            _write_json(req_dir / filename, {
                "schema": "wp-audit-receipt/1", "slice_id": "slice-1",
                "wp_id": "WP-1", "effective_policy_digest": "p" * 64,
                "seat": {"role": role, "pool": "pool-a", "model_id": "model-adv"},
                "verdict": "CLEAR", "code_anchor_commit": anchor,
            })
        manifest = {
            "work_packages": {"WP-1": {
                "audit_seats": [],
                "advisory_audit_seats": [
                    {"seat": "ADVISORY-1", "audit_receipt_path": "adv-receipt.json"},
                    {"role": "ADVISORY-2", "audit_receipt_path": "adv-receipt-compat.json"},
                ],
            }},
            "effective_policy_digest": "p" * 64,
            "commits": [{
                "wp_id": "WP-1", "commit": anchor,
                "receipt_path": "exec-receipt.json",
            }],
        }
        spans = [{
            "span_id": "exec-span", "node_id": "exec-span",
            "track_id": "cli_dispatch:exec", "source_kind": "cli_dispatch",
            "source_record_id": "exec-1", "wp_id": "WP-1",
            "ts_ms": 100, "duration_ms": 10, "status": "ok",
            "label": "EXEC",
        }]
        edges: list[dict] = []
        telemetry = {
            "adv-did-1": [{
                "slice_id": "slice-1", "wp_id": "WP-1",
                "role": "ADVISORY-1", "ts_ms": 110, "duration_ms": 10,
            }],
            "adv-did-2": [{
                "slice_id": "slice-1", "wp_id": "WP-1",
                "role": "ADVISORY-2", "ts_ms": 120, "duration_ms": 10,
            }],
        }
        trace_registry._trace_append_audit_reviews(
            req_dir, self.root, manifest,
            trace_registry._semantic_budget(), "slice-1", "task-1",
            spans, edges, {}, telemetry=telemetry,
        )
        advisory_spans = [s for s in spans
                          if s["track_id"] == "cli_dispatch:advisory"]
        self.assertEqual(len(advisory_spans), 2)
        for advisory in advisory_spans:
            self.assertIs(advisory["advisory_only"], True)
            self.assertEqual(advisory["voting_weight"], 0)
            self.assertEqual(advisory["status"], "ok")
            self.assertTrue(any(e["relation_type"] == "reviews"
                                and e["to_endpoint_id"] == advisory["span_id"]
                                for e in edges))
        task = {
            "task_key": "task-1", "run_version": "run-1", "title": "T",
            "status": "succeeded", "spans": spans, "edges": edges,
        }
        detail = trace_registry._trace_build_detail(
            task, "proj-a", "epoch-1", True, "salt")
        viewer_spans = detail["spans"]
        advisory_outs = [s for s in viewer_spans if s.get("advisory_only")]
        self.assertEqual(len(advisory_outs), 2)
        for advisory_out in advisory_outs:
            self.assertIs(advisory_out["advisory_only"], True)
            self.assertEqual(advisory_out["voting_weight"], 0)
        plain = next(s for s in viewer_spans if not s.get("advisory_only"))
        self.assertEqual(set(plain), {
            "span_id", "node_id", "track_id", "label", "status",
            "ts_ms", "duration_ms",
        })
        page = paginate_trace_task_graph(
            detail, limit=50, order="asc", actor_role="viewer")
        page_advisory = [s for s in page["spans"] if s.get("advisory_only")]
        self.assertEqual(len(page_advisory), 2)
        self.assertTrue(all(s["voting_weight"] == 0 for s in page_advisory))
        page_plain = next(
            s for s in page["spans"] if not s.get("advisory_only"))
        self.assertNotIn("voting_weight", page_plain)
        exported = export_chrome_trace_from_task_graph(
            detail, projection_revision=detail["projection_revision"],
            order="asc", actor_role="viewer")
        dumped = json.dumps(exported)
        self.assertNotIn("pool-a", dumped)
        self.assertNotIn("model-adv", dumped)
        adv_events = [e for e in exported["traceEvents"]
                      if e.get("args", {}).get("advisory_only") is True]
        self.assertEqual(len(adv_events), 2)
        self.assertTrue(all(e["args"]["voting_weight"] == 0 for e in adv_events))




if __name__ == "__main__":
    unittest.main()
