"""Extracted submodule ``trace_turn_store_tasks`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import json
import stat as _stat_mod
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.paths import reject_reparse_chain
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TERMINAL_TURN_STATES,
    TURN_SCHEMA,
    resolve_turn_store_dir,
)
from synodx.policy.trace.trace_unified_helpers import _number, _text

from synodx.telemetry.trace.trace_semantic_titles import _clean_display_title_text
from synodx.telemetry.trace.trace_dispatch_collector import (
    _mobile_attempt_entries,
    _mobile_is_model_call,
    _mobile_status,
)
from synodx.telemetry.trace.trace_mobile_usage import _mobile_single_cost, _mobile_turn_summary
from synodx.telemetry.trace.trace_mobile_session_collector import (
    _mobile_attempt_flows,
    _mobile_attempt_spans,
)
from synodx.telemetry.trace.trace_task_primitives import (
    _trace_normalize_status,
    _trace_opaque_key,
    _trace_process_matches,
    _trace_task_error,
    _trace_turn_parent_binding,
    _trace_turn_time_ms,
)


def _trace_turn_has_valid_running_lease(
    payload: Mapping,
    root: Path,
    store_dir: Path,
    project_id: str,
) -> bool:
    import time

    if not isinstance(payload, Mapping):
        return False
    pid_text = _text(project_id)
    if not pid_text:
        return False
    attempt_id = _text(payload.get("attempt_id"))
    session_id = _text(payload.get("session_id"))
    if not attempt_id or not session_id:
        return False
    if payload.get("finished_at") is not None:
        return False
    try:
        from synodx.storage.fencing.scheduler_instance_lease import LeaseError, lease_journal_dir, lease_state_path, peek_lease_state
        from synodx.telemetry.watchdog.mobile_task_executor_process import load_registered_attempt_launch, resolve_attempt_launch_path
        from synodx.telemetry.watchdog.watchdog_runtime_telemetry import _pid_create_time_ns, is_pid_alive

        root_real = root.resolve()
        state_path = lease_state_path(store_dir)
        epochs_path = lease_journal_dir(store_dir) / "epochs.json"
        launch_path = resolve_attempt_launch_path(root, attempt_id)
        for path in (state_path, epochs_path, launch_path):
            reject_reparse_chain(path)
            if not path.is_file():
                return False
        lease = peek_lease_state(store_dir, project_id=pid_text)
        if not isinstance(lease, Mapping):
            return False
        if lease.get("state") != "active" or _text(lease.get("project_id")) != pid_text:
            return False
        if lease.get("released_at") is not None or lease.get("revoked_at") is not None:
            return False
        if lease.get("lease_clock_source") != "wall_utc_epoch_sec":
            return False
        expires = lease.get("lease_expires_at")
        if not _number(expires) or float(expires) <= time.time():
            return False
        lease_epoch = lease.get("epoch")
        if isinstance(lease_epoch, bool) or not isinstance(lease_epoch, int) or lease_epoch <= 0:
            return False
        launch = load_registered_attempt_launch(root, attempt_id)
        if not isinstance(launch, Mapping):
            return False
        if _text(launch.get("attempt_id")) != attempt_id or _text(launch.get("session_id")) != session_id:
            return False
        wt_raw = _text(launch.get("worktree_path"))
        if not wt_raw or Path(wt_raw).resolve() != root_real:
            return False
        if launch.get("terminated") is True or launch.get("finished_at") is not None or launch.get("exit_code") is not None:
            return False
        launch_epoch = launch.get("lease_epoch")
        if isinstance(launch_epoch, bool) or not isinstance(launch_epoch, int) or launch_epoch != lease_epoch:
            return False
        if not _trace_process_matches(launch.get("owner_pid"), launch.get("create_time_ns")):
            return False
        if not _trace_process_matches(lease.get("owner_pid"), lease.get("owner_create_time_ns")):
            return False
        raw_launch_started = launch.get("started_at")
        if isinstance(raw_launch_started, bool) or not isinstance(raw_launch_started, int) or raw_launch_started <= 0:
            return False
        launch_started_ms = raw_launch_started
        attempt_started_ms = _trace_turn_time_ms(payload.get("attempt_started_at"))
        started_ms = _trace_turn_time_ms(payload.get("started_at"))
        floor_ms = attempt_started_ms if attempt_started_ms is not None else started_ms
        if floor_ms is None or launch_started_ms < floor_ms:
            return False
        return True
    except (LeaseError, OSError, ValueError, TypeError, RuntimeError, KeyError, ImportError):
        return False


def _trace_turn_status_and_finish(
    payload: Mapping, raw_state: str, started_at_ms: int | None
) -> tuple[str, int | None, str | None]:
    finished_at_ms = _trace_turn_time_ms(payload.get("finished_at"))
    if raw_state in TERMINAL_TURN_STATES:
        if finished_at_ms is not None and (started_at_ms is None or finished_at_ms >= started_at_ms):
            return _trace_normalize_status(raw_state), finished_at_ms, "turn_store"
        return "unknown", None, None
    if raw_state == "awaiting_approval":
        return "blocked", None, None
    if raw_state in {"paused", "blocked", "queued"}:
        return raw_state, None, None
    if raw_state == "running":
        return "unknown", None, None
    return "unknown", None, None


def _trace_turn_store_dir(root: Path) -> Path | None:
    store_dir = resolve_turn_store_dir(root)
    try:
        reject_reparse_chain(store_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    try:
        store_stat = store_dir.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    if not _stat_mod.S_ISDIR(store_stat.st_mode):
        raise _trace_task_error(503, "trace_source_unavailable")
    return store_dir


def _trace_list_turn_store_paths(store_dir: Path) -> list[Path]:
    try:
        return sorted(store_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc


def _trace_load_turn_payload(path: Path, diag: dict) -> Mapping | None:
    try:
        reject_reparse_chain(path)
    except (OSError, ValueError, RuntimeError):
        diag["corrupt"] += 1
        return None
    try:
        path_stat = path.stat()
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    if not _stat_mod.S_ISREG(path_stat.st_mode):
        diag["corrupt"] += 1
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _trace_task_error(503, "trace_source_unavailable") from exc
    except UnicodeError:
        diag["corrupt"] += 1
        return None
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        diag["corrupt"] += 1
        return None
    if not isinstance(payload, Mapping) or payload.get("schema") != TURN_SCHEMA:
        diag["corrupt"] += 1
        return None
    turn_id = _text(payload.get("turn_id"))
    if not turn_id or path.name != f"{turn_id}.json":
        diag["corrupt"] += 1
        return None
    return payload


def _trace_mobile_task_edges(
    turn_id: str, attempts: list[tuple[int, Mapping]],
) -> list[dict]:
    edges: list[dict] = []
    for flow in _mobile_attempt_flows(turn_id, attempts):
        edge = dict(flow)
        edge["state"] = "satisfied"
        edges.append(edge)
    return edges


def _trace_turn_root_span(
    payload: Mapping,
    turn_id: str,
    project_id: str,
    span_id: str,
    span_status: str,
    ts_ms: object,
    duration_ms: object,
    finished_at_ms: object,
    title: str,
    pool: str | None,
    usage: object,
    cost_est: object,
    is_call: bool,
    attempt_count: int,
) -> dict:
    span = {
        "span_id": span_id,
        "node_id": span_id,
        "track_id": "mobile_turns",
        "source_kind": "mobile_turn",
        "source_record_id": turn_id,
        "project_id": project_id,
        "status": span_status,
        "ts_ms": ts_ms,
        "duration_ms": duration_ms,
        "label": title,
        "is_model_call": is_call,
        "pool": pool,
        "configured_model": (
            _text(payload.get("frozen_model_id"))
            or _text(payload.get("configured_model"))
        ),
        "selected_model": (
            _text(payload.get("selected_model"))
            or _text(payload.get("frozen_model_id"))
        ),
        "observed_model_id": _text(payload.get("observed_model_id")),
        "token_usage": usage,
        "cost_estimate": cost_est,
        "scheduling_decision": {
            "reason_code": (
                _text(payload.get("stall_reason"))
                or _text(payload.get("pause_reason"))
            ),
            "pool": pool,
            "escalation_level": None,
        },
        "raw_detail": {
            "error_code": payload.get("error_code"),
            "attempt_count": attempt_count if attempt_count else None,
        },
    }
    if finished_at_ms is not None:
        span["finished_ts_ms"] = finished_at_ms
    return span


def _trace_turn_store_task(
    payload: Mapping,
    turn_id: str,
    root: Path,
    store_dir: Path,
    project_id: str,
    diag: dict,
    *,
    pricing_table: Mapping | None = None,
    prior: Mapping | None = None,
) -> dict:
    parent_binding = _trace_turn_parent_binding(payload)
    raw_state = (_text(payload.get("status")) or "").lower()
    started_at_ms = _trace_turn_time_ms(payload.get("started_at"))
    status, finished_at_ms, term_src = _trace_turn_status_and_finish(payload, raw_state, started_at_ms)
    if raw_state == "running" and status == "unknown" and _trace_turn_has_valid_running_lease(
        payload, root, store_dir, project_id
    ):
        status = "running"
    salt = f"{project_id}:turn-store"
    task_key = _trace_opaque_key("task", f"{project_id}:{turn_id}", salt)
    run_version = _trace_opaque_key("run", f"{project_id}:{turn_id}", salt)
    ts_ms = started_at_ms if started_at_ms is not None else finished_at_ms
    duration_ms = (
        max(0, finished_at_ms - started_at_ms)
        if finished_at_ms is not None and started_at_ms is not None
        else None
    )
    span_status = _mobile_status(status if status != "succeeded" else "completed")
    span_id = f"turn:{turn_id}"
    title = _clean_display_title_text(payload.get("title")) or f"Turn {turn_id}"
    attempts = _mobile_attempt_entries(payload)
    pool = (
        _text(payload.get("selected_pool"))
        or _text(payload.get("preferred_pool"))
    )
    if attempts:
        usage, cost_est, _costs = _mobile_turn_summary(
            attempts, pricing_table, prior)
        is_call = False
        attempt_spans = _mobile_attempt_spans(
            payload, turn_id, 0, project_id, pricing_table, prior)
        edges = _trace_mobile_task_edges(turn_id, attempts)
    else:
        usage = (
            payload.get("token_usage")
            if isinstance(payload.get("token_usage"), Mapping) else None
        )
        cost_est = _mobile_single_cost(payload, pool, pricing_table, prior)
        is_call = _mobile_is_model_call(payload, span_status)
        attempt_spans = []
        edges = []
    root_span = _trace_turn_root_span(
        payload, turn_id, project_id, span_id, span_status, ts_ms,
        duration_ms, finished_at_ms, title, pool, usage, cost_est,
        is_call, len(attempts))
    return {
        "task_key": task_key,
        "run_version": run_version,
        "title": title,
        "status": status,
        "started_at_ms": started_at_ms,
        "finished_at_ms": finished_at_ms,
        "terminal_source": term_src,
        "source_kind": "mobile_turn",
        "_parent": parent_binding,
        "spans": [root_span] + attempt_spans,
        "edges": edges,
        "by_source": {"mobile_turns": diag},
    }
