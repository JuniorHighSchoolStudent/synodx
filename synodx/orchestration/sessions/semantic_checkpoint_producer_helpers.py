"""Extracted submodule ``semantic_checkpoint_producer_helpers`` from ``semantic_checkpoint_producer.py``."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from synodx.orchestration.mobile.mobile_task_turn_store import (
    CHECKPOINT_TERMINAL_TURN_STATES as _TERMINAL_TURN_STATES,
    FAILED_TURN_STATES as _FAILED_TURN_STATES,
)
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_session_thread_ledger import load_session_ledger


# Turn terminal/failed states imported from mobile_task_turn_store SSOT above.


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
