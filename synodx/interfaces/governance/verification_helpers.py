"""Extracted submodule ``verification_helpers`` from ``verification.py``."""

import ast
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.interfaces.governance.arch_doc_sync_auditor import audit_architecture_doc_sync
from synodx.interfaces.governance.arch_layer_catalog import (
    all_architecture_design_refs, audit_architecture_catalog_and_imports,
)
from synodx.interfaces.governance.code_size_and_bloat_gate import audit_coordination_request_bloat, audit_deprecated_api_ui_references, audit_python_size_and_bloat
from synodx.interfaces.governance.semantic_ssot_gate import audit_semantic_ssot
from synodx.interfaces.governance.trace_guard_coverage_gate import audit_trace_guard_coverage
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_hygiene_auditor import (
    audit_doc_hygiene_and_freshness, discover_default_doc_governance_policy_path, validate_doc_governance_policy,
)
from synodx.interfaces.governance.doc_truth_auditor import (
    audit_cli_doc_coverage, audit_code_doc_bindings, audit_links_anchors_and_assets,
    audit_repository_roadmap_items, load_repository_roadmap_items, strip_markdown_code,
)
from synodx.policy.lifecycle.api_deprecation_registry import DEPRECATED_API_MAP


KNOWN_CLI_SUBCOMMANDS = (
    'init', 'run', 'status', 'pause', 'resume', 'serve', 'resources', 'verify',
    'discover', 'allocate', 'pool-gate', 'project-status', 'watched-exec', 'docs', 'gc',
    'config', 'onboard', 'dashboard', 'mcp', 'pair', 'relay', 'voice', 'dispatch',
    'audit-wave', 'import-sources', 'inbox', 'session', 'plan-review', 'analytics',
    'patch-apply-exec', 'acp-exec', 'lookback',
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
    from synodx.interfaces.governance import doc_hygiene_auditor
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
            'arch_doc_sync': {'ok': True},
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
    bindings_raw = None
    if bindings_path is not None and Path(bindings_path).is_file():
        try:
            bindings_raw = json.loads(Path(bindings_path).read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            bindings_raw = None
    bindings = _bindings_audit(root, bindings_path)
    arch_doc_sync = audit_architecture_doc_sync(
        root,
        bindings_manifest=bindings_raw,
        policy_enabled=(policy is not None),
    )
    size_bloat = audit_python_size_and_bloat(root)
    semantic_ssot = audit_semantic_ssot(root)
    trace_guard = audit_trace_guard_coverage(root) if (root / 'synodx').is_dir() else {'ok': True, 'violations': []}
    deprecated_ui = audit_deprecated_api_ui_references(root, deprecated_map=DEPRECATED_API_MAP)
    coord_bloat = audit_coordination_request_bloat(root)
    from synodx.telemetry.bootstrap.lookback_plugin import run_fast_three_principles_check
    tp = run_fast_three_principles_check(root) if (root / 'synodx').is_dir() else None
    code_governance_gate = {
        'ok': bool(size_bloat['ok']) and bool(semantic_ssot['ok']) and bool(trace_guard['ok']) and (tp is None or tp['principle_audit']['overall'] != 'drift'),
        'size_and_bloat': size_bloat, 'semantic_ssot': semantic_ssot, 'trace_guard_coverage': trace_guard,
        'three_principles_audit': tp['principle_audit'] if tp is not None else None,
        'deprecated_api_ui_warnings': deprecated_ui, 'coordination_bloat_warnings': coord_bloat,
    }
    aligned = (arch['aligned'] and links['ok'] and coverage['ok'] and roadmap['ok']
               and (bindings is None or bindings['aligned'])
               and (hygiene is None or hygiene['ok'])
               and arch_doc_sync['ok']
               and code_governance_gate['ok'])
    return {'aligned': aligned, 'architecture': arch, 'links_and_assets': links,
            'cli_doc_coverage': coverage, 'roadmap_slice_table': roadmap,
            'code_doc_bindings': bindings, 'doc_hygiene': hygiene,
            'arch_doc_sync': arch_doc_sync,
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
    arch_sync = audit.get('arch_doc_sync')
    if arch_sync is not None and not arch_sync['ok']:
        failures.extend(f'Architecture doc sync: {item}' for item in arch_sync['violations'])
    gate = audit.get('code_governance_gate')
    if gate is not None and not gate['ok']:
        if not gate['size_and_bloat']['ok']:
            failures.append(f"Code governance gate: {gate['size_and_bloat']}")
        ssot = gate.get('semantic_ssot')
        if ssot is not None and not ssot['ok']:
            failures.extend(f'Semantic SSOT gate: {item}' for item in ssot['violations'])
        tg = gate.get('trace_guard_coverage')
        if tg is not None and not tg['ok']:
            failures.extend(f'Trace guard coverage gate: {item}' for item in tg['violations'])
    return failures


def _git_head_commit(root: Path) -> str:
    """Mechanical code anchor for a verify log: current HEAD SHA or ``unknown``."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=root, capture_output=True,
            text=True, timeout=runtime_timeout("GIT_INSPECT"),
        )
    except (OSError, subprocess.SubprocessError):
        return 'unknown'
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else 'unknown'


@contextlib.contextmanager
def _isolated_test_home():
    from synodx.interfaces.governance.verify_shard_runner import default_archify_renderer
    renderer = default_archify_renderer()
    keys = ('HOME', 'USERPROFILE', 'SYNODX_REGISTRY_PATH', 'SYNODX_VERIFY_JOBS',
            'ARCHIFY_WORKFLOW_RENDERER', 'TEMP', 'TMP', 'TMPDIR',
            'PYTHONUTF8', 'PYTHONIOENCODING',
            'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
            'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_PREFIX')
    original = {key: os.environ.get(key) for key in keys}
    prev_tempdir = tempfile.tempdir
    with tempfile.TemporaryDirectory(
            prefix='synodx-verify-home-', ignore_cleanup_errors=True) as temp_dir:
        try:
            base = Path(temp_dir).resolve()
            home, tmp_dir = base / 'home', base / 'tmp'
            home.mkdir()
            tmp_dir.mkdir()
            for git_k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                          'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_PREFIX'):
                os.environ.pop(git_k, None)
            os.environ.update({
                'HOME': str(home), 'USERPROFILE': str(home),
                'SYNODX_REGISTRY_PATH': str(base / 'registry.json'),
                'SYNODX_VERIFY_JOBS': '1', 'TEMP': str(tmp_dir),
                'TMP': str(tmp_dir), 'TMPDIR': str(tmp_dir),
                'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
            })
            tempfile.tempdir = str(tmp_dir)
            if renderer:
                os.environ['ARCHIFY_WORKFLOW_RENDERER'] = renderer
            yield base
        finally:
            tempfile.tempdir = prev_tempdir
            for key, value in original.items():
                os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)


@contextlib.contextmanager
def staged_snapshot_root(root: Path, staged_only: bool):
    if not staged_only:
        yield Path(root), None
        return
    with tempfile.TemporaryDirectory(prefix='synodx-staged-idx-', ignore_cleanup_errors=True) as td:
        pref = Path(td).as_posix().rstrip('/') + '/'
        proc = subprocess.run(['git', 'checkout-index', '-a', '-f', f'--prefix={pref}'], cwd=root, capture_output=True, text=True)
        yield (Path(td), None) if proc.returncode == 0 else (None, 'git_checkout_index_failed')


def verify(root: Path | None = None, *, jobs: int | None = None, collect_meta: dict | None = None, staged_only: bool = False, git_root: Path | None = None):
    from synodx import REPO_ROOT
    from synodx.interfaces.governance.verify_change_routing import (
        discover_verify_test_files, resolve_verify_jobs,
    )
    from synodx.interfaces.governance.verification import run_serial_discover
    from synodx.interfaces.governance.verify_shard_runner import (
        run_sharded_unittest_modules, shard_extra_env,
    )

    repo_root = REPO_ROOT.resolve()
    target_root = Path(root) if root is not None else repo_root
    has_env = bool(os.environ.get('SYNODX_VERIFY_JOBS'))
    requested_jobs = resolve_verify_jobs(jobs) if (jobs is not None or has_env) else 1
    extra_env, effective_jobs = shard_extra_env(), 1
    with _isolated_test_home():
        ran_sharded = False
        if requested_jobs > 1:
            files, fb = discover_verify_test_files(target_root)
            if fb is not None:
                print(f'VERIFY_SHARD_FALLBACK={fb}')
            elif len(files) > 1:
                meta: dict = {}
                tests_ok, _ = run_sharded_unittest_modules(
                    target_root, files, jobs=requested_jobs, mode='discover',
                    extra_env=extra_env, collect_meta=meta,
                )
                ext_empty = (
                    target_root.resolve() != repo_root and tests_ok
                    and meta.get('tests_run', 0) == 0 and meta.get('skipped', 0) == 0
                    and meta.get('failures', 0) == 0 and meta.get('errors', 0) == 0
                )
                if meta.get('fallback_reason') == 'job_assign_unproven':
                    print('VERIFY_SHARD_FALLBACK=job_assign_unproven')
                elif ext_empty:
                    print('VERIFY_SHARD_FALLBACK=external_empty_suite')
                else:
                    ran_sharded, effective_jobs = True, min(requested_jobs, len(files))
                    if collect_meta is not None:
                        collect_meta.update(meta)
        if not ran_sharded:
            tests_ok = run_serial_discover(target_root, repo_root, collect_meta, unittest_mod=unittest)
    failures, targets = source_limits(target_root)
    failures.extend(doc_governance_checks(target_root))
    git_base = Path(git_root) if git_root is not None else target_root
    diff_cmd = ['git', 'diff', '--cached', '--check'] if staged_only else ['git', 'diff', '--check']
    diff = subprocess.run(diff_cmd, cwd=git_base, capture_output=True, text=True, env=dict(os.environ))
    if diff.returncode:
        failures.append(diff.stdout + diff.stderr)
    for message in targets:
        print(f'REVIEW TARGET: {message}')
    for message in failures:
        print(f'FAIL: {message}')
    passed = tests_ok and not failures
    print(f'VERIFY_REQUESTED_JOBS={requested_jobs}')
    print(f'VERIFY_JOBS={effective_jobs}')
    print(f'CODE_ANCHOR_COMMIT={_git_head_commit(git_base)}')
    print(f"Verification {'passed' if passed else 'failed'}: {len(failures)} gate failures")
    return 0 if passed else 1


CORE_GATE_FILES = frozenset({
    'synodx/interfaces/governance/verification.py',
    'synodx/interfaces/governance/verification_helpers.py',
    'synodx/interfaces/governance/verify_change_routing.py',
    'synodx/interfaces/governance/verify_shard_runner.py',
    'synodx/telemetry/watchdog/headless_watchdog_helpers.py',
    'synodx/interfaces/governance/semantic_ssot_gate.py',
    'synodx/interfaces/governance/code_size_and_bloat_gate.py',
    'synodx/interfaces/governance/arch_doc_sync_auditor.py',
    'synodx/interfaces/cli/cli.py',
    'synodx/interfaces/governance/arch_layer_catalog.py',
    'synodx/__init__.py',
    'tests/__init__.py',
    'pyproject.toml',
})


def _normalize_rel_path(raw: str) -> str:
    text = raw.strip().replace('\\', '/')
    while text.startswith('./'):
        text = text[2:]
    return text
