"""Unit tests for the pre-harvest supervision bridge and receipt barrier."""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import synodx.orchestration.dispatch.wave_worktree_integrator as integrator_mod
from synodx.orchestration.dispatch.wave_outcome_barrier import reconcile_wave_outcomes
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WaveWpStopUnprovenError,
    integrate_parallel_worktree_wave,
)
from tests.test_wave_worktree_integrator import _init_repo, _worktree_count


class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self):
        return self._result


class _FakePool:
    def __init__(self, results):
        self._iter = iter(results)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def submit(self, *_args, **_kwargs):
        return _FakeFuture(next(self._iter))


def _good_outcome(wp_id: str, *, changed: list[str] | None = None) -> dict:
    changed = list(changed or [])
    return {
        "wp_id": wp_id, "ok": True, "code": "ok",
        "changed_or_added": changed, "deleted": [],
        "staged_new": {path: (b"X = 1\n", 0o644) for path in changed},
    }


class WaveSupervisionBridgeTests(unittest.TestCase):
    def test_pre_harvest_clear_applies_with_isolated_summary_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            finished = threading.Event()

            def run_wp(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")
                finished.set()

            seen: list[list[dict]] = []

            def check(payload: list[dict]) -> dict:
                self.assertTrue(finished.is_set())
                seen.append(copy.deepcopy(payload))
                self.assertEqual([item["wp_id"] for item in payload], ["WP-1"])
                self.assertNotIn("runner", payload[0])
                json.dumps(payload)
                payload[0]["wp_id"] = "TAMPERED"
                payload[0]["applied_paths"].append("src/evil.py")
                payload.append({"wp_id": "GHOST"})
                return {"status": "clear"}

            res = integrate_parallel_worktree_wave(
                repo,
                [{"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_wp}],
                pre_harvest_check=check,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["applied"])
            self.assertEqual(res["status"], "applied")
            self.assertEqual(res["applied_paths"], ["src/a.py"])
            self.assertEqual(len(seen), 1)
            self.assertEqual(len(res["work_packages"]), 1)
            self.assertEqual(res["work_packages"][0]["wp_id"], "WP-1")
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 2\n")
            self.assertEqual(_worktree_count(repo), 1)

    def test_pre_harvest_reject_and_exception_hold_without_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)

            def run_wp(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/a.py").write_text("A = 999\n", encoding="utf-8", newline="\n")

            def boom(_payload):
                raise RuntimeError("bridge boom")

            cases = (
                ("reject_status", lambda _p: {"status": "rejected"}),
                ("missing_status", lambda _p: {"detail": "unknown"}),
                ("non_mapping", lambda _p: "clear"),
                ("none_result", lambda _p: None),
                ("exception", boom),
            )
            for label, check in cases:
                with self.subTest(label=label):
                    calls = []

                    def counted(payload, _check=check, _calls=calls):
                        _calls.append(True)
                        return _check(payload)

                    res = integrate_parallel_worktree_wave(
                        repo,
                        [{"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_wp}],
                        pre_harvest_check=counted,
                    )
                    self.assertFalse(res["ok"])
                    self.assertFalse(res["applied"])
                    self.assertEqual(res["status"], "hold")
                    self.assertEqual(res["code"], "wave_supervision_hold")
                    self.assertEqual(len(calls), 1)
                    self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
                    self.assertEqual(_worktree_count(repo), 1)
                    bundle = res["work_packages"][0].get("recovery_bundle_path")
                    self.assertTrue(bundle and Path(bundle).is_file())

    def test_receipt_barrier_isolates_missing_duplicate_extra_untrusted(self) -> None:
        records = [
            {"wp_id": "WP-1", "write_set": ("src/a.py",), "sb_proj": None},
            {"wp_id": "WP-2", "write_set": ("src/b.py",), "sb_proj": None},
        ]
        good1, good2 = _good_outcome("WP-1"), _good_outcome("WP-2")
        cases = (
            ("missing", [good1], {"WP-2"}, {"WP-1"}),
            ("duplicate", [good1, dict(good1), good2], {"WP-1"}, {"WP-2"}),
            ("extra", [good1, good2, _good_outcome("WP-X")], {"WP-1", "WP-2"}, set()),
            ("untrusted_ok", [good1, {"wp_id": "WP-2", "ok": "yes", "code": "ok"}], {"WP-2"}, {"WP-1"}),
            ("non_mapping", [good1, None], {"WP-1", "WP-2"}, set()),
        )
        for label, outcomes, isolated, trusted in cases:
            with self.subTest(label=label):
                by_id, affected = reconcile_wave_outcomes(records, outcomes)
                self.assertEqual(affected, isolated)
                for wp_id, outcome in by_id.items():
                    if wp_id in isolated:
                        self.assertTrue(outcome["stop_unproven"])
                        self.assertEqual(outcome["code"], "wave_wp_stop_unproven")
                    else:
                        self.assertTrue(outcome["ok"])

    def test_untrusted_outcome_integrates_as_stop_unproven_without_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            called = []
            bad = {"wp_id": "WP-2", "ok": "yes", "code": "ok"}
            pool = _FakePool([_good_outcome("WP-1"), bad])
            with mock.patch.object(integrator_mod, "ContextPropagatingPool", return_value=pool):
                res = integrate_parallel_worktree_wave(
                    repo,
                    [
                        {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": lambda *_: None},
                        {"wp_id": "WP-2", "declared_write_set": ["src/b.py"], "runner": lambda *_: None},
                    ],
                    max_workers=2,
                    pre_harvest_check=lambda _p: (called.append(True), {"status": "clear"})[1],
                )
            self.assertEqual((res["ok"], res["applied"]), (False, False))
            self.assertEqual(res["status"], "worktree_isolated")
            self.assertEqual(res["code"], "wave_wp_stop_unproven")
            self.assertEqual(called, [])
            self.assertIn("isolated_lease_id", res)
            rows = {row["wp_id"]: row for row in res["work_packages"]}
            self.assertTrue(rows["WP-2"].get("stop_unproven"))
            self.assertFalse(rows["WP-1"].get("stop_unproven"))
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertEqual((repo / "src/b.py").read_text(encoding="utf-8"), "B = 1\n")

    def test_old_failures_and_stop_unproven_priority_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            called = []

            def check(_payload):
                called.append(True)
                return {"status": "clear"}

            res_fail = integrate_parallel_worktree_wave(
                repo,
                [
                    {"wp_id": "WP-OK", "declared_write_set": ["src/a.py"],
                     "runner": lambda sb, *_: (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")},
                    {"wp_id": "WP-BOOM", "declared_write_set": ["src/b.py"],
                     "runner": lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))},
                ],
                max_workers=2, pre_harvest_check=check,
            )
            self.assertEqual((res_fail["status"], res_fail["code"]), ("failed", "wave_wp_runner_failed"))
            self.assertEqual(called, [])
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertEqual(_worktree_count(repo), 1)

            def stop_unproven(*_args):
                raise WaveWpStopUnprovenError("wave_wp_stop_unproven")

            res_iso = integrate_parallel_worktree_wave(
                repo,
                [{"wp_id": "WP-ISO", "declared_write_set": ["src/a.py"], "runner": stop_unproven}],
                pre_harvest_check=check,
            )
            self.assertEqual((res_iso["status"], res_iso["code"]),
                             ("worktree_isolated", "wave_wp_stop_unproven"))
            self.assertEqual(called, [])
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 1\n")
            preserved = res_iso["work_packages"][0].get("preserved_sandbox_path")
            self.assertTrue(preserved and Path(preserved).is_dir())



class WaveIdentityIntegrationTests(unittest.TestCase):
    def test_matching_identity_only_can_reach_the_host(self):
        from tests.test_wave_dispatch_cli import (
            _init_repo as init_wave_repo, _valid_verification, _manifest_args,
        )
        from synodx.interfaces.cli.dispatch_wave_manifest import run_wave_manifest_dispatch

        for observed in ("picked", "unknown", "different"):
            with self.subTest(observed=observed), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "project"
                repo.mkdir()
                policy = {"enabled": True, "mode": "rules_only", "max_calls": 0}
                init_wave_repo(self, repo, extra_cfg={"plugin_configs": {"dispatch_supervision": policy}})
                manifest = repo / "wave.json"
                manifest.write_text(json.dumps({
                    "schema": "wave-dispatch-manifest/1", "work_packages": [{
                        "wp_id": "identity", "declared_write_set": ["src/a.py"],
                        "task_markdown": "identity fixture", "verify_cmd": "python -c pass",
                    }],
                }), encoding="utf-8")

                def local(args):
                    wt = Path(args.work_workspace)
                    (wt / "src/a.py").write_text("A = 2\n", encoding="utf-8")
                    return {
                        "status": "dispatched", "dispatch_id": "fixture",
                        "execution": {"observed_model_id": observed, "exit_code": 0,
                                      "semantic_state": "ok", "qualified_stop_proven": True},
                        "seats": {"execution": [{"model": "picked"}]},
                        "verification": _valid_verification(wt, args.verify_cmd),
                    }, 0

                result, code = run_wave_manifest_dispatch(_manifest_args(repo, manifest), dispatch_fn=local)
                passed = observed == "picked"
                self.assertEqual(code, 0 if passed else 1)
                self.assertIs(result["applied"], passed)
                self.assertEqual(result["supervision"]["status"], "clear" if passed else "hold")
                self.assertEqual((repo / "src/a.py").read_text().strip(), "A = 2" if passed else "A = 1")

    def test_wave_identity_survives_time_and_package_reordering(self):
        from synodx.interfaces.cli.dispatch_wave_supervision import build_wave_supervision_session
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            _init_repo(self, root)
            a = {"wp_id": "a", "declared_write_set": ["src/a.py"]}
            b = {"wp_id": "b", "declared_write_set": ["src/b.py"]}
            def identity(packages, ts, digest):
                spec = {"work_packages": packages, "plan_anchor_digest": digest}
                return build_wave_supervision_session(root, {}, spec, now_ts=ts).wave_id
            self.assertEqual(identity([a, b], 10, "v1"), identity([b, a], 55, "v1"))
            self.assertNotEqual(identity([a, b], 10, "v1"), identity([a, b], 10, "v2"))


class TierSeatCostFirstTests(unittest.TestCase):
    def test_resolve_tier_seat_requests_cost_first_selection(self):
        from contextlib import ExitStack
        from synodx.interfaces.cli import dispatch_wave_supervision as mod

        captured = {}

        def fake_select(root, **kwargs):
            captured.update(kwargs)
            return None

        base_policy = {
            "cost_balance_mode": "weighted_then_cost",
            "ranking_preference": "capability_first",
            "include_pools": ["pool-a"],
        }
        patches = (
            (mod, "_discover_models_for_plan_review", mock.patch.object(
                mod, "_discover_models_for_plan_review",
                return_value=[{"pool": "pool-a", "model_id": "model-a"}])),
            (mod, "_row_tier", mock.patch.object(mod, "_row_tier", return_value="tier_s3")),
            (mod, "_load_executors_with_fallback", mock.patch.object(
                mod, "_load_executors_with_fallback", return_value=[{"entry": True}])),
            (mod, "_no_tool_view", mock.patch.object(
                mod, "_no_tool_view", return_value={"declared_readonly": True})),
            (mod, "resolve_evidence_policy", mock.patch.object(
                mod, "resolve_evidence_policy", return_value={})),
            (mod, "resolve_audit_capability_requirement", mock.patch.object(
                mod, "resolve_audit_capability_requirement", return_value={})),
            (mod, "build_selection_policy_from_effective_config", mock.patch.object(
                mod, "build_selection_policy_from_effective_config", return_value=dict(base_policy))),
            (mod, "select_seats", mock.patch.object(mod, "select_seats", side_effect=fake_select)),
            (mod, "load_project_active_cooldowns", mock.patch.object(
                mod, "load_project_active_cooldowns", return_value={})),
            (mod, "load_project_known_quota", mock.patch.object(
                mod, "load_project_known_quota", return_value={})),
            (mod, "load_project_pool_deficits", mock.patch.object(
                mod, "load_project_pool_deficits", return_value={})),
        )
        with ExitStack() as stack:
            for _owner, _attr, patcher in patches:
                stack.enter_context(patcher)
            result = mod._resolve_tier_seat(
                Path("."), {}, {"allow_paid": True, "max_credit_multiplier": 1.0},
                tier="tier_s3", now_ts=1, global_config_path=None)
        self.assertIsNone(result)
        from synodx.policy.routing.user_selection_policy import apply_user_selection_policy, validate_selection_policy
        selection_policy = captured["selection_policy"]
        self.assertEqual(selection_policy["cost_balance_mode"], "cost_first")
        self.assertEqual(selection_policy["ranking_preference"], "cost_first")
        self.assertEqual(selection_policy["include_pools"], ["pool-a"])
        self.assertNotIn("explicit_cost_balance_mode", selection_policy)
        self.assertNotIn("prefer_higher_capability", selection_policy)
        validate_selection_policy(selection_policy)
        applied = apply_user_selection_policy([], selection_policy, audit_roles=("MONITOR",))
        self.assertIs(applied["explicit_cost_balance_mode"], True)
        self.assertIs(applied["prefer_higher_capability"], False)


class FeatureWaveBarrierRegressionTests(unittest.TestCase):
    def _fixture(self, audit):
        from synodx.orchestration.dispatch.wave_outcome_barrier import FeatureWaveBarrier
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        _init_repo(self, repo)
        state = repo / "barrier-state"
        state.mkdir()
        dispatched = []

        def dispatch(args):
            dispatched.append(args)
            raise AssertionError("review must not dispatch")

        plan = {"plan_id": "plan-1", "plan_sha256": "a" * 64, "author_family": ["author"]}
        barrier = FeatureWaveBarrier(
            repo, state, plan, {"base_commit": "0" * 40}, dispatch, audit,
        )
        wp = {
            "wp_id": "WP-1", "stage_id": "stage-1", "verifier_id": "v1",
            "declared_write_set": ["src/a.py"], "task_markdown": "do work", "needs": [],
        }
        barrier.packages[wp["wp_id"]] = wp
        anchor = barrier._anchor(wp)
        barrier._save(wp, "candidate", {"anchor": anchor, "revision": 0, "authors": ["author"]})
        return barrier, wp, anchor, state, dispatched

    def test_review_rejects_candidate_anchor_drift(self):
        calls = []

        def audit(_args):
            calls.append(True)
            return {}

        barrier, wp, _anchor, _state, dispatched = self._fixture(audit)
        (barrier.root / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "feature_candidate_drift"):
            barrier.invoke(wp, "review", 0)
        self.assertEqual(calls, [])
        self.assertEqual(dispatched, [])

    def test_review_rejects_zero_vote_advisory_seat(self):
        calls = []

        def audit(args):
            calls.append(args)
            return {
                "working_tree_anchor": anchor, "working_tree_drifted": False,
                "review_route": {"review_metadata": args["review_metadata"]},
                "formal_quorum_satisfied": False, "all_passed": True,
                "exit_code": 0, "status": "passed", "code": "quorum_missing",
                "seats": [{"voting_weight": 0, "advisory_only": True, "verdict": "PASS"}],
            }

        barrier, wp, anchor, state, dispatched = self._fixture(audit)
        result = barrier.invoke(wp, "review", 0)
        self.assertEqual(result, {"status": "hold", "code": "feature_review_hold"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(list(state.glob("*-accepted.json")), [])
        self.assertEqual(dispatched, [])

    def test_review_accepts_formal_quorum_pass(self):
        calls = []

        def audit(args):
            calls.append(args)
            return {
                "working_tree_anchor": anchor, "working_tree_drifted": False,
                "review_route": {"review_metadata": args["review_metadata"]},
                "formal_quorum_satisfied": True, "all_passed": True,
                "exit_code": 0, "status": "passed",
                "seats": [
                    {"voting_weight": 1, "advisory_only": False, "verdict": "PASS"},
                    {"voting_weight": 1, "advisory_only": False, "verdict": "PASS"},
                ],
            }

        barrier, wp, anchor, state, dispatched = self._fixture(audit)
        result = barrier.invoke(wp, "review", 0)
        self.assertEqual(result, {"status": "accepted", "code": "feature_review_passed"})
        self.assertEqual(len(calls), 1)
        called = calls[0]
        self.assertEqual(called["wp_id"], "WP-1")
        self.assertEqual(called["write_set"], ["src/a.py"])
        self.assertEqual(called["code_anchor"], anchor["code_anchor"])
        self.assertEqual(called["base_commit"], barrier.head)
        barrier.verify_inputs([wp])
        accepted = barrier._load(wp, "accepted")
        self.assertEqual((accepted["anchor"], accepted["package"], accepted["revision"]),
                         (anchor, wp, 0))
        self.assertEqual(dispatched, [])


if __name__ == "__main__":
    unittest.main()
