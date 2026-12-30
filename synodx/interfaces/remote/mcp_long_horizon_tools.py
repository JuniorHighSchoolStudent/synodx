"""Layer 6: MCP tools for long-horizon handoff packs, session chains, and lookback audits."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.sessions.handoff_pack_service import emit_handoff_pack
from synodx.orchestration.sessions.session_chain_service import (
    arm_session_chain,
    watch_session_chain_once,
)
from synodx.telemetry.bootstrap.lookback_plugin import run_long_horizon_lookback


def tool_handoff_pack(project_root: Path, global_path: Path | None,
                      project_path: Path | None, args: Mapping) -> dict:
    """Emit and persist a canonical ``handoff-pack/1`` document."""
    return emit_handoff_pack(
        project_root,
        kind=str(args.get("kind") or "handoff_continuation"),
        to_role=str(args.get("to_role") or "implementer"),
        summary=str(args.get("summary") or ""),
        write_set=list(args.get("write_set") or ()),
        tainted_author_families=list(args.get("tainted_author_families") or ()),
        artifact_refs=list(args.get("artifact_refs") or ()),
        stage_exit_predicates=list(args.get("stage_exit_predicates") or ()),
        trellis_pin=args.get("trellis_pin") if isinstance(args.get("trellis_pin"), Mapping) else None,
        handshake_id=args.get("handshake_id"),
        idempotency_key=args.get("idempotency_key"),
        baseline_commit=args.get("baseline_commit"),
        global_config_path=global_path,
        project_config_path=project_path,
    )


def tool_session_chain_arm(project_root: Path, global_path: Path | None,
                           project_path: Path | None, args: Mapping) -> dict:
    """Arm an idempotent ``session-chain/1`` continuation contract."""
    return arm_session_chain(
        project_root,
        upstream_handshake_id=str(args.get("upstream_handshake_id") or ""),
        target_to_role=str(args.get("target_to_role") or "implementer"),
        summary=str(args.get("summary") or ""),
        write_set=list(args.get("write_set") or ()),
        tainted_author_families=list(args.get("tainted_author_families") or ()),
        stage_exit_predicates=list(args.get("stage_exit_predicates") or ()),
        hop=int(args.get("hop", 1)),
        max_chain_hops=int(args.get("max_chain_hops", 4)),
        ttl_sec=int(args.get("ttl_sec", 3600)),
        chain_id=args.get("chain_id"),
        host_adapter_id=args.get("host_adapter_id"),
        upstream_session_id=args.get("upstream_session_id"),
        global_config_path=global_path,
        project_config_path=project_path,
    )


def tool_session_chain_watch(project_root: Path, global_path: Path | None,
                             project_path: Path | None, args: Mapping) -> dict:
    """Bounded single-poll session-chain watcher (<= 300s)."""
    return watch_session_chain_once(
        project_root,
        str(args.get("chain_id") or ""),
        timeout_sec=float(args.get("timeout_sec", 30.0)),
        poll_interval_sec=float(args.get("poll_interval_sec", 0.2)),
        protocol_terminal=bool(args.get("protocol_terminal", False)),
        upstream_failed_or_blocked=bool(args.get("upstream_failed_or_blocked", False)),
        observed_predicates=args.get("observed_predicates") if isinstance(args.get("observed_predicates"), Mapping) else None,
        host_conversations=args.get("host_conversations"),
        require_host_idle=bool(args.get("require_host_idle", False)),
        held_write_claims=int(args.get("held_write_claims", 0)),
        fenced_write_claims=int(args.get("fenced_write_claims", 0)),
        active_attempts=int(args.get("active_attempts", 0)),
        quiet_elapsed_sec=float(args.get("quiet_elapsed_sec", 0.0)),
        quiet_window_sec=float(args.get("quiet_window_sec", 5.0)),
        global_config_path=global_path,
        project_config_path=project_path,
    )


def tool_lookback_audit(project_root: Path, global_path: Path | None,
                        project_path: Path | None, args: Mapping) -> dict:
    """Run read-only 5-axis ``builtin.long_horizon_lookback`` audit."""
    manifest = Path(args["manifest_path"]) if args.get("manifest_path") else None
    return run_long_horizon_lookback(
        project_root,
        mode=str(args.get("mode") or "fast"),
        manifest_path=manifest,
        global_config_path=global_path,
        project_config_path=project_path,
        bootstrap_first_run=bool(args.get("bootstrap_first_run", False)),
        write_report=not bool(args.get("no_write", False)),
    )


def long_horizon_mcp_catalog(_schema) -> tuple:
    """Return MCP tool catalog tuples for Slice B/D/E long-horizon capabilities."""
    flag, text, obj, integer, number = (
        {"type": "boolean"}, {"type": "string"}, {"type": "object"},
        {"type": "integer"}, {"type": "number"},
    )
    strings, objs = (
        {"type": "array", "items": {"type": "string"}},
        {"type": "array", "items": {"type": "object"}},
    )
    kind = {"type": "string", "enum": ["handoff_continuation", "review_request", "session_summary"]}
    return (
        ("coop_handoff_pack", "Emit a canonical handoff-pack/1 continuation package and prompt.",
         _schema({
             "kind": kind, "to_role": text, "summary": text,
             "write_set": strings, "tainted_author_families": strings,
             "artifact_refs": objs, "stage_exit_predicates": objs,
             "trellis_pin": obj, "handshake_id": text,
             "idempotency_key": text, "baseline_commit": text,
         }, ("summary",)), tool_handoff_pack),
        ("coop_session_chain_arm", "Arm an idempotent session-chain/1 continuation contract (active mode only).",
         _schema({
             "upstream_handshake_id": text, "target_to_role": text, "summary": text,
             "write_set": strings, "tainted_author_families": strings,
             "stage_exit_predicates": objs, "hop": integer, "max_chain_hops": integer,
             "ttl_sec": integer, "chain_id": text, "host_adapter_id": text,
             "upstream_session_id": text,
         }, ("upstream_handshake_id", "summary")), tool_session_chain_arm),
        ("coop_session_chain_watch", "Perform a bounded single-poll (<=300s) quiescence check and CAS advance.",
         _schema({
             "chain_id": text, "timeout_sec": number, "poll_interval_sec": number,
             "protocol_terminal": flag, "upstream_failed_or_blocked": flag,
             "observed_predicates": obj, "host_conversations": objs,
             "require_host_idle": flag, "held_write_claims": integer,
             "fenced_write_claims": integer, "active_attempts": integer,
             "quiet_elapsed_sec": number, "quiet_window_sec": number,
         }, ("chain_id",)), tool_session_chain_watch),
        ("coop_lookback_audit", "Run read-only 5-axis long-horizon lookback and three-principles quality audit.",
         _schema({
             "mode": {"type": "string", "enum": ["fast", "full"]},
             "manifest_path": text, "bootstrap_first_run": flag, "no_write": flag,
         }), tool_lookback_audit),
    )
