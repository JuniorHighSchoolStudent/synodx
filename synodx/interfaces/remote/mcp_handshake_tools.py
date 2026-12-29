"""Layer 6: Closed-schema stdio MCP tools for Desktop sessions, anti-rot relay, Trellis, and handshakes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.remote.mcp_orchestration_tools import strict_silence_stdout_and_fd1
from synodx.orchestration.sessions.desktop_handshake_service import (
    list_handshake_inbox,
    offer_handshake,
    register_desktop_session,
    rotate_desktop_session,
    transition_handshake,
)
from synodx.orchestration.sessions.desktop_session_preflight import (
    inspect_desktop_session_preflight,
)
from synodx.orchestration.sessions.handshake_wait_service import (
    wait_for_handshake_confirmation,
)
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.quorum.role_handshake_policy import (
    DEFAULT_HANDSHAKE_TTL_SEC,
    WRITABLE_HANDSHAKE_KINDS,
    RoleHandshakePolicyError,
)
from synodx.telemetry.bootstrap.trellis_dispatch_context import (
    build_trellis_dispatch_context,
    load_trellis_package_snapshot,
    resolve_trellis_package,
)
from synodx.telemetry.bootstrap.trellis_progress_projector import (
    project_trellis_task_progress,
)

_COMMON_KEYS = frozenset({"project_root", "project_id"})
_PRESSURE_KEYS = frozenset({"observed_context_ratio", "observed_request_bytes"})
_SESSION_REGISTER_KEYS = _COMMON_KEYS | _PRESSURE_KEYS | frozenset({
    "session_id", "pool", "model", "interaction_mode", "permission_set",
    "declared_family", "revision", "native_session_id", "handoff_grant_token",
})
_SESSION_ROTATE_KEYS = _COMMON_KEYS | _PRESSURE_KEYS | frozenset({
    "old_session_id", "rotation_auth_token", "idempotency_key", "handoff_summary",
    "writer_stopped_attested", "expected_handshake_revisions", "artifact_refs",
})
_SESSION_PREFLIGHT_KEYS = _COMMON_KEYS | frozenset({
    "caller_session_id", "caller_native_session_id", "target_write_set",
    "host_conversations", "caller_is_running",
})
_TRELLIS_STATUS_KEYS = _COMMON_KEYS | frozenset({"trellis_task"})
_OFFER_KEYS = _COMMON_KEYS | _PRESSURE_KEYS | frozenset({
    "kind", "from_session_id", "to_role", "idempotency_key", "summary",
    "input_baseline_revision", "target_interaction_mode", "write_set",
    "target_paths", "trellis_task", "wp_id", "tainted_author_families",
    "required_capabilities", "artifact_refs", "ttl_seconds",
    "supersedes_handshake_id", "plan_approval_receipt_path", "plan_id",
})
_INBOX_KEYS = _COMMON_KEYS | frozenset({
    "to_role", "state", "kind", "target_interaction_mode", "trellis_task",
    "wp_id", "exclude_family", "include_terminal", "limit",
})
_TRANSITION_KEYS = _COMMON_KEYS | _PRESSURE_KEYS | frozenset({
    "handshake_id", "action", "actor_session_id", "expected_revision",
    "actor_role", "question", "question_id", "supplied_input",
    "output_snapshot_sha256", "artifact_refs", "verdict", "response_notes",
    "verified_input_revision", "review_receipt_path", "writer_stopped_attested",
})
_WAIT_KEYS = _COMMON_KEYS | frozenset({
    "after_seq", "handshake_id", "target_states", "event_types",
    "actor_session_id", "wait_for_quiescent_writes", "watch_pid",
    "watch_pid_create_time_ns", "timeout_sec", "poll_interval_sec",
})


def _enforce_closed_args(args: Mapping, allowed: frozenset[str]) -> None:
    unknown = sorted(str(k) for k in args.keys() if k not in allowed)
    if unknown:
        raise RoleHandshakePolicyError("unknown_mcp_argument", ",".join(unknown))


def _require_bool(args: Mapping, key: str, default: bool, code: str) -> bool:
    val = args.get(key, default)
    if not isinstance(val, bool):
        raise RoleHandshakePolicyError(code)
    return val


def tool_session_register(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _SESSION_REGISTER_KEYS)
    with strict_silence_stdout_and_fd1():
        return register_desktop_session(
            Path(project_root),
            session_id=str(args.get("session_id") or ""),
            pool=str(args.get("pool") or ""),
            model=str(args.get("model") or ""),
            interaction_mode=args.get("interaction_mode"),
            permission_set=args.get("permission_set"),
            declared_family=args.get("declared_family"),
            revision=args.get("revision"),
            native_session_id=args.get("native_session_id"),
            handoff_grant_token=args.get("handoff_grant_token"),
            observed_context_ratio=args.get("observed_context_ratio"),
            observed_request_bytes=args.get("observed_request_bytes"),
            global_config_path=global_path,
            project_config_path=project_path,
        )


def tool_session_preflight(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _SESSION_PREFLIGHT_KEYS)
    running = _require_bool(args, "caller_is_running", True, "invalid_caller_is_running")
    with strict_silence_stdout_and_fd1():
        return inspect_desktop_session_preflight(
            Path(project_root),
            caller_session_id=args.get("caller_session_id"),
            caller_native_session_id=args.get("caller_native_session_id"),
            target_write_set=args.get("target_write_set"),
            host_conversations=args.get("host_conversations"),
            caller_is_running=running,
            global_config_path=global_path,
            project_config_path=project_path,
        )


def tool_session_rotate(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _SESSION_ROTATE_KEYS)
    stopped = _require_bool(args, "writer_stopped_attested", False, "invalid_writer_stopped_attested")
    revs = args.get("expected_handshake_revisions")
    if revs is not None and (not isinstance(revs, Mapping) or any(isinstance(v, bool) or not isinstance(v, int) for v in revs.values())):
        raise RoleHandshakePolicyError("invalid_expected_handshake_revisions")
    with strict_silence_stdout_and_fd1():
        return rotate_desktop_session(
            Path(project_root),
            old_session_id=str(args.get("old_session_id") or ""),
            rotation_auth_token=args.get("rotation_auth_token"),
            idempotency_key=str(args.get("idempotency_key") or ""),
            handoff_summary=str(args.get("handoff_summary") or ""),
            actor_is_owner=False,
            writer_stopped_attested=stopped,
            expected_handshake_revisions=revs,
            artifact_refs=args.get("artifact_refs"),
            observed_context_ratio=args.get("observed_context_ratio"),
            observed_request_bytes=args.get("observed_request_bytes"),
            global_config_path=global_path,
            project_config_path=project_path,
        )


def _build_trellis_pin(
    project_root: Path, effective: Mapping, trellis_task: str | None, wp_id: str | None,
) -> dict | None:
    if trellis_task is None and wp_id is None:
        return None
    if not (isinstance(trellis_task, str) and trellis_task.strip()
            and isinstance(wp_id, str) and wp_id.strip()):
        raise RoleHandshakePolicyError("trellis_task_and_wp_id_must_pair")
    t_id, w_id = trellis_task.strip(), wp_id.strip()
    ctx = build_trellis_dispatch_context(project_root, effective, role_kind="all", trellis_task=t_id)
    snap = load_trellis_package_snapshot(project_root, effective, t_id, context=ctx)
    pkg = resolve_trellis_package(snap, w_id)
    spec_refs = sorted(
        (
            {"path": r["path"], "sha256": r["sha256"]}
            for r in (ctx.get("refs") or ())
            if isinstance(r, Mapping) and str(r.get("path") or "").startswith(".trellis/spec/")
        ),
        key=lambda r: r["path"],
    )
    hasher = hashlib.sha256()
    for ref in spec_refs:
        hasher.update(f"{ref['path']}:{ref['sha256']}\n".encode("utf-8"))
    manifest_bytes = int(
        next(
            (r["size_bytes"] for r in (ctx.get("refs") or ()) if r.get("path") == snap["manifest_path"]),
            (project_root / snap["manifest_path"]).stat().st_size,
        )
    )
    return {
        "trellis_task": snap["task_id"], "wp_id": pkg["wp_id"],
        "manifest_path": snap["manifest_path"], "manifest_sha256": snap["manifest_sha256"],
        "manifest_bytes": manifest_bytes, "spec_refs": spec_refs,
        "spec_context_sha256": hasher.hexdigest(), "package_write_set": list(pkg["write_set"]),
    }


def tool_trellis_status(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _TRELLIS_STATUS_KEYS)
    with strict_silence_stdout_and_fd1():
        eff = load_effective_config(
            project_root, global_config_path=global_path, project_config_path=project_path
        )["effective"]
        task = args.get("trellis_task")
        if task is not None and (not isinstance(task, str) or not task.strip()):
            raise RoleHandshakePolicyError("invalid_trellis_task_id")
        return project_trellis_task_progress(
            Path(project_root), trellis_task=task.strip() if isinstance(task, str) else None,
            effective_config=eff,
        )


def tool_handshake_offer(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _OFFER_KEYS)
    with strict_silence_stdout_and_fd1():
        root = Path(project_root)
        eff = load_effective_config(
            root, global_config_path=global_path, project_config_path=project_path
        )["effective"]
        kind = str(args.get("kind") or "")
        if str(eff.get("mode")) == "observe" and kind in WRITABLE_HANDSHAKE_KINDS:
            raise RoleHandshakePolicyError("project_observe_only")
        pin = _build_trellis_pin(root, eff, args.get("trellis_task"), args.get("wp_id"))
        ws = args.get("write_set")
        if ws is None and pin is not None and kind != "review_request":
            ws = pin["package_write_set"]
        ttl = DEFAULT_HANDSHAKE_TTL_SEC if args.get("ttl_seconds") is None else args.get("ttl_seconds")
        return offer_handshake(
            root, kind=kind, from_session_id=str(args.get("from_session_id") or ""),
            to_role=str(args.get("to_role") or ""), idempotency_key=str(args.get("idempotency_key") or ""),
            summary=str(args.get("summary") or ""), input_baseline_revision=str(args.get("input_baseline_revision") or ""),
            target_interaction_mode=args.get("target_interaction_mode"), write_set=ws,
            target_paths=args.get("target_paths"), trellis_pin=pin,
            tainted_author_families=args.get("tainted_author_families"),
            required_capabilities=args.get("required_capabilities"),
            artifact_refs=args.get("artifact_refs"), ttl_seconds=ttl,
            supersedes_handshake_id=args.get("supersedes_handshake_id"),
            plan_approval_receipt_path=args.get("plan_approval_receipt_path"),
            plan_id=args.get("plan_id"),
            observed_context_ratio=args.get("observed_context_ratio"),
            observed_request_bytes=args.get("observed_request_bytes"),
            global_config_path=global_path, project_config_path=project_path,
        )


def tool_handshake_inbox(project_root: Path, _global_path, _project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _INBOX_KEYS)
    inc_term = _require_bool(args, "include_terminal", False, "invalid_include_terminal")
    with strict_silence_stdout_and_fd1():
        limit = 50 if args.get("limit") is None else args.get("limit")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise RoleHandshakePolicyError("invalid_inbox_limit")
        return list_handshake_inbox(
            Path(project_root), to_role=args.get("to_role"), state=args.get("state"),
            kind=args.get("kind"), target_interaction_mode=args.get("target_interaction_mode"),
            trellis_task=args.get("trellis_task"), wp_id=args.get("wp_id"),
            exclude_family=args.get("exclude_family"),
            include_terminal=inc_term, limit=limit,
        )


def tool_handshake_transition(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _TRANSITION_KEYS)
    stopped = _require_bool(args, "writer_stopped_attested", False, "invalid_writer_stopped_attested")
    with strict_silence_stdout_and_fd1():
        return transition_handshake(
            Path(project_root), handshake_id=str(args.get("handshake_id") or ""),
            action=str(args.get("action") or ""), actor_session_id=str(args.get("actor_session_id") or ""),
            expected_revision=args.get("expected_revision"), actor_role=args.get("actor_role"),
            actor_is_owner=False, question=args.get("question"), question_id=args.get("question_id"),
            supplied_input=args.get("supplied_input"), output_snapshot_sha256=args.get("output_snapshot_sha256"),
            artifact_refs=args.get("artifact_refs"), verdict=args.get("verdict"),
            response_notes=str(args.get("response_notes") or ""),
            verified_input_revision=args.get("verified_input_revision"),
            review_receipt_path=args.get("review_receipt_path"),
            writer_stopped_attested=stopped,
            observed_context_ratio=args.get("observed_context_ratio"),
            observed_request_bytes=args.get("observed_request_bytes"),
            global_config_path=global_path, project_config_path=project_path,
        )


def tool_handshake_wait(project_root: Path, _global_path, _project_path, args: Mapping) -> dict:
    _enforce_closed_args(args, _WAIT_KEYS)
    quiescent = _require_bool(
        args, "wait_for_quiescent_writes", False, "invalid_wait_for_quiescent_writes"
    )
    after_seq = 0 if args.get("after_seq") is None else args.get("after_seq")
    timeout_sec = 30.0 if args.get("timeout_sec") is None else args.get("timeout_sec")
    poll_sec = 0.2 if args.get("poll_interval_sec") is None else args.get("poll_interval_sec")
    with strict_silence_stdout_and_fd1():
        return wait_for_handshake_confirmation(
            Path(project_root),
            after_seq=after_seq,
            handshake_id=args.get("handshake_id"),
            target_states=args.get("target_states"),
            event_types=args.get("event_types"),
            actor_session_id=args.get("actor_session_id"),
            wait_for_quiescent_writes=quiescent,
            watch_pid=args.get("watch_pid"),
            watch_pid_create_time_ns=args.get("watch_pid_create_time_ns"),
            timeout_sec=timeout_sec,
            poll_interval_sec=poll_sec,
        )
