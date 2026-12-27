"""Tests for tier derivation, exec<=audit enforcement, pruning, and config options."""

import time
import unittest

from synodx.policy.allocator.capability_evidence_allocation_options import allocation_options_from_effective, quorum_audit_roles
from synodx.policy.allocator.capability_evidence_prune import prune_by_family
from synodx.runtime.evidence.capability_evidence_tiers import derive_tier
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology


def entry(profile, family, *, model=None, pool=None, tier="tier_e2",
          permission="verified_isolated_worktree_write",
          evidence="verified_isolated_write", expiry=2000, cost=0.2,
          preferred_rank=None):
    row = {
        "profile_id": profile, "runtime_id": "runtime",
        "model_id": model or profile, "permission_set_id": permission,
        "origin_family": family, "backend_pool_id": pool or profile,
        "tier": tier, "evidence_tier": evidence, "handshake_passed": True,
        "available": True, "quota_exhausted": False, "expires_at": expiry,
        "credit_multiplier": cost, "supported_efforts": ["high"],
    }
    if preferred_rank is not None:
        row["preferred_rank"] = preferred_rank
    return row


def audit(profile, family, *, tier="tier_s1", pool=None, model=None):
    return entry(profile, family, model=model, pool=pool, tier=tier,
                 permission="readonly_zero_shell_zero_write",
                 evidence="verified_readonly_invocation")


class TierDerivationTests(unittest.TestCase):
    def test_override_wins_then_probe_then_unknown(self):
        overrides = {"model-x": "tier_e2", "model-bad": "tier_nope"}
        self.assertEqual(derive_tier("model-x", model_tier_overrides=overrides,
                                     probed_tier="tier_s1"), "tier_e2")
        self.assertEqual(derive_tier("model-y", model_tier_overrides=overrides,
                                     probed_tier="tier_s2"), "tier_s2")
        self.assertIsNone(derive_tier("model-y", model_tier_overrides=overrides,
                                      probed_tier="unknown"))
        self.assertIsNone(derive_tier("model-y", model_tier_overrides=overrides,
                                      probed_tier=None))
        with self.assertRaises(ValueError):
            derive_tier("model-bad", model_tier_overrides=overrides, probed_tier="tier_s1")

    def test_overridden_exec_tier_leaves_audit_options(self):
        rows = [
            entry("exec_e2", "f1", tier="tier_e2"),
            audit("auditor", "f2", tier="tier_s1"),
        ]
        result = allocate_diverse_topology(rows, exec_roles=("EXEC-E2",), audit_roles=("SUP",))
        self.assertEqual(result["exec_assignments"]["EXEC-E2"]["profile_id"], "exec_e2")
        self.assertEqual(result["audit_assignments"]["SUP"]["profile_id"], "auditor")
        only_exec_tier = [
            entry("former_auditor", "f1", tier="tier_e2"),
            audit("auditor", "f2", tier="tier_s1"),
        ]
        forced = allocate_diverse_topology(only_exec_tier, exec_roles=("EXEC-E2",),
                                           audit_roles=("SUP",))
        self.assertNotEqual(forced["audit_assignments"]["SUP"]["profile_id"],
                            "former_auditor")


class ExecLeAuditTests(unittest.TestCase):
    def test_enforcement_holds_when_exec_exceeds_audit(self):
        rows = [
            entry("strong_exec", "f1", tier="tier_e1"),
            audit("mid_auditor", "f2", tier="tier_s"),
            audit("spare_auditor", "f3", tier="tier_s"),
        ]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(rows, exec_roles=("EXEC-E1",), audit_roles=("SUP",),
                                      enforce_exec_le_audit=True)
        self.assertEqual(caught.exception.code, "exec_exceeds_audit")

    def test_enforcement_passes_when_audit_is_stronger(self):
        rows = [
            entry("weak_exec", "f1", tier="tier_e2"),
            audit("top_auditor", "f2", tier="tier_s1"),
            audit("standby_a", "f3", tier="tier_s1"),
        ]
        result = allocate_diverse_topology(rows, exec_roles=("EXEC-E2",), audit_roles=("SUP",),
                                           enforce_exec_le_audit=True)
        self.assertEqual(result["exec_assignments"]["EXEC-E2"]["tier"], "tier_e2")
        self.assertEqual(result["audit_assignments"]["SUP"]["tier"], "tier_s1")

    def test_enforcement_off_keeps_legacy_behavior(self):
        rows = [
            entry("strong_exec", "f1", tier="tier_e1"),
            audit("mid_auditor", "f2", tier="tier_s"),
        ]
        result = allocate_diverse_topology(rows, exec_roles=("EXEC-E2",), audit_roles=("SUP",))
        self.assertEqual(result["exec_assignments"]["EXEC-E2"]["profile_id"], "strong_exec")

    def test_enforcement_reports_starved_when_infeasible(self):
        rows = [audit("auditor", "f2", tier="tier_s1")]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(rows, exec_roles=("EXEC-E2",), audit_roles=("SUP",),
                                      enforce_exec_le_audit=True)
        self.assertEqual(caught.exception.code, "execution_pool_starved_or_quorum_conflict")


class FamilyPruningTests(unittest.TestCase):
    def test_keep_first_per_family_tier_permission(self):
        rows = [
            entry("e_f1_a", "f1", model="m1", pool="p1"),
            entry("e_f1_b", "f1", model="m2", pool="p2"),
            entry("e_f1_write_b", "f1", model="m3", pool="p3",
                  permission="readonly_zero_shell_zero_write"),
            entry("e_f2_a", "f2", model="m4", pool="p4"),
        ]
        pruned = prune_by_family(rows, keep_per_tier=1)
        self.assertEqual([row["profile_id"] for row in pruned],
                         ["e_f1_a", "e_f1_write_b", "e_f2_a"])

    def test_preferred_rank_orders_within_group(self):
        rows = [
            entry("plain", "f1", model="m1", pool="p1"),
            entry("preferred", "f1", model="m2", pool="p1", preferred_rank=0),
        ]
        pruned = prune_by_family(rows, keep_per_tier=1)
        self.assertEqual([row["profile_id"] for row in pruned], ["preferred"])

    def test_disable_and_invalid_keep(self):
        rows = [entry("a", "f1")]
        self.assertEqual(prune_by_family(rows, keep_per_tier=None), rows)
        with self.assertRaises(ValueError):
            prune_by_family(rows, keep_per_tier=0)

    def test_allocator_prunes_and_stays_fast(self):
        rows = []
        for family in range(10):
            for number in range(2):
                rows.append(entry(f"exec_{family}_{number}", f"fam{family}",
                                  model=f"exec-model-{family}-{number}", pool="pool_exec"))
            for number in range(3):
                rows.append(audit(f"aud_{family}_{number}", f"fam{family}",
                                  model=f"aud-model-{family}-{number}",
                                  pool=f"pool_aud_{family}"))
        self.assertEqual(len(rows), 50)
        started = time.monotonic()
        result = allocate_diverse_topology(
            rows, exec_roles=("EXEC-E2", "EXEC-E3"), audit_roles=("SUP", "REVIEW"),
            family_keep_per_tier=1)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(len(result["exec_assignments"]), 2)
        self.assertEqual(len(result["audit_assignments"]), 2)
        with self.assertRaises(ValueError):
            allocate_diverse_topology(rows, exec_roles=("EXEC-E2",), audit_roles=("SUP",),
                                      family_keep_per_tier=0)


class AllocationOptionsTests(unittest.TestCase):
    def test_quorum_audit_roles(self):
        self.assertEqual(quorum_audit_roles({'quorum_min_reviewers': 2,
                                             'quorum_min_supervisors': 1}),
                         ('REVIEW-1', 'REVIEW-2', 'SUP-1'))
        self.assertEqual(quorum_audit_roles({}), ())
        self.assertEqual(quorum_audit_roles({'quorum_min_reviewers': 0,
                                             'quorum_min_supervisors': None}), ())

    def test_options_from_effective_config(self):
        effective = {
            'pool_usage_weights': {'pool-a': 2.0, 'pool-b': 0.5},
            'pool_concurrency_limits': {'pool-a': 3},
            'audit_role_min_tiers': {'REVIEW': 'tier_s1', 'SUP': 'tier_s1'},
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1,
        }
        options = allocation_options_from_effective(effective)
        self.assertEqual(options['audit_roles'], ('REVIEW-1', 'REVIEW-2', 'SUP-1'))
        self.assertEqual(options['pool_usage_weights'], {'pool-a': 2.0, 'pool-b': 0.5})
        self.assertEqual(options['pool_concurrency_limits'], {'pool-a': 3})
        self.assertEqual(options['audit_role_min_rank'],
                         {'REVIEW-1': 3, 'REVIEW-2': 3, 'SUP-1': 3})

    def test_undeclared_fields_stay_absent_and_explicit_wins(self):
        options = allocation_options_from_effective({})
        self.assertEqual(options, {})
        options = allocation_options_from_effective(
            {'pool_usage_weights': {'pool-a': 1.0}},
            explicit={'pool_usage_weights': {'pool-b': 3.0}})
        self.assertEqual(options, {'pool_usage_weights': {'pool-b': 3.0}})
        with self.assertRaises(ValueError):
            allocation_options_from_effective(None)


if __name__ == '__main__':
    unittest.main()
