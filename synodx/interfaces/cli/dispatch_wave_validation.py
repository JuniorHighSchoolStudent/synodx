"""Wave config drift, locking, write-set and launch-guard validation (Layer 6)."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_seats import _ACTIVE_CLAIM_CTX


class WaveConfigDrift(ValueError):
    """Raised when config or executor identity drifts around seat selection.

    It is a public ``ValueError`` subclass so fail-closed callers that already
    catch ``ValueError`` keep working, while callers that need the explicit
    drift contract can catch this type.  The wave is always rejected before any
    real dispatch starts; stale candidates are never re-bound to a new digest.
    """

# Per-orchestrator-instance mutex shared by AA (audit wave) and AW (dispatch
# wave).  Stored on the orchestrator instance so both packages contend on the
# exact same lock without any fallback to a process-global or module-global one.
_WAVE_LOCK_ATTR = "_synodx_wave_lock"


class _WaveLockGuard:
    """Non-blocking instance-level mutex for AA/AW read-write exclusion."""

    def __init__(self, orchestrator):
        self._orchestrator = orchestrator
        self._lock = None

    def __enter__(self):
        orch_dict = getattr(self._orchestrator, "__dict__", None)
        if not isinstance(orch_dict, dict):
            raise ValueError("wave_lock_requires_mutable_orchestrator")
        lock = orch_dict.get(_WAVE_LOCK_ATTR)
        if lock is None:
            new_lock = threading.Lock()
            lock = orch_dict.setdefault(_WAVE_LOCK_ATTR, new_lock)
        if not lock.acquire(blocking=False):
            raise ValueError("wave_busy")
        self._lock = lock
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        return False


def wave_lock(orchestrator):
    """Context manager enforcing AA/AW mutual exclusion on one orchestrator.

    Non-blocking: entering while another holder owns the same orchestrator's
    lock raises ``ValueError("wave_busy")``; the lock is released in ``finally``
    via ``__exit__``.
    """
    return _WaveLockGuard(orchestrator)

_REQUIRED_STAGE_FIELDS = (
    "input_digest",
    "policy_digest",
    "worktree_root",
    "write_set",
    "status",
    "active_claim",
)

_REQUIRED_ARG_ATTRS = (
    "wp_id",
    "work_workspace",
    "task_file",
    "project_root",
    "output",
    "receipt",
    "plan_approval_receipt",
    "plan_id",
    "plan_anchor_digest",
    "policy",
)


from synodx.runtime.io_primitives import (
    sha256_file as _sha256_file,
    sha256_text as _sha256_text,
)


def _is_full_commit(value) -> bool:
    """True when ``value`` is a full 40-hex lowercase git commit id."""
    if not isinstance(value, str) or len(value) != 40:
        return False
    return all(ch in "0123456789abcdef" for ch in value)


def _is_epoch_seconds(value) -> bool:
    """Real numeric second timestamp (booleans are rejected, not accepted)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _git_head_commit(worktree: Path) -> str | None:
    """Read the live full HEAD of ``worktree``; fail closed to ``None``.

    Uses the shared git invocation helper rather than shelling out ad hoc, so
    callers never mistake a 40-hex-shaped string for the commit the worktree
    actually points at.
    """
    from synodx.orchestration.mobile.mobile_task_executor_render import _git_text

    head = _git_text(worktree, ["rev-parse", "HEAD"]).strip().lower()
    return head if _is_full_commit(head) else None


def _atomic_write_new_json(target: Path, payload: Mapping) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes
    raw = dump_json_bytes(dict(payload))
    fd, tmp_name = tempfile.mkstemp(prefix=".receipt_", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(view):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError('short_write_zero_progress')
            written += chunk
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.link(tmp_path, target)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _resolve_wave_stage_write_set(stage_id: str, stage_meta: Mapping, args, root: Path, prompt_text: str, dc_mod, *, effective: Mapping | None = None) -> list[str] | None:
    """Validate and reconcile structured write sets across stage_meta, CLI, Trellis, and prompt."""
    stage_ws = dc_mod._normalize_structured_writeset_list(stage_meta["write_set"]) if "write_set" in stage_meta else None
    cli_ws = dc_mod._parse_cli_write_set(args)
    trellis_ws = dc_mod._precheck_trellis_manifest_write_set(
        root, args, fail_on_malformed=True, effective=effective)
    sources = [s for s in (stage_ws, cli_ws, trellis_ws) if s is not None]
    extracted_ws = set(dc_mod._extract_packaged_write_set(prompt_text))
    if not sources:
        if extracted_ws != set(stage_meta.get("write_set") or ()):
            raise ValueError(f"write_set_mismatch:{stage_id}")
        return None
    if any(set(s) != set(sources[0]) for s in sources[1:]):
        raise ValueError(f"write_set_metadata_conflict:{stage_id}")
    resolved_ws = list(sources[0])
    if extracted_ws and extracted_ws != set(resolved_ws):
        raise ValueError(f"write_set_mismatch:{stage_id}")
    args.write_set = list(resolved_ws)
    return resolved_ws


def _validate_task_and_policy(stage_id: str, stage_meta: Mapping, args, dc_mod) -> tuple[Path, Path, str]:
    task_path = Path(getattr(args, "task_file")).resolve()
    if not task_path.is_file():
        raise ValueError(f"task_file_missing:{stage_id}")
    actual_digest = _sha256_file(task_path)
    expected_digest = stage_meta.get("input_digest")
    if not isinstance(expected_digest, str) or actual_digest != expected_digest:
        raise ValueError(f"input_digest_mismatch:{stage_id}")

    root = Path(getattr(args, "project_root")).resolve()
    ws = Path(getattr(args, "work_workspace")).resolve()
    stage_ws = Path(stage_meta["worktree_root"]).resolve()
    if ws != stage_ws:
        raise ValueError(f"worktree_mismatch:{stage_id}")

    prompt_text = task_path.read_text(encoding="utf-8")
    cfg_view = dc_mod._config_view_for_args(root, args)
    effective_cfg = cfg_view.get("effective") if isinstance(cfg_view, Mapping) else None
    resolved_ws = _resolve_wave_stage_write_set(
        stage_id, stage_meta, args, root, prompt_text, dc_mod, effective=effective_cfg
    )
    policy_digest = dc_mod.compute_effective_governance_policy_digest(effective_cfg)
    if policy_digest != stage_meta.get("policy_digest"):
        raise ValueError(f"policy_digest_mismatch:{stage_id}")

    from synodx.interfaces.cli.dispatch_working_tree_scope import (
        resolve_authoritative_plan_ledger_path,
        resolve_expected_plan_review_policy,
    )
    from synodx.orchestration.plan_review.plan_cross_review_engine import check_plan_approval_gate

    expected_scope, expected_tiers, expected_require_r2, expected_min_seats = resolve_expected_plan_review_policy(
        effective_cfg, resolved_ws, task_trait=stage_meta.get("task_trait"), project_root=root,
    )
    raw_ledger_p = getattr(args, "plan_ledger_path", None)
    explicit_ledger_p = raw_ledger_p if isinstance(raw_ledger_p, (str, Path)) else None
    target_ledger = resolve_authoritative_plan_ledger_path(
        root, explicit_ledger_path=explicit_ledger_p
    )
    gate = check_plan_approval_gate(
        receipt_path=getattr(args, "plan_approval_receipt", None),
        ledger_path=target_ledger,
        require_ledger=True,
        plan_id=getattr(args, "plan_id", None),
        expected_plan_sha256=getattr(args, "plan_anchor_digest", None),
        expected_review_scope=expected_scope,
        expected_audit_role_min_tiers=expected_tiers,
        expected_require_r2=expected_require_r2,
        expected_min_formal_seats=expected_min_seats,
        expected_write_set=resolved_ws,
        effective_config=effective_cfg,
        project_root=root,
    )
    if not (isinstance(gate, Mapping) and gate.get("ok") is True):
        raise ValueError(f"plan_approval_failed:{stage_id}")
    return task_path, root, actual_digest


def _validate_wave_inputs(orchestrator, candidates, requests, policy) -> dict[str, Path]:
    if policy is not None and (not isinstance(policy, Mapping) or "now_ts" in policy):
        raise ValueError("invalid_policy")
    stages = getattr(orchestrator, "_stages", None)
    if not isinstance(stages, Mapping):
        raise ValueError("missing_orchestrator_stages")
    if not isinstance(requests, Mapping):
        raise ValueError("invalid_requests_mapping")
    pending_ids = {sid for sid, meta in stages.items() if isinstance(meta, Mapping) and meta.get("status") == "pending"}
    if set(requests.keys()) != pending_ids:
        raise ValueError("requests_pending_mismatch")

    from synodx.interfaces.cli import dispatch_command as dc_mod

    seen_outputs: set[Path] = set()
    seen_receipts: set[Path] = set()
    resolved_roots: set[Path] = set()
    task_paths: dict[str, Path] = {}

    for sid, args in requests.items():
        if getattr(args, "exec_roles", None) != "auto":
            raise ValueError(f"exec_roles_not_auto:{sid}")
        for attr in _REQUIRED_ARG_ATTRS:
            val = getattr(args, attr, None)
            if val is None or (isinstance(val, str) and not val.strip()):
                raise ValueError(f"missing_arg:{sid}:{attr}")
        if getattr(args, "plan_draft", False) or getattr(args, "audit_exec_seat", None):
            raise ValueError(f"disallowed_mode:{sid}")
        if getattr(args, "expected_exec_profile", None) is not None or getattr(args, "expected_exec_role", None) is not None:
            raise ValueError(f"external_expected_claim_forbidden:{sid}")

        meta = stages[sid]
        for field in _REQUIRED_STAGE_FIELDS:
            if field not in meta:
                raise ValueError(f"missing_stage_field:{sid}:{field}")

        task_path, root, _digest = _validate_task_and_policy(sid, meta, args, dc_mod)
        out_path = Path(args.output).resolve()
        rcp_path = Path(args.receipt).resolve()
        if (seen_outputs & {out_path, rcp_path}) or (seen_receipts & {out_path, rcp_path}):
            raise ValueError(f"duplicate_output_or_receipt:{sid}")
        if out_path == rcp_path or out_path == task_path or rcp_path == task_path:
            raise ValueError(f"path_collision:{sid}")
        if out_path.exists() or rcp_path.exists():
            raise ValueError(f"output_or_receipt_exists:{sid}")
        seen_outputs.add(out_path)
        seen_receipts.add(rcp_path)
        resolved_roots.add(root)
        task_paths[sid] = task_path

    if len(resolved_roots) > 1:
        raise ValueError("project_root_mismatch")
    return task_paths


def guard_launch(args) -> None:
    """Verify active claim fencing token, stage invariants, and plan/policy binding."""
    ctx = _ACTIVE_CLAIM_CTX.get()
    if ctx is None:
        return
    orch, sid, claim = ctx
    meta = (getattr(orch, "_stages", None) or {}).get(sid)
    if not isinstance(meta, Mapping):
        raise ValueError(f"stage_missing:{sid}")
    active_claim = meta.get("active_claim")
    if not isinstance(active_claim, Mapping) or not isinstance(claim, Mapping):
        raise ValueError(f"missing_active_claim:{sid}")
    token = orch.fencing.active_token(sid)
    expected_token = (claim.get("claim_id"), claim.get("epoch"))
    if not isinstance(token, tuple) or len(token) != 2 or token != expected_token:
        raise ValueError(f"fencing_token_mismatch:{sid}")
    if active_claim.get("claim_id") != claim.get("claim_id") or active_claim.get("epoch") != claim.get("epoch"):
        raise ValueError(f"active_claim_mismatch:{sid}")
    from synodx.interfaces.cli import dispatch_command as dc_mod
    _validate_task_and_policy(sid, meta, args, dc_mod)
    dc_mod._validate_execution_claim_args(args)
