"""Layer 4: Single-use trusted wave write-back handoff barrier."""
from __future__ import annotations
import json
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    is_active_scheduler_lease_covering,
)
from synodx.runtime.io_primitives import HEX64_LOWER_RE
from synodx.runtime.paths import (
    is_reparse_point,
    reject_reparse_chain,
    resolve_project_runtime_dir,
)
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_writeset,
)
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_bytes,
    canonical_json,
    locked_file,
)
_WAVE_HANDOFF_SCHEMA = "wave-handoff/1"
_STATE_DIRNAME = "wave-handoff"
_STATES = frozenset({
    "reserved", "running", "publishing", "completed", "hold", "quarantine",
})

class _HandoffError(ValueError):

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

def _fail(code: str, **extra: object) -> dict:
    out: dict = {"ok": False, "code": code}
    out.update(extra)
    return out

def _conflict(code: str, **extra: object) -> dict:
    out: dict = {"code": code}
    out.update(extra)
    return out

def _reject(code: str, **extra: object) -> tuple:
    return _conflict(code, **extra), [], []

def _error_code(exc: BaseException) -> str:
    if isinstance(exc, _HandoffError):
        return exc.code
    return "wave_handoff_persist_failed"

def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(HEX64_LOWER_RE.fullmatch(value))

def _valid_path_list(value: object) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value)

def _ensure_safe_path(path: Path) -> None:
    try:
        reject_reparse_chain(path)
    except ValueError as exc:
        raise _HandoffError("wave_handoff_reparse_path_rejected") from exc
    if is_reparse_point(path):
        raise _HandoffError("wave_handoff_reparse_path_rejected")

def _validate_record(raw: object) -> dict:
    if not isinstance(raw, dict) or raw.get("schema") != _WAVE_HANDOFF_SCHEMA:
        raise _HandoffError("wave_handoff_corrupt")
    for field in ("wave_key", "payload_digest", "nonce"):
        if not _is_hex64(raw.get(field)):
            raise _HandoffError("wave_handoff_corrupt")
    generation = raw.get("generation")
    if type(generation) is not int or generation < 1:
        raise _HandoffError("wave_handoff_corrupt")
    paths = raw.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise _HandoffError("wave_handoff_corrupt")
    if raw.get("state") not in _STATES:
        raise _HandoffError("wave_handoff_corrupt")
    lease_id = raw.get("lease_id")
    if lease_id is not None and (not isinstance(lease_id, str) or not lease_id.strip()):
        raise _HandoffError("wave_handoff_corrupt")
    if not all(isinstance(raw.get(f), list) and all(isinstance(p, str) for p in raw.get(f)) for f in ("changed", "deleted")):
        raise _HandoffError("wave_handoff_corrupt")
    if not isinstance(raw.get("code"), str) or not raw.get("code"):

        raise _HandoffError("wave_handoff_corrupt")
    return dict(raw)

def _read_record(path: Path) -> dict | None:
    if not path.exists():
        return None
    _ensure_safe_path(path)
    if not path.is_file():
        raise _HandoffError("wave_handoff_corrupt")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _HandoffError("wave_handoff_corrupt") from exc
    return _validate_record(loaded)

def _write_record(path: Path, record: dict) -> None:
    validated = _validate_record(record)
    _ensure_safe_path(path)
    atomic_write_bytes(path, canonical_json(validated).encode("utf-8"), prefix=".wave-handoff-")

def _try_write(path: Path, record: dict) -> bool:
    try:
        _write_record(path, record)
        return True
    except (OSError, ValueError):
        return False

class WaveHandoff:
    """Single-use, key-serialized wave write-back barrier."""

    def __init__(self, root: Path | str, *, wave_key: str, payload_digest: str, paths) -> None:
        try:
            root_path = Path(root).absolute()
        except TypeError as exc:
            raise ValueError("wave_handoff_invalid_root") from exc
        _ensure_safe_path(root_path)
        if not root_path.is_dir():
            raise ValueError("wave_handoff_invalid_root")
        if not _is_hex64(wave_key):
            raise ValueError("wave_handoff_invalid_wave_key")
        if not _is_hex64(payload_digest):
            raise ValueError("wave_handoff_invalid_payload_digest")
        try:
            normalized = normalize_writeset(paths)
        except ClaimConflictError as exc:
            raise ValueError("wave_handoff_invalid_paths") from exc
        self.root = root_path
        self.wave_key = wave_key
        self.payload_digest = payload_digest
        self.paths = tuple(normalized)
        self._nonce: str | None = None
        self._generation: int | None = None
        self._lease_id: str | None = None
        self._publish_attempted = False
        self._ensure_project_paths_safe()
        runtime_dir = resolve_project_runtime_dir(root_path)
        _ensure_safe_path(runtime_dir)
        self._runtime_dir = runtime_dir

    def _ensure_project_paths_safe(self) -> None:
        _ensure_safe_path(self.root)
        for rel in self.paths:
            _ensure_safe_path(self.root.joinpath(*rel.split("/")))

    def _record_path(self) -> Path:
        _ensure_safe_path(self._runtime_dir)
        target = self._runtime_dir / _STATE_DIRNAME / f"{self.wave_key}.json"
        _ensure_safe_path(target)
        return target

    def _run(self, operation: Callable[[Path], object], *, triple: bool = False,
             check_paths: bool = True):
        try:
            if check_paths:
                self._ensure_project_paths_safe()
            target = self._record_path()
            with locked_file(
                target,
                lock_error_factory=lambda: _HandoffError("wave_handoff_lock_failed"),
            ):
                return operation(target)
        except (OSError, ValueError) as exc:
            code = _error_code(exc)
            return _reject(code) if triple else _fail(code)

    def _cas_identity_mismatch(self, record: Mapping, *, include_lease: bool = False) -> str | None:
        if self._generation is None or self._nonce is None:
            return "wave_handoff_identity_mismatch"
        if (record.get("wave_key") != self.wave_key
                or record.get("generation") != self._generation
                or record.get("nonce") != self._nonce
                or record.get("payload_digest") != self.payload_digest
                or record.get("paths") != list(self.paths)):
            return "wave_handoff_identity_mismatch"
        if include_lease:
            if not isinstance(self._lease_id, str) or not self._lease_id:
                return "wave_handoff_lease_identity_mismatch"
            if record.get("lease_id") != self._lease_id:
                return "wave_handoff_lease_identity_mismatch"
        return None

    def reserve(self) -> dict:
        return self._run(self._reserve_locked)

    def _reserve_locked(self, target: Path) -> dict:
        existing = _read_record(target)
        if existing is not None:
            if existing["payload_digest"] != self.payload_digest:
                return _fail("wave_handoff_payload_digest_conflict", status="hold", state=existing["state"])
            if existing["paths"] != list(self.paths):
                return _fail("wave_handoff_paths_conflict", status="hold", state=existing["state"])
            out = _fail("wave_handoff_hold", status="hold", state=existing["state"])
            if existing["state"] == "completed":
                out["projection"] = {"changed": list(existing["changed"]), "deleted": list(existing["deleted"])}
            return out
        nonce = secrets.token_hex(32)
        record = {
            "schema": _WAVE_HANDOFF_SCHEMA,
            "wave_key": self.wave_key,
            "generation": 1,
            "nonce": nonce,
            "payload_digest": self.payload_digest,
            "paths": list(self.paths),
            "state": "reserved",
            "lease_id": None,
            "changed": [],
            "deleted": [],
            "code": "reserved",
        }
        _write_record(target, record)
        self._generation = 1
        self._nonce = nonce
        self._lease_id = None
        return {"ok": True, "code": "ok", "state": "reserved", "generation": 1}

    def bind(self, lease_id: str) -> dict:
        return self._run(lambda target: self._bind_locked(target, lease_id))

    def _bind_locked(self, target: Path, lease_id: str) -> dict:
        record = _read_record(target)
        if record is None:
            return _fail("wave_handoff_not_reserved")
        mismatch = self._cas_identity_mismatch(record)
        if mismatch is not None:
            return _fail(mismatch)
        if record["state"] != "reserved":
            return _fail("wave_handoff_state_not_reserved", state=record["state"])
        if record.get("lease_id") is not None:
            return _fail("wave_handoff_identity_mismatch")
        if (not isinstance(lease_id, str) or lease_id != lease_id.strip()
                or not is_active_scheduler_lease_covering(self.root, lease_id, self.paths)):
            return _fail("wave_handoff_lease_not_active")
        record.update(state="running", lease_id=lease_id, code="running")
        _write_record(target, record)
        self._lease_id = lease_id
        return {"ok": True, "code": "ok", "state": "running"}

    def cancel(self) -> dict:
        return self._run(self._cancel_locked, check_paths=False)

    def _cancel_locked(self, target: Path) -> dict:
        record = _read_record(target)
        if record is None:
            return _fail("wave_handoff_not_reserved")
        mismatch = self._cas_identity_mismatch(record)
        if mismatch is not None:
            return _fail(mismatch)
        if record["state"] not in ("reserved", "running"):
            return _fail("wave_handoff_not_cancellable", state=record["state"])
        record.update(state="hold", code="wave_handoff_cancelled", changed=[], deleted=[])
        _write_record(target, record)
        return {"ok": True, "code": "ok", "state": "hold", "cancelled": True}

    def publish(self, callback: Callable[[], tuple]) -> tuple:
        if not callable(callback):
            return _reject("wave_handoff_callback_invalid")
        return self._run(lambda target: self._publish_locked(target, callback), triple=True)

    def _publish_locked(self, target: Path, callback: Callable[[], tuple]) -> tuple:
        record = _read_record(target)
        if record is None:
            return _reject("wave_handoff_not_reserved")
        if self._publish_attempted:
            return _reject("wave_handoff_not_replayable")
        mismatch = self._cas_identity_mismatch(record)
        if mismatch is not None:
            return _reject(mismatch)
        state = record["state"]
        if state != "running":
            code = ("wave_handoff_not_replayable"
                    if state in ("publishing", "quarantine")
                    else "wave_handoff_not_running")
            return _reject(code, state=state)
        mismatch = self._cas_identity_mismatch(record, include_lease=True)
        if mismatch is not None:
            return _reject(mismatch)
        self._publish_attempted = True
        if not is_active_scheduler_lease_covering(self.root, record["lease_id"], self.paths):
            self._finish_quarantine(target, record, "wave_handoff_lease_not_active")
            return _reject("wave_handoff_lease_not_active")
        self._ensure_project_paths_safe()
        record.update(state="publishing", code="publishing")
        try:
            _write_record(target, record)
        except (OSError, ValueError):
            return _reject("wave_handoff_persist_failed")
        try:
            result = callback()
        except BaseException as exc:
            self._finish_quarantine(target, record, "wave_handoff_callback_exception")
            if isinstance(exc, Exception):
                return _reject("wave_handoff_callback_exception")
            raise
        if not self._identity_intact(target, record):
            self._finish_quarantine(target, record, "wave_handoff_identity_changed")
            return _reject("wave_handoff_identity_changed")
        if not is_active_scheduler_lease_covering(
            self.root, record["lease_id"], record["paths"],
        ):
            self._finish_quarantine(target, record, "wave_handoff_lease_lost")
            return _reject("wave_handoff_lease_lost")
        return self._commit_result(target, record, result)

    def _identity_intact(self, target: Path, original: Mapping) -> bool:
        try:
            attrs_match = (
                self.wave_key == original["wave_key"]
                and self._generation == original["generation"]
                and self._nonce == original["nonce"]
                and self.payload_digest == original["payload_digest"]
                and tuple(self.paths) == tuple(original["paths"])
                and self._lease_id == original["lease_id"]
            )
            if not attrs_match:
                return False
            record = _read_record(target)
        except (OSError, ValueError, TypeError, KeyError):
            return False
        if record is None or record.get("state") != "publishing":
            return False
        return self._cas_identity_mismatch(record, include_lease=True) is None

    def _commit_result(self, target: Path, original: Mapping, result: object) -> tuple:
        if not isinstance(result, (tuple, list)) or len(result) != 3:
            self._finish_quarantine(target, original, "wave_handoff_callback_result_invalid")
            return _reject("wave_handoff_callback_result_invalid")
        conflict, changed, deleted = result
        if conflict is not None:
            conflict_out = dict(conflict) if isinstance(conflict, Mapping) else {}
            raw_code = conflict_out.get("code")
            code = raw_code if isinstance(raw_code, str) and raw_code else "wave_handoff_conflict"
            conflict_out["code"] = code
            self._mark_publishing_outcome(target, "hold", code, [], [])
            return conflict_out, [], []
        if not _valid_path_list(changed) or not _valid_path_list(deleted):
            self._finish_quarantine(target, original, "wave_handoff_callback_result_invalid")
            return _reject("wave_handoff_callback_result_invalid")
        ok = self._mark_publishing_outcome(target, "completed", "ok", list(changed), list(deleted))
        if not ok:
            return _reject("wave_handoff_persist_failed")
        return result if isinstance(result, tuple) else (None, changed, deleted)

    def _mark_publishing_outcome(
        self, target: Path, state: str, code: str, changed: list[str], deleted: list[str],
    ) -> bool:
        try:
            record = _read_record(target)
        except (OSError, ValueError):
            return False
        if record is None or record.get("state") != "publishing":
            return False
        if self._cas_identity_mismatch(record, include_lease=True) is not None:
            return False
        record.update(state=state, code=code, changed=list(changed), deleted=list(deleted))
        if _try_write(target, record):
            return True
        record.update(state="quarantine", code="wave_handoff_persist_failed", changed=[], deleted=[])
        _try_write(target, record)
        return False

    def _finish_quarantine(self, target: Path, original: Mapping, code: str) -> bool:
        record: dict | None = None
        try:
            current = _read_record(target)
        except (OSError, ValueError):
            current = None
        if current is not None:
            if (current.get("state") in ("running", "publishing")
                    and current.get("wave_key") == original.get("wave_key")
                    and current.get("generation") == original.get("generation")
                    and current.get("nonce") == original.get("nonce")):
                record = dict(current)
        elif not target.exists() and "schema" in original:
            record = dict(original)
        if record is None:
            return False
        record.update(state="quarantine", code=code, changed=[], deleted=[])
        return _try_write(target, record)
