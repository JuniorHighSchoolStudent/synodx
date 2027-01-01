"""Contract tests for the shared exact first-line audit verdict protocol."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli import dispatch_cmd_receipt_quota as dcq
from synodx.interfaces.governance.gate_advisory_verifier import _advisory_raw_matches
from synodx.interfaces.governance.gate_audit_dispatch_check import _check_wp_audit_raw
from synodx.policy.plan_review.working_tree_quorum_rules import validate_wp_receipt_payload
from synodx.policy.quorum.audit_verdict import (
    ADVISORY_VERDICT_PREFIX,
    VERDICT_PREFIX,
    first_nonempty_line,
    match_verdict_line,
)


class AuditVerdictProtocolTests(unittest.TestCase):
    def test_shared_parser_accepts_zero_or_one_space_and_exact_verdicts(self):
        cases = (
            ("\n\nVERDICT:PASS\nnotes", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED"), "PASS"),
            ("VERDICT: PASS\nnotes", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED"), "PASS"),
            ("VERDICT:CHANGES_REQUESTED", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED"), "CHANGES_REQUESTED"),
            ("VERDICT: BLOCK\nnotes", VERDICT_PREFIX, ("SUPPORT", "BLOCK"), "BLOCK"),
            ("ADVISORY_VERDICT:CLEAR", ADVISORY_VERDICT_PREFIX,
             ("PASS", "CLEAR", "CONCERNS"), "CLEAR"),
            ("ADVISORY_VERDICT: CONCERNS", ADVISORY_VERDICT_PREFIX,
             ("PASS", "CLEAR", "CONCERNS"), "CONCERNS"),
        )
        for text, prefix, allowed, expected in cases:
            with self.subTest(text=text, expected=expected):
                self.assertEqual(match_verdict_line(text, prefix, allowed), expected)

    def test_shared_parser_rejects_relaxed_or_extra_text(self):
        rejected = (
            ("VERDICT:  PASS", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("VERDICT:PASS extra", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("VERDICT: PASS extra", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("VERDICT:\tPASS", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("VERDICT : PASS", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("ADVISORY_VERDICT: PASS", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("VERDICT: CLEAR", ADVISORY_VERDICT_PREFIX, ("PASS", "CLEAR")),
            ("notes\nVERDICT: PASS", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
            ("  \n\t", VERDICT_PREFIX, ("PASS", "CHANGES_REQUESTED")),
        )
        for text, prefix, allowed in rejected:
            with self.subTest(text=text):
                self.assertIsNone(match_verdict_line(text, prefix, allowed))
        self.assertIsNone(first_nonempty_line(None))
        self.assertIsNone(match_verdict_line("VERDICT:PASS", "VERDICT", ("PASS",)))
        self.assertIsNone(match_verdict_line("VERDICT:PASS", VERDICT_PREFIX, "PASS"))


class DispatchParseAuditVerdictLineTests(unittest.TestCase):
    def test_parse_audit_verdict_contract(self):
        accepted = (
            ("VERDICT:PASS\nnotes", "PASS", "PASS"),
            ("VERDICT: PASS", "PASS", "PASS"),
            ("VERDICT:CHANGES_REQUESTED", "PASS", "CHANGES_REQUESTED"),
            ("VERDICT: CHANGES_REQUESTED\nnotes", "PASS", "CHANGES_REQUESTED"),
            ("VERDICT:BLOCK", "SUPPORT", "BLOCK"),
            ("VERDICT: SUPPORT\n", "SUPPORT", "SUPPORT"),
            ("ADVISORY_VERDICT:PASS", "ADVISORY_PASS", "PASS"),
            ("ADVISORY_VERDICT: CLEAR", "ADVISORY_PASS", "CLEAR"),
            ("ADVISORY_VERDICT:CONCERNS\n", "ADVISORY_PASS", "CONCERNS"),
        )
        for text, expected, verdict in accepted:
            with self.subTest(text=text, expected=expected):
                self.assertEqual(dcq._parse_audit_verdict(text, expected), verdict)
        invalid = (
            ("VERDICT:  PASS", "PASS"),
            ("VERDICT:PASS extra", "PASS"),
            ("VERDICT:BLOCK", "PASS"),
            ("VERDICT: PASS", "ADVISORY_PASS"),
            ("ADVISORY_VERDICT: PASS", "PASS"),
            ("VERDICT:PASS", "UNKNOWN"),
            (b"VERDICT:PASS", "PASS"),
        )
        for text, expected in invalid:
            with self.subTest(text=text, expected=expected):
                with self.assertRaises(ValueError) as caught:
                    dcq._parse_audit_verdict(text, expected)
                self.assertEqual(str(caught.exception), "audit_verdict_invalid")
        for text in ("", " \n\t"):
            with self.subTest(missing=text):
                with self.assertRaises(ValueError) as caught:
                    dcq._parse_audit_verdict(text, "PASS")
                self.assertEqual(str(caught.exception), "audit_verdict_missing")


class GateAuditRawVerdictLineTests(unittest.TestCase):
    def _check(self, root: Path, raw: bytes, role: str):
        path = root / "raw.txt"
        path.write_bytes(raw)
        receipt = {
            "raw_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "raw_receipt_path": "raw.txt",
        }
        violations = []
        ok = _check_wp_audit_raw(
            receipt, {"role": role}, root, root, violations, "WP-1")
        self.assertEqual(path.read_bytes(), raw)
        return ok, violations

    def test_gate_raw_check_contract(self):
        accepted = (
            (b"VERDICT:PASS\nnotes", "REVIEW-1"),
            (b"VERDICT: PASS\n", "REVIEW-2"),
            (b"VERDICT:SUPPORT", "SUP-1"),
            (b"VERDICT: SUPPORT\nnotes", "SUP-2"),
        )
        rejected = (
            (b"VERDICT:  PASS", "REVIEW-1"),
            (b"VERDICT: PASS extra", "REVIEW-1"),
            (b"VERDICT: CHANGES_REQUESTED", "REVIEW-1"),
            (b"VERDICT:BLOCK", "SUP-1"),
            (b"VERDICT:PASS", "SUP-1"),
            (b"ADVISORY_VERDICT:PASS", "REVIEW-1"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for raw, role in accepted:
                with self.subTest(accepted=raw, role=role):
                    ok, violations = self._check(root, raw, role)
                    self.assertTrue(ok)
                    self.assertEqual(violations, [])
            for raw, role in rejected:
                with self.subTest(rejected=raw, role=role):
                    ok, violations = self._check(root, raw, role)
                    self.assertFalse(ok)
                    self.assertEqual(
                        [item["code"] for item in violations],
                        ["audit_verdict_invalid"],
                    )


class GateAdvisoryRawVerdictLineTests(unittest.TestCase):
    def _check(self, root: Path, raw: bytes, verdict: str):
        path = root / "raw.txt"
        path.write_bytes(raw)
        receipt = {
            "raw_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "raw_receipt_path": "raw.txt",
        }
        violations = []
        ctx = {"request_dir": root, "repo_root": root}
        ok = _advisory_raw_matches(receipt, verdict, ctx, violations, "WP-1")
        self.assertEqual(path.read_bytes(), raw)
        return ok, violations

    def test_advisory_raw_check_contract(self):
        accepted = (
            (b"ADVISORY_VERDICT:PASS\nnotes", "PASS"),
            (b"ADVISORY_VERDICT: CLEAR", "CLEAR"),
            (b"ADVISORY_VERDICT:CONCERNS\n", "CONCERNS"),
        )
        rejected = (
            (b"ADVISORY_VERDICT:  PASS", "PASS"),
            (b"ADVISORY_VERDICT: PASS extra", "PASS"),
            (b"ADVISORY_VERDICT: CLEAR", "PASS"),
            (b"VERDICT:PASS", "PASS"),
            (b"ADVISORY_VERDICT:CLEAR", "PASS"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for raw, verdict in accepted:
                with self.subTest(accepted=raw, verdict=verdict):
                    ok, violations = self._check(root, raw, verdict)
                    self.assertTrue(ok)
                    self.assertEqual(violations, [])
            for raw, verdict in rejected:
                with self.subTest(rejected=raw, verdict=verdict):
                    ok, violations = self._check(root, raw, verdict)
                    self.assertFalse(ok)
                    self.assertEqual(
                        [item["code"] for item in violations],
                        ["audit_verdict_invalid"],
                    )


def _validate_wp_receipt_payload(role: str, verdict: str, raw_text: str):
    raw_bytes = raw_text.encode("utf-8")
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    payload = {
        "schema": "wp-audit-receipt/1",
        "code_anchor_commit": "a" * 40,
        "raw_receipt_sha256": raw_sha,
        "seat": {
            "role": role,
            "family": "fam-a",
            "pool": "pool-a",
            "model_id": "model-a",
            "tier": "tier_s1",
        },
        "verdict": verdict,
    }
    return validate_wp_receipt_payload(
        payload,
        raw_text=raw_text,
        raw_sha=raw_sha,
        raw_len=len(raw_bytes),
        role=role,
        code_anchor="a" * 40,
        expected_pool="pool-a",
        expected_model="model-a",
        expected_family="fam-a",
        expected_profile_id="pool-a:model-a",
        strict_mode=False,
    )


class WorkingTreeReceiptVerdictLineTests(unittest.TestCase):
    def test_validate_wp_receipt_payload_contract(self):
        accepted = (
            ("REVIEW-1", "PASS", "VERDICT:PASS\n"),
            ("REVIEW-1", "PASS", "VERDICT: PASS\nnotes\n"),
            ("REVIEW-1", "CHANGES_REQUESTED", "VERDICT:CHANGES_REQUESTED"),
            ("SUP-1", "SUPPORT", "VERDICT:SUPPORT"),
            ("SUP-1", "BLOCK", "VERDICT: BLOCK\n"),
            ("ADVISORY-1", "PASS", "ADVISORY_VERDICT:PASS"),
            ("ADVISORY-1", "CLEAR", "ADVISORY_VERDICT: CLEAR"),
            ("ADVISORY-1", "CONCERNS", "ADVISORY_VERDICT:CONCERNS\n"),
        )
        for role, verdict, raw_text in accepted:
            with self.subTest(role=role, verdict=verdict, raw_text=raw_text):
                meta, err = _validate_wp_receipt_payload(role, verdict, raw_text)
                self.assertIsNone(err)
                self.assertIsNotNone(meta)
                self.assertEqual(meta["verdict"], verdict)
                self.assertEqual(meta["tier"], "tier_s1")
                self.assertEqual(meta["profile_id"], "pool-a:model-a")

    def test_validate_wp_receipt_payload_rejections(self):
        rejected = (
            ("REVIEW-1", "PASS", "VERDICT:  PASS"),
            ("REVIEW-1", "PASS", "VERDICT: PASS extra"),
            ("REVIEW-1", "PASS", "VERDICT:\tPASS"),
            ("REVIEW-1", "PASS", "notes\nVERDICT: PASS"),
            ("REVIEW-1", "BLOCK", "VERDICT:BLOCK"),
            ("REVIEW-1", "CHANGES_REQUESTED", "VERDICT:PASS"),
            ("SUP-1", "PASS", "VERDICT:PASS"),
            ("ADVISORY-1", "CLEAR", "VERDICT:CLEAR"),
            ("REVIEW-1", "PASS", "ADVISORY_VERDICT: PASS"),
            ("REVIEW-1", "PASS", "\n \n"),
        )
        for role, verdict, raw_text in rejected:
            with self.subTest(role=role, verdict=verdict, raw_text=raw_text):
                meta, err = _validate_wp_receipt_payload(role, verdict, raw_text)
                self.assertIsNone(meta)
                self.assertEqual(err, "wp_receipt_binding_mismatch")
