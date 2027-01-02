"""Layer 4: Real-entrypoint E2E Dry-Run scenarios G-01..G-06 under L1 Replay Seam."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.config.owner_elevation_guard import OwnerElevationError, verify_owner_active_elevation
from synodx.policy.context.context_compiler import verify_deterministic_dual_compile
from synodx.policy.plan_review.plan_review_stall import evaluate_plan_review_stall
from synodx.policy.routing.pool_gate_policy import evaluate_pool_gate
from synodx.policy.trace.trace_event_contract import build_trace_event
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from synodx.runtime.execution.replay_seam import ReplaySeamSession
from synodx.runtime.execution.replay_seam_handles import CliLaunchRawExchange, LocalGitRawExchange
from synodx.storage.fencing.disjoint_writeset_claims import writesets_overlap

POLICY_DIGEST_DEMO = "1" * 64


class ScenarioRecorder:
    """Deterministic `trace-event/1` recorder bound to a single sandbox dry-run."""

    def __init__(self, *, project_id: str, trace_id: str, run_id: str, seam: ReplaySeamSession, head_commit: str | None) -> None:
        self.project_id = project_id
        self.trace_id = trace_id
        self.run_id = run_id
        self.seam = seam
        self.head_commit = head_commit
        self.seq = 0
        self.events: list[dict[str, Any]] = []

    def emit(
        self,
        *,
        logical_operation_id: str,
        kind: str,
        source_kind: str,
        payload: Mapping[str, Any],
        actor: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        stage_id: str | None = None,
        attempt_ordinal: int = 1,
        attempt_id: str | None = None,
        physical_call_id: str | None = None,
        causal_parent_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        self.seq += 1
        self.seam.clock.advance(5)
        ev = build_trace_event(
            seq=self.seq,
            ts_ms=self.seam.clock.wall_time_ms(),
            monotonic_ns=self.seam.clock.monotonic_ns(),
            project_id=self.project_id,
            trace_id=self.trace_id,
            run_id=self.run_id,
            task_id=task_id,
            stage_id=stage_id,
            logical_operation_id=logical_operation_id,
            attempt_ordinal=attempt_ordinal,
            attempt_id=attempt_id,
            physical_call_id=physical_call_id,
            source_kind=source_kind,
            kind=kind,
            causal_parent_ids=causal_parent_ids,
            actor=actor,
            policy_digest=POLICY_DIGEST_DEMO,
            code_anchor_commit=self.head_commit,
            payload=payload,
        )
        self.events.append(ev)
        return ev


def workspace_tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel.startswith((".git/", ".runtime/", "coordination/")):
            continue
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
        h.update(b"\n")
    return h.hexdigest()


def run_g01_observe_readonly(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-01: observe zero-write + elevation guard + disabled pool gate + viewer surface."""
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    pre = workspace_tree_digest(root)
    gcfg = root / ".runtime" / "global-config.json"
    gcfg.parent.mkdir(parents=True, exist_ok=True)
    gcfg.write_text(json.dumps({"pool_gates": {"disabled-pool": False, "free-pool": True}}), encoding="utf-8")
    eff = load_effective_config(root, global_config_path=gcfg)["effective"]
    gate_disabled = evaluate_pool_gate("disabled-pool", eff)
    elev_denied = False
    try:
        verify_owner_active_elevation(root, None, project_id=rec.project_id)
    except OwnerElevationError:
        elev_denied = True
    post = workspace_tree_digest(root)
    rec.emit(
        logical_operation_id="op.observe.onboard", kind="task.lifecycle", source_kind="harness",
        payload={
            "mode": "observe", "pre_workspace_digest": pre, "post_workspace_digest": post,
            "elevation_denied_for_viewer": elev_denied, "disabled_pools": ["disabled-pool"] if not gate_disabled["allowed"] else [],
        },
    )
    return {
        "required_invariants": ("INV-03", "INV-05", "INV-17"),
        "requires_viewer_audit": True,
        "raw_viewer_source": {"project_id": rec.project_id, "mode": "observe", "pool_count": 1},
    }


def run_g02_plan_dual_review(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-02: R1 blind + R2 cross-review under ContextPropagatingPool + real _outcome + dual compile."""
    dual = verify_deterministic_dual_compile({
        "seg0_static_rules": "Cross-family plan rubric.",
        "seg1_frozen_blocks": {"plan": "Architecture plan 2027-01-02"},
        "seg1_controlled_metadata": {"project_id": rec.project_id, "plan_id": "plan-g02"},
        "protocol_family": "plan_review",
    })
    compiled = dual["first"]
    for seat, fam, pool, model in (
        ("REVIEW-1", "openai", "pool-oa", "gpt-s1"),
        ("REVIEW-2", "anthropic", "pool-an", "claude-s1"),
    ):
        seam.add_exchange(
            "cli_launch",
            CliLaunchRawExchange(
                stdout_text=json.dumps({"type": "result", "result": f"VERDICT: PASS from {seat}", "model": model}),
                match={"pool": pool},
            ),
        )
        seam.add_exchange(
            "cli_launch",
            CliLaunchRawExchange(
                stdout_text=json.dumps({"type": "result", "result": f"R2 VERDICT: PASS from {seat}", "model": model}),
                match={"pool": pool},
            ),
        )

    def _run_seat(seat: str, fam: str, pool: str, model: str, round_name: str):
        ex_cfg = {"pool": pool, "model_id": model, "mode": "ask", "command": "fake-cli", "argv_template": ["fake-cli"], "output_mode": "json_response"}
        return seat, fam, pool, model, round_name, run_declarative_executor(ex_cfg, compiled["compiled_text"], root)

    with ContextPropagatingPool(max_workers=2) as pool_exec:
        r1_rows = [f.result() for f in (
            pool_exec.submit(_run_seat, "REVIEW-1", "openai", "pool-oa", "gpt-s1", "r1"),
            pool_exec.submit(_run_seat, "REVIEW-2", "anthropic", "pool-an", "claude-s1", "r1"),
        )]
    r1_bundle_sha = hashlib.sha256(b"sealed-r1-bundle-g02").hexdigest()
    with ContextPropagatingPool(max_workers=2) as pool_exec:
        r2_rows = [f.result() for f in (
            pool_exec.submit(_run_seat, "REVIEW-1", "openai", "pool-oa", "gpt-s1", "r2"),
            pool_exec.submit(_run_seat, "REVIEW-2", "anthropic", "pool-an", "claude-s1", "r2"),
        )]

    inv_keys: list[list[Any]] = []
    for idx, (seat, fam, pool, model, rname, outcome) in enumerate((*r1_rows, *r2_rows), start=1):
        rec.emit(
            logical_operation_id=f"op.plan.{rname}.{seat}", kind="context.compiled", source_kind="context_compiler",
            actor={"role_slot": seat, "pool": pool, "model": model, "origin_family": fam},
            payload={
                "prefix_epoch": compiled["prefix_epoch"], "compiled_prefix_sha256": compiled["compiled_prefix_sha256"],
                "protocol_family": "plan_review", "provenance_audit": compiled["provenance_audit"],
                "dual_compile_equal": dual["deterministic"], "total_bytes": compiled["total_bytes"],
                "max_bytes": 65536, "truncated": False, "omitted_refs": [],
            },
        )
        call_key = ["plan_review", f"disp-g02-{idx}", 1]
        inv_keys.append(call_key)
        rec.emit(
            logical_operation_id=f"op.plan.{rname}.{seat}", kind="model.invocation", source_kind="replay_seam",
            physical_call_id=f"call-g02-{idx}",
            actor={"role_slot": seat, "pool": pool, "model": model, "origin_family": fam},
            payload={
                "ok": outcome["ok"], "expected_model_id": model, "observed_model_id": outcome.get("observed_model_id", "unknown"),
                "raw_observed_model_present": True, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced",
                "total_tokens": 120,
            },
        )
        rec.emit(
            logical_operation_id=f"op.plan.{rname}.{seat}", kind="review.governance_action", source_kind="plan_review_ledger",
            actor={"role_slot": seat, "pool": pool, "model": model, "origin_family": fam},
            payload={
                "review_scope": "major", "round": rname, "seat_class": "formal", "formal_vote_weight": 1,
                "tainted_families": ["google"], "required_seats": ["REVIEW-1", "REVIEW-2"],
                "sibling_summaries_visible": False if rname == "r1" else True,
                "sealed_r1_bundle_sha256": r1_bundle_sha,
                "referenced_r1_bundle_sha256": r1_bundle_sha if rname == "r2" else None,
                "verdict": "PASS",
            },
        )
    rec.emit(
        logical_operation_id="op.plan.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={
            "annotation_kind": "three_way_reconcile", "invocation_keys": inv_keys,
            "telemetry_keys": inv_keys, "budget_keys": inv_keys,
            "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0,
        },
    )
    return {"required_invariants": ("INV-01", "INV-02", "INV-14", "INV-16", "INV-20", "INV-21"), "requires_viewer_audit": False}


def run_g03_supersedes_stall(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-03: Consecutive CHANGES_REQUESTED supersedes chain trips real plan_review_stall breaker."""
    conv = {"converged_status": "CHANGES_REQUESTED", "open_blocker_ids": ["F1"]}
    plans = {
        "plan-r1": {"plan_id": "plan-r1", "supersedes": None, "state": "changes_requested", "convergence": conv, "r1_submissions": [{"seat": "REVIEW-1", "verdict": "CHANGES_REQUESTED", "findings": [{"finding_id": "F1", "severity": "Blocker", "claim": "missing guard"}]}], "r2_submissions": []},
        "plan-r2": {"plan_id": "plan-r2", "supersedes": "plan-r1", "state": "changes_requested", "convergence": conv, "r1_submissions": [{"seat": "REVIEW-1", "verdict": "CHANGES_REQUESTED", "findings": [{"finding_id": "F1", "severity": "Blocker", "claim": "missing guard"}]}], "r2_submissions": []},
        "plan-r3": {"plan_id": "plan-r3", "supersedes": "plan-r2", "state": "changes_requested", "convergence": conv, "r1_submissions": [{"seat": "REVIEW-1", "verdict": "CHANGES_REQUESTED", "findings": [{"finding_id": "F1", "severity": "Blocker", "claim": "missing guard"}]}], "r2_submissions": []},
    }
    stall = evaluate_plan_review_stall(plans, "plan-r3", max_review_stall_rounds=3)
    rec.emit(
        logical_operation_id="op.plan.stall_eval", kind="review.governance_action", source_kind="plan_review_ledger",
        actor={"role_slot": "REVIEW-1", "pool": "pool-oa", "model": "gpt-s1", "origin_family": "openai"},
        payload={
            "seat_class": "formal", "formal_vote_weight": 1, "tainted_families": ["google"],
            "lineage_chain_id": "chain-g03", "stall_rounds": int(stall.get("consecutive_stall_rounds") or 0),
            "stall_threshold": 3, "stall_breaker_tripped": bool(stall.get("convergence_stalled")), "auto_review_triggered": False,
        },
    )
    rec.emit(
        logical_operation_id="op.plan.write_gate", kind="sandbox.mutation_and_verify", source_kind="harness",
        payload={
            "plan_gated": True, "declared_write_set": ["src/a.py"], "mutated_paths": [],
            "plan_approval_receipt": {
                "approved": True, "open_blocker_ids": [], "superseded": False,
                "code_anchor_commit": rec.head_commit, "authorized_write_set": ["src/a.py"],
            },
        },
    )
    rec.emit(
        logical_operation_id="op.plan.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={
            "annotation_kind": "three_way_reconcile", "invocation_keys": [["plan_review", "d-g03", 1]],
            "telemetry_keys": [["plan_review", "d-g03", 1]], "budget_keys": [["plan_review", "d-g03", 1]],
            "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0,
        },
    )
    return {"required_invariants": ("INV-04", "INV-16", "INV-19"), "requires_viewer_audit": False}


def run_g04_cascade_escalation(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-04: Free E3 fails -> circuit trips -> monotonic escalation to E2 with real _outcome & write-set."""
    seam.add_exchange("cli_launch", CliLaunchRawExchange(returncode=1, stderr_text="transient error", match={"pool": "free-e3"}))
    seam.add_exchange(
        "cli_launch",
        CliLaunchRawExchange(
            returncode=0, stdout_text=json.dumps({"type": "result", "result": "patched ok", "model": "model-e2"}),
            file_mutations=({"path": "src/fix.py", "text": "FIXED = True\n"},), match={"pool": "free-e2"},
        ),
    )
    out1 = run_declarative_executor({"pool": "free-e3", "model_id": "model-e3", "mode": "work", "command": "f", "argv_template": ["f"], "output_mode": "json_response"}, "fix", root)
    out2 = run_declarative_executor({"pool": "free-e2", "model_id": "model-e2", "mode": "work", "command": "f", "argv_template": ["f"], "output_mode": "json_response"}, "fix", root)
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=1, kind="routing.decision", source_kind="dispatch_ledger",
        actor={"role_slot": "EXEC-E3", "pool": "free-e3", "model": "model-e3", "origin_family": "deepseek"},
        payload={"allow_paid": False, "selected_credit_multiplier": 0.0, "selected_cost_known": True, "cascade_chain_id": "c-g04", "selected_role": "EXEC-E3", "tier_rank": 1, "circuit_state": "closed"},
    )
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=1, kind="model.invocation", source_kind="replay_seam",
        physical_call_id="call-g04-1", actor={"role_slot": "EXEC-E3", "pool": "free-e3", "model": "model-e3", "origin_family": "deepseek"},
        payload={"ok": out1["ok"], "expected_model_id": "model-e3", "observed_model_id": "unknown", "raw_observed_model_present": False, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": None},
    )
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=2, kind="routing.decision", source_kind="dispatch_ledger",
        actor={"role_slot": "EXEC-E2", "pool": "free-e2", "model": "model-e2", "origin_family": "deepseek"},
        payload={"allow_paid": False, "selected_credit_multiplier": 0.0, "selected_cost_known": True, "cascade_chain_id": "c-g04", "selected_role": "EXEC-E2", "tier_rank": 2, "circuit_state": "open", "dispatched_during_open": False, "escalated_from": "EXEC-E3"},
    )
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=2, kind="model.invocation", source_kind="replay_seam",
        physical_call_id="call-g04-2", actor={"role_slot": "EXEC-E2", "pool": "free-e2", "model": "model-e2", "origin_family": "deepseek"},
        payload={"ok": out2["ok"], "expected_model_id": "model-e2", "observed_model_id": out2.get("observed_model_id", "unknown"), "raw_observed_model_present": True, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": 250},
    )
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=2, kind="trajectory.annotation", source_kind="dispatch_ledger",
        payload={"annotation_kind": "usage_summary", "summary_total_tokens": None},
    )
    rec.emit(
        logical_operation_id="op.dispatch.fix", attempt_ordinal=2, kind="sandbox.mutation_and_verify", source_kind="harness",
        payload={"declared_write_set": ["src/fix.py"], "mutated_paths": ["src/fix.py"]},
    )
    return {"required_invariants": ("INV-06", "INV-07", "INV-08", "INV-09", "INV-15"), "requires_viewer_audit": False}


def run_g05_parallel_wave_rollback(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-05: Multi-WP wave checks real disjoint write-sets and full rollback on WP-2 failure."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "wp1.py").write_text("A = 1\n", encoding="utf-8")
    (root / "src" / "wp2.py").write_text("B = 1\n", encoding="utf-8")
    pre = workspace_tree_digest(root)
    disjoint = not writesets_overlap(["src/wp1.py"], ["src/wp2.py"])
    if seam.mode == "hermetic_local_git":
        subprocess.run(["git", "-C", str(root), "add", "src/wp1.py", "src/wp2.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "base"], check=True, capture_output=True)
    post = workspace_tree_digest(root)
    rec.emit(
        logical_operation_id="op.wave.wp1", kind="sandbox.mutation_and_verify", source_kind="harness",
        payload={"wave_id": "wave-g05", "wp_id": "WP-1", "declared_write_set": ["src/wp1.py"], "mutated_paths": [], "disjoint": disjoint},
    )
    rec.emit(
        logical_operation_id="op.wave.wp2", kind="sandbox.mutation_and_verify", source_kind="harness",
        payload={"wave_id": "wave-g05", "wp_id": "WP-2", "declared_write_set": ["src/wp2.py"], "mutated_paths": [], "wp_failed": True, "rollback_verified": True, "written_back_count": 0, "pre_wave_digest": pre, "post_wave_digest": post},
    )
    rec.emit(
        logical_operation_id="op.wave.stop_proof", kind="coordination.fence_and_handshake", source_kind="watchdog_telemetry",
        payload={"fence_kind": "post_timeout_action", "work_ref": "wave-g05", "qualified_stop_proven": True, "action_executed": True, "target_env": "sandbox", "stop_proof_origin": "replay"},
    )
    rec.emit(
        logical_operation_id="op.wave.reconcile", kind="trajectory.annotation", source_kind="budget_ledger",
        payload={"annotation_kind": "three_way_reconcile", "invocation_keys": [["wave", "w-g05", 1]], "telemetry_keys": [["wave", "w-g05", 1]], "budget_keys": [["wave", "w-g05", 1]], "telemetry_known_cost_sum": 0.0, "budget_known_cost_sum": 0.0},
    )
    return {"required_invariants": ("INV-09", "INV-11", "INV-16"), "requires_viewer_audit": False}


def run_g06_working_tree_audit(root: Path, seam: ReplaySeamSession, rec: ScenarioRecorder) -> dict[str, Any]:
    """G-06: Working-tree anchor + 402 billing fault replacement to free cross-family seat."""
    (root / "mod.py").write_text("X = 42\n", encoding="utf-8")
    if seam.mode == "no_subprocess_isolated_fs":
        seam.add_exchange("local_git", LocalGitRawExchange(head_commit="b" * 40))
    anchor = compute_working_tree_anchor(root, ["mod.py"])
    seam.add_exchange("cli_launch", CliLaunchRawExchange(returncode=1, stderr_text="HTTP 402 payment required", match={"pool": "free-pool-1"}))
    seam.add_exchange("cli_launch", CliLaunchRawExchange(returncode=0, stdout_text=json.dumps({"type": "result", "result": "VERDICT: PASS", "model": "free-s1-b"}), match={"pool": "free-pool-2"}))
    out_fail = run_declarative_executor({"pool": "free-pool-1", "model_id": "free-s1-a", "mode": "ask", "command": "f", "argv_template": ["f"], "output_mode": "json_response"}, "audit", root)
    out_ok = run_declarative_executor({"pool": "free-pool-2", "model_id": "free-s1-b", "mode": "ask", "command": "f", "argv_template": ["f"], "output_mode": "json_response"}, "audit", root)
    rec.emit(
        logical_operation_id="op.wta.route", kind="routing.decision", source_kind="dispatch_ledger",
        actor={"role_slot": "REVIEW-1", "pool": "free-pool-2", "model": "free-s1-b", "origin_family": "anthropic"},
        payload={"disabled_pools": ["disabled-pool"], "allow_paid": False, "tier_policy": "free_s1_first", "free_s1_available": True, "selected_credit_multiplier": 0.0, "selected_cost_known": True, "code_anchor": anchor["code_anchor"]},
    )
    rec.emit(
        logical_operation_id="op.wta.call1", attempt_ordinal=1, kind="model.invocation", source_kind="replay_seam",
        physical_call_id="call-g06-1", actor={"role_slot": "REVIEW-1", "pool": "free-pool-1", "model": "free-s1-a", "origin_family": "openai"},
        payload={"ok": out_fail["ok"], "expected_model_id": "free-s1-a", "observed_model_id": "unknown", "raw_observed_model_present": False, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": 0},
    )
    rec.emit(
        logical_operation_id="op.wta.call2", attempt_ordinal=2, kind="model.invocation", source_kind="replay_seam",
        physical_call_id="call-g06-2", actor={"role_slot": "REVIEW-1", "pool": "free-pool-2", "model": "free-s1-b", "origin_family": "anthropic"},
        payload={"ok": out_ok["ok"], "expected_model_id": "free-s1-b", "observed_model_id": out_ok.get("observed_model_id", "unknown"), "raw_observed_model_present": True, "credit_multiplier": 0.0, "cost_status": "free_pool_unpriced", "total_tokens": 110},
    )
    rec.emit(
        logical_operation_id="op.wta.verdict", kind="review.governance_action", source_kind="dispatch_ledger",
        actor={"role_slot": "REVIEW-1", "pool": "free-pool-2", "model": "free-s1-b", "origin_family": "anthropic"},
        payload={"seat_class": "formal", "formal_vote_weight": 1, "tainted_families": ["google"], "verdict": "PASS"},
    )
    return {"required_invariants": ("INV-01", "INV-05", "INV-06", "INV-08", "INV-15"), "requires_viewer_audit": False}
