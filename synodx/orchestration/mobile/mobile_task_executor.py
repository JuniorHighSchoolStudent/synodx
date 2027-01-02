"""Load, select, prompt, and run declarative mobile-turn executors."""
from __future__ import annotations
import tempfile, threading, time
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_ledger import (
    detect_quota_or_billing_fault,
    invalidate_from_outcome,
    is_quota_or_billing_fault_reason,
    launch_failure_outcome,
    mark_stale,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    mark_project_model_quota,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, effective_entry, evaluate_semantic_state, expand_policy_flag_argv, resolve_entry_for_mode, semantic_failure_patterns, validate_host_hook_isolation, validate_mode_overrides, validate_readonly_tool_access, validate_work_approval_mode
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from synodx.telemetry.watchdog.headless_subprocess_watchdog import terminate_process_tree
from synodx.telemetry.watchdog.mobile_task_executor_process import _arm_telemetry, _finish_telemetry, _liveness_mode, _spawn, _stop_tree as _process_stop_tree, _wait_reason, launch_executor_process
from synodx.orchestration.mobile.mobile_task_executor_render import _expand_argv, build_turn_prompt, check_env_policy_conflicts, expand_executor_blocked_env_keys, expand_executor_env
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.mobile.mobile_executor_selection import _SPEC, resolve_turn_executors_path, load_turn_executors, _str_set, _named_model, _credit_multipliers, _tier_overrides, _probed_tiers, _effective_role, _cost_balance_mode, _public_prior, _pool_model_list, _binding_for_role, _binding_matches, _model_tier, _global_excluded, _exec_tier_ok, _uses_model_slot, _candidate_list, resolve_pool_model, _with_resolved_model, _annotate_cost, _command_ready, _resolve_turn_mode_entry, _eligible, _credit_keys, _exhausted_models, select_turn_executor
from synodx.orchestration.mobile.mobile_executor_outcomes import _ACP_TOOL_COUNTERS, _ACP_PATH_LISTS, _STREAM_EVENT_TYPES, _HEARTBEAT_LINE_RE, _TRANSIENT_CAPACITY_RE, _STREAM_OK_STATUSES, _STREAM_FAULT_TEXT_KEYS, _fragment, _message_text, _jsonl_text, _reply_text, _annotate_transient_capacity_fault, _try_json_dict, _parse_json_frames, _extract_observed_model, _layer_has_stream_error, _frame_reply_text, _extract_stream_terminal_fault, _is_stream_terminal_error, _stream_delta_fallback, _json_response_outcome, _validate_acp_telemetry, _acp_envelope_outcome, _outcome, _positive
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import record_watched_finish, record_watched_start

def _stop_tree(proc, graceful_sec: float = 3.0) -> tuple[bool, bool]:
    return _process_stop_tree(proc, graceful_sec=graceful_sec, terminate_fn=terminate_process_tree)
def _launch(executor, argv, project_root, prompt_text, cancel_event, started, timeout, idle, watched,
            *, lease_fence_fn=None, child_process_hook=None, attempt_launch_record=None):
    seam = require_replay_seam_or_none("io.cli.mobile_launch")
    if seam is not None:
        output_file = watched[2] if isinstance(watched, (tuple, list)) and len(watched) > 2 else None
        return seam.intercept_cli_launch(executor, argv, Path(project_root), output_file)
    return launch_executor_process(
        executor, argv, project_root, prompt_text, cancel_event, started, timeout, idle, watched,
        lease_fence_fn=lease_fence_fn, child_process_hook=child_process_hook,
        attempt_launch_record=attempt_launch_record,
        spawn_fn=_spawn, wait_fn=_wait_reason, stop_tree_fn=_stop_tree,
        arm_fn=_arm_telemetry, finish_fn=_finish_telemetry)
def sync_runtime_quota_exhaustion(project_root, pool_id: str, model_id: str,
                                  reason: str | None, outcome: Mapping | None,
                                  now_ts: int, *, semantic_state: str | None = None) -> None:
    """Best-effort seal project matrix hard-quota state on billing/quota exhaustion."""
    if not pool_id or not model_id:
        return
    if pool_id.lower() == "unknown" or model_id.lower() == "unknown":
        return
    matched = (is_quota_or_billing_fault_reason(reason)
               or detect_quota_or_billing_fault(outcome, semantic_state) is not None)
    if not matched:
        return
    try:
        root = Path(project_root)
        record = (outcome or {}).get("upstream_error") or {}
        scope = "pool" if record.get("scope") in ("account", "pool") else "model"
        row = mark_project_model_quota(
            root, pool_id, model_id, quota_exhausted=True,
            source="runtime_failure", now_ts=now_ts, pool_wide=scope == "pool")
        if isinstance(outcome, dict):
            outcome["quota_isolation"] = dict(pool=pool_id, model=model_id, scope=scope,
                state="blocked" if row.get("quota_exhausted") is True else "superseded")
    except (ProjectCapabilityMatrixError, OSError, ValueError, TypeError, AttributeError):
        if isinstance(outcome, dict):
            outcome["quota_isolation"] = dict(pool=pool_id, model=model_id, state="persistence_failed")


_sync_runtime_quota_exhaustion = sync_runtime_quota_exhaustion


def _invalidate_evidence(evidence_policy, executor: dict, outcome: dict, project_root,
                         now_ts=None, *, invalidation_tier: str | None = None) -> dict | None:
    """Failure-driven stale marking, hook errors never change executor semantics."""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    pool_id = str(executor.get("pool") or "").strip()
    expected_model = str(executor.get("resolved_model") or executor.get("model_id") or "").strip()
    sem_state = None
    if isinstance(outcome, Mapping) and outcome.get("ok") is True:
        try:
            if evaluate_semantic_state(outcome, semantic_failure_patterns(executor)) == "semantic_error":
                sem_state = "semantic_error"
        except DispatchProfileError:
            sem_state = None
    inv = invalidate_from_outcome(
        project_root, pool=executor.get("pool"),
        model=executor.get("resolved_model") or executor.get("model_id"),
        outcome=outcome, policy=evidence_policy, now_ts=ts,
        semantic_state=sem_state, evidence_tier=invalidation_tier)
    observed = str(outcome.get("observed_model_id") or "").strip()
    if isinstance(evidence_policy, Mapping) and (not observed or expected_model == observed):
        _sync_runtime_quota_exhaustion(
            project_root, pool_id, expected_model,
            inv.get("reason") if isinstance(inv, Mapping) else None,
            outcome, ts, semantic_state=sem_state)
    if inv is not None:
        return inv
    if not (isinstance(evidence_policy, Mapping) and isinstance(outcome, Mapping)):
        return None
    if (pool_id and expected_model and observed
            and pool_id.lower() != "unknown"
            and expected_model.lower() != "unknown"
            and observed != expected_model):
        try:
            result = mark_stale(
                Path(project_root), pool=pool_id, model=expected_model,
                reason=f"failure:observed_model_mismatch:{observed}",
                now_ts=ts, evidence_tier=invalidation_tier)
        except (OSError, ValueError, TypeError):
            return None
        return {**result, "invalidated": True, "attempted": True}
    return None
def _format_invalidation(inv: Mapping) -> dict:
    """Public receipt shape for an L4 evidence invalidation result."""
    formatted = {
        'invalidated': bool(inv.get('invalidated', True)),
        'attempted': bool(inv.get('attempted', True)),
        'reason': inv.get('reason'),
        'marked_at': inv.get('marked_at'),
    }
    if inv.get('error'):
        formatted['error'] = inv['error']
    return formatted
def _infer_runtime_mode(executor: Mapping) -> str | None:
    for key in ("mode", "_invoked_mode"):
        value = executor.get(key)
        if value in ("ask", "work"):
            return value
    modes = executor.get("modes")
    if not isinstance(modes, (list, tuple)):
        return None
    found: list[str] = []
    for item in modes:
        if isinstance(item, str) and item.strip() in ("ask", "work") and item.strip() not in found:
            found.append(item.strip())
    return found[0] if len(found) == 1 else None
def _resolve_runtime_executor(executor: Mapping) -> dict:
    validate_mode_overrides(executor)
    if isinstance(executor.get("mode_overrides"), Mapping):
        mode = _infer_runtime_mode(executor)
        if mode is None:
            raise DispatchProfileError("mode_override_ambiguous")
        view = resolve_entry_for_mode(executor, mode)
        if view is None:
            raise DispatchProfileError("mode_override_unsupported")
        view, _ = effective_entry(view)
        view.pop("mode_overrides", None)
        view["mode"] = mode
        for key in ("resolved_model", "frozen_effort", "resolved_effort"):
            if key in executor:
                view[key] = executor[key]
        return view
    if executor.get("_non_interactive_applied") is not True:
        try:
            view, _ = effective_entry(executor)
        except DispatchProfileError:
            return dict(executor)
        return view
    return dict(executor)
def _infer_invalidation_tier(executor: Mapping, explicit_tier: str | None) -> str | None:
    if explicit_tier is not None:
        return explicit_tier
    if not isinstance(executor, Mapping):
        return None
    mode = executor.get("mode") or executor.get("_invoked_mode")
    if mode == "ask":
        return "verified_readonly_invocation"
    if mode == "work" and executor.get("declared_readonly") is not True:
        return "verified_isolated_write"
    modes = executor.get("modes")
    norm: set[str] | None = None
    if isinstance(modes, (list, tuple)):
        norm = {m.strip() for m in modes if isinstance(m, str) and m.strip()}
        if norm == {"ask"}:
            return "verified_readonly_invocation"
        if norm == {"work"} and executor.get("declared_readonly") is not True:
            return "verified_isolated_write"
    if executor.get("declared_readonly") is True and (norm is None or "work" not in norm):
        return "verified_readonly_invocation"
    return None
def _recheck_runtime_boundary(executor: Mapping) -> None:
    mode = executor.get("mode")
    runtime_mode = mode if mode in ("ask", "work") else None
    validate_host_hook_isolation(executor, mode=runtime_mode)
    if runtime_mode == "work":
        validate_work_approval_mode(executor)
    elif runtime_mode == "ask":
        validate_readonly_tool_access(executor)
    else:
        validate_readonly_tool_access(executor)
        validate_work_approval_mode(executor)
def run_declarative_executor(executor: dict, prompt_text: str, project_root: Path, *,
                             cancel_event: threading.Event | None = None,
                             evidence_policy: dict | None = None,
                             frozen_prompt: str | None = None,
                             lease_fence_fn=None, child_process_hook=None,
                             attempt_launch_record: dict | None = None,
                             evidence_now_ts: int | None = None,
                             evidence_root: Path | None = None,
                             invalidation_tier: str | None = None) -> dict:
    executor = _resolve_runtime_executor(executor)
    eff_tier = _infer_invalidation_tier(executor, invalidation_tier)
    started = time.monotonic()
    timeout = runtime_timeout("MOBILE_WALL", explicit=executor.get("timeout_sec"))
    liveness_mode = _liveness_mode(executor)
    prompt_text = prompt_text if frozen_prompt is None else frozen_prompt
    raw_idle = executor.get("idle_timeout_sec")
    idle = None
    if liveness_mode != "wall_only":
        budget = runtime_timeout("MOBILE_IDLE", explicit=raw_idle)
        if raw_idle is not None or budget < timeout:
            idle = budget
    executor = {**executor, "liveness_mode": liveness_mode}
    inv_root = Path(evidence_root) if evidence_root is not None else Path(project_root)
    with tempfile.TemporaryDirectory(prefix="coop-turn-", ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        prompt_file, output_file = root / "prompt.md", root / "reply.txt"
        watched = (root / "stdout.txt", root / "stderr.txt", output_file)
        prompt_file.write_bytes(prompt_text.encode("utf-8"))
        output_file.write_text("", encoding="utf-8")
        _recheck_runtime_boundary(executor)
        resolved_env = expand_executor_env(executor, prompt_text, prompt_file, output_file,
                                           Path(project_root), turn_dir=root)
        resolved_blocked = expand_executor_blocked_env_keys(executor)
        check_env_policy_conflicts(resolved_env, resolved_blocked)
        argv = _expand_argv(executor, prompt_text, prompt_file, output_file, Path(project_root),
                            turn_dir=root)
        argv = expand_policy_flag_argv(
            argv, env=resolved_env, blocked_env_keys=resolved_blocked)
        if resolved_env is not None or resolved_blocked:
            executor = {**executor, "_resolved_env": resolved_env,
                        "_resolved_blocked_env_keys": resolved_blocked}
        try:
            extra = {key: value for key, value in (
                ("lease_fence_fn", lease_fence_fn),
                ("child_process_hook", child_process_hook),
                ("attempt_launch_record", attempt_launch_record)) if value is not None}
            packed = _launch(executor, argv, project_root, prompt_text, cancel_event, started, timeout, idle, watched, **extra)
        except OSError as exc:
            inv = _invalidate_evidence(evidence_policy, executor, launch_failure_outcome(), inv_root,
                                       now_ts=evidence_now_ts, invalidation_tier=eff_tier)
            if inv is not None:
                setattr(exc, 'evidence_invalidation', _format_invalidation(inv))
            raise
        outcome = packed if isinstance(packed, dict) else _outcome(*packed, executor, output_file)
    inv = _invalidate_evidence(evidence_policy, executor, outcome, inv_root,
                               now_ts=evidence_now_ts, invalidation_tier=eff_tier)
    if inv is not None:
        outcome['evidence_invalidation'] = _format_invalidation(inv)
    return outcome
run_turn_executor = run_declarative_executor
