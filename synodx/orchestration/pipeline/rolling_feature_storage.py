"""Layer 4: Task-keyed directory resolution and cross-process locked I/O for feature progress."""

from __future__ import annotations

import json
from pathlib import Path

from synodx.orchestration.plan_review.review_trigger import plan_owner_task_id
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def resolve_feature_run_base(
    project_root: Path | str,
    plan_id: str,
    *,
    task_id: str | None = None,
) -> Path:
    """Resolve ``feature-runs/<sha256(task_id)>`` with legacy ``plan_id`` directory fallback."""
    root = Path(project_root).resolve()
    runtime = resolve_project_runtime_dir(root)
    runs_dir = runtime / "feature-runs"
    eff_tid = (
        task_id.strip()
        if isinstance(task_id, str) and task_id.strip()
        else plan_owner_task_id(root, plan_id)
    )
    task_base = runs_dir / canonical_digest(eff_tid)
    if eff_tid != plan_id and not task_base.exists():
        legacy_plan_base = runs_dir / canonical_digest(plan_id)
        if legacy_plan_base.exists():
            reject_reparse_chain(legacy_plan_base)
            return legacy_plan_base
    reject_reparse_chain(task_base)
    return task_base


def save_locked_progress(path: Path, state: dict, status: str, code: str) -> dict:
    """Persist ``rolling-progress/1`` under a sidecar file lock and atomic JSON replacement."""
    reject_reparse_chain(path)
    reject_reparse_chain(path.with_name(path.name + ".lock"))
    state.update(status=status, code=code)
    with locked_file(path, timeout_sec=5, lock_error_factory=lambda: TimeoutError("feature_progress_busy")):
        atomic_write_json(path, state)
    return state


def load_locked_progress(
    path: Path,
    *,
    identity: str,
    plan_id: str,
    max_rounds: int,
    validate_observation_fn,
) -> dict:
    """Read and validate ``rolling-progress/1`` under the sidecar file lock."""
    reject_reparse_chain(path)
    reject_reparse_chain(path.with_name(path.name + ".lock"))
    with locked_file(path, timeout_sec=5, lock_error_factory=lambda: TimeoutError("feature_progress_busy")):
        if not path.exists():
            return dict(
                schema="rolling-progress/1",
                identity=identity,
                plan_id=plan_id,
                status="observing",
                rounds=[],
                business_accepted=False,
            )
        state = json.loads(path.read_bytes())
    _require(
        state["identity"] == identity and state["schema"] == "rolling-progress/1",
        "feature_state_identity_mismatch",
    )
    _require(
        state.get("plan_id") == plan_id
        and state.get("business_accepted") is False
        and type(state["rounds"]) is list
        and len(state["rounds"]) <= max_rounds,
        "feature_rounds_invalid",
    )
    _require(
        state["status"] in ("planning", "observing", "executing", "accepted", "paused", "hold"),
        "feature_state_corrupt",
    )
    if state["status"] == "accepted":
        observation = validate_observation_fn(state["observation"])
        _require(
            observation["satisfied"] and all(r.get("accepted") is True for r in state["rounds"]),
            "feature_state_corrupt",
        )
    for number, row in enumerate(state["rounds"], 1):
        _require(
            row["round"] == number and row["digest"] == canonical_digest(row["packages"]),
            "feature_frontier_drift",
        )
    return state
