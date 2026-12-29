"""Extracted submodule ``semantic_checkpoint_validation`` from ``semantic_checkpoint_policy.py``."""

from __future__ import annotations

import copy
import hashlib
import json
import re


EXECUTION_ANCHOR_SCHEMA = "execution-anchor/1"


SEMANTIC_CHECKPOINT_SCHEMA = "semantic-checkpoint/1"


ROTATION_INTENT_SCHEMA = "rotation-intent/1"


MAX_HANDOFF_ENVELOPE_BYTES = 4096


MAX_HANDOFF_FAILED_FINGERPRINTS = 5


MAX_HANDOFF_FINGERPRINT_CHARS = 64


from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64


_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")


_ROSTER_DECLARERS = frozenset({"owner", "operator", "system"})


class SemanticCheckpointPolicyError(ValueError):
    """Policy validation failure with a stable machine-readable code."""

    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _fail(code: str, message: str | None = None) -> None:
    raise SemanticCheckpointPolicyError(code, message)


def _require_mapping(value: object, code: str) -> dict:
    if not isinstance(value, dict):
        _fail(code)
    return value


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(code)
    return value.strip()


def _require_optional_text(value: object, code: str):
    if value is None:
        return None
    return _require_text(value, code)


def _require_hex(value: object, pattern: re.Pattern, code: str) -> str:
    text = _require_text(value, code)
    if not pattern.fullmatch(text):
        _fail(code)
    return text


def _require_text_list(value: object, code: str) -> list[str]:
    if not isinstance(value, list):
        _fail(code)
    out = []
    for item in value:
        out.append(_require_text(item, code))
    return out


def _require_loose_items(value: object, code: str) -> list:
    if not isinstance(value, list):
        _fail(code)
    out = []
    for item in value:
        if isinstance(item, str):
            out.append(_require_text(item, code))
        elif isinstance(item, dict):
            out.append(copy.deepcopy(item))
        else:
            _fail(code)
    return out


def _normalize_roster_intent(value: object, code: str) -> dict:
    raw = _require_mapping(value, code)
    declared_by = raw.get("declared_by")
    if declared_by not in _ROSTER_DECLARERS:
        _fail(code)
    profiles_raw = raw.get("preferred_profiles", [])
    if not isinstance(profiles_raw, list):
        _fail(code)
    profiles = [_require_text(item, code) for item in profiles_raw]
    cost_preference = raw.get("cost_preference")
    if cost_preference is not None and not isinstance(cost_preference, str):
        _fail(code)
    notes = raw.get("notes")
    if notes is not None and not isinstance(notes, str):
        _fail(code)
    return {
        "declared_by": declared_by,
        "preferred_profiles": profiles,
        "cost_preference": cost_preference,
        "notes": notes,
    }


def _canonical_digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_execution_anchor(raw: dict) -> dict:
    """Validate and canonicalize an execution anchor with canonical digest."""
    anchor = _require_mapping(raw, "invalid_execution_anchor")
    if "schema" in anchor and anchor.get("schema") != EXECUTION_ANCHOR_SCHEMA:
        _fail("invalid_execution_anchor_schema")
    write_set = anchor.get("write_set")
    if not isinstance(write_set, list):
        _fail("invalid_execution_anchor_write_set")
    normalized_write_set = []
    for item in write_set:
        if not isinstance(item, str) or not item.strip():
            _fail("invalid_execution_anchor_write_set")
        normalized_write_set.append(item.strip())
    roster_intent = None
    if anchor.get("execution_roster_intent") is not None:
        roster_intent = _normalize_roster_intent(
            anchor.get("execution_roster_intent"),
            "invalid_execution_roster_intent")
    body = {
        "schema": EXECUTION_ANCHOR_SCHEMA,
        "anchor_id": _require_text(
            anchor.get("anchor_id"), "invalid_execution_anchor_anchor_id"),
        "project_id": _require_text(
            anchor.get("project_id"), "invalid_execution_anchor_project_id"),
        "plan_id": _require_text(
            anchor.get("plan_id"), "invalid_execution_anchor_plan_id"),
        "plan_sha256": _require_hex(
            anchor.get("plan_sha256"), _HEX64,
            "invalid_execution_anchor_plan_sha256"),
        "base_commit": _require_hex(
            anchor.get("base_commit"), _HEX40,
            "invalid_execution_anchor_base_commit"),
        "goal_digest": _require_text(
            anchor.get("goal_digest"), "invalid_execution_anchor_goal_digest"),
        "plan_anchor_digest": _require_text(
            anchor.get("plan_anchor_digest"),
            "invalid_execution_anchor_plan_anchor_digest"),
        "plan_receipt_digest": _require_text(
            anchor.get("plan_receipt_digest"),
            "invalid_execution_anchor_plan_receipt_digest"),
        "write_set": normalized_write_set,
        "execution_roster_intent": roster_intent,
        "superseded_by": _require_optional_text(
            anchor.get("superseded_by"),
            "invalid_execution_anchor_superseded_by"),
    }
    result = copy.deepcopy(body)
    result["execution_anchor_digest"] = _canonical_digest(body)
    return result


def _normalize_criteria(value: object) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        _fail("invalid_semantic_checkpoint_satisfied_criteria")
    out = []
    for item in value:
        if not isinstance(item, dict):
            _fail("invalid_semantic_checkpoint_satisfied_criteria")
        entry = copy.deepcopy(item)
        entry["criterion"] = _require_text(
            item.get("criterion"),
            "invalid_semantic_checkpoint_satisfied_criteria")
        entry["evidence_ref"] = _require_text(
            item.get("evidence_ref"),
            "invalid_semantic_checkpoint_satisfied_criteria")
        out.append(entry)
    return out


def _normalize_verified_at(value: object):
    if isinstance(value, bool):
        _fail("invalid_semantic_checkpoint_verified_at")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        return value
    _fail("invalid_semantic_checkpoint_verified_at")


def _normalize_action(value: object):
    if value is None:
        return None
    if isinstance(value, str):
        return _require_text(value, "invalid_semantic_checkpoint_action")
    if isinstance(value, (dict, list)):
        return copy.deepcopy(value)
    _fail("invalid_semantic_checkpoint_action")


def _normalize_roster_utilization(value: object):
    if value is None:
        return {}
    if not isinstance(value, (dict, list)):
        _fail("invalid_semantic_checkpoint_roster_utilization")
    return copy.deepcopy(value)
