"""Layer 4: Zero-LLM-token blocking wait & live ledger reconciliation for Desktop handshakes."""

from __future__ import annotations

import copy
import json
import math
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.sessions.desktop_session_preflight import (
    _scan_active_attempts,
    _scan_handshake_dimension,
)
from synodx.orchestration.sessions.desktop_session_registration import default_session_ledger_path
from synodx.orchestration.sessions.desktop_session_relay import reconcile_pending_desktop_rotations
from synodx.policy.quorum.role_handshake_policy import (
    TERMINAL_HANDSHAKE_STATES,
    RoleHandshakePolicyError,
    apply_atomic_expiry_check,
    require_safe_token,
)
from synodx.runtime.io_primitives import probe_host_pid_identity
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_handshake_events import (
    HandshakeEventLogError,
    default_handshake_events_path,
    read_handshake_events,
)
from synodx.storage.ledgers.store_role_handshakes import (
    RoleHandshakeLedgerCorruptError,
    RoleHandshakeLedgerLockError,
    default_handshake_ledger_path,
    settle_handshake_ledger_if_dirty,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    SessionThreadLedgerCorruptError,
    SessionThreadLedgerLockError,
    load_session_ledger,
    locked_session_ledger,
)

HANDSHAKE_WAIT_SCHEMA = "handshake-wait-receipt/1"
MAX_WAIT_TIMEOUT_SEC = 300.0
DEFAULT_TARGET_STATES = frozenset(TERMINAL_HANDSHAKE_STATES) | frozenset({"delivered", "input_required"})
WAIT_OUTCOMES = (
    "matched",
    "timed_out",
    "owner_dead",
    "cursor_gap",
    "cursor_ahead",
    "ledger_unavailable",
)
_LEDGER_ERRORS = (
    SessionThreadLedgerCorruptError,
    SessionThreadLedgerLockError,
    RoleHandshakeLedgerCorruptError,
    RoleHandshakeLedgerLockError,
    HandshakeEventLogError,
    OSError,
    UnicodeError,
    ValueError,
    json.JSONDecodeError,
)


def _normalize_string_set(values: Sequence[str] | None, code: str) -> frozenset[str]:
    if values is None:
        return frozenset()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise RoleHandshakePolicyError(code)
    cleaned: set[str] = set()
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise RoleHandshakePolicyError(code)
        cleaned.add(item.strip())
    return frozenset(cleaned)


def _validate_wait_inputs(
    *,
    after_seq: int,
    handshake_id: str | None,
    target_states: Sequence[str] | None,
    event_types: Sequence[str] | None,
    actor_session_id: str | None,
    wait_for_quiescent_writes: bool,
    watch_pid: int | None,
    watch_pid_create_time_ns: int | None,
    timeout_sec: float,
    poll_interval_sec: float,
) -> dict:
    if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
        raise RoleHandshakePolicyError("invalid_after_seq")
    if not isinstance(wait_for_quiescent_writes, bool):
        raise RoleHandshakePolicyError("invalid_wait_for_quiescent_writes")
    if (isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(float(timeout_sec))
            or not (0.0 <= float(timeout_sec) <= MAX_WAIT_TIMEOUT_SEC)):
        raise RoleHandshakePolicyError("invalid_wait_timeout")
    if (isinstance(poll_interval_sec, bool) or not isinstance(poll_interval_sec, (int, float))
            or not math.isfinite(float(poll_interval_sec))
            or not (0.02 <= float(poll_interval_sec) <= 5.0)):
        raise RoleHandshakePolicyError("invalid_poll_interval")
    hid = require_safe_token(handshake_id, "invalid_handshake_id") if handshake_id is not None else None
    actor_sid = require_safe_token(actor_session_id, "invalid_actor_session_id") if actor_session_id is not None else None
    states = _normalize_string_set(target_states, "invalid_target_states")
    etypes = _normalize_string_set(event_types, "invalid_event_types")
    if watch_pid is not None and (isinstance(watch_pid, bool) or not isinstance(watch_pid, int) or watch_pid <= 0):
        raise RoleHandshakePolicyError("invalid_watch_pid")
    if watch_pid_create_time_ns is not None and (
        isinstance(watch_pid_create_time_ns, bool)
        or not isinstance(watch_pid_create_time_ns, int)
        or watch_pid_create_time_ns <= 0
    ):
        raise RoleHandshakePolicyError("invalid_watch_pid_create_time_ns")
    if hid is None and not etypes and not wait_for_quiescent_writes and actor_sid is None:
        raise RoleHandshakePolicyError("wait_predicate_required")
    eff_states = states or (DEFAULT_TARGET_STATES if hid is not None and not etypes else frozenset())
    return {
        "hid": hid,
        "actor_sid": actor_sid,
        "states": eff_states,
        "etypes": etypes,
        "timeout": float(timeout_sec),
        "poll": float(poll_interval_sec),
    }


def _is_watched_pid_dead(pid: int | None, expected_ct_ns: int | None, probe_fn) -> bool:
    if pid is None:
        return False
    probe = probe_fn or probe_host_pid_identity
    liveness, live_ct = probe(pid)
    if liveness == "dead":
        return True
    if (liveness == "alive" and expected_ct_ns is not None
            and isinstance(live_ct, int) and live_ct > 0 and live_ct != expected_ct_ns):
        return True
    return False


def _match_event(events: Sequence[Mapping], spec: Mapping) -> dict | None:
    etypes, hid, actor_sid, states = spec["etypes"], spec["hid"], spec["actor_sid"], spec["states"]
    for ev in events:
        if etypes and ev.get("event_type") not in etypes:
            continue
        if hid and ev.get("handshake_id") != hid:
            continue
        if actor_sid and ev.get("actor_session_id") != actor_sid and ev.get("next_session_id") != actor_sid:
            continue
        if states and ev.get("state") not in states and ev.get("claim_occupancy") not in states:
            continue
        return copy.deepcopy(dict(ev))
    return None


def _handshake_matches_actor(hs_rec: Mapping | None, actor_sid: str) -> bool:
    if not isinstance(hs_rec, Mapping):
        return False
    st = hs_rec.get("state")
    writer = hs_rec.get("effective_writer_session_id") or (hs_rec.get("bound_receiver") or {}).get("session_id")
    offerer = hs_rec.get("effective_offerer_session_id") or hs_rec.get("from_session_id")
    if st == "offered":
        return offerer == actor_sid
    if st in ("acknowledged", "input_required"):
        return writer == actor_sid
    if st == "delivered":
        deliverer = (hs_rec.get("delivery") or {}).get("author_session_id") or (hs_rec.get("delivery") or {}).get("delivered_by_session_id") or writer
        return deliverer == actor_sid
    if st in ("accepted", "changes_requested", "rejected"):
        responder = (hs_rec.get("resolution") or {}).get("responder_session_id") or (hs_rec.get("resolution") or {}).get("responded_by_session_id")
        return responder == actor_sid
    return False


def _inspect_live_wait_targets(
    rt_dir: Path, s_path: Path, h_path: Path, *, hid: str | None,
    need_quiescent: bool, pid_probe_fn, deadline: float,
) -> dict:
    ts = int(time.time())
    budget = lambda: max(0.01, deadline - time.monotonic())
    if s_path.is_file():
        with locked_session_ledger(s_path, timeout_sec=budget()):
            s_ledger = load_session_ledger(s_path)
            if h_path.is_file():
                reconcile_pending_desktop_rotations(s_path, s_ledger, h_path, timeout_sec=budget())
            h_ledger = (
                settle_handshake_ledger_if_dirty(h_path, apply_atomic_expiry_check, ts, timeout_sec=budget())
                if h_path.is_file() else {}
            )
    else:
        h_ledger = (
            settle_handshake_ledger_if_dirty(h_path, apply_atomic_expiry_check, ts, timeout_sec=budget())
            if h_path.is_file() else {}
        )
    hs_rec, succ_ids = None, []
    if hid is not None:
        live = (h_ledger.get("handshakes") or {}).get(hid)
        arch = (h_ledger.get("archived_handshakes") or {}).get(hid)
        if isinstance(live, Mapping):
            hs_rec = copy.deepcopy(dict(live))
        elif isinstance(arch, Mapping):
            hs_rec = copy.deepcopy(dict(arch))
        succ_ids = sorted(
            str(k) for k, v in (h_ledger.get("handshakes") or {}).items()
            if isinstance(v, Mapping) and v.get("supersedes_handshake_id") == hid
        )
    quiescent_view = None
    if need_quiescent:
        h_dim = _scan_handshake_dimension(h_ledger, (), ts)
        att_dim = _scan_active_attempts(rt_dir, pid_probe_fn=pid_probe_fn)
        is_q = not (
            h_dim["held_claims"] or h_dim["fenced_stop_unproven_claims"]
            or h_dim["live_scheduler_leases"] or att_dim["in_flight_attempts"]
        )
        quiescent_view = {
            "quiescent": is_q,
            "held_claim_count": len(h_dim["held_claims"]),
            "fenced_claim_count": len(h_dim["fenced_stop_unproven_claims"]),
            "scheduler_lease_count": len(h_dim["live_scheduler_leases"]),
            "in_flight_attempt_count": len(att_dim["in_flight_attempts"]),
        }
    return {"handshake": hs_rec, "successor_handshake_ids": succ_ids, "quiescent_view": quiescent_view}


def _drain_available_events(
    root: Path, ev_path: Path, scan_cursor: int, retained: list[dict], deadline: float,
) -> tuple[dict, int, bool]:
    saw_gap = False
    while True:
        budget = max(0.01, deadline - time.monotonic())
        batch = read_handshake_events(
            root, after_seq=scan_cursor, limit=2000, events_path=ev_path, timeout_sec=budget,
        )
        saw_gap = saw_gap or bool(batch["cursor_gap"])
        if not batch["events"]:
            return batch, scan_cursor, saw_gap
        retained.extend(batch["events"])
        if len(retained) > 2000:
            del retained[:-2000]
        scan_cursor = int(batch["events"][-1]["seq"])
        if scan_cursor >= int(batch["latest_seq"]):
            return batch, scan_cursor, saw_gap
def _build_wait_receipt(
    outcome: str, batch: Mapping, *, matched_event: dict | None = None,
    live: Mapping | None = None, elapsed_ms: int = 0, error_code: str | None = None,
    cursor_gap_override: bool | None = None,
) -> dict:
    live_map = live or {}
    qv = live_map.get("quiescent_view")
    c_gap = bool(batch.get("cursor_gap", False)) if cursor_gap_override is None else bool(cursor_gap_override)
    return {
        "schema": HANDSHAKE_WAIT_SCHEMA,
        "outcome": outcome,
        "matched": outcome == "matched",
        "timed_out": outcome == "timed_out",
        "oldest_seq": int(batch.get("oldest_seq", 0)),
        "latest_seq": int(batch.get("latest_seq", 0)),
        "compacted_through_seq": int(batch.get("compacted_through_seq", 0)),
        "cursor_gap": c_gap,
        "matched_event": matched_event,
        "handshake": live_map.get("handshake"),
        "successor_handshake_ids": list(live_map.get("successor_handshake_ids") or ()),
        "quiescent": None if qv is None else bool(qv["quiescent"]),
        "quiescent_summary": qv,
        "elapsed_ms": elapsed_ms,
        "error_code": error_code,
    }


def wait_for_handshake_confirmation(
    project_root: Path | str,
    *,
    after_seq: int = 0,
    handshake_id: str | None = None,
    target_states: Sequence[str] | None = None,
    event_types: Sequence[str] | None = None,
    actor_session_id: str | None = None,
    wait_for_quiescent_writes: bool = False,
    watch_pid: int | None = None,
    watch_pid_create_time_ns: int | None = None,
    timeout_sec: float = 30.0,
    poll_interval_sec: float = 0.2,
    pid_probe_fn=None,
    session_ledger_path: Path | None = None,
    handshake_ledger_path: Path | None = None,
    events_path: Path | None = None,
) -> dict:
    """Block in pure Python (0 LLM tokens) until handshake/closeout confirmation or deadline."""
    spec = _validate_wait_inputs(
        after_seq=after_seq, handshake_id=handshake_id, target_states=target_states,
        event_types=event_types, actor_session_id=actor_session_id,
        wait_for_quiescent_writes=wait_for_quiescent_writes, watch_pid=watch_pid,
        watch_pid_create_time_ns=watch_pid_create_time_ns,
        timeout_sec=timeout_sec, poll_interval_sec=poll_interval_sec,
    )
    root = Path(project_root)
    rt_dir = resolve_project_runtime_dir(root)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)
    ev_path = (
        Path(events_path) if events_path is not None
        else (h_path.parent / "events.jsonl" if handshake_ledger_path is not None else default_handshake_events_path(root))
    )
    started = time.monotonic()
    deadline = started + spec["timeout"]
    retained_events: list[dict] = []
    scan_cursor = after_seq
    saw_cursor_gap = False
    first_pass = True

    while True:
        pid_dead = _is_watched_pid_dead(watch_pid, watch_pid_create_time_ns, pid_probe_fn)
        try:
            batch, scan_cursor, pass_gap = _drain_available_events(
                root, ev_path, scan_cursor, retained_events, deadline,
            )
            saw_cursor_gap = saw_cursor_gap or pass_gap
            live = (
                _inspect_live_wait_targets(
                    rt_dir, s_path, h_path, hid=spec["hid"],
                    need_quiescent=wait_for_quiescent_writes,
                    pid_probe_fn=pid_probe_fn, deadline=deadline,
                )
                if (spec["hid"] is not None or wait_for_quiescent_writes) else {}
            )
        except _LEDGER_ERRORS as err:
            elapsed = int((time.monotonic() - started) * 1000)
            return _build_wait_receipt(
                "ledger_unavailable", {"oldest_seq": 0, "latest_seq": scan_cursor},
                elapsed_ms=elapsed, error_code=getattr(err, "code", type(err).__name__),
                cursor_gap_override=saw_cursor_gap,
            )
        elapsed = int((time.monotonic() - started) * 1000)
        if first_pass and batch["cursor_ahead"] and not retained_events:
            return _build_wait_receipt("cursor_ahead", batch, live=live, elapsed_ms=elapsed, cursor_gap_override=saw_cursor_gap)
        first_pass = False
        matched_ev = _match_event(retained_events, spec) if (spec["etypes"] or spec["actor_sid"] or retained_events) else None
        hs_rec = live.get("handshake")
        hs_ok = True if spec["hid"] is None else bool(
            isinstance(hs_rec, Mapping) and (
                not spec["states"]
                or hs_rec.get("state") in spec["states"]
                or hs_rec.get("claim_occupancy") in spec["states"]
            ) and (
                spec["actor_sid"] is None
                or matched_ev is not None
                or _handshake_matches_actor(hs_rec, spec["actor_sid"])
            )
        )
        ev_ok = (
            True if (not spec["etypes"] and not (spec["actor_sid"] and spec["hid"] is None))
            else (matched_ev is not None)
        )
        q_ok = True if not wait_for_quiescent_writes else bool((live.get("quiescent_view") or {}).get("quiescent"))
        if hs_ok and ev_ok and q_ok:
            return _build_wait_receipt("matched", batch, matched_event=matched_ev, live=live, elapsed_ms=elapsed, cursor_gap_override=saw_cursor_gap)
        if spec["etypes"] and not ev_ok and saw_cursor_gap:
            return _build_wait_receipt("cursor_gap", batch, live=live, elapsed_ms=elapsed, cursor_gap_override=True)
        if pid_dead:
            return _build_wait_receipt("owner_dead", batch, live=live, elapsed_ms=elapsed, cursor_gap_override=saw_cursor_gap)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _build_wait_receipt("timed_out", batch, live=live, elapsed_ms=elapsed, cursor_gap_override=saw_cursor_gap)
        time.sleep(min(spec["poll"], remaining))
