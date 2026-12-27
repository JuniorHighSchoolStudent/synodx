"""Layer 5 primitives: schemas, constants, path validation and plan/manifest helpers."""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.ledgers.store_locked_json import canonical_json

PLAN_SCHEMA = "request-archive-compression-plan/1"
MANIFEST_SCHEMA = "request-archive-manifest/1"
APPLY_RECEIPT_SCHEMA = "request-archive-apply-receipt/1"
ARCHIVE_FILENAME = "unlinked-archive.tar.gz"
MANIFEST_FILENAME = "archive-manifest.json"
HOLD_FILES = ("archive-hold.json", ".archive-hold")
LOCK_SUFFIX = ".lock"
SEED_JSON_FILENAMES = (
    "dispatch-manifest.json", "plan-review-ledger.json", "plan-approval-receipt.json",
)
CORE_FILENAMES = frozenset({
    "result.md", "request.md", "research.md", "dispatch-manifest.json",
    "plan-approval-receipt.json", "plan-review-ledger.json",
    "archive-manifest.json", "unlinked-archive.tar.gz",
})
CORE_PREFIXES = (
    "plan-frozen-", "governed-doc-code-bindings-",
    "product-collab-design-arch-roadmap-projection-", "audit-",
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class RequestArchiveCompressionError(ValueError):
    """Fail-closed archive compression error carrying a stable ``code``."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message if message is not None else code)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        return Path(path).resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return False


def _require_safe_path(path: Path, code: str = "unsafe_root_path") -> Path:
    try:
        reject_reparse_chain(path)
    except ValueError as exc:
        raise RequestArchiveCompressionError(code, str(exc)) from exc
    return Path(path)


def _validate_non_negative_int(value, code: str, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RequestArchiveCompressionError(code, f"{label} must be a non-negative integer")
    return value


def _validate_keep_recent(value) -> int:
    return _validate_non_negative_int(value, "invalid_keep_recent", "keep_recent")


def _validate_min_bytes(value) -> int:
    return _validate_non_negative_int(value, "invalid_min_bytes", "min_bytes")


def _validate_request_id(request_id) -> str:
    if not isinstance(request_id, str) or not request_id:
        raise RequestArchiveCompressionError("invalid_request_id", "request_id is required")
    if "\x00" in request_id or "/" in request_id or "\\" in request_id or ":" in request_id:
        raise RequestArchiveCompressionError(
            "invalid_request_id", f"unsafe request_id: {request_id!r}")
    if request_id in (".", ".."):
        raise RequestArchiveCompressionError(
            "invalid_request_id", f"unsafe request_id: {request_id!r}")
    if (PurePosixPath(request_id).is_absolute()
            or PureWindowsPath(request_id).is_absolute()
            or PureWindowsPath(request_id).drive
            or PureWindowsPath(request_id).name != request_id
            or PurePosixPath(request_id).name != request_id):
        raise RequestArchiveCompressionError(
            "invalid_request_id", f"unsafe request_id: {request_id!r}")
    return request_id


def _normalize_request_filter(request_ids):
    if request_ids is None:
        return None
    if isinstance(request_ids, (str, bytes)):
        raise RequestArchiveCompressionError(
            "invalid_request_id", "request_ids must be a sequence of names")
    return {_validate_request_id(item) for item in request_ids}


def _validate_relative_member_path(name) -> str:
    if not isinstance(name, str) or not name:
        raise RequestArchiveCompressionError(
            "unsafe_tar_member_path", f"empty member path: {name!r}")
    if "\x00" in name or "\\" in name or name.startswith("/"):
        raise RequestArchiveCompressionError(
            "unsafe_tar_member_path", f"unsafe member path: {name!r}")
    posix = PurePosixPath(name)
    windows = PureWindowsPath(name)
    if posix.is_absolute() or windows.is_absolute() or windows.drive:
        raise RequestArchiveCompressionError(
            "unsafe_tar_member_path", f"unsafe member path: {name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RequestArchiveCompressionError(
            "unsafe_tar_member_path", f"unsafe member path: {name!r}")
    return "/".join(parts)


def _validate_tar_member(member: tarfile.TarInfo) -> str:
    if not member.isfile():
        raise RequestArchiveCompressionError(
            "unsafe_tar_member_type", f"unsupported tar member type: {member.name!r}")
    return _validate_relative_member_path(member.name)


def _plan_digest(plan: Mapping) -> str:
    body = {key: value for key, value in dict(plan).items() if key != "plan_digest"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _verify_plan(plan, expected_plan_digest: str | None) -> int:
    if not isinstance(plan, Mapping):
        raise RequestArchiveCompressionError("invalid_plan", "plan must be a JSON object")
    if plan.get("schema") != PLAN_SCHEMA:
        raise RequestArchiveCompressionError(
            "invalid_plan_schema", f"unsupported plan schema: {plan.get('schema')!r}")
    provided = plan.get("plan_digest")
    if not isinstance(provided, str) or _plan_digest(plan) != provided:
        raise RequestArchiveCompressionError(
            "plan_digest_mismatch", "plan_digest does not match plan content")
    if expected_plan_digest is not None and expected_plan_digest != provided:
        raise RequestArchiveCompressionError(
            "plan_digest_mismatch", "expected plan digest does not match plan")
    if not isinstance(plan.get("entries"), list):
        raise RequestArchiveCompressionError("invalid_plan", "plan entries must be a list")
    return _validate_keep_recent(plan.get("keep_recent", 3))


def _normalize_file_entries(entries, *, error_code: str) -> list[dict]:
    if not isinstance(entries, list):
        raise RequestArchiveCompressionError(error_code, "file entries must be a list")
    files: list[dict] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, Mapping):
            raise RequestArchiveCompressionError(error_code, "file entry must be an object")
        try:
            rel = _validate_relative_member_path(item.get("rel_path"))
        except RequestArchiveCompressionError as exc:
            raise RequestArchiveCompressionError(error_code, str(exc)) from exc
        size, sha = item.get("size"), item.get("sha256")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise RequestArchiveCompressionError(error_code, "invalid file size")
        if not isinstance(sha, str) or not _HEX64_RE.match(sha):
            raise RequestArchiveCompressionError(error_code, "invalid file sha256")
        if rel in seen:
            raise RequestArchiveCompressionError(error_code, f"duplicate file: {rel}")
        seen.add(rel)
        files.append({"rel_path": rel, "size": size, "sha256": sha})
    files.sort(key=lambda item: item["rel_path"])
    return files


def _expected_files(candidates: Sequence[Mapping]) -> list[dict]:
    return _normalize_file_entries(list(candidates), error_code="invalid_plan")


def _load_manifest(path: Path) -> dict:
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        raise RequestArchiveCompressionError("invalid_manifest", f"{path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise RequestArchiveCompressionError(
            "invalid_manifest", f"{path}: unsupported manifest schema")
    files = _normalize_file_entries(manifest.get("files"), error_code="invalid_manifest")
    archive_sha = manifest.get("archive_sha256")
    if not isinstance(archive_sha, str) or not _HEX64_RE.match(archive_sha):
        raise RequestArchiveCompressionError(
            "invalid_manifest", f"{path}: invalid archive_sha256")
    return {**manifest, "files": files}


def _build_manifest(request_id: str, files: Sequence[Mapping], archive_path: Path) -> dict:
    normalized = sorted(
        [
            {"rel_path": item["rel_path"], "size": int(item["size"]),
             "sha256": item["sha256"]}
            for item in files
        ],
        key=lambda item: item["rel_path"],
    )
    archive_bytes = Path(archive_path).stat().st_size
    original_bytes = sum(item["size"] for item in normalized)
    return {
        "schema": MANIFEST_SCHEMA,
        "request_id": request_id,
        "archive_filename": ARCHIVE_FILENAME,
        "archive_sha256": _sha256_file(archive_path),
        "archive_bytes": archive_bytes,
        "original_bytes": original_bytes,
        "saved_bytes": original_bytes - archive_bytes,
        "verified_restore": True,
        "file_count": len(normalized),
        "files": normalized,
    }
