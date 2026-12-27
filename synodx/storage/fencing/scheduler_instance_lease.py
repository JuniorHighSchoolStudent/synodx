"""Layer 3: cross-process scheduler instance lease bound to epochs.json and the journal lock."""
from __future__ import annotations
import ctypes, json, os, secrets, time
from pathlib import Path
from synodx.storage.fencing.epoch_authority_registry import load_epochs_unlocked, shared_advance_epoch, shared_revoke_token
from synodx.storage.fencing.journal_fencing_primitives import FencingError, _lock_journal_file, _pin_and_ensure_parents
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json
LEASE_SCHEMA = "scheduler-instance-lease/1"
LEASE_CLOCK_SOURCE = "wall_utc_epoch_sec"
class LeaseError(ValueError):
    _defaults = ("lease_error", 400)
    def __init__(self, code=None, message="", *, status_code=None):
        default_code, default_status = self._defaults
        self.code = default_code if code is None else code
        self.status_code = default_status if status_code is None else status_code
        super().__init__(message or self.code)
class LeaseConflictError(LeaseError):
    _defaults = ("lease_conflict", 409)
class LeaseTakeoverBlockedError(LeaseError):
    _defaults = ("lease_takeover_blocked", 409)
class LeaseCorruptError(LeaseError):
    def __init__(self, message=""):
        super().__init__("lease_corrupt", message, status_code=500)
class LeaseFencingError(LeaseError):
    _defaults = ("unsupported_platform_fencing", 501)
def lease_state_path(turns_dir) -> Path:
    return Path(turns_dir) / "lease" / "state.json"
def lease_journal_dir(turns_dir) -> Path:
    return Path(turns_dir) / "journal"
def _validate_ttl(ttl_sec) -> float:
    if isinstance(ttl_sec, bool) or not isinstance(ttl_sec, (int, float)) or not 5.0 <= float(ttl_sec) <= 300.0:
        raise LeaseError("invalid_ttl_sec", status_code=400)
    return float(ttl_sec)
def _require_windows(platform_name) -> None:
    if (os.name if platform_name is None else platform_name) != "nt":
        raise LeaseFencingError("unsupported_platform_fencing", status_code=501)
def _default_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    code = ctypes.c_ulong()
    try:
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and int(code.value) == 259
    finally:
        kernel.CloseHandle(handle)
def _read_lease(path: Path):
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LeaseCorruptError("lease_state_unreadable") from exc
    valid = (isinstance(payload, dict) and payload.get("schema") == LEASE_SCHEMA
             and isinstance(payload.get("instance_id"), str) and bool(payload["instance_id"].strip())
             and isinstance(payload.get("child_processes"), list) and type(payload.get("epoch")) is int
             and type(payload.get("lease_expires_at")) in (int, float) and payload.get("released") in (True, False))
    if not valid:
        raise LeaseCorruptError("lease_state_invalid")
    return payload
def _load_epochs(journal: Path) -> dict:
    try:
        return load_epochs_unlocked(journal)
    except FencingError as exc:
        if exc.code == "unsupported_platform_fencing":
            raise LeaseFencingError("unsupported_platform_fencing", status_code=501) from exc
        raise LeaseCorruptError(str(exc.code)) from exc
def _epoch_diverged(lease, entry) -> bool:
    return bool(lease is not None and (int(entry.get("max_epoch") or 0) if entry else 0) > int(lease.get("epoch") or 0))
_entry_current = lambda entry, instance_id, epoch: bool(entry and entry.get("owner_id") == instance_id and entry.get("epoch") == epoch)
def _owner_live(lease: dict, alive_fn, create_time_fn) -> bool:
    if not alive_fn(lease.get("owner_pid")):
        return False
    expected = lease.get("owner_create_time_ns")
    current = create_time_fn(lease.get("owner_pid")) if create_time_fn is not None else None
    return expected is None or current is None or current == expected
def _new_lease(project_id, instance_id, owner_pid, owner_create_time_ns, epoch, claim_id, now, ttl) -> dict:
    return {"schema": LEASE_SCHEMA, "work_ref": f"scheduler-hub:{project_id}", "project_id": project_id, "instance_id": instance_id,
            "owner_pid": owner_pid, "owner_create_time_ns": owner_create_time_ns, "epoch": epoch, "claim_id": claim_id,
            "lease_clock_source": LEASE_CLOCK_SOURCE, "acquired_at": now, "lease_expires_at": now + ttl, "child_processes": [], "released": False}
def read_lease_state(turns_dir, *, project_id: str):
    journal = lease_journal_dir(turns_dir)
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease = _read_lease(lease_state_path(turns_dir))
        if lease is None:
            return None
        entry = _load_epochs(journal).get(f"scheduler-hub:{project_id}")
        state = "released" if lease.get("released") else "active"
        return {**lease, "state": "epoch_diverged_stale" if _epoch_diverged(lease, entry) else state}


def _read_epochs_readonly(epochs_path: Path) -> dict:
    try:
        payload = json.loads(epochs_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise LeaseCorruptError("epochs_unreadable") from None
    if not isinstance(payload, dict):
        raise LeaseCorruptError("epochs_invalid")
    return payload


def _is_legacy_lease_fixture(raw) -> bool:
    if not isinstance(raw, dict) or any(
            key in raw for key in ("schema", "project_id", "instance_id")):
        return False
    epoch, pid = raw.get("epoch"), raw.get("owner_pid")
    claim_id, expires = raw.get("claim_id"), raw.get("lease_expires_at")
    return (type(epoch) is int and epoch >= 1
            and type(pid) is int and pid >= 1
            and isinstance(claim_id, str) and bool(claim_id.strip())
            and type(expires) in (int, float)
            and type(raw.get("released")) is bool)


def peek_lease_state(turns_dir, *, project_id: str) -> dict | None:
    """Read lease state without creating files, directories, or lock artifacts."""
    lease_path = lease_state_path(turns_dir)
    if not lease_path.is_file():
        return None
    try:
        raw = json.loads(lease_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LeaseCorruptError("lease_state_invalid") from exc
    if _is_legacy_lease_fixture(raw):
        return None
    lease = _read_lease(lease_path)
    if lease is None:
        return None
    if str(lease.get("project_id") or "").strip() != str(project_id or "").strip():
        return {"state": "unknown"}
    entry = None
    epochs_path = lease_journal_dir(turns_dir) / "epochs.json"
    if epochs_path.is_file():
        epochs = _read_epochs_readonly(epochs_path)
        entry = epochs.get(f"scheduler-hub:{str(project_id or '').strip()}")
    state = "released" if lease.get("released") else "active"
    return {**lease, "state": "epoch_diverged_stale" if _epoch_diverged(lease, entry) else state}
def _renew_current(lease, instance_id, active_epoch, now, ttl, path):
    if (lease is None or lease.get("released") or lease.get("instance_id") != instance_id
            or active_epoch is None or lease.get("epoch") != active_epoch):
        return None
    updated = {**lease, "lease_expires_at": now + ttl}
    atomic_write_compact_json(path, updated)
    return updated
def acquire_or_renew_lease(turns_dir, *, project_id: str, instance_id: str, owner_pid: int,
                           owner_create_time_ns, ttl_sec=15.0, now_ts=None,
                           alive_fn=None, create_time_fn=None, platform_name=None) -> dict:
    _require_windows(platform_name)
    ttl, now = _validate_ttl(ttl_sec), float(time.time() if now_ts is None else now_ts)
    journal, path = lease_journal_dir(turns_dir), lease_state_path(turns_dir)
    work_ref, alive = f"scheduler-hub:{project_id}", alive_fn or _default_alive
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease = _read_lease(path)
        entry = _load_epochs(journal).get(work_ref)
        active_epoch = entry.get("epoch") if entry else None
        renewed = _renew_current(lease, instance_id, active_epoch, now, ttl, path)
        if renewed is not None:
            return renewed
        stale_owner = (lease is not None and not lease.get("released")
                       and now <= float(lease["lease_expires_at"]))
        if stale_owner and _owner_live(lease, alive, create_time_fn):
            raise LeaseConflictError("lease_owner_still_active", status_code=409)
        claim_id, base = "lease-" + secrets.token_hex(8), int(entry["max_epoch"]) if entry else 0
        new_epoch, _scope = shared_advance_epoch(journal, work_ref, claim_id, instance_id,
                                                 min_base_epoch=base, require_owner_match=False)
        new_lease = _new_lease(project_id, instance_id, owner_pid, owner_create_time_ns, new_epoch, claim_id, now, ttl)
        atomic_write_compact_json(path, new_lease)
        return new_lease
def is_lease_current(turns_dir, *, project_id: str, instance_id: str, epoch: int, now_ts=None) -> bool:
    now, journal = float(time.time() if now_ts is None else now_ts), lease_journal_dir(turns_dir)
    work_ref = f"scheduler-hub:{project_id}"
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease = _read_lease(lease_state_path(turns_dir))
        entry = _load_epochs(journal).get(work_ref)
    if (lease is None or lease.get("released") or lease.get("instance_id") != instance_id
            or lease.get("epoch") != epoch or now > float(lease.get("lease_expires_at") or 0)):
        return False
    return _entry_current(entry, instance_id, epoch)
def _current_for_update(path, journal, work_ref, instance_id, epoch) -> dict:
    lease, entry = _read_lease(path), _load_epochs(journal).get(work_ref)
    if (lease is None or lease.get("released")
            or lease.get("instance_id") != instance_id or lease.get("epoch") != epoch
            or not _entry_current(entry, instance_id, epoch)):
        raise LeaseConflictError("epoch_diverged_stale", status_code=409)
    return lease
def _rewrite_children(turns_dir, project_id, instance_id, epoch, rewrite) -> dict:
    journal, path = lease_journal_dir(turns_dir), lease_state_path(turns_dir)
    work_ref = f"scheduler-hub:{project_id}"
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease = _current_for_update(path, journal, work_ref, instance_id, epoch)
        updated = {**lease, "child_processes": rewrite(list(lease["child_processes"]))}
        atomic_write_compact_json(path, updated)
        return updated
def record_child_process(turns_dir, *, project_id: str, instance_id: str, epoch: int,
                         turn_id: str, pid: int, create_time_ns) -> dict:
    def add(children):
        kept = [item for item in children if not (isinstance(item, dict) and item.get("pid") == pid)]
        kept.append({"turn_id": turn_id, "pid": pid, "create_time_ns": create_time_ns})
        return kept
    return _rewrite_children(turns_dir, project_id, instance_id, epoch, add)
def remove_child_process(turns_dir, *, project_id: str, instance_id: str, epoch: int, pid: int) -> dict:
    def drop(children):
        return [item for item in children if not (isinstance(item, dict) and item.get("pid") == pid)]
    return _rewrite_children(turns_dir, project_id, instance_id, epoch, drop)
def _takeover_records(lease, alive_fn) -> list:
    if lease is None:
        return []
    owner_pid = lease.get("owner_pid")
    live_owner = type(owner_pid) is int and owner_pid > 0 and alive_fn(owner_pid)
    records = [{"pid": owner_pid, "create_time_ns": lease.get("owner_create_time_ns")}] if live_owner else []
    for child in lease.get("child_processes") or []:
        if isinstance(child, dict) and type(child.get("pid")) is int and child["pid"] > 0:
            records.append({"pid": child["pid"], "create_time_ns": child.get("create_time_ns")})
    return records
def takeover_stale_lease(turns_dir, *, project_id: str, new_instance_id: str, new_owner_pid: int,
                         new_owner_create_time_ns, stop_proof_fn, ttl_sec=15.0, now_ts=None,
                         alive_fn=None, create_time_fn=None, platform_name=None) -> dict:
    _require_windows(platform_name)
    ttl, now = _validate_ttl(ttl_sec), float(time.time() if now_ts is None else now_ts)
    journal, path = lease_journal_dir(turns_dir), lease_state_path(turns_dir)
    work_ref, alive = f"scheduler-hub:{project_id}", alive_fn or _default_alive
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease = _read_lease(path)
        entry = _load_epochs(journal).get(work_ref)
        diverged = _epoch_diverged(lease, entry)
        stale_owner = (lease is not None and not lease.get("released") and not diverged
                       and now <= float(lease["lease_expires_at"]))
        if stale_owner and _owner_live(lease, alive, create_time_fn):
            raise LeaseConflictError("lease_owner_still_active", status_code=409)
        proof = stop_proof_fn(_takeover_records(lease, alive))
        if not isinstance(proof, dict) or proof.get("qualified_stop_proven") is not True:
            proof = proof if isinstance(proof, dict) else {}
            return {"taken_over": False, "blocked": True, "reason": str(proof.get("reason") or "stop_unproven"),
                    "unproven_children": list(proof.get("unproven_pids") or [])}
        claim_id = "lease-" + secrets.token_hex(8)
        previous_epoch = int(entry.get("max_epoch") or 0) if entry else 0
        new_epoch, _scope = shared_advance_epoch(journal, work_ref, claim_id, new_instance_id,
                                                 min_base_epoch=previous_epoch, require_owner_match=False)
        new_lease = _new_lease(project_id, new_instance_id, new_owner_pid, new_owner_create_time_ns,
                               new_epoch, claim_id, now, ttl)
        atomic_write_compact_json(path, new_lease)
        return {"taken_over": True, "blocked": False, "previous_epoch": previous_epoch,
                "epoch": new_epoch, "lease": new_lease}
def release_lease(turns_dir, *, project_id: str, instance_id: str, epoch: int) -> bool:
    journal, path = lease_journal_dir(turns_dir), lease_state_path(turns_dir)
    work_ref = f"scheduler-hub:{project_id}"
    with _pin_and_ensure_parents(journal, ["journal"]), _lock_journal_file(journal):
        lease, entry = _read_lease(path), _load_epochs(journal).get(work_ref)
        if (lease is None or lease.get("released") or lease.get("instance_id") != instance_id
                or lease.get("epoch") != epoch or not _entry_current(entry, instance_id, epoch)):
            return False
        try:
            shared_revoke_token(journal, work_ref, instance_id, (lease.get("claim_id"), epoch))
        except FencingError as exc:
            raise LeaseCorruptError(str(exc.code)) from exc
        atomic_write_compact_json(path, {**lease, "released": True})
        return True
