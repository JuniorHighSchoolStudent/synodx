"""Subdomain E regression tests: capability pool static stability & cost-minimal routing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_self_host_status_render import render_self_host_status_markdown
from synodx.interfaces.cli.dispatch_cmd_audit_post_gate import _audit_readonly_post_gate
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot,
    compute_executor_fingerprint,
    compute_executor_fingerprint_pair,
    compute_executor_fingerprint_v1,
    legacy_v1_fingerprint_compatible,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.plan_review.automated_plan_review_seats import execute_readonly_plan_seat
from synodx.policy.quorum.readonly_drift_attribution_policy import (
    classify_readonly_post_audit_drift,
)
from synodx.runtime.evidence.capability_evidence_ledger import (
    mark_stale,
    plan_retests,
    read_valid_evidence,
    record_evidence,
    renew_evidence_on_invocation,
)
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_active_cooldowns,
    record_project_pool_dispatch,
)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)


def _acp_profile(
    pool: str = "kimi-code-pool",
    model: str = "kimi-code/k3.1-pro",
    *,
    wall_timeout: str = "300",
    idle_timeout: str = "90",
    retries: str = "2",
    heartbeat: bool = False,
    recommended_roles: list[str] | None = None,
    extra_boundary: dict | None = None,
    sub_flags: list[str] | None = None,
) -> dict:
    argv = [
        sys.executable, "-m", "synodx", "acp-exec",
        "--permission-policy", "allow_readonly",
        "--wall-timeout", wall_timeout,
        "--idle-timeout", idle_timeout,
        f"--capacity-retries={retries}",
    ]
    if heartbeat:
        argv.append("--heartbeat-stderr")
    argv.extend(["--", "kimi", "--model", model, *(sub_flags or [])])
    boundary = {
        "tool_access": "readonly_repo",
        "sensitive_read_isolation": "enforced",
        "host_hook_isolation": "unverified_host_user",
        "recommended_roles": list(recommended_roles or ["REVIEW"]),
    }
    if extra_boundary:
        boundary.update(extra_boundary)
    return {
        "pool": pool,
        "model_id": model,
        "modes": ["ask"],
        "declared_readonly": True,
        "output_mode": "acp_envelope",
        "non_interactive": {"argv": ["--quiet"]},
        "argv_template": argv,
        "capability_boundary": boundary,
    }


class CapabilityPoolStabilityTests(unittest.TestCase):
    def test_v2_fingerprint_ignores_acp_operational_noise_but_hashes_security_boundaries(self) -> None:
        base = _acp_profile(wall_timeout="300", idle_timeout="90", retries="1", heartbeat=False)
        tuned = _acp_profile(
            wall_timeout="600",
            idle_timeout="180",
            retries="4",
            heartbeat=True,
            recommended_roles=["REVIEW", "SUP"],
            extra_boundary={"excluded_roles": ["EXEC-E3"], "role_positioning": "auditor"},
        )
        fp_base = compute_executor_fingerprint(base, mode="ask")
        fp_tuned = compute_executor_fingerprint(tuned, mode="ask")
        self.assertEqual(fp_base, fp_tuned)
        self.assertNotEqual(
            compute_executor_fingerprint_v1(base, mode="ask"),
            compute_executor_fingerprint_v1(tuned, mode="ask"),
        )

        # Subcommand args after '--' and security/transport boundary keys MUST change v2 hash
        sub_changed = _acp_profile(sub_flags=["--sandbox-off"])
        self.assertNotEqual(fp_base, compute_executor_fingerprint(sub_changed, mode="ask"))
        for sec_patch in (
            {"readonly_fs_mediation": "readonly_fs_exclusive"},
            {"response_format": "json_strict"},
            {"unknown_security_gate": True},
        ):
            altered = _acp_profile(extra_boundary=sec_patch)
            self.assertNotEqual(fp_base, compute_executor_fingerprint(altered, mode="ask"), str(sec_patch))

        self.assertTrue(legacy_v1_fingerprint_compatible(base, mode="ask"))
        self.assertFalse(
            legacy_v1_fingerprint_compatible(
                _acp_profile(extra_boundary={"readonly_fs_mediation": "readonly_fs_exclusive"}),
                mode="ask",
            )
        )
        self.assertFalse(
            legacy_v1_fingerprint_compatible(
                _acp_profile(extra_boundary={"future_unknown_boundary": "strict"}),
                mode="ask",
            )
        )

    def test_v1_legacy_evidence_migrates_safely_on_renewal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _init_repo(root)
            prof_old = _acp_profile(wall_timeout="300")
            v1_old = compute_executor_fingerprint_v1(prof_old, mode="ask")
            row1 = record_evidence(
                root, pool="kimi-code-pool", model="kimi-code/k3.1-pro",
                evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=7200,
                executor_fingerprint=v1_old, fingerprint_version=1,
                verified_tool_access="readonly_repo", verified_sensitive_read_isolation="enforced",
                sync_global=False,
            )
            self.assertEqual(row1["record_revision"], 1)
            v2_cur, v1_cur = compute_executor_fingerprint_pair(prof_old, mode="ask")
            spec_same = {
                "fingerprint": v2_cur, "legacy_v1_fingerprint": v1_cur, "legacy_v1_allowed": True,
                "require_present": True, "declared_tool_access": "readonly_repo",
                "declared_sensitive_isolation": "enforced", "required_tool_access": "readonly_repo",
                "required_sensitive_isolation": "enforced",
            }
            key = ("kimi-code-pool", "kimi-code/k3.1-pro", "verified_readonly_invocation")
            valid = read_valid_evidence(root, now_ts=1050, include_global=False, expected_fingerprints={key: spec_same})
            self.assertIn(key, valid)
            self.assertEqual(plan_retests(root, [key], now_ts=1050, include_global=False, expected_fingerprints={key: spec_same}), [])
            ren = renew_evidence_on_invocation(
                root, pool="kimi-code-pool", model="kimi-code/k3.1-pro",
                evidence_tier="verified_readonly_invocation", now_ts=1100, ttl_seconds=7200,
                invoked_at=1090, executor_fingerprint=v2_cur, legacy_v1_fingerprint=v1_cur,
                expected_record_revision=1, sync_global=False,
            )
            self.assertTrue(ren["renewed"])

    def test_revision_cas_blocks_same_second_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _init_repo(root)
            old_fp, new_fp = "a" * 64, "f" * 64
            record_evidence(
                root, pool="kimi-code-pool", model="kimi-code/k3.1-pro",
                evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=7200,
                executor_fingerprint=old_fp, sync_global=False,
            )
            row_new = record_evidence(
                root, pool="kimi-code-pool", model="kimi-code/k3.1-pro",
                evidence_tier="verified_readonly_invocation", now_ts=1200, ttl_seconds=7200,
                executor_fingerprint=new_fp, sync_global=False,
            )
            self.assertEqual(row_new["record_revision"], 2)
            stale_ren = renew_evidence_on_invocation(
                root, pool="kimi-code-pool", model="kimi-code/k3.1-pro",
                evidence_tier="verified_readonly_invocation", now_ts=1200, ttl_seconds=7200,
                invoked_at=1195, executor_fingerprint=old_fp, sync_global=False,
            )
            self.assertFalse(stale_ren["renewed"])
            self.assertEqual(stale_ren["reason"], "guarded_by_revision_or_config_change")
            after = read_valid_evidence(root, now_ts=1201, include_global=False)
            self.assertEqual(after[("kimi-code-pool", "kimi-code/k3.1-pro", "verified_readonly_invocation")]["executor_fingerprint"], new_fp)

    def test_tri_state_readonly_drift_policy_zero_fail_open(self) -> None:
        ex = classify_readonly_post_audit_drift(
            mutated_tool=False, snap_diff=True, acp_verified_clean=True,
            working_tree=False, readonly_fs_mediation="readonly_fs_exclusive",
        )
        self.assertEqual(ex["attribution"], "proven_external_drift")
        self.assertFalse(ex["invalidate_evidence"])
        self.assertFalse(ex["record_scoped_cooldown"])
        un_acp = classify_readonly_post_audit_drift(
            mutated_tool=False, snap_diff=True, acp_verified_clean=True,
            working_tree=False, readonly_fs_mediation="unmediated_readonly",
        )
        self.assertEqual(un_acp["attribution"], "unattributable_drift")
        self.assertFalse(un_acp["invalidate_evidence"])
        self.assertTrue(un_acp["record_scoped_cooldown"])
        un_none = classify_readonly_post_audit_drift(
            mutated_tool=False, snap_diff=True, acp_verified_clean=False,
            working_tree=False, declared_tool_access="none", outside_repo_scratch_cwd=True,
        )
        self.assertEqual(un_none["attribution"], "unattributable_drift")
        self.assertTrue(un_none["record_scoped_cooldown"])
        viol_shared = classify_readonly_post_audit_drift(
            mutated_tool=False, snap_diff=True, acp_verified_clean=False,
            working_tree=False, declared_tool_access="none", outside_repo_scratch_cwd=False,
        )
        self.assertEqual(viol_shared["attribution"], "proven_readonly_violation")
        self.assertTrue(viol_shared["invalidate_evidence"])

    def test_post_gate_unattributable_drift_records_scoped_cooldown_not_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            repo = base / "repo"
            _init_repo(repo)
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
                fp = "a" * 64
                record_evidence(
                    repo, pool="doubao-pool", model="Step 5",
                    evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=7200,
                    executor_fingerprint=fp, sync_global=False,
                )
                before_snap = capture_git_workspace_snapshot(repo)
                (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
                fields = {
                    "_req_ro": True, "_before_snap": before_snap, "working_tree": False,
                    "_readonly_fs_mediation": "unmediated_readonly", "_executor_fingerprint": fp,
                    "role": "REVIEW-2", "pool": "doubao-pool", "model": "Step 5",
                }
                telemetry = {
                    "family": "stepfun-step", "token_usage": {}, "cost_estimate": {},
                    "digest": "b" * 64, "now_ts": 1020, "credit_multiplier": 0.6,
                }
                outcome = {
                    "ok": True, "exit_code": 0, "tool_telemetry_source": "acp_client",
                    "telemetry_complete": True, "mutating_tool_calls": 0,
                    "tool_calls_count": 1, "post_tool_reply_present": True,
                }
                args = SimpleNamespace(task_file=Path("t.md"), now_ts=1020, no_record_usage=True, evidence_ttl_seconds=None)
                gated = _audit_readonly_post_gate(
                    args, repo, fields, telemetry, "c" * 64, outcome,
                    profile={"output_mode": "acp_envelope"}, exit_code=0, duration_ms=25,
                    timed_out=False, credit_source="config", prompt_info=None, materials=None,
                    invoked_at=1015, evidence_policy={}, dispatch_policy={}, policy_meta={},
                    ttl_seconds=7200, ttl_source="default",
                )
                self.assertIsNotNone(gated)
                receipt, code = gated
                self.assertEqual(code, 2)
                self.assertEqual(receipt["status"], "readonly_drift_unattributable")
                self.assertFalse(receipt["evidence_renewal"]["renewed"])
                self.assertNotIn("evidence_invalidation", receipt)
                valid = read_valid_evidence(repo, now_ts=1025, include_global=False)
                self.assertIn(("doubao-pool", "Step 5", "verified_readonly_invocation"), valid)
                cds = load_project_active_cooldowns(repo, now_ts=1025)
                self.assertTrue(any(k[0] == "doubao-pool" and k[1] == "Step 5" for k in cds))

    def test_pure_audit_probes_never_waste_budget_on_write_or_flash_and_order_lowest_cost_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _init_repo(root)
            models = [
                {"pool": "flash-pool", "model_id": "m-e3", "origin_family": "fam-e3", "capability_tier": "tier_e3", "tier_taxonomy_version": 2, "available": True},
                {"pool": "exp-pool", "model_id": "m-exp-s2", "origin_family": "fam-exp", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "available": True},
                {"pool": "free-pool", "model_id": "m-free-s1", "origin_family": "fam-free", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "available": True},
            ]
            executors = [
                {
                    "pool": p, "model_id": m, "modes": [mode],
                    "declared_readonly": (mode == "ask"),
                    "non_interactive": {"argv": ["--quiet"]},
                    "argv_template": [sys.executable, "-c", "print('OK')"],
                }
                for p, m in (("flash-pool", "m-e3"), ("exp-pool", "m-exp-s2"), ("free-pool", "m-free-s1"))
                for mode in ("ask", "work")
            ]
            quota = {
                ("flash-pool", "m-e3"): {"quota_exhausted": False, "credit_multiplier": 0.0},
                ("exp-pool", "m-exp-s2"): {"quota_exhausted": False, "credit_multiplier": 0.8},
                ("free-pool", "m-free-s1"): {"quota_exhausted": False, "credit_multiplier": 0.0},
            }
            # Give free-pool higher prior audit usage so pressure alone would have preferred exp-pool!
            probed: list[tuple[str, str, str]] = []

            def prober(items, **_kw):
                for item in items:
                    probed.append((item["pool"], item["model"], item["evidence_tier"]))
                    fp = compute_executor_fingerprint(
                        next(e for e in executors if e["pool"] == item["pool"]), mode="ask"
                    )
                    record_evidence(
                        root, pool=item["pool"], model=item["model"],
                        evidence_tier=item["evidence_tier"], now_ts=2000,
                        ttl_seconds=3600, executor_fingerprint=fp, sync_global=False,
                    )
                return [{"pool": i["pool"], "model": i["model"], "evidence_tier": i["evidence_tier"], "ok": True, "failure_reason": None} for i in items]

            sel = select_seats(
                root,
                models=models,
                selection_policy={
                    "cost_balance_mode": "free_first_weighted",
                    "cost_tolerance_ratio": 0.0,
                    "cost_tolerance_abs": 0.0,
                    "audit_role_min_tiers": {"REVIEW": "tier_s2"},
                    "tier_taxonomy_version": 2,
                },
                executors=executors,
                exec_roles=(),
                audit_roles=("REVIEW-1",),
                author_families=("google-gemini",),
                now_ts=2000,
                quota_evidence=quota,
                prior_audit_usage={"free-pool": 50, "exp-pool": 0},
                pool_coverage_probe=True,
                ondemand_probe=True,
                eager_background_probe=False,
                probe_budget=1,
                prober=prober,
            )
            self.assertTrue(sel["ok"], sel)
            # With probe_budget=1, must probe ONLY free-pool (0.0 S1), zero write tiers, zero flash E3!
            self.assertEqual(probed, [("free-pool", "m-free-s1", "verified_readonly_invocation")])
            self.assertEqual(sel["audit_seats"][0]["pool"], "free-pool")
            self.assertEqual(sel["audit_seats"][0]["credit_multiplier"], 0.0)

    def test_plan_seat_telemetry_records_audit_verdict_and_cost_balance_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _init_repo(root)
            record_project_pool_dispatch(
                root, role="REVIEW-1", model="grok-4.7",
                exec_pools=(), audit_pools=("grok-pool",), now_ts=100,
            )
            executors = [{
                "pool": "grok-pool",
                "model_id": "grok-4.7",
                "modes": ["ask"],
                "declared_readonly": True,
                "non_interactive": {"argv": ["--quiet"]},
                "argv_template": [sys.executable, "-c", "print('ok')"],
            }]
            seat = {
                "seat": "REVIEW-1",
                "pool": "grok-pool",
                "model": "grok-4.7",
                "origin_family": "xai-grok",
                "capability_tier": "tier_s2",
                "credit_multiplier": 0.6,
                "cost_balance_mode": "free_first_weighted",
                "is_advisory": False,
            }
            reply_json = json.dumps({"verdict": "PASS", "summary": "Clean design", "findings": []})
            out = execute_readonly_plan_seat(
                root,
                seat=seat,
                executors=executors,
                prompt="review plan",
                evidence_policy={},
                policy_digest="d" * 64,
                project_id="synodx",
                plan_id="plan-t1",
                round_label="R1",
                now_ts=200,
                task_id="mission-parent-lineage-clarified-0101",
                executor_runner=lambda *_a, **_kw: {"ok": True, "exit_code": 0, "reply_text": reply_json, "duration_ms": 15},
            )
            self.assertEqual(out["seat"], "REVIEW-1")
            rows, corrupt = load_dispatch_telemetry(root, now_ts=210)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["audit_verdict"], "PASS")
            self.assertEqual(rows[0]["cost_balance_mode"], "free_first_weighted")
            self.assertEqual(rows[0]["task_id"], "mission-parent-lineage-clarified-0101")

        md = render_self_host_status_markdown({
            "project_id": "synodx",
            "matrix_model_count": 10,
            "matrix_synced": True,
            "model_alignment": {"aligned": True, "config_changed": False, "missing": [], "not_observed": [], "changed": {}, "unresolved": {}},
            "self_host_readiness": {
                "ready_exec_pools": ["codebuddy-pool"],
                "ready_readonly_audit_pools": ["gemini-web-pool", "grok-pool"],
                "probeable_readonly_audit_pools": ["codex-chatgpt-pool", "doubao-pool", "gemini-web-pool", "grok-pool", "kimi-code-pool"],
                "readonly_retest_reasons": {"config_changed": 3},
                "ready_audit_families": ["google-gemini", "xai-grok"],
                "cross_family_audit_ready": False,
                "cross_family_audit_probe_ready": True,
            },
            "pools": [{
                "pool": "kimi-code-pool", "enabled": True, "ready_for_work": False,
                "ready_for_readonly_audit": False, "probeable_for_readonly_audit": True,
                "families": ["moonshot-kimi"], "quota_exhausted_models": [], "active_cooldown_count": 0,
            }],
        })
        self.assertIn("Probe-ready readonly audit pools (5)", md)
        self.assertIn("Readonly retest reasons: `config_changed=3`", md)
        self.assertIn("(probe-ready: `True`)", md)


if __name__ == "__main__":
    unittest.main()
