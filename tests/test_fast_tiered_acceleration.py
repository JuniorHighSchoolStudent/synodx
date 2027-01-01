"""Slice FAST-1 tests: --staged index snapshot verify, routine tier_s2 cost_first routing, and advisory_only fast-path."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli.cli_plan_review_commands import _check_gate
from synodx.interfaces.cli.dispatch_working_tree_scope import resolve_working_tree_audit_scope
from synodx.interfaces.governance.verification import _finalize_gate_only_verification, discover_changed_files, run_changed_verification
from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import (
    _pick_free_advisory_seat,
    maybe_run_routine_advisory_only_plan_review,
    resolve_advisory_ledger_path,
)
from synodx.orchestration.plan_review.automated_plan_review_runner import run_automated_plan_cross_review
from synodx.orchestration.plan_review.plan_cross_review_engine import PlanCrossReviewEngineError
from synodx.orchestration.plan_review.plan_review_gate_checker import check_plan_approval_gate
from synodx.orchestration.sessions.handshake_evidence_verifier import RoleHandshakePolicyError, verify_handshake_plan_approval_gate
from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
    resolve_effective_review_scope,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.runtime.evidence.evidence_ledger_core import record_evidence
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config

_PRIORS = {
    "community": "Latest community practices for staged verification and lightweight review",
    "openai": "OpenAI Codex worktree isolation documentation",
    "google": "Google AIP-163 dry-run validation guidelines",
    "anthropic": "Anthropic Claude Code parallel worktree guidelines",
    "deepseek": "DeepSeek Chat Completions verification boundary",
}
_SCANNED = [{"backend_pool_id": "gemini-web-pool", "pool": "gemini-web-pool", "model_id": "carbon", "origin_family": "google-gemini", "capability_tier": "tier_s1", "credit_multiplier": 0.0}]
_EXECUTORS = [{"pool": "gemini-web-pool", "model_id": "carbon", "modes": ["ask"], "declared_readonly": True, "argv_template": ["echo", "ok"], "stdin_mode": "prompt"}]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _seed_carbon_evidence(repo: Path, now_ts: int | None = None) -> None:
    ts = int(time.time()) if now_ts is None else now_ts
    fp = compute_executor_fingerprint(_EXECUTORS[0], mode="ask")
    record_evidence(repo, pool="gemini-web-pool", model="carbon", evidence_tier="verified_readonly_invocation",
                    now_ts=ts, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False)


def _init_advisory_repo(tc: unittest.TestCase, repo: Path, *, require_plan: bool = False, extra_cfg: dict | None = None, seed_evidence: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    bind_testcase_owner_key(tc, repo)
    _git(repo, "init")
    _git(repo, "config", "user.email", "fast@example.com")
    _git(repo, "config", "user.name", "Fast Test")
    (repo / "src").mkdir()
    (repo / "src/feat.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    cfg = {
        "project_id": repo.name, "tier_taxonomy_version": 2, "protected_paths": ["README.md"],
        "require_plan_review": require_plan, "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
        "model_credit_multipliers": {"gemini-web-pool:carbon": 0.0},
        "routine_package_review_policy": {
            **default_routine_package_review_policy(),
            "min_formal_seats": 1, "routine_plan_review_mode": "advisory_only",
        },
        **(extra_cfg or {}),
    }
    write_active_test_config(repo, cfg)
    if seed_evidence:
        _seed_carbon_evidence(repo)


class FastTieredAccelerationTests(unittest.TestCase):
    def test_verify_staged_only_uses_exact_git_index_snapshot_on_partial_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "fast@example.com")
            _git(repo, "config", "user.name", "Fast Test")
            (repo / "synodx").mkdir()
            (repo / "tests").mkdir()
            (repo / "synodx/__init__.py").write_text("", encoding="utf-8")
            (repo / "tests/__init__.py").write_text("", encoding="utf-8")
            (repo / "synodx/mod.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            (repo / "tests/test_mod.py").write_text(
                "import unittest\nfrom synodx.mod import ok\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(ok(), 1)\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # R3-05 Case 1: stage a >100-line function violation, then fix ONLY in unstaged worktree -> --staged MUST FAIL!
            bad_body = "def ok():\n    return 1\n\ndef too_long():\n" + ("    x = 1\n" * 105) + "    return x\n"
            (repo / "synodx/mod.py").write_text(bad_body, encoding="utf-8")
            _git(repo, "add", "synodx/mod.py")
            (repo / "synodx/mod.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            with mock.patch("synodx.interfaces.governance.verification.doc_governance_checks", return_value=[]):
                ok_partial, det_partial = run_changed_verification(repo, staged_only=True, jobs=1)
                self.assertFalse(ok_partial)
                self.assertTrue(any("too_long" in m for m in det_partial["failures"]))

                # R3-05 Case 2: stage clean valid code, then corrupt unstaged worktree with syntax error + untracked file -> --staged MUST PASS!
                (repo / "synodx/mod.py").write_text("def ok():\n    return 1  # clean\n", encoding="utf-8")
                _git(repo, "add", "synodx/mod.py")
                (repo / "synodx/mod.py").write_text("def broken(:\n", encoding="utf-8")
                (repo / "synodx/untracked_bad.py").write_text("def broken2(:\n", encoding="utf-8")
                staged_changed, err_s = discover_changed_files(repo, staged_only=True)
                self.assertIsNone(err_s)
                self.assertEqual(staged_changed, ["synodx/mod.py"])
                ok_clean, det_clean = run_changed_verification(repo, staged_only=True, jobs=1)
                self.assertTrue(ok_clean, det_clean)
                self.assertEqual(det_clean["changed_files"], ["synodx/mod.py"])

    def test_routine_scope_forces_cost_first_so_tier_s2_beats_tier_s1(self) -> None:
        eff = {
            "mode": "active", "ranking_preference": "capability_first", "cost_balance_mode": "free_first_weighted",
            "protected_paths": ["README.md"], "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "routine_package_review_policy": {**default_routine_package_review_policy(), "min_formal_seats": 1},
        }
        view = {"effective": eff, "selection_policy": {"ranking_preference": "capability_first", "cost_balance_mode": "free_first_weighted"}}
        _ra, scoped_view, sr = resolve_working_tree_audit_scope(type("Args", (), {"review_scope": "routine"})(), view, write_set=["src/mod.py"])
        self.assertEqual(sr["effective_scope"], "routine")
        self.assertEqual(scoped_view["selection_policy"]["ranking_preference"], "cost_first")
        self.assertEqual(scoped_view["selection_policy"]["cost_balance_mode"], "cost_first")

        cands = [
            {"profile_id": "grok:grok-4.7", "runtime_id": "grok", "permission_set_id": "readonly_zero_shell_zero_write",
             "backend_pool_id": "grok", "model_id": "grok-4.7", "origin_family": "xai-grok",
             "tier": "tier_s1", "tier_taxonomy_version": 2, "evidence_tier": "verified_readonly_invocation",
             "handshake_passed": True, "available": True, "quota_exhausted": False,
             "expires_at": 999999, "credit_multiplier": 0.8, "supported_efforts": ["high"]},
            {"profile_id": "codebuddy:glm-5.4", "runtime_id": "cb", "permission_set_id": "readonly_zero_shell_zero_write",
             "backend_pool_id": "codebuddy", "model_id": "glm-5.4", "origin_family": "zhipu-glm",
             "tier": "tier_s2", "tier_taxonomy_version": 2, "evidence_tier": "verified_readonly_invocation",
             "handshake_passed": True, "available": True, "quota_exhausted": False,
             "expires_at": 999999, "credit_multiplier": 0.6, "supported_efforts": ["high"]},
        ]
        alloc = allocate_diverse_topology(
            cands, exec_roles=(), audit_roles=("REVIEW-1",), now_ts=100,
            prior_tainted_families=frozenset({"google-gemini"}), audit_role_min_rank={"REVIEW-1": 2},
            prefer_higher_capability=False, cost_balance_mode="cost_first",
        )
        self.assertEqual((alloc["audit_assignments"]["REVIEW-1"]["model_id"], alloc["audit_assignments"]["REVIEW-1"]["tier"]), ("glm-5.4", "tier_s2"))

    def test_advisory_fastpath_selection_policy_major_blocking_and_strict_hold(self) -> None:
        base_eff = {
            "pool_gates": {}, "default_pool_enabled": True, "enforce_pool_gates": True,
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "allowed_audit_granularities": ["slice", "work_package"],
            "allow_manual_audit_receipts": False, "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
            "tier_taxonomy_version": 2,
        }
        self.assertEqual(
            compute_effective_governance_policy_digest(base_eff),
            compute_effective_governance_policy_digest({**base_eff, "routine_package_review_policy": {**default_routine_package_review_policy(), "routine_plan_review_mode": "formal"}}),
        )
        self.assertNotEqual(
            compute_effective_governance_policy_digest(base_eff),
            compute_effective_governance_policy_digest({**base_eff, "routine_package_review_policy": {**default_routine_package_review_policy(), "routine_plan_review_mode": "advisory_only"}}),
        )
        self.assertEqual(normalize_routine_package_review_policy(None)["routine_plan_review_mode"], "formal")

        with tempfile.TemporaryDirectory() as tmp:
            # R3-01: unprobed candidate without real B1 evidence MUST be rejected!
            repo_unprobed = Path(tmp) / "unprobed"
            _init_advisory_repo(self, repo_unprobed, seed_evidence=False)
            cv_u = load_effective_config(repo_unprobed)
            ev_u, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(cv_u["effective"]))
            with self.assertRaises(PlanCrossReviewEngineError):
                _pick_free_advisory_seat(repo_unprobed, cv_u["effective"], cv_u["selection_policy"], _SCANNED, _EXECUTORS, ["google-gemini"], ev_u, int(time.time()))

            # R3-01: advisory_seats_enabled=False and exclude_models=["carbon"] MUST block Carbon!
            repo_dis = Path(tmp) / "disabled"
            _init_advisory_repo(self, repo_dis, extra_cfg={"advisory_seats_enabled": False})
            called: list[str] = []
            self.assertIsNone(maybe_run_routine_advisory_only_plan_review(
                repo_dis, pid="p-dis", raw_plan="# p", plan_rel=None, priors={"entries": _PRIORS}, goal="g", criteria=[],
                resolved_base="a" * 40, tainted=["google-gemini"], write_set=["src/feat.py"], core_gate_files=None,
                review_scope="routine", cross_review_mode=None, ts=int(time.time()), ledger_path=None, receipt_output=None,
                global_config_path=None, project_config_path=None, executor_runner=lambda *a, **k: called.append("x"),
            ))
            self.assertEqual(called, [])
            repo_exc = Path(tmp) / "excluded"
            _init_advisory_repo(self, repo_exc, extra_cfg={"exclude_models": ["carbon"]})
            cv_e = load_effective_config(repo_exc)
            ev_e, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(cv_e["effective"]))
            with self.assertRaises(PlanCrossReviewEngineError):
                _pick_free_advisory_seat(repo_exc, cv_e["effective"], cv_e["selection_policy"], _SCANNED, _EXECUTORS, ["google-gemini"], ev_e, int(time.time()))

            # R3-04: contradictory verdict=CLEAR with Major finding MUST block approval and keep findings!
            repo_maj = Path(tmp) / "major_find"
            _init_advisory_repo(self, repo_maj)
            major_exec = lambda *_a, **_k: {
                "ok": True, "exit_code": 0, "stdout": "", "stderr": "",
                "reply_text": json.dumps({"verdict": "CLEAR", "summary": "has major", "findings": [
                    {"finding_id": "ADV-M1", "severity": "major", "category": "correctness", "summary": "missing check", "recommendation": "fix it"}
                ]}),
            }
            with mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._discover_models_for_plan_review", return_value=_SCANNED), \
                 mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._load_executors_with_fallback", return_value=_EXECUTORS):
                res_m = run_automated_plan_cross_review(
                    repo_maj, plan_id="plan-major-find", plan_markdown="# Routine Plan\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    external_priors=_PRIORS, executor_runner=major_exec,
                )
            self.assertFalse(res_m["approved"])
            self.assertIsNone(res_m["approval_receipt_path"])
            self.assertEqual(res_m["open_blocker_ids"], ["ADVISORY-1-R1-ADV-M1"])
            self.assertEqual(len(res_m["advisory_findings"]), 1)

            # B1: strict_hold and hold MUST force formal mode!
            for strict_strat in ("strict_hold", "hold"):
                eff_s = {"audit_quorum_shortage_strategy": strict_strat, "routine_package_review_policy": {**default_routine_package_review_policy(), "min_formal_seats": 1, "routine_plan_review_mode": "advisory_only"}}
                sr_s = resolve_effective_review_scope(eff_s, requested_scope="routine", raw_write_set=["src/feat.py"])
                self.assertEqual((sr_s["routine_plan_review_mode"], sr_s["min_formal_seats"], sr_s["plan_min_formal_seats"]), ("formal", 2, 2))

    def test_advisory_fastpath_immutability_frozen_policy_handshake_and_cross_cwd_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            repo = parent / "proj"
            _init_advisory_repo(self, repo, require_plan=True)
            clear_exec = lambda *_a, **_k: {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "reply_text": json.dumps({"verdict": "CLEAR", "summary": "ok", "findings": []})}
            with mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._discover_models_for_plan_review", return_value=_SCANNED), \
                 mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._load_executors_with_fallback", return_value=_EXECUTORS):
                res1 = run_automated_plan_cross_review(
                    repo, plan_id="plan-imm-v1", plan_markdown="# V1\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    ledger_path=Path("sub/custom-ledger.json"), external_priors=_PRIORS, executor_runner=clear_exec,
                )
                self.assertTrue(res1["approved"])
                frozen_path = Path(res1["frozen_plan_path"])
                frozen_before = frozen_path.read_bytes()
                # B2: duplicate plan_id rejected before touching frozen-plan.md
                with self.assertRaises(PlanCrossReviewEngineError) as dup_ctx:
                    run_automated_plan_cross_review(
                        repo, plan_id="plan-imm-v1", plan_markdown="# V1 TAMPERED\n",
                        author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                        ledger_path=Path("sub/custom-ledger.json"), external_priors=_PRIORS, executor_runner=clear_exec,
                    )
                self.assertEqual(dup_ctx.exception.code, "plan_already_exists")
                self.assertEqual(frozen_path.read_bytes(), frozen_before)

                # R3-03: CLI _check_gate from parent CWD != project_root accepts relative --ledger!
                old_cwd = os.getcwd()
                try:
                    os.chdir(parent)
                    cli_args = type("A", (), {
                        "project_root": str(repo), "receipt": res1["approval_receipt_path"],
                        "ledger": "sub/custom-ledger.json", "plan_id": "plan-imm-v1",
                        "expected_plan_sha256": res1["plan_sha256"], "expected_base_commit": res1["base_commit"],
                    })()
                    self.assertTrue(_check_gate(cli_args)["ok"])
                finally:
                    os.chdir(old_cwd)

                # R3-02: CLI / common gate MUST reject advisory_seats_enabled=False, policy drift, and missing frozen-plan!
                eff = load_effective_config(repo)["effective"]
                self.assertFalse(check_plan_approval_gate(receipt_path=res1["approval_receipt_path"], ledger_path=res1["ledger_path"], project_root=repo, effective_config={**eff, "advisory_seats_enabled": False})["ok"])
                self.assertFalse(check_plan_approval_gate(receipt_path=res1["approval_receipt_path"], ledger_path=res1["ledger_path"], project_root=repo, effective_config={**eff, "quorum_min_reviewers": 3})["ok"])
                frozen_path.unlink()
                self.assertFalse(check_plan_approval_gate(receipt_path=res1["approval_receipt_path"], ledger_path=res1["ledger_path"], project_root=repo, effective_config=eff)["ok"])
                frozen_path.write_bytes(frozen_before)

                # B3: default-ledger wp_delegation handshake accepts valid advisory receipt & rejects mismatches!
                res_hs = run_automated_plan_cross_review(
                    repo, plan_id="plan-hs-v1", plan_markdown="# HS\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    external_priors=_PRIORS, executor_runner=clear_exec,
                )
                hs_ok = verify_handshake_plan_approval_gate(
                    repo, eff, kind="wp_delegation", base_rev=res_hs["base_commit"],
                    tainted_families=["google-gemini"], requested_write_set=["src/feat.py"],
                    plan_approval_receipt_path=res_hs["approval_receipt_path"],
                )
                self.assertEqual(hs_ok["plan_id"], "plan-hs-v1")
                with self.assertRaises(RoleHandshakePolicyError):
                    verify_handshake_plan_approval_gate(
                        repo, eff, kind="wp_delegation", base_rev=res_hs["base_commit"],
                        tainted_families=["openai-gpt"], requested_write_set=["src/feat.py"],
                        plan_approval_receipt_path=res_hs["approval_receipt_path"],
                    )
                # B2 supersedes + corrupt ledger fail-closed + B4 escape rejection
                res_hs2 = run_automated_plan_cross_review(
                    repo, plan_id="plan-hs-v2", supersedes="plan-hs-v1", plan_markdown="# HS2\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    external_priors=_PRIORS, executor_runner=clear_exec,
                )
                self.assertTrue(res_hs2["approved"])
                self.assertFalse(check_plan_approval_gate(receipt_path=res_hs["approval_receipt_path"], project_root=repo, effective_config=eff)["ok"])
                Path(res_hs2["ledger_path"]).write_text("{corrupt", encoding="utf-8")
                with self.assertRaises(PlanCrossReviewEngineError) as cor_ctx:
                    run_automated_plan_cross_review(
                        repo, plan_id="plan-hs-v3", plan_markdown="# HS3\nUpdate src/feat.py\n",
                        author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                        external_priors=_PRIORS, executor_runner=clear_exec,
                    )
                self.assertEqual(cor_ctx.exception.code, "plan_advisory_ledger_corrupt")
                with self.assertRaises(PlanCrossReviewEngineError):
                    resolve_advisory_ledger_path(repo, "../escape/ledger.json")

    def test_r4_commit_index_env_fail_closed_zero_advisory_and_cli_ledger_collision(self) -> None:
        from synodx import REPO_ROOT
        from synodx.interfaces.cli.cli_plan_review_commands import execute_plan_review_subcommand
        from synodx.interfaces.governance.verification_helpers import _isolated_test_home

        # R4-01: .githooks/pre-commit preserves GIT_INDEX_FILE; _isolated_test_home strips & restores it;
        # real `git commit -a` and `git commit -- <path>` see the exact commit-time GIT_INDEX_FILE!
        hook_txt = (REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
        self.assertNotIn("unset GIT_DIR", hook_txt)
        self.assertNotIn("GIT_INDEX_FILE", [ln for ln in hook_txt.splitlines() if ln.strip().startswith("unset ")])
        os.environ["GIT_INDEX_FILE"] = "sentinel-idx"
        try:
            with _isolated_test_home():
                self.assertNotIn("GIT_INDEX_FILE", os.environ)
            self.assertEqual(os.environ.get("GIT_INDEX_FILE"), "sentinel-idx")
        finally:
            os.environ.pop("GIT_INDEX_FILE", None)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "hookrepo"
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "config", "user.email", "fast@example.com")
            _git(repo, "config", "user.name", "Fast Test")
            (repo / "synodx").mkdir()
            (repo / "tests").mkdir()
            (repo / "synodx/__init__.py").write_text("", encoding="utf-8")
            (repo / "tests/__init__.py").write_text("", encoding="utf-8")
            (repo / "synodx/mod.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            (repo / "tests/test_mod.py").write_text("import unittest\nfrom synodx.mod import ok\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(ok(), 1)\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            hooks_dir = repo / ".myhooks"
            hooks_dir.mkdir()
            py_exe = subprocess.sys.executable.replace("\\", "/")
            root_posix = REPO_ROOT.resolve().as_posix()
            hook_file = hooks_dir / "pre-commit"
            hook_file.write_text(
                f"#!/usr/bin/env sh\nset -eu\n"
                f"'{py_exe}' -B -c \""
                f"import sys; sys.path.insert(0, '{root_posix}'); from pathlib import Path; from unittest import mock; "
                f"from synodx.interfaces.governance.verification import run_changed_verification; "
                f"p=mock.patch('synodx.interfaces.governance.verification.doc_governance_checks', return_value=[]); p.start(); "
                f"ok,_=run_changed_verification(Path('.'), staged_only=True, jobs=1); sys.exit(0 if ok else 1)\"\n",
                encoding="utf-8",
            )
            hook_file.chmod(0o755)
            _git(repo, "config", "core.hooksPath", str(hooks_dir))
            bad_body = "def ok():\n    return 1\n\ndef too_long():\n" + ("    x = 1\n" * 105) + "    return x\n"
            (repo / "synodx/mod.py").write_text(bad_body, encoding="utf-8")
            r_all = subprocess.run(["git", "-C", str(repo), "commit", "-a", "-m", "bad-a"], capture_output=True, text=True)
            self.assertNotEqual(r_all.returncode, 0)
            self.assertIn("too_long", r_all.stdout + r_all.stderr)
            r_path = subprocess.run(["git", "-C", str(repo), "commit", "-m", "bad-p", "--", "synodx/mod.py"], capture_output=True, text=True)
            self.assertNotEqual(r_path.returncode, 0)
            self.assertIn("too_long", r_path.stdout + r_path.stderr)
            (repo / "synodx/mod.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
            (repo / "tests/test_mod.py").write_text("import unittest\nfrom synodx.mod import ok\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(ok(), 2)\n", encoding="utf-8")
            r_ok = subprocess.run(["git", "-C", str(repo), "commit", "-a", "-m", "good-a"], capture_output=True, text=True)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

        # R4-02: staged_only=True MUST fail closed on snapshot/discovery failure even on REPO_ROOT!
        import contextlib
        with mock.patch("synodx.interfaces.governance.verification.staged_snapshot_root", return_value=contextlib.nullcontext((None, "git_checkout_index_failed"))), \
             mock.patch("synodx.interfaces.governance.verification.discover_changed_files", return_value=(["synodx/mod.py"], None)), \
             mock.patch("synodx.interfaces.governance.verification.verify", return_value=0) as m_ver:
            ok_fb, det_fb = run_changed_verification(REPO_ROOT, staged_only=True, jobs=1)
            self.assertFalse(ok_fb)
            self.assertEqual(det_fb["reason"], "git_checkout_index_failed")
            self.assertEqual(m_ver.call_count, 0)

        # R4-03 + R4-04: advisory_seat_count=0 disables fast-path & gate; CLI --output cannot overwrite advisory ledger!
        with tempfile.TemporaryDirectory() as tmp:
            repo_z = Path(tmp) / "zero_adv"
            _init_advisory_repo(self, repo_z, extra_cfg={"advisory_seats_enabled": True, "advisory_seat_count": 0})
            eff_z = load_effective_config(repo_z)["effective"]
            sr_z = resolve_effective_review_scope(eff_z, requested_scope="routine", raw_write_set=["src/feat.py"])
            self.assertEqual((sr_z["routine_plan_review_mode"], sr_z["plan_min_formal_seats"]), ("formal", 1))
            calls: list[str] = []
            self.assertIsNone(maybe_run_routine_advisory_only_plan_review(
                repo_z, pid="p-z", raw_plan="# p", plan_rel=None, priors={"entries": _PRIORS}, goal="g", criteria=[],
                resolved_base="a" * 40, tainted=["google-gemini"], write_set=["src/feat.py"], core_gate_files=None,
                review_scope="routine", cross_review_mode=None, ts=int(time.time()), ledger_path=None, receipt_output=None,
                global_config_path=None, project_config_path=None, executor_runner=lambda *a, **k: calls.append("x"),
            ))
            self.assertEqual(calls, [])
            adv_led = repo_z / ".git" / "synodx" / "plan-advisory-approvals-ledger.json"
            orig_bytes = b'{"schema":"plan-advisory-approvals-ledger/1","plans":{"keep":{"state":"approved"}}}'
            adv_led.write_bytes(orig_bytes)
            cli_args = type("A", (), {
                "plan_review_action": "check-gate", "project_root": str(repo_z),
                "receipt": str(repo_z / ".git/synodx/missing.json"), "ledger": None,
                "plan_id": None, "expected_plan_sha256": None, "expected_base_commit": None,
                "output": str(adv_led), "receipt_output": None,
            })()
            self.assertEqual(execute_plan_review_subcommand(cli_args), 1)
            self.assertEqual(adv_led.read_bytes(), orig_bytes)

    def test_r5_explicit_formal_roles_immutable_receipt_and_trace_dispatch_parity(self) -> None:
        from synodx.interfaces.cli.dispatch_working_tree_scope import verify_ordinary_dispatch_plan_approval
        from synodx.telemetry.trace.trace_plan_closure import _trace_check_manifest_plan_gate

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "r5repo"
            _init_advisory_repo(self, repo, require_plan=True)
            # R5-01: explicit formal audit_roles MUST bypass advisory_only fast-path!
            self.assertIsNone(maybe_run_routine_advisory_only_plan_review(
                repo, pid="p-explicit", raw_plan="# p", plan_rel=None, priors={"entries": _PRIORS}, goal="g", criteria=[],
                resolved_base="a" * 40, tainted=["google-gemini"], write_set=["src/feat.py"], core_gate_files=None,
                review_scope="routine", cross_review_mode=None, audit_roles=("REVIEW-1", "SUP-1"), ts=int(time.time()),
                ledger_path=None, receipt_output=None, global_config_path=None, project_config_path=None, executor_runner=None,
            ))
            clear_exec = lambda *_a, **_k: {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "reply_text": json.dumps({"verdict": "CLEAR", "summary": "ok", "findings": []})}
            shared_out = repo / ".git" / "synodx" / "shared-adv-receipt.json"
            with mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._discover_models_for_plan_review", return_value=_SCANNED), \
                 mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._load_executors_with_fallback", return_value=_EXECUTORS):
                res1 = run_automated_plan_cross_review(
                    repo, plan_id="plan-r5-v1", plan_markdown="# V1\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    receipt_output=shared_out, external_priors=_PRIORS, executor_runner=clear_exec,
                )
                self.assertTrue(res1["approved"])
                orig_receipt = shared_out.read_bytes()
                # R5-02: second distinct plan reusing same receipt_output MUST fail with immutable_receipt_conflict!
                with self.assertRaises(PlanCrossReviewEngineError) as c_err:
                    run_automated_plan_cross_review(
                        repo, plan_id="plan-r5-v2", plan_markdown="# V2\nUpdate src/feat.py\n",
                        author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                        receipt_output=shared_out, external_priors=_PRIORS, executor_runner=clear_exec,
                    )
                self.assertEqual(c_err.exception.code, "immutable_receipt_conflict")
                self.assertEqual(shared_out.read_bytes(), orig_receipt)

            # R5-03: Dispatch, Handshake, and Trace ALL agree (ok=True) on the SAME advisory receipt!
            eff = load_effective_config(repo)["effective"]
            disp_args = type("A", (), {
                "plan_approval_receipt": str(shared_out), "plan_ledger_path": res1["ledger_path"],
                "plan_id": "plan-r5-v1", "plan_anchor_digest": res1["plan_sha256"],
                "review_scope": "routine", "_review_scope_explicit": False,
            })()
            d_pid, d_sha, d_hold = verify_ordinary_dispatch_plan_approval(repo, disp_args, eff, ["src/feat.py"])
            self.assertIsNone(d_hold)
            self.assertEqual((d_pid, d_sha), ("plan-r5-v1", res1["plan_sha256"]))
            hs = verify_handshake_plan_approval_gate(
                repo, eff, kind="wp_delegation", base_rev=res1["base_commit"],
                tainted_families=["google-gemini"], requested_write_set=["src/feat.py"],
                plan_approval_receipt_path=str(shared_out),
            )
            self.assertEqual(hs["plan_id"], "plan-r5-v1")
            manifest = {
                "plan_id": "plan-r5-v1", "plan_sha256": res1["plan_sha256"], "base_commit": res1["base_commit"],
                "plan_approval_receipt_path": str(shared_out), "plan_ledger_path": res1["ledger_path"],
                "write_set": ["src/feat.py"],
            }
            trace_gate = _trace_check_manifest_plan_gate(
                repo, manifest, {"candidate_id": "plan-r5-v1", "receipt_path": str(shared_out), "ledger_path": res1["ledger_path"]},
                root=repo,
            )
            self.assertTrue(trace_gate.get("ok"), trace_gate)

    def test_r6_cli_output_receipt_collision_and_advisory_to_formal_supersedes(self) -> None:
        from synodx.interfaces.cli.cli_plan_review_commands import execute_plan_review_subcommand
        from synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath import load_advisory_plan_ledger

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "r6repo"
            _init_advisory_repo(self, repo, require_plan=True)
            # R6-01: --output colliding with --receipt-output or --receipt MUST be rejected before touching file!
            rec_file = repo / ".git" / "synodx" / "existing-receipt.json"
            orig_rec = b'{"schema":"plan-advisory-approval-receipt/1","plan_id":"keep","receipt_digest":"abc"}'
            rec_file.write_bytes(orig_rec)
            for action, extra in (
                ("run", {"receipt_output": str(rec_file), "receipt": None}),
                ("check-gate", {"receipt_output": None, "receipt": str(rec_file)}),
            ):
                cli_args = type("A", (), {
                    "plan_review_action": action, "project_root": str(repo),
                    "output": str(rec_file), "ledger": None, "plan_id": "p-x", **extra,
                })()
                self.assertEqual(execute_plan_review_subcommand(cli_args), 1)
                self.assertEqual(rec_file.read_bytes(), orig_rec)

            # R6-02: advisory_only v1 (changes_requested with Major) -> formal v2 (supersedes=v1, cross_review_mode=always)!
            major_exec = lambda *_a, **_k: {
                "ok": True, "exit_code": 0, "stdout": "", "stderr": "",
                "reply_text": json.dumps({"verdict": "CONCERNS", "summary": "major issue", "findings": [
                    {"finding_id": "M1", "severity": "major", "category": "correctness", "summary": "fix edge case", "recommendation": "handle it"}
                ]}),
            }
            with mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._discover_models_for_plan_review", return_value=_SCANNED), \
                 mock.patch("synodx.orchestration.plan_review.automated_plan_review_advisory_fastpath._load_executors_with_fallback", return_value=_EXECUTORS):
                v1 = run_automated_plan_cross_review(
                    repo, plan_id="routine-r6-v1", plan_markdown="# V1\nUpdate src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", write_set=["src/feat.py"],
                    external_priors=_PRIORS, executor_runner=major_exec,
                )
            self.assertFalse(v1["approved"])
            v1_frozen_before = Path(v1["frozen_plan_path"]).read_bytes()

            eff = load_effective_config(repo)["effective"]
            cv = load_effective_config(repo)
            ev_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy(eff))
            fake_quorum = {
                "project_root": str(repo), "now_ts": int(time.time()), "scoped_selection_policy": cv["selection_policy"],
                "config_view": cv, "effective": eff,
                "scope_resolution": resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=["src/feat.py"]),
                "effective_cross_review_mode": "always", "policy_digest": compute_effective_governance_policy_digest(eff),
                "scope_binding_digest": None, "evidence_policy": ev_pol,
                "executors": [
                    {"pool": "p1", "model_id": "m1", "modes": ["ask"], "declared_readonly": True, "argv_template": ["echo", "ok"], "stdin_mode": "prompt"},
                    {"pool": "p2", "model_id": "m2", "modes": ["ask"], "declared_readonly": True, "argv_template": ["echo", "ok"], "stdin_mode": "prompt"},
                ],
                "scanned_models": [], "selection": {"ok": True},
                "formal_seats": [
                    {"seat": "REVIEW-1", "pool": "p1", "model": "m1", "origin_family": "openai-gpt", "capability_tier": "tier_s1", "credit_multiplier": 0.8, "is_advisory": False},
                    {"seat": "SUP-1", "pool": "p2", "model": "m2", "origin_family": "xai-grok", "capability_tier": "tier_s1", "credit_multiplier": 0.8, "is_advisory": False},
                ],
                "advisory_seats": [],
            }
            seen_prompts: list[str] = []

            def formal_exec(_runnable, prompt_text, _ws, **_kw):
                seen_prompts.append(prompt_text)
                is_r2 = "R2" in prompt_text or "cross-review" in prompt_text.lower() or "r1_bundle_sha256" in prompt_text
                payload = (
                    {"verdict": "APPROVE", "summary": "r2 clean", "challenges": [], "new_findings": []}
                    if is_r2 else {"verdict": "APPROVE", "summary": "r1 clean", "findings": []}
                )
                return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "reply_text": json.dumps(payload)}

            with mock.patch("synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum", return_value=fake_quorum):
                v2 = run_automated_plan_cross_review(
                    repo, plan_id="routine-r6-v2", supersedes="routine-r6-v1",
                    plan_markdown="# V2\nFixed edge case in src/feat.py\n",
                    author_family="google-gemini", review_scope="routine", cross_review_mode="always",
                    write_set=["src/feat.py"], external_priors=_PRIORS, executor_runner=formal_exec,
                )
            self.assertTrue(v2["approved"])
            self.assertEqual(Path(v1["frozen_plan_path"]).read_bytes(), v1_frozen_before)
            adv_after = load_advisory_plan_ledger(Path(v1["ledger_path"]))["plans"]["routine-r6-v1"]
            self.assertEqual(adv_after["state"], "superseded")
            self.assertEqual(adv_after["superseded_by"], "routine-r6-v2")
            self.assertTrue(any("routine-r6-v1" in p for p in seen_prompts))

    def test_fast2_routine_code_advisory_only_fastpath_and_fail_closed(self) -> None:
        from types import SimpleNamespace
        from synodx.interfaces.cli.dispatch_working_tree_runner import run_working_tree_audit_quorum
        from synodx.policy.plan_review.working_tree_quorum_rules import validate_run_plan_binding

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "fast2-code"
            _init_advisory_repo(self, repo, require_plan=False)
            eff = load_effective_config(repo)["effective"]
            # Default is formal -> zero digest drift & code_min_formal_seats == 1 (1R)
            sr_def = resolve_effective_review_scope(eff, requested_scope="routine", raw_write_set=["src/feat.py"])
            self.assertEqual((sr_def["routine_code_review_mode"], sr_def["code_min_formal_seats"], sr_def["prevent_routine_s1_spillover"]), ("formal", 1, False))

            # Enable routine_code_review_mode=advisory_only + prevent_routine_s1_spillover=True
            cfg_path = repo / ".git" / "synodx" / "project-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["routine_package_review_policy"]["routine_code_review_mode"] = "advisory_only"
            cfg["routine_package_review_policy"]["prevent_routine_s1_spillover"] = True
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            eff2 = load_effective_config(repo)["effective"]
            sr_adv = resolve_effective_review_scope(eff2, requested_scope="routine", raw_write_set=["src/feat.py"])
            self.assertEqual((sr_adv["routine_code_review_mode"], sr_adv["code_min_formal_seats"], sr_adv["prevent_routine_s1_spillover"]), ("advisory_only", 0, True))
            # Fail-closed on milestone, major, protected path, core gate, strict_hold
            sr_ms = resolve_effective_review_scope(eff2, requested_scope="milestone", raw_write_set=["src/feat.py"])
            self.assertEqual((sr_ms["routine_code_review_mode"], sr_ms["prevent_routine_s1_spillover"]), ("formal", False))
            sr_prot = resolve_effective_review_scope({**eff2, "protected_paths": ["AGENTS.md"]}, requested_scope="routine", raw_write_set=["AGENTS.md"])
            self.assertEqual((sr_prot["effective_scope"], sr_prot["routine_code_review_mode"], sr_prot["code_min_formal_seats"]), ("major", "formal", 2))
            sr_strict = resolve_effective_review_scope({**eff2, "audit_quorum_shortage_strategy": "strict_hold"}, requested_scope="routine", raw_write_set=["src/feat.py"])
            self.assertEqual((sr_strict["routine_code_review_mode"], sr_strict["code_min_formal_seats"]), ("formal", 2))

            # End-to-end working-tree audit dispatches ONLY free ADVISORY-1 (max_credit_multiplier=0.0)
            (repo / "src" / "feat.py").write_text("X = 2\n", encoding="utf-8")
            task_f = repo / "task.md"
            task_f.write_text("# Routine Task\n", encoding="utf-8")
            seen_calls: list[tuple[str, object]] = []

            def _make_stub(verdict: str):
                def _stub(seat_args):
                    seen_calls.append((seat_args.audit_exec_seat, getattr(seat_args, "max_credit_multiplier", None)))
                    raw_p, wp_p = Path(seat_args.raw_output), Path(seat_args.wp_audit_receipt)
                    raw_txt = f"ADVISORY_VERDICT: {verdict}\nLooks fine.\n"
                    raw_p.write_text(raw_txt, encoding="utf-8")
                    import hashlib
                    raw_sha = hashlib.sha256(raw_p.read_bytes()).hexdigest()
                    wp_doc = {
                        "schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2, "wp_id": seat_args.wp_id,
                        "slice_id": seat_args.slice_id, "dispatch_id": "disp-adv-1",
                        "wave_id": seat_args.wave_id, "logical_audit_id": seat_args.logical_audit_id,
                        "code_anchor_commit": seat_args.code_anchor, "raw_receipt_sha256": raw_sha,
                        "verdict": verdict,
                        "seat": {"role": seat_args.audit_exec_seat, "pool": "gemini-web-pool", "model_id": "neon",
                                 "family": "google-gemini", "profile_id": "gemini-web-pool:neon",
                                 "tier": "tier_s1", "advisory_only": True, "voting_weight": 0},
                    }
                    wp_p.write_text(json.dumps(wp_doc), encoding="utf-8")
                    return {"dispatch_id": "disp-adv-1", "status": "dispatched", "process_spawned": True,
                            "execution": {"executed_seat": wp_doc["seat"]}}, 0
                return _stub

            base_ns = SimpleNamespace(
                project_root=str(repo), task_file=str(task_f), review_scope="routine",
                author_family="google-gemini", write_set=["src/feat.py"], _structured_write_set=True,
                audit_roles=None, audit_purpose="diff_review", _audit_purpose_explicit=False,
                global_config_path=None, policy=None, receipt=None, output=None, raw_output=None,
                wp_audit_receipt=None, wp_id="WT-FAST2", slice_id="S-FAST2", code_anchor=None, base_commit=None,
            )
            rec_ok, code_ok = run_working_tree_audit_quorum(base_ns, _make_stub("PASS"))
            self.assertEqual((code_ok, rec_ok["all_passed"], rec_ok["status"]), (0, True, "passed"))
            self.assertEqual(seen_calls, [("ADVISORY-1", 0.0)])
            self.assertEqual((rec_ok["routine_code_review_mode"], rec_ok["advisory_only_fastpath"], rec_ok["formal_quorum_satisfied"], rec_ok["required_formal_roles"]), ("advisory_only", True, False, []))
            # Formal handshake binding STILL rejects 0-formal-seat advisory_only run-plan (anti-spoofing!)
            rp = json.loads(Path(rec_ok["run_plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(validate_run_plan_binding(eff2, rec_ok, rp, ["ADVISORY-1"], [], code_anchor=rec_ok["working_tree_anchor"]["code_anchor"], rec_scope="routine"), "review_receipt_integrity_failed")

            # A distinct candidate is required for another model vote; CONCERNS must block it.
            (repo / "src" / "feat.py").write_text("X = 3\n", encoding="utf-8")
            rec_bad, code_bad = run_working_tree_audit_quorum(base_ns, _make_stub("CONCERNS"))
            self.assertEqual((code_bad, rec_bad["all_passed"], rec_bad["status"]), (2, False, "changes_requested"))

    def test_fast2_prevent_routine_s1_spillover_filter_and_digest(self) -> None:
        from synodx.interfaces.cli.dispatch_working_tree_scope import filter_routine_s1_spillover_models
        from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat

        self.assertEqual(allowed_tiers_for_seat("REVIEW-1", {"REVIEW": "tier_s2"}, prevent_s1_spillover=False), ("tier_s1", "tier_s2"))
        self.assertEqual(allowed_tiers_for_seat("REVIEW-1", {"REVIEW": "tier_s2"}, prevent_s1_spillover=True), ("tier_s2",))
        models = [
            {"backend_pool_id": "codex-chatgpt-pool", "model_id": "gpt-6.3-astra", "capability_tier": "tier_s1", "credit_multiplier": 1.0},
            {"backend_pool_id": "gemini-web-pool", "model_id": "neon", "capability_tier": "tier_s1", "credit_multiplier": 0.0},
            {"backend_pool_id": "codebuddy-pool", "model_id": "glm-5.4", "capability_tier": "tier_s2", "credit_multiplier": 0.3},
        ]
        eff = {"model_credit_multipliers": {"neon": 0.0}}
        kept = filter_routine_s1_spillover_models(models, {}, eff)
        self.assertEqual([m["model_id"] for m in kept], ["neon", "glm-5.4"])
        # Default routine_code_review_mode=formal & prevent_routine_s1_spillover=False produce ZERO digest drift
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "dig"
            _init_advisory_repo(self, repo, require_plan=False)
            eff_a = load_effective_config(repo)["effective"]
            d_default = compute_effective_governance_policy_digest(eff_a)
            eff_b = {**eff_a, "routine_package_review_policy": {**eff_a["routine_package_review_policy"], "routine_code_review_mode": "advisory_only"}}
            self.assertNotEqual(d_default, compute_effective_governance_policy_digest(eff_b))
            eff_c = {**eff_a, "routine_package_review_policy": {**eff_a["routine_package_review_policy"], "prevent_routine_s1_spillover": True}}
            self.assertNotEqual(d_default, compute_effective_governance_policy_digest(eff_c))


if __name__ == "__main__":
    unittest.main()
