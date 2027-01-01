"""Layer 4: persistent, bounded dispatch-supervision execution flow."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.quorum.dispatch_supervision import HOLD_REASONS, SUSPECT_REASONS, UNKNOWN_REASONS
from synodx.runtime.io_primitives import canonical_digest, sha256_text
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import (
    atomic_write_compact_json, locked_file,
)

_STATE_SCHEMA = "dispatch-supervision-state/1"
_STATE_DIRNAME = "dispatch-supervision"
_STATE_FILENAME = "state.json"
_CLEAR, _HOLD, _UNCOVERED = "clear", "hold", "uncovered"
_RULE_STATUSES = frozenset({"clear", "suspect", "hold", "unknown"})
_MODES = frozenset({"rules_only", "s3_then_s2", "s2"})
_POLICY_KEYS = frozenset({"enabled", "mode", "max_calls",
                          "max_credit_multiplier", "allow_paid"})
_ACTIONS = frozenset({"clear", "pause", "escalate", "reselect"})
_EVENT_KINDS = frozenset({"ready", "result"})
_KNOWN_REASONS = HOLD_REASONS | SUSPECT_REASONS | UNKNOWN_REASONS
_FALLBACK_REASON = {"suspect": "rule_suspect", "hold": "rule_hold",
                    "unknown": "rule_unknown"}
_SANITIZED_REASONS = _KNOWN_REASONS | frozenset(_FALLBACK_REASON.values())
_VOLATILE_EVENT_KEYS = frozenset(("lease_id", "attempt", "run_generation",
                                  "generation", "lease_epoch", "policy_digest"))
_RECURSIVE_KINDS = frozenset(("supervision", "dispatch_supervision", "supervise"))
_EXISTING_HOLD = {"in_flight": "event_in_flight",
                  "reserved": "event_reserved_uncertain",
                  "held_uncertain": "event_held_uncertain"}


class _StateError(Exception):
    pass


_lock_error = lambda: _StateError("state_lock_failed")


def _outcome(status, reasons, tiers, suggested_action=None):
    payload = {"status": status, "reasons": list(reasons), "tiers": list(tiers)}
    if suggested_action is not None:
        payload["suggested_action"] = suggested_action
    return payload


def _state_path(project_root):
    base = Path(resolve_project_runtime_dir(project_root)) / _STATE_DIRNAME
    try:
        if base.is_symlink() or (base.exists() and not base.is_dir()):
            raise _StateError("state_dir_redirected")
    except OSError as error:
        raise _StateError("state_dir_unreadable") from error
    return base / _STATE_FILENAME


def _load_state(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": _STATE_SCHEMA, "waves": {}, "events": {}}
    except (OSError, UnicodeError) as error:
        raise _StateError("state_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _StateError("state_corrupt") from error
    if (not isinstance(payload, dict) or payload.get("schema") != _STATE_SCHEMA
            or not isinstance(payload.get("waves"), dict)
            or not isinstance(payload.get("events"), dict)):
        raise _StateError("state_corrupt")
    return payload


def _save_state(path, state):
    try:
        atomic_write_compact_json(path, state)
    except OSError as error:
        raise _StateError("state_write_failed") from error


def _existing_outcome(record, *, wave_key, wp_key, input_digest, auth_digest):
    if not isinstance(record, Mapping):
        return _outcome(_HOLD, ["state_corrupt"], [])
    mismatch = []
    if (record.get("wave_key") != wave_key or record.get("wp_key") != wp_key
            or record.get("input_digest") != input_digest):
        mismatch.append("input_digest_mismatch")
    if record.get("auth_digest") != auth_digest:
        mismatch.append("policy_digest_mismatch")
    if mismatch:
        return _outcome(_HOLD, mismatch, [])
    tiers = record.get("tiers_used")
    tiers = list(tiers) if isinstance(tiers, list) else []
    status = record.get("status")
    if status == "completed":
        stored = record.get("result")
        if (not isinstance(stored, Mapping)
                or stored.get("status") not in {_CLEAR, _HOLD, _UNCOVERED}):
            return _outcome(_HOLD, ["state_corrupt"], tiers)
        reasons = stored.get("reasons")
        reasons = list(reasons) if isinstance(reasons, list) else []
        suggested = stored.get("suggested_action")
        suggestion = suggested if isinstance(suggested, str) else None
        return _outcome(stored["status"], reasons, tiers, suggestion)
    return _outcome(_HOLD, [_EXISTING_HOLD.get(status, "state_corrupt")], tiers)


def _identity(event):
    event_id = event.get("event_id")
    wave_id = event.get("wave_id")
    wp_id = event.get("wp_id", event_id)
    if not all(isinstance(value, str) and value.strip()
               for value in (event_id, wave_id, wp_id)):
        return None
    lease_epoch = event.get("lease_epoch", 0)
    lease_epoch = 0 if lease_epoch is None else lease_epoch
    if type(lease_epoch) is not int or lease_epoch < 0:
        return None
    return event_id, wave_id, wp_id, lease_epoch


def _is_recursive(event):
    for value in (event.get("kind"), event.get("target_kind")):
        if isinstance(value, str) and value.strip().lower() in _RECURSIVE_KINDS:
            return True
    if any(event.get(key) is True for key in
           ("recursive", "supervision_recursive", "nested_supervision")):
        return True
    return any(type(event.get(key)) is int and event.get(key) > 0 for key in
               ("supervision_depth", "recursion_depth", "supervision_level"))


def _input_digest(event):
    material = {key: value for key, value in event.items()
                if key not in _VOLATILE_EVENT_KEYS}
    try:
        return canonical_digest(material)
    except (TypeError, ValueError):
        return None


def _auth_digest(policy, event):
    provided = event.get("policy_digest")
    if provided is not None and (
            not isinstance(provided, str) or not provided.strip()):
        return None
    try:
        policy_digest = canonical_digest(policy)
    except (TypeError, ValueError):
        policy_digest = canonical_digest({"type": type(policy).__name__})
    return canonical_digest({"provided": provided, "policy": policy_digest})


def _run_rules(evaluator, event):
    if evaluator is None:
        return None, [], "invalid_evaluator"
    try:
        raw = evaluator(event)
    except Exception:
        return None, [], "rule_evaluation_error"
    status = raw.get("status") if isinstance(raw, Mapping) else None
    raw_reasons = raw.get("reasons", []) if isinstance(raw, Mapping) else None
    if status not in _RULE_STATUSES or not isinstance(raw_reasons, (list, tuple)):
        return None, [], "invalid_rule_result"
    reasons = []
    for reason in raw_reasons:
        if (isinstance(reason, str) and reason in _KNOWN_REASONS
                and reason not in reasons):
            reasons.append(reason)
    if status != "clear" and not reasons:
        reasons = [_FALLBACK_REASON[status]]
    return status, reasons, None


def _normalize_policy(policy):
    if not isinstance(policy, Mapping) or any(
            not isinstance(key, str) for key in policy.keys()):
        return None
    mode = policy.get("mode", "rules_only")
    max_calls = policy.get("max_calls", 0)
    multiplier = policy.get("max_credit_multiplier", 1.0)
    allow_paid = policy.get("allow_paid", False)
    if (set(policy.keys()) - _POLICY_KEYS
            or type(policy.get("enabled")) is not bool
            or not isinstance(mode, str) or mode not in _MODES
            or type(max_calls) is not int or max_calls < 0
            or type(multiplier) not in (int, float)
            or not math.isfinite(multiplier) or multiplier <= 0
            or type(allow_paid) is not bool):
        return None
    return {"enabled": policy["enabled"], "mode": mode, "max_calls": max_calls,
            "max_credit_multiplier": multiplier, "allow_paid": allow_paid}


def _sanitized_event(event, tier, reasons):
    payload = {"tier": tier, "reasons": [
        reason for reason in reasons if reason in _SANITIZED_REASONS]}
    kind = event.get("kind")
    if kind in _EVENT_KINDS:
        payload["kind"] = kind
    return payload


def _complete(path, state, record, status, reasons, tiers, suggested=None):
    record["status"] = "completed"
    record["active_tier"] = None
    record["active_epoch"] = None
    result = {"status": status, "reasons": list(reasons), "tiers": list(tiers)}
    if suggested is not None:
        result["suggested_action"] = suggested
    record["result"] = result
    _save_state(path, state)
    return ("outcome", _outcome(status, reasons, tiers, suggested))


def _fail_uncertain(path, state, record, tiers, reason):
    record["status"] = "held_uncertain"
    _save_state(path, state)
    return ("outcome", _outcome(_HOLD, [reason], tiers))


def _begin_call(project_root, *, event_key, wave_key, wp_key, input_digest, auth_digest, lease_epoch, tier, max_calls):
    try:
        path = _state_path(project_root)
        with locked_file(path, lock_error_factory=_lock_error, timeout_sec=10.0):
            state = _load_state(path)
            existing = state["events"].get(event_key)
            if existing is not None:
                return ("outcome", _existing_outcome(
                    existing, wave_key=wave_key, wp_key=wp_key,
                    input_digest=input_digest, auth_digest=auth_digest))
            wave = state["waves"].get(wave_key)
            if wave is None:
                wave = {"calls_used": 0, "authorization": auth_digest}
                state["waves"][wave_key] = wave
            if not isinstance(wave, Mapping) or wave.get("authorization") != auth_digest:
                return ("outcome", _outcome(_HOLD, ["wave_authorization_changed"], []))
            used = wave.get("calls_used") if isinstance(wave, dict) else None
            if type(used) is not int or used < 0:
                return ("outcome", _outcome(_HOLD, ["state_corrupt"], []))
            if used >= max_calls:
                return ("outcome", _outcome(_UNCOVERED, ["call_budget_exhausted"], []))
            record = {"status": "reserved", "epoch": 0, "wave_key": wave_key,
                      "wp_key": wp_key, "input_digest": input_digest,
                      "auth_digest": auth_digest, "lease_epoch": lease_epoch,
                      "tiers_used": [], "active_tier": None, "active_epoch": None,
                      "result": None}
            state["events"][event_key] = record
            _save_state(path, state)
            wave["calls_used"] = used + 1
            record.update(status="in_flight", epoch=1, active_tier=tier,
                          active_epoch=1, tiers_used=[tier])
            _save_state(path, state)
            return ("call", 1)
    except _StateError as error:
        return ("outcome", _outcome(_HOLD, [str(error)], []))


def _finish_call(project_root, *, event_key, wave_key, wp_key, input_digest, auth_digest, tier, epoch, raw, invoke_error, mode, max_calls):
    try:
        path = _state_path(project_root)
        with locked_file(path, lock_error_factory=_lock_error, timeout_sec=10.0):
            state = _load_state(path)
            record = state["events"].get(event_key)
            if not isinstance(record, dict):
                return ("outcome", _outcome(_HOLD, ["state_corrupt"], []))
            if (record.get("status") != "in_flight" or record.get("active_tier") != tier
                    or record.get("active_epoch") != epoch or record.get("epoch") != epoch
                    or record.get("wave_key") != wave_key or record.get("wp_key") != wp_key
                    or record.get("input_digest") != input_digest or record.get("auth_digest") != auth_digest):
                tiers = record.get("tiers_used")
                tiers = list(tiers) if isinstance(tiers, list) else []
                return ("outcome", _outcome(_HOLD, ["epoch_or_auth_mismatch"], tiers))
            tiers = list(record.get("tiers_used", []))
            if invoke_error is not None:
                return _fail_uncertain(path, state, record, tiers, "invoke_error")
            action = raw.get("action") if isinstance(raw, Mapping) else None
            if not isinstance(action, str) or action not in _ACTIONS:
                return _fail_uncertain(path, state, record, tiers, "invalid_action")
            if action != "escalate":
                if action == "clear":
                    return _complete(path, state, record, _CLEAR, [], tiers)
                if action == "pause":
                    return _complete(path, state, record, _HOLD, ["action_pause"], tiers)
                return _complete(path, state, record, _HOLD, ["reselect_suggested"],
                                 tiers, "reselect")
            if tier != "tier_s3" or mode != "s3_then_s2" or "tier_s2" in tiers:
                return _complete(path, state, record, _HOLD, ["escalation_limit"], tiers)
            wave = state["waves"].get(wave_key)
            if (not isinstance(wave, dict) or wave.get("authorization") != auth_digest
                    or type(wave.get("calls_used")) is not int):
                return _complete(path, state, record, _HOLD, ["state_corrupt"], tiers)
            if wave["calls_used"] >= max_calls:
                return _complete(path, state, record, _HOLD,
                                 ["escalation_budget_exhausted"], tiers)
            wave["calls_used"] += 1
            next_epoch = record["epoch"] + 1
            record.update(epoch=next_epoch, status="in_flight",
                          active_tier="tier_s2", active_epoch=next_epoch,
                          tiers_used=tiers + ["tier_s2"])
            _save_state(path, state)
            return ("call", next_epoch)
    except _StateError as error:
        return ("outcome", _outcome(_HOLD, [str(error)], []))


def _run_model(project_root, event, *, keys, input_digest, auth_digest,
               lease_epoch, policy, invoke, rule_reasons):
    event_key, wave_key, wp_key = keys
    mode, max_calls = policy["mode"], policy["max_calls"]
    tier = "tier_s3" if mode == "s3_then_s2" else "tier_s2"
    started = _begin_call(
        project_root, event_key=event_key, wave_key=wave_key, wp_key=wp_key,
        input_digest=input_digest, auth_digest=auth_digest, lease_epoch=lease_epoch,
        tier=tier, max_calls=max_calls)
    if started[0] == "outcome":
        return started[1]
    epoch = started[1]
    while True:
        sanitized = _sanitized_event(event, tier, rule_reasons)
        raw, invoke_error = None, None
        try:
            raw = invoke(tier, sanitized)
        except Exception:
            invoke_error = "invoke_error"
        finished = _finish_call(
            project_root, event_key=event_key, wave_key=wave_key, wp_key=wp_key,
            input_digest=input_digest, auth_digest=auth_digest, tier=tier,
            epoch=epoch, raw=raw, invoke_error=invoke_error, mode=mode,
            max_calls=max_calls)
        if finished[0] == "outcome":
            return finished[1]
        tier, epoch = "tier_s2", finished[1]


def supervise_event(project_root, event, *, policy, invoke=None, evaluate=None):
    """Run deterministic rules plus bounded persistent model escalation."""
    if not isinstance(event, Mapping):
        return _outcome(_HOLD, ["invalid_event"], [])
    identity = _identity(event)
    if identity is None:
        return _outcome(_HOLD, ["invalid_event"], [])
    if _is_recursive(event):
        return _outcome(_HOLD, ["supervision_recursion_forbidden"], [])
    event_id, wave_id, wp_id, lease_epoch = identity
    input_digest = _input_digest(event)
    auth_digest = _auth_digest(policy, event)
    if input_digest is None or auth_digest is None:
        return _outcome(_HOLD, ["invalid_event"], [])
    event_key = sha256_text(event_id)
    wave_key = sha256_text(wave_id)
    wp_key = sha256_text(wp_id)
    keys = (event_key, wave_key, wp_key)
    try:
        path = _state_path(project_root)
        with locked_file(path, lock_error_factory=_lock_error, timeout_sec=10.0):
            state = _load_state(path)
            existing = state["events"].get(event_key)
            if existing is not None:
                return _existing_outcome(existing, wave_key=wave_key, wp_key=wp_key,
                                         input_digest=input_digest, auth_digest=auth_digest)
    except _StateError as error:
        return _outcome(_HOLD, [str(error)], [])
    if evaluate is None:
        from synodx.policy.quorum.dispatch_supervision import evaluate_dispatch
        evaluator = evaluate_dispatch
    else:
        evaluator = evaluate if callable(evaluate) else None
    rule_status, rule_reasons, rule_error = _run_rules(evaluator, event)
    if rule_error is not None:
        return _outcome(_HOLD, [rule_error], [])
    if rule_status == "clear":
        return _outcome(_CLEAR, [], [])
    if rule_status in ("hold", "unknown"):
        return _outcome(_HOLD, rule_reasons, [])
    policy_data = _normalize_policy(policy)
    if policy_data is None:
        return _outcome(_HOLD, ["policy_invalid"], [])
    if not policy_data["enabled"]:
        return _outcome(_UNCOVERED, ["policy_disabled"], [])
    uncovered = ("rules_only_mode" if policy_data["mode"] == "rules_only"
                 else "paid_not_allowed" if not policy_data["allow_paid"]
                 else "no_qualified_seat" if not callable(invoke) else None)
    if uncovered is not None:
        return _outcome(_UNCOVERED, [uncovered], [])
    return _run_model(project_root, event, keys=keys, input_digest=input_digest,
                      auth_digest=auth_digest, lease_epoch=lease_epoch, policy=policy_data, invoke=invoke, rule_reasons=rule_reasons)
