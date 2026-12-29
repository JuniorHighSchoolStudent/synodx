"""Runtime GC admission: leases, verified archive/backup read-back and object fences.
Layer 5, standard library only; missing or ambiguous state fails closed.
"""

import hashlib
import os
import secrets
import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.lifecycle.runtime_gc_policy import EVIDENCE_CLASSES
from synodx.telemetry.gc.runtime_lifecycle_scanner import probe_pid_liveness

from synodx.telemetry.gc.runtime_gc_admission_helpers import (
    ARCHIVE_RECEIPT_SCHEMA,
    BACKUP_RECEIPT_SCHEMA,
    GcAdmissionError,
    _ARCHIVES,
    _FENCES,
    _RUNTIME_REL,
    _runtime_base,
    _acquire_reclaim_mutex,
    _archive,
    _entry_hash,
    _expected_manifest,
    _load,
    _policy_digest,
    _reclaim_mutex_path,
    _release_lock,
    _release_reclaim_mutex,
    _sha256,
    _source_manifest,
    _tar_manifest,
    check_leases_and_consumers,
    create_exclusive,
    release_object_fence,
    write_json_atomic,
)

from synodx.telemetry.gc import (
    runtime_gc_admission_helpers as _runtime_gc_admission_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _unlink_temp_preserving_error(path: Path, exc: BaseException) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as cleanup_err:
        try:
            exc.cleanup_failed = True
            exc.cleanup_error = str(cleanup_err)
        except AttributeError:
            pass


def create_verified_runtime_archive(project_root: Path, entry_id: str, target_path: Path,
                                    target_fingerprint: str, *, archive_dir: Path | None = None,
                                    backup_dir: Path | None = None, policy: Mapping | None = None) -> dict:
    """Archive under the object fence; a backup must live outside the archive directory."""
    root = Path(project_root).resolve()
    archive_root = Path(archive_dir).resolve() if archive_dir else (_runtime_base(root) / _ARCHIVES)
    backup_root = Path(backup_dir).resolve() if backup_dir is not None else None
    if backup_root is not None and (backup_root == archive_root
                                    or archive_root in backup_root.parents):
        raise GcAdmissionError("backup_location_not_distinct")
    key, nonce = _entry_hash(entry_id), secrets.token_hex(6)
    archive_file = archive_root / f"archive-{key}.tar"
    tmp_archive = archive_root / f".archive-{key}.{nonce}.tmp.tar"
    from synodx.runtime.paths import reject_reparse_chain
    from synodx.telemetry.gc.runtime_root_layout import (
        format_entry_rel_path,
        resolve_gc_target_path,
        resolve_managed_runtime_layout,
    )
    layout = resolve_managed_runtime_layout(root)
    raw_target = Path(target_path)
    t_res = raw_target.resolve(strict=False)
    rt_res = Path(layout["runtime_root"]).resolve(strict=False)
    phys_target = raw_target
    try:
        cand_rel = t_res.relative_to(root).as_posix()
        rel_path = cand_rel
        if not raw_target.exists():
            mapped = resolve_gc_target_path(layout, cand_rel)
            if mapped is not None:
                phys_target = mapped[0]
    except ValueError:
        try:
            inside_rt = t_res.relative_to(rt_res).as_posix()
            rel_path = format_entry_rel_path(layout, inside_rt, t_res)
        except ValueError:
            raise GcAdmissionError("archive_target_unsupported") from None
    try:
        reject_reparse_chain(phys_target)
    except (OSError, ValueError):
        raise GcAdmissionError("archive_target_unsupported") from None
    try:
        fence, token = acquire_object_fence(root, rel_path, owner_id=f"archive:{entry_id}",
                                            plan_id=f"archive-{key}", plan_digest=target_fingerprint)
        try:
            _archive(Path(phys_target), tmp_archive)
        finally:
            release_object_fence(fence, token)
        digest, size = _sha256(tmp_archive)
        if _sha256(tmp_archive) != (digest, size):
            raise GcAdmissionError("archive_readback_mismatch")
        manifest, expected = _tar_manifest(tmp_archive), _source_manifest(Path(phys_target))
        if manifest is None or expected is None or manifest != expected:
            raise GcAdmissionError("archive_verification_failed")
        os.replace(tmp_archive, archive_file)
    except BaseException as exc:
        _unlink_temp_preserving_error(tmp_archive, exc)
        raise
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
        tmp_backup = backup_root / f".backup-{key}.{nonce}.tmp.tar"
        backup_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(archive_file, tmp_backup)
            if _sha256(tmp_backup) != (digest, size):
                raise GcAdmissionError("backup_archive_mismatch")
            os.replace(tmp_backup, backup_file)
        except BaseException as exc:
            _unlink_temp_preserving_error(tmp_backup, exc)
            raise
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
                 _runtime_base(root) / _ARCHIVES / f"{kind}-{key}.json",
                 _runtime_base(root) / _ARCHIVES / f"{key}.{kind}.json"):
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


def _replace_lock(path: Path, payload: Mapping, token_key: str, expected) -> bool:
    """Swap a lock at most once for an unchanged token; never replace a live owner."""
    ok, stored = _load(path)
    if not ok or not isinstance(stored, Mapping) or stored.get(token_key) != expected:
        return False
    path.unlink(missing_ok=True)
    return create_exclusive(path, payload)


def acquire_object_fence(project_root: Path, rel_path: str, *, owner_id: str, plan_id: str,
                         plan_digest: str) -> tuple[Path, str]:
    norm_rel = str(rel_path).replace("\\", "/").lstrip("/")
    rt_base = (Path(project_root).joinpath(*_RUNTIME_REL)
               if norm_rel.startswith("coordination/.runtime/")
               else _runtime_base(Path(project_root)))
    fence = (rt_base / _FENCES
             / f"{hashlib.sha256(str(rel_path).encode()).hexdigest()}.fence")
    token = secrets.token_hex(16)
    payload = {"fence_token": token, "pid": os.getpid(), "owner_id": owner_id,
               "plan_id": plan_id, "plan_digest": plan_digest, "rel_path": rel_path}
    if not create_exclusive(fence, payload):
        _take_over(fence, payload, "fence_token", probe_pid_liveness, "object_fenced_in_use")
    return fence, token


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


install_facade_bridge(__name__, (_runtime_gc_admission_helpers,))
