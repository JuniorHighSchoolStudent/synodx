"""代码规模与防膨胀门禁（Layer 6 内部工具，仅依赖标准库）。

固化基线 ``d9216313`` 的 41 个历史 >800 行文件只减不增上限，并对新增函数、
新增文件、协调请求证据 JSON 体积及废弃 API/UI 引用提供只读审计。
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path

# 基线 d9216313 实测 synodx/*.py 中全部 41 个 > 800 行文件的精确物理行数。
LEGACY_LINE_CAPS: dict[str, int] = {
    "acp_stdio_client.py": 2117,
    "bootstrap_optimization_engine.py": 528,
    "capability_discovery_allocator.py": 418,
    "capability_evidence_ledger.py": 931,
    "cli_commands.py": 646,
    "cost_quota_policy.py": 101,
    "dashboard_control_center_routes.py": 1367,
    "dashboard_control_center_ui.py": 1732,
    "dashboard_plan_review_ui.py": 1440,
    "dashboard_plugins_ui.py": 1525,
    "dashboard_scheduler_app_ui.py": 1079,
    "dashboard_session_routes.py": 1971,
    "dashboard_session_ui.py": 1347,
    "dashboard_shell_styles.py": 2440,
    "dashboard_snapshot_service.py": 1237,
    "dashboard_trace_ui.py": 5285,
    "dashboard_ui_assets.py": 1058,
    "dashboard_viewer_redaction.py": 1050,
    "dispatch_analytics.py": 359,
    "dispatch_audit_wave.py": 399,
    "dispatch_command.py": 5453,
    "dispatch_executor_profile.py": 387,
    "dispatch_governance_gate.py": 401,
    "dispatch_probe.py": 280,
    "dispatch_roster_audit.py": 190,
    "dispatch_seats.py": 467,
    "dispatch_wave.py": 53,
    "doc_hygiene_auditor.py": 86,
    "layered_config_manager.py": 426,
    "mobile_task_bridge_attempts.py": 26,
    "mobile_task_executor.py": 216,
    "plan_cross_review_engine.py": 508,
    "plan_cross_review_policy.py": 87,
    "project_external_onboarder.py": 88,
    "request_archive_compressor.py": 380,
    "session_rotation_coordinator.py": 629,
    "store_bootstrap_lessons.py": 116,
    "trace_lane_registry.py": 8030,
    "trace_timeline_contract.py": 1554,
    "unified_scheduler_hub.py": 420,
    "user_selection_policy.py": 63,
}

# 基线 d9216313 实测 > 100 行函数数量为 0。
LEGACY_FUNC_LINE_CAPS: dict[str, int] = {}

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_SKIP_DIRS = frozenset({"dashboard_static", "__pycache__"})
_SUBPACKAGE_FILE_LIMIT = 400


def _rel_str(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _normalize_legacy_key(key: str) -> str:
    value = Path(key).as_posix().lstrip("/")
    return value if value.startswith("synodx/") else f"synodx/{value}"


def _normalize_func_key(key: str) -> str:
    path_part, sep, func = key.partition(":")
    normalized = _normalize_legacy_key(path_part)
    return f"{normalized}:{func}" if sep else normalized


def _iter_python_files(root: Path) -> list[Path]:
    package = root / "synodx"
    if not package.is_dir():
        return []
    files = []
    for path in package.rglob("*.py"):
        dirs = path.relative_to(package).parts[:-1]
        if any(part.startswith(".") or part in _SKIP_DIRS for part in dirs):
            continue
        files.append(path)
    return sorted(files, key=lambda p: p.relative_to(package).as_posix())


def _resolve_input(root: Path, item: str | Path) -> Path:
    candidate = Path(item)
    return candidate if candidate.is_absolute() else root / candidate


def _scan_function_lines(path: Path, rel: str, source: str, *,
                         func_caps: Mapping[str, int],
                         max_func_lines: int) -> tuple[list[dict], list[dict]]:
    tree = ast.parse(source, filename=str(path))
    violations: list[dict] = []
    inventory: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, _FUNCTION_NODES):
            continue
        lines = node.end_lineno - node.lineno + 1
        key = f"{rel}:{node.name}"
        if key in func_caps:
            cap = func_caps[key]
            if lines > cap:
                violations.append({"path": rel, "function": node.name, "lines": lines,
                                   "limit": cap, "code": "legacy_function_grew"})
            else:
                inventory.append({"path": rel, "function": node.name,
                                  "lines": lines, "cap": cap})
        elif lines > max_func_lines:
            violations.append({"path": rel, "function": node.name, "lines": lines,
                               "limit": max_func_lines, "code": "function_exceeds_limit"})
    return violations, inventory


def audit_python_size_and_bloat(
    root: Path,
    *,
    max_func_lines: int = 100,
    new_file_soft_limit: int = 400,
    new_file_hard_limit: int = 800,
    legacy_line_caps: Mapping[str, int] | None = None,
    legacy_func_caps: Mapping[str, int] | None = None,
) -> dict:
    """递归扫描 ``synodx/**/*.py`` 的函数与文件物理行数，返回硬违例与软告警。"""
    root = Path(root)
    raw_caps = LEGACY_LINE_CAPS if legacy_line_caps is None else legacy_line_caps
    raw_func_caps = LEGACY_FUNC_LINE_CAPS if legacy_func_caps is None else legacy_func_caps
    caps = {_normalize_legacy_key(key): value for key, value in raw_caps.items()}
    func_caps = {_normalize_func_key(key): value for key, value in raw_func_caps.items()}
    function_violations: list[dict] = []
    legacy_function_inventory: list[dict] = []
    legacy_growth_violations: list[dict] = []
    file_hard_violations: list[dict] = []
    soft_warnings: list[dict] = []
    package = root / "synodx"
    files = _iter_python_files(root)
    for path in files:
        rel = _rel_str(root, path)
        is_subpackage = len(path.relative_to(package).parts) > 1
        try:
            source = path.read_text(encoding="utf-8")
            lines = len(source.splitlines())
            file_func_violations, inventory = _scan_function_lines(
                path, rel, source, func_caps=func_caps, max_func_lines=max_func_lines)
        except (OSError, UnicodeError, SyntaxError) as error:
            file_hard_violations.append({"path": rel, "lines": 0, "limit": 0,
                                         "code": "unparseable_source", "error": str(error)})
            continue
        function_violations.extend(file_func_violations)
        legacy_function_inventory.extend(inventory)
        cap = caps.get(rel) if not is_subpackage else None
        if cap is not None:
            if lines > cap:
                legacy_growth_violations.append({"path": rel, "lines": lines,
                                                 "cap": cap, "code": "legacy_god_file_grew"})
        elif is_subpackage:
            if lines > _SUBPACKAGE_FILE_LIMIT:
                file_hard_violations.append({"path": rel, "lines": lines,
                                             "limit": _SUBPACKAGE_FILE_LIMIT,
                                             "code": "subpackage_file_exceeds_limit"})
        elif lines > new_file_hard_limit:
            file_hard_violations.append({"path": rel, "lines": lines,
                                         "limit": new_file_hard_limit,
                                         "code": "new_file_exceeds_hard_limit"})
        elif lines > new_file_soft_limit:
            soft_warnings.append({"path": rel, "lines": lines,
                                  "limit": new_file_soft_limit,
                                  "code": "new_file_soft_limit_warning"})
    ok = not (function_violations or legacy_growth_violations or file_hard_violations)
    return {
        "schema": "code-size-and-bloat-gate/1",
        "ok": ok,
        "checked_files": len(files),
        "function_violations": function_violations,
        "legacy_function_inventory": legacy_function_inventory,
        "legacy_growth_violations": legacy_growth_violations,
        "file_hard_violations": file_hard_violations,
        "soft_warnings": soft_warnings,
    }


def audit_coordination_request_bloat(
    root: Path,
    *,
    max_evidence_json_bytes: int = 262144,
    tracked_paths: Sequence[str | Path] | None = None,
) -> dict:
    """检查协调请求证据 JSON 是否超出体积极限。"""
    root = Path(root)
    if tracked_paths is None:
        paths = sorted((root / "coordination" / "requests").glob("*/evidence/*.json"))
    else:
        paths = [_resolve_input(root, item) for item in tracked_paths]
    oversized: list[dict] = []
    for path in paths:
        if not path.is_file():
            continue
        size = path.stat().st_size
        if size > max_evidence_json_bytes:
            oversized.append({"path": _rel_str(root, path), "bytes": size})
    return {"ok": not oversized, "max_bytes": max_evidence_json_bytes,
            "oversized_files": oversized}


def _default_ui_targets(root: Path) -> list[Path]:
    package = root / "synodx"
    targets = sorted(package.glob("dashboard_*_ui.py"))
    extra = package / "dashboard_ui_assets.py"
    if extra.is_file():
        targets.append(extra)
    return targets


def audit_deprecated_api_ui_references(
    root: Path,
    *,
    deprecated_map: Mapping[str, str],
    target_files: Sequence[Path] | None = None,
) -> dict:
    """检查 UI 视图模块是否仍引用已废弃 API 路径。"""
    root = Path(root)
    targets = (_default_ui_targets(root) if target_files is None
               else [_resolve_input(root, item) for item in target_files])
    hits: list[dict] = []
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for deprecated_path, replacement in deprecated_map.items():
            if deprecated_path in text:
                hits.append({"path": _rel_str(root, path),
                             "deprecated_path": deprecated_path,
                             "replacement": replacement})
    return {"ok": not hits, "hits": hits}
