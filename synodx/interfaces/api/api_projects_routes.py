"""Layer 6 outer: multi-project registry and workspace overview routes."""
from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.api.api_response_envelope import _send_json, _server_state, error_envelope, is_viewer_role, merge_query_selector, ok_envelope, resolve_project_selector, resolve_read_actor_role, resolve_server_allowed_project_ids, send_permission_denied
from synodx.interfaces.dashboard.dashboard_control_center_routes import _global_import_policy
from synodx.interfaces.dashboard.dashboard_mobile_routes import AuthDenied, authorize_read, resolve_actor
from synodx.interfaces.dashboard.dashboard_session_routes import _raw_query_map
from synodx.policy.lifecycle.device_pairing_policy import DevicePairingError
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.orchestration.projects.project_external_onboarder import ExternalOnboardingError, import_remote_project, inspect_allowed_project, onboard_external_project

_SAFE_CODE_RE = re.compile(r"^[a-z0-9_.-]+$")
_MAX_BATCH_ITEMS = 20


def _safe_reason(exc: BaseException, default: str) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _SAFE_CODE_RE.fullmatch(code.strip()):
        return code.strip()
    return default


def _registered_projects(handler, allowed: tuple[str, ...] | None) -> list[dict]:
    state = _server_state(handler)
    entries = list_registered_projects(
        registry_path=state.get("registry_path"), primary_root=state.get("root"))
    if allowed is None:
        return entries
    return [entry for entry in entries if entry.get("project_id") in allowed]


def _live_effective_mode(entry: Mapping, state: Mapping | None) -> str:
    target = entry.get("target_root")
    if not target or not Path(str(target)).is_dir():
        return "observe"
    cfg = state.get("config") if isinstance(state, Mapping) and isinstance(state.get("config"), Mapping) else {}
    primary = Path(str(state.get("root"))).resolve() if isinstance(state, Mapping) and state.get("root") else None
    is_primary = primary is not None and Path(str(target)).resolve() == primary
    p_cfg = cfg.get("project_config_path") if is_primary else (Path(entry["config_path"]) if entry.get("config_path") else None)
    try:
        view = load_effective_config(
            Path(str(target)), global_config_path=cfg.get("global_config_path"),
            project_config_path=p_cfg)
        return str((view.get("effective") or {}).get("mode") or "observe")
    except (LayeredConfigError, OSError, ValueError, TypeError):
        return "observe"


def _public_project(entry: Mapping, *, viewer: bool, is_primary: bool, state: Mapping | None = None) -> dict:
    target = entry.get("target_root")
    healthy = entry.get("healthy")
    if not isinstance(healthy, bool):
        healthy = bool(target and Path(target).is_dir())
    return {
        "project_id": entry.get("project_id"),
        "display_name": str(entry.get("display_name") or entry.get("project_id") or ""),
        "mode": _live_effective_mode(entry, state),
        "healthy": healthy,
        "is_primary": bool(is_primary),
        "target_root": None if viewer else target,
        "config_path": None if viewer else entry.get("config_path"),
    }


def _project_scope(projects: list[dict], allowed: tuple[str, ...] | None, scope: str) -> dict:
    return {
        "mode": scope,
        "project_ids": [item["project_id"] for item in projects],
        "restricted": allowed is not None,
    }


def _projects_get(handler, viewer: bool, allowed: tuple[str, ...] | None, selector: str | None) -> None:
    state = _server_state(handler)
    entries = _registered_projects(handler, allowed)
    primary_raw = state.get("root")
    primary_root = str(Path(primary_raw).resolve()) if primary_raw else None
    projects = [
        _public_project(entry, viewer=viewer, is_primary=(
            entry.get("target_root") == primary_root or (primary_root is None and index == 0)),
            state=state)
        for index, entry in enumerate(entries)
    ]
    visible_ids = {item["project_id"] for item in projects}
    active = selector if selector in visible_ids else next(iter(visible_ids), None)
    payload = {
        "projects": projects,
        "total": len(projects),
        "active_project_id": active,
    }
    _send_json(handler, 200, ok_envelope(
        payload,
        schema="synodx-projects-list/2",
        revision=state.get("version", 0),
        project_scope=_project_scope(projects, allowed, "all"),
        viewer_redacted=viewer,
        empty_state=({"code": "no_visible_projects"} if not projects else None),
    ))


def _effective_pool_gates(handler, state: Mapping) -> Mapping | None:
    """Prefer coop_state gates, else load effective config; None stays unknown (N03)."""
    config = state.get("config") if isinstance(state.get("config"), Mapping) else {}
    gates = config.get("pool_gates")
    if isinstance(gates, Mapping):
        return gates
    root = state.get("root")
    if not root:
        return None
    try:
        view = load_effective_config(
            Path(root), global_config_path=config.get("global_config_path"),
            project_config_path=config.get("project_config_path"))
    except (LayeredConfigError, OSError, ValueError, TypeError):
        return None
    effective = view.get("effective") if isinstance(view, Mapping) else None
    gates = effective.get("pool_gates") if isinstance(effective, Mapping) else None
    return gates if isinstance(gates, Mapping) else None


def _pools_summary(handler, state: Mapping, viewer: bool) -> dict:
    gates = _effective_pool_gates(handler, state)
    if gates is None:
        unknown = {"enabled_count": None, "disabled_count": None, "status": "unknown"}
        if viewer:
            return unknown
        return {"enabled": None, "disabled": None, **unknown}
    enabled = [str(name) for name, value in gates.items() if bool(value)]
    disabled = [str(name) for name, value in gates.items() if not bool(value)]
    if viewer:
        return {"enabled_count": len(enabled), "disabled_count": len(disabled)}
    return {"enabled": enabled, "disabled": disabled,
            "enabled_count": len(enabled), "disabled_count": len(disabled)}


def _queue_summary(state: Mapping) -> dict:
    raw = state.get("queue_summary")
    valid = raw if isinstance(raw, Mapping) else None
    summary = {
        "active": raw.get("active") if valid else None,
        "pending": raw.get("pending") if valid else None,
        "revision": state.get("version", 0),
    }
    if valid is None:
        summary["status"] = "unknown"
    return summary


def _workspace_overview_get(handler, viewer: bool, allowed: tuple[str, ...] | None, selector: str | None) -> None:
    state = _server_state(handler)
    entries = _registered_projects(handler, allowed)
    primary_raw = state.get("root")
    primary_root = str(Path(primary_raw).resolve()) if primary_raw else None
    projects = [
        _public_project(entry, viewer=viewer, is_primary=(
            entry.get("target_root") == primary_root or (primary_root is None and index == 0)),
            state=state)
        for index, entry in enumerate(entries)
    ]
    active = next((item for item in projects if item["project_id"] == selector), None)
    if active is None:
        active = projects[0] if projects else None
    empty_state = {"code": "no_visible_projects"} if not projects else None
    revision = state.get("version", 0)
    payload = {
        "projects": projects,
        "active_project": active,
        "pools_summary": _pools_summary(handler, state, viewer),
        "queue_summary": _queue_summary(state),
        "revision": revision,
        "empty_state": empty_state,
    }
    _send_json(handler, 200, ok_envelope(
        payload,
        schema="synodx-workspace-overview/1",
        revision=revision,
        project_scope=_project_scope(projects, allowed, "all"),
        viewer_redacted=viewer,
        empty_state=empty_state,
    ))


def _resolve_view_project(handler, query: Mapping, selector: str | None) -> str | None:
    qmap = merge_query_selector(_raw_query_map(handler, query), selector)
    try:
        resolved, _target_root, canonical_selector = resolve_project_selector(handler, qmap)
    except PermissionError:
        send_permission_denied(handler)
        return None
    except ValueError as exc:
        code = getattr(exc, "code", None)
        code = code if isinstance(code, str) and code.isidentifier() else "invalid_project_selector"
        _send_json(handler, 400, error_envelope(code))
        return None
    return canonical_selector


def handle_projects_and_workspace_get(handler, path: str, query: Mapping, selector: str | None) -> bool:
    """Handle GET /api/v1/projects and /api/v1/workspace/overview."""
    if path not in ("/api/v1/projects", "/api/v1/workspace/overview"):
        return False
    if not authorize_read(handler):
        return True
    viewer = is_viewer_role(resolve_read_actor_role(handler))
    allowed = resolve_server_allowed_project_ids(handler)
    canonical = _resolve_view_project(handler, query, selector)
    if canonical is None:
        return True
    if path == "/api/v1/projects":
        _projects_get(handler, viewer, allowed, canonical)
    else:
        _workspace_overview_get(handler, viewer, allowed, canonical)
    return True


def _import_local(item: Mapping, index: int, roots: list, state: Mapping, port: int) -> dict:
    mode = item.get("mode", "observe")
    if mode != "observe":
        return {"index": index, "reason_code": "initial_onboard_must_be_observe"}
    target = str(item["target_root"]).strip()
    try:
        inspect_allowed_project(target, allowed_import_roots=roots)
        result = onboard_external_project(
            Path(target), mode="observe", dashboard_port=port,
            registry_path=state.get("registry_path"))
        return {"index": index, "project_id": result.get("project_id")}
    except (ExternalOnboardingError, LayeredConfigError, ValueError, OSError, RuntimeError) as exc:
        return {"index": index, "reason_code": _safe_reason(exc, "local_import_failed")}


def _import_remote(item: Mapping, index: int, roots: list, hosts: list, state: Mapping) -> dict:
    dest_parent = item.get("dest_parent")
    dest_name = item.get("dest_name")
    if not isinstance(dest_parent, str) or not dest_parent.strip():
        return {"index": index, "reason_code": "dest_parent_required"}
    if dest_name is not None and not isinstance(dest_name, str):
        return {"index": index, "reason_code": "invalid_dest_name"}
    try:
        result = import_remote_project(
            str(item["repo_url"]).strip(),
            dest_parent=Path(dest_parent.strip()), dest_name=dest_name,
            allowed_import_roots=roots, allowed_remote_hosts=hosts,
            registry_path=state.get("registry_path"))
        return {"index": index, "project_id": result.get("project_id")}
    except (ExternalOnboardingError, LayeredConfigError, ValueError, OSError, RuntimeError) as exc:
        return {"index": index, "reason_code": _safe_reason(exc, "remote_import_failed")}


def _import_one_item(item, index: int, roots: list, hosts: list, state: Mapping, port: int) -> dict:
    if not isinstance(item, Mapping):
        return {"index": index, "reason_code": "invalid_batch_import_item"}
    target = item.get("target_root")
    if isinstance(target, str) and target.strip():
        return _import_local(item, index, roots, state, port)
    repo = item.get("repo_url")
    if isinstance(repo, str) and repo.strip():
        return _import_remote(item, index, roots, hosts, state)
    return {"index": index, "reason_code": "invalid_batch_import_item"}


def _initial_observe_violations(items: list) -> list[dict]:
    """M05: upfront fail-closed check for both local and remote first-mount items."""
    return [
        {"index": index, "reason_code": "initial_onboard_must_be_observe"}
        for index, item in enumerate(items)
        if isinstance(item, Mapping) and "mode" in item and item["mode"] != "observe"
    ]


def handle_projects_and_workspace_post(handler, path: str) -> bool:
    """Handle POST /api/v1/projects/batch-import with per-item isolation."""
    if path != "/api/v1/projects/batch-import":
        return False
    try:
        resolve_actor(handler, "owner")
    except (AuthDenied, DevicePairingError, ValueError, KeyError, AttributeError):
        send_permission_denied(handler, "owner_required")
        return True
    try:
        body = handler._body()
    except (ValueError, OSError, AttributeError):
        _send_json(handler, 400, error_envelope("invalid_batch_import_items"))
        return True
    items = body.get("items") if isinstance(body, Mapping) else None
    if not isinstance(items, list) or not (1 <= len(items) <= _MAX_BATCH_ITEMS):
        _send_json(handler, 400, error_envelope("invalid_batch_import_items"))
        return True
    violations = _initial_observe_violations(items)
    if violations:
        _send_json(handler, 403, error_envelope(
            "initial_onboard_must_be_observe", details={"violations": violations}))
        return True
    state = _server_state(handler)
    try:
        roots, hosts = _global_import_policy(handler)
    except (LayeredConfigError, ValueError, OSError):
        _send_json(handler, 400, error_envelope("invalid_import_policy"))
        return True
    port = getattr(getattr(handler, "server", None), "server_port", 8765)
    imported, failed = [], []
    for index, item in enumerate(items):
        outcome = _import_one_item(item, index, roots, hosts, state, port)
        if "reason_code" in outcome:
            failed.append({"index": outcome["index"], "reason_code": outcome["reason_code"]})
        else:
            imported.append(outcome.get("project_id"))
    projects = list_registered_projects(
        registry_path=state.get("registry_path"), primary_root=state.get("root"))
    _send_json(handler, 200, {
        "ok": True,
        "schema": "synodx-projects-batch-import/1",
        "imported": imported,
        "failed": failed,
        "projects": projects,
    })
    return True
