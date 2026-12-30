"""Comprehensive tests for Phase 1 Long-Horizon Capabilities (A-E) and R9-R12 closures."""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.dashboard.viewer_redaction_snapshot import redact_snapshot_for_viewer
from synodx.interfaces.remote.host_completion_antigravity_plugin import (
    ANTIGRAVITY_ADAPTER_ID,
    register_antigravity_completion_adapter,
    unregister_antigravity_completion_adapter,
)
from synodx.orchestration.mobile.mobile_task_turn_approval_session import (
    ApprovalError,
    transition_approval_with_session_grant,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    create_task_turn,
    get_task_turn,
    resolve_turn_store_dir,
    update_task_turn,
)
from synodx.orchestration.projects.external_onboard_publish import onboard_external_project
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from synodx.orchestration.sessions.handoff_pack_service import emit_handoff_pack
from synodx.orchestration.sessions.handshake_evidence_verifier import verify_domain_role_binding
from synodx.orchestration.sessions.session_chain_service import (
    advance_session_chain,
    arm_session_chain,
    reconcile_session_chain,
)
from synodx.orchestration.sessions.session_intent_consumer import (
    consume_one_session_intent,
    consume_pending_session_intents,
)
from synodx.policy.config.domain_role_pack_policy import (
    DOMAIN_ROLE_PACK_SCHEMA,
    DomainRolePackError,
    assign_orthogonal_domain_roles,
    canonical_domain_role_binding_digest,
    validate_and_merge_role_pack,
)
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    PROJECT_COOP_CONFIG_SCHEMA,
    apply_config_patch,
    load_effective_config,
)
from synodx.policy.config.owner_elevation_guard import (
    OwnerElevationError,
    issue_owner_chain_recovery_proof,
    issue_owner_mode_authorization,
    verify_owner_active_elevation,
)
from synodx.policy.lifecycle.long_horizon_policy import (
    DEFAULT_LONG_HORIZON_POLICY,
    LongHorizonPolicyError,
    normalize_long_horizon_policy,
)
from synodx.policy.lifecycle.lookback_contract_policy import (
    evaluate_dogfood_proof_binding,
)
from synodx.policy.lifecycle.session_chain_policy import (
    SessionChainPolicyError,
    decide_chain_post_expiry_exit,
    evaluate_triple_quiescence,
)
from synodx.policy.lifecycle.session_rotation_policy import (
    DEFAULT_SESSION_ROTATION_POLICY,
)
from synodx.policy.plan_review.plan_review_stall import evaluate_plan_review_stall
from synodx.policy.quorum.handoff_pack_policy import strip_closed_think_blocks
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.runtime.adapters.host_completion_adapter import probe_host_session_completion
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    save_session_ledger,
)
from synodx.telemetry.bootstrap.domain_role_pack_plugin import (
    load_domain_role_pack,
    resolve_domain_role_plugin_state,
)
from synodx.telemetry.bootstrap.lookback_plugin import (
    run_fast_three_principles_check,
    run_long_horizon_lookback,
)
from tests._owner_auth_helper import isolated_owner_key, test_mode_auth


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "dev")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "README.md").write_text("# sample\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD")


class Phase1LongHorizonTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self._key_ctx = isolated_owner_key(self.base)
        self.key_path = self._key_ctx.__enter__()
        self.global_cfg = self.base / "home" / ".synodx" / "user-config.json"

    def tearDown(self):
        unregister_antigravity_completion_adapter()
        self._key_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def _activate(self, repo: Path, project_id: str | None = None) -> dict:
        pid = project_id or repo.name
        proof = test_mode_auth(repo, pid, key_path=self.key_path)
        sha = load_effective_config(repo, global_config_path=self.global_cfg,
                                    owner_key_path=self.key_path)["project_sha256"]
        return apply_config_patch(
            repo, {"project_id": pid, "mode": "active"},
            expected_sha256=sha, global_config_path=self.global_cfg,
            owner_proof=proof, owner_key_path=self.key_path,
        )

    def test_slice_a_defaults_and_owner_elevation_guard(self):
        self.assertTrue(DEFAULT_SESSION_ROTATION_POLICY["enabled"])
        self.assertEqual(DEFAULT_SESSION_ROTATION_POLICY["max_context_ratio"], 0.75)
        self.assertEqual(DEFAULT_LONG_HORIZON_POLICY["mode"], "goal_persistent_hybrid")
        self.assertEqual(DEFAULT_LONG_HORIZON_POLICY["lookback_trigger_scope"], "milestone_and_long_horizon")
        with self.assertRaises(LongHorizonPolicyError):
            normalize_long_horizon_policy({"max_review_stall_rounds": 99})
        repo = self.base / "repo-a"
        _init_git_repo(repo)
        # Spoofed auth_source must be rejected.
        with self.assertRaises(OwnerElevationError):
            verify_owner_active_elevation(
                repo, {"auth_source": "loopback_session"}, project_id="repo-a", key_path=self.key_path)
        # Legacy coordination/project-config.json never grants active on a Git repo.
        legacy = repo / "coordination" / "project-config.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "mode": "active",
            "mode_authorization": test_mode_auth(repo, "repo-a", key_path=self.key_path),
        }), encoding="utf-8")
        view_legacy = load_effective_config(repo, global_config_path=self.global_cfg, owner_key_path=self.key_path)
        self.assertEqual(view_legacy["effective"]["mode"], "observe")
        self.assertEqual(view_legacy["mode_downgrade_reason"], "legacy_config_cannot_grant_active")
        # Direct mode_authorization patch blocked.
        with self.assertRaises(LayeredConfigError) as imm:
            apply_config_patch(repo, {"mode_authorization": {}}, expected_sha256=None, global_config_path=self.global_cfg)
        self.assertEqual(imm.exception.code, "mode_authorization_immutable")
        # Owner-verified elevation writes strictly into .git/synodx/ and revokes on downgrade.
        applied = self._activate(repo)
        self.assertEqual(applied["effective_config"]["effective"]["mode"], "active")
        self.assertEqual(_git(repo, "status", "--porcelain", "--untracked-files=no"), "")
        down = apply_config_patch(
            repo, {"mode": "observe"}, expected_sha256=applied["applied_sha256"],
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        raw_saved = json.loads(Path(down["target_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("mode_authorization", raw_saved)

    def test_slice_b_handoff_pack_and_stall_breaker(self):
        repo = self.base / "repo-b"
        _init_git_repo(repo)
        self._activate(repo)
        self.assertEqual(strip_closed_think_blocks("<think>hidden</think> clean body"), "clean body")
        with self.assertRaises(RoleHandshakePolicyError):
            strip_closed_think_blocks("stray <think>unclosed")
        pack = emit_handoff_pack(
            repo, kind="handoff_continuation", to_role="implementer",
            summary="<think>secret</think>Ship Slice B cleanly.",
            write_set=["src/a.py"], tainted_author_families=["google-gemini"],
            stage_exit_predicates=[{"id": "p1", "kind": "command_exit_zero", "target": "verify", "expected": 0}],
            global_config_path=self.global_cfg,
        )
        self.assertTrue(Path(pack["pack_path"]).is_file())
        self.assertNotIn("secret", pack["handoff_prompt_markdown"])
        self.assertIn("Ship Slice B cleanly.", pack["handoff_prompt_markdown"])
        plans = {
            "p1": {"convergence": {"converged_status": "changes_requested"},
                   "r1_submissions": [{"seat": "R1", "findings": [{"finding_id": "F1", "severity": "Major", "category": "sec", "claim": "Fix X"}]}]},
            "p2": {"supersedes": "p1", "convergence": {"converged_status": "changes_requested"},
                   "r1_submissions": [{"seat": "R1", "findings": [{"finding_id": "F2", "severity": "Major", "category": "sec", "claim": "Fix X"}]}]},
            "p3": {"supersedes": "p2", "convergence": {"converged_status": "changes_requested"},
                   "r1_submissions": []},
        }
        stalled = evaluate_plan_review_stall(plans, "p3", max_review_stall_rounds=3)
        self.assertTrue(stalled["convergence_stalled"])
        self.assertEqual(len(stalled["dedup_divergences"]), 1)
        plans["p2"]["owner_stall_resumes"] = [{"actor_id": "owner", "reason": "scope split"}]
        resumed = evaluate_plan_review_stall(plans, "p3", max_review_stall_rounds=3)
        self.assertFalse(resumed["convergence_stalled"])

    def test_slice_c_domain_role_pack_guardrails_and_draining(self):
        base = {
            "schema": DOMAIN_ROLE_PACK_SCHEMA, "pack_id": "sample-domain",
            "roles": [
                {"role_id": "d.rev", "slot_kind": "reviewer", "permission_ceiling": "readonly", "min_tier": "tier_s2", "mandate_axes": ["pit"], "out_of_scope": ["git_lock"]},
                {"role_id": "d.sup", "slot_kind": "supervisor", "permission_ceiling": "readonly", "min_tier": "tier_s1", "mandate_axes": ["sec"]},
            ],
        }
        with self.assertRaises(DomainRolePackError):
            validate_and_merge_role_pack({**base, "model": "forbidden"})
        with self.assertRaises(DomainRolePackError):
            validate_and_merge_role_pack(base, brand_tokens=("acme-llm",), overlay_pack={"schema": DOMAIN_ROLE_PACK_SCHEMA, "roles": [{"role_id": "d.rev", "title": "uses acme-llm"}]})
        with self.assertRaises(DomainRolePackError):
            validate_and_merge_role_pack(base, overlay_pack={"schema": DOMAIN_ROLE_PACK_SCHEMA, "roles": [{"role_id": "d.sup", "min_tier": "tier_s2"}]})
        merged = validate_and_merge_role_pack(base, overlay_pack={"schema": DOMAIN_ROLE_PACK_SCHEMA, "roles": [{"role_id": "d.rev", "min_tier": "tier_s1"}]})
        assigned = assign_orthogonal_domain_roles(merged, ["REVIEW-1", "SUP-1"])
        self.assertNotEqual(assigned["REVIEW-1"]["assigned_domain_role_id"], assigned["SUP-1"]["assigned_domain_role_id"])
        rec = {"domain_role_binding": assigned["REVIEW-1"], "domain_role_binding_digest": canonical_domain_role_binding_digest(assigned["REVIEW-1"])}
        verify_domain_role_binding(rec)
        rec["domain_role_binding_digest"] = "0" * 64
        with self.assertRaises(RoleHandshakePolicyError):
            verify_domain_role_binding(rec)
        self.assertEqual(resolve_domain_role_plugin_state({"enabled_plugins": []}, in_flight_attempts=0), "disabled")
        self.assertEqual(resolve_domain_role_plugin_state({"enabled_plugins": []}, in_flight_attempts=2), "draining")
        self.assertFalse(load_domain_role_pack(self.base, {"enabled_plugins": []})["active"])

    def test_slice_d_host_adapter_and_session_chain_expiry_exits(self):
        # Default unregistered returns unknown.
        self.assertEqual(probe_host_session_completion(ANTIGRAVITY_ADAPTER_ID, "s1")["host_state"], "unknown")
        register_antigravity_completion_adapter()
        idle = probe_host_session_completion(
            ANTIGRAVITY_ADAPTER_ID, "s1", host_conversations=[{"id": "s1", "runState": "RUN_STATE_IDLE"}])
        self.assertEqual(idle["host_state"], "idle")
        unregister_antigravity_completion_adapter()
        self.assertEqual(probe_host_session_completion(ANTIGRAVITY_ADAPTER_ID, "s1")["host_state"], "unknown")
        # SUP-1-R1-1 post-expiry exits.
        self.assertEqual(decide_chain_post_expiry_exit(side_effect_committed=True, now_ts=200, expires_at=100), ("advanced", True))
        self.assertEqual(decide_chain_post_expiry_exit(side_effect_committed=False, now_ts=200, expires_at=100), ("expired", False))
        # Real chain crash -> committed replay after expiry vs uncommitted expire.
        repo = self.base / "repo-d"
        _init_git_repo(repo)
        self._activate(repo)
        now = int(time.time())
        c1 = arm_session_chain(repo, upstream_handshake_id="hs-1", target_to_role="implementer",
                               summary="go", write_set=["a.py"], ttl_sec=10, now_ts=now,
                               global_config_path=self.global_cfg, owner_key_path=self.key_path)
        crashed = advance_session_chain(repo, c1["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                                        simulate_crash_before_post_cas=True, now_ts=now + 1,
                                        global_config_path=self.global_cfg, owner_key_path=self.key_path)
        self.assertEqual(crashed["state"], "advancing")
        replayed = reconcile_session_chain(
            repo, c1["chain_id"], recorded_result=crashed["side_effect_result"],
            now_ts=now + 100, owner_key_path=self.key_path)
        self.assertEqual(replayed["state"], "advanced")
        self.assertTrue(replayed["reconciled_after_expiry"])
        self.assertFalse(replayed["hold_active"])
        c2 = arm_session_chain(repo, upstream_handshake_id="hs-2", target_to_role="implementer",
                               summary="go2", write_set=["b.py"], ttl_sec=10, now_ts=now,
                               global_config_path=self.global_cfg, owner_key_path=self.key_path)
        advance_session_chain(repo, c2["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                              simulate_crash_before_post_cas=True, now_ts=now + 1,
                              global_config_path=self.global_cfg, owner_key_path=self.key_path)
        expired = reconcile_session_chain(repo, c2["chain_id"], recorded_result=None, now_ts=now + 100)
        self.assertEqual(expired["state"], "expired")
        with self.assertRaises(SessionChainPolicyError):
            arm_session_chain(repo, upstream_handshake_id="hs-2", target_to_role="implementer",
                              summary="go2", write_set=["b.py"], chain_id=c2["chain_id"],
                              global_config_path=self.global_cfg, owner_key_path=self.key_path)

    def test_slice_d_r9_r12_staged_approval_and_dual_project_hub_sweep(self):
        repo_a = self.base / "repo-a-hub"
        repo_b = self.base / "repo-b-hub"
        rev_a = _init_git_repo(repo_a)
        rev_b = _init_git_repo(repo_b)
        self._activate(repo_a, "proj-a")
        self._activate(repo_b, "proj-b")
        # Create staged writable awaiting_approval turn in B and check action-scoped 409 preserving deny.
        t_b_wait = create_task_turn(
            repo_b, prompt="w", mode="work", actor_id="s1", preferred_pool="p1",
            revision=rev_b, turn_id="trn-tail-wait", initial_status="awaiting_approval",
            extra_fields={
                "project_id": "proj-b", "session_id": "s1", "intent_id": "int-tail-wait",
                "paused_deferred": True, "pause_reason": "intent_pending_commit",
                "approval_expires_at": int(time.time()) + 300,
                "command_digest": "a" * 64, "approval_digest": "b" * 64,
            },
        )
        t_b_q = create_task_turn(
            repo_b, prompt="r", mode="ask", actor_id="s1", preferred_pool="p1",
            revision=rev_b, turn_id="trn-tail-q", initial_status="queued",
            extra_fields={
                "project_id": "proj-b", "session_id": "s1", "intent_id": "int-tail-q",
                "paused_deferred": True, "pause_reason": "intent_pending_commit",
            },
        )
        # Same-named turn in A must stay untouched!
        create_task_turn(
            repo_a, prompt="stay", mode="ask", actor_id="s1", preferred_pool="p1",
            revision=rev_a, turn_id="trn-tail-q", initial_status="queued",
            extra_fields={
                "project_id": "proj-a", "session_id": "s1", "intent_id": "int-a-stay",
                "paused_deferred": True, "pause_reason": "intent_pending_commit",
            },
        )
        turns_b = resolve_turn_store_dir(repo_b)
        with self.assertRaises(ApprovalError) as blocked_allow:
            transition_approval_with_session_grant(
                turns_b, turn_id=t_b_wait["turn_id"], action="allow_session",
                actor_id="owner", actor_role="owner", live_revision=rev_b,
                read_turn=lambda tid, strict_corrupt=False: get_task_turn(repo_b, tid, strict_corrupt=strict_corrupt),
                update_turn=lambda tid, p: update_task_turn(repo_b, tid, p),
            )
        self.assertEqual(blocked_allow.exception.code, "turn_pending_intent_commit")
        # Deny stays permitted even while staged!
        denied = transition_approval_with_session_grant(
            turns_b, turn_id=t_b_wait["turn_id"], action="deny",
            actor_id="owner", actor_role="owner", live_revision=rev_b,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(repo_b, tid, strict_corrupt=strict_corrupt),
            update_turn=lambda tid, p: update_task_turn(repo_b, tid, p),
        )
        self.assertEqual(denied["status"], "cancelled")
        # Create a fresh awaiting_approval tail turn in B to verify Hub sweep releases both tail turns past max_items!
        t_b_wait2 = create_task_turn(
            repo_b, prompt="w2", mode="work", actor_id="s1", preferred_pool="p1",
            revision=rev_b, turn_id="trn-tail-wait-2", initial_status="awaiting_approval",
            extra_fields={
                "project_id": "proj-b", "session_id": "s1", "intent_id": "int-tail-wait-2",
                "paused_deferred": True, "pause_reason": "intent_pending_commit",
                "approval_expires_at": int(time.time()) + 300,
                "command_digest": "a" * 64, "approval_digest": "c" * 64,
            },
        )
        ledger_a = resolve_project_runtime_dir(repo_a) / "session-ledger.json"
        intents = [
            {"intent_id": f"hist-{i}", "requester_session_id": "s1", "project_id": "proj-a",
             "permission_set": "readonly", "status": "enqueued",
             "enqueued_turn_id": f"missing-{i}"}
            for i in range(5)
        ] + [
            {"intent_id": "int-tail-wait-2", "requester_session_id": "s1", "project_id": "proj-b",
             "permission_set": "workspace_write", "status": "enqueued",
             "enqueued_turn_id": t_b_wait2["turn_id"]},
            {"intent_id": "int-tail-q", "requester_session_id": "s1", "project_id": "proj-b",
             "permission_set": "readonly", "status": "enqueued",
             "enqueued_turn_id": t_b_q["turn_id"]},
        ]
        save_session_ledger(ledger_a, {"schema": "session-thread-ledger/1", "sessions": {}, "intents": intents})
        entries = [
            {"project_id": "proj-a", "target_root": str(repo_a), "mode": "active"},
            {"project_id": "proj-b", "target_root": str(repo_b), "mode": "active"},
        ]
        hub = UnifiedSchedulerHub(
            repo_a, project_entries=entries, config_paths={"global_config_path": self.global_cfg},
            session_ledger_path=ledger_a,
        )
        hub._reconcile_max_items = 2  # force multi-batch sweep
        hub._run_startup_staged_reconcile()
        for _ in range(5):
            hub.tick_once()
        after_wait = get_task_turn(repo_b, t_b_wait2["turn_id"])
        after_q = get_task_turn(repo_b, "trn-tail-q")
        after_a = get_task_turn(repo_a, "trn-tail-q")
        self.assertIsNone(after_wait["pause_reason"])
        self.assertFalse(after_wait["paused_deferred"])
        self.assertEqual(after_wait["status"], "awaiting_approval")
        self.assertIsNone(after_q["pause_reason"])
        self.assertFalse(after_q["paused_deferred"])
        # Project A same-named turn MUST remain untouched!
        self.assertEqual(after_a["pause_reason"], "intent_pending_commit")

    def test_slice_e_lookback_three_principles_and_dogfood_binding(self):
        repo = self.base / "repo-e"
        head = _init_git_repo(repo)
        self._activate(repo)
        fast = run_fast_three_principles_check(repo)
        self.assertEqual(fast["principle_audit"]["overall"], "pass")
        # Missing proof fails closed with unverified_no_dogfood_proof.
        miss = evaluate_dogfood_proof_binding(
            capability_id="cap-a", artifact_anchor_commit=None, proof_anchor_commit=None,
            head_commit=head, is_ancestor_with_empty_diff=False,
            tree_sha_artifact=None, tree_sha_proof=None, tree_sha_live=None,
        )
        self.assertEqual(miss["status"], "unverified_no_dogfood_proof")
        # Bootstrap first run is non-circular.
        boot = run_long_horizon_lookback(
            repo, mode="full", bootstrap_first_run=True,
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        self.assertEqual(boot["status"], "pass")
        self.assertEqual(boot["exit_code"], 0)
        redacted = redact_snapshot_for_viewer({"lookback_summary": boot})
        self.assertEqual(redacted["lookback_summary"]["principle_alignment"], "pass")
        self.assertNotIn("report_path", redacted["lookback_summary"])
        # Regression: external non-SynodX repo with runtime deps must NOT trigger runtime_dependencies_nonempty.
        ext_repo = self.base / "repo-ext-deps"
        _init_git_repo(ext_repo)
        self._activate(ext_repo)
        (ext_repo / "pyproject.toml").write_text(
            '[project]\nname = "external-app"\ndependencies = ["numpy>=1.26"]\n', encoding="utf-8")
        ext_rep = run_long_horizon_lookback(
            ext_repo, mode="full", bootstrap_first_run=True,
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        self.assertEqual(ext_rep["status"], "pass", ext_rep["findings"])
        self.assertEqual(ext_rep["exit_code"], 0)
        # Conversely, a SynodX repo with non-empty runtime deps MUST fail closed.
        (repo / "synodx" / "interfaces" / "governance").mkdir(parents=True, exist_ok=True)
        (repo / "synodx" / "interfaces" / "governance" / "arch_layer_catalog.py").write_text("# cat\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "synodx"\ndependencies = ["requests"]\n', encoding="utf-8")
        syn_bad = run_long_horizon_lookback(
            repo, mode="fast", global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        self.assertEqual(syn_bad["status"], "drift")
        self.assertTrue(any(f["code"] == "runtime_dependencies_nonempty" for f in syn_bad["findings"]))

    def test_batch1_audit_regressions_r1_01_to_sup1_2(self):
        from synodx.orchestration.sessions.handoff_pack_service import (
            emit_handoff_pack, handoff_pack_path, verify_rotation_packs_for_records,
        )
        from synodx.policy.config.layered_config_manager import apply_config_patch, load_effective_config
        from synodx.policy.config.owner_elevation_guard import issue_owner_chain_recovery_proof
        from unittest import mock

        # R1-01: First Git project write preserves legacy non-mode fields without granting active.
        r1 = self.base / "repo-r1-01"
        _init_git_repo(r1)
        leg = r1 / "coordination" / "project-config.json"
        leg.parent.mkdir(parents=True, exist_ok=True)
        leg.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "managed-legacy",
            "mode": "active", "exclude_models": ["bad-model"],
        }), encoding="utf-8")
        applied = apply_config_patch(
            r1, {"quorum_min_reviewers": 3}, target_scope="project",
            expected_sha256=None, global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        eff = applied["effective_config"]["effective"]
        self.assertEqual(eff["mode"], "observe")
        self.assertEqual(eff["project_id"], "managed-legacy")
        self.assertEqual(eff["exclude_models"], ["bad-model"])

        # R1-03: Rotation pack path uses h_path.parent / "packs" (never .git/.synodx).
        h_path = r1 / ".git" / "synodx" / "handshakes" / "role-handshakes.json"
        h_path.parent.mkdir(parents=True, exist_ok=True)
        pack_doc = {"schema": "handoff-pack/1", "handshake_id": "hs-rot-r103"}
        rec = {"pending_rotation_intent": {"handoff_pack_specs": [{"handshake_id": "hs-rot-r103", "pack": pack_doc}]}}
        verify_rotation_packs_for_records(h_path, [rec])
        self.assertTrue(handoff_pack_path(r1, "hs-rot-r103").is_file())
        self.assertFalse((r1 / ".git" / ".synodx").exists())

        # R1-04: Distinct to_role / write_set produce distinct pack handshake_ids.
        self._activate(r1, "managed-legacy")
        p1 = emit_handoff_pack(r1, to_role="role-a", summary="same", write_set=["a.py"], global_config_path=self.global_cfg)
        p2 = emit_handoff_pack(r1, to_role="role-b", summary="same", write_set=["b.py"], global_config_path=self.global_cfg)
        self.assertNotEqual(p1["handshake_id"], p2["handshake_id"])

        # R1-05 + SUP-1 #1: emit failure enters reconcile_required and expires cleanly on watch.
        now = int(time.time())
        c = arm_session_chain(r1, upstream_handshake_id="hs-r105", target_to_role="impl",
                              summary="s", write_set=["x.py"], ttl_sec=10, now_ts=now,
                              global_config_path=self.global_cfg, owner_key_path=self.key_path)
        with mock.patch("synodx.orchestration.sessions.session_chain_service.emit_handoff_pack", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                advance_session_chain(r1, c["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                                      now_ts=now + 1, global_config_path=self.global_cfg, owner_key_path=self.key_path)
        expired = advance_session_chain(r1, c["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                                        now_ts=now + 20, global_config_path=self.global_cfg, owner_key_path=self.key_path)
        self.assertEqual((expired["state"], expired["hold_active"]), ("expired", False))

        # SUP-1 #2: Pre-expiry owner recovery on uncommitted chain NEVER fabricates advanced.
        c_rec = arm_session_chain(r1, upstream_handshake_id="hs-sup2", target_to_role="impl",
                                  summary="s", write_set=["y.py"], ttl_sec=300, now_ts=now,
                                  global_config_path=self.global_cfg, owner_key_path=self.key_path)
        with mock.patch("synodx.orchestration.sessions.session_chain_service.emit_handoff_pack", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                advance_session_chain(r1, c_rec["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                                      now_ts=now + 1, global_config_path=self.global_cfg, owner_key_path=self.key_path)
        proof = issue_owner_chain_recovery_proof(
            r1, chain_id=c_rec["chain_id"], hop=int(c_rec["hop"]),
            operation_key=c_rec["operation_key"], intent_id=c_rec["intent_id"],
            intent_digest=c_rec["intent_digest"], now_ts=now + 5, key_path=self.key_path,
        )
        recovered = reconcile_session_chain(
            r1, c_rec["chain_id"], recorded_result=None, owner_proof=proof,
            now_ts=now + 5, owner_key_path=self.key_path,
        )
        self.assertEqual(recovered["state"], "escalation_required")
        self.assertFalse(recovered["hold_active"])
        self.assertIsNone(recovered.get("side_effect_result"))

        # R1-06: Project identity mismatch blocks advancing old chain.
        r6 = self.base / "repo-r1-06"
        _init_git_repo(r6)
        self._activate(r6, "proj-orig")
        c6 = arm_session_chain(r6, upstream_handshake_id="hs-r106", target_to_role="impl",
                               summary="s", write_set=["z.py"], ttl_sec=300, now_ts=now,
                               global_config_path=self.global_cfg, owner_key_path=self.key_path)
        self._activate(r6, "proj-rebound")
        with self.assertRaises(SessionChainPolicyError) as ctx:
            advance_session_chain(r6, c6["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
                                  now_ts=now + 1, global_config_path=self.global_cfg, owner_key_path=self.key_path)
        self.assertEqual(ctx.exception.code, "chain_project_identity_mismatch")

    def test_reaudit_regressions_r1_01_05_07(self):
        from unittest import mock
        from synodx.orchestration.sessions.session_chain_service import watch_session_chain_once
        from synodx.policy.config.domain_role_pack_policy import DomainRolePackError, validate_and_merge_role_pack
        from synodx.policy.config.layered_config_manager import apply_config_patch, load_effective_config, preview_config_patch

        # R1-01 Dashboard explicit default authoritative path still inherits legacy non-mode fields + matches digest.
        r1 = self.base / "repo-r1-01-dash"
        _init_git_repo(r1)
        leg = r1 / "coordination" / "project-config.json"
        leg.parent.mkdir(parents=True, exist_ok=True)
        leg.write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "legacy-dash",
            "mode": "active", "exclude_models": ["bad-dash-model"],
        }), encoding="utf-8")
        default_auth_path = r1 / ".git" / "synodx" / "project-config.json"
        v_none = load_effective_config(r1, global_config_path=self.global_cfg)
        v_expl = load_effective_config(r1, global_config_path=self.global_cfg, project_config_path=default_auth_path)
        self.assertEqual(v_none["effective_digest"], v_expl["effective_digest"])
        prev = preview_config_patch(r1, {"quorum_min_reviewers": 3}, global_config_path=self.global_cfg, project_config_path=default_auth_path)
        self.assertEqual(prev["base_effective_digest"], v_none["effective_digest"])
        applied = apply_config_patch(
            r1, {"quorum_min_reviewers": 3}, expected_sha256=None,
            expected_effective_digest=v_none["effective_digest"],
            global_config_path=self.global_cfg, project_config_path=default_auth_path,
        )
        self.assertEqual(applied["effective_config"]["effective"]["project_id"], "legacy-dash")
        self.assertEqual(applied["effective_config"]["effective"]["exclude_models"], ["bad-dash-model"])
        self.assertEqual(applied["effective_config"]["effective"]["mode"], "observe")

        # R1-05 / SUP-1 #1: Pack committed on disk, final ledger CAS fails -> watch alone recovers to advanced!
        self._activate(r1, "legacy-dash")
        now = int(time.time())
        c_crash = arm_session_chain(
            r1, upstream_handshake_id="hs-crash-disk", target_to_role="impl",
            summary="crash", write_set=["c.py"], ttl_sec=10, now_ts=now,
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        crashed = advance_session_chain(
            r1, c_crash["chain_id"], protocol_terminal=True, quiet_elapsed_sec=10,
            simulate_crash_before_post_cas=True, now_ts=now + 1,
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        self.assertEqual(crashed["state"], "advancing")
        real_read_bytes = Path.read_bytes
        io_once = {"done": False}
        def flaky_read_bytes(p):
            if p.name == f"{crashed_hid}.json" and not io_once["done"]:
                io_once["done"] = True
                raise PermissionError("busy")
            return real_read_bytes(p)
        crashed_hid = crashed["side_effect_result"]["handshake_id"]
        with mock.patch.object(Path, "read_bytes", flaky_read_bytes):
            still_held = watch_session_chain_once(
                r1, c_crash["chain_id"], timeout_sec=0.05, now_ts=now + 50,
                global_config_path=self.global_cfg, owner_key_path=self.key_path,
            )
        self.assertEqual(still_held["state"], "advancing")
        self.assertTrue(still_held["hold_active"])
        recovered = watch_session_chain_once(
            r1, c_crash["chain_id"], timeout_sec=0.1, now_ts=now + 51,
            global_config_path=self.global_cfg, owner_key_path=self.key_path,
        )
        self.assertEqual(recovered["state"], "advanced")
        self.assertTrue(recovered["reconciled_after_expiry"])
        self.assertFalse(recovered["hold_active"])

        # R1-07: Explicit min_tier: null in overlay MUST raise role_pack_overlay_tier_weakening_forbidden.
        base_pack = {"schema": "domain-role-pack/1", "pack_id": "p", "roles": [
            {"role_id": "eng.rev", "slot_kind": "reviewer", "permission_ceiling": "readonly", "min_tier": "tier_s1"},
        ]}
        bad_overlay = {"schema": "domain-role-pack/1", "roles": [{"role_id": "eng.rev", "min_tier": None}]}
        with self.assertRaises(DomainRolePackError) as tier_err:
            validate_and_merge_role_pack(base_pack, overlay_pack=bad_overlay)
        self.assertEqual(tier_err.exception.code, "role_pack_overlay_tier_weakening_forbidden")

    def test_reaudit_regression_r1_08_and_stat_perm(self):
        from unittest import mock
        from synodx.orchestration.mobile.mobile_task_turn_store import _read_turn, TaskTurnError
        from synodx.orchestration.sessions.handoff_pack_service import recover_handoff_pack_ref
        from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
        from synodx.runtime.paths import resolve_project_runtime_dir

        # R1-08: Real Path.read_text PermissionError on staged turn is retryable via tick_once() without restart!
        now = int(time.time())
        ra = self.base / "repo-r1-08"
        rev_ra = _init_git_repo(ra)
        self._activate(ra, "proj-r108")
        turn_ra = create_task_turn(
            ra, prompt="r", mode="ask", actor_id="s1", preferred_pool="p1",
            revision=rev_ra, turn_id="trn-r108-perm", initial_status="queued",
            extra_fields={"project_id": "proj-r108", "session_id": "s1", "intent_id": "int-r108",
                          "paused_deferred": True, "pause_reason": "intent_pending_commit"},
        )
        ledger = resolve_project_runtime_dir(ra) / "session-ledger.json"
        save_session_ledger(ledger, {"schema": "session-thread-ledger/1", "sessions": {}, "intents": [
            {"intent_id": "int-r108", "requester_session_id": "s1", "project_id": "proj-r108",
             "permission_set": "readonly", "status": "enqueued", "enqueued_turn_id": turn_ra["turn_id"]},
        ]})
        hub = UnifiedSchedulerHub(
            ra, project_entries=[{"project_id": "proj-r108", "target_root": str(ra), "mode": "active"}],
            config_paths={"global_config_path": self.global_cfg}, session_ledger_path=ledger,
        )
        real_read_text = Path.read_text
        perm_state = {"count": 0}
        def flaky_read_text(p, *args, **kwargs):
            if p.name == "trn-r108-perm.json" and perm_state["count"] == 0:
                perm_state["count"] += 1
                raise PermissionError("sharing violation")
            return real_read_text(p, *args, **kwargs)
        with mock.patch.object(Path, "read_text", flaky_read_text):
            hub._run_startup_staged_reconcile()
            self.assertEqual(get_task_turn(ra, "trn-r108-perm")["pause_reason"], "intent_pending_commit")
            hub.tick_once()
        self.assertIsNone(get_task_turn(ra, "trn-r108-perm")["pause_reason"])
        self.assertFalse(get_task_turn(ra, "trn-r108-perm")["paused_deferred"])
        # Python 3.14-safe stat() PermissionError check on _read_turn & recover_handoff_pack_ref.
        real_stat = Path.stat
        def stat_perm(p, *a, **kw):
            if p.name in ("trn-r108-perm.json", "hs-stat-perm.json"):
                raise PermissionError("stat denied")
            return real_stat(p, *a, **kw)
        with mock.patch.object(Path, "stat", stat_perm):
            with self.assertRaises(TaskTurnError) as te:
                _read_turn(ra / "trn-r108-perm.json", strict_corrupt=True)
            self.assertIsInstance(te.exception.__cause__, PermissionError)
            with self.assertRaises(RoleHandshakePolicyError) as he:
                recover_handoff_pack_ref(ra, expected_handshake_id="hs-stat-perm", operation_key="op",
                                         project_id="proj-r108", to_role="impl", baseline_commit="a" * 40,
                                         write_set=[], fallback_ts=now)
            self.assertEqual(he.exception.code, "handoff_pack_unreadable")


if __name__ == "__main__":
    unittest.main()
