"""Layer 6: Declarative CLI wave-manifest validation, honest dry-run, and parallel wave dispatch."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli.dispatch_wave_supervision import (
    _make_runner,
    build_wave_supervision_session,
)
from synodx.interfaces.cli.dispatch_wave_worker import _av_verification_ok
from synodx.interfaces.cli.dispatch_review_metadata import preflight_wave as _preflight_plan_approval
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.ephemeral_worktree import _resolve_git_repo_top
from synodx.orchestration.dispatch.wave_worktree_integrator import (
    WaveWpStopUnprovenError,
    integrate_parallel_worktree_wave,
    validate_wave_work_packages,
)
from synodx.orchestration.dispatch.working_tree_audit import reject_working_tree_output_collision
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.policy.quorum.role_handshake_policy import validate_no_raw_cot_text
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain

WAVE_DISPATCH_MANIFEST_SCHEMA = "wave-dispatch-manifest/1"
WAVE_DISPATCH_DRY_RUN_SCHEMA = "wave-worktree-dry-run/1"
_MAX_WAVE_WORKERS = 16
_MANIFEST_KEYS = frozenset({
    "schema", "work_packages", "max_workers", "task_id", "stage_id",
    "plan_approval_receipt", "plan_id", "plan_anchor_digest",
})
_WP_KEYS = frozenset({
    "wp_id", "declared_write_set", "task_file", "task_markdown", "task_id", "stage_id",
    "verify_cmd", "verifier_id", "exec_roles", "complexity", "author_family", "review_metadata",
})
_VALID_COMPLEXITIES = frozenset({"auto", "simple", "medium", "complex"})
_UNCHECKED_DRY_RUN_GATES = ("executor_quota_and_liveness", "live_scheduler_lease_contention")


def _resolve_confined_file(root: Path, raw_path: object, code: str) -> Path:
    if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
        raise DispatchProfileError(code)
    candidate = Path(str(raw_path).strip())
    target = candidate if candidate.is_absolute() else (root / candidate)
    try:
        reject_reparse_chain(target)
        if is_reparse_point(target) or not target.is_file():
            raise DispatchProfileError(code)
        resolved = target.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise DispatchProfileError(code)
    except (OSError, ValueError) as err:
        raise DispatchProfileError(code) from err
    return resolved


def _read_utf8_confined(path: Path, code: str) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise DispatchProfileError(code) from err
    if not text.strip():
        raise DispatchProfileError(code)
    return text


def resolve_wave_wp_verify_cmd(
    item: Mapping,
    approved_verifiers: Mapping[str, str] | None = None,
    *,
    require_approved_verifier: bool = False,
) -> tuple[str, str | None]:
    """Resolve one WP verification command from raw verify_cmd or project-config verifier_id."""
    has_cmd = item.get("verify_cmd") is not None
    has_vid = item.get("verifier_id") is not None
    if has_cmd and has_vid:
        raise DispatchProfileError("invalid_wave_manifest")
    if not has_cmd and not has_vid:
        raise DispatchProfileError("wave_wp_verify_cmd_required")
    if has_cmd:
        if require_approved_verifier:
            raise DispatchProfileError("wave_raw_verify_cmd_forbidden")
        raw_cmd = item.get("verify_cmd")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            raise DispatchProfileError("wave_wp_verify_cmd_required")
        return raw_cmd.strip(), None
    raw_vid = item.get("verifier_id")
    if not isinstance(raw_vid, str) or not raw_vid.strip():
        raise DispatchProfileError("unknown_approved_verifier")
    vid = raw_vid.strip()
    reg = approved_verifiers if isinstance(approved_verifiers, Mapping) else {}
    resolved = reg.get(vid)
    if not isinstance(resolved, str) or not resolved.strip():
        raise DispatchProfileError("unknown_approved_verifier")
    return resolved.strip(), vid


def _validate_single_wp_spec(
    root: Path, item: object, *,
    approved_verifiers: Mapping[str, str] | None = None,
    require_approved_verifier: bool = False,
) -> dict:
    if not isinstance(item, Mapping) or (set(item) - _WP_KEYS):
        raise DispatchProfileError("invalid_wave_manifest")
    verify_cmd, verifier_id = resolve_wave_wp_verify_cmd(
        item, approved_verifiers, require_approved_verifier=require_approved_verifier,
    )
    has_file = item.get("task_file") is not None
    has_md = item.get("task_markdown") is not None
    if has_file == has_md:
        raise DispatchProfileError("invalid_wave_manifest")
    task_file: Path | None = None
    task_markdown: str | None = None
    if "review_metadata" in item and not isinstance(item["review_metadata"], Mapping):
        raise DispatchProfileError("invalid_review_metadata")
    if has_file:
        task_file = _resolve_confined_file(root, item["task_file"], "invalid_wave_task_file")
        _read_utf8_confined(task_file, "invalid_wave_task_file")
    else:
        raw_md = item["task_markdown"]
        if not isinstance(raw_md, str) or not raw_md.strip():
            raise DispatchProfileError("invalid_wave_manifest")
        validate_no_raw_cot_text(raw_md, "task_markdown")
        task_markdown = raw_md
    exec_roles = item.get("exec_roles", "auto")
    if not isinstance(exec_roles, str) or not exec_roles.strip():
        raise DispatchProfileError("invalid_wave_manifest")
    complexity = item.get("complexity", "auto")
    if not isinstance(complexity, str) or complexity not in _VALID_COMPLEXITIES:
        raise DispatchProfileError("invalid_wave_manifest")
    authors = item.get("author_family", [])
    if not isinstance(authors, list) or not all(isinstance(a, str) and a.strip() for a in authors):
        raise DispatchProfileError("invalid_wave_manifest")
    for key in ("task_id", "stage_id"):
        if (val := item.get(key)) is not None and (not isinstance(val, str) or not val.strip()):
            raise DispatchProfileError("invalid_wave_manifest")
    return {
        "wp_id": item.get("wp_id"), "review_metadata": item.get("review_metadata"),
        "task_id": item["task_id"].strip() if isinstance(item.get("task_id"), str) else None,
        "stage_id": item["stage_id"].strip() if isinstance(item.get("stage_id"), str) else None,
        "declared_write_set": item.get("declared_write_set"),
        "task_file": task_file,
        "task_markdown": task_markdown,
        "verify_cmd": verify_cmd,
        "verifier_id": verifier_id,
        "exec_roles": exec_roles.strip(),
        "complexity": complexity,
        "author_family": [a.strip() for a in authors],
    }


def validate_wave_dispatch_manifest(
    project_root: Path | str,
    manifest: Mapping,
    *,
    max_workers_override: int | None = None,
    approved_verifiers: Mapping[str, str] | None = None,
    require_approved_verifier: bool = False,
) -> dict:
    """Validate closed wave manifest schema, file confinement, and upfront pairwise disjointness."""
    root = Path(project_root).resolve()
    if not isinstance(manifest, Mapping) or (set(manifest) - _MANIFEST_KEYS):
        raise DispatchProfileError("invalid_wave_manifest")
    if manifest.get("schema") != WAVE_DISPATCH_MANIFEST_SCHEMA:
        raise DispatchProfileError("invalid_wave_manifest")
    raw_mw = max_workers_override if max_workers_override is not None else manifest.get("max_workers", 4)
    if type(raw_mw) is not int or not (1 <= raw_mw <= _MAX_WAVE_WORKERS):
        raise DispatchProfileError("invalid_wave_max_workers")
    raw_wps = manifest.get("work_packages")
    if not isinstance(raw_wps, list) or not raw_wps:
        raise DispatchProfileError("invalid_wave_manifest")
    parsed_wps = [
        _validate_single_wp_spec(
            root, item, approved_verifiers=approved_verifiers,
            require_approved_verifier=require_approved_verifier,
        )
        for item in raw_wps
    ]
    noop = lambda *_a: None
    normalized, union_ws = validate_wave_work_packages(
        [{**wp, "runner": noop} for wp in parsed_wps], max_workers=raw_mw,
    )
    by_id = {wp["wp_id"]: wp for wp in parsed_wps}
    ordered_wps = [{**by_id[wp_id], "declared_write_set": list(ws)} for wp_id, ws, _ in normalized]
    plan_receipt_raw = manifest.get("plan_approval_receipt")
    plan_receipt = (
        _resolve_confined_file(root, plan_receipt_raw, "plan_receipt_missing")
        if plan_receipt_raw is not None else None
    )
    for key in ("plan_id", "plan_anchor_digest", "task_id", "stage_id"):
        val = manifest.get(key)
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise DispatchProfileError("invalid_wave_manifest")
    meta_tids = {w["review_metadata"]["task_id"] for w in ordered_wps if isinstance(w.get("review_metadata"), Mapping) and w["review_metadata"].get("task_id")}
    top_tid = manifest["task_id"].strip() if isinstance(manifest.get("task_id"), str) else (next(iter(meta_tids)) if len(meta_tids) == 1 else None)
    return {
        "schema": WAVE_DISPATCH_MANIFEST_SCHEMA, "max_workers": raw_mw, "work_packages": ordered_wps, "union_write_set": union_ws,
        "plan_approval_receipt": plan_receipt, "plan_id": manifest.get("plan_id"), "plan_anchor_digest": manifest.get("plan_anchor_digest"),
        "task_id": top_tid, "stage_id": manifest["stage_id"].strip() if isinstance(manifest.get("stage_id"), str) else None,
    }


def _load_manifest_file(root: Path, raw_path: Path | str) -> dict:
    resolved = _resolve_confined_file(root, raw_path, "invalid_wave_manifest_path")
    try:
        loaded = json.loads(_read_utf8_confined(resolved, "invalid_wave_manifest"))
    except json.JSONDecodeError as err:
        raise DispatchProfileError("invalid_wave_manifest") from err
    if not isinstance(loaded, Mapping):
        raise DispatchProfileError("invalid_wave_manifest")
    return dict(loaded)


def _load_effective_for_wave(root: Path, global_path: Path | None, project_path: Path | None) -> dict:
    repo_top, _ = _resolve_git_repo_top(root)
    cfg_kw = {"global_config_path": global_path, "project_config_path": project_path}
    try:
        eff = load_effective_config(repo_top, **cfg_kw)["effective"]
        if eff.get("mode") == "active" and root.resolve() != repo_top.resolve() and (
            project_path is not None or (root / ".synodx" / "project-config.json").is_file()
        ):
            eff = load_effective_config(root, **cfg_kw)["effective"]
        return eff
    except (DispatchProfileError, LayeredConfigError, OSError, ValueError) as err:
        raise DispatchProfileError("config_unavailable") from err


def _check_wp_receipt_admissible(receipt, code: int, wp_args) -> str | None:
    if not isinstance(receipt, Mapping):
        return "wave_wp_dispatch_failed"
    execution = receipt.get("execution")
    if receipt.get("status") == "hold" or execution is None or (isinstance(execution, Mapping) and execution.get("started") is False):
        return "wave_wp_dispatch_failed"
    if not isinstance(execution, Mapping):
        return "wave_wp_dispatch_failed"
    if execution.get("qualified_stop_proven") is not True:
        raise WaveWpStopUnprovenError("wave_wp_stop_unproven")
    if code != 0 or receipt.get("status") != "dispatched":
        return "wave_wp_dispatch_failed"
    exit_code = execution.get("exit_code")
    if type(exit_code) is not int or exit_code != 0 or execution.get("semantic_state") != "ok":
        return "wave_wp_dispatch_failed"
    claim_check = receipt.get("execution_claim_check")
    if isinstance(claim_check, Mapping) and claim_check.get("enabled") is True:
        if claim_check.get("matched") is not True:
            return "wave_wp_claim_mismatch"
        sel_role = claim_check.get("selected_role")
        if sel_role is not None and execution.get("ran_seat_role") != sel_role:
            return "wave_wp_claim_mismatch"
    if not isinstance(receipt.get("verification"), Mapping):
        return "ephemeral_worktree_verification_required"
    if not _av_verification_ok(receipt, wp_args):
        return "ephemeral_worktree_verification_failed"
    return None


def _build_wp_dispatch_args(root: Path, base_args, wp: Mapping, sandbox_root: Path,
                            task_file: Path, parent_lease_id: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        project_root=root,
        global_config_path=getattr(base_args, "global_config_path", None),
        policy=getattr(base_args, "policy", None),
        task_file=task_file, plan_draft=False, inline_file=[], trellis_task=None,
        exec_roles=wp["exec_roles"], expected_exec_profile=None, expected_exec_role=None,
        audit_roles=None, author_family=list(wp["author_family"]),
        executors=getattr(base_args, "executors", None),
        quota_evidence=getattr(base_args, "quota_evidence", None),
        refresh_stale=bool(getattr(base_args, "refresh_stale", False)),
        evidence_ttl_seconds=getattr(base_args, "evidence_ttl_seconds", None),
        max_credit_multiplier=getattr(base_args, "max_credit_multiplier", None),
        now_ts=getattr(base_args, "now_ts", None), output=None, receipt=None,
        prior_pool_usage=None, no_record_usage=bool(getattr(base_args, "no_record_usage", False)),
        sync_matrix=bool(getattr(base_args, "sync_matrix", False)),
        complexity=wp["complexity"], auto_escalate=getattr(base_args, "auto_escalate", None),
        work_workspace=sandbox_root, ephemeral_worktree=False,
        working_tree=False, working_tree_audit=False,
        review_scope=getattr(base_args, "review_scope", "major"),
        verify_cmd=wp["verify_cmd"], commit_work=False, commit_message=None,
        anchor_id=getattr(base_args, "anchor_id", None),
        probe_budget=getattr(base_args, "probe_budget", None),
        probe_all_pools=bool(getattr(base_args, "probe_all_pools", False)),
        audit_exec_seat=None, audit_seat_pool=None, audit_seat_model=None,
        audit_purpose="general", context_mode=None, author_receipt=[],
        exclude_family=[], formal_seat_family=[], base_commit=None, sibling_output=[],
        require_readonly_repo=False, require_sensitive_read_isolation=False,
        raw_output=None, advisory_bridge_raw=None, host_attestation_ref=None,
        host_attestation_proof=None, wp_audit_receipt=None, wp_id=wp["wp_id"],
        write_set=list(wp["declared_write_set"]), _structured_write_set=True,
        slice_id=getattr(base_args, "slice_id", None), code_anchor=None,
        plan_id=getattr(base_args, "plan_id", None),
        review_metadata=wp.get("review_metadata"),
        _review_scope_explicit=bool(getattr(base_args, "_review_scope_explicit", False)),
        plan_anchor_digest=getattr(base_args, "plan_anchor_digest", None),
        plan_approval_receipt=getattr(base_args, "plan_approval_receipt", None),
        task_title=None, wp_title=None, slice_title=None, _parent_scheduler_lease_id=parent_lease_id,
        task_id=wp.get("task_id") or (wp.get("review_metadata") or {}).get("task_id") or getattr(base_args, "task_id", None),
        stage_id=wp.get("stage_id") or (wp.get("review_metadata") or {}).get("stage_id") or getattr(base_args, "stage_id", None),
    )


def run_wave_manifest_dispatch(
    args, *, dispatch_fn: Callable | None = None,
    manifest_override: Mapping | None = None, require_approved_verifier: bool = False,
) -> tuple[dict, int]:
    """Execute or dry-run a declarative wave manifest through Layer 4 atomic wave integration."""
    root = Path(getattr(args, "project_root", ".") or ".").resolve()
    global_path = getattr(args, "global_config_path", None)
    project_path = getattr(args, "policy", None)
    dry_run = bool(getattr(args, "wave_dry_run", False))
    manifest = dict(manifest_override) if manifest_override is not None else _load_manifest_file(root, getattr(args, "wave_manifest"))
    effective = _load_effective_for_wave(root, global_path, project_path)
    spec = validate_wave_dispatch_manifest(
        root, manifest, max_workers_override=getattr(args, "wave_max_workers", None),
        approved_verifiers=effective.get("approved_verifiers"),
        require_approved_verifier=require_approved_verifier,
    )
    if not dry_run:
        reject_working_tree_output_collision(root, spec["union_write_set"], getattr(args, "receipt", None), getattr(args, "output", None))
    if effective.get("mode") != "active":
        return {"schema": WAVE_DISPATCH_DRY_RUN_SCHEMA if dry_run else "wave-worktree-integration/1",
                "ok": False, "applied": False, "dry_run": dry_run, "status": "hold", "code": "project_observe_only",
                "project_root": str(root), "wp_count": len(spec["work_packages"])}, 1
    if (plan_hold := _preflight_plan_approval(root, args, spec, effective)) is not None:
        return {"schema": WAVE_DISPATCH_DRY_RUN_SCHEMA if dry_run else "wave-worktree-integration/1",
                "ok": False, "applied": False, "dry_run": dry_run, "status": "hold",
                "code": str(plan_hold.get("code") or "plan_review_not_approved"),
                "hold": plan_hold, "project_root": str(root), "wp_count": len(spec["work_packages"])}, 1
    if dry_run:
        return {
            "schema": WAVE_DISPATCH_DRY_RUN_SCHEMA, "ok": True, "applied": False, "dry_run": True,
            "status": "dry_run_ok", "code": "ok", "project_root": str(root), "mode_active": True,
            "wp_count": len(spec["work_packages"]), "max_workers": spec["max_workers"],
            "union_write_set": list(spec["union_write_set"]),
            "unchecked_runtime_gates": list(_UNCHECKED_DRY_RUN_GATES),
            "work_packages": [
                {"wp_id": wp["wp_id"], "declared_write_set": wp["declared_write_set"],
                 **({"review_route": wp["review_route"]} if "review_route" in wp else {})}
                for wp in spec["work_packages"]
            ],
        }, 0
    # The child must use the exact binding validated from the manifest, including receipt-only CLI calls.
    args = SimpleNamespace(**vars(args))
    for key in ("plan_id", "plan_anchor_digest", "plan_approval_receipt", "task_id", "stage_id"):
        if not getattr(args, key, None):
            setattr(args, key, spec.get(key))
    if dispatch_fn is None:
        from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_core import _dispatch as dispatch_fn
    return _execute_manifest_wave(root, args, spec, effective, dispatch_fn, global_path, project_path)


def _execute_manifest_wave(root, args, spec, effective, dispatch_fn, global_path, project_path):
    from synodx.interfaces.cli.dispatch_wave_handoff import prepare_handoff, _accepts_pre_harvest_check
    handoff = prepare_handoff(root, args, spec, effective, _read_utf8_confined)
    meta_lock, dispatch_meta, lease_box = threading.Lock(), {}, {"lease_id": None}
    supervision = build_wave_supervision_session(
        root, effective, spec, global_config_path=global_path,
    )
    built = [
        {
            "wp_id": wp["wp_id"],
            "declared_write_set": wp["declared_write_set"],
            "runner": _make_runner(
                wp, root=root, args=args, dispatch_fn=dispatch_fn, lease_box=lease_box,
                meta_lock=meta_lock, dispatch_meta=dispatch_meta,
                admissible_check=_check_wp_receipt_admissible,
                build_args=_build_wp_dispatch_args, supervision=supervision,
            ),
        }
        for wp in spec["work_packages"]
    ]
    integrate_kwargs = {
        "max_workers": spec["max_workers"],
        "global_config_path": global_path,
        "project_config_path": project_path,
        "lease_observer": lambda lid: lease_box.__setitem__("lease_id", lid),
    }
    if handoff is not None:
        integrate_kwargs["handoff"] = handoff
    if _accepts_pre_harvest_check(integrate_parallel_worktree_wave):
        integrate_kwargs["pre_harvest_check"] = supervision.pre_harvest_check
    elif supervision.policy is None or supervision.policy["enabled"]:
        raise DispatchProfileError("wave_supervision_barrier_missing")
    result = integrate_parallel_worktree_wave(root, built, **integrate_kwargs)
    if supervision.evidence is not None:
        result["supervision"] = supervision.evidence
    for row in result.get("work_packages") or ():
        route = next((w.get("review_route") for w in spec["work_packages"] if w["wp_id"] == row.get("wp_id")), None)
        if route:
            row["review_route"] = route
        if row.get("wp_id") in dispatch_meta:
            row.update(dispatch_meta[row["wp_id"]])
    return result, (0 if result.get("ok") is True else 1)
