"""Unit tests for Layer 2 trace_unified_dto (synodx-trace-unified/2)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from synodx import trace_lane_registry as trace_registry
from synodx.paths import resolve_project_runtime_dir
from synodx.trace_timeline_contract import (
    TRACE_SOURCE_KINDS,
    TRACE_TASK_TIMELINE_SCHEMA,
    TRACE_TIMELINE_SCHEMA,
)
from synodx.trace_unified_dto import (
    _CANONICAL_STAGE_IDS,
    SCHEDULING_EVIDENCE_MAX_BYTES,
    SCHEDULING_EVIDENCE_SCHEMA,
    TRACE_TASKS_UNIFIED_SCHEMA,
    TRACE_UNIFIED_SCHEMA,
    _clean_semantic_text,
    _opaque_id,
    project_scheduling_evidence,
    project_unified_trace_tasks,
    project_unified_trace_timeline,
    resolve_semantic_title,
)


def _iter_strings(obj: object) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.append(str(k))
            found.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


class TestSemanticCleaningAndTitles(unittest.TestCase):
    def test_clean_semantic_text_strips_paths_and_secrets(self) -> None:
        raw = (
            r"Run C:\Users\alice\secret\app.py and /home/bob/key.pem "
            "with sk-abcdefghijklmnop Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb "
            "https://example.com?token=s3cr3t&api_key=k999&ok=1   done"
        )
        cleaned = _clean_semantic_text(raw)
        self.assertNotIn("C:\\Users", cleaned)
        self.assertNotIn("/home/bob", cleaned)
        self.assertNotIn("sk-abcdefgh", cleaned)
        self.assertNotIn("Bearer", cleaned)
        self.assertNotIn("token=s3cr3t", cleaned)
        self.assertNotIn("api_key=k999", cleaned)
        self.assertIn("Run", cleaned)
        self.assertIn("done", cleaned)

    def test_rejects_internal_ids_and_all_source_kinds_case_insensitive(self) -> None:
        for kind in TRACE_SOURCE_KINDS:
            for variant in (kind, kind.upper()):
                title = resolve_semantic_title({"label": variant, "source_kind": kind})
                self.assertNotEqual(title.lower(), kind.lower())
                self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in title))

        for bad in (
            "unknown",
            "UNKNOWN",
            "exec-35060-123",
            "EXEC_99",
            "audit-8fbb69cb",
            "span-v:abcdef012345",
            "plan-v:0123456789ab",
            "plan-rec-v:0123456789ab",
            "flow:0123456789ab",
            "marker:0123456789ab",
            "wp-b1",
            "dispatch_01",
        ):
            title = resolve_semantic_title({"label": bad, "role": "reviewer"})
            self.assertEqual(title, "代码评审 · 任务核查", f"failed to reject {bad}")

    def test_rejects_label_equal_span_id_and_priority_order(self) -> None:
        title = resolve_semantic_title({
            "span_id": "custom-internal-id",
            "label": "CUSTOM-INTERNAL-ID",
            "role": "supervisor",
        })
        self.assertEqual(title, "独立监督 · 过程核验")

        picked = resolve_semantic_title({
            "display_title": "显式业务标题",
            "wp_title": "工作包标题",
            "task_title": "任务标题",
            "slice_title": "切片标题",
            "task_summary": "首句摘要。第二句内容",
            "label": "普通标签",
        })
        self.assertEqual(picked, "显式业务标题")

        summary_title = resolve_semantic_title({
            "task_summary": "完成统一契约投影。后续步骤略",
        })
        self.assertEqual(summary_title, "完成统一契约投影")


class TestSchedulingEvidenceProjection(unittest.TestCase):
    def test_missing_or_empty_returns_none(self) -> None:
        self.assertIsNone(project_scheduling_evidence(None))
        self.assertIsNone(project_scheduling_evidence({}))
        self.assertIsNone(project_scheduling_evidence(None, span={"scheduling_evidence": {"schema": "other/0"}}))

    def test_truncates_to_2048_bytes(self) -> None:
        huge = {
            "decision_id": "dec-20261225-001",
            "role_slot": "REVIEW-1",
            "selected": {"pool_id": "pool-b", "tier": "tier_s1", "origin_family": "family-b"},
            "policy_basis": {"note": "x" * 1800},
            "family_isolation_basis": {"disjoint_proven": True},
            "reason_code": "free_first_weighted:pool-b:model-x",
            "rejected_summary": [{"reason_code": f"reason_{i}", "count": i} for i in range(120)],
            "full_diagnostics_ref": {"runtime_rel_path": ".runtime/dispatch-dumps/dec.json", "sha256": "a" * 64},
        }
        ev = project_scheduling_evidence(huge, viewer=False)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev["schema"], SCHEDULING_EVIDENCE_SCHEMA)
        self.assertTrue(ev["truncated"])
        self.assertEqual(ev["reason_code"], "free_first_weighted")
        encoded = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), SCHEDULING_EVIDENCE_MAX_BYTES)

    def test_viewer_positive_allowlist(self) -> None:
        decision = {
            "decision_id": "dec-secret",
            "role_slot": "REVIEW-1",
            "selected": {"pool_id": "pool-secret", "tier": "tier_s1", "origin_family": "fam-secret"},
            "model_id": "secret-model-x",
            "policy_basis": {"effective_policy_digest": "sha256:123"},
            "family_isolation_basis": {"disjoint_proven": True},
            "reason_code": "free_first_weighted:pool-secret:secret-model-x",
            "rejected_summary": [{"reason_code": "pool_gate_disabled", "count": 2}],
            "full_diagnostics_ref": {"runtime_rel_path": ".runtime/dispatch-dumps/dec.json"},
        }
        ev = project_scheduling_evidence(decision, viewer=True)
        self.assertEqual(
            ev,
            {
                "schema": SCHEDULING_EVIDENCE_SCHEMA,
                "tier": "tier_s1",
                "reason_code": "free_first_weighted",
                "disjoint_proven": True,
            },
        )


class TestUnifiedTasksAndTimeline(unittest.TestCase):
    def test_tasks_filter_search_and_empty_state(self) -> None:
        payload = {
            "tasks": [
                {
                    "task_id": "task-alpha",
                    "project_id": "proj-a",
                    "display_title": "统一时间线 DTO",
                    "status": "succeeded",
                    "slice_id": "slice-01",
                },
                {
                    "task_id": "task-beta",
                    "project_id": "proj-b",
                    "display_title": "权限策略修复",
                    "status": "failed",
                    "slice_id": "slice-02",
                },
            ]
        }
        res = project_unified_trace_tasks(
            payload,
            project_id="proj-a",
            status_filter=["SUCCEEDED", "running"],
            query="dto",
        )
        self.assertEqual(res["schema"], TRACE_TASKS_UNIFIED_SCHEMA)
        self.assertEqual(res["total"], 1)
        self.assertIsNone(res["empty_state"])
        self.assertEqual(res["tasks"][0]["task_id"], "task-alpha")
        self.assertEqual(res["tasks"][0]["status_badge"]["label"], "已完成")

        empty = project_unified_trace_tasks(payload, query="no-such-task")
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["tasks"], [])
        self.assertIsNotNone(empty["empty_state"])
        self.assertEqual(empty["empty_state"]["code"], "no_trace_records")

    def test_timeline_compat_flows_and_ambiguous_scheduling(self) -> None:
        v1_timeline = {
            "schema": TRACE_TIMELINE_SCHEMA,
            "project_id": "proj-a",
            "tracks": [{"track_id": "lane-1", "label": "代码评审"}],
            "spans": [
                {
                    "span_id": "sp-1",
                    "track_id": "lane-1",
                    "source_kind": "cli_dispatch",
                    "dispatch_id": "disp-1",
                    "label": "exec-123",
                    "status": "ok",
                    "ts_ms": 1000,
                    "duration_ms": 500,
                },
                {
                    "span_id": "sp-2",
                    "track_id": "lane-1",
                    "source_kind": "cli_dispatch",
                    "dispatch_id": "disp-ambig",
                    "display_title": "存在歧义的尝试",
                    "status": "ok",
                    "ts_ms": 2000,
                    "duration_ms": 300,
                },
            ],
            "flows": [
                {
                    "flow_id": "fl-1",
                    "from_endpoint_id": "sp-1",
                    "to_endpoint_id": "sp-2",
                    "relation_type": "triggers",
                    "state": "satisfied",
                },
                {
                    "flow_id": "fl-unresolved",
                    "from_endpoint_id": "sp-1",
                    "to_endpoint_id": "sp-missing",
                    "relation_type": "reviews",
                    "state": "pending",
                },
                {
                    "flow_id": "fl-drop",
                    "from_endpoint_id": "",
                    "to_endpoint_id": None,
                    "relation_type": "blocks",
                },
            ],
        }
        explicit_map = {
            ("cli_dispatch", "disp-1", 1): {
                "selected": {"pool_id": "pool-a", "tier": "tier_s1", "origin_family": "fam-a"},
                "reason_code": "free_first_weighted",
                "family_isolation_basis": {"disjoint_proven": True},
            },
            ("cli_dispatch", "disp-ambig", 1): {"selected": {"tier": "tier_s1"}},
            ("cli_dispatch", "disp-ambig", 2): {"selected": {"tier": "tier_s2"}},
        }
        out = project_unified_trace_timeline(v1_timeline, explicit_scheduling_map=explicit_map)
        self.assertEqual(out["schema"], TRACE_UNIFIED_SCHEMA)
        self.assertEqual(len(out["spans"]), 2)
        self.assertIsNotNone(out["spans"][0]["scheduling_evidence"])
        self.assertIsNone(out["spans"][1]["scheduling_evidence"])
        self.assertEqual(len(out["flows"]), 2)
        self.assertEqual(out["flows"][0]["relation_label"], "触发下游")
        self.assertFalse(out["flows"][0]["unresolved_endpoint"])
        self.assertEqual(out["flows"][1]["relation_label"], "评审核查")
        self.assertTrue(out["flows"][1]["unresolved_endpoint"])
        self.assertEqual(out["time_bounds"]["duration_ms"], 1300.0)

        v1_task_timeline = {
            "schema": TRACE_TASK_TIMELINE_SCHEMA,
            "project_id": "proj-a",
            "task": {"task_key": "tkey-1", "run_version": "rv-1", "title": "任务图"},
            "spans": [],
            "flows": [],
        }
        task_out = project_unified_trace_timeline(v1_task_timeline)
        self.assertEqual(task_out["schema"], TRACE_UNIFIED_SCHEMA)
        self.assertIsNotNone(task_out["empty_state"])
        self.assertIsNone(task_out["time_bounds"]["start_ms"])

    def test_dispatch_id_from_source_record_id_and_span_suffix_attempt(self) -> None:
        payload = {
            "project_id": "proj-a",
            "spans": [
                {
                    "span_id": "dispatch:disp-src:2",
                    "source_kind": "cli_dispatch",
                    "source_record_id": "disp-src",
                    "status": "ok",
                },
                {
                    "span_id": "watched:disp-src:1",
                    "source_kind": "watched_exec",
                    "source_record_id": "disp-src",
                    "status": "ok",
                },
            ],
        }
        explicit_map = {
            ("cli_dispatch", "disp-src", 2): {"reason_code": "retry_selected"},
            ("watched_exec", "disp-src", 1): {"reason_code": "manual_selected"},
        }
        out = project_unified_trace_timeline(payload, explicit_scheduling_map=explicit_map)
        by_id = {s["span_id"]: s for s in out["spans"]}
        self.assertEqual(by_id["dispatch:disp-src:2"]["raw_ids"]["dispatch_id"], "disp-src")
        self.assertEqual(by_id["watched:disp-src:1"]["raw_ids"]["dispatch_id"], "disp-src")
        self.assertEqual(by_id["dispatch:disp-src:2"]["scheduling_evidence"]["reason_code"], "retry_selected")
        self.assertEqual(by_id["watched:disp-src:1"]["scheduling_evidence"]["reason_code"], "manual_selected")

        viewer = project_unified_trace_timeline(
            payload, project_id="proj-a", explicit_scheduling_map=explicit_map, viewer=True)
        for span in viewer["spans"]:
            self.assertTrue(span["raw_ids"]["dispatch_id"].startswith("raw-v:"))
            self.assertNotIn("disp-src", json.dumps(viewer, ensure_ascii=False))

    def test_ambiguous_none_key_blocks_synthetic_attempt_collision(self) -> None:
        payload = {
            "project_id": "proj-a",
            "spans": [
                {"span_id": "dispatch:disp-collide:1", "source_kind": "cli_dispatch",
                 "source_record_id": "disp-collide", "status": "ok"},
                {"span_id": "dispatch:disp-collide:2", "source_kind": "cli_dispatch",
                 "source_record_id": "disp-collide", "status": "ok"},
            ],
        }
        explicit_map = {
            ("cli_dispatch", "disp-collide", None): {"ambiguous": True},
            ("cli_dispatch", "disp-collide", 1): {"reason_code": "real_attempt_selected"},
        }
        out = project_unified_trace_timeline(payload, explicit_scheduling_map=explicit_map)
        for span in out["spans"]:
            self.assertIsNone(span["scheduling_evidence"], span)

    def test_viewer_cross_project_isolation_and_recursive_anti_leak(self) -> None:
        raw_span_id = "sp-raw-secret-01"
        raw_missing_ep = "sp-missing-secret-02"
        raw_dispatch_id = "exec-secret-dispatch-999"
        raw_model = "ultra-secret-model-v9"
        raw_rel_path = ".runtime/dispatch-dumps/dec-secret-999.json"
        raw_abs_path = r"C:\Users\secret\repo\file.py"
        payload = {
            "schema": TRACE_TIMELINE_SCHEMA,
            "task": {
                "task_id": "task-raw-01",
                "task_key": "key-raw-01",
                "run_version": "rv-raw-01",
                "display_title": f"审查 {raw_abs_path}",
                "status": "succeeded",
            },
            "spans": [
                {
                    "span_id": raw_span_id,
                    "source_kind": "cli_dispatch",
                    "dispatch_id": raw_dispatch_id,
                    "source_record_id": "audit-raw-999",
                    "display_title": f"核验 {raw_abs_path}",
                    "status": "ok",
                    "ts_ms": 1000,
                    "duration_ms": 100,
                    "scheduling_evidence": {
                        "schema": SCHEDULING_EVIDENCE_SCHEMA,
                        "selected": {"pool_id": "pool-secret", "tier": "tier_s1", "origin_family": "fam-secret"},
                        "model_id": raw_model,
                        "reason_code": f"weighted:{raw_model}",
                        "family_isolation_basis": {"disjoint_proven": True},
                        "full_diagnostics_ref": {"runtime_rel_path": raw_rel_path},
                    },
                }
            ],
            "flows": [
                {
                    "flow_id": "fl-secret-1",
                    "from_endpoint_id": raw_span_id,
                    "to_endpoint_id": raw_missing_ep,
                    "relation_type": "triggers",
                }
            ],
        }
        view_a = project_unified_trace_timeline(payload, project_id="proj-a", viewer=True)
        view_b = project_unified_trace_timeline(payload, project_id="proj-b", viewer=True)

        span_ep_a = view_a["spans"][0]["span_id"]
        span_ep_b = view_b["spans"][0]["span_id"]
        self.assertTrue(span_ep_a.startswith("ep-v:"))
        self.assertNotEqual(span_ep_a, span_ep_b)

        flow_a = view_a["flows"][0]
        self.assertEqual(flow_a["from_span_id"], span_ep_a)
        self.assertEqual(flow_a["to_span_id"], _opaque_id("proj-a", "endpoint", raw_missing_ep))
        self.assertTrue(flow_a["unresolved_endpoint"])

        all_text = "\n".join(_iter_strings(view_a))
        for secret in (
            raw_span_id,
            raw_missing_ep,
            raw_dispatch_id,
            raw_model,
            raw_rel_path,
            raw_abs_path,
            "pool-secret",
            "fam-secret",
            "audit-raw-999",
            "task-raw-01",
            "key-raw-01",
            "rv-raw-01",
        ):
            self.assertNotIn(secret, all_text, f"leaked secret: {secret}")

    def test_m02_viewer_preserves_l5_opaque_keys_and_fills_project_id(self) -> None:
        l5_task_key = "task-0123456789ab"
        l5_run_ver = "run-abcdef012345"
        payload = {
            "project_id": "proj-a",
            "items": [
                {
                    "task_key": l5_task_key,
                    "run_version": l5_run_ver,
                    "title": "任务",
                    "status": "succeeded",
                },
                {
                    "task_key": "exec-raw-unredacted",
                    "run_version": "rv-raw-unredacted",
                    "title": "原始任务",
                    "status": "running",
                },
            ],
        }
        out = project_unified_trace_tasks(payload, viewer=True)
        self.assertEqual(len(out["tasks"]), 2)
        first, second = out["tasks"]
        self.assertEqual(first["project_id"], "proj-a")
        self.assertEqual(first["task_key"], l5_task_key)
        self.assertEqual(first["run_version"], l5_run_ver)
        self.assertEqual(second["project_id"], "proj-a")
        self.assertNotEqual(second["task_key"], "exec-raw-unredacted")
        self.assertNotEqual(second["run_version"], "rv-raw-unredacted")
        self.assertNotIn("exec-raw-unredacted", json.dumps(out))
        self.assertNotIn("rv-raw-unredacted", json.dumps(out))

    def test_m03_lone_missing_attempt_matches_synthetic_suffix_not_wrong_attempt(self) -> None:
        payload = {
            "project_id": "proj-a",
            "spans": [
                {"span_id": "dispatch:disp-hist:3", "source_kind": "cli_dispatch",
                 "source_record_id": "disp-hist", "status": "ok"},
                {"span_id": "dispatch:disp-int:2", "source_kind": "cli_dispatch",
                 "source_record_id": "disp-int", "status": "ok"},
            ],
        }
        explicit_map = {
            ("cli_dispatch", "disp-hist", None): {"reason_code": "historical_selected"},
            ("cli_dispatch", "disp-int", 1): {"reason_code": "attempt_one_only"},
        }
        out = project_unified_trace_timeline(payload, explicit_scheduling_map=explicit_map)
        by_id = {s["span_id"]: s for s in out["spans"]}
        self.assertEqual(
            by_id["dispatch:disp-hist:3"]["scheduling_evidence"]["reason_code"],
            "historical_selected",
        )
        # Span attempt 2 must not inherit attempt 1's decision.
        self.assertIsNone(by_id["dispatch:disp-int:2"]["scheduling_evidence"])

    def test_m07_l5_title_search_and_pagination_preserved(self) -> None:
        payload = {
            "project_id": "proj-a",
            "items": [
                {"task_key": "slice:s1", "title": "核对多项目统计口径", "status": "succeeded"},
            ],
            "pagination": {
                "limit": 20, "offset": 0, "total": 21,
                "next_cursor": "cur-page-2", "has_more": True,
            },
        }
        out = project_unified_trace_tasks(payload, query="多项目统计")
        self.assertEqual(len(out["tasks"]), 1)
        self.assertEqual(out["tasks"][0]["semantic_title"], "核对多项目统计口径")
        self.assertEqual(out["total"], 21)
        self.assertEqual(out["pagination"]["total"], 21)
        self.assertEqual(out["pagination"]["next_cursor"], "cur-page-2")
        self.assertTrue(out["pagination"]["has_more"])


def _write_json_file(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_ts_alignment_fixture(root: Path) -> None:
    """Create a real temp repo with a ts=0 dispatch and two untimed audit spans."""
    (root / ".git").mkdir(parents=True, exist_ok=True)
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    req = root / "coordination" / "requests" / "req-ts-align"
    req.mkdir(parents=True, exist_ok=True)
    policy_digest = "d" * 64
    sha_a, sha_b = "a" * 40, "b" * 40
    _write_json_file(req / "rec-d-zero.json", {"dispatch_id": "d-zero"})
    _write_json_file(req / "rec-d-norm.json", {"dispatch_id": "d-norm"})
    commits = [
        {"wp_id": "WP-A", "commit": sha_a, "receipt_path": "rec-d-zero.json"},
        {"wp_id": "WP-B", "commit": sha_b, "receipt_path": "rec-d-norm.json"},
    ]
    seats = {}
    for wp_key, role, verdict, fname, anchor in (
        ("WP-A", "REVIEW-1", "PASS", "audit-a.json", sha_a),
        ("WP-B", "SUP-1", "SUPPORT", "audit-b.json", sha_b),
    ):
        _write_json_file(req / fname, {
            "schema": "wp-audit-receipt/1", "slice_id": "slice-ts-align",
            "wp_id": wp_key, "effective_policy_digest": policy_digest,
            "code_anchor_commit": anchor, "verdict": verdict,
            "seat": {"role": role, "pool": "pool-audit", "model": "model-audit"},
        })
        seats[wp_key] = [{"role": role, "blind": False, "audit_receipt_path": fname}]
    _write_json_file(req / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "project_id": "proj-a",
        "slice_id": "slice-ts-align", "run_id": "run-ts-align",
        "effective_policy_digest": policy_digest, "commits": commits,
        "work_packages": {k: {"audit_seats": v} for k, v in seats.items()},
    })
    records = [
        {"ts": 0, "pool": "pool-a", "model": "model-a", "role": "EXEC-E2",
         "ok": True, "duration_ms": 0, "dispatch_id": "d-zero", "attempt_index": 1,
         "project_id": "proj-a", "slice_id": "slice-ts-align", "wp_id": "WP-A",
         "run_id": "run-ts-align"},
        {"ts": 1000, "pool": "pool-a", "model": "model-a", "role": "EXEC-E2",
         "ok": True, "duration_ms": 20, "dispatch_id": "d-norm", "attempt_index": 1,
         "project_id": "proj-a", "slice_id": "slice-ts-align", "wp_id": "WP-B",
         "run_id": "run-ts-align"},
    ]
    (runtime / "dispatch-telemetry.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _task_cross_page_payload() -> dict:
    """Task-level payload exercising all dag endpoint guards."""
    spans = [
        {"span_id": "sp-on-valid", "status": "ok", "ts_ms": 100, "duration_ms": 50},
        {"span_id": "sp-on-zero", "status": "ok", "ts_ms": 0, "duration_ms": 0},
        {"span_id": "sp-on-untimed", "status": "ok", "ts_ms": None, "duration_ms": None},
        {"span_id": "sp-multi-a", "status": "ok", "ts_ms": 400, "duration_ms": 10},
        {"span_id": "sp-in-both", "status": "ok", "ts_ms": 200, "duration_ms": 10},
        {"span_id": "sp-other-in-both", "status": "ok", "ts_ms": 300, "duration_ms": 10},
    ]
    nodes = [
        {"node_id": "n-off", "span_ids": ["sp-off-page"], "group_id": "WP-1", "group_label": "实现"},
        {"node_id": "n-on-valid", "span_ids": ["sp-on-valid"], "group_id": "WP-1", "group_label": "实现"},
        {"node_id": "n-on-zero", "span_ids": ["sp-on-zero"], "group_id": "WP-1", "group_label": "实现"},
        {"node_id": "n-on-untimed", "span_ids": ["sp-on-untimed"], "group_id": "WP-2", "group_label": "评审"},
        {"node_id": "n-multi", "span_ids": ["sp-multi-a", "sp-multi-b"], "group_id": "WP-2", "group_label": "评审"},
        {"node_id": "n-both-1", "span_ids": ["sp-in-both"], "group_id": "WP-1", "group_label": "实现"},
        {"node_id": "n-both-2", "span_ids": ["sp-other-in-both"], "group_id": "WP-1", "group_label": "实现"},
        {"node_id": "n-far-1", "span_ids": ["sp-far-1"], "group_id": "WP-3", "group_label": "其他"},
        {"node_id": "n-far-2", "span_ids": ["sp-far-2"], "group_id": "WP-3", "group_label": "其他"},
    ]
    edges = [
        {"flow_id": "e-off", "from_endpoint_id": "n-off", "to_endpoint_id": "n-on-valid",
         "relation_type": "triggers", "state": "satisfied"},
        {"flow_id": "e-zero", "from_endpoint_id": "n-on-zero", "to_endpoint_id": "n-off",
         "relation_type": "triggers", "state": "satisfied"},
        {"flow_id": "e-untimed", "from_endpoint_id": "n-on-untimed", "to_endpoint_id": "n-on-valid",
         "relation_type": "reviews", "state": "satisfied"},
        {"flow_id": "e-multi", "from_endpoint_id": "n-multi", "to_endpoint_id": "n-on-valid",
         "relation_type": "triggers", "state": "satisfied"},
        {"flow_id": "e-both", "from_endpoint_id": "n-both-1", "to_endpoint_id": "n-both-2",
         "relation_type": "triggers", "state": "satisfied"},
        {"flow_id": "e-far", "from_endpoint_id": "n-far-1", "to_endpoint_id": "n-far-2",
         "relation_type": "triggers", "state": "satisfied"},
    ]
    return {"project_id": "proj-a", "spans": spans, "dag": {"nodes": nodes, "edges": edges}}


def _viewer_allowlist_payload() -> dict:
    """Payload injecting secret/raw values into every sensitive field."""
    secrets = (
        "gpt-6.3-astra", "codex-chatgpt-pool", "exec-99881-raw",
        "group:secret-wp", "D:\\secret\\path.py", "custom-group-raw-label",
        "raw-track-secret", "secret-drift", "secret-usage-src",
    )
    span = {
        "span_id": "sp-allowlist", "status": "ok", "ts_ms": 100, "duration_ms": 10,
        "role": "reviewer", "role_label": secrets[5],
        "stage_id": secrets[2], "lane_id": secrets[6],
        "group_id": secrets[3], "group_label": secrets[5],
        "model_id": secrets[0], "pool_id": secrets[1], "dispatch_id": secrets[2],
        "display_title": "语义标题 · 核查",
        "s5_evidence": {
            "acceptance_receipt": secrets[4], "local_merge_commit": secrets[3],
            "published_ref": secrets[0], "archive_receipt": secrets[1],
        },
        "token_usage": {
            "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
            "reasoning_tokens": 1, "total_tokens": 15,
            "usage_source": secrets[8], "raw_note": secrets[8],
        },
        "scheduling_evidence": {
            "schema": SCHEDULING_EVIDENCE_SCHEMA,
            "selected": {"pool_id": secrets[1], "tier": "tier_s1", "origin_family": "fam-x"},
            "model_id": secrets[0], "reason_code": f"weighted:{secrets[0]}",
            "family_isolation_basis": {"disjoint_proven": True},
        },
    }
    valid_span = {
        "span_id": "sp-allowlist-valid", "status": "ok", "ts_ms": 120,
        "duration_ms": 10, "role": "executor", "display_title": "有效用量 · 核查",
        "token_usage": {
            "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
            "reasoning_tokens": 1, "total_tokens": 15,
            "usage_source": "runtime_reported",
        },
    }
    return {
        "project_id": "proj-a",
        "tracks": [{"track_id": secrets[6], "label": f"{secrets[4]} {secrets[6]}"}],
        "stages": {secrets[3]: {"stage_label": secrets[5], "order": 1}},
        "dag": {"nodes": [{
            "node_id": "n-allowlist", "span_ids": ["sp-allowlist"],
            "group_id": secrets[3], "group_label": secrets[5],
        }], "edges": []},
        "spans": [span, valid_span],
        "pagination": {
            "limit": 20, "offset": 0, "total": 2, "next_cursor": None,
            "has_more": False, "drifted": True, "drift_reason": secrets[7],
        },
    }


class TestUnifiedDtoContractExtensions(unittest.TestCase):
    def test_projection_revision_and_pagination_passthrough(self) -> None:
        tasks_payload = {
            "project_id": "proj-a", "projection_revision": "rev-tasks-42",
            "tasks": [
                {"task_id": "t1", "title": "任务一", "status": "succeeded",
                 "projection_revision": "rev-item-7"},
                {"task_id": "t2", "title": "任务二", "status": "running"},
            ],
        }
        tasks = project_unified_trace_tasks(tasks_payload)
        self.assertEqual(tasks["projection_revision"], "rev-tasks-42")
        self.assertEqual(tasks["tasks"][0]["projection_revision"], "rev-item-7")
        self.assertIsNone(tasks["tasks"][1]["projection_revision"])

        proj_payload = {
            "project_id": "proj-a", "projection_revision": "rev-proj-9",
            "pagination": {
                "limit": 20, "offset": 0, "total": 41, "next_cursor": "cur-2",
                "drifted": True, "drift_reason": "invalid_cursor",
            },
            "spans": [{"span_id": "sp-1", "status": "ok", "ts_ms": 100}],
        }
        proj_out = project_unified_trace_timeline(proj_payload)
        self.assertEqual(proj_out["projection_revision"], "rev-proj-9")
        self.assertEqual(proj_out["pagination"], {
            "limit": 20, "offset": 0, "total": 41, "next_cursor": "cur-2",
            "has_more": True, "drifted": True, "drift_reason": "invalid_cursor",
        })
        self.assertIsNone(project_unified_trace_timeline({"spans": []})["pagination"])

        task_payload = {
            "project_id": "proj-a",
            "task": {"task_key": "k1", "run_version": "r1", "projection_revision": "rev-task-11"},
            "pagination": {
                "limit": 10, "offset": 10, "total": 20, "next_cursor": "cur-ignored",
                "has_more": False, "drifted": False, "drift_reason": None,
            },
            "spans": [],
        }
        task_out = project_unified_trace_timeline(task_payload)
        self.assertEqual(task_out["projection_revision"], "rev-task-11")
        self.assertFalse(task_out["pagination"]["has_more"])
        self.assertEqual(task_out["pagination"]["limit"], 10)
        self.assertEqual(task_out["pagination"]["offset"], 10)
        self.assertEqual(task_out["pagination"]["total"], 20)
        self.assertEqual(task_out["pagination"]["next_cursor"], "cur-ignored")

        allowed = {
            "invalid_cursor", "project_id_changed", "filter_digest_changed",
            "projection_revision_changed", "source_revisions_changed",
        }
        for reason in sorted(allowed) + ["secret-drift"]:
            candidate = dict(proj_payload, pagination=dict(proj_payload["pagination"], drift_reason=reason))
            expected = reason if reason in allowed else None
            self.assertEqual(
                project_unified_trace_timeline(candidate, viewer=True)["pagination"]["drift_reason"],
                expected,
            )

    def test_real_viewer_task_timeline_preserves_ts_none_and_ts_zero(self) -> None:
        trace_registry._SEMANTIC_CATALOG_CACHE.clear()
        trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear()
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE.clear)
        self.addCleanup(trace_registry._SEMANTIC_CATALOG_CACHE_ORDER.clear)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ts_alignment_fixture(root)
            viewer = {"role": "viewer", "actor_id": "v"}
            tasks = trace_registry.query_trace_tasks(root, project_id="proj-a", actor=viewer, mode="tasks")
            self.assertEqual(len(tasks["items"]), 1)
            item = tasks["items"][0]
            detail = trace_registry.query_trace_tasks(
                root, project_id="proj-a", actor=viewer, mode="timeline",
                task_key=item["task_key"], run_version=item["run_version"], limit=100)
            untimed = [s for s in detail["spans"] if s["ts_ms"] is None]
            zero = [s for s in detail["spans"] if s["ts_ms"] is not None and s["ts_ms"] == 0]
            self.assertEqual(len(untimed), 2)
            for span in untimed:
                self.assertIsNone(span["ts_ms"])
                self.assertIsNone(span["duration_ms"])
            self.assertEqual(len(zero), 1)
            self.assertEqual(zero[0]["ts_ms"], 0)
            self.assertEqual(zero[0]["duration_ms"], 0)

    def test_dual_path_cross_page_flows_and_strict_endpoint_guards(self) -> None:
        pid = "proj-a"
        proj_payload = {
            "project_id": pid,
            "spans": [{"span_id": "sp-a", "status": "ok", "ts_ms": 100, "duration_ms": 10}],
            "cross_page_flows": [{
                "flow_id": "fl-proj-1", "from_endpoint_id": "sp-a",
                "to_endpoint_id": "sp-off-page", "relation_type": "triggers",
                "state": "satisfied",
            }],
        }
        proj_view = project_unified_trace_timeline(proj_payload, viewer=True)
        self.assertEqual(len(proj_view["cross_page_flows"]), 1)
        cp = proj_view["cross_page_flows"][0]
        self.assertTrue(cp["unresolved_endpoint"])
        self.assertEqual(cp["flow_id"], _opaque_id(pid, "flow", "fl-proj-1"))
        self.assertTrue(cp["flow_id"].startswith("flow-v:"))
        self.assertEqual(cp["from_span_id"], proj_view["spans"][0]["span_id"])
        self.assertEqual(cp["from_span_id"], _opaque_id(pid, "endpoint", "sp-a"))
        self.assertTrue(cp["from_span_id"].startswith("ep-v:"))
        self.assertEqual(cp["to_span_id"], _opaque_id(pid, "endpoint", "sp-off-page"))
        self.assertTrue(cp["to_span_id"].startswith("ep-v:"))

        payload = _task_cross_page_payload()
        owner = project_unified_trace_timeline(payload)
        by_flow = {f["flow_id"]: f for f in owner["cross_page_flows"]}
        self.assertEqual(set(by_flow), {"e-off", "e-zero", "e-untimed", "e-multi"})
        self.assertEqual(by_flow["e-off"]["from_span_id"], "sp-off-page")
        self.assertEqual(by_flow["e-off"]["to_span_id"], "sp-on-valid")
        self.assertEqual(by_flow["e-zero"]["from_span_id"], "sp-on-zero")
        self.assertEqual(by_flow["e-zero"]["to_span_id"], "sp-off-page")
        self.assertIsNone(by_flow["e-untimed"]["from_span_id"])
        self.assertEqual(by_flow["e-untimed"]["to_span_id"], "sp-on-valid")
        self.assertIsNone(by_flow["e-multi"]["from_span_id"])
        self.assertEqual(by_flow["e-multi"]["to_span_id"], "sp-on-valid")
        for flow in by_flow.values():
            self.assertTrue(flow["unresolved_endpoint"])
            for forbidden in ("n-multi", "sp-multi-a", "sp-on-untimed"):
                self.assertNotIn(forbidden, (flow["from_span_id"], flow["to_span_id"]))
        owner_spans = {s["span_id"]: s for s in owner["spans"]}
        self.assertEqual(owner_spans["sp-on-zero"]["ts_ms"], 0)
        self.assertEqual(owner_spans["sp-on-zero"]["duration_ms"], 0)

        viewer = project_unified_trace_timeline(payload, viewer=True)
        self.assertEqual(len(viewer["cross_page_flows"]), 4)
        viewer_by_flow = {f["flow_id"]: f for f in viewer["cross_page_flows"]}
        ep_on_valid = _opaque_id(pid, "endpoint", "sp-on-valid")
        for flow in viewer["cross_page_flows"]:
            self.assertTrue(flow["flow_id"].startswith("flow-v:"))
            self.assertTrue(flow["unresolved_endpoint"])
            for key in ("from_span_id", "to_span_id"):
                if flow[key] is not None:
                    self.assertTrue(flow[key].startswith("ep-v:"))
        self.assertIsNone(viewer_by_flow[_opaque_id(pid, "flow", "e-untimed")]["from_span_id"])
        self.assertEqual(viewer_by_flow[_opaque_id(pid, "flow", "e-untimed")]["to_span_id"], ep_on_valid)
        self.assertIsNone(viewer_by_flow[_opaque_id(pid, "flow", "e-multi")]["from_span_id"])
        self.assertEqual(viewer_by_flow[_opaque_id(pid, "flow", "e-off")]["from_span_id"],
                         _opaque_id(pid, "endpoint", "sp-off-page"))
        zero_ep = _opaque_id(pid, "endpoint", "sp-on-zero")
        self.assertEqual(viewer_by_flow[_opaque_id(pid, "flow", "e-zero")]["from_span_id"], zero_ep)
        v_spans = {s["span_id"]: s for s in viewer["spans"]}
        self.assertEqual(v_spans[zero_ep]["ts_ms"], 0)
        self.assertEqual(v_spans[zero_ep]["duration_ms"], 0)

    def test_real_dag_nodes_multi_stage_same_track_split_and_orphan_lane(self) -> None:
        pid, shared_lane = "proj-a", "track-shared"
        payload = {
            "project_id": pid,
            "tracks": [{"track_id": shared_lane, "label": "共享实现泳道"}],
            "dag": {"nodes": [
                {"node_id": "n-1", "group_id": "WP-STAGE-1", "group_label": "第一阶段实现",
                 "span_ids": ["sp-1"]},
                {"node_id": "n-2", "group_id": "WP-STAGE-2", "group_label": "第二阶段评审",
                 "span_ids": ["sp-2"]},
            ], "edges": []},
            "spans": [
                {"span_id": "sp-1", "track_id": shared_lane, "status": "ok",
                 "ts_ms": 100, "duration_ms": 50},
                {"span_id": "sp-2", "track_id": shared_lane, "status": "ok",
                 "ts_ms": 200, "duration_ms": 50},
            ],
        }
        def lane_id(is_viewer: bool) -> str:
            return _opaque_id(pid, "lane", shared_lane) if is_viewer else shared_lane
        for viewer_flag in (False, True):
            out = project_unified_trace_timeline(payload, viewer=viewer_flag)
            stage_tracks = out["stage_tracks"]
            self.assertEqual(len(stage_tracks), 2)
            self.assertEqual(len({s["stage_id"] for s in stage_tracks}), 2)
            spans = {s["span_id"]: s for s in out["spans"]}
            for sid, raw_stage in (("sp-1", "WP-STAGE-1"), ("sp-2", "WP-STAGE-2")):
                projected_sid = _opaque_id(pid, "endpoint", sid) if viewer_flag else sid
                projected_stage = _opaque_id(pid, "stage", raw_stage) if viewer_flag else raw_stage
                self.assertEqual(spans[projected_sid]["stage_id"], projected_stage)
                self.assertEqual(spans[projected_sid]["lane_id"], lane_id(viewer_flag))
                matching = [s for s in stage_tracks if s["stage_id"] == projected_stage]
                self.assertEqual(len(matching), 1)
                self.assertIn(lane_id(viewer_flag), [l["lane_id"] for l in matching[0]["lanes"]])

        orphan_payload = {
            "project_id": pid, "tracks": [],
            "spans": [
                {"span_id": "sp-undeclared", "track_id": "track-not-declared",
                 "status": "ok", "ts_ms": 10, "duration_ms": 5},
                {"span_id": "sp-no-track", "status": "ok", "ts_ms": 20, "duration_ms": 5},
            ],
        }
        for viewer_flag in (False, True):
            out = project_unified_trace_timeline(orphan_payload, viewer=viewer_flag)
            self.assertEqual(len(out["spans"]), 2)
            lane_ids = {l["lane_id"] for st in out["stage_tracks"] for l in st["lanes"]}
            for span in out["spans"]:
                self.assertIn(span["lane_id"], lane_ids)
            for st in out["stage_tracks"]:
                for lane in st["lanes"]:
                    self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in lane["lane_label"]))

        flat = {
            "project_id": pid,
            "tracks": [{"track_id": "t-flat", "label": "平铺泳道"}],
            "spans": [{"span_id": "sp-flat", "track_id": "t-flat",
                       "status": "ok", "ts_ms": 50, "duration_ms": 5}],
        }
        flat_out = project_unified_trace_timeline(flat)
        self.assertEqual(len(flat_out["stage_tracks"]), 1)
        self.assertIsNone(flat_out["stage_tracks"][0]["stage_id"])
        self.assertEqual(flat_out["stage_tracks"][0]["stage_label"], "执行时间线")
        self.assertIsNone(flat_out["spans"][0]["stage_id"])

    def test_viewer_strict_positive_allowlist_zero_leak_and_prefixes(self) -> None:
        secrets = (
            "gpt-6.3-astra", "codex-chatgpt-pool", "exec-99881-raw",
            "group:secret-wp", "D:\\secret\\path.py", "custom-group-raw-label",
            "raw-track-secret", "secret-drift", "secret-usage-src",
        )
        out = project_unified_trace_timeline(
            _viewer_allowlist_payload(), project_id="proj-a", viewer=True)
        dumped = json.dumps(out, ensure_ascii=False)
        for secret in secrets:
            self.assertNotIn(secret, dumped, f"leaked secret: {secret}")

        allowed_stages = _CANONICAL_STAGE_IDS | {None}
        lanes_by_stage = {}
        for stage in out["stage_tracks"]:
            sid = stage["stage_id"]
            if sid not in allowed_stages:
                self.assertTrue(sid.startswith("stg-v:"), sid)
            lane_set = set()
            for lane in stage["lanes"]:
                self.assertTrue(lane["lane_id"].startswith("lane-v:"), lane)
                lane_set.add(lane["lane_id"])
            lanes_by_stage[sid] = lane_set
        self.assertTrue(lanes_by_stage)

        usage_keys = {
            "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_tokens", "total_tokens", "usage_source",
        }
        for span in out["spans"]:
            self.assertIn(span["stage_id"], lanes_by_stage)
            self.assertIn(span["lane_id"], lanes_by_stage[span["stage_id"]])
            self.assertIsNone(span["model_attribution"])
            self.assertIsNone(span["evidence_refs"])
            usage = span["token_usage"]
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertLessEqual(set(usage), usage_keys)
            if "usage_source" in usage:
                self.assertIn(usage["usage_source"], {"runtime_reported", "unknown"})
        self.assertNotIn("usage_source", out["spans"][0]["token_usage"])
        self.assertEqual(out["spans"][1]["token_usage"]["usage_source"], "runtime_reported")
        self.assertEqual(set(out["spans"][1]["token_usage"]), usage_keys)
        self.assertIsNone(out["pagination"]["drift_reason"])


if __name__ == "__main__":
    unittest.main()
