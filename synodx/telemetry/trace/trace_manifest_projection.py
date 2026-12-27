"""Extracted submodule ``trace_manifest_projection`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_dispatch_collector import _trace_load_pricing_context
from synodx.telemetry.trace.trace_task_primitives import _trace_opaque_key, _trace_task_error
from synodx.telemetry.trace.trace_git_ancestry import _trace_index_telemetry
from synodx.telemetry.trace.trace_result_verification import _trace_build_scan_git_cache
from synodx.telemetry.trace.trace_history_dag import _trace_history_run
from synodx.telemetry.trace.trace_manifest_scanner import (
    _trace_build_manifest_root_task,
    _trace_scan_manifest_entries,
)
from synodx.telemetry.trace.trace_semantic_dirs import (
    _trace_populate_selected_manifest_task,
    _trace_project_public_dto,
)


def _trace_collect_manifest_tasks(
    root: Path,
    project_id: str,
    *,
    selected_runs: set[tuple[str, str]] | None = None,
    is_viewer: bool = False,
    salt: str = "",
    global_config_path=None,
) -> list[dict]:
    req_root = root / "coordination" / "requests"
    if not req_root.is_dir():
        return []
    telemetry, by_source = _trace_index_telemetry(root, project_id)
    git_cache = _trace_build_scan_git_cache(root)
    _unique_owners, conflicted_dids, entries = _trace_scan_manifest_entries(
        root, project_id, telemetry, git_cache=git_cache,
    )
    pricing_loaded = False
    pricing_table: Mapping | None = None
    public_prior: Mapping | None = None
    allow_prior_fallback = False
    tasks, seen_keys = [], set()
    selected = selected_runs or set()
    for entry in entries:
        req_dir = entry["req_dir"]
        manifest = entry["manifest"]
        budget = entry["budget"]
        slice_id = _text(manifest.get("slice_id"))
        run_id = entry["run_id"]
        if (
            _text(manifest.get("run_id")) is None
            and (entry["commit_dids"] & conflicted_dids)
        ):
            run_id = _trace_history_run(
                req_dir, root, manifest, budget, telemetry,
                project_id=project_id, conflicted_dispatch_ids=conflicted_dids,
                git_cache=git_cache,
            )
        task_key = f"{req_dir.name}:{slice_id}" if slice_id else ""
        if not slice_id or not run_id or task_key in seen_keys:
            continue
        seen_keys.add(task_key)
        req_by_source = copy.deepcopy(by_source)
        root_task = _trace_build_manifest_root_task(
            req_dir, root, manifest, budget, telemetry, project_id,
            slice_id, run_id, task_key, req_by_source, conflicted_dids,
            git_cache=git_cache,
        )
        dto = _trace_project_public_dto(root_task, project_id, is_viewer, salt)
        is_selected = (dto.get("task_key"), dto.get("run_version")) in selected or (
            task_key,
            run_id,
        ) in selected
        if is_selected:
            if not pricing_loaded:
                pricing_table, public_prior, allow_prior_fallback = (
                    _trace_load_pricing_context(
                        root, global_config_path=global_config_path))
                pricing_loaded = True
            _trace_populate_selected_manifest_task(
                req_dir, root, manifest, budget, telemetry, run_id, slice_id,
                task_key, root_task, req_by_source,
                conflicted_dids=conflicted_dids,
                pricing_table=pricing_table, public_prior=public_prior,
                allow_prior_fallback=allow_prior_fallback,
            )
        tasks.append(root_task)
    return tasks


def _trace_filter_acyclic_edges(raw_edges: list, valid_nodes: set[str]) -> tuple[list[dict], dict]:
    adj: dict[str, list[str]] = {nid: [] for nid in valid_nodes}
    seen_keys: set[tuple[str, str, str, str]] = set()
    candidates: list[tuple[str, str, str, str, str, str]] = []
    stats = {"edges_total": len(raw_edges), "missing_endpoints": 0, "duplicate_edges": 0, "cycle_edges": 0}
    for idx, edge in enumerate(raw_edges):
        if not isinstance(edge, Mapping):
            stats["missing_endpoints"] += 1
            continue
        src = _text(edge.get("from_endpoint_id") or edge.get("source") or edge.get("from"))
        dst = _text(edge.get("to_endpoint_id") or edge.get("target") or edge.get("to"))
        if not src or not dst or src not in valid_nodes or dst not in valid_nodes or src == dst:
            stats["missing_endpoints"] += 1
            continue
        raw_flow_id = _text(edge.get("flow_id")) or ""
        rel = _text(edge.get("relation_type")) or "depends_on"
        dedup_key = (src, dst, rel, raw_flow_id)
        if dedup_key in seen_keys:
            stats["duplicate_edges"] += 1
            continue
        seen_keys.add(dedup_key)
        adj[src].append(dst)
        flow_id = raw_flow_id or f"flow-{idx + 1}"
        ev = _text(edge.get("evidence_version")) or "trace/1"
        state = _text(edge.get("state")) or "satisfied"
        candidates.append((flow_id, src, dst, rel, ev, state))
    state_map: dict[str, int] = {}
    back_edges: set[tuple[str, str]] = set()
    for start in sorted(valid_nodes):
        if state_map.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state_map[start] = 1
        while stack:
            node, pos = stack[-1]
            neighbors = adj.get(node) or ()
            if pos >= len(neighbors):
                state_map[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, pos + 1)
            nxt = neighbors[pos]
            nxt_state = state_map.get(nxt, 0)
            if nxt_state == 1:
                back_edges.add((node, nxt))
            elif nxt_state == 0:
                state_map[nxt] = 1
                stack.append((nxt, 0))
    accepted: list[dict] = []
    for flow_id, src, dst, rel, ev, state in candidates:
        if (src, dst) in back_edges:
            stats["cycle_edges"] += 1
            continue
        accepted.append(
            {
                "flow_id": flow_id,
                "from_endpoint_id": src,
                "to_endpoint_id": dst,
                "relation_type": rel,
                "state": state,
                "evidence_version": ev,
            }
        )
    return accepted, stats


_TRACE_GLOBAL_DIAG_KEYS = frozenset({"corrupt", "unlinked", "unreadable"})


def _trace_revision_by_source(by_source: Mapping) -> dict:
    """Keep run-bound diagnostics only; global volatile counts stay in the response."""
    out: dict = {}
    for key, value in by_source.items():
        if isinstance(value, Mapping):
            out[key] = {
                sub_key: sub_value
                for sub_key, sub_value in value.items()
                if sub_key not in _TRACE_GLOBAL_DIAG_KEYS
            }
        else:
            out[key] = value
    return out


def _trace_projection_revision(
    epoch: str,
    task_dto: Mapping,
    tracks: list,
    spans: list,
    dag: Mapping,
    diag_task: Mapping,
    diag_page: Mapping,
    by_source: Mapping,
) -> str:
    payload = {
        "epoch": epoch,
        "task": dict(task_dto),
        "tracks": tracks,
        "spans": spans,
        "dag": dag,
        "task_diag": dict(diag_task),
        "page_diag": dict(diag_page),
        "by_source": _trace_revision_by_source(by_source),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"rev-{hashlib.sha256(raw).hexdigest()[:16]}"


def _trace_merge_pending_wp_nodes(
    task: Mapping,
    nodes: list[dict],
    valid_node_ids: set[str],
    is_viewer: bool,
    salt: str,
) -> None:
    raw_pending = task.get("_pending_wps")
    if not isinstance(raw_pending, list) or not raw_pending:
        return
    pending_wps: list[str] = []
    seen_wps: set[str] = set()
    for wp in raw_pending:
        text = _text(wp)
        if text and text not in seen_wps:
            seen_wps.add(text)
            pending_wps.append(text)
    if not pending_wps:
        return
    if len(nodes) + len(pending_wps) > 10000:
        raise _trace_task_error(413, "trace_scope_too_large")
    for idx, wp in enumerate(pending_wps, start=len(nodes) + 1):
        raw_node_id = "pending-wp:" + wp
        raw_group_id = "group:" + wp
        valid_node_ids.add(raw_node_id)
        if is_viewer:
            nodes.append({
                "node_id": _trace_opaque_key("node", raw_node_id, salt),
                "span_ids": [],
                "label": f"Node {idx}",
                "status": "not_started",
                "group_id": _trace_opaque_key("group", raw_group_id, salt),
                "group_kind": "restricted",
                "group_label": f"Group {idx}",
            })
        else:
            nodes.append({
                "node_id": raw_node_id,
                "span_ids": [],
                "label": wp,
                "status": "not_started",
                "group_id": raw_group_id,
                "group_kind": "wp",
                "group_label": "WP " + wp,
            })
