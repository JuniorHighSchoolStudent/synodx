"""Layer 5 restore engine: staged, fail-closed archive extraction."""

from __future__ import annotations

import hashlib
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
from synodx.storage.ledgers.store_locked_json import atomic_write_bytes
from synodx.telemetry.gc.archive_compressor_primitives import ARCHIVE_FILENAME, MANIFEST_FILENAME, RequestArchiveCompressionError, _load_manifest, _require_safe_path, _sha256_file, _validate_request_id
from synodx.telemetry.gc.archive_tar_io import _check_tar_member, _verify_gzip_integrity


def _validate_archive_members(archive_path: Path, files: Sequence[Mapping]) -> None:
    expected = {item["rel_path"]: item for item in files}
    seen: set[str] = set()
    _verify_gzip_integrity(archive_path)
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                _check_tar_member(member, expected, seen)
    except RequestArchiveCompressionError:
        raise
    except Exception as exc:
        raise RequestArchiveCompressionError(
            "archive_read_error", f"{archive_path}: {exc}") from exc
    if seen != set(expected):
        raise RequestArchiveCompressionError(
            "archive_member_mismatch", "archive member set mismatch")


def _check_restore_conflicts(dest_dir: Path, files: Sequence[Mapping],
                             overwrite: bool) -> None:
    for item in files:
        rel = item["rel_path"]
        target = dest_dir / rel
        parts = rel.split("/")
        current = dest_dir
        for part in parts[:-1]:
            current = current / part
            if is_reparse_point(current):
                raise RequestArchiveCompressionError(
                    "unsafe_restore_target", f"reparse parent: {current}")
            if current.exists() and not current.is_dir():
                raise RequestArchiveCompressionError(
                    "unsafe_restore_target", f"not a directory: {current}")
        if is_reparse_point(target):
            raise RequestArchiveCompressionError(
                "restore_target_exists", f"reparse target: {rel}")
        if not target.exists():
            continue
        if not target.is_file() or target.is_dir():
            raise RequestArchiveCompressionError(
                "restore_target_exists", f"target is not a file: {rel}")
        if not overwrite and _sha256_file(target) != item["sha256"]:
            raise RequestArchiveCompressionError(
                "restore_target_exists", f"conflicting file: {rel}")


def _ensure_safe_dest_parent(dest_dir: Path, rel: str) -> None:
    try:
        reject_reparse_chain(dest_dir)
    except ValueError as exc:
        raise RequestArchiveCompressionError("unsafe_restore_target", str(exc)) from exc
    if not dest_dir.exists():
        dest_dir.mkdir(parents=True, exist_ok=True)
    current = dest_dir
    for part in rel.split("/")[:-1]:
        current = current / part
        if is_reparse_point(current):
            raise RequestArchiveCompressionError(
                "unsafe_restore_target", f"reparse parent: {current}")
        if current.exists() and not current.is_dir():
            raise RequestArchiveCompressionError(
                "unsafe_restore_target", f"not a directory: {current}")
        if not current.exists():
            current.mkdir()


def _stage_archive_members(archive_path: Path, files: Sequence[Mapping],
                           staging_dir: Path) -> list[str]:
    expected = {item["rel_path"]: item for item in files}
    staged: list[str] = []
    seen: set[str] = set()
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                rel = _check_tar_member(member, expected, seen)
                item = expected[rel]
                stream = archive.extractfile(member)
                if stream is None:
                    raise RequestArchiveCompressionError(
                        "archive_read_error", f"cannot read member: {rel}")
                data = stream.read()
                if (len(data) != item["size"]
                        or hashlib.sha256(data).hexdigest() != item["sha256"]):
                    raise RequestArchiveCompressionError(
                        "archive_content_mismatch", f"digest mismatch: {rel}")
                target = staging_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                staged.append(rel)
    except RequestArchiveCompressionError:
        raise
    except Exception as exc:
        raise RequestArchiveCompressionError(
            "archive_read_error", f"{archive_path}: {exc}") from exc
    if seen != set(expected):
        missing = sorted(set(expected) - seen)
        raise RequestArchiveCompressionError(
            "archive_member_mismatch", f"missing members: {missing}")
    return staged


def _write_staged_files(staging_dir: Path, staged: Sequence[str],
                        files: Sequence[Mapping], dest_dir: Path,
                        overwrite: bool) -> list[str]:
    expected = {item["rel_path"]: item for item in files}
    restored: list[str] = []
    for rel in staged:
        item = expected[rel]
        data = (staging_dir / rel).read_bytes()
        if (len(data) != item["size"]
                or hashlib.sha256(data).hexdigest() != item["sha256"]):
            raise RequestArchiveCompressionError(
                "restore_verification_failed", f"staged mismatch: {rel}")
        target = dest_dir / rel
        _ensure_safe_dest_parent(dest_dir, rel)
        if is_reparse_point(target):
            raise RequestArchiveCompressionError(
                "restore_target_exists", f"reparse target: {rel}")
        if target.exists():
            if not target.is_file():
                raise RequestArchiveCompressionError(
                    "restore_target_exists", f"target is not a file: {rel}")
            if not overwrite and _sha256_file(target) != item["sha256"]:
                raise RequestArchiveCompressionError(
                    "restore_target_exists", f"conflicting file: {rel}")
        atomic_write_bytes(target, data)
        if (target.stat().st_size != item["size"]
                or _sha256_file(target) != item["sha256"]):
            raise RequestArchiveCompressionError(
                "restore_verification_failed", f"restored mismatch: {rel}")
        restored.append(rel)
    return restored


def _extract_archive_files(archive_path: Path, files: Sequence[Mapping],
                           dest_dir: Path, overwrite: bool) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="request-archive-restore-") as tmp:
        staging_dir = Path(tmp)
        staged = _stage_archive_members(archive_path, files, staging_dir)
        return _write_staged_files(staging_dir, staged, files, dest_dir, overwrite)


def restore_request_archive(root: Path, request_id: str, *,
                            target_dir: Path | None = None,
                            overwrite: bool = False) -> dict:
    rid = _validate_request_id(request_id)
    root_path = _require_safe_path(Path(root))
    root_resolved = root_path.resolve(strict=False)
    req_dir = _require_safe_path(root_resolved / "coordination" / "requests" / rid,
                                 "unsafe_request_path")
    if not req_dir.is_dir() or is_reparse_point(req_dir):
        raise RequestArchiveCompressionError(
            "request_archive_not_found", f"request directory missing: {rid}")
    manifest_path = req_dir / MANIFEST_FILENAME
    archive_path = req_dir / ARCHIVE_FILENAME
    if not manifest_path.is_file() or is_reparse_point(manifest_path):
        raise RequestArchiveCompressionError(
            "missing_archive_manifest", f"manifest missing: {manifest_path}")
    manifest = _load_manifest(manifest_path)
    if not archive_path.is_file() or is_reparse_point(archive_path):
        raise RequestArchiveCompressionError(
            "missing_archive", f"archive missing: {archive_path}")
    if _sha256_file(archive_path) != manifest["archive_sha256"]:
        raise RequestArchiveCompressionError(
            "archive_digest_mismatch", "archive sha256 mismatch")
    dest_dir = Path(target_dir) if target_dir is not None else req_dir
    try:
        reject_reparse_chain(dest_dir)
    except ValueError as exc:
        raise RequestArchiveCompressionError("unsafe_restore_target", str(exc)) from exc
    files = manifest["files"]
    _validate_archive_members(archive_path, files)
    _check_restore_conflicts(dest_dir, files, overwrite)
    restored = _extract_archive_files(archive_path, files, dest_dir, overwrite)
    return {
        "ok": True,
        "status": "restored",
        "request_id": rid,
        "target_dir": str(dest_dir),
        "restored_files": restored,
        "restored_count": len(restored),
        "verified_files": len(restored),
    }
