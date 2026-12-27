"""Extracted submodule ``dashboard_fanout_handlers`` from ``dashboard_fanout_intent_routes.py``."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_approval import ApprovalError
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError

from synodx.interfaces.dashboard.dashboard_fanout_helpers import (
    _cancel_fanout,
    _confirm_fanout,
    _consume_intents,
    _fanout_dir,
    _grants,
    _intents,
    _owner_actor,
    _revoke_grant,
    _session_ledger_path,
    _stage_fanout,
    _staged,
)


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
