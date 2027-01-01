"""Read-only external import source adapter registry and shared scan primitives.

This module only declares the registry contract and path/git/recency helpers.
It never reads session bodies or sensitive host files; concrete source adapters
live in sibling Layer 1 modules and stay read-only.
"""
from __future__ import annotations

from synodx.runtime.execution.process_env_policy import runtime_timeout
import fnmatch
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

IMPORT_SOURCE_SCAN_SCHEMA = "import-source-scan/1"

SENSITIVE_PATH_PATTERNS = (
    ".credentials*", "*auth*", "*secret*", "*token*", "*key*",
    "settings.json*", "config.toml*", "*.sqlite*", ".env*",
    "memories*", "attachments*", "paste-cache*", "file-history*",
    "shell-snapshots*", "telemetry*", "cap_sid",
    "dictation-history*", "transcription-history*",
)

UNKNOWN_BUILTIN_SOURCES = ("orca", "t3-code", "conductor", "cursor")

_IMPORT_SOURCE_ADAPTERS: dict[str, object] = {}


def _path_segments(rel_path: str) -> tuple[str, ...]:
    normalized = str(rel_path).replace("\\", "/")
    return tuple(part for part in normalized.split("/") if part not in ("", "."))


def is_sensitive_relative_path(rel_path: str) -> bool:
    """Return True when any path segment matches a sensitive host pattern."""
    for segment in _path_segments(rel_path):
        lowered = segment.casefold()
        if any(fnmatch.fnmatchcase(lowered, pattern) for pattern in SENSITIVE_PATH_PATTERNS):
            return True
    return False


def _is_within(resolved: Path, root_resolved: Path) -> bool:
    return resolved == root_resolved or root_resolved in resolved.parents


def is_within_root_no_symlink_escape(root: Path, candidate: Path) -> bool:
    """Reject paths outside root after resolving every component strictly."""
    root_path = Path(root)
    candidate_path = Path(candidate)
    try:
        root_resolved = root_path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not root_resolved.is_dir():
        return False
    try:
        relative = candidate_path.relative_to(root_path)
    except ValueError:
        return False
    current = root_path
    for part in relative.parts:
        current = current / part
        try:
            resolved = current.resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        if not _is_within(resolved, root_resolved):
            return False
    return True


def _git_lookup(directory: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True, text=True, timeout=runtime_timeout("GIT_METADATA"),
            stdin=subprocess.DEVNULL, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    raw = Path(lines[-1])
    try:
        resolved = (raw if raw.is_absolute() else directory / raw).resolve()
    except (OSError, RuntimeError):
        return None
    return str(resolved)


def resolve_canonical_repo_identity(project_path: Path | str | None) -> dict:
    """Resolve a project path and its git common dir / worktree root identity."""
    identity = {"exists": False, "canonical_root": None, "git_common_dir": None,
                "worktree_root": None, "pointer_status": "pointer_missing"}
    if project_path is None or not str(project_path).strip():
        return identity
    directory = Path(project_path)
    try:
        if not directory.is_dir():
            return identity
        resolved = directory.resolve()
    except (OSError, RuntimeError):
        return identity
    return {"exists": True, "canonical_root": str(resolved),
            "git_common_dir": _git_lookup(resolved, "rev-parse", "--git-common-dir"),
            "worktree_root": _git_lookup(resolved, "rev-parse", "--show-toplevel"),
            "pointer_status": "valid"}


def parse_timestamp(value: str | float | int | None) -> float | None:
    """Parse ISO-8601 or unix timestamps into epoch seconds; None when invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def is_within_recent_days(
    updated_at: str | float | int | None,
    *,
    now_ts: float | None = None,
    recent_days: int = 30,
) -> bool:
    """Accept ISO-8601 or unix timestamps that are not older than recent_days."""
    timestamp = parse_timestamp(updated_at)
    if timestamp is None:
        return False
    reference = time.time() if now_ts is None else float(now_ts)
    age = reference - timestamp
    return 0 <= age <= int(recent_days) * 86400


class UnknownImportSourceAdapter:
    """Honest adapter for host tools whose local format is not yet verified."""

    capability_state = "unknown"

    def __init__(self, source_id: str) -> None:
        self.source_id = str(source_id)

    def allowlist_spec(self, home_dir: Path) -> tuple[Path | None, tuple[str, ...]]:
        """No verified allowlist exists, so no pre-scan snapshot root is exposed."""
        return (None, ())

    def scan(self, home_dir: Path | None = None, recent_days: int = 30,
             now_ts: float | None = None) -> dict:
        return {
            "source_id": self.source_id,
            "capability_state": "unknown",
            "source_root": None,
            "format_fingerprint": None,
            "cli_version": None,
            "allowlist_paths": [],
            "excluded_entries": [],
            "projects": [],
            "sessions": [],
        }


def register_import_source_adapter(source_id: str, adapter, *, overwrite: bool = True) -> None:
    """Register an adapter; ``overwrite=False`` keeps an existing registration."""
    key = str(source_id).strip()
    if not key:
        raise ValueError("source_id must be non-empty")
    if not overwrite and key in _IMPORT_SOURCE_ADAPTERS:
        return
    _IMPORT_SOURCE_ADAPTERS[key] = adapter


def get_import_source_adapter(source_id: str):
    return _IMPORT_SOURCE_ADAPTERS.get(str(source_id).strip())


def list_import_source_adapters() -> list[dict]:
    return [
        {
            "source_id": source_id,
            "capability_state": getattr(
                _IMPORT_SOURCE_ADAPTERS[source_id], "capability_state", "unknown"),
            "adapter_class": type(_IMPORT_SOURCE_ADAPTERS[source_id]).__name__,
        }
        for source_id in sorted(_IMPORT_SOURCE_ADAPTERS)
    ]


def _unregistered_source(source_id: str) -> dict:
    return {
        "source_id": source_id,
        "status": "unregistered",
        "capability_state": "unknown",
        "source_root": None,
        "format_fingerprint": None,
        "cli_version": None,
        "allowlist_paths": [],
        "excluded_entries": [],
        "projects": [],
        "sessions": [],
    }


def _selected_source_ids(sources: tuple[str, ...] | None) -> list[str]:
    if sources is None:
        return sorted(_IMPORT_SOURCE_ADAPTERS)
    selected: list[str] = []
    for source_id in sources:
        key = str(source_id).strip()
        if key and key not in selected:
            selected.append(key)
    return selected


def scan_import_sources(
    *,
    home_dir: Path | None = None,
    sources: tuple[str, ...] | None = None,
    recent_days: int = 30,
    now_ts: float | None = None,
) -> dict:
    home = Path(home_dir) if home_dir is not None else Path.home()
    window = int(recent_days)
    entries: list[dict] = []
    for source_id in _selected_source_ids(sources):
        adapter = _IMPORT_SOURCE_ADAPTERS.get(source_id)
        if adapter is None:
            entries.append(_unregistered_source(source_id))
            continue
        result = dict(adapter.scan(home_dir=home, recent_days=window, now_ts=now_ts))
        result.setdefault("source_id", source_id)
        entries.append(result)
    return {
        "schema": IMPORT_SOURCE_SCAN_SCHEMA,
        "recent_days": window,
        "sources": entries,
    }


def _register_builtin_unknown_adapters() -> None:
    for source_id in UNKNOWN_BUILTIN_SOURCES:
        register_import_source_adapter(source_id, UnknownImportSourceAdapter(source_id))


_register_builtin_unknown_adapters()
