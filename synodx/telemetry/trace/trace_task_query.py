"""Extracted submodule ``trace_task_query`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_task_primitives import (
    _TASK_QUERY_STATUSES,
    _trace_actor_role,
    _trace_attach_turn_tasks_to_manifests,
    _trace_task_error,
    _trace_visibility_epoch,
)
from synodx.telemetry.trace.trace_git_ancestry import _trace_collect_turn_store_tasks
from synodx.telemetry.trace.trace_semantic_dirs import _trace_project_public_dto
from synodx.telemetry.trace.trace_manifest_projection import _trace_collect_manifest_tasks
from synodx.telemetry.trace.trace_task_detail_builder import (
    _trace_build_detail,
    _trace_decode_list_cursor,
    _trace_encode_list_cursor,
    _trace_list_revision,
    _trace_parse_bound_ms,
)


def _trace_collect_snapshot(
    root: Path,
    project_id: str,
    *,
    selected_runs: set[tuple[str, str]] | None = None,
    is_viewer: bool = False,
    salt: str = "",
    global_config_path=None,
) -> list[dict]:
    turn_tasks = _trace_collect_turn_store_tasks(
        root, project_id, global_config_path=global_config_path)
    manifest_tasks = _trace_collect_manifest_tasks(
        root,
        project_id,
        selected_runs=selected_runs,
        is_viewer=is_viewer,
        salt=salt,
        global_config_path=global_config_path,
    )
    return _trace_attach_turn_tasks_to_manifests(turn_tasks, manifest_tasks)


def _trace_read_consistent_tasks(
    root: Path,
    project_id: str,
    epoch: str,
    is_viewer: bool,
    salt: str,
    selected_runs: set[tuple[str, str]] | None = None,
    *,
    global_config_path=None,
) -> tuple[list[tuple[dict, dict]], str]:
    if selected_runs:
        snapshot = _trace_collect_snapshot(
            root,
            project_id,
            selected_runs=selected_runs,
            is_viewer=is_viewer,
            salt=salt,
            global_config_path=global_config_path,
        )
        projected = [(_trace_project_public_dto(t, project_id, is_viewer, salt), t) for t in snapshot]
        rev = _trace_list_revision(epoch, [dto for dto, _ in projected])
        return projected, rev
    prev_rev: str | None = None
    for _ in range(3):
        snapshot = _trace_collect_snapshot(
            root,
            project_id,
            selected_runs=selected_runs,
            is_viewer=is_viewer,
            salt=salt,
            global_config_path=global_config_path,
        )
        projected = [(_trace_project_public_dto(t, project_id, is_viewer, salt), t) for t in snapshot]
        rev = _trace_list_revision(epoch, [dto for dto, _ in projected])
        if prev_rev is not None and rev == prev_rev:
            return projected, rev
        prev_rev = rev
    raise _trace_task_error(503, "trace_source_unavailable")


def _trace_task_list_sort_key(dto: Mapping, descending: bool) -> tuple:
    finished = dto.get("finished_at_ms")
    if finished is not None:
        value = -(finished or 0) if descending else (finished or 0)
        return (
            0,
            value,
            str(dto.get("task_key") or ""),
            str(dto.get("run_version") or ""),
        )
    observed = dto.get("observed_finished_at_ms") or 0
    value = -observed if descending else observed
    return (
        1,
        value,
        str(dto.get("task_key") or ""),
        str(dto.get("run_version") or ""),
    )


def _trace_filter_and_sort_dtos(entries: list[tuple[dict, dict]], params: Mapping) -> list[tuple[dict, dict]]:
    status_filter = _text(params.get("status")) or "all"
    if status_filter != "all":
        if status_filter not in _TASK_QUERY_STATUSES:
            raise _trace_task_error(400, "invalid_trace_query")
        entries = [(dto, raw) for dto, raw in entries if dto.get("status") == status_filter]
    from_ms = _trace_parse_bound_ms(params.get("from_ms")) if params.get("from_ms") is not None else None
    to_ms = _trace_parse_bound_ms(params.get("to_ms")) if params.get("to_ms") is not None else None
    if from_ms is not None or to_ms is not None:
        entries = [
            (dto, raw)
            for dto, raw in entries
            if dto.get("finished_at_ms") is not None
            and (from_ms is None or dto["finished_at_ms"] >= from_ms)
            and (to_ms is None or dto["finished_at_ms"] < to_ms)
        ]
    q = (_text(params.get("q")) or "").casefold()
    if q:
        entries = [
            (dto, raw)
            for dto, raw in entries
            if q in str(dto.get("title") or "").casefold() or q in str(dto.get("task_key") or "").casefold()
        ]
    order = (_text(params.get("order")) or "desc").lower()
    if order not in {"asc", "desc"}:
        raise _trace_task_error(400, "invalid_trace_query")
    entries.sort(
        key=lambda pair: _trace_task_list_sort_key(pair[0], order == "desc")
    )
    return entries


def _trace_query_tasks_mode(
    project_id: str, epoch: str, rev: str, entries: list[tuple[dict, dict]], params: Mapping
) -> dict:
    check_key = params.get("check_task_key")
    check_run = params.get("check_run_version")
    if (check_key is None) != (check_run is None):
        raise _trace_task_error(400, "invalid_trace_task_selector")
    if check_key is not None and params.get("cursor") is not None:
        raise _trace_task_error(400, "invalid_trace_task_selector")
    if check_key is not None:
        matches = [
            dto
            for dto, _ in entries
            if dto.get("task_key") == check_key and dto.get("run_version") == check_run
        ]
        if len(matches) != 1:
            raise _trace_task_error(404, "trace_task_not_found")
    filtered = _trace_filter_and_sort_dtos(entries, params)
    raw_limit = params.get("limit")
    limit = 20 if raw_limit is None else int(raw_limit)
    if isinstance(raw_limit, bool) or limit < 1 or limit > 100:
        raise _trace_task_error(400, "invalid_trace_query")
    status_norm = _text(params.get("status")) or "all"
    from_ms = _trace_parse_bound_ms(params.get("from_ms")) if params.get("from_ms") is not None else None
    to_ms = _trace_parse_bound_ms(params.get("to_ms")) if params.get("to_ms") is not None else None
    q_digest = hashlib.sha256((_text(params.get("q")) or "").encode("utf-8")).hexdigest()[:16]
    order = (_text(params.get("order")) or "desc").lower()
    filter_sig = hashlib.sha256(
        json.dumps(
            {
                "status": status_norm,
                "from_ms": from_ms,
                "to_ms": to_ms,
                "q": q_digest,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]
    offset = 0
    if params.get("cursor") is not None:
        cur = _trace_decode_list_cursor(params["cursor"])
        if (
            cur.get("project_id") != project_id
            or cur.get("epoch") != epoch
            or cur.get("purpose") != "tasks_list"
            or cur.get("order") != order
            or cur.get("filters") != filter_sig
            or cur.get("limit") != limit
        ):
            raise _trace_task_error(400, "invalid_trace_cursor")
        if cur.get("revision") != rev:
            raise _trace_task_error(409, "trace_projection_drift")
        raw_offset = cur.get("offset")
        if (
            isinstance(raw_offset, bool)
            or not isinstance(raw_offset, int)
            or raw_offset < 0
            or (raw_offset != 0 and raw_offset >= len(filtered))
        ):
            raise _trace_task_error(400, "invalid_trace_cursor")
        offset = raw_offset
    dtos = [dto for dto, _ in filtered]
    page = dtos[offset : offset + limit]
    has_more = offset + limit < len(dtos)
    next_cur = (
        _trace_encode_list_cursor(
            {
                "scope": "tasks",
                "purpose": "tasks_list",
                "project_id": project_id,
                "epoch": epoch,
                "order": order,
                "filters": filter_sig,
                "limit": limit,
                "revision": rev,
                "offset": offset + limit,
            }
        )
        if has_more
        else None
    )
    return {
        "schema": "synodx-trace-tasks/1",
        "project_id": project_id,
        "visibility_epoch": epoch,
        "projection_revision": rev,
        "items": page,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": len(dtos),
            "next_cursor": next_cur,
            "has_more": has_more,
            "drifted": False,
            "drift_reason": None,
        },
    }


def query_trace_tasks(
    project_root, *, project_id: str, actor: object, mode: str = "tasks",
    global_config_path=None, **params,
) -> dict:
    from synodx.policy.trace.trace_timeline_contract import export_chrome_trace_from_task_graph, paginate_trace_task_graph

    root = Path(project_root)
    role = _trace_actor_role(actor)
    is_viewer = role == "viewer"
    epoch = _trace_visibility_epoch(project_id, actor)
    salt = f"{project_id}:{epoch}"
    sources = params.get("sources")
    if is_viewer and sources is not None:
        raise _trace_task_error(400, "invalid_trace_query")
    if mode == "tasks":
        entries, rev = _trace_read_consistent_tasks(
            root, project_id, epoch, is_viewer, salt,
            global_config_path=global_config_path)
        return _trace_query_tasks_mode(project_id, epoch, rev, entries, params)
    task_key = _text(params.get("task_key"))
    run_version = _text(params.get("run_version"))
    if not task_key or not run_version:
        raise _trace_task_error(400, "invalid_trace_task_selector")
    selected = {(task_key, run_version)}
    detail: dict | None = None
    prev_rev: str | None = None
    for attempt in range(3):
        entries, _ = _trace_read_consistent_tasks(
            root,
            project_id,
            epoch,
            is_viewer,
            salt,
            selected_runs=selected,
            global_config_path=global_config_path,
        )
        matched_raw = [
            raw
            for dto, raw in entries
            if dto.get("task_key") == task_key and dto.get("run_version") == run_version
        ]
        if len(matched_raw) != 1:
            raise _trace_task_error(404, "trace_task_not_found")
        candidate = _trace_build_detail(matched_raw[0], project_id, epoch, is_viewer, salt)
        cand_rev = candidate.get("projection_revision")
        if attempt > 0 and cand_rev == prev_rev:
            detail = candidate
            break
        prev_rev = cand_rev
        detail = candidate
    else:
        raise _trace_task_error(503, "trace_source_unavailable")
    order = _text(params.get("order")) or "asc"
    if mode == "export":
        return export_chrome_trace_from_task_graph(
            detail, projection_revision=params.get("projection_revision"),
            order=order, actor_role=role, source_filter=sources,
        )
    if mode == "timeline":
        return paginate_trace_task_graph(
            detail, limit=params.get("limit", 50), cursor=params.get("cursor"),
            order=order, actor_role=role, source_filter=sources,
        )
    raise _trace_task_error(400, "invalid_trace_query")
