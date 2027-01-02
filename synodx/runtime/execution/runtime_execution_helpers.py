"""Extracted submodule ``runtime_execution_helpers`` from ``runtime.py``."""

import hashlib
import os
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path
from synodx.runtime.adapters import adapters
from synodx.runtime.execution import runtime_capture as _capture_module
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _validate_budget(timeout_seconds, output_limit_bytes):
    if timeout_seconds is not None and (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not 0 < timeout_seconds < float('inf')):
        raise ValueError('timeout_seconds must be a positive finite number')
    if (not isinstance(output_limit_bytes, int)
            or isinstance(output_limit_bytes, bool)
            or output_limit_bytes <= 0):
        raise ValueError('output_limit_bytes must be a positive integer')


def _project_custody(custody):
    """返回已验证的 project 凭据：直接已 start 的 C4，或既有 M 包装内同一 inner。"""
    if custody is None:
        return None
    try:
        from synodx.orchestration.pipeline.project_execution_custody import ProjectExecutionCustody
    except Exception:
        return None
    if (isinstance(custody, ProjectExecutionCustody)
            and getattr(custody, '_started', False) is True):
        return custody
    try:
        from synodx.orchestration.pipeline.pipeline_runtime import _Custody, ProductionCustody
    except Exception:
        return None
    if type(custody) not in (_Custody, ProductionCustody):
        return None
    inner = getattr(custody, '_inner_custody', None)
    if type(inner) is not ProjectExecutionCustody:
        return None
    if getattr(inner, '_started', False) is not True:
        return None
    if custody._store is not inner.store:
        return None
    if custody._permit != inner.permit_record_digest:
        return None
    return inner


def _resolve_log_dir(cwd, log_dir, custody=None):
    from synodx.runtime.paths import checked
    root = Path(cwd).absolute()
    provided = Path(log_dir)
    if not provided.is_absolute():
        provided = root / provided
    try:
        runtime_base = Path(checked(root, '.runtime'))
        try:
            relative = provided.relative_to(root)
        except ValueError:
            raise ValueError('log_dir must be inside the isolation root')
        target = Path(checked(root, relative))
        if target != runtime_base and runtime_base not in target.parents:
            raise ValueError(
                'log_dir must be inside the isolation root .runtime')
        return target
    except ValueError as exc:
        if 'root marker missing' not in str(exc):
            raise
    verified = _project_custody(custody)
    if verified is None:
        raise ValueError('root marker missing')
    return _resolve_project_log_dir(root, provided, verified)


def _resolve_project_log_dir(root, provided, custody):
    """正式 project 分支：须已核 custody 的 cwd/log 与真实 Git 工作树。"""
    from synodx.runtime.paths import canonical_absolute, git_root, project_checked
    from synodx.orchestration.pipeline import project_execution_read as reader
    ctx = reader.permit_context(
        custody.store, custody.store.read(),
        custody.permit_record_digest, False)
    manifest = ctx['launch_manifest']
    actual_root = Path(canonical_absolute(root))
    if actual_root != Path(canonical_absolute(manifest['cwd'])):
        raise ValueError('log_dir must match the permitted execution cwd')
    execution = git_root(actual_root)
    if execution is None:
        raise ValueError('root marker missing')
    canonical = Path(canonical_absolute(provided))
    base = None
    for candidate in (actual_root, execution):
        try:
            relative = canonical.relative_to(candidate)
        except ValueError:
            continue
        base = candidate
        break
    if base is None:
        raise ValueError('log_dir must be inside the execution root')
    target = Path(project_checked(base, relative))
    runtime_base = Path(canonical_absolute(base / '.runtime'))
    if target != runtime_base and runtime_base not in target.parents:
        raise ValueError('log_dir must be inside the execution root .runtime')
    if target != Path(canonical_absolute(manifest['log_dir'])):
        raise ValueError('log_dir must match the permitted manifest log_dir')
    return target


def _verify_project_launch(custody, argv, env):
    """Popen 前对正式 permit 的 argv/env/claim/host 逐项重核。"""
    from synodx.orchestration.pipeline import project_execution_custody as custody_module
    from synodx.orchestration.pipeline import project_execution_read as reader
    from synodx.runtime.launch import profile_launch_runtime
    store = custody.store
    state = store.read()
    ctx = reader.permit_context(
        store, state, custody.permit_record_digest, False)
    manifest = ctx['launch_manifest']
    if list(argv) != list(manifest.get('argv') or []):
        raise ValueError('launch_argv_mismatch')
    custody_module.host_binding(manifest)
    claim = reader.claim(state, ctx['claim_id'])
    if (claim.get('occupancy') != 'held'
            or claim.get('epoch') != ctx['epoch']
            or claim.get('work_ref') != ctx['work_ref']):
        raise ValueError('permit_not_current')
    try:
        expected = profile_launch_runtime.environment_from_spec(
            manifest.get('environment_spec_ref'))
    except Exception as exc:
        raise ValueError('launch_environment_unproven') from exc
    if env is None or dict(env) != expected:
        raise ValueError('launch_environment_mismatch')
    return manifest


resolve_log_dir = _resolve_log_dir


_pump_stream = _capture_module.pump_stream


_supervise = _capture_module.supervise


_classify_failure = _capture_module.classify_failure


_terminate_tree = _capture_module.terminate_tree


_close = _capture_module.close


_write_logs = _capture_module.write_logs


def _collect(proc, timeout_seconds, output_limit_bytes):
    return _capture_module.collect(proc, timeout_seconds, output_limit_bytes)


def _recorded_capture_failure(failure, returncode):
    """非零进程 exit 留在 native returncode；capture.failure 只留传输错误。"""
    from synodx.runtime.execution import execution_capture as release
    if failure == release.legacy_exit_failure(returncode):
        return None
    return failure


def run_bounded(argv, cwd, log_dir, timeout_seconds, output_limit_bytes,
                env=None, *, custody=None):
    from synodx.runtime.execution import runtime_capture as capture
    _validate_budget(timeout_seconds, output_limit_bytes)
    start = time.monotonic()

    popen_kwargs = {}
    if os.name != 'nt':
        popen_kwargs['start_new_session'] = True
    if env is not None:
        popen_kwargs['env'] = env
    with capture.prestart_boundary(custody, argv, cwd, log_dir) as boundary:
        with custody.start(argv) if custody is not None else nullcontext():
            verified = _project_custody(custody)
            log_path = _resolve_log_dir(cwd, log_dir, verified)
            if verified is not None:
                _verify_project_launch(verified, argv, env)
            log_path.mkdir(parents=True, exist_ok=custody is None)
            boundary.enter_popen()
            seam = require_replay_seam_or_none("io.pipeline.run_bounded")
            if seam is not None:
                proc = seam.intercept_bounded_subprocess(argv, cwd)
            else:
                proc = subprocess.Popen(
                    argv, cwd=str(cwd), shell=False, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs,
                )
    observed = False
    try:
        if custody is not None:
            custody.observe('spawn', proc)
            observed = True
    except Exception:
        capture.terminate_tree(proc)
        raise
    finally:
        out_bytes, err_bytes, failure, drained, reader_eof = capture.collect(
            proc, timeout_seconds, output_limit_bytes)
        recorded_failure = _recorded_capture_failure(failure, proc.returncode)
        try:
            capture.write_logs(log_path, out_bytes, err_bytes)
        finally:
            if observed:
                finish = getattr(custody, 'finish', None)
                if callable(finish):
                    actual = capture.build_capture(
                        log_path, out_bytes, err_bytes, recorded_failure,
                        drained, reader_eof)
                    capture.deliver(proc, actual, finish)
                elif drained:
                    custody.observe('stop', proc)
    wall = time.monotonic() - start
    if failure:
        raise RuntimeError(failure)
    return {
        'stdout': out_bytes.decode('utf-8'),
        'stderr': err_bytes.decode('utf-8'),
        'exit_code': proc.returncode,
        'wall_seconds': wall,
        'stdout_sha256': hashlib.sha256(out_bytes).hexdigest(),
        'stderr_sha256': hashlib.sha256(err_bytes).hexdigest(),
    }


def _validate_turn_capability(adapter, max_turns):
    if max_turns is None:
        return
    if (not isinstance(max_turns, int)
            or isinstance(max_turns, bool)
            or max_turns <= 0):
        raise ValueError('max_turns must be a positive integer')
    if adapters.turn_cap_capability(adapter) != 'mapped':
        raise ValueError('turn_cap_unsupported')
