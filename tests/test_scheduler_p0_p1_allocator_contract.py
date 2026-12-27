import unittest
from unittest.mock import patch

from synodx.policy.allocator import capability_discovery_allocator as allocator
from synodx.orchestration.dispatch import dispatch_seats
from synodx.policy.routing.user_selection_policy import SelectionPolicyError, update_pool_deficits
from tests.test_advisory_seats_and_quorum_shortage import _cand, _exec_cand


def _exec_row(pool, family, cost=0.0, *, tier="tier_e2", profile=None):
    row = _exec_cand(f"w-{pool}", f"m-{pool}", family)
    tier_rank = {"tier_e1": 3, "tier_e2": 2, "tier_e3": 1}.get(tier, 0)
    row.update({
        "backend_pool_id": pool, "tier": tier, "capability_tier": tier,
        "capability_rank": tier_rank, "credit_multiplier": cost,
        "profile_id": profile or f"exec-{pool}-{family}",
        "generation_rank": 1,
    })
    return row


def _audit_row(pool, family, cost=0.0, *, tier="tier_s1", profile=None):
    row = _cand(f"r-{pool}", f"m-{pool}", family, tier)
    row.update({
        "backend_pool_id": pool, "credit_multiplier": cost,
        "profile_id": profile or f"audit-{pool}-{family}",
        "generation_rank": 1,
    })
    return row


def _p1_diagnostics(result):
    """Extract the P1 diagnostics exported by both ordinary and WP allocate entries."""
    diag = result["selection_diagnostics"]
    return {
        **{key: result.get(key) for key in (
            "eligible_competing_exec_pools", "eligible_competing_audit_pools",
            "eligible_competing_pools_by_seat", "cost_tolerance_band")},
        **{key: diag.get(key) for key in (
            "decayed_exec_deficits", "decayed_audit_deficits", "topology_cost")},
    }


def _advisory_allocate(candidates, allowed, **overrides):
    """Run the unified P1 diverse allocation with one advisory seat enabled."""
    kwargs = dict(
        audit_roles=("REVIEW-1", "SUP-1"), pool_allowed_roles=allowed,
        advisory_seats_enabled=True, advisory_seat_count=1,
        explicit_cost_balance_mode=True, cost_balance_mode="cost_first",
    )
    kwargs.update(overrides)
    return allocator.allocate_diverse_topology(
        candidates, exec_roles=("EXEC-E2",), **kwargs)


def _simulate_homogeneous_two_pools(steps=10000, half_life_sec=86400.0):
    """Persisted deficit steps for two homogeneous pools with weights 4.0 vs 2.0."""
    weights = {"A": 4.0, "B": 2.0}
    store, counts = None, {"A": 0, "B": 0}
    for step in range(steps):
        decayed = {pool: entry["deficit"] * (0.5 ** (step / half_life_sec))
                   for pool, entry in (store or {}).items()}
        chosen = "A" if decayed.get("A", 0.0) >= decayed.get("B", 0.0) else "B"
        counts[chosen] += 1
        store, _ = update_pool_deficits(
            store, ["A", "B"], chosen, weights, now_ts=1000 + step,
            half_life_sec=half_life_sec)
    return counts


class AllocatorContractTests(unittest.TestCase):
    def test_degraded_shortage_search_includes_formal_cost_and_required_advisory(self):
        rows = [_exec_row("CHEAP", "fe1", 0.1), _exec_row("COSTLY", "fe2", 0.5),
                _audit_row("R", "fr", 0.1), _audit_row("S", "fs", 0.1),
                _audit_row("D", "fd", 0.05, tier="tier_s"),
                _audit_row("ADV", "fr", 0.1)]
        allowed = {"CHEAP": ["EXEC-E2"], "COSTLY": ["EXEC-E2"],
                   "R": ["REVIEW-1"], "S": ["SUP-1"], "D": ["REVIEW-2"],
                   "ADV": ["ADVISORY-1"]}
        kwargs = dict(audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                      pool_allowed_roles=allowed, advisory_seats_enabled=True,
                      advisory_seat_count=1, require_advisory=True,
                      cost_balance_mode="cost_first", explicit_cost_balance_mode=True,
                      audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded")
        for entry, role in ((allocator.allocate_diverse_topology, "exec_roles"),
                            (allocator.allocate_package_topology, "eligible_exec_roles")):
            with self.subTest(entry=entry.__name__):
                result = entry(rows, **{role: ("EXEC-E2",)}, **kwargs)
                self.assertEqual(result["exec_assignments"]["EXEC-E2"]["backend_pool_id"],
                                 "COSTLY")
                self.assertEqual(result["audit_assignments"]["REVIEW-2"]["backend_pool_id"], "D")
                self.assertEqual(result["advisory_assignments"][0]["backend_pool_id"], "ADV")

    def test_shortage_searches_formal_topologies_for_required_advisory(self):
        rows = [_exec_row("CHEAP", "fe1", 0.1), _exec_row("COSTLY", "fe2", 0.5),
                _audit_row("R", "fr", 0.1), _audit_row("S", "fs", 0.1),
                _audit_row("ADV", "fr", 0.1)]
        allowed = {"CHEAP": ["EXEC-E2"], "COSTLY": ["EXEC-E2"],
                   "R": ["REVIEW-1", "REVIEW-2"], "S": ["SUP-1"],
                   "ADV": ["ADVISORY-1"]}
        kwargs = dict(audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                      pool_allowed_roles=allowed, advisory_seats_enabled=True,
                      advisory_seat_count=1, cost_balance_mode="cost_first",
                      explicit_cost_balance_mode=True,
                      audit_quorum_shortage_strategy="advisory_plus_1r1s")
        for entry, role in ((allocator.allocate_diverse_topology, "exec_roles"),
                            (allocator.allocate_package_topology, "eligible_exec_roles")):
            with self.subTest(entry=entry.__name__):
                result = entry(rows, **{role: ("EXEC-E2",)}, **kwargs)
                self.assertEqual(result["exec_assignments"]["EXEC-E2"]["backend_pool_id"],
                                 "COSTLY")
                self.assertEqual(len(result["advisory_assignments"]), 1)
        optional = allocator.allocate_diverse_topology(
            rows, exec_roles=("EXEC-E2",), require_advisory=False,
            advisory_budget_remaining=0.0, **kwargs)
        self.assertEqual(optional["advisory_assignments"], [])
        self.assertIs(optional["selection_diagnostics"]["advisory_cap_omitted"], True)

    def test_wave_advisory_cost_baseline_budget_and_requirement(self):
        rows = [_audit_row("R", "fr", 0.1), _audit_row("A", "fa", 0.1)]
        kwargs = dict(exec_roles=(), audit_roles=("REVIEW-1",),
                      pool_allowed_roles={"R": ["REVIEW-1"], "A": ["ADVISORY-1"]},
                      prior_tainted_families={"fa"}, advisory_seats_enabled=True,
                      advisory_seat_count=1, formal_expected_cost=1.0)
        result = allocator.allocate_diverse_topology(
            rows, advisory_budget_remaining=0.1, require_advisory=True, **kwargs)
        self.assertEqual(len(result["advisory_assignments"]), 1)
        with self.assertRaises(allocator.AllocationHoldError) as ctx:
            allocator.allocate_diverse_topology(
                rows, advisory_budget_remaining=0.05, require_advisory=True, **kwargs)
        self.assertEqual(ctx.exception.code, "advisory_paid_cost_cap_exceeded")
        result = allocator.allocate_diverse_topology(
            rows, advisory_budget_remaining=0.05, require_advisory=False, **kwargs)
        self.assertEqual(result["advisory_assignments"], [])
        self.assertIs(result["selection_diagnostics"]["advisory_cap_omitted"], True)
        self.assertEqual(result["selection_diagnostics"]["advisory_cap_omitted_reason"],
                         "advisory_paid_cost_cap_exceeded")
        no_pool = allocator.allocate_diverse_topology(
            rows[:1], advisory_budget_remaining=0.05, require_advisory=False, **kwargs)
        self.assertEqual(no_pool["advisory_assignments"], [])
        self.assertNotIn("advisory_cap_omitted", no_pool["selection_diagnostics"])
        with self.assertRaises(allocator.AllocationHoldError) as ctx:
            allocator.allocate_diverse_topology(
                rows, require_advisory=True, **{**kwargs, "formal_expected_cost": 0.1})
        self.assertEqual(ctx.exception.code, "advisory_paid_cost_cap_exceeded")

    def test_large_topology_space_preserves_deficit_winner_and_competing_pools(self):
        candidates = [_exec_row(pool, f"family-{pool}", 0.1)
                      for pool in ("W", "X", "Y", "Z")]
        allowed = {pool: ["EXEC-E2"] for pool in ("W", "X", "Y", "Z")}
        for prefix, role, count in (("R", "REVIEW-1", 9),
                                    ("S", "SUP-1", 9),
                                    ("T", "REVIEW-2", 8)):
            for index in range(count):
                pool = f"{prefix}{index}"
                candidates.append(_audit_row(pool, f"family-{pool}", 0.1))
                allowed[pool] = [role]
        result = allocator.allocate_diverse_topology(
            candidates, exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "SUP-1", "REVIEW-2"),
            pool_allowed_roles=allowed, cost_balance_mode="free_first_weighted",
            explicit_cost_balance_mode=True, prior_exec_deficits={"Y": 1.0})
        self.assertEqual(result["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "Y")
        self.assertEqual(result["cost_tolerance_band"]["band_size"], 2592)
        by_seat = result["eligible_competing_pools_by_seat"]
        self.assertEqual(by_seat["EXEC-E2"], ["W", "X", "Y", "Z"])
        for prefix, role, count in (("R", "REVIEW-1", 9),
                                    ("S", "SUP-1", 9),
                                    ("T", "REVIEW-2", 8)):
            self.assertEqual(by_seat[role], [f"{prefix}{index}" for index in range(count)])

    def test_comma_tainted_families_are_excluded_from_formal_audit(self):
        candidates = [
            _exec_cand("exec", "model-e", "fam-e"),
            *[_cand(f"pool-{family}", f"model-{family}", family, "tier_s1")
              for family in ("fam-a", "fam-b", "fam-c", "fam-d")],
        ]
        result = allocator.allocate_diverse_topology(
            candidates, exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "SUP-1"),
            prior_tainted_families=["fam-a,fam-b"])
        selected = {row["origin_family"] for row in result["audit_assignments"].values()}
        self.assertEqual(selected, {"fam-c", "fam-d"})

    def test_invalid_nonempty_family_tokens_are_rejected(self):
        for token in (",,", "unknown"):
            with self.subTest(token=token), self.assertRaises(SelectionPolicyError):
                allocator.select_advisory_seats([], tainted_families=[token])
        self.assertEqual(allocator._family_set(None), set())

    def test_advisory_uses_audit_history(self):
        with patch.object(allocator, "select_advisory_seats", return_value=[]) as select:
            allocator._shortage_advisory_assignments(
                [], {}, 1, set(), set(),
                {"prior_pool_usage": {"a": 10}, "prior_audit_usage": {"b": 20}})
        self.assertEqual(select.call_args.kwargs["prior_pool_usage"], {"b": 20})

    def test_unverified_success_does_not_become_verified_success(self):
        row = _exec_cand("a", "m", "fam-a")
        record = {"project_id": "p", "pool": "a", "model": "m",
                  "role": "EXEC-E2", "ok": True, "verification_ok": None}
        rate, diagnostic, _ = allocator._candidate_trait_stats(row, [record], "p", None)
        self.assertEqual(rate, 0.5)
        self.assertEqual(diagnostic["verified_sample_count"], 0)
        self.assertEqual(diagnostic["unverified_sample_count"], 1)

    def test_verified_statistics_use_verification_result(self):
        row = _exec_cand("a", "m", "fam-a")
        base = {"project_id": "p", "pool": "a", "model": "m",
                "role": "EXEC-E2", "ok": True}
        records = [
            {**base, "ts": 1, "verification_ok": True,
             "scheduling_decision": {"invocation_ok": False}},
            {**base, "ts": 2, "verification_ok": False},
            {**base, "ts": 3, "verification_ok": None},
        ]
        rate, diagnostic, _ = allocator._candidate_trait_stats(row, records, "p", None)
        self.assertEqual(rate, 0.5)
        self.assertEqual(diagnostic["verified_sample_count"], 2)
        self.assertEqual(diagnostic["unverified_sample_count"], 1)

    def test_r1_01_comma_joined_tainted_families_blocked(self):
        candidates = [
            _exec_row("A", "fam-e", 0.0),
            *[_audit_row(pool, family, 0.0)
              for pool, family in (("A1", "fam-a"), ("B1", "fam-b"),
                                   ("C1", "fam-c"), ("D1", "fam-d"))],
        ]
        result = allocator.allocate_diverse_topology(
            candidates, exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "SUP-1"),
            prior_tainted_families=["fam-a,fam-b"])
        selected = {row["origin_family"] for row in result["audit_assignments"].values()}
        self.assertEqual(allocator._family_set(["fam-a,fam-b"]), {"fam-a", "fam-b"})
        self.assertEqual(selected, {"fam-c", "fam-d"})
        self.assertFalse(selected & {"fam-a", "fam-b"})

    def test_r1_02_r1_m07_diverse_and_package_three_modes_consistent(self):
        candidates = [
            _exec_row("A", "fam-a", 1.00), _exec_row("B", "fam-b", 1.10),
            _audit_row("R", "fam-r", 0.20), _audit_row("S", "fam-s", 0.20),
        ]
        allowed = {"A": ["EXEC-E2"], "B": ["EXEC-E2"],
                   "R": ["REVIEW-1"], "S": ["SUP-1"]}
        shared = dict(
            max_credit_multiplier=1.5, pool_allowed_roles=allowed,
            audit_roles=("REVIEW-1", "SUP-1"),
            pool_usage_weights={"A": 1.0, "B": 1.0, "R": 1.0, "S": 1.0},
            prior_exec_deficits={"A": 0.0, "B": 0.6},
            deficit_decay_half_life_sec=43200.0, deficit_clamp_max=1.5,
            explicit_cost_balance_mode=True, cost_tolerance_ratio=0.05,
            cost_tolerance_abs=0.0, prior_pool_usage={"A": 3},
            prior_audit_usage={"R": 7},
        )
        expected = {
            "weighted_then_cost": ("B", 2),
            "free_first_weighted": ("A", 1),
            "cost_first": ("A", 1),
        }
        for mode, (winner, band_size) in expected.items():
            with self.subTest(mode=mode):
                diverse = allocator.allocate_diverse_topology(
                    candidates, exec_roles=("EXEC-E2",),
                    cost_balance_mode=mode, **shared)
                package = allocator.allocate_package_topology(
                    candidates, eligible_exec_roles=("EXEC-E2",),
                    cost_balance_mode=mode, **shared)
                for result in (diverse, package):
                    self.assertEqual(
                        result["exec_assignments"]["EXEC-E2"]["backend_pool_id"], winner)
                    self.assertEqual(result["cost_tolerance_band"]["mode"], mode)
                    self.assertEqual(result["cost_tolerance_band"]["band_size"], band_size)
                self.assertEqual(_p1_diagnostics(diverse), _p1_diagnostics(package))
                self.assertEqual(diverse["audit_assignments"], package["audit_assignments"])
        hold = dict(shared, max_credit_multiplier=0.05,
                    cost_balance_mode="weighted_then_cost")
        codes = []
        for fn, key in ((allocator.allocate_diverse_topology, "exec_roles"),
                        (allocator.allocate_package_topology, "eligible_exec_roles")):
            with self.assertRaises(allocator.AllocationHoldError) as ctx:
                fn(candidates, **hold, **{key: ("EXEC-E2",)})
            codes.append(ctx.exception.code)
        self.assertEqual(codes[0], codes[1])
        self.assertIsNotNone(codes[0])

    def test_r1_m07_free_bucket_symmetric_tolerance_band_and_hard_priority(self):
        candidates = [
            _exec_row("A", "fam-a", 0.0), _exec_row("B", "fam-b", 0.0),
            _audit_row("R1", "fam-a", 0.10), _audit_row("R2", "fam-b", 0.11),
            _audit_row("S1", "fam-c", 0.10), _audit_row("S2", "fam-d", 0.10),
        ]
        allowed = {"A": ["EXEC-E2"], "B": ["EXEC-E2"],
                   "R1": ["REVIEW-1"], "R2": ["REVIEW-1"],
                   "S1": ["SUP-1"], "S2": ["SUP-1"]}
        shared = dict(pool_allowed_roles=allowed,
                      audit_roles=("REVIEW-1", "SUP-1"),
                      explicit_cost_balance_mode=True, cost_tolerance_ratio=0.05)
        banded = allocator.allocate_diverse_topology(
            candidates, exec_roles=("EXEC-E2",),
            cost_balance_mode="free_first_weighted",
            prior_exec_deficits={"A": 0.8, "B": 0.0}, **shared)
        self.assertEqual(banded["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "A")
        self.assertEqual(banded["cost_tolerance_band"], {
            "mode": "free_first_weighted", "eps": 0.05, "eps_abs": 0.0,
            "c_min": 0.4, "band_size": 4})
        self.assertEqual(banded["selection_diagnostics"]["topology_cost"]["c_tilde"], 0.42)
        paid_candidates = candidates + [_exec_row("P", "fam-p", 0.30)]
        priority = allocator.allocate_diverse_topology(
            paid_candidates, exec_roles=("EXEC-E2",),
            cost_balance_mode="free_first_weighted",
            prior_exec_deficits={"A": 0.0, "B": 0.0, "P": 2.0}, **shared)
        self.assertIn(priority["exec_assignments"]["EXEC-E2"]["backend_pool_id"], {"A", "B"})
        self.assertEqual(priority["eligible_competing_exec_pools"], ["A", "B"])
        self.assertEqual(priority["selection_diagnostics"]["topology_cost"]["c_tilde"], 0.4)

    def test_r1_04_advisory_reads_audit_history_full_topology_18_vs_20_and_20pct_cap_three_states(self):
        history_cands = [
            _exec_row("A", "fam-a", 0.2),
            _audit_row("R", "fam-r", 0.1), _audit_row("S", "fam-s", 0.1),
            _audit_row("ADV-LOW", "fam-r", 0.0, profile="adv-low"),
            _audit_row("ADV-HIGH", "fam-r", 0.0, profile="adv-high"),
        ]
        history_allow = {"A": ["EXEC-E2"], "R": ["REVIEW-1"], "S": ["SUP-1"],
                         "ADV-LOW": ["ADVISORY-1"], "ADV-HIGH": ["ADVISORY-1"]}
        history = _advisory_allocate(
            history_cands, history_allow, max_credit_multiplier=1.0,
            formal_audit_families={"fam-r", "fam-s"},
            prior_pool_usage={"ADV-LOW": 20, "ADV-HIGH": 0},
            prior_audit_usage={"ADV-LOW": 0, "ADV-HIGH": 20})
        self.assertEqual(history["advisory_assignments"][0]["backend_pool_id"], "ADV-LOW")

        cost_cands = [
            _exec_row("A", "fam-a", 0.9), _exec_row("B", "fam-b", 0.6),
            _audit_row("R-A", "fam-a", 0.2), _audit_row("R-B", "fam-b", 0.5),
            _audit_row("S", "fam-c", 0.4),
            _audit_row("ADV-FREE", "fam-c", 0.0, profile="exec-B-fam-b"),
            _audit_row("ADV-PAID", "fam-c", 0.8, profile="exec-A-fam-a"),
        ]
        cost_allow = {"A": ["EXEC-E2"], "B": ["EXEC-E2"],
                      "R-A": ["REVIEW-1"], "R-B": ["REVIEW-1"], "S": ["SUP-1"],
                      "ADV-FREE": ["ADVISORY-1"], "ADV-PAID": ["ADVISORY-1"]}
        cheaper = _advisory_allocate(
            cost_cands, cost_allow, max_credit_multiplier=1.5,
            formal_audit_families={"fam-a", "fam-b", "fam-c"},
            advisory_paid_cost_cap_ratio=1.0)
        self.assertEqual(cheaper["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "A")
        self.assertEqual(cheaper["advisory_assignments"][0]["credit_multiplier"], 0.0)
        self.assertEqual(
            cheaper["selection_diagnostics"]["topology_cost"]["c_formal"], 3.6)
        self.assertEqual(
            cheaper["selection_diagnostics"]["topology_cost"]["c_tilde"], 3.6)

        cap_cands = [
            _exec_row("A", "fam-a", 0.5),
            _audit_row("R", "fam-r", 0.25), _audit_row("S", "fam-s", 0.25),
        ]
        cap_allow = {"A": ["EXEC-E2"], "R": ["REVIEW-1"], "S": ["SUP-1"],
                     "ADV-PAID": ["ADVISORY-1"], "ADV-FREE": ["ADVISORY-1"]}
        cap_kwargs = dict(max_credit_multiplier=1.0,
                          formal_audit_families={"fam-r", "fam-s"})
        exact = _advisory_allocate(
            cap_cands + [_audit_row("ADV-PAID", "fam-r", 0.20, profile="adv-paid")],
            cap_allow, **cap_kwargs)
        self.assertEqual(exact["advisory_assignments"][0]["credit_multiplier"], 0.20)
        free_alt = _advisory_allocate(
            cap_cands + [_audit_row("ADV-PAID", "fam-r", 0.30, profile="adv-paid"),
                         _audit_row("ADV-FREE", "fam-r", 0.0, profile="adv-free")],
            cap_allow, **cap_kwargs)
        self.assertEqual(free_alt["advisory_assignments"][0]["backend_pool_id"], "ADV-FREE")
        alt_cands = [
            _exec_row("A", "fam-a", 0.5), _exec_row("B", "fam-b", 0.5),
            _audit_row("R-A", "fam-a", 0.25), _audit_row("R-B", "fam-b", 0.25),
            _audit_row("S", "fam-c", 0.25),
            _audit_row("ADV-EXPENSIVE", "fam-c", 0.30, profile="exec-A-fam-a"),
            _audit_row("ADV-COMPLIANT", "fam-c", 0.10, profile="exec-B-fam-b"),
        ]
        alt_allow = {"A": ["EXEC-E2"], "B": ["EXEC-E2"],
                     "R-A": ["REVIEW-1"], "R-B": ["REVIEW-1"], "S": ["SUP-1"],
                     "ADV-EXPENSIVE": ["ADVISORY-1"], "ADV-COMPLIANT": ["ADVISORY-1"]}
        compliant = _advisory_allocate(
            alt_cands, alt_allow, max_credit_multiplier=1.0,
            formal_audit_families={"fam-a", "fam-b", "fam-c"},
            cost_balance_mode="weighted_then_cost",
            prior_exec_deficits={"B": 0.8})
        self.assertEqual(compliant["exec_assignments"]["EXEC-E2"]["backend_pool_id"],
                         "B")
        self.assertEqual(compliant["advisory_assignments"], [])

    def test_optional_vs_required_advisory_paid_cap_boundary(self):
        cap_cands = [
            _exec_row("A", "fam-a", 0.5),
            _audit_row("R", "fam-r", 0.25), _audit_row("S", "fam-s", 0.25),
        ]
        required_rows = cap_cands + [
            _audit_row("ADV-PAID", "fam-r", 0.30, profile="adv-paid")]
        required_allow = {
            "A": ["EXEC-E2"], "R": ["REVIEW-1", "REVIEW-2"],
            "S": ["SUP-1"], "ADV-PAID": ["ADVISORY-1"]}
        required_kwargs = dict(
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            pool_allowed_roles=required_allow,
            advisory_seats_enabled=True, advisory_seat_count=1,
            explicit_cost_balance_mode=True, cost_balance_mode="cost_first",
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            max_credit_multiplier=1.0)
        for entrypoint, role_key in (
                (allocator.allocate_diverse_topology, "exec_roles"),
                (allocator.allocate_package_topology, "eligible_exec_roles")):
            deficits = {"A": 0.4}
            with self.assertRaises(allocator.AllocationHoldError) as ctx:
                entrypoint(required_rows, **{role_key: ("EXEC-E2",)},
                           prior_exec_deficits=deficits, **required_kwargs)
            self.assertEqual(ctx.exception.code,
                             "advisory_paid_cost_cap_exceeded")
            self.assertEqual(deficits, {"A": 0.4})

        optional_allow = {
            "A": ["EXEC-E2"], "FREE": ["EXEC-E2"],
            "R": ["REVIEW-1"], "S": ["SUP-1"],
            "ADV-PAID": ["ADVISORY-1"]}
        optional_rows = cap_cands + [
            _exec_row("FREE", "fam-free", 0.0),
            _audit_row("ADV-PAID", "fam-r", 0.30, profile="adv-paid")]
        optional_kwargs = dict(
            audit_roles=("REVIEW-1", "SUP-1"),
            pool_allowed_roles=optional_allow,
            advisory_seats_enabled=True, advisory_seat_count=1,
            explicit_cost_balance_mode=True,
            cost_balance_mode="free_first_weighted",
            max_credit_multiplier=1.0)
        for entrypoint, role_key in (
                (allocator.allocate_diverse_topology, "exec_roles"),
                (allocator.allocate_package_topology, "eligible_exec_roles")):
            result = entrypoint(optional_rows, **{role_key: ("EXEC-E2",)},
                                **optional_kwargs)
            self.assertEqual(result["advisory_assignments"], [])
            self.assertEqual(
                result["exec_assignments"]["EXEC-E2"]["backend_pool_id"],
                "FREE")

    def test_r1_09_r2_m01_m02_m03_homogeneous_10k_sim_restart_and_four_pool_disjoint(self):
        counts = _simulate_homogeneous_two_pools()
        self.assertEqual(sum(counts.values()), 10000)
        self.assertLessEqual(abs(counts["A"] / 10000 - 4.0 / 6.0), 0.01)

        round1_cands = [_exec_row("A", "fam-a"), _audit_row("R", "fam-r"),
                        _audit_row("S", "fam-s")]
        r1 = allocator.allocate_diverse_topology(
            round1_cands, exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "SUP-1"),
            explicit_cost_balance_mode=True, cost_balance_mode="weighted_then_cost")
        self.assertEqual(r1["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "A")
        self.assertEqual(r1["eligible_competing_pools_by_seat"]["EXEC-E2"], ["A"])
        store1, delta1 = update_pool_deficits(
            None, r1["eligible_competing_pools_by_seat"]["EXEC-E2"], "A",
            {"A": 1.0, "B": 1.0}, now_ts=1000)
        self.assertEqual(delta1, {"A": 0.0})
        round2_cands = [
            _exec_row("A", "fam-a", profile="z-exec-A"),
            _exec_row("B", "fam-b", profile="a-exec-B"),
            _audit_row("R", "fam-r"), _audit_row("S", "fam-s"),
        ]
        r2 = allocator.allocate_diverse_topology(
            round2_cands, exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "SUP-1"),
            explicit_cost_balance_mode=True, cost_balance_mode="weighted_then_cost",
            prior_exec_deficits=store1)
        self.assertEqual(r2["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "B")
        competing = r2["eligible_competing_pools_by_seat"]["EXEC-E2"]
        self.assertEqual(competing, ["A", "B"])
        store2, delta2 = update_pool_deficits(
            store1, competing, "B", {"A": 1.0, "B": 1.0}, now_ts=1000)
        self.assertEqual(delta2, {"A": 0.5, "B": -0.5})
        self.assertEqual(store2["A"]["deficit"], 0.5)
        r3 = allocator.allocate_diverse_topology(
            round2_cands, exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "SUP-1"),
            explicit_cost_balance_mode=True, cost_balance_mode="weighted_then_cost",
            prior_exec_deficits=store2)
        self.assertEqual(r3["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "A")
        wrong, _ = update_pool_deficits(None, ["A", "B"], "A",
                                        {"A": 1.0, "B": 1.0}, now_ts=1000)
        wrong_after, _ = update_pool_deficits(wrong, ["A", "B"], "B",
                                              {"A": 1.0, "B": 1.0}, now_ts=1000)
        self.assertEqual(wrong_after["A"]["deficit"], 0.0)
        self.assertGreater(store2["A"]["deficit"], wrong_after["A"]["deficit"])

        four_cands = [_exec_row("A", "fam-a"), _audit_row("B", "fam-b"),
                      _audit_row("C", "fam-c"), _audit_row("D", "fam-d")]
        four_allow = {"A": ["EXEC-E2"], "B": ["REVIEW-1"], "C": ["REVIEW-1"],
                      "D": ["SUP-1"]}
        four = allocator.allocate_diverse_topology(
            four_cands, exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "SUP-1"),
            explicit_cost_balance_mode=True, cost_balance_mode="weighted_then_cost",
            pool_allowed_roles=four_allow)
        by_seat = four["eligible_competing_pools_by_seat"]
        self.assertEqual(four["eligible_competing_exec_pools"], ["A"])
        self.assertEqual(by_seat["EXEC-E2"], ["A"])
        self.assertEqual(by_seat["REVIEW-1"], ["B", "C"])
        self.assertEqual(by_seat["SUP-1"], ["D"])
        half_store, half_delta = update_pool_deficits(
            {"A": {"deficit": 1.0, "updated_at": 0}}, ["A"], "A",
            {"A": 1.0}, now_ts=86400)
        self.assertEqual(half_delta, {"A": 0.0})
        self.assertEqual(half_store["A"]["deficit"], 0.5)
        _, review_delta = update_pool_deficits(
            None, by_seat["REVIEW-1"], "B",
            {"B": 1.0, "C": 1.0, "D": 1.0}, now_ts=1000)
        self.assertEqual(review_delta, {"B": -0.5, "C": 0.5})
        self.assertEqual(review_delta.get("D", 0.0), 0.0)

    def test_r1_11_unverified_ok_does_not_impersonate_verified_pass(self):
        row = _exec_row("a", "fam-a", 0.0)
        record = {"project_id": "p", "pool": "a", "model": row["model_id"],
                  "role": "EXEC-E2", "ok": True, "verification_ok": None}
        rate, diagnostic, _ = allocator._candidate_trait_stats(row, [record], "p", None)
        self.assertEqual(rate, 0.5)
        self.assertNotEqual(rate, 1.0)
        self.assertEqual(diagnostic["sample_count"], 1)
        self.assertEqual(diagnostic["verified_sample_count"], 0)
        self.assertEqual(diagnostic["unverified_sample_count"], 1)
        self.assertIsNone(allocator._record_verification(record))
        self.assertTrue(allocator._record_effective_ok(record))

    def test_b01_dual_mode_profile_survives_p1_package_activation(self):
        profile = "dual_pool:dual_model"
        work = _exec_row("dual_pool", "fam-dual", 0.4, tier="tier_e2",
                         profile=profile)
        ask = _audit_row("dual_pool", "fam-dual", 0.4, profile=profile)
        audits = [_audit_row("R", "fam-r", 0.0), _audit_row("S", "fam-s", 0.0)]
        allowed = {"dual_pool": ["EXEC-E2"], "R": ["REVIEW-1"], "S": ["SUP-1"]}
        for order, dual_rows in (("work_first", [work, ask]),
                                 ("ask_first", [ask, work])):
            with self.subTest(order=order):
                result = allocator.allocate_package_topology(
                    audits + dual_rows, eligible_exec_roles=("EXEC-E2",),
                    audit_roles=("REVIEW-1", "SUP-1"),
                    pool_allowed_roles=allowed,
                    cost_balance_mode="free_first_weighted",
                    explicit_cost_balance_mode=True, max_credit_multiplier=1.0)
                selected = result["exec_assignments"]["EXEC-E2"]
                self.assertEqual(selected["profile_id"], profile)
                self.assertEqual(selected["permission_set_id"],
                                 "verified_isolated_worktree_write")
                audit_ids = [item["profile_id"]
                             for item in result["audit_assignments"].values()]
                standby_ids = [item["profile_id"]
                               for item in result["unoccupied_audit_standbys"]]
                self.assertNotIn(profile, audit_ids + standby_ids)

    def test_b02_default_advisory_same_origin_zero_vote_and_paid_cap(self):
        base = [
            _exec_row("E", "fam-e", 0.5),
            _audit_row("R", "fam-r", 0.25),
            _audit_row("S", "fam-s", 0.25),
        ]
        allowed = {"E": ["EXEC-E2"], "R": ["REVIEW-1"], "S": ["SUP-1"],
                   "ADV": ["ADVISORY-1"]}
        kwargs = dict(
            exec_roles=("EXEC-E2",), audit_roles=("REVIEW-1", "SUP-1"),
            pool_allowed_roles=allowed, advisory_seats_enabled=True,
            advisory_seat_count=1, max_credit_multiplier=1.0)
        free = allocator.allocate_diverse_topology(
            base + [_audit_row("ADV", "fam-e", 0.0, profile="adv-free")],
            **kwargs)
        self.assertEqual(len(free["advisory_assignments"]), 1)
        advisory = free["advisory_assignments"][0]
        self.assertEqual(advisory["role"], "ADVISORY-1")
        self.assertEqual(advisory["origin_family"], "fam-e")
        self.assertEqual(advisory["voting_weight"], 0)
        self.assertTrue(advisory["advisory_only"])

        paid = base + [_audit_row("ADV", "fam-e", 0.30, profile="adv-paid")]
        paid_result = allocator.allocate_diverse_topology(paid, **kwargs)
        self.assertEqual(paid_result["advisory_assignments"], [])
        self.assertEqual(
            paid_result["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "E")

    def test_b03_quota_low_pool_and_zero_cost_non_deficit_pressure(self):
        healthy = _exec_row("HEALTHY", "fam-e", 0.0, profile="z-healthy")
        low = _exec_row("LOW", "fam-e", 0.0, profile="a-low")
        audit = _audit_row("R", "fam-r", 0.0)
        allowed = {"HEALTHY": ["EXEC-E2"], "LOW": ["EXEC-E2"],
                   "R": ["REVIEW-1"]}
        result = allocator.allocate_diverse_topology(
            [low, healthy, audit], exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1",), pool_allowed_roles=allowed,
            quota_low_pools={"LOW"}, explicit_cost_balance_mode=True,
            cost_balance_mode="weighted_then_cost")
        self.assertEqual(
            result["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "HEALTHY")

        def score(pool, profile, weighted, mode):
            exec_row = _exec_row(pool, "fam-e", 0.0, profile=profile)
            row = allocator._topology_row(
                (exec_row, audit), 1, (), 0.2, 0.5)
            return allocator._p1_rank_score(
                row, exec_roles=("EXEC-E2",),
                weights={"HEALTHY": 1.0, "LOW": 1.0},
                prior={"HEALTHY": 0, "LOW": 5}, prior_audit={},
                q_exec={}, q_audit={}, d_exec={}, d_audit={},
                use_deficits=False, low_pools=frozenset(),
                audit_roles=("REVIEW-1",), audit_role_requirements=None,
                audit_purpose=None, credit_weighted_pressure=weighted,
                cost_balance_mode=mode)

        for weighted, mode in ((False, "weighted_then_cost"),
                               (True, "free_first_weighted")):
            with self.subTest(weighted=weighted, mode=mode):
                healthy_score = score("HEALTHY", "z-healthy", weighted, mode)
                low_score = score("LOW", "a-low", weighted, mode)
                self.assertGreater(healthy_score, low_score)

    def test_b04_cross_role_advisory_cap_does_not_hold_compliant_role(self):
        candidates = [
            _exec_row("P3", "fam-e3", 0.05, tier="tier_e3", profile="exec-p3"),
            _exec_row("P2", "fam-e2", 1.0, tier="tier_e2", profile="exec-p2"),
            _audit_row("R", "fam-r", 0.1, profile="audit-r"),
            _audit_row("S", "fam-s", 0.1, profile="audit-s"),
            _audit_row("ADV", "fam-r", 0.1, profile="advisory-paid"),
        ]
        allowed = {
            "P3": ["EXEC-E3"], "P2": ["EXEC-E2"],
            "R": ["REVIEW-1"], "S": ["SUP-1"], "ADV": ["ADVISORY-1"],
        }
        for order, roles in (("e3_first", ("EXEC-E3", "EXEC-E2")),
                             ("e2_first", ("EXEC-E2", "EXEC-E3"))):
            with self.subTest(order=order):
                result = allocator.allocate_package_topology(
                    candidates, eligible_exec_roles=roles,
                    audit_roles=("REVIEW-1", "SUP-1"),
                    pool_allowed_roles=allowed, advisory_seats_enabled=True,
                    advisory_seat_count=1, explicit_cost_balance_mode=True,
                    cost_balance_mode="weighted_then_cost",
                    max_credit_multiplier=1.5)
                self.assertEqual(result["package_routing"]["selected_role"],
                                 "EXEC-E3")
                self.assertEqual(
                    result["exec_assignments"]["EXEC-E3"]["backend_pool_id"],
                    "P3")
                self.assertEqual(result["advisory_assignments"], [])

    def test_b02_topology_sig_keeps_distinct_profiles_for_free_advisory(self):
        collision = _exec_row("E", "fam-e", 0.4, tier="tier_e2",
                              profile="profile-free")
        other = _exec_row("E", "fam-e", 0.4, tier="tier_e2",
                          profile="profile-other")
        audits = [_audit_row("R", "fam-r", 0.1, profile="audit-r"),
                  _audit_row("S", "fam-s", 0.1, profile="audit-s")]
        free = _audit_row("ADV-FREE", "fam-r", 0.0, profile="profile-free")
        paid = _audit_row("ADV-PAID", "fam-r", 0.3, profile="profile-paid")
        allowed = {
            "E": ["EXEC-E2"], "R": ["REVIEW-1"], "S": ["SUP-1"],
            "ADV-FREE": ["ADVISORY-1"], "ADV-PAID": ["ADVISORY-1"],
        }
        work_orders = (("collision_first", [collision, other]),
                       ("other_first", [other, collision]))
        adv_orders = (("free_first", [free, paid]), ("paid_first", [paid, free]))
        for work_name, work_rows in work_orders:
            for adv_name, adv_rows in adv_orders:
                with self.subTest(work=work_name, advisory=adv_name):
                    result = _advisory_allocate(
                        audits + work_rows + adv_rows, allowed,
                        max_credit_multiplier=1.0)
                    self.assertEqual(
                        result["exec_assignments"]["EXEC-E2"]["profile_id"],
                        "profile-other")
                    self.assertEqual(len(result["advisory_assignments"]), 1)
                    advisory = result["advisory_assignments"][0]
                    self.assertEqual(advisory["backend_pool_id"], "ADV-FREE")
                    self.assertEqual(advisory["profile_id"], "profile-free")
                    self.assertEqual(advisory["credit_multiplier"], 0.0)

    def test_b04_pure_advisory_and_pure_audit_boundaries(self):
        advisory = _audit_row("ADV", "fam-a", 0.0, profile="adv-only")
        result = allocator.allocate_diverse_topology(
            [advisory], exec_roles=(), audit_roles=(),
            pool_allowed_roles={"ADV": ["ADVISORY-1"]},
            prior_tainted_families=["fam-a"], advisory_seats_enabled=True,
            advisory_seat_count=1, explicit_cost_balance_mode=True,
            cost_balance_mode="weighted_then_cost",
            public_prior={"prior_version": "v1", "entries": {}})
        self.assertEqual(result["exec_assignments"], {})
        self.assertEqual(result["audit_assignments"], {})
        self.assertEqual(len(result["advisory_assignments"]), 1)
        self.assertEqual(result["advisory_assignments"][0]["profile_id"],
                         "adv-only")

        audits = [_audit_row("R", "fam-r", 0.0, profile="audit-r"),
                  _audit_row("S", "fam-s", 0.0, profile="audit-s")]
        with patch.object(allocator, "_candidate_trait_stats",
                          side_effect=AssertionError("audit treated as exec")):
            audit_result = allocator.allocate_diverse_topology(
                audits, exec_roles=(), audit_roles=("REVIEW-1", "SUP-1"),
                pool_allowed_roles={"R": ["REVIEW-1"], "S": ["SUP-1"]},
                explicit_cost_balance_mode=True,
                cost_balance_mode="weighted_then_cost",
                public_prior={"prior_version": "v1", "entries": {}})
        self.assertEqual(audit_result["exec_assignments"], {})
        self.assertEqual(
            {row["profile_id"]
             for row in audit_result["audit_assignments"].values()},
            {"audit-r", "audit-s"})

    def test_r3_b01_legacy_dual_mode_cannot_bypass_paid_advisory_cap(self):
        """Default parameters still enforce the 20% paid advisory cap on dual-mode pairs."""
        profile = "dual_pool:dual_model"
        candidates = [
            _exec_row("E", "fam-e", 0.90, profile="exec-E-fam-e"),
            _audit_row("R", "fam-r", 0.0), _audit_row("S", "fam-s", 0.0),
            _exec_row("dual_pool", "fam-e", 0.0, tier="tier_e3", profile=profile),
            _audit_row("dual_pool", "fam-e", 0.50, profile=profile),
        ]
        result = allocator.allocate_package_topology(
            candidates, eligible_exec_roles=("EXEC-E1", "EXEC-E2", "EXEC-E3"),
            min_exec_rank=2, audit_roles=("REVIEW-1", "SUP-1"),
            advisory_seats_enabled=True, advisory_seat_count=1,
            max_credit_multiplier=1.0)
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E2")
        self.assertEqual(
            result["exec_assignments"]["EXEC-E2"]["backend_pool_id"], "E")
        self.assertEqual(result["advisory_assignments"], [])

    def test_r3_b02_p1_shortage_digest_matches_dispatch_combo_snapshot(self):
        """P1 shortage resolution uses the same combo candidate pool as dispatch_seats."""
        profile = "D:m_d"
        candidates = [
            _exec_row("E1", "fam-e1", 0.2, tier="tier_e2", profile="exec-E1-fam-e1"),
            _exec_row("E2", "fam-e2", 0.3, tier="tier_e2", profile="exec-E2-fam-e2"),
            _exec_row("D", "fam-d", 0.1, tier="tier_e2", profile=profile),
            _audit_row("D", "fam-d", 0.0, tier="tier_e1", profile=profile),
            _audit_row("R", "fam-r", 0.1), _audit_row("S", "fam-s", 0.1),
            _audit_row("T", "fam-t", 0.1),
            _audit_row("ADV", "fam-e1", 0.0, profile="adv-free"),
        ]
        allowed = {
            "E1": ["EXEC-E2"], "E2": ["EXEC-E2"], "D": ["EXEC-E2", "ADVISORY-1"],
            "R": ["REVIEW-1", "REVIEW-2"], "S": ["SUP-1"],
            "T": ["SUP-1", "SUP-2"], "ADV": ["ADVISORY-1"],
        }
        result = allocator.allocate_package_topology(
            candidates, eligible_exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1", "SUP-2"),
            pool_allowed_roles=allowed, advisory_seats_enabled=True,
            advisory_seat_count=1,
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            prior_exec_deficits={}, max_credit_multiplier=1.0)
        qsr = result["quorum_shortage_resolution"]
        self.assertTrue(qsr["triggered"])
        exec_row = next(iter(result["exec_assignments"].values()))
        combo = allocator._combo_candidates(
            candidates, exec_row["profile_id"], frozenset())
        pool = allocator._prepare_pool(
            allocator._ensure_generation_ranks(combo), 1000, 1.0,
            frozenset(), frozenset(), None,
            cost_balance_mode="weighted_then_cost")
        expected = allocator._snapshot_digest(
            pool, sorted(qsr["tainted_families"] or ()))
        self.assertEqual(qsr["capability_snapshot_digest"], expected)
        base_kwargs = {"now_ts": 1000, "max_credit_multiplier": 1.0,
                       "denylisted_models": (), "denylisted_profiles": (),
                       "cost_balance_mode": "weighted_then_cost"}
        snapshot = dispatch_seats._build_shortage_capability_snapshot(
            result, candidates, base_kwargs,
            {"cost_balance_mode": "weighted_then_cost"},
            package={"purpose": "work"})
        self.assertEqual(snapshot["capability_snapshot_digest"], expected)

    def test_r3_b03_weighted_then_cost_keeps_compliant_paid_advisory(self):
        """Compliant paid advisory competes on deficits; over-cap paid is still blocked."""
        base = _audit_row("R", "fam-r", 0.5, profile="audit-r")
        free = _audit_row("ADV-FREE", "fam-free", 0.0, profile="adv-free")
        paid_ok = _audit_row("ADV-OK", "fam-paid-ok", 0.20, profile="adv-ok")
        paid_over = _audit_row("ADV-OVER", "fam-paid-over", 0.21, profile="adv-over")
        kwargs = dict(count=1, formal_expected_cost=1.0,
                      cost_balance_mode="weighted_then_cost",
                      ranking_preference="capability_first",
                      same_origin_only=False,
                      prior_audit_deficits={"ADV-OK": 1.0})
        chosen = allocator.select_advisory_seats(
            [base, free, paid_ok, paid_over], **kwargs)
        self.assertEqual(chosen[0]["profile_id"], "adv-ok")
        fallback = allocator.select_advisory_seats(
            [base, free, paid_over], **kwargs)
        self.assertEqual(fallback[0]["profile_id"], "adv-free")
        with self.assertRaises(allocator.AllocationHoldError) as ctx:
            allocator.select_advisory_seats([base, paid_over], **kwargs)
        self.assertEqual(ctx.exception.code, "advisory_paid_cost_cap_exceeded")

    def test_m03_family_set_rejects_empty_comma_segment(self):
        for value in ("fam-a,,fam-b", ["fam-a,,fam-b"]):
            with self.subTest(value=value), self.assertRaises(
                    SelectionPolicyError) as ctx:
                allocator._family_set(value)
            self.assertEqual(ctx.exception.code, "invalid_family_token")
        with self.assertRaises(SelectionPolicyError) as ctx:
            allocator.select_advisory_seats([], tainted_families=["fam-a,,fam-b"])
        self.assertEqual(ctx.exception.code, "invalid_family_token")


class MultiExecPrecisionTests(unittest.TestCase):
    def test_joint_probabilities_and_nominal_exec_cost(self):
        rows = [_exec_row("A", "fa", 0.0), _exec_row("B", "fb", 0.8),
                _exec_row("C", "fc", 0.1)]
        probabilities = {"A": 0.8, "B": 0.5, "C": 0.25}
        def stats(candidate, *args, **kwargs):
            return probabilities[candidate["backend_pool_id"]], {}, []
        with patch.object(allocator, "_candidate_trait_stats", side_effect=stats):
            for count, expected in ((2, 0.4), (3, 0.1)):
                selected = tuple(rows[:count])
                result = allocator._p1_topology_rows(
                    [selected], rows, count, set(), set(), {"public_prior": {}},
                    allocator._p1_params({}))[0]
                self.assertAlmostEqual(result["c_e"], sum(r["credit_multiplier"] for r in selected))
                self.assertAlmostEqual(result["c_formal"], result["formal_cost"] / expected)

    def test_free_bucket_and_cost_first_have_distinct_domains(self):
        free = (_exec_row("A", "fa", 0.0), _exec_row("B", "fb", 0.0),
                _audit_row("R", "fr", 0.8))
        mixed = (_exec_row("C", "fc", 0.0), _exec_row("D", "fd", 0.8),
                 _audit_row("S", "fs", 0.0))
        paid = (_exec_row("E", "fe", 0.1), _exec_row("F", "ff", 0.1),
                _audit_row("T", "ft", 0.0))
        rows = [allocator._topology_row(t, 2, (), 0.2, 1.0)
                for t in (free, mixed, paid)]
        self.assertEqual(allocator._p1_band(rows, "cost_first", 0.0, 0.0), [rows[2]])
        self.assertEqual(allocator._p1_band(rows, "free_first_weighted", 0.0, 0.0), [rows[0]])
        self.assertEqual(allocator._p1_band(rows[1:], "free_first_weighted", 0.0, 0.0), [rows[2]])

    def test_pure_audit_public_entry_uses_inherited_exec_cost(self):
        formal = _audit_row("R", "fr", 0.1)
        advisory = _audit_row("A", "fa", 0.2)
        kwargs = dict(exec_roles=(), audit_roles=("REVIEW-1",),
                      pool_allowed_roles={"R": ["REVIEW-1"], "A": ["ADVISORY-1"]},
                      prior_tainted_families=frozenset({"fa"}),
                      advisory_seats_enabled=True, advisory_seat_count=1,
                      cost_balance_mode="cost_first", explicit_cost_balance_mode=True)
        result = allocator.allocate_diverse_topology(
            [formal, advisory], inherited_exec_cost=1.0, **kwargs)
        self.assertEqual(len(result["advisory_assignments"]), 1)
        self.assertAlmostEqual(result["selection_diagnostics"]["topology_cost"]["c_formal"], 1.1)
        result = allocator.allocate_diverse_topology(
            [formal, advisory], formal_expected_cost=1.1, **kwargs)
        self.assertEqual(len(result["advisory_assignments"]), 1)
        result = allocator.allocate_diverse_topology([formal, advisory], **kwargs)
        self.assertEqual(result["advisory_assignments"], [])

    def test_zero_exec_probability_and_inherited_cap(self):
        formal = _audit_row("R", "fr", 0.1)
        advisory = _audit_row("A", "fa", 0.2)
        fwd = {"advisory_seats_enabled": True, "advisory_seat_count": 1,
               "inherited_exec_cost": 1.0, "cost_balance_mode": "cost_first"}
        row = allocator._p1_topology_rows(
            [(formal,)], [formal, advisory], 0, {"fa"}, set(), fwd,
            allocator._p1_params({}))[0]
        self.assertEqual(allocator._p1_exec_probability((formal,), 0, fwd), 1.0)
        self.assertAlmostEqual(row["c_e"], 0.0)
        self.assertAlmostEqual(row["c_formal"], 1.1)
        self.assertEqual(row["advisory"][0]["profile_id"], advisory["profile_id"])
        self.assertEqual(allocator._p1_inherited_formal_cost((formal,), 0,
                         {"formal_expected_cost": 2.0}), 2.0)
        self.assertEqual(allocator._p1_band([row], "free_first_weighted", 0, 0), [row])


if __name__ == "__main__":
    unittest.main()
