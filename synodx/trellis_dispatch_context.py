"""Layer 5: read-only Trellis dispatch context projection.

Projects bounded, citation-only ``.trellis/spec`` and task evidence into the
standard dispatch ``materials`` protocol.  It never writes to the project tree
and never follows symlink/junction reparse points.
"""

from __future__ import annotations

import copy
import graphlib
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from . import paths
from .business_dag_orchestrator import (
    TRAIT_TO_MIN_RANK,
    BusinessDagOrchestrator,
    OrchestrationError,
)
from .disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_rel_path,
    normalize_writeset,
    path_within_writeset,
)
from .trellis_spec_plugin import (
    MAX_FILE_BYTES,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)

TRELLIS_DISPATCH_CONTEXT_SCHEMA = "trellis-dispatch-context/1"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ROLE_KEYWORDS = {
    "executor": ("executor", "wp", "common", "general"),
    "reviewer": ("review", "wp", "common"),
    "supervisor": ("supervis", "wp", "common"),
    "all": (),
}
_PACKAGE_REQUIRED_FIELDS = ("wp_id", "task_trait", "depends_on", "write_set")
_FORBIDDEN_PACKAGE_FIELDS = frozenset({
    "target_role", "target_roles", "exec_role", "exec_roles", "role", "roles",
    "pool", "pools", "backend_pool", "backend_pool_id", "model_pool",
    "model_pools", "preferred_pool", "preferred_model", "allowed_pools",
    "allowed_models", "pool_override", "model_override", "executor_pool",
    "executor_model", "model", "models", "model_id", "model_ids",
    "audit_roles", "audit_pool", "audit_model", "executor", "executors",
    "runtime", "provider", "family", "origin_family", "role_binding",
    "role_model_bindings", "pool_gate_policy", "pool_allowed_roles",
})
_MANIFEST_CONTENT_DIAGNOSTICS = frozenset({
    "task_implement_jsonl_not_utf8", "invalid_implement_jsonl_line",
    "task_file_too_large",
})


class TrellisPackageError(ValueError):
    """Stable fail-closed error for Trellis package snapshots."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(code)
        self.code = code
        self.message = message or code


def validate_trellis_task_id(task_id: str) -> str:
    """Validate a single safe task-id segment; reject traversal and controls."""
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("invalid_trellis_task_id")
    if ".." in task_id or "/" in task_id or "\\" in task_id:
        raise ValueError("invalid_trellis_task_id")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in task_id):
        raise ValueError("invalid_trellis_task_id")
    if _TASK_ID_RE.fullmatch(task_id) is None:
        raise ValueError("invalid_trellis_task_id")
    return task_id


def _empty_context(plugin_state: str) -> dict:
    return {
        "schema": TRELLIS_DISPATCH_CONTEXT_SCHEMA,
        "plugin_state": plugin_state,
        "active": False,
        "material_paths": [],
        "refs": [],
        "spec_count": 0,
        "task_info": None,
        "citation_only": True,
        "diagnostics": [],
    }


def _select_specs(specs: list, role_kind: str) -> list[dict]:
    if role_kind not in _ROLE_KEYWORDS:
        raise ValueError("invalid_trellis_role_kind")
    safe = []
    for record in specs or ():
        if not isinstance(record, dict):
            continue
        path = record.get("path")
        sha = record.get("sha256")
        size = record.get("size_bytes")
        if (not isinstance(path, str) or not path.startswith(".trellis/spec/")
                or not isinstance(sha, str) or not isinstance(size, int)
                or isinstance(size, bool)):
            continue
        safe.append({"path": path, "sha256": sha, "size_bytes": size})
    safe.sort(key=lambda item: item["path"])
    keywords = _ROLE_KEYWORDS[role_kind]
    if role_kind == "all":
        return safe
    matched = [
        item for item in safe
        if any(keyword in item["path"].lower() for keyword in keywords)
    ]
    if not matched and role_kind == "executor" and safe:
        return safe
    return matched


def _read_bounded_regular(root: Path, rel: str) -> tuple[bytes | None, str | None]:
    """Read one bounded regular file without following links."""
    target = root / rel
    try:
        paths.reject_reparse_chain(target)
        if paths.is_reparse_point(target):
            return None, "unsafe_task_path"
        info = os.lstat(target)
        if not stat.S_ISREG(info.st_mode):
            return None, "task_file_not_regular"
    except FileNotFoundError:
        return None, "task_file_missing"
    except (OSError, ValueError):
        return None, "unsafe_task_path"
    fd = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "task_file_not_regular"
        if info.st_size > MAX_FILE_BYTES:
            return None, "task_file_too_large"
        with os.fdopen(fd, "rb") as handle:
            fd = None
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            return None, "task_file_too_large"
        return data, None
    except OSError:
        return None, "unreadable_task_file"
    finally:
        if fd is not None:
            os.close(fd)


def _safe_read_file(root: Path, rel: str, diagnostics: list) -> bytes | None:
    data, code = _read_bounded_regular(root, rel)
    if code is not None:
        diagnostics.append({"code": code, "path": rel})
        return None
    return data


def _count_work_packages(raw: bytes, rel: str, diagnostics: list) -> int:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        diagnostics.append({"code": "task_implement_jsonl_not_utf8", "path": rel})
        return 0
    count = 0
    for index, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            diagnostics.append({
                "code": "invalid_implement_jsonl_line",
                "path": rel, "line": index,
            })
            continue
        if isinstance(item, dict):
            count += 1
    return count


def _collect_task(
    root: Path, task_id: str, diagnostics: list
) -> tuple[dict[str, dict], dict]:
    validated = validate_trellis_task_id(task_id)
    base = f".trellis/tasks/{validated}"
    refs: dict[str, dict] = {}
    prd_rel = f"{base}/prd.md"
    impl_rel = f"{base}/implement.jsonl"
    prd_raw = _safe_read_file(root, prd_rel, diagnostics)
    impl_raw = _safe_read_file(root, impl_rel, diagnostics)
    if prd_raw is not None:
        refs[prd_rel] = {
            "path": prd_rel,
            "sha256": hashlib.sha256(prd_raw).hexdigest(),
            "size_bytes": len(prd_raw),
            "kind": "task_prd",
        }
    count = 0
    if impl_raw is not None:
        refs[impl_rel] = {
            "path": impl_rel,
            "sha256": hashlib.sha256(impl_raw).hexdigest(),
            "size_bytes": len(impl_raw),
            "kind": "task_implement_jsonl",
        }
        count = _count_work_packages(impl_raw, impl_rel, diagnostics)
    task_info = {
        "task_id": validated,
        "has_prd": prd_raw is not None,
        "has_implement_jsonl": impl_raw is not None,
        "work_package_count": count,
    }
    return refs, task_info


def build_trellis_dispatch_context(
    project_root,
    effective_config=None,
    *,
    role_kind: str = "executor",
    trellis_task: str | None = None,
    in_flight_attempts: int = 0,
) -> dict:
    """Build a read-only Trellis dispatch context projection."""
    state = resolve_trellis_plugin_state(
        effective_config, in_flight_attempts=in_flight_attempts)
    if state != "enabled":
        return _empty_context(state)
    indexed = index_trellis_workspace(project_root, enabled=True)
    diagnostics = [
        dict(item) for item in (indexed.get("diagnostics") or [])
        if isinstance(item, dict)
    ]
    selected = _select_specs(indexed.get("specs") or [], role_kind)
    root = Path(project_root).absolute()
    refs: dict[str, dict] = {}
    for spec in selected:
        refs[spec["path"]] = {
            "path": spec["path"],
            "sha256": spec["sha256"],
            "size_bytes": spec["size_bytes"],
            "kind": "spec",
        }
    task_info = None
    if trellis_task is not None:
        task_refs, task_info = _collect_task(root, trellis_task, diagnostics)
        refs.update(task_refs)
    material_paths = sorted(refs)
    return {
        "schema": TRELLIS_DISPATCH_CONTEXT_SCHEMA,
        "plugin_state": state,
        "active": bool(indexed.get("active")),
        "material_paths": material_paths,
        "refs": [refs[path] for path in material_paths],
        "spec_count": len(selected),
        "task_info": task_info,
        "citation_only": True,
        "diagnostics": diagnostics,
    }


def _valid_package_id(value) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if ".." in value or "/" in value or "\\" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    return _TASK_ID_RE.fullmatch(value) is not None


def _reject_json_constant(value):
    raise ValueError(f"invalid_json_constant:{value}")


def _no_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _parse_package_line(line: str) -> dict:
    try:
        item = json.loads(
            line, object_pairs_hook=_no_duplicate_json_keys,
            parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        raise TrellisPackageError("trellis_manifest_invalid") from None
    if not isinstance(item, dict):
        raise TrellisPackageError("trellis_manifest_invalid")
    return item


def _has_forbidden_package_field(item: Mapping) -> bool:
    hard_tokens = ("role", "pool", "model", "provider", "vendor", "executor",
                   "seat", "family")
    for key in item:
        lowered = str(key).lower()
        if lowered in _FORBIDDEN_PACKAGE_FIELDS:
            return True
        if any(token in lowered for token in hard_tokens):
            return True
    return False


def _normalize_package_depends(value) -> list[str]:
    if not isinstance(value, list):
        raise TrellisPackageError("trellis_manifest_invalid")
    deps = []
    for raw in value:
        if not _valid_package_id(raw) or raw in deps:
            raise TrellisPackageError("trellis_manifest_invalid")
        deps.append(raw)
    return deps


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
