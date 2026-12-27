"""Persistent capability-evidence store: locked, atomic, corrupt-quarantining."""

import json
import os
import time
from pathlib import Path

from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir, write_json

SCHEMA = 'capability-evidence/1'
HOST_SHARED_TIERS = frozenset({
    'declared', 'observed_catalog', 'verified_readonly_invocation',
})
_LOCK_NAME = '.capability-evidence.lock'
_LOCK_TIMEOUT_SEC = 5.0
_LOCK_STALE_SEC = 60.0


class CapabilityEvidenceStoreError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def evidence_store_path(project_root) -> Path:
    return resolve_project_runtime_dir(project_root) / 'capability-evidence.json'


def global_evidence_store_path(home_dir=None) -> Path:
    root = Path(home_dir) if home_dir is not None else Path.home()
    return root / '.synodx' / 'capability-evidence.json'


def use_global_shared_store(project_root) -> bool:
    if resolve_git_common_dir(project_root) is None:
        return False
    base = resolve_project_runtime_dir(project_root)
    return (not (base / 'model-probes.json').is_file()
            and not (base / 'discovered-models.json').is_file())


def _quarantine(path: Path) -> None:
    suffix = f'.corrupt-{int(time.time())}'
    try:
        path.rename(path.parent / (path.name + suffix))
    except OSError:
        pass


def _records_valid(records) -> bool:
    if not isinstance(records, dict):
        return False
    for pool, models in records.items():
        if not isinstance(pool, str) or not pool.strip() or not isinstance(models, dict):
            return False
        for model, tiers in models.items():
            if not isinstance(model, str) or not model.strip() or not isinstance(tiers, dict):
                return False
            for tier, row in tiers.items():
                if not isinstance(tier, str) or not isinstance(row, dict):
                    return False
    return True


def _load_records_file(path: Path) -> dict:
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        _quarantine(path)
        return {}
    if not isinstance(payload, dict) or payload.get('schema') != SCHEMA:
        _quarantine(path)
        return {}
    records = payload.get('records')
    if not _records_valid(records):
        _quarantine(path)
        return {}
    return records


def load_evidence_records(project_root) -> dict:
    """Return the raw nested records; corrupt files are quarantined, not overwritten."""
    return _load_records_file(evidence_store_path(project_root))


def load_global_evidence_records(home_dir=None) -> dict:
    """Return raw host-shared records; corrupt files are quarantined, not overwritten."""
    return _load_records_file(global_evidence_store_path(home_dir))


class _LockFile:
    """Cross-process advisory lock with stale-lock takeover.

    Each acquisition writes a unique owner token into the lock file; release
    only unlinks when the token still matches, so a stale lock taken over by
    a new owner is never deleted by the old holder's exit.
    """

    def __init__(self, path: Path):
        self._path = path
        self._held = False
        self._token = None

    def __enter__(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SEC
        while True:
            try:
                handle = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._takeover_if_stale() or self._wait(deadline):
                    continue
                raise CapabilityEvidenceStoreError('evidence_store_lock_busy')
            self._token = _owner_token()
            os.write(handle, self._token.encode('utf-8'))
            os.close(handle)
            self._held = True
            return self

    def _wait(self, deadline) -> bool:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
        return True

    def _takeover_if_stale(self) -> bool:
        stale_token = _read_lock_token(self._path)
        if stale_token is None:
            return False
        try:
            age = time.time() - self._path.stat().st_mtime
        except OSError:
            return False
        if age <= _LOCK_STALE_SEC:
            return False
        if _read_lock_token(self._path) != stale_token:
            return False
        try:
            self._path.unlink()
        except OSError:
            return False
        return True

    def _still_owned(self) -> bool:
        try:
            return self._path.read_text(encoding='utf-8') == self._token
        except OSError:
            return False

    def __exit__(self, *_exc):
        if self._held:
            try:
                if self._still_owned():
                    self._path.unlink()
            except OSError:
                pass
            self._held = False
        return False


def _owner_token() -> str:
    return f'{os.getpid()}-{time.monotonic_ns()}-{os.urandom(4).hex()}'


def _read_lock_token(path: Path) -> str | None:
    try:
        return path.read_text(encoding='utf-8')
    except OSError:
        return None


def _update_records_file(path: Path, mutate) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LockFile(path.parent / _LOCK_NAME):
        records = json.loads(json.dumps(_load_records_file(path)))
        updated = mutate(records)
        if not _records_valid(updated):
            raise CapabilityEvidenceStoreError('evidence_records_invalid')
        write_json(path, {'schema': SCHEMA, 'records': updated})
        return updated


def update_evidence_records(project_root, mutate) -> dict:
    """Read-modify-write under the lock; ``mutate(records)`` returns new records."""
    return _update_records_file(evidence_store_path(project_root), mutate)


def update_global_evidence_records(mutate, *, home_dir=None) -> dict:
    """Read-modify-write the global store under its lock."""
    return _update_records_file(global_evidence_store_path(home_dir), mutate)
