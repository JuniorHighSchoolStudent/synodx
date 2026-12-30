"""Extracted submodule ``session_plugins_bootstrap_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

from pathlib import Path
from synodx.interfaces.dashboard.dashboard_mobile_routes import publish_cursor
from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
from synodx.telemetry.bootstrap.bootstrap_optimization_engine import (
    build_hub_bootstrap_job_descriptor,
    ingest_runtime_observations,
)
from synodx.interfaces.dashboard.dashboard_snapshot_service import (
    build_cost_quota_observability,
    build_gc_health_projection,
)
from synodx.interfaces.dashboard.dashboard_viewer_redaction import (
    redact_bootstrap_eval_for_viewer,
    redact_cost_summary_for_viewer,
    redact_gc_health_for_viewer,
    redact_pool_quotas_for_viewer,
    redact_public_prior_for_viewer,
    redact_token_summary_for_viewer,
    redact_trellis_context_for_viewer,
)
from synodx.policy.config.layered_config_manager import (
    LayeredConfigError,
    apply_config_patch,
    read_project_layer_config,
)
from synodx.policy.lifecycle.runtime_gc_policy import RuntimeGcPolicyError
from synodx.telemetry.gc.runtime_lifecycle_scanner import summarize_runtime_lifecycle
from synodx.storage.ledgers.store_bootstrap_lessons import (
    BootstrapLedgerCorruptError,
    get_bootstrap_summary,
    list_lessons,
    stop_or_rollback_l2_trial,
)
from synodx.telemetry.bootstrap.trellis_dispatch_context import build_trellis_dispatch_context
from synodx.telemetry.bootstrap.trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)

from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError,
    _count_turn_states,
    _effective_view,
    _query_first,
    _read_actor,
    _read_body,
    _require_owner,
    _state,
    _target,
)


def _plugin_metadata(root, effective: dict, *,
                     in_flight_attempts: int = 0) -> tuple[list[dict], dict]:
    enabled = effective.get("enabled_plugins")
    enabled = [item for item in enabled if isinstance(item, str)] if isinstance(enabled, (list, tuple)) else []
    state = resolve_trellis_plugin_state(effective, in_flight_attempts=in_flight_attempts)
    index = index_trellis_workspace(root, enabled=(state == "enabled"))
    trellis = {
        "plugin_id": TRELLIS_PLUGIN_ID,
        "state": state,
        "active": bool(index.get("active")),
        "spec_count": len(index.get("specs") or []),
        "task_count": len(index.get("tasks") or []),
        "truncated": bool(index.get("truncated")),
        "skipped_unsafe": int(index.get("skipped_unsafe") or 0),
    }
    rows = [trellis]
    from synodx.interfaces.dashboard.plugin_metadata_helpers import build_domain_role_plugin_row
    from synodx.policy.config.domain_role_pack_policy import DOMAIN_ROLE_PACK_PLUGIN_ID
    rows.append(build_domain_role_plugin_row(root, effective, in_flight_attempts=in_flight_attempts))
    for plugin_id in enabled:
        if plugin_id and plugin_id not in (TRELLIS_PLUGIN_ID, DOMAIN_ROLE_PACK_PLUGIN_ID):
            rows.append({
                "plugin_id": plugin_id,
                "state": "enabled",
                "active": True,
                "spec_count": 0,
                "task_count": 0,
                "truncated": False,
                "skipped_unsafe": 0,
            })
    return rows, index


def _attach_trellis_task_files(root, effective: dict, index: dict) -> None:
    tasks = index.get("tasks") if isinstance(index, dict) else None
    if not isinstance(tasks, list):
        return
    found = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        name = task.get("task_name") or task.get("task_id")
        if not isinstance(name, str) or not name:
            continue
        try:
            context = build_trellis_dispatch_context(
                root, effective, role_kind="all", trellis_task=name)
        except (OSError, ValueError):
            continue
        for ref in context.get("refs") or []:
            if (isinstance(ref, dict)
                    and str(ref.get("path") or "").startswith(".trellis/tasks/")):
                found[ref["path"]] = ref
    if found:
        index["task_files"] = [found[path] for path in sorted(found)]


def _project_layer_config(root, cfg) -> tuple[dict, str | None]:
    try:
        return read_project_layer_config(
            Path(root), project_config_path=cfg.get("project_config_path"))
    except (LayeredConfigError, OSError, ValueError):
        raise SessionRouteError("config_unavailable", 500) from None


def _read_gc_health(root, effective) -> dict:
    """Best-effort read-only GC projection; never block the plugins route."""
    try:
        summary = summarize_runtime_lifecycle(
            Path(root), policy=effective.get("runtime_gc_policy"), fast_mode=True)
        return build_gc_health_projection(summary)
    except (OSError, ValueError, RuntimeGcPolicyError):
        return {
            "metrics_status": "unknown_read_error",
            "resumable_count": None, "gc_candidate_count": None,
            "reclaimable_bytes": None, "bloat_warning": None,
            "fast_mode": True, "deep_scan_skipped": False,
            "resumable_items": [],
        }


def _plugins(handler, selector) -> dict:
    actor = _read_actor(handler)
    root, _entry, cfg, project_id = _target(handler, selector)
    view = _effective_view(root, cfg)
    effective = view.get("effective") or {}
    project_sha = view.get("project_sha256")
    _queued, in_flight = _count_turn_states(root)
    role = actor.get("role") or "viewer"
    rows, index = _plugin_metadata(root, effective, in_flight_attempts=in_flight)
    observability = build_cost_quota_observability(
        Path(root), global_config_path=cfg.get("global_config_path"),
        project_config_path=cfg.get("project_config_path"),
        effective_config=effective)
    gc_health = _read_gc_health(root, effective)
    payload = {
        "schema": "plugins-view/1", "project_id": project_id,
        "role": role, "viewer": role == "viewer", "redacted": role == "viewer",
    }
    if role == "viewer":
        payload["plugins"] = [
            {key: row[key] for key in ("plugin_id", "state", "spec_count", "task_count", "role_count") if key in row}
            for row in rows
        ]
        payload["cost_summary"] = redact_cost_summary_for_viewer(
            observability["cost_summary"])
        payload["pool_quotas"] = redact_pool_quotas_for_viewer(
            observability["pool_quotas"])
        payload["token_summary"] = redact_token_summary_for_viewer(
            observability["token_summary"])
        payload["public_prior"] = redact_public_prior_for_viewer(
            observability["public_prior"])
        payload["gc_health"] = redact_gc_health_for_viewer(gc_health)
        return payload
    indexed_files = list(index.get("specs") or []) + list(index.get("tasks") or [])
    for row in rows:
        row["version"] = project_sha
        row["etag"] = project_sha
        if row.get("plugin_id") == TRELLIS_PLUGIN_ID:
            row["indexed_files"] = indexed_files
    project_raw, _project_layer_sha = _project_layer_config(root, cfg)
    raw_enabled = project_raw.get("enabled_plugins")
    project_enabled = (
        [item for item in raw_enabled if isinstance(item, str)]
        if isinstance(raw_enabled, (list, tuple)) else [])
    payload["plugins"] = rows
    payload["project_sha256"] = project_sha
    payload["enabled_plugins"] = list(effective.get("enabled_plugins") or [])
    payload["project_enabled_plugins"] = project_enabled
    payload["plugin_configs"] = dict(effective.get("plugin_configs") or {})
    payload["trellis_index"] = index
    _attach_trellis_task_files(root, effective, index)
    payload["cost_summary"] = observability["cost_summary"]
    payload["pool_quotas"] = observability["pool_quotas"]
    payload["roster_drift_alerts"] = observability["roster_drift_alerts"]
    payload["cost_quota_policy_source"] = observability["cost_quota_policy_source"]
    payload["cost_quota_policy_digest"] = observability["cost_quota_policy_digest"]
    payload["token_summary"] = observability["token_summary"]
    payload["public_prior"] = observability["public_prior"]
    payload["gc_health"] = gc_health
    return payload


def _expected_sha_argument(handler, payload) -> str | None:
    keys = ("expected_sha256", "expected_version", "cas_version")
    present = [key for key in keys if key in payload]
    if_match = handler.headers.get("If-Match")
    if not present and if_match is None:
        raise SessionRouteError("expected_sha256_required", 400)
    if present:
        raw = payload[present[0]]
        if raw is None:
            return None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        raise SessionRouteError("expected_sha256_required", 400)
    if isinstance(if_match, str) and if_match.strip():
        return if_match.strip()
    raise SessionRouteError("expected_sha256_required", 400)


def _apply_plugin_toggle(handler, root, cfg, patch, expected_sha_arg) -> dict:
    patch_kwargs = {
        "target_scope": "project", "expected_sha256": expected_sha_arg, "require_cas": True,
        "global_config_path": cfg.get("global_config_path"),
        "project_config_path": cfg.get("project_config_path"),
    }
    lock = _state(handler).get("write_lock")
    if lock is not None:
        with lock:
            return apply_config_patch(Path(root), patch, **patch_kwargs)
    return apply_config_patch(Path(root), patch, **patch_kwargs)


def _toggle_plugin(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    plugin_id = payload.get("plugin_id")
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        raise SessionRouteError("invalid_plugin_id", 400)
    plugin_id = plugin_id.strip()
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise SessionRouteError("invalid_enabled_flag", 400)
    expected_sha_arg = _expected_sha_argument(handler, payload)
    root, _entry, cfg, project_id = _target(handler, chosen)
    if expected_sha_arg is None:
        updated = [plugin_id] if enabled else []
    else:
        project_raw, _project_layer_sha = _project_layer_config(root, cfg)
        raw_enabled = project_raw.get("enabled_plugins")
        updated = [item for item in raw_enabled if isinstance(item, str)] if isinstance(raw_enabled, (list, tuple)) else []
        if enabled:
            if plugin_id not in updated:
                updated.append(plugin_id)
        else:
            updated = [item for item in updated if item != plugin_id]
    applied = _apply_plugin_toggle(
        handler, root, cfg, {"enabled_plugins": updated}, expected_sha_arg)
    publish_cursor(handler, "plugin_toggled", {
        "project_id": project_id, "plugin_id": plugin_id, "enabled": enabled,
    })
    return {
        "ok": True, "project_id": project_id, "plugin_id": plugin_id, "enabled": enabled,
        "applied_sha256": applied["applied_sha256"], "enabled_plugins": updated,
    }


def _trellis_context_for_status(root, cfg) -> dict:
    effective = _effective_view(root, cfg).get("effective") or {}
    try:
        context = build_trellis_dispatch_context(
            root, effective, role_kind="all")
    except (OSError, ValueError):
        context = None
    if not isinstance(context, dict):
        context = {
            "schema": "trellis-dispatch-context/1",
            "plugin_state": "unknown",
            "active": False,
            "material_paths": [],
            "refs": [],
            "spec_count": 0,
            "task_info": None,
            "citation_only": True,
            "diagnostics": [],
        }
    context = dict(context)
    context.setdefault("plugin_id", TRELLIS_PLUGIN_ID)
    try:
        state = resolve_trellis_plugin_state(effective)
        index = index_trellis_workspace(root, enabled=(state == "enabled"))
        task_count = len(index.get("tasks") or [])
    except (OSError, ValueError):
        task_count = 0
    context["task_count"] = task_count
    return context


def _bootstrap_status(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    chosen = _query_first(query, "project_id") or selector
    root, _entry, cfg, project_id = _target(handler, chosen)
    role = actor.get("role") or "viewer"
    try:
        summary = get_bootstrap_summary(root)
        hub_job = build_hub_bootstrap_job_descriptor(root)
        lessons = [
            {**lesson, "citation_only": True}
            for lesson in list_lessons(root) if isinstance(lesson, dict)
        ]
    except BootstrapLedgerCorruptError:
        error_payload = {
            "ok": False,
            "status": "ledger_corrupt",
            "ledger_corrupt": True,
            "code": "bootstrap_ledger_corrupt",
        }
        if role == "viewer":
            error_payload["redacted"] = True
        raise SessionRouteError(
            "bootstrap_ledger_corrupt", 500, payload=error_payload) from None
    eval_payload = {
        "schema": "bootstrap-eval-status/1",
        "status": "ok",
        "ledger_corrupt": False,
        "summary": summary,
        "hub_job": hub_job,
        "lessons": lessons,
    }
    trellis_context = _trellis_context_for_status(root, cfg)
    if role == "viewer":
        return {
            "ok": True,
            "status": "ok",
            "project_id": project_id,
            "bootstrap_eval": redact_bootstrap_eval_for_viewer(eval_payload),
            "trellis_context": redact_trellis_context_for_viewer(trellis_context),
            "viewer": True,
            "redacted": True,
        }
    return {
        "ok": True,
        "status": "ok",
        "project_id": project_id,
        "bootstrap_eval": eval_payload,
        "trellis_context": trellis_context,
    }


def _bootstrap_ingest(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    del payload
    root, _entry, _cfg, project_id = _target(handler, chosen)
    result = ingest_runtime_observations(root)
    if result.get("added", 0) > 0:
        publish_cursor(handler, "bootstrap_observations_ingested", {
            "project_id": project_id,
            "event_type": "bootstrap_observations_ingested",
            "status": "ok",
            "added": result.get("added"),
            "total_observations": result.get("total_observations"),
        })
    return {"ok": True, "project_id": project_id, **result}


def _bootstrap_l2_rollback(handler, body, selector) -> dict:
    _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    trial_id = payload.get("trial_id")
    reason = payload.get("reason")
    if not isinstance(trial_id, str) or not trial_id.strip():
        raise SessionRouteError("invalid_trial_id", 400)
    if not isinstance(reason, str) or not reason.strip():
        raise SessionRouteError("invalid_reason", 400)
    root, _entry, _cfg, project_id = _target(handler, chosen)
    try:
        result = stop_or_rollback_l2_trial(
            root, trial_id.strip(), reason=reason.strip(), rollback=True)
    except BootstrapPolicyError as error:
        code = getattr(error, "code", None) or str(error)
        if code == "trial_not_found":
            raise SessionRouteError("trial_not_found", 404) from None
        raise SessionRouteError(code, 400) from None
    publish_cursor(handler, "bootstrap_l2_trial_rolled_back", {
        "project_id": project_id,
        "event_type": "bootstrap_l2_trial_rolled_back",
        "trial_id": result.get("trial_id"),
        "status": result.get("status"),
    })
    return {
        "ok": True,
        "project_id": project_id,
        "trial_id": result.get("trial_id"),
        "status": result.get("status"),
        "trial": result.get("trial"),
        "baseline_snapshot": result.get("baseline_snapshot"),
    }
