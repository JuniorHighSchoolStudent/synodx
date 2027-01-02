"""Acceptance tests (AC-1..AC-4) for Slice 3A-1B-1: Working-Tree 1R & WP Tier/Run-Plan Binding."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_dispatch_parser import register_dispatch_subcommand
from synodx.interfaces.cli.dispatch_working_tree_runner import run_working_tree_audit_quorum
from synodx.interfaces.cli.dispatch_working_tree_scope import resolve_working_tree_audit_scope
from synodx.interfaces.remote.mcp_orchestration_tools import tool_review_working_tree
from synodx.interfaces.remote.mcp_stdio_server import build_default_mcp_tools
from synodx.orchestration.dispatch.working_tree_audit import (
    canonical_working_tree_run_dir,
    canonical_working_tree_staging_paths,
    compute_working_tree_anchor,
    summarize_working_tree_seat_result,
    write_working_tree_run_plan,
)
from synodx.orchestration.sessions.handshake_evidence_verifier import verify_review_receipt_file
from synodx.policy.plan_review.review_scope_cascade_rules import RoutineReviewScopePolicyError
from synodx.policy.plan_review.working_tree_quorum_rules import (
    evaluate_working_tree_entry_quorum,
    evaluate_working_tree_result_quorum,
    working_tree_logical_audit_id,
    working_tree_wave_id,
)
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")


def _init_repo(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "app.py").write_text("v = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    brief = root / "brief.md"
    brief.write_text("# Audit Brief\nReview app.py.\n", encoding="utf-8")
    return brief


def _opt_in_1r_cfg(*, strategy: str = "advisory_plus_1r1s", adv_enabled: bool = True,
                   adv_count: int = 1, milestone_enabled: bool = True,
                   nested_mode: str = "on_disagreement", top_mode: str = "on_disagreement",
                   protected: list[str] | None = None) -> dict:
    return {
        "project_id": "wt-1r-test",
        "tier_taxonomy_version": 2,
        "protected_paths": list(protected or ["AGENTS.md"]),
        "plan_cross_review_mode": top_mode,
        "quorum_min_reviewers": 2,
        "quorum_min_supervisors": 1,
        "audit_quorum_shortage_strategy": strategy,
        "advisory_seats_enabled": adv_enabled,
        "advisory_seat_count": adv_count,
        "degraded_audit_fallback_tiers": ["tier_s2"],
        "routine_package_review_policy": {
            "enabled": True,
            "plan_cross_review_mode": nested_mode,
            "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
            "max_write_set_files": 8,
            "min_formal_seats": 1,
            "milestone_enabled": milestone_enabled,
            "milestone_max_write_set_files": 24,
            "milestone_min_formal_seats": 1,
        },
    }


def _make_fake_dispatch(seat_specs: dict[str, tuple[str, str, str, str, str]], *, seen: dict | None = None):
    def _fn(seat_args):
        role = seat_args.audit_exec_seat
        if seen is not None:
            seen.setdefault("roles", []).append(role)
            seen.setdefault("tiers_prop", []).append((role, getattr(seat_args, "_effective_audit_role_min_tiers", None)))
        pool, model, fam, tier, verdict = seat_specs[role]
        is_adv = role.startswith("ADVISORY-")
        prefix = "ADVISORY_VERDICT: " if is_adv else "VERDICT: "
        raw_bytes = f"{prefix}{verdict}\nChecked {role}.\n".encode("utf-8")
        raw_p, wp_p = Path(seat_args.raw_output), Path(seat_args.wp_audit_receipt)
        raw_p.parent.mkdir(parents=True, exist_ok=True)
        raw_p.write_bytes(raw_bytes)
        disp_id = f"disp-{role.lower()}"
        seat_obj = {
            "role": role, "pool": pool, "model_id": model, "family": fam,
            "profile_id": f"{pool}:{model}", "tier": tier,
        }
        if is_adv:
            seat_obj.update(advisory_only=True, voting_weight=0)
        wp_doc = {
            "schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2,
            "wp_id": seat_args.wp_id, "slice_id": seat_args.slice_id,
            "wave_id": getattr(seat_args, "wave_id", None),
            "logical_audit_id": getattr(seat_args, "logical_audit_id", None),
            "dispatch_id": disp_id, "code_anchor_commit": seat_args.code_anchor,
            "verdict": verdict, "seat": seat_obj,
            "raw_receipt_path": str(raw_p),
            "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        if is_adv:
            wp_doc.update(advisory_only=True, voting_weight=0, tier=tier)
        wp_p.write_text(json.dumps(wp_doc), encoding="utf-8")
        return {
            "status": "dispatched", "dispatch_id": disp_id,
            "execution": {"duration_ms": 15, "executed_seat": seat_obj},
        }, 0

    return _fn


def _wt_args(root: Path, brief: Path, *, review_scope: str = "routine",
             audit_roles: str | None = None, write_set: list[str] | None = None,
             wp_id: str = "WP-1R", slice_id: str = "SLICE-1R") -> SimpleNamespace:
    return SimpleNamespace(
        project_root=root, policy=None, task_file=brief,
        plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
        ephemeral_worktree=False, author_family=["google-gemini"],
        write_set=list(write_set or ["app.py"]), audit_roles=audit_roles,
        review_scope=review_scope, wp_id=wp_id, slice_id=slice_id,
        formal_seat_family=[], probe_budget="0", probe_all_pools=False,
    )


def _write_receipt(root: Path, name: str, payload: dict) -> Path:
    path = root / ".git" / "synodx" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _build_strict_receipt(
    root: Path, write_set: list[str], *, wp_id: str, run_id: str, review_scope: str,
    authors: list[str], seats: list[tuple[str, str, str, str, str, str]],
    shortage_triggered: bool = False, shortage_strategy: str | None = None,
    slice_id: str = "SLICE-T", all_passed: bool = True,
) -> tuple[Path, dict]:
    anchor = compute_working_tree_anchor(root, write_set)
    run_dir = canonical_working_tree_run_dir(root, wp_id, run_id=run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    roles = [s[0] for s in seats]
    formal_roles = [r for r in roles if not r.startswith("ADVISORY-")]
    rp_path, rp_sha = write_working_tree_run_plan(root, run_dir, {
        "schema": "working-tree-audit-run-plan/1", "wp_id": wp_id, "slice_id": slice_id,
        "run_id": run_id, "wave_id": working_tree_wave_id(run_id),
        "code_anchor": anchor["code_anchor"], "review_scope": review_scope,
        "author_families": list(authors), "required_formal_roles": formal_roles,
        "dispatched_roles": roles,
        "logical_audit_ids": {r: working_tree_logical_audit_id(run_id, r) for r in roles},
        "shortage_triggered": shortage_triggered, "shortage_strategy": shortage_strategy,
    })
    seat_rows = []
    for role, pool, model, fam, tier, verdict in seats:
        is_adv = role.startswith("ADVISORY-")
        raw_p, wp_p = canonical_working_tree_staging_paths(root, wp_id, role, run_id=run_id)
        prefix = "ADVISORY_VERDICT: " if is_adv else "VERDICT: "
        raw_bytes = f"{prefix}{verdict}\nOK\n".encode("utf-8")
        raw_p.write_bytes(raw_bytes)
        seat_obj = {
            "role": role, "pool": pool, "model_id": model, "family": fam,
            "profile_id": f"{pool}:{model}", "tier": tier,
        }
        if is_adv:
            seat_obj.update(advisory_only=True, voting_weight=0)
        wp_doc = {
            "schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2,
            "wp_id": wp_id, "slice_id": slice_id, "dispatch_id": f"d-{role}",
            "wave_id": working_tree_wave_id(run_id),
            "logical_audit_id": working_tree_logical_audit_id(run_id, role),
            "code_anchor_commit": anchor["code_anchor"], "verdict": verdict,
            "seat": seat_obj, "raw_receipt_path": str(raw_p),
            "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        if is_adv:
            wp_doc.update(advisory_only=True, voting_weight=0, tier=tier)
        wp_bytes = json.dumps(wp_doc).encode("utf-8")
        wp_p.write_bytes(wp_bytes)
        ok_flag = verdict in ("PASS", "CLEAR", "CONCERNS") if is_adv else verdict in ("PASS", "SUPPORT")
        seat_rows.append({
            "role": role, "ok": ok_flag, "exit_code": 0, "advisory_only": is_adv,
            "voting_weight": 0 if is_adv else 1, "status": "dispatched", "verdict": verdict,
            "pool": pool, "model_id": model, "family": fam, "profile_id": f"{pool}:{model}",
            "tier": tier, "tier_taxonomy_version": 2, "dispatch_id": f"d-{role}",
            "wp_receipt_sha256": hashlib.sha256(wp_bytes).hexdigest(),
            "raw_output_path": str(raw_p), "wp_audit_receipt_path": str(wp_p),
        })
    payload = {
        "schema": "working-tree-audit-receipt/1", "tier_taxonomy_version": 2,
        "all_passed": all_passed, "review_scope": review_scope,
        "requested_review_scope": review_scope, "review_depth": "lightweight" if review_scope == "routine" else "deep",
        "min_formal_seats": 1 if review_scope in ("routine", "milestone") else 2,
        "escalated_from_routine": False, "escalated_to_major": False,
        "required_formal_roles": formal_roles, "shortage_triggered": shortage_triggered,
        "shortage_strategy": shortage_strategy, "run_plan_path": str(rp_path),
        "run_plan_sha256": rp_sha, "project_root": str(root.resolve()),
        "wp_id": wp_id, "slice_id": slice_id, "run_id": run_id,
        "author_families": list(authors), "family_collision": False,
        "working_tree_drifted": False, "working_tree_anchor": anchor, "seats": seat_rows,
    }
    return _write_receipt(root, f"rec-{run_id}.json", payload), payload


class WorkingTreeFourTierSingleReviewerTests(unittest.TestCase):
    def test_ac1_cli_mcp_milestone_disabled_and_advisory_disabled(self) -> None:
        parser = argparse.ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers(dest="cmd"))
        parsed = parser.parse_args(["dispatch", "--task-file", "b.md", "--review-scope", "milestone"])
        self.assertEqual(parsed.review_scope, "milestone")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            brief = _init_repo(root)
            specs = {s["name"]: s["inputSchema"] for s in build_default_mcp_tools(root)["specs"]}
            self.assertEqual(specs["coop_review_working_tree"]["properties"]["review_scope"]["enum"], ["major", "milestone", "routine"])
            write_active_test_config(root, _opt_in_1r_cfg(milestone_enabled=False, adv_enabled=False))
            called: list[str] = []
            with self.assertRaises(RoutineReviewScopePolicyError) as ms_err:
                run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="milestone"), lambda sa: called.append(sa.audit_exec_seat) or ({}, 0))
            self.assertEqual(ms_err.exception.code, "milestone_policy_disabled")
            self.assertEqual(called, [])
            with self.assertRaisesRegex(ValueError, "advisory_seats_disabled"):
                run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", audit_roles="REVIEW-1,ADVISORY-1"), lambda sa: called.append(sa.audit_exec_seat) or ({}, 0))
            self.assertEqual(called, [])
            with mock.patch("synodx.interfaces.cli.dispatch_cmd_entrypoint._dispatch_audit", side_effect=lambda sa: called.append(sa.audit_exec_seat) or ({}, 0)):
                with self.assertRaisesRegex(ValueError, "advisory_seats_disabled"):
                    tool_review_working_tree(root, None, None, {
                        "author_family": "google-gemini", "write_set": ["app.py"],
                        "task_file": str(brief), "review_scope": "routine", "audit_roles": "REVIEW-1,ADVISORY-1",
                    })
            self.assertEqual(called, [])

    def test_ac2_1r_routine_milestone_matrix_strict_hold_and_run_plan_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            brief = _init_repo(root)
            cfg = _opt_in_1r_cfg(milestone_enabled=True, adv_enabled=True)
            write_active_test_config(root, cfg)
            specs = {
                "REVIEW-1": ("p-codex", "m-s2", "openai", "tier_s2", "PASS"),
                "REVIEW-2": ("p-ds", "m-ds", "deepseek", "tier_s2", "PASS"),
                "SUP-1": ("p-xai", "m-grok", "xai", "tier_s2", "SUPPORT"),
                "ADVISORY-1": ("p-gem", "m-s1", "google-gemini", "tier_s1", "CLEAR"),
            }
            for scope_name in ("routine", "milestone"):
                seen: dict = {}
                rec, code = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope=scope_name, wp_id=f"WP-{scope_name}"), _make_fake_dispatch(specs, seen=seen))
                self.assertEqual(code, 0, rec)
                self.assertEqual(rec["review_scope"], scope_name)
                self.assertEqual(rec["required_formal_roles"], ["REVIEW-1"])
                self.assertEqual(rec["min_formal_seats"], 1)
                self.assertEqual(rec["review_depth"], "lightweight" if scope_name == "routine" else "deep")
                self.assertEqual(seen["roles"], ["REVIEW-1"])
                self.assertEqual(rec["seats"][0]["tier"], "tier_s2")
                self.assertEqual(len(rec["seats"][0]["wp_receipt_sha256"]), 64)
                rp_p = _write_receipt(root, f"ok-{scope_name}.json", rec)
                verified = verify_review_receipt_file(root, cfg, str(rp_p), ["app.py"])
                self.assertTrue(verified["all_passed"])
                # Non-shortage 1R+1S, 2R-no-SUP, SUP-only rejected at entry
                for bad_roles, pat in (("REVIEW-1,SUP-1", "insufficient_formal_audit_roles"), ("REVIEW-1,REVIEW-2", "insufficient_formal_audit_roles"), ("SUP-1", "single_reviewer_must_be_review_role")):
                    with self.assertRaisesRegex(ValueError, pat):
                        run_working_tree_audit_quorum(_wt_args(root, brief, review_scope=scope_name, audit_roles=bad_roles), _make_fake_dispatch(specs))
                # Explicit 2R+1S passes cleanly
                rec_full, code_full = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope=scope_name, audit_roles="REVIEW-1,REVIEW-2,SUP-1", wp_id=f"WP-FULL-{scope_name}"), _make_fake_dispatch(specs))
                self.assertEqual(code_full, 0, rec_full)
                self.assertTrue(verify_review_receipt_file(root, cfg, str(_write_receipt(root, f"full-{scope_name}.json", rec_full)), ["app.py"])["all_passed"])
            # Advisory seat never inherits tier_s2 floor & rejects tier_s2 advisory with advisory_tier_invalid
            seen_adv: dict = {}
            rec_adv, code_adv = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", audit_roles="REVIEW-1,ADVISORY-1", wp_id="WP-ADV"), _make_fake_dispatch(specs, seen=seen_adv))
            self.assertEqual(code_adv, 0, rec_adv)
            self.assertEqual(dict(seen_adv["tiers_prop"])["ADVISORY-1"], None)
            bad_adv_specs = {**specs, "ADVISORY-1": ("p-gem", "m-s2", "google-gemini", "tier_s2", "CLEAR")}
            rec_bad_adv, code_bad_adv = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", audit_roles="REVIEW-1,ADVISORY-1", wp_id="WP-BAD-ADV"), _make_fake_dispatch(bad_adv_specs))
            self.assertEqual(code_bad_adv, 2)
            self.assertEqual(rec_bad_adv["seats"][1]["error_code"], "advisory_tier_invalid")
            # Formal WP declaring advisory_only=True/voting_weight=0 & advisory WP top-level tier conflict both rejected!
            def _bad_formal_wp(sa):
                res, c = _make_fake_dispatch(specs)(sa)
                wp_p = Path(sa.wp_audit_receipt)
                d = json.loads(wp_p.read_text(encoding="utf-8"))
                d["seat"].update(advisory_only=True, voting_weight=0)
                wp_p.write_text(json.dumps(d), encoding="utf-8")
                return res, c
            rec_bf, code_bf = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", wp_id="WP-BF"), _bad_formal_wp)
            self.assertEqual((code_bf, rec_bf["seats"][0]["error_code"]), (2, "wp_receipt_binding_mismatch"))
            def _bad_adv_top_tier(sa):
                res, c = _make_fake_dispatch(specs)(sa)
                if sa.audit_exec_seat == "ADVISORY-1":
                    wp_p = Path(sa.wp_audit_receipt)
                    d = json.loads(wp_p.read_text(encoding="utf-8"))
                    d["tier"] = "tier_s2"
                    wp_p.write_text(json.dumps(d), encoding="utf-8")
                return res, c
            rec_at, code_at = run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", audit_roles="REVIEW-1,ADVISORY-1", wp_id="WP-AT"), _bad_adv_top_tier)
            self.assertEqual((code_at, rec_at["seats"][1]["error_code"]), (2, "advisory_tier_invalid"))
            # Run-plan collision rejected fail-closed
            rdir = canonical_working_tree_run_dir(root, "WP-COL", run_id="r-col")
            write_working_tree_run_plan(root, rdir, {"schema": "working-tree-audit-run-plan/1"})
            with self.assertRaisesRegex(ValueError, "working_tree_run_plan_collision"):
                write_working_tree_run_plan(root, rdir, {"schema": "working-tree-audit-run-plan/1"})
            # strict_hold rejects 1R even with min_formal_seats=1
            strict_cfg = _opt_in_1r_cfg(strategy="strict_hold")
            write_active_test_config(root, strict_cfg)
            with self.assertRaisesRegex(ValueError, "insufficient_formal_audit_roles"):
                run_working_tree_audit_quorum(_wt_args(root, brief, review_scope="routine", audit_roles="REVIEW-1"), _make_fake_dispatch(specs))
            # Core gate path (working_tree_quorum_rules.py) escalates to major
            _, _, esc = resolve_working_tree_audit_scope(_wt_args(root, brief, review_scope="routine"), {"effective": cfg, "selection_policy": {}}, write_set=["synodx/policy/plan_review/working_tree_quorum_rules.py"], project_root=root)
            self.assertEqual(esc["effective_scope"], "major")
            self.assertEqual(esc["escalation_reason"], "touches_core_gate_file")

    def test_ac2_ac3_shortage_rules_and_same_origin_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            cfg_1r1s = _opt_in_1r_cfg(strategy="advisory_plus_1r1s")
            cfg_deg = _opt_in_1r_cfg(strategy="advisory_plus_2r1s_degraded")
            # 1) advisory_plus_1r1s valid same-origin advisory PASS
            rp_ok, pl_ok = _build_strict_receipt(
                root, ["app.py"], wp_id="WP-S1", run_id="r-s1", review_scope="major",
                authors=["google-gemini"], shortage_triggered=True, shortage_strategy="advisory_plus_1r1s",
                seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"),
                       ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"),
                       ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "CLEAR")],
            )
            self.assertTrue(verify_review_receipt_file(root, cfg_1r1s, str(rp_ok), ["app.py"])["all_passed"])
            # Outer-only author_families tamper rejected
            tampered_1 = _write_receipt(root, "tamp-auth-1.json", {**pl_ok, "author_families": ["google-gemini", "anthropic"]})
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg_1r1s, str(tampered_1), ["app.py"])
            # Unrelated-family advisory rejected
            rp_unrel, _ = _build_strict_receipt(
                root, ["app.py"], wp_id="WP-S2", run_id="r-s2", review_scope="major",
                authors=["google-gemini"], shortage_triggered=True, shortage_strategy="advisory_plus_1r1s",
                seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"),
                       ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"),
                       ("ADVISORY-1", "p4", "m4", "anthropic", "tier_s1", "CLEAR")],
            )
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg_1r1s, str(rp_unrel), ["app.py"])
            # advisory_seat_count=0 & disabled advisory & empty/unknown strategy rejected
            for bad_cfg in ({**cfg_1r1s, "advisory_seat_count": 0}, {**cfg_1r1s, "advisory_seats_enabled": False}, cfg_deg):
                with self.assertRaises(RoleHandshakePolicyError):
                    verify_review_receipt_file(root, bad_cfg, str(rp_ok), ["app.py"])
            # 2) advisory_plus_2r1s_degraded: full 2R+1S with 1 S1 REVIEW + 1 S2 REVIEW + S1 SUP + same-origin S1 ADV -> PASS
            rp_deg_ok, pl_deg_ok = _build_strict_receipt(
                root, ["app.py"], wp_id="WP-D1", run_id="r-d1", review_scope="major",
                authors=["google-gemini"], shortage_triggered=True, shortage_strategy="advisory_plus_2r1s_degraded",
                seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"),
                       ("REVIEW-2", "p5", "m5", "deepseek", "tier_s2", "PASS"),
                       ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"),
                       ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "PASS")],
            )
            self.assertTrue(verify_review_receipt_file(root, cfg_deg, str(rp_deg_ok), ["app.py"])["all_passed"])
            # Outer-only author_families tamper on degraded rejected
            tampered_d = _write_receipt(root, "tamp-auth-d.json", {**pl_deg_ok, "author_families": ["google-gemini", "anthropic"]})
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg_deg, str(tampered_d), ["app.py"])
            # Degraded shortfall (1R+1S), all-degraded REVIEWs (0 S1 REVIEW), degraded SUP, normal major S2 all rejected!
            for tag, trig, strat, seats in (
                ("d-shortfall", True, "advisory_plus_2r1s_degraded", [("REVIEW-1", "p1", "m1", "openai", "tier_s2", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"), ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "PASS")]),
                ("d-all-s2", True, "advisory_plus_2r1s_degraded", [("REVIEW-1", "p1", "m1", "openai", "tier_s2", "PASS"), ("REVIEW-2", "p5", "m5", "deepseek", "tier_s2", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"), ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "PASS")]),
                ("d-bad-sup", True, "advisory_plus_2r1s_degraded", [("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"), ("REVIEW-2", "p5", "m5", "deepseek", "tier_s2", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s2", "SUPPORT"), ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "PASS")]),
                ("normal-major-s2", False, None, [("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"), ("REVIEW-2", "p5", "m5", "deepseek", "tier_s2", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT")]),
            ):
                bad_p, _ = _build_strict_receipt(root, ["app.py"], wp_id=f"WP-{tag}", run_id=f"r-{tag}", review_scope="major", authors=["google-gemini"], shortage_triggered=trig, shortage_strategy=strat, seats=seats)
                with self.assertRaises(RoleHandshakePolicyError, msg=tag):
                    verify_review_receipt_file(root, cfg_deg, str(bad_p), ["app.py"])
            # Empty/unknown shortage strategy rejected at producer result too
            ok_empty, _, _, err_empty = evaluate_working_tree_result_quorum(cfg_1r1s, [], ["google-gemini"], shortage_triggered=True, shortage_strategy=None)
            self.assertFalse(ok_empty)
            self.assertEqual(err_empty, "review_receipt_integrity_failed")

    def test_ac3_handshake_1r_strict_binding_config_paths_and_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            cfg = _opt_in_1r_cfg(strategy="advisory_plus_1r1s")
            # 1) Nested always vs top-level always
            rp_1r, pl_1r = _build_strict_receipt(root, ["app.py"], wp_id="WP-C1", run_id="r-c1", review_scope="routine", authors=["google-gemini"], seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s2", "PASS")])
            self.assertTrue(verify_review_receipt_file(root, _opt_in_1r_cfg(top_mode="always", nested_mode="on_disagreement"), str(rp_1r), ["app.py"])["all_passed"])
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, _opt_in_1r_cfg(nested_mode="always"), str(rp_1r), ["app.py"])
            # Post-audit tightened protected_paths / milestone_enabled=False / strict_hold reject 1R
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, _opt_in_1r_cfg(protected=["app.py"]), str(rp_1r), ["app.py"])
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, _opt_in_1r_cfg(strategy="strict_hold"), str(rp_1r), ["app.py"])
            # 2) 1R rework receipt (CHANGES_REQUESTED) returns all_passed=False & rejecting_seat_tuples
            rp_rw, _ = _build_strict_receipt(root, ["app.py"], wp_id="WP-RW", run_id="r-rw", review_scope="routine", authors=["google-gemini"], seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s2", "CHANGES_REQUESTED")], all_passed=False)
            rw_res = verify_review_receipt_file(root, cfg, str(rp_rw), ["app.py"])
            self.assertFalse(rw_res["all_passed"])
            self.assertEqual(rw_res["rejecting_seat_tuples"], [("p1", "m1", "openai")])
            # 3) Zero-weight SUP-1 beside passing REVIEW-1 rejected before floor resolution
            zero_sup = {**pl_1r, "seats": [pl_1r["seats"][0], {**pl_1r["seats"][0], "role": "SUP-1", "voting_weight": 0, "advisory_only": True}]}
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(_write_receipt(root, "zero-sup.json", zero_sup)), ["app.py"])
            # 4) Stripped vetoing seat + stripped outer keys + deleted run-plan.json STILL caught via WP wt-run:/wt-seat: markers!
            rp_3r, pl_3r = _build_strict_receipt(
                root, ["app.py"], wp_id="WP-3R", run_id="r-3r", review_scope="major", authors=["google-gemini"],
                seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"), ("REVIEW-2", "p2", "m2", "deepseek", "tier_s1", "PASS"),
                       ("REVIEW-3", "p3", "m3", "anthropic", "tier_s1", "CHANGES_REQUESTED"), ("SUP-1", "p4", "m4", "xai", "tier_s1", "SUPPORT")],
                all_passed=True,
            )
            Path(pl_3r["run_plan_path"]).unlink()
            stripped = {
                "schema": "working-tree-audit-receipt/1", "all_passed": True, "project_root": str(root.resolve()),
                "wp_id": "WP-3R", "slice_id": "SLICE-T", "run_id": "r-3r", "family_collision": False,
                "working_tree_drifted": False, "working_tree_anchor": pl_3r["working_tree_anchor"],
                "seats": [{k: v for k, v in s.items() if k not in ("wp_receipt_sha256", "tier", "tier_taxonomy_version")} for s in pl_3r["seats"] if s["role"] != "REVIEW-3"],
            }
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(_write_receipt(root, "stripped-3r.json", stripped)), ["app.py"])
            # 5) Colliding formal families with forged family_collision=False rejected
            rp_col, _ = _build_strict_receipt(root, ["app.py"], wp_id="WP-FC", run_id="r-fc", review_scope="routine", authors=["google-gemini"], seats=[("REVIEW-1", "p1", "m1", "google-gemini", "tier_s2", "PASS")])
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(rp_col), ["app.py"])
            # 6) Non-canonical directory rejected even with valid run-plan.json
            bad_dir = root / ".git" / "synodx" / "non-canonical"
            bad_dir.mkdir(parents=True, exist_ok=True)
            fake_rp = bad_dir / "run-plan.json"
            fake_rp.write_bytes(Path(pl_1r["run_plan_path"]).read_bytes())
            non_canon = {**pl_1r, "run_plan_path": str(fake_rp)}
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(_write_receipt(root, "non-canon.json", non_canon)), ["app.py"])
            # 7) Role-bound verdict violation: REVIEW-1 with SUPPORT rejected
            raw_p, wp_p = canonical_working_tree_staging_paths(root, "WP-C1", "REVIEW-1", run_id="r-c1")
            bad_raw = b"VERDICT: SUPPORT\nOK\n"
            raw_p.write_bytes(bad_raw)
            wp_doc = json.loads(wp_p.read_text(encoding="utf-8"))
            wp_doc["verdict"], wp_doc["raw_receipt_sha256"] = "SUPPORT", hashlib.sha256(bad_raw).hexdigest()
            wp_bytes = json.dumps(wp_doc).encode("utf-8")
            wp_p.write_bytes(wp_bytes)
            bad_verd = {**pl_1r, "seats": [{**pl_1r["seats"][0], "verdict": "SUPPORT", "wp_receipt_sha256": hashlib.sha256(wp_bytes).hexdigest()}]}
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(_write_receipt(root, "bad-verd.json", bad_verd)), ["app.py"])
            # 8) Genuine baseline-shaped multi-seat major legacy receipt (with wp_id/slice_id/run_id/dispatch_id, NO wt-run:/wt-seat:, NO run-plan.json) PASSES!
            anchor = compute_working_tree_anchor(root, ["app.py"])
            leg_dir = root / ".git" / "synodx" / "legacy-run"
            leg_dir.mkdir(parents=True, exist_ok=True)
            leg_seats = []
            for r, p, m, f, v in (("REVIEW-1", "p1", "m1", "openai", "PASS"), ("SUP-1", "p2", "m2", "xai", "SUPPORT")):
                rb = f"VERDICT: {v}\nok\n".encode("utf-8")
                rf, wf = leg_dir / f"{r}-raw.md", leg_dir / f"{r}-wp.json"
                rf.write_bytes(rb)
                wf.write_text(json.dumps({
                    "schema": "wp-audit-receipt/1", "wp_id": "WP-LEG", "slice_id": "SLICE-LEG", "dispatch_id": f"d-{r}",
                    "code_anchor_commit": anchor["code_anchor"], "verdict": v,
                    "seat": {"role": r, "pool": p, "model_id": m, "family": f, "tier": "tier_s1"},
                    "raw_receipt_path": str(rf), "raw_receipt_sha256": hashlib.sha256(rb).hexdigest(),
                }), encoding="utf-8")
                leg_seats.append({"role": r, "ok": True, "exit_code": 0, "advisory_only": False, "voting_weight": 1, "verdict": v, "pool": p, "model_id": m, "family": f, "dispatch_id": f"d-{r}", "wp_audit_receipt_path": str(wf)})
            leg_rec = _write_receipt(root, "legacy-ok.json", {
                "schema": "working-tree-audit-receipt/1", "all_passed": True, "project_root": str(root.resolve()),
                "wp_id": "WP-LEG", "slice_id": "SLICE-LEG", "run_id": "legacy-1", "author_families": ["google-gemini"],
                "family_collision": False, "working_tree_drifted": False, "working_tree_anchor": anchor, "seats": leg_seats,
            })
            self.assertTrue(verify_review_receipt_file(root, cfg, str(leg_rec), ["app.py"])["all_passed"])
            # Legacy receipt with colliding formal-vs-author family rejected even when family_collision=False
            leg_col = _write_receipt(root, "legacy-col.json", {**json.loads(leg_rec.read_text(encoding="utf-8")), "author_families": ["openai"]})
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(root, cfg, str(leg_col), ["app.py"])

            # Formal WP declaring zero-weight/advisory_only & advisory WP top-level tier_s2 vs seat tier_s1 rejected at handshake!
            self._assert_handshake_wp_conflicts_rejected(root, cfg, _opt_in_1r_cfg(strategy="advisory_plus_2r1s_degraded"))

    def _assert_handshake_wp_conflicts_rejected(self, root: Path, cfg_1r: dict, cfg_deg: dict) -> None:
        rp_f, pl_f = _build_strict_receipt(root, ["app.py"], wp_id="WP-FW", run_id="r-fw", review_scope="routine", authors=["google-gemini"], seats=[("REVIEW-1", "p1", "m1", "openai", "tier_s2", "PASS")])
        wp_f = Path(pl_f["seats"][0]["wp_audit_receipt_path"])
        doc_f = json.loads(wp_f.read_text(encoding="utf-8"))
        doc_f["seat"].update(advisory_only=True, voting_weight=0)
        raw_f = json.dumps(doc_f).encode("utf-8")
        wp_f.write_bytes(raw_f)
        pl_f["seats"][0]["wp_receipt_sha256"] = hashlib.sha256(raw_f).hexdigest()
        with self.assertRaises(RoleHandshakePolicyError):
            verify_review_receipt_file(root, cfg_1r, str(_write_receipt(root, "fw-bad.json", pl_f)), ["app.py"])
        for tag, cfg_s, strat, seats in (
            ("adv-top-1r1s", cfg_1r, "advisory_plus_1r1s", [("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"), ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "CLEAR")]),
            ("adv-top-deg", cfg_deg, "advisory_plus_2r1s_degraded", [("REVIEW-1", "p1", "m1", "openai", "tier_s1", "PASS"), ("REVIEW-2", "p5", "m5", "deepseek", "tier_s2", "PASS"), ("SUP-1", "p2", "m2", "xai", "tier_s1", "SUPPORT"), ("ADVISORY-1", "p3", "m3", "google-gemini", "tier_s1", "CLEAR")]),
        ):
            _, pl_a = _build_strict_receipt(root, ["app.py"], wp_id=f"WP-{tag}", run_id=f"r-{tag}", review_scope="major", authors=["google-gemini"], shortage_triggered=True, shortage_strategy=strat, seats=seats)
            adv_row = next(s for s in pl_a["seats"] if s["role"] == "ADVISORY-1")
            wp_a = Path(adv_row["wp_audit_receipt_path"])
            doc_a = json.loads(wp_a.read_text(encoding="utf-8"))
            doc_a["tier"] = "tier_s2"
            raw_a = json.dumps(doc_a).encode("utf-8")
            wp_a.write_bytes(raw_a)
            adv_row["wp_receipt_sha256"] = hashlib.sha256(raw_a).hexdigest()
            with self.assertRaises(RoleHandshakePolicyError, msg=tag) as ctx:
                verify_review_receipt_file(root, cfg_s, str(_write_receipt(root, f"{tag}.json", pl_a)), ["app.py"])
            self.assertEqual(ctx.exception.code, "advisory_tier_invalid")

    def test_ac3_real_dispatch_audit_degraded_major_and_retry_identity(self) -> None:
        import synodx.interfaces.cli.dispatch_cmd_audit_runner as dar
        import synodx.interfaces.cli.dispatch_cmd_entrypoint as dce
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr
        from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
        from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
        from synodx.runtime.evidence.capability_evidence_ledger import record_evidence

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            brief = _init_repo(root)
            cfg = _opt_in_1r_cfg(strategy="advisory_plus_2r1s_degraded", adv_enabled=True, adv_count=1)
            write_active_test_config(root, cfg)
            # Keep synthetic S1 test profiles independent of the user's global tier ceiling.
            global_cfg = root / "isolated-global.json"
            global_cfg.write_text("{}", encoding="utf-8")
            eff = load_effective_config(root, global_config_path=global_cfg)["effective"]
            digest = compute_effective_governance_policy_digest(eff)
            execs = [
                {"pool": p, "model_id": m, "modes": ["ask"], "declared_readonly": True,
                 "argv_template": ["python", "-c", "pass"], "stdin_mode": "prompt",
                 "capability_boundary": {"tool_access": "readonly_repo"}}
                for p, m in (("p-oai", "m-oai"), ("p-ds", "m-ds-s2"), ("p-xai", "m-xai"), ("p-gem", "m-gem"))
            ]
            models = [
                {"pool": "p-oai", "model_id": "m-oai", "origin_family": "openai", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "available": True, "quota_exhausted": False},
                {"pool": "p-ds", "model_id": "m-ds-s2", "origin_family": "deepseek", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "available": True, "quota_exhausted": False},
                {"pool": "p-xai", "model_id": "m-xai", "origin_family": "xai", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "available": True, "quota_exhausted": False},
                {"pool": "p-gem", "model_id": "m-gem", "origin_family": "google-gemini", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "available": True, "quota_exhausted": False},
            ]
            (root / ".git" / "synodx" / "discovered-models.json").write_text(json.dumps({"models": models}), encoding="utf-8")
            now_ts = int(__import__("time").time())
            for e in execs:
                record_evidence(root, pool=e["pool"], model=e["model_id"], evidence_tier="verified_readonly_invocation",
                                now_ts=now_ts, ttl_seconds=7200, executor_fingerprint=compute_executor_fingerprint(e, mode="ask"),
                                verified_tool_access="readonly_repo", sync_global=False)
            fake_plan = {
                "REVIEW-1": {"pool": "p-oai", "model": "m-oai", "family": "openai", "is_advisory": False},
                "REVIEW-2": {"pool": "p-ds", "model": "m-ds-s2", "family": "deepseek", "is_advisory": False},
                "SUP-1": {"pool": "p-xai", "model": "m-xai", "family": "xai", "is_advisory": False},
                "ADVISORY-1": {"pool": "p-gem", "model": "m-gem", "family": "google-gemini", "is_advisory": True, "required_tool_access": "any"},
            }
            shortage_meta = {
                "triggered": True, "strategy": "advisory_plus_2r1s_degraded",
                "resolution": {
                    "triggered": True, "strategy": "advisory_plus_2r1s_degraded",
                    "effective_policy_digest": digest,
                    "degraded_seats": [{"role": "REVIEW-2", "profile_id": "p-ds:m-ds-s2", "tier": "tier_s2", "family": "deepseek"}],
                },
            }
            attempts: dict[str, int] = {}

            def _fake_run_exec(_runnable, prompt_text, _root, **_kw):
                role = next(ln.split("`")[1] for ln in prompt_text.splitlines() if "Assigned Audit Seat Role:" in ln)
                attempts[role] = attempts.get(role, 0) + 1
                if role == "REVIEW-1" and attempts[role] == 1:
                    return {"ok": True, "exit_code": 0, "reply_text": "not a verdict\n", "stderr": "", "duration_ms": 5}
                verdict = "ADVISORY_VERDICT: CLEAR\n" if role.startswith("ADVISORY-") else ("VERDICT: SUPPORT\n" if role.startswith("SUP-") else "VERDICT: PASS\n")
                return {"ok": True, "exit_code": 0, "reply_text": verdict + "looks good\n", "stderr": "", "duration_ms": 10}

            with mock.patch("synodx.interfaces.cli.dispatch_cmd_audit_seats._scan_project", return_value={"models": models}), \
                 mock.patch("synodx.interfaces.cli.dispatch_cmd_audit_seats._load_executors", return_value=execs), \
                 mock.patch("synodx.interfaces.cli.dispatch_cmd_audit_seats._use_global_probe_fallbacks", return_value=False), \
                 mock.patch("synodx.interfaces.cli.dispatch_cmd_audit_seats._use_global_executor_fallbacks", return_value=False), \
                 mock.patch.object(dar, "run_declarative_executor", side_effect=_fake_run_exec), \
                 mock.patch.object(wtr, "_preallocate_parallel_audit_plan", return_value=(fake_plan, 0, shortage_meta)):
                args = _wt_args(root, brief, review_scope="major", wp_id="WP-DEG-REAL", slice_id="SLICE-DEG")
                args.global_config_path = global_cfg
                rec, code = run_working_tree_audit_quorum(args, dce._dispatch_audit)
            self.assertEqual(code, 0, rec)
            self.assertEqual(attempts["REVIEW-1"], 2)
            self.assertTrue(rec["shortage_triggered"])
            self.assertEqual(rec["shortage_strategy"], "advisory_plus_2r1s_degraded")
            rp_file = _write_receipt(root, "real-deg.json", rec)
            v_res = verify_review_receipt_file(root, eff, str(rp_file), ["app.py"])
            self.assertTrue(v_res["all_passed"])


if __name__ == "__main__":
    unittest.main()
