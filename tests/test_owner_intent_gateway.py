"""Owner action inbox, lesson drafts, and dispatch control."""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.orchestration.scheduler.owner_intent_gateway import COMM_RECORD_SCHEMA, DRAFT_LESSON_SCHEMA, OWNER_INBOX_SCHEMA, OwnerIntentError, apply_owner_intent, collect_controlled_git_diff, get_action_inbox, get_mobile_sync_summary, resolve_mobile_sync_dir, submit_owner_help_request

def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "owner-gate", "GIT_AUTHOR_EMAIL": "owner-gate@example.com",
        "GIT_COMMITTER_NAME": "owner-gate", "GIT_COMMITTER_EMAIL": "owner-gate@example.com",
    })
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", os.fspath(root), *args], check=True,
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        timeout=30, shell=False,
    )

def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _run_git(root, "init")
    (root / "README.txt").write_text("seed\n", encoding="utf-8")
    _run_git(root, "add", "README.txt")
    _run_git(root, "commit", "-m", "seed")

def _intent(root, sync, intent, key, revision, payload, **extra):
    actor = extra.pop("actor_id", "peer-device")
    return apply_owner_intent(
        root, intent_type=intent, idempotency_key=key, expected_revision=revision,
        actor_id=actor, payload=payload, state_dir=sync, **extra,
    )

def _submit_racer(barrier, root, sync, index):
    barrier.wait()
    return submit_owner_help_request(
        root, work_ref=f"work-{index}", role_id="role-a", title="Choose", question="Which?",
        now_ts=10.0 + index, state_dir=sync)

def _apply_racer(barrier, root, sync, index):
    barrier.wait()
    try:
        return _intent(root, sync, "set_dispatch_control", f"pause-{index}", 7, {"action": "pause", "reason": "hold"})
    except OwnerIntentError as exc:
        return exc

class OwnerIntentGatewayTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _help(self):
        root, sync = self.base / "work", self.base / "sync"
        root.mkdir()
        item = submit_owner_help_request(
            root, work_ref="work-7", role_id="role-a", title="Choose", question="Which option?",
            options=("keep", "drop"), context_refs=("ctx-1",), now_ts=10.0, state_dir=sync,
        )
        return root, sync, item

    def test_error_and_sync_dir_selection(self):
        err = OwnerIntentError("sample_code")
        self.assertEqual((err.code, err.status_code, str(err)), ("sample_code", 400, "sample_code"))
        self.assertIsInstance(err, ValueError)
        observe = self.base / "observe"
        (observe / ".git").mkdir(parents=True)
        git_sync = observe / ".git" / "synodx" / "mobile_sync"
        self.assertEqual(resolve_mobile_sync_dir(observe), git_sync)
        managed = self.base / "managed"
        (managed / ".git").mkdir(parents=True)
        (managed / "coordination").mkdir()
        (managed / "coordination" / "project-config.json").write_text("{}", encoding="utf-8")
        managed_sync = managed / "coordination" / ".runtime" / "mobile_sync"
        self.assertEqual(resolve_mobile_sync_dir(managed), managed_sync)
        bare = self.base / "bare"
        (bare / "coordination").mkdir(parents=True)
        bare_sync = bare / "coordination" / ".runtime" / "mobile_sync"
        self.assertEqual(resolve_mobile_sync_dir(bare), bare_sync)
        loose = self.base / "loose"
        loose.mkdir()
        explicit = loose / "custom-sync"
        self.assertEqual(resolve_mobile_sync_dir(loose), loose / ".synodx" / "mobile_sync")
        self.assertEqual(resolve_mobile_sync_dir(loose, explicit), explicit)

    def test_summary_is_deterministic_and_read_only(self):
        root, sync = self.base / "plain", self.base / "plain" / "sync-state"
        root.mkdir()
        before = get_mobile_sync_summary(root, active_task_count=0, state_dir=sync)
        after = get_mobile_sync_summary(root, active_task_count=0, state_dir=sync)
        self.assertEqual(before, after)
        self.assertFalse(sync.exists())
        keys = ("inbox_revision", "dispatch_state", "open_help_count", "resolved_help_count", "draft_lesson_count", "communication_count")
        self.assertEqual([before[key] for key in keys], [1, "active", 0, 0, 0, 0])

    def test_observe_repo_does_not_pollute_worktree(self):
        root = self.base / "sample-repo"
        _init_repo(root)
        self.assertEqual(_run_git(root, "status", "--porcelain").stdout.strip(), "")
        item = submit_owner_help_request(
            root, work_ref="work-1", role_id="role-owner", title="Need a decision",
            question="Ship the slice?", options=("yes", "no"), context_refs=("ref-1",), now_ts=1000.0,
        )
        left = get_action_inbox(root, include_diff=True)
        right = get_action_inbox(root, include_diff=True)
        summary = get_mobile_sync_summary(root, active_task_count=0)
        self.assertEqual(left, right)
        self.assertEqual(summary, get_mobile_sync_summary(root, active_task_count=0))
        self.assertEqual(_run_git(root, "status", "--porcelain").stdout.strip(), "")
        self.assertTrue((root / ".git" / "synodx" / "mobile_sync" / "inbox-state.json").is_file())
        self.assertFalse((root / "coordination").exists())
        self.assertFalse((root / ".synodx").exists())
        self.assertEqual((left["schema"], left["help_requests"][0]["help_id"], left["git_diff"]["available"], left["git_diff"]["file_count"]), (OWNER_INBOX_SCHEMA, item["help_id"], True, 0))
        self.assertEqual((item["status"], item["resolution"], item["inbox_revision"]), ("open", None, 2))

    def test_controlled_git_diff_counts_and_truncates(self):
        root = self.base / "diff-repo"
        _init_repo(root)
        (root / "README.txt").write_text("seed\n" + "\n".join(f"added-{i}" for i in range(30)) + "\n", encoding="utf-8")
        (root / "extra.txt").write_text("second\n", encoding="utf-8")
        _run_git(root, "add", "README.txt", "extra.txt")
        wide = collect_controlled_git_diff(root, max_files=12, max_lines_per_file=60)
        head = _run_git(root, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(wide["head_commit"], head)
        self.assertEqual(wide["file_count"], 2)
        by_path = {row["path"]: row for row in wide["files"]}
        self.assertGreater(by_path["README.txt"]["additions"], 10)
        self.assertFalse(by_path["README.txt"]["truncated"])
        narrow = collect_controlled_git_diff(root, max_files=1, max_lines_per_file=4)
        self.assertEqual(narrow["file_count"], 1)
        self.assertTrue(narrow["files"][0]["truncated"])
        self.assertLessEqual(len(narrow["files"][0]["patch"].splitlines()), 4)
        plain = self.base / "not-git"
        plain.mkdir()
        missing = {"available": False, "head_commit": None, "file_count": 0, "files": []}
        self.assertEqual(collect_controlled_git_diff(plain), missing)
        with self.assertRaises(OwnerIntentError) as caught:
            collect_controlled_git_diff(self.base / "missing-dir")
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("invalid_project_root", 400))

    def test_cas_conflict_keeps_prior_revision(self):
        root, sync, item = self._help()
        with self.assertRaises(OwnerIntentError) as caught:
            _intent(root, sync, "resolve_help_request", "intent-1", item["inbox_revision"] - 1,
                    {"help_id": item["help_id"], "selected_option": "keep"}, now_ts=2.0)
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("inbox_revision_conflict", 409))
        state = json.loads((sync / "inbox-state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["inbox_revision"], state["help_requests"][0]["status"], state["processed_intents"]), (item["inbox_revision"], "open", {}))
        self.assertFalse((sync / "communications").exists())

    def test_idempotent_replay_versus_payload_mismatch(self):
        root, sync, item = self._help()
        payload = {"help_id": item["help_id"], "note": "use the safe default"}
        first = _intent(root, sync, "resolve_help_request", "same-key", item["inbox_revision"], payload, now_ts=3.0)
        replay = _intent(root, sync, "resolve_help_request", "same-key", 1, payload, now_ts=9.0)
        self.assertIs(first["idempotent_replay"], False)
        self.assertEqual((replay["idempotent_replay"], replay["communication_id"], replay["inbox_revision"], replay["draft_lesson_id"]), (True, first["communication_id"], first["inbox_revision"], None))
        self.assertEqual(len(list((sync / "communications").glob("*.json"))), 1)
        with self.assertRaises(OwnerIntentError) as caught:
            _intent(root, sync, "resolve_help_request", "same-key", first["inbox_revision"],
                    {"help_id": item["help_id"], "note": "different answer"})
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("idempotency_payload_mismatch", 409))
        summary = get_mobile_sync_summary(root, state_dir=sync)
        self.assertEqual(summary["inbox_revision"], first["inbox_revision"])
        self.assertEqual(summary["resolved_help_count"], 1)

    def test_draft_lesson_and_immutable_communication(self):
        root, sync, item = self._help()
        payload = {"help_id": item["help_id"], "selected_option": "keep", "note": "record the boundary",
                   "crystallize_draft_lesson": True, "lesson_summary": "Keep observe repos clean"}
        applied = _intent(root, sync, "resolve_help_request", "lesson-1", item["inbox_revision"], payload, now_ts=4.5)
        lesson = json.loads((sync / "draft_lessons" / f"{applied['draft_lesson_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual((lesson["schema"], lesson["status"]), (DRAFT_LESSON_SCHEMA, "draft"))
        self.assertIs(lesson["verified"], False)
        self.assertIs(lesson["active"], False)
        self.assertIs(lesson["requires_independent_evaluation"], True)
        self.assertEqual((lesson["source_help_id"], lesson["source_comm_id"], lesson["lesson_summary"]), (item["help_id"], applied["communication_id"], "Keep observe repos clean"))
        comm_path = sync / "communications" / f"{applied['communication_id']}.json"
        comm, frozen = json.loads(comm_path.read_text(encoding="utf-8")), comm_path.read_bytes()
        self.assertEqual(comm["schema"], COMM_RECORD_SCHEMA)
        self.assertEqual(comm["source_channel"], "paired_device_intent")
        self.assertEqual((comm["selected_option"], comm["note"], comm["recorded_at"]), ("keep", "record the boundary", 4.5))
        replay = _intent(root, sync, "resolve_help_request", "lesson-1", applied["inbox_revision"], payload)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(comm_path.read_bytes(), frozen)
        inbox = get_action_inbox(root, include_diff=False, state_dir=sync)
        self.assertIsNone(inbox["git_diff"])
        self.assertEqual((inbox["draft_lesson_count"], inbox["resolved_help_count"]), (1, 1))
        self.assertEqual(inbox["draft_lessons"][0]["active"], False)
        self.assertEqual(inbox["help_requests"][0]["status"], "resolved")

    def test_lesson_summary_falls_back_to_answer(self):
        root, sync, item = self._help()
        applied = _intent(
            root, sync, "resolve_help_request", "fallback-1", item["inbox_revision"],
            {"help_id": item["help_id"], "note": "only the note", "crystallize_draft_lesson": True}, now_ts=8.0,
        )
        lesson = json.loads((sync / "draft_lessons" / f"{applied['draft_lesson_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(lesson["lesson_summary"], "only the note")
        self.assertIs(lesson["verified"], False)
        self.assertIs(lesson["active"], False)
        self.assertEqual(lesson["status"], "draft")

    def test_dispatch_pause_resume_states(self):
        root, sync = self.base / "dispatch", self.base / "dispatch-sync"
        root.mkdir()
        paused = _intent(root, sync, "set_dispatch_control", "pause-1", 1,
                         {"action": "pause", "reason": "owner hold"}, active_task_count=2, now_ts=5.0)
        self.assertEqual((paused["dispatch_state"], paused["draft_lesson_id"]), ("paused_draining", None))
        draining = get_mobile_sync_summary(root, active_task_count=2, state_dir=sync)
        quiet = get_mobile_sync_summary(root, active_task_count=0, state_dir=sync)
        self.assertEqual((draining["dispatch_state"], quiet["dispatch_state"]), ("paused_draining", "paused_quiescent"))
        self.assertEqual(draining, get_mobile_sync_summary(root, active_task_count=2, state_dir=sync))
        inbox = get_action_inbox(root, active_task_count=0, include_diff=False, state_dir=sync)
        self.assertEqual(inbox["dispatch_reason"], "owner hold")
        self.assertEqual(inbox["communications"][0]["selected_option"], "pause")
        resumed = _intent(root, sync, "set_dispatch_control", "resume-1", paused["inbox_revision"],
                          {"action": "resume", "reason": ""}, active_task_count=2, now_ts=6.0)
        self.assertEqual(resumed["dispatch_state"], "active")
        active = get_mobile_sync_summary(root, active_task_count=4, state_dir=sync)
        self.assertEqual(active["dispatch_state"], "active")
        self.assertEqual(active["communication_count"], 2)
        self.assertEqual(active["inbox_revision"], paused["inbox_revision"] + 1)

    def test_resolution_and_intent_failures(self):
        root, sync, item = self._help()
        revision = item["inbox_revision"]
        with self.assertRaises(OwnerIntentError) as missing:
            _intent(root, sync, "resolve_help_request", "missing-help", revision, {"help_id": "hlp-missing", "note": "no"})
        self.assertEqual((missing.exception.code, missing.exception.status_code), ("help_request_not_found", 404))
        with self.assertRaises(OwnerIntentError) as blank:
            _intent(root, sync, "resolve_help_request", "blank-answer", revision,
                    {"help_id": item["help_id"], "note": "  ", "selected_option": ""})
        self.assertEqual(blank.exception.code, "resolution_answer_required")
        with self.assertRaises(OwnerIntentError) as bad_action:
            _intent(root, sync, "set_dispatch_control", "bad-action", revision, {"action": "halt"})
        self.assertEqual((bad_action.exception.code, bad_action.exception.status_code), ("invalid_dispatch_action", 400))
        with self.assertRaises(OwnerIntentError) as unknown:
            _intent(root, sync, "delete_everything", "unknown-1", revision, {})
        self.assertEqual(unknown.exception.code, "unknown_intent_type")
        with self.assertRaises(OwnerIntentError) as envelope:
            _intent(root, sync, "set_dispatch_control", "", True, {"action": "pause"}, actor_id=" ")
        self.assertEqual(envelope.exception.code, "invalid_intent_envelope")
        with self.assertRaises(OwnerIntentError) as help_err:
            submit_owner_help_request(root, work_ref=" ", role_id="role-a", title="Choose", question="Which?", state_dir=sync)
        self.assertEqual(help_err.exception.code, "invalid_help_request")
        summary = get_mobile_sync_summary(root, state_dir=sync)
        self.assertEqual(summary["inbox_revision"], revision)
        self.assertEqual(summary["open_help_count"], 1)
        self.assertEqual(summary["communication_count"], 0)

    def test_already_resolved_help_conflicts(self):
        root, sync, item = self._help()
        first = _intent(root, sync, "resolve_help_request", "once", item["inbox_revision"],
                        {"help_id": item["help_id"], "selected_option": "drop"}, now_ts=11.0)
        with self.assertRaises(OwnerIntentError) as caught:
            _intent(root, sync, "resolve_help_request", "twice", first["inbox_revision"],
                    {"help_id": item["help_id"], "selected_option": "keep"})
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("help_request_already_resolved", 409))
        self.assertEqual(get_mobile_sync_summary(root, state_dir=sync)["inbox_revision"], first["inbox_revision"])
        self.assertEqual(len(list((sync / "communications").glob("*.json"))), 1)

    def test_concurrent_cas_and_help_submission_are_atomic(self):
        root, sync = self.base / "race", self.base / "race-sync"
        root.mkdir()
        start = threading.Barrier(6)
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(_submit_racer, start, root, sync, index) for index in range(6)]
            submitted = [job.result() for job in jobs]
        self.assertEqual(len({row["help_id"] for row in submitted}), 6)
        state = json.loads((sync / "inbox-state.json").read_text(encoding="utf-8"))
        self.assertEqual((len(state["help_requests"]), state["inbox_revision"]), (6, 7))
        gate = threading.Barrier(6)
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(_apply_racer, gate, root, sync, index) for index in range(6)]
            results = [job.result() for job in jobs]
        applied = [row for row in results if isinstance(row, dict)]
        conflicts = [row for row in results if isinstance(row, OwnerIntentError)]
        self.assertEqual((len(applied), len(conflicts)), (1, 5))
        self.assertTrue(all(row.code == "inbox_revision_conflict" and row.status_code == 409 for row in conflicts))
        final = json.loads((sync / "inbox-state.json").read_text(encoding="utf-8"))
        self.assertEqual((final["inbox_revision"], len(final["processed_intents"]), len(final["help_requests"])), (8, 1, 6))
        self.assertEqual(len(list((sync / "communications").glob("*.json"))), 1)
