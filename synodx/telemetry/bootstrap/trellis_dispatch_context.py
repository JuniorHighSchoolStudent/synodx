"""Layer 5: read-only Trellis dispatch context projection.

Projects bounded, citation-only ``.trellis/spec`` and task evidence into the
standard dispatch ``materials`` protocol.  It never writes to the project tree
and never follows symlink/junction reparse points.
"""

from __future__ import annotations

import copy
import graphlib
import hashlib
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch.business_dag_orchestrator import (
    TRAIT_TO_MIN_RANK,
    BusinessDagOrchestrator,
    OrchestrationError,
)
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_rel_path,
    normalize_writeset,
    path_within_writeset,
)

from synodx.telemetry.bootstrap.trellis_dispatch_context_helpers import (
    TrellisPackageError,
    _MANIFEST_CONTENT_DIAGNOSTICS,
    _PACKAGE_REQUIRED_FIELDS,
    _has_forbidden_package_field,
    _normalize_package_depends,
    _parse_package_line,
    _read_bounded_regular,
    _valid_package_id,
    build_trellis_dispatch_context,
    validate_trellis_task_id,
    TRELLIS_DISPATCH_CONTEXT_SCHEMA,
)

from synodx.telemetry.bootstrap import (
    trellis_dispatch_context_helpers as _trellis_dispatch_context_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _normalize_package_write_set(value) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise TrellisPackageError("trellis_manifest_invalid")
    normalized = []
    for raw in value:
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise TrellisPackageError("trellis_manifest_invalid")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise TrellisPackageError("trellis_manifest_invalid")
        if any(part.casefold() == ".git"
               for part in raw.replace("\\", "/").split("/")):
            raise TrellisPackageError("trellis_manifest_invalid")
        try:
            rel = normalize_rel_path(raw)
        except ClaimConflictError:
            raise TrellisPackageError("trellis_manifest_invalid") from None
        if rel in normalized:
            raise TrellisPackageError("trellis_manifest_invalid")
        normalized.append(rel)
    try:
        return normalize_writeset(normalized)
    except ClaimConflictError:
        raise TrellisPackageError("trellis_manifest_invalid") from None


def _validate_package_graph(packages: Mapping[str, dict]) -> None:
    graph = graphlib.TopologicalSorter()
    for wp_id in sorted(packages):
        graph.add(wp_id)
    for wp_id in sorted(packages):
        for dep in packages[wp_id]["depends_on"]:
            if dep == wp_id or dep not in packages:
                raise TrellisPackageError("trellis_dependency_invalid")
            graph.add(wp_id, dep)
    try:
        list(graph.static_order())
    except graphlib.CycleError:
        raise TrellisPackageError("trellis_dependency_invalid") from None


def parse_trellis_work_packages(raw: bytes) -> dict[str, dict]:
    """Parse and validate strict Trellis work packages from implement.jsonl."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TrellisPackageError("trellis_manifest_invalid")
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        raise TrellisPackageError("trellis_manifest_invalid") from None
    packages: dict[str, dict] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        item = _parse_package_line(line.strip())
        if _has_forbidden_package_field(item):
            raise TrellisPackageError("trellis_manifest_invalid")
        if any(field not in item for field in _PACKAGE_REQUIRED_FIELDS):
            raise TrellisPackageError("trellis_manifest_invalid")
        wp_id = item["wp_id"]
        if not _valid_package_id(wp_id) or wp_id in packages:
            raise TrellisPackageError("trellis_manifest_invalid")
        trait = item["task_trait"]
        if not isinstance(trait, str) or trait not in TRAIT_TO_MIN_RANK:
            raise TrellisPackageError("trellis_manifest_invalid")
        depends = _normalize_package_depends(item["depends_on"])
        write_set = _normalize_package_write_set(item["write_set"])
        packages[wp_id] = {
            "wp_id": wp_id,
            "task_trait": trait,
            "depends_on": depends,
            "write_set": list(write_set),
            "min_exec_rank": TRAIT_TO_MIN_RANK[trait],
        }
    _validate_package_graph(packages)
    return packages


def _task_manifest_rel(trellis_task: str) -> str:
    validated = validate_trellis_task_id(trellis_task)
    return f".trellis/tasks/{validated}/implement.jsonl"


def _require_strict_task_ready(context: Mapping) -> None:
    if context.get("plugin_state") != "enabled":
        raise TrellisPackageError("trellis_plugin_disabled")
    diagnostics = [
        item for item in (context.get("diagnostics") or [])
        if not isinstance(item, Mapping)
        or item.get("code") not in _MANIFEST_CONTENT_DIAGNOSTICS
    ]
    if diagnostics:
        raise TrellisPackageError("trellis_task_diagnostics")
    info = context.get("task_info")
    if (not isinstance(info, Mapping) or not info.get("has_prd")
            or not info.get("has_implement_jsonl")):
        raise TrellisPackageError("trellis_task_unavailable")


def _find_material_record(records, rel: str) -> Mapping | None:
    for item in records or ():
        if isinstance(item, Mapping) and item.get("path") == rel:
            return item
    return None


def _verify_manifest_binding(context, raw: bytes, rel: str, materials) -> None:
    digest = hashlib.sha256(raw).hexdigest()
    ref = _find_material_record(context.get("refs"), rel)
    if (ref is None or ref.get("sha256") != digest
            or ref.get("size_bytes") != len(raw)):
        raise TrellisPackageError("trellis_material_mismatch")
    if materials is None:
        return
    record = _find_material_record(materials, rel)
    if (record is None or record.get("sha256") != digest
            or record.get("bytes") != len(raw)):
        raise TrellisPackageError("trellis_material_mismatch")


def load_trellis_package_snapshot(
    project_root, effective_config, trellis_task, *, context=None,
    materials=None, in_flight_attempts: int = 0,
) -> dict:
    """Read one enabled Trellis task manifest bound to current materials."""
    ctx = context if isinstance(context, Mapping) else build_trellis_dispatch_context(
        project_root, effective_config, role_kind="executor",
        trellis_task=trellis_task, in_flight_attempts=in_flight_attempts)
    _require_strict_task_ready(ctx)
    rel = _task_manifest_rel(trellis_task)
    raw, _code = _read_bounded_regular(Path(project_root).absolute(), rel)
    if raw is None:
        raise TrellisPackageError("trellis_material_mismatch")
    _verify_manifest_binding(ctx, raw, rel, materials)
    packages = parse_trellis_work_packages(raw)
    return {
        "task_id": validate_trellis_task_id(trellis_task),
        "manifest_path": rel,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "packages": packages,
    }


def resolve_trellis_package(snapshot: Mapping, wp_id) -> dict:
    """Select one validated package by id; unknown ids fail closed."""
    packages = snapshot.get("packages") if isinstance(snapshot, Mapping) else None
    if not isinstance(packages, Mapping):
        raise TrellisPackageError("trellis_material_mismatch")
    package = packages.get(wp_id) if isinstance(wp_id, str) else None
    if not isinstance(package, Mapping):
        raise TrellisPackageError("trellis_package_missing")
    return dict(package)


def verify_trellis_prompt_write_set(prompt_paths, package_write_set) -> list[str]:
    """Require a verifiable non-empty prompt write set within the package."""
    if not package_write_set:
        raise TrellisPackageError("trellis_write_set_mismatch")
    normalized = []
    for item in prompt_paths or ():
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            rel = normalize_rel_path(item)
        except ClaimConflictError:
            raise TrellisPackageError("trellis_write_set_mismatch") from None
        if not path_within_writeset(rel, package_write_set):
            raise TrellisPackageError("trellis_write_set_mismatch")
        normalized.append(rel)
    if not normalized:
        raise TrellisPackageError("trellis_write_set_mismatch")
    return normalized


def _copy_dag_inputs(workflow, roles, stage_runtime_specs):
    try:
        workflow_copy = copy.deepcopy(workflow)
        roles_copy = copy.deepcopy(roles)
        specs_copy = copy.deepcopy(stage_runtime_specs)
    except Exception:
        raise TrellisPackageError("trellis_dependency_invalid") from None
    if (not isinstance(workflow_copy, Mapping)
            or not isinstance(roles_copy, Mapping)
            or not isinstance(specs_copy, Mapping)):
        raise TrellisPackageError("trellis_dependency_invalid")
    stages = workflow_copy.get("stages")
    if not isinstance(stages, list):
        raise TrellisPackageError("trellis_dependency_invalid")
    return workflow_copy, roles_copy, specs_copy, stages


def _align_stage_dependencies(stage, package: Mapping) -> None:
    if not isinstance(stage, dict):
        raise TrellisPackageError("trellis_dependency_invalid")
    manifest_deps = list(package["depends_on"])
    if "depends_on" not in stage:
        stage["depends_on"] = manifest_deps
        return
    declared = stage.get("depends_on")
    if (not isinstance(declared, list)
            or any(not isinstance(dep, str) for dep in declared)
            or len(set(declared)) != len(declared)
            or set(declared) != set(manifest_deps)):
        raise TrellisPackageError("trellis_dependency_invalid")


def _align_runtime_spec(spec, package: Mapping) -> dict:
    if not isinstance(spec, Mapping):
        raise TrellisPackageError("trellis_dependency_invalid")
    aligned = copy.deepcopy(dict(spec))
    trait = aligned.get("task_trait")
    if trait is not None and trait != package["task_trait"]:
        raise TrellisPackageError("trellis_dependency_invalid")
    if trait is None:
        aligned["task_trait"] = package["task_trait"]
    try:
        runtime_ws = normalize_writeset(aligned.get("write_set"))
    except ClaimConflictError:
        raise TrellisPackageError("trellis_write_set_mismatch") from None
    if tuple(runtime_ws) != tuple(package["write_set"]):
        raise TrellisPackageError("trellis_write_set_mismatch")
    aligned["write_set"] = list(runtime_ws)
    return aligned


def build_trellis_dag_orchestrator(
    project_root, effective_config=None, trellis_task=None, workflow=None,
    roles=None, stage_runtime_specs=None, *, effective=None, task_id=None,
    pool_tracker=None, global_max_parallel: int = 4, audit_seats=None,
    journal_dir=None, in_flight_attempts: int = 0,
) -> BusinessDagOrchestrator:
    """Build a snapshot-bound BusinessDagOrchestrator from Trellis packages."""
    if effective_config is None:
        effective_config = effective
    if trellis_task is None:
        trellis_task = task_id
    snapshot = load_trellis_package_snapshot(
        project_root, effective_config, trellis_task,
        in_flight_attempts=in_flight_attempts)
    packages = snapshot["packages"]
    workflow_copy, roles_copy, specs_copy, stages = _copy_dag_inputs(
        workflow, roles, stage_runtime_specs)
    stage_ids = []
    for stage in stages:
        if not isinstance(stage, dict) or not isinstance(stage.get("id"), str):
            raise TrellisPackageError("trellis_dependency_invalid")
        stage_ids.append(stage["id"])
    if len(set(stage_ids)) != len(stage_ids) or set(stage_ids) != set(packages):
        raise TrellisPackageError("trellis_dependency_invalid")
    if set(specs_copy) != set(packages):
        raise TrellisPackageError("trellis_dependency_invalid")
    aligned_specs = {}
    for stage in stages:
        stage_id = stage["id"]
        package = packages[stage_id]
        _align_stage_dependencies(stage, package)
        aligned_specs[stage_id] = _align_runtime_spec(specs_copy[stage_id], package)
    kwargs = {
        "pool_tracker": pool_tracker,
        "global_max_parallel": global_max_parallel,
        "journal_dir": journal_dir,
    }
    if audit_seats is not None:
        kwargs["audit_seats"] = tuple(audit_seats)
    try:
        return BusinessDagOrchestrator(
            workflow_copy, roles_copy, aligned_specs, **kwargs)
    except OrchestrationError as exc:
        raise TrellisPackageError("trellis_dependency_invalid") from exc


create_trellis_dag_orchestrator = build_trellis_dag_orchestrator


create_trellis_business_dag_orchestrator = build_trellis_dag_orchestrator


build_trellis_business_dag_orchestrator = build_trellis_dag_orchestrator


build_trellis_dag_adapter = build_trellis_dag_orchestrator


def compute_trellis_complexity_hint(trellis_context: dict) -> dict:
    """Derive a pure complexity hint from the Trellis context counts."""
    data = trellis_context if isinstance(trellis_context, dict) else {}
    spec_count = data.get("spec_count")
    if not isinstance(spec_count, int) or isinstance(spec_count, bool) or spec_count < 0:
        spec_count = 0
    task_info = data.get("task_info") if isinstance(data.get("task_info"), dict) else {}
    wp_count = task_info.get("work_package_count")
    if not isinstance(wp_count, int) or isinstance(wp_count, bool) or wp_count < 0:
        wp_count = 0
    reasons = []
    level = "simple"
    if data.get("active") and (spec_count >= 2 or wp_count >= 2):
        level = "medium"
        if spec_count >= 2:
            reasons.append(f"trellis spec count {spec_count} (>= 2)")
        if wp_count >= 2:
            reasons.append(f"trellis work package count {wp_count} (>= 2)")
    return {
        "active": bool(data.get("active")),
        "spec_count": spec_count,
        "trellis_spec_count": spec_count,
        "work_package_count": wp_count,
        "recommended_min_complexity": level,
        "suggested_complexity": level,
        "complexity": level,
        "reasons": reasons,
    }


install_facade_bridge(__name__, (_trellis_dispatch_context_helpers,))
