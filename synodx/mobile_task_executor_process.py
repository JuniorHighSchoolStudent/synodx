"""Layer 5: launch, wait, stop-proof, and telemetry for declarative executors."""
from __future__ import annotations
import contextlib, hashlib, json, math, os, re, subprocess, time
from pathlib import Path
from .headless_subprocess_watchdog import sample_process_tree_activity, terminate_process_tree
from .paths import resolve_project_runtime_dir
from .process_tree_stop_proof import snapshot_descendants, verify_or_terminate_process_set
from .store_locked_json import atomic_write_json, locked_file
from .watchdog_runtime_telemetry import _pid_create_time_ns, record_watched_finish, record_watched_start
from .mobile_task_executor_render import merge_process_env, validate_blocked_env_keys, validate_executor_env
from .process_env_policy import resolve_command_executable
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LIVENESS_MODES = ("stdout_stream", "process_activity", "wall_only")
REGISTERED_LAUNCH_SCHEMA = "registered-attempt-launch/1"
ACTIVE_ATTEMPTS_DIRNAME = "active-attempts"
_UNSAFE_ATTEMPT_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def _validate_attempt_id(attempt_id: str) -> str:
    if not isinstance(attempt_id, str) or not attempt_id or not attempt_id.strip():
        raise ValueError("attempt_id must be non-empty")
    for marker in ("/", "\\", "..", "\x00"):
        if marker in attempt_id:
            raise ValueError("attempt_id contains unsafe path characters")
    return attempt_id


def resolve_attempt_launch_path(project_root: Path, attempt_id: str) -> Path:
    safe_id = _validate_attempt_id(attempt_id)
    digest = hashlib.sha256(safe_id.encode("utf-8")).hexdigest()[:12]
    stem = _UNSAFE_ATTEMPT_CHARS.sub("_", safe_id)
    return (resolve_project_runtime_dir(project_root) / ACTIVE_ATTEMPTS_DIRNAME
            / f"{stem}-{digest}.json")


def _attempt_launch_lock(path: Path):
    return locked_file(path, lock_error_factory=lambda: OSError(f"Failed to lock {path}"))


def _read_attempt_launch_file(path: Path, attempt_id: str) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("schema") != REGISTERED_LAUNCH_SCHEMA:
        return None
    if record.get("attempt_id") != attempt_id:
        return None
    owner = record.get("owner_pid")
    if type(owner) is not int or owner <= 0:
        return None
    return record


def register_attempt_launch(project_root: Path, *, attempt_id: str, owner_pid: int,
                            create_time_ns: int | None, worktree_path: str,
                            session_id: str | None = None, lease_epoch: int | None = None,
                            started_at: int | None = None) -> dict:
    path = resolve_attempt_launch_path(project_root, attempt_id)
    if type(owner_pid) is not int or owner_pid <= 0:
        raise ValueError("owner_pid must be a positive int")
    if create_time_ns is not None and (type(create_time_ns) is not int or create_time_ns < 0):
        raise ValueError("create_time_ns must be a non-negative int or None")
    if lease_epoch is not None and type(lease_epoch) is not int:
        raise ValueError("lease_epoch must be an int or None")
    record = {
        "schema": REGISTERED_LAUNCH_SCHEMA,
        "attempt_id": attempt_id,
        "owner_pid": owner_pid,
        "create_time_ns": create_time_ns,
        "worktree_path": os.fspath(worktree_path),
        "session_id": session_id,
        "lease_epoch": lease_epoch,
        "started_at": int(time.time() * 1000) if started_at is None else int(started_at),
        "terminated": False,
        "exit_code": None,
        "finished_at": None,
    }
    with _attempt_launch_lock(path):
        atomic_write_json(path, record)
    return record


def load_registered_attempt_launch(project_root: Path, attempt_id: str) -> dict | None:
    try:
        path = resolve_attempt_launch_path(project_root, attempt_id)
    except ValueError:
        return None
    return _read_attempt_launch_file(path, attempt_id)


def mark_attempt_launch_terminated(project_root: Path, attempt_id: str, *,
                                   exit_code: int | None = None,
                                   finished_at: int | None = None) -> dict | None:
    try:
        path = resolve_attempt_launch_path(project_root, attempt_id)
    except ValueError:
        return None
    with _attempt_launch_lock(path):
        record = _read_attempt_launch_file(path, attempt_id)
        if record is None:
            return None
        record = dict(record)
        record["terminated"] = True
        record["exit_code"] = exit_code if type(exit_code) is int else None
        record["finished_at"] = int(time.time() * 1000) if finished_at is None else int(finished_at)
        atomic_write_json(path, record)
    return record


def _binding_context(binding) -> dict | None:
    if not isinstance(binding, dict):
        return None
    attempt_id = binding.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        return None
    root = binding.get("project_root") or binding.get("cwd")
    if root is None:
        return None
    worktree = binding.get("worktree_path") or binding.get("worktree") or os.fspath(root)
    return {
        "project_root": root,
        "attempt_id": attempt_id,
        "worktree_path": os.fspath(worktree),
        "session_id": binding.get("session_id"),
        "lease_epoch": binding.get("lease_epoch"),
        "started_at": binding.get("started_at"),
    }


def _register_bound_launch(ctx: dict, proc, create_time_ns) -> None:
    binding = ctx.get("attempt_launch_binding")
    if not isinstance(binding, dict):
        return
    with contextlib.suppress(Exception):
        register_attempt_launch(
            binding["project_root"], attempt_id=binding["attempt_id"], owner_pid=proc.pid,
            create_time_ns=create_time_ns, worktree_path=binding["worktree_path"],
            session_id=binding.get("session_id"), lease_epoch=binding.get("lease_epoch"),
            started_at=binding.get("started_at"))
        ctx["bound_launch_active"] = binding


def _mark_bound_launch_terminated(ctx: dict, proc) -> None:
    binding = ctx.get("bound_launch_active")
    if not isinstance(binding, dict) or proc is None:
        return
    rc = proc.returncode
    with contextlib.suppress(Exception):
        mark_attempt_launch_terminated(
            binding["project_root"], binding["attempt_id"],
            exit_code=rc if type(rc) is int else None,
            finished_at=int(time.time() * 1000))


_FENCED_OUTCOME = {"ok": False, "error_code": "lease_fenced", "process_spawned": False,
                   "qualified_stop_proven": True, "reply_text": "", "stderr_excerpt": "",
                   "exit_code": None, "duration_ms": 0}
def _override_spawn_env(executor: dict):
    if "_resolved_env" in executor:
        raw = executor.get("_resolved_env")
        if raw is None:
            return None
        return validate_executor_env(raw)
    if "env" not in executor:
        return None
    return validate_executor_env(executor.get("env"))
def _blocked_spawn_keys(executor: dict) -> tuple[str, ...]:
    if "_resolved_blocked_env_keys" in executor:
        raw = executor.get("_resolved_blocked_env_keys")
    elif "blocked_env_keys" in executor:
        raw = executor.get("blocked_env_keys")
    else:
        return ()
    if raw == () or raw == []:
        return ()
    return validate_blocked_env_keys(raw)
def _spawn_policy(executor):
    if not isinstance(executor, dict):
        return None, None, ()
    overrides = _override_spawn_env(executor)
    blocked = _blocked_spawn_keys(executor)
    if not overrides and not blocked:
        return None, overrides, blocked
    return merge_process_env(overrides, blocked_env_keys=blocked), overrides, blocked
def _argv_with_resolved_executable(argv, merged_env, blocked):
    resolved_argv = list(argv)
    if merged_env is None or not resolved_argv:
        return resolved_argv
    found = resolve_command_executable(resolved_argv[0], merged_env, blocked_env_keys=blocked)
    if found is None:
        raise FileNotFoundError(f"executable not found in effective PATH: {resolved_argv[0]}")
    resolved_argv[0] = found
    return resolved_argv
def _spawn_env(executor) -> dict[str, str] | None:
    merged, _overrides, _blocked = _spawn_policy(executor)
    return merged
def _spawn(executor, argv, project_root, stdout_handle, stderr_handle):
    stdin = subprocess.PIPE if executor.get("stdin_mode") == "prompt" else subprocess.DEVNULL
    kwargs = ({"creationflags": _FLAGS | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
              if os.name == "nt" else {"start_new_session": True})
    merged_env, _overrides, blocked = _spawn_policy(executor)
    if merged_env is not None:
        kwargs["env"] = merged_env
    argv = _argv_with_resolved_executable(argv, merged_env, blocked)
    return subprocess.Popen(argv, cwd=os.fspath(project_root), stdin=stdin,
                            stdout=stdout_handle, stderr=stderr_handle, shell=False, **kwargs)
def _arm_telemetry(proc, argv, project_root, timeout, idle, liveness_mode):
    """Passive watchdog registration. Telemetry failures never break execution."""
    run_id = f"exec-{proc.pid}-{int(time.time() * 1000)}"
    with contextlib.suppress(Exception):
        record_watched_start(run_id=run_id, pid=proc.pid, argv=argv, cwd=os.fspath(project_root),
                             idle_timeout_sec=idle or timeout, wall_timeout_sec=timeout, liveness_mode=liveness_mode)
    return run_id
def _telemetry_fields(reason: str, rc, was_active: bool = False) -> tuple[str, str | None]:
    if reason == "timeout":
        return "wall_timed_out", ("wall_timeout_while_active" if was_active else "wall_timeout_exceeded")
    return {"idle": ("idle_stalled", "output_idle_exceeded"), "cancelled": ("cancelled", "cancelled_by_user"),
            "aborted": ("aborted", "launch_exception_aborted")}.get(
        reason, ("completed" if rc == 0 else "nonzero_exit", None))
def _finish_telemetry(run_id, reason, proc, elapsed, proven, liveness_mode, was_active=False):
    if run_id is None:
        return
    rc = None if proc is None else proc.returncode
    status, stall = _telemetry_fields(reason, rc, was_active)
    with contextlib.suppress(Exception):
        record_watched_finish(run_id=run_id, status=status, returncode=rc, elapsed_sec=elapsed / 1000.0,
                              qualified_stop_proven=proven, liveness_mode=liveness_mode, stall_reason=stall)
def _stop_tree(proc, graceful_sec: float = 3.0, *, terminate_fn=None) -> tuple[bool, bool]:
    terminate = terminate_fn or terminate_process_tree
    try:
        return terminate(proc, graceful_sec=graceful_sec)
    except (OSError, subprocess.SubprocessError):
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
        return proc.poll() is not None, False
def _feed_stdin(proc, executor: dict, prompt_text: str) -> None:
    if proc.stdin is None:
        return
    try:
        if executor.get("stdin_mode") == "prompt":
            proc.stdin.write(prompt_text.encode("utf-8"))
    finally:
        _close_handle(proc.stdin)
def _file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
def _wait_reason(proc, cancel_event, started, timeout, idle, paths, liveness_mode, *, observe_fn=None):
    last_at, last_n, last_counters, last_observe = time.monotonic(), 0, None, 0.0
    while proc.poll() is None:
        if observe_fn is not None and time.monotonic() - last_observe >= 1.0:
            observe_fn(proc.pid)
            last_observe = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            return "cancelled", round(max(0.0, time.monotonic() - last_at), 3), False
        now, size = time.monotonic(), sum(_file_bytes(path) for path in paths)
        last_n, last_at = (size, now) if size > last_n else (last_n, last_at)
        if liveness_mode == "process_activity":
            counters = sample_process_tree_activity(proc.pid)
            if counters is not None:
                last_at = now if last_counters is not None and counters != last_counters else last_at
                last_counters = counters
        if now - started >= timeout:
            age = now - last_at
            return "timeout", round(max(0.0, age), 3), bool(liveness_mode != "wall_only" and idle is not None and age < idle)
        if idle is not None and liveness_mode != "wall_only" and now - last_at >= idle:
            return "idle", round(max(0.0, now - last_at), 3), False
        time.sleep(0.15)
    return "exited", round(max(0.0, time.monotonic() - last_at), 3), False
def _close_handle(handle) -> None:
    with contextlib.suppress(OSError):
        handle.close()
def _read_log(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
def _error_outcome(proc, stderr, error_code, elapsed, killed, proven, liveness, stall="launch_exception_aborted"):
    """Post-spawn failures keep spawned semantics and stop proof honest."""
    rc = -1 if proc is None or proc.returncode is None else proc.returncode
    return {"process_spawned": True, "ok": False, "cancelled": False, "reply_text": "", "exit_code": rc,
            "error_code": error_code, "stdout": "", "stderr": stderr, "stderr_excerpt": (stderr or "")[-600:],
            "duration_ms": elapsed, "killed_tree": bool(killed), "qualified_stop_proven": bool(proven),
            "stall_reason": stall, "liveness_mode": liveness, "was_active_at_timeout": False, "last_activity_age_sec": None}
def _io_error_outcome(proc, stderr, elapsed, killed_tree, proven, liveness_mode) -> dict:
    return _error_outcome(proc, stderr, "executor_post_spawn_io_error", elapsed, killed_tree, proven, liveness_mode)
def _liveness_mode(executor: dict) -> str:
    mode = executor.get("liveness_mode")
    return mode if mode in _LIVENESS_MODES else "process_activity"
def _graceful_stop_sec(executor: dict, budget: float | None = None) -> float:
    value = executor.get("graceful_stop_sec")
    if value is None:
        return 3.0 if budget is None or budget >= 15.0 else min(0.2, max(0.0, budget) * 0.25)
    try:
        number = 3.0 if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return 3.0
    return number if math.isfinite(number) and number >= 0 else 3.0
def _stopped(proof_fn, records: list[dict]) -> bool:
    result = None
    with contextlib.suppress(Exception):
        result = (proof_fn or verify_or_terminate_process_set)(records)
    return isinstance(result, dict) and result.get("qualified_stop_proven") is True
def _observe(ctx: dict, pid: int) -> None:
    fn = ctx["descendants_fn"] or (lambda p: snapshot_descendants(p, fail_on_error=True))
    try:
        rows = fn(pid)
    except Exception:
        ctx["snapshot_failed"] = True
        return
    if rows is None:
        ctx["snapshot_failed"] = True
        return
    observed = ctx["observed"]
    for item in rows:
        key = item.get("pid") if isinstance(item, dict) else None
        if type(key) is int and key > 0 and observed.get(key) is None:
            observed[key] = item.get("create_time_ns")
def _start_child(ctx: dict, executor, argv, project_root, stdout_handle, stderr_handle, started):
    proc = (ctx["spawn_fn"] or _spawn)(executor, argv, project_root, stdout_handle, stderr_handle)
    ctx["proc"] = proc
    ct, hook = _pid_create_time_ns(proc.pid), ctx["child_process_hook"]
    _register_bound_launch(ctx, proc, ct)
    if not callable(hook):
        return None
    try:
        hook("register", pid=proc.pid, create_time_ns=ct)
    except Exception:
        ctx["skip_stop"] = True
        ctx["proven"] = _stopped(ctx["stop_proof_fn"], [{"pid": proc.pid, "create_time_ns": ct}])
        ctx["killed_tree"], ctx["elapsed"] = not ctx["proven"], max(0, int((time.monotonic() - started) * 1000))
        return _error_outcome(proc, "child_process_registration_failed", "post_spawn_register_failed",
                              ctx["elapsed"], ctx["killed_tree"], ctx["proven"], ctx["liveness_mode"])
    ctx["registered"] = True
def _await_child(ctx: dict, proc, executor, argv, prompt_text, project_root, cancel_event,
                 started, timeout, idle, watched, liveness_mode) -> None:
    ctx["run_id"] = (ctx["arm_fn"] or _arm_telemetry)(proc, argv, project_root, timeout, idle, liveness_mode)
    _feed_stdin(proc, executor, prompt_text)
    observer = lambda pid: _observe(ctx, pid)
    wait = ctx["wait_fn"] or _wait_reason
    try:
        state = wait(proc, cancel_event, started, timeout, idle, watched, liveness_mode, observe_fn=observer)
    except TypeError:
        state = wait(proc, cancel_event, started, timeout, idle, watched, liveness_mode)
    state = state if isinstance(state, tuple) else (state, None, False)
    ctx["reason"], ctx["last_age"], ctx["was_active"] = state[0], state[1], state[2]
    _observe(ctx, proc.pid)
def _finalize_process(ctx: dict, started: float, graceful: float) -> None:
    proc = ctx["proc"]
    if proc is not None and not ctx["skip_stop"] and proc.poll() is None:
        ctx["killed_tree"], ctx["proven"] = (ctx["stop_tree_fn"] or _stop_tree)(proc, graceful)
    observed = [{"pid": pid, "create_time_ns": ct} for pid, ct in ctx["observed"].items()]
    if observed and not _stopped(ctx["stop_proof_fn"], observed):
        ctx["proven"] = False
    if ctx.get("snapshot_failed"):
        ctx["proven"] = False
    ctx["elapsed"] = max(0, int((time.monotonic() - started) * 1000))
    if proc is not None and proc.poll() is not None:
        (ctx["finish_fn"] or _finish_telemetry)(ctx["run_id"], ctx["reason"], proc, ctx["elapsed"],
                                                ctx["proven"], ctx["liveness_mode"], ctx["was_active"])
    _mark_bound_launch_terminated(ctx, proc)
    hook = ctx["child_process_hook"]
    if ctx["registered"] and ctx["proven"] is True and callable(hook):
        with contextlib.suppress(Exception):
            hook("unregister", pid=proc.pid)
def _packed_result(ctx: dict, watched, liveness_mode: str):
    proc = ctx["proc"]
    if ctx["spawn_error"]:
        return _io_error_outcome(proc, ctx["spawn_error"], ctx["elapsed"], ctx["killed_tree"], ctx["proven"], liveness_mode)
    code = -1 if proc is None else proc.returncode
    stall = _telemetry_fields(ctx["reason"], code, ctx["was_active"])[1]
    return (ctx["reason"], code, _read_log(watched[0]), _read_log(watched[1]), ctx["elapsed"], ctx["killed_tree"], ctx["proven"], stall, liveness_mode, bool(ctx["was_active"]), ctx["last_age"])
def _execute_process(ctx, executor, argv, project_root, prompt_text, cancel_event, started, timeout,
                     idle, watched, liveness_mode, graceful, stdout_handle, stderr_handle):
    try:
        failure = _start_child(ctx, executor, argv, project_root, stdout_handle, stderr_handle, started)
        if failure is not None:
            return failure
        proc = ctx["proc"]
        _await_child(ctx, proc, executor, argv, prompt_text, project_root, cancel_event,
                     started, timeout, idle, watched, liveness_mode)
        alive = proc.poll() is None
        ctx["proven"] = ctx["reason"] == "exited" and not alive
        if ctx["reason"] != "exited" and alive:
            ctx["killed_tree"], ctx["proven"] = (ctx["stop_tree_fn"] or _stop_tree)(proc, graceful)
    except OSError as exc:
        if ctx["proc"] is None:
            raise
        ctx["reason"], ctx["spawn_error"] = "aborted", "executor_post_spawn_io_error: " + str(exc)
    except BaseException:
        if ctx["proc"] is not None and ctx["proc"].poll() is None:
            ctx["reason"] = "aborted"
        raise
    finally:
        _finalize_process(ctx, started, graceful)
def launch_executor_process(executor, argv, project_root, prompt_text, cancel_event, started, timeout, idle, watched, *,
                            lease_fence_fn=None, child_process_hook=None, descendants_fn=None, stop_proof_fn=None,
                            spawn_fn=None, wait_fn=None, stop_tree_fn=None, arm_fn=None, finish_fn=None,
                            attempt_launch_record=None, launch_binding=None):
    if callable(lease_fence_fn) and not lease_fence_fn():
        return dict(_FENCED_OUTCOME)
    stdout_handle, stderr_handle = watched[0].open("wb"), watched[1].open("wb")
    liveness_mode, graceful = _liveness_mode(executor), _graceful_stop_sec(executor, idle if idle is not None else timeout)
    binding = attempt_launch_record if attempt_launch_record is not None else launch_binding
    ctx = {"spawn_fn": spawn_fn, "wait_fn": wait_fn, "stop_tree_fn": stop_tree_fn, "arm_fn": arm_fn,
           "finish_fn": finish_fn, "descendants_fn": descendants_fn, "stop_proof_fn": stop_proof_fn,
           "child_process_hook": child_process_hook, "observed": {}, "registered": False, "proven": False,
           "killed_tree": False, "skip_stop": False, "reason": "exited", "run_id": None, "spawn_error": "",
           "was_active": False, "last_age": None, "elapsed": 0, "proc": None, "liveness_mode": liveness_mode,
           "snapshot_failed": False, "attempt_launch_binding": _binding_context(binding),
           "bound_launch_active": None}
    try:
        early = _execute_process(ctx, executor, argv, project_root, prompt_text, cancel_event, started,
                                 timeout, idle, watched, liveness_mode, graceful, stdout_handle, stderr_handle)
    finally:
        _close_handle(stdout_handle)
        _close_handle(stderr_handle)
    if isinstance(early, dict):
        return early
    return _packed_result(ctx, watched, liveness_mode)
