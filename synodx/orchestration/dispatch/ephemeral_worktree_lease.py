"""Layer 4: Cross-process OS lifecycle lease and post-overlay baseline manifest for ephemeral worktrees."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.runtime.io_primitives import (
    atomic_write_json,
    canonical_digest,
    probe_host_pid_identity,
    release_nonblocking_lease,
    try_acquire_nonblocking_lease,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_task_resources import (
    register_task_resource,
    transition_task_resource,
)

EPHEMERAL_SANDBOXES_DIRNAME = "ephemeral-sandboxes"
EPHEMERAL_MANIFEST_SCHEMA = "ephemeral-worktree-manifest/1"
EPHEMERAL_WORKTREE_PREFIX = "synodx-ephemeral-wt-"
WAVE_WORKTREE_PREFIX = "synodx-wave-wt-"
MANAGED_EPHEMERAL_WORKTREE_PREFIXES = (EPHEMERAL_WORKTREE_PREFIX, WAVE_WORKTREE_PREFIX)


def normalize_worktree_key(path: Path | str) -> str:
    """Canonical normcased resolved path key for cross-ledger worktree matching."""
    return os.path.normcase(os.fspath(Path(path).resolve(strict=False)))


def resolve_ephemeral_sandboxes_dir(project_root: Path | str) -> Path:
    rt_dir = resolve_project_runtime_dir(Path(project_root))
    reject_reparse_chain(rt_dir)
    target = rt_dir / EPHEMERAL_SANDBOXES_DIRNAME
    reject_reparse_chain(target)
    return target


def read_ephemeral_sandbox_manifest(manifest_path: Path) -> dict | None:
    try:
        reject_reparse_chain(manifest_path)
        if not manifest_path.is_file():
            return None
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != EPHEMERAL_MANIFEST_SCHEMA:
        return None
    if not isinstance(raw.get("baseline_digests"), dict) or not isinstance(raw.get("baseline_specials"), dict):
        return None
    return raw


def _write_ephemeral_recovery_bundle(
    sandboxes_dir: Path,
    sandbox_id: str,
    worktree_top: Path,
    repo_write_set: Sequence[str],
    baseline_digests: Mapping[str, str],
    baseline_specials: Mapping[str, str],
    snapshot_fn: Callable,
    failure_code: str,
) -> dict | None:
    after_digests, after_specials = snapshot_fn(worktree_top, repo_write_set)
    if after_digests == dict(baseline_digests) and after_specials == dict(baseline_specials):
        return None
    changed_files: dict[str, dict] = {}
    for rp in sorted(after_digests):
        if baseline_digests.get(rp) == after_digests[rp]:
            continue
        fpath = Path(worktree_top) / rp
        if fpath.is_file() and not fpath.is_symlink():
            raw = fpath.read_bytes()
            changed_files[rp] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mode": fpath.stat().st_mode & 0o777,
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
    bundle = {
        "schema": "ephemeral-worktree-recovery/1",
        "sandbox_id": sandbox_id,
        "failure_code": failure_code,
        "repo_write_set": list(repo_write_set),
        "changed_files": changed_files,
        "deleted_repo_paths": sorted(rp for rp in baseline_digests if rp not in after_digests),
        "special_deltas": {
            k: after_specials.get(k) for k in sorted(set(baseline_specials) | set(after_specials))
            if baseline_specials.get(k) != after_specials.get(k)
        },
        "recorded_at": int(time.time()),
    }
    expected_sha = canonical_digest(bundle)
    rec_path = sandboxes_dir / f"recovery-{sandbox_id}.json"
    atomic_write_json(rec_path, bundle, prefix=f".rec-{sandbox_id}-", sort_keys=True)
    loaded = json.loads(rec_path.read_text(encoding="utf-8-sig"))
    if canonical_digest(loaded) != expected_sha:
        raise OSError("ephemeral_recovery_readback_mismatch")
    return {"recovery_bundle_path": os.fspath(rec_path), "recovery_bundle_sha256": expected_sha}


def _attempt_recovery_persistence(
    sandboxes_dir: Path,
    sandbox_id: str,
    state: dict,
    worktree_top: Path,
    sb_proj: Path,
    repo_write_set: Sequence[str],
    baseline_digests: Mapping[str, str],
    baseline_specials: Mapping[str, str],
    snapshot_fn: Callable,
    failure_code: str,
) -> dict:
    if state.get("recovery_status") == "saved" and isinstance(state.get("recovery"), dict):
        return dict(state["recovery"])
    try:
        after_digests, after_specials = snapshot_fn(worktree_top, repo_write_set)
    except Exception as scan_err:
        if failure_code == "ephemeral_worktree_scan_failed":
            return {}
        state["preserve_worktree"] = True
        state["recovery_status"] = "failed"
        return {
            "recovery_persist_failed": True,
            "recovery_persist_error": f"{type(scan_err).__name__}:{scan_err}",
            "preserved_sandbox_path": os.fspath(sb_proj),
        }
    if after_digests == dict(baseline_digests) and after_specials == dict(baseline_specials):
        state["recovery_status"] = "no_delta"
        state["preserve_worktree"] = False
        return {}
    try:
        info = _write_ephemeral_recovery_bundle(
            sandboxes_dir, sandbox_id, worktree_top, repo_write_set,
            baseline_digests, baseline_specials, lambda _w, _r: (after_digests, after_specials),
            failure_code,
        )
    except Exception as persist_err:
        state["preserve_worktree"] = True
        state["recovery_status"] = "failed"
        return {
            "recovery_persist_failed": True,
            "recovery_persist_error": f"{type(persist_err).__name__}:{persist_err}",
            "preserved_sandbox_path": os.fspath(sb_proj),
        }
    if info is not None:
        state["recovery"] = info
        state["recovery_status"] = "saved"
        state["preserve_worktree"] = False
        return dict(info)
    return {}


def _rmtree_onerror(func, path, _exc_info):
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700 if Path(path).is_dir() else 0o600)
    func(path)


def _make_writable_tree(target: Path) -> None:
    if not target.exists():
        return
    for dirpath, dirnames, filenames in os.walk(target):
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            if entry.is_symlink():
                continue
            with contextlib.suppress(OSError):
                os.chmod(entry, 0o700 if entry.is_dir() else 0o600)
    with contextlib.suppress(OSError):
        os.chmod(target, 0o700 if target.is_dir() else 0o600)


def _rmtree_with_retry(target: Path) -> tuple[bool, str | None]:
    target = Path(target)
    if not target.exists():
        return True, None
    delays = (0.05, 0.1)
    last_error = None
    for attempt in range(3):
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, onerror=_rmtree_onerror)
            else:
                target.unlink()
            if not target.exists():
                return True, None
        except OSError as err:
            last_error = f"{type(err).__name__}:{err}"
        _make_writable_tree(target)
        if attempt < len(delays):
            time.sleep(delays[attempt])
    if not target.exists():
        return True, None
    return False, last_error or "rmtree_failed"


def finalize_ephemeral_sandbox(
    repo_top: Path, tmp_dir: Path, worktree_top: Path, *,
    added: bool, harvested: bool, lease_ctl: Mapping, teardown_args: tuple,
) -> dict:
    """Clean up temporary sandbox unless unharvested edits could not be archived to recovery."""
    if added and not harvested and lease_ctl["recovery_status"]() not in ("saved", "no_delta", "failed"):
        lease_ctl["persist_recovery"](*teardown_args, "unharvested_context_exit")
    if lease_ctl["should_preserve"]():
        wt_gone, tmp_gone = not worktree_top.exists(), not tmp_dir.exists()
        return {
            "removed": wt_gone and tmp_gone, "worktree_removed": wt_gone,
            "temp_dir_removed": tmp_gone, "cleanup_ok": wt_gone and tmp_gone,
            "cleanup_error": None if wt_gone and tmp_gone else "worktree_preserved",
        }
    wt_remove_rc = 0
    if added:
        first = subprocess.run(
            ["git", "-C", str(repo_top), "worktree", "remove", "--force", str(worktree_top)],
            capture_output=True, check=False,
        )
        wt_remove_rc = first.returncode
        if first.returncode != 0 and worktree_top.exists():
            second = subprocess.run(
                ["git", "-C", str(repo_top), "worktree", "remove", "--force", str(worktree_top)],
                capture_output=True, check=False,
            )
            wt_remove_rc = second.returncode
    tmp_removed, cleanup_error = _rmtree_with_retry(tmp_dir)
    if added:
        subprocess.run(["git", "-C", str(repo_top), "worktree", "prune"], capture_output=True, check=False)
    wt_gone, tmp_gone = not worktree_top.exists(), not tmp_dir.exists()
    if cleanup_error is None and not wt_gone:
        cleanup_error = f"worktree_remove_failed:rc={wt_remove_rc}" if wt_remove_rc else "worktree_remove_failed"
    return {
        "removed": wt_gone and tmp_gone, "worktree_removed": wt_gone,
        "temp_dir_removed": tmp_gone,
        "cleanup_ok": tmp_removed and cleanup_error is None and wt_gone and tmp_gone,
        "cleanup_error": cleanup_error,
    }


@contextlib.contextmanager
def open_sandbox_lifecycle_lease(
    project_root: Path | str, *, task_id: str | None = None,
    resource_kind: str = "ephemeral_worktree",
):
    """Hold an OS-level lease across ``add -> overlay -> execute -> harvest -> remove``."""
    sandboxes_dir = resolve_ephemeral_sandboxes_dir(project_root)
    sandbox_id = f"ewt-{uuid.uuid4().hex[:12]}"
    lease_path = sandboxes_dir / f"{sandbox_id}.lease"
    manifest_path = sandboxes_dir / f"{sandbox_id}.json"
    handle = try_acquire_nonblocking_lease(lease_path)
    if handle is None:
        raise OSError("ephemeral_sandbox_lease_contention")
    state: dict[str, object] = {
        "manifest": None, "worktree_top": None,
        "preserve_worktree": False, "recovery_status": None,
    }

    def _record_baseline(
        worktree_top: Path, repo_write_set: Sequence[str],
        baseline_digests: Mapping[str, str], baseline_specials: Mapping[str, str],
    ) -> dict:
        wt_resolved = Path(worktree_top).resolve(strict=False)
        _, ct_ns = probe_host_pid_identity(os.getpid())
        doc = {
            "schema": EPHEMERAL_MANIFEST_SCHEMA, "sandbox_id": sandbox_id,
            "worktree_path": os.fspath(wt_resolved),
            "norm_worktree_path": normalize_worktree_key(wt_resolved),
            "owner_pid": os.getpid(), "create_time_ns": ct_ns,
            "repo_write_set": list(repo_write_set),
            "baseline_digests": dict(baseline_digests),
            "baseline_specials": dict(baseline_specials),
            "harvest_completed": False, "created_at": int(time.time()),
        }
        atomic_write_json(manifest_path, doc, prefix=f".{sandbox_id}-", sort_keys=True)
        state["manifest"], state["worktree_top"] = doc, wt_resolved
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            register_task_resource(
                project_root, task_id, resource_id=sandbox_id, kind=resource_kind,
                path=wt_resolved, parent_dir=wt_resolved.parent,
                lease_path=lease_path, manifest_path=manifest_path,
                owner_pid=os.getpid(), create_time_ns=ct_ns,
            )
        return doc

    def _mark_harvested() -> None:
        doc = state.get("manifest")
        if isinstance(doc, dict):
            updated = {**doc, "harvest_completed": True, "harvested_at": int(time.time())}
            atomic_write_json(manifest_path, updated, prefix=f".{sandbox_id}-", sort_keys=True)
            state["manifest"] = updated
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            transition_task_resource(project_root, task_id, sandbox_id, "harvested")

    def _mark_quarantined(reason: str) -> None:
        state["quarantined"] = True
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            transition_task_resource(
                project_root, task_id, sandbox_id, "quarantined", reason=reason,
            )

    def _persist_recovery(*args) -> dict:
        info = _attempt_recovery_persistence(sandboxes_dir, sandbox_id, state, *args)
        if state.get("preserve_worktree") is True:
            _mark_quarantined("recovery_persist_failed")
        return info

    try:
        yield {
            "sandbox_id": sandbox_id, "lease_path": lease_path, "manifest_path": manifest_path,
            "record_baseline": _record_baseline, "mark_harvested": _mark_harvested,
            "mark_quarantined": _mark_quarantined,
            "persist_recovery": _persist_recovery,
            "should_preserve": lambda: bool(state.get("preserve_worktree")),
            "recovery_status": lambda: state.get("recovery_status"),
        }
    finally:
        wt = state.get("worktree_top")
        removed = wt is None or not Path(wt).exists()
        if removed:
            with contextlib.suppress(OSError):
                manifest_path.unlink()
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                transition_task_resource(
                    project_root, task_id, sandbox_id, "reclaimed", cleanup_ok=True,
                )
        release_nonblocking_lease(handle, lease_path, unlink=removed)
