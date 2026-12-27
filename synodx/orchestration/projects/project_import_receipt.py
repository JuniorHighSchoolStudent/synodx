"""Zero-intrusion allowlist receipts and native resume pointer plans."""
from __future__ import annotations

import hashlib
from pathlib import Path

from synodx.runtime.adapters.import_source_adapter import is_sensitive_relative_path, is_within_root_no_symlink_escape

IMPORT_RECEIPT_SCHEMA = "external-import-receipt/1"
RESUME_PLAN_SCHEMA = "native-resume-plan/1"
ZERO_INTRUSION_DISCLAIMER = "before_after_match_does_not_rule_out_external_concurrent_writes"
NATIVE_WRITE_SCOPE = "invoking_native_cli_writes_only_to_native_session_store"
_HASH_CHUNK = 1024 * 1024


def _relative_posix(rel_path: str) -> str:
    return str(rel_path).replace("\\", "/").strip("/")


def _is_sensitive(rel_path: str, checker) -> bool:
    if is_sensitive_relative_path(rel_path):
        return True
    return bool(checker is not None and checker(_relative_posix(rel_path)))


def _escapes_root(root: Path, target: Path) -> bool:
    if not target.is_symlink() and not target.exists():
        return False
    return not is_within_root_no_symlink_escape(root, target)


def _hash_entry(target: Path, rel: str) -> dict:
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    stat = target.stat()
    return {"path": rel, "sha256": digest.hexdigest(), "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns}


def _collect(root: Path, target: Path, rel: str, checker, collected) -> None:
    entries, sensitive, escapes = collected
    if _is_sensitive(rel, checker):
        sensitive.add(rel)
        return
    if _escapes_root(root, target):
        escapes.add(rel)
        return
    if target.is_dir():
        if not target.is_symlink():
            _walk(root, target, rel, checker, collected)
        return
    if target.is_file():
        try:
            entries.append(_hash_entry(target, rel))
        except OSError:
            return


def _walk(root: Path, directory: Path, prefix: str, checker, collected) -> None:
    try:
        children = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return
    for child in children:
        _collect(root, child, f"{prefix}/{child.name}", checker, collected)


def capture_allowlist_snapshot(source_root: Path, allowlist_rel_paths: list[str] | tuple[str, ...],
                               *, sensitive_checker=None) -> dict:
    """Hash only allowlisted, non-sensitive, non-escaping files under source_root."""
    root = Path(source_root).resolve()
    collected: tuple[list, set, set] = ([], set(), set())
    if root.is_dir():
        for raw in allowlist_rel_paths:
            rel = _relative_posix(raw)
            if not rel:
                continue
            if Path(str(raw)).is_absolute() or ".." in rel.split("/"):
                collected[2].add(rel)
                continue
            _collect(root, root / rel, rel, sensitive_checker, collected)
    entries, sensitive, escapes = collected
    entries.sort(key=lambda entry: entry["path"])
    return {"source_root": str(root), "exists": root.is_dir(), "entries": entries,
            "excluded_sensitive": sorted(sensitive),
            "excluded_symlink_escape": sorted(escapes)}


def _entry_index(entries) -> dict:
    return {entry["path"]: entry for entry in entries}


def compare_allowlist_snapshots(before: dict, after: dict) -> dict:
    """Compare two allowlist snapshots into a zero-intrusion receipt."""
    before_entries = _entry_index(before.get("entries", []))
    after_entries = _entry_index(after.get("entries", []))
    changed = []
    for path in sorted(set(before_entries) | set(after_entries)):
        old, new = before_entries.get(path), after_entries.get(path)
        if old is None:
            changed.append({"path": path, "change": "added", "before": None, "after": new})
        elif new is None:
            changed.append({"path": path, "change": "removed", "before": old, "after": None})
        elif old.get("sha256") != new.get("sha256") or old.get("size") != new.get("size"):
            changed.append({"path": path, "change": "modified", "before": old, "after": new})
    sensitive = sorted(set(before.get("excluded_sensitive", []))
                       | set(after.get("excluded_sensitive", [])))
    escapes = sorted(set(before.get("excluded_symlink_escape", []))
                     | set(after.get("excluded_symlink_escape", [])))
    return {"schema": IMPORT_RECEIPT_SCHEMA,
            "source_root": after.get("source_root") or before.get("source_root"),
            "host_writes_by_coop": 0, "before_after_unchanged": not changed,
            "changed_entries": changed, "excluded_sensitive": sensitive,
            "excluded_symlink_escape": escapes, "disclaimer": ZERO_INTRUSION_DISCLAIMER}


def _failure(pointer: dict, reason: str) -> dict:
    return {"schema": RESUME_PLAN_SCHEMA, "status": "pointer_missing", "executable": False,
            "reason": reason, "session_id": pointer.get("session_id"),
            "source_id": pointer.get("source_id"), "argv": None, "cwd": None,
            "external_native_tool_write_scope": None}


def _argv_problem(argv) -> str | None:
    if not isinstance(argv, list) or not argv:
        return "missing_resume_argv"
    if not all(isinstance(item, str) and item.strip() for item in argv):
        return "invalid_resume_argv"
    return None


def _transcript_problem(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "missing_transcript_path"
    path = Path(value)
    if ".." in path.parts:
        return "transcript_out_of_bounds"
    if not path.exists():
        return "transcript_missing"
    return None if path.is_file() else "transcript_not_a_file"


def _directory_missing(value) -> bool:
    return not isinstance(value, str) or not value.strip() or not Path(value).is_dir()


def build_native_resume_plan(pointer: dict) -> dict:
    """Validate a session pointer into an executable native resume plan."""
    if not isinstance(pointer, dict):
        return _failure({}, "invalid_pointer")
    session_id = pointer.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return _failure(pointer, "missing_session_id")
    reason = _argv_problem(pointer.get("resume_argv"))
    if reason:
        return _failure(pointer, reason)
    reason = _transcript_problem(pointer.get("transcript_path"))
    if reason:
        return _failure(pointer, reason)
    for field in ("canonical_root", "project_root"):
        if _directory_missing(pointer.get(field)):
            return _failure(pointer, f"missing_{field}")
    return {"schema": RESUME_PLAN_SCHEMA, "status": "ready", "executable": True,
            "reason": None, "session_id": session_id, "source_id": pointer.get("source_id"),
            "argv": list(pointer["resume_argv"]), "cwd": str(Path(pointer["project_root"])),
            "external_native_tool_write_scope": NATIVE_WRITE_SCOPE}
