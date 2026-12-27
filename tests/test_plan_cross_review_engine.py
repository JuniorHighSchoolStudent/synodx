"""Unit tests for Layer 4 plan cross-review engine and optional dispatch gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.governance.dispatch_governance_gate import REQUIRED_AUDIT_ROLES, verify_dispatch_governance
from synodx.orchestration.dispatch.dispatch_prompt import compose_prompt, prompt_record
from synodx.orchestration.plan_review.plan_cross_review_engine import PlanCrossReviewEngineError, check_plan_approval_gate, finalize_plan_review, freeze_plan_candidate, get_visible_plan_review, register_r2_replacement_seat, seal_r1_and_start_r2, start_blind_round1, submit_r1_review, submit_r2_cross_review, supersede_plan_review
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_plan_cross_review import load_plan_approval_receipt, load_plan_review_ledger, mutate_plan_review_ledger
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

PLAN_SHA = "a" * 64
ALT_PLAN_SHA = "c" * 64
BASE_COMMIT = "b" * 40
ALT_BASE_COMMIT = "d" * 40
GOAL_DIGEST = "goal-digest-1"


def _finding(finding_id: str, severity: str = "Blocker") -> dict:
    return {
        "finding_id": finding_id,
        "severity": severity,
        "category": "correctness",
        "claim": f"Claim for {finding_id}",
        "evidence": f"Evidence for {finding_id}",
        "suggested_fix": f"Fix for {finding_id}",
    }


def _r1_sub(
    seat: str,
    family: str,
    verdict: str = "PASS",
    findings: list[dict] | None = None,
    plan_sha256: str = PLAN_SHA,
) -> dict:
    return {
        "seat": seat,
        "origin_family": family,
        "actor_id": f"actor-{seat.lower()}",
        "capability_tier": "tier_s1",
        "plan_sha256": plan_sha256,
        "verdict": verdict,
        "findings": findings or [],
    }


def _r2_sub(
    seat: str,
    family: str,
    bundle_sha: str,
    verdict: str = "PASS",
    cross_examinations: list[dict] | None = None,
    plan_sha256: str = PLAN_SHA,
    **extra: object,
) -> dict:
    payload = {
        "seat": seat,
        "origin_family": family,
        "capability_tier": "tier_s1",
        "plan_sha256": plan_sha256,
        "r1_bundle_sha256": bundle_sha,
        "verdict": verdict,
        "cross_examinations": cross_examinations or [],
        "new_findings": [],
    }
    payload.update(extra)
    return payload


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo_root: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _init_fixture_repo(root: Path) -> tuple[Path, Path, str, str, bytes]:
    repo = root / "repo"
    req = root / "request"
    repo.mkdir()
    req.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.invalid")
    (repo / "README.md").write_bytes(b"base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base commit")
    base_commit = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
    pkg = repo / "synodx" / "interfaces" / "governance"
    pkg.mkdir(parents=True, exist_ok=True)
    sample = pkg / "sample.py"
    sample.write_bytes(b"VALUE = 1\n")
    _git(repo, "add", "synodx/interfaces/governance/sample.py")
    _git(repo, "commit", "-m", "add sample")
    head_commit = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
    blob_bytes = _git(repo, "cat-file", "blob", f"{head_commit}:synodx/interfaces/governance/sample.py")
    return repo, req, base_commit, head_commit, blob_bytes


def _dispatch_audit_seats() -> list[dict]:
    return [
        {
            "role": role,
            "pool": f"pool-{idx}",
            "model": f"model-{idx}",
            "profile_id": encode_model_key(f"pool-{idx}", f"model-{idx}"),
            "origin_family": f"family-{idx}",
            "tier": "tier_s1",
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True,
            "available": True,
            "quota_exhausted": False,
            "expires_at": 10000,
        }
        for idx, role in enumerate(REQUIRED_AUDIT_ROLES)
    ]


def _dispatch_receipt(
    task_bytes: bytes,
    out_bytes: bytes,
    exec_profile: str,
    audit_seats: list[dict],
) -> dict:
    return {
        "schema": "dispatch-receipt/1",
        "status": "dispatched",
        "recorded_at": 1000,
        "author_families": ["family-exec"],
        "execution": {
            "exit_code": 0,
            "semantic_state": "ok",
            "ran_seat_role": "EXEC-1",
        },
        "output": {
            "file": "output.txt",
            "sha256": _sha256(out_bytes),
            "bytes": len(out_bytes),
        },
        "prompt": {
            "task_file": "task.md",
            "sha256": _sha256(task_bytes),
            "bytes": len(task_bytes),
        },
        "seats": {
            "execution": [
                {
                    "role": "EXEC-1",
                    "pool": "pool-exec",
                    "model": "model-exec",
                    "profile_id": exec_profile,
                    "origin_family": "family-exec",
                }
            ],
            "audit": audit_seats,
        },
    }


def _write_dispatch_request(
    req: Path,
    base_commit: str,
    head_commit: str,
    blob_bytes: bytes,
) -> None:
    task_bytes = b"## Exclusive Write Set\n- `synodx/interfaces/governance/sample.py`\n"
    out_bytes = f"committed {head_commit}\n".encode("utf-8")
    (req / "task.md").write_bytes(task_bytes)
    (req / "output.txt").write_bytes(out_bytes)
    exec_profile = encode_model_key("pool-exec", "model-exec")
    receipt = _dispatch_receipt(
        task_bytes, out_bytes, exec_profile, _dispatch_audit_seats())
    (req / "dispatch-receipt.json").write_bytes(json.dumps(receipt).encode("utf-8"))
    manifest = {
        "schema": "dispatch-governance-manifest/1",
        "base_commit": base_commit,
        "code_anchor_commit": head_commit,
        "exec_profile": exec_profile,
        "commits": [
            {
                "commit": head_commit,
                "work_package": "WP-A2-TEST",
                "receipt_path": "dispatch-receipt.json",
                "output_path": "output.txt",
                "task_file": "task.md",
                "allowed_paths": ["synodx/interfaces/governance/sample.py"],
                "files": [
                    {
                        "status": "A",
                        "path": "synodx/interfaces/governance/sample.py",
                        "blob_sha256": _sha256(blob_bytes),
                    }
                ],
            }
        ],
    }
    (req / "dispatch-manifest.json").write_bytes(json.dumps(manifest).encode("utf-8"))


def _setup_dispatch_fixture(root: Path) -> tuple[Path, Path, str, str]:
    repo, req, base_commit, head_commit, blob_bytes = _init_fixture_repo(root)
    _write_dispatch_request(req, base_commit, head_commit, blob_bytes)
    return repo, req, base_commit, head_commit


def _inline_materials_fixture(root: Path) -> tuple[Path, Path, str, str]:
    repo, req = root / "repo", root / "request"
    repo.mkdir()
    req.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.invalid")
    (repo / "synodx" / "interfaces" / "governance").mkdir(parents=True, exist_ok=True)
    (repo / "synodx" / "interfaces" / "governance" / "sample.py").write_bytes(b"VALUE = 1\n")
    (repo / "notes.md").write_bytes(b"material v1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_commit = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
    task_bytes = b"## Exclusive Write Set\n- `synodx/interfaces/governance/sample.py`\n"
    previous = Path.cwd()
    try:
        os.chdir(repo)
        composed, materials = compose_prompt(task_bytes.decode("utf-8"), ["notes.md"])
    finally:
        os.chdir(previous)
    (repo / "synodx" / "interfaces" / "governance" / "sample.py").write_bytes(b"VALUE = 2\n")
    (repo / "notes.md").write_bytes(b"material v2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "dispatch")
    head_commit = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
    out_bytes = f"committed {head_commit}\n".encode("utf-8")
    exec_profile = encode_model_key("pool-exec", "model-exec")
    receipt = _dispatch_receipt(
        task_bytes, out_bytes, exec_profile, _dispatch_audit_seats())
    receipt["prompt"] = prompt_record(composed, "task.md")
    receipt["materials"] = materials
    (req / "task.md").write_bytes(task_bytes)
    (req / "output.txt").write_bytes(out_bytes)
    (req / "dispatch-receipt.json").write_bytes(json.dumps(receipt).encode("utf-8"))
    manifest = {
        "schema": "dispatch-governance-manifest/1",
        "base_commit": base_commit,
        "code_anchor_commit": head_commit,
        "exec_profile": exec_profile,
        "commits": [
            {
                "commit": head_commit,
                "work_package": "WP-A2-TEST",
                "receipt_path": "dispatch-receipt.json",
                "output_path": "output.txt",
                "task_file": "task.md",
                "allowed_paths": ["synodx/interfaces/governance/sample.py"],
                "files": [
                    {
                        "status": "M",
                        "path": "synodx/interfaces/governance/sample.py",
                        "blob_sha256": _sha256(b"VALUE = 2\n"),
                    }
                ],
            }
        ],
    }
    (req / "dispatch-manifest.json").write_bytes(json.dumps(manifest).encode("utf-8"))
    return repo, req, base_commit, head_commit


class PlanCrossReviewEngineTests(unittest.TestCase):
    """End-to-end tests covering engine lifecycle, gate checks and dispatch hook."""

    def _freeze_default(
        self,
        ledger_path: Path,
        plan_id: str,
        *,
        seats: list[str] | None = None,
        base_commit: str = BASE_COMMIT,
        mode: str = "on_disagreement",
    ) -> dict:
        return freeze_plan_candidate(
            ledger_path,
            plan_id=plan_id,
            plan_sha256=PLAN_SHA,
            base_commit=base_commit,
            goal_digest=GOAL_DIGEST,
            acceptance_criteria=["criterion-1"],
            required_seats=seats or ["REV-1", "REV-2", "REV-3"],
            tainted_families=["family-author"],
            non_goals=["non-goal-1"],
            cross_review_mode=mode,
            now_ts=100,
        )

    def _produce_approved_receipt(
        self,
        ledger_path: Path,
        receipt_path: Path,
        plan_id: str = "plan-approved",
        base_commit: str = BASE_COMMIT,
    ) -> dict:
        self._freeze_default(
            ledger_path,
            plan_id,
            seats=["REV-1", "REV-2"],
            base_commit=base_commit,
        )
        start_blind_round1(ledger_path, plan_id=plan_id, now_ts=101)
        submit_r1_review(ledger_path, plan_id=plan_id, submission=_r1_sub("REV-1", "family-a"), now_ts=102)
        submit_r1_review(ledger_path, plan_id=plan_id, submission=_r1_sub("REV-2", "family-b"), now_ts=103)
        sealed = seal_r1_and_start_r2(ledger_path, plan_id=plan_id, now_ts=104)
        self.assertFalse(sealed["r2_triggered"])
        self.assertEqual(sealed["trigger_reason"], "unanimous_clean_r1")
        result = finalize_plan_review(ledger_path, plan_id=plan_id, receipt_path=receipt_path, now_ts=105)
        self.assertEqual(result["state"], "approved")
        self.assertIsNotNone(result["receipt"])
        return result["receipt"]

    def test_freeze_validation_and_blind_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            with self.assertRaises(PlanCrossReviewEngineError) as err:
                freeze_plan_candidate(
                    ledger,
                    plan_id="p-short",
                    plan_sha256=PLAN_SHA,
                    base_commit=BASE_COMMIT,
                    goal_digest=GOAL_DIGEST,
                    acceptance_criteria=["c1"],
                    required_seats=["ONLY-ONE"],
                    tainted_families=[],
                )
            self.assertEqual(err.exception.code, "insufficient_required_seats")

            frozen = self._freeze_default(ledger, "p-1")
            self.assertEqual(frozen["state"], "frozen")
            with self.assertRaises(PlanCrossReviewEngineError) as dup_err:
                self._freeze_default(ledger, "p-1")
            self.assertEqual(dup_err.exception.code, "plan_already_exists")

            start_blind_round1(ledger, plan_id="p-1", now_ts=101)
            with self.assertRaises(PlanCrossReviewPolicyError) as taint_err:
                submit_r1_review(ledger, plan_id="p-1", submission=_r1_sub("REV-1", "family-author"), now_ts=102)
            self.assertEqual(taint_err.exception.code, "tainted_author_origin")

            submit_r1_review(
                ledger,
                plan_id="p-1",
                submission=_r1_sub("REV-1", "family-a", "CHANGES_REQUESTED", [_finding("F-BLK-1")]),
                now_ts=102,
            )
            submit_r1_review(ledger, plan_id="p-1", submission=_r1_sub("REV-2", "family-b"), now_ts=103)

            sibling_view = get_visible_plan_review(
                ledger,
                plan_id="p-1",
                actor_role="reviewer",
                actor_family="family-b",
                actor_seat="REV-2",
            )
            self.assertTrue(sibling_view["blind_isolated"])
            self.assertEqual([s["seat"] for s in sibling_view["r1_submissions"]], ["REV-2"])

            viewer_view = get_visible_plan_review(ledger, plan_id="p-1", actor_role="viewer")
            self.assertTrue(viewer_view["blind_isolated"])
            self.assertNotIn("r1_submissions", viewer_view)
            self.assertEqual(viewer_view["r1_count"], 2)
            self.assertEqual(viewer_view["required_seat_count"], 3)

            with self.assertRaises(PlanCrossReviewEngineError) as inc_err:
                seal_r1_and_start_r2(ledger, plan_id="p-1", now_ts=104)
            self.assertEqual(inc_err.exception.code, "r1_seats_incomplete")

    def _exercise_r2_blocker_majority_blocked(
        self, ledger: Path, receipt_path: Path
    ) -> None:
        self._freeze_default(ledger, "p-blk")
        start_blind_round1(ledger, plan_id="p-blk", now_ts=101)
        submit_r1_review(
            ledger,
            plan_id="p-blk",
            submission=_r1_sub("REV-1", "family-a", "CHANGES_REQUESTED", [_finding("F-BLK-1")]),
            now_ts=102,
        )
        submit_r1_review(ledger, plan_id="p-blk", submission=_r1_sub("REV-2", "family-b"), now_ts=103)
        submit_r1_review(ledger, plan_id="p-blk", submission=_r1_sub("REV-3", "family-c"), now_ts=104)
        sealed = seal_r1_and_start_r2(ledger, plan_id="p-blk", now_ts=105)
        self.assertTrue(sealed["r2_triggered"])
        self.assertEqual(sealed["state"], "r2_cross")
        bundle_sha = sealed["r1_bundle_sha256"]
        stored = load_plan_review_ledger(ledger)["plans"]["p-blk"]
        self.assertEqual(
            bundle_sha,
            canonical_digest(sorted(stored["r1_submissions"], key=lambda s: s["seat"])),
        )
        with self.assertRaises(PlanCrossReviewPolicyError) as self_err:
            submit_r2_cross_review(
                ledger,
                plan_id="p-blk",
                submission=_r2_sub(
                    "REV-1",
                    "family-a",
                    bundle_sha,
                    "CHANGES_REQUESTED",
                    [{"finding_ref": "F-BLK-1", "stance": "challenge", "rationale": "self"}],
                ),
                now_ts=106,
            )
        self.assertEqual(self_err.exception.code, "self_cross_examination_forbidden")
        submit_r2_cross_review(
            ledger,
            plan_id="p-blk",
            submission=_r2_sub("REV-1", "family-a", bundle_sha, "CHANGES_REQUESTED"),
            now_ts=106,
        )
        submit_r2_cross_review(
            ledger,
            plan_id="p-blk",
            submission=_r2_sub(
                "REV-2",
                "family-b",
                bundle_sha,
                "PASS",
                [{"finding_ref": "F-BLK-1", "stance": "endorse", "rationale": "confirmed"}],
            ),
            now_ts=107,
        )
        submit_r2_cross_review(
            ledger,
            plan_id="p-blk",
            submission=_r2_sub(
                "REV-3",
                "family-c",
                bundle_sha,
                "PASS",
                [{"finding_ref": "F-BLK-1", "stance": "supplement", "rationale": "extra note"}],
            ),
            now_ts=108,
        )
        blocked = finalize_plan_review(ledger, plan_id="p-blk", receipt_path=receipt_path, now_ts=109)
        self.assertEqual(blocked["state"], "changes_requested")
        self.assertTrue(blocked["convergence"]["majority_override_blocked"])
        self.assertEqual(blocked["convergence"]["open_blocker_ids"], ["F-BLK-1"])
        self.assertIsNone(blocked["receipt"])
        self.assertFalse(receipt_path.exists())

    def _exercise_r2_blocker_resolved(self, ledger: Path, receipt_path: Path) -> None:
        self._freeze_default(ledger, "p-res")
        start_blind_round1(ledger, plan_id="p-res", now_ts=201)
        submit_r1_review(
            ledger,
            plan_id="p-res",
            submission=_r1_sub("REV-1", "family-a", "CHANGES_REQUESTED", [_finding("F-BLK-2")]),
            now_ts=202,
        )
        submit_r1_review(ledger, plan_id="p-res", submission=_r1_sub("REV-2", "family-b"), now_ts=203)
        submit_r1_review(ledger, plan_id="p-res", submission=_r1_sub("REV-3", "family-c"), now_ts=204)
        sealed2 = seal_r1_and_start_r2(ledger, plan_id="p-res", now_ts=205)
        b2 = sealed2["r1_bundle_sha256"]
        submit_r2_cross_review(
            ledger,
            plan_id="p-res",
            submission=_r2_sub("REV-1", "family-a", b2, "PASS", retracted_finding_ids=["F-BLK-2"]),
            now_ts=206,
        )
        submit_r2_cross_review(
            ledger,
            plan_id="p-res",
            submission=_r2_sub(
                "REV-2",
                "family-b",
                b2,
                "PASS",
                [{"finding_ref": "F-BLK-2", "stance": "challenge", "rationale": "resolved"}],
            ),
            now_ts=207,
        )
        submit_r2_cross_review(
            ledger,
            plan_id="p-res",
            submission=_r2_sub(
                "REV-3",
                "family-c",
                b2,
                "PASS",
                [{"finding_ref": "F-BLK-2", "stance": "endorse", "rationale": "verified"}],
            ),
            now_ts=208,
        )
        approved = finalize_plan_review(ledger, plan_id="p-res", receipt_path=receipt_path, now_ts=209)
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(approved["convergence"]["open_blocker_ids"], [])
        loaded = load_plan_approval_receipt(receipt_path)
        self.assertEqual(loaded["receipt_digest"], approved["receipt"]["receipt_digest"])
        viewer_done = get_visible_plan_review(ledger, plan_id="p-res", actor_role="viewer")
        self.assertFalse(viewer_done["blind_isolated"])
        self.assertEqual(viewer_done["converged_status"], "approved")
        self.assertEqual(viewer_done["open_blocker_count"], 0)
        self.assertEqual(viewer_done["approval_receipt_digest"], loaded["receipt_digest"])

    def test_r2_disagreement_majority_cannot_override_blocker_then_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            receipt_path = Path(tmp) / "plan-approval-receipt.json"
            self._exercise_r2_blocker_majority_blocked(ledger, receipt_path)
            self._exercise_r2_blocker_resolved(ledger, receipt_path)

    def test_r2_roster_carries_r1_seats_and_enforces_authorized_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            self._freeze_default(ledger, "p-roster", seats=["REV-1", "REV-2"], mode="always")
            start_blind_round1(ledger, plan_id="p-roster", now_ts=101)
            submit_r1_review(
                ledger, plan_id="p-roster",
                submission=_r1_sub("REV-1", "family-a"), now_ts=102)
            submit_r1_review(
                ledger, plan_id="p-roster",
                submission=_r1_sub("REV-2", "family-b"), now_ts=103)
            sealed = seal_r1_and_start_r2(
                ledger, plan_id="p-roster", failed_seats=["REV-2"],
                replacement_candidates=[{
                    "origin_family": "family-c", "capability_tier": "tier_s1"}],
                now_ts=104)
            roster = sealed["r2_seat_roster"]
            self.assertEqual(roster["REV-1"]["origin_family"], "family-a")
            self.assertFalse(roster["REV-1"]["replacement"])
            self.assertEqual(roster["REV-2"]["origin_family"], "family-c")
            self.assertTrue(roster["REV-2"]["replacement"])
            stored = load_plan_review_ledger(ledger)["plans"]["p-roster"]
            self.assertEqual(stored["r2_seat_roster"], roster)
            bundle = sealed["r1_bundle_sha256"]
            with self.assertRaises(PlanCrossReviewEngineError) as self_declared:
                submit_r2_cross_review(
                    ledger, plan_id="p-roster",
                    submission=_r2_sub(
                        "REV-1", "family-a", bundle, "PASS", replacement=True),
                    now_ts=105)
            self.assertEqual(self_declared.exception.code, "r2_seat_roster_mismatch")
            with self.assertRaises(PlanCrossReviewEngineError) as wrong_family:
                submit_r2_cross_review(
                    ledger, plan_id="p-roster",
                    submission=_r2_sub("REV-2", "family-d", bundle, "PASS",
                                       replacement=True),
                    now_ts=105)
            self.assertEqual(wrong_family.exception.code, "r2_seat_roster_mismatch")
            updated = register_r2_replacement_seat(
                ledger, "p-roster", failed_seat="REV-1",
                candidates=[{"origin_family": "family-d", "capability_tier": "tier_s1"}])
            self.assertEqual(updated["REV-1"]["origin_family"], "family-d")
            self.assertTrue(updated["REV-1"]["replacement"])
            ok = submit_r2_cross_review(
                ledger, plan_id="p-roster",
                submission=_r2_sub(
                    "REV-1", "family-d", bundle, "PASS", replacement=True),
                now_ts=106)
            self.assertEqual(ok["origin_family"], "family-d")

    def test_owner_resolution_and_state_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            self._freeze_default(ledger, "p-guard", seats=["REV-1", "REV-2"])
            with self.assertRaises(PlanCrossReviewEngineError) as unsealed_frozen:
                finalize_plan_review(ledger, plan_id="p-guard", now_ts=101)
            self.assertEqual(unsealed_frozen.exception.code, "r1_not_sealed")
            with self.assertRaises(PlanCrossReviewEngineError) as not_r1:
                submit_r1_review(ledger, plan_id="p-guard", submission=_r1_sub("REV-1", "family-a"))
            self.assertEqual(not_r1.exception.code, "plan_not_in_r1_blind")

            start_blind_round1(ledger, plan_id="p-guard", now_ts=102)
            with self.assertRaises(PlanCrossReviewEngineError) as unsealed_r1:
                finalize_plan_review(ledger, plan_id="p-guard", now_ts=103)
            self.assertEqual(unsealed_r1.exception.code, "r1_not_sealed")
            with self.assertRaises(PlanCrossReviewEngineError) as not_r2:
                submit_r2_cross_review(ledger, plan_id="p-guard", submission=_r2_sub("REV-1", "family-a", "x"))
            self.assertEqual(not_r2.exception.code, "plan_not_in_r2_cross")

            submit_r1_review(
                ledger,
                plan_id="p-guard",
                submission=_r1_sub("REV-1", "family-a", "CHANGES_REQUESTED", [_finding("F-OWN-1")]),
                now_ts=104,
            )
            submit_r1_review(ledger, plan_id="p-guard", submission=_r1_sub("REV-2", "family-b"), now_ts=105)
            sealed = seal_r1_and_start_r2(ledger, plan_id="p-guard", now_ts=106)
            bundle = sealed["r1_bundle_sha256"]
            submit_r2_cross_review(
                ledger,
                plan_id="p-guard",
                submission=_r2_sub("REV-1", "family-a", bundle, "PASS", retracted_finding_ids=[]),
                now_ts=107,
            )
            with self.assertRaises(PlanCrossReviewEngineError) as inc_r2:
                finalize_plan_review(ledger, plan_id="p-guard", now_ts=108)
            self.assertEqual(inc_r2.exception.code, "r2_seats_incomplete")

            submit_r2_cross_review(
                ledger,
                plan_id="p-guard",
                submission=_r2_sub(
                    "REV-2",
                    "family-b",
                    bundle,
                    "PASS",
                    [{"finding_ref": "F-OWN-1", "stance": "challenge", "rationale": "counter evidence"}],
                ),
                now_ts=109,
            )
            res = finalize_plan_review(
                ledger,
                plan_id="p-guard",
                owner_resolutions=[
                    {"action": "retracted_with_counter_evidence",
                     "finding_id": "F-OWN-1", "evidence": "counter evidence"}
                ],
                now_ts=110,
            )
            self.assertEqual(res["state"], "approved")

    def _assert_gate_fail_closed_blocking(
        self,
        root: Path,
        ledger: Path,
        receipt_path: Path,
        receipt: dict,
    ) -> None:
        ok_file = check_plan_approval_gate(
            receipt_path=receipt_path,
            expected_plan_sha256=PLAN_SHA,
            expected_base_commit=BASE_COMMIT,
        )
        self.assertTrue(ok_file["ok"])
        self.assertEqual(ok_file["receipt_digest"], receipt["receipt_digest"])
        ok_ledger = check_plan_approval_gate(
            ledger_path=ledger,
            plan_id="plan-v1",
            expected_plan_sha256=PLAN_SHA,
            expected_base_commit=BASE_COMMIT,
        )
        self.assertTrue(ok_ledger["ok"])
        for kwargs in (
            {"receipt_path": root / "missing.json"},
            {"receipt_path": receipt_path, "expected_plan_sha256": ALT_PLAN_SHA},
            {"receipt_path": receipt_path, "expected_base_commit": ALT_BASE_COMMIT},
            {"ledger_path": ledger, "plan_id": "missing-plan"},
        ):
            res = check_plan_approval_gate(**kwargs)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "blocked_by_plan_review")
        corrupt_path = root / "corrupt.json"
        corrupt_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(check_plan_approval_gate(receipt_path=corrupt_path)["code"], "blocked_by_plan_review")
        unapproved = dict(receipt)
        unapproved.pop("receipt_digest")
        unapproved["status"] = "changes_requested"
        unapproved["receipt_digest"] = canonical_digest(unapproved)
        unapproved_path = root / "unapproved.json"
        unapproved_path.write_text(json.dumps(unapproved), encoding="utf-8")
        self.assertEqual(
            check_plan_approval_gate(receipt_path=unapproved_path)["code"],
            "blocked_by_plan_review",
        )
        with_blocker = dict(receipt)
        with_blocker.pop("receipt_digest")
        with_blocker["open_blocker_ids"] = ["F-1"]
        with_blocker["receipt_digest"] = canonical_digest(with_blocker)
        blocker_path = root / "blocker.json"
        blocker_path.write_text(json.dumps(with_blocker), encoding="utf-8")
        self.assertEqual(
            check_plan_approval_gate(receipt_path=blocker_path)["code"],
            "blocked_by_plan_review",
        )

    def _assert_supersede_links_and_legacy_receipt(self, ledger: Path) -> None:
        with self.assertRaises(PlanCrossReviewEngineError) as sup_err:
            freeze_plan_candidate(
                ledger,
                plan_id="plan-bad-sup",
                plan_sha256=PLAN_SHA,
                base_commit=BASE_COMMIT,
                goal_digest=GOAL_DIGEST,
                acceptance_criteria=["c1"],
                required_seats=["REV-1", "REV-2"],
                tainted_families=[],
                supersedes="unknown-plan",
            )
        self.assertEqual(sup_err.exception.code, "supersedes_plan_not_found")
        freeze_plan_candidate(
            ledger,
            plan_id="plan-v2",
            plan_sha256=ALT_PLAN_SHA,
            base_commit=BASE_COMMIT,
            goal_digest=GOAL_DIGEST,
            acceptance_criteria=["c2"],
            required_seats=["REV-1", "REV-2"],
            tainted_families=[],
            supersedes="plan-v1",
            now_ts=200,
        )
        sup_res = supersede_plan_review(ledger, plan_id="plan-v2", superseded_by="plan-v3", now_ts=201)
        self.assertEqual(sup_res["state"], "superseded")
        self.assertEqual(sup_res["superseded_by"], "plan-v3")
        stored_plans = load_plan_review_ledger(ledger)["plans"]
        self.assertEqual(stored_plans["plan-v1"]["state"], "superseded")
        self.assertEqual(stored_plans["plan-v1"]["superseded_by"], "plan-v2")
        self.assertEqual(stored_plans["plan-v2"]["supersedes"], "plan-v1")
        self.assertEqual(
            check_plan_approval_gate(ledger_path=ledger, plan_id="plan-v1")["code"],
            "blocked_by_plan_review",
        )

        def _inject_bad_receipt(data: dict) -> None:
            data["receipts"]["plan-legacy"] = {"status": "approved"}

        mutate_plan_review_ledger(ledger, _inject_bad_receipt)
        self.assertEqual(
            check_plan_approval_gate(ledger_path=ledger, plan_id="plan-legacy")["code"],
            "blocked_by_plan_review",
        )

    def test_gate_fail_closed_and_supersede_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "ledger.json"
            receipt_path = root / "receipt.json"
            receipt = self._produce_approved_receipt(ledger, receipt_path, plan_id="plan-v1")
            self._assert_gate_fail_closed_blocking(root, ledger, receipt_path, receipt)
            self._assert_supersede_links_and_legacy_receipt(ledger)

    def test_gate_tainted_family_isolation_and_sibling_superseded_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "plan-cross-review-ledger.json"
            receipt_path = root / "plan-approval-receipt.json"
            receipt = self._produce_approved_receipt(ledger, receipt_path, plan_id="p-gate")
            overlap = check_plan_approval_gate(
                receipt_path=receipt_path, expected_tainted_families={"family-a"})
            self.assertFalse(overlap["ok"])
            self.assertEqual(overlap["reason"], "tainted_family_overlap")
            bad = dict(receipt)
            bad.pop("receipt_digest")
            bad["tainted_families"] = ["family-a"]
            bad["receipt_digest"] = canonical_digest(bad)
            bad_path = root / "bad-tainted-receipt.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            self.assertEqual(
                check_plan_approval_gate(receipt_path=bad_path)["reason"],
                "tainted_family_overlap")
            supersede_plan_review(
                ledger, plan_id="p-gate", superseded_by="p-next", now_ts=300)
            superseded = check_plan_approval_gate(receipt_path=receipt_path)
            self.assertFalse(superseded["ok"])
            self.assertEqual(
                superseded["reason"], "plan_superseded_or_not_approved")

    def test_dispatch_governance_gate_optional_plan_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, req, base_commit, head_commit = _setup_dispatch_fixture(root)
            baseline = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertTrue(baseline["ok"], baseline)

            ledger = req / "ledger.json"
            valid_receipt = req / "plan-approval-receipt.json"
            self._produce_approved_receipt(ledger, valid_receipt, plan_id="p-ok", base_commit=base_commit)
            manifest_path = req / "dispatch-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["plan_approval_receipt_path"] = "plan-approval-receipt.json"
            manifest["plan_sha256"] = PLAN_SHA
            manifest["plan_ledger_path"] = "ledger.json"
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            passed = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertTrue(passed["ok"], passed)

            tampered = req / "tampered-receipt.json"
            data = json.loads(valid_receipt.read_text(encoding="utf-8"))
            data["plan_id"] = "tampered"
            tampered.write_bytes(json.dumps(data).encode("utf-8"))
            manifest["plan_approval_receipt_path"] = "tampered-receipt.json"
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            bad_tampered = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertFalse(bad_tampered["ok"])
            self.assertIn("blocked_by_plan_review", {v["code"] for v in bad_tampered["violations"]})

            manifest["plan_approval_receipt_path"] = "missing-receipt.json"
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            bad_missing = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertFalse(bad_missing["ok"])
            self.assertIn("blocked_by_plan_review", {v["code"] for v in bad_missing["violations"]})

            stale_receipt = req / "stale-base-receipt.json"
            self._produce_approved_receipt(ledger, stale_receipt, plan_id="p-stale", base_commit=ALT_BASE_COMMIT)
            manifest["plan_approval_receipt_path"] = "stale-base-receipt.json"
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            bad_base = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertFalse(bad_base["ok"])
            self.assertIn("blocked_by_plan_review", {v["code"] for v in bad_base["violations"]})

            manifest["plan_approval_receipt_path"] = "plan-approval-receipt.json"
            manifest["plan_sha256"] = ALT_PLAN_SHA
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            bad_sha = verify_dispatch_governance(
                repo,
                base_commit=base_commit,
                head_commit=head_commit,
                request_dir=req,
                now_ts=2000,
            )
            self.assertFalse(bad_sha["ok"])
            self.assertIn("blocked_by_plan_review", {v["code"] for v in bad_sha["violations"]})

            manifest.pop("plan_sha256")
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            missing_sha = verify_dispatch_governance(
                repo, base_commit=base_commit, head_commit=head_commit,
                request_dir=req, now_ts=2000)
            self.assertFalse(missing_sha["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review", "reason": "missing_plan_sha256"},
                missing_sha["violations"])

    def test_gate_require_ledger_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "ledger.json"
            receipt_path = root / "receipt.json"
            self._produce_approved_receipt(ledger, receipt_path, plan_id="p-led")
            no_ledger = check_plan_approval_gate(
                receipt_path=receipt_path, require_ledger=True)
            self.assertFalse(no_ledger["ok"])
            self.assertEqual(
                no_ledger["reason"], "plan_ledger_missing_or_unverifiable")
            approved = check_plan_approval_gate(
                receipt_path=receipt_path, ledger_path=ledger, require_ledger=True)
            self.assertTrue(approved["ok"])
            corrupt = root / "corrupt-ledger.json"
            corrupt.write_text("{not json", encoding="utf-8")
            unreadable = check_plan_approval_gate(
                receipt_path=receipt_path, ledger_path=corrupt, require_ledger=True)
            self.assertFalse(unreadable["ok"])
            self.assertEqual(
                unreadable["reason"], "plan_ledger_missing_or_unverifiable")
            missing = check_plan_approval_gate(
                receipt_path=receipt_path,
                ledger_path=root / "missing-ledger.json",
                require_ledger=True,
            )
            self.assertFalse(missing["ok"])
            self.assertEqual(
                missing["reason"], "plan_ledger_missing_or_unverifiable")
            other_ledger = root / "other-ledger.json"
            self._freeze_default(other_ledger, "other-plan")
            absent_record = check_plan_approval_gate(
                receipt_path=receipt_path,
                ledger_path=other_ledger,
                require_ledger=True,
            )
            self.assertFalse(absent_record["ok"])
            self.assertEqual(
                absent_record["reason"], "plan_ledger_missing_or_unverifiable")

    def test_dispatch_gate_requires_authoritative_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, req, base_commit, head_commit = _setup_dispatch_fixture(root)
            ledger = req / "ledger.json"
            receipt_path = req / "plan-approval-receipt.json"
            self._produce_approved_receipt(
                ledger, receipt_path, plan_id="p-approved", base_commit=base_commit)
            manifest_path = req / "dispatch-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["plan_approval_receipt_path"] = "plan-approval-receipt.json"
            manifest["plan_sha256"] = PLAN_SHA

            def _verify(current: dict) -> dict:
                manifest_path.write_bytes(json.dumps(current).encode("utf-8"))
                return verify_dispatch_governance(
                    repo, base_commit=base_commit, head_commit=head_commit,
                    request_dir=req, now_ts=2000)

            passed = _verify(dict(manifest, plan_ledger_path="ledger.json"))
            self.assertTrue(passed["ok"], passed)
            self.assertEqual(passed["violations"], [])

            bad_ref = _verify(dict(manifest, plan_ledger_path="absent-ledger.json"))
            self.assertFalse(bad_ref["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review",
                 "reason": "plan_ledger_missing_or_unverifiable"},
                bad_ref["violations"])

            supersede_plan_review(
                ledger, plan_id="p-approved", superseded_by="p-next", now_ts=300)
            omitted = _verify(dict(manifest))
            self.assertFalse(omitted["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review",
                 "reason": "plan_ledger_missing_or_unverifiable"},
                omitted["violations"])

            superseded = _verify(dict(manifest, plan_ledger_path="ledger.json"))
            self.assertFalse(superseded["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review",
                 "reason": "plan_superseded_or_not_approved"},
                superseded["violations"])

    def test_dispatch_gate_plan_ledger_path_and_tainted_families(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, req, base_commit, head_commit = _setup_dispatch_fixture(root)
            state = req / "state"
            ledger = state / "plan-cross-review-ledger.json"
            receipt_path = state / "plan-approval-receipt.json"
            self._produce_approved_receipt(
                ledger, receipt_path, plan_id="p-wired", base_commit=base_commit)
            manifest_path = req / "dispatch-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["plan_approval_receipt_path"] = "state/plan-approval-receipt.json"
            manifest["plan_ledger_path"] = "state/plan-cross-review-ledger.json"
            manifest["plan_sha256"] = PLAN_SHA
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            passed = verify_dispatch_governance(
                repo, base_commit=base_commit, head_commit=head_commit,
                request_dir=req, now_ts=2000)
            self.assertTrue(passed["ok"], passed)

            manifest["author_families"] = ["family-a"]
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            tainted = verify_dispatch_governance(
                repo, base_commit=base_commit, head_commit=head_commit,
                request_dir=req, now_ts=2000)
            self.assertFalse(tainted["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review", "reason": "tainted_family_overlap"},
                tainted["violations"])

            manifest.pop("author_families")
            manifest_path.write_bytes(json.dumps(manifest).encode("utf-8"))
            supersede_plan_review(
                ledger, plan_id="p-wired", superseded_by="p-next", now_ts=300)
            superseded = verify_dispatch_governance(
                repo, base_commit=base_commit, head_commit=head_commit,
                request_dir=req, now_ts=2000)
            self.assertFalse(superseded["ok"])
            self.assertIn(
                {"code": "blocked_by_plan_review",
                 "reason": "plan_superseded_or_not_approved"},
                superseded["violations"])


class DispatchGateInlineMaterialsTests(unittest.TestCase):
    def _verify(self, repo, req, base_commit, head_commit):
        return verify_dispatch_governance(
            repo,
            base_commit=base_commit,
            head_commit=head_commit,
            request_dir=req,
            now_ts=2000,
        )

    def _assert_mismatch(self, result, label):
        self.assertFalse(result["ok"], label)
        codes = {item["code"] for item in result["violations"]}
        self.assertIn("task_digest_mismatch", codes, label)
        self.assertIn("task_file_receipt_mismatch", codes, label)

    def test_inline_materials_prompt_digest_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, req, base_commit, head_commit = _inline_materials_fixture(Path(tmp))
            result = self._verify(repo, req, base_commit, head_commit)
            self.assertTrue(result["ok"], result)

    def test_inline_materials_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, req, base_commit, head_commit = _inline_materials_fixture(Path(tmp))
            receipt_path = req / "dispatch-receipt.json"
            original = json.loads(receipt_path.read_text(encoding="utf-8"))
            bad_sha = json.loads(json.dumps(original))
            bad_sha["materials"][0]["sha256"] = "0" * 64
            missing = json.loads(json.dumps(original))
            missing["materials"][0]["path"] = "missing.md"
            for label, receipt in (("bad_sha", bad_sha), ("missing", missing)):
                receipt_path.write_bytes(json.dumps(receipt).encode("utf-8"))
                result = self._verify(repo, req, base_commit, head_commit)
                self._assert_mismatch(result, label)
            receipt_path.write_bytes(json.dumps(original).encode("utf-8"))
            task_path = req / "task.md"
            task_path.write_bytes(task_path.read_bytes() + b"# tampered\n")
            result = self._verify(repo, req, base_commit, head_commit)
            self._assert_mismatch(result, "task_tampered")

    def test_inline_materials_reject_absolute_and_traversal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, req, base_commit, head_commit = _inline_materials_fixture(root)
            outside = root / "outside.md"
            outside.write_bytes(b"material v1\n")
            receipt_path = req / "dispatch-receipt.json"
            original = json.loads(receipt_path.read_text(encoding="utf-8"))
            for bad_path in (
                str(outside),
                "../outside.md",
                str((repo / "notes.md").resolve()),
            ):
                mutated = json.loads(json.dumps(original))
                mutated["materials"] = [
                    dict(original["materials"][0], path=bad_path)]
                receipt_path.write_bytes(json.dumps(mutated).encode("utf-8"))
                result = self._verify(repo, req, base_commit, head_commit)
                self._assert_mismatch(result, bad_path)

    def test_inline_materials_malformed_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, req, base_commit, head_commit = _inline_materials_fixture(Path(tmp))
            receipt_path = req / "dispatch-receipt.json"
            original = json.loads(receipt_path.read_text(encoding="utf-8"))
            malformed = []
            not_list = json.loads(json.dumps(original))
            not_list["materials"] = {"path": "notes.md"}
            malformed.append(("not_list", not_list))
            missing_sha = json.loads(json.dumps(original))
            missing_sha["materials"] = [
                {"path": "notes.md", "bytes": len(b"material v1\n")}
            ]
            malformed.append(("missing_sha", missing_sha))
            for label, receipt in malformed:
                receipt_path.write_bytes(json.dumps(receipt).encode("utf-8"))
                result = self._verify(repo, req, base_commit, head_commit)
                self._assert_mismatch(result, label)


class ResolvePlanCrossReviewModeTests(unittest.TestCase):
    def test_resolve_mode_project_only_and_fail_closed_downgrade(self):
        from synodx.orchestration.plan_review.plan_cross_review_engine import PlanCrossReviewEngineError, resolve_plan_cross_review_mode
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            g_path = Path(tmp) / "user-config.json"
            p_path = root / "coordination" / "project-config.json"
            p_path.parent.mkdir(parents=True, exist_ok=True)

            g_path.write_text(json.dumps({"dashboard_port": 8765}), encoding="utf-8")
            p_path.write_text(json.dumps({"plan_cross_review_mode": "on_disagreement"}), encoding="utf-8")
            self.assertEqual(
                resolve_plan_cross_review_mode(
                    root, project_config_path=p_path, global_config_path=g_path,
                ),
                "on_disagreement",
            )
            self.assertEqual(
                resolve_plan_cross_review_mode(
                    root, project_config_path=p_path, global_config_path=g_path,
                    explicit_mode="always",
                ),
                "always",
            )

            p_path.write_text(json.dumps({"plan_cross_review_mode": "always"}), encoding="utf-8")
            self.assertEqual(
                resolve_plan_cross_review_mode(
                    root, project_config_path=p_path, global_config_path=g_path,
                ),
                "always",
            )
            for bad_explicit in ("on_disagreement", "off"):
                with self.assertRaises(PlanCrossReviewEngineError) as err:
                    resolve_plan_cross_review_mode(
                        root, project_config_path=p_path, global_config_path=g_path,
                        explicit_mode=bad_explicit,
                    )
                self.assertEqual(err.exception.code, "plan_cross_review_mode_downgrade_forbidden")

            p_path.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(PlanCrossReviewEngineError) as err:
                resolve_plan_cross_review_mode(
                    root, project_config_path=p_path, global_config_path=g_path,
                )
            self.assertEqual(err.exception.code, "plan_cross_review_mode_unverifiable")

            p_path.write_text(json.dumps({"plan_cross_review_mode": "always"}), encoding="utf-8")
            g_path.write_text(json.dumps({"ranking_preference": "cost_first"}), encoding="utf-8")
            with self.assertRaises(PlanCrossReviewEngineError) as err:
                resolve_plan_cross_review_mode(
                    root, project_config_path=p_path, global_config_path=g_path,
                )
            self.assertEqual(err.exception.code, "plan_cross_review_mode_unverifiable")


class FreezeModeProjectConfigTests(unittest.TestCase):
    def _spec(self) -> dict:
        return {
            "plan_id": "p-always",
            "plan_sha256": PLAN_SHA,
            "base_commit": BASE_COMMIT,
            "goal_digest": GOAL_DIGEST,
            "acceptance_criteria": ["c1"],
            "required_seats": ["REV-1", "REV-2"],
            "tainted_families": [],
        }

    def test_freeze_entry_and_cli_honor_project_always_and_block_downgrade(self):
        from synodx.interfaces.cli.cli_plan_review_commands import _freeze
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cfg = root / ".git" / "synodx" / "project-config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(
                json.dumps({"plan_cross_review_mode": "always"}), encoding="utf-8")
            global_cfg = Path(tmp) / "user-config.json"
            global_cfg.write_text("{}", encoding="utf-8")
            spec = self._spec()

            ledger = root / "coordination" / "requests" / "x" / "ledger.json"
            frozen = freeze_plan_candidate(
                ledger, **spec, global_config_path=global_cfg, now_ts=100)
            self.assertEqual(frozen["cross_review_mode"], "always")

            for mode in ("on_disagreement", "off"):
                bad_ledger = Path(tmp) / f"downgrade-{mode}.json"
                with self.assertRaises(PlanCrossReviewEngineError) as err:
                    freeze_plan_candidate(
                        bad_ledger, **spec, cross_review_mode=mode,
                        project_root=root, global_config_path=global_cfg, now_ts=101,
                    )
                self.assertEqual(
                    err.exception.code, "plan_cross_review_mode_downgrade_forbidden")

            spec_path = Path(tmp) / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            cli_ledger = root / "coordination" / "requests" / "cli" / "ledger.json"
            cli_frozen = _freeze(argparse.Namespace(
                ledger=cli_ledger, spec=spec_path, now_ts=100))
            self.assertEqual(cli_frozen["cross_review_mode"], "always")

            for mode in ("on_disagreement", "off"):
                downgraded = dict(spec, cross_review_mode=mode)
                spec_path.write_text(json.dumps(downgraded), encoding="utf-8")
                with self.assertRaises(PlanCrossReviewEngineError) as err:
                    _freeze(argparse.Namespace(
                        ledger=root / "coordination" / f"cli-downgrade-{mode}.json",
                        spec=spec_path, now_ts=100))
                self.assertEqual(
                    err.exception.code, "plan_cross_review_mode_downgrade_forbidden")

    def test_freeze_without_project_config_keeps_backward_compat(self):
        from synodx.interfaces.cli.cli_plan_review_commands import _freeze
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plain-repo"
            root.mkdir()
            global_cfg = Path(tmp) / "user-config.json"
            global_cfg.write_text("{}", encoding="utf-8")
            spec = self._spec()

            default_frozen = freeze_plan_candidate(
                Path(tmp) / "ledger-default.json", **spec,
                project_root=root, global_config_path=global_cfg, now_ts=100)
            self.assertEqual(default_frozen["cross_review_mode"], "on_disagreement")
            explicit_off = freeze_plan_candidate(
                Path(tmp) / "ledger-off.json", **spec, cross_review_mode="off",
                project_root=root, global_config_path=global_cfg, now_ts=100)
            self.assertEqual(explicit_off["cross_review_mode"], "off")

            spec_path = Path(tmp) / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            cli_frozen = _freeze(argparse.Namespace(
                ledger=Path(tmp) / "ledger-cli.json", spec=spec_path, now_ts=100))
            self.assertEqual(cli_frozen["cross_review_mode"], "on_disagreement")


if __name__ == "__main__":
    unittest.main()
