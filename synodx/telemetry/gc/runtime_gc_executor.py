"""Controlled runtime GC: sealed plan, intent, per-target recheck and receipts."""

import json
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from synodx.telemetry.gc.runtime_gc_admission import (
    GcAdmissionError,
    acquire_object_fence,
    create_exclusive,
    release_object_fence,
    release_plan_lock_safe,
    verify_target_gc_admission,
    write_json_atomic,
)
from synodx.policy.lifecycle.runtime_gc_policy import normalize_runtime_gc_policy
from synodx.telemetry.gc.runtime_lifecycle_scanner import (
    compute_entry_fingerprint,
    scan_runtime_lifecycle,
)
from synodx.telemetry.gc.runtime_root_layout import resolve_managed_runtime_layout

from synodx.telemetry.gc.runtime_gc_executor_helpers import (
    RUNTIME_GC_INTENT_SCHEMA,
    RUNTIME_GC_PLAN_SCHEMA,
    RUNTIME_GC_RECEIPT_SCHEMA,
    RuntimeGcExecutionError,
    _PLAN_ID_RE,
    _RECEIPTS_REL,
    _acquire_lock,
    _finish,
    _git_worktree_remove,
    _nested_link,
    _plan_targets,
    _remove_path,
    _safe_target,
    _target,
    compute_plan_digest,
    plan_runtime_gc,
)

from synodx.telemetry.gc import (
    runtime_gc_executor_helpers as _runtime_gc_executor_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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
    layout = resolve_managed_runtime_layout(root)
    receipts = Path(layout["runtime_root"]) / "gc-receipts"
    if layout.get("inside_project_root"):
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
    receipt_dir = Path(resolve_managed_runtime_layout(project_root)["runtime_root"]) / "gc-receipts"
    write_json_atomic(receipt_dir / f"auto-gc-{plan['plan_id']}.json", receipt)
    return {"triggered": True, "reason": "auto_gc_applied", "plan": plan, "receipt": receipt}


install_facade_bridge(__name__, (_runtime_gc_executor_helpers,))
