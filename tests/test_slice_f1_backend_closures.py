"""Regression tests for F1 backend Stage-2 closures."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.dashboard import dashboard_session_routes as session_routes
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer
from synodx.storage.fencing.journal_fencing_primitives import FencingError
from synodx.policy.config.layered_config_manager import GLOBAL_ONLY_SECURITY_FIELDS, GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, _GLOBAL_ONLY_SECURITY_FIELDS, LayeredConfigError, apply_config_patch, read_project_layer_config
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, resolve_turn_store_dir, update_task_turn
from synodx.orchestration.projects.project_external_onboarder import ExternalOnboardingError, _derive_dest_name, _git_clone_env, import_remote_project
from synodx.storage.fencing.scheduler_instance_lease import LEASE_SCHEMA, LeaseCorruptError, LeaseFencingError, lease_journal_dir, lease_state_path, peek_lease_state
from synodx.telemetry.trace.trace_lane_registry import TraceLaneRegistry, build_trace_timeline
from synodx.telemetry.bootstrap.trellis_spec_plugin import TRELLIS_PLUGIN_ID

_CHILD_SCRIPT = r'''
import json, sys, time
from pathlib import Path
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch
root, global_path, project_path = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
ready, go = Path(sys.argv[4]), Path(sys.argv[5])
ready.write_text("ready", encoding="utf-8")
deadline = time.time() + 20
while not go.exists() and time.time() < deadline:
    time.sleep(0.002)
try:
    result = apply_config_patch(
        root, {"mode": "observe"}, expected_sha256=None, require_cas=True,
        global_config_path=global_path, project_config_path=project_path)
    print(json.dumps({"ok": True, "applied_sha256": result["applied_sha256"]}))
except LayeredConfigError as error:
    print(json.dumps({"ok": False, "code": error.code}))
'''


class _FakeHandler:
    def __init__(self, root, cfg=None, *, project_id=None, token="loop-token"):
        self.root = Path(root)
        self.cfg = dict(cfg or {})
        self.project_id = project_id or self.root.name
        self.client_address = ("127.0.0.1", 50000)
        self.path = "/"
        self.headers = {
            "Host": "127.0.0.1",
            "X-Synodx-Session-Token": token,
        }
        self._post_body_read = True
        self._body_payload = None
        self.status = None
        self.response = None
        state = {
            "root": self.root,
            "token": token,
            "config": self.cfg,
            "snapshot_options": self.cfg,
            "registry_path": None,
            "changed": threading.Condition(),
            "write_lock": threading.Lock(),
            "version": 0,
            "enable_device_pairing": False,
            "device_ledger_path": self.root / "device-ledger.json",
            "cursor_buffer": EventCursorBuffer(),
        }
        self.server = SimpleNamespace(coop_state=state, state=state)

    def _resolve_target(self, selector):
        entry = {"project_id": self.project_id, "target_root": str(self.root)}
        return self.root, entry, dict(self.cfg), dict(self.cfg)

    def _body(self):
        return self._body_payload or {}

    def _send(self, status, body, *args, **kwargs):
        self.status = status
        self.response = body

    def _drain_unread_body(self):
        return None


class _FakeHub:
    def __init__(self, raw):
        self.raw = raw

    def status(self, project_root=None):
        return self.raw


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _snapshot_tree(directory: Path) -> dict:
    if not directory.exists():
        return {}
    entries = {}
    for path in sorted([directory, *directory.rglob("*")]):
        relative = "." if path == directory else path.relative_to(directory).as_posix()
        info = path.stat()
        entries[relative] = (
            path.is_dir(), info.st_mtime_ns, info.st_size if path.is_file() else None)
    return entries


def _lease_payload(project_id: str = "proj", epoch: int = 2,
                   released: bool = False) -> dict:
    return {
        "schema": LEASE_SCHEMA,
        "work_ref": f"scheduler-hub:{project_id}",
        "project_id": project_id,
        "instance_id": "inst-1",
        "owner_pid": 1234,
        "owner_create_time_ns": None,
        "epoch": epoch,
        "claim_id": "claim-1",
        "lease_clock_source": "wall_utc_epoch_sec",
        "acquired_at": 1.0,
        "lease_expires_at": 9999999999.0,
        "child_processes": [],
        "released": released,
    }


class LayeredConfigClosureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.project_path = self.root / "coordination" / "project-config.json"
        self.global_path = Path(self._tmp.name) / "global.json"

    def test_global_only_constant_and_read_only_project_layer_read(self):
        self.assertEqual(
            GLOBAL_ONLY_SECURITY_FIELDS,
            ("allowed_import_roots", "allowed_remote_hosts"))
        self.assertEqual(_GLOBAL_ONLY_SECURITY_FIELDS, GLOBAL_ONLY_SECURITY_FIELDS)
        missing, sha = read_project_layer_config(self.root)
        self.assertEqual((missing, sha), ({}, None))
        self.assertFalse((self.root / "coordination").exists())
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "enabled_plugins": ["global.plugin"],
            "allowed_remote_hosts": ["example.com"],
        })
        _write_json(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "mode": "active",
            "enabled_plugins": ["project.plugin"],
            "allowed_remote_hosts": ["evil.example"],
        })
        before = self.project_path.read_bytes()
        before_mtime = self.project_path.stat().st_mtime_ns
        layer, sha = read_project_layer_config(self.root)
        self.assertNotIn("schema", layer)
        self.assertEqual(layer["mode"], "active")
        self.assertEqual(layer["enabled_plugins"], ["project.plugin"])
        self.assertEqual(sha, hashlib.sha256(before).hexdigest())
        self.assertEqual(self.project_path.read_bytes(), before)
        self.assertEqual(self.project_path.stat().st_mtime_ns, before_mtime)
        explicit, explicit_sha = read_project_layer_config(
            self.root, project_config_path=self.project_path)
        self.assertEqual(explicit, layer)
        self.assertEqual(explicit_sha, sha)
        self.assertNotIn("global.plugin", json.dumps(explicit))

    def test_existing_empty_object_project_config_keeps_real_sha(self):
        self.project_path.parent.mkdir(parents=True, exist_ok=True)
        self.project_path.write_text("{}", encoding="utf-8")
        layer, sha = read_project_layer_config(
            self.root, project_config_path=self.project_path)
        self.assertEqual(layer, {})
        self.assertEqual(sha, hashlib.sha256(b"{}").hexdigest())
        self.assertIsNotNone(sha)

    def test_corrupt_existing_project_config_null_cas_conflicts_before_parse(self):
        self.project_path.parent.mkdir(parents=True, exist_ok=True)
        self.project_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(
                self.root, {"mode": "observe"}, expected_sha256=None,
                require_cas=True, global_config_path=self.global_path,
                project_config_path=self.project_path)
        self.assertEqual(caught.exception.code, "config_cas_conflict")
        self.assertEqual(self.project_path.read_bytes(), b"{not-json")

    def test_invalid_patch_null_cas_on_existing_file_raises_validation_error(self):
        self.project_path.parent.mkdir(parents=True, exist_ok=True)
        self.project_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(
                self.root, {"enabled_plugins": "not-a-list"}, expected_sha256=None,
                require_cas=True, global_config_path=self.global_path,
                project_config_path=self.project_path)
        self.assertEqual(caught.exception.code, "enabled_plugins_invalid")
        self.assertEqual(self.project_path.read_bytes(), b"{not-json")

    def test_incremental_patch_validates_against_existing_disk_config(self):
        _write_json(self.project_path, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "watchdog_wall_timeout_sec": 900.0,
        })
        _, sha = read_project_layer_config(
            self.root, project_config_path=self.project_path)
        result = apply_config_patch(
            self.root, {"watchdog_idle_timeout_sec": 400.0},
            expected_sha256=sha, require_cas=True,
            global_config_path=self.global_path,
            project_config_path=self.project_path)
        self.assertIs(result["applied"], True)
        self.assertEqual(
            result["effective_config"]["effective"]["watchdog_idle_timeout_sec"],
            400.0)

    def test_first_create_null_cas_race_with_global_wall_returns_conflict(self):
        _write_json(self.global_path, {
            "schema": GLOBAL_USER_CONFIG_SCHEMA,
            "watchdog_wall_timeout_sec": 900.0,
        })
        self.assertFalse(self.project_path.exists())
        first = apply_config_patch(
            self.root, {"watchdog_idle_timeout_sec": 350.0},
            expected_sha256=None, require_cas=True,
            global_config_path=self.global_path,
            project_config_path=self.project_path)
        self.assertIs(first["applied"], True)
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(
                self.root, {"watchdog_idle_timeout_sec": 400.0},
                expected_sha256=None, require_cas=True,
                global_config_path=self.global_path,
                project_config_path=self.project_path)
        self.assertEqual(caught.exception.code, "config_cas_conflict")
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["watchdog_idle_timeout_sec"], 350.0)
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(
                self.root, {"watchdog_idle_timeout_sec": -1},
                expected_sha256=None, require_cas=True,
                global_config_path=self.global_path,
                project_config_path=self.project_path)
        self.assertEqual(caught.exception.code, "watchdog_timeout_invalid")
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(
                self.root, {
                    "watchdog_idle_timeout_sec": 500.0,
                    "watchdog_wall_timeout_sec": 100.0,
                },
                expected_sha256=None, require_cas=True,
                global_config_path=self.global_path,
                project_config_path=self.project_path)
        self.assertEqual(caught.exception.code, "watchdog_timeout_invalid")

    def test_concurrent_first_creation_null_cas_has_one_winner(self):
        root = Path(self._tmp.name) / "concurrent"
        root.mkdir()
        project_path = root / "coordination" / "project-config.json"
        repo_root = Path(__file__).resolve().parent.parent
        ready_paths, go_path = [], Path(self._tmp.name) / "go"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(repo_root)
        procs = []
        for index in range(2):
            ready = Path(self._tmp.name) / f"ready-{index}"
            ready_paths.append(ready)
            command = [
                sys.executable, "-B", "-c", _CHILD_SCRIPT,
                str(root), str(self.global_path), str(project_path),
                str(ready), str(go_path),
            ]
            procs.append(subprocess.Popen(
                command, cwd=str(repo_root), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        deadline = time.time() + 20
        while any(not path.exists() for path in ready_paths):
            if time.time() > deadline:
                self.fail("child processes did not become ready")
            time.sleep(0.01)
        go_path.write_text("go", encoding="utf-8")
        results = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, stderr)
            results.append(json.loads(stdout.strip().splitlines()[-1]))
        winners = [row for row in results if row["ok"]]
        conflicts = [row for row in results
                     if not row["ok"] and row["code"] == "config_cas_conflict"]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(len(conflicts), 1, results)
        saved = project_path.read_bytes()
        self.assertEqual(winners[0]["applied_sha256"],
                         hashlib.sha256(saved).hexdigest())
        self.assertEqual(json.loads(saved)["mode"], "observe")


class PluginToggleRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.project_path = self.root / "coordination" / "project-config.json"
        self.global_path = Path(self._tmp.name) / "global.json"
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "dashboard_port": 8899,
        })
        self.cfg = {
            "global_config_path": self.global_path,
            "project_config_path": self.project_path,
        }

    def _post(self, body, *, headers=None, root=None):
        handler = _FakeHandler(root or self.root, self.cfg)
        if headers:
            handler.headers.update(headers)
        session_routes.handle_session_and_trace_post(
            handler, "/api/v1/plugins/toggle", body)
        return handler.status, handler.response

    def test_toggle_requires_cas_accepts_first_null_and_rejects_repeat_null(self):
        missing = {"plugin_id": "project_spec.trellis", "enabled": True}
        status, payload = self._post(missing)
        self.assertEqual((status, payload["error"]),
                         (400, "expected_sha256_required"))
        empty = {**missing, "expected_sha256": "  "}
        status, payload = self._post(empty)
        self.assertEqual((status, payload["error"]),
                         (400, "expected_sha256_required"))
        first = {**missing, "expected_sha256": None}
        status, payload = self._post(first)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["enabled_plugins"], ["project_spec.trellis"])
        saved_bytes = self.project_path.read_bytes()
        saved = json.loads(saved_bytes)
        self.assertEqual(saved["enabled_plugins"], ["project_spec.trellis"])
        self.assertEqual(saved["schema"], PROJECT_COOP_CONFIG_SCHEMA)
        self.assertNotIn("dashboard_port", saved_bytes.decode("utf-8"))
        status, payload = self._post(first)
        self.assertEqual((status, payload["error"]),
                         (409, "config_cas_conflict"))
        self.assertEqual(self.project_path.read_bytes(), saved_bytes)
        status, payload = self._post(
            {**missing, "enabled": False}, headers={"If-Match": "0" * 64})
        self.assertEqual((status, payload["error"]),
                         (409, "config_cas_conflict"))

    def test_toggle_corrupt_project_config_null_cas_returns_409(self):
        self.project_path.parent.mkdir(parents=True, exist_ok=True)
        self.project_path.write_text("{not-json", encoding="utf-8")
        status, payload = self._post({
            "plugin_id": "project_spec.trellis",
            "enabled": True,
            "expected_sha256": None,
        })
        self.assertEqual((status, payload["error"]),
                         (409, "config_cas_conflict"))
        self.assertEqual(self.project_path.read_bytes(), b"{not-json")


class LeasePeekClosureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()

    def test_peek_missing_and_existing_lease_have_zero_side_effects(self):
        turns = resolve_turn_store_dir(self.root)
        before = _snapshot_tree(self.root)
        self.assertIsNone(peek_lease_state(turns, project_id="proj"))
        self.assertEqual(_snapshot_tree(self.root), before)
        turns_existing = self.root / "turns"
        turns_existing.mkdir()
        before_existing = _snapshot_tree(turns_existing)
        self.assertIsNone(peek_lease_state(turns_existing, project_id="proj"))
        self.assertEqual(_snapshot_tree(turns_existing), before_existing)
        lease_path = lease_state_path(turns_existing)
        legacy = {
            "epoch": 1, "owner_pid": 424242, "claim_id": "SECRET_CLAIM_ID",
            "lease_expires_at": 9999999999, "released": False,
        }
        _write_json(lease_path, legacy)
        before_legacy = _snapshot_tree(turns_existing)
        self.assertIsNone(peek_lease_state(turns_existing, project_id="proj"))
        self.assertEqual(_snapshot_tree(turns_existing), before_legacy)
        _write_json(lease_path, _lease_payload())
        before_lease = _snapshot_tree(turns_existing)
        state = peek_lease_state(turns_existing, project_id="proj")
        self.assertEqual(state["state"], "active")
        self.assertEqual(state["epoch"], 2)
        self.assertEqual(_snapshot_tree(turns_existing), before_lease)
        self.assertFalse(lease_journal_dir(turns_existing).exists())
        self.assertFalse(any(
            path.name.endswith(".lock") for path in turns_existing.rglob("*")))
        self.assertEqual(
            peek_lease_state(turns_existing, project_id="other"),
            {"state": "unknown"})
        self.assertEqual(_snapshot_tree(turns_existing), before_lease)

    def test_peek_epoch_diverged_and_exception_mapping(self):
        turns = Path(self._tmp.name) / "turns-with-epochs"
        lease_path = lease_state_path(turns)
        _write_json(lease_path, _lease_payload(epoch=1))
        journal = lease_journal_dir(turns)
        _write_json(journal / "epochs.json", {
            "scheduler-hub:proj": {
                "claim_id": "claim-2", "epoch": 5, "max_epoch": 5,
                "owner_id": "inst-1",
            },
        })
        before = _snapshot_tree(turns)
        state = peek_lease_state(turns, project_id="proj")
        self.assertEqual(state["state"], "epoch_diverged_stale")
        self.assertEqual(_snapshot_tree(turns), before)
        self.assertEqual(_read_lease_info_with_error(FencingError("x")),
                         {"state": "unsupported"})
        self.assertEqual(_read_lease_info_with_error(
            LeaseFencingError("unsupported_platform_fencing")),
            {"state": "unsupported"})
        self.assertEqual(_read_lease_info_with_error(LeaseCorruptError("bad")),
                         {"state": "unknown"})
        self.assertEqual(_read_lease_info_with_error(OSError("bad")),
                         {"state": "unknown"})
        self.assertEqual(_read_lease_info_with_error(ValueError("bad")),
                         {"state": "unknown"})
        self.assertIsNone(session_routes._read_readonly_lease_info(
            self.root, "proj"))

    def test_v1_missing_instance_and_malformed_legacy_leases_fail_closed(self):
        turns = resolve_turn_store_dir(self.root)
        lease_path = lease_state_path(turns)
        missing_instance = _lease_payload()
        del missing_instance["instance_id"]
        blank_instance = _lease_payload()
        blank_instance["instance_id"] = "   "
        for payload in (missing_instance, blank_instance, {}, {"epoch": "bad"}):
            with self.subTest(payload=payload):
                _write_json(lease_path, payload)
                with self.assertRaises(LeaseCorruptError) as caught:
                    peek_lease_state(turns, project_id="proj")
                self.assertEqual(str(caught.exception), "lease_state_invalid")
                self.assertEqual(
                    session_routes._read_readonly_lease_info(self.root, "proj"),
                    {"state": "unknown"})
        legacy = {
            "epoch": 1, "owner_pid": 424242, "claim_id": "legacy-claim",
            "lease_expires_at": 9999999999, "released": False,
        }
        _write_json(lease_path, legacy)
        self.assertIsNone(peek_lease_state(turns, project_id="proj"))
        self.assertIsNone(session_routes._read_readonly_lease_info(
            self.root, "proj"))


def _read_lease_info_with_error(error):
    root = Path(tempfile.gettempdir()) / "lease-readonly-route-mock"
    with mock.patch.object(session_routes, "peek_lease_state", side_effect=error):
        return session_routes._read_readonly_lease_info(root, "proj")


class HubStatusMatchingTests(unittest.TestCase):
    def test_hub_status_matches_project_and_rejects_conflicts(self):
        root_a = Path(tempfile.gettempdir()) / "hub-project-a"
        root_b = Path(tempfile.gettempdir()) / "hub-project-b"
        raw = {
            "running": True,
            "project_mode": "active",
            "queued_turns": 9,
            "in_flight_attempts": 9,
            "projects": [
                {
                    "project_id": "a", "project_root": str(root_a),
                    "execution_mode": "active",
                    "bridge": {"running": True, "active_turn_id": "turn-a"},
                    "queued_turns": 1, "in_flight_attempts": 1,
                },
                {
                    "project_id": "b", "project_root": str(root_b),
                    "execution_mode": "paused",
                    "bridge": {"running": False, "active_turn_id": "turn-b"},
                    "queued_turns": 2, "in_flight_attempts": 3,
                },
            ],
        }
        matched = session_routes._hub_status(
            raw, project_root=root_b, project_id="b",
            queued_turns=4, in_flight_attempts=5)
        self.assertEqual(matched, {
            "running": True, "project_mode": "paused",
            "active_turn_id": "turn-b", "queued_turns": 4,
            "in_flight_attempts": 5})
        from_row = session_routes._hub_status(
            raw, project_root=root_b, project_id="b")
        self.assertEqual((from_row["queued_turns"], from_row["in_flight_attempts"]),
                         (2, 3))
        self.assertEqual(from_row["active_turn_id"], "turn-b")
        unmatched = session_routes._hub_status(
            raw, project_root=root_a, project_id="b",
            queued_turns=4, in_flight_attempts=5)
        self.assertEqual(unmatched, {
            "running": False, "project_mode": "unknown",
            "active_turn_id": None, "queued_turns": 0,
            "in_flight_attempts": 0})
        conflict = {
            "projects": [{
                "project_id": "b", "project_root": str(root_a),
                "execution_mode": "active", "queue_turns": 1,
            }],
        }
        self.assertEqual(session_routes._hub_status(
            conflict, project_root=root_b, project_id="b"), unmatched)
        single = {
            "running": True, "project_mode": "observe",
            "active_turn_id": "turn-single", "queued_turns": 6,
            "in_flight_attempts": 7,
        }
        self.assertEqual(session_routes._hub_status(single), {
            "running": True, "project_mode": "observe",
            "active_turn_id": "turn-single", "queued_turns": 6,
            "in_flight_attempts": 7})
        self.assertEqual(
            session_routes._hub_status(single, queued_turns=0, in_flight_attempts=0),
            {"running": True, "project_mode": "observe",
             "active_turn_id": "turn-single", "queued_turns": 0,
             "in_flight_attempts": 0})
        self.assertIsNone(session_routes._hub_status(None))


class TurnTruthRouteClosureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        (self.root / "coordination").mkdir()
        self.project_config = self.root / "coordination" / "project-config.json"
        _write_json(self.project_config, {
            "schema": PROJECT_COOP_CONFIG_SCHEMA,
            "project_id": "proj-live",
            "mode": "observe",
            "enabled_plugins": [],
        })
        self.global_path = Path(self._tmp.name) / "absent-global.json"
        self.cfg = {
            "global_config_path": self.global_path,
            "project_config_path": self.project_config,
        }
        self._seed_turns()

    def _seed_turns(self):
        for turn_id, now_ts in (("q1", 1), ("q2", 2), ("r1", 3)):
            create_task_turn(
                self.root, prompt=turn_id, mode="ask", turn_id=turn_id,
                initial_status="queued", now_ts=now_ts)
        update_task_turn(self.root, "r1", {"status": "running"}, now_ts=4)

    def _handler(self):
        handler = _FakeHandler(
            self.root, self.cfg, project_id="proj-live")
        raw_hub = {
            "running": True,
            "projects": [{
                "project_id": "proj-live",
                "project_root": str(self.root),
                "execution_mode": "observe",
                "bridge": {"running": True, "active_turn_id": "r1"},
            }],
        }
        handler.server.coop_state["scheduler_hub"] = _FakeHub(raw_hub)
        return handler

    def test_turn_counts_reach_scheduler_plugins_and_trace(self):
        self.assertEqual(session_routes._count_turn_states(self.root), (2, 3))
        handler = self._handler()
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["scheduler_hub"]["queued_turns"], 2)
        self.assertEqual(app["scheduler_hub"]["in_flight_attempts"], 3)
        plugins = session_routes._plugins(handler, None)
        trellis = next(
            row for row in plugins["plugins"]
            if row["plugin_id"] == TRELLIS_PLUGIN_ID)
        self.assertEqual(trellis["state"], "draining")
        self.assertIsNotNone(plugins["project_sha256"])
        self.assertEqual(plugins["project_enabled_plugins"], [])
        captured = {}

        def fake_timeline(*args, **kwargs):
            captured.update(kwargs)
            return {"spans": []}

        with mock.patch.object(session_routes, "build_trace_timeline",
                               side_effect=fake_timeline):
            session_routes._trace_timeline(handler, {}, None)
        self.assertEqual(captured["in_flight_attempts"], 3)
        with mock.patch.object(session_routes, "scan_task_turns_strict",
                               side_effect=OSError("unreadable")):
            self.assertEqual(session_routes._count_turn_states(self.root), (0, 0))
        with mock.patch.object(session_routes, "scan_task_turns_strict",
                               side_effect=ValueError("bad")):
            self.assertEqual(session_routes._count_turn_states(self.root), (0, 0))

    def test_scheduler_app_keeps_corrupt_and_mismatched_lease_unknown(self):
        handler = _FakeHandler(self.root, self.cfg, project_id="proj-live")
        lease_path = lease_state_path(resolve_turn_store_dir(self.root))
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(
            app["lease"], {"state": "disabled", "enabled": False})
        lease_path.parent.mkdir(parents=True, exist_ok=True)
        lease_path.write_text("{not-json", encoding="utf-8")
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["lease"]["state"], "unknown")
        self.assertTrue(app["lease"]["enabled"])
        _write_json(lease_path, _lease_payload(project_id="other-project"))
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["lease"]["state"], "unknown")
        self.assertTrue(app["lease"]["enabled"])

    def test_scheduler_app_marks_v1_lease_missing_instance_id_unknown(self):
        handler = _FakeHandler(self.root, self.cfg, project_id="proj-live")
        lease_path = lease_state_path(resolve_turn_store_dir(self.root))
        payload = _lease_payload(project_id="proj-live")
        del payload["instance_id"]
        _write_json(lease_path, payload)
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["lease"]["state"], "unknown")
        self.assertTrue(app["lease"]["enabled"])

    def test_scheduler_app_returns_project_id_and_atomic_project_sha256(self):
        expected_sha = hashlib.sha256(
            self.project_config.read_bytes()).hexdigest()
        handler = _FakeHandler(self.root, self.cfg, project_id="proj-route")
        handler.server.coop_state["enable_device_pairing"] = True
        for role in ("owner", "operator"):
            with self.subTest(role=role):
                with mock.patch.object(
                        session_routes, "resolve_actor",
                        return_value={"actor_id": "device-1", "role": role}):
                    app = session_routes._scheduler_app(handler, None)
                self.assertEqual(app["project_id"], "proj-route")
                self.assertEqual(app["project_sha256"], expected_sha)
        with mock.patch.object(
                session_routes, "resolve_actor",
                return_value={"actor_id": "device-1", "role": "viewer"}):
            app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["project_id"], "proj-route")
        self.assertIsNone(app["project_sha256"])

    def test_scheduler_app_preserves_disk_turn_counts_without_hub(self):
        handler = _FakeHandler(self.root, self.cfg, project_id="proj-live")
        state = handler.server.coop_state
        self.assertNotIn("scheduler_hub", state)
        self.assertNotIn("task_bridge", state)
        app = session_routes._scheduler_app(handler, None)
        self.assertEqual(app["scheduler_hub"], {
            "running": False,
            "project_mode": "unknown",
            "active_turn_id": None,
            "queued_turns": 2,
            "in_flight_attempts": 3,
        })

    def test_plugins_preserve_none_project_sha_and_trace_context_normalizes(self):
        empty_root = Path(self._tmp.name) / "no-project-config"
        empty_root.mkdir()
        handler = _FakeHandler(empty_root, {
            "global_config_path": self.global_path,
            "project_config_path": empty_root / "coordination" / "project-config.json",
        })
        payload = session_routes._plugins(handler, None)
        self.assertIsNone(payload["project_sha256"])
        self.assertTrue(all(row["version"] is None and row["etag"] is None
                            for row in payload["plugins"]))
        self.assertEqual(payload["project_enabled_plugins"], [])
        seen = []

        def collector(context):
            seen.append(context.get("in_flight_attempts"))
            return {"tracks": [], "spans": [], "flows": [], "markers": []}

        registry = TraceLaneRegistry()
        registry.register("test.context", collector)
        build_trace_timeline(empty_root, project_id="p", registry=registry,
                             in_flight_attempts=4)
        build_trace_timeline(empty_root, project_id="p", registry=registry,
                             in_flight_attempts=-3)
        build_trace_timeline(empty_root, project_id="p", registry=registry,
                             in_flight_attempts=True)
        self.assertEqual(seen, [4, 0, 0])


class RemoteSshPinnedIpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.allowed = self.base / "allowed"
        self.parent = self.allowed / "clones"
        self.parent.mkdir(parents=True)

    def _expected_ssh(self, canonical_ip: str, host: str) -> str:
        return (
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ProxyCommand=none -o "
            + shlex.quote(f"HostName={canonical_ip}") + " -o "
            + shlex.quote(f"HostKeyAlias={host}"))

    def _runner(self):
        def runner(command, **kwargs):
            dest = Path(command[-1])
            dest.mkdir(parents=True)
            subprocess.run(
                ["git", "-C", str(dest), "init"],
                check=True, capture_output=True, text=True, timeout=30)
            return subprocess.CompletedProcess(command, 0, "", "")
        return runner

    def test_ssh_ipv4_ipv6_and_scp_pin_public_ip_with_quoted_env(self):
        cases = (
            ("ssh://git@github.com/org/repo.git", "93.184.216.34",
             "93.184.216.34", "repo-ssh4"),
            ("git@github.com:org/repo6.git",
             "2606:2800:0220:0001:0248:1893:25C8:1946",
             str(ipaddress.ip_address(
                 "2606:2800:0220:0001:0248:1893:25C8:1946")),
             "repo-ssh6"),
        )
        for url, raw_ip, canonical, dest_name in cases:
            with self.subTest(url=url):
                captured = {}

                def runner(command, **kwargs):
                    captured["command"] = command
                    captured["env"] = kwargs["env"]
                    return self._runner()(command, **kwargs)

                result = import_remote_project(
                    url, dest_name=dest_name, dest_parent=self.parent,
                    allowed_import_roots=[self.allowed],
                    allowed_remote_hosts=["github.com"],
                    dns_resolver=lambda host, port, **kw: [(raw_ip,)],
                    runner=runner)
                self.assertEqual(result["pinned_ip"], canonical)
                expected = self._expected_ssh(canonical, "github.com")
                self.assertEqual(
                    captured["env"]["GIT_SSH_COMMAND"], expected)
                self.assertIn("StrictHostKeyChecking=yes", expected)
                self.assertIn("ProxyCommand=none", expected)

    def test_invalid_pinned_ips_and_hosts_fail_closed(self):
        public = "93.184.216.34"
        env = _git_clone_env("ssh", pinned_ip=public, host="github.com")
        self.assertEqual(env["GIT_SSH_COMMAND"],
                         self._expected_ssh(public, "github.com"))
        for bad_ip in (
                None, "", "127.0.0.1", "10.0.0.1", "169.254.1.1",
                "224.0.0.1", "::1", "fe80::1", "fe80::1%eth0",
                "2606:2800:220:1:248:1893:25c8:1946%eth0",
                "93.184.216.34;id", "93.184.216.34 x", "no-such-ip",
                "::ffff:127.0.0.1"):
            with self.subTest(pinned_ip=bad_ip):
                with self.assertRaises(ExternalOnboardingError) as caught:
                    _git_clone_env("ssh", pinned_ip=bad_ip, host="github.com")
                self.assertEqual(caught.exception.code,
                                 "remote_dns_rebinding_blocked")
        for bad_host in (
                None, "", "-evil.com", "evil.com;id", "evil com",
                "evil.com\nx", "evil_underscore.com", "a" * 254):
            with self.subTest(host=bad_host):
                with self.assertRaises(ExternalOnboardingError) as caught:
                    _git_clone_env("ssh", pinned_ip=public, host=bad_host)
                self.assertEqual(caught.exception.code, "url_invalid")
        good_single = _git_clone_env("ssh", pinned_ip=public, host="a")
        self.assertEqual(good_single["GIT_SSH_COMMAND"],
                         self._expected_ssh(public, "a"))
        for bad_url in (
                "ssh://git@-evil.example/org/repo.git",
                "ssh://git@evil.example;id/org/repo.git",
                "git@-evil.example:org/repo.git"):
            with self.subTest(url=bad_url):
                with self.assertRaises(ExternalOnboardingError) as caught:
                    import_remote_project(
                        bad_url, dest_parent=self.parent,
                        allowed_import_roots=[self.allowed],
                        allowed_remote_hosts=[
                            "-evil.example", "evil.example;id"],
                        dns_resolver=lambda *a, **k: [("93.184.216.34",)])
                self.assertEqual(caught.exception.code, "url_invalid")

    def test_windows_reserved_destination_names_rejected(self):
        base = dict(
            dest_parent=self.parent, allowed_import_roots=[self.allowed],
            allowed_remote_hosts=["github.com"],
            dns_resolver=lambda *a, **k: [("93.184.216.34",)])
        for bad_name in (
                "CON", "con.txt", "nul.git", "Prn", "AUX",
                "COM1", "com9.log", "LPT1", "lpt9.tar.gz"):
            with self.subTest(dest_name=bad_name):
                with self.assertRaises(ExternalOnboardingError) as caught:
                    import_remote_project(
                        "https://github.com/org/repo.git",
                        dest_name=bad_name, **base)
                self.assertEqual(caught.exception.code, "invalid_dest_name")
        self.assertEqual(
            _derive_dest_name({"path": "org/console"}, None), "console")
        self.assertEqual(
            _derive_dest_name({"path": "org/com10"}, None), "com10")


class ListSessionsLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()

    def test_session_limit_truncates_and_falls_back_safely(self):
        handler = _FakeHandler(self.root, {})
        cases = (
            ("9999", 500), ("501", 500), ("500", 500), ("12", 12),
            ("0", 50), ("-7", 50), ("abc", 50), ("2.5", 50),
            (None, 50),
        )
        for raw_limit, expected in cases:
            with self.subTest(limit=raw_limit):
                query = {} if raw_limit is None else {"limit": raw_limit}
                with mock.patch.object(
                        session_routes, "list_project_sessions",
                        return_value={"sessions": []}) as listed:
                    result = session_routes._list_sessions(handler, query, None)
                self.assertEqual(result, {"sessions": []})
                self.assertEqual(listed.call_args.kwargs["limit"], expected)
        with mock.patch.object(
                session_routes, "list_project_sessions",
                return_value={"sessions": []}) as listed:
            session_routes._list_sessions(handler, {}, None)
        self.assertEqual(listed.call_args.kwargs["limit"], 50)


if __name__ == "__main__":
    unittest.main()
