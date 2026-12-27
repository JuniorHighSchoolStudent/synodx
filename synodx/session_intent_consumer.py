"""Layer 4: S3 `start-intent` 跨账本消费器与薄守护（严格三阶段无嵌套锁）。"""
from __future__ import annotations
import threading
import time
from pathlib import Path
from .mobile_task_executor import load_turn_executors, select_turn_executor
from .mobile_task_turn_approval import ApprovalError, ROTATION_ENVELOPE_STAGES, ROTATION_PREPARATORY_REASON, build_approval_binding, build_rotation_reference, compute_request_payload_digest, create_idempotent_turn, deterministic_turn_id, resolve_rotation_handoff
from .mobile_task_turn_store import TaskTurnError, create_task_turn, get_task_turn, resolve_turn_store_dir
from .session_thread_handoff import INTENT_ALLOWED_PERMISSIONS
from .store_session_thread_ledger import load_session_ledger, locked_session_ledger, save_session_ledger
CONSUME_SCHEMA = "session-intent-consume/1"
class IntentConsumerError(ValueError):
    """意图消费违约；``code``/``status_code`` 供 CLI 与 HTTP 稳定映射。"""

    def __init__(self, code: str, message: str | None = None, *, status_code: int = 400):
        super().__init__(message or code)
        self.code, self.status_code = code, status_code
def _default_selector(root, *, mode, effective_config: dict | None, fallback_paths=()):
    rows = load_turn_executors(root, fallback_paths=fallback_paths) if fallback_paths else None
    return select_turn_executor(root, mode=mode, effective_config=effective_config,
                                executors=rows, require_bound_model=True)
def _call_selector(selector, root, *, mode: str, effective_config: dict | None, fallbacks=()):
    if selector is _default_selector:
        return selector(root, mode=mode, effective_config=effective_config,
                        fallback_paths=fallbacks)
    return selector(root, mode=mode, effective_config=effective_config)
def _stamp(now_ts: float | int | None) -> int:
    return int(time.time() if now_ts is None else now_ts)
def _reject(base: dict, reason: str) -> dict:
    return {**base, "action": "rejected", "reason": reason}
def _hub_matches(hub, root: Path, project_id: str) -> bool:
    matcher = getattr(hub, "matches_project_identity", None)
    try:
        if callable(matcher):
            return bool(matcher(root, project_id))
        wanted, rows = str(Path(root).resolve()), hub.status(root).get("projects") or []
        return any(isinstance(row, dict) and str(row.get("project_id") or "") == project_id
                   and str(row.get("project_root") or "").strip()
                   and str(Path(str(row["project_root"])).resolve()) == wanted for row in rows)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False

def _resolve_target(project_resolver, project_id: str) -> tuple[Path, dict] | None:
    try:
        resolved = project_resolver(project_id)
        raw = resolved.get("project_root") if isinstance(resolved, dict) else None
        if raw is None or not str(raw).strip():
            return None
        return Path(str(raw)).resolve(), resolved
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None

def _work_binding(root, intent, *, pid, sid, turn_id, perm, config: dict | None, selector,
                  stamp, fallbacks=(), rotation_turn: dict | None = None) -> dict | None:
    try:
        chosen = _call_selector(selector, root, mode="work", effective_config=config, fallbacks=fallbacks)
        prompt = str(intent.get("prompt_summary") or "")
        return build_approval_binding(
            root, turn_id=turn_id, project_id=pid, session_id=sid,
            revision=str(intent["revision"]), mode="work", prompt=prompt,
            required_permission=perm, chosen_executor=chosen, created_at=stamp,
            rotation_turn=rotation_turn)
    except Exception:
        return None

def _matches_rotation_work_turn(existing, *, turn_id, rotation_id, project_id, sid, perm,
                                revision, target_session_id=None, reference=None) -> bool:
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("turn_id") == turn_id
        and existing.get("rotation_id") == rotation_id
        and (target_session_id is None or existing.get("target_session_id") == target_session_id)
        and existing.get("project_id") == project_id
        and existing.get("session_id") == sid
        and existing.get("idempotency_key") == ("intent:" + rotation_id)
        and existing.get("mode") == "work"
        and existing.get("required_permission") == perm
        and existing.get("revision") == revision
        and (reference is None or existing.get("prompt") == reference)
        and existing.get("priority_class") == "session_rotation"
        and existing.get("status") not in ("cancelled", "canceled")
        and bool(existing.get("approval_digest"))
        and bool(existing.get("approved_pool"))
        and bool(existing.get("approved_model"))
    )


def _matches_rotation_ask_turn(existing, *, turn_id, rotation_id, project_id, sid,
                               target_session_id, revision, reference) -> bool:
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("turn_id") == turn_id
        and existing.get("rotation_id") == rotation_id
        and existing.get("target_session_id") == target_session_id
        and existing.get("project_id") == project_id
        and existing.get("session_id") == sid
        and existing.get("idempotency_key") == ("intent:" + rotation_id)
        and existing.get("mode") == "ask"
        and existing.get("required_permission") == "readonly"
        and existing.get("revision") == revision
        and existing.get("prompt") == reference
        and existing.get("priority_class") == "session_rotation"
        and existing.get("status") not in ("cancelled", "canceled")
    )


def _rotation_descriptor(*, rotation_id, project_id, old_sid, target_sid, turn_id,
                         perm, mode, intent=None) -> dict:
    descriptor = {
        "rotation_id": rotation_id, "target_session_id": target_sid,
        "turn_id": turn_id, "project_id": project_id, "session_id": target_sid,
        "idempotency_key": "intent:" + rotation_id, "mode": mode,
        "required_permission": "readonly" if perm == "readonly" else perm,
        "priority_class": "session_rotation",
    }
    if isinstance(old_sid, str) and old_sid.strip():
        descriptor["old_session_id"] = old_sid.strip()
    source = intent if isinstance(intent, dict) else {}
    if "anchor_id" in source:
        descriptor["anchor_id"] = source.get("anchor_id")
    if "execution_anchor_digest" in source:
        descriptor["execution_anchor_digest"] = source.get("execution_anchor_digest")
    return descriptor


def _intent_binding(intent) -> dict:
    """Extract optional rotation binding while preserving legacy start-intent defaults."""
    raw_rot = intent.get("rotation_id")
    rotation_id = raw_rot.strip() if isinstance(raw_rot, str) and raw_rot.strip() else None
    raw_target = intent.get("target_session_id")
    target = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else None
    key = "intent:" + (rotation_id or str(intent["intent_id"]))
    raw_turn = intent.get("deterministic_turn_id")
    turn_id = raw_turn.strip() if isinstance(raw_turn, str) and raw_turn.strip() else None
    return {"rotation_id": rotation_id, "target_session_id": target,
            "idempotency_key": key, "deterministic_turn_id": turn_id}


def _create_intent_turn(base, intent, *, root, pid, turn_id, mode, required_permission,
                        initial_status, binding, rev, stamp, state_dir,
                        session_id=None, idempotency_key=None, extra_fields=None) -> dict:
    sid = str(session_id or intent["requester_session_id"])
    summary = str(intent.get("prompt_summary") or "")
    key = str(idempotency_key or ("intent:" + str(intent["intent_id"])))
    digest = compute_request_payload_digest(
        project_id=pid, actor_id=sid, session_id=sid,
        route="approval_gated" if binding else "direct_turn", mode=mode, prompt=summary,
        requested_pool=None, expected_revision=rev)
    extra = {"project_id": pid, "session_id": sid, "intent_id": str(intent["intent_id"]),
             "idempotency_key": key,
             "request_payload_digest": digest, "created_actor_id": sid,
             "approval_required": bool(binding), "required_permission": required_permission,
             **binding, **(extra_fields or {})}

    def write_turn() -> dict:
        return create_task_turn(root, prompt=summary, mode=mode, actor_id=sid, turn_id=turn_id,
                                revision=rev, initial_status=initial_status, extra_fields=extra,
                                now_ts=stamp, state_dir=state_dir)

    try:
        _turn, dedup = create_idempotent_turn(
            resolve_turn_store_dir(root, state_dir), turn_id=turn_id, payload_digest=digest,
            expected_revision=rev, live_revision=rev,
            read_turn=lambda tid, strict_corrupt=False: get_task_turn(
                root, tid, state_dir=state_dir, strict_corrupt=strict_corrupt),
            write_turn=write_turn)
    except (ApprovalError, TaskTurnError, OSError, ValueError) as error:
        return _reject(base, getattr(error, "code", "turn_create_failed"))
    return {**base, "action": "enqueued", "turn_id": turn_id, "project_id": pid,
            "initial_status": initial_status, "deduplicated": bool(dedup), "root": root}


def enqueue_rotation_turn(project_root, rotation_intent, *, state_dir=None, now_ts=None,
                          effective_config: dict | None = None, selector=None,
                          fallback_executor_paths=()) -> dict:
    """Idempotently enqueue one turn for a rotation; never copies old session grants."""
    intent = rotation_intent if isinstance(rotation_intent, dict) else {}
    required = ("rotation_id", "project_id", "old_session_id", "new_session_id",
                "new_turn_id", "new_permission_set")
    for key in required:
        value = intent.get(key)
        if not isinstance(value, str) or not value.strip():
            raise IntentConsumerError("invalid_rotation_intent", status_code=400)
    perm = intent["new_permission_set"].strip().lower()
    if perm not in INTENT_ALLOWED_PERMISSIONS:
        raise IntentConsumerError("unsupported_permission_set", status_code=400)
    rotation_id, project_id = intent["rotation_id"].strip(), intent["project_id"].strip()
    target_sid, turn_id = intent["new_session_id"].strip(), intent["new_turn_id"].strip()
    old_sid = intent["old_session_id"].strip()
    revision = str(intent.get("expected_head") or old_sid)
    base = {"intent_id": rotation_id, "intent_digest": rotation_id}
    root, stamp = Path(project_root), _stamp(now_ts)
    try:
        existing = get_task_turn(root, turn_id, state_dir=state_dir, strict_corrupt=True)
    except (TaskTurnError, OSError, ValueError):
        return _reject(base, "turn_read_unverifiable")
    if isinstance(existing, dict) and existing.get("status") in ("cancelled", "canceled"):
        return _reject(base, "rotation_turn_already_cancelled")
    descriptor = _rotation_descriptor(
        rotation_id=rotation_id, project_id=project_id, old_sid=old_sid,
        target_sid=target_sid, turn_id=turn_id, perm=perm,
        mode="ask" if perm == "readonly" else "work", intent=intent)
    try:
        resolved = resolve_rotation_handoff(
            root, descriptor, allowed_stages=ROTATION_ENVELOPE_STAGES)
    except ApprovalError as error:
        return _reject(base, error.code)
    if not isinstance(resolved, dict):
        return _reject(base, "rotation_evidence_unavailable")
    reference = resolved["reference"]
    if existing is not None:
        if perm == "readonly":
            matched = _matches_rotation_ask_turn(
                existing, turn_id=turn_id, rotation_id=rotation_id,
                project_id=project_id, sid=target_sid, target_session_id=target_sid,
                revision=revision, reference=reference)
        else:
            matched = _matches_rotation_work_turn(
                existing, turn_id=turn_id, rotation_id=rotation_id,
                project_id=project_id, sid=target_sid, perm=perm, revision=revision,
                target_session_id=target_sid, reference=reference)
        if not matched:
            return _reject(base, "rotation_turn_identity_conflict")
        return {**base, "action": "enqueued", "turn_id": turn_id, "project_id": project_id,
                "initial_status": str(existing.get("status") or "awaiting_approval"),
                "deduplicated": True, "root": root}
    if resolved["intent"].get("stage") == "completed":
        return _reject(base, "rotation_already_completed")
    synthetic = {
        "intent_id": rotation_id, "rotation_id": rotation_id,
        "requester_session_id": old_sid, "target_session_id": target_sid,
        "deterministic_turn_id": turn_id, "project_id": project_id,
        "permission_set": perm, "prompt_summary": reference, "revision": revision,
    }
    extras = {"rotation_id": rotation_id, "target_session_id": target_sid,
              "priority_class": "session_rotation"}
    if resolved["intent"].get("stage") != "completed":
        extras["pause_reason"] = ROTATION_PREPARATORY_REASON
    if perm == "readonly":
        return _create_intent_turn(
            base, synthetic, root=root, pid=project_id, turn_id=turn_id, mode="ask",
            required_permission="readonly", initial_status="queued", binding={},
            rev=revision, stamp=stamp, state_dir=state_dir, session_id=target_sid,
            idempotency_key="intent:" + rotation_id, extra_fields=extras)
    binding = _work_binding(
        root, synthetic, pid=project_id, sid=target_sid, turn_id=turn_id, perm=perm,
        config=effective_config, selector=selector or _default_selector,
        stamp=stamp, fallbacks=fallback_executor_paths,
        rotation_turn=descriptor)
    if binding is None:
        return _reject(base, "work_executor_unavailable")
    return _create_intent_turn(
        base, synthetic, root=root, pid=project_id, turn_id=turn_id, mode="work",
        required_permission=perm, initial_status="awaiting_approval", binding=binding,
        rev=revision, stamp=stamp, state_dir=state_dir, session_id=target_sid,
        idempotency_key="intent:" + rotation_id, extra_fields=extras)

def _observe_gate(base: dict, root, perm: str, cfg: dict, selector, *, fallbacks=()) -> dict | None:
    """项目处于 ``observe`` 时仅放行只读执行器；写权限直接拒绝，只读需探测到可用执行器。"""
    is_observe = str(cfg.get("mode") or "").strip().lower() == "observe"
    if not is_observe:
        return None
    if perm != "readonly":
        return _reject(base, "project_observe_only")
    try:
        _call_selector(selector, root, mode="ask", effective_config=cfg, fallbacks=fallbacks)
    except Exception as error:
        return _reject(base, getattr(error, "code", "readonly_executor_unavailable"))
    return None

def _decide_intent(intent, *, project_resolver, live_revision_fn, hub, selector, stamp,
                   state_dir) -> dict:
    base = {"intent_id": intent["intent_id"], "intent_digest": intent["intent_digest"]}
    perm = str(intent.get("permission_set") or "").strip().lower()
    if perm not in INTENT_ALLOWED_PERMISSIONS:
        return _reject(base, "unsupported_permission_set")
    pid = str(intent["project_id"])
    target = _resolve_target(project_resolver, pid)
    if target is None or not _hub_matches(hub, target[0], pid):
        return _reject(base, "unknown_or_mismatched_project")
    root, resolved = target
    rev = str(intent["revision"])
    try:
        live = live_revision_fn(root)
    except (OSError, ValueError, TypeError, RuntimeError):
        live = None
    if live != rev:
        return _reject(base, "revision_conflict")
    cfg = resolved.get("effective_config") if isinstance(resolved.get("effective_config"), dict) else {}
    fallbacks = tuple(resolved.get("fallback_executor_paths") or ())
    blocked = _observe_gate(base, root, perm, cfg, selector, fallbacks=fallbacks)
    if blocked is not None:
        return blocked
    binding_info = _intent_binding(intent)
    rotation_id, target = binding_info["rotation_id"], binding_info["target_session_id"]
    idem_key, explicit_turn = binding_info["idempotency_key"], binding_info["deterministic_turn_id"]
    sid = target if target is not None else str(intent["requester_session_id"])
    turn_id = explicit_turn or deterministic_turn_id(pid, sid, idem_key)
    extras, rotation_turn, turn_intent = {}, None, intent
    if rotation_id is not None or target is not None:
        descriptor = _rotation_descriptor(
            rotation_id=rotation_id or "", project_id=pid,
            old_sid=str(intent.get("old_session_id") or ""),
            target_sid=target or "", turn_id=turn_id, perm=perm,
            mode="ask" if perm == "readonly" else "work", intent=intent)
        try:
            resolved = resolve_rotation_handoff(
                root, descriptor, allowed_stages=ROTATION_ENVELOPE_STAGES)
        except ApprovalError as error:
            return _reject(base, error.code)
        if not isinstance(resolved, dict):
            return _reject(base, "rotation_evidence_unavailable")
        reference = resolved["reference"]
        turn_intent = {**intent, "prompt_summary": reference}
        rotation_turn = descriptor
        extras["priority_class"] = "session_rotation"
        if resolved["intent"].get("stage") != "completed":
            extras["pause_reason"] = ROTATION_PREPARATORY_REASON
    if rotation_id is not None:
        extras["rotation_id"] = rotation_id
    if target is not None:
        extras["target_session_id"] = target
    if perm == "readonly":
        return _create_intent_turn(base, turn_intent, root=root, pid=pid, turn_id=turn_id,
            mode="ask", required_permission="readonly", initial_status="queued",
            binding={}, rev=rev, stamp=stamp, state_dir=state_dir,
            session_id=sid, idempotency_key=idem_key, extra_fields=extras)
    binding = _work_binding(root, turn_intent, pid=pid, sid=sid, turn_id=turn_id, perm=perm,
                            config=cfg, selector=selector, stamp=stamp, fallbacks=fallbacks,
                            rotation_turn=rotation_turn)
    if binding is None:
        return _reject(base, "approval_binding_unavailable")
    return _create_intent_turn(base, turn_intent, root=root, pid=pid, turn_id=turn_id,
        mode="work", required_permission=perm, initial_status="awaiting_approval",
        binding=binding, rev=rev, stamp=stamp, state_dir=state_dir,
        session_id=sid, idempotency_key=idem_key, extra_fields=extras)

def _phase_one(path: Path, stamp: int) -> tuple[list[dict], list[dict]]:
    snapshot, expired, changed = [], [], False
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        for intent in ledger["intents"]:
            if intent.get("status") != "pending_scheduler":
                continue
            if stamp > int(intent.get("expires_at") or 0):
                intent.update(status="expired", scheduler_decided=True, decided_at=stamp)
                expired.append({"intent_id": intent["intent_id"], "status": "expired"})
                changed = True
            else:
                snapshot.append(dict(intent))
        if changed:
            save_session_ledger(path, ledger)
    return snapshot, expired

def _commit_decisions(path: Path, decisions: list[dict], stamp: int) -> None:
    if not decisions:
        return
    changed = False
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        for decision in decisions:
            target = next((item for item in ledger["intents"]
                           if item.get("intent_id") == decision["intent_id"]
                           and item.get("intent_digest") == decision["intent_digest"]
                           and item.get("status") == "pending_scheduler"), None)
            if target is None:
                continue
            if decision["action"] == "enqueued":
                target.update(status="enqueued", enqueued_turn_id=decision["turn_id"],
                              scheduler_decided=True, process_spawned=False, decided_at=stamp)
            else:
                target.update(status="rejected", decision_reason=decision["reason"],
                              scheduler_decided=True, process_spawned=False, decided_at=stamp)
            changed = True
        if changed:
            save_session_ledger(path, ledger)

def consume_pending_session_intents(
    ledger_path: Path, *, project_resolver, live_revision_fn, hub=None, policy=None,
    state_dir: Path | None = None, now_ts: float | int | None = None, executor_selector=None,
) -> dict:
    """消费待 Scheduler 裁定意图；无 Hub 立即 503 且零账本改写、零回合创建。"""
    if hub is None:
        raise IntentConsumerError("scheduler_hub_unavailable", status_code=503)
    path, stamp = Path(ledger_path), _stamp(now_ts)
    snapshot, expired = _phase_one(path, stamp)
    selector = _default_selector if executor_selector is None else executor_selector
    decisions = [
        _decide_intent(intent, project_resolver=project_resolver, live_revision_fn=live_revision_fn,
                       hub=hub, selector=selector, stamp=stamp, state_dir=state_dir)
        for intent in snapshot]
    _commit_decisions(path, decisions, stamp)
    for row in decisions:
        if row["action"] == "enqueued" and not row["deduplicated"] and row["initial_status"] == "queued":
            try:
                hub.wake_project(row["root"])
            except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
                continue
    enqueued = [{"intent_id": r["intent_id"], "turn_id": r["turn_id"], "project_id": r["project_id"],
                 "initial_status": r["initial_status"], "deduplicated": r["deduplicated"]}
                for r in decisions if r["action"] == "enqueued"]
    rejected = [{"intent_id": r["intent_id"], "reason": r["reason"]}
                for r in decisions if r["action"] == "rejected"]
    return {"schema": CONSUME_SCHEMA, "expired": expired, "enqueued": enqueued, "rejected": rejected}

class SessionIntentConsumerDaemon:
    """薄守护：周期调用消费器，记录最近结果与错误，单次失败不退出线程。"""

    def __init__(self, ledger_path, *, project_resolver, live_revision_fn, hub=None, policy=None,
                 state_dir=None, executor_selector=None, now_ts_fn=None, interval_sec=1.0):
        self._args = (Path(ledger_path), project_resolver, live_revision_fn, hub, policy,
                      state_dir, executor_selector)
        self._now_ts_fn, self._interval = now_ts_fn, float(interval_sec)
        self._stop_event, self._thread, self.last_result, self.last_error = (
            threading.Event(), None, None, None)

    def tick_once(self, *, now_ts=None) -> dict:
        ledger, resolver, live, hub, policy, state_dir, selector = self._args
        stamp = now_ts if now_ts is not None else (
            self._now_ts_fn() if callable(self._now_ts_fn) else None)
        result = consume_pending_session_intents(
            ledger, project_resolver=resolver, live_revision_fn=live, hub=hub, policy=policy,
            state_dir=state_dir, now_ts=stamp, executor_selector=selector)
        self.last_result, self.last_error = result, None
        return result

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick_once()
            except Exception as error:
                self.last_error = getattr(error, "code", str(error))
            self._stop_event.wait(self._interval)

    def start(self) -> "SessionIntentConsumerDaemon":
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="session-intent-consumer", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout_sec: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(float(timeout_sec))
            self._thread = None

# Single-intent consumption: ledger and turn locks are never held together.
import re
from .mobile_task_turn_store import _read_turn, _turn_path, cancel_task_turn, turn_dir_lock
from .store_locked_json import atomic_write_compact_json

DECISION_SCHEMA = "session-intent-decision/1"
_SINGLE_TERMINAL = frozenset(("enqueued", "rejected", "expired"))
_SINGLE_CODE = re.compile(r"^[a-z0-9_][a-z0-9_.-]{0,127}$")


def _single_error(code, status=409):
    raise IntentConsumerError(code, status_code=status)


def _single_matches(ledger, pid, sid, iid):
    return [row for row in ledger["intents"] if row.get("project_id") == pid
            and row.get("requester_session_id") == sid and row.get("intent_id") == iid]


def _single_phase_one(path, pid, sid, iid, digest, stamp):
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        rows = _single_matches(ledger, pid, sid, iid)
        if not rows:
            _single_error("intent_not_found", 404)
        if len(rows) != 1:
            _single_error("intent_state_changed")
        row = rows[0]
        if row.get("intent_digest") != digest:
            _single_error("intent_digest_mismatch")
        status = row.get("status")
        if status == "pending_scheduler" and stamp > int(row.get("expires_at") or 0):
            row.update(status="expired", scheduler_decided=True, decided_at=stamp)
            save_session_ledger(path, ledger)
            return dict(row), False
        if status not in _SINGLE_TERMINAL and status != "pending_scheduler":
            _single_error("intent_state_changed")
        return dict(row), status in _SINGLE_TERMINAL


def _single_readonly_decision(intent, *, project_resolver, live_revision_fn, hub,
                              selector, stamp, state_dir):
    base = {"intent_id": intent["intent_id"], "intent_digest": intent["intent_digest"]}
    perm = str(intent.get("permission_set") or "").strip().lower()
    if perm not in INTENT_ALLOWED_PERMISSIONS:
        return _reject(base, "unsupported_permission_set")
    pid = str(intent["project_id"])
    target = _resolve_target(project_resolver, pid)
    if target is None or not _hub_matches(hub, target[0], pid):
        return _reject(base, "unknown_or_mismatched_project")
    root, resolved = target
    rev = str(intent["revision"])
    try:
        live = live_revision_fn(root)
    except (OSError, ValueError, TypeError, RuntimeError):
        live = None
    if live != rev:
        return _reject(base, "revision_conflict")
    cfg = resolved.get("effective_config") if isinstance(resolved.get("effective_config"), dict) else {}
    blocked = _observe_gate(base, root, perm, cfg, selector,
                            fallbacks=tuple(resolved.get("fallback_executor_paths") or ()))
    if blocked is not None:
        return blocked
    binding = _intent_binding(intent)
    sid = str(intent["requester_session_id"])
    turn_id = binding["deterministic_turn_id"] or deterministic_turn_id(
        pid, sid, binding["idempotency_key"])
    return _create_intent_turn(
        base, intent, root=root, pid=pid, turn_id=turn_id, mode="ask",
        required_permission="readonly", initial_status="queued", binding={}, rev=rev,
        stamp=stamp, state_dir=state_dir, session_id=sid,
        idempotency_key=binding["idempotency_key"],
        extra_fields={"paused_deferred": True, "pause_reason": "intent_pending_commit"})


def _single_referenced(ledger, turn_id):
    return any(item.get("status") == "enqueued" and
               str(item.get("enqueued_turn_id") or "").strip() == turn_id
               for item in ledger["intents"])


def _single_commit(path, pid, sid, iid, digest, decision, stamp):
    with locked_session_ledger(path):
        ledger = load_session_ledger(path)
        tid = str(decision.get("turn_id") or "").strip()
        referenced = decision["action"] == "enqueued" and _single_referenced(ledger, tid)
        rows = _single_matches(ledger, pid, sid, iid)
        if (len(rows) != 1 or rows[0].get("intent_digest") != digest
                or rows[0].get("status") not in _SINGLE_TERMINAL | {"pending_scheduler"}):
            return None, False, True, referenced
        row = rows[0]
        if row["status"] != "pending_scheduler":
            return dict(row), False, False, referenced
        if decision["action"] == "enqueued":
            row.update(status="enqueued", enqueued_turn_id=decision["turn_id"])
        else:
            row.update(status="rejected", decision_reason=decision["reason"])
        row.update(scheduler_decided=True, process_spawned=False, decided_at=stamp)
        save_session_ledger(path, ledger)
        return dict(row), True, False, referenced


def _single_cancel_orphan(path, decision, pid, iid, stamp, state_dir, referenced):
    if referenced:
        return
    tid = str(decision.get("turn_id") or "").strip()
    with locked_session_ledger(path):
        if _single_referenced(load_session_ledger(path), tid):
            return
    try:
        turn = get_task_turn(decision["root"], tid, state_dir=state_dir, strict_corrupt=True)
        if isinstance(turn, dict) and turn.get("project_id") == pid and turn.get("intent_id") == iid:
            cancel_task_turn(decision["root"], tid, reason="intent_state_changed",
                             now_ts=stamp, state_dir=state_dir)
    except (TaskTurnError, OSError, ValueError):
        pass


def _single_release(root, tid, pid, iid, stamp, state_dir):
    try:
        with turn_dir_lock(root, state_dir=state_dir):
            path = _turn_path(resolve_turn_store_dir(root, state_dir), tid)
            turn = _read_turn(path, strict_corrupt=True)
            if not isinstance(turn, dict) or turn.get("project_id") != pid or turn.get("intent_id") != iid:
                _single_error("intent_state_changed")
            if (turn.get("status") == "queued" and turn.get("paused_deferred") is True
                    and turn.get("pause_reason") == "intent_pending_commit"
                    and not turn.get("cancel_requested")):
                turn.update(paused_deferred=False, pause_reason=None, updated_at=stamp)
                atomic_write_compact_json(path, turn)
                return turn, True
            return turn, False
    except (TaskTurnError, OSError, ValueError) as error:
        if isinstance(error, IntentConsumerError):
            raise
        _single_error("intent_state_changed")


def _single_result(row, pid, sid, iid, replayed, turn=None):
    status = row["status"]
    result = {"schema": DECISION_SCHEMA, "project_id": pid, "requester_session_id": sid,
              "intent_id": iid, "status": status, "turn_id": None, "replayed": replayed}
    if status == "enqueued":
        result["turn_id"] = str(row.get("enqueued_turn_id") or "").strip()
        raw = turn.get("status") if isinstance(turn, dict) else None
        result["turn_status"] = raw if isinstance(raw, str) and _SINGLE_CODE.fullmatch(raw) else "unknown"
    elif status == "rejected":
        raw = row.get("decision_reason")
        result["reason"] = raw if isinstance(raw, str) and _SINGLE_CODE.fullmatch(raw) else "intent_rejected"
    else:
        result["reason"] = "intent_expired"
    return result


def _single_finish(row, *, root, pid, sid, iid, replayed, stamp, state_dir,
                   hub, decision=None, staged=False):
    if row["status"] != "enqueued":
        return _single_result(row, pid, sid, iid, replayed)
    tid = str(row.get("enqueued_turn_id") or "").strip()
    if not tid:
        _single_error("intent_state_changed")
    turn, released = _single_release(root, tid, pid, iid, stamp, state_dir)
    wake = released if staged or decision is None or decision["action"] == "rejected" else (
        not decision["deduplicated"] and decision["initial_status"] == "queued"
        and not turn.get("paused_deferred") and not turn.get("pause_reason"))
    if wake:
        try:
            hub.wake_project(root)
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            pass
    return _single_result(row, pid, sid, iid, replayed, turn)


def consume_one_session_intent(ledger_path: Path, *, project_id: str, requester_session_id: str,
                               intent_id: str, intent_digest: str, project_resolver,
                               live_revision_fn, hub=None, state_dir: Path | None = None,
                               now_ts: float | int | None = None, executor_selector=None) -> dict:
    values = (project_id, requester_session_id, intent_id, intent_digest)
    if any(not isinstance(v, str) or not v.strip() or "\r" in v or "\n" in v for v in values):
        _single_error("invalid_request", 400)
    pid, sid, iid, digest = (v.strip() for v in values)
    if hub is None:
        _single_error("scheduler_hub_unavailable", 503)
    target = _resolve_target(project_resolver, pid)
    if target is None or not _hub_matches(hub, target[0], pid):
        _single_error("intent_not_found", 404)
    root, _ = target
    path, stamp = Path(ledger_path), _stamp(now_ts)
    row, replayed = _single_phase_one(path, pid, sid, iid, digest, stamp)
    if row["status"] in _SINGLE_TERMINAL:
        return _single_finish(row, root=root, pid=pid, sid=sid, iid=iid, replayed=replayed,
                              stamp=stamp, state_dir=state_dir, hub=hub)
    selector = executor_selector or _default_selector
    staged = (str(row.get("permission_set") or "").strip().lower() == "readonly"
              and not row.get("rotation_id") and not row.get("target_session_id"))
    decide = _single_readonly_decision if staged else _decide_intent
    decision = decide(row, project_resolver=project_resolver, live_revision_fn=live_revision_fn,
                      hub=hub, selector=selector, stamp=stamp, state_dir=state_dir)
    final, committed, conflict, referenced = _single_commit(path, pid, sid, iid, digest, decision, stamp)
    divergent = decision["action"] == "enqueued" and not committed and (
        final is None or final.get("status") != "enqueued" or
        str(final.get("enqueued_turn_id") or "").strip() != str(decision.get("turn_id") or "").strip())
    if conflict or divergent:
        if decision["action"] == "enqueued":
            _single_cancel_orphan(path, decision, pid, iid, stamp, state_dir, referenced)
        _single_error("intent_state_changed")
    return _single_finish(final, root=root, pid=pid, sid=sid, iid=iid, replayed=not committed,
                          stamp=stamp, state_dir=state_dir, hub=hub, decision=decision, staged=staged)
