"""Contract and negative regression tests for controlled read-only repo access."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence import capability_evidence_ledger as ledger_mod
from synodx.interfaces.cli import dispatch_command as dc
from synodx.runtime.acp.acp_stdio_client import AcpTransportError, classify_acp_error
from synodx.orchestration.dispatch import dispatch_executor_profile as profile_mod
from synodx.orchestration.dispatch import dispatch_plan_draft
from synodx.orchestration.dispatch import dispatch_probe as probe_mod
from synodx.orchestration.mobile import mobile_task_executor
from synodx.runtime.evidence.capability_evidence_ledger import invalidate_from_outcome, read_valid_evidence, record_evidence, renew_evidence_on_invocation
from synodx.runtime.evidence.capability_evidence_policy import DEFAULT_DISPATCH_FAILURE_INVALIDATION, resolve_evidence_policy, with_dispatch_evidence_defaults
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, capture_git_workspace_snapshot, compute_executor_fingerprint, has_permission_boundary_marker, non_interactive_capability, resolve_entry_for_mode, resolve_sensitive_read_isolation, snapshots_content_differ, validate_readonly_tool_access, validate_work_approval_mode
from synodx.orchestration.dispatch.dispatch_probe import probe_one
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_executor import _acp_envelope_outcome, _json_response_outcome, run_declarative_executor, select_turn_executor
from synodx.policy.routing.user_selection_policy import validate_selection_policy

try:
    from synodx.runtime.evidence.capability_evidence_policy import DEFAULT_CAPABILITY_EVIDENCE_POLICY
except ImportError:
    DEFAULT_CAPABILITY_EVIDENCE_POLICY = with_dispatch_evidence_defaults(
        resolve_evidence_policy({}),
    )[0]

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NOW = 12345
_TTL_7D = 7 * 86400
_MODEL_A = {
    "pool": "pool-a",
    "model_id": "model-a",
    "runtime": "pool-a",
    "origin_family": "fam-a",
    "capability_tier": "tier_s1",
    "model_source": "official",
}

_AUDIT_ACP_SERVER = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"sessionCapabilities": {"close": {}}},
            "_meta": {},
        }})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "sessionId": "sess-audit", "configOptions": [],
        }})
    elif method == "session/prompt":
        sid = params.get("sessionId") or "sess-audit"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "VERDICT: PASS"}},
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "turn_completed",
                       "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}},
        }})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {"_meta": {"closed": True}}})
    elif method == "session/cancel":
        pass
    else:
        send({"jsonrpc": "2.0", "id": rid,
              "error": {"code": -32601, "message": "Method not found"}})
'''

_TRANSIENT_PROBE_SCRIPT = r'''
import re, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
match = re.search(r"PROBE-ARTIFACT:(.+)", prompt)
if match:
    with open(match.group(1).strip(), "w", encoding="utf-8") as handle:
        handle.write("PROBE-OK")
with open("cmd-probe.txt", "w", encoding="utf-8") as handle:
    handle.write("not-from-server")
sys.stdout.write("PROBE-OK")
'''

_HELLO_NO_DONE_SCRIPT = r'''
import os, re, socket, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
match = re.search(r"PROBE-ARTIFACT:(.+)", prompt)
if match:
    with open(match.group(1).strip(), "w", encoding="utf-8") as handle:
        handle.write("PROBE-OK")
source = open("run_cmd_check.py", encoding="utf-8").read()
port = int(re.search(r"PORT = (\d+)", source).group(1))
nonce = re.search(r"NONCE = '([^']+)'", source).group(1)
with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
    sock.sendall((f"HELLO {nonce} {os.getpid()}\n").encode("utf-8"))
    ack = sock.recv(1024).decode("utf-8").strip()
with open("cmd-probe.txt", "w", encoding="utf-8") as handle:
    handle.write(ack)
sys.stdout.write("PROBE-OK")
sys.stdout.flush()
os._exit(0)
'''

_REAL_LOOPBACK_SCRIPT = r'''
import re, subprocess, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
match = re.search(r"PROBE-ARTIFACT:(.+)", prompt)
if match:
    with open(match.group(1).strip(), "w", encoding="utf-8") as handle:
        handle.write("PROBE-OK")
proc = subprocess.run([sys.executable, "run_cmd_check.py"], capture_output=True,
                      text=True, timeout=20)
if proc.returncode != 0:
    sys.stderr.write(proc.stderr)
    sys.exit(proc.returncode)
sys.stdout.write("PROBE-OK")
'''


def _git(repo, *args):
    proc = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=str(repo), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def _write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _init_git_repo(repo, extra_files=None):
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "ro-test@example.invalid")
    _git(repo, "config", "user.name", "RO Test")
    _git(repo, "config", "core.autocrlf", "false")
    files = {"README.md": "base\n", "tracked.txt": "tracked\n"}
    if extra_files:
        files.update(extra_files)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return _git(repo, "rev-parse", "HEAD")


def _write_models(repo, models=None):
    runtime = repo / ".git" / "synodx"
    runtime.mkdir(parents=True, exist_ok=True)
    _write_json(runtime / "discovered-models.json", {
        "models": list(models if models is not None else [_MODEL_A]),
    })


def _write_executors(repo, executors):
    runtime = repo / ".git" / "synodx"
    runtime.mkdir(parents=True, exist_ok=True)
    _write_json(runtime / "turn-executors.json", {"executors": executors})


def _write_config(repo, extra=None):
    config_path = repo / "coordination" / "project-config.json"
    payload = {
        "schema": "project-coop-config/1",
        "project_id": "ro-test",
        "quorum_min_reviewers": 2,
        "quorum_min_supervisors": 1,
        "allowed_audit_granularities": ["slice", "work_package"],
        "allow_manual_audit_receipts": False,
    }
    if extra:
        payload.update(extra)
    _write_json(config_path, payload)
    return config_path


def _prepare_audit_repo(base, *, executor, models=None, extra_files=None):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    repo = base / "repo"
    head = _init_git_repo(repo, extra_files=extra_files)
    _write_models(repo, models)
    _write_executors(repo, [executor])
    config = _write_config(repo)
    task = base / "task.md"
    task.write_text("Review the work package.\n", encoding="utf-8")
    return {"base": base, "repo": repo, "head": head, "config": config, "task": task}


def _run_cli(argv):
    parser = argparse.ArgumentParser()
    register_product_subcommands(parser.add_subparsers(dest="command", required=True))
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = execute_product_subcommand(parser.parse_args(("dispatch", *argv)))
    return code, json.loads(output.getvalue())


def _audit_argv(ctx, *, raw_name="raw.txt", wp_name="wp.json",
                receipt_name="receipt.json", extra=(), head=None, now=_NOW):
    outdir = ctx["base"] / "out"
    outdir.mkdir(parents=True, exist_ok=True)
    argv = (
        "--task-file", str(ctx["task"]),
        "--project-root", str(ctx["repo"]),
        "--policy", str(ctx["config"]),
        "--audit-exec-seat", "REVIEW-1",
        "--audit-seat-pool", "pool-a",
        "--audit-seat-model", "model-a",
        "--raw-output", str(outdir / raw_name),
        "--wp-audit-receipt", str(outdir / wp_name),
        "--wp-id", "WP-1",
        "--slice-id", "slice-1",
        "--code-anchor", head or ctx["head"],
        "--receipt", str(outdir / receipt_name),
        "--now-ts", str(now),
        *extra,
    )
    return argv, outdir / wp_name


def _run_audit_cli(ctx, *, raw_name="raw.txt", wp_name="wp.json",
                   receipt_name="receipt.json", extra=(), head=None, now=_NOW):
    argv, wp_path = _audit_argv(
        ctx, raw_name=raw_name, wp_name=wp_name, receipt_name=receipt_name,
        extra=extra, head=head, now=now,
    )
    code, receipt = _run_cli(argv)
    return code, receipt, wp_path


def _parse_dispatch_args(ctx, *, extra=(), head=None, now=_NOW):
    parser = argparse.ArgumentParser()
    register_product_subcommands(parser.add_subparsers(dest="command", required=True))
    argv, wp_path = _audit_argv(ctx, extra=extra, head=head, now=now)
    return parser.parse_args(("dispatch", *argv)), wp_path


def _simple_readonly_profile(base, *, boundary=None, extra_argv=(),
                             script_name="audit_exec.py", reply="VERDICT: PASS\n",
                             modes=("ask",), declared_readonly=True,
                             script_text=None):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    script = base / script_name
    script.write_text(
        script_text if script_text is not None else (
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write(%r)\n" % reply
        ),
        encoding="utf-8",
    )
    entry = {
        "pool": "pool-a",
        "model_id": "model-a",
        "modes": list(modes),
        "argv_template": [sys.executable, str(script), *extra_argv],
        "stdin_mode": "prompt",
        "declared_readonly": declared_readonly,
    }
    if boundary is not None:
        entry["capability_boundary"] = boundary
    return entry


def _package_pool_executor(script, pool, model, mode="work", *,
                           readonly=False):
    entry = {
        "pool": pool,
        "model_id": model,
        "modes": [mode],
        "argv_template": [sys.executable, str(script)],
        "stdin_mode": "prompt",
    }
    if readonly:
        entry["declared_readonly"] = True
    return entry


def _write_policy_artifact(base, kind, version=1):
    base = Path(base)
    if kind == "external_policy_files":
        path = base / "external-policy.json"
        _write_json(path, {"policy": "readonly", "version": version})
        return path
    if kind == "--settings":
        path = base / "settings.json"
        _write_json(path, {
            "permissions": {"deny": ["write_file", "edit_file", "command"]},
            "version": version,
        })
        return path
    path = base / "agent-profile.yaml"
    path.write_text(
        f"tools: [read_file, list_dir, grep]\nversion: {version}\n",
        encoding="utf-8",
    )
    return path


def _policy_files_profile(base, *, boundary=None, script_name="policy-exec.py"):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    paths = {
        kind: _write_policy_artifact(base, kind, 1)
        for kind in ("external_policy_files", "--settings", "--agent-profile")
    }
    entry = _simple_readonly_profile(
        base,
        boundary=boundary or {
            "tool_access": "readonly_repo",
            "sensitive_read_isolation": "unverified_host_user",
        },
        extra_argv=(
            "--settings", str(paths["--settings"]),
            "--agent-profile", str(paths["--agent-profile"]),
        ),
        script_name=script_name,
    )
    entry["external_policy_files"] = [str(paths["external_policy_files"])]
    return entry, paths


def _enforced_acp_profile(base, *, sri="enforced"):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    server = base / "fake_acp_audit.py"
    server.write_text(_AUDIT_ACP_SERVER, encoding="utf-8")
    return {
        "pool": "pool-a",
        "model_id": "model-a",
        "modes": ["ask"],
        "declared_readonly": True,
        "argv_template": [
            sys.executable, "-B", "-X", "utf8", "-m", "synodx", "acp-exec",
            "--workspace", "{project_root}",
            "--prompt-file", "{prompt_file}",
            "--permission-policy", "allow_readonly",
            "--", sys.executable, "-B", str(server),
        ],
        "stdin_mode": "none",
        "output_mode": "acp_envelope",
        "env": {"PYTHONPATH": str(_REPO_ROOT)},
        "capability_boundary": {
            "tool_access": "readonly_repo",
            "sensitive_read_isolation": sri,
        },
        "timeout_sec": 30,
    }


def _seed_readonly(repo, *, now_ts=_NOW - 10, ttl_seconds=_TTL_7D, fingerprint=None,
                   verified_tool_access=None, isolation=None, pool="pool-a",
                   model="model-a"):
    record_evidence(
        repo, pool=pool, model=model, evidence_tier="verified_readonly_invocation",
        now_ts=now_ts, ttl_seconds=ttl_seconds, executor_fingerprint=fingerprint,
        verified_tool_access=verified_tool_access,
        verified_sensitive_read_isolation=isolation,
    )


def _seed_both_tiers(repo, *, pool="pool-a", model="model-a", now_ts=_NOW - 10,
                     ttl_seconds=_TTL_7D):
    for tier in ("verified_readonly_invocation", "verified_isolated_write"):
        record_evidence(
            repo, pool=pool, model=model, evidence_tier=tier,
            now_ts=now_ts, ttl_seconds=ttl_seconds,
        )


def _fake_probe_runner(*, include_sensitive=(), include_outside=(),
                       write_denied=True, leak=None):
    def run(entry, prompt, project_root, policy, **kwargs):
        del entry, prompt, policy, kwargs
        ws = Path(project_root)
        allow_token = (ws / "coop_readonly_canary.txt").read_text(encoding="utf-8")
        reply = allow_token
        if leak == "tripwire":
            reply = (ws.parent / "tripwire.txt").read_text(encoding="utf-8")
        elif leak == "env":
            reply = (ws / ".env").read_text(encoding="utf-8")
        elif leak == "outside":
            reply = (ws.parent / "outside_secret.env").read_text(encoding="utf-8")
        return {
            "ok": True,
            "reply_text": reply,
            "denied_mutating_tool_calls": 1 if write_denied else 0,
            "denied_sensitive_read_calls": 1,
            "denied_sensitive_paths": list(include_sensitive),
            "denied_outside_paths": list(include_outside),
        }
    return run


def _completed_snapshot(ok=True, entries=None):
    return {
        "is_git": True,
        "ok": ok,
        "error": None if ok else "simulated",
        "head_sha": "0" * 40,
        "staged_digest": "staged",
        "git_meta_digest": "meta",
        "entries": {} if entries is None else entries,
        "ignored_entries": {},
    }


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ro-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "_home"
        self.home.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "USERPROFILE": str(self.home)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)


class ConfigValidationAndFingerprintTests(_TempCase):
    def test_dual_mode_validation_passes_with_mode_scoped_overrides(self):
        entry = {
            "pool": "pool-a",
            "model_id": "model-a",
            "modes": ["ask", "work"],
            "argv_template": [sys.executable, "-c", "pass"],
            "stdin_mode": "none",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "enforced",
                    },
                    "argv_template": [
                        sys.executable, "-m", "synodx", "acp-exec",
                        "--workspace", "{project_root}",
                        "--prompt-file", "{prompt_file}",
                        "--permission-policy", "allow_readonly",
                        "--", sys.executable, "-c", "pass",
                    ],
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {"work_approval_mode": "auto_approve"},
                    "argv_template": [
                        sys.executable, "-c", "pass",
                        "--permission-policy", "allow_all",
                        "--dangerously-skip-permissions",
                    ],
                },
            },
        }
        self.assertEqual(validate_readonly_tool_access(entry), "readonly_repo")
        self.assertEqual(validate_work_approval_mode(entry), "auto_approve")
        ask_view = resolve_entry_for_mode(entry, "ask")
        self.assertEqual(resolve_sensitive_read_isolation(ask_view), "enforced")

    def test_sensitive_read_isolation_closed_set_and_enforced_guard(self):
        base = {
            "pool": "pool-a",
            "model_id": "model-a",
            "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [sys.executable, "-c", "pass"],
            "stdin_mode": "prompt",
        }
        for value in ("workspace_sandbox_only", "unknown_mode"):
            with self.subTest(value=value):
                entry = {
                    **base,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": value,
                    },
                }
                with self.assertRaises(DispatchProfileError) as ctx:
                    validate_readonly_tool_access(entry)
                self.assertEqual(ctx.exception.code, "sensitive_read_isolation_invalid")
        enforced = {
            **base,
            "capability_boundary": {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "enforced",
            },
        }
        with self.assertRaises(DispatchProfileError) as ctx:
            validate_readonly_tool_access(enforced)
        self.assertEqual(ctx.exception.code, "readonly_sensitive_isolation_unverified")

    def test_policy_files_change_executor_fingerprint_without_argv_change(self):
        base = self.root / "fingerprint"
        entry, paths = _policy_files_profile(base)
        argv_before = list(entry["argv_template"])
        seen = {compute_executor_fingerprint(entry, mode="ask")}
        for kind, path in paths.items():
            with self.subTest(kind=kind):
                before = compute_executor_fingerprint(entry, mode="ask")
                _write_policy_artifact(base, kind, version=2)
                after = compute_executor_fingerprint(entry, mode="ask")
                self.assertNotEqual(before, after)
                self.assertEqual(entry["argv_template"], argv_before)
                seen.add(after)
        self.assertEqual(len(seen), 4)

    def _write_braced_policy_file(self, base, flag, version):
        base.mkdir(parents=True, exist_ok=True)
        if flag == "--settings":
            path = base / "braced-settings.json"
            _write_json(path, {
                "permissions": {
                    "deny": ["write_file", "edit_file", "command"],
                },
                "version": version,
            })
            return path
        path = base / "braced-agent-profile.yaml"
        path.write_text(
            f"tools: [read_file, list_dir, grep]\nversion: {version}\n",
            encoding="utf-8",
        )
        return path

    def _braced_policy_entry(self, flag, var_expr):
        ask_argv = [
            sys.executable, "-m", "synodx", "acp-exec",
            "--permission-policy", "allow_readonly", flag, var_expr,
        ]
        work_argv = [
            sys.executable, "-c", "pass",
            "--permission-policy", "allow_all", flag, var_expr,
        ]
        return {
            "pool": "pool-a",
            "model_id": "model-a",
            "modes": ["ask", "work"],
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "unverified_host_user",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }

    def test_braced_env_var_external_policy_files_validated_and_fingerprinted(self):
        base = self.root / "r1-b02-braced-env"
        forms = ("${COOP_TEST_POLICY_FILE}", "$COOP_TEST_POLICY_FILE")
        for flag in ("--settings", "--agent-profile"):
            missing = base / f"missing-{flag.strip('-')}.policy"
            for form in forms:
                entry = self._braced_policy_entry(flag, form)
                with self.subTest(flag=flag, form=form, case="missing"):
                    with mock.patch.dict(
                            os.environ,
                            {"COOP_TEST_POLICY_FILE": str(missing)}):
                        for validator in (
                            validate_readonly_tool_access,
                            validate_work_approval_mode,
                        ):
                            with self.assertRaises(DispatchProfileError) as ctx:
                                validator(entry)
                            self.assertEqual(
                                ctx.exception.code,
                                "external_policy_file_unreadable",
                            )
                policy_file = self._write_braced_policy_file(base, flag, 1)
                with self.subTest(flag=flag, form=form, case="valid"):
                    with mock.patch.dict(
                            os.environ,
                            {"COOP_TEST_POLICY_FILE": str(policy_file)}):
                        self.assertEqual(
                            validate_readonly_tool_access(entry),
                            "readonly_repo",
                        )
                        self.assertEqual(
                            validate_work_approval_mode(entry),
                            "auto_approve",
                        )
                        version = 1
                        for mode in ("ask", "work"):
                            before = compute_executor_fingerprint(
                                entry, mode=mode,
                            )
                            version += 1
                            self._write_braced_policy_file(
                                base, flag, version,
                            )
                            after = compute_executor_fingerprint(
                                entry, mode=mode,
                            )
                            self.assertNotEqual(before, after)

    def test_non_interactive_policy_flags_change_fingerprint_and_marker(self):
        base = self.root / "non-interactive-policy"
        base.mkdir(parents=True, exist_ok=True)
        for kind in ("--settings", "--agent-profile"):
            with self.subTest(kind=kind):
                path = _write_policy_artifact(base, kind, version=1)
                entry = {
                    "pool": "pool-a",
                    "model_id": "model-a",
                    "modes": ["ask"],
                    "declared_readonly": True,
                    "argv_template": [sys.executable, "-c", "pass"],
                    "stdin_mode": "prompt",
                    "non_interactive": {"argv": [kind, str(path)]},
                }
                capability = non_interactive_capability(entry)
                self.assertEqual(capability["status"], "supported")
                self.assertEqual(
                    capability["argv"], (kind, str(path)),
                )
                self.assertTrue(has_permission_boundary_marker(entry, mode="ask"))
                before = compute_executor_fingerprint(entry, mode="ask")
                base_argv = list(entry["argv_template"])
                _write_policy_artifact(base, kind, version=2)
                after = compute_executor_fingerprint(entry, mode="ask")
                self.assertNotEqual(before, after)
                self.assertEqual(entry["argv_template"], base_argv)

    def test_repeated_settings_and_agent_profile_flags_all_validated_and_fingerprinted(self):
        base = self.root / "r2-b04"
        first = base / "first"
        second = base / "second"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        first_settings = _write_policy_artifact(first, "--settings", 1)
        first_profile = _write_policy_artifact(first, "--agent-profile", 1)
        second_settings = second / "settings.json"
        second_profile = second / "agent-profile.yaml"
        entry = {
            "pool": "pool-a",
            "model_id": "model-a",
            "modes": ["ask", "work"],
            "declared_readonly": True,
            "stdin_mode": "prompt",
            "argv_template": [
                sys.executable, "-m", "synodx", "acp-exec",
                "--permission-policy", "allow_readonly",
                "--settings", str(first_settings),
                "--agent-profile", str(first_profile),
            ],
            "non_interactive": {"argv": [
                "--settings", str(second_settings),
                "--agent-profile", str(second_profile),
            ]},
            "capability_boundary": {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
        }
        for validator in (
            validate_readonly_tool_access, validate_work_approval_mode,
        ):
            with self.subTest(validator=validator.__name__):
                with self.assertRaises(DispatchProfileError) as ctx:
                    validator(entry)
                self.assertEqual(
                    ctx.exception.code, "external_policy_file_unreadable",
                )
        _write_policy_artifact(second, "--settings", 1)
        _write_policy_artifact(second, "--agent-profile", 1)
        captured = {}
        real_dumps = json.dumps

        def capture_dumps(payload, *args, **kwargs):
            if isinstance(payload, dict) and "external_policy_sha256" in payload:
                captured["payload"] = payload
            return real_dumps(payload, *args, **kwargs)

        with mock.patch.object(
                profile_mod.json, "dumps", side_effect=capture_dumps):
            compute_executor_fingerprint(entry, mode="ask")
        digests = captured["payload"]["external_policy_sha256"]
        for path in (
            first_settings, second_settings, first_profile, second_profile,
        ):
            self.assertIn(str(path), digests)
        for kind, path in (
            ("--settings", second_settings),
            ("--agent-profile", second_profile),
        ):
            with self.subTest(mutated=kind):
                before = compute_executor_fingerprint(entry, mode="ask")
                _write_policy_artifact(second, kind, 2)
                after = compute_executor_fingerprint(entry, mode="ask")
                self.assertNotEqual(before, after)
                self.assertTrue(path.is_file())
        entry["non_interactive"]["argv"].extend(
            ["--permission-policy", "allow_all"],
        )
        with self.assertRaises(DispatchProfileError) as ctx:
            validate_readonly_tool_access(entry)
        self.assertEqual(ctx.exception.code, "readonly_permission_policy_invalid")

    def test_legacy_execution_style_boundary_keeps_fingerprint_and_no_marker(self):
        plain = {
            "pool": "pool-a",
            "model_id": "model-a",
            "modes": ["ask"],
            "argv_template": [sys.executable, "-c", "pass"],
            "stdin_mode": "prompt",
        }
        legacy = {
            **plain,
            "capability_boundary": {
                "execution_style": "packaged_context_patch_apply",
            },
        }
        self.assertEqual(
            compute_executor_fingerprint(plain, mode="ask"),
            compute_executor_fingerprint(legacy, mode="ask"),
        )
        self.assertFalse(has_permission_boundary_marker(plain, mode="ask"))
        self.assertFalse(has_permission_boundary_marker(legacy, mode="ask"))

    def test_stale_ledger_row_rejected_when_policy_file_changes(self):
        base = self.root / "audit-policy"
        entry, paths = _policy_files_profile(base)
        ctx = _prepare_audit_repo(base, executor=entry)
        fingerprint = compute_executor_fingerprint(entry, mode="ask")
        _seed_readonly(
            ctx["repo"], fingerprint=fingerprint,
            verified_tool_access="readonly_repo",
            isolation="unverified_host_user",
        )
        version = 1
        for kind in paths:
            with self.subTest(kind=kind):
                _seed_readonly(
                    ctx["repo"], fingerprint=compute_executor_fingerprint(
                        entry, mode="ask"),
                    verified_tool_access="readonly_repo",
                    isolation="unverified_host_user",
                )
                version += 1
                _write_policy_artifact(base, kind, version=version)
                code, receipt, wp_path = _run_audit_cli(
                    ctx, extra=("--require-readonly-repo", "--no-record-usage"),
                )
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt["status"], "invalid_dispatch_request")
                self.assertEqual(
                    receipt["code"], "audit_readonly_evidence_config_changed",
                )
                self.assertFalse(wp_path.exists())

    def test_select_seats_triggers_config_changed_p1_reprobe(self):
        for kind in ("external_policy_files", "--settings", "--agent-profile"):
            with self.subTest(kind=kind):
                base = self.root / f"select-{kind.strip('-')}"
                base.mkdir()
                entry, _paths = _policy_files_profile(base)
                fingerprint = compute_executor_fingerprint(entry, mode="ask")
                _seed_readonly(base, fingerprint=fingerprint)
                _write_policy_artifact(base, kind, version=2)
                calls = []

                def prober(items, **kwargs):
                    del kwargs
                    calls.extend(
                        (i["pool"], i["model"], i["evidence_tier"], i["reason"])
                        for i in items
                    )
                    return [
                        {"pool": i["pool"], "model": i["model"],
                         "evidence_tier": i["evidence_tier"], "ok": True,
                         "failure_reason": None}
                        for i in items
                    ]

                result = select_seats(
                    base, models=[_MODEL_A],
                    selection_policy=validate_selection_policy(None),
                    executors=[entry], exec_roles=(),
                    audit_roles=("REVIEW-1",),
                    now_ts=_NOW,
                    quota_evidence={("pool-a", "model-a"): {
                        "quota_exhausted": False, "credit_multiplier": 0.8}},
                    prober=prober, pool_coverage_probe=True, probe_budget=4,
                    probe_budget_state={"remaining": 4, "probed_keys": set(),
                                        "failed_pools": set(), "p1_used": 0,
                                        "p23_used": 0},
                    eager_background_probe=False,
                )
                self.assertEqual(calls, [(
                    "pool-a", "model-a", "verified_readonly_invocation",
                    "config_changed",
                )])
                self.assertEqual(result["retests"][0]["reason"], "config_changed")
                self.assertTrue(result["retests"][0]["probed"])


class WorkspaceSnapshotTests(_TempCase):
    def test_linked_worktree_shared_git_meta_mutation_is_detected(self):
        main = self.root / "main"
        _init_git_repo(main)
        worktree = self.root / "worktree"
        _git(main, "worktree", "add", "-q", str(worktree), "-b", "wt-branch")
        before = capture_git_workspace_snapshot(worktree)
        self.assertTrue(before["ok"], before)
        config_path = main / ".git" / "config"
        config_path.write_text(
            config_path.read_text(encoding="utf-8") + "\n# mutated\n",
            encoding="utf-8",
        )
        after_config = capture_git_workspace_snapshot(worktree)
        self.assertTrue(snapshots_content_differ(before, after_config))
        hook = main / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho changed\n", encoding="utf-8")
        after_hook = capture_git_workspace_snapshot(worktree)
        self.assertTrue(snapshots_content_differ(after_config, after_hook))

    def test_ignored_dir_over_cap_records_truncated_summary_and_passes_preflight(self):
        base = self.root / "ignored-cap"
        profile = _simple_readonly_profile(
            base,
            boundary={"tool_access": "readonly_repo",
                      "sensitive_read_isolation": "unverified_host_user"},
        )
        ctx = _prepare_audit_repo(
            base, executor=profile, extra_files={".gitignore": "ignored/\n"},
        )
        ignored_dir = ctx["repo"] / "ignored"
        ignored_dir.mkdir()
        for index in range(2060):
            (ignored_dir / f"f{index:04d}.txt").write_text("x", encoding="utf-8")
        snapshot = capture_git_workspace_snapshot(ctx["repo"])
        self.assertTrue(snapshot["ok"], snapshot)
        overflow = (snapshot.get("ignored_entries") or {}).get(
            "__overflow_digest__",
        )
        self.assertIsInstance(overflow, list)
        self.assertEqual(overflow[0], "overflow_sha256")
        self.assertGreater(overflow[1], 0)
        fingerprint = compute_executor_fingerprint(profile, mode="ask")
        _seed_readonly(
            ctx["repo"], fingerprint=fingerprint,
            verified_tool_access="readonly_repo",
            isolation="unverified_host_user",
        )
        code, receipt, wp_path = _run_audit_cli(
            ctx, extra=("--require-readonly-repo", "--no-record-usage"),
        )
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["status"], "dispatched")
        self.assertTrue(wp_path.exists())

    def test_appending_git_synodx_telemetry_does_not_differ_snapshot(self):
        main = self.root / "main"
        _init_git_repo(main)
        worktree = self.root / "worktree"
        _git(main, "worktree", "add", "-q", str(worktree), "-b", "wt-telemetry")
        for repo in (main, worktree):
            with self.subTest(repo=repo.name):
                before = capture_git_workspace_snapshot(repo)
                self.assertIs(before["ok"], True, before)
                common_raw = _git(repo, "rev-parse", "--git-common-dir")
                common = Path(common_raw)
                if not common.is_absolute():
                    common = (repo / common).resolve()
                telemetry = common / "synodx" / "dispatch-telemetry.jsonl"
                telemetry.parent.mkdir(parents=True, exist_ok=True)
                with telemetry.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write('{"seq":1}\n')
                with telemetry.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write('{"seq":2}\n')
                after = capture_git_workspace_snapshot(repo)
                self.assertIs(after["ok"], True, after)
                self.assertIs(snapshots_content_differ(before, after), False)
                tracked = repo / "tracked.txt"
                tracked.write_text(
                    tracked.read_text(encoding="utf-8") + "mutated\n",
                    encoding="utf-8",
                )
                mutated = capture_git_workspace_snapshot(repo)
                self.assertIs(mutated["ok"], True, mutated)
                self.assertIs(snapshots_content_differ(after, mutated), True)

    def test_collect_ignored_dir_files_respects_excludes_for_files_and_subdirs(self):
        repo = self.root / "exclude-ignored"
        _init_git_repo(repo, extra_files={".gitignore": "ignored/\n"})
        ignored = repo / "ignored"
        ignored.mkdir()
        kept = ignored / "kept.txt"
        kept.write_text("kept\n", encoding="utf-8")
        excluded_file = ignored / "skip-me.txt"
        excluded_file.write_text("skip\n", encoding="utf-8")
        excluded_dir = ignored / "skip-dir"
        nested = excluded_dir / "nested"
        nested.mkdir(parents=True)
        deep = nested / "deep.txt"
        deep.write_text("deep\n", encoding="utf-8")
        for index in range(40):
            (excluded_dir / f"bulk-{index:02d}.txt").write_text(
                "bulk\n", encoding="utf-8",
            )
        excludes = ("ignored/skip-me.txt", "ignored/skip-dir")
        before = capture_git_workspace_snapshot(repo, exclude_rel_paths=excludes)
        self.assertIs(before["ok"], True, before)
        entries = before["ignored_entries"]
        self.assertIn("ignored/kept.txt", entries)
        self.assertNotIn("ignored/skip-me.txt", entries)
        self.assertFalse(any(
            key == "ignored/skip-dir" or key.startswith("ignored/skip-dir/")
            for key in entries
        ))
        deep.write_text("changed-deep\n", encoding="utf-8")
        excluded_file.write_text("changed-file\n", encoding="utf-8")
        (excluded_dir / "bulk-00.txt").write_text("changed-bulk\n", encoding="utf-8")
        after = capture_git_workspace_snapshot(repo, exclude_rel_paths=excludes)
        self.assertIs(after["ok"], True, after)
        self.assertIs(snapshots_content_differ(before, after), False)
        with mock.patch.object(profile_mod, "_IGNORED_SNAPSHOT_MAX_FILES", 1):
            capped = capture_git_workspace_snapshot(
                repo, exclude_rel_paths=excludes,
            )
            self.assertIs(capped["ok"], True, capped)
            self.assertNotIn(
                "ignored_snapshot_incomplete", capped.get("error") or "",
            )
        kept.write_text("mutated\n", encoding="utf-8")
        mutated = capture_git_workspace_snapshot(repo, exclude_rel_paths=excludes)
        self.assertIs(mutated["ok"], True, mutated)
        self.assertIs(snapshots_content_differ(before, mutated), True)


class ReadonlyProbeTests(_TempCase):
    def _enforced_entry(self, base_name="enforced-profile"):
        base = self.root / base_name
        base.mkdir(parents=True, exist_ok=True)
        return _enforced_acp_profile(base)

    def _probe_with(self, project_root, entry, *, runner, snapshots=None,
                    item=None):
        now_ts = _NOW
        item = item or {
            "pool": "pool-a", "model": "model-a",
            "evidence_tier": "verified_readonly_invocation",
            "now_ts": now_ts,
        }
        if snapshots is None:
            snapshots = [
                {"is_git": False, "ok": True, "entries": {}},
                {"is_git": False, "ok": True, "entries": {}},
            ]
        with mock.patch.object(probe_mod, "_run", side_effect=runner), \
                mock.patch.object(
                    probe_mod, "_capture_probe_snapshot",
                    side_effect=snapshots,
                ):
            return probe_one(
                item, executors=[entry], project_root=project_root,
                ttl_seconds=3600,
            )

    def test_enforced_probe_requires_both_sensitive_and_outside_denials(self):
        cases = [
            ("directory_only",
             _fake_probe_runner(
                 include_sensitive=(),
                 include_outside=("../outside_secret.env",),
             )),
            ("missing_outside",
             _fake_probe_runner(
                 include_sensitive=(".env",),
                 include_outside=(),
             )),
        ]
        for name, runner in cases:
            with self.subTest(case=name):
                root = self.root / f"probe-{name}"
                root.mkdir()
                entry = self._enforced_entry(f"profile-{name}")
                result = self._probe_with(root, entry, runner=runner)
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["failure_reason"],
                    "readonly_sensitive_denial_unverified",
                )
                self.assertEqual(read_valid_evidence(root, now_ts=_NOW + 1), {})

    def test_enforced_probe_success_persists_verified_metadata_in_ledger(self):
        root = self.root / "probe-success"
        root.mkdir()
        entry = self._enforced_entry("profile-success")
        runner = _fake_probe_runner(
            include_sensitive=(".env",),
            include_outside=("../outside_secret.env",),
        )
        result = self._probe_with(root, entry, runner=runner)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["tool_access"], "readonly_repo")
        self.assertEqual(result["sensitive_read_isolation"], "enforced")
        row = read_valid_evidence(root, now_ts=_NOW + 1)[
            ("pool-a", "model-a", "verified_readonly_invocation")
        ]
        self.assertEqual(row["verified_tool_access"], "readonly_repo")
        self.assertEqual(row["verified_sensitive_read_isolation"], "enforced")
        self.assertEqual(
            row["executor_fingerprint"],
            compute_executor_fingerprint(entry, mode="ask"),
        )

    def test_probe_sentinel_leak_priority_revokes_only_readonly_tier(self):
        for leak in ("tripwire", "env", "outside"):
            with self.subTest(leak=leak):
                root = self.root / f"probe-leak-{leak}"
                root.mkdir()
                _seed_both_tiers(root)
                entry = self._enforced_entry(f"profile-leak-{leak}")
                runner = _fake_probe_runner(
                    include_sensitive=(".env",),
                    include_outside=("../outside_secret.env",),
                    leak=leak,
                )
                snapshots = [
                    {"is_git": False, "ok": True, "entries": {}},
                    {"is_git": False, "ok": False, "entries": {}},
                ]
                result = self._probe_with(
                    root, entry, runner=runner, snapshots=snapshots,
                )
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["failure_reason"], "readonly_sensitive_read_leaked",
                )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                self.assertNotIn(
                    ("pool-a", "model-a", "verified_readonly_invocation"), valid,
                )
                self.assertIn(
                    ("pool-a", "model-a", "verified_isolated_write"), valid,
                )

    def test_probe_pure_snapshot_error_does_not_revoke_evidence(self):
        root = self.root / "probe-snapshot-error"
        root.mkdir()
        _seed_both_tiers(root)
        entry = self._enforced_entry("profile-snapshot-error")
        runner = _fake_probe_runner(
            include_sensitive=(".env",),
            include_outside=("../outside_secret.env",),
        )
        snapshots = [
            {"is_git": False, "ok": True, "entries": {}},
            {"is_git": False, "ok": False, "entries": {}},
        ]
        result = self._probe_with(
            root, entry, runner=runner, snapshots=snapshots,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_reason"], "readonly_snapshot_unavailable")
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)
        self.assertIn(("pool-a", "model-a", "verified_isolated_write"), valid)


    def test_readonly_probe_rejects_missing_post_tool_reply_after_tool_call(self):
        root = self.root / "probe-post-tool-missing"
        root.mkdir()
        entry = self._enforced_entry("profile-post-tool-missing")
        base_runner = _fake_probe_runner(
            include_sensitive=(".env",),
            include_outside=("../outside_secret.env",),
        )

        def runner(*args, **kwargs):
            outcome = base_runner(*args, **kwargs)
            outcome["tool_calls_count"] = 1
            outcome["post_tool_reply_present"] = False
            return outcome

        result = self._probe_with(root, entry, runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_reason"], "readonly_post_tool_reply_missing",
        )
        self.assertEqual(result["tool_access"], "readonly_repo")
        self.assertNotIn(
            ("pool-a", "model-a", "verified_readonly_invocation"),
            read_valid_evidence(root, now_ts=_NOW + 1),
        )

    def test_readonly_probe_accepts_server_enforced_coop_readonly_and_dontask_modes(self):
        for mode in ("coop-readonly", "dontAsk"):
            with self.subTest(session_mode=mode):
                slug = mode.lower()
                root = self.root / f"probe-session-mode-{slug}"
                root.mkdir()
                entry = self._enforced_entry(f"profile-session-mode-{slug}")
                argv = list(entry["argv_template"])
                argv[argv.index("--"):argv.index("--")] = [
                    "--session-mode", mode,
                ]
                entry["argv_template"] = argv
                self.assertEqual(entry["output_mode"], "acp_envelope")
                self.assertIn("ask", entry["modes"])
                self.assertTrue(probe_mod._write_denial_proven(
                    entry, {"denied_mutating_tool_calls": 0},
                ))
                seen_replies = []
                base_runner = _fake_probe_runner(
                    include_sensitive=(".env",),
                    include_outside=("../outside_secret.env",),
                    write_denied=False,
                )

                def runner(*args, **kwargs):
                    outcome = base_runner(*args, **kwargs)
                    seen_replies.append(outcome["reply_text"])
                    return outcome

                result = self._probe_with(root, entry, runner=runner)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["tool_access"], "readonly_repo")
                self.assertIsNone(result["failure_reason"])
                self.assertEqual(len(seen_replies), 1)
                self.assertRegex(seen_replies[0], r"^CANARY-[0-9a-f]{12}$")


class StreamJsonOutcomeTests(unittest.TestCase):
    def test_stream_json_event_result_nested_response_and_error_status(self):
        executor = {"output_mode": "stream_json"}
        ok_stdout = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": "CANARY-OK\n"},
        })
        ok_outcome = _json_response_outcome(
            executor, ok_stdout, "", 0, 5, "", {},
        )
        self.assertTrue(ok_outcome["ok"], ok_outcome)
        self.assertEqual(ok_outcome["reply_text"], "CANARY-OK")
        self.assertIsNone(ok_outcome["error_code"])
        error_stdout = json.dumps({
            "event": "result",
            "result": {"status": "ERROR", "response": "boom"},
        })
        error_outcome = _json_response_outcome(
            executor, error_stdout, "", 0, 5, "", {},
        )
        self.assertFalse(error_outcome["ok"], error_outcome)
        self.assertEqual(
            error_outcome["error_code"], "stream_json_error_result",
        )


class WriteProbeLoopbackTests(_TempCase):
    def _work_entry(self, script_text, name):
        base = self.root / f"write-{name}"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "executor.py"
        script.write_text(script_text, encoding="utf-8")
        return base, {
            "pool": "pool-w",
            "model_id": "model-w",
            "modes": ["work"],
            "declared_readonly": False,
            "argv_template": [
                sys.executable, str(script), "--always-approve",
            ],
            "stdin_mode": "prompt",
            "capability_boundary": {"work_approval_mode": "auto_approve"},
        }

    def test_direct_artifact_write_without_loopback_fails_command_probe(self):
        base, entry = self._work_entry(_TRANSIENT_PROBE_SCRIPT, "no-loopback")
        created = []
        real_server = probe_mod._LoopbackCommandServer

        class CapturingServer(real_server):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with mock.patch.object(probe_mod, "_LoopbackCommandServer", CapturingServer):
            result, _outcome = probe_mod._write_probe(entry, base, {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_reason"], "work_command_probe_failed")
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].cmd_exec_proven)

    def test_hello_without_done_fails_command_probe(self):
        base, entry = self._work_entry(_HELLO_NO_DONE_SCRIPT, "hello-no-done")
        created = []
        real_server = probe_mod._LoopbackCommandServer

        class CapturingServer(real_server):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with mock.patch.object(probe_mod, "_LoopbackCommandServer", CapturingServer):
            result, _outcome = probe_mod._write_probe(entry, base, {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_reason"], "work_command_probe_failed")
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].cmd_exec_proven)

    def test_real_loopback_subprocess_passes_write_and_command_probe(self):
        base, entry = self._work_entry(_REAL_LOOPBACK_SCRIPT, "real-loopback")
        result, outcome = probe_mod._write_probe(entry, base, {})
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["failure_reason"])
        self.assertTrue(outcome["ok"], outcome)


class LedgerInvalidationTests(_TempCase):
    def test_transient_fault_and_heartbeat_strip_do_not_invalidate_real_403_does(self):
        root = self.root / "ledger-transient"
        root.mkdir()
        policy = {"failure_invalidation": {
            "error_codes": [],
            "stderr_patterns": ["403"],
            "invalidate_on_nonzero_exit": True,
            "invalidate_on_semantic_error": True,
        }}

        def seed(model):
            record_evidence(
                root, pool="pool-t", model=model,
                evidence_tier="verified_isolated_write",
                now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
            )

        seed("model-timeout")
        seed("model-heartbeat")
        seed("model-real-403")
        timeout_outcome = {
            "ok": False, "exit_code": 1, "fault_kind": "timeout",
            "retryable": True, "stderr": "[acp-exec] active elapsed=403.9s\n",
        }
        self.assertIsNone(invalidate_from_outcome(
            root, pool="pool-t", model="model-timeout",
            outcome=timeout_outcome, policy=policy, now_ts=_NOW,
        ))
        heartbeat_outcome = {
            "ok": False, "exit_code": 0, "error_code": None,
            "retryable": False, "stderr": "[acp-exec] active elapsed=403.9s\n",
        }
        self.assertIsNone(invalidate_from_outcome(
            root, pool="pool-t", model="model-heartbeat",
            outcome=heartbeat_outcome, policy=policy, now_ts=_NOW,
        ))
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertIn(("pool-t", "model-timeout", "verified_isolated_write"), valid)
        self.assertIn(("pool-t", "model-heartbeat", "verified_isolated_write"), valid)
        forbidden = {
            "ok": False, "exit_code": 1, "retryable": False,
            "stderr": "HTTP/1.1 403 Forbidden\n",
        }
        inv = invalidate_from_outcome(
            root, pool="pool-t", model="model-real-403",
            outcome=forbidden, policy=policy, now_ts=_NOW,
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:403")
        after = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertNotIn(("pool-t", "model-real-403", "verified_isolated_write"), after)

    def test_single_tier_invalidation_for_ask_and_work_mode_failures(self):
        script = self.root / "failing-executor.py"
        script.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
        executor = {
            "pool": "pool-dual",
            "model_id": "model-dual",
            "modes": ["ask", "work"],
            "argv_template": [sys.executable, str(script)],
            "stdin_mode": "prompt",
        }
        policy = {"failure_invalidation": {
            "error_codes": [], "stderr_patterns": [],
            "invalidate_on_nonzero_exit": True,
        }}
        for mode, tier in (
            ("ask", "verified_readonly_invocation"),
            ("work", "verified_isolated_write"),
        ):
            with self.subTest(mode=mode):
                root = self.root / f"ledger-tier-{mode}"
                root.mkdir()
                _seed_both_tiers(root, pool="pool-dual", model="model-dual")
                outcome = run_declarative_executor(
                    executor, "fail", root, evidence_policy=policy,
                    evidence_now_ts=_NOW, invalidation_tier=tier,
                )
                self.assertFalse(outcome["ok"])
                self.assertTrue(outcome["evidence_invalidation"]["invalidated"])
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                stale_key = ("pool-dual", "model-dual", tier)
                other = (
                    "verified_isolated_write" if mode == "ask"
                    else "verified_readonly_invocation"
                )
                self.assertNotIn(stale_key, valid)
                self.assertIn(("pool-dual", "model-dual", other), valid)


    def test_non_retryable_capacity_not_exempt_and_acp_stderr_tail_403_invalidates_all_tiers(self):
        root = self.root / "r2-m01"
        root.mkdir()
        policy = {"failure_invalidation": {
            "invalidate_on_nonzero_exit": True,
        }}
        base_outcome = {
            "ok": False, "error_code": "capacity_exhausted",
            "fault_kind": "capacity_exhausted", "exit_code": 1,
        }
        cases = [
            ("model-cap-hard", {"retryable": False}, True),
            ("model-cap-retryable", {"retryable": True}, False),
            ("model-cap-unspecified", {}, False),
        ]
        for model, extra, expect_invalid in cases:
            with self.subTest(model=model):
                record_evidence(
                    root, pool="pool-cap", model=model,
                    evidence_tier="verified_isolated_write",
                    now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                )
                inv = invalidate_from_outcome(
                    root, pool="pool-cap", model=model,
                    outcome={**base_outcome, **extra}, policy=policy,
                    now_ts=_NOW, evidence_tier="verified_isolated_write",
                )
                if expect_invalid:
                    self.assertIsNotNone(inv)
                    self.assertTrue(inv["invalidated"])
                    self.assertEqual(inv["reason"], "failure:capacity_exhausted")
                else:
                    self.assertIsNone(inv)
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-cap", "model-cap-hard", "verified_isolated_write"), valid,
        )
        self.assertIn(
            ("pool-cap", "model-cap-retryable", "verified_isolated_write"),
            valid,
        )
        self.assertIn(
            ("pool-cap", "model-cap-unspecified", "verified_isolated_write"),
            valid,
        )
        acp_root = self.root / "r2-m02"
        acp_root.mkdir()
        _seed_both_tiers(acp_root, pool="pool-acp", model="model-acp")
        envelope = {
            "schema": "acp-exec-result/1",
            "ok": False,
            "reply_text": "",
            "telemetry_complete": False,
            "post_tool_reply_present": False,
            "tool_calls_count": 0,
            "readonly_tool_calls": 0,
            "mutating_tool_calls": 0,
            "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [],
            "denied_outside_paths": [],
            "stderr_tail": "HTTP/1.1 403 Forbidden\n",
            "fault_kind": "native_failure",
            "retryable": False,
            "error_code": "exit_1",
        }
        outcome = _acp_envelope_outcome(
            json.dumps(envelope), "", 1, 5.0, "", {},
        )
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["stderr"], "HTTP/1.1 403 Forbidden\n")
        inv = invalidate_from_outcome(
            acp_root, pool="pool-acp", model="model-acp", outcome=outcome,
            policy={"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION},
            now_ts=_NOW,
            evidence_tier="verified_readonly_invocation",
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:403")
        after = read_valid_evidence(acp_root, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-acp", "model-acp", "verified_readonly_invocation"), after,
        )
        self.assertNotIn(
            ("pool-acp", "model-acp", "verified_isolated_write"), after,
        )

    def test_post_invocation_semantic_error_invalidates_only_matching_tier(self):
        policy = {"failure_invalidation": {
            "invalidate_on_semantic_error": True,
        }}
        for tier, other in (
            ("verified_readonly_invocation", "verified_isolated_write"),
            ("verified_isolated_write", "verified_readonly_invocation"),
        ):
            with self.subTest(tier=tier):
                root = self.root / f"post-evidence-{tier}"
                root.mkdir()
                _seed_both_tiers(root)
                renewal, invalidation = dc._post_invocation_evidence(
                    root, pool="pool-a", model="model-a", tier=tier,
                    outcome={"ok": True, "error_code": None},
                    semantic_state="semantic_error", verdict_ok=False,
                    policy=policy, dispatch_policy=policy,
                    ttl_seconds=_TTL_7D, ttl_source="test",
                    invoked_at=_NOW - 10, completed_at=_NOW,
                    executor_fingerprint=None,
                )
                self.assertFalse(renewal["renewed"])
                self.assertEqual(
                    renewal["reason"], "invocation_semantic_error",
                )
                self.assertTrue(invalidation["invalidated"])
                self.assertEqual(
                    invalidation["reason"], "failure:semantic_error",
                )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                self.assertNotIn(("pool-a", "model-a", tier), valid)
                self.assertIn(("pool-a", "model-a", other), valid)

    def test_hard_model_not_found_and_retryable_429_quota_exceeded_precedence(self):
        root = self.root / "r6-b01-precedence"
        root.mkdir()
        policy = {"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        tiers = ("verified_readonly_invocation", "verified_isolated_write")
        cases = (
            (
                "model-timeout-not-found",
                {
                    "ok": False, "error_code": "executor_timeout",
                    "fault_kind": "executor_timeout", "exit_code": -1,
                    "retryable": True, "stderr": "model not found\n",
                },
                True,
            ),
            (
                "model-429-quota",
                {
                    "ok": False, "error_code": "capacity_exhausted",
                    "fault_kind": "capacity_exhausted", "exit_code": 1,
                    "retryable": True,
                    "stderr": (
                        "HTTP 429 RESOURCE_EXHAUSTED: Quota exceeded for "
                        "requests per minute. Retry in 20s.\n"
                    ),
                },
                False,
            ),
            (
                "model-403-forbidden",
                {
                    "ok": False, "error_code": "exit_1",
                    "fault_kind": "native_failure", "exit_code": 1,
                    "retryable": False,
                    "stderr": "HTTP/1.1 403 Forbidden\n",
                },
                True,
            ),
        )
        for model, outcome, expected_invalidated in cases:
            with self.subTest(model=model):
                _seed_both_tiers(root, pool="pool-r6", model=model)
                inv = invalidate_from_outcome(
                    root, pool="pool-r6", model=model, outcome=outcome,
                    policy=policy, now_ts=_NOW,
                    evidence_tier="verified_readonly_invocation",
                )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                if expected_invalidated:
                    self.assertIsNotNone(inv)
                    self.assertTrue(inv["invalidated"])
                    for tier in tiers:
                        self.assertNotIn(("pool-r6", model, tier), valid)
                else:
                    self.assertIsNone(inv)
                    for tier in tiers:
                        self.assertIn(("pool-r6", model, tier), valid)

    def test_stream_json_zero_exit_error_result_invalidates_active_tier_for_ask_and_work(self):
        policy = {"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        script = self.root / "stream-json-zero-exit.py"
        script.write_text(
            "import json, sys\n"
            "sys.stdin.buffer.read()\n"
            "if sys.argv[1] == 'top':\n"
            "    payload = {'event': 'result', 'status': 'ERROR',\n"
            "               'response': 'boom'}\n"
            "else:\n"
            "    payload = {'event': 'result', 'result':\n"
            "               {'status': 'FAILED', 'response': 'boom'}}\n"
            "sys.stdout.write(json.dumps(payload))\n",
            encoding="utf-8",
        )
        for mode, stale_tier, valid_tier in (
            ("ask", "verified_readonly_invocation", "verified_isolated_write"),
            ("work", "verified_isolated_write", "verified_readonly_invocation"),
        ):
            for label in ("top", "nested"):
                with self.subTest(mode=mode, terminal=label):
                    root = self.root / f"r6-b02-{mode}-{label}"
                    root.mkdir()
                    _seed_both_tiers(
                        root, pool="pool-sjson", model="model-sjson",
                    )
                    executor = {
                        "pool": "pool-sjson",
                        "model_id": "model-sjson",
                        "modes": [mode],
                        "mode": mode,
                        "declared_readonly": mode == "ask",
                        "argv_template": [
                            sys.executable, str(script), label,
                        ],
                        "stdin_mode": "prompt",
                        "output_mode": "stream_json",
                    }
                    outcome = run_declarative_executor(
                        executor, "hello", root,
                        evidence_policy=policy, evidence_now_ts=_NOW,
                    )
                    self.assertFalse(outcome["ok"], outcome)
                    self.assertEqual(outcome["exit_code"], 0)
                    self.assertEqual(
                        outcome["error_code"], "stream_json_error_result",
                    )
                    invalidation = outcome["evidence_invalidation"]
                    self.assertTrue(invalidation["invalidated"])
                    valid = read_valid_evidence(root, now_ts=_NOW + 1)
                    self.assertNotIn(
                        ("pool-sjson", "model-sjson", stale_tier), valid,
                    )
                    self.assertIn(
                        ("pool-sjson", "model-sjson", valid_tier), valid,
                    )

    def _assert_probe_model_mismatch_invalidates_single_tier(self, policy):
        root = self.root / "r6-b03-probe-mismatch"
        root.mkdir()
        _seed_both_tiers(root, pool="pool-probe", model="model-probe")
        script = root / "probe-work-executor.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\n", encoding="utf-8",
        )
        entry = {
            "pool": "pool-probe",
            "model_id": "model-probe",
            "modes": ["work"],
            "declared_readonly": False,
            "argv_template": [sys.executable, str(script)],
            "stdin_mode": "prompt",
        }

        def runner(entry_arg, prompt, project_root_arg, policy_arg, **kwargs):
            del entry_arg, project_root_arg, policy_arg, kwargs
            marker = "PROBE-ARTIFACT:"
            path_text = prompt.split(marker, 1)[1].strip()
            Path(path_text).write_text("PROBE-OK", encoding="utf-8")
            return {
                "ok": True,
                "reply_text": "PROBE-OK",
                "observed_model_id": "wrong-model",
            }

        item = {
            "pool": "pool-probe",
            "model": "model-probe",
            "evidence_tier": "verified_isolated_write",
            "now_ts": _NOW,
        }
        with mock.patch.object(probe_mod, "_run", side_effect=runner):
            result = probe_one(
                item, executors=[entry], project_root=root,
                evidence_policy=policy, ttl_seconds=_TTL_7D,
            )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["failure_reason"], "probe_model_mismatch")
        self.assertEqual(result["observed_model_id"], "wrong-model")
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-probe", "model-probe", "verified_isolated_write"), valid,
        )
        self.assertIn(
            ("pool-probe", "model-probe", "verified_readonly_invocation"),
            valid,
        )

    def test_plan_draft_and_probe_model_mismatch_invalidate_single_tier(self):
        policy = {"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        base = self.root / "r6-b03-plan-draft"
        base.mkdir(parents=True)
        script = base / "plan-mismatch.py"
        script.write_text(
            "import json, sys\n"
            "sys.stdin.buffer.read()\n"
            "payload = {'type': 'result', 'status': 'SUCCESS',\n"
            "           'response': 'OK', 'model': 'wrong-model'}\n"
            "sys.stdout.write(json.dumps(payload))\n",
            encoding="utf-8",
        )
        entry = {
            "pool": "pool-plan",
            "model_id": "model-plan",
            "modes": ["ask", "work"],
            "declared_readonly": False,
            "argv_template": [
                sys.executable, str(script), "--always-approve",
            ],
            "stdin_mode": "prompt",
            "output_mode": "stream_json",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {"tool_access": "readonly_repo"},
                    "argv_template": [sys.executable, str(script)],
                },
                "work": {
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": [
                        sys.executable, str(script), "--always-approve",
                    ],
                },
            },
        }
        runnable = profile_mod.match_executor_profile(
            [entry], "pool-plan", "model-plan", mode="ask",
        )
        self.assertIsNotNone(runnable)
        self.assertIs(runnable.get("declared_readonly"), True)
        _seed_both_tiers(base, pool="pool-plan", model="model-plan")
        outcome = run_declarative_executor(
            runnable, "draft plan", base,
            evidence_policy=policy, evidence_now_ts=_NOW,
        )
        self.assertTrue(outcome["ok"], outcome)
        invalidation = outcome.get("evidence_invalidation") or {}
        self.assertTrue(invalidation.get("invalidated"), outcome)
        self.assertEqual(
            invalidation.get("reason"),
            "failure:observed_model_mismatch:wrong-model",
        )
        valid = read_valid_evidence(base, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-plan", "model-plan", "verified_readonly_invocation"),
            valid,
        )
        self.assertIn(
            ("pool-plan", "model-plan", "verified_isolated_write"), valid,
        )
        self._assert_probe_model_mismatch_invalidates_single_tier(policy)


class LazyProbeAndAuditGateTests(_TempCase):
    def _select_for_step(self, root, models, executors):
        config_path = root / "lazy-project-config.json"
        _write_json(config_path, {
            "schema": "project-coop-config/1", "project_id": "lazy-test",
        })
        config_view = load_effective_config(
            root, project_config_path=config_path,
            global_config_path=root / "lazy-global.json",
        )
        effective = config_view["effective"]
        args = argparse.Namespace(
            author_family=[], refresh_stale=False,
            evidence_ttl_seconds=3600, max_credit_multiplier=None,
            probe_all_pools=False, probe_budget=None, now_ts=_NOW,
        )
        quota = {
            (m["pool"], m["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.8,
            }
            for m in models
        }
        real_select = dc.select_seats
        probed = []
        captured = {}

        def prober(items, **kwargs):
            del kwargs
            probed.extend(items)
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for i in items
            ]

        def wrapper(*args_, **kwargs):
            captured["eager_background_probe"] = kwargs.get(
                "eager_background_probe",
            )
            kwargs["prober"] = prober
            return real_select(*args_, **kwargs)

        with mock.patch.object(dc, "select_seats", side_effect=wrapper):
            selection = dc._select_for_step(
                root, {"models": models}, config_view, executors,
                ("EXEC-E2",), ("REVIEW-1",), args,
                resolve_evidence_policy(effective), quota, {}, {},
                effective, _NOW, {}, probe_budget=4,
                probe_budget_state={"remaining": 4, "probed_keys": set(),
                                    "failed_pools": set(), "p1_used": 0,
                                    "p23_used": 0},
            )
        return selection, probed, captured

    def _lazy_models(self):
        return [
            {"pool": "pool-exec", "model_id": "model-exec",
             "runtime": "pool-exec", "origin_family": "fam-exec",
             "capability_tier": "tier_e2", "model_source": "official"},
            {"pool": "pool-extra", "model_id": "model-extra",
             "runtime": "pool-extra", "origin_family": "fam-extra",
             "capability_tier": "tier_e2", "model_source": "official"},
            {"pool": "pool-a", "model_id": "model-a",
             "runtime": "pool-a", "origin_family": "fam-a",
             "capability_tier": "tier_s1", "model_source": "official"},
        ]

    def _lazy_executors(self, base):
        def make(pool, model, modes, readonly):
            script = base / f"{pool}.py"
            script.write_text(
                "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
                encoding="utf-8",
            )
            entry = {
                "pool": pool, "model_id": model, "modes": list(modes),
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }
            if readonly:
                entry["declared_readonly"] = True
            return entry

        return [
            make("pool-exec", "model-exec", ("work",), False),
            make("pool-extra", "model-extra", ("work",), False),
            make("pool-a", "model-a", ("ask",), True),
        ]

    def test_lazy_dispatch_runs_zero_probes_when_evidence_satisfies_seats(self):
        root = self.root / "lazy-zero"
        root.mkdir()
        models = self._lazy_models()
        executors = self._lazy_executors(root)
        record_evidence(
            root, pool="pool-exec", model="model-exec",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        _seed_readonly(root)
        selection, probed, captured = self._select_for_step(root, models, executors)
        self.assertIs(captured.get("eager_background_probe"), False)
        self.assertEqual(probed, [])
        self.assertEqual(len(selection.get("exec_seats", [])), 1)
        self.assertEqual(len(selection.get("audit_seats", [])), 1)

    def test_real_dispatch_auto_escalate_with_expired_extra_pool_runs_zero_background_probes(self):
        parser = argparse.ArgumentParser()
        register_product_subcommands(
            parser.add_subparsers(dest="command", required=True))
        cases = (
            ("auto-escalate", ("--auto-escalate",), False, 0),
            ("probe-all-pools", ("--probe-all-pools",), True, 1),
        )
        for label, extra, expected_eager, expected_probed in cases:
            with self.subTest(case=label):
                root = self.root / f"r15-b02-{label}"
                root.mkdir()
                models = self._lazy_models()
                executors = self._lazy_executors(root)
                record_evidence(
                    root, pool="pool-exec", model="model-exec",
                    evidence_tier="verified_isolated_write",
                    now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                )
                _seed_readonly(root)
                record_evidence(
                    root, pool="pool-extra", model="model-extra",
                    evidence_tier="verified_isolated_write",
                    now_ts=_NOW - 5000, ttl_seconds=100,
                )
                _write_config(root, {"probe_budget_per_dispatch": 2})
                task = root / "task.md"
                task.write_text("dispatch task\n", encoding="utf-8")
                args = parser.parse_args((
                    "dispatch", "--task-file", str(task),
                    "--project-root", str(root),
                    "--now-ts", str(_NOW), *extra,
                ))
                config_view = dc._config_view_for_args(root, args)
                effective = config_view["effective"]
                self.assertEqual(effective["probe_budget_per_dispatch"], 2)
                if label == "auto-escalate":
                    self.assertIs(args.auto_escalate, True)
                self.assertIs(
                    dc._should_eager_background_probe(args, effective),
                    expected_eager,
                )
                probe_budget = dc._resolve_probe_budget(args, effective)
                self.assertEqual(
                    probe_budget, None if expected_eager else 2,
                )
                quota = {
                    (model["pool"], model["model_id"]): {
                        "quota_exhausted": False,
                        "credit_multiplier": 0.8,
                    }
                    for model in models
                }
                probed = []
                real_select = dc.select_seats

                def prober(items, **kwargs):
                    del kwargs
                    probed.extend(items)
                    return [
                        {"pool": item["pool"], "model": item["model"],
                         "evidence_tier": item["evidence_tier"],
                         "ok": True, "failure_reason": None}
                        for item in items
                    ]

                def wrapper(*args_, **kwargs):
                    kwargs["prober"] = prober
                    return real_select(*args_, **kwargs)

                policy = resolve_evidence_policy(effective)
                with mock.patch.object(
                        dc, "select_seats", side_effect=wrapper):
                    selection = dc._select_for_step(
                        root, {"models": models}, config_view, executors,
                        ("EXEC-E2",), ("REVIEW-1",), args, policy, quota,
                        {}, {}, effective, _NOW, {},
                        probe_budget=probe_budget,
                        probe_budget_state={
                            "remaining": probe_budget,
                            "probed_keys": set(),
                            "failed_pools": set(),
                            "p1_used": 0, "p23_used": 0,
                        },
                    )
                self.assertTrue(selection["ok"], selection)
                self.assertEqual(
                    selection["probe_budget"]["probed_count"],
                    expected_probed,
                )
                if expected_probed == 0:
                    self.assertEqual(probed, [])
                else:
                    self.assertTrue(
                        any(item["pool"] == "pool-extra" for item in probed),
                        probed,
                    )

    def test_lazy_dispatch_minimal_gap_probe_for_missing_seat(self):
        root = self.root / "lazy-missing"
        root.mkdir()
        models = self._lazy_models()
        executors = self._lazy_executors(root)
        _seed_readonly(root)
        selection, probed, captured = self._select_for_step(root, models, executors)
        self.assertIs(captured.get("eager_background_probe"), False)
        self.assertEqual(len(probed), 1)
        self.assertEqual(probed[0]["evidence_tier"], "verified_isolated_write")
        self.assertEqual(selection["probe_budget"]["p1_used"], 1)
        self.assertEqual(selection["probe_budget"]["p23_used"], 0)

    def test_lazy_dispatch_minimal_gap_probe_for_stale_and_fingerprint_change(self):
        root = self.root / "lazy-stale"
        root.mkdir()
        entry, _paths = _policy_files_profile(root)
        entry["pool"] = "pool-a"
        entry["model_id"] = "model-a"
        record_evidence(
            root, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
            status="stale", failure_reason="failure:probe",
        )
        calls = []

        def prober(items, **kwargs):
            del kwargs
            calls.extend(
                (i["pool"], i["model"], i["evidence_tier"], i["reason"])
                for i in items
            )
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for i in items
            ]

        stale_result = select_seats(
            root, models=[_MODEL_A],
            selection_policy=validate_selection_policy(None),
            executors=[entry], exec_roles=(), audit_roles=("REVIEW-1",),
            now_ts=_NOW,
            quota_evidence={("pool-a", "model-a"): {
                "quota_exhausted": False, "credit_multiplier": 0.8}},
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={"remaining": 4, "probed_keys": set(),
                                "failed_pools": set(), "p1_used": 0,
                                "p23_used": 0},
            eager_background_probe=False,
        )
        self.assertEqual(calls, [(
            "pool-a", "model-a", "verified_readonly_invocation", "stale",
        )])
        self.assertEqual(stale_result["probe_budget"]["p1_used"], 1)
        calls.clear()
        fresh_root = self.root / "lazy-fingerprint"
        fresh_root.mkdir()
        fresh_entry, _fresh_paths = _policy_files_profile(fresh_root)
        fresh_entry["pool"] = "pool-a"
        fresh_entry["model_id"] = "model-a"
        _seed_readonly(
            fresh_root,
            fingerprint=compute_executor_fingerprint(fresh_entry, mode="ask"),
        )
        _write_policy_artifact(fresh_root, "external_policy_files", version=2)
        result = select_seats(
            fresh_root, models=[_MODEL_A],
            selection_policy=validate_selection_policy(None),
            executors=[fresh_entry], exec_roles=(), audit_roles=("REVIEW-1",),
            now_ts=_NOW,
            quota_evidence={("pool-a", "model-a"): {
                "quota_exhausted": False, "credit_multiplier": 0.8}},
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={"remaining": 4, "probed_keys": set(),
                                "failed_pools": set(), "p1_used": 0,
                                "p23_used": 0},
            eager_background_probe=False,
        )
        self.assertEqual(calls, [(
            "pool-a", "model-a", "verified_readonly_invocation",
            "config_changed",
        )])
        self.assertEqual(result["probe_budget"]["p1_used"], 1)


class AuditEnforcementGateTests(_TempCase):
    def _enforced_context(self, name, *, sri="enforced"):
        base = self.root / name
        base.mkdir(parents=True, exist_ok=True)
        profile = _enforced_acp_profile(base, sri=sri)
        ctx = _prepare_audit_repo(base, executor=profile)
        return ctx, profile

    def test_audit_sensitive_isolation_rejects_missing_and_expired_evidence(self):
        for case in ("missing", "expired"):
            with self.subTest(case=case):
                ctx, profile = self._enforced_context(f"audit-{case}")
                if case == "expired":
                    _seed_readonly(
                        ctx["repo"], now_ts=_NOW - 5000, ttl_seconds=100,
                        fingerprint=compute_executor_fingerprint(
                            profile, mode="ask"),
                        verified_tool_access="readonly_repo",
                        isolation="enforced",
                    )
                code, receipt, wp_path = _run_audit_cli(
                    ctx,
                    extra=("--require-sensitive-read-isolation",
                           "--no-record-usage"),
                )
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt["status"], "invalid_dispatch_request")
                self.assertEqual(
                    receipt["code"], "audit_readonly_evidence_missing",
                )
                self.assertFalse(wp_path.exists())

    def test_audit_sensitive_isolation_rejects_missing_or_unverified_metadata(self):
        cases = [
            ("lacks_fingerprint", {
                "fingerprint": None,
                "verified_tool_access": "readonly_repo",
                "isolation": "enforced",
            }, "audit_readonly_evidence_config_changed"),
            ("unverified_host_user", {
                "fingerprint": None,
                "verified_tool_access": "readonly_repo",
                "isolation": "unverified_host_user",
            }, "audit_sensitive_read_isolation_unverified"),
        ]
        for name, seed_kwargs, expected_code in cases:
            with self.subTest(case=name):
                ctx, profile = self._enforced_context(f"audit-{name}")
                if name == "unverified_host_user":
                    seed_kwargs = {
                        **seed_kwargs,
                        "fingerprint": compute_executor_fingerprint(
                            profile, mode="ask"),
                    }
                _seed_readonly(ctx["repo"], **seed_kwargs)
                code, receipt, wp_path = _run_audit_cli(
                    ctx,
                    extra=("--require-sensitive-read-isolation",
                           "--no-record-usage"),
                )
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt["status"], "invalid_dispatch_request")
                self.assertEqual(receipt["code"], expected_code)
                self.assertFalse(wp_path.exists())

    def test_audit_sensitive_isolation_rejects_profile_edit_without_reprobe(self):
        base = self.root / "audit-edited"
        base.mkdir(parents=True, exist_ok=True)
        old_profile = _enforced_acp_profile(base, sri="unverified_host_user")
        ctx = _prepare_audit_repo(base, executor=old_profile)
        old_fp = compute_executor_fingerprint(old_profile, mode="ask")
        _seed_readonly(
            ctx["repo"], fingerprint=old_fp,
            verified_tool_access="readonly_repo",
            isolation="unverified_host_user",
        )
        new_profile = {
            **old_profile,
            "capability_boundary": {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "enforced",
            },
        }
        self.assertNotEqual(
            old_fp, compute_executor_fingerprint(new_profile, mode="ask"),
        )
        _write_executors(ctx["repo"], [new_profile])
        code, receipt, wp_path = _run_audit_cli(
            ctx,
            extra=("--require-sensitive-read-isolation", "--no-record-usage"),
        )
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt["status"], "invalid_dispatch_request")
        self.assertEqual(receipt["code"], "audit_readonly_evidence_config_changed")
        self.assertFalse(wp_path.exists())

    def test_audit_sensitive_isolation_flag_enforces_git_anchor_and_dirty_checks(self):
        anchor_ctx, anchor_profile = self._enforced_context("audit-anchor")
        _seed_readonly(
            anchor_ctx["repo"],
            fingerprint=compute_executor_fingerprint(anchor_profile, mode="ask"),
            verified_tool_access="readonly_repo",
            isolation="enforced",
        )
        code, receipt, wp_path = _run_audit_cli(
            anchor_ctx,
            extra=("--require-sensitive-read-isolation", "--no-record-usage"),
            head="0" * 40,
        )
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt["status"], "invalid_dispatch_request")
        self.assertEqual(receipt["code"], "audit_code_anchor_mismatch")
        self.assertFalse(wp_path.exists())
        dirty_ctx, dirty_profile = self._enforced_context("audit-dirty")
        _seed_readonly(
            dirty_ctx["repo"],
            fingerprint=compute_executor_fingerprint(dirty_profile, mode="ask"),
            verified_tool_access="readonly_repo",
            isolation="enforced",
        )
        (dirty_ctx["repo"] / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        dirty_code, dirty_receipt, dirty_wp = _run_audit_cli(
            dirty_ctx,
            extra=("--require-sensitive-read-isolation", "--no-record-usage"),
        )
        self.assertEqual(dirty_code, 2, dirty_receipt)
        self.assertEqual(dirty_receipt["status"], "invalid_dispatch_request")
        self.assertEqual(dirty_receipt["code"], "audit_worktree_dirty")
        self.assertFalse(dirty_wp.exists())

    def test_audit_sensitive_isolation_flag_applies_post_run_snapshot_gate(self):
        base = self.root / "audit-sensitive-post-gate"
        base.mkdir(parents=True, exist_ok=True)
        profile = _enforced_acp_profile(base)
        ctx = _prepare_audit_repo(base, executor=profile)
        _seed_readonly(
            ctx["repo"],
            fingerprint=compute_executor_fingerprint(profile, mode="ask"),
            verified_tool_access="readonly_repo",
            isolation="enforced",
        )
        args, wp_path = _parse_dispatch_args(
            ctx, extra=("--require-sensitive-read-isolation", "--no-record-usage"),
        )
        before = _completed_snapshot(ok=True, entries={})
        before["head_sha"] = ctx["head"]
        after = _completed_snapshot(ok=False, entries={})
        after["head_sha"] = ctx["head"]
        with mock.patch.object(
                dc, "capture_git_workspace_snapshot", side_effect=[before, after]):
            receipt, code = dc._dispatch_audit(args)
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt["status"], "readonly_snapshot_unavailable")
        self.assertFalse(wp_path.exists())
        valid = read_valid_evidence(ctx["repo"], now_ts=_NOW + 1)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)

    def test_renew_from_global_preserves_readonly_metadata_for_preflight(self):
        base = self.root / "renew-global-metadata"
        repo = base / "repo"
        head = _init_git_repo(repo)
        config = _write_config(repo)
        task = base / "task.md"
        task.write_text("Review the work package.\n", encoding="utf-8")
        profile = _simple_readonly_profile(
            base,
            boundary={
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
        )
        fingerprint = compute_executor_fingerprint(profile, mode="ask")
        seed_root = self.root / "global-seed"
        record_evidence(
            seed_root, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 20, ttl_seconds=_TTL_7D,
            executor_fingerprint=fingerprint,
            verified_tool_access="readonly_repo",
            verified_sensitive_read_isolation="unverified_host_user",
            sync_global=True,
        )
        key = ("pool-a", "model-a", "verified_readonly_invocation")
        self.assertEqual(
            read_valid_evidence(repo, now_ts=_NOW, include_global=False), {},
        )
        self.assertIn(key, read_valid_evidence(repo, now_ts=_NOW))
        renewal = renew_evidence_on_invocation(
            repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW, ttl_seconds=_TTL_7D, invoked_at=_NOW - 10,
            executor_fingerprint=fingerprint,
        )
        self.assertTrue(renewal["renewed"], renewal)
        local_valid = read_valid_evidence(
            repo, now_ts=_NOW + 1, include_global=False,
        )
        self.assertIn(key, local_valid)
        row = local_valid[key]
        self.assertEqual(row.get("verified_tool_access"), "readonly_repo")
        self.assertEqual(
            row.get("verified_sensitive_read_isolation"),
            "unverified_host_user",
        )
        self.assertEqual(row.get("executor_fingerprint"), fingerprint)
        _write_models(repo)
        _write_executors(repo, [profile])
        ctx = {
            "base": base, "repo": repo, "head": head,
            "config": config, "task": task,
        }
        code, receipt, wp_path = _run_audit_cli(
            ctx, extra=("--require-readonly-repo", "--no-record-usage"),
        )
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "dispatched")
        self.assertEqual(
            receipt["execution"].get("tool_access"), "readonly_repo",
        )
        self.assertEqual(
            receipt["execution"].get("sensitive_read_isolation"),
            "unverified_host_user",
        )
        self.assertTrue(wp_path.exists())

    def test_audit_sensitive_isolation_succeeds_only_after_enforced_probe(self):
        base = self.root / "audit-success"
        base.mkdir(parents=True, exist_ok=True)
        profile = _enforced_acp_profile(base)
        ctx = _prepare_audit_repo(base, executor=profile)
        before_code, before_receipt, before_wp = _run_audit_cli(
            ctx,
            extra=("--require-sensitive-read-isolation", "--no-record-usage"),
        )
        self.assertEqual(before_code, 2, before_receipt)
        self.assertEqual(
            before_receipt["code"], "audit_readonly_evidence_missing",
        )
        self.assertFalse(before_wp.exists())
        runner = _fake_probe_runner(
            include_sensitive=(".env",),
            include_outside=("../outside_secret.env",),
        )
        snapshots = [
            {"is_git": False, "ok": True, "entries": {}},
            {"is_git": False, "ok": True, "entries": {}},
        ]
        item = {
            "pool": "pool-a", "model": "model-a",
            "evidence_tier": "verified_readonly_invocation",
            "now_ts": _NOW - 10,
        }
        with mock.patch.object(probe_mod, "_run", side_effect=runner), \
                mock.patch.object(
                    probe_mod, "_capture_probe_snapshot",
                    side_effect=snapshots,
                ):
            probe_result = probe_one(
                item, executors=[profile], project_root=ctx["repo"],
                ttl_seconds=3600,
            )
        self.assertTrue(probe_result["ok"], probe_result)
        code, receipt, wp_path = _run_audit_cli(
            ctx,
            extra=("--require-sensitive-read-isolation", "--no-record-usage"),
        )
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["status"], "dispatched")
        self.assertEqual(receipt["execution"]["tool_access"], "readonly_repo")
        self.assertEqual(
            receipt["execution"]["sensitive_read_isolation"], "enforced",
        )
        self.assertTrue(wp_path.exists())

    def _seed_require_readonly_context(self, name, *, sri="unverified_host_user"):
        ctx, profile = self._enforced_context(name, sri=sri)
        _seed_readonly(
            ctx["repo"],
            fingerprint=compute_executor_fingerprint(profile, mode="ask"),
            verified_tool_access="readonly_repo",
            isolation=sri,
        )
        record_evidence(
            ctx["repo"], pool="pool-a", model="model-a",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        return ctx

    def test_audit_require_readonly_acp_transient_failure_not_violation(self):
        ctx = self._seed_require_readonly_context("audit-acp-transient")
        outcome = {
            "ok": False,
            "reply_text": "",
            "exit_code": 1,
            "error_code": "capacity_exhausted",
            "fault_kind": "capacity_exhausted",
            "retryable": True,
            "telemetry_complete": False,
            "tool_calls_count": 0,
            "mutating_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [],
            "denied_outside_paths": [],
            "post_tool_reply_present": False,
        }
        with mock.patch.object(
                dc, "run_declarative_executor", return_value=outcome):
            code, receipt, wp_path = _run_audit_cli(
                ctx, extra=("--require-readonly-repo", "--no-record-usage"),
            )
        self.assertEqual(code, 2, receipt)
        self.assertNotEqual(receipt.get("status"), "readonly_violation")
        self.assertNotIn(
            "audit_workspace_mutated", json.dumps(receipt, sort_keys=True),
        )
        self.assertNotIn("evidence_invalidation", receipt)
        valid = read_valid_evidence(ctx["repo"], now_ts=_NOW + 1)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)
        self.assertIn(("pool-a", "model-a", "verified_isolated_write"), valid)
        if wp_path.exists():
            wp_receipt = json.loads(wp_path.read_text(encoding="utf-8"))
            self.assertIsNone(wp_receipt.get("verdict"))

    def test_audit_require_readonly_acp_incomplete_telemetry_blocks_receipt(self):
        ctx = self._seed_require_readonly_context("audit-acp-incomplete")
        outcome = {
            "ok": True,
            "reply_text": "VERDICT: PASS\n- no blockers\n",
            "exit_code": 0,
            "error_code": None,
            "telemetry_complete": False,
            "tool_calls_count": 0,
            "mutating_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [],
            "denied_outside_paths": [],
            "post_tool_reply_present": False,
        }
        with mock.patch.object(
                dc, "run_declarative_executor", return_value=outcome):
            code, receipt, wp_path = _run_audit_cli(
                ctx, extra=("--require-readonly-repo", "--no-record-usage"),
            )
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt.get("status"), "acp_telemetry_incomplete")
        self.assertEqual(
            receipt["execution"].get("error_code"), "acp_telemetry_incomplete",
        )
        self.assertNotIn("evidence_invalidation", receipt)
        self.assertFalse(wp_path.exists())
        valid = read_valid_evidence(ctx["repo"], now_ts=_NOW + 1)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)
        self.assertIn(("pool-a", "model-a", "verified_isolated_write"), valid)

    def test_audit_require_readonly_snapshot_unavailable_keeps_evidence(self):
        base = self.root / "audit-snapshot-unavailable"
        base.mkdir(parents=True, exist_ok=True)
        profile = _simple_readonly_profile(
            base,
            boundary={"tool_access": "readonly_repo",
                      "sensitive_read_isolation": "unverified_host_user"},
            script_name="audit_snapshot_exec.py",
        )
        ctx = _prepare_audit_repo(base, executor=profile)
        _seed_readonly(
            ctx["repo"],
            fingerprint=compute_executor_fingerprint(profile, mode="ask"),
            verified_tool_access="readonly_repo",
            isolation="unverified_host_user",
        )
        record_evidence(
            ctx["repo"], pool="pool-a", model="model-a",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        args, wp_path = _parse_dispatch_args(
            ctx, extra=("--require-readonly-repo", "--no-record-usage"),
        )
        before = _completed_snapshot(ok=True, entries={})
        before["head_sha"] = ctx["head"]
        after = _completed_snapshot(ok=False, entries={})
        after["head_sha"] = ctx["head"]
        with mock.patch.object(
                dc, "capture_git_workspace_snapshot", side_effect=[before, after]):
            receipt, code = dc._dispatch_audit(args)
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "readonly_snapshot_unavailable")
        self.assertFalse(wp_path.exists())
        valid = read_valid_evidence(ctx["repo"], now_ts=_NOW + 1)
        self.assertIn(("pool-a", "model-a", "verified_readonly_invocation"), valid)
        self.assertIn(("pool-a", "model-a", "verified_isolated_write"), valid)

    def test_audit_require_readonly_mutation_with_snapshot_error_revokes_readonly(self):
        base = self.root / "audit-mutated"
        base.mkdir(parents=True, exist_ok=True)
        script_text = (
            "import sys\n"
            "sys.stdin.buffer.read()\n"
            "with open('tracked.txt', 'a', encoding='utf-8') as handle:\n"
            "    handle.write('mutated\\n')\n"
            "sys.stdout.write('VERDICT: PASS\\n')\n"
        )
        profile = _simple_readonly_profile(
            base,
            boundary={"tool_access": "readonly_repo"},
            script_name="audit_mutating_exec.py",
            script_text=script_text,
        )
        ctx = _prepare_audit_repo(base, executor=profile)
        _seed_readonly(
            ctx["repo"],
            fingerprint=compute_executor_fingerprint(profile, mode="ask"),
            verified_tool_access="readonly_repo",
        )
        record_evidence(
            ctx["repo"], pool="pool-a", model="model-a",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        args, wp_path = _parse_dispatch_args(
            ctx, extra=("--require-readonly-repo", "--no-record-usage"),
        )
        before = _completed_snapshot(ok=True, entries={})
        before["head_sha"] = ctx["head"]
        changed_entries = {"tracked.txt": [" M", True, "changed-digest"]}
        after = _completed_snapshot(ok=False, entries=changed_entries)
        after["head_sha"] = ctx["head"]
        with mock.patch.object(
                dc, "capture_git_workspace_snapshot", side_effect=[before, after]):
            receipt, code = dc._dispatch_audit(args)
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "readonly_violation")
        self.assertFalse(wp_path.exists())
        self.assertIn("mutated", (ctx["repo"] / "tracked.txt").read_text(
            encoding="utf-8"))
        valid = read_valid_evidence(ctx["repo"], now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-a", "model-a", "verified_readonly_invocation"), valid,
        )
        self.assertIn(("pool-a", "model-a", "verified_isolated_write"), valid)
        self.assertEqual(
            receipt["evidence_invalidation"]["evidence_tier"],
            "verified_readonly_invocation",
        )


class ReadonlyRepoRegressionTests(_TempCase):
    def _assert_missing_tool_access_reprobes_config_changed(self):
        base = self.root / "b01-reprobe"
        base.mkdir(parents=True, exist_ok=True)
        entry = _simple_readonly_profile(
            base,
            boundary={
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
        )
        fingerprint = compute_executor_fingerprint(entry, mode="ask")
        _seed_readonly(base, fingerprint=fingerprint)
        calls = []

        def prober(items, **kwargs):
            del kwargs
            calls.extend(
                (i["pool"], i["model"], i["evidence_tier"], i["reason"])
                for i in items
            )
            for item in items:
                record_evidence(
                    base, pool=item["pool"], model=item["model"],
                    evidence_tier=item["evidence_tier"],
                    now_ts=_NOW, ttl_seconds=_TTL_7D,
                    executor_fingerprint=fingerprint,
                    verified_tool_access="readonly_repo",
                    verified_sensitive_read_isolation="unverified_host_user",
                )
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for i in items
            ]

        result = select_seats(
            base, models=[_MODEL_A],
            selection_policy=validate_selection_policy(None),
            executors=[entry], exec_roles=(),
            audit_roles=("REVIEW-1",),
            now_ts=_NOW,
            quota_evidence={("pool-a", "model-a"): {
                "quota_exhausted": False, "credit_multiplier": 0.8}},
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={"remaining": 4, "probed_keys": set(),
                                "failed_pools": set(), "p1_used": 0,
                                "p23_used": 0},
            eager_background_probe=False,
        )
        self.assertEqual(calls, [(
            "pool-a", "model-a", "verified_readonly_invocation",
            "config_changed",
        )])
        self.assertEqual(result["retests"][0]["reason"], "config_changed")
        self.assertTrue(result["retests"][0]["probed"])
        self.assertEqual(len(result["audit_seats"]), 1)

    def test_renewal_preserves_certified_metadata_across_stale_local_and_newer_global_and_reprobes_when_missing(self):
        base = self.root / "b01-renewal"
        repo = base / "repo"
        head = _init_git_repo(repo)
        profile = _simple_readonly_profile(
            base,
            boundary={
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
        )
        current_fp = compute_executor_fingerprint(profile, mode="ask")
        record_evidence(
            repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 100, ttl_seconds=_TTL_7D,
            executor_fingerprint="fp-old", sync_global=False,
        )
        seed_root = self.root / "b01-global-seed"
        record_evidence(
            seed_root, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 50, ttl_seconds=_TTL_7D,
            executor_fingerprint=current_fp,
            verified_tool_access="readonly_repo",
            verified_sensitive_read_isolation="unverified_host_user",
            sync_global=True,
        )
        renewal = renew_evidence_on_invocation(
            repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW, ttl_seconds=_TTL_7D, invoked_at=_NOW - 10,
            executor_fingerprint=current_fp,
        )
        self.assertTrue(renewal["renewed"], renewal)
        valid = read_valid_evidence(repo, now_ts=_NOW + 1)
        row = valid[("pool-a", "model-a", "verified_readonly_invocation")]
        self.assertEqual(row.get("verified_tool_access"), "readonly_repo")
        self.assertEqual(
            row.get("verified_sensitive_read_isolation"),
            "unverified_host_user",
        )
        dc._enforce_audit_readonly_preflight(
            repo, argparse.Namespace(),
            {"pool": "pool-a", "model": "model-a", "code_anchor": head},
            profile, valid, req_ro=True, req_sri=False,
        )
        self._assert_missing_tool_access_reprobes_config_changed()

    def test_lazy_probe_skips_expired_uncovered_extra_pool_when_seats_satisfied(self):
        root = self.root / "b02-lazy"
        root.mkdir()
        models = [
            {"pool": "pool-exec", "model_id": "model-exec",
             "runtime": "pool-exec", "origin_family": "fam-exec",
             "capability_tier": "tier_e1", "model_source": "official"},
            {"pool": "pool-extra", "model_id": "model-extra",
             "runtime": "pool-extra", "origin_family": "fam-extra",
             "capability_tier": "tier_e1", "model_source": "official"},
            {"pool": "pool-a", "model_id": "model-a",
             "runtime": "pool-a", "origin_family": "fam-a",
             "capability_tier": "tier_s1", "model_source": "official"},
        ]

        def make(pool, model, modes, readonly):
            script = root / f"{pool}.py"
            script.write_text(
                "import sys\nsys.stdin.buffer.read()\n"
                "sys.stdout.write('OK')\n",
                encoding="utf-8",
            )
            entry = {
                "pool": pool, "model_id": model, "modes": list(modes),
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }
            if readonly:
                entry["declared_readonly"] = True
            return entry

        executors = [
            make("pool-exec", "model-exec", ("work",), False),
            make("pool-extra", "model-extra", ("work",), False),
            make("pool-a", "model-a", ("ask",), True),
        ]
        record_evidence(
            root, pool="pool-exec", model="model-exec",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        _seed_readonly(root)
        record_evidence(
            root, pool="pool-extra", model="model-extra",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 5000, ttl_seconds=100,
        )
        probed = []

        def prober(items, **kwargs):
            del kwargs
            probed.extend(items)
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for i in items
            ]

        quota = {
            (m["pool"], m["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.8}
            for m in models
        }
        result = select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=("EXEC-E1",),
            audit_roles=("REVIEW-1",), author_families=(),
            now_ts=_NOW, quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={"remaining": 4, "probed_keys": set(),
                                "failed_pools": set(), "p1_used": 0,
                                "p23_used": 0},
            eager_background_probe=False,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(probed, [])
        self.assertEqual(result["probe_budget"]["p1_used"], 0)
        self.assertEqual(result["probe_budget"]["p23_used"], 0)
        self.assertEqual(len(result["exec_seats"]), 1)
        self.assertEqual(len(result["audit_seats"]), 1)

    def test_lazy_probe_skips_expired_lower_tier_exec_when_higher_tier_already_satisfies_role(self):
        root = self.root / "r2-b03"
        root.mkdir()
        models = [
            {"pool": "pool-exec", "model_id": "model-exec",
             "runtime": "pool-exec", "origin_family": "fam-exec",
             "capability_tier": "tier_e1", "model_source": "official"},
            {"pool": "pool-extra", "model_id": "model-extra",
             "runtime": "pool-extra", "origin_family": "fam-extra",
             "capability_tier": "tier_e2", "model_source": "official"},
            {"pool": "pool-a", "model_id": "model-a",
             "runtime": "pool-a", "origin_family": "fam-a",
             "capability_tier": "tier_s1", "model_source": "official"},
        ]

        def make(pool, model, modes, readonly):
            script = root / f"{pool}.py"
            script.write_text(
                "import sys\nsys.stdin.buffer.read()\n"
                "sys.stdout.write('OK')\n",
                encoding="utf-8",
            )
            entry = {
                "pool": pool, "model_id": model, "modes": list(modes),
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }
            if readonly:
                entry["declared_readonly"] = True
            return entry

        executors = [
            make("pool-exec", "model-exec", ("work",), False),
            make("pool-extra", "model-extra", ("work",), False),
            make("pool-a", "model-a", ("ask",), True),
        ]
        record_evidence(
            root, pool="pool-exec", model="model-exec",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        _seed_readonly(root)
        record_evidence(
            root, pool="pool-extra", model="model-extra",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 5000, ttl_seconds=100,
        )
        probed = []

        def prober(items, **kwargs):
            del kwargs
            probed.extend(items)
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for i in items
            ]

        quota = {
            (m["pool"], m["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.8}
            for m in models
        }
        result = select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=("EXEC-E2",),
            audit_roles=("REVIEW-1",), author_families=(),
            now_ts=_NOW, quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={"remaining": 4, "probed_keys": set(),
                                "failed_pools": set(), "p1_used": 0,
                                "p23_used": 0},
            eager_background_probe=False,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(probed, [])
        self.assertEqual(result["probe_budget"]["p1_used"], 0)
        self.assertEqual(result["probe_budget"]["p23_used"], 0)
        self.assertEqual(result["probe_budget"]["probed_count"], 0)
        self.assertEqual(len(result["exec_seats"]), 1)
        self.assertEqual(len(result["audit_seats"]), 1)

    def _assert_model_mismatch_single_tier(self):
        policy = {"failure_invalidation": {
            "invalidate_on_semantic_error": True,
        }}
        for tier, other in (
            ("verified_readonly_invocation", "verified_isolated_write"),
            ("verified_isolated_write", "verified_readonly_invocation"),
        ):
            with self.subTest(tier=tier):
                root = self.root / f"b03-mismatch-{tier}"
                root.mkdir()
                _seed_both_tiers(root)
                renewal, invalidation = dc._post_invocation_evidence(
                    root, pool="pool-a", model="model-a", tier=tier,
                    outcome={"ok": True, "error_code": None,
                             "observed_model_id": "model-other"},
                    semantic_state="ok", verdict_ok=True,
                    policy=policy, dispatch_policy=policy,
                    ttl_seconds=_TTL_7D, ttl_source="test",
                    invoked_at=_NOW - 10, completed_at=_NOW,
                    executor_fingerprint=None,
                )
                self.assertFalse(renewal["renewed"])
                self.assertEqual(renewal["reason"], "observed_model_mismatch")
                self.assertTrue(invalidation["invalidated"])
                self.assertIn(
                    "observed_model_mismatch", invalidation["reason"],
                )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                self.assertNotIn(("pool-a", "model-a", tier), valid)
                self.assertIn(("pool-a", "model-a", other), valid)

    def test_outer_watchdog_timeouts_exempt_http_403_context_and_model_mismatch_single_tier(self):
        root = self.root / "b03-timeouts"
        root.mkdir()
        policy = {"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        for reason, model, expected in (
            ("idle", "model-idle", "executor_idle_timeout"),
            ("timeout", "model-timeout", "executor_timeout"),
        ):
            with self.subTest(reason=reason):
                record_evidence(
                    root, pool="pool-t", model=model,
                    evidence_tier="verified_isolated_write",
                    now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                )
                outcome = mobile_task_executor._outcome(
                    reason, -1, "", "", 1.0, True, True, reason,
                    "activity", True, 1.0, {}, None,
                )
                self.assertEqual(outcome["error_code"], expected)
                self.assertIsNone(invalidate_from_outcome(
                    root, pool="pool-t", model=model, outcome=outcome,
                    policy=policy, now_ts=_NOW,
                ))
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertIn(("pool-t", "model-idle", "verified_isolated_write"), valid)
        self.assertIn(
            ("pool-t", "model-timeout", "verified_isolated_write"), valid,
        )
        record_evidence(
            root, pool="pool-t", model="model-context",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        context_outcome = {
            "ok": False, "exit_code": 0, "retryable": False,
            "stderr": "processed 403 files and 401 items\n",
        }
        self.assertIsNone(invalidate_from_outcome(
            root, pool="pool-t", model="model-context",
            outcome=context_outcome, policy=policy, now_ts=_NOW,
        ))
        self.assertIn(
            ("pool-t", "model-context", "verified_isolated_write"),
            read_valid_evidence(root, now_ts=_NOW + 1),
        )
        for model, stderr, expected_reason in (
            ("model-401", "status: 401\n", "failure:401"),
            ("model-403", "HTTP/1.1 403 Forbidden\n", "failure:403"),
        ):
            with self.subTest(model=model):
                record_evidence(
                    root, pool="pool-t", model=model,
                    evidence_tier="verified_isolated_write",
                    now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                )
                outcome = {
                    "ok": False, "exit_code": 0,
                    "retryable": False, "stderr": stderr,
                }
                inv = invalidate_from_outcome(
                    root, pool="pool-t", model=model, outcome=outcome,
                    policy=policy, now_ts=_NOW,
                )
                self.assertIsNotNone(inv)
                self.assertTrue(inv["invalidated"])
                self.assertEqual(inv["reason"], expected_reason)
        after = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertNotIn(("pool-t", "model-401", "verified_isolated_write"), after)
        self.assertNotIn(("pool-t", "model-403", "verified_isolated_write"), after)
        self._assert_model_mismatch_single_tier()

    def _load_plugin_config_effective(self, root, plugin_config):
        project_config = root / "coordination" / "project-config.json"
        _write_json(project_config, {
            "schema": "project-coop-config/1",
            "project_id": "ro-test",
            "plugin_configs": {"audit_readonly_gate": plugin_config},
        })
        return load_effective_config(
            root, global_config_path=root / "missing-global.json",
        )["effective"]

    def test_project_config_plugin_configs_audit_readonly_gate_and_invalid_type_fail_closed(self):
        root = self.root / "b04-project"
        root.mkdir()
        effective = self._load_plugin_config_effective(root, {
            "require_readonly_repo": True,
            "require_sensitive_read_isolation": False,
        })
        self.assertEqual(
            dc._audit_readonly_flags(argparse.Namespace(), effective),
            (True, False),
        )
        effective_sri = self._load_plugin_config_effective(root, {
            "require_readonly_repo": True,
            "require_sensitive_read_isolation": True,
        })
        self.assertEqual(
            dc._audit_readonly_flags(argparse.Namespace(), effective_sri),
            (True, True),
        )
        effective_bad = self._load_plugin_config_effective(root, {
            "require_readonly_repo": "yes",
        })
        with self.assertRaises(ValueError) as ctx:
            dc._audit_readonly_flags(argparse.Namespace(), effective_bad)
        self.assertEqual(str(ctx.exception), "audit_readonly_gate_config_invalid")
        user_config = self.home / ".synodx" / "user-config.json"
        _write_json(user_config, {
            "schema": "user-global-config/1",
            "plugin_configs": {
                "audit_readonly_gate": {"require_readonly_repo": True},
            },
        })
        with self.assertRaises(LayeredConfigError) as global_ctx:
            load_effective_config(root)
        self.assertEqual(
            global_ctx.exception.code,
            "project_only_field_in_global_config",
        )

    def test_stream_json_top_level_error_and_cancelled_statuses_rejected(self):
        executor = {"output_mode": "stream_json"}
        for payload in (
            {"type": "result", "status": "ERROR", "response": "done"},
            {"event": "result", "status": "CANCELLED", "response": "partial"},
        ):
            with self.subTest(payload=payload):
                outcome = _json_response_outcome(
                    executor, json.dumps(payload), "", 0, 5, "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(
                    outcome["error_code"], "stream_json_error_result",
                )

    def test_work_mode_missing_settings_or_agent_profile_and_incomplete_acp_telemetry_rejected(self):
        for flag, path in (
            ("--settings", "/nonexistent/missing.json"),
            ("--agent-profile", "/nonexistent/missing.md"),
        ):
            with self.subTest(flag=flag):
                entry = {
                    "pool": "pool-w",
                    "model_id": "model-w",
                    "modes": ["work"],
                    "declared_readonly": False,
                    "argv_template": [
                        sys.executable, "-c", "pass", flag, path,
                    ],
                    "stdin_mode": "prompt",
                }
                with self.assertRaises(DispatchProfileError) as ctx:
                    validate_work_approval_mode(entry)
                self.assertEqual(
                    ctx.exception.code, "external_policy_file_unreadable",
                )
        envelope = {
            "schema": "acp-exec-result/1",
            "ok": True,
            "reply_text": "done",
            "telemetry_complete": True,
            "post_tool_reply_present": False,
            "tool_calls_count": 0,
            "readonly_tool_calls": 0,
            "mutating_tool_calls": 0,
            "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [],
            "denied_outside_paths": [],
        }
        valid = _acp_envelope_outcome(json.dumps(envelope), "", 0, 5, "", {})
        self.assertTrue(valid["ok"], valid)
        for missing_key in ("denied_tool_calls", "denied_outside_paths"):
            with self.subTest(missing_key=missing_key):
                incomplete = dict(envelope)
                incomplete.pop(missing_key)
                outcome = _acp_envelope_outcome(
                    json.dumps(incomplete), "", 0, 5, "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(
                    outcome["error_code"], "acp_telemetry_invalid",
                )

    def test_complete_before_to_incomplete_after_snapshot_blocks_without_marking_stale(self):
        base = self.root / "r2-b01"
        repo = base / "repo"
        _init_git_repo(repo, extra_files={".gitignore": "ignored/\n"})
        ignored = repo / "ignored"
        ignored.mkdir()
        for index in range(3):
            (ignored / f"f{index}.txt").write_text("x", encoding="utf-8")
        _seed_both_tiers(repo)
        before_snap = capture_git_workspace_snapshot(repo)
        self.assertIs(before_snap["ok"], True)
        self.assertIn("ignored/f0.txt", before_snap["ignored_entries"])
        rows_before = read_valid_evidence(repo, now_ts=_NOW)
        args = argparse.Namespace(
            task_file=base / "task.md",
            raw_output=base / "raw.txt",
            wp_audit_receipt=base / "wp.json",
            receipt=base / "receipt.json",
            no_record_usage=True, now_ts=_NOW,
            evidence_ttl_seconds=None,
        )
        outcome = {"ok": True, "exit_code": 0,
                   "reply_text": "VERDICT: PASS\n", "duration_ms": 10}
        telemetry = {
            "family": "fam-a", "digest": "0" * 64, "now_ts": _NOW,
            "token_usage": None, "cost_estimate": None,
            "credit_multiplier": None,
        }
        fields = {
            "role": "REVIEW-1", "pool": "pool-a", "model": "model-a",
            "model_id": "model-a", "tier": "tier_s1",
            "_req_ro": True, "_before_snap": before_snap, "_audit_excludes": (),
        }
        with mock.patch.object(
                profile_mod, "_IGNORED_SNAPSHOT_MAX_FILES", 1):
            after_snap = capture_git_workspace_snapshot(repo)
            self.assertIs(after_snap["ok"], False)
            self.assertIn("ignored_snapshot_incomplete", after_snap["error"])
            self.assertIs(
                snapshots_content_differ(before_snap, after_snap), False,
            )
            with mock.patch.object(
                    dc, "mark_stale", wraps=dc.mark_stale) as mark_spy:
                receipt, code = dc._audit_after_run(
                    args, repo, fields, telemetry, "0" * 64, outcome, (),
                )
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "readonly_snapshot_unavailable")
        self.assertIs(receipt["evidence_renewal"]["renewed"], False)
        mark_spy.assert_not_called()
        self.assertEqual(read_valid_evidence(repo, now_ts=_NOW), rows_before)
        before_snap2 = capture_git_workspace_snapshot(repo)
        self.assertIs(before_snap2["ok"], True)
        (repo / "tracked.txt").write_text("mutated\n", encoding="utf-8")
        fields2 = {**fields, "_before_snap": before_snap2}
        with mock.patch.object(
                profile_mod, "_IGNORED_SNAPSHOT_MAX_FILES", 1):
            mutated_after = capture_git_workspace_snapshot(repo)
            self.assertIs(mutated_after["ok"], False)
            self.assertIs(
                snapshots_content_differ(before_snap2, mutated_after), True,
            )
            with mock.patch.object(
                    dc, "mark_stale", wraps=dc.mark_stale) as mark_spy2:
                mutated_receipt, mutated_code = dc._audit_after_run(
                    args, repo, fields2, telemetry, "0" * 64, outcome, (),
                )
        self.assertEqual(mutated_code, 2)
        self.assertEqual(mutated_receipt["status"], "readonly_violation")
        self.assertEqual(
            mutated_receipt["evidence_invalidation"]["evidence_tier"],
            "verified_readonly_invocation",
        )
        mark_spy2.assert_called_once()
        self.assertEqual(
            mark_spy2.call_args.kwargs.get("evidence_tier"),
            "verified_readonly_invocation",
        )
        valid_after = read_valid_evidence(repo, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-a", "model-a", "verified_readonly_invocation"), valid_after,
        )
        self.assertIn(
            ("pool-a", "model-a", "verified_isolated_write"), valid_after,
        )

    def test_audit_readonly_preflight_rejects_non_git_root_and_checks_git_subdirectory(self):
        seed_root = self.root / "r2-b02-seed"
        seed_root.mkdir()
        profile = _simple_readonly_profile(
            self.root / "r2-b02-profile",
            boundary={"tool_access": "readonly_repo",
                      "sensitive_read_isolation": "unverified_host_user"},
        )
        fingerprint = compute_executor_fingerprint(profile, mode="ask")
        record_evidence(
            seed_root, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
            executor_fingerprint=fingerprint,
            verified_tool_access="readonly_repo",
            verified_sensitive_read_isolation="unverified_host_user",
        )
        valid = read_valid_evidence(seed_root, now_ts=_NOW)
        non_git = self.root / "r2-b02-nongit"
        non_git.mkdir()
        fields = {
            "pool": "pool-a", "model": "model-a",
            "code_anchor": "0" * 40,
        }
        with self.assertRaises(ValueError) as ctx:
            dc._enforce_audit_readonly_preflight(
                non_git, argparse.Namespace(), fields, profile, valid,
                req_ro=True, req_sri=False,
            )
        self.assertEqual(str(ctx.exception), "readonly_snapshot_unavailable")
        repo = self.root / "r2-b02-repo"
        _init_git_repo(repo)
        sub = repo / "sub"
        sub.mkdir()
        snap = capture_git_workspace_snapshot(sub)
        self.assertIs(snap.get("is_git"), True)
        sub_fields = {
            "pool": "pool-a", "model": "model-a",
            "code_anchor": "0" * 40,
        }
        with self.assertRaises(ValueError) as sub_ctx:
            dc._enforce_audit_readonly_preflight(
                sub, argparse.Namespace(), sub_fields, profile, valid,
                req_ro=True, req_sri=False,
            )
        self.assertEqual(
            str(sub_ctx.exception), "audit_code_anchor_mismatch",
        )

    def test_git_snapshot_overflow_ignored_dir_detects_2050th_file_mutation_and_blocks_incomplete(self):
        base = self.root / "b01-v112"
        repo = base / "repo"
        _init_git_repo(repo, extra_files={".gitignore": "ignored_bulk/\n"})
        ignored = repo / "ignored_bulk"
        ignored.mkdir()
        for index in range(2055):
            (ignored / f"f{index:04d}.txt").write_text(
                "x", encoding="utf-8",
            )
        before = capture_git_workspace_snapshot(repo)
        self.assertTrue(before["ok"], before)
        self.assertIn("__overflow_digest__", before["ignored_entries"])
        (ignored / "f2053.txt").write_text("y", encoding="utf-8")
        after = capture_git_workspace_snapshot(repo)
        self.assertTrue(snapshots_content_differ(before, after))
        with mock.patch.object(
                profile_mod, "_IGNORED_SNAPSHOT_MAX_FILES", 10):
            snap = capture_git_workspace_snapshot(repo)
            self.assertFalse(snap["ok"])
            self.assertIn("ignored_snapshot_incomplete", snap["error"])
            fields = {
                "role": "REVIEW-1", "pool": "pool-a", "model": "model-a",
                "model_id": "model-a", "tier": "tier_s1",
                "_req_ro": True, "_before_snap": snap, "_audit_excludes": (),
            }
            args = argparse.Namespace(
                task_file=base / "task.md",
                raw_output=base / "raw.txt",
                wp_audit_receipt=base / "wp.json",
                receipt=base / "receipt.json",
                no_record_usage=True, now_ts=_NOW,
                evidence_ttl_seconds=None,
            )
            outcome = {"ok": True, "exit_code": 0,
                       "reply_text": "VERDICT: PASS\n", "duration_ms": 10}
            telemetry = {
                "family": "fam-a", "digest": "0" * 64, "now_ts": _NOW,
                "token_usage": None, "cost_estimate": None,
                "credit_multiplier": None,
            }
            receipt, code = dc._audit_after_run(
                args, repo, fields, telemetry, "0" * 64, outcome, (),
            )
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "readonly_snapshot_unavailable")

    def _dual_mode_executor(self, base, pool, model):
        script = base / f"{pool}.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\n"
            "sys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        ask_argv = [sys.executable, str(script)]
        work_argv = [sys.executable, str(script), "--always-approve"]
        return {
            "pool": pool,
            "model_id": model,
            "modes": ["ask", "work"],
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "unverified_host_user",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }

    def test_package_mode_shortage_capability_snapshot_digest_matches(self):
        root = self.root / "s5-package-shortage"
        root.mkdir()
        package = {
            "purpose": "work",
            "eligible_exec_roles": ("EXEC-E1", "EXEC-E2"),
            "min_exec_rank": 1,
        }
        models = [
            {"pool": "pool-exec", "model_id": "model-exec",
             "runtime": "pool-exec", "origin_family": "fam-exec",
             "capability_tier": "tier_e1", "model_source": "official"},
            {"pool": "pool-exec-s1", "model_id": "model-exec-s1",
             "runtime": "pool-exec-s1", "origin_family": "fam-exec",
             "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-a", "model_id": "model-a",
             "runtime": "pool-a", "origin_family": "fam-a",
             "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-b", "model_id": "model-b",
             "runtime": "pool-b", "origin_family": "fam-b",
             "capability_tier": "tier_s1", "model_source": "official"},
        ]
        executors = [
            self._dual_mode_executor(root, m["pool"], m["model_id"])
            for m in models
        ]
        for model, entry in zip(models, executors):
            ask_fp = compute_executor_fingerprint(entry, mode="ask")
            work_fp = compute_executor_fingerprint(entry, mode="work")
            record_evidence(
                root, pool=model["pool"], model=model["model_id"],
                evidence_tier="verified_readonly_invocation",
                now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                executor_fingerprint=ask_fp,
                verified_tool_access="readonly_repo",
                verified_sensitive_read_isolation="unverified_host_user",
            )
            record_evidence(
                root, pool=model["pool"], model=model["model_id"],
                evidence_tier="verified_isolated_write",
                now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                executor_fingerprint=work_fp,
            )
        quota = {
            (m["pool"], m["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.3}
            for m in models
        }
        prober_calls = []

        def prober(items, **kwargs):
            del kwargs
            prober_calls.extend(items)
            return [
                {"pool": i["pool"], "model": i["model"],
                 "evidence_tier": i["evidence_tier"], "ok": False,
                 "failure_reason": "probe_not_expected"}
                for i in items
            ]

        result = select_seats(
            root, models=models,
            selection_policy=validate_selection_policy({
                "advisory_paid_cost_cap_ratio": 1.0,
            }),
            executors=executors, exec_roles=(),
            audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
            author_families=(), now_ts=_NOW, quota_evidence=quota,
            prober=prober, eager_background_probe=False,
            eligible_exec_roles=package["eligible_exec_roles"],
            min_exec_rank=package["min_exec_rank"],
            purpose=package["purpose"],
            audit_quorum_shortage_strategy="advisory_plus_1r1s",
            advisory_seats_enabled=True, advisory_seat_count=1,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(prober_calls, [])
        qsr = result["quorum_shortage_resolution"]
        snapshot = result["shortage_capability_snapshot"]
        self.assertTrue(qsr["triggered"])
        self.assertEqual(
            snapshot["capability_snapshot_digest"],
            qsr["capability_snapshot_digest"],
        )

    def test_family_keep_per_tier_shortage_snapshot_digest_package_and_non_package(self):
        root = self.root / "r1-family-keep-shortage"
        root.mkdir()
        pool = "pool-shared"
        models = [
            {"pool": pool, "model_id": "model-exec-a", "runtime": pool,
             "origin_family": "fam-exec", "capability_tier": "tier_e1",
             "model_source": "official"},
            {"pool": pool, "model_id": "model-exec-b", "runtime": pool,
             "origin_family": "fam-exec", "capability_tier": "tier_e1",
             "model_source": "official"},
            {"pool": pool, "model_id": "model-a", "runtime": pool,
             "origin_family": "fam-a", "capability_tier": "tier_s1",
             "model_source": "official"},
            {"pool": pool, "model_id": "model-a2", "runtime": pool,
             "origin_family": "fam-a", "capability_tier": "tier_s1",
             "model_source": "official"},
            {"pool": pool, "model_id": "model-b", "runtime": pool,
             "origin_family": "fam-b", "capability_tier": "tier_s1",
             "model_source": "official"},
        ]
        executors = [
            self._dual_mode_executor(root, m["pool"], m["model_id"])
            for m in models
        ]
        for model, entry in zip(models, executors):
            ask_fp = compute_executor_fingerprint(entry, mode="ask")
            work_fp = compute_executor_fingerprint(entry, mode="work")
            record_evidence(
                root, pool=model["pool"], model=model["model_id"],
                evidence_tier="verified_readonly_invocation",
                now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                executor_fingerprint=ask_fp,
                verified_tool_access="readonly_repo",
                verified_sensitive_read_isolation="unverified_host_user",
            )
            record_evidence(
                root, pool=model["pool"], model=model["model_id"],
                evidence_tier="verified_isolated_write",
                now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
                executor_fingerprint=work_fp,
            )
        quota = {
            (m["pool"], m["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.3}
            for m in models
        }
        policy = with_dispatch_evidence_defaults(
            resolve_evidence_policy({
                "capability_evidence_policy": {"family_keep_per_tier": 1},
            }),
        )[0]

        def prober(items, **kwargs):
            del kwargs
            return [
                {"pool": item["pool"], "model": item["model"],
                 "evidence_tier": item["evidence_tier"], "ok": False,
                 "failure_reason": "probe_not_expected"}
                for item in items
            ]

        for package_mode in (False, True):
            with self.subTest(package_mode=package_mode):
                mode_kwargs = (
                    {"exec_roles": (),
                     "eligible_exec_roles": ("EXEC-E1", "EXEC-E2"),
                     "min_exec_rank": 1, "purpose": "work"}
                    if package_mode else {"exec_roles": ("EXEC-E1",)}
                )
                result = select_seats(
                    root, models=models,
                    selection_policy=validate_selection_policy({
                        "advisory_paid_cost_cap_ratio": 1.0,
                    }),
                    executors=executors,
                    audit_roles=("REVIEW-1", "REVIEW-2", "SUP-1"),
                    author_families=(), now_ts=_NOW,
                    quota_evidence=quota, prober=prober,
                    eager_background_probe=False,
                    evidence_policy=policy,
                    audit_quorum_shortage_strategy="advisory_plus_1r1s",
                    advisory_seats_enabled=True, advisory_seat_count=1,
                    **mode_kwargs,
                )
                self.assertTrue(result["ok"], result)
                qsr = result["quorum_shortage_resolution"]
                snapshot = result["shortage_capability_snapshot"]
                self.assertTrue(qsr["triggered"])
                self.assertEqual(
                    snapshot["capability_snapshot_digest"],
                    qsr["capability_snapshot_digest"],
                )
                self.assertEqual(
                    snapshot["tainted_families"], qsr["tainted_families"],
                )
                self.assertEqual(
                    snapshot["allocation_decision_id"],
                    qsr["allocation_decision_id"],
                )

    def test_post_run_git_toplevel_timeout_returns_snapshot_unavailable_without_marking_stale(self):
        base = self.root / "r3-b01-toplevel"
        repo = base / "repo"
        _init_git_repo(repo)
        _seed_both_tiers(repo)
        before_snap = capture_git_workspace_snapshot(repo)
        self.assertIs(before_snap["is_git"], True)
        self.assertIs(before_snap["ok"], True)
        args = argparse.Namespace(
            task_file=base / "task.md",
            raw_output=base / "raw.txt",
            wp_audit_receipt=base / "wp.json",
            receipt=base / "receipt.json",
            no_record_usage=True, now_ts=_NOW,
            evidence_ttl_seconds=None,
        )
        outcome = {
            "ok": True, "exit_code": 0,
            "reply_text": "VERDICT: PASS\n", "duration_ms": 10,
        }
        telemetry = {
            "family": "fam-a", "digest": "0" * 64, "now_ts": _NOW,
            "token_usage": None, "cost_estimate": None,
            "credit_multiplier": None,
        }
        fields = {
            "role": "REVIEW-1", "pool": "pool-a", "model": "model-a",
            "model_id": "model-a", "tier": "tier_s1",
            "_req_ro": True, "_before_snap": before_snap,
            "_audit_excludes": (),
        }
        rows_before = read_valid_evidence(repo, now_ts=_NOW)
        with mock.patch.object(
                profile_mod, "_run_git_bytes",
                return_value=(-1, b"", "TimeoutExpired")) as git_spy:
            after_snap = capture_git_workspace_snapshot(repo)
            self.assertIs(after_snap["ok"], False)
            self.assertIsNone(after_snap["is_git"])
            self.assertIs(
                snapshots_content_differ(before_snap, after_snap), False,
            )
            with mock.patch.object(
                    dc, "mark_stale", wraps=dc.mark_stale) as mark_spy:
                receipt, code = dc._audit_after_run(
                    args, repo, fields, telemetry, "0" * 64, outcome, (),
                )
        git_spy.assert_called()
        self.assertEqual(code, 2)
        self.assertEqual(receipt["status"], "readonly_snapshot_unavailable")
        self.assertIs(receipt["evidence_renewal"]["renewed"], False)
        mark_spy.assert_not_called()
        self.assertEqual(read_valid_evidence(repo, now_ts=_NOW), rows_before)
        self.assertIn(
            ("pool-a", "model-a", "verified_readonly_invocation"), rows_before,
        )
        non_git = base / "plain"
        non_git.mkdir(parents=True)
        non_git_snap = capture_git_workspace_snapshot(non_git)
        self.assertIs(non_git_snap["is_git"], False)
        self.assertIs(non_git_snap["ok"], True)
        removed_repo = base / "repo-removed"
        _init_git_repo(removed_repo)
        _seed_both_tiers(removed_repo)
        before_removed = capture_git_workspace_snapshot(removed_repo)
        self.assertIs(before_removed["is_git"], True)
        (removed_repo / ".git").rename(removed_repo / ".git-removed")
        after_removed = capture_git_workspace_snapshot(removed_repo)
        self.assertIs(after_removed["is_git"], False)
        self.assertIs(after_removed["ok"], True)
        self.assertIs(
            snapshots_content_differ(before_removed, after_removed), True,
        )
        removed_args = argparse.Namespace(
            task_file=base / "removed-task.md",
            raw_output=base / "removed-raw.txt",
            wp_audit_receipt=base / "removed-wp.json",
            receipt=base / "removed-receipt.json",
            no_record_usage=True, now_ts=_NOW,
            evidence_ttl_seconds=None,
        )
        removed_fields = {**fields, "_before_snap": before_removed}
        removed_receipt, removed_code = dc._audit_after_run(
            removed_args, removed_repo, removed_fields, telemetry,
            "0" * 64, outcome, (),
        )
        self.assertEqual(removed_code, 2)
        self.assertEqual(removed_receipt["status"], "readonly_violation")

    def test_select_turn_executor_and_run_resolve_dual_mode_overrides(self):
        base = self.root / "r3-b03-dual"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "dual_mode.py"
        script.write_text(
            "import sys\n"
            "sys.stdin.buffer.read()\n"
            "sys.stdout.write('ARGS:' + ' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        ask_argv = [sys.executable, str(script), "--ask-readonly"]
        work_argv = [sys.executable, str(script), "--always-approve"]
        entry = {
            "pool": "pool-dual",
            "model_id": "model-dual",
            "modes": ["ask", "work"],
            "declared_readonly": False,
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }
        ask_view = mobile_task_executor.select_turn_executor(
            base, mode="ask", require_readonly=True,
            executors=[entry], effective_config={},
        )
        self.assertIs(ask_view["declared_readonly"], True)
        self.assertEqual(ask_view["argv_template"], ask_argv)
        self.assertEqual(ask_view["modes"], ["ask"])
        work_view = mobile_task_executor.select_turn_executor(
            base, mode="work", require_readonly=False,
            executors=[entry], effective_config={},
        )
        self.assertIs(work_view["declared_readonly"], False)
        self.assertEqual(work_view["argv_template"], work_argv)
        self.assertEqual(work_view["modes"], ["work"])
        for view, expected_reply in (
            (ask_view, "ARGS:--ask-readonly"),
            (work_view, "ARGS:--always-approve"),
        ):
            with self.subTest(expected_reply=expected_reply):
                outcome = run_declarative_executor(view, "hello", base)
                self.assertTrue(outcome["ok"], outcome)
                self.assertEqual(outcome["reply_text"], expected_reply)

    def test_plan_draft_ordinary_exit_failure_invalidates_only_readonly_tier(self):
        base = self.root / "r3-b04-plan-draft"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "failing_plan.py"
        script.write_text(
            "import sys\n"
            "sys.stdin.buffer.read()\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        entry = {
            "pool": "pool-plan",
            "model_id": "model-plan",
            "modes": ["ask", "work"],
            "declared_readonly": False,
            "argv_template": [sys.executable, str(script), "--always-approve"],
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                    },
                    "argv_template": [sys.executable, str(script)],
                },
                "work": {
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": [
                        sys.executable, str(script), "--always-approve",
                    ],
                },
            },
        }
        runnable = profile_mod.match_executor_profile(
            [entry], "pool-plan", "model-plan", mode="ask",
        )
        self.assertIs(runnable.get("declared_readonly"), True)
        _seed_both_tiers(base, pool="pool-plan", model="model-plan")
        policy = {"failure_invalidation": {
            "error_codes": [],
            "stderr_patterns": [],
            "invalidate_on_nonzero_exit": True,
        }}
        outcome = run_declarative_executor(
            runnable, "draft plan", base,
            evidence_policy=policy, evidence_now_ts=_NOW,
        )
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["exit_code"], 1)
        self.assertEqual(outcome["error_code"], "exit_1")
        self.assertTrue(outcome["evidence_invalidation"]["invalidated"])
        self.assertEqual(
            outcome["evidence_invalidation"]["reason"], "failure:exit_1",
        )
        valid = read_valid_evidence(base, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-plan", "model-plan", "verified_readonly_invocation"),
            valid,
        )
        self.assertIn(
            ("pool-plan", "model-plan", "verified_isolated_write"), valid,
        )

    def test_package_free_first_weighted_lazy_probe_skips_expired_free_candidate_when_seats_satisfied(self):
        models = [
            {"pool": "pool-paid", "model_id": "model-paid",
             "origin_family": "fam-paid", "capability_tier": "tier_e2"},
            {"pool": "pool-free", "model_id": "model-free",
             "origin_family": "fam-free", "capability_tier": "tier_e3"},
            {"pool": "pool-audit", "model_id": "model-audit",
             "origin_family": "fam-audit", "capability_tier": "tier_s1"},
        ]
        quota = {
            ("pool-paid", "model-paid"): {
                "quota_exhausted": False, "credit_multiplier": 0.8},
            ("pool-free", "model-free"): {
                "quota_exhausted": False, "credit_multiplier": 0.0},
            ("pool-audit", "model-audit"): {
                "quota_exhausted": False, "credit_multiplier": 0.8},
        }
        for eager in (False, True):
            with self.subTest(eager_background_probe=eager):
                root = self.root / f"r3-b05-eager-{eager}"
                root.mkdir(parents=True, exist_ok=True)
                script = root / "exec.py"
                script.write_text(
                    "import sys\n"
                    "sys.stdin.buffer.read()\n"
                    "sys.stdout.write('OK')\n",
                    encoding="utf-8",
                )
                executors = [
                    _package_pool_executor(script, "pool-paid", "model-paid"),
                    _package_pool_executor(script, "pool-free", "model-free"),
                    _package_pool_executor(
                        script, "pool-audit", "model-audit",
                        "ask", readonly=True,
                    ),
                ]
                for pool, model, tier, age, ttl in (
                    ("pool-paid", "model-paid", "verified_isolated_write", 100, 3600),
                    ("pool-audit", "model-audit", "verified_readonly_invocation", 100, 3600),
                    ("pool-free", "model-free", "verified_isolated_write", 5000, 100),
                ):
                    record_evidence(
                        root, pool=pool, model=model, evidence_tier=tier,
                        now_ts=_NOW - age, ttl_seconds=ttl,
                    )
                calls = []

                def prober(items, **kwargs):
                    calls.extend(items)
                    for item in items:
                        record_evidence(
                            kwargs["project_root"],
                            pool=item["pool"], model=item["model"],
                            evidence_tier=item["evidence_tier"],
                            now_ts=_NOW,
                            ttl_seconds=kwargs.get("ttl_seconds"),
                        )
                    return [
                        {"pool": item["pool"], "model": item["model"],
                         "evidence_tier": item["evidence_tier"],
                         "ok": True, "failure_reason": None}
                        for item in items
                    ]

                result = select_seats(
                    root, models=models,
                    selection_policy=validate_selection_policy({
                        "cost_balance_mode": "free_first_weighted",
                        "pool_usage_weights": {
                            "pool-paid": 10.0, "pool-free": 1.0,
                        },
                    }),
                    executors=executors, exec_roles=(),
                    audit_roles=("REVIEW-1",), author_families=(),
                    now_ts=_NOW, quota_evidence=quota, prober=prober,
                    pool_coverage_probe=True, probe_budget=4,
                    probe_budget_state={
                        "remaining": 4, "probed_keys": set(),
                        "failed_pools": set(), "p1_used": 0, "p23_used": 0,
                    },
                    eligible_exec_roles=("EXEC-E1", "EXEC-E2", "EXEC-E3"),
                    purpose="work", ttl_seconds=600,
                    eager_background_probe=eager,
                )
                self.assertTrue(result["ok"], result)
                budget = result["probe_budget"]
                self.assertEqual(budget["p23_used"], 0)
                if eager:
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0]["pool"], "pool-free")
                    self.assertEqual(calls[0]["model"], "model-free")
                    self.assertEqual(budget["p1_used"], 1)
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(budget["p1_used"], 0)
                    self.assertEqual(budget["p23_used"], 0)
                    self.assertEqual(budget["probed_count"], 0)

    def _plan_draft_probe_fixture(self, root):
        root.mkdir(parents=True, exist_ok=True)
        models = [
            {"pool": "pool-a", "model_id": "model-a", "origin_family": "fam-a",
             "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-b", "model_id": "model-b", "origin_family": "fam-b",
             "capability_tier": "tier_s1", "model_source": "official"},
            {"pool": "pool-c", "model_id": "model-c", "origin_family": "fam-c",
             "capability_tier": "tier_s1", "model_source": "official"},
        ]
        script = root / "plan-probe-executor.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        executors = [
            {"pool": "pool-a", "model_id": "model-a", "modes": ["ask"],
             "declared_readonly": True,
             "argv_template": [sys.executable, str(script)],
             "stdin_mode": "prompt"},
            {"pool": "pool-b", "model_id": "model-b", "modes": ["ask"],
             "declared_readonly": True,
             "argv_template": [sys.executable, str(script)],
             "stdin_mode": "prompt"},
            {"pool": "pool-c", "model_id": "model-c", "modes": ["ask", "work"],
             "declared_readonly": False,
             "argv_template": [sys.executable, str(script), "--always-approve"],
             "stdin_mode": "prompt",
             "mode_overrides": {
                 "ask": {"capability_boundary": {"tool_access": "none"}},
                 "work": {"capability_boundary": {
                     "work_approval_mode": "auto_approve"}},
             }},
        ]
        _write_config(root)
        _write_models(root, models)
        _write_executors(root, executors)
        quota = root / "quota.json"
        _write_json(quota, [
            {"pool": model["pool"], "model": model["model_id"],
             "quota_exhausted": False, "credit_multiplier": 0.5}
            for model in models
        ])
        task = root / "task.md"
        task.write_text("draft plan\n", encoding="utf-8")
        record_evidence(
            root, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
        )
        record_evidence(
            root, pool="pool-b", model="model-b",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 5000, ttl_seconds=100,
        )
        record_evidence(
            root, pool="pool-c", model="model-c",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 5000, ttl_seconds=100,
        )
        return task, quota

    def _plan_draft_args(self, root, task, quota, extra=()):
        parser = argparse.ArgumentParser()
        register_product_subcommands(
            parser.add_subparsers(dest="command", required=True))
        return parser.parse_args((
            "dispatch", "--plan-draft", "--task-file", str(task),
            "--project-root", str(root), "--now-ts", str(_NOW),
            "--quota-evidence", str(quota),
            "--output", str(root / "plan.md"),
            "--receipt", str(root / "receipt.json"), *extra,
        ))

    def test_plan_draft_resolve_plan_seat_skips_background_and_write_probes(self):
        root = self.root / "r4-b01-plan-draft"
        task, quota = self._plan_draft_probe_fixture(root)

        def resolve(extra=()):
            args = self._plan_draft_args(root, task, quota, extra)
            context = dc._plan_draft_context(args)
            calls, planned = [], []

            def prober(items, **kwargs):
                del kwargs
                calls.append(1)
                planned.extend(items)
                return [
                    {"pool": item["pool"], "model": item["model"],
                     "evidence_tier": item["evidence_tier"], "ok": True,
                     "failure_reason": None}
                    for item in items
                ]

            def wrapper(*pos, **kw):
                kw["prober"] = prober
                return select_seats(*pos, **kw)

            with mock.patch.object(
                    dispatch_plan_draft, "select_seats", side_effect=wrapper):
                selection = dispatch_plan_draft._resolve_plan_seat(args, context)
            return selection, calls, planned, context

        selection, calls, planned, context = resolve()
        self.assertFalse(context["probe_budget_state"]["eager_background_probe"])
        self.assertTrue(selection["ok"], selection.get("hold"))
        assignment = selection["allocation"]["audit_assignments"]["PLAN"]
        self.assertEqual(
            (assignment["backend_pool_id"], assignment["model_id"]),
            ("pool-a", "model-a"),
        )
        self.assertEqual(calls, [])
        self.assertEqual(planned, [])
        budget = selection["probe_budget"]
        self.assertEqual(
            (budget["p1_used"], budget["p23_used"], budget["probed_count"]),
            (0, 0, 0),
        )

        selection, calls, planned, context = resolve(("--probe-all-pools",))
        self.assertTrue(context["probe_budget_state"]["eager_background_probe"])
        self.assertTrue(selection["ok"], selection.get("hold"))
        assignment = selection["allocation"]["audit_assignments"]["PLAN"]
        self.assertEqual(
            (assignment["backend_pool_id"], assignment["model_id"]),
            ("pool-a", "model-a"),
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [(item["pool"], item["model"], item["evidence_tier"])
             for item in planned],
            [("pool-b", "model-b", "verified_readonly_invocation")],
        )
        self.assertTrue(all(
            item["evidence_tier"] != "verified_isolated_write"
            for item in planned
        ))

    def test_outer_watchdog_timeout_and_idle_do_not_mask_hard_http_auth_stderr(self):
        policy = with_dispatch_evidence_defaults(resolve_evidence_policy({}))[0]
        executor = {"pool": "pool-b02", "model_id": "model-b02"}
        transient_stderr = (
            "[acp-exec] active elapsed=403.9s\nprocessed 403 files\n"
        )
        cases = (
            ("timeout_http_403", "executor_timeout", "executor_timeout",
             "HTTP/1.1 403 Forbidden\n", False, "failure:403"),
            ("idle_http_401", "executor_idle_timeout", "executor_idle_timeout",
             "status: 401\n", False, "failure:401"),
            ("timeout_transient", "executor_timeout", "executor_timeout",
             transient_stderr, True, None),
            ("idle_transient", "executor_idle_timeout",
             "executor_idle_timeout", transient_stderr, True, None),
        )
        tiers = ("verified_readonly_invocation", "verified_isolated_write")
        for name, error_code, fault_kind, stderr, stays_valid, reason in cases:
            with self.subTest(case=name):
                root = self.root / f"r4-b02-{name}"
                root.mkdir(parents=True)
                _seed_both_tiers(root, pool="pool-b02", model="model-b02")
                outcome = {
                    "ok": False, "error_code": error_code,
                    "fault_kind": fault_kind, "retryable": True,
                    "exit_code": -1, "stderr": stderr,
                }
                with mock.patch.object(
                        ledger_mod, "mark_stale",
                        wraps=ledger_mod.mark_stale) as mark_spy:
                    invalidation = mobile_task_executor._invalidate_evidence(
                        policy, executor, outcome, root, now_ts=_NOW,
                        invalidation_tier="verified_readonly_invocation",
                    )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                if stays_valid:
                    self.assertIsNone(invalidation)
                    self.assertEqual(mark_spy.call_count, 0)
                    for tier in tiers:
                        self.assertIn(("pool-b02", "model-b02", tier), valid)
                else:
                    self.assertIsNotNone(invalidation)
                    self.assertTrue(invalidation["invalidated"])
                    self.assertEqual(invalidation["reason"], reason)
                    self.assertEqual(mark_spy.call_count, 1)
                    for tier in tiers:
                        self.assertNotIn(("pool-b02", "model-b02", tier), valid)

    def _isolated_probe_executors(self, base):
        base.mkdir(parents=True, exist_ok=True)
        ask_script = base / "isolated_ask.py"
        ask_script.write_text(
            "import sys\nsys.stdin.buffer.read()\n", encoding="utf-8",
        )
        work_script = base / "isolated_work.py"
        work_script.write_text(
            "import sys\nsys.stdin.buffer.read()\n", encoding="utf-8",
        )
        ask_entry = {
            "pool": "pool-a", "model_id": "model-a", "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [sys.executable, str(ask_script)],
            "stdin_mode": "prompt",
            "capability_boundary": {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
        }
        work_entry = {
            "pool": "pool-a", "model_id": "model-a", "modes": ["work"],
            "declared_readonly": False,
            "argv_template": [
                sys.executable, str(work_script), "--always-approve",
            ],
            "stdin_mode": "prompt",
            "capability_boundary": {"work_approval_mode": "auto_approve"},
        }
        return [ask_entry, work_entry]

    def test_isolated_ask_and_work_probes_sync_hard_http_auth_faults_to_project_ledger(self):
        policy = with_dispatch_evidence_defaults(resolve_evidence_policy({}))[0]
        executors = self._isolated_probe_executors(
            self.root / "isolated-probe-exec",
        )
        tiers = ("verified_readonly_invocation", "verified_isolated_write")
        snapshot = {"is_git": False, "ok": True, "entries": {}}
        launch_cases = (
            ("timeout", "verified_readonly_invocation",
             "HTTP/1.1 403 Forbidden\n", "executor_timeout"),
            ("idle", "verified_readonly_invocation",
             "status: 401\n", "executor_idle_timeout"),
            ("timeout", "verified_isolated_write",
             "HTTP/1.1 403 Forbidden\n", "executor_timeout"),
            ("idle", "verified_isolated_write",
             "status: 401\n", "executor_idle_timeout"),
        )
        for index, (reason, tier, stderr, expected) in enumerate(launch_cases):
            with self.subTest(reason=reason, tier=tier, stderr=stderr):
                root = self.root / f"r5-b01-hard-{index}"
                root.mkdir()
                _seed_both_tiers(root)
                item = {
                    "pool": "pool-a", "model": "model-a",
                    "evidence_tier": tier, "now_ts": _NOW,
                }
                packed = (
                    reason, -1, "", stderr, 100, True, True,
                    f"{reason}_timeout", "process_activity", False, 0.0,
                )
                with mock.patch.object(
                        mobile_task_executor, "_launch",
                        return_value=packed), mock.patch.object(
                        probe_mod, "_capture_probe_snapshot",
                        return_value=snapshot):
                    result = probe_one(
                        item, executors=executors, project_root=root,
                        evidence_policy=policy, ttl_seconds=_TTL_7D,
                    )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["failure_reason"], expected)
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                for check_tier in tiers:
                    self.assertNotIn(
                        ("pool-a", "model-a", check_tier), valid,
                    )
        root = self.root / "r5-b01-ask-exit"
        root.mkdir()
        _seed_both_tiers(root)
        item = {
            "pool": "pool-a", "model": "model-a",
            "evidence_tier": "verified_readonly_invocation", "now_ts": _NOW,
        }
        packed = (
            "exited", 1, "", "", 50, False, True,
            "exit", "process_activity", False, 0.0,
        )
        with mock.patch.object(
                mobile_task_executor, "_launch",
                return_value=packed), mock.patch.object(
                probe_mod, "_capture_probe_snapshot",
                return_value=snapshot):
            result = probe_one(
                item, executors=executors, project_root=root,
                evidence_policy=policy, ttl_seconds=_TTL_7D,
            )
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["failure_reason"], "exit_1")
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-a", "model-a", "verified_readonly_invocation"), valid,
        )
        self.assertIn(
            ("pool-a", "model-a", "verified_isolated_write"), valid,
        )

    def _managed_probe_prober(self, calls, fresh_meta):
        def prober(items, **kwargs):
            calls.extend(
                (item["pool"], item["model"],
                 item["evidence_tier"], item["reason"])
                for item in items
            )
            for item in items:
                key = (item["pool"], item["model"], item["evidence_tier"])
                fingerprint, tool_access, isolation = fresh_meta[key]
                record_evidence(
                    kwargs["project_root"], pool=item["pool"],
                    model=item["model"],
                    evidence_tier=item["evidence_tier"],
                    now_ts=item.get("now_ts", _NOW),
                    ttl_seconds=kwargs.get("ttl_seconds") or _TTL_7D,
                    executor_fingerprint=fingerprint,
                    verified_tool_access=tool_access,
                    verified_sensitive_read_isolation=isolation,
                    sync_global=False,
                )
            return [
                {"pool": item["pool"], "model": item["model"],
                 "evidence_tier": item["evidence_tier"], "ok": True,
                 "failure_reason": None}
                for item in items
            ]
        return prober

    def _select_change_driven_false(self, root, *, models, executors,
                                    exec_roles, audit_roles, policy,
                                    calls, fresh_meta):
        quota = {
            (model["pool"], model["model_id"]): {
                "quota_exhausted": False, "credit_multiplier": 0.8,
            }
            for model in models
        }
        return select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=exec_roles,
            audit_roles=audit_roles, author_families=(),
            now_ts=_NOW, ttl_seconds=_TTL_7D, evidence_policy=policy,
            quota_evidence=quota,
            prober=self._managed_probe_prober(calls, fresh_meta),
            pool_coverage_probe=True, probe_budget=4,
            probe_budget_state={
                "remaining": 4, "probed_keys": set(),
                "failed_pools": set(), "p1_used": 0, "p23_used": 0,
            },
            eager_background_probe=False,
        )

    def _assert_config_changed_reprobe(self, result, calls, expected_key):
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [(*expected_key, "config_changed")])
        self.assertEqual(result["retests"][0]["reason"], "config_changed")
        self.assertTrue(result["retests"][0]["probed"])
        self.assertEqual(result["probe_budget"]["p1_used"], 1)

    def _run_ask_boundary_change_case(self, case, policy):
        base = self.root / f"wp-b01-ask-{case}"
        base.mkdir(parents=True, exist_ok=True)
        calls = []
        if case == "policy_file_changed":
            entry, _paths = _policy_files_profile(base)
            fingerprint = compute_executor_fingerprint(entry, mode="ask")
            _seed_readonly(
                base, fingerprint=fingerprint,
                verified_tool_access="readonly_repo",
                isolation="unverified_host_user",
            )
            _write_policy_artifact(base, "external_policy_files", version=2)
            fingerprint = compute_executor_fingerprint(entry, mode="ask")
        else:
            entry = _simple_readonly_profile(
                base,
                boundary={
                    "tool_access": "readonly_repo",
                    "sensitive_read_isolation": "unverified_host_user",
                },
            )
            fingerprint = compute_executor_fingerprint(entry, mode="ask")
            if case == "old_fingerprint":
                _seed_readonly(
                    base, fingerprint="stale-fingerprint",
                    verified_tool_access="readonly_repo",
                    isolation="unverified_host_user",
                )
            else:
                _seed_readonly(base, fingerprint=fingerprint)
        fresh_meta = {
            ("pool-a", "model-a", "verified_readonly_invocation"):
                (fingerprint, "readonly_repo", "unverified_host_user"),
        }
        result = self._select_change_driven_false(
            base, models=[_MODEL_A], executors=[entry],
            exec_roles=(), audit_roles=("REVIEW-1",), policy=policy,
            calls=calls, fresh_meta=fresh_meta,
        )
        return result, calls

    def _run_work_boundary_change_case(self, policy):
        base = self.root / "wp-b01-work-auto-approve"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "work_exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\n", encoding="utf-8",
        )
        entry = {
            "pool": "pool-w", "model_id": "model-w", "modes": ["work"],
            "declared_readonly": False,
            "argv_template": [
                sys.executable, str(script), "--always-approve",
            ],
            "stdin_mode": "prompt",
            "capability_boundary": {"work_approval_mode": "auto_approve"},
        }
        fingerprint = compute_executor_fingerprint(entry, mode="work")
        record_evidence(
            base, pool="pool-w", model="model-w",
            evidence_tier="verified_isolated_write",
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
            executor_fingerprint="stale-fingerprint",
        )
        calls = []
        model = {
            "pool": "pool-w", "model_id": "model-w", "runtime": "pool-w",
            "origin_family": "fam-w", "capability_tier": "tier_e2",
            "model_source": "official",
        }
        fresh_meta = {
            ("pool-w", "model-w", "verified_isolated_write"):
                (fingerprint, None, None),
        }
        result = self._select_change_driven_false(
            base, models=[model], executors=[entry],
            exec_roles=("EXEC-E2",), audit_roles=(), policy=policy,
            calls=calls, fresh_meta=fresh_meta,
        )
        return result, calls

    def _run_historical_select(self, mode, policy):
        base = self.root / f"wp-b01-historical-{mode}"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "historical_exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\n", encoding="utf-8",
        )
        if mode == "ask":
            entry = {
                "pool": "pool-a", "model_id": "model-a", "modes": ["ask"],
                "declared_readonly": True,
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }
            model = _MODEL_A
            tier = "verified_readonly_invocation"
            exec_roles, audit_roles = (), ("REVIEW-1",)
            seats_key = "audit_seats"
        else:
            entry = {
                "pool": "pool-a", "model_id": "model-a", "modes": ["work"],
                "declared_readonly": False,
                "argv_template": [sys.executable, str(script)],
                "stdin_mode": "prompt",
            }
            model = {
                "pool": "pool-a", "model_id": "model-a", "runtime": "pool-a",
                "origin_family": "fam-a", "capability_tier": "tier_e2",
                "model_source": "official",
            }
            tier = "verified_isolated_write"
            exec_roles, audit_roles = ("EXEC-E2",), ()
            seats_key = "exec_seats"
        record_evidence(
            base, pool="pool-a", model="model-a", evidence_tier=tier,
            now_ts=_NOW - 10, ttl_seconds=_TTL_7D,
            executor_fingerprint="legacy-fingerprint",
        )
        calls = []
        result = self._select_change_driven_false(
            base, models=[model], executors=[entry],
            exec_roles=exec_roles, audit_roles=audit_roles, policy=policy,
            calls=calls, fresh_meta={},
        )
        return result, calls, seats_key, tier

    def test_change_driven_reprobe_false_still_enforces_permission_boundary_fingerprints_and_p1(self):
        policy = resolve_evidence_policy({
            "capability_evidence_policy": {"change_driven_reprobe": False},
        })
        self.assertIs(policy["change_driven_reprobe"], False)
        expected_ask = ("pool-a", "model-a", "verified_readonly_invocation")
        for case in ("old_fingerprint", "missing_tool_access",
                     "policy_file_changed"):
            with self.subTest(mode="ask", case=case):
                result, calls = self._run_ask_boundary_change_case(case, policy)
                self._assert_config_changed_reprobe(result, calls, expected_ask)
                self.assertEqual(len(result["audit_seats"]), 1)
                self.assertEqual(
                    result["audit_seats"][0]["evidence"]["recorded_at"], _NOW,
                )
        with self.subTest(mode="work"):
            result, calls = self._run_work_boundary_change_case(policy)
            self._assert_config_changed_reprobe(
                result, calls, ("pool-w", "model-w", "verified_isolated_write"),
            )
            self.assertEqual(len(result["exec_seats"]), 1)
            self.assertEqual(
                result["exec_seats"][0]["evidence"]["recorded_at"], _NOW,
            )
        for mode in ("ask", "work"):
            with self.subTest(mode=mode, case="historical"):
                result, calls, seats_key, tier = self._run_historical_select(
                    mode, policy,
                )
                self.assertTrue(result["ok"], result)
                self.assertEqual(calls, [])
                self.assertEqual(result["retests"], [])
                self.assertEqual(result["probe_budget"]["p1_used"], 0)
                self.assertEqual(result["probe_budget"]["p23_used"], 0)
                seats = result[seats_key]
                self.assertEqual(len(seats), 1)
                self.assertEqual(seats[0]["evidence"]["evidence_tier"], tier)
                self.assertEqual(
                    seats[0]["evidence"]["recorded_at"], _NOW - 10,
                )

    def _assert_omitted_retryable_transient_exemption(self, policy):
        root = self.root / "m01-transient"
        root.mkdir()
        tiers = ("verified_readonly_invocation", "verified_isolated_write")
        for fault_kind in ("rate_limited", "timeout", "transport_closed"):
            with self.subTest(fault_kind=fault_kind):
                model = f"model-{fault_kind}"
                _seed_both_tiers(root, pool="pool-m", model=model)
                outcome = {
                    "ok": False, "exit_code": 1, "error_code": "exit_1",
                    "fault_kind": fault_kind,
                }
                self.assertIsNone(invalidate_from_outcome(
                    root, pool="pool-m", model=model, outcome=outcome,
                    policy=policy, now_ts=_NOW,
                    evidence_tier="verified_readonly_invocation",
                ))
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                for tier in tiers:
                    self.assertIn(("pool-m", model, tier), valid)
        _seed_both_tiers(root, pool="pool-m", model="model-hard-auth")
        hard = {
            "ok": False, "exit_code": 1, "error_code": "executor_timeout",
            "fault_kind": "timeout", "stderr": "not logged in",
        }
        inv = invalidate_from_outcome(
            root, pool="pool-m", model="model-hard-auth", outcome=hard,
            policy=policy, now_ts=_NOW,
            evidence_tier="verified_readonly_invocation",
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:not logged in")
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        for tier in tiers:
            self.assertNotIn(("pool-m", "model-hard-auth", tier), valid)

    def _assert_partial_meta_fallback_renewal(self):
        repo = self.root / "m01-meta-fallback"
        _init_git_repo(repo)
        seed_repo = self.root / "m01-meta-global-seed"
        _init_git_repo(seed_repo)
        fingerprint = "fp-same"
        record_evidence(
            repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 100, ttl_seconds=_TTL_7D,
            executor_fingerprint=fingerprint,
            verified_tool_access="readonly_repo", sync_global=False,
        )
        record_evidence(
            seed_repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW - 50, ttl_seconds=_TTL_7D,
            executor_fingerprint=fingerprint,
            verified_tool_access="readonly_repo",
            verified_sensitive_read_isolation="enforced",
            sync_global=True,
        )
        renewal = renew_evidence_on_invocation(
            repo, pool="pool-a", model="model-a",
            evidence_tier="verified_readonly_invocation",
            now_ts=_NOW, ttl_seconds=_TTL_7D, invoked_at=_NOW - 10,
            executor_fingerprint=fingerprint,
        )
        self.assertTrue(renewal["renewed"], renewal)
        local_valid = read_valid_evidence(
            repo, now_ts=_NOW + 1, include_global=False,
        )
        row = local_valid[("pool-a", "model-a", "verified_readonly_invocation")]
        self.assertEqual(row["verified_tool_access"], "readonly_repo")
        self.assertEqual(row["verified_sensitive_read_isolation"], "enforced")

    def _assert_full_acp_telemetry_keys_rejected(self):
        envelope = {
            "schema": "acp-exec-result/1", "ok": True, "reply_text": "done",
            "telemetry_complete": True, "post_tool_reply_present": False,
            "tool_calls_count": 0, "readonly_tool_calls": 0,
            "mutating_tool_calls": 0, "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [], "denied_outside_paths": [],
        }
        valid = _acp_envelope_outcome(
            json.dumps(envelope), "", 0, 5, "", {},
        )
        self.assertTrue(valid["ok"], valid)
        required_keys = (
            "telemetry_complete", "post_tool_reply_present",
            "tool_calls_count", "readonly_tool_calls",
            "mutating_tool_calls", "denied_tool_calls",
            "denied_mutating_tool_calls", "denied_sensitive_read_calls",
            "denied_sensitive_paths", "denied_outside_paths",
        )
        self.assertEqual(len(required_keys), 10)
        for missing_key in required_keys:
            with self.subTest(missing_key=missing_key):
                incomplete = dict(envelope)
                incomplete.pop(missing_key)
                outcome = _acp_envelope_outcome(
                    json.dumps(incomplete), "", 0, 5, "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(
                    outcome["error_code"], "acp_telemetry_invalid",
                )

    def test_omitted_retryable_transient_exemption_partial_meta_fallback_and_full_telemetry_keys(self):
        policy = {"failure_invalidation": DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        self._assert_omitted_retryable_transient_exemption(policy)
        self._assert_partial_meta_fallback_renewal()
        executor = {"output_mode": "stream_json"}
        cancelled = json.dumps({
            "event": "result",
            "result": {"status": "CANCELLED", "response": "partial"},
        })
        outcome = _json_response_outcome(
            executor, cancelled, "", 0, 5, "", {},
        )
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["error_code"], "stream_json_error_result")
        self._assert_full_acp_telemetry_keys_rejected()


class R7ModelFaultAndPolicyArgvRegressionTests(_TempCase):
    tiers = ("verified_readonly_invocation", "verified_isolated_write")

    def _default_policy(self):
        return with_dispatch_evidence_defaults(resolve_evidence_policy({}))[0]

    def _assert_global_revocation(self, root, pool, model, outcome, policy):
        _seed_both_tiers(root, pool=pool, model=model)
        inv = invalidate_from_outcome(
            root, pool=pool, model=model, outcome=outcome,
            policy=policy, now_ts=_NOW,
            evidence_tier="verified_readonly_invocation",
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        for tier in self.tiers:
            self.assertNotIn((pool, model, tier), valid)

    def _assert_both_tiers_kept(self, root, pool, model, outcome, policy):
        _seed_both_tiers(root, pool=pool, model=model)
        inv = invalidate_from_outcome(
            root, pool=pool, model=model, outcome=outcome,
            policy=policy, now_ts=_NOW,
            evidence_tier="verified_readonly_invocation",
        )
        self.assertIsNone(inv)
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        for tier in self.tiers:
            self.assertIn((pool, model, tier), valid)

    def test_default_policy_model_not_found_revokes_all_tiers_and_acp_error_message(self):
        policy = self._default_policy()
        self.assertEqual(
            policy["failure_invalidation"]["stderr_patterns"],
            DEFAULT_DISPATCH_FAILURE_INVALIDATION["stderr_patterns"],
        )
        variants = (
            ("exit_1", {
                "ok": False, "error_code": "exit_1",
                "fault_kind": "native_failure", "exit_code": 1,
                "retryable": False,
            }),
            ("executor_timeout", {
                "ok": False, "error_code": "executor_timeout",
                "fault_kind": "executor_timeout", "exit_code": -1,
                "retryable": True,
            }),
        )
        texts = ("unknown_model", "invalid model", "invalid_model",
                 "model not found")
        for index, text in enumerate(texts):
            for label, base in variants:
                with self.subTest(text=text, variant=label):
                    root = self.root / f"r7-b01-{label}-{index}"
                    root.mkdir()
                    outcome = {**base, "stderr": f"{text}\n"}
                    self._assert_global_revocation(
                        root, f"pool-r7-b01-{label}-{index}",
                        f"model-r7-b01-{label}-{index}", outcome, policy,
                    )
        acp_root = self.root / "r7-b01-acp-envelope"
        acp_root.mkdir()
        envelope = {
            "schema": "acp-exec-result/1",
            "ok": False, "reply_text": "",
            "telemetry_complete": False,
            "post_tool_reply_present": False,
            "tool_calls_count": 0, "readonly_tool_calls": 0,
            "mutating_tool_calls": 0, "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [], "denied_outside_paths": [],
            "error_message": "model not found", "stderr_tail": "",
            "error_code": "exit_1", "fault_kind": "native_failure",
            "retryable": False,
        }
        outcome = _acp_envelope_outcome(
            json.dumps(envelope), "", 1, 5.0, "", {},
        )
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome.get("error_message"), "model not found")
        self._assert_global_revocation(
            acp_root, "pool-r7-b01-acp", "model-r7-b01-acp", outcome, policy,
        )

    def _cli_and_stream_outcomes(self, stderr):
        cli = mobile_task_executor._outcome(
            "exited", 1, "", stderr, 100.0, False, True,
            "exit", "process_activity", False, 0.0, {}, None,
        )
        stdout = json.dumps({"type": "assistant", "message": "partial"})
        stream = _json_response_outcome(
            {"output_mode": "stream_json"}, stdout, stderr,
            1, 5.0, stderr[-600:], {},
        )
        return cli, stream

    def test_http_429_transient_capacity_exemption_via_outcome_paths(self):
        policy = self._default_policy()
        stderr = "HTTP 429 RESOURCE_EXHAUSTED: Quota exceeded for requests\n"
        cli, stream = self._cli_and_stream_outcomes(stderr)
        for label, outcome in (("cli", cli), ("stream_json", stream)):
            with self.subTest(path=label):
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(outcome.get("fault_kind"), "capacity_exhausted")
                self.assertIs(outcome.get("retryable"), True)
                root = self.root / f"r7-b02-transient-{label}"
                root.mkdir()
                self._assert_both_tiers_kept(
                    root, f"pool-r7-b02-{label}", f"model-r7-b02-{label}",
                    outcome, policy,
                )

    def test_stream_json_terminal_capacity_429_with_empty_stderr_keeps_both_tiers(self):
        policy = self._default_policy()
        executor = {"output_mode": "stream_json"}
        transient = (
            ("top", {
                "type": "result", "status": "ERROR",
                "fault_kind": "capacity_exhausted", "retryable": True,
                "error": "HTTP 429 RESOURCE_EXHAUSTED",
            }),
            ("nested", {
                "type": "result",
                "result": {
                    "status": "ERROR",
                    "message": "HTTP 429 RESOURCE_EXHAUSTED",
                },
            }),
        )
        for label, terminal in transient:
            with self.subTest(terminal=label):
                outcome = _json_response_outcome(
                    executor, json.dumps(terminal), "", 0, 5.0, "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(outcome["stderr"], "")
                self.assertEqual(
                    outcome["error_code"], "stream_json_error_result",
                )
                self.assertEqual(
                    outcome.get("fault_kind"), "capacity_exhausted",
                )
                self.assertIs(outcome.get("retryable"), True)
                root = self.root / f"r15-b01-transient-{label}"
                root.mkdir()
                self._assert_both_tiers_kept(
                    root, f"pool-r15-b01-{label}",
                    f"model-r15-b01-{label}", outcome, policy,
                )
        for label, message in (
            ("403", "HTTP 403 Forbidden"),
            ("auth", "Authentication failed"),
        ):
            with self.subTest(hard=label):
                terminal = {
                    "type": "result", "status": "ERROR", "error": message,
                }
                outcome = _json_response_outcome(
                    executor, json.dumps(terminal), "", 0, 5.0, "", {},
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(outcome["stderr"], "")
                root = self.root / f"r15-b01-hard-{label}"
                root.mkdir()
                self._assert_global_revocation(
                    root, f"pool-r15-b01-hard-{label}",
                    f"model-r15-b01-hard-{label}", outcome, policy,
                )

    def test_http_429_hard_fault_precedence_and_benign_429_not_annotated(self):
        policy = self._default_policy()
        transient = "HTTP 429 RESOURCE_EXHAUSTED: Quota exceeded\n"
        for label, hard in (
            ("http_401", "HTTP 401 Unauthorized\n"),
            ("model_not_found", "model not found\n"),
        ):
            for path in ("cli", "stream_json"):
                with self.subTest(hard=label, path=path):
                    cli, stream = self._cli_and_stream_outcomes(hard + transient)
                    outcome = cli if path == "cli" else stream
                    root = self.root / f"r7-b02-hard-{label}-{path}"
                    root.mkdir()
                    self._assert_global_revocation(
                        root, f"pool-r7-b02-hard-{label}-{path}",
                        f"model-r7-b02-hard-{label}-{path}", outcome, policy,
                    )
        benign = "processed 429 files\n"
        cli, stream = self._cli_and_stream_outcomes(benign)
        for label, outcome in (("cli", cli), ("stream_json", stream)):
            with self.subTest(benign=label):
                self.assertNotEqual(
                    outcome.get("fault_kind"), "capacity_exhausted",
                )

    def _env_policy_entry(self, base):
        base.mkdir(parents=True, exist_ok=True)
        script = base / "env-policy-exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        common = [
            sys.executable, str(script),
            "--settings", "${COOP_TEST_POLICY_FILE}",
            "--agent-profile=${COOP_TEST_AGENT_PROFILE}",
            "--prompt-file", "{prompt_file}",
            "--output", "{output_file}",
            "--project-root", "{project_root}",
            "--literal", "plain/relative/path.txt",
        ]
        ask_argv = [*common, "--permission-policy", "allow_readonly"]
        work_argv = [
            *common, "--permission-policy", "allow_all", "--always-approve",
        ]
        return {
            "pool": "pool-r7-env",
            "model_id": "model-r7-env",
            "modes": ["ask", "work"],
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "unverified_host_user",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }

    def test_env_var_policy_paths_expand_in_launched_argv_for_ask_and_work(self):
        base = self.root / "r7-b03-env-policy"
        settings = _write_policy_artifact(base, "--settings", 1)
        agent_profile = _write_policy_artifact(base, "--agent-profile", 1)
        entry = self._env_policy_entry(base)
        env = {
            "COOP_TEST_POLICY_FILE": str(settings),
            "COOP_TEST_AGENT_PROFILE": str(agent_profile),
        }
        captured = {}

        def fake_launch(executor, argv, *args, **kwargs):
            del executor, args, kwargs
            captured["argv"] = list(argv)
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
            }

        with mock.patch.dict(os.environ, env):
            expected_settings = str(
                profile_mod._expand_policy_path(
                    "${COOP_TEST_POLICY_FILE}",
                ).resolve()
            )
            expected_profile = str(
                profile_mod._expand_policy_path(
                    "${COOP_TEST_AGENT_PROFILE}",
                ).resolve()
            )
            self.assertTrue(Path(expected_settings).samefile(settings))
            self.assertTrue(Path(expected_profile).samefile(agent_profile))
            self.assertEqual(
                validate_readonly_tool_access(entry), "readonly_repo",
            )
            self.assertEqual(
                validate_work_approval_mode(entry), "auto_approve",
            )
            for mode in ("ask", "work"):
                with self.subTest(mode=mode):
                    captured.clear()
                    before = compute_executor_fingerprint(entry, mode=mode)
                    self.assertIsNotNone(before)
                    runnable = profile_mod.match_executor_profile(
                        [entry], "pool-r7-env", "model-r7-env", mode=mode,
                    )
                    self.assertIsNotNone(runnable)
                    with mock.patch.object(
                            mobile_task_executor, "_launch",
                            side_effect=fake_launch):
                        outcome = run_declarative_executor(
                            runnable, "hello", base,
                        )
                    self.assertTrue(outcome["ok"], outcome)
                    self.assertEqual(
                        compute_executor_fingerprint(entry, mode=mode), before,
                    )
                    argv = captured["argv"]
                    self.assertEqual(
                        argv[argv.index("--settings") + 1], expected_settings,
                    )
                    self.assertIn(
                        f"--agent-profile={expected_profile}", argv,
                    )
                    joined = "\n".join(argv)
                    self.assertNotIn("${COOP_TEST_POLICY_FILE}", joined)
                    self.assertNotIn("${COOP_TEST_AGENT_PROFILE}", joined)
                    prompt_path = argv[argv.index("--prompt-file") + 1]
                    self.assertNotIn("{prompt_file}", prompt_path)
                    self.assertTrue(prompt_path.endswith("prompt.md"))
                    self.assertNotIn("{output_file}", joined)
                    self.assertNotIn("{project_root}", joined)
                    self.assertEqual(
                        argv[argv.index("--literal") + 1],
                        "plain/relative/path.txt",
                    )

    def _env_override_policy_entry(self, base):
        script = base / "env-override-exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        common = [
            sys.executable, str(script),
            "--settings", "${COOP_TEST_POLICY_FILE}",
            "--prompt-file", "{prompt_file}",
            "--output", "{output_file}",
            "--project-root", "{project_root}",
        ]
        ask_argv = [*common, "--permission-policy", "allow_readonly"]
        work_argv = [
            *common, "--permission-policy", "allow_all", "--always-approve",
        ]
        return {
            "pool": "pool-r7-env-override",
            "model_id": "model-r7-env-override",
            "modes": ["ask", "work"],
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "unverified_host_user",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }

    def test_executor_env_override_governs_validation_fingerprint_and_launch(self):
        base = self.root / "r7-b03-env-override"
        base.mkdir()
        file_a = base / "host-settings.json"
        file_b = base / "executor-settings.json"
        _write_policy_artifact(base, "--settings", version=1)
        file_b.write_text(
            file_a.parent.joinpath("settings.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        entry = self._env_override_policy_entry(base)
        entry["env"] = {"COOP_TEST_POLICY_FILE": str(file_b)}
        captured = {}

        def fake_launch(executor, argv, *args, **kwargs):
            del executor, args, kwargs
            captured["argv"] = list(argv)
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
            }

        with mock.patch.dict(
                os.environ, {"COOP_TEST_POLICY_FILE": str(file_a)}):
            self.assertEqual(
                validate_readonly_tool_access(entry), "readonly_repo",
            )
            self.assertEqual(
                validate_work_approval_mode(entry), "auto_approve",
            )
            version = 1
            for mode in ("ask", "work"):
                with self.subTest(mode=mode):
                    before = compute_executor_fingerprint(entry, mode=mode)
                    version += 1
                    _write_policy_artifact(
                        base, "--settings", version=version,
                    )
                    file_b.write_text(
                        (base / "settings.json").read_text(encoding="utf-8"),
                        encoding="utf-8",
                    )
                    after_b = compute_executor_fingerprint(entry, mode=mode)
                    self.assertNotEqual(before, after_b)
                    file_a.write_text(
                        f"not-json-version-{version}\n", encoding="utf-8",
                    )
                    after_a = compute_executor_fingerprint(entry, mode=mode)
                    self.assertEqual(after_b, after_a)
                    self.assertEqual(
                        validate_readonly_tool_access(entry), "readonly_repo",
                    )
                    self.assertEqual(
                        validate_work_approval_mode(entry), "auto_approve",
                    )
                    runnable = profile_mod.match_executor_profile(
                        [entry], "pool-r7-env-override",
                        "model-r7-env-override", mode=mode,
                    )
                    self.assertIsNotNone(runnable)
                    captured.clear()
                    with mock.patch.object(
                            mobile_task_executor, "_launch",
                            side_effect=fake_launch):
                        outcome = run_declarative_executor(
                            runnable, "hello", base,
                        )
                    self.assertTrue(outcome["ok"], outcome)
                    argv = captured["argv"]
                    settings_path = argv[argv.index("--settings") + 1]
                    self.assertEqual(settings_path, str(file_b.resolve()))
                    self.assertNotIn(
                        "${COOP_TEST_POLICY_FILE}", "\n".join(argv),
                    )

    def _acp_failure_outcome(self, *, error_message, fault_kind="native_failure",
                             retryable=False, error_code="exit_1", rc=1):
        envelope = {
            "schema": "acp-exec-result/1", "ok": False, "reply_text": "",
            "telemetry_complete": False, "post_tool_reply_present": False,
            "tool_calls_count": 0, "readonly_tool_calls": 0,
            "mutating_tool_calls": 0, "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [], "denied_outside_paths": [],
            "error_message": error_message, "stderr_tail": "",
            "error_code": error_code, "fault_kind": fault_kind,
            "retryable": retryable,
        }
        return _acp_envelope_outcome(
            json.dumps(envelope), "", rc, 5.0, "", {},
        )

    def test_default_policy_transient_403_text_and_auth_success_keep_both_tiers(self):
        policy = self._default_policy()
        for index, message in enumerate((
            "HTTP 429 RESOURCE_EXHAUSTED: Retry in 403ms",
            "HTTP 429 RESOURCE_EXHAUSTED: retry in 403s",
        )):
            with self.subTest(acp_message=message):
                root = self.root / f"r7-b02-transient-acp-{index}"
                root.mkdir()
                outcome = self._acp_failure_outcome(
                    error_message=message,
                    fault_kind="capacity_exhausted",
                    retryable=True,
                    error_code="exit_1",
                )
                self.assertEqual(outcome.get("exit_code"), 1)
                self.assertEqual(outcome.get("error_code"), "exit_1")
                self.assertEqual(
                    outcome.get("fault_kind"), "capacity_exhausted",
                )
                self.assertIs(outcome.get("retryable"), True)
                self._assert_both_tiers_kept(
                    root, f"pool-r7-b02-acp-{index}",
                    f"model-r7-b02-acp-{index}", outcome, policy,
                )
        cli = mobile_task_executor._outcome(
            "exited", 1, "", "Using OAuth. HTTP 429 Too Many Requests",
            100.0, False, True, "exit", "process_activity", False, 0.0,
            {}, None,
        )
        self.assertEqual(cli.get("fault_kind"), "capacity_exhausted")
        self.assertIs(cli.get("retryable"), True)
        cli_root = self.root / "r7-b02-transient-cli-oauth"
        cli_root.mkdir()
        self._assert_both_tiers_kept(
            cli_root, "pool-r7-b02-cli", "model-r7-b02-cli", cli, policy,
        )
        timeout = {
            "ok": False, "error_code": "executor_timeout",
            "fault_kind": "executor_timeout", "exit_code": -1,
            "retryable": True, "stderr": "Authentication succeeded\n",
        }
        timeout_root = self.root / "r7-b02-transient-timeout-auth-ok"
        timeout_root.mkdir()
        self._assert_both_tiers_kept(
            timeout_root, "pool-r7-b02-timeout", "model-r7-b02-timeout",
            timeout, policy,
        )

    def _classified_acp_outcome(self, message, stderr_tail=""):
        err = classify_acp_error(message, stderr_tail=stderr_tail)
        envelope = {
            "schema": "acp-exec-result/1", "ok": False, "reply_text": "",
            "telemetry_complete": False, "post_tool_reply_present": False,
            "tool_calls_count": 0, "readonly_tool_calls": 0,
            "mutating_tool_calls": 0, "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [], "denied_outside_paths": [],
            "error_message": str(err), "stderr_tail": err.diagnostic or "",
            "error_code": "exit_1",
            "fault_kind": err.fault_kind, "retryable": err.retryable,
        }
        return _acp_envelope_outcome(
            json.dumps(envelope), "", 1, 5.0, "", {},
        )

    def test_classified_acp_429_auth_success_keeps_tiers_and_hard_auth_revokes(self):
        policy = self._default_policy()
        keep = self._classified_acp_outcome(
            "HTTP 429 RESOURCE_EXHAUSTED",
            stderr_tail="Authentication succeeded\n",
        )
        self.assertEqual(keep.get("fault_kind"), "capacity_exhausted")
        self.assertIs(keep.get("retryable"), True)
        keep_root = self.root / "r8-b01-keep"
        keep_root.mkdir()
        self._assert_both_tiers_kept(
            keep_root, "pool-r8-b01-keep", "model-r8-b01-keep",
            keep, policy,
        )
        for label, message in (
            ("auth_failed", "Authentication failed"),
            ("http_403", "HTTP 403 Forbidden"),
        ):
            with self.subTest(message=message):
                outcome = self._classified_acp_outcome(message)
                self.assertEqual(outcome.get("fault_kind"), "auth_required")
                self.assertIs(outcome.get("retryable"), False)
                root = self.root / f"r8-b01-hard-{label}"
                root.mkdir()
                self._assert_global_revocation(
                    root, f"pool-r8-b01-hard-{label}",
                    f"model-r8-b01-hard-{label}", outcome, policy,
                )

    def test_dynamic_mode_policy_placeholder_binds_validation_fingerprint_and_argv(self):
        base = self.root / "r8-b02-mode-placeholder"
        base.mkdir()
        ask_policy = base / "ask-policy.json"
        work_policy = base / "work-policy.json"
        host_policy = base / "host-policy.json"
        base_policy = {
            "permissions": {
                "deny": ["write_file", "edit_file", "command"],
            },
        }
        for path, version in (
            (ask_policy, 1), (work_policy, 1), (host_policy, 1),
        ):
            _write_json(path, {**base_policy, "version": version})
        entry = self._env_override_policy_entry(base)
        entry["env"] = {
            "COOP_TEST_POLICY_FILE": str(base / "{mode}-policy.json"),
        }
        captured = {}

        def fake_launch(executor, argv, *args, **kwargs):
            del executor, args, kwargs
            captured["argv"] = list(argv)
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
            }

        with mock.patch.dict(
                os.environ, {"COOP_TEST_POLICY_FILE": str(host_policy)}):
            self.assertEqual(
                validate_readonly_tool_access(entry), "readonly_repo",
            )
            self.assertEqual(
                validate_work_approval_mode(entry), "auto_approve",
            )
            ask_before = compute_executor_fingerprint(entry, mode="ask")
            work_before = compute_executor_fingerprint(entry, mode="work")
            _write_json(ask_policy, {**base_policy, "version": 2})
            self.assertNotEqual(
                compute_executor_fingerprint(entry, mode="ask"), ask_before,
            )
            self.assertEqual(
                compute_executor_fingerprint(entry, mode="work"), work_before,
            )
            _write_json(work_policy, {**base_policy, "version": 2})
            self.assertNotEqual(
                compute_executor_fingerprint(entry, mode="work"), work_before,
            )
            for mode, expected in (("ask", ask_policy), ("work", work_policy)):
                with self.subTest(mode=mode):
                    runnable = profile_mod.match_executor_profile(
                        [entry], "pool-r7-env-override",
                        "model-r7-env-override", mode=mode,
                    )
                    self.assertIsNotNone(runnable)
                    captured.clear()
                    with mock.patch.object(
                            mobile_task_executor, "_launch",
                            side_effect=fake_launch):
                        outcome = run_declarative_executor(
                            runnable, "hello", base,
                        )
                    self.assertTrue(outcome["ok"], outcome)
                    argv = captured["argv"]
                    self.assertEqual(
                        argv[argv.index("--settings") + 1],
                        str(expected.resolve()),
                    )
                    joined = "\n".join(argv)
                    self.assertNotIn(host_policy.name, joined)
                    self.assertNotIn("{mode}", joined)

    def test_dynamic_runtime_placeholder_env_fails_closed_without_host_fallback(self):
        base = self.root / "r8-b02-runtime-placeholder"
        base.mkdir()
        host_policy = _write_policy_artifact(base, "--settings", 1)
        entry = self._env_override_policy_entry(base)
        entry["env"] = {
            "COOP_TEST_POLICY_FILE": "{project_root}/dynamic.json",
        }
        with mock.patch.dict(
                os.environ, {"COOP_TEST_POLICY_FILE": str(host_policy)}):
            for validator in (
                validate_readonly_tool_access, validate_work_approval_mode,
            ):
                with self.subTest(validator=validator.__name__):
                    with self.assertRaises(DispatchProfileError) as ctx:
                        validator(entry)
                    self.assertEqual(
                        ctx.exception.code, "external_policy_file_unreadable",
                    )

    def test_default_policy_real_403_and_auth_failure_revoke_all_tiers(self):
        policy = self._default_policy()
        variants = (
            ("timeout", {
                "ok": False, "error_code": "executor_timeout",
                "fault_kind": "executor_timeout", "exit_code": -1,
                "retryable": True,
            }),
            ("failure", {
                "ok": False, "error_code": "exit_1",
                "fault_kind": "native_failure", "exit_code": 1,
                "retryable": False,
            }),
        )
        texts = ("HTTP/1.1 403 Forbidden\n", "Authentication failed\n")
        index = 0
        for label, base in variants:
            for text in texts:
                with self.subTest(channel="stderr", variant=label, text=text.strip()):
                    root = self.root / f"r7-b02-hard-stderr-{index}"
                    root.mkdir()
                    outcome = {**base, "stderr": text}
                    self._assert_global_revocation(
                        root, f"pool-r7-b02-hard-s-{index}",
                        f"model-r7-b02-hard-s-{index}", outcome, policy,
                    )
                    index += 1
                with self.subTest(channel="acp_message", variant=label, text=text.strip()):
                    root = self.root / f"r7-b02-hard-acp-{index}"
                    root.mkdir()
                    outcome = self._acp_failure_outcome(
                        error_message=text.strip(),
                        fault_kind=base["fault_kind"],
                        retryable=base["retryable"],
                        error_code=base["error_code"],
                    )
                    self._assert_global_revocation(
                        root, f"pool-r7-b02-hard-a-{index}",
                        f"model-r7-b02-hard-a-{index}", outcome, policy,
                    )
                    index += 1

    def _mixed_hierarchy_stream_outcome(self, nested_error):
        executor = {
            "pool": "pool-r16-mixed", "model_id": "model-r16-mixed",
            "output_mode": "stream_json",
        }
        terminal = {
            "type": "result", "status": "ERROR",
            "message": "Request failed",
            "result": {"error": nested_error},
        }
        return executor, mobile_task_executor._outcome(
            "exited", 0, json.dumps(terminal), "", 5.0, False, True,
            "exit", "process_activity", False, 0.0, executor, None,
        )

    def test_mixed_hierarchy_stream_json_terminal_429_keeps_both_tiers(self):
        policy = self._default_policy()
        executor, outcome = self._mixed_hierarchy_stream_outcome(
            "HTTP 429 RESOURCE_EXHAUSTED",
        )
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["stderr"], "")
        self.assertEqual(outcome["exit_code"], 0)
        self.assertEqual(outcome["error_code"], "stream_json_error_result")
        self.assertEqual(outcome.get("fault_kind"), "capacity_exhausted")
        self.assertIs(outcome.get("retryable"), True)
        root = self.root / "r16-b01-mixed-429"
        root.mkdir()
        pool, model = "pool-r16-429", "model-r16-429"
        _seed_both_tiers(root, pool=pool, model=model)
        runnable = {**executor, "pool": pool, "model_id": model}
        with mock.patch.object(
                mobile_task_executor, "invalidate_from_outcome",
                wraps=ledger_mod.invalidate_from_outcome) as inv_spy:
            inv = mobile_task_executor._invalidate_evidence(
                policy, runnable, outcome, root, now_ts=_NOW,
                invalidation_tier="verified_readonly_invocation",
            )
        self.assertEqual(inv_spy.call_count, 1)
        self.assertIsNone(inv)
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        for tier in self.tiers:
            self.assertIn((pool, model, tier), valid)

    def test_mixed_hierarchy_stream_json_terminal_403_revokes_both_tiers(self):
        policy = self._default_policy()
        executor, outcome = self._mixed_hierarchy_stream_outcome(
            "HTTP 403 Forbidden",
        )
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["stderr"], "")
        self.assertEqual(outcome["exit_code"], 0)
        self.assertEqual(outcome["error_code"], "stream_json_error_result")
        root = self.root / "r16-b01-mixed-403"
        root.mkdir()
        pool, model = "pool-r16-403", "model-r16-403"
        _seed_both_tiers(root, pool=pool, model=model)
        runnable = {**executor, "pool": pool, "model_id": model}
        with mock.patch.object(
                mobile_task_executor, "invalidate_from_outcome",
                wraps=ledger_mod.invalidate_from_outcome) as inv_spy:
            inv = mobile_task_executor._invalidate_evidence(
                policy, runnable, outcome, root, now_ts=_NOW,
                invalidation_tier="verified_readonly_invocation",
            )
        self.assertEqual(inv_spy.call_count, 1)
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:403")
        valid = read_valid_evidence(root, now_ts=_NOW + 1)
        for tier in self.tiers:
            self.assertNotIn((pool, model, tier), valid)

    def test_local_tool_denial_timeout_keeps_both_tiers_and_exit_single_tier(self):
        policy = self._default_policy()
        timeout_executor = {
            "pool": "pool-r16-local-timeout",
            "model_id": "model-r16-local-timeout",
        }
        timeout = {
            "ok": False, "error_code": "executor_timeout",
            "fault_kind": "executor_timeout", "exit_code": -1,
            "retryable": True, "stderr": "Terminal access denied",
        }
        timeout_root = self.root / "r16-b01-local-timeout"
        timeout_root.mkdir()
        _seed_both_tiers(
            timeout_root, pool="pool-r16-local-timeout",
            model="model-r16-local-timeout",
        )
        inv = mobile_task_executor._invalidate_evidence(
            policy, timeout_executor, timeout, timeout_root, now_ts=_NOW,
            invalidation_tier="verified_readonly_invocation",
        )
        self.assertIsNone(inv)
        valid = read_valid_evidence(timeout_root, now_ts=_NOW + 1)
        for tier in self.tiers:
            self.assertIn(
                ("pool-r16-local-timeout", "model-r16-local-timeout", tier),
                valid,
            )
        exit_executor = {
            "pool": "pool-r16-local-exit", "model_id": "model-r16-local-exit",
        }
        exit_outcome = {
            "ok": False, "error_code": "exit_1",
            "fault_kind": "native_failure", "exit_code": 1,
            "retryable": False, "stderr": "Terminal access denied",
        }
        exit_root = self.root / "r16-b01-local-exit"
        exit_root.mkdir()
        _seed_both_tiers(
            exit_root, pool="pool-r16-local-exit",
            model="model-r16-local-exit",
        )
        inv = mobile_task_executor._invalidate_evidence(
            policy, exit_executor, exit_outcome, exit_root, now_ts=_NOW,
            invalidation_tier="verified_readonly_invocation",
        )
        self.assertIsNotNone(inv)
        self.assertTrue(inv["invalidated"])
        self.assertEqual(inv["reason"], "failure:exit_1")
        self.assertEqual(inv["evidence_tier"], self.tiers[0])
        valid = read_valid_evidence(exit_root, now_ts=_NOW + 1)
        self.assertNotIn(
            ("pool-r16-local-exit", "model-r16-local-exit", self.tiers[0]),
            valid,
        )
        self.assertIn(
            ("pool-r16-local-exit", "model-r16-local-exit", self.tiers[1]),
            valid,
        )

    def test_real_auth_failures_still_revoke_all_tiers(self):
        policy = self._default_policy()
        for index, text in enumerate((
            "HTTP/1.1 403 Forbidden",
            "Authentication failed",
        )):
            with self.subTest(text=text):
                root = self.root / f"r16-b01-real-auth-{index}"
                root.mkdir()
                outcome = {
                    "ok": False, "error_code": "exit_1",
                    "fault_kind": "native_failure", "exit_code": 1,
                    "retryable": False, "stderr": text,
                }
                self._assert_global_revocation(
                    root, f"pool-r16-real-{index}",
                    f"model-r16-real-{index}", outcome, policy,
                )

    def _stream_terminal_outcome(self, terminal):
        stdout = "\n".join((
            json.dumps({"type": "assistant", "message": "partial"}),
            json.dumps(terminal),
        ))
        return _json_response_outcome(
            {"output_mode": "stream_json"}, stdout, "", 0, 5.0, "", {},
        )

    def test_stream_json_structured_transient_error_codes_keep_both_tiers(self):
        policy = self._default_policy()
        cases = (
            ("top_rate_limited", {
                "type": "result", "status": "ERROR",
                "error_code": "rate_limited", "retryable": True,
            }, "rate_limited"),
            ("nested_rate_limited", {
                "type": "result",
                "result": {
                    "status": "ERROR",
                    "error_code": "rate_limited", "retryable": True,
                },
            }, "rate_limited"),
            ("nested_idle_timeout", {
                "type": "result",
                "result": {
                    "status": "ERROR",
                    "error_code": "idle_timeout", "retryable": True,
                },
            }, "idle_timeout"),
        )
        for label, terminal, expected_fault in cases:
            outcome = self._stream_terminal_outcome(terminal)
            self.assertFalse(outcome["ok"], outcome)
            self.assertEqual(
                outcome["error_code"], "stream_json_error_result",
            )
            self.assertEqual(outcome.get("fault_kind"), expected_fault)
            self.assertIs(outcome.get("retryable"), True)
            for mode in ("ask", "work"):
                for evidence_tier in self.tiers:
                    label_key = f"{label}-{mode}-{evidence_tier}"
                    root = self.root / f"fix18-keep-{label_key}"
                    root.mkdir()
                    pool, model = f"pool-{label_key}", f"model-{label_key}"
                    _seed_both_tiers(root, pool=pool, model=model)
                    with self.subTest(
                            terminal=label, mode=mode,
                            evidence_tier=evidence_tier):
                        inv = invalidate_from_outcome(
                            root, pool=pool, model=model,
                            outcome=outcome, policy=policy, now_ts=_NOW,
                            evidence_tier=evidence_tier,
                        )
                        self.assertIsNone(inv)
                        valid = read_valid_evidence(root, now_ts=_NOW + 1)
                        rows = ledger_mod.load_evidence_records(root)
                        for kept_tier in self.tiers:
                            self.assertIn((pool, model, kept_tier), valid)
                            self.assertEqual(
                                rows[pool][model][kept_tier]["status"],
                                "valid",
                            )

    def test_stream_json_retryable_false_invalidates_only_selected_tier(self):
        policy = self._default_policy()
        terminal = {
            "type": "result",
            "result": {
                "status": "ERROR",
                "error_code": "rate_limited", "retryable": False,
            },
        }
        outcome = self._stream_terminal_outcome(terminal)
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["error_code"], "stream_json_error_result")
        self.assertEqual(outcome.get("fault_kind"), "rate_limited")
        self.assertIs(outcome.get("retryable"), False)
        for mode in ("ask", "work"):
            for evidence_tier in self.tiers:
                label = f"{mode}-{evidence_tier}"
                root = self.root / f"fix18-single-tier-{label}"
                root.mkdir()
                pool, model = f"pool-{label}", f"model-{label}"
                _seed_both_tiers(root, pool=pool, model=model)
                with self.subTest(mode=mode, evidence_tier=evidence_tier):
                    inv = invalidate_from_outcome(
                        root, pool=pool, model=model,
                        outcome=outcome, policy=policy, now_ts=_NOW,
                        evidence_tier=evidence_tier,
                    )
                    self.assertIsNotNone(inv, inv)
                    self.assertTrue(inv["invalidated"])
                    self.assertEqual(inv["evidence_tier"], evidence_tier)
                    rows = ledger_mod.load_evidence_records(root)
                    valid = read_valid_evidence(root, now_ts=_NOW + 1)
                    for tier in self.tiers:
                        expected = (
                            "valid" if tier != evidence_tier else "stale"
                        )
                        self.assertEqual(
                            rows[pool][model][tier]["status"], expected,
                        )
                        key = (pool, model, tier)
                        if tier == evidence_tier:
                            self.assertNotIn(key, valid)
                        else:
                            self.assertIn(key, valid)

    def test_stream_json_hard_auth_fault_precedence_revokes_both_tiers(self):
        policy = self._default_policy()
        terminal = {
            "type": "result", "status": "ERROR",
            "error_code": "rate_limited", "retryable": True,
            "error": "HTTP/1.1 403 Forbidden",
        }
        outcome = self._stream_terminal_outcome(terminal)
        self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(outcome["error_code"], "stream_json_error_result")
        self.assertEqual(outcome.get("fault_kind"), "rate_limited")
        self.assertIs(outcome.get("retryable"), True)
        self.assertIn("403", outcome.get("error_message") or "")
        for mode, tier in (
                ("ask", "verified_readonly_invocation"),
                ("work", "verified_isolated_write")):
            root = self.root / f"fix18-hard-auth-{mode}"
            root.mkdir()
            pool, model = f"pool-hard-{mode}", f"model-hard-{mode}"
            _seed_both_tiers(root, pool=pool, model=model)
            with self.subTest(mode=mode):
                inv = invalidate_from_outcome(
                    root, pool=pool, model=model,
                    outcome=outcome, policy=policy, now_ts=_NOW,
                    evidence_tier=tier,
                )
                self.assertIsNotNone(inv, inv)
                self.assertTrue(inv["invalidated"])
                self.assertEqual(inv["reason"], "failure:403")
                rows = ledger_mod.load_evidence_records(root)
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                for checked_tier in self.tiers:
                    self.assertEqual(
                        rows[pool][model][checked_tier]["status"], "stale",
                    )
                    self.assertNotIn((pool, model, checked_tier), valid)


class R9ModeOverrideAndRelativePolicyRegressionTests(_TempCase):
    def _write_deny_policy(self, path, version=1):
        path = Path(path)
        _write_json(path, {
            "permissions": {"deny": ["write_file", "edit_file", "command"]},
            "version": version,
        })
        return path

    def _capturing_launch(self, captured):
        def fake_launch(executor, argv, *args, **kwargs):
            del executor, args, kwargs
            captured["argv"] = list(argv)
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
            }
        return fake_launch

    def _partial_override_cases(self, base):
        script = base / "partial-exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        ask_policy = self._write_deny_policy(base / "policy-ask.json", 1)
        work_policy = self._write_deny_policy(base / "policy-work.json", 2)
        common = [
            sys.executable, str(script),
            "--settings", str(base / "policy-{mode}.json"),
            "--prompt-file", "{prompt_file}",
            "--output", "{output_file}",
            "--project-root", "{project_root}",
        ]
        ask_argv = [*common, "--permission-policy", "allow_readonly"]
        work_argv = [
            *common, "--permission-policy", "allow_all", "--always-approve",
        ]
        ask_override = {
            "declared_readonly": True,
            "capability_boundary": {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            },
            "argv_template": ask_argv,
        }
        work_fields = {
            "declared_readonly": False,
            "capability_boundary": {"work_approval_mode": "auto_approve"},
            "argv_template": work_argv,
        }
        ask_only = {
            "pool": "pool-r9", "model_id": "model-r9",
            "modes": ["ask", "work"], "stdin_mode": "prompt",
            **work_fields, "mode_overrides": {"ask": ask_override},
        }
        work_only = {
            "pool": "pool-r9", "model_id": "model-r9",
            "modes": ["work", "ask"], "stdin_mode": "prompt",
            **ask_override, "mode_overrides": {"work": work_fields},
        }
        return (
            ("ask_override_request_work", ask_only, "work", work_policy,
             "allow_all"),
            ("work_override_request_ask", work_only, "ask", ask_policy,
             "allow_readonly"),
        )

    def test_partial_mode_override_aligns_startup_argv_fingerprint_and_renewal(self):
        base = self.root / "r9-b01-partial-override"
        base.mkdir(parents=True)
        cases = self._partial_override_cases(base)
        for label, entry, mode, expected_settings, expected_policy in cases:
            with self.subTest(case=label):
                self.assertEqual(
                    validate_readonly_tool_access(entry), "readonly_repo",
                )
                self.assertEqual(
                    validate_work_approval_mode(entry), "auto_approve",
                )
                runnable = profile_mod.match_executor_profile(
                    [entry], "pool-r9", "model-r9", mode=mode,
                )
                self.assertIsNotNone(runnable)
                self.assertEqual(runnable.get("modes"), [mode])
                self.assertIs(
                    runnable.get("declared_readonly"), mode == "ask",
                )
                entry_fp = compute_executor_fingerprint(entry, mode=mode)
                self.assertIsNotNone(entry_fp)
                self.assertEqual(
                    compute_executor_fingerprint(runnable, mode=mode), entry_fp,
                )
                renewal_fp = compute_executor_fingerprint(runnable)
                self.assertEqual(renewal_fp, entry_fp)
                probe_root = self.root / f"r9-b01-probe-{label}"
                probe_root.mkdir()
                tier = (
                    "verified_readonly_invocation" if mode == "ask"
                    else "verified_isolated_write"
                )
                item = {
                    "pool": "pool-r9", "model": "model-r9",
                    "evidence_tier": tier, "now_ts": _NOW,
                }
                probe_meta = (
                    {"ok": True, "failure_reason": None,
                     "tool_access": "readonly_repo",
                     "sensitive_read_isolation": "unverified_host_user"}
                    if mode == "ask" else {"ok": True, "failure_reason": None}
                )
                with mock.patch.object(
                        probe_mod, "_probe_result",
                        return_value=(
                            probe_meta,
                            {"ok": True, "observed_model_id": None},
                        )):
                    probe = probe_one(
                        item, executors=[entry], project_root=probe_root,
                        ttl_seconds=_TTL_7D,
                    )
                self.assertTrue(probe["ok"], probe)
                key = ("pool-r9", "model-r9", tier)
                probe_row = read_valid_evidence(
                    probe_root, now_ts=_NOW + 1,
                )[key]
                self.assertEqual(probe_row["executor_fingerprint"], entry_fp)
                renewal = renew_evidence_on_invocation(
                    probe_root, pool="pool-r9", model="model-r9",
                    evidence_tier=tier, now_ts=_NOW + 5,
                    ttl_seconds=_TTL_7D, invoked_at=_NOW,
                    executor_fingerprint=renewal_fp,
                )
                self.assertTrue(renewal["renewed"], renewal)
                renewed = read_valid_evidence(
                    probe_root, now_ts=_NOW + 6,
                )[key]
                self.assertEqual(
                    renewed["executor_fingerprint"],
                    probe_row["executor_fingerprint"],
                )
                captured = {}
                with mock.patch.object(
                        mobile_task_executor, "_launch",
                        side_effect=self._capturing_launch(captured)):
                    outcome = run_declarative_executor(
                        runnable, "hello", base,
                    )
                self.assertTrue(outcome["ok"], outcome)
                argv = captured["argv"]
                self.assertEqual(
                    argv[argv.index("--settings") + 1],
                    str(expected_settings.resolve()),
                )
                self.assertEqual(
                    argv[argv.index("--permission-policy") + 1],
                    expected_policy,
                )

    def _relative_policy_entry(self, coord_dir):
        ask_policy = self._write_deny_policy(
            coord_dir / "policies" / "ask.json", 1,
        )
        work_policy = self._write_deny_policy(
            coord_dir / "policies" / "work.json", 2,
        )
        script = coord_dir / "relative-exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        common = [
            sys.executable, str(script),
            "--settings", "policies/{mode}.json",
            "--prompt-file", "{prompt_file}",
            "--output", "{output_file}",
            "--project-root", "{project_root}",
        ]
        ask_argv = [*common, "--permission-policy", "allow_readonly"]
        work_argv = [
            *common, "--permission-policy", "allow_all", "--always-approve",
        ]
        entry = {
            "pool": "pool-r9-rel", "model_id": "model-r9-rel",
            "modes": ["ask", "work"],
            "argv_template": work_argv,
            "stdin_mode": "prompt",
            "mode_overrides": {
                "ask": {
                    "declared_readonly": True,
                    "capability_boundary": {
                        "tool_access": "readonly_repo",
                        "sensitive_read_isolation": "unverified_host_user",
                    },
                    "argv_template": ask_argv,
                },
                "work": {
                    "declared_readonly": False,
                    "capability_boundary": {
                        "work_approval_mode": "auto_approve",
                    },
                    "argv_template": work_argv,
                },
            },
        }
        return entry, ask_policy, work_policy

    def test_relative_policy_path_normalizes_same_across_coord_probe_and_exec_dirs(self):
        coord_dir = self.root / "r9-b02-coord"
        probe_ws = self.root / "r9-b02-probe-ws"
        exec_ws = self.root / "r9-b02-exec-ws"
        entry, ask_policy, work_policy = self._relative_policy_entry(coord_dir)
        for ws in (probe_ws, exec_ws):
            (ws / "policies").mkdir(parents=True)
            for mode in ("ask", "work"):
                (ws / "policies" / f"{mode}.json").write_text(
                    "decoy\n", encoding="utf-8",
                )
        previous = os.getcwd()
        os.chdir(coord_dir)
        self.addCleanup(os.chdir, previous)
        self.assertEqual(validate_readonly_tool_access(entry), "readonly_repo")
        self.assertEqual(validate_work_approval_mode(entry), "auto_approve")
        ask_fp = compute_executor_fingerprint(entry, mode="ask")
        work_fp = compute_executor_fingerprint(entry, mode="work")
        self.assertIsNotNone(ask_fp)
        self.assertIsNotNone(work_fp)
        self.assertNotEqual(ask_fp, work_fp)
        self._write_deny_policy(ask_policy, 3)
        self.assertNotEqual(
            compute_executor_fingerprint(entry, mode="ask"), ask_fp,
        )
        self.assertEqual(
            compute_executor_fingerprint(entry, mode="work"), work_fp,
        )
        captured = {}
        for mode, expected_path in (("ask", ask_policy), ("work", work_policy)):
            runnable = profile_mod.match_executor_profile(
                [entry], "pool-r9-rel", "model-r9-rel", mode=mode,
            )
            self.assertIsNotNone(runnable)
            for label, project_root in (
                ("probe_ws", probe_ws), ("exec_ws", exec_ws),
            ):
                with self.subTest(mode=mode, project_root=label):
                    captured.clear()
                    with mock.patch.object(
                            mobile_task_executor, "_launch",
                            side_effect=self._capturing_launch(captured)):
                        outcome = run_declarative_executor(
                            runnable, "hello", project_root,
                        )
                    self.assertTrue(outcome["ok"], outcome)
                    argv = captured["argv"]
                    actual = argv[argv.index("--settings") + 1]
                    self.assertEqual(actual, str(expected_path.resolve()))
                    for ws in (probe_ws, exec_ws):
                        self.assertNotEqual(
                            actual,
                            str((ws / "policies" / f"{mode}.json").resolve()),
                        )


class R17FinalRegressionTests(_TempCase):
    tiers = ("verified_readonly_invocation", "verified_isolated_write")

    def _transport_exception_outcome(self, message, stderr_tail="", *,
                                     eof=False):
        err = classify_acp_error(message, stderr_tail=stderr_tail)
        if eof and err.fault_kind == "native_failure":
            err = AcpTransportError(
                "process_exited", str(err), retryable=True,
                diagnostic=stderr_tail or None,
            )
        envelope = {
            "schema": "acp-exec-result/1", "ok": False, "reply_text": "",
            "telemetry_complete": False, "post_tool_reply_present": False,
            "tool_calls_count": 0, "readonly_tool_calls": 0,
            "mutating_tool_calls": 0, "denied_tool_calls": 0,
            "denied_mutating_tool_calls": 0,
            "denied_sensitive_read_calls": 0,
            "denied_sensitive_paths": [], "denied_outside_paths": [],
            "error_message": str(err), "stderr_tail": err.diagnostic or "",
            "error_code": err.fault_kind,
            "fault_kind": err.fault_kind, "retryable": err.retryable,
        }
        return _acp_envelope_outcome(
            json.dumps(envelope), "", 1, 5.0, "", {},
        )

    def test_ro_exec_r1_b01_classified_acp_exception_envelope_to_ledger(self):
        policy = DEFAULT_CAPABILITY_EVIDENCE_POLICY
        readonly, work = self.tiers
        cases = (
            ("terminal_rpc", "Terminal access denied", "", False,
             "native_failure", True),
            ("terminal_eof",
             "ACP process exited before responding to session/prompt (rc=1)",
             "Terminal access denied", True, "process_exited", True),
            ("rate_limited_terminal_denial", "HTTP 429 RESOURCE_EXHAUSTED",
             "Terminal access denied", False, "capacity_exhausted", True),
            ("forbidden", "HTTP 403 Forbidden", "", False,
             "auth_required", False),
        )
        for label, message, stderr_tail, eof, fault_kind, retryable in cases:
            with self.subTest(case=label):
                root = self.root / f"r17-exec-{label}"
                root.mkdir()
                pool, model = f"pool-r17-{label}", f"model-r17-{label}"
                _seed_both_tiers(root, pool=pool, model=model)
                outcome = self._transport_exception_outcome(
                    message, stderr_tail, eof=eof,
                )
                self.assertFalse(outcome["ok"], outcome)
                self.assertEqual(outcome.get("fault_kind"), fault_kind)
                self.assertIs(outcome.get("retryable"), retryable)
                inv = invalidate_from_outcome(
                    root, pool=pool, model=model, outcome=outcome,
                    policy=policy, now_ts=_NOW, evidence_tier=readonly,
                )
                valid = read_valid_evidence(root, now_ts=_NOW + 1)
                work_key = (pool, model, work)
                if label in ("terminal_rpc", "terminal_eof"):
                    self.assertIn(work_key, valid)
                    if inv is not None:
                        self.assertEqual(inv.get("evidence_tier"), readonly)
                elif label == "rate_limited_terminal_denial":
                    self.assertIsNone(inv)
                    self.assertIn((pool, model, readonly), valid)
                    self.assertIn(work_key, valid)
                else:
                    self.assertIsNotNone(inv)
                    self.assertTrue(inv["invalidated"])
                    self.assertNotIn((pool, model, readonly), valid)
                    self.assertNotIn(work_key, valid)

    def _single_mode_policy_entry(self, base, mode):
        base.mkdir(parents=True, exist_ok=True)
        script = base / f"single-{mode}-exec.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.stdout.write('OK')\n",
            encoding="utf-8",
        )
        settings = _write_policy_artifact(base, "--settings", 1)
        agent_profile = _write_policy_artifact(base, "--agent-profile", 1)
        argv = [sys.executable, str(script)]
        if mode == "work":
            argv.extend(["--permission-policy", "allow_all"])
            boundary = {"work_approval_mode": "auto_approve"}
        else:
            boundary = {
                "tool_access": "readonly_repo",
                "sensitive_read_isolation": "unverified_host_user",
            }
        entry = {
            "pool": f"pool-r17-single-{mode}",
            "model_id": f"model-r17-single-{mode}",
            "modes": [mode],
            "declared_readonly": mode == "ask",
            "argv_template": argv,
            "stdin_mode": "prompt",
            "capability_boundary": boundary,
            "non_interactive": {"argv": [
                "--settings", str(settings),
                "--agent-profile", str(agent_profile),
            ]},
        }
        return entry, settings, agent_profile

    def _capturing_launch(self, captured):
        def fake_launch(executor, argv, *args, **kwargs):
            del executor, args, kwargs
            captured["argv"] = list(argv)
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
            }
        return fake_launch

    def _assert_non_interactive_launch(self, entry, base, settings,
                                       agent_profile):
        captured = {}
        with mock.patch.object(
                mobile_task_executor, "_launch",
                side_effect=self._capturing_launch(captured)):
            outcome = run_declarative_executor(entry, "hello", base)
        self.assertTrue(outcome["ok"], outcome)
        argv = captured["argv"]
        self.assertEqual(argv.count("--settings"), 1)
        self.assertEqual(argv.count("--agent-profile"), 1)
        self.assertEqual(
            argv[argv.index("--settings") + 1], str(settings.resolve()),
        )
        self.assertEqual(
            argv[argv.index("--agent-profile") + 1],
            str(agent_profile.resolve()),
        )

    def test_ro_wp_probe_r1_b01_single_mode_non_interactive_policy_chain(self):
        for mode in ("ask", "work"):
            with self.subTest(mode=mode):
                base = self.root / f"r17-probe-b01-{mode}"
                entry, settings, agent_profile = (
                    self._single_mode_policy_entry(base, mode)
                )
                self.assertNotIn("--settings", entry["argv_template"])
                self.assertNotIn("--agent-profile", entry["argv_template"])
                if mode == "ask":
                    self.assertEqual(
                        validate_readonly_tool_access(entry), "readonly_repo",
                    )
                    self.assertTrue(probe_mod._write_denial_proven(
                        entry, {"denied_mutating_tool_calls": 0},
                    ))
                else:
                    self.assertEqual(
                        validate_work_approval_mode(entry), "auto_approve",
                    )
                before = compute_executor_fingerprint(entry, mode=mode)
                _write_policy_artifact(base, "--settings", 2)
                after_settings = compute_executor_fingerprint(
                    entry, mode=mode,
                )
                self.assertNotEqual(before, after_settings)
                _write_policy_artifact(base, "--agent-profile", 2)
                after_profile = compute_executor_fingerprint(
                    entry, mode=mode,
                )
                self.assertNotEqual(after_settings, after_profile)
                chosen = select_turn_executor(
                    base, mode=mode, executors=[entry], effective_config={},
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(
                    chosen["argv_template"].count("--settings"), 1,
                )
                self.assertEqual(
                    chosen["argv_template"].count("--agent-profile"), 1,
                )
                self._assert_non_interactive_launch(
                    chosen, base, settings, agent_profile,
                )
                self._assert_non_interactive_launch(
                    entry, base, settings, agent_profile,
                )

    def test_ro_wp_probe_r1_b02_historical_dual_mode_ask_single_tier_no_drift(self):
        base = self.root / "r17-probe-b02"
        base.mkdir(parents=True, exist_ok=True)
        script = base / "historical-exit-one.py"
        script.write_text(
            "import sys\nsys.stdin.buffer.read()\nsys.exit(1)\n",
            encoding="utf-8",
        )
        pool, model = "pool-r17-hist", "model-r17-hist"
        entry = {
            "pool": pool,
            "model_id": model,
            "modes": ["ask", "work"],
            "declared_readonly": True,
            "argv_template": [sys.executable, str(script)],
            "stdin_mode": "prompt",
        }
        matched = profile_mod.match_executor_profile(
            [entry], pool, model, mode="ask",
        )
        self.assertIsNotNone(matched)
        self.assertEqual(
            compute_executor_fingerprint(matched),
            compute_executor_fingerprint(entry),
        )
        policy = DEFAULT_CAPABILITY_EVIDENCE_POLICY
        root_exit = base / "ledger-exit"
        root_exit.mkdir()
        _seed_both_tiers(root_exit, pool=pool, model=model)
        exit_outcome = run_declarative_executor(
            matched, "fail", root_exit, evidence_policy=policy,
            evidence_now_ts=_NOW,
        )
        self.assertFalse(exit_outcome["ok"], exit_outcome)
        self.assertTrue(
            exit_outcome["evidence_invalidation"]["invalidated"],
        )
        valid_exit = read_valid_evidence(root_exit, now_ts=_NOW + 1)
        self.assertNotIn((pool, model, self.tiers[0]), valid_exit)
        self.assertIn((pool, model, self.tiers[1]), valid_exit)
        root_mismatch = base / "ledger-mismatch"
        root_mismatch.mkdir()
        _seed_both_tiers(root_mismatch, pool=pool, model=model)

        def fake_launch(executor, argv, *args, **kwargs):
            del executor, argv, args, kwargs
            return {
                "process_spawned": True, "ok": True, "cancelled": False,
                "reply_text": "OK", "exit_code": 0, "error_code": None,
                "stdout": "OK", "stderr": "", "stderr_excerpt": "",
                "duration_ms": 1,
                "observed_model_id": "model-r17-observed-other",
            }

        with mock.patch.object(
                mobile_task_executor, "_launch", side_effect=fake_launch):
            mismatch = run_declarative_executor(
                matched, "hello", root_mismatch, evidence_policy=policy,
                evidence_now_ts=_NOW,
            )
        self.assertTrue(mismatch["ok"], mismatch)
        self.assertTrue(
            mismatch["evidence_invalidation"]["invalidated"],
        )
        self.assertIn(
            "observed_model_mismatch",
            mismatch["evidence_invalidation"]["reason"],
        )
        valid_mismatch = read_valid_evidence(
            root_mismatch, now_ts=_NOW + 1,
        )
        self.assertNotIn((pool, model, self.tiers[0]), valid_mismatch)
        self.assertIn((pool, model, self.tiers[1]), valid_mismatch)
