"""Layer 1: Typed raw exchange payloads, clock port, and bound replay handles."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPLAY_MODES = frozenset({"no_subprocess_isolated_fs", "hermetic_local_git"})
_REENTRANCY_PATTERNS = (
    re.compile(r"\bpython(?:\d+(?:\.\d+)?)?(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*-m\s+synodx\s+verify\b", re.IGNORECASE),
    re.compile(r"(?:^|[;&|]\s*|\s)synodx(?:\.exe)?\s+verify\b", re.IGNORECASE),
)


class ReplaySeamError(RuntimeError):
    """Fail-closed L1 replay seam error with deterministic machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


def check_verifier_reentrancy(verify_cmd: str) -> None:
    """Fail-closed guard banning verifier commands that recursively invoke `synodx verify`."""
    if not isinstance(verify_cmd, str):
        return
    for pattern in _REENTRANCY_PATTERNS:
        if pattern.search(verify_cmd):
            raise ReplaySeamError(
                "verifier_reentrancy_denied",
                f"Verifier command must not recursively invoke synodx verify: {verify_cmd[:160]}",
            )


class ReplayClockPort:
    """Four-dimensional deterministic replay clock port with hard wall safety deadline."""

    def __init__(
        self,
        *,
        initial_wall_ts: float = 1700000000.0,
        initial_monotonic_ns: int = 1_000_000_000,
        safety_wall_deadline_sec: float = 120.0,
    ) -> None:
        self._lock = threading.Lock()
        self._wall_ts = float(initial_wall_ts)
        self._monotonic_ns = int(initial_monotonic_ns)
        self.safety_wall_deadline_sec = float(safety_wall_deadline_sec)
        self._real_start = time.monotonic()

    def wall_time_ts(self) -> float:
        with self._lock:
            return self._wall_ts

    def wall_time_ms(self) -> int:
        return int(self.wall_time_ts() * 1000)

    def monotonic_ns(self) -> int:
        with self._lock:
            return self._monotonic_ns

    def monotonic_sec(self) -> float:
        return self.monotonic_ns() / 1_000_000_000.0

    def advance(self, delta_ms: int) -> int:
        step = max(0, int(delta_ms))
        with self._lock:
            self._monotonic_ns += step * 1_000_000
            self._wall_ts += step / 1000.0
            return self._monotonic_ns

    def check_safety_deadline(self) -> None:
        if time.monotonic() - self._real_start > self.safety_wall_deadline_sec:
            raise ReplaySeamError(
                "replay_safety_wall_deadline_exceeded",
                f"Replay exceeded safety wall deadline ({self.safety_wall_deadline_sec}s)",
            )


@dataclass(frozen=True)
class CliLaunchRawExchange:
    """Raw output of declarative executor _launch feeding real _outcome()."""

    reason: str = "exited"
    returncode: int = 0
    stdout_text: str = ""
    stderr_text: str = ""
    elapsed_ms: int = 25
    killed_tree: bool = False
    qualified_stop_proven: bool = True
    stall_reason: str | None = None
    liveness_mode: str = "process_activity"
    was_active: bool = False
    last_activity_age_sec: float | None = 0.0
    output_file_bytes: bytes | None = None
    launch_os_error: str | None = None
    file_mutations: tuple[dict[str, Any], ...] = ()
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)

    def as_outcome_tuple(self) -> tuple[Any, ...]:
        return (
            self.reason,
            self.returncode,
            self.stdout_text,
            self.stderr_text,
            self.elapsed_ms,
            self.killed_tree,
            self.qualified_stop_proven,
            self.stall_reason,
            self.liveness_mode,
            self.was_active,
            self.last_activity_age_sec,
        )


@dataclass(frozen=True)
class BoundedSubprocessRawExchange:
    """Raw output of pipeline run_bounded subprocess execution."""

    pid: int = 900001
    creation_time_ticks: str = "133500000000000000"
    returncode: int = 0
    out_bytes: bytes = b""
    err_bytes: bytes = b""
    failure: str | None = None
    drained: bool = True
    reader_eof: Mapping[str, bool] = field(default_factory=lambda: {"stdout": True, "stderr": True})
    simulated_identity_error: str | None = None
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)


class ReplaySubprocessHandle:
    """Bound in-memory process handle for run_bounded replay without OS spawns or kills."""

    is_replay_handle = True

    def __init__(self, argv: Sequence[str], exchange: BoundedSubprocessRawExchange, *, session_id: str) -> None:
        self.args = [str(part) for part in argv]
        self.pid = int(exchange.pid)
        self.creation_time_ticks = str(exchange.creation_time_ticks)
        self.returncode: int | None = int(exchange.returncode)
        self.out_bytes = bytes(exchange.out_bytes)
        self.err_bytes = bytes(exchange.err_bytes)
        self.failure = exchange.failure
        self.drained = bool(exchange.drained)
        self.reader_eof = {
            "stdout": bool(exchange.reader_eof.get("stdout", True)),
            "stderr": bool(exchange.reader_eof.get("stderr", True)),
        }
        self.simulated_identity_error = exchange.simulated_identity_error
        self.evidence_origin = str(exchange.evidence_origin or "replay")
        self.session_id = session_id
        self.terminated_in_replay = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.returncode is None else self.returncode

    def kill(self) -> None:
        self.terminated_in_replay = True
        if self.returncode is None:
            self.returncode = -9


@dataclass(frozen=True)
class ProbeSourceRawExchange:
    """Raw output of runtime_model_probe _run_argv / _read_source."""

    raw_text: str | None = ""
    problem: str | None = None
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AcpFrameStreamExchange:
    """Scripted bidirectional NDJSON responder for AcpStdioClient transport replay."""

    responder: Callable[[dict[str, Any], Callable[[dict[str, Any]], None]], None]
    stderr_text: str = ""
    exit_code: int = 0
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)


class _ReplayAcpStdout:
    def __init__(self, line_queue: queue.Queue[str | None]) -> None:
        self._q = line_queue
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self) -> str:
        item = self._q.get()
        if item is None:
            raise StopIteration
        return item

    def close(self) -> None:
        self.closed = True
        self._q.put(None)


class _ReplayAcpStderr:
    def __init__(self, text: str) -> None:
        self._remaining = text
        self.closed = False

    def read(self, size: int = -1) -> str:
        if self.closed or not self._remaining:
            return ""
        if size is None or size < 0:
            chunk, self._remaining = self._remaining, ""
            return chunk
        chunk, self._remaining = self._remaining[:size], self._remaining[size:]
        return chunk

    def close(self) -> None:
        self.closed = True


class _ReplayAcpStdin:
    def __init__(self, on_message: Callable[[dict[str, Any]], None], on_close: Callable[[], None]) -> None:
        self._on_message = on_message
        self._on_close = on_close
        self.closed = False

    def write(self, wire: str) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed replay stdin")
        for line in wire.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            self._on_message(json.loads(stripped))
        return len(wire)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._on_close()


class ReplayAcpProcess:
    """In-memory duck-typed Popen feeding AcpStdioClient real parser/permission/breaker."""

    is_replay_handle = True

    def __init__(self, exchange: AcpFrameStreamExchange, *, pid: int = 910001) -> None:
        self._exchange = exchange
        self._line_queue: queue.Queue[str | None] = queue.Queue()
        self.pid = pid
        self.returncode: int | None = None
        self.terminated_in_replay = False
        self.recorded_client_frames: list[dict[str, Any]] = []
        self.stdout = _ReplayAcpStdout(self._line_queue)
        self.stderr = _ReplayAcpStderr(exchange.stderr_text)
        self.stdin = _ReplayAcpStdin(self._handle_client_frame, self._finish_eof)

    def _emit_server_frame(self, frame: dict[str, Any]) -> None:
        self._line_queue.put(json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _handle_client_frame(self, msg: dict[str, Any]) -> None:
        self.recorded_client_frames.append(msg)
        self._exchange.responder(msg, self._emit_server_frame)

    def _finish_eof(self) -> None:
        if self.returncode is None:
            self.returncode = int(self._exchange.exit_code)
        self._line_queue.put(None)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self._finish_eof()
        return int(self.returncode)

    def kill(self) -> None:
        self.terminated_in_replay = True
        self.returncode = -9
        self._line_queue.put(None)


@dataclass(frozen=True)
class VerifierRawExchange:
    """Raw output of explicit --verify-cmd or packaged patch verifier."""

    exit_code: int = 0
    stdout_text: str = ""
    stderr_text: str = ""
    timed_out: bool = False
    stop_proven: bool = True
    duration_ms: int = 15
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalGitRawExchange:
    """Raw output of local git operations in no_subprocess_isolated_fs mode."""

    head_commit: str | None = None
    diff_bytes: bytes = b""
    returncode: int = 0
    stderr_text: str = ""
    evidence_origin: str = "replay"
    match: Mapping[str, Any] = field(default_factory=dict)


def selector_matches(expected: Mapping[str, Any] | None, actual: Mapping[str, Any] | None) -> bool:
    if not expected:
        return True
    actual_map = actual or {}
    for key, val in expected.items():
        if key not in actual_map:
            return False
        got = actual_map[key]
        if isinstance(val, (list, tuple)) and key == "argv_prefix":
            if not isinstance(got, (list, tuple)) or list(got[:len(val)]) != list(val):
                return False
        elif got != val:
            return False
    return True


def apply_replay_file_mutations(project_root: Path, mutations: Sequence[Mapping[str, Any]]) -> None:
    root = Path(project_root).resolve()
    for item in mutations:
        rel = str(item.get("path") or "").replace("\\", "/").strip()
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            raise ReplaySeamError("invalid_replay_file_mutation_path", rel)
        target = (root / rel).resolve(strict=False)
        if target == root or root not in target.parents:
            raise ReplaySeamError("invalid_replay_file_mutation_path", rel)
        if str(item.get("op") or "write") == "delete":
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        content = item.get("bytes")
        if isinstance(content, (bytes, bytearray)):
            target.write_bytes(bytes(content))
        else:
            target.write_text(str(item.get("text") or ""), encoding="utf-8")
