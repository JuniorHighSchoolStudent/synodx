"""Tests for Trellis dispatch context, bootstrap engine and audit inline hash."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.lifecycle.bootstrap_eval_policy import LESSON_SCHEMA, OBSERVATION_SCHEMA, BootstrapPolicyError, compute_observation_event_id
from synodx.telemetry.bootstrap.bootstrap_optimization_engine import build_hub_bootstrap_job_descriptor, estimate_predispatch_cost_upper_bound, ingest_runtime_observations, mark_bootstrap_evidence_consumed, prepare_dispatch_l2_trial_snapshot, propose_l3_evolution, run_offline_holdout_eval, settle_dispatch_l2_trial_snapshot
from synodx.interfaces.cli import dispatch_command
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.interfaces.cli.dispatch_command import execute_dispatch_subcommand, register_dispatch_subcommand
from synodx.interfaces.governance.dispatch_governance_gate import _prompt_digest_ok, verify_dispatch_governance
from synodx.orchestration.dispatch.dispatch_prompt import compose_prompt, prompt_record
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.orchestration.plan_review.plan_cross_review_engine import finalize_plan_review, freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_r1_review
from synodx.storage.ledgers.store_bootstrap_lessons import bootstrap_ledger_path, get_active_l2_trial, list_lessons, read_bootstrap_ledger, reserve_l2_trial_slot, start_l2_trial, upsert_lesson
from synodx.storage.ledgers.store_semantic_checkpoints import freeze_execution_anchor, record_semantic_checkpoint
from synodx.telemetry.bootstrap.trellis_dispatch_context import TRELLIS_DISPATCH_CONTEXT_SCHEMA, TrellisPackageError, build_trellis_dag_orchestrator, build_trellis_dispatch_context, compute_trellis_complexity_hint, load_trellis_package_snapshot, parse_trellis_work_packages, resolve_trellis_package, validate_trellis_task_id
from tests.test_work_package_governance_gate import (
    _NOW as _AUDIT_NOW,
    _SHA as _gate_sha,
    _WpSlice,
    _write_json as _gate_write_json,
    _write_text as _gate_write_text,
)


def setUpModule():
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule():
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, content) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _write_json_doc(root: Path, rel: str, payload) -> Path:
    return _write(root, rel, json.dumps(payload, ensure_ascii=False))


def _git(root: Path, *args) -> bytes:
    env = {
        **os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    }
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True,
        capture_output=True, env=env).stdout


def _make_trellis_project(root: Path) -> None:
    specs = {
        ".trellis/spec/executor-work-package.md": "# executor\n",
        ".trellis/spec/reviewer-cross-family.md": "# reviewer\n",
        ".trellis/spec/supervisor-process.md": "# supervisor\n",
        ".trellis/spec/wp-decomposition.md": "# decomposition\n",
        ".trellis/spec/common-notes.md": "# common\n",
    }
    for rel, text in specs.items():
        _write(root, rel, text)
    _write(root, ".trellis/tasks/task-1/prd.md", "# PRD\n")
    _write(root, ".trellis/tasks/task-1/implement.jsonl",
           json.dumps({"wp_id": "WP-1"}) + "\n"
           + json.dumps({"wp_id": "WP-2"}) + "\n")
    if not (root / ".git" / "synodx" / "project-config.json").is_file():
        _write_json_doc(root, "coordination/project-config.json", {
            "schema": "project-coop-config/1",
            "project_id": "trellis-demo",
            "enabled_plugins": ["project_spec.trellis"],
        })


class TrellisDispatchContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _make_trellis_project(self.root)

    def _effective(self):
        return load_effective_config(
            self.root,
            global_config_path=self.root / "missing-home" / "user-config.json")

    def test_disabled_noop_and_safe_task_validation(self):
        disabled = build_trellis_dispatch_context(self.root, None)
        self.assertEqual(disabled, {
            "schema": TRELLIS_DISPATCH_CONTEXT_SCHEMA,
            "plugin_state": "disabled", "active": False,
            "material_paths": [], "refs": [], "spec_count": 0,
            "task_info": None, "citation_only": True, "diagnostics": [],
        })
        draining = build_trellis_dispatch_context(
            self.root, {"enabled_plugins": []}, in_flight_attempts=2)
        self.assertEqual(draining["plugin_state"], "draining")
        self.assertFalse(draining["active"])
        for bad in ("../escape", "a/b", "a\\b", "..", ".hidden", "", "a..b",
                    "task\x00id", "task id"):
            with self.subTest(task=bad):
                with self.assertRaises(ValueError) as ctx:
                    validate_trellis_task_id(bad)
                self.assertEqual(str(ctx.exception), "invalid_trellis_task_id")
        self.assertEqual(validate_trellis_task_id("Task-1.ok"), "Task-1.ok")

    def test_enabled_role_projection_and_task_info(self):
        view = self._effective()
        effective = view["effective"]
        executor = build_trellis_dispatch_context(
            self.root, effective, role_kind="executor", trellis_task="task-1")
        self.assertEqual(executor["schema"], TRELLIS_DISPATCH_CONTEXT_SCHEMA)
        self.assertEqual(executor["plugin_state"], "enabled")
        self.assertTrue(executor["active"])
        self.assertIs(executor["citation_only"], True)
        self.assertEqual(executor["spec_count"], 3)
        self.assertEqual(executor["task_info"], {
            "task_id": "task-1", "has_prd": True,
            "has_implement_jsonl": True, "work_package_count": 2,
        })
        paths = executor["material_paths"]
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(len(paths), len(set(paths)))
        self.assertIn(".trellis/tasks/task-1/prd.md", paths)
        self.assertIn(".trellis/tasks/task-1/implement.jsonl", paths)
        self.assertIn(".trellis/spec/common-notes.md", paths)
        self.assertNotIn(".trellis/spec/supervisor-process.md", paths)
        self.assertEqual([ref["path"] for ref in executor["refs"]], paths)
        for ref in executor["refs"]:
            self.assertEqual(set(ref), {"path", "sha256", "size_bytes", "kind"})
            raw = (self.root / ref["path"]).read_bytes()
            self.assertEqual(ref["sha256"], _sha(raw))
            self.assertEqual(ref["size_bytes"], len(raw))
        reviewer = build_trellis_dispatch_context(
            self.root, effective, role_kind="reviewer")
        self.assertEqual(reviewer["spec_count"], 3)
        self.assertFalse(any("executor-work-package" in p
                             for p in reviewer["material_paths"]))
        supervisor = build_trellis_dispatch_context(
            self.root, effective, role_kind="supervisor")
        self.assertEqual(supervisor["spec_count"], 3)
        all_specs = build_trellis_dispatch_context(
            self.root, effective, role_kind="all")
        self.assertEqual(all_specs["spec_count"], 5)
        hint = compute_trellis_complexity_hint(executor)
        self.assertEqual(hint["recommended_min_complexity"], "medium")
        self.assertEqual(hint["work_package_count"], 2)
        simple = compute_trellis_complexity_hint({
            "active": True, "spec_count": 1, "task_info": None})
        self.assertEqual(simple["recommended_min_complexity"], "simple")

    def test_compose_prompt_and_gate_replay_with_commit_anchor(self):
        effective = self._effective()["effective"]
        context = build_trellis_dispatch_context(
            self.root, effective, trellis_task="task-1")
        task_path = _write(self.root, "coordination/requests/s/task.md",
                           "## Exclusive Write Set\n- `a.py`\n")
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            prompt, materials = compose_prompt(
                task_path.read_bytes().decode("utf-8"),
                context["material_paths"])
        finally:
            os.chdir(previous)
        receipt = {
            "prompt": prompt_record(prompt, task_path),
            "materials": materials,
        }
        self.assertTrue(_prompt_digest_ok(task_path, receipt, self.root, None))
        _git(self.root, "init", "-q")
        _git(self.root, "config", "core.autocrlf", "false")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "base")
        head = _git(self.root, "rev-parse", "HEAD").decode().strip()
        self.assertTrue(_prompt_digest_ok(task_path, receipt, self.root, head))
        _write(self.root, ".trellis/spec/executor-work-package.md",
               "# changed on disk only\n")
        self.assertTrue(_prompt_digest_ok(task_path, receipt, self.root, head))


def _write_package_manifest(root: Path, task_id: str, lines, *,
                            suffix: str = "\n") -> None:
    rel = f".trellis/tasks/{task_id}/implement.jsonl"
    if isinstance(lines, bytes):
        _write(root, rel, lines)
        return
    body = "".join(
        (line if isinstance(line, str) else json.dumps(line, ensure_ascii=False))
        + "\n" for line in lines)
    _write(root, rel, body + suffix)


def _package(wp_id, trait="adapter_integration", depends_on=(), write_set=None,
             **extra):
    body = {
        "wp_id": wp_id,
        "task_trait": trait,
        "depends_on": list(depends_on),
        "write_set": list(write_set if write_set is not None else ["a.py"]),
    }
    body.update(extra)
    return body


class TrellisPackageAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _make_trellis_project(self.root)

    def _effective(self):
        return load_effective_config(
            self.root,
            global_config_path=self.root / "missing-home" / "user-config.json")

    def test_manifest_parser_rejects_invalid_shapes_and_graphs(self):
        bad_manifest_cases = {
            "malformed": b"{not json}\n",
            "not_object": b"[]\n",
            "duplicate_key": b'{"wp_id":"WP-1","wp_id":"WP-2","task_trait":"adapter_integration","depends_on":[],"write_set":["a.py"]}\n',
            "duplicate_wp": (json.dumps(_package("WP-1")) + "\n"
                             + json.dumps(_package("WP-1")) + "\n").encode(),
            "missing_trait": json.dumps({
                "wp_id": "WP-1", "depends_on": [], "write_set": ["a.py"]}).encode(),
            "unknown_trait": json.dumps(_package("WP-1", trait="general")).encode(),
            "forbidden_target_role": json.dumps(_package(
                "WP-1", target_role="EXEC-E1")).encode(),
            "forbidden_exec_role": json.dumps(_package(
                "WP-1", exec_role="EXEC-E3")).encode(),
            "forbidden_pool": json.dumps(_package(
                "WP-1", model_pool="pool-a")).encode(),
            "empty_write_set": json.dumps(_package(
                "WP-1", write_set=[])).encode(),
            "duplicate_write_set": json.dumps(_package(
                "WP-1", write_set=["a.py", "a.py"])).encode(),
            "traversal_path": json.dumps(_package(
                "WP-1", write_set=["../escape.py"])).encode(),
            "git_path": json.dumps(_package(
                "WP-1", write_set=[".git/config"])).encode(),
            "blank_wp_id": json.dumps(_package(" ")).encode(),
            "duplicate_depends": json.dumps(_package(
                "WP-1", depends_on=["WP-2", "WP-2"])).encode(),
            "blank_depends": json.dumps(_package(
                "WP-1", depends_on=[""])).encode(),
        }
        for name, raw in bad_manifest_cases.items():
            with self.subTest(case=name):
                with self.assertRaises(TrellisPackageError) as caught:
                    parse_trellis_work_packages(raw)
                self.assertEqual(caught.exception.code, "trellis_manifest_invalid")
                self.assertEqual(str(caught.exception), "trellis_manifest_invalid")
        graph_cases = {
            "unknown_dep": [_package("WP-1", depends_on=["WP-X"])],
            "self_dep": [_package("WP-1", depends_on=["WP-1"])],
            "cycle": [_package("WP-1", depends_on=["WP-2"]),
                      _package("WP-2", depends_on=["WP-1"])],
        }
        for name, packages in graph_cases.items():
            with self.subTest(case=name):
                raw = "\n".join(json.dumps(item) for item in packages).encode()
                with self.assertRaises(TrellisPackageError) as caught:
                    parse_trellis_work_packages(raw)
                self.assertEqual(caught.exception.code, "trellis_dependency_invalid")
        parsed = parse_trellis_work_packages(b"\n".join([
            json.dumps(_package("WP-1", trait="test_scaffold",
                                depends_on=["WP-2"], write_set=["x.py"])).encode(),
            json.dumps(_package("WP-2", trait="core_architecture",
                                write_set=["y.py"])).encode(),
        ]))
        self.assertEqual(parsed["WP-1"]["depends_on"], ["WP-2"])
        self.assertEqual(parsed["WP-1"]["min_exec_rank"], 1)
        self.assertEqual(parsed["WP-2"]["min_exec_rank"], 3)
        with self.assertRaises(TrellisPackageError) as caught:
            resolve_trellis_package({"packages": parsed}, "WP-404")
        self.assertEqual(caught.exception.code, "trellis_package_missing")

    def test_snapshot_binds_exact_manifest_bytes_and_newline_changes(self):
        _write_package_manifest(self.root, "task-1", [
            _package("WP-1", trait="adapter_integration", write_set=["a.py"])])
        effective = self._effective()["effective"]
        context = build_trellis_dispatch_context(
            self.root, effective, trellis_task="task-1")
        snapshot = load_trellis_package_snapshot(
            self.root, effective, "task-1", context=context)
        self.assertEqual(snapshot["task_id"], "task-1")
        self.assertEqual(snapshot["packages"]["WP-1"]["task_trait"],
                         "adapter_integration")
        manifest = self.root / ".trellis/tasks/task-1/implement.jsonl"
        before = manifest.read_bytes()
        manifest.write_bytes(before + b"\n")
        with self.assertRaises(TrellisPackageError) as caught:
            load_trellis_package_snapshot(
                self.root, effective, "task-1", context=context)
        self.assertEqual(caught.exception.code, "trellis_material_mismatch")
        manifest.write_bytes(before)
        rel = ".trellis/tasks/task-1/implement.jsonl"
        bad_materials = [{
            "path": rel, "sha256": "0" * 64, "bytes": len(before)}]
        with self.assertRaises(TrellisPackageError) as caught:
            load_trellis_package_snapshot(
                self.root, effective, "task-1", context=context,
                materials=bad_materials)
        self.assertEqual(caught.exception.code, "trellis_material_mismatch")

    def _dag_fixture(self):
        from tests import test_business_dag_and_parallel_claims as dag
        workflow = dag._workflow()
        roles = dag._roles()
        specs = dag._specs(self.root)
        deps = {stage["id"]: stage["depends_on"]
                for stage in workflow["stages"]}
        lines = [
            _package(sid, trait=trait, depends_on=deps[sid], write_set=[path])
            for sid, trait, path in dag._STAGE_SEEDS
        ]
        _write_package_manifest(self.root, "task-1", lines)
        effective = self._effective()["effective"]
        return dag, workflow, roles, specs, effective

    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_dag_adapter_real_two_stage_wave_and_disk_snapshot(self):
        dag, workflow, roles, specs, effective = self._dag_fixture()
        tracker = dag._StubPoolTracker()
        orch = build_trellis_dag_orchestrator(
            self.root, effective, "task-1", workflow, roles, specs,
            pool_tracker=tracker, global_max_parallel=4)
        self.assertEqual(orch._stages["stage_app"]["min_exec_rank"], 2)
        self.assertEqual(set(orch._stages["stage_app"]["depends_on"]),
                         {"stage_core", "stage_util"})
        _write_package_manifest(self.root, "task-1", [
            _package("stage_app", trait="test_scaffold", depends_on=[],
                     write_set=["src/app.py"]),
            _package("stage_core", trait="core_architecture",
                     write_set=["src/core.py"]),
            _package("stage_util", trait="domain_module",
                     write_set=["src/util.py"]),
        ])
        writes, audits = dag._candidates()
        all_cands = writes + audits
        first = orch.dispatch_ready_wave(all_cands, now_ts=1000)
        self.assertEqual([item["stage_id"] for item in first["dispatched"]],
                         ["stage_core", "stage_util"])
        self.assertEqual(first["deferred"], {"stage_app": "dependency_pending"})
        for item in first["dispatched"]:
            dag._close_stage(self, orch, item, str(self.root))
        later = orch.dispatch_ready_wave(all_cands, now_ts=1040)
        self.assertEqual([item["stage_id"] for item in later["dispatched"]],
                         ["stage_app"])
        dag._close_stage(self, orch, later["dispatched"][0], str(self.root))
        self.assertTrue(orch.is_workflow_complete())
        self.assertEqual(orch._stages["stage_app"]["min_exec_rank"], 2)

    def test_dag_adapter_rejects_conflicts_and_injects_missing_fields(self):
        dag, workflow, roles, specs, effective = self._dag_fixture()
        conflict_workflow = json.loads(json.dumps(workflow))
        conflict_workflow["stages"][2]["depends_on"] = ["stage_core"]
        with self.assertRaises(TrellisPackageError) as caught:
            build_trellis_dag_orchestrator(
                self.root, effective, "task-1", conflict_workflow, roles, specs)
        self.assertEqual(caught.exception.code, "trellis_dependency_invalid")
        bad_trait = json.loads(json.dumps(specs))
        bad_trait["stage_app"]["task_trait"] = "test_scaffold"
        with self.assertRaises(TrellisPackageError) as caught:
            build_trellis_dag_orchestrator(
                self.root, effective, "task-1", workflow, roles, bad_trait)
        self.assertEqual(caught.exception.code, "trellis_dependency_invalid")
        bad_ws = json.loads(json.dumps(specs))
        bad_ws["stage_app"]["write_set"] = ["src/app.py", "src/extra.py"]
        with self.assertRaises(TrellisPackageError) as caught:
            build_trellis_dag_orchestrator(
                self.root, effective, "task-1", workflow, roles, bad_ws)
        self.assertEqual(caught.exception.code, "trellis_write_set_mismatch")
        missing_stage = json.loads(json.dumps(workflow))
        missing_stage["stages"] = missing_stage["stages"][:2]
        with self.assertRaises(TrellisPackageError) as caught:
            build_trellis_dag_orchestrator(
                self.root, effective, "task-1", missing_stage, roles, specs)
        self.assertEqual(caught.exception.code, "trellis_dependency_invalid")
        injected_workflow = json.loads(json.dumps(workflow))
        injected_workflow["stages"][2].pop("depends_on")
        injected_specs = json.loads(json.dumps(specs))
        injected_specs["stage_app"].pop("task_trait")
        orch = build_trellis_dag_orchestrator(
            self.root, effective, "task-1", injected_workflow, roles,
            injected_specs, pool_tracker=dag._StubPoolTracker())
        self.assertEqual(orch._stages["stage_app"]["min_exec_rank"], 2)
        self.assertEqual(set(orch._stages["stage_app"]["depends_on"]),
                         {"stage_core", "stage_util"})


class HubIngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _write_json_doc(self.root, "coordination/project-config.json", {
            "schema": "project-coop-config/1",
            "project_id": self.root.name,
        })

    def _add_semantic_checkpoint(self):
        anchor_data = {
            "anchor_id": "anchor-1", "project_id": "sample",
            "plan_id": "plan-1", "plan_sha256": "a" * 64,
            "base_commit": "b" * 40, "goal_digest": "goal",
            "plan_anchor_digest": "anchor-digest",
            "plan_receipt_digest": "receipt-digest",
            "write_set": ["a.py"],
        }
        anchor = freeze_execution_anchor(self.root, anchor_data)
        record_semantic_checkpoint(self.root, {
            "checkpoint_id": "cp-1", "anchor_id": "anchor-1",
            "execution_anchor_digest": anchor["execution_anchor_digest"],
            "session_id": "session-1", "workspace_head": "head-1",
            "verified_at": 1000, "satisfied_criteria": [],
            "open_gaps": ["target drift"], "open_findings": [],
            "failed_fingerprints": ["fp-1"],
            "next_recommended_action": None,
            "roster_utilization": {}, "supersedes_checkpoint_id": None,
        })

    def test_three_source_idempotent_ingest_and_hub_digest_guard(self):
        empty = build_hub_bootstrap_job_descriptor(self.root, now_ts=100)
        self.assertFalse(empty["should_run"])
        self.assertEqual(empty["reason"], "no_new_evidence")
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="EXEC-E2",
            ok=False, semantic_state="semantic_error", error_code="failed",
            timed_out=True, dispatch_id="dsp-1", attempt_index=1,
            now_ts=1000, cost_estimate={"cost_source": "pricing_table",
                                       "cost_usd": 0.5})
        self._add_semantic_checkpoint()
        first = ingest_runtime_observations(self.root, now_ts=100)
        self.assertGreaterEqual(first["added"], 2)
        self.assertIsNotNone(first["ingested_evidence_digest"])
        digest_one = first["ingested_evidence_digest"]
        observations = read_bootstrap_ledger(self.root)["observations"]
        self.assertTrue(any(item["source_kind"] == "dispatch_telemetry"
                            for item in observations))
        self.assertTrue(any(item["source_kind"] == "semantic_checkpoint"
                            for item in observations))
        for item in observations:
            self.assertEqual(item["schema"], OBSERVATION_SCHEMA)
            self.assertIs(item["citation_only"], True)
            self.assertEqual(item["event_id"], compute_observation_event_id(
                item["source_kind"], item["source_record_id"],
                item["failed_fingerprint"]))
        pending = build_hub_bootstrap_job_descriptor(self.root, now_ts=101)
        self.assertTrue(pending["should_run"])
        self.assertEqual(pending["reason"], "pending_new_evidence")
        duplicate = ingest_runtime_observations(self.root, now_ts=102)
        self.assertEqual(duplicate["added"], 0)
        self.assertEqual(duplicate["ingested_evidence_digest"], digest_one)
        consumed = mark_bootstrap_evidence_consumed(self.root, digest_one, now_ts=103)
        self.assertEqual(consumed["consumed_evidence_digest"], digest_one)
        idle = build_hub_bootstrap_job_descriptor(self.root, now_ts=104)
        self.assertFalse(idle["should_run"])
        self.assertEqual(idle["reason"], "no_new_evidence")
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="EXEC-E2",
            ok=True, duration_ms=60000, dispatch_id="dsp-slow",
            attempt_index=1, now_ts=2000)
        third = ingest_runtime_observations(self.root, now_ts=105)
        self.assertGreaterEqual(third["added"], 1)
        self.assertNotEqual(third["ingested_evidence_digest"], digest_one)
        resumed = build_hub_bootstrap_job_descriptor(self.root, now_ts=106)
        self.assertTrue(resumed["should_run"])

    def test_b05_trace_pagination_ingests_spans_beyond_page_limit(self):
        calls = []

        def fake_timeline(project_root, *, project_id, cursor=None):
            calls.append(cursor)
            if cursor is None:
                return {
                    "spans": [
                        {"span_id": f"span-{index}", "status": "ok",
                         "duration_ms": 5} for index in range(50)],
                    "pagination": {"next_cursor": "cursor-1"},
                }
            if cursor == "cursor-1":
                return {
                    "spans": [{
                        "span_id": "span-51", "status": "ok",
                        "duration_ms": 60000,
                    }],
                    "pagination": {"next_cursor": None},
                }
            raise AssertionError(f"unexpected cursor {cursor}")

        with mock.patch(
                "synodx.telemetry.bootstrap.bootstrap_optimization_engine.build_trace_timeline",
                side_effect=fake_timeline):
            result = ingest_runtime_observations(self.root, now_ts=200)
        self.assertEqual(calls, [None, "cursor-1"])
        self.assertGreaterEqual(result["added"], 1)
        self.assertTrue(result["ingested_evidence_digest_updated"])
        observations = read_bootstrap_ledger(self.root)["observations"]
        self.assertTrue(any(
            item["source_kind"] == "trace_span"
            and item["source_record_id"] == "span-51"
            for item in observations))
        self.assertIsNotNone(result["ingested_evidence_digest"])

    def test_int05_ingest_creates_draft_lessons_and_keeps_higher_state(self):
        def record_failure(dispatch_id):
            record_dispatch_telemetry(
                self.root, pool="pool-a", model="model-a", role="EXEC-E2",
                ok=False, semantic_state="semantic_error",
                error_code="failed", dispatch_id=dispatch_id,
                attempt_index=1, now_ts=1000)

        record_failure("dsp-int-1")
        first = ingest_runtime_observations(self.root, now_ts=100)
        self.assertGreaterEqual(first["bootstrap_lessons_upserted"], 1)
        lessons = list_lessons(self.root)
        self.assertTrue(lessons)
        for lesson in lessons:
            self.assertEqual(lesson["state"], "draft")
            self.assertIs(lesson["citation_only"], True)
            self.assertTrue(lesson["evidence_event_ids"])
        promoted = dict(lessons[0])
        promoted["state"] = "verified"
        upsert_lesson(self.root, promoted, now_ts=101)
        record_failure("dsp-int-2")
        second = ingest_runtime_observations(self.root, now_ts=102)
        self.assertGreaterEqual(second["added"], 1)
        preserved = list_lessons(self.root, state="verified")
        self.assertEqual([item["lesson_id"] for item in preserved],
                         [lessons[0]["lesson_id"]])
        self.assertTrue(preserved[0]["citation_only"])


class HoldoutEvalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.eval_dir = self.root / "eval"
        self.eval_dir.mkdir()

    def _seed_ledger(self, improver_receipt_sha256=""):
        evidence_id = compute_observation_event_id("verify", "rec-1", "fp-1")
        upsert_lesson(self.root, {
            "schema": LESSON_SCHEMA, "lesson_id": "lesson-1",
            "title": "lesson", "level": "L1", "state": "draft",
            "summary": "summary", "evidence_event_ids": [evidence_id],
            "candidate_version": "cand-v1", "improver_family": "family-a",
            "improver_receipt_sha256": improver_receipt_sha256,
            "created_at": "t0", "updated_at": "t0",
        }, now_ts=10)

    def _fixture(self, name="a", *, lesson_id="lesson-1",
                 candidate_version="cand-v1", improver_family="family-a",
                 evaluator_family="family-b"):
        base = self.eval_dir / name
        base.mkdir(parents=True, exist_ok=True)
        candidate_artifact = {
            "lesson_id": lesson_id, "candidate_version": candidate_version,
            "baseline_version": "base-v1", "scorer_version": "scorer-v1",
            "runtime_env_version": "env-v1",
        }
        cand_path = base / "candidate.json"
        cand_bytes = json.dumps(candidate_artifact, sort_keys=True).encode("utf-8")
        cand_path.write_bytes(cand_bytes)
        cand_digest = _sha(cand_bytes)
        holdout_path = base / "holdout.txt"
        holdout_bytes = f"holdout {name}\n".encode("utf-8")
        holdout_path.write_bytes(holdout_bytes)
        holdout_digest = _sha(holdout_bytes)
        result_artifact = {
            "lesson_id": lesson_id, "candidate_version": candidate_version,
            "baseline_version": "base-v1", "scorer_version": "scorer-v1",
            "runtime_env_version": "env-v1",
            "holdout_digest": holdout_digest, "candidate_digest": cand_digest,
            "sample_count": 10, "trial_count": 2,
            "baseline_metrics": {"pass_rate": 0.7, "effective_cost_usd": 1.0},
            "candidate_metrics": {"pass_rate": 0.8, "effective_cost_usd": 0.9},
            "quality_regressions": 0, "claim_cost_improvement": False,
        }
        result_path = base / "result.json"
        result_bytes = json.dumps(result_artifact, sort_keys=True).encode("utf-8")
        result_path.write_bytes(result_bytes)
        result_digest = _sha(result_bytes)
        improver_receipt = {
            "schema": "dispatch-receipt/1", "status": "dispatched",
            "execution": {"exit_code": 0, "semantic_state": "ok",
                          "executed_seat": {"family": improver_family}},
            "output": {"sha256": cand_digest},
        }
        improver_path = base / "improver.json"
        improver_path.write_text(
            json.dumps(improver_receipt, sort_keys=True), encoding="utf-8")
        evaluator_receipt = {
            "schema": "dispatch-receipt/1", "status": "dispatched",
            "execution": {"exit_code": 0, "semantic_state": "ok",
                          "executed_seat": {"family": evaluator_family}},
            "output": {"sha256": result_digest},
            "materials": [{"path": "holdout.txt", "sha256": holdout_digest},
                          {"path": "candidate.json", "sha256": cand_digest}],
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
            "candidate_digest": cand_digest,
            "holdout_digest": holdout_digest,
            "result_digest": result_digest,
            "improver_receipt": improver_receipt,
            "evaluator_receipt": evaluator_receipt,
        }

    def _run(self, fixture, **overrides):
        kwargs = {
            "lesson_id": fixture["lesson_id"],
            "improver_receipt_path": fixture["improver_receipt_path"],
            "candidate_artifact_path": fixture["candidate_artifact_path"],
            "evaluator_receipt_path": fixture["evaluator_receipt_path"],
            "holdout_artifact_path": fixture["holdout_artifact_path"],
            "result_artifact_path": fixture["result_artifact_path"],
            "now_ts": 20,
        }
        kwargs.update(overrides)
        return run_offline_holdout_eval(self.root, **kwargs)

    def _rewrite_json(self, path, payload):
        Path(path).write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def _assert_error(self, code, fixture, **overrides):
        with self.assertRaises(BootstrapPolicyError) as ctx:
            self._run(fixture, **overrides)
        self.assertEqual(ctx.exception.code, code)

    def test_valid_four_party_chain_promotes_lesson(self):
        fixture = self._fixture()
        self._seed_ledger(_sha(
            Path(fixture["improver_receipt_path"]).read_bytes()))
        result = self._run(fixture)
        self.assertTrue(result["promoted"])
        self.assertEqual(result["improver_family"], "family-a")
        self.assertEqual(result["evaluator_family"], "family-b")
        self.assertTrue(result["lesson_promoted"])
        self.assertEqual(result["lesson_state"], "verified")
        lessons = list_lessons(self.root, state="verified")
        self.assertEqual([item["lesson_id"] for item in lessons], ["lesson-1"])

    def test_self_review_and_receipt_mismatch_rejected(self):
        self._seed_ledger()
        same = self._fixture("same", evaluator_family="family-a")
        self._assert_error("eval_self_review_forbidden", same)
        unrelated = self._fixture("unrelated")
        receipt = json.loads(json.dumps(unrelated["improver_receipt"]))
        receipt["output"]["sha256"] = _sha(b"other-output")
        self._rewrite_json(unrelated["improver_receipt_path"], receipt)
        self._assert_error(
            "improver_output_candidate_mismatch", unrelated)
        bad_eval = self._fixture("bad-eval")
        eval_receipt = json.loads(json.dumps(bad_eval["evaluator_receipt"]))
        eval_receipt["output"]["sha256"] = _sha(b"other-result")
        self._rewrite_json(bad_eval["evaluator_receipt_path"], eval_receipt)
        self._assert_error("evaluator_output_result_mismatch", bad_eval)

    def test_candidate_identity_and_materials_rejected(self):
        self._seed_ledger()
        lesson_bad = self._fixture("lesson-bad", lesson_id="lesson-1")
        artifact = json.loads(Path(lesson_bad["candidate_artifact_path"]).read_text())
        artifact["lesson_id"] = "lesson-other"
        cand_bytes = json.dumps(artifact, sort_keys=True).encode("utf-8")
        Path(lesson_bad["candidate_artifact_path"]).write_bytes(cand_bytes)
        self._rewrite_json(lesson_bad["improver_receipt_path"], {
            **lesson_bad["improver_receipt"],
            "output": {"sha256": _sha(cand_bytes)}})
        self._assert_error("candidate_lesson_mismatch", lesson_bad)
        version_bad = self._fixture("version-bad")
        result = json.loads(Path(version_bad["result_artifact_path"]).read_text())
        result["candidate_version"] = "cand-v2"
        result_bytes = json.dumps(result, sort_keys=True).encode("utf-8")
        Path(version_bad["result_artifact_path"]).write_bytes(result_bytes)
        self._rewrite_json(version_bad["evaluator_receipt_path"], {
            **version_bad["evaluator_receipt"],
            "output": {"sha256": _sha(result_bytes)}})
        self._assert_error("candidate_version_mismatch", version_bad)
        for label, drop in (("no-holdout", "holdout_digest"),
                            ("no-candidate", "candidate_digest")):
            fixture = self._fixture(label)
            receipt = json.loads(json.dumps(fixture["evaluator_receipt"]))
            receipt["materials"] = [
                item for item in receipt["materials"]
                if item.get("sha256") != fixture[drop]]
            self._rewrite_json(fixture["evaluator_receipt_path"], receipt)
            self._assert_error("holdout_materials_unbound"
                               if drop == "holdout_digest"
                               else "candidate_materials_unbound", fixture)

    def test_improver_receipt_reuse_across_lessons_rejected(self):
        first = self._fixture("reuse-first")
        self._seed_ledger(_sha(
            Path(first["improver_receipt_path"]).read_bytes()))
        self._run(first)
        second = self._fixture("reuse-second", lesson_id="lesson-2")
        shared = Path(second["improver_receipt_path"])
        shared.write_bytes(Path(first["improver_receipt_path"]).read_bytes())
        self._assert_error(
            "improver_receipt_reused_across_lessons", second)

    def _bind_draft_candidate(self, lesson_id, receipt_sha):
        from synodx.storage.ledgers import store_bootstrap_lessons as store
        bind = getattr(store, "bind_lesson_candidate", None)
        if bind is not None:
            bind(self.root, lesson_id, candidate_version="cand-v1",
                 improver_family="family-a",
                 improver_receipt_sha256=receipt_sha, now_ts=1002)
            return
        ledger = read_bootstrap_ledger(self.root)
        lesson = ledger["lessons"][lesson_id]
        lesson["candidate_version"] = "cand-v1"
        lesson["improver_family"] = "family-a"
        lesson["improver_receipt_sha256"] = receipt_sha
        bootstrap_ledger_path(self.root).write_text(
            json.dumps(ledger, ensure_ascii=False), encoding="utf-8")

    def test_r2_continuous_ingest_to_auto_draft_to_holdout_promotion(self):
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="EXEC-E2",
            ok=False, semantic_state="semantic_error", error_code="failed",
            dispatch_id="dsp-r2-continuous", attempt_index=1, now_ts=1000)
        ingested = ingest_runtime_observations(self.root, now_ts=1001)
        self.assertGreaterEqual(ingested["bootstrap_lessons_upserted"], 1)
        drafts = list_lessons(self.root, state="draft")
        self.assertTrue(drafts)
        draft = next(item for item in drafts if item["level"] == "L0")
        lesson_id = draft["lesson_id"]
        self.assertEqual(draft["candidate_version"], "")
        fixture = self._fixture(
            "continuous", lesson_id=lesson_id,
            candidate_version="cand-v1", improver_family="family-a")
        receipt_sha = _sha(
            Path(fixture["improver_receipt_path"]).read_bytes())
        self._bind_draft_candidate(lesson_id, receipt_sha)
        result = self._run(fixture, now_ts=1002)
        self.assertTrue(result["promoted"])
        self.assertTrue(result["lesson_promoted"])
        self.assertEqual(result["lesson_state"], "verified")
        lesson = read_bootstrap_ledger(self.root)["lessons"][lesson_id]
        self.assertEqual(lesson["state"], "verified")
        self.assertEqual(lesson["candidate_version"], "cand-v1")
        self.assertEqual(lesson["improver_receipt_sha256"], receipt_sha)


def _trial_spec(**overrides):
    spec = {
        "trial_id": "trial-1",
        "candidate_params": {"pool_usage_weights": {"pool-a": 1.5}},
        "budget_cap": 1.0,
        "max_cost_per_sample": 0.4,
        "max_tokens_per_sample": 1000,
        "max_samples": 10,
        "ttl_seconds": 3600,
        "stop_on_regression": True,
        "baseline_snapshot": {"pool_usage_weights": {"pool-a": 1.0}},
    }
    spec.update(overrides)
    return spec


class L2TrialAndCostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_view = load_effective_config(
            self.root,
            global_config_path=self.root / "missing-home" / "user-config.json")
        self.candidates = [
            {"pool": "pool-a", "model_id": "model-a", "available": True}]

    def _pricing(self, rate=2.0):
        return {"model_pricing_table": {
            "pool-a:model-a": {
                "input_per_1m_usd": rate / 2.0,
                "output_per_1m_usd": rate,
            },
        }}

    def test_estimate_unknown_exceeds_and_free_bounds(self):
        trial = {"max_cost_per_sample": 0.4, "max_tokens_per_sample": 1000}
        unknown = estimate_predispatch_cost_upper_bound(
            {}, trial, candidate_models=self.candidates)
        self.assertEqual(unknown, {
            "known": False, "reason": "unknown_predispatch_cost_upper_bound",
            "computed_upper_bound": None, "reserved_cost": None,
        })
        unknown_marked = estimate_predispatch_cost_upper_bound(
            {}, trial, pricing_table=self._pricing(),
            candidate_models=[{**self.candidates[0], "cost_source": "unknown"}])
        self.assertFalse(unknown_marked["known"])
        known = estimate_predispatch_cost_upper_bound(
            {}, {"max_cost_per_sample": 3.0, "max_tokens_per_sample": 1_000_000},
            pricing_table=self._pricing(2.0),
            candidate_models=self.candidates,
            executor_enforces_token_cap=True)
        self.assertTrue(known["known"])
        self.assertIs(known["exceeds_sample_cap"], False)
        self.assertEqual(known["computed_upper_bound"], 3.0)
        self.assertEqual(known["reserved_cost"], 3.0)
        self.assertEqual(known["output_tokens_cap"], 1_000_000)
        free = estimate_predispatch_cost_upper_bound(
            {}, {"max_cost_per_sample": 0.3, "max_tokens_per_sample": 1000},
            pricing_table={"model_pricing_table": {
                "pool-a:model-a": {"input_per_1m_usd": 0.0,
                                   "output_per_1m_usd": 0.0}}},
            candidate_models=self.candidates)
        self.assertTrue(free["known"])
        self.assertEqual(free["computed_upper_bound"], 0.0)
        self.assertEqual(free["reserved_cost"], 0.3)
        exceeds = estimate_predispatch_cost_upper_bound(
            {}, {"max_cost_per_sample": 2.0, "max_tokens_per_sample": 1_000_000},
            pricing_table=self._pricing(2.0),
            candidate_models=self.candidates,
            executor_enforces_token_cap=True)
        self.assertTrue(exceeds["exceeds_sample_cap"])
        self.assertEqual(exceeds["reason"], "predispatch_cost_exceeds_sample_cap")
        self.assertIsNone(exceeds["reserved_cost"])
        for bad in ({"max_cost_per_sample": 0, "max_tokens_per_sample": 10},
                    {"max_cost_per_sample": 0.4, "max_tokens_per_sample": 0}):
            with self.assertRaises(BootstrapPolicyError):
                estimate_predispatch_cost_upper_bound(
                    {}, bad, candidate_models=self.candidates)

    def test_prepare_unknown_cost_and_known_apply_settle(self):
        start_l2_trial(self.root, _trial_spec(
            max_cost_per_sample=0.5, max_tokens_per_sample=100000,
            budget_cap=1.0), now_ts=100)
        skipped = prepare_dispatch_l2_trial_snapshot(
            self.root, self.config_view, candidate_models=self.candidates,
            now_ts=101)
        self.assertFalse(skipped["applied"])
        self.assertEqual(skipped["status"], "skipped_unknown_cost_upper_bound")
        self.assertIs(skipped["config_view"], self.config_view)
        trial = get_active_l2_trial(self.root)
        self.assertEqual(trial["reserved_samples"], 0)
        applied = prepare_dispatch_l2_trial_snapshot(
            self.root, self.config_view, pricing_table=self._pricing(2.0),
            candidate_models=self.candidates, now_ts=102,
            executor_enforces_token_cap=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["reserved_cost"], 0.5)
        self.assertIsNotNone(applied["reservation_id"])
        self.assertEqual(
            applied["config_view"]["selection_policy"]["pool_usage_weights"],
            {"pool-a": 1.5})
        self.assertEqual(applied["effective"]["pool_usage_weights"],
                         {"pool-a": 1.5})
        settled = settle_dispatch_l2_trial_snapshot(
            self.root, applied, actual_cost=None, now_ts=103)
        self.assertIsNotNone(settled)
        self.assertEqual(settled["cost_accounting"], "conservative_upper_bound")
        self.assertEqual(settled["charged_cost"], 0.5)
        self.assertEqual(settled["budget_used"], 0.5)
        self.assertIsNone(settle_dispatch_l2_trial_snapshot(
            self.root, applied, actual_cost=0.1, now_ts=104))
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-1"]
        self.assertEqual(ledger_trial["samples_used"], 1)
        self.assertEqual(ledger_trial["budget_used"], 0.5)
        self.assertEqual(ledger_trial["reserved_samples"], 0)

    def test_int07_oversized_prompt_skips_l2_trial_and_falls_back_to_baseline(self):
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-oversized", budget_cap=1.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=100),
            now_ts=100)
        estimate = estimate_predispatch_cost_upper_bound(
            {}, {"max_cost_per_sample": 0.4, "max_tokens_per_sample": 100},
            pricing_table=self._pricing(2.0), candidate_models=self.candidates,
            prompt_bytes=1000, executor_enforces_token_cap=True)
        self.assertEqual(estimate, {
            "known": True, "exceeds_token_cap": True,
            "reason": "prompt_exceeds_max_tokens_per_sample",
            "computed_upper_bound": None, "reserved_cost": None,
        })
        skipped = prepare_dispatch_l2_trial_snapshot(
            self.root, self.config_view, pricing_table=self._pricing(2.0),
            candidate_models=self.candidates, now_ts=101,
            prompt_bytes=1000, executor_enforces_token_cap=True)
        self.assertFalse(skipped["applied"])
        self.assertEqual(skipped["status"], "skipped_prompt_exceeds_token_cap")
        self.assertEqual(skipped["reason"],
                         "prompt_exceeds_max_tokens_per_sample")
        self.assertIs(skipped["config_view"], self.config_view)
        trial = read_bootstrap_ledger(self.root)["trials"]["trial-oversized"]
        self.assertEqual(trial["reserved_samples"], 0)
        self.assertEqual(trial["reserved_budget"], 0.0)
        self.assertEqual(trial["samples_used"], 0)
        self.assertEqual(trial["budget_used"], 0.0)

    def test_int07_r4_03_input_plus_output_worst_cost_never_exceeds_budget_cap(self):
        trial_spec = {"max_cost_per_sample": 0.004,
                      "max_tokens_per_sample": 500}
        pricing = {"model_pricing_table": {"pool-a:model-a": {
            "input_per_1m_usd": 8.0, "output_per_1m_usd": 8.0}}}
        estimate = estimate_predispatch_cost_upper_bound(
            {}, trial_spec, pricing_table=pricing,
            candidate_models=self.candidates, prompt_bytes=100,
            executor_enforces_token_cap=True)
        self.assertTrue(estimate["known"])
        self.assertIs(estimate["exceeds_sample_cap"], False)
        self.assertEqual(estimate["output_tokens_cap"], 400)
        self.assertAlmostEqual(estimate["computed_upper_bound"], 0.004,
                               places=8)
        self.assertLessEqual(estimate["computed_upper_bound"], 0.004)
        self.assertLessEqual(estimate["reserved_cost"], 0.004)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-r4-03", budget_cap=0.004,
            max_cost_per_sample=0.004, max_tokens_per_sample=500), now_ts=100)
        applied = prepare_dispatch_l2_trial_snapshot(
            self.root, self.config_view, pricing_table=pricing,
            candidate_models=self.candidates, now_ts=101, prompt_bytes=100,
            executor_enforces_token_cap=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["output_tokens_cap"], 400)
        self.assertEqual(applied["receipt_info"]["output_tokens_cap"], 400)
        self.assertLessEqual(applied["reserved_cost"], 0.004)
        actual_cost = (100 + 400) / 1_000_000.0 * 8.0
        settled = settle_dispatch_l2_trial_snapshot(
            self.root, applied, actual_cost=actual_cost, now_ts=102)
        self.assertIsNotNone(settled)
        self.assertLessEqual(settled["charged_cost"], 0.004)
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-r4-03"]
        self.assertLessEqual(ledger_trial["budget_used"], 0.004)
        self.assertAlmostEqual(ledger_trial["budget_used"], 0.004, places=8)

    def test_concurrent_tight_budget_reservation_only_within_budget(self):
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-tight", budget_cap=0.5,
            max_cost_per_sample=0.4, max_tokens_per_sample=100000),
            now_ts=100)
        count = 6
        barrier = threading.Barrier(count)
        outcomes, errors, guard = [], [], threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=10)
                result = prepare_dispatch_l2_trial_snapshot(
                    self.root, self.config_view,
                    pricing_table=self._pricing(2.0),
                    candidate_models=self.candidates, now_ts=101,
                    executor_enforces_token_cap=True)
                with guard:
                    outcomes.append(result)
            except BaseException as error:  # pragma: no cover
                with guard:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        accepted = [item for item in outcomes if item["applied"]]
        rejected = [item for item in outcomes if not item["applied"]]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), count - 1)
        for item in rejected:
            self.assertEqual(item["status"], "skipped_reservation_rejected")
            self.assertIs(item["config_view"], self.config_view)
        trial = read_bootstrap_ledger(self.root)["trials"]["trial-tight"]
        self.assertEqual(trial["reserved_samples"], 1)
        self.assertEqual(trial["reserved_budget"], 0.4)
        self.assertLessEqual(trial["reserved_budget"], trial["budget_cap"])

    def test_corrupt_ledger_fails_closed(self):
        path = bootstrap_ledger_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bad json", encoding="utf-8")
        result = prepare_dispatch_l2_trial_snapshot(
            self.root, self.config_view, candidate_models=self.candidates)
        self.assertFalse(result["applied"])
        self.assertEqual(result["status"], "skipped_ledger_corrupt")
        self.assertIs(result["config_view"], self.config_view)

    def test_b01_credit_multiplier_is_not_usd_and_paid_price_not_zeroed(self):
        trial = {"max_cost_per_sample": 0.5, "max_tokens_per_sample": 100000}
        paid = {"model_pricing_table": {"pool-a:model-a": {
            "input_per_1m_usd": 1.0, "output_per_1m_usd": 3.0}}}
        zero_credit = [{**self.candidates[0], "credit_multiplier": 0.0,
                        "cost_source": "config_model"}]
        bounded = estimate_predispatch_cost_upper_bound(
            {}, trial, pricing_table=paid, candidate_models=zero_credit,
            executor_enforces_token_cap=True)
        self.assertTrue(bounded["known"])
        self.assertEqual(bounded["computed_upper_bound"], 0.4)
        self.assertEqual(bounded["reserved_cost"], 0.5)
        unknown = estimate_predispatch_cost_upper_bound(
            {}, trial, candidate_models=zero_credit)
        self.assertEqual(unknown, {
            "known": False,
            "reason": "unknown_predispatch_cost_upper_bound",
            "computed_upper_bound": None,
            "reserved_cost": None,
        })
        reasoning = estimate_predispatch_cost_upper_bound(
            {}, {"max_cost_per_sample": 0.6, "max_tokens_per_sample": 100000},
            pricing_table={"model_pricing_table": {"pool-a:model-a": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0,
                "reasoning_per_1m_usd": 5.0}}},
            candidate_models=self.candidates,
            executor_enforces_token_cap=True)
        self.assertTrue(reasoning["known"])
        self.assertEqual(reasoning["computed_upper_bound"], 0.6)
        self.assertEqual(reasoning["reserved_cost"], 0.6)
        explicit_free = estimate_predispatch_cost_upper_bound(
            {}, trial, candidate_models=[{
                **self.candidates[0], "cost_usd": 0.0,
                "cost_source": "explicit_free"}])
        self.assertTrue(explicit_free["known"])
        self.assertEqual(explicit_free["computed_upper_bound"], 0.0)
        mixed = estimate_predispatch_cost_upper_bound(
            {}, trial, pricing_table=paid,
            candidate_models=[*self.candidates, {
                "pool": "pool-b", "model_id": "model-b", "available": True}])
        self.assertFalse(mixed["known"])
        self.assertEqual(mixed["reason"],
                         "unknown_predispatch_cost_upper_bound")

    def test_b03_prepare_validates_probe_budget_and_policy_before_reserve(self):
        with self.assertRaises(BootstrapPolicyError) as ctx:
            start_l2_trial(self.root, _trial_spec(
                trial_id="trial-bad-probe",
                candidate_params={"probe_budget_per_dispatch": -1},
                max_cost_per_sample=0.5, max_tokens_per_sample=100000),
                now_ts=100)
        self.assertEqual(ctx.exception.code, "invalid_l2_param_value")
        self.assertNotIn(
            "trial-bad-probe", read_bootstrap_ledger(self.root)["trials"])
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-policy-fail",
            max_cost_per_sample=0.5, max_tokens_per_sample=100000),
            now_ts=103)
        with mock.patch(
                "synodx.telemetry.bootstrap.bootstrap_optimization_engine."
                "build_selection_policy_from_effective_config",
                side_effect=ValueError("broken")):
            failed = prepare_dispatch_l2_trial_snapshot(
                self.root, self.config_view, pricing_table=self._pricing(2.0),
                candidate_models=self.candidates, now_ts=104)
        self.assertFalse(failed["applied"])
        self.assertEqual(failed["status"], "skipped_invalid_effective_config")
        self.assertIs(failed["config_view"], self.config_view)
        trial = read_bootstrap_ledger(self.root)["trials"]["trial-policy-fail"]
        self.assertEqual(trial["reserved_samples"], 0)
        self.assertEqual(trial["reserved_budget"], 0.0)


class L3EvolutionGateTests(unittest.TestCase):
    def setUp(self):
        from synodx.orchestration.plan_review.plan_cross_review_engine import submit_r2_cross_review

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ledger = self.root / "plan-ledger.json"
        self.receipt = self.root / "plan-receipt.json"
        self.plan_id = "plan-l3"
        self.plan_sha = "c" * 64
        self.base = "d" * 40
        freeze_plan_candidate(
            self.ledger, plan_id=self.plan_id, plan_sha256=self.plan_sha,
            base_commit=self.base, goal_digest="goal",
            acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=[], non_goals=[], write_set=[
                "synodx/a.py", "synodx/b.py"],
            review_scope="major", cross_review_mode="always",
            project_root=self.root, now_ts=100)
        start_blind_round1(self.ledger, plan_id=self.plan_id, now_ts=101)
        for seat, family in (("REVIEW-1", "fam-1"), ("SUP-1", "fam-2")):
            submit_r1_review(self.ledger, plan_id=self.plan_id, submission={
                "seat": seat, "origin_family": family,
                "actor_id": f"actor-{seat}", "capability_tier": "tier_s1",
                "plan_sha256": self.plan_sha, "verdict": "PASS",
                "findings": [],
            }, now_ts=102)
        sealed = seal_r1_and_start_r2(self.ledger, plan_id=self.plan_id, now_ts=103)
        self.assertTrue(sealed["r2_triggered"])
        for seat, family in (("REVIEW-1", "fam-1"), ("SUP-1", "fam-2")):
            submit_r2_cross_review(self.ledger, plan_id=self.plan_id, submission={
                "seat": seat, "origin_family": family,
                "actor_id": f"actor-{seat}", "capability_tier": "tier_s1",
                "plan_sha256": self.plan_sha,
                "r1_bundle_sha256": sealed["r1_bundle_sha256"],
                "verdict": "PASS", "cross_examinations": [], "new_findings": [],
            }, now_ts=104)
        result = finalize_plan_review(
            self.ledger, plan_id=self.plan_id,
            receipt_path=self.receipt, now_ts=105)
        self.assertEqual(result["state"], "approved")

    def _propose(self, target_paths):
        return propose_l3_evolution(
            self.root, target_paths=target_paths,
            approval_receipt_path=self.receipt, ledger_path=self.ledger,
            expected_plan_id=self.plan_id,
            expected_plan_sha256=self.plan_sha,
            expected_base_commit=self.base)

    def test_approved_write_set_subset_and_outside_rejection(self):
        allowed = self._propose([
            "synodx/a.py", "./synodx/a.py",
            "synodx\\b.py"])
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["code"], "ok")
        self.assertEqual(allowed["target_paths"],
                         ["synodx/a.py", "synodx/b.py"])
        outside = self._propose(["synodx/a.py", "../escape.py"])
        self.assertFalse(outside["allowed"])
        self.assertEqual(outside["code"],
                         "l3_target_outside_approved_write_set")
        self.assertEqual(outside["outside_paths"], ["../escape.py"])
        empty = self._propose([])
        self.assertFalse(empty["allowed"])
        self.assertEqual(empty["code"], "l3_target_paths_empty")
        bad_digest = propose_l3_evolution(
            self.root, target_paths=["synodx/a.py"],
            approval_receipt_path=self.receipt, ledger_path=self.ledger,
            expected_plan_id=self.plan_id, expected_plan_sha256="e" * 64,
            expected_base_commit=self.base)
        self.assertFalse(bad_digest["allowed"])

    def test_rejects_legacy_no_r2_approval(self):
        leg_ledger = self.root / "legacy-no-r2-ledger.json"
        leg_receipt = self.root / "legacy-no-r2-receipt.json"
        freeze_plan_candidate(
            leg_ledger, plan_id="plan-l3-no-r2", plan_sha256=self.plan_sha,
            base_commit=self.base, goal_digest="goal",
            acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=[], non_goals=[], write_set=["synodx/a.py"],
            cross_review_mode="on_disagreement", now_ts=200)
        start_blind_round1(leg_ledger, plan_id="plan-l3-no-r2", now_ts=201)
        for seat, family in (("REVIEW-1", "fam-1"), ("SUP-1", "fam-2")):
            submit_r1_review(leg_ledger, plan_id="plan-l3-no-r2", submission={
                "seat": seat, "origin_family": family,
                "actor_id": f"actor-{seat}", "capability_tier": "tier_s1",
                "plan_sha256": self.plan_sha, "verdict": "PASS", "findings": [],
            }, now_ts=202)
        sealed = seal_r1_and_start_r2(leg_ledger, plan_id="plan-l3-no-r2", now_ts=203)
        self.assertFalse(sealed["r2_triggered"])
        finalize_plan_review(
            leg_ledger, plan_id="plan-l3-no-r2", receipt_path=leg_receipt, now_ts=204)
        res = propose_l3_evolution(
            self.root, target_paths=["synodx/a.py"],
            approval_receipt_path=leg_receipt, ledger_path=leg_ledger,
            expected_plan_id="plan-l3-no-r2",
            expected_plan_sha256=self.plan_sha, expected_base_commit=self.base)
        self.assertFalse(res["allowed"])
        self.assertEqual(res["reason"], "plan_r2_cross_review_required")


def _run_dispatch_cli(*argv):
    parser = argparse.ArgumentParser()
    register_dispatch_subcommand(parser.add_subparsers(
        dest="command", required=True))
    args = parser.parse_args(("dispatch", *argv))
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = execute_dispatch_subcommand(args)
    return code, json.loads(output.getvalue())


def _write_models_and_executors(fx, models):
    base = fx.repo / ".git" / "synodx"
    _gate_write_json(base / "discovered-models.json", {"models": models})
    executors = []
    for index, item in enumerate(models):
        role = "SUP-1" if item["origin_family"] == "fam-sup" else "REVIEW-1"
        expected = "SUPPORT" if role.startswith("SUP") else "PASS"
        script = fx.repo / f"audit-executor-{index}.py"
        body = f"VERDICT: {expected}\n{item['model_id']}\n"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\n"
            f"sys.stdout.write({body!r})\n", encoding="utf-8")
        executors.append({
            "pool": item["pool"], "model_id": item["model_id"],
            "modes": ["ask"], "declared_readonly": True,
            "argv_template": [sys.executable, str(script)],
            "stdin_mode": "prompt",
        })
    _gate_write_json(base / "turn-executors.json", {"executors": executors})


def _build_inline_audit_slice(root: Path):
    fx = _WpSlice(root, quorum=(2, 1), slice_id="slice-inline-audit")
    fx.add_wp_commit("WP-1", "deepseek", writes={
        "synodx/wp1.py": "VALUE = 1\n", "notes.md": "material v1\n"})
    fx.write_policy()
    fx.anchor = fx.entries[-1]["commit"]
    head = fx.anchor
    models = [
        {"pool": "pool-r1", "model_id": "model-r1", "runtime": "pool-r1",
         "origin_family": "fam-r1", "capability_tier": "tier_s1",
         "model_source": "official"},
        {"pool": "pool-r2", "model_id": "model-r2", "runtime": "pool-r2",
         "origin_family": "fam-r2", "capability_tier": "tier_s1",
         "model_source": "official"},
        {"pool": "pool-s1", "model_id": "model-s1", "runtime": "pool-s1",
         "origin_family": "fam-sup", "capability_tier": "tier_s1",
         "model_source": "official"},
    ]
    _write_models_and_executors(fx, models)
    for item in models:
        record_evidence(
            fx.repo, pool=item["pool"], model=item["model_id"],
            evidence_tier="verified_readonly_invocation",
            now_ts=_AUDIT_NOW - 10, ttl_seconds=3600)
    task_path = fx.request / "tasks" / "audit-inline.md"
    _gate_write_text(task_path, "Review work package with inline note.\n")
    material_bytes = (fx.repo / "notes.md").read_bytes()
    seat_entries, dispatch_paths = [], []
    specs = [("REVIEW-1", "pool-r1", "model-r1", "fam-r1"),
             ("REVIEW-2", "pool-r2", "model-r2", "fam-r2"),
             ("SUP-1", "pool-s1", "model-s1", "fam-sup")]
    env = {"HOME": str(fx.fake_home), "USERPROFILE": str(fx.fake_home)}
    previous = Path.cwd()
    try:
        os.chdir(fx.repo)
        with mock.patch.dict(os.environ, env):
            for role, pool, model, family in specs:
                raw_path = fx.request / "evidence" / "raw" / f"{role}.txt"
                wp_path = fx.request / "evidence" / "audits" / f"{role}.json"
                receipt_path = fx.request / "evidence" / "audits" / f"dispatch-{role}.json"
                code, receipt = _run_dispatch_cli(
                    "--task-file", str(task_path),
                    "--project-root", str(fx.repo),
                    "--policy", str(fx.policy_path),
                    "--audit-exec-seat", role, "--audit-seat-pool", pool,
                    "--audit-seat-model", model, "--raw-output", str(raw_path),
                    "--wp-audit-receipt", str(wp_path), "--wp-id", "WP-1",
                    "--slice-id", fx.slice_id, "--code-anchor", head,
                    "--receipt", str(receipt_path), "--inline-file", "notes.md",
                    "--now-ts", str(_AUDIT_NOW))
                assert code == 0, receipt
                assert receipt["prompt"]["bytes"] > 0, receipt
                assert receipt["materials"][0]["path"] == "notes.md", receipt
                assert receipt["materials"][0]["sha256"] == _sha(material_bytes)
                dispatch_paths.append(receipt_path)
                seat_entries.append({
                    "role": role,
                    "audit_receipt_path": wp_path.relative_to(fx.request).as_posix(),
                    "pool": pool, "model_id": model, "family": family,
                    "tier": "tier_s1",
                    "evidence_tier": "verified_readonly_invocation",
                    "handshake_passed": True, "expires_at": 10000,
                    "available": True, "quota_exhausted": False,
                })
    finally:
        os.chdir(previous)
    sup_entry = next(item for item in seat_entries if item["role"] == "SUP-1")
    fx.wps["WP-1"] = {
        "audit_seats": seat_entries,
        "process_supervision": [{
            "stage": "implementation", "covered_commits": [head],
            "audit_receipt_path": sup_entry["audit_receipt_path"],
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True, "expires_at": 10000,
            "available": True, "quota_exhausted": False,
        }],
        "consumes_contracts": [],
    }
    manifest = fx.prepare_common()
    return fx, manifest, dispatch_paths


class AuditInlinePromptHashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "_home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _verify(self, fx, manifest):
        result = fx.verify(manifest)
        codes = {item.get("code") for item in result["violations"]}
        return result, codes

    def test_inline_material_receipt_gate_accepts_and_rejects_tamper(self):
        fx, manifest, dispatch_paths = _build_inline_audit_slice(
            self.root / "inline")
        result, codes = self._verify(fx, manifest)
        self.assertTrue(result["ok"], result["violations"])
        self.assertEqual(result["violations"], [])
        receipt_path = dispatch_paths[0]
        original = json.loads(receipt_path.read_text(encoding="utf-8"))
        mutations = [
            lambda data: data["materials"][0].__setitem__("sha256", "0" * 64),
            lambda data: data["prompt"].__setitem__("sha256", "0" * 64),
            lambda data: data["prompt"].__setitem__(
                "bytes", data["prompt"]["bytes"] + 1),
        ]
        for mutate in mutations:
            mutated = json.loads(json.dumps(original))
            mutate(mutated)
            receipt_path.write_text(json.dumps(mutated), encoding="utf-8")
            bad, codes = self._verify(fx, manifest)
            self.assertFalse(bad["ok"])
            self.assertIn("audit_dispatch_prompt_mismatch", codes)
        receipt_path.write_text(json.dumps(original), encoding="utf-8")
        restored, _ = self._verify(fx, manifest)
        self.assertTrue(restored["ok"], restored["violations"])

    def test_legacy_audit_receipt_without_materials_still_passes(self):
        fx = _WpSlice(self.root / "legacy", quorum=(2, 1))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.configure_wp_audits("WP-1", quorum=(2, 1))
        manifest = fx.prepare_common()
        result, _codes = self._verify(fx, manifest)
        self.assertTrue(result["ok"], result["violations"])


class DispatchTrellisAndL2IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.home = Path(self.temp.name) / "_home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        from tests import test_dispatch_command as dc_tests
        dc_tests.make_project(
            self.root,
            executor_extra={"enforces_max_tokens": True,
                            "max_tokens_env": "COOP_MAX_TOKENS"},
            project_config={"enabled_plugins": ["project_spec.trellis"]})
        dc_tests.seed_evidence(self.root)
        self.quota = dc_tests.write_quota_evidence(self.root)
        _make_trellis_project(self.root)
        self.task = _write(self.root, "task.md", "Implement tiny task.\n")

    def _base_argv(self, *extra):
        return (
            "--task-file", str(self.task), "--project-root", str(self.root),
            "--now-ts", "12345", "--quota-evidence", self.quota, *extra)

    def test_dispatch_injects_trellis_materials_and_hint(self):
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "auto", "--complexity", "auto",
            "--trellis-task", "task-1", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        context = receipt["trellis_context"]
        self.assertEqual(context["spec_count"], 3)
        self.assertEqual(context["task_info"]["work_package_count"], 2)
        self.assertEqual(receipt["complexity_routing"]["trellis_spec_count"], 3)
        self.assertEqual(
            receipt["complexity_routing"]["classification"]["complexity"],
            "medium")
        material_paths = [item["path"] for item in receipt["materials"]]
        self.assertIn(".trellis/spec/executor-work-package.md", material_paths)
        self.assertIn(".trellis/tasks/task-1/prd.md", material_paths)
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            prompt, _records = compose_prompt(
                self.task.read_bytes().decode("utf-8"), material_paths)
        finally:
            os.chdir(previous)
        self.assertEqual(receipt["prompt"]["sha256"], _sha(prompt.encode("utf-8")))

    def _install_pricing(self, input_rate=1.0, output_rate=2.0):
        models = json.loads((self.root / ".git" / "synodx" /
                             "discovered-models.json").read_text())["models"]
        pricing = {f"{item['pool']}:{item['model_id']}": {
            "input_per_1m_usd": input_rate,
            "output_per_1m_usd": output_rate,
        } for item in models}
        runtime = self.root / ".git" / "synodx"
        _write_json_doc(runtime, "cost-quota-policy.json", {
            "schema": "cost-quota-policy/1",
            "model_pricing_table": pricing, "pool_quota_policies": {}})

    def test_dispatch_active_l2_trial_applies_and_settles(self):
        from tests.test_dispatch_command import _NOW
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-dispatch", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        trial = receipt["l2_trial"]
        self.assertEqual(set(trial), {
            "applied", "status", "trial_id", "reservation_id",
            "reserved_cost", "reason", "attempts"})
        self.assertTrue(trial["applied"])
        self.assertEqual(trial["reserved_cost"], 0.4)
        self.assertNotIn("config_view", json.dumps(trial))
        self.assertNotIn("effective", json.dumps(trial))
        attempt = trial["attempts"][0]
        self.assertEqual(set(attempt), {
            "attempt_index", "applied", "status", "trial_id",
            "reservation_id", "reserved_cost", "settled",
            "charged_cost", "cost_accounting"})
        self.assertTrue(attempt["settled"])
        self.assertEqual(attempt["charged_cost"], 0.4)
        self.assertEqual(attempt["cost_accounting"],
                         "conservative_upper_bound")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-dispatch"]
        self.assertEqual(ledger_trial["samples_used"], 1)
        self.assertEqual(ledger_trial["budget_used"], 0.4)
        self.assertEqual(ledger_trial["reserved_samples"], 0)

    def _write_executor(self, **extra):
        executor = {
            "pool": "pool-exec", "model_id": "model-exec",
            "modes": ["ask", "work"],
            "argv_template": [sys.executable, str(self.root / "fake-executor.py")],
            "stdin_mode": "prompt", **extra,
        }
        _write_json_doc(self.root / ".git" / "synodx",
                        "turn-executors.json", {"executors": [executor]})

    def test_int07_unenforced_paid_executor_skips_l2_while_free_or_capped_applies(self):
        from tests.test_dispatch_command import _NOW
        self._install_pricing(8.0, 8.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-int07", budget_cap=0.010,
            max_cost_per_sample=0.004, max_tokens_per_sample=500),
            now_ts=_NOW)
        self._write_executor()
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertFalse(receipt["l2_trial"]["applied"])
        self.assertEqual(receipt["l2_trial"]["status"],
                         "skipped_unenforced_paid_token_cap")
        self.assertEqual(receipt["l2_trial"]["reason"],
                         "paid_executor_token_cap_unenforced")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-int07"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["budget_used"], 0.0)
        self._install_pricing(0.0, 0.0)
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["l2_trial"]["applied"])
        self.assertEqual(receipt["l2_trial"]["status"], "applied")
        self._install_pricing(1.0, 2.0)
        self._write_executor(enforces_max_tokens=True,
                             max_tokens_env="COOP_MAX_TOKENS")
        captured = {}
        real_run = dispatch_command.run_declarative_executor

        def spy(runnable, prompt, root, **kwargs):
            captured.update(runnable)
            return real_run(runnable, prompt, root, **kwargs)

        with mock.patch.object(
                dispatch_command, "run_declarative_executor", side_effect=spy):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        expected_cap = 500 - receipt["prompt"]["bytes"]
        self.assertEqual(captured.get("max_tokens_per_sample"), expected_cap)
        self.assertEqual(captured.get("output_tokens_cap"), expected_cap)
        self.assertEqual(captured.get("env", {}).get("COOP_MAX_TOKENS"),
                         str(expected_cap))
        self.assertTrue(receipt["l2_trial"]["applied"])
        self.assertEqual(receipt["l2_trial"]["status"], "applied")
        self.assertTrue(receipt["l2_trial"]["attempts"][0]["settled"])
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-int07"]
        self.assertEqual(ledger_trial["samples_used"], 2)
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertLessEqual(ledger_trial["budget_used"], 0.010 + 1e-9)
        self.assertAlmostEqual(ledger_trial["budget_used"], 0.008, places=6)

    def test_int07_r4_01_precheck_matches_work_mode_not_ask_mode(self):
        from tests.test_dispatch_command import _NOW
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-r4-01", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        script = str(self.root / "fake-executor.py")
        executors = [
            {"pool": "pool-exec", "model_id": "model-exec",
             "modes": ["ask"], "declared_readonly": True,
             "max_tokens_env": "COOP_MAX_TOKENS",
             "argv_template": [sys.executable, script],
             "stdin_mode": "prompt"},
            {"pool": "pool-exec", "modes": ["work"],
             "argv_template": [sys.executable, script],
             "stdin_mode": "prompt"},
        ]
        _write_json_doc(self.root / ".git" / "synodx",
                        "turn-executors.json", {"executors": executors})
        self.assertFalse(dispatch_command._executors_enforce_token_cap(
            executors, [{"pool": "pool-exec", "model_id": "model-exec",
                         "available": True}]))
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        trial = receipt["l2_trial"]
        self.assertFalse(trial["applied"])
        self.assertEqual(trial["status"], "skipped_unenforced_paid_token_cap")
        self.assertEqual(trial["reason"], "paid_executor_token_cap_unenforced")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-r4-01"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["budget_used"], 0.0)

    def test_int07_r4_02_bare_enforces_max_tokens_bool_without_channel_fails_closed(self):
        from tests.test_dispatch_command import _NOW
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-r4-02", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        self._write_executor(enforces_max_tokens=True)
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertFalse(receipt["l2_trial"]["applied"])
        self.assertEqual(receipt["l2_trial"]["status"],
                         "skipped_unenforced_paid_token_cap")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-r4-02"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        real_run = dispatch_command.run_declarative_executor
        self._write_executor(enforces_max_tokens=True,
                             max_tokens_flag="--max-tokens")
        captured = {}

        def spy(runnable, prompt, root, **kwargs):
            captured.update(runnable)
            return real_run(runnable, prompt, root, **kwargs)

        with mock.patch.object(
                dispatch_command, "run_declarative_executor", side_effect=spy):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["l2_trial"]["applied"])
        expected_cap = 1000 - receipt["prompt"]["bytes"]
        self.assertGreater(expected_cap, 0)
        argv = list(captured.get("argv_template") or [])
        self.assertIn("--max-tokens", argv)
        self.assertEqual(argv[argv.index("--max-tokens") + 1],
                         str(expected_cap))
        captured.clear()
        self._write_executor(enforces_max_tokens=True,
                             max_tokens_env="COOP_MAX_TOKENS")
        with mock.patch.object(
                dispatch_command, "run_declarative_executor", side_effect=spy):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["l2_trial"]["applied"])
        expected_env_cap = 1000 - receipt["prompt"]["bytes"]
        self.assertEqual(captured.get("env", {}).get("COOP_MAX_TOKENS"),
                         str(expected_env_cap))
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-r4-02"]
        self.assertEqual(ledger_trial["samples_used"], 2)
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertLessEqual(ledger_trial["budget_used"], 5.0 + 1e-9)

    def test_int07_r5_packaged_patch_paid_executor_falls_back_to_baseline(self):
        from tests import test_dispatch_auto_escalation as esc
        from tests.test_dispatch_command import _NOW
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-r5", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        executor = {
            "pool": "pool-exec", "model_id": "model-exec",
            "modes": ["ask", "work"],
            "capability_boundary": {
                "execution_style": "packaged_context_patch_apply"},
            "argv_template": [
                sys.executable, "-m", "synodx", "patch-apply-exec",
                "--", "worker"],
            "stdin_mode": "prompt",
            "max_tokens_env": "MAX_TOKENS",
            "enforces_max_tokens": True,
        }
        _write_json_doc(self.root / ".git" / "synodx",
                        "turn-executors.json", {"executors": [executor]})
        self.assertFalse(dispatch_command._executors_enforce_token_cap(
            [executor], [{"pool": "pool-exec", "model_id": "model-exec",
                          "available": True}]))
        with mock.patch.object(
                dispatch_command, "run_declarative_executor",
                return_value=esc._outcome()):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        self.assertFalse(receipt["l2_trial"]["applied"])
        self.assertEqual(receipt["l2_trial"]["status"],
                         "skipped_unenforced_paid_token_cap")
        self.assertEqual(receipt["l2_trial"]["reason"],
                         "paid_executor_token_cap_unenforced")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"]["trial-r5"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["budget_used"], 0.0)

    def test_b06_no_active_trial_receipt_is_redacted(self):
        code, receipt = _run_dispatch_cli(*self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        trial = receipt["l2_trial"]
        self.assertEqual(set(trial), {
            "applied", "status", "trial_id", "reservation_id",
            "reserved_cost", "reason", "attempts"})
        self.assertFalse(trial["applied"])
        self.assertEqual(trial["status"], "no_active_trial")
        dumped = json.dumps(trial)
        for forbidden in ("config_view", "effective", "plugin_configs",
                          "selection_policy"):
            self.assertNotIn(forbidden, dumped)

    def test_b04_mixed_inline_and_trellis_prompt_replays_exactly(self):
        _write(self.root, "README.md", "# readme\nline two\n\n")
        _write(self.root, "AGENTS.md", "# agents\n")
        argv = self._base_argv(
            "--exec-roles", "EXEC-E2", "--audit-roles", "",
            "--trellis-task", "task-1",
            "--inline-file", str(self.root / "README.md"),
            "--inline-file", str(self.root / "AGENTS.md"))
        code, receipt = _run_dispatch_cli(*argv)
        self.assertEqual(code, 0, receipt)
        paths = [item["path"] for item in receipt["materials"]]
        self.assertEqual(paths[:2], ["README.md", "AGENTS.md"])
        self.assertIn(".trellis/spec/executor-work-package.md", paths)
        self.assertEqual(len(paths), len(set(paths)))
        self.assertTrue(_prompt_digest_ok(
            self.task, receipt, self.root, None, normalize=True))

    def test_b02_escalation_reserves_and_settles_each_attempt(self):
        from tests import test_dispatch_auto_escalation as esc
        from tests.test_dispatch_command import _NOW
        self._install_pricing(8.0, 8.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-budget", budget_cap=0.01,
            max_cost_per_sample=0.008, max_tokens_per_sample=1000),
            now_ts=_NOW)
        steps = [
            esc._seat("EXEC-E2", "pool-exec", "model-exec"),
            esc._seat("EXEC-E1", "pool-exec", "model-exec"),
        ]
        usage_one = json.dumps({"usage": {
            "input_tokens": 1000, "output_tokens": 0}})
        usage_two = json.dumps({"usage": {
            "input_tokens": 750, "output_tokens": 0}})

        def select_effect(*args, **kwargs):
            return esc._selection([steps.pop(0)])

        outcomes = [
            {**esc._outcome(ok=False, error_code="timeout", exit_code=1,
                           reply_text="", duration_ms=7),
             "stdout": usage_one, "stderr": ""},
            {**esc._outcome(), "stdout": usage_two, "stderr": ""},
        ]

        def run_effect(*args, **kwargs):
            return outcomes.pop(0)

        def stop_proof(project_root, attempt_id, **kwargs):
            return {
                "schema": "bound-stop-proof/1", "attempt_id": attempt_id,
                "qualified_stop_proven": True, "checked_count": 1,
                "owner_pid": 1234, "lease_epoch": None,
                "worktree_path": str(self.root), "reason": "verified_stopped",
                "unproven_pids": [],
            }

        with mock.patch.object(
                dispatch_command, "run_control_center_scan",
                return_value={"models": [{
                    "pool": "pool-exec", "model_id": "model-exec",
                    "available": True}]}), \
                mock.patch.object(
                    dispatch_command, "select_seats",
                    side_effect=select_effect), \
                mock.patch.object(
                    dispatch_command, "run_declarative_executor",
                    side_effect=run_effect), \
                mock.patch.object(
                    dispatch_command, "issue_bound_stop_proof",
                    side_effect=stop_proof):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--auto-escalate",
                "--audit-roles", ""))
        self.assertEqual(code, 0, receipt)
        attempts = receipt["l2_trial"]["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertTrue(attempts[0]["applied"])
        self.assertTrue(attempts[0]["settled"])
        self.assertEqual(attempts[0]["charged_cost"], 0.008)
        self.assertEqual(attempts[0]["cost_accounting"], "actual")
        self.assertFalse(attempts[1]["applied"])
        self.assertEqual(attempts[1]["status"], "no_active_trial")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-budget"]
        self.assertEqual(ledger_trial["samples_used"], 1)
        self.assertEqual(ledger_trial["budget_used"], 0.008)
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["reserved_budget"], 0.0)
        self.assertEqual(ledger_trial["regressions"], 1)
        self.assertEqual(ledger_trial["status"], "stopped_auto")

    def test_b03_exception_and_hold_after_reservation_release_slot(self):
        from tests.test_dispatch_command import _NOW
        from tests import test_dispatch_auto_escalation as esc
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-release", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        with mock.patch.object(
                dispatch_command, "_select_for_step",
                side_effect=ValueError("boom")):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "invalid_dispatch_request")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-release"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["reserved_budget"], 0.0)
        self.assertEqual(ledger_trial["budget_used"], 0.0)
        hold = {"code": "quota_exhausted", "message": "hold", "gaps": []}
        with mock.patch.object(
                dispatch_command, "_select_for_step",
                return_value={**esc._selection(), "ok": False, "hold": hold}):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 1)
        self.assertEqual(receipt["status"], "hold")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-release"]
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        self.assertEqual(ledger_trial["reserved_budget"], 0.0)
        self.assertEqual(ledger_trial["budget_used"], 0.0)
        attempt = receipt["l2_trial"]["attempts"][0]
        self.assertTrue(attempt["settled"])
        self.assertEqual(attempt["charged_cost"], 0.0)

    def test_r2_regression_stops_l2_trial_automatically(self):
        from tests import test_dispatch_auto_escalation as esc
        from tests.test_dispatch_command import _NOW
        self._install_pricing(1.0, 2.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-regression", budget_cap=5.0,
            max_cost_per_sample=0.4, max_tokens_per_sample=1000),
            now_ts=_NOW)
        seat = esc._seat("EXEC-E2", "pool-exec", "model-exec")
        outcome = {**esc._outcome(ok=False, error_code="empty_reply",
                                  exit_code=2, reply_text=""),
                   "stdout": "", "stderr": ""}
        with mock.patch.object(
                dispatch_command, "run_control_center_scan",
                return_value={"models": [{
                    "pool": "pool-exec", "model_id": "model-exec",
                    "available": True}]}), \
                mock.patch.object(
                    dispatch_command, "select_seats",
                    return_value=esc._selection([seat])), \
                mock.patch.object(
                    dispatch_command, "run_declarative_executor",
                    return_value=outcome):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", ""))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(
            receipt["execution"]["semantic_state"], "semantic_error")
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-regression"]
        self.assertEqual(ledger_trial["regressions"], 1)
        self.assertEqual(ledger_trial["status"], "stopped_auto")

    def test_r2_post_exec_write_reply_error_charges_cost_not_zero(self):
        from tests import test_dispatch_auto_escalation as esc
        from tests.test_dispatch_command import _NOW
        self._install_pricing(8.0, 8.0)
        start_l2_trial(self.root, _trial_spec(
            trial_id="trial-post-exec", budget_cap=0.01,
            max_cost_per_sample=0.008, max_tokens_per_sample=1000),
            now_ts=_NOW)
        seat = esc._seat("EXEC-E2", "pool-exec", "model-exec")
        usage = json.dumps({"usage": {
            "input_tokens": 1000, "output_tokens": 0}})
        outcome = {**esc._outcome(reply_text="done"),
                   "stdout": usage, "stderr": ""}
        output_path = self.root / "reply.txt"
        with mock.patch.object(
                dispatch_command, "run_control_center_scan",
                return_value={"models": [{
                    "pool": "pool-exec", "model_id": "model-exec",
                    "available": True}]}), \
                mock.patch.object(
                    dispatch_command, "select_seats",
                    return_value=esc._selection([seat])), \
                mock.patch.object(
                    dispatch_command, "run_declarative_executor",
                    return_value=outcome), \
                mock.patch.object(
                    dispatch_command, "write_reply",
                    side_effect=PermissionError("denied")):
            code, receipt = _run_dispatch_cli(*self._base_argv(
                "--exec-roles", "EXEC-E2", "--audit-roles", "",
                "--output", str(output_path)))
        self.assertEqual(code, 2, receipt)
        ledger_trial = read_bootstrap_ledger(self.root)["trials"][
            "trial-post-exec"]
        self.assertEqual(ledger_trial["samples_used"], 1)
        self.assertAlmostEqual(ledger_trial["budget_used"], 0.008, places=6)
        self.assertNotEqual(ledger_trial["budget_used"], 0.0)
        self.assertEqual(ledger_trial["reserved_samples"], 0)
        second = reserve_l2_trial_slot(
            self.root, "trial-post-exec", reserved_cost=0.008,
            now_ts=_NOW + 1)
        self.assertFalse(second["reserved"])


if __name__ == "__main__":
    unittest.main()
