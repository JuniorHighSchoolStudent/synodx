"""Layer 5: Read-only zero-intrusion Trellis work-package DAG progress projector."""

from __future__ import annotations

import graphlib
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.quorum.role_handshake_policy import WRITABLE_HANDSHAKE_KINDS
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    empty_handshake_ledger,
    load_handshake_ledger,
)
from synodx.storage.ledgers.store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    read_latest_semantic_checkpoint,
)
from synodx.telemetry.bootstrap.trellis_dispatch_context import (
    TrellisPackageError,
    load_trellis_package_snapshot,
)
from synodx.telemetry.bootstrap.trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)

TRELLIS_PROGRESS_SCHEMA = "trellis-task-progress/1"


def _read_handshake_snapshot(project_root: Path, ledger_path: Path | None) -> dict:
    target = Path(ledger_path) if ledger_path is not None else default_handshake_ledger_path(project_root)
    if not target.is_file():
        return empty_handshake_ledger()
    return load_handshake_ledger(target)


def _read_checkpoint_summary(project_root: Path) -> dict | None:
    try:
        latest = read_latest_semantic_checkpoint(project_root)
    except (ProjectSemanticStoreError, OSError, ValueError):
        return None
    if not isinstance(latest, Mapping):
        return None
    return {
        "checkpoint_id": latest.get("checkpoint_id"),
        "anchor_id": latest.get("anchor_id"),
        "recorded_at": latest.get("recorded_at"),
    }


def _classify_wp_handshakes(
    handshakes: Mapping,
    task_id: str,
    wp_id: str,
    live_manifest_sha256: str,
    now_ts: int,
) -> dict:
    matching: list[dict] = []
    for rec in handshakes.values():
        if not isinstance(rec, Mapping):
            continue
        pin = rec.get("trellis_pin")
        if (isinstance(pin, Mapping)
                and pin.get("trellis_task") == task_id
                and pin.get("wp_id") == wp_id):
            matching.append(dict(rec))
    matching.sort(key=lambda r: (int(r.get("created_at", 0)), int(r.get("revision", 0)), str(r.get("handshake_id", ""))))
    accepted_valid = False
    manifest_drifted = False
    active_claim = None
    latest_state = None
    latest_id = None
    review_count = 0
    writable_records: list[tuple[dict, str, str, bool]] = []
    for rec in matching:
        is_writable = rec.get("kind") in WRITABLE_HANDSHAKE_KINDS
        if not is_writable:
            review_count += 1
        state = str(rec.get("state") or "")
        occ = str(rec.get("claim_occupancy") or "none")
        if state not in ("accepted", "changes_requested", "rejected", "cancelled", "expired") and now_ts >= int(rec.get("expires_at", 0)):
            state = "expired"
            if occ == "held":
                occ = "fenced_stop_unproven"
        pin_sha = (rec.get("trellis_pin") or {}).get("manifest_sha256")
        drifted = pin_sha != live_manifest_sha256
        if drifted:
            manifest_drifted = True
        if not is_writable:
            continue
        writable_records.append((rec, state, occ, drifted))
        if occ in ("held", "fenced_stop_unproven"):
            receiver = rec.get("bound_receiver") or {}
            active_claim = {
                "handshake_id": rec.get("handshake_id"),
                "session_id": receiver.get("session_id"),
                "origin_family": receiver.get("origin_family"),
                "claim_occupancy": occ,
                "write_set": list(rec.get("write_set") or ()),
            }
    superseded_ids = {
        str(r.get("supersedes_handshake_id"))
        for r, _s, _o, _d in writable_records
        if r.get("supersedes_handshake_id")
    }
    effective_heads = [
        item for item in writable_records
        if str(item[0].get("handshake_id")) not in superseded_ids
    ]
    if effective_heads:
        head_rec, head_state, _head_occ, head_drifted = effective_heads[-1]
        latest_state = head_state
        latest_id = head_rec.get("handshake_id")
        accepted_valid = (head_state == "accepted" and not head_drifted and active_claim is None)
    return {
        "accepted_valid": accepted_valid,
        "manifest_drifted": manifest_drifted,
        "active_claim": active_claim,
        "latest_state": latest_state,
        "latest_handshake_id": latest_id,
        "handshake_count": len(matching),
        "review_handshake_count": review_count,
    }


def _derive_wp_status(info: Mapping, deps_satisfied: bool) -> str:
    if info["accepted_valid"]:
        return "accepted"
    claim = info["active_claim"]
    if isinstance(claim, Mapping) and claim.get("claim_occupancy") == "fenced_stop_unproven":
        return "fenced_stop_unproven"
    state = info["latest_state"]
    if state == "delivered":
        return "delivered_pending_review"
    if state == "input_required":
        return "input_required"
    if state == "acknowledged":
        return "in_progress"
    if state == "offered":
        return "offered"
    if state == "changes_requested":
        return "changes_requested"
    return "ready" if deps_satisfied else "blocked_by_dependencies"


def project_trellis_task_progress(
    project_root: Path | str,
    *,
    trellis_task: str | None = None,
    effective_config: Mapping | None = None,
    handshake_ledger_path: Path | None = None,
    now_ts: int | None = None,
) -> dict:
    """Read-only sequential projection of .trellis/ workspace, DAG, and handshakes."""
    root = Path(project_root)
    eff = (
        dict(effective_config)
        if isinstance(effective_config, Mapping)
        else load_effective_config(root)["effective"]
    )
    ts = int(time.time()) if now_ts is None else int(now_ts)
    plugin_state = resolve_trellis_plugin_state(eff)
    workspace = index_trellis_workspace(root, enabled=(plugin_state == "enabled"))
    hs_ledger = _read_handshake_snapshot(root, handshake_ledger_path)
    checkpoint = _read_checkpoint_summary(root)
    base = {
        "schema": TRELLIS_PROGRESS_SCHEMA,
        "plugin_id": TRELLIS_PLUGIN_ID,
        "plugin_state": plugin_state,
        "active": bool(workspace.get("active")),
        "spec_count": len(workspace.get("specs") or ()),
        "tasks": list(workspace.get("tasks") or ()),
        "latest_checkpoint": checkpoint,
        "task_progress": None,
    }
    if not trellis_task:
        return base
    snapshot = load_trellis_package_snapshot(root, eff, trellis_task)
    packages = snapshot["packages"]
    sorter = graphlib.TopologicalSorter({
        wp_id: pkg["depends_on"] for wp_id, pkg in packages.items()
    })
    topo_order = list(sorter.static_order())
    accepted_map: dict[str, bool] = {}
    wp_rows: list[dict] = []
    for wp_id in topo_order:
        pkg = packages[wp_id]
        info = _classify_wp_handshakes(
            hs_ledger["handshakes"], snapshot["task_id"], wp_id,
            snapshot["manifest_sha256"], ts,
        )
        accepted_map[wp_id] = info["accepted_valid"]
        deps_ok = all(accepted_map.get(dep, False) for dep in pkg["depends_on"])
        wp_rows.append({
            "wp_id": wp_id,
            "task_trait": pkg["task_trait"],
            "depends_on": list(pkg["depends_on"]),
            "write_set": list(pkg["write_set"]),
            "dependencies_satisfied": deps_ok,
            "status": _derive_wp_status(info, deps_ok),
            "manifest_drifted": info["manifest_drifted"],
            "latest_handshake_id": info["latest_handshake_id"],
            "handshake_count": info["handshake_count"],
            "active_claim": info["active_claim"],
        })
    base["task_progress"] = {
        "task_id": snapshot["task_id"],
        "manifest_path": snapshot["manifest_path"],
        "manifest_sha256": snapshot["manifest_sha256"],
        "total_packages": len(wp_rows),
        "accepted_packages": sum(1 for row in wp_rows if row["status"] == "accepted"),
        "work_packages": wp_rows,
    }
    return base
