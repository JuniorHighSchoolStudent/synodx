"""Unified runtime lifecycle scan; unverifiable entries fail closed into `unknown_protected`."""

import hashlib
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.lifecycle.runtime_gc_policy import (
    evaluate_gc_eligibility,
    normalize_runtime_gc_policy,
)

from synodx.telemetry.gc.runtime_lifecycle_scan_helpers import (
    RUNTIME_LIFECYCLE_SCHEMA,
    _EMPTY_FACTS,
    _FAST_FILE_BUDGET,
    _MAX_HASH_FILES,
    _PREVIEW_FIELDS,
    _STATE_HINTS,
    _STORE_RE,
    _hold_active,
    _iter_entries,
    _lock_active,
    _request_ids,
    _stats,
    _take,
    _win_long_path,
    probe_pid_liveness,
)
from synodx.telemetry.gc.runtime_lifecycle_scan_collectors import (
    _classify,
    _classify_evidence_class,
    _git_facts,
    _request_terminal,
    discover_external_worktrees,
    compute_entry_fingerprint,
)
from synodx.telemetry.gc.runtime_root_layout import (
    apply_zero_intrusion_classification,
    format_entry_rel_path,
    is_forced_protected_zero_intrusion,
    iter_managed_runtime_entries,
    resolve_managed_runtime_layout,
)

from synodx.telemetry.gc import (
    runtime_lifecycle_scan_helpers as _runtime_lifecycle_scan_helpers,
    runtime_lifecycle_scan_collectors as _runtime_lifecycle_scan_collectors,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _build_entry(project_root: Path, path: Path, entry_id: str, request_ids: set,
                 policy: Mapping, base_ref: str, requests_readable: bool,
                 max_hash_files: int, measure: tuple[int, int] | None = None,
                 store: bool | None = None, layout: Mapping | None = None) -> dict:
    """Deep entry, or a bounded fast one when `measure` is `(file_count, size_bytes)`."""
    linked = next((part for part in reversed(entry_id.split("/")) if part in request_ids), None)
    kind = ("worktree" if entry_id.startswith("worktrees/") else
            "runtime_dir" if path.is_dir() and not path.is_symlink() else "runtime_file")
    is_worktree = not path.is_symlink() and (kind == "worktree" or (path / ".git").exists())
    if measure is None:
        stats = _stats(path, content=not is_worktree, max_hash_files=max_hash_files)
        facts = (_git_facts(project_root, path, base_ref) if is_worktree else dict(_EMPTY_FACTS))
    else:
        stats = {"size_bytes": measure[1], "file_count": measure[0], "mtime_ns": 0, "content_sha256": None}
        facts = {**_EMPTY_FACTS, "git_inspect_ok": None}
    terminal, terminal_ts = _request_terminal(project_root, linked)
    if linked is None and policy["allow_unlinked_runtime_dirs"] is True:
        mtime_ts = stats["mtime_ns"] / 1e9
        terminal_ts = (max(mtime_ts, facts["head_commit_ts"] or 0.0)
                       if is_worktree else mtime_ts)
    body = facts["fingerprint_body"] if is_worktree else stats["content_sha256"]
    rel_path = (format_entry_rel_path(layout, entry_id, path)
                if isinstance(layout, Mapping) else path.relative_to(project_root).as_posix())
    entry = {"entry_id": entry_id, "rel_path": rel_path,
             "kind": kind, **stats, "last_modified_ts": stats["mtime_ns"] / 1e9,
             "linked_request_id": linked, "request_terminal": terminal, **facts,
             "is_symlink": path.is_symlink(), "is_worktree": is_worktree,
             "hold_active": _hold_active(entry_id, path, policy),
             "lock_active": _lock_active(path, path.is_symlink()), "terminal_ts": terminal_ts,
             "fingerprint_capped": measure is None and not is_worktree and body is None,
             "evidence_class": _classify_evidence_class(
                 path, entry_id, is_worktree, linked, store=store,
                 allow_unlinked=policy["allow_unlinked_runtime_dirs"] is True,
                 allowed_classes=policy["allowed_evidence_classes"])}
    if measure is not None and is_worktree:
        # A bounded fast scan cannot inspect git; the entry stays protected, never guessed.
        entry["lifecycle_state"], entry["state_reason"] = (
            "unknown_protected", "git_inspection_skipped_fast_mode")
    else:
        entry["lifecycle_state"], entry["state_reason"] = _classify(
            entry, policy, requests_readable)
    if isinstance(layout, Mapping) and layout.get("mode") == "zero_intrusion":
        apply_zero_intrusion_classification(entry, path, policy, fast_mode=(measure is not None))
    entry["target_fingerprint"] = (None if body is None else hashlib.sha256(
        f"{project_root}\x1f{entry_id}\x1f{body}".encode("utf-8")).hexdigest())
    return entry


def _runtime_health(entries, candidates, resumable_count, norm: Mapping) -> dict:
    """Aggregate real per-entry metrics; one definition shared by deep and fast scans."""
    total_bytes, total_files = (sum(e[key] for e in entries) for key in ("size_bytes", "file_count"))
    over_size = total_bytes > norm["max_runtime_mb"] * 1048576
    over_files = total_files > norm["max_runtime_files"]
    return {"total_bytes": total_bytes, "total_files": total_files,
            "reclaimable_bytes": sum(entry["size_bytes"] for entry in candidates),
            "reclaimable_count": len(candidates), "resumable_count": resumable_count,
            "exceeds_size_limit": over_size, "exceeds_file_limit": over_files,
            "bloat_warning": over_size or over_files or bool(candidates)}


def _classify_all(entries, norm: Mapping, scanned_at: float):
    """One eligibility pass per entry, then the three projections both scans consume."""
    for entry in entries:
        entry["gc_eligible"], entry["gc_reason"] = evaluate_gc_eligibility(
            entry, None, scanned_at, normalized_policy=norm)
    return ([{**entry, "resume_hint": _STATE_HINTS[entry["lifecycle_state"]]}
             for entry in entries if entry["lifecycle_state"] in _STATE_HINTS],
            [dict(entry) for entry in entries if entry["gc_eligible"]],
            [{**entry, "block_reason": entry["gc_reason"]}
             for entry in entries if not entry["gc_eligible"]])


def scan_runtime_lifecycle(project_root: Path, *, policy: Mapping | None = None,
                           now_ts: float | None = None, base_ref: str = "HEAD",
                           max_hash_files: int = _MAX_HASH_FILES) -> dict:
    root = Path(project_root).resolve()
    norm = normalize_runtime_gc_policy(policy)
    scanned_at = time.time() if now_ts is None else float(now_ts)
    request_ids, requests_readable = _request_ids(root)
    layout = resolve_managed_runtime_layout(root)
    errors = []
    entries = [_build_entry(root, path, entry_id, request_ids, norm, base_ref,
                            requests_readable, max_hash_files, layout=layout)
               for entry_id, path in iter_managed_runtime_entries(layout, errors)]
    external = discover_external_worktrees(root, base_ref=base_ref)
    if errors:
        # A complete scan that could not read every entry reports `None`, never zeros.
        return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root),
                "scanned_at": scanned_at, "policy": norm, "resumable_items": [],
                "gc_candidates": [], "protected_items": [], "entries": entries,
                "external_worktrees": external,
                "runtime_health": {**_unknown_health(entries, None, "unknown_read_error"),
                                   "fast_mode": False, "deep_scan_skipped": False}}
    resumable, candidates, protected = _classify_all(entries, norm, scanned_at)
    health = {**_runtime_health(entries, candidates, len(resumable), norm),
              "protected_count": len(protected), "fast_mode": False,
              "metrics_status": "complete"}
    return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root), "scanned_at": scanned_at,
            "policy": norm, "runtime_health": health, "resumable_items": resumable,
            "gc_candidates": candidates, "protected_items": protected, "entries": entries,
            "external_worktrees": external}


def _unknown_health(entries, bound: int | None, status: str) -> dict:
    """`None` metrics, never fabricated zeros, for a budget overrun or a read error."""
    return {"top_level_entry_count": len(entries), "file_budget": bound,
            "total_bytes": None, "total_files": None, "reclaimable_bytes": None,
            "reclaimable_count": None, "resumable_count": None, "fast_mode": True,
            "deep_scan_skipped": True, "bloat_warning": True, "metrics_status": status}


def _measure_entry(path: Path, budget: list[int], cap: int | None = None):
    """`(files, size, store, failed, capped)`; visits spend one shared-budget unit.

    With `cap`, one extra child is drawn so an over-cap directory is detectable while
    the loop over remaining top-level siblings continues (anti-starvation).
    """
    scan_path = Path(_win_long_path(path, always_prefix=True))
    files, size, pending, store = 0, 0, [scan_path], bool(_STORE_RE.search(path.name))
    visits = 0
    while pending:
        budget[0] -= 1
        if budget[0] < 0:
            return files, size, store, False, False
        visits += 1
        if cap is not None and visits > cap:
            return files, size, store, False, True
        node = pending.pop()
        try:
            is_dir = node.is_dir()
            store = store or bool(_STORE_RE.search(node.name))
            if not is_dir:
                files, size = files + 1, size + node.lstat().st_size
            elif not node.is_symlink():
                children = budget if cap is None else [cap - visits + 1]
                pending.extend(sorted(_take(node, children), key=lambda item: item.name))
        except OSError:
            return files, size, store, True, False
    return files, size, store, False, False


def _fast_scan(root: Path, norm: Mapping, budget: int):
    """Shared top budget plus a per-entry cap; returns `(entries, status, over_budget, skipped)`.

    A single over-cap directory no longer aborts the sibling walk: it is recorded as
    protected/unknown and `over_budget` keeps the aggregate metrics fail-closed.
    Protected subtrees are measured against a private ceiling so they cannot spend
    the shared fast budget or starve siblings; one over that ceiling becomes a
    minimal marker whose bytes stay `None` rather than a fabricated zero.
    """
    request_ids, readable, errors = *_request_ids(root), []
    layout = resolve_managed_runtime_layout(root)
    is_zi = layout.get("mode") == "zero_intrusion"
    entries, remaining, skipped = [], [budget], []
    entry_cap = max(1, budget // 4) if budget >= 8 else None
    over_budget = False
    for entry_id, path in iter_managed_runtime_entries(layout, errors, remaining):
        protected = (entry_id.split("/")[0] in norm["protected_subdirs"]
                     or (is_zi and is_forced_protected_zero_intrusion(entry_id, path)))
        local = [entry_cap + 1] if entry_cap is not None else [budget + 1]
        files, size, store, failed, capped = _measure_entry(
            path, local if protected else remaining, entry_cap)
        if failed:
            return entries, "unknown_read_error", over_budget, skipped
        if protected and (capped or local[0] < 0):
            entry = _build_entry(root, path, entry_id, request_ids, norm, "HEAD",
                                 readable, _MAX_HASH_FILES, measure=(0, 0), store=False, layout=layout)
            entry.update(lifecycle_state="protected_by_policy_or_hold",
                         state_reason="protected_subdir", size_bytes=None, file_count=None,
                         fast_scan_skipped=True)
            skipped.append(entry_id)
            entries.append(entry)
            continue
        if not protected and remaining[0] < 0:
            # Global budget spent: return before recording a half-measured entry.
            return entries, "unknown_budget_exceeded", over_budget, skipped
        if capped:
            # Per-entry cap only; keep walking siblings so resumables survive.
            over_budget = True
        entry = _build_entry(root, path, entry_id, request_ids, norm, "HEAD",
                             readable, _MAX_HASH_FILES, measure=(files, size), store=store, layout=layout)
        if capped:
            entry["lifecycle_state"], entry["state_reason"] = (
                ("protected_by_policy_or_hold", "protected_subdir") if protected
                else ("unknown_protected", "fast_budget_exceeded"))
        entries.append(entry)
    if remaining[0] < 0 or over_budget:
        return entries, "unknown_budget_exceeded", over_budget, skipped
    return ((entries, "unknown_read_error", over_budget, skipped) if errors
            else (entries, None, False, skipped))


def _fast_complete_health(entries, eligible, resumable, protected, skipped,
                          bound: int, norm: Mapping) -> dict:
    """Unified complete fast health; protected bloat never warns on non-protected data.

    Bloat is judged strictly on non-protected entries whether or not a protected tree
    was skipped. Skipped protected trees keep `None` totals (never fabricated zeros);
    a scan with no skipped tree publishes the real totals.
    """
    non_protected = [
        entry for entry in entries
        if entry.get("size_bytes") is not None
        and entry["entry_id"].split("/")[0] not in norm["protected_subdirs"]
        and entry.get("lifecycle_state") != "protected_by_policy_or_hold"
    ]
    non_protected_bytes = sum(entry["size_bytes"] for entry in non_protected)
    non_protected_files = sum(entry["file_count"] for entry in non_protected)
    over_size = non_protected_bytes > norm["max_runtime_mb"] * 1024 * 1024
    over_files = non_protected_files > norm["max_runtime_files"]
    if skipped:
        total_bytes, total_files = None, None
        deep_scan_skipped = True
        metrics_status = "complete_excluding_protected"
        protected_subdirs_skipped = sorted(skipped)
    else:
        total_bytes = sum(entry["size_bytes"] for entry in entries)
        total_files = sum(entry["file_count"] for entry in entries)
        deep_scan_skipped = False
        metrics_status = "complete"
        protected_subdirs_skipped = []
    return {
        "top_level_entry_count": len(entries), "file_budget": bound,
        "total_bytes": total_bytes, "total_files": total_files,
        "non_protected_bytes": non_protected_bytes,
        "non_protected_files": non_protected_files,
        "reclaimable_bytes": sum(entry["size_bytes"] for entry in eligible
                                 if entry.get("size_bytes") is not None),
        "reclaimable_count": len(eligible), "resumable_count": len(resumable),
        "protected_count": len(protected),
        "exceeds_size_limit": over_size, "exceeds_file_limit": over_files,
        "bloat_warning": over_size or over_files or bool(eligible),
        "fast_mode": True, "deep_scan_skipped": deep_scan_skipped,
        "metrics_status": metrics_status,
        "protected_subdirs_skipped": protected_subdirs_skipped,
    }


def summarize_runtime_lifecycle(project_root: Path, *, policy: Mapping | None = None,
                                max_resumable_preview: int = 10, fast_mode: bool = True,
                                fast_file_budget: int = _FAST_FILE_BUDGET) -> dict:
    """Bounded summary; fast mode really scans up to `fast_file_budget` visited nodes.

    `metrics_status` is ``complete`` with real totals, or ``unknown_budget_exceeded`` /
    ``unknown_read_error`` with ``None`` metrics and ``bloat_warning`` set; never zeros.
    """
    root, now = Path(project_root).resolve(), time.time()
    limit = max(0, int(max_resumable_preview))
    if fast_mode:
        norm, bound = normalize_runtime_gc_policy(policy), max(1, int(fast_file_budget))
        entries, status, over_budget, skipped = _fast_scan(root, norm, bound)
        resumable, truncated = [], False
        if status:
            health = _unknown_health(entries, bound, status)
            if over_budget:
                resumable, _, _ = _classify_all(entries, norm, now)
                truncated = True
        else:
            resumable, eligible, protected = _classify_all(entries, norm, now)
            health = _fast_complete_health(
                entries, eligible, resumable, protected, skipped, bound, norm)
            truncated = len(resumable) > limit
        items = resumable[:limit]
        preview = [{key: item.get(key) for key in _PREVIEW_FIELDS} for item in items]
        return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root), "scanned_at": now,
                "policy": norm, "runtime_health": health, "resumable_items": items,
                "resumable_preview": preview, "resumable_truncated": truncated}
    scan = scan_runtime_lifecycle(root, policy=policy)
    items, limit = scan["resumable_items"], max(0, int(max_resumable_preview))
    preview = [{key: item.get(key) for key in _PREVIEW_FIELDS} for item in items[:limit]]
    return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": scan["project_root"],
            "scanned_at": scan["scanned_at"], "runtime_health": scan["runtime_health"],
            "resumable_preview": preview, "resumable_truncated": len(items) > limit}


install_facade_bridge(__name__, (_runtime_lifecycle_scan_helpers, _runtime_lifecycle_scan_collectors))
