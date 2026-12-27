"""Tests for WP-T3 bootstrap CLI, dashboard API/UI redaction and catalog."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from synodx import cli
from synodx import dashboard_plugins_ui as plugins_ui
from synodx.arch_layer_catalog import (
    audit_architecture_catalog_and_imports, classify_module_name,
)
from synodx.bootstrap_eval_policy import (
    BootstrapPolicyError,
    LESSON_SCHEMA,
    compute_observation_event_id,
)
from synodx.bootstrap_optimization_engine import ingest_runtime_observations
from synodx.cli_commands import PRODUCT_COMMANDS
from synodx.dashboard_server import MAX_JSON_BODY_BYTES, make_dashboard_server
from synodx.event_stream_cursor import EventCursorBuffer
from synodx.dashboard_viewer_redaction import (
    redact_bootstrap_eval_for_viewer,
    redact_snapshot_for_viewer,
    redact_sse_envelope_for_viewer,
    redact_trellis_context_for_viewer,
)
from synodx.dispatch_analytics import record_dispatch_telemetry
from synodx.store_bootstrap_lessons import (
    bootstrap_ledger_path,
    get_bootstrap_summary,
    read_bootstrap_ledger,
    start_l2_trial,
    upsert_lesson,
)

_SESSION_TOKEN = "bootstrap-route-token"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return int(code or 0), stdout.getvalue(), stderr.getvalue()


def _seed_draft_lesson(root: Path, lesson_id: str = "lesson-1",
                       candidate_version: str = "cand-v1",
                       improver_receipt_sha256: str | None = None) -> None:
    event_id = compute_observation_event_id("verify", "rec-1", "fp-1")
    upsert_lesson(root, {
        "schema": LESSON_SCHEMA,
        "lesson_id": lesson_id,
        "title": "lesson",
        "level": "L1",
        "state": "draft",
        "summary": "SECRET_LESSON_BODY",
        "evidence_event_ids": [event_id],
        "candidate_version": candidate_version,
        "improver_family": "family-a",
        "improver_receipt_sha256": (
            improver_receipt_sha256
            if improver_receipt_sha256 is not None else _sha(b"seed")),
        "created_at": "t0",
        "updated_at": "t0",
    }, now_ts=10)


def _trial_spec(trial_id: str = "trial-cli-1") -> dict:
    return {
        "trial_id": trial_id,
        "candidate_params": {"pool_usage_weights": {"pool-a": 1.5}},
        "budget_cap": 1.0,
        "max_cost_per_sample": 0.4,
        "max_tokens_per_sample": 1000,
        "max_samples": 10,
        "ttl_seconds": 3600,
        "stop_on_regression": True,
        "baseline_snapshot": {"pool_usage_weights": {"pool-a": 1.0}},
    }


def _holdout_fixture(root: Path, name: str = "a", *,
                     lesson_id: str = "lesson-1",
                     candidate_version: str = "cand-v1",
                     improver_family: str = "family-a",
                     evaluator_family: str = "family-b") -> dict:
    base = root / "eval" / name
    base.mkdir(parents=True, exist_ok=True)
    candidate_artifact = {
        "lesson_id": lesson_id,
        "candidate_version": candidate_version,
        "baseline_version": "base-v1",
        "scorer_version": "scorer-v1",
        "runtime_env_version": "env-v1",
    }
    cand_path = base / "candidate.json"
    cand_bytes = json.dumps(candidate_artifact, sort_keys=True).encode("utf-8")
    cand_path.write_bytes(cand_bytes)
    cand_digest = _sha(cand_bytes)
    holdout_path = base / "holdout.txt"
    holdout_bytes = ("holdout " + name + "\n").encode("utf-8")
    holdout_path.write_bytes(holdout_bytes)
    holdout_digest = _sha(holdout_bytes)
    result_artifact = {
        "lesson_id": lesson_id,
        "candidate_version": candidate_version,
        "baseline_version": "base-v1",
        "scorer_version": "scorer-v1",
        "runtime_env_version": "env-v1",
        "holdout_digest": holdout_digest,
        "candidate_digest": cand_digest,
        "sample_count": 10,
        "trial_count": 2,
        "baseline_metrics": {"pass_rate": 0.7, "effective_cost_usd": 1.0},
        "candidate_metrics": {"pass_rate": 0.8, "effective_cost_usd": 0.9},
        "quality_regressions": 0,
        "claim_cost_improvement": False,
    }
    result_path = base / "result.json"
    result_bytes = json.dumps(result_artifact, sort_keys=True).encode("utf-8")
    result_path.write_bytes(result_bytes)
    result_digest = _sha(result_bytes)
    improver_receipt = {
        "schema": "dispatch-receipt/1",
        "status": "dispatched",
        "execution": {
            "exit_code": 0,
            "semantic_state": "ok",
            "executed_seat": {"family": improver_family},
        },
        "output": {"sha256": cand_digest},
    }
    improver_path = base / "improver.json"
    improver_path.write_text(
        json.dumps(improver_receipt, sort_keys=True), encoding="utf-8")
    evaluator_receipt = {
        "schema": "dispatch-receipt/1",
        "status": "dispatched",
        "execution": {
            "exit_code": 0,
            "semantic_state": "ok",
            "executed_seat": {"family": evaluator_family},
        },
        "output": {"sha256": result_digest},
        "materials": [
            {"path": "holdout.txt", "sha256": holdout_digest},
            {"path": "candidate.json", "sha256": cand_digest},
        ],
    }
    evaluator_path = base / "evaluator.json"
    evaluator_path.write_text(
        json.dumps(evaluator_receipt, sort_keys=True), encoding="utf-8")
    return {
        "lesson_id": lesson_id,
        "improver_receipt_path": improver_path,
        "candidate_artifact_path": cand_path,
        "evaluator_receipt_path": evaluator_path,
        "holdout_artifact_path": holdout_path,
        "result_artifact_path": result_path,
        "improver_receipt": improver_receipt,
        "evaluator_receipt": evaluator_receipt,
    }


def _write_holdout_spec(root: Path, fixture: dict, **overrides) -> Path:
    spec = {
        "lesson_id": fixture["lesson_id"],
        "improver_receipt_path": str(fixture["improver_receipt_path"]),
        "candidate_artifact_path": str(fixture["candidate_artifact_path"]),
        "evaluator_receipt_path": str(fixture["evaluator_receipt_path"]),
        "holdout_artifact_path": str(fixture["holdout_artifact_path"]),
        "result_artifact_path": str(fixture["result_artifact_path"]),
    }
    spec.update(overrides)
    path = root / "eval" / ("spec-" + str(len(spec)) + "-" + fixture["lesson_id"] + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


class BootstrapCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()

    def test_cli_counts_unchanged_and_bootstrap_summary_readonly(self):
        actions = [action for action in cli.parser()._actions
                   if isinstance(action, argparse._SubParsersAction)]
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(actions[0].choices), 31)
        self.assertEqual(len(PRODUCT_COMMANDS), 23)
        self.assertIn("audit-wave", PRODUCT_COMMANDS)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--bootstrap-summary", "--json",
        ])
        self.assertEqual(code, 0, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["summary"]["observation_count"], 0)
        self.assertEqual(payload["hub_job"]["should_run"], False)
        self.assertFalse(bootstrap_ledger_path(self.root).exists())
        self.assertFalse((self.root / ".synodx").exists())
        out = self.root / "summary-out.json"
        code, raw_out, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--bootstrap-summary", "--output", str(out),
        ])
        self.assertEqual(code, 0, raw_out)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["status"], "ok")
        code, text, _ = _run_cli([
            "analytics", "--project-root", str(self.root), "--bootstrap-summary",
        ])
        self.assertEqual(code, 0)
        self.assertIn("bootstrap:", text)

    def test_corrupt_ledger_cli_reports_structured_error(self):
        ledger = bootstrap_ledger_path(self.root)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{bad json", encoding="utf-8")
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--bootstrap-summary", "--json",
        ])
        self.assertNotEqual(code, 0)
        payload = json.loads(raw)
        self.assertEqual(payload["status"], "ledger_corrupt")
        self.assertTrue(payload["ledger_corrupt"])
        self.assertEqual(payload["error_code"], "bootstrap_ledger_corrupt")

    def test_lessons_are_citation_only(self):
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root), "--lessons", "--json",
        ])
        self.assertEqual(code, 0, raw)
        self.assertEqual(json.loads(raw)["lessons"], [])
        self.assertFalse((self.root / ".synodx").exists())
        _seed_draft_lesson(self.root)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root), "--lessons", "--json",
        ])
        self.assertEqual(code, 0, raw)
        lessons = json.loads(raw)["lessons"]
        self.assertEqual(len(lessons), 1)
        self.assertIs(lessons[0]["citation_only"], True)

    def test_bootstrap_ingest_is_idempotent(self):
        record_dispatch_telemetry(
            self.root, pool="p-secret", model="m-secret", role="executor",
            ok=False, semantic_state="error", error_code="boom",
            dispatch_id="d-1", now_ts=100, project_id="demo")
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--bootstrap-ingest", "--json",
        ])
        self.assertEqual(code, 0, raw)
        first = json.loads(raw)
        self.assertTrue(first["ok"])
        self.assertGreaterEqual(first["added"], 1)
        self.assertTrue(first["ingested_evidence_digest"])
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--bootstrap-ingest", "--json",
        ])
        self.assertEqual(code, 0, raw)
        second = json.loads(raw)
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["ingested_evidence_digest"],
                         first["ingested_evidence_digest"])
        self.assertGreater(second["skipped_duplicates"], 0)

    def test_eval_holdout_cli_success_and_failures(self):
        good = _holdout_fixture(
            self.root, "good", lesson_id="lesson-1", candidate_version="cand-v1")
        _seed_draft_lesson(
            self.root, lesson_id="lesson-1", candidate_version="cand-v1",
            improver_receipt_sha256=_sha(good["improver_receipt_path"].read_bytes()))
        spec_path = _write_holdout_spec(self.root, good)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--eval-holdout", str(spec_path), "--json",
        ])
        self.assertEqual(code, 0, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["promoted"])
        self.assertTrue(payload["lesson_promoted"])
        self.assertEqual(payload["lesson_state"], "verified")
        same = _holdout_fixture(
            self.root, "same", evaluator_family="family-a")
        same_spec = _write_holdout_spec(self.root, same)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--eval-holdout", str(same_spec), "--json",
        ])
        self.assertNotEqual(code, 0)
        self.assertEqual(json.loads(raw)["error_code"], "eval_self_review_forbidden")
        bad = _holdout_fixture(self.root, "bad")
        receipt = json.loads(json.dumps(bad["improver_receipt"]))
        receipt["output"]["sha256"] = _sha(b"other-output")
        bad["improver_receipt_path"].write_text(
            json.dumps(receipt, sort_keys=True), encoding="utf-8")
        bad_spec = _write_holdout_spec(self.root, bad)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--eval-holdout", str(bad_spec), "--json",
        ])
        self.assertNotEqual(code, 0)
        self.assertEqual(json.loads(raw)["error_code"], "improver_output_candidate_mismatch")

    def test_eval_holdout_without_matching_lesson_fails(self):
        fixture = _holdout_fixture(
            self.root, "missing", lesson_id="lesson-missing",
            candidate_version="cand-v1")
        spec_path = _write_holdout_spec(self.root, fixture)
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--eval-holdout", str(spec_path), "--json",
        ])
        self.assertNotEqual(code, 0)
        payload = json.loads(raw)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_code"], "lesson_not_found")

    def test_eval_holdout_policy_errors_return_structured_json(self):
        fixture = _holdout_fixture(self.root, "policy")
        spec_path = _write_holdout_spec(self.root, fixture)
        for code_name in ("lesson_not_found", "lesson_candidate_version_mismatch"):
            with mock.patch(
                "synodx.bootstrap_optimization_engine.run_offline_holdout_eval",
                side_effect=BootstrapPolicyError(code_name),
            ):
                code, raw, _ = _run_cli([
                    "analytics", "--project-root", str(self.root),
                    "--eval-holdout", str(spec_path), "--json",
                ])
            self.assertEqual(code, 2, raw)
            payload = json.loads(raw)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error_code"], code_name)
            self.assertIn("error", payload)

    def test_l2_trial_and_rollback_cli(self):
        spec_path = self.root / "trial.json"
        spec_path.write_text(json.dumps(_trial_spec()), encoding="utf-8")
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--l2-trial", str(spec_path), "--json",
        ])
        self.assertEqual(code, 0, raw)
        started = json.loads(raw)
        self.assertTrue(started["ok"])
        self.assertEqual(started["trial"]["trial_id"], "trial-cli-1")
        self.assertEqual(started["trial"]["status"], "active")
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--l2-rollback", "trial-cli-1", "--reason", "demo_rollback", "--json",
        ])
        self.assertEqual(code, 0, raw)
        rolled = json.loads(raw)
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(rolled["baseline_snapshot"],
                         {"pool_usage_weights": {"pool-a": 1.0}})
        ledger = read_bootstrap_ledger(self.root)
        self.assertIsNone(ledger["active_trial_id"])
        self.assertEqual(ledger["trials"]["trial-cli-1"]["status"], "rolled_back")
        code, raw, _ = _run_cli([
            "analytics", "--project-root", str(self.root),
            "--l2-rollback", "missing-trial", "--json",
        ])
        self.assertNotEqual(code, 0)
        self.assertEqual(json.loads(raw)["error_code"], "trial_not_found")


def _prepare_dashboard_project(root: Path) -> dict:
    (root / "coordination").mkdir(parents=True, exist_ok=True)
    trellis = root / ".trellis"
    (trellis / "spec").mkdir(parents=True)
    (trellis / "spec" / "guide.md").write_text("# spec\n", encoding="utf-8")
    (trellis / "tasks" / "task-1").mkdir(parents=True)
    (trellis / "tasks" / "task-1" / "prd.md").write_text("# prd\n", encoding="utf-8")
    (trellis / "tasks" / "task-1" / "implement.jsonl").write_text(
        json.dumps({"wp_id": "WP-1"}) + "\n", encoding="utf-8")
    global_path = root.parent / "global-config.json"
    global_path.write_text(json.dumps({
        "schema": "user-global-config/1",
        "pool_usage_weights": {"pool-secret": 1.0},
        "pool_gates": {"pool-secret": True},
    }), encoding="utf-8")
    project_config = root / "coordination" / "project-config.json"
    project_config.write_text(json.dumps({
        "schema": "project-coop-config/1",
        "project_id": "primary",
        "mode": "observe",
        "role_model_bindings": {"SCHEDULER": "profile:pool-secret:model-secret"},
        "enabled_plugins": ["project_spec.trellis"],
        "plugin_configs": {"project_spec.trellis": {"note": "SECRET_PLUGIN_CONFIG"}},
    }), encoding="utf-8")
    record_dispatch_telemetry(
        root, pool="pool-secret", model="model-secret", role="executor",
        ok=False, semantic_state="error", error_code="boom",
        dispatch_id="dispatch-secret", origin_family="family-secret",
        now_ts=100, project_id="primary")
    ingest_runtime_observations(root)
    _seed_draft_lesson(root)
    trial = _trial_spec("trial-secret")
    trial["candidate_params"] = {"pool_usage_weights": {"pool-secret": 1.5}}
    trial["baseline_snapshot"] = {
        "pool_usage_weights": {"pool-secret": 1.0}, "marker": "baseline-safe"}
    trial["budget_cap"] = 7.77
    start_l2_trial(root, trial)
    return {
        "global_path": global_path,
        "project_config": project_config,
        "registry": root.parent / "registry.json",
    }


class DashboardBootstrapRoutesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sandbox = Path(self.temp.name)
        self.root = self.sandbox / "primary"
        self.root.mkdir()
        self.paths = _prepare_dashboard_project(self.root)
        self.server, _token = make_dashboard_server(
            self.root, port=0,
            global_config_path=self.paths["global_path"],
            project_config_path=self.paths["project_config"],
            session_token=_SESSION_TOKEN,
            registry_path=self.paths["registry"],
            device_ledger_path=self.sandbox / "device-ledger.json",
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%s" % self.server.server_port
        self.tokens = {role: self._pair(role)["device_token"]
                       for role in ("viewer", "operator", "owner")}
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, path, body=None, token=None, *, bearer=False, raw=None):
        headers, data = {}, None
        if raw is not None:
            data, headers["Content-Type"] = raw, "application/json"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            if bearer:
                headers["Authorization"] = "Bearer " + token
            else:
                headers["X-Synodx-Session-Token"] = token
        req = Request(self.base_url + path, data=data, headers=headers)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _device(self, path, role, body=None, *, raw=None):
        return self._request(
            path, body, self.tokens[role], bearer=True, raw=raw)

    def _pair(self, role):
        status, raw = self._request(
            "/api/v1/pair/challenge", {"role": role, "ttl_sec": 60},
            _SESSION_TOKEN)
        self.assertEqual(status, 200, raw)
        challenge = json.loads(raw)
        status, raw = self._request("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": role,
        })
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def _assert_no_bootstrap_secrets(self, raw: str):
        for secret in (
            "SECRET_LESSON_BODY", "SECRET_PLUGIN_CONFIG", "pool-secret",
            "model-secret", "family-secret", "7.77", "pool_usage_weights",
            "budget_cap", "cost_usd", ".trellis/", str(self.root.resolve()),
        ):
            self.assertNotIn(secret, raw, secret)

    def test_snapshot_and_sse_redaction_for_viewer(self):
        status, raw = self._device("/api/v1/snapshot", "owner")
        self.assertEqual(status, 200, raw)
        owner_snap = json.loads(raw)
        self.assertEqual(owner_snap["bootstrap_eval"]["status"], "ok")
        self.assertGreaterEqual(
            owner_snap["bootstrap_eval"]["summary"]["observation_count"], 1)
        self.assertTrue(owner_snap["bootstrap_eval"]["hub_job"]["should_run"])
        trellis = owner_snap["trellis_context"]
        self.assertEqual(trellis["plugin_state"], "enabled")
        self.assertTrue(trellis["active"])
        self.assertGreaterEqual(trellis["spec_count"], 1)
        self.assertEqual(trellis["task_count"], 1)
        self.assertTrue(any(ref["path"] == ".trellis/spec/guide.md"
                            for ref in trellis["refs"]))
        status, raw = self._device("/api/v1/snapshot", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_no_bootstrap_secrets(raw)
        snap = json.loads(raw)
        self.assertTrue(snap["redacted"])
        self.assertEqual(set(snap["bootstrap_eval"]), {
            "schema", "status", "ledger_corrupt", "observation_count",
            "lesson_counts", "holdout_eval_count", "promoted_eval_count",
            "has_pending_evidence", "active_trial_status",
            "active_trial_samples_used", "active_trial_max_samples",
            "cost_coverage_status", "redacted",
        })
        self.assertEqual(set(snap["trellis_context"]), {
            "plugin_id", "plugin_state", "active", "spec_count",
            "task_count", "citation_only", "redacted",
        })
        self.assertEqual(snap["bootstrap_eval"]["active_trial_status"], "active")
        self.assertEqual(snap["bootstrap_eval"]["cost_coverage_status"], "unknown")
        self.assertEqual(snap["trellis_context"]["task_count"], 1)
        self.assertNotIn("sha256", json.dumps(snap["trellis_context"]))
        status, raw = self._device("/api/v1/events?once=1", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_no_bootstrap_secrets(raw)
        blocks = [part for part in raw.strip().split("\n\n") if part.strip()]
        data_line = next(line[6:] for line in blocks[0].splitlines()
                         if line.startswith("data: "))
        sse_snap = json.loads(data_line)
        self.assertEqual(set(sse_snap["bootstrap_eval"]),
                         set(snap["bootstrap_eval"]))
        self.assertEqual(set(sse_snap["trellis_context"]),
                         set(snap["trellis_context"]))

    def test_bootstrap_status_roles_and_whitelist(self):
        status, raw = self._device("/api/v1/bootstrap/status?project_id=primary", "viewer")
        self.assertEqual(status, 200, raw)
        self._assert_no_bootstrap_secrets(raw)
        viewer = json.loads(raw)
        self.assertTrue(viewer["redacted"])
        self.assertEqual(set(viewer["bootstrap_eval"]), {
            "schema", "status", "ledger_corrupt", "observation_count",
            "lesson_counts", "holdout_eval_count", "promoted_eval_count",
            "has_pending_evidence", "active_trial_status",
            "active_trial_samples_used", "active_trial_max_samples",
            "cost_coverage_status", "redacted",
        })
        self.assertEqual(set(viewer["trellis_context"]), {
            "plugin_id", "plugin_state", "active", "spec_count",
            "task_count", "citation_only", "redacted",
        })
        self.assertEqual(viewer["bootstrap_eval"]["observation_count"], 1)
        self.assertEqual(viewer["bootstrap_eval"]["lesson_counts"]["draft"], 2)
        self.assertEqual(viewer["trellis_context"]["task_count"], 1)
        status, raw = self._device("/api/v1/bootstrap/status", "owner")
        self.assertEqual(status, 200, raw)
        owner = json.loads(raw)
        self.assertNotIn("redacted", owner)
        eval_payload = owner["bootstrap_eval"]
        self.assertEqual(eval_payload["status"], "ok")
        self.assertIn("summary", eval_payload)
        self.assertIn("hub_job", eval_payload)
        self.assertEqual(len(eval_payload["lessons"]), 2)
        self.assertTrue(all(
            lesson["citation_only"] for lesson in eval_payload["lessons"]))
        self.assertTrue(owner["trellis_context"]["refs"])
        self.assertEqual(owner["trellis_context"]["task_count"], 1)
        status, raw = self._device("/api/v1/bootstrap/status", "operator")
        self.assertEqual(status, 200, raw)
        operator = json.loads(raw)
        self.assertIn("lessons", operator["bootstrap_eval"])
        self.assertNotIn("redacted", operator)
        status, _raw = self._request("/api/v1/bootstrap/status")
        self.assertEqual(status, 403)

    def test_bootstrap_write_routes_owner_only_and_validation(self):
        for role in ("viewer", "operator"):
            status, _ = self._device("/api/v1/bootstrap/ingest", role, {})
            self.assertEqual(status, 403)
            status, _ = self._device("/api/v1/bootstrap/l2-rollback", role, {
                "trial_id": "trial-secret", "reason": "denied"})
            self.assertEqual(status, 403)
        raw_body = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES + 64) + b'"}'
        status, raw = self._device("/api/v1/bootstrap/ingest", "owner", raw=raw_body)
        self.assertEqual((status, json.loads(raw)["error"]), (413, "payload_too_large"))
        status, raw = self._device("/api/v1/bootstrap/l2-rollback", "owner", raw=raw_body)
        self.assertEqual((status, json.loads(raw)["error"]), (413, "payload_too_large"))
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret", role="executor",
            ok=False, semantic_state="error", error_code="boom-2",
            dispatch_id="dispatch-secret-2", now_ts=200, project_id="primary")
        status, raw = self._device(
            "/api/v1/bootstrap/ingest", "owner", {"project_id": "primary"})
        self.assertEqual(status, 200, raw)
        ingested = json.loads(raw)
        self.assertTrue(ingested["ok"])
        self.assertGreaterEqual(ingested["added"], 1)
        status, raw = self._device(
            "/api/v1/bootstrap/ingest", "owner", {"project_id": "primary"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["added"], 0)
        self.assertEqual(get_bootstrap_summary(self.root)["observation_count"], 2)
        for body, code in (({}, "invalid_trial_id"),
                           ({"trial_id": "trial-secret"}, "invalid_reason"),
                           ({"trial_id": 1, "reason": "x"}, "invalid_trial_id"),
                           ({"trial_id": "trial-secret", "reason": 2}, "invalid_reason")):
            status, raw = self._device(
                "/api/v1/bootstrap/l2-rollback", "owner", body)
            self.assertEqual((status, json.loads(raw)["error"]), (400, code))
        status, raw = self._device("/api/v1/bootstrap/l2-rollback", "owner", {
            "trial_id": "missing", "reason": "incident"})
        self.assertEqual((status, json.loads(raw)["error"]), (404, "trial_not_found"))
        status, raw = self._device("/api/v1/bootstrap/l2-rollback", "owner", {
            "trial_id": "trial-secret", "reason": "incident"})
        self.assertEqual(status, 200, raw)
        rolled = json.loads(raw)
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["baseline_snapshot"]["marker"], "baseline-safe")
        self.assertEqual(rolled["trial"]["status"], "rolled_back")
        ledger = read_bootstrap_ledger(self.root)
        self.assertIsNone(ledger["active_trial_id"])

    def test_bootstrap_sse_replay_redacts_viewer_frames(self):
        cursor_buffer = self.server.coop_state["cursor_buffer"]
        self.assertIsInstance(cursor_buffer, EventCursorBuffer)
        before_cursor = cursor_buffer.latest_cursor()
        record_dispatch_telemetry(
            self.root, pool="pool-secret", model="model-secret", role="executor",
            ok=False, semantic_state="error", error_code="boom-sse",
            dispatch_id="dispatch-secret-sse", now_ts=300, project_id="primary")
        status, raw = self._device(
            "/api/v1/bootstrap/ingest", "owner", {"project_id": "primary"})
        self.assertEqual(status, 200, raw)
        self.assertGreaterEqual(json.loads(raw)["added"], 1)
        status, raw = self._device("/api/v1/bootstrap/l2-rollback", "owner", {
            "project_id": "primary", "trial_id": "trial-secret",
            "reason": "SECRET_REASON"})
        self.assertEqual(status, 200, raw)
        path = "/api/v1/events?since_cursor=" + quote(before_cursor, safe="") + "&once=1"
        status, raw = self._request(path, token=self.tokens["viewer"], bearer=True)
        self.assertEqual(status, 200, raw)
        self.assertIn("bootstrap_observations_ingested", raw)
        self.assertIn("bootstrap_l2_trial_rolled_back", raw)
        for bad in ("trial-secret", "trial_id", "SECRET_REASON", "reason",
                    "baseline_snapshot", "pool-secret", "model-secret",
                    "digest", "cost_usd", "cost"):
            self.assertNotIn(bad, raw, bad)
        frames = [part for part in raw.strip().split("\n\n") if part.strip()]
        self.assertGreaterEqual(len(frames), 2)
        for frame in frames:
            data_line = next(line[6:] for line in frame.splitlines()
                             if line.startswith("data: "))
            payload = json.loads(data_line)["payload"]
            self.assertIs(payload["redacted"], True)
            self.assertLessEqual(set(payload), {
                "project_id", "status", "event_type", "kind",
                "has_pending_evidence", "redacted"})
        replay = cursor_buffer.resume_from_cursor(before_cursor)
        self.assertEqual(replay["mode"], "delta_replay")
        event_types = [env.get("event_type") for env in replay["events"]]
        self.assertIn("bootstrap_observations_ingested", event_types)
        self.assertIn("bootstrap_l2_trial_rolled_back", event_types)

    def test_corrupt_ledger_snapshot_degrades_and_status_honest(self):
        bootstrap_ledger_path(self.root).write_text("{broken", encoding="utf-8")
        status, raw = self._device("/api/v1/snapshot", "viewer")
        self.assertEqual(status, 200, raw)
        snap = json.loads(raw)
        self.assertEqual(snap["bootstrap_eval"]["status"], "ledger_corrupt")
        self.assertTrue(snap["bootstrap_eval"]["ledger_corrupt"])
        status, raw = self._device("/api/v1/snapshot", "owner")
        self.assertEqual(status, 200, raw)
        owner_snap = json.loads(raw)
        self.assertEqual(owner_snap["bootstrap_eval"]["status"], "ledger_corrupt")
        self.assertEqual(owner_snap["bootstrap_eval"]["error_code"],
                         "bootstrap_ledger_corrupt")
        status, raw = self._device("/api/v1/bootstrap/status", "owner")
        self.assertEqual(status, 500, raw)
        error = json.loads(raw)
        self.assertFalse(error["ok"])
        self.assertEqual(error["status"], "ledger_corrupt")
        self.assertTrue(error["ledger_corrupt"])
        self.assertEqual(error["code"], "bootstrap_ledger_corrupt")
        status, raw = self._device("/api/v1/bootstrap/status", "viewer")
        self.assertEqual(status, 500, raw)
        viewer_error = json.loads(raw)
        self.assertTrue(viewer_error["redacted"])
        self.assertEqual(viewer_error["status"], "ledger_corrupt")
        self._assert_no_bootstrap_secrets(raw)


class BootstrapRedactionAndUiTests(unittest.TestCase):
    def test_redaction_helpers_whitelist_and_idempotent(self):
        bootstrap_payload = {
            "schema": "bootstrap-eval-status/1",
            "status": "ok",
            "ledger_corrupt": False,
            "summary": {
                "observation_count": 3,
                "lesson_counts": {"draft": 1, "verified": 2},
                "holdout_eval_count": 4,
                "holdout_promoted_count": 2,
                "has_pending_evidence": True,
                "ingested_evidence_digest": "a" * 64,
                "active_trial": {
                    "status": "active", "samples_used": 2, "max_samples": 10,
                    "budget_cap": 99.5, "budget_used": 12.3,
                    "candidate_params": {"pool_usage_weights": {"secret-pool": 1.2}},
                },
                "cost_usd": 42.5,
                "model_id": "secret-model",
                "origin_family": "secret-family",
            },
            "hub_job": {"should_run": True, "ingested_evidence_digest": "a" * 64},
        }
        redacted = redact_bootstrap_eval_for_viewer(bootstrap_payload)
        self.assertEqual(set(redacted), {
            "schema", "status", "ledger_corrupt", "observation_count",
            "lesson_counts", "holdout_eval_count", "promoted_eval_count",
            "has_pending_evidence", "active_trial_status",
            "active_trial_samples_used", "active_trial_max_samples",
            "cost_coverage_status", "redacted",
        })
        self.assertEqual(redacted["lesson_counts"],
                         {"observation": 0, "draft": 1, "verified": 2,
                          "active": 0, "retired": 0, "superseded": 0})
        self.assertEqual(redacted["active_trial_samples_used"], 2)
        self.assertEqual(redacted["cost_coverage_status"], "unknown")
        self.assertIs(redacted["redacted"], True)
        redacted_json = json.dumps(redacted)
        for secret in ("secret-pool", "secret-model", "secret-family",
                       "99.5", "12.3", "42.5", "pool_usage_weights",
                       "cost_usd", "a" * 64):
            self.assertNotIn(secret, redacted_json, secret)
        trellis = {
            "plugin_id": "project_spec.trellis",
            "plugin_state": "enabled",
            "active": True,
            "spec_count": 4,
            "task_count": 1,
            "material_paths": [".trellis/spec/x.md"],
            "refs": [{"path": "C:\\secret\\x.md", "sha256": "b" * 64}],
            "diagnostics": [{"path": ".trellis/spec/x.md"}],
            "task_info": {"task_id": "task-1"},
            "citation_only": True,
        }
        redacted_trellis = redact_trellis_context_for_viewer(trellis)
        self.assertEqual(set(redacted_trellis), {
            "plugin_id", "plugin_state", "active", "spec_count",
            "task_count", "citation_only", "redacted",
        })
        self.assertNotIn("secret", json.dumps(redacted_trellis))
        self.assertNotIn("b" * 64, json.dumps(redacted_trellis))
        snapshot = {
            "schema": "dashboard-snapshot/1",
            "bootstrap_eval": bootstrap_payload,
            "trellis_context": trellis,
            "bound_project": {"project_id": "p", "target_root": "C:\\secret-root"},
        }
        safe_snapshot = redact_snapshot_for_viewer(snapshot)
        self.assertEqual(safe_snapshot["bootstrap_eval"], redacted)
        self.assertEqual(safe_snapshot["trellis_context"], redacted_trellis)
        self.assertNotIn("secret-root", json.dumps(safe_snapshot))
        envelope = {
            "event_type": "delta",
            "payload": {
                "safe": "ok",
                "trellis_context": trellis,
                "pool": "secret-pool",
                "cost_usd": 42.5,
            },
        }
        safe_env = redact_sse_envelope_for_viewer(envelope)
        self.assertEqual(safe_env["payload"]["trellis_context"], redacted_trellis)
        self.assertNotIn("secret-pool", json.dumps(safe_env))
        self.assertNotIn("cost_usd", json.dumps(safe_env))

    def test_bootstrap_sse_envelope_coarse_whitelist(self):
        payload = {
            "project_id": "project-primary",
            "status": "rolled_back",
            "event_type": "bootstrap_l2_trial_rolled_back",
            "trial_id": "trial-secret",
            "reason": "SECRET_REASON",
            "baseline_snapshot": {"pool_usage_weights": {"pool-secret": 1.0}},
            "ingested_evidence_digest": "d" * 64,
            "bootstrap_eval": {"summary": {"observation_count": 9}},
            "has_pending_evidence": True,
            "cost": 42.5,
            "cost_usd": 42.5,
            "pool": "pool-secret",
        }
        cases = (
            {"event_type": "bootstrap_l2_trial_rolled_back", "payload": payload},
            {"event_type": "delta", "payload": dict(payload, event_type="delta")},
        )
        for envelope in cases:
            safe_env = redact_sse_envelope_for_viewer(envelope)
            safe_payload = safe_env["payload"]
            self.assertIs(safe_payload["redacted"], True)
            self.assertLessEqual(set(safe_payload), {
                "project_id", "status", "event_type", "kind",
                "has_pending_evidence", "redacted"})
            self.assertEqual(safe_payload.get("project_id"), "project-primary")
            self.assertIs(safe_payload.get("has_pending_evidence"), True)
            rendered = json.dumps(safe_env)
            for secret in ("trial-secret", "trial_id", "SECRET_REASON",
                           "baseline_snapshot", "pool-secret", "pool_usage_weights",
                           "d" * 64, "bootstrap_eval", "cost_usd", "42.5"):
                self.assertNotIn(secret, rendered, secret)
            self.assertEqual(redact_sse_envelope_for_viewer(safe_env), safe_env)

    def test_ui_markup_and_new_js_static_safety(self):
        html = plugins_ui.render_plugins_and_import_html()
        for marker in (
            'id="bootstrap-eval-card"', 'id="bootstrap-ledger-alert"',
            'id="btn-bootstrap-ingest"', 'id="btn-bootstrap-l2-rollback"',
            'id="bootstrap-rollback-trial-id"', 'id="bootstrap-rollback-reason"',
            'id="bootstrap-owner-only-note"', "unknown", "ledger_corrupt",
            "citation_only",
        ):
            self.assertIn(marker, html)
        js = plugins_ui.get_plugins_and_import_client_js()
        new_js = plugins_ui._PLUGINS_JS_BOOTSTRAP
        self.assertNotIn("innerHTML", new_js)
        self.assertIn("textContent", new_js)
        self.assertIn("syncBootstrapOwnerControls", js)
        self.assertIn("handleBootstrapL2Rollback", js)
        self.assertIn("isOwnerAllowed", new_js)
        self.assertIn("unknown", new_js)
        self.assertIn("ledger_corrupt", new_js)
        self.assertIn("/api/v1/bootstrap/ingest", new_js)
        self.assertIn("/api/v1/bootstrap/l2-rollback", new_js)
        self.assertIn("trellis_index", new_js)
        self.assertIn("task_files", new_js)

    def test_architecture_catalog_complete_and_no_violations(self):
        from synodx.arch_layer_catalog import OUTER_INTERFACE_MODULES
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        actual_paths = {
            path.relative_to(root).as_posix()
            for path in (root / "synodx").rglob("*.py")
            if not any(part.startswith(".") or part in {"dashboard_static", "__pycache__"}
                       for part in path.relative_to(root / "synodx").parts[:-1])
        }
        self.assertEqual(result["total_modules"], len(actual_paths))
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        self.assertEqual(classify_module_name("request_archive_compressor"),
                         "5_watchdog_monitor_and_resources")
        self.assertEqual(classify_module_name("post_merge_projection_hook"),
                         "6_doc_governance_and_interfaces")
        layers = {layer["layer_id"]: layer["modules"] for layer in result["layers"]}
        registered = [module for modules in layers.values() for module in modules]
        self.assertEqual(len(registered), len(set(registered)))
        self.assertEqual(set(registered), actual_paths)
        self.assertIn("synodx/bootstrap_eval_policy.py",
                      layers["2_scheduler_quorum_and_config"])
        self.assertIn("synodx/store_bootstrap_lessons.py",
                      layers["3_store_fencing_and_wal"])
        self.assertIn("synodx/dispatch_plan_draft.py",
                      layers["4_pipeline_dag_and_execution"])
        self.assertIn("synodx/dispatch_command.py",
                      layers["6_doc_governance_and_interfaces"])
        self.assertIn("dispatch_command", OUTER_INTERFACE_MODULES)
        self.assertIn("synodx/trellis_dispatch_context.py",
                      layers["5_watchdog_monitor_and_resources"])
        self.assertIn("synodx/bootstrap_optimization_engine.py",
                      layers["5_watchdog_monitor_and_resources"])


try:
    from tests.test_dashboard_slice_c_ui import _NODE, _run_node_json
except Exception:  # pragma: no cover - defensive if helper unavailable
    _NODE = None
    _run_node_json = None


_NODE_HTTP500_SCENARIO = r"""
(async function () {
  try {
    global.fetch = function (url) {
      if (String(url).indexOf("/api/v1/bootstrap/status") === 0) {
        const payload = {ok: false, status: "ledger_corrupt",
                         ledger_corrupt: true, code: "bootstrap_ledger_corrupt"};
        return Promise.resolve({
          ok: false, status: 500,
          headers: { get: function () { return null; } },
          text: function () { return Promise.resolve(JSON.stringify(payload)); },
          json: function () { return Promise.resolve(payload); }
        });
      }
      return Promise.resolve(__jsonResponse({
        role: "owner",
        plugins: [{plugin_id: "project_spec.trellis", state: "enabled",
                   spec_count: 1, task_count: 1}]
      }));
    };
    await window.__coopPluginsImportUI.reload("proj-demo");
    console.log(JSON.stringify([{
      alertHidden: Boolean(__el("bootstrap-ledger-alert").hidden),
      alert: __read("bootstrap-ledger-alert"),
      observation: __read("bootstrap-observation-count")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_NODE_OWNER_BUDGET_SCENARIO = r"""
(async function () {
  try {
    global.fetch = function (url) {
      if (String(url).indexOf("/api/v1/bootstrap/status") === 0) {
        return Promise.resolve(__jsonResponse({
          status: "ok",
          bootstrap_eval: {
            schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
            summary: {
              observation_count: 4,
              lesson_counts: {draft: 1},
              holdout_eval_count: 1, holdout_promoted_count: 0,
              has_pending_evidence: false,
              active_trial: {
                trial_id: "trial-owner-1", status: "active",
                samples_used: 3, max_samples: 10,
                budget_used: 0.25, budget_cap: 1.0
              }
            }
          }
        }));
      }
      return Promise.resolve(__jsonResponse({
        role: "owner",
        plugins: [{plugin_id: "project_spec.trellis", state: "enabled",
                   spec_count: 1, task_count: 1}]
      }));
    };
    await window.__coopPluginsImportUI.reload("proj-owner");
    console.log(JSON.stringify([{
      budget: __read("bootstrap-trial-budget"),
      trial: __read("bootstrap-active-trial-status"),
      samples: __read("bootstrap-trial-samples"),
      observation: __read("bootstrap-observation-count"),
      alertHidden: Boolean(__el("bootstrap-ledger-alert").hidden),
      ingestDisabled: Boolean(__el("btn-bootstrap-ingest").disabled),
      ownerNoteHidden: Boolean(__el("bootstrap-owner-only-note").hidden)
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_NODE_STALE_PROJECT_SCENARIO = r"""
const PLUGINS_OWNER = {
  role: "owner",
  plugins: [{plugin_id: "project_spec.trellis", state: "enabled",
             spec_count: 1, task_count: 1}]
};
(async function () {
  try {
    let resolveA = null;
    let aIssuedResolve = null;
    const aIssued = new Promise(function (resolve) { aIssuedResolve = resolve; });
    global.fetch = function (url) {
      const u = String(url);
      if (u.indexOf("/api/v1/plugins") === 0) {
        return Promise.resolve(__jsonResponse(PLUGINS_OWNER));
      }
      if (u.indexOf("/api/v1/bootstrap/status") === 0) {
        if (u.indexOf("project_id=proj-A") !== -1) {
          return new Promise(function (resolveFetch) {
            resolveA = function (payload) {
              resolveFetch({
                ok: true, status: 200,
                headers: { get: function () { return null; } },
                text: function () { return Promise.resolve(JSON.stringify(payload)); }
              });
            };
            aIssuedResolve();
          });
        }
        return Promise.resolve(__jsonResponse({
          status: "ok",
          bootstrap_eval: {
            schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
            summary: {
              observation_count: 77,
              lesson_counts: {draft: 0},
              holdout_eval_count: 0, holdout_promoted_count: 0,
              has_pending_evidence: false,
              active_trial: {trial_id: "trial-b", status: "active",
                             samples_used: 2, max_samples: 10,
                             budget_used: 0.5, budget_cap: 2.0}
            }
          }
        }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const loadA = window.__coopPluginsImportUI.reload("proj-A");
    await aIssued;
    __el("bootstrap-rollback-trial-id").value = "trial-a";
    __el("bootstrap-rollback-reason").value = "reason-a";
    const loadB = window.__coopPluginsImportUI.reload("proj-B");
    const inputAfterSwitch = __el("bootstrap-rollback-trial-id").value;
    const reasonAfterSwitch = __el("bootstrap-rollback-reason").value;
    await loadB;
    const afterB = {
      observation: __read("bootstrap-observation-count"),
      trial: __read("bootstrap-active-trial-status"),
      samples: __read("bootstrap-trial-samples"),
      budget: __read("bootstrap-trial-budget")
    };
    resolveA({
      status: "ok",
      bootstrap_eval: {
        schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
        summary: {
          observation_count: 999,
          lesson_counts: {draft: 9},
          holdout_eval_count: 9, holdout_promoted_count: 9,
          has_pending_evidence: true,
          active_trial: {trial_id: "trial-a", status: "active",
                         samples_used: 9, max_samples: 10,
                         budget_used: 9.0, budget_cap: 10.0}
        }
      }
    });
    await loadA;
    await new Promise(function (resolve) { setTimeout(resolve, 0); });
    console.log(JSON.stringify([{
      inputAfterSwitch: inputAfterSwitch,
      reasonAfterSwitch: reasonAfterSwitch,
      inputAfterStale: __el("bootstrap-rollback-trial-id").value,
      reasonAfterStale: __el("bootstrap-rollback-reason").value,
      afterB: afterB,
      afterStale: {
        observation: __read("bootstrap-observation-count"),
        trial: __read("bootstrap-active-trial-status"),
        samples: __read("bootstrap-trial-samples"),
        budget: __read("bootstrap-trial-budget")
      }
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""


_NODE_LATE_POST_SCENARIO = r"""
const PLUGINS_OWNER = {
  role: "owner",
  plugins: [{plugin_id: "project_spec.trellis", state: "enabled",
             spec_count: 1, task_count: 1}]
};
const STATUS_A = {
  status: "ok",
  bootstrap_eval: {
    schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
    summary: {
      observation_count: 11, lesson_counts: {draft: 1},
      holdout_eval_count: 1, holdout_promoted_count: 0,
      has_pending_evidence: false,
      active_trial: {trial_id: "trial-a", status: "active",
                     samples_used: 1, max_samples: 10,
                     budget_used: 0.1, budget_cap: 1.0}
    }
  }
};
const STATUS_B = {
  status: "ok",
  bootstrap_eval: {
    schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
    summary: {
      observation_count: 77, lesson_counts: {draft: 2},
      holdout_eval_count: 3, holdout_promoted_count: 1,
      has_pending_evidence: false,
      active_trial: {trial_id: "trial-b", status: "active",
                     samples_used: 2, max_samples: 10,
                     budget_used: 0.5, budget_cap: 2.0}
    }
  }
};
function clickBtn(id) {
  const listeners = __el(id).listeners.click || [];
  for (let j = 0; j < listeners.length; j++) { listeners[j]({}); }
}
function flush() {
  return new Promise(function (resolve) { setTimeout(resolve, 0); });
}
(async function () {
  try {
    const pendingPosts = [];
    global.fetch = function (url, opts) {
      const u = String(url);
      if (u.indexOf("/api/v1/plugins") === 0) {
        return Promise.resolve(__jsonResponse(PLUGINS_OWNER));
      }
      if (u.indexOf("/api/v1/bootstrap/status") === 0) {
        return Promise.resolve(__jsonResponse(
          u.indexOf("project_id=proj-A") !== -1 ? STATUS_A : STATUS_B));
      }
      if (u.indexOf("/api/v1/bootstrap/") === 0) {
        let resolveFetch = null;
        const promise = new Promise(function (resolve) { resolveFetch = resolve; });
        pendingPosts.push({
          url: u,
          body: opts && opts.body ? String(opts.body) : "",
          resolve: function (payload, ok) {
            const success = ok !== false;
            resolveFetch({
              ok: success, status: success ? 200 : 500,
              headers: { get: function () { return null; } },
              text: function () { return Promise.resolve(JSON.stringify(payload)); }
            });
          }
        });
        return promise;
      }
      return Promise.resolve(__jsonResponse({}));
    };

    await window.__coopPluginsImportUI.reload("proj-A");
    __el("bootstrap-rollback-trial-id").value = "trial-a";
    __el("bootstrap-rollback-reason").value = "reason-a";
    clickBtn("btn-bootstrap-l2-rollback");
    const rollbackPost = pendingPosts[pendingPosts.length - 1];
    await window.__coopPluginsImportUI.reload("proj-B");
    const afterSwitchFeedback = __read("bootstrap-feedback");
    const afterSwitchObservation = __read("bootstrap-observation-count");
    rollbackPost.resolve({status: "ok", rolled_back: true});
    await flush();
    const afterLateRollback = {
      feedback: __read("bootstrap-feedback"),
      observation: __read("bootstrap-observation-count"),
      trial: __read("bootstrap-active-trial-status"),
      samples: __read("bootstrap-trial-samples"),
      trialInput: __el("bootstrap-rollback-trial-id").value,
      reasonInput: __el("bootstrap-rollback-reason").value
    };

    await window.__coopPluginsImportUI.reload("proj-A");
    clickBtn("btn-bootstrap-ingest");
    const ingestPost = pendingPosts[pendingPosts.length - 1];
    await window.__coopPluginsImportUI.reload("proj-B");
    ingestPost.resolve({status: "ok", added: 999, skipped_duplicates: 0});
    await flush();
    const afterLateIngest = {
      feedback: __read("bootstrap-feedback"),
      observation: __read("bootstrap-observation-count"),
      trial: __read("bootstrap-active-trial-status"),
      samples: __read("bootstrap-trial-samples")
    };

    await window.__coopPluginsImportUI.reload("proj-A");
    __el("bootstrap-rollback-trial-id").value = "trial-a2";
    clickBtn("btn-bootstrap-l2-rollback");
    const rollbackErrPost = pendingPosts[pendingPosts.length - 1];
    await window.__coopPluginsImportUI.reload("proj-B");
    rollbackErrPost.resolve({error: "boom"}, false);
    await flush();
    const afterLateRollbackError = {
      feedback: __read("bootstrap-feedback"),
      observation: __read("bootstrap-observation-count")
    };

    console.log(JSON.stringify([{
      rollbackUrl: rollbackPost.url,
      rollbackBody: rollbackPost.body,
      ingestUrl: ingestPost.url,
      afterSwitchFeedback: afterSwitchFeedback,
      afterSwitchObservation: afterSwitchObservation,
      afterLateRollback: afterLateRollback,
      afterLateIngest: afterLateIngest,
      afterLateRollbackError: afterLateRollbackError
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""


@unittest.skipUnless(_NODE, "node runtime is required for UI execution tests")
class BootstrapBootstrapUiNodeTests(unittest.TestCase):
    def test_http_500_ledger_corrupt_json_triggers_alert(self):
        results = _run_node_json(
            plugins_ui.get_plugins_and_import_client_js(), _NODE_HTTP500_SCENARIO)
        row = results[0]
        self.assertFalse(row["alertHidden"])
        self.assertIn("ledger_corrupt", row["alert"])
        self.assertEqual(row["observation"], "unknown")

    def test_owner_budget_progress_independent_of_cost_coverage(self):
        results = _run_node_json(
            plugins_ui.get_plugins_and_import_client_js(), _NODE_OWNER_BUDGET_SCENARIO)
        row = results[0]
        self.assertIn("0.25", row["budget"])
        self.assertIn("1.0", row["budget"])
        self.assertIn("USD", row["budget"])
        self.assertIn("cost_coverage=unknown", row["budget"])
        self.assertNotIn("$0", row["budget"])
        self.assertEqual(row["trial"], "active")
        self.assertEqual(row["samples"], "3 / 10")
        self.assertEqual(row["observation"], "4")
        self.assertTrue(row["alertHidden"])
        self.assertFalse(row["ingestDisabled"])
        self.assertTrue(row["ownerNoteHidden"])

    def test_stale_project_response_discarded_and_rollback_inputs_cleared(self):
        results = _run_node_json(
            plugins_ui.get_plugins_and_import_client_js(), _NODE_STALE_PROJECT_SCENARIO)
        row = results[0]
        self.assertEqual(row["inputAfterSwitch"], "")
        self.assertEqual(row["reasonAfterSwitch"], "")
        self.assertEqual(row["inputAfterStale"], "")
        self.assertEqual(row["reasonAfterStale"], "")
        self.assertEqual(row["afterB"]["observation"], "77")
        self.assertEqual(row["afterB"]["samples"], "2 / 10")
        self.assertIn("0.5 / 2.0 USD", row["afterB"]["budget"])
        self.assertEqual(row["afterStale"], row["afterB"])

    def test_late_post_rollback_and_ingest_response_discarded_after_project_switch(self):
        results = _run_node_json(
            plugins_ui.get_plugins_and_import_client_js(), _NODE_LATE_POST_SCENARIO)
        row = results[0]
        self.assertIn("/api/v1/bootstrap/l2-rollback", row["rollbackUrl"])
        self.assertIn("proj-A", row["rollbackBody"])
        self.assertIn("/api/v1/bootstrap/ingest", row["ingestUrl"])
        self.assertEqual(row["afterSwitchFeedback"], "")
        self.assertEqual(row["afterSwitchObservation"], "77")
        late_rollback = row["afterLateRollback"]
        self.assertEqual(late_rollback["feedback"], "")
        self.assertNotIn("trial-a", late_rollback["feedback"])
        self.assertEqual(late_rollback["observation"], "77")
        self.assertEqual(late_rollback["trial"], "active")
        self.assertEqual(late_rollback["samples"], "2 / 10")
        self.assertEqual(late_rollback["trialInput"], "")
        self.assertEqual(late_rollback["reasonInput"], "")
        late_ingest = row["afterLateIngest"]
        self.assertEqual(late_ingest["feedback"], "")
        self.assertNotIn("999", late_ingest["feedback"])
        self.assertEqual(late_ingest["observation"], "77")
        self.assertEqual(late_ingest["samples"], "2 / 10")
        late_error = row["afterLateRollbackError"]
        self.assertEqual(late_error["feedback"], "")
        self.assertNotIn("boom", late_error["feedback"])
        self.assertEqual(late_error["observation"], "77")

    def test_viewer_unknown_cost_and_corrupt_alert_render_safely(self):
        scenario = r"""
const PLUGINS = {
  redacted: true, viewer: true, role: "viewer",
  plugins: [{plugin_id: "project_spec.trellis", state: "enabled",
             spec_count: 4, task_count: 1}],
  cost_summary: {cost_source: "unknown", usage_source: "unknown"},
  pool_quotas: {status: "unknown", pool_count: 0, low_count: 0,
                exhausted_count: 0, redacted: true},
  roster_drift_alerts: {alert_count: 0, has_drift_alert: false, redacted: true}
};
const STATUS_CASES = [
  {status: "ok", redacted: true, bootstrap_eval: {
    schema: "bootstrap-eval-status/1", status: "ok", ledger_corrupt: false,
    observation_count: 3, lesson_counts: {observation: 0, draft: 1},
    holdout_eval_count: 2, promoted_eval_count: 1, has_pending_evidence: true,
    active_trial_status: "active", active_trial_samples_used: 1,
    active_trial_max_samples: 10, cost_coverage_status: "unknown",
    active_trial: {status: "active", samples_used: 1, max_samples: 10,
                   budget_used: 0.25, budget_cap: 1.0}, redacted: true}},
  {status: "ledger_corrupt", redacted: true, bootstrap_eval: {
    schema: "bootstrap-eval-status/1", status: "ledger_corrupt",
    ledger_corrupt: true, redacted: true}}
];
(async function () {
  try {
    const results = [];
    for (let i = 0; i < STATUS_CASES.length; i++) {
      const statusPayload = STATUS_CASES[i];
      global.fetch = function (url) {
        if (String(url).indexOf("/api/v1/bootstrap/status") === 0) {
          return Promise.resolve(__jsonResponse(statusPayload));
        }
        return Promise.resolve(__jsonResponse(PLUGINS));
      };
      await window.__coopPluginsImportUI.reload("proj-demo");
      results.push({
        observation: __read("bootstrap-observation-count"),
        lessons: __read("bootstrap-lesson-counts"),
        holdout: __read("bootstrap-holdout-count"),
        pending: __read("bootstrap-pending-evidence"),
        trial: __read("bootstrap-active-trial-status"),
        samples: __read("bootstrap-trial-samples"),
        budget: __read("bootstrap-trial-budget"),
        alertHidden: Boolean(__el("bootstrap-ledger-alert").hidden),
        alert: __read("bootstrap-ledger-alert"),
        ingestDisabled: Boolean(__el("btn-bootstrap-ingest").disabled),
        rollbackDisabled: Boolean(__el("btn-bootstrap-l2-rollback").disabled),
        ownerNoteHidden: Boolean(__el("bootstrap-owner-only-note").hidden),
        ownerNote: __read("bootstrap-owner-only-note"),
        trellis: __read("trellis-index-preview")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""
        results = _run_node_json(plugins_ui.get_plugins_and_import_client_js(), scenario)
        healthy, corrupt = results
        self.assertEqual(healthy["observation"], "3")
        self.assertIn("draft: 1", healthy["lessons"])
        self.assertEqual(healthy["holdout"], "1 / 2")
        self.assertEqual(healthy["pending"], "true")
        self.assertEqual(healthy["trial"], "active")
        self.assertEqual(healthy["samples"], "1 / 10")
        self.assertIn("unknown", healthy["budget"])
        self.assertNotIn("$0", healthy["budget"])
        self.assertNotIn("0.25", healthy["budget"])
        self.assertNotIn("1.0", healthy["budget"])
        self.assertTrue(healthy["alertHidden"])
        self.assertTrue(healthy["ingestDisabled"])
        self.assertTrue(healthy["rollbackDisabled"])
        self.assertFalse(healthy["ownerNoteHidden"])
        self.assertIn("只读或非 owner", healthy["ownerNote"])
        self.assertIn("redacted", healthy["trellis"])
        self.assertNotIn(".trellis/", healthy["trellis"])
        self.assertFalse(corrupt["alertHidden"])
        self.assertIn("ledger_corrupt", corrupt["alert"])
        self.assertTrue(corrupt["ingestDisabled"])


if __name__ == "__main__":
    unittest.main()
