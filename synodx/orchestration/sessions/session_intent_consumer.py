"""Layer 4: S3 `start-intent` 跨账本消费器与薄守护（严格三阶段无嵌套锁）。"""

from __future__ import annotations

import threading
import re
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_turn_approval import (
    build_rotation_reference,
    deterministic_turn_id,
)
from synodx.orchestration.mobile.mobile_task_turn_store import (
    TaskTurnError,
    get_task_turn,
    resolve_turn_store_dir,
    _read_turn,
    _turn_path,
    cancel_task_turn,
    turn_dir_lock,
)
from synodx.orchestration.sessions.session_thread_handoff import INTENT_ALLOWED_PERMISSIONS
from synodx.orchestration.sessions.session_intent_reconcile import (
    reconcile_committed_staged_intents,
    release_committed_staged_turn as _release_committed_staged_turn,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json

from synodx.orchestration.sessions.session_intent_validation import (
    CONSUME_SCHEMA,
    IntentConsumerError,
    _create_intent_turn,
    _default_selector,
    _hub_matches,
    _intent_binding,
    _reject,
    _resolve_target,
    _stamp,
)
from synodx.orchestration.sessions.session_intent_handlers import (
    _commit_decisions,
    _decide_intent,
    _observe_gate,
    _phase_one,
    enqueue_rotation_turn,
)

from synodx.orchestration.sessions import (
    session_intent_validation as _session_intent_validation,
    session_intent_handlers as _session_intent_handlers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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
    confirmed = _commit_decisions(path, decisions, stamp) or []
    confirmed_ids = {str(r["intent_id"]) for r in confirmed}
    for row in confirmed:
        try:
            _turn, should_wake = _release_committed_staged_turn(
                row["root"],
                expected_turn_id=str(row["enqueued_turn_id"]),
                expected_project_id=str(row["project_id"]),
                expected_intent_id=str(row["intent_id"]),
                stamp=stamp,
                state_dir=state_dir,
            )
            if should_wake:
                hub.wake_project(row["root"])
        except (IntentConsumerError, TaskTurnError, OSError, ValueError, TypeError, AttributeError, RuntimeError):
            continue
    enqueued = [{"intent_id": r["intent_id"], "turn_id": r["turn_id"], "project_id": r["project_id"],
                 "initial_status": r["initial_status"], "deduplicated": r["deduplicated"]}
                for r in decisions if r["action"] == "enqueued" and str(r["intent_id"]) in confirmed_ids]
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
        return _release_committed_staged_turn(
            root, expected_turn_id=tid, expected_project_id=pid,
            expected_intent_id=iid, stamp=stamp, state_dir=state_dir)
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


install_facade_bridge(__name__, (_session_intent_validation, _session_intent_handlers))
