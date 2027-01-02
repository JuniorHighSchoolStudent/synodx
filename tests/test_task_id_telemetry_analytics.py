"""Tests for task_id-granular per-call telemetry, deduplication, emitters, and viewer redaction."""

from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_json_and_parsers import _register_analytics
from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_emit_telemetry
from synodx.interfaces.cli.dispatch_cmd_holds import _record_attempt_post
from synodx.interfaces.cli.dispatch_wave_supervision import _build_invoke
from synodx.interfaces.dashboard.viewer_redaction_analytics import (
    redact_analytics_for_viewer,
    redact_cost_report_for_viewer,
)
from synodx.orchestration.plan_review.automated_plan_review_seats import (
    execute_readonly_plan_seat,
)
from synodx.storage.analytics.analytics_task_cost import (
    build_task_cost_summary,
    dedupe_telemetry_calls,
)
from synodx.storage.analytics.dispatch_analytics import (
    build_execution_cost_report,
    format_execution_cost_report_markdown,
    load_dispatch_telemetry,
    record_dispatch_telemetry,
    summarize_dispatch_analytics,
)


class TaskIdTelemetryAnalyticsTests(unittest.TestCase):
    def test_explicit_vs_unattributed_and_call_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpath = root / "dispatch-telemetry.jsonl"
            record_dispatch_telemetry(
                root, telemetry_path=tpath, pool="deepseek-relay-pool",
                model="deepseek-relay/DeepSeek-V4.1-Flash", role="EXEC-E3", ok=True,
                duration_ms=1200, credit_multiplier=0.0, dispatch_id="d-1",
                attempt_index=1, now_ts=1798800000, task_id="task-alpha",
                stage_id="wp-1", tier="tier_e3",
                token_usage={"usage_source": "runtime_reported", "input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
                cost_estimate={"cost_source": "free_tier_policy", "cost_usd": 0.0},
            )
            # Record with plan_id & slice_id but NO task_id must stay unattributed
            record_dispatch_telemetry(
                root, telemetry_path=tpath, pool="grok-pool",
                model="grok-4.7", role="REVIEW-1", ok=True,
                duration_ms=2500, credit_multiplier=0.6, dispatch_id="d-2",
                attempt_index=1, now_ts=1798800010, plan_id="plan-only",
                slice_id="slice-only", tier="tier_s2",
            )
            # Direct raw duplicate line for dedup verification
            rows, _ = load_dispatch_telemetry(root, telemetry_path=tpath, window_days=0)
            dup_rows = [rows[0], dict(rows[0], duration_ms=1300), rows[1]]
            deduped, dropped = dedupe_telemetry_calls(dup_rows)
            self.assertEqual(len(deduped), 2)
            self.assertEqual(dropped, 1)

            summary = build_task_cost_summary(dup_rows, include_calls=True)
            self.assertEqual(summary["unit"], "task_id")
            self.assertEqual(summary["duplicate_dropped_count"], 1)
            self.assertEqual(summary["task_count"], 1)
            self.assertEqual(summary["explicit_task_id_count"], 1)
            self.assertEqual(summary["unattributed_call_count"], 1)
            self.assertEqual(summary["task_id_coverage_ratio"], 0.5)
            self.assertEqual(len(summary["tasks"]), 2)
            explicit_row, unattr_row = summary["tasks"]
            self.assertEqual(explicit_row["task_id"], "task-alpha")
            self.assertEqual(explicit_row["attribution_source"], "explicit")
            self.assertEqual(explicit_row["exec_calls"], 1)
            self.assertEqual(explicit_row["stages"], ["wp-1"])
            self.assertEqual(explicit_row["calls"][0]["call_id"], "cli_dispatch:d-1:1")
            self.assertIsNone(unattr_row["task_id"])
            self.assertEqual(unattr_row["attribution_source"], "unattributed")
            self.assertEqual(unattr_row["audit_calls"], 1)

            filtered, _ = load_dispatch_telemetry(
                root, telemetry_path=tpath, window_days=0, task_id="task-alpha"
            )
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["task_id"], "task-alpha")

    def test_report_markdown_cli_parser_and_viewer_redaction(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        _register_analytics(sub)
        parsed = parser.parse_args(["analytics", "--report", "--task-id", "task-xyz"])
        self.assertEqual(parsed.task_id, "task-xyz")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpath = root / "dispatch-telemetry.jsonl"
            record_dispatch_telemetry(
                root, telemetry_path=tpath, pool="gemini-web-pool",
                model="carbon", role="REVIEW-1", ok=True, duration_ms=500,
                credit_multiplier=0.0, dispatch_id="d-r1", attempt_index=1,
                now_ts=1798800100, task_id="task-xyz", stage_id="plan_review_r1",
                tier="tier_s1",
            )
            summary = summarize_dispatch_analytics(
                root, telemetry_path=tpath, window_days=0, task_id="task-xyz"
            )
            self.assertEqual(summary["task_id"], "task-xyz")
            self.assertEqual(summary["by_task"]["task_count"], 1)

            report = build_execution_cost_report(
                root, telemetry_path=tpath, window_days=0, task_id="task-xyz",
                strict_public_prior=False,
            )
            self.assertEqual(report["task_id"], "task-xyz")
            self.assertEqual(report["by_task"]["task_count"], 1)
            md = format_execution_cost_report_markdown(report)
            self.assertIn("按任务消耗明细 (task_id 粒度)", md)
            self.assertIn("逐次调用与消耗明细", md)
            self.assertIn("零倍率调用 (0.0 项目计量)", md)
            self.assertIn("cli_dispatch:d-r1:1", md)
            self.assertIn("task-xyz", md)

            redacted_sum = redact_analytics_for_viewer(summary)
            self.assertEqual(redacted_sum["by_task"], [])
            self.assertEqual(redacted_sum["task_count"], 1)
            self.assertEqual(redacted_sum["task_id_coverage_ratio"], 1.0)

            redacted_rep = redact_cost_report_for_viewer(report)
            self.assertEqual(redacted_rep["by_task"], [])
            self.assertEqual(redacted_rep["task_count"], 1)

    def test_big_task_id_persists_across_plan_supersedes_and_downstream_dispatch(self) -> None:
        from synodx.orchestration.plan_review.plan_cross_review_engine import (
            PlanCrossReviewEngineError, finalize_plan_review, freeze_plan_candidate,
            seal_r1_and_start_r2, start_blind_round1, submit_r1_review,
        )
        from synodx.storage.analytics.analytics_task_cost import extract_review_task_context
        from synodx.storage.analytics.dispatch_analytics import format_analytics_text

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / ".git" / "synodx"
            rt.mkdir(parents=True)
            ledger = rt / "plan-cross-review-ledger.json"
            sha1, sha2, head = "a" * 64, "b" * 64, "c" * 40
            freeze_plan_candidate(
                ledger, plan_id="plan-v1", plan_sha256=sha1, base_commit=head,
                goal_digest="goal", acceptance_criteria=["ac1"],
                required_seats=["REVIEW-1", "SUP-1"], tainted_families=["google-gemini"],
                cross_review_mode="on_disagreement", task_id="big-task-01", now_ts=100,
            )
            start_blind_round1(ledger, plan_id="plan-v1", now_ts=101)
            submit_r1_review(ledger, plan_id="plan-v1", now_ts=102, submission={
                "seat": "REVIEW-1", "origin_family": "openai-gpt", "actor_id": "p1:m1",
                "capability_tier": "tier_s1", "plan_sha256": sha1,
                "verdict": "CHANGES_REQUESTED",
                "findings": [{"finding_id": "F-1", "severity": "Blocker", "category": "arch",
                              "claim": "c", "evidence": "e", "suggested_fix": "s"}],
            })
            submit_r1_review(ledger, plan_id="plan-v1", now_ts=103, submission={
                "seat": "SUP-1", "origin_family": "xai-grok", "actor_id": "p2:m2",
                "capability_tier": "tier_s1", "plan_sha256": sha1,
                "verdict": "CHANGES_REQUESTED",
                "findings": [{"finding_id": "F-2", "severity": "Blocker", "category": "arch",
                              "claim": "c", "evidence": "e", "suggested_fix": "s"}],
            })
            from synodx.orchestration.plan_review.plan_cross_review_engine import submit_r2_cross_review
            sealed = seal_r1_and_start_r2(ledger, plan_id="plan-v1", now_ts=104)
            for seat, fam, peer_fid in (("REVIEW-1", "openai-gpt", "F-2"), ("SUP-1", "xai-grok", "F-1")):
                submit_r2_cross_review(ledger, plan_id="plan-v1", now_ts=104, submission={
                    "seat": seat, "origin_family": fam, "capability_tier": "tier_s1",
                    "plan_sha256": sha1, "r1_bundle_sha256": sealed["r1_bundle_sha256"],
                    "verdict": "CHANGES_REQUESTED",
                    "cross_examinations": [{"finding_ref": peer_fid, "stance": "endorse", "rationale": "agree"}],
                    "new_findings": [],
                })
            finalize_plan_review(ledger, plan_id="plan-v1", now_ts=105)

            # Conflicting task_id on supersedes must fail closed
            with self.assertRaises(PlanCrossReviewEngineError) as err_ctx:
                freeze_plan_candidate(
                    ledger, plan_id="plan-v2-bad", plan_sha256=sha2, base_commit=head,
                    goal_digest="goal", acceptance_criteria=["ac1"],
                    required_seats=["REVIEW-1", "SUP-1"], tainted_families=["google-gemini"],
                    supersedes="plan-v1", task_id="wrong-task", now_ts=106,
                )
            self.assertEqual(err_ctx.exception.code, "plan_task_id_mismatch")

            # Omitting task_id on supersedes automatically inherits big-task-01
            rec_v2 = freeze_plan_candidate(
                ledger, plan_id="plan-v2", plan_sha256=sha2, base_commit=head,
                goal_digest="goal", acceptance_criteria=["ac1"],
                required_seats=["REVIEW-1", "SUP-1"], tainted_families=["google-gemini"],
                cross_review_mode="on_disagreement", supersedes="plan-v1", now_ts=107,
            )
            self.assertEqual(rec_v2["task_id"], "big-task-01")
            start_blind_round1(ledger, plan_id="plan-v2", now_ts=108)
            for seat, fam in (("REVIEW-1", "openai-gpt"), ("SUP-1", "xai-grok")):
                submit_r1_review(ledger, plan_id="plan-v2", now_ts=109, submission={
                    "seat": seat, "origin_family": fam, "actor_id": f"p:{seat}",
                    "capability_tier": "tier_s1", "plan_sha256": sha2, "verdict": "PASS", "findings": [],
                })
            seal_r1_and_start_r2(ledger, plan_id="plan-v2", now_ts=110)
            fin = finalize_plan_review(ledger, plan_id="plan-v2", receipt_path=rt / "rec.json", now_ts=111)
            self.assertEqual(fin["receipt"]["task_id"], "big-task-01")

            # Downstream dispatch bound to plan-v2 inherits big-task-01 automatically
            tid, sid = extract_review_task_context(SimpleNamespace(stage_id="wave-1"), root=root, plan_id="plan-v2")
            self.assertEqual((tid, sid), ("big-task-01", "wave-1"))
            record_dispatch_telemetry(
                root, pool="deepseek-relay-pool", model="deepseek-relay/DeepSeek-V4.1-Flash",
                role="EXEC-E3", ok=True, duration_ms=300, credit_multiplier=0.0,
                dispatch_id="d-inh", attempt_index=1, now_ts=120, task_id=tid, stage_id=sid,
            )
            txt = format_analytics_text(summarize_dispatch_analytics(root, window_days=0))
            self.assertIn("By Task (task_id):", txt)
            self.assertIn("big-task-01", txt)

    def test_plan_review_and_supervision_emitters_record_task_id_and_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git" / "synodx").mkdir(parents=True)
            seat = {
                "seat": "REVIEW-1", "pool": "gemini-web-pool", "model": "carbon",
                "origin_family": "google-gemini", "capability_tier": "tier_s1",
                "credit_multiplier": 0.0,
            }
            executors = [{
                "pool": "gemini-web-pool", "modes": ["ask"], "declared_readonly": True,
                "argv_template": ["echo", "{model}"], "stdin_mode": "prompt",
                "output_mode": "stdout",
            }]
            fake_outcome = {
                "ok": True, "exit_code": 0, "reply_text": "VERDICT: PASS\nAll clear.",
                "duration_ms": 420, "observed_model_id": "carbon",
                "token_usage": {
                    "usage_source": "runtime_reported",
                    "input_tokens": 200, "output_tokens": 40, "total_tokens": 240,
                },
            }
            execute_readonly_plan_seat(
                root, seat=seat, executors=executors, prompt="review",
                evidence_policy={}, policy_digest="a" * 64, project_id="proj",
                plan_id="plan-task-1", round_label="R1", now_ts=1798800200,
                executor_runner=lambda *_a, **_kw: fake_outcome,
                task_id="task-explicit-1",
            )
            # Negative check: without explicit task_id, plan_id must NOT pollute task_id
            execute_readonly_plan_seat(
                root, seat=seat, executors=executors, prompt="review",
                evidence_policy={}, policy_digest="a" * 64, project_id="proj",
                plan_id="plan-only-no-task", round_label="R1", now_ts=1798800201,
                executor_runner=lambda *_a, **_kw: fake_outcome,
            )

            sup_seat = {
                "runnable": {"mode": "ask", "resolved_model": "mimo", "model_id": "mimo"},
                "pool": "codebuddy-pool", "model": "mimo", "tier": "tier_s3",
                "credit_multiplier": 0.0, "cost_balance_mode": "cost_first",
                "evidence_policy": {},
            }
            with mock.patch(
                "synodx.interfaces.cli.dispatch_wave_supervision.run_declarative_executor",
                return_value={
                    "ok": True, "exit_code": 0, "observed_model_id": "mimo",
                    "reply_text": '{"action":"clear"}', "duration_ms": 80,
                    "dispatch_id": "sup-call-1",
                },
            ):
                inv = _build_invoke(
                    root, {"tier_s3": sup_seat}, wave_id="w-1",
                    project_id="proj", task_id="task-explicit-1",
                )
                self.assertEqual(inv("tier_s3", {"kind": "result"}), {"action": "clear"})

            rows, _ = load_dispatch_telemetry(root, window_days=0, task_id="task-explicit-1")
            self.assertEqual(len(rows), 2)
            plan_row = next(r for r in rows if r["role"] == "REVIEW-1")
            sup_row = next(r for r in rows if r["role"] == "MONITOR")
            self.assertEqual(plan_row["stage_id"], "plan_review_r1")
            self.assertEqual(plan_row["tier"], "tier_s1")
            self.assertEqual(plan_row["token_usage"]["total_tokens"], 240)
            self.assertIsNotNone(plan_row.get("started_at_ms"))
            self.assertEqual(sup_row["stage_id"], "dispatch_supervision")
            self.assertEqual(sup_row["tier"], "tier_s3")
            self.assertEqual(sup_row["cost_balance_mode"], "cost_first")

            all_rows, _ = load_dispatch_telemetry(root, window_days=0)
            no_task_row = next(r for r in all_rows if r.get("plan_id") == "plan-only-no-task")
            self.assertNotIn("task_id", no_task_row)

    def test_exec_and_audit_emitters_extract_review_metadata_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git" / "synodx").mkdir(parents=True)
            args = SimpleNamespace(
                no_record_usage=False, slice_id="s-1", anchor_id=None,
                review_scope="routine", now_ts=1798800300,
                review_metadata=json.dumps({"task_id": "feat-99", "stage_id": "wp-a"}),
            )
            _record_attempt_post(
                args, root,
                {"pool": "deepseek-relay-pool", "model": "m", "tier": "tier_e3", "family": "deepseek"},
                {"semantic_state": "ok", "duration_ms": 100},
                current_role="EXEC-E3", plan={"initial_roles": ["EXEC-E3"]},
                dispatch_id="exec-99", attempt_index=1, finish_ts=1798800300,
                project_id="proj",
            )
            _audit_emit_telemetry(
                args, root,
                {"pool": "grok-pool", "model": "grok-4.7", "role": "REVIEW-1", "tier": "tier_s2", "slice_id": "s-1"},
                "xai-grok", "b" * 64, 1798800305, ok=True, semantic_state="ok",
                error_code=None, timed_out=False, duration_ms=200,
                audit_verdict="PASS", token_usage=None, cost_estimate=None,
                credit_multiplier=0.6, dispatch_id="aud-99",
                config_view={"effective": {"cost_balance_mode": "cost_first"}},
            )
            rows, _ = load_dispatch_telemetry(root, window_days=0, task_id="feat-99")
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["stage_id"] for r in rows}, {"wp-a"})
            self.assertEqual({r["tier"] for r in rows}, {"tier_e3", "tier_s2"})

            # Negative check: plan_id / parent_plan_id alone must NOT populate task_id
            no_tid_args = SimpleNamespace(
                no_record_usage=False, slice_id="s-2", anchor_id=None,
                review_scope="routine", now_ts=1798800310,
                review_metadata=json.dumps({"parent_plan_id": "plan-parent-only"}),
            )
            _record_attempt_post(
                no_tid_args, root,
                {"pool": "deepseek-relay-pool", "model": "m", "tier": "tier_e3", "family": "deepseek"},
                {"semantic_state": "ok", "duration_ms": 90},
                current_role="EXEC-E3", plan={"initial_roles": ["EXEC-E3"]},
                dispatch_id="exec-no-tid", attempt_index=1, finish_ts=1798800310,
                project_id="proj", plan_id="plan-parent-only",
            )
            all_rows, _ = load_dispatch_telemetry(root, window_days=0)
            row_no_tid = next(r for r in all_rows if r.get("dispatch_id") == "exec-no-tid")
            self.assertNotIn("task_id", row_no_tid)

    def test_wave_manifest_records_usage_and_propagates_task_id(self) -> None:
        from synodx.interfaces.cli.cli_dispatch_parser import register_dispatch_subcommand
        from synodx.interfaces.cli.dispatch_wave_manifest import (
            _build_wp_dispatch_args,
            validate_wave_dispatch_manifest,
        )
        from synodx.interfaces.cli.dispatch_wave_supervision import WaveDispatchSupervision

        parser = argparse.ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args([
            "dispatch", "--task-file", "t.md", "--task-id", "task-big-1", "--stage-id", "stage-a",
        ])
        self.assertEqual((parsed.task_id, parsed.stage_id), ("task-big-1", "stage-a"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = {
                "schema": "wave-dispatch-manifest/1",
                "task_id": "task-big-1",
                "stage_id": "exec-wave",
                "work_packages": [{
                    "wp_id": "WP-1",
                    "declared_write_set": ["src/a.py"],
                    "task_markdown": "do work",
                    "verify_cmd": "python -c pass",
                }],
            }
            spec = validate_wave_dispatch_manifest(root, manifest)
            self.assertEqual(spec["task_id"], "task-big-1")
            self.assertEqual(spec["stage_id"], "exec-wave")
            base_args = SimpleNamespace(
                no_record_usage=False, task_id=spec["task_id"], stage_id=spec["stage_id"],
            )
            wp_args = _build_wp_dispatch_args(
                root, base_args, spec["work_packages"][0], root, root / "t.md", None,
            )
            self.assertFalse(wp_args.no_record_usage)
            self.assertEqual(wp_args.task_id, "task-big-1")
            self.assertEqual(wp_args.stage_id, "exec-wave")

            # Free S3 supervision must not be short-circuited when allow_paid=False
            with mock.patch(
                "synodx.interfaces.cli.dispatch_wave_supervision.resolve_head_commit",
                return_value="a" * 40,
            ):
                sup = WaveDispatchSupervision(root, {
                    "plugin_configs": {
                        "dispatch_supervision": {
                            "enabled": True, "mode": "s3_then_s2",
                            "allow_paid": False, "max_calls": 1, "max_credit_multiplier": 0.3,
                        }
                    }
                }, spec["work_packages"], task_id="task-big-1")
            with mock.patch(
                "synodx.interfaces.cli.dispatch_wave_supervision._resolve_tier_seat",
                return_value={
                    "runnable": {}, "pool": "codebuddy-pool", "model": "mimo",
                    "tier": "tier_s3", "credit_multiplier": 0.0, "evidence_policy": {},
                },
            ) as resolve_mock:
                inv = sup._invoke_for(
                    {"kind": "result", "event_id": "e-1", "ready_since": 1000, "now": 1020, "deadline_sec": 10,
                     "legitimate_wait": "none", "dispatched": True, "expected_model": "a", "actual_model": "a",
                     "qualified_stop_proven": True, "execution_ok": True, "verified": True,
                     "duplicate": False, "budget_exhausted": False, "free_skipped_unexplained": True},
                    sup.policy,
                )
                self.assertIsNotNone(inv)
                resolve_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
