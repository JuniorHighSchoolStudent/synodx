"""Layer 4: external project onboarding config, snapshot, WAL publish and receipts."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from synodx.storage.fencing.fenced_workspace_commit import FencedEpochCoordinator
from synodx.policy.config.layered_config_manager import DEFAULT_QUORUM_MIN_REVIEWERS, DEFAULT_QUORUM_MIN_SUPERVISORS
from synodx.policy.config.owner_elevation_guard import OwnerElevationError, validate_persisted_mode_authorization, verify_owner_active_elevation
from synodx.orchestration.projects.onboarded_project_registry import build_dashboard_binding, register_onboarded_project
from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.orchestration.projects.external_onboard_inspect import ONBOARDING_RECEIPT_SCHEMA, ExternalOnboardingError, _CONFIG_NAME, _ONBOARD_CLAIM, _ONBOARD_WORK_REF, _SNAPSHOT_NAME, _ownership_conflict_reasons, inspect_external_project


def _resolve_project_id(project_id: str | None, inspection: dict) -> str:
    if isinstance(project_id, str) and project_id.strip():
        return project_id.strip()
    return str(inspection["project_id"])

def _output_dir(root: Path, mode: str, state_dir: Path | None) -> tuple[Path, bool]:
    _ = mode
    if state_dir is not None:
        return Path(state_dir).resolve(), True
    if resolve_git_common_dir(root) is not None:
        return resolve_project_runtime_dir(root), True
    return root / ".synodx", False

def _project_config(pid: str, mode: str, inspection: dict, dashboard_port: int | None = None, *, mode_authorization: dict | None = None) -> dict:
    # Soft doc governance ("builtin.doc_governance") is opt-in for external projects;
    # omit enabled_plugins here to preserve existing config snapshot compatibility.
    # dashboard_port belongs to GLOBAL_ONLY_CONFIG_FIELDS and is tracked via dashboard_binding/registry.
    _ = dashboard_port
    cfg = {
        "schema": "project-coop-config/1",
        "project_id": pid,
        "mode": mode,
        "gate_commands": inspection["recommended_gate_commands"],
        "protected_paths": inspection["protected_paths"],
        "swimlanes": inspection["discovered_swimlanes"],
        "workflow_stages": inspection["discovered_workflow_stages"],
        "quorum_min_reviewers": DEFAULT_QUORUM_MIN_REVIEWERS,
        "quorum_min_supervisors": DEFAULT_QUORUM_MIN_SUPERVISORS,
        "require_plan_review": True,
        "plan_cross_review_mode": "always",
        "s1_review_mode": "dual_s1_or_mixed",
    }
    if mode == "active" and isinstance(mode_authorization, dict):
        cfg["mode_authorization"] = mode_authorization
    return cfg

def _json_bytes(payload: dict) -> bytes:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    return (text + "\n").encode("utf-8")

def _atomic_replace(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".onboard-")
    try:
        stream = os.fdopen(handle, "wb")
    except BaseException:
        os.close(handle)
        os.unlink(tmp_name)
        raise
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(tmp_name)
        raise
    os.replace(tmp_name, path)

def _write_wal_files(coord, root: Path, journal: Path, epoch: int, files: list[tuple[str, bytes]]) -> None:
    for relative, payload in files:
        coord.write_file(
            root, journal, work_ref=_ONBOARD_WORK_REF, claim_id=_ONBOARD_CLAIM,
            epoch=epoch, rel_path=relative, content_bytes=payload)

def _wal_publish(root: Path, out_dir: Path, files: list[tuple[str, bytes]]) -> None:
    journal = out_dir / ".runtime" / "onboard_wal"
    coord = FencedEpochCoordinator(journal_dir=journal)
    epoch = coord.reserve_next_inactive_epoch(_ONBOARD_WORK_REF, _ONBOARD_CLAIM)
    try:
        _write_wal_files(coord, root.resolve(), journal, epoch, files)
    finally:
        coord.revoke_token(_ONBOARD_WORK_REF, qualified_stop_proven=True)

def _relative_payloads(root: Path, payloads: tuple) -> list[tuple[str, bytes]]:
    resolved = root.resolve()
    return [
        (path.resolve().relative_to(resolved).as_posix(), _json_bytes(body))
        for path, body in payloads
    ]

def _publish(root, out_dir, payloads, *, use_wal: bool) -> None:
    if use_wal:
        _wal_publish(root, out_dir, _relative_payloads(root, payloads))
        return
    for path, body in payloads:
        _atomic_replace(path, _json_bytes(body))

def _receipt(pid, mode, root, cfg_path, snap_path, clean, config, inspection, binding, status, preserved) -> dict:
    return {
        "schema": ONBOARDING_RECEIPT_SCHEMA, "project_id": pid, "mode": mode,
        "target_root": str(root), "config_path": str(cfg_path), "snapshot_path": str(snap_path),
        "zero_tracked_tree_pollution": clean, "project_config": config, "inspection": inspection,
        "dashboard_binding": binding, "onboarding_status": status, "config_preserved": preserved,
    }

def _require_dashboard_port(dashboard_port: int) -> int:
    if type(dashboard_port) is int and 1024 <= dashboard_port <= 65535:
        return dashboard_port
    raise ExternalOnboardingError("dashboard_port_invalid")

def _load_existing_config(cfg_path: Path) -> dict:
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict):
        raise ExternalOnboardingError("invalid_existing_project_config")
    return data

def _reused_fields(project_id, existing, inspection, requested_port, mode):
    explicit = project_id.strip() if isinstance(project_id, str) and project_id.strip() else ""
    stored_id = existing.get("project_id")
    stored_ok = stored_id.strip() if isinstance(stored_id, str) and stored_id.strip() else ""
    pid = explicit or stored_ok or str(inspection["project_id"])
    stored_port = existing.get("dashboard_port")
    valid_port = stored_port if type(stored_port) is int and 1024 <= stored_port <= 65535 else 8765
    port = requested_port if requested_port is not None else valid_port
    stored_mode = existing.get("mode")
    return pid, port, stored_mode if stored_mode in ("observe", "active") else mode

def _bind_receipt(pid, mode, root, cfg_path, snap_path, clean, config, inspection, port, registry_path, status, preserved):
    register_onboarded_project(pid, root, cfg_path, mode, port, registry_path=registry_path)
    binding = build_dashboard_binding(pid, root, port)
    return _receipt(pid, mode, root, cfg_path, snap_path, clean, config, inspection, binding, status, preserved)

def _verify_onboard_active(root: Path, pid: str, owner_proof, owner_key_path) -> dict:
    try:
        return verify_owner_active_elevation(
            root, owner_proof, project_id=pid, key_path=owner_key_path)
    except OwnerElevationError as exc:
        raise ExternalOnboardingError(exc.code) from None


def onboard_external_project(target_root: Path, *, mode: str = "observe", project_id: str | None = None, state_dir: Path | None = None, force_update: bool = False, dashboard_port: int | None = None, registry_path: Path | None = None, reuse_existing: bool = True, require_zero_intrusion: bool = False, owner_proof=None, owner_key_path: Path | None = None) -> dict:
    if mode not in ("observe", "active"):
        raise ExternalOnboardingError("invalid_onboarding_mode")
    requested_port = _require_dashboard_port(dashboard_port) if dashboard_port is not None else None
    inspection = inspect_external_project(target_root)
    root = Path(inspection["target_root"])
    if require_zero_intrusion and not inspection["is_git_repo"]:
        raise ExternalOnboardingError("non_git_zero_intrusion_unsupported")
    reasons = _ownership_conflict_reasons(
        root, registry_path=registry_path, requested_project_id=project_id,
        allow_reused_config=bool(reuse_existing and not force_update),
        force_update=force_update)
    if reasons:
        raise ExternalOnboardingError("runtime_dir_ownership_conflict")
    out_dir, clean = _output_dir(root, mode, state_dir)
    cfg_path = out_dir / _CONFIG_NAME
    snap_path = out_dir / _SNAPSHOT_NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    # Never run WAL under .git/; atomic replace guarantees zero partial writes inside git metadata.
    use_wal = False if resolve_git_common_dir(root) is not None else (mode == "active" and state_dir is None)
    with locked_file(cfg_path, lock_error_factory=lambda: ExternalOnboardingError("config_lock_failed")):
        existed = cfg_path.is_file()
        if existed and not force_update:
            if not reuse_existing:
                raise ExternalOnboardingError("already_onboarded")
            existing = _load_existing_config(cfg_path)
            pid, port, effective_mode = _reused_fields(project_id, existing, inspection, requested_port, mode)
            if mode == "active":
                _verify_onboard_active(root, pid, owner_proof, owner_key_path)
            elif effective_mode == "active":
                ok, _reason = validate_persisted_mode_authorization(
                    root, existing, project_id=pid, config_path=cfg_path, key_path=owner_key_path)
                if not ok:
                    effective_mode = "observe"
            _publish(root, out_dir, ((snap_path, inspection),), use_wal=use_wal)
            return _bind_receipt(pid, effective_mode, root, cfg_path, snap_path, clean, existing, inspection, port, registry_path, "reused_existing", True)
        port = requested_port if requested_port is not None else 8765
        pid = _resolve_project_id(project_id, inspection)
        mode_auth = _verify_onboard_active(root, pid, owner_proof, owner_key_path) if mode == "active" else None
        config = _project_config(pid, mode, inspection, port, mode_authorization=mode_auth)
        _publish(root, out_dir, ((snap_path, inspection), (cfg_path, config)), use_wal=use_wal)
        status = "force_updated" if existed else "created"
        return _bind_receipt(pid, mode, root, cfg_path, snap_path, clean, config, inspection, port, registry_path, status, False)
