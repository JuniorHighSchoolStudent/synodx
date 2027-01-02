"""Slice TB-2A tests: CLI --wave-manifest, wave lease quarantine, frozen overlay & strict harvest."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli.cli_dispatch_parser import _validate_execution_claim_args, register_dispatch_subcommand
from synodx.interfaces.cli.dispatch_wave_manifest import (
    WAVE_DISPATCH_DRY_RUN_SCHEMA,
    WAVE_DISPATCH_MANIFEST_SCHEMA,
    run_wave_manifest_dispatch,
    validate_wave_dispatch_manifest,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WaveWpStopUnprovenError,
    integrate_parallel_worktree_wave,
    is_active_scheduler_lease_covering,
    release_isolated_scheduler_lease,
    validate_wave_work_packages,
)
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    reap_dead_scheduler_leases,
    scheduler_write_claim_scope,
)
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _init_repo(tc: unittest.TestCase, repo: Path, *, mode: str = "active", extra_cfg: dict | None = None) -> str:
    bind_testcase_owner_key(tc, repo)
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "tb2a@example.com")
    _git(repo, "config", "user.name", "TB2A Test")
    for rel, text in (("src/a.py", "A = 1\n"), ("src/b.py", "B = 1\n"), ("src/shared_dep.py", "DEP = 1\n")):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    if mode == "active":
        write_active_test_config(repo, {"project_id": repo.name, **(extra_cfg or {})})
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _valid_verification(sandbox: Path, verify_cmd: str) -> dict:
    head = _git(sandbox, "rev-parse", "HEAD").stdout.strip()
    now = int(time.time())
    return {
        "status": "passed", "exit_code": 0,
        "verify_cmd_sha256": hashlib.sha256(verify_cmd.encode("utf-8")).hexdigest(),
        "worktree_root": str(sandbox.resolve()),
        "started_at": now, "finished_at": now, "git_commit": head,
    }


def _manifest_args(repo: Path, manifest_path: Path, **extra):
    import argparse
    p = argparse.ArgumentParser()
    sub = p.add_subparsers()
    register_dispatch_subcommand(sub)
    argv = ["dispatch", "--project-root", str(repo), "--wave-manifest", str(manifest_path)]
    if extra.get("dry_run"):
        argv.append("--wave-dry-run")
    if extra.get("max_workers") is not None:
        argv += ["--wave-max-workers", str(extra["max_workers"])]
    if extra.get("receipt") is not None:
        argv += ["--receipt", str(extra["receipt"])]
    return p.parse_args(argv)


class WaveDispatchCliTests(unittest.TestCase):
    def test_schema_confinement_flag_conflicts_and_mkdtemp_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(self, repo)
            outside = Path(tmp) / "outside.md"
            outside.write_text("outside\n", encoding="utf-8")
            bad_utf8 = repo / "bad.md"
            bad_utf8.write_bytes(b"\xff\xfe\x00")
            # JSON-object declared_write_set rejected!
            with self.assertRaises(DispatchProfileError):
                validate_wave_work_packages([{"wp_id": "WP-1", "declared_write_set": {"src/a.py": 1}, "runner": lambda *_: None}])
            # Missing verify_cmd, out-of-root task_file, non-UTF-8 task_file, raw CoT rejected!
            for bad_wp in (
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "task_markdown": "do a"},
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "task_file": str(outside), "verify_cmd": "pytest"},
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "task_file": "bad.md", "verify_cmd": "pytest"},
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "task_markdown": "<think>cot</think>", "verify_cmd": "pytest"},
            ):
                with self.assertRaises((DispatchProfileError, ValueError)):
                    validate_wave_dispatch_manifest(repo, {"schema": WAVE_DISPATCH_MANIFEST_SCHEMA, "work_packages": [bad_wp]})
            # --wave-dry-run with --receipt rejected!
            mpath = repo / "wave.json"
            mpath.write_text("{}", encoding="utf-8")
            args = _manifest_args(repo, mpath, dry_run=True, receipt=repo / "out.json")
            with self.assertRaisesRegex(ValueError, "conflicting_wave_dry_run_output_flags"):
                _validate_execution_claim_args(args)
            # Unsafe wp_id + mkdtemp OSError returns structured failure without crashing wave!
            with mock.patch("synodx.orchestration.dispatch.wave_worktree_integrator.tempfile.mkdtemp", side_effect=OSError("disk full")):
                res = integrate_parallel_worktree_wave(repo, [
                    {"wp_id": "../bad:id", "declared_write_set": ["src/a.py"], "runner": lambda *_: None},
                ])
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ephemeral_worktree_create_failed")

    def test_dry_run_parity_and_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo, mode="active")
            mpath = repo / "wave.json"
            mpath.write_text(json.dumps({
                "schema": WAVE_DISPATCH_MANIFEST_SCHEMA,
                "work_packages": [
                    {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verify_cmd": "python -m unittest"},
                    {"wp_id": "WP-B", "declared_write_set": ["src/b.py"], "task_markdown": "edit b", "verify_cmd": "python -m unittest"},
                ],
            }), encoding="utf-8")
            before_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
            res, code = run_wave_manifest_dispatch(_manifest_args(repo, mpath, dry_run=True))
            after_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
            self.assertEqual((code, res["schema"], res["ok"], res["dry_run"]), (0, WAVE_DISPATCH_DRY_RUN_SCHEMA, True, True))
            self.assertEqual(before_files, after_files)
            self.assertIn("executor_quota_and_liveness", res["unchecked_runtime_gates"])
            # require_plan_review enabled without approval receipt fails dry-run!
            write_active_test_config(repo, {"project_id": repo.name, "require_plan_review": True})
            res2, code2 = run_wave_manifest_dispatch(_manifest_args(repo, mpath, dry_run=True))
            self.assertEqual((code2, res2["ok"], res2["status"]), (1, False, "hold"))

    def test_wave_lease_concurrency_durable_quarantine_and_unstarted_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            fast_done, allow_slow = threading.Event(), threading.Event()
            third_party_conflict: dict[str, object] = {}

            def run_fast(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")
                fast_done.set()

            def run_slow(sb: Path, _wp: str, _ws: list[str]) -> None:
                fast_done.wait(timeout=10)
                with scheduler_write_claim_scope(repo, ["src/a.py"]) as conf:
                    third_party_conflict["during_wave"] = conf
                allow_slow.wait(timeout=10)
                (sb / "src/b.py").write_text("B = 2\n", encoding="utf-8", newline="\n")

            allow_slow.set()
            res = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-FAST", "declared_write_set": ["src/a.py"], "runner": run_fast},
                {"wp_id": "WP-SLOW", "declared_write_set": ["src/b.py"], "runner": run_slow},
            ], max_workers=2, lease_observer=lambda lid: self.assertTrue(is_active_scheduler_lease_covering(repo, lid, ["src/a.py"])))
            self.assertTrue(res["ok"])
            self.assertIsNotNone(third_party_conflict.get("during_wave"))

            # Unproven stop -> worktree_isolated survives reap_dead_scheduler_leases until explicit release!
            def run_unproven(_sb: Path, _wp: str, _ws: list[str]) -> None:
                raise WaveWpStopUnprovenError("wave_wp_stop_unproven")

            iso = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-ISO", "declared_write_set": ["src/a.py"], "runner": run_unproven},
            ])
            self.assertEqual((iso["ok"], iso["status"], iso["code"]), (False, "worktree_isolated", "wave_wp_stop_unproven"))
            iso_lid = iso["isolated_lease_id"]
            preserved = Path(iso["work_packages"][0]["preserved_sandbox_path"])
            self.assertTrue(preserved.is_dir())
            ledger_p = default_handshake_ledger_path(repo)
            ledger = json.loads(ledger_p.read_text(encoding="utf-8"))
            self.assertFalse(reap_dead_scheduler_leases(ledger_p.parent, ledger))
            with scheduler_write_claim_scope(repo, ["src/a.py"]) as conf2:
                self.assertIsNotNone(conf2)
            with self.assertRaises(DispatchProfileError):
                release_isolated_scheduler_lease(repo, iso_lid, qualified_stop_proven=False)
            release_isolated_scheduler_lease(repo, iso_lid, qualified_stop_proven=True)
            with scheduler_write_claim_scope(repo, ["src/a.py"]) as conf3:
                self.assertIsNone(conf3)

    def test_frozen_dirty_overlay_and_pinned_head_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            (repo / "src/shared_dep.py").write_text("DEP = 'FROZEN'\n", encoding="utf-8", newline="\n")
            seen_deps: dict[str, str] = {}

            def run_wp1(sb: Path, _wp: str, _ws: list[str]) -> None:
                seen_deps["WP-1"] = (sb / "src/shared_dep.py").read_text(encoding="utf-8")
                (sb / "src/a.py").write_text("A = 2\n", encoding="utf-8", newline="\n")
                # Mutate out-of-write-set dirty dependency on host BEFORE WP-2 starts!
                (repo / "src/shared_dep.py").write_text("DEP = 'MUTATED_LATER'\n", encoding="utf-8", newline="\n")

            def run_wp2(sb: Path, _wp: str, _ws: list[str]) -> None:
                seen_deps["WP-2"] = (sb / "src/shared_dep.py").read_text(encoding="utf-8")
                (sb / "src/b.py").write_text("B = 2\n", encoding="utf-8", newline="\n")

            res = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_wp1},
                {"wp_id": "WP-2", "declared_write_set": ["src/b.py"], "runner": run_wp2},
            ], max_workers=1)
            self.assertTrue(res["ok"])
            self.assertEqual(seen_deps["WP-1"], "DEP = 'FROZEN'\n")
            self.assertEqual(seen_deps["WP-2"], "DEP = 'FROZEN'\n")

            # Moving HEAD between WP-1 and WP-2 fails closed at harvest with ephemeral_worktree_head_drifted!
            def run_move_head(sb: Path, _wp: str, _ws: list[str]) -> None:
                (sb / "src/a.py").write_text("A = 3\n", encoding="utf-8", newline="\n")
                (repo / "other.txt").write_text("new commit\n", encoding="utf-8", newline="\n")
                _git(repo, "add", "other.txt")
                _git(repo, "commit", "-m", "move head")

            res_drift = integrate_parallel_worktree_wave(repo, [
                {"wp_id": "WP-1", "declared_write_set": ["src/a.py"], "runner": run_move_head},
                {"wp_id": "WP-2", "declared_write_set": ["src/b.py"], "runner": lambda sb, *_: (sb / "src/b.py").write_text("B = 3\n", encoding="utf-8", newline="\n")},
            ], max_workers=1)
            self.assertFalse(res_drift["ok"])
            self.assertEqual(res_drift["code"], "ephemeral_worktree_head_drifted")
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "A = 2\n")

    def test_cli_live_wave_apply_and_strict_verification_negatives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            mpath = repo / "wave.json"
            mpath.write_text(json.dumps({
                "schema": WAVE_DISPATCH_MANIFEST_SCHEMA,
                "work_packages": [
                    {"wp_id": "WP-A", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verify_cmd": "python -m unittest a"},
                    {"wp_id": "WP-B", "declared_write_set": ["src/b.py"], "task_markdown": "edit b", "verify_cmd": "python -m unittest b"},
                ],
            }), encoding="utf-8")

            def ok_dispatch(wp_args):
                sb = Path(wp_args.work_workspace)
                self.assertFalse(wp_args.ephemeral_worktree)
                self.assertFalse(wp_args.no_record_usage)
                target = "src/a.py" if wp_args.wp_id == "WP-A" else "src/b.py"
                (sb / target).write_text(f"{wp_args.wp_id} = True\n", encoding="utf-8", newline="\n")
                return {
                    "status": "dispatched", "dispatch_id": f"d-{wp_args.wp_id}",
                    "execution": {"exit_code": 0, "semantic_state": "ok", "qualified_stop_proven": True},
                    "verification": _valid_verification(sb, wp_args.verify_cmd),
                }, 0

            res, code = run_wave_manifest_dispatch(_manifest_args(repo, mpath), dispatch_fn=ok_dispatch)
            self.assertEqual((code, res["ok"], res["applied"]), (0, True, True))
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "WP-A = True\n")
            self.assertEqual((repo / "src/b.py").read_text(encoding="utf-8"), "WP-B = True\n")

            # Missing verification or failed verification with code=0 MUST abort entire wave!
            def bad_verify_dispatch(wp_args):
                sb = Path(wp_args.work_workspace)
                target = "src/a.py" if wp_args.wp_id == "WP-A" else "src/b.py"
                (sb / target).write_text("SHOULD_NOT_APPLY = 1\n", encoding="utf-8", newline="\n")
                if wp_args.wp_id == "WP-A":
                    return {"status": "dispatched", "execution": {"exit_code": 0, "semantic_state": "ok", "qualified_stop_proven": True}, "verification": _valid_verification(sb, wp_args.verify_cmd)}, 0
                return {"status": "dispatched", "execution": {"exit_code": 0, "semantic_state": "ok", "qualified_stop_proven": True}, "verification": {"status": "failed", "exit_code": 7}}, 0

            res_bad, code_bad = run_wave_manifest_dispatch(_manifest_args(repo, mpath), dispatch_fn=bad_verify_dispatch)
            self.assertEqual((code_bad, res_bad["ok"], res_bad["applied"]), (1, False, False))
            self.assertEqual(res_bad["code"], "ephemeral_worktree_verification_failed")
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "WP-A = True\n")

    def test_approved_verifiers_config_digest_and_verifier_id_precedence(self) -> None:
        from synodx.interfaces.cli.dispatch_wave_manifest import resolve_wave_wp_verify_cmd
        from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
        from synodx.policy.config.config_field_primitives import normalize_approved_verifiers
        from synodx.policy.config.config_patch_validators import LayeredConfigError
        from synodx.policy.config.layered_config_manager import apply_config_patch, load_effective_config, read_project_layer_config

        base_eff = {
            "pool_gates": {}, "default_pool_enabled": True, "enforce_pool_gates": True,
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "allowed_audit_granularities": ["slice", "work_package"],
            "allow_manual_audit_receipts": False, "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
            "tier_taxonomy_version": 2,
        }
        d0 = compute_effective_governance_policy_digest(base_eff)
        self.assertEqual(d0, compute_effective_governance_policy_digest({**base_eff, "approved_verifiers": {}}))
        d1 = compute_effective_governance_policy_digest({**base_eff, "approved_verifiers": {"unit": "python -m unittest"}})
        d2 = compute_effective_governance_policy_digest({**base_eff, "approved_verifiers": {"unit": "python -m unittest -v"}})
        self.assertNotEqual(d0, d1)
        self.assertNotEqual(d1, d2)
        for bad in ({"bad id": "echo 1"}, {"ok": "echo 1\nrm -rf /"}, {"ok": ""}, "not-a-dict"):
            with self.assertRaises(LayeredConfigError) as err:
                normalize_approved_verifiers(bad)
            self.assertEqual(err.exception.code, "approved_verifiers_invalid")

        reg = {"unit": "python -m unittest a"}
        self.assertEqual(resolve_wave_wp_verify_cmd({"verifier_id": "unit"}, reg, require_approved_verifier=True), ("python -m unittest a", "unit"))
        for item, req_app, exp_code in (
            ({"verify_cmd": "echo 1", "verifier_id": "unit"}, False, "invalid_wave_manifest"),
            ({}, False, "wave_wp_verify_cmd_required"),
            ({"verify_cmd": "echo 1"}, True, "wave_raw_verify_cmd_forbidden"),
            ({"verifier_id": "missing"}, True, "unknown_approved_verifier"),
        ):
            with self.assertRaises(DispatchProfileError) as w_err:
                resolve_wave_wp_verify_cmd(item, reg, require_approved_verifier=req_app)
            self.assertEqual(w_err.exception.code, exp_code)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(self, repo)
            _raw, sha = read_project_layer_config(repo)
            apply_config_patch(repo, {"tier_taxonomy_version": 2, "approved_verifiers": {"unit-a": "python -m unittest a"}}, target_scope="project", expected_sha256=sha)
            self.assertEqual(load_effective_config(repo)["effective"]["approved_verifiers"], {"unit-a": "python -m unittest a"})
            manifest = {
                "schema": WAVE_DISPATCH_MANIFEST_SCHEMA,
                "work_packages": [{"wp_id": "WP-V", "declared_write_set": ["src/a.py"], "task_markdown": "edit a", "verifier_id": "unit-a"}],
            }
            seen_cmds: list[str] = []

            def run_fn(wp_args):
                seen_cmds.append(wp_args.verify_cmd)
                sb = Path(wp_args.work_workspace)
                (sb / "src/a.py").write_text("VERIFIED = True\n", encoding="utf-8", newline="\n")
                return {
                    "status": "dispatched", "dispatch_id": "d-v",
                    "execution": {"exit_code": 0, "semantic_state": "ok", "qualified_stop_proven": True},
                    "verification": _valid_verification(sb, wp_args.verify_cmd),
                }, 0

            res, code = run_wave_manifest_dispatch(_manifest_args(repo, repo / "unused.json"), dispatch_fn=run_fn, manifest_override=manifest, require_approved_verifier=True)
            self.assertEqual((code, res["ok"], res["applied"]), (0, True, True))
            self.assertEqual(seen_cmds, ["python -m unittest a"])
            self.assertEqual((repo / "src/a.py").read_text(encoding="utf-8"), "VERIFIED = True\n")

    def test_compile_feature_stages_expands_order_and_copies(self) -> None:
        from synodx.orchestration.pipeline.stage_policy import compile_feature_stages

        def pkg(wp_id: str, path: str, markdown: str = "do task") -> dict:
            return {
                "wp_id": wp_id,
                "task_markdown": markdown,
                "declared_write_set": [path],
                "verifier_id": "unit-a",
            }

        stages = [
            {"id": "build", "depends_on": ["verify"], "packages": [pkg("WP-B1", "src/b1.py"), pkg("WP-B2", "src/b2.py")]},
            {"id": "verify", "depends_on": ["base"], "packages": [pkg("WP-V1", "tests/v1.py")]},
            {"id": "base", "depends_on": [], "packages": [pkg("WP-A1", "src/a1.py"), pkg("WP-A2", "README.md")]},
        ]
        compiled = compile_feature_stages(stages)
        self.assertEqual([item["wp_id"] for item in compiled], ["WP-B1", "WP-B2", "WP-V1", "WP-A1", "WP-A2"])
        self.assertEqual([item["stage_id"] for item in compiled], ["build", "build", "verify", "base", "base"])
        self.assertEqual(set(compiled[0]), {"wp_id", "task_markdown", "declared_write_set", "verifier_id", "stage_id", "needs"})
        self.assertEqual(compiled[0]["needs"], ["WP-A1", "WP-A2", "WP-V1"])
        self.assertEqual(compiled[2]["needs"], ["WP-A1", "WP-A2"])
        self.assertEqual(compiled[3]["needs"], [])
        self.assertEqual(compiled[0]["needs"], compiled[1]["needs"])
        self.assertIsNot(compiled[0]["needs"], compiled[1]["needs"])
        compiled[0]["declared_write_set"].append("src/mutated.py")
        compiled[0]["needs"].append("WP-MUTATED")
        self.assertEqual(stages[0]["packages"][0]["declared_write_set"], ["src/b1.py"])
        self.assertEqual(compiled[1]["needs"], ["WP-A1", "WP-A2", "WP-V1"])

    def test_compile_feature_stages_rejects_invalid_inputs(self) -> None:
        from synodx.orchestration.pipeline.stage_policy import compile_feature_stages

        def pkg(wp_id: str = "WP-1", path: str = "src/a.py") -> dict:
            return {"wp_id": wp_id, "task_markdown": "do task", "declared_write_set": [path], "verifier_id": "unit-a"}

        def stage(stage_id: str = "s1", depends_on: list | None = None, packages: list | None = None) -> dict:
            return {"id": stage_id, "depends_on": [] if depends_on is None else depends_on, "packages": [pkg()] if packages is None else packages}

        ok = [stage()]
        self.assertEqual(compile_feature_stages(ok)[0]["stage_id"], "s1")
        invalid_cases = [
            {"not": "a list"}, [], "stages", None,
            [stage() | {"extra": 1}], [{"id": "s1", "depends_on": []}],
            [stage(stage_id="")], [stage(stage_id="a b")], [stage(stage_id="_a")],
            [stage(stage_id="a" * 49)], [stage(stage_id="s1"), stage(stage_id="s1")],
            [stage(depends_on="s1")], [stage(depends_on=["s1"])],
            [stage(depends_on=["missing"])], [stage(depends_on=["s1", "s1"])],
            [stage(stage_id="s1", depends_on=["s2"]), stage(stage_id="s2", depends_on=["s1"])],
            [stage(packages=[])], [stage(packages={"x": 1})],
            [stage(packages=[pkg() | {"extra": 1}])], [stage(packages=[{"wp_id": "WP-1"}])],
            [stage(packages=[pkg(wp_id="bad id")])],
            [stage(packages=[pkg(wp_id="WP-1"), pkg(wp_id="WP-1", path="src/b.py")])],
            [stage(packages=[pkg() | {"task_markdown": ""}])],
            [stage(packages=[pkg() | {"task_markdown": 3}])],
            [stage(packages=[pkg() | {"verifier_id": ""}])],
            [stage(packages=[pkg() | {"declared_write_set": []}])],
            [stage(packages=[pkg() | {"declared_write_set": "src/a.py"}])],
            [stage(packages=[pkg() | {"declared_write_set": [""]}])],
            [stage(packages=[pkg(path="/src/a.py")])],
            [stage(packages=[pkg(path="src/../a.py")])],
            [stage(packages=[pkg(path="./src/a.py")])],
            [stage(packages=[pkg(path="src//a.py")])],
            [stage(packages=[pkg(path="src/a.py/")])],
            [stage(packages=[pkg(path="src\\a.py")])],
            [stage(packages=[pkg(path="C:src/a.py")])],
            [stage(packages=[pkg(path=".git/config")])],
            [stage(packages=[pkg(path="SRC/.GIT/config")])],
            [stage(packages=[pkg(path="src/*.py")])],
            [stage(packages=[pkg(path="src/a?.py")])],
            [stage(packages=[pkg(path="src/[ab].py")])],
            [stage(packages=[pkg(path="src/a.py"), pkg(path="SRC/A.PY")])],
            [stage(packages=[pkg(path="src/a.py"), pkg(path="src/a.py/b.py")])],
            [stage(packages=[pkg(path="src/a.py"), pkg(path="SRC/a.py/b.py")])],
            [{"id": "s1", "depends_on": ["s1"], "packages": [pkg()]}],
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    compile_feature_stages(case)
        many = [stage(packages=[pkg(wp_id=f"WP-{index:03d}", path=f"src/{index}.py") for index in range(257)])]
        with self.assertRaises(ValueError):
            compile_feature_stages(many)
        limit = [{"id": "s1", "depends_on": [], "packages": [
            {"wp_id": f"WP-{i:03d}", "task_markdown": "t", "declared_write_set": [f"src/{i}.py"], "verifier_id": "v"}
            for i in range(256)]}]
        self.assertEqual(len(compile_feature_stages(limit)), 256)
        # same wp_id globally across stages is also rejected
        with self.assertRaises(ValueError):
            compile_feature_stages([
                {"id": "s1", "depends_on": [], "packages": [pkg(wp_id="WP-1", path="src/a.py")]},
                {"id": "s2", "depends_on": ["s1"], "packages": [pkg(wp_id="WP-1", path="src/b.py")]},
            ])
        # conflicts across packages in different stages are rejected
        with self.assertRaises(ValueError):
            compile_feature_stages([
                {"id": "s1", "depends_on": [], "packages": [pkg(wp_id="WP-1", path="src/a.py")]},
                {"id": "s2", "depends_on": ["s1"], "packages": [pkg(wp_id="WP-2", path="src/a.py/b.py")]},
            ])


class FeatureGoalTests(unittest.TestCase):
    def test_targets_are_split_without_preassigned_work_items(self):
        from synodx.orchestration.pipeline.stage_policy import compile_feature_stages

        stage = dict(id="lib", goal="Implement", acceptance="Check public API", depends_on=[],
                     verifier_id="unit", targets=[["a.py", "test_a.py"], "b.py"])
        after = dict(stage, id="api", depends_on=["lib"], targets=["api.py"])
        first, second, last = compile_feature_stages([stage, after])
        self.assertEqual(first["declared_write_set"], ["a.py", "test_a.py"])
        self.assertEqual(second["declared_write_set"], ["b.py"])
        self.assertEqual(last["needs"], [first["wp_id"], second["wp_id"]])
        self.assertIn("Check public API", last["task_markdown"])
        self.assertEqual(compile_feature_stages([after, stage])[0], last)
        for bad in (["a.py", "A.py"], ["../x"], [None], []):
            with self.assertRaises(ValueError):
                compile_feature_stages([dict(stage, targets=bad)])


if __name__ == "__main__":
    unittest.main()
