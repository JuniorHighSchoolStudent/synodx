"""Layer 4: Atomic parallel multi-WP ephemeral worktree wave integrator."""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.ephemeral_worktree import (
    _commit_locked_write_set,
    _dirty_host_paths,
    _file_sha256_or_none,
    _overlay_dirty_files,
    _resolve_git_repo_top,
    _snapshot_tree_state,
    _strip_repo_subprefix,
)
from synodx.orchestration.dispatch.ephemeral_worktree_lease import (
    finalize_ephemeral_sandbox,
    open_sandbox_lifecycle_lease,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_writeset,
    writesets_overlap,
)
from synodx.storage.ledgers.store_locked_json import locked_file

WAVE_WORKTREE_INTEGRATION_SCHEMA = "wave-worktree-integration/1"


def validate_wave_work_packages(
    work_packages: Sequence[Mapping],
    *,
    max_workers: int = 4,
) -> tuple[list[tuple[str, tuple[str, ...], Callable]], tuple[str, ...]]:
    """Validate WP specs and enforce upfront pairwise disjoint write-sets."""
    if type(max_workers) is not int or max_workers < 1:
        raise DispatchProfileError("invalid_wave_work_packages")
    if isinstance(work_packages, (str, bytes)) or not isinstance(work_packages, Sequence) or not work_packages:
        raise DispatchProfileError("invalid_wave_work_packages")
    normalized: list[tuple[str, tuple[str, ...], Callable]] = []
    seen_ids: set[str] = set()
    for item in work_packages:
        if not isinstance(item, Mapping):
            raise DispatchProfileError("invalid_wave_work_packages")
        wp_id = item.get("wp_id")
        if not isinstance(wp_id, str) or not wp_id.strip() or wp_id != wp_id.strip() or wp_id in seen_ids:
            raise DispatchProfileError("invalid_wave_work_packages")
        runner = item.get("runner")
        if not callable(runner):
            raise DispatchProfileError("invalid_wave_work_packages")
        try:
            ws = normalize_writeset(item.get("declared_write_set"))
        except ClaimConflictError as err:
            raise DispatchProfileError("invalid_wave_work_packages") from err
        if any(any(part.casefold() == ".git" for part in p.split("/")) for p in ws):
            raise DispatchProfileError("ephemeral_worktree_invalid_writeset_path")
        seen_ids.add(wp_id)
        normalized.append((wp_id, ws, runner))
    for i in range(len(normalized)):
        for j in range(i + 1, len(normalized)):
            if writesets_overlap(normalized[i][1], normalized[j][1]):
                raise DispatchProfileError("wave_writeset_overlap")
    union_ws = tuple(sorted({p for _, ws, _ in normalized for p in ws}))
    return normalized, union_ws


def _resolve_head_commit(repo_top: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_top), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, check=False,
    )
    head = proc.stdout.strip()
    if proc.returncode != 0 or not head:
        raise DispatchProfileError("ephemeral_worktree_git_unavailable")
    return head


def _extract_wp_stage(
    worktree_top: Path, sub_prefix: str, write_set: tuple[str, ...],
    baseline_digests: Mapping[str, str], baseline_specials: Mapping[str, str],
) -> dict:
    repo_ws = tuple(f"{sub_prefix}/{p}" if sub_prefix else p for p in write_set)
    ws_map = dict(zip(repo_ws, write_set))
    to_proj = lambda rp: ws_map.get(rp) or (_strip_repo_subprefix(rp, sub_prefix) if sub_prefix else rp) or f"../{rp}"
    try:
        after_digests, after_specials = _snapshot_tree_state(worktree_top, repo_ws)
    except DispatchProfileError as err:
        return {"ok": False, "code": err.code}
    unsupported = [
        rel for rel, r_rel in zip(write_set, repo_ws)
        if r_rel in after_specials or (worktree_top / r_rel).is_symlink()
        or ((worktree_top / r_rel).exists() and not (worktree_top / r_rel).is_file())
    ]
    unsupported += [
        p_rel for r_rel in sorted(set(baseline_specials) | set(after_specials))
        if baseline_specials.get(r_rel) != after_specials.get(r_rel) and (p_rel := to_proj(r_rel)) not in unsupported
    ]
    if unsupported:
        return {"ok": False, "code": "ephemeral_worktree_unsupported_object", "unsupported_paths": sorted(unsupported)}
    changed_repo = sorted(rp for rp, sha in after_digests.items() if baseline_digests.get(rp) != sha)
    deleted_repo = sorted(rp for rp in baseline_digests if rp not in after_digests)
    if any((worktree_top / rp).exists() or (worktree_top / rp).is_symlink() for rp in deleted_repo):
        return {"ok": False, "code": "ephemeral_worktree_scan_failed"}
    outside = [to_proj(rp) for rp in sorted(set(changed_repo) | set(deleted_repo)) if rp not in ws_map]
    if outside:
        return {"ok": False, "code": "ephemeral_worktree_writeset_violation", "outside_paths": outside}
    changed_or_added = [ws_map[rp] for rp in changed_repo]
    deleted = [ws_map[rp] for rp in deleted_repo]
    staged_new = {
        ws_map[rp]: ((worktree_top / rp).read_bytes(), (worktree_top / rp).stat().st_mode & 0o777)
        for rp in changed_repo
    }
    return {"ok": True, "code": "ok", "changed_or_added": changed_or_added, "deleted": deleted, "staged_new": staged_new}


def _run_wp_in_sandbox(
    rec: dict, repo_top: Path, sub_prefix: str,
    dirty_repo_paths: Sequence[str], git_wt_lock: threading.Lock,
) -> dict:
    wp_id, write_set, runner = rec["wp_id"], rec["write_set"], rec["runner"]
    repo_ws = rec["repo_ws"]
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"synodx-wave-wt-{wp_id}-"))
    worktree_top = tmp_dir / "worktree"
    rec["tmp_dir"], rec["worktree_top"], rec["sb_proj"] = tmp_dir, worktree_top, worktree_top
    try:
        with git_wt_lock:
            proc = subprocess.run(
                ["git", "-C", str(repo_top), "worktree", "add", "--detach", str(worktree_top), "HEAD"],
                capture_output=True, text=True, check=False,
            )
            if proc.returncode != 0:
                return {"wp_id": wp_id, "ok": False, "code": "ephemeral_worktree_create_failed"}
            rec["added"] = True
        _overlay_dirty_files(repo_top, worktree_top, dirty_repo_paths)
        base_digests, base_specials = _snapshot_tree_state(worktree_top, repo_ws)
        rec["baseline_digests"], rec["baseline_specials"] = base_digests, base_specials
        rec["lease_ctl"]["record_baseline"](worktree_top, repo_ws, base_digests, base_specials)
        sb_proj = (worktree_top / sub_prefix).resolve() if sub_prefix else worktree_top.resolve()
        rec["sb_proj"] = sb_proj
        runner_out = runner(sb_proj, wp_id, list(write_set))
        stage = _extract_wp_stage(worktree_top, sub_prefix, write_set, base_digests, base_specials)
        return {"wp_id": wp_id, "runner_result": runner_out, **stage}
    except DispatchProfileError as err:
        return {"wp_id": wp_id, "ok": False, "code": err.code}
    except Exception as exc:
        return {"wp_id": wp_id, "ok": False, "code": "wave_wp_runner_failed", "error": f"{type(exc).__name__}:{exc}"}


def _persist_aborted_recoveries(records: Sequence[dict], outcomes_by_id: Mapping[str, dict], reason: str) -> None:
    for rec in records:
        if not rec["added"]:
            continue
        out = outcomes_by_id.get(rec["wp_id"])
        info = rec["lease_ctl"]["persist_recovery"](
            rec["worktree_top"], rec["sb_proj"], rec["repo_ws"],
            rec["baseline_digests"], rec["baseline_specials"],
            _snapshot_tree_state, reason,
        )
        if out is not None and info:
            out.update(info)


def _commit_merged_wave_locked(
    root: Path, repo_top: Path, union_write_set: tuple[str, ...],
    outcomes: Sequence[dict], host_pre_digests: dict[str, str | None],
) -> tuple[dict | None, list[str], list[str]]:
    wave_changed: list[str] = []
    wave_deleted: list[str] = []
    wave_staged_new: dict[str, tuple[bytes, int]] = {}
    seen_mutated: set[str] = set()
    for out in outcomes:
        for rel in out.get("changed_or_added") or ():
            if rel in seen_mutated:
                return {"ok": False, "applied": False, "code": "wave_writeset_overlap", "conflict_path": rel}, [], []
            seen_mutated.add(rel)
            wave_changed.append(rel)
            wave_staged_new[rel] = out["staged_new"][rel]
        for rel in out.get("deleted") or ():
            if rel in seen_mutated:
                return {"ok": False, "applied": False, "code": "wave_writeset_overlap", "conflict_path": rel}, [], []
            seen_mutated.add(rel)
            wave_deleted.append(rel)
    wave_changed.sort()
    wave_deleted.sort()
    lock_target = resolve_project_runtime_dir(root) / "ephemeral-worktree"
    with locked_file(lock_target, lock_error_factory=lambda: DispatchProfileError("ephemeral_worktree_lock_failed")):
        from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
        try:
            live_mode = load_effective_config(repo_top)["effective"].get("mode")
            if live_mode == "active" and root.resolve() != repo_top.resolve() and (root / ".synodx" / "project-config.json").is_file():
                live_mode = load_effective_config(root)["effective"].get("mode")
        except (DispatchProfileError, LayeredConfigError, OSError, ValueError):
            return {"ok": False, "applied": False, "code": "config_unavailable"}, [], []
        if live_mode != "active":
            return {"ok": False, "applied": False, "code": "project_observe_only"}, [], []
        conflict = _commit_locked_write_set(
            root, union_write_set, wave_changed, wave_deleted, wave_staged_new, host_pre_digests,
        )
        return conflict, wave_changed, wave_deleted


def _summarize_wp_outcome(rec: dict, out: Mapping) -> dict:
    summary = {
        "wp_id": rec["wp_id"],
        "write_set": list(rec["write_set"]),
        "ok": bool(out.get("ok")),
        "code": str(out.get("code") or "unknown"),
        "applied_paths": list(out.get("changed_or_added") or ()),
        "deleted_paths": list(out.get("deleted") or ()),
    }
    for extra_key in ("outside_paths", "unsupported_paths", "error", "recovery_bundle_path",
                      "recovery_bundle_sha256", "recovery_persist_failed", "preserved_sandbox_path"):
        if extra_key in out:
            summary[extra_key] = out[extra_key]
    return summary


def integrate_parallel_worktree_wave(
    project_root: Path | str,
    work_packages: Sequence[Mapping],
    *,
    max_workers: int = 4,
) -> dict:
    """Execute disjoint WPs in parallel isolated worktrees and atomically harvest or roll back."""
    packages, union_ws = validate_wave_work_packages(work_packages, max_workers=max_workers)
    root = Path(project_root).resolve()
    repo_top, sub_prefix = _resolve_git_repo_top(root)
    head_commit = _resolve_head_commit(repo_top)
    host_pre_digests = {rel: _file_sha256_or_none(root, rel) for rel in union_ws}
    union_repo_ws = tuple(f"{sub_prefix}/{p}" if sub_prefix else p for p in union_ws)
    dirty_repo_paths = _dirty_host_paths(repo_top, union_repo_ws)
    git_wt_lock = threading.Lock()
    records: list[dict] = []

    with contextlib.ExitStack() as stack:
        for wp_id, ws, runner in packages:
            lease_ctl = stack.enter_context(open_sandbox_lifecycle_lease(root))
            records.append({
                "wp_id": wp_id, "write_set": ws, "runner": runner, "lease_ctl": lease_ctl,
                "repo_ws": tuple(f"{sub_prefix}/{p}" if sub_prefix else p for p in ws),
                "tmp_dir": None, "worktree_top": None, "sb_proj": None,
                "added": False, "harvested": False, "baseline_digests": {}, "baseline_specials": {},
            })
        try:
            # Always wait for every submitted future to finish (quiescence before recovery/teardown).
            outcomes: list[dict] = []
            with ThreadPoolExecutor(max_workers=min(max_workers, len(records))) as pool:
                futs = [
                    pool.submit(_run_wp_in_sandbox, rec, repo_top, sub_prefix, dirty_repo_paths, git_wt_lock)
                    for rec in records
                ]
                for fut in futs:
                    outcomes.append(fut.result())
            outcomes_by_id = {o["wp_id"]: o for o in outcomes}
            failed = [o for o in outcomes if not o.get("ok")]
            if failed:
                first_code = str(failed[0].get("code") or "wave_worktree_execution_failed")
                _persist_aborted_recoveries(records, outcomes_by_id, first_code)
                return {
                    "schema": WAVE_WORKTREE_INTEGRATION_SCHEMA, "ok": False, "applied": False,
                    "status": "failed", "code": first_code, "project_root": str(root),
                    "head_commit": head_commit, "wp_count": len(records),
                    "applied_paths": [], "deleted_paths": [],
                    "work_packages": [_summarize_wp_outcome(r, outcomes_by_id[r["wp_id"]]) for r in records],
                }
            conflict, wave_changed, wave_deleted = _commit_merged_wave_locked(
                root, repo_top, union_ws, outcomes, host_pre_digests,
            )
            if conflict is not None:
                c_code = str(conflict.get("code") or "wave_harvest_failed")
                _persist_aborted_recoveries(records, outcomes_by_id, c_code)
                return {
                    "schema": WAVE_WORKTREE_INTEGRATION_SCHEMA, "ok": False, "applied": False,
                    "status": "aborted", "code": c_code, "project_root": str(root),
                    "head_commit": head_commit, "wp_count": len(records),
                    "applied_paths": [], "deleted_paths": [],
                    **({k: v for k, v in conflict.items() if k not in ("ok", "applied", "code")}),
                    "work_packages": [_summarize_wp_outcome(r, outcomes_by_id[r["wp_id"]]) for r in records],
                }
            for rec in records:
                rec["harvested"] = True
                rec["lease_ctl"]["mark_harvested"]()
            return {
                "schema": WAVE_WORKTREE_INTEGRATION_SCHEMA, "ok": True, "applied": True,
                "status": "applied", "code": "ok", "project_root": str(root),
                "head_commit": head_commit, "wp_count": len(records),
                "applied_paths": wave_changed, "deleted_paths": wave_deleted,
                "work_packages": [_summarize_wp_outcome(r, outcomes_by_id[r["wp_id"]]) for r in records],
            }
        finally:
            for rec in records:
                if rec["tmp_dir"] is not None:
                    finalize_ephemeral_sandbox(
                        repo_top, rec["tmp_dir"], rec["worktree_top"],
                        added=rec["added"], harvested=rec["harvested"], lease_ctl=rec["lease_ctl"],
                        teardown_args=(
                            rec["worktree_top"], rec["sb_proj"], rec["repo_ws"],
                            rec["baseline_digests"], rec["baseline_specials"], _snapshot_tree_state,
                        ),
                    )
