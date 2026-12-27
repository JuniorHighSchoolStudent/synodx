"""Layer 5: descendant process-tree stop proof with fail-closed identity checks."""
from __future__ import annotations
import ctypes, os, signal, subprocess, time
from pathlib import Path
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.telemetry.watchdog.watchdog_runtime_telemetry import _pid_create_time_ns, is_pid_alive
BOUND_STOP_PROOF_SCHEMA = "bound-stop-proof/1"
_BOUND_IDENTITY_FIELDS = ("attempt_id", "session_id", "owner_pid", "create_time_ns", "lease_epoch", "worktree_path")
_INSPECTOR_KEYS = ("alive_fn", "create_time_fn", "descendants_fn", "terminate_pid_fn", "grace_sec")
class ProcessSnapshotError(RuntimeError):
    pass
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong), ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260),
    ]
def _win_snapshot_pairs(strict: bool = False) -> list:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel.CreateToolhelp32Snapshot.argtypes = (ctypes.c_ulong, ctypes.c_ulong)
    kernel.Process32FirstW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W))
    kernel.Process32NextW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W))
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if handle in (None, 0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        if strict:
            raise ProcessSnapshotError("process_snapshot_unavailable")
        return []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        pairs = []
        ok = kernel.Process32FirstW(handle, ctypes.byref(entry))
        if strict and not ok:
            raise ProcessSnapshotError("process_snapshot_unavailable")
        while ok:
            pairs.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID)))
            ok = kernel.Process32NextW(handle, ctypes.byref(entry))
        return pairs
    finally:
        kernel.CloseHandle(handle)
def _posix_snapshot_pairs(strict: bool = False) -> list:
    try:
        result = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True,
                                timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        if strict:
            raise ProcessSnapshotError("process_snapshot_unavailable")
        return []
    if strict and result.returncode != 0:
        raise ProcessSnapshotError("process_snapshot_unavailable")
    pairs = []
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pairs.append((int(parts[0]), int(parts[1])))
        except ValueError:
            continue
    if strict and not pairs:
        raise ProcessSnapshotError("process_snapshot_unavailable")
    return pairs
def _snapshot_pairs(snapshot_fn, *, strict: bool = False) -> list:
    if snapshot_fn is not None:
        raw = snapshot_fn()
        if strict and raw is None:
            raise ProcessSnapshotError("process_snapshot_unavailable")
    elif os.name == "nt":
        raw = _win_snapshot_pairs(strict=strict)
    else:
        raw = _posix_snapshot_pairs(strict=strict)
    pairs = []
    for item in raw or []:
        if isinstance(item, dict):
            pid, ppid = item.get("pid"), item.get("ppid")
        else:
            try:
                pid, ppid = item
            except (TypeError, ValueError):
                continue
        if type(pid) is int and type(ppid) is int:
            pairs.append((pid, ppid))
    return pairs
def snapshot_descendants(root_pid: int, *, snapshot_fn=None, create_time_fn=None,
                         fail_on_error: bool = False) -> list[dict]:
    if type(root_pid) is not int or root_pid <= 0:
        return []
    children = {}
    for pid, ppid in _snapshot_pairs(snapshot_fn, strict=fail_on_error):
        if pid > 0:
            children.setdefault(ppid, []).append(pid)
    stamp = create_time_fn or _pid_create_time_ns
    seen, queue, out = {root_pid}, [root_pid], []
    while queue:
        parent = queue.pop(0)
        for child in children.get(parent, []):
            if child in seen:
                continue
            seen.add(child)
            queue.append(child)
            try:
                created = stamp(child)
            except (OSError, TypeError, ValueError):
                created = None
            out.append({"pid": child, "create_time_ns": created})
    return out
def terminate_pid_tree(pid: int, *, grace_sec: float = 1.0) -> bool:
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    grace = max(0.0, float(grace_sec))
    if os.name == "nt":
        try:
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], shell=False,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=10 + grace, check=False)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return not is_pid_alive(pid)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.02)
    if is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and is_pid_alive(pid):
            time.sleep(0.02)
    return not is_pid_alive(pid)
def _descendant_entries(pid, descendants_fn, originals):
    entries = []
    for item in reversed(list(descendants_fn(pid) or [])):
        if isinstance(item, dict):
            dpid, created = item.get("pid"), item.get("create_time_ns")
        elif isinstance(item, (tuple, list)) and item:
            dpid, created = item[0], item[1] if len(item) > 1 else None
        else:
            continue
        if type(dpid) is not int or dpid <= 0:
            continue
        entries.append(originals.get(dpid) or {"pid": dpid, "create_time_ns": created})
    return entries
def _order_records(records, descendants_fn) -> list:
    originals, ordered, seen = {}, [], set()
    for item in records or []:
        if isinstance(item, dict) and type(item.get("pid")) is int and item["pid"] > 0:
            originals.setdefault(item["pid"], {"pid": item["pid"], "create_time_ns": item.get("create_time_ns")})
    for item in records or []:
        if not isinstance(item, dict) or type(item.get("pid")) is not int or item["pid"] <= 0:
            continue
        pid = item["pid"]
        for entry in _descendant_entries(pid, descendants_fn, originals):
            if entry["pid"] not in seen:
                seen.add(entry["pid"])
                ordered.append(dict(entry))
        if pid not in seen:
            seen.add(pid)
            ordered.append(dict(originals.get(pid, item)))
    return ordered
def _verify_one(rec, alive_fn, create_time_fn, terminate_pid_fn):
    pid, expected = rec["pid"], rec.get("create_time_ns")
    if not alive_fn(pid):
        return None, None
    current = create_time_fn(pid)
    if expected is None or current is None:
        return "unknown_process_identity", pid
    if current != expected:
        return None, None
    terminate_pid_fn(pid)
    if not alive_fn(pid):
        return None, None
    after = create_time_fn(pid)
    if after is None or after == expected:
        return "descendant_still_alive", pid
    return None, None
def verify_or_terminate_process_set(records: list[dict], *, grace_sec: float = 1.0,
                                    alive_fn=None, create_time_fn=None, descendants_fn=None,
                                    terminate_pid_fn=None, terminate: bool = True) -> dict:
    alive = alive_fn or is_pid_alive
    stamp = create_time_fn or _pid_create_time_ns
    descendants = descendants_fn or snapshot_descendants
    if terminate:
        terminator = terminate_pid_fn or (lambda pid: terminate_pid_tree(pid, grace_sec=grace_sec))
    else:
        terminator = lambda pid: None
    ordered = _order_records(records, descendants)
    unproven, reason = [], None
    for rec in ordered:
        found, pid = _verify_one(rec, alive, stamp, terminator)
        if found is None:
            continue
        unproven.append(pid)
        if found == "unknown_process_identity":
            reason = found
            break
        if reason is None:
            reason = found
    return {"qualified_stop_proven": not unproven,
            "reason": "verified_stopped" if not unproven else reason,
            "unproven_pids": unproven, "checked_count": len(ordered)}


def _normalize_worktree(value, base=None) -> str | None:
    if value is None:
        return None
    try:
        text = os.fspath(value)
    except TypeError:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    path = Path(text)
    if not path.is_absolute() and base is not None:
        path = Path(base) / path
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(os.fspath(path)))
    return os.path.normcase(os.fspath(resolved))


def _bound_proof_base(attempt_id: str, record: dict | None) -> dict:
    record = record if isinstance(record, dict) else None
    identity = None
    if record is not None:
        identity = {field: record.get(field) for field in _BOUND_IDENTITY_FIELDS}
    return {
        "schema": BOUND_STOP_PROOF_SCHEMA,
        "attempt_id": attempt_id,
        "session_id": None if record is None else record.get("session_id"),
        "owner_pid": None if record is None else record.get("owner_pid"),
        "create_time_ns": None if record is None else record.get("create_time_ns"),
        "lease_epoch": None if record is None else record.get("lease_epoch"),
        "worktree_path": None if record is None else record.get("worktree_path"),
        "checked_count": 0,
        "unproven_pids": [],
        "qualified_stop_proven": False,
        "reason": "launch_record_missing",
        "registered_launch_digest": None if record is None else canonical_digest(record),
        "bound_identity": identity,
    }


def _inspector_kwargs(inspector) -> dict:
    if inspector is None:
        return {}
    if isinstance(inspector, dict):
        source = inspector
    else:
        source = {key: getattr(inspector, key) for key in _INSPECTOR_KEYS
                  if hasattr(inspector, key)}
    return {key: source[key] for key in _INSPECTOR_KEYS
            if key in source and source[key] is not None}


def _apply_raw_stop_proof(proof: dict, raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    checked = raw.get("checked_count")
    checked = checked if type(checked) is int and checked > 0 else 0
    unproven = raw.get("unproven_pids")
    unproven = list(unproven) if isinstance(unproven, (list, tuple)) else []
    proven = bool(raw.get("qualified_stop_proven")) and checked >= 1
    reason = raw.get("reason")
    reason = reason if isinstance(reason, str) and reason else None
    if proven:
        reason = reason or "verified_stopped"
    elif not reason:
        reason = "checked_count_zero" if checked < 1 else "stop_not_proven"
    elif checked < 1:
        reason = "checked_count_zero"
    proof["checked_count"] = checked
    proof["unproven_pids"] = unproven
    proof["qualified_stop_proven"] = proven
    proof["reason"] = reason
    return proof


def issue_bound_stop_proof(project_root: Path, attempt_id: str, *,
                           expected_lease_epoch: int | None = None,
                           expected_worktree: str | None = None,
                           terminate: bool = False, inspector=None) -> dict:
    """Issue bound stop proof from the persisted launch registry only.

    ``inspector`` may be a mapping or object exposing optional ``alive_fn``,
    ``create_time_fn``, ``descendants_fn``, ``terminate_pid_fn`` and
    ``grace_sec`` overrides for deterministic verification.
    """
    from synodx.telemetry.watchdog.mobile_task_executor_process import load_registered_attempt_launch
    record = load_registered_attempt_launch(project_root, attempt_id)
    owner = record.get("owner_pid") if isinstance(record, dict) else None
    if type(owner) is not int or owner <= 0:
        return _bound_proof_base(attempt_id, None)
    proof = _bound_proof_base(attempt_id, record)
    if expected_lease_epoch is not None and record.get("lease_epoch") != expected_lease_epoch:
        proof["reason"] = "lease_epoch_mismatch"
        return proof
    if expected_worktree is not None:
        actual = _normalize_worktree(record.get("worktree_path"), project_root)
        wanted = _normalize_worktree(expected_worktree, project_root)
        if actual is None or wanted is None or actual != wanted:
            proof["reason"] = "worktree_mismatch"
            return proof
    proc_rec = {"pid": owner, "create_time_ns": record.get("create_time_ns")}
    try:
        kwargs = _inspector_kwargs(inspector)
        raw = verify_or_terminate_process_set([proc_rec], terminate=terminate, **kwargs)
    except Exception:
        proof["reason"] = "stop_proof_failed"
        return proof
    return _apply_raw_stop_proof(proof, raw)


def validate_bound_stop_proof(proof: dict | None, *, expected_attempt_id: str,
                              expected_lease_epoch: int | None = None,
                              expected_worktree: str | None = None) -> tuple[bool, str]:
    """Pure zero-IO validator for a bound stop proof payload."""
    if not isinstance(proof, dict):
        return False, "proof_missing"
    if proof.get("schema") != BOUND_STOP_PROOF_SCHEMA:
        return False, "schema_mismatch"
    if proof.get("attempt_id") != expected_attempt_id:
        return False, "attempt_id_mismatch"
    if proof.get("qualified_stop_proven") is not True:
        return False, "stop_not_proven"
    checked = proof.get("checked_count")
    if type(checked) is not int or checked < 1:
        return False, "checked_count_zero"
    owner = proof.get("owner_pid")
    if type(owner) is not int or owner <= 0:
        return False, "missing_bound_identity"
    create_time = proof.get("create_time_ns")
    if create_time is not None and type(create_time) is not int:
        return False, "missing_bound_identity"
    if "lease_epoch" not in proof:
        return False, "missing_bound_identity"
    lease = proof.get("lease_epoch")
    if lease is not None and type(lease) is not int:
        return False, "missing_bound_identity"
    worktree = proof.get("worktree_path")
    if not isinstance(worktree, str) or not worktree.strip():
        return False, "missing_bound_identity"
    if expected_lease_epoch is not None and lease != expected_lease_epoch:
        return False, "lease_epoch_mismatch"
    if expected_worktree is not None:
        actual = _normalize_worktree(worktree)
        wanted = _normalize_worktree(expected_worktree)
        if actual is None or wanted is None or actual != wanted:
            return False, "worktree_mismatch"
    identity = proof.get("bound_identity")
    if identity is not None:
        if not isinstance(identity, dict):
            return False, "missing_bound_identity"
        for field in _BOUND_IDENTITY_FIELDS:
            if field == "session_id" and field not in identity:
                continue
            if identity.get(field) != proof.get(field):
                return False, "bound_identity_mismatch"
    return True, "valid"
