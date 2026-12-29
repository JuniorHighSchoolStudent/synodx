"""Extracted submodule ``runtime_gc_admission_helpers`` from ``runtime_gc_admission.py``."""

import hashlib
import json
import math
import os
import tarfile
import time
from collections.abc import Mapping
from pathlib import Path


if os.name == "nt":
    import msvcrt
else:
    import fcntl


ARCHIVE_RECEIPT_SCHEMA = "runtime-gc-archive-receipt/1"


BACKUP_RECEIPT_SCHEMA = "runtime-gc-backup-receipt/1"


_RUNTIME_REL = ("coordination", ".runtime")


def _runtime_base(project_root: Path) -> Path:
    from synodx.telemetry.gc.runtime_root_layout import resolve_managed_runtime_root
    return resolve_managed_runtime_root(project_root)


_ARCHIVES, _LEASES, _FENCES = "gc-archives", "gc-leases", "gc-fences"


class GcAdmissionError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _load(path: Path):
    try:
        return True, json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False, None


def write_json_atomic(path: Path, payload: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _entry_hash(entry_id) -> str:
    return hashlib.sha256(str(entry_id).encode("utf-8")).hexdigest()[:16]


def _verdict(record, now_ts: float) -> str | None:
    if not isinstance(record, Mapping):
        return "lease_state_unknown"
    if record.get("released") is True:
        return None
    if record.get("consumer_ref") or record.get("kind") == "consumer_ref":
        return "active_consumer_reference"
    expires = record.get("expires_at")
    if type(expires) not in (int, float) or not math.isfinite(expires):
        return "lease_state_unknown"
    return "active_read_lease" if expires > now_ts else None


def check_leases_and_consumers(project_root: Path, entry_id: str, target_path: Path,
                               now_ts: float) -> tuple[bool, str]:
    target = Path(target_path)
    ref = target / ".consumer-ref"
    if ref.exists():
        record = _load(ref)[1]
        if not (isinstance(record, Mapping) and record.get("released") is True):
            return False, "active_consumer_reference"
    lease = target / ".gc-lease"
    if lease.exists():
        verdict = _verdict(_load(lease)[1], now_ts)
        if verdict:
            return False, verdict
    lease_dir = _runtime_base(Path(project_root)) / _LEASES
    try:
        with os.scandir(lease_dir) as scan:
            leases = sorted(lease_dir / item.name for item in scan
                            if item.is_file() and item.name.endswith(".json"))
    except FileNotFoundError:
        leases = []
    except OSError:
        return False, "lease_dir_unreadable"
    for path in leases:
        record = _load(path)[1]
        if not isinstance(record, Mapping):
            return False, "lease_state_unknown"
        verdict = _verdict(record, now_ts) if record.get("entry_id") == entry_id else None
        if verdict:
            return False, verdict
    return True, "no_active_leases_or_consumers"


def _sha256(path: Path) -> tuple[str, int]:
    total, size = hashlib.sha256(), 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            total.update(chunk)
            size += len(chunk)
    return total.hexdigest(), size


def _archive(target: Path, destination: Path) -> None:
    if target.is_symlink() or not (target.is_dir() or target.is_file()):
        raise GcAdmissionError("archive_target_unsupported")
    members = ([(item.relative_to(target).as_posix(), item)
                for item in sorted(target.rglob("*"))
                if item.is_file() and not item.is_symlink()]
               if target.is_dir() else [(target.name, target)])
    if not members:
        raise GcAdmissionError("archive_target_unsupported")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(destination, "w", format=tarfile.PAX_FORMAT) as archive:
        for name, item in members:
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = item.stat().st_size, 0, 0o644
            info.uid, info.gid, info.uname, info.gname = 0, 0, "", ""
            with item.open("rb") as handle:
                archive.addfile(info, handle)


def _tar_manifest(path: Path):
    """Read the artifact back as a tar; `None` unless every member is listable."""
    try:
        with tarfile.open(path, "r:*") as archive:
            rows = []
            for member in archive.getmembers():
                source = archive.extractfile(member) if member.isfile() else None
                if member.isfile() and source is None:
                    return None
                if source is not None:
                    rows.append({"name": member.name, "size_bytes": int(member.size),
                                 "sha256": hashlib.sha256(source.read()).hexdigest()})
            return sorted(rows, key=lambda row: row["name"])
    except (OSError, tarfile.TarError):
        return None


def _source_manifest(target: Path):
    """Live manifest of exactly the members `_archive` would store now, else `None`."""
    target = Path(target)
    if target.is_symlink() or not target.exists():
        return None
    members = ([(item.relative_to(target).as_posix(), item)
                for item in sorted(target.rglob("*"))
                if item.is_file() and not item.is_symlink()]
               if target.is_dir() else [(target.name, target)])
    try:
        rows = [{"name": name, "size_bytes": item.stat().st_size,
                 "sha256": _sha256(item)[0]} for name, item in members]
    except OSError:
        return None
    return sorted(rows, key=lambda row: row["name"]) or None


def _expected_manifest(root: Path, target: Mapping):
    """`("skip", None)` without a live path; `("ok", manifest)` or `("error", None)`."""
    rel = target.get("rel_path") or target.get("abs_path")
    if not isinstance(rel, str) or not rel:
        return "skip", None
    path = Path(rel)
    if path.is_absolute():
        resolved_target = path
    else:
        from synodx.telemetry.gc.runtime_root_layout import resolve_gc_target_path, resolve_managed_runtime_layout
        pair = resolve_gc_target_path(resolve_managed_runtime_layout(Path(root).resolve()), rel)
        resolved_target = pair[0] if pair is not None else (Path(root) / path)
    manifest = _source_manifest(resolved_target)
    return ("error", None) if not manifest else ("ok", manifest)


def _policy_digest(policy: Mapping | None) -> str:
    body = json.dumps(dict(policy or {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def create_exclusive(path: Path, payload: Mapping) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
    return True


def _reclaim_mutex_path(lock_path: Path) -> Path:
    """One persistent `.reclaim` file per lock; it is never moved, restored or unlinked."""
    return lock_path.with_name(lock_path.name + ".reclaim")


def _acquire_reclaim_mutex(reclaim: Path, code: str) -> int:
    """Hold the kernel lock on a persistent `.reclaim`; busy means `GcAdmissionError(code)`."""
    fd = os.open(reclaim, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            if os.fstat(fd).st_size < 1:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise GcAdmissionError(code) from None
    return fd


def _release_reclaim_mutex(fd: int) -> None:
    """Drop the kernel lock and close; the `.reclaim` file stays as a stable mutex inode."""
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _release_lock(path: Path, token_key: str, token: str) -> None:
    """Hold the `.reclaim` mutex first, then re-read the lock inside it before unlink.

    A briefly busy mutex is retried a bounded number of times; a live fence is never dropped
    silently on the first contended attempt.
    """
    fd = None
    for _attempt in range(10):
        try:
            fd = _acquire_reclaim_mutex(_reclaim_mutex_path(path), "plan_lock_in_use")
            break
        except GcAdmissionError:
            time.sleep(0.005)
    if fd is None:
        return
    try:
        ok, stored = _load(path)
        if ok and isinstance(stored, Mapping) and stored.get(token_key) == token:
            path.unlink(missing_ok=True)
    finally:
        _release_reclaim_mutex(fd)


def release_object_fence(fence_path: Path, fence_token: str) -> None:
    _release_lock(Path(fence_path), "fence_token", fence_token)
