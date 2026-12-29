"""“需要我”优先收件箱、G4 实调模型可见与 Turn Island 绑定批准校验。"""
from __future__ import annotations

import time

INBOX_SCHEMA = "needs-me-inbox/1"
APPROVAL_DECISION_SCHEMA = "turn-approval-decision/1"
ALLOWED_APPROVAL_ACTIONS = ("allow_once", "allow_session", "deny")
BUCKET_ORDER = ("needs_me", "running", "queued", "done")

_BUCKET_RANK = {bucket: rank for rank, bucket in enumerate(BUCKET_ORDER)}
_OPEN_HELP_STATUSES = frozenset({"open", "pending", "needs_owner"})
_DONE_TURN_STATUSES = frozenset({"completed", "cancelled"})
_STALL_CODE_REASONS = {
    "executor_idle_timeout": "stdout_silent",
    "executor_timeout": "wall_timeout_exceeded",
}
_BINDING_FIELDS = ("turn_id", "session_id", "revision", "command_digest")


class InboxApprovalError(ValueError):
    """收件箱或批准绑定校验失败，带稳定错误码。"""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _text(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _configured_model(record: dict) -> str | None:
    for key in ("configured_model_id", "selected_model", "frozen_model_id"):
        value = _text(record.get(key))
        if value:
            return value
    return None


def format_observed_model_label(record: dict) -> str:
    """显示实测模型；未回报绝不把配置或冻结模型伪装成观测值。"""
    observed = _text(record.get("observed_model_id"))
    configured = _configured_model(record)
    if observed and observed.lower() != "unknown":
        if configured and configured != observed:
            return f"observed_model: {observed} (configured: {configured})"
        return f"observed_model: {observed}"
    return f"observed_model: unknown (configured: {configured or 'unknown'})"


def extract_stalled_reason(record: dict) -> str | None:
    """透传停滞原因；仅对已知停滞错误码做映射，其余不捏造。"""
    reason = _text(record.get("stall_reason"))
    if reason:
        return reason
    return _STALL_CODE_REASONS.get(_text(record.get("error_code")) or "")


def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)


def _timestamp(value: object) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _turn_bucket(turn: dict) -> str:
    status = (_text(turn.get("status")) or "").lower()
    if status in _DONE_TURN_STATUSES:
        return "done"
    if status == "failed" or turn.get("paused_deferred") is True or extract_stalled_reason(turn):
        return "needs_me"
    if status in ("running", "queued"):
        return status
    return "needs_me"


def _role(value: object) -> str | None:
    if isinstance(value, dict):
        return _text(value.get("role_id")) or _text(value.get("id"))
    return _text(value)


def _record_id(record: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _text(record.get(key))
        if value:
            return value
    return None


def _card(
    item_kind: str,
    bucket: str,
    record: dict,
    *,
    record_id: str | None,
    binding: dict | None = None,
) -> dict:
    return {
        "item_kind": item_kind,
        "bucket": bucket,
        "bucket_rank": _BUCKET_RANK[bucket],
        "id": record_id,
        "project_root": _text(record.get("project_root")),
        "status": _text(record.get("status")) or "unknown",
        "observed_model_label": format_observed_model_label(record),
        "cli_path": _text(record.get("cli_path")),
        "stalled_reason": extract_stalled_reason(record),
        "pause_reason": _text(record.get("pause_reason")),
        "fanout_id": _text(record.get("fanout_id")),
        "assistant_role": _role(record.get("assistant_role")),
        "approval_binding": binding,
        "updated_at": _timestamp(record.get("updated_at")),
    }


def _approval_cards(approvals: list[dict]) -> list[dict]:
    cards = []
    for approval in approvals:
        if (_text(approval.get("status")) or "").lower() != "pending":
            continue
        binding = {field: _text(approval.get(field)) for field in _BINDING_FIELDS}
        cards.append(
            _card(
                "approval",
                "needs_me",
                approval,
                record_id=_record_id(approval, ("approval_id", "id")),
                binding=binding,
            )
        )
    return cards


def _help_cards(help_requests: list[dict]) -> list[dict]:
    cards = []
    for request in help_requests:
        if (_text(request.get("status")) or "").lower() not in _OPEN_HELP_STATUSES:
            continue
        cards.append(
            _card("help_request", "needs_me", request, record_id=_record_id(request, ("help_id", "id")))
        )
    return cards


def _handshake_bucket(rec: dict) -> str:
    state = (_text(rec.get("state")) or "").lower()
    occ = (_text(rec.get("claim_occupancy")) or "").lower()
    if occ == "fenced_stop_unproven" or state in ("input_required", "delivered"):
        return "needs_me"
    if state == "acknowledged":
        return "running"
    if state == "offered":
        return "queued"
    return "done"


def _handshake_cards(handshakes: list[dict]) -> list[dict]:
    cards = []
    for rec in handshakes:
        if not isinstance(rec, dict):
            continue
        bucket = _handshake_bucket(rec)
        receiver = rec.get("bound_receiver") if isinstance(rec.get("bound_receiver"), dict) else {}
        view = {
            "project_root": rec.get("project_root"),
            "status": f"{rec.get('state')}:{rec.get('claim_occupancy')}"
            if rec.get("claim_occupancy") == "fenced_stop_unproven"
            else rec.get("state"),
            "selected_model": receiver.get("model"),
            "assistant_role": rec.get("to_role"),
            "pause_reason": rec.get("pending_question_id"),
            "updated_at": (rec.get("delivery") or {}).get("delivered_at")
            or rec.get("acknowledged_at") or rec.get("created_at"),
        }
        card = _card("handshake", bucket, view, record_id=_record_id(rec, ("handshake_id", "id")))
        card["handshake_kind"] = _text(rec.get("kind"))
        card["target_interaction_mode"] = _text(rec.get("target_interaction_mode"))
        card["claim_occupancy"] = _text(rec.get("claim_occupancy"))
        cards.append(card)
    return cards


def _relay_reservation_cards(reservations: list[dict]) -> list[dict]:
    cards = []
    for res in reservations:
        if not isinstance(res, dict) or res.get("consumed") is True:
            continue
        view = {
            "project_root": res.get("project_root"),
            "status": "awaiting_fresh_session_register",
            "assistant_role": res.get("from_session_id"),
            "updated_at": res.get("created_at"),
        }
        cards.append(
            _card(
                "session_relay_reservation",
                "needs_me",
                view,
                record_id=_record_id(res, ("next_session_id", "id")),
            )
        )
    return cards


def _ledger_alert_cards(ledger_alerts: list[dict]) -> list[dict]:
    cards = []
    for alert in ledger_alerts:
        if not isinstance(alert, dict):
            continue
        ledger = _text(alert.get("ledger")) or "unknown"
        reason = _text(alert.get("reason")) or "error"
        code = _text(alert.get("code")) or "collab_ledger_error"
        view = {
            "project_root": alert.get("project_root"),
            "status": f"{ledger}_ledger_{reason}",
            "pause_reason": code,
            "updated_at": alert.get("updated_at"),
        }
        card = _card(
            "collab_ledger_alert",
            "needs_me",
            view,
            record_id=f"ledger-alert:{ledger}:{reason}",
        )
        card["code"] = code
        card["ledger"] = ledger
        card["reason"] = reason
        cards.append(card)
    return cards


def build_needs_me_inbox(
    turns: list[dict],
    *,
    help_requests: list[dict] = (),
    approvals: list[dict] = (),
    handshakes: list[dict] = (),
    relay_reservations: list[dict] = (),
    ledger_alerts: list[dict] = (),
    now_ts: float | None = None,
) -> dict:
    """按 needs_me → running → queued → done 严格优先排序的单一收件箱。"""
    items = (
        _ledger_alert_cards(list(ledger_alerts))
        + _approval_cards(list(approvals))
        + _help_cards(list(help_requests))
        + _handshake_cards(list(handshakes))
        + _relay_reservation_cards(list(relay_reservations))
    )
    for turn in turns:
        items.append(
            _card("turn", _turn_bucket(turn), turn, record_id=_record_id(turn, ("turn_id", "id")))
        )
    items.sort(key=lambda item: (item["bucket_rank"], -item["updated_at"], item["id"] or ""))
    counts: dict[str, int] = {bucket: 0 for bucket in BUCKET_ORDER}
    for item in items:
        counts[item["bucket"]] += 1
    counts["total"] = len(items)
    return {
        "schema": INBOX_SCHEMA,
        "generated_at": _stamp(now_ts),
        "counts": counts,
        "items": items,
    }


def _require_binding(record: dict) -> dict:
    values = {}
    for field in _BINDING_FIELDS:
        value = _text(record.get(field))
        if not value:
            raise InboxApprovalError("missing_binding")
        values[field] = value
    return values


def validate_approval_decision(pending_request: dict, decision: dict) -> dict:
    """批准必须绑定同一 Turn Island 的精确 revision 与命令摘要，且显式声明非跨会话。"""
    if decision.get("via_cross_session_message") is not False:
        raise InboxApprovalError("cross_session_approval_forbidden")
    action = _text(decision.get("action"))
    if action not in ALLOWED_APPROVAL_ACTIONS:
        raise InboxApprovalError("invalid_approval_action")
    pending = _require_binding(pending_request)
    chosen = _require_binding(decision)
    if pending["turn_id"] != chosen["turn_id"] or pending["session_id"] != chosen["session_id"]:
        raise InboxApprovalError("binding_mismatch")
    if pending["revision"] != chosen["revision"]:
        raise InboxApprovalError("stale_revision")
    if pending["command_digest"] != chosen["command_digest"]:
        raise InboxApprovalError("digest_mismatch")
    return {
        "schema": APPROVAL_DECISION_SCHEMA,
        "approved": action != "deny",
        "action": action,
        "turn_id": pending["turn_id"],
        "session_id": pending["session_id"],
        "revision": pending["revision"],
        "command_digest": pending["command_digest"],
        "actor_id": _text(decision.get("actor_id")),
    }
