"""WP-P3-2: 派发诊断分流与五维 scheduling-evidence/1 契约回归。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.telemetry.gc import coordination_exit_orchestrator
from synodx.interfaces.cli import dispatch_audit_wave
from synodx.interfaces.governance import dispatch_governance_gate
from synodx.orchestration.dispatch import dispatch_prompt
from synodx.policy.trace import trace_unified_dto
from synodx.telemetry.watchdog import dispatch_diagnostics_offload as offload
from synodx.telemetry.watchdog.dispatch_diagnostics_offload import SCHEDULING_EVIDENCE_MAX_BYTES, build_scheduling_evidence_v1, compact_dispatch_receipt_diagnostics

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_RECEIPT = Path(__file__).resolve().parent / "fixtures" / "wp1-policy-boundary-dispatch.json"
GOVERNANCE_TOP_KEYS = (
    "schema", "status", "dispatch_id", "seats", "execution", "prompt", "output",
    "evidence_renewal", "evidence_invalidation", "verification", "auto_gc",
    "token_usage", "cost_estimate", "trellis_context",
)
GOVERNANCE_ALLOC_KEYS = (
    "tainted_families", "exec_assignments", "audit_assignments",
    "advisory_assignments", "unoccupied_audit_standbys",
)


def _json_bytes(value) -> int:
    return len(dispatch_prompt.dump_json_bytes(value))


def _make_receipt(*, large: bool = True, decision_id: str = "dsp-synthetic-001") -> dict:
    """构造治理字段完整、可选诊断膨胀块可控的合成回执夹具。"""
    blob = "diagnostic-payload-" + ("z" * 380)
    count = 60 if large else 2
    return {
        "schema": "dispatch-receipt/1",
        "status": "dispatched",
        "dispatch_id": decision_id,
        "author_families": ["family-a"],
        "seats": {
            "execution": [{
                "role": "EXEC-E1", "pool": "pool-a", "model_id": "model-a",
                "tier": "tier_e1", "family": "family-a", "profile_id": "pool-a:model-a",
            }],
            "audit": [{
                "role": "REVIEW-1", "pool": "pool-b", "model_id": "model-b",
                "tier": "tier_s1", "family": "family-b", "profile_id": "pool-b:model-b",
            }],
            "advisory": [],
        },
        "execution": {"ran_seat_role": "EXEC-E1", "exit_code": 0, "semantic_state": "ok"},
        "prompt": {"sha256": "a" * 64},
        "output": {"sha256": "b" * 64},
        "evidence_renewal": {
            "evidence_tier": "verified_isolated_write", "recorded_at": 1798017059,
            "expires_at": 1798621859, "executor_fingerprint": "f" * 64,
        },
        "evidence_invalidation": {},
        "verification": {},
        "auto_gc": {},
        "token_usage": {},
        "cost_estimate": {},
        "trellis_context": {},
        "gate_summary": {
            "disabled_pools": ["pool-disabled"],
            "deselected": [{"deselection_reason": "excluded_by_model_filter", "blob": blob}] * count,
        },
        "scheduling_decision": {
            "why": "selected",
            "uncovered_enabled_pools": [{"reason": "probe_budget_deferred", "blob": blob}] * count,
            "skipped_preferred_models": [{"reasons": ["tier_mismatch"], "blob": blob}] * count,
        },
        "package_routing": {"candidates": [{"blob": blob}] * count},
        "allocation": {
            "tainted_families": ["family-a"],
            "exec_assignments": {"EXEC-E1": {
                "pool": "pool-a", "model_id": "model-a", "tier": "tier_e1",
                "family": "family-a", "profile_id": "pool-a:model-a",
            }},
            "audit_assignments": {"REVIEW-1": {
                "pool": "pool-b", "model_id": "model-b", "tier": "tier_s1",
                "family": "family-b", "profile_id": "pool-b:model-b",
            }},
            "advisory_assignments": [],
            "unoccupied_audit_standbys": [],
            "selection_diagnostics": {"filtered_out": [blob] * count},
            "package_routing": {"candidates": [blob] * count},
        },
        "selection_diagnostics": {"filtered_out": [blob] * count},
        "retests": [{"blob": blob}] * count,
        "skipped": {"probe_or_evidence": [{"reason": "probe_budget_deferred", "blob": blob}] * count},
        "uncovered_enabled_pools": [{"reason": "probe_budget_deferred", "blob": blob}] * count,
    }


def _governance_signature(payload) -> tuple:
    """三类权威治理判定的可比较指纹。"""
    seats = json.dumps(list(dispatch_governance_gate._seat_entries([payload])),
                       sort_keys=True, default=str)
    return (
        dispatch_governance_gate._exec_consistent(payload),
        seats,
        tuple(sorted(dispatch_governance_gate.extract_author_taint_families(payload))),
        dispatch_audit_wave._validate_author_receipt_payload(payload, "raw-dispatch.json", None),
    )


def _assert_governance_preserved(test: unittest.TestCase, before: dict, after: dict) -> None:
    for key in GOVERNANCE_TOP_KEYS:
        test.assertEqual(after.get(key), before.get(key), f"top-level governance key drifted: {key}")
    test.assertEqual(after["scheduling_decision"]["why"], before["scheduling_decision"]["why"])
    test.assertEqual(after["gate_summary"]["disabled_pools"], before["gate_summary"]["disabled_pools"])
    for key in GOVERNANCE_ALLOC_KEYS:
        test.assertEqual(after["allocation"].get(key), before["allocation"].get(key),
                         f"allocation governance key drifted: {key}")


class SchedulingEvidenceOffloadTests(unittest.TestCase):
    def test_real_receipt_reduction_dump_and_governance_equivalence(self):
        self.assertTrue(REAL_RECEIPT.is_file(), f"missing real receipt: {REAL_RECEIPT}")
        original = json.loads(REAL_RECEIPT.read_text(encoding="utf-8"))
        decision_id = "dsp-01bd7b0b328f"
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            compacted = compact_dispatch_receipt_diagnostics(
                original, runtime_root=runtime_root, decision_id=decision_id)
            before_bytes, after_bytes = _json_bytes(original), _json_bytes(compacted)
            reduction = 1.0 - after_bytes / before_bytes
            self.assertGreaterEqual(reduction, 0.70, f"reduction only {reduction:.3f}")

            dump_path = runtime_root / "dispatch-dumps" / f"{decision_id}.json"
            self.assertTrue(dump_path.is_file())
            raw = dump_path.read_bytes()
            ref = compacted["diagnostics_ref"]
            self.assertEqual(ref["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(ref["bytes"], len(raw))
            self.assertEqual(ref["runtime_rel_path"], f".runtime/dispatch-dumps/{decision_id}.json")
            self.assertEqual(compacted["scheduling_evidence"]["full_diagnostics_ref"], ref)

            _assert_governance_preserved(self, original, compacted)
            self.assertEqual(_governance_signature(original), _governance_signature(compacted))

            conflict_before = copy.deepcopy(original)
            conflict_after = copy.deepcopy(compacted)
            conflict_before["execution"]["ran_seat_role"] = "EXEC-E2"
            conflict_after["execution"]["ran_seat_role"] = "EXEC-E2"
            self.assertFalse(dispatch_governance_gate._exec_consistent(conflict_after))
            self.assertFalse(dispatch_audit_wave._validate_author_receipt_payload(
                conflict_after, "raw-dispatch.json", None)[0])
            self.assertEqual(_governance_signature(conflict_before), _governance_signature(conflict_after))

    def test_synthetic_large_receipt_also_compacts(self):
        original = _make_receipt(large=True)
        with tempfile.TemporaryDirectory() as tmp:
            compacted = compact_dispatch_receipt_diagnostics(
                original, runtime_root=Path(tmp) / ".runtime", decision_id="dsp-synthetic-001")
            self.assertGreaterEqual(1.0 - _json_bytes(compacted) / _json_bytes(original), 0.70)
            _assert_governance_preserved(self, original, compacted)
            self.assertEqual(_governance_signature(original), _governance_signature(compacted))
            self.assertEqual(compacted["retests"], [])
            self.assertEqual(compacted["retests_summary"], 60)
            self.assertEqual(compacted["gate_summary"]["deselected"], [])
            self.assertEqual(compacted["gate_summary"]["deselected_count"], 60)
            self.assertEqual(compacted["package_routing"]["candidates"], [])
            self.assertEqual(compacted["package_routing"]["candidates_count"], 60)
            self.assertNotIn("selection_diagnostics", compacted["allocation"])
            self.assertNotIn("package_routing", compacted["allocation"])

    def test_small_receipt_stays_inline_with_zero_disk_writes(self):
        original = _make_receipt(large=False)
        self.assertLessEqual(_json_bytes(original), 16384)
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            compacted = compact_dispatch_receipt_diagnostics(
                original, runtime_root=runtime_root, decision_id="dsp-small-001")
            self.assertFalse(runtime_root.exists(), "small receipt must not touch disk")
            self.assertNotIn("diagnostics_ref", compacted)
            self.assertNotIn("diagnostics_offload_error", compacted)
            self.assertEqual(compacted["selection_diagnostics"], original["selection_diagnostics"])
            self.assertEqual(compacted["retests"], original["retests"])
            self.assertEqual(_governance_signature(original), _governance_signature(compacted))
            self.assertIsNone(compacted["scheduling_evidence"]["full_diagnostics_ref"])

    def test_evidence_budget_trim_and_core_fail_closed(self):
        digest = "sha256:" + "e" * 64
        ref = {"runtime_rel_path": ".runtime/dispatch-dumps/dec-budget.json",
               "sha256": "f" * 64, "bytes": 4096}
        payload = {
            "selected": {"pool_id": "pool-a", "tier": "tier_s1", "origin_family": "family-a"},
            "reason_code": "selected",
            "author_families": [f"author-family-{i:03d}" for i in range(40)],
            "seats": {"audit": [{"origin_family": f"audit-family-{i:03d}"} for i in range(40)]},
            "policy_basis": {
                "effective_policy_digest": digest, "cost_balance_mode": "free_first_weighted",
                "pool_gate_allowed": True, "pool_weight": 0.9, "min_tier_required": "tier_s1",
            },
            "ranking_factors": {"cost_score": 0.92, "quality_prior_score": 0.88,
                               "recent_first_pass_rate": 0.85, "cooldown_active": False,
                               "aimd_available_slots": 2},
            "capability_basis": {"evidence_tier": "verified_readonly_invocation",
                                "verified_at": "2026-12-25T10:00:00Z",
                                "ttl_remaining_sec": 597600, "fingerprint_match": True},
            "rejected_summary": [{"reason_code": f"reason_code_{i}", "count": i + 1} for i in range(8)],
        }
        ev = build_scheduling_evidence_v1(payload, decision_id="dec-budget-001",
                                          role_slot="REVIEW-1", full_diagnostics_ref=ref)
        self.assertLessEqual(_json_bytes(ev), SCHEDULING_EVIDENCE_MAX_BYTES)
        self.assertTrue(ev["truncated"])
        self.assertEqual(ev["schema"], "scheduling-evidence/1")
        self.assertEqual(ev["decision_id"], "dec-budget-001")
        self.assertEqual(ev["role_slot"], "REVIEW-1")
        self.assertEqual(ev["selected"], payload["selected"])
        self.assertEqual(ev["policy_basis"]["effective_policy_digest"], digest)
        self.assertEqual(ev["full_diagnostics_ref"], ref)
        self.assertTrue(ev["family_isolation_basis"]["disjoint_proven"])

        overlapping = copy.deepcopy(payload)
        overlapping["seats"]["audit"][0]["origin_family"] = "author-family-000"
        ev_overlap = build_scheduling_evidence_v1(overlapping, decision_id="dec-budget-001",
                                                  role_slot="REVIEW-1", full_diagnostics_ref=ref)
        self.assertFalse(ev_overlap["family_isolation_basis"]["disjoint_proven"])

        core_overflow = copy.deepcopy(payload)
        core_overflow["policy_basis"]["effective_policy_digest"] = "sha256:" + "d" * 2200
        with self.assertRaisesRegex(ValueError, "scheduling_evidence_core_exceeds_budget"):
            build_scheduling_evidence_v1(core_overflow, decision_id="dec-budget-002",
                                         role_slot="REVIEW-1", full_diagnostics_ref=ref)

    def test_l5_truncated_vs_l2_projection_roundtrip(self):
        ref = {"runtime_rel_path": ".runtime/dispatch-dumps/dec-cross-001.json",
               "sha256": "c" * 64, "bytes": 2048}
        payload = {
            "selected": {"pool_id": "pool-b", "tier": "tier_s1", "origin_family": "family-b"},
            "reason_code": "free_first_weighted_selected",
            "author_families": ["family-a"] + [f"author-{i:03d}" for i in range(30)],
            "seats": {"audit": [{"origin_family": "family-c"}]
                      + [{"origin_family": f"audit-{i:03d}"} for i in range(30)]},
            "policy_basis": {"effective_policy_digest": "sha256:" + "a" * 64,
                             "cost_balance_mode": "free_first_weighted",
                             "pool_gate_allowed": True, "pool_weight": 1.0,
                             "min_tier_required": "tier_s1"},
            "ranking_factors": {"cost_score": 0.92, "quality_prior_score": 0.88,
                                "recent_first_pass_rate": 0.85, "cooldown_active": False,
                                "aimd_available_slots": 2},
            "capability_basis": {"evidence_tier": "verified_readonly_invocation",
                                "verified_at": "2026-12-25T10:00:00Z",
                                "ttl_remaining_sec": 597600, "fingerprint_match": True},
            "rejected_summary": [{"reason_code": "pool_gate_disabled", "count": 2},
                                 {"reason_code": "tainted_origin_family", "count": 1}],
        }
        l5 = build_scheduling_evidence_v1(payload, decision_id="dec-cross-001",
                                          role_slot="REVIEW-1", full_diagnostics_ref=ref)
        self.assertLessEqual(_json_bytes(l5), SCHEDULING_EVIDENCE_MAX_BYTES)
        self.assertTrue(l5["truncated"])
        l2 = trace_unified_dto.project_scheduling_evidence(l5)
        self.assertIsNotNone(l2)
        self.assertFalse(l2["truncated"])
        self.assertEqual(l2["decision_id"], l5["decision_id"])
        self.assertEqual(l2["role_slot"], l5["role_slot"])
        self.assertEqual(l2["selected"], l5["selected"])
        self.assertEqual(l2["policy_basis"], l5["policy_basis"])
        self.assertEqual(l2["family_isolation_basis"]["disjoint_proven"],
                         l5["family_isolation_basis"]["disjoint_proven"])
        self.assertEqual(l2["reason_code"], l5["reason_code"])
        self.assertEqual(l2["rejected_summary"], l5["rejected_summary"])
        self.assertEqual(l2["full_diagnostics_ref"], l5["full_diagnostics_ref"])

    def test_invalid_decision_id_and_write_failure_fail_closed(self):
        original = _make_receipt(large=True)
        for bad_id in ("../x", "dec\nnewline", "dec\x00ctrl", "dec/child"):
            with self.subTest(decision_id=bad_id):
                with self.assertRaises(ValueError):
                    build_scheduling_evidence_v1(original, decision_id=bad_id, role_slot="EXEC-E1")
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ValueError):
                        compact_dispatch_receipt_diagnostics(
                            original, runtime_root=Path(tmp) / ".runtime", decision_id=bad_id)

        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            with mock.patch.object(coordination_exit_orchestrator,
                                   "offload_scheduling_diagnostics", side_effect=OSError("disk full")):
                result = compact_dispatch_receipt_diagnostics(
                    original, runtime_root=runtime_root, decision_id="dsp-write-fail")
            self.assertIn("diagnostics_offload_error", result)
            self.assertNotIn("diagnostics_ref", result)
            _assert_governance_preserved(self, original, result)
            self.assertEqual(_governance_signature(original), _governance_signature(result))
            self.assertIsNone(result["scheduling_evidence"]["full_diagnostics_ref"])
            self.assertFalse(runtime_root.exists())

    def test_each_inflation_block_recoverable_from_dump(self):
        """逐分流字段原文可恢复性：顶层 package_routing 无 allocation 副本时亦 100% 还原。"""
        top_keys = {key for container, key in offload._INFLATION_BLOCKS if not container}
        self.assertTrue(top_keys.issubset(set(coordination_exit_orchestrator.DIAGNOSTIC_KEYS)))
        blob = "diagnostic-payload-" + ("q" * 380)
        payload = _make_receipt(large=False)
        payload.pop("package_routing", None)
        payload["allocation"].pop("package_routing", None)
        payload["package_routing"] = {"candidates": [{"blob": blob}] * 50}
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            decision_id = "dsp-top-pkg-only"
            compacted = compact_dispatch_receipt_diagnostics(
                payload, runtime_root=runtime_root, decision_id=decision_id)
            self.assertIn("diagnostics_ref", compacted)
            dump = json.loads((runtime_root / "dispatch-dumps" / f"{decision_id}.json")
                              .read_text(encoding="utf-8"))
            for key in top_keys:
                self.assertEqual(dump.get(key), payload.get(key), f"lost top-level block: {key}")
            self.assertEqual(compacted["package_routing"]["candidates"], [])
            self.assertEqual(compacted["package_routing"]["candidates_count"], 50)
            self.assertEqual(_governance_signature(payload), _governance_signature(compacted))

    def test_offload_and_compact_serialize_set_and_frozenset_deterministically(self):
        """现场缺陷回归：DIAGNOSTIC_KEYS 含 set/frozenset 时确定性转存且不崩。"""
        decision_id = "dsp-frozenset-offload"
        payload = _make_receipt(large=True, decision_id=decision_id)
        payload["allocation"]["families"] = frozenset({"family-z", "family-a"})
        payload["selection_diagnostics"]["candidate_pools"] = {"pool-b", "pool-a"}
        self.assertGreater(offload._inflation_bytes(payload), 16384)
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            dump_path = runtime_root / "dispatch-dumps" / f"{decision_id}.json"
            direct_ref = coordination_exit_orchestrator.offload_scheduling_diagnostics(
                payload, runtime_root=runtime_root, decision_id=decision_id)
            self.assertTrue(dump_path.is_file())
            direct_raw = dump_path.read_bytes()
            direct_dump = json.loads(direct_raw.decode("utf-8"))
            self.assertEqual(direct_dump["allocation"]["families"], ["family-a", "family-z"])
            self.assertEqual(direct_dump["selection_diagnostics"]["candidate_pools"],
                             ["pool-a", "pool-b"])
            self.assertEqual(direct_ref["runtime_rel_path"],
                             f".runtime/dispatch-dumps/{decision_id}.json")
            self.assertEqual(direct_ref["sha256"], hashlib.sha256(direct_raw).hexdigest())
            self.assertEqual(direct_ref["bytes"], len(direct_raw))

            compacted = compact_dispatch_receipt_diagnostics(
                payload, runtime_root=runtime_root, decision_id=decision_id)
            self.assertNotIn("diagnostics_offload_error", compacted)
            ref = compacted["diagnostics_ref"]
            raw = dump_path.read_bytes()
            self.assertEqual(ref["runtime_rel_path"],
                             f".runtime/dispatch-dumps/{decision_id}.json")
            self.assertEqual(ref["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(ref["bytes"], len(raw))
            dump = json.loads(raw.decode("utf-8"))
            self.assertEqual(dump["allocation"]["families"], ["family-a", "family-z"])
            self.assertEqual(dump["selection_diagnostics"]["candidate_pools"], ["pool-a", "pool-b"])
            self.assertEqual(dump, direct_dump)
            _assert_governance_preserved(self, payload, compacted)

    def test_path_escape_via_symlink_rejected(self):
        original = _make_receipt(large=True)
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / ".runtime"
            runtime_root.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            try:
                os.symlink(outside, runtime_root / "dispatch-dumps", target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable on this host")
            with self.assertRaises(ValueError):
                compact_dispatch_receipt_diagnostics(
                    original, runtime_root=runtime_root, decision_id="dsp-escape")


if __name__ == "__main__":
    unittest.main()
