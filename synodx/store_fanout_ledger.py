"""Layer 3: coordinator fan-out ledger storage, digest binding and fenced IO.

锁、规范摘要与原子写下沉到 ``store_locked_json``（单一实现）；损坏账本 fail-closed，
原子写保留原文件不覆写。
"""

from __future__ import annotations

import json
from pathlib import Path

from .store_locked_json import (
    acquire_file_lock as _acquire_file_lock,
    atomic_write_bytes,
    canonical_json as _canonical_json,
    canonical_digest,
    locked_file,
    release_file_lock as _release_file_lock,
)

FANOUT_LEDGER_SCHEMA = "coordinator-fanout-ledger/1"
_DIGEST_FIELDS = ("fanout_id", "revision", "summary_owner", "items")


class FanoutLedgerCorruptError(ValueError):
    """账本不可读、JSON 损坏或结构非法；保留原文件不覆写。"""

    code = "fanout_ledger_corrupt"

    def __init__(self, message: str = "fanout_ledger_corrupt") -> None:
        super().__init__(message)


class FanoutLedgerLockError(OSError):
    """锁文件打开或跨进程加锁失败；fail-closed，禁止建 turn 与账本写入。"""

    code = "fanout_ledger_lock_failed"

    def __init__(self, message: str = "fanout_ledger_lock_failed") -> None:
        super().__init__(message)


def compute_proposal_digest(proposal: dict) -> str:
    """规范 JSON SHA-256；排除易变的 ``created_at``，绑定提案全部业务字段。"""
    if not isinstance(proposal, dict):
        raise ValueError("proposal_must_be_mapping")
    body = {field: proposal.get(field) for field in _DIGEST_FIELDS}
    return canonical_digest(body)


def _lock_error() -> FanoutLedgerLockError:
    return FanoutLedgerLockError("fanout_ledger_lock_failed")


def fanout_ledger_lock(ledger_path: Path):
    """进程内按规范路径 ``RLock`` 互斥，并叠加跨进程文件锁；同线程可重入。"""
    return locked_file(
        Path(ledger_path),
        lock_error_factory=_lock_error,
        acquire_fn=_acquire_file_lock,
        release_fn=_release_file_lock,
        open_fn=open,
    )


def _empty_ledger() -> dict:
    return {"schema": FANOUT_LEDGER_SCHEMA, "fanouts": {}}


def load_fanout_ledger(ledger_path: Path) -> dict:
    path = Path(ledger_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_ledger()
    except (OSError, UnicodeError) as error:
        raise FanoutLedgerCorruptError("fanout_ledger_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise FanoutLedgerCorruptError("fanout_ledger_invalid_json") from error
    if not isinstance(payload, dict) or payload.get("schema") != FANOUT_LEDGER_SCHEMA:
        raise FanoutLedgerCorruptError("fanout_ledger_invalid_schema")
    fanouts = payload.get("fanouts")
    if not isinstance(fanouts, dict):
        raise FanoutLedgerCorruptError("fanout_ledger_invalid_fanouts")
    return {"schema": FANOUT_LEDGER_SCHEMA, "fanouts": dict(fanouts)}


def save_fanout_ledger(ledger_path: Path, payload: dict) -> None:
    """规范 JSON + ``mkstemp`` + fsync + ``os.replace`` 原子替换；失败保留原文件。"""
    blob = _canonical_json(payload).encode("utf-8")
    atomic_write_bytes(Path(ledger_path), blob, prefix=".fanout-")
