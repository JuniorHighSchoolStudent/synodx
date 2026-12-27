"""Layer 2: pure unified trace semantic, status, relation and scheduling-evidence helpers."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from synodx.policy.trace.trace_timeline_contract import TRACE_SOURCE_KINDS, sanitize_scheduling_reason_code

SCHEDULING_EVIDENCE_SCHEMA = "scheduling-evidence/1"
SCHEDULING_EVIDENCE_MAX_BYTES = 2048

_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s]+")
_POSIX_PATH_RE = re.compile(r"/(?:Users|home|var|etc|tmp|opt|mnt)/[^\s]+")
_SK_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]+")
_URL_SECRET_RE = re.compile(r"(?i)(token|api_key|key|secret|password)=[^&\s]+")
_INTERNAL_ID_RE = re.compile(r"^(exec|audit|span-v|plan-v|plan-rec-v|flow|marker|wp|dispatch|group)[-_:]", re.IGNORECASE)
_LOWER_SOURCE_KINDS = frozenset(k.lower() for k in TRACE_SOURCE_KINDS)

_STATUS_BADGE_MAP: dict[str, tuple[str, str]] = {
    "ok": ("通过", "success"), "succeeded": ("已完成", "success"), "running": ("执行中", "info"), "queued": ("排队中", "neutral"), "paused": ("已暂停", "warning"),
    "awaiting_approval": ("待审批", "warning"), "failed": ("失败", "danger"), "timed_out": ("超时", "danger"), "cancelled": ("已取消", "neutral"), "blocked": ("已阻断", "danger"),
    "stale": ("已过期", "warning"), "not_started": ("未开始", "neutral"), "not_applicable": ("不适用", "neutral"), "skipped_by_policy": ("策略跳过", "neutral"),
}
_RELATION_LABELS: dict[str, str] = {
    "triggers": "触发下游", "supersedes": "替代旧版", "depends_on": "前置依赖", "produces": "产出交付", "reviews": "评审核查", "handoff": "任务交接", "blocks": "阻断推进"}
_FALLBACK_TITLES: dict[str, str] = {
    "reviewer": "代码评审 · 任务核查", "review": "代码评审 · 任务核查", "supervisor": "独立监督 · 过程核验", "sup": "独立监督 · 过程核验", "advisory": "顾问席 · 辅助核查",
    "advisor": "顾问席 · 辅助核查", "executor": "开发实现 · 任务执行", "exec": "开发实现 · 任务执行", "author": "开发实现 · 任务执行", "watched_exec": "受控命令 · 执行",
    "plan_review": "计划交叉评审", "mobile_turn": "移动会话 · 任务交互", "session_ledger": "会话账本 · 记录", "project_stage": "项目阶段 · 推进", "trellis_spec": "规范契约 · 同步"}
_TITLE_PRIORITY = ("display_title", "wp_title", "task_title", "title", "slice_title", "task_summary", "label")

_TEMPLATE_TITLE_PREFIX_RE = re.compile(
    r"^冻结实施(?:计划|方案)\s*(?:[（(][^）)]{1,40}[）)]|\s*v\d+(?:\.\d+)*)?[:：]\s*")


def _clean_semantic_text(text: object) -> str:
    """Strip local paths, tokens, and secrets from text and normalize whitespace."""
    if not isinstance(text, str):
        return ""
    cleaned = _WIN_PATH_RE.sub("", text)
    for pattern in (_POSIX_PATH_RE, _SK_SECRET_RE, _BEARER_RE, _URL_SECRET_RE):
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"<br\s*/?>", " ", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _truncate_text(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    return text[:1] if max_len == 1 else f"{text[: max_len - 1].rstrip()}…"


def _clean_optional_str(value: object) -> str | None:
    cleaned = _clean_semantic_text(value)
    return cleaned or None


def _is_rejected_title(candidate: str, record: Mapping[str, Any]) -> bool:
    low = candidate.lower()
    if low == "unknown" or low in _LOWER_SOURCE_KINDS or _INTERNAL_ID_RE.match(candidate):
        return True
    if ":" in candidate and candidate.split(":", 1)[0].strip().lower() in _LOWER_SOURCE_KINDS:
        return True
    return any(isinstance(record.get(k), str) and record[k].strip().lower() == low
               for k in ("span_id", "source_record_id", "dispatch_id", "track_id", "lane_id"))


def _fallback_semantic_title(record: Mapping[str, Any], *, viewer: bool = False) -> str:
    role_label = _clean_semantic_text(record.get("role_label"))
    if role_label and not _is_rejected_title(role_label, record):
        return f"{role_label} · 任务执行"
    role = str(record.get("role") or "").strip().lower()
    kind = str(record.get("source_kind") or "").strip().lower()
    if not viewer and kind == "project_stage":
        stage_name = _clean_semantic_text(record.get("label") or record.get("stage_id"))
        if stage_name and stage_name.lower() not in ("unknown", "project_stage") \
                and not _INTERNAL_ID_RE.match(stage_name):
            return f"项目阶段 · {stage_name}"
    return _FALLBACK_TITLES.get(role) or _FALLBACK_TITLES.get(kind, "协作任务 · 执行")


def _first_semantic_title(record: Mapping[str, Any]) -> str | None:
    """Return the first non-rejected explicit semantic title, or None on fallback."""
    for field in _TITLE_PRIORITY:
        raw = record.get(field)
        if not isinstance(raw, str):
            continue
        candidate = raw
        if field == "task_summary":
            first_line = candidate.splitlines()[0] if candidate.splitlines() else candidate
            candidate = re.split(r"[。！？.!?]", first_line, maxsplit=1)[0]
        cleaned = _clean_semantic_text(candidate)
        if cleaned and not _is_rejected_title(cleaned, record):
            return cleaned
    return None


def _strip_template_title_prefix(text: str) -> str:
    cleaned = text
    while True:
        match = _TEMPLATE_TITLE_PREFIX_RE.match(cleaned)
        if match is None:
            break
        remainder = cleaned[match.end():].strip()
        if not remainder:
            break
        cleaned = remainder
    return cleaned.strip()


def resolve_semantic_title(record: Mapping[str, Any], *, max_len: int = 72, viewer: bool = False) -> str:
    """Resolve a human-readable semantic title, rejecting internal codes."""
    if not isinstance(record, Mapping):
        return _truncate_text("协作任务 · 执行", max_len)
    explicit = _first_semantic_title(record)
    if explicit is not None:
        cleaned = _strip_template_title_prefix(explicit) or explicit
        cleaned = re.split(r"\s*[：:]\s*1\.\s+", cleaned, maxsplit=1)[0].strip() or cleaned
        return _truncate_text(cleaned, max_len)
    return _truncate_text(_fallback_semantic_title(record, viewer=viewer), max_len)


def _owner_lane_label(track: Mapping[str, Any], controlled: object) -> str:
    """Prefer a clean semantic title, else the controlled role label over raw track ids."""
    display_label = _clean_semantic_text(track.get("display_label"))
    if display_label and not _is_rejected_title(display_label, track):
        return _truncate_text(display_label, 72)
    raw_label = _clean_semantic_text(track.get("label"))
    label_rejected = bool(raw_label) and _is_rejected_title(raw_label, track)
    if (_first_semantic_title(track) is None or label_rejected) \
            and isinstance(controlled, str) and controlled:
        return controlled
    return resolve_semantic_title(track)


def _status_badge(status: object) -> dict[str, str]:
    code = str(status).strip().lower() if isinstance(status, str) and status.strip() else "unknown"
    label, tone = _STATUS_BADGE_MAP.get(code, ("状态未知", "neutral"))
    return {"code": code, "label": label, "tone": tone}


def _json_size_bytes(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _compact_rejected_summary(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [
        {"reason_code": reason, "count": item["count"]}
        for item in raw if isinstance(item, Mapping)
        for reason in [sanitize_scheduling_reason_code(item.get("reason_code"))]
        if reason is not None and isinstance(item.get("count"), int)
        and not isinstance(item.get("count"), bool) and item["count"] >= 0
    ]


def _shrink_scheduling_evidence(payload: dict[str, Any]) -> dict[str, Any]:
    if _json_size_bytes(payload) <= SCHEDULING_EVIDENCE_MAX_BYTES:
        return payload
    payload["truncated"] = True
    rejected = list(payload.get("rejected_summary") or [])
    while rejected and _json_size_bytes(payload) > SCHEDULING_EVIDENCE_MAX_BYTES:
        rejected.pop()
    payload["rejected_summary"] = rejected
    if _json_size_bytes(payload) > SCHEDULING_EVIDENCE_MAX_BYTES:
        payload["policy_basis"] = {}
        payload["full_diagnostics_ref"] = None
    for key in ("decision_id", "role_slot", "reason_code"):
        if _json_size_bytes(payload) <= SCHEDULING_EVIDENCE_MAX_BYTES:
            break
        val = payload.get(key)
        if isinstance(val, str) and len(val) > 32:
            payload[key] = _truncate_text(val, 32)
    return payload


def project_scheduling_evidence(
    explicit_decision: Mapping[str, Any] | None,
    *,
    span: Mapping[str, Any] | None = None,
    decision_id: str | None = None,
    full_diagnostics_ref: Mapping[str, Any] | None = None,
    viewer: bool = False,
) -> dict[str, Any] | None:
    """Project verified scheduling evidence into compact scheduling-evidence/1."""
    source = explicit_decision if isinstance(explicit_decision, Mapping) and explicit_decision else None
    if source is None and isinstance(span, Mapping):
        existing = span.get("scheduling_evidence")
        source = existing if isinstance(existing, Mapping) and existing.get("schema") == SCHEDULING_EVIDENCE_SCHEMA else None
    if source is None:
        return None
    selected = source.get("selected") if isinstance(source.get("selected"), Mapping) else {}
    fam = source.get("family_isolation_basis") if isinstance(source.get("family_isolation_basis"), Mapping) else {}
    disjoint = fam.get("disjoint_proven", source.get("disjoint_proven"))
    disjoint_val = disjoint if isinstance(disjoint, bool) else None
    reason_code = sanitize_scheduling_reason_code(source.get("reason_code"))
    tier = _clean_optional_str(selected.get("tier") or source.get("tier"))
    if viewer:
        return {"schema": SCHEDULING_EVIDENCE_SCHEMA, "tier": tier, "reason_code": reason_code, "disjoint_proven": disjoint_val}
    diag_ref = full_diagnostics_ref if isinstance(full_diagnostics_ref, Mapping) else source.get("full_diagnostics_ref")
    policy_raw = source.get("policy_basis")
    payload: dict[str, Any] = {
        "schema": SCHEDULING_EVIDENCE_SCHEMA, "decision_id": _clean_optional_str(decision_id or source.get("decision_id")),
        "role_slot": _clean_optional_str(source.get("role_slot")),
        "selected": {
            "pool_id": _clean_optional_str(selected.get("pool_id") or source.get("pool_id") or source.get("pool")), "tier": tier,
            "origin_family": _clean_optional_str(selected.get("origin_family") or source.get("origin_family"))},
        "policy_basis": dict(policy_raw) if isinstance(policy_raw, Mapping) else {}, "family_isolation_basis": {"disjoint_proven": disjoint_val},
        "reason_code": reason_code, "rejected_summary": _compact_rejected_summary(source.get("rejected_summary")),
        "full_diagnostics_ref": dict(diag_ref) if isinstance(diag_ref, Mapping) else None, "truncated": False}
    return _shrink_scheduling_evidence(payload)


def _sequence_items(value: object) -> list[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return list(value)
    return []


def _is_valid_ts(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _dag_parts(payload: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    dag = payload.get("dag") if isinstance(payload.get("dag"), Mapping) else {}
    raw_nodes = dag.get("nodes") if isinstance(dag.get("nodes"), Sequence) and not isinstance(dag.get("nodes"), (str, bytes)) else payload.get("nodes")
    raw_edges = dag.get("edges") if isinstance(dag.get("edges"), Sequence) and not isinstance(dag.get("edges"), (str, bytes)) else payload.get("edges")
    nodes = [n for n in _sequence_items(raw_nodes) if isinstance(n, Mapping)]
    edges = [e for e in _sequence_items(raw_edges) if isinstance(e, Mapping)]
    return nodes, edges


def _resolve_dag_endpoint(node_id: str | None, node_raw_spans: Mapping[str, list[str]],
                          page_spans_by_id: Mapping[str, Mapping[str, Any]], known_raw_ids: set[str]) -> tuple[str | None, bool]:
    raw_list = node_raw_spans.get(node_id, []) if node_id else []
    touches_page = any(sid in known_raw_ids for sid in raw_list)
    if len(raw_list) != 1:
        return None, touches_page
    sid = raw_list[0]
    if sid in page_spans_by_id:
        return (sid, True) if _is_valid_ts(page_spans_by_id[sid].get("ts_ms")) else (None, True)
    return sid, False


def _unsatisfied_depends_on_flows(payload: Mapping[str, Any], raw_spans: Sequence[Mapping[str, Any]],
                                  known_raw_ids: set[str]) -> list[dict[str, Any]]:
    """Extract pending/unknown depends_on edges with raw endpoints and page routing."""
    nodes, edges = _dag_parts(payload)
    if not nodes or not edges:
        return []
    node_raw_spans: dict[str, list[str]] = {}
    for node in nodes:
        node_id = _text(node.get("node_id"))
        if node_id is not None:
            node_raw_spans[node_id] = [sid for sid in _sequence_items(node.get("span_ids")) if isinstance(sid, str) and sid.strip()]
    page_spans_by_id = {str(s["span_id"]): s for s in raw_spans if s.get("span_id")}
    out: list[dict[str, Any]] = []
    for edge in edges:
        if edge.get("relation_type") != "depends_on" or edge.get("state") not in ("pending", "unknown"):
            continue
        from_node = _text(edge.get("from_endpoint_id") or edge.get("source") or edge.get("from"))
        to_node = _text(edge.get("to_endpoint_id") or edge.get("target") or edge.get("to"))
        src_span, src_on_page = _resolve_dag_endpoint(from_node, node_raw_spans, page_spans_by_id, known_raw_ids)
        dst_span, dst_on_page = _resolve_dag_endpoint(to_node, node_raw_spans, page_spans_by_id, known_raw_ids)
        if not src_on_page and not dst_on_page:
            continue
        src_ok = src_span in known_raw_ids and _is_valid_ts(page_spans_by_id.get(src_span, {}).get("ts_ms"))
        dst_ok = dst_span in known_raw_ids and _is_valid_ts(page_spans_by_id.get(dst_span, {}).get("ts_ms"))
        out.append({
            "flow_id": edge.get("flow_id"), "from_endpoint_id": src_span,
            "to_endpoint_id": dst_span, "relation_type": "depends_on",
            "state": edge.get("state"), "in_page": bool(src_ok and dst_ok)})
    return out


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _number(value: object) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _seconds_to_ms(value: object) -> int | float:
    if _number(value) and float(value) >= 0:
        return float(value) * 1000
    return 0


def _valid_ms(value: object) -> int | float:
    if _number(value) and float(value) >= 0:
        return value
    return 0


def _optional_valid_ms(value: object) -> int | float | None:
    if value is None:
        return None
    if _number(value) and float(value) >= 0:
        return value
    return None


def _duration_value(value: object) -> int | float | None:
    if value is None:
        return None
    if _number(value) and float(value) >= 0:
        return value
    return None


def _trace_wp_exports(manifest, wp_key):
    wps = manifest.get("work_packages") if isinstance(manifest, Mapping) else None
    cfg = wps.get(wp_key) if isinstance(wps, Mapping) else None
    exports = cfg.get("exports_contracts") if isinstance(cfg, Mapping) else None
    if not isinstance(exports, list) or not exports:
        return None
    keys = set()
    for item in exports:
        if not isinstance(item, Mapping):
            continue
        cid = _text(item.get("contract_id"))
        if cid:
            keys.add((cid, _text(item.get("contract_version"))))
    return keys or None


def _trace_consumes_producers(items, manifest):
    producers = set()
    if not isinstance(items, list):
        return producers
    for item in items:
        if not isinstance(item, Mapping):
            continue
        producer = _text(item.get("producer_wp"))
        if not producer:
            continue
        cid = _text(item.get("contract_id"))
        ver = _text(item.get("contract_version"))
        exports = _trace_wp_exports(manifest, producer)
        if exports and cid and not any(
                key[0] == cid and (ver is None or key[1] == ver) for key in exports):
            continue
        producers.add(producer)
    return producers


def _trace_manifest_producer_wps(manifest):
    if not isinstance(manifest, Mapping):
        return set()
    producers = set()
    wps = manifest.get("work_packages")
    integration = wps.get("__integration__") if isinstance(wps, Mapping) else None
    if isinstance(integration, Mapping):
        producers |= _trace_consumes_producers(
            integration.get("consumes_contracts"), manifest)
    for key in ("consumes_contracts", "integration_consumes_contracts"):
        producers |= _trace_consumes_producers(manifest.get(key), manifest)
    return producers


def _trace_span_finished_ms(span: Mapping) -> int | float | None:
    finished = _optional_valid_ms(span.get("finished_ts_ms"))
    if finished is not None:
        return finished
    started = _optional_valid_ms(span.get("ts_ms"))
    duration = _duration_value(span.get("duration_ms"))
    if started is not None and duration is not None:
        return float(started) + float(duration)
    return None


def _trace_plan_seconds_ms(value):
    if _number(value) and float(value) >= 0:
        return int(round(float(value) * 1000))
    return None
