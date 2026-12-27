"""WP-G2 acceptance tests: per-work-package governance gate (G01-G13)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.cli.dispatch_command import execute_dispatch_subcommand, register_dispatch_subcommand
from synodx.interfaces.governance.dispatch_governance_gate import _DENY_RE, _FORBIDDEN_AUDIT_KEYS, _POST_RUN_AUDIT_VERDICT_REJECT_CODES, _PRE_DISPATCH_AUDIT_REJECT_CODES, _SECT_DENY_RE, _apply_superseded_mutual_exclusion, _check_task_scope, _extract_write_set, _is_standalone_other_deny, _is_standalone_outside_deny, _observed_pools, _path_key, _py_commit_files, _resolve_confined_ref, _validate_superseded_audit_receipts, _validate_superseded_failed_exec_receipts, verify_dispatch_governance
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
from synodx.orchestration.plan_review.plan_cross_review_engine import finalize_plan_review, freeze_plan_candidate, seal_r1_and_start_r2, start_blind_round1, submit_r1_review
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix

_NOW = 12345
_SHA = lambda data: hashlib.sha256(data).hexdigest()
_REQUIRED_AUDIT_ROLES = ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2")


def _git(root, *args):
    env = {
        **os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    }
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, env=env).stdout


def _rev(root, ref="HEAD"):
    return _git(root, "rev-parse", ref).decode().strip()


def _write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")


def _write_json(path, data):
    _write_text(path, json.dumps(data, indent=2))


def _r1_sub(seat, family, plan_sha):
    return {
        "seat": seat, "origin_family": family, "actor_id": f"actor-{seat.lower()}",
        "capability_tier": "tier_s1", "plan_sha256": plan_sha,
        "verdict": "PASS", "findings": [],
    }


def _make_plan_approval(request, base_commit, plan_sha, plan_id="plan-wp"):
    ledger = request / "plan-ledger.json"
    receipt = request / "plan-approval-receipt.json"
    freeze_plan_candidate(
        ledger, plan_id=plan_id, plan_sha256=plan_sha, base_commit=base_commit,
        goal_digest="goal-wp", acceptance_criteria=["c1"],
        required_seats=["REV-1", "REV-2"], tainted_families=[], non_goals=["n1"],
        cross_review_mode="on_disagreement", now_ts=100)
    start_blind_round1(ledger, plan_id=plan_id, now_ts=101)
    submit_r1_review(ledger, plan_id=plan_id,
                     submission=_r1_sub("REV-1", "family-plan-a", plan_sha), now_ts=102)
    submit_r1_review(ledger, plan_id=plan_id,
                     submission=_r1_sub("REV-2", "family-plan-b", plan_sha), now_ts=103)
    seal_r1_and_start_r2(ledger, plan_id=plan_id, now_ts=104)
    result = finalize_plan_review(
        ledger, plan_id=plan_id, receipt_path=receipt, now_ts=105)
    assert result["state"] == "approved", result


class _WpSlice:
    """Mutable isolated repository + work-package request fixture."""

    def __init__(self, root, *, quorum=(2, 1), allow_manual=False,
                 slice_id="slice-wp-test", base_files=None):
        self.root = Path(root)
        self.repo = self.root / "repo"
        self.request = self.root / "request"
        self.fake_home = self.root / "_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.global_path = self.fake_home / ".synodx" / "user-config.json"
        self.repo.mkdir()
        self.request.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "core.autocrlf", "false")
        self.slice_id = slice_id
        self.config = {
            "schema": "project-coop-config/1",
            "allowed_audit_granularities": ["slice", "work_package"],
            "quorum_min_reviewers": quorum[0],
            "quorum_min_supervisors": quorum[1],
            "allow_manual_audit_receipts": allow_manual,
        }
        self.policy_path = self.request / "project-config.json"
        self.entries = []
        self.wps = {}
        self.wp_commits = {}
        self.audit_records = {}
        self.wp_sequence = {}
        self.digest = None
        self.anchor = None
        self.plan_sha = None
        files = {"README.md": "base\n", "synodx/__init__.py": ""}
        if base_files:
            files.update(base_files)
        for rel, content in files.items():
            _write_text(self.repo / rel, content)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "base")
        self.base = _rev(self.repo)

    def write_policy(self, extra=None):
        cfg = dict(self.config)
        if extra:
            cfg.update(extra)
        self.config = cfg
        _write_json(self.policy_path, cfg)
        view = load_effective_config(
            self.repo, project_config_path=self.policy_path,
            global_config_path=self.global_path)
        self.digest = compute_effective_governance_policy_digest(view["effective"])
        return self.digest

    def add_wp_commit(self, wp_id, author_family, writes=None, deletes=None, renames=None):
        seq = self.wp_sequence.get(wp_id, 0) + 1
        self.wp_sequence[wp_id] = seq
        prefix = f"{wp_id.lower().replace('_', '-')}-{seq}"
        if not writes and not deletes and not renames:
            writes = {f"synodx/{prefix.replace('-', '_')}.py": f"VALUE = {seq}\n"}
        for rel, content in (writes or {}).items():
            _write_text(self.repo / rel, content)
        for old, new in renames or []:
            target = self.repo / new
            target.parent.mkdir(parents=True, exist_ok=True)
            (self.repo / old).replace(target)
        for rel in deletes or []:
            (self.repo / rel).unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", f"{wp_id} {author_family}")
        commit = _rev(self.repo)
        files = _py_commit_files(self.repo, commit)
        paths = []
        for item in files:
            for key in ("path", "old_path"):
                value = item.get(key)
                if isinstance(value, str) and value.endswith(".py") and value not in paths:
                    paths.append(value)
        task_rel = f"tasks/{prefix}.md"
        task_text = "## Exclusive Write Set\n" + "".join(f"- `{p}`\n" for p in paths)
        task_bytes = task_text.encode("utf-8")
        _write_text(self.request / task_rel, task_bytes)
        output_rel = f"outputs/{prefix}.txt"
        output_bytes = f"done {wp_id} {commit}\n".encode("utf-8")
        _write_text(self.request / output_rel, output_bytes)
        profile = "pool-exec:model-exec"
        receipt = {
            "schema": "dispatch-receipt/1", "status": "dispatched", "recorded_at": 1000,
            "author_families": [author_family],
            "execution": {"exit_code": 0, "semantic_state": "ok", "ran_seat_role": "EXEC-1"},
            "output": {"file": output_rel, "sha256": _SHA(output_bytes),
                       "bytes": len(output_bytes)},
            "prompt": {"task_file": task_rel, "sha256": _SHA(task_bytes),
                       "bytes": len(task_bytes)},
            "seats": {"execution": [{
                "role": "EXEC-1", "pool": "pool-exec", "model": "model-exec",
                "model_id": "model-exec", "profile_id": profile,
                "family": author_family, "origin_family": author_family,
            }], "audit": []},
        }
        receipt_rel = f"receipts/{prefix}.json"
        _write_json(self.request / receipt_rel, receipt)
        entry = {
            "commit": commit, "work_package": wp_id,
            "receipt_path": receipt_rel, "output_path": output_rel,
            "task_file": task_rel, "allowed_paths": paths, "files": files,
        }
        self.entries.append(entry)
        self.wp_commits.setdefault(wp_id, []).append(commit)
        return entry

    def create_audit_seat(self, wp_id, role, family, *, idx=0, pool=None, model=None,
                          raw_text=None, omit_dispatch=False, dispatch_kind="audit",
                          verdict=None, digest=None, anchor=None):
        pool = pool or f"pool-{role.lower()}-{idx}"
        model = model or f"model-{role.lower()}-{idx}"
        expected = verdict or ("PASS" if role.startswith("REVIEW") else "SUPPORT")
        raw_content = raw_text if raw_text is not None else (
            f"VERDICT: {expected}\n{wp_id}:{role}:{idx}\n")
        if isinstance(raw_content, str):
            raw_content = raw_content.encode("utf-8")
        prefix = f"{wp_id}-{role}-{idx}".replace("__", "int-").replace("/", "_")
        raw_rel = f"evidence/audits/raw-{prefix}.txt"
        _write_text(self.request / raw_rel, raw_content)
        raw_sha = _SHA(raw_content)
        task_content = b"Read-only audit task.\n"
        task_rel = "tasks/audit-task.md"
        _write_text(self.request / task_rel, task_content)
        executed = {
            "role": role, "pool": pool, "model_id": model, "family": family,
            "tier": "tier_s1", "profile_id": f"{pool}:{model}",
        }
        dispatch_rel = f"evidence/audits/dispatch-{prefix}.json"
        dispatch_receipt = {
            "schema": "dispatch-receipt/1", "dispatch_kind": dispatch_kind,
            "mode": "ask", "status": "dispatched",
            "prompt": {"task_file": task_rel, "sha256": _SHA(task_content)},
            "execution": {"exit_code": 0, "semantic_state": "ok",
                          "executed_seat": executed},
            "output": {"file": raw_rel, "bytes": len(raw_content), "sha256": raw_sha},
        }
        if not omit_dispatch:
            _write_json(self.request / dispatch_rel, dispatch_receipt)
        wp_receipt = {
            "schema": "wp-audit-receipt/1", "slice_id": self.slice_id,
            "wp_id": wp_id, "code_anchor_commit": anchor or self.anchor,
            "effective_policy_digest": digest or self.digest,
            "seat": {"role": role, "pool": pool, "model_id": model,
                     "family": family, "tier": "tier_s1"},
            "verdict": expected, "open_blockers": 0,
            "raw_receipt_path": raw_rel, "raw_receipt_sha256": raw_sha,
        }
        if not omit_dispatch:
            wp_receipt["audit_dispatch_receipt_path"] = dispatch_rel
        wp_rel = f"evidence/audits/wp-audit-{prefix}.json"
        _write_json(self.request / wp_rel, wp_receipt)
        seat_entry = {
            "role": role, "audit_receipt_path": wp_rel, "pool": pool,
            "model_id": model, "family": family, "tier": "tier_s1",
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True, "expires_at": 10000,
            "available": True, "quota_exhausted": False,
        }
        record = {
            "seat_entry": seat_entry, "wp_receipt_path": wp_rel,
            "wp_receipt": wp_receipt, "dispatch_path": dispatch_rel,
            "dispatch_receipt": dispatch_receipt, "raw_path": raw_rel,
            "raw_bytes": raw_content, "role": role, "family": family,
            "pool": pool, "model": model,
        }
        self.audit_records.setdefault(wp_id, []).append(record)
        return record

    def configure_wp_audits(self, wp_id, *, quorum=None, families=None,
                            include_process=True):
        r_min, s_min = quorum or (
            self.config["quorum_min_reviewers"],
            self.config["quorum_min_supervisors"])
        roles = [f"REVIEW-{i}" for i in range(1, r_min + 1)]
        roles += [f"SUP-{i}" for i in range(1, s_min + 1)]
        seats = []
        for idx, role in enumerate(roles):
            family = (families[idx] if families else
                      f"fam-audit-{wp_id.lower()}-{role.lower()}".replace("_", "-"))
            record = self.create_audit_seat(wp_id, role, family, idx=idx)
            seats.append(record["seat_entry"])
        wp_cfg = self.wps.setdefault(wp_id, {})
        wp_cfg["audit_seats"] = seats
        wp_cfg.setdefault("consumes_contracts", [])
        if include_process:
            sup_record = next(
                (r for r in self.audit_records[wp_id] if r["role"].startswith("SUP")),
                self.audit_records[wp_id][0])
            wp_cfg["process_supervision"] = [{
                "stage": "implementation",
                "covered_commits": list(self.wp_commits.get(wp_id, [])),
                "audit_receipt_path": sup_record["wp_receipt_path"],
                "evidence_tier": "verified_readonly_invocation",
                "handshake_passed": True, "expires_at": 10000,
                "available": True, "quota_exhausted": False,
            }]
        return wp_cfg

    def refresh_audit_receipts(self):
        for records in self.audit_records.values():
            for record in records:
                record["wp_receipt"]["code_anchor_commit"] = self.anchor
                record["wp_receipt"]["effective_policy_digest"] = self.digest
                _write_json(self.request / record["wp_receipt_path"], record["wp_receipt"])

    def prepare_common(self, *, plan_text=None, plan_approval=True,
                       config_extra=None, manifest_extra=None):
        self.write_policy(config_extra)
        self.anchor = self.entries[-1]["commit"]
        self.refresh_audit_receipts()
        plan_text = plan_text if plan_text is not None else (
            f"# Plan\n\n- **`effective_policy_digest`**: `{self.digest}`\n")
        plan_bytes = plan_text.encode("utf-8")
        _write_text(self.request / "plan.md", plan_bytes)
        self.plan_sha = _SHA(plan_bytes)
        if plan_approval:
            _make_plan_approval(self.request, self.base, self.plan_sha)
        manifest = {
            "schema": "dispatch-governance-manifest/1",
            "slice_id": self.slice_id,
            "base_commit": self.base,
            "code_anchor_commit": self.anchor,
            "audit_granularity": "work_package",
            "effective_policy_digest": self.digest,
            "plan_file_path": "plan.md",
            "plan_sha256": self.plan_sha,
            "plan_approval_receipt_path": "plan-approval-receipt.json",
            "plan_ledger_path": "plan-ledger.json",
            "exec_profile": "pool-exec:model-exec",
            "commits": list(self.entries),
            "work_packages": self.wps,
        }
        if manifest_extra:
            manifest.update(manifest_extra)
        return manifest

    def write_manifest(self, manifest, *, raw=None):
        path = self.request / "dispatch-manifest.json"
        if raw is not None:
            _write_text(path, raw)
        else:
            _write_json(path, manifest)
        return path

    def verify(self, manifest=None, **kwargs):
        if manifest is not None:
            self.write_manifest(manifest)
        return verify_dispatch_governance(
            self.repo, base_commit=kwargs.pop("base_commit", self.base),
            head_commit=kwargs.pop("head_commit", "HEAD"),
            request_dir=self.request,
            policy_path=kwargs.pop("policy_path", self.policy_path),
            now_ts=kwargs.pop("now_ts", 2000),
            global_config_path=kwargs.pop("global_config_path", self.global_path),
            **kwargs)

    def add_integration_seats(self, manifest, *, quorum=None, families=None):
        r_min, s_min = quorum or (
            self.config["quorum_min_reviewers"],
            self.config["quorum_min_supervisors"])
        roles = [f"REVIEW-{i}" for i in range(1, r_min + 1)]
        roles += [f"SUP-{i}" for i in range(1, s_min + 1)]
        seats = []
        for idx, role in enumerate(roles):
            family = families[idx] if families else f"fam-integration-{role.lower()}"
            record = self.create_audit_seat(
                "__integration__", role, family, idx=100 + idx)
            seats.append(record["seat_entry"])
        manifest["integration_audit_seats"] = seats
        return manifest

    def add_extra_author_receipt(self, rel, family, *, dispatch_kind=None,
                                 tamper_sha=False):
        prefix = Path(rel).stem
        task_rel = f"tasks/extra-{prefix}.md"
        task_bytes = b"aux execution\n"
        _write_text(self.request / task_rel, task_bytes)
        output_rel = f"outputs/extra-{prefix}.txt"
        output_bytes = f"extra {prefix}\n".encode("utf-8")
        _write_text(self.request / output_rel, output_bytes)
        out_sha = "0" * 64 if tamper_sha else _SHA(output_bytes)
        receipt = {
            "schema": "dispatch-receipt/1", "status": "dispatched", "recorded_at": 1000,
            "author_families": [family],
            "execution": {"exit_code": 0, "semantic_state": "ok", "ran_seat_role": "EXEC-1"},
            "output": {"file": output_rel, "sha256": out_sha, "bytes": len(output_bytes)},
            "prompt": {"task_file": task_rel, "sha256": _SHA(task_bytes),
                       "bytes": len(task_bytes)},
            "seats": {"execution": [{
                "role": "EXEC-1", "pool": "pool-exec", "model": "model-exec",
                "model_id": "model-exec", "profile_id": "pool-exec:model-exec",
                "family": family, "origin_family": family,
            }], "audit": []},
        }
        if dispatch_kind:
            receipt["dispatch_kind"] = dispatch_kind
        _write_json(self.request / rel, receipt)
        return rel

    def rewrite_wp_receipt(self, record, **changes):
        path = self.request / record["wp_receipt_path"]
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(changes)
        _write_json(path, data)
        return data

    def audit_source(self, wp_id, role):
        return next(r for r in self.audit_records[wp_id] if r["role"] == role)


def _codes(result):
    return {item.get("code") for item in result["violations"]}


def _build_two_wp_slice(root, *, quorum=(2, 1), allow_manual=False,
                        wp1_files=None, wp2_files=None, step_hook=None):
    fx = _WpSlice(root, quorum=quorum, allow_manual=allow_manual)
    fx.add_wp_commit("WP-1", "deepseek",
                     writes=wp1_files or {"synodx/wp1.py": "VALUE = 1\n"})
    if step_hook:
        step_hook(fx)
    fx.add_wp_commit("WP-2", "google-gemini",
                     writes=wp2_files or {"synodx/wp2.py": "VALUE = 2\n"})
    for wp_id in ("WP-1", "WP-2"):
        fx.configure_wp_audits(wp_id, quorum=quorum)
    manifest = fx.prepare_common()
    return fx, manifest


def _rewrite_extra_executed_seat(fx, rel, family):
    path = fx.request / rel
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("author_families", None)
    data["seats"] = {"execution": [], "audit": []}
    data["execution"] = {
        "exit_code": 0, "semantic_state": "ok",
        "executed_seat": {
            "role": "EXEC-1", "pool": "pool-exec", "model_id": "model-exec",
            "family": family, "origin_family": family,
            "tier": "tier_s1", "profile_id": "pool-exec:model-exec",
        },
    }
    _write_json(path, data)


def _build_slice_legacy(root, audit_granularity=None):
    fx = _WpSlice(root)
    fx.add_wp_commit("WP-1", "deepseek", writes={"synodx/wp1.py": "VALUE = 1\n"})
    fx.write_policy()
    fx.anchor = fx.entries[-1]["commit"]
    seats = [
        {"role": role, "family": f"fam-slice-{idx}", "tier": "tier_s1",
         "pool": "pool-ok", "profile_id": f"pool-ok:model-{idx}"}
        for idx, role in enumerate(_REQUIRED_AUDIT_ROLES, 1)
    ]
    manifest = {
        "schema": "dispatch-governance-manifest/1",
        "slice_id": "slice-legacy-test",
        "base_commit": fx.base,
        "code_anchor_commit": fx.anchor,
        "exec_profile": "pool-exec:model-exec",
        "commits": [fx.entries[0]],
        "final_audit_seats": seats,
    }
    if audit_granularity is not None:
        manifest["audit_granularity"] = audit_granularity
    fx.write_manifest(manifest)
    return fx, manifest


class PerWorkPackageAuditGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake_home = self.root / "_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(
            os.environ, {"HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _subroot(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_g01_legacy_slice_mode_compatibility_and_invalid_granularity(self):
        for name, granularity in (("omitted", None), ("explicit", "slice")):
            with self.subTest(granularity=granularity):
                fx, _manifest = _build_slice_legacy(
                    self._subroot(f"g01-{name}"), granularity)
                result = verify_dispatch_governance(
                    fx.repo, base_commit=fx.base, request_dir=fx.request,
                    now_ts=2000)
                self.assertTrue(result["ok"], result["violations"])
                self.assertEqual(result["violations"], [])
        fx, _manifest = _build_slice_legacy(
            self._subroot("g01-invalid"), "weird")
        bad = verify_dispatch_governance(
            fx.repo, base_commit=fx.base, request_dir=fx.request, now_ts=2000)
        self.assertFalse(bad["ok"])
        self.assertIn("invalid_audit_granularity", _codes(bad))

    def test_g02_strict_manifest_parsing_and_wp_mapping(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g02"))
        self.assertTrue(fx.verify(manifest)["ok"])
        raw = json.dumps(manifest)
        raw = raw.replace(
            '"schema": "dispatch-governance-manifest/1"',
            '"schema": "dispatch-governance-manifest/1", "schema": "dispatch-governance-manifest/1"',
            1)
        fx.write_manifest(None, raw=raw)
        dup = fx.verify()
        self.assertFalse(dup["ok"])
        self.assertIn("duplicate_manifest_key", _codes(dup))
        dup_commit = json.loads(json.dumps(manifest))
        dup_commit["commits"].append(dict(dup_commit["commits"][0]))
        res = fx.verify(dup_commit)
        self.assertIn("duplicate_manifest_commit", _codes(res))
        orphan = json.loads(json.dumps(manifest))
        orphan["work_packages"]["WP-ORPHAN"] = {
            "audit_seats": [], "process_supervision": [],
            "consumes_contracts": [],
        }
        res = fx.verify(orphan)
        self.assertIn("orphan_work_package", _codes(res))
        unknown = json.loads(json.dumps(manifest))
        unknown["commits"][1]["work_package"] = "WP-UNKNOWN"
        res = fx.verify(unknown)
        self.assertIn("unknown_work_package", _codes(res))
        missing = json.loads(json.dumps(manifest))
        missing["commits"][1]["work_package"] = ""
        res = fx.verify(missing)
        self.assertIn("missing_work_package", _codes(res))

    def test_g03_unattributed_dispatch_receipt_recursive_scan(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g03"))
        self.assertTrue(fx.verify(manifest)["ok"])
        stray = fx.request / "evidence" / "nested" / "anything.txt.json"
        _write_json(stray, {
            "schema": "dispatch-receipt/1", "dispatch_kind": "exec",
            "status": "dispatched",
        })
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        self.assertIn("unattributed_dispatch_receipt", _codes(result))

    def test_g04_per_wp_taint_isolation_and_tainted_audit_rejection(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g04-valid"))
        result = fx.verify(manifest)
        self.assertTrue(result["ok"], result["violations"])
        self.assertEqual(result["reconstructed_tainted_families"],
                         ["deepseek", "google-gemini"])
        isolated_root = self._subroot("g04-isolated")
        fx2 = _WpSlice(isolated_root)
        fx2.add_wp_commit("WP-1", "deepseek",
                          writes={"synodx/wp1.py": "VALUE = 1\n"})
        fx2.add_wp_commit("WP-2", "google-gemini",
                          writes={"synodx/wp2.py": "VALUE = 2\n"})
        fx2.configure_wp_audits(
            "WP-1", families=["google-gemini", "fam-one-a", "fam-one-b"])
        fx2.configure_wp_audits(
            "WP-2", families=["deepseek", "fam-two-a", "fam-two-b"])
        manifest2 = fx2.prepare_common()
        ok_isolated = fx2.verify(manifest2)
        self.assertTrue(ok_isolated["ok"], ok_isolated["violations"])
        tainted_root = self._subroot("g04-tainted")
        fx3, manifest3 = _build_two_wp_slice(tainted_root)
        rec = fx3.audit_source("WP-1", "REVIEW-1")
        fx3.rewrite_wp_receipt(rec, seat=dict(rec["wp_receipt"]["seat"], family="deepseek"))
        dispatch_path = fx3.request / rec["dispatch_path"]
        dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
        dispatch["execution"]["executed_seat"]["family"] = "deepseek"
        _write_json(dispatch_path, dispatch)
        bad = fx3.verify(manifest3)
        self.assertFalse(bad["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(bad))

    def test_g05_three_layer_audit_receipt_binding_rejections(self):
        cases = ("missing_dispatch", "output_sha", "verdict", "duplicate_raw")
        for case in cases:
            with self.subTest(case=case):
                fx, manifest = _build_two_wp_slice(self._subroot(f"g05-{case}"))
                rec = fx.audit_source("WP-1", "REVIEW-1")
                if case == "missing_dispatch":
                    data = json.loads((fx.request / rec["wp_receipt_path"]).read_text(encoding="utf-8"))
                    data.pop("audit_dispatch_receipt_path", None)
                    _write_json(fx.request / rec["wp_receipt_path"], data)
                    expected = "audit_dispatch_receipt_missing"
                elif case == "output_sha":
                    dispatch_path = fx.request / rec["dispatch_path"]
                    dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
                    dispatch["output"]["sha256"] = "0" * 64
                    _write_json(dispatch_path, dispatch)
                    expected = "audit_dispatch_output_mismatch"
                elif case == "verdict":
                    raw = b"VERDICT: BLOCK\nbad\n"
                    _write_text(fx.request / rec["raw_path"], raw)
                    sha = _SHA(raw)
                    fx.rewrite_wp_receipt(rec, raw_receipt_sha256=sha)
                    dispatch_path = fx.request / rec["dispatch_path"]
                    dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
                    dispatch["output"].update(bytes=len(raw), sha256=sha)
                    _write_json(dispatch_path, dispatch)
                    expected = "audit_verdict_invalid"
                else:
                    other = fx.audit_source("WP-1", "REVIEW-2")
                    fx.rewrite_wp_receipt(
                        other, raw_receipt_sha256=rec["wp_receipt"]["raw_receipt_sha256"])
                    expected = "duplicate_audit_receipt_reused"
                result = fx.verify(manifest)
                self.assertFalse(result["ok"], case)
                self.assertIn(expected, _codes(result))

    def test_g06_process_supervision_binding_and_coverage(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g06-review"))
        review = fx.audit_source("WP-1", "REVIEW-1")
        manifest["work_packages"]["WP-1"]["process_supervision"][0]["audit_receipt_path"] = (
            review["wp_receipt_path"])
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        self.assertIn("process_supervision_review_reused", _codes(result))
        fx2, manifest2 = _build_two_wp_slice(self._subroot("g06-coverage"))
        manifest2["work_packages"]["WP-1"]["process_supervision"][0]["covered_commits"] = []
        result2 = fx2.verify(manifest2)
        self.assertFalse(result2["ok"])
        self.assertIn("process_supervision_coverage_missing", _codes(result2))
        fx3, manifest3 = _build_two_wp_slice(self._subroot("g06-valid"))
        wp1_sup = fx3.audit_source("WP-1", "SUP-1")
        extra_sup = fx3.create_audit_seat(
            "WP-1", "SUP-1", wp1_sup["family"], idx=50)
        manifest3["work_packages"]["WP-1"]["process_supervision"] = [{
            "stage": "verification",
            "covered_commits": list(fx3.wp_commits["WP-1"]),
            "audit_receipt_path": extra_sup["wp_receipt_path"],
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True, "expires_at": 10000,
        }]
        valid = fx3.verify(manifest3)
        self.assertTrue(valid["ok"], valid["violations"])

    def test_g07_relative_and_absolute_import_ast_trigger_integration(self):
        for name, wp2_path, wp2_code in (
            ("relative-one", "synodx/orchestration/dispatch/dispatch_seats.py",
             "from .dispatch_probe import probe_items\nVALUE = 1\n"),
            ("relative-two", "synodx/orchestration/dispatch/pkg/a.py",
             "from ..dispatch_probe import probe_items\nVALUE = 1\n"),
            ("absolute", "synodx/orchestration/dispatch/dispatch_seats.py",
             "from synodx.orchestration.dispatch.dispatch_probe import probe_items\nVALUE = 1\n"),
        ):
            with self.subTest(case=name):
                fx = _WpSlice(self._subroot(f"g07-{name}"))
                fx.add_wp_commit("WP-1", "deepseek", writes={
                    "synodx/orchestration/dispatch/dispatch_probe.py": "def probe_items():\n    return []\n"})
                fx.add_wp_commit("WP-2", "google-gemini",
                                 writes={wp2_path: wp2_code})
                fx.configure_wp_audits("WP-1")
                fx.configure_wp_audits("WP-2")
                manifest = fx.prepare_common()
                missing = fx.verify(manifest)
                self.assertFalse(missing["ok"])
                self.assertIn("integration_audit_seats_missing", _codes(missing))
                fx.add_integration_seats(manifest)
                passed = fx.verify(manifest)
                self.assertTrue(passed["ok"], passed["violations"])

    def test_g07_explicit_consumes_contracts_triggers_integration(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g07-contracts"))
        manifest["work_packages"]["WP-1"]["consumes_contracts"] = [{
            "producer_wp": "WP-2", "contract_id": "dispatch-receipt",
            "contract_version": "1"}]
        missing = fx.verify(manifest)
        self.assertFalse(missing["ok"])
        self.assertIn("integration_audit_seats_missing", _codes(missing))
        fx.add_integration_seats(manifest)
        passed = fx.verify(manifest)
        self.assertTrue(passed["ok"], passed["violations"])

    def test_g08_shared_file_and_git_rename_overlap_integration_taint(self):
        shared_root = self._subroot("g08-shared")
        fx = _WpSlice(shared_root, base_files={"synodx/shared.py": "VALUE = 0\n"})
        fx.add_wp_commit("WP-1", "deepseek",
                         writes={"synodx/shared.py": "VALUE = 1\n"})
        fx.add_wp_commit("WP-2", "google-gemini",
                         writes={"synodx/shared.py": "VALUE = 2\n"})
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        manifest = fx.prepare_common()
        missing = fx.verify(manifest)
        self.assertFalse(missing["ok"])
        self.assertIn("integration_audit_seats_missing", _codes(missing))
        fx.add_integration_seats(manifest)
        self.assertTrue(fx.verify(manifest)["ok"])
        fx.add_integration_seats(
            manifest, families=["deepseek", "fam-int-two", "fam-int-three"])
        tainted = fx.verify(manifest)
        self.assertFalse(tainted["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(tainted))
        rename_root = self._subroot("g08-rename")
        fx2 = _WpSlice(rename_root, base_files={
            "synodx/old.py": "VALUE = 1\nOTHER = 2\n"})
        entry1 = fx2.add_wp_commit(
            "WP-1", "deepseek", renames=[("synodx/old.py", "synodx/new.py")])
        self.assertEqual(entry1["files"][0].get("status"), "R")
        fx2.add_wp_commit("WP-2", "google-gemini", writes={
            "synodx/old.py": "VALUE = 9\nOTHER = 8\n"})
        fx2.configure_wp_audits("WP-1")
        fx2.configure_wp_audits("WP-2")
        manifest2 = fx2.prepare_common()
        missing2 = fx2.verify(manifest2)
        self.assertFalse(missing2["ok"])
        self.assertIn("integration_audit_seats_missing", _codes(missing2))
        fx2.add_integration_seats(manifest2)
        self.assertTrue(fx2.verify(manifest2)["ok"])

    def test_g09_quorum_inheritance_3_plus_2_without_downgrade(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g09-valid"), quorum=(3, 2))
        passed = fx.verify(manifest)
        self.assertTrue(passed["ok"], passed["violations"])
        downgraded = json.loads(json.dumps(manifest))
        downgraded["work_packages"]["WP-1"]["audit_seats"] = (
            downgraded["work_packages"]["WP-1"]["audit_seats"][:3])
        partial = fx.verify(downgraded)
        self.assertFalse(partial["ok"])
        incomplete = [v for v in partial["violations"]
                      if v.get("code") == "audit_roles_incomplete"
                      and v.get("wp_id") == "WP-1"]
        self.assertTrue(incomplete, partial["violations"])
        fx2 = _WpSlice(self._subroot("g09-integration"), quorum=(3, 2),
                       base_files={"synodx/shared.py": "VALUE = 0\n"})
        fx2.add_wp_commit("WP-1", "deepseek",
                          writes={"synodx/shared.py": "VALUE = 1\n"})
        fx2.add_wp_commit("WP-2", "google-gemini",
                          writes={"synodx/shared.py": "VALUE = 2\n"})
        fx2.configure_wp_audits("WP-1", quorum=(3, 2))
        fx2.configure_wp_audits("WP-2", quorum=(3, 2))
        manifest2 = fx2.prepare_common()
        fx2.add_integration_seats(manifest2, quorum=(3, 2))
        self.assertTrue(fx2.verify(manifest2)["ok"])
        manifest2["integration_audit_seats"] = manifest2["integration_audit_seats"][:3]
        partial2 = fx2.verify(manifest2)
        self.assertFalse(partial2["ok"])
        incomplete2 = [v for v in partial2["violations"]
                       if v.get("code") == "audit_roles_incomplete"
                       and v.get("wp_id") == "__integration__"]
        self.assertTrue(incomplete2, partial2["violations"])

    def test_g10_slice_mode_baseline_gate_remains_aligned(self):
        fx, manifest = _build_slice_legacy(self._subroot("g10"), None)
        result = verify_dispatch_governance(
            fx.repo, base_commit=fx.base, head_commit=_rev(fx.repo),
            request_dir=fx.request, now_ts=2000)
        self.assertTrue(result["ok"], result["violations"])
        self.assertEqual(result["violations"], [])
        self.assertEqual(result["base_commit"], fx.base)
        self.assertEqual(result["resolved_head_commit"], manifest["code_anchor_commit"])

    def test_g12_policy_digest_plan_binding_and_plan_digest_checks(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g12-drift"))
        _write_json(fx.policy_path, dict(fx.config, allow_manual_audit_receipts=True))
        drift = fx.verify(manifest)
        self.assertFalse(drift["ok"])
        self.assertIn("effective_policy_drift", _codes(drift))
        fx_global, manifest_global = _build_two_wp_slice(self._subroot("g12-global"))
        _write_json(fx_global.global_path, {
            "schema": "user-global-config/1", "pool_gates": {"pool-g": False}})
        drift_global = fx_global.verify(manifest_global)
        self.assertFalse(drift_global["ok"])
        self.assertIn("effective_policy_drift", _codes(drift_global))
        fx_bad, manifest_bad = _build_two_wp_slice(self._subroot("g12-schema"))
        _write_json(fx_bad.policy_path, {"schema": "user-model-selection-policy/1"})
        invalid = fx_bad.verify(manifest_bad)
        self.assertFalse(invalid["ok"])
        self.assertIn("effective_policy_invalid", _codes(invalid))
        fx_plan, manifest_plan = _build_two_wp_slice(self._subroot("g12-approval"))
        manifest_plan.pop("plan_approval_receipt_path")
        missing_approval = fx_plan.verify(manifest_plan)
        self.assertFalse(missing_approval["ok"])
        self.assertIn("blocked_by_plan_review", _codes(missing_approval))

    def test_require_plan_review_slice_gate_and_policy_unverifiable(self):
        fx, manifest = _build_slice_legacy(self._subroot("pr-slice"), None)
        default = verify_dispatch_governance(
            fx.repo, base_commit=fx.base, request_dir=fx.request,
            policy_path=fx.policy_path, now_ts=2000)
        self.assertTrue(default["ok"], default["violations"])
        fx.write_policy({"require_plan_review": True})
        blocked = verify_dispatch_governance(
            fx.repo, base_commit=fx.base, request_dir=fx.request,
            policy_path=fx.policy_path, now_ts=2000)
        self.assertFalse(blocked["ok"])
        reasons = [v.get("reason") for v in blocked["violations"]
                   if v.get("code") == "blocked_by_plan_review"]
        self.assertEqual(reasons, ["missing_plan_approval_receipt"])
        plan_sha = _SHA(b"frozen plan")
        _make_plan_approval(fx.request, fx.base, plan_sha)
        manifest["plan_sha256"] = plan_sha
        manifest["plan_approval_receipt_path"] = "plan-approval-receipt.json"
        manifest["plan_ledger_path"] = "plan-ledger.json"
        fx.write_manifest(manifest)
        approved = verify_dispatch_governance(
            fx.repo, base_commit=fx.base, request_dir=fx.request,
            policy_path=fx.policy_path, now_ts=2000)
        self.assertTrue(approved["ok"], approved["violations"])
        fx_bad, _ = _build_slice_legacy(self._subroot("pr-slice-corrupt"), None)
        fx_bad.policy_path.write_text("{broken", encoding="utf-8")
        bad = verify_dispatch_governance(
            fx_bad.repo, base_commit=fx_bad.base, request_dir=fx_bad.request,
            policy_path=fx_bad.policy_path, now_ts=2000)
        self.assertFalse(bad["ok"])
        self.assertIn("governance_policy_unverifiable", _codes(bad))
        fx_iso, _ = _build_slice_legacy(self._subroot("pr-slice-isolated"), None)
        _write_json(fx_iso.repo / "coordination" / "project-config.json", {
            "schema": "project-coop-config/1", "require_plan_review": "bad"})
        isolated = verify_dispatch_governance(
            fx_iso.repo, base_commit=fx_iso.base, request_dir=fx_iso.request,
            now_ts=2000)
        self.assertTrue(isolated["ok"], isolated["violations"])
        self.assertNotIn("governance_policy_unverifiable", _codes(isolated))

    def test_require_plan_review_work_package_key_and_corrupt_policy(self):
        fx = _WpSlice(self._subroot("pr-wp"))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        manifest = fx.prepare_common(config_extra={"require_plan_review": True})
        result = fx.verify(manifest)
        self.assertTrue(result["ok"], result["violations"])
        _write_json(fx.policy_path, dict(fx.config, require_plan_review="yes"))
        bad = fx.verify(manifest)
        self.assertFalse(bad["ok"])
        self.assertIn("effective_policy_invalid", _codes(bad))
        self.assertIn("governance_policy_unverifiable", _codes(bad))
        fx2 = _WpSlice(self._subroot("pr-wp-missing"))
        fx2.add_wp_commit("WP-1", "deepseek")
        fx2.add_wp_commit("WP-2", "google-gemini")
        fx2.configure_wp_audits("WP-1")
        fx2.configure_wp_audits("WP-2")
        manifest2 = fx2.prepare_common()
        manifest2.pop("plan_approval_receipt_path")
        missing = fx2.verify(manifest2)
        self.assertFalse(missing["ok"])
        self.assertIn("blocked_by_plan_review", _codes(missing))

    def test_require_plan_review_fails_closed_on_missing_or_directory_policy_path(self):
        slice_fx, _ = _build_slice_legacy(self._subroot("pr-slice-missing-path"), None)
        slice_dir = slice_fx.request / "policy-dir"
        slice_dir.mkdir()
        for bad_path in (slice_fx.request / "typo.json", slice_dir):
            with self.subTest(mode="slice", path=bad_path.name):
                result = verify_dispatch_governance(
                    slice_fx.repo, base_commit=slice_fx.base,
                    request_dir=slice_fx.request, policy_path=bad_path, now_ts=2000)
                self.assertFalse(result["ok"])
                self.assertIn("governance_policy_unverifiable", _codes(result))
        wp_fx = _WpSlice(self._subroot("pr-wp-missing-path"))
        wp_fx.add_wp_commit("WP-1", "deepseek")
        wp_fx.add_wp_commit("WP-2", "google-gemini")
        wp_fx.configure_wp_audits("WP-1")
        wp_fx.configure_wp_audits("WP-2")
        manifest = wp_fx.prepare_common()
        witness = wp_fx.verify(manifest)
        self.assertTrue(witness["ok"], witness["violations"])
        wp_dir = wp_fx.request / "policy-dir"
        wp_dir.mkdir()
        for bad_path in (wp_fx.request / "typo.json", wp_dir):
            with self.subTest(mode="work_package", path=bad_path.name):
                result = wp_fx.verify(manifest, policy_path=bad_path)
                self.assertFalse(result["ok"])
                self.assertIn("governance_policy_unverifiable", _codes(result))
                self.assertIn("effective_policy_invalid", _codes(result))

    def test_g12_plan_markdown_policy_digest_variants(self):
        cases = (
            ("missing", "# Plan\n\nno digest line\n", "plan_policy_digest_missing"),
            ("duplicate",
             "digest missing placeholder\n", "plan_policy_digest_duplicate"),
            ("mismatch", "x", "plan_policy_digest_mismatch"),
        )
        for name, template, expected in cases:
            with self.subTest(case=name):
                fx = _WpSlice(self._subroot(f"g12-{name}"))
                fx.add_wp_commit("WP-1", "deepseek")
                fx.add_wp_commit("WP-2", "google-gemini")
                fx.configure_wp_audits("WP-1")
                fx.configure_wp_audits("WP-2")
                digest = fx.write_policy()
                if name == "missing":
                    plan_text = template
                elif name == "duplicate":
                    plan_text = (
                        f"- effective_policy_digest: {digest}\n"
                        f"* **`effective_policy_digest`**: `{digest}`\n")
                else:
                    plan_text = f"- effective_policy_digest: {'0' * 64}\n"
                manifest = fx.prepare_common(plan_text=plan_text)
                result = fx.verify(manifest)
                self.assertFalse(result["ok"], name)
                self.assertIn(expected, _codes(result))
        fx_missing_file = _WpSlice(self._subroot("g12-file-missing"))
        fx_missing_file.add_wp_commit("WP-1", "deepseek")
        fx_missing_file.add_wp_commit("WP-2", "google-gemini")
        fx_missing_file.configure_wp_audits("WP-1")
        fx_missing_file.configure_wp_audits("WP-2")
        manifest_missing_file = fx_missing_file.prepare_common()
        manifest_missing_file["plan_file_path"] = "absent-plan.md"
        missing_file = fx_missing_file.verify(manifest_missing_file)
        self.assertIn("plan_file_missing", _codes(missing_file))
        fx_bad_sha = _WpSlice(self._subroot("g12-file-sha"))
        fx_bad_sha.add_wp_commit("WP-1", "deepseek")
        fx_bad_sha.add_wp_commit("WP-2", "google-gemini")
        fx_bad_sha.configure_wp_audits("WP-1")
        fx_bad_sha.configure_wp_audits("WP-2")
        manifest_bad_sha = fx_bad_sha.prepare_common()
        manifest_bad_sha["plan_sha256"] = "f" * 64
        bad_sha = fx_bad_sha.verify(manifest_bad_sha)
        self.assertIn("plan_file_digest_mismatch", _codes(bad_sha))

    def test_g12_policy_modified_in_slice_rejected(self):
        fx = _WpSlice(self._subroot("g12-policy-tracked"))
        fx.policy_path = fx.repo / "coordination" / "project-config.json"
        fx.add_wp_commit("WP-1", "deepseek", writes={
            "synodx/wp1.py": "VALUE = 1\n",
            "coordination/project-config.json": json.dumps(fx.config, indent=2),
        })
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        manifest = fx.prepare_common()
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        self.assertIn("policy_modified_in_slice", _codes(result))

    def test_g13_fake_audit_receipt_and_extra_receipt_paths(self):
        fx, manifest = _build_two_wp_slice(self._subroot("g13-fake"))
        fake_path = fx.request / "evidence" / "audit-dispatches" / "fake.json"
        _write_json(fake_path, {
            "schema": "dispatch-receipt/1", "dispatch_kind": "audit",
            "mode": "ask", "status": "dispatched",
            "execution": {"exit_code": 0, "semantic_state": "ok",
                          "executed_seat": {"role": "REVIEW-1", "pool": "pool-a",
                                            "model_id": "model-a", "family": "fam-fake",
                                            "tier": "tier_s1", "profile_id": "pool-a:model-a"}},
            "output": {"file": "evidence/audit-dispatches/fake.json",
                       "bytes": 10, "sha256": "0" * 64},
        })
        fake_result = fx.verify(manifest)
        self.assertFalse(fake_result["ok"])
        self.assertTrue(any(v.get("code") == "unattributed_dispatch_receipt"
                            and "fake.json" in str(v.get("path"))
                            for v in fake_result["violations"]), fake_result["violations"])
        fx2, manifest2 = _build_two_wp_slice(self._subroot("g13-extra-valid"))
        extra_rel = fx2.add_extra_author_receipt(
            "evidence/extra/aux.json", "fam-extra-taint")
        manifest2["work_packages"]["WP-1"]["extra_receipt_paths"] = [extra_rel]
        valid = fx2.verify(manifest2)
        self.assertTrue(valid["ok"], valid["violations"])
        self.assertIn("fam-extra-taint", valid["reconstructed_tainted_families"])
        fx3, manifest3 = _build_two_wp_slice(self._subroot("g13-extra-tainted"))
        wp1_review_family = fx3.audit_source("WP-1", "REVIEW-1")["family"]
        extra_rel3 = fx3.add_extra_author_receipt(
            "evidence/extra/aux.json", wp1_review_family)
        manifest3["work_packages"]["WP-1"]["extra_receipt_paths"] = [extra_rel3]
        tainted = fx3.verify(manifest3)
        self.assertFalse(tainted["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(tainted))
        fx4, manifest4 = _build_two_wp_slice(self._subroot("g13-extra-invalid"))
        extra_bad = fx4.add_extra_author_receipt(
            "evidence/extra/bad.json", "fam-extra-bad", tamper_sha=True)
        manifest4["work_packages"]["WP-1"]["extra_receipt_paths"] = [extra_bad]
        bad = fx4.verify(manifest4)
        self.assertFalse(bad["ok"])
        self.assertIn("extra_receipt_invalid", _codes(bad))
        fx5, manifest5 = _build_two_wp_slice(self._subroot("g13-extra-audit"))
        extra_audit = fx5.add_extra_author_receipt(
            "evidence/extra/audit-receipt.json", "fam-extra-audit",
            dispatch_kind="audit")
        manifest5["work_packages"]["WP-1"]["extra_receipt_paths"] = [extra_audit]
        bad_audit = fx5.verify(manifest5)
        self.assertFalse(bad_audit["ok"])
        self.assertIn("extra_receipt_audit_forbidden", _codes(bad_audit))

    def test_p2_b01_process_supervision_requires_attested_sup_and_audit_quorum(self):
        fx, manifest = _build_two_wp_slice(self._subroot("p2-b01-sup"))
        no_sup = json.loads(json.dumps(manifest))
        wp = no_sup["work_packages"]["WP-1"]
        wp["audit_seats"] = [s for s in wp["audit_seats"]
                             if not str(s.get("role", "")).startswith("SUP")]
        for key in ("evidence_tier", "handshake_passed", "expires_at", "evidence"):
            wp["process_supervision"][0].pop(key, None)
        result = fx.verify(no_sup)
        self.assertFalse(result["ok"])
        self.assertIn("audit_roles_incomplete", _codes(result))
        self.assertIn("audit_seat_unverified", _codes(result))
        for label, value in (("string", "not-a-list"), ("empty", []),
                             ("malformed", ["bad-entry"]), ("dict", {"stage": "impl"})):
            with self.subTest(case=label):
                bad = json.loads(json.dumps(manifest))
                bad["work_packages"]["WP-1"]["process_supervision"] = value
                res = fx.verify(bad)
                self.assertFalse(res["ok"], label)
                codes = _codes(res)
                self.assertTrue(
                    {"process_supervision_missing", "process_supervision_invalid"} & codes,
                    res["violations"])

    def test_p2_b02_taint_executed_seat_attestation_and_audit_commit_receipts(self):
        fx, manifest = _build_two_wp_slice(self._subroot("p2-b02-extra"))
        review_family = fx.audit_source("WP-1", "REVIEW-1")["family"]
        extra_rel = fx.add_extra_author_receipt(
            "evidence/extra/aux.json", review_family)
        _rewrite_extra_executed_seat(fx, extra_rel, review_family)
        manifest["work_packages"]["WP-1"]["extra_receipt_paths"] = [extra_rel]
        extra_result = fx.verify(manifest)
        self.assertFalse(extra_result["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(extra_result))
        fx2, manifest2 = _build_two_wp_slice(self._subroot("p2-b02-attest"))
        review_family2 = fx2.audit_source("WP-1", "REVIEW-1")["family"]
        att_rel = fx2.add_extra_author_receipt(
            "attestations/att.json", review_family2)
        _rewrite_extra_executed_seat(fx2, att_rel, review_family2)
        manifest2["commits"][0]["attestation_receipt_path"] = att_rel
        att_result = fx2.verify(manifest2)
        self.assertFalse(att_result["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(att_result))
        self.assertNotIn("attestation_receipt_invalid", _codes(att_result))
        fx3, manifest3 = _build_two_wp_slice(self._subroot("p2-b02-bad-attest"))
        bad_rel = fx3.add_extra_author_receipt(
            "evidence/attest-bad.json", "fam-extra-bad", tamper_sha=True)
        manifest3["commits"][0]["attestation_receipt_path"] = bad_rel
        bad_att = fx3.verify(manifest3)
        self.assertFalse(bad_att["ok"])
        self.assertIn("attestation_receipt_invalid", _codes(bad_att))
        self.assertIn("unattributed_dispatch_receipt", _codes(bad_att))
        fx4, manifest4 = _build_two_wp_slice(self._subroot("p2-b02-audit-commit"))
        receipt_file = fx4.request / manifest4["commits"][0]["receipt_path"]
        data = json.loads(receipt_file.read_text(encoding="utf-8"))
        data["dispatch_kind"] = "audit"
        _write_json(receipt_file, data)
        audit_commit = fx4.verify(manifest4)
        self.assertFalse(audit_commit["ok"])
        self.assertIn("commit_receipt_audit_forbidden", _codes(audit_commit))

    def test_p2_b03_duplicate_seat_profile_and_family_mismatch(self):
        fx, manifest = _build_two_wp_slice(self._subroot("p2-b03"))
        for role in ("REVIEW-1", "REVIEW-2"):
            rec = fx.audit_source("WP-1", role)
            fx.rewrite_wp_receipt(
                rec, seat=dict(rec["wp_receipt"]["seat"],
                               pool="pool-dup", model_id="model-dup"))
            dispatch_path = fx.request / rec["dispatch_path"]
            dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
            dispatch["execution"]["executed_seat"].update(
                pool="pool-dup", model_id="model-dup",
                profile_id="pool-dup:model-dup")
            _write_json(dispatch_path, dispatch)
            for entry in manifest["work_packages"]["WP-1"]["audit_seats"]:
                if entry.get("role") == role:
                    entry.update(pool="pool-dup", model_id="model-dup")
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        codes = _codes(result)
        self.assertIn("duplicate_audit_seat_profile", codes)
        self.assertIn("audit_seat_family_mismatch", codes)

    def test_p2_b03_cross_group_seat_and_family_isolation(self):
        """process_supervision may not reuse an audit seat profile/family across groups."""
        def _rebind_sup2(fx, manifest, family):
            review1 = fx.audit_source("WP-1", "REVIEW-1")
            extra = fx.create_audit_seat(
                "WP-1", "SUP-2", family, idx=90,
                pool=review1["pool"], model=review1["model"])
            manifest["work_packages"]["WP-1"]["process_supervision"] = [{
                "stage": "verification",
                "covered_commits": list(fx.wp_commits["WP-1"]),
                "audit_receipt_path": extra["wp_receipt_path"],
                "evidence_tier": "verified_readonly_invocation",
                "handshake_passed": True, "expires_at": 10000,
                "available": True, "quota_exhausted": False,
            }]
            return fx.verify(manifest)

        fx, manifest = _build_two_wp_slice(self._subroot("p2-b03-cross-same"))
        same = _rebind_sup2(fx, manifest, fx.audit_source("WP-1", "REVIEW-1")["family"])
        self.assertFalse(same["ok"])
        self.assertTrue(
            {"audit_family_not_distinct", "duplicate_audit_seat_profile"} & _codes(same),
            same["violations"])

        fx2, manifest2 = _build_two_wp_slice(self._subroot("p2-b03-cross-other"))
        other = _rebind_sup2(fx2, manifest2, "fam-cross-group-b03")
        self.assertFalse(other["ok"])
        self.assertTrue(
            {"duplicate_audit_seat_profile", "audit_seat_family_mismatch"} & _codes(other),
            other["violations"])

        fx3, manifest3 = _build_two_wp_slice(self._subroot("p2-b03-cross-valid"))
        self.assertTrue(fx3.verify(manifest3)["ok"], fx3.verify(manifest3)["violations"])

    def test_p2_b04_default_disabled_pool_and_autodiscovered_policy_tracking(self):
        fx = _WpSlice(self._subroot("p2-b04-pool"))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        observed = {"pool-exec"}
        for cfg in fx.wps.values():
            observed |= {seat["pool"] for seat in cfg.get("audit_seats", [])}
        omitted = next(seat["pool"] for seat in fx.wps["WP-1"]["audit_seats"]
                       if seat["role"].startswith("SUP"))
        gates = {pool: True for pool in observed if pool != omitted}
        fx.config.update({
            "default_pool_enabled": False, "enforce_pool_gates": True,
            "pool_gates": gates,
        })
        manifest = fx.prepare_common()
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        disabled = [v for v in result["violations"]
                    if v.get("code") == "disabled_pool_used"]
        self.assertTrue(any(omitted in (v.get("pools") or [])
                            for v in disabled), result["violations"])
        fx2 = _WpSlice(self._subroot("p2-b04-policy"))
        fx2.policy_path = fx2.repo / "coordination" / "project-config.json"
        fx2.add_wp_commit("WP-1", "deepseek", writes={
            "synodx/wp1.py": "VALUE = 1\n",
            "coordination/project-config.json": json.dumps(fx2.config, indent=2),
        })
        fx2.add_wp_commit("WP-2", "google-gemini")
        fx2.configure_wp_audits("WP-1")
        fx2.configure_wp_audits("WP-2")
        manifest2 = fx2.prepare_common()
        auto_result = fx2.verify(manifest2, policy_path=None)
        self.assertFalse(auto_result["ok"])
        self.assertIn("policy_modified_in_slice", _codes(auto_result))

    def test_p2_m04_slice_id_reserved_ids_and_cross_scope_reuse(self):
        fx, manifest = _build_two_wp_slice(self._subroot("p2-m04"))
        missing = json.loads(json.dumps(manifest))
        missing.pop("slice_id")
        missing_result = fx.verify(missing)
        self.assertFalse(missing_result["ok"])
        self.assertIn("missing_slice_id", _codes(missing_result))
        rec = fx.audit_source("WP-1", "REVIEW-1")
        fx.rewrite_wp_receipt(rec, slice_id="other-slice")
        mismatch = fx.verify(manifest)
        self.assertFalse(mismatch["ok"])
        self.assertIn("audit_receipt_slice_mismatch", _codes(mismatch))
        fx.rewrite_wp_receipt(rec, slice_id=fx.slice_id)
        for reserved in ("__integration__", "integration"):
            with self.subTest(reserved=reserved):
                bad = json.loads(json.dumps(manifest))
                bad["commits"][1]["work_package"] = reserved
                bad["work_packages"][reserved] = bad["work_packages"].pop("WP-2")
                res = fx.verify(bad)
                self.assertFalse(res["ok"])
                self.assertIn("reserved_work_package_id", _codes(res))
        reuse = json.loads(json.dumps(manifest))
        reuse["work_packages"]["WP-1"]["consumes_contracts"] = [{
            "producer_wp": "WP-2", "contract_id": "c1", "contract_version": "1"}]
        fx.add_integration_seats(reuse)
        wp_review = fx.audit_source("WP-1", "REVIEW-1")
        reuse["integration_audit_seats"][0] = json.loads(json.dumps(wp_review["seat_entry"]))
        reuse_result = fx.verify(reuse)
        self.assertFalse(reuse_result["ok"])
        self.assertIn("duplicate_audit_receipt_reused", _codes(reuse_result))

    def test_p2_m05_invalid_pool_gates_returns_structured_violation(self):
        fx, manifest = _build_two_wp_slice(self._subroot("p2-m05"))
        _write_json(fx.policy_path, dict(fx.config, pool_gates={"pool-x": "invalid"}))
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        self.assertIn("effective_policy_invalid", _codes(result))


class RealAuditDispatchEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake_home = self.root / "_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(
            os.environ, {"HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.global_path = self.fake_home / ".synodx" / "user-config.json"

    def _run_cli(self, *argv):
        parser = argparse.ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(("dispatch", *argv))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_dispatch_subcommand(args)
        return code, json.loads(output.getvalue())

    def _write_project_models(self, root, models):
        base = root / ".git" / "synodx"
        _write_json(base / "discovered-models.json", {"models": models})
        executors = []
        for idx, item in enumerate(models):
            script = root / f"audit-executor-{idx}.py"
            role = "SUP-1" if item["origin_family"] == "fam-sup" else "REVIEW-1"
            expected = "SUPPORT" if role.startswith("SUP") else "PASS"
            script.write_text(
                "import sys\nsys.stdin.buffer.read()\n"
                f"sys.stdout.write({('VERDICT: ' + expected + chr(10) + item['model_id'] + chr(10))!r})\n",
                encoding="utf-8")
            executors.append({
                "pool": item["pool"], "model_id": item["model_id"],
                "modes": ["ask"], "declared_readonly": True,
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            })
        _write_json(base / "turn-executors.json", {"executors": executors})

    def _write_config(self, root):
        config_path = root / "coordination" / "project-config.json"
        cfg = {
            "schema": "project-coop-config/1", "project_id": "wp-g2-real",
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "allowed_audit_granularities": ["slice", "work_package"],
            "allow_manual_audit_receipts": False,
        }
        _write_json(config_path, cfg)
        view = load_effective_config(
            root, project_config_path=config_path, global_config_path=self.global_path)
        return config_path, compute_effective_governance_policy_digest(view["effective"])

    def _init_real_dispatch_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "core.autocrlf", "false")
        _write_text(repo / "README.md", "base\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        base = _rev(repo)
        _write_text(repo / "synodx" / "wp1.py", "VALUE = 1\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "wp1")
        head = _rev(repo)
        files = _py_commit_files(repo, head)
        request = repo / "coordination" / "requests" / "slice-real"
        request.mkdir(parents=True)
        models = [
            {"pool": "pool-r1", "model_id": "model-r1", "runtime": "pool-r1",
             "origin_family": "fam-r1", "capability_tier": "tier_s1",
             "model_source": "official"},
            {"pool": "pool-r2", "model_id": "model-r2", "runtime": "pool-r2",
             "origin_family": "fam-r2", "capability_tier": "tier_s1",
             "model_source": "official"},
            {"pool": "pool-s1", "model_id": "model-s1", "runtime": "pool-s1",
             "origin_family": "fam-sup", "capability_tier": "tier_s1",
             "model_source": "official"},
        ]
        self._write_project_models(repo, models)
        config_path, digest = self._write_config(repo)
        for item in models:
            record_evidence(
                repo, pool=item["pool"], model=item["model_id"],
                evidence_tier="verified_readonly_invocation",
                now_ts=_NOW - 10, ttl_seconds=3600)
        task_path = request / "tasks" / "audit.md"
        _write_text(task_path, "Review the work package.\n")
        return repo, base, head, files, request, config_path, digest, task_path

    def _dispatch_real_audit_seats(self, repo, request, config_path, digest,
                                   task_path, head):
        audit_specs = [
            ("REVIEW-1", "pool-r1", "model-r1", "fam-r1"),
            ("REVIEW-2", "pool-r2", "model-r2", "fam-r2"),
            ("SUP-1", "pool-s1", "model-s1", "fam-sup"),
        ]
        seat_entries = []
        for role, pool, model, family in audit_specs:
            raw_path = request / "evidence" / "raw" / f"{role}.txt"
            wp_path = request / "evidence" / "audits" / f"{role}.json"
            receipt_path = request / "evidence" / "audits" / f"dispatch-{role}.json"
            code, receipt = self._run_cli(
                "--task-file", str(task_path), "--project-root", str(repo),
                "--policy", str(config_path), "--audit-exec-seat", role,
                "--audit-seat-pool", pool, "--audit-seat-model", model,
                "--raw-output", str(raw_path), "--wp-audit-receipt", str(wp_path),
                "--wp-id", "WP-1", "--slice-id", "slice-real",
                "--code-anchor", head, "--receipt", str(receipt_path),
                "--now-ts", str(_NOW))
            self.assertEqual(code, 0, receipt)
            self.assertEqual(receipt["dispatch_kind"], "audit")
            wp_data = json.loads(wp_path.read_text(encoding="utf-8"))
            self.assertEqual(wp_data["effective_policy_digest"], digest)
            seat_entries.append({
                "role": role,
                "audit_receipt_path": request.joinpath(
                    "evidence", "audits", f"{role}.json").relative_to(request).as_posix(),
                "pool": pool, "model_id": model, "family": family, "tier": "tier_s1",
                "evidence_tier": "verified_readonly_invocation",
                "handshake_passed": True, "expires_at": 10000,
                "available": True, "quota_exhausted": False,
            })
        return seat_entries

    def _write_real_manifest(self, request, base, head, digest, files, seat_entries):
        _write_text(request / "tasks" / "wp1.md",
                    "## Exclusive Write Set\n- `synodx/wp1.py`\n")
        task1_bytes = (request / "tasks" / "wp1.md").read_bytes()
        output1_bytes = f"done {head}\n".encode("utf-8")
        _write_text(request / "outputs" / "wp1.txt", output1_bytes)
        author_receipt = {
            "schema": "dispatch-receipt/1", "status": "dispatched", "recorded_at": 1000,
            "author_families": ["deepseek"],
            "execution": {"exit_code": 0, "semantic_state": "ok", "ran_seat_role": "EXEC-1"},
            "output": {"file": "outputs/wp1.txt", "sha256": _SHA(output1_bytes),
                       "bytes": len(output1_bytes)},
            "prompt": {"task_file": "tasks/wp1.md", "sha256": _SHA(task1_bytes),
                       "bytes": len(task1_bytes)},
            "seats": {"execution": [{
                "role": "EXEC-1", "pool": "pool-exec", "model": "model-exec",
                "model_id": "model-exec", "profile_id": "pool-exec:model-exec",
                "family": "deepseek", "origin_family": "deepseek",
            }], "audit": []},
        }
        _write_json(request / "receipts" / "wp1.json", author_receipt)
        plan_text = f"# Plan\n- effective_policy_digest: {digest}\n"
        plan_bytes = plan_text.encode("utf-8")
        _write_text(request / "plan.md", plan_bytes)
        plan_sha = _SHA(plan_bytes)
        _make_plan_approval(request, base, plan_sha)
        manifest = {
            "schema": "dispatch-governance-manifest/1", "slice_id": "slice-real",
            "base_commit": base, "code_anchor_commit": head,
            "audit_granularity": "work_package",
            "effective_policy_digest": digest,
            "plan_file_path": "plan.md", "plan_sha256": plan_sha,
            "plan_approval_receipt_path": "plan-approval-receipt.json",
            "plan_ledger_path": "plan-ledger.json",
            "exec_profile": "pool-exec:model-exec",
            "commits": [{
                "commit": head, "work_package": "WP-1",
                "receipt_path": "receipts/wp1.json", "output_path": "outputs/wp1.txt",
                "task_file": "tasks/wp1.md", "allowed_paths": ["synodx/wp1.py"],
                "files": files,
            }],
            "work_packages": {"WP-1": {
                "audit_seats": seat_entries,
                "process_supervision": [{
                    "stage": "implementation", "covered_commits": [head],
                    "audit_receipt_path": request.joinpath(
                        "evidence", "audits", "SUP-1.json").relative_to(request).as_posix(),
                    "evidence_tier": "verified_readonly_invocation",
                    "handshake_passed": True, "expires_at": 10000,
                    "available": True, "quota_exhausted": False,
                }],
                "consumes_contracts": [],
            }},
        }
        _write_json(request / "dispatch-manifest.json", manifest)
        return manifest

    def test_g11_real_dispatch_audit_seats_end_to_end_and_pool_isolation(self):
        (repo, base, head, files, request,
         config_path, digest, task_path) = self._init_real_dispatch_repo()
        seat_entries = self._dispatch_real_audit_seats(
            repo, request, config_path, digest, task_path, head)
        self._write_real_manifest(request, base, head, digest, files, seat_entries)
        result = verify_dispatch_governance(
            repo, base_commit=base, head_commit="HEAD", request_dir=request,
            policy_path=config_path, now_ts=2000, global_config_path=self.global_path)
        self.assertTrue(result["ok"], result["violations"])
        self.assertEqual(result["violations"], [])
        matrix = load_project_capability_matrix(repo)
        for pool in ("pool-r1", "pool-r2", "pool-s1"):
            counts = matrix["pools"][pool]["dispatches"]
            self.assertEqual((counts["audit"], counts["exec"], counts["turn"],
                              counts["total"]), (1, 0, 0, 1))


def _mutate_json(path, fn):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    fn(data)
    _write_json(Path(path), data)


def _write_superseded_audit_a(request, rel, *, role="REVIEW-1", family="fam-sup-a",
                              output_bytes=None, mutate=None):
    stem = Path(rel).stem
    task_rel = f"tasks/sup-{stem}.md"
    task_bytes = f"superseded task {stem}\n".encode("utf-8")
    _write_text(request / task_rel, task_bytes)
    out_rel = f"outputs/sup-{stem}.txt"
    out_bytes = (output_bytes if output_bytes is not None
                 else f"superseded output {stem}\n".encode("utf-8"))
    _write_text(request / out_rel, out_bytes)
    executed = {"role": role, "pool": "pool-sup", "model_id": "model-sup",
                "family": family, "tier": "tier_s1", "profile_id": "pool-sup:model-sup"}
    data = {
        "schema": "dispatch-receipt/1", "dispatch_kind": "audit",
        "mode": "ask", "status": "dispatched",
        "execution": {"exit_code": 0, "semantic_state": "ok", "executed_seat": executed},
        "output": {"file": out_rel, "bytes": len(out_bytes), "sha256": _SHA(out_bytes)},
        "prompt": {"task_file": task_rel, "sha256": _SHA(task_bytes),
                   "bytes": len(task_bytes)},
    }
    if mutate:
        mutate(data)
    _write_json(request / rel, data)
    return rel


def _write_superseded_audit_reject(request, rel, code, *, include_kind=True,
                                   include_mode=True, scheduling_decision=None,
                                   mutate=None):
    data = {"schema": "dispatch-receipt/1",
            "status": "invalid_dispatch_request", "code": code}
    if include_kind:
        data["dispatch_kind"] = "audit"
    if include_mode:
        data["mode"] = "ask"
    if scheduling_decision is not None:
        data["scheduling_decision"] = scheduling_decision
    if mutate:
        mutate(data)
    _write_json(request / rel, data)
    return rel


def _audit_validation(fx, refs):
    violations = []
    declared, valid, shas = _validate_superseded_audit_receipts(
        {"superseded_audit_receipt_paths": refs}, fx.request, fx.repo, violations)
    return {v.get("code") for v in violations}, declared, valid, shas


def _write_failed_exec(request, rel, *, family="fam-fail", exit_code=1,
                       semantic_state="failed", status="dispatched",
                       schema="dispatch-receipt/1", dispatch_kind=None,
                       pool="pool-fail", seat_overrides=None, extra=None,
                       omit=(), prompt_bad=False, output_bad=False):
    stem = Path(rel).stem
    task_rel = f"tasks/fail-{stem}.md"
    task_bytes = f"failed task {stem}\n".encode("utf-8")
    _write_text(request / task_rel, task_bytes)
    out_rel = f"outputs/fail-{stem}.txt"
    out_bytes = f"failed output {stem}\n".encode("utf-8")
    _write_text(request / out_rel, out_bytes)
    seat = {"role": "EXEC-1", "pool": pool, "model": "model-exec",
            "model_id": "model-exec", "profile_id": f"{pool}:model-exec",
            "family": family, "origin_family": family}
    if seat_overrides:
        seat.update(seat_overrides)
    data = {
        "schema": schema, "status": status, "recorded_at": 1000,
        "author_families": [family],
        "execution": {"exit_code": exit_code, "semantic_state": semantic_state,
                      "ran_seat_role": "EXEC-1"},
        "output": {"file": out_rel,
                   "sha256": "0" * 64 if output_bad else _SHA(out_bytes),
                   "bytes": len(out_bytes)},
        "prompt": {"task_file": task_rel,
                   "sha256": "0" * 64 if prompt_bad else _SHA(task_bytes),
                   "bytes": len(task_bytes)},
        "seats": {"execution": [seat], "audit": []},
    }
    if dispatch_kind is not None:
        data["dispatch_kind"] = dispatch_kind
    if extra:
        data.update(extra)
    for key in omit:
        data.pop(key, None)
    _write_json(request / rel, data)
    return rel, data


def _exec_validation(fx, paths_by_wp):
    violations = []
    wp_map = {wp_id: {"superseded_failed_exec_receipt_paths": refs}
              for wp_id, refs in paths_by_wp.items()}
    taints, declared, valid, pairs = _validate_superseded_failed_exec_receipts(
        wp_map, fx.request, fx.repo, violations)
    return {v.get("code") for v in violations}, taints, declared, valid, pairs


class GateFixWp1Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake_home = self.root / "_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(
            os.environ, {"HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _subroot(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_gatefix_write_set_standalone_outside_deny_regex_and_bypasses(self):
        positives = (
            "Do NOT edit any file outside this Exclusive Write Set.",
            "- Do NOT modify any file outside this Exclusive Write Set.",
            "1. Never delete any file outside the allowed scope.",
            "Do NOT touch or change any paths beyond this write set.",
            "Must not create/add any modules outside this list.",
            "不得修改本独占写集之外的任何文件。",
            "禁止删除或新增本写集之外的任何文件！",
        )
        for line in positives:
            self.assertTrue(_is_standalone_outside_deny(line), line)
        for verb_line in ("Do NOT delete any file.", "Do NOT add any file.",
                          "Do NOT create any file.", "Files must not be deleted.",
                          "禁止删除文件", "不得新增文件"):
            self.assertRegex(verb_line, _DENY_RE)
            self.assertRegex(verb_line, _SECT_DENY_RE)
        adversarial = (
            "Do NOT delete any file inside this Exclusive Write Set.",
            "Do NOT delete any file outside this Exclusive Write Set or synodx/foo.py.",
            "Do NOT edit any file outside this Exclusive Write Set and keep README untouched.",
            "Do NOT modify any file outside this write set, then stop.",
            "不得修改本独占写集之外的文件，请保持只读。",
            "不得修改本独占写集之外的文件并且保持只读。",
        )
        for line in adversarial:
            self.assertFalse(_is_standalone_outside_deny(line), line)
        text = (
            "## Exclusive Write Set\n"
            "Do NOT edit any file outside this Exclusive Write Set.\n"
            "- `synodx/a.py`\n"
            "  Do NOT modify any file outside this Exclusive Write Set.\n"
            "\nDo NOT delete any file outside this Exclusive Write Set.\n")
        self.assertEqual(_extract_write_set(text), {"synodx/a.py"})
        bullet_deny = (
            "## Exclusive Write Set\n- `synodx/a.py`\n"
            "- Do NOT edit any file outside this Exclusive Write Set.\n")
        self.assertEqual(_extract_write_set(bullet_deny), {"synodx/a.py"})
        inside = ("## Exclusive Write Set\n- `synodx/a.py`\n\n"
                  "Do NOT delete any file inside this Exclusive Write Set.\n")
        self.assertEqual(_extract_write_set(inside), set())
        compound = ("## Exclusive Write Set\n- `synodx/a.py`\n- `synodx/foo.py`\n\n"
                    "Do NOT delete any file outside this Exclusive Write Set or synodx/foo.py.\n")
        self.assertNotIn("synodx/foo.py", _extract_write_set(compound))
        chinese_compound = ("## 独占写集\n- `synodx/a.py`\n\n"
                            "不得修改本独占写集之外的文件并且保持只读。\n")
        self.assertEqual(_extract_write_set(chinese_compound), set())

    def test_wp_gfix_1_r4_comma_separated_other_files_strip_and_fail_closed(self):
        head = "## Allowed Write Set\n- `tests/test_a.py`\n"
        preserved = (
            "Do NOT create, delete, or modify any other files.",
            "不要创建、删除或修改任何其他文件。",
            "Do NOT edit, modify, or touch any other paths.",
            "Do NOT create/delete/modify any other files.",
        )
        for tail in preserved:
            with self.subTest(preserve=tail):
                self.assertEqual(_extract_write_set(head + "\n" + tail + "\n"),
                                 {"tests/test_a.py"})
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        revoked = ("Do NOT create, delete, or modify any other files; "
                   "do not edit tests/test_a.py.")
        self.assertEqual(_extract_write_set(two + "\n" + revoked + "\n"),
                         {"tests/test_b.py"})
        wiped = "Do NOT create, delete, or modify any files above."
        self.assertEqual(_extract_write_set(two + "\n" + wiped + "\n"), set())
        mixed = ("Do NOT create, delete, or modify any other files, "
                 "and do not edit tests/test_a.py.")
        self.assertEqual(_extract_write_set(two + "\n" + mixed + "\n"),
                         {"tests/test_b.py"})

    def test_wp_gfix_1_r5_compound_denial_after_other_files_fails_closed(self):
        one = "## Allowed Write Set\n- `tests/test_a.py`\n"
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        compound = (
            (two, "Do NOT create, delete, or modify any other files and keep the two entries above read-only."),
            (one, "Do NOT create, delete, or modify any other files and do not edit anything."),
            (one, "Do NOT create/delete/modify any other files and do not edit the allowed files."),
            (one, "不要创建、删除或修改任何其他文件并且保持只读。"),
            (one, "不要修改任何其他文件且不要编辑上述内容。"),
        )
        for head, tail in compound:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(head + "\n" + tail + "\n"), set())
        benign = (
            "Do NOT create, delete, or modify any other files in this repository.",
            "不要创建、删除或修改任何其他文件。",
        )
        for tail in benign:
            with self.subTest(preserve=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"),
                                 {"tests/test_a.py"})

    def test_wp_gfix_1_r6_shared_negation_and_chinese_modifiers(self):
        one = "## Allowed Write Set\n- `tests/test_a.py`\n"
        fail_closed = (
            "Do NOT create, delete, or modify any other files or edit the allowed files.",
            "Do NOT create, delete, or modify any other files or modify anything above.",
            "Do NOT edit any other files and touch the listed paths.",
            "不要修改其他文件或编辑上述文件。",
            "不要创建、删除或修改任何其他文件并且保持只读。",
            "不要修改任何其他文件且不要编辑上述内容。",
            "不要修改其他文件或修改允许的文件。",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"), set())
        preserved = (
            "不要修改其他源文件。",
            "不要修改其他 Python 文件。",
        )
        for tail in preserved:
            with self.subTest(preserve=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"),
                                 {"tests/test_a.py"})

    def test_wp_gfix_1_r7_lazy_modifier_and_remaining_write_verb_fail_closed(self):
        one = "## Allowed Write Set\n- `tests/test_a.py`\n"
        fail_closed = (
            "不要修改其他文件以及编辑允许的文件。",
            "不要修改其他文件及修改允许的文件。",
            "Do NOT create, delete, or modify any other files in this repository or edit the allowed files.",
            "Do NOT modify any other files outside this scope or touch listed entries.",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"), set())
        preserved = (
            "不要修改其他源文件。",
            "不要修改其他 Python 文件。",
            "Do NOT create, delete, or modify any other files in this repository.",
        )
        for tail in preserved:
            with self.subTest(preserve=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"),
                                 {"tests/test_a.py"})

    def test_wp_gfix_1_r8_positive_allowlist_standalone_other_deny(self):
        one = "## Allowed Write Set\n- `tests/test_a.py`\n"
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        fail_closed = (
            "Do NOT create, delete, or modify any other files, including documentation, or edit the allowed files.",
            "Do NOT create, delete, or modify any other files or the two files listed above.",
            "Do NOT modify any other files in this repository or edit the allowed files like tests/test_a.py.",
            "Do NOT modify any other files in this repository or have the allowed files edited.",
            "不要修改其他文件以及编辑允许的文件。",
            "不要修改其他文件编辑允许的文件。",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(two + "\n" + tail + "\n"), set())
        preserved = (
            "Do NOT modify any other files outside the allowed write set.",
            "不要修改其他项目文件。",
            "不要修改其他组件文件。",
            "不要修改其他文档文件。",
            "不要修改其他文本文件。",
            "不要修改其他源文件。",
            "不要修改其他 Python 文件。",
            "Do NOT create, delete, or modify any other files.",
            "Do NOT create, delete, or modify any other files in this repository.",
        )
        for tail in preserved:
            with self.subTest(preserve=tail):
                self.assertEqual(_extract_write_set(one + "\n" + tail + "\n"),
                                 {"tests/test_a.py"})

    def test_wp_gfix_1_r9_closed_allowlist_and_two_file_revocation(self):
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        fail_closed = (
            "不要修改其他代码与上述文件。",
            "Do NOT modify any other files in this repository or edit the allowed Python files like tests/test_a.py.",
            "Do NOT modify `tests/test_a.py` or any other files, including `tests/helper.py`, and do NOT edit `tests/test_b.py`.",
            "Do NOT edit tests/test_a.py, like tests/test_b.py.",
            "Do NOT modify any other files in this repository or edit the allowed files (like `tests/test_a.py`).",
            "Do NOT modify any other files in this repository or edit the allowed files (including `tests/test_a.py`).",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(two + "\n" + tail + "\n"), set())
        self.assertEqual(_extract_write_set(
            two + "\nDo NOT modify any other files outside this exclusive write set.\n"),
            {"tests/test_a.py", "tests/test_b.py"})
        partial = "Of the two allowed files, do NOT edit `tests/test_a.py`."
        self.assertEqual(_extract_write_set(two + "\n" + partial + "\n"),
                         {"tests/test_b.py"})

    def test_wp_gfix_1_r11_determiner_sequence_and_plural_nouns(self):
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        fail_closed = (
            "Do NOT modify any other files or edit any of the allowed files (including `tests/test_a.py`).",
            "Do NOT modify any other files or edit either of the allowed files (including `tests/test_a.py`).",
            "Do NOT modify any other files or edit the two allowed files (including `tests/test_a.py`).",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(two + "\n" + tail + "\n"), set())
        self.assertEqual(
            _extract_write_set(two + "\nDo NOT edit the allowed file `tests/test_a.py`.\n"),
            {"tests/test_b.py"})

    def test_wp_gfix_1_r12_universal_determiner_singular_and_plural(self):
        two = "## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n"
        fail_closed = (
            "Do NOT modify any other files or edit any allowed file (including `tests/test_a.py`).",
            "Do NOT modify any other files or edit all the allowed files (including `tests/test_a.py`).",
            "Do NOT modify any other files or edit both the allowed files (including `tests/test_a.py`).",
            "Do NOT modify any other files or edit every allowed file (including `tests/test_a.py`).",
        )
        for tail in fail_closed:
            with self.subTest(fail_closed=tail):
                self.assertEqual(_extract_write_set(two + "\n" + tail + "\n"), set())
        self.assertEqual(
            _extract_write_set(two + "\nDo NOT edit the allowed file `tests/test_a.py`.\n"),
            {"tests/test_b.py"})
        self.assertEqual(
            _extract_write_set(two + "\nOf the two allowed files, do NOT edit `tests/test_a.py`.\n"),
            {"tests/test_b.py"})

    def test_wp_gfix_1_r13_symmetric_standalone_scope_reminder_all_call_sites(self):
        head = "## Allowed Write Set\n"
        preserved = (
            "- `tests/test_a.py`\n- Do NOT create, delete, or modify any other files.\n",
            "- `tests/test_a.py`\n- 不要创建、删除或修改任何其他文件。\n",
            "- `tests/test_a.py`\n  Do NOT create, delete, or modify any other files.\n",
            "- `tests/test_a.py`\n  不要创建、删除或修改任何其他文件。\n",
        )
        for body in preserved:
            with self.subTest(preserve=body):
                self.assertEqual(_extract_write_set(head + body), {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(head + "Do NOT create, delete, or modify any other files.\n- `tests/test_a.py`\n"),
            {"tests/test_a.py"})
        fail_closed = (
            "- `tests/test_a.py`\n- Do NOT create, delete, or modify any other files or edit the allowed files.\n",
            "- `tests/test_a.py`\n  不要修改其他代码与上述文件。\n",
        )
        for body in fail_closed:
            with self.subTest(fail_closed=body):
                self.assertEqual(_extract_write_set(head + body), set())

    def test_wp_gfix_1_r14_wrapped_denials_evaluated_as_logical_statements(self):
        head = "## Allowed Write Set\n"
        two = "- `tests/test_a.py`\n- `tests/test_b.py`\n"
        wrapped = "Do NOT create, delete, or modify any other files\n  or edit the allowed files."
        self.assertFalse(_is_standalone_outside_deny(wrapped))
        self.assertFalse(_is_standalone_other_deny(wrapped))
        fail_closed = (
            two + "- Do NOT create, delete, or modify any other files\n  or edit the allowed files.\n",
            two + "- Do NOT create, delete, or modify any other files.\n  Do NOT edit the allowed files.\n",
            "- `tests/test_a.py`\n  Do NOT create, delete, or modify any other files\n"
            "  or edit the allowed files.\n- `tests/test_b.py`\n",
            two + "- 不要修改其他文件\n  或编辑允许的文件。\n",
            "- `tests/test_a.py`\n  不要修改其他文件\n  并且保持只读。\n- `tests/test_b.py`\n",
            "Do NOT create, delete, or modify any other files\nor edit the allowed files.\n" + two,
            "不要创建、删除或修改任何其他文件\n或编辑允许的文件。\n" + two,
        )
        for body in fail_closed:
            with self.subTest(fail_closed=body):
                self.assertEqual(_extract_write_set(head + body), set())
        preserved = (
            two + "- Do NOT create, delete, or modify any other files.\n",
            two + "- 不要创建、删除或修改任何其他文件。\n",
            "- `tests/test_a.py`\n  Do NOT create, delete, or modify any other files.\n"
            "- `tests/test_b.py`\n",
            "- `tests/test_a.py`\n  不要创建、删除或修改任何其他文件。\n"
            "- `tests/test_b.py`\n",
            "Do NOT create, delete, or modify any other files.\n" + two,
            "不要创建、删除或修改任何其他文件。\n" + two,
        )
        for body in preserved:
            with self.subTest(preserve=body):
                self.assertEqual(_extract_write_set(head + body),
                                 {"tests/test_a.py", "tests/test_b.py"})

    def test_wp_gfix_1_r15_bullet_header_py_check_for_wrapped_negations(self):
        head = "## Allowed Write Set\n"
        two = "- `tests/test_a.py`\n- `tests/test_b.py`\n"
        self.assertEqual(
            _extract_write_set(
                head + two
                + "- Do NOT\n  modify any other files or edit `tests/test_b.py`.\n"),
            {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + two
                + "- Do NOT\n  modify any other files or edit the allowed files.\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n  Do NOT\n"
                "  edit `tests/test_b.py`.\n- `tests/test_b.py`\n"),
            set())

    def test_wp_gfix_1_r16_wrapped_bullet_negation_uses_complete_first_statement(self):
        head = "## Allowed Write Set\n"
        cases = (
            "- `tests/test_a.py`\n- `tests/test_b.py` must NOT\n  be edited.\n"
            "  Do NOT modify any other files.\n",
            "- `tests/test_a.py`\n- `tests/test_b.py` must NOT\n  be edited.\n",
            "- `tests/test_a.py`\n- `tests/test_b.py` 不得\n  修改。\n",
            "- `tests/test_a.py`\n- `tests/test_b.py`\n  must NOT be edited.\n",
            "- `tests/test_a.py`\n- `tests/test_b.py`\n  cannot be modified.\n",
            "- `tests/test_a.py`\n- `tests/test_b.py`\n  不得修改。\n",
        )
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(_extract_write_set(head + body), {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  不要修改 `tests/test_b.py`。\n- `tests/test_b.py`\n"),
            set())

    def test_wp_gfix_1_r19_standalone_py_imperative_deny_allowlist(self):
        head = "## Allowed Write Set\n"
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n  不要修改\n"
                "  `tests/test_b.py`。\n- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  不得修改，请改用 `tests/test_b.py`。\n- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  不得修改；请改用 `tests/test_b.py`。\n- `tests/test_b.py`\n"),
            {"tests/test_b.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  不要修改 `tests/test_b.py`，并保持只读。\n- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n  Do NOT\n"
                "  modify any other files.\n- `tests/test_b.py`\n"),
            {"tests/test_a.py", "tests/test_b.py"})

    def test_wp_gfix_1_r20_bare_multi_path_chinese_english_denials(self):
        head = "## Allowed Write Set\n"
        cases = (
            "- `tests/test_a.py`\n  不要修改\n"
            "  tests/test_a.py、tests/test_b.py。\n- `tests/test_b.py`\n",
            "- `tests/test_a.py`\n"
            "  不要修改tests/test_a.py和tests/test_b.py。\n- `tests/test_b.py`\n",
            "- `tests/test_a.py`\n"
            "  Do NOT edit tests/test_a.py,tests/test_b.py.\n- `tests/test_b.py`\n",
            "- `tests/test_a.py`\n"
            "  Do NOT edit tests/test_a.py/tests/test_b.py.\n- `tests/test_b.py`\n",
        )
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(_extract_write_set(head + body), set())

    def test_wp_gfix_1_r20_asterisk_and_numbered_bullet_parity(self):
        head = "## Allowed Write Set\n"
        self.assertEqual(
            _extract_write_set(
                head + "* `tests/test_a.py`\n  不要修改\n"
                "  `tests/test_b.py`。\n* `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "* `tests/test_a.py`\n* 不要修改\n"
                "  `tests/test_b.py`。\n* `tests/test_b.py`\n"),
            {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + "* `tests/test_a.py`\n"
                "  Do NOT modify any other files.\n"
                "* `tests/test_b.py`\n"),
            {"tests/test_a.py", "tests/test_b.py"})
        self.assertEqual(
            _extract_write_set(
                head + "1. `tests/test_a.py`\n   不要修改\n"
                "   `tests/test_b.py`。\n2. `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "1. `tests/test_a.py`\n2. 不要修改\n"
                "   `tests/test_b.py`。\n3. `tests/test_b.py`\n"),
            {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "- Do NOT edit _tests/test_b.py_.\n- `tests/test_b.py`\n"),
            {"tests/test_a.py"})

    def test_wp_gfix_1_r21_symmetric_paired_underscore_emphasis(self):
        head = "## Allowed Write Set\n"
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  Do NOT edit tests/test_a.py, _tests/test_b.py_.\n"
                "- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  Do NOT edit __tests/test_a.py__, **tests/test_b.py**.\n"
                "- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  Do NOT edit _tests/test_b.py_.\n"
                "- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/__init__.py`\n- `tests/_helper.py`\n"
                "  Do NOT edit `tests/_helper.py`.\n"),
            {"tests/__init__.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n- `__init__.py`\n"
                "  Do NOT edit __init__.py.\n"),
            {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `_helper.py`\n"
                "  Do NOT edit `_helper.py`, _tests/test_b.py_.\n"
                "- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n"
                "  Do NOT edit _tests/test_a.py,\n"
                "  tests/test_b.py_.\n- `tests/test_b.py`\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `helper.py`\n- `_helper.py`\n"
                "- Do NOT edit `_helper.py`.\n"),
            {"helper.py"})

    def test_wp_gfix_1_r23_multipath_backticks_and_leading_underscore_unwrap(self):
        head = "## Allowed Write Set\n"
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n- `tests/test_b.py`\n"
                "- Do NOT edit `tests/test_a.py, tests/test_b.py`.\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/test_a.py`\n- `tests/test_b.py`\n"
                "- Do NOT edit `tests/test_a.py,tests/test_b.py`.\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `_helper.py`\n- `helper.py`\n"
                "- Do NOT edit __helper.py_.\n"),
            set())
        self.assertEqual(
            _extract_write_set(
                head + "- `__init__.py`\n- `tests/test_a.py`\n"
                "- Do NOT edit ___init__.py_.\n"),
            {"tests/test_a.py"})

    def test_wp_gfix_1_r24_backticked_paths_with_spaces_preserved(self):
        head = "## Allowed Write Set\n"
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/legacy tests/test_a.py`\n"
                "- `tests/test_a.py`\n"
                "- Do NOT edit `tests/legacy tests/test_a.py`.\n"),
            {"tests/test_a.py"})
        self.assertEqual(
            _extract_write_set(
                head + "- `tests/legacy tests/test_a.py`\n"
                "- `tests/test_b.py`\n"
                "- Do NOT edit `tests/legacy tests/test_a.py, tests/test_b.py`.\n"),
            set())

    def test_wp_gfix_1_r25_backtick_safe_conjunction_multi_path_revocation(self):
        head = "## Allowed Write Set\n"
        cases = (
            "- `tests/legacy tests/test_a.py`\n- `tests/test_b.py`\n"
            "- Do NOT edit `tests/legacy tests/test_a.py; tests/test_b.py`.\n",
            "- `tests/legacy tests/test_a.py`\n- `tests/test_b.py`\n"
            "- Do NOT edit `tests/legacy tests/test_a.py；tests/test_b.py`。\n",
            "- `tests/test_a.py`\n- `tests/test_b.py`\n- `tests/test_c.py`\n"
            "- Do NOT edit `tests/test_a.py, tests/test_b.py and tests/test_c.py`.\n",
            "- `tests/test_a.py`\n- `tests/test_b.py`\n- `tests/test_c.py`\n"
            "- Do NOT edit `tests/test_a.py, tests/test_b.py, and tests/test_c.py`.\n",
        )
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(_extract_write_set(head + body), set())

    def test_wp_gfix_1_r26_anchored_multipath_split_after_py(self):
        head = "## Allowed Write Set\n"
        cases = (
            ("- `tests/old and new tests/test_a.py`\n- `tests/test_a.py`\n"
             "- `tests/test_b.py`\n"
             "- Do NOT edit `tests/old and new tests/test_a.py, tests/test_b.py`.\n",
             {"tests/test_a.py"}),
            ("- `tests/legacy tests/test_a.py`\n- `tests/test_b.py`\n"
             "- Do NOT edit `tests/legacy tests/test_a.py tests/test_b.py`.\n",
             set()),
            ("- `tests/中文和英文/test_a.py`\n- `tests/test_a.py`\n"
             "- `tests/test_b.py`\n"
             "- Do NOT edit `tests/中文和英文/test_a.py和tests/test_b.py`。\n",
             {"tests/test_a.py"}),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(_extract_write_set(head + body), expected)

    def test_wp_gfix_1_r27_colon_prefixed_bare_paths_revoked(self):
        head = "## Allowed Write Set\n"
        cases = (
            ("- `tests/test_u28_closures.py`\n- `tests/test_work_package_governance_gate.py`\n\n"
             "不要修改：tests/test_u28_closures.py。\n",
             {"tests/test_work_package_governance_gate.py"}),
            ("- `tests/test_u28_closures.py`\n- `tests/test_work_package_governance_gate.py`\n\n"
             "Do NOT edit:tests/test_u28_closures.py.\n",
             {"tests/test_work_package_governance_gate.py"}),
            ("- `helper.py`\n- `tests/test_a.py`\n\n"
             "不要修改：helper.py。\n",
             {"tests/test_a.py"}),
            ("- `tests/test_u28_closures.py`\n- `tests/test_work_package_governance_gate.py`\n\n"
             "Do NOT edit D:/repo/tests/test_u28_closures.py.\n",
             {"tests/test_work_package_governance_gate.py"}),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(_extract_write_set(head + body), expected)

    def test_gatefix_superseded_audit_accepts_class_a_and_all_reject_codes(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-audit-ok"))
        refs = [_write_superseded_audit_a(fx.request, "evidence/superseded/sup-a.json")]
        self.assertEqual(len(_PRE_DISPATCH_AUDIT_REJECT_CODES), 18)
        self.assertIn("audit_executor_not_readonly", _PRE_DISPATCH_AUDIT_REJECT_CODES)
        self.assertEqual(_POST_RUN_AUDIT_VERDICT_REJECT_CODES,
                         frozenset({"audit_verdict_invalid", "audit_verdict_missing"}))
        for idx, code in enumerate(sorted(_PRE_DISPATCH_AUDIT_REJECT_CODES)):
            sd = {"why": "invalid_dispatch_request"} if idx % 2 == 0 else None
            refs.append(_write_superseded_audit_reject(
                fx.request, f"evidence/superseded/b1-{idx}.json", code,
                include_kind=idx % 3 != 0, include_mode=idx % 3 != 0,
                scheduling_decision=sd))
        for idx, code in enumerate(sorted(_POST_RUN_AUDIT_VERDICT_REJECT_CODES)):
            refs.append(_write_superseded_audit_reject(
                fx.request, f"evidence/superseded/b2-{idx}.json", code))
        manifest["superseded_audit_receipt_paths"] = refs
        result = fx.verify(manifest)
        self.assertTrue(result["ok"], result["violations"])
        self.assertEqual(result["violations"], [])

    def test_gatefix_superseded_audit_rejects_types_paths_duplicates_and_unknown(self):
        fx = _WpSlice(self._subroot("gf-audit-bad"))
        for refs in ("evidence/sup-a.json", [], [""], [123]):
            codes, *_ = _audit_validation(fx, refs)
            self.assertIn("invalid_superseded_audit_receipt_paths", codes)
        codes, *_ = _audit_validation(fx, ["evidence/absent.json"])
        self.assertIn("superseded_audit_receipt_missing", codes)
        outside = self.root / "outside-audit.json"
        _write_json(outside, {"schema": "dispatch-receipt/1"})
        codes, *_ = _audit_validation(fx, ["../outside-audit.json"])
        self.assertIn("superseded_audit_receipt_missing", codes)
        self.assertIsNone(_resolve_confined_ref(fx.request, fx.repo, "../outside-audit.json"))
        self.assertIsNone(_resolve_confined_ref(fx.request, fx.repo, ""))
        dup_rel = _write_superseded_audit_a(fx.request, "evidence/superseded/dup.json")
        codes, *_ = _audit_validation(fx, [dup_rel, dup_rel])
        self.assertIn("superseded_audit_receipt_duplicate", codes)
        bad_schema = "evidence/superseded/schema.json"
        _write_json(fx.request / bad_schema, {"schema": "dispatch-receipt/0"})
        codes, *_ = _audit_validation(fx, [bad_schema])
        self.assertEqual(codes, {"superseded_audit_receipt_invalid"})
        for idx, key in enumerate(sorted(_FORBIDDEN_AUDIT_KEYS)):
            rel = _write_superseded_audit_a(
                fx.request, f"evidence/superseded/forbid-{idx}.json",
                mutate=lambda d, k=key: d.update({k: []}))
            codes, *_ = _audit_validation(fx, [rel])
            self.assertEqual(codes, {"superseded_audit_receipt_non_audit_forbidden"}, key)
        for idx, code in enumerate(("inline_file_not_utf8", "policy_missing", "fake_code")):
            rel = _write_superseded_audit_reject(
                fx.request, f"evidence/superseded/unknown-{idx}.json", code)
            codes, *_ = _audit_validation(fx, [rel])
            self.assertEqual(codes, {"superseded_audit_receipt_non_audit_forbidden"}, code)

    def test_gatefix_superseded_audit_rejects_bad_a_and_reject_shapes(self):
        fx = _WpSlice(self._subroot("gf-audit-shapes"))
        a_mutations = (
            ("role", lambda d: d["execution"]["executed_seat"].update(role="EXEC-1")),
            ("pool", lambda d: d["execution"]["executed_seat"].pop("pool")),
            ("prompt-sha", lambda d: d["prompt"].update(sha256="0" * 64)),
            ("task-missing", lambda d: d["prompt"].update(task_file="tasks/absent.md")),
            ("task-escape", lambda d: d["prompt"].update(task_file="../outside.md")),
            ("output-sha", lambda d: d["output"].update(sha256="0" * 64)),
            ("output-bytes", lambda d: d["output"].update(bytes=999)),
            ("output-file", lambda d: d["output"].update(file="../outside.txt")),
        )
        for name, mutate in a_mutations:
            rel = _write_superseded_audit_a(
                fx.request, f"evidence/superseded/bad-a-{name}.json")
            _mutate_json(fx.request / rel, mutate)
            codes, *_ = _audit_validation(fx, [rel])
            self.assertEqual(codes, {"superseded_audit_receipt_non_audit_forbidden"}, name)
        b1_mutations = (
            ("execution", lambda d: d.update(execution={})),
            ("output", lambda d: d.update(output={})),
            ("wrong-why", lambda d: d.update(
                scheduling_decision={"why": "other"})),
            ("kind-exec", lambda d: d.update(dispatch_kind="exec")),
            ("mode-edit", lambda d: d.update(mode="edit")),
        )
        for name, mutate in b1_mutations:
            rel = _write_superseded_audit_reject(
                fx.request, f"evidence/superseded/bad-b1-{name}.json",
                "audit_executor_not_readonly", mutate=mutate)
            codes, *_ = _audit_validation(fx, [rel])
            self.assertEqual(codes, {"superseded_audit_receipt_non_audit_forbidden"}, name)
        valid_rel = _write_superseded_audit_a(fx.request, "evidence/superseded/good-a.json")
        codes, declared, valid, shas = _audit_validation(fx, [valid_rel])
        self.assertEqual(codes, set())
        self.assertEqual(len(valid), 1)
        self.assertTrue(declared >= valid)
        self.assertRegex(shas[next(iter(valid))], r"^[0-9a-f]{64}$")

    def test_gatefix_superseded_audit_reused_as_active_and_output_sha_collision(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-audit-reuse"))
        rec = fx.audit_source("WP-1", "REVIEW-1")
        manifest["superseded_audit_receipt_paths"] = [rec["dispatch_path"]]
        reused = fx.verify(manifest)
        self.assertIn("superseded_audit_receipt_reused_as_active", _codes(reused))
        fx2, manifest2 = _build_two_wp_slice(self._subroot("gf-audit-sha"))
        rec2 = fx2.audit_source("WP-1", "REVIEW-1")
        active_raw = (fx2.request / rec2["raw_path"]).read_bytes()
        rel = _write_superseded_audit_a(
            fx2.request, "evidence/superseded/sha-collision.json",
            output_bytes=active_raw)
        manifest2["superseded_audit_receipt_paths"] = [rel]
        collision = fx2.verify(manifest2)
        self.assertIn("superseded_audit_receipt_reused_as_active", _codes(collision))

    def test_gatefix_superseded_mutual_exclusion_helper_sets_and_sha(self):
        violations = []
        audit_valid, exec_valid = {"a"}, {"e"}
        _apply_superseded_mutual_exclusion(
            audit_valid, {"a": "sha-x"}, exec_valid, {"a"}, {"e"},
            {"a", "e"}, {"sha-x"}, violations)
        codes = [v.get("code") for v in violations]
        self.assertIn("superseded_audit_receipt_reused_as_active", codes)
        self.assertIn("superseded_exec_receipt_reused", codes)
        self.assertFalse(audit_valid)
        self.assertFalse(exec_valid)
        violations2 = []
        audit_valid2, exec_valid2 = {"b"}, {"f"}
        _apply_superseded_mutual_exclusion(
            audit_valid2, {"b": "sha-y"}, exec_valid2, {"b", "f"}, {"f"},
            set(), {"sha-y"}, violations2)
        codes2 = {v.get("code") for v in violations2}
        self.assertIn("superseded_audit_receipt_reused_as_active", codes2)
        self.assertIn("superseded_exec_receipt_reused", codes2)
        self.assertFalse(audit_valid2)
        self.assertFalse(exec_valid2)

    def test_gatefix_superseded_failed_exec_state_matrix_and_integrity(self):
        fx = _WpSlice(self._subroot("gf-exec-matrix"))
        rejected = (
            ("ok-ok", 0, "ok", "superseded_exec_receipt_actually_succeeded"),
            ("ok-nonzero", 1, "ok", "superseded_exec_receipt_unproven_failure"),
            ("unknown", -1, "unknown", "superseded_exec_receipt_unproven_failure"),
            ("failed-zero", 0, "failed", "superseded_exec_receipt_unproven_failure"),
        )
        for name, exit_code, semantic, expected in rejected:
            rel, _ = _write_failed_exec(
                fx.request, f"evidence/superseded/ex-{name}.json",
                exit_code=exit_code, semantic_state=semantic)
            codes = _exec_validation(fx, {"WP-1": [rel]})[0]
            self.assertEqual(codes, {expected}, name)
        for name, exit_code, semantic in (
                ("failed", 2, "failed"), ("semantic-error-zero", 0, "semantic_error"),
                ("semantic-error-nz", 9, "semantic_error")):
            rel, _ = _write_failed_exec(
                fx.request, f"evidence/superseded/ex-valid-{name}.json",
                exit_code=exit_code, semantic_state=semantic)
            codes, taints, declared, valid, pairs = _exec_validation(fx, {"WP-1": [rel]})
            self.assertEqual(codes, set(), name)
            self.assertEqual(len(valid), 1, name)
            self.assertEqual(len(pairs), 1, name)
            self.assertIn("fam-fail", taints["WP-1"], name)
        malformed = (
            ("status", {"status": "invalid_dispatch_request"}),
            ("execution", {"omit": ("execution",)}),
            ("exit-bool", {"omit": ("execution",)}),
            ("semantic-blank", {"semantic_state": "   "}),
        )
        for name, kwargs in malformed:
            rel, _ = _write_failed_exec(
                fx.request, f"evidence/superseded/ex-malformed-{name}.json", **kwargs)
            codes = _exec_validation(fx, {"WP-1": [rel]})[0]
            self.assertEqual(codes, {"superseded_exec_receipt_malformed"}, name)
        rel_bool, _ = _write_failed_exec(
            fx.request, "evidence/superseded/ex-malformed-bool.json", exit_code=True)
        codes = _exec_validation(fx, {"WP-1": [rel_bool]})[0]
        self.assertEqual(codes, {"superseded_exec_receipt_malformed"})
        for name, kwargs in (
                ("prompt", {"prompt_bad": True}), ("output", {"output_bad": True}),
                ("no-prompt", {"omit": ("prompt",)}), ("no-output", {"omit": ("output",)}),
                ("bad-seat", {"seat_overrides": {"pool": ""}})):
            rel, _ = _write_failed_exec(
                fx.request, f"evidence/superseded/ex-integrity-{name}.json", **kwargs)
            codes = _exec_validation(fx, {"WP-1": [rel]})[0]
            self.assertEqual(codes, {"superseded_exec_receipt_invalid"}, name)

    def test_gatefix_superseded_failed_exec_types_paths_duplicates_schema_audit(self):
        fx = _WpSlice(self._subroot("gf-exec-shapes"))
        for refs in ("evidence/superseded/x.json", [], [""], [123]):
            codes = _exec_validation(fx, {"WP-1": refs})[0]
            self.assertIn("invalid_superseded_failed_exec_receipt_paths", codes)
        codes = _exec_validation(fx, {"WP-1": ["evidence/superseded/absent.json"]})[0]
        self.assertIn("superseded_exec_receipt_missing", codes)
        outside = self.root / "outside-exec.json"
        _write_json(outside, {"schema": "dispatch-receipt/1"})
        codes = _exec_validation(fx, {"WP-1": ["../outside-exec.json"]})[0]
        self.assertIn("superseded_exec_receipt_missing", codes)
        valid_rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/dup-exec.json")
        codes = _exec_validation(fx, {"WP-1": [valid_rel, valid_rel]})[0]
        self.assertIn("superseded_exec_receipt_duplicate", codes)
        codes = _exec_validation(fx, {"WP-1": [valid_rel], "WP-2": [valid_rel]})[0]
        self.assertIn("superseded_exec_receipt_duplicate", codes)
        bad_schema_rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/schema-bad.json", schema="dispatch-receipt/0")
        codes = _exec_validation(fx, {"WP-1": [bad_schema_rel]})[0]
        self.assertEqual(codes, {"superseded_exec_receipt_invalid"})
        audit_rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/audit-forbidden.json", dispatch_kind="audit")
        codes = _exec_validation(fx, {"WP-1": [audit_rel]})[0]
        self.assertEqual(codes, {"superseded_exec_receipt_audit_forbidden"})

    def test_gatefix_superseded_failed_exec_accept_then_taint_wp_audit(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-exec-taint"))
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/fail-clean.json", family="fam-fail-clean")
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        valid = fx.verify(manifest)
        self.assertTrue(valid["ok"], valid["violations"])
        self.assertIn("fam-fail-clean", valid["reconstructed_tainted_families"])
        review_family = fx.audit_source("WP-1", "REVIEW-1")["family"]
        _mutate_json(fx.request / rel, lambda d: (
            d.update(author_families=[review_family]),
            d["seats"]["execution"][0].update(
                family=review_family, origin_family=review_family)))
        tainted = fx.verify(manifest)
        self.assertFalse(tainted["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(tainted))
        review2_family = fx.audit_source("WP-1", "REVIEW-2")["family"]
        rel2, _ = _write_failed_exec(
            fx.request, "evidence/superseded/fail-cumulative.json", family="fam-fail-own",
            extra={"cumulative_exec_families": [review2_family],
                   "effective_tainted_families": [review2_family]})
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel2]
        cumulative = fx.verify(manifest)
        self.assertFalse(cumulative["ok"])
        self.assertIn("wp_tainted_audit_family", _codes(cumulative))

    def test_gatefix_superseded_failed_exec_taint_integration_and_attestation_isolation(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-exec-integration"))
        manifest["work_packages"]["WP-1"]["consumes_contracts"] = [{
            "producer_wp": "WP-2", "contract_id": "c1", "contract_version": "1"}]
        fx.add_integration_seats(
            manifest, families=["fam-fail-integration", "fam-int-two", "fam-int-three"])
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/fail-integration.json",
            family="fam-fail-integration")
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        result = fx.verify(manifest)
        self.assertTrue(any(v.get("code") == "wp_tainted_audit_family"
                            and v.get("wp_id") == "__integration__"
                            for v in result["violations"]), result["violations"])
        fx2, manifest2 = _build_two_wp_slice(self._subroot("gf-exec-attest"))
        target = manifest2["work_packages"]["WP-1"]["audit_seats"][0]
        for key in ("evidence_tier", "handshake_passed", "expires_at", "evidence",
                    "available", "quota_exhausted", "tier", "capability_tier"):
            target.pop(key, None)
        pool, model = target["pool"], target["model_id"]
        rel2, _ = _write_failed_exec(
            fx2.request, "evidence/superseded/fail-attest.json",
            family="fam-fail-attest", pool=pool,
            seat_overrides={"model": model, "model_id": model,
                            "profile_id": f"{pool}:{model}", "tier": "tier_s1",
                            "evidence_tier": "verified_readonly_invocation",
                            "handshake_passed": True, "expires_at": 10000,
                            "available": True, "quota_exhausted": False})
        manifest2["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel2]
        isolated = fx2.verify(manifest2)
        self.assertTrue(any(v.get("code") == "audit_seat_unverified"
                            and v.get("pool") == pool and v.get("model") == model
                            for v in isolated["violations"]), isolated["violations"])
        self.assertNotIn("superseded_exec_receipt_invalid", _codes(isolated))

    def test_gatefix_superseded_failed_exec_disabled_pool_and_escalation_trace(self):
        fx = _WpSlice(self._subroot("gf-exec-pool"))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        observed = {"pool-exec"}
        for cfg in fx.wps.values():
            observed |= {seat["pool"] for seat in cfg.get("audit_seats", [])}
        gates = {pool: True for pool in observed}
        gates["pool-fail-disabled"] = False
        gates["pool-fail-trace"] = False
        fx.config.update({
            "default_pool_enabled": False, "enforce_pool_gates": True,
            "pool_gates": gates,
        })
        manifest = fx.prepare_common()
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/fail-pool.json",
            pool="pool-fail-disabled",
            extra={"escalation_trace": [{"pool": "pool-fail-trace"}]})
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        result = fx.verify(manifest)
        self.assertFalse(result["ok"])
        disabled = [v for v in result["violations"] if v.get("code") == "disabled_pool_used"]
        pools = {p for v in disabled for p in (v.get("pools") or [])}
        self.assertIn("pool-fail-disabled", pools)
        self.assertIn("pool-fail-trace", pools)

    def test_gatefix_superseded_failed_exec_reused_with_extra_and_audit_rules(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-exec-reuse-extra"))
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/fail-reused-extra.json")
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        manifest["work_packages"]["WP-1"]["extra_receipt_paths"] = [rel]
        result = fx.verify(manifest)
        self.assertIn("superseded_exec_receipt_reused", _codes(result))
        fx2, manifest2 = _build_two_wp_slice(self._subroot("gf-exec-reuse-audit"))
        rel2, _ = _write_failed_exec(
            fx2.request, "evidence/superseded/fail-reused-audit.json")
        manifest2["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel2]
        manifest2["superseded_audit_receipt_paths"] = [rel2]
        both = fx2.verify(manifest2)
        self.assertIn("superseded_exec_receipt_reused", _codes(both))
        self.assertIn("superseded_audit_receipt_non_audit_forbidden", _codes(both))

    def test_gatefix_b01_cannot_negation_across_contexts(self):
        deny = "不能修改本写集之外的文件以及 `synodx/foo.py`。"
        self.assertRegex("不能修改文件", _DENY_RE)
        self.assertRegex("不能修改文件", _SECT_DENY_RE)
        self.assertFalse(_is_standalone_outside_deny(deny))
        head = "## Exclusive Write Set\n- `synodx/a.py`\n- `synodx/foo.py`\n"
        for name, tail in (
                ("paragraph", "\n" + deny + "\n"),
                ("bullet", "\n- " + deny + "\n"),
                ("indented-continuation", "- `synodx/foo.py`\n  " + deny + "\n")):
            with self.subTest(name):
                extracted = _extract_write_set(head + tail)
                self.assertIn("synodx/a.py", extracted)
                self.assertNotIn("synodx/foo.py", extracted)
        root = self._subroot("gf-b01")
        request = root / "request"
        request.mkdir(exist_ok=True)
        task_rel = "tasks/b01-task.md"
        _write_text(request / task_rel, head + "\n" + deny + "\n")
        entry = {"task_file": task_rel, "commit": "c1",
                 "files": [{"path": "synodx/foo.py"}]}
        violations = []
        self.assertFalse(_check_task_scope(entry, {}, [], False, request, root, violations))
        self.assertIn("commit_file_not_in_task_scope",
                      {v.get("code") for v in violations})

    def test_gatefix_b02_nested_launched_identity_pool_is_observed(self):
        nested = {"launched_identity": {
            "pool": "pool-nested-disabled", "backend_pool_id": "bp-nested",
            "runtime_id": "rt-nested", "profile_id": "pool-profile:model-x"}}
        observed = _observed_pools({}, [{"escalation_trace": [nested]}], ())
        self.assertTrue({"pool-nested-disabled", "bp-nested", "rt-nested",
                         "pool-profile"} <= observed, observed)
        fx = _WpSlice(self._subroot("gf-b02"))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        seen = {"pool-exec"}
        for cfg in fx.wps.values():
            seen |= {seat["pool"] for seat in cfg.get("audit_seats", [])}
        gates = {pool: True for pool in seen}
        gates["pool-nested-disabled"] = False
        fx.config.update({"default_pool_enabled": False,
                          "enforce_pool_gates": True, "pool_gates": gates})
        manifest = fx.prepare_common()
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/b02-nested.json", pool="pool-exec",
            extra={"escalation_trace": [{
                "launched_identity": {"pool": "pool-nested-disabled",
                                      "family": "fam-fail", "origin_family": "fam-fail"},
                "family": "fam-fail", "origin_family": "fam-fail", "status": "ok"}]})
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        result = fx.verify(manifest)
        disabled = [v for v in result["violations"]
                    if v.get("code") == "disabled_pool_used"]
        pools = {p for v in disabled for p in (v.get("pools") or [])}
        self.assertIn("pool-nested-disabled", pools, result["violations"])

    def test_gatefix_m01_non_string_reject_code_is_forbidden_not_error(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-m01"))
        refs = [_write_superseded_audit_reject(
            fx.request, f"evidence/superseded/m01-{idx}.json", code)
            for idx, code in enumerate(([], {}))]
        manifest["superseded_audit_receipt_paths"] = refs
        result = fx.verify(manifest)
        codes = _codes(result)
        self.assertIn("superseded_audit_receipt_non_audit_forbidden", codes)
        self.assertIn("unattributed_dispatch_receipt", codes)
        self.assertNotIn("effective_policy_invalid", codes)

    def test_gatefix_m02_family_missing_stays_unattributed_but_taints(self):
        fx, manifest = _build_two_wp_slice(self._subroot("gf-m02"))
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/m02-family-missing.json",
            family="fam-fail-taint",
            extra={"escalation_trace": [{
                "launched_identity": {"pool": "pool-x", "model_id": "model-x"},
                "status": "failed"}]})
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        codes, taints, declared, valid, pairs = _exec_validation(fx, {"WP-1": [rel]})
        self.assertIn("escalation_attempt_family_missing", codes)
        self.assertNotIn(_path_key(fx.request / rel), valid)
        self.assertIn("fam-fail-taint", taints["WP-1"])
        result = fx.verify(manifest)
        self.assertIn("escalation_attempt_family_missing", _codes(result))
        self.assertIn("unattributed_dispatch_receipt", _codes(result))
        self.assertIn("fam-fail-taint", result["reconstructed_tainted_families"])

    def test_gatefix_m01_family_missing_receipt_still_reports_disabled_pool(self):
        fx = _WpSlice(self._subroot("gf-m01-combined"))
        fx.add_wp_commit("WP-1", "deepseek")
        fx.add_wp_commit("WP-2", "google-gemini")
        fx.configure_wp_audits("WP-1")
        fx.configure_wp_audits("WP-2")
        seen = {"pool-exec"}
        for cfg in fx.wps.values():
            seen |= {seat["pool"] for seat in cfg.get("audit_seats", [])}
        gates = {pool: True for pool in seen}
        gates["pool-top"] = False
        fx.config.update({"default_pool_enabled": False,
                          "enforce_pool_gates": True, "pool_gates": gates})
        manifest = fx.prepare_common()
        rel, _ = _write_failed_exec(
            fx.request, "evidence/superseded/m01-combined.json", pool="pool-exec",
            extra={"escalation_trace": [{
                "pool": "pool-top",
                "launched_identity": {"pool": "pool-top", "model": "model-1"},
                "status": "failed"}]})
        manifest["work_packages"]["WP-1"]["superseded_failed_exec_receipt_paths"] = [rel]
        result = fx.verify(manifest)
        codes = _codes(result)
        self.assertIn("escalation_attempt_family_missing", codes)
        self.assertIn("unattributed_dispatch_receipt", codes)
        self.assertIn("disabled_pool_used", codes)
        disabled = [v for v in result["violations"]
                    if v.get("code") == "disabled_pool_used"]
        pools = {p for v in disabled for p in (v.get("pools") or [])}
        self.assertIn("pool-top", pools)


if __name__ == "__main__":
    unittest.main()
