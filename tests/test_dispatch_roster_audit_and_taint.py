"""Regression tests for allocator diagnostics, soft quota, escalation taint and telemetry."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.bootstrap.bootstrap_optimization_engine import ingest_runtime_observations
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, record_dispatch_telemetry, resolve_dispatch_telemetry_path, resolve_telemetry_project_id
from synodx.interfaces.governance.dispatch_governance_gate import _receipt_tainted, verify_dispatch_governance
from synodx.policy.quorum.dispatch_roster_audit import audit_preferred_roster_skips
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.telemetry.trace.session_lifecycle_projector import get_project_session_detail, list_project_sessions
from synodx.storage.ledgers.store_bootstrap_lessons import list_lessons, read_bootstrap_ledger
from synodx.storage.ledgers.store_project_capability_matrix import mark_project_model_quota
from synodx.storage.ledgers.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger
from synodx.policy.routing.task_complexity_router import classify_task_complexity, parse_allowed_write_set_paths, resolve_exec_role_plan
from synodx.policy.routing.user_selection_policy import validate_selection_policy
from tests.test_s6_dispatch_gate_and_carry import (
    _baseline,
    _receipt,
    _save_receipt,
    _verify,
)

_NOW = 12345


def _model(pool, model, family, tier):
    return {
        "pool": pool,
        "model_id": model,
        "runtime": pool,
        "origin_family": family,
        "capability_tier": tier,
    }


def _executors(models):
    return [
        {"pool": item["pool"], "model_id": item["model_id"], "modes": ["work"]}
        for item in models
    ]


def _quota(models, costs):
    return {
        (item["pool"], item["model_id"]): {
            "quota_exhausted": False,
            "credit_multiplier": costs[item["model_id"]],
        }
        for item in models
    }


def _seed_evidence(root, models):
    for item in models:
        record_evidence(
            root,
            pool=item["pool"],
            model=item["model_id"],
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 100,
            ttl_seconds=1000,
        )


def _allocation_entry(
    profile,
    family,
    pool,
    tier,
    *,
    permission="verified_isolated_worktree_write",
    evidence="verified_isolated_write",
    cost=0.2,
):
    return {
        "profile_id": profile,
        "runtime_id": pool,
        "model_id": profile,
        "permission_set_id": permission,
        "origin_family": family,
        "backend_pool_id": pool,
        "tier": tier,
        "evidence_tier": evidence,
        "handshake_passed": True,
        "available": True,
        "quota_exhausted": False,
        "expires_at": 2000,
        "credit_multiplier": cost,
        "supported_efforts": ["high"],
    }


def _drift_selection_result(root):
    models = [
        _model("pool-a", "model-a", "fam-a", "tier_e3"),
        _model("pool-b", "model-b", "fam-b", "tier_e2"),
        _model("pool-c", "model-c", "fam-c", "tier_e2"),
        _model("pool-d", "model-d", "fam-d", "tier_e2"),
    ]
    costs = {"model-a": 0.0, "model-b": 0.2, "model-c": 0.15, "model-d": 0.2}
    _seed_evidence(root, [models[0], models[2], models[3]])
    result = select_seats(
        root,
        models=models,
        selection_policy=validate_selection_policy({}),
        executors=_executors(models),
        exec_roles=("EXEC-E2",),
        audit_roles=(),
        author_families=(),
        now_ts=_NOW,
        quota_evidence=_quota(models, costs),
        prior_pool_usage={"pool-c": 5},
        model_credit_multipliers=costs,
        prober=lambda _items, **_kwargs: [],
    )
    return models, costs, result


def _drift_telemetry():
    return [
        {"dispatch_id": "d-1", "ts": 1, "pool": "pool-d", "model_id": "model-d", "status": "ok"},
        {"dispatch_id": "d-2", "ts": 2, "pool": "pool-d", "model_id": "model-d", "status": "ok"},
        {"dispatch_id": "d-3", "ts": 3, "pool": "pool-d", "model_id": "model-d", "status": "ok"},
        {"dispatch_id": "h-1", "ts": 4, "pool": "pool-a", "model_id": "model-a", "status": "hold"},
        {"dispatch_id": "h-2", "ts": 5, "pool": "pool-a", "model_id": "model-a",
         "hold": {"code": "quorum_hold"}},
    ]


def _assert_legacy_jsonl_compat(root):
    path = resolve_dispatch_telemetry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        "schema": "dispatch-telemetry-record/1",
        "ts": 1000,
        "pool": "pool-old",
        "model": "model-old",
        "role": "executor",
        "ok": True,
        "semantic_state": "ok",
        "error_code": None,
        "timed_out": False,
        "duration_ms": 10,
        "credit_multiplier": 0.2,
        "complexity": "simple",
        "initial_role": "EXEC-E3",
        "escalated": False,
        "dispatch_id": "legacy-1",
        "attempt_index": 1,
    }
    path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    new_record = record_dispatch_telemetry(
        root,
        pool="pool-new",
        model="model-new",
        role="EXEC-E2",
        ok=True,
        anchor_id="anchor-1",
        token_usage={"input_tokens": 10, "output_tokens": 5},
        cost_estimate={"credits": 0.25},
        scheduling_decision={"selected": True, "reason": "healthy"},
        origin_family="fam-new",
        now_ts=1001,
    )
    plain_record = record_dispatch_telemetry(
        root,
        pool="pool-plain",
        model="model-plain",
        role="EXEC-E3",
        ok=True,
        now_ts=1002,
    )
    assert new_record["anchor_id"] == "anchor-1"
    assert new_record["token_usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert new_record["cost_estimate"] == {"credits": 0.25}
    assert new_record["scheduling_decision"] == {
        "selected": True,
        "reason": "healthy",
    }
    assert new_record["origin_family"] == "fam-new"
    for field in (
        "anchor_id",
        "token_usage",
        "cost_estimate",
        "scheduling_decision",
        "origin_family",
    ):
        assert field not in plain_record
    records, corrupt = load_dispatch_telemetry(root, now_ts=1002)
    assert corrupt == 0
    assert len(records) == 3
    assert records[0]["dispatch_id"] == "legacy-1"
    assert "token_usage" not in records[0]
    assert records[1]["anchor_id"] == "anchor-1"
    assert records[1]["origin_family"] == "fam-new"
    assert records[2]["pool"] == "pool-plain"


class DispatchRosterAuditAndTaintTests(unittest.TestCase):
    def test_drift_20261218_exec_roster_drop_counterexample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models, costs, result = _drift_selection_result(root)
            self.assertTrue(result["ok"], result.get("hold"))
            self.assertEqual(result["exec_seats"][0]["pool"], "pool-d")
            diagnostics = result["selection_diagnostics"]
            self.assertEqual(
                diagnostics["without_prior_usage_winner"],
                {"pool": "pool-c", "model_id": "model-c"},
            )
            effective_config = {
                "pool_preferred_models": {
                    "pool-a": ["model-a"],
                    "pool-b": ["model-b"],
                    "pool-c": ["model-c"],
                },
                "model_credit_multipliers": costs,
                "declared_by": "owner",
            }
            telemetry = _drift_telemetry()
            audit = audit_preferred_roster_skips(
                diagnostics,
                effective_config,
                selected_profiles=result["exec_seats"],
                recent_telemetry=telemetry,
            )
            by_model = {
                row["model"]: row for row in audit["skipped_preferred_models"]
            }
            self.assertEqual(set(by_model), {"model-a", "model-b", "model-c"})
            self.assertEqual(by_model["model-a"]["reasons"], ["tier_mismatch"])
            self.assertEqual(by_model["model-b"]["reasons"], ["unprobed_or_expired"])
            self.assertEqual(
                by_model["model-c"]["reasons"], ["overridden_by_prior_usage"]
            )
            self.assertTrue(all(row["declared_by"] == "owner"
                                for row in by_model.values()))
            utilization = audit["utilization_window"]
            self.assertEqual(utilization["unique_dispatches"], 3)
            self.assertEqual(utilization["window_dispatches"], 3)
            self.assertEqual(utilization["hold_or_nondispatched_excluded"], 2)
            alerts = audit["roster_drift_alerts"]
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["code"], "preferred_roster_underutilized")
            self.assertEqual(alerts[0]["model"], "model-a")
            self.assertEqual(alerts[0]["window_dispatches"], 3)
            self.assertEqual(alerts[0]["reasons"], ["tier_mismatch"])
            operator_anchor = {
                "declared_by": "operator",
                "preferred_models": [
                    {"pool": "pool-x", "model": "model-x", "credit_multiplier": 0.0}
                ],
            }
            non_owner = audit_preferred_roster_skips(
                diagnostics,
                effective_config,
                selected_profiles=result["exec_seats"],
                anchor_intent=operator_anchor,
                recent_telemetry=telemetry,
            )
            self.assertNotIn(
                "model-x",
                {row["model"] for row in non_owner["skipped_preferred_models"]},
            )
            self.assertEqual(
                {row["model"] for row in non_owner["roster_drift_alerts"]},
                {"model-a"},
            )

    def test_multi_escalation_accumulates_tainted_families_in_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            receipt = _receipt(fx)
            receipt["escalation_trace"] = [
                {
                    "attempt_index": 1,
                    "role": "EXEC-E3",
                    "pool": "pool-ok",
                    "model": "model-1",
                    "status": "failed",
                    "origin_family": "tan-a",
                },
                {
                    "attempt_index": 2,
                    "role": "EXEC-E2",
                    "pool": "pool-ok",
                    "model": "model-2",
                    "status": "ok",
                    "origin_family": "tan-b",
                },
                {
                    "attempt_index": 3,
                    "role": "EXEC-E1",
                    "status": "hold_escalated",
                },
            ]
            _save_receipt(fx, receipt)
            seats = fx["manifest"]["final_audit_seats"]
            seats[0] = {**seats[0], "family": "tan-a"}
            result = _verify(fx)
            self.assertFalse(result["ok"])
            reconstructed = set(result["reconstructed_tainted_families"])
            self.assertIn("tan-a", reconstructed)
            self.assertIn("tan-b", reconstructed)
            violations = result["violations"]
            taint_codes = [
                item for item in violations
                if item.get("code") == "tainted_audit_family"
            ]
            self.assertTrue(taint_codes)
            self.assertIn("tan-a", taint_codes[0].get("families", []))
        violations = []
        new_receipt = {
            "schema": "dispatch-receipt/2",
            "escalation_trace": [
                {
                    "attempt_index": 1,
                    "role": "EXEC-E3",
                    "status": "failed",
                    "launched_identity": {"pool": "pool-ok", "model": "model-1"},
                }
            ],
        }
        self.assertEqual(_receipt_tainted(new_receipt, violations), set())
        self.assertIn(
            "escalation_attempt_family_missing",
            {item.get("code") for item in violations},
        )
        legacy = {
            "schema": "dispatch-receipt/1",
            "escalation_trace": [
                {"attempt_index": 1, "role": "EXEC-E3", "status": "ok"}
            ],
        }
        legacy_violations = []
        self.assertEqual(_receipt_tainted(legacy, legacy_violations), set())
        self.assertEqual(legacy_violations, [])

    def test_hard_quota_exhausted_beats_soft_quota_and_explicit_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hard_models = [_model("P", "M1", "fam-1", "tier_e2")]
            _seed_evidence(root, hard_models)
            mark_project_model_quota(
                root, "P", "M1", quota_exhausted=True, now_ts=100
            )
            blocked = select_seats(
                root,
                models=hard_models,
                selection_policy=validate_selection_policy({}),
                executors=_executors(hard_models),
                exec_roles=("EXEC-E2",),
                audit_roles=(),
                now_ts=_NOW,
                quota_evidence={
                    ("P", "M1"): {
                        "quota_exhausted": False,
                        "credit_multiplier": 0.2,
                    }
                },
                prober=lambda _items, **_kwargs: [],
            )
            self.assertFalse(blocked["ok"])
            filtered = {
                (row["pool"], row["model_id"]): row["reasons"]
                for row in blocked["selection_diagnostics"]["filtered_out"]
            }
            self.assertIn("quota_exhausted", filtered.get(("P", "M1"), []))
        rows = [
            _allocation_entry(
                "model-healthy", "fam-healthy", "pool-healthy", "tier_e2", cost=0.5
            ),
            _allocation_entry(
                "model-low", "fam-low", "pool-low", "tier_e2", cost=0.0
            ),
            _allocation_entry(
                "audit-a",
                "fam-audit",
                "pool-audit",
                "tier_s",
                permission="readonly_zero_shell_zero_write",
                evidence="verified_readonly_invocation",
            ),
        ]
        allocation = allocate_diverse_topology(
            rows,
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-SPEC",),
            now_ts=1000,
            quota_low_pools={"pool-low"},
        )
        chosen = allocation["exec_assignments"]["EXEC-E2"]
        self.assertEqual(chosen["backend_pool_id"], "pool-healthy")
        ranking = allocation["selection_diagnostics"]["exec_ranking"]
        self.assertEqual(
            [row["model_id"] for row in ranking], ["model-healthy", "model-low"]
        )
        self.assertEqual([row["quota_low"] for row in ranking], [False, True])
        self.assertTrue(all("pool_pressure" in row for row in ranking))
        self.assertEqual(allocation["selection_diagnostics"]["filtered_out"], [])
        low_only = allocate_diverse_topology(
            [rows[1], rows[2]],
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-SPEC",),
            now_ts=1000,
            quota_low_pools={"pool-low"},
        )
        self.assertEqual(
            low_only["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "pool-low"
        )

    def test_exclusive_write_set_and_legacy_jsonl_compat(self):
        write_set_prompt = (
            "## Exclusive Write Set\n"
            "- `a.py`\n"
            "- `b.py`\n"
            "## Exclusive Write Set (ONLY edit these 3 files)\n"
            "- `c.py` (new file)\n"
            "## 独占写集\n"
            "- `d.py`\n"
            "## Allowed Write Set (only listed files)\n"
            "- `e.py`\n"
        )
        self.assertEqual(
            parse_allowed_write_set_paths(write_set_prompt),
            ["a.py", "b.py", "c.py", "d.py", "e.py"],
        )
        self.assertEqual(
            classify_task_complexity("tiny task")["complexity"], "simple"
        )
        self.assertEqual(
            classify_task_complexity(
                "tiny task", trellis_spec_count=4
            )["complexity"],
            "simple",
        )
        nudged = classify_task_complexity("tiny task", trellis_spec_count=5)
        self.assertEqual(nudged["complexity"], "medium")
        self.assertEqual(nudged["recommended_exec_role"], "EXEC-E2")
        plan = resolve_exec_role_plan(
            "auto", "tiny task", trellis_spec_count=5
        )
        self.assertEqual(plan["initial_roles"], ["EXEC-E2"])
        with tempfile.TemporaryDirectory() as tmp:
            _assert_legacy_jsonl_compat(Path(tmp))

    def test_governance_gate_honors_2_plus_1_quorum_policy_and_rejects_zero_supervisors(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            policy_path = fx["request"] / "quorum-policy.json"
            families = {
                "REVIEW-1": "fam-r1", "REVIEW-2": "fam-r2", "SUP-1": "fam-s1",
                "REVIEW-ARCH-QUALITY": "fam-ra",
                "REVIEW-SPEC": "fam-rs",
                "REVIEW-3": "fam-r3",
                "SUP-2": "fam-s2",
            }

            def audit_seats(roles):
                return [
                    {
                        "role": role,
                        "family": families[role],
                        "tier": "tier_s1",
                        "pool": "pool-ok",
                        "profile_id": f"pool-ok:model-{role.lower()}",
                    }
                    for role in roles
                ]

            def verify(roles, policy):
                policy_path.write_text(json.dumps(policy), encoding="utf-8")
                fx["manifest"]["final_audit_seats"] = audit_seats(roles)
                (fx["request"] / "dispatch-manifest.json").write_text(
                    json.dumps(fx["manifest"]), encoding="utf-8"
                )
                return verify_dispatch_governance(
                    fx["repo"],
                    base_commit=fx["base"],
                    request_dir=fx["request"],
                    policy_path=str(policy_path),
                )

            good = verify(
                ["REVIEW-1", "REVIEW-2", "SUP-1"],
                {"quorum_min_reviewers": 2, "quorum_min_supervisors": 1},
            )
            self.assertTrue(good["ok"], good["violations"])

            missing_sup = verify(
                ["REVIEW-1", "REVIEW-2"],
                {"quorum_min_reviewers": 2, "quorum_min_supervisors": 1},
            )
            self.assertFalse(missing_sup["ok"])
            self.assertIn(
                "audit_roles_incomplete",
                {item["code"] for item in missing_sup["violations"]},
            )

            zero_sup = verify(
                ["REVIEW-1", "REVIEW-2", "SUP-1"],
                {"quorum_min_reviewers": 2, "quorum_min_supervisors": 0},
            )
            self.assertFalse(zero_sup["ok"])
            self.assertIn(
                "invalid_quorum_policy",
                {item["code"] for item in zero_sup["violations"]},
            )
            legacy_roles = [
                "REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3",
                "SUP-1", "SUP-2",
            ]
            legacy_valid = verify(
                legacy_roles, {})
            self.assertTrue(legacy_valid["ok"], legacy_valid["violations"])
            invalid_with_legacy = verify(
                legacy_roles,
                {"quorum_min_reviewers": 2, "quorum_min_supervisors": 0},
            )
            self.assertFalse(invalid_with_legacy["ok"])
            self.assertIn(
                "invalid_quorum_policy",
                {item["code"] for item in invalid_with_legacy["violations"]},
            )
            self.assertNotIn(
                "audit_roles_incomplete",
                {item["code"] for item in invalid_with_legacy["violations"]},
            )

    def test_watched_exec_and_audit_rows_do_not_trigger_exec_drift(self):
        effective_config = {
            "pool_preferred_models": {"pool-a": ["model-a"]},
            "model_credit_multipliers": {"model-a": 0.0},
            "declared_by": "owner",
        }
        telemetry = [
            {"dispatch_id": "watch-1", "ts": 1, "project_id": "proj-1",
             "source_kind": "watched_exec", "pool": "local-exec",
             "model": "watched-exec", "role": "WATCHED-EXEC", "status": "ok"},
            {"dispatch_id": "review-1", "ts": 2, "project_id": "proj-1",
             "role": "REVIEW-1", "audit_verdict": "APPROVED",
             "pool": "pool-b", "model": "model-b", "status": "ok"},
            {"dispatch_id": "sup-1", "ts": 3, "project_id": "proj-1",
             "role": "SUP-1", "audit_verdict": "APPROVED",
             "pool": "pool-b", "model": "model-b", "status": "ok"},
        ]
        audit = audit_preferred_roster_skips(
            {}, effective_config, selected_profiles=[],
            recent_telemetry=telemetry, project_id="proj-1")
        self.assertEqual(audit["roster_drift_alerts"], [])
        utilization = audit["utilization_window"]
        self.assertEqual(utilization["records_scanned"], 3)
        self.assertEqual(utilization["records_filtered_out"], 3)
        self.assertEqual(utilization["unique_dispatches"], 0)
        self.assertEqual(utilization["window_dispatches"], 0)

    def test_watched_exec_never_creates_bootstrap_lessons(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            watched = [
                {"dispatch_id": "watch-fail", "source_kind": "watched_exec",
                 "role": "WATCHED-EXEC", "pool": "local-exec",
                 "model": "watched-exec", "ok": False,
                 "semantic_state": "error", "error_code": "failed",
                 "ts": 1000, "attempt_index": 1},
                {"dispatch_id": "watch-timeout", "source_kind": "watched_exec",
                 "role": "WATCHED-EXEC", "pool": "local-exec",
                 "model": "watched-exec", "ok": False, "timed_out": True,
                 "ts": 1001, "attempt_index": 1},
                {"dispatch_id": "watch-slow", "source_kind": "watched_exec",
                 "role": "WATCHED-EXEC", "pool": "local-exec",
                 "model": "watched-exec", "ok": True, "duration_ms": 60000,
                 "ts": 1002, "attempt_index": 1},
            ]
            audit_blocked = {
                "dispatch_id": "audit-blocked", "source_kind": "cli_dispatch",
                "role": "EXEC-E2", "pool": "pool-a", "model": "model-a",
                "ok": True, "audit_verdict": "BLOCK",
                "ts": 1003, "attempt_index": 1,
            }
            timeline = {
                "spans": [
                    {"span_id": "watch-span-fail", "source_kind": "watched_exec",
                     "status": "failed", "duration_ms": 12, "ts_ms": 1000},
                    {"span_id": "watch-span-slow", "source_kind": "watched_exec",
                     "status": "ok", "duration_ms": 60000, "ts_ms": 1002},
                ],
                "pagination": {"next_cursor": None},
            }
            with mock.patch(
                    "synodx.telemetry.bootstrap.bootstrap_optimization_engine."
                    "read_dispatch_telemetry_records",
                    return_value={"records": watched + [audit_blocked],
                                  "diagnostics": {}}) as reader, mock.patch(
                    "synodx.telemetry.bootstrap.bootstrap_optimization_engine.build_trace_timeline",
                    return_value=timeline) as builder:
                result = ingest_runtime_observations(root, now_ts=200)
            self.assertEqual(
                reader.call_args.kwargs.get("include_watched_exec"), False)
            self.assertEqual(
                reader.call_args.kwargs.get("exclude_source_kinds"),
                ("watched_exec",))
            self.assertEqual(
                builder.call_args.kwargs.get("source_filter"),
                ("cli_dispatch", "mobile_turn", "session_ledger",
                 "plan_review", "project_stage", "trellis_spec"))
            self.assertEqual(result["observed_candidates"], 1)
            self.assertEqual(result["bootstrap_lessons_upserted"], 1)
            lessons = list_lessons(root)
            self.assertEqual(len(lessons), 1)
            self.assertIn("audit_blocked:BLOCK", lessons[0]["summary"])
            observations = read_bootstrap_ledger(root)["observations"]
            self.assertEqual(
                {item["source_kind"] for item in observations},
                {"dispatch_telemetry"})

    def test_linked_worktree_session_uses_canonical_project_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main = base / "main-repo"
            (main / ".git" / "synodx").mkdir(parents=True)
            worktree = base / "wt-linked"
            worktree.mkdir()
            git_dir = main / ".git" / "worktrees" / "wt-linked"
            git_dir.mkdir(parents=True)
            (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
            (worktree / ".git").write_text(
                f"gitdir: {git_dir}\n", encoding="utf-8")
            canonical = resolve_telemetry_project_id(worktree)
            self.assertTrue(canonical)
            self.assertNotEqual(canonical, worktree.name)
            rows = (
                ("cli_dispatch", canonical),
                ("mobile_turn", canonical),
                ("watched_exec", canonical),
                ("cli_dispatch", "third-project"),
            )
            for index, (source_kind, project_id) in enumerate(rows):
                record_dispatch_telemetry(
                    worktree, pool=f"pool-{index}", model=f"model-{index}",
                    role="EXEC-E2", ok=True, source_kind=source_kind,
                    project_id=project_id, dispatch_id=f"dsp-{index}",
                    now_ts=1000 + index)
            ledger_path = worktree / "session-ledger.json"
            save_session_ledger(ledger_path, {
                "schema": SESSION_LEDGER_SCHEMA,
                "sessions": {
                    "sess-1": {
                        "session_id": "sess-1",
                        "project_id": worktree.name,
                        "pool": "pool-session",
                        "model": "model-session",
                        "permission_set": "workspace_write",
                        "revision": "r1",
                        "registered_at": 1000,
                        "status": "active",
                    },
                },
                "messages": [], "links": [], "intents": [], "policy": None,
            })
            detail = get_project_session_detail(
                worktree, project_id=worktree.name, session_id="sess-1",
                session_ledger_path=ledger_path)
            summary = detail["telemetry_summary"]
            self.assertEqual(summary["attempts"], 2)
            self.assertNotIn("WATCHED-EXEC", summary["by_role"])
            self.assertEqual(sum(summary["by_role"].values()), 2)
            listing = list_project_sessions(
                worktree, project_id=worktree.name,
                session_ledger_path=ledger_path)
            self.assertEqual(listing["project_id"], worktree.name)
            self.assertEqual(listing["total"], 1)


if __name__ == "__main__":
    unittest.main()
