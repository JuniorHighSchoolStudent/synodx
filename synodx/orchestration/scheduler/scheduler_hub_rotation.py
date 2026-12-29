"""Layer 4: proactive session-rotation and reconcile mixin for the scheduler hub.

The mixin only uses hub state passed through ``self`` plus helpers from
``scheduler_hub_helpers``; it never imports back into the hub module.
"""

from __future__ import annotations

import copy
import math
import time
from types import MappingProxyType

from synodx.orchestration.mobile.mobile_task_turn_store import ACTIVE_TURN_STATES, TERMINAL_TURN_STATES, resolve_turn_store_dir, scan_task_turns_strict
from synodx.policy.lifecycle.semantic_checkpoint_policy import _normalize_recent_failed_fingerprints, evaluate_convergence
from synodx.orchestration.sessions.session_rotation_coordinator import SessionRotationError, _derive_rotation_id, _drain_conflict, _verify_injected_stop_proof, plan_and_commit_proactive_rotation, reconcile_pending_rotations
from synodx.policy.lifecycle.session_rotation_policy import evaluate_rotation_trigger, normalize_session_rotation_policy
from synodx.orchestration.sessions.session_thread_handoff import INTENT_ALLOWED_PERMISSIONS
from synodx.storage.store.store import resolve_project_store
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, list_pending_rotation_intents, list_semantic_checkpoints, read_execution_anchor, read_rotation_intent, sync_rotation_activation
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger, locked_session_ledger
from synodx.orchestration.scheduler.scheduler_hub_helpers import _LEDGER_IDENTITY_ERROR_CODES, _TRANSIENT_ROTATION_LATCHES, _has_persisted_lease_files, _session_ledger_path


class SchedulerHubRotationMixin:
    def _latch_rotation_failure(self, project_id: str, code: str) -> None:
        with self._lock:
            current = self._latched.get(project_id)
            if not current or current in _TRANSIENT_ROTATION_LATCHES:
                self._latched[project_id] = str(code)

    def _clear_rotation_latch(self, project_id: str) -> None:
        with self._lock:
            if self._latched.get(project_id) in _TRANSIENT_ROTATION_LATCHES:
                self._latched.pop(project_id, None)

    def _reconcile_project_rotations(self) -> None:
        for project in self._projects.values():
            try:
                store = resolve_project_store(project.root)
                if not store.db_path.is_file():
                    self._clear_rotation_latch(project.project_id)
                    continue
                head_fn = self._revision_fn
                current_head = head_fn(project.root) if callable(head_fn) else None
                results = reconcile_pending_rotations(
                    project.root, _session_ledger_path(project.root),
                    current_head=current_head,
                    current_lease_epoch=self._project_lease_epoch(project))
                if any(isinstance(item, dict) and item.get("error") for item in results):
                    self._latch_rotation_failure(
                        project.project_id, "session_rotation_reconcile_failed")
                    continue
            except SessionRotationError as error:
                if error.code in _LEDGER_IDENTITY_ERROR_CODES:
                    self._latch_rotation_failure(
                        project.project_id, "session_rotation_ledger_unverifiable")
                else:
                    self._latch_rotation_failure(
                        project.project_id, "session_rotation_reconcile_failed")
            except (ProjectSemanticStoreError, OSError, ValueError):
                self._latch_rotation_failure(
                    project.project_id, "session_rotation_reconcile_failed")
            else:
                self._clear_rotation_latch(project.project_id)

    def rotation_decision(self, project_id: str) -> dict | None:
        with self._lock:
            if project_id not in self._projects:
                return None
            return copy.deepcopy(self._rotation_decisions.get(project_id))

    def _rotation_decide(self, project_id, status, *, session_id=None, reason=None,
                         reasons=None, rotation_id=None, new_session_id=None,
                         failures=0, next_retry_at=None):
        self._rotation_decisions[project_id] = {
            "status": status, "project_id": project_id, "session_id": session_id,
            "reason": reason, "reasons": list(reasons or []),
            "rotation_id": rotation_id, "new_session_id": new_session_id,
            "failures": failures, "next_retry_at": next_retry_at,
        }

    def _context_ratio(self, turn):
        if not callable(self._context_window_resolver):
            return None
        try:
            window = self._context_window_resolver(turn)
            usage = turn.get("token_usage")
            if type(window) is not int or window <= 0 or not isinstance(usage, dict):
                return None
            if usage.get("usage_source") != "runtime_reported":
                return None
            for key in ("total_tokens", "input_tokens"):
                value = usage.get(key)
                if type(value) in (int, float) and value >= 0 and math.isfinite(value):
                    return float(value) / float(window)
        except (TypeError, ValueError, OverflowError):
            return None
        except Exception:
            return None
        return None

    def _request_bytes(self, turn):
        if not isinstance(turn, dict):
            return None
        for src in (turn, turn.get("token_usage") if isinstance(turn.get("token_usage"), dict) else {}):
            for key in ("request_bytes", "payload_bytes"):
                val = src.get(key)
                if type(val) in (int, float) and val >= 0 and math.isfinite(val):
                    return float(val)
        return None

    def _rotation_session(self, project, checkpoint):
        session_id = checkpoint.get("session_id")
        ledger_path = _session_ledger_path(project.root)
        if not ledger_path.is_file():
            return None, "missing_evidence", "session_ledger_missing"
        with locked_session_ledger(ledger_path):
            ledger = load_session_ledger(ledger_path)
            session = ledger["sessions"].get(session_id)
            if not session or session.get("project_id") != project.project_id:
                return None, "missing_evidence", "session_missing"
            if session.get("anchor_id") and session["anchor_id"] != checkpoint.get("anchor_id"):
                return None, "missing_evidence", "session_anchor_mismatch"
            if session.get("status") == "superseded" or session.get("superseded_by"):
                return None, "already_rotated", "session_superseded"
            if session.get("status") != "active":
                return None, "idle", "session_inactive"
            conflict = _drain_conflict(ledger, session_id, int(time.time()))
            if conflict:
                return None, "idle", conflict
            return dict(session), None, None

    def _rotation_turns(self, project, session_id):
        rows, corrupt = scan_task_turns_strict(project.root, state_dir=self._state_dir)
        if corrupt:
            return None, None, "turn_store_corrupt"
        rows = [row for row in rows if row.get("session_id") == session_id]
        if any(row.get("status") in ACTIVE_TURN_STATES for row in rows):
            return rows, None, "active_turn"
        terminal = next((row for row in rows if row.get("status") in TERMINAL_TURN_STATES), None)
        attempt = terminal.get("attempt_id") if terminal else None
        if (not terminal or terminal.get("process_spawned") is not True
                or not isinstance(attempt, str) or not attempt.strip()):
            return rows, None, "terminal_turn_evidence_missing"
        return rows, terminal, None

    def _prepare_rotation_project(self, project, cfg):
        pid = project.project_id
        policy = normalize_session_rotation_policy(cfg.get("session_rotation_policy"))
        activation = sync_rotation_activation(project.root, pid, enabled=policy["enabled"])
        if activation["status"] != "eligible":
            self._rotation_decide(pid, activation["status"], reason=activation.get("reason"))
            return None
        if not callable(self._stop_proof_fn):
            self._rotation_decide(pid, "missing_evidence", reason="stop_proof_unavailable")
            return None
        if self._busy.get(pid) or self._latched.get(pid):
            self._rotation_decide(pid, "idle", reason="project_busy_or_latched")
            return None
        if list_pending_rotation_intents(project.root):
            self._rotation_decide(pid, "already_rotated", reason="rotation_pending")
            return None
        checkpoints = list_semantic_checkpoints(project.root)
        available = checkpoints[activation["baseline_count"]:]
        if not available:
            self._rotation_decide(pid, "idle", reason="no_post_activation_checkpoint")
            return None
        return self._prepare_rotation_checkpoint(project, policy, checkpoints, available[-1])

    def _prepare_rotation_checkpoint(self, project, policy, checkpoints, checkpoint):
        pid, sid = project.project_id, checkpoint.get("session_id")
        session, status, reason = self._rotation_session(project, checkpoint)
        if status:
            self._rotation_decide(pid, status, session_id=sid, reason=reason)
            return None
        failure = self._rotation_failures.get((pid, sid), {})
        count, retry = failure.get("failures", 0), failure.get("next_retry_at")
        if count >= 5 or (retry is not None and time.time() < retry):
            self._rotation_decide(pid, "ineligible" if count >= 5 else "backoff",
                                  session_id=sid, reason=failure.get("reason"),
                                  failures=count, next_retry_at=retry)
            return None
        rows, turn, error = self._rotation_turns(project, sid)
        if error:
            self._rotation_decide(pid, "idle" if error == "active_turn" else "missing_evidence",
                                  session_id=sid, reason=error)
            return None
        return self._rotation_candidate(project, policy, checkpoints, checkpoint, session, rows, turn)

    def _rotation_candidate(self, project, policy, checkpoints, cp, session, rows, turn):
        pid, sid, aid = project.project_id, cp.get("session_id"), cp.get("anchor_id")
        anchor = read_execution_anchor(project.root, aid)
        if not anchor or anchor.get("project_id") != pid:
            self._rotation_decide(pid, "missing_evidence", session_id=sid, reason="anchor_missing")
            return None
        window = [item for item in checkpoints if item.get("anchor_id") == aid and item.get("session_id") == sid]
        convergence = evaluate_convergence(window, expected_anchor_digest=anchor["execution_anchor_digest"],
                                           stall_threshold=policy["stall_convergence_threshold"])
        boundary = turn.get("stage_boundary_reached") is True
        if not (cp.get("open_gaps") or cp.get("open_findings") or boundary):
            self._rotation_decide(pid, "idle", session_id=sid, reason="no_open_work")
            return None
        starts = [r.get("started_at") for r in rows if type(r.get("started_at")) in (int, float)]
        metrics = {"status": "active", "turns": len(rows), "stage_boundary_reached": boundary,
                   "wall_sec": max(0, time.time() - min(starts)) if starts else None,
                   "context_ratio": self._context_ratio(turn),
                   "request_bytes": self._request_bytes(turn)}
        trigger = evaluate_rotation_trigger(metrics, convergence, policy)
        if not trigger["should_rotate"]:
            self._rotation_decide(pid, "idle", session_id=sid, reason="trigger_not_met")
            return None
        head = self._revision_fn(project.root) if callable(self._revision_fn) else cp.get("workspace_head")
        if not head or head != cp.get("workspace_head"):
            self._rotation_decide(pid, "missing_evidence", session_id=sid, reason="head_drift")
            return None
        lease = self._project_lease_epoch(project)
        turns_dir = resolve_turn_store_dir(project.root, self._state_dir)
        require_lease = self._distributed_lease or _has_persisted_lease_files(turns_dir)
        if (require_lease and type(lease) is not int) or (
                not require_lease and lease is not None and type(lease) is not int):
            self._rotation_decide(pid, "missing_evidence", session_id=sid, reason="launch_identity_missing")
            return None
        raw_worktree = turn.get("worktree_path")
        if raw_worktree is None:
            worktree = str(project.root)
        elif isinstance(raw_worktree, str) and raw_worktree.strip():
            worktree = raw_worktree
        else:
            self._rotation_decide(pid, "missing_evidence", session_id=sid, reason="launch_identity_missing")
            return None
        return {"project_id": pid, "project_root": project.root, "session_id": sid,
                "anchor_id": aid, "checkpoint_id": cp["checkpoint_id"], "checkpoint": cp,
                "expected_head": head, "lease_epoch": lease, "worktree_path": worktree,
                "attempt_id": turn["attempt_id"],
                "permission_set": session["permission_set"] if session["permission_set"] in INTENT_ALLOWED_PERMISSIONS else "readonly",
                "reasons": trigger["reasons"]}

    def _prepare_auto_rotations_phase_a(self, primary_cfg):
        candidates = []
        for project in self._projects.values():
            try:
                cfg = primary_cfg if self._is_primary(project) else self._effective(project.project_id)
                if cfg is None:
                    raise ValueError("project_config_unavailable")
                candidate = self._prepare_rotation_project(project, cfg)
                if candidate:
                    frozen = {key: value for key, value in candidate.items() if key != "checkpoint"}
                    frozen["reasons"] = tuple(frozen["reasons"])
                    candidates.append(MappingProxyType(frozen))
            except (ValueError, OSError, KeyError, TypeError) as error:
                self._rotation_decide(project.project_id, "ineligible", reason=getattr(error, "code", str(error)))
        return candidates

    def _rotation_proof(self, snap):
        try:
            return self._stop_proof_fn(snap["project_root"], snap["attempt_id"],
                expected_lease_epoch=snap["lease_epoch"], expected_worktree=snap["worktree_path"], terminate=False)
        except Exception:
            return None

    def _rotation_commit(self, snap, proof):
        pid, sid = snap["project_id"], snap["session_id"]
        project = self._projects.get(pid)
        if (project is None or project.root != snap["project_root"]
                or self._busy.get(pid) or self._latched.get(pid)):
            self._rotation_decide(pid, "idle", session_id=sid, reason="project_changed")
            return
        try:
            cfg = self._effective(pid)
            current = self._prepare_rotation_project(project, cfg) if cfg is not None else None
            fields = ("session_id", "checkpoint_id", "expected_head", "lease_epoch", "attempt_id", "worktree_path", "permission_set")
            if not current or any(current[key] != snap[key] for key in fields):
                if current:
                    self._rotation_decide(pid, "missing_evidence", session_id=sid, reason="snapshot_changed")
                return
            if self._stop_event.is_set():
                return
            if (not isinstance(proof, dict)
                    or proof.get("qualified_stop_proven") is not True
                    or proof.get("reason") == "launch_record_missing"
                    or not _verify_injected_stop_proof(
                        proof, expected_attempt_id=snap["attempt_id"],
                        expected_lease_epoch=snap["lease_epoch"],
                        expected_worktree=snap["worktree_path"],
                        expected_session_id=sid)):
                self._rotation_stop_failed(snap, proof)
                return
            self._rotation_commit_proven(project, {**current, "reasons": snap["reasons"]}, proof)
        except (ValueError, OSError, KeyError, TypeError) as error:
            self._rotation_decide(pid, "ineligible", session_id=sid, reason=getattr(error, "code", str(error)))

    def _rotation_stop_failed(self, snap, proof):
        pid, sid = snap["project_id"], snap["session_id"]
        reason = "launch_record_missing" if isinstance(proof, dict) and proof.get("reason") == "launch_record_missing" else "stop_not_proven"
        key = (pid, sid)
        failures = self._rotation_failures.get(key, {}).get("failures", 0) + 1
        retry = time.time() + min(4.0, float(2 ** (failures - 1))) if failures < 5 else None
        self._rotation_failures[key] = {"failures": failures, "next_retry_at": retry, "reason": reason}
        self._rotation_decide(pid, "ineligible" if failures >= 5 else "stop_unproven",
                              session_id=sid, reason=reason, failures=failures, next_retry_at=retry)

    def _rotation_commit_proven(self, project, snap, proof):
        pid, sid, aid = snap["project_id"], snap["session_id"], snap["anchor_id"]
        history = list_semantic_checkpoints(project.root, anchor_id=aid)
        fingerprints = _normalize_recent_failed_fingerprints(
            [fp for cp in history for fp in cp.get("failed_fingerprints", [])])
        nonce = self._rotation_retry_nonce(project.root, snap, fingerprints)
        commit_fn = getattr(self, "_rotation_commit_fn", plan_and_commit_proactive_rotation)
        result = commit_fn(
            project.root, _session_ledger_path(project.root), sid, aid, snap["checkpoint"], proof,
            snap["permission_set"], snap["expected_head"], snap["worktree_path"],
            lease_epoch=snap["lease_epoch"], recent_failed_fingerprints=fingerprints,
            require_drained_messages=True, retry_nonce=nonce, expected_attempt_id=snap["attempt_id"])
        if result.get("stage") == "aborted_conflict":
            reason = (result.get("metadata") or {}).get("conflict_reason") or result.get("reason")
            self._rotation_decide(pid, "idle", session_id=sid, reason=reason)
            return
        if result.get("stage") != "completed":
            self._rotation_decide(pid, "ineligible", session_id=sid, reason="rotation_not_completed")
            return
        self._rotation_failures.pop((pid, sid), None)
        self._rotation_decide(pid, "rotated", session_id=sid, reasons=snap["reasons"],
                              rotation_id=result.get("rotation_id"), new_session_id=result.get("new_session_id"))

    def _rotation_retry_nonce(self, root, snap, fingerprints):
        seed = {"old_session_id": snap["session_id"], "anchor_id": snap["anchor_id"],
                "checkpoint_id": snap["checkpoint_id"], "expected_head": snap["expected_head"],
                "worktree_path": snap["worktree_path"], "lease_epoch": snap["lease_epoch"],
                "new_permission_set": snap["permission_set"],
                "recent_fingerprints_digest": canonical_digest(fingerprints)}
        nonce = 0
        while True:
            rid = _derive_rotation_id(None, **seed, retry_nonce=nonce)
            intent = read_rotation_intent(root, rid)
            metadata = intent.get("metadata") if isinstance(intent, dict) else None
            if (not isinstance(intent, dict) or intent.get("stage") != "aborted_conflict"
                    or not isinstance(metadata, dict) or metadata.get("conflict_reason") not in
                    ("undelivered_messages_pending", "pending_start_intents")):
                return nonce
            nonce += 1
