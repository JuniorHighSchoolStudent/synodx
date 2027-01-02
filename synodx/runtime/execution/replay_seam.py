"""Layer 1: Process-wide ReplayIoBarrier, ContextVar seam session, and atomic reserve/commit."""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synodx.runtime.execution.replay_seam_handles import (
    REPLAY_MODES, AcpFrameStreamExchange, BoundedSubprocessRawExchange, CliLaunchRawExchange,
    LocalGitRawExchange, ProbeSourceRawExchange, ReplayAcpProcess, ReplayClockPort,
    ReplaySeamError, ReplaySubprocessHandle, VerifierRawExchange,
    apply_replay_file_mutations, check_verifier_reentrancy, selector_matches,
)

_BARRIER_LOCK = threading.Lock()
_BARRIER_DEPTH = 0
_ACTIVE_SEAM: contextvars.ContextVar[ReplaySeamSession | None] = contextvars.ContextVar(
    "synodx_active_replay_seam", default=None
)
_OPERATION_SCOPE: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "synodx_replay_operation_scope", default=None
)


def is_replay_barrier_active() -> bool:
    with _BARRIER_LOCK:
        return _BARRIER_DEPTH > 0


def active_replay_seam() -> ReplaySeamSession | None:
    return _ACTIVE_SEAM.get()


def require_replay_seam_or_none(exit_name: str) -> ReplaySeamSession | None:
    """Return active ReplaySeamSession if replay is active; fail-closed if barrier active without binding."""
    session = _ACTIVE_SEAM.get()
    if session is not None:
        session.clock.check_safety_deadline()
        return session
    if is_replay_barrier_active():
        raise ReplaySeamError(
            "replay_context_missing",
            f"External I/O exit '{exit_name}' reached under active ReplayIoBarrier without bound seam context",
        )
    return None


@dataclass
class ExchangeSlot:
    seam: str
    exchange: Any
    logical_operation_id: str | None = None
    attempt_ordinal: int | None = None
    occurrence: int | None = None
    selector: Mapping[str, Any] | None = None
    state: str = "available"  # "available" | "reserved" | "committed"
    reservation_id: str | None = None


@dataclass(frozen=True)
class ExchangeReservation:
    reservation_id: str
    slot_index: int
    seam: str
    logical_operation_id: str
    attempt_ordinal: int
    occurrence: int
    exchange: Any


class ReplaySeamSession:
    """Thread-safe L1 replay session matching raw exchanges via atomic reserve/commit."""

    def __init__(
        self,
        *,
        run_id_scope: str,
        mode: str = "no_subprocess_isolated_fs",
        clock: ReplayClockPort | None = None,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        default_logical_operation_id: str = "op.default",
        default_attempt_ordinal: int = 1,
    ) -> None:
        if mode not in REPLAY_MODES:
            raise ReplaySeamError("replay_mode_invalid", f"Unsupported replay mode: {mode}")
        self.session_id = f"rseam-{uuid.uuid4().hex[:12]}"
        self.run_id_scope = str(run_id_scope)
        self.mode = mode
        self.clock = clock or ReplayClockPort()
        self.event_sink = event_sink
        self.default_logical_operation_id = str(default_logical_operation_id)
        self.default_attempt_ordinal = int(default_attempt_ordinal)
        self._lock = threading.Lock()
        self._slots: list[ExchangeSlot] = []
        self._occurrences: dict[tuple[str, int, str], int] = {}
        self._bound_handles: set[int] = set()
        self.invocations: list[dict[str, Any]] = []

    def add_exchange(
        self,
        seam: str,
        exchange: Any,
        *,
        logical_operation_id: str | None = None,
        attempt_ordinal: int | None = None,
        occurrence: int | None = None,
        selector: Mapping[str, Any] | None = None,
    ) -> None:
        with self._lock:
            merged_selector = dict(getattr(exchange, "match", {}) or {})
            if selector:
                merged_selector.update(selector)
            self._slots.append(
                ExchangeSlot(
                    seam=str(seam),
                    exchange=exchange,
                    logical_operation_id=logical_operation_id,
                    attempt_ordinal=attempt_ordinal,
                    occurrence=occurrence,
                    selector=merged_selector or None,
                )
            )

    def current_scope(self) -> tuple[str, int]:
        scoped = _OPERATION_SCOPE.get()
        if scoped is not None:
            return scoped
        return (self.default_logical_operation_id, self.default_attempt_ordinal)

    @contextlib.contextmanager
    def operation_scope(self, logical_operation_id: str, attempt_ordinal: int = 1):
        token = _OPERATION_SCOPE.set((str(logical_operation_id), int(attempt_ordinal)))
        try:
            yield
        finally:
            _OPERATION_SCOPE.reset(token)

    def reserve(
        self,
        seam: str,
        *,
        actual_selector: Mapping[str, Any] | None = None,
        logical_operation_id: str | None = None,
        attempt_ordinal: int | None = None,
    ) -> ExchangeReservation:
        self.clock.check_safety_deadline()
        cur_op, cur_ord = self.current_scope()
        op_id = cur_op if logical_operation_id is None else str(logical_operation_id)
        ord_num = cur_ord if attempt_ordinal is None else int(attempt_ordinal)
        with self._lock:
            occ_key = (op_id, ord_num, seam)
            next_occ = self._occurrences.get(occ_key, 0) + 1
            exact_matches: list[int] = []
            scoped_matches: list[int] = []
            wildcard_matches: list[int] = []
            for idx, slot in enumerate(self._slots):
                if slot.state != "available" or slot.seam != seam:
                    continue
                if not selector_matches(slot.selector, actual_selector):
                    continue
                op_ok = slot.logical_operation_id in (None, op_id)
                ord_ok = slot.attempt_ordinal in (None, ord_num)
                occ_ok = slot.occurrence in (None, next_occ)
                if not (op_ok and ord_ok and occ_ok):
                    continue
                if (
                    slot.logical_operation_id == op_id
                    and slot.attempt_ordinal == ord_num
                    and slot.occurrence == next_occ
                ):
                    exact_matches.append(idx)
                elif slot.logical_operation_id == op_id or slot.selector:
                    scoped_matches.append(idx)
                else:
                    wildcard_matches.append(idx)
            chosen_pool = exact_matches or scoped_matches or wildcard_matches
            if not chosen_pool:
                raise ReplaySeamError(
                    "unrecorded_counterfactual_branch",
                    f"No recorded exchange for seam={seam} op={op_id} ord={ord_num} occ={next_occ}",
                )
            if len(chosen_pool) > 1 and (exact_matches or any(self._slots[i].occurrence is not None for i in chosen_pool)):
                raise ReplaySeamError(
                    "ambiguous_exchange",
                    f"Multiple exchanges matched seam={seam} op={op_id} ord={ord_num} occ={next_occ}",
                )
            chosen_idx = chosen_pool[0]
            slot = self._slots[chosen_idx]
            res_id = f"res-{uuid.uuid4().hex[:10]}"
            slot.state = "reserved"
            slot.reservation_id = res_id
            self._occurrences[occ_key] = next_occ
            return ExchangeReservation(
                reservation_id=res_id,
                slot_index=chosen_idx,
                seam=seam,
                logical_operation_id=op_id,
                attempt_ordinal=ord_num,
                occurrence=next_occ,
                exchange=slot.exchange,
            )

    def commit(self, reservation: ExchangeReservation, metadata: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            slot = self._slots[reservation.slot_index]
            if slot.state == "reserved" and slot.reservation_id == reservation.reservation_id:
                slot.state = "committed"
            record = {
                "run_id_scope": self.run_id_scope,
                "seam": reservation.seam,
                "logical_operation_id": reservation.logical_operation_id,
                "attempt_ordinal": reservation.attempt_ordinal,
                "occurrence": reservation.occurrence,
                "wall_time_ms": self.clock.wall_time_ms(),
                "monotonic_ns": self.clock.monotonic_ns(),
                "metadata": dict(metadata or {}),
            }
            self.invocations.append(record)
        self.emit_event(record)

    def cancel(self, reservation: ExchangeReservation) -> None:
        with self._lock:
            slot = self._slots[reservation.slot_index]
            if slot.state == "reserved" and slot.reservation_id == reservation.reservation_id:
                slot.state = "available"
                slot.reservation_id = None
                occ_key = (reservation.logical_operation_id, reservation.attempt_ordinal, reservation.seam)
                if self._occurrences.get(occ_key, 0) == reservation.occurrence:
                    self._occurrences[occ_key] = max(0, reservation.occurrence - 1)

    def emit_event(self, event: Mapping[str, Any]) -> None:
        if callable(self.event_sink):
            self.event_sink(dict(event))

    def bind_handle(self, handle: Any) -> Any:
        with self._lock:
            self._bound_handles.add(id(handle))
        return handle

    def is_bound_handle(self, handle: Any) -> bool:
        if handle is None or getattr(handle, "is_replay_handle", False) is not True:
            return False
        with self._lock:
            return id(handle) in self._bound_handles

    def intercept_cli_launch(
        self,
        executor: Mapping[str, Any],
        argv: Sequence[str],
        project_root: Path,
        output_file: Path | None,
    ) -> tuple[Any, ...]:
        selector = {
            "pool": executor.get("pool"),
            "model": executor.get("resolved_model") or executor.get("model_id"),
            "role": executor.get("role") or executor.get("role_slot"),
            "mode": executor.get("mode") or executor.get("_invoked_mode"),
            "argv_prefix": list(argv[:2]),
        }
        res = self.reserve("cli_launch", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, CliLaunchRawExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", f"Expected CliLaunchRawExchange, got {type(ex).__name__}")
        try:
            if ex.launch_os_error:
                self.commit(res, {"selector": selector, "launch_os_error": ex.launch_os_error})
                raise OSError(ex.launch_os_error)
            if ex.output_file_bytes is not None and output_file is not None:
                Path(output_file).write_bytes(ex.output_file_bytes)
            if ex.file_mutations:
                apply_replay_file_mutations(Path(project_root), ex.file_mutations)
            self.clock.advance(ex.elapsed_ms)
            self.commit(res, {"selector": selector, "returncode": ex.returncode, "reason": ex.reason})
            return ex.as_outcome_tuple()
        except OSError:
            raise
        except Exception:
            self.cancel(res)
            raise

    def intercept_bounded_subprocess(self, argv: Sequence[str], cwd: str | os.PathLike[str]) -> ReplaySubprocessHandle:
        selector = {"argv_prefix": [str(a) for a in argv[:2]], "cwd": str(cwd)}
        res = self.reserve("bounded_subprocess", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, BoundedSubprocessRawExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", f"Expected BoundedSubprocessRawExchange")
        handle = self.bind_handle(ReplaySubprocessHandle(argv, ex, session_id=self.session_id))
        self.commit(res, {"selector": selector, "pid": handle.pid, "returncode": handle.returncode})
        return handle

    def intercept_probe_source(
        self, kind: str, *, argv: Sequence[str] | None = None, path: str | None = None
    ) -> tuple[str | None, str | None]:
        selector: dict[str, Any] = {"kind": kind}
        if argv:
            selector["argv_prefix"] = [str(a) for a in argv[:2]]
        if path is not None:
            selector["path"] = str(path)
        res = self.reserve("probe_source", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, ProbeSourceRawExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", "Expected ProbeSourceRawExchange")
        self.commit(res, {"selector": selector, "problem": ex.problem})
        return ex.raw_text, ex.problem

    def intercept_acp_start(self, argv: Sequence[str]) -> ReplayAcpProcess:
        selector = {"argv_prefix": [str(a) for a in argv[:2]]}
        res = self.reserve("acp_transport", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, AcpFrameStreamExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", "Expected AcpFrameStreamExchange")
        proc = self.bind_handle(ReplayAcpProcess(ex))
        self.commit(res, {"selector": selector, "pid": proc.pid})
        return proc

    def intercept_verifier(self, verify_cmd: str, work_dir: Path) -> VerifierRawExchange:
        check_verifier_reentrancy(verify_cmd)
        selector = {"verify_cmd": verify_cmd, "work_dir": str(work_dir)}
        res = self.reserve("verifier_cmd", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, VerifierRawExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", "Expected VerifierRawExchange")
        self.clock.advance(ex.duration_ms)
        self.commit(res, {"selector": selector, "exit_code": ex.exit_code, "timed_out": ex.timed_out})
        return ex

    def intercept_local_git(self, op: str, *, root: Path | None = None) -> LocalGitRawExchange | None:
        if self.mode == "hermetic_local_git":
            return None
        selector = {"git_op": op, "root": str(root) if root is not None else ""}
        res = self.reserve("local_git", actual_selector=selector)
        ex = res.exchange
        if not isinstance(ex, LocalGitRawExchange):
            self.cancel(res)
            raise ReplaySeamError("invalid_exchange_type", "Expected LocalGitRawExchange")
        self.commit(res, {"selector": selector, "returncode": ex.returncode})
        return ex

    def deny_network_egress(self, exit_name: str, target: str = "") -> None:
        self.emit_event({"seam": "network_denied", "exit_name": exit_name, "target": target})
        raise ReplaySeamError(
            "replay_network_egress_denied",
            f"Network egress '{exit_name}' denied during deterministic replay",
        )

    def deny_subprocess_worker(self, exit_name: str) -> None:
        self.emit_event({"seam": "subprocess_worker_denied", "exit_name": exit_name})
        raise ReplaySeamError(
            "replay_subprocess_worker_denied",
            f"Detached subprocess worker '{exit_name}' denied during deterministic replay",
        )


@contextlib.contextmanager
def activate_replay_seam(session: ReplaySeamSession):
    """Activate process-wide ReplayIoBarrier and bind session to current ContextVar."""
    global _BARRIER_DEPTH
    with _BARRIER_LOCK:
        _BARRIER_DEPTH += 1
    token = _ACTIVE_SEAM.set(session)
    try:
        yield session
    finally:
        _ACTIVE_SEAM.reset(token)
        with _BARRIER_LOCK:
            _BARRIER_DEPTH = max(0, _BARRIER_DEPTH - 1)


def is_bound_replay_process_handle(proc: Any) -> bool:
    """True ONLY when an active replay session owns this exact ReplaySubprocessHandle."""
    session = _ACTIVE_SEAM.get()
    return session is not None and session.is_bound_handle(proc)
