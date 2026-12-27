"""Layer 4: 单文件确定性幂等审批、14 键指纹与一次渲染启动复核。

只经调用方注入的回合读写回调操作回合（``mobile_task_turn_store`` 保持唯一回合文件 owner）；
共享 Layer 3 ``store_locked_json`` 目录锁与紧凑原子写，绝不导入执行器或回合存储。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from .mobile_task_executor_render import build_turn_prompt, canonical_prompt_sha256, normalize_effort
from .session_thread_handoff import MAX_SUMMARY_BYTES
from .store_locked_json import atomic_write_compact_json, dir_lock
from .store_semantic_checkpoints import (
    ProjectSemanticStoreError,
    read_execution_anchor,
    read_rotation_intent,
)

APPROVAL_TTL_SEC = 1800
FINGERPRINT_KEYS = ("pool", "modes", "argv_template", "stdin_mode", "output_mode",
                    "timeout_sec", "idle_timeout_sec", "liveness_mode",
                    "graceful_stop_sec", "declared_readonly", "cwd_override",
                    "env", "blocked_env_keys", "capability_boundary")
_TERMINAL = frozenset({"completed", "failed", "cancelled"})
ROTATION_REF_PREFIX = "session-rotation:v1:"
# 预备轮换回合的可变标记：意图未 completed 时暂停过期，completed 后由对账清除。
# 仅 pause_reason 单字段不触发调度暂停（须 paused_deferred 同真）。
ROTATION_PREPARATORY_REASON = "rotation_preparatory"
ROTATION_ENVELOPE_STAGES = ("ledger_marked", "turn_enqueued", "completed")
ROTATION_EXECUTION_STAGES = ("completed",)
_ROTATION_PREP_STAGES = frozenset({"committed", "ledger_marked", "turn_enqueued"})
_ENVELOPE_TEXT_FIELDS = (
    "anchor_id", "goal_digest", "plan_anchor_digest", "execution_anchor_digest",
    "checkpoint_id", "workspace_head",
)
_ENVELOPE_LIST_FIELDS = ("open_gaps", "open_findings", "open_finding_ids")
_ROTATION_REF_RE = re.compile(r"^session-rotation:v1:(.+):([0-9a-f]{64})$")

class ApprovalError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)

def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)

def _digest(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def rotation_turn_marked(turn: object) -> bool:
    """Controlled metadata marker only; a prompt prefix alone never opts in."""
    if not isinstance(turn, dict):
        return False
    return (isinstance(turn.get("rotation_id"), str) and bool(turn.get("rotation_id").strip())
            or isinstance(turn.get("target_session_id"), str)
            and bool(turn.get("target_session_id").strip())
            or turn.get("priority_class") == "session_rotation"
            or ("rotation_id" in turn and turn.get("rotation_id") is not None)
            or ("target_session_id" in turn and turn.get("target_session_id") is not None))

def canonical_rotation_envelope_text(envelope: object) -> str:
    """Canonical UTF-8 JSON boundary: reject non-finite numbers, never truncate."""
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)

def build_rotation_reference(rotation_id: str, envelope_text: str) -> str:
    digest = canonical_prompt_sha256(envelope_text)
    return f"{ROTATION_REF_PREFIX}{rotation_id}:{digest}"

def parse_rotation_reference(prompt: object) -> tuple[str, str] | None:
    """Single side-effect-free reference parser; callers still compare trusted values."""
    if not isinstance(prompt, str):
        return None
    match = _ROTATION_REF_RE.fullmatch(prompt)
    if match is None:
        return None
    return match.group(1), match.group(2)

def _rotation_fail(code: str) -> None:
    raise ApprovalError(code, status_code=409)

def _require_rotation_text(value: object, code: str = "rotation_envelope_invalid") -> str:
    if not isinstance(value, str) or not value.strip():
        _rotation_fail(code)
    return value

def _validate_manifest_ref(envelope: dict) -> None:
    manifest = envelope.get("external_manifest_ref")
    if manifest is None:
        for key in _ENVELOPE_LIST_FIELDS:
            value = envelope.get(key)
            if not isinstance(value, list):
                _rotation_fail("rotation_envelope_invalid")
            if key == "open_finding_ids" and any(
                    not isinstance(item, str) or not item.strip() for item in value):
                _rotation_fail("rotation_envelope_invalid")
        return
    if not isinstance(manifest, dict):
        _rotation_fail("rotation_envelope_invalid")
    _require_rotation_text(manifest.get("ref"))
    _require_rotation_text(manifest.get("sha256"))
    ids = manifest.get("open_finding_ids")
    if not isinstance(ids, list) or any(
            not isinstance(item, str) or not item.strip() for item in ids):
        _rotation_fail("rotation_envelope_invalid")
    if envelope.get("open_finding_ids") != ids:
        _rotation_fail("rotation_envelope_invalid")
    for key in ("open_gaps", "open_findings"):
        value = envelope.get(key)
        if isinstance(value, dict):
            if value != manifest:
                _rotation_fail("rotation_envelope_invalid")
        elif not isinstance(value, list):
            _rotation_fail("rotation_envelope_invalid")

def validate_rotation_envelope(envelope: object) -> str:
    """Validate complete bounded envelope; return strict canonical JSON text."""
    if not isinstance(envelope, dict):
        _rotation_fail("rotation_envelope_invalid")
    for key in _ENVELOPE_TEXT_FIELDS:
        _require_rotation_text(envelope.get(key))
    for key in (*_ENVELOPE_LIST_FIELDS, "next_recommended_action"):
        if key not in envelope:
            _rotation_fail("rotation_envelope_invalid")
    _validate_manifest_ref(envelope)
    try:
        text = canonical_rotation_envelope_text(envelope)
    except (TypeError, ValueError):
        _rotation_fail("rotation_envelope_invalid")
    if len(text.encode("utf-8")) > MAX_SUMMARY_BYTES:
        _rotation_fail("handoff_envelope_exceeds_limit")
    return text

def _rotation_turn_descriptor(turn: dict) -> dict:
    rotation_id = turn.get("rotation_id")
    target = turn.get("target_session_id")
    if not isinstance(rotation_id, str) or not rotation_id.strip():
        _rotation_fail("rotation_metadata_invalid")
    if not isinstance(target, str) or not target.strip():
        _rotation_fail("rotation_metadata_invalid")
    fields = {"rotation_id": rotation_id.strip(), "target_session_id": target.strip()}
    for key in ("turn_id", "project_id", "session_id", "mode", "required_permission",
                "idempotency_key", "old_session_id"):
        if key in turn:
            fields[key] = turn.get(key)
    return fields

def _verify_rotation_intent_identity(turn: dict, intent: dict) -> None:
    rotation_id = turn["rotation_id"]
    target = turn["target_session_id"]
    for key in ("project_id", "session_id", "turn_id"):
        if not isinstance(turn.get(key), str) or not turn.get(key).strip():
            _rotation_fail("rotation_metadata_invalid")
    if turn.get("session_id") != target:
        _rotation_fail("rotation_identity_mismatch")
    checks = (
        (intent.get("rotation_id"), rotation_id),
        (intent.get("project_id"), turn["project_id"]),
        (intent.get("new_session_id"), target),
        (intent.get("new_turn_id"), turn["turn_id"]),
    )
    for stored, actual in checks:
        if not isinstance(stored, str) or not stored.strip() or stored.strip() != str(actual).strip():
            _rotation_fail("rotation_identity_mismatch")
    if isinstance(turn.get("idempotency_key"), str) and (
            turn["idempotency_key"] != "intent:" + rotation_id):
        _rotation_fail("rotation_identity_mismatch")
    old_sid = turn.get("old_session_id")
    if isinstance(old_sid, str) and old_sid.strip() and intent.get("old_session_id") != old_sid.strip():
        _rotation_fail("rotation_identity_mismatch")
    mode = turn.get("mode")
    perm = intent.get("new_permission_set")
    if mode == "ask":
        if intent.get("new_permission_set") != "readonly":
            _rotation_fail("rotation_permission_mismatch")
    elif mode == "work":
        if perm not in ("workspace_write", "network_write"):
            _rotation_fail("rotation_permission_mismatch")
        if "required_permission" in turn and turn.get("required_permission") != perm:
            _rotation_fail("rotation_permission_mismatch")
    else:
        _rotation_fail("rotation_metadata_invalid")
    if "required_permission" in turn and mode == "ask" \
            and turn.get("required_permission") != "readonly":
        _rotation_fail("rotation_permission_mismatch")

def _verify_rotation_anchor(project_root, intent: dict, envelope: dict) -> None:
    anchor_id = intent.get("anchor_id")
    if not isinstance(anchor_id, str) or not anchor_id.strip():
        _rotation_fail("rotation_evidence_unavailable")
    try:
        anchor = read_execution_anchor(project_root, anchor_id)
    except OSError:
        # 暂时 I/O 失败可重试；缺证与损坏仍为终态不可用，不一概吞掉。
        _rotation_fail("rotation_evidence_unreadable")
    except (ProjectSemanticStoreError, ValueError):
        _rotation_fail("rotation_evidence_unavailable")
    if not isinstance(anchor, dict):
        _rotation_fail("rotation_evidence_unavailable")
    if anchor.get("project_id") != intent.get("project_id"):
        _rotation_fail("rotation_anchor_mismatch")
    if anchor.get("anchor_id") != envelope.get("anchor_id"):
        _rotation_fail("rotation_anchor_mismatch")
    if anchor.get("superseded_by") is not None or anchor.get("superseded") is True:
        _rotation_fail("rotation_anchor_superseded")
    pairs = (
        ("execution_anchor_digest", "execution_anchor_digest"),
        ("plan_anchor_digest", "plan_anchor_digest"),
        ("goal_digest", "goal_digest"),
    )
    for anchor_key, envelope_key in pairs:
        if anchor.get(anchor_key) != envelope.get(envelope_key):
            _rotation_fail("rotation_anchor_mismatch")
    if "execution_roster_intent" in envelope \
            and envelope.get("execution_roster_intent") != anchor.get("execution_roster_intent"):
        _rotation_fail("rotation_anchor_mismatch")

def _verify_rotation_stage(stage: object, allowed_stages: tuple[str, ...]) -> None:
    if isinstance(stage, str) and stage in allowed_stages:
        return
    if stage in _ROTATION_PREP_STAGES:
        _rotation_fail("rotation_not_ready")
    if stage == "aborted_conflict":
        _rotation_fail("rotation_aborted")
    _rotation_fail("rotation_stage_invalid")

def resolve_rotation_handoff(project_root, turn: dict, *, allowed_stages=ROTATION_EXECUTION_STAGES):
    """Single side-effect-free trusted resolver shared by consumer, approval and bridge."""
    if not isinstance(turn, dict) or not rotation_turn_marked(turn):
        return None
    descriptor = _rotation_turn_descriptor(turn)
    try:
        intent = read_rotation_intent(project_root, descriptor["rotation_id"])
    except (ProjectSemanticStoreError, OSError, ValueError):
        # 暂时不可读与证据缺失分开：前者可重试，后者是终态冲突。
        _rotation_fail("rotation_evidence_unreadable")
    if not isinstance(intent, dict):
        _rotation_fail("rotation_evidence_unavailable")
    _verify_rotation_intent_identity(descriptor, intent)
    _verify_rotation_stage(intent.get("stage"), tuple(allowed_stages))
    envelope = intent.get("handoff_envelope")
    envelope_text = validate_rotation_envelope(envelope)
    for key in ("anchor_id", "execution_anchor_digest", "checkpoint_id"):
        if intent.get(key) != envelope.get(key):
            _rotation_fail("rotation_envelope_mismatch")
    if intent.get("expected_head") != envelope.get("workspace_head"):
        _rotation_fail("rotation_envelope_mismatch")
    _verify_rotation_anchor(project_root, intent, envelope)
    reference = build_rotation_reference(descriptor["rotation_id"], envelope_text)
    if "prompt" in turn:
        parsed = parse_rotation_reference(turn.get("prompt"))
        expected_digest = canonical_prompt_sha256(envelope_text)
        if (parsed is None or parsed != (descriptor["rotation_id"], expected_digest)
                or turn.get("prompt") != reference):
            _rotation_fail("rotation_reference_invalid")
    return {
        "intent": intent, "envelope": envelope, "envelope_text": envelope_text,
        "envelope_sha256": canonical_prompt_sha256(envelope_text),
        "reference": reference, "rotation_id": descriptor["rotation_id"],
        "target_session_id": descriptor["target_session_id"],
    }

def verify_rotation_approval(project_root, turn: dict) -> dict:
    resolved = resolve_rotation_handoff(
        project_root, turn, allowed_stages=ROTATION_EXECUTION_STAGES)
    if resolved is None:
        _rotation_fail("rotation_metadata_invalid")
    return resolved

def deterministic_turn_id(project_id, actor_id, idempotency_key) -> str:
    base = f"{project_id}:{actor_id}:{idempotency_key}"
    return "trn-idem-" + hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]

def deterministic_session_id(actor_id, project_id, provided=None) -> str:
    if isinstance(provided, str) and provided.strip():
        return provided
    base = f"{actor_id}:{project_id}"
    return "mob-sess-" + hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]

def compute_request_payload_digest(*, project_id, actor_id, session_id, route, mode, prompt,
                                   requested_pool, expected_revision) -> str:
    return _digest({"project_id": project_id, "actor_id": actor_id, "session_id": session_id,
                    "route": route, "mode": mode, "prompt": prompt,
                    "requested_pool": requested_pool, "expected_revision": expected_revision})

def compute_executor_fingerprint(executor) -> str:
    return _digest({key: executor.get(key) for key in FINGERPRINT_KEYS})

def _command_digest(turn: dict) -> str:
    payload = {"project_id": turn.get("project_id"), "mode": turn.get("mode"),
               "approved_pool": turn.get("approved_pool"),
               "approved_model": turn.get("approved_model"),
               "required_permission": turn.get("required_permission"),
               "executor_fingerprint": turn.get("executor_fingerprint"),
               "frozen_prompt_sha256": turn.get("frozen_prompt_sha256")}
    effort = turn.get("frozen_effort")
    if isinstance(effort, str) and effort:
        payload["frozen_effort"] = effort
    return _digest(payload)

def _approval_digest_fields(turn: dict, command_digest: str) -> str:
    return _digest({"turn_id": turn.get("turn_id"), "project_id": turn.get("project_id"),
                    "session_id": turn.get("session_id"), "revision": turn.get("revision"),
                    "command_digest": command_digest,
                    "approval_expires_at": turn.get("approval_expires_at")})

def build_approval_binding(project_root, *, turn_id, project_id, session_id, revision, mode,
                           prompt, required_permission, chosen_executor, created_at,
                           ttl_sec=APPROVAL_TTL_SEC, frozen_effort: str = "",
                           rotation_turn: dict | None = None) -> dict:
    """锁定非空池/模型，计算完整 11 键指纹、命令与审批摘要及过期时刻。"""
    pool = chosen_executor.get("pool")
    model = chosen_executor.get("resolved_model") or chosen_executor.get("model_id")
    if not isinstance(pool, str) or not pool.strip():
        raise ApprovalError("approved_pool_missing", status_code=400)
    if not isinstance(model, str) or not model.strip():
        raise ApprovalError("approved_model_missing", status_code=400)
    effort = normalize_effort(frozen_effort)
    render_turn = {"mode": mode, "prompt": prompt}
    if rotation_turn is not None:
        candidate = {**rotation_turn, "prompt": prompt}
        resolved = resolve_rotation_handoff(
            project_root, candidate, allowed_stages=ROTATION_ENVELOPE_STAGES)
        if resolved is None:
            _rotation_fail("rotation_metadata_invalid")
        render_turn = {**candidate, "prompt": resolved["envelope_text"]}
    rendered = build_turn_prompt(project_root, render_turn)
    fingerprint = compute_executor_fingerprint(chosen_executor)
    fields = {"project_id": project_id, "mode": mode, "approved_pool": pool.strip(),
              "approved_model": model.strip(), "required_permission": required_permission,
              "executor_fingerprint": fingerprint,
              "frozen_prompt_sha256": canonical_prompt_sha256(rendered)}
    if effort:
        fields["frozen_effort"] = effort
    command_digest = _command_digest(fields)
    expires_at = round(float(created_at) + float(ttl_sec), 3)
    approval_digest = _digest({"turn_id": turn_id, "project_id": project_id,
                               "session_id": session_id, "revision": revision,
                               "command_digest": command_digest,
                               "approval_expires_at": expires_at})
    binding = {"revision": revision, "approved_pool": fields["approved_pool"],
               "approved_model": fields["approved_model"],
               "required_permission": required_permission, "executor_fingerprint": fingerprint,
               "frozen_prompt_sha256": fields["frozen_prompt_sha256"],
               "command_digest": command_digest, "approval_expires_at": expires_at,
               "approval_digest": approval_digest}
    if effort:
        binding["frozen_effort"] = effort
    return binding

def create_idempotent_turn(turns_dir, *, turn_id, payload_digest, expected_revision, live_revision,
                           read_turn, write_turn) -> tuple[dict, bool]:
    """单临界区内确定性幂等创建；已存在同载荷返幂等，异载荷/版本不符 409。"""
    with dir_lock(Path(turns_dir)):
        existing = read_turn(turn_id, strict_corrupt=True)
        if existing is not None:
            if existing.get("request_payload_digest") == payload_digest:
                return existing, True
            raise ApprovalError("idempotency_payload_conflict", status_code=409)
        if expected_revision != live_revision:
            raise ApprovalError("revision_conflict", status_code=409)
        return write_turn(), False

def _rendered_launch_prompt(project_root, turn: dict) -> str:
    render_turn = turn
    if rotation_turn_marked(turn):
        resolved = resolve_rotation_handoff(
            project_root, turn, allowed_stages=ROTATION_EXECUTION_STAGES)
        render_turn = {**turn, "prompt": resolved["envelope_text"]}
    return build_turn_prompt(project_root, render_turn)

def verify_launch_binding(project_root, turn, *, chosen_executor, live_revision, now_ts=None,
                          grant_validator=None):
    """启动前一次渲染复核；返回 ``(True, None, rendered_prompt)`` 或 ``(False, code, None)``。"""
    drifted = (False, "approval_binding_drifted", None)
    stamp = _stamp(now_ts)
    if turn.get("cancel_requested") or not turn.get("approved_by"):
        return drifted
    action = turn.get("approval_action")
    if action not in ("allow_once", "allow_session"):
        return drifted
    if action == "allow_session" or turn.get("session_grant_id"):
        passed = callable(grant_validator) and grant_validator(
            turn, chosen_executor, live_revision, stamp) is True
        if not passed:
            return drifted
    if stamp > float(turn.get("approval_expires_at") or 0) or live_revision != turn.get("revision"):
        return drifted
    if chosen_executor.get("pool") != turn.get("approved_pool"):
        return drifted
    model = chosen_executor.get("resolved_model") or chosen_executor.get("model_id")
    if model != turn.get("approved_model"):
        return drifted
    if compute_executor_fingerprint(chosen_executor) != turn.get("executor_fingerprint"):
        return drifted
    try:
        rendered = _rendered_launch_prompt(project_root, turn)
    except ApprovalError as error:
        return False, error.code, None
    if canonical_prompt_sha256(rendered) != turn.get("frozen_prompt_sha256"):
        return drifted
    if _command_digest(turn) != turn.get("command_digest"):
        return drifted
    if _approval_digest_fields(turn, str(turn.get("command_digest") or "")) \
            != turn.get("approval_digest"):
        return drifted
    return True, None, rendered

# 尾部导入避免与 ``mobile_task_turn_approval_session`` 的循环导入，并保持 S5 出口兼容。
from .mobile_task_turn_approval_session import (  # noqa: E402
    expire_stale_approvals,
    transition_approval_turn,
)
