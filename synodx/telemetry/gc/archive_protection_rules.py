"""Layer 5 protection rules: governance policy, JSON closure and core file discovery."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from synodx.runtime.paths import is_reparse_point
from synodx.telemetry.gc.archive_compressor_primitives import CORE_FILENAMES, CORE_PREFIXES, HOLD_FILES, LOCK_SUFFIX, SEED_JSON_FILENAMES, RequestArchiveCompressionError, _is_within, _require_safe_path, _validate_keep_recent
from synodx.telemetry.gc.archive_markup_link_scanner import _scan_markup_links

_DATE_SUFFIX_RE = re.compile(r"(\d{8})(?:[-_](\d+))?$")


def _load_json_strict(path: Path, code: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        raise RequestArchiveCompressionError(code, f"{path}: {exc}") from exc


def _load_governance_policy(root: Path, protected: set[Path]) -> None:
    policy_path = root / ".synodx" / "doc-governance-policy.json"
    if not policy_path.is_file():
        policy_path = root / "coordination" / "doc-governance-policy.json"
    if not policy_path.is_file():
        return
    try:
        if is_reparse_point(policy_path):
            raise ValueError("governance policy is a reparse point")
        policy = _load_json_strict(policy_path, "governance_policy_parse_error")
        if not isinstance(policy, dict):
            raise TypeError("policy must be a JSON object")
        protected.add(policy_path.resolve(strict=False))
        bindings_rel = policy.get("bindings_path")
        if bindings_rel is None:
            return
        if not isinstance(bindings_rel, str):
            raise TypeError("bindings_path must be a string")
        bindings_path = root / bindings_rel
        if not bindings_path.is_file():
            return
        if is_reparse_point(bindings_path):
            raise ValueError("bindings file is a reparse point")
        protected.add(bindings_path.resolve(strict=False))
        bindings = _load_json_strict(bindings_path, "governance_policy_parse_error")
        if not isinstance(bindings, dict):
            raise TypeError("bindings must be a JSON object")
        documents = bindings.get("documents") or []
        if not isinstance(documents, list):
            raise TypeError("documents must be a list")
        for document in documents:
            if not isinstance(document, dict):
                raise TypeError("document entry must be an object")
            rel = document.get("path")
            if isinstance(rel, str) and rel:
                target = root / rel
                if target.is_file() and not is_reparse_point(target):
                    protected.add(target.resolve(strict=False))
    except RequestArchiveCompressionError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise RequestArchiveCompressionError(
            "governance_policy_parse_error", f"{policy_path}: {exc}") from exc


def _iter_json_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_json_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_json_strings(item)


def _collect_json_closure(root: Path, request_dirs: dict[str, Path],
                          protected: set[Path]) -> None:
    queue: list[Path] = []
    for req_dir in request_dirs.values():
        for name in SEED_JSON_FILENAMES:
            seed = req_dir / name
            if seed.is_file() and not is_reparse_point(seed):
                resolved = seed.resolve(strict=False)
                protected.add(resolved)
                queue.append(resolved)
    visited: set[Path] = set()
    while queue:
        json_path = queue.pop(0).resolve(strict=False)
        if json_path in visited:
            continue
        visited.add(json_path)
        data = _load_json_strict(json_path, "governance_json_parse_error")
        for text in _iter_json_strings(data):
            if "\n" in text or len(text) > 400 or not any(ch in text for ch in "/\\."):
                continue
            norm = text.replace("\\", "/")
            if not norm:
                continue
            for base in (root / norm, json_path.parent / norm):
                try:
                    resolved = base.resolve(strict=False)
                except OSError:
                    continue
                if not _is_within(resolved, root):
                    continue
                if resolved.is_file() and not is_reparse_point(resolved):
                    protected.add(resolved)
                    if resolved.suffix.lower() == ".json" and resolved not in visited:
                        queue.append(resolved)


def _collect_request_dirs(root: Path) -> dict[str, Path]:
    requests_dir = root / "coordination" / "requests"
    if not requests_dir.is_dir():
        return {}
    result: dict[str, Path] = {}
    for entry in sorted(requests_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_dir() or is_reparse_point(entry):
            continue
        if entry.name in (".", "..") or "\\" in entry.name:
            continue
        result[entry.name] = entry
    return result


def _recent_request_ids(request_dirs: dict[str, Path], keep_recent: int) -> set[str]:
    if keep_recent == 0:
        return set()

    def sort_key(item) -> tuple[int, int, str]:
        rid = item[0]
        match = _DATE_SUFFIX_RE.search(rid)
        date = int(match.group(1)) if match else 0
        ordinal = int(match.group(2)) if match and match.group(2) else 0
        return (date, ordinal, rid)

    ordered = sorted(request_dirs.items(), key=sort_key, reverse=True)
    return {rid for rid, _ in ordered[:keep_recent]}


def _hold_request_ids(request_dirs: dict[str, Path]) -> set[str]:
    return {
        rid for rid, req_dir in request_dirs.items()
        if any((req_dir / name).exists() for name in HOLD_FILES)
    }


def _protect_core_files(request_dirs: dict[str, Path], protected: set[Path]) -> None:
    for req_dir in request_dirs.values():
        try:
            entries = sorted(req_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if not (name in CORE_FILENAMES or name.endswith(LOCK_SUFFIX)
                    or any(name.startswith(prefix) for prefix in CORE_PREFIXES)):
                continue
            if entry.is_file() and not is_reparse_point(entry):
                protected.add(entry.resolve(strict=False))


def _list_request_files(req_dir: Path) -> tuple[list[str], int]:
    files: list[str] = []
    reparse_skipped = 0
    for dirpath, dirnames, filenames in os.walk(req_dir, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for name in sorted(dirnames):
            if is_reparse_point(current / name):
                reparse_skipped += 1
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.endswith(LOCK_SUFFIX):
                continue
            child = current / name
            if is_reparse_point(child):
                reparse_skipped += 1
                continue
            try:
                if not child.is_file():
                    continue
            except OSError:
                continue
            files.append(child.relative_to(req_dir).as_posix())
    files.sort()
    return files, reparse_skipped


def _collect_protected_paths(root: Path, *, keep_recent: int = 3) -> dict:
    keep_recent = _validate_keep_recent(keep_recent)
    root_path = _require_safe_path(Path(root))
    requests_dir = _require_safe_path(root_path / "coordination" / "requests")
    root_resolved = root_path.resolve(strict=False)
    protected: set[Path] = set()
    _scan_markup_links(root_resolved, protected)
    _load_governance_policy(root_resolved, protected)
    request_dirs = _collect_request_dirs(root_resolved)
    _collect_json_closure(root_resolved, request_dirs, protected)
    _protect_core_files(request_dirs, protected)
    hold_protected = _hold_request_ids(request_dirs)
    recent_kept = _recent_request_ids(request_dirs, keep_recent)
    request_files: dict[str, list[str]] = {}
    reparse_skipped: dict[str, int] = {}
    for rid, req_dir in request_dirs.items():
        files, skipped = _list_request_files(req_dir)
        request_files[rid] = files
        reparse_skipped[rid] = skipped
    return {
        "root": root_resolved,
        "request_dirs": request_dirs,
        "protected": protected,
        "hold_protected": hold_protected,
        "recent_kept": recent_kept,
        "request_files": request_files,
        "reparse_skipped": reparse_skipped,
    }
