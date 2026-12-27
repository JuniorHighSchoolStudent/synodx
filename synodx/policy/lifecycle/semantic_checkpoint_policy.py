"""Layer 2: pure execution anchor, semantic checkpoint and bounded handoff policy.

Stdlib only; no imports from layer >= 3.
"""

from __future__ import annotations

import copy
import json

from synodx.policy.lifecycle.semantic_checkpoint_validation import (
    MAX_HANDOFF_ENVELOPE_BYTES,
    MAX_HANDOFF_FAILED_FINGERPRINTS,
    MAX_HANDOFF_FINGERPRINT_CHARS,
    SEMANTIC_CHECKPOINT_SCHEMA,
    _fail,
    _normalize_action,
    _normalize_criteria,
    _normalize_roster_utilization,
    _normalize_verified_at,
    _require_loose_items,
    _require_mapping,
    _require_optional_text,
    _require_text,
    _require_text_list,
    EXECUTION_ANCHOR_SCHEMA,
    ROTATION_INTENT_SCHEMA,
    SemanticCheckpointPolicyError,
    normalize_execution_anchor,
)

from synodx.policy.lifecycle import (
    semantic_checkpoint_validation as _semantic_checkpoint_validation,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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


install_facade_bridge(__name__, (_semantic_checkpoint_validation,))
