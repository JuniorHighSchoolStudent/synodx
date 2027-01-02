"""Unit tests for Layer 2 pure Look-Back manifest & path policy contracts (Slice LB-0)."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli.cli_lookback_commands import register_lookback_subcommand
from synodx.orchestration.dispatch.working_tree_audit import (
    canonical_working_tree_run_dir,
    canonical_working_tree_staging_paths,
    compute_working_tree_anchor,
    write_working_tree_run_plan,
)
from synodx.policy.lifecycle.lookback_contract_policy import (
    COMPLETENESS_MANIFEST_SCHEMA,
    find_unverified_manifest_capabilities,
    is_safe_rel_posix_path,
    normalize_disjoint_rel_paths,
    path_covered_by_writeset,
    validate_completeness_manifest,
    writesets_overlap_casefold,
)
from synodx.policy.plan_review.working_tree_quorum_rules import (
    working_tree_logical_audit_id,
    working_tree_wave_id,
)
from synodx.telemetry.bootstrap.lookback_plugin import run_long_horizon_lookback
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config

HEX40_A = "a" * 40
HEX64_1 = "1" * 64
HEX64_2 = "2" * 64


class LookbackContractPolicyTests(unittest.TestCase):
    def test_safe_rel_posix_path_rejects_traversal_drives_and_win_reserved(self):
        self.assertTrue(is_safe_rel_posix_path("synodx/policy/lifecycle/lookback_contract_policy.py"))
        for bad in (
            "", None, 123, "/etc/passwd", "src/", "src\\a.py", "C:a.py", "a\x00b.py",
            "../secret.py", "a/../b.py", "a/./b.py", "a//b.py", "src/a~b.py",
            "src/CON.py", "src/nul", "src/file.", "src/ lead.py",
            "receipts/CONOUT$", "receipts/CONIN$", "receipts/COM\u00b9.json",
            "receipts/LPT\u00b2.json", "receipts/a\x7fb.json", "receipts/a\x85b.json",
        ):
            self.assertFalse(is_safe_rel_posix_path(bad), f"expected reject for {bad!r}")

    def test_disjoint_path_helpers_match_casefold_and_parent_prefix(self):
        self.assertEqual(normalize_disjoint_rel_paths(["src/a.py", "src", "src/sub/b.py"]), ["src"])
        self.assertTrue(writesets_overlap_casefold(["src/Straße.py"], ["src/STRASSE.py"]))
        self.assertTrue(path_covered_by_writeset("synodx/policy/a.py", ["synodx/policy"]))
        self.assertFalse(path_covered_by_writeset("synodx/policy_extra/a.py", ["synodx/policy"]))
        with self.assertRaises(ValueError):
            normalize_disjoint_rel_paths("synodx/a.py")
        # B1 regression: writesets_overlap_casefold & path_covered_by_writeset reject str/Mapping/traversal.
        for bad_call in (
            lambda: path_covered_by_writeset("s/a.py", "src"),
            lambda: path_covered_by_writeset("src/a.py", {"src": False}),
            lambda: path_covered_by_writeset("src/../other.py", ["src"]),
            lambda: path_covered_by_writeset("src/a.py", ["src", "../escape.py"]),
            lambda: writesets_overlap_casefold({"src": False}, ["src/a.py"]),
            lambda: writesets_overlap_casefold("src", ["src/a.py"]),
            lambda: writesets_overlap_casefold(["src/../x.py"], ["src/a.py"]),
        ):
            with self.assertRaises(ValueError):
                bad_call()

    def test_validate_manifest_rejects_explicit_null_containers(self):
        # B2 regression: explicit JSON null must emit manifest_invalid_container, never silently pass.
        raw = {
            "schema": COMPLETENESS_MANIFEST_SCHEMA,
            "scoped_paths": None,
            "domains": [
                {
                    "domain_id": "core",
                    "scoped_paths": None,
                    "pipelines": None,
                },
            ],
            "capabilities": None,
        }
        norm, findings = validate_completeness_manifest(raw)
        targets = {f["target"] for f in findings if f["code"] == "manifest_invalid_container"}
        self.assertIn("scoped_paths", targets)
        self.assertIn("domains:core:scoped_paths", targets)
        self.assertIn("domains:core:pipelines", targets)
        self.assertIn("capabilities", targets)
        self.assertEqual(len(norm["domains"]), 1)
        _re_norm, re_findings = validate_completeness_manifest(norm)
        self.assertEqual(re_findings, [])

    def test_validate_manifest_sanitizes_unknown_keys_bad_thresholds_and_proofs(self):
        raw = {
            "schema": COMPLETENESS_MANIFEST_SCHEMA,
            "unknown_top": True,
            "scoped_paths": ["synodx/a.py", "../escape.py"],
            "domains": [
                {
                    "domain_id": "core",
                    "scoped_paths": ["synodx/core"],
                    "milestone_slice_threshold": 999,
                    "status": "verified",
                    "pipelines": [
                        {"id": "p1", "producers": ["synodx/p.py"], "consumers": ["synodx/c.py"]},
                        {"id": "empty_pipe"},
                    ],
                },
                None,
            ],
            "wired_symbol_checks": [
                {
                    "id": "w1",
                    "symbol": "run_check",
                    "defined_in": "synodx/p.py",
                    "expected_consumer_dirs": ["synodx/c"],
                    "min_consumers": False,
                },
            ],
            "capabilities": [
                {"capability_id": "cap_a", "scoped_paths": ["synodx/a.py"]},
                {"capability_id": "cap_b", "scoped_paths": ["synodx/b.py"]},
            ],
            "dogfood_proofs": [
                {
                    "capability_id": "cap_a",
                    "artifact_schema": "working-tree-audit-receipt/1",
                    "artifact_path": "receipts/r1.json",
                    "artifact_digest": HEX64_2,
                    "code_anchor_commit": HEX40_A.upper(),
                    "artifact_code_anchor_commit": HEX40_A,
                    "scoped_tree_sha256": HEX64_1,
                    "artifact_scoped_tree_sha256": HEX64_1,
                    "audited_write_set": ["synodx"],
                },
                {
                    "capability_id": "cap_a",
                    "artifact_schema": "working-tree-audit-receipt/1",
                    "artifact_path": "receipts/r2.json",
                    "artifact_digest": HEX64_2,
                    "code_anchor_commit": HEX40_A,
                    "artifact_code_anchor_commit": HEX40_A,
                    "scoped_tree_sha256": HEX64_1,
                    "artifact_scoped_tree_sha256": HEX64_1,
                    "audited_write_set": ["synodx"],
                },
                {
                    "capability_id": "undeclared_cap",
                    "artifact_schema": "working-tree-audit-receipt/1",
                    "artifact_path": "receipts/r3.json",
                    "artifact_digest": HEX64_2,
                    "code_anchor_commit": HEX40_A,
                    "artifact_code_anchor_commit": HEX40_A,
                    "scoped_tree_sha256": HEX64_1,
                    "artifact_scoped_tree_sha256": HEX64_1,
                    "audited_write_set": ["synodx"],
                },
                {
                    "capability_id": "cap_b",
                    "artifact_schema": "working-tree-audit-receipt/1",
                    "artifact_path": "receipts/r4.json",
                    "artifact_digest": HEX64_2,
                    "code_anchor_commit": HEX40_A,
                    "artifact_code_anchor_commit": HEX40_A,
                    "scoped_tree_sha256": HEX64_1,
                    "artifact_scoped_tree_sha256": HEX64_1,
                    "audited_write_set": ["synodx/unrelated.py"],
                },
            ],
        }
        norm, findings = validate_completeness_manifest(raw)
        codes = {f["code"] for f in findings}
        self.assertIn("manifest_unknown_field", codes)
        self.assertIn("manifest_unsafe_path", codes)
        self.assertIn("manifest_invalid_threshold", codes)
        self.assertIn("manifest_invalid_entity", codes)
        self.assertIn("manifest_duplicate_id", codes)
        self.assertIn("manifest_invalid_dogfood_proof", codes)
        # Non-destructive threshold handling: domain & symbol check preserved without invalid threshold keys!
        self.assertEqual(len(norm["domains"]), 1)
        self.assertNotIn("milestone_slice_threshold", norm["domains"][0])
        self.assertEqual(norm["domains"][0]["scoped_paths"], ["synodx/core"])
        self.assertEqual(len(norm["wired_symbol_checks"]), 1)
        self.assertNotIn("min_consumers", norm["wired_symbol_checks"][0])
        # Sanitized normalized manifest is 100% clean on re-validation!
        _re_norm, re_findings = validate_completeness_manifest(norm)
        self.assertEqual(re_findings, [])
        # Declared capability without valid proof is explicitly visible!
        self.assertEqual(find_unverified_manifest_capabilities(norm), ["cap_b"])

    def test_validate_manifest_rejects_string_containers_and_unhashable_ids(self):
        norm, findings = validate_completeness_manifest({
            "schema": COMPLETENESS_MANIFEST_SCHEMA,
            "scoped_paths": "synodx",
            "domains": [{"domain_id": ["bad"], "pipelines": [{"id": ["p"], "producers": ["a.py"]}]}],
        })
        self.assertEqual(norm["scoped_paths"], [])
        self.assertEqual(norm["domains"], [])
        self.assertTrue(any(f["code"] == "manifest_invalid_container" for f in findings))
        self.assertTrue(any(f["code"] == "manifest_invalid_entity" for f in findings))

    def test_validate_manifest_rejects_proof_when_scope_or_writeset_had_unsafe_paths(self):
        # B2 regression: shrinking scoped_paths or audited_write_set by dropping invalid paths MUST reject proof.
        base_proof = {
            "capability_id": "cap",
            "artifact_schema": "working-tree-audit-receipt/1",
            "artifact_path": "receipts/r1.json",
            "artifact_digest": HEX64_2,
            "code_anchor_commit": HEX40_A,
            "artifact_code_anchor_commit": HEX40_A,
            "scoped_tree_sha256": HEX64_1,
            "artifact_scoped_tree_sha256": HEX64_1,
        }
        cases = [
            (["src/a.py", "lib/b.py"], ["src"]),
            (["src/a.py", "lib\\b.py"], ["src"]),
            (["src/a.py"], ["src", "../bad"]),
        ]
        for cap_paths, aws in cases:
            norm, findings = validate_completeness_manifest({
                "schema": COMPLETENESS_MANIFEST_SCHEMA,
                "capabilities": [{"capability_id": "cap", "scoped_paths": cap_paths}],
                "dogfood_proofs": [{**base_proof, "audited_write_set": aws}],
            })
            self.assertEqual(norm["dogfood_proofs"], [], f"proof must be rejected for {cap_paths} / {aws}")
            self.assertEqual(find_unverified_manifest_capabilities(norm), ["cap"])
            self.assertTrue(any(f["code"] == "manifest_invalid_dogfood_proof" for f in findings))
            _, re_findings = validate_completeness_manifest(norm)
            self.assertEqual(re_findings, [])

    def test_validate_manifest_rejects_corrupt_or_wrong_schema(self):
        for bad in (None, [], {"schema": "wrong/1"}, {"schema": COMPLETENESS_MANIFEST_SCHEMA, "corrupt": True}):
            norm, findings = validate_completeness_manifest(bad)
            self.assertEqual(norm["domains"], [])
            self.assertEqual(findings[0]["code"], "manifest_invalid_or_corrupt")


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8")
    return proc.stdout.strip()


def _lookback_config() -> dict:
    return {
        "project_id": "lb-committed", "tier_taxonomy_version": 2, "protected_paths": ["AGENTS.md"],
        "plan_cross_review_mode": "on_disagreement", "quorum_min_reviewers": 2,
        "quorum_min_supervisors": 1, "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
        "advisory_seats_enabled": True, "advisory_seat_count": 1, "degraded_audit_fallback_tiers": ["tier_s2"],
        "routine_package_review_policy": {
            "enabled": True, "plan_cross_review_mode": "on_disagreement",
            "audit_role_min_tiers": {"REVIEW": "tier_s2", "SUP": "tier_s2"},
            "max_write_set_files": 8, "min_formal_seats": 1, "milestone_enabled": True,
            "milestone_max_write_set_files": 24, "milestone_min_formal_seats": 1}}


def _make_receipt(root: Path, *, wp_id: str = "WP-LB", run_id: str = "r1",
                  author: str = "google-gemini", seat_family: str = "openai") -> dict:
    anchor = compute_working_tree_anchor(root, ["app.py"])
    roles = ["REVIEW-1"]
    rp_path, rp_sha = write_working_tree_run_plan(
        root, canonical_working_tree_run_dir(root, wp_id, run_id=run_id), {
            "schema": "working-tree-audit-run-plan/1", "wp_id": wp_id, "slice_id": "SLICE-LB",
            "run_id": run_id, "wave_id": working_tree_wave_id(run_id),
            "code_anchor": anchor["code_anchor"], "review_scope": "routine",
            "author_families": [author], "required_formal_roles": roles, "dispatched_roles": roles,
            "logical_audit_ids": {r: working_tree_logical_audit_id(run_id, r) for r in roles},
            "shortage_triggered": False, "shortage_strategy": None,
        })
    raw_p, wp_p = canonical_working_tree_staging_paths(root, wp_id, "REVIEW-1", run_id=run_id)
    raw_bytes = b"VERDICT: PASS\nOK\n"
    raw_p.write_bytes(raw_bytes)
    seat = {"role": "REVIEW-1", "pool": "p1", "model_id": "m1", "family": seat_family,
            "profile_id": "p1:m1", "tier": "tier_s2"}
    wp_doc = {"schema": "wp-audit-receipt/1", "tier_taxonomy_version": 2, "wp_id": wp_id,
              "slice_id": "SLICE-LB", "dispatch_id": "d-r", "wave_id": working_tree_wave_id(run_id),
              "logical_audit_id": working_tree_logical_audit_id(run_id, "REVIEW-1"),
              "code_anchor_commit": anchor["code_anchor"], "verdict": "PASS", "seat": seat,
              "raw_receipt_path": str(raw_p), "raw_receipt_sha256": hashlib.sha256(raw_bytes).hexdigest()}
    wp_bytes = json.dumps(wp_doc).encode("utf-8")
    wp_p.write_bytes(wp_bytes)
    seat_row = {"role": "REVIEW-1", "ok": True, "exit_code": 0, "advisory_only": False,
                "voting_weight": 1, "status": "dispatched", "verdict": "PASS", "pool": "p1",
                "model_id": "m1", "family": seat_family, "profile_id": "p1:m1", "tier": "tier_s2",
                "tier_taxonomy_version": 2, "dispatch_id": "d-r",
                "wp_receipt_sha256": hashlib.sha256(wp_bytes).hexdigest(),
                "raw_output_path": str(raw_p), "wp_audit_receipt_path": str(wp_p)}
    return {
        "schema": "working-tree-audit-receipt/1", "tier_taxonomy_version": 2, "all_passed": True,
        "review_scope": "routine", "requested_review_scope": "routine",
        "review_depth": "lightweight", "min_formal_seats": 1, "escalated_from_routine": False,
        "escalated_to_major": False, "required_formal_roles": roles,
        "shortage_triggered": False, "shortage_strategy": None,
        "run_plan_path": str(rp_path), "run_plan_sha256": rp_sha,
        "project_root": str(root.resolve()), "wp_id": wp_id, "slice_id": "SLICE-LB",
        "run_id": run_id, "author_families": [author], "family_collision": False,
        "working_tree_drifted": False, "working_tree_anchor": anchor, "seats": [seat_row],
    }


def _commit_receipts(root: Path, receipts: dict[str, dict]) -> list[Path]:
    from synodx.runtime.paths import resolve_project_runtime_dir
    runtime = resolve_project_runtime_dir(root)
    for rel, payload in receipts.items():
        (runtime / rel).parent.mkdir(parents=True, exist_ok=True)
        (runtime / rel).write_text(json.dumps(payload), encoding="utf8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-qm", "integrate audited package")
    return [runtime / rel for rel in receipts]


class CommittedAuditReceiptLookbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.key = bind_testcase_owner_key(self, self.base)

    def _repo(self, name: str) -> Path:
        root = self.base / name
        root.mkdir()
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "dev@example.com")
        _git(root, "config", "user.name", "dev")
        _git(root, "config", "commit.gpgsign", "false")
        (root / "README.md").write_text("# sample\n", encoding="utf-8")
        (root / "app.py").write_text("v = 1\n", encoding="utf-8")
        _git(root, "add", "README.md", "app.py")
        _git(root, "commit", "-qm", "base")
        write_active_test_config(root, _lookback_config())
        (root / "app.py").write_text("v = 2\n", encoding="utf-8")
        return root

    def _manifest(self, root):
        import hashlib
        from synodx.telemetry.bootstrap.lookback_plugin import compute_scoped_tree_sha256
        record = _make_receipt(root)
        path, = _commit_receipts(root, {"audit/task.json": record})
        sha = _git(root, "rev-parse", "HEAD")
        tree = compute_scoped_tree_sha256(root, ["app.py"])
        proof = dict(capability_id="feature", task_id=record["wp_id"], artifact_schema=record["schema"],
                     artifact_path=".git/synodx/audit/task.json", artifact_digest=hashlib.sha256(path.read_bytes()).hexdigest(),
                     code_anchor_commit=sha, artifact_code_anchor_commit=sha, audited_write_set=["app.py"],
                     scoped_tree_sha256=tree, artifact_scoped_tree_sha256=tree)
        manifest = dict(schema="completeness-manifest/1", scoped_paths=["app.py"], domains=[], wired_symbol_checks=[],
                        capabilities=[dict(capability_id="feature", scoped_paths=["app.py"])], dogfood_proofs=[proof])
        target = root / ".synodx/completeness-manifest.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(manifest), encoding="utf8")
        return target, manifest, path

    def _axis(self, root):
        return run_long_horizon_lookback(root, mode="fast", write_report=False)["axes"]["axis5_dogfood_proof"]

    def test_task_manifest_reuses_only_unchanged_owned_files(self):
        root = self._repo("owner")
        target, manifest, receipt = self._manifest(root)
        self.assertEqual(self._axis(root)["status"], "pass")
        _git(root, "commit", "--allow-empty", "-qm", "unrelated")
        self.assertEqual(self._axis(root)["status"], "pass")
        manifest["dogfood_proofs"][0]["task_id"] = "other"
        target.write_text(json.dumps(manifest), encoding="utf8")
        self.assertNotEqual(self._axis(root)["status"], "pass")
        manifest["dogfood_proofs"][0]["task_id"] = "WP-LB"
        manifest["scoped_paths"].append("README.md")
        target.write_text(json.dumps(manifest), encoding="utf8")
        self.assertNotEqual(self._axis(root)["status"], "pass")
        manifest["scoped_paths"].pop()
        target.write_text(json.dumps(manifest), encoding="utf8")
        receipt.write_bytes(receipt.read_bytes() + b" ")
        self.assertNotEqual(self._axis(root)["status"], "pass")

    def test_linked_worktree_validates_own_bytes_and_rejects_reverted_drift(self):
        root = self._repo("linked")
        self._manifest(root)
        linked = self.base / "other"
        _git(root, "worktree", "add", "-q", "--detach", str(linked))
        (linked / "app.py").write_bytes((root / "app.py").read_bytes())
        self.assertEqual(self._axis(linked)["status"], "pass")
        (linked / "app.py").write_text("v = 3", encoding="utf8")
        self.assertEqual(self._axis(linked)["status"], "drift")
        _git(linked, "commit", "-qam", "changed")
        _git(linked, "revert", "--no-edit", "HEAD")
        (linked / "app.py").write_bytes((root / "app.py").read_bytes())
        self.assertEqual(self._axis(linked)["status"], "drift")
        self.assertEqual(self._axis(root)["status"], "pass")

    def test_second_parent_preserves_review_but_new_content_does_not(self):
        root = self._repo("merge")
        branch = _git(root, "branch", "--show-current")
        _git(root, "switch", "-qc", "reviewed-task")
        self._manifest(root)
        _git(root, "switch", "-q", branch)
        _git(root, "commit", "--allow-empty", "-qm", "other task")
        _git(root, "merge", "--no-ff", "-qm", "merge", "reviewed-task")
        (root / "app.py").write_text("v = 2\n", encoding="utf8")
        self.assertEqual(self._axis(root)["status"], "pass")
        (root / "app.py").write_text("v = 3\n", encoding="utf8")
        _git(root, "commit", "-qam", "new version")
        self.assertEqual(self._axis(root)["status"], "drift")

    def test_receipt_changed_during_final_collection_does_not_pass(self):
        from unittest.mock import patch
        from synodx.telemetry.bootstrap import committed_audit_proof as audit
        root = self._repo("race")
        _, _, receipt = self._manifest(root)
        original = audit._task_receipt
        def replace_after_validation(*args):
            result = original(*args)
            receipt.write_bytes(receipt.read_bytes() + b" ")
            return result
        with patch.object(audit, "_task_receipt", replace_after_validation):
            axis = self._axis(root)
        self.assertEqual((axis["status"], axis["verified_count"]), ("drift", 0))

    def test_unregistered_receipt_source_rejected_even_if_digest_repinned(self):
        root = self._repo("foreign")
        target, manifest, receipt = self._manifest(root)
        record = json.loads(receipt.read_bytes())
        record["project_root"] = str(self.base)
        receipt.write_text(json.dumps(record), encoding="utf8")
        manifest["dogfood_proofs"][0]["artifact_digest"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        target.write_text(json.dumps(manifest), encoding="utf8")
        self.assertEqual(self._axis(root)["proofs"][0]["reason"], "receipt_project_mismatch")

    def test_unreviewed_executable_mode_at_integration_fails(self):
        root = self._repo("mode")
        target, manifest, receipt = self._manifest(root)
        _git(root, "update-index", "--chmod=+x", "app.py")
        _git(root, "commit", "--amend", "--no-edit", "-q")
        commit = _git(root, "rev-parse", "HEAD")
        manifest["dogfood_proofs"][0].update(code_anchor_commit=commit, artifact_code_anchor_commit=commit)
        target.write_text(json.dumps(manifest), encoding="utf8")
        self.assertNotEqual(self._axis(root)["status"], "pass")

    def test_repeatable_committed_audit_receipts_verify_and_allow_text_crlf(self) -> None:
        root = self._repo("repo-positive")
        first = _make_receipt(root)
        second = _make_receipt(root, wp_id="WP-LB2", run_id="r2")
        paths = _commit_receipts(root, {"audit/r1.json": first, "audit/r2.json": second})
        report = run_long_horizon_lookback(root, mode="fast", audit_receipts=paths, write_report=False)
        axis = report["axes"]["axis5_dogfood_proof"]
        self.assertEqual((report["status"], report["exit_code"]), ("pass", 0))
        self.assertEqual((axis["status"], axis["proof_count"], axis["verified_count"]), ("pass", 2, 2))
        self.assertTrue(all(p["verified"] for p in axis["proofs"]))
        self.assertEqual(axis["proofs"][0]["code_anchor_commit"],
                         first["working_tree_anchor"]["head_commit"])
        # Workspace bytes must match the reviewed snapshot, even for text.
        (root / "app.py").write_bytes(b"v = 2\r\n")
        crlf = run_long_horizon_lookback(root, mode="fast", audit_receipts=paths, write_report=False)
        expected = "pass" if first["working_tree_anchor"]["files"][0]["sha256"] == hashlib.sha256(
            (root/"app.py").read_bytes()).hexdigest() else "unverified"
        self.assertEqual(crlf["axes"]["axis5_dogfood_proof"]["status"], expected)
        duplicate = run_long_horizon_lookback(root, audit_receipts=[paths[0], paths[0]], write_report=False)
        self.assertEqual(duplicate["status"], "unverified")
        parser = argparse.ArgumentParser()
        register_lookback_subcommand(parser.add_subparsers(dest="cmd"))
        parsed = parser.parse_args(["lookback", "--audit-receipt", "a.json",
                                    "--audit-receipt", "b.json"])
        self.assertEqual(parsed.audit_receipt, [Path("a.json"), Path("b.json")])

    def test_explicit_receipts_ignore_implicit_manifest_and_validate_committed_eol(self):
        root = self._repo("eol")
        (root / ".gitattributes").write_bytes(b"app.py text eol=lf\n")
        _git(root, "add", ".gitattributes")
        (root / "app.py").write_bytes(b"v = 2\r\n")
        paths = _commit_receipts(root, {"audit/r.json": _make_receipt(root)})
        self.assertEqual(subprocess.check_output(["git", "-C", str(root), "show", "HEAD:app.py"]), b"v = 2\n")
        policy = root / ".synodx"
        policy.mkdir(exist_ok=True)
        (policy / "completeness-manifest.json").write_bytes(b"not-json")
        result = run_long_horizon_lookback(root, audit_receipts=paths, write_report=False)
        self.assertEqual(result["status"], "pass", result)
        self.assertIsNone(result["manifest_digest"])
        (root / "app.py").write_bytes(b"v = 2\n")
        drifted = run_long_horizon_lookback(root, audit_receipts=paths, write_report=False)
        self.assertEqual(drifted["status"], "unverified")

    def test_committed_receipt_rejects_workspace_history_and_family_tamper(self) -> None:
        workspace_root = self._repo("repo-workspace")
        receipt = _make_receipt(workspace_root)
        paths = _commit_receipts(workspace_root, {"audit/r.json": receipt})
        (workspace_root / "app.py").write_text("v = 3\n", encoding="utf-8")
        rep = run_long_horizon_lookback(workspace_root, mode="fast", audit_receipts=paths, write_report=False)
        axis = rep["axes"]["axis5_dogfood_proof"]
        self.assertEqual((rep["status"], rep["exit_code"]), ("unverified", 2))
        self.assertEqual((axis["status"], axis["verified_count"]), ("unverified", 0))
        self.assertFalse(axis["proofs"][0]["verified"])
        history_root = self._repo("repo-history")
        hist_paths = _commit_receipts(history_root, {"audit/r.json": _make_receipt(history_root)})
        (history_root / "app.py").write_text("v = 3\n", encoding="utf-8")
        _git(history_root, "add", "app.py")
        _git(history_root, "commit", "-qm", "intermediate change")
        (history_root / "app.py").write_text("v = 2\n", encoding="utf-8")
        _git(history_root, "add", "app.py")
        _git(history_root, "commit", "-qm", "change back")
        changed = run_long_horizon_lookback(history_root, mode="fast", audit_receipts=hist_paths, write_report=False)
        self.assertEqual(changed["status"], "unverified")
        self.assertEqual(changed["axes"]["axis5_dogfood_proof"]["proofs"][0]["reason"],
                         "intermediate_write_set_change")
        family_root = self._repo("repo-family")
        family_receipt = _make_receipt(family_root, seat_family="google-gemini")
        family_paths = _commit_receipts(family_root, {"audit/r.json": family_receipt})
        family = run_long_horizon_lookback(family_root, mode="fast", audit_receipts=family_paths, write_report=False)
        self.assertEqual(family["status"], "unverified")
        self.assertFalse(family["axes"]["axis5_dogfood_proof"]["proofs"][0]["verified"])

    def test_audit_receipts_reject_mixing_with_manifest_or_bootstrap(self) -> None:
        root = self._repo("repo-mix")
        with self.assertRaises(ValueError):
            run_long_horizon_lookback(root, manifest_path=root / "manifest.json",
                                      audit_receipts=["audit/r.json"], write_report=False)
        with self.assertRaises(ValueError):
            run_long_horizon_lookback(root, bootstrap_first_run=True,
                                      audit_receipts=["audit/r.json"], write_report=False)
        foreign = root / "foreign.json"
        foreign.write_text("{}", encoding="utf8")
        report = run_long_horizon_lookback(root, audit_receipts=[foreign], write_report=False)
        self.assertEqual(report["status"], "unverified")
        self.assertNotIn(str(root), str(report["axes"]["axis5_dogfood_proof"]))


if __name__ == "__main__":
    unittest.main()
