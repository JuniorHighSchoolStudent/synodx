"""Extracted submodule ``runtime_lifecycle_scan_collectors`` from ``runtime_lifecycle_scanner.py``."""

import hashlib
import json
import os
import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.telemetry.gc.runtime_lifecycle_scan_helpers import (
    _BLOCK_RE,
    _CN_NEGATED_MERGE_RE,
    _EMPTY_FACTS,
    _EMPTY_SUPERSEDED,
    _EN_NEGATED_MERGE_RE,
    _MAX_HASH_FILES,
    _SELF_SUPERSEDED_RE,
    _STATUS_LINE_LIMIT,
    _STATUS_PREFIX_RE,
    _STORE_RE,
    _SUPERSEDED_RE,
    _TERMINAL_RE,
    _TS_RE,
    _UNRESOLVED_MARKERS,
    _ZERO_BLOCKER_RE,
    _stats,
    _win_long_path,
)


def _classify_evidence_class(path: Path, entry_id: str, is_worktree: bool,
                             linked_request_id: str | None = None,
                             *, store: bool | None = None, allow_unlinked: bool = False,
                             allowed_classes: tuple = ()) -> str:
    """Store detection walks only when `store` is unknown; a traversal error fails closed."""
    failed = []
    if store is None:
        # Always prefix so a shallow root can be walked into >MAX_PATH descendants;
        # use the prefixed path for both the dir check and the walk (same as `_stats`).
        scan_path = Path(_win_long_path(path, always_prefix=True))
        if scan_path.is_symlink() or not scan_path.is_dir():
            store = bool(_STORE_RE.search(path.name))
        else:
            store = any(_STORE_RE.search(name) for _base, dirs, names in os.walk(
                scan_path, followlinks=False, onerror=failed.append)
                for name in (*dirs, *names))
    if failed:
        # A traversal error wins over any store hit: fail closed before reclaimability.
        return "unknown"
    if store:
        if (linked_request_id is None and allow_unlinked
                and "legacy_unlinked_store" in allowed_classes):
            return "legacy_unlinked_store"
        return "persistent_store"
    if is_worktree:
        return "merged_worktree"
    if any(hint in name for name in entry_id.lower().split("/") for hint in ("log", "probe")):
        return "diagnostic_log"
    if linked_request_id is None:
        return "scratch_runtime" if allow_unlinked else "unknown"
    return "scratch_runtime"


def _superseded_marker(lines) -> bool:
    """An explicit `superseded_by` key or a status line's 被替代 never turns terminal.

    Prose such as `首轮被替代回执原件` in a non-status bullet is historical narration,
    not a supersede verdict, so only status lines may carry 被替代/superseded. An
    explicit self-declaration ("本请求已被替代") is a verdict wherever it appears.
    """
    for line in lines[:_STATUS_LINE_LIMIT]:
        found = _SUPERSEDED_RE.search(line)
        if found and found.group(1).strip("*`'\"").lower() not in _EMPTY_SUPERSEDED:
            return True
        if _STATUS_PREFIX_RE.match(line) and any(
                hint in line.lower() for hint in ("被替代", "superseded")):
            return True
        if _SELF_SUPERSEDED_RE.search(line):
            return True
    return False


def _has_unresolved_marker(lowered: str) -> bool:
    """Negations and real blockers stay unresolved; `0 Blocker` does not block closure."""
    if any(marker in lowered for marker in _UNRESOLVED_MARKERS):
        return True
    if _CN_NEGATED_MERGE_RE.search(lowered) or _EN_NEGATED_MERGE_RE.search(lowered):
        return True
    cleaned = _ZERO_BLOCKER_RE.sub("", lowered)
    return _BLOCK_RE.search(cleaned) is not None


def _file_mtime(path: Path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _request_terminal(project_root: Path, request_id: str | None):
    """A present `result.json` is authoritative: any defect is non-terminal, never `result.md`."""
    if request_id is None:
        return None, None
    base = project_root / "coordination" / "requests" / request_id
    json_path, md_path, result_md = base / "result.json", base / "result.md", False
    if json_path.exists():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if (not isinstance(data, Mapping) or data.get("request_id") != request_id
                or data.get("superseded_by") or "status" not in data or "terminal_at" not in data):
            return False, None
        status, stamp = str(data["status"]), data["terminal_at"]
    else:
        try:
            lines = md_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError: return None, None
        result_md = True
        if _superseded_marker(lines[:_STATUS_LINE_LIMIT]): return False, None
        found = [line for line in lines[:_STATUS_LINE_LIMIT] if _STATUS_PREFIX_RE.match(line)]
        if not found: return None, None
        lowered = [line.lower() for line in found]
        verdicts = {_TERMINAL_RE.search(line) is not None for line in lowered}
        if verdicts != {True} or any(_has_unresolved_marker(line) for line in lowered):
            return False, None
        status = stamp = found[0]
    lowered = status.lower()
    if _has_unresolved_marker(lowered) or not _TERMINAL_RE.search(lowered):
        return False, None
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool): return True, float(stamp)
    match = _TS_RE.search(str(stamp or ""))
    if match is None: return True, _file_mtime(md_path) if result_md else None
    iso = f"{match.group(1)}T{match.group(2) or '00:00:00'}{match.group(3) or '+00:00'}"
    try:
        return True, datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError: return True, _file_mtime(md_path) if result_md else None


def _git(cwd: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=runtime_timeout("GIT_WORKTREE"))
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _git_facts(project_root: Path, path: Path, base_ref: str) -> dict:
    head = _git(path, "rev-parse", "HEAD")
    status = _git(path, "--no-optional-locks", "status", "--porcelain")
    count = _git(project_root, "rev-list", "--count", f"{base_ref}..{head.strip()}") if head and head.strip() else None
    if head is None or status is None or count is None or not count.strip().isdigit():
        return {**_EMPTY_FACTS, "git_inspect_ok": False}
    stamp = (_git(path, "log", "-1", "--format=%ct") or "").strip()
    return {"git_inspect_ok": True, "head_commit_ts": float(stamp) if stamp.isdigit() else None,
            "dirty_count": sum(1 for line in status.splitlines() if line.strip()),
            "unmerged_commits": int(count.strip()), "worktree_head": head.strip(),
            "fingerprint_body": "\x1f".join(
                (head.strip(), _git(path, "rev-parse", "HEAD^{tree}") or "", status))}


def _path_under(path: Path, parent: Path) -> bool:
    """Resolved containment including equality; an unresolvable path fails closed."""
    try:
        resolved = path.resolve()
        return resolved == parent or parent in resolved.parents
    except OSError:
        return True


def discover_external_worktrees(project_root: Path, *, base_ref: str = "HEAD",
                                pid_probe_fn=None,
                                ignore_lease_names: frozenset[str] = frozenset()) -> list[dict]:
    """Read-only inventory of registered worktrees outside the project's runtime tree."""
    from synodx.telemetry.gc.runtime_root_layout import (
        evaluate_ephemeral_external_worktree,
        resolve_managed_runtime_root,
    )
    root = Path(project_root).resolve()
    listing = _git(root, "--no-optional-locks", "worktree", "list", "--porcelain")
    if listing is None:
        return []
    legacy_wt = (root / "coordination" / ".runtime" / "worktrees").resolve()
    managed_wt = (resolve_managed_runtime_root(root) / "worktrees").resolve()
    found, stanza = [], {}
    for raw in (*listing.splitlines(), ""):
        line = raw.strip()
        if not line:
            if stanza.get("worktree"):
                found.append(stanza)
            stanza = {}
            continue
        key, _, value = line.partition(" ")
        if key in ("worktree", "HEAD", "branch", "detached", "prunable"):
            stanza[key] = value.strip()
    result = []
    for item in found:
        wt_path = Path(item["worktree"])
        if wt_path.resolve() == root or _path_under(wt_path, legacy_wt) or _path_under(wt_path, managed_wt):
            continue
        detached = "detached" in item
        row = {"path": str(wt_path), "head": item.get("HEAD"),
               "branch": item.get("branch"), "detached": detached,
               "prunable": "prunable" in item}
        facts = _git_facts(root, wt_path, base_ref) if wt_path.exists() else None
        eph_view = evaluate_ephemeral_external_worktree(
            root, wt_path, detached=detached, git_facts=facts, pid_probe_fn=pid_probe_fn,
            ignore_lease_names=ignore_lease_names,
        )
        if eph_view is not None:
            row.update(eph_view)
        elif not wt_path.exists():
            row.update(lifecycle_state="missing_prunable",
                       resume_hint="prune_missing_worktree",
                       cleanup_command="git worktree prune")
        else:
            assert facts is not None
            if not facts["git_inspect_ok"]:
                row.update(lifecycle_state="unknown_protected",
                           resume_hint="reconcile_unknown_state")
            elif facts["dirty_count"] > 0 or facts["unmerged_commits"] > 0:
                row.update(lifecycle_state="resumable_dirty_or_unmerged",
                           resume_hint="resume_dirty_worktree")
            else:
                row.update(lifecycle_state="reclaimable_clean_worktree", resume_hint=None,
                           cleanup_command=f'git worktree remove "{wt_path}"')
        result.append(row)
    return result


def compute_entry_fingerprint(project_root: Path, entry_id: str, path: Path, *,
                              is_worktree: bool, head_sha: str | None = None,
                              max_hash_files: int = _MAX_HASH_FILES) -> str | None:
    """Content-level fingerprint; `None` when the hash cap blocks a full binding."""
    path = Path(path)
    if is_worktree:
        body = "\x1f".join((head_sha or "", _git(path, "rev-parse", "HEAD^{tree}") or "",
                            _git(path, "--no-optional-locks", "status", "--porcelain") or ""))
    else:
        body = _stats(path, max_hash_files=max_hash_files).get("content_sha256")
    if body is None: return None
    return hashlib.sha256(
        f"{Path(project_root).resolve()}\x1f{entry_id}\x1f{body}".encode("utf-8")).hexdigest()


def _classify(entry: Mapping, policy: Mapping, requests_readable: bool) -> tuple[str, str]:
    """First matching objective fact wins; the fallthrough is `reclaimable_terminal`."""
    checks = (
        (not requests_readable, "unknown_protected", "requests_dir_unreadable"),
        (entry["is_symlink"], "unknown_protected", "symlink_not_followed"),
        (entry["hold_active"], "protected_by_policy_or_hold", "hold_active"),
        (entry["entry_id"].split("/")[0] in policy["protected_subdirs"],
         "protected_by_policy_or_hold", "protected_subdir"),
        # B-01: an unverifiable fingerprint is `unknown_protected`, ahead of class policy.
        (entry["fingerprint_capped"], "unknown_protected", "fingerprint_cap_exceeded"),
        (entry["evidence_class"] not in policy["allowed_evidence_classes"],
         "protected_by_policy_or_hold", "evidence_class_not_reclaimable"),
        (entry["lock_active"] == "unknown", "unknown_protected", "lock_state_unknown"),
        (entry["lock_active"] is True, "active_in_flight", "live_lock_or_pid"),
        (entry["is_worktree"] and entry["git_inspect_ok"] is False,
         "unknown_protected", "git_inspection_failed"),
        (entry["is_worktree"] and (entry["dirty_count"] or entry["unmerged_commits"]),
         "resumable_dirty_or_unmerged", "dirty_or_unmerged"),
        (entry["linked_request_id"] and entry["request_terminal"] is not True,
         "resumable_open_request", "open_request"),
        (entry["linked_request_id"] is None and policy["allow_unlinked_runtime_dirs"] is not True,
         "unknown_protected", "unclassified_unlinked_entry"),
        (entry["is_worktree"] and not policy["allow_worktree_prune"],
         "protected_by_policy_or_hold", "worktree_prune_disabled"),
    )
    return next(((state, reason) for hit, state, reason in checks if hit),
                ("reclaimable_terminal", "terminal_or_orphan"))
