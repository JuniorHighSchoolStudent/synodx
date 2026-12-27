"""Extracted submodule ``trace_manifest_scanner`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.trace.trace_timeline_contract import TraceTaskError
from synodx.policy.trace.trace_unified_helpers import _text
from synodx.telemetry.trace.trace_audit_hydration import (
    _trace_manifest_s5_evidence,
    _trace_task_duration_ms,
)
from synodx.telemetry.trace.trace_plan_closure import (
    _trace_append_plan_stage,
    _trace_append_produces_edges,
)

from synodx.telemetry.trace.trace_semantic_titles import _clean_display_title_text
from synodx.telemetry.trace.trace_manifest_text_parsers import (
    _decode_utf8_head_strict,
    _extract_slice_ids_from_text,
    _parse_plan_markdown_titles,
    _read_catalog_json,
    _resolve_dual_base_relpath,
    _safe_read_catalog_bytes,
)
from synodx.telemetry.trace.trace_task_primitives import _trace_task_error
from synodx.telemetry.trace.trace_git_ancestry import (
    _manifest_commit_dispatch_id,
    _trace_index_telemetry,
    _trace_parse_terminal_at_ms,
)
from synodx.telemetry.trace.trace_result_verification import (
    _trace_build_scan_git_cache,
    _trace_preread_manifest_result,
)
from synodx.telemetry.trace.trace_manifest_work_packages import (
    _trace_manifest_observed_bounds,
    _trace_manifest_outcome,
)
from synodx.telemetry.trace.trace_manifest_reviews import _trace_append_audit_reviews
from synodx.telemetry.trace.trace_history_dag import (
    _semantic_budget,
    _trace_build_manifest_spans_and_edges,
    _trace_history_run,
)


def _trace_scan_one_manifest(
    root: Path,
    project_id: str,
    telemetry: Mapping,
    req_dir: Path,
    git_cache: Mapping | None,
    *,
    raise_on_budget: bool = True,
) -> dict | None:
    trace_json_cache: dict = {}
    owner_budget = _semantic_budget()
    owner_budget["trace_json_cache"] = trace_json_cache
    manifest = _read_catalog_json(req_dir / "dispatch-manifest.json", root, owner_budget)
    if owner_budget.get("exhausted") or owner_budget.get("truncated"):
        if raise_on_budget:
            raise _trace_task_error(503, "trace_source_unavailable")
        return None
    if not isinstance(manifest, Mapping) or manifest.get("schema") != "dispatch-governance-manifest/1":
        return None
    proj = _text(manifest.get("project_id"))
    if proj is not None and proj != project_id:
        return None
    slice_id = _text(manifest.get("slice_id"))
    if not slice_id:
        return None
    explicit_run = _text(manifest.get("run_id"))
    if explicit_run is not None and proj is None:
        return None
    task_budget = _semantic_budget()
    task_budget["trace_json_cache"] = trace_json_cache
    task_budget["fingerprint"] = owner_budget["fingerprint"]
    run_id = explicit_run
    if run_id is None:
        run_id = _trace_history_run(
            req_dir, root, manifest, owner_budget, telemetry,
            project_id=project_id, git_cache=git_cache,
        )
    elif explicit_run is not None:
        _trace_preread_manifest_result(req_dir, root, task_budget)
    commit_dids: set[str] = set()
    commits = manifest.get("commits") if isinstance(manifest.get("commits"), list) else []
    if run_id:
        for commit in commits:
            if not isinstance(commit, Mapping) or owner_budget.get("exhausted"):
                continue
            did = _manifest_commit_dispatch_id(req_dir, root, commit, owner_budget)
            if did:
                commit_dids.add(did)
    return {
        "req_dir": req_dir,
        "manifest": manifest,
        "commit_dids": frozenset(commit_dids),
        "run_id": run_id,
        "budget": task_budget,
        "trace_json_cache": trace_json_cache,
        "slice_id": slice_id,
    }


def _trace_scan_manifest_entries(
    root: Path,
    project_id: str,
    telemetry: Mapping,
    *,
    git_cache: Mapping | None = None,
    raise_on_budget: bool = True,
) -> tuple[dict[str, str], set[str], list[dict]]:
    req_root = root / "coordination" / "requests"
    if not req_root.is_dir():
        return {}, set(), []
    owners: dict[str, set[str]] = {}
    entries: list[dict] = []
    for req_dir in sorted(req_root.iterdir()):
        if not req_dir.is_dir():
            continue
        entry = _trace_scan_one_manifest(
            root, project_id, telemetry, req_dir, git_cache,
            raise_on_budget=raise_on_budget,
        )
        if entry is None:
            continue
        entries.append(entry)
        if entry["run_id"]:
            for did in entry["commit_dids"]:
                owners.setdefault(did, set()).add(entry["slice_id"])
    conflicted = {did for did, slices in owners.items() if len(slices) >= 2}
    unique_map = {
        did: next(iter(slices))
        for did, slices in owners.items() if len(slices) == 1
    }
    return unique_map, conflicted, entries


def _trace_collect_verified_manifest_dispatch_owners(
    root: Path,
    project_id: str,
    telemetry: Mapping,
) -> tuple[dict[str, str], set[str]]:
    unique_map, conflicted, _entries = _trace_scan_manifest_entries(
        root, project_id, telemetry,
    )
    return unique_map, conflicted


def build_verified_dispatch_slice_map(root: Path, project_id: str) -> dict[str, str]:
    """Return unique verified dispatch_id -> slice_id bindings for analytics."""
    proj = _text(project_id)
    if not proj:
        return {}
    try:
        telemetry, _by_source = _trace_index_telemetry(Path(root), proj)
    except (TraceTaskError, OSError, ValueError):
        return {}
    git_cache = _trace_build_scan_git_cache(Path(root))
    unique_map, _conflicted, _entries = _trace_scan_manifest_entries(
        Path(root), proj, telemetry, git_cache=git_cache,
        raise_on_budget=False,
    )
    return unique_map


def _trace_manifest_plan_title(
    req_dir: Path, root: Path, manifest: Mapping, budget: dict,
) -> str | None:
    plan_sha = _text(manifest.get("plan_sha256"))
    candidates = _semantic_plan_candidates(req_dir, root, manifest, {}, budget)
    fallback_title: str | None = None
    for path in candidates:
        if budget.get("exhausted"):
            break
        got = _safe_read_catalog_bytes(
            path, root, budget, max_bytes=budget["max_plan_bytes"],
        )
        if got is None or got[1]:
            continue
        info = _parse_plan_markdown_titles(got[0])
        title = _clean_display_title_text(info.get("slice_title"))
        if not title:
            continue
        if plan_sha and info.get("sha256") == plan_sha:
            return title
        if fallback_title is None:
            fallback_title = title
    return fallback_title


def _trace_count_manifest_spans(
    req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
    conflicted_dids,
):
    spans, edges = _trace_build_manifest_spans_and_edges(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id, task_key,
        conflicted_dispatch_ids=conflicted_dids,
    )
    _trace_append_audit_reviews(
        req_dir, root, manifest, budget, slice_id, task_key, spans, edges, {},
        telemetry=telemetry, allow_prior_fallback=False,
    )
    _trace_append_produces_edges(manifest, spans, edges)
    _trace_append_plan_stage(
        req_dir, root, manifest, budget, spans, edges)
    return len(spans)


def _trace_build_manifest_root_task(
    req_dir: Path,
    root: Path,
    manifest: Mapping,
    budget: dict,
    telemetry: dict[str, list[dict]],
    project_id: str,
    slice_id: str,
    run_id: str,
    task_key: str,
    req_by_source: dict,
    conflicted_dids: set[str],
    *,
    git_cache: Mapping | None = None,
) -> dict:
    """Build the summary task entry for one validated dispatch manifest."""
    status, finished_at_ms, term_src = _trace_manifest_outcome(
        req_dir, root, manifest, budget, telemetry, project_id, slice_id, run_id,
        git_cache=git_cache,
    )
    obs_start, obs_end, obs_dur, time_src = _trace_manifest_observed_bounds(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id,
        conflicted_dispatch_ids=conflicted_dids,
    )
    started_at_ms = _trace_parse_terminal_at_ms(manifest.get("started_at"))
    if term_src == "result_md_declared":
        if started_at_ms is None and obs_start is not None:
            started_at_ms = obs_start
        if finished_at_ms is None and obs_end is not None:
            finished_at_ms = obs_end
    if status == "unknown":
        finished_at_ms = None
    title = (
        _clean_display_title_text(manifest.get("title"))
        or _trace_manifest_plan_title(req_dir, root, manifest, budget)
        or slice_id
    )
    duration_ms = _trace_task_duration_ms(started_at_ms, finished_at_ms, obs_dur)
    span_count = _trace_count_manifest_spans(
        req_dir, root, manifest, budget, telemetry, run_id, slice_id,
        task_key, conflicted_dids)
    s5_evidence = _trace_manifest_s5_evidence(req_dir, root, manifest, budget)
    root_task = {
        "task_key": task_key,
        "run_version": run_id,
        "_request_id": req_dir.name,
        "title": title,
        "status": status,
        "started_at_ms": started_at_ms,
        "finished_at_ms": finished_at_ms,
        "terminal_source": term_src,
        "observed_started_at_ms": obs_start,
        "observed_finished_at_ms": obs_end,
        "observed_duration_ms": obs_dur,
        "duration_ms": duration_ms,
        "span_count": span_count,
        "time_source": time_src,
        "source_kind": "dispatch_manifest",
        "spans": [],
        "edges": [],
        "by_source": req_by_source,
    }
    if s5_evidence is not None:
        root_task["s5_evidence"] = s5_evidence
    return root_task


def _semantic_result_slice_ids(req_dir: Path, project_root: Path,
                               budget: dict) -> set:
    path = req_dir / "result.md"
    got = _safe_read_catalog_bytes(
        path, project_root, budget, max_bytes=budget["max_task_head_bytes"])
    if got is None:
        return set()
    raw, truncated = got
    try:
        text = _decode_utf8_head_strict(raw, truncated=truncated)
    except UnicodeDecodeError:
        return set()
    return _extract_slice_ids_from_text(text)


def _semantic_plan_candidates(req_dir: Path, project_root: Path,
                              manifest: object, targets: dict,
                              budget: dict) -> list:
    preferred_names: set = set()
    for plan_id in targets.get("plan_ids") or ():
        text = str(plan_id)
        base = re.sub(r"-v\d+(?:\.\d+)*$", "", text)
        match = re.search(r"-v\d+(?:\.\d+)*$", text)
        if base == req_dir.name and match:
            preferred_names.add(f"plan-frozen-{match.group(0).lstrip('-')}.md")
    candidates: list[Path] = []
    if isinstance(manifest, Mapping):
        plan_rel = _text(manifest.get("plan_file_path"))
        if plan_rel:
            plan_path = _resolve_dual_base_relpath(
                req_dir, project_root, plan_rel, budget=budget)
            if plan_path is not None:
                candidates.append(plan_path)
    try:
        frozen = sorted(
            req_dir.glob("plan-frozen-*.md"),
            key=lambda path: (
                0 if path.name in preferred_names else 1, path.name))
    except OSError:
        frozen = []
    candidates.extend(frozen)
    return candidates
