"""Extracted submodule ``dashboard_fanout_helpers`` from ``dashboard_fanout_intent_routes.py``."""

from __future__ import annotations

import json
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import (
    AuthDenied,
    _reject as _reject_body,
    _selector as _selector_of,
)
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.orchestration.scheduler.fanout_confirmation_store import (
    cancel_staged_fanout,
    confirm_and_submit_fanout,
    list_staged_fanouts,
    stage_fanout_proposal,
)
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.orchestration.projects.project_capability_matrix import fallback_runtime_paths
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError
from synodx.orchestration.sessions.session_intent_consumer import (
    IntentConsumerError,
    consume_pending_session_intents,
)
from synodx.storage.ledgers.store_session_grants import (
    list_active_session_grants,
    revoke_session_grant,
)
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger


_STATUS = {
    "fanout_staged_not_found": 404, "session_grant_not_found": 404,
    "owner_required": 403, "fanout_item_revision_conflict": 409,
    "fanout_digest_mismatch": 409, "fanout_expired": 409,
    "fanout_cancelled": 409, "fanout_already_confirmed": 409,
    "scheduler_hub_unavailable": 503, "session_grant_corrupt": 500,
    "fanout_ledger_corrupt": 500, "payload_too_large": 413, "invalid_fanout_ttl": 400,
    "length_required": 411}


_ERRORS = (AuthDenied, DevicePairingError, ApprovalError, FanoutCoordinatorError,
           IntentConsumerError, LayeredConfigError, ValueError, OSError)


def _read_actor(handler) -> dict:
    from synodx.interfaces.dashboard.dashboard_scheduler_routes import _read_actor as read_actor
    return read_actor(handler)


def live_revision(project_root):
    from synodx.interfaces.dashboard.dashboard_scheduler_routes import live_revision as revision
    return revision(project_root)


def _guarded(handler, action):
    try:
        return action()
    except _ERRORS as error:
        code = getattr(error, "code", str(error))
        status = getattr(error, "status_code", None) or _STATUS.get(code, 400)
        _reject_body(handler, status, code)


def _owner_actor(handler) -> dict:
    actor = _read_actor(handler)
    if actor.get("role") != "owner":
        raise ApprovalError("owner_required", status_code=403)
    return actor


def _required_text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApprovalError(key + "_required", status_code=400)
    return value.strip()


def _state_root(handler) -> Path:
    return Path(handler.server.coop_state["root"])


def _state_base(root: Path) -> Path:
    return resolve_project_runtime_dir(root)


def _fanout_dir(handler) -> Path:
    configured = handler.server.coop_state.get("fanout_ledger_dir")
    return Path(configured) if configured else _state_base(_state_root(handler)) / "fanout"


def _session_ledger_path(handler) -> Path:
    configured = handler.server.coop_state.get("session_ledger_path")
    if configured:
        return Path(configured)
    return _state_base(_state_root(handler)) / "session-ledger.json"


def _fanout_ledger_path(handler) -> Path:
    configured = handler.server.coop_state.get("fanout_ledger_path")
    return Path(configured) if configured else _fanout_dir(handler) / "fanout-ledger.json"


def _hub(handler):
    hub = handler.server.coop_state.get("scheduler_hub")
    if hub is None:
        raise ApprovalError("scheduler_hub_unavailable", status_code=503)
    return hub


def _grants(handler, selector, viewer: bool) -> dict:
    root, entry, _cfg, _opts = handler._resolve_target(selector)
    project_id = str(entry.get("project_id") or root.name)
    rows = list_active_session_grants(resolve_turn_store_dir(root), project_id=project_id)
    grants = rows
    if viewer:
        grants = [{"grant_id": row.get("grant_id"), "mode": row.get("mode"),
                   "status": "active", "expires_at": row.get("expires_at"),
                   "remaining_uses": max(0, int(row.get("max_uses") or 0)
                                         - int(row.get("used_count") or 0))} for row in rows]
    return {"schema": "scheduler-grants-view/1", "project_id": project_id,
            "active_count": len(rows), "grants": grants}


def _parse_json_object(raw_bytes: bytes) -> dict:
    try:
        value = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("invalid_json") from None
    if not isinstance(value, dict):
        raise ValueError("invalid_json_object")
    return value


def _abort_body(handler, err):
    handler._post_body_read = True
    handler.close_connection = True
    raise err


def _chunked_bytes(handler, stream, max_bytes: int) -> bytes:
    parts: list[bytes] = []
    total = 0
    while True:
        line = stream.readline(128)
        if not line or not line.endswith(b"\n") or len(line) > 120:
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        try:
            size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        if size < 0:
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        if size == 0:
            while True:
                trailer = stream.readline(max_bytes + 64)
                if not trailer:
                    _abort_body(handler, ValueError("invalid_chunked_encoding"))
                if trailer in (b"\r\n", b"\n"):
                    handler._post_body_read = True
                    return b"".join(parts)
        if total + size > max_bytes:
            _abort_body(handler, ApprovalError("payload_too_large", status_code=413))
        data = stream.read(size)
        if len(data) != size:
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        crlf = stream.readline(4)
        if crlf not in (b"\r\n", b"\n"):
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        parts.append(data)
        total += size


def _bounded_body(handler, max_bytes: int = 262144) -> dict:
    raw_te = handler.headers.get("Transfer-Encoding")
    raw_len = handler.headers.get("Content-Length")
    if raw_te is not None and raw_len is not None:
        _abort_body(handler, ValueError("conflicting_body_length_headers"))
    if raw_te is not None:
        if str(raw_te).strip().lower() != "chunked":
            _abort_body(handler, ApprovalError("invalid_transfer_encoding", status_code=400))
        stream = getattr(handler, "rfile", None)
        if stream is None:
            _abort_body(handler, ValueError("invalid_chunked_encoding"))
        return _parse_json_object(_chunked_bytes(handler, stream, max_bytes))
    if raw_len is None:
        _abort_body(handler, ApprovalError("length_required", status_code=411))
    try:
        declared = int(raw_len)
    except (TypeError, ValueError):
        _abort_body(handler, ValueError("invalid_body_length"))
    if declared < 0:
        _abort_body(handler, ValueError("invalid_body_length"))
    if declared > max_bytes:
        _abort_body(handler, ApprovalError("payload_too_large", status_code=413))
    return handler._body()


def _parse_fanout_ttl(raw) -> int:
    """扇出暂存 TTL 仅接受 1–86400 的整数秒，缺省 1800。"""
    if raw is None:
        return 1800
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 86400:
        raise ApprovalError("invalid_fanout_ttl", status_code=400)
    return raw


def _staged(handler, viewer: bool) -> dict:
    rows = list_staged_fanouts(_fanout_dir(handler))
    proposals = rows
    if viewer:
        proposals = [{"fanout_id": row.get("fanout_id"), "status": row.get("status"),
                      "item_count": len((row.get("proposal") or {}).get("items") or []),
                      "expires_at": row.get("expires_at"), "created_at": row.get("created_at")}
                     for row in rows]
    return {"schema": "scheduler-fanout-staged-view/1", "staged_count": len(rows),
            "proposals": proposals}


def _intents(handler, viewer: bool) -> dict:
    intents = load_session_ledger(_session_ledger_path(handler)).get("intents") or []
    pending = sum(1 for item in intents if item.get("status") == "pending_scheduler")
    rows = intents
    if viewer:
        rows = [{"intent_id": item.get("intent_id"), "project_id": item.get("project_id"),
                 "permission_set": item.get("permission_set"), "status": item.get("status"),
                 "expires_at": item.get("expires_at")} for item in intents]
    return {"schema": "scheduler-intents-view/1", "pending_count": pending, "intents": rows}


def _revoke_grant(handler, actor) -> dict:
    body = _bounded_body(handler)
    root, _entry, _cfg, _opts = handler._resolve_target(_selector_of(handler, body))
    grant = revoke_session_grant(
        resolve_turn_store_dir(root), grant_id=_required_text(body, "grant_id"),
        actor_id=actor["actor_id"], reason=str(body.get("reason") or ""))
    if grant is None:
        raise ApprovalError("session_grant_not_found", status_code=404)
    return {"ok": True, "grant": grant}


def _stage_fanout(handler, _actor) -> dict:
    body = _bounded_body(handler)
    proposal = body.get("proposal")
    if not isinstance(proposal, dict):
        raise ApprovalError("proposal_required", status_code=400)
    record = stage_fanout_proposal(
        _fanout_dir(handler), proposal, live_revision_fn=live_revision,
        policy=body.get("policy"), ttl_sec=_parse_fanout_ttl(body.get("ttl_sec")))
    return {"ok": True, "staged": record}


def _confirm_fanout(handler, actor) -> dict:
    body = _bounded_body(handler)
    record = confirm_and_submit_fanout(
        _fanout_dir(handler), fanout_id=_required_text(body, "fanout_id"),
        actor_id=actor["actor_id"], actor_role=actor["role"],
        expected_digest=_required_text(body, "expected_digest"),
        ledger_path=_fanout_ledger_path(handler), live_revision_fn=live_revision,
        policy=body.get("policy"), hub=_hub(handler))
    return {"ok": True, "staged": record}


def _cancel_fanout(handler, actor) -> dict:
    body = _bounded_body(handler)
    record = cancel_staged_fanout(
        _fanout_dir(handler), fanout_id=_required_text(body, "fanout_id"),
        actor_id=actor["actor_id"], actor_role=actor["role"],
        reason=str(body.get("reason") or ""))
    return {"ok": True, "staged": record}


def _project_resolver(handler):
    state = handler.server.coop_state
    global_cfg = (state.get("config") or {}).get("global_config_path")
    entries = list_registered_projects(
        registry_path=state.get("registry_path"), primary_root=state["root"])

    def resolve(project_id):
        entry = next((item for item in entries if item.get("project_id") == project_id), None)
        if entry is None:
            return {}
        root = Path(entry["target_root"])
        config_path = Path(entry["config_path"]) if entry.get("config_path") else None
        effective = load_effective_config(
            root, global_config_path=global_cfg,
            project_config_path=config_path)["effective"]
        return {"project_root": root, "effective_config": effective,
                "fallback_executor_paths": fallback_runtime_paths("turn-executors.json", global_config_path=global_cfg, primary_root=state["root"], target_root=root)}

    return resolve


def _consume_intents(handler, _actor) -> dict:
    result = consume_pending_session_intents(
        _session_ledger_path(handler), project_resolver=_project_resolver(handler),
        live_revision_fn=live_revision, hub=_hub(handler))
    return {"ok": True, **result}
