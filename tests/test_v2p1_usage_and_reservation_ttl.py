"""WP-V2P1-1: ACP/CLI alias semantics fidelity and audit reservation entry TTL."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from synodx.orchestration.dispatch import acp_exec_bridge as bridge
from synodx.runtime.acp import acp_stdio_client as client_mod
from synodx.orchestration.projects import project_capability_matrix as capability_matrix
from synodx.runtime.discovery import runtime_usage_extractor as usage_ext
from synodx.storage.ledgers import store_project_capability_matrix as matrix_store
from synodx.policy.routing.cost_usage_estimator import derive_usage_total_tokens

_NOW = 1000
_TTL = 900
_POOL = "pool-a"


def _matrix_doc(**overrides):
    doc = matrix_store._empty_document(project_id="v2p1", config_digest="", now_ts=_NOW)
    doc.update(overrides)
    return doc


def _write_matrix(root, **overrides):
    path = matrix_store.resolve_project_matrix_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_matrix_doc(**overrides)), encoding="utf-8")
    return path


def _entry(reserved_at, expires_at, attempt_id=None):
    return {"reserved_at": reserved_at, "expires_at": expires_at,
            "attempt_id": attempt_id}


class AcpSemanticsFidelityTests(unittest.TestCase):
    def test_explicit_true_preserved_when_subcount_missing_zero_or_nonzero(self):
        cases = (
            ({"inputTokens": 100, "outputTokens": 20,
              "input_includes_cached": True, "input_includes_cached_known": True,
              "output_includes_reasoning": True,
              "output_includes_reasoning_known": True}, None, None, 120),
            ({"inputTokens": 100, "cachedReadTokens": 0, "outputTokens": 20,
              "reasoning_tokens": 0,
              "input_includes_cached": True, "input_includes_cached_known": True,
              "output_includes_reasoning": True,
              "output_includes_reasoning_known": True}, 0, 0, 120),
            ({"inputTokens": 100, "cachedReadTokens": 30, "outputTokens": 20,
              "reasoning_tokens": 10,
              "input_includes_cached": True, "input_includes_cached_known": True,
              "output_includes_reasoning": True,
              "output_includes_reasoning_known": True}, 30, 10, 120),
        )
        for raw, cached, reasoning, total in cases:
            with self.subTest(cached=cached, reasoning=reasoning):
                accumulator = client_mod.AcpUsageAccumulator()
                accumulator.observe_response(raw, message_id="m-1")
                snap = accumulator.snapshot()
                self.assertEqual((snap["input_includes_cached"],
                                  snap["input_includes_cached_known"],
                                  snap["output_includes_reasoning"],
                                  snap["output_includes_reasoning_known"]),
                                 (True, True, True, True))
                self.assertEqual((snap.get("cached_input_tokens"),
                                  snap.get("reasoning_tokens"), snap["total_tokens"]),
                                 (cached, reasoning, total))
                if cached is None:
                    self.assertNotIn("cached_input_tokens", snap)
                if reasoning is None:
                    self.assertNotIn("reasoning_tokens", snap)
                self.assertEqual(derive_usage_total_tokens(snap), total)

    def test_explicit_false_preserved_with_zero_subcounts(self):
        accumulator = client_mod.AcpUsageAccumulator()
        accumulator.observe_response({
            "inputTokens": 100, "cachedReadTokens": 0, "outputTokens": 20,
            "reasoning_tokens": 0,
            "input_includes_cached": False, "input_includes_cached_known": True,
            "output_includes_reasoning": False,
            "output_includes_reasoning_known": True,
        }, message_id="m-1")
        snap = accumulator.snapshot()
        self.assertEqual((snap["input_includes_cached"],
                          snap["input_includes_cached_known"],
                          snap["output_includes_reasoning"],
                          snap["output_includes_reasoning_known"]),
                         (False, True, False, True))
        self.assertEqual(snap["total_tokens"], 120)

    def test_cross_frame_boolean_conflict_downgrades_and_rejects_billable_total(self):
        for flag, count_key, raw_count in (
            ("input_includes_cached", "cachedReadTokens", 30),
            ("output_includes_reasoning", "reasoning_tokens", 10),
        ):
            with self.subTest(flag=flag):
                accumulator = client_mod.AcpUsageAccumulator()
                accumulator.observe_response({
                    "inputTokens": 100, "outputTokens": 20, count_key: raw_count,
                    flag: True, flag + "_known": True,
                }, message_id="m-1")
                accumulator.observe_response({
                    "inputTokens": 50, "outputTokens": 10, count_key: raw_count,
                    flag: False, flag + "_known": True,
                }, message_id="m-2")
                self.assertFalse(accumulator.snapshot()[flag + "_known"])
                self.assertIsNone(accumulator.snapshot()["total_tokens"])
                accumulator.observe_turn_or_rpc({"totalTokens": 999})
                snap = accumulator.snapshot()
                self.assertFalse(snap[flag + "_known"])
                self.assertIsNone(snap["total_tokens"])
                self.assertIsNone(derive_usage_total_tokens(snap))

    def test_streaming_terminal_and_rpc_frames_deduplicate_without_double_count(self):
        accumulator = client_mod.AcpUsageAccumulator()
        frame = {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}
        accumulator.observe_response(frame, message_id="m-1")
        accumulator.observe_response(frame, message_id="m-1")
        accumulator.observe_response(frame, message_id=None)
        snap = accumulator.snapshot()
        self.assertEqual((snap["input_tokens"], snap["output_tokens"],
                          snap["total_tokens"]), (200, 40, 240))
        turn_final = {"inputTokens": 200, "outputTokens": 40, "totalTokens": 240}
        accumulator.observe_turn_or_rpc(turn_final)
        snap_after_turn = accumulator.snapshot()
        self.assertEqual((snap_after_turn["input_tokens"],
                          snap_after_turn["output_tokens"],
                          snap_after_turn["total_tokens"]), (200, 40, 240))
        accumulator.observe_turn_or_rpc({"totalTokens": 777})
        snap = accumulator.snapshot()
        self.assertEqual((snap["input_tokens"], snap["output_tokens"],
                          snap["total_tokens"]), (200, 40, 777))
        empty = client_mod.AcpUsageAccumulator()
        empty.observe_turn_or_rpc({"reply_text": "done"})
        self.assertEqual(empty.snapshot(), {})

    def test_explicit_true_unknown_false_frames_reject_rpc_total(self):
        accumulator = client_mod.AcpUsageAccumulator()
        frames = (
            {"inputTokens": 100, "cachedReadTokens": 10, "outputTokens": 20,
             "input_includes_cached": True, "input_includes_cached_known": True},
            {"inputTokens": 50, "cachedReadTokens": 10, "outputTokens": 10},
            {"inputTokens": 50, "cachedReadTokens": 10, "outputTokens": 10,
             "input_includes_cached": False, "input_includes_cached_known": True},
        )
        for idx, frame in enumerate(frames):
            accumulator.observe_response(frame, message_id=f"m-{idx}")
        accumulator.observe_turn_or_rpc({"totalTokens": 360})
        snap = accumulator.snapshot()
        self.assertFalse(snap["input_includes_cached"])
        self.assertIs(snap["input_includes_cached_known"], False)
        self.assertIsNone(snap["total_tokens"])
        self.assertIsNone(derive_usage_total_tokens(snap))


class SharedAliasEndToEndTests(unittest.TestCase):

    def test_response_usage_shared_aliases_with_cache_read_and_reasoning(self):
        payload = {
            "input_tokens": 100, "cache_read_input_tokens": 10,
            "output_tokens": 20, "reasoning_token_count": 5,
            "output_includes_reasoning": False,
        }
        accumulator = client_mod.AcpUsageAccumulator()
        accumulator.observe_response(payload, message_id="m-1")
        snapshot = accumulator.snapshot()
        self.assertEqual((snapshot["reasoning_tokens"],
                          snapshot["output_includes_reasoning"],
                          snapshot["output_includes_reasoning_known"],
                          snapshot["total_tokens"]), (5, False, True, 135))
        extracted = usage_ext.extract_runtime_token_usage(
            json.dumps({"usage": snapshot}), "")
        self.assertEqual(extracted["reasoning_tokens"], 5)
        self.assertEqual(derive_usage_total_tokens(extracted), 135)

    def test_aliases_flow_through_accumulator_bridge_extractor_and_derivation(self):
        native = {
            "input_token_count": 100,
            "prompt_cache_hit_tokens": 30,
            "output_token_count": 20,
            "thinking_token_count": 10,
            "input_includes_cached": False,
            "input_includes_cached_known": True,
            "output_includes_reasoning": False,
            "output_includes_reasoning_known": True,
        }
        accumulator = client_mod.AcpUsageAccumulator()
        accumulator.observe_response(native, message_id="m-1")
        snapshot = accumulator.snapshot()
        self.assertEqual((snapshot["input_tokens"], snapshot["cached_input_tokens"],
                          snapshot["output_tokens"], snapshot["reasoning_tokens"],
                          snapshot["total_tokens"]), (100, 30, 20, 10, 160))
        outcome = bridge._turn_outcome(
            {"reply_text": "ok", "stop_reason": "end_turn", "usage": snapshot},
            None, None, None)
        envelope = bridge._build_acp_envelope(None, time.monotonic(), outcome=outcome)
        self.assertEqual(envelope["usage"], dict(snapshot))
        self.assertEqual(envelope["schema"], bridge.ENVELOPE_SCHEMA)
        extracted = usage_ext.extract_runtime_token_usage(
            json.dumps({"usage": envelope["usage"]}), "")
        self.assertEqual((extracted["input_tokens"], extracted["cached_input_tokens"],
                          extracted["output_tokens"], extracted["reasoning_tokens"],
                          extracted["total_tokens"]), (100, 30, 20, 10, 160))
        self.assertEqual(derive_usage_total_tokens(extracted), 160)

    def test_explicit_camel_and_snake_aliases_across_all_counters(self):
        cases = (
            ({"inputTokenCount": 12, "promptCacheHitTokens": 3,
              "outputTokenCount": 4, "reasoningTokenCount": 1,
              "totalTokenCount": 20}, (12, 3, 4, 1, 20)),
            ({"cached_tokens": 5, "reasoning_token_count": 2},
             (None, 5, None, 2, None)),
            ({"cachedTokens": 7, "thinkingTokenCount": 1}, (None, 7, None, 1, None)),
            ({"total_token_count": 42}, (None, None, None, None, 42)),
        )
        for raw, expected in cases:
            with self.subTest(raw=sorted(raw)):
                extracted = usage_ext.extract_runtime_token_usage(json.dumps(raw), "")
                self.assertEqual(tuple(extracted[key] for key in (
                    "input_tokens", "cached_input_tokens", "output_tokens",
                    "reasoning_tokens", "total_tokens")), expected)
                if expected[4] is None:
                    self.assertIsNone(extracted["total_tokens"])
        conflict = usage_ext.extract_runtime_token_usage(
            json.dumps({"reasoning_token_count": 2, "thinking_tokens": 0}), "")
        self.assertEqual(conflict["usage_source"], "unknown")

    def test_excluded_miss_and_cache_creation_aliases_never_distort_subcounts(self):
        miss = {"input_tokens": 10, "prompt_cache_miss_tokens": 500}
        self.assertEqual(usage_ext.extract_runtime_token_usage(
            json.dumps(miss), "")["input_tokens"], 10)
        self.assertEqual(client_mod.parse_native_usage(miss)["input_tokens"], 10)
        self.assertIsNone(usage_ext.extract_runtime_token_usage(
            json.dumps({"prompt_cache_miss_tokens": 500}), "")["input_tokens"])
        self.assertEqual(client_mod.parse_native_usage(
            {"prompt_cache_miss_tokens": 500}), {})
        creation = {"input_tokens": 10, "cache_creation_input_tokens": 40}
        self.assertIsNone(usage_ext.extract_runtime_token_usage(
            json.dumps(creation), "")["cached_input_tokens"])
        self.assertEqual(usage_ext.extract_runtime_token_usage(
            json.dumps(creation), "")["input_tokens"], 10)
        native_creation = client_mod.parse_native_usage(creation)
        self.assertNotIn("cached_input_tokens", native_creation)
        self.assertEqual(native_creation["input_tokens"], 50)

    def test_type_guards_reject_bool_and_negative_but_keep_explicit_zero(self):
        for bad in (True, False, -1):
            with self.subTest(bad=bad):
                extracted = usage_ext.extract_runtime_token_usage(
                    json.dumps({"input_tokens": bad, "cached_tokens": bad}), "")
                self.assertIsNone(extracted["input_tokens"])
                self.assertIsNone(extracted["cached_input_tokens"])
                self.assertEqual(client_mod.parse_native_usage(
                    {"input_tokens": bad, "cached_tokens": bad}), {})
        zeros = usage_ext.extract_runtime_token_usage(
            json.dumps({"input_tokens": 0, "output_tokens": 0}), "")
        self.assertEqual((zeros["input_tokens"], zeros["output_tokens"],
                          zeros["total_tokens"]), (0, 0, None))
        native_zeros = client_mod.parse_native_usage(
            {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0})
        self.assertEqual((native_zeros["input_tokens"], native_zeros["output_tokens"],
                          native_zeros["total_tokens"]), (0, 0, 0))

    def test_bridge_pure_passthrough_preserves_missing_and_failure(self):
        envelope = bridge._build_acp_envelope(
            None, time.monotonic(), outcome={"ok": True, "reply_text": "usage: 999"})
        self.assertEqual(envelope["usage"], {})
        self.assertNotIn("total_tokens", envelope["usage"])
        err = client_mod.AcpTransportError("native_failure", "boom", retryable=False)
        failure = bridge._transport_failure_outcome(err, None, None, None)
        self.assertEqual(failure["usage"], {})
        envelope = bridge._build_acp_envelope(None, time.monotonic(), outcome=failure)
        self.assertEqual(envelope["usage"], {})


class AuditReservationEntriesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_899_900_901_second_exact_boundary_and_multi_seat(self):
        entries = {_POOL: [
            _entry(_NOW, _NOW + 899),
            _entry(_NOW, _NOW + 900),
            _entry(_NOW, _NOW + 901),
            _entry(_NOW, _NOW + 901, "a1"),
        ]}
        _write_matrix(self.root, audit_reservation_entries=entries,
                      audit_reservations={_POOL: 99})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW), {_POOL: 4})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + 899), {_POOL: 3})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + 900), {_POOL: 2})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + 901), {})

    def test_read_projection_is_lock_free_and_leaves_bytes_and_mtime_untouched(self):
        path = _write_matrix(self.root, audit_reservation_entries={
            _POOL: [_entry(_NOW, _NOW + _TTL)]})
        lock_path = path.with_name(path.name + ".lock")
        before_bytes, before_mtime = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + _TTL), {})
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns),
                         (before_bytes, before_mtime))
        self.assertFalse(lock_path.exists())
        other = self.root / "empty-project"
        other.mkdir()
        self.assertEqual(matrix_store.load_project_audit_reservations(
            other, now_ts=_NOW), {})
        self.assertFalse((other / ".synodx").exists())

    def test_legacy_integer_migration_with_updated_at_and_invalid_stamp(self):
        _write_matrix(self.root, audit_reservations={_POOL: 2, "pool-b": 0},
                      updated_at=_NOW)
        doc = matrix_store.load_project_capability_matrix(self.root)
        self.assertEqual(doc["audit_reservation_entries"][_POOL], [
            _entry(_NOW, _NOW + _TTL, None), _entry(_NOW, _NOW + _TTL, None)])
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW), {_POOL: 2})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + _TTL), {})
        for bad_stamp in (None, 0, -1, True, "1000"):
            with self.subTest(bad_stamp=bad_stamp):
                child = self.root / f"legacy-{bad_stamp}"
                _write_matrix(child, audit_reservations={_POOL: 3},
                              updated_at=bad_stamp)
                self.assertEqual(matrix_store.load_project_audit_reservations(
                    child, now_ts=_NOW), {})

    def test_empty_entries_do_not_resurrect_legacy_counts(self):
        _write_matrix(self.root, audit_reservation_entries={},
                      audit_reservations={_POOL: 5})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW), {})
        self.assertEqual(matrix_store.load_project_capability_matrix(
            self.root)["audit_reservations"], {})

    def test_dispatch_append_recompute_and_attempt_id_replay(self):
        first = matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL, _POOL], now_ts=_NOW,
            attempt_id="a-1")
        self.assertEqual(first["audit_reservations"], {_POOL: 2})
        doc = matrix_store.load_project_capability_matrix(self.root)
        self.assertEqual(len(doc["audit_reservation_entries"][_POOL]), 2)
        self.assertEqual([row["attempt_id"] for row in
                          doc["audit_reservation_entries"][_POOL]], ["a-1", "a-1"])
        replay = matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL], now_ts=_NOW, attempt_id="a-1")
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["audit_reservations"], {_POOL: 2})
        expired_replay = matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL], now_ts=_NOW + _TTL,
            attempt_id="a-1")
        self.assertTrue(expired_replay["idempotent_replay"])
        self.assertEqual(expired_replay["audit_reservations"], {})

    def test_write_paths_prune_expired_before_appending_and_keep_live(self):
        _write_matrix(self.root, audit_reservation_entries={_POOL: [
            _entry(_NOW, _NOW + _TTL), _entry(_NOW, _NOW + 100),
        ]}, audit_reservations={_POOL: 2})
        matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL], now_ts=_NOW + 100)
        doc = matrix_store.load_project_capability_matrix(self.root)
        self.assertEqual(doc["audit_reservations"], {_POOL: 2})
        self.assertEqual([row["expires_at"] for row in
                          doc["audit_reservation_entries"][_POOL]],
                         [_NOW + _TTL, _NOW + 100 + _TTL])

    def test_matrix_sync_preserves_and_prunes_entries(self):
        matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL], now_ts=_NOW, attempt_id="a-1")
        matrix_store.record_project_pool_dispatch(
            self.root, audit_reservations=[_POOL], now_ts=_NOW + 500,
            attempt_id="a-2")
        synced = capability_matrix.sync_project_capability_matrix(
            self.root, effective_config={"project_id": "v2p1",
                                         "pool_usage_weights": {_POOL: 1.0}},
            use_global_fallbacks=False, allow_live_probe=False,
            now_ts=_NOW + _TTL)
        self.assertEqual(synced["audit_reservations"], {_POOL: 1})
        self.assertEqual(synced["audit_reservation_entries"][_POOL],
                         [_entry(_NOW + 500, _NOW + 500 + _TTL, "a-2")])
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=_NOW + 500 + _TTL), {})

    def test_single_pool_over_capacity_trims_oldest_by_reserved_and_expires(self):
        rows = [_entry(1000 + idx, 1900 + idx) for idx in range(520)]
        rows.extend([_entry(500, 900), _entry(600, 999)])
        _write_matrix(self.root, audit_reservation_entries={_POOL: rows},
                      updated_at=_NOW)
        matrix_store.record_project_pool_dispatch(self.root, now_ts=1600)
        doc = matrix_store.load_project_capability_matrix(self.root)
        kept = doc["audit_reservation_entries"][_POOL]
        self.assertEqual(len(kept), 500)
        self.assertEqual((kept[0]["reserved_at"], kept[-1]["reserved_at"]),
                         (1020, 1519))
        self.assertEqual(doc["audit_reservations"], {_POOL: 500})
        self.assertEqual(matrix_store.load_project_audit_reservations(
            self.root, now_ts=1600), {_POOL: 500})

    def test_legacy_migration_honors_explicit_dispatch_ttl_sec(self):
        _write_matrix(self.root, audit_reservations={"p": 2}, updated_at=1000)
        long_ttl = matrix_store.record_project_pool_dispatch(
            self.root, now_ts=2000, ttl_sec=1800, audit_reservations=["q"])
        self.assertEqual(long_ttl["audit_reservations"], {"p": 2, "q": 1})
        doc = matrix_store.load_project_capability_matrix(self.root)
        self.assertEqual([row["expires_at"] for row in
                          doc["audit_reservation_entries"]["p"]], [2800, 2800])
        self.assertEqual([row["expires_at"] for row in
                          doc["audit_reservation_entries"]["q"]], [3800])

        short_root = self.root / "short-ttl"
        _write_matrix(short_root, audit_reservations={"p": 2}, updated_at=1000)
        short_ttl = matrix_store.record_project_pool_dispatch(
            short_root, now_ts=1060, ttl_sec=60, audit_reservations=["q"])
        self.assertEqual(short_ttl["audit_reservations"], {"q": 1})
        doc = matrix_store.load_project_capability_matrix(short_root)
        self.assertNotIn("p", doc["audit_reservation_entries"])
        self.assertEqual([row["expires_at"] for row in
                          doc["audit_reservation_entries"]["q"]], [1120])

    def test_corrupt_entry_fails_closed(self):
        bad_entries = (
            {"pool": [{"reserved_at": True, "expires_at": 2000}]},
            {"pool": [{"reserved_at": -1, "expires_at": 2000}]},
            {"pool": [{"reserved_at": 1000, "expires_at": 900}]},
            {"pool": [{"reserved_at": 1000, "expires_at": 2000,
                       "attempt_id": True}]},
            {"pool": [1000]},
        )
        for entries in bad_entries:
            with self.subTest(entries=entries):
                _write_matrix(self.root, audit_reservation_entries=entries)
                with self.assertRaises(
                    matrix_store.ProjectCapabilityMatrixCorruptError
                ):
                    matrix_store.load_project_audit_reservations(self.root,
                                                                 now_ts=_NOW)


if __name__ == "__main__":
    unittest.main()
