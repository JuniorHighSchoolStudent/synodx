"""Repository verification shared by local and continuous checks."""

import ast
import contextlib
import os
import subprocess
import sys
import unittest
from collections import deque
from collections.abc import Sequence
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.interfaces.governance.verification_helpers import (
    CORE_GATE_FILES, KNOWN_CLI_SUBCOMMANDS, _git_head_commit, _isolated_test_home,
    _iter_verify_py_files, _normalize_rel_path, doc_governance_checks, documentation,
    run_repository_doc_audit, source_limits, staged_snapshot_root, verify,
)

from synodx.interfaces.governance import (
    verification_helpers as _verification_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _run_git_lines(root: Path, args: Sequence[str]) -> tuple[list[str], str | None]:
    try:
        proc = subprocess.run(
            ['git', '-c', 'core.quotePath=false', *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=runtime_timeout("GIT_DIFF"),
        )
    except (OSError, subprocess.SubprocessError):
        return [], 'git_diff_failed'
    if proc.returncode != 0:
        return [], 'git_diff_failed'
    return [line for line in proc.stdout.splitlines() if line.strip()], None


def discover_changed_files(
    root: Path, *, base_ref: str | None = None, staged_only: bool = False,
) -> tuple[list[str], str | None]:
    root = Path(root)
    changed: set[str] = set()
    diff_cmds: list[list[str]] = []
    if staged_only:
        diff_cmds.append(['diff', '--name-status', '--cached'])
    else:
        if base_ref:
            diff_cmds.append(['diff', '--name-status', f'{base_ref}...HEAD'])
        diff_cmds.extend([
            ['diff', '--name-status', '--cached'],
            ['diff', '--name-status'],
        ])
    for cmd in diff_cmds:
        lines, err = _run_git_lines(root, cmd)
        if err is not None:
            return [], err
        for line in lines:
            parts = line.split('\t')
            if len(parts) >= 3:
                changed.add(_normalize_rel_path(parts[1]))
                changed.add(_normalize_rel_path(parts[2]))
            elif len(parts) == 2:
                changed.add(_normalize_rel_path(parts[1]))
    if not staged_only:
        untracked, err = _run_git_lines(root, ['ls-files', '--others', '--exclude-standard'])
        if err is not None:
            return [], err
        for line in untracked:
            changed.add(_normalize_rel_path(line))
    return sorted(p for p in changed if p), None


def _path_to_module(rel_path: str) -> str | None:
    norm = _normalize_rel_path(rel_path)
    if not norm.endswith('.py'):
        return None
    if not (norm.startswith('synodx/') or norm.startswith('tests/')):
        return None
    stem = norm[:-3]
    if stem.endswith('/__init__'):
        return stem[:-9].replace('/', '.')
    return stem.replace('/', '.')


def _resolve_relative_base(module_name: str, level: int, *, is_package: bool = False) -> str:
    parts = module_name.split('.')
    pkg_parts = parts if is_package else parts[:-1]
    ascend = max(0, level - 1)
    if ascend >= len(pkg_parts):
        return ''
    return '.'.join(pkg_parts[:len(pkg_parts) - ascend])


def _extract_imported_modules(tree: ast.AST, module_name: str, *, is_package: bool = False) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                parts = alias.name.split('.')
                if len(parts) >= 2 and parts[0] in ('synodx', 'tests'):
                    imported.add(f'{parts[0]}.{parts[1]}')
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                mod = node.module or ''
                if mod:
                    imported.add(mod)
                if mod and (mod in ('synodx', 'tests') or mod.startswith(('synodx.', 'tests.'))):
                    for alias in node.names:
                        if alias.name != '*':
                            imported.add(f'{mod}.{alias.name}')
            else:
                base = _resolve_relative_base(module_name, node.level, is_package=is_package)
                if node.module:
                    target = f'{base}.{node.module}' if base else node.module
                    imported.add(target)
                    for alias in node.names:
                        if alias.name != '*':
                            imported.add(f'{target}.{alias.name}')
                elif base:
                    for alias in node.names:
                        if alias.name != '*':
                            imported.add(f'{base}.{alias.name}')
    return imported


def resolve_impacted_test_modules(root: Path, changed_files: Sequence[str]) -> dict:
    root = Path(root)
    changed_list = sorted({_normalize_rel_path(p) for p in changed_files if p})
    reverse_deps: dict[str, set[str]] = {}
    for directory in ('synodx', 'tests'):
        for py_file in _iter_verify_py_files(root, directory):
            rel = py_file.relative_to(root).as_posix()
            mod_name = _path_to_module(rel)
            if mod_name is None:
                continue
            try:
                source = py_file.read_text(encoding='utf-8-sig')
                tree = ast.parse(source, filename=str(py_file))
            except (OSError, SyntaxError, UnicodeDecodeError):
                return {
                    'changed_files': changed_list,
                    'impacted_modules': [],
                    'test_modules': [],
                    'fallback_full': True,
                    'reason': 'ast_parse_error',
                }
            is_pkg = py_file.name == '__init__.py'
            for target in _extract_imported_modules(tree, mod_name, is_package=is_pkg):
                reverse_deps.setdefault(target, set()).add(mod_name)
    seeds = {m for f in changed_list if (m := _path_to_module(f)) is not None}
    impacted: set[str] = set(seeds)
    queue = deque(seeds)
    while queue:
        current = queue.popleft()
        for dependent in reverse_deps.get(current, ()):
            if dependent not in impacted:
                impacted.add(dependent)
                queue.append(dependent)
    test_modules = sorted(
        mod for mod in impacted
        if mod.startswith('tests.test_') and (root / (mod.replace('.', '/') + '.py')).is_file()
    )
    if any(f in CORE_GATE_FILES for f in changed_list):
        fallback_full, reason = True, 'core_gate_changed'
    elif changed_list and not test_modules:
        fallback_full, reason = True, 'no_mapped_tests'
    else:
        fallback_full, reason = False, None
    return {
        'changed_files': changed_list,
        'impacted_modules': sorted(impacted),
        'test_modules': test_modules,
        'fallback_full': fallback_full,
        'reason': reason,
    }


def _source_limits_for_files(root: Path, rel_paths: Sequence[str]) -> list[str]:
    failures: list[str] = []
    for rel in rel_paths:
        if not rel.endswith('.py'):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            source = path.read_text(encoding='utf-8-sig')
            tree = ast.parse(source, filename=str(path))
        except (SyntaxError, OSError, UnicodeDecodeError):
            failures.append(f'ast_parse_error:{rel}')
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                size = node.end_lineno - node.lineno + 1
                if size > 100:
                    failures.append(f'{path.name}:{node.lineno} {node.name}: {size} > 100')
    return failures


def _run_unittest_modules_serial(root: Path, test_modules: Sequence[str]) -> bool:
    from synodx import REPO_ROOT
    repo_root = REPO_ROOT.resolve()
    with _isolated_test_home():
        if root.resolve() == repo_root:
            suite = unittest.defaultTestLoader.loadTestsFromNames(list(test_modules))
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if result.testsRun == 0:
                print('FAIL: zero_tests_executed')
                return False
            return result.wasSuccessful()
        env = dict(os.environ)
        env['PYTHONPATH'] = str(root)
        script = (
            'import sys, unittest; '
            'suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:]); '
            'res = unittest.TextTestRunner(verbosity=2).run(suite); '
            'print("FAIL: zero_tests_executed") if res.testsRun == 0 else None; '
            'sys.exit(0 if (res.wasSuccessful() and res.testsRun > 0) else 1)'
        )
        proc = subprocess.run(
            [sys.executable, '-B', '-c', script, *test_modules],
            cwd=root,
            env=env,
        )
        return proc.returncode == 0


def _run_unittest_modules(root: Path, test_modules: Sequence[str], *, jobs: int = 1) -> tuple[bool, int]:
    if jobs > 1 and os.name == 'nt' and len(test_modules) > 1:
        from synodx.interfaces.governance.verify_change_routing import check_module_sharding_eligibility
        from synodx.interfaces.governance.verify_shard_runner import run_sharded_unittest_modules, shard_extra_env
        fb = check_module_sharding_eligibility(root, test_modules)
        if fb is not None:
            print(f'VERIFY_SHARD_FALLBACK={fb}')
            return _run_unittest_modules_serial(root, test_modules), 1
        meta: dict = {}
        with _isolated_test_home():
            ok, _ = run_sharded_unittest_modules(
                root, test_modules, jobs=jobs, mode='modules', extra_env=shard_extra_env(), collect_meta=meta,
            )
        if meta.get('fallback_reason') == 'job_assign_unproven':
            print('VERIFY_SHARD_FALLBACK=job_assign_unproven')
            return _run_unittest_modules_serial(root, test_modules), 1
        return ok, min(jobs, len(test_modules))
    return _run_unittest_modules_serial(root, test_modules), 1


def _delegate_full_fallback(
    root: Path, reason: str, impact: dict | None = None, *, jobs: int | None = None,
    staged_only: bool = False, exec_root: Path | None = None,
) -> tuple[bool, dict]:
    from synodx import REPO_ROOT
    print(f'VERIFY_MODE=full_fallback REASON={reason}')
    repo_root = REPO_ROOT.resolve()
    if staged_only and (exec_root is None or reason in ('git_diff_failed', 'ast_parse_error', 'git_checkout_index_failed')):
        return (False, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})
    eval_root = exec_root or root
    if root.resolve() == repo_root:
        rc = verify(root=eval_root, git_root=root, jobs=jobs, staged_only=staged_only)
        return (rc == 0, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})
    if reason in ('git_diff_failed', 'ast_parse_error', 'git_checkout_index_failed'):
        return (False, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})
    rc = verify(root=eval_root, git_root=root, jobs=jobs, staged_only=staged_only)
    return (rc == 0, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})


def _finalize_gate_only_verification(
    root: Path, *, mode: str, changed_files: Sequence[str], staged_only: bool = False, exec_root: Path | None = None,
) -> tuple[bool, dict]:
    ctx = staged_snapshot_root(root, staged_only) if exec_root is None else contextlib.nullcontext((exec_root, None))
    with ctx as (eval_root, snap_err):
        if snap_err is not None or eval_root is None:
            return False, {'mode': mode, 'test_modules': [], 'changed_files': list(changed_files), 'failures': [snap_err or 'git_checkout_index_failed']}
        failures = _source_limits_for_files(eval_root, changed_files)
        failures.extend(doc_governance_checks(eval_root))
    diff_cmd = ['git', 'diff', '--cached', '--check'] if staged_only else ['git', 'diff', '--check']
    diff = subprocess.run(diff_cmd, cwd=root, capture_output=True, text=True, env=dict(os.environ))
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in failures:
        print(f'FAIL: {message}')
    print(f'VERIFY_MODE={mode}\nIMPACTED_TEST_COUNT=0\nCODE_ANCHOR_COMMIT={_git_head_commit(root)}')
    return not failures, {'mode': mode, 'test_modules': [], 'changed_files': list(changed_files), 'failures': failures}


def run_changed_verification(
    root: Path, *, base_ref: str | None = None, explicit_modules: Sequence[str] | None = None,
    include_changed: bool | None = None, jobs: int | None = None, staged_only: bool = False,
) -> tuple[bool, dict]:
    from synodx.interfaces.governance.verify_change_routing import classify_changed_domains, resolve_verify_jobs

    requested_jobs, root = resolve_verify_jobs(jobs), Path(root)
    if include_changed is None:
        include_changed = (explicit_modules is None or base_ref is not None)
    explicit_list = [m.strip() for m in (explicit_modules or ()) if m and m.strip()]
    changed_files: list[str] = []
    impact: dict = {'changed_files': [], 'impacted_modules': [], 'test_modules': [], 'fallback_full': False, 'reason': None}
    extra_domain_tests: list[str] = []
    mode_label = 'changed'
    if include_changed:
        changed_files, git_err = discover_changed_files(root, base_ref=base_ref, staged_only=staged_only)
        if git_err is not None:
            return _delegate_full_fallback(root, git_err, jobs=requested_jobs, staged_only=staged_only)
    with staged_snapshot_root(root, staged_only) as (eval_root, snap_err):
        if snap_err is not None or eval_root is None:
            return _delegate_full_fallback(root, snap_err or 'git_checkout_index_failed', jobs=requested_jobs, staged_only=staged_only)
        if include_changed:
            routing = classify_changed_domains(eval_root, changed_files, core_gate_files=CORE_GATE_FILES)
            domain, extra_domain_tests = routing['domain'], list(routing['frontend_tests'])
            if domain in ('no_changes', 'docs_only') and not explicit_list:
                return _finalize_gate_only_verification(root, mode=domain, changed_files=changed_files, staged_only=staged_only, exec_root=eval_root)
            if domain == 'frontend_only':
                if extra_domain_tests or explicit_list:
                    mode_label = 'frontend_incremental'
                else:
                    return _finalize_gate_only_verification(root, mode='frontend_gate_only', changed_files=changed_files, staged_only=staged_only, exec_root=eval_root)
            elif domain == 'core_gate':
                return _delegate_full_fallback(root, 'core_gate_changed', jobs=requested_jobs, staged_only=staged_only, exec_root=eval_root)
            elif domain in ('python', 'unknown'):
                impact = resolve_impacted_test_modules(eval_root, routing['python_files'] + routing['unknown_files'])
                reason = impact.get('reason')
                if reason in ('ast_parse_error', 'core_gate_changed') or (impact['fallback_full'] and not (explicit_list and reason == 'no_mapped_tests')):
                    return _delegate_full_fallback(root, reason, impact, jobs=requested_jobs, staged_only=staged_only, exec_root=eval_root)
        test_modules = list(dict.fromkeys([*impact['test_modules'], *extra_domain_tests, *explicit_list]))
        if not test_modules:
            return _delegate_full_fallback(root, 'no_mapped_tests', impact, jobs=requested_jobs, staged_only=staged_only, exec_root=eval_root)
        tests_ok, effective_jobs = _run_unittest_modules(eval_root, test_modules, jobs=requested_jobs)
        failures = _source_limits_for_files(eval_root, changed_files)
        failures.extend(doc_governance_checks(eval_root))
    diff_cmd = ['git', 'diff', '--cached', '--check'] if staged_only else ['git', 'diff', '--check']
    diff = subprocess.run(diff_cmd, cwd=root, capture_output=True, text=True, env=dict(os.environ))
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in failures:
        print(f'FAIL: {message}')
    print(f'VERIFY_MODE={mode_label}\nIMPACTED_TEST_COUNT={len(test_modules)}\nVERIFY_REQUESTED_JOBS={requested_jobs}\nVERIFY_JOBS={effective_jobs}\nCODE_ANCHOR_COMMIT={_git_head_commit(root)}')
    passed = tests_ok and not failures
    return passed, {'mode': mode_label, 'test_modules': test_modules, 'changed_files': changed_files, 'failures': failures, 'requested_jobs': requested_jobs, 'effective_jobs': effective_jobs}


def run_serial_discover(
    target_root: Path, repo_root: Path, collect_meta: dict | None, *, unittest_mod=None,
) -> bool:
    um = unittest if unittest_mod is None else unittest_mod
    if target_root.resolve() == repo_root:
        suite = um.defaultTestLoader.discover(
            str(target_root / 'tests'), top_level_dir=str(target_root),
        )
        if collect_meta is None:
            return um.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
        from synodx.interfaces.governance.verify_change_routing import RecordingTestResult
        result = um.TextTestRunner(verbosity=2, resultclass=RecordingTestResult).run(suite)
        collect_meta.update({
            'tests_run': result.testsRun, 'skipped': len(result.skipped),
            'failures': len(result.failures), 'errors': len(result.errors),
            'outcomes': list(result.recorded_outcomes),
        })
        return result.wasSuccessful()
    env = dict(os.environ)
    env['PYTHONPATH'] = str(target_root)
    proc = subprocess.run(
        [sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
        cwd=target_root, env=env,
    )
    return proc.returncode == 0


install_facade_bridge(__name__, (_verification_helpers,))
