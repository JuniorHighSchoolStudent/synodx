"""Tests for business-DAG waves, gates and remediation."""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from synodx.orchestration.dispatch.business_dag_orchestrator import BusinessDagOrchestrator, OrchestrationError, validate_business_dag
from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, DisjointWriteSetClaimManager
from synodx.storage.fencing.fenced_workspace_commit import FencingError
from synodx.runtime.discovery.live_capability_scanner import AdaptivePoolConcurrencyTracker
SEATS = ("REVIEW-SPEC", "REVIEW-QUALITY", "SUP")
_STAGE_SEEDS = (("stage_core", "core_architecture", "src/core.py"), ("stage_util", "domain_module", "src/util.py"),
                ("stage_app", "adapter_integration", "src/app.py"))
_SPEC_FILES = {sid: path for sid, _, path in _STAGE_SEEDS}
_WRITE_SEEDS = (("exec-e1", "pool_1", "fam_e1", "tier_e1"), ("exec-e2", "pool_2", "fam_e2", "tier_e2"), ("exec-e3", "pool_3", "fam_e3", "tier_e3"))
_AUDIT_SEEDS = (("aud-a1", "pool_1", "fam_a1"), ("aud-a2", "pool_2", "fam_a2"), ("aud-a3", "pool_3", "fam_a3"), ("aud-a4", "pool_4", "fam_a4"))
_COLLIDE_SEEDS = (("stage:alpha", "wt_1", ["src/a.py", "src/b.py"]), ("stage/alpha", "wt_2", ["src/c.py"]))
def _ref(tag, char):
    return {"artifact_id": tag, "sha256": char * 64}
def _workflow():
    seeds = (("stage_core", "slot_core", (), "core", ["cov-1"]), ("stage_util", "slot_util", (), "util", []),
             ("stage_app", "slot_app", ("stage_core", "stage_util"), "app", []))
    stages = [{"id": sid, "slot": slot, "depends_on": list(deps), "coverage_ids": cov, "input_contract_refs": [_ref("in-" + tag, "b")],
               "output_contract_refs": [_ref("out-" + tag, "c")]} for sid, slot, deps, tag, cov in seeds]
    coverage = [{"coverage_id": "cov-1", "contract_ref": _ref("req", "a"), "required_stage_ids": ["stage_core"]}]
    return {"schema": "stage-contracts/1", "workflow_id": "wf-1", "revision": 1, "stages": stages,
            "workflow_bindings": {"slot_core": "role_core", "slot_util": "role_util", "slot_app": "role_app"}, "coverage_requirements": coverage}
def _serial_workflow():
    workflow = _workflow()
    workflow["stages"][1]["depends_on"] = ["stage_core"]
    return workflow
def _roles():
    return {name: {"contract_ref": _ref("rc-" + name, "d"), "profile_ref": _ref("pc-" + name, "e"), "requires": [], "independent_from": []}
            for name in ("role_core", "role_util", "role_app")}
def _specs(root):
    specs = {}
    for sid, trait, path in _STAGE_SEEDS:
        wt_root = os.path.join(root, "MixedWT_" + sid)
        os.makedirs(wt_root, exist_ok=True)
        specs[sid] = {"task_trait": trait, "write_set": [path], "worktree_id": "wt_" + sid, "worktree_root": wt_root, "input_digest": "in-" + sid,
                      "policy_digest": "pol-" + sid, "decision_gate_required": sid != "stage_util"}
    return specs
def _candidate(pid, pool, family, tier, permission, evidence):
    return {"profile_id": pid, "runtime_id": "rt-" + pid, "model_id": "mdl-" + pid, "permission_set_id": permission, "origin_family": family,
            "backend_pool_id": pool, "tier": tier, "evidence_tier": evidence, "handshake_passed": True, "available": True,
            "quota_exhausted": False, "expires_at": 5000, "credit_multiplier": 0.2}
def _candidates():
    writes = [_candidate(p, pool, fam, tier, "verified_isolated_worktree_write", "verified_isolated_write") for p, pool, fam, tier in _WRITE_SEEDS]
    audits = [_candidate(p, pool, fam, "tier_s", "readonly_zero_shell_zero_write", "verified_readonly_invocation") for p, pool, fam in _AUDIT_SEEDS]
    return writes, audits
def _pool_free_candidates():
    writes, audits = _candidates()
    execs = [dict(writes[0], profile_id="exec-solo", runtime_id="rt_exec_only", backend_pool_id=None, account_group_id=None, origin_family="fam_solo")]
    return execs, audits[:3]
class _StubPoolTracker:
    def __init__(self, limit=2):
        self.limit, self.successes, self.rate_limits = limit, [], []
    def effective_limits(self, pool_ids=(), *, now_ts, active_in_flight=None):
        return {pool: max(0, self.limit - (active_in_flight or {}).get(pool, 0)) for pool in sorted(pool_ids)}
    def record_success(self, pool_id, *, now_ts):
        self.successes.append((pool_id, now_ts))
    def record_rate_limit(self, pool_id, *, now_ts, hard_pause=False):
        self.rate_limits.append((pool_id, now_ts, hard_pause))
def _code(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except (ClaimConflictError, OrchestrationError) as exc:
        return exc.code
    return "ok"
def _partial_update_asserts(testcase, orch, sid):
    testcase.assertEqual(_code(orch.requeue_stage_for_remediation, sid, new_input_digest="in-partial", new_policy_digest="unknown"), "invalid_stage_spec_field")
    testcase.assertEqual(orch.stage_status(sid), "verification_failed")
    testcase.assertEqual(orch._stages[sid]["input_digest"], "in-" + sid)
    testcase.assertEqual(orch._stages[sid]["quorum"].expected_input_digest, "in-" + sid)
    testcase.assertIn("MixedWT_" + sid, orch._stages[sid]["worktree_root"])
def _new_dag(root, workflow=None):
    tracker = _StubPoolTracker()
    orch = BusinessDagOrchestrator(workflow or _workflow(), _roles(), _specs(root), pool_tracker=tracker, global_max_parallel=4)
    return orch, tracker
def _audit_pass(testcase, orch, sid, assigned):
    for seat in SEATS:
        if orch.stage_status(sid) not in ("verified_awaiting_audit", "changes_requested"):
            break
        vote = {"seat": seat, "verdict": "PASS", "origin_family": assigned[seat]["origin_family"], "actor_id": assigned[seat]["profile_id"],
                "session_id": "session:" + seat, "input_digest": "in-" + sid, "policy_digest": "pol-" + sid}
        result = orch.record_audit_vote(sid, vote)
        testcase.assertIn(result["status"], ("verified_awaiting_audit", "awaiting_decision_gate", "accepted", "changes_requested"))
    return orch.stage_status(sid)
def _close_stage(testcase, orch, item, root):
    sid = item["stage_id"]
    orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"payload-bytes"}, journal_dir=os.path.join(root, "journal"))
    testcase.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=True, qualified_stop_proven=True, now_ts=1100), "verified_awaiting_audit")
    status = _audit_pass(testcase, orch, sid, item["planned_audit_assignments"])
    if status == "awaiting_decision_gate":
        with testcase.assertRaises(OrchestrationError) as tainted:
            orch.resolve_decision_gate(sid, actor_id="author-chair", actor_origin_family=item["exec_profile"]["origin_family"], approved=True)
        testcase.assertEqual(tainted.exception.code, "tainted_gate_approver")
        orch.resolve_decision_gate(sid, actor_id="independent-chair", actor_origin_family="fam_gate", approved=True)
    testcase.assertEqual(orch.stage_status(sid), "accepted")
def _intent_ids(node):
    if isinstance(node, str):
        return [node]
    if isinstance(node, (list, tuple, set)):
        return [i for item in node for i in _intent_ids(item)]
    keys = [k for k in ("intent_ids", "intent_id") if k in node] or [k for k in node if "intent" in str(k).lower()] if isinstance(node, dict) else []
    return [i for k in keys for i in _intent_ids(node[k])]
def _collide_fixture(root):
    stages = [{"id": sid, "slot": "slot_" + wid, "depends_on": [], "coverage_ids": ["cov-1"] if sid == "stage:alpha" else [], "input_contract_refs": [_ref("in-" + wid, "b")],
               "output_contract_refs": [_ref("out-" + wid, "c")]} for sid, wid, _files in _COLLIDE_SEEDS]
    workflow = {"schema": "stage-contracts/1", "workflow_id": "wf-collide", "revision": 1, "stages": stages,
                "workflow_bindings": {"slot_wt_1": "role_wt_1", "slot_wt_2": "role_wt_2"}, "coverage_requirements": [{"coverage_id": "cov-1", "contract_ref": _ref("req", "a"), "required_stage_ids": ["stage:alpha"]}]}
    roles = {name: {"contract_ref": _ref("rc-" + name, "d"), "profile_ref": _ref("pc-" + name, "e"), "requires": [], "independent_from": []}
             for name in ("role_wt_1", "role_wt_2")}
    specs = {sid: {"task_trait": "domain_module", "write_set": list(files), "worktree_id": wid, "worktree_root": os.path.join(root, wid),
                   "input_digest": "in-" + wid, "policy_digest": "pol-" + wid, "decision_gate_required": False} for sid, wid, files in _COLLIDE_SEEDS}
    for sid, wid, _files in _COLLIDE_SEEDS:
        os.makedirs(os.path.join(root, wid), exist_ok=True)
    return workflow, roles, specs, os.path.join(root, "shared_journal")
def _assert_atomic_release_and_revoke(testcase, orch2, specs, journal, claim):
    released_evt, caught, box = threading.Event(), [], {}
    orig_release = orch2.claim_manager.release_claim
    def wrapped_release(*a, **kw):
        res = orig_release(*a, **kw)
        released_evt.set()
        def _write():
            released_evt.wait(1.0)
            try:
                orch2.fencing.write_file(specs["stage:alpha"]["worktree_root"], journal, intent_id=None,
                                         work_ref="stage:alpha", claim_id=claim["claim_id"], epoch=claim["epoch"],
                                         rel_path="src/a.py", content_bytes=b"race-late")
            except FencingError as exc:
                caught.append(exc)
        box["writer"] = threading.Thread(target=_write, daemon=True)
        box["writer"].start()
        time.sleep(0.03)
        return res
    orch2.claim_manager.release_claim = wrapped_release
    try:
        status = orch2.finish_execution_and_verify("stage:alpha", verification_passed=True, qualified_stop_proven=True, now_ts=1100)
    finally:
        orch2.claim_manager.release_claim = orig_release
    box["writer"].join(2.0)
    testcase.assertEqual(status, "verified_awaiting_audit")
    testcase.assertEqual([exc.code for exc in caught], ["late_output_rejected"])
    with open(os.path.join(specs["stage:alpha"]["worktree_root"], "src/a.py"), "rb") as handle:
        testcase.assertEqual(handle.read(), b"fresh-orch")
class BusinessDagParallelClaimsTest(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="coop-dag-")
    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_same_pool_limit_two_admits_two_and_defers_third(self):
        workflow = _workflow()
        workflow["stages"][2]["depends_on"] = []
        orch = _new_dag(self._root, workflow)[0]
        writes, audits = _candidates()
        seeds = (("exec-e1", "tier_e1", "fam_e1"), ("exec-e2", "tier_e2", "fam_e2"), ("exec-e3", "tier_e2", "fam_e3"))
        shared = [dict(writes[0], profile_id=p, runtime_id="rt_" + p, tier=t, origin_family=f, backend_pool_id="pool_shared") for p, t, f in seeds]
        wave = orch.dispatch_ready_wave(shared + audits, now_ts=1000)
        self.assertEqual([i["stage_id"] for i in wave["dispatched"]], ["stage_core", "stage_util"])
        self.assertEqual(wave["deferred"], {"stage_app": "pool_concurrency_busy"})
        self.assertEqual(orch.claim_manager.active_pool_counts(), {"pool_shared": 2})
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_parallel_business_dag_waves_and_decision_gate(self):
        orch, tracker = _new_dag(self._root)
        writes, audits = _candidates()
        all_cands = writes + audits
        journal = os.path.join(self._root, "journal")
        self.assertEqual(orch.stage_status("stage_app"), "pending")
        wave = orch.dispatch_ready_wave(all_cands, now_ts=1000)
        self.assertEqual([i["stage_id"] for i in wave["dispatched"]], ["stage_core", "stage_util"])
        self.assertEqual(wave["deferred"], {"stage_app": "dependency_pending"})
        core, util = wave["dispatched"]
        self.assertEqual(orch.stage_status("stage_core"), "claimed_running")
        families = [core["planned_audit_assignments"][seat]["origin_family"] for seat in SEATS]
        self.assertEqual(len(set(families)), 3)
        self.assertNotIn(core["exec_profile"]["origin_family"], families)
        self.assertEqual(_code(orch.commit_stage_files, "stage_core", {"src/leak.py": b"bad"}, journal_dir=journal), "undeclared_write_path")
        self.assertEqual(orch.dispatch_ready_wave(all_cands, now_ts=1020)["dispatched"], [])
        _close_stage(self, orch, core, self._root)
        _close_stage(self, orch, util, self._root)
        later = orch.dispatch_ready_wave(all_cands, now_ts=1040)
        self.assertEqual([i["stage_id"] for i in later["dispatched"]], ["stage_app"])
        self.assertEqual(later["deferred"], {})
        _close_stage(self, orch, later["dispatched"][0], self._root)
        self.assertTrue(orch.is_workflow_complete())
        self.assertEqual(orch.pending_decision_gates(), [])
        self.assertEqual(len(tracker.successes), 3)
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_rate_limit_requeue_and_audit_failover(self):
        orch, tracker = _new_dag(self._root)
        writes, audits = _candidates()
        all_cands = writes + audits
        journal = os.path.join(self._root, "journal")
        item = orch.dispatch_ready_wave(all_cands, now_ts=1000)["dispatched"][0]
        sid = item["stage_id"]
        self.assertEqual(_code(orch.commit_stage_files, "stage_app", {"src/app.py": b"x"}, journal_dir=journal), "stage_not_running")
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"first-attempt"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=False, qualified_stop_proven=True, now_ts=1200, rate_limited=True, hard_pause=True), "pending")
        self.assertEqual(orch.stage_status(sid), "pending")
        self.assertEqual(tracker.rate_limits[-1][1:], (1200, True))
        self.assertEqual([c["work_ref"] for c in orch.claim_manager.active_claims()], ["stage_util"])
        retry = [i for i in orch.dispatch_ready_wave(all_cands, now_ts=1300)["dispatched"] if i["stage_id"] == sid]
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]["claim"]["epoch"], 2)
        self.assertIsInstance(orch.failover_audit_quorum(sid, audits, now_ts=1350), dict)
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"second-attempt"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=True, qualified_stop_proven=True, now_ts=1400), "verified_awaiting_audit")
        self.assertEqual(_audit_pass(self, orch, sid, retry[0]["planned_audit_assignments"]), "awaiting_decision_gate")
        self.assertEqual(orch.pending_decision_gates(), [sid])
        self.assertEqual(orch.resolve_decision_gate(sid, actor_id="independent-chair", actor_origin_family="fam_gate", approved=True), "accepted")
        self.assertEqual(orch.stage_status(sid), "accepted")
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_runtime_id_pool_fallback_and_tainted_actor_gate(self):
        orch = _new_dag(self._root, _serial_workflow())[0]
        execs, audits = _pool_free_candidates()
        journal = os.path.join(self._root, "journal")
        item = [i for i in orch.dispatch_ready_wave(execs + audits, now_ts=1000)["dispatched"] if i["stage_id"] == "stage_core"][0]
        sid = item["stage_id"]
        self.assertEqual((item["exec_profile"]["runtime_id"], item["exec_profile"]["backend_pool_id"]), ("rt_exec_only", "rt_exec_only"))
        self.assertEqual(BusinessDagOrchestrator._pool_of({"runtime_id": "rt_raw_only"}), "rt_raw_only")
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"payload"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=True, qualified_stop_proven=True, now_ts=1100), "verified_awaiting_audit")
        self.assertEqual(_audit_pass(self, orch, sid, item["planned_audit_assignments"]), "awaiting_decision_gate")
        for actor_id, family in (("independent-chair", "fam_solo"), ("exec-solo", "fam_clean")):
            with self.assertRaises(OrchestrationError) as rejected:
                orch.resolve_decision_gate(sid, actor_id=actor_id, actor_origin_family=family, approved=True)
            self.assertEqual(rejected.exception.code, "tainted_gate_approver")
        self.assertEqual(orch.resolve_decision_gate(sid, actor_id="fresh-chair", actor_origin_family="fam_fresh", approved=True), "accepted")
        self.assertEqual(orch.stage_status(sid), "accepted")
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_remediation_from_failed_verify_and_changes_requested(self):
        orch = _new_dag(self._root, _serial_workflow())[0]
        writes, audits = _candidates()
        all_cands, journal = writes + audits, os.path.join(self._root, "journal")
        self.assertEqual(_code(orch.requeue_stage_for_remediation, "stage_core"), "stage_not_remediable")
        e1 = orch.dispatch_ready_wave(all_cands, now_ts=1000)["dispatched"][0]
        sid = e1["stage_id"]
        self.assertEqual(e1["claim"]["epoch"], 1)
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"r1"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=False, qualified_stop_proven=True, now_ts=1050), "verification_failed")
        _partial_update_asserts(self, orch, sid)
        self.assertEqual(orch.requeue_stage_for_remediation(sid, new_input_digest="in-r2"), "pending")
        e2 = orch.dispatch_ready_wave(all_cands, now_ts=1100)["dispatched"][0]
        self.assertEqual(e2["claim"]["epoch"], 2)
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"r2"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=True, qualified_stop_proven=True, now_ts=1150), "verified_awaiting_audit")
        a1 = e2["planned_audit_assignments"][SEATS[0]]
        res = orch.record_audit_vote(sid, {"seat": SEATS[0], "verdict": "CHANGES_REQUESTED", "origin_family": a1["origin_family"], "actor_id": a1["profile_id"],
                                           "session_id": "s-r2", "input_digest": "in-r2", "policy_digest": "pol-" + sid}, finding_ids_opened=("FIND-1",))
        self.assertEqual((res["status"], res["open_findings"]), ("changes_requested", ["FIND-1"]))
        self.assertEqual(orch.requeue_stage_for_remediation(sid, new_input_digest="in-r3"), "pending")
        e3 = orch.dispatch_ready_wave(all_cands, now_ts=1200)["dispatched"][0]
        self.assertEqual(e3["claim"]["epoch"], 3)
        self.assertNotIn(e1["exec_profile"]["origin_family"], {e3["planned_audit_assignments"][s]["origin_family"] for s in SEATS})
        orch.commit_stage_files(sid, {_SPEC_FILES[sid]: b"r3"}, journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(sid, verification_passed=True, qualified_stop_proven=True, now_ts=1250), "verified_awaiting_audit")
        for idx, seat in enumerate(SEATS):
            a = e3["planned_audit_assignments"][seat]
            vote = {"seat": seat, "verdict": "PASS", "origin_family": a["origin_family"], "actor_id": a["profile_id"], "session_id": "s-r3-" + seat, "input_digest": "in-r3", "policy_digest": "pol-" + sid}
            orch.record_audit_vote(sid, vote, finding_ids_closed=("FIND-1",) if idx == 0 else ())
        self.assertEqual(orch.stage_status(sid), "awaiting_decision_gate")
        self.assertEqual(orch.resolve_decision_gate(sid, actor_id="chair-r3", actor_origin_family="fam_gate", approved=True), "accepted")
    @unittest.skipUnless(os.name == "nt", "NTFS fencing")
    def test_repeated_commits_and_colliding_sanitized_stage_ids_share_journal(self):
        workflow, roles, specs, journal = _collide_fixture(self._root)
        orch = BusinessDagOrchestrator(workflow, roles, specs, pool_tracker=_StubPoolTracker(), global_max_parallel=4, journal_dir=journal)
        writes, audits = _candidates()
        wave = orch.dispatch_ready_wave(writes + audits, now_ts=1000)
        self.assertEqual(sorted(i["stage_id"] for i in wave["dispatched"]), ["stage/alpha", "stage:alpha"])
        receipts = [orch.commit_stage_files("stage:alpha", payload, journal_dir=journal)
                    for payload in ({"src/a.py": b"one"}, {"src/b.py": b"two"}, {"src/a.py": b"one-v2"})]
        receipts.append(orch.commit_stage_files("stage/alpha", {"src/c.py": b"three"}, journal_dir=journal))
        ids = [i for receipt in receipts for i in _intent_ids(receipt)]
        self.assertEqual((len(ids), len(set(ids))), (4, 4))
        on_disk = (("wt_1", "src/a.py", b"one-v2"), ("wt_1", "src/b.py", b"two"), ("wt_2", "src/c.py", b"three"))
        for wid, rel, data in on_disk:
            with open(os.path.join(self._root, wid, rel), "rb") as handle:
                self.assertEqual(handle.read(), data)
        rogue = BusinessDagOrchestrator(workflow, roles, specs, pool_tracker=_StubPoolTracker(), global_max_parallel=4)
        rogue_claim = [i["claim"] for i in rogue.dispatch_ready_wave(writes + audits, now_ts=1000)["dispatched"] if i["stage_id"] == "stage:alpha"][0]
        self.assertEqual(rogue_claim["epoch"], 1)
        with self.assertRaises(FencingError) as fenced:
            rogue.commit_stage_files("stage:alpha", {"src/a.py": b"rogue"}, journal_dir=journal)
        self.assertEqual(fenced.exception.code, "late_output_rejected")
        self.assertEqual(orch.finish_execution_and_verify("stage:alpha", verification_passed=True, qualified_stop_proven=True, now_ts=1050), "verified_awaiting_audit")
        orch2 = BusinessDagOrchestrator(workflow, roles, specs, pool_tracker=_StubPoolTracker(), global_max_parallel=4, journal_dir=journal)
        claim = [i["claim"] for i in orch2.dispatch_ready_wave(writes + audits, now_ts=1000)["dispatched"] if i["stage_id"] == "stage:alpha"][0]
        self.assertEqual(claim["epoch"], 2)
        fresh = orch2.commit_stage_files("stage:alpha", {"src/a.py": b"fresh-orch"}, journal_dir=journal)
        self.assertNotIn(fresh[0]["intent_id"], set(ids))
        with open(os.path.join(self._root, "wt_1", "src/a.py"), "rb") as handle:
            self.assertEqual(handle.read(), b"fresh-orch")
        _assert_atomic_release_and_revoke(self, orch2, specs, journal, claim)
        self.assertIsNone(orch2.fencing.active_token("stage:alpha"))


def _dyn_work(pid, family, tier, pool, cost, model=None):
    return {"profile_id": pid, "runtime_id": "rt-" + pid, "model_id": model or "m-" + pid,
            "permission_set_id": "verified_isolated_worktree_write",
            "evidence_tier": "verified_isolated_write", "origin_family": family,
            "backend_pool_id": pool, "tier": tier, "handshake_passed": True,
            "available": True, "quota_exhausted": False, "expires_at": 5000,
            "credit_multiplier": cost}


def _dyn_ask(pid, family, pool):
    return {"profile_id": pid, "runtime_id": "rt-" + pid, "model_id": "a-" + pid,
            "permission_set_id": "readonly_zero_shell_zero_write",
            "evidence_tier": "verified_readonly_invocation", "origin_family": family,
            "backend_pool_id": pool, "tier": "tier_s", "handshake_passed": True,
            "available": True, "quota_exhausted": False, "expires_at": 5000,
            "credit_multiplier": 0.2}


def _dyn_audits():
    return [_dyn_ask("aud-" + str(i), "fam_a" + str(i), "pool_a" + str(i)) for i in (1, 2, 3)]


def _one_stage_dag(root, trait, *, exec_role=None, pool_tracker=None):
    stage = {"id": "stage_only", "slot": "slot_only", "depends_on": [],
             "coverage_ids": ["cov-only"], "input_contract_refs": [_ref("in-only", "b")],
             "output_contract_refs": [_ref("out-only", "c")]}
    workflow = {"schema": "stage-contracts/1", "workflow_id": "wf-one", "revision": 1,
                "stages": [stage], "workflow_bindings": {"slot_only": "role_only"},
                "coverage_requirements": [{"coverage_id": "cov-only", "contract_ref": _ref("req", "a"),
                                           "required_stage_ids": ["stage_only"]}]}
    roles = {"role_only": {"contract_ref": _ref("rc", "d"), "profile_ref": _ref("pc", "e"),
                           "requires": [], "independent_from": []}}
    wt_root = os.path.join(root, "WT_only")
    os.makedirs(wt_root, exist_ok=True)
    spec = {"task_trait": trait, "write_set": ["src/only.py"], "worktree_id": "wt_only",
            "worktree_root": wt_root, "input_digest": "in-only", "policy_digest": "pol-only",
            "decision_gate_required": False}
    if exec_role is not None:
        spec["exec_role"] = exec_role
    tracker = pool_tracker if pool_tracker is not None else _StubPoolTracker(limit=4)
    return BusinessDagOrchestrator(workflow, roles, {"stage_only": spec},
                                   pool_tracker=tracker, global_max_parallel=4)


def _real_tracker(configured, *, disabled=(), default_limit=4):
    tracker = AdaptivePoolConcurrencyTracker(
        configured_limits=configured, default_limit=default_limit)
    for pool in disabled:
        tracker.set_pool_enabled(pool, False)
    return tracker


class BusinessDagDynamicRoleTest(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="coop-dag-dyn-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    def test_dynamic_role_follows_capability_not_fixed_trait(self):
        orch = _one_stage_dag(self._root, "test_scaffold")
        strong = _dyn_work("strong", "fam_strong", "tier_e1", "pool_strong", 0.3)
        wave = orch.dispatch_ready_wave(_dyn_audits() + [strong], now_ts=1000)
        self.assertEqual(len(wave["dispatched"]), 1)
        item = wave["dispatched"][0]
        self.assertEqual(item["exec_role"], "EXEC-E1")
        self.assertEqual(item["exec_profile"]["profile_id"], "strong")
        self.assertEqual(item["package_routing"]["selected_role"], "EXEC-E1")

    def test_capability_floor_from_trait_excludes_low_tier(self):
        orch = _one_stage_dag(self._root, "core_architecture")
        mid = _dyn_work("mid", "fam_mid", "tier_e2", "pool_mid", 0.3)
        wave = orch.dispatch_ready_wave(_dyn_audits() + [mid], now_ts=1000)
        self.assertEqual(wave["dispatched"], [])
        self.assertEqual(wave["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_explicit_role_is_single_seat_and_does_not_expand(self):
        orch = _one_stage_dag(self._root, "core_architecture", exec_role="EXEC-E3")
        mid = _dyn_work("mid", "fam_mid", "tier_e2", "pool_mid", 0.3)
        wave = orch.dispatch_ready_wave(_dyn_audits() + [mid], now_ts=1000)
        self.assertEqual(wave["dispatched"], [])
        self.assertEqual(wave["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_invalid_explicit_role_rejected_before_claim_or_dispatch(self):
        specs = _specs(self._root)
        specs["stage_util"]["task_trait"] = "test_scaffold"
        specs["stage_util"]["exec_role"] = "EXEC-E3-TYPO"
        with mock.patch.object(
                DisjointWriteSetClaimManager, "acquire_write_claim",
                side_effect=AssertionError("claim must not be acquired")) as acquire, \
             mock.patch.object(
                BusinessDagOrchestrator, "_dispatch_stage",
                side_effect=AssertionError("stage must not dispatch")) as dispatch:
            with self.assertRaises(OrchestrationError) as rejected:
                BusinessDagOrchestrator(_workflow(), _roles(), specs,
                                        pool_tracker=_StubPoolTracker(),
                                        global_max_parallel=4)
        self.assertEqual(rejected.exception.code, "unknown_exec_role")
        acquire.assert_not_called()
        dispatch.assert_not_called()

    def test_exec_role_normalization_preserves_auto_and_explicit_contract(self):
        specs = _specs(self._root)
        expected = (None, ("EXEC-E1", "EXEC-E2", "EXEC-E3"), 2)
        desc = validate_business_dag(_workflow(), _roles(), specs)["stage_util"]
        self.assertEqual((desc["exec_role"], desc["eligible_exec_roles"],
                          desc["min_exec_rank"]), expected)
        for raw in (None, "", "   "):
            specs["stage_util"]["exec_role"] = raw
            desc = validate_business_dag(_workflow(), _roles(), specs)["stage_util"]
            self.assertEqual((desc["exec_role"], desc["eligible_exec_roles"],
                              desc["min_exec_rank"]), expected)
        for raw in (123, ["EXEC-E1"], {"role": "EXEC-E1"}, True):
            specs["stage_util"]["exec_role"] = raw
            with self.assertRaises(OrchestrationError) as rejected:
                validate_business_dag(_workflow(), _roles(), specs)
            self.assertEqual(rejected.exception.code, "unknown_exec_role")
        specs["stage_util"]["exec_role"] = " EXEC-E2 "
        desc = validate_business_dag(_workflow(), _roles(), specs)["stage_util"]
        self.assertEqual((desc["exec_role"], desc["eligible_exec_roles"],
                          desc["min_exec_rank"]), ("EXEC-E2", ("EXEC-E2",), 2))

    def test_legal_explicit_role_still_binds_and_dispatches(self):
        orch = _one_stage_dag(self._root, "test_scaffold", exec_role=" EXEC-E2 ")
        e2 = _dyn_work("e2", "fam_e2", "tier_e2", "pool_e2", 0.3)
        item = orch.dispatch_ready_wave(_dyn_audits() + [e2], now_ts=1000)["dispatched"][0]
        self.assertEqual((item["exec_role"], item["exec_profile"]["profile_id"]),
                         ("EXEC-E2", "e2"))

    def test_failed_attempts_by_stage_excludes_failed_role_and_profile(self):
        audits, sid = _dyn_audits(), "stage_only"
        free = _dyn_work("free_e3", "fam_free", "tier_e3", "pool_free", 0.0, "model_free")
        paid = _dyn_work("paid_e2", "fam_paid", "tier_e2", "pool_paid", 0.4, "model_paid")
        failed = {sid: [("EXEC-E3", "free_e3")]}
        orch = _one_stage_dag(self._root, "test_scaffold")
        wave = orch.dispatch_ready_wave(audits + [free, paid], now_ts=1000,
                                         cost_balance_mode="free_first_weighted",
                                         failed_attempts_by_stage=failed)
        item = wave["dispatched"][0]
        self.assertEqual((item["exec_role"], item["exec_profile"]["profile_id"]),
                         ("EXEC-E2", "paid_e2"))
        starved = _one_stage_dag(self._root + "s", "test_scaffold")
        os.makedirs(self._root + "s", exist_ok=True)
        wave2 = starved.dispatch_ready_wave(audits + [free], now_ts=1000,
                                             cost_balance_mode="free_first_weighted",
                                             failed_attempts_by_stage=failed)
        self.assertEqual(wave2["dispatched"], [])
        self.assertEqual(wave2["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_package_routing_matches_direct_z1_selection(self):
        from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK, allocate_package_topology
        audits = _dyn_audits()
        rows = audits + [
            _dyn_work("free_e3", "fam_free", "tier_e3", "pool_free", 0.0),
            _dyn_work("paid_e2", "fam_paid", "tier_e2", "pool_paid", 0.4),
            _dyn_work("strong_e1", "fam_strong", "tier_e1", "pool_strong", 0.3),
        ]
        direct = allocate_package_topology(
            rows, eligible_exec_roles=tuple(ROLE_RANK), min_exec_rank=2,
            purpose="work", now_ts=1000, audit_roles=SEATS,
            cost_balance_mode="free_first_weighted")
        orch = _one_stage_dag(self._root, "domain_module")
        wave = orch.dispatch_ready_wave(rows, now_ts=1000,
                                         cost_balance_mode="free_first_weighted")
        item = wave["dispatched"][0]
        self.assertEqual(item["exec_role"], direct["package_routing"]["selected_role"])
        self.assertEqual(item["exec_profile"]["profile_id"],
                         direct["exec_assignments"][item["exec_role"]]["profile_id"])
        self.assertEqual(item["package_routing"], direct["package_routing"])

    def test_mixed_pool_real_occupancy_still_reports_busy(self):
        tracker = _real_tracker(
            {"pool_main": 1, "pool_off": 1, "pool_a1": 1, "pool_a2": 1, "pool_a3": 1},
            disabled=("pool_off",))
        orch = BusinessDagOrchestrator(_workflow(), _roles(), _specs(self._root),
                                       pool_tracker=tracker, global_max_parallel=4)
        strong = _dyn_work("strong", "fam_strong", "tier_e1", "pool_main", 0.2)
        disabled = _dyn_work("off_e1", "fam_off", "tier_e1", "pool_off", 0.2)
        wave = orch.dispatch_ready_wave(_dyn_audits() + [strong, disabled], now_ts=1000)
        self.assertEqual([item["stage_id"] for item in wave["dispatched"]], ["stage_core"])
        self.assertEqual(wave["deferred"]["stage_util"], "pool_concurrency_busy")
        self.assertEqual(orch.claim_manager.active_pool_counts(), {"pool_main": 1})

    def test_unrelated_full_pool_with_failed_attempts_keeps_hold(self):
        tracker = _real_tracker(
            {"pool_main": 1, "pool_a1": 1, "pool_a2": 1, "pool_a3": 1})
        orch = BusinessDagOrchestrator(_workflow(), _roles(), _specs(self._root),
                                       pool_tracker=tracker, global_max_parallel=4)
        strong = _dyn_work("strong", "fam_strong", "tier_e1", "pool_main", 0.2)
        failed = {"stage_util": [("EXEC-E1", "strong")]}
        wave = orch.dispatch_ready_wave(
            _dyn_audits() + [strong], now_ts=1000, failed_attempts_by_stage=failed)
        self.assertEqual([item["stage_id"] for item in wave["dispatched"]], ["stage_core"])
        self.assertEqual(wave["deferred"]["stage_util"],
                         "execution_pool_starved_or_quorum_conflict")
        self.assertEqual(wave["deferred"]["stage_app"], "dependency_pending")

    def test_disabled_pool_capacity_insufficiency_keeps_hold(self):
        tracker = _real_tracker({"pool_off": 1}, disabled=("pool_off",))
        orch = _one_stage_dag(self._root, "test_scaffold", pool_tracker=tracker)
        disabled = _dyn_work("off_e1", "fam_off", "tier_e1", "pool_off", 0.2)
        wave = orch.dispatch_ready_wave(_dyn_audits() + [disabled], now_ts=1000)
        self.assertEqual(wave["dispatched"], [])
        self.assertEqual(wave["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_missing_audit_seat_with_unrelated_zero_pool_keeps_hold(self):
        tracker = _real_tracker(
            {"pool_work": 1, "pool_off": 1, "pool_a1": 1, "pool_a2": 1, "pool_a3": 1},
            disabled=("pool_off",))
        orch = _one_stage_dag(self._root, "test_scaffold", pool_tracker=tracker)
        work = _dyn_work("work_e1", "fam_work", "tier_e1", "pool_work", 0.2)
        unrelated = _dyn_work("off_e1", "fam_off", "tier_e1", "pool_off", 0.2)
        audits = [_dyn_ask("aud-1", "fam_a1", "pool_a1"),
                  _dyn_ask("aud-2", "fam_a2", "pool_a2"),
                  _dyn_ask("aud-1b", "fam_a1", "pool_a3")]
        wave = orch.dispatch_ready_wave(audits + [work, unrelated], now_ts=1000)
        self.assertEqual(wave["dispatched"], [])
        self.assertEqual(wave["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_failed_role_with_unrelated_zero_pool_keeps_hold(self):
        tracker = _real_tracker(
            {"pool_off": 1, "pool_free": 1}, disabled=("pool_off",))
        orch = _one_stage_dag(self._root, "test_scaffold", pool_tracker=tracker)
        unrelated = _dyn_work("off_e1", "fam_off", "tier_e1", "pool_off", 0.2)
        free_e3 = _dyn_work("free_e3", "fam_free", "tier_e3", "pool_free", 0.2)
        failed = {"stage_only": [("EXEC-E3", "other_profile")]}
        wave = orch.dispatch_ready_wave(
            _dyn_audits() + [unrelated, free_e3], now_ts=1000,
            failed_attempts_by_stage=failed)
        self.assertEqual(wave["dispatched"], [])
        self.assertEqual(wave["deferred"],
                         {"stage_only": "execution_pool_starved_or_quorum_conflict"})

    def test_stage_failed_attempts_recorded_then_reset_on_rework(self):
        orch = _one_stage_dag(self._root, "test_scaffold")
        strong = _dyn_work("strong", "fam_strong", "tier_e1", "pool_strong", 0.3)
        item = orch.dispatch_ready_wave(_dyn_audits() + [strong], now_ts=1000)["dispatched"][0]
        orch.commit_stage_files("stage_only", {"src/only.py": b"bad"},
                                journal_dir=os.path.join(self._root, "journal"))
        self.assertEqual(orch.finish_execution_and_verify(
            "stage_only", verification_passed=False, qualified_stop_proven=True,
            now_ts=1050), "verification_failed")
        self.assertEqual(orch._stages["stage_only"]["failed_attempts"],
                         [(item["exec_role"], "strong")])
        tainted_before = orch._stages["stage_only"]["tainted"]
        self.assertEqual(orch.requeue_stage_for_remediation(
            "stage_only", new_input_digest="in-r2"), "pending")
        self.assertEqual(orch._stages["stage_only"]["failed_attempts"], [])
        self.assertEqual(orch._stages["stage_only"]["tainted"], tainted_before)


def _branch_workflow():
    seeds = (("stage_a", "slot_a", (), "a", ["cov-a"]),
             ("stage_b", "slot_b", (), "b", []),
             ("stage_c", "slot_c", ("stage_a",), "c", []),
             ("stage_d", "slot_d", ("stage_b",), "d", []))
    stages = [{"id": sid, "slot": slot, "depends_on": list(deps), "coverage_ids": cov,
               "input_contract_refs": [_ref("in-" + tag, "b")],
               "output_contract_refs": [_ref("out-" + tag, "c")]}
              for sid, slot, deps, tag, cov in seeds]
    bindings = {slot: "role_" + tag for _sid, slot, _deps, tag, _cov in seeds}
    coverage = [{"coverage_id": "cov-a", "contract_ref": _ref("req", "a"),
                 "required_stage_ids": ["stage_a"]}]
    return {"schema": "stage-contracts/1", "workflow_id": "wf-branch", "revision": 1,
            "stages": stages, "workflow_bindings": bindings,
            "coverage_requirements": coverage}


def _branch_roles():
    return {name: {"contract_ref": _ref("rc-" + name, "d"),
                   "profile_ref": _ref("pc-" + name, "e"),
                   "requires": [], "independent_from": []}
            for name in ("role_a", "role_b", "role_c", "role_d")}


def _branch_specs(root, write_sets=None):
    specs = {}
    for sid, tag in (("stage_a", "a"), ("stage_b", "b"),
                     ("stage_c", "c"), ("stage_d", "d")):
        wt_root = os.path.join(root, "WT_" + sid)
        os.makedirs(wt_root, exist_ok=True)
        path_list = (write_sets or {}).get(sid, ["src/" + tag + ".py"])
        specs[sid] = {"task_trait": "domain_module", "write_set": list(path_list),
                      "worktree_id": "wt_" + sid, "worktree_root": wt_root,
                      "input_digest": "in-" + sid, "policy_digest": "pol-" + sid,
                      "decision_gate_required": False}
    return specs


def _branch_orch(root, write_sets=None):
    return BusinessDagOrchestrator(_branch_workflow(), _branch_roles(),
                                   _branch_specs(root, write_sets),
                                   pool_tracker=_StubPoolTracker(),
                                   global_max_parallel=4, audit_seats=("REVIEW-1",))


def _item_for(wave, sid):
    matches = [i for i in wave["dispatched"] if i["stage_id"] == sid]
    return matches[0] if matches else None


def _close_branch_stage(testcase, orch, item, root, *, input_digest=None):
    sid = item["stage_id"]
    rel_path = "src/" + sid.split("_")[1] + ".py"
    orch.commit_stage_files(sid, {rel_path: b"payload"},
                            journal_dir=os.path.join(root, "journal"))
    testcase.assertEqual(
        orch.finish_execution_and_verify(sid, verification_passed=True,
                                         qualified_stop_proven=True, now_ts=1100),
        "verified_awaiting_audit")
    digest = input_digest or "in-" + sid
    for seat in orch.audit_seats:
        if orch.stage_status(sid) not in ("verified_awaiting_audit",
                                          "changes_requested"):
            break
        assigned = item["planned_audit_assignments"][seat]
        orch.record_audit_vote(sid, {
            "seat": seat, "verdict": "PASS",
            "origin_family": assigned["origin_family"],
            "actor_id": assigned["profile_id"], "session_id": "session:" + seat,
            "input_digest": digest, "policy_digest": "pol-" + sid})
    testcase.assertEqual(orch.stage_status(sid), "accepted")


class BusinessDagLocalFailureDependencyTest(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="coop-dag-branch-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    def test_failed_and_requeued_dependency_holds_while_independent_branch_advances(self):
        writes, audits = _candidates()
        cands = writes + audits
        journal = os.path.join(self._root, "journal")
        orch = _branch_orch(self._root)
        wave1 = orch.dispatch_ready_wave(cands, now_ts=1000)
        self.assertEqual(sorted(i["stage_id"] for i in wave1["dispatched"]),
                         ["stage_a", "stage_b"])
        self.assertEqual(wave1["deferred"], {"stage_c": "dependency_pending",
                                             "stage_d": "dependency_pending"})
        item_a, item_b = _item_for(wave1, "stage_a"), _item_for(wave1, "stage_b")
        a_root = orch._stages["stage_a"]["worktree_root"]
        orch.commit_stage_files("stage_a", {"src/a.py": b"old-attempt"},
                                journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(
            "stage_a", verification_passed=False, qualified_stop_proven=True,
            now_ts=1010), "verification_failed")
        self.assertEqual(orch.dispatch_ready_wave(cands, now_ts=1020)["dispatched"], [])
        self.assertEqual(orch.stage_status("stage_c"), "pending")
        _close_branch_stage(self, orch, item_b, self._root)
        wave2 = orch.dispatch_ready_wave(cands, now_ts=1050)
        self.assertEqual([i["stage_id"] for i in wave2["dispatched"]], ["stage_d"])
        self.assertEqual(wave2["deferred"], {"stage_c": "dependency_pending"})
        _close_branch_stage(self, orch, _item_for(wave2, "stage_d"), self._root)
        self.assertEqual(orch.requeue_stage_for_remediation(
            "stage_a", new_input_digest="in-stage_a-r2"), "pending")
        self.assertEqual(orch._stages["stage_a"]["quorum"].expected_input_digest,
                         "in-stage_a-r2")
        wave3 = orch.dispatch_ready_wave(cands, now_ts=1100)
        self.assertEqual([i["stage_id"] for i in wave3["dispatched"]], ["stage_a"])
        self.assertEqual(wave3["deferred"], {"stage_c": "dependency_pending"})
        new_a = _item_for(wave3, "stage_a")
        old_claim = item_a["claim"]
        self.assertGreater(new_a["claim"]["epoch"], old_claim["epoch"])
        with self.assertRaises(FencingError) as fenced:
            orch.fencing.write_file(a_root, journal, intent_id=None,
                                    work_ref="stage_a",
                                    claim_id=old_claim["claim_id"],
                                    epoch=old_claim["epoch"],
                                    rel_path="src/a.py", content_bytes=b"stale")
        self.assertEqual(fenced.exception.code, "late_output_rejected")
        orch.commit_stage_files("stage_a", {"src/a.py": b"fresh-a"},
                                journal_dir=journal)
        self.assertEqual(orch.finish_execution_and_verify(
            "stage_a", verification_passed=True, qualified_stop_proven=True,
            now_ts=1120), "verified_awaiting_audit")
        for seat in orch.audit_seats:
            assigned = new_a["planned_audit_assignments"][seat]
            orch.record_audit_vote("stage_a", {
                "seat": seat, "verdict": "PASS",
                "origin_family": assigned["origin_family"],
                "actor_id": assigned["profile_id"],
                "session_id": "session:r2:" + seat,
                "input_digest": "in-stage_a-r2", "policy_digest": "pol-stage_a"})
        self.assertEqual(orch.stage_status("stage_a"), "accepted")
        with open(os.path.join(a_root, "src/a.py"), "rb") as handle:
            self.assertEqual(handle.read(), b"fresh-a")
        wave4 = orch.dispatch_ready_wave(cands, now_ts=1200)
        self.assertEqual([i["stage_id"] for i in wave4["dispatched"]], ["stage_c"])
        self.assertEqual(wave4["deferred"], {})
        _close_branch_stage(self, orch, _item_for(wave4, "stage_c"), self._root)
        self.assertEqual(orch.stage_status("stage_b"), "accepted")
        self.assertEqual(orch.stage_status("stage_d"), "accepted")
        self.assertTrue(orch.is_workflow_complete())

    def test_dependency_cycle_rejected_before_claim_or_dispatch(self):
        for cycle_deps in ({"stage_a": ["stage_c"]}, {"stage_a": ["stage_a"]}):
            workflow = _branch_workflow()
            for stage in workflow["stages"]:
                if stage["id"] in cycle_deps:
                    stage["depends_on"] = list(cycle_deps[stage["id"]])
            with mock.patch.object(
                    DisjointWriteSetClaimManager, "acquire_write_claim",
                    side_effect=AssertionError("claim must not be acquired")):
                with self.assertRaises(OrchestrationError) as rejected:
                    BusinessDagOrchestrator(
                        workflow, _branch_roles(), _branch_specs(self._root),
                        pool_tracker=_StubPoolTracker(), global_max_parallel=4)
            self.assertEqual(rejected.exception.code, "invalid_stage_contract")

    def test_conflicting_writeset_keeps_deferred_branch_closed_until_release(self):
        writes, audits = _candidates()
        cands = writes + audits
        write_sets = {"stage_b": ["src/a.py", "src/b.py"]}
        orch = _branch_orch(self._root, write_sets)
        wave1 = orch.dispatch_ready_wave(cands, now_ts=1000)
        self.assertEqual([i["stage_id"] for i in wave1["dispatched"]], ["stage_a"])
        self.assertEqual(wave1["deferred"], {
            "stage_b": "writeset_conflict",
            "stage_c": "dependency_pending",
            "stage_d": "dependency_pending"})
        self.assertEqual([c["work_ref"] for c in orch.claim_manager.active_claims()],
                         ["stage_a"])
        self.assertEqual(orch.dispatch_ready_wave(cands, now_ts=1010)["dispatched"], [])
        _close_branch_stage(self, orch, _item_for(wave1, "stage_a"), self._root)
        wave2 = orch.dispatch_ready_wave(cands, now_ts=1050)
        self.assertEqual(sorted(i["stage_id"] for i in wave2["dispatched"]),
                         ["stage_b", "stage_c"])
        self.assertEqual(wave2["deferred"], {"stage_d": "dependency_pending"})
        _close_branch_stage(self, orch, _item_for(wave2, "stage_b"), self._root)
        _close_branch_stage(self, orch, _item_for(wave2, "stage_c"), self._root)
        wave3 = orch.dispatch_ready_wave(cands, now_ts=1100)
        self.assertEqual([i["stage_id"] for i in wave3["dispatched"]], ["stage_d"])
        _close_branch_stage(self, orch, _item_for(wave3, "stage_d"), self._root)
        self.assertTrue(orch.is_workflow_complete())

    def test_unproven_stop_keeps_affected_branch_claimed_and_dependent_deferred(self):
        writes, audits = _candidates()
        cands = writes + audits
        journal = os.path.join(self._root, "journal")
        orch = _branch_orch(self._root)
        wave1 = orch.dispatch_ready_wave(cands, now_ts=1000)
        self.assertEqual(sorted(i["stage_id"] for i in wave1["dispatched"]),
                         ["stage_a", "stage_b"])
        item_a = _item_for(wave1, "stage_a")
        orch.commit_stage_files("stage_a", {"src/a.py": b"in-flight"},
                                journal_dir=journal)
        with self.assertRaises(OrchestrationError) as stopped:
            orch.finish_execution_and_verify(
                "stage_a", verification_passed=True, qualified_stop_proven=False,
                now_ts=1010)
        self.assertEqual(stopped.exception.code, "stop_unproven")
        self.assertEqual(orch.stage_status("stage_a"), "claimed_running")
        self.assertIsNotNone(orch._stages["stage_a"]["active_claim"])
        self.assertIn("stage_a", [c["work_ref"] for c in orch.claim_manager.active_claims()])
        self.assertEqual(_code(orch.requeue_stage_for_remediation, "stage_a"),
                         "stage_not_remediable")
        wave_hold = orch.dispatch_ready_wave(cands, now_ts=1020)
        self.assertEqual(wave_hold["dispatched"], [])
        self.assertEqual(orch.stage_status("stage_c"), "pending")
        self.assertEqual(orch.finish_execution_and_verify(
            "stage_a", verification_passed=True, qualified_stop_proven=True,
            now_ts=1030), "verified_awaiting_audit")
        for seat in orch.audit_seats:
            assigned = item_a["planned_audit_assignments"][seat]
            orch.record_audit_vote("stage_a", {
                "seat": seat, "verdict": "PASS",
                "origin_family": assigned["origin_family"],
                "actor_id": assigned["profile_id"], "session_id": "session:" + seat,
                "input_digest": "in-stage_a", "policy_digest": "pol-stage_a"})
        self.assertEqual(orch.stage_status("stage_a"), "accepted")
        wave2 = orch.dispatch_ready_wave(cands, now_ts=1100)
        self.assertEqual([i["stage_id"] for i in wave2["dispatched"]], ["stage_c"])
        _close_branch_stage(self, orch, _item_for(wave2, "stage_c"), self._root)
