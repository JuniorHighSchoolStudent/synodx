"""Extracted submodule ``headless_watchdog_helpers`` from ``headless_subprocess_watchdog.py``."""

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
from synodx.telemetry.watchdog.headless_isolation_policy import (
    WatchdogConfigError,
    diff_protected_paths,
    is_link_or_reparse,
    sha256_file,
)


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
