"""Layer 1 pure-stdlib I/O, locking, canonical JSON, and SHA-256/Hex64 primitives.

Single source of truth for cross-layer file locking, atomic replacement,
canonical digest computation, and 64-char SHA-256 hex validation.
Zero imports from Layer 2-6 modules.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}$")
HEX64_ANY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
HEX40_ANY_RE = re.compile(r"^[0-9a-fA-F]{40}$")
HEX_LOWER_CHARS: frozenset[str] = frozenset("0123456789abcdef")


def is_hex64(value: object, *, allow_upper: bool = False) -> bool:
    """Return True iff ``value`` is a 64-character hexadecimal SHA-256 digest."""
    if not isinstance(value, str) or len(value) != 64:
        return False
    pattern = HEX64_ANY_RE if allow_upper else HEX64_LOWER_RE
    return bool(pattern.fullmatch(value))


def canonical_json(value: object) -> str:
    """Sorted-key, compact, UTF-8-preserving canonical JSON string."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_digest(value: object) -> str:
    return sha256_text(canonical_json(value))


def sha256_file(path: Path | str, *, chunk_size: int = 65536) -> str:
    digest = hashlib.sha256()
    with open(Path(path), "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def acquire_file_lock(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        return
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def release_file_lock(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    with contextlib.suppress(OSError):
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _fsync_parent_dir(directory: Path) -> None:
    """Best-effort POSIX parent-directory fsync after atomic rename."""
    if os.name == "nt":
        return
    o_dir = getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(os.fspath(directory), os.O_RDONLY | o_dir)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def atomic_write_bytes(
    path: Path | str,
    data: bytes,
    *,
    prefix: str = ".atomic-",
    temp_dir: Path | str | None = None,
) -> None:
    """``mkstemp`` + full write + ``fsync`` + ``os.replace``; cleans temp on error."""
    target = Path(path)
    if temp_dir is not None:
        if isinstance(temp_dir, str) and not temp_dir.strip():
            raise ValueError("temp_dir_empty")
        tmp_parent = Path(temp_dir)
        tmp_parent.mkdir(parents=True, exist_ok=True)
    else:
        tmp_parent = target.parent
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=os.fspath(tmp_parent), prefix=prefix, suffix=".tmp")
    closed = False
    try:
        with os.fdopen(fd, "wb") as stream:
            closed = True
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for delay in (0.005, 0.01, 0.02, 0.04, 0.08, 0.16, None):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                if os.name != "nt" or delay is None:
                    raise
                time.sleep(delay)
        _fsync_parent_dir(target.parent)
    except BaseException:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    prefix: str = ".atomic-",
) -> None:
    atomic_write_bytes(path, text.encode(encoding), prefix=prefix)


def atomic_write_json(
    path: Path | str,
    payload: object,
    *,
    prefix: str = ".json-",
    indent: int | None = 2,
    sort_keys: bool = False,
    separators: tuple[str, str] | None = None,
    trailing_newline: bool = True,
) -> None:
    text = json.dumps(
        payload,
        sort_keys=sort_keys,
        indent=indent,
        ensure_ascii=False,
        separators=separators,
    )
    if trailing_newline:
        text += "\n"
    atomic_write_bytes(path, text.encode("utf-8"), prefix=prefix)


def atomic_write_compact_json(path: Path | str, payload: object) -> None:
    atomic_write_json(
        path,
        payload,
        indent=None,
        separators=(",", ":"),
        trailing_newline=False,
    )


def try_acquire_nonblocking_lease(lease_file: Path | str):
    """Acquire an OS-level nonblocking exclusive 1-byte lock; return handle or None."""
    target = Path(lease_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = open(target, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        with contextlib.suppress(OSError):
            handle.close()
        return None


def release_nonblocking_lease(handle, lease_file: Path | str, *, unlink: bool = True) -> None:
    """Release an OS-level nonblocking lease handle and optionally unlink the file."""
    if handle is not None:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                with contextlib.suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                with contextlib.suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                handle.close()
    if unlink:
        with contextlib.suppress(OSError):
            Path(lease_file).unlink()


def _win32_probe_pid(pid: int) -> tuple[str, int | None]:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.CloseHandle.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.GetExitCodeProcess.restype = ctypes.c_int
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    ft_arr = ctypes.c_uint32 * 2
    kernel.GetProcessTimes.restype = ctypes.c_int
    kernel.GetProcessTimes.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(ft_arr), ctypes.POINTER(ft_arr),
        ctypes.POINTER(ft_arr), ctypes.POINTER(ft_arr),
    )
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return ("dead", None) if ctypes.get_last_error() == 87 else ("unknown", None)
    try:
        code = ctypes.c_ulong()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return "unknown", None
        if int(code.value) != 259:
            return "dead", None
        created, dummy = ft_arr(), ft_arr()
        ct_ns = None
        if kernel.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(dummy),
            ctypes.byref(dummy), ctypes.byref(dummy),
        ):
            ticks = (int(created[1]) << 32) | int(created[0])
            ct_ns = ticks * 100 if ticks > 0 else None
        return "alive", ct_ns
    finally:
        kernel.CloseHandle(handle)


def probe_host_pid_identity(pid: object) -> tuple[str, int | None]:
    """Return ``('alive'|'dead'|'unknown', create_time_ns)`` without guessing dead."""
    if type(pid) is not int or pid <= 0:
        return "unknown", None
    if os.name == "nt":
        return _win32_probe_pid(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead", None
    except PermissionError:
        liveness = "alive"
    except OSError:
        return "unknown", None
    else:
        liveness = "alive"
    ct_ns = None
    with contextlib.suppress(OSError, IndexError, ValueError, ZeroDivisionError):
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()
        ct_ns = int(fields[19]) * (1_000_000_000 // os.sysconf("SC_CLK_TCK"))
    return liveness, ct_ns


def is_attempt_record_in_flight(
    record: Mapping, *, probe_fn=None,
) -> tuple[bool, str]:
    """Fail-closed in-flight check for ``registered-attempt-launch/1`` records."""
    if not isinstance(record, Mapping):
        return True, "invalid_attempt_record"
    if record.get("terminated") is True:
        return False, "terminated"
    owner_pid = record.get("owner_pid")
    if type(owner_pid) is not int or owner_pid <= 0:
        return True, "invalid_owner_pid"
    probe = probe_fn or probe_host_pid_identity
    liveness, live_ct = probe(owner_pid)
    if liveness == "dead":
        return False, "pid_dead"
    if liveness != "alive":
        return True, "pid_liveness_unknown"
    rec_ct = record.get("create_time_ns")
    if (type(rec_ct) is int and rec_ct > 0
            and type(live_ct) is int and live_ct > 0
            and rec_ct != live_ct):
        return False, "pid_reused"
    return True, "pid_alive"
