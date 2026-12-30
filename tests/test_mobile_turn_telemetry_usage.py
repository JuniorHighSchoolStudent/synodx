"""Mobile turn attempt telemetry, cost aggregation, quota and isolation tests."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.routing.cost_quota_policy import PRICING_CATALOG_SCHEMA, PUBLIC_PRIOR_SCHEMA
from synodx.storage.analytics.dispatch_analytics import build_execution_cost_report, load_dispatch_telemetry, read_dispatch_telemetry_records, record_dispatch_telemetry, summarize_dispatch_analytics
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.policy.routing.cost_quota_policy import resolve_effective_record_cost
from synodx.orchestration.mobile.mobile_task_bridge_attempts import _aggregate_cost_estimate, _aggregate_token_usage, _attempt_cost_estimate, _attempt_policy_snapshot, _attempt_pricing_context, _attempt_summary, _quota_unit_delta, _record_attempt_quota, begin_turn_attempt, build_begin_fields, record_attempt_telemetry_and_usage
from synodx.telemetry.trace.trace_lane_registry import _mobile_attempt_spans, build_trace_timeline, query_trace_tasks
from synodx.policy.trace.trace_timeline_contract import normalize_trace_span, summarize_task_usage_and_cost
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, update_task_turn
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.runtime.discovery.runtime_usage_extractor import USAGE_SCHEMA, extract_runtime_token_usage
from synodx.telemetry.trace.session_lifecycle_projector import get_project_session_detail
from synodx.storage.ledgers.store_session_thread_ledger import SESSION_LEDGER_SCHEMA, save_session_ledger


def setUpModule():
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule():
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)


def _project_config(root: Path, extra: dict | None = None) -> Path:
    from tests._owner_auth_helper import write_active_test_config
    path = root / "coordination" / "project-config.json"
    payload = {
        "schema": "project-coop-config/1", "project_id": "proj-test",
        "enforce_pool_gates": False, "default_pool_enabled": True,
    }
    payload.update(extra or {})
    if payload.get("mode") == "observe":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path
    return write_active_test_config(root, payload, config_path=path,
                                    project_id=str(payload.get("project_id") or "proj-test"))


def _executors(path: Path, pools) -> Path:
    rows = [{
        "pool": pool, "modes": ["ask", "work"], "argv_template": ["run"],
        "skip_which_check": True, **({"model_id": model} if model else {}),
    } for pool, model in pools]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _usage_stdout(input_tokens: int = 100, output_tokens: int = 50) -> str:
    return json.dumps({"input_tokens": input_tokens, "output_tokens": output_tokens})


def _outcome(ok: bool = True, **extra) -> dict:
    base = {
        "process_spawned": True, "ok": ok, "cancelled": False,
        "qualified_stop_proven": True, "reply_text": "done" if ok else "",
        "exit_code": 0 if ok else 1, "error_code": None,
        "stdout": "", "stderr": "", "stderr_excerpt": "", "duration_ms": 12,
    }
    base.update(extra)
    return base


def _pool_policy(unit: str = "requests", account: str = "acct-1") -> dict:
    return {
        "period_limit": 100.0, "period_unit": unit,
        "reserve_flagship_threshold": 0.1, "account_id": account,
    }


def _write_quota_policy(root: Path, *, pools: dict | None = None,
                        table: dict | None = None) -> None:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "cost-quota-policy/1",
        "model_pricing_table": table or {},
        "pool_quota_policies": pools or {},
    }
    (runtime / "cost-quota-policy.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_policy_file(path: Path, *, pools: dict, table: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "cost-quota-policy/1",
        "model_pricing_table": table or {},
        "pool_quota_policies": pools or {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_global_config(path: Path, *, credit: float, prior_name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "user-global-config/1",
        "model_credit_multipliers": {"model-a": credit},
        "public_prior_path": prior_name,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_prior_file(root: Path, name: str, *, price: float) -> None:
    payload = {
        "schema": PUBLIC_PRIOR_SCHEMA,
        "prior_version": "v1",
        "published_at": "2026-12-23T00:00:00Z",
        "source_url": "https://example.com/prior",
        "entries": {"model-a": {"pricing": {
            "input_per_1m_usd": price, "output_per_1m_usd": price}}},
    }
    (root / name).write_text(json.dumps(payload), encoding="utf-8")


def _catalog_entries(multiplier: float = 1.0) -> dict:
    return {"pool-a:model-a": {
        "input_per_1m_usd": 1.0 * multiplier,
        "output_per_1m_usd": 2.0 * multiplier,
    }}


def _write_catalog(root: Path, entries: dict | None = None, *,
                   version: str = "v1") -> Path:
    runtime = resolve_project_runtime_dir(root)
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / "pricing-catalog.json"
    if entries is None:
        path.write_text("{corrupt", encoding="utf-8")
    else:
        payload = {
            "schema": PRICING_CATALOG_SCHEMA,
            "catalog_version": version,
            "entries": entries,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _reported_usage(**overrides) -> dict:
    payload = {
        "schema": USAGE_SCHEMA,
        "usage_source": "runtime_reported",
        "input_tokens": 100,
        "cached_input_tokens": 40,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 140,
        "input_includes_cached": False,
        "input_includes_cached_known": True,
        "output_includes_reasoning": False,
        "output_includes_reasoning_known": True,
    }
    payload.update(overrides)
    return payload


def _attempt_usage_entry(token_usage: dict,
                         cost_estimate: dict | None = None) -> dict:
    return {
        "process_spawned": True,
        "token_usage": token_usage,
        "cost_estimate": cost_estimate or {},
    }


def _cost_entry(source: str, cost: float | None) -> dict:
    return {"cost_estimate": {
        "schema": "cost-estimate/1",
        "usage_source": "runtime_reported",
        "cost_source": source,
        "cost_usd": cost,
    }}


class MobileTurnTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        _project_config(self.root)
        self.exec_path = self.root / "executors.json"
        _executors(self.exec_path, [("pool-a", "model-a"), ("pool-b", "model-b")])

    def _bridge(self, executor_fn, **kwargs) -> MobileTaskBridge:
        return MobileTaskBridge(
            self.root, state_dir=self.state, executors_path=self.exec_path,
            executor_fn=executor_fn,
            global_config_path=self.root / "missing-global.json", **kwargs)

    def _run(self, executor_fn, **bridge_kwargs):
        bridge = self._bridge(executor_fn, **bridge_kwargs)
        turn = create_task_turn(self.root, prompt="task", state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        return bridge, get_task_turn(self.root, turn["turn_id"], state_dir=self.state)

    def test_turn_persist_read_and_restart_increment_attempt_count(self):
        def fake(spec, prompt, root, **kwargs):
            return _outcome(stdout=_usage_stdout())

        _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual((saved["attempt_count"], saved["attempt_index"]), (1, 1))
        self.assertIsInstance(saved["attempt_started_at"], int)
        self.assertEqual(len(saved["attempt_telemetry"]), 1)
        self.assertEqual(saved["token_usage"]["usage_source"], "runtime_reported")
        self.assertEqual(saved["token_usage"]["input_tokens"], 100)
        reread = get_task_turn(self.root, saved["turn_id"], state_dir=self.state)
        self.assertEqual((reread["attempt_count"], reread["attempt_index"]), (1, 1))
        turn = create_task_turn(self.root, prompt="again", state_dir=self.state)
        chosen = {"pool": "pool-a", "model_id": "model-a"}
        first_bridge, second_bridge = self._bridge(fake), self._bridge(fake)
        self.assertEqual(
            begin_turn_attempt(first_bridge, turn["turn_id"], chosen, fresh=True), "ok")
        first = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual((first["attempt_count"], first["attempt_index"]), (1, 1))
        self.assertEqual(
            begin_turn_attempt(second_bridge, turn["turn_id"], chosen, fresh=True), "ok")
        second = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual((second["attempt_count"], second["attempt_index"]), (2, 2))
        self.assertNotEqual(first["attempt_id"], second["attempt_id"])

    def test_failover_records_each_attempt_and_aggregates_usage(self):
        calls = []

        def fake(spec, prompt, root, **kwargs):
            calls.append(spec["pool"])
            if spec["pool"] == "pool-a":
                return _outcome(
                    ok=False, exit_code=1, error_code="executor_timeout",
                    stdout=_usage_stdout(10, 5))
            return _outcome(stdout=_usage_stdout(100, 50))

        bridge = self._bridge(fake)
        turn = create_task_turn(self.root, prompt="failover", state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        saved = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual(calls, ["pool-a", "pool-b"])
        self.assertEqual(saved["status"], "completed")
        self.assertEqual((saved["attempt_count"], saved["attempt_index"]), (2, 2))
        self.assertEqual(
            [item["attempt_index"] for item in saved["attempt_telemetry"]], [1, 2])
        self.assertEqual(saved["token_usage"]["input_tokens"], 110)
        self.assertEqual(saved["token_usage"]["output_tokens"], 55)
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual([item["attempt_index"] for item in records], [1, 2])
        self.assertTrue(all(item["source_kind"] == "mobile_turn" for item in records))
        self.assertEqual({item["pool"] for item in records}, {"pool-a", "pool-b"})
        self.assertEqual(records[0]["dispatch_id"], f"turn:{turn['turn_id']}")
        self.assertEqual(records[0]["turn_id"], turn["turn_id"])

    def test_capacity_requeue_then_restart_increments_attempt_index(self):
        allow_b = {"value": False}

        def acquire(pool):
            if pool == "pool-a":
                return True
            return allow_b["value"]

        def fake(spec, prompt, root, **kwargs):
            if spec["pool"] == "pool-a":
                return _outcome(ok=False, exit_code=1, error_code="executor_timeout")
            return _outcome(stdout=_usage_stdout())

        bridge = self._bridge(fake, pool_acquirer=acquire, pool_releaser=lambda _pool: None)
        turn = create_task_turn(self.root, prompt="capacity", state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        first = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["error_code"], "pool_capacity_waiting")
        self.assertEqual((first["attempt_count"], first["attempt_index"]), (1, 1))
        allow_b["value"] = True
        restarted = self._bridge(
            fake, pool_acquirer=acquire, pool_releaser=lambda _pool: None)
        self.assertTrue(restarted.run_next_turn_once())
        saved = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual((saved["attempt_count"], saved["attempt_index"]), (2, 2))
        self.assertEqual(
            [item["attempt_index"] for item in saved["attempt_telemetry"]], [1, 2])
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual([item["attempt_index"] for item in records], [1, 2])

    def test_stop_proof_isolation_still_collects_before_exit(self):
        _write_quota_policy(self.root, pools={"pool-a": _pool_policy()})

        def fake(spec, prompt, root, **kwargs):
            return _outcome(ok=False, exit_code=1, error_code="executor_exit",
                            qualified_stop_proven=False, stdout=_usage_stdout())

        _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["error_code"], "stop_unproven_isolated")
        self.assertTrue(saved.get("isolation_triggered"))
        self.assertEqual(len(saved["attempt_telemetry"]), 1)
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["ok"])
        ledger = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        self.assertTrue(ledger.is_file())

    def test_cancelled_outcome_records_cancelled_telemetry(self):
        def fake(spec, prompt, root, **kwargs):
            return _outcome(
                ok=False, cancelled=True, exit_code=-1,
                error_code="cancelled_by_user", stdout=_usage_stdout(5, 2))

        _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "cancelled")
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["semantic_state"], "cancelled")
        self.assertFalse(records[0]["ok"])
        self.assertEqual(saved["token_usage"]["input_tokens"], 5)

    def test_process_spawned_false_skips_dispatch_telemetry_and_quota(self):
        _write_quota_policy(self.root, pools={"pool-a": _pool_policy()})

        def fake(spec, prompt, root, **kwargs):
            raise OSError("spawn failed")

        _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "failed")
        self.assertFalse(saved["attempt_telemetry"][0]["process_spawned"])
        snapshot = read_dispatch_telemetry_records(self.root, state_dir=self.state)
        self.assertEqual(snapshot["records"], [])
        ledger = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        self.assertFalse(ledger.exists())
        self.assertEqual(saved["token_usage"]["usage_source"], "unknown")
        self.assertIsNone(saved["token_usage"]["input_tokens"])
        self.assertIsNone(saved["cost_estimate"]["cost_usd"])
        self.assertEqual(saved["cost_estimate"]["cost_source"], "unknown")

    def test_r2_prespawn_failure_then_success_keeps_cost_coverage_without_partial(self):
        _write_quota_policy(
            self.root,
            pools={"pool-b": _pool_policy("usd", "acct-2")},
            table={"pool-b:model-b": {
                "input_per_1m_usd": 1.0,
                "cached_input_per_1m_usd": 0.0,
                "output_per_1m_usd": 0.0,
            }})

        def fake(spec, prompt, root, **kwargs):
            if spec["pool"] == "pool-a":
                raise OSError("spawn failed before child process")
            return _outcome(stdout=json.dumps({
                "input_tokens": 100,
                "cached_input_tokens": 40,
                "output_tokens": 0,
                "input_includes_cached": False,
                "input_includes_cached_known": True,
            }))

        _bridge, saved = self._run(fake)
        attempts = saved["attempt_telemetry"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual([item["attempt_index"] for item in attempts], [1, 2])
        self.assertIs(attempts[0]["process_spawned"], False)
        self.assertEqual(attempts[0]["token_usage"]["usage_source"], "unknown")
        self.assertIs(attempts[1]["process_spawned"], True)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["token_usage"]["total_tokens"], 140)
        self.assertEqual(saved["token_usage"]["input_tokens"], 100)
        self.assertEqual(saved["token_usage"]["cached_input_tokens"], 40)
        self.assertEqual(saved["cost_estimate"]["cost_source"], "pricing_table")
        self.assertEqual(saved["cost_estimate"]["cost_usd"], 0.0001)

    def test_unknown_model_and_missing_pricing_stay_unknown(self):
        _write_quota_policy(self.root, pools={"pool-a": _pool_policy("credits")})
        turn = create_task_turn(self.root, prompt="unknown", state_dir=self.state)
        bridge = self._bridge(lambda *args, **kwargs: _outcome())
        meta = {
            "attempt_index": 1, "attempt_id": "a1", "attempt_started_at": 1700000000,
            "pool": "pool-a", "model": None, "role": "mobile_turn",
        }
        record_attempt_telemetry_and_usage(
            bridge, turn["turn_id"], {"pool": "pool-a", "model_id": None},
            _outcome(stdout=""), meta)
        saved = get_task_turn(self.root, turn["turn_id"], state_dir=self.state)
        self.assertEqual(saved["attempt_telemetry"][0]["model"], "unknown")
        self.assertEqual(saved["token_usage"]["usage_source"], "unknown")
        self.assertIsNone(saved["token_usage"]["input_tokens"])
        self.assertEqual(saved["cost_estimate"]["cost_source"], "unknown")
        self.assertIsNone(saved["cost_estimate"]["cost_usd"])
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual(records[0]["model"], "unknown")
        self.assertIsNone(records[0]["cost_estimate"]["cost_usd"])
        ledger = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        self.assertFalse(ledger.exists())

    def test_quota_period_key_binds_attempt_started_at(self):
        _write_quota_policy(
            self.root, pools={"pool-a": _pool_policy("requests", "acct-x")})
        turn = create_task_turn(self.root, prompt="period", state_dir=self.state)
        bridge = self._bridge(lambda *args, **kwargs: _outcome())
        started_at = 1704067200
        meta = {
            "attempt_index": 1, "attempt_id": "a1", "attempt_started_at": started_at,
            "pool": "pool-a", "model": "model-a", "role": "mobile_turn",
        }
        record_attempt_telemetry_and_usage(
            bridge, turn["turn_id"], {"pool": "pool-a", "model_id": "model-a"},
            _outcome(stdout=_usage_stdout()), meta)
        ledger_path = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        bucket = ledger["buckets"]["pool-a"]["acct-x"]
        expected = time.strftime("%Y-%m", time.gmtime(started_at))
        self.assertEqual(set(bucket), {expected})
        self.assertEqual(bucket[expected]["consumed"], 1.0)

    def test_attempt_policy_snapshot_frozen_before_execution(self):
        one_dollar = {"input_per_1m_usd": 1.0, "output_per_1m_usd": 1.0}
        ten_dollars = {"input_per_1m_usd": 10.0, "output_per_1m_usd": 10.0}
        _write_quota_policy(
            self.root,
            pools={"pool-a": _pool_policy("usd", "acct-A"),
                   "pool-b": _pool_policy("usd", "acct-A")},
            table={"model-a": one_dollar, "model-b": one_dollar})
        switched = {"done": False}

        def fake(spec, prompt, root, **kwargs):
            if spec["pool"] == "pool-a":
                if not switched["done"]:
                    _write_quota_policy(
                        self.root,
                        pools={"pool-a": _pool_policy("usd", "acct-B"),
                               "pool-b": _pool_policy("usd", "acct-B")},
                        table={"model-a": ten_dollars, "model-b": ten_dollars})
                    switched["done"] = True
                return _outcome(ok=False, exit_code=1, error_code="executor_timeout",
                                stdout=_usage_stdout(1000, 500))
            return _outcome(stdout=_usage_stdout(1000, 500))

        _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "completed")
        first_cost, second_cost = 0.0015, 0.015
        attempts = saved["attempt_telemetry"]
        self.assertEqual([item["pool"] for item in attempts], ["pool-a", "pool-b"])
        self.assertEqual(attempts[0]["cost_estimate"]["cost_usd"], first_cost)
        self.assertEqual(attempts[1]["cost_estimate"]["cost_usd"], second_cost)
        self.assertEqual(saved["cost_estimate"]["cost_usd"], first_cost + second_cost)
        records = read_dispatch_telemetry_records(
            self.root, state_dir=self.state)["records"]
        self.assertEqual([item["pool"] for item in records], ["pool-a", "pool-b"])
        self.assertEqual(records[0]["cost_estimate"]["cost_usd"], first_cost)
        self.assertEqual(records[1]["cost_estimate"]["cost_usd"], second_cost)
        ledger_path = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        buckets = ledger["buckets"]
        self.assertEqual(set(buckets["pool-a"]), {"acct-A"})
        self.assertEqual(set(buckets["pool-b"]), {"acct-B"})
        consumed_a = sum(row["consumed"] for row in buckets["pool-a"]["acct-A"].values())
        consumed_b = sum(row["consumed"] for row in buckets["pool-b"]["acct-B"].values())
        self.assertEqual(consumed_a, first_cost)
        self.assertEqual(consumed_b, second_cost)

    def test_quota_and_jsonl_lock_errors_are_fail_safe(self):
        _write_quota_policy(self.root, pools={"pool-a": _pool_policy()})

        def fake(spec, prompt, root, **kwargs):
            return _outcome(stdout=_usage_stdout())

        with mock.patch(
            "synodx.storage.ledgers.store_cost_quota_ledger.locked_file",
            side_effect=OSError("quota lock failed"),
        ), mock.patch(
            "synodx.storage.analytics.dispatch_analytics.locked_file",
            side_effect=OSError("telemetry lock failed"),
        ):
            _bridge, saved = self._run(fake)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(len(saved["attempt_telemetry"]), 1)
        self.assertEqual(saved["token_usage"]["input_tokens"], 100)
        self.assertIsNone(saved["cost_estimate"]["cost_usd"])


class DispatchTelemetryFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _project_config(self.root)

    def _record(self, **extra):
        payload = {
            "pool": "pool-a", "model": "model-a", "role": "mobile_turn",
            "ok": True, "now_ts": 100,
        }
        payload.update(extra)
        return record_dispatch_telemetry(self.root, **payload)

    def test_jsonl_idempotent_dedup_and_source_kind_validation(self):
        kwargs = {
            "dispatch_id": "turn:t1", "attempt_index": 1,
            "source_kind": "mobile_turn", "turn_id": "t1",
        }
        first = self._record(**kwargs)
        self.assertNotIn("deduplicated", first)
        second = self._record(**kwargs, ok=False)
        self.assertTrue(second["deduplicated"])
        self.assertTrue(second["ok"])
        self.assertEqual((second["dispatch_id"], second["turn_id"]), ("turn:t1", "t1"))
        legacy = self._record(dispatch_id="d1", attempt_index=1, now_ts=101)
        self.assertNotIn("deduplicated", legacy)
        legacy_dup = self._record(dispatch_id="d1", attempt_index=1, ok=False, now_ts=102)
        self.assertTrue(legacy_dup["deduplicated"])
        self.assertTrue(legacy_dup["ok"])
        mobile_same = self._record(
            dispatch_id="d1", attempt_index=1, source_kind="mobile_turn", now_ts=103)
        self.assertNotIn("deduplicated", mobile_same)
        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual((len(records), corrupt), (3, 0))
        with self.assertRaises(ValueError):
            self._record(source_kind="bogus")
        with self.assertRaises(ValueError):
            load_dispatch_telemetry(self.root, source_kind="bogus")
        cli, _ = load_dispatch_telemetry(self.root, source_kind="cli_dispatch")
        self.assertEqual([item["dispatch_id"] for item in cli], ["d1"])
        mobile, _ = load_dispatch_telemetry(self.root, source_kind="mobile_turn")
        self.assertEqual(len(mobile), 2)

    def test_filters_summary_and_cost_report_source_kind(self):
        self._record(slice_id="s1", now_ts=100)
        self._record(slice_id="s1", source_kind="mobile_turn", now_ts=200)
        self._record(slice_id="s2", source_kind="mobile_turn", now_ts=300)
        self._record(slice_id="s1", now_ts=250)
        loaded, _ = load_dispatch_telemetry(self.root, slice_id="s1")
        self.assertEqual(len(loaded), 3)
        mobile, _ = load_dispatch_telemetry(
            self.root, slice_id="s1", source_kind="mobile_turn")
        self.assertEqual(len(mobile), 1)
        since, _ = load_dispatch_telemetry(
            self.root, window_days=1, now_ts=10_000, since_ts=200)
        self.assertEqual(sorted(item["ts"] for item in since), [200, 250, 300])
        summary = summarize_dispatch_analytics(
            self.root, source_kind="mobile_turn", slice_id="s1", since_ts=150)
        self.assertEqual(summary["source_kind"], "mobile_turn")
        self.assertEqual(summary["overall"]["attempts"], 1)
        self.assertEqual((summary["slice_id"], summary["since_ts"]), ("s1", 150))
        report = build_execution_cost_report(
            self.root, since_ts=0, source_kind="mobile_turn", now_ts=10_000,
            global_config_path=self.root / "missing-global.json",
            project_config_path=self.root / "coordination" / "project-config.json")
        self.assertEqual(report["source_kind"], "mobile_turn")
        self.assertEqual(report["record_count"], 2)
        with self.assertRaises(ValueError):
            build_execution_cost_report(
                self.root, source_kind="bogus",
                global_config_path=self.root / "missing-global.json",
                project_config_path=self.root / "coordination" / "project-config.json")


class CostReportAndTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _project_config(self.root)
        self.global_path = self.root / "missing-global.json"
        self.project_path = self.root / "coordination" / "project-config.json"

    def test_cost_report_public_prior_status_not_configured_and_load_error(self):
        report = build_execution_cost_report(
            self.root, now_ts=1000, global_config_path=self.global_path,
            project_config_path=self.project_path)
        config = report["config"]
        self.assertEqual(config["public_prior_status"], "not_configured")
        self.assertIsNone(config["public_prior_error"])
        self.assertFalse(config["public_prior_loaded"])
        (self.root / "broken-prior.json").write_text("{not json", encoding="utf-8")
        _project_config(self.root, {"public_prior_path": "broken-prior.json"})
        # Default is fail-closed: a configured-but-broken prior propagates.
        from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError
        from synodx.policy.config.layered_config_manager import LayeredConfigError
        with self.assertRaises((CostQuotaPolicyError, LayeredConfigError)):
            build_execution_cost_report(
                self.root, now_ts=1000, global_config_path=self.global_path,
                project_config_path=self.project_path)
        # Degraded callers opt into safe downgrade and keep full cost stats.
        broken = build_execution_cost_report(
            self.root, now_ts=1000, global_config_path=self.global_path,
            project_config_path=self.project_path, strict_public_prior=False)
        self.assertEqual(broken["config"]["public_prior_status"], "load_error")
        self.assertTrue(broken["config"]["public_prior_error"])
        self.assertFalse(broken["config"]["public_prior_loaded"])
        self.assertIn("cost_summary", broken)
        self.assertIn("strata", broken)
        self.assertIn("by_seat", broken)
        self.assertIn("record_count", broken)

    def test_trace_mobile_turn_single_span_skips_dispatch_duplicate(self):
        create_task_turn(
            self.root, prompt="trace", turn_id="trn-trace", now_ts=10,
            extra_fields={"project_id": "proj-test"})
        record_dispatch_telemetry(
            self.root, pool="pool-a", model="model-a", role="mobile_turn", ok=True,
            dispatch_id="turn:trn-trace", turn_id="trn-trace", attempt_index=1,
            source_kind="mobile_turn", project_id="proj-test", now_ts=20)
        topology = {
            "schema": "project-swimlane-topology/1", "project_id": "proj-test",
            "topology_source": "test", "nodes": [], "edges": [],
        }
        timeline = build_trace_timeline(
            self.root, project_id="proj-test", topology=topology)
        mobile = [
            span for span in timeline["spans"] if span["source_kind"] == "mobile_turn"]
        dispatch = [
            span for span in timeline["spans"] if span["source_kind"] == "cli_dispatch"]
        self.assertEqual(len(mobile), 1)
        self.assertEqual(mobile[0]["source_record_id"], "trn-trace")
        self.assertEqual(dispatch, [])

    def test_same_project_dual_session_telemetry_isolation(self):
        ledger_path = self.root / ".synodx" / "session-ledger.json"
        sessions = {
            sid: {
                "session_id": sid, "project_id": "p1", "pool": "pool-a",
                "model": "model-a", "permission_set": "readonly", "revision": "r1",
                "registered_at": 10,
            }
            for sid in ("s-a", "s-b", "s-c")
        }
        save_session_ledger(ledger_path, {
            "schema": SESSION_LEDGER_SCHEMA, "sessions": sessions,
            "links": [], "messages": [], "intents": [], "policy": None,
        })
        create_task_turn(
            self.root, prompt="a", turn_id="turn-a", now_ts=10,
            extra_fields={"session_id": "s-a", "project_id": "p1"})
        create_task_turn(
            self.root, prompt="b", turn_id="turn-b", now_ts=11,
            extra_fields={"session_id": "s-b", "project_id": "p1"})
        create_task_turn(
            self.root, prompt="c", turn_id="turn-c", now_ts=12,
            extra_fields={"session_id": "s-c", "project_id": "p1"})
        for turn_id in ("turn-a", "turn-b"):
            record_dispatch_telemetry(
                self.root, pool="pool-a", model="model-a", role="mobile_turn",
                ok=True, dispatch_id=f"turn:{turn_id}", turn_id=turn_id,
                attempt_index=1, source_kind="mobile_turn", project_id="p1",
                now_ts=20)

        def detail(session_id):
            return get_project_session_detail(
                self.root, project_id="p1", session_id=session_id,
                session_ledger_path=ledger_path, actor_role="operator",
                actor_id="alice")

        self.assertEqual(detail("s-a")["telemetry_summary"]["total"], 1)
        self.assertEqual(detail("s-b")["telemetry_summary"]["total"], 1)
        self.assertEqual(detail("s-c")["telemetry_summary"]["total"], 0)


class MobilePolicyIsolationAndCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        _project_config(self.root)
        self.exec_path = self.root / "executors.json"
        _executors(self.exec_path, [("pool-a", "model-a")])

    def _bridge(self, executor_fn, *, global_config_path=None) -> MobileTaskBridge:
        return MobileTaskBridge(
            self.root, state_dir=self.state, executors_path=self.exec_path,
            executor_fn=executor_fn,
            global_config_path=(global_config_path if global_config_path is not None
                                else self.root / "missing-global.json"))

    def _run(self, executor_fn):
        bridge = self._bridge(executor_fn)
        turn = create_task_turn(self.root, prompt="task", state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        return bridge, get_task_turn(
            self.root, turn["turn_id"], state_dir=self.state)

    def _ledger(self) -> dict:
        path = resolve_project_runtime_dir(self.root) / "cost-quota-ledger.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def test_host_global_sentinels_do_not_leak_into_snapshot_context_or_quota(self):
        host_home = self.root / "host-home"
        host_global = host_home / ".synodx" / "user-config.json"
        host_policy = host_home / ".synodx" / "cost-quota-policy.json"
        isolated_global = self.root / "isolated-global" / "user-config.json"
        isolated_policy = isolated_global.parent / "cost-quota-policy.json"
        _write_prior_file(self.root, "host-prior.json", price=99.0)
        _write_prior_file(self.root, "isolated-prior.json", price=7.0)
        _write_global_config(host_global, credit=99.0, prior_name="host-prior.json")
        _write_global_config(
            isolated_global, credit=3.0, prior_name="isolated-prior.json")
        _write_policy_file(
            host_policy, pools={"pool-a": _pool_policy("usd", "acct-host")},
            table={"pool-a:model-a": {"input_per_1m_usd": 99.0,
                                      "output_per_1m_usd": 99.0}})
        _write_policy_file(
            isolated_policy, pools={"pool-a": _pool_policy("usd", "acct-iso")},
            table=_catalog_entries(1.0))
        bridge = self._bridge(
            lambda *args, **kwargs: _outcome(), global_config_path=isolated_global)
        executor = {"pool": "pool-a", "model_id": "model-a"}
        with mock.patch(
            "synodx.policy.config.layered_config_manager.default_global_config_path",
            return_value=host_global,
        ), mock.patch("pathlib.Path.home", return_value=host_home):
            snapshot = _attempt_policy_snapshot(bridge, executor)
            effective, pricing_table, prior = _attempt_pricing_context(bridge)
            usage = _reported_usage()
            estimate = _attempt_cost_estimate(
                "model-a", "pool-a", usage, snapshot["pricing_snapshot"],
                snapshot["public_prior"], snapshot["allow_prior_fallback"])
            _record_attempt_quota(
                bridge, "turn-host", "pool-a",
                {"attempt_index": 1, "attempt_started_at": 1704067200},
                usage, estimate, 1, None)
        self.assertEqual(snapshot["credit_multiplier"], 3.0)
        self.assertEqual(snapshot["pool_quota_policy"]["account_id"], "acct-iso")
        self.assertEqual(
            snapshot["pricing_snapshot"]["pool-a:model-a"]["input_per_1m_usd"],
            1.0)
        self.assertEqual(
            snapshot["public_prior"]["entries"]["model-a"]["pricing"]
            ["input_per_1m_usd"], 7.0)
        self.assertEqual(effective["model_credit_multipliers"]["model-a"], 3.0)
        self.assertEqual(
            pricing_table["pool-a:model-a"]["input_per_1m_usd"], 1.0)
        self.assertEqual(
            prior["entries"]["model-a"]["pricing"]["input_per_1m_usd"], 7.0)
        self.assertEqual(
            (estimate["cost_source"], estimate["cost_usd"]),
            ("pricing_table", 0.00014))
        ledger = self._ledger()
        period = time.strftime("%Y-%m", time.gmtime(1704067200))
        self.assertEqual(
            ledger["buckets"]["pool-a"]["acct-iso"][period]["consumed"], 0.00014)
        self.assertNotIn("acct-host", ledger["buckets"]["pool-a"])

    def test_local_catalog_snapshot_freezes_digest_and_charges_usd_quota(self):
        _write_quota_policy(
            self.root, pools={"pool-a": _pool_policy("usd", "acct-cat")})
        _write_catalog(self.root, _catalog_entries(1.0), version="v1")
        bridge = self._bridge(lambda *args, **kwargs: _outcome())
        before = _attempt_policy_snapshot(
            bridge, {"pool": "pool-a", "model_id": "model-a"})
        self.assertEqual(before["pricing_catalog_status"], "loaded")
        self.assertTrue(before["allow_prior_fallback"])
        self.assertRegex(before["pricing_catalog_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            before["pricing_snapshot"]["pool-a:model-a"],
            {"input_per_1m_usd": 1.0, "cached_input_per_1m_usd": None,
             "output_per_1m_usd": 2.0, "reasoning_per_1m_usd": None})

        def fake(spec, prompt, root, **kwargs):
            _write_catalog(self.root, _catalog_entries(100.0), version="v2")
            return _outcome(stdout=_usage_stdout(100, 50))

        bridge, saved = self._run(fake)
        saved_snapshot = saved["attempt_policy_snapshot"]
        self.assertEqual(
            saved_snapshot["pricing_catalog_digest"],
            before["pricing_catalog_digest"])
        self.assertTrue(saved_snapshot["allow_prior_fallback"])
        self.assertEqual(saved["cost_estimate"]["cost_source"], "pricing_table")
        self.assertEqual(saved["cost_estimate"]["cost_usd"], 0.0002)
        after = _attempt_policy_snapshot(
            bridge, {"pool": "pool-a", "model_id": "model-a"})
        self.assertNotEqual(
            after["pricing_catalog_digest"], before["pricing_catalog_digest"])
        period = time.strftime("%Y-%m", time.gmtime(saved["attempt_started_at"]))
        ledger = self._ledger()
        self.assertEqual(
            ledger["buckets"]["pool-a"]["acct-cat"][period]["consumed"], 0.0002)

    def test_corrupt_catalog_with_prior_disables_fallback_and_charge(self):
        _write_quota_policy(
            self.root, pools={"pool-a": _pool_policy("usd", "acct-bad")})
        _project_config(self.root, {"public_prior_path": "public-prior.json"})
        _write_prior_file(self.root, "public-prior.json", price=9.0)
        _write_catalog(self.root, None)
        bridge = self._bridge(
            lambda *args, **kwargs: _outcome(stdout=_usage_stdout(100, 50)))
        snapshot = _attempt_policy_snapshot(
            bridge, {"pool": "pool-a", "model_id": "model-a"})
        self.assertEqual(snapshot["pricing_catalog_status"], "load_error")
        self.assertFalse(snapshot["allow_prior_fallback"])
        self.assertIsNone(snapshot["pricing_catalog_digest"])
        self.assertIsNotNone(snapshot["public_prior"])
        effective, pricing_table, prior = _attempt_pricing_context(bridge)
        self.assertIs(effective["allow_prior_fallback"], False)
        self.assertEqual(effective["pricing_catalog_status"], "load_error")
        self.assertEqual(pricing_table, {})
        self.assertIsNotNone(prior)
        usage = extract_runtime_token_usage(_usage_stdout(100, 50))
        for estimate in (
            _attempt_cost_estimate(
                "model-a", "pool-a", usage, snapshot["pricing_snapshot"],
                snapshot["public_prior"], snapshot["allow_prior_fallback"]),
            _attempt_cost_estimate(
                "model-a", "pool-a", usage, pricing_table, prior,
                effective["allow_prior_fallback"]),
        ):
            self.assertEqual(
                (estimate["cost_source"], estimate["cost_usd"]),
                ("unknown", None))
        _bridge, saved = self._run(
            lambda spec, prompt, root, **kwargs: _outcome(
                stdout=_usage_stdout(100, 50)))
        self.assertEqual(saved["cost_estimate"]["cost_source"], "unknown")
        self.assertIsNone(saved["cost_estimate"]["cost_usd"])
        self.assertEqual(self._ledger(), {})


class MobileUsageAggregationTruthTests(unittest.TestCase):
    def test_quota_unit_delta_tokens_known_disjoint_and_unknown(self):
        known = _reported_usage()
        self.assertEqual(
            _quota_unit_delta("tokens", known, {}, None), 140.0)
        unknown = _reported_usage(
            input_includes_cached_known=False, total_tokens=None)
        self.assertIsNone(_quota_unit_delta("tokens", unknown, {}, None))

    def test_aggregate_token_usage_total_and_semantics_truth_table(self):
        unknown = {
            "schema": USAGE_SCHEMA, "usage_source": "unknown",
            "input_tokens": None, "cached_input_tokens": None,
            "output_tokens": None, "reasoning_tokens": None,
            "total_tokens": None,
            "input_includes_cached": False,
            "input_includes_cached_known": False,
            "output_includes_reasoning": False,
            "output_includes_reasoning_known": False,
        }
        mixed_total = _aggregate_token_usage([
            _attempt_usage_entry(_reported_usage()),
            _attempt_usage_entry(unknown),
        ])
        self.assertEqual(mixed_total["usage_source"], "runtime_reported")
        self.assertIsNone(mixed_total["total_tokens"])
        mixed_semantics = _aggregate_token_usage([
            _attempt_usage_entry(_reported_usage()),
            _attempt_usage_entry(
                _reported_usage(input_includes_cached=True)),
        ])
        self.assertFalse(mixed_semantics["input_includes_cached"])
        self.assertFalse(mixed_semantics["input_includes_cached_known"])
        all_disjoint = _aggregate_token_usage([
            _attempt_usage_entry(_reported_usage()),
            _attempt_usage_entry(_reported_usage()),
        ])
        self.assertFalse(all_disjoint["input_includes_cached"])
        self.assertTrue(all_disjoint["input_includes_cached_known"])
        self.assertEqual(all_disjoint["total_tokens"], 280)
        self.assertEqual(all_disjoint["cached_input_tokens"], 80)

    def test_aggregate_cost_estimate_four_states(self):
        free = _aggregate_cost_estimate([
            _cost_entry("free_tier_policy", 0.0),
            _cost_entry("free_tier_policy", 0.0),
        ], "unknown")
        self.assertEqual(
            (free["cost_source"], free["cost_usd"]),
            ("free_tier_policy", 0.0))
        unsplit = _aggregate_cost_estimate([
            _cost_entry("total_tokens_unsplit", None),
            _cost_entry("total_tokens_unsplit", None),
        ], "runtime_reported")
        self.assertEqual(
            (unsplit["cost_source"], unsplit["cost_usd"]),
            ("total_tokens_unsplit", None))
        partial = _aggregate_cost_estimate([
            _cost_entry("pricing_table", 0.25),
            _cost_entry("unknown", None),
        ], "runtime_reported")
        self.assertEqual(
            (partial["cost_source"], partial["cost_usd"]),
            ("partial", 0.25))
        self.assertEqual(partial["usage_source"], "runtime_reported")
        all_unknown = _aggregate_cost_estimate([
            _cost_entry("unknown", None),
            _cost_entry("unknown", None),
        ], "unknown")
        self.assertEqual(
            (all_unknown["cost_source"], all_unknown["cost_usd"]),
            ("unknown", None))

    def test_r2_subsecond_attempt_finished_timestamp_through_trace_span(self):
        meta = {
            "attempt_index": 1, "attempt_id": "a1", "attempt_started_at": 100,
            "pool": "pool-a", "model": "model-a", "role": "mobile_turn",
        }
        outcome = _outcome(duration_ms=750)
        summary = _attempt_summary(outcome, _reported_usage(), {}, meta, 1)
        self.assertEqual(summary["started_ts_ms"], 100_000)
        self.assertEqual(summary["finished_ts_ms"], 100_750)
        payload = {
            "turn_id": "turn-sub", "project_id": "proj-test",
            "attempt_telemetry": [summary],
        }
        spans = _mobile_attempt_spans(
            payload, "turn-sub", 0, "proj-test", None, None)
        self.assertEqual(len(spans), 1)
        raw_span = spans[0]
        self.assertEqual(raw_span["ts_ms"], 100_000)
        self.assertEqual(raw_span["finished_ts_ms"], 100_750)
        normalized = normalize_trace_span(raw_span)
        self.assertEqual(normalized["ts_ms"], 100_000)
        self.assertEqual(normalized["finished_ts_ms"], 100_750)
        self.assertEqual(
            normalized["finished_ts_ms"], normalized["ts_ms"] + 750)

    def test_r2_aggregate_token_usage_derives_total_matching_quota(self):
        usage = _reported_usage(total_tokens=None)
        aggregated = _aggregate_token_usage([_attempt_usage_entry(usage)])
        self.assertEqual(aggregated["total_tokens"], 140)
        self.assertEqual(aggregated["input_tokens"], 100)
        self.assertEqual(aggregated["cached_input_tokens"], 40)
        self.assertEqual(aggregated["output_tokens"], 0)
        self.assertFalse(aggregated["input_includes_cached"])
        self.assertTrue(aggregated["input_includes_cached_known"])
        self.assertEqual(
            _quota_unit_delta("tokens", usage, {}, None), 140.0)

    def test_r2_attempt_cost_estimate_four_state_matches_report(self):
        free_table = {"pool-a:model-free": {
            "input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}}
        unsplit = {
            "schema": USAGE_SCHEMA,
            "usage_source": "runtime_reported",
            "input_tokens": None, "output_tokens": None,
            "total_tokens": 140,
        }
        free = _attempt_cost_estimate(
            "model-free", "pool-a", unsplit, free_table, None, False)
        self.assertEqual(
            (free["cost_source"], free["cost_usd"]),
            ("free_tier_policy", 0.0))
        unpriced = _attempt_cost_estimate(
            "model-free", "pool-a", unsplit, {}, None, False)
        self.assertEqual(
            (unpriced["cost_source"], unpriced["cost_usd"]),
            ("total_tokens_unsplit", None))
        record = {
            "pool": "pool-a", "model": "model-free",
            "token_usage": unsplit, "cost_estimate": unpriced,
        }
        self.assertEqual(
            resolve_effective_record_cost(
                record, pricing_table={}, prior=None, allow_prior_fallback=False),
            unpriced)
        split_unpriced = _attempt_cost_estimate(
            "model-free", "pool-a", _reported_usage(), {}, None, False)
        self.assertEqual(
            (split_unpriced["cost_source"], split_unpriced["cost_usd"]),
            ("unknown", None))
        self.assertEqual(
            resolve_effective_record_cost(
                {"pool": "pool-a", "model": "model-free",
                 "token_usage": _reported_usage(),
                 "cost_estimate": split_unpriced},
                pricing_table={}, prior=None, allow_prior_fallback=False),
            split_unpriced)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _project_config(root)
            record_dispatch_telemetry(
                root, pool="pool-a", model="model-free", role="mobile_turn",
                ok=True, credit_multiplier=0.0, now_ts=100,
                project_id="proj-test", dispatch_id="d-mobile-unpriced",
                token_usage=unsplit, cost_estimate=unpriced)
            report = build_execution_cost_report(
                root, now_ts=100, since_ts=0, project_id="proj-test",
                global_config_path=root / "missing-global.json",
                project_config_path=root / "coordination" / "project-config.json")
        self.assertEqual(
            report["cost_breakdown"]["total_tokens_unsplit_count"], 1)
        self.assertEqual(report["cost_summary"]["cost_source"], "unknown")
        self.assertIsNone(report["cost_summary"]["total_cost_usd"])
        self.assertEqual(
            report["cost_summary"]["tokens"]["total_tokens"], 140)


class Step0BR3MobileTraceRegressionTests(unittest.TestCase):
    """Lock R3 subsecond attempt timing and read-side mobile Trace parity."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _project_config(self.root)
        self.exec_path = _executors(
            self.root / "executors.json",
            [("pool-a", "model-a"), ("pool-b", "model-b")])

    def _bridge(self, executor_fn):
        return MobileTaskBridge(
            self.root, executors_path=self.exec_path, executor_fn=executor_fn,
            global_config_path=self.root / "missing-global.json")

    def _trace_views(self, turn_id):
        timeline = build_trace_timeline(self.root, project_id="proj-test")
        mobile_spans = [span for span in timeline["spans"]
                        if span["source_kind"] == "mobile_turn"]
        root_span_id = f"turn:{turn_id}"
        project_root = next(span for span in mobile_spans
                            if span["span_id"] == root_span_id)
        actor = {"role": "owner", "actor_id": "o"}
        items = query_trace_tasks(
            self.root, project_id="proj-test", actor=actor,
            mode="tasks")["items"]
        self.assertEqual(len(items), 1)
        detail = query_trace_tasks(
            self.root, project_id="proj-test", actor=actor, mode="timeline",
            task_key=items[0]["task_key"],
            run_version=items[0]["run_version"])
        task_root = next(span for span in detail["spans"]
                         if span["span_id"] == root_span_id)
        return (project_root, task_root, detail["task"],
                summarize_task_usage_and_cost(mobile_spans))

    def test_r3_clock_100_625s_through_begin_summary_and_trace_normalization(self):
        with mock.patch("synodx.orchestration.mobile.mobile_task_bridge_attempts.time.time",
                        return_value=100.625):
            fields = build_begin_fields(
                self.root, {"pool": "pool-a", "model_id": "model-a"})
        self.assertEqual(fields["attempt_started_at"], 100)
        self.assertEqual(fields["attempt_started_ts_ms"], 100625)
        summary = _attempt_summary(
            _outcome(duration_ms=750), _reported_usage(), {}, fields, 1)
        self.assertEqual((summary["started_ts_ms"], summary["finished_ts_ms"]),
                         (100625, 101375))
        self.assertEqual(summary["attempt_started_at"], 100.625)
        self.assertEqual(summary["attempt_finished_at"], 101.375)
        payload = {"turn_id": "turn-clock", "project_id": "proj-test",
                   "attempt_telemetry": [summary]}
        spans = _mobile_attempt_spans(
            payload, "turn-clock", 0, "proj-test", None, None)
        self.assertEqual(len(spans), 1)
        normalized = normalize_trace_span(spans[0])
        self.assertEqual(normalized["ts_ms"], 100625)
        self.assertEqual(normalized["finished_ts_ms"], 101375)
        self.assertEqual(
            normalized["finished_ts_ms"], normalized["ts_ms"] + 750)

    def test_r3_single_mobile_attempt_derives_root_and_task_trace_total(self):
        def fake(_spec, _prompt, _root, **_kwargs):
            return _outcome(stdout=json.dumps({
                "input_tokens": 100, "cached_input_tokens": 40,
                "output_tokens": 0, "input_includes_cached": False,
                "input_includes_cached_known": True,
            }))

        bridge = self._bridge(fake)
        turn = create_task_turn(
            self.root, prompt="total",
            extra_fields={"project_id": "proj-test"})
        self.assertTrue(bridge.run_next_turn_once())
        saved = get_task_turn(self.root, turn["turn_id"])
        attempt_usage = saved["attempt_telemetry"][0]["token_usage"]
        self.assertIsNone(attempt_usage["total_tokens"])
        self.assertFalse(attempt_usage["input_includes_cached"])
        self.assertTrue(attempt_usage["input_includes_cached_known"])
        project_root, task_root, task, _project_trace = self._trace_views(
            turn["turn_id"])
        for span in (project_root, task_root):
            self.assertEqual(span["token_usage"]["total_tokens"], 140)
        summary = task["usage_summary"]
        self.assertEqual(summary["total_tokens"], 140)
        self.assertEqual((summary["total_tokens_covered_count"],
                          summary["total_model_calls"]), (1, 1))
        self.assertEqual(summary["total_tokens_coverage_ratio"], 1.0)

    def test_r3_prespawn_failure_and_success_root_spans_report_pricing_table(self):
        _write_quota_policy(
            self.root,
            pools={"pool-b": _pool_policy("usd", "acct-2")},
            table={"pool-b:model-b": {
                "input_per_1m_usd": 1.0, "cached_input_per_1m_usd": 0.0,
                "output_per_1m_usd": 0.0,
            }})

        def fake(spec, _prompt, _root, **_kwargs):
            if spec["pool"] == "pool-a":
                raise OSError("spawn failed before child process")
            return _outcome(stdout=json.dumps({
                "input_tokens": 100, "cached_input_tokens": 40,
                "output_tokens": 0, "input_includes_cached": False,
                "input_includes_cached_known": True,
            }))

        bridge = self._bridge(fake)
        turn = create_task_turn(
            self.root, prompt="cost",
            extra_fields={"project_id": "proj-test"})
        self.assertTrue(bridge.run_next_turn_once())
        saved = get_task_turn(self.root, turn["turn_id"])
        self.assertIs(saved["attempt_telemetry"][0]["process_spawned"], False)
        self.assertEqual(saved["cost_estimate"]["cost_source"], "pricing_table")
        self.assertEqual(saved["cost_estimate"]["cost_usd"], 0.0001)
        project_root, task_root, task, project_trace = self._trace_views(
            turn["turn_id"])
        for span in (project_root, task_root):
            self.assertEqual(span["cost_estimate"]["cost_source"], "pricing_table")
            self.assertEqual(span["cost_estimate"]["cost_usd"], 0.0001)
            self.assertNotEqual(span["cost_estimate"]["cost_source"], "partial")
        for summary in (project_trace, task["usage_summary"]):
            self.assertEqual(summary["cost_source"], "pricing_table")
            self.assertEqual(summary["known_cost_usd"], 0.0001)
            self.assertEqual((summary["cost_covered_count"],
                              summary["total_model_calls"]), (1, 1))
            self.assertEqual(summary["cost_coverage_ratio"], 1.0)

    def test_r4_persistence_boundary_subsecond_start_through_minimal_attempt_meta(self):
        """Lock SUP-1 BLOCK-1: millisecond start survives int-second persistence."""
        turn = create_task_turn(
            self.root, prompt="subsecond",
            extra_fields={"project_id": "proj-test"})
        fields = build_begin_fields(
            self.root, {"pool": "pool-a", "model_id": "model-a"},
            attempt_started_at=100.625)
        saved = update_task_turn(self.root, turn["turn_id"], fields)
        self.assertTrue(isinstance(saved["attempt_started_at"], int))
        self.assertEqual(saved["attempt_started_at"], 100)
        self.assertEqual(
            saved["attempt_policy_snapshot"]["attempt_started_ts_ms"], 100625)
        reloaded = get_task_turn(self.root, turn["turn_id"])
        self.assertTrue(isinstance(reloaded["attempt_started_at"], int))
        self.assertEqual(reloaded["attempt_id"], saved["attempt_id"])
        bridge = self._bridge(lambda *args, **kwargs: _outcome())
        attempt_meta = {
            "attempt_started_at": saved["attempt_started_at"],
            "attempt_id": saved["attempt_id"],
        }
        record_attempt_telemetry_and_usage(
            bridge, turn["turn_id"], {"pool": "pool-a", "model_id": "model-a"},
            _outcome(duration_ms=750), attempt_meta)
        persisted = get_task_turn(self.root, turn["turn_id"])
        self.assertTrue(isinstance(persisted["attempt_started_at"], int))
        attempt = persisted["attempt_telemetry"][0]
        self.assertEqual((attempt["started_ts_ms"], attempt["finished_ts_ms"]),
                         (100625, 101375))
        timeline = build_trace_timeline(self.root, project_id="proj-test")
        attempt_spans = [
            span for span in timeline["spans"]
            if span["span_id"] == f"turn:{turn['turn_id']}:attempt:1"]
        self.assertEqual(len(attempt_spans), 1)
        self.assertEqual(attempt_spans[0]["ts_ms"], 100625)
        self.assertEqual(attempt_spans[0]["finished_ts_ms"], 101375)
        self.assertNotEqual(
            (attempt_spans[0]["ts_ms"], attempt_spans[0]["finished_ts_ms"]),
            (100000, 100750))


if __name__ == "__main__":
    unittest.main()
