"""Layer 3: 共享锁与原子写原语 —— canonical JSON、文件锁与原子替换的唯一实现。

只依赖标准库。各领域账本一律复用本模块，避免锁粒度、摘要口径与原子写语义各自实现一份
而漂移；打开或加锁失败由调用方注入领域错误类型，保持 fail-closed。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_HELD = threading.local()


def canonical_json(value: object) -> str:
    """键排序、紧凑分隔、不转义非 ASCII 的规范 JSON。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def acquire_file_lock(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        return
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def release_file_lock(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    with contextlib.suppress(OSError):
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def locked_file(path, *, lock_error_factory, acquire_fn=None, release_fn=None, open_fn=None):
    """进程内规范路径 ``RLock``（同线程可重入）+ ``.lock`` 文件锁；失败抛领域错误。

    ``acquire_fn`` / ``release_fn`` / ``open_fn`` 供调用方注入替身；打开或加锁失败一律
    调用 ``lock_error_factory()`` 抛错，禁止无锁写入。
    """
    target, acquire = Path(path), acquire_fn or acquire_file_lock
    release, opener = release_fn or release_file_lock, open_fn or open
    key = os.path.normcase(str(target.resolve()))
    lock_path = target.with_name(target.name + ".lock")
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        held = getattr(_HELD, "keys", None)
        if held is None:
            held = _HELD.keys = set()
        if key in held:
            yield
            return
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = opener(lock_path, "a+b")
        except OSError as error:
            raise lock_error_factory() from error
        try:
            try:
                acquire(handle)
            except OSError as error:
                raise lock_error_factory() from error
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
                release(handle)
        finally:
            handle.close()


def atomic_write_bytes(path, data: bytes, *, prefix: str = ".atomic-") -> None:
    """``mkstemp`` + 完整写入 + ``fsync`` + ``os.replace``；失败清理临时件并保留原文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=os.fspath(target.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_json(path, payload: object, *, prefix: str = ".json-",
                      indent: int | None = 2, sort_keys: bool = False,
                      separators: tuple[str, str] | None = None,
                      trailing_newline: bool = True) -> None:
    """基于 ``atomic_write_bytes`` 原子写 UTF-8 JSON，可配置分隔符与尾部换行。"""
    text = json.dumps(payload, sort_keys=sort_keys, indent=indent, ensure_ascii=False,
                      separators=separators)
    if trailing_newline:
        text += "\n"
    atomic_write_bytes(path, text.encode("utf-8"), prefix=prefix)


def atomic_write_compact_json(path, payload: object) -> None:
    """紧凑 JSON（无缩进、``','``/``':'`` 分隔、无尾换行），复用单一写实现。"""
    atomic_write_json(path, payload, indent=None, separators=(",", ":"), trailing_newline=False)


def dir_lock(directory) -> threading.RLock:
    """按规范化绝对路径返回进程内共享 ``RLock``；与 ``locked_file`` 复用同一把锁。"""
    key = os.path.normcase(str(Path(directory).resolve()))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())
