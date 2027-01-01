"""Layer 4: deterministic semantic checkpoint producer for terminal turns.

This module only reads Layer 2/3 contracts and the plan anchor ledger through
Layer 3 ``paths.resolve_project_runtime_dir``; it never imports Layer 5/6.
"""

from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.storage.ledgers.store_semantic_checkpoints import (
    list_semantic_checkpoints,
    read_execution_anchor,
    record_semantic_checkpoint,
)

from synodx.orchestration.sessions.semantic_checkpoint_producer_helpers import (
    _FAILED_TURN_STATES,
    _MAX_FINGERPRINT_CHARS,
    _TERMINAL_TURN_STATES,
    _checkpoint_id,
    _existing_checkpoint,
    _plan_acceptance_criteria,
    _read_session_record,
    _resolve_anchor_id,
    _rotation_policy_enabled,
    _satisfied_names,
    _text,
    _turn_timestamp,
)

from synodx.orchestration.sessions import (
    semantic_checkpoint_producer_helpers as _semantic_checkpoint_producer_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _open_gaps(criteria: list[str] | None, predecessor: dict | None,
               satisfied_names: set[str]) -> list:
    if criteria is not None:
        return [item for item in criteria if item not in satisfied_names]
    if isinstance(predecessor, dict):
        gaps = predecessor.get("open_gaps")
        if isinstance(gaps, list):
            return copy.deepcopy(gaps)
    return ["plan_criteria_unverified"]


def _turn_failed_fingerprints(saved_turn: dict) -> list[str]:
    status = _text(saved_turn.get("status"))
    if status not in _FAILED_TURN_STATES:
        return []
    parts: list[str] = []
    for key in ("error_code", "failure_reason"):
        text = _text(saved_turn.get(key))
        if text is not None and text not in parts:
            parts.append(text)
    if not parts:
        exit_code = saved_turn.get("exit_code")
        if exit_code is not None and not isinstance(exit_code, bool):
            parts.append(f"exit_{exit_code}")
    if not parts:
        parts.append(status or "failed")
    fingerprint = (status + ":" + ":".join(parts)).strip()
    return [fingerprint[:_MAX_FINGERPRINT_CHARS]]


def _normalize_worktree(bridge, saved_turn: dict) -> str | None:
    raw = saved_turn.get("worktree_path")
    if not isinstance(raw, str) or not raw.strip():
        raw = getattr(bridge, "_root", None)
    if raw is None:
        return None
    try:
        text = os.fspath(raw)
    except TypeError:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        resolved = Path(text).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        resolved = Path(os.path.abspath(text))
    return os.path.normcase(os.fspath(resolved))


def _git_head(worktree: str | None) -> str | None:
    if worktree is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=runtime_timeout("GIT_INSPECT"), check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    head = (proc.stdout or "").strip()
    if len(head) != 40 or any(
            char not in "0123456789abcdefABCDEF" for char in head):
        return None
    return head


def _project_matches(bridge, saved_turn: dict, session_record: dict | None,
                     anchor: dict) -> bool:
    del bridge
    expected = None
    for candidate in (
            saved_turn.get("project_id"),
            session_record.get("project_id")
            if isinstance(session_record, dict) else None):
        text = _text(candidate)
        if text is not None:
            expected = text
            break
    if expected is None:
        return True
    return _text(anchor.get("project_id")) == expected


def _latest_predecessor(checkpoints: list[dict],
                        anchor_id: str) -> dict | None:
    latest = None
    for item in checkpoints:
        if isinstance(item, dict) and item.get("anchor_id") == anchor_id:
            latest = item
    return copy.deepcopy(latest) if isinstance(latest, dict) else None


def _compose_checkpoint(root, anchor: dict, saved_turn: dict, *,
                        session_id: str, checkpoint_id: str, verified_at: int,
                        predecessor: dict | None, workspace_head: str) -> dict:
    criteria = _plan_acceptance_criteria(root, anchor)
    raw_satisfied = (predecessor.get("satisfied_criteria")
                     if isinstance(predecessor, dict) else None)
    satisfied = (copy.deepcopy(raw_satisfied)
                 if isinstance(raw_satisfied, list) else [])
    raw_findings = (predecessor.get("open_findings")
                    if isinstance(predecessor, dict) else None)
    open_findings = (copy.deepcopy(raw_findings)
                     if isinstance(raw_findings, list) else [])
    action = (copy.deepcopy(predecessor.get("next_recommended_action"))
              if isinstance(predecessor, dict) else None)
    return {
        "checkpoint_id": checkpoint_id,
        "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "session_id": session_id,
        "workspace_head": workspace_head,
        "verified_at": verified_at,
        "satisfied_criteria": satisfied,
        "open_gaps": _open_gaps(criteria, predecessor,
                                _satisfied_names(satisfied)),
        "open_findings": open_findings,
        "failed_fingerprints": _turn_failed_fingerprints(saved_turn),
        "next_recommended_action": action,
        "roster_utilization": {},
        "supersedes_checkpoint_id": None,
    }


def _maybe_record_turn_checkpoint(bridge, saved_turn: dict) -> dict | None:
    if saved_turn.get("status") not in _TERMINAL_TURN_STATES:
        return None
    root = getattr(bridge, "_root", None)
    if root is None or not _rotation_policy_enabled(bridge):
        return None
    session_id = _text(saved_turn.get("session_id"))
    if session_id is None:
        return None
    session_record = _read_session_record(root, session_id)
    anchor_id = _resolve_anchor_id(saved_turn, session_record)
    if anchor_id is None:
        return None
    verified_at = _turn_timestamp(saved_turn)
    if verified_at is None:
        return None
    turn_id = _text(saved_turn.get("turn_id")) or ""
    attempt_id = _text(saved_turn.get("attempt_id")) or ""
    checkpoint_id = _checkpoint_id(anchor_id, session_id, turn_id, attempt_id)
    anchor = read_execution_anchor(root, anchor_id)
    checkpoints = list_semantic_checkpoints(root)
    existing = _existing_checkpoint(checkpoints, checkpoint_id)
    if existing is not None and anchor is not None:
        if (existing.get("anchor_id") == anchor_id
                and existing.get("session_id") == session_id
                and existing.get("execution_anchor_digest")
                == anchor.get("execution_anchor_digest")):
            return existing
    if anchor is None:
        return None
    if (anchor.get("superseded_by") is not None
            or anchor.get("superseded") is True):
        return None
    if not _project_matches(bridge, saved_turn, session_record, anchor):
        return None
    predecessor = _latest_predecessor(checkpoints, anchor_id)
    workspace_head = _git_head(_normalize_worktree(bridge, saved_turn))
    if workspace_head is None:
        return None
    checkpoint = _compose_checkpoint(
        root, anchor, saved_turn, session_id=session_id,
        checkpoint_id=checkpoint_id, verified_at=verified_at,
        predecessor=predecessor, workspace_head=workspace_head)
    return record_semantic_checkpoint(root, checkpoint, auto_init=False)


def _emit_checkpoint_failure(bridge, saved_turn, error: Exception) -> None:
    turn = saved_turn if isinstance(saved_turn, dict) else {}
    payload = {
        "turn_id": _text(turn.get("turn_id")),
        "session_id": _text(turn.get("session_id")),
        "anchor_id": _text(turn.get("anchor_id")),
        "error_code": str(getattr(error, "code", None) or type(error).__name__),
        "message": str(error)[:200],
    }
    emit = getattr(bridge, "_emit", None)
    if not callable(emit):
        emit = getattr(bridge, "_event_sink", None)
    if not callable(emit):
        return
    try:
        emit("checkpoint_record_failed", payload)
    except Exception:
        return


def maybe_record_turn_checkpoint(bridge, saved_turn) -> dict | None:
    """Deterministically record one terminal turn checkpoint or skip safely."""
    if not isinstance(saved_turn, dict):
        return None
    try:
        return _maybe_record_turn_checkpoint(bridge, saved_turn)
    except Exception as error:
        _emit_checkpoint_failure(bridge, saved_turn, error)
        return None


install_facade_bridge(__name__, (_semantic_checkpoint_producer_helpers,))
