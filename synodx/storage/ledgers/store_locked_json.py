"""Layer 3: 共享锁与原子写原语 —— canonical JSON、文件锁与原子替换的唯一实现。

只依赖标准库。各领域账本一律复用本模块，避免锁粒度、摘要口径与原子写语义各自实现一份
而漂移；打开或加锁失败由调用方注入领域错误类型，保持 fail-closed。
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path

from synodx.runtime.io_primitives import (
    acquire_file_lock,
    atomic_write_bytes,
    atomic_write_compact_json,
    atomic_write_json,
    canonical_digest,
    canonical_json,
    release_file_lock,
)

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_HELD = threading.local()


def _acquire_file_lock_bounded(handle, deadline: float) -> None:
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as err:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise err
            time.sleep(min(0.01, rem))


@contextlib.contextmanager
def locked_file(
    path, *, lock_error_factory, acquire_fn=None, release_fn=None,
    open_fn=None, timeout_sec: float | None = None,
):
    """进程内规范路径 ``RLock``（同线程可重入）+ ``.lock`` 文件锁；失败抛领域错误。

    ``acquire_fn`` / ``release_fn`` / ``open_fn`` 供调用方注入替身；打开或加锁失败一律
    调用 ``lock_error_factory()`` 抛错，禁止无锁写入。
    """
    target = Path(path)
    deadline = None if timeout_sec is None else (time.monotonic() + max(0.0, float(timeout_sec)))
    acquire = acquire_fn or (
        acquire_file_lock if deadline is None else (lambda h: _acquire_file_lock_bounded(h, deadline))
    )
    release, opener = release_fn or release_file_lock, open_fn or open
    key = os.path.normcase(str(target.resolve()))
    lock_path = target.with_name(target.name + ".lock")
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    got_rlock = lock.acquire() if deadline is None else lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not got_rlock:
        raise lock_error_factory()
    try:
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
    finally:
        lock.release()


def dir_lock(directory) -> threading.RLock:
    """按规范化绝对路径返回进程内共享 ``RLock``；与 ``locked_file`` 复用同一把锁。"""
    key = os.path.normcase(str(Path(directory).resolve()))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())
