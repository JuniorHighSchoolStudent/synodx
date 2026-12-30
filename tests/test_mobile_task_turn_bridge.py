"""Tests for the mobile task turn store and declarative execution bridge."""
from __future__ import annotations

import json, sys, tempfile, threading, time, unittest
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge, load_turn_executors, resolve_turn_executors_path, run_declarative_executor, select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, cancel_task_turn, create_task_turn, get_task_turn, list_task_turns, recover_interrupted_turns, update_task_turn

_COPY = (
    "import pathlib,sys; pathlib.Path(sys.argv[2]).write_text("
    "pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'), encoding='utf-8')"
)


def _wait(pred, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _cfg(**extra) -> dict:
    config = {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_include_models": {}, "pool_exclude_models": {},
        "pool_preferred_models": {},
    }
    config.update(extra)
    return config


def _exec(pool: str, model: str | None = None) -> dict:
    row = {"pool": pool, "argv_template": [sys.executable, "-c", "pass"], "skip_which_check": True}
    if model:
        row["model_id"] = model
    return row


def _turn(root, turn_id, state):
    return get_task_turn(root, turn_id, state_dir=state) or {}


def _dispatch(state: Path, paused: bool) -> None:
    state.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "owner-action-inbox/1", "inbox_revision": 1, "paused": paused,
               "dispatch_reason": "test", "help_requests": [], "processed_intents": {}}
    (state / "inbox-state.json").write_text(json.dumps(payload), encoding="utf-8")


def _allow_pools(root: Path) -> None:
    from tests._owner_auth_helper import write_active_test_config
    dest = root / "coordination" / "project-config.json"
    write_active_test_config(root, {"schema": "project-coop-config/1", "enforce_pool_gates": False,
                                    "default_pool_enabled": True}, config_path=dest)


def _write_executor(path: Path, argv: list[str], **extra) -> None:
    row = {"pool": "local", "modes": ["ask", "work"], "argv_template": argv}
    row.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([row]), encoding="utf-8")


class TurnStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-store-")
        self.root, self.state = Path(self._tmp.name), Path(self._tmp.name) / "state"

    def tearDown(self):
        self._tmp.cleanup()

    def test_lifecycle_lists_updates_cancel_and_recovers(self):
        first = create_task_turn(self.root, prompt="one", now_ts=1, state_dir=self.state)
        second = create_task_turn(self.root, prompt="two", mode="work", now_ts=2, state_dir=self.state)
        order = [item["turn_id"] for item in list_task_turns(self.root, state_dir=self.state)]
        self.assertEqual(order, [second["turn_id"], first["turn_id"]])
        self.assertEqual(first["status"], "queued")
        updated = update_task_turn(self.root, first["turn_id"], {"reply_text": "noted"}, now_ts=3,
                                   state_dir=self.state)
        self.assertEqual((updated["reply_text"], updated["updated_at"]), ("noted", 3))
        queued = cancel_task_turn(self.root, second["turn_id"], state_dir=self.state, now_ts=4)
        self.assertEqual(queued["status"], "cancelled")
        self.assertTrue(queued["cancel_requested"])
        self.assertEqual(queued["error_code"], "cancelled_by_user")
        with self.assertRaises(TaskTurnError) as ctx:
            cancel_task_turn(self.root, second["turn_id"], state_dir=self.state)
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ("turn_already_terminal", 409))
        update_task_turn(self.root, first["turn_id"], {"status": "running"}, state_dir=self.state)
        recovered = recover_interrupted_turns(self.root, now_ts=6, state_dir=self.state)
        self.assertEqual(recovered[0]["turn_id"], first["turn_id"])
        self.assertEqual((recovered[0]["status"], recovered[0]["error_code"]), ("failed", "interrupted_on_restart"))
        with self.assertRaises(TaskTurnError) as missing:
            cancel_task_turn(self.root, "missing-turn", state_dir=self.state)
        self.assertEqual(missing.exception.status_code, 404)
        with self.assertRaises(TaskTurnError) as blank:
            create_task_turn(self.root, prompt=" ", state_dir=self.state)
        self.assertEqual(blank.exception.code, "prompt_required")
        with self.assertRaises(TaskTurnError):
            get_task_turn(self.root, "../escape", state_dir=self.state)


class SelectExecutorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-select-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_gates_acl_weights_preference_and_empty(self):
        gated = select_turn_executor(
            self.root, executors=[_exec("gated", "m-g"), _exec("beta", "m-b")],
            effective_config=_cfg(pool_gates={"gated": {"enabled": False, "reason": "off"}},
                                  pool_usage_weights={"gated": 50, "beta": 1}))
        self.assertEqual(gated["pool"], "beta")
        included = select_turn_executor(
            self.root, executors=[_exec("alpha", "m-ban"), _exec("alpha", "m-new")],
            effective_config=_cfg(pool_include_models={"alpha": ["m-new"]}))
        self.assertEqual(included["model_id"], "m-new")
        excluded = select_turn_executor(
            self.root, executors=[_exec("alpha", "m-old"), _exec("alpha", "m-keep")],
            effective_config=_cfg(pool_exclude_models={"alpha": ["m-old"]}))
        self.assertEqual(excluded["model_id"], "m-keep")
        rows = [_exec("beta", "m-b"), _exec("alpha", "m-pref")]
        tied = select_turn_executor(self.root, executors=rows, effective_config=_cfg(
            pool_preferred_models={"alpha": ["m-pref"]}, pool_usage_weights={"alpha": 1, "beta": 1}))
        self.assertEqual(tied["model_id"], "m-pref")
        weighted = select_turn_executor(self.root, executors=rows, effective_config=_cfg(
            pool_usage_weights={"alpha": 1, "beta": 8}))
        self.assertEqual(weighted["pool"], "beta")
        flipped = select_turn_executor(self.root, executors=rows, prior_usage={"beta": 40}, effective_config=_cfg(
            pool_usage_weights={"alpha": 1, "beta": 8}))
        self.assertEqual(flipped["pool"], "alpha")
        forced = select_turn_executor(self.root, executors=rows, preferred_pool="alpha", effective_config=_cfg(
            pool_usage_weights={"alpha": 1, "beta": 8}))
        self.assertEqual(forced["pool"], "alpha")
        with self.assertRaises(TaskTurnError) as empty:
            select_turn_executor(self.root, executors=[], effective_config=_cfg())
        self.assertEqual((empty.exception.code, empty.exception.status_code), ("executor_not_configured", 503))
        self.assertEqual(load_turn_executors(self.root), [])
        self.assertEqual(resolve_turn_executors_path(self.root), self.root / ".synodx" / "turn-executors.json")


class DeclarativeExecutorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-exec-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stdin_files_timeout_and_cancel(self):
        stdin_out = run_declarative_executor(
            {"pool": "local", "stdin_mode": "prompt", "argv_template": [
                sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().strip().upper())"]},
            "hello", self.root)
        self.assertEqual(stdin_out["reply_text"], "HELLO")
        file_out = run_declarative_executor(
            {"pool": "local", "output_mode": "output_file", "argv_template": [
                sys.executable, "-c", _COPY, "{prompt_file}", "{output_file}"]},
            "from-file", self.root)
        self.assertEqual(file_out["reply_text"], "from-file")
        timed = run_declarative_executor(
            {"pool": "local", "timeout_sec": 0.45, "argv_template": [
                sys.executable, "-c", "import time; time.sleep(8)"]},
            "x", self.root)
        self.assertEqual(timed["error_code"], "executor_timeout")
        self.assertFalse(timed["cancelled"])
        flag, timer = threading.Event(), threading.Timer(0.25, lambda: None)
        timer = threading.Timer(0.25, flag.set)
        timer.daemon = True
        timer.start()
        try:
            cancelled = run_declarative_executor(
                {"pool": "local", "argv_template": [sys.executable, "-c", "import time; time.sleep(30)"]},
                "x", self.root, cancel_event=flag)
        finally:
            timer.cancel()
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual((cancelled["error_code"], cancelled["exit_code"]), ("cancelled_by_user", -1))

    def test_large_stdout_completes_without_deadlock(self):
        script = "import sys; sys.stdout.buffer.write(b'Z' * 70000)"
        result = run_declarative_executor(
            {"pool": "local", "timeout_sec": 20, "argv_template": [sys.executable, "-c", script]},
            "bulk", self.root)
        self.assertGreater(len(result["reply_text"]), 64 * 1024)
        self.assertEqual((result["ok"], result["error_code"], result["exit_code"]), (True, None, 0))


class BridgeLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-bridge-")
        self.root = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.state = self.root / "state"
        self.exec_path = self.root / "executors.json"
        _allow_pools(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _bridge(self, sink):
        return MobileTaskBridge(self.root, state_dir=self.state, executors_path=self.exec_path,
                                event_sink=sink, poll_interval_sec=0.05)

    def test_queued_turn_completes_and_emits_events(self):
        _write_executor(self.exec_path, [sys.executable, "-c", _COPY, "{prompt_file}", "{output_file}"],
                        output_mode="output_file")
        events = []
        bridge = self._bridge(lambda kind, payload: events.append((kind, payload.get("status"))))
        bridge.start()
        try:
            turn = create_task_turn(self.root, prompt="ping-task", state_dir=self.state)
            self.assertTrue(_wait(lambda: _turn(self.root, turn["turn_id"], self.state).get("status") == "completed"))
            done = _turn(self.root, turn["turn_id"], self.state)
            self.assertIn("ping-task", done["reply_text"])
            self.assertIn("不要修改任何文件", done["reply_text"])
            self.assertEqual([item[0] for item in events], ["turn_started", "turn_completed"])
            self.assertEqual(bridge.status()["processed_count"], 1)
            self.assertTrue(bridge.status()["executors_configured"])
        finally:
            bridge.stop(timeout_sec=5)

    def test_pause_defers_until_resume(self):
        _write_executor(self.exec_path, [sys.executable, "-c", _COPY, "{prompt_file}", "{output_file}"],
                        output_mode="output_file")
        _dispatch(self.state, True)
        bridge = self._bridge(None)
        bridge.start()
        try:
            turn = create_task_turn(self.root, prompt="hold-task", state_dir=self.state)
            turn_id = turn["turn_id"]
            self.assertTrue(_wait(lambda: _turn(self.root, turn_id, self.state).get("paused_deferred") is True))
            self.assertEqual(_turn(self.root, turn_id, self.state)["status"], "queued")
            _dispatch(self.state, False)
            bridge.wake()
            self.assertTrue(_wait(lambda: _turn(self.root, turn_id, self.state).get("status") == "completed"))
        finally:
            bridge.stop(timeout_sec=5)

    def test_live_cancel_of_running_turn(self):
        _write_executor(self.exec_path, [sys.executable, "-c", "import time; time.sleep(30)"], timeout_sec=8)
        events = []
        bridge = self._bridge(lambda kind, payload: events.append(kind))
        bridge.start()
        try:
            turn = create_task_turn(self.root, prompt="slow-task", state_dir=self.state)
            turn_id = turn["turn_id"]
            self.assertTrue(_wait(lambda: _turn(self.root, turn_id, self.state).get("status") == "running"))
            snap = bridge.cancel_turn(turn_id)
            self.assertEqual(snap["status"], "running")
            self.assertTrue(snap["cancel_requested"])
            self.assertTrue(_wait(lambda: _turn(self.root, turn_id, self.state).get("status") == "cancelled"))
            self.assertTrue(_wait(lambda: len(events) >= 2))
            self.assertEqual(events, ["turn_started", "turn_cancelled"])
        finally:
            bridge.stop(timeout_sec=5)
