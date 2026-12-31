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

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import cli
from synodx.interfaces.cli import cli_commands
from synodx.interfaces.cli import dispatch_audit_wave as daw
from synodx.interfaces.cli import dispatch_command as dc
from synodx.interfaces.governance import dispatch_governance_gate as gate
from synodx.orchestration.dispatch import dispatch_prompt as dp
from synodx.orchestration.dispatch import dispatch_seats as ds
from synodx.policy.config import layered_config_manager as lcm
from synodx.policy.routing import user_selection_policy as usp
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch import dispatch_executor_profile as dep
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint


_BASE_POLICY_DIGEST = (
    "0581fda658495b333c4ef854a900f82cfe5affab9b29b531c5c1f539b775623a"
)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(root: Path) -> str:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test User")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "base.txt")
    _git(root, "commit", "-m", "root")
    return _git(root, "rev-parse", "HEAD")


def _cand(
    pool: str,
    model: str,
    family: str,
    *,
    tier: str = "tier_s1",
    tool_access: str = "readonly_repo",
    sri: str = "none",
    execution_style: str = "interactive_tools",
    cost: float = 0.5,
    recommended_roles: tuple[str, ...] = (),
    excluded_roles: tuple[str, ...] = (),
) -> dict:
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
        "generation_rank": 1,
        "permission_set_id": "readonly_zero_shell_zero_write",
        "evidence_tier": "verified_readonly_invocation",
        "tool_access": tool_access,
        "sensitive_read_isolation": sri,
        "execution_style": execution_style,
        "recommended_roles": list(recommended_roles),
        "excluded_roles": list(excluded_roles),
        "handshake_passed": True,
        "available": True,
        "quota_exhausted": False,
        "credit_multiplier": cost,
        "expires_at": 9999999999,
    }


def _exec_cand(pool: str, model: str, family: str, *, tier: str = "tier_e1") -> dict:
    c = _cand(pool, model, family, tier=tier, cost=0.1)
    c["permission_set_id"] = "verified_isolated_worktree_write"
    c["evidence_tier"] = "verified_isolated_write"
    return c


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_author_receipt(
    root: Path,
    rel_path: str,
    *,
    wp_id: str = "WP-1",
    role: str = "EXEC-E2",
    pool: str = "pool-exec",
    model: str = "m-exec",
    family: str = "fam-author",
    effective_tainted: list[str] | None = None,
    mismatch: bool = False,
) -> Path:
    path = root / rel_path
    payload = {
        "schema": "dispatch-receipt/1",
        "dispatch_id": "disp-exec-1",
        "dispatch_kind": "work",
        "status": "dispatched",
        "wp_id": wp_id,
        "prompt": {"task_file": f"tasks/{wp_id}.md", "sha256": "a" * 64},
        "execution": {
            "exit_code": 0,
            "semantic_state": "ok",
            "executed_seat": {
                "role": role,
                "pool": pool,
                "model_id": model,
                "family": family,
                "profile_id": f"{pool}:{model}",
            },
        },
        "seats": {
            "execution": [{
                "role": role,
                "pool": pool,
                "model_id": model,
                "family": family,
                "profile_id": f"{pool}:{model}",
            }],
        },
    }
    if effective_tainted is not None:
        payload["effective_tainted_families"] = list(effective_tainted)
    if mismatch:
        payload["evidence_renewal"] = {"reason": "observed_model_mismatch"}
    _write_json(path, payload)
    return path


def _setup_single_seat_env(
    root: Path,
    models: list[dict],
    executors: list[dict],
    *,
    now_ts: int = 12345,
    project_extra: dict | None = None,
) -> None:
    runtime = root / ".git" / "synodx"
    runtime.mkdir(parents=True, exist_ok=True)
    _write_json(runtime / "discovered-models.json", {"models": models})
    _write_json(runtime / "turn-executors.json", {"executors": executors})
    proj_cfg = {
        "schema": "project-coop-config/1",
        "project_id": "sample",
        "quorum_min_reviewers": 2,
        "quorum_min_supervisors": 1,
    }
    if project_extra:
        proj_cfg.update(project_extra)
    _write_json(root / "coordination" / "project-config.json", proj_cfg)
    _write_json(
        root / "quota.json",
        {
            "entries": [
                {
                    "pool": item["pool"],
                    "model": item["model_id"],
                    "quota_exhausted": False,
                    "credit_multiplier": 0.0,
                }
                for item in models
            ],
        },
    )
    exec_by_key = {(e["pool"], e["model_id"]): e for e in executors}
    for item in models:
        ex = exec_by_key.get((item["pool"], item["model_id"]))
        fp = compute_executor_fingerprint(ex, mode="ask") if ex is not None else None
        record_evidence(
            root,
            pool=item["pool"],
            model=item["model_id"],
            evidence_tier="verified_readonly_invocation",
            now_ts=now_ts - 10,
            ttl_seconds=3600,
            executor_fingerprint=fp,
            verified_tool_access=item.get("verified_tool_access", "readonly_repo"),
        )


def _run_dispatch(argv: tuple[str, ...], fake_home: Path) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    dc.register_dispatch_subcommand(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(("dispatch", *argv))
    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.dict(
            os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        ),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        try:
            code = dc.execute_dispatch_subcommand(args)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class PolicyAndDigestZeroDriftTests(unittest.TestCase):
    def test_selection_policy_digest_zero_drift_and_explicit_defaults(self):
        base = usp.validate_selection_policy(None)
        self.assertEqual(usp._digest(base), _BASE_POLICY_DIGEST)
        explicit = usp.validate_selection_policy(
            {"audit_capability_policy": usp.default_audit_capability_policy()}
        )
        self.assertEqual(usp._digest(explicit), _BASE_POLICY_DIGEST)
        with self.assertRaisesRegex(
            usp.SelectionPolicyError, "audit_capability_policy_unknown_field"
        ):
            usp.normalize_audit_capability_policy({"unknown_key": 1})
        with self.assertRaisesRegex(
            usp.SelectionPolicyError, "audit_capability_policy_invalid"
        ):
            usp.normalize_audit_capability_policy({"packaged_context_max_bytes": True})

    def test_layered_config_governance_digest_zero_drift_and_project_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "coordination"
            proj_dir.mkdir()
            global_cfg = root / "global.json"
            global_cfg.write_text("{}", encoding="utf-8")
            _write_json(
                proj_dir / "project-config.json",
                {"schema": "project-coop-config/1", "project_id": "p"},
            )
            base_view = lcm.load_effective_config(root, global_config_path=global_cfg)
            base_digest = lcm.compute_effective_governance_policy_digest(
                base_view["effective"]
            )
            _write_json(
                proj_dir / "project-config.json",
                {
                    "schema": "project-coop-config/1",
                    "project_id": "p",
                    "audit_capability_policy": usp.default_audit_capability_policy(),
                },
            )
            exp_view = lcm.load_effective_config(root, global_config_path=global_cfg)
            self.assertEqual(
                lcm.compute_effective_governance_policy_digest(exp_view["effective"]),
                base_digest,
            )
            _write_json(
                proj_dir / "project-config.json",
                {
                    "schema": "project-coop-config/1",
                    "project_id": "p",
                    "audit_capability_policy": {"advisory_seat_tool_access": "any"},
                },
            )
            mod_view = lcm.load_effective_config(root, global_config_path=global_cfg)
            self.assertNotEqual(
                lcm.compute_effective_governance_policy_digest(mod_view["effective"]),
                base_digest,
            )
            _write_json(
                global_cfg,
                {"audit_capability_policy": {"advisory_seat_tool_access": "any"}},
            )
            with self.assertRaises(lcm.LayeredConfigError):
                lcm.load_effective_config(root, global_config_path=global_cfg)

    def test_resolve_audit_capability_requirement_orthogonal_axes_and_cli_mode(self):
        inh = usp.resolve_audit_capability_requirement(
            "ADVISORY-1",
            audit_policy={"advisory_seat_tool_access": "inherit"},
            legacy_require_readonly_repo=True,
        )
        self.assertEqual(inh["required_tool_access"], "readonly_repo")

        decoupled = usp.resolve_audit_capability_requirement(
            "ADVISORY-1",
            audit_policy={"advisory_seat_tool_access": "any"},
            legacy_require_readonly_repo=True,
            cli_require_readonly_repo=True,
            is_wave_or_batch=True,
        )
        self.assertEqual(decoupled["required_tool_access"], "any")
        self.assertEqual(decoupled["effective_source"], "advisory_cli_ro_decoupled")

        sri_locked = usp.resolve_audit_capability_requirement(
            "ADVISORY-1",
            audit_purpose="plan_review",
            cli_context_mode="inline",
            audit_policy={"advisory_seat_tool_access": "any"},
            config_require_sri=True,
        )
        self.assertTrue(sri_locked["require_sensitive_read_isolation"])
        self.assertEqual(sri_locked["required_tool_access"], "readonly_repo")
        self.assertEqual(sri_locked["effective_context_mode"], "readonly_repo")

        omitted = usp.resolve_audit_capability_requirement(
            "REVIEW-1",
            audit_purpose="plan_review",
            cli_context_mode=None,
            audit_policy={"default_context_mode": "packaged_repo"},
        )
        explicit_auto = usp.resolve_audit_capability_requirement(
            "REVIEW-1",
            audit_purpose="plan_review",
            cli_context_mode="auto",
            audit_policy={"default_context_mode": "packaged_repo"},
        )
        self.assertEqual(omitted["effective_context_mode"], "packaged_repo")
        self.assertEqual(explicit_auto["effective_context_mode"], "inline")


class DualTrackRoutingAndSameOriginAdvisoryTests(unittest.TestCase):
    def test_anti_hardcoding_bidirectional_same_origin_and_free_formal_seat(self):
        cands = [
            _exec_cand("pool-exec", "m-exec", "fam-author"),
            _cand("pool-author-s1", "m-author-s1", "fam-author", tool_access="readonly_repo"),
            _cand(
                "pool-free", "m-free", "fam-free",
                tool_access="none", execution_style="packaged_context_only", cost=0.0,
            ),
            _cand("pool-ro-a", "m-ro-a", "fam-a", tool_access="readonly_repo"),
            _cand("pool-ro-b", "m-ro-b", "fam-b", tool_access="readonly_repo"),
        ]
        # 1a. plan_review (any): fam-free joins formal voting seat -> full 3-family quorum.
        plan_res = cda.allocate_diverse_topology(
            cands,
            exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_role_min_rank={"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
            required_tool_access="any",
            advisory_seats_enabled=True,
            advisory_seat_count=1,
            advisory_paid_cost_cap_ratio=1.0,
        )
        self.assertFalse((plan_res.get("quorum_shortage_resolution") or {}).get("triggered", False))
        formal_fams = {s["origin_family"] for s in plan_res["audit_assignments"].values()}
        self.assertIn("fam-free", formal_fams)
        self.assertEqual(plan_res["advisory_assignments"][0]["origin_family"], "fam-author")

        # 1b. repo_audit (readonly_repo): shortage triggered; ADVISORY-1 still picks fam-author.
        repo_res = cda.allocate_diverse_topology(
            cands,
            exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_role_min_rank={"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
            required_tool_access="readonly_repo",
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            advisory_seats_enabled=True,
            advisory_seat_count=1,
            advisory_paid_cost_cap_ratio=1.0,
        )
        self.assertTrue(repo_res["quorum_shortage_resolution"]["triggered"])
        self.assertEqual(repo_res["advisory_assignments"][0]["origin_family"], "fam-author")
        self.assertNotEqual(repo_res["advisory_assignments"][0]["origin_family"], "fam-free")

        # 2. If fam-author has no tier_s1, independent fam-free cannot fill ADVISORY-1.
        no_author_s1 = [c for c in cands if c["profile_id"] != "pool-author-s1:m-author-s1"]
        adv_empty = cda.select_advisory_seats(
            no_author_s1,
            exclude_profiles={"pool-ro-a:m-ro-a", "pool-ro-b:m-ro-b"},
            tainted_families={"fam-author"},
            formal_audit_families={"fam-a", "fam-b"},
            count=1,
        )
        self.assertEqual(adv_empty, [])
        with self.assertRaises(cda.AllocationHoldError):
            cda.allocate_diverse_topology(
                no_author_s1,
                exec_roles=("EXEC-E1",),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                audit_role_min_rank={"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
                required_tool_access="readonly_repo",
                audit_quorum_shortage_strategy="advisory_plus_1r1s",
                advisory_seats_enabled=True,
                advisory_seat_count=1,
            )

    def _shortage_gate_payloads(
        self, root: Path, strategy: str, res: dict, role_reqs: dict,
        snap_cands: list, *, tamper_cand_ro: bool = False
    ) -> tuple[dict, dict, list, list, dict, set]:
        qsr = res["quorum_shortage_resolution"]
        snap_digest = cda._snapshot_digest(
            snap_cands, qsr["tainted_families"], audit_role_requirements=role_reqs
        )
        formal_profs = sorted(
            [s["profile_id"] for s in res["audit_assignments"].values()]
            + [res["advisory_assignments"][0]["profile_id"]]
        )
        eff_q = tuple(qsr["effective_quorum"])
        dec_id = (
            qsr["allocation_decision_id"]
            if not tamper_cand_ro
            else cda._decision_id(snap_digest, strategy, eff_q, formal_profs)
        )
        _write_json(root / "snap.json", {
            "schema": "capability-snapshot/1", "schema_version": 2, "captured_at": 1000,
            "tainted_families": list(qsr["tainted_families"]),
            "audit_role_requirements": role_reqs, "candidates": snap_cands,
            "capability_snapshot_digest": snap_digest, "allocation_decision_id": dec_id,
        })
        att = {
            "wp_id": "WP-1", "effective_policy_digest": "pol-1",
            "capability_snapshot_ref": "snap.json",
            "capability_snapshot_digest": snap_digest, "allocation_decision_id": dec_id,
            "strategy": strategy, "effective_quorum": list(eff_q),
            "shortage_floor_quorum": list(qsr["shortage_floor_quorum"]),
        }
        if strategy == "advisory_plus_2r1s_degraded":
            deg = qsr["degraded_seats"][0]
            att["degraded_fallback_tiers"] = ["tier_s", "tier_e1"]
            att["degraded_seats"] = [{"role": deg["role"], "tier": deg["tier"]}]
        audit_recs = [
            {"seat": {"role": r, "tier": s["capability_tier"], "profile_id": s["profile_id"]}}
            for r, s in res["audit_assignments"].items()
        ]
        adv_recs = [{
            "seat": "ADVISORY-1", "tier": "tier_s1", "voting_weight": 0,
            "valid": True, "shortage_eligible": True,
            "profile_id": res["advisory_assignments"][0]["profile_id"],
        }]
        eff = {
            "audit_quorum_shortage_strategy": strategy, "advisory_seats_enabled": True,
            "advisory_seat_count": 1, "quorum_shortage_min_reviewers": 1,
            "quorum_shortage_min_supervisors": 1,
            "degraded_audit_fallback_tiers": ["tier_s", "tier_e1"],
        }
        ctx = {
            "request_dir": root, "repo_root": root, "manifest": {"slice_id": "slice-1"},
            "effective_digest": "pol-1", "expected_anchor": "a" * 40,
            "allow_manual": False, "disabled_pools": set(), "all_rec": [], "ref_ts": 1000,
        }
        return att, eff, audit_recs, adv_recs, ctx, set(qsr["tainted_families"])

    def _build_shortage_gate_case(
        self, root: Path, strategy: str, *, tamper_cand_ro: bool = False
    ) -> tuple[dict, dict, list, list, dict, set]:
        cands = [
            _exec_cand("pool-exec", "m-exec", "fam-author"),
            _cand("pool-author-s1", "m-author-s1", "fam-author", tool_access="readonly_repo"),
            _cand("pool-a", "m-a", "fam-a", tool_access="readonly_repo"),
            _cand("pool-b", "m-b", "fam-b", tool_access="readonly_repo"),
            _cand("pool-c", "m-c", "fam-c", tool_access="none", execution_style="packaged_context_only"),
        ]
        if strategy == "advisory_plus_2r1s_degraded":
            cands.append(_cand("pool-c-e1", "m-c-e1", "fam-c", tier="tier_e1", tool_access="readonly_repo"))
        role_reqs = {
            r: {"required_tool_access": "readonly_repo", "require_sensitive_read_isolation": False}
            for r in ("REVIEW-1", "REVIEW-2", "SUP-1", "ADVISORY-1")
        }
        res = cda.allocate_diverse_topology(
            cands, exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            audit_role_min_rank={"REVIEW-1": 3, "REVIEW-2": 3, "SUP-1": 3},
            audit_role_requirements=role_reqs, required_tool_access="readonly_repo",
            audit_quorum_shortage_strategy=strategy,
            degraded_audit_fallback_tiers=("tier_s", "tier_e1"),
            advisory_seats_enabled=True, advisory_seat_count=1,
            advisory_paid_cost_cap_ratio=1.0,
        )
        snap_cands = [
            {**c, "tool_access": "readonly_repo"}
            if tamper_cand_ro and c["profile_id"] == "pool-c:m-c" else c
            for c in cands
        ]
        return self._shortage_gate_payloads(
            root, strategy, res, role_reqs, snap_cands, tamper_cand_ro=tamper_cand_ro
        )

    def test_shortage_two_track_e2e_gate_accepts_and_rejects_tampered_v2_snapshot(self):
        for strategy, expected in (
            ("advisory_plus_1r1s", (1, 1)),
            ("advisory_plus_2r1s_degraded", (2, 1)),
        ):
            with self.subTest(strategy=strategy), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                att, eff, audit_recs, adv_recs, ctx, taint = self._build_shortage_gate_case(
                    root, strategy
                )
                violations = []
                out = gate._verify_quorum_shortage_attestation(
                    att, "WP-1", (2, 1), audit_recs, adv_recs,
                    {"effective": eff}, taint, ctx, violations,
                )
                self.assertEqual(out, expected)
                self.assertEqual(violations, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            att, eff, audit_recs, adv_recs, ctx, taint = self._build_shortage_gate_case(
                root, "advisory_plus_1r1s", tamper_cand_ro=True
            )
            violations = []
            out = gate._verify_quorum_shortage_attestation(
                att, "WP-1", (2, 1), audit_recs, adv_recs,
                {"effective": eff}, taint, ctx, violations,
            )
            self.assertIsNone(out)
            self.assertTrue(
                any(v["code"] == "quorum_shortage_forged_or_unverifiable" for v in violations)
            )

    def test_cross_family_escalation_receipt_inherits_all_tainted_families(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = _write_author_receipt(
                root,
                "author-escalated.json",
                role="EXEC-E1",
                pool="pool-e1",
                model="m-e1",
                family="fam-b",
                effective_tainted=["fam-author", "fam-a", "fam-b"],
            )
            ok, fams, err = daw._extract_author_families(
                {
                    "authors": [str(rec)],
                    "author_bindings": [{
                        "receipt_sha256": _sha(rec.read_bytes()),
                        "prompt_sha256": "a" * 64,
                        "code_anchor": "b" * 40,
                    }],
                },
                wp_id="WP-1",
            )
            self.assertTrue(ok, err)
            self.assertEqual(fams, {"fam-author", "fam-a", "fam-b"})
            single_fams, _ = dc._audit_author_receipts(
                argparse.Namespace(author_receipt=[str(rec)], wp_id="WP-1")
            )
            self.assertEqual(single_fams, {"fam-author", "fam-a", "fam-b"})

    def test_p1_sri_collapse_preservation_and_free_first_formal_audit(self):
        ordered = [
            {
                "backend_pool_id": "pool-ro", "origin_family": "fam-a",
                "capability_tier": "tier_s1", "model_id": "m-sri",
                "profile_id": "pool-ro:m-sri", "tool_access": "readonly_repo",
                "sensitive_read_isolation": "enforced",
                "recommended_roles": [], "excluded_roles": [],
            },
            {
                "backend_pool_id": "pool-ro", "origin_family": "fam-a",
                "capability_tier": "tier_s1", "model_id": "m-nosri",
                "profile_id": "pool-ro:m-nosri", "tool_access": "readonly_repo",
                "sensitive_read_isolation": "none",
                "recommended_roles": [], "excluded_roles": [],
            },
        ]
        collapsed = ds._collapse_probe_classes(
            [("pool-ro:m-sri", ordered[0]), ("pool-ro:m-nosri", ordered[1])],
            {"exec_roles": (), "audit_roles": ("REVIEW-1",)},
        )
        self.assertEqual(len(collapsed), 2)

        cands = [
            _exec_cand("pool-exec", "m-exec", "fam-author"),
            _cand("pool-paid-a", "m-paid-a", "fam-a", cost=1.0),
            _cand("pool-free-a", "m-free-a", "fam-a", cost=0.0),
            _cand("pool-b", "m-b", "fam-b", cost=0.5),
            _cand("pool-c", "m-c", "fam-c", cost=0.5),
        ]
        res = cda.allocate_diverse_topology(
            cands,
            exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            cost_balance_mode="free_first_weighted",
        )
        chosen = {s["profile_id"] for s in res["audit_assignments"].values()}
        self.assertIn("pool-free-a:m-free-a", chosen)
        self.assertNotIn("pool-paid-a:m-paid-a", chosen)


class SingleSeatSelectionAndFailoverTests(unittest.TestCase):
    def _base_env(self, root: Path, *, script_body: str | None = None) -> tuple[Path, Path]:
        fake_home = root / "_home"
        fake_home.mkdir()
        script = root / "auditor.py"
        script.write_text(
            script_body or 'import sys\nsys.stdin.buffer.read()\nprint("VERDICT: PASS")\n',
            encoding="utf-8",
        )
        models = [
            {"pool": "pool-a", "model_id": "m-a", "runtime": "pool-a",
             "origin_family": "fam-a", "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-b", "model_id": "m-b", "runtime": "pool-b",
             "origin_family": "fam-b", "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-author", "model_id": "m-author", "runtime": "pool-author",
             "origin_family": "fam-author", "capability_tier": "tier_s1", "model_source": "official"},
        ]
        executors = [
            {"pool": m["pool"], "model_id": m["model_id"], "modes": ["ask"],
             "declared_readonly": True, "argv_template": [sys.executable, str(script)],
             "stdin_mode": "prompt"}
            for m in models
        ]
        _setup_single_seat_env(root, models, executors)
        task = root / "task.txt"
        task.write_text("Audit task.\n", encoding="utf-8")
        return fake_home, task

    def test_formal_auto_requires_author_family_and_exclude_cannot_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home, task = self._base_env(root)
            for extra in ((), ("--exclude-family", "fam-a")):
                code, out, err = _run_dispatch(
                    (
                        "--task-file", str(task), "--project-root", str(root),
                        "--audit-exec-seat", "REVIEW-1", *extra,
                        "--raw-output", str(root / "raw.txt"),
                        "--wp-audit-receipt", str(root / "wp.json"),
                        "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                        "--receipt", str(root / "disp.json"), "--now-ts", "12345",
                    ),
                    fake_home,
                )
                self.assertEqual(code, 2)
                self.assertIn("audit_author_family_required", out + err)

    def test_advisory_author_receipt_same_origin_and_invalid_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home, task = self._base_env(
                root,
                script_body='import sys\nsys.stdin.buffer.read()\nprint("ADVISORY_VERDICT: PASS")\n',
            )
            auth_ok = _write_author_receipt(root, "auth-ok.json", family="fam-author")
            wp_out = root / "adv-wp.json"
            code, out, err = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "ADVISORY-1",
                    "--author-receipt", str(auth_ok),
                    "--exclude-family", "fam-a",
                    "--raw-output", str(root / "adv-raw.txt"),
                    "--wp-audit-receipt", str(wp_out),
                    "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                    "--receipt", str(root / "adv-disp.json"), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertEqual(code, 0, out + err)
            wp_data = json.loads(wp_out.read_text(encoding="utf-8"))
            disp_data = json.loads((root / "adv-disp.json").read_text(encoding="utf-8"))
            self.assertEqual(wp_data["seat"]["family"], "fam-author")
            self.assertTrue(disp_data.get("author_receipts"))

            # Missing same-origin input (even explicit pool+model) -> audit_same_origin_family_required
            code_miss, out_m, err_m = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "ADVISORY-1",
                    "--audit-seat-pool", "pool-a", "--audit-seat-model", "m-a",
                    "--exclude-family", "fam-a",
                    "--raw-output", str(root / "m-raw.txt"),
                    "--wp-audit-receipt", str(root / "m-wp.json"),
                    "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                    "--receipt", str(root / "m-disp.json"), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertEqual(code_miss, 2)
            self.assertIn("audit_same_origin_family_required", out_m + err_m)

            # Explicit independent non-same-origin -> advisory_seat_not_same_origin
            code_non, out_n, err_n = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "ADVISORY-1",
                    "--audit-seat-pool", "pool-a", "--audit-seat-model", "m-a",
                    "--author-family", "fam-author",
                    "--raw-output", str(root / "n-raw.txt"),
                    "--wp-audit-receipt", str(root / "n-wp.json"),
                    "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                    "--receipt", str(root / "n-disp.json"), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertEqual(code_non, 2)
            self.assertIn("advisory_seat_not_same_origin", out_n + err_n)

            # observed_model_mismatch & corrupt receipt -> audit_author_receipt_invalid
            bad_mm = _write_author_receipt(root, "bad-mm.json", mismatch=True)
            bad_corrupt = root / "corrupt.json"
            bad_corrupt.write_text("{bad json", encoding="utf-8")
            for bad in (bad_mm, bad_corrupt):
                c_bad, o_bad, e_bad = _run_dispatch(
                    (
                        "--task-file", str(task), "--project-root", str(root),
                        "--audit-exec-seat", "ADVISORY-1",
                        "--author-receipt", str(bad),
                        "--raw-output", str(root / "b-raw.txt"),
                        "--wp-audit-receipt", str(root / "b-wp.json"),
                        "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                        "--receipt", str(root / "b-disp.json"), "--now-ts", "12345",
                    ),
                    fake_home,
                )
                self.assertEqual(c_bad, 2)
                self.assertIn("audit_author_receipt_invalid", o_bad + e_bad)

    def test_gate_unconditional_advisory_same_origin_check_acr_v14_sup_b02(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = b"ADVISORY_VERDICT: PASS\n"
            raw_rel = "adv-raw.txt"
            (root / raw_rel).write_bytes(raw)
            task_rel = "adv-task.md"
            task_b = b"Read-only.\n"
            (root / task_rel).write_bytes(task_b)
            seat = {
                "role": "ADVISORY-1", "pool": "pool-indep", "model_id": "m-indep",
                "family": "fam-indep", "tier": "tier_s1", "profile_id": "pool-indep:m-indep",
            }
            _write_json(root / "adv-disp.json", {
                "schema": "dispatch-receipt/1", "dispatch_kind": "audit",
                "mode": "ask", "status": "dispatched",
                "prompt": {"task_file": task_rel, "sha256": _sha(task_b), "bytes": len(task_b)},
                "execution": {"exit_code": 0, "semantic_state": "ok", "executed_seat": seat},
                "output": {"file": raw_rel, "bytes": len(raw), "sha256": _sha(raw)},
            })
            _write_json(root / "adv-wp.json", {
                "schema": "wp-audit-receipt/1", "slice_id": "slice-1", "wp_id": "WP-1",
                "code_anchor_commit": "a" * 40, "effective_policy_digest": "pol-1",
                "seat": seat, "tier": "tier_s1", "voting_weight": 0, "advisory_only": True,
                "verdict": "PASS", "open_blockers": 0,
                "raw_receipt_path": raw_rel, "raw_receipt_sha256": _sha(raw),
                "audit_dispatch_receipt_path": "adv-disp.json",
            })
            ctx = {
                "request_dir": root, "repo_root": root,
                "manifest": {"slice_id": "slice-1"}, "effective_digest": "pol-1",
                "expected_anchor": "a" * 40, "allow_manual": False,
                "disabled_pools": set(),
                "all_rec": [],
                "ref_ts": 1000,
            }
            violations = []
            gate._validate_advisory_seats(
                [{"seat": "ADVISORY-1", "receipt_path": "adv-wp.json", "pool": "pool-indep",
                  "model_id": "m-indep", "family": "fam-indep", "tier": "tier_s1",
                  "profile_id": "pool-indep:m-indep",
                  "evidence_tier": "verified_readonly_invocation",
                  "handshake_passed": True, "available": True,
                  "quota_exhausted": False, "expires_at": 9999999999}],
                {"WP-1"}, "WP-1", ctx, set(), violations,
                tainted_families={"fam-author"},
                verified_formal_audit_families={"fam-a", "fam-b"},
            )
            self.assertTrue(
                any(v["code"] == "advisory_seat_not_same_origin" for v in violations),
                violations,
            )

    def test_bounded_transient_failover_and_non_failover_stop_conditions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home, task = self._base_env(root)
            calls = []

            def _fake_run(_runnable, _prompt, _root, **_kw):
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    return {
                        "ok": False, "exit_code": 1, "timed_out": True,
                        "qualified_stop_proven": True,
                        "duration_ms": 10, "reply_text": "transient error\n",
                        "stdout": "", "stderr": "timeout", "error_code": "timed_out",
                    }
                return {
                    "ok": True, "exit_code": 0, "timed_out": False,
                    "qualified_stop_proven": True,
                    "duration_ms": 10, "reply_text": "VERDICT: PASS\n",
                    "stdout": "VERDICT: PASS\n", "stderr": "",
                }

            (root / "out").mkdir()
            disp_path = root / "out" / "disp.json"
            with mock.patch.object(dc, "run_declarative_executor", side_effect=_fake_run):
                code, out, err = _run_dispatch(
                    (
                        "--task-file", str(task), "--project-root", str(root),
                        "--quota-evidence", str(root / "quota.json"),
                        "--audit-exec-seat", "REVIEW-1", "--author-family", "fam-author",
                        "--raw-output", str(root / "out" / "raw.txt"),
                        "--wp-audit-receipt", str(root / "out" / "wp.json"),
                        "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                        "--receipt", str(disp_path), "--now-ts", "12345",
                    ),
                    fake_home,
                )
            self.assertEqual(code, 0, out + err)
            self.assertEqual(len(calls), 2)
            self.assertEqual(list((root / "out").glob("*.attempt-*")), [])
            receipt = json.loads(disp_path.read_text(encoding="utf-8"))
            self.assertEqual(len(receipt.get("failover_attempts", [])), 1)
            self.assertNotEqual(receipt["failover_attempts"][0]["status"], "dispatched")

        # Valid CHANGES_REQUESTED or unverified stop must NOT failover
        for raw_txt, qsp in ((b"VERDICT: CHANGES_REQUESTED\n", True), (b"err\n", False)):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fake_home, task = self._base_env(root)
                seen = []

                def _no_failover(_runnable, _prompt, _root, **_kw):
                    seen.append(1)
                    return {
                        "ok": qsp, "exit_code": 0 if qsp else 1, "timed_out": not qsp,
                        "qualified_stop_proven": qsp, "duration_ms": 5,
                        "reply_text": raw_txt.decode("utf-8"),
                        "stdout": raw_txt.decode("utf-8"), "stderr": "",
                        "error_code": None if qsp else "unverified_stop",
                    }

                with mock.patch.object(dc, "run_declarative_executor", side_effect=_no_failover):
                    _run_dispatch(
                        (
                            "--task-file", str(task), "--project-root", str(root),
                            "--quota-evidence", str(root / "quota.json"),
                            "--audit-exec-seat", "REVIEW-1", "--author-family", "fam-author",
                            "--raw-output", str(root / "raw2.txt"),
                            "--wp-audit-receipt", str(root / "wp2.json"),
                            "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", "a" * 40,
                            "--receipt", str(root / "disp2.json"), "--now-ts", "12345",
                        ),
                        fake_home,
                    )
                self.assertEqual(len(seen), 1)


class PackagedRepoAndGateReplayTests(unittest.TestCase):
    def test_commits_deletes_renames_and_max_files_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root_sha = _init_git_repo(root)
            root_pkg = dp.build_packaged_repo_context(root, code_anchor=root_sha)
            self.assertTrue(root_pkg["ok"], root_pkg)

            # Normal commit with rename + delete
            (root / "renamed.txt").write_text("base\nmodified\n", encoding="utf-8")
            (root / "to_del.txt").write_text("bye\n", encoding="utf-8")
            (root / "base.txt").unlink()
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "rename_and_add")
            (root / "to_del.txt").unlink()
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "delete_file")
            del_sha = _git(root, "rev-parse", "HEAD")
            del_pkg = dp.build_packaged_repo_context(root, code_anchor=del_sha)
            self.assertTrue(del_pkg["ok"], del_pkg)
            self.assertIn("to_del.txt", del_pkg["summary"]["deleted_paths"])

            # Merge commit uses first_parent
            _git(root, "checkout", "-b", "side", root_sha)
            (root / "side.txt").write_text("side\n", encoding="utf-8")
            _git(root, "add", "side.txt")
            _git(root, "commit", "-m", "side")
            _git(root, "checkout", "master")
            _git(root, "merge", "--no-ff", "side", "-m", "merge_side")
            merge_sha = _git(root, "rev-parse", "HEAD")
            merge_pkg = dp.build_packaged_repo_context(root, code_anchor=merge_sha)
            self.assertTrue(merge_pkg["ok"], merge_pkg)
            self.assertEqual(merge_pkg["summary"]["merge_base_mode"], "first_parent")

            # Exceeding max_files -> packaged_context_exceeds_file_limit
            for idx in range(5):
                (root / f"f_{idx}.txt").write_text(f"{idx}\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "many")
            many_sha = _git(root, "rev-parse", "HEAD")
            over = dp.build_packaged_repo_context(root, code_anchor=many_sha, max_files=3)
            self.assertFalse(over["ok"])
            self.assertTrue(over["overflow"])
            self.assertEqual(over["reason"], "packaged_context_exceeds_file_limit")

    def test_rejects_symlinks_binary_non_utf8_and_literal_pathspecs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            # Non-UTF8 / binary file
            (root / "bin.dat").write_bytes(b"\x00\xff\xfe\x80")
            _git(root, "add", "bin.dat")
            _git(root, "commit", "-m", "bin")
            bin_sha = _git(root, "rev-parse", "HEAD")
            res_bin = dp.build_packaged_repo_context(root, code_anchor=bin_sha)
            self.assertFalse(res_bin["ok"])
            self.assertEqual(res_bin["reason"], "packaged_context_unsupported_object")

            # Symlink mode 120000 via git update-index (works cross-platform without OS symlink privs)
            _git(root, "checkout", "-b", "sym", "HEAD~1")
            blob_sha = _git(root, "hash-object", "-w", "--stdin") if False else subprocess.run(
                ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                input=b"base.txt", capture_output=True, check=True,
            ).stdout.decode().strip()
            _git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob_sha},link.txt")
            _git(root, "commit", "-m", "symlink")
            sym_sha = _git(root, "rev-parse", "HEAD")
            res_sym = dp.build_packaged_repo_context(root, code_anchor=sym_sha)
            self.assertFalse(res_sym["ok"])
            self.assertEqual(res_sym["reason"], "packaged_context_unsupported_object")

            # --literal-pathspecs: wildcard in write_set does not match other files
            _git(root, "checkout", "-b", "lit", "HEAD~1")
            (root / "real.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "real.py")
            _git(root, "commit", "-m", "real_py")
            lit_sha = _git(root, "rev-parse", "HEAD")
            res_lit = dp.build_packaged_repo_context(
                root, code_anchor=lit_sha, write_set=["*.py"]
            )
            self.assertTrue(res_lit["ok"], res_lit)
            self.assertEqual(res_lit["summary"]["file_count"], 0)

    def test_combined_byte_limit_snapshot_plus_diff_exceeds_max(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "data.txt").write_text("A" * 300 + "\n", encoding="utf-8")
            _git(root, "add", "data.txt")
            _git(root, "commit", "-m", "data")
            sha = _git(root, "rev-parse", "HEAD")
            full = dp.build_packaged_repo_context(root, code_anchor=sha, max_bytes=65536)
            self.assertTrue(full["ok"])
            s_bytes = full["summary"]["snapshot_bytes"]
            d_bytes = full["summary"]["diff_bytes"]
            cap = max(s_bytes, d_bytes) + 1
            self.assertLess(cap, s_bytes + d_bytes)
            over = dp.build_packaged_repo_context(root, code_anchor=sha, max_bytes=cap)
            self.assertFalse(over["ok"])
            self.assertTrue(over["overflow"])
            self.assertEqual(over["reason"], "packaged_context_exceeds_byte_limit")

    def test_gate_closed_set_replay_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "mod.py").write_text("print('hi')\n", encoding="utf-8")
            _git(root, "add", "mod.py")
            _git(root, "commit", "-m", "mod")
            sha = _git(root, "rev-parse", "HEAD")
            pkg = dp.build_packaged_repo_context(root, code_anchor=sha)
            task = root / "task.md"
            task.write_text("Review mod.py.\n", encoding="utf-8")
            composed_text, _ = dp.compose_prompt_with_blocks(
                task.read_text(encoding="utf-8"), [], pkg["blocks"]
            )
            composed = composed_text.encode("utf-8")
            receipt = {
                "prompt": {"sha256": _sha(composed), "bytes": len(composed)},
                "materials": pkg["materials"],
            }
            self.assertTrue(gate._prompt_digest_ok(task, receipt, root, sha))

            # Path traversal, anchor mismatch, unknown kind -> rejected
            bad_trav = {
                **receipt,
                "materials": [{**pkg["materials"][1], "path": "../secret.txt"}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, bad_trav, root, sha))
            bad_anchor = {
                **receipt,
                "materials": [{**pkg["materials"][1], "code_anchor": "b" * 40}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, bad_anchor, root, sha))
            bad_kind = {
                **receipt,
                "materials": [{**pkg["materials"][1], "kind": "unknown_kind"}],
            }
            self.assertFalse(gate._prompt_digest_ok(task, bad_kind, root, sha))

    def test_executor_budget_stdin_auto_offload_vs_inline(self):
        offload_prof = {
            "pool": "p-off", "model_id": "m-off", "modes": ["ask"],
            "stdin_mode": "prompt",
            "argv_template": ["tool", "--delivery-mode", "auto"],
            "max_input_bytes": 100,
            "attachment_delivery": {
                "supported": True, "max_attachment_count": 1,
                "max_attachment_bytes": 5000, "max_total_attachment_bytes": 5000,
            },
        }
        inline_prof = {
            "pool": "p-in", "model_id": "m-in", "modes": ["ask"],
            "stdin_mode": "prompt", "argv_template": ["tool"],
            "max_input_bytes": 100,
        }
        text = "X" * 200
        res_off = dp.evaluate_executor_prompt_budget(offload_prof, text, 65536)
        res_in = dp.evaluate_executor_prompt_budget(inline_prof, text, 65536)
        self.assertEqual(res_off["delivery_channel"], "stdin_auto_offload")
        self.assertTrue(res_off["fits"])
        self.assertEqual(res_in["delivery_channel"], "inline_prompt")
        self.assertFalse(res_in["fits"])
        self.assertEqual(res_in["reason"], "packaged_context_exceeds_executor_limit")

    def _setup_overflow_reroute_env(self, root: Path) -> str:
        _init_git_repo(root)
        (root / "big.txt").write_text("B" * 2000 + "\n", encoding="utf-8")
        _git(root, "add", "big.txt")
        _git(root, "commit", "-m", "big")
        sha = _git(root, "rev-parse", "HEAD")
        script = root / "ro_exec.py"
        script.write_text('import sys\nsys.stdin.buffer.read()\nprint("VERDICT: PASS")\n', encoding="utf-8")
        models = [
            {"pool": "pool-free", "model_id": "m-free", "runtime": "pool-free",
             "origin_family": "fam-free", "capability_tier": "tier_s1", "model_source": "official",
             "verified_tool_access": "none"},
            {"pool": "pool-ro", "model_id": "m-ro", "runtime": "pool-ro",
             "origin_family": "fam-ro", "capability_tier": "tier_s1", "model_source": "official",
             "verified_tool_access": "readonly_repo"},
        ]
        executors = [
            {"pool": "pool-free", "model_id": "m-free", "modes": ["ask"],
             "declared_readonly": True, "execution_style": "packaged_context_only",
             "capability_boundary": {"tool_access": "none"},
             "argv_template": [sys.executable, str(script)], "stdin_mode": "prompt",
             "max_input_bytes": 200},
            {"pool": "pool-ro", "model_id": "m-ro", "modes": ["ask"],
             "declared_readonly": True, "execution_style": "interactive_tools",
             "capability_boundary": {"tool_access": "readonly_repo"},
             "argv_template": [sys.executable, str(script)], "stdin_mode": "prompt"},
        ]
        _setup_single_seat_env(
            root, models, executors,
            project_extra={
                "cost_balance_mode": "free_first_weighted",
                "audit_capability_policy": {"allow_unmediated_readonly_overflow": True},
            },
        )
        _write_json(
            root / "quota.json",
            {
                "entries": [
                    {"pool": "pool-free", "model": "m-free",
                     "quota_exhausted": False, "credit_multiplier": 0.0},
                    {"pool": "pool-ro", "model": "m-ro",
                     "quota_exhausted": False, "credit_multiplier": 0.8},
                ],
            },
        )
        (root / "task.txt").write_text("Review.\n", encoding="utf-8")
        return sha

    def test_auto_overflow_reroute_to_readonly_repo_vs_explicit_fail_closed(self):
        # Auto overflow strips packaged body and reroutes to readonly_repo; explicit fails closed.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            fake_home = base / "home"
            fake_home.mkdir()
            sha = self._setup_overflow_reroute_env(root)
            task = root / "task.txt"
            disp_auto = root / "disp-auto.json"
            c_auto, o_auto, e_auto = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "REVIEW-1", "--author-family", "fam-author",
                    "--audit-purpose", "diff_review", "--context-mode", "auto",
                    "--raw-output", str(root / "raw-auto.txt"),
                    "--wp-audit-receipt", str(root / "wp-auto.json"),
                    "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", sha,
                    "--receipt", str(disp_auto), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertEqual(c_auto, 0, o_auto + e_auto)
            rec_auto = json.loads(disp_auto.read_text(encoding="utf-8"))
            self.assertEqual(rec_auto["execution"]["executed_seat"]["pool"], "pool-ro")
            self.assertEqual(rec_auto.get("materials", []), [])

            c_exp, o_exp, e_exp = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "REVIEW-1", "--author-family", "fam-author",
                    "--context-mode", "packaged_repo",
                    "--raw-output", str(root / "raw-exp.txt"),
                    "--wp-audit-receipt", str(root / "wp-exp.json"),
                    "--wp-id", "WP-1", "--slice-id", "s1", "--code-anchor", sha,
                    "--receipt", str(root / "disp-exp.json"), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertEqual(c_exp, 2)
            self.assertIn("packaged_context_exceeds_executor_limit", o_exp + e_exp)


class AuditWaveCliZeroSideEffectTests(unittest.TestCase):
    def _run_wave_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["audit-wave", *argv])
        return code, buf.getvalue()

    def test_audit_wave_cli_zero_side_effect_preflight_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "other"
            other.mkdir()
            task = root / "task.md"
            task.write_text("Review.\n", encoding="utf-8")
            policy_path = root / "policy.json"
            _write_json(policy_path, {"schema_version": 1})
            inline_path = root / "inline.md"
            inline_path.write_text("inline\n", encoding="utf-8")
            author = _write_author_receipt(root, "auth.json")
            base_req = {
                "task_file": str(task),
                "raw_output": str(root / "r1.txt"),
                "wp_audit_receipt": str(root / "wp1.json"),
                "receipt": str(root / "d1.json"),
                "wp_id": "WP-1",
                "slice_id": "s1",
                "code_anchor": "a" * 40,
                "policy": str(policy_path),
                "inline_file": str(inline_path),
            }
            specs = [
                # 1. Cross-project
                (
                    "cross_project_wave",
                    {
                        "schema": "audit-wave-spec/1",
                        "project_root": str(other),
                        "packages": {"WP-1": {"authors": [str(author)], "requests": {"REVIEW-1": base_req}}},
                    },
                ),
                # 2. Duplicate output colliding with --output
                (
                    "audit_wave_output_conflict:REVIEW-1:raw_output",
                    {
                        "schema": "audit-wave-spec/1",
                        "project_root": str(root),
                        "packages": {
                            "WP-1": {
                                "authors": [str(author)],
                                "requests": {"REVIEW-1": {**base_req, "raw_output": str(root / "wave.json")}},
                            }
                        },
                    },
                ),
                # 3. Preset pool/model forbidden
                (
                    "audit_wave_unknown_request_field:audit_seat_pool",
                    {
                        "schema": "audit-wave-spec/1",
                        "project_root": str(root),
                        "packages": {
                            "WP-1": {
                                "authors": [str(author)],
                                "requests": {"REVIEW-1": {**base_req, "audit_seat_pool": "pool-a"}},
                            }
                        },
                    },
                ),
            ]
            for idx, (expected_code, spec_data) in enumerate(specs):
                spec_path = root / f"spec-{idx}.json"
                _write_json(spec_path, spec_data)
                out_path = root / "wave.json"
                code, raw = self._run_wave_cli(
                    ["--spec", str(spec_path), "--project-root", str(root), "--output", str(out_path)]
                )
                self.assertEqual(code, 2, raw)
                payload = json.loads(raw)
                self.assertEqual(payload.get("code"), expected_code, raw)
                self.assertFalse(out_path.exists())
                self.assertFalse((root / "d1.json").exists())


class AuthorReceiptTrellisPackageWpScopeTests(unittest.TestCase):
    """ACR-DOGFOOD-B01: --author-receipt honors trellis_package.wp_id and integration scope."""

    def _payload(
        self,
        *,
        wp_id: str | None = None,
        trellis_wp_id: str | None = None,
        task_file: str = "wp1-policy-boundary-task.md",
    ) -> dict:
        seat = {
            "role": "EXEC-E2",
            "pool": "pool-exec",
            "model_id": "m-exec",
            "family": "fam-author",
            "profile_id": "pool-exec:m-exec",
        }
        payload = {
            "schema": "dispatch-receipt/1",
            "dispatch_id": "disp-exec-1",
            "dispatch_kind": "work",
            "status": "dispatched",
            "wp_id": wp_id,
            "prompt": {"task_file": task_file, "sha256": "a" * 64},
            "execution": {
                "exit_code": 0,
                "semantic_state": "ok",
                "executed_seat": dict(seat),
            },
            "seats": {"execution": [dict(seat)]},
        }
        if trellis_wp_id is not None:
            payload["trellis_package"] = {"wp_id": trellis_wp_id}
        return payload

    def test_trellis_package_wp_id_match_and_mismatch_fail_closed(self):
        path = Path("author-trellis.json")
        payload = self._payload(trellis_wp_id="WP-ACR-POLICY-BOUNDARY")
        self.assertEqual(
            daw._validate_author_receipt_payload(payload, path, "WP-ACR-POLICY-BOUNDARY"),
            (True, ""),
        )
        ok, reason = daw._validate_author_receipt_payload(
            payload, path, "WP-ACR-ALLOC-SEATS"
        )
        self.assertFalse(ok)
        self.assertIn("author_receipt_wp_mismatch", reason)

    def test_conflicting_top_level_and_trellis_wp_id_fail_closed(self):
        path = Path("author-conflict.json")
        payload = self._payload(wp_id="WP-A", trellis_wp_id="WP-B")
        for target in ("WP-A", "__integration__"):
            with self.subTest(target=target):
                ok, reason = daw._validate_author_receipt_payload(payload, path, target)
                self.assertFalse(ok)
                self.assertIn("author_receipt_wp_mismatch", reason)

    def test_integration_scope_accepts_structured_and_unstructured_receipts(self):
        path = Path("author-integration.json")
        for payload in (
            self._payload(trellis_wp_id="WP-ACR-POLICY-BOUNDARY"),
            self._payload(),
        ):
            with self.subTest(has_trellis="trellis_package" in payload):
                self.assertEqual(
                    daw._validate_author_receipt_payload(payload, path, "__integration__"),
                    (True, ""),
                )

    def test_unstructured_wp_with_unrelated_task_file_still_fails_closed(self):
        path = Path("author-unstructured.json")
        payload = self._payload(task_file="other-unrelated-task.md")
        ok, reason = daw._validate_author_receipt_payload(
            payload, path, "WP-ACR-POLICY-BOUNDARY"
        )
        self.assertFalse(ok)
        self.assertIn("author_receipt_wp_mismatch", reason)

    def test_single_seat_author_receipt_path_honors_trellis_and_integration_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = root / "valid.json"
            _write_json(valid, self._payload(trellis_wp_id="WP-ACR-POLICY-BOUNDARY"))
            fams, rows = dc._audit_author_receipts(
                argparse.Namespace(
                    author_receipt=[str(valid)], wp_id="WP-ACR-POLICY-BOUNDARY"
                )
            )
            self.assertEqual(fams, {"fam-author"})
            self.assertEqual(len(rows), 1)
            with self.assertRaisesRegex(ValueError, "audit_author_receipt_invalid"):
                dc._audit_author_receipts(
                    argparse.Namespace(
                        author_receipt=[str(valid)], wp_id="WP-ACR-ALLOC-SEATS"
                    )
                )
            conflict = root / "conflict.json"
            _write_json(conflict, self._payload(wp_id="WP-A", trellis_wp_id="WP-B"))
            with self.assertRaisesRegex(ValueError, "audit_author_receipt_invalid"):
                dc._audit_author_receipts(
                    argparse.Namespace(
                        author_receipt=[str(conflict)], wp_id="__integration__"
                    )
                )
            fams_int, _ = dc._audit_author_receipts(
                argparse.Namespace(
                    author_receipt=[str(valid)], wp_id="__integration__"
                )
            )
            self.assertEqual(fams_int, {"fam-author"})

    def test_single_seat_cli_author_receipt_integration_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home, task = SingleSeatSelectionAndFailoverTests()._base_env(
                root,
                script_body='import sys\nsys.stdin.buffer.read()\nprint("ADVISORY_VERDICT: PASS")\n',
            )
            auth = root / "auth-trellis.json"
            _write_json(auth, self._payload(trellis_wp_id="WP-ACR-POLICY-BOUNDARY"))
            common = (
                "--task-file", str(task), "--project-root", str(root),
                "--quota-evidence", str(root / "quota.json"),
                "--audit-exec-seat", "ADVISORY-1", "--author-receipt", str(auth),
                "--exclude-family", "fam-a",
            )
            code_ok, out_ok, err_ok = _run_dispatch(
                (*common, "--raw-output", str(root / "int-raw.txt"),
                 "--wp-audit-receipt", str(root / "int-wp.json"),
                 "--wp-id", "__integration__", "--slice-id", "s1",
                 "--code-anchor", "a" * 40,
                 "--receipt", str(root / "int-disp.json"), "--now-ts", "12345"),
                fake_home,
            )
            self.assertEqual(code_ok, 0, out_ok + err_ok)
            code_bad, out_bad, err_bad = _run_dispatch(
                (*common, "--raw-output", str(root / "bad-raw.txt"),
                 "--wp-audit-receipt", str(root / "bad-wp.json"),
                 "--wp-id", "WP-ACR-ALLOC-SEATS", "--slice-id", "s1",
                 "--code-anchor", "a" * 40,
                 "--receipt", str(root / "bad-disp.json"), "--now-ts", "12345"),
                fake_home,
            )
            self.assertEqual(code_bad, 2)
            self.assertIn("audit_author_receipt_invalid", out_bad + err_bad)


class Wp1R1RegressionTests(unittest.TestCase):
    def test_mode_override_explicit_null_rejected(self):
        base = {
            "pool": "p1",
            "model": "m1",
            "execution_style": "cli_agent",
            "role_fit": {"excluded_roles": []},
            "input_limits": {
                "max_input_bytes": 1000,
                "attachment_delivery": "stdin",
            },
        }
        cases = [
            ({"execution_style": None}, dep.resolve_executor_execution_style, "execution_style_invalid"),
            ({"excluded_roles": None}, dep.resolve_executor_role_fit, "executor_role_fit_invalid"),
            ({"max_input_bytes": None}, dep.resolve_executor_input_limits, "executor_input_limits_invalid"),
            ({"attachment_delivery": None}, dep.resolve_executor_input_limits, "executor_input_limits_invalid"),
            ({"capability_boundary": {"max_input_bytes": None}}, dep.resolve_executor_input_limits, "executor_input_limits_invalid"),
        ]
        for override, fn, err in cases:
            entry = {**base, "mode_overrides": {"ask": override}}
            with self.subTest(override=override):
                with self.assertRaisesRegex(ValueError, err):
                    fn(entry, mode="ask")

    def test_mode_override_capability_boundary_tightens_and_rejects_conflict(self):
        entry = {
            "pool": "p1",
            "model": "m1",
            "excluded_roles": [],
            "max_input_bytes": 1000,
            "mode_overrides": {
                "ask": {
                    "capability_boundary": {
                        "excluded_roles": ["plan_review"],
                        "max_input_bytes": 100,
                    }
                }
            },
        }
        for target in (entry, dep.resolve_entry_for_mode(entry, "ask")):
            fit = dep.resolve_executor_role_fit(target, mode="ask")
            limits = dep.resolve_executor_input_limits(target, mode="ask")
            self.assertEqual(fit["excluded_roles"], ("plan_review",))
            self.assertEqual(limits["max_input_bytes"], 100)
        conflict = {
            "pool": "p1",
            "model": "m1",
            "mode_overrides": {
                "ask": {
                    "excluded_roles": [],
                    "capability_boundary": {"excluded_roles": ["plan_review"]},
                }
            },
        }
        with self.assertRaises(ValueError):
            dep.resolve_executor_role_fit(conflict, mode="ask")

    def test_advisory_decoupled_retains_repo_audit_effective_source(self):
        res = usp.resolve_audit_capability_requirement(
            "ADVISORY-1",
            audit_purpose="repo_audit",
            audit_policy={"advisory_seat_tool_access": "any"},
            cli_require_readonly_repo=True,
            is_wave_or_batch=True,
        )
        self.assertEqual(res["required_tool_access"], "readonly_repo")
        self.assertEqual(res["effective_source"], "purpose_repo_audit")


class Wp2R1RegressionTests(unittest.TestCase):
    def test_b01_degraded_review_honors_role_model_binding_and_holds_when_unavailable(self):
        cands = [
            _cand("p-adv", "m-adv", "fam-author", tier="tier_s1", cost=0.0),
            _cand("p1", "m-free", "fam-a", tier="tier_s1", cost=0.0),
            _cand("p2", "m-sup", "fam-b", tier="tier_s1", cost=0.0),
            _cand("p3", "bound", "fam-c", tier="tier_s", cost=0.5),
            _cand("p4", "free-s2", "fam-d", tier="tier_s", cost=0.0),
        ]
        res = cda.resolve_quorum_shortage_allocation(
            cands,
            exec_roles=(),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            strategy="advisory_plus_2r1s_degraded",
            quorum_shortage_min_reviewers=1,
            quorum_shortage_min_supervisors=1,
            advisory_seats_enabled=True,
            advisory_seat_count=1,
            degraded_audit_fallback_tiers=("tier_s",),
            prior_tainted_families=frozenset({"fam-author"}),
            role_model_bindings={"REVIEW-2": "model:bound"},
            cost_balance_mode="free_first_weighted",
            now_ts=1000,
        )
        self.assertEqual(res["audit_assignments"]["REVIEW-2"]["exact_model_id"], "bound")
        with self.assertRaisesRegex(cda.AllocationHoldError, "role_model_binding_unsatisfied"):
            cda.resolve_quorum_shortage_allocation(
                [c for c in cands if c["exact_model_id"] != "bound"],
                exec_roles=(),
                audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                strategy="advisory_plus_2r1s_degraded",
                quorum_shortage_min_reviewers=1,
                quorum_shortage_min_supervisors=1,
                advisory_seats_enabled=True,
                advisory_seat_count=1,
                degraded_audit_fallback_tiers=("tier_s",),
                prior_tainted_families=frozenset({"fam-author"}),
                role_model_bindings={"REVIEW-2": "model:bound"},
                cost_balance_mode="free_first_weighted",
                now_ts=1000,
            )

    def test_b02_advisory_only_includes_config_changed_in_probe_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = {
                "pool": "p1",
                "model_id": "m-stale",
                "modes": ["ask"],
                "declared_readonly": True,
                "argv_template": ["tool"],
                "stdin_mode": "prompt",
                "capability_boundary": {"tool_access": "readonly_repo"},
            }
            live_fp = compute_executor_fingerprint(executor, mode="ask")
            probed = []

            def _prober(items, **_kw):
                rows = []
                for it in items:
                    pool = it.get("backend_pool_id") or it.get("pool")
                    model = it.get("exact_model_id") or it.get("model_id") or it.get("model")
                    ev_tier = it.get("evidence_tier") or "verified_readonly_invocation"
                    probed.append((pool, model))
                    record_evidence(
                        root, pool=pool, model=model,
                        evidence_tier=ev_tier,
                        now_ts=1000, ttl_seconds=3600,
                        executor_fingerprint=live_fp,
                        verified_tool_access="readonly_repo",
                    )
                    rows.append({
                        "pool": pool, "model": model,
                        "evidence_tier": ev_tier, "ok": True,
                    })
                return rows

            record_evidence(
                root, pool="p1", model="m-stale",
                evidence_tier="verified_readonly_invocation",
                now_ts=900, ttl_seconds=3600,
                verified_tool_access="readonly_repo",
                executor_fingerprint="old-fp",
            )
            res = ds.select_seats(
                root,
                models=[{
                    "pool": "p1", "model_id": "m-stale", "runtime": "p1",
                    "origin_family": "fam-a", "capability_tier": "tier_s1",
                    "model_source": "official",
                }],
                selection_policy=usp.validate_selection_policy(
                    {"cost_balance_mode": "free_first_weighted"}
                ),
                executors=[executor],
                exec_roles=(), audit_roles=(), author_families=("fam-a",),
                quota_evidence={
                    ("p1", "m-stale"): {"quota_exhausted": False, "credit_multiplier": 0.0}
                },
                now_ts=1000, ttl_seconds=3600, prober=_prober,
                advisory_seats_enabled=True, advisory_seat_count=1,
                evidence_policy={"change_driven_reprobe": True},
                pool_coverage_probe=True,
            )
            self.assertIn(("p1", "m-stale"), probed)
            self.assertTrue(res["ok"], res)
            advisory_roles = [s["role"] for s in res.get("advisory_seats", [])]
            self.assertIn("ADVISORY-1", advisory_roles)

    def test_b03_family_keep_per_tier_preserves_readonly_repo_over_none(self):
        cands = [
            _cand("p1", "m-none", "fam-a", tier="tier_s1", tool_access="none", cost=0.0),
            _cand("p1", "m-ro", "fam-a", tier="tier_s1", tool_access="readonly_repo", cost=0.5),
            _cand("p2", "m-sup", "fam-b", tier="tier_s1", tool_access="readonly_repo", cost=0.5),
        ]
        res = cda.allocate_diverse_topology(
            cands,
            exec_roles=(),
            audit_roles=("REVIEW-1", "SUP-1"),
            family_keep_per_tier=1,
            audit_role_requirements={
                "REVIEW-1": {"required_tool_access": "readonly_repo"},
                "SUP-1": {"required_tool_access": "readonly_repo"},
            },
            cost_balance_mode="free_first_weighted",
            now_ts=1000,
        )
        self.assertEqual(res["audit_assignments"]["REVIEW-1"]["exact_model_id"], "m-ro")

    def test_b04_invalid_ask_execution_style_does_not_downgrade_to_unrestricted(self):
        bad = _cand("p1", "m-bad", "fam-a", tier="tier_s1")
        bad["mode_overrides"] = {"ask": {"execution_style": "typo", "excluded_roles": ["plan_review"]}}
        with self.assertRaises(ValueError):
            dep.resolve_executor_execution_style(bad, mode="ask")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executors = [
                {
                    "pool": "p1", "model_id": "m-bad", "modes": ["ask"],
                    "declared_readonly": True, "argv_template": ["tool"],
                    "stdin_mode": "prompt",
                    "capability_boundary": {"tool_access": "readonly_repo"},
                    "mode_overrides": {"ask": {"execution_style": "typo", "excluded_roles": ["plan_review"]}},
                },
                {
                    "pool": "p2", "model_id": "m-good", "modes": ["ask"],
                    "declared_readonly": True, "argv_template": ["tool"],
                    "stdin_mode": "prompt",
                    "capability_boundary": {"tool_access": "readonly_repo"},
                },
                {
                    "pool": "p3", "model_id": "m-sup", "modes": ["ask"],
                    "declared_readonly": True, "argv_template": ["tool"],
                    "stdin_mode": "prompt",
                    "capability_boundary": {"tool_access": "readonly_repo"},
                },
            ]
            for ex in executors:
                fp = compute_executor_fingerprint(ex, mode="ask")
                record_evidence(
                    root, pool=ex["pool"], model=ex["model_id"],
                    evidence_tier="verified_readonly_invocation",
                    now_ts=1000, ttl_seconds=3600,
                    executor_fingerprint=fp,
                    verified_tool_access="readonly_repo",
                )
            res = ds.select_seats(
                root,
                models=[
                    {"pool": "p1", "model_id": "m-bad", "runtime": "p1", "origin_family": "fam-a", "capability_tier": "tier_s1", "model_source": "official"},
                    {"pool": "p2", "model_id": "m-good", "runtime": "p2", "origin_family": "fam-b", "capability_tier": "tier_s1", "model_source": "official"},
                    {"pool": "p3", "model_id": "m-sup", "runtime": "p3", "origin_family": "fam-c", "capability_tier": "tier_s1", "model_source": "official"},
                ],
                selection_policy=usp.validate_selection_policy(
                    {"cost_balance_mode": "free_first_weighted"}
                ),
                executors=executors,
                quota_evidence={
                    ("p1", "m-bad"): {"quota_exhausted": False, "credit_multiplier": 0.0},
                    ("p2", "m-good"): {"quota_exhausted": False, "credit_multiplier": 0.5},
                    ("p3", "m-sup"): {"quota_exhausted": False, "credit_multiplier": 0.0},
                },
                exec_roles=(),
                audit_roles=("REVIEW-1", "SUP-1"),
                audit_role_requirements={"REVIEW-1": {"audit_purpose": "plan_review"}},
                now_ts=1000,
                ttl_seconds=3600,
            )
            self.assertTrue(res["ok"], res)
            chosen_models = {s["model"] for s in res.get("audit_seats", [])}
            self.assertNotIn("m-bad", chosen_models)
            self.assertIn("m-good", chosen_models)
            invalid_skips = res.get("skipped", {}).get("capability_config_invalid", [])
            self.assertTrue(any(row.get("model") == "m-bad" for row in invalid_skips), invalid_skips)

    def test_b05_free_first_weighted_multiplier_beats_recommended_roles_and_tie_breaks_per_seat(self):
        low = _cand("p1", "m-low", "fam-a", tier="tier_s1", cost=0.1)
        high = _cand("p2", "m-high", "fam-b", tier="tier_s1", cost=0.8, recommended_roles=("plan_review",))
        sup = _cand("p3", "m-sup", "fam-c", tier="tier_s1", cost=0.0)
        res = cda.allocate_diverse_topology(
            [high, low, sup],
            exec_roles=(),
            audit_roles=("REVIEW-1", "SUP-1"),
            audit_role_requirements={"REVIEW-1": {"audit_purpose": "plan_review"}},
            cost_balance_mode="free_first_weighted",
        )
        self.assertEqual(res["audit_assignments"]["REVIEW-1"]["exact_model_id"], "m-low")
        eq_a = _cand("p1", "m-plain", "fam-a", tier="tier_s1", cost=0.5)
        eq_b = _cand("p2", "m-rec", "fam-b", tier="tier_s1", cost=0.5, recommended_roles=("plan_review",))
        tie = cda.allocate_diverse_topology(
            [eq_a, eq_b, sup],
            exec_roles=(),
            audit_roles=("REVIEW-1", "SUP-1"),
            audit_role_requirements={"REVIEW-1": {"audit_purpose": "plan_review"}},
            cost_balance_mode="free_first_weighted",
        )
        self.assertEqual(tie["audit_assignments"]["REVIEW-1"]["exact_model_id"], "m-rec")


class Wp3R1RegressionTests(unittest.TestCase):
    def test_b01_build_audit_wave_orchestrator_returns_real_orchestrator(self):
        from synodx.orchestration.dispatch.business_dag_orchestrator import BusinessDagOrchestrator
        orch = cli_commands._build_audit_wave_orchestrator(Path.cwd())
        self.assertIsInstance(orch, BusinessDagOrchestrator)

    def test_b03_audit_can_failover_requires_transient_and_qualified_stop(self):
        self.assertFalse(dc._audit_can_failover({}, 1, {"qualified_stop_proven": True, "error_code": "authentication_failed"}, "auto", {}))
        self.assertFalse(dc._audit_can_failover({}, 1, {"qualified_stop_proven": True, "error_code": "ValueError"}, "auto", {}))
        self.assertFalse(dc._audit_can_failover({}, 1, {"qualified_stop_proven": False, "error_code": "rate_limited"}, "auto", {}))
        self.assertFalse(dc._audit_can_failover({}, 1, {"error_code": "rate_limited"}, "auto", {}))
        self.assertTrue(dc._audit_can_failover(
            {},
            1,
            {"qualified_stop_proven": True, "error_code": "rate_limited"},
            "auto",
            {},
        ))

    def test_b04_sup_b01_explicit_degraded_review_rejected_without_shortage_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "_home"
            fake_home.mkdir()
            script = root / "auditor.py"
            script.write_text(
                'import sys\nsys.stdin.buffer.read()\nprint("VERDICT: PASS")\n',
                encoding="utf-8",
            )
            models = [{
                "pool": "pool-s", "model_id": "m-s", "runtime": "pool-s",
                "origin_family": "fam-a", "capability_tier": "tier_s",
                "model_source": "official",
            }]
            executors = [{
                "pool": "pool-s", "model_id": "m-s", "modes": ["ask"],
                "declared_readonly": True, "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }]
            _setup_single_seat_env(
                root, models, executors,
                project_extra={
                    "audit_quorum_shortage_strategy": "advisory_plus_2r1s_degraded",
                    "advisory_seats_enabled": True,
                    "advisory_seat_count": 1,
                    "degraded_audit_fallback_tiers": ["tier_s"],
                },
            )
            task = root / "task.txt"
            task.write_text("Audit task.\n", encoding="utf-8")
            code, out, err = _run_dispatch(
                (
                    "--task-file", str(task), "--project-root", str(root),
                    "--quota-evidence", str(root / "quota.json"),
                    "--audit-exec-seat", "REVIEW-1",
                    "--audit-seat-pool", "pool-s", "--audit-seat-model", "m-s",
                    "--author-family", "fam-author",
                    "--raw-output", str(root / "raw.txt"),
                    "--wp-audit-receipt", str(root / "wp.json"),
                    "--wp-id", "WP-1", "--slice-id", "s1",
                    "--code-anchor", "a" * 40,
                    "--receipt", str(root / "disp.json"), "--now-ts", "12345",
                ),
                fake_home,
            )
            self.assertNotEqual(code, 0, out + err)
            self.assertIn("audit_seat_tier_not_s1", out + err)

    def test_b06_deleted_binary_file_returns_unsupported_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
            _git(root, "add", "bin.dat")
            _git(root, "commit", "-m", "add bin")
            base = _git(root, "rev-parse", "HEAD")
            _git(root, "rm", "bin.dat")
            _git(root, "commit", "-m", "rm bin")
            head = _git(root, "rev-parse", "HEAD")
            res = dp.build_packaged_repo_context(root, code_anchor=head, base_commit=base)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("unsupported_object"))
            self.assertEqual(res.get("reason"), "packaged_context_unsupported_object")

    def test_b08_evaluate_executor_prompt_budget_omitted_max_attachment_uses_inline(self):
        res = dp.evaluate_executor_prompt_budget(
            {"max_input_bytes": 100},
            "x" * 200,
            None,
        )
        self.assertFalse(res["fits"])
        self.assertEqual(res["delivery_channel"], "inline_prompt")

    def test_b09_resolve_material_bytes_rejects_lf_to_crlf_rewritten_bytes(self):
        raw = b"line1\nline2\n"
        crlf = b"line1\r\nline2\r\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "m.txt").write_bytes(raw)
            _git(root, "add", "m.txt")
            _git(root, "commit", "-m", "add m")
            commit = _git(root, "rev-parse", "HEAD")
            out_ok = gate._resolve_material_bytes(
                root,
                commit,
                {"kind": "repo_blob", "path": "m.txt", "code_anchor": commit, "sha256": _sha(raw), "bytes": len(raw)},
            )
            self.assertEqual(out_ok, raw)
            out_crlf = gate._resolve_material_bytes(
                root,
                commit,
                {"kind": "repo_blob", "path": "m.txt", "code_anchor": commit, "sha256": _sha(crlf), "bytes": len(crlf)},
            )
            self.assertIsNone(out_crlf)

    def test_b10_collect_wp_taints_extracts_all_family_sources(self):
        receipt = {
            "work_package": "WP-1",
            "effective_tainted_families": ["fam-eff"],
            "cumulative_exec_families": ["fam-cum"],
            "author_families": ["fam-auth"],
        }
        taints = gate._receipt_tainted(receipt)
        self.assertEqual(taints, {"fam-eff", "fam-cum", "fam-auth"})


class Wp1R2RegressionTests(unittest.TestCase):
    def test_acr_wp1_r2_b01_null_or_non_mapping_capability_boundary_rejected(self):
        for bad_cb in (None, "bad", 123, ["x"]):
            entry = {
                "pool": "p1",
                "model_id": "m1",
                "modes": ["ask", "work"],
                "capability_boundary": {
                    "excluded_roles": ["SUP-1"],
                    "max_input_bytes": 4096,
                },
                "mode_overrides": {
                    "ask": {
                        "declared_readonly": True,
                        "capability_boundary": bad_cb,
                    },
                },
            }
            with self.assertRaises(dep.DispatchProfileError):
                dep.resolve_entry_for_mode(entry, "ask")
            with self.assertRaises(dep.DispatchProfileError):
                dep.match_executor_profile([entry], "p1", "m1", mode="ask")

    def test_acr_wp1_r2_b01_base_top_level_and_cb_conflict_rejected_even_with_override(self):
        entry = {
            "pool": "p1",
            "model_id": "m1",
            "modes": ["ask", "work"],
            "max_input_bytes": 2048,
            "capability_boundary": {
                "max_input_bytes": 4096,
                "excluded_roles": ["SUP-1"],
            },
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "max_input_bytes": 8192,
                },
            },
        }
        with self.assertRaises(dep.DispatchProfileError):
            dep.resolve_entry_for_mode(entry, "work")
        with self.assertRaises(dep.DispatchProfileError):
            dep.resolve_entry_for_mode(entry, "ask")
        with self.assertRaises(dep.DispatchProfileError):
            dep.match_executor_profile([entry], "p1", "m1", mode="ask")


class Wp2R2RegressionTests(unittest.TestCase):
    def test_acr_alloc_r1_b02_occupancy_and_config_changed_missing_probe_p1(self):
        models = [
            _cand("p", "m1", "fam-a", tier="tier_s1"),
            _cand("p", "m2", "fam-a", tier="tier_s1"),
            _cand("p2", "m3", "fam-b", tier="tier_s1"),
        ]
        executors = [
            {"pool": pool, "model_id": model, "modes": ["ask"], "declared_readonly": True}
            for pool, model in (("p", "m1"), ("p", "m2"), ("p2", "m3"))
        ]
        for state in ("missing", "config_changed"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                record_evidence(
                    root, pool="p", model="m1",
                    evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=5000,
                )
                record_evidence(
                    root, pool="p2", model="m3",
                    evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=5000,
                )
                if state == "config_changed":
                    record_evidence(
                        root, pool="p", model="m2",
                        evidence_tier="verified_readonly_invocation", now_ts=1000, ttl_seconds=5000,
                        executor_fingerprint="stale-fingerprint",
                    )
                probed = []

                def _spy(planned, **kwargs):
                    for item in planned:
                        probed.append((item["pool"], item["model"]))
                    return []

                token = ds.AUDIT_OCCUPANCY.set((("p:m1",), {"p": 1}))
                try:
                    ds.select_seats(
                        root,
                        models=models,
                        executors=executors,
                        exec_roles=(),
                        audit_roles=("REVIEW-1", "SUP-1"),
                        author_families=("fam-exec",),
                        advisory_seats_enabled=True,
                        advisory_seat_count=1,
                        ondemand_probe=True,
                        prober=_spy,
                        selection_policy={},
                        now_ts=1000,
                    )
                finally:
                    ds.AUDIT_OCCUPANCY.reset(token)
                self.assertIn(("p", "m2"), probed)
                self.assertNotIn(("p", "m1"), probed)

    def test_acr_alloc_r2_b01_ambiguous_role_model_binding_rejected_across_catalog(self):
        c_avail = _cand("p", "m1", "fam-a", tier="tier_s1")
        c_conflict = _cand("q", "p:m1", "fam-b", tier="tier_s1")
        c_conflict["available"] = False
        c_rev = _cand("r", "m2", "fam-c", tier="tier_s1")
        selected = cda.select_advisory_seats(
            [c_avail, c_rev],
            exclude_profiles=frozenset(),
            count=1,
            role_model_bindings={"ADVISORY-1": "p:m1"},
            catalog_candidates=[c_avail, c_conflict, c_rev],
        )
        self.assertEqual(selected, [])
        c_sup = _cand("s", "m3", "fam-d", tier="tier_s1")
        with self.assertRaises(cda.AllocationHoldError):
            cda.allocate_diverse_topology(
                [c_avail, c_conflict, c_rev, c_sup],
                exec_roles=(),
                audit_roles=("REVIEW-1", "SUP-1", "REVIEW-2"),
                prior_tainted_families=frozenset({"fam-a"}),
                advisory_seats_enabled=True,
                advisory_seat_count=1,
                audit_quorum_shortage_strategy="advisory_plus_1r1s",
                role_model_bindings={"ADVISORY-1": "p:m1"},
            )


class Wp3R2RegressionTests(unittest.TestCase):
    def test_b01_audit_wave_cli_exit_codes_0_1_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            author_receipt = _write_author_receipt(
                root, "author-receipt.json",
                role="EXEC-E1", pool="p-exec", model="m-exec", family="fam-exec",
            )
            binding = {
                "receipt_sha256": _sha(author_receipt.read_bytes()),
                "prompt_sha256": "a" * 64,
                "code_anchor": "b" * 40,
            }
            spec = root / "spec.json"
            spec.write_text(json.dumps({
                "schema": "audit-wave-spec/1",
                "project_root": str(root),
                "packages": {"WP-1": {
                    "authors": [str(author_receipt)],
                    "author_bindings": [binding],
                    "requests": {"REVIEW-1": {
                        "wp_id": "WP-1",
                        "slice_id": "s1",
                        "code_anchor": "b" * 40,
                        "policy": str(root / "policy.json"),
                        "task_file": str(spec),
                        "inline_file": str(spec),
                        "raw_output": str(root / "raw.txt"),
                        "receipt": str(root / "disp.json"),
                        "wp_audit_receipt": str(root / "wp.json"),
                    }},
                }},
            }), encoding="utf-8")
            argv = ["audit-wave", "--project-root", str(root), "--spec", str(spec)]
            with mock.patch.object(cli_commands, "_build_audit_wave_orchestrator") as m_orch, \
                 mock.patch.object(cli_commands, "run_audit_wave") as m_run:
                m_run.return_value = {
                    "status": "completed",
                    "packages": {"WP-1": {"status": "completed"}},
                    "deferred": {},
                }
                self.assertEqual(cli.main(argv), 0)
                m_run.return_value = {
                    "status": "deferred",
                    "packages": {"WP-1": {"status": "deferred"}},
                    "deferred": {"WP-1": "no_eligible_seat"},
                }
                self.assertEqual(cli.main(argv), 1)
                spec.write_text(json.dumps({
                    "schema": "audit-wave-spec/1", "packages": {},
                }), encoding="utf-8")
                self.assertEqual(cli.main(argv), 2)
                self.assertEqual(m_run.call_count, 2)
                self.assertTrue(m_orch.called)

    def test_b02_sup_r2_b02_atomic_artifacts_and_failover_no_file_exists_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "project"
            proj.mkdir()
            raw_out = proj / "raw.txt"
            receipt_out = proj / "disp.json"
            wp_out = proj / "wp.json"
            raw_out.write_text("attempt-1", encoding="utf-8")
            req = argparse.Namespace(
                raw_output=str(raw_out),
                receipt=str(receipt_out),
                wp_audit_receipt=str(wp_out),
            )
            final, staging = daw._staging_paths_for_attempt(req, 1)
            try:
                self.assertNotEqual(staging["raw_output"].parent, proj)
                self.assertNotIn(proj, staging["raw_output"].parents)
                staging["raw_output"].write_text("attempt-2-winner", encoding="utf-8")
                _write_json(staging["receipt"], {"schema": "dispatch-receipt/1", "output": {"file": str(staging["raw_output"])}})
                _write_json(staging["wp_audit_receipt"], {"work_package": "WP-1", "attempt": 2})
                failover_records = [{"attempt": 0, "error_code": "executor_idle_timeout"}]
                daw._publish_terminal_seat_artifacts(
                    {"_staging_paths": staging, "_final_paths": final},
                    failover_records=failover_records,
                )
            finally:
                daw._cleanup_staging_paths(staging, final)
            self.assertEqual(raw_out.read_text(encoding="utf-8"), "attempt-2-winner")
            rec = json.loads(receipt_out.read_text(encoding="utf-8"))
            self.assertEqual(rec["output"]["file"], str(raw_out))
            self.assertEqual(rec["failover_attempts"], failover_records)
            self.assertEqual(json.loads(wp_out.read_text(encoding="utf-8"))["attempt"], 2)
            self.assertFalse(staging["raw_output"].parent.exists())

    def test_b03_executor_idle_timeout_with_qualified_stop_allows_failover(self):
        self.assertTrue(dc._audit_can_failover(
            {},
            1,
            {"qualified_stop_proven": True, "error_code": "executor_idle_timeout"},
            "auto",
            {},
        ))
        self.assertFalse(dc._audit_can_failover(
            {},
            1,
            {"qualified_stop_proven": False, "error_code": "executor_idle_timeout"},
            "auto",
            {},
        ))

    def test_b04_comma_write_set_and_dot_prefixed_paths_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_git_repo(root)
            (root / ".trellis").mkdir()
            (root / ".trellis" / "spec.md").write_text("spec\n", encoding="utf-8")
            (root / "a.py").write_text("a = 1\n", encoding="utf-8")
            (root / "b.py").write_text("b = 2\n", encoding="utf-8")
            _git(root, "add", ".trellis/spec.md", "a.py", "b.py")
            _git(root, "commit", "-m", "add files")
            head = _git(root, "rev-parse", "HEAD")
            parsed_ws = dc._parse_cli_write_set(argparse.Namespace(write_set=["a.py,b.py", ".trellis/spec.md"]))
            self.assertEqual(parsed_ws, [".trellis/spec.md", "a.py", "b.py"])
            res = dp.build_packaged_repo_context(
                root,
                code_anchor=head,
                base_commit=base,
                write_set=parsed_ws,
            )
            self.assertTrue(res["ok"], res)
            paths = {item["path"] for item in res.get("materials", [])}
            self.assertTrue({"a.py", "b.py", ".trellis/spec.md"}.issubset(paths), paths)

    def test_b05_blob_is_text_and_packaged_context_multibyte_utf8_at_65536_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            # 65535 ASCII bytes + 3-byte Chinese char '中' -> straddles 65536 boundary
            content = ("a" * 65535) + "中" + ("b" * 100)
            (root / "big_utf8.txt").write_text(content, encoding="utf-8")
            _git(root, "add", "big_utf8.txt")
            _git(root, "commit", "-m", "add big utf8")
            base = _git(root, "rev-parse", "HEAD")
            (root / "big_utf8.txt").write_text(content + "\n", encoding="utf-8")
            _git(root, "add", "big_utf8.txt")
            _git(root, "commit", "-m", "modify big utf8")
            head = _git(root, "rev-parse", "HEAD")
            sha = _git(root, "rev-parse", f"{base}:big_utf8.txt")
            self.assertTrue(dp._blob_is_text(root, sha))
            res = dp.build_packaged_repo_context(
                root, code_anchor=head, base_commit=base, max_bytes=300000,
            )
            self.assertTrue(res["ok"], res)

    def test_b06_author_receipt_unknown_execution_family_rejected(self):
        payload = {
            "schema": "dispatch-receipt/1",
            "dispatch_id": "disp-1",
            "status": "dispatched",
            "execution": {"exit_code": 0, "semantic_state": "ok"},
            "trellis_package": {"wp_id": "WP-1"},
            "seats": {"execution": [{"role": "EXEC-E1", "pool": "p1", "model": "m1", "profile_id": "p1:m1", "family": "unknown"}]},
        }
        ok, reason = daw._validate_author_receipt_payload(payload, "auth.json", "WP-1")
        self.assertFalse(ok)
        self.assertIn("author_receipt_missing_family", reason)
        self.assertNotIn("author_receipt_invalid_schema", reason)
        payload["seats"]["execution"][0]["family"] = "fam-a"
        ok2, reason2 = daw._validate_author_receipt_payload(payload, "auth.json", "WP-1")
        self.assertTrue(ok2, reason2)
        self.assertEqual(reason2, "")

    def test_b07_shortage_v2_allows_tier2_same_family_advisory_when_s1_none(self):
        c_rev = _cand("p2", "m2", "fam-b", tier="tier_s1", tool_access="readonly_repo")
        c_adv_t2 = _cand("p3", "m3", "fam-b", tier="tier_s1", tool_access="readonly_repo")
        c_s1_same_none = _cand("p1", "m1", "fam-a", tier="tier_s1", tool_access="none")
        for c in (c_rev, c_adv_t2, c_s1_same_none):
            c["available"] = True
            c["pool_enabled"] = True
            c["evidence_tier"] = "verified_readonly_invocation"
            c["expires_at"] = 999999
        scope_info = {
            "snapshot": {
                "schema_version": 2,
                "audit_role_requirements": {"ADVISORY-1": {"required_tool_access": "readonly_repo"}},
                "candidates": [c_rev, c_adv_t2, c_s1_same_none],
            },
            "tainted": ["fam-a"],
            "ref_ts": 1000,
        }
        audit_records = [{"seat": {"role": "REVIEW-1", "family": "fam-b", "tier": "tier_s1", "profile_id": "p2:m2"}}]
        advisory_records = [{
            "valid": True,
            "advisory_only": True,
            "voting_weight": 0,
            "verdict": "CLEAR",
            "seat": {
                "role": "ADVISORY-1",
                "family": "fam-b",
                "tier": "tier_s1",
                "profile_id": "p3:m3",
                "advisory_only": True,
                "voting_weight": 0,
            },
        }]
        self.assertEqual(len(gate._shortage_eligible_advisory_records(advisory_records)), 1)
        self.assertTrue(gate._shortage_v2_selected_seats_ok(
            scope_info, audit_records, advisory_records, {"tier_s1"},
        ))
        c_s1_same_ro = _cand("p1", "m1", "fam-a", tier="tier_s1", tool_access="readonly_repo")
        c_s1_same_ro["available"] = True
        c_s1_same_ro["pool_enabled"] = True
        c_s1_same_ro["evidence_tier"] = "verified_readonly_invocation"
        c_s1_same_ro["expires_at"] = 999999
        scope_info["snapshot"]["candidates"] = [c_rev, c_adv_t2, c_s1_same_ro]
        self.assertFalse(gate._shortage_v2_selected_seats_ok(
            scope_info, audit_records, advisory_records, {"tier_s1"},
        ))

    def test_b08_wave_advisory_seat_keeps_any_tool_access(self):
        args = argparse.Namespace(
            audit_exec_seat="ADVISORY-1",
            require_readonly_repo=True,
            advisory_seat_tool_access="any",
            sri=False,
            audit_purpose="general",
            _wave_scheduled_seat=True,
        )
        req = dc._audit_seat_requirement(
            args,
            {"audit_capability_policy": {"advisory_seat_tool_access": "any"}},
            {"role": "ADVISORY-1"},
        )
        self.assertEqual(req.get("required_tool_access"), "any")
        self.assertEqual(req.get("effective_source"), "advisory_cli_ro_decoupled")

    def test_b09_sup_r2_b01_wave_reads_execution_receipt_and_failover_policy(self):
        args = argparse.Namespace(task_file="task.md")
        fields = {"role": "REVIEW-1", "pool": "p1", "model": "m1", "tier": "tier_s1"}
        telemetry = {"family": "fam-b", "token_usage": None, "cost_estimate": None}
        outcome_map = {"error_code": "executor_idle_timeout", "qualified_stop_proven": True}
        receipt = dc._audit_readonly_gate_receipt(
            args, fields, telemetry, "a" * 64, 1,
            "readonly_violation", "audit_workspace_mutated",
            outcome_map=outcome_map, profile={"backend_pool_id": "p1", "model_id": "m1"},
            prompt_info=None, materials=None, renewal=None, invalidation=None, ttl_block=None,
        )
        self.assertEqual(receipt["status"], "readonly_violation")
        self.assertEqual(receipt["execution"]["error_code"], "audit_workspace_mutated")
        self.assertEqual(receipt["execution"]["executor_error_code"], "executor_idle_timeout")
        outcome = {
            "status": receipt["status"],
            "error_code": receipt["execution"]["error_code"],
            "executor_error_code": receipt["execution"].get("executor_error_code"),
            "qualified_stop_proven": True,
        }
        policy = {"audit_auto_failover_enabled": True, "audit_max_failover_attempts": 2}
        self.assertFalse(dc._audit_can_failover({}, 1, outcome, "auto", policy))
        self.assertFalse(daw._is_transient_failover_outcome(outcome))
        for non_transient in ("observed_model_mismatch", "cancelled"):
            bad = {"error_code": non_transient, "qualified_stop_proven": True}
            self.assertFalse(dc._audit_can_failover({}, 1, bad, "auto", policy))
            self.assertFalse(daw._is_transient_failover_outcome(bad))

    def test_b10_cli_sibling_output_existing_file_not_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "README.md"
            existing.write_text("hello\n", encoding="utf-8")
            args = argparse.Namespace(
                sibling_output=[str(existing)],
                sibling_outputs=None,
                _sibling_outputs=None,
                _wave_verified_sibling_outputs=None,
                raw_output=None,
                wp_audit_receipt=None,
                receipt=None,
            )
            excluded = dc._audit_exclude_rel_paths(args, root)
            self.assertNotIn("README.md", excluded)

    def test_acr_int_r3_b04_formal_seat_readonly_floor_preserves_explicit_packaged_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_git_repo(root)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "add app")
            head = _git(root, "rev-parse", "HEAD")
            effective = {
                "selection_policy": {
                    "audit_capability_policy": {
                        "formal_seat_tool_access": "readonly_repo",
                        "packaged_context_max_bytes": 65536,
                        "packaged_context_max_files": 20,
                    }
                }
            }
            seat_req_in = {
                "required_tool_access": "readonly_repo",
                "effective_context_mode": "packaged_repo",
            }
            args = argparse.Namespace(
                audit_exec_seat="REVIEW-1",
                require_readonly_repo=False,
                context_mode="packaged_repo",
                base_commit=base,
                write_set=["app.py"],
                sri=False,
                audit_purpose="general",
                _wave_scheduled_seat=True,
                seat_requirement=seat_req_in,
            )
            req = dc._audit_seat_requirement(args, effective, {"role": "REVIEW-1"})
            self.assertEqual(req.get("required_tool_access"), "readonly_repo")
            self.assertEqual(req.get("effective_context_mode"), "packaged_repo")
            prompt, materials, summary, err, overflow, unsup = dc._prepare_audit_prompt(
                root,
                args,
                {"code_anchor": head},
                req,
                {"max_prompt_bytes": 131072, "supports_attachments": True},
                effective,
                "Review app.py",
                [],
            )
            self.assertIsNone(err)
            self.assertFalse(overflow)
            self.assertFalse(unsup)
            self.assertTrue(prompt)
            self.assertIsNotNone(summary)
            kinds = {m.get("kind") for m in materials}
            self.assertTrue(bool(kinds & {"anchored_diff", "repo_blob"}), kinds)

    def test_acr_r3_refresh_stale_single_target_only(self):
        scan = {
            "models": [
                {"pool": "p1", "model_id": "m1", "origin_family": "fam-a", "capability_tier": "tier_s1"},
                {"pool": "p1", "model_id": "m2", "origin_family": "fam-a", "capability_tier": "tier_s1"},
            ]
        }
        profile = {"pool": "p1", "model_id": "m1"}
        valid = {("p1", "m1", "verified_readonly_invocation"): {"executor_fingerprint": "old-fp-mismatch"}}
        config_view = {
            "effective": {"audit_capability_policy": {"audit_lazy_reprobe_on_config_changed": False}},
            "selection_policy": {},
        }
        fields = {"pool": "p1", "model": "m1", "role": "REVIEW-1"}
        seat_req = {
            "required_tool_access": "readonly_repo",
            "require_sensitive_read_isolation": False,
            "audit_purpose": "general",
        }
        with mock.patch.object(dc, "_scan_project", return_value=scan), \
             mock.patch.object(dc, "_load_executors", return_value=[]), \
             mock.patch.object(dc, "select_seats") as mock_select, \
             mock.patch.object(dc, "read_valid_evidence", return_value=valid):
            args_no_refresh = argparse.Namespace(refresh_stale=False)
            res_no_refresh = dc._audit_maybe_lazy_reprobe(
                Path("."), args_no_refresh, config_view, fields, seat_req, 1000, valid, profile,
            )
            self.assertEqual(mock_select.call_count, 0)
            self.assertEqual(res_no_refresh, valid)

            args_refresh = argparse.Namespace(refresh_stale=True)
            dc._audit_maybe_lazy_reprobe(
                Path("."), args_refresh, config_view, fields, seat_req, 1000, valid, profile,
            )
            self.assertEqual(mock_select.call_count, 1)
            kwargs = mock_select.call_args.kwargs
            self.assertIn("p1:m2", kwargs["exclude_profiles"])
            self.assertNotIn("p1:m1", kwargs["exclude_profiles"])
            self.assertEqual(kwargs["restrict_pools"], frozenset({"p1"}))

    def test_acr_r3_gitlink_160000_rejected_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_git_repo(root)
            _git(root, "update-index", "--add", "--cacheinfo", f"160000,{base},submod")
            _git(root, "commit", "-m", "add gitlink")
            head = _git(root, "rev-parse", "HEAD")
            res = dp.build_packaged_repo_context(
                root,
                code_anchor=head,
                base_commit=base,
                write_set=["submod"],
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("unsupported_object"))

    def test_acr_r3_dirty_worktree_packaged_context_reproducible_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_git_repo(root)
            (root / "mod.py").write_text("v = 1\n", encoding="utf-8")
            _git(root, "add", "mod.py")
            _git(root, "commit", "-m", "add mod")
            head = _git(root, "rev-parse", "HEAD")
            clean = dp.build_packaged_repo_context(
                root, code_anchor=head, base_commit=base, write_set=["mod.py"],
            )
            self.assertTrue(clean["ok"], clean)
            (root / "mod.py").write_text("v = 999\n", encoding="utf-8")
            (root / "untracked.txt").write_text("noise\n", encoding="utf-8")
            dirty = dp.build_packaged_repo_context(
                root, code_anchor=head, base_commit=base, write_set=["mod.py"],
            )
            self.assertTrue(dirty["ok"], dirty)
            self.assertEqual(clean["materials"], dirty["materials"])
            self.assertEqual(clean["blocks"], dirty["blocks"])

    def test_acr_r3_mixed_wave_request_order_invariant(self):
        effective = {"audit_capability_policy": {"formal_seat_tool_access": "any"}}
        req_r1 = argparse.Namespace(
            audit_purpose="diff_review",
            context_mode="packaged_repo",
            require_readonly_repo=False,
            require_sensitive_read_isolation=False,
        )
        req_s1 = argparse.Namespace(
            audit_purpose="repo_audit",
            context_mode="auto",
            require_readonly_repo=True,
            require_sensitive_read_isolation=False,
        )
        out_a = daw._build_role_requirements({"REVIEW-1": req_r1, "SUP-1": req_s1}, effective)
        out_b = daw._build_role_requirements({"SUP-1": req_s1, "REVIEW-1": req_r1}, effective)
        self.assertEqual(out_a, out_b)
        self.assertEqual(out_a["REVIEW-1"]["effective_context_mode"], "packaged_repo")
        self.assertEqual(out_a["REVIEW-1"]["required_tool_access"], "any")
        self.assertEqual(out_a["SUP-1"]["effective_context_mode"], "readonly_repo")
        self.assertEqual(out_a["SUP-1"]["required_tool_access"], "readonly_repo")


if __name__ == "__main__":
    unittest.main()
