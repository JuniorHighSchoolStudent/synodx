import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.trace import trace_lane_registry as trace_registry
from synodx.interfaces.cli import dispatch_command
from synodx.telemetry.bootstrap import trellis_spec_plugin
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.trace.trace_lane_registry import BUILTIN_TRACE_PLUGINS, TraceLaneRegistry, build_trace_timeline, default_trace_lane_registry, load_merged_plan_review_ledger
from synodx.policy.trace.trace_timeline_contract import CHROME_TRACE_FORMAT, TRACE_TIMELINE_SCHEMA, TraceTimelineError, decode_trace_cursor, encode_trace_cursor, export_chrome_trace_json, normalize_trace_flow, normalize_trace_span, redact_trace_timeline_for_viewer, span_sort_key
from synodx.telemetry.bootstrap.trellis_spec_plugin import TRELLIS_PLUGIN_ID, index_trellis_workspace, resolve_trellis_plugin_state


def _span(**overrides):
    base = {
        "span_id": "span-1",
        "track_id": "track-1",
        "source_kind": "cli_dispatch",
        "source_record_id": "rec-1",
        "status": "running",
        "ts_ms": 100,
    }
    base.update(overrides)
    return base


def _empty_topology():
    return {
        "schema": "project-swimlane-topology/1",
        "project_id": "proj-a",
        "topology_source": "test_topology",
        "nodes": [],
        "edges": [],
    }


def _rich_payload():
    return {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": "proj-a",
        "projection_revision": "rev-1",
        "tracks": [{"track_id": "t1", "label": "Track", "plugin_id": "p",
                    "kind": "source", "extra": "secret"}],
        "spans": [{
            "span_id": "s1", "track_id": "t1", "source_kind": "cli_dispatch",
            "source_record_id": "r1", "task_id": None, "stage_id": None,
            "topology_node_id": None, "label": "Run", "status": "ok",
            "ts_ms": 1.5, "duration_ms": 2.25, "unlinked": False,
            "configured_model": "secret-config-model",
            "selected_model": "secret-selected-model",
            "observed_model_id": "secret-observed-model",
            "pool": "secret-pool", "raw_detail": {"secret": "detail"},
            "command": "secret-command", "cli_path": "C:/secret/path",
            "owner_pid": 999, "prompt": "secret-prompt",
            "findings": [{"claim": "secret-finding"}],
            "reviews": [{"opinion": "secret-review"}],
            "scheduling_decision": {"reason_code": "x",
                                    "pool": "secret-sched-pool"},
            "s5_evidence": {"acceptance_receipt": "acc",
                            "local_merge_commit": "m",
                            "published_ref": "p",
                            "archive_receipt": "a"},
            "token_usage": {"input_tokens": 5, "usage_source": "provider"},
            "cost_estimate": {"cost_usd": 1.2, "cost_source": "provider"},
        }, {
            "span_id": "s2", "track_id": "t1", "source_kind": "cli_dispatch",
            "source_record_id": "r2", "label": "No duration",
            "status": "ok", "ts_ms": 2, "duration_ms": None,
        }],
        "flows": [{"flow_id": "f1", "relation_type": "reviews",
                   "from_endpoint_id": "s1", "to_endpoint_id": "s2",
                   "evidence_version": "v1"}],
        "markers": [{"marker_id": "m1", "label": "Marker", "ts_ms": 3,
                     "severity": "info", "path": "C:/secret"}],
        "pagination": {"limit": 50, "offset": 0, "total": 2,
                       "next_cursor": None, "drifted": False,
                       "drift_reason": None},
        "diagnostics": {"dispatch_telemetry": {
            "corrupt": 1, "unlinked": 0, "unreadable": 0,
            "path": "C:/secret/log",
        }},
        "source_revisions": {"cli_dispatch": "secret"},
    }


def _prepare_project_root(root: Path) -> Path:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    return root


def _write_json_file(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_request_dir(root: Path, name: str, plans=None, receipt=None,
                       index: int = 0) -> Path:
    directory = root / "coordination" / "requests" / name
    directory.mkdir(parents=True, exist_ok=True)
    if plans is not None:
        _write_json_file(directory / "plan-review-ledger.json", {
            "schema": "plan-cross-review-ledger/1",
            "plans": plans,
            "receipts": {},
        })
    if receipt is not None:
        _write_json_file(
            directory / "plan-approval-receipt.json", receipt)
    ns = 1_700_000_000_000_000_000 - index * 1_000_000_000
    os.utime(directory, ns=(ns, ns))
    return directory


def _plan_record(plan_id: str, sha: str, *, state: str = "approved",
                 finalized_at=1000, frozen_at=900,
                 project_id: str | None = None) -> dict:
    record = {
        "plan_id": plan_id,
        "plan_sha256": sha,
        "state": state,
        "anchor": {
            "schema": "semantic-anchor/1",
            "plan_id": plan_id,
            "plan_sha256": sha,
            "base_commit": "b" * 40,
            "goal_digest": "d" * 64,
            "acceptance_criteria": ["ok"],
            "non_goals": ["none"],
        },
        "required_seats": ["REVIEW-1", "REVIEW-2"],
        "tainted_families": ["author-family"],
        "r1_bundle_sha256": "c" * 64,
        "r1_submissions": [],
        "r2_submissions": [],
        "frozen_at": frozen_at,
        "finalized_at": finalized_at,
    }
    if project_id is not None:
        record["project_id"] = project_id
    return record


def _approval_receipt(plan_id: str, sha: str, *,
                      status: str = "approved") -> dict:
    return {
        "schema": "plan-approval-receipt/1",
        "plan_id": plan_id,
        "plan_sha256": sha,
        "status": status,
    }


def _write_dispatch_telemetry(root: Path, records: list) -> None:
    _prepare_project_root(root)
    runtime = resolve_project_runtime_dir(root)
    path = runtime / "dispatch-telemetry.jsonl"
    lines = [json.dumps(record) for record in records]
    path.write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _telemetry_record(dispatch_id: str, *, role: str = "EXEC-E1",
                      ts: int = 100, project_id: str = "proj-a",
                      **extra) -> dict:
    record = {
        "ts": ts,
        "pool": "pool-a",
        "model": "model-a",
        "role": role,
        "ok": True,
        "duration_ms": 10,
        "dispatch_id": dispatch_id,
        "attempt_index": 1,
        "project_id": project_id,
    }
    record.update(extra)
    return record


def _write_mobile_turn(root: Path, turn_id: str, payload: dict) -> None:
    turns = resolve_turn_store_dir(root)
    turns.mkdir(parents=True, exist_ok=True)
    data = {"turn_id": turn_id, "project_id": "proj-a"}
    data.update(payload)
    (turns / f"{turn_id}.json").write_text(
        json.dumps(data), encoding="utf-8")


def _sentinel_payload() -> dict:
    common = {
        "status": "ok",
        "ts_ms": 10,
        "slice_id": "SECRET_SENTINEL-slice",
        "wp_id": "SECRET_SENTINEL-wp",
        "plan_id": "SECRET_SENTINEL-plan",
        "plan_anchor_digest": "SECRET_SENTINEL-sha",
        "prompt": "SECRET_SENTINEL-prompt",
        "command": "SECRET_SENTINEL-command",
        "raw_detail": {
            "role": "REVIEW-1",
            "secret": "SECRET_SENTINEL-detail",
        },
    }

    def span(span_id: str, kind: str) -> dict:
        data = dict(common)
        data.update({
            "span_id": span_id,
            "track_id": "t1",
            "source_kind": kind,
            "source_record_id": f"rec-{span_id}",
            "label": f"SECRET_SENTINEL-{kind}",
        })
        return data

    return {
        "schema": TRACE_TIMELINE_SCHEMA,
        "project_id": "proj-a",
        "projection_revision": "rev-sentinel",
        "tracks": [{"track_id": "t1", "label": "Track", "plugin_id": "p",
                    "kind": "source"}],
        "spans": [
            span("s-cli", "cli_dispatch"),
            span("s-watch", "watched_exec"),
            span("s-mobile", "mobile_turn"),
            span("s-plan", "plan_review"),
        ],
        "flows": [{
            "flow_id": "SECRET_SENTINEL-flow",
            "relation_type": "triggers",
            "from_endpoint_id": "s-plan",
            "to_endpoint_id": "s-cli",
            "evidence_version": "SECRET_SENTINEL-version",
        }],
        "markers": [{
            "marker_id": "SECRET_SENTINEL-marker",
            "label": "SECRET_SENTINEL-marker-label",
            "ts_ms": 3,
            "severity": "info",
            "source_kind": "plan_review",
        }],
        "pagination": {
            "limit": 50, "offset": 0, "total": 4,
            "next_cursor": None, "drifted": False, "drift_reason": None,
        },
        "diagnostics": {"plan_cross_review": {"corrupt": 0}},
    }


class TestTraceTaskQuery(unittest.TestCase):
    def test_task_query_cursor_offset_validation_and_bounds(self):
        import base64
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks
        from synodx.policy.trace.trace_timeline_contract import TraceTaskError

        def _mutate_cursor(token: str, mutate) -> str:
            padded = token + "=" * (-len(token) % 4)
            payload = json.loads(base64.b64decode(padded.encode("ascii")).decode("utf-8"))
            mutate(payload)
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            return base64.b64encode(raw).decode("ascii").strip()

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            actor = {"role": "operator", "actor_id": "op-1"}
            turns = (
                ("turn-early", {"status": "completed", "created_at": 10, "finished_at": 100}),
                ("turn-late", {"status": "completed", "created_at": 20, "finished_at": 200}),
            )
            for turn_id, payload in turns:
                full = {"schema": "mobile-task-turn/1", "started_at": payload["created_at"]}
                full.update(payload)
                _write_mobile_turn(root, turn_id, full)

            page1 = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="tasks", limit=1,
            )
            next_cursor = page1["pagination"]["next_cursor"]
            self.assertTrue(next_cursor)

            page2 = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="tasks", limit=1, cursor=next_cursor,
            )
            self.assertEqual(len(page2["items"]), 1)

            invalid_mutations = (
                lambda p: p.__setitem__("offset", -1),
                lambda p: p.__setitem__("offset", True),
                lambda p: p.__setitem__("offset", None),
                lambda p: p.__setitem__("offset", 1.5),
                lambda p: p.__setitem__("offset", 2),
                lambda p: p.__setitem__("offset", 99),
                lambda p: p.__setitem__("offset", "x"),
                lambda p: p.pop("offset", None),
            )
            for mutate in invalid_mutations:
                bad_cursor = _mutate_cursor(next_cursor, mutate)
                with self.assertRaises(TraceTaskError) as ctx:
                    query_trace_tasks(
                        root, project_id="proj-a", actor=actor, mode="tasks", limit=1, cursor=bad_cursor,
                    )
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.code, "invalid_trace_cursor")

    def test_task_query_turn_store_pagination_redaction_and_modes(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks
        from synodx.policy.trace.trace_timeline_contract import TraceTaskError

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            actor = {"role": "operator", "actor_id": "op-1"}
            viewer = {"role": "viewer", "actor_id": "vw-1"}
            turns = (
                ("turn-early", {"status": "completed", "created_at": 10,
                               "updated_at": 999, "finished_at": 100,
                               "prompt": "SECRET_MODEL_RAW_ID"}),
                ("turn-late", {"status": "completed", "created_at": 20,
                              "updated_at": 50, "finished_at": 200}),
                ("turn-failed", {"status": "failed", "created_at": 30, "finished_at": 35}),
                ("turn-cancel", {"status": "cancelled", "created_at": 31, "finished_at": 36}),
                ("turn-queued", {"status": "queued", "created_at": 32}),
                ("turn-no-lease", {"status": "running", "created_at": 33, "lease_id": None}),
                ("turn-no-finish", {"status": "completed", "created_at": 34}),
            )
            for turn_id, payload in turns:
                full = {"schema": "mobile-task-turn/1", "started_at": payload["created_at"]}
                full.update(payload)
                _write_mobile_turn(root, turn_id, full)
            all_tasks = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="tasks", status="all", limit=20,
            )
            items = all_tasks["items"]
            for item in items:
                self.assertNotIn("turn_id", item)
            by_started = {item["started_at_ms"]: item for item in items}
            by_title = {item["title"]: item for item in items}
            no_finish = by_started[34 * 1000]
            self.assertEqual(no_finish["title"], "Turn turn-no-finish")
            self.assertEqual(no_finish["status"], "unknown")
            self.assertEqual(by_started[32 * 1000]["status"], "queued")
            self.assertEqual(by_started[33 * 1000]["status"], "unknown")
            late_item = by_title["Turn turn-late"]
            early_item = by_title["Turn turn-early"]
            self.assertLess(items.index(late_item), items.index(early_item))
            other = query_trace_tasks(
                root, project_id="proj-other", actor=actor, mode="tasks",
            )
            self.assertEqual(other["items"], [])
            p1 = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="tasks", limit=1,
            )
            p2 = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="tasks",
                limit=1, cursor=p1["pagination"]["next_cursor"],
            )
            self.assertFalse(p2["pagination"]["drifted"])
            v_tasks = query_trace_tasks(
                root, project_id="proj-a", actor=viewer, mode="tasks",
            )
            v_dump = json.dumps(v_tasks)
            self.assertNotIn("SECRET_MODEL_RAW_ID", v_dump)
            for turn_id, _ in turns:
                self.assertNotIn(turn_id, v_dump)
            sel = (late_item["task_key"], late_item["run_version"])
            detail = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="timeline",
                task_key=sel[0], run_version=sel[1],
            )
            rev = detail["projection_revision"]
            v_item = v_tasks["items"][0]
            viewer_detail = query_trace_tasks(
                root, project_id="proj-a", actor=viewer, mode="timeline",
                task_key=v_item["task_key"], run_version=v_item["run_version"],
            )
            viewer_detail_dump = json.dumps(viewer_detail)
            for turn_id, _ in turns:
                self.assertNotIn(turn_id, viewer_detail_dump)
            exported = query_trace_tasks(
                root, project_id="proj-a", actor=actor, mode="export",
                task_key=sel[0], run_version=sel[1], projection_revision=rev,
            )
            self.assertEqual(exported["task_scope"]["projection_revision"], rev)
            with self.assertRaises(TraceTaskError):
                query_trace_tasks(
                    root, project_id="proj-a", actor=actor,
                    mode="tasks", status="invalid_status",
                )

    def test_task_query_dispatch_chain_202_attempts_and_result_completion(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            actor = {"role": "operator", "actor_id": "op-1"}
            req_dir = root / "coordination" / "requests" / "req-synth"
            receipt_rel = "receipts/exec-1.json"
            _write_json_file(
                req_dir / receipt_rel, {"execution": {"dispatch_id": "disp-chain"}},
            )
            manifest = {
                "schema": "dispatch-governance-manifest/1",
                "project_id": "proj-a",
                "slice_id": "slice-synth",
                "run_id": "run-synth",
                "plan_sha256": "f" * 64,
                "commits": [{"wp_id": "WP-D1", "commit": "a" * 40, "receipt_path": receipt_rel}],
            }
            _write_json_file(req_dir / "dispatch-manifest.json", manifest)
            records = [
                _telemetry_record(
                    "disp-chain", role="EXEC-E1", ts=500 + idx, project_id="proj-a",
                    attempt_index=idx,
                    source_kind="cli_dispatch", slice_id="slice-synth", wp_id="WP-D1",
                    task_terminal=False, ok=(idx < 202), exit_code=(0 if idx < 202 else 1),
                )
                for idx in range(1, 203)
            ]
            diag_payload = {"records": records, "diagnostics": {}}
            with mock.patch.object(
                trace_registry, "read_dispatch_telemetry_records", return_value=diag_payload,
            ):
                failed_tasks = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="tasks", status="failed",
                )
                succeeded_tasks = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="tasks", status="succeeded",
                )
                self.assertEqual(failed_tasks["items"], [])
                self.assertEqual(succeeded_tasks["items"], [])
                unknown_tasks = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="tasks", status="unknown",
                )
                self.assertEqual(len(unknown_tasks["items"]), 1)
                target = unknown_tasks["items"][0]
                self.assertEqual(target["status"], "unknown")
                sel = (target["task_key"], target["run_version"])
                graph = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="timeline",
                    task_key=sel[0], run_version=sel[1], limit=50,
                )
                self.assertEqual(graph["task"]["status"], "unknown")
                dag = graph["dag"]
                self.assertEqual(len(dag["edges"]), 201)
                self.assertEqual(len(dag["nodes"]), 202)
                self.assertEqual(graph["pagination"]["total"], 202)
                next_cursor = graph["pagination"]["next_cursor"]
                self.assertTrue(next_cursor)
                page2 = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="timeline",
                    task_key=sel[0], run_version=sel[1], limit=50, cursor=next_cursor,
                )
                self.assertEqual(page2["dag"], dag)
            _write_json_file(
                req_dir / "result.json",
                {
                    "request_id": "req-synth",
                    "run_id": "run-synth",
                    "status": "completed",
                    "terminal_at": 1700000000,
                },
            )
            with mock.patch.object(
                trace_registry, "read_dispatch_telemetry_records", return_value=diag_payload,
            ):
                succeeded_tasks = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="tasks",
                    status="succeeded", limit=10,
                )
                matched = [
                    item for item in succeeded_tasks.get("items", [])
                    if (item["task_key"], item["run_version"]) == sel
                ]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["finished_at_ms"], 1700000000000)


class TestTraceRuntimeStatusAndAcyclicEdges(unittest.TestCase):
    def _patch_result_and_telemetry(self, root, status, record):
        req = root / "coordination" / "requests" / "req-synth"
        _write_json_file(
            req / "result.json",
            {
                "request_id": "req-synth",
                "run_id": "run",
                "dispatch_id": "d",
                "attempt_index": 1,
                "status": status,
            },
        )
        payload = {"records": [record], "diagnostics": {}}
        return mock.patch.object(
            trace_registry,
            "read_dispatch_telemetry_records",
            return_value=payload,
        )

    def test_manifest_result_status_and_lease_validity(self):
        import time

        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            req = root / "coordination" / "requests" / "req-synth"
            _write_json_file(
                req / "dispatch-manifest.json",
                dict(
                    schema="dispatch-governance-manifest/1",
                    project_id="proj-a",
                    slice_id="slice",
                    run_id="run",
                    plan_sha256="f" * 64,
                    commits=[
                        dict(
                            wp_id="A",
                            commit="a" * 40,
                            receipt_path="exec.json",
                        )
                    ],
                ),
            )
            _write_json_file(req / "exec.json", {"dispatch_id": "d"})
            actor = {"role": "owner", "actor_id": "o"}
            base = _telemetry_record(
                "d",
                run_id="run",
                source_kind="cli_dispatch",
                slice_id="slice",
                attempt_index=1,
                task_terminal=False,
                ok=None,
                exit_code=None,
                lease_expires_at=time.time() + 120,
            )
            for status, expected in (
                ("awaiting_approval", "blocked"),
                ("queued", "queued"),
                ("running", "running"),
            ):
                with self._patch_result_and_telemetry(root, status, base):
                    items = query_trace_tasks(
                        root,
                        project_id="proj-a",
                        actor=actor,
                        mode="tasks",
                    )["items"]
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["status"], expected)
            failed = dict(base, ok=False)
            with self._patch_result_and_telemetry(root, "running", failed):
                items = query_trace_tasks(
                    root,
                    project_id="proj-a",
                    actor=actor,
                    mode="tasks",
                )["items"]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["status"], "unknown")
            expired = dict(base, lease_expires_at=time.time() - 120)
            with self._patch_result_and_telemetry(root, "running", expired):
                items = query_trace_tasks(
                    root,
                    project_id="proj-a",
                    actor=actor,
                    mode="tasks",
                )["items"]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["status"], "unknown")

    def test_trace_filter_acyclic_edges_dedups_parallel_relations(self):
        raw_edges = [
            {
                "flow_id": "1",
                "relation_type": "depends_on",
                "from_endpoint_id": "a",
                "to_endpoint_id": "b",
            },
            {
                "flow_id": "2",
                "relation_type": "reviews",
                "from_endpoint_id": "a",
                "to_endpoint_id": "b",
            },
            {
                "flow_id": "1",
                "relation_type": "depends_on",
                "from_endpoint_id": "a",
                "to_endpoint_id": "b",
            },
        ]
        accepted, stats = trace_registry._trace_filter_acyclic_edges(
            raw_edges, {"a", "b"}
        )
        self.assertEqual(len(accepted), 2)
        self.assertEqual(stats["duplicate_edges"], 1)
        self.assertEqual(
            {(edge["flow_id"], edge["relation_type"]) for edge in accepted},
            {("1", "depends_on"), ("2", "reviews")},
        )


class TraceTimelineContractTests(unittest.TestCase):
    def test_normalize_span_validation_status_policy_and_truth(self):
        span = normalize_trace_span(_span())
        self.assertEqual(span["status"], "running")
        self.assertFalse(span["unlinked"])
        self.assertEqual(span["observed_model_id"], None)
        with self.assertRaises(TraceTimelineError):
            normalize_trace_span(_span(status="in_progress"))
        with self.assertRaises(TraceTimelineError):
            normalize_trace_span(_span(source_kind="bad_kind"))
        with self.assertRaises(TraceTimelineError):
            normalize_trace_span(_span(ts_ms=True))
        with self.assertRaises(TraceTimelineError):
            normalize_trace_span(_span(status="skipped_by_policy"))
        skipped = normalize_trace_span(_span(
            status="skipped_by_policy",
            policy_skip={
                "policy_version": "1",
                "exception_scope": "project-a",
                "expires_at": "2027-01-01",
            },
        ))
        self.assertEqual(skipped["policy_skip"]["exception_scope"], "project-a")
        terminal = normalize_trace_span(_span(status="ok", duration_ms=None))
        self.assertEqual(terminal["status"], "ok")
        self.assertIsNone(terminal["duration_ms"])
        for status in ("failed", "timed_out", "cancelled", "blocked"):
            item = normalize_trace_span(_span(status=status, duration_ms=None))
            self.assertEqual(item["status"], status)
            self.assertIsNone(item["duration_ms"])
        model_span = normalize_trace_span(_span(
            configured_model="model-configured",
            selected_model="model-selected",
        ))
        self.assertEqual(model_span["configured_model"], "model-configured")
        self.assertEqual(model_span["selected_model"], "model-selected")
        self.assertEqual(model_span["observed_model_id"], "unknown")
        explicit = normalize_trace_span(_span(
            configured_model="cfg",
            selected_model="sel",
            observed_model_id="obs-real",
        ))
        self.assertEqual(explicit["observed_model_id"], "obs-real")

    def test_normalize_span_identity_s5_tokens_and_cost(self):
        raw = _span(
            task_id="task-1",
            stage_id="stage-1",
            topology_node_id="node-1",
            project_id="proj-a",
            unlinked=True,
            s5_evidence={
                "acceptance_receipt": "acc-1",
                "local_merge_commit": "abc123",
                "published_ref": None,
                "archive_receipt": "arch-1",
                "extra": "dropped",
            },
            token_usage={
                "input_tokens": 0,
                "output_tokens": 12,
                "cached_input_tokens": None,
                "usage_source": "provider",
            },
            cost_estimate={"cost_usd": 0.0, "cost_source": "provider"},
            scheduling_decision={
                "reason_code": "r", "pool": "p", "escalation_level": 2,
            },
        )
        span = normalize_trace_span(raw)
        self.assertEqual(span["task_id"], "task-1")
        self.assertEqual(span["stage_id"], "stage-1")
        self.assertEqual(span["topology_node_id"], "node-1")
        self.assertEqual(span["project_id"], "proj-a")
        self.assertTrue(span["unlinked"])
        self.assertEqual(span["s5_evidence"]["local_merge_commit"], "abc123")
        self.assertIsNone(span["s5_evidence"]["published_ref"])
        self.assertNotIn("extra", span["s5_evidence"])
        self.assertEqual(span["token_usage"]["input_tokens"], 0)
        self.assertEqual(span["token_usage"]["output_tokens"], 12)
        self.assertIsNone(span["token_usage"]["cached_input_tokens"])
        self.assertEqual(span["token_usage"]["usage_source"], "provider")
        self.assertEqual(span["cost_estimate"]["cost_usd"], 0.0)
        self.assertEqual(span["scheduling_decision"]["pool"], "p")
        unknown = normalize_trace_span(_span())
        self.assertIsNone(unknown["token_usage"]["input_tokens"])
        self.assertEqual(unknown["token_usage"]["usage_source"], "unknown")
        self.assertIsNone(unknown["cost_estimate"]["cost_usd"])
        self.assertEqual(unknown["cost_estimate"]["cost_source"], "unknown")

    def test_normalize_flow_and_sort_key(self):
        flow = normalize_trace_flow({
            "flow_id": "f1",
            "relation_type": "reviews",
            "from_endpoint_id": "a",
            "to_endpoint_id": "b",
            "evidence_version": "v1",
        })
        self.assertEqual(flow["relation_type"], "reviews")
        for bad in (
            {"flow_id": "f1", "relation_type": "reviews",
             "from_endpoint_id": "a", "to_endpoint_id": "b"},
            {"flow_id": "f1", "relation_type": "reviews",
             "from_endpoint_id": "", "to_endpoint_id": "b",
             "evidence_version": "v1"},
            {"flow_id": "f1", "relation_type": "unknown",
             "from_endpoint_id": "a", "to_endpoint_id": "b",
             "evidence_version": "v1"},
        ):
            with self.assertRaises(TraceTimelineError) as caught:
                normalize_trace_flow(bad)
            self.assertEqual(caught.exception.code, "invalid_trace_flow")
        keys = [
            span_sort_key({"ts_ms": 200, "source_kind": "mobile_turn",
                           "source_record_id": "r1", "span_id": "s1"}),
            span_sort_key({"ts_ms": 100, "source_kind": "cli_dispatch",
                           "source_record_id": "r2", "span_id": "s2"}),
        ]
        self.assertLess(keys[1], keys[0])

    def test_cursor_drift_detection(self):
        revisions = {"cli_dispatch": "rev1", "mobile_turn": "rev2"}
        cursor = encode_trace_cursor(
            project_id="proj-a",
            filter_digest="filter-1",
            projection_revision="proj-rev-1",
            source_revisions=revisions,
            offset=2,
        )
        kwargs = {
            "expected_project_id": "proj-a",
            "expected_filter_digest": "filter-1",
            "expected_projection_revision": "proj-rev-1",
            "expected_source_revisions": revisions,
        }
        self.assertEqual(decode_trace_cursor(cursor, **kwargs), {
            "offset": 2, "drifted": False, "drift_reason": None,
        })
        self.assertEqual(decode_trace_cursor(None, **kwargs), {
            "offset": 0, "drifted": False, "drift_reason": None,
        })
        for field, changed, reason in (
            ("expected_project_id", "proj-b", "project_id_changed"),
            ("expected_filter_digest", "filter-2", "filter_digest_changed"),
            ("expected_projection_revision", "proj-rev-2",
             "projection_revision_changed"),
            ("expected_source_revisions", {"cli_dispatch": "other"},
             "source_revisions_changed"),
        ):
            variant = dict(kwargs)
            variant[field] = changed
            result = decode_trace_cursor(cursor, **variant)
            self.assertEqual(result["offset"], 0)
            self.assertTrue(result["drifted"])
            self.assertEqual(result["drift_reason"], reason)
        for bad_cursor in ("not-base64!!!", "e30=", "[]"):
            result = decode_trace_cursor(bad_cursor, **kwargs)
            self.assertEqual(result["offset"], 0)
            self.assertTrue(result["drifted"])
            self.assertTrue(result["drift_reason"])

    def test_viewer_projection_strips_model_ids_from_scheduling_reason_code(self):
        for raw_code in (
            "audit_observed_model_mismatch:secret-model-id",
            "audit_observed_model_mismatch:pool-a:secret-model-id",
        ):
            with self.subTest(reason_code=raw_code):
                payload = _rich_payload()
                payload["spans"][0]["scheduling_decision"] = {
                    "reason_code": raw_code, "escalation_level": 1}
                redacted = redact_trace_timeline_for_viewer(payload)
                decision = redacted["spans"][0]["scheduling_decision"]
                self.assertEqual(
                    decision["reason_code"], "audit_observed_model_mismatch")
                self.assertNotIn("secret-model-id", json.dumps(redacted))

    def test_redaction_and_chrome_export(self):
        payload = _rich_payload()
        redacted = redact_trace_timeline_for_viewer(payload)
        dumped = json.dumps(redacted)
        for secret in (
            "secret-config-model", "secret-selected-model",
            "secret-observed-model", "secret-pool", "secret-command",
            "C:/secret", "secret-prompt", "secret-finding", "secret-review",
            "secret-sched-pool", "extra", "source_revisions",
        ):
            self.assertNotIn(secret, dumped)
        span = redacted["spans"][0]
        self.assertEqual(span["token_usage"], {
            "usage_source": "provider", "input_tokens": 5,
            "cached_input_tokens": None, "output_tokens": None,
            "reasoning_tokens": None,
        })
        self.assertEqual(span["cost_estimate"], {"cost_source": "provider"})
        self.assertEqual(redacted["diagnostics"]["dispatch_telemetry"], {
            "corrupt": 1, "unlinked": 0, "unreadable": 0,
        })
        trace = export_chrome_trace_json(payload)
        self.assertEqual(trace["schema"], CHROME_TRACE_FORMAT)
        self.assertEqual(trace["displayTimeUnit"], "ms")
        events = trace["traceEvents"]
        meta = [e for e in events if e["ph"] == "M"]
        self.assertEqual(meta[0]["name"], "thread_name")
        complete = next(e for e in events if e.get("args", {}).get("span_id") == "s1")
        self.assertEqual(complete["ph"], "X")
        self.assertEqual(complete["ts"], 1500)
        self.assertEqual(complete["dur"], 2250)
        instant = next(e for e in events if e.get("args", {}).get("span_id") == "s2")
        self.assertEqual(instant["ph"], "i")
        self.assertNotIn("dur", instant)
        self.assertTrue(any(e["ph"] == "i" and e["name"] == "Marker" for e in events))
        flows = [e for e in events if e["ph"] in ("s", "f")]
        self.assertEqual(len(flows), 2)
        self.assertEqual({e["id"] for e in flows}, {"f1"})
        self.assertEqual({e["cat"] for e in flows}, {"reviews"})
        viewer_trace = export_chrome_trace_json(payload, actor_role="viewer")
        self.assertNotIn("secret-pool", json.dumps(viewer_trace))


class TrellisSpecPluginTests(unittest.TestCase):
    def test_plugin_state_and_disabled_index(self):
        self.assertEqual(resolve_trellis_plugin_state(None), "disabled")
        self.assertEqual(
            resolve_trellis_plugin_state({"enabled_plugins": []},
                                         in_flight_attempts=2),
            "draining",
        )
        self.assertEqual(
            resolve_trellis_plugin_state(
                {"enabled_plugins": [TRELLIS_PLUGIN_ID]},
                in_flight_attempts=1),
            "enabled",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            disabled = index_trellis_workspace(root, enabled=False)
            self.assertEqual(disabled["state"], "disabled")
            self.assertFalse(disabled["active"])
            self.assertEqual(disabled["specs"], [])
            self.assertEqual(disabled["tasks"], [])
            self.assertFalse(disabled["truncated"])
            self.assertEqual(disabled["skipped_unsafe"], 0)
            enabled_missing = index_trellis_workspace(root, enabled=True)
            self.assertEqual(enabled_missing["state"], "enabled")
            self.assertFalse(enabled_missing["active"])
            self.assertEqual(enabled_missing["specs"], [])

    def test_enabled_index_is_read_only_and_metadata_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = root / ".trellis" / "spec"
            sub = spec / "sub"
            task_a = root / ".trellis" / "tasks" / "feature-a"
            task_b = root / ".trellis" / "tasks" / "feature-b"
            for folder in (sub, task_a, task_b):
                folder.mkdir(parents=True, exist_ok=True)
            overview = spec / "overview.md"
            overview.write_text("# Spec\n", encoding="utf-8")
            nested = sub / "api.md"
            nested.write_text("api contract\n", encoding="utf-8")
            (task_a / "prd.md").write_text("prd a\n", encoding="utf-8")
            (task_a / "implement.jsonl").write_text('{"x":1}\n', encoding="utf-8")
            (task_b / "prd.md").write_text("prd b\n", encoding="utf-8")
            outside = root / ".trellis" / "hooks" / "evil.py"
            outside.parent.mkdir(parents=True, exist_ok=True)
            outside.write_text("raise SystemExit('must not run')\n", encoding="utf-8")
            before = {
                str(path.relative_to(root)): path.read_bytes()
                for path in root.rglob("*") if path.is_file()
            }
            result = index_trellis_workspace(root, enabled=True)
            after = {
                str(path.relative_to(root)): path.read_bytes()
                for path in root.rglob("*") if path.is_file()
            }
            self.assertEqual(before, after)
            self.assertTrue(result["active"])
            self.assertEqual(result["state"], "enabled")
            paths = [item["path"] for item in result["specs"]]
            self.assertEqual(paths, [".trellis/spec/overview.md",
                                     ".trellis/spec/sub/api.md"])
            first = result["specs"][0]
            self.assertEqual(first["size_bytes"], len(overview.read_bytes()))
            self.assertEqual(
                first["sha256"],
                hashlib.sha256(overview.read_bytes()).hexdigest(),
            )
            self.assertEqual(result["tasks"], [
                {"task_name": "feature-a", "has_prd": True,
                 "has_implement_jsonl": True},
                {"task_name": "feature-b", "has_prd": True,
                 "has_implement_jsonl": False},
            ])

    def test_unsafe_symlink_or_junction_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            outside = Path(directory) / "outside"
            (root / ".trellis" / "spec").mkdir(parents=True)
            outside.mkdir()
            (outside / "secret.md").write_text("secret\n", encoding="utf-8")
            link = root / ".trellis" / "spec" / "linked"
            created = False
            try:
                os.symlink(outside, link, target_is_directory=True)
                created = True
            except (OSError, NotImplementedError):
                if os.name == "nt":
                    proc = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                        capture_output=True,
                    )
                    created = proc.returncode == 0
            if not created:
                self.skipTest("symlink/junction creation unavailable")
            try:
                result = index_trellis_workspace(root, enabled=True)
                self.assertTrue(result["active"])
                self.assertGreaterEqual(result["skipped_unsafe"], 1)
                self.assertEqual(result["specs"], [])
            finally:
                if os.path.isdir(link):
                    os.rmdir(link)

    def test_file_and_file_count_budgets_set_truncated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = root / ".trellis" / "spec"
            spec.mkdir(parents=True)
            (spec / "large.md").write_bytes(b"x" * (trellis_spec_plugin.MAX_FILE_BYTES + 1))
            result = index_trellis_workspace(root, enabled=True)
            self.assertTrue(result["truncated"])
            self.assertEqual(result["specs"], [])
            (spec / "large.md").unlink()
            for index in range(3):
                (spec / f"f{index}.md").write_text(f"data {index}\n", encoding="utf-8")
            with mock.patch.object(trellis_spec_plugin, "MAX_FILES", 2):
                limited = index_trellis_workspace(root, enabled=True)
            self.assertTrue(limited["truncated"])
            self.assertLessEqual(len(limited["specs"]), 2)


class TraceLaneRegistryTests(unittest.TestCase):
    def test_viewer_cross_page_flow_ids_match_and_hide_evidence(self):
        registry = TraceLaneRegistry()

        def collector(_context):
            return {"tracks": [{"track_id": "track-1", "label": "Test"}],
                    "spans": [_span(span_id="s1", ts_ms=1),
                              _span(span_id="s2", source_record_id="r2", ts_ms=2)],
                    "flows": [{"flow_id": "f1", "relation_type": "depends_on",
                               "from_endpoint_id": "s1", "to_endpoint_id": "s2",
                               "evidence_version": "secret-evidence"}]}

        registry.register("test.cross", collector)
        with tempfile.TemporaryDirectory() as directory:
            first = build_trace_timeline(directory, project_id="proj-a",
                                         registry=registry, limit=1, actor_role="viewer")
            second = build_trace_timeline(
                directory, project_id="proj-a", registry=registry, limit=1,
                cursor=first["pagination"]["next_cursor"], actor_role="viewer")
            a, b = first["cross_page_flows"][0], second["cross_page_flows"][0]
            for key in ("from_endpoint_id", "to_endpoint_id"):
                self.assertEqual(a[key], b[key])
            self.assertEqual({a["from_endpoint_id"], a["to_endpoint_id"]},
                             {first["spans"][0]["span_id"], second["spans"][0]["span_id"]})
            self.assertNotIn("secret-evidence", json.dumps([first, second]))
            full = trace_registry.build_trace_timeline_export(
                directory, project_id="proj-a", registry=registry, actor_role="viewer")
            self.assertNotIn("secret-evidence", json.dumps(export_chrome_trace_json(full, actor_role="viewer")))

    def test_plugin_flow_limit_marks_page_and_rejects_full_export(self):
        registry = TraceLaneRegistry()

        def collector(_context):
            spans = [_span(span_id=f"s-{i}", source_record_id=f"r-{i}",
                           ts_ms=i) for i in range(202)]
            flows = [{"flow_id": f"f-{i}", "relation_type": "depends_on",
                      "from_endpoint_id": "s-0", "to_endpoint_id": f"s-{1 + i % 201}",
                      "evidence_version": f"e-{i}"} for i in range(20100)]
            return {"tracks": [{"track_id": "track-1", "label": "Test"}],
                    "spans": spans, "flows": flows}

        registry.register("test.large", collector)
        with tempfile.TemporaryDirectory() as directory:
            page = build_trace_timeline(
                directory, project_id="proj-a", registry=registry, limit=200)
            self.assertEqual(len(page["spans"]), 200)
            self.assertIs(page["diagnostics"]["flows_truncated"], True)
            self.assertIs(page["diagnostics"]["causal_flows_truncated"], True)
            self.assertEqual(page["pagination"]["total_flows"], 20100)
            self.assertNotEqual(page["pagination"]["total_flows"], 20000)
            with self.assertRaises(TraceTimelineError) as error:
                trace_registry.build_trace_timeline_export(
                    directory, project_id="proj-a", registry=registry)
            self.assertEqual(error.exception.code, "trace_export_too_large")

    @staticmethod
    def _dense_stage_topology(count=201):
        nodes = [{"id": f"n-{i}", "status": "completed", "ts_ms": 1000 + i}
                 for i in range(count)]
        edges = [{"from": f"n-{i}", "to": f"n-{j}"}
                 for i in range(count) for j in range(i + 1, count)]
        return {
            "schema": "project-swimlane-topology/1", "project_id": "proj-a",
            "topology_source": "test_topology", "nodes": nodes,
            "edges": edges,
        }

    @staticmethod
    def _count_materialized_flows():
        materialized = []
        original_flow = trace_registry._flow

        def counted_flow(*args, **kwargs):
            flow = original_flow(*args, **kwargs)
            materialized.append(flow)
            return flow

        return materialized, counted_flow

    def test_r1_15_b01_project_stages_full_export_early_stops_materialization(self):
        topology = self._dense_stage_topology()
        self.assertEqual(len(topology["nodes"]), 201)
        self.assertEqual(len(topology["edges"]), 20100)
        materialized, counted_flow = self._count_materialized_flows()
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(trace_registry, "_flow",
                                   side_effect=counted_flow):
                with self.assertRaises(TraceTimelineError) as error:
                    trace_registry.build_trace_timeline_export(
                        directory, project_id="proj-a", topology=topology)
        self.assertEqual(error.exception.code, "trace_export_too_large")
        self.assertEqual(len(materialized), trace_registry.MAX_EXPORT_FLOWS)
        self.assertLessEqual(len(materialized), 20_000)
        self.assertLess(len(materialized), len(topology["edges"]))

    def test_r1_15_b01_mixed_plugin_flows_materialization_cap_and_total(self):
        registry = default_trace_lane_registry()

        def cli_reviews(_context):
            return {
                "tracks": [{"track_id": "cli_dispatch", "label": "CLI"}],
                "spans": [
                    _span(span_id="c-1", source_record_id="r-c1", ts_ms=1),
                    _span(span_id="c-2", source_record_id="r-c2", ts_ms=2),
                ],
                "flows": [{"flow_id": "cli-review-1",
                           "relation_type": "reviews",
                           "from_endpoint_id": "c-1",
                           "to_endpoint_id": "c-2",
                           "evidence_version": "e-reviews"}],
            }

        registry.register("test.cli_reviews", cli_reviews)
        topology = self._dense_stage_topology()
        materialized, counted_flow = self._count_materialized_flows()
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(trace_registry, "_flow",
                                   side_effect=counted_flow):
                page = build_trace_timeline(
                    directory, project_id="proj-a", registry=registry,
                    topology=topology)
        self.assertEqual(len(materialized), trace_registry.MAX_EXPORT_FLOWS)
        self.assertLessEqual(len(materialized), 20_000)
        self.assertIs(page["diagnostics"]["flows_truncated"], True)
        self.assertEqual(page["pagination"]["total_flows"], 20101)

    def test_default_registry_and_custom_plugin_pagination(self):
        self.assertEqual(set(default_trace_lane_registry().list_plugins()),
                         set(BUILTIN_TRACE_PLUGINS))
        self.assertEqual(BUILTIN_TRACE_PLUGINS[0], "builtin.dispatch_telemetry")
        registry = TraceLaneRegistry()
        self.assertEqual(registry.list_plugins(), [])

        def collector(context):
            spans = []
            for index in range(3):
                spans.append(_span(
                    span_id=f"custom-{index}",
                    track_id="custom",
                    source_kind="mobile_turn",
                    source_record_id=f"rec-{index}",
                    ts_ms=100 + index,
                ))
            return {
                "tracks": [{"track_id": "custom", "label": "Custom"}],
                "spans": spans,
            }

        registry.register("test.custom", collector)
        self.assertEqual(registry.list_plugins(), ["test.custom"])
        with tempfile.TemporaryDirectory() as directory:
            first = build_trace_timeline(
                directory, project_id="proj-x", registry=registry, limit=2)
            self.assertEqual(len(first["spans"]), 2)
            self.assertEqual(first["pagination"]["total"], 3)
            self.assertEqual(first["pagination"]["offset"], 0)
            cursor = first["pagination"]["next_cursor"]
            self.assertTrue(cursor)
            second = build_trace_timeline(
                directory, project_id="proj-x", registry=registry,
                limit=2, cursor=cursor)
            self.assertEqual(len(second["spans"]), 1)
            self.assertEqual(second["pagination"]["offset"], 2)
            self.assertFalse(second["pagination"]["drifted"])
        # filter drift resets offset and reports reason
        first = build_trace_timeline(
            directory, project_id="proj-x", registry=registry, limit=1)
        drifted = build_trace_timeline(
            directory, project_id="proj-x", registry=registry, limit=1,
            cursor=first["pagination"]["next_cursor"],
            source_filter=["test.custom"])
        self.assertTrue(drifted["pagination"]["drifted"])
        self.assertEqual(drifted["pagination"]["offset"], 0)

    def test_telemetry_unlinked_corrupt_mobile_status_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            runtime = resolve_project_runtime_dir(root)
            runtime.mkdir(parents=True)
            telemetry = runtime / "dispatch-telemetry.jsonl"
            lines = [
                json.dumps({"ts": 10, "pool": "p", "model": "m1",
                            "role": "EXEC", "ok": True, "duration_ms": 5,
                            "dispatch_id": "d-match", "project_id": "proj-a",
                            "observed_model_id": "obs-1"}),
                json.dumps({"ts": 11, "pool": "p", "model": "m2",
                            "role": "EXEC", "ok": False, "duration_ms": None,
                            "dispatch_id": "d-other", "project_id": "proj-b"}),
                json.dumps({"ts": 12, "pool": "p", "model": "m3",
                            "role": "EXEC", "ok": True, "duration_ms": 7,
                            "dispatch_id": "d-legacy"}),
                "{broken json",
            ]
            telemetry.write_text("\n".join(lines) + "\n", encoding="utf-8")
            turns = resolve_turn_store_dir(root)
            turns.mkdir(parents=True, exist_ok=True)
            (turns / "t1.json").write_text(json.dumps({
                "turn_id": "t1", "status": "completed", "created_at": 20,
                "duration_ms": 3, "frozen_model_id": "m1",
            }), encoding="utf-8")
            (turns / "t2.json").write_text(json.dumps({
                "turn_id": "t2", "status": "queued", "created_at": 21,
            }), encoding="utf-8")
            (turns / "bad.json").write_text("{bad", encoding="utf-8")
            result = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            dispatch_spans = [
                span for span in result["spans"]
                if span["source_kind"] == "cli_dispatch"
            ]
            record_ids = {span["source_record_id"] for span in dispatch_spans}
            self.assertEqual(record_ids, {"d-match", "d-legacy"})
            legacy = next(s for s in dispatch_spans
                          if s["source_record_id"] == "d-legacy")
            self.assertTrue(legacy["unlinked"])
            match = next(s for s in dispatch_spans
                         if s["source_record_id"] == "d-match")
            self.assertEqual(match["observed_model_id"], "obs-1")
            self.assertEqual(match["configured_model"], "m1")
            self.assertEqual(result["diagnostics"]["dispatch_telemetry"],
                             {"corrupt": 1, "unlinked": 1, "unreadable": 0})
            self.assertEqual(result["diagnostics"]["mobile_turns"]["corrupt"], 1)
            turns_by_id = {
                span["source_record_id"]: span for span in result["spans"]
                if span["source_kind"] == "mobile_turn"
            }
            self.assertEqual(turns_by_id["t1"]["status"], "ok")
            self.assertEqual(turns_by_id["t2"]["status"], "not_started")
            self.assertNotIn("d-other", json.dumps(result))

    def test_cross_project_session_ledger_strict_filtering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "ledger.json"
            ledger = {
                "schema": "session-thread-ledger/1",
                "sessions": {
                    "sess-a": {
                        "session_id": "sess-a", "project_id": "proj-a",
                        "pool": "p", "model": "m", "permission_set": "readonly",
                        "revision": "r1", "registered_at": 10,
                    },
                    "sess-b": {
                        "session_id": "sess-b", "project_id": "proj-b",
                        "pool": "p", "model": "m", "permission_set": "readonly",
                        "revision": "r1", "registered_at": 11,
                    },
                },
                "links": [], "messages": [], "intents": [],
            }
            ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
            result = build_trace_timeline(
                root, project_id="proj-a",
                session_ledger_path=ledger_path,
                topology=_empty_topology(),
            )
            session_spans = [
                span for span in result["spans"]
                if span["source_kind"] == "session_ledger"
            ]
            self.assertEqual([s["source_record_id"] for s in session_spans],
                             ["sess-a"])
            self.assertNotIn("sess-b", json.dumps(result))

    def test_blind_r1_plan_isolation_for_all_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "plan-ledger.json"
            ledger = {
                "schema": "plan-cross-review-ledger/1",
                "plans": {
                    "plan-1": {
                        "plan_id": "plan-1",
                        "state": "r1_blind",
                        "required_seats": ["REVIEW-A", "REVIEW-B"],
                        "r1_submissions": [{
                            "seat": "REVIEW-A",
                            "origin_family": "fam-a",
                            "verdict": "CHANGES_REQUESTED",
                            "findings": [{
                                "finding_id": "F-SECRET-1",
                                "severity": "Blocker",
                                "category": "logic",
                                "claim": "secret claim text",
                                "evidence": "secret evidence text",
                                "suggested_fix": "secret fix text",
                            }],
                        }],
                    },
                },
                "receipts": {},
            }
            ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
            cases = (
                {"actor_role": "viewer"},
                {"actor_role": "operator"},
                {"actor_role": "reviewer", "actor_seat": "REVIEW-B",
                 "actor_family": "fam-b"},
            )
            for extra in cases:
                with self.subTest(role=extra["actor_role"]):
                    result = build_trace_timeline(
                        root, project_id="proj-a",
                        plan_ledger_path=ledger_path,
                        topology=_empty_topology(),
                        **extra,
                    )
                    rendered = json.dumps(result)
                    for forbidden in (
                        "F-SECRET-1", "secret claim text", "secret evidence text",
                        "secret fix text", "REVIEW-A", ":r1:",
                    ):
                        self.assertNotIn(forbidden, rendered)
                    plan_spans = [
                        span for span in result.get("spans", [])
                        if span["source_kind"] == "plan_review"
                    ]
                    self.assertLessEqual(len(plan_spans), 1)

    def test_topology_reuse_and_optional_trellis_integration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            topology = {
                "schema": "project-swimlane-topology/1",
                "project_id": "proj-a",
                "topology_source": "explicit_test",
                "nodes": [
                    {"id": "stage-api", "lane_id": "backend", "label": "API",
                     "status": "done"},
                    {"id": "stage-test", "lane_id": "qa", "label": "Tests",
                     "status": "in_progress"},
                ],
                "edges": [{"id": "e1", "from": "stage-api",
                           "to": "stage-test"}],
            }
            result = build_trace_timeline(
                root, project_id="proj-a", topology=topology)
            stage_spans = [
                span for span in result["spans"]
                if span["source_kind"] == "project_stage"
            ]
            self.assertEqual(
                {span["span_id"] for span in stage_spans},
                {"stage-api", "stage-test"},
            )
            self.assertEqual(
                {span["topology_node_id"] for span in stage_spans},
                {"stage-api", "stage-test"},
            )
            statuses = {span["span_id"]: span["status"] for span in stage_spans}
            self.assertEqual(statuses, {"stage-api": "ok",
                                        "stage-test": "running"})
            edge_flow = next(
                flow for flow in result["flows"]
                if flow["relation_type"] == "depends_on"
            )
            self.assertEqual(edge_flow["from_endpoint_id"], "stage-api")
            self.assertEqual(edge_flow["to_endpoint_id"], "stage-test")
            self.assertTrue(edge_flow["evidence_version"])
            spec = root / ".trellis" / "spec"
            spec.mkdir(parents=True)
            (spec / "overview.md").write_text("spec\n", encoding="utf-8")
            disabled = build_trace_timeline(
                root, project_id="proj-a", topology=topology,
                effective_config={"enabled_plugins": []})
            self.assertFalse(any(
                span["source_kind"] == "trellis_spec"
                for span in disabled["spans"]
            ))
            enabled = build_trace_timeline(
                root, project_id="proj-a", topology=topology,
                effective_config={"enabled_plugins": [TRELLIS_PLUGIN_ID]})
            trellis_spans = [
                span for span in enabled["spans"]
                if span["source_kind"] == "trellis_spec"
            ]
            self.assertTrue(any(
                span["source_record_id"] == ".trellis/spec/overview.md"
                for span in trellis_spans
            ))
            self.assertTrue(enabled["markers"])


class TraceAnalyticsClosureTests(unittest.TestCase):
    def test_derived_review_flow_budget_is_explicit_and_fail_closed(self):
        common = {"source_kind": "cli_dispatch", "project_id": "proj-a",
                  "slice_id": "slice-1", "wp_id": "wp-1"}
        sources = [dict(common, span_id=f"exec-{i}", ts_ms=1,
                        raw_detail={"role": "EXEC-E1"}) for i in range(100)]
        reviews = [dict(common, span_id=f"review-{i}", ts_ms=2,
                        raw_detail={"role": "REVIEW-1"}) for i in range(201)]
        diagnostics = {}
        flows = trace_registry._derive_review_flows(
            sources + reviews, limit=20000, diagnostics=diagnostics)
        self.assertEqual(len(flows), 20000)
        self.assertIs(diagnostics["flows_truncated"], True)
        self.assertIs(diagnostics["causal_flows_truncated"], True)
        with self.assertRaises(TraceTimelineError) as error:
            trace_registry._derive_review_flows(
                sources + reviews, limit=20000, fail_on_flow_limit=True)
        self.assertEqual(error.exception.code, "trace_export_too_large")

    def test_viewer_four_entry_points_zero_leak_and_flow_id_idempotent(self):
        payload = _sentinel_payload()
        redacted = redact_trace_timeline_for_viewer(payload)
        self.assertNotIn("SECRET_SENTINEL", json.dumps(redacted))
        spans = {span["span_id"]: span for span in redacted["spans"]}
        self.assertEqual(spans["s-cli"]["label"], "REVIEW")
        self.assertEqual(spans["s-watch"]["label"], "watched-exec")
        self.assertEqual(spans["s-mobile"]["label"], "Mobile turn")
        self.assertEqual(spans["s-plan"]["label"], "Plan review")
        for span in spans.values():
            for key in ("slice_id", "wp_id", "plan_id", "plan_anchor_digest"):
                self.assertNotIn(key, span)
        flow = redacted["flows"][0]
        self.assertRegex(flow["flow_id"], r"^flow:[0-9a-f]{12}$")
        self.assertEqual(flow["evidence_version"], "[redacted]")
        self.assertEqual(flow["relation_type"], "triggers")
        self.assertEqual(flow["from_endpoint_id"], "s-plan")
        self.assertEqual(flow["to_endpoint_id"], "s-cli")
        again = redact_trace_timeline_for_viewer(redacted)
        self.assertEqual(again["flows"][0]["flow_id"], flow["flow_id"])
        self.assertEqual(again["spans"][0]["label"], "REVIEW")
        trace = export_chrome_trace_json(payload, actor_role="viewer")
        self.assertNotIn("SECRET_SENTINEL", json.dumps(trace))
        flow_events = [
            event for event in trace["traceEvents"]
            if event["ph"] in ("s", "f")
        ]
        self.assertEqual({event["id"] for event in flow_events}, {flow["flow_id"]})
        retrace = export_chrome_trace_json(redacted, actor_role="viewer")
        retrace_ids = {
            event["id"] for event in retrace["traceEvents"]
            if event["ph"] in ("s", "f")
        }
        self.assertEqual(retrace_ids, {flow["flow_id"]})
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_dispatch_telemetry(root, [_telemetry_record(
                "dispatch-1", model="SECRET_SENTINEL-model",
                pool="SECRET_SENTINEL-pool", ts=25)])
            _write_mobile_turn(root, "turn-1", {
                "status": "completed", "created_at": 10, "started_at": 11,
                "finished_at": 12, "prompt": "SECRET_SENTINEL-prompt",
            })
            ledger = root / "plan-ledger.json"
            _write_json_file(ledger, {
                "schema": "plan-cross-review-ledger/1",
                "plans": {"plan-1": _plan_record(
                    "plan-1", "a" * 64, finalized_at=20, frozen_at=15)},
                "receipts": {},
            })
            timeline = build_trace_timeline(
                root, project_id="proj-a", actor_role="viewer",
                plan_ledger_path=ledger, topology=_empty_topology())
            self.assertNotIn("SECRET_SENTINEL", json.dumps(timeline))
            viewer_export = export_chrome_trace_json(
                timeline, actor_role="viewer")
            self.assertNotIn("SECRET_SENTINEL", json.dumps(viewer_export))
            ids = {
                event["id"] for event in viewer_export["traceEvents"]
                if event["ph"] in ("s", "f")
            }
            repeat_export = export_chrome_trace_json(
                timeline, actor_role="viewer")
            repeat_ids = {
                event["id"] for event in repeat_export["traceEvents"]
                if event["ph"] in ("s", "f")
            }
            self.assertEqual(ids, repeat_ids)

    def test_role_tracks_watched_exec_and_plugin_source_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_dispatch_telemetry(root, [
                _telemetry_record("d-exec", role="EXEC-E1", ts=100),
                _telemetry_record("d-review", role="REVIEW-1", ts=101),
                _telemetry_record("d-sup", role="SUP-1", ts=102),
                {
                    "ts": 103, "source_kind": "watched_exec",
                    "pool": "local-exec", "model": "watched-exec",
                    "role": "WATCHED-EXEC", "ok": True,
                    "duration_ms": 20, "dispatch_id": "watched-1",
                    "attempt_index": 1, "project_id": "proj-a",
                },
            ])
            result = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            tracks = {track["track_id"]: track for track in result["tracks"]}
            self.assertEqual(set(tracks), {
                "cli_dispatch:exec", "cli_dispatch:review",
                "cli_dispatch:supervision", "watched_exec",
            })
            self.assertEqual(tracks["cli_dispatch:exec"]["label"], "CLI Execution")
            self.assertEqual(tracks["cli_dispatch:review"]["label"], "CLI Review")
            self.assertEqual(
                tracks["cli_dispatch:supervision"]["label"], "CLI Supervision")
            self.assertEqual(tracks["watched_exec"]["label"], "Watched Exec")
            self.assertEqual(len(BUILTIN_TRACE_PLUGINS), 6)
            by_id = {span["source_record_id"]: span for span in result["spans"]}
            self.assertEqual(by_id["d-exec"]["track_id"], "cli_dispatch:exec")
            self.assertEqual(by_id["d-review"]["track_id"], "cli_dispatch:review")
            self.assertEqual(
                by_id["d-sup"]["track_id"], "cli_dispatch:supervision")
            watched = by_id["watched-1"]
            self.assertEqual(watched["track_id"], "watched_exec")
            self.assertEqual(watched["source_kind"], "watched_exec")
            self.assertFalse(watched["is_model_call"])
            watched_only = build_trace_timeline(
                root, project_id="proj-a", source_filter=["watched_exec"],
                topology=_empty_topology())
            self.assertEqual(
                {span["source_kind"] for span in watched_only["spans"]},
                {"watched_exec"})
            self.assertEqual(
                {track["track_id"] for track in watched_only["tracks"]},
                {"watched_exec"})
            cli_only = build_trace_timeline(
                root, project_id="proj-a", source_filter=["cli_dispatch"],
                topology=_empty_topology())
            self.assertEqual(
                {span["source_kind"] for span in cli_only["spans"]},
                {"cli_dispatch"})

    def test_latest_order_uses_completion_time_and_validates_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_mobile_turn(root, "turn-old", {
                "status": "completed", "created_at": 1, "started_at": 10,
                "finished_at": 20, "duration_ms": 10000,
            })
            _write_mobile_turn(root, "turn-new", {
                "status": "completed", "created_at": 1, "started_at": 2,
                "finished_at": 100, "duration_ms": 98000,
            })
            _write_mobile_turn(root, "turn-queued", {
                "status": "queued", "created_at": 5,
            })
            registry = default_trace_lane_registry()

            def untimed(context):
                return {
                    "tracks": [{"track_id": "untimed", "label": "Untimed"}],
                    "spans": [_span(
                        span_id="untimed-1", track_id="untimed",
                        source_kind="cli_dispatch", source_record_id="untimed-1",
                        status="ok", ts_ms=0, duration_ms=None,
                        project_id="proj-a")],
                }

            registry.register("test.untimed", untimed)
            first = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(),
                registry=registry, order="latest", limit=1)
            self.assertEqual(first["spans"][0]["source_record_id"], "turn-new")
            full = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(),
                registry=registry, order="latest", limit=50)
            ordered = [span["source_record_id"] for span in full["spans"]]
            self.assertEqual(ordered[0], "turn-new")
            self.assertEqual(ordered[-1], "untimed-1")
            self.assertLess(
                ordered.index("turn-new"), ordered.index("turn-old"))
            self.assertLess(
                ordered.index("turn-old"), ordered.index("turn-queued"))
            asc = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(),
                registry=registry)
            self.assertNotEqual(asc["filter_digest"], full["filter_digest"])
            with self.assertRaises(TraceTimelineError) as caught:
                build_trace_timeline(
                    root, project_id="proj-a", order="sideways")
            self.assertEqual(caught.exception.code, "invalid_trace_order")

    def test_merged_ledger_33_dirs_conflict_and_trigger_disambiguation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            sha_a, sha_b = "a" * 64, "b" * 64
            plan_id = "plan-conflict"
            _write_request_dir(
                root, "req-00", {
                    plan_id: _plan_record(plan_id, sha_a, finalized_at=1000),
                }, _approval_receipt(plan_id, sha_a), index=0)
            for index in range(1, 32):
                _write_request_dir(
                    root, f"req-{index:02d}", None, None, index=index)
            _write_request_dir(
                root, "req-32", {
                    plan_id: _plan_record(plan_id, sha_b, finalized_at=2000),
                }, _approval_receipt(plan_id, sha_b), index=32)
            merged = load_merged_plan_review_ledger(root)
            self.assertEqual(merged["total_request_dirs"], 33)
            self.assertEqual(merged["scanned_dirs"], 33)
            self.assertTrue(merged["complete_scan"])
            self.assertEqual(merged["conflicting_plan_ids"], [plan_id])
            self.assertEqual(len(merged["entries"]), 2)
            self.assertEqual(len(merged["versions_by_plan_id"][plan_id]), 2)
            self.assertIn(
                "plan_id_version_conflict", json.dumps(merged["diagnostics"]))
            _write_dispatch_telemetry(root, [
                _telemetry_record(
                    "exec-plain", ts=3000, plan_id=plan_id),
                _telemetry_record(
                    "exec-a", ts=3001, plan_id=plan_id,
                    plan_anchor_digest=sha_a),
                _telemetry_record(
                    "exec-b", ts=3002, plan_anchor_digest=sha_b),
            ])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            diagnostics = timeline["diagnostics"]["plan_cross_review"]
            self.assertIn("plan_id_version_conflict", diagnostics["warnings"])
            plan_spans = [
                span for span in timeline["spans"]
                if span["source_kind"] == "plan_review"
            ]
            self.assertEqual(len(plan_spans), 2)
            self.assertEqual(len({span["span_id"] for span in plan_spans}), 2)
            by_sha = {
                span["raw_detail"]["plan_sha256"]: span
                for span in plan_spans
            }
            spans_by_id = {
                span["source_record_id"]: span
                for span in timeline["spans"]
                if span["source_kind"] == "cli_dispatch"
            }
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            self.assertFalse(any(
                flow["to_endpoint_id"] == spans_by_id["exec-plain"]["span_id"]
                for flow in triggers
            ))
            link_a = [
                flow for flow in triggers
                if flow["to_endpoint_id"] == spans_by_id["exec-a"]["span_id"]
            ]
            self.assertEqual(len(link_a), 1)
            self.assertEqual(
                link_a[0]["from_endpoint_id"], by_sha[sha_a]["span_id"])
            link_b = [
                flow for flow in triggers
                if flow["to_endpoint_id"] == spans_by_id["exec-b"]["span_id"]
            ]
            self.assertEqual(len(link_b), 1)
            self.assertEqual(
                link_b[0]["from_endpoint_id"], by_sha[sha_b]["span_id"])

    def test_33rd_dir_latest_plan_in_latest_timeline_export_and_triggers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            old_sha, new_sha = "1" * 64, "2" * 64
            old_id, new_id = "plan-old", "plan-new"
            _write_request_dir(
                root, "req-00-old", {
                    old_id: _plan_record(
                        old_id, old_sha, finalized_at=1000, frozen_at=900),
                }, _approval_receipt(old_id, old_sha), index=0)
            for index in range(1, 32):
                _write_request_dir(
                    root, f"req-{index:02d}", None, None, index=index)
            _write_request_dir(
                root, "req-32-latest", {
                    new_id: _plan_record(
                        new_id, new_sha, finalized_at=5000, frozen_at=4000),
                }, _approval_receipt(new_id, new_sha), index=32)
            merged = load_merged_plan_review_ledger(root)
            self.assertEqual(merged["total_request_dirs"], 33)
            self.assertIn(new_id, merged["plans"])
            _write_dispatch_telemetry(root, [_telemetry_record(
                "exec-latest", ts=6000, plan_id=new_id,
                plan_anchor_digest=new_sha)])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(),
                order="latest")
            plan_spans = [
                span for span in timeline["spans"]
                if span["source_kind"] == "plan_review"
            ]
            latest_span = next(
                span for span in plan_spans
                if span["source_record_id"] == new_id)
            older_span = next(
                span for span in plan_spans
                if span["source_record_id"] == old_id)
            self.assertLess(
                timeline["spans"].index(latest_span),
                timeline["spans"].index(older_span))
            first_page = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(),
                order="latest", source_filter=["plan_review"], limit=1)
            self.assertEqual(
                first_page["spans"][0]["source_record_id"], new_id)
            exec_span = next(
                span for span in timeline["spans"]
                if span["source_record_id"] == "exec-latest")
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            self.assertTrue(any(
                flow["from_endpoint_id"] == latest_span["span_id"]
                and flow["to_endpoint_id"] == exec_span["span_id"]
                for flow in triggers
            ))
            exported = export_chrome_trace_json(timeline, actor_role="operator")
            self.assertTrue(any(
                event.get("args", {}).get("span_id") == latest_span["span_id"]
                and "Plan" in event.get("name", "")
                for event in exported["traceEvents"]
            ))

    def test_trigger_negative_guards_binding_time_state_and_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            sha_a, sha_other = "a" * 64, "9" * 64
            plan_id, sup_id, bad_id = "plan-ok", "plan-sup", "plan-bad"
            _write_request_dir(
                root, "req-00", {
                    plan_id: _plan_record(plan_id, sha_a, finalized_at=1000),
                }, _approval_receipt(plan_id, sha_a), index=0)
            _write_request_dir(
                root, "req-01", {
                    sup_id: _plan_record(
                        sup_id, "c" * 64, state="superseded",
                        finalized_at=1000),
                }, None, index=1)
            _write_request_dir(
                root, "req-02", {
                    bad_id: _plan_record(bad_id, "d" * 64, finalized_at=1000),
                }, _approval_receipt(bad_id, sha_other), index=2)
            merged = load_merged_plan_review_ledger(root)
            mismatches = merged["diagnostics"]["receipt_mismatches"]
            self.assertTrue(any(
                item["code"] == "plan_receipt_mismatch"
                for item in mismatches))
            self.assertNotIn(
                "approval_receipt", merged["plans"][bad_id])
            _write_dispatch_telemetry(root, [
                _telemetry_record(
                    "exec-conflict", ts=2000, plan_id=plan_id,
                    plan_anchor_digest=sha_other),
                _telemetry_record(
                    "exec-before", ts=500, plan_id=plan_id,
                    plan_anchor_digest=sha_a),
                _telemetry_record(
                    "exec-superseded", ts=2000, plan_id=sup_id,
                    plan_anchor_digest="c" * 64),
                _telemetry_record(
                    "exec-bad-receipt", ts=2000, plan_id=bad_id,
                    plan_anchor_digest="d" * 64),
            ])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            span_ids = {
                span["source_record_id"]: span["span_id"]
                for span in timeline["spans"]
                if span["source_kind"] == "cli_dispatch"
            }
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            for dispatch_id in (
                    "exec-conflict", "exec-before", "exec-superseded",
                    "exec-bad-receipt"):
                self.assertFalse(any(
                    flow["to_endpoint_id"] == span_ids[dispatch_id]
                    for flow in triggers), dispatch_id)
            self.assertIn(
                "plan_binding_conflict",
                timeline["diagnostics"]["plan_cross_review"]["warnings"])

    def test_incomplete_scan_fail_closed_requires_exact_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            sha = "a" * 64
            plan_id = "plan-only"
            _write_request_dir(
                root, "req-00", {
                    plan_id: _plan_record(plan_id, sha, finalized_at=1000),
                }, _approval_receipt(plan_id, sha), index=0)
            _write_request_dir(root, "req-01", None, None, index=1)
            truncated = load_merged_plan_review_ledger(
                root, max_total_dirs=1)
            self.assertFalse(truncated["complete_scan"])
            self.assertIn(
                "plan_ledger_scan_truncated",
                truncated["diagnostics"]["warnings"])
            _write_dispatch_telemetry(root, [
                _telemetry_record("exec-plain", ts=2000, plan_id=plan_id),
                _telemetry_record(
                    "exec-digest", ts=2001, plan_id=plan_id,
                    plan_anchor_digest=sha),
            ])
            with mock.patch(
                "synodx.telemetry.trace.trace_lane_registry."
                "load_merged_plan_review_ledger",
                return_value=truncated,
            ):
                timeline = build_trace_timeline(
                    root, project_id="proj-a", topology=_empty_topology())
            span_ids = {
                span["source_record_id"]: span["span_id"]
                for span in timeline["spans"]
                if span["source_kind"] == "cli_dispatch"
            }
            plan_span = next(
                span for span in timeline["spans"]
                if span["source_kind"] == "plan_review")
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            self.assertFalse(any(
                flow["to_endpoint_id"] == span_ids["exec-plain"]
                for flow in triggers))
            self.assertTrue(any(
                flow["from_endpoint_id"] == plan_span["span_id"]
                and flow["to_endpoint_id"] == span_ids["exec-digest"]
                for flow in triggers))
            diag = timeline["diagnostics"]["plan_cross_review"]
            self.assertFalse(diag["complete_scan"])
            self.assertIn("plan_ledger_scan_truncated", diag["warnings"])

    def test_review_flows_same_wp_and_post_pagination_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_dispatch_telemetry(root, [
                _telemetry_record(
                    "exec-wp1", ts=10, slice_id="slice-1", wp_id="wp-1"),
                _telemetry_record(
                    "audit-wp1", role="REVIEW-1", ts=20,
                    slice_id="slice-1", wp_id="wp-1"),
                _telemetry_record(
                    "exec-wp2", ts=11, slice_id="slice-1", wp_id="wp-2"),
                _telemetry_record(
                    "audit-wp2", role="SUP-1", ts=21,
                    slice_id="slice-1", wp_id="wp-2"),
            ])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            spans = {
                span["source_record_id"]: span
                for span in timeline["spans"]
                if span["source_kind"] == "cli_dispatch"
            }
            reviews = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "reviews"
            ]
            pairs = {
                (flow["from_endpoint_id"], flow["to_endpoint_id"])
                for flow in reviews
            }
            expected = {
                (spans["exec-wp1"]["span_id"], spans["audit-wp1"]["span_id"]),
                (spans["exec-wp2"]["span_id"], spans["audit-wp2"]["span_id"]),
            }
            self.assertEqual(pairs, expected)
            before = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "reviews"
            ]
            self.assertEqual(len(before), len(expected))
            page = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology(), limit=1)
            self.assertEqual(len(page["spans"]), 1)
            page_ids = {span["span_id"] for span in page["spans"]}
            self.assertTrue(all(
                flow["from_endpoint_id"] in page_ids
                and flow["to_endpoint_id"] in page_ids
                for flow in page["flows"]
            ))
            self.assertEqual(page["flows"], [])

    def test_full_export_retains_201_review_edges(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            records = [_telemetry_record(
                "exec-one", ts=10, slice_id="slice-1", wp_id="wp-1")]
            records.extend(_telemetry_record(
                f"review-{index}", role="REVIEW-1", ts=20 + index,
                slice_id="slice-1", wp_id="wp-1") for index in range(201))
            _write_dispatch_telemetry(root, records)
            timeline = trace_registry.build_trace_timeline_export(
                root, project_id="proj-a", topology=_empty_topology())
            spans = {span["source_record_id"]: span["span_id"]
                     for span in timeline["spans"]}
            reviews = [flow for flow in timeline["flows"]
                       if flow["relation_type"] == "reviews"]
            self.assertEqual(len(reviews), 201)
            self.assertIn((spans["exec-one"], spans["review-200"]), {
                (flow["from_endpoint_id"], flow["to_endpoint_id"])
                for flow in reviews})

    def test_corrupt_and_unreadable_ledgers_fail_closed_scan_and_triggers(self):
        for anomaly in ("corrupt", "unreadable"):
            with self.subTest(anomaly=anomaly), \
                    tempfile.TemporaryDirectory() as directory:
                root = _prepare_project_root(Path(directory))
                sha = "a" * 64
                plan_id = "plan-good"
                _write_request_dir(
                    root, "req-good",
                    {plan_id: _plan_record(plan_id, sha, finalized_at=1000)},
                    _approval_receipt(plan_id, sha), index=1)
                bad_dir = root / "coordination" / "requests" / "req-bad"
                bad_dir.mkdir(parents=True)
                ledger_path = bad_dir / "plan-review-ledger.json"
                if anomaly == "corrupt":
                    ledger_path.write_text("{broken", encoding="utf-8")
                else:
                    ledger_path.mkdir()
                merged = load_merged_plan_review_ledger(root)
                self.assertFalse(merged["complete_scan"])
                diagnostics = merged["diagnostics"]
                self.assertIn(
                    "plan_ledger_scan_incomplete", diagnostics["warnings"])
                self.assertNotIn(
                    "plan_ledger_scan_truncated", diagnostics["warnings"])
                if anomaly == "corrupt":
                    self.assertEqual(diagnostics["corrupt"], 1)
                else:
                    self.assertEqual(diagnostics["unreadable"], 1)
                _write_dispatch_telemetry(root, [_telemetry_record(
                    "exec-plain", ts=2000, plan_id=plan_id)])
                timeline = build_trace_timeline(
                    root, project_id="proj-a", topology=_empty_topology())
                triggers = [
                    flow for flow in timeline["flows"]
                    if flow["relation_type"] == "triggers"
                ]
                self.assertEqual(triggers, [])
                diag = timeline["diagnostics"]["plan_cross_review"]
                self.assertFalse(diag["complete_scan"])
                self.assertIn("plan_ledger_scan_incomplete", diag["warnings"])

    def test_null_json_request_and_primary_ledgers_fail_closed(self):
        for target in ("request", "primary"):
            with self.subTest(target=target), \
                    tempfile.TemporaryDirectory() as directory:
                root = _prepare_project_root(Path(directory))
                sha = "a" * 64
                plan_id = "plan-good"
                _write_request_dir(
                    root, "req-good",
                    {plan_id: _plan_record(plan_id, sha, finalized_at=1000)},
                    _approval_receipt(plan_id, sha), index=1)
                primary_path = (
                    root / ".synodx" / "plan-cross-review-ledger.json")
                if target == "request":
                    bad_dir = (
                        root / "coordination" / "requests" / "req-null")
                    bad_dir.mkdir(parents=True)
                    (bad_dir / "plan-review-ledger.json").write_text(
                        "null", encoding="utf-8")
                else:
                    primary_path.parent.mkdir(parents=True, exist_ok=True)
                    primary_path.write_text("null", encoding="utf-8")
                merged = load_merged_plan_review_ledger(
                    root,
                    primary_ledger_path=(
                        primary_path if target == "primary" else None))
                diagnostics = merged["diagnostics"]
                self.assertGreaterEqual(diagnostics["corrupt"], 1)
                self.assertIs(merged["complete_scan"], False)
                self.assertIn(
                    "plan_ledger_scan_incomplete", diagnostics["warnings"])
                _write_dispatch_telemetry(root, [_telemetry_record(
                    "exec-plain", ts=2000, plan_id=plan_id)])
                timeline = build_trace_timeline(
                    root, project_id="proj-a",
                    plan_ledger_path=(
                        primary_path if target == "primary" else None),
                    topology=_empty_topology())
                triggers = [
                    flow for flow in timeline["flows"]
                    if flow["relation_type"] == "triggers"
                ]
                self.assertEqual(triggers, [])
                diag = timeline["diagnostics"]["plan_cross_review"]
                self.assertGreaterEqual(diag["corrupt"], 1)
                self.assertIs(diag["complete_scan"], False)
                self.assertIn(
                    "plan_ledger_scan_incomplete", diag["warnings"])


_TRACE_VIEWER_TRACK_MAP = {
    "cli_dispatch:exec": ("vt1", "轨道 1"),
    "cli_dispatch:review": ("vt2", "轨道 2"),
    "cli_dispatch:supervision": ("vt3", "轨道 3"),
}
_TRACE_VIEWER_SPAN_FIELDS = (
    "span_id", "node_id", "track_id", "status",
    "ts_ms", "duration_ms", "label",
)
_TRACE_VIEWER_CASE_NAMES = ("viewer_redacted", "viewer_completed")


def _normalize_viewer_tracks_and_spans(body: dict) -> None:
    """Map legacy cli_dispatch tracks to the redacted vt1/vt2/vt3 shape."""
    tracks = body.get("tracks") or []
    spans = body.get("spans") or []
    if not any(
        str(t.get("track_id", "")).startswith("cli_dispatch:")
        for t in tracks if isinstance(t, dict)
    ):
        return
    track_labels: dict[str, str] = {}
    redacted_tracks = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        old_id = str(track.get("track_id", ""))
        mapped = _TRACE_VIEWER_TRACK_MAP.get(old_id)
        if mapped is not None:
            track_labels[old_id] = mapped[0]
            redacted_tracks.append({"track_id": mapped[0], "label": mapped[1]})
        else:
            redacted_tracks.append({
                "track_id": old_id,
                "label": track.get("label", old_id),
            })
    redacted_spans = []
    for span in spans:
        if not isinstance(span, dict):
            continue
        clean = {k: span[k] for k in _TRACE_VIEWER_SPAN_FIELDS if k in span}
        old_track = str(span.get("track_id", ""))
        clean["track_id"] = track_labels.get(old_track, old_track)
        redacted_spans.append(clean)
    body["tracks"] = redacted_tracks
    body["spans"] = redacted_spans


def _normalize_trace_task_case(case: dict) -> dict:
    """Fill legacy fixture visibility_epoch and viewer redaction in memory."""
    body = dict(case["body"])
    if "visibility_epoch" not in body:
        if body.get("project_id") == "demo-b":
            body["visibility_epoch"] = "public-b"
        elif case["name"] in _TRACE_VIEWER_CASE_NAMES:
            body["visibility_epoch"] = "public-v"
        else:
            body["visibility_epoch"] = "public-a"
    if case["name"] in _TRACE_VIEWER_CASE_NAMES:
        _normalize_viewer_tracks_and_spans(body)
    return body


class TestTraceTaskGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fixture_path = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "trace-joint-example.json"
        )
        raw = json.loads(fixture_path.read_text(encoding="utf-8"))
        cls.cases = {
            item["name"]: _normalize_trace_task_case(item)
            for item in raw["cases"]
        }

    def _merged_completed_detail(self) -> dict:
        completed = json.loads(json.dumps(self.cases["completed"]))
        completed_next = json.loads(
            json.dumps(self.cases["completed_next"])
        )
        detail = dict(completed)
        detail["spans"] = list(completed["spans"]) + list(
            completed_next["spans"]
        )
        detail["flows"] = []
        return detail

    def test_paginate_task_graph_pages_and_flows(self):
        from synodx.policy.trace.trace_timeline_contract import paginate_trace_task_graph

        detail = self._merged_completed_detail()
        page1 = paginate_trace_task_graph(
            detail, limit=5, order="asc", cursor=None, actor_role="owner"
        )
        self.assertIsInstance(page1, dict)
        self.assertEqual(page1["schema"], "synodx-trace-task-timeline/1")
        self.assertEqual(page1["task"], detail["task"])
        self.assertEqual(page1["dag"]["nodes"], detail["dag"]["nodes"])
        self.assertEqual(page1["dag"]["edges"], detail["dag"]["edges"])
        self.assertEqual(len(page1["spans"]), 5)
        cursor2 = page1["pagination"]["next_cursor"]
        self.assertTrue(cursor2)

        page2 = paginate_trace_task_graph(
            detail, limit=5, order="asc", cursor=cursor2, actor_role="owner"
        )
        self.assertIsInstance(page2, dict)
        self.assertEqual(page2["schema"], "synodx-trace-task-timeline/1")
        self.assertEqual(page2["task"], detail["task"])
        self.assertEqual(page2["dag"]["nodes"], detail["dag"]["nodes"])
        self.assertEqual(page2["dag"]["edges"], detail["dag"]["edges"])
        self.assertEqual(len(page1["spans"]) + len(page2["spans"]), 7)

        p1_ids = {s["span_id"] for s in page1["spans"]}
        p2_ids = {s["span_id"] for s in page2["spans"]}
        for flow in page1["flows"]:
            self.assertIn(flow["from_endpoint_id"], p1_ids)
            self.assertIn(flow["to_endpoint_id"], p1_ids)
        for flow in page2["flows"]:
            self.assertIn(flow["from_endpoint_id"], p2_ids)
            self.assertIn(flow["to_endpoint_id"], p2_ids)
        cross_page_flows = [
            f for f in (page1["flows"] + page2["flows"])
            if f.get("flow_id") == "f5"
        ]
        self.assertEqual(cross_page_flows, [])

    def test_export_chrome_trace_from_task_graph_uses_dag_edges(self):
        from synodx.policy.trace.trace_timeline_contract import export_chrome_trace_from_task_graph, paginate_trace_task_graph

        detail = self._merged_completed_detail()
        trace = export_chrome_trace_from_task_graph(
            detail,
            projection_revision="d-2",
            order="asc",
            actor_role="owner",
        )
        self.assertEqual(trace["visibility_epoch"], "public-a")
        self.assertIn("task_scope", trace)
        events = trace["traceEvents"]
        x_events = [e for e in events if e.get("ph") == "X"]
        self.assertEqual(len(x_events), 7)

        p1 = paginate_trace_task_graph(
            detail, limit=5, order="asc", cursor=None, actor_role="owner"
        )
        p2 = paginate_trace_task_graph(
            detail, limit=5, order="asc",
            cursor=p1["pagination"]["next_cursor"], actor_role="owner",
        )
        p1_ids = {s["span_id"] for s in p1["spans"]}
        p2_ids = {s["span_id"] for s in p2["spans"]}
        x_span_ids = [e.get("args", {}).get("span_id") for e in x_events]
        self.assertEqual(set(x_span_ids), p1_ids | p2_ids)
        self.assertEqual(len(x_span_ids), len(p1_ids | p2_ids))

        flow_events = [e for e in events if e.get("ph") in ("s", "f")]
        expected_ids = {f"f{i}" for i in range(1, 7)}
        self.assertEqual({e["id"] for e in flow_events}, expected_ids)
        for fid in expected_ids:
            phases = {e["ph"] for e in flow_events if e["id"] == fid}
            self.assertEqual(phases, {"s", "f"})

    def test_viewer_allowlist_source_filter_and_task_errors(self):
        from synodx.policy.trace.trace_timeline_contract import TraceTaskError, export_chrome_trace_from_task_graph, paginate_trace_task_graph

        viewer_detail = json.loads(
            json.dumps(self.cases["viewer_completed"])
        )
        viewer_detail["flows"] = []
        page = paginate_trace_task_graph(
            viewer_detail,
            limit=5,
            order="asc",
            cursor=None,
            actor_role="viewer",
        )
        self.assertEqual(page["schema"], "synodx-trace-task-timeline/1")
        exported = export_chrome_trace_from_task_graph(
            viewer_detail,
            projection_revision="v-2",
            order="asc",
            actor_role="viewer",
        )
        self.assertEqual(exported["visibility_epoch"], "public-v")

        detail = self._merged_completed_detail()
        with self.assertRaises(TraceTaskError) as filter_err:
            paginate_trace_task_graph(
                detail,
                limit=5,
                order="asc",
                cursor=None,
                actor_role="viewer",
                source_filter=["cli_dispatch"],
            )
        self.assertEqual(filter_err.exception.status, 400)
        self.assertTrue(filter_err.exception.code)

        other_task = json.loads(json.dumps(self.cases["completed"]))
        other_task["task"]["task_key"] = "t-other"
        other_task["flows"] = []
        page1 = paginate_trace_task_graph(
            detail, limit=5, order="asc", cursor=None, actor_role="owner"
        )
        with self.assertRaises(TraceTaskError) as cursor_err:
            paginate_trace_task_graph(
                other_task,
                limit=5,
                order="asc",
                cursor=page1["pagination"]["next_cursor"],
                actor_role="owner",
            )
        self.assertEqual(cursor_err.exception.status, 400)
        self.assertTrue(cursor_err.exception.code)

        drifted = json.loads(json.dumps(detail))
        drifted["projection_revision"] = "d-999"
        with self.assertRaises(TraceTaskError) as drift_err:
            paginate_trace_task_graph(
                drifted,
                limit=5,
                order="asc",
                cursor=page1["pagination"]["next_cursor"],
                actor_role="owner",
            )
        self.assertEqual(drift_err.exception.status, 409)
        self.assertTrue(drift_err.exception.code)

    def test_adjacent_receipt_plan_id_mismatch_blocks_triggers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            sha = "a" * 64
            plan_id = "plan-P"
            _write_request_dir(
                root, "req-mismatch", {
                    plan_id: _plan_record(plan_id, sha, finalized_at=1000),
                }, _approval_receipt("plan-Q", sha), index=0)
            merged = load_merged_plan_review_ledger(root)
            mismatches = merged["diagnostics"]["receipt_mismatches"]
            self.assertTrue(any(
                item["code"] == "plan_receipt_mismatch"
                for item in mismatches))
            self.assertIn(
                "plan_receipt_mismatch", merged["diagnostics"]["warnings"])
            plan = merged["plans"][plan_id]
            self.assertTrue(plan.get("approval_receipt_mismatch"))
            self.assertNotIn("approval_receipt", plan)
            _write_dispatch_telemetry(root, [_telemetry_record(
                "exec-approved", ts=2000, plan_id=plan_id,
                plan_anchor_digest=sha)])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            self.assertEqual(triggers, [])
            self.assertIn(
                "plan_receipt_mismatch",
                timeline["diagnostics"]["plan_cross_review"]["warnings"])

    def test_ledger_multi_version_receipt_matches_approved_variant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            old_sha, new_sha = "1" * 64, "2" * 64
            old_id, new_id = "plan-old-v10", "plan-new-v15"
            plans = {
                old_id: _plan_record(
                    old_id, old_sha, state="superseded", finalized_at=1000),
                new_id: _plan_record(
                    new_id, new_sha, state="approved", finalized_at=2000),
            }
            _write_request_dir(
                root, "req-versions", plans,
                _approval_receipt(new_id, new_sha), index=0)
            merged = load_merged_plan_review_ledger(root)
            self.assertTrue(merged["complete_scan"])
            self.assertEqual(
                merged["diagnostics"]["receipt_mismatches"], [])
            self.assertNotIn(
                "plan_receipt_mismatch", merged["diagnostics"]["warnings"])
            self.assertFalse(
                merged["plans"][old_id].get("approval_receipt_mismatch"))
            self.assertFalse(
                merged["plans"][new_id].get("approval_receipt_mismatch"))
            self.assertIn("approval_receipt", merged["plans"][new_id])
            _write_dispatch_telemetry(root, [_telemetry_record(
                "exec-new", ts=3000, plan_id=new_id,
                plan_anchor_digest=new_sha)])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            plan_span = next(
                span for span in timeline["spans"]
                if span["source_kind"] == "plan_review"
                and span["source_record_id"] == new_id)
            exec_span = next(
                span for span in timeline["spans"]
                if span["source_record_id"] == "exec-new")
            triggers = [
                flow for flow in timeline["flows"]
                if flow["relation_type"] == "triggers"
            ]
            self.assertTrue(any(
                flow["from_endpoint_id"] == plan_span["span_id"]
                and flow["to_endpoint_id"] == exec_span["span_id"]
                for flow in triggers))

    def test_viewer_conflict_plan_span_id_hides_sha_and_is_idempotent(self):
        sha_a, sha_b = "a" * 64, "b" * 64
        plan_id = "plan-conflict"
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_request_dir(
                root, "req-a", {
                    plan_id: _plan_record(
                        plan_id, sha_a, state="r1_blind", finalized_at=1000),
                }, None, index=0)
            _write_request_dir(
                root, "req-b", {
                    plan_id: _plan_record(
                        plan_id, sha_b, state="r1_blind", finalized_at=2000),
                }, None, index=1)
            timeline = build_trace_timeline(
                root, project_id="proj-a", actor_role="viewer",
                topology=_empty_topology())
            plan_spans = [
                span for span in timeline["spans"]
                if span["source_kind"] == "plan_review"
            ]
            self.assertEqual(len(plan_spans), 2)
            dumped = json.dumps(timeline)
            for prefix in (sha_a[:12], sha_b[:12]):
                self.assertNotIn(prefix, dumped)
            for span in plan_spans:
                self.assertRegex(span["span_id"], r"^plan-v:[0-9a-f]{12}$")
            self.assertEqual(
                redact_trace_timeline_for_viewer(timeline), timeline)
            viewer_export = export_chrome_trace_json(
                timeline, actor_role="viewer")
            exported = json.dumps(viewer_export)
            for prefix in (sha_a[:12], sha_b[:12]):
                self.assertNotIn(prefix, exported)
        root_a = f"plan:{plan_id}:{sha_a[:12]}"
        child_a = f"{root_a}:r1:REVIEW-1:0"
        root_b = f"plan:{plan_id}:{sha_b[:12]}"

        def span(span_id: str) -> dict:
            return {
                "span_id": span_id, "track_id": "plan_cross_review",
                "source_kind": "plan_review", "source_record_id": plan_id,
                "label": "Plan review", "status": "ok", "ts_ms": 1,
            }

        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev",
            "tracks": [], "markers": [], "diagnostics": {},
            "spans": [span(root_a), span(child_a), span(root_b)],
            "flows": [
                {"flow_id": f"plan-flow:{plan_id}:{sha_a[:12]}:r1:0",
                 "relation_type": "reviews",
                 "from_endpoint_id": root_a,
                 "to_endpoint_id": child_a,
                 "evidence_version": "v"},
                {"flow_id": f"plan-flow:{plan_id}:{sha_b[:12]}:r1:0",
                 "relation_type": "reviews",
                 "from_endpoint_id": root_b,
                 "to_endpoint_id": child_a,
                 "evidence_version": "v"},
            ],
        }
        redacted = redact_trace_timeline_for_viewer(payload)
        redacted_dump = json.dumps(redacted)
        for prefix in (sha_a[:12], sha_b[:12]):
            self.assertNotIn(prefix, redacted_dump)
        redacted_ids = {span["span_id"] for span in redacted["spans"]}
        for flow in redacted["flows"]:
            self.assertIn(flow["from_endpoint_id"], redacted_ids)
            self.assertIn(flow["to_endpoint_id"], redacted_ids)
        self.assertEqual(
            redact_trace_timeline_for_viewer(redacted), redacted)
        synthetic_export = export_chrome_trace_json(
            payload, actor_role="viewer")
        synthetic_dump = json.dumps(synthetic_export)
        for prefix in (sha_a[:12], sha_b[:12]):
            self.assertNotIn(prefix, synthetic_dump)


def _semantic_plan_text(version: str, wp_t3_title: str) -> str:
    return (
        f"# 冻结实施计划 {version}：语义切片\n\n"
        "## 工作包\n\n"
        "### WP-T1：基础模块清理（2 文件）\n"
        f"### WP-T3：{wp_t3_title}（6 文件）\n"
        "### __integration__：显式集成联调\n"
    )


def _make_semantic_request(root: Path, name: str, *, versions: int = 6) -> dict:
    base = root / "coordination" / "requests" / name
    base.mkdir(parents=True, exist_ok=True)
    plans, shas, titles = {}, {}, {}
    for index in range(versions):
        version = f"v1.{index}"
        plan_id = f"{name}-{version}"
        title = f"工作包 T3 版本 {version}"
        text = _semantic_plan_text(version, title)
        path = base / f"plan-frozen-{version}.md"
        path.write_text(text, encoding="utf-8")
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        shas[version] = sha
        titles[version] = title
        plans[plan_id] = {
            "plan_id": plan_id, "state": "approved" if index == versions - 1
            else "superseded", "anchor": {"plan_sha256": sha},
        }
    _write_json_file(base / "plan-review-ledger.json", {
        "schema": "plan-cross-review-ledger/1",
        "plans": plans, "receipts": {},
    })
    last_version = f"v1.{versions - 1}"
    last_plan_id = f"{name}-{last_version}"
    _write_json_file(base / "plan-approval-receipt.json", {
        "schema": "plan-approval-receipt/1", "status": "approved",
        "plan_id": last_plan_id, "plan_sha256": shas[last_version],
    })
    return {
        "base": base, "plans": plans, "shas": shas, "titles": titles,
        "last_version": last_version, "last_plan_id": last_plan_id,
        "last_sha": shas[last_version],
    }


def _make_slice_approved_request(root: Path, name: str, *, slice_id: str,
                                 wp_title: str) -> dict:
    """Create one request dir with an approved plan declaring a real slice_id."""
    base = root / "coordination" / "requests" / name
    base.mkdir(parents=True, exist_ok=True)
    plan_id = f"{name}-v1.0"
    text = (
        f"# 已批准方案：{name}\n\n"
        f"slice_id: {slice_id}\n\n"
        "## 工作包\n\n"
        f"### WP-T3：{wp_title}（2 文件）\n"
    )
    path = base / "plan-frozen-v1.0.md"
    path.write_text(text, encoding="utf-8")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    _write_json_file(base / "plan-review-ledger.json", {
        "schema": "plan-cross-review-ledger/1",
        "plans": {plan_id: {
            "plan_id": plan_id, "state": "approved",
            "anchor": {"plan_sha256": sha},
        }},
        "receipts": {},
    })
    _write_json_file(base / "plan-approval-receipt.json", {
        "schema": "plan-approval-receipt/1", "status": "approved",
        "plan_id": plan_id, "plan_sha256": sha,
    })
    return {"base": base, "plan_id": plan_id, "sha": sha, "wp_title": wp_title}


def _write_manifest(root: Path, base: Path, *, commits: list,
                    plan_sha: str, plan_file: str) -> Path:
    path = base / "dispatch-manifest.json"
    _write_json_file(path, {
        "schema": "dispatch-governance-manifest/1",
        "slice_id": "AC-PROD-TRACE-SEMANTIC-READABILITY",
        "plan_file_path": plan_file,
        "plan_sha256": plan_sha,
        "commits": commits,
    })
    return path


def _boundary_task_bytes() -> tuple[bytes, str]:
    heading = "# WP-T3b：无头 Chromium Playwright 端到端闭环验证测试（1 文件）\n"
    text = heading + "\n"
    prefix = text.encode("utf-8")
    body = prefix + b"a" * (4095 - len(prefix)) + "完".encode("utf-8")
    body = body + b"b" * (5479 - len(body))
    return body, heading.strip().lstrip("#").strip()


def _semantic_catalog_for(root: Path, *, dispatch_ids=(), plan_ids=(),
                          slice_ids=()):
    trace_registry._SEMANTIC_CATALOG_CACHE.clear()
    trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
    return trace_registry._load_semantic_work_package_catalog(
        root, target_dispatch_ids=set(dispatch_ids),
        target_plan_ids=set(plan_ids), target_slice_ids=set(slice_ids))


def _run_with_physical_read_count(callback):
    """Intercept os.read directly and tally physical bytes pulled from the OS."""
    counts = {"bytes": 0}
    real_read = os.read

    def counting_read(fd, size):
        data = real_read(fd, size)
        counts["bytes"] += len(data)
        return data

    with mock.patch("os.read", side_effect=counting_read):
        result = callback()
    return result, counts["bytes"]


class TraceSemanticReadabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = _prepare_project_root(Path(self.temp.name))
        trace_registry._SEMANTIC_CATALOG_CACHE.clear()
        trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE.clear)
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear)

    def test_target_ordering_survives_truncation_and_exhausted_split(self):
        requests = self.root / "coordination" / "requests"
        old_ns = 1_600_000_000_000_000_000
        new_ns = 1_700_000_000_000_000_000
        for index in range(4):
            stale = requests / f"aa-stale-{index:02d}"
            stale.mkdir(parents=True)
            (stale / "plan-frozen-v1.0.md").write_text(
                "# 陈旧计划\n", encoding="utf-8")
            os.utime(stale, ns=(old_ns + index, old_ns + index))
        target = requests / "zz-target"
        (target / "evidence").mkdir(parents=True)
        plan_path = target / "plan-frozen-v1.0.md"
        plan_path.write_text(
            _semantic_plan_text("v1.0", "目标计划任务"), encoding="utf-8")
        target_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        _write_json_file(target / "plan-review-ledger.json", {
            "schema": "plan-cross-review-ledger/1",
            "plans": {"zz-target-v1.0": {
                "plan_id": "zz-target-v1.0", "state": "approved",
                "anchor": {"plan_sha256": target_sha},
            }},
            "receipts": {},
        })
        _write_json_file(target / "plan-approval-receipt.json", {
            "schema": "plan-approval-receipt/1", "status": "approved",
            "plan_id": "zz-target-v1.0", "plan_sha256": target_sha,
        })
        _write_json_file(
            target / "evidence" / "t.json", {"dispatch_id": "dsp-target"})
        (target / "task-target.md").write_text(
            "# 目标任务标题\n", encoding="utf-8")
        _write_json_file(target / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "slice_id": "AC-TARGET",
            "plan_file_path": "plan-frozen-v1.0.md",
            "plan_sha256": target_sha,
            "commits": [{
                "receipt_path": "evidence/t.json",
                "task_file": "task-target.md",
            }],
        })
        os.utime(target, ns=(old_ns, old_ns))
        newest = requests / "mm-newest"
        (newest / "evidence").mkdir(parents=True)
        _write_json_file(
            newest / "evidence" / "n.json", {"dispatch_id": "dsp-newest"})
        (newest / "task-newest.md").write_text(
            "# 最新目录任务标题\n", encoding="utf-8")
        _write_json_file(newest / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "slice_id": "AC-NEWEST",
            "commits": [{
                "receipt_path": "evidence/n.json",
                "task_file": "task-newest.md",
            }],
        })
        os.utime(newest, ns=(new_ns, new_ns))
        budget = trace_registry._semantic_budget()
        budget["max_dirs"] = 2
        ordered = trace_registry._semantic_request_dirs(self.root, {
            "dispatch_ids": {"dsp-target"},
            "plan_ids": {"zz-target-v1.0"},
            "slice_ids": set(),
        }, budget)
        self.assertEqual(
            [path.name for path in ordered], ["zz-target", "mm-newest"])
        self.assertTrue(budget["truncated"])
        self.assertFalse(budget["exhausted"])
        tuple_with_two_dirs = (
            2, 64, 256 * 1024, 4 * 1024, 2 * 1024 * 1024)
        with mock.patch.object(
                trace_registry, "_SEMANTIC_BUDGET_TUPLE",
                tuple_with_two_dirs):
            catalog = trace_registry._load_semantic_work_package_catalog(
                self.root,
                target_dispatch_ids={"dsp-target", "dsp-newest"},
                target_plan_ids={"zz-target-v1.0"},
                target_slice_ids={"AC-TARGET"})
        self.assertTrue(catalog["catalog_truncated"])
        self.assertEqual(
            catalog["dispatch_titles"].get("dsp-target"), "目标任务标题")
        self.assertEqual(
            catalog["dispatch_titles"].get("dsp-newest"),
            "最新目录任务标题")
        self.assertEqual(
            catalog["plan_sha_index"][target_sha]["wp_titles"]["WP-T3"],
            "目标计划任务")

    def test_slice_id_core_token_prioritizes_dir_and_version_filename(self):
        requests = self.root / "coordination" / "requests"
        core_dir = requests / "trace-analytics-e2e-closure-20261220"
        core_dir.mkdir(parents=True)
        (core_dir / "plan-frozen-v1.0.md").write_text(
            "# 目标切片计划\n\nslice_id: AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE\n",
            encoding="utf-8")
        newer = requests / "zz-unrelated-newer"
        newer.mkdir(parents=True)
        (newer / "plan-frozen-v1.0.md").write_text(
            "# 无关计划\n", encoding="utf-8")
        old_ns, new_ns = 1_600_000_000_000_000_000, 1_700_000_000_000_000_000
        os.utime(core_dir, ns=(old_ns, old_ns))
        os.utime(newer, ns=(new_ns, new_ns))
        budget = trace_registry._semantic_budget()
        ordered = trace_registry._semantic_request_dirs(self.root, {
            "dispatch_ids": {"dsp-core"},
            "plan_ids": set(),
            "slice_ids": {"AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE"},
        }, budget)
        self.assertEqual(
            ordered[0].name, "trace-analytics-e2e-closure-20261220")
        self.assertGreaterEqual(
            trace_registry._slice_id_dir_match_score(
                "AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE",
                "trace-analytics-e2e-closure-20261220"), 2)
        versioned = requests / "versioned-request"
        versioned.mkdir(parents=True)
        (versioned / "plan-frozen-v1.4.md").write_text(
            "# 版本计划\n", encoding="utf-8")
        candidates = trace_registry._semantic_plan_candidates(
            versioned, self.root, {}, {"plan_ids": {"versioned-request-v1.4"}},
            trace_registry._semantic_budget())
        names = [path.name for path in candidates]
        self.assertIn("plan-frozen-v1.4.md", names)
        self.assertNotIn("plan-frozen--v1.4.md", names)

    def test_safe_read_and_catalog_strict_physical_byte_cap(self):
        base = self.root / "coordination" / "requests" / "cap-demo"
        base.mkdir(parents=True)
        files = []
        for index in range(3):
            path = base / f"f{index}.txt"
            path.write_bytes(b"x" * 300)
            files.append(path)
        budget = trace_registry._semantic_budget()
        budget["max_total_bytes"] = 500

        def read_all():
            return [
                trace_registry._safe_read_catalog_bytes(
                    path, self.root, budget, max_bytes=4096)
                for path in files
            ]

        got, physical = _run_with_physical_read_count(read_all)
        self.assertIsNotNone(got[0])
        self.assertIsNone(got[1])
        self.assertIsNone(got[2])
        self.assertEqual(budget["bytes_read"], 300)
        self.assertEqual(physical, 300)
        self.assertLessEqual(physical, budget["max_total_bytes"])
        self.assertTrue(budget["exhausted"])
        self.assertTrue(budget["truncated"])
        for index in range(4):
            folder = self.root / "coordination" / "requests" / f"scan-{index}"
            folder.mkdir(parents=True)
            (folder / "plan-frozen-v1.0.md").write_text(
                "# 计划标题\n\n### WP-T3：任务标题\n" + "x" * 400,
                encoding="utf-8")
        budget_tuple = (80, 64, 256 * 1024, 4 * 1024, 500)
        with mock.patch.object(
                trace_registry, "_SEMANTIC_BUDGET_TUPLE", budget_tuple):
            catalog, physical = _run_with_physical_read_count(
                lambda: trace_registry._load_semantic_work_package_catalog(
                    self.root, target_dispatch_ids=set(),
                    target_plan_ids=set(), target_slice_ids=set()))
        self.assertTrue(catalog["catalog_truncated"])
        self.assertLessEqual(physical, 500)

    def test_os_read_physical_total_never_exceeds_budget(self):
        base = self.root / "coordination" / "requests" / "physical-cap"
        base.mkdir(parents=True)
        # Each file is far larger than the per-file cap; a BufferedReader's
        # 8KB prefetch would inflate the physical total past max_total_bytes.
        for index in range(300):
            (base / f"f{index:03d}.txt").write_bytes(b"x" * 20000)
        budget = trace_registry._semantic_budget()
        budget["max_files_per_dir"] = 512
        observed = {"bytes": 0, "requested": 0}
        real_read = os.read

        def counting_read(fd, size):
            data = real_read(fd, size)
            observed["bytes"] += len(data)
            observed["requested"] += size
            return data

        with mock.patch("os.read", side_effect=counting_read):
            for path in sorted(base.glob("*.txt")):
                trace_registry._safe_read_catalog_bytes(
                    path, self.root, budget, max_bytes=100)
        self.assertLessEqual(observed["bytes"], budget["max_total_bytes"])
        self.assertLessEqual(observed["requested"], budget["max_total_bytes"])
        self.assertEqual(budget["bytes_read"], 300 * 100)

    def test_step3_removes_global_approval_fallback_and_binds_same_request(self):
        fixture = _make_semantic_request(
            self.root, "only-approved-20260101", versions=1)
        catalog = _semantic_catalog_for(
            self.root, plan_ids={fixture["last_plan_id"]})
        self.assertFalse(catalog["catalog_truncated"])
        def span_for(plan_id: str) -> dict:
            return {
                "span_id": "s-bound", "track_id": "cli_dispatch:exec",
                "source_kind": "cli_dispatch",
                "source_record_id": "dsp-bound",
                "label": "原始标签", "status": "ok", "ts_ms": 1,
                "slice_id": "AC-DEMO", "wp_id": "WP-T3",
                "plan_id": plan_id,
            }

        enriched = trace_registry._enrich_span_semantics(
            span_for(fixture["last_plan_id"]), {"role": "EXEC-E1"}, catalog)
        self.assertEqual(
            enriched["wp_title"], fixture["titles"]["v1.0"])
        enriched_other = trace_registry._enrich_span_semantics(
            span_for("other-plan-v9"), {"role": "EXEC-E1"}, catalog)
        self.assertIsNone(enriched_other.get("wp_title"))
        self.assertIsNone(enriched_other.get("slice_title"))
        self.assertEqual(enriched_other["display_title"], "原始标签")

    def test_step3_slice_only_audit_span_binds_sole_approved_plan(self):
        slice_id = "AC-AUDIT-SLICE"
        fixture = _make_slice_approved_request(
            self.root, "audit-slice-approved", slice_id=slice_id,
            wp_title="审监任务包标题")
        catalog = _semantic_catalog_for(self.root, slice_ids={slice_id})
        self.assertFalse(catalog["catalog_truncated"])
        self.assertEqual(
            catalog["slice_approved_shas"].get(slice_id), fixture["sha"])
        for role in ("REVIEW-1", "SUP-1"):
            audit_span = {
                "span_id": f"dispatch:dsp-{role}:1",
                "track_id": "cli_dispatch:review",
                "source_kind": "cli_dispatch",
                "source_record_id": f"dsp-{role}",
                "label": f"{role} 原始标签", "status": "ok", "ts_ms": 1,
                "slice_id": slice_id, "wp_id": "WP-T3",
            }
            enriched = trace_registry._enrich_span_semantics(
                audit_span, {"role": role}, catalog)
            self.assertIsNone(enriched.get("plan_id"))
            self.assertEqual(enriched["wp_title"], fixture["wp_title"])
            self.assertEqual(
                enriched["display_title"], "WP-T3 · 审监任务包标题")

    def test_step3_same_slice_id_different_shas_abstains(self):
        slice_id = "AC-CONFLICT-SLICE"
        first = _make_slice_approved_request(
            self.root, "audit-conflict-a", slice_id=slice_id,
            wp_title="方案甲任务包")
        second = _make_slice_approved_request(
            self.root, "audit-conflict-b", slice_id=slice_id,
            wp_title="方案乙任务包")
        self.assertNotEqual(first["sha"], second["sha"])
        catalog = _semantic_catalog_for(self.root, slice_ids={slice_id})
        self.assertFalse(catalog["catalog_truncated"])
        self.assertNotIn(slice_id, catalog["slice_approved_shas"])
        audit_span = {
            "span_id": "dispatch:dsp-conflict:1",
            "track_id": "cli_dispatch:review",
            "source_kind": "cli_dispatch",
            "source_record_id": "dsp-conflict",
            "label": "原始标签", "status": "ok", "ts_ms": 1,
            "slice_id": slice_id, "wp_id": "WP-T3",
        }
        enriched = trace_registry._enrich_span_semantics(
            audit_span, {"role": "REVIEW-1"}, catalog)
        self.assertIsNone(enriched.get("wp_title"))
        self.assertIsNone(enriched.get("slice_title"))
        self.assertEqual(enriched["display_title"], "原始标签")

    def test_step3_conflicting_digests_with_truncated_file_abstains(self):
        base = self.root / "coordination" / "requests" / "conflict-trunc-20261220"
        base.mkdir(parents=True)
        slice_id = "AC-CONFLICT-TRUNC"
        first = base / "plan-frozen-v1.0.md"
        second = base / "plan-frozen-v1.1.md"
        first.write_text(
            "# 方案甲\n\nslice_id: AC-CONFLICT-TRUNC\n\n"
            "### WP-T3：方案甲任务包\n", encoding="utf-8")
        second.write_text(
            "# 方案乙\n\nslice_id: AC-CONFLICT-TRUNC\n\n"
            "### WP-T3：方案乙任务包\n", encoding="utf-8")
        sha_a = hashlib.sha256(first.read_bytes()).hexdigest()
        sha_b = hashlib.sha256(second.read_bytes()).hexdigest()
        plan_id = "conflict-trunc-20261220-v1.0"
        _write_json_file(base / "plan-review-ledger.json", {
            "schema": "plan-cross-review-ledger/1",
            "plans": {plan_id: {
                "plan_id": plan_id, "state": "approved",
                "anchor": {"plan_sha256": sha_a},
            }},
            "receipts": {},
        })
        _write_json_file(base / "plan-approval-receipt.json", {
            "schema": "plan-approval-receipt/1", "status": "approved",
            "plan_id": plan_id, "plan_sha256": sha_a,
        })
        _write_json_file(base / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "slice_id": slice_id, "plan_file_path": "plan-frozen-v1.1.md",
            "plan_sha256": sha_b, "commits": [],
        })
        # Only one frozen plan fits: the other is dropped by the file cap, but
        # the directory still holds two anchor digests.
        tuple_with_four_files = (
            80, 4, 256 * 1024, 4 * 1024, 2 * 1024 * 1024)
        with mock.patch.object(
                trace_registry, "_SEMANTIC_BUDGET_TUPLE", tuple_with_four_files):
            catalog = _semantic_catalog_for(self.root, slice_ids={slice_id})
        self.assertTrue(catalog["catalog_truncated"])
        self.assertEqual(len(catalog["dir_anchor_shas"][base.name]), 2)
        self.assertEqual(len(catalog["plan_sha_index"]), 1)
        self.assertNotIn(slice_id, catalog["slice_approved_shas"])
        self.assertEqual(
            trace_registry._semantic_titles_from_approved(
                catalog, plan_id, "WP-T3", slice_id=slice_id), {})
        span = {
            "span_id": "s-conflict", "track_id": "cli_dispatch:exec",
            "source_kind": "cli_dispatch", "source_record_id": "dsp-conflict",
            "label": "原始标签", "status": "ok", "ts_ms": 1,
            "slice_id": slice_id, "wp_id": "WP-T3",
        }
        enriched = trace_registry._enrich_span_semantics(
            span, {"role": "EXEC-E2"}, catalog)
        self.assertIsNone(enriched.get("wp_title"))
        self.assertIsNone(enriched.get("slice_title"))
        self.assertEqual(enriched["display_title"], "原始标签")

    def test_versioned_plan_id_never_releases_conflicted_dir_sha(self):
        sha_a, sha_b = "a" * 64, "b" * 64
        catalog = {
            "dir_anchor_shas": {
                "trace-semantic-readability-20261220": {sha_a, sha_b},
            },
            "approved_shas": {
                "trace-semantic-readability-v1": {sha_a},
            },
            "manifest_anchors": [],
            "plan_sha_index": {
                sha_a: {
                    "files": {"/project/plan-frozen-v1.0.md"},
                    "slice_title": "不应被放行的方案甲",
                    "wp_titles": {"WP-T3": "不应被放行的任务"},
                    "slice_ids": {"AC-PROD-TRACE-SEMANTIC-READABILITY"},
                    "plan_ids": {"trace-semantic-readability-v1"},
                },
            },
        }
        self.assertEqual(
            trace_registry._semantic_titles_from_approved(
                catalog, "trace-semantic-readability-v1", "WP-T3",
                slice_id="AC-PROD-TRACE-SEMANTIC-READABILITY"), {})

    def test_generic_prefix_stripping_keeps_target_dir_first(self):
        sid = "AC-PROD-TRACE-SEMANTIC-READABILITY"
        self.assertEqual(
            trace_registry._slice_id_dir_match_score(
                sid, "trace-semantic-readability-20261220"), 3)
        self.assertEqual(
            trace_registry._slice_id_dir_match_score(
                sid, "ac-prod-trace-semantic-20261101"), 2)
        self.assertEqual(
            trace_registry._slice_id_dir_match_score(
                sid, "ac-prod-trace-other-20261101"), 0)
        self.assertEqual(
            trace_registry._slice_id_dir_match_score(
                "AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE",
                "trace-analytics-e2e-closure-20261220"), 4)

    def test_four_segment_finding_ids_are_not_slice_identities(self):
        self.assertFalse(
            trace_registry._slice_identity_token_allowed("TSR-S1-R1-003"))
        self.assertFalse(
            trace_registry._slice_identity_token_allowed("F2-R1-004"))
        self.assertTrue(trace_registry._slice_identity_token_allowed(
            "AC-PROD-TRACE-SEMANTIC-READABILITY"))
        self.assertTrue(
            trace_registry._slice_identity_token_allowed("S4-CARRY-01"))

    def test_heading_slice_id_excludes_versions_and_file_ids(self):
        text = (
            "# P0 切片方案 v1.4："
            "`cost-prior-config-unification-and-exec-report-20261218`\n"
            "# F2-R1-004 冻结方案\n"
            "# 参考：`plan-frozen-v1.4.md`\n"
            "# 版本：`v1.4`\n"
        )
        ids = trace_registry._extract_slice_ids_from_text(
            text, allow_heading=True)
        self.assertIn(
            "cost-prior-config-unification-and-exec-report-20261218", ids)
        self.assertNotIn("F2-R1-004", ids)
        self.assertNotIn("plan-frozen-v1.4.md", ids)
        self.assertNotIn("v1.4", ids)

    def test_step4_index_uses_only_document_slice_identity(self):
        requests = self.root / "coordination" / "requests"
        doc_plan = requests / "doc-plan"
        doc_plan.mkdir(parents=True)
        (doc_plan / "plan-frozen-v1.0.md").write_text(
            "# 文档切片计划\n\n- **Slice ID**: `AC-DOC`\n\n"
            "### WP-T3：文档切片任务\n", encoding="utf-8")
        doc_result = requests / "doc-result"
        doc_result.mkdir(parents=True)
        (doc_result / "result.md").write_text(
            "状态: ok\nslice_id: AC-RESULT\n", encoding="utf-8")
        (doc_result / "plan-frozen-v1.0.md").write_text(
            "# 结果切片计划\n\n### WP-T3：结果切片任务\n", encoding="utf-8")
        doc_manifest = requests / "doc-manifest"
        doc_manifest.mkdir(parents=True)
        _write_json_file(doc_manifest / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "slice_id": "AC-MANIFEST", "commits": [],
        })
        (doc_manifest / "plan-frozen-v1.0.md").write_text(
            "# 清单切片计划\n\n### WP-T3：清单切片任务\n", encoding="utf-8")
        no_identity = requests / "no-identity"
        no_identity.mkdir(parents=True)
        (no_identity / "plan-frozen-v1.0.md").write_text(
            "# 无身份计划\n\n### WP-T3：无身份任务\n", encoding="utf-8")
        catalog = _semantic_catalog_for(
            self.root, slice_ids={"AC-EXTERNAL"})
        self.assertFalse(catalog["catalog_truncated"])
        pair = catalog["pair_wp_title_index"]
        self.assertEqual(pair[("AC-DOC", "WP-T3")], {"文档切片任务"})
        self.assertEqual(pair[("AC-RESULT", "WP-T3")], {"结果切片任务"})
        self.assertEqual(
            pair[("AC-MANIFEST", "WP-T3")], {"清单切片任务"})
        self.assertNotIn(("AC-EXTERNAL", "WP-T3"), pair)
        self.assertNotIn("AC-EXTERNAL", catalog["slice_title_index"])

        def enrich(slice_id: str) -> dict:
            span = {
                "span_id": f"s-{slice_id}", "track_id": "cli_dispatch:exec",
                "source_kind": "cli_dispatch", "source_record_id": slice_id,
                "label": "原始标签", "status": "ok", "ts_ms": 1,
                "slice_id": slice_id, "wp_id": "WP-T3",
            }
            return trace_registry._enrich_span_semantics(
                span, {"role": "EXEC-E1"}, catalog)

        self.assertEqual(enrich("AC-DOC")["wp_title"], "文档切片任务")
        self.assertEqual(enrich("AC-DOC")["slice_title"], "文档切片计划")
        self.assertEqual(enrich("AC-RESULT")["wp_title"], "结果切片任务")
        self.assertEqual(enrich("AC-MANIFEST")["wp_title"], "清单切片任务")
        missing = enrich("AC-EXTERNAL")
        self.assertIsNone(missing.get("wp_title"))
        self.assertIsNone(missing.get("slice_title"))
        self.assertEqual(missing["display_title"], "原始标签")

    def test_integration_heading_keeps_underscores_and_fallback_works(self):
        fixture = _make_semantic_request(
            self.root, "integration-20260101", versions=1)
        parsed = trace_registry._parse_plan_markdown_titles(
            (fixture["base"] / "plan-frozen-v1.0.md").read_bytes())
        self.assertEqual(
            parsed["wp_titles"]["__integration__"], "显式集成联调")
        self.assertNotIn("INTEGRATION", parsed["wp_titles"])
        catalog = _semantic_catalog_for(
            self.root, plan_ids={fixture["last_plan_id"]})
        def span_for(digest: bool) -> dict:
            data = {
                "span_id": "s-int", "track_id": "cli_dispatch:exec",
                "source_kind": "cli_dispatch",
                "source_record_id": "dsp-int",
                "label": "原始标签", "status": "ok", "ts_ms": 1,
                "wp_id": "__integration__",
                "plan_id": fixture["last_plan_id"],
            }
            if digest:
                data["plan_anchor_digest"] = fixture["last_sha"]
            return data

        exact = trace_registry._enrich_span_semantics(
            span_for(True), {"role": "EXEC-E1"}, catalog)
        self.assertEqual(exact["wp_title"], "显式集成联调")
        from_receipt = trace_registry._enrich_span_semantics(
            span_for(False), {"role": "EXEC-E1"}, catalog)
        self.assertEqual(from_receipt["wp_title"], "显式集成联调")
        minimal = {
            "plan_sha_index": {fixture["last_sha"]: {
                "sha256": fixture["last_sha"], "slice_title": "切片",
                "wp_titles": {"WP-T1": "基础任务"},
                "plan_ids": {fixture["last_plan_id"]},
                "files": {"only-one"},
            }},
            "catalog_truncated": False,
        }
        fallback = trace_registry._enrich_span_semantics(
            span_for(True), {"role": "EXEC-E1"}, minimal)
        self.assertEqual(
            fallback["wp_title"], trace_registry._INTEGRATION_SEMANTIC_TITLE)

    def test_dual_base_cache_invalidates_on_conflict_appear_and_clear(self):
        name = "dual-cache-20260101"
        base = self.root / "coordination" / "requests" / name
        evidence = base / "evidence"
        evidence.mkdir(parents=True)
        _write_json_file(evidence / "good.json", {"dispatch_id": "dsp-dual"})
        (base / "shared.md").write_text("# 唯一基座标题\n", encoding="utf-8")
        _write_json_file(base / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "commits": [{
                "receipt_path": "evidence/good.json",
                "task_file": "shared.md",
            }],
        })
        args = {
            "target_dispatch_ids": {"dsp-dual"},
            "target_plan_ids": set(),
            "target_slice_ids": set(),
        }
        first = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        self.assertEqual(
            first["dispatch_titles"].get("dsp-dual"), "唯一基座标题")
        (self.root / "shared.md").write_text(
            "# 根基座冲突标题\n", encoding="utf-8")
        conflicted = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        self.assertIsNot(first, conflicted)
        self.assertNotIn("dsp-dual", conflicted["dispatch_titles"])
        (self.root / "shared.md").unlink()
        restored = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        self.assertIsNot(conflicted, restored)
        self.assertEqual(
            restored["dispatch_titles"].get("dsp-dual"), "唯一基座标题")

    def test_real_manifest_12_commits_six_versions_68_files_wp_t3_boundary(self):
        name = "trace-analytics-e2e-closure-20261220"
        fixture = _make_semantic_request(self.root, name, versions=6)
        base = fixture["base"]
        boundary, boundary_title = _boundary_task_bytes()
        self.assertEqual(len(boundary), 5479)
        self.assertEqual(boundary[4095:4098], "完".encode("utf-8"))
        task_names = [
            "wp-t1a", "wp-t1b", "wp-t2a", "wp-t2b", "wp-t3a", "wp-t3b",
            "wp-t1-r2", "wp-t2-r2", "wp-t3-r2", "wp-t1-r3", "wp-t2-r3",
            "wp-t3-r3",
        ]
        evidence = base / "evidence"
        evidence.mkdir()
        commits = []
        for index, task_name in enumerate(task_names):
            dispatch_id = f"dsp-{task_name}"
            receipt_name = f"{task_name}-exec-dispatch.json"
            _write_json_file(evidence / receipt_name, {
                "schema": "dispatch-receipt/1", "status": "dispatched",
                "dispatch_id": dispatch_id,
            })
            task_file = f"wp-{task_name}-task.md"
            if task_name == "wp-t3b":
                (base / task_file).write_bytes(boundary)
            else:
                heading = f"# 任务 {task_name}：语义任务 {index}\n\n"
                body = heading.encode("utf-8") + ("内容" * 1200).encode("utf-8")
                (base / task_file).write_bytes(body)
            commits.append({
                "receipt_path": f"evidence/{receipt_name}",
                "task_file": f"coordination\\requests\\{name}\\{task_file}",
            })
        for index in range(47):
            (base / f"00-prompt-{index:02d}.md").write_text(
                "unrelated prompt\n", encoding="utf-8")
        _write_manifest(
            self.root, base, commits=commits,
            plan_sha=fixture["last_sha"],
            plan_file=f"plan-frozen-{fixture['last_version']}.md")
        self.assertEqual(
            len([path for path in base.iterdir() if path.is_file()]), 68)
        catalog = _semantic_catalog_for(
            self.root, dispatch_ids={"dsp-wp-t3a", "dsp-wp-t3b"},
            plan_ids={fixture["last_plan_id"]}, slice_ids={"AC-DEMO"})
        self.assertFalse(catalog["catalog_truncated"])
        self.assertEqual(
            catalog["dispatch_titles"]["dsp-wp-t3b"], boundary_title)
        self.assertIn("任务 wp-t3a", catalog["dispatch_titles"]["dsp-wp-t3a"])
        self.assertNotEqual(
            catalog["dispatch_titles"]["dsp-wp-t3a"],
            catalog["dispatch_titles"]["dsp-wp-t3b"])
        self.assertEqual(
            len(catalog["dispatch_titles"]), 12)
        plan_info = catalog["plan_sha_index"][fixture["last_sha"]]
        self.assertEqual(
            plan_info["wp_titles"]["WP-T3"], fixture["titles"]["v1.5"])
        _write_dispatch_telemetry(self.root, [
            _telemetry_record(
                "dsp-wp-t3a", role="EXEC-E2", ts=100, wp_id="WP-T3",
                slice_id="AC-DEMO", plan_id=fixture["last_plan_id"],
                plan_anchor_digest=fixture["last_sha"]),
            _telemetry_record(
                "dsp-wp-t3b", role="EXEC-E2", ts=200, wp_id="WP-T3",
                slice_id="AC-DEMO", plan_id=fixture["last_plan_id"],
                plan_anchor_digest=fixture["last_sha"]),
        ])
        timeline = build_trace_timeline(
            self.root, project_id="proj-a", topology=_empty_topology())
        spans = {span["source_record_id"]: span for span in timeline["spans"]}
        span_a, span_b = spans["dsp-wp-t3a"], spans["dsp-wp-t3b"]
        self.assertTrue(span_a["task_title"].startswith("任务 wp-t3a"))
        self.assertEqual(span_b["task_title"], boundary_title)
        self.assertEqual(
            span_a["wp_title"], fixture["titles"]["v1.5"])
        self.assertEqual(span_b["slice_title"], "语义切片")
        self.assertEqual(span_b["display_title"], span_b["task_title"])
        self.assertEqual(span_b["label"], "EXEC-E2 model-a")
        self.assertEqual(span_b["role_label"], "开发实现")

    def test_dual_base_conflict_and_missing_dispatch_id_zero_pollution(self):
        name = "dual-base-demo"
        base = self.root / "coordination" / "requests" / name
        evidence = base / "evidence"
        evidence.mkdir(parents=True)
        (base / "conflict.md").write_text("# 请求基座冲突\n", encoding="utf-8")
        _write_json_file(evidence / "good.json", {"dispatch_id": "dsp-good"})
        _write_json_file(
            evidence / "conflict.json", {"dispatch_id": "dsp-conflict"})
        _write_json_file(evidence / "missing.json", {"status": "dispatched"})
        _write_file = lambda path, text: path.write_text(text, encoding="utf-8")
        _write_file(base / "good.md", "# 正常任务标题\n")
        _write_file(self.root / "conflict.md", "# 根基座冲突\n")
        _write_file(base / "missing.md", "# 污染标题\n")
        _write_manifest(self.root, base, plan_sha="f" * 64,
                        plan_file="plan-frozen-v1.0.md", commits=[
            {"receipt_path": "evidence/good.json",
             "task_file": f"coordination/requests/{name}/good.md"},
            {"receipt_path": "evidence/conflict.json",
             "task_file": "conflict.md"},
            {"receipt_path": "evidence/missing.json",
             "task_file": "missing.md"},
        ])
        catalog = _semantic_catalog_for(
            self.root, dispatch_ids={"dsp-good", "dsp-conflict"})
        self.assertEqual(catalog["dispatch_titles"]["dsp-good"], "正常任务标题")
        self.assertNotIn("dsp-conflict", catalog["dispatch_titles"])
        self.assertNotIn(None, catalog["dispatch_titles"])
        self.assertNotIn("", catalog["dispatch_titles"])
        self.assertNotIn("污染标题", catalog["dispatch_titles"].values())
        self.assertIsNone(trace_registry._resolve_dual_base_relpath(
            base, self.root, "conflict.md"))
        self.assertIsNone(trace_registry._resolve_dual_base_relpath(
            base, self.root, "C:\\absolute\\task.md"))
        self.assertIsNone(trace_registry._resolve_dual_base_relpath(
            base, self.root, "/etc/passwd"))
        self.assertIsNone(trace_registry._resolve_dual_base_relpath(
            base, self.root, "../escape.md"))
        self.assertIsNone(trace_registry._resolve_dual_base_relpath(
            base, self.root, ""))

    def test_step3_receipt_manifest_conflict_abstains_and_single_side_binds(self):
        fixture = _make_semantic_request(
            self.root, "step3-demo-20260101", versions=2)
        base = fixture["base"]
        manifest = _write_manifest(
            self.root, base, commits=[], plan_sha=fixture["shas"]["v1.0"],
            plan_file="plan-frozen-v1.0.md")
        catalog = _semantic_catalog_for(
            self.root, plan_ids={fixture["last_plan_id"]})
        self.assertFalse(catalog["catalog_truncated"])
        span = {
            "span_id": "s-step3", "track_id": "cli_dispatch:exec",
            "source_kind": "cli_dispatch", "source_record_id": "dsp-step3",
            "label": "原始标签", "status": "ok", "ts_ms": 1,
            "slice_id": "AC-DEMO", "wp_id": "WP-T3",
            "plan_id": fixture["last_plan_id"],
        }
        enriched = trace_registry._enrich_span_semantics(
            span, {"role": "EXEC-E1"}, catalog)
        self.assertIsNone(enriched.get("wp_title"))
        self.assertEqual(enriched["display_title"], "原始标签")
        _write_json_file(manifest, {
            "schema": "dispatch-governance-manifest/1",
            "plan_file_path": "plan-frozen-v1.1.md",
            "plan_sha256": fixture["last_sha"], "note": "fixed",
            "commits": [],
        })
        catalog = trace_registry._load_semantic_work_package_catalog(
            self.root, target_dispatch_ids=set(),
            target_plan_ids={fixture["last_plan_id"]},
            target_slice_ids={"AC-DEMO"})
        enriched = trace_registry._enrich_span_semantics(
            dict(span), {"role": "EXEC-E1"}, catalog)
        self.assertEqual(enriched["wp_title"], fixture["titles"]["v1.1"])
        _write_json_file(manifest, {
            "schema": "dispatch-governance-manifest/1",
            "plan_file_path": "plan-frozen-v1.1.md", "commits": [],
            "note": "manifest-sha-missing",
        })
        catalog = trace_registry._load_semantic_work_package_catalog(
            self.root, target_dispatch_ids=set(),
            target_plan_ids={fixture["last_plan_id"]},
            target_slice_ids={"AC-DEMO"})
        enriched = trace_registry._enrich_span_semantics(
            dict(span), {"role": "EXEC-E1"}, catalog)
        self.assertEqual(enriched["wp_title"], fixture["titles"]["v1.1"])

    def test_security_fail_safe_invalid_files_and_budgets_leave_files_intact(self):
        name = "security-demo-20260101"
        base = self.root / "coordination" / "requests" / name
        evidence = base / "evidence"
        evidence.mkdir(parents=True)
        plan_text = _semantic_plan_text("v1.0", "安全计划标题")
        plan_path = base / "plan-frozen-v1.0.md"
        plan_path.write_text(plan_text, encoding="utf-8")
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        (base / "plan-review-ledger.json").write_text("{bad json", encoding="utf-8")
        _write_json_file(base / "plan-approval-receipt.json", {
            "status": "approved", "plan_id": f"{name}-v1.0",
            "plan_sha256": plan_sha})
        _write_json_file(evidence / "ok.json", {"dispatch_id": "dsp-ok"})
        _write_json_file(evidence / "bad.json", {"dispatch_id": "dsp-bad"})
        (base / "ok-task.md").write_text("# 正常任务\n", encoding="utf-8")
        bad_bytes = b"# \xff\xfe\x80invalid heading\n"
        (base / "bad-task.md").write_bytes(bad_bytes)
        _write_json_file(evidence / "evil.json", {
            "dispatch_id": "dsp-evil"})
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "task.md").write_text("# 外部标题\n", encoding="utf-8")
        link_created = False
        link = base / "evillink"
        try:
            os.symlink(outside, link, target_is_directory=True)
            link_created = True
        except (OSError, NotImplementedError):
            if os.name == "nt":
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                    capture_output=True)
                link_created = proc.returncode == 0
        commits = [
            {"receipt_path": "evidence/ok.json",
             "task_file": f"coordination/requests/{name}/ok-task.md"},
            {"receipt_path": "evidence/bad.json",
             "task_file": f"coordination/requests/{name}/bad-task.md"},
            {"receipt_path": "../outside.json",
             "task_file": f"coordination/requests/{name}/ok-task.md"},
        ]
        if link_created:
            commits.append({
                "receipt_path": "evidence/evil.json",
                "task_file": "evillink/task.md"})
        _write_manifest(self.root, base, commits=commits,
                        plan_sha=plan_sha, plan_file="plan-frozen-v1.0.md")
        _write_dispatch_telemetry(self.root, [_telemetry_record(
            "dsp-ok", role="EXEC-E1", ts=100)])
        telemetry_path = (
            resolve_project_runtime_dir(self.root) / "dispatch-telemetry.jsonl")
        before = {
            "plan": plan_path.read_bytes(),
            "ok_task": (base / "ok-task.md").read_bytes(),
            "bad_task": (base / "bad-task.md").read_bytes(),
            "telemetry": telemetry_path.read_bytes(),
        }
        catalog = _semantic_catalog_for(
            self.root, dispatch_ids={"dsp-ok", "dsp-bad", "dsp-evil"})
        self.assertEqual(catalog["dispatch_titles"]["dsp-ok"], "正常任务")
        self.assertNotIn("dsp-bad", catalog["dispatch_titles"])
        self.assertNotIn("dsp-evil", catalog["dispatch_titles"])
        self.assertNotIn("外部标题", catalog["dispatch_titles"].values())
        self.assertEqual(
            catalog["plan_sha_index"][plan_sha]["slice_title"],
            "冻结实施计划 v1.0：语义切片")
        invalid = trace_registry._parse_plan_markdown_titles(bad_bytes)
        self.assertEqual(
            invalid["sha256"], hashlib.sha256(bad_bytes).hexdigest())
        self.assertEqual(invalid["wp_titles"], {})
        self.assertIsNone(trace_registry._extract_markdown_heading_from_head(
            bad_bytes, truncated=False))
        budget = trace_registry._semantic_budget()
        budget["max_total_bytes"] = 5
        self.assertIsNone(trace_registry._safe_read_catalog_bytes(
            plan_path, self.root, budget, max_bytes=256 * 1024))
        self.assertTrue(budget["truncated"])
        budget2 = trace_registry._semantic_budget()
        budget2["max_files_per_dir"] = 1
        self.assertIsNotNone(trace_registry._safe_read_catalog_bytes(
            plan_path, self.root, budget2, max_bytes=256 * 1024))
        self.assertIsNone(trace_registry._safe_read_catalog_bytes(
            base / "ok-task.md", self.root, budget2, max_bytes=4 * 1024))
        self.assertTrue(budget2["truncated"])
        with mock.patch.object(
                trace_registry, "_SEMANTIC_BUDGET_TUPLE",
                (80, 64, 256 * 1024, 4 * 1024, 10)):
            catalog = _semantic_catalog_for(
                self.root, dispatch_ids={"dsp-ok"},
                plan_ids={f"{name}-v1.0"})
            self.assertTrue(catalog["catalog_truncated"])
        build_trace_timeline(
            self.root, project_id="proj-a", topology=_empty_topology())
        self.assertEqual(plan_path.read_bytes(), before["plan"])
        self.assertEqual((base / "ok-task.md").read_bytes(), before["ok_task"])
        self.assertEqual((base / "bad-task.md").read_bytes(), before["bad_task"])
        self.assertEqual(telemetry_path.read_bytes(), before["telemetry"])

    def test_semantic_cache_max_entries_and_receipt_change_invalidation(self):
        base = Path(self.temp.name) / "cache-roots"
        base.mkdir()
        keys = []
        for index in range(17):
            root = base / f"root-{index:02d}"
            root.mkdir()
            trace_registry._load_semantic_work_package_catalog(
                root, target_dispatch_ids=set(), target_plan_ids=set(),
                target_slice_ids=set())
            key = (str(root.resolve()), trace_registry._SEMANTIC_BUDGET_TUPLE)
            keys.append(key)
            if index >= 16:
                self.assertEqual(len(trace_registry._SEMANTIC_CATALOG_CACHE), 16)
        self.assertEqual(len(trace_registry._SEMANTIC_CATALOG_CACHE), 16)
        self.assertEqual(
            len(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER), 16)
        self.assertNotIn(keys[0], trace_registry._SEMANTIC_CATALOG_CACHE)
        self.assertIn(keys[-1], trace_registry._SEMANTIC_CATALOG_CACHE)
        fixture = _make_semantic_request(
            self.root, "cache-invalidation-demo", versions=2)
        args = {
            "target_dispatch_ids": set(),
            "target_plan_ids": {fixture["last_plan_id"]},
            "target_slice_ids": {"AC-DEMO"},
        }
        first = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        cached = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        self.assertIs(first, cached)
        receipt = fixture["base"] / "plan-approval-receipt.json"
        _write_json_file(receipt, {
            "schema": "plan-approval-receipt/1", "status": "approved",
            "plan_id": fixture["last_plan_id"], "plan_sha256": "0" * 64,
            "note": "changed-receipt",
        })
        updated = trace_registry._load_semantic_work_package_catalog(
            self.root, **args)
        self.assertIsNot(first, updated)
        self.assertEqual(
            updated["approved_shas"][fixture["last_plan_id"]], {"0" * 64})

    def test_ok_true_audit_verdict_and_blind_r1_isolated_semantics(self):
        _write_dispatch_telemetry(self.root, [
            _telemetry_record(
                "dsp-block", role="EXEC-E1", ts=100, audit_verdict="BLOCK"),
            _telemetry_record(
                "dsp-changes", role="REVIEW-1", ts=200,
                audit_verdict="CHANGES_REQUESTED"),
        ])
        timeline = build_trace_timeline(
            self.root, project_id="proj-a", topology=_empty_topology())
        spans = {span["source_record_id"]: span for span in timeline["spans"]}
        self.assertEqual(spans["dsp-block"]["status"], "ok")
        self.assertEqual(spans["dsp-block"]["audit_verdict"], "BLOCK")
        self.assertEqual(spans["dsp-block"]["role_label"], "开发实现")
        self.assertEqual(spans["dsp-changes"]["status"], "ok")
        self.assertEqual(
            spans["dsp-changes"]["audit_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(spans["dsp-changes"]["role_label"], "代码评审")
        viewer = build_trace_timeline(
            self.root, project_id="proj-a", actor_role="viewer",
            topology=_empty_topology())
        for span in viewer["spans"]:
            for field in ("audit_verdict", "role_label", "display_title",
                          "task_title", "wp_title", "slice_title",
                          "task_summary"):
                self.assertNotIn(field, span)
        ledger_path = self.root / "blind-ledger.json"
        ledger = {
            "schema": "plan-cross-review-ledger/1",
            "plans": {"plan-blind": {
                "plan_id": "plan-blind", "state": "r1_blind",
                "required_seats": ["REVIEW-A", "REVIEW-B"],
                "r1_submissions": [{
                    "seat": "REVIEW-A", "origin_family": "fam-a",
                    "verdict": "CHANGES_REQUESTED",
                    "summary": "SECRET_R1_SUMMARY", "task_title": "SECRET_R1_TITLE",
                    "findings": [{"finding_id": "F-SECRET-1",
                                  "severity": "Blocker", "claim": "secret"}],
                }],
            }}, "receipts": {},
        }
        _write_json_file(ledger_path, ledger)
        for extra in (
                {"actor_role": "viewer"},
                {"actor_role": "operator"},
                {"actor_role": "reviewer", "actor_seat": "REVIEW-B",
                 "actor_family": "fam-b"}):
            result = build_trace_timeline(
                self.root, project_id="proj-a", plan_ledger_path=ledger_path,
                topology=_empty_topology(), **extra)
            dumped = json.dumps(result)
            for forbidden in ("SECRET_R1_SUMMARY", "SECRET_R1_TITLE",
                              "F-SECRET-1", "REVIEW-A"):
                self.assertNotIn(forbidden, dumped)
        submission = {
            "seat": "REVIEW-1", "origin_family": "fam-a",
            "verdict": "CHANGES_REQUESTED", "summary": "可见评审摘要",
        }
        review = trace_registry._plan_review_span(
            "plan-visible", "r1", 0, submission, _plan_record(
                "plan-visible", "a" * 64, state="r2_cross"),
            {"project_id": "proj-a", "semantic_catalog": {}})
        self.assertEqual(review["audit_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(review["role_label"], "代码评审")
        unknown = trace_registry._plan_review_span(
            "plan-visible", "r1", 0, {"seat": "REVIEW-1", "verdict": "unknown"},
            _plan_record("plan-visible", "a" * 64, state="r2_cross"),
            {"project_id": "proj-a", "semantic_catalog": {}})
        self.assertNotIn("audit_verdict", unknown)

    def test_display_label_four_hop_propagation_and_viewer_whitelist(self):
        expected = {
            "cli_dispatch:exec": ("CLI Execution", "开发实现"),
            "cli_dispatch:review": ("CLI Review", "代码评审"),
            "cli_dispatch:supervision": ("CLI Supervision", "独立监督"),
            "watched_exec": ("Watched Exec", "受控本地执行"),
            "plan_cross_review": ("Plan Cross Review", "计划交叉评审"),
            "mobile_turns": ("Mobile Turns", "移动/会话任务"),
            "project_stages": ("Project Stages", "项目阶段"),
            "trellis_spec": ("Trellis Spec", "规范与契约"),
        }
        for track_id, (label, display) in expected.items():
            track = trace_registry._track(track_id, label, "p")
            self.assertEqual(track["label"], label)
            self.assertEqual(track["display_label"], display)
            normalized = trace_registry._normalize_track(
                dict(track, extra="drop"), "p")
            self.assertEqual(normalized["display_label"], display)
            self.assertEqual(normalized["label"], label)
        self.assertEqual(
            trace_registry._dispatch_track("REVIEW-1"),
            ("cli_dispatch:review", "CLI Review", "代码评审"))
        _write_dispatch_telemetry(self.root, [
            _telemetry_record("dsp-exec", role="EXEC-E1", ts=100),
            _telemetry_record("dsp-review", role="REVIEW-1", ts=110),
            _telemetry_record("dsp-sup", role="SUP-1", ts=120),
            _telemetry_record(
                "dsp-watched", role="WATCHED-EXEC", ts=130,
                source_kind="watched_exec"),
        ])
        timeline = build_trace_timeline(
            self.root, project_id="proj-a", topology=_empty_topology())
        tracks = {track["track_id"]: track for track in timeline["tracks"]}
        for track_id in ("cli_dispatch:exec", "cli_dispatch:review",
                         "cli_dispatch:supervision", "watched_exec"):
            self.assertEqual(
                tracks[track_id]["display_label"], expected[track_id][1])
            self.assertEqual(tracks[track_id]["label"], expected[track_id][0])
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev",
            "tracks": list(timeline["tracks"]) + [
                {"track_id": "bad1", "label": "L", "plugin_id": "p",
                 "kind": "source", "display_label": "开发实现 注入"},
                {"track_id": "bad2", "label": "L", "plugin_id": "p",
                 "kind": "source", "display_label": "不在白名单"},
            ],
            "spans": [], "flows": [], "markers": [],
        }
        redacted = redact_trace_timeline_for_viewer(payload)
        by_id = {track["track_id"]: track for track in redacted["tracks"]}
        for track_id in ("cli_dispatch:exec", "cli_dispatch:review",
                         "cli_dispatch:supervision", "watched_exec"):
            self.assertEqual(
                by_id[track_id]["display_label"], expected[track_id][1])
        self.assertNotIn("display_label", by_id["bad1"])
        self.assertNotIn("display_label", by_id["bad2"])
        self.assertEqual(redact_trace_timeline_for_viewer(redacted), redacted)
        viewer = build_trace_timeline(
            self.root, project_id="proj-a", actor_role="viewer",
            topology=_empty_topology())
        viewer_tracks = {track["track_id"]: track for track in viewer["tracks"]}
        self.assertEqual(
            viewer_tracks["cli_dispatch:exec"]["display_label"], "开发实现")
        self.assertEqual(
            viewer_tracks["cli_dispatch:exec"]["label"], "CLI Execution")

    def test_real_plan_spans_viewer_zero_plan_id_leak_and_operator_label(self):
        plan_id = "plan-secret-id-20260101-v1.7"
        sha = "7" * 64
        record = _plan_record(
            plan_id, sha, state="r2_cross", finalized_at=1000)
        submission = {
            "seat": "REVIEW-1", "origin_family": "fam-a",
            "verdict": "CHANGES_REQUESTED", "summary": "评审摘要",
            "submitted_at": 500,
        }
        visibility = {"r1_submissions": [submission], "r2_submissions": []}
        catalog = {
            "plan_sha_index": {sha: {
                "sha256": sha, "slice_title": "计划切片语义标题",
                "wp_titles": {}, "plan_ids": {plan_id},
                "files": {str(self.root / "plan-frozen-v1.7.md")},
            }},
            "catalog_truncated": False,
        }
        context = {"project_id": "proj-a", "semantic_catalog": catalog}
        spans, flows, markers = trace_registry._plan_artifacts(
            plan_id, record, visibility, context)
        by_kind = {span["raw_detail"].get("is_plan_root"): span for span in spans}
        root_span, review_span = by_kind[True], by_kind[False]
        self.assertEqual(review_span["audit_verdict"], "CHANGES_REQUESTED")
        self.assertEqual(review_span["role_label"], "代码评审")
        self.assertEqual(root_span["display_title"], "计划切片语义标题")
        normalized = [normalize_trace_span(span) for span in spans]
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev-plan",
            "tracks": [trace_registry._track(
                "plan_cross_review", "Plan Cross Review",
                "builtin.plan_cross_review")],
            "spans": normalized, "flows": flows, "markers": markers,
            "pagination": {"limit": 50, "offset": 0, "total": len(spans),
                           "next_cursor": None, "drifted": False,
                           "drift_reason": None},
            "diagnostics": {},
        }
        redacted = redact_trace_timeline_for_viewer(payload)
        dumped = json.dumps(redacted)
        self.assertNotIn(plan_id, dumped)
        self.assertNotIn("计划切片语义标题", dumped)
        self.assertNotIn("评审摘要", dumped)
        for span in redacted["spans"]:
            self.assertRegex(
                span["source_record_id"], r"^plan-rec-v:[0-9a-f]{12}$")
            self.assertRegex(span["span_id"], r"^plan-v:[0-9a-f]{12}$")
            for field in (
                    "slice_id", "wp_id", "plan_id", "plan_anchor_digest",
                    "task_title", "wp_title", "slice_title", "display_title",
                    "role_label", "audit_verdict", "task_summary",
                    "finished_ts_ms", "raw_detail"):
                self.assertNotIn(field, span)
        self.assertEqual(
            redacted["tracks"][0]["display_label"], "计划交叉评审")
        self.assertEqual(redact_trace_timeline_for_viewer(redacted), redacted)
        viewer_export = export_chrome_trace_json(payload, actor_role="viewer")
        viewer_dump = json.dumps(viewer_export)
        self.assertNotIn(plan_id, viewer_dump)
        self.assertNotIn("计划切片语义标题", viewer_dump)
        for forbidden in ("audit_verdict", "role_label", "display_title",
                          "task_summary", "raw_detail"):
            self.assertNotIn(forbidden, viewer_dump)
        self.assertEqual(
            viewer_export,
            export_chrome_trace_json(redacted, actor_role="viewer"))
        operator_export = export_chrome_trace_json(
            payload, actor_role="operator")
        events_by_span = {
            event["args"]["span_id"]: event
            for event in operator_export["traceEvents"]
            if event.get("ph") in ("X", "i") and "span_id" in event.get("args", {})
        }
        for span in normalized:
            event = events_by_span[span["span_id"]]
            self.assertEqual(
                event["name"],
                span.get("display_title") or span["label"])
            self.assertEqual(event["args"]["label"], span["label"])
            self.assertEqual(event["args"]["source_record_id"], plan_id)
        root_event = events_by_span[root_span["span_id"]]
        self.assertEqual(root_event["name"], "计划切片语义标题")
        self.assertEqual(
            root_event["args"]["label"], f"Plan {plan_id} (r2_cross)")
        self.assertEqual(
            root_event["args"]["display_title"], "计划切片语义标题")


class SessionSpanStatusTests(unittest.TestCase):
    """WP-SS1: truthful session-ledger span status mapping and redaction."""

    def _write_session_ledger(self, root, sessions):
        ledger = {
            "schema": "session-thread-ledger/1",
            "sessions": {
                session_id: dict(
                    {
                        "session_id": session_id, "project_id": "proj-a",
                        "pool": "p", "model": "m",
                        "permission_set": "readonly", "revision": "r1",
                        "registered_at": 10,
                    }, **session)
                for session_id, session in sessions.items()
            },
            "links": [], "messages": [], "intents": [], "policy": None,
        }
        path = root / "session-ledger.json"
        _write_json_file(path, ledger)
        return path

    def test_status_token_mapping_closed_set(self):
        expected = {
            "active": "running", "running": "running", "open": "running",
            "in_progress": "running", "working": "running",
            "pending": "not_started", "queued": "not_started",
            "not_started": "not_started",
            "paused": "paused", "resumable": "paused",
            "handoff_ready": "paused", "suspended": "paused",
            "deferred": "paused",
            "failed": "failed", "failure": "failed", "error": "failed",
            "errored": "failed",
            "timed_out": "timed_out", "timeout": "timed_out",
            "cancelled": "cancelled", "canceled": "cancelled",
            "aborted": "cancelled",
            "blocked": "blocked", "awaiting_approval": "awaiting_approval",
            "stale": "stale", "not_applicable": "not_applicable",
            "completed": "ok", "ok": "ok", "success": "ok", "done": "ok",
            "merged": "ok",
            "skipped_by_policy": "unknown", "expired": "unknown",
            "terminated": "unknown", "superseded": "unknown",
            "closed": "unknown", "ended": "unknown", "archived": "unknown",
            "unrecognized_token": "unknown",
        }
        fn = trace_registry._session_span_status
        for token, want in expected.items():
            with self.subTest(token=token):
                self.assertEqual(fn({"status": token}), want)
        self.assertEqual(
            set(expected.values()),
            {"running", "not_started", "paused", "failed", "timed_out",
             "cancelled", "blocked", "awaiting_approval", "stale",
             "not_applicable", "ok", "unknown"})

    def test_explicit_field_priority_and_token_normalization(self):
        fn = trace_registry._session_span_status
        self.assertEqual(
            fn({"status": "active", "state": "failed",
                "lifecycle_state": "paused"}), "running")
        self.assertEqual(
            fn({"state": "paused", "lifecycle_state": "failed"}), "paused")
        self.assertEqual(fn({"lifecycle_state": "completed"}), "ok")
        self.assertEqual(fn({"status": "  ", "state": "failed"}), "failed")
        self.assertEqual(fn({"status": 123, "state": "queued"}), "not_started")
        self.assertEqual(fn({"status": "IN-PROGRESS"}), "running")
        self.assertEqual(fn({"status": "TIMED-OUT"}), "timed_out")
        self.assertEqual(fn({"status": " HandOff-Ready "}), "paused")
        self.assertEqual(
            fn({"status": "skipped_by_policy", "failed": True}), "unknown")
        self.assertEqual(fn({"status": "completed", "failed": True}), "ok")

    def test_flag_priority_two_and_no_ok_fabrication(self):
        fn = trace_registry._session_span_status
        self.assertEqual(fn({"failed": True}), "failed")
        self.assertEqual(fn({"error": True}), "failed")
        self.assertEqual(fn({"paused": True}), "paused")
        self.assertEqual(fn({"handoff_ready": True}), "paused")
        self.assertEqual(fn({"active": True}), "running")
        self.assertEqual(
            fn({"failed": True, "paused": True, "active": True}), "failed")
        self.assertEqual(fn({"paused": True, "active": True}), "paused")
        for raw in (
            {"failed": 1}, {"failed": "true"}, {"paused": 1},
            {"active": 1}, {"error": 0}, {"closed_at": False},
            {"closed_at": 0}, {"closed_at": ""}, {"closed_at": {}},
            {"closed_at": 123}, {},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(fn(raw), "unknown")

    def test_session_span_raw_detail_session_status(self):
        for raw in (
            "active", "paused", "failed", "completed",
            "expired", "skipped_by_policy",
        ):
            with self.subTest(raw=raw):
                span = trace_registry._session_span(
                    "s-x", {"status": raw}, "proj-a")
                want = trace_registry._session_span_status({"status": raw})
                self.assertEqual(span["status"], want)
                detail = span["raw_detail"]
                self.assertEqual(
                    detail["session_status"],
                    None if want == "unknown" else want)
                if want == "unknown":
                    self.assertNotIn(raw, json.dumps(detail))
        flagged = trace_registry._session_span(
            "s-y", {"failed": True, "closed_at": False}, "proj-a")
        self.assertEqual(flagged["status"], "failed")
        self.assertEqual(flagged["raw_detail"]["session_status"], "failed")

    def test_skipped_by_policy_span_preserved_in_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = self._write_session_ledger(root, {
                "s-skip": {"status": "skipped_by_policy"},
                "s-paused": {"status": "paused"},
                "s-failed": {"status": "failed"},
                "s-completed": {"status": "completed"},
                "s-expired": {"status": "expired"},
            })
            timeline = build_trace_timeline(
                root, project_id="proj-a", session_ledger_path=ledger_path,
                topology=_empty_topology())
            spans = {
                span["source_record_id"]: span for span in timeline["spans"]
                if span["source_kind"] == "session_ledger"
            }
            self.assertEqual(
                set(spans),
                {"s-skip", "s-paused", "s-failed", "s-completed", "s-expired"})
            self.assertEqual(spans["s-skip"]["status"], "unknown")
            self.assertIsNone(spans["s-skip"]["raw_detail"]["session_status"])
            self.assertNotIn("skipped_by_policy", json.dumps(timeline))
            self.assertEqual(spans["s-paused"]["status"], "paused")
            self.assertEqual(spans["s-failed"]["status"], "failed")
            self.assertEqual(spans["s-completed"]["status"], "ok")
            self.assertEqual(spans["s-expired"]["status"], "unknown")
            self.assertEqual(
                timeline["diagnostics"]["session_ledger"]["corrupt"], 0)

    def test_viewer_redaction_preserves_status_dual_paths(self):
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev",
            "tracks": [trace_registry._track(
                "session_ledger", "Session Ledger", "builtin.session_ledger")],
            "spans": [], "flows": [], "markers": [],
        }
        expected = {"running", "paused", "failed", "ok", "unknown"}
        for index, status in enumerate(sorted(expected)):
            raw = trace_registry._session_span(
                f"s-{index}", {"status": status}, "proj-a")
            payload["spans"].append(normalize_trace_span(raw))
        redacted = redact_trace_timeline_for_viewer(payload)
        self.assertEqual({s["status"] for s in redacted["spans"]}, expected)
        for span in redacted["spans"]:
            self.assertNotIn("raw_detail", span)
        viewer_export = export_chrome_trace_json(payload, actor_role="viewer")
        exported_statuses = {
            event["args"]["status"] for event in viewer_export["traceEvents"]
            if event.get("ph") in ("X", "i")
            and "status" in event.get("args", {})
        }
        self.assertEqual(exported_statuses, expected)
        self.assertNotIn("raw_detail", json.dumps(viewer_export))
        self.assertEqual(
            viewer_export,
            export_chrome_trace_json(redacted, actor_role="viewer"))


class TraceConciseSemanticDisplayTitleTests(unittest.TestCase):
    """trace-concise-semantic-display-title/1 focused contract coverage."""

    def test_backticks_and_repeated_head_only_boilerplate_stripping(self):
        clean = trace_registry._clean_display_title_text
        self.assertEqual(
            clean("`最终锚点关闭复核（foo）：最终锚点关闭复核：`\n"
                  "`冻结实施计划 v1.5：语义切片`"),
            "语义切片")
        self.assertEqual(clean("P3 切片方案 v2.1：实施步骤"), "实施步骤")
        self.assertEqual(
            clean("细节最终锚点关闭复核：保留"), "细节最终锚点关闭复核：保留")
        self.assertEqual(clean(None), "")
        self.assertEqual(clean("   "), "")

    def test_integration_token_exact_word_boundary(self):
        clean = trace_registry._clean_display_title_text
        self.assertEqual(clean("my__integration__x"), "my__integration__x")
        self.assertEqual(clean("__integration__ 验收"), "跨包集成验收 验收")
        self.assertEqual(
            trace_registry._format_concise_display_title(
                {"wp_id": "__integration__", "label": "原始标签"},
                {}, task_title=None, wp_title=None, slice_title=None),
            "跨包集成验收")

    def test_audit_role_boundaries_and_track_sources(self):
        def fmt(span, record):
            return trace_registry._format_concise_display_title(
                span, record, task_title="任务标题",
                wp_title="WP-1 任务包标题", slice_title=None)
        self.assertEqual(fmt({}, {"role": "review"}), "WP-1 任务包标题")
        self.assertEqual(fmt({}, {"role": "supervision"}), "WP-1 任务包标题")
        self.assertEqual(fmt({}, {"role": "SUP-1"}), "WP-1 任务包标题")
        self.assertEqual(fmt({}, {"role": "SUPPORT"}), "任务标题")
        self.assertEqual(
            fmt({"raw_detail": {"role": "REVIEW-1"}}, {}),
            "WP-1 任务包标题")
        self.assertEqual(
            fmt({"track_id": "cli_dispatch:supervision"}, {}),
            "WP-1 任务包标题")
        self.assertEqual(
            trace_registry._format_concise_display_title(
                {"wp_id": "WP-1"}, {"role": "REVIEW-1"},
                task_title=None, wp_title="WP-10 评审包", slice_title=None),
            "WP-1 · WP-10 评审包")
        self.assertEqual(
            trace_registry._format_concise_display_title(
                {"wp_id": "WP-1"}, {"role": "REVIEW-1"},
                task_title=None, wp_title="WP-1 评审包", slice_title=None),
            "WP-1 评审包")

    def test_real_entry_role_boundary_for_support_and_audit_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_dispatch_telemetry(root, [
                _telemetry_record(
                    "support", role="SUPPORT", ts=100, wp_id="WP-1",
                    task_title="Task", wp_title="Package"),
                _telemetry_record(
                    "sup-1", role="SUP-1", ts=101, wp_id="WP-1",
                    task_title="Task", wp_title="Package"),
                _telemetry_record(
                    "review-1", role="REVIEW-1", ts=102, wp_id="WP-1",
                    task_title="Task", wp_title="Package"),
            ])
            timeline = build_trace_timeline(
                root, project_id="proj-a", topology=_empty_topology())
            by_id = {
                span["source_record_id"]: span
                for span in timeline["spans"]
                if span["source_kind"] == "cli_dispatch"
            }
            support = by_id["support"]
            self.assertEqual(support["track_id"], "cli_dispatch:exec")
            self.assertEqual(support["role_label"], "任务派发")
            self.assertEqual(support["display_title"], "Task")
            for dispatch_id, track_id, role_label in (
                    ("sup-1", "cli_dispatch:supervision", "独立监督"),
                    ("review-1", "cli_dispatch:review", "代码评审")):
                with self.subTest(dispatch_id=dispatch_id):
                    span = by_id[dispatch_id]
                    self.assertEqual(span["track_id"], track_id)
                    self.assertEqual(span["role_label"], role_label)
                    self.assertEqual(span["display_title"], "WP-1 · Package")

    def test_support_role_is_not_audit_span_in_review_flows(self):
        # (support_ts, sup_ts, review_ts): SUPPORT before / simultaneous / after.
        timing_cases = (
            (100, 101, 102),
            (101, 101, 102),
            (102, 101, 103),
        )
        for support_ts, sup_ts, review_ts in timing_cases:
            with self.subTest(support_ts=support_ts, sup_ts=sup_ts,
                              review_ts=review_ts), \
                    tempfile.TemporaryDirectory() as directory:
                root = _prepare_project_root(Path(directory))
                _write_dispatch_telemetry(root, [
                    _telemetry_record(
                        "exec-e3", role="EXEC-E3", ts=1,
                        slice_id="slice-1", wp_id="wp-1"),
                    _telemetry_record(
                        "support", role="SUPPORT", ts=support_ts,
                        slice_id="slice-1", wp_id="wp-1"),
                    _telemetry_record(
                        "sup-1", role="SUP-1", ts=sup_ts,
                        slice_id="slice-1", wp_id="wp-1"),
                    _telemetry_record(
                        "review-1", role="REVIEW-1", ts=review_ts,
                        slice_id="slice-1", wp_id="wp-1"),
                ])
                timeline = build_trace_timeline(
                    root, project_id="proj-a", topology=_empty_topology())
                by_id = {
                    span["source_record_id"]: span
                    for span in timeline["spans"]
                    if span["source_kind"] == "cli_dispatch"
                }
                self.assertEqual(
                    by_id["support"]["track_id"], "cli_dispatch:exec")
                support_id = by_id["support"]["span_id"]
                reviews = [
                    flow for flow in timeline["flows"]
                    if flow["relation_type"] == "reviews"
                ]
                for flow in reviews:
                    self.assertNotIn(
                        support_id,
                        (flow["from_endpoint_id"], flow["to_endpoint_id"]),
                    )
                pairs = {
                    (flow["from_endpoint_id"], flow["to_endpoint_id"])
                    for flow in reviews
                }
                for audit_id in ("sup-1", "review-1"):
                    self.assertIn(
                        (by_id["exec-e3"]["span_id"], by_id[audit_id]["span_id"]),
                        pairs,
                    )

    def test_audit_five_display_title_fallback_branches(self):
        fmt = trace_registry._format_concise_display_title
        audit = {"role": "REVIEW-1"}
        self.assertEqual(
            fmt({"wp_id": "__integration__"}, audit, task_title=None,
                wp_title=None, slice_title=None), "跨包集成验收")
        self.assertEqual(
            fmt({}, audit, task_title=None, wp_title="审监任务包标题",
                slice_title=None), "审监任务包标题")
        self.assertEqual(
            fmt({"wp_id": "WP-T3"}, audit, task_title=None,
                wp_title="审监任务包标题", slice_title=None),
            "WP-T3 · 审监任务包标题")
        self.assertEqual(
            fmt({}, audit, task_title="任务标题", wp_title=None,
                slice_title=None), "任务标题")
        self.assertEqual(
            fmt({}, audit, task_title=None, wp_title=None,
                slice_title="切片标题"), "切片标题")
        self.assertEqual(
            fmt({"label": "原始标签"}, audit, task_title=None,
                wp_title=None, slice_title=None), "原始标签")

    def test_prefix_strip_exposes_secrets_that_are_still_redacted(self):
        clean = trace_registry._clean_display_title_text
        self.assertEqual(clean("最终锚点关闭复核：sk-abcdefghijk 标题"), "标题")
        self.assertEqual(
            clean("冻结实施计划 v1.0：C:/Users/dev/secret 标题"), "标题")
        self.assertEqual(clean("最终锚点关闭复核：sk-abcdefghijk"), "")
        enriched = trace_registry._enrich_span_semantics(
            {"label": "`最终锚点关闭复核：原始标签`",
             "task_summary": "最终锚点关闭复核：sk-abcdefghijk"}, {}, {})
        self.assertEqual(enriched["label"], "原始标签")
        self.assertNotIn("task_summary", enriched)

    def test_enrichment_cleans_titles_and_pops_empty_without_raw_fallback(self):
        span = {
            "label": "`冻结实施计划 v1.0：脏标签`", "task_title": "旧标题",
            "wp_title": "旧工作包", "slice_title": "旧切片",
            "task_summary": "旧摘要",
        }
        record = {
            "task_title": "最终锚点关闭复核：记录标题",
            "wp_title": "sk-abcdefghijk",
            "slice_title": "冻结实施计划 v1.5：语义切片",
            "task_summary": "`最终锚点关闭复核：sk-abcdefghijk`",
            "summary": "回退摘要",
        }
        enriched = trace_registry._enrich_span_semantics(span, record, {})
        self.assertEqual(enriched["task_title"], "记录标题")
        self.assertNotIn("wp_title", enriched)
        self.assertEqual(enriched["slice_title"], "语义切片")
        self.assertEqual(enriched["task_summary"], "回退摘要")
        self.assertEqual(enriched["label"], "脏标签")
        dumped = json.dumps(enriched, ensure_ascii=False)
        for raw in ("最终锚点关闭复核", "sk-abcdefghijk", "旧标题", "旧切片"):
            self.assertNotIn(raw, dumped)

    def test_explicit_empty_summary_not_backfilled(self):
        explicit = {
            "task_title": "Task",
            "wp_title": "Package",
            "task_summary": "```最终锚点关闭复核：```",
        }
        enriched = trace_registry._enrich_span_semantics({}, explicit, {})
        self.assertNotIn("task_summary", enriched)
        self.assertEqual(enriched["task_title"], "Task")
        self.assertEqual(enriched["wp_title"], "Package")

        implicit = dict(explicit)
        implicit.pop("task_summary")
        enriched = trace_registry._enrich_span_semantics({}, implicit, {})
        self.assertEqual(enriched["task_summary"], "Task")

    def test_viewer_zero_leak_timeline_and_chrome_trace_dual_paths(self):
        plan_id = "plan-secret-20260101-v1.4"
        secret = "sk-abcdefghijklmnop"
        local_path = "C:/Users/dev/secret/task.md"
        span = {
            "span_id": "s-leak", "track_id": "cli_dispatch:exec",
            "source_kind": "cli_dispatch", "source_record_id": "dsp-leak",
            "label": "EXEC-E1 model-a", "status": "ok", "ts_ms": 1,
            "duration_ms": 2, "plan_id": plan_id,
            "task_title": f"最终锚点关闭复核：{secret} 标题",
            "wp_title": f"冻结实施计划 v1.4：{local_path}",
            "slice_title": "语义切片", "display_title": f"{plan_id} · 标题",
            "task_summary": f"摘要 {secret}", "raw_detail": {"prompt": secret},
        }
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA, "project_id": "proj-a",
            "projection_revision": "rev",
            "tracks": [{"track_id": "cli_dispatch:exec",
                        "label": "CLI Execution", "plugin_id": "p",
                        "kind": "source", "display_label": "开发实现"}],
            "spans": [span], "flows": [], "markers": [],
        }
        redacted = json.dumps(redact_trace_timeline_for_viewer(payload))
        viewer_trace = json.dumps(
            export_chrome_trace_json(payload, actor_role="viewer"))
        for dump in (redacted, viewer_trace):
            for forbidden in (plan_id, secret, local_path, "sk-", "C:/Users"):
                self.assertNotIn(forbidden, dump)


class TestTraceD1ThirdRoundRegressions(unittest.TestCase):
    def _fresh_budget(self):
        budget = trace_registry._semantic_budget()
        budget["trace_json_cache"] = {}
        return budget

    def test_explicit_run_manifest_requires_exact_project(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            requests = root / "coordination" / "requests"
            _write_json_file(requests / "req-noproj" / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice-a", "run_id": "run-a",
            })
            _write_json_file(requests / "req-wrong" / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice-b", "run_id": "run-b", "project_id": "proj-b",
            })
            _write_json_file(requests / "req-ok" / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice-c", "run_id": "run-c", "project_id": "proj-a",
            })
            payload = {"records": [], "diagnostics": {}}
            with mock.patch.object(
                trace_registry, "read_dispatch_telemetry_records",
                return_value=payload,
            ):
                items = query_trace_tasks(
                    root, project_id="proj-a",
                    actor={"role": "owner", "actor_id": "o"}, mode="tasks",
                )["items"]
            self.assertEqual(
                {item["task_key"] for item in items}, {"req-ok:slice-c"})

    def test_history_run_manifest_without_project_still_allowed(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            requests = root / "coordination" / "requests"
            _write_json_file(requests / "req-hist" / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice-h",
            })
            payload = {"records": [], "diagnostics": {}}
            with mock.patch.object(
                trace_registry, "_trace_history_run", return_value="run-h"
            ), mock.patch.object(
                trace_registry, "read_dispatch_telemetry_records",
                return_value=payload,
            ):
                items = query_trace_tasks(
                    root, project_id="proj-a",
                    actor={"role": "owner", "actor_id": "o"}, mode="tasks",
                )["items"]
            self.assertEqual(
                {item["task_key"] for item in items}, {"req-hist:slice-h"})

    def test_manifest_outcome_no_run_id_requires_unique_telemetry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            req = root / "coordination" / "requests" / "req-old"
            _write_json_file(req / "exec.json", {"dispatch_id": "d1"})
            manifest = {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice",
                "commits": [
                    {"wp_id": "A", "commit": "a" * 40, "receipt_path": "exec.json"}
                ],
                "started_at": 1000,
            }
            result = {
                "request_id": "req-old", "status": "completed",
                "terminal_at": 1700000000,
            }
            good = [_telemetry_record(
                "d1", project_id="proj-a", slice_id="slice",
                run_id="run-u", attempt_index=1,
            )]
            _write_json_file(req / "result.json", result)
            status, ms, src = trace_registry._trace_manifest_outcome(
                req, root, manifest, self._fresh_budget(), {"d1": good},
                "proj-a", "slice", "run-u",
            )
            self.assertEqual(
                (status, ms, src), ("succeeded", 1700000000000, "task_receipt"))

            conflicting = good + [_telemetry_record(
                "d1", project_id="proj-a", slice_id="slice",
                run_id="run-other", attempt_index=2,
            )]
            status, _, _ = trace_registry._trace_manifest_outcome(
                req, root, manifest, self._fresh_budget(), {"d1": conflicting},
                "proj-a", "slice", "run-u",
            )
            self.assertEqual(status, "unknown")

            # Unique run-a telemetry must not be credited to a different run.
            status, _, _ = trace_registry._trace_manifest_outcome(
                req, root, manifest, self._fresh_budget(), {"d1": good},
                "proj-a", "slice", "run-b",
            )
            self.assertEqual(status, "unknown")

            for bad_run in ("", "run-other"):
                _write_json_file(req / "result.json", dict(result, run_id=bad_run))
                status, _, _ = trace_registry._trace_manifest_outcome(
                    req, root, manifest, self._fresh_budget(), {"d1": good},
                    "proj-a", "slice", "run-u",
                )
                self.assertEqual(status, "unknown")

    def test_projection_revision_excludes_global_by_source_counts(self):
        def by_source(corrupt, unlinked, unreadable, mismatches):
            return {
                "dispatch_telemetry": {
                    "corrupt": corrupt, "unlinked": unlinked,
                    "unreadable": unreadable,
                    "receipt_mismatches": mismatches,
                    "unsafe_paths": ["p"], "version_conflicts": ["v"],
                }
            }

        common = (
            "epoch-a", {"task_key": "t", "run_version": "r"}, [], [], {}, {}, {}
        )
        rev_a = trace_registry._trace_projection_revision(
            *common, by_source(1, 2, 3, ["m1"]))
        rev_b = trace_registry._trace_projection_revision(
            *common, by_source(9, 9, 9, ["m1"]))
        self.assertEqual(rev_a, rev_b)
        rev_c = trace_registry._trace_projection_revision(
            *common, by_source(1, 2, 3, ["m2"]))
        self.assertNotEqual(rev_a, rev_c)

    def test_timeline_response_keeps_full_by_source_counts(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            req = root / "coordination" / "requests" / "req-diag"
            _write_json_file(req / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "slice_id": "slice", "run_id": "run", "project_id": "proj-a",
            })
            payload = {
                "records": [],
                "diagnostics": {"corrupt": 4, "unlinked": 5, "unreadable": 0},
            }
            with mock.patch.object(
                trace_registry, "read_dispatch_telemetry_records",
                return_value=payload,
            ):
                graph = query_trace_tasks(
                    root, project_id="proj-a",
                    actor={"role": "owner", "actor_id": "o"}, mode="timeline",
                    task_key="req-diag:slice", run_version="run",
                )
            by_source = graph["diagnostics"]["by_source"]["dispatch_telemetry"]
            self.assertEqual(by_source["corrupt"], 4)
            self.assertEqual(by_source["unlinked"], 5)
            self.assertEqual(by_source["unreadable"], 0)

    def test_turn_store_read_or_traversal_error_rejects_with_503(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks
        from synodx.policy.trace.trace_timeline_contract import TraceTaskError

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            _write_mobile_turn(root, "turn-old", {
                "schema": "mobile-task-turn/1",
                "status": "completed", "started_at": 1, "finished_at": 2,
            })
            _write_mobile_turn(root, "turn-new", {
                "schema": "mobile-task-turn/1",
                "status": "completed", "started_at": 3, "finished_at": 4,
            })
            turns = resolve_turn_store_dir(root)
            (turns / "turn-bad.json").write_text("{bad", encoding="utf-8")
            kw = dict(
                project_id="proj-a",
                actor={"role": "owner", "actor_id": "o"},
                mode="tasks",
            )
            items = query_trace_tasks(root, **kw)["items"]
            self.assertEqual(
                {item["title"]: item["status"] for item in items},
                {"Turn turn-old": "succeeded", "Turn turn-new": "succeeded"},
            )
            detail = query_trace_tasks(
                root,
                project_id="proj-a",
                actor={"role": "owner", "actor_id": "o"},
                mode="timeline",
                task_key=next(i["task_key"] for i in items if i["title"] == "Turn turn-new"),
                run_version=next(i["run_version"] for i in items if i["title"] == "Turn turn-new"),
            )
            self.assertEqual(
                detail["diagnostics"]["by_source"]["mobile_turns"]["corrupt"], 1)

            original_read_text = Path.read_text
            newest = turns / "turn-new.json"

            def deny_newest(path, *args, **kwargs):
                if path == newest:
                    raise PermissionError("denied")
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", deny_newest):
                with self.assertRaises(TraceTaskError) as caught:
                    query_trace_tasks(root, **kw)
            self.assertEqual(
                (caught.exception.status, caught.exception.code),
                (503, "trace_source_unavailable"),
            )

            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                with self.assertRaises(TraceTaskError) as caught:
                    query_trace_tasks(root, **kw)
            self.assertEqual(
                (caught.exception.status, caught.exception.code),
                (503, "trace_source_unavailable"),
            )


class TestTraceMobileLease(unittest.TestCase):
    """活跃移动回合由真实租约与 launch 证据支撑时报告 running。"""

    def _fresh_project(self):
        tmp = tempfile.TemporaryDirectory(prefix="trace-mobile-lease-")
        self.addCleanup(tmp.cleanup)
        return _prepare_project_root(Path(tmp.name))

    @contextlib.contextmanager
    def _native_journal(self):
        """让 Windows 专属 fencing 原语在任意平台以无副作用上下文运行。"""
        from synodx.storage.fencing import epoch_authority_registry as epochs
        from synodx.storage.fencing import scheduler_instance_lease as leases

        @contextlib.contextmanager
        def make_dirs(worktree_root, rel_parts=(), **kwargs):
            base = Path(worktree_root)
            base.mkdir(parents=True, exist_ok=True)
            for part in rel_parts:
                base = base / part
                base.mkdir(parents=True, exist_ok=True)
            yield

        def read_bytes(path):
            try:
                return Path(path).read_bytes()
            except FileNotFoundError:
                return None

        noop = lambda *args, **kwargs: contextlib.nullcontext()
        with mock.patch.object(leases, "_pin_and_ensure_parents", make_dirs), \
                mock.patch.object(leases, "_lock_journal_file", noop), \
                mock.patch.object(epochs, "_pin_and_ensure_parents", make_dirs), \
                mock.patch.object(epochs, "_lock_journal_file", noop), \
                mock.patch.object(epochs, "_read_nofollow_bytes", read_bytes):
            yield

    def _active_turn(self, root, *, launch_session="s-live", lease_now=None,
                     release=False, terminate=False):
        from synodx.telemetry.watchdog.mobile_task_executor_process import mark_attempt_launch_terminated, register_attempt_launch
        from synodx.storage.fencing.scheduler_instance_lease import acquire_or_renew_lease, release_lease
        from synodx.telemetry.watchdog.watchdog_runtime_telemetry import _pid_create_time_ns

        pid = os.getpid()
        stamp = _pid_create_time_ns(pid) or 1
        now = int(time.time())
        _write_mobile_turn(root, "turn-live", {
            "schema": "mobile-task-turn/1",
            "project_id": "proj-a",
            "status": "running",
            "session_id": "s-live",
            "attempt_id": "att-live",
            "created_at": now - 10,
            "started_at": now - 5,
            "attempt_started_at": now - 4,
            "worktree_path": str(root),
        })
        store = resolve_turn_store_dir(root)
        with self._native_journal():
            lease = acquire_or_renew_lease(
                store, project_id="proj-a", instance_id="test-scheduler",
                owner_pid=pid, owner_create_time_ns=stamp, ttl_sec=15,
                now_ts=lease_now, platform_name="nt",
                alive_fn=lambda value: True,
                create_time_fn=lambda value: stamp)
            if release:
                release_lease(store, project_id="proj-a",
                              instance_id="test-scheduler",
                              epoch=lease["epoch"])
        register_attempt_launch(
            root, attempt_id="att-live", owner_pid=pid,
            create_time_ns=stamp, worktree_path=str(root),
            session_id=launch_session, lease_epoch=lease["epoch"])
        if terminate:
            mark_attempt_launch_terminated(root, "att-live")

    def _root_status(self, root):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        items = query_trace_tasks(
            root, project_id="proj-a",
            actor={"role": "operator", "actor_id": "op-1"},
            mode="tasks", status="all", limit=20)["items"]
        matches = [item for item in items if item.get("title") == "Turn turn-live"]
        self.assertEqual(len(matches), 1, items)
        return matches[0]["status"], matches[0].get("terminal_source")

    def test_live_lease_and_launch_report_running(self):
        from synodx.storage.fencing.scheduler_instance_lease import peek_lease_state

        root = self._fresh_project()
        self._active_turn(root)
        state = peek_lease_state(
            resolve_turn_store_dir(root), project_id="proj-a")
        self.assertEqual(state["state"], "active")
        status, terminal = self._root_status(root)
        self.assertEqual(status, "running")
        self.assertIsNone(terminal)

    def test_distinct_active_worker_and_scheduler(self):
        from synodx.telemetry.watchdog.mobile_task_executor_process import register_attempt_launch
        from synodx.storage.fencing.scheduler_instance_lease import peek_lease_state

        root = self._fresh_project()
        self._active_turn(root)
        store_dir = resolve_turn_store_dir(root)
        lease = peek_lease_state(store_dir, project_id="proj-a")
        self.assertIsNotNone(lease)
        lease_pid = lease["owner_pid"]
        lease_ct = lease["owner_create_time_ns"]
        worker_pid = lease_pid + 1000
        worker_ct = lease_ct + 10
        register_attempt_launch(
            root,
            attempt_id="att-live",
            session_id="s-live",
            owner_pid=worker_pid,
            create_time_ns=worker_ct,
            lease_epoch=lease["epoch"],
            worktree_path=str(root),
        )
        alive_pids = {lease_pid, worker_pid}
        ct_map = {lease_pid: lease_ct, worker_pid: worker_ct}

        def fake_alive(pid):
            return pid in alive_pids

        def fake_ct(pid):
            return ct_map.get(pid)

        with mock.patch(
            "synodx.telemetry.watchdog.watchdog_runtime_telemetry.is_pid_alive",
            side_effect=fake_alive,
        ), mock.patch(
            "synodx.telemetry.watchdog.watchdog_runtime_telemetry._pid_create_time_ns",
            side_effect=fake_ct,
        ):
            self.assertEqual(self._root_status(root), ("running", None))
            ct_map[worker_pid] = worker_ct + 999
            self.assertEqual(self._root_status(root), ("unknown", None))

    def test_turn_seconds_and_milliseconds(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        for scale in (1, 1000):
            with tempfile.TemporaryDirectory() as directory:
                root = _prepare_project_root(Path(directory))
                _write_mobile_turn(
                    root,
                    "turn-ms",
                    dict(
                        schema="mobile-task-turn/1",
                        project_id="proj-a",
                        status="completed",
                        started_at=1700000000 * scale,
                        finished_at=1700000001 * scale,
                    ),
                )
                kw = dict(project_id="proj-a", actor={"role": "owner", "actor_id": "o"})
                q = query_trace_tasks(root, mode="tasks", **kw)["items"][0]
                d = query_trace_tasks(
                    root,
                    mode="timeline",
                    task_key=q["task_key"],
                    run_version=q["run_version"],
                    **kw,
                )
                self.assertEqual(q["started_at_ms"], 1700000000000)
                self.assertEqual(q["finished_at_ms"], 1700000001000)
                self.assertEqual(q["status"], "succeeded")
                self.assertEqual(d["task"]["started_at_ms"], 1700000000000)
                self.assertEqual(d["task"]["finished_at_ms"], 1700000001000)
                self.assertEqual(d["task"]["status"], "succeeded")
                self.assertEqual(d["spans"][0]["duration_ms"], 1000)

    def test_missing_live_evidence_stays_unknown(self):
        scenarios = (
            ("expired", {"lease_now": time.time() - 100}),
            ("released", {"release": True}),
            ("session_mismatch", {"launch_session": "s-other"}),
            ("terminated", {"terminate": True}),
        )
        for name, options in scenarios:
            with self.subTest(name=name):
                root = self._fresh_project()
                self._active_turn(root, **options)
                status, terminal = self._root_status(root)
                self.assertEqual(status, "unknown")
                self.assertIsNone(terminal)


class TestTraceD1JointReworkRegressions(unittest.TestCase):
    """INT-03: A executed, B depends on A but is undispatched.

    The detail DAG must still carry the A→B depends_on edge bound to the
    same-version implement.jsonl, with an empty-span node for B. This is a
    real red test: the current implementation drops the declared relation.
    """

    IMPL_REL = ".trellis/tasks/d1-joint/implement.jsonl"

    def _write_ab_scenario(self, root: Path, *, material_sha: str | None = None) -> str:
        """Build a real bound request: manifest + receipt + same-version packages + A execution."""
        runtime = resolve_project_runtime_dir(root)
        runtime.mkdir(parents=True, exist_ok=True)
        impl = root / self.IMPL_REL
        impl.parent.mkdir(parents=True, exist_ok=True)

        def pkg(wp: str, deps: list) -> str:
            return json.dumps({
                "wp_id": wp, "task_trait": "domain_module",
                "depends_on": deps, "write_set": [f"src/{wp.lower()}.py"],
            })

        impl.write_text(pkg("A", []) + "\n" + pkg("B", ["A"]) + "\n", encoding="utf-8")
        sha = hashlib.sha256(impl.read_bytes()).hexdigest()
        req = root / "coordination" / "requests" / "req-d1-joint"
        _write_json_file(req / "exec-receipt.json", {
            "dispatch_id": "d-a",
            "materials": [{
                "path": self.IMPL_REL, "sha256": material_sha or sha,
                "bytes": len(impl.read_bytes()),
            }],
        })
        _write_json_file(req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-d1", "run_id": "run-d1",
            "plan_sha256": "a" * 64, "started_at": "2026-01-01T00:00:00Z",
            "commits": [{
                "wp_id": "A", "commit": "1" * 40,
                "receipt_path": "exec-receipt.json",
            }],
        })
        record = _telemetry_record(
            "d-a", role="EXEC-E1", ts=1000, project_id="proj-a",
            slice_id="slice-d1", run_id="run-d1", wp_id="A",
            plan_anchor_digest="a" * 64, duration_ms=10,
        )
        (runtime / "dispatch-telemetry.jsonl").write_text(
            json.dumps(record) + "\n", encoding="utf-8")
        return sha

    def test_undispatched_dependent_wp_keeps_depends_on_edge(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            sha = self._write_ab_scenario(root)
            detail = query_trace_tasks(
                root, project_id="proj-a", actor={"role": "owner", "actor_id": "o"},
                mode="timeline", task_key="req-d1-joint:slice-d1",
                run_version="run-d1", limit=50,
            )
            # Valid A execution: one real span with timing; no fabricated B span.
            a_spans = [s for s in detail["spans"] if s.get("wp_id") == "A"]
            self.assertEqual(len(a_spans), 1)
            self.assertIsNotNone(a_spans[0]["ts_ms"])
            self.assertIsNotNone(a_spans[0]["duration_ms"])
            self.assertFalse([s for s in detail["spans"] if s.get("wp_id") == "B"])

            nodes = detail["dag"]["nodes"]
            a_node = [n for n in nodes if n.get("group_id") == "group:A"]
            b_node = [n for n in nodes if n.get("group_id") == "group:B"]
            dep_edges = [e for e in detail["dag"]["edges"]
                         if e.get("relation_type") == "depends_on"]
            a_to_b = [e for e in dep_edges if e.get("flow_id") == "dep:A->B"]

            # FAILS TODAY: the declared A→B relation is dropped because B has
            # no execution span. This is the missing declared relationship.
            self.assertTrue(a_to_b, "missing A->B depends_on edge in detail DAG")
            self.assertIn(sha[:12], a_to_b[0]["evidence_version"])
            self.assertEqual(len(a_node), 1)
            self.assertTrue(a_node[0]["span_ids"])
            self.assertEqual(len(b_node), 1)
            self.assertEqual(b_node[0]["span_ids"], [])
            self.assertEqual(a_to_b[0]["from_endpoint_id"], a_node[0]["node_id"])
            self.assertEqual(a_to_b[0]["to_endpoint_id"], b_node[0]["node_id"])

            # Viewer uses the safe projection: no source fields, empty by_source,
            # and the same relation survives with redacted evidence.
            viewer = {"role": "viewer", "actor_id": "v"}
            v_tasks = query_trace_tasks(root, project_id="proj-a", actor=viewer, mode="tasks")
            v_item = v_tasks["items"][0]
            v_detail = query_trace_tasks(
                root, project_id="proj-a", actor=viewer, mode="timeline",
                task_key=v_item["task_key"], run_version=v_item["run_version"], limit=50,
            )
            self.assertEqual(v_detail["diagnostics"]["by_source"], {})
            for span in v_detail["spans"]:
                self.assertEqual(set(span), {"span_id", "node_id", "track_id",
                                             "status", "ts_ms", "duration_ms", "label"})
            v_dep = [e for e in v_detail["dag"]["edges"]
                     if e.get("relation_type") == "depends_on"]
            self.assertEqual(len(v_dep), 1)
            self.assertEqual(v_dep[0]["evidence_version"], "[redacted]")

    def test_invalid_material_digest_does_not_create_dependency(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            self._write_ab_scenario(root, material_sha="0" * 64)
            detail = query_trace_tasks(
                root, project_id="proj-a", actor={"role": "owner", "actor_id": "o"},
                mode="timeline", task_key="req-d1-joint:slice-d1",
                run_version="run-d1", limit=50,
            )
            dep_edges = [e for e in detail["dag"]["edges"]
                         if e.get("relation_type") == "depends_on"]
            self.assertEqual(dep_edges, [])

    def test_conflicting_digest_must_not_reenter(self):
        from synodx.telemetry.trace.trace_lane_registry import query_trace_tasks

        with tempfile.TemporaryDirectory() as directory:
            root = _prepare_project_root(Path(directory))
            self._write_ab_scenario(root)
            impl = root / self.IMPL_REL
            receipt = root / "coordination" / "requests" / "req-d1-joint" / "exec-receipt.json"
            receipt_data = json.loads(receipt.read_bytes())
            material = receipt_data["materials"][0]
            next_impl = root / ".trellis" / "tasks" / "next" / "implement.jsonl"
            next_impl.parent.mkdir(parents=True, exist_ok=True)
            next_impl.write_bytes(impl.read_bytes() + b"\n")
            receipt_data["materials"] = [
                material,
                {
                    "path": next_impl.relative_to(root).as_posix(),
                    "sha256": hashlib.sha256(next_impl.read_bytes()).hexdigest(),
                    "bytes": next_impl.stat().st_size,
                },
                material,
            ]
            receipt.write_text(json.dumps(receipt_data))

            for role in ("owner", "viewer"):
                actor = {"role": role, "actor_id": "o"}
                item = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="tasks",
                )["items"][0]
                decision = query_trace_tasks(
                    root, project_id="proj-a", actor=actor, mode="timeline",
                    task_key=item["task_key"], run_version=item["run_version"],
                    limit=50,
                )
                self.assertEqual(decision["dag"]["edges"], [])
                if role == "owner":
                    by_source = decision["diagnostics"]["by_source"]
                    self.assertTrue(by_source["dispatch_telemetry"]["version_conflicts"])


class TraceFoundationPhaseOneTests(unittest.TestCase):
    """parallel_wp_task_trace_and_audit_timing@1.3 history, outcomes, audits."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self._git("init", "-q")
        self._git("config", "user.name", "Trace Test")
        self._git("config", "user.email", "trace@example.com")
        self.base_sha = self._commit_file("base.txt", "base\n", "base")
        self._git("branch", "-M", "main")
        _prepare_project_root(self.root)
        trace_registry._SEMANTIC_CATALOG_CACHE.clear()
        trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE.clear)
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear)

    def _git(self, *args):
        try:
            done = subprocess.run(
                ["git", "-C", str(self.root), *args], check=True,
                capture_output=True, text=True, encoding="utf-8")
        except FileNotFoundError:
            self.skipTest("git executable unavailable")
        return done.stdout.strip()

    def _commit_file(self, rel_path, content, message):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._git("add", rel_path)
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def _fresh_budget(self):
        budget = trace_registry._semantic_budget()
        budget["trace_json_cache"] = {}
        return budget

    def _req_dir(self, name):
        path = self.root / "coordination" / "requests" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _commit_entry(self, req_dir, *, wp_id, sha, did, slice_id,
                      ts=1000, anchor=None, run_id=None, project_id="proj-a",
                      role="EXEC-E2", extra=None):
        _write_json_file(req_dir / f"rec-{did}.json", {"dispatch_id": did})
        commit = {
            "wp_id": wp_id, "commit": sha,
            "receipt_path": f"rec-{did}.json",
        }
        record_extra = {"slice_id": slice_id, "wp_id": wp_id}
        if anchor is not None:
            record_extra["plan_anchor_digest"] = anchor
        if run_id is not None:
            record_extra["run_id"] = run_id
        record_extra.update(extra or {})
        record = _telemetry_record(
            did, role=role, ts=ts, project_id=project_id, **record_extra)
        return commit, record

    def _load_telemetry(self, records, project_id="proj-a"):
        _write_dispatch_telemetry(self.root, records)
        telemetry, _diag = trace_registry._trace_index_telemetry(
            self.root, project_id)
        return telemetry

    def _history_run(self, req_dir, manifest, telemetry, *,
                     project_id="proj-a", conflicted=None):
        return trace_registry._trace_history_run(
            req_dir, self.root, manifest, self._fresh_budget(), telemetry,
            project_id=project_id, conflicted_dispatch_ids=conflicted)

    def test_history_run_aggregates_parallel_dag_and_single_chain(self):
        self._git("checkout", "-b", "feat-a", self.base_sha)
        sha_a = self._commit_file("a.txt", "a\n", "A")
        self._git("checkout", "-b", "feat-b", self.base_sha)
        sha_b = self._commit_file("b.txt", "b\n", "B")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge A", "feat-a")
        sha_m1 = self._git("rev-parse", "HEAD")
        self._git("merge", "--no-ff", "-q", "-m", "merge B", "feat-b")
        sha_m2 = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-par")
        anchor = "a" * 64
        commits, records = [], []
        for wp, sha, did in (
            ("WP-A", sha_a, "d-par-a"), ("WP-B", sha_b, "d-par-b"),
            ("WP-M1", sha_m1, "d-par-m1"), ("WP-M2", sha_m2, "d-par-m2"),
        ):
            commit, rec = self._commit_entry(
                req, wp_id=wp, sha=sha, did=did, slice_id="slice-par",
                anchor=anchor)
            commits.append(commit)
            records.append(rec)
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-par",
            "base_commit": self.base_sha, "plan_sha256": anchor,
            "commits": commits,
        }
        telemetry = self._load_telemetry(records)
        got = self._history_run(req, manifest, telemetry)
        digest = hashlib.sha256(
            "|".join(sorted(
                ["d-par-a", "d-par-b", "d-par-m1", "d-par-m2"])
            ).encode("utf-8")).hexdigest()[:12]
        self.assertEqual(got, f"hist-{digest}")
        self.assertRegex(got, r"^hist-[0-9a-f]{12}$")
        self.assertEqual(got, self._history_run(req, manifest, telemetry))

        self._git("checkout", "-b", "chain", self.base_sha)
        c1 = self._commit_file("c1.txt", "c1\n", "C1")
        c2 = self._commit_file("c2.txt", "c2\n", "C2")
        chain_req = self._req_dir("req-chain")
        commits, records = [], []
        for wp, sha, did in (
            ("WP-C1", c1, "d-chain-1"), ("WP-C2", c2, "d-chain-2"),
        ):
            commit, rec = self._commit_entry(
                chain_req, wp_id=wp, sha=sha, did=did,
                slice_id="slice-chain")
            commits.append(commit)
            records.append(rec)
        chain_manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-chain",
            "base_commit": self.base_sha, "commits": commits,
        }
        chain_telemetry = self._load_telemetry(records)
        self.assertEqual(
            self._history_run(chain_req, chain_manifest, chain_telemetry),
            "d-chain-1")

    def test_history_run_rejects_external_parent_and_cycle(self):
        self._git("checkout", "-b", "ext", self.base_sha)
        sha_x = self._commit_file("x.txt", "x\n", "X")
        sha_y = self._commit_file("y.txt", "y\n", "Y")
        req = self._req_dir("req-ext")
        commit, rec = self._commit_entry(
            req, wp_id="WP-Y", sha=sha_y, did="d-y", slice_id="slice-1")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-1",
            "base_commit": self.base_sha, "commits": [commit],
        }
        telemetry = self._load_telemetry([rec])
        self.assertIsNone(self._history_run(req, manifest, telemetry))

        self._git("checkout", "main")
        sha_p = self._commit_file("p.txt", "p\n", "P")
        sha_q = self._commit_file("q.txt", "q\n", "Q")
        cycle_req = self._req_dir("req-cycle")
        commits, records = [], []
        for wp, sha, did in (
            ("WP-P", sha_p, "d-cycle-p"), ("WP-Q", sha_q, "d-cycle-q"),
        ):
            entry, record = self._commit_entry(
                cycle_req, wp_id=wp, sha=sha, did=did, slice_id="slice-1")
            commits.append(entry)
            records.append(record)
        cycle_manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-1",
            "base_commit": self.base_sha, "commits": commits,
        }
        cycle_telemetry = self._load_telemetry(records)
        cyclic_parents = {
            sha_p.lower(): [sha_q.lower()],
            sha_q.lower(): [sha_p.lower()],
        }
        with mock.patch.object(
            trace_registry, "_trace_git_parents",
            return_value=cyclic_parents,
        ):
            self.assertIsNone(
                self._history_run(cycle_req, cycle_manifest, cycle_telemetry))

    def test_history_run_rejects_project_slice_and_plan_mismatches(self):
        sha_a = self._commit_file("a2.txt", "a2\n", "A2")
        req = self._req_dir("req-mismatch")
        commit, rec = self._commit_entry(
            req, wp_id="WP-A", sha=sha_a, did="d-mis", slice_id="slice-1")
        base_manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-1",
            "base_commit": self.base_sha, "commits": [commit],
        }
        bad_project = dict(rec, project_id="proj-other")
        wrong_telemetry = self._load_telemetry([bad_project], "proj-other")
        self.assertIsNone(
            self._history_run(req, base_manifest, wrong_telemetry))
        bad_slice = dict(rec, slice_id="slice-other")
        self.assertIsNone(self._history_run(
            req, base_manifest, self._load_telemetry([bad_slice])))

        anchor = "b" * 64
        anchored_rec = dict(rec, plan_anchor_digest=anchor)
        manifest_with_plan = dict(base_manifest, plan_sha256=anchor)
        self.assertIsNone(self._history_run(
            req, manifest_with_plan, self._load_telemetry([rec])))
        self.assertIsNone(self._history_run(
            req, base_manifest,
            self._load_telemetry([anchored_rec])))

    def test_build_verified_dispatch_slice_map_explicit_history_conflict(self):
        sha_hist = self._commit_file("hist.txt", "hist\n", "hist")
        hist_req = self._req_dir("req-hist-map")
        hist_commit, hist_rec = self._commit_entry(
            hist_req, wp_id="WP-H", sha=sha_hist, did="d-hist",
            slice_id="slice-hist")
        _write_json_file(hist_req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-hist",
            "base_commit": self.base_sha, "commits": [hist_commit],
        })
        explicit_req = self._req_dir("req-explicit-map")
        exp_commit, exp_rec = self._commit_entry(
            explicit_req, wp_id="WP-E", sha="c" * 40, did="d-exp",
            slice_id="slice-exp", run_id="run-exp")
        _write_json_file(explicit_req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-exp",
            "run_id": "run-exp", "commits": [exp_commit],
        })
        conflict_records = []
        for name, run_id, slice_id in (
            ("req-conflict-a", "run-ca", "slice-ca"),
            ("req-conflict-b", "run-cb", "slice-cb"),
        ):
            req = self._req_dir(name)
            commit, rec = self._commit_entry(
                req, wp_id="WP-SHARED", sha="d" * 40, did="d-conflict",
                slice_id=slice_id, run_id=run_id)
            conflict_records.append(dict(rec, slice_id=None))
            _write_json_file(req / "dispatch-manifest.json", {
                "schema": "dispatch-governance-manifest/1",
                "project_id": "proj-a", "slice_id": slice_id,
                "run_id": run_id, "commits": [commit],
            })
        # Include both the correct request binding and the conflicting second
        # request binding for the shared dispatch_id in the same JSONL index.
        self.assertEqual(len(conflict_records), 2)
        records = [hist_rec, exp_rec, *conflict_records]
        self._load_telemetry(records)
        mapping = trace_registry.build_verified_dispatch_slice_map(
            self.root, "proj-a")
        self.assertEqual(mapping, {
            "d-hist": "slice-hist", "d-exp": "slice-exp"})
        self.assertNotIn("d-conflict", mapping)
        detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="timeline",
            task_key="req-conflict-a:slice-ca", run_version="run-ca",
            limit=50)
        self.assertEqual(detail["spans"], [])

    def test_legacy_exec_bounds_align_child_span_and_manifest_root_summary(self):
        self._git("checkout", "-b", "feat-bounds", self.base_sha)
        sha_a = self._commit_file("bounds.txt", "bounds\n", "bounds")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge bounds", "feat-bounds")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-bounds")
        commit, rec = self._commit_entry(
            req, wp_id="WP-B", sha=sha_a, did="d-bounds",
            slice_id="slice-bounds", ts=100, extra={"duration_ms": 5000})
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-bounds",
            "base_commit": self.base_sha, "commits": [commit],
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        (req / "result.md").write_text(
            f"状态: 已完成\nmerged_to_local_main: true\n"
            f"merge_commit_sha: {merge_sha}\n", encoding="utf-8")
        telemetry = self._load_telemetry([rec])
        bounds = trace_registry._trace_manifest_observed_bounds(
            req, self.root, manifest, self._fresh_budget(), telemetry,
            "d-bounds", "slice-bounds")
        self.assertEqual(bounds, (95000, 100000, 5000, "telemetry_bounds"))
        child = trace_registry._dispatch_span(rec, 0, "proj-a")
        self.assertEqual(child["ts_ms"], 95000)
        self.assertEqual(child["finished_ts_ms"], 100000)
        root_task = trace_registry._trace_build_manifest_root_task(
            req, self.root, manifest, self._fresh_budget(), telemetry,
            "proj-a", "slice-bounds", "d-bounds",
            "req-bounds:slice-bounds", {}, set())
        self.assertEqual(root_task["status"], "succeeded")
        self.assertEqual(root_task["started_at_ms"], 95000)
        self.assertEqual(root_task["finished_at_ms"], 100000)
        self.assertEqual(root_task["observed_started_at_ms"], 95000)
        self.assertEqual(root_task["observed_finished_at_ms"], 100000)

    def test_attempt_index_mismatch_returns_no_audit_or_failover_match(self):
        record = _telemetry_record(
            "d-attempt-mismatch", role="REVIEW-1", ts=100,
            slice_id="slice-a", wp_id="WP-A", attempt_index=1)
        telemetry = {"d-attempt-mismatch": [record]}
        receipt = {"dispatch_id": "d-attempt-mismatch", "attempt_index": 2}
        self.assertIsNone(trace_registry._trace_match_audit_telemetry(
            telemetry, receipt, "slice-a", "WP-A", "REVIEW-1"))
        self.assertIsNone(trace_registry._trace_failover_matched_telemetry(
            telemetry,
            {"dispatch_id": "d-attempt-mismatch", "attempt_index": 2}))
        matching = {"dispatch_id": "d-attempt-mismatch", "attempt_index": 1}
        self.assertEqual(trace_registry._trace_match_audit_telemetry(
            telemetry, matching, "slice-a", "WP-A", "REVIEW-1"), record)
        self.assertEqual(trace_registry._trace_failover_matched_telemetry(
            telemetry, matching), record)

    def test_result_md_positive_returns_declared_and_fills_observed_span(self):
        self._git("checkout", "-b", "feat-out", self.base_sha)
        sha_a = self._commit_file("out.txt", "out\n", "out")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge out", "feat-out")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-out-positive")
        commit, rec = self._commit_entry(
            req, wp_id="WP-A", sha=sha_a, did="d-out-a",
            slice_id="slice-out", ts=1000, extra={"duration_ms": 50})
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-out",
            "base_commit": self.base_sha, "commits": [commit],
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        (req / "result.md").write_text(
            f"状态: 已完成\nmerged_to_local_main: true\n"
            f"merge_commit_sha: {merge_sha}\n", encoding="utf-8")
        _write_dispatch_telemetry(self.root, [rec])
        outcome = trace_registry._trace_manifest_outcome(
            req, self.root, manifest, self._fresh_budget(), {},
            "proj-a", "slice-out", "d-out-a")
        self.assertEqual(
            outcome, ("succeeded", None, "result_md_declared"))
        detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="timeline",
            task_key="req-out-positive:slice-out",
            run_version="d-out-a", limit=50)
        task = detail["task"]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["terminal_source"], "result_md_declared")
        self.assertEqual(task["started_at_ms"], 999_950)
        self.assertEqual(task["finished_at_ms"], 1_000_000)
        self.assertEqual(task["observed_started_at_ms"], 999_950)
        self.assertEqual(task["observed_finished_at_ms"], 1_000_000)

    def test_result_md_negative_and_parallel_candidate_stays_unknown(self):
        self._git("checkout", "-b", "feat-par-a", self.base_sha)
        sha_a = self._commit_file("pa.txt", "pa\n", "A")
        self._git("checkout", "-b", "feat-par-b", self.base_sha)
        sha_b = self._commit_file("pb.txt", "pb\n", "B")
        self._git("checkout", "main")
        self._git("merge", "--ff-only", "-q", "feat-par-a")
        req = self._req_dir("req-out-neg")
        commit_a, rec_a = self._commit_entry(
            req, wp_id="WP-A", sha=sha_a, did="d-neg-a",
            slice_id="slice-neg")
        commit_b, rec_b = self._commit_entry(
            req, wp_id="WP-B", sha=sha_b, did="d-neg-b",
            slice_id="slice-neg")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-neg",
            "run_id": "run-neg", "base_commit": self.base_sha,
            "commits": [commit_a, commit_b],
        }
        _write_dispatch_telemetry(self.root, [rec_a, rec_b])
        cases = (
            "accepted: true\n",
            f"说明：历史提交 {sha_a} 已合入 main，但未声明合并字段。\n",
            f"merged_to_local_main: true\n"
            f"说明：历史提交 {sha_a} 已合入 main，但未声明合并字段。\n",
        )
        for text in cases:
            with self.subTest(text=text):
                (req / "result.md").write_text(text, encoding="utf-8")
                self.assertEqual(
                    trace_registry._trace_manifest_outcome(
                        req, self.root, manifest, self._fresh_budget(), {},
                        "proj-a", "slice-neg", "run-neg"),
                    ("unknown", None, None))
        (req / "result.md").write_text(
            f"merged_to_local_main: true\ncandidate: {sha_a}\n",
            encoding="utf-8")
        self.assertEqual(
            trace_registry._trace_manifest_outcome(
                req, self.root, manifest, self._fresh_budget(), {},
                "proj-a", "slice-neg", "run-neg"),
            ("unknown", None, None))
        root_task = trace_registry._trace_build_manifest_root_task(
            req, self.root, manifest, self._fresh_budget(),
            self._load_telemetry([rec_a, rec_b]), "proj-a", "slice-neg",
            "run-neg", "req-out-neg:slice-neg", {}, set())
        self.assertEqual(root_task["status"], "unknown")
        self.assertIsNone(root_task["finished_at_ms"])
        for text in (
            f"merged_to_local_main: true\nmerged_to_local_main: false\n"
            f"candidate: {sha_a}\n",
            f"merged_to_local_main: true\nsuperseded_by: req-next\n"
            f"merge_commit_sha: {sha_a}\n",
        ):
            with self.subTest(conflict=text):
                (req / "result.md").write_text(text, encoding="utf-8")
                self.assertEqual(
                    trace_registry._trace_manifest_outcome(
                        req, self.root, manifest, self._fresh_budget(), {},
                        "proj-a", "slice-neg", "run-neg"),
                    ("unknown", None, None))

    def test_result_md_rejects_feature_branch_only_merge(self):
        self._git("checkout", "-b", "feat-only", self.base_sha)
        sha_a = self._commit_file("only.txt", "only\n", "only")
        req = self._req_dir("req-out-branch")
        commit, _rec = self._commit_entry(
            req, wp_id="WP-A", sha=sha_a, did="d-branch",
            slice_id="slice-branch")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-branch",
            "commits": [commit],
        }
        (req / "result.md").write_text(
            f"merged_to_local_main: true\nmerge_commit_sha: {sha_a}\n",
            encoding="utf-8")
        self.assertEqual(
            trace_registry._trace_manifest_outcome(
                req, self.root, manifest, self._fresh_budget(), {},
                "proj-a", "slice-branch", "run-branch"),
            ("unknown", None, None))

    def test_audit_timing_semantics_support_ok_and_usage_summary(self):
        detail = self._seed_audit_scenario()
        self._assert_audit_spans_and_semantics(detail)
        self._assert_task_usage_summary(detail["task"]["usage_summary"])

    def test_axis_one_all_legal_verdicts_keep_execution_status_separate(self):
        roles = {"PASS": "REVIEW-1", "SUPPORT": "SUP-1",
                 "ADVISORY_PASS": "ADVISORY-1"}
        expected = {"PASS": "ok", "SUPPORT": "ok", "CLEAR": "ok",
                    "CONCERNS": "ok", "CHANGES_REQUESTED": "failed",
                    "BLOCK": "blocked"}
        for expected_reply, verdicts in dispatch_command._AUDIT_VERDICT_BY_ROLE.items():
            for verdict in verdicts:
                with self.subTest(expected_reply=expected_reply, verdict=verdict):
                    role = roles[expected_reply]
                    receipt = {"verdict": verdict, "dispatch_id": "audit-1",
                               "seat": {"model_id": "model-test"}}
                    spans, edges = [], []
                    trace_registry._trace_add_review_node(
                        receipt, role, "WP-A", "a" * 40, "task-a",
                        {"span_id": "exec-a"}, spans, edges, set())
                    self.assertEqual(spans[0]["status"], expected[verdict])
                    self.assertEqual(spans[0]["audit_verdict"], verdict)
                    self.assertEqual(spans[0]["selected_model"], "model-test")
                    _write_dispatch_telemetry(self.root, [
                        _telemetry_record("audit-1", role=role, ts=100,
                                          audit_verdict=verdict)])
                    timeline = build_trace_timeline(
                        self.root, project_id="proj-a", topology=_empty_topology())
                    physical = next(s for s in timeline["spans"]
                                    if s["source_record_id"] == "audit-1")
                    self.assertEqual(physical["status"], "ok")
                    self.assertEqual(physical["audit_verdict"], verdict)

    def _audit_receipt(self, req, role, verdict, dispatch_id, sha_a,
                       policy_digest):
        receipt = {
            "schema": "wp-audit-receipt/1",
            "slice_id": "slice-audit", "wp_id": "WP-A",
            "effective_policy_digest": policy_digest,
            "code_anchor_commit": sha_a, "verdict": verdict,
            "seat": {"role": role, "pool": "pool-paid",
                     "model": "model-paid"},
        }
        if dispatch_id is not None:
            receipt["dispatch_id"] = dispatch_id
        _write_json_file(req / f"audit-{role.lower()}.json", receipt)

    def _audit_telemetry_records(self):
        return [
            _telemetry_record(
                "d-audit-review", role="REVIEW-1", ts=1200,
                project_id="proj-a", slice_id="slice-audit",
                wp_id="WP-A", duration_ms=30, pool="pool-paid",
                model="model-paid",
                token_usage={
                    "usage_source": "runtime_reported",
                    "input_tokens": 200, "output_tokens": 100,
                    "total_tokens": 300,
                },
                cost_estimate={
                    "schema": "cost-estimate/1",
                    "usage_source": "unknown",
                    "cost_source": "free_tier_policy", "cost_usd": 0.0,
                },
                credit_multiplier=0.0),
            _telemetry_record(
                "d-audit-sup", role="SUP-1", ts=1300,
                project_id="proj-a", slice_id="slice-audit",
                wp_id="WP-A", duration_ms=40, pool="pool-free",
                model="model-free",
                token_usage={
                    "usage_source": "runtime_reported",
                    "input_tokens": None, "output_tokens": None,
                    "total_tokens": 40,
                }),
            _telemetry_record(
                "d-audit-r3a", role="REVIEW-3", ts=1400,
                project_id="proj-a", slice_id="slice-audit",
                wp_id="WP-A", duration_ms=10, pool="pool-free",
                model="model-free"),
            _telemetry_record(
                "d-audit-r3b", role="REVIEW-3", ts=1500,
                project_id="proj-a", slice_id="slice-audit",
                wp_id="WP-A", duration_ms=20, pool="pool-free",
                model="model-free"),
        ]

    def _seed_audit_scenario(self):
        sha_a = self._commit_file("au-a.txt", "au-a\n", "au-a")
        sha_b = self._commit_file("au-b.txt", "au-b\n", "au-b")
        req = self._req_dir("req-audit")
        plan_path = req / "plan-frozen-v1.0.md"
        plan_path.write_text(
            "# 审计切片总计划\n\nslice_id: slice-audit\n\n"
            "### WP-A：核心底座与成本契约（2 文件）\n"
            "### WP-B：扩展实现验证（1 文件）\n", encoding="utf-8")
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        policy_digest = "e" * 64
        commits, records = [], []
        exec_specs = (
            ("WP-A", sha_a, "d-exec-a", 1000, {
                "duration_ms": 100, "pool": "pool-paid",
                "model": "model-paid",
                "token_usage": {
                    "usage_source": "runtime_reported",
                    "input_tokens": 1000, "output_tokens": 500,
                    "total_tokens": 1500,
                },
                "cost_estimate": {
                    "schema": "cost-estimate/1",
                    "usage_source": "runtime_reported",
                    "cost_source": "pricing_table",
                    "cost_usd": 1.25,
                },
                "credit_multiplier": 0.5,
            }),
            ("WP-B", sha_b, "d-exec-b", 1100, {
                "duration_ms": 100, "pool": "pool-unknown",
                "model": "model-unknown", "credit_multiplier": 0.0,
            }),
        )
        for wp, sha, did, ts, extra in exec_specs:
            commit, rec = self._commit_entry(
                req, wp_id=wp, sha=sha, did=did, slice_id="slice-audit",
                ts=ts, anchor=plan_sha, run_id="run-audit", extra=extra)
            commits.append(commit)
            records.append(rec)
        audit_receipts = {
            "REVIEW-1": ("PASS", "d-audit-review"),
            "SUP-1": ("SUPPORT", None),
            "REVIEW-2": ("PASS", None),
            "REVIEW-3": ("PASS", None),
        }
        for role, (verdict, dispatch_id) in audit_receipts.items():
            self._audit_receipt(
                req, role, verdict, dispatch_id, sha_a, policy_digest)
        records.extend(self._audit_telemetry_records())
        seats = [
            {"role": role, "blind": False,
             "audit_receipt_path": f"audit-{role.lower()}.json"}
            for role in audit_receipts
        ]
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-audit",
            "run_id": "run-audit", "plan_id": "plan-audit-v1.0",
            "plan_sha256": plan_sha,
            "plan_file_path": "plan-frozen-v1.0.md",
            "effective_policy_digest": policy_digest,
            "commits": commits,
            "work_packages": {"WP-A": {"audit_seats": seats}},
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        _write_dispatch_telemetry(self.root, records)
        return trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="timeline",
            task_key="req-audit:slice-audit", run_version="run-audit",
            limit=50)

    def _audit_span(self, detail, role):
        for span in detail["spans"]:
            record_id = span.get("source_record_id") or ""
            if record_id.startswith(f"{role}+"):
                return span
        self.fail(f"missing audit span for {role}")

    def _assert_audit_spans_and_semantics(self, detail):
        review1 = self._audit_span(detail, "REVIEW-1")
        self.assertEqual(review1["ts_ms"], 1_200_000)
        self.assertEqual(review1["duration_ms"], 30)
        self.assertEqual(review1["pool"], "pool-paid")
        self.assertEqual(review1["selected_model"], "model-paid")
        self.assertEqual(review1["token_usage"]["input_tokens"], 200)
        self.assertEqual(review1["token_usage"]["output_tokens"], 100)
        self.assertEqual(
            review1["cost_estimate"]["cost_source"], "free_tier_policy")
        self.assertEqual(review1["cost_estimate"]["cost_usd"], 0.0)
        sup1 = self._audit_span(detail, "SUP-1")
        self.assertEqual(sup1["ts_ms"], 1_300_000)
        self.assertEqual(sup1["duration_ms"], 40)
        self.assertEqual(sup1["pool"], "pool-free")
        self.assertEqual(sup1["selected_model"], "model-free")
        self.assertEqual(sup1["token_usage"]["total_tokens"], 40)
        self.assertEqual(
            sup1["cost_estimate"]["cost_source"], "total_tokens_unsplit")
        self.assertIsNone(sup1["cost_estimate"]["cost_usd"])
        self.assertEqual(sup1["status"], "ok")
        self.assertEqual(sup1["audit_verdict"], "SUPPORT")
        for role in ("REVIEW-2", "REVIEW-3"):
            span = self._audit_span(detail, role)
            self.assertIsNone(span["ts_ms"])
            self.assertIsNone(span["duration_ms"])
        nodes = detail["dag"]["nodes"]
        sup_node = next(
            node for node in nodes if node["node_id"] == sup1["span_id"])
        self.assertEqual(sup_node["status"], "ok")
        self.assertEqual(sup_node["audit_verdict"], "SUPPORT")
        self.assertEqual(sup_node["wp_id"], "WP-A")
        self.assertEqual(sup_node["role_label"], "独立监督")
        self.assertTrue(sup_node["display_title"])
        exec_a = next(
            span for span in detail["spans"]
            if span.get("source_record_id") == "d-exec-a")
        exec_node = next(
            node for node in nodes if node["node_id"] == exec_a["span_id"])
        self.assertEqual(exec_node["wp_id"], "WP-A")
        self.assertEqual(exec_node["role_label"], "开发实现")
        self.assertTrue(exec_node["display_title"])
        self.assertIn("核心底座与成本契约", exec_node["group_label"])
        review_node = next(
            node for node in nodes if node["node_id"] == review1["span_id"])
        self.assertEqual(review_node["role_label"], "代码评审")
        self.assertEqual(review_node["audit_verdict"], "PASS")
        self.assertTrue(review_node["display_title"])
        self.assertIn("核心底座与成本契约", review_node["group_label"])

    def _assert_task_usage_summary(self, summary):
        self.assertEqual(summary["total_model_calls"], 6)
        self.assertEqual(summary["token_covered_count"], 3)
        self.assertEqual(summary["input_tokens"], 1200)
        self.assertEqual(summary["output_tokens"], 600)
        self.assertIsNone(summary["total_tokens"])
        self.assertEqual(summary["known_total_tokens_subtotal"], 1840)
        self.assertEqual(summary["total_tokens_covered_count"], 3)
        self.assertEqual(summary["priced_call_count"], 1)
        self.assertEqual(summary["free_tier_call_count"], 1)
        self.assertEqual(summary["total_tokens_unsplit_count"], 1)
        self.assertEqual(summary["unknown_cost_count"], 3)
        self.assertEqual(summary["known_cost_usd"], 1.25)
        self.assertEqual(summary["cost_covered_count"], 2)
        self.assertEqual(summary["cost_coverage_ratio"], 0.3333)
        self.assertEqual(summary["cost_source"], "partial")
        self.assertEqual(summary["usage_source"], "runtime_reported")
        self.assertEqual(summary["credit_multiplier_total"], 0.5)
        self.assertEqual(summary["credit_known_count"], 3)
        self.assertEqual(summary["zero_credit_count"], 2)

    def test_result_md_truncated_beyond_limit_fails_closed_unknown(self):
        self._git("checkout", "-b", "feat-trunc", self.base_sha)
        sha_a = self._commit_file("trunc.txt", "trunc\n", "trunc")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge trunc", "feat-trunc")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-out-trunc")
        commit, _rec = self._commit_entry(
            req, wp_id="WP-T", sha=sha_a, did="d-trunc",
            slice_id="slice-trunc")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-trunc",
            "run_id": "run-trunc", "base_commit": self.base_sha,
            "commits": [commit],
        }
        declaration = (
            "merged_to_local_main: true\n"
            f"merge_commit_sha: {merge_sha}\n"
        )
        result_path = req / "result.md"
        result_path.write_text(declaration + "x" * 70000, encoding="utf-8")
        self.assertGreater(result_path.stat().st_size, 65536)
        self.assertEqual(
            trace_registry._trace_manifest_outcome(
                req, self.root, manifest, self._fresh_budget(), {},
                "proj-a", "slice-trunc", "run-trunc"),
            ("unknown", None, None))
        result_path.write_text(declaration, encoding="utf-8")
        self.assertEqual(
            trace_registry._trace_manifest_outcome(
                req, self.root, manifest, self._fresh_budget(), {},
                "proj-a", "slice-trunc", "run-trunc"),
            ("succeeded", None, "result_md_declared"))

    def test_result_md_same_line_direct_and_second_explicit_sha_abstains(self):
        self._git("checkout", "-b", "feat-dup", self.base_sha)
        sha_a = self._commit_file("dup.txt", "dup\n", "dup")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge dup", "feat-dup")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-out-dup")
        commit, _rec = self._commit_entry(
            req, wp_id="WP-D", sha=sha_a, did="d-dup",
            slice_id="slice-dup")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-dup",
            "run_id": "run-dup", "base_commit": self.base_sha,
            "commits": [commit],
        }
        text = (
            "merged_to_local_main: true\n"
            f"merge_commit_sha: {merge_sha} merge_commit_sha: {sha_a}\n"
        )
        merged, shas = trace_registry._trace_result_md_parse(text)
        self.assertTrue(merged)
        self.assertEqual(len(shas), 2)
        self.assertEqual(set(shas), {merge_sha, sha_a})
        (req / "result.md").write_text(text, encoding="utf-8")
        self.assertEqual(
            trace_registry._trace_manifest_outcome(
                req, self.root, manifest, self._fresh_budget(), {},
                "proj-a", "slice-dup", "run-dup"),
            ("unknown", None, None))

    def test_result_md_same_line_colon_and_pipe_dual_anchors_abstain(self):
        self._git("checkout", "-b", "feat-dual", self.base_sha)
        sha_a = self._commit_file("dual.txt", "dual\n", "dual")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", "merge dual", "feat-dual")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-out-dual")
        commit, _rec = self._commit_entry(
            req, wp_id="WP-DUAL", sha=sha_a, did="d-dual",
            slice_id="slice-dual")
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-dual",
            "run_id": "run-dual", "base_commit": self.base_sha,
            "commits": [commit],
        }
        cases = (
            f"merge_commit_sha: {merge_sha} candidate: {sha_a}",
            f"| candidate | {sha_a} | merge_commit_sha | {merge_sha} |",
        )
        for declaration in cases:
            with self.subTest(declaration=declaration):
                text = f"merged_to_local_main: true\n{declaration}\n"
                merged, shas = trace_registry._trace_result_md_parse(text)
                self.assertTrue(merged)
                self.assertEqual(len(shas), 2)
                self.assertEqual(set(shas), {merge_sha, sha_a})
                (req / "result.md").write_text(text, encoding="utf-8")
                self.assertEqual(
                    trace_registry._trace_manifest_outcome(
                        req, self.root, manifest, self._fresh_budget(), {},
                        "proj-a", "slice-dual", "run-dual"),
                    ("unknown", None, None))

    def _write_unified_audit_fixture(self):
        sha_a = self._commit_file("ua.txt", "ua\n", "ua")
        sha_b = self._commit_file("ub.txt", "ub\n", "ub")
        req = self._req_dir("req-unified-audit")
        policy_digest = "f" * 64
        unified = sha_a
        commits, records = [], []
        for wp, sha, did, ts in (
                ("WP-A", sha_a, "d-ua-a", 1000),
                ("WP-B", sha_b, "d-ub-b", 1100)):
            commit, rec = self._commit_entry(
                req, wp_id=wp, sha=sha, did=did,
                slice_id="slice-unified", ts=ts, run_id="run-unified")
            commits.append(commit)
            records.append(rec)
        seats_by_wp = {}
        for wp_key, role, verdict, fname, tokens in (
                ("WP-A", "REVIEW-1", "PASS", "audit-ua.json", 200),
                ("WP-B", "SUP-1", "SUPPORT", "audit-ub.json", 300),
                ("__integration__", "REVIEW-2", "PASS",
                 "audit-int.json", 400)):
            _write_json_file(req / fname, {
                "schema": "wp-audit-receipt/1",
                "slice_id": "slice-unified", "wp_id": wp_key,
                "effective_policy_digest": policy_digest,
                "code_anchor_commit": unified, "verdict": verdict,
                "seat": {"role": role, "pool": "pool-audit",
                         "model": "model-audit"},
            })
            seats_by_wp.setdefault(wp_key, []).append({
                "role": role, "blind": False,
                "audit_receipt_path": fname,
            })
            records.append(_telemetry_record(
                f"d-audit-{role.lower()}", role=role, ts=1200 + tokens,
                project_id="proj-a", slice_id="slice-unified",
                wp_id=wp_key, duration_ms=30,
                token_usage={
                    "usage_source": "runtime_reported",
                    "input_tokens": tokens,
                    "output_tokens": tokens // 2,
                    "total_tokens": tokens + tokens // 2,
                },
                cost_estimate={
                    "schema": "cost-estimate/1",
                    "usage_source": "runtime_reported",
                    "cost_source": "pricing_table", "cost_usd": 0.5,
                },
                credit_multiplier=0.25))
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-unified",
            "run_id": "run-unified",
            "effective_policy_digest": policy_digest,
            "code_anchor_commit": unified,
            "commits": commits,
            "work_packages": {
                wp_key: {"audit_seats": seats}
                for wp_key, seats in seats_by_wp.items()
            },
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        _write_dispatch_telemetry(self.root, records)
        return unified

    def test_unified_code_anchor_includes_all_wp_and_integration_audits(self):
        unified = self._write_unified_audit_fixture()
        detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="timeline",
            task_key="req-unified-audit:slice-unified",
            run_version="run-unified", limit=100)
        audit_spans = [
            span for span in detail["spans"]
            if (span.get("source_record_id") or "").startswith(
                ("REVIEW-1+", "SUP-1+", "REVIEW-2+"))
        ]
        self.assertEqual(
            {span["source_record_id"] for span in audit_spans},
            {f"REVIEW-1+WP-A+{unified}",
             f"SUP-1+WP-B+{unified}",
             f"REVIEW-2+__integration__+{unified}"})
        for span in audit_spans:
            self.assertIsNotNone(span["ts_ms"])
            self.assertEqual(span["duration_ms"], 30)
        summary = detail["task"]["usage_summary"]
        self.assertEqual(summary["total_model_calls"], 5)
        self.assertEqual(summary["token_covered_count"], 3)
        self.assertEqual(summary["input_tokens"], 900)
        self.assertEqual(summary["output_tokens"], 450)
        self.assertIsNone(summary["total_tokens"])
        self.assertEqual(summary["known_total_tokens_subtotal"], 1350)
        self.assertEqual(summary["total_tokens_covered_count"], 3)
        self.assertEqual(summary["priced_call_count"], 3)
        self.assertEqual(summary["known_cost_usd"], 1.5)
        self.assertEqual(summary["credit_known_count"], 3)

    def _write_multi_commit_audit_fixture(self):
        parent_sha = self._commit_file("mc-parent.txt", "parent\n", "mc-parent")
        tip_sha = self._commit_file("mc-tip.txt", "tip\n", "mc-tip")
        slice_anchor = self._commit_file("mc-slice.txt", "slice\n", "mc-slice")
        req = self._req_dir("req-multi-audit")
        policy_digest = "c" * 64
        commits, records = [], []
        for wp, sha, did, ts, dur in (
                ("WP-MULTI", parent_sha, "d-mc-parent", 1000, 20),
                ("WP-MULTI", tip_sha, "d-mc-tip", 1100, 10)):
            commit, rec = self._commit_entry(
                req, wp_id=wp, sha=sha, did=did,
                slice_id="slice-multi", ts=ts, run_id="run-multi",
                extra={"duration_ms": dur})
            commits.append(commit)
            records.append(rec)
        _write_json_file(req / "audit-multi.json", {
            "schema": "wp-audit-receipt/1",
            "slice_id": "slice-multi", "wp_id": "WP-MULTI",
            "effective_policy_digest": policy_digest,
            "code_anchor_commit": slice_anchor, "verdict": "PASS",
            "seat": {"role": "REVIEW-1", "pool": "pool-audit",
                     "model": "model-audit"},
        })
        records.append(_telemetry_record(
            "d-audit-multi", role="REVIEW-1", ts=1200, project_id="proj-a",
            slice_id="slice-multi", wp_id="WP-MULTI", duration_ms=30,
            token_usage={
                "usage_source": "runtime_reported",
                "input_tokens": 200, "output_tokens": 100,
                "total_tokens": 300,
            },
            cost_estimate={
                "schema": "cost-estimate/1",
                "usage_source": "runtime_reported",
                "cost_source": "pricing_table", "cost_usd": 0.5,
            }))
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-multi",
            "run_id": "run-multi",
            "effective_policy_digest": policy_digest,
            "code_anchor_commit": slice_anchor,
            "commits": commits,
            "work_packages": {"WP-MULTI": {"audit_seats": [{
                "role": "REVIEW-1", "blind": False,
                "audit_receipt_path": "audit-multi.json",
            }]}},
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        _write_dispatch_telemetry(self.root, records)
        return {"parent": parent_sha, "tip": tip_sha,
                "anchor": slice_anchor, "digest": policy_digest}

    def test_multi_commit_wp_audit_binds_unique_chain_tip_and_usage(self):
        fixture = self._write_multi_commit_audit_fixture()
        detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="timeline",
            task_key="req-multi-audit:slice-multi",
            run_version="run-multi", limit=100)
        spans = detail["spans"]
        audit = next(span for span in spans
                     if (span.get("source_record_id") or "").startswith(
                         "REVIEW-1+WP-MULTI+"))
        self.assertEqual(
            audit["source_record_id"],
            f"REVIEW-1+WP-MULTI+{fixture['anchor']}")
        self.assertEqual(audit["ts_ms"], 1_200_000)
        self.assertEqual(audit["duration_ms"], 30)
        tip_span = next(span for span in spans
                        if span.get("source_record_id") == "d-mc-tip")
        parent_span = next(span for span in spans
                           if span.get("source_record_id") == "d-mc-parent")
        review_edges = [e for e in detail["flows"]
                        if e.get("relation_type") == "reviews"
                        and e.get("to_endpoint_id") == audit["span_id"]]
        self.assertEqual(
            [e["from_endpoint_id"] for e in review_edges],
            [tip_span["span_id"]])
        self.assertNotIn(
            parent_span["span_id"],
            [e["from_endpoint_id"] for e in review_edges])
        summary = detail["task"]["usage_summary"]
        self.assertEqual(summary["total_model_calls"], 3)
        self.assertEqual(summary["token_covered_count"], 1)
        self.assertEqual(summary["input_tokens"], 200)
        self.assertEqual(summary["output_tokens"], 100)
        self.assertIsNone(summary["total_tokens"])
        self.assertEqual(summary["known_total_tokens_subtotal"], 300)
        self.assertEqual(summary["total_tokens_covered_count"], 1)
        self.assertEqual(summary["priced_call_count"], 1)
        self.assertEqual(summary["known_cost_usd"], 0.5)

    def _write_missing_audit_telemetry_fixture(self):
        sha_a = self._commit_file("ma.txt", "ma\n", "ma")
        sha_b = self._commit_file("mb.txt", "mb\n", "mb")
        req = self._req_dir("req-untimed-audit")
        policy_digest = "d" * 64
        commits, records = [], []
        for wp, sha, did, ts in (
                ("WP-A", sha_a, "d-ma-a", 1000),
                ("WP-B", sha_b, "d-mb-b", 1100)):
            commit, rec = self._commit_entry(
                req, wp_id=wp, sha=sha, did=did,
                slice_id="slice-untimed", ts=ts, run_id="run-untimed",
                extra={"duration_ms": 20})
            commits.append(commit)
            records.append(rec)
        seats = {}
        for wp_key, role, verdict, fname, anchor in (
                ("WP-A", "REVIEW-1", "PASS", "audit-ma.json", sha_a),
                ("WP-B", "SUP-1", "SUPPORT", "audit-mb.json", sha_b)):
            _write_json_file(req / fname, {
                "schema": "wp-audit-receipt/1",
                "slice_id": "slice-untimed", "wp_id": wp_key,
                "effective_policy_digest": policy_digest,
                "code_anchor_commit": anchor, "verdict": verdict,
                "seat": {"role": role, "pool": "pool-audit",
                         "model": "model-audit"},
            })
            seats[wp_key] = [{
                "role": role, "blind": False,
                "audit_receipt_path": fname,
            }]
        records.extend([
            _telemetry_record(
                "d-sup-1", role="SUP-1", ts=1300, project_id="proj-a",
                slice_id="slice-untimed", wp_id="WP-B", duration_ms=10),
            _telemetry_record(
                "d-sup-2", role="SUP-1", ts=1400, project_id="proj-a",
                slice_id="slice-untimed", wp_id="WP-B", duration_ms=20),
        ])
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-untimed",
            "run_id": "run-untimed",
            "effective_policy_digest": policy_digest,
            "commits": commits,
            "work_packages": {
                wp_key: {"audit_seats": seats[wp_key]}
                for wp_key in ("WP-A", "WP-B")
            },
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        _write_dispatch_telemetry(self.root, records)

    def test_unmatched_and_multi_matched_audit_spans_have_ts_none(self):
        from synodx.policy.trace.trace_timeline_contract import export_chrome_trace_from_task_graph

        self._write_missing_audit_telemetry_fixture()
        owner = {"role": "owner", "actor_id": "o"}
        detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=owner, mode="timeline",
            task_key="req-untimed-audit:slice-untimed",
            run_version="run-untimed", limit=100)
        audit_spans = [
            span for span in detail["spans"]
            if (span.get("source_record_id") or "").startswith(
                ("REVIEW-1+", "SUP-1+"))
        ]
        self.assertEqual(len(audit_spans), 2)
        for span in audit_spans:
            self.assertIsNone(span["ts_ms"])
            self.assertIsNone(span["duration_ms"])
        direct_owner_export = export_chrome_trace_from_task_graph(
            detail, projection_revision=detail["projection_revision"],
            order="asc", actor_role="owner")
        self.assertEqual(
            direct_owner_export["task_scope"]["counts"]["untimed"], 2)
        owner_export = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=owner, mode="export",
            task_key="req-untimed-audit:slice-untimed",
            run_version="run-untimed",
            projection_revision=detail["projection_revision"])
        self.assertEqual(owner_export["task_scope"]["counts"]["untimed"], 2)
        audit_span_ids = {s["span_id"] for s in audit_spans}
        for event in owner_export["traceEvents"]:
            args = event.get("args") or {}
            self.assertNotIn(args.get("span_id"), audit_span_ids)
        viewer = {"role": "viewer", "actor_id": "v"}
        viewer_tasks = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=viewer, mode="tasks")
        v_item = viewer_tasks["items"][0]
        viewer_detail = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=viewer, mode="timeline",
            task_key=v_item["task_key"], run_version=v_item["run_version"],
            limit=100)
        viewer_untimed = [
            span for span in viewer_detail["spans"]
            if span["ts_ms"] is None
        ]
        self.assertEqual(len(viewer_untimed), 2)
        for span in viewer_untimed:
            self.assertIsNone(span["duration_ms"])
        for span in viewer_detail["spans"]:
            self.assertEqual(set(span), {
                "span_id", "node_id", "track_id", "label", "status",
                "ts_ms", "duration_ms",
            })
        viewer_export = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=viewer, mode="export",
            task_key=v_item["task_key"], run_version=v_item["run_version"],
            projection_revision=viewer_detail["projection_revision"])
        self.assertEqual(viewer_export["task_scope"]["counts"]["untimed"], 2)
        zero_events = [
            event for event in viewer_export["traceEvents"]
            if event.get("ph") in ("X", "i") and event.get("ts") == 0
        ]
        self.assertEqual(len(zero_events), 0)
        for payload in (viewer_detail, viewer_export):
            dumped = json.dumps(payload)
            for forbidden in ("WP-A", "WP-B", "REVIEW-1", "SUP-1",
                              "pool-audit", "model-audit", "slice-untimed",
                              "d-ma-a", "d-mb-b"):
                self.assertNotIn(forbidden, dumped)

    def test_redact_token_usage_never_leaks_total_tokens(self):
        from synodx.policy.trace.trace_timeline_contract import _redact_token_usage

        redacted = _redact_token_usage({
            "usage_source": "runtime_reported",
            "input_tokens": 123, "output_tokens": 45,
            "total_tokens": 168,
            "cost_usd": 9.99,
        })
        self.assertNotIn("total_tokens", redacted)
        self.assertNotIn("cost_usd", redacted)
        self.assertEqual(redacted["input_tokens"], 123)
        self.assertEqual(redacted["output_tokens"], 45)


class TracePhase2PerfAndConsistencyTests(unittest.TestCase):
    """Layer 5 single-scan git_cache, read consistency, and observed bounds."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self._git("init", "-q")
        self._git("config", "user.name", "Trace Test")
        self._git("config", "user.email", "trace@example.com")
        self.base_sha = self._commit_file("base.txt", "base\n", "base")
        self._git("branch", "-M", "main")
        _prepare_project_root(self.root)
        trace_registry._SEMANTIC_CATALOG_CACHE.clear()
        trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE.clear)
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear)

    def _git(self, *args):
        try:
            done = subprocess.run(
                ["git", "-C", str(self.root), *args], check=True,
                capture_output=True, text=True, encoding="utf-8")
        except FileNotFoundError:
            self.skipTest("git executable unavailable")
        return done.stdout.strip()

    def _commit_file(self, rel_path, content, message):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._git("add", rel_path)
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def _req_dir(self, name):
        path = self.root / "coordination" / "requests" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _fresh_budget(self):
        budget = trace_registry._semantic_budget()
        budget["trace_json_cache"] = {}
        return budget

    def _seed_merged_request(self, name="req-cache", *, did="d-cache",
                             slice_id="slice-cache", with_result_md=True):
        self._git("checkout", "-b", f"feat-{name}", self.base_sha)
        sha_a = self._commit_file(f"{name}.txt", "a\n", "A")
        self._git("checkout", "main")
        self._git("merge", "--no-ff", "-q", "-m", f"merge {name}", f"feat-{name}")
        merge_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir(name)
        _write_json_file(req / f"rec-{did}.json", {"dispatch_id": did})
        commit = {"wp_id": "WP-A", "commit": sha_a,
                  "receipt_path": f"rec-{did}.json"}
        record = _telemetry_record(
            did, ts=1000, project_id="proj-a", slice_id=slice_id,
            wp_id="WP-A", duration_ms=50)
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": slice_id,
            "base_commit": self.base_sha, "commits": [commit],
        }
        _write_json_file(req / "dispatch-manifest.json", manifest)
        _write_dispatch_telemetry(self.root, [record])
        if with_result_md:
            (req / "result.md").write_text(
                f"状态: 已完成\nmerged_to_local_main: true\n"
                f"merge_commit_sha: {merge_sha}\n", encoding="utf-8")
        return {"req": req, "sha_a": sha_a, "merge_sha": merge_sha,
                "commit": commit, "record": record, "manifest": manifest}

    def test_single_scan_git_cache_matches_nocache_baseline(self):
        fixture = self._seed_merged_request()
        req, sha_a, manifest = fixture["req"], fixture["sha_a"], fixture["manifest"]
        telemetry, _ = trace_registry._trace_index_telemetry(self.root, "proj-a")
        self.assertEqual(
            trace_registry._trace_history_run(
                req, self.root, manifest, self._fresh_budget(), telemetry,
                project_id="proj-a"),
            "d-cache")
        git_calls = []
        real_git = trace_registry._trace_git_fn()

        def recording_git(root, *args):
            git_calls.append(args)
            return real_git(root, *args)

        with mock.patch.object(trace_registry, "_trace_git_fn", return_value=recording_git):
            cache = trace_registry._trace_build_scan_git_cache(self.root)
        self.assertEqual(len(git_calls), 3)
        self.assertEqual(git_calls[0][:2], ("rev-list", "--parents"))
        self.assertEqual(git_calls[1][:3], ("rev-parse", "--verify", "refs/heads/main^{commit}"))
        self.assertEqual(git_calls[2][:1], ("rev-list",))
        self.assertTrue(cache["main_resolved"])
        self.assertEqual(cache["main_sha"], fixture["merge_sha"])

        variants = (
            ("history_run", lambda gc: trace_registry._trace_history_run(
                req, self.root, manifest, self._fresh_budget(), telemetry,
                project_id="proj-a", git_cache=gc)),
            ("parents", lambda gc: trace_registry._trace_git_parents(
                self.root, [sha_a], trace_registry._HEX40_RE, git_cache=gc)),
            ("result_md", lambda gc: trace_registry._trace_result_md_outcome(
                req, self.root, manifest, self._fresh_budget(), git_cache=gc)),
            ("root_task", lambda gc: trace_registry._trace_build_manifest_root_task(
                req, self.root, manifest, self._fresh_budget(), telemetry,
                "proj-a", "slice-cache", "d-cache", "req-cache:slice-cache",
                {}, set(), git_cache=gc)),
        )
        for name, call in variants:
            with self.subTest(variant=name):
                self.assertEqual(call(None), call(cache))
        actor = {"role": "owner", "actor_id": "o"}
        with mock.patch.object(trace_registry, "_trace_build_scan_git_cache", return_value=None):
            baseline = trace_registry.query_trace_tasks(
                self.root, project_id="proj-a", actor=actor, mode="tasks")
        cached = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a", actor=actor, mode="tasks")
        self.assertEqual(cached, baseline)
        self.assertEqual(len(baseline["items"]), 1)

    def test_double_read_isolates_disk_updates_between_scans(self):
        fixture = self._seed_merged_request(
            "req-consist", did="d-consist", slice_id="slice-consist",
            with_result_md=False)
        req, manifest = fixture["req"], fixture["manifest"]
        manifest["title"] = "旧标题"
        _write_json_file(req / "dispatch-manifest.json", manifest)
        receipt = {"request_id": req.name, "run_id": "d-consist",
                   "project_id": "proj-a", "status": "running",
                   "terminal_at": None}
        (req / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        real_collect = trace_registry._trace_collect_snapshot
        calls = []

        def collecting(*args, **kwargs):
            calls.append(len(calls))
            if len(calls) == 2:
                manifest["title"] = "新标题"
                _write_json_file(req / "dispatch-manifest.json", manifest)
                receipt.update({
                    "status": "completed",
                    "terminal_at": "1970-01-01T00:00:02.000+00:00",
                })
                (req / "result.json").write_text(
                    json.dumps(receipt), encoding="utf-8")
            return real_collect(*args, **kwargs)

        epoch = "epoch-consist"
        with mock.patch.object(
            trace_registry, "_trace_collect_snapshot", side_effect=collecting
        ):
            projected, rev = trace_registry._trace_read_consistent_tasks(
                self.root, "proj-a", epoch, False, "proj-a:" + epoch)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(projected), 1)
        dto = projected[0][0]
        self.assertEqual(dto["title"], "新标题")
        self.assertEqual(dto["status"], "succeeded")
        self.assertEqual(dto["finished_at_ms"], 2000)
        self.assertEqual(rev, trace_registry._trace_list_revision(epoch, [dto]))

    def test_double_read_rejects_continuous_disk_churn(self):
        fixture = self._seed_merged_request(
            "req-churn", did="d-churn", slice_id="slice-churn",
            with_result_md=False)
        req = fixture["req"]
        receipt = {"request_id": req.name, "run_id": "d-churn",
                   "project_id": "proj-a", "status": "completed",
                   "terminal_at": "1970-01-01T00:00:01.000+00:00"}
        (req / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        real_collect = trace_registry._trace_collect_snapshot
        calls = []

        def collecting(*args, **kwargs):
            calls.append(len(calls))
            receipt["terminal_at"] = f"1970-01-01T00:00:0{calls[-1]}.000+00:00"
            (req / "result.json").write_text(
                json.dumps(receipt), encoding="utf-8")
            return real_collect(*args, **kwargs)

        with mock.patch.object(
            trace_registry, "_trace_collect_snapshot", side_effect=collecting
        ):
            with self.assertRaises(trace_registry.TraceTaskError) as caught:
                trace_registry._trace_read_consistent_tasks(
                    self.root, "proj-a", "epoch-churn", False, "proj-a:epoch-churn")
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "trace_source_unavailable"))
        self.assertEqual(len(calls), 3)

    def test_git_parents_empty_root_parents_cache_hit_skips_git_log(self):
        sha = "a" * 40
        cache = {"parents_map": {sha: []}, "parents_ok": True,
                 "parents_truncated": False}
        with mock.patch("synodx.telemetry.gc.runtime_lifecycle_scanner._git") as git_fn:
            result = trace_registry._trace_git_parents(
                self.root, [sha], trace_registry._HEX40_RE, git_cache=cache)
        self.assertIsNone(result)
        git_fn.assert_not_called()

    def test_git_parents_truncated_or_miss_falls_back_to_git_log(self):
        sha, parent = "b" * 40, "c" * 40
        raw_log = f"{sha} {parent}\n"
        for cache in (
            {"parents_map": {}, "parents_ok": False, "parents_truncated": True},
            {"parents_map": {"d" * 40: [parent]}, "parents_ok": True,
             "parents_truncated": True},
        ):
            with self.subTest(cache=cache):
                with mock.patch(
                    "synodx.telemetry.gc.runtime_lifecycle_scanner._git",
                    return_value=raw_log,
                ) as git_fn:
                    result = trace_registry._trace_git_parents(
                        self.root, [sha], trace_registry._HEX40_RE, git_cache=cache)
                self.assertEqual(result, {sha: [parent]})
                git_fn.assert_called_once_with(
                    self.root, "log", "--no-walk=unsorted", "--format=%H %P",
                    sha, "--")

    def test_direct_git_parents_mock_compatible_without_cache(self):
        self._git("checkout", "-b", "feat-compat", self.base_sha)
        sha_a = self._commit_file("compat.txt", "compat\n", "compat")
        req = self._req_dir("req-compat")
        _write_json_file(req / "rec-d-compat.json", {"dispatch_id": "d-compat"})
        commit = {"wp_id": "WP-A", "commit": sha_a,
                  "receipt_path": "rec-d-compat.json"}
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-compat",
            "base_commit": self.base_sha, "commits": [commit],
        }
        _write_dispatch_telemetry(self.root, [
            _telemetry_record("d-compat", ts=1000, project_id="proj-a",
                              slice_id="slice-compat", wp_id="WP-A")])
        telemetry, _ = trace_registry._trace_index_telemetry(
            self.root, "proj-a")
        with mock.patch.object(
            trace_registry, "_trace_git_parents",
            return_value={sha_a.lower(): [self.base_sha.lower()]},
        ) as parents_mock:
            run_id = trace_registry._trace_history_run(
                req, self.root, manifest, self._fresh_budget(), telemetry,
                project_id="proj-a")
        self.assertEqual(run_id, "d-compat")
        parents_mock.assert_called_once_with(
            self.root, [sha_a.lower()], trace_registry._HEX40_RE)
        self.assertEqual(parents_mock.call_args.kwargs, {})

    def test_result_md_main_truncated_falls_back_to_fixed_main_sha(self):
        req = self._req_dir("req-md-trunc")
        bound, child, main_sha = "a" * 40, "b" * 40, "c" * 40
        manifest = {"commits": [{"commit": child}]}
        (req / "result.md").write_text(
            f"merged_to_local_main: true\nmerge_commit_sha: {bound}\n",
            encoding="utf-8")
        cache = {
            "parents_map": {bound: [child], child: ["d" * 40]},
            "parents_ok": True, "parents_truncated": False,
            "main_sha": main_sha, "main_resolved": True,
            "main_ancestors": set(), "main_truncated": True,
        }
        git_fn = mock.Mock(return_value="")
        with mock.patch.object(
            trace_registry, "_trace_git_fn", return_value=git_fn
        ):
            outcome = trace_registry._trace_result_md_outcome(
                req, self.root, manifest, self._fresh_budget(), git_cache=cache)
        self.assertEqual(outcome, ("succeeded", None, "result_md_declared"))
        git_fn.assert_called_once_with(
            self.root, "merge-base", "--is-ancestor", bound, main_sha)

    def test_result_md_fail_closed_on_unresolved_main_or_git_none(self):
        req = self._req_dir("req-md-fail")
        bound, child, main_sha = "e" * 40, "f" * 40, "1" * 40
        manifest = {"commits": [{"commit": child}]}
        (req / "result.md").write_text(
            f"merged_to_local_main: true\nmerge_commit_sha: {bound}\n",
            encoding="utf-8")
        base_cache = {
            "parents_map": {bound: [child], child: ["2" * 40]},
            "parents_ok": True, "parents_truncated": False,
            "main_ancestors": set(), "main_truncated": True,
        }
        unresolved = dict(base_cache, main_resolved=False, main_sha=None)
        git_none = dict(base_cache, main_resolved=True, main_sha=main_sha)
        for cache, git_return in ((unresolved, ""), (git_none, None)):
            with self.subTest(main_resolved=cache["main_resolved"]):
                git_fn = mock.Mock(return_value=git_return)
                with mock.patch.object(
                    trace_registry, "_trace_git_fn", return_value=git_fn
                ):
                    outcome = trace_registry._trace_result_md_outcome(
                        req, self.root, manifest, self._fresh_budget(),
                        git_cache=cache)
                self.assertEqual(outcome, ("unknown", None, None))
                if not cache["main_resolved"]:
                    git_fn.assert_not_called()

    def test_result_md_parallel_commits_only_one_merged_fail_closed(self):
        self._git("checkout", "-b", "feat-pa", self.base_sha)
        sha_a = self._commit_file("pa.txt", "pa\n", "A")
        self._git("checkout", "-b", "feat-pb", self.base_sha)
        sha_b = self._commit_file("pb.txt", "pb\n", "B")
        self._git("checkout", "main")
        self._git("merge", "--ff-only", "-q", "feat-pa")
        main_sha = self._git("rev-parse", "HEAD")
        req = self._req_dir("req-md-par")
        _write_json_file(req / "rec-d-par-a.json", {"dispatch_id": "d-par-a"})
        _write_json_file(req / "rec-d-par-b.json", {"dispatch_id": "d-par-b"})
        commit_a = {"wp_id": "WP-A", "commit": sha_a,
                    "receipt_path": "rec-d-par-a.json"}
        commit_b = {"wp_id": "WP-B", "commit": sha_b,
                    "receipt_path": "rec-d-par-b.json"}
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a", "slice_id": "slice-md-par",
            "run_id": "run-md-par", "base_commit": self.base_sha,
            "commits": [commit_a, commit_b],
        }
        (req / "result.md").write_text(
            f"状态: 已完成\nmerged_to_local_main: true\n"
            f"merge_commit_sha: {main_sha}\n", encoding="utf-8")
        cache = trace_registry._trace_build_scan_git_cache(self.root)
        for gc in (None, cache):
            with self.subTest(git_cache=gc is not None):
                self.assertEqual(
                    trace_registry._trace_result_md_outcome(
                        req, self.root, manifest, self._fresh_budget(),
                        git_cache=gc),
                    ("unknown", None, None))

    def test_list_dto_owner_observed_bounds_and_viewer_seven_keys(self):
        observed_keys = ("observed_started_at_ms", "observed_finished_at_ms",
                         "observed_duration_ms", "time_source")
        task = {
            "task_key": "req:slice", "run_version": "run-1", "title": "任务",
            "status": "unknown", "started_at_ms": None, "finished_at_ms": None,
            "terminal_source": None,
            "observed_started_at_ms": 1000, "observed_finished_at_ms": 1050,
            "observed_duration_ms": 50, "time_source": "usage_receipt",
        }
        owner = trace_registry._trace_project_public_dto(
            task, "proj-a", False, "salt")
        for key in observed_keys:
            self.assertEqual(owner[key], task[key])
        viewer = trace_registry._trace_project_public_dto(
            task, "proj-a", True, "salt")
        self.assertEqual(set(viewer), {
            "task_key", "run_version", "title", "status",
            "started_at_ms", "finished_at_ms", "terminal_source"})
        for key in observed_keys:
            self.assertNotIn(key, viewer)
        self._seed_merged_request("req-dto", did="d-dto", slice_id="slice-dto")
        owner_tasks = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="tasks")
        item = owner_tasks["items"][0]
        for key in observed_keys:
            self.assertIn(key, item)
        viewer_tasks = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "viewer", "actor_id": "v"}, mode="tasks")
        self.assertEqual(set(viewer_tasks["items"][0]), set(viewer))

    def test_nonterminal_tasks_sort_by_observed_finished_at_ms(self):
        entries = [
            ({"task_key": "k-late", "run_version": "r1", "status": "unknown",
              "finished_at_ms": None, "observed_finished_at_ms": 2000}, {}),
            ({"task_key": "k-early", "run_version": "r2", "status": "running",
              "finished_at_ms": None, "observed_finished_at_ms": 1000}, {}),
            ({"task_key": "k-mid", "run_version": "r3", "status": "unknown",
              "finished_at_ms": None, "observed_finished_at_ms": 1500}, {}),
        ]
        asc = trace_registry._trace_filter_and_sort_dtos(
            list(entries), {"order": "asc"})
        desc = trace_registry._trace_filter_and_sort_dtos(
            list(entries), {"order": "desc"})
        self.assertEqual([d["task_key"] for d, _ in asc],
                         ["k-early", "k-mid", "k-late"])
        self.assertEqual([d["task_key"] for d, _ in desc],
                         ["k-late", "k-mid", "k-early"])
        terminal = {"task_key": "k-done", "run_version": "r4",
                    "status": "succeeded", "finished_at_ms": 500,
                    "observed_finished_at_ms": 500}
        self.assertLess(
            trace_registry._trace_task_list_sort_key(terminal, False),
            trace_registry._trace_task_list_sort_key(entries[1][0], False))

    def test_build_verified_slice_map_skips_cross_project_oversized_manifest(self):
        oversize_req = self._req_dir("req-a-oversize")
        _write_json_file(oversize_req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "other-proj",
            "slice_id": "slice-other",
            "run_id": "run-other",
            "padding": "x" * (270 * 1024),
        })
        valid_req = self._req_dir("req-p-valid")
        _write_json_file(valid_req / "rec-p1.json", {"dispatch_id": "d-p1"})
        _write_json_file(valid_req / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "p",
            "slice_id": "slice-p",
            "run_id": "run-p",
            "commits": [{
                "wp_id": "WP-1",
                "commit": self.base_sha,
                "receipt_path": "rec-p1.json",
            }],
        })
        _write_dispatch_telemetry(self.root, [
            _telemetry_record("d-p1", ts=1000, project_id="p",
                              slice_id="slice-p", wp_id="WP-1"),
        ])
        slice_map = trace_registry.build_verified_dispatch_slice_map(self.root, "p")
        self.assertEqual(slice_map, {"d-p1": "slice-p"})
        with self.assertRaises(trace_registry.TraceTaskError) as caught:
            trace_registry.query_trace_tasks(
                self.root, project_id="p",
                actor={"role": "owner", "actor_id": "o"}, mode="tasks")
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "trace_source_unavailable"))

    def test_explicit_run_id_result_survives_62_and_63_commit_receipts(self):
        req = self._req_dir("req-b02-boundary")
        terminal_sec = 1_700_000_123
        _write_json_file(req / "result.json", {
            "request_id": req.name,
            "project_id": "proj-a",
            "run_id": "run-b02",
            "status": "completed",
            "terminal_at": terminal_sec,
        })
        _write_dispatch_telemetry(self.root, [
            _telemetry_record("d-b02-0", ts=1000, project_id="proj-a",
                              slice_id="slice-b02", wp_id="WP-0"),
        ])
        actor = {"role": "owner", "actor_id": "o"}
        for receipt_count in (62, 63):
            with self.subTest(receipt_count=receipt_count):
                commits = []
                for idx in range(receipt_count):
                    rel = f"receipt-{idx:02d}.json"
                    _write_json_file(req / rel, {"dispatch_id": f"d-b02-{idx}"})
                    commits.append({
                        "wp_id": f"WP-{idx}",
                        "commit": f"{idx + 1:040x}",
                        "receipt_path": rel,
                    })
                _write_json_file(req / "dispatch-manifest.json", {
                    "schema": "dispatch-governance-manifest/1",
                    "project_id": "proj-a",
                    "slice_id": "slice-b02",
                    "run_id": "run-b02",
                    "commits": commits,
                })
                slice_map = trace_registry.build_verified_dispatch_slice_map(
                    self.root, "proj-a")
                self.assertEqual(len(slice_map), receipt_count)
                self.assertEqual(
                    slice_map,
                    {f"d-b02-{idx}": "slice-b02" for idx in range(receipt_count)},
                )
                result = trace_registry.query_trace_tasks(
                    self.root, project_id="proj-a", actor=actor, mode="tasks")
                self.assertEqual(len(result["items"]), 1)
                item = result["items"][0]
                self.assertEqual(item["status"], "succeeded")
                self.assertEqual(item["finished_at_ms"], terminal_sec * 1000)
                self.assertEqual(item["terminal_source"], "task_receipt")

    def test_63rd_receipt_cross_slice_conflict_abstains_and_keeps_observed_none(self):
        req_a = self._req_dir("req-b01-a")
        commits_a = []
        for idx in range(63):
            did = "d-shared-63" if idx == 62 else f"d-a-{idx}"
            rel = f"receipt-a-{idx:02d}.json"
            _write_json_file(req_a / rel, {"dispatch_id": did})
            commits_a.append({
                "wp_id": f"WP-A-{idx}",
                "commit": f"{idx + 1:040x}",
                "receipt_path": rel,
            })
        _write_json_file(req_a / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a",
            "slice_id": "slice-a",
            "run_id": "run-a",
            "commits": commits_a,
        })
        req_b = self._req_dir("req-b01-b")
        _write_json_file(req_b / "receipt-b-00.json", {"dispatch_id": "d-shared-63"})
        _write_json_file(req_b / "dispatch-manifest.json", {
            "schema": "dispatch-governance-manifest/1",
            "project_id": "proj-a",
            "slice_id": "slice-b",
            "run_id": "run-b",
            "commits": [{
                "wp_id": "WP-B-0",
                "commit": f"{100:040x}",
                "receipt_path": "receipt-b-00.json",
            }],
        })
        _write_dispatch_telemetry(self.root, [
            _telemetry_record("d-shared-63", ts=5000, project_id="proj-a",
                              slice_id=None, wp_id="WP-B-0"),
        ])
        slice_map = trace_registry.build_verified_dispatch_slice_map(
            self.root, "proj-a")
        self.assertNotIn("d-shared-63", slice_map)
        self.assertEqual(
            slice_map,
            {f"d-a-{idx}": "slice-a" for idx in range(62)},
        )
        result = trace_registry.query_trace_tasks(
            self.root, project_id="proj-a",
            actor={"role": "owner", "actor_id": "o"}, mode="tasks")
        by_task = {item["task_key"]: item for item in result["items"]}
        self.assertIn("req-b01-b:slice-b", by_task)
        self.assertIsNone(by_task["req-b01-b:slice-b"]["observed_finished_at_ms"])


if __name__ == "__main__":
    unittest.main()
