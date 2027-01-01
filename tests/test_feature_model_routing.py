"""Feature model-routing regressions for per-subject author isolation."""

import unittest

import tests.test_business_dag_and_parallel_claims as fx
from synodx.policy.allocator.capability_discovery_allocator import (
    AllocationHoldError,
    allocate_package_topology,
)


def _work(pid, pool, family, *, tier="tier_e1", cost=0.2, model=None, **extra):
    row = fx._dyn_work(pid, family, tier, pool, cost, model or "m-" + pid)
    row.update(extra)
    return row


def _ask(pid, pool, family, *, tier="tier_s1", cost=0.2, model=None, **extra):
    row = fx._dyn_ask(pid, family, pool)
    row.update(tier=tier, credit_multiplier=cost, model_id=model or "a-" + pid)
    row.update(extra)
    return row


def _audits():
    return [_ask("aud-1", "pool_a1", "fam_a1"), _ask("aud-2", "pool_a2", "fam_a2"),
            _ask("aud-3", "pool_a3", "fam_a3"), _ask("aud-4", "pool_a4", "fam_a4")]


def _allocate(rows, *, seats=("REVIEW-1", "REVIEW-2", "REVIEW-3"), **kwargs):
    return allocate_package_topology(
        rows, eligible_exec_roles=("EXEC-E1",), audit_roles=seats, **kwargs)


def _audit_families(result):
    return {row["origin_family"] for row in result["audit_assignments"].values()}


class FeatureModelRoutingTest(unittest.TestCase):
    def test_same_pool_alias_same_origin_cannot_cross_review(self):
        rows = [_work("exec-main", "pool_shared", "fam_shared", model="alias-a"),
                _ask("audit-alias", "pool_shared", "fam_shared", model="alias-b"),
                *_audits()]
        result = _allocate(rows)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "exec-main")
        profiles = {row["profile_id"] for row in result["audit_assignments"].values()}
        self.assertNotIn("audit-alias", profiles)
        self.assertNotIn("fam_shared", _audit_families(result))

    def test_independent_free_family_candidate_can_provide_formal_vote(self):
        rows = [_work("exec-main", "pool_w", "fam_w"),
                _ask("aud-free", "pool_free", "fam_free", cost=0.0),
                _ask("aud-1", "pool_a1", "fam_a1"), _ask("aud-2", "pool_a2", "fam_a2")]
        result = _allocate(rows, seats=("REVIEW-1",), cost_balance_mode="free_first_weighted")
        formal = result["audit_assignments"]
        self.assertEqual(set(formal), {"REVIEW-1"})
        self.assertIn("aud-free", {row["profile_id"] for row in formal.values()})
        self.assertIn("fam_free", _audit_families(result))

    def test_discussion_family_can_execute_when_not_this_package_author(self):
        rows = [_work("disc-exec", "pool_disc", "fam_disc"),
                _ask("disc-audit", "pool_disc_audit", "fam_disc"), *_audits()]
        result = _allocate(rows, prior_tainted_families={"fam_disc"},
                           pool_allowed_roles={"pool_disc": ["EXEC-E1"]})
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "disc-exec")
        self.assertNotIn("fam_disc", _audit_families(result))
        with self.assertRaises(AllocationHoldError):
            _allocate([_work("disc-exec", "pool_disc", "fam_disc"), *_audits()],
                      prior_tainted_families={"fam_disc"},
                      pool_allowed_roles={"pool_disc": ["EXEC-E2"]})

    def test_actual_author_family_excluded_from_formal_audit_votes(self):
        rows = [_work("author-exec", "pool_w", "fam_author"),
                _ask("author-audit-a", "pool_w", "fam_author"),
                _ask("author-audit-b", "pool_other", "fam_author"), *_audits()]
        result = _allocate(rows)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["origin_family"], "fam_author")
        self.assertEqual(result["tainted_families"], frozenset({"fam_author"}))
        profiles = {row["profile_id"] for row in result["audit_assignments"].values()}
        self.assertNotIn("author-audit-a", profiles)
        self.assertNotIn("author-audit-b", profiles)
        self.assertNotIn("fam_author", _audit_families(result))

    def test_locked_execution_identity_and_cross_pool_evidence_not_forged(self):
        shared_model = "shared-model"
        locked = _work("pool_a:" + shared_model, "pool_a", "fam_a", model=shared_model)
        foreign = _work("pool_b:" + shared_model, "pool_b", "fam_b", model=shared_model)
        result = _allocate(
            [locked, foreign, *_audits()],
            role_model_bindings={"EXEC-E1": "profile:pool_a:" + shared_model})
        selected = result["exec_assignments"]["EXEC-E1"]
        self.assertEqual(
            (selected["profile_id"], selected["backend_pool_id"], selected["model_id"]),
            ("pool_a:" + shared_model, "pool_a", shared_model))
        foreign_record = {"project_id": "proj-route", "pool": "pool_b",
                          "model": shared_model, "role": "EXEC-E1", "ok": True,
                          "dispatch_id": "d-foreign", "attempt_index": 1, "ts": 100}
        own_record = dict(foreign_record, pool="pool_a", dispatch_id="d-own", ts=110)
        isolated = _allocate([locked, *_audits()], project_id="proj-route",
                             recent_records=[foreign_record])
        self.assertEqual(isolated["package_routing"]["sample_count"], 0)
        matched = _allocate([locked, *_audits()], project_id="proj-route",
                            recent_records=[foreign_record, own_record])
        self.assertEqual(matched["package_routing"]["sample_count"], 1)

    def test_plan_and_implementation_reselect_per_subject_author(self):
        plan_rows = [_ask("plan-a", "pool_plan_a", "fam_plan_a", model="model-plan-a"),
                     _ask("plan-b", "pool_plan_b", "fam_plan_b", model="model-plan-b")]
        prior_one = {"prior_version": "v1", "entries": {
            "model-plan-a": {"benchmark_scores": {"coding": 90}},
            "model-plan-b": {"benchmark_scores": {"coding": 40}}}}
        prior_two = {"prior_version": "v2", "entries": {
            "model-plan-a": {"benchmark_scores": {"coding": 10}},
            "model-plan-b": {"benchmark_scores": {"coding": 95}}}}
        first = allocate_package_topology(
            plan_rows, eligible_exec_roles=(), purpose="plan", public_prior=prior_one)
        second = allocate_package_topology(
            plan_rows, eligible_exec_roles=(), purpose="plan", public_prior=prior_two)
        self.assertEqual(first["audit_assignments"]["PLAN"]["profile_id"], "plan-a")
        self.assertEqual(second["audit_assignments"]["PLAN"]["profile_id"], "plan-b")
        tainted_plan = allocate_package_topology(
            plan_rows, eligible_exec_roles=(), purpose="plan", public_prior=prior_one,
            prior_tainted_families={"fam_plan_a"})
        self.assertEqual(tainted_plan["audit_assignments"]["PLAN"]["profile_id"], "plan-b")

        work_rows = [_work("impl-main", "pool_impl", "fam_plan_a"),
                     _ask("impl-audit-alias", "pool_impl_audit", "fam_plan_a"), *_audits()]
        work = _allocate(work_rows)
        self.assertEqual(work["exec_assignments"]["EXEC-E1"]["profile_id"], "impl-main")
        self.assertNotIn("fam_plan_a", _audit_families(work))

        subject_a = _allocate([_work("sub-a", "pool_sa", "fam_a"), *_audits()],
                              prior_tainted_families={"fam_a1"})
        subject_b = _allocate([_work("sub-b", "pool_sb", "fam_b"), *_audits()],
                              prior_tainted_families={"fam_a2"})
        self.assertEqual(_audit_families(subject_a), {"fam_a2", "fam_a3", "fam_a4"})
        self.assertEqual(_audit_families(subject_b), {"fam_a1", "fam_a3", "fam_a4"})


if __name__ == "__main__":
    unittest.main()
