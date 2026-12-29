"""Layer 6: CLI parity actions under ``synodx session`` for Desktop relay preflight and handshakes."""

from __future__ import annotations

import json
from pathlib import Path

from synodx.interfaces.remote.desktop_host_sync import sync_desktop_hosts
from synodx.interfaces.remote.desktop_plan_hook_runner import (
    SUPPORTED_DESKTOP_HOOK_HOSTS,
    run_desktop_plan_hook_from_io,
)
from synodx.interfaces.remote.mcp_handshake_tools import (
    tool_handshake_inbox,
    tool_handshake_offer,
    tool_handshake_transition,
    tool_handshake_wait,
    tool_session_preflight,
    tool_session_register,
    tool_session_rotate,
)

DESKTOP_SESSION_ACTIONS = frozenset({
    "desktop-preflight",
    "desktop-register",
    "desktop-rotate",
    "desktop-hook",
    "host-sync",
    "handshake-offer",
    "handshake-inbox",
    "handshake-transition",
    "handshake-wait",
})


def _csv_list(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _load_json_file(path: Path | None):
    if path is None:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def register_desktop_collab_session_actions(actions) -> None:
    """Attach MCP-equivalent Desktop session & handshake sub-actions to ``synodx session``."""
    pre = actions.add_parser("desktop-preflight")
    pre.add_argument("--project", type=Path, required=True)
    pre.add_argument("--caller-session-id")
    pre.add_argument("--caller-native-session-id")
    pre.add_argument("--write-set")
    pre.add_argument("--host-conversations-file", type=Path)
    pre.add_argument("--caller-idle", action="store_true")
    pre.add_argument("--output", type=Path)

    reg = actions.add_parser("desktop-register")
    reg.add_argument("--project", type=Path, required=True)
    reg.add_argument("--session-id", required=True)
    reg.add_argument("--pool", required=True)
    reg.add_argument("--model", required=True)
    reg.add_argument("--interaction-mode")
    reg.add_argument("--permission-set")
    reg.add_argument("--declared-family")
    reg.add_argument("--revision")
    reg.add_argument("--native-session-id")
    reg.add_argument("--handoff-grant-token")
    reg.add_argument("--output", type=Path)

    rot = actions.add_parser("desktop-rotate")
    rot.add_argument("--project", type=Path, required=True)
    rot.add_argument("--old-session-id", required=True)
    rot.add_argument("--rotation-auth-token", required=True)
    rot.add_argument("--idempotency-key", required=True)
    rot.add_argument("--handoff-summary", required=True)
    rot.add_argument("--writer-stopped-attested", action="store_true")
    rot.add_argument("--expected-revisions-json")
    rot.add_argument("--output", type=Path)

    off = actions.add_parser("handshake-offer")
    off.add_argument("--project", type=Path, required=True)
    off.add_argument("--spec", type=Path, required=True)
    off.add_argument("--output", type=Path)

    inb = actions.add_parser("handshake-inbox")
    inb.add_argument("--project", type=Path, required=True)
    inb.add_argument("--to-role")
    inb.add_argument("--state")
    inb.add_argument("--kind")
    inb.add_argument("--target-interaction-mode")
    inb.add_argument("--trellis-task")
    inb.add_argument("--wp-id")
    inb.add_argument("--exclude-family")
    inb.add_argument("--include-terminal", action="store_true")
    inb.add_argument("--limit", type=int, default=50)
    inb.add_argument("--output", type=Path)

    trn = actions.add_parser("handshake-transition")
    trn.add_argument("--project", type=Path, required=True)
    trn.add_argument("--spec", type=Path, required=True)
    trn.add_argument("--output", type=Path)

    wat = actions.add_parser("handshake-wait")
    wat.add_argument("--project", type=Path, required=True)
    wat.add_argument("--after-seq", type=int, default=0)
    wat.add_argument("--handshake-id")
    wat.add_argument("--target-states")
    wat.add_argument("--event-types")
    wat.add_argument("--actor-session-id")
    wat.add_argument("--wait-for-quiescent-writes", action="store_true")
    wat.add_argument("--watch-pid", type=int)
    wat.add_argument("--watch-pid-create-time-ns", type=int)
    wat.add_argument("--timeout-sec", type=float, default=120.0)
    wat.add_argument("--poll-interval-sec", type=float, default=0.2)
    wat.add_argument("--output", type=Path)

    hk = actions.add_parser("desktop-hook")
    hk.add_argument("--host", choices=SUPPORTED_DESKTOP_HOOK_HOSTS, required=True)
    hk.add_argument("--payload-json")
    hk.add_argument("--output", type=Path)

    hs = actions.add_parser("host-sync")
    hs.add_argument("--home", type=Path)
    hs.add_argument("--python-exe")
    hs.add_argument("--hosts", default="antigravity,codex,claude")
    hs.add_argument("--dry-run", action="store_true")
    hs.add_argument("--output", type=Path)


def _compact_args(mapping: dict) -> dict:
    return {k: v for k, v in mapping.items() if v is not None}


def execute_desktop_collab_session_action(args) -> dict:
    """Dispatch CLI sub-action through the exact same closed-schema handlers as stdio MCP."""
    act = args.session_action
    if act == "desktop-hook":
        return run_desktop_plan_hook_from_io(args.host, payload_json=args.payload_json)
    if act == "host-sync":
        hosts = _csv_list(args.hosts) or list(SUPPORTED_DESKTOP_HOOK_HOSTS)
        return sync_desktop_hosts(
            home_dir=args.home, python_exe=args.python_exe,
            hosts=hosts, dry_run=bool(args.dry_run),
        )
    root = Path(args.project)
    if act == "desktop-preflight":
        payload = _compact_args({
            "caller_session_id": args.caller_session_id,
            "caller_native_session_id": args.caller_native_session_id,
            "target_write_set": _csv_list(args.write_set),
            "host_conversations": _load_json_file(args.host_conversations_file),
            "caller_is_running": not bool(args.caller_idle),
        })
        return tool_session_preflight(root, None, None, payload)
    if act == "desktop-register":
        payload = _compact_args({
            "session_id": args.session_id, "pool": args.pool, "model": args.model,
            "interaction_mode": args.interaction_mode, "permission_set": args.permission_set,
            "declared_family": args.declared_family, "revision": args.revision,
            "native_session_id": args.native_session_id,
            "handoff_grant_token": args.handoff_grant_token,
        })
        return tool_session_register(root, None, None, payload)
    if act == "desktop-rotate":
        revs = json.loads(args.expected_revisions_json) if args.expected_revisions_json else None
        payload = _compact_args({
            "old_session_id": args.old_session_id,
            "rotation_auth_token": args.rotation_auth_token,
            "idempotency_key": args.idempotency_key,
            "handoff_summary": args.handoff_summary,
            "writer_stopped_attested": bool(args.writer_stopped_attested),
            "expected_handshake_revisions": revs,
        })
        return tool_session_rotate(root, None, None, payload)
    if act == "handshake-inbox":
        payload = _compact_args({
            "to_role": args.to_role, "state": args.state, "kind": args.kind,
            "target_interaction_mode": args.target_interaction_mode,
            "trellis_task": args.trellis_task, "wp_id": args.wp_id,
            "exclude_family": args.exclude_family,
            "include_terminal": bool(args.include_terminal), "limit": args.limit,
        })
        return tool_handshake_inbox(root, None, None, payload)
    if act == "handshake-wait":
        payload = _compact_args({
            "after_seq": args.after_seq,
            "handshake_id": args.handshake_id,
            "target_states": _csv_list(args.target_states),
            "event_types": _csv_list(args.event_types),
            "actor_session_id": args.actor_session_id,
            "wait_for_quiescent_writes": bool(args.wait_for_quiescent_writes),
            "watch_pid": args.watch_pid,
            "watch_pid_create_time_ns": args.watch_pid_create_time_ns,
            "timeout_sec": args.timeout_sec,
            "poll_interval_sec": args.poll_interval_sec,
        })
        return tool_handshake_wait(root, None, None, payload)
    spec = _load_json_file(args.spec)
    if not isinstance(spec, dict):
        raise ValueError("expected a JSON object in --spec")
    if act == "handshake-offer":
        return tool_handshake_offer(root, None, None, spec)
    return tool_handshake_transition(root, None, None, spec)
