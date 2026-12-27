"""Layer 6：会话授权、两阶段扇出与启动意图的 HTTP 路由。"""

from __future__ import annotations

import json
from synodx.orchestration.scheduler import fanout_confirmation_store
from synodx.orchestration.sessions import session_intent_consumer
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError
from synodx.orchestration.sessions.session_intent_consumer import IntentConsumerError
from synodx.storage.ledgers.store_fanout_ledger import (
    FanoutLedgerCorruptError,
    FanoutLedgerLockError,
)

from synodx.interfaces.dashboard.dashboard_fanout_helpers import (
    _abort_body,
    _chunked_bytes,
    _guarded,
    _owner_actor,
    _project_resolver,
    _read_actor,
    live_revision,
)
from synodx.interfaces.dashboard.dashboard_fanout_handlers import (
    _CONSUME_ONE_KEYS,
    _FANOUT_ERROR_MAP,
    _FANOUT_RESULT_PATH,
    _GET_ROUTES,
    _INTENT_CONSUME_ONE_PATH,
    _INTENT_DECISION_SCHEMA,
    _INTENT_ERROR_MAP,
    _POST_ROUTES,
    _TransportError,
    _clean_text,
    _parse_fanout_result_query,
    _require_new_route_owner,
    _safe_code,
    _safe_fanout_dir,
    _safe_session_ledger_path,
    _sanitize_fanout_result,
    _send_biz_error,
    _visible_project_resolver,
)

from synodx.interfaces.dashboard import (
    dashboard_fanout_helpers as _dashboard_fanout_helpers,
    dashboard_fanout_handlers as _dashboard_fanout_handlers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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


install_facade_bridge(__name__, (_dashboard_fanout_helpers, _dashboard_fanout_handlers))
