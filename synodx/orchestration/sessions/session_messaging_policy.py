"""Layer 4：跨会话消息策略与门禁；规范化、防放宽、链路可见性、过期、限流、跳数、乒乓熔断与队列上限。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.storage.ledgers.store_locked_json import canonical_digest as compute_canonical_digest
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, locked_session_ledger, save_session_ledger

MESSAGING_POLICY_SCHEMA = "cross-session-messaging-policy/1"
DEFAULT_MESSAGING_POLICY = {
    "allow_cross_project": False, "require_explicit_link": True,
    "message_ttl_seconds": 3600, "max_messages_per_window": 10, "rate_window_seconds": 60,
    "max_hops": 3, "max_body_chars": 4000, "max_pending_per_recipient": 50,
    "ping_pong_limit": 4, "ping_pong_window_seconds": 300,
}
_BOOL_KEYS = ("allow_cross_project", "require_explicit_link")
_LOOSER_IF_HIGHER = ("message_ttl_seconds", "max_messages_per_window", "max_hops",
                     "max_body_chars", "max_pending_per_recipient", "ping_pong_limit")
_LOOSER_IF_LOWER = ("rate_window_seconds", "ping_pong_window_seconds")
_META_KEYS = ("policy_revision", "policy_digest")


class CrossSessionError(ValueError):
    """契约拒绝；``code`` 为稳定拒绝码。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


CrossSessionMessagingError = CrossSessionError


def normalize_messaging_policy(policy: Mapping | None = None, base: Mapping | None = None) -> dict:
    """``base`` 为权威基线（默认 DEFAULT）；``policy`` 为其上的覆盖，类型严格校验。"""
    extra = set(policy or {}) - set(DEFAULT_MESSAGING_POLICY)
    if extra:
        raise CrossSessionError("unknown_messaging_policy_field", ",".join(sorted(extra)))
    merged = {**(base or DEFAULT_MESSAGING_POLICY), **dict(policy or {})}
    for key, value in merged.items():
        ok = isinstance(value, bool) if key in _BOOL_KEYS else (
            isinstance(value, int) and not isinstance(value, bool) and value >= 1)
        if not ok:
            raise CrossSessionError("invalid_messaging_policy", key)
    return merged


def _stored_policy(ledger: dict) -> dict:
    stored = ledger.get("policy")
    if stored is None:
        return dict(DEFAULT_MESSAGING_POLICY)
    return normalize_messaging_policy({k: v for k, v in stored.items() if k not in _META_KEYS})


def _relaxes(base: dict, norm: dict) -> bool:
    return (norm["allow_cross_project"] and not base["allow_cross_project"]
            or not norm["require_explicit_link"] and base["require_explicit_link"]
            or any(norm[k] > base[k] for k in _LOOSER_IF_HIGHER)
            or any(norm[k] < base[k] for k in _LOOSER_IF_LOWER))


def effective_policy(ledger: dict, policy: Mapping | None) -> dict:
    """权威策略取自账本；调用方只能与之相等或更严。"""
    base = _stored_policy(ledger)
    norm = normalize_messaging_policy(policy, base)
    if _relaxes(base, norm):
        raise CrossSessionError("policy_relaxation_denied")
    return norm


def configure_session_policy(ledger_path: Path, policy: Mapping) -> dict:
    """校验并持久化权威策略；``policy_revision`` 递增，``policy_digest`` 绑定规范化内容。"""
    norm = normalize_messaging_policy(policy)
    with locked_session_ledger(ledger_path):
        ledger = load_session_ledger(ledger_path)
        revision = int((ledger.get("policy") or {}).get("policy_revision", 0)) + 1
        ledger["policy"] = {**norm, "policy_revision": revision,
                            "policy_digest": compute_canonical_digest(norm)}
        save_session_ledger(ledger_path, ledger)
    return dict(ledger["policy"])


def find_link(ledger: dict, session_a: str, session_b: str) -> dict | None:
    pair = sorted([session_a, session_b])
    return next((item for item in ledger["links"]
                 if isinstance(item, dict) and item.get("sessions") == pair), None)


def visibility_denial(ledger: dict, me: dict, peer: dict, norm: dict) -> str | None:
    """返回不可见/不可投递的拒绝码；允许则 None。"""
    if me["project_id"] != peer["project_id"] and not norm["allow_cross_project"]:
        return "cross_project_message_denied"
    linked = find_link(ledger, me["session_id"], peer["session_id"]) is not None
    if norm["require_explicit_link"] and not linked:
        return "session_not_linked"
    return None


def expire_messages(ledger: dict, now_ts: int, recipient: str) -> int:
    def due(item: dict) -> bool:
        """``expires_at`` 非 int（损坏账本）时按未到期处理，绝不逃逸 ``KeyError``。"""
        expires_at = item.get("expires_at")
        return (isinstance(expires_at, int) and not isinstance(expires_at, bool)
                and expires_at <= now_ts)
    targets = [item for item in ledger["messages"] if item["to_session_id"] == recipient
               and item["status"] == "queued" and due(item)]
    for item in targets:
        item["status"] = "expired"
    return len(targets)


def check_traffic(ledger: dict, sender: str, recipient: str, now_ts: int, norm: dict) -> None:
    """发送者速率窗口与双方乒乓交替长度任一越界即熔断。"""
    rate = [item for item in ledger["messages"] if item["from_session_id"] == sender
            and now_ts - norm["rate_window_seconds"] < item["created_at"] <= now_ts]
    if len(rate) >= norm["max_messages_per_window"]:
        raise CrossSessionError("rate_limit_exceeded")
    pair, floor = {sender, recipient}, now_ts - norm["ping_pong_window_seconds"]
    recent = sorted((item for item in ledger["messages"]
                     if floor < item["created_at"] <= now_ts
                     and {item["from_session_id"], item["to_session_id"]} == pair),
                    key=lambda item: item["created_at"])
    senders = [item["from_session_id"] for item in recent] + [sender]
    run = 1
    for previous, current in zip(reversed(senders[:-1]), reversed(senders[1:])):
        if previous == current:
            break
        run += 1
    if run >= norm["ping_pong_limit"]:
        raise CrossSessionError("ping_pong_circuit_open")


def message_hops(ledger: dict, source: str, recipient: str, parent_id: str | None) -> int:
    """父消息只在当前会话对内查找；未命中统一不透明拒绝。"""
    if parent_id is None:
        return 1
    pair = {source, recipient}
    parent = next((item for item in ledger["messages"] if item["message_id"] == parent_id
                   and {item["from_session_id"], item["to_session_id"]} == pair), None)
    if parent is None:
        raise CrossSessionError("invalid_parent_message")
    return parent["hops"] + 1


def check_message_limits(
    ledger: dict, source: str, recipient: str, hops: int, now_ts: int, norm: dict,
) -> None:
    """跳数、速率/乒乓与收件队列上限，按原有顺序检查。"""
    if hops > norm["max_hops"]:
        raise CrossSessionError("hop_limit_exceeded")
    check_traffic(ledger, source, recipient, now_ts, norm)
    pending = sum(1 for item in ledger["messages"]
                  if item["to_session_id"] == recipient and item["status"] == "queued")
    if pending >= norm["max_pending_per_recipient"]:
        raise CrossSessionError("recipient_queue_full")


def intent_queue_gate(
    ledger: dict, requester: str, key: str | None, now_ts: int, limit: int,
    payload_digest: str | None = None,
) -> dict | None:
    """幂等命中返回已有意图；同键异载 fail-closed；未过期 pending 达上限则拒。"""
    mine = [item for item in ledger["intents"] if item["requester_session_id"] == requester]
    if key is not None:
        for item in mine:
            if item.get("idempotency_key") != key:
                continue
            if (payload_digest is not None
                    and item.get("payload_digest") != payload_digest):
                raise CrossSessionError("idempotency_payload_conflict")
            return {**item, "deduplicated": True}
    live = [item for item in mine if item["status"] == "pending_scheduler"
            and item.get("expires_at", now_ts + 1) > now_ts]
    if len(live) >= limit:
        raise CrossSessionError("intent_queue_full")
    return None
