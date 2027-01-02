"""Layer 5: Fail-closed reclaim of task resources, external worktrees and post-closeout cleanup."""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.dispatch.ephemeral_worktree import _snapshot_tree_state
from synodx.orchestration.dispatch.ephemeral_worktree_lease import _rmtree_with_retry, read_ephemeral_sandbox_manifest
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.io_primitives import (
    is_attempt_record_in_flight, probe_host_pid_identity,
    release_nonblocking_lease, try_acquire_nonblocking_lease)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_task_resources import (
    list_task_resource_tables, load_task_resource_table, transition_task_resource)
from synodx.telemetry.gc.runtime_root_layout import prune_orphan_ephemeral_worktrees

_EXTERNAL_RECLAIM_SCHEMA = "external-worktree-reclaim/1"
_POST_CLOSEOUT_CLEANUP_SCHEMA = "post-closeout-runtime-cleanup/1"
_TASK_RESOURCE_RECLAIM_SCHEMA = "task-resource-reclaim/1"
_BASE_PROTECTED_BRANCHES = frozenset({"main", "master"})

def _run_git(cwd: Path, *args: str, timeout_key: str = "GIT_WORKTREE"):
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
            timeout=runtime_timeout(timeout_key),
        )
    except (OSError, subprocess.SubprocessError):
        return None

def _short_branch(raw) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    name = raw.strip()
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/"):]
    return name or None

def _protected_branches(root: Path) -> frozenset[str]:
    names = set(_BASE_PROTECTED_BRANCHES)
    current = _run_git(root, "symbolic-ref", "--short", "-q", "HEAD")
    if current is not None and current.returncode == 0 and current.stdout.strip():
        names.add(current.stdout.strip().lower())
    return frozenset(names)

def _recheck_reclaimable(
    root: Path, wt_path: Path, base_ref: str, branch: str | None,
    protected_branches: frozenset[str],
) -> tuple[bool, str | None]:
    """Four-fold live recheck: linked dir, clean status, merged head, unprotected branch."""
    try:
        if not wt_path.is_dir() or wt_path.resolve() == root:
            return False, "not_linked_existing_worktree"
    except OSError:
        return False, "worktree_path_unresolvable"
    status = _run_git(wt_path, "--no-optional-locks", "status", "--porcelain")
    if status is None or status.returncode != 0:
        return False, "git_status_failed"
    if status.stdout.strip():
        return False, "dirty_worktree"
    head = _run_git(wt_path, "rev-parse", "HEAD")
    if head is None or head.returncode != 0 or not head.stdout.strip():
        return False, "worktree_head_unresolved"
    ancestor = _run_git(root, "merge-base", "--is-ancestor", head.stdout.strip(), base_ref)
    if ancestor is None or ancestor.returncode != 0:
        return False, "not_merged_into_base"
    if branch and branch.lower() in protected_branches:
        return False, "protected_branch"
    return True, None

def prune_reclaimable_external_worktrees(
    project_root: Path | str, *, base_ref: str = "HEAD", apply: bool = False,
    delete_merged_branches: bool = False, pid_probe_fn=None,
) -> dict:
    """Dry-run or guarded removal of clean, merged, non-ephemeral external worktrees."""
    from synodx.telemetry.gc.runtime_lifecycle_scan_collectors import discover_external_worktrees
    root = Path(project_root).resolve()
    rows = discover_external_worktrees(root, base_ref=base_ref, pid_probe_fn=pid_probe_fn)
    candidates, skipped = [], []
    for row in rows:
        path = str(row.get("path"))
        if row.get("is_ephemeral_sandbox") is True:
            skipped.append({"path": path, "reason": "ephemeral_sandbox"})
            continue
        if row.get("lifecycle_state") != "reclaimable_clean_worktree":
            reason = row.get("state_reason") or row.get("lifecycle_state") or "not_reclaimable"
            skipped.append({"path": path, "reason": str(reason)})
            continue
        candidates.append(row)
    result = {
        "schema": _EXTERNAL_RECLAIM_SCHEMA, "project_root": str(root), "base_ref": base_ref,
        "dry_run": not apply, "candidates": [str(row["path"]) for row in candidates],
        "skipped": skipped, "removed": [], "deleted_branches": [],
    }
    if not apply:
        return result
    protected = _protected_branches(root)
    for row in candidates:
        wt_path = Path(str(row["path"]))
        branch = _short_branch(row.get("branch"))
        ok, reason = _recheck_reclaimable(root, wt_path, base_ref, branch, protected)
        if not ok:
            skipped.append({"path": str(wt_path), "reason": reason or "recheck_failed"})
            continue
        removed = _run_git(root, "worktree", "remove", str(wt_path), timeout_key="GIT_MUTATE")
        if removed is None or removed.returncode != 0:
            skipped.append({"path": str(wt_path), "reason": "worktree_remove_failed"})
            continue
        _run_git(root, "worktree", "prune")
        result["removed"].append(str(wt_path))
        if delete_merged_branches and branch:
            deleted = _run_git(root, "branch", "-d", branch, timeout_key="GIT_MUTATE")
            if deleted is not None and deleted.returncode == 0:
                result["deleted_branches"].append(branch)
            else:
                skipped.append({
                    "path": str(wt_path), "reason": "branch_delete_failed", "branch": branch,
                })
    return result

def _lease_lock_busy(lease_path: object) -> bool:
    if not isinstance(lease_path, str) or not lease_path.strip() or not Path(lease_path).exists():
        return False
    try:
        handle = try_acquire_nonblocking_lease(lease_path)
    except OSError:
        return True
    if handle is None:
        return True
    release_nonblocking_lease(handle, Path(lease_path), unlink=False)
    return False

def _owner_alive(entry: Mapping, pid_probe_fn) -> bool:
    pid = entry.get("owner_pid")
    if type(pid) is not int or pid <= 0:
        return False
    return is_attempt_record_in_flight(
        {"owner_pid": pid, "create_time_ns": entry.get("create_time_ns")},
        probe_fn=pid_probe_fn)[0]

def _temp_owner_state(entry: Mapping, pid_probe_fn) -> str:
    pid = entry.get("owner_pid")
    if type(pid) is not int or pid <= 0:
        return "missing"
    liveness, live_ct = (pid_probe_fn or probe_host_pid_identity)(pid)
    if liveness == "dead":
        return "dead"
    if liveness != "alive":
        return "alive"
    ct = entry.get("create_time_ns")
    if type(ct) is int and ct > 0 and type(live_ct) is int and live_ct > 0 and ct != live_ct:
        return "dead"
    return "alive"

def _temp_path_allowed(root: Path, wt_path: Path) -> bool:
    try:
        child, root_r = wt_path.resolve(strict=False), root.resolve(strict=False)
        rt_r = resolve_project_runtime_dir(root).resolve(strict=False)
        tmp_r = Path(tempfile.gettempdir()).resolve(strict=False)
    except OSError:
        return False
    if child != rt_r and child.is_relative_to(rt_r):
        return True
    if child == root_r or child.is_relative_to(root_r) or root_r.is_relative_to(child):
        return False
    return child != tmp_r and child.is_relative_to(tmp_r)

def _safe_rmtree_parent(parent_dir: object, root: Path, wt_path: Path) -> None:
    if not isinstance(parent_dir, str) or not parent_dir.strip():
        return
    try:
        parent = Path(parent_dir).resolve(strict=False)
        root_r, wt_r = root.resolve(strict=False), wt_path.resolve(strict=False)
    except OSError:
        return
    if not _temp_path_allowed(root, parent) or wt_r.parent != parent:
        return
    if parent in {wt_r, root_r} or parent in root_r.parents or root_r in parent.parents:
        return
    _rmtree_with_retry(parent)

def _ephemeral_protection(entry: Mapping, wt_path: Path, pid_probe_fn, *, skip_lease_check: bool = False) -> str | None:
    if entry.get("state") == "quarantined":
        return "quarantined"
    if not skip_lease_check and _lease_lock_busy(entry.get("lease_path")):
        return "lease_active"
    if _owner_alive(entry, pid_probe_fn):
        return "owner_pid_alive"
    if not wt_path.exists():
        return None
    manifest_raw = entry.get("manifest_path")
    if not isinstance(manifest_raw, str) or not manifest_raw.strip():
        return None if entry.get("state") == "harvested" else "missing_ephemeral_baseline_manifest"
    manifest = read_ephemeral_sandbox_manifest(Path(manifest_raw))
    if manifest is None:
        return "manifest_unreadable"
    if manifest.get("harvest_completed") is True:
        return None
    try:
        digests, specials = _snapshot_tree_state(wt_path, manifest.get("repo_write_set") or ())
    except Exception:
        return "ephemeral_snapshot_failed"
    if digests != manifest.get("baseline_digests") or specials != manifest.get("baseline_specials"):
        return "unharvested_edits_present"
    return None

def _reclaim_ephemeral_entry(root: Path, entry: Mapping, wt_path: Path, pid_probe_fn) -> tuple[str, str | None]:
    lease_raw = entry.get("lease_path")
    lease_path = Path(lease_raw.strip()) if isinstance(lease_raw, str) and lease_raw.strip() else None
    handle = None
    if lease_path is not None:
        if not lease_path.parent.is_dir():
            return "protected", "lease_dir_missing"
        try:
            handle = try_acquire_nonblocking_lease(lease_path)
        except OSError:
            return "protected", "lease_active"
        if handle is None:
            return "protected", "lease_active"
    try:
        recheck = _ephemeral_protection(entry, wt_path, pid_probe_fn, skip_lease_check=True)
        if recheck is not None:
            return "protected", recheck
        if wt_path.exists():
            _run_git(root, "worktree", "remove", "--force", str(wt_path), timeout_key="GIT_MUTATE")
        _run_git(root, "worktree", "prune", timeout_key="GIT_WORKTREE")
        if wt_path.exists():
            return "skipped", "worktree_remove_failed"
        _safe_rmtree_parent(entry.get("parent_dir"), root, wt_path)
        if wt_path.exists():
            return "skipped", "worktree_remove_incomplete"
        manifest_raw = entry.get("manifest_path")
        if isinstance(manifest_raw, str) and manifest_raw.strip():
            with contextlib.suppress(OSError):
                Path(manifest_raw).unlink()
        return "reclaimed", None
    finally:
        if handle is not None and lease_path is not None:
            release_nonblocking_lease(handle, lease_path, unlink=not wt_path.exists())

def _handle_linked_entry(
    root: Path, entry: Mapping, wt_path: Path, base_ref: str, apply: bool,
    delete_merged_branches: bool, protected_branches: frozenset[str],
) -> tuple[str, str | None, str | None, str | None]:
    branch = _short_branch(entry.get("branch"))
    if not wt_path.exists():
        if apply:
            _run_git(root, "worktree", "prune")
            return "reclaimed", None, branch, None
        return "candidate", None, branch, None
    ok, reason = _recheck_reclaimable(root, wt_path, base_ref, branch, protected_branches)
    if not ok:
        return "protected", reason or "recheck_failed", branch, None
    if not apply:
        return "candidate", None, branch, None
    removed = _run_git(root, "worktree", "remove", str(wt_path), timeout_key="GIT_MUTATE")
    if removed is None or removed.returncode != 0:
        return "skipped", "worktree_remove_failed", branch, None
    _run_git(root, "worktree", "prune")
    if wt_path.exists():
        return "skipped", "worktree_remove_incomplete", branch, None
    deleted_branch = None
    if delete_merged_branches and branch:
        deleted = _run_git(root, "branch", "-d", branch, timeout_key="GIT_MUTATE")
        if deleted is not None and deleted.returncode == 0:
            deleted_branch = branch
    return "reclaimed", None, branch, deleted_branch

def _reclaim_temp_entry(
    root: Path, entry: Mapping, wt_path: Path, apply: bool, pid_probe_fn,
) -> tuple[str, str | None]:
    owner = _temp_owner_state(entry, pid_probe_fn)
    if owner == "missing":
        return "protected", "owner_pid_missing"
    if owner != "dead":
        return "protected", "owner_pid_alive"
    if not _temp_path_allowed(root, wt_path):
        return "protected", "path_outside_temp_or_runtime"
    if not apply:
        return "candidate", None
    if wt_path.exists():
        ok, _error = _rmtree_with_retry(wt_path)
        if not ok or wt_path.exists():
            return "skipped", "temp_dir_remove_failed"
    return "reclaimed", None

def _process_entry(
    root: Path, task_key: str, rid: str, entry: Mapping, *, base_ref: str, apply: bool,
    delete_merged_branches: bool, protected_branches: frozenset[str], pid_probe_fn,
) -> tuple[str, str | None, str | None, str | None]:
    kind, path_raw = entry.get("kind"), entry.get("path")
    if not isinstance(path_raw, str) or not path_raw.strip():
        return "skipped", "invalid_resource_path", None, None
    wt_path = Path(path_raw)
    if kind in ("ephemeral_worktree", "wave_worktree"):
        if not apply:
            reason = _ephemeral_protection(entry, wt_path, pid_probe_fn)
            return ("protected", reason, None, None) if reason else ("candidate", None, None, None)
        outcome, reason = _reclaim_ephemeral_entry(root, entry, wt_path, pid_probe_fn)
        if outcome == "reclaimed":
            transition_task_resource(root, task_key, rid, "reclaimed", cleanup_ok=True)
        return outcome, reason, None, None
    if kind == "linked_worktree":
        outcome, reason, branch, deleted_branch = _handle_linked_entry(
            root, entry, wt_path, base_ref, apply, delete_merged_branches, protected_branches)
        if outcome == "reclaimed":
            transition_task_resource(root, task_key, rid, "reclaimed", cleanup_ok=True)
            return outcome, reason, deleted_branch, branch
        return outcome, reason, None, branch
    if kind == "temp_dir":
        outcome, reason = _reclaim_temp_entry(root, entry, wt_path, apply, pid_probe_fn)
        if outcome == "reclaimed":
            transition_task_resource(root, task_key, rid, "reclaimed", cleanup_ok=True)
        return outcome, reason, None, None
    return "skipped", "invalid_resource_kind", None, None

def reclaim_task_resources(
    project_root: Path | str, *, task_id: str | None = None, base_ref: str = "HEAD",
    apply: bool = False, delete_merged_branches: bool = False, pid_probe_fn=None,
) -> dict:
    """Reclaim every eligible resource recorded in per-task resource state tables."""
    root = Path(project_root).resolve()
    tables = ([load_task_resource_table(root, task_id)] if task_id is not None
              else list_task_resource_tables(root))
    result = {
        "schema": _TASK_RESOURCE_RECLAIM_SCHEMA, "project_root": str(root), "dry_run": not apply,
        "task_ids": [str(t.get("task_id") or "unscoped") for t in tables],
        "candidates": [], "protected": [], "reclaimed": [], "deleted_branches": [], "skipped": [],
    }
    protected_branches = _protected_branches(root)
    for table in tables:
        task_key = str(table.get("task_id") or "unscoped")
        resources = table.get("resources")
        if not isinstance(resources, Mapping):
            continue
        for rid in sorted(resources):
            entry = resources[rid]
            if not isinstance(entry, Mapping):
                continue
            row = {
                "task_id": task_key, "resource_id": str(entry.get("resource_id") or rid),
                "kind": entry.get("kind"), "path": entry.get("path"),
                "norm_path": entry.get("norm_path"),
            }
            if entry.get("state") == "reclaimed":
                result["skipped"].append({**row, "reason": "already_reclaimed"})
                continue
            outcome, reason, deleted_branch, branch = _process_entry(
                root, task_key, rid, entry, base_ref=base_ref, apply=apply,
                delete_merged_branches=delete_merged_branches,
                protected_branches=protected_branches, pid_probe_fn=pid_probe_fn,
            )
            if outcome == "reclaimed":
                result["reclaimed"].append({**row, "cleanup_ok": True})
                if deleted_branch:
                    result["deleted_branches"].append(deleted_branch)
                elif delete_merged_branches and branch:
                    result["skipped"].append({**row, "reason": "branch_delete_failed", "branch": branch})
                continue
            bucket = {"candidate": "candidates", "protected": "protected",
                      "skipped": "skipped"}[outcome]
            result[bucket].append(row if reason is None else {**row, "reason": reason})
    return result

def post_closeout_runtime_cleanup(
    project_root: Path | str, *, task_id: str | None = None, base_ref: str = "HEAD",
) -> dict:
    """Non-fatal post-closeout cleanup: ledger-driven reclaim, orphan prune, external report."""
    root = Path(project_root).resolve()
    result = {
        "schema": _POST_CLOSEOUT_CLEANUP_SCHEMA, "ok": True, "cleanup_error": None,
        "task_resource_reclaim": None, "ephemeral_prune": None,
        "reclaimable_external_worktrees": [], "cleanup_commands": []}
    try:
        result["task_resource_reclaim"] = reclaim_task_resources(
            root, task_id=task_id, base_ref=base_ref, apply=True)
        ephemeral = prune_orphan_ephemeral_worktrees(root, base_ref=base_ref, apply=True)
        result["ephemeral_prune"] = {
            "removed": list(ephemeral.get("removed") or ()), "skipped": list(ephemeral.get("skipped") or ())}
        external = prune_reclaimable_external_worktrees(root, base_ref=base_ref, apply=False)
        items = [{"path": path, "cleanup_command": f'git -C "{root}" worktree remove "{path}"'}
                 for path in (external.get("candidates") or ())]
        result["reclaimable_external_worktrees"] = items
        if items:
            result["cleanup_commands"] = [f'synodx gc prune-worktrees "{root}" --apply --delete-merged-branches']
    except (OSError, ValueError, RuntimeError) as error:
        result["ok"] = False
        result["cleanup_error"] = f"{type(error).__name__}:{error}"
    return result
