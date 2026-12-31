"""Regression tests for Slice 2A-2a-1: 11th key, L2 predicate, single-seat & wave non-promotion."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import audit_wave_execution as awe
from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as bridge
from synodx.interfaces.cli import dispatch_cmd_audit_preflight as preflight
from synodx.interfaces.cli import dispatch_cmd_audit_runner as runner
from synodx.policy.config import config_governance_digest as cgd
from synodx.policy.config import layered_config_manager as lcm
from synodx.policy.routing import selection_audit_and_roles as sar
from synodx.policy.routing import selection_policy_evaluator as spe
from synodx.policy.routing import user_selection_policy as usp

_BASE_POLICY_DIGEST = "0581fda658495b333c4ef854a900f82cfe5affab9b29b531c5c1f539b775623a"
_LEGACY_10_KEY_DEFAULT = {
    "default_context_mode": "auto",
    "formal_seat_tool_access": "any",
    "advisory_seat_tool_access": "inherit",
    "packaged_context_max_bytes": 196608,
    "packaged_context_max_files": 20,
    "allow_attachment_offload": True,
    "max_wave_overflow_reroutes": 4,
    "audit_auto_failover_enabled": True,
    "audit_max_failover_attempts": 1,
    "audit_lazy_reprobe_on_config_changed": False,
}


def _load_effective(raw_audit_policy: dict | None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "coordination").mkdir()
        global_cfg = root / "global.json"
        global_cfg.write_text("{}", encoding="utf-8")
        proj_cfg: dict = {"schema": "project-coop-config/1", "project_id": "p"}
        if raw_audit_policy is not None:
            proj_cfg["audit_capability_policy"] = dict(raw_audit_policy)
        (root / "coordination" / "project-config.json").write_text(
            json.dumps(proj_cfg), encoding="utf-8"
        )
        return lcm.load_effective_config(root, global_config_path=global_cfg)["effective"]


def _legacy_10key_digests(raw_audit_policy: dict | None) -> tuple[str, str]:
    """Compute pre-11th-key selection and governance digests using frozen 10-key default."""
    norm_10 = (
        dict(_LEGACY_10_KEY_DEFAULT)
        if raw_audit_policy is None
        else {**_LEGACY_10_KEY_DEFAULT, **raw_audit_policy}
    )
    with (
        mock.patch.object(sar, "default_audit_capability_policy", return_value=dict(_LEGACY_10_KEY_DEFAULT)),
        mock.patch.object(spe, "default_audit_capability_policy", return_value=dict(_LEGACY_10_KEY_DEFAULT)),
        mock.patch.object(cgd, "default_audit_capability_policy", return_value=dict(_LEGACY_10_KEY_DEFAULT)),
        mock.patch.object(lcm, "default_audit_capability_policy", return_value=dict(_LEGACY_10_KEY_DEFAULT)),
        mock.patch.object(sar, "normalize_audit_capability_policy", return_value=dict(norm_10)),
        mock.patch.object(spe, "normalize_audit_capability_policy", return_value=dict(norm_10)),
        mock.patch.object(cgd, "normalize_audit_capability_policy", return_value=dict(norm_10)),
    ):
        sel_policy = usp.validate_selection_policy(
            None if raw_audit_policy is None else {"audit_capability_policy": dict(raw_audit_policy)}
        )
        sel_digest = usp._digest(sel_policy)
        eff = _load_effective(None)
        eff["audit_capability_policy"] = dict(norm_10)
        gov_digest = lcm.compute_effective_governance_policy_digest(eff)
    return sel_digest, gov_digest


def _current_digests(raw_audit_policy: dict | None) -> tuple[str, str]:
    sel_policy = usp.validate_selection_policy(
        None if raw_audit_policy is None else {"audit_capability_policy": dict(raw_audit_policy)}
    )
    eff = _load_effective(raw_audit_policy)
    return usp._digest(sel_policy), lcm.compute_effective_governance_policy_digest(eff)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo_with_file(root: Path, rel: str, content: bytes) -> tuple[str, str]:
    _git(root, "init")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "init")
    base = _git(root, "rev-parse", "HEAD")
    (root / rel).write_bytes(content)
    _git(root, "add", rel)
    _git(root, "commit", "-m", "target")
    return base, _git(root, "rev-parse", "HEAD")


class Slice2A2a1PolicyAndSingleSeatGuardTests(unittest.TestCase):
    def test_ac1_eleven_key_schema_predicate_truth_table_and_cross_version_digests(self) -> None:
        defaults = usp.default_audit_capability_policy()
        self.assertEqual(len(defaults), 13)
        self.assertIs(defaults["allow_auto_overflow_to_readonly_repo"], True)
        for bad in (1, 0, "false", None):
            with self.assertRaisesRegex(usp.SelectionPolicyError, "audit_capability_policy_invalid"):
                usp.normalize_audit_capability_policy({"allow_auto_overflow_to_readonly_repo": bad})

        expected_keys = {"applicable", "is_auto_escalation", "allowed", "reason"}
        cases = [
            (None, {"requested_context_mode": "inline", "effective_context_mode": "inline", "required_tool_access": "any"},
             {"applicable": False, "is_auto_escalation": False, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": False},
             {"requested_context_mode": "auto", "effective_context_mode": "inline", "required_tool_access": "any"},
             {"applicable": False, "is_auto_escalation": False, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": False},
             {"requested_context_mode": "auto", "effective_context_mode": "readonly_repo", "required_tool_access": "readonly_repo"},
             {"applicable": False, "is_auto_escalation": False, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": False},
             {"requested_context_mode": "packaged_repo", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
             {"applicable": False, "is_auto_escalation": False, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": False},
             {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"},
             {"applicable": True, "is_auto_escalation": False, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": True},
             {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
             {"applicable": True, "is_auto_escalation": True, "allowed": False, "reason": "overflow_unmediated_readonly_blocked"}),
            ({"allow_auto_overflow_to_readonly_repo": True, "allow_unmediated_readonly_overflow": True},
             {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
             {"applicable": True, "is_auto_escalation": True, "allowed": True, "reason": None}),
            ({"allow_auto_overflow_to_readonly_repo": False},
             {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
             {"applicable": True, "is_auto_escalation": True, "allowed": False, "reason": "overflow_to_readonly_repo_blocked"}),
        ]
        for pol, req, want in cases:
            got = usp.evaluate_overflow_readonly_promotion(pol, seat_requirement=req)
            self.assertEqual(set(got), expected_keys)
            self.assertEqual(got, want)

        old_base_sel, old_base_gov = _legacy_10key_digests(None)
        new_base_sel, new_base_gov = _current_digests(None)
        self.assertEqual(new_base_sel, _BASE_POLICY_DIGEST)
        self.assertEqual(new_base_sel, old_base_sel)
        self.assertEqual(new_base_gov, old_base_gov)

        partial = {"formal_seat_tool_access": "readonly_repo"}
        old_p_sel, old_p_gov = _legacy_10key_digests(partial)
        new_p_sel, new_p_gov = _current_digests(partial)
        self.assertNotEqual(new_p_sel, old_p_sel)
        self.assertNotEqual(new_p_gov, old_p_gov)

        false_sel, false_gov = _current_digests({"allow_auto_overflow_to_readonly_repo": False})
        self.assertNotEqual(false_sel, new_base_sel)
        self.assertNotEqual(false_gov, new_base_gov)

    def _run_resolve_case(
        self, *, seat_req: dict, effective: dict, tier_mode: str,
        overflow: bool, unsup: bool, p_err: str,
        wave_seat: bool = False, budget_max: int = 2,
        second_prepare=None,
    ):
        budget = preflight._OverflowBudget(budget_max)
        args = argparse.Namespace(_wave_scheduled_seat=wave_seat, _auto_preallocated_pool=False)
        base_fields = {"role": "REVIEW-1", "pool": "p1", "model": "m1", "code_anchor": "a" * 40}
        calls = {"n": 0}

        def _fake_prepare(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return ("", [], None, p_err, overflow, unsup)
            if second_prepare is not None:
                return second_prepare()
            return ("second-prompt", [{"kind": "inline"}], None, None, False, False)

        with (
            mock.patch.object(runner, "_select_audit_seat_auto", return_value=("p1", "m1", False)),
            mock.patch.object(runner, "_audit_seat_and_profile", return_value=("openai-gpt", {"pool": "p1"})),
            mock.patch.object(runner, "_prepare_audit_prompt", side_effect=_fake_prepare),
        ):
            res = runner._resolve_audit_attempt_context(
                Path("."), args, {}, effective, base_fields, seat_req, {}, tier_mode,
                1000, None, "Review", [], budget,
            )
        return res, budget

    def test_ac2_single_seat_four_steps_and_readonly_floor_copy_rebind(self) -> None:
        eff_false = {"audit_capability_policy": {"allow_auto_overflow_to_readonly_repo": False}}
        auto_pkg = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}

        # Byte overflow & unsupported_object both raise blocked with _process_spawned=False and 0 budget used.
        for ov, un, err_tok in (
            (True, False, "packaged_context_exceeds_byte_limit"),
            (False, True, "packaged_context_unsupported_object"),
        ):
            budget = preflight._OverflowBudget(2)
            args = argparse.Namespace(_wave_scheduled_seat=False, _auto_preallocated_pool=False)
            with (
                mock.patch.object(runner, "_select_audit_seat_auto", return_value=("p1", "m1", False)),
                mock.patch.object(runner, "_audit_seat_and_profile", return_value=("openai-gpt", {"pool": "p1"})),
                mock.patch.object(runner, "_prepare_audit_prompt", return_value=("", [], None, err_tok, ov, un)),
                self.assertRaises(ValueError) as ctx,
            ):
                runner._resolve_audit_attempt_context(
                    Path("."), args, {}, eff_false, {"role": "REVIEW-1", "pool": "p1", "model": "m1"},
                    dict(auto_pkg), {}, "auto", 1000, None, "Review", [], budget,
                )
            self.assertEqual(getattr(ctx.exception, "code", None), "overflow_to_readonly_repo_blocked")
            self.assertIs(getattr(ctx.exception, "_process_spawned", None), False)
            self.assertEqual(budget.used, 0)

        # Explicit & non-preallocated locked_pool preserve original p_err with 0 budget used.
        for tm in ("explicit", "locked_pool"):
            with self.assertRaisesRegex(ValueError, "packaged_context_exceeds_byte_limit"):
                self._run_resolve_case(
                    seat_req=dict(auto_pkg), effective=eff_false, tier_mode=tm,
                    overflow=True, unsup=False, p_err="packaged_context_exceeds_byte_limit",
                )

        # Readonly-floor copy-and-rebind with overflow_budget=0 leaves caller seat_req untouched.
        caller_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "readonly_repo"}
        res, budget = self._run_resolve_case(
            seat_req=caller_req, effective=eff_false, tier_mode="auto",
            overflow=True, unsup=False, p_err="packaged_context_exceeds_byte_limit", budget_max=0,
        )
        fields_out, req_out, _, _, prompt_out, _, _, rerouted = res
        self.assertEqual(caller_req["effective_context_mode"], "packaged_repo")
        self.assertEqual(req_out["effective_context_mode"], "readonly_repo")
        self.assertEqual(req_out["effective_source"], "readonly_floor_packaged_overflow_no_budget")
        self.assertEqual(fields_out["_seat_req"]["effective_context_mode"], "readonly_repo")
        self.assertEqual(prompt_out, "second-prompt")
        self.assertFalse(rerouted)
        self.assertEqual(budget.used, 0)

        # Readonly-floor second prepare failure fails closed with p_err2.
        with self.assertRaisesRegex(ValueError, "second_prepare_failed"):
            self._run_resolve_case(
                seat_req=dict(caller_req), effective=eff_false, tier_mode="auto",
                overflow=True, unsup=False, p_err="packaged_context_exceeds_byte_limit", budget_max=0,
                second_prepare=lambda: ("", [], None, "second_prepare_failed", False, False),
            )

        # Non-applicable modes (inline, readonly_repo, explicit packaged_repo) preserve original p_err even on wave seats.
        for req in (
            {"requested_context_mode": "auto", "effective_context_mode": "inline", "required_tool_access": "any"},
            {"requested_context_mode": "auto", "effective_context_mode": "readonly_repo", "required_tool_access": "readonly_repo"},
            {"requested_context_mode": "packaged_repo", "effective_context_mode": "packaged_repo", "required_tool_access": "any"},
        ):
            for ws in (False, True):
                with self.assertRaisesRegex(ValueError, "packaged_context_exceeds_executor_limit"):
                    self._run_resolve_case(
                        seat_req=req, effective=eff_false, tier_mode="auto",
                        overflow=True, unsup=False, p_err="packaged_context_exceeds_executor_limit",
                        wave_seat=ws,
                    )

    def test_ac2_wave_end_to_end_prepare_exception_to_recovery_non_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base, head = _init_repo_with_file(root, "big.py", b"a" * 8000)
            policy_false = {**usp.default_audit_capability_policy(), "allow_auto_overflow_to_readonly_repo": False}
            policy_true = {
                **usp.default_audit_capability_policy(),
                "allow_auto_overflow_to_readonly_repo": True,
                "allow_unmediated_readonly_overflow": True,
            }

            def _simulate_wave_overflow(purpose: str, policy: dict, limit_bytes: int, pkg_max: int):
                pol = {**policy, "packaged_context_max_bytes": pkg_max}
                seat_req = usp.resolve_audit_capability_requirement("REVIEW-1", audit_purpose=purpose, audit_policy=pol)
                args = argparse.Namespace(base_commit=base, write_set=["big.py"], _wave_scheduled_seat=True, _auto_preallocated_pool=False)
                with (
                    mock.patch.object(runner, "_select_audit_seat_auto", return_value=("p1", "m1", False)),
                    mock.patch.object(runner, "_audit_seat_and_profile", return_value=("openai-gpt", {"max_input_bytes": limit_bytes, "supports_attachments": False})),
                    self.assertRaises(ValueError) as exc_ctx,
                ):
                    runner._resolve_audit_attempt_context(
                        root, args, {}, {"audit_capability_policy": pol},
                        {"role": "REVIEW-1", "pool": "p1", "model": "m1", "code_anchor": head},
                        dict(seat_req), {}, "explicit", 1000, None, "x" * 5000, [],
                        preflight._OverflowBudget(2),
                    )
                exc = exc_ctx.exception
                outcome = awe._audit_exception_outcome(
                    {"profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt"},
                    1, str(root / "r.json"), "d1", exc, 5, {}, {},
                )
                budget = preflight._OverflowBudget(2)
                role_req_copy = dict(seat_req)
                state = {
                    "audit_capability_policy": pol,
                    "role_requirements": {"REVIEW-1": role_req_copy},
                    "overflow_budget": budget,
                    "remaining_roles": [],
                    "remaining_advisory_roles": [],
                    "used_profiles": {"p1:m1"},
                    "locked_formal_profiles": {"REVIEW-1": "p1:m1"},
                    "locked_formal_seats": {},
                    "selected_families": {"openai-gpt"},
                    "reasons": [],
                }
                recovered = awf._try_wave_failure_recovery(
                    "WP-1", "REVIEW-1", "p1:m1", "p1", outcome, state, {"p1:m1"}, {"p1": 1}, set()
                )
                return recovered, budget.used, role_req_copy, state["remaining_roles"]

            # 1) inline (plan_review) & readonly_repo (repo_audit) executor over-limit: no recovery, 0 budget.
            for purpose in ("plan_review", "repo_audit"):
                rec, used, req_after, rem = _simulate_wave_overflow(purpose, policy_false, 4096, 196608)
                self.assertFalse(rec)
                self.assertEqual(used, 0)
                self.assertEqual(rem, [])
                self.assertNotEqual(req_after.get("stripped_packaged_blocks"), True)

            # 2) diff_review (packaged_repo) overflow with allow_auto_overflow_to_readonly_repo=False: no recovery.
            rec, used, req_after, rem = _simulate_wave_overflow("diff_review", policy_false, 65536, 4096)
            self.assertFalse(rec)
            self.assertEqual(used, 0)
            self.assertEqual(rem, [])
            self.assertEqual(req_after["required_tool_access"], "any")
            self.assertEqual(req_after["effective_context_mode"], "packaged_repo")

            # 2b) Direct wave predicate not-allowed arm with raw overflow outcome (even without exception rewrite).
            raw_ov_outcome = {
                "profile_id": "p1:m1", "pool": "p1", "model_id": "m1", "origin_family": "openai-gpt",
                "status": "failed", "reason": "packaged_context_overflow_needs_reroute",
                "process_spawned": False,
            }
            raw_budget = preflight._OverflowBudget(2)
            raw_req = {"requested_context_mode": "auto", "effective_context_mode": "packaged_repo", "required_tool_access": "any"}
            raw_state = {
                "audit_capability_policy": policy_false,
                "role_requirements": {"REVIEW-1": raw_req},
                "overflow_budget": raw_budget,
                "remaining_roles": [], "remaining_advisory_roles": [],
                "used_profiles": {"p1:m1"}, "locked_formal_profiles": {"REVIEW-1": "p1:m1"},
                "locked_formal_seats": {}, "selected_families": {"openai-gpt"}, "reasons": [],
            }
            self.assertFalse(
                awf._try_wave_failure_recovery(
                    "WP-1", "REVIEW-1", "p1:m1", "p1", raw_ov_outcome, raw_state, {"p1:m1"}, {"p1": 1}, set()
                )
            )
            self.assertEqual(raw_budget.used, 0)
            self.assertEqual(raw_req["required_tool_access"], "any")
            self.assertEqual(raw_state["remaining_roles"], [])

            # 3) Positive control: diff_review overflow with explicit unmediated opt-in reserves budget & recovers.
            rec, used, req_after, rem = _simulate_wave_overflow("diff_review", policy_true, 65536, 4096)
            self.assertTrue(rec)
            self.assertEqual(used, 0)
            self.assertEqual(req_after.get("_overflow_budget_reservation_key"), "WP-1:REVIEW-1")
            self.assertEqual(rem, ["REVIEW-1"])
            self.assertEqual(req_after["required_tool_access"], "readonly_repo")
            self.assertEqual(req_after["effective_context_mode"], "readonly_repo")


if __name__ == "__main__":
    unittest.main()
