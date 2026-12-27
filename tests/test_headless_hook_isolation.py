"""Headless hook isolation: env policy, ACP, probes, and dual fingerprints."""

import argparse
import inspect
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch.acp_exec_bridge import run_acp_model_probe, run_acp_turn
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient, AcpTransportError, _merge_env
from synodx.interfaces.cli.cli_commands import _execute_acp_exec, _register_acp_exec
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, _expand_policy_text, compute_executor_fingerprint, validate_host_hook_isolation
from synodx.orchestration.mobile.mobile_task_turn_approval import FINGERPRINT_KEYS, compute_executor_fingerprint as approval_fingerprint
from synodx.runtime.execution import process_env_policy as pep
from synodx.orchestration.mobile.mobile_task_executor_render import merge_process_env, validate_blocked_env_keys, validate_env_mapping
from synodx.telemetry.watchdog import mobile_task_executor_process
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.runtime.discovery.runtime_model_probe import _run_argv, probe_pool


def _base_profile(**extra):
    row = {
        "pool": "local",
        "model_id": "model-a",
        "modes": ["ask"],
        "argv_template": [sys.executable, "-c", "print('ok')"],
        "declared_readonly": True,
    }
    row.update(extra)
    return row


class ProcessEnvPolicyTests(unittest.TestCase):
    def test_reexports_and_fold_duplicate_conflict_and_lookup(self):
        self.assertIs(merge_process_env, pep.merge_process_env)
        self.assertIs(validate_env_mapping, pep.validate_env_mapping)
        self.assertEqual(pep.fold_env_key("Path", case_insensitive=True), "path")
        self.assertEqual(pep.fold_env_key("Path", case_insensitive=False), "Path")
        with self.assertRaisesRegex(ValueError, "invalid_executor_env"):
            pep.validate_env_mapping({"Path": "a", "PATH": "b"}, case_insensitive=True)
        self.assertEqual(
            pep.validate_env_mapping({"Path": "a", "PATH": "b"}, case_insensitive=False),
            {"Path": "a", "PATH": "b"})
        blocked = validate_blocked_env_keys(["Path", "PATH", "HOME"], case_insensitive=True)
        self.assertEqual(blocked, ("Path", "HOME"))
        with self.assertRaisesRegex(ValueError, "invalid_blocked_env_keys"):
            validate_blocked_env_keys(None)
        with self.assertRaisesRegex(ValueError, "invalid_blocked_env_keys"):
            validate_blocked_env_keys("PATH")
        with self.assertRaisesRegex(ValueError, "conflicting_env_policy"):
            pep.check_env_policy_conflicts({"Path": "x"}, ["PATH"], case_insensitive=True)
        env = {}
        pep.set_env_value(env, "Path", "a", case_insensitive=True)
        pep.set_env_value(env, "PATH", "b", case_insensitive=True)
        self.assertEqual(env, {"PATH": "b"})
        self.assertEqual(pep.lookup_env_value({"Path": "a"}, "PATH", case_insensitive=True), "a")
        self.assertIsNone(pep.lookup_env_value({}, "PATH"))

    def test_merge_removes_blocked_keys_and_empty_override(self):
        base = {"PATH": "host", "KEEP": "yes", "Path": "dup"}
        merged = pep.merge_process_env(
            {"COOP": ""}, base, blocked_env_keys=["path"], case_insensitive=True)
        self.assertEqual(merged["COOP"], "")
        self.assertEqual(merged["KEEP"], "yes")
        self.assertNotIn("PATH", merged)
        self.assertNotIn("Path", merged)
        untouched = pep.merge_process_env(None, {"A": "1"}, blocked_env_keys=())
        self.assertEqual(untouched, {"A": "1"})

    def test_resolve_command_never_falls_back_to_host_path(self):
        with mock.patch("synodx.runtime.execution.process_env_policy.shutil.which",
                        return_value=r"C:\host\python.exe") as which:
            self.assertIsNone(pep.resolve_command_executable(
                "python", {"PATH": ""}, blocked_env_keys=()))
            self.assertIsNone(pep.resolve_command_executable(
                "python", {"PATH": "   "}, blocked_env_keys=()))
            self.assertIsNone(pep.resolve_command_executable(
                "python", blocked_env_keys=["Path"]))
            which.assert_not_called()
            found = pep.resolve_command_executable("python", {"PATH": r"C:\only"})
            which.assert_called_once_with("python", path=r"C:\only")
            self.assertEqual(found, r"C:\host\python.exe")
        self.assertIsNone(pep.resolve_command_executable(""))
        self.assertIsNone(pep.resolve_command_executable(None))
        self.assertEqual(pep.resolve_command_executable(sys.executable, blocked_env_keys=["PATH"]),
                         sys.executable)
        empty = tempfile.mkdtemp(prefix="coop-empty-path-")
        self.addCleanup(shutil.rmtree, empty, True)
        self.assertIsNone(pep.resolve_command_executable(
            "python", {"PATH": empty}, blocked_env_keys=()))

    def test_cwd_same_name_file_cannot_bypass_blocked_path(self):
        exe = Path(sys.executable)
        bare = exe.name
        self.assertTrue((exe.parent / bare).is_file())
        previous = os.getcwd()
        os.chdir(exe.parent)
        self.addCleanup(os.chdir, previous)
        self.assertIsNone(pep.resolve_command_executable(bare, blocked_env_keys=["PATH"]))
        self.assertEqual(
            pep.resolve_command_executable(sys.executable, blocked_env_keys=["PATH"]),
            sys.executable)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe.subprocess.run") as run:
            text, problem = _run_argv([bare], 5, blocked_env_keys=["PATH"])
        run.assert_not_called()
        self.assertIsNone(text)
        self.assertEqual(problem, "executable_not_found")
        root = Path(tempfile.mkdtemp(prefix="coop-cwd-bare-"))
        self.addCleanup(shutil.rmtree, root, True)
        executor = {
            "pool": "local",
            "modes": ["ask"],
            "declared_readonly": True,
            "argv_template": [bare, "-c", "print('no')"],
            "blocked_env_keys": ["PATH"],
        }
        with mock.patch.object(mobile_task_executor_process.subprocess, "Popen") as popen:
            with self.assertRaises(FileNotFoundError):
                run_declarative_executor(executor, "prompt", root)
        popen.assert_not_called()


class HostHookAndFingerprintTests(unittest.TestCase):
    def test_host_hook_isolation_has_no_false_positive(self):
        plain = _base_profile()
        self.assertEqual(validate_host_hook_isolation(plain), "unverified_host_user")
        okay = _base_profile(capability_boundary={"host_hook_isolation": "not_applicable"})
        self.assertEqual(validate_host_hook_isolation(okay), "not_applicable")
        claimed = _base_profile(
            capability_boundary={"host_hook_isolation": "enforced"},
            argv_template=[sys.executable, "--agent-profile", "profile.yaml"],
            env={"HOME": r"C:\isolated"},
            blocked_env_keys=["PATH"],
        )
        with self.assertRaises(DispatchProfileError) as caught:
            validate_host_hook_isolation(claimed)
        self.assertEqual(caught.exception.code, "host_hook_isolation_unverified")
        invalid = _base_profile(capability_boundary={"host_hook_isolation": "trusted"})
        with self.assertRaises(DispatchProfileError) as bad:
            validate_host_hook_isolation(invalid)
        self.assertEqual(bad.exception.code, "host_hook_isolation_invalid")

    def test_home_expansion_does_not_fall_back_to_the_host(self):
        raw = "~/.coop-policy"
        self.assertEqual(_expand_policy_text(raw, {"USERPROFILE": ""}, blocked_env_keys=()), raw)
        self.assertEqual(_expand_policy_text(raw, {"HOME": ""}, blocked_env_keys=()), raw)
        blocked = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
        self.assertEqual(_expand_policy_text(raw, None, blocked_env_keys=blocked), raw)
        self.assertEqual(
            _expand_policy_text(raw, {"USERPROFILE": r"C:\isolated"}, blocked_env_keys=()),
            r"C:\isolated/.coop-policy")
        self.assertEqual(
            _expand_policy_text(raw, {"HOMEDRIVE": "D:", "HOMEPATH": r"\users\coop"},
                                blocked_env_keys=["USERPROFILE", "HOME"]),
            r"D:\users\coop/.coop-policy")

    def test_both_fingerprints_drift_on_env_block_and_boundary(self):
        base = _base_profile()
        dispatch_base = compute_executor_fingerprint(base)
        approval_base = approval_fingerprint(base)
        self.assertEqual(dispatch_base, compute_executor_fingerprint(
            {**base, "blocked_env_keys": []}))
        blocked = compute_executor_fingerprint({**base, "blocked_env_keys": ["PATH"]})
        changed_env = compute_executor_fingerprint({**base, "env": {"A": "b"}})
        boundary = compute_executor_fingerprint({
            **base, "capability_boundary": {"host_hook_isolation": "not_applicable"}})
        self.assertNotEqual(dispatch_base, blocked)
        self.assertNotEqual(dispatch_base, changed_env)
        self.assertNotEqual(dispatch_base, boundary)
        self.assertIn("env", FINGERPRINT_KEYS)
        self.assertIn("blocked_env_keys", FINGERPRINT_KEYS)
        self.assertIn("capability_boundary", FINGERPRINT_KEYS)
        self.assertNotEqual(approval_base, approval_fingerprint({**base, "env": {"A": "b"}}))
        self.assertNotEqual(approval_base, approval_fingerprint(
            {**base, "blocked_env_keys": ["PATH"]}))
        self.assertNotEqual(approval_base, approval_fingerprint({
            **base, "capability_boundary": {"host_hook_isolation": "unverified_host_user"}}))


class AcpEnvPolicyTests(unittest.TestCase):
    def _parser(self):
        parser = argparse.ArgumentParser()
        _register_acp_exec(parser.add_subparsers(dest="command", required=True))
        return parser

    def _run(self, argv):
        args = self._parser().parse_args(argv)
        with mock.patch("sys.stdout"):
            return _execute_acp_exec(args)

    def test_cli_env_syntax_separator_and_conflicts(self):
        self.assertEqual(self._run(["acp-exec", "--env", "KEY=", "--", "tool"]), 2)
        self.assertEqual(self._run(["acp-exec", "--env", "KEY=A=B", "--env", "key=2", "--", "tool"]), 2)
        self.assertEqual(self._run(["acp-exec", "--env", "KEY", "--", "tool"]), 2)
        self.assertEqual(self._run(["acp-exec", "--unset-env", "PATH", "--env", "Path=x", "--", "tool"]), 2)
        self.assertEqual(self._run([
            "acp-exec", "--unset-env", "rust_log", "--permission-log-filter", "debug", "--", "tool",
        ]), 2)
        with mock.patch("synodx.interfaces.cli.cli_commands.run_acp_model_probe",
                        return_value={"ok": False, "error_code": "unsupported_env_policy"}) as probe:
            code = self._run(["acp-exec", "--probe-models", "--unset-env", "PATH", "--", "tool"])
        self.assertEqual(code, 2)
        self.assertEqual(probe.call_args.kwargs["blocked_env_keys"], ("PATH",))
        with mock.patch("synodx.interfaces.cli.cli_commands.run_acp_turn",
                        return_value={"ok": True}) as turn, \
                mock.patch("synodx.interfaces.cli.cli_commands.load_prompt_text", return_value="hi"):
            code = self._run([
                "acp-exec", "--env", "KEY=A=B", "--env", "EMPTY=",
                "--permission-log-filter", "   ", "--prompt-file", "p.txt", "--", "tool",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(turn.call_args.kwargs["env"], {"KEY": "A=B", "EMPTY": ""})
        self.assertEqual(turn.call_args.kwargs["blocked_env_keys"], ())

    def test_stdio_merge_filter_and_path_preflight(self):
        merged = _merge_env({"rust_log": "info"}, "   ", blocked_env_keys=())
        self.assertEqual(pep.lookup_env_value(merged, "RUST_LOG", case_insensitive=True), "info")
        with self.assertRaisesRegex(ValueError, "conflicting_env_policy"):
            _merge_env(None, "debug", blocked_env_keys=["rust_log"])
        client = AcpStdioClient(["missing-acp-tool"], blocked_env_keys=["PATH"])
        with mock.patch("synodx.runtime.acp.acp_stdio_client.subprocess.Popen") as popen:
            with self.assertRaises(AcpTransportError) as caught:
                client.start()
        popen.assert_not_called()
        self.assertEqual(caught.exception.fault_kind, "not_installed")
        self.assertFalse(caught.exception.retryable)
        signature = inspect.signature(AcpStdioClient.__init__)
        self.assertIn("blocked_env_keys", signature.parameters)

    def test_custom_factory_omits_empty_block_and_fails_closed(self):
        seen = []

        def factory(argv, *, cwd=None, env=None, permission_log_filter=None):
            seen.append({"argv": argv, "env": env, "filter": permission_log_filter})
            raise AssertionError("factory should not run for a non-empty block")

        probe = run_acp_model_probe(["tool"], client_factory=factory, blocked_env_keys=["PATH"])
        self.assertFalse(probe["ok"])
        self.assertFalse(probe["retryable"])
        self.assertEqual(probe["error_code"], "unsupported_env_policy")
        self.assertEqual(seen, [])
        turn = run_acp_turn(
            ["tool"], prompt="hi", cwd=".", client_factory=factory,
            blocked_env_keys=["PATH"], capacity_retries=3, sleep_fn=lambda _seconds: None)
        self.assertFalse(turn["ok"])
        self.assertFalse(turn["retryable"])
        self.assertEqual(turn["error_code"], "unsupported_env_policy")
        self.assertEqual(turn["attempts"], 1)

        def legacy(argv, *, cwd=None, env=None):
            seen.append(sorted(inspect.currentframe().f_code.co_varnames))
            raise AcpTransportError("not_installed", "stopped", retryable=False)

        seen.clear()
        empty = run_acp_model_probe(["tool"], client_factory=legacy, blocked_env_keys=())
        self.assertEqual(empty["error_code"], "not_installed")
        self.assertEqual(seen, [["argv", "cwd", "env"]])

    def test_kwargs_wrapper_typeerror_is_unsupported_env_policy(self):
        def legacy(argv, *, cwd=None, env=None):
            raise AssertionError("legacy client must not start")

        def factory(argv, **kwargs):
            return legacy(argv, **kwargs)

        probe = run_acp_model_probe(
            ["tool"], client_factory=factory, blocked_env_keys=["PATH"])
        self.assertFalse(probe["ok"])
        self.assertIs(probe["retryable"], False)
        self.assertEqual(probe["error_code"], "unsupported_env_policy")
        sleeps = []
        turn = run_acp_turn(
            ["tool"], prompt="hi", cwd=".", client_factory=factory,
            blocked_env_keys=["PATH"], capacity_retries=2,
            capacity_backoff_sec=1.0, sleep_fn=sleeps.append)
        self.assertFalse(turn["ok"])
        self.assertIs(turn["retryable"], False)
        self.assertEqual(turn["error_code"], "unsupported_env_policy")
        self.assertEqual(turn["attempts"], 1)
        self.assertEqual(sleeps, [])

    def test_nonretryable_capacity_exhausted_runs_once(self):
        calls = []
        sleeps = []

        def factory_ctor(argv, **kwargs):
            calls.append("ctor")
            raise AcpTransportError("capacity_exhausted", "full", retryable=False)

        constructed = run_acp_turn(
            ["tool"], prompt="hi", cwd=".", client_factory=factory_ctor,
            capacity_retries=2, capacity_backoff_sec=1.0, sleep_fn=sleeps.append)
        self.assertEqual(constructed["error_code"], "capacity_exhausted")
        self.assertIs(constructed["retryable"], False)
        self.assertEqual(constructed["attempts"], 1)
        self.assertEqual(calls, ["ctor"])
        self.assertEqual(sleeps, [])

        class Client:
            stderr_tail = ""

            def __init__(self, argv, *, cwd=None, env=None, permission_log_filter=None):
                calls.append("run")

            def start(self):
                raise AcpTransportError("capacity_exhausted", "full", retryable=False)

            def close(self):
                calls.append("close")

        def factory_run(argv, **kwargs):
            return Client(
                argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"),
                permission_log_filter=kwargs.get("permission_log_filter"))

        calls.clear()
        running = run_acp_turn(
            ["tool"], prompt="hi", cwd=".", client_factory=factory_run,
            capacity_retries=2, capacity_backoff_sec=1.0, sleep_fn=sleeps.append)
        self.assertEqual(running["fault_kind"], "capacity_exhausted")
        self.assertEqual(running["error_code"], "capacity_exhausted")
        self.assertIs(running["retryable"], False)
        self.assertEqual(running["attempts"], 1)
        self.assertEqual(calls, ["run", "close"])
        self.assertEqual(sleeps, [])


class ProbeBlockedEnvTests(unittest.TestCase):
    def test_invalid_conflict_and_path_block_do_not_spawn(self):
        argv = [sys.executable, "-c", "print('model: x')"]
        invalid = probe_pool({
            "pool": "p",
            "source": {"kind": "command", "argv": argv, "blocked_env_keys": None},
            "parse": {"kind": "lines_regex", "pattern": r"model:\s+(.+)"},
        })
        self.assertEqual(invalid["status"], "failed")
        self.assertIn("invalid_probe_env", invalid["error"])
        conflict = probe_pool({
            "pool": "p",
            "source": {"kind": "command", "argv": argv, "env": {"PATH": "x"},
                       "blocked_env_keys": ["Path"]},
            "parse": {"kind": "lines_regex", "pattern": r"model:\s+(.+)"},
        })
        self.assertEqual(conflict["status"], "failed")
        self.assertIn("conflicting_env_policy", conflict["error"])
        with mock.patch("synodx.runtime.discovery.runtime_model_probe.subprocess.run") as run:
            text, problem = _run_argv(["python"], 5, blocked_env_keys=["PATH"])
        run.assert_not_called()
        self.assertIsNone(text)
        self.assertEqual(problem, "executable_not_found")

    def test_real_subprocess_sees_blocked_and_override_values(self):
        script = (
            "import os\n"
            "print('model: ' + repr(os.environ.get('COOP_PROBE_SECRET'))"
            " + ':' + os.environ.get('COOP_PROBE_OK', ''))"
        )
        spec = {
            "pool": "probe-env",
            "source": {
                "kind": "command",
                "argv": [sys.executable, "-c", script],
                "env": {"COOP_PROBE_OK": "kept"},
                "blocked_env_keys": ["COOP_PROBE_SECRET"],
            },
            "parse": {"kind": "lines_regex", "pattern": r"model:\s+(.+)"},
        }
        with mock.patch.dict(os.environ, {"COOP_PROBE_SECRET": "host"}, clear=False):
            result = probe_pool(spec)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["models"][0]["model_id"], "None:kept")


if __name__ == "__main__":
    unittest.main()
