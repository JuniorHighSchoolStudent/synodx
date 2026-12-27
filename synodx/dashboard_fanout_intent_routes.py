"""Layer 6：会话授权、两阶段扇出与启动意图的 HTTP 路由。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import fanout_confirmation_store, session_intent_consumer
from .dashboard_mobile_routes import AuthDenied, _reject as _reject_body, _selector as _selector_of
from .device_pairing_policy import DevicePairingError
from .fanout_confirmation_store import (
    cancel_staged_fanout, confirm_and_submit_fanout, list_staged_fanouts,
    stage_fanout_proposal)
from .layered_config_manager import LayeredConfigError, load_effective_config
from .mobile_task_turn_approval import ApprovalError
from .mobile_task_turn_store import resolve_turn_store_dir
from .onboarded_project_registry import list_registered_projects
from .paths import resolve_project_runtime_dir
from .project_capability_matrix import fallback_runtime_paths
from .project_fanout_coordinator import FanoutCoordinatorError
from .session_intent_consumer import IntentConsumerError, consume_pending_session_intents
from .store_fanout_ledger import FanoutLedgerCorruptError, FanoutLedgerLockError
from .store_session_grants import list_active_session_grants, revoke_session_grant
from .store_session_thread_ledger import load_session_ledger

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
    from .dashboard_scheduler_routes import _read_actor as read_actor
    return read_actor(handler)

def live_revision(project_root):
    from .dashboard_scheduler_routes import live_revision as revision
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

_GET_ROUTES = {
    "/api/v1/scheduler/grants": _grants,
    "/api/v1/scheduler/fanout/staged": lambda handler, _selector, viewer: _staged(handler, viewer),
    "/api/v1/scheduler/intents": lambda handler, _selector, viewer: _intents(handler, viewer),
}
_POST_ROUTES = {
    "/api/v1/scheduler/grants/revoke": _revoke_grant,
    "/api/v1/scheduler/fanout/stage": _stage_fanout,
    "/api/v1/scheduler/fanout/confirm": _confirm_fanout,
    "/api/v1/scheduler/fanout/cancel": _cancel_fanout,
    "/api/v1/scheduler/intents/consume": _consume_intents,
}

_FANOUT_RESULT_PATH = "/api/v1/scheduler/fanout/result"
_INTENT_CONSUME_ONE_PATH = "/api/v1/scheduler/intents/consume-one"
_FANOUT_RESULT_SCHEMA = "fanout-result/1"
_INTENT_DECISION_SCHEMA = "session-intent-decision/1"
_FANOUT_QUERY_KEYS = frozenset({"fanout_id", "expected_digest"})
_CONSUME_ONE_KEYS = frozenset({
    "project_id", "requester_session_id", "intent_id", "intent_digest",
})
_FANOUT_CONFIRMATIONS = frozenset({
    "awaiting_confirmation", "confirmed", "expired", "cancelled",
    "aborted_drift_compensated", "aborted_drift_partial_running",
})
_FANOUT_ITEM_STATUSES = frozenset({
    "completed", "failed", "blocked", "running", "queued",
    "cancelled", "awaiting_approval", "unknown",
})
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_][a-z0-9_.-]{0,127}$")
_FANOUT_ERROR_MAP = {
    "owner_required": (403, "owner_required"),
    "invalid_fanout_id": (400, "invalid_fanout_id"),
    "invalid_expected_digest": (400, "invalid_expected_digest"),
    "fanout_staged_not_found": (404, "fanout_staged_not_found"),
    "fanout_project_ambiguous": (404, "fanout_staged_not_found"),
    "fanout_digest_mismatch": (409, "fanout_digest_mismatch"),
    "fanout_state_changed": (409, "fanout_state_changed"),
}
_INTENT_ERROR_MAP = {
    "intent_not_found": (404, "intent_not_found"),
    "intent_digest_mismatch": (409, "intent_digest_mismatch"),
    "intent_state_changed": (409, "intent_state_changed"),
}


class _TransportError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status, self.code = status, code
        super().__init__(code)


def _drain_if_unread(handler) -> None:
    drain = getattr(handler, "_drain_unread_body", None)
    if callable(drain) and not getattr(handler, "_post_body_read", False):
        drain()


def _send_biz_error(handler, status: int, code: str, *, drain: bool = False) -> None:
    if drain:
        _drain_if_unread(handler)
    handler._send(status, {"ok": False, "error": code})


def _require_new_route_owner(handler, *, drain: bool = False) -> dict | None:
    try:
        return _owner_actor(handler)
    except (AuthDenied, DevicePairingError, ApprovalError, ValueError, OSError):
        _send_biz_error(handler, 403, "owner_required", drain=drain)
        return None


def _clean_text(value: object) -> str | None:
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _safe_code(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_CODE_RE.match(value) else None


def _parse_fanout_result_query(handler) -> tuple[str | None, str]:
    raw_query = urlsplit(getattr(handler, "path", "") or "").query
    if not raw_query:
        return None, "invalid_fanout_id"
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None, "invalid_request"
    seen: dict[str, list[str]] = {}
    for key, value in pairs:
        if key not in _FANOUT_QUERY_KEYS:
            return None, "invalid_request"
        seen.setdefault(key, []).append(value)
    fid_vals = seen.get("fanout_id")
    if not fid_vals or len(fid_vals) != 1 or _clean_text(fid_vals[0]) is None:
        return None, "invalid_fanout_id"
    dig_vals = seen.get("expected_digest")
    if not dig_vals or len(dig_vals) != 1 or _clean_text(dig_vals[0]) is None:
        return None, "invalid_expected_digest"
    return _clean_text(fid_vals[0]), _clean_text(dig_vals[0])


def _safe_fanout_dir(handler) -> Path | None:
    state = getattr(getattr(handler, "server", None), "coop_state", None)
    if not isinstance(state, dict):
        return None
    if not state.get("fanout_ledger_dir") and not state.get("root"):
        return None
    try:
        return _fanout_dir(handler)
    except (TypeError, ValueError, KeyError, OSError):
        return None


def _safe_session_ledger_path(handler) -> Path | None:
    state = getattr(getattr(handler, "server", None), "coop_state", None)
    if not isinstance(state, dict):
        return None
    if not state.get("session_ledger_path") and not state.get("root"):
        return None
    try:
        return _session_ledger_path(handler)
    except (TypeError, ValueError, KeyError, OSError):
        return None


def _visible_project_resolver(handler):
    state = handler.server.coop_state
    cfg = state.get("config") or {}
    global_cfg = cfg.get("global_config_path")

    def resolve(canonical_root):
        if not isinstance(canonical_root, (str, Path)) or not str(canonical_root).strip():
            return None
        try:
            target = Path(str(canonical_root)).resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return None
        entries = list_registered_projects(
            registry_path=state.get("registry_path"), primary_root=state.get("root"))
        matches = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            pid, raw_root = _clean_text(item.get("project_id")), _clean_text(item.get("target_root"))
            if pid is None or raw_root is None:
                continue
            try:
                if Path(raw_root).resolve(strict=False) == target:
                    matches.append((pid, Path(raw_root).resolve(), item))
            except (OSError, RuntimeError, ValueError):
                continue
        if not matches:
            return None
        if len(matches) > 1:
            raise FanoutCoordinatorError("fanout_project_ambiguous")
        pid, root, entry = matches[0]
        primary = state.get("root")
        if primary is not None and root == Path(primary).resolve():
            proj_cfg = cfg.get("project_config_path")
            if proj_cfg is None and entry.get("config_path"):
                proj_cfg = Path(entry["config_path"])
        else:
            proj_cfg = Path(entry["config_path"]) if entry.get("config_path") else None
        loaded = load_effective_config(
            root, global_config_path=global_cfg, project_config_path=proj_cfg)
        effective = loaded.get("effective") if isinstance(loaded, dict) else {}
        return {"project_id": pid, "project_root": root, "effective_config": effective}

    return resolve


def _sanitize_fanout_item(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    item_id = _clean_text(raw.get("item_id"))
    status = raw.get("status")
    if item_id is None or not isinstance(status, str) or status not in _FANOUT_ITEM_STATUSES:
        return None
    item = {"item_id": item_id, "status": status}
    for key in ("project_id", "turn_id"):
        if key in raw and raw[key] is not None:
            text = _clean_text(raw[key])
            if text is None:
                return None
            item[key] = text
    for key in ("compensation_status", "error_code"):
        if key in raw and raw[key] is not None:
            code = _safe_code(raw[key])
            if code is None:
                return None
            item[key] = code
    return item


def _sanitize_fanout_result(raw: object) -> dict | None:
    if not isinstance(raw, dict) or raw.get("schema") != _FANOUT_RESULT_SCHEMA:
        return None
    fanout_id = _clean_text(raw.get("fanout_id"))
    digest = _clean_text(raw.get("proposal_digest"))
    confirmation = raw.get("confirmation")
    confirmed_success = raw.get("confirmed_success")
    raw_items = raw.get("items")
    raw_repreview = raw.get("eligible_to_repreview")
    if (fanout_id is None or digest is None
            or not isinstance(confirmation, str)
            or confirmation not in _FANOUT_CONFIRMATIONS
            or not isinstance(confirmed_success, bool) or not isinstance(raw_items, list)
            or not isinstance(raw_repreview, list)):
        return None
    items = []
    for entry in raw_items:
        clean_item = _sanitize_fanout_item(entry)
        if clean_item is None:
            return None
        items.append(clean_item)
    repreview = []
    for item_id in raw_repreview:
        clean_id = _clean_text(item_id)
        if clean_id is None:
            return None
        repreview.append(clean_id)
    return {
        "schema": _FANOUT_RESULT_SCHEMA,
        "fanout_id": fanout_id,
        "proposal_digest": digest,
        "confirmation": confirmation,
        "confirmed_success": confirmed_success,
        "items": items,
        "eligible_to_repreview": repreview,
    }


def _handle_fanout_result_get(handler) -> None:
    actor = _require_new_route_owner(handler)
    if actor is None:
        return
    fanout_id, second = _parse_fanout_result_query(handler)
    if fanout_id is None:
        _send_biz_error(handler, 400, second)
        return
    query_fn = getattr(fanout_confirmation_store, "query_fanout_result", None)
    ledger_dir = _safe_fanout_dir(handler)
    if not callable(query_fn) or ledger_dir is None:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    try:
        raw = query_fn(
            ledger_dir, fanout_id=fanout_id, expected_digest=second,
            actor_role=actor["role"], resolve_visible_project=_visible_project_resolver(handler),
            now_ts=None)
    except FanoutLedgerCorruptError:
        _send_biz_error(handler, 503, "fanout_ledger_corrupt")
        return
    except FanoutLedgerLockError:
        _send_biz_error(handler, 503, "fanout_ledger_lock_failed")
        return
    except FanoutCoordinatorError as error:
        err_code = error.code if isinstance(error.code, str) else ""
        status, code = _FANOUT_ERROR_MAP.get(err_code, (503, "service_unavailable"))
        _send_biz_error(handler, status, code)
        return
    except Exception:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    sanitized = _sanitize_fanout_result(raw)
    if sanitized is None:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    handler._send(200, sanitized)


def _no_dup_object_pairs(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate_json_key")
        obj[key] = value
    return obj


def _parse_json_no_dup(raw_bytes: bytes) -> dict | None:
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_dup_object_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _header_values(headers, name: str) -> list[str]:
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        return list(get_all(name) or ())
    value = headers.get(name)
    return [] if value is None else [value]


def _read_strict_frame_bytes(handler, max_bytes: int = 262144) -> bytes:
    te_vals = _header_values(handler.headers, "Transfer-Encoding")
    len_vals = _header_values(handler.headers, "Content-Length")
    if (te_vals and len_vals) or len(te_vals) > 1 or len(len_vals) > 1:
        _abort_body(handler, _TransportError(400, "conflicting_body_length_headers"))
    if te_vals:
        if str(te_vals[0]).strip().lower() != "chunked":
            _abort_body(handler, _TransportError(400, "invalid_transfer_encoding"))
        stream = getattr(handler, "rfile", None)
        if stream is None:
            _abort_body(handler, _TransportError(400, "invalid_chunked_encoding"))
        try:
            return _chunked_bytes(handler, stream, max_bytes)
        except ApprovalError as error:
            if getattr(error, "status_code", None) == 413:
                raise _TransportError(413, "payload_too_large") from None
            raise _TransportError(400, "invalid_chunked_encoding") from None
        except (ValueError, OSError):
            _abort_body(handler, _TransportError(400, "invalid_chunked_encoding"))
    if not len_vals:
        _abort_body(handler, _TransportError(411, "length_required"))
    try:
        declared = int(len_vals[0])
    except (TypeError, ValueError):
        _abort_body(handler, _TransportError(400, "invalid_body_length"))
    if declared < 0:
        _abort_body(handler, _TransportError(400, "invalid_body_length"))
    if declared > max_bytes:
        _abort_body(handler, _TransportError(413, "payload_too_large"))
    stream = getattr(handler, "rfile", None)
    if stream is None:
        _abort_body(handler, _TransportError(400, "invalid_body_length"))
    handler._post_body_read = True
    try:
        data = stream.read(declared)
    except OSError:
        _abort_body(handler, _TransportError(400, "invalid_body_length"))
    if len(data) != declared:
        _abort_body(handler, _TransportError(400, "invalid_body_length"))
    return data


def _parse_consume_one_params(body: dict) -> dict[str, str] | None:
    if set(body.keys()) != _CONSUME_ONE_KEYS:
        return None
    cleaned: dict[str, str] = {}
    for key in _CONSUME_ONE_KEYS:
        value = _clean_text(body.get(key))
        if value is None:
            return None
        cleaned[key] = value
    return cleaned


def _sanitize_intent_decision(raw: object) -> dict | None:
    if not isinstance(raw, dict) or raw.get("schema") != _INTENT_DECISION_SCHEMA:
        return None
    intent_id = _clean_text(raw.get("intent_id"))
    status = _safe_code(raw.get("status"))
    if intent_id is None or status is None or "turn_id" not in raw:
        return None
    raw_turn_id = raw["turn_id"]
    turn_id = None if raw_turn_id is None else _clean_text(raw_turn_id)
    if raw_turn_id is not None and turn_id is None:
        return None
    out: dict[str, object] = {
        "schema": _INTENT_DECISION_SCHEMA,
        "intent_id": intent_id,
        "status": status,
        "turn_id": turn_id,
    }
    for key in ("reason", "turn_status"):
        if key in raw and raw[key] is not None:
            code = _safe_code(raw[key])
            if code is None:
                return None
            out[key] = code
    if "requery_recommended" in raw and raw["requery_recommended"] is not None:
        if not isinstance(raw["requery_recommended"], bool):
            return None
        out["requery_recommended"] = raw["requery_recommended"]
    return out


def _handle_intent_consume_one_post(handler) -> None:
    if _require_new_route_owner(handler, drain=True) is None:
        return
    if "?" in (getattr(handler, "path", "") or ""):
        _send_biz_error(handler, 400, "invalid_request", drain=True)
        return
    try:
        raw_bytes = _read_strict_frame_bytes(handler)
    except _TransportError as error:
        handler._send(error.status, {"error": error.code})
        return
    body = _parse_json_no_dup(raw_bytes)
    params = _parse_consume_one_params(body) if body is not None else None
    if params is None:
        _send_biz_error(handler, 400, "invalid_request")
        return
    consume_fn = getattr(session_intent_consumer, "consume_one_session_intent", None)
    if not callable(consume_fn):
        _send_biz_error(handler, 503, "service_unavailable")
        return
    state = getattr(getattr(handler, "server", None), "coop_state", None)
    if not isinstance(state, dict):
        _send_biz_error(handler, 503, "service_unavailable")
        return
    hub = state.get("scheduler_hub")
    if hub is None:
        _send_biz_error(handler, 503, "scheduler_hub_unavailable")
        return
    ledger_path = _safe_session_ledger_path(handler)
    if ledger_path is None:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    try:
        raw = consume_fn(
            ledger_path,
            project_id=params["project_id"],
            requester_session_id=params["requester_session_id"],
            intent_id=params["intent_id"],
            intent_digest=params["intent_digest"],
            project_resolver=_project_resolver(handler),
            live_revision_fn=live_revision,
            hub=hub,
            now_ts=None,
        )
    except IntentConsumerError as error:
        err_code = error.code if isinstance(error.code, str) else ""
        status, code = _INTENT_ERROR_MAP.get(err_code, (503, "service_unavailable"))
        _send_biz_error(handler, status, code)
        return
    except Exception:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    sanitized = _sanitize_intent_decision(raw)
    if sanitized is None:
        _send_biz_error(handler, 503, "service_unavailable")
        return
    handler._send(200, sanitized)


def handle_fanout_intent_get(handler, path, query, selector) -> bool:
    if path == _FANOUT_RESULT_PATH:
        _handle_fanout_result_get(handler)
        return True
    route = _GET_ROUTES.get(path)
    if route is None:
        return False
    viewer = _guarded(handler, lambda: _read_actor(handler).get("role") == "viewer")
    if viewer is None:
        return True
    payload = _guarded(handler, lambda: route(handler, selector, bool(viewer)))
    if payload is not None:
        handler._send(200, payload)
    return True

def handle_fanout_intent_post(handler, path) -> bool:
    if path == _INTENT_CONSUME_ONE_PATH:
        _handle_intent_consume_one_post(handler)
        return True
    route = _POST_ROUTES.get(path)
    if route is None:
        return False

    def execute():
        actor = _owner_actor(handler)
        handler._send(200, route(handler, actor))

    _guarded(handler, execute)
    return True
