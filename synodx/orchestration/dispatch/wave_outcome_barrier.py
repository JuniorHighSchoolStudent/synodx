"""Layer 4: receipt barrier and pre-harvest supervision bridge for wave integration."""

from __future__ import annotations

import copy
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.ephemeral_worktree import _commit_locked_write_set
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file

WAVE_SUPERVISION_CLEAR_STATUS = "clear"
WAVE_SUPERVISION_HOLD_CODE = "wave_supervision_hold"
WAVE_WP_STOP_UNPROVEN_CODE = "wave_wp_stop_unproven"


def resolve_head_commit(repo_top: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_top), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, check=False,
    )
    head = proc.stdout.strip()
    if proc.returncode != 0 or not head:
        raise DispatchProfileError("ephemeral_worktree_git_unavailable")
    return head


def commit_merged_wave_locked(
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
            if resolve_head_commit(repo_top) != head_commit:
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


def _is_trusted_outcome(out: object, wp_id: str) -> bool:
    try:
        if not isinstance(out, Mapping) or out.get("wp_id") != wp_id:
            return False
        if type(out.get("ok")) is not bool:
            return False
        if not isinstance(out.get("code"), str) or not out.get("code"):
            return False
        stop_flag = out.get("stop_unproven")
        if stop_flag is not None and type(stop_flag) is not bool:
            return False
        changed = out.get("changed_or_added") or ()
        deleted = out.get("deleted") or ()
        if not isinstance(changed, (list, tuple)) or not all(isinstance(p, str) for p in changed):
            return False
        if not isinstance(deleted, (list, tuple)) or not all(isinstance(p, str) for p in deleted):
            return False
        if changed:
            staged = out.get("staged_new")
            if not isinstance(staged, Mapping) or not all(path in staged for path in changed):
                return False
        return True
    except Exception:
        return False


def _stop_unproven_outcome(wp_id: str, rec: Mapping | None = None) -> dict:
    outcome = {
        "wp_id": wp_id, "ok": False, "code": WAVE_WP_STOP_UNPROVEN_CODE,
        "stop_unproven": True,
    }
    if rec is not None:
        sb_proj = rec.get("sb_proj")
        if sb_proj is not None:
            outcome["preserved_sandbox_path"] = os.fspath(sb_proj)
    return outcome


def reconcile_wave_outcomes(
    records: Sequence[Mapping],
    outcomes: object,
) -> tuple[dict[str, dict], set[str]]:
    """Validate strict one-to-one receipt identity; isolate affected WPs conservatively."""
    record_ids = [rec["wp_id"] for rec in records]
    records_by_id = {rec["wp_id"]: rec for rec in records}
    record_id_set = set(record_ids)
    affected: set[str] = set()
    if len(record_id_set) != len(record_ids):
        affected.update(record_ids)
    buckets: dict[str, list[object]] = {wp_id: [] for wp_id in record_ids}
    if not isinstance(outcomes, Sequence) or isinstance(outcomes, (str, bytes, Mapping)):
        affected.update(record_ids)
    else:
        global_anomaly = False
        for item in outcomes:
            try:
                wp_id = item.get("wp_id") if isinstance(item, Mapping) else None
            except Exception:
                wp_id = None
            if not isinstance(wp_id, str) or wp_id not in record_id_set:
                global_anomaly = True
                continue
            buckets[wp_id].append(item)
        if global_anomaly:
            affected.update(record_ids)
    untrusted_ids: set[str] = set(affected)
    by_id: dict[str, dict] = {}
    for wp_id in record_ids:
        entries = buckets.get(wp_id) or []
        if wp_id in affected or len(entries) != 1 or not _is_trusted_outcome(entries[0], wp_id):
            untrusted_ids.add(wp_id)
            by_id[wp_id] = _stop_unproven_outcome(wp_id, records_by_id.get(wp_id))
            continue
        entry = dict(entries[0])
        by_id[wp_id] = entry
        if entry.get("stop_unproven") is True:
            untrusted_ids.add(wp_id)
    return by_id, untrusted_ids


def pre_harvest_check_clear(
    check: Callable[[list[dict]], object],
    summaries: Sequence[Mapping],
) -> bool:
    """Invoke the pre-harvest bridge once with an isolated summary snapshot and require clear."""
    try:
        payload = copy.deepcopy(list(summaries))
        result = check(payload)
        return isinstance(result, Mapping) and result.get("status") == WAVE_SUPERVISION_CLEAR_STATUS
    except Exception:
        return False
