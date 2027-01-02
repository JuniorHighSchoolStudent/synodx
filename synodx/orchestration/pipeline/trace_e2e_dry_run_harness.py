"""Layer 4: Real-entrypoint isolated sandbox E2E Dry-Run harness (ZERO L5/L6 imports)."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from synodx.orchestration.pipeline.trace_e2e_dry_run_scenarios import (
    ScenarioRecorder,
    run_g01_observe_readonly,
    run_g02_plan_dual_review,
    run_g03_supersedes_stall,
    run_g04_cascade_escalation,
    run_g05_parallel_wave_rollback,
    run_g06_working_tree_audit,
)
from synodx.orchestration.pipeline.trace_e2e_dry_run_scenarios_ext import (
    run_g07_acp_readonly_breaker,
    run_g08_epoch_reload_and_stop_proof,
    run_g09_handshake_mutex_and_budget,
    run_g10_context_compiler_guard,
    run_g11_offline_analysis_and_diff,
    run_g12_post_fix_freeze_and_exit,
)
from synodx.runtime.execution.replay_seam import ReplaySeamSession, activate_replay_seam
from synodx.runtime.execution.replay_seam_handles import REPLAY_MODES, ReplayClockPort
from synodx.storage.ledgers.store_replay_bundles import (
    append_staging_exchange,
    create_replay_staging,
    promote_staging_to_bundle,
)
from synodx.storage.ledgers.store_trace_events import append_trace_event, read_trace_events

GOLDEN_SCENARIO_RUNNERS: dict[str, Callable[[Path, ReplaySeamSession, ScenarioRecorder], dict[str, Any]]] = {
    "G-01": run_g01_observe_readonly,
    "G-02": run_g02_plan_dual_review,
    "G-03": run_g03_supersedes_stall,
    "G-04": run_g04_cascade_escalation,
    "G-05": run_g05_parallel_wave_rollback,
    "G-06": run_g06_working_tree_audit,
    "G-07": run_g07_acp_readonly_breaker,
    "G-08": run_g08_epoch_reload_and_stop_proof,
    "G-09": run_g09_handshake_mutex_and_budget,
    "G-10": run_g10_context_compiler_guard,
    "G-11": run_g11_offline_analysis_and_diff,
    "G-12": run_g12_post_fix_freeze_and_exit,
}

GOLDEN_IDS: tuple[str, ...] = tuple(GOLDEN_SCENARIO_RUNNERS.keys())

HERMETIC_GIT_GOLDENS: frozenset[str] = frozenset({"G-01", "G-02", "G-04", "G-05", "G-06", "G-12"})


def _init_hermetic_git_repo(root: Path) -> str:
    (root / "README.md").write_text("# sandbox\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "add", "README.md"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=synodx-sandbox", "-c", "user.email=sandbox@local", "commit", "-q", "-m", "init"],
        cwd=str(root), check=True, capture_output=True,
    )
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), check=True, capture_output=True, text=True)
    return proc.stdout.strip().lower()


def run_golden_scenario_dry_run(
    golden_id: str,
    *,
    mode: str = "no_subprocess_isolated_fs",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Execute one Golden scenario end-to-end in an isolated sandbox and seal raw artifacts."""
    if golden_id not in GOLDEN_SCENARIO_RUNNERS:
        raise ValueError(f"unknown_golden_id:{golden_id}")
    if mode not in REPLAY_MODES:
        raise ValueError(f"unsupported_replay_mode:{mode}")
    effective_run_id = run_id or f"dryrun-{golden_id.lower()}-{mode[:6]}"

    with tempfile.TemporaryDirectory(prefix=f"synodx-{golden_id.lower()}-") as td:
        root = Path(td)
        head_commit = _init_hermetic_git_repo(root) if mode == "hermetic_local_git" else "a" * 40
        clock = ReplayClockPort(initial_wall_ts=1700000000.0, initial_monotonic_ns=1_000_000_000)
        seam = ReplaySeamSession(run_id_scope=effective_run_id, mode=mode, clock=clock)
        rec = ScenarioRecorder(
            project_id=f"proj-{golden_id.lower()}",
            trace_id=f"trace-{golden_id.lower()}",
            run_id=effective_run_id,
            seam=seam,
            head_commit=head_commit,
        )
        create_replay_staging(root, effective_run_id, ttl_sec=3600, config_snapshot={"golden_id": golden_id, "mode": mode}, now_ts=clock.wall_time_ts())
        with activate_replay_seam(seam):
            scenario_meta = GOLDEN_SCENARIO_RUNNERS[golden_id](root, seam, rec)

        for ev in rec.events:
            append_trace_event(root, effective_run_id, ev)
        for inv in seam.invocations:
            append_staging_exchange(root, effective_run_id, inv)

        persisted = read_trace_events(root, effective_run_id)
        promoted = promote_staging_to_bundle(
            root,
            effective_run_id,
            trigger_reason=f"golden_matrix:{golden_id}",
            events=persisted["events"],
            events_meta=persisted["meta"],
            now_ts=clock.wall_time_ts(),
        )
        return {
            "golden_id": golden_id,
            "run_id": effective_run_id,
            "mode": mode,
            "project_id": rec.project_id,
            "head_commit": head_commit,
            "seam_invocation_count": len(seam.invocations),
            "events": persisted["events"],
            "events_meta": persisted["meta"],
            "bundle": promoted["bundle"],
            "required_invariants": tuple(scenario_meta.get("required_invariants") or ()),
            "requires_viewer_audit": bool(scenario_meta.get("requires_viewer_audit", False)),
            "raw_viewer_source": scenario_meta.get("raw_viewer_source"),
        }
