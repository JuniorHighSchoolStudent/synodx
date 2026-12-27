import unittest

from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology, allocate_package_topology, execution_rank, normalize_discovered_catalog
from synodx.policy.quorum.dispatch_roster_audit import audit_preferred_roster_skips


FAMILY_MAP = {f"model_{i}": f"f{i}" for i in range(1, 8)}


def entry(profile, family, *, model="exec", pool=None, tier="tier_e1",
          permission="verified_isolated_worktree_write", evidence="verified_isolated_write",
          available=True, quota=False, expiry=2000, cost=0.2,
          handshake=True, effort="high"):
    return {
        "profile_id": profile, "runtime_id": "runtime", "model_id": model,
        "permission_set_id": permission, "origin_family": family,
        "backend_pool_id": pool or profile, "tier": tier,
        "evidence_tier": evidence, "handshake_passed": handshake,
        "available": available, "quota_exhausted": quota,
        "expires_at": expiry, "credit_multiplier": cost,
        "supported_efforts": [effort],
    }


def topology(audit_families, exec_entries, audit_pool_map=None):
    audit_pool_map = audit_pool_map or {}
    rows = list(exec_entries)
    for family in audit_families:
        rows.append(entry(f"audit_{family}", family, model="audit",
                          tier="tier_s", permission="readonly_zero_shell_zero_write",
                          evidence="verified_readonly_invocation",
                          pool=audit_pool_map.get(family)))
    return rows


def work_row(profile, family, *, tier="tier_e1", pool=None, cost=0.2, model=None):
    return entry(profile, family, model=model or f"m_{profile}", pool=pool, tier=tier,
                 permission="verified_isolated_worktree_write",
                 evidence="verified_isolated_write", cost=cost)


def ask_row(profile, family, *, tier="tier_s1", pool=None, cost=0.2, model=None):
    return entry(profile, family, model=model or f"a_{profile}", pool=pool, tier=tier,
                 permission="readonly_zero_shell_zero_write",
                 evidence="verified_readonly_invocation", cost=cost)


def audit_rows(families, *, tier="tier_s1"):
    return [ask_row(f"audit_{family}", family, tier=tier) for family in families]


def telemetry(project_id, pool, model, ok, index, ts, role="EXEC-E1"):
    return {
        "project_id": project_id, "pool": pool, "model": model, "role": role,
        "ok": ok, "dispatch_id": f"d{index}", "attempt_index": 1, "ts": ts,
    }


def sample_record(project_id, pool, model, ok, *, ts, dispatch_id="d1",
                  attempt_index=1, role="EXEC-E1", **extra):
    return {
        "project_id": project_id, "pool": pool, "model": model, "role": role,
        "ok": ok, "dispatch_id": dispatch_id, "attempt_index": attempt_index,
        "ts": ts, **extra,
    }


def _tier_mismatches(diagnostics, model_id=None):
    return [
        item for item in diagnostics.get("filtered_out", [])
        if "tier_mismatch" in item.get("reasons", [])
        and (model_id is None or item.get("model_id") == model_id)
    ]


class CapabilityDiscoveryAllocatorTests(unittest.TestCase):
    def test_normalization_and_sibling_efforts(self):
        raw = [
            {"runtime_id": "r", "exact_model_id": "model_1", "permission_set_id": "p",
             "declared_family": "alias", "tier": "tier_e1", "backend_pool_id": "shared",
             "supported_efforts": ["low"], "profile_id": "low"},
            {"runtime_id": "r", "model_id": "model_2", "permission_set_id": "p",
             "origin_family": "ignored", "tier": "tier_e1", "backend_pool_id": "shared",
             "supported_efforts": ["high"], "profile_id": "high"},
        ]
        normalized = normalize_discovered_catalog(raw, family_map={"model_1": "family_a", "model_2": "family_b"})
        self.assertEqual([row["profile_id"] for row in normalized], ["high", "low"])
        self.assertEqual(normalized[0]["origin_family"], "family_b")
        self.assertEqual(normalized[1]["model_id"], "model_1")
        self.assertEqual(normalized[1]["exact_model_id"], "model_1")
        self.assertEqual(normalized[0]["backend_pool_id"], normalized[1]["backend_pool_id"])
        self.assertEqual(normalized[1]["supported_efforts"], ("low",))
        self.assertIsNone(normalized[0]["available"])
        self.assertIsNone(normalized[0]["quota_exhausted"])
        self.assertIsNone(normalized[0]["expires_at"])
        self.assertIsNone(normalized[0]["credit_multiplier"])
        implicit = [
            {"runtime_id": "r", "model_id": "model_1", "permission_set_id": "p",
             "tier": "tier_e1", "supported_efforts": ["low"]},
            {"runtime_id": "r", "model_id": "model_1", "permission_set_id": "p",
             "tier": "tier_e1", "supported_efforts": ["high"]},
        ]
        auto_ids = {row["profile_id"] for row in normalize_discovered_catalog(
            implicit, family_map={"model_1": "family_a"})}
        self.assertEqual(len(auto_ids), 2)
        with self.assertRaisesRegex(ValueError, "duplicate_profile_id"):
            normalize_discovered_catalog([raw[0], dict(raw[0])], family_map={"model_1": "f"})
        bad = dict(raw[0], profile_id="bad", declared_family="unknown")
        with self.assertRaisesRegex(ValueError, "origin_family_unknown"):
            normalize_discovered_catalog([bad], family_map={})

    def test_eligibility_fails_closed(self):
        base = entry("ok", "f1")
        invalid = []
        for value in (None, 0, False):
            invalid.append(dict(base, profile_id=f"handshake_{value}", handshake_passed=value))
        for value in (None, False):
            row = dict(base, profile_id=f"available_{value}", available=value)
            invalid.append(row)
        invalid.extend([
            dict(base, profile_id="quota_none", quota_exhausted=None),
            dict(base, profile_id="quota_true", quota_exhausted=True),
            dict(base, profile_id="expiry_bool", expires_at=True),
            dict(base, profile_id="expiry_old", expires_at=1000),
            dict(base, profile_id="cost_bool", credit_multiplier=True),
            dict(base, profile_id="cost_high", credit_multiplier=0.9),
            dict(base, profile_id="family_unknown", origin_family="unknown"),
            dict(base, profile_id="pool_unknown", backend_pool_id="unknown"),
            dict(base, profile_id="wrong_permission", permission_set_id="readonly_zero_shell_zero_write"),
            dict(base, profile_id="wrong_evidence", evidence_tier="observed_catalog"),
        ])
        missing_handshake = dict(base, profile_id="handshake_missing")
        del missing_handshake["handshake_passed"]
        invalid.append(missing_handshake)
        missing_available = dict(base, profile_id="available_missing")
        del missing_available["available"]
        invalid.append(missing_available)
        for row in invalid:
            with self.subTest(profile=row["profile_id"]):
                with self.assertRaises(AllocationHoldError):
                    allocate_diverse_topology(topology(["a", "b", "c"], [row]))

    def test_shared_backend_load_balancing(self):
        exec_rows = [entry(f"e{i}", f"f{i}", pool="pool_shared" if i <= 4 else f"pool_{i-4}")
                     for i in range(1, 8)]
        audit_families = ["f1", "f2", "f3", "f4", "f5", "f6", "f7"]
        rows = topology(audit_families, exec_rows,
                        audit_pool_map={f"f{i}": ("pool_shared" if i <= 4 else f"pool_{i-4}")
                                        for i in range(1, 8)})
        result = allocate_diverse_topology(rows)
        usage = result["backend_pool_usage"]
        self.assertEqual(len(usage), 4)
        self.assertEqual(usage["pool_shared"], 3)
        standbys = result["unoccupied_audit_standbys"]
        loads = [usage.get(item["backend_pool_id"], 0) for item in standbys]
        self.assertEqual(loads, sorted(loads))

    def test_backend_pool_cap_enforcement(self):
        audits = ["a", "b", "c", "d", "e", "f"]
        separate = [entry(f"e{i}", f"x{i}", pool=f"pool{i}") for i in range(1, 4)]
        result = allocate_diverse_topology(topology(audits, separate), max_per_backend_pool=1)
        self.assertEqual(max(result["backend_pool_usage"].values()), 1)
        shared = [entry(f"s{i}", f"x{i}", pool="one") for i in range(1, 4)]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(topology(audits, shared), max_per_backend_pool=1)
        self.assertEqual(caught.exception.code, "backend_pool_capacity_exceeded")
        with self.assertRaisesRegex(ValueError, "max_per_backend_pool_invalid"):
            allocate_diverse_topology(topology(audits, separate), max_per_backend_pool=0)

    def test_joint_search_preserves_quorum(self):
        audits = ["f1", "f2", "f3", "f4"]
        exec_rows = [
            entry("cheap_f1", "f1", tier="tier_e1", cost=0.1),
            entry("costly_f2", "f2", tier="tier_e1", cost=0.2),
            entry("only_f2_e2", "f2", tier="tier_e2", cost=0.1),
        ]
        result = allocate_diverse_topology(
            topology(audits, exec_rows), exec_roles=("EXEC-E1", "EXEC-E2"),
            audit_roles=("REVIEW-SPEC", "REVIEW-QUALITY", "SUP"),
        )
        self.assertEqual(tuple(item["profile_id"] for item in result["exec_assignments"].values()),
                         ("costly_f2", "only_f2_e2"))
        self.assertEqual(result["tainted_families"], frozenset({"f2"}))
        self.assertEqual({item["origin_family"] for item in result["audit_assignments"].values()},
                         {"f1", "f3", "f4"})

    def test_exec_seats_require_distinct_profiles(self):
        exec_rows = [
            entry("sib_cheap", "f_shared", pool="pool_exec", cost=0.1),
            entry("sib_mid", "f_shared", pool="pool_exec", cost=0.2),
            entry("sib_high", "f_shared", pool="pool_exec", cost=0.3),
        ]
        result = allocate_diverse_topology(topology(["a", "b", "c"], exec_rows))
        self.assertEqual({item["profile_id"] for item in result["exec_assignments"].values()},
                         {"sib_cheap", "sib_mid", "sib_high"})
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(topology(["a", "b", "c"], exec_rows[:2]))
        self.assertEqual(caught.exception.code, "execution_pool_starved_or_quorum_conflict")

    def test_hold_errors_and_unknown_role(self):
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(topology(["a", "b"], [entry("e", "x")]))
        self.assertEqual(caught.exception.code, "insufficient_cross_family_audit_pool")
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(topology(["a", "b", "c"], []))
        self.assertEqual(caught.exception.code, "execution_pool_starved_or_quorum_conflict")
        with self.assertRaisesRegex(ValueError, "unknown_exec_role"):
            allocate_diverse_topology(topology(["a", "b", "c"], []), exec_roles=("EXEC-X",))


class PackageTopologyTests(unittest.TestCase):
    def test_execution_rank_mapping(self):
        self.assertEqual(execution_rank("tier_e1"), 3)
        self.assertEqual(execution_rank("tier_e2"), 2)
        self.assertEqual(execution_rank("tier_e3"), 1)
        self.assertEqual(execution_rank("tier_s1"), 3)
        self.assertEqual(execution_rank("tier_s2"), 2)
        self.assertEqual(execution_rank("tier_s3"), 1)
        self.assertEqual(execution_rank("tier_unknown"), 0)
        self.assertEqual(execution_rank(None), 0)

    def test_package_request_validation(self):
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology([], eligible_exec_roles=None)
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology([], eligible_exec_roles=("EXEC-E1",), purpose="bogus")
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                [], eligible_exec_roles=("EXEC-E1",), exec_roles=("EXEC-E1",))
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology([], eligible_exec_roles=("EXEC-E1", "EXEC-E1"))
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology([], eligible_exec_roles=())
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                [], eligible_exec_roles=("EXEC-E1",), purpose="plan")
        with self.assertRaisesRegex(ValueError, "min_exec_rank_invalid"):
            allocate_package_topology(
                [], eligible_exec_roles=("EXEC-E1",), min_exec_rank=9)

    def test_role_follows_capability_and_pool(self):
        audits = audit_rows(["f1", "f2", "f3", "f4"])
        heavy = audits + [work_row("heavy", "f_heavy", tier="tier_e1",
                                   pool="pool_heavy", cost=0.3)]
        first = allocate_package_topology(
            heavy, eligible_exec_roles=("EXEC-E1", "EXEC-E2", "EXEC-E3"))
        self.assertEqual(first["exec_assignments"]["EXEC-E1"]["profile_id"], "heavy")
        self.assertEqual(first["package_routing"]["selected_role"], "EXEC-E1")
        light = audits + [work_row("light", "f_light", tier="tier_e3",
                                   pool="pool_light", cost=0.3)]
        second = allocate_package_topology(light, eligible_exec_roles=("EXEC-E3",))
        self.assertEqual(second["exec_assignments"]["EXEC-E3"]["profile_id"], "light")
        self.assertEqual(second["package_routing"]["selected_role"], "EXEC-E3")

    def test_legitimate_free_beats_extreme_weight(self):
        audits = audit_rows(["f1", "f2", "f3", "f4"])
        rows = audits + [
            work_row("free_e1", "f_free", tier="tier_e1", pool="free_pool", cost=0.0),
            work_row("paid_e1", "f_paid", tier="tier_e1", pool="paid_pool", cost=0.5),
        ]
        result = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",), cost_balance_mode="free_first_weighted",
            pool_usage_weights={"free_pool": 0.001, "paid_pool": 100.0})
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "free_e1")
        self.assertEqual(
            result["package_routing"]["candidates"][0]["reason"], "selected")

    def test_low_capability_unknown_cost_and_audit_conflict_excluded(self):
        audits = audit_rows(["f1", "f2", "f3", "f4"])
        low = audits + [work_row("low", "f_low", tier="tier_e3", pool="p", cost=0.1)]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                low, eligible_exec_roles=("EXEC-E1",), min_exec_rank=3)
        unknown = audits + [work_row("unknown_cost", "f_low", tier="tier_e1",
                                     pool="p", cost=None)]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(unknown, eligible_exec_roles=("EXEC-E1",))
        same_family = audit_rows(["f1", "f2", "f3"]) + [
            work_row("self_exec", "f1", tier="tier_e1", pool="p", cost=0.1)]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(same_family, eligible_exec_roles=("EXEC-E1",))

    def test_failed_attempts_exclude_role_and_profile(self):
        audits = audit_rows(["f1", "f2", "f3", "f4"])
        rows = audits + [
            work_row("free_failed", "f_a", tier="tier_e3", pool="free", cost=0.0),
            work_row("paid_ok", "f_b", tier="tier_e1", pool="paid", cost=0.4),
        ]
        result = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1", "EXEC-E3"),
            cost_balance_mode="free_first_weighted",
            failed_attempts=(("EXEC-E3", "free_failed"),))
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "paid_ok")
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E1")
        only_failed = audits + [work_row(
            "free_failed", "f_a", tier="tier_e3", pool="free", cost=0.0)]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                only_failed, eligible_exec_roles=("EXEC-E3",),
                failed_attempts=(("EXEC-E3", "free_failed"),))

    def test_rework_telemetry_changes_same_tier_decision(self):
        audits = audit_rows(["f1", "f2", "f3", "f4"])
        rows = audits + [
            work_row("bad", "f_bad", tier="tier_e1", pool="pool_bad", cost=0.2,
                     model="model_bad"),
            work_row("good", "f_good", tier="tier_e1", pool="pool_good", cost=0.2,
                     model="model_good"),
        ]
        base = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",), cost_balance_mode="free_first_weighted",
            project_id="proj")
        self.assertEqual(base["exec_assignments"]["EXEC-E1"]["profile_id"], "bad")
        records = [
            telemetry("proj", "pool_bad", "model_bad", False, i, 100 + i)
            for i in range(4)
        ]
        records.extend(
            telemetry("proj", "pool_good", "model_good", True, i, 200 + i)
            for i in range(4))
        changed = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",), cost_balance_mode="free_first_weighted",
            project_id="proj", recent_records=records)
        self.assertEqual(changed["exec_assignments"]["EXEC-E1"]["profile_id"], "good")
        self.assertEqual(changed["package_routing"]["sample_count"], 4)

    def test_plan_prefers_flagship_capability_over_price(self):
        rows = [
            ask_row("plan_smart", "f_smart", pool="p_smart", cost=0.8, model="m_smart"),
            ask_row("plan_cheap", "f_cheap", pool="p_cheap", cost=0.1, model="m_cheap"),
        ]
        prior = {"prior_version": "v1", "entries": {
            "m_smart": {"benchmark_scores": {"coding": 90}},
            "m_cheap": {"benchmark_scores": {"coding": 40}},
        }}
        result = allocate_package_topology(
            rows, eligible_exec_roles=(), purpose="plan", public_prior=prior)
        self.assertEqual(result["audit_assignments"]["PLAN"]["profile_id"], "plan_smart")
        self.assertEqual(result["package_routing"]["selected_role"], "PLAN")
        self.assertEqual(result["package_routing"]["prior_version"], "v1")
        self.assertFalse(result["exec_assignments"])

    def test_plan_holds_without_flagship(self):
        rows = [ask_row("plan_mid", "f1", tier="tier_s", pool="p")]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(rows, eligible_exec_roles=(), purpose="plan")

    def test_dual_mode_profile_is_deduplicated(self):
        audits = audit_rows(["f1", "f2", "f3"])
        dual = [
            work_row("dual", "f_dual", tier="tier_e1", pool="dual_pool",
                     cost=0.0, model="dual_model"),
            ask_row("dual", "f_dual", tier="tier_s1", pool="dual_pool",
                    cost=0.0, model="dual_model"),
        ]
        result = allocate_package_topology(
            audits + dual, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted")
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "dual")
        audit_profiles = [item["profile_id"] for item in result["audit_assignments"].values()]
        self.assertNotIn("dual", audit_profiles)
        plan = allocate_package_topology(dual, eligible_exec_roles=(), purpose="plan")
        self.assertEqual(plan["audit_assignments"]["PLAN"]["permission_set_id"],
                         "readonly_zero_shell_zero_write")

    def test_dual_mode_profile_explicit_role_binding_selects_unique_work_seat(self):
        profile = "dual_pool:dual_model"
        work = work_row(profile, "f_dual", tier="tier_e1", pool="dual_pool",
                        cost=0.4, model="dual_model")
        ask = ask_row(profile, "f_dual", tier="tier_s1", pool="dual_pool",
                      cost=0.4, model="dual_model")
        other = work_row("free_exec", "f_free", tier="tier_e1", pool="free_pool",
                         cost=0.0, model="free_model")
        orders = (("work_first", [work, ask]), ("ask_first", [ask, work]))
        for order, dual_rows in orders:
            for binding in (profile, f"profile:{profile}"):
                with self.subTest(order=order, binding=binding):
                    result = allocate_package_topology(
                        audit_rows(["f1", "f2", "f3"]) + [other] + dual_rows,
                        eligible_exec_roles=("EXEC-E1",),
                        cost_balance_mode="free_first_weighted",
                        role_model_bindings={"EXEC-E1": binding})
                    self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E1")
                    selected = result["exec_assignments"]["EXEC-E1"]
                    self.assertEqual(selected["profile_id"], profile)
                    self.assertEqual(selected["permission_set_id"],
                                     "verified_isolated_worktree_write")
                    audit_ids = [item["profile_id"]
                                 for item in result["audit_assignments"].values()]
                    standby_ids = [item["profile_id"]
                                   for item in result["unoccupied_audit_standbys"]]
                    self.assertNotIn(profile, audit_ids + standby_ids)

    def test_package_routing_shape_has_no_private_fields(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [work_row("e", "f_e", pool="p", cost=0.1)]
        routing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",))["package_routing"]
        self.assertEqual(routing["purpose"], "work")
        self.assertEqual(routing["eligible_exec_roles"], ["EXEC-E1"])
        self.assertEqual(routing["selected_role"], "EXEC-E1")
        for candidate in routing["candidates"]:
            self.assertEqual(set(candidate),
                             {"role", "profile_id", "credit_multiplier", "reason"})
        self.assertIn("prior_version", routing)
        self.assertIn("sample_count", routing)

    def test_recent_success_dedupes_after_time_order(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [
            work_row("cand_a", "f_a", tier="tier_e1", pool="pool_a", cost=0.2,
                     model="model_a"),
            work_row("cand_b", "f_b", tier="tier_e1", pool="pool_b", cost=0.2,
                     model="model_b"),
        ]
        failed = sample_record("proj", "pool_a", "model_a", False, ts=2,
                               semantic_state="failed")
        succeeded = sample_record("proj", "pool_a", "model_a", True, ts=3,
                                  semantic_state="ok")
        for records in ([failed, succeeded], [succeeded, failed]):
            with self.subTest(order=[item["ok"] for item in records]):
                routing = allocate_package_topology(
                    rows, eligible_exec_roles=("EXEC-E1",),
                    cost_balance_mode="free_first_weighted", project_id="proj",
                    recent_records=records)["package_routing"]
                self.assertEqual(routing["candidates"][0]["profile_id"], "cand_a")
                self.assertEqual(routing["candidates"][0]["reason"], "selected")
                self.assertEqual(routing["sample_count"], 1)
                self.assertEqual(routing["p0"], 0.5)
                self.assertIsNone(routing["public_coding_score"])
                self.assertTrue(routing["p0_fallback_reason"])

    def test_recent_samples_filter_and_public_score_diagnostics(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [work_row("probe", "f_probe", tier="tier_e1",
                                  pool="pool_probe", cost=0.2, model="model_probe")]
        prior = {"prior_version": "v1", "entries": {
            "model_probe": {"benchmark_scores": {"coding": 80}}}}
        records = [
            sample_record("proj", "pool_probe", "model_probe", True, ts=1,
                          cancelled=True),
            sample_record("proj", "pool_probe", "model_probe", True, ts=2,
                          semantic_state="not_started"),
            sample_record("proj", "pool_probe", "model_probe", True, ts=3,
                          role="REVIEW-1"),
            sample_record("other", "pool_probe", "model_probe", True, ts=4),
            sample_record("proj", "other_pool", "model_probe", True, ts=5),
            sample_record("proj", "pool_probe", "other_model", True, ts=6),
            sample_record("proj", "pool_probe", "model_probe", False, ts=7),
        ]
        routing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records, public_prior=prior)["package_routing"]
        self.assertEqual(routing["sample_count"], 1)
        self.assertEqual(routing["p0"], 0.8)
        self.assertEqual(routing["public_coding_score"], 0.8)
        self.assertIsNone(routing["p0_fallback_reason"])
        missing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id=None,
            recent_records=records, public_prior=prior)["package_routing"]
        self.assertEqual(missing["sample_count"], 0)
        many = [sample_record("proj", "pool_probe", "model_probe", True, ts=ts,
                              dispatch_id=f"d{ts}")
                for ts in range(101)]
        capped = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=many)["package_routing"]
        self.assertEqual(capped["sample_count"], 100)

    def test_recent_cancelled_status_excluded_and_normal_samples_preserved(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [
            work_row("cand_a", "f_a", tier="tier_e1", pool="pool_a", cost=0.2,
                     model="model_a"),
            work_row("cand_b", "f_b", tier="tier_e1", pool="pool_b", cost=0.2,
                     model="model_b"),
        ]
        baseline = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj")["package_routing"]
        self.assertEqual(baseline["selected_role"], "EXEC-E1")
        self.assertEqual(baseline["candidates"][0]["profile_id"], "cand_a")
        self.assertEqual(baseline["candidates"][0]["reason"], "selected")
        for status in ("cancelled", "canceled"):
            for ok in (True, False):
                record = sample_record("proj", "pool_a", "model_a", ok, ts=10,
                                       status=status)
                with self.subTest(status=status, ok=ok):
                    routing = allocate_package_topology(
                        rows, eligible_exec_roles=("EXEC-E1",),
                        cost_balance_mode="free_first_weighted", project_id="proj",
                        recent_records=[record])["package_routing"]
                    self.assertEqual(routing["sample_count"], 0)
                    self.assertEqual(routing, baseline)
        cancelled = [
            sample_record("proj", "pool_a", "model_a", True, ts=10,
                          dispatch_id="c1", status="cancelled"),
            sample_record("proj", "pool_a", "model_a", False, ts=11,
                          dispatch_id="c2", status="canceled"),
        ]
        failure = sample_record("proj", "pool_a", "model_a", False, ts=12,
                                dispatch_id="d1")
        failed_routing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=[*cancelled, failure])["package_routing"]
        self.assertEqual(failed_routing["selected_role"], "EXEC-E1")
        entries = {item["profile_id"]: item["reason"]
                   for item in failed_routing["candidates"]}
        self.assertEqual(entries["cand_b"], "selected")
        self.assertEqual(entries["cand_a"], "not_selected")
        single = audits + [rows[3]]
        success = sample_record("proj", "pool_a", "model_a", True, ts=13,
                                dispatch_id="s1")
        success_routing = allocate_package_topology(
            single, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=[*cancelled, failure, success])["package_routing"]
        self.assertEqual(success_routing["sample_count"], 2)

    def test_plan_qualification_precedes_comparability_and_ranking(self):
        rows = [
            ask_row("plan_smart", "f_smart", pool="p_smart", cost=0.8, model="m_smart"),
            ask_row("plan_cheap", "f_cheap", pool="p_cheap", cost=0.1, model="m_cheap"),
            dict(ask_row("plan_exhausted", "f_exhausted", pool="p_exhausted",
                         cost=0.05, model="m_exhausted"), quota_exhausted=True),
        ]
        prior = {"prior_version": "v1", "entries": {
            "m_smart": {"benchmark_scores": {"coding": 90}},
            "m_cheap": {"benchmark_scores": {"coding": 40}},
        }}
        result = allocate_package_topology(
            rows, eligible_exec_roles=(), purpose="plan", public_prior=prior)
        self.assertEqual(result["audit_assignments"]["PLAN"]["profile_id"], "plan_smart")
        entries = {item["profile_id"]: item["reason"]
                   for item in result["package_routing"]["candidates"]}
        self.assertEqual(entries["plan_smart"], "selected")
        self.assertIn("plan_exhausted", entries)
        self.assertNotEqual(entries["plan_exhausted"], "selected")
        budgeted = allocate_package_topology(
            rows, eligible_exec_roles=(), purpose="plan", public_prior=prior,
            max_credit_multiplier=0.5)
        self.assertEqual(budgeted["audit_assignments"]["PLAN"]["profile_id"], "plan_cheap")
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                [rows[2]], eligible_exec_roles=(), purpose="plan", public_prior=prior)

    def test_failed_dual_mode_profile_removed_from_all_seats(self):
        dual = [
            work_row("dual_failed", "f_dual", tier="tier_e1", pool="dual_pool",
                     cost=0.0, model="dual_model"),
            ask_row("dual_failed", "f_dual", tier="tier_s1", pool="dual_pool",
                    cost=0.0, model="dual_model"),
        ]
        other = work_row("ok_exec", "f_ok", tier="tier_e1", pool="ok_pool",
                         cost=0.3, model="ok_model")
        failed = (("EXEC-E3", "dual_failed"),)
        roles = ("EXEC-E1", "EXEC-E3")
        result = allocate_package_topology(
            audit_rows(["f1", "f2", "f3"]) + dual + [other],
            eligible_exec_roles=roles, cost_balance_mode="free_first_weighted",
            failed_attempts=failed)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"], "ok_exec")
        assigned = [*result["exec_assignments"].values(),
                    *result["audit_assignments"].values(),
                    *result["unoccupied_audit_standbys"]]
        self.assertTrue(all(item["profile_id"] != "dual_failed" for item in assigned))
        self.assertTrue(all(item.get("model_id") != "dual_model" for item in assigned))
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                audit_rows(["f1", "f2"]) + dual + [other],
                eligible_exec_roles=roles,
                cost_balance_mode="free_first_weighted", failed_attempts=failed)
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                dual, eligible_exec_roles=(), purpose="plan", failed_attempts=failed)

    def test_package_binding_ambiguity_skips_only_ambiguous_role(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [
            work_row("e1:paid", "f_paid", tier="tier_e1", pool="paid_pool",
                     cost=0.4, model="paid_model"),
            work_row("clash_row", "f_clash", tier="tier_e3", pool="clash_pool",
                     cost=0.8, model="e1:paid"),
            work_row("free_e3", "f_free", tier="tier_e3", pool="free_pool",
                     cost=0.0, model="free_model"),
        ]
        result = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1", "EXEC-E3"),
            role_model_bindings={"EXEC-E1": "e1:paid"},
            cost_balance_mode="free_first_weighted")
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E3")
        self.assertEqual(result["exec_assignments"]["EXEC-E3"]["profile_id"], "free_e3")
        self.assertEqual(
            {item["role"] for item in result["package_routing"]["candidates"]},
            {"EXEC-E3"})

    def test_package_binding_ambiguity_from_full_catalog_subset(self):
        audits = audit_rows(["f1", "f2", "f3"])
        paid = work_row("e1:paid", "f_paid", tier="tier_e1", pool="paid_pool",
                        cost=0.4, model="paid_model")
        free = work_row("free_e3", "f_free", tier="tier_e3", pool="free_pool",
                        cost=0.0, model="free_model")
        hidden_clash = dict(
            work_row("clash_row", "f_clash", tier="tier_e3", pool="clash_pool",
                     cost=0.8, model="e1:paid"), available=False)
        result = allocate_package_topology(
            audits + [paid, free], eligible_exec_roles=("EXEC-E1", "EXEC-E3"),
            catalog_candidates=[hidden_clash],
            role_model_bindings={"EXEC-E1": "e1:paid"},
            cost_balance_mode="free_first_weighted")
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E3")
        self.assertEqual(result["exec_assignments"]["EXEC-E3"]["profile_id"], "free_e3")
        self.assertNotIn(
            "EXEC-E1",
            {item["role"] for item in result["package_routing"]["candidates"]})

    def test_package_binding_ambiguity_single_seat_rejected(self):
        audits = audit_rows(["f1", "f2", "f3"])
        paid = work_row("e1:paid", "f_paid", tier="tier_e1", pool="paid_pool",
                        cost=0.0, model="paid_model")
        clash = dict(
            work_row("clash_row", "f_clash", tier="tier_e3", pool="clash_pool",
                     cost=0.8, model="e1:paid"), available=False)
        cases = (
            (audits + [paid, dict(clash, available=True)], None),
            (audits + [paid], [clash]),
        )
        for candidates, catalog in cases:
            with self.subTest(catalog_only=catalog is not None):
                with self.assertRaises(AllocationHoldError) as caught:
                    allocate_package_topology(
                        candidates, eligible_exec_roles=("EXEC-E1",),
                        catalog_candidates=catalog,
                        role_model_bindings={"EXEC-E1": "e1:paid"})
                self.assertEqual(caught.exception.code,
                                 "role_model_binding_ambiguous")

    def test_failed_profile_filtering_preserves_catalog_binding_ambiguity(self):
        rows = [
            ask_row("audit_a", "f1", pool="p1", model="shared_target", cost=0.2),
            ask_row("audit_b", "f2", pool="p2", cost=0.2),
            ask_row("audit_c", "f3", pool="p3", cost=0.2),
            work_row("ok_exec", "f_ok", pool="p_ok", cost=0.2, model="m_ok"),
            work_row("shared_target", "f_failed", pool="p_failed", cost=0.2,
                     model="m_failed"),
            ask_row("shared_target", "f_failed", pool="p_failed", cost=0.2,
                    model="m_failed"),
        ]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                rows, eligible_exec_roles=("EXEC-E1",),
                role_model_bindings={"REVIEW-SPEC": "shared_target"},
                failed_attempts=(("EXEC-E1", "shared_target"),))
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_package_topology(
                rows, eligible_exec_roles=("EXEC-E1",),
                role_model_bindings={"EXEC-E1": "shared_target"},
                failed_attempts=(("EXEC-E3", "shared_target"),))
        self.assertEqual(caught.exception.code, "role_model_binding_ambiguous")

    def test_package_audit_binding_ambiguity_preserved(self):
        rows = [
            ask_row("audit_a", "f1", pool="p1", model="shared_target", cost=0.2),
            ask_row("audit_b", "f2", pool="p2", cost=0.2),
            ask_row("audit_c", "f3", pool="p3", cost=0.2),
            work_row("ok_exec", "f_ok", pool="p_ok", cost=0.2, model="m_ok"),
            work_row("shared_target", "f_failed", pool="p_failed", cost=0.2,
                     model="m_failed"),
        ]
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_package_topology(
                rows, eligible_exec_roles=("EXEC-E1",),
                role_model_bindings={"REVIEW-SPEC": "shared_target"},
                failed_attempts=(("EXEC-E3", "shared_target"),))
        self.assertEqual(caught.exception.code, "role_model_binding_ambiguous")

    def test_role_switch_preserves_failure_history(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [
            work_row("cheap_bad", "f_bad", tier="tier_e1", pool="pool_bad",
                     cost=0.2, model="model_bad"),
            work_row("steady", "f_steady", tier="tier_e1", pool="pool_steady",
                     cost=0.3, model="model_steady"),
        ]
        records = [telemetry("proj", "pool_bad", "model_bad", False, i, 100 + i)
                   for i in range(20)]
        # 单席：只允许 EXEC-E1，失败历史直接压制 cheap_bad。
        single = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records)
        self.assertEqual(single["package_routing"]["selected_role"], "EXEC-E1")
        self.assertEqual(single["exec_assignments"]["EXEC-E1"]["profile_id"], "steady")
        # 多席：允许 E1/E2/E3，失败历史跨角色合并，cheap_bad 不得降档逃避。
        multi = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1", "EXEC-E2", "EXEC-E3"),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records)
        self.assertEqual(multi["package_routing"]["selected_role"], "EXEC-E1")
        self.assertEqual(multi["exec_assignments"]["EXEC-E1"]["profile_id"], "steady")

    def test_zero_multiplier_priority_unchanged(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [
            work_row("free_failing", "f_free", tier="tier_e1", pool="free_pool",
                     cost=0.0, model="model_free"),
            work_row("paid_clean", "f_paid", tier="tier_e1", pool="paid_pool",
                     cost=0.3, model="model_paid"),
        ]
        records = [telemetry("proj", "free_pool", "model_free", False, i, 100 + i)
                   for i in range(20)]
        result = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1", "EXEC-E2", "EXEC-E3"),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records)
        self.assertEqual(result["exec_assignments"]["EXEC-E1"]["profile_id"],
                         "free_failing")

    def test_failed_model_sample_count_independent_of_role(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [work_row("cheap_bad", "f_bad", tier="tier_e1",
                                  pool="pool_bad", cost=0.2, model="model_bad")]
        records = [telemetry("proj", "pool_bad", "model_bad", False, i, 100 + i)
                   for i in range(20)]
        for role in ("EXEC-E1", "EXEC-E2"):
            with self.subTest(role=role):
                routing = allocate_package_topology(
                    rows, eligible_exec_roles=(role,),
                    cost_balance_mode="free_first_weighted", project_id="proj",
                    recent_records=records)["package_routing"]
                self.assertEqual(routing["selected_role"], role)
                self.assertEqual(routing["sample_count"], 20)
                self.assertEqual(routing["sample_count_by_role"], {"EXEC-E1": 20})
                self.assertEqual(routing["sample_scope"], "merged_exec_roles")

    def test_multi_role_merge_global_dedup_and_cap(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [work_row("m", "f_m", tier="tier_e1", pool="pool_m",
                                  cost=0.2, model="model_m")]
        records = [
            sample_record("proj", "pool_m", "model_m", True, ts=10,
                          dispatch_id="dup", attempt_index=1, role="EXEC-E1"),
            sample_record("proj", "pool_m", "model_m", True, ts=9,
                          dispatch_id="dup", attempt_index=1, role="EXEC-E2"),
            sample_record("proj", "pool_m", "model_m", False, ts=8,
                          dispatch_id="d2", attempt_index=1, role="EXEC-E2"),
            sample_record("proj", "pool_m", "model_m", True, ts=7,
                          dispatch_id="d3", attempt_index=1, role="EXEC-E3"),
        ]
        routing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records)["package_routing"]
        self.assertEqual(routing["sample_count"], 3)
        self.assertEqual(routing["sample_count_by_role"],
                         {"EXEC-E1": 1, "EXEC-E2": 1, "EXEC-E3": 1})
        many = [sample_record("proj", "pool_m", "model_m", True, ts=100 + i,
                              dispatch_id=f"e1_{i}", role="EXEC-E1")
                for i in range(60)]
        many.extend(sample_record("proj", "pool_m", "model_m", False, ts=200 + i,
                                  dispatch_id=f"e2_{i}", role="EXEC-E2")
                    for i in range(60))
        capped = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=many)["package_routing"]
        self.assertEqual(capped["sample_count"], 100)
        self.assertEqual(capped["sample_count_by_role"],
                         {"EXEC-E1": 40, "EXEC-E2": 60})

    def test_merged_sample_diagnostics_and_hard_constraints(self):
        audits = audit_rows(["f1", "f2", "f3"])
        rows = audits + [work_row("m", "f_m", tier="tier_e1", pool="pool_m",
                                  cost=0.2, model="model_m")]
        records = [
            sample_record("proj", "pool_m", "model_m", True, ts=1, dispatch_id="ok",
                          role="EXEC-E1"),
            sample_record("proj", "pool_m", "model_m", False, ts=2, dispatch_id="bad",
                          role="EXEC-X"),
            sample_record("proj", "pool_m", "model_m", False, ts=3, dispatch_id="rev",
                          role="REVIEW-SPEC"),
            sample_record("proj", "pool_m", "model_m", True, ts=4, dispatch_id="c",
                          status="cancelled"),
        ]
        routing = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E1",),
            cost_balance_mode="free_first_weighted", project_id="proj",
            recent_records=records)["package_routing"]
        self.assertEqual(routing["sample_count"], 1)
        self.assertEqual(routing["sample_count_by_role"], {"EXEC-E1": 1})
        self.assertEqual(routing["sample_scope"], "merged_exec_roles")
        # min_exec_rank 硬约束仍生效：tier_e3 候选在 min_exec_rank=2 时不可选。
        low = audits + [work_row("low", "f_low", tier="tier_e3", pool="p",
                                 cost=0.1, model="model_low")]
        with self.assertRaises(AllocationHoldError):
            allocate_package_topology(
                low, eligible_exec_roles=("EXEC-E1",), min_exec_rank=2)


class PackageWorkTierMismatchDiagnosticsTests(unittest.TestCase):
    """package_work_tier_mismatch_diag@1.1: report per-candidate work tier skips."""

    ROLES = ("EXEC-E1", "EXEC-E2", "EXEC-E3")

    def _rows(self, *work_and_audit):
        return audit_rows(["f1", "f2", "f3", "f4"]) + list(work_and_audit)

    def _exec(self, profile="ok_e1", *, tier="tier_e1", pool="pool_ok",
              model="m_ok_e1", family="f_ok", cost=0.3):
        return work_row(profile, family, tier=tier, pool=pool,
                        cost=cost, model=model)

    def _low(self, profile="low_e3", *, pool="pool_low", model="m_low_e3",
             family="f_low"):
        return work_row(profile, family, tier="tier_e3", pool=pool,
                        cost=0.0, model=model)

    def test_standalone_work_tier_mismatch_and_roster_audit(self):
        rows = self._rows(self._exec(), self._low())
        result = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=2)
        filtered = result["selection_diagnostics"]["filtered_out"]
        mismatches = _tier_mismatches(result["selection_diagnostics"], "m_low_e3")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["reasons"], ["tier_mismatch"])
        self.assertEqual(mismatches[0]["tier"], "tier_e3")
        diagnostics = {
            **result["selection_diagnostics"],
            "filtered_candidates": filtered,
        }
        effective = {"pool_preferred_models": {"pool_low": ["m_low_e3"]}}
        audit = audit_preferred_roster_skips(
            diagnostics, effective,
            selected_profiles=list(result["exec_assignments"].values()))
        skipped = {row["model"]: row for row in audit["skipped_preferred_models"]}
        self.assertIn("tier_mismatch", skipped["m_low_e3"]["reasons"])

    def test_merged_work_tier_mismatch_with_family_tainted(self):
        low_ask = ask_row("low_e3", "f_low", tier="tier_s1", pool="pool_low",
                          cost=0.0, model="m_low_e3")
        rows = self._rows(self._exec(), self._low(), low_ask)
        result = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=2,
            prior_tainted_families=frozenset({"f_low"}))
        filtered = result["selection_diagnostics"]["filtered_out"]
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["reasons"],
                         ["tier_mismatch", "family_tainted"])
        self.assertIsNotNone(filtered[0]["tier"])
        self.assertEqual(filtered[0]["model_id"], "m_low_e3")

    def test_per_candidate_role_intersection_empty(self):
        low = self._low()
        rows = self._rows(
            self._exec("ok_e2", tier="tier_e2", model="m_ok_e2"), low)
        result = allocate_package_topology(
            rows, eligible_exec_roles=("EXEC-E2", "EXEC-E3"), min_exec_rank=1,
            pool_allowed_roles={"pool_ok": ["EXEC-E2"],
                                "pool_low": ["EXEC-E2"]},
            role_model_bindings={"EXEC-E2": "m_ok_e2",
                                 "EXEC-E3": "m_low_e3"})
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E2")
        self.assertEqual(
            _tier_mismatches(result["selection_diagnostics"], "m_low_e3"), [])

    def test_per_candidate_role_intersection_narrowed_floor(self):
        rows = self._rows(self._exec(), self._low())
        result = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=1,
            pool_allowed_roles={"pool_ok": ["EXEC-E1"],
                                "pool_low": ["EXEC-E2"]})
        mismatches = _tier_mismatches(result["selection_diagnostics"], "m_low_e3")
        self.assertEqual(result["package_routing"]["selected_role"], "EXEC-E1")
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["reasons"], ["tier_mismatch"])

    def test_failed_roles_and_failed_profiles_tier_mismatch(self):
        rows = self._rows(self._exec(), self._low())
        first = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=1,
            failed_attempts=[("EXEC-E3", "other-pool:other")])
        self.assertEqual(
            len(_tier_mismatches(first["selection_diagnostics"], "m_low_e3")), 1)
        second = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=1,
            failed_attempts=[("EXEC-E3", "other-pool:other"),
                             ("EXEC-E1", "low_e3")])
        self.assertEqual(
            _tier_mismatches(second["selection_diagnostics"], "m_low_e3"), [])

    def test_dual_mode_distinct_profile_selected_audit_pair_excluded(self):
        low_work = self._low("low_work", model="m_shared")
        high_ask = ask_row("high_ask", "f_low", tier="tier_s1", pool="pool_low",
                           cost=0.0, model="m_shared")
        rows = audit_rows(["f1", "f2", "f3"]) + [
            high_ask, self._exec(), low_work]
        result = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=2)
        audit_profiles = [row["profile_id"]
                          for row in result["audit_assignments"].values()]
        self.assertIn("high_ask", audit_profiles)
        filtered = result["selection_diagnostics"]["filtered_out"]
        selected_pair = (high_ask["backend_pool_id"], high_ask["model_id"])
        self.assertNotIn(
            selected_pair,
            [(row.get("pool"), row.get("model_id")) for row in filtered])
        self.assertEqual(_tier_mismatches(result["selection_diagnostics"],
                                          "m_shared"), [])

    def test_dual_mode_selected_advisory_pair_excluded(self):
        dual_work = self._low("dual_work", pool="pool_dual", model="m_dual",
                              family="f_ok")
        dual_ask = ask_row("dual_ask", "f_ok", tier="tier_s1",
                           pool="pool_dual", cost=0.1, model="m_dual")
        rows = audit_rows(["f1", "f2", "f3"]) + [
            dual_ask, self._exec("ok_e2", tier="tier_e2", model="m_ok_e2"),
            dual_work]
        result = allocate_package_topology(
            rows, eligible_exec_roles=self.ROLES, min_exec_rank=2,
            advisory_seats_enabled=True, advisory_seat_count=1)
        advisory = result["advisory_assignments"]
        self.assertEqual(len(advisory), 1)
        self.assertEqual((advisory[0]["role"], advisory[0]["profile_id"]),
                         ("ADVISORY-1", "dual_ask"))
        self.assertEqual((advisory[0]["backend_pool_id"],
                          advisory[0]["model_id"]), ("pool_dual", "m_dual"))
        diagnostics = result["selection_diagnostics"]
        self.assertEqual(diagnostics["filtered_out"], [])
        audit = audit_preferred_roster_skips(
            {**diagnostics,
             "filtered_candidates": diagnostics["filtered_out"]},
            {"pool_preferred_models": {"pool_dual": ["m_dual"]}},
            selected_profiles=[advisory[0]])
        self.assertEqual(audit["skipped_preferred_models"], [])

    def test_all_work_below_rank_hold_reports_tier_mismatch(self):
        rows = self._rows(self._low())
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_package_topology(
                rows, eligible_exec_roles=self.ROLES, min_exec_rank=2)
        self.assertEqual(caught.exception.code,
                         "execution_pool_starved_or_quorum_conflict")
        mismatches = _tier_mismatches(
            caught.exception.selection_diagnostics, "m_low_e3")
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["tier"], "tier_e3")

    def test_eligibility_guard_suppresses_tier_mismatch(self):
        cases = (
            (dict(self._low(), available=False), {}),
            (dict(self._low(), quota_exhausted=True), {}),
            (self._low(), {"pool_gate_policy": {
                "pool_gates": {"pool_low": {"enabled": False}}}}),
            (self._low(), {"pool_usage_weights": {"pool_low": 0.0}}),
        )
        for low, extra in cases:
            with self.subTest(extra=extra, available=low.get("available"),
                              quota=low.get("quota_exhausted")):
                result = allocate_package_topology(
                    self._rows(self._exec(), low),
                    eligible_exec_roles=self.ROLES, min_exec_rank=2, **extra)
                self.assertEqual(result["package_routing"]["selected_role"],
                                 "EXEC-E1")
                self.assertEqual(
                    _tier_mismatches(result["selection_diagnostics"],
                                     "m_low_e3"), [])
