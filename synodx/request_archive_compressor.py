"""Layer 5: lossless deterministic archive compression for historical request dirs.

Protection scanning is fail-closed: broken governance policy/bindings or any
transitively referenced governance JSON blocks compression globally. Archives
are verified in an isolated temporary directory before any raw file is removed.

Implementation primitives live in ``telemetry/archive_*`` modules; this module
retains the orchestration, locking, deletion and compatibility re-export surface.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from .paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from .store_locked_json import locked_file
from .telemetry.archive_compressor_primitives import (
    APPLY_RECEIPT_SCHEMA, ARCHIVE_FILENAME, CORE_FILENAMES, CORE_PREFIXES,
    HOLD_FILES, LOCK_SUFFIX, MANIFEST_FILENAME, MANIFEST_SCHEMA, PLAN_SCHEMA,
    SEED_JSON_FILENAMES, RequestArchiveCompressionError, _HEX64_RE,
    _build_manifest, _expected_files, _is_within, _load_manifest,
    _normalize_file_entries, _normalize_request_filter, _plan_digest,
    _require_safe_path, _sha256_file, _validate_keep_recent, _validate_min_bytes,
    _validate_non_negative_int, _validate_relative_member_path,
    _validate_request_id, _validate_tar_member, _verify_plan,
)
from .telemetry.archive_markup_link_scanner import (
    _FENCE_OPENING_RE, _HREF_SRC_RE, _HTML_COMMENT_RE, _LINK_RE, _SCHEME_RE,
    _closes_fence, _find_backtick_close, _fence_opening, _normalize_html_target,
    _normalize_markdown_target, _resolve_link_target, _scan_markup_links,
    _strip_html_comments, _strip_inline_code_spans, _strip_markdown_fences,
)
from .telemetry.archive_protection_rules import (
    _DATE_SUFFIX_RE, _collect_json_closure, _collect_protected_paths,
    _collect_request_dirs, _hold_request_ids, _iter_json_strings,
    _list_request_files, _load_governance_policy, _load_json_strict,
    _protect_core_files, _recent_request_ids,
)
from .telemetry.archive_restore_engine import (
    _check_restore_conflicts, _ensure_safe_dest_parent, _extract_archive_files,
    _stage_archive_members, _validate_archive_members, _write_staged_files,
    restore_request_archive,
)
from .telemetry.archive_tar_io import (
    _create_fresh_archive as _ati_create_fresh_archive,
    _verify_isolated_restore as _ati_verify_isolated_restore,
    _check_tar_member, _recover_orphan_archive, _verify_archive_contents,
    _verify_existing_archive, _verify_gzip_integrity, _verify_single_archive,
    _verify_source_files, _write_deterministic_archive,
)


def _verify_isolated_restore(archive_path: Path, expected_files: Sequence[Mapping]) -> None:
    _ati_verify_isolated_restore(
        archive_path, expected_files, verify_archive_contents_fn=_verify_archive_contents)


def _create_fresh_archive(req_dir: Path, request_id: str,
                          expected_files: Sequence[Mapping]) -> dict:
    return _ati_create_fresh_archive(
        req_dir, request_id, expected_files,
        verify_archive_contents_fn=_verify_archive_contents)


def _build_plan_entry(rid: str, req_dir: Path, files: Sequence[str],
                      collected: dict, min_bytes: int) -> dict:
    protected = collected["protected"]
    hold = rid in collected["hold_protected"]
    recent = rid in collected["recent_kept"]
    candidates: list[dict] = []
    protected_count = 0
    protected_bytes = 0
    for rel in files:
        full = req_dir / rel
        if rel.endswith(LOCK_SUFFIX):
            continue
        try:
            size = full.stat().st_size
        except OSError:
            continue
        resolved = full.resolve(strict=False)
        if resolved in protected:
            protected_count += 1
            protected_bytes += size
            continue
        candidates.append({"rel_path": rel, "size": size, "sha256": _sha256_file(full)})
    candidates.sort(key=lambda item: item["rel_path"])
    candidate_bytes = sum(item["size"] for item in candidates)
    skipped_reason = None
    if hold or recent:
        protected_count += len(candidates)
        protected_bytes += candidate_bytes
        skipped_reason = "hold_protected" if hold else "recent_kept"
        candidates = []
        candidate_bytes = 0
    elif not candidates:
        skipped_reason = "no_compressible_files"
    elif candidate_bytes < min_bytes:
        skipped_reason = "below_min_bytes"
    return {
        "request_id": rid,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "candidate_bytes": candidate_bytes,
        "protected_count": protected_count,
        "protected_bytes": protected_bytes,
        "reparse_skipped": int(collected["reparse_skipped"].get(rid, 0)),
        "skipped_reason": skipped_reason,
    }


def plan_request_archive_compression(root: Path, *, keep_recent: int = 3,
                                     min_bytes: int = 0,
                                     request_ids: Sequence[str] | None = None) -> dict:
    keep_recent = _validate_keep_recent(keep_recent)
    min_bytes = _validate_min_bytes(min_bytes)
    selected = _normalize_request_filter(request_ids)
    collected = _collect_protected_paths(root, keep_recent=keep_recent)
    entries: list[dict] = []
    for rid, req_dir in collected["request_dirs"].items():
        if selected is not None and rid not in selected:
            continue
        files = collected["request_files"].get(rid, [])
        entries.append(_build_plan_entry(rid, req_dir, files, collected, min_bytes))
    entries.sort(key=lambda item: item["request_id"])
    actionable = [
        entry for entry in entries
        if entry["skipped_reason"] is None and entry["candidate_count"] > 0
    ]
    summary = {
        "request_dirs": len(entries),
        "compressible_requests": len(actionable),
        "compressible_files": sum(item["candidate_count"] for item in actionable),
        "compressible_bytes": sum(item["candidate_bytes"] for item in actionable),
        "protected_files": sum(item["protected_count"] for item in entries),
        "protected_bytes": sum(item["protected_bytes"] for item in entries),
        "reparse_skipped": sum(item["reparse_skipped"] for item in entries),
    }
    plan = {
        "schema": PLAN_SCHEMA,
        "keep_recent": keep_recent,
        "min_bytes": min_bytes,
        "summary": summary,
        "entries": entries,
    }
    plan["plan_digest"] = _plan_digest(plan)
    return plan


def _delete_one_verified_file(req_dir: Path, item: Mapping) -> str:
    rel = item["rel_path"]
    if rel.endswith(LOCK_SUFFIX):
        return "skipped_lock_protected"
    target = req_dir / rel
    if is_reparse_point(target):
        return "skipped_drifted"
    if not target.exists():
        return "already_removed"
    try:
        reject_reparse_chain(target)
        if not target.is_file():
            return "skipped_drifted"
        if target.stat().st_size != item["size"] or _sha256_file(target) != item["sha256"]:
            return "skipped_drifted"
        target.unlink()
        return "deleted"
    except (OSError, ValueError):
        return "skipped_drifted"


def _delete_verified_files(req_dir: Path, files: Sequence[Mapping],
                           pre_unlink_check=None,
                           expected_tx_outputs=None) -> tuple[list[dict], bool, list[str]]:
    results: list[dict] = []
    unlinked_so_far: list[str] = []
    for item in files:
        if pre_unlink_check is not None:
            try:
                reasons = pre_unlink_check(req_dir, expected_tx_outputs,
                                           tuple(unlinked_so_far)) or []
            except Exception as exc:
                return results, True, [f"pre_unlink_check_error:{exc}"]
            if reasons:
                return results, True, [str(r) for r in reasons]
        status = _delete_one_verified_file(req_dir, item)
        results.append({"rel_path": item["rel_path"], "status": status})
        if status == "deleted":
            unlinked_so_far.append(item["rel_path"])
    return results, False, []


def _cleanup_empty_dirs(req_dir: Path) -> None:
    for dirpath, _dirnames, _filenames in os.walk(req_dir, topdown=False):
        path = Path(dirpath)
        if path == req_dir or is_reparse_point(path):
            continue
        with contextlib.suppress(OSError):
            if not any(path.iterdir()):
                path.rmdir()


def _preflight_plan_entries(root: Path, entries, live: dict) -> list[tuple]:
    actionable: list[tuple] = []
    request_dirs = live["request_dirs"]
    protected = live["protected"]
    hold = live["hold_protected"]
    recent = live["recent_kept"]
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise RequestArchiveCompressionError("invalid_plan", "plan entry must be object")
        candidates = entry.get("candidates")
        if not isinstance(candidates, list):
            raise RequestArchiveCompressionError("invalid_plan", "candidates must be a list")
        if entry.get("skipped_reason") is not None or not candidates:
            continue
        rid = _validate_request_id(entry.get("request_id"))
        if rid not in request_dirs or rid in hold or rid in recent:
            raise RequestArchiveCompressionError(
                "protected_set_drifted", f"request directory changed: {rid}")
        req_dir = request_dirs[rid]
        expected_files = _expected_files(candidates)
        for item in expected_files:
            rel = item["rel_path"]
            target = req_dir / rel
            try:
                resolved = target.resolve(strict=False)
            except OSError as exc:
                raise RequestArchiveCompressionError(
                    "protected_set_drifted", f"{rid}/{rel}: {exc}") from exc
            if not _is_within(resolved, req_dir):
                raise RequestArchiveCompressionError(
                    "protected_set_drifted", f"outside request dir: {rid}/{rel}")
            if resolved in protected:
                raise RequestArchiveCompressionError(
                    "protected_set_drifted", f"candidate became protected: {rid}/{rel}")
            if is_reparse_point(target):
                raise RequestArchiveCompressionError(
                    "protected_set_drifted", f"candidate is reparse point: {rid}/{rel}")
            try:
                reject_reparse_chain(target)
            except ValueError as exc:
                raise RequestArchiveCompressionError(
                    "protected_set_drifted", f"{rid}/{rel}: {exc}") from exc
        actionable.append((rid, req_dir, expected_files))
    return actionable


def _apply_entry(req_dir: Path, request_id: str, expected_files: Sequence[Mapping],
                 pre_unlink_check=None) -> dict:
    archive_path = req_dir / ARCHIVE_FILENAME
    manifest_path = req_dir / MANIFEST_FILENAME
    archive_exists = os.path.lexists(archive_path)
    manifest_exists = os.path.lexists(manifest_path)
    if archive_exists and is_reparse_point(archive_path):
        raise RequestArchiveCompressionError(
            "existing_archive_conflict", "archive is a reparse point")
    if manifest_exists and is_reparse_point(manifest_path):
        raise RequestArchiveCompressionError(
            "existing_archive_conflict", "manifest is a reparse point")
    if archive_exists and manifest_exists:
        manifest = _verify_existing_archive(req_dir, expected_files)
        status = "resumed"
    elif archive_exists and not manifest_exists:
        manifest = _recover_orphan_archive(req_dir, request_id, expected_files)
        status = "recovered"
    elif manifest_exists and not archive_exists:
        raise RequestArchiveCompressionError(
            "existing_archive_conflict", "manifest exists without archive")
    else:
        manifest = _create_fresh_archive(req_dir, request_id, expected_files)
        status = "compressed"
    expected_tx_outputs = {ARCHIVE_FILENAME: _sha256_file(archive_path),
                           MANIFEST_FILENAME: _sha256_file(manifest_path)}
    deletion_results, toctou_aborted, toctou_reasons = _delete_verified_files(
        req_dir, expected_files, pre_unlink_check=pre_unlink_check,
        expected_tx_outputs=expected_tx_outputs)
    _cleanup_empty_dirs(req_dir)
    if toctou_aborted:
        return {"request_id": request_id, "status": "skipped_toctou",
                "reasons": toctou_reasons, "deletion_results": deletion_results}
    archive_bytes = Path(archive_path).stat().st_size
    original_bytes = sum(item["size"] for item in expected_files)
    return {
        "request_id": request_id,
        "status": status,
        "archive_path": str(archive_path),
        "manifest_path": str(manifest_path),
        "archive_sha256": manifest["archive_sha256"],
        "archive_bytes": archive_bytes,
        "original_bytes": original_bytes,
        "saved_bytes": original_bytes - archive_bytes,
        "file_count": len(expected_files),
        "deletion_results": deletion_results,
    }


def _apply_locked(root: Path, plan: Mapping, keep_recent: int,
                  pre_unlink_check=None) -> dict:
    root_resolved = root.resolve(strict=False)
    live = _collect_protected_paths(root_resolved, keep_recent=keep_recent)
    actionable = _preflight_plan_entries(root_resolved, plan.get("entries", []), live)
    results = [
        _apply_entry(req_dir, rid, expected_files, pre_unlink_check=pre_unlink_check)
        for rid, req_dir, expected_files in actionable
    ]
    skipped_toctou = [item["request_id"] for item in results
                      if item["status"] == "skipped_toctou"]
    applied = [item for item in results if item["status"] != "skipped_toctou"]
    total_original = sum(item["original_bytes"] for item in applied)
    total_archive = sum(item["archive_bytes"] for item in applied)
    return {
        "schema": APPLY_RECEIPT_SCHEMA,
        "plan_digest": plan.get("plan_digest"),
        "applied_requests": len(applied),
        "applied_request_ids": [item["request_id"] for item in applied],
        "skipped_toctou": skipped_toctou,
        "total_original_bytes": total_original,
        "total_archive_bytes": total_archive,
        "total_saved_bytes": total_original - total_archive,
        "results": results,
    }


@contextlib.contextmanager
def request_archive_compression_lock(root: Path):
    """获取与压缩 apply 共用的锁 1（``.runtime/locks/request-archive-compressor``）。"""
    root_path = _require_safe_path(Path(root))
    lock_target = (resolve_project_runtime_dir(root_path)
                   / "locks" / "request-archive-compressor")

    def lock_error():
        return RequestArchiveCompressionError("lock_failed", f"cannot lock {lock_target}.lock")

    with locked_file(lock_target, lock_error_factory=lock_error):
        yield


def apply_request_archive_compression_locked(
    root: Path, plan: Mapping, *, keep_recent: int = 3, pre_unlink_check=None
) -> dict:
    """假定调用方已持有锁 1，内部绝不重入抢占同一把锁；逐原件删除前触发 ``pre_unlink_check``。"""
    _verify_plan(plan, None)
    return _apply_locked(_require_safe_path(Path(root)), plan,
                         _validate_keep_recent(keep_recent),
                         pre_unlink_check=pre_unlink_check)


def apply_request_archive_compression(root: Path, plan: Mapping, *,
                                      expected_plan_digest: str | None = None) -> dict:
    keep_recent = _verify_plan(plan, expected_plan_digest)
    with request_archive_compression_lock(root):
        return apply_request_archive_compression_locked(
            root, plan, keep_recent=keep_recent)


def verify_request_archives(root: Path, *,
                            request_ids: Sequence[str] | None = None) -> dict:
    selected = _normalize_request_filter(request_ids)
    root_path = _require_safe_path(Path(root))
    requests_dir = _require_safe_path(root_path / "coordination" / "requests")
    root_resolved = root_path.resolve(strict=False)
    request_dirs = _collect_request_dirs(root_resolved)
    checked = 0
    verified_files = 0
    failures: list[dict] = []
    for rid, req_dir in request_dirs.items():
        if selected is not None and rid not in selected:
            continue
        checked_count, verified_count = _verify_single_archive(rid, req_dir, failures)
        checked += checked_count
        verified_files += verified_count
    return {
        "ok": not failures,
        "checked_archives": checked,
        "verified_files": verified_files,
        "failures": failures,
    }
