"""Extracted submodule ``headless_watchdog_helpers`` from ``headless_subprocess_watchdog.py``."""

import contextlib
import ctypes
import math
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from synodx.runtime.execution.replay_seam import is_bound_replay_process_handle
from synodx.telemetry.watchdog.headless_isolation_policy import WatchdogConfigError, diff_protected_paths, is_link_or_reparse, sha256_file


_is_link = is_link_or_reparse
_sha256 = sha256_file
_diff_protected = diff_protected_paths
_LIVENESS_MODES = frozenset({"stdout_stream", "process_activity", "wall_only"})
_ACTIVITY_UNKNOWN = object()
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_JOB_KILL_ON_CLOSE = 0x2000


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
                shutil.rmtree(path, ignore_errors=True) if attempt == 4 else time.sleep(0.03)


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
    if is_bound_replay_process_handle(proc):
        proc.kill()
        return (True, True)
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


class _JOB_BASIC_LIMIT(ctypes.Structure):
    _fields_ = (("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32))


class _JOB_EXT_LIMIT(ctypes.Structure):
    _fields_ = (("BasicLimitInformation", _JOB_BASIC_LIMIT), ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t))


class _JOB_BASIC_ACCT(ctypes.Structure):
    _fields_ = (("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32), ("TotalTerminatedProcesses", ctypes.c_uint32))


def _win32_job_kernel(k32=None):
    if k32 is not None:
        return k32
    k, vp, u32, ci = ctypes.windll.kernel32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    for name, argtypes, restype in (
        ("CreateJobObjectW", (vp, ctypes.c_wchar_p), vp), ("SetInformationJobObject", (vp, ci, vp, u32), ci),
        ("AssignProcessToJobObject", (vp, vp), ci), ("TerminateJobObject", (vp, u32), ci),
        ("QueryInformationJobObject", (vp, ci, vp, u32, vp), ci), ("CloseHandle", (vp,), ci),
    ):
        fn = getattr(k, name)
        fn.argtypes, fn.restype = argtypes, restype
    return k


def create_and_assign_win32_job(proc, *, k32=None) -> int | None:
    if os.name != "nt" and k32 is None:
        return None
    kernel = _win32_job_kernel(k32)
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        return None
    transferred = False
    try:
        info = _JOB_EXT_LIMIT()
        info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
        if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle or not kernel.AssignProcessToJobObject(handle, int(proc_handle)):
            return None
        transferred = True
        return int(handle)
    finally:
        if not transferred:
            kernel.CloseHandle(handle)


def reap_win32_job(handle, *, k32=None, wait_sec: float = 1.0) -> bool:
    if not handle:
        return False
    kernel = _win32_job_kernel(k32)
    try:
        if not kernel.TerminateJobObject(handle, 1):
            return False
        deadline, acct = time.monotonic() + max(0.05, float(wait_sec)), _JOB_BASIC_ACCT()
        while True:
            queried = kernel.QueryInformationJobObject(
                handle, 1, ctypes.byref(acct), ctypes.sizeof(acct), None)
            if queried and acct.ActiveProcesses == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    finally:
        kernel.CloseHandle(handle)


def merge_reap_outcome(
    entry_key, active_lock, reap_outcomes, *, worker_index, stop_proven, cleanup_error, idle_reap_proven=None,
) -> dict:
    with active_lock:
        prev = reap_outcomes.get(entry_key)
        errors = list(prev.get("cleanup_errors") or []) if prev is not None else []
        if cleanup_error and cleanup_error not in errors:
            errors.append(cleanup_error)
        next_stop = bool(stop_proven) if prev is None else (bool(prev["stop_proven"]) and bool(stop_proven))
        prev_idle = None if prev is None else prev.get("idle_reap_proven")
        next_idle = prev_idle if idle_reap_proven is None else (
            bool(idle_reap_proven) if prev_idle is None else (bool(prev_idle) and bool(idle_reap_proven)))
        merged = {
            "worker_index": worker_index if prev is None else prev.get("worker_index", worker_index),
            "stop_proven": next_stop, "idle_reap_proven": next_idle,
            "cleanup_errors": errors, "cleanup_error": "; ".join(errors) or None,
        }
        reap_outcomes[entry_key] = merged
        return dict(merged)


def claim_and_reap_process_entry(
    entry_key, active_lock, active_entries, reap_outcomes, *, job_reaper=None, terminate_fn=None,
) -> tuple[bool, bool | None, str | None]:
    with active_lock:
        entry = active_entries.get(entry_key)
        if entry is None or entry.get("claimed"):
            return (False, None, None)
        entry["claimed"], entry["state"] = True, "claimed"
        active_entries.pop(entry_key, None)
    proc, jh, attach_failed = entry["proc"], entry.get("job_handle"), bool(entry.get("attach_failed"))
    reaper = reap_win32_job if job_reaper is None else job_reaper
    term = terminate_process_tree if terminate_fn is None else terminate_fn
    stop_proven, idle_reap_proven, cleanup_error = False, None, None
    try:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if getattr(proc, "stdin", None) is not None:
                proc.stdin.close()
                if jh is None and proc.poll() is None:
                    proc.wait(timeout=0.5)
        ok_step = bool(reaper(jh)) if jh is not None else bool(term(proc, graceful_sec=0.0)[1])
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if proc.poll() is None:
                proc.wait(timeout=1.0)
        reaped = bool(ok_step and proc.poll() is not None)
        if jh is not None:
            stop_proven, cleanup_error = reaped, (None if reaped else "job_reap_unproven")
        elif attach_failed:
            stop_proven, idle_reap_proven = False, reaped
            cleanup_error = "job_attach_failed" if reaped else "job_attach_failed; idle_reap_unproven"
        else:
            stop_proven, cleanup_error = reaped, (None if reaped else "process_tree_reap_unproven")
    except Exception as exc:
        stop_proven, idle_reap_proven = False, (False if attach_failed else None)
        cleanup_error = f"{'job_attach_failed; ' if attach_failed else 'reap_exception:'}{type(exc).__name__}: {exc}"
    finally:
        merged = merge_reap_outcome(
            entry_key, active_lock, reap_outcomes, worker_index=entry.get("worker_index"),
            stop_proven=stop_proven, cleanup_error=cleanup_error, idle_reap_proven=idle_reap_proven,
        )
        if entry.get("done_event") is not None:
            entry["done_event"].set()
    return (True, merged["stop_proven"], merged["cleanup_error"])
