"""Pool preferred models drive dispatched mobile-turn executors."""
from __future__ import annotations

import json, sys, tempfile, time, unittest
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import resolve_pool_model, run_declarative_executor, select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, create_task_turn, get_task_turn

_ECHO = "import json,sys; sys.stdout.write(json.dumps([sys.executable, *sys.argv]))"


def _cfg(**extra) -> dict:
    config = {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_include_models": {}, "pool_exclude_models": {},
        "pool_preferred_models": {},
    }
    config.update(extra)
    return config


def _entry(model: str = "entry-model") -> dict:
    return {
        "pool": "alpha", "model_id": model, "skip_which_check": True,
        "argv_template": [sys.executable, "-c", _ECHO, "{model}"],
    }


def _fixed(model: str = "fixed-model") -> dict:
    return {
        "pool": "alpha", "model_id": model, "skip_which_check": True,
        "argv_template": [sys.executable, "-c", _ECHO, model],
    }


def _wait(pred, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


class PoolModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pool-model-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _select(self, **config):
        return select_turn_executor(self.root, executors=[_entry()], effective_config=_cfg(**config))

    def _argv(self, chosen) -> list:
        result = run_declarative_executor(chosen, "ping", self.root)
        self.assertEqual((result["ok"], result["exit_code"], result["error_code"]), (True, 0, None))
        echoed = json.loads(result["reply_text"])
        self.assertEqual(echoed[0], sys.executable)
        self.assertEqual(echoed[1], "-c")
        return echoed

    def test_preferred_model_wins_and_expands_argv(self):
        config = _cfg(pool_preferred_models={"alpha": ["preferred-model"]})
        entry = _entry()
        self.assertEqual(resolve_pool_model("alpha", entry, config), "preferred-model")
        chosen = select_turn_executor(self.root, executors=[entry], effective_config=config)
        self.assertNotIn("resolved_model", entry)
        self.assertEqual((chosen["model_id"], chosen["resolved_model"]), ("entry-model", "preferred-model"))
        self.assertEqual(self._argv(chosen), [sys.executable, "-c", "preferred-model"])

    def test_excluded_preferred_falls_through_until_none_remain(self):
        fallen = self._select(pool_preferred_models={"alpha": ["skip-model", "kept-model"]},
                              pool_exclude_models={"alpha": ["skip-model"]})
        self.assertEqual(fallen["resolved_model"], "kept-model")
        self.assertEqual(self._argv(fallen)[-1], "kept-model")
        own = self._select(pool_preferred_models={"alpha": ["skip-model"]},
                           pool_exclude_models={"alpha": ["skip-model"]})
        self.assertEqual(own["resolved_model"], "entry-model")
        with self.assertRaises(TaskTurnError) as blocked:
            self._select(pool_preferred_models={"alpha": ["skip-model", "also-skip"]},
                         pool_exclude_models={"alpha": ["skip-model", "also-skip", "entry-model"]})
        self.assertEqual(blocked.exception.code, "no_eligible_executor")

    def test_include_list_restricts_candidates(self):
        kept = self._select(pool_preferred_models={"alpha": ["outside-model", "inside-model"]},
                            pool_include_models={"alpha": ["inside-model", "entry-model"]})
        self.assertEqual(kept["resolved_model"], "inside-model")
        only_entry = self._select(pool_preferred_models={"alpha": ["outside-model"]},
                                  pool_include_models={"alpha": ["entry-model"]})
        self.assertEqual(only_entry["resolved_model"], "entry-model")
        with self.assertRaises(TaskTurnError) as blocked:
            self._select(pool_preferred_models={"alpha": ["outside-model"]},
                         pool_include_models={"alpha": ["other-model"]})
        self.assertEqual(blocked.exception.code, "no_eligible_executor")

    def test_placeholder_without_any_model_is_ineligible(self):
        bare = {"pool": "alpha", "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True}
        chosen = select_turn_executor(self.root, executors=[bare], effective_config=_cfg())
        self.assertIsNone(chosen["resolved_model"])
        slotted = {**bare, "argv_template": [sys.executable, "-c", "pass", "{model}"]}
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(self.root, executors=[slotted], effective_config=_cfg())
        self.assertEqual(blocked.exception.code, "no_eligible_executor")

    def test_fixed_model_excluded_ignores_other_preference(self):
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(self.root, executors=[_fixed()], effective_config=_cfg(
                pool_preferred_models={"alpha": ["preferred-model"]},
                pool_exclude_models={"alpha": ["fixed-model"]}))
        self.assertEqual(blocked.exception.code, "no_eligible_executor")

    def test_fixed_model_outside_include_ignores_preference(self):
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(self.root, executors=[_fixed()], effective_config=_cfg(
                pool_preferred_models={"alpha": ["preferred-model"]},
                pool_include_models={"alpha": ["preferred-model"]}))
        self.assertEqual(blocked.exception.code, "no_eligible_executor")

    def test_fixed_model_keeps_model_id_and_argv(self):
        chosen = select_turn_executor(self.root, executors=[_fixed()], effective_config=_cfg(
            pool_preferred_models={"alpha": ["preferred-model"]}))
        self.assertEqual(chosen["resolved_model"], "fixed-model")
        self.assertEqual(self._argv(chosen), [sys.executable, "-c", "fixed-model"])

    def test_bridge_records_resolved_preferred_model(self):
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.root)
        dest = self.root / "coordination" / "project-config.json"
        write_active_test_config(self.root, {
            "schema": "project-coop-config/1", "enforce_pool_gates": False, "default_pool_enabled": True,
            "pool_preferred_models": {"local": ["preferred-model"]},
        }, config_path=dest)
        state, exec_path = self.root / "state", self.root / "executors.json"
        row = {"pool": "local", "modes": ["ask", "work"], "model_id": "entry-model", "skip_which_check": True,
               "argv_template": [sys.executable, "-c", _ECHO, "{model}"]}
        exec_path.write_text(json.dumps([row]), encoding="utf-8")
        bridge = MobileTaskBridge(self.root, state_dir=state, executors_path=exec_path, poll_interval_sec=0.05)
        bridge.start()
        try:
            turn = create_task_turn(self.root, prompt="ping-model", state_dir=state)
            turn_id = turn["turn_id"]
            done = lambda: (get_task_turn(self.root, turn_id, state_dir=state) or {}).get("status") == "completed"
            self.assertTrue(_wait(done))
            saved = get_task_turn(self.root, turn_id, state_dir=state) or {}
            self.assertEqual(saved["selected_model"], "preferred-model")
            self.assertEqual(json.loads(saved["reply_text"]), [sys.executable, "-c", "preferred-model"])
        finally:
            bridge.stop(timeout_sec=5)
