"""Layer 5 tar/gzip I/O: deterministic archive creation, verification and recovery."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import os
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
from synodx.storage.ledgers.store_locked_json import atomic_write_json
from synodx.telemetry.gc.archive_compressor_primitives import ARCHIVE_FILENAME, MANIFEST_FILENAME, RequestArchiveCompressionError, _build_manifest, _load_manifest, _sha256_file, _validate_tar_member


def _verify_gzip_integrity(archive_path: Path) -> None:
    try:
        with Path(archive_path).open("rb") as raw:
            with gzip.GzipFile(filename="", mode="rb", fileobj=raw) as stream:
                while stream.read(1024 * 1024):
                    pass
    except Exception as exc:
        raise RequestArchiveCompressionError(
            "archive_read_error", f"{archive_path}: {exc}") from exc


def _check_tar_member(member: tarfile.TarInfo, expected: Mapping, seen: set[str]) -> str:
    rel = _validate_tar_member(member)
    if rel in seen:
        raise RequestArchiveCompressionError("archive_member_mismatch", f"duplicate member: {rel}")
    if rel not in expected:
        raise RequestArchiveCompressionError("archive_member_mismatch", f"unexpected member: {rel}")
    if member.size != expected[rel]["size"]:
        raise RequestArchiveCompressionError("archive_content_mismatch", f"size mismatch: {rel}")
    seen.add(rel)
    return rel


def _verify_archive_contents(archive_path: Path,
                             expected_files: Sequence[Mapping]) -> None:
    expected = {item["rel_path"]: item for item in expected_files}
    if len(expected) != len(expected_files):
        raise RequestArchiveCompressionError(
            "archive_member_mismatch", "duplicate expected paths")
    seen: set[str] = set()
    members: list[tuple[str, tarfile.TarInfo]] = []
    _verify_gzip_integrity(archive_path)
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                members.append((_check_tar_member(member, expected, seen), member))
            if seen != set(expected):
                raise RequestArchiveCompressionError(
                    "archive_member_mismatch", f"missing members: {sorted(set(expected) - seen)}")
            with tempfile.TemporaryDirectory(prefix="request-archive-verify-") as tmp:
                base = Path(tmp)
                for rel, member in members:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise RequestArchiveCompressionError(
                            "archive_read_error", f"cannot read member: {rel}")
                    target = base / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(stream.read())
                    expected_file = expected[rel]
                    if (target.stat().st_size != expected_file["size"]
                            or _sha256_file(target) != expected_file["sha256"]):
                        raise RequestArchiveCompressionError(
                            "archive_content_mismatch", f"digest mismatch: {rel}")
    except RequestArchiveCompressionError:
        raise
    except Exception as exc:
        raise RequestArchiveCompressionError(
            "archive_read_error", f"{archive_path}: {exc}") from exc


def _write_deterministic_archive(tmp_path: Path, req_dir: Path,
                                 files: Sequence[Mapping]) -> None:
    with Path(tmp_path).open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w") as archive:
                for item in sorted(files, key=lambda value: value["rel_path"]):
                    rel = item["rel_path"]
                    data = (req_dir / rel).read_bytes()
                    if (len(data) != item["size"]
                            or hashlib.sha256(data).hexdigest() != item["sha256"]):
                        raise RequestArchiveCompressionError(
                            "source_file_drifted", f"source changed: {rel}")
                    info = tarfile.TarInfo(name=rel)
                    info.size = len(data)
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.mode = 0o644
                    info.type = tarfile.REGTYPE
                    archive.addfile(info, io.BytesIO(data))


def _verify_source_files(req_dir: Path, files: Sequence[Mapping]) -> None:
    for item in files:
        rel = item["rel_path"]
        source = req_dir / rel
        try:
            reject_reparse_chain(source)
        except ValueError as exc:
            raise RequestArchiveCompressionError(
                "source_file_drifted", f"{rel}: {exc}") from exc
        if not source.is_file():
            raise RequestArchiveCompressionError(
                "source_file_drifted", f"missing source: {rel}")
        stat = source.stat()
        if (stat.st_size != item["size"]
                or _sha256_file(source) != item["sha256"]):
            raise RequestArchiveCompressionError(
                "source_file_drifted", f"source changed: {rel}")


def _verify_isolated_restore(archive_path: Path, expected_files: Sequence[Mapping], *,
                             verify_archive_contents_fn=None) -> None:
    if verify_archive_contents_fn is None:
        raise ValueError("verify_archive_contents_fn_required")
    verify_archive_contents_fn(archive_path, expected_files)


def _create_fresh_archive(req_dir: Path, request_id: str,
                          expected_files: Sequence[Mapping], *,
                          verify_archive_contents_fn=None) -> dict:
    if verify_archive_contents_fn is None:
        raise ValueError("verify_archive_contents_fn_required")
    try:
        reject_reparse_chain(req_dir)
    except ValueError as exc:
        raise RequestArchiveCompressionError("unsafe_request_path", str(exc)) from exc
    _verify_source_files(req_dir, expected_files)
    with tempfile.NamedTemporaryFile(
            dir=req_dir, prefix=".synodx-archive-",
            suffix=".tmp", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        _write_deterministic_archive(tmp, req_dir, expected_files)
        _verify_isolated_restore(
            tmp, expected_files, verify_archive_contents_fn=verify_archive_contents_fn)
    except Exception as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        if isinstance(exc, RequestArchiveCompressionError) and exc.code == "source_file_drifted":
            raise
        raise RequestArchiveCompressionError(
            "restore_verification_failed", f"{tmp}: {exc}") from exc
    archive_path = req_dir / ARCHIVE_FILENAME
    os.replace(tmp, archive_path)
    manifest = _build_manifest(request_id, expected_files, archive_path)
    atomic_write_json(req_dir / MANIFEST_FILENAME, manifest)
    return manifest


def _verify_existing_archive(req_dir: Path, expected_files: Sequence[Mapping]) -> dict:
    archive_path = req_dir / ARCHIVE_FILENAME
    manifest_path = req_dir / MANIFEST_FILENAME
    try:
        manifest = _load_manifest(manifest_path)
        if manifest["files"] != list(expected_files):
            raise RequestArchiveCompressionError(
                "existing_archive_conflict", "manifest file set differs from plan")
        if _sha256_file(archive_path) != manifest["archive_sha256"]:
            raise RequestArchiveCompressionError(
                "existing_archive_conflict", "archive digest differs from manifest")
        _verify_archive_contents(archive_path, expected_files)
    except RequestArchiveCompressionError as exc:
        if exc.code == "existing_archive_conflict":
            raise
        raise RequestArchiveCompressionError(
            "existing_archive_conflict", str(exc)) from exc
    return manifest


def _recover_orphan_archive(req_dir: Path, request_id: str,
                            expected_files: Sequence[Mapping]) -> dict:
    archive_path = req_dir / ARCHIVE_FILENAME
    try:
        _verify_archive_contents(archive_path, expected_files)
    except RequestArchiveCompressionError as exc:
        raise RequestArchiveCompressionError(
            "existing_archive_conflict", f"orphan archive mismatch: {exc}") from exc
    manifest = _build_manifest(request_id, expected_files, archive_path)
    atomic_write_json(req_dir / MANIFEST_FILENAME, manifest)
    return manifest


def _verify_single_archive(rid: str, req_dir: Path,
                           failures: list[dict]) -> tuple[int, int]:
    manifest_path = req_dir / MANIFEST_FILENAME
    archive_path = req_dir / ARCHIVE_FILENAME
    manifest_exists = os.path.lexists(manifest_path)
    archive_exists = os.path.lexists(archive_path)
    if not manifest_exists and not archive_exists:
        return 0, 0
    if not manifest_exists:
        failures.append({
            "request_id": rid, "code": "missing_archive_manifest",
            "message": f"{archive_path} has no {MANIFEST_FILENAME}",
        })
        return 1, 0
    try:
        if is_reparse_point(manifest_path):
            raise RequestArchiveCompressionError("invalid_manifest", "manifest is reparse point")
        manifest = _load_manifest(manifest_path)
        if (not archive_exists or is_reparse_point(archive_path)
                or not archive_path.is_file()):
            raise RequestArchiveCompressionError(
                "missing_archive", f"archive missing: {archive_path}")
        if _sha256_file(archive_path) != manifest["archive_sha256"]:
            raise RequestArchiveCompressionError(
                "archive_digest_mismatch", "archive sha256 mismatch")
        _verify_archive_contents(archive_path, manifest["files"])
    except RequestArchiveCompressionError as exc:
        failures.append({"request_id": rid, "code": exc.code, "message": str(exc)})
        return 1, 0
    except OSError as exc:
        failures.append({"request_id": rid, "code": "archive_read_error", "message": str(exc)})
        return 1, 0
    return 1, len(manifest["files"])
