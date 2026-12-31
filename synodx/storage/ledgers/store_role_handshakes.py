"""Layer 3: Lock-safe handshake ledger storage and atomic reciprocal write-set fencing."""

from __future__ import annotations

import contextlib
import copy
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.runtime.io_primitives import (
    HEX64_LOWER_RE,
    release_nonblocking_lease,
    try_acquire_nonblocking_lease,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.fencing.disjoint_writeset_claims import (
    ClaimConflictError,
    normalize_writeset,
    writesets_overlap,
)
from synodx.storage.ledgers.store_locked_json import atomic_write_bytes, canonical_json, locked_file

HANDSHAKE_LEDGER_SCHEMA = "role-handshake-ledger/1"
_ACTIVE_OCCUPANCIES = frozenset({"held", "fenced_stop_unproven"})
_LOCAL_LEASE_LOCK = threading.Lock()
_ACTIVE_LOCAL_LEASES: set[str] = set()


class RoleHandshakeLedgerCorruptError(ValueError):
    code = "handshake_ledger_corrupt"

    def __init__(self, message: str = "handshake_ledger_corrupt") -> None:
        super().__init__(message)


class RoleHandshakeLedgerLockError(OSError):
    code = "handshake_ledger_lock_failed"

    def __init__(self, message: str = "handshake_ledger_lock_failed") -> None:
        super().__init__(message)


def empty_handshake_ledger() -> dict:
    return {
        "schema": HANDSHAKE_LEDGER_SCHEMA,
        "handshakes": {},
        "idempotency_index": {},
        "scheduler_leases": {},
        "session_telemetry": {},
    }


def default_handshake_ledger_path(project_root: Path | str) -> Path:
    root = Path(project_root)
    reject_reparse_chain(root)
    if is_reparse_point(root):
        raise RoleHandshakeLedgerCorruptError("unsafe_project_root")
    runtime_dir = resolve_project_runtime_dir(root)
    reject_reparse_chain(runtime_dir)
    target = runtime_dir / "handshakes" / "ledger.json"
    reject_reparse_chain(target)
    return target


def validate_handshake_ledger(payload: object) -> dict:
    if not isinstance(payload, dict) or payload.get("schema") != HANDSHAKE_LEDGER_SCHEMA:
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_schema")
    handshakes, idem = payload.get("handshakes"), payload.get("idempotency_index")
    leases = payload.get("scheduler_leases", {})
    telemetry = payload.get("session_telemetry", {})
    if (not isinstance(handshakes, dict) or not isinstance(idem, dict)
            or not isinstance(leases, dict) or not isinstance(telemetry, dict)):
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_root")
    clean_hs: dict[str, dict] = {}
    for hid, rec in handshakes.items():
        if (not isinstance(hid, str) or not hid.strip() or not isinstance(rec, dict)
                or rec.get("handshake_id") != hid
                or isinstance(rec.get("revision"), bool) or not isinstance(rec.get("revision"), int)):
            raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_entry")
        clean_hs[hid] = copy.deepcopy(rec)
    has_arch = "archived_handshakes" in payload
    arch_raw = payload.get("archived_handshakes", {})
    if not isinstance(arch_raw, dict):
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_archived")
    clean_arch: dict[str, dict] = {}
    for ahid, arec in arch_raw.items():
        if (not isinstance(ahid, str) or not ahid.strip() or not isinstance(arec, dict)
                or arec.get("handshake_id") != ahid
                or not isinstance(arec.get("state"), str) or not arec["state"].strip()
                or not isinstance(arec.get("offer_fingerprint"), str)
                or not HEX64_LOWER_RE.fullmatch(arec["offer_fingerprint"])
                or not isinstance(arec.get("archive_sha256"), str)
                or not HEX64_LOWER_RE.fullmatch(arec["archive_sha256"])):
            raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_archived_entry")
        clean_arch[ahid] = copy.deepcopy(arec)
    if set(clean_arch) & set(clean_hs):
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_archived_overlap")
    clean_idem: dict[str, str] = {}
    for key, hid in idem.items():
        if not isinstance(key, str) or not isinstance(hid, str) or (hid not in clean_hs and hid not in clean_arch):
            raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_idempotency")
        clean_idem[key] = hid
    clean_leases: dict[str, dict] = {}
    for lid, lrec in leases.items():
        if not isinstance(lid, str) or not lid.strip() or not isinstance(lrec, dict) or lrec.get("lease_id") != lid:
            raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_lease")
        clean_leases[lid] = copy.deepcopy(lrec)
    clean_tel: dict[str, dict] = {}
    for sid, trec in telemetry.items():
        if not isinstance(sid, str) or not sid.strip() or not isinstance(trec, dict):
            raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_telemetry")
        clean_tel[sid] = copy.deepcopy(trec)
    out = {
        "schema": HANDSHAKE_LEDGER_SCHEMA,
        "handshakes": clean_hs,
        "idempotency_index": clean_idem,
        "scheduler_leases": clean_leases,
        "session_telemetry": clean_tel,
    }
    if has_arch:
        out["archived_handshakes"] = clean_arch
    return out


def _read_unlocked(path: Path) -> dict:
    if not path.exists():
        return empty_handshake_ledger()
    reject_reparse_chain(path)
    if is_reparse_point(path) or not path.is_file():
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_not_regular_file")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RoleHandshakeLedgerCorruptError("handshake_ledger_invalid_json") from exc
    return validate_handshake_ledger(loaded)


def _write_unlocked(path: Path, ledger: dict) -> dict:
    validated = validate_handshake_ledger(ledger)
    atomic_write_bytes(path, canonical_json(validated).encode("utf-8"), prefix=".handshake-ledger-")
    return validated


def load_handshake_ledger(ledger_path: Path | str) -> dict:
    path = Path(ledger_path)
    with locked_file(path, lock_error_factory=RoleHandshakeLedgerLockError):
        return _read_unlocked(path)


def mutate_handshake_ledger(
    ledger_path: Path | str,
    mutator: Callable[[dict], tuple[object, Exception | None] | object],
    *,
    timeout_sec: float | None = None,
):
    """Run mutator under file lock; supports committing expiry before raising."""
    path = Path(ledger_path)
    with locked_file(path, lock_error_factory=RoleHandshakeLedgerLockError, timeout_sec=timeout_sec):
        ledger = _read_unlocked(path)
        outcome = mutator(ledger)
        post_error: Exception | None = None
        if isinstance(outcome, tuple) and len(outcome) == 2 and isinstance(outcome[1], Exception):
            result, post_error = outcome
        else:
            result = outcome
        persisted = _write_unlocked(path, ledger)
        if post_error is not None:
            raise post_error
        return persisted, result


def _try_acquire_os_lease(lease_file: Path):
    return try_acquire_nonblocking_lease(lease_file)


def _release_os_lease(handle, lease_file: Path) -> None:
    release_nonblocking_lease(handle, lease_file, unlink=True)


def find_conflicting_handshake_write_claim(
    ledger: Mapping, write_set: Sequence[str], *, exclude_handshake_id: str | None = None,
) -> dict | None:
    norm_ws = normalize_writeset(write_set)
    for hid, rec in sorted((ledger.get("handshakes") or {}).items()):
        if hid == exclude_handshake_id or not isinstance(rec, Mapping):
            continue
        occ, other_ws = rec.get("claim_occupancy"), rec.get("write_set") or ()
        if occ not in _ACTIVE_OCCUPANCIES or not other_ws:
            continue
        if writesets_overlap(norm_ws, other_ws):
            code = "handshake_prior_writer_stop_unproven" if occ == "fenced_stop_unproven" else "handshake_writeset_conflict"
            return {
                "code": code, "conflicting_handshake_id": hid,
                "claim_occupancy": occ, "write_set": list(other_ws),
            }
    return None


def reap_dead_scheduler_leases(handshakes_dir: Path, ledger: dict) -> bool:
    """Remove dead or orphaned scheduler leases whose OS lease lock is not held."""
    leases = ledger.setdefault("scheduler_leases", {})
    if not leases:
        return False
    changed = False
    for lid in sorted(list(leases.keys())):
        rec = leases.get(lid)
        if isinstance(rec, Mapping) and rec.get("state") == "worktree_isolated" and rec.get("stop_unproven") is True:
            continue
        lease_file = handshakes_dir / "leases" / f"{lid}.lease"
        with _LOCAL_LEASE_LOCK:
            local_alive = lid in _ACTIVE_LOCAL_LEASES
        if local_alive:
            continue
        probe = _try_acquire_os_lease(lease_file)
        if probe is not None:
            _release_os_lease(probe, lease_file)
            leases.pop(lid, None)
            changed = True
    return changed


def settle_handshake_ledger_if_dirty(
    ledger_path: Path | str, expiry_fn: Callable[[dict, int], bool], now_ts: int,
    *, timeout_sec: float | None = None,
) -> dict:
    """Settle expired handshakes and dead scheduler leases under lock, writing only if dirty."""
    path = Path(ledger_path)
    with locked_file(path, lock_error_factory=RoleHandshakeLedgerLockError, timeout_sec=timeout_sec):
        ledger = _read_unlocked(path)
        dirty = reap_dead_scheduler_leases(path.parent, ledger)
        for rec in ledger["handshakes"].values():
            if expiry_fn(rec, now_ts):
                dirty = True
        if dirty:
            return _write_unlocked(path, ledger)
        return ledger


def sweep_and_find_conflicting_scheduler_lease(
    handshakes_dir: Path, ledger: dict, write_set: Sequence[str],
) -> dict | None:
    """Reap dead OS scheduler leases and check live leases for write-set overlap."""
    norm_ws = normalize_writeset(write_set)
    reap_dead_scheduler_leases(handshakes_dir, ledger)
    leases = ledger.get("scheduler_leases") or {}
    for lid in sorted(leases.keys()):
        rec = leases[lid]
        raw_ws = rec.get("write_set") or ()
        try:
            if raw_ws and not writesets_overlap(norm_ws, raw_ws):
                continue
        except ClaimConflictError:
            pass
        return {
            "code": "scheduler_active_attempt_writeset_conflict",
            "lease_id": lid,
            "write_set": list(raw_ws),
        }
    return None


@contextlib.contextmanager
def scheduler_write_claim_scope(
    project_root: Path | str, write_set: Sequence[str] | None, *,
    ledger_path: Path | str | None = None,
    wave_control: dict | None = None,
):
    """Atomically check handshake/scheduler conflicts and hold a crash-safe write lease."""
    if not write_set:
        yield None
        return
    norm_ws = normalize_writeset(write_set)
    target = Path(ledger_path) if ledger_path is not None else default_handshake_ledger_path(project_root)
    lid = f"sched-{uuid.uuid4().hex[:12]}"
    lease_file = target.parent / "leases" / f"{lid}.lease"
    handle = None
    with locked_file(target, lock_error_factory=RoleHandshakeLedgerLockError):
        ledger = _read_unlocked(target)
        before_leases = set(ledger.get("scheduler_leases") or ())
        conflict = (
            find_conflicting_handshake_write_claim(ledger, norm_ws)
            or sweep_and_find_conflicting_scheduler_lease(target.parent, ledger, norm_ws)
        )
        if conflict is not None:
            if set(ledger.get("scheduler_leases") or ()) != before_leases:
                _write_unlocked(target, ledger)
        else:
            handle = _try_acquire_os_lease(lease_file)
            if handle is None:
                raise RoleHandshakeLedgerLockError("scheduler_lease_lock_failed")
            with _LOCAL_LEASE_LOCK:
                _ACTIVE_LOCAL_LEASES.add(lid)
            ledger.setdefault("scheduler_leases", {})[lid] = {
                "lease_id": lid,
                "write_set": list(norm_ws),
                "owner_pid": os.getpid(),
                "acquired_at": int(time.time()),
            }
            _write_unlocked(target, ledger)
    if conflict is not None:
        yield conflict
        return
    if isinstance(wave_control, dict):
        wave_control["lease_id"] = lid
    try:
        yield None
    finally:
        iso_ws = wave_control.get("isolate_write_set") if isinstance(wave_control, dict) else None
        with contextlib.suppress(Exception):
            with locked_file(target, lock_error_factory=RoleHandshakeLedgerLockError):
                latest = _read_unlocked(target)
                leases = latest.get("scheduler_leases") or {}
                if iso_ws and lid in leases:
                    leases[lid].update({"state": "worktree_isolated", "stop_unproven": True, "write_set": list(normalize_writeset(iso_ws))})
                    _write_unlocked(target, latest)
                elif leases.pop(lid, None) is not None:
                    _write_unlocked(target, latest)
        with _LOCAL_LEASE_LOCK:
            _ACTIVE_LOCAL_LEASES.discard(lid)
        _release_os_lease(handle, lease_file)


def get_or_init_session_telemetry(ledger: dict, session_id: str) -> dict:
    table = ledger.setdefault("session_telemetry", {})
    row = table.get(session_id)
    if not isinstance(row, dict):
        row = {
            "handshake_turns": 0, "delivered_wp_count": 0,
            "consecutive_rework_count": 0, "observed_context_ratio": 0.0,
            "observed_request_bytes": 0,
        }
        table[session_id] = row
    return row


def update_session_pressure_monotonic(
    ledger: dict, session_id: str, *,
    context_ratio: object = None, request_bytes: object = None,
) -> dict:
    row = get_or_init_session_telemetry(ledger, session_id)
    if context_ratio is not None:
        if isinstance(context_ratio, bool) or not isinstance(context_ratio, (int, float)):
            raise ValueError("invalid_observed_context_ratio")
        val = float(context_ratio)
        if not math.isfinite(val) or not (0.0 <= val <= 1.0):
            raise ValueError("invalid_observed_context_ratio")
        row["observed_context_ratio"] = max(float(row.get("observed_context_ratio", 0.0)), val)
    if request_bytes is not None:
        if isinstance(request_bytes, bool) or not isinstance(request_bytes, int) or request_bytes < 0:
            raise ValueError("invalid_observed_request_bytes")
        row["observed_request_bytes"] = max(int(row.get("observed_request_bytes", 0)), request_bytes)
    return row


def record_committed_handshake_telemetry(
    ledger: dict, *, actor_session_id: str, action: str, kind: str,
    verdict: str | None = None, bound_receiver_session_id: str | None = None,
) -> None:
    if action in ("offer", "ack", "request_input", "supply_input", "deliver", "respond"):
        actor_row = get_or_init_session_telemetry(ledger, actor_session_id)
        actor_row["handshake_turns"] = int(actor_row.get("handshake_turns", 0)) + 1
        if action == "deliver" and kind in ("wp_delegation", "handoff_continuation"):
            actor_row["delivered_wp_count"] = int(actor_row.get("delivered_wp_count", 0)) + 1
    if action == "respond" and kind in ("wp_delegation", "handoff_continuation") and bound_receiver_session_id:
        w_row = get_or_init_session_telemetry(ledger, bound_receiver_session_id)
        if verdict == "accepted":
            w_row["consecutive_rework_count"] = 0
        elif verdict in ("changes_requested", "rejected"):
            w_row["consecutive_rework_count"] = int(w_row.get("consecutive_rework_count", 0)) + 1


def check_project_handshake_write_conflict(
    project_root: Path | str, write_set: Sequence[str], *,
    ledger_path: Path | str | None = None,
) -> dict | None:
    if not write_set:
        return None
    target = Path(ledger_path) if ledger_path is not None else default_handshake_ledger_path(project_root)
    if not target.exists():
        return None
    with locked_file(target, lock_error_factory=RoleHandshakeLedgerLockError):
        ledger = _read_unlocked(target)
        before = set(ledger.get("scheduler_leases") or ())
        res = (
            find_conflicting_handshake_write_claim(ledger, write_set)
            or sweep_and_find_conflicting_scheduler_lease(target.parent, ledger, write_set)
        )
        if set(ledger.get("scheduler_leases") or ()) != before:
            _write_unlocked(target, ledger)
        return res
