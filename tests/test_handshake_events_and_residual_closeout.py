"""Acceptance tests for event-driven handshake wait (N01-N02) and b7e78700 residual closeout (N03-N05)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance.live_collaboration_summary import (
    summarize_live_multi_agent_collaboration,
)
from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request
from synodx.orchestration.projects.project_collab_inbox_reader import (
    summarize_collab_action_inbox,
)
from synodx.orchestration.scheduler.owner_intent_gateway import (
    append_communication_record,
    apply_owner_intent,
    get_action_inbox,
    submit_owner_help_request,
)
from synodx.orchestration.scheduler.project_fanout_service import query_project_inbox
from synodx.orchestration.sessions.desktop_handshake_service import (
    offer_handshake,
    register_desktop_session,
    rotate_desktop_session,
    transition_handshake,
)
from synodx.orchestration.sessions.handshake_wait_service import (
    wait_for_handshake_confirmation,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_handshake_events import (
    append_handshake_event,
    default_handshake_events_path,
    read_handshake_events,
)
from synodx.telemetry.gc.runtime_gc_admission import (
    GcAdmissionError,
    create_verified_runtime_archive,
)


def _init_active_git_repo(root: Path) -> str:
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (root / "src.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    rt = resolve_project_runtime_dir(root)
    rt.mkdir(parents=True, exist_ok=True)
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, {"project_id": "proj-notify"}, config_path=rt / "project-config.json", project_id="proj-notify")
    return head


class HandshakeEventAndResidualCloseoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._owner_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._owner_tmp.cleanup)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, Path(self._owner_tmp.name))
    def test_n01_concurrent_event_wakeup_mcp_transport_and_replay_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            head = _init_active_git_repo(root)
            reg_a = register_desktop_session(
                root, session_id="sess-discuss", pool="pool-a", model="m-a",
                interaction_mode="discuss", declared_family="openai-gpt",
            )
            self.assertIsNotNone(reg_a["rotation_auth_token"])
            # Idempotent re-register must not emit a duplicate event
            register_desktop_session(
                root, session_id="sess-discuss", pool="pool-a", model="m-a",
                interaction_mode="discuss", declared_family="openai-gpt",
            )
            register_desktop_session(
                root, session_id="sess-code", pool="pool-b", model="m-b",
                interaction_mode="code", declared_family="google-gemini",
            )
            self.assertEqual(read_handshake_events(root)["latest_seq"], 2)
            offered = offer_handshake(
                root, kind="wp_delegation", from_session_id="sess-discuss", to_role="impl",
                idempotency_key="off-1", summary="Implement src", input_baseline_revision=head,
                write_set=["src.py"],
            )
            # Idempotent offer replay must not emit another event
            offer_handshake(
                root, kind="wp_delegation", from_session_id="sess-discuss", to_role="impl",
                idempotency_key="off-1", summary="Implement src", input_baseline_revision=head,
                write_set=["src.py"],
            )
            cursor_before_ack = read_handshake_events(root)["latest_seq"]
            self.assertEqual(cursor_before_ack, 3)
            acked = transition_handshake(
                root, handshake_id=offered["handshake_id"], action="ack",
                actor_session_id="sess-code", actor_role="impl", expected_revision=1,
            )

            def _delayed_deliver() -> None:
                time.sleep(0.12)
                transition_handshake(
                    root, handshake_id=offered["handshake_id"], action="deliver",
                    actor_session_id="sess-code", expected_revision=acked["revision"],
                    response_notes="done",
                )

            worker = threading.Thread(target=_delayed_deliver, daemon=True)
            t0 = time.monotonic()
            worker.start()
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0", "id": 99, "method": "tools/call",
                    "params": {
                        "name": "coop_handshake_wait",
                        "arguments": {
                            "project_root": str(root),
                            "after_seq": cursor_before_ack,
                            "handshake_id": offered["handshake_id"],
                            "target_states": ["delivered"],
                            "timeout_sec": 3.0,
                            "poll_interval_sec": 0.05,
                        },
                    },
                },
                project_root=root,
            )
            worker.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(resp["result"]["isError"])
            body = resp["result"]["structuredContent"]
            self.assertEqual(body["outcome"], "matched")
            self.assertTrue(body["matched"])
            self.assertEqual(body["handshake"]["state"], "delivered")
            self.assertLess(elapsed, 1.0)
            wrong_actor = wait_for_handshake_confirmation(
                root, after_seq=body["latest_seq"], handshake_id=offered["handshake_id"],
                target_states=["delivered"], actor_session_id="sess-discuss", timeout_sec=0.05,
            )
            self.assertEqual(wrong_actor["outcome"], "timed_out")
            right_actor = wait_for_handshake_confirmation(
                root, after_seq=body["latest_seq"], handshake_id=offered["handshake_id"],
                target_states=["delivered"], actor_session_id="sess-code", timeout_sec=0.05,
            )
            self.assertEqual(right_actor["outcome"], "matched")

    def test_n01_rotate_event_and_best_effort_publication_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            head = _init_active_git_repo(root)
            reg = register_desktop_session(
                root, session_id="sess-rot", pool="pool-a", model="m-a",
                interaction_mode="code", declared_family="google-gemini",
            )
            before_seq = read_handshake_events(root)["latest_seq"]
            pkt = rotate_desktop_session(
                root, old_session_id="sess-rot",
                rotation_auth_token=reg["rotation_auth_token"],
                idempotency_key="rot-1", handoff_summary="Clean cutover",
                writer_stopped_attested=True,
            )
            waited = wait_for_handshake_confirmation(
                root, after_seq=before_seq, event_types=["session_rotated"],
                actor_session_id="sess-rot", timeout_sec=0.5, poll_interval_sec=0.05,
            )
            self.assertEqual(waited["outcome"], "matched")
            self.assertEqual(waited["matched_event"]["next_session_id"], pkt["next_session_id"])

            reg2 = register_desktop_session(
                root, session_id=pkt["next_session_id"], pool="pool-a", model="m-a",
                interaction_mode="code", declared_family="google-gemini",
                handoff_grant_token=pkt["handoff_grant_token"],
            )
            self.assertIsNotNone(reg2["rotation_auth_token"])
            with mock.patch(
                "synodx.storage.ledgers.store_handshake_events.append_handshake_event",
                side_effect=OSError("disk_full"),
            ):
                off = offer_handshake(
                    root, kind="wp_delegation", from_session_id=pkt["next_session_id"],
                    to_role="impl", idempotency_key="off-resilient",
                    summary="Must still commit ledger", input_baseline_revision=head,
                    write_set=["src.py"],
                )
            self.assertEqual(off["state"], "offered")

    def test_n01c_owner_dead_post_exit_reconciliation_and_invalid_predicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            head = _init_active_git_repo(root)
            with self.assertRaises(RoleHandshakePolicyError) as ctx:
                wait_for_handshake_confirmation(root, timeout_sec=0.1)
            self.assertEqual(ctx.exception.code, "wait_predicate_required")

            dead_res = wait_for_handshake_confirmation(
                root, event_types=["slice_closeout_committed"], watch_pid=999999,
                pid_probe_fn=lambda _pid: ("dead", None), timeout_sec=1.0, poll_interval_sec=0.05,
            )
            self.assertEqual(dead_res["outcome"], "owner_dead")
            self.assertFalse(dead_res["matched"])

            register_desktop_session(
                root, session_id="s1", pool="p1", model="m1",
                interaction_mode="discuss", declared_family="openai-gpt",
            )
            off = offer_handshake(
                root, kind="review_request", from_session_id="s1", to_role="rev",
                idempotency_key="rev-1", summary="Review", input_baseline_revision=head,
            )
            matched_after_exit = wait_for_handshake_confirmation(
                root, handshake_id=off["handshake_id"], target_states=["offered"],
                watch_pid=999999, pid_probe_fn=lambda _pid: ("dead", None), timeout_sec=0.2,
            )
            self.assertEqual(matched_after_exit["outcome"], "matched")

    def test_n02_compaction_cursor_gap_malformed_recovery_and_state_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            head = _init_active_git_repo(root)
            register_desktop_session(
                root, session_id="s-gap", pool="p1", model="m1",
                interaction_mode="discuss", declared_family="openai-gpt",
            )
            off = offer_handshake(
                root, kind="review_request", from_session_id="s-gap", to_role="rev",
                idempotency_key="gap-hs", summary="Check gap", input_baseline_revision=head,
            )
            ev_path = default_handshake_events_path(root)
            with open(ev_path, "ab") as handle:
                handle.write(b"{corrupt-trailing-line\n")
            for idx in range(10):
                append_handshake_event(
                    root, event_type="synthetic_tick", project_id="proj-notify",
                    state=f"s{idx}", max_events=4,
                )
            batch = read_handshake_events(root, after_seq=1)
            self.assertTrue(batch["cursor_gap"])
            self.assertEqual(batch["malformed_lines"], 0)
            self.assertEqual(len(batch["events"]), 4)
            self.assertGreater(batch["oldest_seq"], 5)

            gap_wait = wait_for_handshake_confirmation(
                root, after_seq=1, event_types=["slice_closeout_committed"], timeout_sec=0.1,
            )
            self.assertEqual(gap_wait["outcome"], "cursor_gap")
            ahead_wait = wait_for_handshake_confirmation(
                root, after_seq=batch["latest_seq"] + 10,
                event_types=["slice_closeout_committed"], timeout_sec=0.1,
            )
            self.assertEqual(ahead_wait["outcome"], "cursor_ahead")
            reconciled = wait_for_handshake_confirmation(
                root, after_seq=1, handshake_id=off["handshake_id"],
                target_states=["offered"], timeout_sec=0.1,
            )
            self.assertEqual(reconciled["outcome"], "matched")

    def test_n03_viewer_allowlist_strips_all_prose_paths_and_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_active_git_repo(root)
            hlp = submit_owner_help_request(
                root, work_ref="SECRET_WORK_REF", role_id="SECRET_FREE_ROLE/path.py",
                title="SECRET_TITLE_PROSE", question="SECRET_QUESTION_BODY",
                options=["SECRET_OPT_A"], context_refs=["SECRET_PATH/foo.py"],
                severity="SECRET_FREE_SEVERITY", dedup_key="SECRET_DEDUP",
            )
            append_communication_record(
                root,
                {
                    "comm_id": "SECRET_CUSTOM_COMM",
                    "note": "SECRET_CUSTOM_NOTE",
                    "source_channel": "SECRET_FREE_CHANNEL",
                    "intent_type": "SECRET_FREE_INTENT",
                    "action": "SECRET_FREE_ACTION",
                },
            )
            apply_owner_intent(
                root, intent_type="resolve_help_request", idempotency_key="idem-res-1",
                expected_revision=hlp["inbox_revision"], actor_id="SECRET_ACTOR",
                payload={
                    "help_id": hlp["help_id"], "selected_option": "SECRET_OPT_A",
                    "note": "SECRET_OWNER_NOTE", "crystallize_draft_lesson": True,
                    "lesson_summary": "SECRET_LESSON_SUMMARY",
                },
            )
            apply_owner_intent(
                root, intent_type="set_dispatch_control", idempotency_key="idem-pause-1",
                expected_revision=hlp["inbox_revision"] + 1, actor_id="SECRET_ACTOR",
                payload={"action": "pause", "reason": "SECRET_PAUSE_REASON", "work_ref": "SECRET_WORK_REF"},
            )
            rt = resolve_project_runtime_dir(root)
            (rt / "session-ledger.json").write_text("{corrupt-session-ledger", encoding="utf-8")

            viewer_box = get_action_inbox(root, viewer_redacted=True)
            serialized = json.dumps(viewer_box, ensure_ascii=False)
            for sentinel in (
                "SECRET_WORK_REF", "SECRET_TITLE_PROSE", "SECRET_QUESTION_BODY",
                "SECRET_OPT_A", "SECRET_PATH", "SECRET_DEDUP", "SECRET_ACTOR",
                "SECRET_OWNER_NOTE", "SECRET_LESSON_SUMMARY", "SECRET_PAUSE_REASON",
                "SECRET_FREE_ROLE", "SECRET_FREE_SEVERITY", "SECRET_CUSTOM_COMM",
                "SECRET_CUSTOM_NOTE", "SECRET_FREE_CHANNEL", "SECRET_FREE_INTENT",
                "SECRET_FREE_ACTION", str(root),
            ):
                self.assertNotIn(sentinel, serialized)
            self.assertTrue(viewer_box["redacted"])
            self.assertEqual(len(viewer_box["ledger_alerts"]), 1)
            self.assertNotIn("project_root", viewer_box["ledger_alerts"][0])

            owner_box = get_action_inbox(root, viewer_redacted=False)
            self.assertIn("SECRET_TITLE_PROSE", json.dumps(owner_box, ensure_ascii=False))

    def test_n04_corrupt_ledgers_surface_needs_me_alerts_and_degrade_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            head = _init_active_git_repo(root)
            register_desktop_session(
                root, session_id="s-ok", pool="p1", model="m1",
                interaction_mode="discuss", declared_family="openai-gpt",
            )
            off = offer_handshake(
                root, kind="review_request", from_session_id="s-ok", to_role="rev",
                idempotency_key="ok-hs", summary="Valid hs", input_baseline_revision=head,
            )
            rt = resolve_project_runtime_dir(root)
            s_file = rt / "session-ledger.json"
            saved_session = s_file.read_text(encoding="utf-8")
            s_file.write_text("{broken-json", encoding="utf-8")

            inbox = query_project_inbox([root])
            kinds = [item["item_kind"] for item in inbox["items"]]
            self.assertIn("collab_ledger_alert", kinds)
            self.assertIn("handshake", kinds)
            self.assertEqual(inbox["items"][0]["bucket"], "needs_me")
            collab_box = summarize_collab_action_inbox(root)
            self.assertEqual(collab_box["collaboration_summary"]["status"], "degraded")
            self.assertEqual(len(collab_box["handshakes"]), 1)
            self.assertEqual(collab_box["handshakes"][0]["handshake_id"], off["handshake_id"])
            live_sum = summarize_live_multi_agent_collaboration(root)
            self.assertEqual(live_sum["status"], "degraded")

            s_file.write_text(saved_session, encoding="utf-8")
            repaired = summarize_live_multi_agent_collaboration(root)
            self.assertEqual(repaired["status"], "active")

    def test_n05_archive_temp_cleanup_preserves_existing_archive_and_primary_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_active_git_repo(root)
            rt = resolve_project_runtime_dir(root)
            diag = rt / "self-host-audits"
            diag.mkdir(parents=True, exist_ok=True)
            target = diag / "sample.json"
            target.write_text('{"ok": true}\n', encoding="utf-8")
            arch_dir = Path(tmp) / "archives"
            first = create_verified_runtime_archive(
                root, ".git/synodx/self-host-audits/sample.json", target, "fp-1",
                archive_dir=arch_dir,
            )
            arch_path = Path(first["archive_path"])
            prior_bytes = arch_path.read_bytes()

            calls = {"n": 0}
            def _flaky_sha(_p: Path) -> tuple[str, int]:
                calls["n"] += 1
                return ("a" * 64, 10) if calls["n"] == 1 else ("b" * 64, 10)

            with mock.patch("synodx.telemetry.gc.runtime_gc_admission._sha256", side_effect=_flaky_sha):
                with self.assertRaises(GcAdmissionError) as ctx:
                    create_verified_runtime_archive(
                        root, ".git/synodx/self-host-audits/sample.json", target, "fp-2",
                        archive_dir=arch_dir,
                    )
            self.assertEqual(ctx.exception.code, "archive_readback_mismatch")
            self.assertEqual(arch_path.read_bytes(), prior_bytes)
            self.assertEqual(list(arch_dir.glob("*.tmp.tar")), [])

            def _partial_archive_crash(_src: Path, dst: Path) -> None:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(b"partial-disk-full")
                raise OSError("disk_full")

            with mock.patch("synodx.telemetry.gc.runtime_gc_admission._archive", side_effect=_partial_archive_crash):
                with self.assertRaises(OSError):
                    create_verified_runtime_archive(
                        root, ".git/synodx/self-host-audits/sample.json", target, "fp-3",
                        archive_dir=arch_dir,
                    )
            self.assertEqual(arch_path.read_bytes(), prior_bytes)
            self.assertEqual(list(arch_dir.glob("*.tmp.tar")), [])

    def test_b1_b2_large_backlog_drain_and_bounded_lock_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_active_git_repo(root)
            for idx in range(620):
                append_handshake_event(
                    root, event_type="slice_closeout_committed" if idx == 610 else "tick",
                    project_id="proj-notify", commit_sha="a" * 40 if idx == 610 else None,
                )
            matched = wait_for_handshake_confirmation(
                root, after_seq=0, event_types=["slice_closeout_committed"],
                watch_pid=999999, pid_probe_fn=lambda _p: ("dead", None), timeout_sec=0.0,
            )
            self.assertEqual(matched["outcome"], "matched")
            self.assertEqual(matched["matched_event"]["seq"], 611)

            ev_path = default_handshake_events_path(root)
            lock_path = ev_path.with_name(ev_path.name + ".lock")
            ready, release = threading.Event(), threading.Event()
            from synodx.storage.ledgers.store_locked_json import locked_file

            def _hold_lock() -> None:
                with locked_file(ev_path, lock_error_factory=RuntimeError):
                    ready.set()
                    release.wait(timeout=2.0)

            holder = threading.Thread(target=_hold_lock, daemon=True)
            holder.start()
            self.assertTrue(ready.wait(timeout=1.0))
            t0 = time.monotonic()
            try:
                timed = wait_for_handshake_confirmation(
                    root, after_seq=0, event_types=["slice_closeout_committed"],
                    timeout_sec=0.08, poll_interval_sec=0.02,
                )
                elapsed = time.monotonic() - t0
            finally:
                release.set()
                holder.join(timeout=1.0)
            self.assertTrue(lock_path.is_file())
            self.assertEqual(timed["outcome"], "ledger_unavailable")
            self.assertLess(elapsed, 0.8)


if __name__ == "__main__":
    unittest.main()
