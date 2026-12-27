"""Extracted submodule ``store_schema_helpers`` from ``store.py``."""

import hashlib
import json
import os
import threading
from pathlib import Path


_PROTECTED_UPDATE_FIELDS = frozenset({
    'revision', 'schema', 'config_digest', 'config', 'steps', 'current_step',
    'work_facts', 'history_index', 'lifecycle_receipts',
})


PROJECT_SEMANTIC_STORE_BOOTSTRAP_CONFIG = {
    'schema': 'project-semantic-store-bootstrap/1',
    'mode': 'semantic_checkpoint_only',
    'capacity_records_consumed_by_scheduler': False,
}


PROJECT_SEMANTIC_STORE_BOOTSTRAP_STEPS = ['semantic-store-bootstrap']


def canonical_digest(value):
    """唯一规范摘要：sorted/compact/ensure_ascii=False UTF-8 的 SHA256。"""
    text = json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class PausedError(RuntimeError):
    """状态已暂停，begin 拒绝派发新步骤；runner 据此返回最新状态而不记 failed。"""


class PublicationPendingError(RuntimeError):
    """begin 的输入 revision 未完整发布，拒绝本次派发而不修改状态。"""


_held = set()


_held_lock = threading.Lock()


class file_lock:
    """跨平台文件锁；非阻塞模式下若已持有则立即抛 BlockingIOError。"""

    def __init__(self, path, blocking=True):
        self.path = str(Path(path).resolve())
        self.blocking = blocking
        self._file = None
        self._acquired = False

    def __enter__(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with _held_lock:
            if not self.blocking and self.path in _held:
                raise BlockingIOError(13, 'lock already held', self.path)
        self._file = open(self.path, 'a+b')
        if os.name == 'nt':
            import msvcrt
            self._file.seek(0, 2)
            if self._file.tell() == 0:
                self._file.write(b'\0')
                self._file.flush()
            self._file.seek(0)
            mode = msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(self._file.fileno(), mode, 1)
            except OSError as exc:
                self._file.close()
                self._file = None
                if not self.blocking:
                    raise BlockingIOError(
                        exc.errno, 'lock busy', self.path) from exc
                raise
        else:
            import fcntl
            op = fcntl.LOCK_EX
            if not self.blocking:
                op |= fcntl.LOCK_NB
            try:
                fcntl.flock(self._file.fileno(), op)
            except OSError:
                self._file.close()
                self._file = None
                raise
        with _held_lock:
            _held.add(self.path)
        self._acquired = True
        return self

    def __exit__(self, *exc):
        if self._file is not None:
            if os.name == 'nt':
                import msvcrt
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            self._file.close()
            self._file = None
        if self._acquired:
            with _held_lock:
                _held.discard(self.path)
            self._acquired = False
        return False
