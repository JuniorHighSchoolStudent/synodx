"""Extracted submodule ``runtime_gc_executor_helpers`` from ``runtime_gc_executor.py``."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.telemetry.gc.runtime_gc_admission import (
    GcAdmissionError,
    acquire_plan_lock_safe,
    write_json_atomic,
)
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle
from synodx.telemetry.gc.runtime_root_layout import (
    is_forced_protected_zero_intrusion,
    resolve_gc_target_path,
    resolve_managed_runtime_layout,
)


RUNTIME_GC_PLAN_SCHEMA = "runtime-gc-plan/1"


RUNTIME_GC_INTENT_SCHEMA = "runtime-gc-intent/1"


RUNTIME_GC_RECEIPT_SCHEMA = "runtime-gc-receipt/1"


_RECEIPTS_REL = ("coordination", ".runtime", "gc-receipts")


_TARGET_FIELDS = ("entry_id", "rel_path", "kind", "is_worktree", "size_bytes",
                  "file_count", "lifecycle_state", "gc_reason", "target_fingerprint",
                  "evidence_class")




_REPARSE_POINT = 0x400


_PLAN_ID_RE = re.compile(r"^plan-[0-9a-f]{20}$")


class RuntimeGcExecutionError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_plan_digest(plan: Mapping) -> str:
    body = {key: value for key, value in plan.items() if key != "plan_digest"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _acquire_lock(lock_path: Path, plan: Mapping) -> str:
    try:
        return acquire_plan_lock_safe(lock_path, plan["plan_id"], plan["plan_digest"])
    except GcAdmissionError:
        raise RuntimeGcExecutionError("plan_execution_in_progress") from None


def _target(entry: Mapping) -> dict:
    return {key: entry.get(key) for key in _TARGET_FIELDS}


def _plan_targets(plan: Mapping) -> list:
    targets = plan.get("targets")
    if not isinstance(targets, list):
        raise RuntimeGcExecutionError("plan_targets_invalid")
    for item in targets:
        if not isinstance(item, Mapping) or any(
                not isinstance(item.get(key), str) or not item.get(key)
                for key in ("entry_id", "rel_path", "kind", "target_fingerprint",
                            "lifecycle_state", "gc_reason", "evidence_class")):
            raise RuntimeGcExecutionError("plan_targets_invalid")
        if type(item.get("is_worktree")) is not bool or not (
                type(item.get("size_bytes")) is int and item["size_bytes"] >= 0):
            raise RuntimeGcExecutionError("plan_targets_invalid")
    return targets


def plan_runtime_gc(project_root: Path, *, policy: Mapping | None = None,
                    now_ts: float | None = None, base_ref: str = "HEAD",
                    output_path: Path | None = None) -> dict:
    root = Path(project_root).resolve()
    scan = scan_runtime_lifecycle(root, policy=policy, now_ts=now_ts, base_ref=base_ref)
    targets = [_target(entry) for entry in scan["gc_candidates"]]
    seed = "|".join((scan["project_root"], str(scan["scanned_at"]), base_ref,
                     _canonical(scan["policy"]),
                     ",".join(str(item["entry_id"]) for item in targets)))
    plan = {
        "schema": RUNTIME_GC_PLAN_SCHEMA,
        "plan_id": "plan-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20],
        "project_root": scan["project_root"], "created_at": scan["scanned_at"],
        "base_ref": base_ref, "policy": scan["policy"],
        "runtime_health": scan["runtime_health"],
        "targets": targets,
        "total_reclaimable_bytes": sum(int(item.get("size_bytes") or 0) for item in targets),
    }
    plan["plan_digest"] = compute_plan_digest(plan)
    if output_path is not None:
        write_json_atomic(output_path, plan)
    return plan


def _is_reparse_or_link(path: Path | str) -> bool:
    """Symlinks, Windows junctions and reparse points, on Python 3.11 and 3.12."""
    long_path = _win_long_path(path, always_prefix=True)
    if os.path.islink(long_path) or getattr(os.path, "isjunction", lambda _: False)(long_path):
        return True
    try:
        return bool(getattr(os.lstat(long_path), "st_file_attributes", 0) & _REPARSE_POINT)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _nested_link(directory: Path) -> bool:
    long_path = _win_long_path(directory, always_prefix=True)
    if _is_reparse_or_link(long_path):
        return True
    if not os.path.isdir(long_path):
        return False
    failed: list[OSError] = []
    for base, dirs, names in os.walk(
            long_path, followlinks=False, onerror=failed.append):
        if any(_is_reparse_or_link(os.path.join(base, name))
               for name in (*dirs, *names)):
            return True
    return bool(failed)


def _safe_target(root: Path, target: Mapping, protected: set) -> Path | None:
    rel_raw = str(target.get("rel_path", ""))
    rel = Path(rel_raw)
    layout = resolve_managed_runtime_layout(root)
    resolved = resolve_gc_target_path(layout, rel_raw)
    if resolved is None:
        return None
    path, inside = resolved
    if not inside.parts or inside.parts[0] in protected or inside.parts[0] == "gc-receipts":
        return None
    if any(p.endswith((".lock", ".lease", ".reclaim")) for p in inside.parts):
        return None
    if layout.get("mode") == "zero_intrusion" and is_forced_protected_zero_intrusion(
        inside.as_posix(), path
    ):
        return None
    if layout.get("inside_project_root"):
        current = root
        for part in rel.parts:
            if _is_reparse_or_link(current := current / part):
                return None
    else:
        runtime_root = Path(layout["runtime_root"])
        if _is_reparse_or_link(runtime_root):
            return None
        current = runtime_root
        for part in inside.parts:
            if _is_reparse_or_link(current := current / part):
                return None
    return path


def _win_long_path(path: Path | str, *, always_prefix: bool = False) -> str:
    if os.name != "nt":
        return str(path)
    raw = os.path.abspath(str(path))
    if raw.startswith("\\\\?\\"):
        return raw
    if not always_prefix and len(raw) < 240:
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


def _on_rm_error(func, path, _exc) -> None:
    long_path = _win_long_path(path, always_prefix=True)
    os.chmod(long_path, stat.S_IWRITE)
    func(long_path)


def _remove_path(path: Path) -> None:
    long_path = _win_long_path(path, always_prefix=True)
    if not os.path.islink(long_path) and os.path.isdir(long_path):
        if sys.version_info >= (3, 12):
            shutil.rmtree(long_path, onexc=_on_rm_error)
        else:
            shutil.rmtree(long_path, onerror=_on_rm_error)
        return
    try:
        os.unlink(long_path)
    except PermissionError:
        os.chmod(long_path, stat.S_IWRITE)
        os.unlink(long_path)


def _is_registered_worktree(root: Path, path: Path) -> bool:
    """`True` when git still lists the path; any git failure stays fail-closed."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=runtime_timeout("GIT_RESOURCE"))
    except (OSError, subprocess.SubprocessError):
        return True
    if done.returncode != 0:
        return True
    target = path.resolve()
    for line in done.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        try:
            if Path(line[len("worktree "):].strip()).resolve() == target:
                return True
        except (OSError, ValueError):
            continue
    return False


def _git_worktree_remove(root: Path, path: Path) -> tuple[bool, str]:
    if not (path / ".git").exists() and not _is_registered_worktree(root, path):
        _remove_path(path)
        return True, "orphan_worktree_dir_removed"

    def run(*args: str) -> int:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=runtime_timeout("GIT_RESOURCE")).returncode

    if run("worktree", "remove", str(path)) != 0:
        return False, "git_worktree_remove_failed"
    if run("worktree", "prune") != 0:
        return True, "git_worktree_removed_prune_failed"
    return True, "git_worktree_removed"


def _finish(state: Mapping, target: Mapping, result: dict, reason: str, *,
            status: str = "skipped") -> dict:
    result.update(status=status, reason=reason)
    _append_journal(state["journal_path"], _journal_record(state["plan"], target, result))
    return result


def _journal_record(plan: Mapping, target: Mapping, result: Mapping) -> dict:
    return {"plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"],
            "entry_id": target["entry_id"], "target_fingerprint": target["target_fingerprint"],
            "status": result["status"], "reason": result["reason"],
            "freed_bytes": int(result.get("freed_bytes") or 0)}


def _append_journal(path: Path, result: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
