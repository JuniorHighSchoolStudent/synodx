"""Layer 5: Dual-layout runtime root resolver (.git/synodx & coordination/.runtime) and orphan sandbox reaper."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.dispatch.ephemeral_worktree import _snapshot_tree_state
from synodx.orchestration.dispatch.ephemeral_worktree_lease import (
    EPHEMERAL_SANDBOXES_DIRNAME,
    MANAGED_EPHEMERAL_WORKTREE_PREFIXES,
    _rmtree_with_retry,
    normalize_worktree_key,
    read_ephemeral_sandbox_manifest,
)
from synodx.runtime.io_primitives import (
    is_attempt_record_in_flight,
    release_nonblocking_lease,
    try_acquire_nonblocking_lease,
)
from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir
from synodx.telemetry.gc.runtime_lifecycle_scan_helpers import _iter_entries, _take

FORCED_ZERO_INTRUSION_PROTECTED = frozenset({
    "project-config.json", "project-capability-matrix.json", "capability-evidence.json",
    "cost-quota-ledger.json", "cost-quota-policy.json", "dispatch-telemetry.jsonl",
    "model-probes-cache.json", "project-snapshot.json", "session-ledger.json",
    "bootstrap-eval-ledger.json", "bootstrap-lessons.json", "turn-executors.json",
    "device-pairing-ledger.json", "fanout-confirmations.json", "semantic-checkpoints.json",
    "execution-anchors.json", "compacted-collaboration-archive.json",
    "handshakes", "plan-reviews", "plan-cross-review-ledger.json", "relay-manifests",
    "derived-status", "mobile_sync", "config_wal", "toolchains", "locks",
    "gc-receipts", "gc-archives", "gc-leases", "gc-fences", EPHEMERAL_SANDBOXES_DIRNAME, ".runtime",
    "task-resources", "feature-lifecycle", "feature-runs", "event-stream", "stage-budgets",
})
_EXPANDABLE_DIAGNOSTIC_SUBDIRS = frozenset({
    "self-host-audits",
    "dispatch-dumps",
    "active-attempts",
})


def resolve_managed_runtime_layout(project_root: Path | str) -> dict:
    """Select legacy ``coordination/.runtime`` when active, else zero-intrusion ``.git/synodx``."""
    root = Path(project_root).resolve()
    legacy_rt = root / "coordination" / ".runtime"
    coord_dir = root / "coordination"
    zi_rt = resolve_project_runtime_dir(root)
    use_legacy = (
        (legacy_rt.exists() and not (zi_rt / "project-config.json").is_file())
        or (coord_dir.is_dir() and not zi_rt.exists()
            and ((coord_dir / "project-config.json").is_file() or resolve_git_common_dir(root) is None))
    )
    if use_legacy:
        return {
            "mode": "legacy",
            "project_root": root,
            "runtime_root": legacy_rt,
            "rel_prefix": "coordination/.runtime",
            "inside_project_root": True,
        }
    zi_resolved = zi_rt.resolve(strict=False)
    try:
        rel_prefix = zi_resolved.relative_to(root).as_posix()
        inside = True
    except ValueError:
        rel_prefix = None
        inside = False
    return {
        "mode": "zero_intrusion",
        "project_root": root,
        "runtime_root": zi_rt,
        "rel_prefix": rel_prefix,
        "inside_project_root": inside,
    }


def resolve_managed_runtime_root(project_root: Path | str) -> Path:
    return Path(resolve_managed_runtime_layout(project_root)["runtime_root"])


def format_entry_rel_path(layout: Mapping, entry_id: str, path: Path) -> str:
    root = Path(layout["project_root"])
    if layout.get("inside_project_root"):
        try:
            return path.resolve(strict=False).relative_to(root).as_posix()
        except ValueError:
            pass
    prefix = layout.get("rel_prefix") or ".git/synodx"
    return f"{prefix}/{entry_id}"


def is_forced_protected_zero_intrusion(entry_id: str, path: Path) -> bool:
    top = entry_id.split("/", 1)[0]
    return top in FORCED_ZERO_INTRUSION_PROTECTED or path.name.endswith((".lock", ".lease", ".reclaim"))


def resolve_gc_target_path(layout: Mapping, rel_path: str) -> tuple[Path, Path] | None:
    """Resolve ``(target_path, inside_runtime_rel)`` across primary and linked worktrees."""
    rel = Path(str(rel_path or ""))
    if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
        return None
    rt_root = Path(layout["runtime_root"])
    if layout.get("inside_project_root"):
        target = Path(layout["project_root"]) / rel
        try:
            inside = target.relative_to(rt_root)
        except ValueError:
            return None
        return (target, inside) if inside.parts else None
    if layout.get("mode") == "zero_intrusion" and len(rel.parts) >= 3 and rel.parts[:2] == (".git", "synodx"):
        inside = Path(*rel.parts[2:])
        return (rt_root / inside, inside) if inside.parts else None
    return None


def iter_managed_runtime_entries(
    layout: Mapping, errors: list | None = None, budget: list[int] | None = None,
):
    """Yield ``(entry_id, path)`` across legacy or zero-intrusion runtime directories."""
    runtime_root = Path(layout["runtime_root"])
    if layout.get("mode") != "zero_intrusion":
        yield from _iter_entries(runtime_root, errors, budget)
        return
    ordered = lambda items: sorted(items, key=lambda item: item.name)
    try:
        children = ordered(_take(runtime_root, budget))
    except FileNotFoundError:
        return
    except OSError:
        if errors is not None:
            errors.append(runtime_root)
        return
    for child in children:
        name = child.name
        if child.is_symlink() or not child.is_dir() or name not in (_EXPANDABLE_DIAGNOSTIC_SUBDIRS | {"worktrees"}):
            yield name, child
            continue
        try:
            nested = ordered(_take(child, budget))
        except FileNotFoundError:
            nested = []
        except OSError:
            if errors is not None:
                errors.append(child)
            yield name, child
            continue
        for item in nested:
            yield f"{name}/{item.name}", item


def apply_zero_intrusion_classification(
    entry: dict, path: Path, policy: Mapping, *, fast_mode: bool = False, pid_probe_fn=None,
) -> None:
    """Refine classification for ``.git/synodx`` ledgers, attempts, audits, and dumps."""
    entry_id = str(entry["entry_id"])
    if is_forced_protected_zero_intrusion(entry_id, path):
        entry["lifecycle_state"] = "protected_by_policy_or_hold"
        entry["state_reason"] = "protected_runtime_ledger_or_lock"
        return
    if entry["is_symlink"] or entry["hold_active"] or entry["fingerprint_capped"]:
        return
    if entry["lock_active"] == "unknown":
        entry["lifecycle_state"], entry["state_reason"] = "unknown_protected", "lock_state_unknown"
        return
    if entry["lock_active"] is True:
        entry["lifecycle_state"], entry["state_reason"] = "active_in_flight", "live_lock_or_pid"
        return
    diag_allowed = "diagnostic_log" in (policy.get("allowed_evidence_classes") or ())
    if entry_id.startswith("active-attempts/"):
        entry["evidence_class"] = "diagnostic_log"
        if path.name.endswith(".tmp"):
            entry["terminal_ts"] = entry["last_modified_ts"]
            entry["lifecycle_state"], entry["state_reason"] = (
                ("reclaimable_terminal", "orphan_attempt_tmp")
                if diag_allowed else ("protected_by_policy_or_hold", "evidence_class_not_reclaimable")
            )
            return
        if fast_mode:
            entry["lifecycle_state"], entry["state_reason"] = "unknown_protected", "attempt_inspect_skipped_fast_mode"
            return
        _classify_attempt_file(entry, path, diag_allowed=diag_allowed, pid_probe_fn=pid_probe_fn)
        return
    if entry_id.startswith(("self-host-audits/", "dispatch-dumps/")):
        entry["evidence_class"] = "diagnostic_log"
        entry["terminal_ts"] = entry["last_modified_ts"]
        entry["lifecycle_state"], entry["state_reason"] = (
            ("reclaimable_terminal", "diagnostic_runtime_artifact")
            if diag_allowed else ("protected_by_policy_or_hold", "evidence_class_not_reclaimable")
        )


def _classify_attempt_file(entry: dict, path: Path, *, diag_allowed: bool, pid_probe_fn=None) -> None:
    try:
        rec = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        entry["lifecycle_state"], entry["state_reason"] = "unknown_protected", "unreadable_attempt_record"
        return
    if not isinstance(rec, Mapping) or rec.get("schema") != "registered-attempt-launch/1":
        entry["lifecycle_state"], entry["state_reason"] = "unknown_protected", "unknown_attempt_schema"
        return
    in_flight, reason = is_attempt_record_in_flight(rec, probe_fn=pid_probe_fn)
    if in_flight:
        entry["lifecycle_state"] = "active_in_flight" if reason == "pid_alive" else "unknown_protected"
        entry["state_reason"] = reason
        return
    fin = rec.get("finished_at")
    entry["terminal_ts"] = (fin / 1000.0) if type(fin) is int and fin > 0 else entry["last_modified_ts"]
    entry["lifecycle_state"], entry["state_reason"] = (
        ("reclaimable_terminal", f"attempt_{reason}")
        if diag_allowed else ("protected_by_policy_or_hold", "evidence_class_not_reclaimable")
    )


def is_ephemeral_worktree_path(wt_path: Path) -> bool:
    parts = Path(wt_path).parts
    return any(part.startswith(MANAGED_EPHEMERAL_WORKTREE_PREFIXES) for part in parts)


def _scan_sandbox_leases_and_manifests(
    rt_dir: Path, *, ignore_lease_names: frozenset[str] = frozenset(),
) -> tuple[bool, set[str], dict[str, tuple[dict, Path]]]:
    sb_dir = rt_dir / EPHEMERAL_SANDBOXES_DIRNAME
    if not sb_dir.is_dir():
        return False, set(), {}
    unmanifested_live_lease = False
    locked_norm_paths: set[str] = set()
    manifests_by_norm: dict[str, tuple[dict, Path]] = {}
    for item in sorted(sb_dir.iterdir(), key=lambda p: p.name):
        if item.suffix == ".json":
            doc = read_ephemeral_sandbox_manifest(item)
            if doc is not None and isinstance(doc.get("norm_worktree_path"), str):
                manifests_by_norm[doc["norm_worktree_path"]] = (doc, item.with_suffix(".lease"))
    for item in sorted(sb_dir.iterdir(), key=lambda p: p.name):
        if item.suffix != ".lease" or item.name in ignore_lease_names:
            continue
        probe = try_acquire_nonblocking_lease(item)
        if probe is not None:
            release_nonblocking_lease(probe, item, unlink=False)
            continue
        doc = read_ephemeral_sandbox_manifest(item.with_suffix(".json"))
        if doc is None or not isinstance(doc.get("norm_worktree_path"), str):
            unmanifested_live_lease = True
        else:
            locked_norm_paths.add(doc["norm_worktree_path"])
    return unmanifested_live_lease, locked_norm_paths, manifests_by_norm


def _has_in_flight_attempt_for_worktree(rt_dir: Path, norm_wt: str, *, pid_probe_fn=None) -> bool:
    att_dir = rt_dir / "active-attempts"
    if not att_dir.is_dir():
        return False
    for entry in att_dir.iterdir():
        if entry.suffix != ".json" or not entry.is_file():
            continue
        try:
            rec = json.loads(entry.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            return True
        if not isinstance(rec, Mapping):
            continue
        wt_raw = rec.get("worktree_path")
        if isinstance(wt_raw, str) and wt_raw.strip() and normalize_worktree_key(wt_raw) == norm_wt:
            if is_attempt_record_in_flight(rec, probe_fn=pid_probe_fn)[0]:
                return True
    return False


def evaluate_ephemeral_external_worktree(
    project_root: Path, wt_path: Path, *, detached: bool, git_facts: Mapping | None,
    pid_probe_fn=None, ignore_lease_names: frozenset[str] = frozenset(),
) -> dict | None:
    """Classify managed ephemeral sandbox worktrees without losing unharvested edits."""
    if not detached:
        return None
    rt_dir = resolve_project_runtime_dir(project_root)
    norm_wt = normalize_worktree_key(wt_path)
    init_busy, locked_paths, manifests = _scan_sandbox_leases_and_manifests(
        rt_dir, ignore_lease_names=ignore_lease_names
    )
    if not is_ephemeral_worktree_path(wt_path) and norm_wt not in manifests:
        return None
    manifest_pair = manifests.get(norm_wt)
    if norm_wt in locked_paths or (init_busy and manifest_pair is None) or _has_in_flight_attempt_for_worktree(
        rt_dir, norm_wt, pid_probe_fn=pid_probe_fn
    ):
        return {"is_ephemeral_sandbox": True, "lifecycle_state": "active_in_flight",
                "state_reason": "ephemeral_sandbox_in_use", "resume_hint": "in_flight_active"}
    if not wt_path.exists():
        return {"is_ephemeral_sandbox": True, "lifecycle_state": "missing_prunable",
                "state_reason": "missing_ephemeral_worktree", "resume_hint": "prune_missing_worktree",
                "cleanup_command": "git worktree prune"}
    if not isinstance(git_facts, Mapping) or not git_facts.get("git_inspect_ok"):
        return {"is_ephemeral_sandbox": True, "lifecycle_state": "unknown_protected",
                "state_reason": "git_inspection_failed", "resume_hint": "reconcile_unknown_state"}
    if int(git_facts.get("unmerged_commits") or 0) > 0:
        return {"is_ephemeral_sandbox": True, "lifecycle_state": "resumable_dirty_or_unmerged",
                "state_reason": "unmerged_ephemeral_commits", "resume_hint": "resume_dirty_worktree"}
    if manifest_pair is None:
        return {"is_ephemeral_sandbox": True, "lifecycle_state": "resumable_dirty_or_unmerged",
                "state_reason": "missing_ephemeral_baseline_manifest", "resume_hint": "resume_dirty_worktree"}
    manifest, _ = manifest_pair
    if manifest.get("harvest_completed") is not True:
        try:
            cur_digests, cur_specials = _snapshot_tree_state(wt_path, manifest.get("repo_write_set") or ())
        except Exception:
            return {"is_ephemeral_sandbox": True, "lifecycle_state": "unknown_protected",
                    "state_reason": "ephemeral_snapshot_failed", "resume_hint": "reconcile_unknown_state"}
        if cur_digests != manifest.get("baseline_digests") or cur_specials != manifest.get("baseline_specials"):
            return {"is_ephemeral_sandbox": True, "lifecycle_state": "resumable_dirty_or_unmerged",
                    "state_reason": "unharvested_ephemeral_edits_present", "resume_hint": "resume_dirty_worktree"}
    return {"is_ephemeral_sandbox": True, "lifecycle_state": "reclaimable_orphan_ephemeral_worktree",
            "state_reason": "overlay_only_or_harvested_orphan", "resume_hint": None,
            "cleanup_command": f'synodx gc prune-ephemeral "{project_root}" --apply'}


def prune_orphan_ephemeral_worktrees(
    project_root: Path | str, *, base_ref: str = "HEAD", apply: bool = False, pid_probe_fn=None,
) -> dict:
    """Dry-run or guarded removal of verified orphan ``synodx-ephemeral-wt-*`` sandboxes."""
    from synodx.telemetry.gc.runtime_lifecycle_scan_collectors import discover_external_worktrees

    root = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(root)
    _, _, manifests = _scan_sandbox_leases_and_manifests(rt_dir)
    external = discover_external_worktrees(root, base_ref=base_ref, pid_probe_fn=pid_probe_fn)
    ephemeral_rows = [row for row in external if row.get("is_ephemeral_sandbox") is True]
    removed, skipped = [], []
    for row in ephemeral_rows:
        state = row.get("lifecycle_state")
        wt_path = Path(str(row["path"]))
        norm_wt = normalize_worktree_key(wt_path)
        if state not in ("reclaimable_orphan_ephemeral_worktree", "missing_prunable"):
            skipped.append({"path": row["path"], "reason": row.get("state_reason") or state})
            continue
        if not apply:
            continue
        manifest_pair = manifests.get(norm_wt)
        lease_file = (manifest_pair[1] if manifest_pair is not None
                      else rt_dir / EPHEMERAL_SANDBOXES_DIRNAME / f"prune-{abs(hash(norm_wt))}.lease")
        handle = try_acquire_nonblocking_lease(lease_file)
        if handle is None:
            skipped.append({"path": row["path"], "reason": "ephemeral_sandbox_lease_busy"})
            continue
        try:
            rechecked = next(
                (r for r in discover_external_worktrees(
                    root, base_ref=base_ref, pid_probe_fn=pid_probe_fn,
                    ignore_lease_names=frozenset({lease_file.name}),
                )
                 if normalize_worktree_key(r["path"]) == norm_wt),
                None,
            )
            if rechecked is None or rechecked.get("lifecycle_state") not in (
                "reclaimable_orphan_ephemeral_worktree", "missing_prunable"
            ):
                skipped.append({"path": row["path"], "reason": "recheck_not_reclaimable"})
                continue
            if wt_path.exists():
                subprocess.run(
                    ["git", "-C", str(root), "worktree", "remove", "--force", str(wt_path)],
                    capture_output=True, text=True, check=False, timeout=runtime_timeout("GIT_MUTATE"),
                )
                if wt_path.parent.name.startswith(MANAGED_EPHEMERAL_WORKTREE_PREFIXES) and not wt_path.exists():
                    _rmtree_with_retry(wt_path.parent)
            subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True, check=False, timeout=runtime_timeout("GIT_WORKTREE"))
            if not wt_path.exists():
                if manifest_pair is not None:
                    with contextlib.suppress(OSError):
                        lease_file.with_suffix(".json").unlink()
                removed.append(row["path"])
            else:
                skipped.append({"path": row["path"], "reason": "worktree_remove_incomplete"})
        finally:
            release_nonblocking_lease(handle, lease_file, unlink=not wt_path.exists())
    return {
        "schema": "ephemeral-worktree-prune/1",
        "project_root": str(root),
        "dry_run": not apply,
        "candidates": [r["path"] for r in ephemeral_rows if r.get("lifecycle_state") in ("reclaimable_orphan_ephemeral_worktree", "missing_prunable")],
        "protected_or_resumable": [
            {"path": r["path"], "lifecycle_state": r.get("lifecycle_state"), "state_reason": r.get("state_reason")}
            for r in ephemeral_rows if r.get("lifecycle_state") not in ("reclaimable_orphan_ephemeral_worktree", "missing_prunable")
        ],
        "removed": removed,
        "skipped": skipped,
    }
