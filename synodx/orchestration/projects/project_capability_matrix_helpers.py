"""Extracted submodule ``project_capability_matrix_helpers`` from ``project_capability_matrix.py``."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
    resolve_item_taxonomy_version,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError,
    resolve_entry_for_mode,
    validate_host_hook_isolation,
    validate_mode_overrides,
    validate_readonly_tool_access,
    validate_work_approval_mode,
)
from synodx.runtime.execution.process_env_policy import (
    merge_process_env,
    resolve_command_executable,
)
from synodx.policy.config.layered_config_manager import default_global_config_path
from synodx.orchestration.mobile.mobile_task_executor_render import (
    check_env_policy_conflicts,
    validate_blocked_env_keys,
    validate_env_mapping,
)
from synodx.runtime.paths import resolve_project_runtime_dir


_EVIDENCE_KINDS = {"observed_catalog": "observe", "verified_readonly_invocation": "readonly", "verified_isolated_write": "write"}


_EVIDENCE_ORDER = ("observe", "readonly", "write")


_POOL_HINT_FIELDS = ("pool_gates", "pool_usage_weights", "pool_concurrency_limits", "pool_preferred_models", "pool_include_models", "pool_exclude_models", "pool_allowed_roles", "pool_model_controls")


def _file_sha(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16] if Path(path).is_file() else ""
    except OSError:
        return ""


def fallback_runtime_paths(filename, *, global_config_path=None, primary_root=None, target_root=None) -> tuple[Path, ...]:
    """全局配置同目录与主项目运行目录的回退文件，仅返回真实存在者并去重。"""
    global_dir = Path(global_config_path).parent if global_config_path else default_global_config_path().parent
    candidates = [global_dir / filename]
    if primary_root is not None and (target_root is None or Path(primary_root).resolve() != Path(target_root).resolve()):
        candidates.extend((resolve_project_runtime_dir(primary_root) / filename, Path(primary_root) / ".synodx" / filename))
    found = [(str(path.resolve()), path) for path in candidates if path.is_file()]
    return tuple(next(path for key, path in found if key == k) for k in dict.fromkeys(key for key, _ in found))


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _runtime_base(project_root) -> Path:
    return resolve_project_runtime_dir(project_root)


def _rows_payload(payload, keys):
    rows = next((payload[key] for key in keys if isinstance(payload.get(key), list)), []) if isinstance(payload, dict) else payload
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _executor_pool(row) -> str:
    return str(row.get("pool") or "").strip()


def _executor_argv_head(entry: dict) -> str:
    argv = entry.get("argv_template") or []
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        return argv[0]
    return ""


def _command_ready_in_effective_env(entry: dict, head: str) -> bool:
    try:
        overrides = entry["env"] if "env" in entry else None
        blocked = entry["blocked_env_keys"] if "blocked_env_keys" in entry else ()
        eff_env = merge_process_env(overrides, blocked_env_keys=blocked)
    except (TypeError, ValueError):
        return False
    return resolve_command_executable(head, eff_env, blocked_env_keys=blocked) is not None


def executor_command_ready(entry: dict, check_executable: bool = True) -> bool:
    head = _executor_argv_head(entry)
    if not head or head != head.strip():
        return False
    if not check_executable or entry.get("skip_which_check") is True:
        return True
    return _command_ready_in_effective_env(entry, head)


def _executor_env_policy_ok(item) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        if "env" in item:
            validate_env_mapping(item["env"], case_insensitive=True)
        blocked = ()
        if "blocked_env_keys" in item:
            blocked = validate_blocked_env_keys(item["blocked_env_keys"], case_insensitive=True)
        check_env_policy_conflicts(item.get("env") if "env" in item else None, blocked, case_insensitive=True)
    except ValueError:
        return False
    return True


def _mode_override_specs_ok(item) -> bool:
    overrides = item.get("mode_overrides")
    if "mode_overrides" not in item:
        try:
            validate_host_hook_isolation(item)
            validate_readonly_tool_access(item)
            validate_work_approval_mode(item)
        except DispatchProfileError:
            return False
        return True
    if not isinstance(overrides, dict) or any(not isinstance(value, dict) for value in overrides.values()):
        return False
    for mode in ("ask", "work"):
        view = resolve_entry_for_mode(item, mode)
        if view is None:
            continue
        if not _executor_env_policy_ok(view):
            return False
        try:
            validate_host_hook_isolation(view, mode=mode)
            validate_readonly_tool_access(view)
            validate_work_approval_mode(view)
        except (DispatchProfileError, ValueError):
            return False
    return True


def _valid_executor_spec(item) -> bool:
    if not isinstance(item, dict):
        return False
    pool = item.get("pool")
    argv = item.get("argv_template")
    valid_argv = (
        isinstance(argv, list)
        and bool(argv)
        and all(isinstance(part, str) for part in argv)
        and bool(argv[0].strip())
    )
    valid_pool = isinstance(pool, str) and bool(pool.strip())
    valid_readonly = (
        "declared_readonly" not in item
        or type(item["declared_readonly"]) is bool
    )
    modes = item.get("modes")
    valid_modes = (
        "modes" not in item
        or (
            isinstance(modes, list)
            and bool(modes)
            and all(mode in ("ask", "work") for mode in modes)
        )
    )
    if not (valid_argv and valid_pool and valid_readonly and valid_modes):
        return False
    try:
        validate_mode_overrides(item)
    except DispatchProfileError:
        return False
    return _executor_env_policy_ok(item) and _mode_override_specs_ok(item)


def _read_executor_file(path, *, strict: bool = False) -> list[dict] | None:
    raw = _read_json(path)
    rows = raw.get("executors") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or any(not _valid_executor_spec(item) for item in rows):
        if strict:
            raise ValueError("invalid_executor_spec")
        return None
    return [{**item, "pool": str(item["pool"]).strip()} for item in rows]


def _local_executors_status(project_root, executors_path):
    target = (Path(executors_path) if executors_path is not None else _runtime_base(project_root) / "turn-executors.json")
    if not target.is_file():
        return "missing", None
    rows = _read_executor_file(target, strict=False)
    return ("corrupt", None) if rows is None else ("ok", rows)


def resolve_effective_executor_rows(project_root, *, executors_path=None, fallback_paths=(), enabled_pools=None, strict_local: bool = False, fallback_pool_filter=None) -> list[dict]:
    allowed = None if enabled_pools is None else {str(p).strip() for p in enabled_pools}
    if executors_path is not None:
        rows = _read_executor_file(Path(executors_path), strict=strict_local) if Path(executors_path).is_file() else None
        return [row for row in rows or [] if allowed is None or _executor_pool(row) in allowed]
    local_path = _runtime_base(project_root) / "turn-executors.json"
    keep = lambda pool: (allowed is None or pool in allowed) and (fallback_pool_filter is None or fallback_pool_filter(pool))
    if not local_path.is_file():
        first = next((rows for rows in (_read_executor_file(p, strict=False) for p in fallback_paths) if rows is not None), [])
        return [row for row in first if keep(_executor_pool(row))]
    rows = _read_executor_file(local_path, strict=strict_local) or []
    present = {_executor_pool(row) for row in rows if _executor_pool(row)}
    for candidate in fallback_paths:
        if (extra := _read_executor_file(candidate, strict=False)) is None:
            continue
        new_pools = {p for p in ({_executor_pool(row) for row in extra if _executor_pool(row)} - present) if keep(p)}
        rows.extend(row for row in extra if _executor_pool(row) in new_pools)
        present |= new_pools
    return rows


def _command_modes(row):
    raw = row.get("modes", ("ask", "work"))
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(mode for mode in raw if mode in ("ask", "work")))


def _command_views(row):
    """Mode-resolved command views, or None when the row has no mode_overrides."""
    if not isinstance(row.get("mode_overrides"), dict):
        return None
    views = []
    for mode in _command_modes(row):
        view = resolve_entry_for_mode(row, mode)
        if view is not None:
            views.append(view)
    return tuple(views)


def _row_command_ready(row, check_executable: bool = True) -> bool:
    views = _command_views(row)
    if views is None:
        return executor_command_ready(row, check_executable)
    for view in views:
        if executor_command_ready(view, check_executable):
            return True
    return False


def _addressed_models(entry, pool, named, resolvable_ids):
    argv = entry.get("argv_template") or ()
    slotted = any("{model}" in part for part in argv if isinstance(part, str))
    named_ids = {named} if named else set()
    if slotted:
        return set(resolvable_ids.get(pool, ())) | named_ids
    return named_ids


def _executor_map(rows, resolvable_ids):
    index = {}
    for row in rows:
        pool = row["pool"].strip()
        entry = index.setdefault(pool, {"modes": [], "model_ids": set(), "ready": False, "ready_models": set()})
        entry["modes"] = list(dict.fromkeys([*entry["modes"], *(m.strip() for m in (row.get("modes") if isinstance(row.get("modes"), list) else ()) if isinstance(m, str) and m.strip())]))
        named = row["model_id"].strip() if isinstance(row.get("model_id"), str) else ""
        views = _command_views(row)
        sources = (row,) if views is None else views
        for source in sources:
            cands = _addressed_models(source, pool, named, resolvable_ids)
            entry["model_ids"].update(cands)
            if executor_command_ready(source, True):
                entry["ready"] = True
                entry["ready_models"].update(cands)
    return index


def _normalize_row_tiers(row: dict, container_ver=None) -> dict:
    ver = resolve_item_taxonomy_version(row, container_ver, default=1)
    out = dict(row)
    for field in ("capability_tier", "probed_capability_tier"):
        raw = out.get(field)
        if isinstance(raw, str) and raw.strip():
            out[field] = normalize_capability_tier(raw, taxonomy_version=ver)
    out["tier_taxonomy_version"] = CURRENT_TIER_TAXONOMY_VERSION
    return out


def _catalog_models(project_root):
    payload = _read_json(_runtime_base(project_root) / "discovered-models.json")
    container_ver = payload.get("tier_taxonomy_version") if isinstance(payload, dict) else None
    rows = _rows_payload(payload, ("models", "candidates", "profiles"))
    catalog = {}
    for row in rows:
        pool, model_id = row.get("pool") or row.get("backend_pool_id") or row.get("account_group_id"), row.get("model_id") or row.get("exact_model_id")
        if isinstance(pool, str) and pool.strip() and isinstance(model_id, str) and model_id.strip():
            norm = _normalize_row_tiers(row, container_ver)
            catalog.setdefault(pool.strip(), []).append({**norm, "pool": pool.strip(), "model_id": model_id.strip()})
    return catalog
