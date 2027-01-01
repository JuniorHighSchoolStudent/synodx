"""Tests for Slice 3A-0: plan-review stall escalation circuit breaker & frozen-threshold governance."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_plan_review_commands import (
    execute_plan_review_subcommand,
    register_plan_review_subcommand,
)
from synodx.interfaces.dashboard.session_plan_review_routes import (
    _resume_stalled_plan_review_route,
    _run_plan_review_route,
)
from synodx.interfaces.dashboard.session_route_common import SessionRouteError
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path,
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import (
    PlanCrossReviewEngineError,
    finalize_plan_review,
    freeze_plan_candidate,
    resume_stalled_plan_review,
    seal_r1_and_start_r2,
    start_blind_round1,
    submit_r1_review,
    submit_r2_cross_review,
    supersede_plan_review,
)
from synodx.policy.config.layered_config_manager import (
    GLOBAL_USER_CONFIG_SCHEMA,
    PROJECT_COOP_CONFIG_SCHEMA,
    apply_config_patch,
    default_project_config_path,
    load_effective_config,
)
from synodx.policy.plan_review.plan_review_stall import (
    evaluate_plan_review_stall,
    evaluate_plan_stall_blocked,
    resolve_plan_stall_rounds,
)
from synodx.storage.ledgers.store_plan_cross_review import load_plan_review_ledger

_BASE_COMMIT = "a" * 40
_GROUNDED_PLAN = (
    "# Architecture Plan\n\n"
    "## External Priors\n"
    "- community: OWASP LLM06:2025 https://genai.owasp.org/llmrisk/llm062025-excessive-agency/\n"
    "- openai: https://openai.github.io/openai-agents-python/running_agents/\n"
    "- google: https://ai.google.dev/gemini-api/docs/function-calling\n"
    "- anthropic: https://www.anthropic.com/research/building-effective-agents\n"
    "- deepseek: https://api-docs.deepseek.com/guides/tool_calls/\n"
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def _write_project_cfg(path: Path, *, max_stall: int = 3, mode: str = "on_disagreement") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": PROJECT_COOP_CONFIG_SCHEMA,
        "project_id": "stall-test",
        "plan_cross_review_mode": mode,
        "long_horizon_policy": {"max_review_stall_rounds": max_stall},
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _drive_changes_requested(
    ledger: Path, plan_id: str, *, supersedes: str | None = None,
    with_blocker: bool = False, max_stall: int | None = None,
    project_root: Path | None = None, project_config_path: Path | None = None,
    global_config_path: Path | None = None, ts: int = 1_700_000_000,
) -> dict:
    sha = hashlib.sha256(plan_id.encode("utf-8")).hexdigest()
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=sha, base_commit=_BASE_COMMIT,
        goal_digest=f"goal {plan_id}", acceptance_criteria=["ac-1"],
        required_seats=["REVIEW-1", "SUP-1"], tainted_families=["google-gemini"],
        cross_review_mode="on_disagreement", supersedes=supersedes, now_ts=ts,
        max_review_stall_rounds=max_stall, project_root=project_root,
        project_config_path=project_config_path, global_config_path=global_config_path,
    )
    start_blind_round1(ledger, plan_id=plan_id, now_ts=ts + 1)
    sev = "Blocker" if with_blocker else "Major"
    submit_r1_review(
        ledger, plan_id=plan_id, now_ts=ts + 2,
        submission={
            "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "codex:m1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
            "plan_sha256": sha, "verdict": "CHANGES_REQUESTED", "summary": "needs work",
            "findings": [{
                "finding_id": f"{plan_id}-F1", "severity": sev,
                "category": "architecture", "claim": "Fix boundary",
                "evidence": "plan section 4.1", "suggested_fix": "tighten invariant",
            }],
        },
    )
    submit_r1_review(
        ledger, plan_id=plan_id, now_ts=ts + 3,
        submission={
            "seat": "SUP-1", "origin_family": "xai", "actor_id": "grok:m1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
            "plan_sha256": sha, "verdict": "PASS", "summary": "ok", "findings": [],
        },
    )
    sealed = seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=ts + 4)
    if sealed["r2_triggered"]:
        bsha = sealed["r1_bundle_sha256"]
        submit_r2_cross_review(
            ledger, plan_id=plan_id, now_ts=ts + 5,
            submission={
                "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "codex:m1",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "plan_sha256": sha, "r1_bundle_sha256": bsha, "verdict": "CHANGES_REQUESTED",
                "summary": "still open", "cross_examinations": [], "new_findings": [],
            },
        )
        submit_r2_cross_review(
            ledger, plan_id=plan_id, now_ts=ts + 6,
            submission={
                "seat": "SUP-1", "origin_family": "xai", "actor_id": "grok:m1",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2,
                "plan_sha256": sha, "r1_bundle_sha256": bsha, "verdict": "PASS",
                "summary": "endorse", "cross_examinations": [{
                    "finding_ref": f"{plan_id}-F1", "stance": "endorse", "rationale": "agree",
                }], "new_findings": [],
            },
        )
    return finalize_plan_review(
        ledger, plan_id=plan_id, now_ts=ts + 7, max_review_stall_rounds=None,
        project_root=project_root, project_config_path=project_config_path,
        global_config_path=global_config_path,
    )


def _fake_quorum(repo: Path, *, cfg: Path | None = None, gcfg: Path | None = None) -> dict:
    eff = load_effective_config(repo, global_config_path=gcfg, project_config_path=cfg)["effective"]
    return {
        "effective": eff, "effective_cross_review_mode": "always", "policy_digest": None,
        "scope_binding_digest": None, "evidence_policy": {}, "executors": {},
        "formal_seats": [
            {"seat": "REVIEW-1", "pool": "codex", "model": "m1", "origin_family": "openai",
             "capability_tier": "tier_s1", "is_advisory": False},
            {"seat": "SUP-1", "pool": "grok", "model": "m2", "origin_family": "xai",
             "capability_tier": "tier_s1", "is_advisory": False},
        ],
        "advisory_seats": [],
    }


def _make_handler(repo: Path, cfg: dict, *, role: str = "owner", actor_id: str = "owner-1"):
    class _FakeHandler:
        def __init__(self):
            self.headers = {}
            self.client_address = ("127.0.0.1", 12345)
            self.server = SimpleNamespace(
                coop_state={"root": str(repo), "enable_device_pairing": True},
                state={"root": str(repo), "enable_device_pairing": True},
            )
            self._role = role
            self._actor_id = actor_id

        def _resolve_target(self, _selector):
            return repo, {"project_id": "stall-test"}, cfg, {}

    return _FakeHandler()


class PlanReviewStallCircuitBreakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.missing_global = self.base / "no-global.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ac1_frozen_threshold_binding_and_post_freeze_finalize_immutability(self) -> None:
        for threshold in (1, 3, 5):
            repo = self.base / f"repo-t{threshold}"
            _init_git_repo(repo)
            cfg_path = default_project_config_path(repo)
            _write_project_cfg(cfg_path, max_stall=threshold)
            ledger = default_plan_review_ledger_path(repo)
            rec = _drive_changes_requested(
                ledger, f"p-{threshold}-1", project_root=repo, global_config_path=self.missing_global,
            )
            loaded = load_plan_review_ledger(ledger)["plans"][f"p-{threshold}-1"]
            self.assertEqual(loaded["effective_max_review_stall_rounds"], threshold)
            ev = rec["stall_evaluation"]
            self.assertEqual(ev["max_review_stall_rounds"], threshold)
            self.assertEqual(ev["escalation_required"], threshold == 1)
            self.assertEqual(ev["zero_blocker_stall"], threshold == 1)
            self.assertEqual(ev["open_blocker_ids"], [])
            self.assertEqual(
                ev["stall_escalation_action"],
                "pause_for_owner_decision" if threshold == 1 else "continue",
            )
            if threshold == 1:
                resumed = resume_stalled_plan_review(
                    ledger, plan_id="p-1-1", actor_id="owner", reason="narrow scope",
                    project_root=repo, global_config_path=self.missing_global,
                )
                self.assertEqual(resumed["stall_evaluation"]["consecutive_stall_rounds"], 0)
                plans_after = load_plan_review_ledger(ledger)["plans"]
                self.assertEqual(plans_after["p-1-1"]["stall_evaluation"]["consecutive_stall_rounds"], 0)
                ev_after = evaluate_plan_review_stall(plans_after, "p-1-1", max_review_stall_rounds=1)
                self.assertEqual(ev_after["consecutive_stall_rounds"], 0)
                self.assertFalse(ev_after["escalation_required"])

        # Post-freeze config change MUST NOT mutate an in-flight plan's finalization threshold.
        repo_imm = self.base / "repo-immutable"
        _init_git_repo(repo_imm)
        cfg_imm = default_project_config_path(repo_imm)
        _write_project_cfg(cfg_imm, max_stall=3)
        ledger_imm = default_plan_review_ledger_path(repo_imm)
        sha = hashlib.sha256(b"imm").hexdigest()
        freeze_plan_candidate(
            ledger_imm, plan_id="p-imm", plan_sha256=sha, base_commit=_BASE_COMMIT,
            goal_digest="imm", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=["google-gemini"], project_root=repo_imm,
            global_config_path=self.missing_global,
        )
        start_blind_round1(ledger_imm, plan_id="p-imm")
        submit_r1_review(ledger_imm, plan_id="p-imm", submission={
            "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "c:1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": sha,
            "verdict": "CHANGES_REQUESTED", "summary": "m",
            "findings": [{
                "finding_id": "F1", "severity": "Major", "category": "arch", "claim": "c",
                "evidence": "plan section 4", "suggested_fix": "fix",
            }],
        })
        submit_r1_review(ledger_imm, plan_id="p-imm", submission={
            "seat": "SUP-1", "origin_family": "xai", "actor_id": "g:1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": sha,
            "verdict": "PASS", "summary": "ok", "findings": [],
        })
        sealed = seal_r1_and_start_r2(ledger_imm, plan_id="p-imm")
        if sealed["r2_triggered"]:
            bsha = sealed["r1_bundle_sha256"]
            submit_r2_cross_review(ledger_imm, plan_id="p-imm", submission={
                "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "c:1",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": sha,
                "r1_bundle_sha256": bsha, "verdict": "CHANGES_REQUESTED",
                "summary": "open", "cross_examinations": [], "new_findings": [],
            })
            submit_r2_cross_review(ledger_imm, plan_id="p-imm", submission={
                "seat": "SUP-1", "origin_family": "xai", "actor_id": "g:1",
                "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": sha,
                "r1_bundle_sha256": bsha, "verdict": "PASS", "summary": "ok",
                "cross_examinations": [{"finding_ref": "F1", "stance": "endorse", "rationale": "ok"}],
                "new_findings": [],
            })
        _write_project_cfg(cfg_imm, max_stall=1)
        fin = finalize_plan_review(
            ledger_imm, plan_id="p-imm", project_root=repo_imm, global_config_path=self.missing_global,
        )
        self.assertEqual(fin["stall_evaluation"]["max_review_stall_rounds"], 3)
        self.assertFalse(fin["stall_evaluation"]["escalation_required"])
        # Legacy plan without bound threshold falls back to live config.
        self.assertEqual(resolve_plan_stall_rounds({"plan_id": "legacy"}, config_rounds=2), 2)

    def test_ac1_legacy_git_repo_global_only_and_concurrent_config_lock(self) -> None:
        # 1. Legacy-only Git repo (coordination/project-config.json, no .git/synodx/project-config.json).
        legacy = self.base / "legacy-repo"
        _init_git_repo(legacy)
        _write_project_cfg(legacy / "coordination" / "project-config.json", max_stall=1)
        self.assertFalse(default_project_config_path(legacy).exists())
        leg_ledger = default_plan_review_ledger_path(legacy)
        res = _drive_changes_requested(leg_ledger, "leg-1", global_config_path=self.missing_global)
        self.assertTrue(res["stall_evaluation"]["escalation_required"])
        self.assertEqual(res["stall_evaluation"]["max_review_stall_rounds"], 1)

        # 2. Global-config-only binding (valid global config loads cleanly; invalid fails closed).
        gcfg = self.base / "global-only.json"
        gcfg.write_text(json.dumps({"schema": GLOBAL_USER_CONFIG_SCHEMA}), encoding="utf-8")
        g_ledger = self.base / "standalone" / "plan-cross-review-ledger.json"
        r1 = _drive_changes_requested(g_ledger, "g-1", global_config_path=gcfg)
        self.assertEqual(r1["stall_evaluation"]["max_review_stall_rounds"], 3)
        bad_gcfg = self.base / "bad-global.json"
        bad_gcfg.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(PlanCrossReviewEngineError) as bg_err:
            freeze_plan_candidate(
                g_ledger, plan_id="g-bad", plan_sha256="e" * 64, base_commit=_BASE_COMMIT,
                goal_digest="bad", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], global_config_path=bad_gcfg,
            )
        self.assertEqual(bg_err.exception.code, "plan_cross_review_mode_unverifiable")

        # 3. Barrier-synchronized concurrent apply_config_patch vs freeze_plan_candidate.
        race_repo = self.base / "race-repo"
        _init_git_repo(race_repo)
        _write_project_cfg(default_project_config_path(race_repo), max_stall=3)
        race_ledger = default_plan_review_ledger_path(race_repo)
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def _patcher() -> None:
            try:
                barrier.wait(timeout=5)
                apply_config_patch(
                    race_repo, {"long_horizon_policy": {"max_review_stall_rounds": 2}},
                    require_cas=False, global_config_path=self.missing_global,
                )
            except Exception as exc:
                errors.append(exc)

        def _freezer() -> None:
            try:
                barrier.wait(timeout=5)
                freeze_plan_candidate(
                    race_ledger, plan_id="race-p1", plan_sha256="b" * 64, base_commit=_BASE_COMMIT,
                    goal_digest="race", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
                    tainted_families=["google-gemini"], project_root=race_repo,
                    global_config_path=self.missing_global,
                )
            except Exception as exc:
                errors.append(exc)

        t1, t2 = threading.Thread(target=_patcher), threading.Thread(target=_freezer)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])
        bound = load_plan_review_ledger(race_ledger)["plans"]["race-p1"]["effective_max_review_stall_rounds"]
        self.assertIn(bound, (2, 3))

        # 4. Barrier-synchronized concurrent apply_config_patch vs direct supersede_plan_review.
        barrier2 = threading.Barrier(2)
        sup_errors: list[Exception] = []

        def _patcher2() -> None:
            try:
                barrier2.wait(timeout=5)
                apply_config_patch(
                    race_repo, {"long_horizon_policy": {"max_review_stall_rounds": 4}},
                    require_cas=False, global_config_path=self.missing_global,
                )
            except Exception as exc:
                sup_errors.append(exc)

        def _superseder() -> None:
            try:
                barrier2.wait(timeout=5)
                supersede_plan_review(
                    race_ledger, plan_id="race-p1", superseded_by="race-p2",
                    project_root=race_repo, global_config_path=self.missing_global,
                )
            except Exception as exc:
                sup_errors.append(exc)

        t3, t4 = threading.Thread(target=_patcher2), threading.Thread(target=_superseder)
        t3.start()
        t4.start()
        t3.join(timeout=10)
        t4.join(timeout=10)
        self.assertEqual(sup_errors, [])
        self.assertEqual(load_plan_review_ledger(race_ledger)["plans"]["race-p1"]["state"], "superseded")

    def test_ac2_circuit_breaker_zero_probes_latch_interrupted_head_and_drift(self) -> None:
        repo = self.base / "cb-repo"
        _init_git_repo(repo)
        cfg_path = default_project_config_path(repo)
        _write_project_cfg(cfg_path, max_stall=2)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "p1", project_root=repo, global_config_path=self.missing_global)
        fin2 = _drive_changes_requested(
            ledger, "p2", supersedes="p1", project_root=repo, global_config_path=self.missing_global,
        )
        self.assertTrue(fin2["stall_evaluation"]["escalation_required"])
        self.assertTrue(fin2["stall_evaluation"]["zero_blocker_stall"])
        before_bytes = ledger.read_bytes()

        # Freeze with supersedes blocked without mutating prior.
        with self.assertRaises(PlanCrossReviewEngineError) as f_err:
            freeze_plan_candidate(
                ledger, plan_id="p3", plan_sha256="c" * 64, base_commit=_BASE_COMMIT,
                goal_digest="p3", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], supersedes="p2",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(f_err.exception.code, "plan_review_stall_escalation_required")
        self.assertEqual(ledger.read_bytes(), before_bytes)

        # Direct supersede blocked.
        with self.assertRaises(PlanCrossReviewEngineError) as s_err:
            supersede_plan_review(
                ledger, plan_id="p2", superseded_by="p3",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(s_err.exception.code, "plan_review_stall_escalation_required")
        self.assertEqual(ledger.read_bytes(), before_bytes)

        # Automated runner preflight blocks with ZERO probes / ZERO auditors.
        alloc_calls = 0
        exec_calls = 0

        def _alloc_spy(*_a, **_kw):
            nonlocal alloc_calls
            alloc_calls += 1
            return _fake_quorum(repo, gcfg=self.missing_global)

        def _exec_spy(*_a, **_kw):
            nonlocal exec_calls
            exec_calls += 1
            return {}

        with mock.patch(
            "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum",
            side_effect=_alloc_spy,
        ):
            with self.assertRaises(PlanCrossReviewEngineError) as a_err:
                run_automated_plan_cross_review(
                    repo, author_family="google-gemini", plan_markdown=_GROUNDED_PLAN,
                    plan_id="p3", supersedes="p2", global_config_path=self.missing_global,
                    executor_runner=_exec_spy,
                )
        self.assertEqual(a_err.exception.code, "plan_review_stall_escalation_required")
        self.assertEqual(alloc_calls, 0)
        self.assertEqual(exec_calls, 0)
        self.assertEqual(ledger.read_bytes(), before_bytes)

        # Raising live config NEVER bypasses persisted stall latch.
        _write_project_cfg(cfg_path, max_stall=5)
        with self.assertRaises(PlanCrossReviewEngineError) as latch_err:
            supersede_plan_review(
                ledger, plan_id="p2", superseded_by="p3",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(latch_err.exception.code, "plan_review_stall_escalation_required")

        # Missing explicit project_config_path fails closed.
        with self.assertRaises(PlanCrossReviewEngineError) as miss_err:
            supersede_plan_review(
                ledger, plan_id="p2", superseded_by="p3", project_root=repo,
                project_config_path=repo / "missing-cfg.json", global_config_path=self.missing_global,
            )
        self.assertEqual(miss_err.exception.code, "plan_cross_review_mode_unverifiable")

    def test_ac2_owner_resume_duplicate_rejection_and_tightened_live_config(self) -> None:
        repo = self.base / "cb-resume-repo"
        _init_git_repo(repo)
        cfg_path = default_project_config_path(repo)
        _write_project_cfg(cfg_path, max_stall=2)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "p1", project_root=repo, global_config_path=self.missing_global)
        _drive_changes_requested(ledger, "p2", supersedes="p1", project_root=repo, global_config_path=self.missing_global)

        # Owner resume unblocks and rejects duplicate resume.
        resume_stalled_plan_review(
            ledger, plan_id="p2", actor_id="owner", reason="approved scope split",
            project_root=repo, global_config_path=self.missing_global,
        )
        with self.assertRaises(PlanCrossReviewEngineError) as dup_err:
            resume_stalled_plan_review(
                ledger, plan_id="p2", actor_id="owner", reason="again",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(dup_err.exception.code, "plan_stall_already_resumed")

        # Tightened live config blocks non-latched plan AND makes it owner-resumable.
        _write_project_cfg(cfg_path, max_stall=5)
        _drive_changes_requested(ledger, "p3", supersedes="p2", project_root=repo, global_config_path=self.missing_global)
        with self.assertRaises(PlanCrossReviewEngineError) as ns_err:
            resume_stalled_plan_review(
                ledger, plan_id="p3", actor_id="owner", reason="not stalled yet",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(ns_err.exception.code, "plan_not_stalled")
        _write_project_cfg(cfg_path, max_stall=1)
        gate_tight = evaluate_plan_stall_blocked(load_plan_review_ledger(ledger)["plans"], "p3", live_rounds=1)
        self.assertTrue(gate_tight["blocked"])
        resume_stalled_plan_review(
            ledger, plan_id="p3", actor_id="owner", reason="tightened stall resumed",
            project_root=repo, global_config_path=self.missing_global,
        )

    def test_ac2_interrupted_head_lineage_and_preflight_freeze_drift(self) -> None:
        repo = self.base / "int-repo"
        _init_git_repo(repo)
        cfg_path = default_project_config_path(repo)
        _write_project_cfg(cfg_path, max_stall=2)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "i1", project_root=repo, global_config_path=self.missing_global)
        # Freeze i2 and leave it unfinished (interrupted head).
        freeze_plan_candidate(
            ledger, plan_id="i2", plan_sha256="d" * 64, base_commit=_BASE_COMMIT,
            goal_digest="i2", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=["google-gemini"], supersedes="i1",
            project_root=repo, global_config_path=self.missing_global,
        )
        # Cannot resume an unfinished plan.
        with self.assertRaises(PlanCrossReviewEngineError) as nr_err:
            resume_stalled_plan_review(
                ledger, plan_id="i2", actor_id="owner", reason="wrong state",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(nr_err.exception.code, "plan_not_resumable")
        # Replacing interrupted head i2 is allowed, and i3 preserves ancestor i1's count -> stalls at 2/2!
        fin3 = _drive_changes_requested(
            ledger, "i3", supersedes="i2", project_root=repo, global_config_path=self.missing_global,
        )
        self.assertEqual(fin3["stall_evaluation"]["consecutive_stall_rounds"], 2)
        self.assertTrue(fin3["stall_evaluation"]["escalation_required"])

        # Preflight -> freeze config drift fails closed with plan_policy_digest_drift.
        drift_repo = self.base / "drift-repo"
        _init_git_repo(drift_repo)
        drift_cfg = default_project_config_path(drift_repo)
        _write_project_cfg(drift_cfg, max_stall=3)
        drift_ledger = default_plan_review_ledger_path(drift_repo)
        _drive_changes_requested(drift_ledger, "d1", project_root=drift_repo, global_config_path=self.missing_global)

        def _mutating_alloc(*_a, **_kw):
            _write_project_cfg(drift_cfg, max_stall=1)
            return _fake_quorum(drift_repo, gcfg=self.missing_global)

        with mock.patch(
            "synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum",
            side_effect=_mutating_alloc,
        ):
            with self.assertRaises(PlanCrossReviewEngineError) as d_err:
                run_automated_plan_cross_review(
                    drift_repo, author_family="google-gemini", plan_markdown=_GROUNDED_PLAN,
                    plan_id="d2", supersedes="d1", global_config_path=self.missing_global,
                )
        self.assertEqual(d_err.exception.code, "plan_policy_digest_drift")

    def test_ac3_dashboard_routes_auth_validation_and_legacy_config(self) -> None:
        repo = self.base / "dash-repo"
        _init_git_repo(repo)
        _write_project_cfg(repo / "coordination" / "project-config.json", max_stall=1)
        auto_absent_default = default_project_config_path(repo)
        self.assertFalse(auto_absent_default.exists())
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "dr1", global_config_path=self.missing_global)
        before_bytes = ledger.read_bytes()
        cfg = {"global_config_path": self.missing_global, "project_config_path": auto_absent_default}

        def _fake_actor(handler, _required_role):
            return {"actor_id": handler._actor_id, "role": handler._role}

        # 1. _run_plan_review_route: stalled supersedes blocked with 0 probes/auditors & byte-identical ledger.
        alloc_spy = mock.MagicMock(return_value=_fake_quorum(repo, gcfg=self.missing_global))
        with mock.patch("synodx.interfaces.dashboard.session_route_common.resolve_actor", side_effect=_fake_actor), \
                mock.patch("synodx.interfaces.dashboard.session_plan_review_routes.publish_cursor"), \
                mock.patch("synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum", alloc_spy):
            h_op = _make_handler(repo, cfg, role="operator", actor_id="op-1")
            with self.assertRaises(SessionRouteError) as stall_err:
                _run_plan_review_route(h_op, {
                    "author_family": "google-gemini", "plan_markdown": _GROUNDED_PLAN,
                    "plan_id": "dr2", "supersedes": "dr1",
                }, {})
            self.assertEqual(stall_err.exception.code, "plan_review_stall_escalation_required")
            self.assertEqual(alloc_spy.call_count, 0)
            self.assertEqual(ledger.read_bytes(), before_bytes)

            # supersedes: null -> HTTP 400 invalid_supersedes.
            with self.assertRaises(SessionRouteError) as null_sup:
                _run_plan_review_route(h_op, {
                    "author_family": "google-gemini", "plan_markdown": _GROUNDED_PLAN, "supersedes": None,
                }, {})
            self.assertEqual(null_sup.exception.code, "invalid_supersedes")
            self.assertEqual(null_sup.exception.status_code, 400)
            self.assertEqual(alloc_spy.call_count, 0)

            # 2. _resume_stalled_plan_review_route: real _require_owner rejects operator (403).
            with self.assertRaises(SessionRouteError) as auth_err:
                _resume_stalled_plan_review_route(h_op, {"plan_id": "dr1", "reason": "try"}, {})
            self.assertEqual(auth_err.exception.code, "owner_required")
            self.assertEqual(auth_err.exception.status_code, 403)

            # Owner with ledger_path: null or out-of-root -> HTTP 400 invalid_ledger_path.
            h_own = _make_handler(repo, cfg, role="owner", actor_id="owner-1")
            for bad_lp in (None, "", "../outside.json", str(self.base / "other.json")):
                with self.assertRaises(SessionRouteError) as lp_err:
                    _resume_stalled_plan_review_route(
                        h_own, {"plan_id": "dr1", "reason": "ok", "ledger_path": bad_lp}, {},
                    )
                self.assertEqual(lp_err.exception.code, "invalid_ledger_path")
                self.assertEqual(lp_err.exception.status_code, 400)

            # Missing explicit custom project_config_path fails closed.
            h_bad_cfg = _make_handler(
                repo, {"global_config_path": self.missing_global, "project_config_path": repo / "custom-missing.json"},
                role="owner", actor_id="owner-1",
            )
            with self.assertRaises(SessionRouteError) as cfg_err:
                _resume_stalled_plan_review_route(h_bad_cfg, {"plan_id": "dr1", "reason": "ok"}, {})
            self.assertEqual(cfg_err.exception.code, "plan_cross_review_mode_unverifiable")
            self.assertEqual(cfg_err.exception.status_code, 400)

            # Legacy-only Git repo with auto-populated absent default config SUCCEEDS for owner!
            resumed = _resume_stalled_plan_review_route(h_own, {"plan_id": "dr1", "reason": "split slice"}, {})
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["plan_id"], "dr1")

            # Omitted supersedes -> independent plan succeeds through _run_plan_review_route!
            def _pass_exec(_runnable, _prompt, _root, **_kw):
                return {"ok": True, "exit_code": 0, "reply_text": json.dumps({
                    "verdict": "PASS", "summary": "ok", "findings": [], "cross_examinations": [], "new_findings": [],
                }), "duration_ms": 5}

            with mock.patch(
                "synodx.orchestration.plan_review.automated_plan_review_runner.execute_readonly_plan_seat",
                side_effect=lambda *a, **kw: _pass_exec(None, "", repo),
            ):
                fresh = _run_plan_review_route(h_op, {
                    "review_metadata": {"kind": "architecture_change"},
                    "author_family": "google-gemini", "plan_markdown": _GROUNDED_PLAN, "plan_id": "dr-fresh",
                }, {})
            self.assertTrue(fresh["approved"])

    def test_ac3_resume_route_rejects_linked_worktree_external_ledger_path(self) -> None:
        main_repo = self.base / "wt-main"
        _init_git_repo(main_repo)
        wt = self.base / "wt-linked"
        _git(main_repo, "worktree", "add", "-b", "wt-branch", str(wt))
        _write_project_cfg(default_project_config_path(wt), max_stall=1)
        ext_ledger = default_plan_review_ledger_path(wt)
        _drive_changes_requested(ext_ledger, "wt1", project_root=wt, global_config_path=self.missing_global)
        h_own = _make_handler(wt, {"global_config_path": self.missing_global}, role="owner", actor_id="owner-1")
        with mock.patch("synodx.interfaces.dashboard.session_route_common.resolve_actor",
                        return_value={"actor_id": "owner-1", "role": "owner"}):
            with self.assertRaises(SessionRouteError) as wt_err:
                _resume_stalled_plan_review_route(
                    h_own, {"plan_id": "wt1", "reason": "ok", "ledger_path": str(ext_ledger)}, {},
                )
        self.assertEqual(wt_err.exception.code, "invalid_ledger_path")
        self.assertEqual(wt_err.exception.status_code, 400)

    def test_ac4_cli_output_collision_with_explicit_default_and_sibling_ledger(self) -> None:
        repo = self.base / "cli-repo"
        _init_git_repo(repo)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "c1", project_root=repo, global_config_path=self.missing_global)
        before_bytes = ledger.read_bytes()
        parser = argparse.ArgumentParser()
        register_plan_review_subcommand(parser.add_subparsers(dest="command", required=True))

        # 1. Explicit --ledger collision on status.
        buf1 = io.StringIO()
        args1 = parser.parse_args(["plan-review", "status", "--ledger", str(ledger), "--plan-id", "c1", "--output", str(ledger)])
        with contextlib.redirect_stdout(buf1):
            rc1 = execute_plan_review_subcommand(args1)
        self.assertEqual(rc1, 1)
        self.assertEqual(json.loads(buf1.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(ledger.read_bytes(), before_bytes)

        # 2. Project default ledger collision on run.
        buf2 = io.StringIO()
        args2 = parser.parse_args([
            "plan-review", "run", "--project", str(repo), "--author-family", "google-gemini",
            "--plan-markdown", _GROUNDED_PLAN, "--output", str(ledger),
        ])
        with contextlib.redirect_stdout(buf2):
            rc2 = execute_plan_review_subcommand(args2)
        self.assertEqual(rc2, 1)
        self.assertEqual(json.loads(buf2.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(ledger.read_bytes(), before_bytes)

        # 3. check-gate --receipt implicit sibling ledger collision.
        sibling_dir = self.base / "sibling-gate"
        sibling_dir.mkdir(parents=True, exist_ok=True)
        sib_ledger = sibling_dir / "plan-cross-review-ledger.json"
        sib_ledger.write_bytes(before_bytes)
        sib_receipt = sibling_dir / "plan-approval-receipt.json"
        sib_receipt.write_text("{}", encoding="utf-8")
        buf3 = io.StringIO()
        args3 = parser.parse_args([
            "plan-review", "check-gate", "--receipt", str(sib_receipt), "--output", str(sib_ledger),
        ])
        with contextlib.redirect_stdout(buf3):
            rc3 = execute_plan_review_subcommand(args3)
        self.assertEqual(rc3, 1)
        self.assertEqual(json.loads(buf3.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(sib_ledger.read_bytes(), before_bytes)

        # 4. Cross-directory run: relative --ledger (resolved against --project) vs absolute --output.
        rel_ledger = repo / ".synodx" / "custom-ledger.json"
        rel_ledger.parent.mkdir(parents=True, exist_ok=True)
        rel_ledger.write_bytes(before_bytes)
        alloc_spy = mock.MagicMock()
        buf4 = io.StringIO()
        args4 = parser.parse_args([
            "plan-review", "run", "--project", str(repo), "--author-family", "google-gemini",
            "--plan-markdown", _GROUNDED_PLAN, "--ledger", ".synodx/custom-ledger.json",
            "--output", str(rel_ledger.resolve()),
        ])
        with mock.patch("synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum", alloc_spy), \
                contextlib.redirect_stdout(buf4):
            rc4 = execute_plan_review_subcommand(args4)
        self.assertEqual(rc4, 1)
        self.assertEqual(json.loads(buf4.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(alloc_spy.call_count, 0)
        self.assertEqual(rel_ledger.read_bytes(), before_bytes)

        # 5. check-gate omitting --project with receipt under .git/synodx/plan-reviews/<id>/.
        nested_rcpt = ledger.parent / "plan-reviews" / "c1" / "plan-approval-receipt.json"
        nested_rcpt.parent.mkdir(parents=True, exist_ok=True)
        nested_rcpt.write_text("{}", encoding="utf-8")
        buf5 = io.StringIO()
        args5 = parser.parse_args([
            "plan-review", "check-gate", "--receipt", str(nested_rcpt), "--output", str(ledger),
        ])
        with contextlib.redirect_stdout(buf5):
            rc5 = execute_plan_review_subcommand(args5)
        self.assertEqual(rc5, 1)
        self.assertEqual(json.loads(buf5.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(ledger.read_bytes(), before_bytes)

    def test_ac4_cli_custom_ledger_protects_project_default_ledger(self) -> None:
        repo = self.base / "cli-cross-ledger"
        _init_git_repo(repo)
        default_ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(default_ledger, "def1", project_root=repo, global_config_path=self.missing_global)
        custom_ledger = repo / ".synodx" / "alt-ledger.json"
        _drive_changes_requested(custom_ledger, "alt1", project_root=repo, global_config_path=self.missing_global)
        def_before = default_ledger.read_bytes()
        alt_before = custom_ledger.read_bytes()
        parser = argparse.ArgumentParser()
        register_plan_review_subcommand(parser.add_subparsers(dest="command", required=True))
        spec_file = self.base / "freeze-spec.json"
        spec_file.write_text(json.dumps({"plan_id": "x"}), encoding="utf-8")

        # Covers both success-path (status alt1) and error-path (status missing, freeze, finalize, check-gate).
        cases = [
            ["plan-review", "status", "--ledger", str(custom_ledger), "--plan-id", "alt1", "--output", str(default_ledger)],
            ["plan-review", "status", "--ledger", str(custom_ledger), "--plan-id", "missing", "--output", str(default_ledger)],
            ["plan-review", "freeze", "--ledger", str(custom_ledger), "--spec", str(spec_file), "--output", str(default_ledger)],
            ["plan-review", "finalize", "--ledger", str(custom_ledger), "--plan-id", "alt1", "--output", str(default_ledger)],
            ["plan-review", "check-gate", "--ledger", str(custom_ledger), "--plan-id", "alt1", "--output", str(default_ledger)],
        ]
        for argv in cases:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = execute_plan_review_subcommand(parser.parse_args(argv))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["code"], "output_path_collides_with_ledger")
            self.assertEqual(default_ledger.read_bytes(), def_before)
            self.assertEqual(custom_ledger.read_bytes(), alt_before)

    def test_ac2_explicit_threshold_preserved_across_unconfigured_contexts(self) -> None:
        # Three unconfigured contexts: no config context, project_root only (no cfg file), missing global_config_path.
        unconf_repo = self.base / "unconf-proj-only"
        _init_git_repo(unconf_repo)
        contexts = [
            ("bare", self.base / "bare-ctx" / "ledger.json", None, None),
            ("proj_only", default_plan_review_ledger_path(unconf_repo), unconf_repo, None),
            ("missing_global", self.base / "mg-ctx" / "ledger.json", None, self.missing_global),
        ]
        for label, led, proj, gcfg in contexts:
            fin = _drive_changes_requested(
                led, f"exp-{label}", max_stall=1, project_root=proj, global_config_path=gcfg,
            )
            loaded = load_plan_review_ledger(led)["plans"][f"exp-{label}"]
            self.assertEqual(loaded["effective_max_review_stall_rounds"], 1, label)
            self.assertTrue(fin["stall_evaluation"]["escalation_required"], label)
            with self.assertRaises(PlanCrossReviewEngineError) as sup_err:
                supersede_plan_review(
                    led, plan_id=f"exp-{label}", superseded_by=f"exp-{label}-2",
                    project_root=proj, global_config_path=gcfg,
                )
            self.assertEqual(sup_err.exception.code, "plan_review_stall_escalation_required", label)

        # Successor explicit threshold=1 only binds successor; parent bound at 3 stays consistent across freeze/resume.
        cons_led = self.base / "cons-ctx" / "ledger.json"
        _drive_changes_requested(cons_led, "parent-3", max_stall=3, global_config_path=self.missing_global)
        frozen_child = freeze_plan_candidate(
            cons_led, plan_id="child-1", plan_sha256="f" * 64, base_commit=_BASE_COMMIT,
            goal_digest="child", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=["google-gemini"], supersedes="parent-3", max_review_stall_rounds=1,
            global_config_path=self.missing_global,
        )
        self.assertEqual(frozen_child["effective_max_review_stall_rounds"], 1)

        # Partial long_horizon_policy (mode only, no max_review_stall_rounds) preserves explicit threshold=1.
        partial_repo = self.base / "partial-lhp-repo"
        _init_git_repo(partial_repo)
        p_cfg = default_project_config_path(partial_repo)
        p_cfg.parent.mkdir(parents=True, exist_ok=True)
        p_cfg.write_text(json.dumps({
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "project_id": "partial",
            "long_horizon_policy": {"mode": "goal"},
        }), encoding="utf-8")
        p_led = default_plan_review_ledger_path(partial_repo)
        p_fin = _drive_changes_requested(
            p_led, "part-1", max_stall=1, project_root=partial_repo, global_config_path=self.missing_global,
        )
        self.assertEqual(load_plan_review_ledger(p_led)["plans"]["part-1"]["effective_max_review_stall_rounds"], 1)
        self.assertTrue(p_fin["stall_evaluation"]["escalation_required"])

        # Post-freeze corrupt live config MUST NOT block finalize_plan_review for an already-frozen plan.
    def test_ac2_post_freeze_corrupt_config_does_not_block_finalize(self) -> None:
        corrupt_repo = self.base / "corrupt-after-freeze"
        _init_git_repo(corrupt_repo)
        c_cfg = default_project_config_path(corrupt_repo)
        _write_project_cfg(c_cfg, max_stall=1)
        c_led = default_plan_review_ledger_path(corrupt_repo)
        c_sha = hashlib.sha256(b"corrupt-imm").hexdigest()
        freeze_plan_candidate(
            c_led, plan_id="c-imm", plan_sha256=c_sha, base_commit=_BASE_COMMIT,
            goal_digest="c", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
            tainted_families=["google-gemini"], project_root=corrupt_repo,
            global_config_path=self.missing_global,
        )
        start_blind_round1(c_led, plan_id="c-imm")
        submit_r1_review(c_led, plan_id="c-imm", submission={
            "seat": "REVIEW-1", "origin_family": "openai", "actor_id": "c:1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": c_sha,
            "verdict": "PASS", "summary": "ok", "findings": [],
        })
        submit_r1_review(c_led, plan_id="c-imm", submission={
            "seat": "SUP-1", "origin_family": "xai", "actor_id": "g:1",
            "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "plan_sha256": c_sha,
            "verdict": "PASS", "summary": "ok", "findings": [],
        })
        seal_r1_and_start_r2(c_led, plan_id="c-imm")
        c_cfg.write_text(json.dumps({
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "long_horizon_policy": {"mode": "INVALID_MODE"},
        }), encoding="utf-8")
        c_fin = finalize_plan_review(c_led, plan_id="c-imm", project_root=corrupt_repo, global_config_path=self.missing_global)
        self.assertEqual(c_fin["state"], "approved")
        self.assertEqual(c_fin["stall_evaluation"]["max_review_stall_rounds"], 1)

    def test_ac2_config_reset_from_5_to_default_3_tightens_gate_and_enables_resume(self) -> None:
        repo = self.base / "reset-5-to-default3"
        _init_git_repo(repo)
        _write_project_cfg(default_project_config_path(repo), max_stall=5)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "r1", project_root=repo, global_config_path=self.missing_global)
        _drive_changes_requested(ledger, "r2", supersedes="r1", project_root=repo, global_config_path=self.missing_global)
        fin3 = _drive_changes_requested(ledger, "r3", supersedes="r2", project_root=repo, global_config_path=self.missing_global)
        self.assertFalse(fin3["stall_evaluation"]["escalation_required"])
        # Delete project override -> effective reverts to system default 3 -> min(5, 3) = 3!
        apply_config_patch(
            repo, {"long_horizon_policy": {"max_review_stall_rounds": None}},
            require_cas=False, global_config_path=self.missing_global,
        )
        before_bytes = ledger.read_bytes()
        alloc_spy = mock.MagicMock()
        with mock.patch("synodx.orchestration.plan_review.automated_plan_review_runner.allocate_plan_review_quorum", alloc_spy):
            with self.assertRaises(PlanCrossReviewEngineError) as auto_err:
                run_automated_plan_cross_review(
                    repo, author_family="google-gemini", plan_markdown=_GROUNDED_PLAN,
                    plan_id="r4", supersedes="r3", global_config_path=self.missing_global,
                )
        self.assertEqual(auto_err.exception.code, "plan_review_stall_escalation_required")
        self.assertEqual(alloc_spy.call_count, 0)
        with self.assertRaises(PlanCrossReviewEngineError) as frz_err:
            freeze_plan_candidate(
                ledger, plan_id="r4", plan_sha256="a" * 64, base_commit=_BASE_COMMIT,
                goal_digest="r4", acceptance_criteria=["a"], required_seats=["REVIEW-1", "SUP-1"],
                tainted_families=["google-gemini"], supersedes="r3",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(frz_err.exception.code, "plan_review_stall_escalation_required")
        with self.assertRaises(PlanCrossReviewEngineError) as sup_err:
            supersede_plan_review(
                ledger, plan_id="r3", superseded_by="r4",
                project_root=repo, global_config_path=self.missing_global,
            )
        self.assertEqual(sup_err.exception.code, "plan_review_stall_escalation_required")
        self.assertEqual(ledger.read_bytes(), before_bytes)
        resumed = resume_stalled_plan_review(
            ledger, plan_id="r3", actor_id="owner", reason="re-scoped after revert to default 3",
            project_root=repo, global_config_path=self.missing_global,
        )
        self.assertEqual(resumed["stall_evaluation"]["consecutive_stall_rounds"], 0)

    def test_ac2_deleting_project_config_file_still_blocks_cli_and_supersede(self) -> None:
        repo = self.base / "del-cfg-repo"
        _init_git_repo(repo)
        cfg_path = default_project_config_path(repo)
        _write_project_cfg(cfg_path, max_stall=5)
        ledger = default_plan_review_ledger_path(repo)
        _drive_changes_requested(ledger, "d1", project_root=repo, global_config_path=self.missing_global)
        _drive_changes_requested(ledger, "d2", supersedes="d1", project_root=repo, global_config_path=self.missing_global)
        _drive_changes_requested(ledger, "d3", supersedes="d2", project_root=repo, global_config_path=self.missing_global)
        cfg_path.unlink()
        before_bytes = ledger.read_bytes()
        # Direct supersede WITHOUT explicit project_root must still discover git root -> default 3 -> block!
        with self.assertRaises(PlanCrossReviewEngineError) as sup_err:
            supersede_plan_review(ledger, plan_id="d3", superseded_by="d4", global_config_path=self.missing_global)
        self.assertEqual(sup_err.exception.code, "plan_review_stall_escalation_required")
        # CLI freeze WITHOUT --project must also block and leave ledger byte-identical!
        spec = self.base / "d4-spec.json"
        spec.write_text(json.dumps({
            "plan_id": "d4", "plan_sha256": "a" * 64, "base_commit": _BASE_COMMIT,
            "goal_digest": "d4", "acceptance_criteria": ["a"],
            "required_seats": ["REVIEW-1", "SUP-1"], "tainted_families": ["google-gemini"],
            "supersedes": "d3",
        }), encoding="utf-8")
        parser = argparse.ArgumentParser()
        register_plan_review_subcommand(parser.add_subparsers(dest="command", required=True))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = execute_plan_review_subcommand(parser.parse_args(["plan-review", "freeze", "--ledger", str(ledger), "--spec", str(spec)]))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(buf.getvalue())["code"], "plan_review_stall_escalation_required")
        self.assertEqual(ledger.read_bytes(), before_bytes)
        resumed = resume_stalled_plan_review(
            ledger, plan_id="d3", actor_id="owner", reason="resumed after config deleted",
            global_config_path=self.missing_global,
        )
        self.assertEqual(resumed["stall_evaluation"]["consecutive_stall_rounds"], 0)

    def test_ac4_standalone_non_git_dir_protects_default_ledger_layout(self) -> None:
        standalone = self.base / "non-git-standalone"
        synodx_dir = standalone / ".synodx"
        synodx_dir.mkdir(parents=True, exist_ok=True)
        default_led = synodx_dir / "plan-cross-review-ledger.json"
        alt_led = synodx_dir / "alt.json"
        _drive_changes_requested(default_led, "def1", global_config_path=self.missing_global)
        _drive_changes_requested(alt_led, "alt1", global_config_path=self.missing_global)
        def_before, alt_before = default_led.read_bytes(), alt_led.read_bytes()
        parser = argparse.ArgumentParser()
        register_plan_review_subcommand(parser.add_subparsers(dest="command", required=True))
        for pid in ("alt1", "missing"):
            buf = io.StringIO()
            argv = ["plan-review", "status", "--ledger", str(alt_led), "--plan-id", pid, "--output", str(default_led)]
            with contextlib.redirect_stdout(buf):
                rc = execute_plan_review_subcommand(parser.parse_args(argv))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["code"], "output_path_collides_with_ledger")
            self.assertEqual(default_led.read_bytes(), def_before)
            self.assertEqual(alt_led.read_bytes(), alt_before)

        # Lexical symlink-like receipt path pointing elsewhere still protects lexical sibling ledger.
        build_dir = self.base / "build-sib"
        archive_dir = self.base / "archive-sib"
        build_dir.mkdir(parents=True, exist_ok=True)
        archive_dir.mkdir(parents=True, exist_ok=True)
        build_led = build_dir / "plan-cross-review-ledger.json"
        build_led.write_bytes(def_before)
        arch_rcpt = archive_dir / "receipt.json"
        arch_rcpt.write_text("{}", encoding="utf-8")
        link_rcpt = build_dir / "latest.json"
        orig_resolve = Path.resolve

        def _sim_resolve(self_path: Path, strict: bool = False) -> Path:
            if str(self_path) == str(link_rcpt):
                return orig_resolve(arch_rcpt, strict=strict)
            return orig_resolve(self_path, strict=strict)

        buf_sym = io.StringIO()
        argv_sym = ["plan-review", "check-gate", "--receipt", str(link_rcpt), "--output", str(build_led)]
        with mock.patch.object(Path, "resolve", _sim_resolve), contextlib.redirect_stdout(buf_sym):
            rc_sym = execute_plan_review_subcommand(parser.parse_args(argv_sym))
        self.assertEqual(rc_sym, 1)
        self.assertEqual(json.loads(buf_sym.getvalue())["code"], "output_path_collides_with_ledger")
        self.assertEqual(build_led.read_bytes(), def_before)


if __name__ == "__main__":
    unittest.main()
