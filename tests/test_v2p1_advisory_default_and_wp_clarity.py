"""WP-V2P1-3 end-to-end tests: default-off ADVISORY-1 truth table and Lean-WP clarity."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import synodx.policy.allocator.capability_discovery_allocator as cda
import synodx.interfaces.cli.dispatch_audit_wave as daw
import synodx.interfaces.cli.dispatch_command as dc
import synodx.orchestration.dispatch.dispatch_seats as ds
import synodx.policy.config.layered_config_manager as lcm
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch.dispatch_prompt import evaluate_wp_clarity_score, safe_wp_clarity_diagnostics
from synodx.interfaces.cli.audit_wave_preflight import _validate_wave_package_entry
from synodx.interfaces.cli.audit_wave_shortage_rebind import _AuditWaveHooks, _try_activate_shortage_impl
from synodx.interfaces.governance.gate_shortage_snapshot import _shortage_policy_from_effective
from synodx.interfaces.cli.audit_wave_shortage_dispatch import _dispatch_shortage_round_impl
from synodx.orchestration.dispatch.seat_coverage_probes import _coverage_audit_roles
from synodx.orchestration.dispatch.seat_probe_simulation import _simulate_allocation
from synodx.policy.config.config_schema_and_merge import DEFAULT_ADVISORY_SEATS_ENABLED, shortage_advisory_allowed
from tests.test_audit_wave_advisory_seats import _author_receipt, _package
from tests.test_dispatch_command import (
    make_project,
    seed_evidence,
    write_quota_evidence,
)

_NOW = 12345


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _load_row_config(root: Path, project_fields: dict, *, global_fields: dict | None = None) -> dict:
    g_path = _write_json(
        root / "global.json",
        {"schema": "user-global-config/1", **(global_fields or {})},
    )
    p_path = _write_json(
        root / "coordination" / "project-config.json",
        {"schema": lcm.PROJECT_COOP_CONFIG_SCHEMA, "project_id": "v2p1-test", **project_fields},
    )
    return lcm.load_effective_config(root, global_config_path=g_path, project_config_path=p_path)


def _cand(pool: str, model: str, family: str, tier: str = "tier_s1", *, modes=("ask",)) -> dict:
    is_work = "work" in modes
    tier_rank = {"tier_s1": 3, "tier_s2": 2, "tier_s": 2, "tier_e1": 1, "tier_e2": 0}.get(tier, 0)
    return {
        "profile_id": f"{pool}:{model}",
        "backend_pool_id": pool,
        "pool": pool,
        "runtime": pool,
        "exact_model_id": model,
        "model_id": model,
        "origin_family": family,
        "capability_tier": tier,
        "tier": tier,
        "capability_rank": tier_rank,
        "tier_taxonomy_version": 2,
        "generation_rank": 1,
        "modes": list(modes),
        "permission_set_id": "verified_isolated_worktree_write" if is_work else "readonly_zero_shell_zero_write",
        "evidence_tier": "verified_isolated_write" if is_work else "verified_readonly_invocation",
        "handshake_passed": True,
        "available": True,
        "credit_multiplier": 0.0,
        "quota_exhausted": False,
        "pool_gate_enabled": True,
        "expires_at": 9999999999,
    }


def _normal_pool() -> list[dict]:
    return [
        _cand("p-exec", "m-exec", "fam-exec", "tier_e2", modes=("work",)),
        _cand("p-a", "m-a", "fam-a", "tier_s1"),
        _cand("p-b", "m-b", "fam-b", "tier_s1"),
        _cand("p-c", "m-c", "fam-c", "tier_s1"),
        _cand("p-a2", "m-a2", "fam-a", "tier_s1"),
    ]


def _shortage_pool() -> list[dict]:
    return [
        _cand("p-exec", "m-exec", "fam-exec", "tier_e2", modes=("work",)),
        _cand("p-a", "m-a", "fam-a", "tier_s1"),
        _cand("p-b", "m-b", "fam-b", "tier_s1"),
        _cand("p-a2", "m-a2", "fam-a", "tier_s1"),
    ]


def _degraded_pool() -> list[dict]:
    return [
        *_shortage_pool(),
        _cand("p-c-s2", "m-c-s2", "fam-c", "tier_s2"),
    ]


def _shortage_selection_payload() -> dict:
    def seat(role: str, pool: str, family: str) -> dict:
        return {
            "role": role,
            "profile_id": f"{pool}:m-{pool}",
            "pool": pool, "model": f"m-{pool}",
            "family": family, "origin_family": family,
            "tier": "tier_s1", "credit_multiplier": 0.0,
        }

    return {
        "ok": True,
        "audit_seats": [
            seat("REVIEW-1", "p-a", "fam-a"),
            seat("REVIEW-2", "p-b", "fam-b"),
            seat("SUP-1", "p-a2", "fam-a"),
        ],
        "advisory_seats": [seat("", "p-c", "fam-c")],
        "quorum_shortage_resolution": {
            "triggered": True,
            "strategy": "advisory_plus_1r1s",
            "effective_quorum": ["REVIEW-1", "REVIEW-2", "SUP-1"],
            "capability_snapshot_digest": "snapshot-digest-1",
        },
        "shortage_capability_snapshot": {"capability_snapshot_digest": "snapshot-digest-1"},
    }


def _shortage_multi_advisory_selection_payload(*, named_roles: bool = True) -> dict:
    payload = _shortage_selection_payload()

    def seat(pool: str, family: str, role: str) -> dict:
        return {
            "role": role,
            "profile_id": f"{pool}:m-{pool}",
            "pool": pool, "model": f"m-{pool}",
            "family": family, "origin_family": family,
            "tier": "tier_s1", "credit_multiplier": 0.0,
        }

    payload["advisory_seats"] = [
        seat("p-c", "fam-c", "ADVISORY-1" if named_roles else ""),
        seat("p-c2", "fam-c2", "ADVISORY-2" if named_roles else ""),
    ]
    return payload


def _build_formal_only_wave_state(root: Path, project_fields: dict) -> dict:
    view = _load_row_config(root, project_fields)
    author = _author_receipt(root, "WP-1", "fam-exec", "p-exec:m-exec")
    entry = _package(root, "WP-1", authors=[str(author)])
    with mock.patch.object(dc, "_config_view_for_args", return_value=view):
        validated = _validate_wave_package_entry("WP-1", entry, set())
        return daw._build_wave_state("WP-1", validated, set())


class AdvisoryDefaultTruthTableTests(unittest.TestCase):
    def test_default_constant_is_true(self):
        self.assertIs(DEFAULT_ADVISORY_SEATS_ENABLED, True)
        self.assertIs(lcm.DEFAULT_ADVISORY_SEATS_ENABLED, True)

    def test_truth_table_rows_1_to_6_config_digest_and_real_allocators(self):
        rows = [
            # (name, project_fields, exp_enabled, exp_explicit_present, exp_shortage_allowed,
            #  exp_normal_adv, exp_shortage_ok)
            ("row1_default", {}, True, False, False, True, False),
            ("row2_explicit_true_strict", {"advisory_seats_enabled": True}, True, False, False, True, False),
            ("row3_explicit_false_strict", {"advisory_seats_enabled": False}, False, False, False, False, False),
            ("row4_implicit_shortage", {"audit_quorum_shortage_strategy": "advisory_plus_1r1s"},
             True, False, True, True, True),
            ("row5_explicit_false_shortage", {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": False,
            }, False, False, False, False, False),
            ("row6_explicit_true_shortage", {
                "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                "advisory_seats_enabled": True,
            }, True, False, True, True, True),
        ]
        digests: dict[str, str] = {}
        for name, fields, exp_en, exp_marker, exp_shortage, exp_normal_adv, exp_shortage_ok in rows:
            with self.subTest(row=name), tempfile.TemporaryDirectory() as tmp:
                view = _load_row_config(Path(tmp), fields)
                eff = view["effective"]
                self.assertIs(eff["advisory_seats_enabled"], exp_en)
                self.assertEqual("advisory_seats_explicit" in eff, exp_marker)
                self.assertIs(shortage_advisory_allowed(eff), exp_shortage)
                pol = lcm.resolve_advisory_and_shortage_policy(eff)
                self.assertIs(pol["shortage_advisory_allowed"], exp_shortage)
                kw = dc._advisory_policy_kwargs(eff)
                self.assertIs(kw["shortage_advisory_allowed"], exp_shortage)
                digests[name] = lcm.compute_effective_governance_policy_digest(eff)

                # Real allocate_diverse_topology on 3-family normal pool
                normal_res = cda.allocate_diverse_topology(
                    _normal_pool(), exec_roles=("EXEC-E2",),
                    audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"), **kw,
                )
                self.assertEqual(bool(normal_res.get("advisory_assignments")), exp_normal_adv)

                # Real allocate_diverse_topology on 2-family shortage pool
                if exp_shortage_ok:
                    short_res = cda.allocate_diverse_topology(
                        _shortage_pool(), exec_roles=("EXEC-E2",),
                        audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"), **kw,
                    )
                    self.assertTrue(short_res["quorum_shortage_resolution"]["triggered"])
                    self.assertEqual([r["role"] for r in short_res["advisory_assignments"]], ["ADVISORY-1"])
                else:
                    with self.assertRaises(cda.AllocationHoldError):
                        cda.allocate_diverse_topology(
                            _shortage_pool(), exec_roles=("EXEC-E2",),
                            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"), **kw,
                        )

                # Real allocate_package_topology (no mock on allocator entrypoint)
                if exp_shortage_ok:
                    pkg_res = cda.allocate_package_topology(
                        _shortage_pool(), eligible_exec_roles=("EXEC-E2",),
                        audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"), **kw,
                    )
                    self.assertTrue(pkg_res["quorum_shortage_resolution"]["triggered"])
                    self.assertEqual([r["role"] for r in pkg_res["advisory_assignments"]], ["ADVISORY-1"])
                else:
                    with self.assertRaises(cda.AllocationHoldError):
                        cda.allocate_package_topology(
                            _shortage_pool(), eligible_exec_roles=("EXEC-E2",),
                            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"), **kw,
                        )

        self.assertNotEqual(digests["row4_implicit_shortage"], digests["row5_explicit_false_shortage"])

    def test_row7_forged_advisory_seats_explicit_rejected(self):
        for scope in ("project", "global"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with self.assertRaises(lcm.LayeredConfigError) as err:
                    if scope == "project":
                        _load_row_config(root, {"advisory_seats_explicit": False})
                    else:
                        _load_row_config(root, {}, global_fields={"advisory_seats_explicit": False})
                self.assertEqual(err.exception.code, "unknown_config_field")

    def test_row4_vs_row5_probe_simulation_preflight_rebind_and_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            r4_root = Path(tmp) / "r4"
            r5_root = Path(tmp) / "r5"
            v4 = _load_row_config(r4_root, {"audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded"})
            v5 = _load_row_config(r5_root, {
                "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                "advisory_seats_enabled": False,
            })
            e4, e5 = v4["effective"], v5["effective"]

            # Gate shortage policy + degraded review tier check
            self.assertIsNotNone(_shortage_policy_from_effective(e4))
            self.assertIsNone(_shortage_policy_from_effective(e5))
            sd = {
                "triggered": True,
                "strategy": "advisory_plus_2r1s_degraded",
                "degraded_seats": [{"role": "REVIEW-2", "profile_id": "p-c-s2:m-c-s2", "tier": "tier_s2"}],
            }
            self.assertTrue(dc._degraded_review_tier_allowed(
                e4, "REVIEW-2", "tier_s2", shortage_decision=sd, profile_id="p-c-s2:m-c-s2"))
            self.assertFalse(dc._degraded_review_tier_allowed(
                e5, "REVIEW-2", "tier_s2", shortage_decision=sd, profile_id="p-c-s2:m-c-s2"))

            # Probe simulation & coverage roles
            pool_rows = _degraded_pool()
            base_ctx = {
                "exec_roles": ("EXEC-E2",),
                "audit_roles": ("REVIEW-1", "REVIEW-2", "SUP-1"),
                "author_families": frozenset({"fam-exec"}),
                "selection": {
                    "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
                    "audit_role_min_rank": {"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
                    "pool_usage_weights": {},
                    "pool_gate_policy": {"enforce_pool_gates": False, "pool_gates": {}},
                    "role_model_bindings": {},
                    "cost_balance_mode": "weighted_then_cost",
                    "pool_allowed_roles": {},
                },
                "now_ts": _NOW,
                "max_credit_multiplier": 0.85,
                "prior_usage": {},
                "prior_audit": {},
                "pool_concurrency_limits": None,
                "wave_scoped_concurrency": False,
                "raw_profiles": pool_rows,
                "evidence_policy": {},
                "enforce": False,
                "quota_low_pools": frozenset(),
                "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                "advisory_seats_enabled": False,
                "advisory_seat_count": 1,
                "degraded_audit_fallback_tiers": ("tier_s2",),
            }
            ctx4 = {**base_ctx, "shortage_advisory_allowed": True}
            ctx5 = {**base_ctx, "shortage_advisory_allowed": False}
            self.assertIn("ADVISORY-1", _coverage_audit_roles(ctx4))
            self.assertNotIn("ADVISORY-1", _coverage_audit_roles(ctx5))
            sim4 = _simulate_allocation(pool_rows, ctx4, deps=ds._probe_deps())
            self.assertIsNotNone(sim4)
            self.assertTrue(sim4["quorum_shortage_resolution"]["triggered"])
            self.assertIsNone(_simulate_allocation(pool_rows, ctx5, deps=ds._probe_deps()))

            # Audit wave preflight & shortage rebind
            author = _author_receipt(r4_root, "WP-1", "fam-exec", "p-exec:m-exec")
            entry = _package(
                r4_root, "WP-1", authors=[str(author)],
                roles=("REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1"),
            )
            with mock.patch.object(dc, "_config_view_for_args", return_value=v4):
                pf4 = _validate_wave_package_entry("WP-1", entry, set())
            self.assertTrue(pf4["shortage_advisory_allowed"])
            with mock.patch.object(dc, "_config_view_for_args", return_value=v5):
                with self.assertRaisesRegex(ValueError, "advisory_seats_disabled"):
                    _validate_wave_package_entry("WP-1", entry, set())

            # Shortage rebind allows Row 4 and refuses Row 5
            noop = lambda *_a, **_kw: None
            base_hooks = _AuditWaveHooks(
                **{f.name: noop for f in dataclasses.fields(_AuditWaveHooks)})
            st5 = {
                "shortage_triggered": False, "strict_feasible_confirmed": False,
                "selected_families": set(), "advisory_seats_enabled": False,
                "shortage_advisory_allowed": False,
                "shortage_strategy": "advisory_plus_1r1s",
            }
            self.assertFalse(_try_activate_shortage_impl(
                st5, ["REVIEW-1", "SUP-1"], set(), hooks=base_hooks))
            called = {"n": 0}
            hooks4 = dataclasses.replace(
                base_hooks,
                select_for_state=lambda *_a, **_kw: (
                    called.__setitem__("n", called["n"] + 1) or {"ok": False}),
            )
            st4 = {**st5, "shortage_advisory_allowed": True}
            _try_activate_shortage_impl(st4, ["REVIEW-1", "SUP-1"], set(), hooks=hooks4)
            self.assertEqual(called["n"], 1)

    def test_select_seats_row4_shortage_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            view = _load_row_config(root, {"audit_quorum_shortage_strategy": "advisory_plus_1r1s"})
            eff = view["effective"]
            models = [
                {"pool": "p-a", "model_id": "m-a", "runtime": "p-a", "origin_family": "fam-a", "capability_tier": "tier_s1"},
                {"pool": "p-b", "model_id": "m-b", "runtime": "p-b", "origin_family": "fam-b", "capability_tier": "tier_s1"},
                {"pool": "p-a2", "model_id": "m-a2", "runtime": "p-a2", "origin_family": "fam-a", "capability_tier": "tier_s1"},
            ]
            executors = [{"pool": m["pool"], "model_id": m["model_id"], "modes": ["ask"], "declared_readonly": True} for m in models]
            for m in models:
                record_evidence(root, pool=m["pool"], model=m["model_id"],
                                evidence_tier="verified_readonly_invocation", now_ts=_NOW - 10, ttl_seconds=3600)
            quota = {
                (m["pool"], m["model_id"]): {"quota_exhausted": False, "credit_multiplier": 0.0}
                for m in models
            }
            res = ds.select_seats(
                root, models=models, selection_policy=view["selection_policy"],
                executors=executors, exec_roles=(), audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                author_families=("fam-exec",), now_ts=_NOW, quota_evidence=quota,
                prober=lambda *_a, **_kw: [], pool_coverage_probe=False,
                **dc._advisory_policy_kwargs(eff),
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["allocation"]["quorum_shortage_resolution"]["triggered"])
            self.assertEqual([s["role"] for s in res["advisory_seats"]], ["ADVISORY-1"])

    def test_row4_formal_only_wave_shortage_synthesizes_and_dispatches_advisory(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = _build_formal_only_wave_state(
                Path(tmp), {"audit_quorum_shortage_strategy": "advisory_plus_1r1s"})
            # Default advisory enabled auto-synthesizes ADVISORY-1 upfront.
            self.assertEqual(state["expected_advisory_roles"], ["ADVISORY-1"])
            self.assertEqual(state["remaining_advisory_roles"], ["ADVISORY-1"])
            self.assertEqual(set(state["spec"]["requests"]),
                             {"REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1"})

            hooks = dataclasses.replace(
                daw._wave_hooks(),
                select_for_state=lambda *_a, **_kw: _shortage_selection_payload(),
            )
            self.assertTrue(_try_activate_shortage_impl(
                state, state["remaining_roles"], set(), hooks=hooks))
            self.assertIs(state["shortage_triggered"], True)
            self.assertIn("ADVISORY-1", state["spec"]["requests"])
            self.assertIn("ADVISORY-1", state["remaining_advisory_roles"])
            self.assertIn("ADVISORY-1", state["expected_advisory_roles"])
            self.assertIn("ADVISORY-1", state["role_requirements"])
            self.assertEqual(state["advisory_role_sources"]["ADVISORY-1"],
                             "shortage_required")

            submitted: list[str] = []
            dispatch_hooks = dataclasses.replace(
                daw._wave_hooks(),
                execute_single_audit=lambda _wp, role, *_a, **_kw: (
                    submitted.append(role) or {"status": "completed"}),
            )
            with ThreadPoolExecutor(max_workers=8) as executor:
                dispatched = _dispatch_shortage_round_impl(
                    executor, "WP-1", state, set(), {}, 8, {}, set(), {},
                    set(), set(), 0, hooks=dispatch_hooks)
            self.assertTrue(dispatched)
            self.assertIs(state["shortage_aborted"], False)
            self.assertEqual(set(submitted),
                             {"REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1"})

    def test_row4_multi_advisory_formal_only_wave_shortage_binds_both_seats(self):
        for named_roles in (True, False):
            with self.subTest(named_roles=named_roles), tempfile.TemporaryDirectory() as tmp:
                state = _build_formal_only_wave_state(
                    Path(tmp),
                    {
                        "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
                        "advisory_seat_count": 2,
                    },
                )
                # Default advisory enabled synthesizes configured advisory seats upfront.
                self.assertEqual(state["expected_advisory_roles"], ["ADVISORY-1", "ADVISORY-2"])
                self.assertEqual(state["remaining_advisory_roles"], ["ADVISORY-1", "ADVISORY-2"])
                self.assertEqual(set(state["spec"]["requests"]),
                                 {"REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1", "ADVISORY-2"})

                hooks = dataclasses.replace(
                    daw._wave_hooks(),
                    select_for_state=lambda *_a, **_kw: _shortage_multi_advisory_selection_payload(
                        named_roles=named_roles),
                )
                self.assertTrue(_try_activate_shortage_impl(
                    state, state["remaining_roles"], set(), hooks=hooks))
                self.assertIs(state["shortage_triggered"], True)
                locked = {"ADVISORY-1", "ADVISORY-2"}
                self.assertEqual(set(state["locked_advisory_profiles"]), locked)
                self.assertEqual(set(state["locked_advisory_seats"]), locked)
                self.assertTrue(locked.issubset(set(state["spec"]["requests"])))
                self.assertTrue(locked.issubset(set(state["expected_advisory_roles"])))
                self.assertTrue(locked.issubset(set(state["remaining_advisory_roles"])))
                self.assertEqual(state["advisory_role_sources"], {
                    "ADVISORY-1": "shortage_required",
                    "ADVISORY-2": "shortage_required",
                })
                summary_roles = {
                    row["role"] for row in state["shortage_resolution"]["advisory_seats"]
                }
                self.assertEqual(summary_roles, locked)

                submitted: list[str] = []
                dispatch_hooks = dataclasses.replace(
                    daw._wave_hooks(),
                    execute_single_audit=lambda _wp, role, *_a, **_kw: (
                        submitted.append(role) or {"status": "completed"}),
                )
                with ThreadPoolExecutor(max_workers=8) as executor:
                    dispatched = _dispatch_shortage_round_impl(
                        executor, "WP-1", state, set(), {}, 8, {}, set(), {},
                        set(), set(), 0, hooks=dispatch_hooks)
                self.assertTrue(dispatched)
                self.assertIs(state["shortage_aborted"], False)
                self.assertEqual(
                    set(submitted),
                    {"REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1", "ADVISORY-2"},
                )

    def test_row5_and_strict_hold_waves_refuse_shortage_synthesis(self):
        cases = [
            ({"audit_quorum_shortage_strategy": "advisory_plus_1r1s",
              "advisory_seats_enabled": False}, []),
            ({"audit_quorum_shortage_strategy": "strict_hold"}, ["ADVISORY-1"]),
        ]
        for fields, exp_initial_adv in cases:
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as tmp:
                state = _build_formal_only_wave_state(Path(tmp), fields)
                self.assertEqual(state["expected_advisory_roles"], exp_initial_adv)
                hooks = dataclasses.replace(
                    daw._wave_hooks(),
                    select_for_state=lambda *_a, **_kw: _shortage_selection_payload(),
                )
                self.assertFalse(_try_activate_shortage_impl(
                    state, state["remaining_roles"], set(), hooks=hooks))
                self.assertIs(state["shortage_triggered"], False)
                self.assertEqual(state["remaining_advisory_roles"], exp_initial_adv)
                self.assertEqual(state["expected_advisory_roles"], exp_initial_adv)


class WpClarityDiagnosticsTests(unittest.TestCase):
    def test_evaluate_wp_clarity_score_all_boundaries_and_warning_order(self):
        perfect = evaluate_wp_clarity_score(
            "Implement feature X", write_set=["a.py", "a.py", "b.py"],
            verify_cmd="python -m unittest tests.test_x",
        )
        self.assertEqual(perfect, {
            "schema": "wp-clarity-diagnostics/1",
            "state": "ok",
            "clarity_score": 100,
            "write_set_state": "known",
            "write_set_count": 2,
            "write_set_lean": True,
            "has_verify_cmd": True,
            "prompt_chars": len("Implement feature X"),
            "warnings": [],
        })
        dumped = json.dumps(perfect)
        for secret in ("Implement feature X", "a.py", "b.py", "unittest"):
            self.assertNotIn(secret, dumped)

        # Boundary: 8 files lean vs 9 files too wide; 12000 chars ok vs 12001 too large
        at_8 = evaluate_wp_clarity_score("x" * 12000, write_set=[f"f{i}.py" for i in range(8)], verify_cmd="pytest")
        self.assertEqual(at_8["clarity_score"], 100)
        self.assertTrue(at_8["write_set_lean"])
        self.assertEqual(at_8["warnings"], [])

        at_9_big = evaluate_wp_clarity_score("x" * 12001, write_set=[f"f{i}.py" for i in range(9)], verify_cmd="  ")
        self.assertEqual(at_9_big["clarity_score"], 35)
        self.assertEqual(at_9_big["write_set_state"], "known")
        self.assertEqual(at_9_big["write_set_count"], 9)
        self.assertIs(at_9_big["write_set_lean"], False)
        self.assertIs(at_9_big["has_verify_cmd"], False)
        self.assertEqual(at_9_big["warnings"], [
            "write_set_too_wide", "verify_cmd_missing", "prompt_too_large",
        ])

        # Unknown write_set + empty prompt + missing verify_cmd
        unknown_empty = evaluate_wp_clarity_score(None, write_set=None, verify_cmd=None)
        self.assertEqual(unknown_empty["clarity_score"], 0)
        self.assertEqual(unknown_empty["write_set_state"], "unknown")
        self.assertIsNone(unknown_empty["write_set_count"])
        self.assertIsNone(unknown_empty["write_set_lean"])
        self.assertEqual(unknown_empty["warnings"], [
            "write_set_unknown", "verify_cmd_missing", "prompt_empty",
        ])

        # Empty write_set sequence
        empty_ws = evaluate_wp_clarity_score("ok", write_set=[], verify_cmd="python -m unittest")
        self.assertEqual(empty_ws["clarity_score"], 50)
        self.assertEqual(empty_ws["write_set_state"], "empty")
        self.assertEqual(empty_ws["write_set_count"], 0)
        self.assertIs(empty_ws["write_set_lean"], False)
        self.assertEqual(empty_ws["warnings"], ["write_set_empty"])

    def test_safe_wp_clarity_diagnostics_exception_returns_unavailable(self):
        bad = safe_wp_clarity_diagnostics("ok", write_set="not-a-sequence")
        self.assertEqual(bad, {
            "schema": "wp-clarity-diagnostics/1",
            "state": "unavailable",
            "clarity_score": None,
            "warnings": ["clarity_evaluation_unavailable"],
        })
        with mock.patch("synodx.orchestration.dispatch.dispatch_prompt.evaluate_wp_clarity_score", side_effect=RuntimeError("boom")):
            broken = safe_wp_clarity_diagnostics("ok", write_set=["a.py"], verify_cmd="pytest")
        self.assertEqual(broken["state"], "unavailable")
        self.assertIsNone(broken["clarity_score"])
        self.assertEqual(broken["warnings"], ["clarity_evaluation_unavailable"])

    def test_dispatch_command_receipt_includes_clarity_without_leak_or_route_change(self):
        import argparse
        import contextlib
        import io
        from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        from tests._owner_auth_helper import isolated_owner_key
        with tempfile.TemporaryDirectory() as tmp, isolated_owner_key(Path(tmp)):
            root = Path(tmp)
            make_project(root)
            seed_evidence(root)
            quota = write_quota_evidence(root)
            secret_prompt = "SECRET_PROMPT_TOKEN_XYZ\n## Verification\n`python -m unittest tests.test_secret_cmd`\n"
            task = root / "task.md"
            task.write_text(secret_prompt, encoding="utf-8", newline="\n")
            base = [
                "dispatch", "--project-root", str(root), "--task-file", str(task),
                "--exec-roles", "EXEC-E2", "--now-ts", str(_NOW),
                "--quota-evidence", quota, "--no-record-usage",
            ]
            out_a = io.StringIO()
            with contextlib.redirect_stdout(out_a):
                code_a = execute_product_subcommand(parser.parse_args(
                    [*base, "--write-set", "synodx/secret_path_one.py"]))
            receipt_a = json.loads(out_a.getvalue())
            self.assertEqual(code_a, 0)
            diag_a = receipt_a.get("wp_clarity_diagnostics")
            self.assertEqual(diag_a, {
                "schema": "wp-clarity-diagnostics/1",
                "state": "ok",
                "clarity_score": 100,
                "write_set_state": "known",
                "write_set_count": 1,
                "write_set_lean": True,
                "has_verify_cmd": True,
                "prompt_chars": len(secret_prompt),
                "warnings": [],
            })
            dumped = json.dumps(diag_a)
            for forbidden in ("SECRET_PROMPT_TOKEN_XYZ", "test_secret_cmd", "secret_path_one.py"):
                self.assertNotIn(forbidden, dumped)

            # Without --write-set or verify_cmd: clarity warns, but routing & exit code unchanged
            plain_task = root / "plain.md"
            plain_task.write_text("short prompt only", encoding="utf-8")
            out_b = io.StringIO()
            with contextlib.redirect_stdout(out_b):
                code_b = execute_product_subcommand(parser.parse_args([
                    "dispatch", "--project-root", str(root), "--task-file", str(plain_task),
                    "--exec-roles", "EXEC-E2", "--now-ts", str(_NOW),
                    "--quota-evidence", quota, "--no-record-usage",
                ]))
            receipt_b = json.loads(out_b.getvalue())
            self.assertEqual(code_b, code_a)
            self.assertEqual(receipt_b["exec_roles"], receipt_a["exec_roles"])
            self.assertEqual(receipt_b["wp_clarity_diagnostics"]["write_set_state"], "unknown")
            self.assertEqual(receipt_b["wp_clarity_diagnostics"]["warnings"], [
                "write_set_unknown", "verify_cmd_missing",
            ])


if __name__ == "__main__":
    unittest.main()
