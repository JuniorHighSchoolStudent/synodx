"""Layer 5: read-only Trellis specification workspace plugin."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime import paths

TRELLIS_PLUGIN_ID = "project_spec.trellis"
PLUGIN_LIFECYCLE_STATES = frozenset({
    "registered", "validated", "enabled", "draining", "disabled",
})
MAX_DEPTH = 4
MAX_FILES = 128
MAX_FILE_BYTES = 65536
MAX_TOTAL_BYTES = 524288

def _reject_reparse(path: Path) -> None:
    guard = getattr(paths, "reject_reparse_chain", paths._reject_reparse_chain)
    guard(path)


def _is_reparse(path: Path) -> bool:
    guard = getattr(paths, "is_reparse_point", paths._is_reparse_point)
    return bool(guard(path))


def resolve_trellis_plugin_state(effective_config: Mapping | None, *,
                                 in_flight_attempts: int = 0) -> str:
    """Resolve plugin lifecycle state; in-flight attempts keep it draining."""
    enabled: list[str] = []
    if isinstance(effective_config, Mapping):
        raw = effective_config.get("enabled_plugins")
        if isinstance(raw, (list, tuple, set, frozenset)):
            enabled = [item for item in raw if isinstance(item, str)]
    if TRELLIS_PLUGIN_ID in enabled:
        return "enabled"
    try:
        attempts = int(in_flight_attempts)
    except (TypeError, ValueError):
        attempts = 0
    if attempts > 0:
        return "draining"
    return "disabled"


def _base_result(*, state: str, active: bool, specs: list | None = None,
                 tasks: list | None = None, truncated: bool = False,
                 skipped_unsafe: int = 0, diagnostics: list | None = None) -> dict:
    return {
        "plugin_id": TRELLIS_PLUGIN_ID,
        "state": state,
        "active": active,
        "specs": list(specs or []),
        "tasks": list(tasks or []),
        "truncated": truncated,
        "skipped_unsafe": skipped_unsafe,
        "diagnostics": list(diagnostics or []),
    }


def _entry_kind(path: Path) -> str:
    try:
        if _is_reparse(path):
            return "unsafe"
        _reject_reparse(path)
    except ValueError:
        return "unsafe"
    except OSError:
        return "unreadable"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    mode = info.st_mode
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "unsafe"


def _record_file(child: Path, rel_posix: str, state: dict) -> None:
    if state["file_count"] >= MAX_FILES or state["stop"]:
        state["truncated"] = True
        state["stop"] = True
        return
    try:
        info = os.lstat(child)
    except OSError:
        state["diagnostics"].append({"code": "unreadable_stat", "path": rel_posix})
        return
    size = int(info.st_size)
    if size > MAX_FILE_BYTES:
        state["truncated"] = True
        return
    if state["total_bytes"] + size > MAX_TOTAL_BYTES:
        state["truncated"] = True
        state["stop"] = True
        return
    if _entry_kind(child) != "file":
        state["skipped_unsafe"] += 1
        state["diagnostics"].append({"code": "unsafe_file", "path": rel_posix})
        return
    try:
        with open(child, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        state["diagnostics"].append({"code": "unreadable_file", "path": rel_posix})
        return
    if len(data) > MAX_FILE_BYTES:
        state["truncated"] = True
        return
    if state["total_bytes"] + len(data) > MAX_TOTAL_BYTES:
        state["truncated"] = True
        state["stop"] = True
        return
    state["total_bytes"] += len(data)
    state["file_count"] += 1
    state["files"].append({
        "path": rel_posix,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    })


def _walk_tree(top_dir: Path, top_name: str, state: dict) -> None:
    stack: list[tuple[Path, tuple[str, ...], int]] = [(top_dir, (top_name,), 0)]
    while stack and not state["stop"]:
        directory, rel_parts, depth = stack.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(list(scan), key=lambda entry: entry.name)
        except OSError:
            state["diagnostics"].append({
                "code": "unreadable_dir",
                "path": ".trellis/" + "/".join(rel_parts),
            })
            continue
        for entry in entries:
            child = Path(entry.path)
            child_parts = rel_parts + (entry.name,)
            rel_posix = ".trellis/" + "/".join(child_parts)
            kind = _entry_kind(child)
            if kind == "unsafe":
                state["skipped_unsafe"] += 1
                state["diagnostics"].append({"code": "unsafe_path", "path": rel_posix})
                continue
            if kind == "missing":
                state["diagnostics"].append({"code": "missing_path", "path": rel_posix})
                continue
            next_depth = depth + 1
            if kind == "dir":
                if next_depth > MAX_DEPTH:
                    state["truncated"] = True
                    continue
                if top_name == "tasks" and len(child_parts) == 2:
                    state["task_names"].add(entry.name)
                stack.append((child, child_parts, next_depth))
            elif kind == "file":
                if next_depth > MAX_DEPTH:
                    state["truncated"] = True
                    continue
                _record_file(child, rel_posix, state)
            else:
                state["diagnostics"].append({"code": "unreadable_path", "path": rel_posix})


def _build_tasks(files: list[dict], discovered: set[str]) -> list[dict]:
    tasks = {
        name: {
            "task_name": name,
            "has_prd": False,
            "has_implement_jsonl": False,
        }
        for name in discovered
    }
    for record in files:
        parts = record["path"].split("/")
        if len(parts) < 4 or parts[0] != ".trellis" or parts[1] != "tasks":
            continue
        task_name = parts[2]
        entry = tasks.setdefault(task_name, {
            "task_name": task_name,
            "has_prd": False,
            "has_implement_jsonl": False,
        })
        if len(parts) == 4 and parts[3] == "prd.md":
            entry["has_prd"] = True
        if len(parts) == 4 and parts[3] == "implement.jsonl":
            entry["has_implement_jsonl"] = True
    return [tasks[name] for name in sorted(tasks)]


def index_trellis_workspace(project_root: Path | str, *,
                            enabled: bool = False) -> dict:
    """Index .trellis/spec and .trellis/tasks read-only without executing code."""
    if not enabled:
        return _base_result(state="disabled", active=False)
    root = Path(project_root)
    root_kind = _entry_kind(root)
    if root_kind == "unsafe":
        return _base_result(
            state="enabled", active=False, skipped_unsafe=1,
            diagnostics=[{"code": "unsafe_project_root", "path": "."}],
        )
    if root_kind == "unreadable":
        return _base_result(
            state="enabled", active=False,
            diagnostics=[{"code": "unreadable_project_root", "path": "."}],
        )
    trellis_path = root / ".trellis"
    trellis_kind = _entry_kind(trellis_path)
    if trellis_kind == "unsafe":
        return _base_result(
            state="enabled", active=False, skipped_unsafe=1,
            diagnostics=[{"code": "unsafe_trellis_dir", "path": ".trellis"}],
        )
    if trellis_kind != "dir":
        skipped = 1 if trellis_kind == "file" else 0
        diagnostics = (
            [{"code": "unexpected_trellis_file", "path": ".trellis"}]
            if trellis_kind == "file" else []
        )
        return _base_result(
            state="enabled", active=False, skipped_unsafe=skipped,
            diagnostics=diagnostics,
        )
    state = {
        "files": [],
        "task_names": set(),
        "truncated": False,
        "skipped_unsafe": 0,
        "diagnostics": [],
        "file_count": 0,
        "total_bytes": 0,
        "stop": False,
    }
    for top_name in ("spec", "tasks"):
        top_path = trellis_path / top_name
        kind = _entry_kind(top_path)
        if kind == "dir":
            _walk_tree(top_path, top_name, state)
        elif kind == "unsafe":
            state["skipped_unsafe"] += 1
            state["diagnostics"].append({
                "code": "unsafe_path", "path": f".trellis/{top_name}",
            })
        elif kind == "file":
            state["skipped_unsafe"] += 1
            state["diagnostics"].append({
                "code": "unexpected_file", "path": f".trellis/{top_name}",
            })
        elif kind == "unreadable":
            state["diagnostics"].append({
                "code": "unreadable_path", "path": f".trellis/{top_name}",
            })
    specs = [
        record for record in state["files"]
        if record["path"].startswith(".trellis/spec/")
    ]
    specs.sort(key=lambda record: record["path"])
    tasks = _build_tasks(state["files"], state["task_names"])
    return _base_result(
        state="enabled", active=True, specs=specs, tasks=tasks,
        truncated=state["truncated"], skipped_unsafe=state["skipped_unsafe"],
        diagnostics=state["diagnostics"],
    )
