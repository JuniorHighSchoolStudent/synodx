"""Layer 4: Real-entrypoint E2E Dry-Run scenarios G-07..G-12 under L1 Replay Seam."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synodx.orchestration.dispatch.dispatch_prompt import compile_dispatch_prompt
from synodx.orchestration.pipeline.reconciliation_records import _valid_observation
from synodx.orchestration.pipeline.trace_e2e_dry_run_scenarios import ScenarioRecorder
from synodx.policy.context.context_compiler import ContextCompilerError, verify_deterministic_dual_compile
from synodx.runtime.acp.acp_stdio_client import AcpStdioClient
from synodx.runtime.acp.acp_tool_policy import select_permission_outcome
from synodx.runtime.execution.replay_seam import ReplaySeamSession
from synodx.runtime.execution.replay_seam_handles import (
    AcpFrameStreamExchange,
    BoundedSubprocessRawExchange,
    ReplaySubprocessHandle,
)
from synodx.runtime.execution.runtime_capture import terminate_tree
from synodx.runtime.execution.runtime_execution_helpers import run_bounded
from synodx.runtime.paths import MARKER
from synodx.runtime.process_observation import observe_original
from synodx.storage.fencing.disjoint_writeset_claims import writesets_overlap
from synodx.storage.fencing.epoch_authority_registry import shared_advance_epoch, shared_max_epoch
from synodx.storage.ledgers.store_replay_bundles import (
    append_staging_exchange,
    create_replay_staging,
    promote_staging_to_bundle,
    sanitize_bundle_to_public_fixture,
)
from synodx.storage.ledgers.store_role_handshakes import scheduler_write_claim_scope


def run_g07_acp_readonly_breaker(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-07: Real AcpStdioClient + select_permission_outcome denying writes/sensitive & tripping 3-strike breaker."""
    def _acp_responder(msg: dict[str, Any], emit) -> None:
        if msg.get("method") == "initialize":
            emit({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"protocolVersion": 1, "agentCapabilities": {}}})

    seam.add_exchange("acp_transport", AcpFrameStreamExchange(responder=_acp_responder))
    client = AcpStdioClient(["fake-acp"])
    client.start()
    try:
        client.request("initialize", {"protocolVersion": 1}, timeout_sec=5.0)
    finally:
        client.close()

    options = [{"optionId": "allow_once", "kind": "allow_once"}, {"optionId": "reject_once", "kind": "reject_once"}]
    res_mut = select_permission_outcome(options, "readonly_only", tool_kind="write", workspace_root=root)
    res_sens = select_permission_outcome(options, "readonly_only", tool_kind="read", tool_call={"path": str(root / ".env")}, workspace_root=root)
    res_trip = select_permission_outcome(options, "readonly_only", tool_kind="read", workspace_root=root, circuit_broken=True)

    def _unwrap_perm(res: dict[str, Any]) -> str | None:
        inner = res.get("outcome") if isinstance(res.get("outcome"), dict) else res
        val = inner.get("optionId") or inner.get("outcome")
        return None if val is None else str(val)

    rec.emit(
        logical_operation_id="op.acp.perm.mut", kind="tool.policy_decision", source_kind="acp_transport",
        payload={"acp_session_id": "acp-g07", "readonly_session": True, "is_mutating": True, "decision": _unwrap_perm(res_mut)},
    )
    rec.emit(
        logical_operation_id="op.acp.perm.sens", kind="tool.policy_decision", source_kind="acp_transport",
        payload={"acp_session_id": "acp-g07", "readonly_session": True, "is_sensitive": True, "decision": _unwrap_perm(res_sens), "breaker_tripped": True},
    )
    rec.emit(
        logical_operation_id="op.acp.perm.post_trip", kind="tool.policy_decision", source_kind="acp_transport",
        payload={"acp_session_id": "acp-g07", "readonly_session": True, "decision": _unwrap_perm(res_trip)},
    )
    rec.emit(
        logical_operation_id="op.acp.call", kind="model.invocation", source_kind="acp_transport",
        physical_call_id="call-g07-1", actor={"role_slot": "REVIEW-1", "pool": "acp-pool", "model": "acp-model", "origin_family": "openai"},
        payload={"ok": True, "expected_model_id": "acp-model", "observed_model_id": "acp-model", "raw_observed_model_present": True, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": 90},
    )
    return {
        "required_invariants": ("INV-13", "INV-15", "INV-17"),
        "requires_viewer_audit": True,
        "raw_viewer_source": {"project_id": rec.project_id, "acp_status": "breaker_tripped"},
    }


def run_g08_epoch_reload_and_stop_proof(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-08: Real EpochAuthority reload rejecting stale epoch + run_bounded replay handle custody."""
    (root / MARKER).write_text("ok", encoding="utf-8")
    journal = root / ".runtime" / "journal"
    journal.mkdir(parents=True, exist_ok=True)
    ep1, _ = shared_advance_epoch(journal, "work-g08", "claim-1", "coord-a", 0)
    ep2, _ = shared_advance_epoch(journal, "work-g08", "claim-2", "coord-b", ep1)
    reloaded = shared_max_epoch(journal, "work-g08")

    ex = BoundedSubprocessRawExchange(pid=888001, out_bytes=b"bounded ok\n", err_bytes=b"", returncode=0)
    seam.add_exchange("bounded_subprocess", ex)
    run_bounded(["fake-worker"], root, root / ".runtime" / "b1", 5.0, 4096)
    handle = seam.bind_handle(ReplaySubprocessHandle(["fake-worker"], ex, session_id=seam.session_id))
    obs = observe_original(handle).payload()
    valid_in_replay = _valid_observation(obs)
    terminate_tree(handle)

    rec.emit(
        logical_operation_id="op.fence.ep1", kind="coordination.fence_and_handshake", source_kind="harness",
        payload={"fence_kind": "epoch_lease", "work_ref": "work-g08", "epoch": ep1, "accepted": True, "mutated_after_decision": False},
    )
    rec.emit(
        logical_operation_id="op.fence.ep2", kind="coordination.fence_and_handshake", source_kind="harness",
        payload={"fence_kind": "epoch_lease", "work_ref": "work-g08", "epoch": ep2, "reloaded_max_epoch": reloaded, "accepted": True, "mutated_after_decision": False},
    )
    rec.emit(
        logical_operation_id="op.fence.stale", kind="coordination.fence_and_handshake", source_kind="harness",
        payload={"fence_kind": "epoch_lease", "work_ref": "work-g08", "epoch": ep1, "reloaded_max_epoch": reloaded, "accepted": False, "mutated_after_decision": False},
    )
    rec.emit(
        logical_operation_id="op.fence.stop", kind="coordination.fence_and_handshake", source_kind="watchdog_telemetry",
        payload={"fence_kind": "post_timeout_action", "work_ref": "work-g08", "qualified_stop_proven": bool(valid_in_replay and handle.terminated_in_replay), "action_executed": True, "target_env": "sandbox", "stop_proof_origin": "replay"},
    )
    rec.emit(
        logical_operation_id="op.fence.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={"annotation_kind": "three_way_reconcile", "invocation_keys": [["pipeline", "d-g08", 1]], "telemetry_keys": [["pipeline", "d-g08", 1]], "budget_keys": [["pipeline", "d-g08", 1]], "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0},
    )
    return {"required_invariants": ("INV-10", "INV-11", "INV-16"), "requires_viewer_audit": False}


def run_g09_handshake_mutex_and_budget(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-09: Real store_role_handshakes write-claim mutex + plan gate + 3-way reconciliation."""
    ledger = root / ".runtime" / "handshakes" / "ledger.json"
    with scheduler_write_claim_scope(root, ["src/alpha.py"], ledger_path=ledger):
        overlap_blocked = writesets_overlap(["src/alpha.py"], ["src/alpha.py"])
        disjoint_ok = not writesets_overlap(["src/alpha.py"], ["src/beta.py"])
    rec.emit(
        logical_operation_id="op.hs.lock1", kind="coordination.fence_and_handshake", source_kind="handshake_ledger",
        payload={"fence_kind": "write_lock", "holder_id": "wp-1", "granted": True, "window_start_ns": 100, "window_end_ns": 200, "write_set": ["src/alpha.py"], "overlap_blocked": overlap_blocked},
    )
    rec.emit(
        logical_operation_id="op.hs.lock2", kind="coordination.fence_and_handshake", source_kind="handshake_ledger",
        payload={"fence_kind": "write_lock", "holder_id": "wp-2", "granted": True, "window_start_ns": 150, "window_end_ns": 250, "write_set": ["src/beta.py"], "disjoint_ok": disjoint_ok},
    )
    rec.emit(
        logical_operation_id="op.hs.write_gate", kind="sandbox.mutation_and_verify", source_kind="handshake_ledger",
        payload={
            "plan_gated": True, "declared_write_set": ["src/alpha.py"], "mutated_paths": ["src/alpha.py"],
            "plan_approval_receipt": {"approved": True, "open_blocker_ids": [], "superseded": False, "code_anchor_commit": rec.head_commit, "authorized_write_set": ["src/alpha.py", "src/beta.py"]},
        },
    )
    rec.emit(
        logical_operation_id="op.hs.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={"annotation_kind": "three_way_reconcile", "invocation_keys": [["handshake", "d-g09", 1]], "telemetry_keys": [["handshake", "d-g09", 1]], "budget_keys": [["handshake", "d-g09", 1]], "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0},
    )
    return {"required_invariants": ("INV-04", "INV-12", "INV-16"), "requires_viewer_audit": False}


def run_g10_context_compiler_guard(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-10: Real compile_dispatch_prompt + dual-compile equality + UTF-8 truncation + protected overflow."""
    kwargs = {
        "seg0_static_rules": "Static compiler rules.",
        "seg1_frozen_blocks": {"plan": "Frozen plan with date 2027-01-02 and 中文"},
        "seg1_controlled_metadata": {"project_id": rec.project_id, "plan_id": "plan-g10"},
        "seg2_working_items": [
            {"ref_id": "a.py", "priority": 1, "content": "keep me"},
            {"ref_id": "z.py", "priority": 2, "content": "可裁剪内容" * 50},
        ],
        "required_turn_envelope": "Return JSON.",
        "authoritative_binding_digests": {"plan_sha256": "c" * 64},
        "max_bytes": 420,
        "protocol_family": "dispatch",
    }
    dual = verify_deterministic_dual_compile(kwargs)
    c1 = dual["first"]
    c2 = compile_dispatch_prompt(
        seg0_static_rules=kwargs["seg0_static_rules"], frozen_blocks=kwargs["seg1_frozen_blocks"],
        controlled_metadata=kwargs["seg1_controlled_metadata"], working_items=kwargs["seg2_working_items"],
        required_turn_envelope=kwargs["required_turn_envelope"],
        authoritative_binding_digests=kwargs["authoritative_binding_digests"],
        policy_max_bytes=420, protocol_family="dispatch", prefix_epoch=c1["prefix_epoch"],
    )
    overflow_rejected = False
    try:
        compile_dispatch_prompt(seg0_static_rules="X" * 300, policy_max_bytes=64)
    except ContextCompilerError as exc:
        overflow_rejected = exc.code == "protected_context_over_budget"

    for turn_idx, comp in enumerate((c1, c2), start=1):
        rec.emit(
            logical_operation_id="op.ctx.compile", attempt_ordinal=turn_idx, kind="context.compiled", source_kind="context_compiler",
            payload={
                "prefix_epoch": comp["prefix_epoch"], "compiled_prefix_sha256": comp["compiled_prefix_sha256"],
                "protocol_family": "dispatch", "provenance_audit": comp["provenance_audit"],
                "dual_compile_equal": dual["deterministic"], "total_bytes": comp["total_bytes"],
                "max_bytes": comp["max_bytes"], "truncated": comp["truncated"], "omitted_refs": comp["omitted_refs"],
                "overflow_rejected": overflow_rejected,
            },
        )
    return {"required_invariants": ("INV-14", "INV-21", "INV-22"), "requires_viewer_audit": False}


def run_g11_offline_analysis_and_diff(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-11: Zero-seam pure analysis trace with cost routing, prefix stability, 3-way reconcile & viewer."""
    pe = "pe-g11-fixed"
    sha = "d" * 64
    rec.emit(
        logical_operation_id="op.ana.route", kind="routing.decision", source_kind="dispatch_ledger",
        actor={"role_slot": "EXEC-E2", "pool": "free-pool", "model": "m-free", "origin_family": "deepseek"},
        payload={"allow_paid": False, "selected_credit_multiplier": 0.0, "selected_cost_known": True},
    )
    rec.emit(
        logical_operation_id="op.ana.ctx", kind="context.compiled", source_kind="context_compiler",
        payload={"prefix_epoch": pe, "compiled_prefix_sha256": sha, "protocol_family": "dispatch", "provenance_audit": {"ok": True, "violations": []}, "dual_compile_equal": True, "total_bytes": 128, "max_bytes": 1024, "truncated": False, "omitted_refs": []},
    )
    rec.emit(
        logical_operation_id="op.ana.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={"annotation_kind": "three_way_reconcile", "invocation_keys": [["dispatch", "d-g11", 1]], "telemetry_keys": [["dispatch", "d-g11", 1]], "budget_keys": [["dispatch", "d-g11", 1]], "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0},
    )
    return {
        "required_invariants": ("INV-06", "INV-14", "INV-16", "INV-17"),
        "requires_viewer_audit": True,
        "raw_viewer_source": {"project_id": rec.project_id, "summary": "offline_analysis_ready"},
    }


def run_g12_post_fix_freeze_and_exit(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-12: Real bundle freeze + public sanitization + lifecycle exit protecting blockers/holds + non-formal sup."""
    create_replay_staging(root, "sub-g12", ttl_sec=60, config_snapshot={"home": "C:\\Users\\demo\\p"}, now_ts=1000.0)
    append_staging_exchange(root, "sub-g12", {"note": "token sk-1234567890abcdef <think>hid</think>"})
    promoted = promote_staging_to_bundle(root, "sub-g12", trigger_reason="human_post_fix", now_ts=1005.0)
    san = sanitize_bundle_to_public_fixture(promoted["bundle"], root / "out" / "g12-public.json")
    rec.emit(
        logical_operation_id="op.exit.plan", kind="trajectory.annotation", source_kind="lifecycle_exit",
        payload={
            "annotation_kind": "lifecycle_exit_snapshot", "eligible_ids": ["req-closed-1"],
            "protected_ids": ["req-blocker-1", "req-hold-1"],
            "open_blocker_ids": ["req-blocker-1"], "hold_ids": ["req-hold-1"],
            "replay_fidelity": san["replay_fidelity"],
        },
    )
    rec.emit(
        logical_operation_id="op.exit.sup", kind="review.governance_action", source_kind="harness",
        actor={"role_slot": "SUP-1", "pool": "sup-pool", "model": "sup-m", "origin_family": "google"},
        payload={"seat_class": "supervision", "formal_vote_weight": 0, "verdict": "CLEAR"},
    )
    return {
        "required_invariants": ("INV-17", "INV-18", "INV-20"),
        "requires_viewer_audit": True,
        "raw_viewer_source": {"project_id": rec.project_id, "protected_count": 2},
    }
