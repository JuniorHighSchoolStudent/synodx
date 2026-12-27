"""WP-1: declarative executor env and model probe temp-dir isolation."""

import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile import mobile_task_executor
from synodx.telemetry.watchdog import mobile_task_executor_process
from synodx.runtime.discovery import runtime_model_probe
from synodx.orchestration.mobile.mobile_task_executor import _uses_model_slot, run_declarative_executor
from synodx.telemetry.watchdog.mobile_task_executor_process import _spawn
from synodx.orchestration.mobile.mobile_task_executor_render import _SLOTS, _expand_argv, expand_executor_env, merge_process_env, validate_env_mapping, validate_executor_env
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.projects.project_capability_matrix import _executor_map, _row_command_ready, _valid_executor_spec, executor_command_ready, sync_project_capability_matrix
from synodx.runtime.discovery.runtime_model_probe import _run_argv, probe_pool

_ECHO_SCRIPT = (
    "import json, os, time\n"
    "turn = os.environ.get('COOP_TURN', '')\n"
    "time.sleep(0.25)\n"
    "print(json.dumps({\n"
    "    'turn': turn,\n"
    "    'exists': os.path.isdir(turn),\n"
    "    'host': os.environ.get('COOP_HOST_ONLY'),\n"
    "    'path_ok': bool(os.environ.get('PATH')),\n"
    "    'prompt': os.environ.get('COOP_PROMPT_ECHO'),\n"
    "    'model': os.environ.get('COOP_MODEL_ECHO'),\n"
    "}))"
)

_PROBE_SCRIPT = (
    "import os\n"
    "d = os.environ.get('COOP_PROBE_DIR', '')\n"
    "token = os.environ.get('COOP_PROBE_TOKEN', '')\n"
    "overlay = os.environ.get('COOP_PROBE_OVERLAY', '')\n"
    "if (d and token == 'token-' + d and overlay == 'x=' + d\n"
    "        and os.path.isdir(d) and os.environ.get('PATH')):\n"
    "    print('model: ' + d)\n"
    "else:\n"
    "    print('model: failed')\n"
)


def _exec_spec(**extra) -> dict:
    row = {
        "pool": "local",
        "argv_template": [sys.executable, "-c", "print('ok')"],
        "skip_which_check": True,
    }
    row.update(extra)
    return row


def _probe_spec(source: dict) -> dict:
    return {
        "pool": "probe-env",
        "source": source,
        "parse": {"kind": "lines_regex", "pattern": r"model:\s+(.+)"},
    }


class RenderEnvTests(unittest.TestCase):
    def test_turn_dir_slot_and_backwards_compatible_expand(self):
        executor = {
            "pool": "local", "model_id": "model-a", "modes": ["work"], "effort": "high",
            "argv_template": [
                "{turn_dir}", "{project_root}", "{prompt_file}", "{output_file}",
                "{mode}", "{model}", "{effort}", "{prompt}",
            ],
        }
        prompt_file, output_file, project_root = Path("turn/prompt.md"), Path("turn/reply.txt"), Path("proj")
        default = _expand_argv(executor, "PROMPT-BODY", prompt_file, output_file, project_root)
        self.assertEqual(default, [
            str(prompt_file.parent), str(project_root), str(prompt_file), str(output_file),
            "work", "model-a", "high", "PROMPT-BODY",
        ])
        explicit = _expand_argv(executor, "PROMPT-BODY", prompt_file, output_file, project_root,
                                turn_dir=Path("explicit-turn"))
        self.assertEqual(explicit[0], "explicit-turn")
        for slot in ("{prompt_file}", "{output_file}", "{project_root}", "{mode}", "{model}",
                     "{prompt}", "{effort}", "{turn_dir}"):
            self.assertIn(slot, _SLOTS)

    def test_validate_executor_env_rejects_malformed_and_padded_keys(self):
        self.assertEqual(validate_executor_env({"KEY": "value"}), {"KEY": "value"})
        self.assertEqual(validate_executor_env({}), {})
        invalid_rows = [
            None, ["KEY", "value"], "KEY=value", 42,
            {"": "value"}, {"   ": "value"}, {" KEY ": "value"}, {" PAD": "value"},
            {"PAD ": "value"}, {1: "value"}, {"A=B": "value"},
            {"A\x00B": "value"}, {"KEY": 1}, {"KEY": None}, {"KEY": "bad\x00value"},
        ]
        for raw in invalid_rows:
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "invalid_executor_env"):
                validate_executor_env(raw)

    def test_validate_env_mapping_uses_custom_error_code(self):
        with self.assertRaisesRegex(ValueError, "^invalid_probe_env$"):
            validate_env_mapping(None, error_code="invalid_probe_env")
        self.assertEqual(
            validate_env_mapping({"A": "b"}, error_code="invalid_probe_env"), {"A": "b"})

    def test_merge_process_env_removes_case_duplicate_keys_when_case_insensitive(self):
        base = {"PATH": "old-path", "KEEP": "yes"}
        merged = merge_process_env({"Path": "new-path"}, base, case_insensitive=True)
        self.assertEqual(merged["Path"], "new-path")
        self.assertEqual(merged["KEEP"], "yes")
        self.assertNotIn("PATH", merged)
        self.assertEqual([key for key in merged if key.casefold() == "path"], ["Path"])
        self.assertNotIn("Path", base)
        distinct = merge_process_env({"Path": "new"}, {"PATH": "old"}, case_insensitive=False)
        self.assertEqual(distinct, {"PATH": "old", "Path": "new"})

    def test_expand_argv_single_pass_keeps_slot_literals_in_prompt(self):
        executor = {
            "pool": "local", "model_id": "model-a", "modes": ["work"], "effort": "high",
            "argv_template": ["{prompt}", "{turn_dir}-{effort}"],
        }
        prompt_file, output_file, project_root = (
            Path("turn/prompt.md"), Path("turn/reply.txt"), Path("proj"))
        prompt_text = "literal {turn_dir} and {effort} in prompt"
        rendered = _expand_argv(
            executor, prompt_text, prompt_file, output_file, project_root,
            turn_dir=Path("explicit-turn"))
        self.assertEqual(rendered, [prompt_text, "explicit-turn-high"])

    def test_uses_model_slot_detects_model_placeholder_in_env_values(self):
        self.assertTrue(_uses_model_slot({"argv_template": ["run", "{model}"]}))
        self.assertTrue(_uses_model_slot(
            {"argv_template": ["run"], "env": {"COOP_MODEL": "{model}"}}))
        self.assertFalse(_uses_model_slot(
            {"argv_template": ["run"], "env": {"COOP_MODEL": "fixed"}}))
        self.assertFalse(_uses_model_slot(
            {"argv_template": ["run"], "env": ["{model}"]}))
        self.assertFalse(_uses_model_slot(
            {"argv_template": ["run"], "env": {"COOP_MODEL": 1}}))

    def test_expand_executor_env_expands_only_safe_slots_without_prompt(self):
        executor = {
            "pool": "local", "model_id": "model-a", "modes": ["work"], "effort": "low",
            "env": {
                "TURN": "{turn_dir}", "ROOT": "{project_root}", "PF": "{prompt_file}",
                "OF": "{output_file}", "MODE": "{mode}", "MODEL": "{model}",
                "EFFORT": "{effort}", "PROMPT": "{prompt}",
            },
        }
        prompt_file, output_file, project_root = Path("turn/prompt.md"), Path("turn/reply.txt"), Path("proj")
        expanded = expand_executor_env(executor, "SECRET-PROMPT", prompt_file, output_file,
                                       project_root, turn_dir=Path("explicit-turn"))
        self.assertEqual(expanded, {
            "TURN": "explicit-turn", "ROOT": str(project_root), "PF": str(prompt_file),
            "OF": str(output_file), "MODE": "work", "MODEL": "model-a", "EFFORT": "low",
            "PROMPT": "{prompt}",
        })
        default = expand_executor_env(executor, "SECRET-PROMPT", prompt_file, output_file, project_root)
        self.assertEqual(default["TURN"], str(prompt_file.parent))
        self.assertEqual(default["PROMPT"], "{prompt}")
        self.assertIsNone(expand_executor_env({"pool": "local"}, "p", prompt_file, output_file, project_root))
        self.assertIsNone(expand_executor_env({"env": {}}, "p", prompt_file, output_file, project_root))
        with self.assertRaisesRegex(ValueError, "invalid_executor_env"):
            expand_executor_env({"env": None}, "p", prompt_file, output_file, project_root)
        with self.assertRaisesRegex(ValueError, "invalid_executor_env"):
            expand_executor_env({"env": {"BAD=NAME": "x"}}, "p", prompt_file, output_file, project_root)


class SpecValidationTests(unittest.TestCase):
    def test_valid_executor_spec_requires_dict_env_with_clean_keys_and_values(self):
        base = _exec_spec()
        self.assertTrue(_valid_executor_spec(base))
        self.assertTrue(_valid_executor_spec({**base, "env": {}}))
        self.assertTrue(_valid_executor_spec({**base, "env": {"GOOD": "value", "EMPTY": ""}}))
        invalid_envs = [
            None, ["PAIR=1"], "raw", {"": "v"}, {"   ": "v"}, {" PAD": "v"},
            {"PAD ": "v"}, {1: "v"}, {"A=B": "v"}, {"A\x00B": "v"},
            {"KEY": 1}, {"KEY": None}, {"KEY": "bad\x00value"},
        ]
        for env in invalid_envs:
            with self.subTest(env=env):
                self.assertFalse(_valid_executor_spec({**base, "env": env}))


class ExecutorEnvIsolationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="executor-env-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_malformed_env_fails_closed_before_launch(self):
        for env in ({"GOOD": "1", "BAD": None}, None):
            executor = _exec_spec(env=env)
            with self.subTest(env=env), \
                    mock.patch.object(mobile_task_executor, "_launch") as launch:
                with self.assertRaisesRegex(ValueError, "invalid_executor_env"):
                    run_declarative_executor(executor, "prompt", self.root)
                launch.assert_not_called()

    def test_spawn_env_fails_closed_for_explicit_none_and_invalid_env(self):
        argv = [sys.executable, "-c", "pass"]
        payloads = [
            {"env": None},
            {"env": {"BAD": 1}},
            {"env": {"BAD": None}},
            {"_resolved_env": {"BAD": 1}},
        ]
        with mock.patch.object(mobile_task_executor_process.subprocess, "Popen") as popen:
            for payload in payloads:
                with self.subTest(payload=payload), \
                        self.assertRaisesRegex(ValueError, "invalid_executor_env"):
                    _spawn(payload, argv, self.root, None, None)
                popen.assert_not_called()

    def test_spawn_env_prefers_resolved_env_and_omits_env_when_empty(self):
        argv = [sys.executable, "-c", "pass"]
        with mock.patch.object(mobile_task_executor_process.subprocess, "Popen") as popen:
            _spawn({}, argv, self.root, None, None)
            self.assertNotIn("env", popen.call_args.kwargs)
            _spawn({"env": {}}, argv, self.root, None, None)
            self.assertNotIn("env", popen.call_args.kwargs)
            _spawn({"_resolved_env": None, "env": {"FALLBACK": "no"}},
                   argv, self.root, None, None)
            self.assertNotIn("env", popen.call_args.kwargs)
            _spawn({"env": {"FALLBACK": "yes"}}, argv, self.root, None, None)
            merged = popen.call_args.kwargs["env"]
            self.assertEqual(merged["FALLBACK"], "yes")
            self.assertIn("PATH", merged)
            _spawn({"_resolved_env": {"RESOLVED": "yes"}, "env": {"FALLBACK": "no"}},
                   argv, self.root, None, None)
            merged = popen.call_args.kwargs["env"]
            self.assertEqual(merged["RESOLVED"], "yes")
            self.assertNotIn("FALLBACK", merged)

    def test_concurrent_executor_env_isolation_and_temp_cleanup(self):
        self.assertNotIn("COOP_TURN", os.environ)
        with mock.patch.dict(os.environ, {"COOP_HOST_ONLY": "host-value"}):
            def run_one(model: str):
                executor = _exec_spec(
                    model_id=model,
                    argv_template=[sys.executable, "-c", _ECHO_SCRIPT],
                    env={
                        "COOP_TURN": "{turn_dir}",
                        "COOP_MODEL_ECHO": "{model}",
                        "COOP_PROMPT_ECHO": "{prompt}",
                    },
                )
                outcome = run_declarative_executor(executor, "SECRET-PROMPT", self.root)
                return outcome, executor

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run_one, ["model-one", "model-two"]))
        parsed = []
        for outcome, executor in results:
            self.assertTrue(outcome["ok"], outcome)
            row = json.loads(outcome["reply_text"])
            parsed.append(row)
            self.assertTrue(row["exists"])
            self.assertEqual(row["host"], "host-value")
            self.assertTrue(row["path_ok"])
            self.assertEqual(row["prompt"], "{prompt}")
            self.assertNotIn("_resolved_env", executor)
            self.assertEqual(executor["env"]["COOP_TURN"], "{turn_dir}")
        self.assertEqual([row["model"] for row in parsed], ["model-one", "model-two"])
        turns = [row["turn"] for row in parsed]
        self.assertNotEqual(turns[0], turns[1])
        self.assertEqual(len(set(turns)), 2)
        for turn in turns:
            self.assertTrue(Path(turn).name.startswith("coop-turn-"))
            self.assertFalse(Path(turn).exists())
        self.assertNotIn("COOP_TURN", os.environ)

    def test_env_values_not_exposed_to_arm_telemetry_or_record_start(self):
        secret = "COOP_SUPER_SECRET_VALUE_12345"
        executor = _exec_spec(env={"COOP_SECRET": secret, "COOP_TURN": "{turn_dir}"})
        seen_arm, seen_start = [], []
        original_arm = mobile_task_executor._arm_telemetry

        def spy_arm(*args, **kwargs):
            seen_arm.append((args, kwargs))
            return original_arm(*args, **kwargs)

        with mock.patch.object(mobile_task_executor, "_arm_telemetry", side_effect=spy_arm), \
                mock.patch.object(mobile_task_executor_process, "record_watched_start",
                                  side_effect=lambda **kwargs: seen_start.append(kwargs)):
            outcome = run_declarative_executor(executor, "prompt", self.root)
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(seen_arm)
        self.assertTrue(seen_start)
        for captured in (seen_arm, seen_start):
            rendered = repr(captured)
            self.assertNotIn(secret, rendered)
            self.assertNotIn("COOP_SECRET", rendered)

    def test_blocked_keys_apply_when_resolved_env_is_none(self):
        argv = [sys.executable, "-c", "pass"]
        with mock.patch.dict(os.environ, {"COOP_SHOULD_VANISH": "host"}, clear=False):
            with mock.patch.object(mobile_task_executor_process.subprocess, "Popen") as popen:
                _spawn({"_resolved_env": None, "blocked_env_keys": ["COOP_SHOULD_VANISH"]},
                       argv, self.root, None, None)
        merged = popen.call_args.kwargs["env"]
        self.assertNotIn("COOP_SHOULD_VANISH", merged)
        self.assertTrue(any(key.casefold() == "path" for key in merged))

    def test_blocked_path_refuses_bare_command_before_popen(self):
        executor = _exec_spec(
            argv_template=["not-a-real-coop-tool", "-c", "print('no')"],
            blocked_env_keys=["PATH"],
        )
        with mock.patch.object(mobile_task_executor_process.subprocess, "Popen") as popen:
            with self.assertRaises(FileNotFoundError) as caught:
                run_declarative_executor(executor, "prompt", self.root)
        popen.assert_not_called()
        self.assertIn("not-a-real-coop-tool", str(caught.exception))

    def test_real_subprocess_drops_blocked_env_and_keeps_override(self):
        script = (
            "import os\n"
            "print('vanish=' + repr(os.environ.get('COOP_SHOULD_VANISH')))\n"
            "print('kept=' + os.environ.get('COOP_KEPT', ''))\n"
        )
        executor = _exec_spec(
            argv_template=[sys.executable, "-c", script],
            env={"COOP_KEPT": "yes"},
            blocked_env_keys=["COOP_SHOULD_VANISH"],
        )
        with mock.patch.dict(os.environ, {"COOP_SHOULD_VANISH": "host"}, clear=False):
            outcome = run_declarative_executor(executor, "prompt", self.root)
        self.assertTrue(outcome["ok"], outcome)
        self.assertIn("vanish=None", outcome["reply_text"])
        self.assertIn("kept=yes", outcome["reply_text"])
        self.assertNotIn("_resolved_env", executor)

    def test_mode_override_ambiguous_and_unique_mode_resolution(self):
        ambiguous = _exec_spec(
            modes=["ask", "work"],
            mode_overrides={"ask": {}, "work": {}},
        )
        with self.assertRaises(DispatchProfileError) as caught:
            run_declarative_executor(ambiguous, "prompt", self.root)
        self.assertEqual(caught.exception.code, "mode_override_ambiguous")
        script = "import os; print(os.environ.get('COOP_MODE', ''))"
        unique = _exec_spec(
            modes=["work"],
            argv_template=[sys.executable, "-c", script],
            mode_overrides={"work": {"env": {"COOP_MODE": "work"}}},
        )
        outcome = run_declarative_executor(unique, "prompt", self.root)
        self.assertTrue(outcome["ok"], outcome)
        self.assertIn("work", outcome["reply_text"])

    def test_valid_executor_spec_rejects_mode_override_null_env(self):
        base = _exec_spec(modes=["ask", "work"], mode_overrides={"work": {"env": None}})
        self.assertFalse(_valid_executor_spec(base))

    def test_executor_command_ready_uses_executor_path_not_host_path(self):
        bare = Path(sys.executable).name
        exe_dir = str(Path(sys.executable).parent)
        blocked = {"argv_template": [bare], "blocked_env_keys": ["PATH"]}
        self.assertFalse(executor_command_ready(blocked))
        self.assertTrue(executor_command_ready({**blocked, "skip_which_check": True}))
        previous = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="coop-ready-cwd-") as empty:
            os.chdir(empty)
            try:
                with mock.patch.dict(os.environ, {"PATH": ""}, clear=False):
                    provided = {"argv_template": [bare], "env": {"PATH": exe_dir}}
                    self.assertTrue(executor_command_ready(provided))
            finally:
                os.chdir(previous)

    def test_invalid_mode_overrides_rejected_by_matrix_and_direct_launch(self):
        payloads = (
            {"wrok": {"blocked_env_keys": ["PATH"]}},
            {"work": None},
        )
        for overrides in payloads:
            spec = _exec_spec(modes=["work"], mode_overrides=overrides)
            with self.subTest(overrides=overrides), \
                    mock.patch.object(mobile_task_executor, "_launch") as launch:
                self.assertFalse(_valid_executor_spec(spec))
                with self.assertRaises(DispatchProfileError) as caught:
                    run_declarative_executor(spec, "prompt", self.root)
                self.assertEqual(caught.exception.code, "mode_overrides_invalid")
                launch.assert_not_called()

    def test_matrix_ready_follows_work_mode_override_path(self):
        bare = Path(sys.executable).name
        exe_dir = str(Path(sys.executable).parent)
        pool, model = "local", "M1"
        self.assertIsNotNone(__import__("shutil").which(bare))

        def work_row(**override):
            spec = _exec_spec(
                modes=["work"], model_id=model, argv_template=[bare],
                mode_overrides={"work": override},
            )
            spec.pop("skip_which_check", None)
            return spec

        blocked = work_row(blocked_env_keys=["PATH"])
        provided = work_row(env={"PATH": exe_dir})
        skipped = {**blocked, "skip_which_check": True}
        self.assertFalse(_row_command_ready(blocked))
        self.assertFalse(_executor_map([blocked], {pool: {model}})[pool]["ready"])
        self.assertNotIn(model, _executor_map([blocked], {pool: {model}})[pool]["ready_models"])
        previous = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="coop-matrix-ready-") as empty:
            os.chdir(empty)
            try:
                with mock.patch.dict(os.environ, {"PATH": ""}, clear=False):
                    self.assertIsNone(__import__("shutil").which(bare))
                    self.assertTrue(_row_command_ready(provided))
                    mapped = _executor_map([provided], {pool: {model}})
                    self.assertTrue(mapped[pool]["ready"])
                    self.assertIn(model, mapped[pool]["ready_models"])
                    self.assertTrue(self._matrix_flags(provided, {"PATH": ""})[0])
            finally:
                os.chdir(previous)
        self.assertTrue(_row_command_ready(skipped))
        self.assertTrue(_executor_map([skipped], {pool: {model}})[pool]["ready"])
        self.assertEqual(self._matrix_flags(blocked), (False, False))
        self.assertEqual(self._matrix_flags(skipped), (True, True))

    def test_mode_override_argv_keeps_ready_models_aligned(self):
        bare = Path(sys.executable).name
        pool, named, probed = "local", "named", "probed"
        widened = _exec_spec(
            modes=["work"], model_id=named, argv_template=[bare],
            mode_overrides={"work": {"argv_template": [bare, "{model}"]}},
        )
        widened_map = _executor_map([widened], {pool: {named, probed}})
        self.assertTrue(widened_map[pool]["ready"])
        self.assertEqual(widened_map[pool]["model_ids"], {named, probed})
        self.assertEqual(widened_map[pool]["ready_models"], {named, probed})
        narrowed = _exec_spec(
            modes=["work"], model_id=named, argv_template=[bare, "{model}"],
            mode_overrides={"work": {"argv_template": [bare]}},
        )
        narrowed_map = _executor_map([narrowed], {pool: {named, probed}})
        self.assertTrue(narrowed_map[pool]["ready"])
        self.assertEqual(narrowed_map[pool]["model_ids"], {named})
        self.assertEqual(narrowed_map[pool]["ready_models"], {named})

    def _matrix_flags(self, spec, env=None):
        pool, model = spec["pool"], spec["model_id"]
        with tempfile.TemporaryDirectory(prefix="coop-matrix-sync-") as tmp:
            root = Path(tmp)
            coop = root / ".synodx"
            coop.mkdir()
            catalog = {"models": [{"pool": pool, "model_id": model}]}
            (coop / "discovered-models.json").write_text(json.dumps(catalog), encoding="utf-8")
            (coop / "turn-executors.json").write_text(json.dumps([spec]), encoding="utf-8")
            if env is None:
                document = sync_project_capability_matrix(
                    root, effective_config={}, allow_live_probe=False, use_global_fallbacks=False,
                )
            else:
                with mock.patch.dict(os.environ, env, clear=False):
                    document = sync_project_capability_matrix(
                        root, effective_config={}, allow_live_probe=False, use_global_fallbacks=False,
                    )
            item = document["models"][pool + ":" + model]
            return item["dispatchable"], document["pools"][pool]["executor_ready"]


class ProbeEnvIsolationTests(unittest.TestCase):
    def test_probe_pool_invalid_env_fails_closed_without_spawning(self):
        invalid_envs = [
            None, ["PAIR=1"], "raw", {"": "v"}, {"   ": "v"}, {" PAD": "v"}, {"A=B": "v"},
            {"A\x00B": "v"}, {"KEY": 1}, {"KEY": "bad\x00value"},
        ]
        for env in invalid_envs:
            spec = _probe_spec({"kind": "command", "argv": [sys.executable, "-c", "print('model: x')"],
                                "env": env})
            with self.subTest(env=env), \
                    mock.patch.object(runtime_model_probe.subprocess, "run") as run:
                result = probe_pool(spec)
                run.assert_not_called()
            self.assertEqual(result["status"], "failed")
            self.assertIn("invalid_probe_env", result["error"])

    def test_probe_pool_explicit_env_none_fails_closed_without_spawning(self):
        source = {
            "kind": "command",
            "argv": [sys.executable, "-c", "print('model: x')"],
            "env": None,
        }
        with mock.patch.object(runtime_model_probe.subprocess, "run") as run:
            result = probe_pool(_probe_spec(source))
            run.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertIn("invalid_probe_env", result["error"])

    def test_probe_without_env_keeps_legacy_run_argv_call(self):
        run_args = [sys.executable, "-c", "print('model: x')"]
        source = {"kind": "command", "argv": run_args}
        with mock.patch.object(runtime_model_probe, "_run_argv",
                               return_value=("model: x", None)) as run, \
                mock.patch.object(runtime_model_probe.tempfile, "TemporaryDirectory") as temp_dir:
            result = probe_pool(_probe_spec(source))
            run.assert_called_once_with(run_args, 20.0)
            temp_dir.assert_not_called()
        self.assertEqual(result["status"], "ok")

    def test_run_argv_positional_backwards_compatible_and_env_overrides(self):
        text, error = _run_argv([sys.executable, "-c", "print('model: plain')"], 5)
        self.assertIsNone(error)
        self.assertIn("model: plain", text)
        script = "import os; print('model: ' + os.environ.get('COOP_PROBE_X', ''))"
        text, error = _run_argv([sys.executable, "-c", script], 5,
                                env_overrides={"COOP_PROBE_X": "override"})
        self.assertIsNone(error)
        self.assertIn("model: override", text)

    def test_probe_pool_command_expands_temp_dir_and_cleans_up(self):
        env = {
            "COOP_PROBE_DIR": "{temp_dir}",
            "COOP_PROBE_TOKEN": "token-{temp_dir}",
            "COOP_PROBE_OVERLAY": "x={temp_dir}",
        }
        source = {"kind": "command", "argv": [sys.executable, "-c", _PROBE_SCRIPT], "env": env}
        result = probe_pool(_probe_spec(source))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(len(result["models"]), 1)
        temp_path = Path(result["models"][0]["model_id"])
        self.assertTrue(temp_path.name.startswith("coop-probe-"))
        self.assertFalse(temp_path.exists())


if __name__ == "__main__":
    unittest.main()
