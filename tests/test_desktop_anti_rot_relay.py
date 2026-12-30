"""Acceptance tests (R01-R09) for Desktop Session Anti-Rot Gate & Fresh-Session Continuation Relay."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request, serve_mcp_stdio
from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.orchestration.sessions import desktop_session_registration, desktop_session_relay
from synodx.orchestration.sessions.desktop_session_relay import resolve_relay_manifest_path
from synodx.orchestration.sessions.desktop_handshake_service import (
    list_handshake_inbox,
    offer_handshake,
    register_desktop_session,
    rotate_desktop_session,
    transition_handshake,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    load_handshake_ledger,
)
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger
from tests.test_desktop_trellis_handshake import (
    _init_git_repo_with_trellis,
    _write_authoritative_audit_chain,
)


def _configure_anti_rot_repo(base: Path, **policy_overrides: object) -> tuple[Path, str]:
    repo, head = _init_git_repo_with_trellis(base)
    rt_dir = repo / ".git" / "synodx"
    cfg_path = rt_dir / "project-config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["session_rotation_policy"] = {
        "enabled": True,
        "rotate_on_stage_boundary": True,
        "max_session_turns": 24,
        "max_session_wall_sec": 3600,
        "max_context_ratio": 0.72,
        "max_request_bytes": 4_194_304,
        "stall_convergence_threshold": 2,
        **policy_overrides,
    }
    cfg_path.write_bytes((json.dumps(cfg) + "\n").encode("utf-8"))
    disc_path = rt_dir / "discovered-models.json"
    disc = json.loads(disc_path.read_text(encoding="utf-8"))
    disc["models"].append(
        {"pool": "deepseek-pool", "model_id": "deepseek-r2", "origin_family": "deepseek-ai"}
    )
    disc_path.write_bytes((json.dumps(disc) + "\n").encode("utf-8"))
    return repo, head


def _mcp(repo: Path, tool_name: str, args: dict) -> tuple[bool, dict]:
    resp = handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"project_root": str(repo), **args}},
        },
        project_root=repo,
    )
    assert resp is not None
    result = resp["result"]
    payload = json.loads(result["content"][0]["text"])
    return not bool(result.get("isError")), payload


class DesktopAntiRotRelayAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._owner_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._owner_tmp.cleanup)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, Path(self._owner_tmp.name))
    def test_r01_r02_stage_boundary_and_pressure_gate_without_inflight_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp))
            ok_c, reg_c = _mcp(repo, "coop_session_register", {
                "session_id": "coord-discuss", "pool": "claude-pool",
                "model": "claude-opus-4-6", "interaction_mode": "discuss",
            })
            ok_w, reg_w = _mcp(repo, "coop_session_register", {
                "session_id": "worker-code-1", "pool": "antigravity-pool",
                "model": "gemini-4-carbon-high", "interaction_mode": "code",
            })
            self.assertTrue(ok_c and ok_w)
            self.assertIsNotNone(reg_c["rotation_auth_token"])
            self.assertIsNotNone(reg_w["rotation_auth_token"])

            # Readonly discuss coordinator is exempt from single-WP stage_boundary across multiple offers.
            ok1, hs1 = _mcp(repo, "coop_handshake_offer", {
                "kind": "wp_delegation", "from_session_id": "coord-discuss", "to_role": "impl",
                "idempotency_key": "wp1", "summary": "Implement WP-01",
                "input_baseline_revision": head, "trellis_task": "feat-alpha", "wp_id": "WP-01",
            })
            ok2, hs2 = _mcp(repo, "coop_handshake_offer", {
                "kind": "wp_delegation", "from_session_id": "coord-discuss", "to_role": "impl",
                "idempotency_key": "wp2", "summary": "Implement WP-02",
                "input_baseline_revision": head, "trellis_task": "feat-alpha", "wp_id": "WP-02",
            })
            self.assertTrue(ok1 and ok2)

            # Worker acks WP-01 (0.50 < 0.72), then crosses pressure cap (0.95) mid-flight and MUST still deliver!
            ok_ack1, _ = _mcp(repo, "coop_handshake_transition", {
                "handshake_id": hs1["handshake_id"], "action": "ack",
                "actor_session_id": "worker-code-1", "actor_role": "impl",
                "expected_revision": 1, "observed_context_ratio": 0.50,
            })
            self.assertTrue(ok_ack1)
            (repo / "src" / "backend.py").write_bytes(b"v = 2\n")
            snap1 = compute_working_tree_anchor(repo, ["src/backend.py"])["working_tree_sha256"]
            ok_del1, del1 = _mcp(repo, "coop_handshake_transition", {
                "handshake_id": hs1["handshake_id"], "action": "deliver",
                "actor_session_id": "worker-code-1", "expected_revision": 2,
                "output_snapshot_sha256": snap1, "response_notes": "WP-01 delivered cleanly",
                "observed_context_ratio": 0.95,
            })
            self.assertTrue(ok_del1, del1)

            # Re-registering does NOT mint a second token or reset stage_boundary/pressure counters.
            ok_re, reg_re = _mcp(repo, "coop_session_register", {
                "session_id": "worker-code-1", "pool": "antigravity-pool",
                "model": "gemini-4-carbon-high", "interaction_mode": "code",
                "observed_context_ratio": 0.10,
            })
            self.assertTrue(ok_re)
            self.assertIsNone(reg_re["rotation_auth_token"])

            # Claiming a 2nd WP on the same worker is mechanically blocked by stage_boundary + context_ratio_limit.
            ok_ack2, err_ack2 = _mcp(repo, "coop_handshake_transition", {
                "handshake_id": hs2["handshake_id"], "action": "ack",
                "actor_session_id": "worker-code-1", "actor_role": "impl", "expected_revision": 1,
            })
            self.assertFalse(ok_ack2)
            self.assertIn("desktop_session_rotation_required", err_ack2["error"])

            # High pressure on discuss coordinator blocks new offer, while coop_session_rotate remains unblocked.
            ok_off3, err_off3 = _mcp(repo, "coop_handshake_offer", {
                "kind": "review_request", "from_session_id": "coord-discuss", "to_role": "rev",
                "idempotency_key": "rev3", "summary": "Over-budget offer",
                "input_baseline_revision": head, "observed_context_ratio": 0.96,
            })
            self.assertFalse(ok_off3)
            self.assertIn("desktop_session_rotation_required", err_off3["error"])

    def test_r03_unauthorized_and_unattested_mid_wp_rotations_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp), rotate_on_stage_boundary=False)
            register_desktop_session(
                repo, session_id="coord-c1", pool="claude-pool",
                model="claude-opus-4-6", interaction_mode="discuss",
            )
            reg_w = register_desktop_session(
                repo, session_id="worker-a", pool="antigravity-pool",
                model="gemini-4-carbon-high", interaction_mode="code",
            )
            hs2 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="coord-c1", to_role="impl",
                idempotency_key="k2", summary="WP2", input_baseline_revision=head, write_set=["src/ui.py"],
            )
            transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="ack",
                actor_session_id="worker-a", actor_role="impl", expected_revision=1,
            )
            transition_handshake(
                repo, handshake_id=hs2["handshake_id"], action="request_input",
                actor_session_id="worker-a", expected_revision=2, question="Use modal or drawer?",
            )
            for kwargs, code in (
                ({"rotation_auth_token": "wrong"}, "rotation_unauthorized"),
                ({"rotation_auth_token": reg_w["rotation_auth_token"]}, "rotation_expected_revisions_required"),
                ({"rotation_auth_token": reg_w["rotation_auth_token"],
                  "expected_handshake_revisions": {hs2["handshake_id"]: 3}}, "rotation_requires_writer_stop_attestation"),
            ):
                with self.assertRaises(RoleHandshakePolicyError) as ctx:
                    rotate_desktop_session(
                        repo, old_session_id="worker-a", idempotency_key="rot-w1",
                        handoff_summary="Paused waiting on UI layout answer.", **kwargs,
                    )
                self.assertEqual(ctx.exception.code, code)

    def test_r03_r04_mid_wp_input_required_rotation_taint_union_and_delivered_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp), rotate_on_stage_boundary=False)
            reg_c = register_desktop_session(
                repo, session_id="coord-c1", pool="claude-pool", model="claude-opus-4-6", interaction_mode="discuss",
            )
            reg_w = register_desktop_session(
                repo, session_id="worker-a", pool="antigravity-pool", model="gemini-4-carbon-high", interaction_mode="code",
            )
            self.assertIsNotNone(reg_c["rotation_auth_token"])
            hs1 = offer_handshake(repo, kind="wp_delegation", from_session_id="coord-c1", to_role="impl",
                                  idempotency_key="k1", summary="WP1", input_baseline_revision=head, write_set=["src/backend.py"])
            hs2 = offer_handshake(repo, kind="wp_delegation", from_session_id="coord-c1", to_role="impl",
                                  idempotency_key="k2", summary="WP2", input_baseline_revision=head, write_set=["src/ui.py"])
            transition_handshake(repo, handshake_id=hs1["handshake_id"], action="ack",
                                 actor_session_id="worker-a", actor_role="impl", expected_revision=1)
            (repo / "src" / "backend.py").write_bytes(b"v = 10\n")
            s1 = compute_working_tree_anchor(repo, ["src/backend.py"])["working_tree_sha256"]
            transition_handshake(repo, handshake_id=hs1["handshake_id"], action="deliver",
                                 actor_session_id="worker-a", expected_revision=2, output_snapshot_sha256=s1)
            transition_handshake(repo, handshake_id=hs2["handshake_id"], action="ack",
                                 actor_session_id="worker-a", actor_role="impl", expected_revision=1)
            transition_handshake(repo, handshake_id=hs2["handshake_id"], action="request_input",
                                 actor_session_id="worker-a", expected_revision=2, question="Use modal or drawer?")
            pkt = rotate_desktop_session(
                repo, old_session_id="worker-a", rotation_auth_token=reg_w["rotation_auth_token"],
                idempotency_key="rot-w1", handoff_summary="Paused waiting on UI layout answer.",
                writer_stopped_attested=True, expected_handshake_revisions={hs2["handshake_id"]: 3},
            )
            rec1 = _write_authoritative_audit_chain(repo, ["src/backend.py"], run_tag="wp1-audit")
            acc1 = transition_handshake(repo, handshake_id=hs1["handshake_id"], action="respond",
                                        actor_session_id="coord-c1", expected_revision=3, verdict="accepted", review_receipt_path=str(rec1))
            self.assertEqual(acc1["state"], "accepted")
            next_w, relay_hid = pkt["next_session_id"], pkt["relay_handshake_ids"][0]
            register_desktop_session(repo, session_id=next_w, pool="deepseek-pool", model="deepseek-r2",
                                     interaction_mode="code", handoff_grant_token=pkt["handoff_grant_token"])
            acked = transition_handshake(repo, handshake_id=relay_hid, action="ack",
                                         actor_session_id=next_w, actor_role="impl", expected_revision=1)
            self.assertEqual((acked["state"], acked["pending_question_id"]), ("input_required", "q-1"))
            transition_handshake(repo, handshake_id=relay_hid, action="supply_input",
                                 actor_session_id="coord-c1", expected_revision=2, question_id="q-1", supplied_input="Use drawer.")
            (repo / "src" / "ui.py").write_bytes(b"u = 'drawer'\n")
            s2 = compute_working_tree_anchor(repo, ["src/ui.py"])["working_tree_sha256"]
            transition_handshake(repo, handshake_id=relay_hid, action="deliver",
                                 actor_session_id=next_w, expected_revision=3, output_snapshot_sha256=s2)
            bad_rec = _write_authoritative_audit_chain(
                repo, ["src/ui.py"], run_tag="tainted-audit",
                seats=(("REVIEW-1", "antigravity-pool", "gemini-4-carbon-high", "google-gemini", "PASS"),
                       ("SUP-1", "grok-pool", "grok-4.7", "xai-grok", "SUPPORT")),
            )
            with self.assertRaises(RoleHandshakePolicyError) as t_ctx:
                transition_handshake(repo, handshake_id=relay_hid, action="respond", actor_session_id="coord-c1",
                                     expected_revision=4, verdict="accepted", review_receipt_path=str(bad_rec))
            self.assertEqual(t_ctx.exception.code, "handshake_review_family_tainted")
            good_rec = _write_authoritative_audit_chain(repo, ["src/ui.py"], run_tag="clean-audit")
            acc2 = transition_handshake(repo, handshake_id=relay_hid, action="respond", actor_session_id="coord-c1",
                                        expected_revision=4, verdict="accepted", review_receipt_path=str(good_rec))
            self.assertEqual(acc2["state"], "accepted")

    def test_r09_grant_token_hijack_escalation_and_replay_defenses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _configure_anti_rot_repo(Path(tmp))
            c1 = register_desktop_session(repo, session_id="c1-lead", pool="claude-pool",
                                          model="claude-opus-4-6", interaction_mode="discuss")
            p1 = rotate_desktop_session(repo, old_session_id="c1-lead", rotation_auth_token=c1["rotation_auth_token"],
                                        idempotency_key="c1-rot", handoff_summary="Handing coordinator over to C2.")
            c2_id, g1 = p1["next_session_id"], p1["handoff_grant_token"]
            for bad_args, expected in (
                ({"interaction_mode": "discuss"}, "handoff_grant_token_required"),
                ({"interaction_mode": "discuss", "handoff_grant_token": "forged"}, "invalid_handoff_grant_token"),
                ({"interaction_mode": "code", "handoff_grant_token": g1}, "permission_escalation_denied"),
            ):
                with self.assertRaises(RoleHandshakePolicyError) as g_ctx:
                    register_desktop_session(repo, session_id=c2_id, pool="antigravity-pool",
                                             model="gemini-4-carbon-high", **bad_args)
                self.assertEqual(g_ctx.exception.code, expected)
            register_desktop_session(repo, session_id=c2_id, pool="antigravity-pool", model="gemini-4-carbon-high",
                                     interaction_mode="discuss", handoff_grant_token=g1)
            with self.assertRaises(RoleHandshakePolicyError) as hijack_ctx:
                register_desktop_session(repo, session_id=c2_id, pool="claude-pool", model="claude-opus-4-6",
                                         interaction_mode="discuss", handoff_grant_token=g1)
            self.assertEqual(hijack_ctx.exception.code, "session_identity_conflict")
            re_c2 = register_desktop_session(repo, session_id=c2_id, pool="antigravity-pool",
                                             model="gemini-4-carbon-high", interaction_mode="discuss")
            self.assertIsNone(re_c2["rotation_auth_token"])
            with self.assertRaises(RoleHandshakePolicyError) as replay_ctx:
                register_desktop_session(repo, session_id=c2_id, pool="antigravity-pool", model="gemini-4-carbon-high",
                                         interaction_mode="discuss", handoff_grant_token=g1)
            self.assertEqual(replay_ctx.exception.code, "handoff_grant_already_consumed")

    def test_r05_r09_three_hop_coordinator_relay_grant_security_and_cumulative_taint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp))
            c1 = register_desktop_session(repo, session_id="c1-lead", pool="claude-pool",
                                          model="claude-opus-4-6", interaction_mode="discuss")
            register_desktop_session(repo, session_id="w1-dev", pool="deepseek-pool",
                                     model="deepseek-r2", interaction_mode="code")
            hs = offer_handshake(repo, kind="wp_delegation", from_session_id="c1-lead", to_role="dev",
                                 idempotency_key="hop-wp", summary="Multi-hop coordinator test",
                                 input_baseline_revision=head, write_set=["src/backend.py"])
            transition_handshake(repo, handshake_id=hs["handshake_id"], action="ack",
                                 actor_session_id="w1-dev", actor_role="dev", expected_revision=1)
            transition_handshake(repo, handshake_id=hs["handshake_id"], action="request_input",
                                 actor_session_id="w1-dev", expected_revision=2, question="Timeout budget?")
            p1 = rotate_desktop_session(repo, old_session_id="c1-lead", rotation_auth_token=c1["rotation_auth_token"],
                                        idempotency_key="c1-rot", handoff_summary="Handing coordinator over to C2.")
            c2_id = p1["next_session_id"]
            c2 = register_desktop_session(repo, session_id=c2_id, pool="antigravity-pool", model="gemini-4-carbon-high",
                                          interaction_mode="discuss", handoff_grant_token=p1["handoff_grant_token"])
            p2 = rotate_desktop_session(repo, old_session_id=c2_id, rotation_auth_token=c2["rotation_auth_token"],
                                        idempotency_key="c2-rot", handoff_summary="Handing coordinator over to C3.")
            c3_id = p2["next_session_id"]
            register_desktop_session(repo, session_id=c3_id, pool="claude-pool", model="claude-sonnet-4-6",
                                     interaction_mode="discuss", handoff_grant_token=p2["handoff_grant_token"])
            for stale_sid in ("c1-lead", c2_id):
                with self.assertRaises(RoleHandshakePolicyError) as s_ctx:
                    transition_handshake(repo, handshake_id=hs["handshake_id"], action="supply_input",
                                         actor_session_id=stale_sid, expected_revision=3, question_id="q-1", supplied_input="30s")
                self.assertEqual(s_ctx.exception.code, "actor_session_superseded")
            transition_handshake(repo, handshake_id=hs["handshake_id"], action="supply_input",
                                 actor_session_id=c3_id, expected_revision=3, question_id="q-1", supplied_input="30s")
            (repo / "src" / "backend.py").write_bytes(b"timeout = 30\n")
            snap = compute_working_tree_anchor(repo, ["src/backend.py"])["working_tree_sha256"]
            transition_handshake(repo, handshake_id=hs["handshake_id"], action="deliver",
                                 actor_session_id="w1-dev", expected_revision=4, output_snapshot_sha256=snap)
            tainted_rec = _write_authoritative_audit_chain(
                repo, ["src/backend.py"], run_tag="c2-taint-check",
                seats=(("REVIEW-1", "antigravity-pool", "gemini-4-carbon-high", "google-gemini", "PASS"),
                       ("SUP-1", "grok-pool", "grok-4.7", "xai-grok", "SUPPORT")),
            )
            with self.assertRaises(RoleHandshakePolicyError) as t_err:
                transition_handshake(repo, handshake_id=hs["handshake_id"], action="respond", actor_session_id=c3_id,
                                     expected_revision=5, verdict="accepted", review_receipt_path=str(tainted_rec))
            self.assertEqual(t_err.exception.code, "handshake_review_family_tainted")
            clean_rec = _write_authoritative_audit_chain(repo, ["src/backend.py"], run_tag="c3-clean")
            done = transition_handshake(repo, handshake_id=hs["handshake_id"], action="respond", actor_session_id=c3_id,
                                        expected_revision=5, verdict="accepted", review_receipt_path=str(clean_rec))
            self.assertEqual(done["state"], "accepted")

    def test_r06_utf8_4096b_budget_manifest_externalization_cot_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _configure_anti_rot_repo(Path(tmp))
            ok_reg, reg = _mcp(repo, "coop_session_register", {
                "session_id": "utf8-sess", "pool": "claude-pool",
                "model": "claude-opus-4-6", "interaction_mode": "discuss",
            })
            self.assertTrue(ok_reg)
            tok = reg["rotation_auth_token"]

            ok_cot, err_cot = _mcp(repo, "coop_session_rotate", {
                "old_session_id": "utf8-sess", "rotation_auth_token": tok,
                "idempotency_key": "cot-try", "handoff_summary": "<think>hidden CoT</think>Done",
            })
            self.assertFalse(ok_cot)
            self.assertIn("handshake_raw_cot_forbidden", err_cot["error"])

            huge_summary = "桌面长程会话无损交接验证🚀" * 260
            ok_rot, pkt = _mcp(repo, "coop_session_rotate", {
                "old_session_id": "utf8-sess", "rotation_auth_token": tok,
                "idempotency_key": "utf8-rot-1", "handoff_summary": huge_summary,
            })
            self.assertTrue(ok_rot, pkt)
            self.assertTrue(pkt["summary_truncated"])
            self.assertLessEqual(pkt["resume_prompt_bytes"], 4096)
            self.assertEqual(len(pkt["resume_prompt"].encode("utf-8")), pkt["resume_prompt_bytes"])
            self.assertNotIn("\ufffd", pkt["resume_prompt"])
            m_ref = pkt["manifest_ref"]
            self.assertIsNotNone(m_ref)
            m_file = resolve_relay_manifest_path(repo, m_ref)
            self.assertEqual(hashlib.sha256(m_file.read_bytes()).hexdigest(), m_ref["sha256"])
            self.assertEqual(json.loads(m_file.read_text(encoding="utf-8"))["full_summary"], huge_summary)

            # B3-R2-03: verify real linked Git worktree (.git is a file) resolves manifest_ref accurately!
            wt_dir = Path(tmp) / "linked-wt"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "wt-rel", str(wt_dir)], check=True, capture_output=True)
            self.assertTrue((wt_dir / ".git").is_file())
            ok_wt_r, wt_reg = _mcp(wt_dir, "coop_session_register", {
                "session_id": "wt-sess", "pool": "claude-pool", "model": "claude-opus-4-6", "interaction_mode": "discuss",
            })
            self.assertTrue(ok_wt_r)
            ok_wt_rot, wt_pkt = _mcp(wt_dir, "coop_session_rotate", {
                "old_session_id": "wt-sess", "rotation_auth_token": wt_reg["rotation_auth_token"],
                "idempotency_key": "wt-rot-1", "handoff_summary": huge_summary,
            })
            self.assertTrue(ok_wt_rot, wt_pkt)
            wt_m_file = resolve_relay_manifest_path(wt_dir, wt_pkt["manifest_ref"])
            self.assertEqual(hashlib.sha256(wt_m_file.read_bytes()).hexdigest(), wt_pkt["manifest_ref"]["sha256"])

            # Authenticated exact replay returns identical relay packet; mismatched payload / key fails closed.
            ok_rep, pkt_rep = _mcp(repo, "coop_session_rotate", {
                "old_session_id": "utf8-sess", "rotation_auth_token": tok,
                "idempotency_key": "utf8-rot-1", "handoff_summary": huge_summary,
            })
            self.assertTrue(ok_rep)
            self.assertEqual(pkt_rep["next_session_id"], pkt["next_session_id"])
            ok_diff, err_diff = _mcp(repo, "coop_session_rotate", {
                "old_session_id": "utf8-sess", "rotation_auth_token": tok,
                "idempotency_key": "utf8-rot-1", "handoff_summary": "Different summary",
            })
            self.assertFalse(ok_diff)
            self.assertIn("rotation_idempotency_conflict", err_diff["error"])

    def test_r08_crash_recovery_reconciliation_and_concurrent_rotate_vs_ack_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp))
            register_desktop_session(
                repo, session_id="lead-r8", pool="claude-pool",
                model="claude-opus-4-6", interaction_mode="discuss",
            )
            w_crash = register_desktop_session(
                repo, session_id="worker-crash", pool="antigravity-pool",
                model="gemini-4-carbon-high", interaction_mode="code",
            )
            hs1 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="lead-r8", to_role="impl",
                idempotency_key="crash-wp", summary="Crash test", input_baseline_revision=head,
                write_set=["src/backend.py"],
            )
            transition_handshake(
                repo, handshake_id=hs1["handshake_id"], action="ack",
                actor_session_id="worker-crash", actor_role="impl", expected_revision=1,
            )
            orig_reconcile = desktop_session_relay.reconcile_pending_desktop_rotations
            calls = {"n": 0}

            def _crash_on_phase2(s_path: Path, s_ledger: dict, h_path: Path) -> bool:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated_crash_after_session_ledger_commit")
                return orig_reconcile(s_path, s_ledger, h_path)

            with mock.patch.object(desktop_session_relay, "reconcile_pending_desktop_rotations", _crash_on_phase2):
                with self.assertRaises(RuntimeError):
                    rotate_desktop_session(
                        repo, old_session_id="worker-crash",
                        rotation_auth_token=w_crash["rotation_auth_token"],
                        idempotency_key="crash-rot", handoff_summary="Crash mid-cutover",
                        writer_stopped_attested=True,
                        expected_handshake_revisions={hs1["handshake_id"]: 2},
                    )
            s_path = repo / ".git" / "synodx" / "session-ledger.json"
            self.assertFalse(load_session_ledger(s_path)["sessions"]["worker-crash"]["rotation_completed"])
            # Next MCP read/write automatically reconciles phase 2 deterministically!
            ok_inb, inb = _mcp(repo, "coop_handshake_inbox", {"state": "offered"})
            self.assertTrue(ok_inb)
            self.assertTrue(any(item["handshake_id"].startswith("hs-rot-") for item in inb["items"]))
            self.assertTrue(load_session_ledger(s_path)["sessions"]["worker-crash"]["rotation_completed"])
            self.assertEqual(
                load_handshake_ledger(default_handshake_ledger_path(repo))["handshakes"][hs1["handshake_id"]]["claim_occupancy"],
                "released",
            )

            # Concurrent ThreadPoolExecutor race: rotate vs ack on the same worker session.
            w_race = register_desktop_session(
                repo, session_id="worker-race", pool="deepseek-pool",
                model="deepseek-r2", interaction_mode="code",
            )
            hs2 = offer_handshake(
                repo, kind="wp_delegation", from_session_id="lead-r8", to_role="impl",
                idempotency_key="race-wp", summary="Race test", input_baseline_revision=head,
                write_set=["src/ui.py"],
            )
            barrier = threading.Barrier(2)
            res: dict[str, str] = {}

            def _do_rotate() -> None:
                barrier.wait()
                try:
                    rotate_desktop_session(
                        repo, old_session_id="worker-race",
                        rotation_auth_token=w_race["rotation_auth_token"],
                        idempotency_key="race-rot", handoff_summary="Rotate concurrently",
                    )
                    res["rot"] = "ok"
                except RoleHandshakePolicyError as err:
                    res["rot"] = err.code

            def _do_ack() -> None:
                barrier.wait()
                try:
                    transition_handshake(
                        repo, handshake_id=hs2["handshake_id"], action="ack",
                        actor_session_id="worker-race", actor_role="impl", expected_revision=1,
                    )
                    res["ack"] = "ok"
                except RoleHandshakePolicyError as err:
                    res["ack"] = err.code

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1, f2 = pool.submit(_do_rotate), pool.submit(_do_ack)
                f1.result()
                f2.result()
            self.assertNotEqual((res["rot"], res["ack"]), ("ok", "ok"), res)

    def test_b1_b2_persisted_rejected_pressure_and_crash_safe_grant_registration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp))
            c1 = register_desktop_session(
                repo, session_id="c-b1", pool="claude-pool", model="claude-opus-4-6", interaction_mode="discuss",
            )
            register_desktop_session(
                repo, session_id="w-b1", pool="antigravity-pool", model="gemini-4-carbon-high", interaction_mode="code",
            )
            hs = offer_handshake(
                repo, kind="wp_delegation", from_session_id="c-b1", to_role="dev",
                idempotency_key="b1-wp", summary="B1 check", input_baseline_revision=head, write_set=["src/backend.py"],
            )
            # B1: rejected over-budget ack/offer MUST persist pressure so omitting pressure on retry stays blocked!
            for args in ({"observed_context_ratio": 0.95}, {}):
                ok_a, err_a = _mcp(repo, "coop_handshake_transition", {
                    "handshake_id": hs["handshake_id"], "action": "ack",
                    "actor_session_id": "w-b1", "actor_role": "dev", "expected_revision": 1, **args,
                })
                self.assertFalse(ok_a)
                self.assertIn("desktop_session_rotation_required", err_a["error"])
            for args in ({"observed_context_ratio": 0.96}, {}):
                ok_o, err_o = _mcp(repo, "coop_handshake_offer", {
                    "kind": "review_request", "from_session_id": "c-b1", "to_role": "rev",
                    "idempotency_key": "b1-rev", "summary": "Over cap", "input_baseline_revision": head, **args,
                })
                self.assertFalse(ok_o)
                self.assertIn("desktop_session_rotation_required", err_o["error"])

            # B2: invalid native_session_id does NOT burn grant, and crash before phase-2 activation recovers token!
            pkt = rotate_desktop_session(
                repo, old_session_id="c-b1", rotation_auth_token=c1["rotation_auth_token"],
                idempotency_key="b2-rot", handoff_summary="Rotate c-b1",
            )
            c2_id, grant = pkt["next_session_id"], pkt["handoff_grant_token"]
            with self.assertRaises(RoleHandshakePolicyError) as bad_nat:
                register_desktop_session(
                    repo, session_id=c2_id, pool="claude-pool", model="claude-sonnet-4-6",
                    interaction_mode="discuss", handoff_grant_token=grant, native_session_id="",
                )
            self.assertEqual(bad_nat.exception.code, "invalid_native_session_id")
            orig_rec = desktop_session_registration.reconcile_pending_desktop_rotations
            step = {"n": 0}

            def _crash_after_grant_commit(s_path: Path, s_ledger: dict, h_path: Path) -> bool:
                step["n"] += 1
                if step["n"] == 2:
                    raise RuntimeError("crash_before_handshake_activation")
                return orig_rec(s_path, s_ledger, h_path)

            with mock.patch.object(desktop_session_registration, "reconcile_pending_desktop_rotations", _crash_after_grant_commit):
                with self.assertRaises(RuntimeError):
                    register_desktop_session(
                        repo, session_id=c2_id, pool="claude-pool", model="claude-sonnet-4-6",
                        interaction_mode="discuss", handoff_grant_token=grant,
                    )
            recovered = register_desktop_session(
                repo, session_id=c2_id, pool="claude-pool", model="claude-sonnet-4-6",
                interaction_mode="discuss", handoff_grant_token=grant,
            )
            self.assertIsNotNone(recovered["rotation_auth_token"])
            h_rec = load_handshake_ledger(default_handshake_ledger_path(repo))["handshakes"][hs["handshake_id"]]
            self.assertEqual(h_rec["effective_offerer_session_id"], c2_id)

    def test_b3_sup1_fenced_and_delivered_expiry_release_across_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _configure_anti_rot_repo(Path(tmp), rotate_on_stage_boundary=False)
            register_desktop_session(
                repo, session_id="c-b3", pool="claude-pool", model="claude-opus-4-6", interaction_mode="discuss",
            )
            w1 = register_desktop_session(
                repo, session_id="w1-b3", pool="antigravity-pool", model="gemini-4-carbon-high", interaction_mode="code",
            )
            # Path 3A: expired fenced_stop_unproven claim requires stop attestation on rotate and releases cleanly.
            hs_exp = offer_handshake(
                repo, kind="wp_delegation", from_session_id="c-b3", to_role="dev", idempotency_key="exp-1",
                summary="Expire before rotate", input_baseline_revision=head,
                write_set=["src/backend.py"], ttl_seconds=10, now_ts=100,
            )
            transition_handshake(
                repo, handshake_id=hs_exp["handshake_id"], action="ack",
                actor_session_id="w1-b3", actor_role="dev", expected_revision=1, now_ts=101,
            )
            with self.assertRaises(RoleHandshakePolicyError) as unatt:
                rotate_desktop_session(
                    repo, old_session_id="w1-b3", rotation_auth_token=w1["rotation_auth_token"],
                    idempotency_key="r-unatt", handoff_summary="Expired claim", now_ts=120,
                )
            self.assertEqual(unatt.exception.code, "rotation_requires_writer_stop_attestation")
            p1 = rotate_desktop_session(
                repo, old_session_id="w1-b3", rotation_auth_token=w1["rotation_auth_token"],
                idempotency_key="r-att", handoff_summary="Expired claim attested",
                writer_stopped_attested=True, now_ts=121,
            )
            w2_id = p1["next_session_id"]
            w2 = register_desktop_session(
                repo, session_id=w2_id, pool="deepseek-pool", model="deepseek-r2",
                interaction_mode="code", handoff_grant_token=p1["handoff_grant_token"],
            )
            # Path 3B: w2 claims & delivers overlapping write_set, self-rotates over MCP, then TTL expires -> auto-released!
            hs_del = offer_handshake(
                repo, kind="wp_delegation", from_session_id="c-b3", to_role="dev", idempotency_key="del-1",
                summary="Deliver then rotate then expire", input_baseline_revision=head,
                write_set=["src/backend.py"], ttl_seconds=20, now_ts=200,
            )
            transition_handshake(
                repo, handshake_id=hs_del["handshake_id"], action="ack",
                actor_session_id=w2_id, actor_role="dev", expected_revision=1, now_ts=201,
            )
            (repo / "src" / "backend.py").write_bytes(b"v = 99\n")
            snap = compute_working_tree_anchor(repo, ["src/backend.py"])["working_tree_sha256"]
            transition_handshake(
                repo, handshake_id=hs_del["handshake_id"], action="deliver",
                actor_session_id=w2_id, expected_revision=2, output_snapshot_sha256=snap, now_ts=205,
            )
            p2 = rotate_desktop_session(
                repo, old_session_id=w2_id, rotation_auth_token=w2["rotation_auth_token"],
                idempotency_key="r-del", handoff_summary="Delivered and rotating", now_ts=206,
            )
            w3_id = p2["next_session_id"]
            register_desktop_session(
                repo, session_id=w3_id, pool="antigravity-pool", model="gemini-4-carbon-high",
                interaction_mode="code", handoff_grant_token=p2["handoff_grant_token"],
            )
            list_handshake_inbox(repo, include_terminal=True, now_ts=250)
            hs_next = offer_handshake(
                repo, kind="wp_delegation", from_session_id="c-b3", to_role="dev", idempotency_key="del-2",
                summary="Re-claim after post-rotation expiry", input_baseline_revision=head,
                write_set=["src/backend.py"], now_ts=251,
            )
            reclaimed = transition_handshake(
                repo, handshake_id=hs_next["handshake_id"], action="ack",
                actor_session_id=w3_id, actor_role="dev", expected_revision=1, now_ts=252,
            )
            self.assertEqual(reclaimed["claim_occupancy"], "held")

    def test_b2_r2_invalid_pressure_prevalidation_and_broken_pipe_mcp_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _configure_anti_rot_repo(Path(tmp))
            s_path = repo / ".git" / "synodx" / "session-ledger.json"
            # B2-R2-01: invalid pressure on initial registration must NOT persist partial session!
            ok_bad1, err_bad1 = _mcp(repo, "coop_session_register", {
                "session_id": "init-p", "pool": "claude-pool", "model": "claude-opus-4-6",
                "interaction_mode": "discuss", "observed_context_ratio": 95,
            })
            self.assertFalse(ok_bad1)
            self.assertIn("invalid_observed_context_ratio", err_bad1["error"])
            self.assertNotIn("init-p", load_session_ledger(s_path)["sessions"])
            ok_good1, reg1 = _mcp(repo, "coop_session_register", {
                "session_id": "init-p", "pool": "claude-pool", "model": "claude-opus-4-6",
                "interaction_mode": "discuss", "observed_context_ratio": 0.5,
            })
            self.assertTrue(ok_good1)
            self.assertIsNotNone(reg1["rotation_auth_token"])

            # Invalid pressure on successor grant registration must NOT consume grant or create session!
            pkt = rotate_desktop_session(
                repo, old_session_id="init-p", rotation_auth_token=reg1["rotation_auth_token"],
                idempotency_key="rot-p1", handoff_summary="Rotate init-p",
            )
            succ_id, grant = pkt["next_session_id"], pkt["handoff_grant_token"]
            ok_bad2, err_bad2 = _mcp(repo, "coop_session_register", {
                "session_id": succ_id, "pool": "claude-pool", "model": "claude-sonnet-4-6",
                "interaction_mode": "discuss", "handoff_grant_token": grant, "observed_request_bytes": -1,
            })
            self.assertFalse(ok_bad2)
            self.assertIn("invalid_observed_request_bytes", err_bad2["error"])
            self.assertFalse(load_session_ledger(s_path)["rotation_reservations"][succ_id]["consumed"])

            # B2-R2-02: BrokenPipeError during serve_mcp_stdio response write allows same-grant/identity recovery!
            req_line = json.dumps({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {
                    "name": "coop_session_register",
                    "arguments": {
                        "project_root": str(repo), "session_id": succ_id, "pool": "claude-pool",
                        "model": "claude-sonnet-4-6", "interaction_mode": "discuss", "handoff_grant_token": grant,
                    },
                },
            }).encode("utf-8") + b"\n"

            class _BrokenPipeWriter:
                def write(self, _data: bytes) -> int:
                    raise BrokenPipeError("mcp_stdout_pipe_closed")

                def flush(self) -> None:
                    pass

            with self.assertRaises(BrokenPipeError):
                serve_mcp_stdio(repo, instream=io.BytesIO(req_line), outstream=_BrokenPipeWriter())
            # B2-R3-01 & B2-R3-02: mismatched native_session_id or failed handshake MUST NOT burn grant recovery!
            ok_mis, err_mis = _mcp(repo, "coop_session_register", {
                "session_id": succ_id, "pool": "claude-pool", "model": "claude-sonnet-4-6",
                "interaction_mode": "discuss", "handoff_grant_token": grant, "native_session_id": "injected-native",
            })
            self.assertFalse(ok_mis)
            self.assertIn("session_identity_conflict", err_mis["error"])
            ok_miss_hs, err_miss_hs = _mcp(repo, "coop_handshake_transition", {
                "handshake_id": "hs-nonexistent", "action": "ack",
                "actor_session_id": succ_id, "actor_role": "rev", "expected_revision": 1,
            })
            self.assertFalse(ok_miss_hs)
            self.assertIn("handshake_not_found", err_miss_hs["error"])
            healthy_out = io.BytesIO()
            serve_mcp_stdio(repo, instream=io.BytesIO(req_line), outstream=healthy_out)
            recovered_resp = json.loads(healthy_out.getvalue().decode("utf-8"))
            recovered_reg = json.loads(recovered_resp["result"]["content"][0]["text"])
            self.assertIsNotNone(recovered_reg["rotation_auth_token"])
            pkt2 = rotate_desktop_session(
                repo, old_session_id=succ_id, rotation_auth_token=recovered_reg["rotation_auth_token"],
                idempotency_key="rot-p2", handoff_summary="Recovered token rotates cleanly",
            )
            self.assertEqual(pkt2["superseded_session_id"], succ_id)


if __name__ == "__main__":
    unittest.main()
