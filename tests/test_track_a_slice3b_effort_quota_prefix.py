"""Tests for Track A Slice 3B: 13-key audit policy, honest effort + fingerprint guard, quota origin & prefix identity."""

from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_cmd_receipt_quota as dcrq
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.seat_evidence_and_quota import _candidate_impl
from synodx.orchestration.mobile.mobile_task_executor_render import _expand_argv
from synodx.orchestration.plan_review import automated_plan_review_runner as aprr
from synodx.orchestration.plan_review import automated_plan_review_seats as aprs
from synodx.orchestration.plan_review import plan_review_seat_metadata as prsm
from synodx.orchestration.plan_review.plan_review_seat_metadata import (
    build_automated_review_summary,
    enrich_plan_seat_metadata,
    project_executors_for_plan_effort,
)
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.plan_review.plan_review_grounding_and_prompts import (
    PlanCrossReviewPolicyError,
    build_plan_r1_blind_prompt,
    compute_shared_prefix_sha256,
)
from synodx.policy.routing.selection_policy_evaluator import _digest, validate_selection_policy
from synodx.policy.routing.user_selection_policy import (
    SelectionPolicyError,
    VALID_EFFORT_LEVELS,
    default_audit_capability_policy,
    normalize_audit_capability_policy,
    resolve_honest_audit_effort,
)
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry


class AuditCapabilityPolicyAndEffortTests(unittest.TestCase):
    def test_13_key_policy_validation_and_golden_digest_stability(self) -> None:
        default_pol = default_audit_capability_policy()
        self.assertEqual(len(default_pol), 13)
        self.assertIs(default_pol["allow_unmediated_readonly_overflow"], False)
        self.assertEqual(default_pol["audit_purpose_effort_overrides"], {})
        self.assertEqual(VALID_EFFORT_LEVELS, frozenset({"low", "medium", "high", "xhigh"}))

        base_digest = _digest(validate_selection_policy({}))
        explicit_default_digest = _digest(validate_selection_policy({
            "audit_capability_policy": dict(default_pol),
        }))
        self.assertEqual(base_digest, explicit_default_digest)

        non_default_digest = _digest(validate_selection_policy({
            "audit_capability_policy": {"audit_purpose_effort_overrides": {"plan_review": "high"}},
        }))
        self.assertNotEqual(base_digest, non_default_digest)

        with tempfile.TemporaryDirectory() as tmp:
            eff_base = load_effective_config(Path(tmp))["effective"]
        gov_default = compute_effective_governance_policy_digest(eff_base)
        gov_explicit_default = compute_effective_governance_policy_digest({**eff_base, "audit_capability_policy": dict(default_pol)})
        gov_override = compute_effective_governance_policy_digest({
            **eff_base,
            "audit_capability_policy": {"allow_unmediated_readonly_overflow": True},
        })
        self.assertEqual(gov_default, gov_explicit_default)
        self.assertNotEqual(gov_default, gov_override)

        normalized = normalize_audit_capability_policy({
            "audit_purpose_effort_overrides": {"repo_audit": "xhigh", "plan_review": "high"},
        })
        self.assertEqual(list(normalized["audit_purpose_effort_overrides"].keys()), ["plan_review", "repo_audit"])

        for bad in (
            {"allow_unmediated_readonly_overflow": "yes"},
            {"audit_purpose_effort_overrides": "high"},
            {"audit_purpose_effort_overrides": {"unknown_purpose": "high"}},
            {"audit_purpose_effort_overrides": {"plan_review": "ultra"}},
        ):
            with self.assertRaises(SelectionPolicyError) as ctx:
                normalize_audit_capability_policy(bad)
            self.assertEqual(ctx.exception.code, "audit_capability_policy_invalid")

    def test_resolve_honest_audit_effort_and_slot_fingerprint_guards(self) -> None:
        pol = {"audit_purpose_effort_overrides": {"plan_review": "high"}}
        self.assertEqual(resolve_honest_audit_effort("diff_review", supported_efforts=["high"], audit_policy=pol), (None, "no_purpose_override"))
        self.assertEqual(resolve_honest_audit_effort("plan_review", supported_efforts=[], audit_policy=pol), (None, "model_efforts_undeclared"))
        self.assertEqual(resolve_honest_audit_effort("plan_review", supported_efforts=["low", "medium"], audit_policy=pol), (None, "purpose_override_unsupported_by_model"))
        self.assertEqual(resolve_honest_audit_effort("plan_review", supported_efforts=["medium", "high"], audit_policy=pol), ("high", "purpose_override_applied"))

        seat = {"seat": "REVIEW-1", "pool": "p1", "model": "m1", "supported_efforts": ["high", "xhigh"]}
        no_slot = {"pool": "p1", "model_id": "m1", "mode": "ask", "argv_template": ["cli", "--model", "{model}"], "declared_readonly": True}
        self.assertFalse(aprs.executor_has_effort_slot(no_slot))
        r_no, eff_no, reason_no = aprs.resolve_seat_runnable_effort(no_slot, seat, pol)
        self.assertEqual((eff_no, reason_no), (None, "executor_effort_slot_missing"))
        self.assertNotIn("resolved_effort", r_no)

        with_slot = {**no_slot, "argv_template": ["cli", "--model", "{model}", "--effort", "{effort}"]}
        self.assertTrue(aprs.executor_has_effort_slot(with_slot))
        r_ok, eff_ok, reason_ok = aprs.resolve_seat_runnable_effort(with_slot, seat, pol)
        self.assertEqual((eff_ok, reason_ok), ("high", "purpose_override_applied"))
        self.assertEqual(r_ok["resolved_effort"], "high")
        self.assertEqual(r_ok["frozen_effort"], "high")

        # Fingerprint guard: drifted or missing valid pinned evidence fails closed
        key = ("p1", "m1", "verified_readonly_invocation")
        base_fp = compute_executor_fingerprint(with_slot, mode="ask")
        overridden_fp = compute_executor_fingerprint(r_ok, mode="ask")
        self.assertNotEqual(base_fp, overridden_fp)

        r_drift, eff_drift, reason_drift = aprs.resolve_seat_runnable_effort(
            with_slot, seat, pol, valid_evidence={key: {"executor_fingerprint": base_fp}},
        )
        self.assertEqual((eff_drift, reason_drift), (None, "purpose_override_fingerprint_unverified"))
        self.assertNotIn("resolved_effort", r_drift)

        r_pin, eff_pin, reason_pin = aprs.resolve_seat_runnable_effort(
            with_slot, seat, pol, valid_evidence={key: {"executor_fingerprint": overridden_fp}},
        )
        self.assertEqual((eff_pin, reason_pin), ("high", "purpose_override_applied"))
        self.assertEqual(r_pin["frozen_effort"], "high")


class AssignmentAnchoredQuotaAndTelemetryTests(unittest.TestCase):
    def test_candidate_impl_and_enrich_plan_seat_metadata_anchor_to_scheduler(self) -> None:
        item = {
            "kind": "audit", "pool": "p1", "model": "m1", "runtime_id": "rt1",
            "family": "fam-a", "tier": "tier_s1", "evidence_tier": "verified_readonly_invocation",
            "supported_efforts": ["high"],
        }
        cand = _candidate_impl(
            item, {"expires_at": 9999}, {"quota_exhausted": False, "quota_origin": "matrix_persisted"},
            1.0, "declared",
        )
        self.assertEqual(cand["quota_origin"], "matrix_persisted")
        self.assertEqual(cand["supported_efforts"], ["high"])
        self.assertIs(cand["quota_exhausted"], False)

        selection = {
            "allocation": {
                "audit_assignments": {
                    "REVIEW-1": {"backend_pool_id": "p1", "model_id": "m1", "quota_origin": "matrix_persisted", "quota_exhausted": False},
                },
                "advisory_assignments": [
                    {"role": "ADVISORY-1", "backend_pool_id": "p2", "model_id": "m2", "quota_origin": "declared", "quota_exhausted": False},
                ],
            },
        }
        scanned = [
            {"pool": "p1", "model_id": "m1", "supported_efforts": ["HIGH", "invalid", "xhigh"]},
            {"pool": "p2", "model_id": "m2"},
        ]
        formal = enrich_plan_seat_metadata(
            {"seat": "REVIEW-1", "pool": "p1", "model": "m1", "is_advisory": False},
            scanned_models=scanned, selection=selection,
        )
        self.assertEqual(formal["supported_efforts"], ["high", "xhigh"])
        self.assertEqual(formal["quota_origin"], "matrix_persisted")
        self.assertIs(formal["quota_exhausted"], False)

        advisory = enrich_plan_seat_metadata(
            {"seat": "ADVISORY-1", "pool": "p2", "model": "m2", "is_advisory": True},
            scanned_models=scanned, selection=selection,
        )
        self.assertEqual(advisory["supported_efforts"], [])
        self.assertEqual(advisory["quota_origin"], "declared")
        self.assertIs(advisory["quota_exhausted"], False)

    def test_execute_readonly_plan_seat_records_effort_quota_prefix_and_no_effort_kwarg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executors = [{
                "pool": "p1", "model_id": "m1", "modes": ["ask"], "declared_readonly": True,
                "argv_template": ["cli", "--model", "{model}", "--effort", "{effort}"],
                "non_interactive": {"argv": ["--print"]},
            }]
            seat = {
                "seat": "REVIEW-1", "pool": "p1", "model": "m1", "origin_family": "fam-a",
                "credit_multiplier": 1.0, "supported_efforts": ["high"],
                "quota_origin": "matrix_persisted", "quota_exhausted": False,
            }
            captured_kwargs: dict = {}

            def fake_runner(runnable, prompt, project_root, **kwargs):
                captured_kwargs.update(kwargs)
                captured_kwargs["_runnable"] = dict(runnable)
                return {"ok": True, "exit_code": 0, "reply_text": '{"verdict":"PASS","summary":"ok","findings":[]}', "duration_ms": 42}

            prefix_sha = compute_shared_prefix_sha256("frozen-prefix")
            with mock.patch.object(prsm, "read_valid_evidence", return_value={}):
                out = aprs.execute_readonly_plan_seat(
                    root, seat=seat, executors=executors, prompt="p", evidence_policy={},
                    policy_digest="a" * 64, project_id="synodx", plan_id="plan-3b",
                    round_label="R1", now_ts=1700000000, executor_runner=fake_runner,
                    audit_policy={"audit_purpose_effort_overrides": {"plan_review": "high"}},
                    review_scope="milestone", prefix_cache_sha256=prefix_sha,
                )
            self.assertNotIn("effort", captured_kwargs)
            self.assertEqual(out["effort_resolution_reason"], "purpose_override_fingerprint_unverified")
            self.assertIsNone(out["reasoning_effort"])

            loaded, corrupt = load_dispatch_telemetry(root, window_days=None, now_ts=1700000010)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(loaded), 1)
            row = loaded[0]
            self.assertEqual(row["review_scope"], "milestone")
            self.assertEqual(row["prefix_cache_sha256"], prefix_sha)
            self.assertEqual(row["quota_origin"], "matrix_persisted")
            self.assertIs(row["scheduling_decision"]["quota_exhausted"], False)

    def test_r2_prefix_drift_fails_closed_and_summary_includes_prefix_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            art = root / "art"
            art.mkdir()
            prefix = "shared-utf8-前缀\r\nline-two"
            quorum = {"executors": [], "evidence_policy": {}, "policy_digest": "a" * 64, "effective": {}, "scope_resolution": {}}
            # Missing R1 prompt file must fail closed (never reconstruct silently)
            with self.assertRaises(PlanCrossReviewPolicyError) as missing_err:
                aprr._exec_one_r2_seat(
                    root, seat={"seat": "REVIEW-1", "pool": "p1", "model": "m1"},
                    quorum=quorum, shared_prefix=prefix, plan_id="plan-3b",
                    r1_bundle_sha256="b" * 64, own_r1={"verdict": "PASS", "findings": []},
                    peers=[], artifact_dir=art, project_id="synodx", ts=1700000000, executor_runner=lambda *a, **k: {},
                )
            self.assertEqual(missing_err.exception.code, "plan_review_r1_prompt_missing")

            # LF->CRLF drift on R1 file must fail closed even on Windows
            lf_prefix = "shared-utf8-前缀\nline-two"
            (art / "R1-REVIEW-1-prompt.md").write_bytes(build_plan_r1_blind_prompt(lf_prefix, seat="REVIEW-1").replace("\n", "\r\n").encode("utf-8"))
            with self.assertRaises(PlanCrossReviewPolicyError) as crlf_drift:
                aprr._exec_one_r2_seat(
                    root, seat={"seat": "REVIEW-1", "pool": "p1", "model": "m1"},
                    quorum=quorum, shared_prefix=lf_prefix, plan_id="plan-3b",
                    r1_bundle_sha256="b" * 64, own_r1={"verdict": "PASS", "findings": []},
                    peers=[], artifact_dir=art, project_id="synodx", ts=1700000000, executor_runner=lambda *a, **k: {},
                )
            self.assertEqual(crlf_drift.exception.code, "plan_review_prefix_drift")

            # Exact CRLF R1 bytes match exact CRLF shared_prefix and write raw UTF-8 R2 bytes
            r1_crlf = build_plan_r1_blind_prompt(prefix, seat="REVIEW-1")
            (art / "R1-REVIEW-1-prompt.md").write_bytes(r1_crlf.encode("utf-8"))
            executors = [{
                "pool": "p1", "model_id": "m1", "modes": ["ask"], "declared_readonly": True,
                "argv_template": ["cli", "--model", "{model}"], "non_interactive": {"argv": ["--print"]},
            }]
            quorum_ok = {**quorum, "executors": executors}
            parsed = aprr._exec_one_r2_seat(
                root, seat={"seat": "REVIEW-1", "pool": "p1", "model": "m1", "origin_family": "fam-a"},
                quorum=quorum_ok, shared_prefix=prefix, plan_id="plan-3b",
                r1_bundle_sha256="b" * 64, own_r1={"verdict": "PASS", "findings": []},
                peers=[], artifact_dir=art, project_id="synodx", ts=1700000000,
                executor_runner=lambda *a, **k: {"ok": True, "exit_code": 0, "reply_text": '{"verdict":"PASS","summary":"ok","cross_examinations":[],"retracted_finding_ids":[],"new_findings":[]}', "duration_ms": 5},
            )
            self.assertEqual(parsed["verdict"], "PASS")
            r2_bytes = (art / "R2-REVIEW-1-prompt.md").read_bytes()
            self.assertTrue(r2_bytes.startswith(prefix.encode("utf-8")))

            summary = build_automated_review_summary(
                project_id="synodx", pid="p1", effective_mode="on_disagreement", plan_sha="a" * 64,
                resolved_base="b" * 40, plan_rel="p.md", frozen_file=art / "f.md",
                target_ledger=art / "l.json", target_receipt=art / "r.json", tainted=["google-gemini"],
                priors={}, quorum={"formal_seats": [{"seat": "REVIEW-1", "pool": "p1", "model": "m1", "origin_family": "fam-a", "quota_origin": "matrix_persisted"}], "advisory_seats": []},
                sealed={"r1_bundle_sha256": "c" * 64, "r2_triggered": False},
                r1_subs=[], r2_subs=[], adv_subs=[],
                finalized={"state": "approved", "convergence": {}, "receipt": {"ok": True}},
                prefix_cache_sha256=compute_shared_prefix_sha256(prefix),
                seat_run_metadata={"REVIEW-1": {"reasoning_effort": "high", "effort_resolution_reason": "purpose_override_applied"}},
            )
            self.assertEqual(summary["prefix_cache_sha256"], compute_shared_prefix_sha256(prefix))
            self.assertEqual(summary["formal_seats"][0]["reasoning_effort"], "high")
            self.assertEqual(summary["formal_seats"][0]["quota_origin"], "matrix_persisted")

    def test_end_to_end_effort_override_unified_fingerprint_selection_to_argv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_exec = [{
                "pool": "p1", "model_id": "m1", "modes": ["ask"], "declared_readonly": True,
                "argv_template": ["cli", "--model", "{model}", "--effort", "{effort}"],
                "non_interactive": {"argv": ["--print"]},
            }]
            scanned = [{
                "pool": "p1", "model_id": "m1", "origin_family": "fam-a",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "model_source": "official", "supported_efforts": ["medium", "high"],
            }]
            audit_pol = {"audit_purpose_effort_overrides": {"plan_review": "high"}}
            projected = project_executors_for_plan_effort(raw_exec, scanned_models=scanned, audit_policy=audit_pol)
            expected_fp = compute_executor_fingerprint(projected[0], mode="ask")
            record_evidence(
                root, pool="p1", model="m1", evidence_tier="verified_readonly_invocation",
                now_ts=1700000000, ttl_seconds=3600, executor_fingerprint=expected_fp,
            )
            sel = select_seats(
                root, models=scanned, selection_policy={"audit_capability_policy": audit_pol},
                executors=projected, exec_roles=(), audit_roles=("REVIEW-1",),
                author_families=("google-gemini",), now_ts=1700000010,
                evidence_policy={"ttl_seconds": 3600, "change_driven_reprobe": True},
                quota_evidence={("p1", "m1"): {"quota_exhausted": False, "credit_multiplier": 0.5, "quota_origin": "matrix_persisted"}},
                pool_coverage_probe=False, ondemand_probe=False, probe_budget=0,
                advisory_seats_enabled=False,
            )
            self.assertTrue(sel["ok"])
            assigned = sel["allocation"]["audit_assignments"]["REVIEW-1"]
            self.assertEqual(list(assigned["supported_efforts"]), ["medium", "high"])
            self.assertEqual(assigned["quota_origin"], "matrix_persisted")
            seat = enrich_plan_seat_metadata(
                {"seat": "REVIEW-1", "pool": "p1", "model": "m1", "origin_family": "fam-a", "is_advisory": False},
                scanned_models=scanned, selection=sel,
            )
            rendered_argvs: list[list[str]] = []

            def fake_runner(runnable, prompt, project_root, **kwargs):
                rendered_argvs.append(
                    _expand_argv(runnable, prompt, root / "prompt.md", root / "out.md", project_root)
                )
                return {"ok": True, "exit_code": 0, "reply_text": '{"verdict":"PASS","summary":"ok","findings":[]}', "duration_ms": 11}

            out = aprs.execute_readonly_plan_seat(
                root, seat=seat, executors=projected, prompt="p",
                evidence_policy={"ttl_seconds": 3600, "change_driven_reprobe": True},
                policy_digest="a" * 64, project_id="synodx", plan_id="plan-3b-e2e",
                round_label="R1", now_ts=1700000010, executor_runner=fake_runner,
                audit_policy=audit_pol, review_scope="milestone",
            )
            self.assertEqual(out["effort_resolution_reason"], "purpose_override_applied")
            self.assertEqual(out["reasoning_effort"], "high")
            self.assertIn("--effort", rendered_argvs[0])
            self.assertEqual(rendered_argvs[0][rendered_argvs[0].index("--effort") + 1], "high")

    def test_discover_uses_cache_first_and_resolve_quota_requests_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_probes = {"p1": {"status": "ok", "models": [{"model_id": "m1", "supported_efforts": ["high"]}]}}
            with mock.patch.object(aprs, "probe_all_pools_cache_first", return_value=(fake_probes, "disk_cache")) as mocked:
                models = aprs._discover_models_for_plan_review(root, {})
            self.assertEqual(len(models or ()), 1)
            self.assertEqual(mocked.call_args.kwargs["allow_live_probe"], True)
            self.assertEqual(mocked.call_args.kwargs["allow_stale_fallback"], False)

            args = types.SimpleNamespace(quota_evidence=None)
            with mock.patch.object(dcrq, "load_project_known_quota", return_value={("p1", "m1"): {"quota_exhausted": False, "credit_multiplier": 1.0, "quota_origin": "matrix_persisted"}}) as qmock:
                quota, _info = dcrq._resolve_quota(args, root)
            self.assertEqual(qmock.call_args.kwargs["include_quota_origin"], True)
            self.assertEqual(quota[("p1", "m1")]["quota_origin"], "matrix_persisted")


if __name__ == "__main__":
    unittest.main()
