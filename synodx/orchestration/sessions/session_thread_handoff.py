"""Layer 4: 同会话原生续接与跨执行器有界摘要（S3 阶段 1）。

同池/同模型/同 revision、原生能力已证且上下文指纹一致才绑定原生会话指针，否则只携带 ≤4096 字节摘要；
提权、未知权限、非布尔开关与未证能力一律 fail-closed。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from synodx.policy.config.skill_binding_policy import PERMISSION_RANK, SkillBindingPolicyError, is_sha256_digest, normalize_permission_set as normalize_policy_permission
from synodx.storage.ledgers.store_locked_json import canonical_digest as compute_canonical_digest

HANDOFF_PLAN_SCHEMA = "session-continuation-plan/2"
INTENT_ALLOWED_PERMISSIONS = tuple(key for key in PERMISSION_RANK if key != "full_write")
MAX_SUMMARY_BYTES = 4096
_REQUIRED_FIELDS = ("session_id", "project_id", "pool", "model", "permission_set", "revision")


class SessionHandoffError(ValueError):
    """续接计划与摘要的输入/权限/版本/能力违约；``code`` 供上层稳定分支。"""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


def normalize_permission_set(value: object) -> str:
    """复用 Layer 2 权限秩表，并保持续接接口的错误类型。"""
    try:
        return normalize_policy_permission(value)
    except SkillBindingPolicyError as error:
        raise SessionHandoffError(error.code) from error


def permission_rank(value: object) -> int:
    """规范化权限名并返回等级；未知或空权限抛 ``unknown_permission_set``。"""
    return PERMISSION_RANK[normalize_permission_set(value)]


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SessionHandoffError(code)
    return value.strip()


def _require_byte_limit(value: object) -> int:
    """字节上限必须是 1..4096 的 int（非 bool）；调用方不得自行放宽合同。"""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SUMMARY_BYTES:
        raise SessionHandoffError("invalid_summary_byte_limit")
    return value


def _normalize_char_limit(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SessionHandoffError("invalid_max_summary_chars")
    return value


def _normalize_refs(values: object, code: str) -> list[str]:
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        raise SessionHandoffError(code)
    return [_require_text(item, code) for item in values]


def _truncate_utf8(text: str, byte_limit: int, char_limit: int | None) -> str:
    candidate = text if char_limit is None else text[:char_limit]
    blob = candidate.encode("utf-8")
    if len(blob) <= byte_limit:
        return candidate
    return blob[:byte_limit].decode("utf-8", errors="ignore")


def build_bounded_handoff_summary(
    session_id: str,
    *,
    summary_text: str,
    open_items: object = (),
    artifact_refs: object = (),
    max_summary_bytes: int = MAX_SUMMARY_BYTES,
    max_summary_chars: int | None = None,
) -> dict:
    """截断到字节与字符双上限，``summary_sha256`` 绑定实际携带文本（接收方可独立重算）。"""
    owner = _require_text(session_id, "invalid_session_id")
    if not isinstance(summary_text, str) or not summary_text.strip():
        raise SessionHandoffError("handoff_summary_required")
    byte_limit = _require_byte_limit(max_summary_bytes)
    char_limit = _normalize_char_limit(max_summary_chars)
    carried = _truncate_utf8(summary_text, byte_limit, char_limit)
    summary = {
        "session_id": owner,
        "summary_text": carried,
        "summary_sha256": hashlib.sha256(carried.encode("utf-8")).hexdigest(),
        "carried_bytes": len(carried.encode("utf-8")),
        "original_bytes": len(summary_text.encode("utf-8")),
        "carried_chars": len(carried),
        "original_chars": len(summary_text),
        "truncated": carried != summary_text,
        "max_summary_bytes": byte_limit,
        "max_summary_chars": char_limit,
        "open_items": _normalize_refs(open_items, "invalid_open_items"),
        "artifact_refs": _normalize_refs(artifact_refs, "invalid_artifact_refs"),
    }
    summary["handoff_digest"] = compute_canonical_digest(summary)
    return summary


def validate_serialized_handoff_bytes(payload: dict,
                                      max_bytes: int = MAX_SUMMARY_BYTES) -> int:
    """Measure the canonical UTF-8 JSON size and fail over budget."""
    if not isinstance(payload, Mapping):
        raise SessionHandoffError("handoff_envelope_invalid")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise SessionHandoffError("invalid_summary_byte_limit")
    text = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    size = len(text.encode("utf-8"))
    if size > max_bytes:
        raise SessionHandoffError("handoff_envelope_exceeds_limit")
    return size


def _validated_record(session_record: Mapping) -> dict:
    """必填字段必须为非空字符串，权限规范化后落盘；原生指针原样保留待校验。"""
    if not isinstance(session_record, Mapping):
        raise SessionHandoffError("session_record_invalid")
    record = dict(session_record)
    for field in _REQUIRED_FIELDS:
        record[field] = _require_text(session_record.get(field), "session_record_invalid")
    record["permission_set"] = normalize_permission_set(record["permission_set"])
    return record


def _check_source_revision(record: dict, expected) -> None:
    if expected is not None and _require_text(expected, "source_revision_mismatch") != record["revision"]:
        raise SessionHandoffError("source_revision_mismatch")


def _deny_escalation(record: dict, target_permission: str) -> None:
    """提权无条件拒绝：不存在调用方自签的 ``allow_escalation`` 旁路。"""
    if permission_rank(target_permission) > permission_rank(record["permission_set"]):
        raise SessionHandoffError("permission_escalation_denied")


def _native_decision(
    allow_native_resume: object, adapter_capability: object, same_executor: bool
) -> tuple[bool, str | None, str | None]:
    """返回 (可否原生, capability_digest, fallback_reason)；未证能力绝不冒充原生恢复。"""
    if not isinstance(allow_native_resume, bool):
        raise SessionHandoffError("invalid_boolean_flag")
    if not allow_native_resume:
        return False, None, None
    if not same_executor:
        return False, None, "different_executor"
    if not isinstance(adapter_capability, Mapping):
        return False, None, "native_capability_unverified"
    supports = adapter_capability.get("supports_native_resume")
    if supports is True:
        return True, compute_canonical_digest(dict(adapter_capability)), None
    if supports is False:
        return False, None, "native_resume_unsupported"
    return False, None, "native_capability_unverified"


def _context_freshness(source: object, current: object) -> tuple[dict, str | None]:
    source_fp = source if is_sha256_digest(source) else None
    current_fp = current if is_sha256_digest(current) else None
    if source_fp is None or current_fp is None:
        status, reason = "unverified", "context_freshness_unverified"
    elif source_fp != current_fp:
        status, reason = "drifted", "context_fingerprint_drifted"
    else:
        status, reason = "fresh", None
    return {
        "context_freshness_status": status,
        "source_context_fingerprint": source_fp,
        "current_context_fingerprint": current_fp,
    }, reason


def _base_plan(record: dict, pool: str, model: str, target_revision: str,
               target_permission: str, capability_digest, fallback_reason) -> dict:
    return {
        "schema": HANDOFF_PLAN_SCHEMA, "session_id": record["session_id"],
        "project_id": record["project_id"], "pool": pool, "model": model,
        "revision": target_revision, "target_revision": target_revision,
        "source_revision": record["revision"], "permission_set": target_permission,
        "source_permission": record["permission_set"],
        "target_permission": target_permission, "fallback_reason": fallback_reason,
        "capability_digest": capability_digest,
    }


def _assemble(mode: str, record: dict, base: dict, summary: dict | None) -> dict:
    """原生续接须有原生指针；跨执行器续接须带摘要；两者都绑定 ``plan_digest``。"""
    plan = dict(base)
    carried_from = None if summary is None else f"{record['pool']}/{record['model']}"
    plan.update({"mode": mode, "native_session_id": None, "handoff": summary,
                 "carried_from": carried_from})
    if summary is None:
        native_id = record.get("native_session_id")
        if not isinstance(native_id, str) or not native_id.strip():
            raise SessionHandoffError("native_pointer_missing")
        plan["native_session_id"] = native_id.strip()
    plan["plan_digest"] = compute_canonical_digest(plan)
    return plan


def plan_session_continuation(
    session_record: Mapping,
    *,
    target_pool: str,
    target_model: str,
    target_permission_set: str,
    target_revision: str,
    summary_text: str | None = None,
    open_items: object = (),
    artifact_refs: object = (),
    allow_native_resume: bool = False,
    adapter_capability: Mapping | None = None,
    current_context_fingerprint: str | None = None,
    expected_source_revision: str | None = None,
    max_summary_bytes: int = MAX_SUMMARY_BYTES,
    max_summary_chars: int | None = None,
) -> dict:
    """原生能力已证且上下文一致才走原生续接，否则降级为有界摘要交接。"""
    record = _validated_record(session_record)
    pool = _require_text(target_pool, "invalid_target_pool")
    model = _require_text(target_model, "invalid_target_model")
    target_revision = _require_text(target_revision, "invalid_target_revision")
    target_permission = normalize_permission_set(target_permission_set)
    _check_source_revision(record, expected_source_revision)
    _deny_escalation(record, target_permission)
    same_executor = (pool == record["pool"] and model == record["model"]
                     and target_revision == record["revision"])
    native, capability_digest, reason = _native_decision(
        allow_native_resume, adapter_capability, same_executor)
    freshness, block_reason = _context_freshness(
        record.get("context_fingerprint"), current_context_fingerprint)
    if native and block_reason is not None:
        native, reason = False, block_reason
    base = _base_plan(record, pool, model, target_revision, target_permission,
                      capability_digest if native else None, reason)
    base.update(freshness)
    if native:
        return _assemble("native_resume", record, base, None)
    if summary_text is None:
        raise SessionHandoffError(reason or "handoff_summary_required")
    summary = build_bounded_handoff_summary(
        record["session_id"], summary_text=summary_text, open_items=open_items,
        artifact_refs=artifact_refs, max_summary_bytes=max_summary_bytes,
        max_summary_chars=max_summary_chars)
    return _assemble("cross_executor_handoff", record, base, summary)
