"""Run the opt-in latency suite with python -m tests.performance."""
from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import unittest
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


# Each workload exercises the same production calls and state assertions as functional CI.
_CASES = {
    "allocator": ("allocator_tier_and_pruning.FamilyPruningTests.test_allocator_prunes_by_family", 2000),
    "discovery": ("dispatch_preference_alignment.DispatchPreferenceAlignmentTests."
                  "test_large_discovery_preview_prefers_model", 2000),
    "weighted": ("dispatch_preference_alignment.DispatchPreferenceAlignmentTests."
                 "test_four_active_weighted_pools_spread_exec", 1000),
    "idle_stop": ("mobile_task_failover_and_idle_timeout.IdleTimeoutTests."
                  "test_idle_timeout_kills_silent_hung_subprocess", 3000),
    "hook": ("desktop_plan_hook_blindspots.DesktopPlanHookBlindspotsTests."
             "test_ac3_in_process_dedup_and_zero_subprocess", 30),
    "session": ("self_host_surface_sync.TestSelfHostSurfaceSync."
                "test_session_start_decoupled_chains_lookback_and_zero_subprocess", 30),
    "oversize": ("dashboard_session_and_trace_routes.SessionTraceRouteTests."
                 "test_413_truncated_oversized_request_open_write_half", 400),
    "sse": ("dashboard_session_and_trace_routes.TraceAnalyticsClosureRouteTests."
            "test_sse_pump_cursor_pushes_telemetry_updated_for_all_sources", 2000),
}
_CASES["debounce"] = (_CASES["hook"][0], 30)
_samples = ContextVar("latency_samples", default=None)


@contextmanager
def measure(name):
    """In ordinary functional tests no clock is read and no timing budget applies."""
    samples = _samples.get()
    if samples is None:
        yield
        return
    start = time.perf_counter()
    yield
    samples.setdefault(name, []).append((time.perf_counter() - start) * 1000)


def budgets(overrides):
    result = {key: limit for key, (_, limit) in _CASES.items()}
    if not isinstance(overrides, dict) or not overrides.keys() <= result.keys():
        raise ValueError("unknown_performance_budget")
    for name, limit in overrides.items():
        if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
            raise ValueError("invalid_performance_budget")
        result[name] = limit
    return result


def report(samples, limits):
    rows = {}
    for name, limit in limits.items():
        values = samples.get(name, [])
        median = statistics.median(values) if values else None
        rows[name] = dict(limit_ms=limit, samples_ms=values, median_ms=median,
                          passed=median is not None and median < limit)
    return rows


def main():
    parser = argparse.ArgumentParser(description="Serial latency regression, median milliseconds")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--limits", type=Path, help="JSON object of per-metric millisecond overrides")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    limits = budgets(json.loads(args.limits.read_bytes()) if args.limits else {})
    names = list(dict.fromkeys("tests.test_" + path for path, _ in _CASES.values()))
    samples = {}
    token = _samples.set(samples)
    try:
        for _ in range(args.repeat):
            suite = unittest.defaultTestLoader.loadTestsFromNames(names)
            result = unittest.TextTestRunner(verbosity=0).run(suite)
            if not result.wasSuccessful() or result.skipped or result.testsRun != len(names):
                return 2
    finally:
        _samples.reset(token)
    rows = report(samples, limits)
    body = json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.write_text(body + "\n", encoding="utf8")
    else:
        print(body)
    return 0 if all(row["passed"] for row in rows.values()) else 1


if __name__ == "__main__":
    # Use the same module instance as the workload imports.
    from tests.performance import main as run
    raise SystemExit(run())
