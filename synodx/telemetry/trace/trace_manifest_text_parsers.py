"""Extracted submodule ``trace_manifest_text_parsers`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import stat as _stat_mod
from collections.abc import Mapping
from pathlib import Path
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.storage.analytics.dispatch_analytics import parse_plan_wp_titles
from synodx.runtime.paths import reject_reparse_chain
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_lane_constants import _SLICE_ID_HEADING_RE, _SLICE_ID_LABEL_RE
from synodx.telemetry.trace.trace_semantic_titles import _sanitize_semantic_title
from synodx.telemetry.trace.trace_mobile_session_collector import _safe_resolve


def _read_json_file(path: Path, root_real: Path | None, diagnostics: dict,
                    source_files: list, *, require_dict: bool = False) -> object:
    try:
        present = path.exists() or path.is_symlink()
    except OSError:
        present = True
    if not present:
        return None
    resolved = _safe_resolve(path, root_real)
    if resolved is None:
        diagnostics["unsafe_paths"].append(str(path))
        return None
    if not resolved.is_file():
        diagnostics["unreadable"] += 1
        return None
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        diagnostics["corrupt"] += 1
        return None
    if require_dict and not isinstance(payload, dict):
        diagnostics["corrupt"] += 1
        return None
    source_files.append(str(resolved))
    return payload


def _decode_utf8_head_strict(raw: bytes, *, truncated: bool) -> str:
    func = getattr(_dispatch_analytics, "decode_utf8_head_strict", None)
    if func is not None:
        return func(raw, truncated=truncated)
    if truncated:
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        return decoder.decode(raw, final=False)
    return raw.decode("utf-8", "strict")


def _extract_markdown_heading_from_head(raw: bytes, *, truncated: bool,
                                        max_len: int = 120) -> str | None:
    """Shared 4KB-head heading parser; unclosed YAML frontmatter -> None."""
    func = getattr(_dispatch_analytics, "extract_markdown_heading_from_head", None)
    if func is not None:
        return func(raw, truncated=truncated, max_len=max_len)
    try:
        text = _decode_utf8_head_strict(raw, truncated=truncated)
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if lines and lines[0].lstrip("\ufeff").strip() == "---":
        close = next(
            (i for i, line in enumerate(lines[1:], 1)
             if line.strip() == "---"), None)
        if close is None:
            return None
        lines = lines[close + 1:]
    for line in lines:
        match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if match:
            return _sanitize_semantic_title(match.group(1), max_len=max_len)
    return None


def _dual_base_candidate_status(candidate: Path, root: Path):
    """Return (fingerprint status, eligible path entry) for one base candidate."""
    try:
        if not candidate.exists() and not candidate.is_symlink():
            return (str(candidate), None, None), None
        reject_reparse_chain(candidate)
        resolved = candidate.resolve()
        if resolved.exists():
            st = resolved.stat()
            status = (str(resolved), st.st_mtime_ns, st.st_size)
        else:
            status = (str(candidate), None, None)
            return status, None
    except (OSError, ValueError, RuntimeError):
        return (str(candidate), None, None), None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return status, None
    return status, (candidate, str(resolved))


def _resolve_dual_base_relpath(req_dir: Path, project_root: Path,
                               raw_path: object, *,
                               budget: dict | None = None) -> Path | None:
    """Resolve a relative manifest path against both bases; abstain on conflict."""
    text = _text(raw_path)
    if text is None:
        return None
    text = text.replace("\\", "/")
    if (not text or "\x00" in text or text.startswith("/")
            or re.match(r"^[A-Za-z]:", text)):
        return None
    try:
        rel_path = Path(text)
    except (OSError, ValueError):
        return None
    if rel_path.is_absolute() or ".." in text.split("/"):
        return None
    cache = budget.get("trace_json_cache") if budget is not None else None
    cache_key = ("_dual_rel", req_dir, project_root, text)
    if isinstance(cache, dict) and cache_key in cache:
        resolved, statuses = cache[cache_key]
        if budget is not None:
            budget["fingerprint"].extend(statuses)
        return resolved
    root = project_root.resolve()
    found: list[tuple[Path, str]] = []
    statuses: list[tuple] = []
    for base in (req_dir, project_root):
        path = base / rel_path
        status, entry = _dual_base_candidate_status(path, root)
        statuses.append(status)
        if entry is not None:
            found.append(entry)
    if budget is not None:
        budget["fingerprint"].extend(statuses)
    resolved = None
    if found and len({real for _, real in found}) == 1:
        resolved = found[0][0]
    if isinstance(cache, dict):
        cache[cache_key] = (resolved, statuses)
    return resolved


def _record_fingerprint(path: Path, project_root: Path, budget: dict) -> None:
    try:
        reject_reparse_chain(path)
        resolved = path.resolve()
        if not resolved.is_relative_to(project_root.resolve()):
            return
        st = resolved.stat()
    except (OSError, ValueError, RuntimeError):
        return
    budget["fingerprint"].append((str(resolved), st.st_mtime_ns, st.st_size))


def _safe_read_catalog_bytes(path: Path, project_root: Path, budget: dict,
                             *, max_bytes: int) -> tuple[bytes, bool] | None:
    """Fail-safe bounded read with a strict unbuffered physical byte cap."""
    try:
        reject_reparse_chain(path)
        resolved = path.resolve()
        if not resolved.is_relative_to(project_root.resolve()):
            return None
        if not resolved.is_file():
            return None
        parent = str(resolved.parent)
        used = budget["files_per_dir"].get(parent, 0)
        if used >= budget["max_files_per_dir"]:
            budget["truncated"] = True
            return None
        remaining = budget["max_total_bytes"] - budget["bytes_read"]
        st_pre = resolved.stat()
        preread = min(st_pre.st_size, max_bytes)
        if remaining <= 0 or preread > remaining:
            budget["truncated"] = True
            budget["exhausted"] = True
            return None
        budget["files_per_dir"][parent] = used + 1
    except (OSError, ValueError, RuntimeError):
        return None
    fd = None
    try:
        # os.open + os.read avoids BufferedReader's 8KB prefetch: each physical
        # read is capped by the still-available budget, so the OS can never
        # pull more than max_total_bytes across all catalog files.
        fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        st = os.fstat(fd)
        if not _stat_mod.S_ISREG(st.st_mode):
            return None
        truncated = st.st_size > max_bytes
        chunks: list[bytes] = []
        got = 0
        while got < preread:
            chunk = os.read(fd, min(preread - got, remaining - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        raw = b"".join(chunks)
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    budget["bytes_read"] += len(raw)
    budget["fingerprint"].append((str(resolved), st.st_mtime_ns, st.st_size))
    return raw, truncated


_CATALOG_JSON_MISSING = object()


def _catalog_json_remember(cache: object, path: Path,
                           payload: Mapping | None) -> dict | None:
    if isinstance(cache, dict):
        cache[path] = _CATALOG_JSON_MISSING if payload is None else payload
    return None if payload is None else payload


def _read_catalog_json(path: Path, project_root: Path,
                       budget: dict) -> dict | None:
    cache = budget.get("trace_json_cache")
    if isinstance(cache, dict) and path in cache:
        cached = cache[path]
        return None if cached is _CATALOG_JSON_MISSING else cached
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_plan_bytes"])
    if got is None:
        return _catalog_json_remember(cache, path, None)
    raw, truncated = got
    if truncated:
        budget["truncated"] = True
        return _catalog_json_remember(cache, path, None)
    try:
        payload = json.loads(raw.decode("utf-8", "strict"))
    except (UnicodeDecodeError, ValueError):
        return _catalog_json_remember(cache, path, None)
    if not isinstance(payload, Mapping):
        return _catalog_json_remember(cache, path, None)
    if isinstance(cache, dict):
        cache[path] = payload
    return payload


def _slice_identity_token_allowed(token: str) -> bool:
    """Only explicit slice identities count; versions and file/WP ids do not."""
    if re.match(r"(?i)^v\d", token):
        return False
    lowered = token.lower()
    if "plan-frozen" in lowered or lowered.startswith("plan-"):
        return False
    # Reject WP/round identifiers such as F2-R1-004 or TSR-S1-R1-003.
    if re.match(r"^[A-Za-z]{1,4}\d*(?:-[A-Za-z]{1,4}\d*)+-\d+$", token):
        return False
    return True


def _extract_slice_ids_from_text(text: str, *,
                                 allow_heading: bool = False) -> set:
    found: set = set()
    for line in text.splitlines():
        for match in _SLICE_ID_LABEL_RE.finditer(line):
            found.add(match.group(1))
        if allow_heading and re.match(r"^#\s+", line):
            for match in _SLICE_ID_HEADING_RE.finditer(line):
                token = match.group(1)
                if _slice_identity_token_allowed(token):
                    found.add(token)
    return found


def _parse_plan_markdown_titles(raw_bytes: bytes) -> dict:
    out = {
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "slice_title": None,
        "slice_ids": [],
        "wp_titles": {},
    }
    try:
        text = raw_bytes.decode("utf-8-sig", "strict")
    except UnicodeDecodeError:
        return out
    out["slice_ids"] = sorted(
        _extract_slice_ids_from_text(text, allow_heading=True))
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        close = next(
            (i for i, line in enumerate(lines[1:], 1)
             if line.strip() == "---"), None)
        if close is not None:
            lines = lines[close + 1:]
    for line in lines:
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            out["slice_title"] = _sanitize_semantic_title(match.group(1))
            break
    parsed_wp_titles = parse_plan_wp_titles(text)
    if isinstance(parsed_wp_titles, Mapping):
        out["wp_titles"] = dict(parsed_wp_titles)
    return out
