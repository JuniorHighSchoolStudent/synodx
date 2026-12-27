"""Layer 2: pure execution anchor, semantic checkpoint and bounded handoff policy.

Stdlib only; no imports from layer >= 3.
"""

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

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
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


def normalize_semantic_checkpoint(raw: dict) -> dict:
    """Validate and canonicalize one semantic checkpoint."""
    item = _require_mapping(raw, "invalid_semantic_checkpoint")
    if "schema" in item and item.get("schema") != SEMANTIC_CHECKPOINT_SCHEMA:
        _fail("invalid_semantic_checkpoint_schema")
    return {
        "schema": SEMANTIC_CHECKPOINT_SCHEMA,
        "checkpoint_id": _require_text(
            item.get("checkpoint_id"), "invalid_semantic_checkpoint_id"),
        "anchor_id": _require_text(
            item.get("anchor_id"), "invalid_semantic_checkpoint_anchor_id"),
        "execution_anchor_digest": _require_text(
            item.get("execution_anchor_digest"),
            "invalid_semantic_checkpoint_execution_anchor_digest"),
        "session_id": _require_text(
            item.get("session_id"), "invalid_semantic_checkpoint_session_id"),
        "workspace_head": _require_text(
            item.get("workspace_head"), "invalid_semantic_checkpoint_workspace_head"),
        "verified_at": _normalize_verified_at(item.get("verified_at")),
        "satisfied_criteria": _normalize_criteria(item.get("satisfied_criteria")),
        "open_gaps": _require_loose_items(
            item.get("open_gaps", []), "invalid_semantic_checkpoint_open_gaps"),
        "open_findings": _require_loose_items(
            item.get("open_findings", []), "invalid_semantic_checkpoint_open_findings"),
        "failed_fingerprints": _require_loose_items(
            item.get("failed_fingerprints", []),
            "invalid_semantic_checkpoint_failed_fingerprints"),
        "next_recommended_action": _normalize_action(
            item.get("next_recommended_action")),
        "roster_utilization": _normalize_roster_utilization(
            item.get("roster_utilization")),
        "supersedes_checkpoint_id": _require_optional_text(
            item.get("supersedes_checkpoint_id"),
            "invalid_semantic_checkpoint_supersedes"),
    }


def _fingerprint_signature(value: object) -> str | None:
    if not isinstance(value, list) or not value:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _list_len(value: object) -> int:
    return len(value) if isinstance(value, list) else 0


def evaluate_convergence(checkpoints: list[dict], *,
                         expected_anchor_digest: str | None = None,
                         stall_threshold: int = 3) -> dict:
    """External observation only: drift, stall or progress from checkpoints."""
    if not isinstance(checkpoints, list):
        _fail("invalid_checkpoint_list")
    if expected_anchor_digest is not None:
        expected_anchor_digest = _require_text(
            expected_anchor_digest, "invalid_expected_anchor_digest")
    if (isinstance(stall_threshold, bool)
            or not isinstance(stall_threshold, int)
            or stall_threshold < 1):
        _fail("invalid_stall_threshold")
    drift = False
    stalled = False
    seen_fingerprints: set[str] = set()
    previous_metric = None
    non_decreasing_run = 0
    for checkpoint in checkpoints:
        record = _require_mapping(checkpoint, "invalid_checkpoint")
        if (expected_anchor_digest is not None
                and record.get("execution_anchor_digest") != expected_anchor_digest):
            drift = True
        signature = _fingerprint_signature(record.get("failed_fingerprints"))
        if signature is not None:
            if signature in seen_fingerprints:
                stalled = True
            seen_fingerprints.add(signature)
        metric = (_list_len(record.get("open_gaps"))
                  + _list_len(record.get("open_findings")))
        if previous_metric is not None and metric >= previous_metric:
            non_decreasing_run += 1
        else:
            non_decreasing_run = 1
        if non_decreasing_run >= stall_threshold:
            stalled = True
        previous_metric = metric
    if drift:
        status = "semantic_drift_detected"
    elif stalled:
        status = "stalled"
    else:
        status = "progressing"
    return {
        "status": status,
        "semantic_drift_detected": drift,
        "stalled": stalled,
        "progressing": status == "progressing",
        "checkpoint_count": len(checkpoints),
    }


def _finding_id(item: object) -> str | None:
    if isinstance(item, str) and item.strip():
        return item.strip()
    if isinstance(item, dict):
        for key in ("finding_id", "finding_ref", "id", "ref"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _open_finding_ids(open_findings: object) -> list[str]:
    if not isinstance(open_findings, list):
        return []
    ids: list[str] = []
    for item in open_findings:
        fid = _finding_id(item)
        if fid is not None and fid not in ids:
            ids.append(fid)
    return ids


def _envelope_bytes(envelope: dict) -> int:
    text = json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return len(text.encode("utf-8"))


def _normalize_manifest_ref(value: object, fallback_ids: list[str]) -> dict:
    ref = _require_mapping(value, "invalid_external_manifest_ref")
    ref_text = _require_text(ref.get("ref"), "invalid_external_manifest_ref")
    sha_text = _require_text(ref.get("sha256"), "invalid_external_manifest_ref")
    raw_ids = ref.get("open_finding_ids")
    if raw_ids is None:
        ids = list(fallback_ids)
    else:
        ids = _require_text_list(raw_ids, "invalid_external_manifest_ref")
    return {"ref": ref_text, "sha256": sha_text, "open_finding_ids": ids}


def _fingerprint_text(item: object) -> str | None:
    if isinstance(item, str):
        text = item.strip()
    elif isinstance(item, dict):
        try:
            text = json.dumps(item, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=False)
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not text:
        return None
    return text[:MAX_HANDOFF_FINGERPRINT_CHARS].strip()


def _normalize_recent_failed_fingerprints(value: object) -> list[str]:
    """Normalize, cap and dedupe recent failure fingerprints (most recent last)."""
    if not isinstance(value, (list, tuple)):
        return []
    ordered: list[str] = []
    for item in value:
        text = _fingerprint_text(item)
        if text is None:
            continue
        if text in ordered:
            ordered.remove(text)
        ordered.append(text)
    return ordered[-MAX_HANDOFF_FAILED_FINGERPRINTS:]


def _full_handoff_envelope(anchor: dict, checkpoint: dict,
                           recent_failed_fingerprints: object = None) -> dict:
    open_findings = checkpoint.get("open_findings", [])
    if not isinstance(open_findings, list):
        open_findings = []
    if recent_failed_fingerprints is None:
        recent_failed_fingerprints = checkpoint.get("failed_fingerprints")
    return {
        "anchor_id": _require_text(
            anchor.get("anchor_id"), "invalid_handoff_anchor"),
        "execution_anchor_digest": _require_text(
            anchor.get("execution_anchor_digest"), "invalid_handoff_anchor"),
        "plan_anchor_digest": _require_text(
            anchor.get("plan_anchor_digest"), "invalid_handoff_anchor"),
        "goal_digest": _require_text(
            anchor.get("goal_digest"), "invalid_handoff_anchor"),
        "execution_roster_intent": copy.deepcopy(
            anchor.get("execution_roster_intent")),
        "checkpoint_id": _require_text(
            checkpoint.get("checkpoint_id"), "invalid_handoff_checkpoint"),
        "workspace_head": _require_text(
            checkpoint.get("workspace_head"), "invalid_handoff_checkpoint"),
        "open_findings": copy.deepcopy(open_findings),
        "open_gaps": copy.deepcopy(
            checkpoint.get("open_gaps") if isinstance(
                checkpoint.get("open_gaps"), list) else []),
        "next_recommended_action": copy.deepcopy(
            checkpoint.get("next_recommended_action")),
        "open_finding_ids": _open_finding_ids(open_findings),
        "failed_fingerprints": _normalize_recent_failed_fingerprints(
            recent_failed_fingerprints),
    }


def build_checkpoint_handoff_envelope(
        anchor: dict, checkpoint: dict, *,
        max_bytes: int = MAX_HANDOFF_ENVELOPE_BYTES,
        external_manifest_ref: dict | None = None,
        recent_failed_fingerprints: object = None) -> dict:
    """Build UTF-8 byte-bounded checkpoint handoff, fail-closed over budget."""
    _require_mapping(anchor, "invalid_handoff_anchor")
    _require_mapping(checkpoint, "invalid_handoff_checkpoint")
    if (isinstance(max_bytes, bool) or not isinstance(max_bytes, int)
            or max_bytes < 1):
        _fail("invalid_handoff_max_bytes")
    envelope = _full_handoff_envelope(
        anchor, checkpoint,
        recent_failed_fingerprints=recent_failed_fingerprints)
    if _envelope_bytes(envelope) <= max_bytes:
        return envelope
    if external_manifest_ref is None:
        _fail("handoff_envelope_exceeds_limit")
    manifest = _normalize_manifest_ref(
        external_manifest_ref, envelope["open_finding_ids"])
    reduced = dict(envelope)
    reduced["open_findings"] = copy.deepcopy(manifest)
    reduced["open_gaps"] = copy.deepcopy(manifest)
    if not reduced["open_finding_ids"]:
        reduced["open_finding_ids"] = list(manifest["open_finding_ids"])
    reduced["failed_fingerprints"] = list(envelope["failed_fingerprints"])
    reduced["external_manifest_ref"] = manifest
    if _envelope_bytes(reduced) > max_bytes:
        _fail("handoff_envelope_exceeds_limit")
    return reduced
