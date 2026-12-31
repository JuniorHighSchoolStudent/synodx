"""Slice TB-0 tests: opt-in working-tree HEAD-trusted live-metric counter-sync fast-path."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch.working_tree_audit import (
    build_working_tree_audit_receipt,
    canonical_working_tree_run_dir,
    canonical_working_tree_staging_paths,
    freeze_working_tree_run_plan,
)
from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
from synodx.orchestration.sessions.desktop_handshake_service import (
    offer_handshake,
    transition_handshake,
)
from synodx.orchestration.sessions.desktop_session_registration import register_desktop_session
from synodx.orchestration.sessions.handshake_evidence_verifier import (
    RoleHandshakePolicyError,
    verify_review_receipt_file,
)
from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
from synodx.policy.plan_review.review_scope_cascade_rules import REVIEW_SCOPE_CORE_GATE_PATHS
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
    normalize_routine_package_review_policy,
    resolve_effective_review_scope,
)
from synodx.policy.plan_review.working_tree_quorum_rules import (
    working_tree_logical_audit_id,
    working_tree_wave_id,
)
from synodx.runtime.git_metric_diff import (
    DOC_GOVERNANCE_POLICY_SCHEMA,
    detect_pure_metric_sync_evidence,
    verify_metric_sync_evidence_live,
)

_MOD_PATTERN = r"六层\s*\*{0,2}(\d+)\*{0,2}\s*个?(?:\s*`synodx/\*\.py`)?\s*模块"
_CLI_PATTERN = r"\*{0,2}(\d+)\*{0,2}\s*个\s*(?:统一\s*)?CLI\s*子命令"
_SVG_PATTERN = r"六层架构\s*(\d+)\s*模块"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _policy_doc(assertions: list[dict] | None = None) -> dict:
    return {
        "schema": DOC_GOVERNANCE_POLICY_SCHEMA,
        "live_metric_assertions": assertions if assertions is not None else [
            {
                "metric": "python_module_count",
                "paths": ["README.md", "docs/design.md", "docs/roadmap.md", "docs/runtime-adapters.md", "docs/diagrams/index.html"],
                "pattern": _MOD_PATTERN,
                "require_match": True,
            },
            {
                "metric": "python_module_count",
                "paths": ["docs/diagrams/06-multi-agent-dag-and-watchdog.svg"],
                "pattern": _SVG_PATTERN,
                "require_match": True,
            },
            {
                "metric": "cli_subcommand_count",
                "paths": ["README.md", "docs/design.md"],
                "pattern": _CLI_PATTERN,
                "require_match": True,
            },
        ],
    }


def _wtext(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _init_metric_repo(repo: Path, *, policy: dict | None = None) -> str:
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "tb0@example.com")
    _git(repo, "config", "user.name", "TB0 Test")
    for rel, text in (
        ("AGENTS.md", "六层 **775** 个模块\n"),
        ("README.md", "Python 3.11+ 涵盖六层 775 个模块与 32 个统一 CLI 子命令。CLI 连通结果缓存 7 天，CLI <= 100 行，默认 8 个文件。\n"),
        ("docs/design.md", "当前代码树涵盖六层 **775** 个 `synodx/*.py` 模块与 **32** 个统一 CLI 子命令。\n"),
        ("docs/roadmap.md", "代码树涵盖六层 **775** 个 `synodx/*.py` 模块。\n"),
        ("docs/runtime-adapters.md", "覆盖六层 **775** 个模块。\n"),
        ("docs/diagrams/index.html", "<p>六层 775 个模块与 32 个统一 CLI 子命令</p>\n"),
        ("docs/diagrams/06-multi-agent-dag-and-watchdog.svg", "<svg><text>六层架构 775 模块</text></svg>\n"),
        ("src/mod.py", "COUNT = 775\n"),
    ):
        _wtext(repo / rel, text)
    _wtext(repo / ".synodx" / "doc-governance-policy.json", json.dumps(policy or _policy_doc(), ensure_ascii=False, indent=2))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _base_effective() -> dict:
    return {
        "pool_gates": {}, "default_pool_enabled": True, "enforce_pool_gates": True,
        "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
        "allowed_audit_granularities": ["slice", "work_package"],
        "allow_manual_audit_receipts": False,
        "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
        "tier_taxonomy_version": 2,
    }


def _effective_cfg(*, opt_in: bool = False, strategy: str = "advisory_plus_1r1s",
                   protected: list[str] | None = None, enabled: bool = True,
                   max_files: int = 8, milestone_max: int = 24) -> dict:
    base = _base_effective()
    base["protected_paths"] = protected if protected is not None else ["AGENTS.md", "README.md", "docs/design.md", "docs/roadmap.md"]
    base["audit_quorum_shortage_strategy"] = strategy
    base["routine_package_review_policy"] = {
        **default_routine_package_review_policy(),
        "enabled": enabled,
        "min_formal_seats": 1,
        "max_write_set_files": max_files,
        "milestone_enabled": True,
        "milestone_max_write_set_files": milestone_max,
        "milestone_min_formal_seats": 1,
        "allow_working_tree_metric_sync_exemption": opt_in,
    }
    return base


def _write_1r_receipt_and_run_plan(repo: Path, write_set: list[str], scope_res: dict, *,
                                   wp_id: str = "WT-TB0", run_id: str = "100-abc12345",
                                   omit_metric_fields: bool = False) -> tuple[Path, Path]:
    anchor = compute_working_tree_anchor(repo, write_set)
    rp_info = freeze_working_tree_run_plan(
        repo, wp_id, "SLICE-TB0", run_id, anchor["code_anchor"],
        scope_res, ["google-gemini"], ("REVIEW-1",), {}, anchor=anchor,
    )
    rp_path = Path(rp_info["run_plan_path"])
    raw_p, wp_p = canonical_working_tree_staging_paths(repo, wp_id, "REVIEW-1", run_id=run_id)
    raw_bytes = b"VERDICT: PASS\nAll checks passed.\n"
    raw_p.write_bytes(raw_bytes)
    wp_doc = {
        "schema": "wp-audit-receipt/1",
        "wp_id": wp_id, "slice_id": "SLICE-TB0", "dispatch_id": "disp-1",
        "wave_id": working_tree_wave_id(run_id),
        "logical_audit_id": working_tree_logical_audit_id(run_id, "REVIEW-1"),
        "code_anchor_commit": anchor["code_anchor"],
        "verdict": "PASS", "tier": "tier_s2", "tier_taxonomy_version": 2,
        "raw_receipt_path": str(raw_p),
        "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "seat": {
            "role": "REVIEW-1", "pool": "codebuddy-pool", "model_id": "glm-5.4",
            "family": "zhipu-glm", "profile_id": "codebuddy-pool:glm-5.4",
            "tier": "tier_s2", "tier_taxonomy_version": 2, "advisory_only": False, "voting_weight": 1,
        },
    }
    wp_bytes = json.dumps(wp_doc, sort_keys=True).encode("utf-8")
    wp_p.write_bytes(wp_bytes)
    seat_row = {
        "role": "REVIEW-1", "ok": True, "exit_code": 0, "advisory_only": False, "voting_weight": 1,
        "status": "dispatched", "process_spawned": True, "verdict": "PASS",
        "pool": "codebuddy-pool", "model_id": "glm-5.4", "family": "zhipu-glm",
        "profile_id": "codebuddy-pool:glm-5.4", "tier": "tier_s2", "tier_taxonomy_version": 2,
        "wp_receipt_sha256": hashlib.sha256(wp_bytes).hexdigest(), "dispatch_id": "disp-1",
        "wave_id": working_tree_wave_id(run_id), "logical_audit_id": working_tree_logical_audit_id(run_id, "REVIEW-1"),
        "raw_output_path": str(raw_p), "wp_audit_receipt_path": str(wp_p),
    }
    rec = build_working_tree_audit_receipt(
        schema="working-tree-audit-receipt/1", tier_taxonomy_version=2, status="passed", all_ok=True,
        scope_res=scope_res, rp_info=rp_info, shortage_meta={}, root=repo, wp_id=wp_id,
        slice_id="SLICE-TB0", run_id=run_id, matrix_auto_synced=False, overflow_rerouted=False,
        promo_detail={}, authors=["google-gemini"], distinct_formal=["zhipu-glm"],
        family_collision=False, anchor_before=anchor, drifted=False, seat_rows=[seat_row],
    )
    if omit_metric_fields:
        rp_doc = json.loads(rp_path.read_text("utf-8"))
        for k in ("metric_sync_exempt_paths", "metric_sync_evidence"):
            rp_doc.pop(k, None)
            rec.pop(k, None)
        rp_bytes = (json.dumps(rp_doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        rp_path.write_bytes(rp_bytes)
        rec["run_plan_sha256"] = hashlib.sha256(rp_bytes).hexdigest()
    rec_path = canonical_working_tree_run_dir(repo, wp_id, run_id=run_id) / "wt-receipt.json"
    rec_path.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return rec_path, rp_path


class MetricSyncScopeExemptionTests(unittest.TestCase):
    def test_opt_in_governance_digest_and_core_gate_tightening(self) -> None:
        base_no_key = _base_effective()
        base_no_key["routine_package_review_policy"] = {
            k: v for k, v in default_routine_package_review_policy().items()
            if k != "allow_working_tree_metric_sync_exemption"
        }
        base_false = _effective_cfg(opt_in=False)
        base_false_legacy = _base_effective()
        base_false_legacy["routine_package_review_policy"] = default_routine_package_review_policy()
        self.assertEqual(
            compute_effective_governance_policy_digest(base_no_key),
            compute_effective_governance_policy_digest(base_false_legacy),
        )
        base_true = _effective_cfg(opt_in=True)
        self.assertNotEqual(
            compute_effective_governance_policy_digest(base_false),
            compute_effective_governance_policy_digest(base_true),
        )
        self.assertIn("synodx/runtime/git_metric_diff.py", REVIEW_SCOPE_CORE_GATE_PATHS)
        self.assertIn(".synodx/doc-governance-policy.json", REVIEW_SCOPE_CORE_GATE_PATHS)
        for core_path in ("synodx/runtime/git_metric_diff.py", ".synodx/doc-governance-policy.json"):
            res = resolve_effective_review_scope(base_true, requested_scope="routine", raw_write_set=[core_path])
            self.assertEqual(res["effective_scope"], "major")
            self.assertEqual(res["escalation_reason"], "touches_core_gate_file")
        with self.assertRaises(Exception):
            normalize_routine_package_review_policy({"allow_working_tree_metric_sync_exemption": "yes"})

    def test_staging_modes_and_pure_metric_vs_attack_negatives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_metric_repo(repo)
            cfg_opt_in = _effective_cfg(opt_in=True, protected=["AGENTS.md", "README.md", "docs/*.md"])
            cfg_default = _effective_cfg(opt_in=False)
            # Unstaged pure metric bump across all 6 docs + 1 business file.
            for rel in ("README.md", "docs/design.md", "docs/roadmap.md", "docs/runtime-adapters.md",
                        "docs/diagrams/index.html", "docs/diagrams/06-multi-agent-dag-and-watchdog.svg"):
                p = repo / rel
                _wtext(p, p.read_text("utf-8").replace("775", "776"))
            _wtext(repo / "src/mod.py", "COUNT = 776\n")
            ws = ["src/mod.py", "README.md", "docs/design.md", "docs/roadmap.md",
                  "docs/runtime-adapters.md", "docs/diagrams/index.html",
                  "docs/diagrams/06-multi-agent-dag-and-watchdog.svg"]
            # Unauthorized project (default opt_in=False) and non-WT call (allow_working_tree_metric_sync=False) fail closed!
            self.assertEqual(resolve_effective_review_scope(cfg_default, requested_scope="routine", raw_write_set=ws, project_root=repo, allow_working_tree_metric_sync=True)["effective_scope"], "major")
            self.assertEqual(resolve_effective_review_scope(cfg_opt_in, requested_scope="routine", raw_write_set=ws, project_root=repo, allow_working_tree_metric_sync=False)["effective_scope"], "major")
            # Authorized working-tree call stays routine 1R even under wildcard protected docs/*.md!
            ok_res = resolve_effective_review_scope(cfg_opt_in, requested_scope="routine", raw_write_set=ws, project_root=repo, allow_working_tree_metric_sync=True)
            self.assertEqual(ok_res["effective_scope"], "routine")
            self.assertEqual(ok_res["min_formal_seats"], 1)
            self.assertEqual(len(ok_res["metric_sync_exempt_paths"]), 6)
            self.assertEqual(ok_res["metric_sync_evidence"]["README.md"]["staging_state"], "unstaged_only")
            # Staged-only also passes.
            _git(repo, "add", "README.md")
            st_ev = detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset())
            self.assertEqual(st_ev["README.md"]["staging_state"], "staged_only")
            # Mixed partial staging (staged 776 + unstaged 777) rejected fail-closed!
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8").replace("776", "777"))
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})
            _git(repo, "checkout", "HEAD", "--", "README.md")
            # Unmodified rejected.
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})
            # Content attacks on README.md all rejected!
            orig = (repo / "README.md").read_text("utf-8")
            for mutated in (
                orig.replace("3.11+", "4.11+"),
                orig.replace("7 天", "30 天"),
                orig.replace("<= 100", "<= 999"),
                orig.replace("默认 8 个", "默认 24 个"),
                orig.replace("775", "776") + "extra prose\n",
            ):
                _wtext(repo / "README.md", mutated)
                self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})
                res_atk = resolve_effective_review_scope(cfg_opt_in, requested_scope="routine", raw_write_set=["README.md"], project_root=repo, allow_working_tree_metric_sync=True)
                self.assertEqual(res_atk["effective_scope"], "major")
            # Git mode 100644 -> 100755 rejected!
            _wtext(repo / "README.md", orig.replace("775", "776"))
            _git(repo, "update-index", "--chmod=+x", "README.md")
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})

    def test_policy_authority_non_git_binary_and_escalation_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_git = Path(tmp) / "nongit"
            non_git.mkdir()
            (non_git / "README.md").write_text("六层 776 个模块\n", encoding="utf-8")
            self.assertEqual(detect_pure_metric_sync_evidence(non_git, ["README.md"], frozenset()), {})

            # Invalid policy schemas (unknown metric, groups!=1, bad schema, missing required match) -> zero exemptions.
            for bad_pol in (
                {"schema": "wrong/1", "live_metric_assertions": _policy_doc()["live_metric_assertions"]},
                _policy_doc([{"metric": "unknown_metric", "paths": ["README.md"], "pattern": _MOD_PATTERN, "require_match": True}]),
                _policy_doc([{"metric": "python_module_count", "paths": ["README.md"], "pattern": r"(\d+).*(\d+)", "require_match": True}]),
                _policy_doc([{"metric": "python_module_count", "paths": ["README.md"], "pattern": r"NEVER_MATCH_(\d+)", "require_match": True}]),
            ):
                rdir = Path(tmp) / f"bad-{hash(json.dumps(bad_pol, sort_keys=True)) & 0xffff}"
                rdir.mkdir()
                _init_metric_repo(rdir, policy=bad_pol)
                (rdir / "README.md").write_text((rdir / "README.md").read_text("utf-8").replace("775", "776"), encoding="utf-8")
                self.assertEqual(detect_pure_metric_sync_evidence(rdir, ["README.md"], frozenset()), {})

            # Working-tree policy drift/widening rejected!
            repo = Path(tmp) / "drift-pol"
            repo.mkdir()
            _init_metric_repo(repo)
            (repo / "README.md").write_text((repo / "README.md").read_text("utf-8").replace("775", "776"), encoding="utf-8")
            pol_p = repo / ".synodx" / "doc-governance-policy.json"
            drifted_pol = _policy_doc()
            drifted_pol["live_metric_assertions"].append({"metric": "python_module_count", "paths": ["AGENTS.md"], "pattern": _MOD_PATTERN, "require_match": True})
            pol_p.write_text(json.dumps(drifted_pol), encoding="utf-8")
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})
            _git(repo, "checkout", "HEAD", "--", ".synodx/doc-governance-policy.json")

            # Binary file & untracked file rejected.
            (repo / "docs" / "untracked.md").write_text("六层 776 个模块\n", encoding="utf-8")
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["docs/untracked.md"], frozenset()), {})
            (repo / "README.md").write_bytes(b"\x00binary")
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], frozenset()), {})
            _git(repo, "checkout", "HEAD", "--", "README.md")
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8").replace("775", "776"))

            # Escalation reason priorities, 8/9 & 24/25 boundaries, strict_hold floor, ordinary .py routine.
            cfg = _effective_cfg(opt_in=True)
            ag = resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=["AGENTS.md"], project_root=repo, allow_working_tree_metric_sync=True)
            self.assertEqual(ag["escalation_reason"], "touches_protected_path")
            ws8 = [f"src/f{i}.py" for i in range(8)] + ["README.md"]
            ws9 = [f"src/f{i}.py" for i in range(9)] + ["README.md"]
            self.assertEqual(resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=ws8, project_root=repo, allow_working_tree_metric_sync=True)["effective_scope"], "routine")
            self.assertEqual(resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=ws9, project_root=repo, allow_working_tree_metric_sync=True)["escalation_reason"], "write_set_exceeds_routine_limit")
            ws24 = [f"src/f{i}.py" for i in range(24)] + ["README.md"]
            ws25 = [f"src/f{i}.py" for i in range(25)] + ["README.md"]
            self.assertEqual(resolve_effective_review_scope(cfg, requested_scope="milestone", raw_write_set=ws24, project_root=repo, allow_working_tree_metric_sync=True)["effective_scope"], "milestone")
            self.assertEqual(resolve_effective_review_scope(cfg, requested_scope="milestone", raw_write_set=ws25, project_root=repo, allow_working_tree_metric_sync=True)["escalation_reason"], "write_set_exceeds_milestone_limit")
            self.assertEqual(resolve_effective_review_scope(cfg, requested_scope="major", raw_write_set=["src/mod.py"], project_root=repo, allow_working_tree_metric_sync=True)["effective_scope"], "major")
            self.assertEqual(resolve_effective_review_scope(_effective_cfg(opt_in=True, enabled=False), requested_scope="routine", raw_write_set=["src/mod.py"], project_root=repo, allow_working_tree_metric_sync=True)["escalation_reason"], "routine_policy_disabled")
            self.assertEqual(resolve_effective_review_scope(_effective_cfg(opt_in=True, strategy="strict_hold"), requested_scope="routine", raw_write_set=["src/mod.py"], project_root=repo, allow_working_tree_metric_sync=True)["min_formal_seats"], 2)

    def test_pre_freeze_toctou_races_and_frozen_only_handshake_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_metric_repo(repo)
            cfg = _effective_cfg(opt_in=True)
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8").replace("775", "776"))
            _wtext(repo / "src/mod.py", "COUNT = 776\n")
            ws = ["src/mod.py", "README.md"]
            anchor = compute_working_tree_anchor(repo, ws)
            scope_res = resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=ws, project_root=repo, allow_working_tree_metric_sync=True)
            self.assertEqual(scope_res["effective_scope"], "routine")

            # Valid freeze + handshake verification passes!
            rec_path, rp_path = _write_1r_receipt_and_run_plan(repo, ws, scope_res, wp_id="WT-OK", run_id="100-ok000001")
            ver = verify_review_receipt_file(repo, cfg, str(rec_path), ws)
            self.assertTrue(ver["all_passed"])

            # Stripping metric fields from both run_plan and receipt (with updated sha256) restores major & rejects 1R!
            rec_stripped, _ = _write_1r_receipt_and_run_plan(repo, ws, scope_res, wp_id="WT-STRIP", run_id="100-strip001", omit_metric_fields=True)
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(repo, cfg, str(rec_stripped), ws)

            # Disabling opt-in fails closed on previously frozen receipt!
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(repo, _effective_cfg(opt_in=False), str(rec_path), ws)

            # TOCTOU race 1: index-only partial staging after scope resolution -> freeze & handshake both fail closed!
            _git(repo, "add", "README.md")
            with self.assertRaisesRegex(ValueError, "working_tree_metric_sync_drifted"):
                freeze_working_tree_run_plan(repo, "WT-IDX", "SLICE-TB0", "100-idx00001", anchor["code_anchor"], scope_res, ["google-gemini"], ("REVIEW-1",), {}, anchor=anchor)
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(repo, cfg, str(rec_path), ws)
            _git(repo, "reset", "HEAD", "--", "README.md")

            # TOCTOU race 2: working-tree body mutation after scope resolution -> freeze & handshake fail closed!
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8") + "prose\n")
            with self.assertRaisesRegex(ValueError, "working_tree_metric_sync_drifted"):
                freeze_working_tree_run_plan(repo, "WT-BODY", "SLICE-TB0", "100-body0001", anchor["code_anchor"], scope_res, ["google-gemini"], ("REVIEW-1",), {}, anchor=anchor)
            with self.assertRaises(RoleHandshakePolicyError):
                verify_review_receipt_file(repo, cfg, str(rec_path), ws)

            # TOCTOU race 3: HEAD move after scope resolution -> freeze fails closed!
            _git(repo, "checkout", "HEAD", "--", "README.md")
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8").replace("775", "776"))
            _wtext(repo / "other.txt", "move head\n")
            _git(repo, "add", "other.txt")
            _git(repo, "commit", "-m", "advance head")
            with self.assertRaisesRegex(ValueError, "working_tree_metric_sync_drifted"):
                freeze_working_tree_run_plan(repo, "WT-HEAD", "SLICE-TB0", "100-head0001", anchor["code_anchor"], scope_res, ["google-gemini"], ("REVIEW-1",), {}, anchor=anchor)

            # Normal historical 1R receipt (without protected docs or metric fields) remains compatible!
            ws_plain = ["src/mod.py"]
            scope_plain = resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=ws_plain, project_root=repo, allow_working_tree_metric_sync=True)
            rec_plain, _ = _write_1r_receipt_and_run_plan(repo, ws_plain, scope_plain, wp_id="WT-PLAIN", run_id="100-plain001")
            self.assertTrue(verify_review_receipt_file(repo, cfg, str(rec_plain), ws_plain)["all_passed"])

    def test_wp_delegation_subset_boundary_with_metric_sync_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head = _init_metric_repo(repo)
            cfg = _effective_cfg(opt_in=True)
            cfg["require_plan_review"] = True
            cfg["mode"] = "active"
            cfg["project_id"] = "tb0-hs"
            cfg_view = {"effective": cfg, "project_id": "tb0-hs"}
            _wtext(repo / "README.md", (repo / "README.md").read_text("utf-8").replace("775", "776"))
            _wtext(repo / "src/mod.py", "COUNT = 776\n")
            ws_full = ["src/mod.py", "README.md"]
            scope_res = resolve_effective_review_scope(cfg, requested_scope="routine", raw_write_set=ws_full, project_root=repo, allow_working_tree_metric_sync=True)
            rec_full, _ = _write_1r_receipt_and_run_plan(repo, ws_full, scope_res, wp_id="WT-HS", run_id="100-hs000001")
            snap_sha = json.loads(rec_full.read_text("utf-8"))["working_tree_anchor"]["working_tree_sha256"]
            with (
                mock.patch("synodx.orchestration.sessions.desktop_session_registration.load_effective_config", return_value=cfg_view),
                mock.patch("synodx.orchestration.sessions.desktop_handshake_service.load_effective_config", return_value=cfg_view),
                mock.patch("synodx.orchestration.sessions.desktop_handshake_service.verify_handshake_plan_approval_gate", return_value={"plan_id": "p1", "plan_sha256": "a" * 64}),
            ):
                s_plan = register_desktop_session(repo, session_id="sess-plan-1", pool="gemini-web-pool", model="carbon", interaction_mode="plan", declared_family="google-gemini")["session_id"]
                s_code = register_desktop_session(repo, session_id="sess-code-1", pool="codex-chatgpt-pool", model="gpt-6.3-astra", interaction_mode="code", declared_family="openai-gpt")["session_id"]
                hs = offer_handshake(
                    repo, kind="wp_delegation", from_session_id=s_plan, to_role="implementer",
                    idempotency_key="tb0-full-1", summary="TB-0 full ws", input_baseline_revision=head,
                    target_interaction_mode="code", write_set=ws_full, tainted_author_families=["google-gemini"],
                )
                acc = transition_handshake(repo, handshake_id=hs["handshake_id"], action="ack", actor_session_id=s_code, expected_revision=hs["revision"], actor_role="implementer")
                dlv = transition_handshake(repo, handshake_id=hs["handshake_id"], action="deliver", actor_session_id=s_code, expected_revision=acc["revision"], actor_role="implementer", output_snapshot_sha256=snap_sha, writer_stopped_attested=True)
                done = transition_handshake(repo, handshake_id=hs["handshake_id"], action="respond", actor_session_id=s_plan, expected_revision=dlv["revision"], actor_role="coordinator", verdict="accepted", review_receipt_path=str(rec_full))
                self.assertEqual(done["state"], "accepted")

                # Unapproved extra doc in receipt when delegation only authorized ["src/mod.py"] is rejected!
                s_code2 = register_desktop_session(repo, session_id="sess-code-2", pool="codex-chatgpt-pool", model="gpt-6.3-astra", interaction_mode="code", declared_family="openai-gpt")["session_id"]
                hs2 = offer_handshake(
                    repo, kind="wp_delegation", from_session_id=s_plan, to_role="implementer",
                    idempotency_key="tb0-sub-1", summary="code only", input_baseline_revision=head,
                    target_interaction_mode="code", write_set=["src/mod.py"], tainted_author_families=["google-gemini"],
                )
                snap_sha_sub = compute_working_tree_anchor(repo, ["src/mod.py"])["working_tree_sha256"]
                acc2 = transition_handshake(repo, handshake_id=hs2["handshake_id"], action="ack", actor_session_id=s_code2, expected_revision=hs2["revision"], actor_role="implementer")
                dlv2 = transition_handshake(repo, handshake_id=hs2["handshake_id"], action="deliver", actor_session_id=s_code2, expected_revision=acc2["revision"], actor_role="implementer", output_snapshot_sha256=snap_sha_sub, writer_stopped_attested=True)
                with self.assertRaisesRegex(RoleHandshakePolicyError, "review_receipt_writeset_mismatch"):
                    transition_handshake(repo, handshake_id=hs2["handshake_id"], action="respond", actor_session_id=s_plan, expected_revision=dlv2["revision"], actor_role="coordinator", verdict="accepted", review_receipt_path=str(rec_full))

    def test_policy_index_untracked_and_legacy_path_contract(self) -> None:
        from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
        from synodx.interfaces.governance.doc_hygiene_policy import validate_doc_governance_policy
        from synodx.runtime.git_metric_diff import validate_live_metric_assertion_item

        # Legacy Windows backslash path normalizes identically; traversal / drive / NUL / abs rejected.
        ok_item = validate_live_metric_assertion_item({
            "metric": "python_module_count", "paths": [r"docs\design.md"], "pattern": r"modules:\s+(\d+)",
        })
        self.assertEqual(ok_item["paths"], ["docs/design.md"])
        pol = validate_doc_governance_policy({
            "schema": "doc-governance-policy/1",
            "live_metric_assertions": [{"metric": "python_module_count", "paths": [r"docs\design.md"], "pattern": r"modules:\s+(\d+)"}],
        })
        self.assertEqual(pol["live_metric_assertions"][0]["paths"], ["docs/design.md"])
        for bad_path in ("docs/../README.md", "C:README.md", "README.md\x00", "/README.md", "."):
            bad_item = {"metric": "python_module_count", "paths": [bad_path], "pattern": r"modules:\s+(\d+)"}
            with self.assertRaises(ValueError):
                validate_live_metric_assertion_item(bad_item)
            with self.assertRaises(DocGovernanceError):
                validate_doc_governance_policy({"schema": "doc-governance-policy/1", "live_metric_assertions": [bad_item]})

        # Removing policy from Git index while keeping working-tree file MUST deny exemption.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_metric_repo(repo)
            core_cf = frozenset(p.casefold() for p in REVIEW_SCOPE_CORE_GATE_PATHS)
            _wtext(
                repo / "README.md",
                "Python 3.11+ 涵盖六层 776 个模块与 32 个统一 CLI 子命令。CLI 连通结果缓存 7 天，CLI <= 100 行，默认 8 个文件。\n",
            )
            cfg = _effective_cfg(opt_in=True)
            scope_before = resolve_effective_review_scope(
                cfg, requested_scope="routine", raw_write_set=["src/mod.py", "README.md"],
                project_root=repo, allow_working_tree_metric_sync=True,
            )
            self.assertEqual(scope_before["effective_scope"], "routine")
            ev_before = scope_before["metric_sync_evidence"]
            self.assertIn("README.md", ev_before)
            rec_path, _rp = _write_1r_receipt_and_run_plan(repo, ["src/mod.py", "README.md"], scope_before)

            _git(repo, "rm", "--cached", ".synodx/doc-governance-policy.json")
            self.assertTrue((repo / ".synodx/doc-governance-policy.json").is_file())
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], core_cf), {})
            self.assertFalse(verify_metric_sync_evidence_live(repo, ev_before))
            res = resolve_effective_review_scope(
                cfg, requested_scope="routine", raw_write_set=["src/mod.py", "README.md"],
                project_root=repo, allow_working_tree_metric_sync=True,
            )
            self.assertEqual(res["effective_scope"], "major")
            self.assertEqual(res["escalation_reason"], "touches_protected_path")
            with self.assertRaisesRegex(RoleHandshakePolicyError, "review_receipt_integrity_failed"):
                verify_review_receipt_file(repo, cfg, str(rec_path), ["src/mod.py", "README.md"])

            # Re-add policy with executable mode 100755 in index -> also rejected!
            _git(repo, "add", ".synodx/doc-governance-policy.json")
            _git(repo, "update-index", "--chmod=+x", ".synodx/doc-governance-policy.json")
            self.assertEqual(detect_pure_metric_sync_evidence(repo, ["README.md"], core_cf), {})
            self.assertFalse(verify_metric_sync_evidence_live(repo, ev_before))


if __name__ == "__main__":
    unittest.main()
