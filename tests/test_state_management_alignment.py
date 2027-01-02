"""Regression tests verifying state management alignment with the SynodX architecture."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from synodx.orchestration.mobile import mobile_task_turn_isolation as iso
from synodx.orchestration.mobile.mobile_task_turn_store import (
    create_task_turn,
    get_task_turn,
    recover_interrupted_turns,
    resolve_turn_store_dir,
    update_task_turn,
)
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    finalize_plan_review,
    freeze_plan_candidate,
    resume_stalled_plan_review,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
    submit_r2_cross_review,
)
from synodx.orchestration.scheduler.feature_lifecycle import (
    COMMAND_RETENTION,
    apply_feature_command,
    read_feature,
)
from synodx.orchestration.scheduler.owner_intent_gateway import (
    PROCESSED_INTENTS_CAP,
    OwnerIntentError,
    apply_owner_intent,
    submit_owner_help_request,
)
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub
from synodx.policy.plan_review.plan_review_stall import evaluate_plan_review_stall
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer
from synodx.storage.ledgers.persistent_event_cursor_stream import (
    PersistentEventCursorStream,
)
from synodx.storage.ledgers.store_plan_cross_review import (
    load_plan_review_ledger,
    mutate_plan_review_ledger,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    save_session_ledger,
)
from synodx.storage.ledgers.store_stage_budget_ledger import read_stage_budget_totals
from synodx.telemetry.gc.ledger_retention_compactor import compact_collaboration_ledgers
from synodx.telemetry.gc.runtime_gc_admission import acquire_object_fence, release_object_fence
from tests import test_plan_shortage as plan_fixture
from tests.test_stage_review_budget import base_policy, base_state

_SHA_A = "a" * 64
_SHA_B = "b" * 64
_BASE_COMMIT = "c" * 40


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "StateTest",
        "GIT_AUTHOR_EMAIL": "state@example.com",
        "GIT_COMMITTER_NAME": "StateTest",
        "GIT_COMMITTER_EMAIL": "state@example.com",
    }
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-qm", "init", "--allow-empty"],
        check=True, env=env,
    )


class StateManagementAlignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_feature_lifecycle_evolution_delegation_epochs_terminals_and_bounded_commands(self) -> None:
        root = self.base / "feat-repo"
        _init_git_repo(root)

        self.assertTrue(apply_feature_command(
            root, task_id="task-big", command_id="c1", expected_revision=0,
            action="create", payload={"feature_id": "f-big"},
        )["ok"])
        self.assertTrue(apply_feature_command(
            root, task_id="task-big", command_id="c2", expected_revision=1,
            action="bind_plan", payload={"plan_id": "plan-v1", "plan_sha256": _SHA_A},
        )["ok"])
        # Evolving plan under the same stable task_id preserves history without new task_id.
        self.assertTrue(apply_feature_command(
            root, task_id="task-big", command_id="c3", expected_revision=2,
            action="bind_plan", payload={"plan_id": "plan-v2", "plan_sha256": _SHA_B},
        )["ok"])
        # Cross-surface delegation and revocation bump monotonic lease_epoch.
        self.assertTrue(apply_feature_command(
            root, task_id="task-big", command_id="c4", expected_revision=3,
            action="delegate", payload={"surface": "desktop", "session_id": "sess-1"},
        )["ok"])
        snap_del = read_feature(root, task_id="task-big")["snapshot"]
        self.assertEqual(snap_del["plan"], {"plan_id": "plan-v2", "plan_sha256": _SHA_B})
        self.assertEqual(snap_del["plan_history"], [{"plan_id": "plan-v1", "plan_sha256": _SHA_A}])
        self.assertEqual(snap_del["lease_epoch"], 1)
        self.assertEqual(snap_del["delegation"], {
            "surface": "desktop", "session_id": "sess-1", "lease_epoch": 1,
        })

        self.assertTrue(apply_feature_command(
            root, task_id="task-big", command_id="c5", expected_revision=4,
            action="revoke", payload={},
        )["ok"])
        snap_rev = read_feature(root, task_id="task-big")["snapshot"]
        self.assertEqual(snap_rev["lease_epoch"], 2)
        self.assertIsNone(snap_rev["delegation"])

        # Drive > COMMAND_RETENTION commands to verify bounded command map pruning.
        rev = snap_rev["revision"]
        for idx in range(140):
            r1 = apply_feature_command(
                root, task_id="task-big", command_id=f"p-{idx}", expected_revision=rev,
                action="pause", payload={},
            )
            self.assertTrue(r1["ok"])
            rev = r1["revision"]
            r2 = apply_feature_command(
                root, task_id="task-big", command_id=f"r-{idx}", expected_revision=rev,
                action="resume", payload={},
            )
            self.assertTrue(r2["ok"])
            rev = r2["revision"]
        state_path = resolve_project_runtime_dir(root) / "feature-lifecycle" / "task-big.json"
        raw_record = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(raw_record["commands"]), COMMAND_RETENTION)

        # Complete acceptance -> terminal completed state.
        req_acc = apply_feature_command(
            root, task_id="task-big", command_id="acc-req", expected_revision=rev,
            action="request_acceptance", payload={},
        )
        self.assertTrue(req_acc["ok"])
        done = apply_feature_command(
            root, task_id="task-big", command_id="acc-done", expected_revision=req_acc["revision"],
            action="complete_acceptance", payload={},
        )
        self.assertEqual((done["ok"], done["state"]), (True, "completed"))
        after_done = apply_feature_command(
            root, task_id="task-big", command_id="late-cancel", expected_revision=done["revision"],
            action="cancel", payload={},
        )
        self.assertEqual((after_done["ok"], after_done["code"]), (False, "feature_invalid_transition"))

    def test_persistent_event_cursor_stream_cross_instance_replay_and_eviction(self) -> None:
        root = self.base / "evt-repo"
        _init_git_repo(root)

        writer_stream = PersistentEventCursorStream(root, max_events=8)
        self.assertIsInstance(writer_stream, EventCursorBuffer)
        # Lazy disk creation: no event-stream files before first event.
        self.assertFalse((resolve_project_runtime_dir(root) / "event-stream" / "events.jsonl").exists())

        apply_feature_command(
            root, task_id="task-evt", command_id="e1", expected_revision=0,
            action="create", payload={"feature_id": "fe"},
        )
        # Separate reader instance sees the durable epoch and event written by feature_lifecycle.
        reader_stream = PersistentEventCursorStream(root, max_events=8)
        self.assertEqual(reader_stream.latest_seq, 1)
        first_cursor = f"{reader_stream.epoch_id}:0"
        replayed = reader_stream.resume_from_cursor(first_cursor)
        self.assertEqual(replayed["mode"], "delta_replay")
        self.assertEqual(replayed["events"][0]["event_type"], "feature_lifecycle_updated")

        c1 = replayed["latest_cursor"]
        writer_stream.append_event("wave_completed", {"wave_id": "w1"}, state_revision="2")
        waited = reader_stream.wait_for_after(1, timeout=0.5)
        self.assertEqual([item["seq"] for item in waited], [2])
        delta2 = reader_stream.resume_from_cursor(c1)
        self.assertEqual([item["seq"] for item in delta2["events"]], [2])

        # Exceed max_events=8 -> seq 1 is evicted cleanly on disk and triggers resync_required.
        for idx in range(10):
            writer_stream.append_event("tick", {"i": idx})
        restarted = PersistentEventCursorStream(root, max_events=8)
        self.assertEqual(restarted.epoch_id, reader_stream.epoch_id)
        evicted = restarted.resume_from_cursor(c1)
        self.assertEqual((evicted["mode"], evicted["reason"]), ("resync_required", "cursor_evicted"))

    def test_turn_three_state_restart_reconciliation_and_branch_pause(self) -> None:
        root = self.base / "turn-repo"
        state = self.base / "turn-state"
        root.mkdir()
        turns_dir = resolve_turn_store_dir(root, state)

        # 1) Confirmed not_started (process_spawned=False) -> requeued without orphan isolation.
        t_not_started = create_task_turn(root, prompt="retry me", state_dir=state, now_ts=1.0)
        update_task_turn(
            root, t_not_started["turn_id"],
            {"status": "running", "process_spawned": False}, state_dir=state, now_ts=2.0,
        )
        # 2) Already applied (qualified_stop_proven=True + settled_status="completed") -> backfilled.
        t_applied = create_task_turn(root, prompt="already done", state_dir=state, now_ts=1.5)
        update_task_turn(
            root, t_applied["turn_id"],
            {"status": "running", "qualified_stop_proven": True, "settled_status": "completed"},
            state_dir=state, now_ts=2.0,
        )
        recovered_1 = recover_interrupted_turns(
            root, state_dir=state, on_orphan=iso.isolate_orphan_turn, strict_corrupt=True, now_ts=3.0,
        )
        by_id = {row["turn_id"]: row for row in recovered_1}
        self.assertIsNone(iso.get_active_isolation(turns_dir))
        self.assertEqual(
            (by_id[t_not_started["turn_id"]]["status"],
             by_id[t_not_started["turn_id"]]["not_started_retry_count"],
             by_id[t_not_started["turn_id"]]["recovery_disposition"]),
            ("queued", 1, "requeued_not_started"),
        )
        self.assertEqual(
            (by_id[t_applied["turn_id"]]["status"],
             by_id[t_applied["turn_id"]]["recovery_disposition"]),
            ("completed", "backfilled_applied"),
        )

        # 3) Unknown / in-flight -> isolates worktree AND pauses downstream queued sibling turn.
        t_inflight = create_task_turn(
            root, prompt="inflight", fanout_id="fan-1", state_dir=state, now_ts=4.0,
        )
        t_downstream = create_task_turn(
            root, prompt="downstream", fanout_id="fan-1", state_dir=state, now_ts=5.0,
        )
        update_task_turn(
            root, t_inflight["turn_id"],
            {"status": "running", "process_spawned": True}, state_dir=state, now_ts=5.5,
        )
        recover_interrupted_turns(
            root, state_dir=state, on_orphan=iso.isolate_orphan_turn, strict_corrupt=True, now_ts=6.0,
        )
        self.assertIsNotNone(iso.get_active_isolation(turns_dir))
        failed_row = get_task_turn(root, t_inflight["turn_id"], state_dir=state)
        self.assertEqual(
            (failed_row["status"], failed_row["error_code"], failed_row["recovery_disposition"]),
            ("failed", "interrupted_on_restart", "isolated_unknown_inflight"),
        )
        downstream_row = get_task_turn(root, t_downstream["turn_id"], state_dir=state)
        self.assertTrue(downstream_row["paused_deferred"])
        self.assertEqual(downstream_row["pause_reason"], "prior_turn_unproven_on_restart")

    def _setup_hub_with_task_stamped_plan(self, task_id: str = "task-big"):
        fixture = plan_fixture.PlanShortageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        cfg_path = fixture.ledger.parent / "project-config.json"
        cfg_data = json.loads(cfg_path.read_bytes())
        cfg_data["require_plan_review"] = True
        cfg_data["routine_package_review_policy"] = {
            "enabled": True, "milestone_enabled": True,
            "min_formal_seats": 1, "milestone_min_formal_seats": 1,
            "routine_code_review_mode": "formal", "plan_cross_review_mode": "on_disagreement",
        }
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        current = plan_fixture._fake_quorum(fixture.root)
        for key in ("effective", "config_view", "policy_digest"):
            fixture.quorum[key] = current[key]
        fixture.quorum["shortage_decision"] = replace(
            fixture.quorum["shortage_decision"], policy_digest=current["policy_digest"],
        )
        self.assertTrue(fixture.review().get("approved"))

        def _stamp_task(led: dict) -> dict:
            led["plans"]["plan-a"]["task_id"] = task_id
            return led["plans"]["plan-a"]["anchor"]

        _, anchor = mutate_plan_review_ledger(fixture.ledger, _stamp_task)
        hub = UnifiedSchedulerHub(
            fixture.root,
            project_entries=[{
                "project_id": "scope-demo",
                "target_root": str(fixture.root),
                "config_path": str(cfg_path),
            }],
        )
        self.addCleanup(hub.stop, 0.2)
        apply_feature_command(
            fixture.root, task_id=task_id, command_id="c1", expected_revision=0,
            action="create", payload={},
        )
        bound = apply_feature_command(
            fixture.root, task_id=task_id, command_id="c2", expected_revision=1,
            action="bind_plan", payload={"plan_id": "plan-a", "plan_sha256": anchor["plan_sha256"]},
        )
        return fixture, hub, anchor, bound["revision"]

    def test_hub_decoupled_task_plan_and_unified_pause(self) -> None:
        fixture, hub, anchor, rev = self._setup_hub_with_task_stamped_plan()
        state = base_state(version=rev, scope="scope-demo", count_used=0, count_reserved=0)
        policy = base_policy(version=rev, scope="scope-demo", count_limit=1)

        allow = hub.feature_stage_decision(
            fixture.root, task_id="task-big", paths=["src/app.py"],
            state=state, policy=policy, action="submit",
        )
        self.assertEqual(allow, {"decision": "allow", "reason": "submit_allowed"})

        apply_feature_command(
            fixture.root, task_id="task-rogue", command_id="r1", expected_revision=0,
            action="create", payload={},
        )
        r_bound = apply_feature_command(
            fixture.root, task_id="task-rogue", command_id="r2", expected_revision=1,
            action="bind_plan", payload={"plan_id": "plan-a", "plan_sha256": anchor["plan_sha256"]},
        )
        rogue_state = base_state(version=r_bound["revision"], scope="scope-demo")
        rogue_pol = base_policy(version=r_bound["revision"], scope="scope-demo")
        self.assertEqual(
            hub.feature_stage_decision(
                fixture.root, task_id="task-rogue", paths=["src/app.py"],
                state=rogue_state, policy=rogue_pol, action="submit",
            )["reason"],
            "task_plan_mismatch",
        )

        paused_intent = apply_owner_intent(
            fixture.root, intent_type="set_dispatch_control", idempotency_key="p-1",
            expected_revision=1, actor_id="owner", payload={"action": "pause", "reason": "hold"},
        )
        self.assertEqual(
            hub.feature_stage_decision(
                fixture.root, task_id="task-big", paths=["src/app.py"],
                state=state, policy=policy, action="submit",
            ),
            {"decision": "hold", "reason": "project_dispatch_paused"},
        )
        apply_owner_intent(
            fixture.root, intent_type="set_dispatch_control", idempotency_key="r-1",
            expected_revision=paused_intent["inbox_revision"], actor_id="owner",
            payload={"action": "resume", "reason": ""},
        )

    def test_hub_persistent_stage_budget_reservation_and_settlement(self) -> None:
        fixture, hub, _anchor, rev = self._setup_hub_with_task_stamped_plan()
        state = base_state(
            version=rev, scope="scope-demo",
            count_used=0, count_reserved=0, revision_count=0, stall_count=0,
        )
        policy = base_policy(version=rev, scope="scope-demo", count_limit=1, max_revisions=1, max_stall=1)

        res1 = hub.reserve_feature_stage_budget(
            fixture.root, task_id="task-big", reservation_id="res-1",
            paths=["src/app.py"], state=state, policy=policy, action="submit", count_delta=1,
        )
        self.assertTrue(res1["ok"])
        res_dup = hub.reserve_feature_stage_budget(
            fixture.root, task_id="task-big", reservation_id="res-1b",
            paths=["src/app.py"], state=state, policy=policy, action="submit", count_delta=1,
        )
        self.assertEqual(
            (res_dup["ok"], res_dup["decision"], res_dup["reason"]),
            (False, "hold", "count_budget_exceeded"),
        )
        settled_ns = hub.settle_feature_stage_budget(
            fixture.root, task_id="task-big", stage=state["stage"],
            reservation_id="res-1", outcome="not_started", count_actual=1,
        )
        self.assertTrue(settled_ns["ok"])
        totals_ns = read_stage_budget_totals(fixture.root, task_id="task-big", stage=state["stage"])
        self.assertEqual(
            (totals_ns["count_used"], totals_ns["revision_count"], totals_ns["technical_retry_count"]),
            (0, 0, 1),
        )

        res2 = hub.reserve_feature_stage_budget(
            fixture.root, task_id="task-big", reservation_id="res-2",
            paths=["src/app.py"], state=state, policy=policy, action="submit", count_delta=1,
        )
        self.assertTrue(res2["ok"])
        hub.settle_feature_stage_budget(
            fixture.root, task_id="task-big", stage=state["stage"],
            reservation_id="res-2", outcome="stalled", count_actual=1,
        )
        revise_state = base_state(
            version=rev, scope="scope-demo", review_comments=["fix"], user_revision_allowed=True,
            revision_count=0, stall_count=0,
        )
        revise_pol = base_policy(version=rev, scope="scope-demo", count_limit=5, max_revisions=1, max_stall=1)
        self.assertEqual(
            hub.feature_stage_decision(
                fixture.root, task_id="task-big", paths=["src/app.py"],
                state=revise_state, policy=revise_pol, action="revise",
            ),
            {"decision": "hold", "reason": "revision_limit_reached"},
        )

    def test_cross_plan_task_stall_lineage_and_metered_owner_resume(self) -> None:
        repo = self.base / "stall-task-repo"
        _init_git_repo(repo)
        no_global = self.base / "no-global.json"
        ledger = default_plan_review_ledger_path(repo)

        def _drive_task_plan(pid: str, *, supersedes: str | None = None) -> dict:
            sha = hashlib.sha256(pid.encode("utf-8")).hexdigest()
            freeze_plan_candidate(
                ledger, plan_id=pid, plan_sha256=sha, base_commit=_BASE_COMMIT,
                goal_digest=f"goal {pid}", acceptance_criteria=["ac"],
                required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], cross_review_mode="on_disagreement",
                supersedes=supersedes, task_id="task-same", max_review_stall_rounds=2,
                project_root=repo, global_config_path=no_global,
            )
            start_blind_round1(ledger, plan_id=pid)
            submit_r1_review(ledger, plan_id=pid, submission={
                "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "c:m1",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "plan_sha256": sha, "verdict": "CHANGES_REQUESTED", "summary": "fix",
                "findings": [{
                    "finding_id": f"{pid}-F1", "severity": "Major",
                    "category": "arch", "claim": "fix", "evidence": "sec 1", "suggested_fix": "do x",
                }],
            })
            submit_r1_review(ledger, plan_id=pid, submission={
                "seat": "SUP-1", "origin_family": "xai", "actor_id": "g:m2",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "plan_sha256": sha, "verdict": "PASS", "summary": "ok", "findings": [],
            })
            sealed = seal_r1_and_start_r2(ledger, plan_id=pid)
            if sealed["r2_triggered"]:
                bsha = sealed["r1_bundle_sha256"]
                submit_r2_cross_review(ledger, plan_id=pid, submission={
                    "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "c:m1",
                    "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                    "plan_sha256": sha, "r1_bundle_sha256": bsha,
                    "verdict": "CHANGES_REQUESTED", "summary": "open",
                    "cross_examinations": [], "new_findings": [],
                })
                submit_r2_cross_review(ledger, plan_id=pid, submission={
                    "seat": "SUP-1", "origin_family": "xai", "actor_id": "g:m2",
                    "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                    "plan_sha256": sha, "r1_bundle_sha256": bsha,
                    "verdict": "PASS", "summary": "endorse",
                    "cross_examinations": [{"finding_ref": f"{pid}-F1", "stance": "endorse", "rationale": "agree"}],
                    "new_findings": [],
                })
            return finalize_plan_review(ledger, plan_id=pid, project_root=repo, global_config_path=no_global)

        _drive_task_plan("tp-1")
        # Omitting supersedes on tp-2 under the SAME task_id still accumulates 2/2 stall rounds!
        fin2 = _drive_task_plan("tp-2", supersedes=None)
        self.assertEqual(fin2["stall_evaluation"]["consecutive_stall_rounds"], 2)
        self.assertTrue(fin2["stall_evaluation"]["escalation_required"])

        # Attempting to mint tp-3 without supersedes under the same stalled task_id is blocked!
        with self.assertRaises(PlanCrossReviewEngineError) as blocked_err:
            freeze_plan_candidate(
                ledger, plan_id="tp-3", plan_sha256=_SHA_A, base_commit=_BASE_COMMIT,
                goal_digest="g3", acceptance_criteria=["ac"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"],
                task_id="task-same", max_review_stall_rounds=2, project_root=repo,
                global_config_path=no_global,
            )
        self.assertEqual(blocked_err.exception.code, "plan_review_stall_escalation_required")

        # Metered owner resume grants exactly +1 round (not a full 2-round reset) and binds SHA.
        resumed = resume_stalled_plan_review(
            ledger, plan_id="tp-2", actor_id="owner", reason="one more attempt",
            added_rounds=1, added_cost_usd=0.25, project_root=repo,
            global_config_path=no_global,
        )
        entry = resumed["owner_stall_resumes"][-1]
        self.assertEqual((entry["target_plan_id"], entry["added_rounds"], entry["added_cost_usd"]), ("tp-2", 1, 0.25))

        fin3 = _drive_task_plan("tp-3", supersedes="tp-2")
        self.assertEqual(fin3["stall_evaluation"]["consecutive_stall_rounds"], 1)
        self.assertEqual(fin3["stall_evaluation"]["metered_added_rounds_cap"], 1)
        self.assertTrue(fin3["stall_evaluation"]["escalation_required"])

        # Forged target_plan_sha256 in owner_stall_resumes does NOT bypass stall evaluation.
        plans = load_plan_review_ledger(ledger)["plans"]
        plans["tp-3"]["owner_stall_resumes"] = [{
            "actor_id": "owner", "reason": "forged",
            "target_plan_id": "tp-3", "target_plan_sha256": "0" * 64,
        }]
        ev_forged = evaluate_plan_review_stall(plans, "tp-3", max_review_stall_rounds=2)
        self.assertTrue(ev_forged["escalation_required"])

    def test_zero_intrusion_gc_fence_bounded_intents_and_compactor_cleanup(self) -> None:
        repo = self.base / "zi-repo"
        _init_git_repo(repo)

        # 1) Zero-intrusion .git/synodx/mobile_sync shares object fence with runtime GC.
        fence, token = acquire_object_fence(
            repo, ".git/synodx/mobile_sync", owner_id="gc", plan_id="p1", plan_digest="d" * 64,
        )
        try:
            with self.assertRaises(OwnerIntentError) as fenced_err:
                submit_owner_help_request(
                    repo, work_ref="w1", role_id="r1", title="Help", question="Proceed?",
                )
            self.assertEqual((fenced_err.exception.code, fenced_err.exception.status_code), ("runtime_object_fenced", 409))
        finally:
            release_object_fence(fence, token)

        # 2) Bounded processed_intents cap (PROCESSED_INTENTS_CAP = 256).
        rev = 1
        for idx in range(PROCESSED_INTENTS_CAP + 20):
            action = "pause" if idx % 2 == 0 else "resume"
            out = apply_owner_intent(
                repo, intent_type="set_dispatch_control", idempotency_key=f"ik-{idx}",
                expected_revision=rev, actor_id="owner", payload={"action": action, "reason": "t"},
            )
            rev = out["inbox_revision"]
        inbox_file = resolve_project_runtime_dir(repo) / "mobile_sync" / "inbox-state.json"
        saved_inbox = json.loads(inbox_file.read_text(encoding="utf-8"))
        self.assertEqual(len(saved_inbox["processed_intents"]), PROCESSED_INTENTS_CAP)

        # 3) Collaboration compactor prunes terminal aged intents, aged messages, and orphan worktree projections.
        rt_dir = resolve_project_runtime_dir(repo)
        s_path = rt_dir / "session-ledger.json"
        body_text = "hello"
        body_sha = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
        save_session_ledger(s_path, {
            "schema": "session-thread-ledger/1",
            "sessions": {
                "s-live": {
                    "session_id": "s-live", "project_id": "zi", "status": "active",
                    "pool": "p", "model": "m", "permission_set": "readonly",
                    "revision": "1", "declared_family": "openai",
                },
            },
            "links": [],
            "intents": [
                {
                    "intent_id": "i-old", "requester_session_id": "s-gone",
                    "project_id": "zi", "permission_set": "readonly",
                    "status": "consumed", "created_at": 50, "expires_at": 100, "ttl_seconds": 50,
                },
                {
                    "intent_id": "i-pending", "requester_session_id": "s-live",
                    "project_id": "zi", "permission_set": "readonly",
                    "status": "pending", "created_at": 100, "expires_at": 99999999, "ttl_seconds": 60,
                },
            ],
            "messages": [
                {
                    "message_id": "m-orphan", "from_session_id": "s-gone1", "to_session_id": "s-gone2",
                    "project_id": "zi", "body": body_text, "body_sha256": body_sha,
                    "status": "delivered", "created_at": 50, "ttl_seconds": 50, "hops": 0, "expires_at": 100,
                },
                {
                    "message_id": "m-live", "from_session_id": "s-live", "to_session_id": "s-gone2",
                    "project_id": "zi", "body": body_text, "body_sha256": body_sha,
                    "status": "delivered", "created_at": 50, "ttl_seconds": 50, "hops": 0, "expires_at": 100,
                },
            ],
            "rotation_reservations": {},
            "policy": None,
        })
        orphan_proj = rt_dir / "derived-status" / "worktrees" / "wt-dead"
        orphan_proj.mkdir(parents=True, exist_ok=True)
        (orphan_proj / "worktree-meta.json").write_text(
            json.dumps({"worktree_path": str(self.base / "nonexistent-worktree")}),
            encoding="utf-8",
        )
        report = compact_collaboration_ledgers(repo, retention_days=1.0, apply=True, now_ts=10 * 86400)
        self.assertEqual(report["compacted_intent_count"], 1)
        self.assertEqual(report["compacted_message_count"], 1)
        self.assertEqual(report["cleaned_orphan_worktree_projections"], ["derived-status/worktrees/wt-dead"])
        self.assertFalse(orphan_proj.exists())
        after_s = load_session_ledger(s_path)
        self.assertEqual([i["intent_id"] for i in after_s["intents"]], ["i-pending"])
        self.assertEqual([m["message_id"] for m in after_s["messages"]], ["m-live"])


if __name__ == "__main__":
    unittest.main()
