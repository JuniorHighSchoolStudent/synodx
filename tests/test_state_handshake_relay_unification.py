"""Acceptance suite U01-U09 for fresh unarchived idle session relay, .git/synodx GC, and handshake state unification."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.interfaces.dashboard.dashboard_viewer_redaction import redact_snapshot_for_viewer
from synodx.interfaces.governance.post_merge_projection_helpers import build_live_status_projection
from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request
from synodx.orchestration.dispatch.ephemeral_worktree import open_ephemeral_worktree
from synodx.orchestration.scheduler.owner_intent_gateway import get_action_inbox
from synodx.orchestration.scheduler.project_fanout_service import query_project_inbox
from synodx.orchestration.sessions.desktop_handshake_service import (
    offer_handshake,
    register_desktop_session,
    rotate_desktop_session,
    transition_handshake,
)
from synodx.orchestration.sessions.desktop_session_preflight import inspect_desktop_session_preflight
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.telemetry.gc.ledger_retention_compactor import (
    CollaborationCompactionError,
    compact_collaboration_ledgers,
)
from synodx.telemetry.gc.runtime_gc_executor import apply_runtime_gc, plan_runtime_gc
from synodx.telemetry.gc.runtime_lifecycle_scanner import (
    discover_external_worktrees,
    scan_runtime_lifecycle,
    summarize_runtime_lifecycle,
)
from synodx.telemetry.gc.runtime_root_layout import prune_orphan_ephemeral_worktrees
from synodx.telemetry.trace.session_lifecycle_projector import list_project_sessions


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "SynodX Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "SynodX Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, encoding="utf-8", env=env,
    ).stdout.strip()


def _init_zero_intrusion_repo(root: Path, *, mode: str = "active") -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "src/app.py")
    _git(root, "commit", "-m", "init")
    head = _git(root, "rev-parse", "HEAD")
    rt_dir = root / ".git" / "synodx"
    rt_dir.mkdir(parents=True, exist_ok=True)
    (rt_dir / "project-config.json").write_text(
        json.dumps({
            "schema": "project-coop-config/1",
            "project_id": "demo-proj",
            "mode": mode,
            "enforce_pool_gates": False,
        }),
        encoding="utf-8",
    )
    return head


class StateHandshakeRelayUnificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.head = _init_zero_intrusion_repo(self.root)
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser = parser

    def _run_cli(self, *argv: str) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = execute_product_subcommand(self.parser.parse_args(list(argv)))
        raw = buf.getvalue().strip()
        return rc, (json.loads(raw) if raw else {})

    def test_u01_u02_u03_preflight_cancelling_null_createtime_native_uniqueness_and_cli_mcp(self) -> None:
        reg1 = register_desktop_session(
            self.root, session_id="desk-code-1", pool="pool-a", model="model-a",
            interaction_mode="code", declared_family="google-gemini",
            native_session_id="conv-111", now_ts=1000,
        )
        with self.assertRaises(RoleHandshakePolicyError) as dup_err:
            register_desktop_session(
                self.root, session_id="desk-code-2", pool="pool-a", model="model-a",
                interaction_mode="code", declared_family="google-gemini",
                native_session_id="conv-111", now_ts=1001,
            )
        self.assertEqual(dup_err.exception.code, "native_session_id_already_active")

        clean_pre = inspect_desktop_session_preflight(
            self.root, caller_session_id="desk-code-1", caller_native_session_id="conv-111",
            host_conversations=[
                {"native_session_id": "conv-111", "run_state": "RUN_STATE_RUNNING", "archived": False},
                {"native_session_id": "conv-idle", "run_state": "RUN_STATE_IDLE", "archived": False},
            ],
            caller_is_running=True, now_ts=1005,
        )
        self.assertTrue(clean_pre["safe_to_launch_idle_relay"])
        self.assertFalse(clean_pre["safe_to_auto_execute_prompt"])
        self.assertEqual(clean_pre["launch_contract"]["required_initial_run_state"], "RUN_STATE_IDLE")
        self.assertTrue(clean_pre["launch_contract"]["require_unarchived"])

        cancelling_pre = inspect_desktop_session_preflight(
            self.root, caller_session_id="desk-code-1", caller_native_session_id="conv-111",
            host_conversations=[
                {"native_session_id": "conv-other", "run_state": "RUN_STATE_CANCELLING", "archived": False},
            ],
            caller_is_running=False, now_ts=1006,
        )
        self.assertFalse(cancelling_pre["safe_to_launch_idle_relay"])
        self.assertFalse(cancelling_pre["safe_to_auto_execute_prompt"])
        self.assertIn("external_host_conversation_active", cancelling_pre["blocking_reasons"])

        att_dir = self.root / ".git" / "synodx" / "active-attempts"
        att_dir.mkdir(parents=True, exist_ok=True)
        (att_dir / "null-ct.json").write_text(
            json.dumps({
                "schema": "registered-attempt-launch/1",
                "attempt_id": "dsp-null:a1",
                "owner_pid": 424242,
                "create_time_ns": None,
                "worktree_path": str(self.root),
                "terminated": False,
            }),
            encoding="utf-8",
        )
        null_ct_pre = inspect_desktop_session_preflight(
            self.root, caller_is_running=False, now_ts=1007,
            pid_probe_fn=lambda _pid: ("alive", 999999),
        )
        self.assertFalse(null_ct_pre["safe_to_launch_idle_relay"])
        self.assertIn("active_attempt_in_flight", null_ct_pre["blocking_reasons"])

        reused_pre = inspect_desktop_session_preflight(
            self.root, caller_is_running=False, now_ts=1008,
            pid_probe_fn=lambda _pid: ("alive", 888888),
        )
        self.assertFalse(reused_pre["safe_to_launch_idle_relay"])
        (att_dir / "null-ct.json").write_text(
            json.dumps({
                "schema": "registered-attempt-launch/1",
                "attempt_id": "dsp-reused:a1",
                "owner_pid": 424242,
                "create_time_ns": 111111,
                "worktree_path": str(self.root),
                "terminated": False,
            }),
            encoding="utf-8",
        )
        reused_dead_pre = inspect_desktop_session_preflight(
            self.root, caller_is_running=False, now_ts=1009,
            pid_probe_fn=lambda _pid: ("alive", 222222),
        )
        self.assertTrue(reused_dead_pre["safe_to_launch_idle_relay"])
        (att_dir / "null-ct.json").unlink()

        pkt = rotate_desktop_session(
            self.root, old_session_id="desk-code-1",
            rotation_auth_token=reg1["rotation_auth_token"],
            idempotency_key="rot-u01", handoff_summary="Relay to fresh unarchived idle window.",
            now_ts=1010,
        )
        self.assertEqual(pkt["launch_contract"]["required_initial_run_state"], "RUN_STATE_IDLE")
        sessions_view = list_project_sessions(
            self.root, project_id="demo-proj",
            session_ledger_path=self.root / ".git" / "synodx" / "session-ledger.json",
        )
        self.assertEqual(len(sessions_view["pending_relay_reservations"]), 1)

        rc, cli_reg = self._run_cli(
            "session", "desktop-register", "--project", str(self.root),
            "--session-id", pkt["next_session_id"], "--pool", "pool-a", "--model", "model-a",
            "--interaction-mode", "code", "--declared-family", "google-gemini",
            "--native-session-id", "conv-222", "--handoff-grant-token", pkt["handoff_grant_token"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(cli_reg["session_id"], pkt["next_session_id"])

        mcp_resp = handle_mcp_request(
            {
                "jsonrpc": "2.0", "id": 99, "method": "tools/call",
                "params": {
                    "name": "coop_session_preflight",
                    "arguments": {
                        "project_root": str(self.root),
                        "caller_session_id": pkt["next_session_id"],
                        "caller_native_session_id": "conv-222",
                    },
                },
            },
            project_root=self.root,
        )
        self.assertFalse(mcp_resp["result"]["isError"])
        self.assertTrue(mcp_resp["result"]["structuredContent"]["safe_to_launch_idle_relay"])

        sessions_after = list_project_sessions(
            self.root, project_id="demo-proj",
            session_ledger_path=self.root / ".git" / "synodx" / "session-ledger.json",
        )
        buckets = {r["session_id"]: r["lifecycle_bucket"] for r in sessions_after["sessions"]}
        self.assertEqual(buckets[pkt["next_session_id"]], "active")
        self.assertEqual(buckets["desk-code-1"], "gc_candidate")

    def test_u04_zero_intrusion_scan_and_gc_protect_ledgers_and_locks(self) -> None:
        rt_dir = self.root / ".git" / "synodx"
        (rt_dir / "ephemeral-worktree.lock.lock").write_text("", encoding="utf-8")
        register_desktop_session(
            self.root, session_id="s-keep", pool="pool-a", model="model-a",
            interaction_mode="discuss", declared_family="openai-gpt", now_ts=100,
        )
        audit_dir = rt_dir / "self-host-audits" / "WT-100"
        audit_dir.mkdir(parents=True)
        (audit_dir / "REVIEW-1-raw.md").write_text("ok" * 50, encoding="utf-8")
        dump_dir = rt_dir / "dispatch-dumps"
        dump_dir.mkdir(parents=True)
        (dump_dir / "dec-1.json").write_text('{"d":1}', encoding="utf-8")
        att_dir = rt_dir / "active-attempts"
        att_dir.mkdir(parents=True, exist_ok=True)
        (att_dir / ".json-orphan.tmp").write_text("{}", encoding="utf-8")
        (att_dir / "done.json").write_text(
            json.dumps({
                "schema": "registered-attempt-launch/1", "attempt_id": "dsp-done:a1",
                "owner_pid": 999999, "create_time_ns": 123, "worktree_path": str(self.root),
                "terminated": True, "finished_at": 100000,
            }),
            encoding="utf-8",
        )
        (att_dir / "live.json").write_text(
            json.dumps({
                "schema": "registered-attempt-launch/1", "attempt_id": "dsp-live:a1",
                "owner_pid": os.getpid(), "create_time_ns": None, "worktree_path": str(self.root),
                "terminated": False,
            }),
            encoding="utf-8",
        )

        policy = {
            "enabled": True, "allow_unlinked_runtime_dirs": True,
            "require_archive_verification": False, "backup_mode": "local_only_exception",
            "local_only_reason": "unit test local gc",
        }
        fast = summarize_runtime_lifecycle(self.root, policy=policy, fast_mode=True)
        self.assertGreater(fast["runtime_health"]["total_bytes"], 0)
        scan = scan_runtime_lifecycle(self.root, policy=policy, now_ts=9999999999.0)
        cand_ids = {e["entry_id"] for e in scan["gc_candidates"]}
        self.assertIn("self-host-audits/WT-100", cand_ids)
        self.assertIn("dispatch-dumps/dec-1.json", cand_ids)
        self.assertIn("active-attempts/.json-orphan.tmp", cand_ids)
        self.assertIn("active-attempts/done.json", cand_ids)
        self.assertNotIn("active-attempts/live.json", cand_ids)
        self.assertNotIn("project-config.json", cand_ids)
        self.assertNotIn("session-ledger.json", cand_ids)
        self.assertNotIn("ephemeral-worktree.lock.lock", cand_ids)

        plan = plan_runtime_gc(self.root, policy=policy, now_ts=9999999999.0)
        receipt = apply_runtime_gc(
            self.root, plan, expected_plan_digest=plan["plan_digest"],
            authorization={"authorized": True}, now_ts=9999999999.0,
        )
        self.assertEqual(receipt["deleted_count"], 4)
        self.assertTrue((rt_dir / "project-config.json").is_file())
        self.assertTrue((rt_dir / "session-ledger.json").is_file())
        self.assertTrue((rt_dir / "ephemeral-worktree.lock.lock").is_file())
        self.assertTrue((att_dir / "live.json").is_file())
        self.assertFalse(audit_dir.exists())

    def test_u06_ephemeral_worktree_lease_blocks_active_and_preserves_unharvested_edits(self) -> None:
        (self.root / "src" / "app.py").write_text("VALUE = 2  # host dirty overlay\n", encoding="utf-8")
        with open_ephemeral_worktree(self.root, ["src/app.py"]) as sb:
            in_use = discover_external_worktrees(self.root)
            eph_rows = [r for r in in_use if r.get("is_ephemeral_sandbox")]
            self.assertEqual(len(eph_rows), 1)
            self.assertEqual(eph_rows[0]["lifecycle_state"], "active_in_flight")
            live_prune = prune_orphan_ephemeral_worktrees(self.root, apply=True)
            self.assertEqual(live_prune["removed"], [])
            self.assertTrue(Path(sb["sandbox_root"]).is_dir())

        crashed_base = Path(tempfile.mkdtemp(prefix="synodx-ephemeral-wt-"))
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "prune"], capture_output=True, check=False))
        wt_unharvested = crashed_base / "worktree"
        _git(self.root, "worktree", "add", "--detach", str(wt_unharvested), "HEAD")
        (wt_unharvested / "src" / "app.py").write_text("VALUE = 999  # unharvested crash work\n", encoding="utf-8")
        sb_dir = self.root / ".git" / "synodx" / "ephemeral-sandboxes"
        sb_dir.mkdir(parents=True, exist_ok=True)
        from synodx.orchestration.dispatch.ephemeral_worktree import _snapshot_tree_state
        from synodx.orchestration.dispatch.ephemeral_worktree_lease import normalize_worktree_key
        # Record a baseline matching VALUE = 2, while sandbox now has VALUE = 999 and harvest_completed=False
        (sb_dir / "ewt-crashed1.json").write_text(
            json.dumps({
                "schema": "ephemeral-worktree-manifest/1",
                "sandbox_id": "ewt-crashed1",
                "worktree_path": str(wt_unharvested),
                "norm_worktree_path": normalize_worktree_key(wt_unharvested),
                "owner_pid": 999991,
                "create_time_ns": 111,
                "repo_write_set": ["src/app.py"],
                "baseline_digests": {"src/app.py": "644:" + "0" * 64},
                "baseline_specials": {},
                "harvest_completed": False,
                "created_at": 100,
            }),
            encoding="utf-8",
        )
        blocked_prune = prune_orphan_ephemeral_worktrees(
            self.root, apply=True, pid_probe_fn=lambda _p: ("dead", None)
        )
        self.assertEqual(blocked_prune["removed"], [])
        self.assertTrue(wt_unharvested.exists())
        self.assertEqual(blocked_prune["protected_or_resumable"][0]["state_reason"], "unharvested_ephemeral_edits_present")

        # Now match exact post-overlay baseline (simulating crash before any sandbox edit) -> safely reclaimed!
        base_dig, base_spec = _snapshot_tree_state(wt_unharvested, ("src/app.py",))
        (sb_dir / "ewt-crashed1.json").write_text(
            json.dumps({
                "schema": "ephemeral-worktree-manifest/1",
                "sandbox_id": "ewt-crashed1",
                "worktree_path": str(wt_unharvested),
                "norm_worktree_path": normalize_worktree_key(wt_unharvested),
                "owner_pid": 999991,
                "create_time_ns": 111,
                "repo_write_set": ["src/app.py"],
                "baseline_digests": base_dig,
                "baseline_specials": base_spec,
                "harvest_completed": False,
                "created_at": 100,
            }),
            encoding="utf-8",
        )
        ok_prune = prune_orphan_ephemeral_worktrees(
            self.root, apply=True, pid_probe_fn=lambda _p: ("dead", None)
        )
        self.assertEqual(len(ok_prune["removed"]), 1)
        self.assertFalse(wt_unharvested.exists())

    def test_u07_u08_compaction_fixpoint_tombstones_idempotency_and_inbox_dashboard(self) -> None:
        c1 = register_desktop_session(
            self.root, session_id="coord-1", pool="pool-c", model="model-c",
            interaction_mode="discuss", declared_family="openai-gpt", now_ts=100,
        )
        w1 = register_desktop_session(
            self.root, session_id="writer-1", pool="pool-w", model="model-w",
            interaction_mode="code", declared_family="google-gemini", now_ts=100,
        )
        # 3-hop chain H1 <- H2 <- H3: H1 & H2 cancelled 20 days ago, H3 cancelled 1 day ago
        h1 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="coord-1", to_role="impl",
            idempotency_key="idem-h1", summary="WP step 1", input_baseline_revision=self.head,
            write_set=["src/app.py"], now_ts=1000,
        )
        h1 = transition_handshake(
            self.root, handshake_id=h1["handshake_id"], action="cancel",
            actor_session_id="coord-1", expected_revision=h1["revision"], now_ts=1100,
        )
        h2 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="coord-1", to_role="impl",
            idempotency_key="idem-h2", summary="WP step 2", input_baseline_revision=self.head,
            write_set=["src/app.py"], supersedes_handshake_id=h1["handshake_id"], now_ts=2000,
        )
        h2 = transition_handshake(
            self.root, handshake_id=h2["handshake_id"], action="cancel",
            actor_session_id="coord-1", expected_revision=h2["revision"], now_ts=2100,
        )
        DAY = 86400
        h3 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="coord-1", to_role="impl",
            idempotency_key="idem-h3", summary="WP step 3", input_baseline_revision=self.head,
            write_set=["src/app.py"], supersedes_handshake_id=h2["handshake_id"], now_ts=20 * DAY,
        )
        # Fenced writer handshake (expired while held -> fenced_stop_unproven) MUST NEVER be compacted
        h_fenced = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="coord-1", to_role="impl",
            idempotency_key="idem-fenced", summary="WP fenced", input_baseline_revision=self.head,
            write_set=["src/other.py"], ttl_seconds=60, now_ts=1000,
        )
        transition_handshake(
            self.root, handshake_id=h_fenced["handshake_id"], action="ack",
            actor_session_id="writer-1", actor_role="impl",
            expected_revision=h_fenced["revision"], now_ts=1010,
        )

        # Check inbox & dashboard collaboration projection before compaction
        cli_inbox = query_project_inbox([self.root], now_ts=21 * DAY)
        buckets = {item["id"]: item["bucket"] for item in cli_inbox["items"]}
        self.assertEqual(buckets[h_fenced["handshake_id"]], "needs_me")
        self.assertEqual(buckets[h3["handshake_id"]], "done")  # expired cleanly at 20*DAY+3600 with occupancy=none
        act_inbox = get_action_inbox(self.root)
        self.assertGreaterEqual(act_inbox["collaboration_summary"]["fenced_writer_count"], 1)
        proj = build_live_status_projection(self.root)
        self.assertEqual(proj["multi_agent_collaboration"]["status"], "active")
        snap = build_dashboard_snapshot(self.root)
        self.assertEqual(snap["multi_agent_collaboration"]["status"], "active")
        redacted = redact_snapshot_for_viewer(snap)
        self.assertNotIn("pool-w", json.dumps(redacted))

        # At 21*DAY (retention=7d): H3 expired < 1 day ago, so transitive fixpoint MUST retain H3, H2, AND H1!
        plan_21d = compact_collaboration_ledgers(self.root, retention_days=7.0, apply=False, now_ts=21 * DAY)
        self.assertEqual(plan_21d["compacted_handshake_ids"], [])

        # Rotate coord-1 -> coord-2 and consume reservation so coord-1 is superseded & completed
        rot_c = rotate_desktop_session(
            self.root, old_session_id="coord-1", rotation_auth_token=c1["rotation_auth_token"],
            idempotency_key="rot-c1", handoff_summary="Rotate coordinator.", now_ts=21 * DAY,
        )
        register_desktop_session(
            self.root, session_id=rot_c["next_session_id"], pool="pool-c", model="model-c",
            interaction_mode="discuss", declared_family="openai-gpt",
            handoff_grant_token=rot_c["handoff_grant_token"], now_ts=21 * DAY + 5,
        )

        # Release fenced writer at 21*DAY, then advance clock to 40*DAY so H1, H2, H3, H_fenced, and coord-1 all compact!
        transition_handshake(
            self.root, handshake_id=h_fenced["handshake_id"], action="release_writer",
            actor_session_id="writer-1", expected_revision=3, now_ts=21 * DAY + 10,
        )
        applied = compact_collaboration_ledgers(self.root, retention_days=7.0, apply=True, now_ts=40 * DAY)
        self.assertEqual(
            set(applied["compacted_handshake_ids"]),
            {h1["handshake_id"], h2["handshake_id"], h3["handshake_id"], h_fenced["handshake_id"]},
        )
        self.assertIn("coord-1", applied["compacted_session_ids"])

        # REVIEW-ARCH-F4: Retired coord-1 cannot be resurrected after compaction!
        with self.assertRaises(RoleHandshakePolicyError) as sup_err:
            register_desktop_session(
                self.root, session_id="coord-1", pool="pool-c", model="model-c",
                interaction_mode="discuss", declared_family="openai-gpt", now_ts=40 * DAY + 1,
            )
        self.assertEqual(sup_err.exception.code, "actor_session_superseded")

        # REVIEW-ARCH-F3: Same idempotency_key + same payload replays archived H1; different payload rejects conflict;
        # and rework offer citing archived H3 via supersedes_handshake_id succeeds!
        # Wait: offer_handshake checks actor first; H1 had from_session_id='coord-1' which is now superseded,
        # so test idempotency & supersedes from active successor coord-2!
        h4 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id=rot_c["next_session_id"], to_role="impl",
            idempotency_key="idem-h4", summary="Rework after archived H3",
            input_baseline_revision=self.head, write_set=["src/app.py"],
            supersedes_handshake_id=h3["handshake_id"], now_ts=40 * DAY + 2,
        )
        h4_cancel = transition_handshake(
            self.root, handshake_id=h4["handshake_id"], action="cancel",
            actor_session_id=rot_c["next_session_id"], expected_revision=h4["revision"], now_ts=40 * DAY + 3,
        )
        compact_collaboration_ledgers(self.root, retention_days=7.0, apply=True, now_ts=50 * DAY)
        replayed_h4 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id=rot_c["next_session_id"], to_role="impl",
            idempotency_key="idem-h4", summary="Rework after archived H3",
            input_baseline_revision=self.head, write_set=["src/app.py"],
            supersedes_handshake_id=h3["handshake_id"], now_ts=50 * DAY + 1,
        )
        self.assertEqual(replayed_h4["handshake_id"], h4_cancel["handshake_id"])
        with self.assertRaises(RoleHandshakePolicyError) as idem_err:
            offer_handshake(
                self.root, kind="wp_delegation", from_session_id=rot_c["next_session_id"], to_role="impl",
                idempotency_key="idem-h4", summary="TAMPERED SUMMARY",
                input_baseline_revision=self.head, write_set=["src/app.py"],
                supersedes_handshake_id=h3["handshake_id"], now_ts=50 * DAY + 2,
            )
        self.assertEqual(idem_err.exception.code, "handshake_idempotency_conflict")

        # REVIEW-ARCH-F6: Tampering with archive bytes fails closed on next compaction
        arch_path = Path(applied["archive_path"])
        arch_path.write_text('{"schema":"compacted-collaboration-archive/1","handshakes":{"bad":{}},"sessions":{}}', encoding="utf-8")
        with self.assertRaises(CollaborationCompactionError) as arch_err:
            compact_collaboration_ledgers(self.root, retention_days=7.0, apply=True, now_ts=60 * DAY)
        self.assertEqual(arch_err.exception.code, "compaction_archive_corrupt")

    def test_u09_batch_a_audit_regressions(self) -> None:
        from synodx.orchestration.sessions.cross_session_messenger import CrossSessionError, register_session_thread
        from synodx.storage.ledgers.store_role_handshakes import (
            RoleHandshakeLedgerCorruptError, default_handshake_ledger_path,
            load_handshake_ledger, mutate_handshake_ledger, validate_handshake_ledger,
        )
        from synodx.storage.ledgers.store_session_thread_ledger import (
            SessionThreadLedgerCorruptError, validate_session_ledger,
        )

        c1 = register_desktop_session(
            self.root, session_id="c-audit", pool="pool-c", model="model-c",
            interaction_mode="discuss", declared_family="openai-gpt", now_ts=100,
        )
        w1 = register_desktop_session(
            self.root, session_id="w-audit", pool="pool-w", model="model-w",
            interaction_mode="code", declared_family="google-gemini",
            native_session_id="conv-writer", now_ts=100,
        )
        h1 = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="c-audit", to_role="impl",
            idempotency_key="idem-ba-1", summary="Audit A test", input_baseline_revision=self.head,
            write_set=["src/app.py"], ttl_seconds=600, now_ts=110,
        )
        h1 = transition_handshake(
            self.root, handshake_id=h1["handshake_id"], action="ack",
            actor_session_id="w-audit", actor_role="impl", expected_revision=h1["revision"], now_ts=120,
        )
        # A-B1: MCP rejects string "false" for writer_stopped_attested
        bad_bool = handle_mcp_request(
            {
                "jsonrpc": "2.0", "id": 501, "method": "tools/call",
                "params": {
                    "name": "coop_session_rotate",
                    "arguments": {
                        "project_root": str(self.root), "old_session_id": "w-audit",
                        "rotation_auth_token": w1["rotation_auth_token"],
                        "idempotency_key": "rot-bad-bool", "handoff_summary": "test",
                        "writer_stopped_attested": "false",
                        "expected_handshake_revisions": {h1["handshake_id"]: h1["revision"]},
                    },
                },
            },
            project_root=self.root,
        )
        self.assertTrue(bad_bool["result"]["isError"])
        self.assertIn("invalid_writer_stopped_attested", json.dumps(bad_bool["result"]))

        # A-B1b: Unattested rotation of in-flight acknowledged writable claim is rejected
        with self.assertRaises(RoleHandshakePolicyError) as unatt_err:
            rotate_desktop_session(
                self.root, old_session_id="w-audit", rotation_auth_token=w1["rotation_auth_token"],
                idempotency_key="rot-unstopped-ack", handoff_summary="unstopped",
                writer_stopped_attested=False,
                expected_handshake_revisions={h1["handshake_id"]: h1["revision"]}, now_ts=130,
            )
        self.assertEqual(unatt_err.exception.code, "rotation_requires_writer_stop_attestation")

        # Cancel & release h1 so c-audit has no active handshake references blocking compaction
        h1 = transition_handshake(
            self.root, handshake_id=h1["handshake_id"], action="cancel",
            actor_session_id="c-audit", expected_revision=h1["revision"], now_ts=135,
        )
        h1 = transition_handshake(
            self.root, handshake_id=h1["handshake_id"], action="release_writer",
            actor_session_id="w-audit", expected_revision=h1["revision"],
            writer_stopped_attested=True, now_ts=140,
        )

        # A-B3: Host-reported active caller blocks auto-executing prompt even when caller_is_running=False
        pf = inspect_desktop_session_preflight(
            self.root, caller_session_id="w-audit", caller_native_session_id="conv-writer",
            caller_is_running=False,
            host_conversations=[{"id": "conv-writer", "runState": "RUN_STATE_CANCELLING", "archived": False}],
            now_ts=150,
        )
        self.assertFalse(pf["safe_to_auto_execute_prompt"])

        # A-B4: Orphan scheduler lease without live .lease file is reaped in lock during preflight
        h_path = default_handshake_ledger_path(self.root)
        mutate_handshake_ledger(
            h_path,
            lambda led: led["scheduler_leases"].__setitem__(
                "sched-dead-1", {"lease_id": "sched-dead-1", "write_set": ["src/app.py"], "owner_pid": 999999}
            ),
        )
        pf_reap = inspect_desktop_session_preflight(self.root, caller_session_id="w-audit", now_ts=160)
        self.assertEqual(pf_reap["handshake_locks"]["live_scheduler_leases"], [])
        self.assertEqual(load_handshake_ledger(h_path)["scheduler_leases"], {})

        # A-B2: Compacted session cannot resurrect via register_session_thread, and overlap is corrupt
        rot_ok = rotate_desktop_session(
            self.root, old_session_id="c-audit", rotation_auth_token=c1["rotation_auth_token"],
            idempotency_key="rot-c-audit", handoff_summary="retire coord",
            writer_stopped_attested=True, now_ts=200,
        )
        register_desktop_session(
            self.root, session_id=rot_ok["next_session_id"], pool="pool-c", model="model-c",
            interaction_mode="discuss", declared_family="openai-gpt",
            handoff_grant_token=rot_ok["handoff_grant_token"], now_ts=210,
        )
        compact_collaboration_ledgers(self.root, retention_days=1.0, apply=True, now_ts=10 * 86400)
        s_path = self.root / ".git" / "synodx" / "session-ledger.json"
        with self.assertRaises(CrossSessionError) as res_err:
            register_session_thread(
                s_path, session_id="c-audit", project_id="p-unify", pool="pool-c", model="model-c",
                permission_set="readonly", revision=self.head,
                context_fingerprint="a" * 64, skill_bindings_digest="b" * 64, now_ts=10 * 86400 + 1,
            )
        self.assertEqual(res_err.exception.code, "session_superseded")
        s_raw = json.loads(s_path.read_text(encoding="utf-8"))
        self.assertIn("c-audit", s_raw.get("archived_sessions") or {})
        s_raw["sessions"]["c-audit"] = dict(next(iter(s_raw["sessions"].values())), session_id="c-audit")
        with self.assertRaises(SessionThreadLedgerCorruptError):
            validate_session_ledger(s_raw)
        h_keep = offer_handshake(
            self.root, kind="wp_delegation", from_session_id=rot_ok["next_session_id"], to_role="impl",
            idempotency_key="idem-ba-keep", summary="Active live offer", input_baseline_revision=self.head,
            write_set=["src/app.py"], ttl_seconds=600, now_ts=10 * 86400 + 2,
        )
        h_raw = load_handshake_ledger(h_path)
        h_raw["archived_handshakes"][h_keep["handshake_id"]] = {
            "handshake_id": h_keep["handshake_id"], "state": "cancelled",
            "offer_fingerprint": "a" * 64, "archive_sha256": "b" * 64,
        }
        with self.assertRaises(RoleHandshakeLedgerCorruptError):
            validate_handshake_ledger(h_raw)

    def test_u10_batch_b_audit_regressions(self) -> None:
        import base64

        rt_dir = self.root / ".git" / "synodx"
        # B-B1: Persistent ledgers, relay-manifests, and *.lease files are hard-protected from GC
        for rel in (
            "bootstrap-eval-ledger.json", "cost-quota-policy.json",
            "turn-executors.json", "standalone.lease",
        ):
            (rt_dir / rel).write_text("{}", encoding="utf-8")
        (rt_dir / "relay-manifests").mkdir(exist_ok=True)
        (rt_dir / "relay-manifests" / "rot-1.json").write_text("{}", encoding="utf-8")
        policy = {
            "enabled": True, "allow_unlinked_runtime_dirs": True,
            "require_archive_verification": False, "backup_mode": "local_only_exception",
            "local_only_reason": "test",
        }
        scan = scan_runtime_lifecycle(self.root, policy=policy, now_ts=9999999999.0)
        cand_ids = {e["entry_id"] for e in scan["gc_candidates"]}
        for rel in (
            "bootstrap-eval-ledger.json", "cost-quota-policy.json",
            "turn-executors.json", "standalone.lease", "relay-manifests",
        ):
            self.assertNotIn(rel, cand_ids)

        # B-B6 & R2-B2: Linked worktree CLI plan -> archive -> apply with archive verification enabled
        (rt_dir / "dispatch-dumps").mkdir(exist_ok=True)
        (rt_dir / "dispatch-dumps" / "linked-dump.json").write_text('{"dump": 1}\n', encoding="utf-8")
        linked_wt = Path(tempfile.mkdtemp(prefix="linked-wt-")) / "repo"
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(linked_wt)], capture_output=True, check=False))
        _git(self.root, "worktree", "add", "--detach", str(linked_wt), "HEAD")
        plan_out = Path(self._tmp.name) / "linked-gc-plan.json"
        code_p, _ = self._run_cli("gc", "plan", str(linked_wt), "--enable", "--allow-unlinked", "--local-only-reason", "linked-test", "--output", str(plan_out))
        self.assertEqual(code_p, 0)
        l_plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertTrue(any(t["entry_id"] == "dispatch-dumps/linked-dump.json" for t in l_plan["targets"]))
        code_a, arch_out = self._run_cli("gc", "archive", str(linked_wt), "--entry-id", "dispatch-dumps/linked-dump.json")
        self.assertEqual(code_a, 0, arch_out)
        self.assertTrue(arch_out["archive_receipt"]["readback_verified"])
        code_ap, app_out = self._run_cli("gc", "apply", str(linked_wt), "--plan", str(plan_out), "--expected-digest", l_plan["plan_digest"], "--confirm")
        self.assertEqual(code_ap, 0, app_out)
        self.assertGreaterEqual(app_out["deleted_count"], 1)
        self.assertFalse((rt_dir / "dispatch-dumps" / "linked-dump.json").exists())

        # B-B2 & B-SUP1: Git-clean sandbox that reverted dirty host overlay back to HEAD is NOT pruned!
        (self.root / "src" / "app.py").write_text("VALUE = 55  # dirty host\n", encoding="utf-8")
        rev_base = Path(tempfile.mkdtemp(prefix="synodx-ephemeral-wt-"))
        wt_reverted = rev_base / "worktree"
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(wt_reverted)], capture_output=True, check=False))
        _git(self.root, "worktree", "add", "--detach", str(wt_reverted), "HEAD")
        # Overlay had VALUE = 55 in baseline_digests, but agent reverted to HEAD (VALUE = 1 -> git clean!)
        from synodx.orchestration.dispatch.ephemeral_worktree_lease import normalize_worktree_key
        sb_dir = rt_dir / "ephemeral-sandboxes"
        sb_dir.mkdir(parents=True, exist_ok=True)
        (sb_dir / "ewt-revert.json").write_text(
            json.dumps({
                "schema": "ephemeral-worktree-manifest/1",
                "sandbox_id": "ewt-revert",
                "worktree_path": str(wt_reverted),
                "norm_worktree_path": normalize_worktree_key(wt_reverted),
                "owner_pid": 999992, "create_time_ns": 222,
                "repo_write_set": ["src/app.py"],
                "baseline_digests": {"src/app.py": "644:" + "f" * 64},
                "baseline_specials": {},
                "harvest_completed": False, "created_at": 100,
            }),
            encoding="utf-8",
        )
        rev_prune = prune_orphan_ephemeral_worktrees(self.root, apply=True, pid_probe_fn=lambda _p: ("dead", None))
        self.assertEqual(rev_prune["removed"], [])
        self.assertTrue(wt_reverted.exists())

        # B-B3 & R2-B1: CAS host conflict persists recovery bundle, AND preserves sandbox if persistence/readback fails!
        with open_ephemeral_worktree(self.root, ["src/app.py"]) as session:
            (Path(session["sandbox_root"]) / "src" / "app.py").write_bytes(b"VALUE = 777  # agent work\n")
            (self.root / "src" / "app.py").write_bytes(b"VALUE = 888  # concurrent host edit\n")
            cas_res = session["harvest"]()
        self.assertFalse(cas_res["ok"])
        self.assertEqual(cas_res["code"], "ephemeral_worktree_host_conflict")
        rec_bundle = json.loads(Path(cas_res["recovery_bundle_path"]).read_text(encoding="utf-8"))
        restored = base64.b64decode(rec_bundle["changed_files"]["src/app.py"]["content_b64"]).decode("utf-8")
        self.assertEqual(restored, "VALUE = 777  # agent work\n")

        from unittest import mock
        # Transient 1-shot ENOSPC during harvest must stick to preserved_sandbox_path on exit (R3-B1)
        call_count = {"n": 0}
        orig_write = __import__("synodx.orchestration.dispatch.ephemeral_worktree_lease", fromlist=["_write_ephemeral_recovery_bundle"])._write_ephemeral_recovery_bundle

        def _fail_once(*a, **kw):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise OSError(28, "ENOSPC")
            return orig_write(*a, **kw)

        with mock.patch("synodx.orchestration.dispatch.ephemeral_worktree_lease._write_ephemeral_recovery_bundle", side_effect=_fail_once):
            with open_ephemeral_worktree(self.root, ["src/app.py"]) as session_enospc:
                (Path(session_enospc["sandbox_root"]) / "src" / "app.py").write_bytes(b"VALUE = 901  # enospc work\n")
                (self.root / "src" / "app.py").write_bytes(b"VALUE = 902  # host race\n")
                enospc_res = session_enospc["harvest"]()
        self.assertEqual(call_count["n"], 1)
        self.assertTrue(enospc_res["recovery_persist_failed"])
        preserved_sb = Path(enospc_res["preserved_sandbox_path"])
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(preserved_sb)], capture_output=True, check=False))
        self.assertTrue((preserved_sb / "src" / "app.py").is_file())
        self.assertEqual((preserved_sb / "src" / "app.py").read_bytes(), b"VALUE = 901  # enospc work\n")

        with mock.patch("synodx.orchestration.dispatch.ephemeral_worktree_lease.canonical_digest", side_effect=["a" * 64, "b" * 64]):
            with open_ephemeral_worktree(self.root, ["src/app.py"]) as session_corrupt:
                (Path(session_corrupt["sandbox_root"]) / "src" / "app.py").write_bytes(b"VALUE = 903  # readback mismatch\n")
                (self.root / "src" / "app.py").write_bytes(b"VALUE = 904  # host race\n")
                corrupt_res = session_corrupt["harvest"]()
        self.assertTrue(corrupt_res["recovery_persist_failed"])
        preserved_sb2 = Path(corrupt_res["preserved_sandbox_path"])
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(preserved_sb2)], capture_output=True, check=False))
        self.assertEqual((preserved_sb2 / "src" / "app.py").read_bytes(), b"VALUE = 903  # readback mismatch\n")

        # B-B5 & B-B7: 205 cancelled handshakes do not hide a fenced writer, and viewer redaction strips secrets
        c_sess = register_desktop_session(
            self.root, session_id="c-b57", pool="pool-c", model="model-c",
            interaction_mode="discuss", declared_family="openai-gpt", now_ts=100,
        )
        register_desktop_session(
            self.root, session_id="w-b57", pool="pool-w", model="model-w",
            interaction_mode="code", declared_family="google-gemini", now_ts=100,
        )
        for idx in range(205):
            hx = offer_handshake(
                self.root, kind="wp_delegation", from_session_id="c-b57", to_role="impl",
                idempotency_key=f"idem-bulk-{idx}", summary=f"bulk {idx}",
                input_baseline_revision=self.head, write_set=["src/app.py"], now_ts=200 + idx,
            )
            transition_handshake(
                self.root, handshake_id=hx["handshake_id"], action="cancel",
                actor_session_id="c-b57", expected_revision=hx["revision"], now_ts=200 + idx,
            )
        hf = offer_handshake(
            self.root, kind="wp_delegation", from_session_id="c-b57", to_role="impl",
            idempotency_key="idem-zzz-fenced", summary="SECRET_POOL_AND_PATH_SUMMARY",
            input_baseline_revision=self.head, write_set=["src/app.py"], ttl_seconds=60, now_ts=1000,
        )
        transition_handshake(
            self.root, handshake_id=hf["handshake_id"], action="ack",
            actor_session_id="w-b57", actor_role="impl", expected_revision=hf["revision"], now_ts=1010,
        )
        owner_inbox = get_action_inbox(self.root, include_diff=False)
        self.assertEqual(owner_inbox["collaboration_summary"]["fenced_writer_count"], 1)
        self.assertEqual(owner_inbox["handshakes"][0]["claim_occupancy"], "fenced_stop_unproven")
        viewer_inbox = get_action_inbox(self.root, include_diff=False, viewer_redacted=True)
        viewer_raw = json.dumps(viewer_inbox)
        self.assertNotIn("SECRET_POOL_AND_PATH_SUMMARY", viewer_raw)
        self.assertNotIn("src/app.py", viewer_raw)
        self.assertTrue(viewer_inbox["handshakes"][0]["redacted"])

        # B-B4: Missing tombstone record in archive blocks compaction
        comp_res = compact_collaboration_ledgers(self.root, retention_days=1.0, apply=True, now_ts=30 * 86400)
        arch_file = Path(comp_res["archive_path"])
        arch_doc = json.loads(arch_file.read_text(encoding="utf-8"))
        arch_doc["handshakes"].pop(next(iter(arch_doc["handshakes"])))
        arch_file.write_text(json.dumps(arch_doc), encoding="utf-8")
        with self.assertRaises(CollaborationCompactionError) as tomb_err:
            compact_collaboration_ledgers(self.root, retention_days=1.0, apply=True, now_ts=40 * 86400)
        self.assertEqual(tomb_err.exception.code, "compaction_tombstone_archive_missing")


if __name__ == "__main__":
    unittest.main()
