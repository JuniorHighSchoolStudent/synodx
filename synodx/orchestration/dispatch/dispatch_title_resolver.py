"""Dispatch semantic title and local read-path resolution (Layer 4)."""

from __future__ import annotations

import os
import re
from pathlib import Path

from synodx.storage.analytics.dispatch_analytics import extract_markdown_heading_from_head, sanitize_semantic_title
from synodx.orchestration.dispatch.dispatch_prompt import DispatchPromptError
from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.ledgers.store_semantic_checkpoints import read_execution_anchor
from synodx.orchestration.plan_review.plan_binding_verifier import _ledger_plan_digests, _manifest_binding_for_dir, _plan_by_approved_manifest, _plan_request_dirs, _plan_text, _safe_read_bounded_head, _unique_plan_by_digest


def _strip_file_count(title: str) -> str:
    return re.sub(
        r"\s*[（(]\s*\d+\s*(?:个\s*)?(?:文件[s]?|files?)\s*[）)]\s*$",
        "", title).strip()


def _extract_plan_titles(path: Path, wp_id: str | None) -> tuple[str | None, str | None]:
    try:
        reject_reparse_chain(path)
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, ValueError, UnicodeError):
        return None, None
    slice_title = extract_markdown_heading_from_head(raw, truncated=False)
    wp_title = None
    if wp_id:
        pattern = re.compile(
            r"^###\s+" + re.escape(wp_id) + r"[:：]\s*(.+?)\s*$", re.MULTILINE)
        match = pattern.search(text)
        if match is not None:
            wp_title = sanitize_semantic_title(_strip_file_count(match.group(1)))
    return wp_title, slice_title


def _hit_request_dir(dirs: list[Path], path: Path) -> Path:
    for directory in dirs:
        try:
            if path.is_relative_to(directory.resolve()):
                return directory
        except (OSError, ValueError):
            continue
    return path.parent


def _resolve_exact_plan_titles(
    root: Path, *, wp_id, slice_id, plan_id, plan_anchor_digest,
) -> tuple[str | None, str | None]:
    """Resolve titles only via exact plan binding (steps 2/3); never infer."""
    if not plan_id:
        return None, None
    if plan_anchor_digest:
        digests = _ledger_plan_digests(root, plan_id)
        if digests is None or digests != {plan_anchor_digest}:
            return None, None
        dirs = _plan_request_dirs(root, plan_id)
        if not dirs:
            return None, None
        path = _unique_plan_by_digest(dirs, plan_anchor_digest, root)
        if path is None:
            return None, None
        binding, ok = _manifest_binding_for_dir(
            _hit_request_dir(dirs, path), plan_id)
        if not ok or (binding and binding != plan_anchor_digest):
            return None, None
    else:
        path = _plan_by_approved_manifest(
            root, plan_id=plan_id, slice_id=slice_id)
    if path is None:
        return None, None
    return _extract_plan_titles(path, wp_id)


def _dispatch_task_file_path(root, task_file) -> Path:
    raw_path = Path(task_file)
    if raw_path.is_absolute():
        return raw_path
    if raw_path.resolve().exists():
        return raw_path.absolute()
    return Path(root) / raw_path


def _resolve_dispatch_semantic_titles(
    root, args, *, wp_id, slice_id, plan_id, plan_anchor_digest,
) -> dict[str, str | None]:
    """Merge explicit CLI titles, bounded task-file heading and exact plan titles."""
    titles = {
        "task_title": sanitize_semantic_title(getattr(args, "task_title", None)),
        "wp_title": sanitize_semantic_title(getattr(args, "wp_title", None)),
        "slice_title": sanitize_semantic_title(getattr(args, "slice_title", None)),
    }
    if titles["task_title"] is None:
        task_file = getattr(args, "task_file", None)
        if task_file is not None:
            path = _dispatch_task_file_path(root, task_file)
            head = _safe_read_bounded_head(path, Path(root), max_bytes=4096)
            if head is not None:
                titles["task_title"] = extract_markdown_heading_from_head(
                    head[0], truncated=head[1])
    raw_plan_id = _plan_text(plan_id) or _plan_text(getattr(args, "plan_id", None))
    if plan_id is None and plan_anchor_digest is None:
        path = _plan_by_approved_manifest(
            root, plan_id=raw_plan_id, slice_id=slice_id)
        exact_wp, exact_slice = (
            _extract_plan_titles(path, wp_id)
            if path is not None else (None, None))
    else:
        exact_wp, exact_slice = _resolve_exact_plan_titles(
            root, wp_id=wp_id, slice_id=slice_id, plan_id=raw_plan_id,
            plan_anchor_digest=plan_anchor_digest)
    if titles["wp_title"] is None:
        titles["wp_title"] = exact_wp
    if titles["slice_title"] is None:
        titles["slice_title"] = exact_slice
    return titles


def _load_execution_anchor(args, root, receipt):
    anchor_id = getattr(args, 'anchor_id', None)
    if not anchor_id:
        return None, None
    receipt['anchor_id'] = anchor_id
    anchor = read_execution_anchor(root, anchor_id)
    if anchor is None:
        return None, {'code': 'execution_anchor_not_found',
                      'message': 'execution anchor not found',
                      'gaps': ['execution_anchor_not_found']}
    if anchor.get('superseded_by') is not None or anchor.get('superseded') is True:
        return None, {'code': 'execution_anchor_superseded',
                      'message': 'execution anchor superseded',
                      'gaps': ['execution_anchor_superseded']}
    receipt['execution_anchor_digest'] = anchor.get('execution_anchor_digest')
    return anchor.get('execution_roster_intent'), None


class _RepoRelativeMaterial:
    """Path-like material whose header uses the repo-relative path."""

    __slots__ = ('_absolute', '_relative')

    def __init__(self, absolute, relative):
        self._absolute = str(absolute)
        self._relative = str(relative)

    def __fspath__(self):
        return self._absolute

    def __str__(self):
        return self._relative


def _is_forbidden_unc_or_nul(raw_input) -> bool:
    """Return True if raw_input contains NUL or any UNC / multi-slash prefix."""
    try:
        raw = os.fspath(raw_input)
    except TypeError:
        return True
    text = raw.decode('utf-8', 'surrogateescape') if isinstance(raw, bytes) else str(raw)
    return '\x00' in text or text.replace('\\', '/').startswith('//')


def _raise_local_target_error(error_cls, error_code: str, detail: str, cause=None) -> None:
    err = (error_cls(error_code, detail)
           if issubclass(error_cls, DispatchPromptError)
           else error_cls(error_code))
    if cause is not None:
        raise err from cause
    raise err


def _verify_strict_parent_traversal(path: Path) -> None:
    """Reject '..' segments whose preceding component is not an existing directory."""
    if '..' not in path.parts:
        return
    parts = path.parts
    anchor = path.anchor
    start = 1 if anchor and parts and parts[0] == anchor else 0
    cur = Path(anchor) if anchor else Path('.')
    for part in parts[start:]:
        if part == '.':
            continue
        if part == '..':
            if not cur.is_dir():
                raise FileNotFoundError(f'{cur}: missing parent directory')
            cur = cur / '..'
        else:
            cur = cur / part


def _resolve_safe_local_target(
    raw_input,
    *,
    error_cls=OSError,
    error_code: str = 'forbidden_unc_or_nul_raw_output',
    strict: bool = False,
) -> Path:
    """Validate raw_input and its resolved target are local (non-UNC, non-NUL)."""
    if _is_forbidden_unc_or_nul(raw_input):
        _raise_local_target_error(error_cls, error_code, f'{raw_input}: forbidden path')
    try:
        path = Path(raw_input)
        if strict:
            _verify_strict_parent_traversal(path)
        resolved = path.resolve(strict=strict)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        _raise_local_target_error(error_cls, error_code, f'{raw_input}: {exc}', exc)
    if _is_forbidden_unc_or_nul(resolved):
        _raise_local_target_error(
            error_cls, error_code, f'{raw_input}: forbidden resolved target')
    return resolved


def _resolve_actual_read_path(raw_input, root) -> Path:
    """Resolve a task or inline read path with UNC/NUL guard and CWD-first lookup."""
    if _is_forbidden_unc_or_nul(raw_input):
        raise DispatchPromptError('inline_file_unreadable', f'{raw_input}: forbidden path')
    try:
        raw = Path(raw_input)
        if raw.is_absolute():
            cand = raw
        elif raw.is_file():
            cand = raw
        else:
            root_cand = Path(root) / raw
            cand = root_cand if root_cand.is_file() else raw
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        raise DispatchPromptError('inline_file_unreadable', f'{raw_input}: {exc}') from exc
    return _resolve_safe_local_target(
        cand, error_cls=DispatchPromptError, error_code='inline_file_unreadable',
        strict=True)


def _repo_rel_if_confined(actual_path: Path, root) -> str:
    """Return repo-relative POSIX path if strictly inside root, else str(actual_path)."""
    try:
        root_resolved = Path(root).resolve()
        cand = Path(actual_path).resolve(strict=False)
        if cand != root_resolved and root_resolved in cand.parents:
            return cand.relative_to(root_resolved).as_posix()
    except (OSError, ValueError, RuntimeError):
        pass
    return str(actual_path)
