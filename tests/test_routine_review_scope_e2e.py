"""AC-3 & AC-4 end-to-end tests for routine review scope, CAS replacement, and gate anti-downgrade."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import dispatch_command as dc_mod
from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_core import _dispatch
from synodx.interfaces.cli.dispatch_wave_validation import _validate_task_and_policy
from synodx.interfaces.governance.gate_plan_and_policy import _check_wp_plan_approval_impl
from synodx.interfaces.remote.desktop_plan_hook_runner import _verify_frozen_candidate
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path,
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    check_plan_approval_gate,
    finalize_plan_review,
    freeze_plan_candidate,
    register_r2_replacement_seat,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
    submit_r2_cross_review,
    supersede_plan_review,
)
from synodx.orchestration.sessions.handshake_evidence_verifier import (
    verify_handshake_plan_approval_gate,
)
from synodx.policy.config.layered_config_manager import (
    apply_config_patch,
    compute_effective_governance_policy_digest,
    load_effective_config,
)
from synodx.policy.plan_review.plan_cross_review_policy import (
    PlanCrossReviewPolicyError,
    select_cross_review_seats,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.ledgers.store_plan_cross_review import (
    PlanCrossReviewCorruptError,
    load_plan_review_ledger,
)
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config

_PRIORS = {
    "community": "Google Small CLs + GitHub CODEOWNERS + NIST SP 800-53B",
    "openai": "OpenAI Reasoning Guide",
    "google": "Google Gemini Function Calling",
    "anthropic": "Anthropic Building Effective Agents",
    "deepseek": "DeepSeek API Error Codes",
}
_PLAN_MD = "# Plan\nUpdate src/a.py cleanly.\n"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def _setup_s2_pools(root: Path, *, include_standby: bool = False) -> None:
    rt = root / ".git" / "synodx"
    rt.mkdir(parents=True, exist_ok=True)
    pools = [
        ("pool-oai", "m-oai-s2", "openai-gpt", "tier_s2"),
        ("pool-xai", "m-xai-s2", "xai-grok", "tier_s2"),
    ]
    if include_standby:
        pools.append(("pool-ds", "m-ds-s2", "deepseek", "tier_s2"))
    from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
    from synodx.storage.ledgers.store_project_capability_matrix import save_synced_project_matrix

    executors = [
        {
            "pool": p, "model_id": m, "modes": ["ask"], "declared_readonly": True,
            "argv_template": [sys.executable, "-c", "print('ok')"], "stdin_mode": "none",
            "capability_boundary": {"tool_access": "readonly_repo"},
        }
        for p, m, _, _ in pools
    ]
    (rt / "turn-executors.json").write_text(json.dumps({"executors": executors}), encoding="utf-8")
    models = [
        {
            "pool": p, "model_id": m, "origin_family": fam, "capability_tier": tier,
            "tier_taxonomy_version": 2, "probe_status": "ok", "available": True,
            "quota_known": True, "quota_remaining_ratio": 0.9, "quota_exhausted": False,
            "credit_multiplier": 0.5,
        }
        for p, m, fam, tier in pools
    ]
    (rt / "discovered-models.json").write_text(
        json.dumps({"tier_taxonomy_version": 2, "models": models}), encoding="utf-8"
    )
    save_synced_project_matrix(
        root, project_id="demo", config_digest="a" * 64,
        pools={p: {"pool": p, "enabled": True} for p, _, _, _ in pools},
        models={
            f"{p}:{m}": {
                "pool": p, "model_id": m, "origin_family": fam, "capability_tier": tier,
                "tier_taxonomy_version": 2, "quota_exhausted": False,
                "quota_updated_at": 1000, "credit_multiplier": 0.5,
            }
            for p, m, fam, tier in pools
        },
        now_ts=1000,
    )
    for ex, (p, m, _, _) in zip(executors, pools):
        record_evidence(
            root, pool=p, model=m, evidence_tier="verified_readonly_invocation",
            verified_tool_access="readonly_repo",
            executor_fingerprint=compute_executor_fingerprint(ex, mode="ask"),
            now_ts=1000, ttl_seconds=999999,
        )


def _pass_r1_reply(_runnable, _prompt, _root, **_kw) -> dict:
    return {
        "ok": True,
        "status": "ok",
        "exit_code": 0,
        "reply_text": json.dumps({"verdict": "PASS", "summary": "ok", "findings": []}),
        "duration_ms": 10,
    }


class RoutineReviewScopeE2ETests(unittest.TestCase):
    def test_ac3_automated_routine_s2_r1_pass_handshake_desktop_and_major_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head = _init_repo(root)
            write_active_test_config(root, {
                "project_id": "demo",
                "require_plan_review": True,
                "plan_cross_review_mode": "always",
                "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": False,
                "protected_paths": ["AGENTS.md"],
            })
            _setup_s2_pools(root)
            g_cfg = root / "g.json"
            res = run_automated_plan_cross_review(
                root, author_family="google-gemini", plan_markdown=_PLAN_MD,
                plan_id="p-routine-ok", write_set=["src/a.py"], external_priors=_PRIORS,
                review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
                now_ts=2000, global_config_path=g_cfg,
                executor_runner=_pass_r1_reply,
            )
            self.assertTrue(res["approved"], res)
            self.assertEqual(res["rounds_executed"], 1)
            self.assertEqual(res["review_scope"], "routine")
            ledger = load_plan_review_ledger(res["ledger_path"])
            plan_rec = ledger["plans"]["p-routine-ok"]
            self.assertEqual(plan_rec["review_scope"], "routine")
            self.assertEqual(plan_rec["r1_submissions"][0]["capability_tier"], "tier_s2")
            self.assertEqual(plan_rec["r1_submissions"][0]["tier_taxonomy_version"], 2)

            # Handshake wp_delegation AND Desktop hook both accept 1-round routine approval!
            eff = load_effective_config(root, global_config_path=g_cfg)["effective"]
            hs_res = verify_handshake_plan_approval_gate(
                root, eff, kind="wp_delegation", base_rev=head,
                tainted_families=["google-gemini"], requested_write_set=["src/a.py"],
                plan_approval_receipt_path=res["approval_receipt_path"],
            )
            self.assertEqual(hs_res["plan_id"], "p-routine-ok")
            self.assertIsNotNone(_verify_frozen_candidate(root, "p-routine-ok", plan_rec, eff))

            # Explicit major AND escalated routine (AGENTS.md) both reject S2-only pool
            with self.assertRaises(PlanCrossReviewEngineError) as maj_err:
                run_automated_plan_cross_review(
                    root, author_family="google-gemini", plan_markdown=_PLAN_MD,
                    plan_id="p-major-fail", write_set=["src/a.py"], external_priors=_PRIORS,
                    review_scope="major", audit_roles=["REVIEW-1", "SUP-1"],
                    now_ts=2001, global_config_path=g_cfg,
                    executor_runner=_pass_r1_reply,
                )
            self.assertEqual(maj_err.exception.code, "insufficient_cross_family_plan_review_pool")

            with self.assertRaises(PlanCrossReviewEngineError) as esc_err:
                run_automated_plan_cross_review(
                    root, author_family="google-gemini", plan_markdown=_PLAN_MD,
                    plan_id="p-esc-fail", write_set=["AGENTS.md"], external_priors=_PRIORS,
                    review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
                    now_ts=2002, global_config_path=g_cfg,
                    executor_runner=_pass_r1_reply,
                )
            self.assertEqual(esc_err.exception.code, "insufficient_cross_family_plan_review_pool")

    def test_ac3_automated_r2_disagreement_replacement_and_no_standby_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            _init_repo(root)
            write_active_test_config(root, {
                "project_id": "demo", "require_plan_review": True,
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": False,
            })
            _setup_s2_pools(root, include_standby=True)
            g_cfg = root / "g.json"
            r1_models: list[str] = []
            import threading
            lock = threading.Lock()

            def _flaky_r2_runner(runnable, prompt, _root, **_kw) -> dict:
                model = runnable["model_id"]
                is_r2 = "Round 2" in prompt or "r1_bundle_sha256" in prompt
                with lock:
                    if not is_r2:
                        if model not in r1_models:
                            r1_models.append(model)
                        is_first = r1_models[0] == model
                    else:
                        is_first = bool(r1_models) and r1_models[0] == model
                        is_second = len(r1_models) > 1 and r1_models[1] == model
                if not is_r2:
                    if is_first:
                        return {"ok": True, "status": "ok", "exit_code": 0, "duration_ms": 5, "reply_text": json.dumps({
                            "verdict": "CHANGES_REQUESTED", "summary": "minor concern",
                            "findings": [{"finding_id": "F-1", "severity": "Major", "category": "architecture",
                                          "claim": "c", "evidence": "e", "suggested_fix": "s"}],
                        })}
                    return _pass_r1_reply(runnable, prompt, _root)
                if is_second:
                    return {"ok": False, "status": "failed", "exit_code": 1, "reply_text": "",
                            "error_code": "simulated_r2_crash", "duration_ms": 5}
                if is_first:
                    return {"ok": True, "status": "ok", "exit_code": 0, "duration_ms": 5, "reply_text": json.dumps({
                        "verdict": "PASS", "summary": "retracted", "cross_examinations": [],
                        "retracted_finding_ids": ["F-1"], "new_findings": [],
                    })}
                return {"ok": True, "status": "ok", "exit_code": 0, "duration_ms": 5, "reply_text": json.dumps({
                    "verdict": "PASS", "summary": "standby clear",
                    "cross_examinations": [{"finding_ref": "F-1", "stance": "challenge", "rationale": "ok"}],
                    "retracted_finding_ids": [], "new_findings": [],
                })}

            res = run_automated_plan_cross_review(
                root, author_family="google-gemini", plan_markdown=_PLAN_MD,
                plan_id="p-r2-rep", write_set=["src/a.py"], external_priors=_PRIORS,
                review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
                now_ts=3000, global_config_path=g_cfg,
                executor_runner=_flaky_r2_runner,
            )
            self.assertTrue(res["approved"], res)
            self.assertEqual(res["rounds_executed"], 2)
            rec = load_plan_review_ledger(res["ledger_path"])["plans"]["p-r2-rep"]
            replaced_entries = [v for v in rec["r2_seat_roster"].values() if v.get("replacement")]
            self.assertEqual(len(replaced_entries), 1, rec["r2_seat_roster"])
            rep_roster = replaced_entries[0]
            self.assertEqual(rep_roster["capability_tier"], "tier_s2")
            self.assertEqual(rep_roster["tier_taxonomy_version"], 2)
            self.assertTrue(rep_roster["actor_id"] and rep_roster["actor_id"].split(":")[1] not in r1_models)

            # Without standby candidate, R2 crash fails closed with NO approval receipt
            r1_models.clear()
            _setup_s2_pools(root, include_standby=False)
            rec_out = root / ".git" / "synodx" / "plan-reviews" / "p-r2-nostandby" / "plan-approval-receipt.json"
            with self.assertRaises(PlanCrossReviewEngineError) as no_sb:
                run_automated_plan_cross_review(
                    root, author_family="google-gemini", plan_markdown=_PLAN_MD,
                    plan_id="p-r2-nostandby", write_set=["src/a.py"], external_priors=_PRIORS,
                    review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
                    now_ts=3001, global_config_path=g_cfg,
                    receipt_output=rec_out, executor_runner=_flaky_r2_runner,
                )
            self.assertEqual(no_sb.exception.code, "cross_review_seat_replacement_unavailable")
            self.assertFalse(rec_out.exists())

            # B3 Scheduler path: disabled standby pool is NEVER selected for R2 replacement
            from synodx.orchestration.plan_review.automated_plan_review_seats import (
                allocate_plan_review_quorum,
                select_r2_replacement_candidate,
            )
            apply_config_patch(
                root, {"pool_gates": {"pool-ds": {"enabled": False}}},
                target_scope="project", require_cas=False, global_config_path=g_cfg,
            )
            _setup_s2_pools(root, include_standby=True)
            quorum_dis = allocate_plan_review_quorum(
                root, tainted_families=["google-gemini"], audit_roles=["REVIEW-1", "SUP-1"],
                now_ts=3002, global_config_path=g_cfg, review_scope="routine", raw_write_set=["src/a.py"],
            )
            occ = {s["origin_family"] for s in quorum_dis["formal_seats"]}
            self.assertIsNone(select_r2_replacement_candidate(
                quorum_dis, failed_seat="SUP-1", occupied_families=occ, tainted_families=["google-gemini"],
            ))

    def test_ac3_mixed_role_tiers_and_v1_negative(self) -> None:
        r1_assigns = [
            {"seat": "REVIEW-1", "origin_family": "fam-a", "capability_tier": "tier_s2", "tier_taxonomy_version": 2},
            {"seat": "SUP-1", "origin_family": "fam-b", "capability_tier": "tier_s1", "tier_taxonomy_version": 2},
        ]
        cands = [{"origin_family": "fam-c", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "actor_id": "p:m-s2"}]
        sel_ok = select_cross_review_seats(
            r1_assigns, cands, tainted_families={"google-gemini"}, unavailable_seats={"REVIEW-1"},
            min_tiers={"REVIEW": "tier_s2", "SUP": "tier_s1"}, min_allowed_tier="tier_s2",
        )
        self.assertEqual(sel_ok["replaced_seats"], ["REVIEW-1"])
        with self.assertRaises(PlanCrossReviewPolicyError):
            select_cross_review_seats(
                r1_assigns, cands, tainted_families={"google-gemini"}, unavailable_seats={"SUP-1"},
                min_tiers={"REVIEW": "tier_s2", "SUP": "tier_s1"}, min_allowed_tier="tier_s2",
            )

    def test_ac3_actor_cas_and_roster_presence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head = _init_repo(root)
            write_active_test_config(root, {
                "project_id": "demo", "protected_paths": [], "tier_taxonomy_version": 2,
                "routine_package_review_policy": {
                    "enabled": True, "plan_cross_review_mode": "on_disagreement",
                    "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s1"},
                    "max_write_set_files": 8,
                },
            })
            g_cfg, ledger = root / "g.json", default_plan_review_ledger_path(root)
            plan_sha = hashlib.sha256(b"plan-v1").hexdigest()
            cands = [{"origin_family": "fam-c", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "actor_id": "p:m-s2"}]
            freeze_plan_candidate(
                ledger, plan_id="p-cas", plan_sha256=plan_sha, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], write_set=["src/a.py"],
                review_scope="routine", now_ts=100, project_root=root, global_config_path=g_cfg,
            )
            start_blind_round1(ledger, plan_id="p-cas", now_ts=101)
            with self.assertRaises(PlanCrossReviewPolicyError):
                submit_r1_review(ledger, plan_id="p-cas", now_ts=102, submission={
                    "seat": "REVIEW-1", "origin_family": "fam-a", "actor_id": "p1:m1",
                    "capability_tier": "tier_s2", "plan_sha256": plan_sha, "verdict": "PASS", "findings": [],
                })
            submit_r1_review(ledger, plan_id="p-cas", now_ts=102, submission={
                "seat": "REVIEW-1", "origin_family": "fam-a", "actor_id": "p1:m1",
                "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "plan_sha256": plan_sha,
                "verdict": "CHANGES_REQUESTED",
                "findings": [{"finding_id": "F1", "severity": "Major", "category": "architecture",
                              "claim": "c", "evidence": "e", "suggested_fix": "s"}],
            })
            submit_r1_review(ledger, plan_id="p-cas", now_ts=103, submission={
                "seat": "SUP-1", "origin_family": "fam-b", "actor_id": "p2:m2",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": plan_sha,
                "verdict": "PASS", "findings": [],
            })
            bundle = seal_r1_and_start_r2(ledger, plan_id="p-cas", now_ts=104)["r1_bundle_sha256"]
            with self.assertRaises(PlanCrossReviewEngineError) as stale_err:
                register_r2_replacement_seat(
                    ledger, "p-cas", failed_seat="REVIEW-1", candidates=cands,
                    expected_actor_id="p1:other", expected_origin_family="fam-a", now_ts=105,
                )
            self.assertEqual(stale_err.exception.code, "r2_seat_roster_stale")
            register_r2_replacement_seat(
                ledger, "p-cas", failed_seat="REVIEW-1", candidates=cands,
                expected_actor_id="p1:m1", expected_origin_family="fam-a", now_ts=105,
            )
            with self.assertRaises(PlanCrossReviewEngineError) as dup_rep:
                register_r2_replacement_seat(
                    ledger, "p-cas", failed_seat="REVIEW-1",
                    candidates=[{"origin_family": "fam-d", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "actor_id": "p:m-d"}],
                    now_ts=106,
                )
            self.assertEqual(dup_rep.exception.code, "r2_seat_already_replaced")
            with self.assertRaises(PlanCrossReviewEngineError) as act_err:
                submit_r2_cross_review(ledger, plan_id="p-cas", now_ts=107, submission={
                    "seat": "REVIEW-1", "origin_family": "fam-c", "actor_id": "p:wrong",
                    "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "replacement": True,
                    "plan_sha256": plan_sha, "r1_bundle_sha256": bundle, "verdict": "PASS",
                    "cross_examinations": [], "new_findings": [],
                })
            self.assertEqual(act_err.exception.code, "r2_roster_actor_mismatch")
            submit_r2_cross_review(ledger, plan_id="p-cas", now_ts=108, submission={
                "seat": "SUP-1", "origin_family": "fam-b", "actor_id": "p2:m2",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "plan_sha256": plan_sha, "r1_bundle_sha256": bundle, "verdict": "PASS",
                "cross_examinations": [{"finding_ref": "F1", "stance": "challenge", "rationale": "ok"}],
                "new_findings": [],
            })
            with self.assertRaises(PlanCrossReviewEngineError) as sub_err:
                register_r2_replacement_seat(
                    ledger, "p-cas", failed_seat="SUP-1",
                    candidates=[{"origin_family": "fam-d", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "actor_id": "p:s1"}],
                    now_ts=109,
                )
            self.assertEqual(sub_err.exception.code, "r2_seat_already_submitted")
            raw_led = json.loads(ledger.read_text(encoding="utf-8"))
            tampered_p = root / "tampered-ledger.json"
            for bad_val in ("__DEL__", None):
                copy_led = json.loads(json.dumps(raw_led))
                if bad_val == "__DEL__":
                    copy_led["plans"]["p-cas"].pop("r2_seat_roster", None)
                else:
                    copy_led["plans"]["p-cas"]["r2_seat_roster"] = None
                tampered_p.write_text(json.dumps(copy_led), encoding="utf-8")
                with self.assertRaises(PlanCrossReviewCorruptError):
                    load_plan_review_ledger(tampered_p)

    def test_ac3_protected_paths_drift_and_legacy_unscoped_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head = _init_repo(root)
            write_active_test_config(root, {"project_id": "demo", "protected_paths": []})
            g_cfg = root / "g.json"
            ledger = default_plan_review_ledger_path(root)
            plan_sha = hashlib.sha256(b"plan-v1").hexdigest()
            from synodx.policy.plan_review.routine_review_scope_policy import compute_review_scope_binding_digest
            eff_before = load_effective_config(root, global_config_path=g_cfg)["effective"]
            dg_before = compute_review_scope_binding_digest(eff_before)
            apply_config_patch(
                root, {"protected_paths": ["src/a.py"]}, target_scope="project",
                require_cas=False, global_config_path=g_cfg,
            )
            with self.assertRaises(PlanCrossReviewEngineError) as drift_err:
                freeze_plan_candidate(
                    ledger, plan_id="p-drift", plan_sha256=plan_sha, base_commit=head,
                    goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                    tainted_families=["google-gemini"], write_set=["src/a.py"],
                    review_scope="routine", expected_scope_binding_digest=dg_before,
                    now_ts=120, project_root=root, global_config_path=g_cfg,
                )
            self.assertEqual(drift_err.exception.code, "plan_policy_digest_drift")
            self.assertNotIn("p-drift", load_plan_review_ledger(ledger)["plans"])

            leg_led = root / "legacy-ledger.json"
            freeze_plan_candidate(
                leg_led, plan_id="p-legacy", plan_sha256=plan_sha, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], cross_review_mode="always", now_ts=10,
            )
            start_blind_round1(leg_led, plan_id="p-legacy", now_ts=11)
            for s, fam in (("REVIEW-1", "fam-a"), ("SUP-1", "fam-b")):
                submit_r1_review(leg_led, plan_id="p-legacy", now_ts=12, submission={
                    "seat": s, "origin_family": fam, "actor_id": f"p:{s}",
                    "capability_tier": "tier_s1", "plan_sha256": plan_sha, "verdict": "PASS", "findings": [],
                })
            leg_bundle = seal_r1_and_start_r2(leg_led, plan_id="p-legacy", now_ts=14)["r1_bundle_sha256"]
            for s, fam in (("REVIEW-1", "fam-a"), ("SUP-1", "fam-b")):
                submit_r2_cross_review(leg_led, plan_id="p-legacy", now_ts=15, submission={
                    "seat": s, "origin_family": fam, "capability_tier": "tier_s1",
                    "plan_sha256": plan_sha, "r1_bundle_sha256": leg_bundle,
                    "verdict": "PASS", "cross_examinations": [], "new_findings": [],
                })
            self.assertEqual(finalize_plan_review(leg_led, plan_id="p-legacy", now_ts=16)["state"], "approved")

    def _make_routine_env(self, root: Path, plan_id: str = "p-rt") -> tuple[str, Path, dict]:
        head = _init_repo(root)
        write_active_test_config(root, {
            "project_id": "demo", "require_plan_review": True,
            "plan_cross_review_mode": "always", "protected_paths": ["AGENTS.md"],
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s", "advisory_seats_enabled": False,
        })
        _setup_s2_pools(root)
        g_cfg = root / "g.json"
        res = run_automated_plan_cross_review(
            root, author_family="google-gemini", plan_markdown=_PLAN_MD,
            plan_id=plan_id, write_set=["src/a.py"], external_priors=_PRIORS,
            review_scope="routine", audit_roles=["REVIEW-1", "SUP-1"],
            now_ts=4000, global_config_path=g_cfg, executor_runner=_pass_r1_reply,
        )
        return head, g_cfg, res

    def _dispatch_args(self, root: Path, g_cfg: Path, task_f: Path, ws_arg, res: dict, now_ts: int) -> argparse.Namespace:
        return argparse.Namespace(
            project_root=root, policy=None, global_config_path=g_cfg, sync_matrix=False,
            task_file=task_f, work_workspace=None, trellis_task=None, wp_id=None, audit_roles=None,
            author_family=[], inline_file=[], write_set=ws_arg,
            plan_approval_receipt=Path(res["approval_receipt_path"]),
            plan_id=res["plan_id"], plan_anchor_digest=res["plan_sha256"],
            working_tree_audit=False, exec_roles="auto", complexity="auto",
            auto_escalate=None, verify_cmd=None, probe_budget="0",
            evidence_ttl_seconds=None, anchor_id=None, now_ts=now_ts,
        )

    def test_ac4_b2_b4_consumers_subset_prompt_ws_and_r2_tightening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head, g_cfg, res = self._make_routine_env(root, "p-rt")
            receipt_p, auth_ledger = Path(res["approval_receipt_path"]), default_plan_review_ledger_path(root)
            eff = load_effective_config(root, global_config_path=g_cfg)["effective"]
            wt = root / "wt1"
            wt.mkdir()
            task_f = wt / "task.md"
            task_f.write_text("# Task\nwrite_set: src/a.py\n", encoding="utf-8")
            stage_meta = {
                "input_digest": hashlib.sha256(task_f.read_bytes()).hexdigest(),
                "policy_digest": compute_effective_governance_policy_digest(eff),
                "worktree_root": str(wt), "write_set": ["src/a.py"], "task_trait": "domain_module",
            }
            w_args = argparse.Namespace(
                task_file=str(task_f), project_root=str(root), work_workspace=str(wt),
                policy=None, global_config_path=g_cfg, write_set=["src/a.py"],
                plan_approval_receipt=str(receipt_p), plan_id="p-rt", plan_anchor_digest=res["plan_sha256"],
            )
            _validate_task_and_policy("s1", stage_meta, w_args, dc_mod)
            for bad_ws in (["src/a.py", "src/b.py"], ["src/b.py"]):
                with self.assertRaisesRegex(ValueError, "plan_approval_failed"):
                    _validate_task_and_policy(
                        "s1", {**stage_meta, "write_set": bad_ws},
                        argparse.Namespace(**{**vars(w_args), "write_set": bad_ws}), dc_mod,
                    )
            task_b, task_none = wt / "task_b.md", wt / "task_none.md"
            task_b.write_text("# Task\n\n## Allowed Write Set\n- `src/b.py`\n", encoding="utf-8")
            task_none.write_text("# Task\nEdit files freely.\n", encoding="utf-8")
            for tf, ws_arg, exp_reason in (
                (task_f, ["src/a.py", "src/b.py"], "write_set_outside_approved_plan"),
                (task_b, None, "write_set_outside_approved_plan"),
                (task_none, None, "write_set_required_for_plan_approval"),
            ):
                with mock.patch("synodx.interfaces.cli.dispatch_cmd_dispatch_loop_core._execute_dispatch_with_optional_sandbox") as spy:
                    d_rec, d_code = _dispatch(self._dispatch_args(root, g_cfg, tf, ws_arg, res, 4100))
                self.assertEqual((d_code, d_rec["hold"]["reason"]), (1, exp_reason))
                spy.assert_not_called()
            apply_config_patch(
                root, {"routine_package_review_policy": {"plan_cross_review_mode": "always"}},
                target_scope="project", require_cas=False, global_config_path=g_cfg,
            )
            d_rec2, d_code2 = _dispatch(self._dispatch_args(root, g_cfg, task_f, ["src/a.py"], res, 4101))
            self.assertEqual((d_code2, d_rec2["hold"]["reason"]), (1, "plan_r2_cross_review_required"))
            eff_r2 = load_effective_config(root, global_config_path=g_cfg)["effective"]
            with self.assertRaisesRegex(ValueError, "plan_approval_failed"):
                _validate_task_and_policy(
                    "s1", {**stage_meta, "policy_digest": compute_effective_governance_policy_digest(eff_r2)},
                    w_args, dc_mod,
                )
            apply_config_patch(
                root, {"routine_package_review_policy": {"plan_cross_review_mode": "on_disagreement", "audit_role_min_tiers": {"SUP": "tier_s1"}}, "tier_taxonomy_version": 2},
                target_scope="project", require_cas=False, global_config_path=g_cfg,
            )
            eff_tight = load_effective_config(root, global_config_path=g_cfg)["effective"]
            with self.assertRaises(RoleHandshakePolicyError) as hs_tight:
                verify_handshake_plan_approval_gate(
                    root, eff_tight, kind="wp_delegation", base_rev=head,
                    tainted_families=["google-gemini"], requested_write_set=["src/a.py"],
                    plan_approval_receipt_path=receipt_p,
                )
            self.assertIn("plan_role_min_tier_insufficient", str(hs_tight.exception))
            apply_config_patch(
                root, {"routine_package_review_policy": {"audit_role_min_tiers": {"SUP": "tier_s2"}}, "tier_taxonomy_version": 2},
                target_scope="project", require_cas=False, global_config_path=g_cfg,
            )
            (receipt_p.parent / "plan-cross-review-ledger.json").write_bytes(auth_ledger.read_bytes())
            supersede_plan_review(auth_ledger, plan_id="p-rt", superseded_by="p-rt-v2", now_ts=4200)
            with self.assertRaisesRegex(ValueError, "plan_approval_failed"):
                _validate_task_and_policy("s1", stage_meta, w_args, dc_mod)
            auth_ledger.unlink()
            with self.assertRaisesRegex(ValueError, "plan_approval_failed"):
                _validate_task_and_policy("s1", stage_meta, w_args, dc_mod)

    def test_ac4_unscoped_1r_rejected_and_2r_historical_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head = _init_repo(root)
            write_active_test_config(root, {"project_id": "demo", "require_plan_review": True, "plan_cross_review_mode": "always", "protected_paths": ["AGENTS.md"]})
            g_cfg = root / "g.json"
            eff = load_effective_config(root, global_config_path=g_cfg)["effective"]
            leg_dir = root / "leg"
            leg_dir.mkdir()
            write_active_test_config(leg_dir, {"project_id": "leg", "plan_cross_review_mode": "on_disagreement"})
            leg_led, leg_rec, leg_rec2 = leg_dir / "ledger.json", leg_dir / "receipt.json", leg_dir / "receipt2.json"
            sha2 = hashlib.sha256(b"leg").hexdigest()
            freeze_plan_candidate(
                leg_led, plan_id="p-unscoped-1r", plan_sha256=sha2, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], write_set=["AGENTS.md"],
                cross_review_mode="on_disagreement", project_root=leg_dir, global_config_path=g_cfg, now_ts=10,
            )
            start_blind_round1(leg_led, plan_id="p-unscoped-1r", now_ts=11)
            for s, fam in (("REVIEW-1", "fam-a"), ("SUP-1", "fam-b")):
                submit_r1_review(leg_led, plan_id="p-unscoped-1r", now_ts=12, submission={
                    "seat": s, "origin_family": fam, "actor_id": f"p:{s}",
                    "capability_tier": "tier_s1", "plan_sha256": sha2, "verdict": "PASS", "findings": [],
                })
            seal_r1_and_start_r2(leg_led, plan_id="p-unscoped-1r", now_ts=13)
            finalize_plan_review(leg_led, plan_id="p-unscoped-1r", receipt_path=leg_rec, now_ts=14)
            gate_1r = check_plan_approval_gate(
                receipt_path=leg_rec, ledger_path=leg_led, require_ledger=True,
                expected_review_scope="major", expected_write_set=["AGENTS.md"],
            )
            self.assertEqual((gate_1r["ok"], gate_1r["reason"]), (False, "plan_r2_cross_review_required"))

            freeze_plan_candidate(
                leg_led, plan_id="p-unscoped-2r", plan_sha256=sha2, base_commit=head,
                goal_digest="g", acceptance_criteria=["c1"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], write_set=["AGENTS.md"], cross_review_mode="always", now_ts=20,
            )
            start_blind_round1(leg_led, plan_id="p-unscoped-2r", now_ts=21)
            for s, fam in (("REVIEW-1", "fam-a"), ("SUP-1", "fam-b")):
                submit_r1_review(leg_led, plan_id="p-unscoped-2r", now_ts=22, submission={
                    "seat": s, "origin_family": fam, "actor_id": f"p:{s}",
                    "capability_tier": "tier_s1", "plan_sha256": sha2, "verdict": "PASS", "findings": [],
                })
            b2 = seal_r1_and_start_r2(leg_led, plan_id="p-unscoped-2r", now_ts=23)["r1_bundle_sha256"]
            for s, fam in (("REVIEW-1", "fam-a"), ("SUP-1", "fam-b")):
                submit_r2_cross_review(leg_led, plan_id="p-unscoped-2r", now_ts=24, submission={
                    "seat": s, "origin_family": fam, "capability_tier": "tier_s1",
                    "plan_sha256": sha2, "r1_bundle_sha256": b2, "verdict": "PASS",
                    "cross_examinations": [], "new_findings": [],
                })
            finalize_plan_review(leg_led, plan_id="p-unscoped-2r", receipt_path=leg_rec2, now_ts=25)
            violations: list[dict] = []
            _check_wp_plan_approval_impl(
                leg_dir, root, {
                    "plan_approval_receipt_path": "receipt2.json", "plan_ledger_path": "ledger.json",
                    "plan_sha256": sha2, "write_set": ["AGENTS.md"],
                }, head, violations, effective=eff, hooks=None,
            )
            self.assertEqual(violations, [])

    def test_ac4_b5_b8_b9_slice_effective_commit_dicts_and_unsafe_prompt(self) -> None:
        from synodx.interfaces.governance.dispatch_governance_gate import _gate_hooks
        from synodx.interfaces.governance.gate_manifest_runner import _evaluate_manifest_impl
        from synodx.interfaces.governance.gate_plan_and_policy import _check_plan_approval_receipt_impl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            head, g_cfg, res_rt = self._make_routine_env(root, "p-slice-rt")
            apply_config_patch(
                root, {"protected_paths": ["src/a.py"]}, target_scope="project",
                require_cas=False, global_config_path=g_cfg,
            )
            policy_p = root / ".git" / "synodx" / "project-config.json"
            slice_manifest = {
                "commits": [], "write_set": ["src/a.py"], "author_families": ["google-gemini"],
                "plan_approval_receipt_path": res_rt["approval_receipt_path"],
                "plan_ledger_path": res_rt["ledger_path"], "plan_sha256": res_rt["plan_sha256"],
            }
            slice_v: list[dict] = []
            _evaluate_manifest_impl(
                root, root, [], slice_manifest, policy_p, slice_v, head, head,
                now_ts=5001, global_config_path=g_cfg, hooks=_gate_hooks(),
            )
            self.assertIn("routine_receipt_forbidden_for_major", [v.get("reason") for v in slice_v if v.get("code") == "blocked_by_plan_review"])

            apply_config_patch(
                root, {"protected_paths": ["AGENTS.md"]}, target_scope="project",
                require_cas=False, global_config_path=g_cfg,
            )
            eff_b8 = load_effective_config(root, global_config_path=g_cfg)["effective"]
            real_commit_files = [
                {"status": "M", "path": "synodx/interfaces/governance/verification.py", "blob_sha256": "a" * 64},
                {"status": "R100", "old_path": "AGENTS.md", "path": "src/a.py", "blob_sha256": "b" * 64},
            ]
            b8_manifest = {
                "write_set": ["src/a.py"], "commits": [{"commit": head, "files": real_commit_files}],
                "plan_approval_receipt_path": res_rt["approval_receipt_path"],
                "plan_ledger_path": res_rt["ledger_path"], "plan_sha256": res_rt["plan_sha256"],
            }
            v_wp, v_sl = [], []
            _check_wp_plan_approval_impl(root, root, b8_manifest, head, v_wp, effective=eff_b8, hooks=None)
            _check_plan_approval_receipt_impl(
                b8_manifest, root, root, head, {"google-gemini"}, v_sl,
                require_plan_review=True, effective=eff_b8, hooks=None,
            )
            for vs in (v_wp, v_sl):
                rs = [v.get("reason") for v in vs if v.get("code") == "blocked_by_plan_review"]
                self.assertIn("manifest_write_set_commit_mismatch", rs)
                self.assertIn("routine_receipt_forbidden_for_major", rs)
            v_wp_m: list[dict] = []
            _check_wp_plan_approval_impl(
                root, root, {
                    "write_set": ["src/a.py"], "work_packages": {"WP-1": {"write_set": ["AGENTS.md"]}},
                    "plan_approval_receipt_path": res_rt["approval_receipt_path"],
                    "plan_ledger_path": res_rt["ledger_path"], "plan_sha256": res_rt["plan_sha256"],
                }, head, v_wp_m, effective=eff_b8, hooks=None,
            )
            self.assertIn("manifest_write_set_wp_mismatch", [v.get("reason") for v in v_wp_m])
            for bad_commit_files in (
                [{"status": "M", "path": "src/b.py", "blob_sha256": "c" * 64}],
                [{"status": "R100", "old_path": "src/b.py", "path": "src/a.py", "blob_sha256": "d" * 64}],
            ):
                m_no_ws = {
                    "commits": [{"commit": head, "files": bad_commit_files}],
                    "plan_approval_receipt_path": res_rt["approval_receipt_path"],
                    "plan_ledger_path": res_rt["ledger_path"], "plan_sha256": res_rt["plan_sha256"],
                }
                v_w2, v_s2 = [], []
                _check_wp_plan_approval_impl(root, root, m_no_ws, head, v_w2, effective=eff_b8, hooks=None)
                _check_plan_approval_receipt_impl(
                    m_no_ws, root, root, head, {"google-gemini"}, v_s2,
                    require_plan_review=True, effective=eff_b8, hooks=None,
                )
                self.assertIn("write_set_outside_approved_plan", [v.get("reason") for v in v_w2])
                self.assertIn("write_set_outside_approved_plan", [v.get("reason") for v in v_s2])
            task_unsafe = root / "task_unsafe.md"
            task_unsafe.write_text("# Task\n\n## Allowed Write Set\n- `src/a.py`\n- `../escape.py`\n", encoding="utf-8")
            with mock.patch("synodx.interfaces.cli.dispatch_cmd_dispatch_loop_core._execute_dispatch_with_optional_sandbox") as spy:
                du_rec, du_code = _dispatch(self._dispatch_args(root, g_cfg, task_unsafe, None, res_rt, 5002))
            self.assertEqual((du_code, du_rec["hold"]["reason"]), (1, "routine_receipt_forbidden_for_major"))
            spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
