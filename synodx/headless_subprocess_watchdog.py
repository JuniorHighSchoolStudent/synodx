import ctypes
import math
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager

from .headless_isolation_policy import (
    DEFAULT_HEADLESS_ENV, WatchdogConfigError, WatchdogTamperError,
    build_headless_env, compile_headless_argv, diff_protected_paths,
    is_link_or_reparse, sha256_file, snapshot_protected_paths,
)
from .watchdog_runtime_telemetry import record_watched_finish, record_watched_start

_is_link = is_link_or_reparse
_sha256 = sha256_file
_diff_protected = diff_protected_paths

_LIVENESS_MODES = frozenset({"stdout_stream", "process_activity", "wall_only"})
_ACTIVITY_UNKNOWN = object()
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class WatchdogExecutionError(RuntimeError):
    def __init__(self, code: str, outcome: dict, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.outcome = outcome


@contextmanager
def _managed_tempdir(prefix):
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        yield path
    finally:
        for attempt in range(5):
            try:
                shutil.rmtree(path)
                break
            except OSError:
                if attempt == 4:
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    time.sleep(0.03)


def _resolve_paths(cwd, scratch, artifact_arg):
    workdir = scratch
    if scratch is None and cwd is not None:
        try:
            workdir = os.fspath(cwd)
            if "\x00" in os.fsdecode(workdir) or not os.path.isdir(workdir) or is_link_or_reparse(workdir):
                raise WatchdogConfigError("invalid_cwd")
        except (TypeError, ValueError, OSError) as exc:
            raise WatchdogConfigError("invalid_cwd") from exc
    artifact = None
    if artifact_arg is not None:
        try:
            artifact = os.fsdecode(os.fspath(artifact_arg))
            if not artifact.strip() or "\x00" in artifact:
                raise WatchdogConfigError("invalid_artifact_path")
            if not os.path.isabs(artifact):
                artifact = os.path.join(os.fsdecode(workdir or os.getcwd()), artifact)
        except (TypeError, ValueError, OSError) as exc:
            raise WatchdogConfigError("invalid_artifact_path") from exc
    return workdir, artifact


def _valid_artifact(artifact, validator) -> bool:
    if artifact is None:
        return True
    try:
        if not os.path.lexists(artifact) or _is_link(artifact) or not os.path.isfile(artifact):
            return False
        raw = pathlib.Path(artifact).read_bytes()
        if not raw:
            return False
        return True if validator is None else validator(raw) is True
    except Exception:
        return False


def _taskkill(pid, force, timeout):
    args = ["taskkill"] + (["/F"] if force else []) + ["/T", "/PID", str(pid)]
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _graceful_stage(proc, grace):
    if os.name == "nt":
        return _taskkill(proc.pid, False, min(10.0, max(2.0, grace)))
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    return None


def _group_cleared(pid, wait: float = 0.0) -> bool:
    """True only when a killpg(pid, 0) probe finds no group member left; wait retries briefly."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.killpg(pid, 0)  # probe: ProcessLookupError means no member left
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _force_stage(proc):
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return None
    res = _taskkill(proc.pid, True, 10)
    if proc.poll() is None:
        proc.kill()
    return res


def terminate_process_tree(proc, *, graceful_sec: float = 0.0) -> tuple[bool, bool]:
    if proc.poll() is not None and (os.name == "nt" or _group_cleared(proc.pid)):
        return (False, True)
    try:
        grace = 0.0 if isinstance(graceful_sec, bool) else float(graceful_sec)
    except (TypeError, ValueError, OverflowError):
        grace = 0.0
    if not math.isfinite(grace) or grace <= 0:
        grace = 0.0
    if grace > 0:
        staged = _graceful_stage(proc, grace)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is not None and (staged is not None and staged.returncode == 0
                                        if os.name == "nt" else _group_cleared(proc.pid)):
            return (True, True)
    forced = _force_stage(proc)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    proven = proc.poll() is not None
    if os.name == "nt":
        return (True, proven and forced is not None and forced.returncode == 0)
    return (True, proven and _group_cleared(proc.pid, 0.3))


def _validate_timeouts(idle, wall, poll, grace):
    for value, allow_zero in ((idle, False), (wall, False), (poll, False), (grace, True)):
        try:
            valid = not isinstance(value, bool) and math.isfinite(value) and (value >= 0 if allow_zero else value > 0)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise WatchdogConfigError("invalid_timeout")


def _artifact_stat(artifact):
    try:
        if artifact is not None and os.path.isfile(artifact):
            st = os.stat(artifact)
            return st.st_size, st.st_mtime_ns
    except OSError:
        pass
    return None


class _FILETIME(ctypes.Structure):
    _fields_ = (("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong))


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    )


def _sample_windows_activity(pid):
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.GetProcessTimes.restype = ctypes.c_int
    kernel.GetProcessTimes.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    )
    kernel.GetProcessIoCounters.restype = ctypes.c_int
    kernel.GetProcessIoCounters.argtypes = (ctypes.c_void_p, ctypes.POINTER(_IO_COUNTERS))
    kernel.CloseHandle.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        created, exited, kernel_time, user_time = (
            _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME())
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return None
        io = _IO_COUNTERS()
        if not kernel.GetProcessIoCounters(handle, ctypes.byref(io)):
            return None
        cpu = (kernel_time.dwHighDateTime << 32) | kernel_time.dwLowDateTime
        cpu += (user_time.dwHighDateTime << 32) | user_time.dwLowDateTime
        return (cpu, io.ReadTransferCount, io.WriteTransferCount, io.OtherTransferCount)
    finally:
        kernel.CloseHandle(handle)


def _sample_posix_activity(pid):
    try:
        text = pathlib.Path(f"/proc/{int(pid)}/stat").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    fields = text.rpartition(")")[2].split()
    try:
        return (int(fields[11]) + int(fields[12]),)
    except (IndexError, ValueError):
        return None


def _sample_process_activity(pid):
    """Best-effort CPU/IO counters for liveness sampling; None when unavailable."""
    try:
        return _sample_windows_activity(pid) if os.name == "nt" else _sample_posix_activity(pid)
    except Exception:
        return None


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = (("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong),
                ("th32ProcessID", ctypes.c_ulong), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
                ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260))


def _windows_process_parents() -> dict:
    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel.CreateToolhelp32Snapshot.argtypes = (ctypes.c_ulong, ctypes.c_ulong)
    kernel.Process32FirstW.restype = kernel.Process32NextW.restype = ctypes.c_int
    entry_ptr = ctypes.POINTER(_PROCESSENTRY32W)
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = (ctypes.c_void_p, entry_ptr)
    kernel.CloseHandle.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise OSError("process_snapshot_failed")
    entry, parents = _PROCESSENTRY32W(), {}
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return parents


def _posix_process_parents() -> dict:
    parents = {}
    for path in pathlib.Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = path.read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
            parents[int(path.parent.name)] = int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
    return parents

def sample_process_tree_activity(root_pid: int) -> tuple | None:
    """Aggregate CPU/IO counters over root PID and its live descendants."""
    try:
        parents = _windows_process_parents() if os.name == "nt" else _posix_process_parents()
    except Exception:
        return _sample_process_activity(root_pid)
    children = {}
    for pid, parent in parents.items():
        children.setdefault(parent, []).append(pid)
    ordered, seen, queue = [], {int(root_pid)}, [int(root_pid)]
    while queue:
        pid = queue.pop(0)
        ordered.append(pid)
        for child in children.get(pid, ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    total = None
    for pid in ordered:
        sample = _sample_process_activity(pid)
        if sample is not None:
            total = tuple(a + b for a, b in zip(total, sample)) if total else tuple(sample)
    return total

def _monitor(proc, readers, artifact, validator, idle, wall, poll, grace, liveness_mode):
    start = last_activity = time.monotonic()
    sizes = (0, 0, None)
    artifact_seen = None
    last_counters = _ACTIVITY_UNKNOWN
    probe_status = "not_applicable" if liveness_mode != "process_activity" else "unavailable"
    while True:
        now = time.monotonic()
        current = tuple(os.fstat(reader.fileno()).st_size for reader in readers) + (_artifact_stat(artifact),)
        if current != sizes:
            sizes, last_activity = current, now
        if proc.poll() is not None:
            age = max(0.0, now - last_activity)
            return "completed", None, False, True, False, start, probe_status, False, round(age, 3)
        if liveness_mode == "process_activity":
            counters = sample_process_tree_activity(proc.pid)
            if counters is not None:
                probe_status = "available"
                if last_counters is not _ACTIVITY_UNKNOWN and counters != last_counters:
                    last_activity = now
                last_counters = counters
        if artifact is not None and _valid_artifact(artifact, validator):
            if artifact_seen is None:
                artifact_seen = now
            if now - artifact_seen >= grace:
                killed, proven = terminate_process_tree(proc)
                age = max(0.0, now - last_activity)
                return "completed", None, killed, proven, True, start, probe_status, False, round(age, 3)
        else:
            artifact_seen = None
        wall_exceeded = now - start >= wall
        idle_exceeded = liveness_mode != "wall_only" and now - last_activity >= idle
        if wall_exceeded or idle_exceeded:
            age = max(0.0, now - last_activity)
            was_active = False
            if wall_exceeded:
                was_active = liveness_mode != "wall_only" and age < idle
                status = "wall_timed_out"
                reason = "wall_timeout_while_active" if was_active else "wall_timeout_exceeded"
            else:
                status = "idle_stalled"
                if liveness_mode == "stdout_stream":
                    reason = "stdout_silent"
                elif probe_status == "available":
                    reason = "stdout_and_process_inactive"
                else:
                    reason = "activity_probe_unavailable"
            killed, proven = terminate_process_tree(proc)
            return status, reason, killed, proven, False, start, probe_status, was_active, round(age, 3)
        time.sleep(poll)


def _arm_runtime_telemetry(proc, argv, workdir, idle, wall, liveness_mode):
    start = time.time()
    run_id = f"wd-{proc.pid}-{int(start * 1000)}"
    try:
        record_watched_start(run_id=run_id, pid=proc.pid, argv=argv, cwd=workdir,
                             idle_timeout_sec=idle, wall_timeout_sec=wall, liveness_mode=liveness_mode)
    except Exception:
        return run_id
    return run_id


def _publish_watchdog_finish(result, outcome):
    try:
        record_watched_finish(
            run_id=result[8], status=outcome["status"], returncode=outcome["returncode"],
            elapsed_sec=outcome["elapsed_sec"], qualified_stop_proven=outcome["qualified_stop_proven"],
            liveness_mode=outcome.get("liveness_mode"), stall_reason=outcome.get("stall_reason"),
        )
    except Exception:
        return


def _launch_and_monitor(argv, env, workdir, io_dir, payload, artifact, validator, idle, wall, poll, grace, stack, liveness_mode):
    out_path = os.path.join(io_dir, "stdout.bin")
    err_path = os.path.join(io_dir, "stderr.bin")
    for path in (out_path, err_path):
        open(path, "wb").close()
    readers = [stack.enter_context(open(path, "rb")) for path in (out_path, err_path)]
    with ExitStack() as handles:
        stdin = subprocess.DEVNULL
        if payload is not None:
            in_path = os.path.join(io_dir, "stdin.bin")
            with open(in_path, "wb") as stream:
                stream.write(bytes(payload))
            stdin = handles.enter_context(open(in_path, "rb"))
        outputs = [handles.enter_context(open(path, "wb")) for path in (out_path, err_path)]
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen(argv, stdin=stdin, stdout=outputs[0], stderr=outputs[1], cwd=workdir, env=env, **kwargs)
        run_id = _arm_runtime_telemetry(proc, argv, workdir, idle, wall, liveness_mode)
    try:
        status, stall_reason, killed, proven, reaped, start, probe_status, was_active, age = _monitor(
            proc, readers, artifact, validator, idle, wall, poll, grace, liveness_mode)
        return (proc, readers, status, stall_reason, killed, proven, reaped, start, run_id,
                probe_status, was_active, age)
    finally:
        if proc.poll() is None:
            terminate_process_tree(proc)


def _outcome(result, artifact, validator, command, scratch, liveness_mode):
    proc, readers, status, stall_reason, killed, proven, reaped, start = result[:8]
    was_active, last_activity_age_sec = result[10], result[11]
    if reaped and not proven:
        status = "stop_unproven"
    if status == "completed" and not reaped and proc.returncode != 0:
        status = "nonzero_exit"
    if status == "completed" and artifact is not None and not _valid_artifact(artifact, validator):
        status = "artifact_invalid"
    try:
        stdout_bytes = readers[0].read()
        stderr_bytes = readers[1].read()
    finally:
        for reader in readers:
            reader.close()
    return {"status": status, "returncode": proc.returncode, "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes, "elapsed_sec": time.monotonic() - start,
            "killed_tree": killed, "reaped_after_artifact": reaped, "qualified_stop_proven": proven,
            "argv": command, "scratch_cwd": scratch,
            "liveness_mode": liveness_mode, "stall_reason": stall_reason,
            "activity_probe_status": result[9],
            "was_active_at_timeout": bool(was_active),
            "last_activity_age_sec": last_activity_age_sec}


def run_watched_headless_subprocess(argv, *, stdin_bytes=None, idle_timeout_sec=60.0, wall_timeout_sec=300.0, liveness_mode: str = "stdout_stream", poll_interval_sec=0.05, isolation_flags=(), base_env=None, blocked_env_keys=(), forced_env=None, cwd=None, use_isolated_scratch_cwd=True, completion_artifact_path=None, artifact_validator=None, artifact_grace_sec=0.3, protected_paths=()) -> dict:
    _validate_timeouts(idle_timeout_sec, wall_timeout_sec, poll_interval_sec, artifact_grace_sec)
    if not isinstance(liveness_mode, str) or liveness_mode not in _LIVENESS_MODES:
        raise WatchdogConfigError("invalid_liveness_mode")
    if stdin_bytes is not None and not isinstance(stdin_bytes, (bytes, bytearray, memoryview)):
        raise WatchdogConfigError("invalid_stdin_payload")
    if artifact_validator is not None and not callable(artifact_validator):
        raise WatchdogConfigError("invalid_probe_callbacks")
    if type(use_isolated_scratch_cwd) is not bool or (use_isolated_scratch_cwd and cwd is not None):
        raise WatchdogConfigError("ambiguous_cwd_policy")
    command = compile_headless_argv(argv, isolation_flags=isolation_flags)
    env = build_headless_env(base_env, blocked_env_keys=blocked_env_keys, forced_env=forced_env)
    before = snapshot_protected_paths(protected_paths, reject_root_links=True)
    with ExitStack() as stack:
        scratch = stack.enter_context(_managed_tempdir(prefix="agcoop_wd_")) if use_isolated_scratch_cwd else None
        io_dir = stack.enter_context(_managed_tempdir(prefix="agcoop_io_"))
        workdir, artifact = _resolve_paths(cwd, scratch, completion_artifact_path)
        result = _launch_and_monitor(
            command, env, workdir, io_dir, stdin_bytes, artifact, artifact_validator,
            idle_timeout_sec, wall_timeout_sec, poll_interval_sec, artifact_grace_sec, stack, liveness_mode,
        )
        outcome = _outcome(result, artifact, artifact_validator, command, scratch, liveness_mode)
        _publish_watchdog_finish(result, outcome)
        after = snapshot_protected_paths(protected_paths, reject_root_links=False)
        drifted = _diff_protected(before, after)
        if drifted:
            raise WatchdogTamperError("workspace_tamper_detected", drifted, outcome=outcome)
        return outcome


def make_watched_probe_driver(argv_builder, response_parser, *, idle_timeout_sec=15.0, wall_timeout_sec=45.0, poll_interval_sec=0.05, isolation_flags=(), blocked_env_keys=(), forced_env=None, protected_paths=()):
    if not callable(argv_builder) or not callable(response_parser):
        raise WatchdogConfigError("invalid_probe_callbacks")
    _validate_timeouts(idle_timeout_sec, wall_timeout_sec, poll_interval_sec, 0.0)
    compile_headless_argv(("probe",), isolation_flags=isolation_flags)
    build_headless_env({}, blocked_env_keys=blocked_env_keys, forced_env=forced_env)
    snapshot_protected_paths(protected_paths, reject_root_links=True)
    def _driver(spec, executable):
        outcome = run_watched_headless_subprocess(
            argv_builder(spec, executable), idle_timeout_sec=idle_timeout_sec,
            wall_timeout_sec=wall_timeout_sec, poll_interval_sec=poll_interval_sec,
            isolation_flags=isolation_flags, blocked_env_keys=blocked_env_keys,
            forced_env=forced_env, protected_paths=protected_paths,
        )
        if outcome["status"] != "completed":
            raise WatchdogExecutionError(outcome["status"], outcome)
        raw_parsed = response_parser(spec, executable, outcome)
        if not isinstance(raw_parsed, Mapping):
            raise WatchdogExecutionError("invalid_probe_response", outcome)
        parsed = dict(raw_parsed)
        if parsed.get("executable_sha256") is None:
            parsed["executable_sha256"] = _sha256(executable)
        return parsed
    return _driver
