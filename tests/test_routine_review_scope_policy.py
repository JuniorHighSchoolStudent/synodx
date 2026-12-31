"""AC-1, AC-2, AC-5, AC-6 tests for routine small-package review scope policy."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli.cli_dispatch_parser import register_dispatch_subcommand
from synodx.interfaces.cli.cli_plan_review_commands import register_plan_review_subcommand
from synodx.interfaces.cli.dispatch_working_tree_runner import run_working_tree_audit_quorum
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.interfaces.remote.mcp_stdio_server import build_default_mcp_tools, handle_mcp_request
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError,
    resolve_plan_review_scope_and_mode,
)
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    apply_config_patch,
    compute_effective_governance_policy_digest,
    load_effective_config,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    DEFAULT_CORE_GATE_PATHS,
    RoutineReviewScopePolicyError,
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
    resolve_effective_review_scope,
    validate_raw_write_set,
)
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")


def _init_repo(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")


class RoutineReviewScopePolicyTests(unittest.TestCase):
    def test_ac1_policy_validation_and_six_fail_closed_escalations(self) -> None:
        base = default_routine_package_review_policy()
        self.assertEqual(base["plan_cross_review_mode"], "on_disagreement")
        self.assertEqual(base["audit_role_min_tiers"], {"REVIEW": "tier_s2", "SUP": "tier_s2"})
        self.assertEqual(base["max_write_set_files"], 8)
        for bad in (
            {"enabled": "yes"},
            {"plan_cross_review_mode": "off"},
            {"max_write_set_files": 0},
            {"audit_role_min_tiers": {"REVIEW": "tier_s3"}},
            {"unknown_key": 1},
        ):
            with self.assertRaises(RoutineReviewScopePolicyError):
                normalize_routine_package_review_policy(bad)

        eff = {
            "routine_package_review_policy": base,
            "protected_paths": ["AGENTS.md", "docs/security", "config/*.secret"],
        }
        ok = resolve_effective_review_scope(
            eff, requested_scope="routine", raw_write_set=["src/a.py", "src/b.py"],
            core_gate_files=CORE_GATE_FILES,
        )
        self.assertEqual(ok["effective_scope"], "routine")
        self.assertFalse(ok["escalated_from_routine"])
        self.assertEqual(ok["effective_cross_review_mode"], "on_disagreement")
        self.assertEqual(ok["effective_audit_role_min_tiers"], {"REVIEW": "tier_s2", "SUP": "tier_s2"})

        # 1) Policy disabled
        r1 = resolve_effective_review_scope(
            {**eff, "routine_package_review_policy": {**base, "enabled": False}},
            requested_scope="routine", raw_write_set=["src/a.py"],
        )
        self.assertTrue(r1["escalated_from_routine"])
        self.assertEqual(r1["escalation_reason"], "routine_policy_disabled")
        self.assertEqual(r1["effective_cross_review_mode"], "always")
        self.assertEqual(r1["effective_audit_role_min_tiers"], {"REVIEW": "tier_s1", "SUP": "tier_s1"})

        # 2) Missing/empty write_set
        for missing in (None, [], ""):
            r2 = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=missing)
            self.assertEqual(r2["escalation_reason"], "write_set_missing")

        # 3) Unsafe raw write_set checked BEFORE lossy filtering
        for unsafe in (["src/a.py", ""], ["  "], "src/a.py,,src/b.py", ["../escape.py"], ["/abs/a.py"], ["a\x00.py"]):
            _, err = validate_raw_write_set(unsafe)
            self.assertEqual(err, "write_set_unsafe_path")
            r3 = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=unsafe)
            self.assertEqual(r3["escalation_reason"], "write_set_unsafe_path")

        # 4) Exceeds max_write_set_files
        r4 = resolve_effective_review_scope(
            eff, requested_scope="routine", raw_write_set=[f"src/f{i}.py" for i in range(9)],
        )
        self.assertEqual(r4["escalation_reason"], "write_set_exceeds_routine_limit")

        # 5) Touches protected_paths (exact, dir prefix, fnmatch glob)
        for prot in ("AGENTS.md", "docs/security/rules.md", "config/prod.secret"):
            r5 = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=[prot])
            self.assertEqual(r5["escalation_reason"], "touches_protected_path")

        # 6) Touches core gate file (both Layer 2 floor and live CORE_GATE_FILES)
        for gate_f in (next(iter(DEFAULT_CORE_GATE_PATHS)), next(iter(CORE_GATE_FILES))):
            r6 = resolve_effective_review_scope(
                {"routine_package_review_policy": base, "protected_paths": []},
                requested_scope="routine", raw_write_set=[gate_f], core_gate_files=CORE_GATE_FILES,
            )
            self.assertEqual(r6["escalation_reason"], "touches_core_gate_file")

        # Mode anti-downgrade & escalated override
        with self.assertRaises(PlanCrossReviewEngineError) as off_err:
            resolve_plan_review_scope_and_mode(eff, review_scope="routine", explicit_mode="off", raw_write_set=["src/a.py"])
        self.assertEqual(off_err.exception.code, "plan_cross_review_mode_downgrade_forbidden")
        with self.assertRaises(PlanCrossReviewEngineError) as maj_err:
            resolve_plan_review_scope_and_mode(eff, review_scope="major", explicit_mode="on_disagreement", raw_write_set=["src/a.py"])
        self.assertEqual(maj_err.exception.code, "plan_cross_review_mode_downgrade_forbidden")
        esc_scope, esc_mode = resolve_plan_review_scope_and_mode(
            eff, review_scope="routine", explicit_mode="on_disagreement", raw_write_set=["AGENTS.md"],
        )
        self.assertTrue(esc_scope["escalated_from_routine"])
        self.assertEqual(esc_mode, "always")

    def test_ac2_layered_config_patch_project_only_and_governance_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_cfg = root / "global.json"
            p_cfg = root / ".git" / "synodx" / "project-config.json"
            p_cfg.parent.mkdir(parents=True, exist_ok=True)
            base_view = load_effective_config(root, global_config_path=g_cfg, project_config_path=p_cfg)
            base_gov = compute_effective_governance_policy_digest(base_view["effective"])

            # Global layer cannot inject PROJECT_ONLY routine_package_review_policy
            with self.assertRaises(LayeredConfigError):
                apply_config_patch(
                    root, {"routine_package_review_policy": {"enabled": False}},
                    target_scope="global", require_cas=False,
                    global_config_path=g_cfg, project_config_path=p_cfg,
                )

            # Writing default values keeps governance digest byte-identical
            apply_config_patch(
                root,
                {"routine_package_review_policy": default_routine_package_review_policy(), "tier_taxonomy_version": 2},
                target_scope="project", require_cas=False,
                global_config_path=g_cfg, project_config_path=p_cfg,
            )
            same_view = load_effective_config(root, global_config_path=g_cfg, project_config_path=p_cfg)
            self.assertEqual(compute_effective_governance_policy_digest(same_view["effective"]), base_gov)

            # Partial nested patch merges audit_role_min_tiers and changes governance digest
            apply_config_patch(
                root,
                {"routine_package_review_policy": {"audit_role_min_tiers": {"SUP": "tier_s1"}}, "tier_taxonomy_version": 2},
                target_scope="project", require_cas=False,
                global_config_path=g_cfg, project_config_path=p_cfg,
            )
            mod_view = load_effective_config(root, global_config_path=g_cfg, project_config_path=p_cfg)
            self.assertEqual(
                mod_view["effective"]["routine_package_review_policy"]["audit_role_min_tiers"],
                {"REVIEW": "tier_s2", "SUP": "tier_s1"},
            )
            self.assertNotEqual(compute_effective_governance_policy_digest(mod_view["effective"]), base_gov)

    def test_ac5_working_tree_audit_scope_isolation_and_strict_per_role_quorum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bind_testcase_owner_key(self, root)
            _init_repo(root)
            write_active_test_config(root, {
                "project_id": root.name,
                "protected_paths": ["AGENTS.md"],
                "quorum_min_reviewers": 2,
                "quorum_min_supervisors": 1,
                "audit_quorum_shortage_strategy": "strict_hold",
            })
            task_p = root / "brief.md"
            task_p.write_text("# Brief\nReview app.py.\n", encoding="utf-8")
            seen_tiers: list[dict | None] = []

            def _fake_audit_fn(seat_args):
                seen_tiers.append(getattr(seat_args, "_effective_audit_role_min_tiers", None))
                seat = seat_args.audit_exec_seat
                fams = {"REVIEW-1": "openai", "REVIEW-2": "deepseek", "SUP-1": "xai"}
                fam = fams.get(seat, "other")
                raw_p = Path(seat_args.raw_output)
                raw_p.parent.mkdir(parents=True, exist_ok=True)
                verdict = "PASS" if seat.startswith("REVIEW") else "SUPPORT"
                raw_bytes = f"VERDICT: {verdict}\nok\n".encode("utf-8")
                raw_p.write_bytes(raw_bytes)
                wp_p = Path(seat_args.wp_audit_receipt)
                disp_id = f"disp-{seat}"
                seat_obj = {
                    "role": seat, "pool": f"p-{seat}", "model_id": f"m-{seat}",
                    "family": fam, "profile_id": f"p-{seat}:m-{seat}", "tier": "tier_s1",
                }
                wp_p.write_text(json.dumps({
                    "schema": "wp-audit-receipt/1",
                    "tier_taxonomy_version": 2,
                    "wp_id": seat_args.wp_id,
                    "slice_id": seat_args.slice_id,
                    "wave_id": getattr(seat_args, "wave_id", None),
                    "logical_audit_id": getattr(seat_args, "logical_audit_id", None),
                    "dispatch_id": disp_id,
                    "code_anchor_commit": seat_args.code_anchor,
                    "verdict": verdict,
                    "seat": seat_obj,
                    "raw_receipt_path": str(raw_p),
                    "raw_receipt_sha256": __import__("hashlib").sha256(raw_bytes).hexdigest(),
                }), encoding="utf-8")
                return {
                    "status": "dispatched", "dispatch_id": disp_id,
                    "execution": {"duration_ms": 10, "executed_seat": seat_obj},
                }, 0

            # 1) strict_hold 2R1S rejects explicit REVIEW-1,SUP-1
            args_1r1s = SimpleNamespace(
                project_root=root, policy=None, task_file=task_p,
                plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                ephemeral_worktree=False, author_family=["google-gemini"],
                write_set=["app.py"], audit_roles="REVIEW-1,SUP-1",
                review_scope="routine", wp_id="WP-1", slice_id="S-1",
                formal_seat_family=[], probe_budget="0", probe_all_pools=False,
            )
            with self.assertRaisesRegex(ValueError, "insufficient_formal_audit_roles"):
                run_working_tree_audit_quorum(args_1r1s, _fake_audit_fn)

            # 2) Missing SUP (REVIEW-1,REVIEW-2) and single formal + advisory both rejected
            for bad_roles in ("REVIEW-1,REVIEW-2", "REVIEW-1,ADVISORY-1", "REVIEW-1"):
                bad_args = SimpleNamespace(**{**vars(args_1r1s), "audit_roles": bad_roles})
                with self.assertRaisesRegex(ValueError, "insufficient_formal_audit_roles"):
                    run_working_tree_audit_quorum(bad_args, _fake_audit_fn)

            # 3) Full 2R1S passes in routine with S2 tiers, then reusing same args as major clears leaked tiers
            shared_args = SimpleNamespace(**{**vars(args_1r1s), "audit_roles": "REVIEW-1,REVIEW-2,SUP-1"})
            rec_r, code_r = run_working_tree_audit_quorum(shared_args, _fake_audit_fn)
            self.assertEqual(code_r, 0, rec_r)
            self.assertEqual(rec_r["review_scope"], "routine")
            self.assertEqual(rec_r["effective_audit_role_min_tiers"], {"REVIEW": "tier_s2", "SUP": "tier_s2"})
            self.assertEqual(seen_tiers[-3:], [{"REVIEW": "tier_s2", "SUP": "tier_s2"}] * 3)

            shared_args.review_scope = "major"
            rec_m, code_m = run_working_tree_audit_quorum(shared_args, _fake_audit_fn)
            self.assertEqual(code_m, 0, rec_m)
            self.assertEqual(rec_m["review_scope"], "major")
            self.assertEqual(seen_tiers[-3:], [None, None, None])

            # 4) Partial formal seat failure fails closed
            def _partial_fail(seat_args):
                if seat_args.audit_exec_seat == "SUP-1":
                    return {"status": "failed", "code": "seat_err"}, 2
                return _fake_audit_fn(seat_args)

            rec_pf, code_pf = run_working_tree_audit_quorum(shared_args, _partial_fail)
            self.assertEqual(code_pf, 2)
            self.assertFalse(rec_pf["all_passed"])

    def test_ac6_cli_and_mcp_closed_schemas_include_review_scope(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        register_plan_review_subcommand(sub)
        register_dispatch_subcommand(sub)
        pr_args = parser.parse_args([
            "plan-review", "run", "--author-family", "google-gemini",
            "--review-scope", "routine", "--write-set", "a.py,b.py",
        ])
        self.assertEqual(pr_args.review_scope, "routine")
        self.assertIsNone(pr_args.cross_review_mode)
        d_args = parser.parse_args([
            "dispatch", "--task-file", "t.md", "--review-scope", "routine",
        ])
        self.assertEqual(d_args.review_scope, "routine")
        self.assertTrue(getattr(d_args, "_review_scope_explicit", False))

        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_default_mcp_tools(Path(tmp))
            specs = {s["name"]: s["inputSchema"] for s in bundle["specs"]}
            self.assertEqual(
                specs["coop_review_plan"]["properties"]["review_scope"]["enum"],
                ["major", "milestone", "routine"],
            )
            self.assertEqual(
                specs["coop_review_working_tree"]["properties"]["review_scope"]["enum"],
                ["major", "milestone", "routine"],
            )
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "coop_review_plan",
                        "arguments": {"author_family": "google-gemini", "review_scope": "invalid_scope", "unknown_x": 1},
                    },
                },
                project_root=Path(tmp),
            )
            self.assertTrue(resp["result"]["isError"])

    def test_b1_cli_comma_writeset_escalates_protected_and_over_cap(self) -> None:
        from synodx.interfaces.cli.dispatch_working_tree_scope import (
            _resolve_audit_write_set,
            resolve_working_tree_audit_scope,
        )

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        register_dispatch_subcommand(sub)
        eff = {"protected_paths": ["AGENTS.md"], "routine_package_review_policy": {"max_write_set_files": 8}}
        cfg_view = {"effective": eff, "selection_policy": {}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / "task.md"
            task.write_text("# Audit\n", encoding="utf-8")
            nine = ",".join(f"src/f{i}.py" for i in range(9))
            for raw_flag, exp_reason in (
                ("README.md,AGENTS.md", "touches_protected_path"),
                ("src/a.py,AGENTS.md", "touches_protected_path"),
                (nine, "write_set_exceeds_routine_limit"),
            ):
                parsed = parser.parse_args([
                    "dispatch", "--task-file", str(task), "--working-tree-audit",
                    "--review-scope", "routine", "--write-set", raw_flag,
                ])
                ws = _resolve_audit_write_set(parsed, root)
                _, _, res_direct = resolve_working_tree_audit_scope(
                    parsed, cfg_view, write_set=ws, raw_write_set=parsed.write_set,
                )
                self.assertEqual(res_direct["effective_scope"], "major", raw_flag)
                self.assertEqual(res_direct["escalation_reason"], exp_reason, raw_flag)
                _, _, res_norm = resolve_working_tree_audit_scope(
                    parsed, cfg_view, write_set=ws, raw_write_set=ws,
                )
                self.assertEqual(res_norm["effective_scope"], "major", raw_flag)
                self.assertEqual(res_norm["escalation_reason"], exp_reason, raw_flag)

    def test_b3_r2_replacement_rejects_disabled_pool_and_v1_tier_s2(self) -> None:
        from synodx.orchestration.plan_review.automated_plan_review_seats import (
            select_r2_replacement_candidate,
        )

        executors = [
            {
                "pool": "pool-ds", "model_id": "m-ds", "modes": ["ask"], "declared_readonly": True,
                "argv_template": ["python", "-c", "print('ok')"], "stdin_mode": "none",
                "capability_boundary": {"tool_access": "readonly_repo"},
            }
        ]
        base_quorum = {
            "scope_resolution": {"effective_audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"}},
            "executors": executors,
            "selection": {},
        }
        # 1) Project disabled pool_gates rejects standby
        q_disabled = {
            **base_quorum,
            "effective": {"pool_gates": {"pool-ds": {"enabled": False}}},
            "scanned_models": [{
                "pool": "pool-ds", "model_id": "m-ds", "origin_family": "deepseek",
                "capability_tier": "tier_s2", "tier_taxonomy_version": 2,
                "available": True, "quota_exhausted": False,
            }],
        }
        self.assertIsNone(select_r2_replacement_candidate(
            q_disabled, failed_seat="SUP-1", occupied_families={"openai-gpt"}, tainted_families=["google-gemini"],
        ))
        # 2) Legacy v1 tier_s2 (normalizes to v2 tier_s3) is rejected for tier_s2 floor
        q_v1 = {
            **base_quorum,
            "effective": {"pool_gates": {}},
            "scanned_models": [{
                "pool": "pool-ds", "model_id": "m-ds", "origin_family": "deepseek",
                "capability_tier": "tier_s2", "tier_taxonomy_version": 1,
                "available": True, "quota_exhausted": False,
            }],
        }
        self.assertIsNone(select_r2_replacement_candidate(
            q_v1, failed_seat="SUP-1", occupied_families={"openai-gpt"}, tainted_families=["google-gemini"],
        ))
        # 3) Enabled pool with v2 tier_s2 is accepted
        q_ok = {
            **base_quorum,
            "effective": {"pool_gates": {}},
            "scanned_models": [{
                "pool": "pool-ds", "model_id": "m-ds", "origin_family": "deepseek",
                "capability_tier": "tier_s2", "tier_taxonomy_version": 2,
                "available": True, "quota_exhausted": False,
            }],
        }
        picked = select_r2_replacement_candidate(
            q_ok, failed_seat="SUP-1", occupied_families={"openai-gpt"}, tainted_families=["google-gemini"],
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["actor_id"], "pool-ds:m-ds")

    def test_b6_b7_b9_directory_prefix_windows_casefold_and_raw_prompt_ws(self) -> None:
        from synodx.interfaces.cli.dispatch_working_tree_scope import (
            _resolve_audit_write_set_with_raw,
            resolve_expected_plan_review_requirements,
            resolve_working_tree_audit_scope,
        )
        from synodx.policy.plan_review.routine_review_scope_policy import resolve_effective_review_scope

        eff = {"protected_paths": ["AGENTS.md"], "plan_cross_review_mode": "always"}
        # B6: directory prefix entries (including dot-prefixed & on-disk dotted dirs) escalate to major
        for dir_ws in (["synodx"], ["src/"], ["src/sub"], [".synodx"], [".githooks"]):
            r_dir = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=dir_ws)
            self.assertEqual(r_dir["effective_scope"], "major", dir_ws)
            self.assertIn(
                r_dir["escalation_reason"],
                ("touches_core_gate_file", "directory_write_set_requires_major"),
            )
        with tempfile.TemporaryDirectory() as tmp_d:
            d_root = Path(tmp_d)
            (d_root / "pkg.v1").mkdir()
            (d_root / "pkg.v1" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (d_root / "foo.config.json").write_text("{}\n", encoding="utf-8")
            r_dotted_dir = resolve_effective_review_scope(
                eff, requested_scope="routine", raw_write_set=["pkg.v1"], project_root=d_root,
            )
            self.assertEqual(r_dotted_dir["effective_scope"], "major")
            self.assertEqual(r_dotted_dir["escalation_reason"], "directory_write_set_requires_major")
            r_normal_file = resolve_effective_review_scope(
                eff, requested_scope="routine", raw_write_set=["foo.config.json"], project_root=d_root,
            )
            self.assertEqual(r_normal_file["effective_scope"], "routine")
        # B7: Windows case-insensitive matching for protected_paths & core_gate_files
        for case_ws in (["agents.md"], ["AGENTS.MD"], ["SYNODX/INTERFACES/GOVERNANCE/VERIFICATION.PY"]):
            r_cf = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=case_ws)
            self.assertEqual(r_cf["effective_scope"], "major", case_ws)
            sc, tiers, req_r2 = resolve_expected_plan_review_requirements(eff, case_ws)
            self.assertEqual((sc, tiers["REVIEW"], req_r2), ("major", "tier_s1", True))
        # B9: Prompt write-set with valid + unsafe traversal path escalates BEFORE filtering
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tf = root / "task.md"
            tf.write_text("# Task\n\n## Allowed Write Set\n- `src/a.py`\n- `../escape.py`\n", encoding="utf-8")
            ns = argparse.Namespace(task_file=str(tf), write_set=None, review_scope="routine")
            clean_ws, raw_ws = _resolve_audit_write_set_with_raw(ns, root)
            self.assertEqual(clean_ws, ["src/a.py"])
            self.assertIn("../escape.py", raw_ws)
            _, _, scope_res = resolve_working_tree_audit_scope(
                ns, {"effective": eff, "selection_policy": {}}, write_set=clean_ws, raw_write_set=raw_ws,
            )
            self.assertEqual(scope_res["effective_scope"], "major")
            self.assertEqual(scope_res["escalation_reason"], "write_set_unsafe_path")


if __name__ == "__main__":
    unittest.main()
