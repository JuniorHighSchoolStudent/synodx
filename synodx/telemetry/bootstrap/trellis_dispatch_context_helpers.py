"""Extracted submodule ``trellis_dispatch_context_helpers`` from ``trellis_dispatch_context.py``."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime import paths
from synodx.telemetry.bootstrap.trellis_spec_plugin import (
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
