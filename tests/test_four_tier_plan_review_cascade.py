"""Slice 3A-1A tests: 4-tier risk-cascaded plan review governance (AC-1 through AC-4)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli.cli_plan_review_commands import execute_plan_review_subcommand, register_plan_review_subcommand
from synodx.interfaces.cli.dispatch_working_tree_scope import (
    resolve_expected_plan_review_policy,
    resolve_manifest_write_set,
    verify_ordinary_dispatch_plan_approval,
)
from synodx.interfaces.governance.gate_plan_and_policy import _check_plan_approval_receipt_impl
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.interfaces.remote.desktop_plan_hook_runner import _verify_frozen_candidate
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path,
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.automated_plan_review_seats import _formal_roles_for_config
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    check_plan_approval_gate,
    finalize_plan_review,
    freeze_plan_candidate,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
    submit_r2_cross_review,
)
from synodx.orchestration.plan_review.plan_review_primitives import resolve_plan_review_scope_and_mode
from synodx.orchestration.sessions.handshake_evidence_verifier import verify_handshake_plan_approval_gate
from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
from synodx.policy.config.layered_config_manager import (
    PROJECT_COOP_CONFIG_SCHEMA,
    apply_config_patch,
    load_effective_config,
)
from synodx.policy.plan_review.plan_review_grounding_and_prompts import build_plan_r1_blind_prompt
from synodx.policy.plan_review.review_scope_cascade_rules import (
    REVIEW_SCOPE_CORE_GATE_PATHS,
    RoutineReviewScopePolicyError,
    inspect_manifest_write_set,
    validate_formal_plan_seats,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
    resolve_effective_review_scope,
    resolve_minimum_required_review_scope,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import (
    PlanCrossReviewCorruptError,
    load_plan_approval_receipt,
    load_plan_review_ledger,
    save_plan_review_ledger,
)
from synodx.telemetry.bootstrap.bootstrap_optimization_engine import propose_l3_evolution
from synodx.telemetry.trace.trace_plan_closure import _trace_append_plan_stage

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40


def _init_git_repo(root: Path) -> str:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _write_project_cfg(root: Path, patch: dict) -> dict:
    cfg_path = root / ".git" / "synodx" / "project-config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": PROJECT_COOP_CONFIG_SCHEMA, "tier_taxonomy_version": 2, **patch}
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return load_effective_config(root)["effective"]


def _r1_sub(seat: str, family: str, *, tier: str = "tier_s2", sha: str = PLAN_SHA, verdict: str = "PASS") -> dict:
    return {
        "seat": seat, "origin_family": family, "actor_id": f"pool:{seat.lower()}",
        "capability_tier": tier, "tier_taxonomy_version": 2,
        "plan_sha256": sha, "verdict": verdict, "findings": [],
    }


def _r2_sub(seat: str, family: str, bundle_sha: str, *, tier: str = "tier_s1", sha: str = PLAN_SHA) -> dict:
    return {
        "seat": seat, "origin_family": family, "actor_id": f"pool:{seat.lower()}",
        "capability_tier": tier, "tier_taxonomy_version": 2,
        "plan_sha256": sha, "r1_bundle_sha256": bundle_sha,
        "verdict": "PASS", "cross_examinations": [], "new_findings": [],
    }


def _approve_plan(
    root: Path, ledger: Path, receipt: Path, *, plan_id: str, write_set: list[str],
    review_scope: str | None, seats: list[str], families: list[str],
    tier: str = "tier_s2", cross_mode: str | None = None, base_commit: str = BASE_COMMIT,
    plan_sha: str = PLAN_SHA, now_ts: int = 1000,
) -> dict:
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=plan_sha, base_commit=base_commit,
        goal_digest="goal", acceptance_criteria=["c1"], required_seats=seats,
        tainted_families=["google-gemini"], write_set=write_set,
        review_scope=review_scope, cross_review_mode=cross_mode,
        project_root=root, now_ts=now_ts,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=now_ts + 1)
    for idx, seat in enumerate(seats):
        submit_r1_review(
            ledger, plan_id=plan_id,
            submission=_r1_sub(seat, families[idx], tier=tier, sha=plan_sha),
            now_ts=now_ts + 2 + idx,
        )
    sealed = seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=now_ts + 10)
    if sealed["r2_triggered"]:
        for idx, seat in enumerate(seats):
            submit_r2_cross_review(
                ledger, plan_id=plan_id,
                submission=_r2_sub(seat, families[idx], sealed["r1_bundle_sha256"], tier=tier, sha=plan_sha),
                now_ts=now_ts + 12 + idx,
            )
    return finalize_plan_review(ledger, plan_id=plan_id, receipt_path=receipt, now_ts=now_ts + 20)


class AC1OptInDefaultsAndDigestTests(unittest.TestCase):
    def test_defaults_and_governance_digest_upgrade_continuity(self) -> None:
        defaults = default_routine_package_review_policy()
        self.assertEqual(defaults["min_formal_seats"], 2)
        self.assertFalse(defaults["milestone_enabled"])
        self.assertEqual(defaults["milestone_max_write_set_files"], 24)
        self.assertEqual(defaults["milestone_min_formal_seats"], 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            eff_legacy = _write_project_cfg(root, {
                "routine_package_review_policy": {
                    "enabled": True, "plan_cross_review_mode": "on_disagreement",
                    "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
                    "max_write_set_files": 6,
                }
            })
            dg_legacy = compute_effective_governance_policy_digest(eff_legacy)
            # Re-serialize expected pre-upgrade payload directly to verify byte-identical digest
            from synodx.policy.config.config_governance_digest import _governance_payload
            payload = _governance_payload(eff_legacy)
            self.assertEqual(
                set(payload["routine_package_review_policy"].keys()),
                {"enabled", "plan_cross_review_mode", "audit_role_min_tiers", "max_write_set_files"},
            )
            eff_optin = _write_project_cfg(root, {
                "routine_package_review_policy": {
                    "max_write_set_files": 6, "min_formal_seats": 1,
                }
            })
            self.assertNotEqual(dg_legacy, compute_effective_governance_policy_digest(eff_optin))

    def test_five_project_matrix_strict_hold_always_and_core_gate_separation(self) -> None:
        ws10 = [f"src/mod_{i}.py" for i in range(10)]
        profiles = [
            ("unconfigured", {}, "major", 2),
            ("strict_hold_2r1s", {"audit_quorum_shortage_strategy": "strict_hold", "routine_package_review_policy": {"min_formal_seats": 1}}, "major", 2),
            ("custom_3r2s", {"quorum_min_reviewers": 3, "quorum_min_supervisors": 2}, "major", 2),
            ("routine_1r_only", {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "routine_package_review_policy": {"min_formal_seats": 1}}, "major", 2),
            ("milestone_opt_in", {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "routine_package_review_policy": {"milestone_enabled": True, "milestone_min_formal_seats": 1}}, "milestone", 1),
        ]
        for label, cfg, exp_scope, exp_seats in profiles:
            res = resolve_minimum_required_review_scope(cfg, ws10)
            self.assertEqual((res["effective_scope"], res["min_formal_seats"]), (exp_scope, exp_seats), label)
        # strict_hold / hold keeps min_formal_seats >= 2 even when routine_1r opted in
        for strat in ("strict_hold", "hold"):
            eff = {"audit_quorum_shortage_strategy": strat, "routine_package_review_policy": {"min_formal_seats": 1, "milestone_enabled": True, "milestone_min_formal_seats": 1}}
            r_rt = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=["src/a.py"])
            r_ms = resolve_effective_review_scope(eff, requested_scope="milestone", raw_write_set=ws10)
            self.assertEqual((r_rt["min_formal_seats"], r_ms["min_formal_seats"]), (2, 2), strat)
        # always mode (policy or explicit caller) keeps routine/milestone + tier_s2 but promotes min_formal_seats >= 2
        eff_non_hold = {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "routine_package_review_policy": {"min_formal_seats": 1, "milestone_enabled": True, "milestone_min_formal_seats": 1}}
        scope_res, eff_mode = resolve_plan_review_scope_and_mode(
            eff_non_hold, review_scope="milestone", explicit_mode="always", raw_write_set=ws10,
        )
        self.assertEqual((scope_res["effective_scope"], eff_mode, scope_res["min_formal_seats"]), ("milestone", "always", 2))
        self.assertEqual(scope_res["effective_audit_role_min_tiers"], {"REVIEW": "tier_s2", "SUP": "tier_s2"})
        # Core-gate separation: REVIEW_SCOPE_CORE_GATE_PATHS covers all CORE_GATE_FILES without mutating it
        self.assertTrue(CORE_GATE_FILES.issubset(REVIEW_SCOPE_CORE_GATE_PATHS))
        self.assertNotIn("synodx/policy/plan_review/review_scope_cascade_rules.py", CORE_GATE_FILES)
        for cg in ("synodx/interfaces/cli/cli.py", "synodx/policy/plan_review/review_scope_cascade_rules.py"):
            esc = resolve_effective_review_scope(eff_non_hold, requested_scope="milestone", raw_write_set=[cg])
            self.assertEqual((esc["effective_scope"], esc["escalation_reason"]), ("major", "touches_core_gate_file"))


class AC2SingleReviewerAndRoleCompositionTests(unittest.TestCase):
    def test_1r_routine_and_milestone_prompts_roles_and_rejections(self) -> None:
        eff_1r = {
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "routine_package_review_policy": {
                "enabled": True, "min_formal_seats": 1,
                "milestone_enabled": True, "milestone_min_formal_seats": 1,
            },
        }
        self.assertEqual(_formal_roles_for_config(eff_1r, None, min_formal_seats=1, effective_scope="routine"), ("REVIEW-1",))
        self.assertEqual(_formal_roles_for_config(eff_1r, None, min_formal_seats=1, effective_scope="milestone"), ("REVIEW-1",))
        p_l1 = build_plan_r1_blind_prompt("# P", seat="REVIEW-1", review_depth="lightweight", single_reviewer=True)
        p_l2 = build_plan_r1_blind_prompt("# P", seat="REVIEW-1", review_depth="deep", single_reviewer=True)
        self.assertIn("L1 lightweight", p_l1)
        self.assertIn("L2 milestone", p_l2)
        for bad in (["SUP-1"], ["AUDITOR-1"], ["ADVISORY-1"]):
            with self.assertRaises(RoutineReviewScopePolicyError):
                validate_formal_plan_seats(bad, min_formal_seats=1)
        for bad_major in (["REVIEW-1", "REVIEW-2"], ["SUP-1", "SUP-2"], ["AUDITOR-1", "AUDITOR-2"]):
            with self.assertRaises(RoutineReviewScopePolicyError) as ctx:
                validate_formal_plan_seats(bad_major, min_formal_seats=2, require_supervisor=True)
            self.assertEqual(ctx.exception.code, "major_requires_reviewer_and_supervisor")

    def test_1r_lifecycle_legacy_mixed_ledger_and_unscoped_major_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            eff = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {
                    "enabled": True, "min_formal_seats": 1,
                    "milestone_enabled": True, "milestone_min_formal_seats": 1,
                },
            })
            ledger = default_plan_review_ledger_path(root)
            rec_1r = root / "rec-1r.json"
            ws10 = [f"src/f{i}.py" for i in range(10)]
            fin = _approve_plan(
                root, ledger, rec_1r, plan_id="plan-ms-1r", write_set=ws10,
                review_scope="milestone", seats=["REVIEW-1"], families=["openai-gpt"],
                tier="tier_s2", base_commit=head,
            )
            self.assertEqual(fin["state"], "approved")
            self.assertEqual(fin["receipt"]["review_scope"], "milestone")
            self.assertEqual(fin["receipt"]["review_depth"], "deep")
            self.assertEqual(fin["receipt"]["min_formal_seats"], 1)
            # Single-reviewer CHANGES_REQUESTED terminates in 1 round without R2
            freeze_plan_candidate(
                ledger, plan_id="plan-rt-cr", plan_sha256=PLAN_SHA, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1"],
                tainted_families=["google-gemini"], write_set=["src/a.py"],
                review_scope="routine", project_root=root, now_ts=1200,
            )
            start_blind_round1(ledger, plan_id="plan-rt-cr", now_ts=1201)
            submit_r1_review(
                ledger, plan_id="plan-rt-cr",
                submission=_r1_sub("REVIEW-1", "openai-gpt", verdict="CHANGES_REQUESTED"),
                now_ts=1202,
            )
            sealed = seal_r1_and_start_r2(ledger, plan_id="plan-rt-cr", now_ts=1203)
            self.assertFalse(sealed["r2_triggered"])
            self.assertEqual(sealed["trigger_reason"], "single_reviewer_r1_complete")
            fin_cr = finalize_plan_review(ledger, plan_id="plan-rt-cr", now_ts=1204)
            self.assertEqual(fin_cr["state"], "changes_requested")
            # New scoped major rejects dual-REVIEW
            with self.assertRaises(PlanCrossReviewEngineError) as ctx:
                freeze_plan_candidate(
                    ledger, plan_id="plan-bad-maj", plan_sha256=PLAN_SHA, base_commit=head,
                    goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "REVIEW-2"],
                    tainted_families=["google-gemini"], write_set=["src/a.py"],
                    review_scope="major", project_root=root, now_ts=1300,
                )
            self.assertEqual(ctx.exception.code, "major_requires_reviewer_and_supervisor")
            # Mixed ledger with pre-upgrade legacy dual-REVIEW major (no review_depth/min_formal_seats) still loads!
            raw = load_plan_review_ledger(ledger)
            raw["plans"]["plan-legacy-maj"] = {
                "plan_id": "plan-legacy-maj", "state": "approved",
                "anchor": {"schema": "semantic-anchor/1", "plan_id": "plan-legacy-maj", "plan_sha256": PLAN_SHA, "base_commit": head, "goal_digest": "g", "acceptance_criteria": ["c1"], "non_goals": [], "write_set": ["src/a.py"]},
                "tainted_families": ["google-gemini"], "required_seats": ["REVIEW-1", "REVIEW-2"],
                "cross_review_mode": "always", "review_scope": "major",
                "r1_bundle_sha256": None,
                "r1_submissions": [_r1_sub("REVIEW-1", "openai-gpt", tier="tier_s1"), _r1_sub("REVIEW-2", "xai-grok", tier="tier_s1")],
                "r2_submissions": [],
            }
            save_plan_review_ledger(ledger, raw)
            self.assertIn("plan-legacy-maj", load_plan_review_ledger(ledger)["plans"])
            # Unscoped (review_scope=None) dual-REVIEW with complete R2 is rejected by major authorization gates!
            rec_unscoped = root / "rec-unscoped.json"
            _approve_plan(
                root, ledger, rec_unscoped, plan_id="plan-unscoped-2r", write_set=["src/a.py"],
                review_scope=None, seats=["REVIEW-1", "REVIEW-2"], families=["openai-gpt", "xai-grok"],
                tier="tier_s1", cross_mode="always", base_commit=head, now_ts=1400,
            )
            l3_res = propose_l3_evolution(
                root, target_paths=["src/a.py"], approval_receipt_path=rec_unscoped,
                ledger_path=ledger, expected_plan_id="plan-unscoped-2r",
                expected_plan_sha256=PLAN_SHA, expected_base_commit=head,
            )
            self.assertFalse(l3_res["allowed"])
            self.assertEqual(l3_res["reason"], "major_requires_reviewer_and_supervisor")
            g_maj = check_plan_approval_gate(
                receipt_path=rec_unscoped, ledger_path=ledger, require_ledger=True,
                expected_review_scope="major", expected_require_r2=True,
                effective_config=eff, project_root=root,
            )
            self.assertFalse(g_maj["ok"])
            self.assertEqual(g_maj["reason"], "major_requires_reviewer_and_supervisor")

    def test_tamper_invariants_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            eff = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"min_formal_seats": 1, "milestone_enabled": True, "milestone_min_formal_seats": 1},
            })
            ledger = default_plan_review_ledger_path(root)
            rec_path = root / "rec.json"
            _approve_plan(
                root, ledger, rec_path, plan_id="plan-t1", write_set=["src/a.py"],
                review_scope="routine", seats=["REVIEW-1"], families=["openai-gpt"],
                tier="tier_s2", base_commit=head,
            )
            good = load_plan_approval_receipt(rec_path)
            # Tamper per-seat family vs ledger (re-signed digest)
            bad_fam = dict(good)
            bad_fam["r1_seats"] = [{**good["r1_seats"][0], "origin_family": "xai-grok"}]
            bad_fam["receipt_digest"] = canonical_digest({k: v for k, v in bad_fam.items() if k != "receipt_digest"})
            # Also update ledger approval_receipt_digest so we specifically hit per-seat parity check
            ld = load_plan_review_ledger(ledger)
            ld["plans"]["plan-t1"]["approval_receipt_digest"] = bad_fam["receipt_digest"]
            save_plan_review_ledger(ledger, ld)
            bad_path = root / "bad-fam.json"
            bad_path.write_text(json.dumps(bad_fam), encoding="utf-8")
            res = check_plan_approval_gate(
                receipt_path=bad_path, ledger_path=ledger, require_ledger=True,
                effective_config=eff, project_root=root,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "plan_receipt_seat_mismatch")
            # Swapped seat REVIEW-2 vs required_seats=["REVIEW-1"] rejected by receipt store validator
            bad_swap = dict(good)
            bad_swap["r1_seats"] = [{**good["r1_seats"][0], "seat": "REVIEW-2"}]
            bad_swap["receipt_digest"] = canonical_digest({k: v for k, v in bad_swap.items() if k != "receipt_digest"})
            swap_path = root / "bad-swap.json"
            swap_path.write_text(json.dumps(bad_swap), encoding="utf-8")
            with self.assertRaises(PlanCrossReviewCorruptError):
                load_plan_approval_receipt(swap_path)


class AC3SubsetCasesTraceMismatchAndGatesTests(unittest.TestCase):
    def _run_trace(self, root: Path, req_dir: Path, manifest: dict) -> tuple[dict | None, list[dict]]:
        spans = [{"span_id": "exec-1", "wp_id": "WP-1", "role": "executor", "status": "ok", "ts_ms": 2000_000}]
        edges: list[dict] = []
        budget = {
            "files_per_dir": {}, "max_files_per_dir": 50, "bytes_read": 0,
            "max_total_bytes": 2_000_000, "max_plan_bytes": 1_000_000,
            "fingerprint": [], "truncated": False, "exhausted": False,
        }
        _trace_append_plan_stage(req_dir, root, manifest, budget, spans, edges)
        plan_span = next((s for s in spans if s.get("stage_id") == "plan" and s.get("source_kind") == "plan_review"), None)
        triggers = [e for e in edges if e.get("relation_type") == "triggers"]
        return plan_span, triggers

    def test_subset_case_a_and_case_b_across_dispatch_trace_hook_and_check_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            eff_a = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"min_formal_seats": 1, "milestone_enabled": True, "milestone_min_formal_seats": 1},
            })
            req_dir = root / "coordination" / "requests" / "r-case"
            req_dir.mkdir(parents=True)
            ledger = req_dir / "plan-review-ledger.json"
            rec_path = req_dir / "plan-approval-receipt.json"
            ws10 = [f"src/m{i}.py" for i in range(10)]
            _approve_plan(
                root, ledger, rec_path, plan_id="plan-ms-10", write_set=ws10,
                review_scope="milestone", seats=["REVIEW-1"], families=["openai-gpt"],
                tier="tier_s2", base_commit=head,
            )
            manifest_1f = {
                "plan_id": "plan-ms-10", "plan_sha256": PLAN_SHA, "base_commit": head,
                "plan_ledger_path": "plan-review-ledger.json",
                "plan_approval_receipt_path": "plan-approval-receipt.json",
                "write_set": ["src/m0.py"],
            }
            # Case A: both routine=1 and milestone=1 -> 1-file subset PASSES dispatch & Trace!
            scope, tiers, req_r2, min_s = resolve_expected_plan_review_policy(eff_a, ["src/m0.py"], project_root=root)
            g_a = check_plan_approval_gate(
                receipt_path=rec_path, ledger_path=ledger, require_ledger=True,
                expected_review_scope=scope, expected_audit_role_min_tiers=tiers,
                expected_require_r2=req_r2, expected_min_formal_seats=min_s,
                expected_write_set=["src/m0.py"], effective_config=eff_a, project_root=root,
            )
            self.assertTrue(g_a["ok"], g_a)
            p_span, trigs = self._run_trace(root, req_dir, manifest_1f)
            self.assertIsNotNone(p_span)
            self.assertEqual(p_span["status"], "ok")
            self.assertEqual(len(trigs), 1)
            # Tightening milestone_min_formal_seats 1 -> 2 rejects subset & Desktop hook & Trace!
            eff_tight = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"min_formal_seats": 1, "milestone_enabled": True, "milestone_min_formal_seats": 2},
            })
            g_tight = check_plan_approval_gate(
                receipt_path=rec_path, ledger_path=ledger, require_ledger=True,
                expected_review_scope=scope, expected_audit_role_min_tiers=tiers,
                expected_require_r2=req_r2, expected_min_formal_seats=1,
                expected_write_set=["src/m0.py"], effective_config=eff_tight, project_root=root,
            )
            self.assertFalse(g_tight["ok"])
            p_span_t, trigs_t = self._run_trace(root, req_dir, manifest_1f)
            self.assertEqual((p_span_t["status"], trigs_t), ("unknown", []))
            # Case B: milestone=1 ONLY while routine=2 -> 1-file subset requires max(2,1)=2 -> REJECTED in dispatch & Trace!
            eff_b = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"min_formal_seats": 2, "milestone_enabled": True, "milestone_min_formal_seats": 1},
            })
            sc_b, tr_b, r2_b, ms_b = resolve_expected_plan_review_policy(eff_b, ["src/m0.py"], project_root=root)
            self.assertEqual(ms_b, 2)
            g_b = check_plan_approval_gate(
                receipt_path=rec_path, ledger_path=ledger, require_ledger=True,
                expected_review_scope=sc_b, expected_audit_role_min_tiers=tr_b,
                expected_require_r2=r2_b, expected_min_formal_seats=ms_b,
                expected_write_set=["src/m0.py"], effective_config=eff_b, project_root=root,
            )
            self.assertFalse(g_b["ok"])
            self.assertEqual(g_b["reason"], "insufficient_required_seats")
            p_span_b, trigs_b = self._run_trace(root, req_dir, manifest_1f)
            self.assertEqual((p_span_b["status"], trigs_b), ("unknown", []))

    def test_manifest_internal_mismatch_parity_between_governance_gate_and_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            eff = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"min_formal_seats": 1},
            })
            req_dir = root / "coordination" / "requests" / "r-mm"
            req_dir.mkdir(parents=True)
            ledger = req_dir / "plan-review-ledger.json"
            rec_path = req_dir / "plan-approval-receipt.json"
            _approve_plan(
                root, ledger, rec_path, plan_id="plan-ab", write_set=["src/a.py", "src/b.py"],
                review_scope="routine", seats=["REVIEW-1"], families=["openai-gpt"],
                tier="tier_s2", base_commit=head,
            )
            base_m = {
                "plan_id": "plan-ab", "plan_sha256": PLAN_SHA, "base_commit": head,
                "plan_ledger_path": "plan-review-ledger.json",
                "plan_approval_receipt_path": "plan-approval-receipt.json",
            }
            # 1) Consistent manifest passes BOTH governance gate & Trace
            ok_m = {**base_m, "write_set": ["src/a.py", "src/b.py"], "work_packages": {"WP-1": {"write_set": ["src/a.py", "src/b.py"]}}, "commits": [{"files": ["src/b.py"]}]}
            v_ok: list[dict] = []
            _check_plan_approval_receipt_impl(ok_m, req_dir, root, head, [], v_ok, require_plan_review=True, effective=eff, hooks=None)
            self.assertEqual(v_ok, [])
            sp_ok, tr_ok = self._run_trace(root, req_dir, ok_m)
            self.assertEqual((sp_ok["status"], len(tr_ok)), ("ok", 1))
            # 2) Work-package mismatch fails BOTH governance gate & Trace
            wp_bad = {**base_m, "write_set": ["src/a.py"], "work_packages": {"WP-1": {"write_set": ["src/a.py", "src/b.py"]}}}
            v_wp: list[dict] = []
            _check_plan_approval_receipt_impl(wp_bad, req_dir, root, head, [], v_wp, require_plan_review=True, effective=eff, hooks=None)
            self.assertTrue(any(v.get("reason") == "manifest_write_set_wp_mismatch" for v in v_wp))
            sp_wp, tr_wp = self._run_trace(root, req_dir, wp_bad)
            self.assertEqual((sp_wp["status"], tr_wp), ("unknown", []))
            # 3) Commit mismatch (even though union [a.py, b.py] is inside frozen plan!) fails BOTH governance gate & Trace
            cm_bad = {**base_m, "write_set": ["src/a.py", "src/b.py"], "work_packages": {"WP-1": {"write_set": ["src/a.py"]}}, "commits": [{"files": ["src/b.py"]}]}
            v_cm: list[dict] = []
            _check_plan_approval_receipt_impl(cm_bad, req_dir, root, head, [], v_cm, require_plan_review=True, effective=eff, hooks=None)
            self.assertTrue(any(v.get("reason") == "manifest_write_set_commit_mismatch" for v in v_cm))
            sp_cm, tr_cm = self._run_trace(root, req_dir, cm_bad)
            self.assertEqual((sp_cm["status"], tr_cm), ("unknown", []))
            # 4) Commit-only manifest preserves declared_ws=None while union_ws=[src/b.py]
            decl, union, reasons = inspect_manifest_write_set({"commits": [{"files": [{"path": "src/b.py"}]}]})
            self.assertEqual((decl, union, reasons), (None, ["src/b.py"], []))

    def test_cross_project_mismatch_sibling_fallback_disabled_and_cli_enum(self) -> None:
        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            root_a, root_b = Path(t1), Path(t2)
            head_a = _init_git_repo(root_a)
            _init_git_repo(root_b)
            _write_project_cfg(root_a, {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "routine_package_review_policy": {"min_formal_seats": 1}})
            _write_project_cfg(root_b, {"audit_quorum_shortage_strategy": "strict_hold"})
            ledger_a = default_plan_review_ledger_path(root_a)
            rec_a = root_a / "rec-a.json"
            _approve_plan(
                root_a, ledger_a, rec_a, plan_id="plan-a", write_set=["src/a.py"],
                review_scope="routine", seats=["REVIEW-1"], families=["openai-gpt"],
                tier="tier_s2", base_commit=head_a,
            )
            # Sibling-ledger fallback disabled for 1R receipt when ledger_path omitted
            sibling = root_a / "plan-cross-review-ledger.json"
            sibling.write_text(ledger_a.read_text(encoding="utf-8"), encoding="utf-8")
            g_no_led = check_plan_approval_gate(receipt_path=rec_a)
            self.assertFalse(g_no_led["ok"])
            self.assertEqual(g_no_led["reason"], "plan_ledger_missing_or_unverifiable")
            # Cross-project check-gate (--project root_b with ledger_a) rejected
            import argparse
            parser = argparse.ArgumentParser()
            register_plan_review_subcommand(parser.add_subparsers(dest="cmd", required=True))
            out_file = root_a / "out.json"
            args = parser.parse_args(["plan-review", "check-gate", "--project", str(root_b), "--receipt", str(rec_a), "--ledger", str(ledger_a), "--output", str(out_file)])
            code = execute_plan_review_subcommand(args)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["reason"], "plan_ledger_project_mismatch")

    def test_cross_project_rejected_in_governance_gates_l3_and_receipt_only_major_sup(self) -> None:
        from synodx.interfaces.governance.gate_plan_and_policy import _check_wp_plan_approval_impl

        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            root_a, root_b = Path(t1), Path(t2)
            head_a = _init_git_repo(root_a)
            _init_git_repo(root_b)
            eff_a = _write_project_cfg(root_a, {"require_plan_review": True})
            eff_b = _write_project_cfg(root_b, {"require_plan_review": True})
            ledger_a = default_plan_review_ledger_path(root_a)
            rec_a = root_a / "rec-maj-a.json"
            _approve_plan(
                root_a, ledger_a, rec_a, plan_id="plan-maj-a", write_set=["src/a.py"],
                review_scope="major", seats=["REVIEW-1", "SUP-1"], families=["openai-gpt", "xai-grok"],
                tier="tier_s1", cross_mode="always", base_commit=head_a,
            )
            # F1: cross-project ledger reuse rejected across governance receipt gate, WP gate, and L3 bootstrap
            req_b = root_b / "req"
            req_b.mkdir()
            manifest_x = {
                "plan_id": "plan-maj-a", "plan_sha256": PLAN_SHA, "base_commit": head_a,
                "plan_ledger_path": str(ledger_a), "plan_approval_receipt_path": str(rec_a),
                "write_set": ["src/a.py"],
            }
            v_rec: list[dict] = []
            _check_plan_approval_receipt_impl(manifest_x, req_b, root_b, head_a, [], v_rec, require_plan_review=True, effective=eff_b, hooks=None)
            self.assertTrue(any(v.get("reason") == "plan_ledger_project_mismatch" for v in v_rec), v_rec)
            v_wp: list[dict] = []
            _check_wp_plan_approval_impl(req_b, root_b, manifest_x, head_a, v_wp, effective=eff_b, hooks=None)
            self.assertTrue(any(v.get("reason") == "plan_ledger_project_mismatch" for v in v_wp), v_wp)
            l3_x = propose_l3_evolution(
                root_b, target_paths=["src/a.py"], approval_receipt_path=rec_a,
                ledger_path=ledger_a, expected_plan_id="plan-maj-a",
                expected_plan_sha256=PLAN_SHA, expected_base_commit=head_a,
            )
            self.assertFalse(l3_x["allowed"])
            self.assertEqual(l3_x["reason"], "plan_ledger_project_mismatch")
            # F2: receipt-only legacy scoped major dual-REVIEW rejected even without ledger!
            rec_only_dir = root_a / "isolated-rec"
            rec_only_dir.mkdir()
            body = {
                "schema": "plan-approval-receipt/1", "plan_id": "plan-leg-maj-2r",
                "plan_sha256": PLAN_SHA, "base_commit": head_a, "status": "approved",
                "open_blocker_ids": [], "cross_review_mode": "always", "review_scope": "major",
                "tainted_families": ["google-gemini"], "required_seats": ["REVIEW-1", "REVIEW-2"],
                "r1_seats": [
                    {"seat": "REVIEW-1", "origin_family": "openai-gpt", "capability_tier": "tier_s1", "tier_taxonomy_version": 2},
                    {"seat": "REVIEW-2", "origin_family": "xai-grok", "capability_tier": "tier_s1", "tier_taxonomy_version": 2},
                ],
                "r2_seats": [
                    {"seat": "REVIEW-1", "origin_family": "openai-gpt", "capability_tier": "tier_s1", "tier_taxonomy_version": 2},
                    {"seat": "REVIEW-2", "origin_family": "xai-grok", "capability_tier": "tier_s1", "tier_taxonomy_version": 2},
                ],
            }
            body["receipt_digest"] = canonical_digest(body)
            rec_only = rec_only_dir / "rec-only.json"
            rec_only.write_text(json.dumps(body), encoding="utf-8")
            g_ro = check_plan_approval_gate(receipt_path=rec_only, effective_config=eff_a, project_root=root_a)
            self.assertFalse(g_ro["ok"])
            self.assertEqual(g_ro["reason"], "major_requires_reviewer_and_supervisor")

    def test_nested_independent_repo_rejected_and_linked_worktree_accepted(self) -> None:
        import argparse
        from synodx.interfaces.governance.gate_plan_and_policy import _check_wp_plan_approval_impl

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_b = base / "repo-b"
            root_b.mkdir()
            _init_git_repo(root_b)
            eff_b = _write_project_cfg(root_b, {"require_plan_review": True})
            nested_a = root_b / "vendor" / "repo-a"
            nested_a.mkdir(parents=True)
            head_a = _init_git_repo(nested_a)
            _write_project_cfg(nested_a, {"require_plan_review": True})
            ledger_a = default_plan_review_ledger_path(nested_a)
            rec_a = nested_a / "rec-nested-a.json"
            _approve_plan(
                nested_a, ledger_a, rec_a, plan_id="plan-nested-a", write_set=["src/a.py"],
                review_scope="major", seats=["REVIEW-1", "SUP-1"], families=["openai-gpt", "xai-grok"],
                tier="tier_s1", cross_mode="always", base_commit=head_a,
            )
            req_b = root_b / "req-b"
            req_b.mkdir()
            manifest_nested = {
                "plan_id": "plan-nested-a", "plan_sha256": PLAN_SHA, "base_commit": head_a,
                "plan_ledger_path": str(ledger_a), "plan_approval_receipt_path": str(rec_a),
                "write_set": ["src/a.py"],
            }
            v_rec: list[dict] = []
            _check_plan_approval_receipt_impl(manifest_nested, req_b, root_b, head_a, [], v_rec, require_plan_review=True, effective=eff_b, hooks=None)
            self.assertTrue(any(v.get("reason") == "plan_ledger_project_mismatch" for v in v_rec), v_rec)
            v_wp: list[dict] = []
            _check_wp_plan_approval_impl(req_b, root_b, manifest_nested, head_a, v_wp, effective=eff_b, hooks=None)
            self.assertTrue(any(v.get("reason") == "plan_ledger_project_mismatch" for v in v_wp), v_wp)
            l3_n = propose_l3_evolution(
                root_b, target_paths=["src/a.py"], approval_receipt_path=rec_a,
                ledger_path=ledger_a, expected_plan_id="plan-nested-a",
                expected_plan_sha256=PLAN_SHA, expected_base_commit=head_a,
            )
            self.assertFalse(l3_n["allowed"])
            self.assertEqual(l3_n["reason"], "plan_ledger_project_mismatch")
            parser = argparse.ArgumentParser()
            register_plan_review_subcommand(parser.add_subparsers(dest="cmd", required=True))
            out_f = root_b / "nested-out.json"
            args = parser.parse_args(["plan-review", "check-gate", "--project", str(root_b), "--receipt", str(rec_a), "--ledger", str(ledger_a), "--output", str(out_f)])
            self.assertEqual(execute_plan_review_subcommand(args), 2)
            self.assertEqual(json.loads(out_f.read_text(encoding="utf-8"))["reason"], "plan_ledger_project_mismatch")
            # Linked worktree of same repo_a shares common runtime dir -> accepted!
            wt_a = base / "repo-a-wt"
            subprocess.run(["git", "worktree", "add", "-b", "wt-branch", str(wt_a)], cwd=nested_a, check=True, capture_output=True)
            g_wt = check_plan_approval_gate(
                receipt_path=rec_a, ledger_path=ledger_a, require_ledger=True,
                expected_review_scope="major", expected_require_r2=True,
                effective_config=load_effective_config(wt_a)["effective"], project_root=wt_a,
            )
            self.assertTrue(g_wt["ok"], g_wt)


class AC4ConcurrencyDisableAndDowngradeTests(unittest.TestCase):
    def test_milestone_disabled_precheck_writes_zero_records_under_both_switches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            ledger = default_plan_review_ledger_path(root)
            _approve_plan(
                root, ledger, root / "prior.json", plan_id="plan-prior", write_set=["src/a.py"],
                review_scope="major", seats=["REVIEW-1", "SUP-1"], families=["openai-gpt", "xai-grok"],
                tier="tier_s1", cross_mode="always", base_commit=head,
            )
            for en, ms_en in ((False, False), (False, True), (True, False)):
                _write_project_cfg(root, {
                    "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                    "routine_package_review_policy": {"enabled": en, "milestone_enabled": ms_en},
                })
                with self.assertRaises(PlanCrossReviewEngineError) as ctx:
                    freeze_plan_candidate(
                        ledger, plan_id=f"plan-ms-{en}-{ms_en}", plan_sha256=PLAN_SHA, base_commit=head,
                        goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                        tainted_families=["google-gemini"], write_set=["src/a.py"],
                        review_scope="milestone", supersedes="plan-prior", project_root=root, now_ts=2000,
                    )
                self.assertEqual(ctx.exception.code, "milestone_policy_disabled")
                ld = load_plan_review_ledger(ledger)
                self.assertEqual(list(ld["plans"].keys()), ["plan-prior"])
                self.assertEqual(ld["plans"]["plan-prior"]["state"], "approved")

    def test_concurrent_freeze_vs_disable_and_inflight_drain_vs_gate_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head = _init_git_repo(root)
            _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"enabled": True, "milestone_enabled": True, "milestone_min_formal_seats": 1},
            })
            ledger = default_plan_review_ledger_path(root)
            # In-flight R1-sealed 1R milestone -> disable policy -> finalize completes historically, gates reject!
            freeze_plan_candidate(
                ledger, plan_id="plan-drain", plan_sha256=PLAN_SHA, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1"],
                tainted_families=["google-gemini"], write_set=[f"src/d{i}.py" for i in range(9)],
                review_scope="milestone", project_root=root, now_ts=3000,
            )
            start_blind_round1(ledger, plan_id="plan-drain", now_ts=3001)
            submit_r1_review(ledger, plan_id="plan-drain", submission=_r1_sub("REVIEW-1", "openai-gpt"), now_ts=3002)
            seal_r1_and_start_r2(ledger, plan_id="plan-drain", now_ts=3003)
            eff_dis = _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"enabled": True, "milestone_enabled": False, "milestone_min_formal_seats": 2},
            })
            rec_drain = root / "rec-drain.json"
            fin = finalize_plan_review(ledger, plan_id="plan-drain", receipt_path=rec_drain, now_ts=3004)
            self.assertEqual(fin["state"], "approved")
            g_dis = check_plan_approval_gate(
                receipt_path=rec_drain, ledger_path=ledger, require_ledger=True,
                effective_config=eff_dis, project_root=root,
            )
            self.assertFalse(g_dis["ok"])
            self.assertEqual(g_dis["reason"], "milestone_receipt_forbidden_for_major")
            # Barrier-synchronized concurrent CLI-style freeze (no expected digests) vs config disable
            _write_project_cfg(root, {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "routine_package_review_policy": {"enabled": True, "milestone_enabled": True, "milestone_min_formal_seats": 1},
            })
            barrier = threading.Barrier(2)
            outcome: dict = {}

            def _do_disable():
                barrier.wait()
                apply_config_patch(
                    root, {"routine_package_review_policy": {"milestone_enabled": False}},
                    target_scope="project", require_cas=False,
                )
                outcome["disabled"] = True

            def _do_freeze():
                barrier.wait()
                try:
                    freeze_plan_candidate(
                        ledger, plan_id="plan-race", plan_sha256=PLAN_SHA, base_commit=head,
                        goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1"],
                        tainted_families=["google-gemini"], write_set=["src/a.py"],
                        review_scope="milestone", project_root=root, now_ts=3100,
                    )
                    outcome["freeze"] = "ok"
                except PlanCrossReviewEngineError as exc:
                    outcome["freeze"] = exc.code

            t1, t2 = threading.Thread(target=_do_disable), threading.Thread(target=_do_freeze)
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertTrue(outcome["disabled"])
            self.assertIn(outcome["freeze"], ("ok", "milestone_policy_disabled"))
            if outcome["freeze"] == "milestone_policy_disabled":
                self.assertNotIn("plan-race", load_plan_review_ledger(ledger)["plans"])

    def test_downgrade_sanitization_and_all_state_ledger_detection(self) -> None:
        legacy_allowed = {"enabled", "plan_cross_review_mode", "audit_role_min_tiers", "max_write_set_files"}
        new_keys = (
            "min_formal_seats", "milestone_enabled", "milestone_max_write_set_files",
            "milestone_min_formal_seats", "allow_working_tree_metric_sync_exemption",
            "routine_plan_review_mode", "routine_code_review_mode",
            "prevent_routine_s1_spillover",
            "l1_tier_policy", "l2_tier_policy", "l1_allow_paid", "l2_allow_paid",
        )
        for cfg in (
            default_routine_package_review_policy(),
            {**default_routine_package_review_policy(), "milestone_enabled": False, "min_formal_seats": 2},
            {**default_routine_package_review_policy(), "allow_working_tree_metric_sync_exemption": True},
            {"enabled": True, "max_write_set_files": 6, "min_formal_seats": 2},
        ):
            sanitized = {k: v for k, v in cfg.items() if k not in new_keys}
            self.assertTrue(set(sanitized.keys()).issubset(legacy_allowed))
            norm = normalize_routine_package_review_policy(sanitized)
            self.assertEqual(norm["min_formal_seats"], 2)
            self.assertFalse(norm["allow_working_tree_metric_sync_exemption"])


if __name__ == "__main__":
    unittest.main()
