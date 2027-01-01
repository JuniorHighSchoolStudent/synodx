"""Exercise the wave requeue boundary without starting any external executor."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from synodx.interfaces.cli import audit_wave_seat_selection as selection
from synodx.interfaces.cli import dispatch_cmd_entrypoint as entry
from synodx.interfaces.cli.audit_wave_failover import _try_wave_failure_recovery


class WaveQuotaTests(unittest.TestCase):
    def test_incomplete_retry_context_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "audit_retry_context_missing"):
            entry._retry_context(SimpleNamespace(), {"pool": "other", "model": "m"}, "fam", None, None, {})

    def test_same_pool_sibling_price_increase_and_stale_prior_are_rejected(self):
        role = "REVIEW-1"
        req = {"max_credit_multiplier": 1.5}
        candidates = [{"pool": "a", "model": "m1"}, {"pool": "a", "model": "m2"},
                      {"pool": "b", "model": "m3"}, {"pool": "c", "model": "m4"}]
        state = {"sample_req": req, "remaining_roles": [], "requests": {role: req}}
        original = {"a:m1": {"credit_multiplier": 1}}
        seen = []

        def choose(req, roles, excluded, busy, limits):
            seen.append(selection._wave_selection_limits(".", {}, req, candidates))
            return {}

        def select():
            selection._select_for_state_impl(state, [role], [], set(), {},
                                             hooks=SimpleNamespace(select_remaining=choose))

        with patch.object(selection.dc, "_load_public_prior", return_value=original) as load:
            select()
            self.assertTrue(selection.eligible_wave_retry(state, role, "a", {"credit_multiplier": 1}))
            payload = {"execution": {"error_code": "stop_refusal", "fault_kind": "quota_exceeded",
                                     "qualified_stop_proven": True, "upstream_error": {"status": 429}}}
            failed = dict(status="failed", pool="a", model_id="m1", payload=payload)
            self.assertTrue(_try_wave_failure_recovery("wp", role, "a:m1", "a", failed, state,
                                                       {"a:m1"}, {"a": 1}, set()))
            record = {}
            selection.remember_quota_failure(state, role, "a", payload, record)
            self.assertEqual(record["upstream_error"]["status"], 429)
            original["a:m1"]["credit_multiplier"] = 5
            select()
            load.assert_called_once()
        prior, allowed, ceiling = seen[-1]
        self.assertEqual(prior["a:m1"]["credit_multiplier"], 1)
        self.assertEqual([item["pool"] for item in allowed], ["b", "c"])
        self.assertEqual(ceiling, 1)
        for pool, price in (("a", 0), ("b", 2), ("b", None)):
            self.assertFalse(selection.eligible_wave_retry(state, role, pool, {"credit_multiplier": price}))
        self.assertTrue(selection.eligible_wave_retry(state, role, "c", {"credit_multiplier": 1}))

    def test_joint_retry_does_not_blacklist_a_healthy_sibling_role(self):
        from synodx.policy.allocator.allocator_catalog import (
            _eligibility_kwargs, _role_audit_requirement, is_audit_candidate_eligible,
        )
        state = {"sample_req": {}, "quota_failed_pools": {"REVIEW-1": {"a"}},
                 "quota_retry_limits": {"REVIEW-1": 1}}
        rows = [{"backend_pool_id": "a", "credit_multiplier": 0},
                {"backend_pool_id": "b", "credit_multiplier": 2},
                {"backend_pool_id": "c", "credit_multiplier": 1}]

        def choose(req, roles, excluded, busy, limits):
            _, kept, cap = selection._wave_selection_limits(".", {}, req, [{"pool": "a"}, {"pool": "c"}])
            self.assertEqual(len(kept), 2)
            self.assertIsNone(cap)
            rules = selection._ROLE_REQUIREMENTS_CTX.get()
            for role, expected in [("REVIEW-1", [False, False, True]), ("REVIEW-2", [True, True, True])]:
                normalized = _role_audit_requirement(role, rules, "any", "any", False, None)
                args = _eligibility_kwargs(normalized)
                self.assertEqual([is_audit_candidate_eligible(c, **args)[0] for c in rows], expected)
            return {}

        with patch.object(selection.dc, "_load_public_prior", return_value={}):
            selection._select_for_state_impl(state, ["REVIEW-1", "REVIEW-2"], [], set(), {},
                                             hooks=SimpleNamespace(select_remaining=choose))
