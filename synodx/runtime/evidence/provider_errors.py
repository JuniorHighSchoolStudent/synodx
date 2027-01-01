"""Preserve structured provider failures separately from model replies and transport status."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping

from synodx.runtime.evidence.evidence_invalidation import (
    is_quota_or_billing_fault_reason, _is_non_retryable_429_quota, _find_permanent_hard_outcome_fault,
    _sanitize_stderr_for_matching,
)

_PRIVATE = re.compile(
    r"https?://\S+|(?:bearer|authorization|api[_-]?key|password|secret|token)\s*[:= ]+.*"
    r"|\b(?:sk|key)-[a-z0-9_-]+|\b[a-z0-9_-]{28,}\b", re.I)
_SCOPE = ("pool", "account", "model")


def error_record(error, *, origin):
    """Bind a bounded diagnostic to the original error; never copy arbitrary headers or payloads."""
    if not isinstance(error, Mapping):
        return None
    raw = json.dumps(dict(error), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    record = {"origin": origin, "sha256": hashlib.sha256(raw.encode("utf8", "surrogatepass")).hexdigest()}
    if origin == "acp.transport" and isinstance(error.get("data"), Mapping):
        details = error["data"]
        if isinstance(details.get("error"), Mapping):
            details = details["error"]
        if type(error.get("code")) is int:
            record["rpc_code"] = error["code"]
        error = {**error, **details}
    for key, alternatives in (("status", ("status", "status_code", "http_status")),
                              ("code", ("code", "error_code", "type"))):
        for name in alternatives:
            value = error.get(name)
            if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,64}", value)):
                record[key] = value
                break
    for key in ("isRetryable", "retryable", "isNetworkError", "isStreamTimeout"):
        if type(error.get(key)) is bool:
            record[key] = error[key]
    scope = error.get("quota_scope", error.get("scope"))
    if scope in _SCOPE:
        record["scope"] = scope
    message = error.get("message") or error.get("error_message")
    if isinstance(message, str) and message.strip():
        record["message"] = _PRIVATE.sub("[redacted]", message.strip().splitlines()[0])[:512]
    return record if any(k in record for k in ("code", "status", "message")) else None


def terminal_error(frame, *, origin):
    if not isinstance(frame, Mapping):
        return None
    for layer in (frame, frame.get("providerData"), frame.get("_meta"), frame.get("result")):
        if not isinstance(layer, Mapping):
            continue
        error = layer.get("error")
        if isinstance(error, Mapping):
            # Some protocols split the HTTP status and retry hints from the error object.
            extra = {k: layer[k] for k in ("status", "status_code", "http_status", "isRetryable", "retryable")
                     if k in layer and k not in error}
            return error_record({**extra, **error}, origin=origin)
    if origin == "provider.result" and any(k in frame for k in ("error_code", "status_code", "http_status")):
        return error_record(frame, origin=origin)
    return None


def attach_failure(outcome, record):
    """Only a failed terminal event can supply independent billing evidence."""
    if not isinstance(record, Mapping) or not record or outcome.get("ok") or outcome.get("cancelled"):
        return outcome
    outcome["upstream_error"] = record
    status, code = str(record.get("status") or ""), str(record.get("code") or "")
    message = _sanitize_stderr_for_matching(str(record.get("message") or ""))
    if (outcome.get("exit_code") == 3 or status in ("401", "403") or code in ("401", "403")
            or record.get("isNetworkError") or record.get("isStreamTimeout")
            or outcome.get("stop_reason") in ("cancelled", "canceled")
            or outcome.get("fault_kind") in ("timeout", "idle_timeout", "cancelled", "auth_required")
            or outcome.get("error_code") in ("cancelled_by_user", "executor_timeout", "executor_idle_timeout")
            or _find_permanent_hard_outcome_fault(outcome)):
        return outcome
    retryable = record.get("isRetryable", record.get("retryable"))
    reason = f"{code} {message}"
    hard = "402" in (status, code) or is_quota_or_billing_fault_reason(reason)
    if "429" in (status, code) and (retryable is True or not _is_non_retryable_429_quota(reason)):
        return outcome
    if hard:
        outcome.update(fault_kind="quota_exceeded", retryable=False)
    return outcome


def envelope_error(envelope):
    record = envelope.get("upstream_error")
    if not isinstance(record, Mapping):
        return terminal_error(envelope, origin="acp.result")
    origin = record.get("origin")
    if origin not in ("session.providerData", "acp.result", "acp.transport"):
        origin = "acp.result"
    clean = error_record(record, origin=origin)
    if clean:
        for key in ("sha256", "session_sha256"):
            digest = record.get(key)
            if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
                clean[key] = digest
        if type(record.get("rpc_code")) is int:
            clean["rpc_code"] = record["rpc_code"]
        if type(stamp := record.get("timestamp_ms")) is int:
            clean["timestamp_ms"] = stamp
    return clean
