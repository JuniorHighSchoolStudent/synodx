"""Layer 4: deterministic semantic checkpoint producer for terminal turns.

This module only reads Layer 2/3 contracts and the plan anchor ledger through
Layer 3 ``paths.resolve_project_runtime_dir``; it never imports Layer 5/6.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path

from .layered_config_manager import load_effective_config
from .paths import resolve_project_runtime_dir
from .store_semantic_checkpoints import (
    list_semantic_checkpoints,
    read_execution_anchor,
    record_semantic_checkpoint,
)
from .store_session_thread_ledger import load_session_ledger

_TERMINAL_TURN_STATES = frozenset(
    {"completed", "failed", "cancelled", "timed_out"})
_FAILED_TURN_STATES = frozenset({"failed", "timed_out"})
_MAX_FINGERPRINT_CHARS = 64
_PLAN_LEDGER_FILENAME = "plan-cross-review-ledger.json"
_SESSION_LEDGER_FILENAME = "session-ledger.json"


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _canonical_digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rotation_policy_enabled(bridge) -> bool:
    root = getattr(bridge, "_root", None)
    if root is None:
        return False
    paths = getattr(bridge, "_config_paths", None)
    paths = paths if isinstance(paths, dict) else {}
    try:
        view = load_effective_config(root, **paths)
    except Exception:
        return False
    effective = view.get("effective") if isinstance(view, dict) else None
    if not isinstance(effective, dict):
        return False
    policy = effective.get("session_rotation_policy")
    return isinstance(policy, dict) and policy.get("enabled") is True


def _session_ledger_path(root) -> Path:
    base = Path(root)
    candidates: list[Path] = []
    try:
        candidates.append(
            resolve_project_runtime_dir(base) / _SESSION_LEDGER_FILENAME)
    except (OSError, ValueError):
        pass
    candidates.append(base / ".synodx" / _SESSION_LEDGER_FILENAME)
    candidates.append(base / "coordination" / ".runtime" / _SESSION_LEDGER_FILENAME)
    candidates.append(base / _SESSION_LEDGER_FILENAME)
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def _read_session_record(root, session_id: str) -> dict | None:
    try:
        ledger = load_session_ledger(_session_ledger_path(root))
    except Exception:
        return None
    sessions = ledger.get("sessions") if isinstance(ledger, dict) else None
    if not isinstance(sessions, dict):
        return None
    record = sessions.get(session_id)
    return record if isinstance(record, dict) else None


def _resolve_anchor_id(saved_turn: dict,
                       session_record: dict | None) -> str | None:
    if isinstance(session_record, dict):
        anchored = _text(session_record.get("anchor_id"))
        if anchored is not None:
            return anchored
    return _text(saved_turn.get("anchor_id"))


def _turn_timestamp(saved_turn: dict) -> int | None:
    for key in ("finished_at", "updated_at"):
        value = saved_turn.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _checkpoint_id(anchor_id: str, session_id: str, turn_id: str,
                   attempt_id: str) -> str:
    seed = json.dumps(
        {"anchor_id": anchor_id, "session_id": session_id,
         "turn_id": turn_id, "attempt_id": attempt_id},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "cp-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _existing_checkpoint(checkpoints: list[dict],
                         checkpoint_id: str) -> dict | None:
    for item in checkpoints:
        if isinstance(item, dict) and item.get("checkpoint_id") == checkpoint_id:
            return copy.deepcopy(item)
    return None


def _plan_ledger_path(root) -> Path:
    base = Path(root)
    try:
        primary = resolve_project_runtime_dir(base) / _PLAN_LEDGER_FILENAME
    except (OSError, ValueError):
        primary = base / ".synodx" / _PLAN_LEDGER_FILENAME
    fallback = base / ".synodx" / _PLAN_LEDGER_FILENAME
    if primary.is_file():
        return primary
    if fallback.is_file():
        return fallback
    return primary


def _read_plan_ledger(root) -> dict | None:
    path = _plan_ledger_path(root)
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
        ledger = json.loads(raw)
    except (OSError, UnicodeError, ValueError, TypeError):
        return None
    return ledger if isinstance(ledger, dict) else None


def _criteria_list(value: object) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    out: list[str] = []
    for item in value:
        text = _text(item)
        if text is None:
            return None
        out.append(text)
    return out


def _plan_digest_candidates(plan: dict, plan_anchor: dict | None) -> list[str]:
    digests: list[str] = []
    if isinstance(plan_anchor, dict):
        digests.append(_canonical_digest(plan_anchor))
    for source in (plan_anchor, plan):
        if not isinstance(source, dict):
            continue
        for key in ("plan_anchor_digest", "anchor_digest"):
            extra = _text(source.get(key))
            if extra is not None:
                digests.append(extra)
    for source in (plan_anchor, plan):
        if not isinstance(source, dict):
            continue
        source_plan_id = _text(source.get("plan_id"))
        plan_sha = _text(source.get("plan_sha256"))
        if source_plan_id is not None and plan_sha is not None:
            digests.append(_canonical_digest(
                {"plan_id": source_plan_id, "plan_sha256": plan_sha}))
    if plan_anchor is None and _text(plan.get("plan_sha256")) is not None:
        digests.append(_canonical_digest(plan))
    return digests


def _plan_acceptance_criteria(root, anchor: dict) -> list[str] | None:
    plan_id = _text(anchor.get("plan_id"))
    digest = _text(anchor.get("plan_anchor_digest"))
    if plan_id is None or digest is None:
        return None
    ledger = _read_plan_ledger(root)
    if ledger is None:
        return None
    plans = ledger.get("plans")
    if not isinstance(plans, dict):
        return None
    plan = plans.get(plan_id)
    if not isinstance(plan, dict):
        return None
    plan_anchor = plan.get("anchor")
    if not isinstance(plan_anchor, dict):
        plan_anchor = None
    if digest not in _plan_digest_candidates(plan, plan_anchor):
        return None
    for source in (plan_anchor, plan):
        if isinstance(source, dict) and _text(source.get("plan_id")) not in (
                None, plan_id):
            return None
    if plan_anchor is not None and "acceptance_criteria" in plan_anchor:
        criteria = plan_anchor.get("acceptance_criteria")
    else:
        criteria = plan.get("acceptance_criteria")
    return _criteria_list(criteria)


def _satisfied_names(satisfied: object) -> set[str]:
    names: set[str] = set()
    if not isinstance(satisfied, list):
        return names
    for item in satisfied:
        if isinstance(item, dict):
            text = _text(item.get("criterion"))
        else:
            text = _text(item)
        if text is not None:
            names.add(text)
    return names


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
            capture_output=True, text=True, timeout=10, check=False)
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
