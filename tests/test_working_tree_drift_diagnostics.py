"""Diagnostics for batch-level working-tree drift during audit quorums."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import dispatch_working_tree_runner as wtr
from synodx.interfaces.cli.dispatch_working_tree_runner import run_working_tree_audit_quorum
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot,
)
from synodx.orchestration.dispatch.working_tree_audit import (
    classify_working_tree_drift,
    compute_working_tree_anchor,
)
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")


def _init_repo(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "app.py").write_text("v = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    brief = root / "brief.md"
    brief.write_text("# Audit Brief\nReview app.py.\n", encoding="utf-8")
    return brief


def _opt_in_1r_cfg() -> dict:
    return {
        "project_id": "wt-drift-test",
        "tier_taxonomy_version": 2,
        "protected_paths": ["AGENTS.md"],
        "plan_cross_review_mode": "on_disagreement",
        "quorum_min_reviewers": 2,
        "quorum_min_supervisors": 1,
        "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
        "advisory_seats_enabled": True,
        "advisory_seat_count": 1,
        "degraded_audit_fallback_tiers": ["tier_s2"],
        "routine_package_review_policy": {
            "enabled": True,
            "plan_cross_review_mode": "on_disagreement",
            "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
            "max_write_set_files": 8,
            "min_formal_seats": 1,
            "milestone_enabled": True,
            "milestone_max_write_set_files": 24,
            "milestone_min_formal_seats": 1,
        },
    }


def _wt_args(root: Path, brief: Path) -> SimpleNamespace:
    return SimpleNamespace(
        project_root=root, policy=None, task_file=brief,
        plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
        ephemeral_worktree=False, author_family=["google-gemini"],
        write_set=["app.py"], audit_roles=None, review_scope="routine",
        wp_id="WP-DRIFT", slice_id="SLICE-DRIFT",
        formal_seat_family=[], probe_budget="0", probe_all_pools=False,
    )


def _fake_dispatch(hook=None):
    def _fn(seat_args):
        if hook is not None:
            hook()
        role = seat_args.audit_exec_seat
        raw_bytes = b"VERDICT: PASS\nChecked REVIEW-1.\n"
        raw_p, wp_p = Path(seat_args.raw_output), Path(seat_args.wp_audit_receipt)
        raw_p.parent.mkdir(parents=True, exist_ok=True)
        raw_p.write_bytes(raw_bytes)
        disp_id = f"disp-{role.lower()}"
        seat_obj = {
            "role": role, "pool": "p-oai", "model_id": "m-oai", "family": "openai",
            "profile_id": "p-oai:m-oai", "tier": "tier_s2",
        }
        wp_doc = {
            "schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2,
            "wp_id": seat_args.wp_id, "slice_id": seat_args.slice_id,
            "wave_id": getattr(seat_args, "wave_id", None),
            "logical_audit_id": getattr(seat_args, "logical_audit_id", None),
            "dispatch_id": disp_id, "code_anchor_commit": seat_args.code_anchor,
            "verdict": "PASS", "seat": seat_obj,
            "raw_receipt_path": str(raw_p),
            "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        wp_p.write_text(json.dumps(wp_doc), encoding="utf-8")
        return {
            "status": "dispatched", "dispatch_id": disp_id,
            "execution": {"duration_ms": 15, "executed_seat": seat_obj},
        }, 0

    return _fn


class WorkingTreeDriftClassifierTests(unittest.TestCase):
    def test_no_drift_and_outside_write_set_change_with_real_git_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            anchor = compute_working_tree_anchor(root, ["app.py"])
            before = capture_git_workspace_snapshot(root)
            after_clean = copy.deepcopy(before)
            self.assertIsNone(classify_working_tree_drift(anchor, anchor, before, after_clean))
            (root / "outside.txt").write_text("outside change\n", encoding="utf-8")
            anchor_same = compute_working_tree_anchor(root, ["app.py"])
            after_outside = capture_git_workspace_snapshot(root)
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor_same, before, after_outside),
                "outside_write_set_changed",
            )

    def test_write_set_and_head_changes_are_distinguished(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            anchor = compute_working_tree_anchor(root, ["app.py"])
            before = capture_git_workspace_snapshot(root)
            (root / "app.py").write_text("v = 2\n", encoding="utf-8")
            anchor_ws = compute_working_tree_anchor(root, ["app.py"])
            after_ws = capture_git_workspace_snapshot(root)
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor_ws, before, after_ws),
                "write_set_changed",
            )
            _git(root, "add", "app.py")
            _git(root, "commit", "-q", "-m", "head drift")
            anchor_head = compute_working_tree_anchor(root, ["app.py"])
            after_head = capture_git_workspace_snapshot(root)
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor_head, before, after_head),
                "head_changed",
            )
            # Head change dominates when both HEAD and write-set content moved.
            combined = {**anchor_head, "working_tree_sha256": "f" * 64}
            self.assertEqual(
                classify_working_tree_drift(anchor, combined, before, after_head),
                "head_changed",
            )

    def test_snapshot_unavailable_blocks_conservatively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            anchor = compute_working_tree_anchor(root, ["app.py"])
            before = capture_git_workspace_snapshot(root)
            unavailable = {**before, "ok": False, "error": "status:simulated failure"}
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor, before, unavailable),
                "snapshot_unavailable",
            )
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor, unavailable, before),
                "snapshot_unavailable",
            )
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor, before, None),
                "snapshot_unavailable",
            )
            self.assertEqual(
                classify_working_tree_drift(anchor, anchor, before, {**before, "entries": None}),
                "snapshot_unavailable",
            )


class WorkingTreeDriftRunnerTests(unittest.TestCase):
    def _setup_repo(self) -> tuple[Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bind_testcase_owner_key(self, root)
        brief = _init_repo(root)
        write_active_test_config(root, _opt_in_1r_cfg())
        return root, brief

    def _run(self, root: Path, brief: Path, dispatch_fn):
        return run_working_tree_audit_quorum(_wt_args(root, brief), dispatch_fn)

    def _assert_drifted(self, rec: dict, code: int, reason: str) -> None:
        self.assertEqual(code, 2)
        self.assertEqual(rec["status"], "working_tree_drifted")
        self.assertTrue(rec["working_tree_drifted"])
        self.assertEqual(rec["drift_reason"], reason)
        self.assertEqual(len(rec["seats"]), 1)
        seat = rec["seats"][0]
        self.assertEqual(seat["verdict"], "PASS")
        self.assertTrue(Path(seat["raw_output_path"]).is_file())
        self.assertTrue(Path(seat["wp_audit_receipt_path"]).is_file())

    def test_clean_run_has_no_drift_reason(self) -> None:
        root, brief = self._setup_repo()
        rec, code = self._run(root, brief, _fake_dispatch())
        self.assertEqual(code, 0, rec)
        self.assertEqual(rec["status"], "passed")
        self.assertFalse(rec["working_tree_drifted"])
        self.assertIsNone(rec["drift_reason"])

    def test_write_set_drift_during_batch(self) -> None:
        root, brief = self._setup_repo()

        def hook() -> None:
            (root / "app.py").write_text("v = 9\n", encoding="utf-8")

        rec, code = self._run(root, brief, _fake_dispatch(hook))
        self._assert_drifted(rec, code, "write_set_changed")

    def test_outside_write_set_change_during_batch(self) -> None:
        root, brief = self._setup_repo()

        def hook() -> None:
            (root / "outside.txt").write_text("changed elsewhere\n", encoding="utf-8")

        rec, code = self._run(root, brief, _fake_dispatch(hook))
        self._assert_drifted(rec, code, "outside_write_set_changed")

    def test_head_change_during_batch(self) -> None:
        root, brief = self._setup_repo()

        def hook() -> None:
            (root / "app.py").write_text("v = 4\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-q", "-m", "mid-batch commit")

        rec, code = self._run(root, brief, _fake_dispatch(hook))
        self._assert_drifted(rec, code, "head_changed")

    def test_after_snapshot_capture_exception_blocks_conservatively(self) -> None:
        root, brief = self._setup_repo()
        before_snapshot = capture_git_workspace_snapshot(root)
        calls = {"count": 0}

        def side_effect(_root):
            calls["count"] += 1
            if calls["count"] == 1:
                return copy.deepcopy(before_snapshot)
            raise OSError("simulated snapshot read failure")

        with mock.patch.object(wtr, "capture_git_workspace_snapshot", side_effect=side_effect):
            rec, code = self._run(root, brief, _fake_dispatch())
        self.assertEqual(calls["count"], 2)
        self._assert_drifted(rec, code, "snapshot_unavailable")


if __name__ == "__main__":
    unittest.main()
