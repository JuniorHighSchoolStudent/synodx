"""Extracted submodule ``session_plan_review_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from synodx.telemetry.trace.trace_plan_closure import _project_plan
from synodx.telemetry.trace.trace_lane_registry import (
    load_merged_plan_review_ledger, plan_activity_ms, plan_sha256 as _trace_plan_sha,
)
from synodx.interfaces.dashboard.dashboard_mobile_routes import publish_cursor
from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError, _plan_ledger_path, _query_first, _read_actor, _read_body,
    _require_operator, _require_owner, _state, _target,
)
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_review_primitives import (
    PlanCrossReviewEngineError, _confine_project_output_path,
)
from synodx.policy.config.layered_config_manager import default_project_config_path
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError


def _plan_review_max_total_dirs(handler) -> int:
    state = _state(handler)
    options = state.get("snapshot_options") if isinstance(state, dict) else None
    raw = options.get("plan_review_max_total_dirs") if isinstance(options, dict) else None
    if raw is None or isinstance(raw, bool):
        return 512
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 512
    return max(0, value)


def _merged_plan_ledger(handler, root) -> dict:
    return load_merged_plan_review_ledger(
        root,
        primary_ledger_path=_plan_ledger_path(root),
        max_total_dirs=_plan_review_max_total_dirs(handler),
    )


def _parse_plan_pagination(query) -> tuple[int, int]:
    def _value(key: str, default: int) -> int:
        raw = _query_first(query, key)
        if raw is None or raw == "":
            return default
        if isinstance(raw, bool):
            raise SessionRouteError("invalid_pagination", 400)
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise SessionRouteError("invalid_pagination", 400) from None
    offset = _value("offset", 0)
    limit = _value("limit", 32)
    if offset < 0 or not 1 <= limit <= 128:
        raise SessionRouteError("invalid_pagination", 400)
    return offset, limit


def _diag_count(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def _diag_len(value) -> int:
    return len(value) if isinstance(value, (list, tuple)) else 0


def _plan_diagnostics(merged, role: str, *,
                      extra_warnings=()) -> dict:
    raw = merged.get("diagnostics") if isinstance(merged, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    warnings = [item for item in (raw.get("warnings") or [])
                if isinstance(item, str)]
    for warning in extra_warnings:
        if isinstance(warning, str) and warning not in warnings:
            warnings.append(warning)
    result = {
        "corrupt": _diag_count(raw.get("corrupt")),
        "unreadable": _diag_count(raw.get("unreadable")),
        "truncated": bool(raw.get("truncated")),
        "complete_scan": bool(merged.get("complete_scan"))
        if isinstance(merged, dict) else False,
        "scanned_dirs": _diag_count(merged.get("scanned_dirs"))
        if isinstance(merged, dict) else 0,
        "total_request_dirs": _diag_count(merged.get("total_request_dirs"))
        if isinstance(merged, dict) else 0,
        "unsafe_path_count": _diag_len(raw.get("unsafe_paths")),
        "receipt_mismatch_count": _diag_len(raw.get("receipt_mismatches")),
        "version_conflict_count": _diag_len(raw.get("version_conflicts")),
        "warnings": warnings,
    }
    if role != "viewer":
        result["unsafe_paths"] = copy.deepcopy(
            list(raw.get("unsafe_paths") or []))
        result["receipt_mismatches"] = copy.deepcopy(
            list(raw.get("receipt_mismatches") or []))
        result["version_conflicts"] = copy.deepcopy(
            list(raw.get("version_conflicts") or []))
    return result


def _plan_entry_sort_key(record) -> tuple:
    if not isinstance(record, dict):
        return (0.0, "", "")
    return (
        -float(plan_activity_ms(record)),
        str(record.get("plan_id") or ""),
        _trace_plan_sha(record),
    )


def _plan_reviews(handler, query, selector) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, project_id = _target(handler, selector)
    role = actor.get("role") or "viewer"
    offset, limit = _parse_plan_pagination(query)
    merged = _merged_plan_ledger(handler, root)
    conflicting = set(merged.get("conflicting_plan_ids") or [])
    entries = [item for item in (merged.get("entries") or [])
               if isinstance(item, dict)]
    entries.sort(key=_plan_entry_sort_key)
    projected = [
        _project_plan(
            record, str(record.get("plan_id") or ""), role,
            conflicting=str(record.get("plan_id") or "") in conflicting)
        for record in entries
    ]
    page = projected[offset:offset + limit]
    next_offset = offset + len(page)
    has_more = next_offset < len(projected)
    complete_scan = bool(merged.get("complete_scan"))
    conflicting_ids = list(merged.get("conflicting_plan_ids") or [])
    return {
        "schema": "plan-cross-review-projection/1",
        "project_id": project_id,
        "plan_count": len(projected),
        "plans": page,
        "complete_scan": complete_scan,
        "conflicting_plan_ids": [] if role == "viewer" else conflicting_ids,
        "conflicting_plan_count": len(conflicting_ids),
        "pagination": {
            "offset": offset,
            "limit": limit,
            "total_plans": len(projected),
            "scanned_dirs": merged.get("scanned_dirs"),
            "total_request_dirs": merged.get("total_request_dirs"),
            "complete_scan": complete_scan,
            "has_more": has_more,
            "next_offset": next_offset if has_more else None,
        },
        "diagnostics": _plan_diagnostics(merged, role),
    }


def _plan_wanted_sha(query) -> str | None:
    raw = _query_first(query, "plan_sha256")
    if raw is None:
        return None
    text = raw.strip() if isinstance(raw, str) else str(raw).strip()
    return text or None


def _plan_sha_list(matches, role: str) -> list[str]:
    if role == "viewer":
        return []
    values: list[str] = []
    for item in matches:
        sha = _trace_plan_sha(item)
        if sha and sha not in values:
            values.append(sha)
    return values


def _plan_not_found_error(plan_id: str, *, complete_scan: bool,
                          diagnostics: dict, code: str) -> SessionRouteError:
    payload = {
        "error": code,
        "code": code,
        "plan_id": plan_id,
        "scan_incomplete": not complete_scan,
        "complete_scan": bool(complete_scan),
        "diagnostics": diagnostics,
    }
    return SessionRouteError(code, 404, payload=payload)


def _plan_detail_by_sha(matches, plan_id: str, role: str, wanted_sha: str,
                        complete_scan: bool, conflicting: bool,
                        merged) -> dict:
    matched = next(
        (item for item in matches
         if _trace_plan_sha(item) == wanted_sha), None)
    if matched is not None:
        projection = _project_plan(
            matched, plan_id, role, conflicting=conflicting)
        projection["complete_scan"] = bool(complete_scan)
        projection["diagnostics"] = _plan_diagnostics(merged, role)
        return projection
    code = ("plan_not_found" if complete_scan
            else "plan_not_found_in_scanned_window")
    raise _plan_not_found_error(
        plan_id, complete_scan=complete_scan,
        diagnostics=_plan_diagnostics(merged, role), code=code)


def _plan_detail_incomplete(matches, plan_id: str, role: str,
                            merged) -> dict:
    raw_diag = merged.get("diagnostics") if isinstance(merged, dict) else None
    incomplete_extra = ["plan_ledger_scan_incomplete",
                        "unverified_plan_id_uniqueness"]
    if isinstance(raw_diag, dict) and raw_diag.get("truncated"):
        incomplete_extra.insert(0, "plan_ledger_scan_truncated")
    diagnostics = _plan_diagnostics(
        merged, role, extra_warnings=tuple(incomplete_extra))
    return {
        "schema": "plan-cross-review-detail/1",
        "plan_id": plan_id,
        "plan": None,
        "complete_scan": False,
        "unverified_plan_id_uniqueness": True,
        "ambiguous_plan_id": len(matches) > 1,
        "matched_version_count": len(matches),
        "matched_plan_sha256s": _plan_sha_list(matches, role),
        "diagnostics": diagnostics,
    }


def _plan_detail_conflict(matches, plan_id: str, role: str,
                          merged) -> dict:
    diagnostics = _plan_diagnostics(
        merged, role, extra_warnings=("plan_id_version_conflict",))
    return {
        "schema": "plan-cross-review-detail/1",
        "plan_id": plan_id,
        "plan": None,
        "complete_scan": True,
        "ambiguous_plan_id": True,
        "conflicting_version_count": len(matches),
        "conflicting_plan_sha256s": _plan_sha_list(matches, role),
        "diagnostics": diagnostics,
    }


def _plan_review_detail(handler, query, selector, plan_id: str) -> dict:
    actor = _read_actor(handler)
    root, _entry, _cfg, _project_id = _target(handler, selector)
    role = actor.get("role") or "viewer"
    merged = _merged_plan_ledger(handler, root)
    complete_scan = bool(merged.get("complete_scan"))
    versions = merged.get("versions_by_plan_id")
    raw_matches = versions.get(plan_id) if isinstance(versions, dict) else []
    matches = [item for item in (raw_matches or [])
               if isinstance(item, dict)]
    conflicting = plan_id in set(merged.get("conflicting_plan_ids") or [])
    wanted_sha = _plan_wanted_sha(query)
    if wanted_sha:
        return _plan_detail_by_sha(
            matches, plan_id, role, wanted_sha, complete_scan,
            conflicting, merged)
    if not complete_scan:
        return _plan_detail_incomplete(matches, plan_id, role, merged)
    if not matches:
        raise _plan_not_found_error(
            plan_id, complete_scan=True,
            diagnostics=_plan_diagnostics(merged, role),
            code="plan_review_not_found")
    if len(matches) > 1:
        return _plan_detail_conflict(matches, plan_id, role, merged)
    projection = _project_plan(
        matches[0], plan_id, role, conflicting=conflicting)
    projection["complete_scan"] = True
    projection["ambiguous_plan_id"] = False
    projection["diagnostics"] = _plan_diagnostics(merged, role)
    return projection


def _normalize_route_project_config_path(root: Path, raw_cfg_path) -> Path | None:
    if raw_cfg_path is None:
        return None
    cand = Path(raw_cfg_path)
    try:
        default_cfg = default_project_config_path(root)
        same = (
            os.path.normcase(os.path.abspath(str(cand.resolve(strict=False))))
            == os.path.normcase(os.path.abspath(str(default_cfg.resolve(strict=False))))
        )
    except (OSError, TypeError, ValueError):
        same = False
    return None if (same and not cand.is_file()) else cand


def _run_plan_review_route(handler, body, selector) -> dict:
    _require_operator(handler)
    payload, chosen = _read_body(handler, body, selector)
    root, _entry, cfg, project_id = _target(handler, chosen)
    raw_author = payload.get("author_family")
    if isinstance(raw_author, str):
        author_family = raw_author.strip()
    elif isinstance(raw_author, list):
        author_family = [str(x).strip() for x in raw_author if isinstance(x, str) and str(x).strip()]
    else:
        author_family = ""
    if not author_family:
        raise SessionRouteError("author_family_required", 400)
    metadata = payload.get("review_metadata")
    if "review_metadata" in payload and not isinstance(metadata, dict):
        raise SessionRouteError("invalid_review_metadata", 400)
    plan_md = payload.get("plan_markdown")
    if (not metadata or metadata.get("kind") == "architecture_change") and (not isinstance(plan_md, str) or not plan_md.strip()):
        raise SessionRouteError("plan_markdown_required", 400)
    raw_ws = payload.get("write_set")
    if raw_ws is not None and (not isinstance(raw_ws, list) or any(not isinstance(x, str) or not x.strip() for x in raw_ws)):
        raise SessionRouteError("invalid_write_set", 400)
    ws = [x.strip() for x in raw_ws] if isinstance(raw_ws, list) else None
    raw_crit = payload.get("acceptance_criteria")
    if raw_crit is not None and (not isinstance(raw_crit, list) or any(not isinstance(x, str) or not x.strip() for x in raw_crit)):
        raise SessionRouteError("invalid_acceptance_criteria", 400)
    criteria = [x.strip() for x in raw_crit] if isinstance(raw_crit, list) else None
    mode_raw = str(payload.get("cross_review_mode") or "always").strip()
    req_priors = payload.get("require_external_priors", True)
    if not isinstance(req_priors, bool):
        raise SessionRouteError("invalid_require_external_priors", 400)
    supersedes = None
    if "supersedes" in payload:
        raw_sup = payload.get("supersedes")
        if not isinstance(raw_sup, str) or not raw_sup.strip():
            raise SessionRouteError("invalid_supersedes", 400)
        supersedes = raw_sup.strip()
    if metadata is None and not supersedes:
        raise SessionRouteError("review_metadata_required", 400)
    try:
        result = run_automated_plan_cross_review(
            root, author_family=author_family, plan_markdown=plan_md, review_metadata=metadata,
            task_id=payload.get("task_id"), core_gate_files=CORE_GATE_FILES,
            plan_id=payload.get("plan_id"), goal_digest=payload.get("goal_digest"),
            acceptance_criteria=criteria, write_set=ws,
            external_priors=payload.get("external_priors"), require_external_priors=req_priors,
            cross_review_mode=mode_raw, supersedes=supersedes, ledger_path=_plan_ledger_path(root),
            global_config_path=cfg.get("global_config_path"),
            project_config_path=_normalize_route_project_config_path(root, cfg.get("project_config_path")),
        )
    except (PlanCrossReviewPolicyError, PlanCrossReviewEngineError) as exc:
        status = 409 if exc.code == "plan_review_stall_escalation_required" else 400
        raise SessionRouteError(exc.code, status, payload={"error": exc.code, "code": exc.code, "message": str(exc)}) from None
    event = "review_routed" if result.get("new_plan_review") is False else "plan_cross_review_completed"
    publish_cursor(handler, event, {
        "project_id": project_id, "plan_id": result.get("plan_id"),
        "state": result.get("state"), "approved": result.get("approved"),
    })
    return result


def _resume_stalled_plan_review_route(handler, body, selector) -> dict:
    from synodx.orchestration.plan_review.plan_cross_review_engine import resume_stalled_plan_review
    actor = _require_owner(handler)
    payload, chosen = _read_body(handler, body, selector)
    raw_pid, raw_reason = payload.get("plan_id"), payload.get("reason")
    plan_id = raw_pid.strip() if isinstance(raw_pid, str) else ""
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    if not plan_id or not reason:
        raise SessionRouteError("plan_id_and_reason_required", 400)
    root, _entry, cfg, project_id = _target(handler, chosen)
    if "ledger_path" in payload:
        raw_lp = payload.get("ledger_path")
        if not isinstance(raw_lp, str) or not raw_lp.strip():
            raise SessionRouteError("invalid_ledger_path", 400)
        try:
            target_ledger = _confine_project_output_path(root, Path(raw_lp.strip()), "invalid_ledger_path")
        except PlanCrossReviewEngineError:
            raise SessionRouteError("invalid_ledger_path", 400) from None
        resolved_root = root.resolve(strict=False)
        resolved_ledger = target_ledger.resolve(strict=False)
        if resolved_ledger == resolved_root or not resolved_ledger.is_relative_to(resolved_root):
            raise SessionRouteError("invalid_ledger_path", 400)
    else:
        target_ledger = _plan_ledger_path(root)
    try:
        resumed = resume_stalled_plan_review(
            target_ledger, plan_id=plan_id,
            actor_id=str(actor.get("actor_id") or "owner"), reason=reason,
            added_rounds=payload.get("added_rounds"), added_cost_usd=payload.get("added_cost_usd"),
            project_root=root, global_config_path=cfg.get("global_config_path"),
            project_config_path=_normalize_route_project_config_path(root, cfg.get("project_config_path")),
        )
    except PlanCrossReviewEngineError as exc:
        bad_input = ("plan_cross_review_mode_unverifiable", "invalid_added_rounds", "invalid_added_cost_usd")
        status = 400 if exc.code in bad_input else 409
        raise SessionRouteError(exc.code, status, payload={"error": exc.code, "code": exc.code, "message": str(exc)}) from None
    publish_cursor(handler, "plan_review_stall_resumed", {"project_id": project_id, "plan_id": plan_id})
    return {"ok": True, "project_id": project_id, **resumed}
