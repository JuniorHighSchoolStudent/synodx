"""Dispatch wave receipt checks, stage workers and locked wave driver (Layer 6)."""

from __future__ import annotations

import copy
import time
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, wait
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_seats import _ACTIVE_CLAIM_CTX
from synodx.interfaces.cli.dispatch_wave_policy import _PreparedWavePolicy, _filter_cooled_candidates, _strip_engine_owned_kwargs, _validate_prepared_policy_snapshot
from synodx.interfaces.cli.dispatch_wave_validation import _atomic_write_new_json, _git_head_commit, _is_epoch_seconds, _is_full_commit, _sha256_text, _validate_wave_inputs, wave_lock


def _av_verification_ok(receipt, args) -> bool:
    """Validate the AV verification binding for an explicit verify command.

    Historical single-package dispatches carry no ``verify_cmd`` and remain
    unchanged.  When a ``verify_cmd`` is present the author receipt must carry a
    bound top-level ``verification`` dict whose ``status`` is ``passed`` and
    whose ``exit_code`` is zero.  A zero process exit alone never proves the
    tests passed, and a missing artifact, non-zero exit, or a worktree/HEAD/
    command-digest mismatch never passes.
    """
    verify_cmd = getattr(args, "verify_cmd", None)
    if not verify_cmd:
        # Historical dispatches without an explicit verify command keep the
        # legacy receipt protocol and are not gated on this binding.
        return True
    if not isinstance(receipt, Mapping):
        return False
    verification = receipt.get("verification")
    if not isinstance(verification, Mapping):
        return False
    if verification.get("status") != "passed":
        return False
    exit_code = verification.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code != 0:
        return False
    if verification.get("verify_cmd_sha256") != _sha256_text(str(verify_cmd)):
        return False
    work_workspace = getattr(args, "work_workspace", None)
    if work_workspace is None:
        return False
    worktree = Path(work_workspace).resolve()
    expected_ws = str(worktree)
    if verification.get("worktree_root") != expected_ws or not worktree.is_dir():
        return False
    started_at = verification.get("started_at")
    finished_at = verification.get("finished_at")
    if not _is_epoch_seconds(started_at) or not _is_epoch_seconds(finished_at):
        return False
    if started_at > finished_at:
        return False
    claimed_head = verification.get("git_commit")
    # A 40-hex shape alone proves nothing: the bound commit must be the live
    # HEAD of the verified worktree, otherwise a missing/moved tree or a
    # different commit fails closed regardless of the process exit code.
    if not _is_full_commit(claimed_head):
        return False
    actual_head = _git_head_commit(worktree)
    if actual_head is None or claimed_head != actual_head:
        return False
    return True


def _receipt_matches_claim(receipt: Mapping, code: int, claim: Mapping, role: str, profile_id: str, args=None) -> bool:
    if code != 0 or not isinstance(receipt, Mapping):
        return False
    if receipt.get("status") != "dispatched":
        return False
    claim_check = receipt.get("execution_claim_check")
    if not isinstance(claim_check, Mapping) or claim_check.get("matched") is not True:
        return False
    execution = receipt.get("execution")
    if not isinstance(execution, Mapping):
        return False
    if execution.get("qualified_stop_proven") is not True:
        return False
    if execution.get("exit_code") != 0:
        return False
    if args is not None and not _av_verification_ok(receipt, args):
        return False
    return execution.get("ran_seat_role") == role and claim_check.get("selected_profile") in (None, profile_id)


def _can_release(receipt, role: str, profile_id: str) -> bool:
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("status") != "dispatched":
        return False
    claim_check = receipt.get("execution_claim_check")
    if not isinstance(claim_check, Mapping) or claim_check.get("matched") is not True:
        return False
    selected_profile = claim_check.get("selected_profile")
    if selected_profile is not None and selected_profile != profile_id:
        return False
    selected_role = claim_check.get("selected_role")
    if selected_role is not None and selected_role != role:
        return False
    execution = receipt.get("execution")
    if not isinstance(execution, Mapping):
        return False
    if execution.get("qualified_stop_proven") is not True:
        return False
    return execution.get("ran_seat_role") == role


def _is_trusted_unstarted_claim_mismatch(
    receipt: Mapping,
    args,
    claim: Mapping,
    role: str,
    profile_id: str,
    token,
    expected_token,
) -> bool:
    if not isinstance(receipt, Mapping) or not isinstance(claim, Mapping):
        return False
    if receipt.get("schema") != "dispatch-receipt/1":
        return False
    if receipt.get("status") != "hold":
        return False
    hold = receipt.get("hold")
    if not isinstance(hold, Mapping) or hold.get("code") != "execution_claim_mismatch":
        return False
    if receipt.get("started") is True or receipt.get("execution") is not None:
        return False
    claim_check = receipt.get("execution_claim_check")
    if not isinstance(claim_check, Mapping):
        return False
    if claim_check.get("enabled") is not True or claim_check.get("matched") is not False:
        return False
    if claim_check.get("expected_profile") != profile_id or claim_check.get("expected_role") != role:
        return False
    output_val = getattr(args, "output", None)
    if output_val and Path(output_val).exists():
        return False
    if not isinstance(token, tuple) or len(token) != 2 or token != expected_token:
        return False
    if claim.get("claim_id") is None or claim.get("epoch") is None:
        return False
    return True


def _run_stage_worker(orch, sid: str, base_args, item: Mapping) -> dict:
    from synodx.interfaces.cli import dispatch_command as dc_mod

    claim = item["claim"]
    role = item["exec_role"]
    profile_id = item["exec_profile"]["profile_id"]
    args = copy.deepcopy(base_args)
    args.expected_exec_profile = profile_id
    args.expected_exec_role = role
    args.auto_escalate = False
    started_at = int(time.time())
    ctx_token = _ACTIVE_CLAIM_CTX.set((orch, sid, claim))
    try:
        receipt, code = dc_mod._dispatch(args)
        receipt_path = Path(args.receipt)
        if isinstance(receipt, Mapping) and not receipt_path.exists():
            _atomic_write_new_json(receipt_path, receipt)
        verified = _receipt_matches_claim(receipt, code, claim, role, profile_id, args=args)
        finished_at = int(time.time())
        active_token = orch.fencing.active_token(sid) if getattr(orch, "fencing", None) else None
        expected_token = (claim.get("claim_id"), claim.get("epoch")) if isinstance(claim, Mapping) else None
        unstarted_mismatch = (
            isinstance(receipt, Mapping)
            and _is_trusted_unstarted_claim_mismatch(
                receipt, args, claim, role, profile_id, active_token, expected_token
            )
        )
        outcome = {
            "sid": sid,
            "claim": claim,
            "role": role,
            "profile_id": profile_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "receipt": str(args.receipt),
            "code": code,
            "verified": verified,
            "releasable": _can_release(receipt, role, profile_id),
        }
        if unstarted_mismatch:
            outcome["unstarted_claim_mismatch"] = True
            outcome["not_started"] = True
        return outcome
    except Exception as exc:
        return {
            "sid": sid,
            "claim": claim,
            "role": role,
            "profile_id": profile_id,
            "started_at": started_at,
            "finished_at": int(time.time()),
            "receipt": str(getattr(args, "receipt", "")),
            "code": None,
            "verified": False,
            "error": f"{type(exc).__name__}:dispatch_worker_error",
        }
    finally:
        _ACTIVE_CLAIM_CTX.reset(ctx_token)


def run_dispatch_wave(orchestrator, candidates, requests, *, policy=None) -> dict:
    """Coordinate parallel single-package dispatches across pending DAG stages.

    The whole wave runs under the instance-level ``wave_lock`` shared with the
    audit wave (AA); a concurrent holder on the same orchestrator raises
    ``ValueError("wave_busy")`` and the lock is released on every exit path.
    """
    with wave_lock(orchestrator):
        return _run_dispatch_wave_locked(orchestrator, candidates, requests, policy=policy)


def _run_dispatch_wave_locked(orchestrator, candidates, requests, *, policy=None) -> dict:
    _validate_wave_inputs(orchestrator, candidates, requests, policy)
    local_requests = copy.deepcopy(requests)
    policy_kwargs = _strip_engine_owned_kwargs(dict(policy or {}))
    if isinstance(policy, _PreparedWavePolicy):
        deferred_reasons = _validate_prepared_policy_snapshot(
            policy, policy_kwargs, local_requests, candidates
        )
        if deferred_reasons is not None:
            return {"stages": {}, "deferred": deferred_reasons}
    max_workers = int(getattr(orchestrator.claim_manager, "global_max_parallel", 1) or 1)
    results: dict[str, dict] = {}
    deferred: dict[str, str] = {}
    active_futures = {}

    from synodx.interfaces.cli import dispatch_command as dc_mod

    with ContextPropagatingPool(max_workers=max(1, max_workers)) as pool:
        while True:
            wave_now = int(time.time())
            wave_candidates = list(candidates or ())
            if local_requests:
                sample_req = next(iter(local_requests.values()))
                wave_root = Path(getattr(sample_req, "project_root")).resolve()
                active_cooldowns = dc_mod._load_active_cooldowns(wave_root, wave_now)
                wave_candidates = _filter_cooled_candidates(wave_candidates, active_cooldowns)
            wave = orchestrator.dispatch_ready_wave(
                wave_candidates, now_ts=wave_now, **policy_kwargs
            )
            for sid, reason in (wave.get("deferred") or {}).items():
                deferred[sid] = str(reason)
            dispatched = wave.get("dispatched") or ()
            for item in dispatched:
                sid = item["stage_id"]
                deferred.pop(sid, None)
                fut = pool.submit(_run_stage_worker, orchestrator, sid, local_requests[sid], item)
                active_futures[fut] = sid

            if not active_futures:
                break

            done, _ = wait(active_futures.keys(), return_when=FIRST_COMPLETED)
            for fut in done:
                sid = active_futures.pop(fut)
                outcome = fut.result()
                if outcome.get("releasable"):
                    orchestrator.finish_execution_and_verify(
                        sid,
                        verification_passed=bool(outcome.get("verified")),
                        qualified_stop_proven=True,
                        now_ts=outcome["finished_at"],
                    )
                elif outcome.get("unstarted_claim_mismatch") and outcome.get("not_started") is True:
                    orchestrator.finish_execution_and_verify(
                        sid,
                        verification_passed=False,
                        qualified_stop_proven=True,
                        now_ts=outcome["finished_at"],
                    )
                status = orchestrator.stage_status(sid)
                entry = {
                    "claim": outcome["claim"],
                    "role": outcome["role"],
                    "profile_id": outcome["profile_id"],
                    "started_at": outcome["started_at"],
                    "finished_at": outcome["finished_at"],
                    "status": status,
                    "receipt": outcome["receipt"],
                    "code": outcome["code"],
                }
                if outcome.get("unstarted_claim_mismatch") and outcome.get("not_started") is True:
                    entry["not_started"] = True
                    entry["verified"] = False
                if "error" in outcome:
                    entry["error"] = outcome["error"]
                results[sid] = entry

    for sid in results:
        deferred.pop(sid, None)
    return {"stages": results, "deferred": deferred}
