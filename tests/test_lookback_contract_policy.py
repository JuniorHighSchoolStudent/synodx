"""Unit tests for Layer 2 pure Look-Back manifest & path policy contracts (Slice LB-0)."""

from __future__ import annotations

import unittest

from synodx.policy.lifecycle.lookback_contract_policy import (
    COMPLETENESS_MANIFEST_SCHEMA,
    find_unverified_manifest_capabilities,
    is_safe_rel_posix_path,
    normalize_disjoint_rel_paths,
    path_covered_by_writeset,
    validate_completeness_manifest,
    writesets_overlap_casefold,
)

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


if __name__ == "__main__":
    unittest.main()
