"""Extracted submodule ``trace_lane_constants`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from synodx.policy.plan_review.plan_review_policy_primitives import (
    SEALED_STATES as _SEALED_PLAN_STATES,
)
from synodx.policy.trace.trace_timeline_contract import sanitize_scheduling_reason_code
from synodx.policy.trace.trace_unified_helpers import _seconds_to_ms, _text, _valid_ms


BUILTIN_TRACE_PLUGINS = (
    "builtin.dispatch_telemetry",
    "builtin.mobile_turns",
    "builtin.session_ledger",
    "builtin.plan_cross_review",
    "builtin.project_stages",
    "optional.trellis_spec",
)


_PLUGIN_SOURCE_KIND = {
    "builtin.dispatch_telemetry": "cli_dispatch",
    "builtin.mobile_turns": "mobile_turn",
    "builtin.session_ledger": "session_ledger",
    "builtin.plan_cross_review": "plan_review",
    "builtin.project_stages": "project_stage",
    "optional.trellis_spec": "trellis_spec",
}


_PLUGIN_SOURCE_KINDS = {
    plugin_id: (source_kind,)
    for plugin_id, source_kind in _PLUGIN_SOURCE_KIND.items()
}


_EXTRA_DIAG_KEYS = (
    "complete_scan", "scanned_dirs", "total_request_dirs",
    "conflicting_plan_ids", "version_conflicts", "receipt_mismatches",
    "unsafe_paths", "warnings", "flow_binding_conflicts",
)


_PLAN_STATE_PRIORITY = {
    "approved": 6, "r2_cross": 5, "r1_blind": 4, "frozen": 3, "draft": 2,
}


_PLAN_TS_FIELDS = (
    "frozen_at", "r1_started_at", "submitted_at", "finalized_at",
    "created_at", "updated_at",
)


_CAUSAL_FLOW_LIMIT = 200


_DISPATCH_TRACK_ORDER = (
    "cli_dispatch:exec", "cli_dispatch:review", "cli_dispatch:supervision",
    "cli_dispatch:advisory", "watched_exec",
)


_TRACK_DISPLAY_LABELS = {
    "cli_dispatch:exec": "开发实现",
    "cli_dispatch:review": "代码评审",
    "cli_dispatch:supervision": "独立监督",
    "cli_dispatch:advisory": "顾问席（0 票权）",
    "watched_exec": "受控本地执行",
    "plan_cross_review": "计划交叉评审",
    "mobile_turns": "移动/会话任务",
    "project_stages": "项目阶段",
    "trellis_spec": "规范与契约",
}


_SEMANTIC_BUDGET_TUPLE = (
    80, 64, 256 * 1024, 4 * 1024, 2 * 1024 * 1024,
)


_SEMANTIC_RECENT_TARGET_LIMIT = 100


_SLICE_ID_LABEL_RE = re.compile(
    r"(?i)(?:slice[ _-]?id|切片\s*ID)[`*\s|:：=\-\"']{0,16}"
    r"([A-Za-z0-9][A-Za-z0-9._-]{2,})")


_SLICE_ID_HEADING_RE = re.compile(
    r"^\s*#\s+.*?[:：]\s*`?([A-Za-z0-9][A-Za-z0-9._-]{3,})`?\s*$")


_SEMANTIC_CATALOG_CACHE: dict = {}


_SEMANTIC_CATALOG_CACHE_ORDER: list = []


_SEMANTIC_CATALOG_MAX_ENTRIES = 16


_INTEGRATION_SEMANTIC_TITLE = "跨包集成联调与全链路验收"


_PLUGIN_DIAG_KEY = {
    "builtin.dispatch_telemetry": "dispatch_telemetry",
    "builtin.mobile_turns": "mobile_turns",
    "builtin.session_ledger": "session_ledger",
    "builtin.plan_cross_review": "plan_cross_review",
    "builtin.project_stages": "project_stages",
    "optional.trellis_spec": "trellis_spec",
}


# Sealed plan states imported from plan_review_policy_primitives SSOT above.


_MOBILE_STATUS = {
    "completed": "ok", "queued": "not_started", "running": "running",
    "awaiting_approval": "awaiting_approval", "failed": "failed",
    "cancelled": "cancelled", "timed_out": "timed_out", "blocked": "blocked",
}


_STAGE_STATUS = {
    "done": "ok", "complete": "ok", "completed": "ok", "ok": "ok",
    "in_progress": "running", "running": "running", "active": "running",
    "blocked": "blocked", "failed": "failed", "error": "failed",
    "cancelled": "cancelled", "canceled": "cancelled",
    "pending": "not_started", "todo": "not_started",
    "not_started": "not_started", "planned": "not_started",
    "skipped": "not_applicable", "not_applicable": "not_applicable",
    "timed_out": "timed_out", "awaiting_approval": "awaiting_approval",
}


_PLAN_STATE_STATUS = {
    "draft": "not_started", "frozen": "not_started",
    "r1_blind": "running", "r2_cross": "running", "approved": "ok",
    "changes_requested": "failed", "superseded": "cancelled",
    "gc_archived": "cancelled",
}


_PLAN_VERDICT_STATUS = {
    "PASS": "ok", "CHANGES_REQUESTED": "failed", "HOLD": "awaiting_approval",
    "CLEAR": "ok", "CONCERNS": "ok",
}


_SESSION_STATUS_TOKENS = {
    "active": "running", "running": "running", "open": "running",
    "in_progress": "running", "working": "running",
    "pending": "not_started", "queued": "not_started",
    "not_started": "not_started",
    "paused": "paused", "resumable": "paused", "handoff_ready": "paused",
    "suspended": "paused", "deferred": "paused",
    "failed": "failed", "failure": "failed", "error": "failed",
    "errored": "failed",
    "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled", "aborted": "cancelled",
    "blocked": "blocked", "awaiting_approval": "awaiting_approval",
    "stale": "stale", "not_applicable": "not_applicable",
    "completed": "ok", "ok": "ok", "success": "ok", "done": "ok",
    "merged": "ok",
}


_SESSION_STATUS_FIELDS = ("status", "state", "lifecycle_state")


def _plugin_diag_key(plugin_id: str) -> str:
    return _PLUGIN_DIAG_KEY.get(plugin_id, plugin_id)


def _empty_diag() -> dict:
    return {"corrupt": 0, "unlinked": 0, "unreadable": 0}


def _plugin_diag(value: object) -> dict:
    out = _empty_diag()
    if isinstance(value, Mapping):
        for key in ("corrupt", "unlinked", "unreadable"):
            item = value.get(key)
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                out[key] = item
        for key in _EXTRA_DIAG_KEYS:
            if key in value:
                out[key] = copy.deepcopy(value.get(key))
    return out


def _track(track_id: str, label: str, plugin_id: str, kind: str = "source",
           display_label: str | None = None) -> dict:
    out = {
        "track_id": track_id,
        "label": label,
        "plugin_id": plugin_id,
        "kind": kind,
    }
    shown = display_label or _TRACK_DISPLAY_LABELS.get(track_id)
    if shown:
        out["display_label"] = shown
    return out


def _marker(marker_id: str, label: str, ts_ms: int | float, severity: str = "info",
            source_kind: str | None = None) -> dict:
    out = {
        "marker_id": marker_id,
        "label": label,
        "ts_ms": ts_ms,
        "severity": severity,
    }
    if source_kind:
        out["source_kind"] = source_kind
    return out


def _flow(flow_id: str, relation: str, from_id: str, to_id: str,
          evidence_version: str) -> dict:
    return {
        "flow_id": flow_id,
        "relation_type": relation,
        "from_endpoint_id": from_id,
        "to_endpoint_id": to_id,
        "evidence_version": evidence_version,
    }


def _dispatch_status(record: Mapping) -> str:
    if bool(record.get("timed_out")):
        return "timed_out"
    semantic = (_text(record.get("semantic_state")) or "").lower()
    if semantic in ("cancelled", "canceled"):
        return "cancelled"
    if semantic == "blocked":
        return "blocked"
    ok = record.get("ok")
    if ok is True:
        return "ok"
    if ok is False:
        return "failed"
    return "unknown"


def _dispatch_identity(record: Mapping, index: int) -> tuple[str, int]:
    dispatch_id = _text(record.get("dispatch_id")) or f"line-{index + 1}"
    attempt = record.get("attempt_index")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        attempt = index + 1
    return dispatch_id, attempt


def _record_ts_ms(record: Mapping) -> int | float:
    if "ts_ms" in record:
        return _valid_ms(record.get("ts_ms"))
    return _seconds_to_ms(record.get("ts"))


def _dispatch_scheduling(record: Mapping, pool: str | None,
                         attempt: int) -> dict:
    if isinstance(record.get("scheduling_decision"), Mapping):
        out = dict(record.get("scheduling_decision"))
        out["reason_code"] = sanitize_scheduling_reason_code(
            out.get("reason_code"))
        return out
    return {
        "reason_code": sanitize_scheduling_reason_code(
            _text(record.get("error_code"))
            or _text(record.get("semantic_state"))
        ),
        "pool": pool,
        "escalation_level": attempt if bool(record.get("escalated")) else None,
    }


def _binding_metadata(record: Mapping) -> dict:
    out = {}
    for key in ("slice_id", "wp_id", "plan_id", "plan_anchor_digest"):
        text = _text(record.get(key))
        if text is not None:
            out[key] = text
    return out


_REVIEW_ROLE_RE = re.compile(r"^REVIEW(?:[-_\d]|$)")


_SUP_ROLE_RE = re.compile(r"^SUP(?:ERVISOR|ERVISION)?(?:[-_\d]|$)")


_ADVISORY_ROLE_RE = re.compile(r"^ADVISORY(?:[-_\d]|$)")


def _is_advisory_role(role: object) -> bool:
    return bool(_ADVISORY_ROLE_RE.match(str(role or "").strip().upper()))


def _apply_advisory_span_fields(span: dict, role: object = None, *,
                                force: bool = False) -> dict:
    if force or _is_advisory_role(role):
        span["advisory_only"] = True
        span["voting_weight"] = 0
    return span


def _dispatch_track(role: str | None) -> tuple[str, str, str]:
    upper = (role or "").strip().upper()
    if _ADVISORY_ROLE_RE.match(upper):
        return "cli_dispatch:advisory", "CLI Advisory", "顾问席（0 票权）"
    if _REVIEW_ROLE_RE.match(upper):
        return "cli_dispatch:review", "CLI Review", "代码评审"
    if _SUP_ROLE_RE.match(upper):
        return "cli_dispatch:supervision", "CLI Supervision", "独立监督"
    return "cli_dispatch:exec", "CLI Execution", "开发实现"


def _semantic_role_label(role: object) -> str:
    upper = str(role or "").strip().upper()
    if _ADVISORY_ROLE_RE.match(upper):
        return "顾问席（0 票权）"
    if upper.startswith("EXEC"):
        return "开发实现"
    if _REVIEW_ROLE_RE.match(upper):
        return "代码评审"
    if _SUP_ROLE_RE.match(upper):
        return "独立监督"
    if upper.startswith("WATCHED"):
        return "受控本地执行"
    return "任务派发"


def _merge_missing(base: dict, extra: Mapping) -> dict:
    for key, value in extra.items():
        if value and not base.get(key):
            base[key] = value
    return base


def _semantic_title_from_info(info: Mapping, wp_id: str | None) -> str | None:
    wp_titles = info.get("wp_titles") or {}
    if wp_id is not None:
        return wp_titles.get(wp_id)
    values = set(wp_titles.values())
    return next(iter(values)) if len(values) == 1 else None


def _semantic_titles_from_sha(catalog: Mapping, plan_id: str, digest: str,
                              wp_id: str | None, *,
                              require_ledger_plan: bool = True) -> dict:
    info = (catalog.get("plan_sha_index") or {}).get(digest)
    if not isinstance(info, Mapping):
        return {}
    files = info.get("files")
    if isinstance(files, (set, list, tuple)) and len(files) != 1:
        return {}
    if plan_id and require_ledger_plan and "plan_ids" in info:
        if plan_id not in (info.get("plan_ids") or set()):
            return {}
    out = {}
    if info.get("slice_title"):
        out["slice_title"] = info["slice_title"]
    wp_title = _semantic_title_from_info(info, wp_id)
    if wp_title:
        out["wp_title"] = wp_title
    return out
