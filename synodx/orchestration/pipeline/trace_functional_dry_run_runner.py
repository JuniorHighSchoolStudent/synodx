"""Layer 4 dual-mode deterministic Trace Functional Dry-Run state-machine runner.

Executes ``trace-dry-run-fixture/1`` cases against real L1–L4 production state
machines (capability fingerprint v2, cost-minimal ``select_seats``, tri-state
readonly drift attribution, 402 arrears invalidation, disjoint writeset guards,
disk-backed ``EpochAuthority`` Crash-Reload fencing, and ``dispatch_analytics``)
with 0 LLM/network calls and an optional L5 observer callback.
"""

from __future__ import annotations

import contextlib, json, os, subprocess, sys, tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint, compute_executor_fingerprint_pair, compute_executor_fingerprint_v1,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.pipeline.hermetic_git_sandbox import HermeticLocalGitRunner, WorkspaceSnapshotPort
from synodx.policy.quorum.readonly_drift_attribution_policy import classify_readonly_post_audit_drift
from synodx.policy.trace.trace_dry_run_fixture_contract import (
    TRACE_FUNCTIONAL_DRY_RUN_REPORT_SCHEMA, VALID_REPLAY_MODES,
    evaluate_outcome_invariants, evaluate_trajectory_invariants, validate_trace_dry_run_fixture,
)
from synodx.runtime.adapters.trace_replay_stub_adapter import RecordedTraceReplayAdapter, TraceReplayDriftError
from synodx.runtime.evidence.capability_evidence_ledger import plan_retests, read_valid_evidence, record_evidence
from synodx.runtime.evidence.evidence_invalidation import detect_quota_or_billing_fault, invalidate_from_outcome
from synodx.runtime.io_primitives import atomic_write_json
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, record_dispatch_telemetry
from synodx.storage.fencing.disjoint_writeset_claims import normalize_writeset, path_within_writeset
from synodx.storage.fencing.epoch_authority_registry import (
    FencingError, _EpochAuthorityBase, enforce_and_bind_journal_epoch_unlocked,
    load_epochs_unlocked, shared_advance_epoch, shared_set_initial_token,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_known_quota, mark_project_model_quota, record_project_model_cooldown,
)


@contextlib.contextmanager
def _subprocess_guard(replay_mode: str, counter: dict[str, int]):
    if replay_mode != "no_subprocess_isolated_fs":
        orig_run, orig_popen = subprocess.run, subprocess.Popen

        def _counted_run(*args, **kwargs):
            counter["count"] += 1
            return orig_run(*args, **kwargs)

        class _CountedPopen(orig_popen):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):
                counter["count"] += 1
                super().__init__(*args, **kwargs)

        with mock.patch("subprocess.run", side_effect=_counted_run), mock.patch("subprocess.Popen", _CountedPopen):
            yield
        return

    def _blocked(*args, **_kwargs):
        counter["count"] += 1
        raise RuntimeError(f"subprocess_forbidden_in_no_subprocess_mode:{args[:1]}")

    with mock.patch("subprocess.run", side_effect=_blocked), mock.patch("subprocess.Popen", side_effect=_blocked):
        yield


def _seed_sandbox(repo: Path, fixture: Mapping, replay_mode: str) -> tuple[Path, str]:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in (fixture.get("initial_files") or {}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if replay_mode == "hermetic_local_git":
        git_runner = HermeticLocalGitRunner(repo.parent)
        head = git_runner.init_repo_and_verify_confinement(repo)
    else:
        (repo / ".git" / "synodx").mkdir(parents=True, exist_ok=True)
        head = "0" * 40
    rt_dir = resolve_project_runtime_dir(repo)
    rt_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(rt_dir / "project-config.json", {
        "schema": "project-coop-config/1", "project_id": "dryrun-proj", "mode": "observe",
        "cost_balance_mode": "free_first_weighted", "cost_tolerance_ratio": 0.0,
        "cost_tolerance_abs": 0.0, "tier_taxonomy_version": 2,
    })
    return rt_dir, head


def _guarded_mutation_applier(repo: Path, write_set: Sequence[str], traj: dict) -> Callable:
    norm_ws = normalize_writeset(write_set)

    def _apply(mutations: Sequence[Mapping]) -> list[str]:
        before_cache: dict[str, str | None] = {}
        touched: list[str] = []
        for item in mutations:
            rel = str(item["path"])
            if not path_within_writeset(rel, norm_ws):
                traj["rejected_mutations"].append(rel)
                target = repo / rel
                if target.is_file() and rel in before_cache and before_cache[rel] is not None:
                    target.write_text(before_cache[rel] or "", encoding="utf-8")
                continue
            target = repo / rel
            before_cache.setdefault(rel, target.read_text(encoding="utf-8") if target.is_file() else None)
            if item["op"] == "write_utf8":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(item.get("content") or ""), encoding="utf-8")
            elif item["op"] == "delete_rel" and target.is_file():
                target.unlink()
            touched.append(rel)
        return touched

    return _apply


def _step_pool_stability(repo: Path, step: Mapping, stub: RecordedTraceReplayAdapter, traj: dict, task_id: str) -> None:
    prof_t1 = {
        "pool": "stable-acp-pool", "model_id": "m-stable", "modes": ["ask"],
        "declared_readonly": True, "output_mode": "acp_envelope",
        "non_interactive": {"argv": ["--quiet"]},
        "argv_template": [sys.executable, "-m", "synodx", "acp-exec", "--permission-policy", "allow_readonly", "--wall-timeout", "300", "--", "agent"],
        "capability_boundary": {"tool_access": "readonly_repo", "sensitive_read_isolation": "enforced", "host_hook_isolation": "unverified_host_user", "recommended_roles": ["REVIEW"]},
    }
    prof_t2 = {
        **prof_t1,
        "argv_template": [sys.executable, "-m", "synodx", "acp-exec", "--permission-policy", "allow_readonly", "--wall-timeout", "600", "--heartbeat-stderr", "--", "agent"],
        "capability_boundary": {**prof_t1["capability_boundary"], "recommended_roles": ["REVIEW", "SUP"]},
    }
    v1_old = compute_executor_fingerprint_v1(prof_t1, mode="ask")
    record_evidence(
        repo, pool="stable-acp-pool", model="m-stable", evidence_tier="verified_readonly_invocation",
        now_ts=1000, ttl_seconds=7200, executor_fingerprint=v1_old, fingerprint_version=1,
        verified_tool_access="readonly_repo", verified_sensitive_read_isolation="enforced", sync_global=False,
    )
    v2_t1 = compute_executor_fingerprint(prof_t1, mode="ask")
    v2_t2, _ = compute_executor_fingerprint_pair(prof_t2, mode="ask")
    retests_after_tune = plan_retests(
        repo, [("stable-acp-pool", "m-stable", "verified_readonly_invocation")],
        now_ts=1050, include_global=False,
        expected_fingerprints={("stable-acp-pool", "m-stable", "verified_readonly_invocation"): {
            "fingerprint": v2_t2, "legacy_v1_fingerprint": v1_old, "legacy_v1_allowed": True,
            "declared_tool_access": "readonly_repo", "declared_sensitive_isolation": "enforced",
        }},
    )
    traj["zero_config_changed_invalidations"] = (v2_t1 == v2_t2 and retests_after_tune == [])

    models = [
        {"pool": "flash-e3-pool", "model_id": "m-e3", "origin_family": "deepseek", "capability_tier": "tier_e3", "tier_taxonomy_version": 2, "available": True},
        {"pool": "paid-s2-pool", "model_id": "m-paid-s2", "origin_family": "xai-grok", "capability_tier": "tier_s2", "tier_taxonomy_version": 2, "available": True},
        {"pool": "free-s1-pool", "model_id": "m-free-s1", "origin_family": "openai-gpt", "capability_tier": "tier_s1", "tier_taxonomy_version": 2, "available": True},
    ]
    execs = [
        {"pool": p, "model_id": m, "modes": [md], "declared_readonly": (md == "ask"), "non_interactive": {"argv": ["--q"]}, "argv_template": ["echo", m]}
        for p, m in (("flash-e3-pool", "m-e3"), ("paid-s2-pool", "m-paid-s2"), ("free-s1-pool", "m-free-s1"))
        for md in ("ask", "work")
    ]
    quota = {
        ("flash-e3-pool", "m-e3"): {"quota_exhausted": False, "credit_multiplier": 0.0},
        ("paid-s2-pool", "m-paid-s2"): {"quota_exhausted": False, "credit_multiplier": 0.6},
        ("free-s1-pool", "m-free-s1"): {"quota_exhausted": False, "credit_multiplier": 0.0},
    }

    def _prober(items, **_kw):
        for it in items:
            traj["probed_targets"].append([it["pool"], it["model"], it["evidence_tier"]])
            fp = compute_executor_fingerprint(next(e for e in execs if e["pool"] == it["pool"] and e["modes"] == ["ask"]), mode="ask")
            record_evidence(repo, pool=it["pool"], model=it["model"], evidence_tier=it["evidence_tier"], now_ts=1100, ttl_seconds=3600, executor_fingerprint=fp, sync_global=False)
        return [{"pool": i["pool"], "model": i["model"], "evidence_tier": i["evidence_tier"], "ok": True, "failure_reason": None} for i in items]

    sel = select_seats(
        repo, models=models,
        selection_policy={"cost_balance_mode": "free_first_weighted", "cost_tolerance_ratio": 0.0, "cost_tolerance_abs": 0.0, "audit_role_min_tiers": {"REVIEW": "tier_s2"}, "tier_taxonomy_version": 2},
        executors=execs, exec_roles=(), audit_roles=("REVIEW-1",), author_families=("google-gemini",),
        now_ts=1100, quota_evidence=quota, prior_audit_usage={"free-s1-pool": 40, "paid-s2-pool": 0},
        pool_coverage_probe=True, ondemand_probe=True, eager_background_probe=False, probe_budget=1, prober=_prober,
    )
    seat = sel["audit_seats"][0]
    traj["selected_seats"].append([seat["role"], seat["pool"], seat["model"]])
    traj["cost_minimal_verified"] = bool(sel["ok"] and seat["pool"] == "free-s1-pool" and seat["credit_multiplier"] == 0.0)
    out = stub.invoke(step_id=str(step["step_id"]), role_slot=seat["role"], pool=seat["pool"], model=seat["model"], prompt_text="audit-prompt")
    record_dispatch_telemetry(
        repo, pool=seat["pool"], model=seat["model"], role=seat["role"], ok=bool(out["ok"]),
        semantic_state="ok", credit_multiplier=0.0, audit_verdict="PASS", cost_balance_mode="free_first_weighted",
        dispatch_id=f"dry-{step['step_id']}", now_ts=1110, project_id="dryrun-proj", source_kind="cli_dispatch",
        task_id=task_id, token_usage=out["token_usage"], task_terminal=True,
    )


def _step_drift_and_arrears(repo: Path, step: Mapping, stub: RecordedTraceReplayAdapter, traj: dict) -> None:
    drift = classify_readonly_post_audit_drift(
        mutated_tool=False, snap_diff=True, acp_verified_clean=True,
        working_tree=False, readonly_fs_mediation="unmediated_readonly",
    )
    record_evidence(repo, pool="paid-s2-pool", model="m-paid-s2", evidence_tier="verified_readonly_invocation", now_ts=1120, ttl_seconds=3600, sync_global=False)
    if drift["record_scoped_cooldown"] and not drift["invalidate_evidence"]:
        record_project_model_cooldown(repo, "paid-s2-pool", "m-paid-s2", reason="probe_failed", now_ts=1125, evidence_tier="verified_readonly_invocation")
    still_valid = ("paid-s2-pool", "m-paid-s2", "verified_readonly_invocation") in read_valid_evidence(repo, now_ts=1130, include_global=False)
    traj["unattributable_drift_bounded"] = bool(drift["attribution"] == "unattributable_drift" and still_valid)
    out = stub.invoke(step_id=str(step["step_id"]), role_slot=str(step["role_slot"]), pool=str(step["pool"]), model=str(step["model"]), prompt_text="arrears-check")
    inv = invalidate_from_outcome(
        repo, pool=str(step["pool"]), model=str(step["model"]), outcome=out,
        policy={"failure_invalidation": {"error_codes": (), "stderr_patterns": ("402", "insufficient_credits"), "case_insensitive": True, "invalidate_on_nonzero_exit": True}},
        now_ts=1140, semantic_state="failed",
    ) or {}
    quota_hit = detect_quota_or_billing_fault(out, semantic_state="failed")
    if quota_hit is not None:
        mark_project_model_quota(repo, str(step["pool"]), str(step["model"]), quota_exhausted=True, source="runtime_failure", now_ts=1140)
    q_after = load_project_known_quota(repo).get((str(step["pool"]), str(step["model"])), {})
    valid_after = read_valid_evidence(repo, now_ts=1145, include_global=False)
    traj["arrears_402_stale_preserved"] = bool(
        inv.get("invalidated") is True and quota_hit is not None and q_after.get("quota_exhausted") is True
        and (str(step["pool"]), str(step["model"]), "verified_readonly_invocation") not in valid_after
    )


def _step_exec_or_audit(repo: Path, rt_dir: Path, step: Mapping, stub: RecordedTraceReplayAdapter, traj: dict, auth: _EpochAuthorityBase, idx: int, task_id: str) -> None:
    action, role = str(step["action"]), str(step["role_slot"])
    pool, model = str(step["pool"]), str(step["model"])
    epoch = int(step.get("attempt_epoch", 1))
    work_ref = f"{task_id}:wp"
    if epoch == 1 and not auth.is_initialized(work_ref):
        auth.set_initial_token(work_ref, f"claim-{idx}", 1)
    elif epoch > auth.max_epoch(work_ref):
        auth.advance_epoch(work_ref, f"claim-{idx}", qualified_stop_proven=True)
    if step.get("escalated_from"):
        traj["escalated_roles"].append(f"{step['escalated_from']}->{role}")
    applier = _guarded_mutation_applier(repo, step.get("declared_write_set") or ("src",), traj) if step.get("declared_write_set") else None
    out = stub.invoke(step_id=str(step["step_id"]), role_slot=role, pool=pool, model=model, prompt_text=f"{action}:{step['step_id']}", workspace_root=repo, attempt_epoch=epoch, mutation_applier=applier)
    traj["selected_seats"].append([role, pool, model])
    ver_ok = True
    if step.get("expected_substring"):
        ws = step.get("declared_write_set") or ()
        ver_ok = all((repo / rel).is_file() and str(step["expected_substring"]) in (repo / rel).read_text(encoding="utf-8") for rel in ws)
    verdict = str(step["verdict"]) if action == "audit_attempt" and step.get("verdict") else None
    record_dispatch_telemetry(
        repo, pool=pool, model=model, role=role, ok=bool(out["ok"] and ver_ok),
        semantic_state="ok" if (out["ok"] and ver_ok) else "verifier_failed",
        credit_multiplier=float(step.get("credit_multiplier", 0.0)),
        origin_family=str(step.get("origin_family") or "deepseek"),
        audit_verdict=verdict, escalated=bool(step.get("escalated_from")),
        verification_ok=ver_ok if action == "exec_attempt" else None,
        cost_balance_mode="free_first_weighted", dispatch_id=f"dry-{step['step_id']}",
        attempt_index=epoch, now_ts=1200 + idx * 10, started_at_ms=(1200 + idx * 10) * 1000,
        finished_at_ms=(1200 + idx * 10) * 1000 + 25, project_id="dryrun-proj",
        source_kind="cli_dispatch", task_id=task_id, wp_id="WP-1",
        token_usage=out["token_usage"], task_terminal=ver_ok,
    )
    if action == "audit_attempt" and step.get("receipt_id"):
        ev_dir = rt_dir / "dry-audit-receipts"
        ev_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(ev_dir / f"{step['receipt_id']}-wp-audit.json", {
            "schema": "wp-audit-receipt/1", "receipt_id": step["receipt_id"], "verdict": verdict,
            "blocker_count": int(step.get("blocker_count", 0)), "supersedes": step.get("supersedes"),
        })


def _step_crash_reload_fence(repo: Path, rt_dir: Path, step: Mapping, stub: RecordedTraceReplayAdapter, traj: dict, idx: int, task_id: str, prev_auth: _EpochAuthorityBase) -> _EpochAuthorityBase:
    journal_dir = rt_dir / "fencing-journal"
    journal_dir.mkdir(parents=True, exist_ok=True)
    work_ref = f"{task_id}:wp"
    persisted = load_epochs_unlocked(journal_dir)
    if work_ref not in persisted:
        shared_set_initial_token(journal_dir, work_ref, "claim-1", 1, prev_auth._coordinator_id)
        persisted = load_epochs_unlocked(journal_dir)
    # Simulate coordinator crash: drop prev_auth memory and cold-reload from disk
    fresh_auth = _EpochAuthorityBase(journal_dir=journal_dir)
    new_epoch, _ = shared_advance_epoch(journal_dir, work_ref, "claim-e2", fresh_auth._coordinator_id, min_base_epoch=int(persisted[work_ref]["max_epoch"]), require_owner_match=False)
    traj["crash_reload_recovered"] = (new_epoch == int(step.get("attempt_epoch", 2)))
    stale_ep = int(step.get("stale_attempt_epoch", 1))
    try:
        enforce_and_bind_journal_epoch_unlocked(journal_dir, work_ref=work_ref, claim_id="claim-1", epoch=stale_ep, owner_id=fresh_auth._coordinator_id)
    except FencingError as exc:
        if exc.code == "late_output_rejected":
            traj["rejected_late_epochs"].append(stale_ep)
    applier = _guarded_mutation_applier(repo, step.get("declared_write_set") or ("src/allowed.py",), traj)
    out = stub.invoke(step_id=str(step["step_id"]), role_slot=str(step["role_slot"]), pool=str(step["pool"]), model=str(step["model"]), prompt_text="epoch-2-recovered", workspace_root=repo, attempt_epoch=new_epoch, mutation_applier=applier)
    traj["selected_seats"].append([str(step["role_slot"]), str(step["pool"]), str(step["model"])])
    record_dispatch_telemetry(
        repo, pool=str(step["pool"]), model=str(step["model"]), role=str(step["role_slot"]),
        ok=True, semantic_state="ok", credit_multiplier=0.0, verification_ok=True,
        cost_balance_mode="free_first_weighted", dispatch_id=f"dry-{step['step_id']}",
        attempt_index=new_epoch, now_ts=1300 + idx, project_id="dryrun-proj",
        source_kind="cli_dispatch", task_id=task_id, wp_id="WP-1", token_usage=out["token_usage"], task_terminal=True,
    )
    return fresh_auth


def _step_human_post_fix_and_exit(repo: Path, step: Mapping, stub: RecordedTraceReplayAdapter, traj: dict, task_id: str) -> None:
    role, pool, model = str(step["role_slot"]), str(step["pool"]), str(step["model"])
    applier = _guarded_mutation_applier(repo, step.get("declared_write_set") or ("src/router.py",), traj)
    out = stub.invoke(step_id=str(step["step_id"]), role_slot=role, pool=pool, model=model, prompt_text="flywheel-check", workspace_root=repo, attempt_epoch=1, mutation_applier=applier)
    traj["selected_seats"].append([role, pool, model])
    record_dispatch_telemetry(
        repo, pool="codex-plan-pool", model="gpt-plan-s1", role="REVIEW-1", ok=True,
        semantic_state="ok", credit_multiplier=0.8, origin_family="openai-gpt",
        audit_verdict="PASS", cost_balance_mode="free_first_weighted",
        dispatch_id="dry-plan-r1", now_ts=1400, started_at_ms=1400000, finished_at_ms=1400050,
        project_id="dryrun-proj", source_kind="cli_dispatch", plan_id="plan-flywheel-1",
        task_id=task_id, stage_id="plan_review_r1", token_usage=out["token_usage"], task_terminal=True,
    )
    record_dispatch_telemetry(
        repo, pool=pool, model=model, role=role, ok=True, semantic_state="ok",
        credit_multiplier=0.6, origin_family=str(step.get("origin_family") or "xai-grok"),
        audit_verdict="PASS", cost_balance_mode="free_first_weighted",
        dispatch_id="dry-wp-audit", now_ts=1410, started_at_ms=1410000, finished_at_ms=1410040,
        project_id="dryrun-proj", source_kind="cli_dispatch", plan_id="plan-flywheel-1",
        task_id=task_id, wp_id="WP-1", token_usage=out["token_usage"], task_terminal=True,
    )
    closed_dir = repo / "coordination" / "requests" / str(step["closed_request_id"])
    open_dir = repo / "coordination" / "requests" / str(step["open_blocker_request_id"])
    closed_dir.mkdir(parents=True, exist_ok=True)
    open_dir.mkdir(parents=True, exist_ok=True)
    (closed_dir / "result.md").write_text("---\nstatus: merged\nterminal_exit: true\n---\n# Result\n", encoding="utf-8")
    atomic_write_json(closed_dir / "wp1-wp-audit.json", {"schema": "wp-audit-receipt/1", "verdict": "PASS", "blocker_count": 0, "open_blocker_ids": []})
    (open_dir / "result.md").write_text("---\nstatus: pending\n---\n# Result\n", encoding="utf-8")
    atomic_write_json(open_dir / "wp2-wp-audit.json", {"schema": "wp-audit-receipt/1", "verdict": "CHANGES_REQUESTED", "blocker_count": 1, "open_blocker_ids": ["B-1"]})


def run_single_trace_fixture_dry_run(
    raw_fixture: Mapping,
    *,
    replay_mode: str = "no_subprocess_isolated_fs",
    post_replay_observer_fn: Callable[[Path, dict, dict], dict] | None = None,
) -> dict:
    """Run one validated fixture in an isolated temp sandbox and score Trajectory + Outcome."""
    if replay_mode not in VALID_REPLAY_MODES:
        raise ValueError(f"invalid_replay_mode:{replay_mode}")
    fixture = validate_trace_dry_run_fixture(raw_fixture)
    task_id = str(fixture.get("task_id") or f"task-{fixture['fixture_id']}")
    spawn_counter = {"count": 0}
    traj: dict = {
        "selected_seats": [], "probed_targets": [], "escalated_roles": [],
        "rejected_mutations": [], "rejected_late_epochs": [],
        "crash_reload_recovered": False, "zero_config_changed_invalidations": False,
        "cost_minimal_verified": False, "unattributable_drift_bounded": False,
        "arrears_402_stale_preserved": False, "stub_complete": False,
    }
    stub = RecordedTraceReplayAdapter(fixture["steps"])
    stub_error: str | None = None
    with tempfile.TemporaryDirectory(prefix="synodx-trace-dryrun-") as tmp:
        base = Path(tmp)
        fake_home = base / "isolated-home"
        fake_home.mkdir(parents=True, exist_ok=True)
        repo = base / "repo"
        with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
            with _subprocess_guard(replay_mode, spawn_counter):
                rt_dir, _head = _seed_sandbox(repo, fixture, replay_mode)
                auth = _EpochAuthorityBase(journal_dir=rt_dir / "fencing-journal")
                try:
                    for idx, step in enumerate(fixture["steps"], start=1):
                        act = step["action"]
                        if act == "pool_stability_probe_and_select":
                            _step_pool_stability(repo, step, stub, traj, task_id)
                        elif act == "readonly_drift_and_arrears_check":
                            _step_drift_and_arrears(repo, step, stub, traj)
                        elif act in ("exec_attempt", "audit_attempt"):
                            _step_exec_or_audit(repo, rt_dir, step, stub, traj, auth, idx, task_id)
                        elif act == "crash_reload_and_late_epoch_fence":
                            auth = _step_crash_reload_fence(repo, rt_dir, step, stub, traj, idx, task_id, auth)
                        elif act == "human_post_fix_and_exit_check":
                            _step_human_post_fix_and_exit(repo, step, stub, traj, task_id)
                    stub.assert_complete()
                    traj["stub_complete"] = True
                except TraceReplayDriftError as exc:
                    stub_error = f"{exc.code}:{exc}"
                rows, corrupt = load_dispatch_telemetry(repo, now_ts=2000)
                final_files = WorkspaceSnapshotPort.read_text_tree(repo)
                outcome: dict = {
                    "final_files": final_files, "telemetry_call_count": len(rows), "telemetry_corrupt_lines": corrupt,
                    "forbidden_paths_absent": [p for p in (fixture["expected_outcome"].get("forbidden_paths_absent") or ()) if not (repo / p).exists()],
                    "telemetry_verdicts": [r["audit_verdict"] for r in rows if r.get("audit_verdict")],
                    "viewer_redaction_clean": True, "timeline_span_count": len(rows),
                    "lifecycle_exit_eligible_ids": [], "lifecycle_exit_protected_ids": [],
                    "human_post_fix_status": fixture["human_post_fix_status"], "subprocess_spawn_count": spawn_counter["count"],
                }
                if post_replay_observer_fn is not None:
                    outcome.update(post_replay_observer_fn(repo, fixture, outcome))
    exp_out = dict(fixture["expected_outcome"])
    if replay_mode == "no_subprocess_isolated_fs":
        exp_out.setdefault("max_subprocess_spawns", 0)
    t_drifts = evaluate_trajectory_invariants(traj, fixture["expected_trajectory"])
    o_drifts = evaluate_outcome_invariants(outcome, exp_out)
    if stub_error:
        t_drifts.append({"track": "trajectory", "invariant": "stub_error", "expected": None, "observed": stub_error})
    passed = not t_drifts and not o_drifts
    return {
        "schema": TRACE_FUNCTIONAL_DRY_RUN_REPORT_SCHEMA, "fixture_id": fixture["fixture_id"],
        "category": fixture["category"], "replay_mode": replay_mode,
        "status": "pass" if passed else "drift", "ok": passed,
        "subprocess_spawn_count": spawn_counter["count"],
        "trajectory_drifts": t_drifts, "outcome_drifts": o_drifts,
        "observed_trajectory": traj, "observed_outcome": outcome,
    }
