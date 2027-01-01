"""Layer 6 subpackage: isolated multi-process shard runner for ``synodx verify``."""
from __future__ import annotations

import json, math, os, subprocess, sys, tempfile, threading, time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.interfaces.governance.verify_change_routing import (
    _aggregate_shard_records,
    _build_shard_worker_env,
    _compute_job_assign_fallback,
    _read_shard_result,
    resolve_verify_jobs,
)
from synodx.telemetry.watchdog.headless_watchdog_helpers import (
    claim_and_reap_process_entry,
    create_and_assign_win32_job,
    merge_reap_outcome,
    reap_win32_job,
    terminate_process_tree,
)

_ROUTING_FILE_PATH = str(Path(__file__).resolve().with_name("verify_change_routing.py"))


def _is_valid_module_name(mod: object) -> bool:
    return isinstance(mod, str) and bool(mod) and all(p.isidentifier() for p in mod.split("."))

_SHARD_RUNNER_SCRIPT = """import importlib, importlib.util, json, os, site, sys, time, traceback, unittest
if sys.stdin.readline() != 'go\\n':
    sys.exit(2)
try:
    sys.stdin.close()
except OSError:
    pass
site.main()
for _s in (sys.stdout, sys.stderr):
    _rc = getattr(_s, 'reconfigure', None)
    if callable(_rc):
        try:
            _rc(encoding='utf-8', errors='replace')
        except (OSError, ValueError):
            pass
with open(sys.argv[1], 'r', encoding='utf-8') as _fh:
    spec = json.load(_fh)
root_dir = spec['root']
for _p in reversed([root_dir, *spec.get('extra_pythonpath', [])]):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
_ms = importlib.util.spec_from_file_location('_synodx_vcr', spec['routing_file'])
_mod = importlib.util.module_from_spec(_ms)
_ms.loader.exec_module(_mod)
RecRes = _mod.RecordingTestResult
started = time.time()
loader = unittest.TestLoader()
suite = unittest.TestSuite()
if spec['mode'] == 'discover':
    for rel in spec['files']:
        mod_name = rel[:-3].replace('/', '.')
        full_p = os.path.join(root_dir, rel)
        exp = os.path.splitext(os.path.normcase(os.path.realpath(full_p)))[0]
        try:
            loaded = importlib.import_module(mod_name)
        except unittest.SkipTest as exc:
            def _sk(self, _r=str(exc)):
                raise unittest.SkipTest(_r)
            cls = type('ModuleSkipped', (unittest.TestCase,), {'__module__': 'unittest.loader', mod_name: _sk})
            suite.addTest(cls(mod_name))
            continue
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            tb = traceback.format_exc()
            def _er(self, _m=f'Failed to import test module: {mod_name}\\n{tb}'):
                raise ImportError(_m)
            cls = type('_FailedTest', (unittest.TestCase,), {'__module__': 'unittest.loader', mod_name: _er})
            suite.addTest(cls(mod_name))
            continue
        mf = getattr(loaded, '__file__', None) or ''
        act = os.path.splitext(os.path.normcase(os.path.realpath(mf)))[0] if mf else ''
        if act != exp:
            msg = f'{mod_name!r} module incorrectly imported from {mf!r}. Expected {full_p!r}.'
            def _mm(self, _m=msg):
                raise ImportError(_m)
            cls = type('_FailedTest', (unittest.TestCase,), {'__module__': 'unittest.loader', mod_name: _mm})
            suite.addTest(cls(mod_name))
            continue
        suite.addTest(loader.loadTestsFromModule(loaded, pattern='test*.py'))
else:
    suite = loader.loadTestsFromNames(spec['modules'])
res = unittest.TextTestRunner(verbosity=1, resultclass=RecRes).run(suite)
payload = {
    'tests_run': res.testsRun, 'ok': res.wasSuccessful(), 'failures': len(res.failures),
    'errors': len(res.errors), 'skipped': len(res.skipped), 'outcomes': res.recorded_outcomes,
    'worker_pid': os.getpid(), 'started_at': started, 'ended_at': time.time(),
}
tmp_out = spec['result_file'] + '.tmp'
with open(tmp_out, 'w', encoding='utf-8') as _out:
    json.dump(payload, _out, ensure_ascii=False)
os.replace(tmp_out, spec['result_file'])
sys.exit(0 if res.wasSuccessful() else 1)
"""


def default_archify_renderer() -> str | None:
    explicit = os.environ.get("ARCHIFY_WORKFLOW_RENDERER")
    if explicit:
        return explicit
    cand = (
        Path.home() / ".agents" / "skills" / "archify"
        / "renderers" / "workflow" / "render-workflow.mjs"
    )
    return str(cand) if cand.is_file() else None


def shard_extra_env() -> dict[str, str]:
    renderer = default_archify_renderer()
    return {"ARCHIFY_WORKFLOW_RENDERER": renderer} if renderer else {}


def _commit_job_and_release(
    proc, entry_key: str, worker_index: int, *,
    active_lock: threading.Lock, cancel_event: threading.Event,
    active_entries: dict, reap_outcomes: dict, release_state: dict,
    job_attacher, job_reaper, hooks: Mapping,
) -> tuple[bool, bool, bool]:
    """Attach Win32 Job and release ``go\\n`` under a single lock; reap outside lock."""
    if callable(hooks.get("before_attach")):
        hooks["before_attach"](worker_index, proc)
    jh = job_attacher(proc) if os.name == "nt" else None
    if callable(hooks.get("after_attach")):
        hooks["after_attach"](worker_index, proc, jh)
    attach_failed = cancelled = False
    stdin_err: str | None = None
    with active_lock:
        ent = active_entries.get(entry_key)
        if os.name == "nt" and not jh:
            attach_failed = True
            if ent is not None:
                ent["attach_failed"] = True
            release_state["attach_failed"] = True
            cancel_event.set()
        elif ent is not None and not ent.get("claimed") and not cancel_event.is_set():
            ent["job_handle"], ent["state"] = jh, "released"
            release_state["ever_released"] = True
            jh = None
            try:
                proc.stdin.write(b"go\n")
                proc.stdin.flush()
                proc.stdin.close()
            except OSError as exc:
                stdin_err = f"stdin_write_failed:{type(exc).__name__}"
                cancel_event.set()
        else:
            cancelled = True
    if jh is not None:
        job_ok = bool(job_reaper(jh))
        merge_reap_outcome(
            entry_key, active_lock, reap_outcomes, worker_index=worker_index,
            stop_proven=job_ok,
            cleanup_error=(None if job_ok else "untransferred_job_reap_failed"),
            idle_reap_proven=None,
        )
    if stdin_err is not None:
        merge_reap_outcome(
            entry_key, active_lock, reap_outcomes, worker_index=worker_index,
            stop_proven=False, cleanup_error=stdin_err, idle_reap_proven=None,
        )
    return attach_failed, cancelled, stdin_err is not None


def _run_unittest_shard(
    root: Path, shard_items: Sequence[str], *, worker_index: int, mode: str,
    timeout_sec: float, extra_env: Mapping[str, str] | None,
    extra_pythonpath: Sequence[str], active_lock: threading.Lock,
    cancel_event: threading.Event, active_entries: dict, reap_outcomes: dict,
    release_state: dict, job_attacher, job_reaper, terminate_fn,
    popen_fn=subprocess.Popen, hooks: Mapping | None = None,
) -> dict:
    hk = hooks or {}
    entry_key = f"shard-{worker_index}"
    with tempfile.TemporaryDirectory(
        prefix=f"synodx-shard-{worker_index}-", ignore_cleanup_errors=True,
    ) as td:
        base = Path(td).resolve()
        spec_p, res_p, out_p = base / "shard-spec.json", base / "shard-result.json", base / "shard-out.log"
        spec = {
            "root": str(Path(root).resolve()), "mode": mode,
            "files": list(shard_items) if mode == "discover" else [],
            "modules": list(shard_items) if mode == "modules" else [],
            "result_file": str(res_p), "routing_file": _ROUTING_FILE_PATH,
            "extra_pythonpath": list(extra_pythonpath),
        }
        spec_p.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        env = _build_shard_worker_env(base, extra_env)
        if cancel_event.is_set():
            return {"worker_index": worker_index, "ok": False, "cancelled": True, "tests_run": 0}
        proc, done_ev = None, threading.Event()
        timed_out = cancelled = attach_failed = False
        rc = None
        with open(out_p, "wb") as out_fh:
            try:
                argv = [sys.executable, "-X", "utf8", "-I", "-S", "-B", "-c", _SHARD_RUNNER_SCRIPT, str(spec_p)]
                proc = popen_fn(
                    argv, cwd=str(root), env=env, stdin=subprocess.PIPE,
                    stdout=out_fh, stderr=subprocess.STDOUT,
                )
                if callable(hk.get("after_popen")):
                    hk["after_popen"](worker_index, proc)
                with active_lock:
                    if cancel_event.is_set():
                        cancelled = True
                    active_entries[entry_key] = {
                        "proc": proc, "job_handle": None, "claimed": False,
                        "state": "registered", "attach_failed": False,
                        "worker_index": worker_index, "done_event": done_ev,
                    }
                if not cancelled:
                    attach_failed, cancelled, write_err = _commit_job_and_release(
                        proc, entry_key, worker_index, active_lock=active_lock,
                        cancel_event=cancel_event, active_entries=active_entries,
                        reap_outcomes=reap_outcomes, release_state=release_state,
                        job_attacher=job_attacher, job_reaper=job_reaper, hooks=hk,
                    )
                    if not attach_failed and not cancelled and not write_err:
                        deadline = time.monotonic() + timeout_sec
                        while proc.poll() is None:
                            if cancel_event.is_set():
                                cancelled = True
                                break
                            if time.monotonic() >= deadline:
                                timed_out = True
                                break
                            time.sleep(0.05)
                        rc = proc.poll()
            finally:
                if proc is not None:
                    claimed, _, _ = claim_and_reap_process_entry(
                        entry_key, active_lock, active_entries, reap_outcomes,
                        job_reaper=job_reaper, terminate_fn=terminate_fn,
                    )
                    if not claimed:
                        done_ev.wait(timeout=5.0)
                    if rc is None:
                        rc = proc.poll()
        with active_lock:
            ro = dict(reap_outcomes.get(entry_key) or {})
        stop_p, c_err = ro.get("stop_proven"), ro.get("cleanup_error")
        data, valid_json = _read_shard_result(res_p)
        ok = (
            not timed_out and not cancelled and not attach_failed and c_err is None
            and stop_p is True and rc == 0 and valid_json and data["ok"] is True
        )
        out_txt = out_p.read_text(encoding="utf-8", errors="replace") if out_p.is_file() else ""
        return {
            "worker_index": worker_index, "ok": ok, "timed_out": timed_out,
            "cancelled": cancelled, "attach_failed": attach_failed,
            "stop_proven": stop_p, "cleanup_error": c_err, "returncode": rc,
            "data": data, "tests_run": data["tests_run"] if valid_json else 0,
            "output": out_txt,
        }


def _cancel_and_reap_all(
    active_lock: threading.Lock, cancel_event: threading.Event,
    active_entries: dict, reap_outcomes: dict, futures: Sequence, *,
    job_reaper, terminate_fn,
) -> None:
    with active_lock:
        cancel_event.set()
        keys = list(active_entries.keys())
    for fut in futures:
        fut.cancel()
    for key in keys:
        claim_and_reap_process_entry(
            key, active_lock, active_entries, reap_outcomes,
            job_reaper=job_reaper, terminate_fn=terminate_fn,
        )


def _poll_shard_futures(
    futures: Sequence, active_lock: threading.Lock, cancel_event: threading.Event,
    active_entries: dict, reap_outcomes: dict, *, job_reaper, terminate_fn,
) -> tuple[list[dict], bool]:
    pending, records, saw_exc = list(futures), [], False
    while pending:
        done_now = [f for f in pending if f.done()]
        if not done_now:
            time.sleep(0.05)
            continue
        for fut in done_now:
            pending.remove(fut)
            try:
                rec = fut.result()
            except Exception as exc:
                saw_exc = True
                print(f"FAIL: shard_worker_exception: {type(exc).__name__}: {exc}")
                _cancel_and_reap_all(
                    active_lock, cancel_event, active_entries, reap_outcomes,
                    futures, job_reaper=job_reaper, terminate_fn=terminate_fn,
                )
                return (records, True)
            records.append(rec)
            if not rec["ok"]:
                _cancel_and_reap_all(
                    active_lock, cancel_event, active_entries, reap_outcomes,
                    futures, job_reaper=job_reaper, terminate_fn=terminate_fn,
                )
                return (records, False)
    return (records, saw_exc)


_DEFAULT_TIMEOUT = object()


def run_sharded_unittest_modules(
    root: Path, items: Sequence[str], *, jobs: int, mode: str = "modules",
    timeout_sec: float = _DEFAULT_TIMEOUT, extra_env: Mapping[str, str] | None = None,
    extra_pythonpath: Sequence[str] = (), collect_meta: dict | None = None,
    job_attacher=None, job_reaper=None, terminate_fn=None,
    popen_fn=subprocess.Popen, hooks: Mapping | None = None,
) -> tuple[bool, int]:
    if timeout_sec is _DEFAULT_TIMEOUT:
        timeout_sec = runtime_timeout("VERIFY_SHARD")
    invalid_t = (
        isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float))
        or not math.isfinite(timeout_sec) or timeout_sec <= 0
    )
    if invalid_t:
        raise ValueError("invalid_verify_timeout")
    workers = resolve_verify_jobs(jobs)
    item_list = list(items)
    if mode == "modules":
        for mod in item_list:
            if not _is_valid_module_name(mod):
                raise ValueError(f"invalid_test_module:{mod}")
    shard_n = min(workers, len(item_list))
    shards = [item_list[i::max(1, shard_n)] for i in range(shard_n)]
    attacher = create_and_assign_win32_job if job_attacher is None else job_attacher
    reaper = reap_win32_job if job_reaper is None else job_reaper
    term = terminate_process_tree if terminate_fn is None else terminate_fn
    active_lock, cancel_event = threading.Lock(), threading.Event()
    active_entries, reap_outcomes = {}, {}
    release_state = {"ever_released": False, "attach_failed": False}
    pool = ThreadPoolExecutor(max_workers=max(1, len(shards)))
    futures, records, saw_exc = [], [], False
    try:
        for idx, shard in enumerate(shards):
            futures.append(pool.submit(
                _run_unittest_shard, Path(root), shard, worker_index=idx, mode=mode,
                timeout_sec=float(timeout_sec), extra_env=extra_env,
                extra_pythonpath=extra_pythonpath, active_lock=active_lock,
                cancel_event=cancel_event, active_entries=active_entries,
                reap_outcomes=reap_outcomes, release_state=release_state,
                job_attacher=attacher, job_reaper=reaper, terminate_fn=term,
                popen_fn=popen_fn, hooks=hooks,
            ))
        records, saw_exc = _poll_shard_futures(
            futures, active_lock, cancel_event, active_entries, reap_outcomes,
            job_reaper=reaper, terminate_fn=term,
        )
    except BaseException:
        _cancel_and_reap_all(
            active_lock, cancel_event, active_entries, reap_outcomes,
            futures, job_reaper=reaper, terminate_fn=term,
        )
        pool.shutdown(wait=True, cancel_futures=True)
        _cancel_and_reap_all(
            active_lock, cancel_event, active_entries, reap_outcomes,
            futures, job_reaper=reaper, terminate_fn=term,
        )
        for k, ro in sorted(reap_outcomes.items()):
            if not ro.get("stop_proven") or ro.get("cleanup_error"):
                print(f"SHARD_CLEANUP_DIAG {k}: {ro}")
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        _cancel_and_reap_all(
            active_lock, cancel_event, active_entries, reap_outcomes,
            futures, job_reaper=reaper, terminate_fn=term,
        )
    for fut in futures:
        if fut.done() and not fut.cancelled():
            try:
                rec = fut.result()
                if all(r["worker_index"] != rec["worker_index"] for r in records):
                    records.append(rec)
            except Exception:
                saw_exc = True
    fallback = _compute_job_assign_fallback(active_lock, release_state, reap_outcomes)
    all_ok, total_tests = _aggregate_shard_records(
        records, len(shards), saw_exc, fallback, reap_outcomes, collect_meta,
    )
    if mode == "modules" and all_ok and total_tests == 0:
        print("FAIL: zero_tests_executed")
        return (False, 0)
    return (all_ok, total_tests)
