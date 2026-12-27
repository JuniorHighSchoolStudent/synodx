import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command
from synodx.interfaces.governance import dispatch_governance_gate as gate
from synodx.policy.config import layered_config_manager as lcm
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from tests.test_work_package_governance_gate import _WpSlice


def _cand(pool, model, family, tier, *, rank=1):
    tier_rank = {"tier_s1": 3, "tier_s": 2, "tier_e1": 1, "tier_e2": 0}.get(tier, 0)
    return {
        "backend_pool_id": pool,
        "exact_model_id": model,
        "model_id": model,
        "profile_id": f"{pool}:{model}",
        "origin_family": family,
        "capability_tier": tier,
        "tier": tier,
        "capability_rank": tier_rank,
        "generation_rank": rank,
        "permission_set_id": "readonly_zero_shell_zero_write",
        "evidence_tier": "verified_readonly_invocation",
        "handshake_passed": True,
        "available": True,
        "quota_exhausted": False,
        "credit_multiplier": 0.0,
        "expires_at": 9999999999,
    }


def _exec_cand(pool, model, family):
    c = _cand(pool, model, family, "tier_s")
    c["permission_set_id"] = "verified_isolated_worktree_write"
    c["evidence_tier"] = "verified_isolated_write"
    return c


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def _policy_effective(*, strategy="advisory_plus_1r1s", enabled=True, count=1,
                      min_r=1, min_s=1, fallback=("tier_s",)):
    return {
        "audit_quorum_shortage_strategy": strategy,
        "advisory_seats_enabled": enabled,
        "advisory_seat_count": count,
        "quorum_shortage_min_reviewers": min_r,
        "quorum_shortage_min_supervisors": min_s,
        "degraded_audit_fallback_tiers": list(fallback),
    }


def _gate_ctx(root, *, digest="pol-1", anchor="a" * 40, slice_id="slice-1",
              all_rec=None, ref_ts=1000):
    return {
        "request_dir": root, "repo_root": root,
        "manifest": {"slice_id": slice_id},
        "effective_digest": digest, "expected_anchor": anchor,
        "allow_manual": False, "disabled_pools": set(),
        "all_rec": all_rec or [], "ref_ts": ref_ts,
    }


def _real_advisory_receipt(root, *, role="ADVISORY-1", family="fam-a",
                           pool="p-a", model="m-a", tier="tier_s1",
                           verdict="PASS", disposition=None, prefix="adv",
                           digest="pol-1"):
    """Write a real raw output + dispatch-receipt/1 + wp-audit-receipt/1."""
    raw = f"{'ADVISORY_VERDICT' if role.startswith('ADVISORY') else 'VERDICT'}: {verdict}\n".encode()
    raw_rel = f"evidence/{prefix}-raw.txt"
    _write_bytes(root / raw_rel, raw)
    raw_sha = _sha(raw)
    task_rel = f"tasks/{prefix}-task.md"
    task_bytes = b"Read-only audit task.\n"
    _write_bytes(root / task_rel, task_bytes)
    seat = {"role": role, "pool": pool, "model_id": model, "family": family,
            "tier": tier, "profile_id": f"{pool}:{model}"}
    dispatch_rel = f"evidence/{prefix}-dispatch.json"
    _write_json(root / dispatch_rel, {
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit", "mode": "ask",
        "status": "dispatched",
        "prompt": {"task_file": task_rel, "sha256": _sha(task_bytes),
                   "bytes": len(task_bytes)},
        "execution": {"exit_code": 0, "semantic_state": "ok", "executed_seat": seat},
        "output": {"file": raw_rel, "bytes": len(raw), "sha256": raw_sha},
    })
    wp_rel = f"evidence/{prefix}-wp.json"
    wp = {"schema": "wp-audit-receipt/1", "slice_id": "slice-1", "wp_id": "WP-1",
          "code_anchor_commit": "a" * 40, "effective_policy_digest": digest,
          "seat": seat, "tier": tier, "voting_weight": 0, "advisory_only": True,
          "verdict": verdict, "open_blockers": 0,
          "raw_receipt_path": raw_rel, "raw_receipt_sha256": raw_sha,
          "audit_dispatch_receipt_path": dispatch_rel}
    if disposition:
        wp["disposition"] = disposition
    _write_json(root / wp_rel, wp)
    item = {"seat": role, "receipt_path": wp_rel, "pool": pool, "model_id": model,
            "family": family, "tier": tier, "profile_id": f"{pool}:{model}",
            "evidence_tier": "verified_readonly_invocation", "handshake_passed": True,
            "expires_at": 9999999999, "available": True, "quota_exhausted": False}
    if disposition:
        item["disposition"] = disposition
    return item, dispatch_rel


def _shortage_snapshot(root, candidates, *, tainted, decision_id, digest=None,
                       expired=False, ref="snap.json"):
    rows = [dict(c) for c in candidates]
    for row in rows:
        row.setdefault("model_id", row.get("exact_model_id"))
    digest = digest or cda._snapshot_digest(rows, list(tainted))
    snap = {"capability_snapshot_digest": digest,
            "allocation_decision_id": decision_id,
            "tainted_families": list(tainted), "candidates": rows,
            "expires_at": 999 if expired else 9999999999}
    _write_json(root / ref, snap)
    return snap, digest


def _shortage_att(*, digest, decision_id, strategy="advisory_plus_1r1s",
                  eff_quorum=(1, 1), snap_ref="snap.json", floor=None,
                  degraded_seats=None, degraded_fallback=None,
                  policy_digest="pol-1"):
    att = {"wp_id": "WP-1", "effective_policy_digest": policy_digest,
           "capability_snapshot_ref": snap_ref,
           "capability_snapshot_digest": digest,
           "allocation_decision_id": decision_id,
           "strategy": strategy, "effective_quorum": list(eff_quorum)}
    if floor is not None:
        att["shortage_floor_quorum"] = list(floor)
    if degraded_seats is not None:
        att["degraded_seats"] = degraded_seats
    if degraded_fallback is not None:
        att["degraded_fallback_tiers"] = list(degraded_fallback)
    return att


def _e2e_shortage_allocation(strategy, degraded_tier=None):
    cands = [
        _exec_cand("p-exec", "m-exec", "fam-exec"),
        _cand("p-exec-s1", "m-exec-s1", "fam-exec", "tier_s1"),
        _cand("p-a", "m-a", "fam-a", "tier_s1"),
        _cand("p-b", "m-b", "fam-b", "tier_s1"),
    ]
    fallback = ("tier_s",)
    if degraded_tier:
        cands.append(_cand("p-c", "m-c", "fam-c", degraded_tier))
        fallback = ("tier_s", "tier_e1")
    res = cda.allocate_diverse_topology(
        cands, exec_roles=("EXEC-E2",),
        audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
        audit_role_min_rank={"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
        audit_quorum_shortage_strategy=strategy,
        degraded_audit_fallback_tiers=fallback,
        advisory_seats_enabled=True, advisory_seat_count=1)
    return cands, res, fallback


def _e2e_seat_record(fx, wp_id, role, candidate, index):
    pool = candidate["backend_pool_id"]
    model = candidate["model_id"]
    family = candidate["origin_family"]
    tier = candidate.get("tier") or candidate.get("capability_tier")
    record = fx.create_audit_seat(
        wp_id, role, family, idx=index, pool=pool, model=model)
    if tier != "tier_s1":
        record["wp_receipt"]["seat"]["tier"] = tier
        record["dispatch_receipt"]["execution"]["executed_seat"]["tier"] = tier
        record["seat_entry"]["tier"] = tier
        _write_json(fx.request / record["dispatch_path"],
                    record["dispatch_receipt"])
    return record


def _e2e_configure_wp(fx, records):
    wp_id = "WP-1"
    sup = next(r for r in records if r["role"].startswith("SUP"))
    wp_cfg = {
        "audit_seats": [r["seat_entry"] for r in records],
        "consumes_contracts": [],
        "process_supervision": [{
            "stage": "implementation",
            "covered_commits": list(fx.wp_commits.get(wp_id, [])),
            "audit_receipt_path": sup["wp_receipt_path"],
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True, "expires_at": 9999999999,
            "available": True, "quota_exhausted": False,
        }],
    }
    fx.wps[wp_id] = wp_cfg
    return wp_cfg


def _e2e_write_advisory_receipt(fx, advisory, index=1):
    role = advisory["role"]
    pool = advisory["backend_pool_id"]
    model = advisory["model_id"]
    family = advisory["origin_family"]
    tier = "tier_s1"
    raw_rel = f"evidence/audits/raw-advisory-{index}.txt"
    raw = b"ADVISORY_VERDICT: PASS\n"
    _write_bytes(fx.request / raw_rel, raw)
    raw_sha = _sha(raw)
    task_rel = "tasks/advisory-task.md"
    task_bytes = b"Read-only advisory audit task.\n"
    _write_bytes(fx.request / task_rel, task_bytes)
    dispatch_rel = f"evidence/audits/dispatch-advisory-{index}.json"
    executed = {
        "role": role, "pool": pool, "model_id": model, "family": family,
        "tier": tier, "profile_id": advisory.get("profile_id") or f"{pool}:{model}",
        "voting_weight": 0, "advisory_only": True,
    }
    _write_json(fx.request / dispatch_rel, {
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit",
        "mode": "ask", "status": "dispatched",
        "prompt": {"task_file": task_rel, "sha256": _sha(task_bytes),
                   "bytes": len(task_bytes)},
        "execution": {"exit_code": 0, "semantic_state": "ok",
                      "executed_seat": executed},
        "output": {"file": raw_rel, "bytes": len(raw), "sha256": raw_sha},
    })
    wp_rel = f"evidence/audits/wp-audit-advisory-{index}.json"
    fields = {
        "role": role, "pool": pool, "model": model,
        "slice_id": fx.slice_id, "wp_id": "WP-1",
        "code_anchor": fx.anchor, "tier": tier,
    }
    args = argparse.Namespace(
        wp_audit_receipt=str(fx.request / wp_rel),
        receipt=str(fx.request / dispatch_rel))
    dispatch_command._write_wp_audit_receipt(
        args, fx.request, fields, family, fx.digest, _sha(task_bytes),
        fx.request / raw_rel, raw_sha, executed, "PASS")
    item = {
        "seat": role, "audit_receipt_path": wp_rel, "pool": pool,
        "model_id": model, "family": family, "tier": tier,
        "evidence_tier": "verified_readonly_invocation",
        "handshake_passed": True, "expires_at": 9999999999,
        "available": True, "quota_exhausted": False,
    }
    return item, wp_rel


def _run_advisory_shortage_e2e(root, strategy, degraded_tier=None):
    fx = _WpSlice(root, quorum=(2, 1))
    fx.add_wp_commit("WP-1", "fam-exec",
                     writes={"synodx/wp1.py": "VALUE = 1\n"})
    cands, alloc, fallback = _e2e_shortage_allocation(
        strategy, degraded_tier)
    records = [
        _e2e_seat_record(fx, "WP-1", role, cand, idx)
        for idx, (role, cand) in enumerate(
            sorted(alloc["audit_assignments"].items()), 1)]
    _e2e_configure_wp(fx, records)
    extra = {
        "audit_quorum_shortage_strategy": strategy,
        "advisory_seats_enabled": True, "advisory_seat_count": 1,
        "quorum_shortage_min_reviewers": 1,
        "quorum_shortage_min_supervisors": 1,
        "degraded_audit_fallback_tiers": list(fallback),
        "audit_role_min_tiers": {
            "REVIEW-1": "tier_s1", "REVIEW-2": "tier_s1",
            "SUP-1": "tier_s1",
        },
    }
    manifest = fx.prepare_common(config_extra=extra)
    adv = alloc["advisory_assignments"][0]
    adv_item, wp_rel = _e2e_write_advisory_receipt(fx, adv)
    wp_receipt = json.loads((fx.request / wp_rel).read_text(encoding="utf-8"))
    qsr = alloc["quorum_shortage_resolution"]
    snap_ref = "evidence/capability-snapshot.json"
    _snap, snap_digest = _shortage_snapshot(
        fx.request, cands, tainted=qsr["tainted_families"],
        decision_id=qsr["allocation_decision_id"], ref=snap_ref)
    att = _shortage_att(
        digest=snap_digest, decision_id=qsr["allocation_decision_id"],
        strategy=strategy, eff_quorum=tuple(qsr["effective_quorum"]),
        snap_ref=snap_ref, floor=qsr["shortage_floor_quorum"],
        degraded_seats=qsr["degraded_seats"],
        degraded_fallback=list(fallback), policy_digest=fx.digest)
    wp_cfg = manifest["work_packages"]["WP-1"]
    wp_cfg["advisory_audit_seats"] = [adv_item]
    wp_cfg["quorum_shortage_attestation"] = att
    result = fx.verify(manifest, now_ts=2000)
    return result, wp_receipt, adv


class TestAdvisorySeatsAndQuorumShortage(unittest.TestCase):
    def _two_s1_pool(self, *, extra_tier=None):
        cands = [
            _exec_cand("p-exec", "m-exec", "fam-exec"),
            _cand("p-exec-s1", "m-exec-s1", "fam-exec", "tier_s1"),
            _cand("p-a", "m-a", "fam-a", "tier_s1"),
            _cand("p-b", "m-b", "fam-b", "tier_s1"),
        ]
        if extra_tier:
            cands.append(_cand("p-c", "m-c", "fam-c", extra_tier))
        return cands

    def test_advisory_plus_1r1s_default_2_1_to_1_1(self):
        res = cda.allocate_diverse_topology(
            self._two_s1_pool(),
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            advisory_seats_enabled=True,
            advisory_seat_count=1,
        )
        qsr = res["quorum_shortage_resolution"]
        self.assertTrue(qsr["triggered"])
        self.assertEqual(qsr["configured_quorum"], [2, 1])
        self.assertEqual(qsr["effective_quorum"], [1, 1])
        self.assertEqual(qsr["available_untainted_s1_families"], 2)
        self.assertEqual(qsr["tainted_families"], ["fam-exec"])
        self.assertEqual(len(res["advisory_assignments"]), 1)
        adv = res["advisory_assignments"][0]
        self.assertEqual((adv["role"], adv["origin_family"], adv["tier"]),
                         ("ADVISORY-1", "fam-exec", "tier_s1"))
        self.assertEqual(adv["voting_weight"], 0)
        self.assertTrue(adv["advisory_only"])

    def test_no_healthy_unassigned_s1_advisory_holds(self):
        cands = [
            _exec_cand("p-exec", "m-exec", "fam-exec"),
            _cand("p-a", "m-a", "fam-a", "tier_s1"),
            _cand("p-b", "m-b", "fam-b", "tier_s1"),
        ]
        with self.assertRaises(cda.AllocationHoldError):
            cda.allocate_diverse_topology(
                cands,
                exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_quorum_shortage_strategy="advisory_plus_1r1s",
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )

    def test_advisory_plus_1r1s_custom_3_1_floor_2_1(self):
        cands = self._two_s1_pool(extra_tier="tier_s1")
        res = cda.allocate_diverse_topology(
            cands,
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "REVIEW-3", "SUP-1"),
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            quorum_shortage_min_reviewers=2,
            quorum_shortage_min_supervisors=1,
            advisory_seats_enabled=True,
            advisory_seat_count=1,
        )
        qsr = res["quorum_shortage_resolution"]
        self.assertEqual(qsr["configured_quorum"], [3, 1])
        self.assertEqual(qsr["effective_quorum"], [2, 1])
        self.assertEqual(qsr["shortage_floor_quorum"], [2, 1])

    def test_advisory_plus_1r1s_below_floor_holds(self):
        with self.assertRaises(cda.AllocationHoldError):
            cda.allocate_diverse_topology(
                self._two_s1_pool(),
                exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "REVIEW-3", "SUP-1"),
                audit_quorum_shortage_strategy="advisory_plus_1r1s",
                quorum_shortage_min_reviewers=2,
                quorum_shortage_min_supervisors=1,
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )

    def test_degraded_default_tier_s_allows_tier_s_rejects_tier_e1(self):
        s1_floors = {"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3}
        res = cda.allocate_diverse_topology(
            self._two_s1_pool(extra_tier="tier_s"),
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_role_min_rank=s1_floors,
            audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
            advisory_seats_enabled=True,
            advisory_seat_count=1,
        )
        qsr = res["quorum_shortage_resolution"]
        self.assertTrue(qsr["degraded_audit_tier"])
        self.assertEqual(qsr["degraded_seats"][0]["tier"], "tier_s2")
        self.assertEqual(qsr["available_untainted_s1_families"], 2)
        adv = res["advisory_assignments"][0]
        self.assertEqual(adv["origin_family"], "fam-exec")
        self.assertEqual(adv["voting_weight"], 0)
        self.assertTrue(adv["advisory_only"])

        with self.assertRaises(cda.AllocationHoldError):
            cda.allocate_diverse_topology(
                self._two_s1_pool(extra_tier="tier_e1"),
                exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_role_min_rank=s1_floors,
                audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )

    def test_degraded_custom_tier_e1_allowed_and_tier_e2_rejected(self):
        res = cda.allocate_diverse_topology(
            self._two_s1_pool(extra_tier="tier_e1"),
            exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
            degraded_audit_fallback_tiers=("tier_s", "tier_e1"),
            advisory_seats_enabled=True,
            advisory_seat_count=1,
        )
        self.assertEqual(res["quorum_shortage_resolution"]["degraded_seats"][0]["tier"], "tier_e1")

        with self.assertRaises(ValueError):
            cda.allocate_diverse_topology(
                self._two_s1_pool(extra_tier="tier_e2"),
                exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
                degraded_audit_fallback_tiers=("tier_s", "tier_e2"),
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )

    def test_strict_hold_and_disabled_advisory_hold(self):
        for kwargs in (
            {"audit_quorum_shortage_strategy": "strict_hold", "advisory_seats_enabled": True, "advisory_seat_count": 1},
            {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "advisory_seats_enabled": False, "advisory_seat_count": 1},
            {"audit_quorum_shortage_strategy": "advisory_plus_1r1s", "advisory_seats_enabled": True, "advisory_seat_count": 0},
        ):
            with self.assertRaises(cda.AllocationHoldError):
                cda.allocate_diverse_topology(
                    self._two_s1_pool(),
                    exec_roles=("EXEC-E2",),
                    audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                    **kwargs,
                )

    def test_gate_shortage_attestation_forged_and_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [
                _cand("p-a", "m-a", "fam-a", "tier_s1"),
                _cand("p-b", "m-b", "fam-b", "tier_s1"),
                _cand("p-c", "m-c", "fam-c", "tier_s1"),
            ]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            ctx = _gate_ctx(root)
            effective = _policy_effective()
            adv_records = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                            "voting_weight": 0, "valid": True}]
            att = _shortage_att(digest=digest, decision_id="dec-123")

            # 3 qualified s1 families in snapshot -> forged (gate recomputes >= conf quorum).
            violations = []
            res = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), [], adv_records,
                {"effective": effective}, set(), ctx, violations)
            self.assertIsNone(res)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

            # Only 2 s1 families in snapshot -> valid. The decision id must be
            # the deterministic value recomputed from the real selected profiles.
            _snap, digest = _shortage_snapshot(
                root, cands[:2], tainted=[], decision_id="dec-123")
            formal = ["p-a:m-a", "p-b:m-b"]
            real_id = cda._decision_id(digest, "advisory_plus_1r1s", [1, 1], formal)
            _snap, digest = _shortage_snapshot(
                root, cands[:2], tainted=[], decision_id=real_id)
            att = _shortage_att(digest=digest, decision_id=real_id)
            audit = [{"seat": {"role": "REVIEW-1", "tier": "tier_s1",
                               "profile_id": "p-a:m-a"},
                      "valid": True}]
            adv_real = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                         "voting_weight": 0, "valid": True,
                         "profile_id": "p-b:m-b"}]
            violations2 = []
            res2 = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), audit, adv_real,
                {"effective": effective}, set(), ctx, violations2)
            self.assertEqual(res2, (1, 1))
            self.assertEqual(violations2, [])

            # Tampered digest -> rejected.
            violations3 = []
            att_bad = {**att, "capability_snapshot_digest": "tampered"}
            gate._verify_quorum_shortage_attestation(
                att_bad, "WP-1", (2, 1), [], adv_records,
                {"effective": effective}, set(), ctx, violations3)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations3))

            # Cross-WP reuse -> rejected.
            violations4 = []
            gate._verify_quorum_shortage_attestation(
                att, "WP-2", (2, 1), [], adv_records,
                {"effective": effective}, set(), ctx, violations4)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations4))

    def test_gate_rejects_snapshot_extra_self_reported_tainted_family(self):
        """3 qualified tier_s1 families must not pass by self-reporting an extra taint."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [
                _cand("p-a", "m-a", "fam-a", "tier_s1"),
                _cand("p-b", "m-b", "fam-b", "tier_s1"),
                _cand("p-c", "m-c", "fam-c", "tier_s1"),
            ]
            snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            # Forge an extra tainted family that is NOT in the authoritative set.
            snap["tainted_families"] = ["fam-forged"]
            _write_json(root / "snap.json", snap)
            att = _shortage_att(digest=digest, decision_id="dec-123")
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                    "voting_weight": 0, "valid": True}]
            violations = []
            res = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), [], adv,
                {"effective": _policy_effective()}, set(), _gate_ctx(root), violations)
            self.assertIsNone(res)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

    def test_gate_rejects_fabricated_allocation_decision_id(self):
        """A fictitious allocation_decision_id in both manifest and snapshot is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [
                _cand("p-a", "m-a", "fam-a", "tier_s1"),
                _cand("p-b", "m-b", "fam-b", "tier_s1"),
            ]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-fake")
            att = _shortage_att(digest=digest, decision_id="dec-fake")
            audit = [{"seat": {"role": "REVIEW-1", "tier": "tier_s1",
                               "profile_id": "p-a:m-a"}, "valid": True}]
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1", "voting_weight": 0,
                    "valid": True, "profile_id": "p-b:m-b"}]
            violations = []
            res = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), audit, adv,
                {"effective": _policy_effective()}, set(), _gate_ctx(root), violations)
            self.assertIsNone(res)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

    def test_gate_advisory_concerns_disposition_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _gate_ctx(root)
            # Real dispatch-receipt/1 + wp-audit-receipt/1: no mock of gate验真.
            item, _dkey = _real_advisory_receipt(root, verdict="CONCERNS")

            v_missing = []
            gate._validate_advisory_seats(
                [item], {"WP-1"}, "WP-1", ctx, set(), v_missing,
                tainted_families={"fam-a"})
            self.assertTrue(any(v["code"] == "advisory_concerns_missing_disposition"
                                for v in v_missing))
            self.assertFalse(any(v["code"] == "audit_dispatch_receipt_missing"
                                 for v in v_missing))

            v_ok = []
            recs, keys = gate._validate_advisory_seats(
                [{**item, "disposition": "documented"}],
                {"WP-1"}, "WP-1", ctx, set(), v_ok,
                tainted_families={"fam-a"})
            self.assertEqual(v_ok, [])
            self.assertEqual(len(recs), 1)
            self.assertTrue(keys)

            v_reuse = []
            gate._validate_advisory_seats(
                [{**item, "disposition": "documented"}],
                {"WP-1"}, "WP-1", ctx, keys, v_reuse,
                tainted_families={"fam-a"})
            self.assertTrue(any(v["code"] == "advisory_receipt_reused_as_formal"
                                for v in v_reuse))

    def test_sup1_rejects_zero_supervisor_floor_forgery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [_cand("p-a", "m-a", "fam-a", "tier_s1"),
                     _cand("p-b", "m-b", "fam-b", "tier_s1")]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            att = _shortage_att(digest=digest, decision_id="dec-123",
                                eff_quorum=(2, 0), floor=(0, 0))
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                    "voting_weight": 0, "valid": True}]
            violations = []
            res = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), [], adv,
                {"effective": _policy_effective()}, set(), _gate_ctx(root), violations)
            self.assertIsNone(res)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

    def test_sup1_rejects_undeclared_tier_e1_degraded_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [_cand("p-a", "m-a", "fam-a", "tier_s1"),
                     _cand("p-b", "m-b", "fam-b", "tier_s1")]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            att = _shortage_att(digest=digest, decision_id="dec-123",
                                strategy="advisory_plus_2r1s_degraded",
                                eff_quorum=(2, 1),
                                degraded_fallback=("tier_s", "tier_e1"),
                                degraded_seats=[{"role": "REVIEW-2", "tier": "tier_e1"}])
            audit = [{"seat": {"role": "REVIEW-1", "tier": "tier_s1"}},
                     {"seat": {"role": "REVIEW-2", "tier": "tier_e1"}},
                     {"seat": {"role": "SUP-1", "tier": "tier_s1"}}]
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                    "voting_weight": 0, "valid": True}]
            effective = _policy_effective(strategy="advisory_plus_2r1s_degraded",
                                          fallback=("tier_s",))
            violations = []
            res = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), audit, adv,
                {"effective": effective}, set(), _gate_ctx(root), violations)
            self.assertIsNone(res)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

    def test_review1_rejects_strict_hold_and_disabled_advisory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [_cand("p-a", "m-a", "fam-a", "tier_s1"),
                     _cand("p-b", "m-b", "fam-b", "tier_s1")]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            att = _shortage_att(digest=digest, decision_id="dec-123")
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                    "voting_weight": 0, "valid": True}]
            for effective in (
                _policy_effective(strategy="strict_hold"),
                _policy_effective(enabled=False),
            ):
                violations = []
                res = gate._verify_quorum_shortage_attestation(
                    att, "WP-1", (2, 1), [], adv,
                    {"effective": effective}, set(), _gate_ctx(root), violations)
                self.assertIsNone(res)
                self.assertTrue(any(
                    v["code"] == "quorum_shortage_forged_or_unverifiable"
                    for v in violations))

    def test_review1_rejects_decision_id_mismatch_and_expired_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cands = [_cand("p-a", "m-a", "fam-a", "tier_s1"),
                     _cand("p-b", "m-b", "fam-b", "tier_s1")]
            _snap, digest = _shortage_snapshot(
                root, cands, tainted=[], decision_id="dec-123")
            adv = [{"seat": "ADVISORY-1", "tier": "tier_s1",
                    "voting_weight": 0, "valid": True}]
            ctx = _gate_ctx(root)
            effective = {"effective": _policy_effective()}

            bad_att = _shortage_att(digest=digest, decision_id="dec-tampered")
            violations = []
            gate._verify_quorum_shortage_attestation(
                bad_att, "WP-1", (2, 1), [], adv, effective, set(), ctx, violations)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations))

            _shortage_snapshot(root, cands, tainted=[], decision_id="dec-123",
                               expired=True)
            violations2 = []
            gate._verify_quorum_shortage_attestation(
                _shortage_att(digest=digest, decision_id="dec-123"),
                "WP-1", (2, 1), [], adv, effective, set(), ctx, violations2)
            self.assertTrue(any(v["code"] == "quorum_shortage_forged_or_unverifiable"
                                for v in violations2))

    def test_e2e_advisory_plus_1r1s_gate_allows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "coordination").mkdir()
            effective = _policy_effective(min_r=1, min_s=1)
            (root / "coordination" / "project-config.json").write_text(
                json.dumps({"schema": "project-coop-config/1", "project_id": "p",
                            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
                            **effective}), encoding="utf-8")
            view = lcm.load_effective_config(
                root, global_config_path=root / "missing-global.json")
            digest = lcm.compute_effective_governance_policy_digest(view["effective"])
            self.assertEqual(view["effective"]["audit_quorum_shortage_strategy"],
                             "advisory_plus_1r1s")

            res = cda.allocate_diverse_topology(
                self._two_s1_pool(), exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_quorum_shortage_strategy="advisory_plus_1r1s",
                advisory_seats_enabled=True, advisory_seat_count=1)
            qsr = res["quorum_shortage_resolution"]
            tainted = qsr["tainted_families"]
            # Deterministic decision id from the real selected tier_s1 profiles.
            formal = ["p-a:m-a", "p-b:m-b", "p-exec-s1:m-exec-s1"]
            eff_q = tuple(qsr["effective_quorum"])
            real_id = cda._decision_id(
                qsr["capability_snapshot_digest"], "advisory_plus_1r1s", eff_q, formal)
            self.assertEqual(real_id, qsr["allocation_decision_id"])
            _snap, snap_digest = _shortage_snapshot(
                root, self._two_s1_pool(), tainted=tainted, decision_id=real_id)

            item, _dkey = _real_advisory_receipt(
                root, pool="p-exec-s1", model="m-exec-s1",
                family="fam-exec", digest=digest)
            ctx = _gate_ctx(root, digest=digest)
            adv_records, keys = gate._validate_advisory_seats(
                [item], {"WP-1"}, "WP-1", ctx, set(), [],
                tainted_families=tainted)
            self.assertEqual(len(adv_records), 1)
            self.assertTrue(keys)
            audit = [
                {"seat": {"role": "REVIEW-1", "tier": "tier_s1",
                          "profile_id": "p-a:m-a"}, "valid": True},
                {"seat": {"role": "SUP-1", "tier": "tier_s1",
                          "profile_id": "p-b:m-b"}, "valid": True},
            ]

            att = _shortage_att(
                digest=snap_digest, decision_id=real_id,
                eff_quorum=eff_q, floor=qsr["shortage_floor_quorum"],
                policy_digest=digest)
            violations = []
            eff = dict(view["effective"])
            outcome = gate._verify_quorum_shortage_attestation(
                att, "WP-1", tuple(qsr["configured_quorum"]), audit, adv_records,
                {"effective": eff}, set(tainted), ctx, violations)
            self.assertEqual(outcome, tuple(qsr["effective_quorum"]))
            self.assertEqual(violations, [])

    def test_e2e_advisory_plus_2r1s_degraded_gate_allows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            effective = _policy_effective(strategy="advisory_plus_2r1s_degraded",
                                          fallback=("tier_s", "tier_e1"))
            res = cda.allocate_diverse_topology(
                self._two_s1_pool(extra_tier="tier_e1"), exec_roles=("EXEC-E2",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_quorum_shortage_strategy="advisory_plus_2r1s_degraded",
                degraded_audit_fallback_tiers=("tier_s", "tier_e1"),
                advisory_seats_enabled=True, advisory_seat_count=1)
            qsr = res["quorum_shortage_resolution"]
            self.assertTrue(qsr["degraded_audit_tier"])
            tainted = qsr["tainted_families"]
            formal = ["p-a:m-a", "p-b:m-b", "p-c:m-c", "p-exec-s1:m-exec-s1"]
            eff_q = tuple(qsr["effective_quorum"])
            real_id = cda._decision_id(
                qsr["capability_snapshot_digest"], "advisory_plus_2r1s_degraded",
                eff_q, formal)
            self.assertEqual(real_id, qsr["allocation_decision_id"])
            _snap, snap_digest = _shortage_snapshot(
                root, self._two_s1_pool(extra_tier="tier_e1"), tainted=tainted,
                decision_id=real_id)

            item, _dkey = _real_advisory_receipt(
                root, pool="p-exec-s1", model="m-exec-s1",
                family="fam-exec")
            adv_records, _keys = gate._validate_advisory_seats(
                [item], {"WP-1"}, "WP-1", _gate_ctx(root), set(), [],
                tainted_families=tainted)
            self.assertEqual(len(adv_records), 1)

            degraded = qsr["degraded_seats"][0]
            audit = [
                {"seat": {"role": "REVIEW-1", "tier": "tier_s1",
                          "profile_id": "p-a:m-a"}},
                {"seat": {"role": degraded["role"], "tier": degraded["tier"],
                          "profile_id": degraded["profile_id"]}},
                {"seat": {"role": "SUP-1", "tier": "tier_s1",
                          "profile_id": "p-b:m-b"}},
            ]
            att = _shortage_att(
                digest=snap_digest, decision_id=real_id,
                strategy="advisory_plus_2r1s_degraded",
                eff_quorum=eff_q,
                degraded_fallback=effective["degraded_audit_fallback_tiers"],
                degraded_seats=[{"role": degraded["role"], "tier": degraded["tier"]}])
            violations = []
            outcome = gate._verify_quorum_shortage_attestation(
                att, "WP-1", tuple(qsr["configured_quorum"]), audit, adv_records,
                {"effective": effective}, set(tainted), _gate_ctx(root), violations)
            self.assertEqual(outcome, tuple(qsr["configured_quorum"]))
            self.assertEqual(violations, [])

    def test_dispatch_command_advisory_verdict_parsing(self):
        self.assertTrue(cda.ADVISORY_ROLE_RE.fullmatch("ADVISORY-1"))
        self.assertIsNotNone(dispatch_command)

    def test_dispatch_command_audit_exec_seat_advisory_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "_home"
            fake_home.mkdir()
            now_ts = 12345
            script = root / "advisory-executor.py"
            script.write_text(
                'import sys\nsys.stdin.buffer.read()\n'
                'sys.stdout.write("ADVISORY_VERDICT: PASS\\n")\n', encoding="utf-8")
            runtime = root / ".git" / "synodx"
            runtime.mkdir(parents=True)
            (runtime / "discovered-models.json").write_text(json.dumps({
                "models": [{"pool": "pool-a", "model_id": "model-a", "runtime": "pool-a",
                            "origin_family": "fam-exec", "capability_tier": "tier_s1",
                            "model_source": "official"}],
            }), encoding="utf-8")
            (runtime / "turn-executors.json").write_text(json.dumps({
                "executors": [{"pool": "pool-a", "model_id": "model-a", "modes": ["ask"],
                               "declared_readonly": True,
                               "argv_template": [sys.executable, str(script)],
                               "stdin_mode": "prompt"}],
            }), encoding="utf-8")
            proj = root / "coordination"
            proj.mkdir()
            (proj / "project-config.json").write_text(json.dumps({
                "schema": "project-coop-config/1", "project_id": "sample",
                "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            }), encoding="utf-8")
            task = root / "task.txt"
            task.write_text("审阅该工作包。\n", encoding="utf-8")
            record_evidence(root, pool="pool-a", model="model-a",
                            evidence_tier="verified_readonly_invocation",
                            now_ts=now_ts - 10, ttl_seconds=3600)
            raw_path = root / "evidence" / "raw-advisory.txt"
            wp_path = root / "evidence" / "wp-advisory.json"
            receipt_path = root / "evidence" / "dispatch-advisory.json"
            argv = (
                "--task-file", str(task), "--project-root", str(root),
                "--audit-exec-seat", "ADVISORY-1", "--audit-seat-pool", "pool-a",
                "--audit-seat-model", "model-a", "--author-family", "fam-exec",
                "--raw-output", str(raw_path),
                "--wp-audit-receipt", str(wp_path), "--wp-id", "WP-1",
                "--slice-id", "slice-1", "--code-anchor", "a" * 40,
                "--receipt", str(receipt_path), "--now-ts", str(now_ts),
            )
            parser = argparse.ArgumentParser()
            dispatch_command.register_dispatch_subcommand(
                parser.add_subparsers(dest="command", required=True))
            args = parser.parse_args(("dispatch", *argv))
            with mock.patch.dict(os.environ, {"HOME": str(fake_home),
                                              "USERPROFILE": str(fake_home)}), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = dispatch_command.execute_dispatch_subcommand(args)
            self.assertEqual(code, 0)
            wp = json.loads(wp_path.read_text(encoding="utf-8"))
            self.assertEqual(wp["schema"], "wp-audit-receipt/1")
            self.assertEqual(wp["verdict"], "PASS")
            self.assertEqual(wp["seat"]["role"], "ADVISORY-1")
            self.assertEqual(wp["seat"]["tier"], "tier_s1")
            self.assertEqual(wp["voting_weight"], 0)
            self.assertTrue(wp["advisory_only"] is True)
            self.assertTrue(wp["seat"]["advisory_only"] is True)

    def test_real_advisory_receipt_profile_id_passes_full_gate(self):
        cases = (
            ("advisory_plus_1r1s", None),
            ("advisory_plus_2r1s_degraded", "tier_s"),
            ("advisory_plus_2r1s_degraded", "tier_e1"),
        )
        for strategy, degraded_tier in cases:
            label = f"{strategy}-{degraded_tier}"
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                result, wp_receipt, adv = _run_advisory_shortage_e2e(
                    Path(tmp) / "case", strategy, degraded_tier)
                self.assertEqual(
                    wp_receipt["seat"].get("profile_id"),
                    f"{adv['backend_pool_id']}:{adv['model_id']}")
                self.assertTrue(result["ok"], result["violations"])
                self.assertEqual(result["violations"], [])


if __name__ == "__main__":
    unittest.main()
