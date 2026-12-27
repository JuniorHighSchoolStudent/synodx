"""Layer 5: 派发诊断分流与五维 ``scheduling-evidence/1`` 紧凑投影。

仅依赖标准库与 L1–L5 模块；绝不导入 L6 / ``OUTER_INTERFACE_MODULES``。
诊断原文经 ``coordination_exit_orchestrator.offload_scheduling_diagnostics`` 原子落盘，
回执内仅保留治理等价字段、紧凑摘要与 ``<= 2048B`` 的可审计证据。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from synodx.telemetry.gc import coordination_exit_orchestrator
from synodx.orchestration.dispatch import dispatch_prompt
from synodx.runtime import paths
from synodx.policy.trace.trace_timeline_contract import sanitize_scheduling_reason_code

SCHEDULING_EVIDENCE_SCHEMA = "scheduling-evidence/1"
SCHEDULING_EVIDENCE_MAX_BYTES = 2048


class SchedulingEvidenceBudgetError(ValueError):
    """核心调度证据不可压缩至预算内，必须沿真实 CLI 接线 fail-closed 传播。"""

# (容器路径, 键名)：纯诊断膨胀块的精确清单；容器路径为空表示顶层。
_INFLATION_BLOCKS = (
    ("", "selection_diagnostics"),
    ("", "retests"),
    ("", "skipped"),
    ("", "uncovered_enabled_pools"),
    ("scheduling_decision", "uncovered_enabled_pools"),
    ("scheduling_decision", "skipped_preferred_models"),
    ("gate_summary", "deselected"),
    ("package_routing", "candidates"),
    ("allocation", "selection_diagnostics"),
    ("allocation", "package_routing"),
)
_CAPABILITY_TRIM_ORDER = ("fingerprint_match", "ttl_remaining_sec", "verified_at", "evidence_tier")
_POLICY_TRIM_ORDER = ("min_tier_required", "pool_weight", "pool_gate_allowed", "cost_balance_mode")
_REASON_KEYS = ("reason_code", "reason", "deselection_reason", "reasons")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_str(source: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = source.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _iso_utc(epoch: Any) -> str | None:
    value = _number(epoch)
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()]


def _seat_for_role(payload: Mapping[str, Any], role_slot: str | None) -> Mapping[str, Any]:
    exec_seats = _mapping(payload.get("seats")).get("execution")
    if isinstance(exec_seats, list):
        for seat in exec_seats:
            if isinstance(seat, Mapping) and role_slot and seat.get("role") == role_slot:
                return seat
        for seat in exec_seats:
            if isinstance(seat, Mapping):
                return seat
    assignments = _mapping(payload.get("allocation")).get("exec_assignments")
    if role_slot and isinstance(assignments, Mapping) and isinstance(assignments.get(role_slot), Mapping):
        return assignments[role_slot]
    return _mapping(_mapping(payload.get("execution")).get("executed_seat"))


def _extract_selected(payload: Mapping[str, Any], role_slot: str | None) -> dict[str, Any]:
    seat = _seat_for_role(payload, role_slot)
    fallback = _mapping(payload.get("selected"))
    return {
        "pool_id": _first_str(seat, "backend_pool_id", "pool", "runtime_id", "pool_id")
        or _first_str(fallback, "pool_id"),
        "tier": _first_str(seat, "tier", "capability_tier") or _first_str(fallback, "tier"),
        "origin_family": _first_str(seat, "origin_family", "family", "declared_family")
        or _first_str(fallback, "origin_family"),
    }


def _extract_basis(payload: Mapping[str, Any], selected: Mapping[str, Any]) -> dict[str, Any]:
    """提取能力/策略/异族隔离/排序四维基础；未知值一律 None 或 False。"""
    renewal = _mapping(payload.get("evidence_renewal"))
    cap = _mapping(payload.get("capability_basis"))
    sd = _mapping(payload.get("scheduling_decision"))
    pol = _mapping(payload.get("policy_basis"))
    fam = _mapping(payload.get("family_isolation_basis"))
    rank = _mapping(payload.get("ranking_factors"))
    recorded, expires = _number(renewal.get("recorded_at")), _number(renewal.get("expires_at"))
    ttl = _number(renewal.get("ttl_seconds"))
    if ttl is None and recorded is not None and expires is not None:
        ttl = max(0, expires - recorded)
    fp_a = _first_str(renewal, "executor_fingerprint")
    fp_b = _first_str(sd, "executor_fingerprint") or _first_str(
        _mapping(payload.get("execution")), "executor_fingerprint")
    match = (fp_a == fp_b) if (fp_a and fp_b) else cap.get("fingerprint_match")
    disabled = _mapping(payload.get("gate_summary")).get("disabled_pools")
    pool_id = selected.get("pool_id")
    gate_allowed = pol.get("pool_gate_allowed")
    if not isinstance(gate_allowed, bool):
        gate_allowed = (isinstance(disabled, list) and isinstance(pool_id, str)
                        and bool(pool_id) and pool_id not in disabled)
    authors = _str_list(payload.get("author_families")) or _str_list(fam.get("author_families"))
    audit_seats = _mapping(payload.get("seats")).get("audit")
    others = _str_list(fam.get("other_audit_families"))
    if not others and isinstance(audit_seats, list):
        others = list(dict.fromkeys(
            _first_str(_mapping(seat), "origin_family", "family") or ""
            for seat in audit_seats if isinstance(seat, Mapping)))
        others = [family for family in others if family]
    disjoint = bool(authors and others and set(authors).isdisjoint(others))
    if fam.get("disjoint_proven") is False:
        disjoint = False
    cooldown = rank.get("cooldown_active")
    return {
        "capability_basis": {
            "evidence_tier": _first_str(renewal, "evidence_tier") or _first_str(cap, "evidence_tier"),
            "verified_at": _iso_utc(renewal.get("recorded_at")) or _first_str(cap, "verified_at"),
            "ttl_remaining_sec": ttl if ttl is not None else _number(cap.get("ttl_remaining_sec")),
            "fingerprint_match": match if isinstance(match, bool) else False,
        },
        "policy_basis": {
            "effective_policy_digest": _first_str(pol, "effective_policy_digest")
            or _first_str(sd, "effective_policy_digest", "cost_quota_policy_digest", "policy_digest")
            or _first_str(payload, "effective_policy_digest"),
            "cost_balance_mode": _first_str(pol, "cost_balance_mode")
            or _first_str(_mapping(payload.get("selection_diagnostics")), "cost_balance_mode"),
            "pool_gate_allowed": gate_allowed,
            "pool_weight": _number(pol.get("pool_weight")),
            "min_tier_required": _first_str(pol, "min_tier_required") or _first_str(sd, "min_tier_required"),
        },
        "family_isolation_basis": {
            "author_families": authors or None,
            "other_audit_families": others or None,
            "disjoint_proven": disjoint,
        },
        "ranking_factors": {
            "cost_score": _number(rank.get("cost_score")),
            "quality_prior_score": _number(rank.get("quality_prior_score")),
            "recent_first_pass_rate": _number(rank.get("recent_first_pass_rate")),
            "cooldown_active": cooldown if isinstance(cooldown, bool) else False,
            "aimd_available_slots": _number(rank.get("aimd_available_slots")),
        },
    }


def _accumulate_reasons(entries: Any, counts: dict[str, int]) -> None:
    if not isinstance(entries, (list, tuple)):
        return
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        for key in _REASON_KEYS:
            raw = entry.get(key)
            candidates = raw if key == "reasons" and isinstance(raw, (list, tuple)) else (raw,)
            for item in candidates:
                code = sanitize_scheduling_reason_code(item)
                if isinstance(code, str) and code:
                    counts[code] = counts.get(code, 0) + 1


def _extract_rejected_summary(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    skipped = _mapping(payload.get("skipped"))
    sd = _mapping(payload.get("scheduling_decision"))
    diag = _mapping(payload.get("selection_diagnostics"))
    for key in ("probe_or_evidence", "quota_or_cost", "cooldown"):
        _accumulate_reasons(skipped.get(key), counts)
    _accumulate_reasons(_mapping(payload.get("gate_summary")).get("deselected"), counts)
    _accumulate_reasons(sd.get("uncovered_enabled_pools"), counts)
    _accumulate_reasons(sd.get("skipped_preferred_models"), counts)
    _accumulate_reasons(diag.get("skipped"), counts)
    _accumulate_reasons(payload.get("rejected_summary"), counts)
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:8]
    return [{"reason_code": code, "count": count} for code, count in ordered]


def _trim_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    def size() -> int:
        return len(dispatch_prompt.dump_json_bytes(evidence))

    if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
        return evidence
    evidence["truncated"] = True
    rejected = evidence.get("rejected_summary")
    if isinstance(rejected, list) and len(rejected) > 4:
        evidence["rejected_summary"] = rejected[:4]
        if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
            return evidence
    if evidence.get("rejected_summary"):
        evidence["rejected_summary"] = []
        if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
            return evidence
    if evidence.get("ranking_factors") is not None:
        evidence["ranking_factors"] = None
        if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
            return evidence
    cap = evidence.get("capability_basis")
    if isinstance(cap, dict):
        for key in _CAPABILITY_TRIM_ORDER:
            if key in cap:
                del cap[key]
                if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
                    return evidence
    fam = evidence.get("family_isolation_basis")
    if isinstance(fam, dict):
        for key in ("author_families", "other_audit_families"):
            if key in fam:
                del fam[key]
                if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
                    return evidence
    pol = evidence.get("policy_basis")
    if isinstance(pol, dict):
        for key in _POLICY_TRIM_ORDER:
            if key in pol:
                del pol[key]
                if size() <= SCHEDULING_EVIDENCE_MAX_BYTES:
                    return evidence
    if size() > SCHEDULING_EVIDENCE_MAX_BYTES:
        raise SchedulingEvidenceBudgetError("scheduling_evidence_core_exceeds_budget")
    return evidence


def build_scheduling_evidence_v1(
    receipt_payload: Mapping[str, Any],
    *,
    decision_id: str,
    role_slot: str | None,
    full_diagnostics_ref: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从派发回执提取 ``<= 2048B`` 五维调度依据；未知信息保持 None/False。"""
    if not isinstance(receipt_payload, Mapping):
        raise ValueError("invalid_receipt_payload")
    coordination_exit_orchestrator._validate_decision_id(decision_id)
    selected = _extract_selected(receipt_payload, role_slot)
    basis = _extract_basis(payload=receipt_payload, selected=selected)
    evidence: dict[str, Any] = {
        "schema": SCHEDULING_EVIDENCE_SCHEMA,
        "decision_id": decision_id,
        "role_slot": role_slot,
        "reason_code": sanitize_scheduling_reason_code(
            _first_str(receipt_payload, "reason_code")
            or _first_str(_mapping(receipt_payload.get("scheduling_decision")), "why")),
        "selected": selected,
        "full_diagnostics_ref": dict(full_diagnostics_ref) if isinstance(full_diagnostics_ref, Mapping) else None,
        "rejected_summary": _extract_rejected_summary(receipt_payload),
        "truncated": False,
    }
    evidence.update(basis)
    return _trim_evidence(evidence)


def _inflation_blocks(payload: Mapping[str, Any]) -> list[tuple[dict[str, Any], str]]:
    found = []
    for container_key, key in _INFLATION_BLOCKS:
        container = payload if not container_key else _mapping(payload.get(container_key))
        if key in container:
            found.append((container, key))
    return found


def _inflation_bytes(payload: Mapping[str, Any]) -> int:
    return sum(len(dispatch_prompt.dump_json_bytes(container[key]))
               for container, key in _inflation_blocks(payload))


def _collapse_diagnostics(result: dict[str, Any]) -> None:
    """将纯诊断膨胀块收敛为类型兼容摘要，仅触及诊断键。"""
    for key, summary_key in (("retests", "retests_summary"),
                             ("uncovered_enabled_pools", "uncovered_enabled_pools_summary")):
        value = result.get(key)
        if isinstance(value, list):
            result[key] = []
            result[summary_key] = len(value)
    if "skipped" in result:
        result["skipped"] = {} if isinstance(result["skipped"], Mapping) else []
    if "selection_diagnostics" in result:
        result["selection_diagnostics"] = {}
    sd = _mapping(result.get("scheduling_decision"))
    for key in ("uncovered_enabled_pools", "skipped_preferred_models"):
        if isinstance(sd.get(key), list):
            sd[key] = []
    for key, count_key, container_key in (
            ("deselected", "deselected_count", "gate_summary"),
            ("candidates", "candidates_count", "package_routing")):
        container = _mapping(result.get(container_key))
        if isinstance(container.get(key), list):
            container[count_key] = len(container[key])
            container[key] = []
    alloc = _mapping(result.get("allocation"))
    for key in ("selection_diagnostics", "package_routing"):
        alloc.pop(key, None)


def _governance_context(payload: Mapping[str, Any]) -> tuple[bool, str | None]:
    anchor = isinstance(payload.get("scheduling_decision"), Mapping)
    seats = _mapping(payload.get("seats"))
    exec_seats = seats.get("execution")
    role = (_first_str(exec_seats[0], "role")
            if isinstance(exec_seats, list) and exec_seats and isinstance(exec_seats[0], Mapping) else None)
    for group in ("execution", "audit", "advisory"):
        entries = seats.get(group)
        if isinstance(entries, list) and any(isinstance(entry, Mapping) for entry in entries):
            anchor = True
    return anchor, _first_str(_mapping(payload.get("execution")), "ran_seat_role") or role


def compact_dispatch_receipt_diagnostics(
    receipt_payload: Mapping[str, Any],
    *,
    runtime_root: Path,
    decision_id: str,
    inline_threshold_bytes: int = 16384,
) -> dict[str, Any]:
    """治理等价的派发回执诊断分流；写盘失败时 fail-closed 保留原回执。"""
    if not isinstance(receipt_payload, Mapping):
        raise ValueError("invalid_receipt_payload")
    coordination_exit_orchestrator._validate_decision_id(decision_id)
    paths.reject_reparse_chain(Path(runtime_root).absolute())
    result = copy.deepcopy(dict(receipt_payload))
    evidence_source = copy.deepcopy(result)
    diagnostics_ref: dict[str, Any] | None = None
    if _inflation_bytes(result) > inline_threshold_bytes:
        try:
            diagnostics_ref = coordination_exit_orchestrator.offload_scheduling_diagnostics(
                result, runtime_root=Path(runtime_root), decision_id=decision_id)
        except OSError as exc:
            result["diagnostics_offload_error"] = f"diagnostics_offload_failed:{type(exc).__name__}"
        else:
            result["diagnostics_ref"] = diagnostics_ref
            _collapse_diagnostics(result)
    anchor, role_slot = _governance_context(evidence_source)
    if anchor:
        result["scheduling_evidence"] = build_scheduling_evidence_v1(
            evidence_source, decision_id=decision_id, role_slot=role_slot,
            full_diagnostics_ref=diagnostics_ref)
    return result
