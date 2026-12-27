"""Controlled runtime GC: sealed plan, intent, per-target recheck and receipts."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from .runtime_gc_admission import (
    GcAdmissionError, acquire_object_fence, acquire_plan_lock_safe, create_exclusive,
    release_object_fence, release_plan_lock_safe, verify_target_gc_admission,
    write_json_atomic)
from .runtime_gc_policy import normalize_runtime_gc_policy
from .runtime_lifecycle_scanner import compute_entry_fingerprint, scan_runtime_lifecycle

RUNTIME_GC_PLAN_SCHEMA = "runtime-gc-plan/1"
RUNTIME_GC_INTENT_SCHEMA = "runtime-gc-intent/1"
RUNTIME_GC_RECEIPT_SCHEMA = "runtime-gc-receipt/1"
_RECEIPTS_REL = ("coordination", ".runtime", "gc-receipts")
_TARGET_FIELDS = ("entry_id", "rel_path", "kind", "is_worktree", "size_bytes",
                  "file_count", "lifecycle_state", "gc_reason", "target_fingerprint",
                  "evidence_class")
_GIT_TIMEOUT_SEC = 120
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
    rel = Path(str(target.get("rel_path", "")))
    if rel.is_absolute() or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        return None
    path = root / rel
    try:
        inside = path.relative_to(root / "coordination" / ".runtime")
    except ValueError:
        return None
    if not inside.parts or inside.parts[0] in protected or inside.parts[0] == "gc-receipts":
        return None
    current = root
    for part in ("coordination", ".runtime", *inside.parts):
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
            timeout=_GIT_TIMEOUT_SEC)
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
            encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT_SEC).returncode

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


def _live_entry(root: Path, target: Mapping, state: Mapping):
    scan = scan_runtime_lifecycle(root, policy=state["policy"], now_ts=state["now_ts"],
                                  base_ref=state["base_ref"])
    return next((e for e in scan["entries"] if e["entry_id"] == target.get("entry_id")), None)


def _recheck(root: Path, target: Mapping, state: Mapping, path: Path) -> str | None:
    live = _live_entry(root, target, state)
    if live is None or live.get("gc_eligible") is not True:
        return "recheck_not_eligible"
    if (live.get("rel_path") != target.get("rel_path") or live.get("kind") != target.get("kind")
            or live.get("is_worktree") is not target.get("is_worktree")):
        return "target_identity_changed"
    fingerprint = compute_entry_fingerprint(
        root, target["entry_id"], path, is_worktree=target["is_worktree"],
        head_sha=live.get("worktree_head"))
    if fingerprint != target["target_fingerprint"]:
        return "target_fingerprint_changed"
    if not target.get("is_worktree") and _nested_link(path):
        return "nested_link_detected"
    return None


def _delete_fenced(root: Path, target: Mapping, state: Mapping, result: dict,
                   path: Path) -> dict:
    reason = _recheck(root, target, state, path)
    if reason is not None:
        return _finish(state, target, result, reason)
    ok, admission = verify_target_gc_admission(
        root, target, path, state["policy"], state["now_ts"])
    if not ok:
        return _finish(state, target, result, admission)
    try:
        if target.get("is_worktree"):
            removed, reason = _git_worktree_remove(root, path)
        else:
            _remove_path(path)
            removed, reason = True, "deleted"
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        return _finish(state, target, result, f"delete_failed:{type(error).__name__}",
                       status="failed")
    if not removed:
        return _finish(state, target, result, reason, status="failed")
    result["freed_bytes"] = int(target.get("size_bytes") or 0)
    return _finish(state, target, result, reason, status="deleted")


def _apply_one(root: Path, target: Mapping, state: Mapping) -> dict:
    result = {"entry_id": target.get("entry_id"), "rel_path": target.get("rel_path")}
    path = _safe_target(root, target, state["protected"])
    if path is None:
        return _finish(state, target, result, "path_safety_violation")
    if not path.exists() and not path.is_symlink():
        prior = state["journal"].get(target.get("entry_id"))
        if prior is not None and prior.get("status") == "deleted":
            return {**prior, "recovered_from_journal": True}
        return _finish(state, target, result, "already_missing")
    try:
        fence_path, fence_token = acquire_object_fence(
            root, str(target["rel_path"]), owner_id=f"gc:{state['plan_id']}",
            plan_id=state["plan_id"], plan_digest=state["plan_digest"])
    except GcAdmissionError:
        return _finish(state, target, result, "object_fenced_in_use")
    try:
        return _delete_fenced(root, target, state, result, path)
    finally:
        release_object_fence(fence_path, fence_token)


def _receipt(plan: Mapping, results: list, policy_exceptions: Mapping) -> dict:
    counts = {status: sum(1 for item in results if item["status"] == status)
              for status in ("deleted", "skipped", "failed")}
    return {"schema": RUNTIME_GC_RECEIPT_SCHEMA, "plan_id": plan.get("plan_id"),
            "plan_digest": plan.get("plan_digest"), "applied_at": time.time(),
            "policy_exceptions": dict(policy_exceptions),
            "deleted_count": counts["deleted"], "skipped_count": counts["skipped"],
            "failed_count": counts["failed"], "results": results,
            "freed_bytes": sum(int(item.get("freed_bytes") or 0) for item in results)}


def _read_receipt(path: Path, plan: Mapping) -> dict | None:
    if not path.is_file():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        raise RuntimeGcExecutionError("receipt_unreadable") from None
    if not isinstance(stored, Mapping) or stored.get("plan_digest") != plan.get("plan_digest"):
        raise RuntimeGcExecutionError("receipt_plan_digest_conflict")
    return {**stored, "idempotent_replay": True}


def _read_journal(path: Path, plan: Mapping, targets: list) -> dict:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    wanted = {item["entry_id"]: item["target_fingerprint"] for item in targets}
    records = {}
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if (isinstance(item, Mapping) and item.get("plan_digest") == plan["plan_digest"]
                and wanted.get(item.get("entry_id")) == item.get("target_fingerprint")):
            records[item["entry_id"]] = dict(item)
    return records


def _journal_record(plan: Mapping, target: Mapping, result: Mapping) -> dict:
    return {"plan_id": plan["plan_id"], "plan_digest": plan["plan_digest"],
            "entry_id": target["entry_id"], "target_fingerprint": target["target_fingerprint"],
            "status": result["status"], "reason": result["reason"],
            "freed_bytes": int(result.get("freed_bytes") or 0)}


def _append_journal(path: Path, result: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")


def _guarded(base: Path, name: str) -> Path:
    path = (base / name).resolve()
    if base.resolve() not in path.parents:
        raise RuntimeGcExecutionError("receipt_path_unsafe")
    return path


def _validate_plan(plan: Mapping, project_root: Path, expected: str | None):
    if not isinstance(plan, Mapping) or plan.get("schema") != RUNTIME_GC_PLAN_SCHEMA:
        raise RuntimeGcExecutionError("plan_schema_invalid")
    plan_id = plan.get("plan_id")
    if not isinstance(plan_id, str) or not _PLAN_ID_RE.fullmatch(plan_id):
        raise RuntimeGcExecutionError("plan_id_invalid")
    if compute_plan_digest(plan) != plan.get("plan_digest") or (
            expected is not None and expected != plan.get("plan_digest")):
        raise RuntimeGcExecutionError("plan_digest_mismatch")
    root = Path(project_root).resolve()
    try:
        planned = Path(str(plan.get("project_root"))).resolve()
    except (OSError, ValueError):
        planned = None
    if planned != root:
        raise RuntimeGcExecutionError("plan_project_root_mismatch")
    receipts = root.joinpath(*_RECEIPTS_REL)
    try:
        receipts.resolve().relative_to(root)
    except ValueError:
        raise RuntimeGcExecutionError("receipt_path_unsafe") from None
    return root, receipts


def apply_runtime_gc(project_root: Path, plan: Mapping, *,
                     expected_plan_digest: str | None = None,
                     authorization: Mapping | None = None,
                     now_ts: float | None = None, receipt_path: Path | None = None) -> dict:
    root, receipts = _validate_plan(plan, project_root, expected_plan_digest)
    if not (isinstance(authorization, Mapping) and authorization.get("authorized") is True):
        raise RuntimeGcExecutionError("cleanup_not_authorized")
    targets = _plan_targets(plan)
    plan_id, policy = plan["plan_id"], normalize_runtime_gc_policy(plan.get("policy"))
    policy_exceptions = {"backup_mode": policy["backup_mode"],
                         "require_archive_verification": policy["require_archive_verification"],
                         "local_only_reason": policy["local_only_reason"],
                         "allow_unlinked_runtime_dirs": policy["allow_unlinked_runtime_dirs"],
                         "allowed_evidence_classes": list(policy["allowed_evidence_classes"])}
    receipt_file = _guarded(receipts, f"receipt-{plan_id}.json")
    replay = _read_receipt(receipt_file, plan)
    if replay is not None:
        if receipt_path is not None and Path(receipt_path) != receipt_file:
            write_json_atomic(receipt_path, replay)
        return replay
    lock_path = _guarded(receipts, f"lock-{plan_id}.lock")
    lock_token = _acquire_lock(lock_path, plan)
    try:
        write_json_atomic(_guarded(receipts, f"intent-{plan_id}.json"), {
            "schema": RUNTIME_GC_INTENT_SCHEMA, "plan_id": plan_id,
            "plan_digest": plan["plan_digest"], "policy_exceptions": policy_exceptions,
            "targets": [_target(item) for item in targets]})
        journal_path = _guarded(receipts, f"journal-{plan_id}.jsonl")
        state = {"protected": set(policy["protected_subdirs"]) | {"gc-receipts"},
                 "journal": _read_journal(journal_path, plan, targets),
                 "journal_path": journal_path, "plan": plan, "plan_id": plan_id,
                 "plan_digest": plan["plan_digest"], "policy": policy,
                 "now_ts": time.time() if now_ts is None else float(now_ts),
                 "base_ref": plan.get("base_ref", "HEAD")}
        results = [_apply_one(root, item, state) for item in targets]
        receipt = _receipt(plan, results, policy_exceptions)
        if not create_exclusive(receipt_file, receipt):
            raise RuntimeGcExecutionError("receipt_already_exists")
    finally:
        release_plan_lock_safe(lock_path, lock_token)
    if receipt_path is not None:
        write_json_atomic(receipt_path, receipt)
    return receipt


def maybe_auto_gc_on_terminal(project_root: Path, *, policy: Mapping | None = None,
                              now_ts: float | None = None,
                              base_ref: str = "HEAD") -> dict:
    norm = normalize_runtime_gc_policy(policy)
    if norm["enabled"] is not True or norm["auto_gc_on_terminal"] is not True:
        return {"triggered": False, "reason": "auto_gc_disabled", "plan": None, "receipt": None}
    plan = plan_runtime_gc(project_root, policy=norm, now_ts=now_ts, base_ref=base_ref)
    if not plan["targets"]:
        return {"triggered": False, "reason": "no_reclaimable_targets",
                "plan": plan, "receipt": None}
    receipt = apply_runtime_gc(project_root, plan, now_ts=now_ts,
                               authorization={"authorized": True, "actor": "terminal_auto_gc"})
    write_json_atomic(
        Path(project_root).resolve().joinpath(
            *_RECEIPTS_REL, f"auto-gc-{plan['plan_id']}.json"), receipt)
    return {"triggered": True, "reason": "auto_gc_applied", "plan": plan, "receipt": receipt}
