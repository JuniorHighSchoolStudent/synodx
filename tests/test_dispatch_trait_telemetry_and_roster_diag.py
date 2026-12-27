"""Regression tests for top-level trait telemetry and exec/audit channel isolation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, record_dispatch_telemetry, resolve_dispatch_telemetry_path
from synodx.policy.quorum.dispatch_roster_audit import audit_preferred_roster_skips
from synodx.orchestration.dispatch.seat_selection_diagnostics import _build_selection_diagnostics
from synodx.policy.allocator.allocator_trait_stats import _candidate_trait_stats, _record_effective_ok, _record_task_trait, _record_verification
from synodx.policy.quorum.roster_audit_diagnostics import _selected_profile_channels
from synodx.policy.quorum.roster_audit_gates import _collect_diagnostics
from synodx.policy.routing.task_complexity_router import classify_task_complexity, resolve_exec_role_plan


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _candidate(profile, family, *, model, pool, tier="tier_e1", channel="exec", cost=0.2):
    if channel == "exec":
        permission = "verified_isolated_worktree_write"
        evidence = "verified_isolated_write"
    else:
        permission = "readonly_zero_shell_zero_write"
        evidence = "verified_readonly_invocation"
    return {
        "profile_id": profile,
        "runtime_id": "runtime-anon",
        "model_id": model,
        "permission_set_id": permission,
        "origin_family": family,
        "backend_pool_id": pool,
        "tier": tier,
        "evidence_tier": evidence,
        "handshake_passed": True,
        "available": True,
        "quota_exhausted": False,
        "expires_at": 9999,
        "credit_multiplier": cost,
        "supported_efforts": ["high"],
    }


def _work(profile, *, model, pool, family, tier="tier_e1", cost=0.2):
    return _candidate(
        profile, family, model=model, pool=pool, tier=tier,
        channel="exec", cost=cost,
    )


def _audit(profile, *, model, pool, family, tier="tier_s1", cost=0.2):
    return _candidate(
        profile, family, model=model, pool=pool, tier=tier,
        channel="audit", cost=cost,
    )


def _skip_reasons(diagnostics, preferred, selected_profiles):
    effective = {
        "pool_preferred_models": preferred,
        "declared_by": "owner",
    }
    audit = audit_preferred_roster_skips(
        diagnostics, effective, selected_profiles=selected_profiles,
    )
    return {
        (row["pool"], row["model"]): row["reasons"]
        for row in audit["skipped_preferred_models"]
    }


def _production_diagnostics(allocator_diag, skipped=None):
    body = {"skipped": skipped} if skipped is not None else {}
    return _build_selection_diagnostics(
        body, allocator_diag, (), (), None,
    )


def _audit_low_allocation(skipped=None):
    candidates = [
        _work("exec-ok", model="model-exec", pool="pool-a", family="fam-exec"),
        _audit("audit-low", model="model-audit", pool="pool-a",
               family="fam-audit-low", tier="tier_e1"),
        _audit("audit-ok", model="model-audit-ok", pool="pool-b",
               family="fam-audit-ok", tier="tier_s1"),
    ]
    result = allocate_diverse_topology(
        candidates,
        exec_roles=("EXEC-E1",),
        audit_roles=("REVIEW-1",),
        audit_role_min_rank={"REVIEW-1": 2},
        now_ts=1000,
    )
    return result, _production_diagnostics(
        result["selection_diagnostics"], skipped=skipped)


class TraitAndVerificationTelemetryProjectionTests(unittest.TestCase):
    """AC-P0-05: real JSONL top-level projection and consumer regression."""

    def test_verification_ok_tri_state_roundtrip_omits_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorded = {}
            for index, (label, value) in enumerate(
                    (("true", True), ("false", False), ("none", None))):
                rec = record_dispatch_telemetry(
                    root, pool="pool-a", model="model-audit", role="EXEC-E2",
                    ok=True, dispatch_id=f"tri-{label}", attempt_index=1,
                    now_ts=1000 + index,
                    scheduling_decision={"invocation_ok": True},
                    verification_ok=value,
                )
                recorded[label] = rec
                if value is None:
                    self.assertNotIn("verification_ok", rec)
                    self.assertNotIn("verification_ok", rec["scheduling_decision"])
                else:
                    self.assertIs(rec["verification_ok"], value)
                    self.assertIs(rec["scheduling_decision"]["verification_ok"], value)
            path = resolve_dispatch_telemetry_path(root)
            rows = {row["dispatch_id"]: row for row in _read_jsonl(path)}
            for label, value in (("true", True), ("false", False), ("none", None)):
                row = rows[f"tri-{label}"]
                if value is None:
                    self.assertNotIn("verification_ok", row)
                    self.assertNotIn("verification_ok", row["scheduling_decision"])
                else:
                    self.assertIs(row["verification_ok"], value)
                    self.assertIs(row["scheduling_decision"]["verification_ok"], value)
            loaded, corrupt = load_dispatch_telemetry(root, now_ts=2000)
            self.assertEqual(corrupt, 0)
            by_id = {row["dispatch_id"]: row for row in loaded}
            self.assertNotIn("verification_ok", by_id["tri-none"])
            self.assertIs(by_id["tri-true"]["verification_ok"], True)
            self.assertIs(by_id["tri-false"]["verification_ok"], False)

    def test_non_bool_verification_ok_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, bad in enumerate((1, 0, "true", [])):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(
                            ValueError, "verification_ok must be a bool"):
                        record_dispatch_telemetry(
                            root, pool="pool-a", model="model-audit",
                            role="EXEC-E2", ok=True, dispatch_id=f"bad-{index}",
                            now_ts=1000, verification_ok=bad,
                        )

    def test_explicit_top_level_overrides_nested_without_mutating_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decision = {
                "task_trait": "trait-nested",
                "verification_ok": True,
                "invocation_ok": True,
                "reason": "keep-me",
            }
            before = copy.deepcopy(decision)
            rec = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=True, dispatch_id="override-1", attempt_index=1, now_ts=1000,
                scheduling_decision=decision, task_trait=" trait-explicit ",
                verification_ok=False,
            )
            self.assertEqual(decision, before)
            self.assertEqual(rec["task_trait"], "trait-explicit")
            self.assertIs(rec["verification_ok"], False)
            self.assertEqual(rec["scheduling_decision"]["task_trait"], "trait-explicit")
            self.assertIs(rec["scheduling_decision"]["verification_ok"], False)
            self.assertEqual(rec["scheduling_decision"]["reason"], "keep-me")
            second_decision = {"verification_ok": False}
            second_before = copy.deepcopy(second_decision)
            second = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=True, dispatch_id="override-2", attempt_index=1, now_ts=1001,
                scheduling_decision=second_decision, verification_ok=True,
            )
            self.assertEqual(second_decision, second_before)
            self.assertIs(second["verification_ok"], True)
            self.assertIs(second["scheduling_decision"]["verification_ok"], True)
            rows = {row["dispatch_id"]: row
                    for row in _read_jsonl(resolve_dispatch_telemetry_path(root))}
            stored = rows["override-1"]
            self.assertEqual(stored["task_trait"], "trait-explicit")
            self.assertIs(stored["verification_ok"], False)
            self.assertEqual(
                stored["scheduling_decision"]["task_trait"], "trait-explicit")
            self.assertIs(stored["scheduling_decision"]["verification_ok"], False)
            self.assertEqual(stored["scheduling_decision"]["reason"], "keep-me")

    def test_nested_only_values_project_losslessly_to_top_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=True, dispatch_id="nested-1", attempt_index=1, now_ts=1000,
                scheduling_decision={
                    "task_trait": "trait-nested",
                    "verification_ok": True,
                    "invocation_ok": True,
                },
            )
            self.assertEqual(rec["task_trait"], "trait-nested")
            self.assertIs(rec["verification_ok"], True)
            self.assertEqual(
                rec["scheduling_decision"]["task_trait"], "trait-nested")
            self.assertIs(rec["scheduling_decision"]["verification_ok"], True)
            invalid = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=True, dispatch_id="nested-2", attempt_index=1, now_ts=1001,
                scheduling_decision={"task_trait": "  ", "verification_ok": "yes"},
            )
            self.assertNotIn("task_trait", invalid)
            self.assertNotIn("verification_ok", invalid)
            rows = _read_jsonl(resolve_dispatch_telemetry_path(root))
            self.assertEqual(rows[0]["task_trait"], "trait-nested")
            self.assertIs(rows[0]["verification_ok"], True)

    def test_legacy_nested_only_jsonl_readback_remains_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = resolve_dispatch_telemetry_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            legacy = {
                "schema": "dispatch-telemetry-record/1",
                "ts": 1000,
                "pool": "pool-a",
                "model": "model-exec",
                "role": "EXEC-E2",
                "ok": True,
                "semantic_state": "ok",
                "error_code": None,
                "timed_out": False,
                "duration_ms": 10,
                "credit_multiplier": 0.2,
                "complexity": "simple",
                "initial_role": "EXEC-E2",
                "escalated": False,
                "dispatch_id": "legacy-1",
                "attempt_index": 1,
                "project_id": "proj-legacy",
                "scheduling_decision": {
                    "task_trait": "trait-legacy",
                    "verification_ok": False,
                },
            }
            path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
            records, corrupt = load_dispatch_telemetry(root, now_ts=1000)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(records), 1)
            row = records[0]
            self.assertNotIn("task_trait", row)
            self.assertNotIn("verification_ok", row)
            self.assertEqual(_record_task_trait(row), "trait-legacy")
            self.assertIs(_record_verification(row), False)
            self.assertIs(_record_effective_ok(row), False)

    def test_same_dispatch_id_idempotent_replay_keeps_single_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=True, dispatch_id="dup-1", attempt_index=1, now_ts=1000,
                task_trait="trait-a", verification_ok=True,
            )
            second = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=False, dispatch_id="dup-1", attempt_index=1, now_ts=2000,
                task_trait="trait-b", verification_ok=False,
            )
            self.assertIs(second.get("deduplicated"), True)
            self.assertEqual(second["task_trait"], first["task_trait"])
            self.assertIs(second["verification_ok"], True)
            path = resolve_dispatch_telemetry_path(root)
            self.assertEqual(len(_read_jsonl(path)), 1)
            third = record_dispatch_telemetry(
                root, pool="pool-a", model="model-exec", role="EXEC-E2",
                ok=False, dispatch_id="dup-1", attempt_index=2, now_ts=2001,
                task_trait="trait-b", verification_ok=False,
            )
            self.assertNotIn("deduplicated", third)
            rows = _read_jsonl(path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["attempt_index"], 2)
            self.assertEqual(rows[1]["task_trait"], "trait-b")
            self.assertIs(rows[1]["verification_ok"], False)

    def test_allocator_trait_stats_consumes_readback_jsonl_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = dict(
                project_root=root, pool="pool-a", model="model-exec",
                role="EXEC-E2", project_id="proj-stats",
            )
            record_dispatch_telemetry(
                **shared, ok=True, dispatch_id="s1", attempt_index=1,
                now_ts=1000, task_trait="trait-a", verification_ok=True,
            )
            record_dispatch_telemetry(
                **shared, ok=False, dispatch_id="s2", attempt_index=1,
                now_ts=1001, task_trait="trait-a", verification_ok=False,
            )
            record_dispatch_telemetry(
                **shared, ok=True, dispatch_id="s3", attempt_index=1,
                now_ts=1002, task_trait="trait-a",
                scheduling_decision={"task_trait": "trait-a"},
            )
            record_dispatch_telemetry(
                **shared, ok=True, dispatch_id="s4", attempt_index=1,
                now_ts=1003, task_trait="trait-b", verification_ok=True,
            )
            records, corrupt = load_dispatch_telemetry(root, now_ts=2000)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(records), 4)
            by_id = {row["dispatch_id"]: row for row in records}
            self.assertNotIn("verification_ok", by_id["s3"])
            row = {"backend_pool_id": "pool-a", "model_id": "model-exec"}
            rate, diagnostics, samples = _candidate_trait_stats(
                row, records, "proj-stats", None, task_trait="trait-a",
            )
            self.assertEqual(diagnostics["sample_scope"], "task_trait:trait-a")
            self.assertEqual(diagnostics["sample_count"], 3)
            self.assertEqual(diagnostics["verified_sample_count"], 2)
            self.assertEqual(diagnostics["unverified_sample_count"], 1)
            self.assertEqual(rate, 0.5)
            self.assertEqual(
                [item["passed"] for item in samples], [True, False, True],
            )

    def test_medium_task_routing_without_task_trait_is_unchanged(self) -> None:
        classified = classify_task_complexity("tiny task", trellis_spec_count=5)
        self.assertEqual(classified["complexity"], "medium")
        self.assertEqual(classified["recommended_exec_role"], "EXEC-E2")
        plan = resolve_exec_role_plan("auto", "tiny task", trellis_spec_count=5)
        self.assertEqual(plan["mode"], "auto")
        self.assertEqual(plan["initial_roles"], ["EXEC-E2"])
        with tempfile.TemporaryDirectory() as tmp:
            rec = record_dispatch_telemetry(
                Path(tmp), pool="pool-a", model="model-exec",
                role=plan["initial_roles"][0], ok=True, dispatch_id="medium-1",
                now_ts=1000, complexity=classified["complexity"],
            )
            self.assertNotIn("task_trait", rec)
            self.assertNotIn("verification_ok", rec)


class ExecAuditChannelIsolationTests(unittest.TestCase):
    """AC-P0-06: production merged diagnostics -> roster audit counterexamples."""

    def test_channel_helper_recognizes_roles_and_unknown_markers(self) -> None:
        self.assertEqual(_selected_profile_channels([{"role": " exec-e1 "}]), {"exec"})
        self.assertEqual(_selected_profile_channels([{"seat": "EXEC-E3"}]), {"exec"})
        self.assertEqual(
            _selected_profile_channels([{"assigned_role": "Review-1"}]), {"audit"})
        for role in ("SUP-1", "ADVISORY-1", "PLAN", "review"):
            with self.subTest(role=role):
                self.assertEqual(
                    _selected_profile_channels([{"role": role}]), {"audit"})
        self.assertEqual(_selected_profile_channels([]), set())
        self.assertEqual(
            _selected_profile_channels([{"role": "CUSTOM-1"}]), {"unknown"})
        state = _collect_diagnostics(
            {"filtered_out": []}, {}, [{"role": "EXEC-E1"}])
        self.assertEqual(state["selected_channels"], {"exec"})
        self.assertIs(state["ignore_audit_tier_mismatch"], True)
        for profiles in (
            [], [{"role": "REVIEW-1"}],
            [{"role": "EXEC-E1"}, {"role": "REVIEW-1"}],
            [{"role": "CUSTOM-1"}],
            [{"role": "EXEC-E1"}, {"role": "CUSTOM-1"}],
        ):
            with self.subTest(profiles=profiles):
                other = _collect_diagnostics(
                    {"filtered_out": []}, {}, profiles)
                self.assertNotEqual(other["selected_channels"], {"exec"})
                self.assertIs(other["ignore_audit_tier_mismatch"], False)

    def test_case1_same_pool_same_model_write_skip_and_audit_tier_mismatch(self) -> None:
        selected = [
            {"role": "EXEC-E1", "pool": "pool-a", "model": "model-exec"},
        ]
        for raw_reason, expected in (
            ("probe_budget_deferred", "probe_budget_deferred"),
            ("not_retested:stale", "unprobed_or_expired"),
        ):
            with self.subTest(raw_reason=raw_reason):
                skipped = {
                    "probe_or_evidence": [{
                        "pool": "pool-a",
                        "model_id": "model-audit",
                        "family": "fam-audit-low",
                        "tier": "tier_e1",
                        "reason": raw_reason,
                    }],
                }
                _result, diagnostics = _audit_low_allocation(skipped=skipped)
                rows = [
                    row for row in diagnostics["filtered_out"]
                    if row["pool"] == "pool-a"
                    and row["model_id"] == "model-audit"
                ]
                self.assertEqual(len(rows), 2)
                write_rows = [row for row in rows if "channel" not in row]
                audit_rows = [
                    row for row in rows if row.get("channel") == "audit"
                ]
                self.assertEqual(len(write_rows), 1)
                self.assertEqual(len(audit_rows), 1)
                self.assertEqual(write_rows[0]["reasons"], [expected])
                self.assertEqual(audit_rows[0]["reasons"], ["tier_mismatch"])
                reasons = _skip_reasons(
                    diagnostics, {"pool-a": ["model-audit"]}, selected)
                self.assertEqual(
                    reasons[("pool-a", "model-audit")], [expected])
                self.assertNotIn(
                    "tier_mismatch", reasons[("pool-a", "model-audit")])

    def test_case2_same_pool_audit_tier_mismatch_filtered_for_pure_exec(self) -> None:
        result, diagnostics = _audit_low_allocation()
        filtered = diagnostics["filtered_out"]
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["pool"], "pool-a")
        self.assertEqual(filtered[0]["model_id"], "model-audit")
        self.assertEqual(filtered[0]["channel"], "audit")
        self.assertEqual(filtered[0]["reasons"], ["tier_mismatch"])
        self.assertEqual(
            result["exec_assignments"]["EXEC-E1"]["model_id"], "model-exec")
        selected = [{"role": "EXEC-E1", "pool": "pool-a", "model": "model-exec"}]
        direct = _skip_reasons(diagnostics, {"pool-a": ["model-audit"]}, selected)
        self.assertEqual(direct[("pool-a", "model-audit")], [])

    def test_case3_real_exec_tier_mismatch_is_preserved(self) -> None:
        candidates = [
            _work("exec-ok", model="model-exec", pool="pool-a", family="fam-exec"),
            _work("exec-low", model="model-low", pool="pool-b",
                  family="fam-low", tier="tier_e3"),
        ]
        result = allocate_diverse_topology(
            candidates, exec_roles=("EXEC-E1",), audit_roles=(), now_ts=1000,
        )
        diagnostics = _production_diagnostics(result["selection_diagnostics"])
        filtered = {
            (row["pool"], row["model_id"]): row
            for row in diagnostics["filtered_out"]
        }
        self.assertEqual(filtered[("pool-b", "model-low")]["channel"], "exec")
        self.assertEqual(
            filtered[("pool-b", "model-low")]["reasons"], ["tier_mismatch"])
        reasons = _skip_reasons(
            diagnostics, {"pool-b": ["model-low"]},
            [{"role": "EXEC-E1", "pool": "pool-a", "model": "model-exec"}],
        )
        self.assertEqual(reasons[("pool-b", "model-low")], ["tier_mismatch"])

    def test_case4_pure_audit_dispatch_preserves_tier_mismatch(self) -> None:
        _result, diagnostics = _audit_low_allocation()
        selected = [{"role": "REVIEW-1", "pool": "pool-b", "model": "model-audit-ok"}]
        reasons = _skip_reasons(
            diagnostics, {"pool-a": ["model-audit"]}, selected)
        self.assertEqual(reasons[("pool-a", "model-audit")], ["tier_mismatch"])

    def test_case5_mixed_exec_audit_dispatch_preserves_tier_mismatch(self) -> None:
        _result, diagnostics = _audit_low_allocation()
        selected = [
            {"role": "EXEC-E1", "pool": "pool-a", "model": "model-exec"},
            {"role": "REVIEW-1", "pool": "pool-b", "model": "model-audit-ok"},
        ]
        reasons = _skip_reasons(
            diagnostics, {"pool-a": ["model-audit"]}, selected)
        self.assertEqual(reasons[("pool-a", "model-audit")], ["tier_mismatch"])

    def test_case6_historical_empty_and_unknown_selection_preserve_reason(self) -> None:
        historical_input = {
            "filtered_out": [{
                "pool": "pool-a",
                "model_id": "model-legacy",
                "family": "fam-legacy",
                "tier": "tier_e1",
                "reasons": ["tier_mismatch"],
            }],
        }
        historical = _production_diagnostics(historical_input)
        self.assertEqual(len(historical["filtered_out"]), 1)
        self.assertNotIn("channel", historical["filtered_out"][0])
        self.assertEqual(
            historical["filtered_out"][0]["reasons"], ["tier_mismatch"])
        self.assertEqual(
            _skip_reasons(
                historical, {"pool-a": ["model-legacy"]},
                [{"role": "EXEC-E1"}]),
            {("pool-a", "model-legacy"): ["tier_mismatch"]},
        )
        self.assertEqual(
            _skip_reasons(
                {"filtered_candidates": historical["filtered_out"]},
                {"pool-a": ["model-legacy"]}, [{"role": "EXEC-E1"}]),
            {("pool-a", "model-legacy"): ["tier_mismatch"]},
        )
        _result, diagnostics = _audit_low_allocation()
        for profiles in (
            [],
            [{"role": "CUSTOM-1"}],
            [{"role": "EXEC-E1"}, {"role": "CUSTOM-1"}],
        ):
            with self.subTest(profiles=profiles):
                reasons = _skip_reasons(
                    diagnostics, {"pool-a": ["model-audit"]}, profiles)
                self.assertEqual(
                    reasons[("pool-a", "model-audit")], ["tier_mismatch"])

    def test_case7_cross_pool_same_model_isolated_by_pool_and_model(self) -> None:
        candidates = [
            _work("exec-ok", model="model-exec", pool="pool-c", family="fam-exec"),
            _work("exec-low-shared", model="shared-m", pool="pool-b",
                  family="fam-b", tier="tier_e3"),
            _audit("audit-low-shared", model="shared-m", pool="pool-a",
                   family="fam-a", tier="tier_e1"),
            _audit("audit-ok", model="model-audit-ok", pool="pool-d",
                   family="fam-audit-ok", tier="tier_s1"),
        ]
        result = allocate_diverse_topology(
            candidates,
            exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1",),
            audit_role_min_rank={"REVIEW-1": 2},
            now_ts=1000,
        )
        diagnostics = _production_diagnostics(result["selection_diagnostics"])
        channels = {
            (row["pool"], row["model_id"]): row.get("channel")
            for row in diagnostics["filtered_out"]
        }
        self.assertEqual(channels[("pool-a", "shared-m")], "audit")
        self.assertEqual(channels[("pool-b", "shared-m")], "exec")
        reasons = _skip_reasons(
            diagnostics,
            {"pool-a": ["shared-m"], "pool-b": ["shared-m"]},
            [{"role": "EXEC-E1", "pool": "pool-c", "model": "model-exec"}],
        )
        self.assertEqual(reasons[("pool-a", "shared-m")], [])
        self.assertEqual(reasons[("pool-b", "shared-m")], ["tier_mismatch"])


if __name__ == "__main__":
    unittest.main()
