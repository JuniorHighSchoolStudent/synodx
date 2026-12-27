"""Coordinator fan-out proposal validation and convergence status."""

from __future__ import annotations

import time
from pathlib import Path, PurePosixPath

from synodx.policy.config import layered_config_manager
from synodx.policy.routing import pool_gate_policy

FANOUT_PROPOSAL_SCHEMA = "coordinator-fanout-proposal/1"
ASSISTANT_ROLE_SCHEMA = "assistant-role-profile/1"
FANOUT_SUMMARY_SCHEMA = "coordinator-fanout-summary/1"
ALLOWED_ITEM_MODES = ("ask", "work")
_ITEM_STATUSES = (
    "completed", "failed", "blocked", "running", "queued", "cancelled", "unknown",
)


class FanoutCoordinatorError(ValueError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FanoutCoordinatorError(code)
    return value.strip()


def _optional_text(value: object, code: str) -> str | None:
    return None if value is None else _text(value, code)


def _single_line(value: object) -> str:
    text = _text(value, "invalid_assistant_summary")
    if "\n" in text or "\r" in text:
        raise FanoutCoordinatorError("invalid_assistant_summary")
    return text


def _allowed_modes(value: object) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or not value:
        raise FanoutCoordinatorError("invalid_allowed_modes")
    modes: list[str] = []
    for item in value:
        if item not in ALLOWED_ITEM_MODES:
            raise FanoutCoordinatorError("invalid_allowed_modes")
        if item not in modes:
            modes.append(item)
    return modes


def _normalize_scope(value: object, code: str = "invalid_write_scope") -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or not value:
        raise FanoutCoordinatorError(code)
    normalized: set[str] = set()
    for raw in value:
        path = _text(raw, code)
        pure = PurePosixPath(path)
        if "\\" in path or pure.is_absolute() or ".." in pure.parts or path[1:2] == ":":
            raise FanoutCoordinatorError(code)
        clean = pure.as_posix()
        if clean in ("", "."):
            raise FanoutCoordinatorError(code)
        normalized.add(clean)
    return sorted(normalized)


def validate_assistant_role(profile: dict) -> dict:
    if not isinstance(profile, dict):
        raise FanoutCoordinatorError("invalid_assistant_role")
    role = {
        "schema": ASSISTANT_ROLE_SCHEMA,
        "role_id": _text(profile.get("role_id"), "invalid_role_id"),
        "summary": _single_line(profile.get("summary")),
        "allowed_modes": _allowed_modes(profile.get("allowed_modes")),
    }
    for key in ("preferred_pool", "exec_tier"):
        value = _optional_text(profile.get(key), f"invalid_{key}")
        if value is not None:
            role[key] = value
    if profile.get("write_scope") is not None:
        role["write_scope"] = _normalize_scope(profile["write_scope"])
    return role


def _canonical_root(value: object) -> str:
    if not isinstance(value, (str, Path)):
        raise FanoutCoordinatorError("invalid_project_root")
    try:
        resolved = Path(value).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise FanoutCoordinatorError("project_root_missing") from error
    if not resolved.is_dir():
        raise FanoutCoordinatorError("project_root_invalid")
    return resolved.as_posix()


def _item_id(value: object, fanout_id: str, index: int) -> str:
    if value is None:
        return f"{fanout_id}:{index}"
    return _text(value, "invalid_item_id")


def _effective_policy(canonical_root: str, cache: dict[str, dict]) -> dict:
    """未显式传入策略时，自动加载项目生效配置作门禁依据；加载失败即 fail-closed。"""
    if canonical_root not in cache:
        try:
            loaded = layered_config_manager.load_effective_config(Path(canonical_root))
        except (layered_config_manager.LayeredConfigError, OSError) as error:
            raise FanoutCoordinatorError("pool_gate_policy_unavailable", str(error)) from error
        cache[canonical_root] = loaded["effective"]
    return cache[canonical_root]


def _build_item(raw: object, index: int, fanout_id: str, policy: dict | None,
                gate_cache: dict[str, dict]) -> dict:
    if not isinstance(raw, dict):
        raise FanoutCoordinatorError("invalid_item")
    role = validate_assistant_role(raw.get("assistant_role"))
    mode = raw.get("mode")
    if mode not in role["allowed_modes"]:
        raise FanoutCoordinatorError("mode_not_allowed")
    canonical_root = _canonical_root(raw.get("project_root"))
    pool = _optional_text(raw.get("preferred_pool"), "invalid_preferred_pool")
    if pool is None:
        pool = role.get("preferred_pool")
    if pool is not None:
        effective = policy if policy is not None else _effective_policy(canonical_root, gate_cache)
        try:
            pool_gate_policy.require_pool_dispatch_allowed(pool, effective)
        except pool_gate_policy.PoolGateBlockedError as error:
            raise FanoutCoordinatorError("pool_disabled_by_gate", str(error)) from error
    raw_scope = raw["write_scope"] if raw.get("write_scope") is not None else role.get("write_scope")
    item = {
        "item_id": _item_id(raw.get("item_id"), fanout_id, index),
        "canonical_root": canonical_root,
        "prompt": _text(raw.get("prompt"), "invalid_prompt"),
        "mode": mode,
        "assistant_role": role,
        "preferred_pool": pool,
        "frozen_model_id": _optional_text(raw.get("frozen_model_id"), "invalid_frozen_model_id"),
        "frozen_effort": _optional_text(raw.get("frozen_effort"), "invalid_frozen_effort"),
        "write_scope": [] if raw_scope is None else _normalize_scope(raw_scope),
    }
    if raw.get("expected_revision") is not None:
        item["expected_revision"] = _text(
            raw.get("expected_revision"), "invalid_expected_revision")
    return item


def _scopes_overlap(left: list[str], right: list[str]) -> bool:
    """大小写规范化后判断重叠，Windows 文件系统下 src/Auth 与 SRC/auth 视为同一路径。"""
    for first in left:
        folded = first.casefold()
        for second in right:
            other = second.casefold()
            if (folded == other or folded.startswith(other + "/")
                    or other.startswith(folded + "/")):
                return True
    return False


def _check_write_scope_isolation(items: list[dict]) -> None:
    groups: dict[str, list[dict]] = {}
    for item in items:
        if item["mode"] == "work":
            groups.setdefault(item["canonical_root"], []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        if any(not item["write_scope"] for item in group):
            raise FanoutCoordinatorError("missing_write_scope")
        for position, left in enumerate(group):
            for right in group[position + 1:]:
                if _scopes_overlap(left["write_scope"], right["write_scope"]):
                    raise FanoutCoordinatorError("overlapping_write_scope")


def build_fanout_proposal(*, fanout_id: str, revision: str, summary_owner: str,
                          items: list[dict], policy: dict | None = None,
                          now_ts: float | None = None) -> dict:
    fid = _text(fanout_id, "invalid_fanout_id")
    rev = _text(revision, "invalid_revision")
    owner = _text(summary_owner, "invalid_summary_owner")
    if not isinstance(items, list) or not items:
        raise FanoutCoordinatorError("invalid_items")
    gate_cache: dict[str, dict] = {}
    built = [_build_item(raw, index, fid, policy, gate_cache)
             for index, raw in enumerate(items)]
    ids = [item["item_id"] for item in built]
    if len(set(ids)) != len(ids):
        raise FanoutCoordinatorError("duplicate_item_id")
    _check_write_scope_isolation(built)
    return {
        "schema": FANOUT_PROPOSAL_SCHEMA,
        "fanout_id": fid,
        "revision": rev,
        "summary_owner": owner,
        "created_at": round(time.time() if now_ts is None else float(now_ts), 3),
        "items": built,
    }


def _index_outcomes(item_outcomes: object, item_ids: set[str]) -> dict[str, str]:
    if isinstance(item_outcomes, (str, bytes)) or not isinstance(item_outcomes, (list, tuple)):
        raise FanoutCoordinatorError("invalid_item_outcomes")
    outcomes: dict[str, str] = {}
    for raw in item_outcomes:
        if not isinstance(raw, dict):
            raise FanoutCoordinatorError("invalid_item_outcome")
        item_id = _text(raw.get("item_id"), "invalid_item_outcome")
        status = raw.get("status")
        if status not in _ITEM_STATUSES:
            raise FanoutCoordinatorError("invalid_item_status")
        if item_id in outcomes:
            raise FanoutCoordinatorError("duplicate_item_outcome")
        if item_id not in item_ids:
            raise FanoutCoordinatorError("unknown_item_id")
        outcomes[item_id] = status
    return outcomes


def _converge(counts: dict[str, int], total: int) -> str:
    if counts["completed"] == total:
        return "completed"
    if counts["failed"] == total:
        return "failed"
    failing = counts["failed"] + counts["blocked"]
    if failing:
        return "failed" if failing == total else "partial_failed"
    if counts["running"]:
        return "running"
    if counts["queued"] == total:
        return "queued"
    return "partial_failed"


def summarize_fanout_status(proposal: dict, item_outcomes: list[dict]) -> dict:
    if not isinstance(proposal, dict):
        raise FanoutCoordinatorError("invalid_proposal")
    items = proposal.get("items")
    if not isinstance(items, list) or not items:
        raise FanoutCoordinatorError("invalid_proposal")
    outcomes = _index_outcomes(item_outcomes, {item.get("item_id") for item in items})
    counts = {status: 0 for status in _ITEM_STATUSES}
    rows = []
    for item in items:
        status = outcomes.get(item.get("item_id"), "unknown")
        counts[status] += 1
        rows.append({
            "item_id": item.get("item_id"),
            "canonical_root": item.get("canonical_root"),
            "mode": item.get("mode"),
            "status": status,
        })
    return {
        "schema": FANOUT_SUMMARY_SCHEMA,
        "fanout_id": proposal.get("fanout_id"),
        "revision": proposal.get("revision"),
        "summary_owner": proposal.get("summary_owner"),
        "status": _converge(counts, len(items)),
        "total": len(items),
        "counts": counts,
        "items": rows,
    }
