"""Layer 4: Atomic parallel multi-WP ephemeral worktree wave integrator."""

from __future__ import annotations

import contextlib, os, subprocess, tempfile, threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.ephemeral_worktree import (
    _commit_locked_write_set, _dirty_host_paths, _file_sha256_or_none,
    _prepare_sandbox_overlay_target, _resolve_git_repo_top, _snapshot_tree_state,
    _strip_repo_subprefix, _write_bytes_preserving_mode,
)
from synodx.orchestration.dispatch.ephemeral_worktree_lease import (
    finalize_ephemeral_sandbox, open_sandbox_lifecycle_lease,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError, normalize_writeset, path_within_writeset, writesets_overlap,
)
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.storage.ledgers.store_role_handshakes import (
    RoleHandshakeLedgerLockError, _ACTIVE_LOCAL_LEASES, _LOCAL_LEASE_LOCK,
    _read_unlocked, _write_unlocked, default_handshake_ledger_path, scheduler_write_claim_scope,
)

WAVE_WORKTREE_INTEGRATION_SCHEMA = "wave-worktree-integration/1"


class WaveWpStopUnprovenError(DispatchProfileError):
    """Raised when a started WP cannot prove OS descendant process stop."""

    def __init__(self, code: str = "wave_wp_stop_unproven", message: str = ""):
        super().__init__(code, message or code)


def is_active_scheduler_lease_covering(
    project_root: Path | str, lease_id: str | None, write_set: Sequence[str] | None,
) -> bool:
    """Verify an active in-process parent scheduler lease covers every path in write_set."""
    if not isinstance(lease_id, str) or not lease_id.strip() or not write_set:
        return False
    with _LOCAL_LEASE_LOCK:
        if lease_id not in _ACTIVE_LOCAL_LEASES:
            return False
    try:
        norm_sub = normalize_writeset(write_set)
        target = default_handshake_ledger_path(project_root)
        with locked_file(target, lock_error_factory=RoleHandshakeLedgerLockError):
            rec = (_read_unlocked(target).get("scheduler_leases") or {}).get(lease_id)
        if not isinstance(rec, Mapping) or rec.get("state") == "worktree_isolated":
            return False
        parent_ws = rec.get("write_set") or ()
        return bool(parent_ws) and all(path_within_writeset(p, parent_ws) for p in norm_sub)
    except (ClaimConflictError, RoleHandshakeLedgerLockError, OSError, ValueError):
        return False


def release_isolated_scheduler_lease(
    project_root: Path | str, lease_id: str, *, qualified_stop_proven: bool,
) -> dict:
    """Release a quarantined ``worktree_isolated`` scheduler lease only after proven stop."""
    if qualified_stop_proven is not True:
        raise DispatchProfileError("stop_unproven")
    if not isinstance(lease_id, str) or not lease_id.strip():
        raise DispatchProfileError("unknown_or_released_lease")
    target = default_handshake_ledger_path(project_root)
    with locked_file(target, lock_error_factory=RoleHandshakeLedgerLockError):
        ledger = _read_unlocked(target)
        leases = ledger.get("scheduler_leases") or {}
        rec = leases.get(lease_id)
        if not isinstance(rec, Mapping) or rec.get("state") != "worktree_isolated":
            raise DispatchProfileError("unknown_or_released_lease")
        leases.pop(lease_id, None)
        _write_unlocked(target, ledger)
    lease_file = target.parent / "leases" / f"{lease_id}.lease"
    with contextlib.suppress(OSError):
        lease_file.unlink()
    return {"ok": True, "released": True, "lease_id": lease_id}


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
        raw_ws = item.get("declared_write_set")
        if not isinstance(raw_ws, (list, tuple)) or not raw_ws or not all(isinstance(p, str) for p in raw_ws):
            raise DispatchProfileError("invalid_wave_work_packages")
        try:
            ws = normalize_writeset(raw_ws)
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


def _capture_dirty_overlay_snapshot(repo_top: Path, rel_paths: Sequence[str]) -> dict[str, tuple[bytes, int] | None]:
    snap: dict[str, tuple[bytes, int] | None] = {}
    for rel in rel_paths:
        src = repo_top / rel
        if src.is_symlink():
            continue
        if src.is_file():
            snap[rel] = (src.read_bytes(), src.stat().st_mode & 0o777)
        elif not src.exists():
            snap[rel] = None
    return snap


def _apply_frozen_overlay_snapshot(sandbox_root: Path, snapshot: Mapping[str, tuple[bytes, int] | None]) -> None:
    sb_base = sandbox_root.resolve()
    for rel, payload in snapshot.items():
        dst = sb_base / rel
        _prepare_sandbox_overlay_target(sb_base, dst)
        if payload is not None:
            if dst.exists() and not dst.is_file():
                raise DispatchProfileError("ephemeral_worktree_unsupported_object")
            _write_bytes_preserving_mode(dst, payload[0], payload[1])
        elif dst.is_file():
            dst.unlink()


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
    staged_new = {
        ws_map[rp]: ((worktree_top / rp).read_bytes(), (worktree_top / rp).stat().st_mode & 0o777)
        for rp in changed_repo
    }
    return {
        "ok": True, "code": "ok",
        "changed_or_added": [ws_map[rp] for rp in changed_repo],
        "deleted": [ws_map[rp] for rp in deleted_repo], "staged_new": staged_new,
    }


def _run_wp_in_sandbox(
    rec: dict, repo_top: Path, sub_prefix: str, head_commit: str,
    dirty_snapshot: Mapping[str, tuple[bytes, int] | None], git_wt_lock: threading.Lock,
) -> dict:
    wp_id, write_set, runner, repo_ws = rec["wp_id"], rec["write_set"], rec["runner"], rec["repo_ws"]
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix="synodx-wave-wt-"))
        worktree_top = tmp_dir / "worktree"
        rec["tmp_dir"], rec["worktree_top"], rec["sb_proj"] = tmp_dir, worktree_top, worktree_top
        with git_wt_lock:
            proc = subprocess.run(
                ["git", "-C", str(repo_top), "worktree", "add", "--detach", str(worktree_top), head_commit],
                capture_output=True, text=True, check=False,
            )
            if proc.returncode != 0:
                return {"wp_id": wp_id, "ok": False, "code": "ephemeral_worktree_create_failed"}
            rec["added"] = True
        _apply_frozen_overlay_snapshot(worktree_top, dirty_snapshot)
        base_digests, base_specials = _snapshot_tree_state(worktree_top, repo_ws)
        rec["baseline_digests"], rec["baseline_specials"] = base_digests, base_specials
        rec["lease_ctl"]["record_baseline"](worktree_top, repo_ws, base_digests, base_specials)
        sb_proj = (worktree_top / sub_prefix).resolve() if sub_prefix else worktree_top.resolve()
        rec["sb_proj"] = sb_proj
        runner_out = runner(sb_proj, wp_id, list(write_set))
        stage = _extract_wp_stage(worktree_top, sub_prefix, write_set, base_digests, base_specials)
        return {"wp_id": wp_id, "runner_result": runner_out, **stage}
    except WaveWpStopUnprovenError as err:
        rec["stop_unproven"] = True
        return {
            "wp_id": wp_id, "ok": False, "code": err.code, "stop_unproven": True,
            "preserved_sandbox_path": os.fspath(rec["sb_proj"]) if rec["sb_proj"] is not None else None,
        }
    except DispatchProfileError as err:
        return {"wp_id": wp_id, "ok": False, "code": err.code}
    except OSError as err:
        code = "ephemeral_worktree_create_failed" if not rec["added"] else "wave_wp_runner_failed"
        return {"wp_id": wp_id, "ok": False, "code": code, "error": f"{type(err).__name__}:{err}"}
    except Exception as exc:
        return {"wp_id": wp_id, "ok": False, "code": "wave_wp_runner_failed", "error": f"{type(exc).__name__}:{exc}"}


def _persist_aborted_recoveries(records: Sequence[dict], outcomes_by_id: Mapping[str, dict], reason: str) -> None:
    for rec in records:
        if not rec["added"] or rec["stop_unproven"]:
            continue
        out = outcomes_by_id.get(rec["wp_id"])
        info = rec["lease_ctl"]["persist_recovery"](
            rec["worktree_top"], rec["sb_proj"], rec["repo_ws"],
            rec["baseline_digests"], rec["baseline_specials"], _snapshot_tree_state, reason,
        )
        if out is not None and info:
            out.update(info)


def _commit_merged_wave_locked(
    root: Path, repo_top: Path, head_commit: str, union_write_set: tuple[str, ...],
    outcomes: Sequence[dict], host_pre_digests: dict[str, str | None],
    *, global_config_path: Path | None = None, project_config_path: Path | None = None,
) -> tuple[dict | None, list[str], list[str]]:
    wave_changed, wave_deleted, wave_staged_new, seen = [], [], {}, set()
    for out in outcomes:
        for rel in out.get("changed_or_added") or ():
            if rel in seen:
                return {"ok": False, "applied": False, "code": "wave_writeset_overlap", "conflict_path": rel}, [], []
            seen.add(rel); wave_changed.append(rel); wave_staged_new[rel] = out["staged_new"][rel]
        for rel in out.get("deleted") or ():
            if rel in seen:
                return {"ok": False, "applied": False, "code": "wave_writeset_overlap", "conflict_path": rel}, [], []
            seen.add(rel); wave_deleted.append(rel)
    wave_changed.sort(); wave_deleted.sort()
    lock_target = resolve_project_runtime_dir(root) / "ephemeral-worktree"
    with locked_file(lock_target, lock_error_factory=lambda: DispatchProfileError("ephemeral_worktree_lock_failed")):
        from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
        try:
            if _resolve_head_commit(repo_top) != head_commit:
                return {"ok": False, "applied": False, "code": "ephemeral_worktree_head_drifted"}, [], []
            cfg_kw = {"global_config_path": global_config_path, "project_config_path": project_config_path}
            live_mode = load_effective_config(repo_top, **cfg_kw)["effective"].get("mode")
            if live_mode == "active" and root.resolve() != repo_top.resolve() and (
                project_config_path is not None or (root / ".synodx" / "project-config.json").is_file()
            ):
                live_mode = load_effective_config(root, **cfg_kw)["effective"].get("mode")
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
        "wp_id": rec["wp_id"], "write_set": list(rec["write_set"]),
        "ok": bool(out.get("ok")), "code": str(out.get("code") or "unknown"),
        "applied_paths": list(out.get("changed_or_added") or ()),
        "deleted_paths": list(out.get("deleted") or ()),
    }
    for key in ("outside_paths", "unsupported_paths", "error", "stop_unproven", "recovery_bundle_path",
                "recovery_bundle_sha256", "recovery_persist_failed", "preserved_sandbox_path"):
        if key in out and out[key] is not None:
            summary[key] = out[key]
    return summary


def _wave_result(
    root: Path, wp_count: int, *, ok: bool, applied: bool, status: str, code: str,
    head_commit: str | None = None, applied_paths: list[str] | None = None,
    deleted_paths: list[str] | None = None, work_packages: list[dict] | None = None,
    extra: Mapping | None = None,
) -> dict:
    res = {
        "schema": WAVE_WORKTREE_INTEGRATION_SCHEMA, "ok": ok, "applied": applied,
        "status": status, "code": code, "project_root": str(root), "wp_count": wp_count,
        "applied_paths": applied_paths or [], "deleted_paths": deleted_paths or [],
        "work_packages": work_packages or [],
    }
    if head_commit is not None:
        res["head_commit"] = head_commit
    if extra:
        res.update(extra)
    return res


def integrate_parallel_worktree_wave(
    project_root: Path | str, work_packages: Sequence[Mapping], *, max_workers: int = 4,
    global_config_path: Path | None = None, project_config_path: Path | None = None,
    lease_observer: Callable[[str], None] | None = None,
) -> dict:
    """Execute disjoint WPs in parallel isolated worktrees under one wave lease and harvest atomically."""
    packages, union_ws = validate_wave_work_packages(work_packages, max_workers=max_workers)
    root = Path(project_root).resolve()
    repo_top, sub_prefix = _resolve_git_repo_top(root)
    wave_ctl: dict[str, object] = {}
    with scheduler_write_claim_scope(root, union_ws, wave_control=wave_ctl) as hs_conflict:
        if hs_conflict is not None:
            return _wave_result(
                root, len(packages), ok=False, applied=False, status="hold",
                code=str(hs_conflict.get("code") or "scheduler_active_attempt_writeset_conflict"),
                extra={"conflict": dict(hs_conflict)},
            )
        if lease_observer is not None and isinstance(wave_ctl.get("lease_id"), str):
            lease_observer(str(wave_ctl["lease_id"]))
        head_commit = _resolve_head_commit(repo_top)
        host_pre_digests = {rel: _file_sha256_or_none(root, rel) for rel in union_ws}
        union_repo_ws = tuple(f"{sub_prefix}/{p}" if sub_prefix else p for p in union_ws)
        dirty_snapshot = _capture_dirty_overlay_snapshot(repo_top, _dirty_host_paths(repo_top, union_repo_ws))
        git_wt_lock, records = threading.Lock(), []
        with contextlib.ExitStack() as stack:
            for wp_id, ws, runner in packages:
                records.append({
                    "wp_id": wp_id, "write_set": ws, "runner": runner,
                    "lease_ctl": stack.enter_context(open_sandbox_lifecycle_lease(root)),
                    "repo_ws": tuple(f"{sub_prefix}/{p}" if sub_prefix else p for p in ws),
                    "tmp_dir": None, "worktree_top": None, "sb_proj": None,
                    "added": False, "harvested": False, "stop_unproven": False,
                    "baseline_digests": {}, "baseline_specials": {},
                })
            try:
                with ThreadPoolExecutor(max_workers=min(max_workers, len(records))) as pool:
                    outcomes = [f.result() for f in [pool.submit(_run_wp_in_sandbox, r, repo_top, sub_prefix, head_commit, dirty_snapshot, git_wt_lock) for r in records]]
                by_id = {o["wp_id"]: o for o in outcomes}
                summaries = lambda: [_summarize_wp_outcome(r, by_id[r["wp_id"]]) for r in records]
                if isolated := [r for r in records if r["stop_unproven"]]:
                    wave_ctl["isolate_write_set"] = sorted({p for r in isolated for p in r["write_set"]})
                    _persist_aborted_recoveries(records, by_id, "wave_wp_stop_unproven")
                    return _wave_result(root, len(records), ok=False, applied=False, status="worktree_isolated",
                                        code="wave_wp_stop_unproven", head_commit=head_commit, work_packages=summaries(),
                                        extra={"isolated_lease_id": wave_ctl.get("lease_id")})
                if failed := [o for o in outcomes if not o.get("ok")]:
                    code = str(failed[0].get("code") or "wave_worktree_execution_failed")
                    _persist_aborted_recoveries(records, by_id, code)
                    return _wave_result(root, len(records), ok=False, applied=False, status="failed",
                                        code=code, head_commit=head_commit, work_packages=summaries())
                conflict, changed, deleted = _commit_merged_wave_locked(
                    root, repo_top, head_commit, union_ws, outcomes, host_pre_digests,
                    global_config_path=global_config_path, project_config_path=project_config_path,
                )
                if conflict is not None:
                    c_code = str(conflict.get("code") or "wave_harvest_failed")
                    _persist_aborted_recoveries(records, by_id, c_code)
                    return _wave_result(root, len(records), ok=False, applied=False, status="aborted", code=c_code,
                                        head_commit=head_commit, work_packages=summaries(),
                                        extra={k: v for k, v in conflict.items() if k not in ("ok", "applied", "code")})
                for rec in records:
                    rec["harvested"] = True
                    rec["lease_ctl"]["mark_harvested"]()
                return _wave_result(root, len(records), ok=True, applied=True, status="applied", code="ok",
                                    head_commit=head_commit, applied_paths=changed, deleted_paths=deleted, work_packages=summaries())
            finally:
                for rec in records:
                    if rec["tmp_dir"] is not None and not rec["stop_unproven"]:
                        finalize_ephemeral_sandbox(
                            repo_top, rec["tmp_dir"], rec["worktree_top"],
                            added=rec["added"], harvested=rec["harvested"], lease_ctl=rec["lease_ctl"],
                            teardown_args=(rec["worktree_top"], rec["sb_proj"], rec["repo_ws"],
                                           rec["baseline_digests"], rec["baseline_specials"], _snapshot_tree_state),
                        )
