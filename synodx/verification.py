"""Repository verification shared by local and continuous checks."""
import ast
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote

from .arch_layer_catalog import all_architecture_design_refs, audit_architecture_catalog_and_imports
from .code_size_and_bloat_gate import (
    audit_coordination_request_bloat, audit_deprecated_api_ui_references,
    audit_python_size_and_bloat,
)
from .collaboration_doc_governance import DocGovernanceError
from .doc_hygiene_auditor import (
    audit_doc_hygiene_and_freshness, discover_default_doc_governance_policy_path,
    validate_doc_governance_policy,
)
from .doc_truth_auditor import (
    audit_cli_doc_coverage, audit_code_doc_bindings, audit_links_anchors_and_assets,
    audit_repository_roadmap_items, load_repository_roadmap_items, strip_markdown_code,
)
from .policy.api_deprecation_registry import DEPRECATED_API_MAP

KNOWN_CLI_SUBCOMMANDS = (
    'init', 'run', 'status', 'pause', 'resume', 'serve', 'resources', 'verify',
    'discover', 'allocate', 'pool-gate', 'project-status', 'watched-exec', 'docs', 'gc',
    'config', 'onboard', 'dashboard', 'mcp', 'pair', 'relay', 'voice', 'dispatch',
    'audit-wave', 'import-sources', 'inbox', 'session', 'plan-review', 'analytics',
    'patch-apply-exec', 'acp-exec',
)

def _roadmap(root):
    return load_repository_roadmap_items(root)


def _roadmap_audit(root):
    try:
        result = audit_repository_roadmap_items(root)
        return {'ok': True, 'item_count': len(result['items']),
                'active_count': result['active_count'],
                'archived_count': result['archived_count'], 'error': None}
    except (OSError, DocGovernanceError) as err:
        return {'ok': False, 'item_count': 0, 'active_count': 0, 'archived_count': 0,
                'error': getattr(err, 'code', None) or str(err)}


def _bindings_audit(root, path):
    if path is None:
        return None
    try:
        bindings = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return audit_code_doc_bindings(root, bindings)
    except (DocGovernanceError, OSError, ValueError) as err:
        return {'aligned': False, 'checked_documents': 0,
                'violations': [{'code': getattr(err, 'code', 'invalid_code_doc_bindings')}]}


def _hygiene_audit(root, policy_path):
    if policy_path is None:
        return None, None
    try:
        raw = json.loads(Path(policy_path).read_text(encoding='utf-8-sig'))
        policy = validate_doc_governance_policy(raw)
        result = audit_doc_hygiene_and_freshness(
            root, policy, known_cli_subcommands=KNOWN_CLI_SUBCOMMANDS,
        )
        return result, policy
    except (DocGovernanceError, OSError, ValueError) as err:
        return ({'ok': False, 'checked_paths': [], 'live_metrics': {},
                 'violations': [{'code': getattr(err, 'code', 'invalid_doc_governance_policy')}]},
                None)


def _is_doc_governance_enabled(
    root: Path,
    *,
    bindings_path: Path | None = None,
    hygiene_policy_path: Path | None = None,
) -> bool:
    from . import doc_hygiene_auditor
    fn = getattr(doc_hygiene_auditor, 'is_doc_governance_plugin_enabled', None)
    if fn is not None:
        enabled = bool(fn(root, explicit_policy_path=hygiene_policy_path or bindings_path))
    else:
        enabled = discover_default_doc_governance_policy_path(root) is not None
    return enabled or (root / 'synodx').is_dir()


def run_repository_doc_audit(
    root: Path, *, bindings_path: Path | None = None,
    hygiene_policy_path: Path | None = None,
) -> dict:
    root = Path(root)
    if not _is_doc_governance_enabled(
        root, bindings_path=bindings_path, hygiene_policy_path=hygiene_policy_path,
    ):
        return {
            'aligned': True,
            'skipped_by_soft_plugin': True,
            'plugin_id': 'builtin.doc_governance',
            'architecture': {'aligned': True},
            'links_and_assets': {'ok': True},
            'cli_doc_coverage': {'ok': True},
            'roadmap_slice_table': {'ok': True},
            'code_doc_bindings': None,
            'doc_hygiene': None,
            'code_governance_gate': {'ok': True},
        }
    policy_path = (hygiene_policy_path if hygiene_policy_path is not None
                   else discover_default_doc_governance_policy_path(root))
    hygiene, policy = _hygiene_audit(root, policy_path)
    if bindings_path is None and policy and policy.get('bindings_path'):
        bindings_path = root / policy['bindings_path']
    arch = audit_architecture_catalog_and_imports(root)
    links = audit_links_anchors_and_assets(root, design_refs=all_architecture_design_refs())
    coverage = audit_cli_doc_coverage(root, KNOWN_CLI_SUBCOMMANDS, doc_rel_path='README.md')
    roadmap = _roadmap_audit(root)
    bindings = _bindings_audit(root, bindings_path)
    size_bloat = audit_python_size_and_bloat(root)
    deprecated_ui = audit_deprecated_api_ui_references(
        root, deprecated_map=DEPRECATED_API_MAP)
    coord_bloat = audit_coordination_request_bloat(root)
    code_governance_gate = {
        'ok': bool(size_bloat['ok']),
        'size_and_bloat': size_bloat,
        'deprecated_api_ui_warnings': deprecated_ui,
        'coordination_bloat_warnings': coord_bloat,
    }
    aligned = (arch['aligned'] and links['ok'] and coverage['ok'] and roadmap['ok']
               and (bindings is None or bindings['aligned'])
               and (hygiene is None or hygiene['ok'])
               and code_governance_gate['ok'])
    return {'aligned': aligned, 'architecture': arch, 'links_and_assets': links,
            'cli_doc_coverage': coverage, 'roadmap_slice_table': roadmap,
            'code_doc_bindings': bindings, 'doc_hygiene': hygiene,
            'code_governance_gate': code_governance_gate}


def _iter_verify_py_files(root: Path, directory: str) -> list[Path]:
    dir_path = root / directory
    if not dir_path.is_dir():
        return []
    skip = {'dashboard_static', '__pycache__'}
    files = [
        path for path in dir_path.rglob('*.py')
        if not any(part.startswith('.') or part in skip
                   for part in path.relative_to(dir_path).parts[:-1])
    ]
    return sorted(files, key=lambda p: p.relative_to(dir_path).as_posix())


def source_limits(root):
    failures, targets = [], []
    for directory in ('synodx', 'tests'):
        for path in _iter_verify_py_files(Path(root), directory):
            source = path.read_text(encoding='utf-8-sig')
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    size = node.end_lineno - node.lineno + 1
                    if size > 100:
                        failures.append(f'{path.name}:{node.lineno} {node.name}: {size} > 100')
    return failures, targets


def documentation(root):
    failures, count = [], 0
    for path in root.rglob('*.md'):
        if any(part.startswith('.') for part in path.relative_to(root).parts):
            continue
        text = strip_markdown_code(path.read_text(encoding='utf-8-sig'))
        for raw in re.findall(r'(?<!!)\[[^\]]+\]\(([^)]+)\)', text):
            target = raw.strip('<>').split('#', 1)[0]
            if not target or re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*:', target):
                continue
            target = unquote(target)
            count += 1
            if not (path.parent / target).resolve(strict=False).exists():
                failures.append(f'{path.relative_to(root)}: missing link {target}')
    return failures, count


def doc_governance_checks(root):
    audit = run_repository_doc_audit(root)
    if audit.get('skipped_by_soft_plugin'):
        return []
    failures = []
    architecture = audit['architecture']
    if not architecture['aligned']:
        failures.append(
            'Architecture audit failed: unmapped modules: '
            f"{architecture['unmapped_modules']}; dependency violations: "
            f"{architecture['dependency_violations']}"
        )
    links = audit['links_and_assets']
    if not links['ok']:
        failures.extend(f'Documentation reference: {item}' for item in links['failures'])
    coverage = audit['cli_doc_coverage']
    if not coverage['ok']:
        failures.append(f"Undocumented CLI subcommands: {coverage['undocumented']}")
    roadmap = audit['roadmap_slice_table']
    if not roadmap['ok']:
        failures.append(f"Roadmap slice table: {roadmap['error']}")
    bindings = audit.get('code_doc_bindings')
    if bindings is not None and not bindings['aligned']:
        failures.extend(f'Code-doc binding: {item}' for item in bindings['violations'])
    hygiene = audit.get('doc_hygiene')
    if hygiene is not None and not hygiene['ok']:
        failures.extend(f'Doc hygiene/freshness: {item}' for item in hygiene['violations'])
    gate = audit.get('code_governance_gate')
    if gate is not None and not gate['ok']:
        failures.append(f"Code governance gate: {gate['size_and_bloat']}")
    return failures


def _git_head_commit(root: Path) -> str:
    """Mechanical code anchor for a verify log: current HEAD SHA or ``unknown``."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=root, capture_output=True,
            text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return 'unknown'
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else 'unknown'


@contextlib.contextmanager
def _isolated_test_home():
    real_renderer = (Path.home() / '.agents' / 'skills' / 'archify'
                     / 'renderers' / 'workflow' / 'render-workflow.mjs')
    keys = ('HOME', 'USERPROFILE', 'SYNODX_REGISTRY_PATH',
            'ARCHIFY_WORKFLOW_RENDERER', 'TEMP', 'TMP', 'TMPDIR',
            'PYTHONUTF8', 'PYTHONIOENCODING')
    original = {key: os.environ.get(key) for key in keys}
    prev_tempdir = tempfile.tempdir
    with tempfile.TemporaryDirectory(
            prefix='synodx-verify-home-',
            ignore_cleanup_errors=True) as temp_dir:
        try:
            base = Path(temp_dir).resolve()
            home = base / 'home'
            tmp_dir = base / 'tmp'
            home.mkdir()
            tmp_dir.mkdir()
            os.environ['HOME'] = str(home)
            os.environ['USERPROFILE'] = str(home)
            os.environ['SYNODX_REGISTRY_PATH'] = str(base / 'registry.json')
            os.environ['TEMP'] = str(tmp_dir)
            os.environ['TMP'] = str(tmp_dir)
            os.environ['TMPDIR'] = str(tmp_dir)
            os.environ['PYTHONUTF8'] = '1'
            os.environ['PYTHONIOENCODING'] = 'utf-8'
            tempfile.tempdir = str(tmp_dir)
            if not os.environ.get('ARCHIFY_WORKFLOW_RENDERER') and real_renderer.is_file():
                os.environ['ARCHIFY_WORKFLOW_RENDERER'] = str(real_renderer)
            yield base
        finally:
            tempfile.tempdir = prev_tempdir
            for key, value in original.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def verify(root: Path | None = None):
    repo_root = Path(__file__).resolve().parent.parent.resolve()
    target_root = Path(root) if root is not None else repo_root
    with _isolated_test_home():
        if target_root.resolve() == repo_root:
            suite = unittest.defaultTestLoader.discover(
                str(target_root / 'tests'), top_level_dir=str(target_root),
            )
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            tests_ok = result.wasSuccessful()
        else:
            env = dict(os.environ)
            env['PYTHONPATH'] = str(target_root)
            proc = subprocess.run(
                [sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
                cwd=target_root,
                env=env,
            )
            tests_ok = proc.returncode == 0
    failures, targets = source_limits(target_root)
    failures.extend(doc_governance_checks(target_root))
    diff = subprocess.run(
        ['git', 'diff', '--check'], cwd=target_root, capture_output=True,
        text=True, env=dict(os.environ),
    )
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in targets:
        print(f'REVIEW TARGET: {message}')
    for message in failures:
        print(f'FAIL: {message}')
    passed = tests_ok and not failures
    print(f'CODE_ANCHOR_COMMIT={_git_head_commit(target_root)}')
    print(f"Verification {'passed' if passed else 'failed'}: {len(failures)} gate failures")
    return 0 if passed else 1


CORE_GATE_FILES = frozenset({
    'synodx/verification.py',
    'synodx/interfaces/verify_change_routing.py',
    'synodx/cli.py',
    'synodx/arch_layer_catalog.py',
    'synodx/__init__.py',
    'tests/__init__.py',
    'pyproject.toml',
})


def _normalize_rel_path(raw: str) -> str:
    text = raw.strip().replace('\\', '/')
    while text.startswith('./'):
        text = text[2:]
    return text


def _run_git_lines(root: Path, args: Sequence[str]) -> tuple[list[str], str | None]:
    try:
        proc = subprocess.run(
            ['git', '-c', 'core.quotePath=false', *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return [], 'git_diff_failed'
    if proc.returncode != 0:
        return [], 'git_diff_failed'
    return [line for line in proc.stdout.splitlines() if line.strip()], None


def discover_changed_files(
    root: Path, *, base_ref: str | None = None,
) -> tuple[list[str], str | None]:
    root = Path(root)
    changed: set[str] = set()
    diff_cmds: list[list[str]] = []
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


def _run_unittest_modules(root: Path, test_modules: Sequence[str]) -> bool:
    repo_root = Path(__file__).resolve().parent.parent.resolve()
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


def _delegate_full_fallback(root: Path, reason: str, impact: dict | None = None) -> tuple[bool, dict]:
    print(f'VERIFY_MODE=full_fallback REASON={reason}')
    repo_root = Path(__file__).resolve().parent.parent.resolve()
    if root.resolve() == repo_root:
        rc = verify()
        return (rc == 0, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})
    return (False, {'mode': 'full_fallback', 'reason': reason, 'impact': impact})


def _finalize_gate_only_verification(
    root: Path, *, mode: str, changed_files: Sequence[str],
) -> tuple[bool, dict]:
    failures = _source_limits_for_files(root, changed_files)
    failures.extend(doc_governance_checks(root))
    diff = subprocess.run(
        ['git', 'diff', '--check'], cwd=root, capture_output=True, text=True, env=dict(os.environ),
    )
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in failures:
        print(f'FAIL: {message}')
    print(f'VERIFY_MODE={mode}')
    print('IMPACTED_TEST_COUNT=0')
    print(f'CODE_ANCHOR_COMMIT={_git_head_commit(root)}')
    return not failures, {
        'mode': mode,
        'test_modules': [],
        'changed_files': list(changed_files),
        'failures': failures,
    }


def run_changed_verification(
    root: Path,
    *,
    base_ref: str | None = None,
    explicit_modules: Sequence[str] | None = None,
    include_changed: bool | None = None,
) -> tuple[bool, dict]:
    from .interfaces.verify_change_routing import classify_changed_domains

    root = Path(root)
    if include_changed is None:
        include_changed = (explicit_modules is None or base_ref is not None)
    explicit_list = [m.strip() for m in (explicit_modules or ()) if m and m.strip()]
    changed_files: list[str] = []
    impact: dict = {'changed_files': [], 'impacted_modules': [], 'test_modules': [], 'fallback_full': False, 'reason': None}
    extra_domain_tests: list[str] = []
    mode_label = 'changed'
    if include_changed:
        changed_files, git_err = discover_changed_files(root, base_ref=base_ref)
        if git_err is not None:
            return _delegate_full_fallback(root, git_err)
        routing = classify_changed_domains(root, changed_files, core_gate_files=CORE_GATE_FILES)
        domain = routing['domain']
        extra_domain_tests = list(routing['frontend_tests'])
        if domain in ('no_changes', 'docs_only') and not explicit_list:
            return _finalize_gate_only_verification(root, mode=domain, changed_files=changed_files)
        if domain == 'frontend_only':
            if extra_domain_tests or explicit_list:
                mode_label = 'frontend_incremental'
            else:
                return _finalize_gate_only_verification(root, mode='frontend_gate_only', changed_files=changed_files)
        elif domain == 'core_gate':
            if not explicit_list:
                return _delegate_full_fallback(root, 'core_gate_changed')
        elif domain in ('python', 'unknown'):
            ast_inputs = routing['python_files'] + routing['unknown_files']
            impact = resolve_impacted_test_modules(root, ast_inputs)
            reason = impact.get('reason')
            if reason == 'ast_parse_error':
                return _delegate_full_fallback(root, reason, impact)
            if impact['fallback_full'] and not (
                explicit_list and reason in ('core_gate_changed', 'no_mapped_tests')
            ):
                return _delegate_full_fallback(root, reason, impact)
    test_modules = list(dict.fromkeys([*impact['test_modules'], *extra_domain_tests, *explicit_list]))
    if not test_modules:
        return _delegate_full_fallback(root, 'no_mapped_tests', impact)
    tests_ok = _run_unittest_modules(root, test_modules)
    failures = _source_limits_for_files(root, changed_files)
    failures.extend(doc_governance_checks(root))
    diff = subprocess.run(
        ['git', 'diff', '--check'], cwd=root, capture_output=True, text=True, env=dict(os.environ),
    )
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in failures:
        print(f'FAIL: {message}')
    print(f'VERIFY_MODE={mode_label}')
    print(f'IMPACTED_TEST_COUNT={len(test_modules)}')
    print(f'CODE_ANCHOR_COMMIT={_git_head_commit(root)}')
    passed = tests_ok and not failures
    return passed, {
        'mode': mode_label,
        'test_modules': test_modules,
        'changed_files': changed_files,
        'failures': failures,
    }
