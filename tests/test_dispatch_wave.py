"""Shared ``dispatch_wave`` API contract tests (SUP1-1 / SUP1-2).

These tests exercise the integrated ``synodx.interfaces.cli.dispatch_wave`` entry point.
They reuse the native DAG claim / fencing / pool machinery (same helpers as the
business-DAG tests) and mock only the sanctioned single-package entry point plus
the two permitted gate helpers.  No sleep is used for synchronisation: barriers
and events prove ordering and concurrency.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import synodx.interfaces.cli.dispatch_command as dc
import synodx.interfaces.cli.dispatch_wave as dw
from tests.test_dispatch_command import (
    make_project, seed_evidence, write_quota_evidence)
from synodx.orchestration.dispatch.business_dag_orchestrator import BusinessDagOrchestrator
from synodx.interfaces.cli.dispatch_wave import apply_occupancy, run_dispatch_wave
from tests.test_business_dag_and_parallel_claims import (
    _StubPoolTracker,
    _candidates,
    _ref,
)

_NOW = 12345
_IDS = ("s1", "s2", "s3")
# Shared fixtures pin expiry to 5000 (long past); the allocator rejects expired
# candidates, so wave cases must supply a real future expiry (year 2100).
_FUTURE_EXPIRES_AT = 4102444800


def _task_markdown(paths):
    body = "# Work package\n\n## Exclusive Write Set\n\n"
    return body + "".join("- `%s`\n" % path for path in paths)


def _wave_case(root, *, ids=_IDS, deps=None, shared_pool=False,
               max_parallel=2, overlap=False):
    """Build a native orchestrator whose stage digests bind real task markdown."""
    deps = deps or {}
    stages = [
        {"id": sid, "slot": "slot_" + sid, "depends_on": list(deps.get(sid, ())),
         "coverage_ids": ["cov-1"], "input_contract_refs": [_ref("in-" + sid, "b")],
         "output_contract_refs": [_ref("out-" + sid, "c")]}
        for sid in ids]
    workflow = {
        "schema": "stage-contracts/1", "workflow_id": "wf-wave", "revision": 1,
        "stages": stages,
        "workflow_bindings": {"slot_" + sid: "role_" + sid for sid in ids},
        "coverage_requirements": [{"coverage_id": "cov-1",
                                   "contract_ref": _ref("req", "a"),
                                   "required_stage_ids": list(ids)}],
    }
    roles = {
        "role_" + sid: {"contract_ref": _ref("rc-" + sid, "d"),
                        "profile_ref": _ref("pc-" + sid, "e"),
                        "requires": [], "independent_from": []}
        for sid in ids}
    specs, requests = {}, {}
    for sid in ids:
        worktree = os.path.join(root, "wt_" + sid)
        os.makedirs(worktree, exist_ok=True)
        rel = "src/shared.py" if overlap else "src/" + sid + ".py"
        task_file = os.path.join(worktree, "task.md")
        data = _task_markdown([rel]).encode("utf-8")
        with open(task_file, "wb") as handle:
            handle.write(data)
        specs[sid] = {
            "task_trait": "domain_module", "write_set": [rel],
            "worktree_id": "wt_" + sid, "worktree_root": worktree,
            "input_digest": hashlib.sha256(data).hexdigest(),
            "policy_digest": "d" * 64, "decision_gate_required": False,
        }
        requests[sid] = argparse.Namespace(
            exec_roles="auto", wp_id="wp-" + sid,
            work_workspace=worktree, task_file=task_file, project_root=root,
            output=os.path.join(root, "out", sid + ".json"),
            receipt=os.path.join(root, "receipts", sid + ".json"),
            plan_approval_receipt=os.path.join(root, "plan-approval.json"),
            plan_id="plan-parallel-dispatch-v1.0", plan_anchor_digest="a" * 64,
            policy="policy-" + sid, auto_escalate=None)
    with open(os.path.join(root, "plan-approval.json"), "w", encoding="utf-8") as handle:
        json.dump({"schema": "plan-approval-receipt/1", "status": "approved"}, handle)
    writes, audits = _candidates()
    writes = [dict(c, expires_at=_FUTURE_EXPIRES_AT) for c in writes]
    audits = [dict(c, expires_at=_FUTURE_EXPIRES_AT) for c in audits]
    if shared_pool:
        writes = [dict(c, backend_pool_id="pool_shared") for c in writes]
    orchestrator = BusinessDagOrchestrator(
        workflow, roles, specs, pool_tracker=_StubPoolTracker(limit=2),
        global_max_parallel=max_parallel)
    return orchestrator, writes + audits, specs, requests


def _receipt_data(args, *, matched=True, stop=True, status="dispatched",
                  exit_code=0, role=None, selected_profile=None):
    """Build a native dispatch receipt in memory (no file written)."""
    claim_check = {"matched": matched}
    if selected_profile is not None:
        claim_check["selected_profile"] = selected_profile
    return {
        "status": status,
        "execution_claim_check": claim_check,
        "execution": {
            "qualified_stop_proven": stop,
            "ran_seat_role": role if role is not None else getattr(args, "expected_exec_role", "EXEC-E1"),
            "exit_code": exit_code,
        },
    }


def _receipt(args, *, matched=True, stop=True, status="dispatched",
             exit_code=0, code=0, role=None, selected_profile=None):
    """Build a native receipt and pre-write it to ``args.receipt``."""
    receipt = _receipt_data(args, matched=matched, stop=stop, status=status,
                            exit_code=exit_code, role=role,
                            selected_profile=selected_profile)
    path = getattr(args, "receipt", None)
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle)
    return receipt, code


def _wave_lock():
    """Lazily fetch the AA/AW shared instance lock from dispatch_wave."""
    fn = getattr(dw, "wave_lock", None)
    if fn is None:
        raise AssertionError("wave_lock 未实现（AW 待合入）")
    return fn


def _init_wave_git_repo(worktree):
    """Create an isolated real git repo inside a temporary wave worktree.

    Only the supplied temporary directory is touched: identity is configured
    with ``-C`` on that repo (never in global config) and every initial fixture,
    including task.md, is committed so the verified worktree is clean and
    exposes a real full HEAD.
    """
    worktree = Path(worktree)
    git = ["git", "-C", str(worktree)]
    subprocess.run(["git", "init", "-q", str(worktree)],
                   check=True, capture_output=True)
    subprocess.run(git + ["config", "user.name", "tester"],
                   check=True, capture_output=True)
    subprocess.run(git + ["config", "user.email", "tester@localhost"],
                   check=True, capture_output=True)
    subprocess.run(git + ["add", "-A"], check=True, capture_output=True)
    subprocess.run(git + ["commit", "-q", "-m", "initial fixtures"],
                   check=True, capture_output=True)


def _git_output(worktree, *args):
    """Read a git value from ``worktree``; a failed read is never faked."""
    proc = subprocess.run(["git", "-C", str(worktree), *args],
                          capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise AssertionError("git %s failed in %s: %s" % (
            " ".join(args), worktree, (proc.stderr or "").strip()))
    return proc.stdout.strip()


def _worktree_is_clean(args):
    """True when the verified worktree has no uncommitted content."""
    ws = Path(getattr(args, "work_workspace"))
    proc = subprocess.run(["git", "-C", str(ws), "status", "--porcelain"],
                          capture_output=True, text=True, encoding="utf-8")
    return proc.returncode == 0 and not proc.stdout.strip()


def _verified_receipt(args, *, status="passed", exit_code=0,
                      verification_exit_code=0, verify_cmd=None,
                      worktree_root=None, verify_cmd_sha256=None,
                      git_commit=None, include=True, code=0,
                      observed_model_id="unknown"):
    """Build a wave receipt carrying the AV top-level verification binding.

    The default commit is the real HEAD of the isolated wave worktree, never a
    forged placeholder, and a passed status is only stamped for a clean
    worktree: execution leaving uncommitted files must not set the passed bit.
    """
    receipt = _receipt_data(args)
    receipt["execution"]["observed_model_id"] = observed_model_id
    if include:
        cmd = verify_cmd if verify_cmd is not None else getattr(
            args, "verify_cmd", "") or ""
        ws = worktree_root if worktree_root is not None else str(
            Path(getattr(args, "work_workspace")).resolve())
        digest = verify_cmd_sha256 if verify_cmd_sha256 is not None else (
            hashlib.sha256(str(cmd).encode("utf-8")).hexdigest())
        head = git_commit if git_commit is not None else _git_output(
            getattr(args, "work_workspace"), "rev-parse", "HEAD")
        if status == "passed" and not _worktree_is_clean(args):
            status = "failed"
        receipt["verification"] = {
            "verify_cmd_sha256": digest,
            "worktree_root": ws,
            "git_commit": head,
            "exit_code": verification_exit_code,
            "started_at": _NOW,
            "finished_at": _NOW + 1,
            "status": status,
        }
    path = getattr(args, "receipt", None)
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle)
    return receipt, code


def _setUp_wave_env(test):
    """Install the temp project root, digest and plan-gate patches."""
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    test.root = temp.name
    digest = mock.patch.object(
        dc, "compute_effective_governance_policy_digest", return_value="d" * 64)
    digest.start()
    test.addCleanup(digest.stop)
    gate = mock.patch(
        "synodx.orchestration.plan_review.plan_cross_review_engine.check_plan_approval_gate",
        return_value={"ok": True})
    gate.start()
    test.addCleanup(gate.stop)


class DispatchWaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        digest = mock.patch.object(
            dc, "compute_effective_governance_policy_digest", return_value="d" * 64)
        digest.start()
        self.addCleanup(digest.stop)
        gate = mock.patch(
            "synodx.orchestration.plan_review.plan_cross_review_engine.check_plan_approval_gate",
            return_value={"ok": True})
        gate.start()
        self.addCleanup(gate.stop)

    def test_two_seats_concurrent_and_refill_before_slow_finishes(self):
        orch, candidates, specs, requests = _wave_case(self.root)
        both = threading.Barrier(2, timeout=10)
        release_slow, third_started = threading.Event(), threading.Event()
        seen, occupancy, workers, coords = {}, {}, set(), []
        guard = threading.Lock()
        orig_ready, orig_finish = orch.dispatch_ready_wave, orch.finish_execution_and_verify

        def fake(args):
            sid = args.wp_id[len("wp-"):]  # args.wp_id is "wp-s1" etc.; stage ids are "s1"
            workers.add(threading.current_thread().ident)
            occ = {}
            apply_occupancy(occ)  # mutates in place; returns None
            with guard:
                seen[sid] = args
                occupancy[sid] = occ
            if sid != "s3":
                both.wait(10)
            if sid == "s2":
                release_slow.wait(10)
            if sid == "s3":
                third_started.set()
            return _receipt(args)

        def ready(*a, **k):
            coords.append(threading.current_thread().ident)
            return orig_ready(*a, **k)

        def finish(*a, **k):
            coords.append(threading.current_thread().ident)
            return orig_finish(*a, **k)

        box = {}

        def run():
            try:
                with mock.patch.object(orch, "dispatch_ready_wave", new=ready), \
                     mock.patch.object(orch, "finish_execution_and_verify", new=finish):
                    box["result"] = run_dispatch_wave(orch, candidates, requests)
            except BaseException as exc:  # surface worker failures to the main thread
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            thread.start()
            self.assertTrue(third_started.wait(10),
                            "third package must start before the slow one finishes")
            release_slow.set()
            thread.join(10)
        self.assertNotIn("error", box, box.get("error"))
        self.assertFalse(thread.is_alive())
        result = box["result"]
        self.assertEqual(set(result["stages"]), set(_IDS))
        self.assertTrue(coords)
        self.assertEqual(len(set(coords)), 1, "orchestration must stay on one thread")
        self.assertNotIn(coords[0], workers, "workers must not finish stages themselves")
        for sid in _IDS:
            stage = result["stages"][sid]
            self.assertEqual(stage["status"], "verified_awaiting_audit")
            self.assertEqual(stage["code"], 0)
            self.assertEqual(stage["receipt"], requests[sid].receipt)
            self.assertGreaterEqual(stage["finished_at"], stage["started_at"])
            self.assertEqual(stage["role"], seen[sid].expected_exec_role)
            self.assertEqual(stage["profile_id"], seen[sid].expected_exec_profile)
            self.assertTrue(stage["claim"]["claim_id"])
        first, second = (seen["s1"].expected_exec_profile,
                         seen["s2"].expected_exec_profile)
        self.assertNotEqual(first, second)
        self.assertNotIn(first, occupancy["s1"]["denylisted_profiles"])
        self.assertIn(second, occupancy["s1"]["denylisted_profiles"])
        self.assertNotIn(second, occupancy["s2"]["denylisted_profiles"])
        self.assertIn(first, occupancy["s2"]["denylisted_profiles"])

    def test_same_pool_limit_never_exceeds_two_in_flight(self):
        orch, candidates, specs, requests = _wave_case(
            self.root, shared_pool=True, max_parallel=4)
        active, peak, started, guard = 0, 0, 0, threading.Lock()
        both = threading.Barrier(2, timeout=10)

        def fake(args):
            nonlocal active, peak, started
            with guard:
                active += 1
                peak = max(peak, active)
                started += 1
                first_two = started <= 2
            try:
                if first_two:
                    # The first two packages must overlap before either finishes;
                    # otherwise peak would be 1 even if the limit were 2.
                    both.wait(10)
                return _receipt(args)
            finally:
                with guard:
                    active -= 1

        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(set(result["stages"]), set(_IDS))
        self.assertEqual(peak, 2, "same-pool concurrency must respect the native limit")

    def test_unaccepted_dependency_stays_deferred(self):
        orch, candidates, specs, requests = _wave_case(
            self.root, ids=("s1", "s2", "s3"), deps={"s3": ("s2",)})
        with mock.patch.object(dc, "_dispatch", side_effect=lambda a: _receipt(a)):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result["deferred"].get("s3"), "dependency_pending")
        self.assertNotIn("s3", result["stages"])
        self.assertEqual(orch.stage_status("s2"), "verified_awaiting_audit")
        self.assertNotEqual(orch.stage_status("s2"), "accepted", "no self-acceptance")

    def test_write_set_overlap_is_deferred_by_native_claims(self):
        orch, candidates, specs, requests = _wave_case(
            self.root, ids=("s1", "s2"), overlap=True, max_parallel=4)
        observed = []
        original = orch.dispatch_ready_wave

        def capture(*a, **k):
            wave = original(*a, **k)
            observed.append(dict(wave["deferred"]))
            return wave

        with mock.patch.object(orch, "dispatch_ready_wave", side_effect=capture), \
             mock.patch.object(dc, "_dispatch", side_effect=lambda a: _receipt(a)):
            result = run_dispatch_wave(orch, candidates, requests)
        reasons = [reason for wave in observed for reason in wave.values()]
        self.assertIn("writeset_conflict", reasons)
        self.assertEqual(set(result["stages"]), {"s1", "s2"})

    def test_missing_stop_proof_keeps_stage_claimed_running(self):
        orch, candidates, specs, requests = _wave_case(self.root, ids=("s1",))
        with mock.patch.object(dc, "_dispatch", side_effect=lambda a: _receipt(a, stop=False)):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result["stages"]["s1"]["status"], "claimed_running")
        self.assertEqual(orch.stage_status("s1"), "claimed_running")
        self.assertNotEqual(orch.stage_status("s1"), "accepted")

    def test_dispatch_exception_is_contained(self):
        orch, candidates, specs, requests = _wave_case(self.root, ids=("s1", "s2"))

        def fake(args):
            if args.wp_id == "wp-s1":
                raise RuntimeError("executor unavailable")
            return _receipt(args)

        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result["stages"]["s2"]["status"], "verified_awaiting_audit")
        self.assertIn("s1", result["stages"])
        self.assertNotEqual(orch.stage_status("s1"), "accepted")

    def test_invalid_input_rejected_before_start(self):
        cases = (
            ("missing_stage", lambda m: m.pop("s2"), None),
            ("engine_owned_policy", None, {"now_ts": _NOW}),
            ("empty_wp_id", lambda m: setattr(m["s2"], "wp_id", ""), None),
        )
        for label, mutate, policy in cases:
            with self.subTest(label=label):
                orch, candidates, specs, requests = _wave_case(
                    self.root, ids=("s1", "s2"))
                if mutate is not None:
                    mutate(requests)
                with mock.patch.object(dc, "_dispatch",
                                       side_effect=lambda a: _receipt(a)) as dispatch:
                    with self.assertRaises(ValueError):
                        run_dispatch_wave(orch, candidates, requests, policy=policy)
                    dispatch.assert_not_called()
                self.assertEqual(orch.stage_status("s1"), "pending")

    def test_task_identity_drift_rejected_before_start(self):
        orch, candidates, specs, requests = _wave_case(self.root, ids=("s1",))
        with open(requests["s1"].task_file, "wb") as handle:
            handle.write(b"drifted task bytes")
        with mock.patch.object(dc, "_dispatch",
                               side_effect=lambda a: _receipt(a)) as dispatch:
            with self.assertRaises(ValueError):
                run_dispatch_wave(orch, candidates, requests)
            dispatch.assert_not_called()
        self.assertEqual(orch.stage_status("s1"), "pending")

    def test_apply_occupancy_without_context_is_noop(self):
        base = {"purpose": "work"}
        box = {}

        def call():
            value = dict(base)
            apply_occupancy(value)  # mutates in place; returns None
            box["value"] = value

        thread = threading.Thread(target=call)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(box["value"], base)
        self.assertNotIn("denylisted_profiles", box["value"])

    def test_cross_package_output_receipt_path_collision_rejected(self):
        # A package's output path must not be another package's receipt path,
        # even though neither repeats a same-kind path (output/output or
        # receipt/receipt).  Input validation must refuse the whole wave.
        orch, candidates, specs, requests = _wave_case(self.root, ids=("s1", "s2"))
        requests["s2"].output = requests["s1"].receipt
        with mock.patch.object(dc, "_dispatch",
                               side_effect=lambda a: _receipt(a)) as dispatch:
            with self.assertRaises(ValueError):
                run_dispatch_wave(orch, candidates, requests)
            dispatch.assert_not_called()
        self.assertEqual(orch.stage_status("s1"), "pending")
        self.assertEqual(orch.stage_status("s2"), "pending")

    def test_proven_stop_failure_releases_claim_and_backfills(self):
        # A proven-stop failure is terminal for that package: the stage lands
        # in verification_failed and its claim is released.  It is NOT retried;
        # the freed slot is backfilled by the next independent package.
        orch, candidates, specs, requests = _wave_case(
            self.root, ids=("s1", "s2"), max_parallel=1)
        attempts = []

        def fake(args):
            sid = args.wp_id[len("wp-"):]  # "wp-s1" -> "s1"
            attempts.append(sid)
            if sid == "s1":
                # First package fails verification despite a proven stop:
                # dispatched/matched/stop are all true, but exit_code=1 and
                # the dispatch code is 2, so _receipt_matches_claim is False.
                return _receipt(args, status="dispatched", matched=True,
                                stop=True, exit_code=1, code=2)
            return _receipt(args)

        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(
            attempts, ["s1", "s2"],
            "failed package must not be retried; next package backfills the slot")
        self.assertEqual(result["stages"]["s1"]["status"], "verification_failed")
        self.assertEqual(result["stages"]["s2"]["status"], "verified_awaiting_audit")
        self.assertEqual(orch.stage_status("s1"), "verification_failed")
        self.assertEqual(orch.stage_status("s2"), "verified_awaiting_audit")
        self.assertIsNone(
            orch._stages["s1"]["active_claim"],
            "proven-stop failure must release its claim")

    def test_native_receipt_frozenset_persists_as_ordered_array(self):
        # A native dc._dispatch receipt may carry frozenset fields (e.g. the
        # live denylisted_profiles occupancy).  The wave must persist the
        # receipt as deterministic ordered arrays and still verify/release the
        # claim.  Do not pre-write the receipt: _run_stage_worker must persist.
        orch, candidates, specs, requests = _wave_case(self.root, ids=("s1",))

        def fake(args):
            receipt = _receipt_data(args)
            receipt["denylisted_profiles"] = frozenset({"p3", "p1", "p2"})
            receipt["execution"]["denylisted_profiles"] = frozenset({"b", "a"})
            return receipt, 0

        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result["stages"]["s1"]["status"], "verified_awaiting_audit")
        self.assertEqual(orch.stage_status("s1"), "verified_awaiting_audit")
        self.assertIsNone(orch._stages["s1"]["active_claim"])
        with open(requests["s1"].receipt, encoding="utf-8") as handle:
            persisted = json.load(handle)
        self.assertEqual(persisted["denylisted_profiles"], ["p1", "p2", "p3"])
        self.assertEqual(
            persisted["execution"]["denylisted_profiles"], ["a", "b"])

    def test_role_or_profile_conflict_with_stop_proof_keeps_claim(self):
        # Stop proof alone cannot verify a dispatch: a wrong seat role or a
        # foreign selected profile is an identity conflict, so even with
        # qualified_stop_proven=True the claim must not be released.
        orch, candidates, specs, requests = _wave_case(
            self.root, ids=("s1", "s2"))
        conflicts = {
            "wp-s1": {"role": "EXEC-OTHER"},
            "wp-s2": {"selected_profile": "profile-other"},
        }
        attempts = []

        def fake(args):
            attempts.append(args.wp_id)
            return _receipt(args, stop=True, **conflicts.get(args.wp_id, {}))

        with mock.patch.object(dc, "_dispatch", side_effect=fake):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(sorted(attempts), ["wp-s1", "wp-s2"])
        for sid in ("s1", "s2"):
            self.assertEqual(result["stages"][sid]["status"], "claimed_running")
            self.assertEqual(orch.stage_status(sid), "claimed_running")
            self.assertIsNotNone(
                orch._stages[sid]["active_claim"],
                "role/profile conflict must not release the claim")


class WaveLockTests(unittest.TestCase):
    """AA/AW shared instance-level wave_lock contract."""

    def setUp(self):
        _setUp_wave_env(self)

    def test_wave_lock_instance_scoped_nonblocking_and_finally_released(self):
        wave_lock = _wave_lock()
        orch1, *_ = _wave_case(self.root, ids=("s1",))
        orch2, *_ = _wave_case(self.root, ids=("s2",))
        with wave_lock(orch1):
            with self.assertRaises(ValueError) as busy:
                with wave_lock(orch1):
                    pass
            self.assertIn("wave_busy", str(busy.exception))
            with wave_lock(orch2):
                pass
        with wave_lock(orch1):
            pass
        with self.assertRaises(RuntimeError):
            with wave_lock(orch1):
                raise RuntimeError("boom")
        with wave_lock(orch1):
            pass

    def test_run_dispatch_wave_refuses_busy_orchestrator_without_dispatch(self):
        wave_lock = _wave_lock()
        orch, candidates, _specs, requests = _wave_case(self.root, ids=("s1",))
        with wave_lock(orch):
            with mock.patch.object(
                    dc, "_dispatch",
                    side_effect=AssertionError("busy wave must not dispatch")) as dispatch:
                with self.assertRaises(ValueError) as busy:
                    run_dispatch_wave(orch, candidates, requests)
                self.assertIn("wave_busy", str(busy.exception))
                dispatch.assert_not_called()
            self.assertEqual(orch.stage_status("s1"), "pending")
        with mock.patch.object(dc, "_dispatch",
                               side_effect=lambda a: _receipt(a)):
            result = run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result["stages"]["s1"]["status"],
                         "verified_awaiting_audit")

    def test_run_dispatch_wave_holds_lock_during_dispatch(self):
        wave_lock = _wave_lock()
        orch, candidates, _specs, requests = _wave_case(self.root, ids=("s1",))
        entered, release, box = threading.Event(), threading.Event(), {}

        def fake(args):
            entered.set()
            release.wait(10)
            return _receipt(args)

        def runner():
            try:
                with mock.patch.object(dc, "_dispatch", side_effect=fake):
                    box["result"] = run_dispatch_wave(orch, candidates, requests)
            except BaseException as exc:
                box["error"] = exc

        worker = threading.Thread(target=runner, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(10))
        try:
            with self.assertRaises(ValueError) as busy:
                with wave_lock(orch):
                    pass
            self.assertIn("wave_busy", str(busy.exception))
        finally:
            release.set()
            worker.join(10)
        self.assertNotIn("error", box, box.get("error"))
        self.assertFalse(worker.is_alive())
        self.assertEqual(box["result"]["stages"]["s1"]["status"],
                         "verified_awaiting_audit")
        with wave_lock(orch):
            pass


class WaveVerificationBindingTests(unittest.TestCase):
    """AW validates AV verification binding and never infers tests from exit 0."""

    def setUp(self):
        _setUp_wave_env(self)

    def _run_wave(self, sid, verify_cmd, factory):
        orch, candidates, _specs, requests = _wave_case(self.root, ids=(sid,))
        # The isolated worktree must be a real git repo with a committed HEAD,
        # otherwise the positive case cannot bind a live commit and every
        # negative case would pass for the wrong (git-missing) reason.
        _init_wave_git_repo(requests[sid].work_workspace)
        if verify_cmd is not None:
            for ns in requests.values():
                ns.verify_cmd = verify_cmd
        with mock.patch.object(dc, "_dispatch",
                               side_effect=lambda a: factory(a)):
            result = run_dispatch_wave(orch, candidates, requests)
        return result, orch

    def test_passed_verification_marks_stage_verified(self):
        cmd = "python -m unittest tests.test_example"
        result, orch = self._run_wave(
            "s1", cmd, lambda a: _verified_receipt(a, verify_cmd=cmd))
        self.assertEqual(result["stages"]["s1"]["status"],
                         "verified_awaiting_audit")
        self.assertEqual(orch.stage_status("s1"), "verified_awaiting_audit")
        ws = Path(self.root) / "wt_s1"
        self.assertEqual(
            subprocess.run(["git", "-C", str(ws), "status", "--porcelain"],
                           capture_output=True, text=True,
                           encoding="utf-8").stdout, "",
            "正例 work_workspace 须无未提交内容")
        with open(result["stages"]["s1"]["receipt"], encoding="utf-8") as handle:
            verification = json.load(handle)["verification"]
        self.assertEqual(verification["status"], "passed")
        self.assertEqual(verification["git_commit"],
                         _git_output(ws, "rev-parse", "HEAD"))

    def test_failed_or_missing_verification_marks_verification_failed(self):
        cmd = "python -m unittest tests.test_example"
        cases = (
            ("failed_status", {"status": "failed"}),
            ("nonzero_exit", {"verification_exit_code": 1}),
            ("unverified", {"status": "unverified"}),
            ("missing_verification", {"include": False}),
        )
        for index, (label, kwargs) in enumerate(cases):
            with self.subTest(case=label):
                sid = "f%d" % index
                result, orch = self._run_wave(
                    sid, cmd,
                    lambda a, kw=kwargs: _verified_receipt(a, verify_cmd=cmd, **kw))
                self.assertEqual(result["stages"][sid]["status"],
                                 "verification_failed")
                self.assertEqual(orch.stage_status(sid), "verification_failed")

    def test_wrong_tree_or_digest_or_commit_marks_verification_failed(self):
        cmd = "python -m unittest tests.test_example"
        cases = (
            ("wrong_tree", {"worktree_root": str(Path(self.root).resolve())}),
            ("wrong_digest", {
                "verify_cmd_sha256": hashlib.sha256(b"other command").hexdigest()}),
            ("short_commit", {"git_commit": "abc123"}),
            ("wrong_commit", {"git_commit": "b" * 40}),
        )
        for index, (label, kwargs) in enumerate(cases):
            with self.subTest(case=label):
                sid = "w%d" % index
                result, orch = self._run_wave(
                    sid, cmd,
                    lambda a, kw=kwargs: _verified_receipt(a, verify_cmd=cmd, **kw))
                self.assertEqual(result["stages"][sid]["status"],
                                 "verification_failed")
                self.assertEqual(orch.stage_status(sid), "verification_failed")
                if label == "wrong_commit":
                    ws = Path(self.root) / ("wt_" + sid)
                    self.assertNotEqual(
                        kwargs["git_commit"], _git_output(ws, "rev-parse", "HEAD"),
                        "错误提交须为合法 40 位且不同于真实 HEAD")

    def test_dirty_worktree_after_execution_marks_verification_failed(self):
        # 执行后在受信工作树留下未提交文件：verification 不得置 passed 位，
        # AW 必须把该阶段判为 verification_failed。
        cmd = "python -m unittest tests.test_example"
        sid = "d0"

        def factory(args):
            ws = Path(args.work_workspace)
            (ws / "dirty-after-execution.txt").write_text(
                "dirty\n", encoding="utf-8")
            return _verified_receipt(args, verify_cmd=cmd)

        result, orch = self._run_wave(sid, cmd, factory)
        self.assertEqual(result["stages"][sid]["status"], "verification_failed")
        self.assertEqual(orch.stage_status(sid), "verification_failed")
        with open(result["stages"][sid]["receipt"], encoding="utf-8") as handle:
            self.assertNotEqual(
                json.load(handle)["verification"]["status"], "passed")

    def test_no_verify_cmd_keeps_legacy_receipt_protocol(self):
        result, orch = self._run_wave(
            "s1", None, lambda a: _receipt(a))
        self.assertEqual(result["stages"]["s1"]["status"],
                         "verified_awaiting_audit")
        self.assertEqual(orch.stage_status("s1"), "verified_awaiting_audit")


class DispatchVerifyCommandTests(unittest.TestCase):
    """AV surface: explicit verify_cmd binds real verification in receipt."""

    def setUp(self):
        _setUp_wave_env(self)
        self.project = Path(self.root)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.project)
        home = self.project / "_home"
        home.mkdir(exist_ok=True)
        env = mock.patch.dict(
            os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.repo_root = Path(__file__).resolve().parent.parent

    def _prepare_project(self, *, packaged=False, verify_exit=0):
        backend = None
        if packaged:
            backend = self.project / "backend.py"
            payload = {"summary": "verify", "operations": [
                {"op": "write", "path": "src/a.py", "content": "new\n"}]}
            backend.write_text(
                "import sys\nsys.stdin.buffer.read()\n"
                "sys.stdout.write(%r)\n" % json.dumps(payload), encoding="utf-8")
        counter = self.project / "verify-count.txt"
        verify = self.project / "verify.py"
        verify.write_text(
            "import pathlib, sys\n"
            "counter = pathlib.Path(sys.argv[1])\n"
            "counter.write_text((counter.read_text(encoding='utf-8') "
            "if counter.exists() else '') + 'run\\n', encoding='utf-8')\n"
            "if len(sys.argv) > 3 and sys.argv[3] == '1':\n"
            "    if pathlib.Path('src/a.py').read_text(encoding='utf-8') != 'new\\n':\n"
            "        sys.exit(99)\n"
            "sys.exit(int(sys.argv[2]))\n", encoding="utf-8")
        if packaged:
            executor_extra = {
                "argv_template": [
                    sys.executable, "-m", "synodx", "patch-apply-exec",
                    "--workspace", "{project_root}", "--",
                    sys.executable, str(backend)],
                "capability_boundary": {
                    "execution_style": "packaged_context_patch_apply"},
                "env": {"PYTHONPATH": str(self.repo_root)},
            }
            make_project(self.project, executor_extra=executor_extra)
        else:
            make_project(self.project)
        seed_evidence(self.project)
        write_quota_evidence(self.project)
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "a.py").write_text("old\n", encoding="utf-8")
        git = ["git", "-C", str(self.project)]
        subprocess.run(["git", "init", "-q", str(self.project)],
                       check=True, capture_output=True)
        subprocess.run(git + ["config", "user.name", "tester"],
                       check=True, capture_output=True)
        subprocess.run(git + ["config", "user.email", "tester@localhost"],
                       check=True, capture_output=True)
        subprocess.run(git + ["add", "src/a.py"],
                       check=True, capture_output=True)
        subprocess.run(git + ["commit", "-q", "-m", "initial"],
                       check=True, capture_output=True)
        head = subprocess.run(git + ["rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True,
                              encoding="utf-8").stdout.strip()
        check = "1" if packaged else "0"
        verify_cmd = (
            f'"{sys.executable}" "{verify}" "{counter}" {verify_exit} {check}')
        return verify_cmd, counter, head

    def _run_dispatch(self, verify_cmd, task_text=None):
        task = self.project / "task.md"
        task.write_text(
            task_text or "# Work\n\n## Exclusive Write Set\n\n- `src/a.py`\n",
            encoding="utf-8")
        parser = argparse.ArgumentParser()
        dc.register_dispatch_subcommand(parser.add_subparsers(dest="command"))
        argv = [
            "dispatch", "--task-file", str(task),
            "--project-root", str(self.project), "--now-ts", str(_NOW),
            "--quota-evidence", str(self.project / "quota.json"),
            "--exec-roles", "EXEC-E2", "--audit-roles", "",
            "--work-workspace", str(self.project), "--no-record-usage",
        ]
        if verify_cmd is not None:
            argv.extend(["--verify-cmd", verify_cmd])
        args = parser.parse_args(argv)
        return dc._dispatch(args)

    def _assert_verification(self, receipt, verify_cmd, head, *,
                             status, exit_code):
        verification = receipt.get("verification")
        self.assertIsInstance(verification, dict, receipt)
        self.assertEqual(
            verification.get("verify_cmd_sha256"),
            hashlib.sha256(verify_cmd.encode("utf-8")).hexdigest())
        self.assertEqual(verification.get("worktree_root"),
                         str(self.project.resolve()))
        self.assertEqual(verification.get("git_commit"), head)
        self.assertIs(type(verification.get("exit_code")), int)
        self.assertEqual(verification.get("exit_code"), exit_code)
        for key in ("started_at", "finished_at"):
            value = verification.get(key)
            self.assertIsInstance(value, (int, float))
            self.assertNotIsInstance(value, bool)
        self.assertGreaterEqual(verification["finished_at"],
                                verification["started_at"])
        self.assertEqual(verification.get("status"), status)
        self.assertEqual(
            (receipt.get("execution") or {}).get("observed_model_id"), "unknown")

    def test_execution_identity_comes_only_from_this_invocation(self):
        seat = {"role": "EXEC-E2", "model": "selected", "observed_model_id": "old-probe"}
        for raw, expected in [(" observed ", "observed"), ("selected", "selected"),
                              ("unknown", "unknown"), (None, "unknown"), (" ", "unknown"), (7, "unknown")]:
            with self.subTest(raw=raw):
                outcome = {"exit_code": 0, "error_code": None, "duration_ms": 4,
                           "stderr_excerpt": "", "observed_model_id": raw}
                task = {"status": "dispatched", "capability": {}, "patterns": [], "outcome": outcome}
                self.assertEqual(dc._execution_block(task, seat)["observed_model_id"], expected)

    def _assert_single_verify_run(self, counter):
        self.assertTrue(counter.is_file(), "显式 verify_cmd 须真实执行")
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["run"])

    def test_verify_cmd_real_success_records_passed_verification(self):
        verify_cmd, counter, head = self._prepare_project(verify_exit=0)
        receipt, code = self._run_dispatch(verify_cmd)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "dispatched")
        self._assert_single_verify_run(counter)
        self._assert_verification(
            receipt, verify_cmd, head, status="passed", exit_code=0)

    def test_verify_cmd_real_failure_records_failed_verification(self):
        verify_cmd, counter, head = self._prepare_project(verify_exit=3)
        receipt, _code = self._run_dispatch(verify_cmd)
        self.assertIsInstance(receipt, dict)
        self._assert_single_verify_run(counter)
        self._assert_verification(
            receipt, verify_cmd, head, status="failed", exit_code=3)

    def test_no_verify_cmd_keeps_historical_protocol(self):
        _verify_cmd, counter, _head = self._prepare_project(verify_exit=0)
        receipt, code = self._run_dispatch(None)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "dispatched")
        self.assertIsNone(receipt.get("verification"))
        self.assertFalse(counter.exists(), "未请求验证不得运行验证命令")

    def test_packaged_verified_path_runs_once_and_records_verification(self):
        verify_cmd, counter, head = self._prepare_project(
            packaged=True, verify_exit=0)
        receipt, code = self._run_dispatch(verify_cmd)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "dispatched")
        self._assert_single_verify_run(counter)
        self.assertEqual(
            (self.project / "src" / "a.py").read_text(encoding="utf-8"), "new\n")
        self._assert_verification(
            receipt, verify_cmd, head, status="passed", exit_code=0)

    def test_packaged_explicit_verify_cmd_overrides_preset_a(self):
        """P3-R1-006: preset command A in prompt, explicit --verify-cmd B wins."""
        verify_cmd, counter, head = self._prepare_project(
            packaged=True, verify_exit=0)
        marker_a = self.project / "verify-a-marker.txt"
        verify_a = self.project / "verify_a.py"
        verify_a.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text('A\\n', encoding='utf-8')\n",
            encoding="utf-8")
        cmd_a = f'"{sys.executable}" -m verify_a "{marker_a}" unittest'
        task_text = (
            "# Work\n\n## Exclusive Write Set\n\n- `src/a.py`\n\n"
            f"## Verification\n\n- `{cmd_a}`\n")
        receipt, code = self._run_dispatch(verify_cmd, task_text=task_text)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "dispatched")
        self._assert_single_verify_run(counter)
        self.assertFalse(marker_a.exists(), "预置命令 A 不得被执行")
        self._assert_verification(
            receipt, verify_cmd, head, status="passed", exit_code=0)

    def test_packaged_verify_failure_records_nonzero_exit_and_failed(self):
        """P3-R1-006: packaged verify_cmd runs exactly once with its raw exit code."""
        verify_cmd, counter, _head = self._prepare_project(
            packaged=True, verify_exit=7)
        receipt, _code = self._run_dispatch(verify_cmd)
        self.assertIsInstance(receipt, dict)
        # 显式命令 B 即使失败（exit /b 7）也恰好执行 1 次；预置/内部重试不得重复执行。
        self._assert_single_verify_run(counter)
        verification = receipt.get("verification")
        self.assertIsInstance(verification, dict, receipt)
        self.assertEqual(
            verification.get("verify_cmd_sha256"),
            hashlib.sha256(verify_cmd.encode("utf-8")).hexdigest())
        self.assertIs(type(verification.get("exit_code")), int)
        self.assertEqual(verification.get("exit_code"), 7,
                         "回执须如实记录原始退出码 7，而非包装器的 1")
        self.assertEqual(verification.get("status"), "failed",
                         "打包验证失败必须记录 status=failed，绝不硬编码 passed")


if __name__ == "__main__":
    unittest.main()
