"""`gc` subcommand: lifecycle scan/resume, sealed plan and guarded apply."""

import hashlib
import json
import os
from pathlib import Path

from synodx.interfaces.cli.cli_coordination_exit import execute_coordination_exit_subcommand, register_coordination_exit_subcommand
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.telemetry.gc.request_archive_compressor import RequestArchiveCompressionError, apply_request_archive_compression, plan_request_archive_compression, restore_request_archive, verify_request_archives
from synodx.telemetry.gc.runtime_gc_admission import GcAdmissionError, create_verified_runtime_archive
from synodx.telemetry.gc.runtime_gc_executor import RuntimeGcExecutionError, apply_runtime_gc, plan_runtime_gc
from synodx.policy.lifecycle.runtime_gc_policy import RuntimeGcPolicyError, normalize_runtime_gc_policy
from synodx.telemetry.gc.ledger_retention_compactor import CollaborationCompactionError, compact_collaboration_ledgers
from synodx.telemetry.gc.runtime_lifecycle_scanner import scan_runtime_lifecycle
from synodx.telemetry.gc.runtime_root_layout import (
    prune_orphan_ephemeral_worktrees,
    resolve_gc_target_path,
    resolve_managed_runtime_layout,
)
from synodx.storage.ledgers.store_task_resources import (
    normalize_task_resource_id,
    register_task_resource,
)
from synodx.telemetry.gc.worktree_reclaim import (
    prune_reclaimable_external_worktrees,
    reclaim_task_resources,
)


def _common(command) -> None:
    command.add_argument("project_root", type=Path)
    command.add_argument("--base-ref", default="HEAD")
    command.add_argument("--output", type=Path)


def register_gc_subcommand(commands) -> None:
    parser = commands.add_parser("gc")
    actions = parser.add_subparsers(dest="gc_action", required=True)
    for name in ("scan", "resume"):
        _common(actions.add_parser(name))
    plan = actions.add_parser("plan")
    _common(plan)
    plan.add_argument("--retention-days", type=float)
    plan.add_argument("--enable", action="store_true")
    plan.add_argument("--local-only-reason")
    plan.add_argument("--allow-unlinked", action="store_true")
    plan.add_argument("--allow-legacy-unlinked-stores", action="store_true")
    plan.add_argument("--skip-archive-reason")
    archive = actions.add_parser("archive")
    _common(archive)
    archive.add_argument("--entry-id", required=True)
    archive.add_argument("--backup-dir", type=Path)
    apply = actions.add_parser("apply")
    apply.add_argument("project_root", type=Path)
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--expected-digest")
    apply.add_argument("--confirm", action="store_true",
                       help="explicitly authorize deletion without a digest binding")
    apply.add_argument("--receipt", type=Path)
    prune_eph = actions.add_parser("prune-ephemeral")
    _common(prune_eph)
    prune_eph.add_argument("--apply", action="store_true")
    prune_wt = actions.add_parser("prune-worktrees")
    _common(prune_wt)
    prune_wt.add_argument("--apply", action="store_true")
    prune_wt.add_argument("--delete-merged-branches", action="store_true")
    reg = actions.add_parser("register-worktree")
    reg.add_argument("project_root", type=Path)
    reg.add_argument("--task-id", required=True)
    reg.add_argument("--worktree-path", required=True)
    reg.add_argument("--branch")
    reg.add_argument(
        "--kind", choices=["linked_worktree", "ephemeral_worktree", "wave_worktree"],
        default="linked_worktree",
    )
    reg.add_argument("--output", type=Path)
    reclaim_task = actions.add_parser("reclaim-task")
    _common(reclaim_task)
    reclaim_task.add_argument("--task-id")
    reclaim_task.add_argument("--apply", action="store_true")
    reclaim_task.add_argument("--delete-merged-branches", action="store_true")
    compact = actions.add_parser("compact-ledgers")
    compact.add_argument("project_root", type=Path)
    compact.add_argument("--retention-days", type=float, default=7.0)
    compact.add_argument("--apply", action="store_true")
    compact.add_argument("--output", type=Path)
    _register_compress_requests(actions)
    register_coordination_exit_subcommand(actions)


def _register_compress_requests(actions) -> None:
    compress = actions.add_parser("compress-requests")
    sub = compress.add_subparsers(dest="compress_action", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("project_root", type=Path)
    plan.add_argument("--keep-recent", type=int, default=3)
    plan.add_argument("--min-bytes", type=int, default=0)
    plan.add_argument("--request-id", action="append", dest="request_ids")
    plan.add_argument("--output", type=Path)
    apply = sub.add_parser("apply")
    apply.add_argument("project_root", type=Path)
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--expected-digest")
    apply.add_argument("--output", type=Path)
    verify = sub.add_parser("verify")
    verify.add_argument("project_root", type=Path)
    verify.add_argument("--request-id", action="append", dest="request_ids")
    verify.add_argument("--output", type=Path)
    restore = sub.add_parser("restore")
    restore.add_argument("project_root", type=Path)
    restore.add_argument("--request-id", required=True)
    restore.add_argument("--target-dir", type=Path)
    restore.add_argument("--overwrite", action="store_true")
    restore.add_argument("--output", type=Path)


def _emit(value, output: Path | None) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if output is not None:
        Path(output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


def _policy(args):
    view = load_effective_config(Path(args.project_root))
    return view["effective"].get("runtime_gc_policy")


def _scan(args, policy) -> dict:
    return scan_runtime_lifecycle(Path(args.project_root), policy=policy,
                                  base_ref=args.base_ref)


def _archive(root: Path, args, policy) -> dict:
    scan = scan_runtime_lifecycle(root, policy=policy, base_ref=args.base_ref)
    entry = next((item for item in scan["entries"] if item["entry_id"] == args.entry_id), None)
    if entry is None or not entry.get("target_fingerprint"):
        raise RuntimeGcExecutionError("archive_entry_not_found")
    resolved = resolve_gc_target_path(resolve_managed_runtime_layout(root), str(entry["rel_path"]))
    if resolved is None:
        raise RuntimeGcExecutionError("archive_target_unsupported")
    receipt = create_verified_runtime_archive(
        root, entry["entry_id"], resolved[0], entry["target_fingerprint"],
        backup_dir=args.backup_dir, policy=scan["policy"])
    return {"entry_id": entry["entry_id"], "archive_receipt": receipt,
            "backup_dir": str(args.backup_dir) if args.backup_dir else None}


def _plan_policy(args, policy):
    """Explicit opt-ins compose onto the effective policy; unsafe combinations fail closed."""
    if args.retention_days is not None:
        policy = {**(policy or {}), "terminal_retention_days": args.retention_days}
    if args.enable:
        policy = {**(policy or {}), "enabled": True}
    if args.local_only_reason:
        policy = {**(policy or {}), "backup_mode": "local_only_exception",
                  "local_only_reason": args.local_only_reason}
    if args.allow_unlinked:
        policy = {**(policy or {}), "allow_unlinked_runtime_dirs": True}
    if args.allow_legacy_unlinked_stores:
        if not args.allow_unlinked:
            raise RuntimeGcPolicyError("legacy_unlinked_stores_requires_allow_unlinked")
        allowed = normalize_runtime_gc_policy(policy)["allowed_evidence_classes"]
        policy = {**(policy or {}),
                  "allowed_evidence_classes": [*allowed, "legacy_unlinked_store"]}
    if args.skip_archive_reason is not None:
        reason = args.skip_archive_reason.strip()
        if not reason:
            raise RuntimeGcPolicyError("skip_archive_reason_required")
        policy = {**(policy or {}), "require_archive_verification": False,
                  "backup_mode": "local_only_exception", "local_only_reason": reason}
    return policy


def _register_worktree(args) -> dict:
    path = Path(args.worktree_path).resolve(strict=False)
    norm = os.path.normcase(os.fspath(path))
    resource_id = "wt-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    branch = args.branch.strip() if isinstance(getattr(args, "branch", None), str) and args.branch.strip() else None
    row = register_task_resource(
        Path(args.project_root), args.task_id, resource_id=resource_id, kind=args.kind,
        path=path, branch=branch)
    return {
        "schema": "task-resource-registration/1", "ok": True,
        "task_id": normalize_task_resource_id(args.task_id), "resource_id": row["resource_id"],
        "state": row["state"], "resource": row,
    }


def _execute(args, policy):
    root = Path(args.project_root)
    if args.gc_action == "scan":
        return _scan(args, policy)
    if args.gc_action == "resume":
        scan = _scan(args, policy)
        payload = {"resumable_items": scan["resumable_items"],
                   "resumable_count": scan["runtime_health"]["resumable_count"],
                   "runtime_health": scan["runtime_health"]}
        if "external_worktrees" in scan:
            external = list(scan.get("external_worktrees") or [])
            payload.update({
                "external_worktrees": external,
                "external_resumable_worktrees": [
                    item for item in external
                    if item.get("lifecycle_state") in ("resumable_dirty_or_unmerged",
                                                       "unknown_protected")],
                "external_clean_worktrees": [
                    item for item in external
                    if item.get("lifecycle_state") in ("reclaimable_clean_worktree",
                                                       "reclaimable_orphan_ephemeral_worktree",
                                                       "missing_prunable")]})
        return payload
    if args.gc_action == "archive":
        return _archive(root, args, policy)
    if args.gc_action == "prune-ephemeral":
        return prune_orphan_ephemeral_worktrees(root, base_ref=args.base_ref, apply=bool(args.apply))
    if args.gc_action == "prune-worktrees":
        return prune_reclaimable_external_worktrees(
            root, base_ref=args.base_ref, apply=bool(args.apply),
            delete_merged_branches=bool(args.delete_merged_branches))
    if args.gc_action == "register-worktree":
        return _register_worktree(args)
    if args.gc_action == "reclaim-task":
        return reclaim_task_resources(
            root, task_id=args.task_id, base_ref=args.base_ref,
            apply=bool(args.apply), delete_merged_branches=bool(args.delete_merged_branches))
    if args.gc_action == "compact-ledgers":
        return compact_collaboration_ledgers(root, retention_days=args.retention_days, apply=bool(args.apply))
    if args.gc_action == "plan":
        return plan_runtime_gc(root, policy=_plan_policy(args, policy),
                               base_ref=args.base_ref)
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
    authorization = ({"authorized": True, "actor": "cli_gc_apply"}
                     if args.expected_digest or args.confirm else None)
    return apply_runtime_gc(root, plan, expected_plan_digest=args.expected_digest,
                            authorization=authorization, receipt_path=args.receipt)


def _compress_requests(args) -> dict:
    root = Path(args.project_root)
    action = args.compress_action
    if action == "plan":
        return plan_request_archive_compression(
            root, keep_recent=args.keep_recent, min_bytes=args.min_bytes,
            request_ids=args.request_ids)
    if action == "apply":
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
        return apply_request_archive_compression(
            root, plan, expected_plan_digest=args.expected_digest)
    if action == "verify":
        return verify_request_archives(root, request_ids=args.request_ids)
    return restore_request_archive(
        root, args.request_id, target_dir=args.target_dir,
        overwrite=args.overwrite)


def execute_gc_subcommand(args) -> int:
    if getattr(args, "gc_action", None) == "coordination-exit":
        return execute_coordination_exit_subcommand(args)
    output = getattr(args, "output", None)
    is_compress = getattr(args, "gc_action", None) == "compress-requests"
    try:
        result = (_compress_requests(args) if is_compress
                  else _execute(args, _policy(args)))
        _emit(result, output)
        if (is_compress and args.compress_action == "verify"
                and result.get("ok") is False):
            return 2
    except RequestArchiveCompressionError as error:
        _emit({"status": "error", "code": error.code, "message": str(error)}, output)
        return 2
    except (RuntimeGcExecutionError, RuntimeGcPolicyError, LayeredConfigError,
            GcAdmissionError, CollaborationCompactionError, OSError, ValueError) as error:
        code = getattr(error, "code", type(error).__name__)
        _emit({"status": "error", "code": code, "message": str(error)}, output)
        return 2
    return 0
