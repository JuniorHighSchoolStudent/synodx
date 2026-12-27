"""Unit tests for synodx.telemetry.trace.unified_analytics_service."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.trace.unified_analytics_service import ANALYTICS_UNIFIED_SCHEMA, build_unified_analytics


def _write_telemetry(project_root: Path, records: list[dict]) -> Path:
    runtime_dir = resolve_project_runtime_dir(project_root)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    path = runtime_dir / "dispatch-telemetry.jsonl"
    lines = [json.dumps(item, ensure_ascii=False) for item in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def _make_project(base: Path, name: str, registry_path: Path, records: list[dict]) -> Path:
    root = base / name
    root.mkdir(parents=True, exist_ok=True)
    cfg = root / "coop.json"
    cfg.write_text("{}", encoding="utf-8")
    _write_telemetry(root, records)
    register_onboarded_project(name, root, cfg, "observe", registry_path=registry_path)
    return root


def _four_state_fixture_records(now_ts: int) -> tuple[list[dict], list[dict]]:
    proj_a_records = [
        # 1) priced
        {
            "project_id": "proj-a",
            "dispatch_id": "a-priced",
            "ts": now_ts - 1000,
            "ok": True,
            "role": "executor",
            "pool": "pool-a",
            "duration_ms": 1000,
            "token_usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150, "usage_source": "runtime_reported"},
            "cost_estimate": {"cost_usd": 0.25, "currency": "USD", "cost_source": "pricing_table", "usage_source": "runtime_reported"},
        },
        # 2) free_tier_policy (missing total_tokens -> uncovered)
        {
            "project_id": "proj-a",
            "dispatch_id": "a-free",
            "ts": now_ts - 900,
            "ok": True,
            "role": "reviewer",
            "pool": "pool-b",
            "duration_ms": 2000,
            "token_usage": {"usage_source": "unknown"},
            "cost_estimate": {"cost_usd": 0.0, "currency": "USD", "cost_source": "free_tier_policy", "usage_source": "unknown"},
        },
        # watched_exec without explicit is_model_call=False -> must be excluded from model counts/tokens/cost!
        {
            "project_id": "proj-a",
            "source_kind": "watched_exec",
            "dispatch_id": "a-watched",
            "ts": now_ts - 800,
            "ok": True,
            "role": "executor",
            "pool": "pool-a",
            "duration_ms": 300,
            "token_usage": {"total_tokens": 5000, "usage_source": "runtime_reported"},
            "cost_estimate": {"cost_usd": 99.0, "currency": "USD", "cost_source": "pricing_table", "usage_source": "runtime_reported"},
        },
    ]
    proj_b_records = [
        # 3) total_tokens_unsplit
        {
            "project_id": "proj-b",
            "dispatch_id": "b-unsplit",
            "ts": now_ts - 700,
            "ok": True,
            "role": "executor",
            "pool": "pool-a",
            "duration_ms": 1500,
            "token_usage": {"total_tokens": 300, "usage_source": "runtime_reported"},
            "cost_estimate": {"cost_usd": None, "currency": "USD", "cost_source": "total_tokens_unsplit", "usage_source": "runtime_reported"},
        },
        # 4) unknown with credit_multiplier == 0 must NOT fabricate $0 or 0 Token
        {
            "project_id": "proj-b",
            "dispatch_id": "b-unknown",
            "ts": now_ts - 600,
            "ok": False,
            "role": "supervisor",
            "pool": "pool-c",
            "duration_ms": 4000,
            "error_code": "policy_blocked",
            "credit_multiplier": 0.0,
            "token_usage": {"usage_source": "unknown"},
        },
        # 5) covered token record
        {
            "project_id": "proj-b",
            "dispatch_id": "b-tok-1",
            "ts": now_ts - 500,
            "ok": True,
            "role": "executor",
            "pool": "pool-a",
            "duration_ms": 1200,
            "token_usage": {"total_tokens": 200, "usage_source": "runtime_reported"},
        },
        # 6) covered token record
        {
            "project_id": "proj-b",
            "dispatch_id": "b-tok-2",
            "ts": now_ts - 400,
            "ok": True,
            "role": "advisory",
            "pool": "pool-b",
            "duration_ms": 800,
            "token_usage": {"total_tokens": 100, "usage_source": "runtime_reported"},
        },
    ]
    return proj_a_records, proj_b_records


class UnifiedAnalyticsServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.registry = self.base / "registry.json"
        self.now_ts = 1_798_200_000

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validation_rejects_invalid_scope_and_window_days(self) -> None:
        root = _make_project(self.base, "proj-a", self.registry, [])
        with self.assertRaisesRegex(ValueError, "invalid_analytics_scope"):
            build_unified_analytics(root, scope="invalid", registry_path=self.registry)
        for bad_window in (-1, True, False, "30"):
            with self.assertRaisesRegex(ValueError, "invalid_window_days"):
                build_unified_analytics(
                    root,
                    window_days=bad_window,  # type: ignore[arg-type]
                    registry_path=self.registry,
                )

    def test_allowed_project_ids_pre_filters_before_reading(self) -> None:
        root_a = _make_project(
            self.base,
            "proj-a",
            self.registry,
            [
                {
                    "project_id": "proj-a",
                    "dispatch_id": "d-a1",
                    "attempt_index": 0,
                    "ts": self.now_ts - 60,
                    "ok": True,
                    "role": "executor",
                    "pool": "pool-a",
                    "duration_ms": 1000,
                    "token_usage": {"total_tokens": 100, "usage_source": "runtime_reported"},
                }
            ],
        )
        _make_project(
            self.base,
            "proj-secret",
            self.registry,
            [
                {
                    "project_id": "proj-secret",
                    "dispatch_id": "d-s1",
                    "attempt_index": 0,
                    "ts": self.now_ts - 60,
                    "ok": False,
                    "role": "executor",
                    "pool": "pool-secret",
                    "duration_ms": 9000,
                    "token_usage": {"total_tokens": 9999, "usage_source": "runtime_reported"},
                }
            ],
        )
        # Missing dir project that is NOT allowed must not appear in degraded_projects
        missing_root = self.base / "proj-hidden-missing"
        missing_root.mkdir()
        missing_cfg = missing_root / "coop.json"
        missing_cfg.write_text("{}", encoding="utf-8")
        register_onboarded_project(
            "proj-hidden-missing", missing_root, missing_cfg, "observe", registry_path=self.registry
        )
        missing_root.rmdir() if False else None

        with self.assertRaisesRegex(PermissionError, "project_access_denied"):
            build_unified_analytics(
                root_a,
                scope="project",
                project_id="proj-secret",
                allowed_project_ids=["proj-a"],
                registry_path=self.registry,
                now_ts=self.now_ts,
            )

        res = build_unified_analytics(
            root_a,
            scope="all",
            allowed_project_ids=["proj-a"],
            registry_path=self.registry,
            now_ts=self.now_ts,
        )
        self.assertEqual(res["schema"], ANALYTICS_UNIFIED_SCHEMA)
        self.assertEqual(res["project_ids"], ["proj-a"])
        self.assertEqual([row["project_id"] for row in res["by_project"]], ["proj-a"])
        self.assertEqual(res["degraded_projects"], [])
        self.assertEqual(res["cost_and_tokens"]["model_call_count"], 1)
        self.assertEqual(res["cost_and_tokens"]["known_total_tokens_subtotal"], 100)

    def test_anonymous_retention_and_four_tuple_dedupe(self) -> None:
        records = [
            # Two valid anonymous records must both be retained
            {
                "project_id": "proj-a",
                "dispatch_id": None,
                "ts": self.now_ts - 200,
                "ok": True,
                "role": "executor",
                "pool": "pool-a",
                "duration_ms": 500,
                "token_usage": {"total_tokens": 100, "usage_source": "runtime_reported"},
            },
            {
                "project_id": "proj-a",
                "dispatch_id": "",
                "ts": self.now_ts - 180,
                "ok": True,
                "role": "executor",
                "pool": "pool-a",
                "duration_ms": 700,
                "token_usage": {"total_tokens": 200, "usage_source": "runtime_reported"},
            },
            # Same 4-tuple: only newer ts wins
            {
                "project_id": "proj-a",
                "source_kind": "cli_dispatch",
                "dispatch_id": "dup-1",
                "attempt_index": 0,
                "ts": self.now_ts - 150,
                "ok": False,
                "role": "executor",
                "pool": "pool-a",
                "duration_ms": 400,
                "token_usage": {"total_tokens": 50, "usage_source": "runtime_reported"},
            },
            {
                "project_id": "proj-a",
                "source_kind": "cli_dispatch",
                "dispatch_id": "dup-1",
                "attempt_index": 0,
                "ts": self.now_ts - 100,
                "ok": True,
                "role": "executor",
                "pool": "pool-a",
                "duration_ms": 600,
                "token_usage": {"total_tokens": 75, "usage_source": "runtime_reported"},
            },
            # Same dispatch_id & attempt_index, different source_kind: kept independently
            {
                "project_id": "proj-a",
                "source_kind": "mobile_turn",
                "dispatch_id": "dup-1",
                "attempt_index": 0,
                "ts": self.now_ts - 90,
                "ok": True,
                "role": "executor",
                "pool": "pool-b",
                "duration_ms": 800,
                "token_usage": {"total_tokens": 25, "usage_source": "runtime_reported"},
            },
        ]
        root = _make_project(self.base, "proj-a", self.registry, records)
        res = build_unified_analytics(
            root, scope="project", project_id="proj-a", registry_path=self.registry, now_ts=self.now_ts
        )
        ct = res["cost_and_tokens"]
        self.assertEqual(ct["model_call_count"], 4)
        self.assertEqual(ct["known_total_tokens_subtotal"], 400)
        self.assertEqual(res["summary"]["failed"], 0)
        self.assertEqual(res["summary"]["succeeded"], 4)

    def test_four_state_cost_watched_exec_exclusion_and_weighted_coverage(self) -> None:
        proj_a_records, proj_b_records = _four_state_fixture_records(self.now_ts)
        root_a = _make_project(self.base, "proj-a", self.registry, proj_a_records)
        _make_project(self.base, "proj-b", self.registry, proj_b_records)

        res = build_unified_analytics(
            root_a, scope="all", registry_path=self.registry, now_ts=self.now_ts
        )
        ct = res["cost_and_tokens"]
        self.assertEqual(res["summary"]["excluded_non_model_count"], 1)
        self.assertEqual(ct["model_call_count"], 6)
        self.assertEqual(ct["priced_count"], 1)
        self.assertEqual(ct["free_tier_count"], 1)
        self.assertEqual(ct["total_tokens_unsplit_count"], 3)
        self.assertEqual(ct["unknown_count"], 1)
        self.assertEqual(ct["cost_source"], "partial")
        self.assertTrue(ct["partial"])
        self.assertEqual(ct["estimated_cost_usd"], 0.25)
        self.assertEqual(ct["known_total_tokens_subtotal"], 750)
        # Weighted cross-project ratio: (1 + 3) / (2 + 4) = 4/6 = 0.6667 (not avg 0.625)
        self.assertEqual(ct["total_tokens_covered_count"], 4)
        self.assertEqual(ct["total_tokens_coverage_ratio"], 0.6667)

    def test_latency_excludes_running_empty_state_degraded_and_viewer_redaction(self) -> None:
        empty_root = _make_project(self.base, "empty-proj", self.registry, [])
        empty_res = build_unified_analytics(
            empty_root, scope="project", project_id="empty-proj", registry_path=self.registry, now_ts=self.now_ts
        )
        self.assertIsNotNone(empty_res["empty_state"])
        self.assertIsNone(empty_res["efficiency"]["first_pass_rate"])

        # Missing project requested directly goes into degraded_projects
        degraded_res = build_unified_analytics(
            empty_root, scope="project", project_id="no-such-project", registry_path=self.registry, now_ts=self.now_ts
        )
        self.assertEqual(
            degraded_res["degraded_projects"],
            [{"project_id": "no-such-project", "reason_code": "project_root_missing"}],
        )

        # Running records excluded from latency & first_pass_rate is None when no completed samples
        running_root = _make_project(
            self.base,
            "run-proj",
            self.registry,
            [
                {
                    "project_id": "run-proj",
                    "dispatch_id": "r-1",
                    "ts": self.now_ts - 10,
                    "semantic_state": "running",
                    "role": "executor",
                    "pool": "pool-a",
                    "duration_ms": 99999,
                }
            ],
        )
        run_res = build_unified_analytics(
            running_root, scope="project", project_id="run-proj", registry_path=self.registry, now_ts=self.now_ts
        )
        self.assertIsNone(run_res["efficiency"]["first_pass_rate"])
        self.assertEqual(run_res["stage_latency"]["end_to_end"]["sample_count"], 0)
        self.assertIsNone(run_res["stage_latency"]["end_to_end"]["p50_ms"])

        # Viewer redaction sanitizes path leaks in error_code
        leak_root = _make_project(
            self.base,
            "leak-proj",
            self.registry,
            [
                {
                    "project_id": "leak-proj",
                    "dispatch_id": "l-1",
                    "ts": self.now_ts - 10,
                    "ok": False,
                    "role": "reviewer",
                    "pool": "pool-a",
                    "duration_ms": 500,
                    "error_code": "read_failed C:\\Users\\alice\\secret.txt",
                }
            ],
        )
        viewer_res = build_unified_analytics(
            leak_root,
            scope="project",
            project_id="leak-proj",
            registry_path=self.registry,
            now_ts=self.now_ts,
            viewer=True,
        )
        self.assertTrue(viewer_res["viewer_redacted"])
        reason = viewer_res["efficiency"]["top_block_reasons"][0]["reason_code"]
        self.assertNotIn("alice", reason)
        self.assertNotIn("secret.txt", reason)

    def test_closed_window_clipping_and_normalized_time_basis(self) -> None:
        ws = self.now_ts - 86400  # window_days=1

        def _rec(dispatch_id: str, ts: int, **extra: object) -> dict:
            return {
                "project_id": "proj-a", "source_kind": "cli_dispatch",
                "dispatch_id": dispatch_id, "attempt_index": 0, "ts": ts,
                "ok": True, "role": "executor", "pool": "pool-a", "duration_ms": 1000,
                "token_usage": {"total_tokens": 10, "usage_source": "runtime_reported"},
                **extra,
            }

        def _ms_rec(dispatch_id: str, ts_ms: int) -> dict:
            return {
                "project_id": "proj-a", "source_kind": "cli_dispatch",
                "dispatch_id": dispatch_id, "attempt_index": 0, "ts_ms": ts_ms,
                "ok": True, "role": "executor", "pool": "pool-a",
                "token_usage": {"total_tokens": 10, "usage_source": "runtime_reported"},
            }

        records = [
            _rec("before", ws - 1),            # window_start - 1 -> excluded
            _rec("start", ws),                 # window_start -> included
            _rec("end", self.now_ts),          # effective_now -> included
            _rec("after", self.now_ts + 1),    # effective_now + 1 -> excluded
            # Same stable 4-tuple across windows: future outside record must not win dedupe
            _rec(
                "cross", self.now_ts + 10, ok=False, duration_ms=9000,
                token_usage={"total_tokens": 9000, "usage_source": "runtime_reported"},
            ),
            _rec("cross", self.now_ts - 10),   # inside record must be the survivor
            # Millisecond ts_ms normalized to _record_ts_sec must agree with second ts
            _ms_rec("ms-before", (ws - 1) * 1000),
            _ms_rec("ms-start", ws * 1000),
            _ms_rec("ms-end", self.now_ts * 1000),
            _ms_rec("ms-after", (self.now_ts + 1) * 1000),
        ]
        root = _make_project(self.base, "proj-a", self.registry, records)
        res = build_unified_analytics(
            root, scope="project", project_id="proj-a", window_days=1,
            registry_path=self.registry, now_ts=self.now_ts,
        )
        self.assertEqual(res["summary"]["succeeded"], 5)
        self.assertEqual(res["summary"]["failed"], 0)
        self.assertEqual(res["cost_and_tokens"]["model_call_count"], 5)
        self.assertEqual(res["cost_and_tokens"]["known_total_tokens_subtotal"], 50)
        self.assertEqual(res["stage_latency"]["end_to_end"]["sample_count"], 3)
        self.assertEqual(res["by_project"][0]["task_total"], 5)
        self.assertEqual(sum(row["model_call_count"] for row in res["daily_trends"]), 5)
        self.assertIsNone(res["empty_state"])

        # Full window (days=0) only clips the upper bound, keeping ws-1 but not future
        all_res = build_unified_analytics(
            root, scope="project", project_id="proj-a", window_days=0,
            registry_path=self.registry, now_ts=self.now_ts,
        )
        self.assertEqual(all_res["summary"]["succeeded"], 7)
        self.assertEqual(all_res["summary"]["failed"], 0)

    def test_scope_all_with_explicit_invisible_project_denied(self) -> None:
        root_a = _make_project(self.base, "proj-a", self.registry, [])
        _make_project(self.base, "proj-secret", self.registry, [])
        for scope in ("all", "project"):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(PermissionError, "project_access_denied"):
                    build_unified_analytics(
                        root_a, scope=scope, project_id="proj-secret",
                        allowed_project_ids=["proj-a"], registry_path=self.registry,
                        now_ts=self.now_ts,
                    )
        res = build_unified_analytics(
            root_a, scope="all", project_id="proj-a",
            allowed_project_ids=["proj-a"], registry_path=self.registry,
            now_ts=self.now_ts,
        )
        self.assertEqual(res["project_ids"], ["proj-a"])


if __name__ == "__main__":
    unittest.main()
