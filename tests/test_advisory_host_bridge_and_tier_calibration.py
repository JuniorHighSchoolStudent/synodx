"""Tests for host-native advisory bridge, tier calibration, and shortage gate."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command
from synodx.interfaces.governance import dispatch_governance_gate as gate
from synodx.runtime.evidence.capability_evidence_tiers import inspect_tier_s1_inventory
from tests.test_advisory_seats_and_quorum_shortage import (
    _e2e_configure_wp, _e2e_seat_record, _e2e_shortage_allocation,
    _e2e_write_advisory_receipt, _shortage_att, _shortage_snapshot,
)
from tests.test_work_package_governance_gate import _WpSlice


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def _run_dispatch(argv, fake_home: Path) -> tuple[int, str]:
    parser = argparse.ArgumentParser()
    dispatch_command.register_dispatch_subcommand(
        parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(("dispatch", *argv))
    buf = io.StringIO()
    env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
    with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(buf):
        code = dispatch_command.execute_dispatch_subcommand(args)
    return code, buf.getvalue()


def _setup_bridge_project(root: Path, *, family="fam-host-adv",
                          tier="tier_s1") -> dict[str, Path]:
    fake_home = root / "_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    runtime = root / ".git" / "synodx"
    runtime.mkdir(parents=True, exist_ok=True)
    _write_json(runtime / "discovered-models.json", {
        "models": [{
            "pool": "pool-host", "model_id": "model-alpha-s1",
            "runtime": "pool-host", "origin_family": family,
            "capability_tier": tier, "model_source": "official",
        }],
    })
    _write_json(root / "coordination" / "project-config.json", {
        "schema": "project-coop-config/1", "project_id": "bridge-sample",
        "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
    })
    task = root / "tasks" / "audit.md"
    _write_bytes(task, b"Read-only advisory bridge task.\n")
    proof = root / "evidence" / "host-proof.json"
    _write_bytes(proof, b'{"trace_id":"host-subagent-trace-001"}\n')
    return {"fake_home": fake_home, "task": task, "proof": proof}


def _bridge_argv(root: Path, paths: dict[str, Path], *, seat="ADVISORY-1",
                 raw_in: Path, raw_out: Path, wp_out: Path, disp_out: Path,
                 host_ref="host-session:subagent-01",
                 include_proof=True) -> tuple[str, ...]:
    argv = [
        "--task-file", str(paths["task"]),
        "--project-root", str(root),
        "--audit-exec-seat", seat,
        "--audit-seat-pool", "pool-host",
        "--audit-seat-model", "model-alpha-s1",
        "--raw-output", str(raw_out),
        "--advisory-bridge-raw", str(raw_in),
        "--wp-audit-receipt", str(wp_out),
        "--wp-id", "WP-1",
        "--slice-id", "slice-bridge-1",
        "--code-anchor", "a" * 40,
        "--receipt", str(disp_out),
        "--now-ts", "12345",
        "--no-record-usage",
    ]
    if host_ref is not None:
        argv.extend(("--host-attestation-ref", host_ref))
    if include_proof:
        argv.extend(("--host-attestation-proof", str(paths["proof"])))
    return tuple(argv)


_UNSET = object()


def _write_path_b_advisory(fx: _WpSlice, *, wp_id: str, role="ADVISORY-2",
                           family="fam-host-b", pool="pool-host-b",
                           model="model-host-s1", verdict="PASS",
                           suffix="b", wp_weight=0, seat_weight=0,
                           disp_weight=0, raw_first_line=None,
                           recompute_raw_sha=False, tamper_proof_sha=False,
                           tamper_task_file=False,
                           wp_attestation_mode=_UNSET,
                           disp_attestation_mode=_UNSET,
                           disposition=None) -> tuple[dict, str, str]:
    first = raw_first_line or f"ADVISORY_VERDICT: {verdict}"
    raw_bytes = f"{first}\nObservational host advisory notes.\n".encode("utf-8")
    raw_rel = f"evidence/audits/raw-bridge-{suffix}.txt"
    _write_bytes(fx.request / raw_rel, raw_bytes)
    raw_sha = _sha(raw_bytes)
    if raw_first_line is not None and not recompute_raw_sha:
        orig = f"ADVISORY_VERDICT: {verdict}\nObservational host advisory notes.\n".encode()
        raw_sha = _sha(orig)
    proof_bytes = f'{{"trace":"bridge-{suffix}"}}\n'.encode("utf-8")
    proof_rel = f"evidence/audits/proof-bridge-{suffix}.json"
    _write_bytes(fx.request / proof_rel, proof_bytes)
    proof_sha = ("0" * 64) if tamper_proof_sha else _sha(proof_bytes)
    task_bytes = b"Read-only host advisory prompt.\n"
    task_rel = f"tasks/bridge-{suffix}.md"
    task_sha = _sha(task_bytes)
    _write_bytes(
        fx.request / task_rel,
        (b"Tampered host advisory prompt.\n" if tamper_task_file else task_bytes),
    )
    seat_obj = {
        "role": role, "pool": pool, "model_id": model, "family": family,
        "tier": "tier_s1", "profile_id": f"{pool}:{model}",
        "voting_weight": seat_weight, "advisory_only": True,
    }
    disp_seat = dict(seat_obj, voting_weight=disp_weight)
    disp_rel = f"evidence/audits/dispatch-bridge-{suffix}.json"
    disp_payload = {
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit", "mode": "ask",
        "status": "host_attested_advisory",
        "execution_channel": "host_native_subagent",
        "attestation_mode": "host_observational",
        "declared_readonly": True,
        "host_attestation_ref": f"host-trace:{suffix}",
        "host_attestation_proof_path": proof_rel,
        "host_attestation_proof_sha256": proof_sha,
        "effective_policy_digest": fx.digest,
        "wp_id": wp_id, "slice_id": fx.slice_id,
        "prompt": {"task_file": task_rel, "sha256": task_sha,
                   "bytes": len(task_bytes)},
        "execution": {"exit_code": 0, "semantic_state": "ok",
                      "executed_seat": disp_seat},
        "seats": {"execution": [], "audit": [], "advisory": [disp_seat]},
        "output": {"file": raw_rel, "bytes": len(raw_bytes), "sha256": raw_sha},
        "verdict": verdict,
    }
    if disp_attestation_mode is None:
        disp_payload.pop("attestation_mode", None)
    elif disp_attestation_mode is not _UNSET:
        disp_payload["attestation_mode"] = disp_attestation_mode
    _write_json(fx.request / disp_rel, disp_payload)
    wp_rel = f"evidence/audits/wp-audit-bridge-{suffix}.json"
    wp_receipt = {
        "schema": "wp-audit-receipt/1",
        "status": "host_attested_advisory",
        "slice_id": fx.slice_id, "wp_id": wp_id,
        "code_anchor_commit": fx.anchor,
        "effective_policy_digest": fx.digest,
        "seat": seat_obj, "verdict": verdict, "open_blockers": 0,
        "raw_receipt_path": raw_rel, "raw_receipt_sha256": raw_sha,
        "audit_dispatch_receipt_path": disp_rel,
        "tier": "tier_s1", "voting_weight": wp_weight, "advisory_only": True,
        "execution_channel": "host_native_subagent",
        "attestation_mode": "host_observational",
        "declared_readonly": True,
        "host_attestation_ref": f"host-trace:{suffix}",
        "host_attestation_proof_path": proof_rel,
        "host_attestation_proof_sha256": proof_sha,
    }
    if wp_attestation_mode is None:
        wp_receipt.pop("attestation_mode", None)
    elif wp_attestation_mode is not _UNSET:
        wp_receipt["attestation_mode"] = wp_attestation_mode
    if disposition:
        wp_receipt["disposition"] = disposition
    _write_json(fx.request / wp_rel, wp_receipt)
    entry = {"seat": role, "audit_receipt_path": wp_rel, "tier": "tier_s1"}
    if disposition:
        entry["disposition"] = disposition
    return entry, wp_rel, disp_rel


def _write_path_a_advisory(fx: _WpSlice, adv: dict, *, wp_id: str,
                           index: int = 1) -> dict:
    item, wp_rel = _e2e_write_advisory_receipt(fx, adv, index=index)
    if wp_id != "WP-1":
        wp_path = fx.request / wp_rel
        data = json.loads(wp_path.read_text(encoding="utf-8"))
        data["wp_id"] = wp_id
        _write_json(wp_path, data)
    return item


def _configure_integration_base(fx: _WpSlice) -> None:
    fx.add_wp_commit("WP-1", "fam-exec",
                     writes={"synodx/wp1.py": "VAL = 1\n"})
    fx.add_wp_commit("WP-2", "fam-exec",
                     writes={"synodx/wp2.py": "VAL = 2\n"})
    fx.configure_wp_audits("WP-1", families=["fam-r1", "fam-r2", "fam-s1"])
    wp2 = fx.configure_wp_audits("WP-2", families=["fam-r1", "fam-r2", "fam-s1"])
    wp2["consumes_contracts"] = [{
        "producer_wp": "WP-1", "contract_id": "api", "contract_version": "1.0",
    }]


def _run_shortage_matrix_case(root: Path, *, scope: str, strategy: str,
                              degraded_tier=None, include_path_a=True,
                              include_path_b=False, path_b_kwargs=None) -> dict:
    fx = _WpSlice(root, quorum=(2, 1), allow_manual=False)
    cands, alloc, fallback = _e2e_shortage_allocation(strategy, degraded_tier)
    scope_wp_id = "WP-1" if scope == "wp" else "__integration__"
    if scope == "wp":
        fx.add_wp_commit("WP-1", "fam-exec",
                         writes={"synodx/wp1.py": "VALUE = 1\n"})
        records = [
            _e2e_seat_record(fx, "WP-1", role, cand, idx)
            for idx, (role, cand) in enumerate(
                sorted(alloc["audit_assignments"].items()), 1)]
        _e2e_configure_wp(fx, records)
    else:
        _configure_integration_base(fx)
        records = [
            _e2e_seat_record(fx, "__integration__", role, cand, idx)
            for idx, (role, cand) in enumerate(
                sorted(alloc["audit_assignments"].items()), 10)]
    extra = {
        "audit_quorum_shortage_strategy": strategy,
        "advisory_seats_enabled": True, "advisory_seat_count": 1,
        "quorum_shortage_min_reviewers": 1,
        "quorum_shortage_min_supervisors": 1,
        "degraded_audit_fallback_tiers": list(fallback),
        "audit_role_min_tiers": {
            "REVIEW-1": "tier_s1", "REVIEW-2": "tier_s1", "SUP-1": "tier_s1",
        },
    }
    manifest = fx.prepare_common(config_extra=extra)
    qsr = alloc["quorum_shortage_resolution"]
    snap_ref = "evidence/capability-snapshot.json"
    _snap, snap_digest = _shortage_snapshot(
        fx.request, cands, tainted=qsr["tainted_families"],
        decision_id=qsr["allocation_decision_id"], ref=snap_ref)
    att = _shortage_att(
        digest=snap_digest, decision_id=qsr["allocation_decision_id"],
        strategy=strategy, eff_quorum=tuple(qsr["effective_quorum"]),
        snap_ref=snap_ref, floor=qsr["shortage_floor_quorum"],
        degraded_seats=(qsr["degraded_seats"] if qsr["degraded_audit_tier"]
                        else None),
        degraded_fallback=(list(fallback) if qsr["degraded_audit_tier"]
                           else None),
        policy_digest=fx.digest)
    att["wp_id"] = scope_wp_id
    adv_entries = []
    if include_path_a:
        adv_entries.append(_write_path_a_advisory(
            fx, alloc["advisory_assignments"][0], wp_id=scope_wp_id))
    if include_path_b:
        kwargs = dict(path_b_kwargs or {})
        kwargs.setdefault("role", "ADVISORY-2" if include_path_a else "ADVISORY-1")
        entry_b, _, _ = _write_path_b_advisory(fx, wp_id=scope_wp_id, **kwargs)
        adv_entries.append(entry_b)
    if scope == "wp":
        manifest["work_packages"]["WP-1"]["advisory_audit_seats"] = adv_entries
        manifest["work_packages"]["WP-1"]["quorum_shortage_attestation"] = att
    else:
        manifest["integration_audit_seats"] = [r["seat_entry"] for r in records]
        manifest["advisory_audit_seats"] = adv_entries
        manifest["quorum_shortage_attestation"] = att
    fx.write_manifest(manifest)
    return fx.verify()


class TestInspectTierS1Inventory(unittest.TestCase):
    def test_pool_gates_bool_and_dict_enabled_false(self):
        models = [
            {"pool": "pool-off-bool", "model_id": "m-s1-a",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
            {"pool": "pool-off-dict", "model_id": "m-s1-b",
             "origin_family": "fam-b", "capability_tier": "tier_s1"},
            {"pool": "pool-on-dict", "model_id": "m-s1-c",
             "origin_family": "fam-c", "capability_tier": "tier_s1"},
            {"pool": "pool-default", "model_id": "m-s1-d",
             "origin_family": "fam-d", "capability_tier": "tier_s1"},
        ]
        gates = {
            "pool-off-bool": False,
            "pool-off-dict": {"enabled": False},
            "pool-on-dict": {"enabled": True},
        }
        res = inspect_tier_s1_inventory(models, pool_gates=gates)
        kept = [(row["pool"], row["model_id"]) for row in res["tier_s1_models"]]
        self.assertEqual(kept, [("pool-on-dict", "m-s1-c"),
                                ("pool-default", "m-s1-d")])
        res_default_off = inspect_tier_s1_inventory(
            models, pool_gates=gates, default_pool_enabled=False)
        self.assertEqual(
            [row["pool"] for row in res_default_off["tier_s1_models"]],
            ["pool-on-dict"])
        res_unenforced = inspect_tier_s1_inventory(
            models, pool_gates=gates, enforce_pool_gates=False)
        self.assertEqual(len(res_unenforced["tier_s1_models"]), 4)

    def test_pool_model_and_bare_overrides_without_cross_model_propagation(self):
        models = [
            {"pool": "pool-a", "model_id": "model-flagship-1",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
            {"pool": "pool-b", "model_id": "model-flagship-1",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
            {"pool": "pool-a", "model_id": "model-bare-1",
             "origin_family": "fam-b", "capability_tier": "tier_s1"},
            {"pool": "pool-c", "model_id": "model-bare-1",
             "origin_family": "fam-b", "capability_tier": "tier_s1"},
        ]
        overrides = {
            "pool-a:model-flagship-1": "tier_s",
            "model-bare-1": "tier_e1",
            "pool-c:model-bare-1": "tier_s1",
        }
        res = inspect_tier_s1_inventory(
            {"models": models}, model_tier_overrides=overrides)
        kept = [(r["pool"], r["model_id"]) for r in res["tier_s1_models"]]
        self.assertEqual(kept, [("pool-b", "model-flagship-1"),
                                ("pool-c", "model-bare-1")])
        by_key = {(w["pool"], w["model_id"]): w
                  for w in res["uncalibrated_alias_warnings"]}
        self.assertIn(("pool-b", "model-flagship-1"), by_key)
        self.assertEqual(
            by_key[("pool-b", "model-flagship-1")]["overridden_aliases"],
            ["pool-a:model-flagship-1"])
        self.assertIn(("pool-c", "model-bare-1"), by_key)
        self.assertEqual(
            by_key[("pool-c", "model-bare-1")]["overridden_aliases"],
            ["model-bare-1"])

    def test_alias_drift_provider_slash_spaces_and_case_only_warns(self):
        models = [
            {"pool": "pool-1", "model_id": "vendor-y/alpha-core-2",
             "origin_family": "fam-alpha", "capability_tier": "tier_s1"},
            {"pool": "pool-2", "model_id": "ALPHA CORE_2",
             "origin_family": "fam-alpha", "capability_tier": "tier_s1"},
            {"pool": "pool-3", "model_id": "provider-z/alpha--core 2",
             "origin_family": "fam-alpha", "capability_tier": "tier_s1"},
            {"pool": "pool-4", "model_id": "vendor-y/beta-core-2",
             "origin_family": "fam-beta", "capability_tier": "tier_s1"},
        ]
        overrides = {"vendor-x/Alpha_Core 2": "tier_s"}
        res = inspect_tier_s1_inventory(models, model_tier_overrides=overrides)
        self.assertEqual(len(res["tier_s1_models"]), 4)
        self.assertEqual(len(res["uncalibrated_alias_warnings"]), 3)
        warned_ids = [w["model_id"] for w in res["uncalibrated_alias_warnings"]]
        self.assertEqual(warned_ids, [
            "vendor-y/alpha-core-2", "ALPHA CORE_2", "provider-z/alpha--core 2",
        ])
        for warning in res["uncalibrated_alias_warnings"]:
            self.assertEqual(warning["normalized_stem"], "alpha-core-2")
            self.assertEqual(warning["overridden_aliases"],
                             ["vendor-x/Alpha_Core 2"])

    def test_exclude_models_and_pool_exclude_models(self):
        models = [
            {"pool": "pool-1", "model_id": "m-global-ex",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
            {"pool": "pool-1", "model_id": "m-pool-ex",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
            {"pool": "pool-2", "model_id": "m-pool-ex",
             "origin_family": "fam-a", "capability_tier": "tier_s1"},
        ]
        res = inspect_tier_s1_inventory(
            models, exclude_models=["m-global-ex"],
            pool_exclude_models={"pool-1": ["m-pool-ex"]},
            model_tier_overrides={"pool-2:m-pool-ex": "tier_s1"})
        self.assertEqual(
            [(r["pool"], r["model_id"]) for r in res["tier_s1_models"]],
            [("pool-2", "m-pool-ex")])
        self.assertEqual(res["uncalibrated_alias_warnings"], [])


class TestAdvisoryHostBridgeDispatch(unittest.TestCase):
    def test_formal_seats_review_and_sup_rejected_immediately(self):
        for seat in ("REVIEW-1", "SUP-1"):
            with self.subTest(seat=seat), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _setup_bridge_project(root)
                raw_in = root / "in.txt"
                _write_bytes(raw_in, b"ADVISORY_VERDICT: PASS\nnotes\n")
                raw_out = root / "evidence" / "raw.txt"
                wp_out = root / "evidence" / "wp.json"
                disp_out = root / "evidence" / "dispatch.json"
                argv = _bridge_argv(
                    root, paths, seat=seat, raw_in=raw_in, raw_out=raw_out,
                    wp_out=wp_out, disp_out=disp_out)
                code, _ = _run_dispatch(argv, paths["fake_home"])
                self.assertNotEqual(code, 0)
                self.assertFalse(wp_out.exists())
                receipt = json.loads(disp_out.read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "invalid_dispatch_request")
                self.assertEqual(
                    receipt["code"],
                    "advisory_bridge_forbidden_for_formal_seat")

    def test_advisory_bridge_writes_host_attested_receipts_and_verdicts(self):
        for verdict in ("PASS", "CLEAR", "CONCERNS"):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _setup_bridge_project(root)
                raw_in = root / "bridge-in.txt"
                raw_body = f"ADVISORY_VERDICT: {verdict}\nDetail for {verdict}.\n".encode()
                _write_bytes(raw_in, raw_body)
                raw_out = root / "evidence" / "raw-adv.txt"
                wp_out = root / "evidence" / "wp-adv.json"
                disp_out = root / "evidence" / "dispatch-adv.json"
                argv = _bridge_argv(
                    root, paths, seat="ADVISORY-1", raw_in=raw_in,
                    raw_out=raw_out, wp_out=wp_out, disp_out=disp_out)
                code, _ = _run_dispatch(argv, paths["fake_home"])
                self.assertEqual(code, 0)
                expected_proof_sha = _sha(paths["proof"].read_bytes())
                expected_raw_sha = _sha(raw_body)
                disp = json.loads(disp_out.read_text(encoding="utf-8"))
                wp = json.loads(wp_out.read_text(encoding="utf-8"))
                for obj in (disp, wp):
                    self.assertEqual(obj["status"], "host_attested_advisory")
                    self.assertEqual(obj["execution_channel"], "host_native_subagent")
                    self.assertEqual(obj["attestation_mode"], "host_observational")
                    self.assertIs(obj["declared_readonly"], True)
                    self.assertEqual(obj["host_attestation_ref"],
                                     "host-session:subagent-01")
                    self.assertEqual(obj["host_attestation_proof_sha256"],
                                     expected_proof_sha)
                    self.assertEqual(obj["verdict"], verdict)
                self.assertEqual(wp["raw_receipt_sha256"], expected_raw_sha)
                self.assertEqual(disp["output"]["sha256"], expected_raw_sha)
                self.assertIs(type(wp["voting_weight"]), int)
                self.assertEqual(wp["voting_weight"], 0)
                self.assertIs(wp["advisory_only"], True)

    def test_advisory_bridge_rejects_missing_ref_proof_or_bad_verdict(self):
        cases = (
            ("missing_ref", None, True, b"ADVISORY_VERDICT: PASS\n",
             "host_attestation_ref_required"),
            ("missing_proof", "host-ref-1", False, b"ADVISORY_VERDICT: PASS\n",
             "host_attestation_proof_required"),
            ("bad_verdict", "host-ref-1", True, b"VERDICT: PASS\n",
             "audit_verdict_invalid"),
        )
        for name, host_ref, has_proof, body, expected_code in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _setup_bridge_project(root)
                raw_in = root / "in.txt"
                _write_bytes(raw_in, body)
                disp_out = root / "evidence" / "disp.json"
                argv = _bridge_argv(
                    root, paths, seat="ADVISORY-1", raw_in=raw_in,
                    raw_out=root / "evidence" / "raw.txt",
                    wp_out=root / "evidence" / "wp.json", disp_out=disp_out,
                    host_ref=host_ref, include_proof=has_proof)
                code, _ = _run_dispatch(argv, paths["fake_home"])
                self.assertNotEqual(code, 0)
                receipt = json.loads(disp_out.read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "invalid_dispatch_request")
                self.assertEqual(receipt["code"], expected_code)


def _inject_bridge_marker(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["execution_channel"] = "host_native_subagent"
    data["status"] = "host_attested_advisory"
    data["host_attestation_ref"] = "host-session:forged-formal"
    _write_json(path, data)


class TestFormalSeatGroupsHostBridgeForbidden(unittest.TestCase):
    def test_wp_audit_seats_and_process_supervision_forbid_host_bridge(self):
        cases = (
            ("audit_seats", "wp"),
            ("audit_seats", "dispatch"),
            ("process_supervision", "wp"),
            ("process_supervision", "dispatch"),
        )
        for group, side in cases:
            with self.subTest(group=group, side=side), tempfile.TemporaryDirectory() as tmp:
                fx = _WpSlice(Path(tmp) / "case", quorum=(2, 1))
                fx.add_wp_commit("WP-1", "fam-exec")
                fx.configure_wp_audits("WP-1", families=["fam-r1", "fam-r2", "fam-s1"])
                manifest = fx.prepare_common()
                if group == "process_supervision":
                    proc_rec = fx.create_audit_seat(
                        "WP-1", "SUP-2", "fam-s2", idx=99)
                    fx.refresh_audit_receipts()
                    manifest["work_packages"]["WP-1"]["process_supervision"][0][
                        "audit_receipt_path"] = proc_rec["wp_receipt_path"]
                    target = proc_rec
                else:
                    target = fx.audit_records["WP-1"][0]
                rel = (target["wp_receipt_path"] if side == "wp"
                       else target["dispatch_path"])
                _inject_bridge_marker(fx.request / rel)
                fx.write_manifest(manifest)
                res = fx.verify()
                codes = [v["code"] for v in res["violations"]]
                self.assertFalse(res["ok"])
                self.assertIn("formal_seat_host_bridge_forbidden", codes)

    def test_integration_audit_seats_forbid_host_bridge(self):
        for side in ("wp", "dispatch"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                fx = _WpSlice(Path(tmp) / "case", quorum=(2, 1))
                _configure_integration_base(fx)
                int_recs = [
                    fx.create_audit_seat("__integration__", "REVIEW-1", "fam-ir1", idx=1),
                    fx.create_audit_seat("__integration__", "REVIEW-2", "fam-ir2", idx=2),
                    fx.create_audit_seat("__integration__", "SUP-1", "fam-is1", idx=3),
                ]
                manifest = fx.prepare_common()
                manifest["integration_audit_seats"] = [
                    r["seat_entry"] for r in int_recs]
                rel = (int_recs[0]["wp_receipt_path"] if side == "wp"
                       else int_recs[0]["dispatch_path"])
                _inject_bridge_marker(fx.request / rel)
                fx.write_manifest(manifest)
                res = fx.verify()
                codes = [v["code"] for v in res["violations"]]
                self.assertFalse(res["ok"])
                self.assertIn("formal_seat_host_bridge_forbidden", codes)

    def test_slice_final_audit_seats_forbid_host_bridge(self):
        for side in ("wp", "dispatch"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                fx = _WpSlice(Path(tmp) / "case", quorum=(2, 1))
                fx.add_wp_commit("WP-1", "fam-exec")
                recs = [
                    fx.create_audit_seat("WP-1", "REVIEW-1", "fam-r1", idx=1),
                    fx.create_audit_seat("WP-1", "REVIEW-2", "fam-r2", idx=2),
                    fx.create_audit_seat("WP-1", "SUP-1", "fam-s1", idx=3),
                ]
                fx.write_policy()
                fx.anchor = fx.entries[-1]["commit"]
                fx.refresh_audit_receipts()
                rel = (recs[0]["wp_receipt_path"] if side == "wp"
                       else recs[0]["dispatch_path"])
                _inject_bridge_marker(fx.request / rel)
                manifest = {
                    "schema": "dispatch-governance-manifest/1",
                    "audit_granularity": "slice",
                    "slice_id": fx.slice_id,
                    "base_commit": fx.base,
                    "code_anchor_commit": fx.anchor,
                    "commits": fx.entries,
                    "final_audit_seats": [r["seat_entry"] for r in recs],
                }
                fx.write_manifest(manifest)
                res = fx.verify()
                codes = [v["code"] for v in res["violations"]]
                self.assertFalse(res["ok"])
                self.assertIn("formal_seat_host_bridge_forbidden", codes)


class TestShortageGateFourDimMatrixAndFailClosed(unittest.TestCase):
    _MATRIX = (
        ("wp", "advisory_plus_1r1s", None),
        ("wp", "advisory_plus_2r1s_degraded", "tier_s"),
        ("integration", "advisory_plus_1r1s", None),
        ("integration", "advisory_plus_2r1s_degraded", "tier_s"),
    )

    def test_only_path_b_fails_with_quorum_shortage_advisory_missing(self):
        for scope, strategy, degraded in self._MATRIX:
            label = f"{scope}:{strategy}"
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                res = _run_shortage_matrix_case(
                    Path(tmp) / "case", scope=scope, strategy=strategy,
                    degraded_tier=degraded, include_path_a=False,
                    include_path_b=True)
                codes = [v["code"] for v in res["violations"]]
                self.assertFalse(res["ok"])
                self.assertIn("quorum_shortage_advisory_missing", codes)
                self.assertNotIn("unattributed_dispatch_receipt", codes)

    def test_path_a_plus_path_b_coexist_passes_with_zero_violations(self):
        for scope, strategy, degraded in self._MATRIX:
            label = f"{scope}:{strategy}"
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                res = _run_shortage_matrix_case(
                    Path(tmp) / "case", scope=scope, strategy=strategy,
                    degraded_tier=degraded, include_path_a=True,
                    include_path_b=True)
                self.assertTrue(res["ok"], res["violations"])
                self.assertEqual(res["violations"], [])

    def test_tampering_and_bool_voting_weight_fail_closed(self):
        cases = (
            ("raw_first_line_rehashed",
             {"raw_first_line": "VERDICT: PASS", "recompute_raw_sha": True},
             "audit_verdict_invalid"),
            ("proof_sha256_tampered",
             {"tamper_proof_sha": True},
             "advisory_host_bridge_proof_mismatch"),
            ("wp_voting_weight_false",
             {"wp_weight": False},
             "advisory_seat_contract_invalid"),
            ("seat_voting_weight_false",
             {"seat_weight": False},
             "advisory_seat_contract_invalid"),
            ("dispatch_voting_weight_false",
             {"disp_weight": False},
             "advisory_seat_contract_invalid"),
            ("task_file_tampered_prompt_mismatch",
             {"tamper_task_file": True},
             "audit_dispatch_prompt_mismatch"),
            ("wp_attestation_mode_missing",
             {"wp_attestation_mode": None},
             "host_advisory_attestation_mode_invalid"),
            ("wp_attestation_mode_invalid",
             {"wp_attestation_mode": "cli_observed"},
             "host_advisory_attestation_mode_invalid"),
            ("dispatch_attestation_mode_missing",
             {"disp_attestation_mode": None},
             "host_advisory_attestation_mode_invalid"),
            ("dispatch_attestation_mode_invalid",
             {"disp_attestation_mode": "cli_observed"},
             "host_advisory_attestation_mode_invalid"),
        )
        for name, kwargs, expected_code in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                res = _run_shortage_matrix_case(
                    Path(tmp) / "case", scope="wp",
                    strategy="advisory_plus_1r1s",
                    include_path_a=True, include_path_b=True,
                    path_b_kwargs=kwargs)
                codes = [v["code"] for v in res["violations"]]
                self.assertFalse(res["ok"])
                self.assertIn(expected_code, codes)


if __name__ == "__main__":
    unittest.main()
