"""Extracted submodule ``acp_path_safety`` from ``acp_stdio_client.py``."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any


ACP_PROTOCOL_VERSION = 1


_MAX_STDERR_TAIL_CHARS = 4096


_MAX_DENIED_PATH_RECORDS = 32


_MAX_READ_SCAN_BYTES = 2 * 1024 * 1024


_MAX_READ_RETURN_BYTES = 512 * 1024


_MAX_WRITE_BYTES = 4 * 1024 * 1024


_SENSITIVE_DIRS = frozenset({".git", ".aws", ".ssh", ".gnupg"})


_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


_SENSITIVE_EXACT_FILES = frozenset({
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
    "credentials.json",
    "auth.json",
})


_SENSITIVE_PREFIXES = ("id_rsa", "id_ed25519")


_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


_SEARCH_SENSITIVE_TOKENS = (
    ".env",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
    "credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
)


_MUTATING_TITLE_MARKERS = (
    "write",
    "edit",
    "delete",
    "execute",
    "shell",
    "bash",
    "cmd",
    "terminal",
    "patch",
    "move",
)


_WIN_FLAGS = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0)
    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
)


_AUTH_MARKERS = (
    "authentication failed", "authentication error", "authentication required",
    "auth failed", "auth error", "auth_required", "unauthorized",
    "unauthenticated", "not logged in", "sign in",
    "login required", "invalid api key", "invalid_api_key",
    "expired token", "invalid token",
    "http 401", "http 403",
)


_AUTH_HTTP_STATUS_RE = re.compile(
    r"(?:\bhttp(?:/\d(?:\.\d)?)?\s+"
    r"|\bstatus(?:\s*_?\s*code)?\s*[:=]\s*"
    r"|\berror(?:\s*_?\s*code)?\s*[:=]\s*)(?:401|403)\b",
    re.IGNORECASE,
)


_CAPACITY_MARKERS = (
    "resource-exhausted", "resource_exhausted", "at capacity",
    "rate limit", "rate_limit", "too many requests", "overloaded",
    "try again in a few minutes", "service unavailable", "http 429",
    "status 429", "status 503",
)


_MODEL_FAULT_MARKERS = (
    "model not found", "model_not_found", "unknown model",
    "unknown_model", "invalid model", "invalid_model",
)


_READONLY_TOOL_KINDS = frozenset({"read", "search", "fetch", "grep", "glob", "list", "ls", "find"})


_DIRECTORY_SEARCH_TOOL_KINDS = frozenset({"search", "grep", "glob", "list", "ls", "find"})


_SEARCH_TOKENS = frozenset({"grep", "rg", "glob", "find", "list", "ls", "search"})


_SEARCH_INPUT_KEYS = frozenset({"pattern", "query", "glob", "include", "regex", "search", "find", "grep"})


_PATH_INPUT_KEYS = frozenset({
    "path", "paths", "file", "files", "filepath", "targetfile",
    "filename", "uri", "cwd", "dir", "directory", "root",
})


_MUTATING_TOOL_KINDS = frozenset({"edit", "write", "delete", "execute", "move"})


_REVERSIBLE_TOOL_STATUSES = frozenset({"failed", "error", "denied", "cancelled", "rejected"})


_COMPLETED_TOOL_STATUSES = frozenset({"completed", "succeeded", "success", "done", "ok"})


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


_METHOD_NOT_FOUND = -32601


def _is_sensitive_component(part: str) -> bool:
    if not isinstance(part, str):
        return False
    lowered = part.strip().lower()
    if not lowered:
        return False
    if lowered.startswith(".env"):
        return lowered not in _SAFE_ENV_TEMPLATES
    if lowered in _SENSITIVE_DIRS or lowered in _SENSITIVE_EXACT_FILES:
        return True
    if lowered.startswith(_SENSITIVE_PREFIXES):
        return True
    return lowered.endswith(_SENSITIVE_SUFFIXES)


def _has_invalid_raw_path_syntax(raw_path: Any) -> bool:
    if not isinstance(raw_path, str):
        return True
    if not raw_path.strip() or "\x00" in raw_path:
        return True
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        return True
    if raw_path.startswith("~"):
        return True
    if re.match(r"^[A-Za-z]:(?![\\/])", raw_path):
        return True
    without_drive = re.sub(r"^[A-Za-z]:", "", raw_path)
    if ":" in without_drive:
        return True
    return False


def is_safe_readonly_path(
    raw_path: Any,
    workspace_root: str | os.PathLike[str],
    *,
    allow_directory: bool = False,
) -> tuple[bool, str]:
    if _has_invalid_raw_path_syntax(raw_path):
        return False, "invalid_path"
    ws_root = Path(workspace_root).resolve()
    raw_p = Path(raw_path)
    joined = raw_p if raw_p.is_absolute() else (ws_root / raw_p)
    try:
        resolved = joined.resolve()
    except OSError:
        return False, "invalid_path"
    if not resolved.is_relative_to(ws_root):
        return False, "outside_workspace"
    if not raw_p.is_absolute():
        for part in raw_p.parts:
            if part not in (".", "..") and _is_sensitive_component(part):
                return False, "sensitive_path_denied"
    try:
        rel_parts = resolved.relative_to(ws_root).parts
    except ValueError:
        return False, "outside_workspace"
    if any(_is_sensitive_component(part) for part in rel_parts):
        return False, "sensitive_path_denied"
    if resolved == ws_root:
        if allow_directory:
            return True, "ok"
        return False, "not_regular_file"
    if resolved.exists() and resolved.is_dir() and not allow_directory:
        return False, "not_regular_file"
    return True, "ok"


def is_safe_workspace_write_path(
    raw_path: Any,
    workspace_root: str | os.PathLike[str],
) -> tuple[bool, str]:
    if _has_invalid_raw_path_syntax(raw_path):
        return False, "invalid_path"
    ws_root = Path(workspace_root).resolve()
    raw_p = Path(raw_path)
    joined = raw_p if raw_p.is_absolute() else (ws_root / raw_p)
    tail: list[str] = []
    ancestor = joined
    while not ancestor.exists() and ancestor != ancestor.parent:
        tail.append(ancestor.name)
        ancestor = ancestor.parent
    tail.reverse()
    if any(part == ".." for part in tail):
        return False, "outside_workspace"
    try:
        resolved_ancestor = ancestor.resolve()
        resolved = resolved_ancestor.joinpath(*tail) if tail else resolved_ancestor
        direct_resolved = joined.resolve()
    except OSError:
        return False, "invalid_path"
    if not resolved.is_relative_to(ws_root) or not direct_resolved.is_relative_to(ws_root):
        return False, "outside_workspace"
    if resolved == ws_root:
        return False, "not_regular_file"
    if not raw_p.is_absolute():
        for part in raw_p.parts:
            if part not in (".", "..") and _is_sensitive_component(part):
                return False, "sensitive_path_denied"
    try:
        rel_parts = resolved.relative_to(ws_root).parts
    except ValueError:
        return False, "outside_workspace"
    if any(_is_sensitive_component(part) for part in rel_parts):
        return False, "sensitive_path_denied"
    if resolved.exists() and resolved.is_dir():
        return False, "not_regular_file"
    return True, "ok"


def _directory_has_sensitive_files(
    target_dir: Path,
    workspace_root: Path,
    *,
    max_entries: int = 4096,
    max_depth: int = 16,
) -> bool:
    try:
        ws_root = workspace_root.resolve()
        start = target_dir.resolve()
    except (OSError, RuntimeError):
        return True
    if not start.is_relative_to(ws_root):
        return True
    if start != ws_root and _is_sensitive_component(start.name):
        return True
    stack: list[tuple[Path, int]] = [(start, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            return True
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited > max_entries:
                        return True
                    if _is_sensitive_component(entry.name):
                        return True
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                        entry_path = Path(entry.path)
                        resolved = entry_path.resolve()
                    except (OSError, RuntimeError):
                        return True
                    if not resolved.is_relative_to(ws_root):
                        return True
                    if is_dir:
                        stack.append((entry_path, depth + 1))
        except (OSError, RuntimeError):
            return True
    return False


def _line_has_sensitive_segment(line: str) -> bool:
    for segment in re.split(r"[/\\\s\"':=,;()\[\]{}<>|]+", line):
        if _is_sensitive_component(segment):
            return True
    return False


def redact_sensitive_output_lines(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    output: list[str] = []
    for line in text.splitlines(keepends=True):
        ending = ""
        body = line
        if body.endswith("\r\n"):
            ending = "\r\n"
            body = body[:-2]
        elif body.endswith("\n") or body.endswith("\r"):
            ending = body[-1]
            body = body[:-1]
        if _line_has_sensitive_segment(body):
            output.append("[REDACTED_SENSITIVE_PATH]" + ending)
        else:
            output.append(line)
    return "".join(output)


def _record_sensitive_denied_path(bucket: list[str], raw_path: str, ws_root: Path) -> None:
    try:
        ws_resolved = ws_root.resolve()
        candidate = Path(raw_path)
        joined = candidate if candidate.is_absolute() else (ws_resolved / candidate)
        label = joined.resolve().relative_to(ws_resolved).as_posix()
    except (ValueError, OSError, RuntimeError):
        label = Path(raw_path).name
    if label and label not in bucket and len(bucket) < _MAX_DENIED_PATH_RECORDS:
        bucket.append(label)


def _record_outside_denied_path(bucket: list[str], raw_path: str, ws_root: Path) -> None:
    ws_resolved = ws_root.resolve()
    candidate = Path(raw_path)
    joined = candidate if candidate.is_absolute() else (ws_resolved / candidate)
    try:
        target = joined.resolve()
    except (OSError, RuntimeError):
        target = joined
    try:
        label = os.path.relpath(target, ws_resolved).replace("\\", "/")
    except ValueError:
        label = f"<cross_drive>/{Path(raw_path).name.lower()}"
    if label and label not in bucket and len(bucket) < _MAX_DENIED_PATH_RECORDS:
        bucket.append(label)


def _record_sensitive_path_to_stats(stats: dict[str, Any], raw_path: str, ws_root: Path) -> None:
    bucket = stats.get("denied_sensitive_paths")
    if not isinstance(bucket, list):
        bucket = []
        stats["denied_sensitive_paths"] = bucket
    _record_sensitive_denied_path(bucket, raw_path, ws_root)


def _record_outside_path_to_stats(stats: dict[str, Any], raw_path: str, ws_root: Path) -> None:
    bucket = stats.get("denied_outside_paths")
    if not isinstance(bucket, list):
        bucket = []
        stats["denied_outside_paths"] = bucket
    _record_outside_denied_path(bucket, raw_path, ws_root)
