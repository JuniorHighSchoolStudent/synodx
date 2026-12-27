"""Runtime GC admission: leases, verified archive/backup read-back and object fences.
Layer 5, standard library only; missing or ambiguous state fails closed.
"""

import hashlib
import json
import math
import os
import secrets
import shutil
import tarfile
import time
from collections.abc import Mapping
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .runtime_gc_policy import EVIDENCE_CLASSES
from .runtime_lifecycle_scanner import probe_pid_liveness

ARCHIVE_RECEIPT_SCHEMA = "runtime-gc-archive-receipt/1"
BACKUP_RECEIPT_SCHEMA = "runtime-gc-backup-receipt/1"
_RUNTIME_REL = ("coordination", ".runtime")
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
    lease_dir = Path(project_root).joinpath(*_RUNTIME_REL, _LEASES)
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
    manifest = _source_manifest(path if path.is_absolute() else Path(root) / path)
    return ("error", None) if not manifest else ("ok", manifest)

def _policy_digest(policy: Mapping | None) -> str:
    body = json.dumps(dict(policy or {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()

def create_verified_runtime_archive(project_root: Path, entry_id: str, target_path: Path,
                                    target_fingerprint: str, *, archive_dir: Path | None = None,
                                    backup_dir: Path | None = None, policy: Mapping | None = None) -> dict:
    """Archive under the object fence; a backup must live outside the archive directory."""
    root = Path(project_root).resolve()
    archive_root = Path(archive_dir).resolve() if archive_dir else root.joinpath(*_RUNTIME_REL,
                                                                                _ARCHIVES)
    backup_root = Path(backup_dir).resolve() if backup_dir is not None else None
    if backup_root is not None and (backup_root == archive_root
                                    or archive_root in backup_root.parents):
        raise GcAdmissionError("backup_location_not_distinct")
    key = _entry_hash(entry_id)
    archive_file = archive_root / f"archive-{key}.tar"
    try:
        rel_path = Path(target_path).resolve().relative_to(root).as_posix()
    except ValueError:
        raise GcAdmissionError("archive_target_unsupported") from None
    fence, token = acquire_object_fence(root, rel_path, owner_id=f"archive:{entry_id}",
                                        plan_id=f"archive-{key}", plan_digest=target_fingerprint)
    try:
        _archive(Path(target_path), archive_file)
    finally:
        release_object_fence(fence, token)
    digest, size = _sha256(archive_file)
    if _sha256(archive_file) != (digest, size):
        raise GcAdmissionError("archive_readback_mismatch")
    manifest, expected = _tar_manifest(archive_file), _source_manifest(Path(target_path))
    if manifest is None or expected is None or manifest != expected:
        archive_file.unlink(missing_ok=True)
        raise GcAdmissionError("archive_verification_failed")
    receipt = {"schema": ARCHIVE_RECEIPT_SCHEMA, "entry_id": entry_id,
               "target_fingerprint": target_fingerprint,
               "archive_path": str(archive_file.resolve()), "sha256": digest,
               "archive_sha256": digest, "archive_size_bytes": size,
               "artifact_manifest": manifest,
               "policy": dict(policy or {}), "policy_digest": _policy_digest(policy),
               "verifier": "runtime-gc-admission/1", "created_at": time.time(),
               "readback_verified": True}
    write_json_atomic(archive_root / f"archive-{key}.json", receipt)
    if backup_root is not None:
        backup_file = backup_root / f"backup-{key}.tar"
        backup_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive_file, backup_file)
        if _sha256(backup_file) != (digest, size):
            raise GcAdmissionError("backup_archive_mismatch")
        backup_receipt = {"schema": BACKUP_RECEIPT_SCHEMA, "entry_id": entry_id,
                          "target_fingerprint": target_fingerprint, "archive_sha256": digest,
                          "backup_path": str(backup_file.resolve()), "backup_sha256": digest,
                          "backup_size_bytes": size, "artifact_manifest": manifest,
                          "created_at": time.time(), "readback_verified": True}
        write_json_atomic(backup_root / f"{key}.backup.json", backup_receipt)
        # The pointer receipt in `gc-archives` closes the CLI chain: admission finds the
        # backup receipt by name, while `backup_path` keeps the real artifact outside.
        write_json_atomic(archive_root / f"{key}.backup.json", backup_receipt)
    return receipt

def _receipt_of(root: Path, target: Mapping, key: str, kind: str, schema: str):
    receipt = None
    for item in (target.get(f"{kind}_receipt"),
                 root.joinpath(*_RUNTIME_REL, _ARCHIVES, f"{kind}-{key}.json"),
                 root.joinpath(*_RUNTIME_REL, _ARCHIVES, f"{key}.{kind}.json")):
        path = Path(item) if isinstance(item, str) and item else item
        if isinstance(path, Path) and path.is_file():
            receipt = _load(path)[1]
            break
    if (not isinstance(receipt, Mapping) or receipt.get("schema") != schema
            or receipt.get("entry_id") != target.get("entry_id")
            or receipt.get("target_fingerprint") != target.get("target_fingerprint")):
        return None
    return receipt

def _digest_of(receipt, kind: str):
    """One authoritative digest per artifact; a plain `sha256` may never disagree."""
    if not isinstance(receipt, Mapping):
        return None
    digest = receipt.get(f"{kind}_sha256")
    if (not isinstance(digest, str) or not digest
            or ("sha256" in receipt and receipt.get("sha256") != digest)):
        return None
    return digest

def _artifact_ok(receipt, kind: str, expected_manifest=None) -> bool:
    """Artifact bytes, stored manifest and (optionally) live content must all agree."""
    artifact = receipt.get(f"{kind}_path") if isinstance(receipt, Mapping) else None
    digest = _digest_of(receipt, kind)
    if digest is None or not isinstance(artifact, str) or not artifact:
        return False
    stored = receipt.get("artifact_manifest")
    try:
        path = Path(artifact)
        manifest = _tar_manifest(path)
        bound = (_sha256(path) == (digest, receipt.get(f"{kind}_size_bytes"))
                 and isinstance(stored, list) and manifest is not None and manifest == stored)
    except OSError:
        return False
    if not bound:
        return False
    return expected_manifest is None or manifest == expected_manifest

def _backup_bound(archive, backup) -> bool:
    """Backup and archive receipts pin one digest and one size in separate homes."""
    digest = _digest_of(archive, "archive")
    if digest is None or not isinstance(backup, Mapping):
        return False
    if (backup.get("archive_sha256") != digest or backup.get("backup_sha256") != digest
            or backup.get("backup_size_bytes") != archive.get("archive_size_bytes")):
        return False
    try:
        archive_path = Path(str(archive.get("archive_path"))).resolve()
        backup_path = Path(str(backup.get("backup_path"))).resolve()
    except (OSError, ValueError):
        return False
    return archive_path.parent not in backup_path.parents

def verify_archive_and_backup(project_root: Path, target: Mapping,
                              policy: Mapping) -> tuple[bool, str]:
    root, key = Path(project_root).resolve(), _entry_hash(target.get("entry_id"))
    need_archive = policy.get("require_archive_verification", True) is True
    mode = policy.get("backup_mode", "required")
    if not need_archive and mode != "required":
        # An explicit local-only exemption skips the read-back entirely; an empty
        # terminal directory has no manifest, so `_expected_manifest` must not run.
        reason = policy.get("local_only_reason")
        if mode != "local_only_exception" or not isinstance(reason, str) or not reason.strip():
            return False, "local_only_reason_missing"
        return True, "archive_skipped_local_only_exception"
    status, expected = _expected_manifest(root, target)
    if status == "error":
        # A named live target that cannot be read is unverifiable, never exempt.
        return False, "archive_verification_failed"
    archive = _receipt_of(root, target, key, "archive", ARCHIVE_RECEIPT_SCHEMA)
    if archive is not None and _digest_of(archive, "archive") is None:
        return False, "archive_verification_failed"
    if policy.get("require_archive_verification", True) is True and not _artifact_ok(
            archive, "archive", expected):
        return False, "archive_verification_failed"
    backup = _receipt_of(root, target, key, "backup", BACKUP_RECEIPT_SCHEMA)
    if mode == "required" and not (_artifact_ok(backup, "backup", expected)
                                   and _backup_bound(archive, backup)):
        return False, "backup_verification_failed"
    if mode == "local_only_exception":
        reason = policy.get("local_only_reason")
        if not isinstance(reason, str) or not reason.strip():
            return False, "local_only_reason_missing"
    elif mode != "required":
        return False, "backup_verification_failed"
    return True, "archive_and_backup_verified"

def verify_target_gc_admission(project_root: Path, target: Mapping, target_path: Path,
                               policy: Mapping, now_ts: float) -> tuple[bool, str]:
    if target.get("evidence_class") not in policy.get("allowed_evidence_classes",
                                                     EVIDENCE_CLASSES):
        return False, "evidence_class_not_reclaimable"
    ok, reason = check_leases_and_consumers(
        Path(project_root), str(target.get("entry_id") or ""), target_path, now_ts)
    if not ok:
        return False, reason
    return verify_archive_and_backup(Path(project_root), target, policy)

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

def _take_over(path: Path, payload: Mapping, token_key: str, probe_fn, code: str, *,
               plan_digest=None) -> None:
    fd = _acquire_reclaim_mutex(_reclaim_mutex_path(path), code)
    try:
        ok, stored = _load(path)
        stale = (isinstance(stored, Mapping) and type(stored.get("pid")) is int
                 and probe_fn(stored["pid"]) == "dead")
        if (not ok or not stale
                or (plan_digest is not None and stored.get("plan_digest") != plan_digest)
                or not _replace_lock(path, payload, token_key, stored.get(token_key))):
            raise GcAdmissionError(code)
    finally:
        _release_reclaim_mutex(fd)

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

def _replace_lock(path: Path, payload: Mapping, token_key: str, expected) -> bool:
    """Swap a lock at most once for an unchanged token; never replace a live owner."""
    ok, stored = _load(path)
    if not ok or not isinstance(stored, Mapping) or stored.get(token_key) != expected:
        return False
    path.unlink(missing_ok=True)
    return create_exclusive(path, payload)

def acquire_object_fence(project_root: Path, rel_path: str, *, owner_id: str, plan_id: str,
                         plan_digest: str) -> tuple[Path, str]:
    fence = Path(project_root).joinpath(
        *_RUNTIME_REL, _FENCES, f"{hashlib.sha256(str(rel_path).encode()).hexdigest()}.fence")
    token = secrets.token_hex(16)
    payload = {"fence_token": token, "pid": os.getpid(), "owner_id": owner_id,
               "plan_id": plan_id, "plan_digest": plan_digest, "rel_path": rel_path}
    if not create_exclusive(fence, payload):
        _take_over(fence, payload, "fence_token", probe_pid_liveness, "object_fenced_in_use")
    return fence, token

def release_object_fence(fence_path: Path, fence_token: str) -> None:
    _release_lock(Path(fence_path), "fence_token", fence_token)

def acquire_plan_lock_safe(lock_path: Path, plan_id: str, plan_digest: str, *,
                           probe_fn=None) -> str:
    path, probe = Path(lock_path), probe_fn or probe_pid_liveness
    token = secrets.token_hex(16)
    payload = {"pid": os.getpid(), "plan_id": plan_id, "plan_digest": plan_digest,
               "lock_token": token}
    if not create_exclusive(path, payload):
        _take_over(path, payload, "lock_token", probe, "plan_lock_in_use", plan_digest=plan_digest)
    return token

def release_plan_lock_safe(lock_path: Path, lock_token: str) -> None:
    _release_lock(Path(lock_path), "lock_token", lock_token)
