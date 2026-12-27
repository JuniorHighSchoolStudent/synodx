"""Layer 3: 会话线程账本的存储、递归结构校验与锁安全原子 IO。

只依赖 ``store_locked_json``；嵌套条目缺字段或类型错误即抛 corrupt 并保留原文件。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from synodx.storage.ledgers.store_locked_json import atomic_write_bytes, canonical_digest, canonical_json, locked_file

SESSION_LEDGER_SCHEMA = "session-thread-ledger/1"
VALID_PERMISSION_SETS = frozenset(("readonly", "workspace_write", "network_write", "full_write"))
_SESSION_TEXT_FIELDS = ("session_id", "project_id", "pool", "model", "permission_set", "revision")
_MESSAGE_TEXT_FIELDS = ("message_id", "from_session_id", "to_session_id", "project_id",
                        "body", "status")
_MESSAGE_INT_FIELDS = ("created_at", "ttl_seconds", "hops", "expires_at")
_INTENT_TEXT_FIELDS = ("intent_id", "requester_session_id", "project_id", "permission_set",
                       "status")
_INTENT_INT_FIELDS = ("created_at", "expires_at", "ttl_seconds")
_LOWER_HEX_64 = re.compile(r"^[0-9a-f]{64}$")


class SessionThreadLedgerCorruptError(ValueError):
    """账本 JSON 损坏、顶层类型非法或嵌套条目结构非法；保留原文件不覆写。"""

    code = "session_ledger_corrupt"

    def __init__(self, message: str = "session_ledger_corrupt") -> None:
        super().__init__(message)


class SessionThreadLedgerLockError(OSError):
    """``.lock`` 文件打开或跨进程加锁失败；fail-closed，禁止写入。"""

    code = "session_ledger_lock_failed"

    def __init__(self, message: str = "session_ledger_lock_failed") -> None:
        super().__init__(message)


def _corrupt(code: str) -> SessionThreadLedgerCorruptError:
    return SessionThreadLedgerCorruptError(code)


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _corrupt(code)
    return value


def _require_int(value: object, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _corrupt(code)
    return value


def _permission_name(value: object, code: str) -> str:
    """权限名规范化后必须命中 ``VALID_PERMISSION_SETS``；未知权限不进内存账本。"""
    name = _require_text(value, code).strip().lower()
    if name not in VALID_PERMISSION_SETS:
        raise _corrupt(code)
    return name


def empty_session_ledger() -> dict:
    """空账本骨架；集合字段与 policy 齐备，避免调用方 KeyError。"""
    return {
        "schema": SESSION_LEDGER_SCHEMA,
        "sessions": {},
        "links": [],
        "messages": [],
        "intents": [],
        "policy": None,
    }


def _session_entry(session_id: object, record: object) -> dict:
    """登记项必须绑定非空 id 且与键一致；权限、revision 与原生指针逐字段校验。"""
    _require_text(session_id, "session_ledger_invalid_session_id")
    if not isinstance(record, dict):
        raise _corrupt("session_ledger_invalid_session")
    for field in _SESSION_TEXT_FIELDS:
        _require_text(record.get(field), f"session_ledger_invalid_session_{field}")
    if record["session_id"] != session_id:
        raise _corrupt("session_ledger_session_id_mismatch")
    for field in ("context_fingerprint", "skill_bindings_digest"):
        value = record.get(field)
        if value is not None and (not isinstance(value, str) or not _LOWER_HEX_64.fullmatch(value)):
            raise _corrupt(f"session_ledger_invalid_session_{field}")
    native = record.get("native_session_id")
    if native is not None:
        _require_text(native, "session_ledger_invalid_native_session_id")
    if "anchor_id" in record:
        _require_text(record.get("anchor_id"),
                      "session_ledger_invalid_session_anchor_id")
    if record.get("registered_at") is not None:
        _require_int(record["registered_at"], "session_ledger_invalid_registered_at")
    entry = dict(record)
    entry["permission_set"] = _permission_name(
        record["permission_set"], "session_ledger_invalid_session_permission_set")
    return entry


def _link_entry(item: object) -> dict:
    """建链条目须绑定恰好两端会话 id，并归一化为 ``{"sessions": 排序列表}``。

    兼容 ``{"sessions": [a, b], ...}`` 与两元素序列两种落盘写法；单端、空值或非字符串
    一律 corrupt。归一化保证 ``find_link`` 的排序比较必然命中，不存在合法死链。
    """
    pair = item.get("sessions") if isinstance(item, dict) else item
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise _corrupt("session_ledger_invalid_link")
    for member in pair:
        _require_text(member, "session_ledger_invalid_link")
    link = dict(item) if isinstance(item, dict) else {}
    link["sessions"] = sorted(pair)
    return link


def _message_entry(item: object) -> dict:
    if not isinstance(item, dict):
        raise _corrupt("session_ledger_invalid_message")
    for field in _MESSAGE_TEXT_FIELDS:
        _require_text(item.get(field), f"session_ledger_invalid_message_{field}")
    for field in _MESSAGE_INT_FIELDS:
        _require_int(item.get(field), f"session_ledger_invalid_message_{field}")
    # 加载即重算摘要，fail-closed 拦阻消息体篡改（支撑 archive.body_immutable）。
    expected = hashlib.sha256(item["body"].encode("utf-8")).hexdigest()
    _require_text(item.get("body_sha256"), "session_ledger_invalid_message_body_sha256")
    if item["body_sha256"] != expected:
        raise _corrupt("session_ledger_message_body_digest_mismatch")
    if "archive" in item and not isinstance(item["archive"], dict):
        raise _corrupt("session_ledger_invalid_message_archive")
    if isinstance(item.get("archive"), dict):
        if item["archive"].get("body_sha256", expected) != expected:
            raise _corrupt("session_ledger_archive_body_digest_mismatch")
    return dict(item)


def _intent_entry(item: object) -> dict:
    if not isinstance(item, dict):
        raise _corrupt("session_ledger_invalid_intent")
    for field in _INTENT_TEXT_FIELDS:
        _require_text(item.get(field), f"session_ledger_invalid_intent_{field}")
    for field in _INTENT_INT_FIELDS:
        if field in item:
            _require_int(item[field], f"session_ledger_invalid_intent_{field}")
    if "payload_digest" in item:
        digest = item.get("payload_digest")
        if not isinstance(digest, str) or not _LOWER_HEX_64.fullmatch(digest):
            raise _corrupt("session_ledger_invalid_intent_payload_digest")
    entry = dict(item)
    entry["permission_set"] = _permission_name(
        item["permission_set"], "session_ledger_invalid_intent_permission_set")
    return entry


def validate_session_ledger(payload: object) -> dict:
    """递归校验 schema 与全部嵌套条目；合法则返回规范化副本，否则抛 corrupt。"""
    if not isinstance(payload, dict):
        raise _corrupt("session_ledger_not_mapping")
    if payload.get("schema") != SESSION_LEDGER_SCHEMA:
        raise _corrupt("session_ledger_invalid_schema")
    sessions = payload.get("sessions")
    if not isinstance(sessions, dict):
        raise _corrupt("session_ledger_invalid_sessions")
    validated = {"schema": SESSION_LEDGER_SCHEMA,
                 "sessions": {key: _session_entry(key, value)
                              for key, value in sessions.items()}}
    for field, normalize in (("links", _link_entry), ("messages", _message_entry),
                             ("intents", _intent_entry)):
        value = payload.get(field, [])
        if not isinstance(value, list):
            raise _corrupt(f"session_ledger_invalid_{field}")
        validated[field] = [normalize(item) for item in value]
    policy = payload.get("policy")
    if policy is not None and not isinstance(policy, dict):
        raise _corrupt("session_ledger_invalid_policy")
    validated["policy"] = None if policy is None else dict(policy)
    return validated


def compute_canonical_digest(payload: object) -> str:
    """规范 JSON（键排序、紧凑分隔、不转义非 ASCII）的 SHA-256 hex。"""
    return canonical_digest(payload)


def locked_session_ledger(ledger_path: Path):
    """进程内按规范路径 ``RLock`` 互斥 + 跨进程文件锁；同线程可重入。"""
    return locked_file(
        Path(ledger_path),
        lock_error_factory=lambda: SessionThreadLedgerLockError("session_ledger_lock_failed"),
    )


def load_session_ledger(ledger_path: Path) -> dict:
    """文件不存在返回空账本；否则严格校验，非法抛 corrupt 且不改动文件。"""
    path = Path(ledger_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_session_ledger()
    except (OSError, UnicodeError) as error:
        raise SessionThreadLedgerCorruptError("session_ledger_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SessionThreadLedgerCorruptError("session_ledger_invalid_json") from error
    return validate_session_ledger(payload)


def save_session_ledger(ledger_path: Path, payload: dict) -> None:
    """先递归校验再原子写入；失败清理临时件并保留原文件。"""
    validated = validate_session_ledger(payload)
    blob = canonical_json(validated).encode("utf-8")
    atomic_write_bytes(Path(ledger_path), blob, prefix=".session-")
