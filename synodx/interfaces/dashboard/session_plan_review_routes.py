"""Extracted submodule ``session_plan_review_routes`` from ``dashboard_session_routes.py``."""

from __future__ import annotations

import copy
from synodx.telemetry.trace.trace_plan_closure import _project_plan
from synodx.telemetry.trace.trace_lane_registry import (
    load_merged_plan_review_ledger,
    plan_activity_ms,
    plan_sha256 as _trace_plan_sha,
)

from synodx.interfaces.dashboard.session_route_common import (
    SessionRouteError,
    _plan_ledger_path,
    _query_first,
    _read_actor,
    _state,
    _target,
)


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
