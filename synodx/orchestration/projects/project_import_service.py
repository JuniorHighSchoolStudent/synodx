"""零复制会话索引与幂等外部导入服务（Layer 4）。

只持久化会话指针与白名单元数据，绝不复制对话正文；项目接入复用既有
``onboard_external_project`` 与 ``onboarded_project_registry``，不另建注册表。
"""
from __future__ import annotations

import inspect
import json
import os
import tempfile
from pathlib import Path

from synodx.runtime.adapters.claude_codex_import_adapter import register_builtin_import_adapters
from synodx.runtime.adapters.import_source_adapter import get_import_source_adapter, list_import_source_adapters, register_import_source_adapter, scan_import_sources
from synodx.orchestration.projects.onboarded_project_registry import default_registry_path
from synodx.orchestration.projects.project_external_onboarder import ExternalOnboardingError, onboard_external_project
from synodx.orchestration.projects.project_import_receipt import IMPORT_RECEIPT_SCHEMA, RESUME_PLAN_SCHEMA, build_native_resume_plan, capture_allowlist_snapshot, compare_allowlist_snapshots

IMPORT_INDEX_SCHEMA = "imported-sessions-index/1"
_INDEX_ENV = "SYNODX_IMPORT_INDEX_PATH"
_BUILTIN_ALLOWLISTS = {"claude-code": (".claude", ("projects",)),
                       "codex": (".codex", ("session_index.jsonl", "sessions"))}


class ImportIndexCorruptError(ValueError):
    """索引文件存在但损坏：fail-closed，绝不回退为空索引覆盖原文件。"""

    code = "import_index_corrupt"


def default_import_index_path(home_dir: Path | None = None) -> Path:
    """返回会话索引路径；环境变量优先，默认 ``~/.synodx/imported-sessions.json``。"""
    override = os.environ.get(_INDEX_ENV)
    if override:
        return Path(override)
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".synodx" / "imported-sessions.json"


def ensure_builtin_import_adapters_registered() -> None:
    """幂等注册内置 claude-code/codex 适配器，不覆盖已注册的自定义适配器。"""

    def _register_if_absent(source_id: str, adapter) -> None:
        if get_import_source_adapter(source_id) is None:
            register_import_source_adapter(source_id, adapter)

    register_builtin_import_adapters(_register_if_absent)


def scan_external_import_sources(
    *,
    home_dir: Path | None = None,
    sources: tuple[str, ...] | None = None,
    recent_days: int = 30,
    now_ts: float | None = None,
) -> dict:
    """确保内置适配器已注册后汇总扫描外部导入源（只读取白名单元数据）。"""
    ensure_builtin_import_adapters_registered()
    return scan_import_sources(
        home_dir=home_dir, sources=sources, recent_days=recent_days, now_ts=now_ts)


def _load_index(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ImportIndexCorruptError(f"import index unreadable: {path}") from exc
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, dict):
        raise ImportIndexCorruptError(f"missing sessions object: {path}")
    return dict(sessions)


def _write_index(path: Path, document: dict) -> None:
    """原子写索引：mkstemp + fsync + os.replace，只含指针与白名单元数据。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    handle, tmp_name = tempfile.mkstemp(prefix=".import-index-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        os.unlink(tmp_name)
        raise


def _merge_sessions(existing: dict, pointers: list[dict]) -> tuple[dict, int, int]:
    """按 (source_id, session_id) 去重合并；内容未变时不计 added/updated。"""
    merged, added, updated = dict(existing), 0, 0
    for pointer in pointers:
        key = f"{pointer['source_id']}::{pointer['session_id']}"
        prior = merged.get(key)
        if prior == pointer:
            continue
        merged[key] = pointer
        added += 1 if prior is None else 0
        updated += 0 if prior is None else 1
    return merged, added, updated


def _supported_sources(scan: dict) -> list[dict]:
    return [
        source for source in scan.get("sources") or []
        if source.get("capability_state") == "supported"
        and source.get("source_root") and Path(source["source_root"]).is_dir()
    ]


def _before_snapshots(sources: tuple[str, ...] | None, home: Path) -> dict[str, dict]:
    """扫描前对目标已注册适配器采集白名单快照，用于证明扫描零侵入。"""
    ids = (tuple(str(item).strip() for item in sources if str(item).strip())
           if sources is not None
           else tuple(item["source_id"] for item in list_import_source_adapters()))
    snapshots = {}
    for source_id in ids:
        adapter = get_import_source_adapter(source_id)
        method = getattr(adapter, "allowlist_spec", None)
        if callable(method):
            spec = method(home)
        else:
            root = getattr(adapter, "source_root", None)
            paths = getattr(adapter, "allowlist_paths", None)
            builtin = _BUILTIN_ALLOWLISTS.get(source_id)
            spec = ((Path(root), list(paths or ())) if root else
                    (home / builtin[0], list(builtin[1])) if builtin else None)
        if spec and spec[0] is not None:
            snapshots[source_id] = capture_allowlist_snapshot(spec[0], list(spec[1]))
    return snapshots


def _build_proofs(sources: list[dict], before: dict) -> list[dict]:
    proofs = []
    for source in sources:
        source_id = str(source.get("source_id"))
        if source_id not in before:
            continue
        after = capture_allowlist_snapshot(
            Path(source["source_root"]), source.get("allowlist_paths") or [])
        proof = compare_allowlist_snapshots(before[source_id], after)
        proof["source_id"] = source_id
        proofs.append(proof)
    return proofs


def _selected_sessions(scan: dict, include_all: bool) -> list[dict]:
    selected = []
    for source in scan.get("sources") or []:
        if source.get("capability_state") != "supported":
            continue
        selected.extend(
            pointer for pointer in source.get("sessions") or []
            if include_all or pointer.get("default_selected"))
    return selected


def _project_targets(scan: dict, include_all: bool) -> tuple[list[str], list[dict]]:
    """收集选中且有效的项目规范根，按规范根去重；缺失指针单独记为 skipped。"""
    targets, skipped, seen, seen_missing = [], [], set(), set()
    for source in scan.get("sources") or []:
        if source.get("capability_state") != "supported":
            continue
        for project in source.get("projects") or []:
            if not (include_all or project.get("default_selected")):
                continue
            canonical = project.get("canonical_root")
            if project.get("pointer_status") == "valid" and canonical and Path(canonical).is_dir():
                root = str(Path(canonical).resolve())
                if root not in seen:
                    seen.add(root)
                    targets.append(root)
                continue
            key = str(canonical or project.get("project_root") or "")
            if key and key not in seen_missing:
                seen_missing.add(key)
                skipped.append({
                    "source_id": source.get("source_id"),
                    "project_root": project.get("project_root"),
                    "canonical_root": canonical,
                    "reason": project.get("pointer_status") or "pointer_missing",
                })
    return targets, skipped


def _onboard_one(root: str, mode: str, registry_path: Path | None) -> tuple[str, dict]:
    """接入单个项目；仅当宿主签名支持时传 probe_live=False，避免端口探测。"""
    kwargs: dict = {"mode": mode, "registry_path": registry_path}
    if "probe_live" in inspect.signature(onboard_external_project).parameters:
        kwargs["probe_live"] = False
    try:
        receipt = onboard_external_project(Path(root), **kwargs)
    except ExternalOnboardingError as exc:
        if exc.code == "already_onboarded":
            return "already_onboarded", {"target_root": root, "status": exc.code}
        return "error", {"target_root": root, "error": exc.code}
    status = receipt.get("onboarding_status")
    entry = {"target_root": root, "project_id": receipt.get("project_id"), "status": status}
    return ("already_onboarded" if status == "reused_existing" else "onboarded"), entry


def _onboard_targets(
    roots: list[str], mode: str, registry_path: Path | None) -> tuple[list, list, list]:
    onboarded, already, errors = [], [], []
    for root in roots:
        outcome, entry = _onboard_one(root, mode, registry_path)
        bucket = {"onboarded": onboarded, "already_onboarded": already}.get(outcome, errors)
        bucket.append(entry)
    return onboarded, already, errors


def _source_summary(source: dict) -> dict:
    return {"source_id": source.get("source_id"),
            "capability_state": source.get("capability_state"),
            "source_root": source.get("source_root"),
            "session_count": len(source.get("sessions") or []),
            "project_count": len(source.get("projects") or [])}


def apply_external_source_import(
    *,
    home_dir: Path | None = None,
    sources: tuple[str, ...] | None = None,
    recent_days: int = 30,
    now_ts: float | None = None,
    include_all: bool = False,
    onboard_projects: bool = True,
    onboard_mode: str = "observe",
    registry_path: Path | None = None,
    index_path: Path | None = None,
) -> dict:
    """幂等导入外部会话指针并复用既有项目注册表完成选项目接入。"""
    ensure_builtin_import_adapters_registered()
    before = _before_snapshots(sources, Path(home_dir) if home_dir is not None else Path.home())
    scan = scan_external_import_sources(
        home_dir=home_dir, sources=sources, recent_days=recent_days, now_ts=now_ts)
    index_file = Path(index_path) if index_path is not None else default_import_index_path(home_dir)
    pointers = _selected_sessions(scan, include_all)
    merged, added, updated = _merge_sessions(_load_index(index_file), pointers)
    _write_index(index_file, {"schema": IMPORT_INDEX_SCHEMA, "sessions": merged})
    targets, skipped = _project_targets(scan, include_all) if onboard_projects else ([], [])
    onboarded, already, errors = (_onboard_targets(targets, onboard_mode, registry_path)
                                  if onboard_projects else ([], [], []))
    return {
        "schema": IMPORT_RECEIPT_SCHEMA,
        "index_path": str(index_file),
        "registry_path": str(registry_path if registry_path is not None
                            else default_registry_path(home_dir)),
        "imported_sessions": pointers,
        "added_sessions": added,
        "updated_sessions": updated,
        "total_sessions": len(merged),
        "onboarded_projects": onboarded,
        "already_onboarded": already,
        "skipped_missing_projects": skipped,
        "onboarding_errors": errors,
        "zero_intrusion_proofs": _build_proofs(_supported_sources(scan), before),
        "sources": [_source_summary(source) for source in scan.get("sources") or []],
    }


def _plan(session_id: str, source_id: str | None, status: str, reason: str) -> dict:
    return {"schema": RESUME_PLAN_SCHEMA, "status": status, "executable": False,
            "reason": reason, "session_id": session_id, "source_id": source_id,
            "argv": None, "cwd": None, "external_native_tool_write_scope": None}


def resolve_imported_session_resume(
    session_id: str,
    *,
    source_id: str | None = None,
    index_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict:
    """按本地索引查找会话指针并产出原生 resume 计划；未索引不伪造恢复。"""
    path = Path(index_path) if index_path is not None else default_import_index_path(home_dir)
    try:
        sessions = _load_index(path)
    except ImportIndexCorruptError:
        return _plan(session_id, source_id, "index_corrupt", "index_corrupt")
    matches = [pointer for pointer in sessions.values()
               if isinstance(pointer, dict) and pointer.get("session_id") == str(session_id)
               and (source_id is None or pointer.get("source_id") == source_id)]
    matching = sorted({str(pointer.get("source_id")) for pointer in matches})
    if source_id is None and len(matching) >= 2:
        plan = _plan(session_id, None, "ambiguous_session_id", "ambiguous_session_id")
        plan["matching_sources"] = matching
        return plan
    if not matches:
        return _plan(session_id, source_id, "pointer_missing", "session_not_indexed")
    return build_native_resume_plan(matches[0])
