"""Extracted submodule ``trace_semantic_indexer`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.paths import reject_reparse_chain
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_lane_constants import (
    _SEMANTIC_CATALOG_CACHE,
    _SEMANTIC_CATALOG_CACHE_ORDER,
    _SEMANTIC_CATALOG_MAX_ENTRIES,
)
from synodx.telemetry.trace.trace_semantic_titles import _semantic_conflicted_dirs
from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _extract_markdown_heading_from_head,
    _parse_plan_markdown_titles,
    _read_catalog_json,
    _record_fingerprint,
    _resolve_dual_base_relpath,
    _safe_read_catalog_bytes,
)
from synodx.telemetry.trace.trace_task_primitives import _parse_implement_jsonl_titles
from synodx.telemetry.trace.trace_git_ancestry import _manifest_commit_dispatch_id
from synodx.telemetry.trace.trace_manifest_scanner import (
    _semantic_plan_candidates,
    _semantic_result_slice_ids,
)


def _index_request_manifest_dispatches(req_dir: Path, project_root: Path,
                                       manifest: Mapping, budget: dict,
                                       target_dispatch_ids) -> dict:
    """Read real dispatch-governance-manifest/1 commits; bad entries abstain."""
    titles: dict = {}
    commits = manifest.get("commits")
    if not isinstance(commits, list):
        return titles
    targets = set(target_dispatch_ids or ())
    entries: list[tuple[str, object]] = []
    for commit in commits:
        if not isinstance(commit, Mapping):
            continue
        if budget["exhausted"]:
            break
        dispatch_id = _manifest_commit_dispatch_id(
            req_dir, project_root, commit, budget)
        if not dispatch_id:
            continue
        entries.append((dispatch_id, commit.get("task_file")))
    entries.sort(key=lambda item: (0 if item[0] in targets else 1, item[0]))
    for dispatch_id, task_rel in entries:
        if dispatch_id in titles:
            continue
        if budget["exhausted"]:
            break
        task_path = _resolve_dual_base_relpath(
            req_dir, project_root, task_rel, budget=budget)
        if task_path is None:
            continue
        got = _safe_read_catalog_bytes(
            task_path, project_root, budget,
            max_bytes=budget["max_task_head_bytes"])
        if got is None:
            continue
        title = _extract_markdown_heading_from_head(
            got[0], truncated=got[1], max_len=120)
        if title:
            titles[dispatch_id] = title
    return titles


def _semantic_fingerprint_current(entries: tuple) -> tuple:
    """Re-stat recorded files/dirs so any external change invalidates cache."""
    current = []
    for realpath, mtime_ns, size in entries:
        try:
            st = os.stat(realpath)
            current.append((realpath, st.st_mtime_ns, st.st_size))
        except OSError:
            current.append((realpath, None, None))
    return tuple(current)


def _semantic_cache_put(key: tuple, value: tuple) -> None:
    if key in _SEMANTIC_CATALOG_CACHE:
        _SEMANTIC_CATALOG_CACHE_ORDER.remove(key)
    elif len(_SEMANTIC_CATALOG_CACHE_ORDER) >= _SEMANTIC_CATALOG_MAX_ENTRIES:
        _SEMANTIC_CATALOG_CACHE.pop(
            _SEMANTIC_CATALOG_CACHE_ORDER.pop(0), None)
    _SEMANTIC_CATALOG_CACHE[key] = value
    _SEMANTIC_CATALOG_CACHE_ORDER.append(key)


def _link_plan_id_to_sha(catalog: dict, plan_id: str, sha: str) -> None:
    catalog["plan_id_shas"].setdefault(plan_id, set()).add(sha)
    info = catalog["plan_sha_index"].get(sha)
    if isinstance(info, dict):
        info.setdefault("plan_ids", set()).add(plan_id)


def _semantic_index_plan_file(path: Path, project_root: Path, budget: dict,
                              catalog: dict, dir_slice_ids) -> None:
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_plan_bytes"])
    if got is None:
        return
    raw, truncated = got
    if truncated:
        budget["truncated"] = True
        return
    info = _parse_plan_markdown_titles(raw)
    sha = info["sha256"]
    try:
        real = str(path.resolve())
    except (OSError, ValueError, RuntimeError):
        real = str(path)
    entry = catalog["plan_sha_index"].get(sha)
    if not isinstance(entry, dict):
        entry = {
            "sha256": sha,
            "slice_title": info["slice_title"],
            "slice_ids": set(info.get("slice_ids") or ()),
            "wp_titles": dict(info["wp_titles"]),
            "plan_ids": set(),
            "files": set(),
        }
        catalog["plan_sha_index"][sha] = entry
    entry.setdefault("files", set()).add(real)
    for pid, shas in catalog["plan_id_shas"].items():
        if sha in shas:
            entry.setdefault("plan_ids", set()).add(pid)
    all_slices = {
        key for key in (
            set(dir_slice_ids) | set(info.get("slice_ids") or ()))
        if key
    }
    slice_title = info["slice_title"]
    if slice_title:
        for key in all_slices:
            catalog["slice_title_index"].setdefault(key, set()).add(slice_title)
    for wp_id, title in info["wp_titles"].items():
        catalog["wp_title_index"].setdefault(wp_id, set()).add(title)
        for key in all_slices:
            catalog["pair_wp_title_index"].setdefault(
                (key, wp_id), set()).add(title)


def _semantic_anchor_pids(catalog: dict, dir_name: str, dir_plan_ids: set,
                          explicit_pid: str | None, sha: str | None,
                          fallback_pid: str | None) -> set:
    pids: set = set()
    if explicit_pid:
        pids.add(explicit_pid)
    if sha:
        for pid, shas in catalog["plan_id_shas"].items():
            if sha in shas:
                pids.add(pid)
    if not pids:
        if fallback_pid:
            pids.add(fallback_pid)
        elif len(dir_plan_ids) == 1:
            pids |= dir_plan_ids
        else:
            pids.add(dir_name)
    return pids


def _semantic_read_core_metadata(req_dir: Path, project_root: Path,
                                 budget: dict, catalog: dict):
    ledger = _read_catalog_json(
        req_dir / "plan-review-ledger.json", project_root, budget)
    dir_plan_ids: set = set()
    if isinstance(ledger, Mapping) and isinstance(ledger.get("plans"), Mapping):
        for plan_key, item in ledger["plans"].items():
            if not isinstance(item, Mapping):
                continue
            pid = _text(item.get("plan_id")) or _text(plan_key)
            if not pid:
                continue
            dir_plan_ids.add(pid)
            anchor = item.get("anchor")
            sha = anchor.get("plan_sha256") if isinstance(anchor, Mapping) else None
            if isinstance(sha, str) and sha.strip():
                _link_plan_id_to_sha(catalog, pid, sha.strip())
    receipt = _read_catalog_json(
        req_dir / "plan-approval-receipt.json", project_root, budget)
    receipt_pid = receipt_sha = None
    if (isinstance(receipt, Mapping)
            and receipt.get("status") == "approved"):
        receipt_pid = _text(receipt.get("plan_id"))
        receipt_sha = _text(receipt.get("plan_sha256"))
    manifest = _read_catalog_json(
        req_dir / "dispatch-manifest.json", project_root, budget)
    manifest = manifest if isinstance(manifest, Mapping) else None
    manifest_pid = manifest_sha = None
    if manifest is not None:
        manifest_pid = _text(manifest.get("plan_id"))
        manifest_sha = _text(manifest.get("plan_sha256"))
    pids_receipt = _semantic_anchor_pids(
        catalog, req_dir.name, dir_plan_ids, receipt_pid, receipt_sha,
        manifest_pid)
    pids_manifest = _semantic_anchor_pids(
        catalog, req_dir.name, dir_plan_ids, manifest_pid, manifest_sha,
        receipt_pid)
    if receipt_sha and manifest_sha and receipt_sha != manifest_sha:
        pids_both = pids_receipt | pids_manifest
        pids_receipt = pids_manifest = pids_both
    for pid in pids_receipt:
        if receipt_sha:
            catalog["approved_shas"].setdefault(pid, set()).add(receipt_sha)
    for pid in pids_manifest:
        if manifest_sha:
            catalog["approved_shas"].setdefault(pid, set()).add(manifest_sha)
    dir_anchors = catalog.setdefault("dir_anchor_shas", {})
    for sha in (receipt_sha, manifest_sha):
        if sha:
            dir_anchors.setdefault(req_dir.name, set()).add(sha)
    if manifest_sha:
        catalog["manifest_anchors"].append((req_dir.name, manifest_sha))
    return manifest


def _semantic_scan_request_dir(req_dir: Path, project_root: Path,
                               budget: dict, catalog: dict,
                               targets: dict) -> None:
    manifest = _semantic_read_core_metadata(
        req_dir, project_root, budget, catalog)
    dir_slice_ids: set = set()
    if isinstance(manifest, Mapping):
        slice_id = _text(manifest.get("slice_id"))
        if slice_id:
            dir_slice_ids.add(slice_id)
    if not dir_slice_ids:
        dir_slice_ids |= _semantic_result_slice_ids(
            req_dir, project_root, budget)
    candidates = _semantic_plan_candidates(
        req_dir, project_root, manifest, targets, budget)
    seen: set[str] = set()
    for path in candidates:
        if budget["exhausted"]:
            break
        try:
            reject_reparse_chain(path)
            real = str(path.resolve())
        except (OSError, ValueError, RuntimeError):
            continue
        if real in seen:
            continue
        seen.add(real)
        _semantic_index_plan_file(
            path, project_root, budget, catalog, dir_slice_ids)
    _record_fingerprint(req_dir / "result.md", project_root, budget)
    if isinstance(manifest, Mapping) and not budget["exhausted"]:
        titles = _index_request_manifest_dispatches(
            req_dir, project_root, manifest, budget,
            targets.get("dispatch_ids") or ())
        for dispatch_id, title in titles.items():
            catalog["dispatch_titles"].setdefault(dispatch_id, title)
    _semantic_index_implement_jsonl(req_dir, project_root, budget, catalog, dir_slice_ids)


def _semantic_index_implement_jsonl(
    req_dir: Path,
    project_root: Path,
    budget: dict,
    catalog: dict,
    dir_slice_ids: set,
) -> None:
    """Index optional WP title/summary from Trellis implement.jsonl files."""
    if budget.get("exhausted"):
        return
    paths = [req_dir / "implement.jsonl"]
    for sid in sorted(dir_slice_ids):
        if sid:
            paths.append(project_root / ".trellis" / "tasks" / sid / "implement.jsonl")
    paths.append(project_root / ".trellis" / "tasks" / req_dir.name / "implement.jsonl")
    seen: set[str] = set()
    for path in paths:
        if budget.get("exhausted"):
            break
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        got = _safe_read_catalog_bytes(
            path, project_root, budget, max_bytes=budget["max_plan_bytes"],
        )
        if got is None or got[1]:
            continue
        for wp_id, entry in _parse_implement_jsonl_titles(got[0]).items():
            title = entry.get("title") or entry.get("summary")
            if not title:
                continue
            catalog["wp_title_index"].setdefault(wp_id, set()).add(title)
            for sid in dir_slice_ids:
                if sid:
                    catalog["pair_wp_title_index"].setdefault(
                        (sid, wp_id), set()).add(title)


def _semantic_slice_approved_shas(catalog: Mapping) -> dict:
    """Map a slice_id to its sole approved sha, abstaining on ambiguity."""
    plan_index = catalog.get("plan_sha_index") or {}
    conflicted = _semantic_conflicted_dirs(catalog)
    by_slice: dict = {}
    for dir_name, shas in (catalog.get("dir_anchor_shas") or {}).items():
        # A directory with two anchor digests is a conflict regardless of how
        # many frozen files survived the byte budget: never promote a lone
        # loaded sha to the unique approved version.
        if dir_name in conflicted:
            continue
        for sha in shas or ():
            info = plan_index.get(sha)
            if not isinstance(info, Mapping):
                continue
            files = info.get("files")
            if isinstance(files, (set, list, tuple)) and len(files) != 1:
                continue
            for slice_id in info.get("slice_ids") or ():
                if slice_id:
                    by_slice.setdefault(slice_id, set()).add(sha)
    return {
        slice_id: next(iter(shas))
        for slice_id, shas in by_slice.items() if len(shas) == 1
    }
