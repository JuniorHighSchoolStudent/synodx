"""Self-recovering dashboard process supervisor and Python code-drift watcher."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from synodx import PACKAGE_ROOT

SELF_RECOVERY_RESTART_EXIT_CODE = 75
CHILD_ENV_VAR = "SYNODX_DASHBOARD_CHILD"
DISABLE_ENV_VAR = "SYNODX_DISABLE_SELF_RECOVERY"
DEFAULT_POLL_INTERVAL_SEC = 5.0
DEFAULT_SETTLE_SEC = 0.8
DEFAULT_MAX_RESTARTS = 3
DEFAULT_RESTART_WINDOW_SEC = 60.0
DEFAULT_RESTART_BACKOFF_SEC = 0.25
_SKIP_DIRS = frozenset({"__pycache__", "dashboard_static", ".git", ".pytest_cache"})


def is_self_recovery_disabled(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(DISABLE_ENV_VAR, "")).strip().lower() in ("1", "true", "yes", "on")


def is_self_recovery_worker(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(CHILD_ENV_VAR, "")).strip() == "1"


def should_run_supervisor(env: dict[str, str] | None = None) -> bool:
    return not is_self_recovery_disabled(env) and not is_self_recovery_worker(env)


def capture_code_fingerprint(watch_root: Path | None = None) -> tuple[int, int, str]:
    """Return a deterministic (file_count, max_mtime_ns, digest) for Python sources."""
    root = Path(watch_root) if watch_root is not None else Path(PACKAGE_ROOT)
    if not root.is_dir():
        return (0, 0, "")
    records: list[tuple[str, int, int]] = []
    max_mtime_ns = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in _SKIP_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            full = base / filename
            try:
                stat = full.stat()
            except OSError:
                continue
            rel = full.relative_to(root).as_posix()
            mtime_ns = int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)))
            if mtime_ns > max_mtime_ns:
                max_mtime_ns = mtime_ns
            records.append((rel, mtime_ns, int(stat.st_size)))
    records.sort()
    digest = hashlib.sha256()
    for rel, mtime_ns, size in records:
        digest.update(f"{rel}:{mtime_ns}:{size}\n".encode("utf-8"))
    return (len(records), max_mtime_ns, digest.hexdigest()[:16])


class CodeDriftWatcher:
    """Watches package Python sources and triggers one graceful restart on code drift."""

    def __init__(
        self,
        on_drift: Callable[[str], None],
        *,
        watch_root: Path | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        settle_sec: float = DEFAULT_SETTLE_SEC,
        fingerprint_fn: Callable[[Path | None], tuple[int, int, str]] = capture_code_fingerprint,
    ) -> None:
        self.watch_root = Path(watch_root) if watch_root is not None else Path(PACKAGE_ROOT)
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self.settle_sec = max(0.0, float(settle_sec))
        self._fingerprint_fn = fingerprint_fn
        self._on_drift = on_drift
        self.baseline = self._fingerprint_fn(self.watch_root)
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._triggered = False
        self._thread: threading.Thread | None = None

    def has_drifted(self) -> bool:
        return self._fingerprint_fn(self.watch_root) != self.baseline

    def _wait_until_settled(self) -> bool:
        if self.settle_sec <= 0.0:
            return self.has_drifted()
        previous = self._fingerprint_fn(self.watch_root)
        if previous == self.baseline:
            return False
        for _ in range(5):
            if self._stop_event.wait(self.settle_sec):
                return False
            current = self._fingerprint_fn(self.watch_root)
            if current == self.baseline:
                return False
            if current == previous:
                return True
            previous = current
        return previous != self.baseline

    def trigger_if_drifted(self, reason: str, *, wait_settle: bool = True) -> bool:
        if self._stop_event.is_set():
            return False
        drifted = self._wait_until_settled() if wait_settle else self.has_drifted()
        if not drifted:
            return False
        with self._lock:
            if self._triggered or self._stop_event.is_set():
                return False
            self._triggered = True
        self._on_drift(reason)
        return True

    def _loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval_sec):
            try:
                if self.trigger_if_drifted("periodic_code_drift", wait_settle=True):
                    return
            except Exception:
                continue

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="synodx-code-drift-watcher",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)


def _is_schema_drift_error(error: BaseException) -> bool:
    if not isinstance(error, ValueError):
        return False
    code = str(getattr(error, "code", "") or error).strip().lower()
    if not code:
        return False
    if code in ("unknown_config_field", "config_unavailable"):
        return True
    return code.endswith("_invalid") or "config" in code


def attach_self_recovery_watcher(
    server,
    *,
    watch_root: Path | None = None,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    settle_sec: float = DEFAULT_SETTLE_SEC,
    publish_event_fn: Callable[[object, str, dict], None] | None = None,
) -> CodeDriftWatcher:
    """Attach a drift watcher that shuts down `server` cleanly for supervisor restart."""
    def _on_drift(reason: str) -> None:
        server.coop_state["self_recovery_restart"] = True
        server.coop_state["self_recovery_reason"] = reason
        if publish_event_fn is not None:
            try:
                publish_event_fn(server, "dashboard_reloading", {"reason": reason})
            except Exception:
                pass
        threading.Thread(
            target=server.shutdown, daemon=True, name="synodx-self-recovery-shutdown",
        ).start()

    watcher = CodeDriftWatcher(
        _on_drift,
        watch_root=watch_root,
        poll_interval_sec=poll_interval_sec,
        settle_sec=settle_sec,
    )
    server.coop_state["code_drift_watcher"] = watcher
    watcher.start()
    return watcher


def maybe_trigger_self_recovery_on_error(server, error: BaseException) -> bool:
    """On config schema error, immediately trigger reload if disk code drifted."""
    state = getattr(server, "coop_state", None)
    if not isinstance(state, dict):
        return False
    if state.get("self_recovery_restart"):
        return True
    watcher = state.get("code_drift_watcher")
    if not isinstance(watcher, CodeDriftWatcher):
        return False
    if not _is_schema_drift_error(error):
        return False
    if not watcher.has_drifted():
        return False
    code = str(getattr(error, "code", "") or type(error).__name__)
    watcher.trigger_if_drifted(f"config_error:{code}", wait_settle=False)
    return bool(state.get("self_recovery_restart"))


def _terminate_child(child: subprocess.Popen | None) -> None:
    if child is None or child.poll() is not None:
        return
    try:
        child.terminate()
    except OSError:
        return
    try:
        child.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            child.kill()
        except OSError:
            return


def _install_signal_forwarder(active_child: list[subprocess.Popen | None], stop_flag: list[bool]):
    previous: dict[int, object] = {}

    def _handler(_signum, _frame):
        stop_flag[0] = True
        _terminate_child(active_child[0])

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
        except (ValueError, OSError, AttributeError):
            continue
    return previous


def _restore_signals(previous: dict[int, object]) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, AttributeError):
            continue


def run_dashboard_supervisor(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    max_restarts: int = DEFAULT_MAX_RESTARTS,
    window_sec: float = DEFAULT_RESTART_WINDOW_SEC,
    restart_backoff_sec: float = DEFAULT_RESTART_BACKOFF_SEC,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Supervise a dashboard worker and restart it on exit code 75 with circuit breaking."""
    child_env = dict(os.environ if env is None else env)
    child_env[CHILD_ENV_VAR] = "1"
    restarts: list[float] = []
    active_child: list[subprocess.Popen | None] = [None]
    stop_flag = [False]
    previous_signals = _install_signal_forwarder(active_child, stop_flag)
    try:
        while not stop_flag[0]:
            child = subprocess.Popen(argv, env=child_env, cwd=str(cwd) if cwd is not None else None)
            active_child[0] = child
            try:
                exit_code = int(child.wait())
            except KeyboardInterrupt:
                stop_flag[0] = True
                _terminate_child(child)
                return 0
            finally:
                active_child[0] = None
            if stop_flag[0]:
                return 0
            if exit_code != SELF_RECOVERY_RESTART_EXIT_CODE:
                return exit_code
            now = clock_fn()
            restarts = [ts for ts in restarts if now - ts <= window_sec]
            if len(restarts) >= max_restarts:
                print(
                    f"synodx dashboard: self-recovery circuit breaker open ({max_restarts} restarts in {int(window_sec)}s)",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            restarts.append(now)
            print(
                "synodx dashboard: detected code update, restarting worker in place...",
                file=sys.stderr,
                flush=True,
            )
            if restart_backoff_sec > 0:
                sleep_fn(restart_backoff_sec)
        return 0
    finally:
        _terminate_child(active_child[0])
        _restore_signals(previous_signals)
