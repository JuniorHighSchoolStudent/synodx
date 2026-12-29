"""Semantic SSOT static gate, Layer 1 primitive SSOT, and P0 drift regression tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from synodx import REPO_ROOT
from synodx.interfaces.dashboard.viewer_redaction_metrics import (
    redact_pool_quotas_for_viewer,
)
from synodx.interfaces.governance.semantic_ssot_gate import (
    audit_frontend_backend_ssot,
    audit_semantic_ssot,
)
from synodx.runtime.io_primitives import (
    atomic_write_bytes,
    canonical_digest,
    is_hex64,
    sha256_file,
)
from synodx.runtime.provenance_vocab import controller_binding, read_ref
from synodx.runtime.usage_vocab import (
    QUOTA_EXHAUSTED_STATUSES,
    QUOTA_STATUS_RANK,
    QUOTA_VIEWER_STATUSES,
)


class SemanticSsotGateTests(unittest.TestCase):
    def test_repository_semantic_ssot_gate_passes_cleanly(self) -> None:
        report = audit_semantic_ssot(REPO_ROOT)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["violations"], [])
        self.assertGreaterEqual(report["checked_vocabularies"], 20)
        self.assertLessEqual(
            report["legacy_upward_edge_count"],
            report["legacy_upward_edge_cap"],
        )

    def test_gate_blocks_duplicate_canonical_vocabulary_outside_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rogue = root / "synodx" / "policy" / "rogue_vocab.py"
            rogue.parent.mkdir(parents=True, exist_ok=True)
            rogue.write_text(
                '_ROGUE_TOKENS = ("input_tokens", "cached_input_tokens", '
                '"output_tokens", "reasoning_tokens", "total_tokens")\n',
                encoding="utf-8",
            )
            report = audit_semantic_ssot(root)
            codes = {item["code"] for item in report["violations"]}
            self.assertIn("duplicate_canonical_vocabulary", codes)

    def test_gate_blocks_function_local_union_and_subset_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rogue = root / "synodx" / "policy" / "rogue_drift.py"
            rogue.parent.mkdir(parents=True, exist_ok=True)
            rogue.write_text(
                "def helper():\n"
                "    # Missing hard_exhausted: 4-of-5 subset drift of quota_status_rank\n"
                "    stale = frozenset({'ok', 'low'}) | frozenset({'exhausted', 'unknown'})\n"
                "    return stale\n",
                encoding="utf-8",
            )
            report = audit_semantic_ssot(root)
            codes = {item["code"] for item in report["violations"]}
            self.assertIn("subset_canonical_vocabulary", codes)

    def test_gate_fails_closed_when_frontend_tier_taxonomy_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "frontend" / "src").mkdir(parents=True, exist_ok=True)
            violations = audit_frontend_backend_ssot(root)
            codes = {item["code"] for item in violations}
            self.assertIn("frontend_ssot_file_missing", codes)

    def test_resource_policy_facade_bridge_propagates_controller_binding_patch(self) -> None:
        from unittest.mock import patch
        from synodx.runtime import provenance_vocab
        from synodx.telemetry.resources import resource_policy

        sentinel = {"path": "/tmp/mock.py", "sha256": "0" * 64, "code_sha256": "1" * 64}
        with patch.object(resource_policy, "controller_binding", return_value=sentinel):
            self.assertEqual(provenance_vocab.controller_binding(lambda: None), sentinel)

    def test_probe_targets_includes_same_origin_advisory_with_formal_audit_roles(self) -> None:
        from synodx.orchestration.dispatch.seat_evidence_and_quota import _probe_targets

        wanted = [
            {"pool": "codex-pool", "model": "gpt-flag", "evidence_tier": "verified_readonly_invocation",
             "kind": "audit", "family": "openai-gpt", "tier": "tier_s1"},
            {"pool": "gemini-web-pool", "model": "carbon", "evidence_tier": "verified_readonly_invocation",
             "kind": "audit", "family": "google-gemini", "tier": "tier_s1"},
            {"pool": "gemini-web-pool", "model": "neon", "evidence_tier": "verified_readonly_invocation",
             "kind": "audit", "family": "google-gemini", "tier": "tier_s2"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            targets = _probe_targets(
                Path(tmp), wanted, now_ts=1_700_000_000, refresh_stale=False,
                exec_roles=(), audit_roles=("REVIEW-1", "SUP-1"),
                author_families=("google-gemini",), ondemand_probe=True,
                advisory_seats_enabled=True,
            )
            keys = [(t["pool"], t["model"]) for t in targets]
            self.assertIn(("gemini-web-pool", "carbon"), keys)
            self.assertNotIn(("gemini-web-pool", "neon"), keys)

    def test_gate_blocks_duplicate_hex64_regex_outside_io_primitives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rogue = root / "synodx" / "policy" / "rogue_hex.py"
            rogue.parent.mkdir(parents=True, exist_ok=True)
            rogue.write_text(
                'import re\n_HEX64 = re.compile(r"^[0-9a-f]{64}$")\n',
                encoding="utf-8",
            )
            report = audit_semantic_ssot(root)
            codes = {item["code"] for item in report["violations"]}
            self.assertIn("duplicate_hex64_regex", codes)

    def test_gate_blocks_duplicate_top_level_class_definition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("mod_a.py", "mod_b.py"):
                path = root / "synodx" / "runtime" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("class _DupStruct:\n    pass\n", encoding="utf-8")
            report = audit_semantic_ssot(root)
            codes = {item["code"] for item in report["violations"]}
            self.assertIn("duplicate_class_definition", codes)

    def test_gate_blocks_frontend_backend_config_and_route_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fe_lib = root / "frontend" / "src" / "lib"
            fe_lib.mkdir(parents=True, exist_ok=True)
            (fe_lib / "tierTaxonomy.ts").write_text(
                "export const TIER_TAXONOMY_VERSION = 99 as const;\n"
                "export const CANONICAL_AUDIT_TIERS = ['tier_s1'] as const;\n"
                "export const CANONICAL_EXEC_TIERS = ['tier_e1'] as const;\n"
                "export const GLOBAL_ONLY_CONFIG_FIELDS = new Set(['dashboard_port']);\n"
                "export const PROJECT_ONLY_CONFIG_FIELDS = new Set(['mode']);\n",
                encoding="utf-8",
            )
            (fe_lib / "ghostApi.ts").write_text(
                "export const URL = '/api/v1/nonexistent-ghost-route';\n",
                encoding="utf-8",
            )
            be_dir = root / "synodx" / "interfaces" / "api"
            be_dir.mkdir(parents=True, exist_ok=True)
            (be_dir / "routes.py").write_text(
                "ROUTES = {'/api/v1/health': None}\n",
                encoding="utf-8",
            )
            violations = audit_frontend_backend_ssot(root)
            codes = {item["code"] for item in violations}
            self.assertIn("frontend_backend_ssot_drift", codes)
            self.assertIn("frontend_unknown_api_route", codes)

    def test_p0_viewer_quota_redaction_never_downgrades_exhausted_to_unknown(self) -> None:
        self.assertEqual(QUOTA_EXHAUSTED_STATUSES, frozenset({"exhausted", "hard_exhausted"}))
        self.assertEqual(QUOTA_VIEWER_STATUSES, frozenset(QUOTA_STATUS_RANK) - {"hard_exhausted"})
        # Summary branch: pre-aggregated hard_exhausted collapses to exhausted, never unknown.
        summary_hard = redact_pool_quotas_for_viewer({
            "status": "hard_exhausted",
            "pool_count": 2,
            "low_count": 0,
            "exhausted_count": 1,
        })
        self.assertEqual(summary_hard["status"], "exhausted")
        # Pool-map branch: raw_status == "exhausted" without quota_exhausted bool still counts.
        pools_soft = redact_pool_quotas_for_viewer({
            "pools": {"pool-a": {"status": "exhausted"}},
        })
        self.assertEqual(pools_soft["status"], "exhausted")
        self.assertEqual(pools_soft["exhausted_count"], 1)

    def test_layer1_io_and_provenance_primitives(self) -> None:
        digest = canonical_digest({"b": 2, "a": 1})
        self.assertTrue(is_hex64(digest))
        self.assertFalse(is_hex64(digest.upper(), allow_upper=False))
        self.assertTrue(is_hex64(digest.upper(), allow_upper=True))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sample.bin"
            atomic_write_bytes(target, b"synodx-ssot")
            sha = sha256_file(target)
            self.assertEqual(read_ref({"path": str(target), "sha256": sha}), b"synodx-ssot")
        binding = controller_binding(canonical_digest)
        self.assertEqual(set(binding), {"path", "sha256", "code_sha256"})


if __name__ == "__main__":
    unittest.main()
