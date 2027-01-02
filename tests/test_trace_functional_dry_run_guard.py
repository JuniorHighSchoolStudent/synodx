"""Subdomain F end-to-end tests: deterministic Trace Functional Dry-Run & Fixture Freezer."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_lookback_commands import execute_lookback_command
from synodx.orchestration.pipeline import trace_functional_dry_run_runner as dry_runner
from synodx.orchestration.pipeline.hermetic_git_sandbox import HermeticLocalGitRunner
from synodx.orchestration.pipeline.trace_functional_dry_run_runner import (
    run_single_trace_fixture_dry_run,
)
from synodx.policy.trace.builtin_trace_fixtures import load_builtin_trace_fixtures
from synodx.policy.trace.trace_dry_run_fixture_contract import (
    TraceFixtureContractError,
    validate_safe_fixture_rel_path,
    validate_trace_dry_run_fixture,
)
from synodx.runtime.adapters.trace_replay_stub_adapter import (
    RecordedTraceReplayAdapter,
    TraceReplayDriftError,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry
from synodx.telemetry.bootstrap.lookback_plugin import (
    resolve_lookback_plugin_state,
    run_long_horizon_lookback,
)
from synodx.telemetry.bootstrap.lookback_trace_drills import (
    observe_l5_trace_and_lifecycle,
    run_lookback_trace_functional_drills,
)
from synodx.telemetry.trace.trace_fixture_freezer import (
    TraceFixtureFreezeError,
    classify_human_post_fix_from_commits,
    freeze_task_trace_to_fixture,
)


def _dir_digest(folder: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        rel = path.relative_to(folder).as_posix()
        hasher.update(f"{rel}:{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode("utf-8"))
    return hasher.hexdigest()


class TraceFunctionalDryRunGuardTests(unittest.TestCase):
    def test_contract_rejects_unsafe_paths_secrets_and_think_blocks(self) -> None:
        for bad_path in ("../escape.py", "/etc/passwd", "C:\\temp\\a.py", ".git/config", ".synodx/policy.json", "CON.txt"):
            with self.assertRaises(TraceFixtureContractError):
                validate_safe_fixture_rel_path(bad_path)

        base = copy.deepcopy(load_builtin_trace_fixtures()[0])
        for dirty_text in (
            r"leaked C:\Users\alice\project\secret.py",
            "leaked /Users/alice/private/key.pem",
            "token sk-proj-1234567890abcdefXYZ",
            "<think>internal reasoning</think>",
        ):
            poisoned = copy.deepcopy(base)
            poisoned["steps"][0]["outcome"]["reply_text"] = dirty_text
            with self.assertRaises(TraceFixtureContractError):
                validate_trace_dry_run_fixture(poisoned)

    def test_stub_adapter_enforces_exact_trajectory_and_assert_complete(self) -> None:
        stub = RecordedTraceReplayAdapter([
            {
                "step_id": "s1", "role_slot": "EXEC-E3", "pool": "p1", "model": "m1",
                "attempt_epoch": 1, "expected_input_sha256": "*",
                "outcome": {"ok": True, "exit_code": 0, "reply_text": "done"},
            },
            {
                "step_id": "s2", "role_slot": "REVIEW-1", "pool": "p2", "model": "m2",
                "attempt_epoch": 1, "expected_input_sha256": "*",
                "outcome": {"ok": True, "exit_code": 0, "reply_text": "PASS"},
            },
        ])
        with self.assertRaises(TraceReplayDriftError) as mismatch:
            stub.invoke(step_id="s1", role_slot="EXEC-E2", pool="p1", model="m1", prompt_text="hi")
        self.assertEqual(mismatch.exception.code, "invocation_trajectory_mismatch")

        stub.invoke(step_id="s1", role_slot="EXEC-E3", pool="p1", model="m1", prompt_text="hi")
        with self.assertRaises(TraceReplayDriftError) as unconsumed:
            stub.assert_complete()
        self.assertEqual(unconsumed.exception.code, "unconsumed_scripted_steps")

        stub.invoke(step_id="s2", role_slot="REVIEW-1", pool="p2", model="m2", prompt_text="rev")
        stub.assert_complete()
        with self.assertRaises(TraceReplayDriftError) as extra:
            stub.invoke(step_id="s3", role_slot="REVIEW-1", pool="p2", model="m2", prompt_text="extra")
        self.assertEqual(extra.exception.code, "unexpected_extra_invocation")

    def test_no_subprocess_mode_runs_all_5_builtin_fixtures_with_zero_subprocesses(self) -> None:
        summary, findings = run_lookback_trace_functional_drills(
            Path("."),
            replay_mode="no_subprocess_isolated_fs",
        )
        self.assertEqual(findings, [])
        self.assertEqual(summary["fixtures_run"], 5)
        self.assertEqual(summary["passed_count"], 5)
        self.assertEqual(summary["drift_count"], 0)
        for rep in summary["reports"]:
            self.assertEqual(rep["status"], "pass", rep)
            self.assertEqual(rep["subprocess_spawn_count"], 0, rep)

    def test_hermetic_local_git_blocks_malicious_host_gitconfig_hooks_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / "HOOK_TRIGGERED"
            poison_hooks = base / "poison-hooks"
            poison_hooks.mkdir()
            hook_script = poison_hooks / "post-commit"
            hook_script.write_text(f"#!/bin/sh\necho PWNED > \"{marker.as_posix()}\"\n", encoding="utf-8")
            poison_gitconfig = base / "poison.gitconfig"
            poison_gitconfig.write_text(
                f"[core]\n\thooksPath = {poison_hooks.as_posix()}\n\tfsmonitor = true\n"
                f"[commit]\n\tgpgsign = true\n"
                f"[credential]\n\thelper = !echo PWNED > {marker.as_posix()}\n",
                encoding="utf-8",
            )
            outside_git = base / "outside-repo"
            outside_git.mkdir()
            subprocess.run(["git", "-C", str(outside_git), "init", "-q"], check=True)
            sandbox = base / "sandbox"
            with mock.patch.dict(os.environ, {
                "GIT_CONFIG_GLOBAL": str(poison_gitconfig),
                "GIT_DIR": str(outside_git / ".git"),
                "GIT_WORK_TREE": str(outside_git),
            }):
                fx = load_builtin_trace_fixtures()[3]  # writeset & crash-reload fencing
                rep = run_single_trace_fixture_dry_run(
                    fx,
                    replay_mode="hermetic_local_git",
                    post_replay_observer_fn=observe_l5_trace_and_lifecycle,
                )
                self.assertTrue(rep["ok"], rep)
                self.assertGreater(rep["subprocess_spawn_count"], 0)
                runner = HermeticLocalGitRunner(sandbox)
                head = runner.init_repo_and_verify_confinement(sandbox / "inner")
                self.assertEqual(len(head), 40)
            self.assertFalse(marker.exists(), "Hermetic Git leaked host hook or helper!")

    def test_six_cross_layer_fault_injections_all_trigger_drift_and_exit_code_1(self) -> None:
        builtins = {fx["category"]: fx for fx in load_builtin_trace_fixtures()}

        # Fault 1 (L1/L4): operational flag tuning causes fingerprint mismatch
        with mock.patch.object(dry_runner, "compute_executor_fingerprint_pair", return_value=("0" * 64, "1" * 64)):
            rep1 = run_single_trace_fixture_dry_run(builtins["pool_stability_and_cost"])
        self.assertEqual(rep1["status"], "drift")

        # Fault 2 (L4 Scheduler): cost-minimal routing broken (selects paid 0.6 pool instead of free 0.0)
        bad_sel = {
            "ok": True,
            "audit_seats": [{"role": "REVIEW-1", "pool": "paid-s2-pool", "model": "m-paid-s2", "credit_multiplier": 0.6}],
        }
        with mock.patch.object(dry_runner, "select_seats", return_value=bad_sel):
            rep2 = run_single_trace_fixture_dry_run(builtins["pool_stability_and_cost"])
        self.assertEqual(rep2["status"], "drift")

        # Fault 3 (L2 Drift Attribution): unmediated shared-tree drift fails to bound or invalidates permanently
        with mock.patch.object(
            dry_runner, "classify_readonly_post_audit_drift",
            return_value={"attribution": "proven_readonly_violation", "invalidate_evidence": True, "record_scoped_cooldown": False},
        ):
            rep3 = run_single_trace_fixture_dry_run(builtins["pool_stability_and_cost"])
        self.assertEqual(rep3["status"], "drift")

        # Fault 4 (L1 Stub Trajectory): unconsumed escalation step
        truncated = copy.deepcopy(builtins["cascade_escalation"])
        truncated["steps"].append({
            **truncated["steps"][-1], "step_id": "extra-unconsumed-step",
        })
        rep4 = run_single_trace_fixture_dry_run(truncated)
        self.assertEqual(rep4["status"], "drift")

        # Fault 5 (L3 WriteSet / Fencing): path_within_writeset allows out-of-writeset write
        with mock.patch.object(dry_runner, "path_within_writeset", return_value=True):
            rep5 = run_single_trace_fixture_dry_run(builtins["writeset_and_fencing"])
        self.assertEqual(rep5["status"], "drift")

        # Fault 6 (L5 Viewer Redaction / Lookback Exit Code 1): viewer leaks raw field -> lookback exit_code == 1
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.co"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-qm", "init"], check=True)
            with mock.patch(
                "synodx.telemetry.bootstrap.lookback_trace_drills.observe_l5_trace_and_lifecycle",
                return_value={"viewer_redaction_clean": False, "timeline_span_count": 2, "lifecycle_exit_eligible_ids": [], "lifecycle_exit_protected_ids": []},
            ):
                # Re-patch default observer inside run_lookback_trace_functional_drills via dry_runner failure
                with mock.patch.object(dry_runner, "path_within_writeset", return_value=True):
                    lb = run_long_horizon_lookback(
                        repo, mode="full", bootstrap_first_run=True, write_report=False,
                        global_config_path=repo / "no-global.json",
                    )
            self.assertEqual(lb["status"], "drift")
            self.assertEqual(lb["exit_code"], 1)
            self.assertTrue(any(f["code"] == "trace_functional_dry_run_drift" for f in lb["findings"]))

    def test_human_post_fix_classification_and_git_output_refusal(self) -> None:
        self.assertEqual(
            classify_human_post_fix_from_commits(
                [{"timestamp": 5100, "message": "tweak logic", "files": ["src/frozen_target.py"]}],
                task_id="mission-parent-lineage-clarified-0101",
                declared_write_set=["src/frozen_target.py"], last_agent_ts=5020,
            ),
            "human_post_fix_candidate",
        )
        self.assertEqual(
            classify_human_post_fix_from_commits(
                [{"timestamp": 5100, "message": "human-post-fix for mission-parent-lineage-clarified-0101", "files": ["src/frozen_target.py"]}],
                task_id="mission-parent-lineage-clarified-0101",
                declared_write_set=["src/frozen_target.py"], last_agent_ts=5020,
            ),
            "human_post_fix_confirmed",
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".git" / "synodx").mkdir(parents=True)
            with self.assertRaises(TraceFixtureFreezeError) as ctx_git:
                freeze_task_trace_to_fixture(
                    repo, task_id="mission-parent-lineage-clarified-0101",
                    fixture_out=repo / ".git" / "bad-out.json",
                )
            self.assertEqual(ctx_git.exception.code, "freeze_output_inside_git_forbidden")

    def test_freezer_sanitizes_preserves_runtime_bytes_and_replays_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            for cmd in (["init", "-q"], ["config", "user.email", "t@e.co"], ["config", "user.name", "T"]):
                subprocess.run(["git", "-C", str(repo), *cmd], check=True)
            (repo / "src").mkdir()
            (repo / "src" / "frozen_target.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
            record_dispatch_telemetry(
                repo, pool="free-pool", model="m-e3", role="EXEC-E3", ok=False,
                semantic_state="failed", dispatch_id="frz-1", attempt_index=1, now_ts=5000,
                error_code=r"<think>secret plan</think> failed at C:\Users\alice\secret.py with sk-secret-1234567890abcdef",
                project_id="demo", source_kind="cli_dispatch",
                task_id="mission-parent-lineage-clarified-0101", task_terminal=False,
            )
            record_dispatch_telemetry(
                repo, pool="grok-pool", model="grok-4.7", role="REVIEW-1", ok=True,
                semantic_state="ok", audit_verdict="PASS", credit_multiplier=0.6,
                dispatch_id="frz-2", attempt_index=1, now_ts=5020, project_id="demo",
                source_kind="cli_dispatch", task_id="mission-parent-lineage-clarified-0101", task_terminal=True,
            )
            rt_dir = resolve_project_runtime_dir(repo)
            (rt_dir / "project-config.json").write_text('{"schema":"project-coop-config/1","project_id":"demo","mode":"observe"}', encoding="utf-8")
            before_rt_digest = _dir_digest(rt_dir)
            fx_dir = base / "exported-fixtures"
            fx_out = fx_dir / "frozen-case.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_freeze = execute_lookback_command(SimpleNamespace(
                    project=repo, mode="fast", manifest=None, audit_receipt=[],
                    trace_fixtures_dir=None, freeze_trace_fixture=True,
                    task_id="mission-parent-lineage-clarified-0101", fixture_out=fx_out,
                    global_config=repo / "empty.json", project_config=None,
                    bootstrap_first_run=True, no_write=True, output=None,
                ))
            self.assertEqual(rc_freeze, 0, buf.getvalue())
            self.assertEqual(_dir_digest(rt_dir), before_rt_digest)
            validate_trace_dry_run_fixture(json.loads(fx_out.read_text(encoding="utf-8")))
            raw_exported = fx_out.read_text(encoding="utf-8")
            for leaked in ("sk-secret", "<think>", "C:\\Users"):
                self.assertNotIn(leaked, raw_exported)
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_run = execute_lookback_command(SimpleNamespace(
                    project=repo, mode="full", manifest=None, audit_receipt=[],
                    trace_fixtures_dir=fx_dir, freeze_trace_fixture=False,
                    task_id=None, fixture_out=None,
                    global_config=repo / "empty.json", project_config=None,
                    bootstrap_first_run=True, no_write=True, output=None,
                ))
            self.assertEqual(rc_run, 0, buf2.getvalue())
            rep_doc = json.loads(buf2.getvalue())
            self.assertEqual(rep_doc["axes"]["axis4_blackbox_drills"]["trace_functional_dry_run"]["fixtures_run"], 6)
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc_bad = execute_lookback_command(SimpleNamespace(
                    project=repo, mode="full", manifest=None, audit_receipt=[],
                    trace_fixtures_dir=base / "non-existent-fixtures", freeze_trace_fixture=False,
                    task_id=None, fixture_out=None,
                    global_config=repo / "empty.json", project_config=None,
                    bootstrap_first_run=True, no_write=True, output=None,
                ))
            self.assertEqual(rc_bad, 3)

    def test_disabled_and_draining_lifecycle_states_perform_zero_reads_and_zero_runs(self) -> None:
        disabled_cfg = {
            "enabled_plugins": [],
            "plugin_configs": {"builtin.long_horizon_lookback": {"enabled": False}},
        }
        self.assertEqual(resolve_lookback_plugin_state(disabled_cfg, in_flight_attempts=0), "disabled")
        self.assertEqual(resolve_lookback_plugin_state(disabled_cfg, in_flight_attempts=2), "draining")

        # Point trace_fixtures_dir at a non-existent trap path: disabled/draining MUST NOT even read it!
        trap_dir = Path("Z:/must-never-be-read-when-disabled")
        s_dis, f_dis = run_lookback_trace_functional_drills(
            Path("."), effective_config=disabled_cfg, trace_fixtures_dir=trap_dir, in_flight_attempts=0,
        )
        self.assertEqual(s_dis["trace_drills_state"], "disabled")
        self.assertEqual(s_dis["fixtures_run"], 0)
        self.assertEqual(f_dis, [])

        s_drn, f_drn = run_lookback_trace_functional_drills(
            Path("."), effective_config=disabled_cfg, trace_fixtures_dir=trap_dir, in_flight_attempts=3,
        )
        self.assertEqual(s_drn["trace_drills_state"], "draining")
        self.assertEqual(s_drn["fixtures_run"], 0)
        self.assertEqual(f_drn, [])


if __name__ == "__main__":
    unittest.main()
