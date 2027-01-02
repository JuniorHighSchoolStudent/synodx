"""Layer 6: MCP orchestration tools for self-hosting status, working-tree review, and verification."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli.dispatch_review_metadata import review_metadata_schema

__all__ = (
    'build_coop_review_working_tree_schema',
    'resolve_mcp_target_project',
    'strict_silence_stdout_and_fd1',
    'tool_self_host_status',
    'tool_review_working_tree',
    'tool_verify_changed',
)


def build_coop_review_working_tree_schema(schema_builder) -> dict:
    text, flag = {'type': 'string'}, {'type': 'boolean'}
    strings = {'type': 'array', 'items': text}
    return schema_builder(
        {
            'author_family': text, 'write_set': strings, 'task_file': text,
            'task_markdown': text, 'trellis_task': text, 'audit_roles': text,
            'audit_purpose': text, 'context_mode': text,
            'review_metadata': review_metadata_schema(),
            'review_scope': {'type': 'string', 'enum': ['major', 'milestone', 'routine']},
            'wp_id': text, 'slice_id': text, 'task_id': text, 'stage_id': text, 'refresh_stale': flag,
            'require_readonly_repo': flag,
        },
        ('author_family', 'write_set'),
    )


def resolve_mcp_target_project(
    default_root: Path,
    default_project_path,
    args: Mapping,
    *,
    error_factory=ValueError,
) -> tuple[Path, Path | None]:
    raw_root = args.get('project_root')
    raw_id = args.get('project_id')
    has_root = isinstance(raw_root, str) and bool(raw_root.strip())
    has_id = isinstance(raw_id, str) and bool(raw_id.strip())
    if raw_root is not None and not isinstance(raw_root, str):
        raise error_factory('invalid_project_root', 'project_root must be a string')
    if raw_id is not None and not isinstance(raw_id, str):
        raise error_factory('invalid_project_id', 'project_id must be a string')
    if not has_root and not has_id:
        return Path(default_root), default_project_path

    from synodx.orchestration.projects.onboarded_project_registry import (
        list_registered_projects,
        resolve_registered_project,
    )
    from synodx.runtime.paths import is_reparse_point, reject_reparse_chain

    def _assert_safe_dir(path: Path, raw_label: str) -> Path:
        try:
            reject_reparse_chain(path)
            if is_reparse_point(path) or not path.is_dir():
                raise error_factory('invalid_project_root', f'Unsafe or missing project directory: {raw_label}')
        except ValueError as err:
            raise error_factory('invalid_project_root', f'Reparse point rejected: {raw_label}') from err
        return path.resolve()

    if has_id:
        try:
            entry = resolve_registered_project(raw_id.strip(), Path(default_root))
        except ValueError as err:
            raise error_factory('unknown_registered_project', f'Unknown project_id: {raw_id.strip()}') from err
        id_root = _assert_safe_dir(Path(entry['target_root']), raw_id.strip())
        if has_root and _assert_safe_dir(Path(raw_root.strip()), raw_root.strip()) != id_root:
            raise error_factory('conflicting_project_selector', 'project_root and project_id point to different roots')
        cfg = entry.get('config_path')
        cfg_path = Path(cfg) if isinstance(cfg, str) and cfg.strip() and Path(cfg).is_file() else None
        return id_root, cfg_path

    resolved = _assert_safe_dir(Path(raw_root.strip()), raw_root.strip())
    if resolved == Path(default_root).resolve():
        return resolved, default_project_path
    for entry in list_registered_projects(primary_root=None):
        if entry.get('target_root') == str(resolved):
            cfg = entry.get('config_path')
            cfg_path = Path(cfg) if isinstance(cfg, str) and cfg.strip() and Path(cfg).is_file() else None
            return resolved, cfg_path
    return resolved, None


@contextlib.contextmanager
def strict_silence_stdout_and_fd1():
    # MCP stdio owns sys.stdout and OS fd 1; fail closed if fd redirection fails.
    with contextlib.suppress(Exception):
        sys.stdout.flush()
    saved_fd1 = None
    try:
        saved_fd1 = os.dup(1)
        os.dup2(2, 1)
    except OSError as exc:
        if saved_fd1 is not None:
            with contextlib.suppress(OSError):
                os.close(saved_fd1)
        raise RuntimeError('mcp_stdout_isolation_failed') from exc
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            yield
    finally:
        with contextlib.suppress(OSError):
            os.dup2(saved_fd1, 1)
        with contextlib.suppress(OSError):
            os.close(saved_fd1)


_silence_stdout_and_fd1 = strict_silence_stdout_and_fd1


def tool_self_host_status(project_root: Path, global_path, project_path,
                          args: Mapping) -> dict:
    from synodx.interfaces.cli.cli_self_host_status import build_live_self_host_status
    from synodx.orchestration.sessions.desktop_session_registration import resolve_project_plan_review_policy
    from synodx.policy.config.layered_config_manager import load_effective_config
    with _silence_stdout_and_fd1():
        root = Path(project_root)
        status = build_live_self_host_status(
            root, sync=bool(args.get('sync', False)),
            global_config_path=global_path, project_config_path=project_path)
        eff = load_effective_config(
            root, global_config_path=global_path, project_config_path=project_path)['effective']
        status['plan_review_policy'] = resolve_project_plan_review_policy(
            root, eff, project_config_path=project_path)
        return status


def _build_review_namespace(project_root: Path, global_path, project_path,
                            task_file: Path, args: Mapping) -> SimpleNamespace:
    write_set = args.get('write_set')
    if not isinstance(write_set, list) or not write_set or not all(
            isinstance(x, str) and x.strip() for x in write_set):
        raise ValueError('write_set_required')
    if any(x != x.strip() for x in write_set):
        raise ValueError('invalid_writeset_path')
    author_family = args.get('author_family')
    if isinstance(author_family, str) and author_family.strip():
        authors = [author_family.strip()]
    elif isinstance(author_family, list) and author_family and all(
            isinstance(x, str) and x.strip() for x in author_family):
        authors = [x.strip() for x in author_family]
    else:
        raise ValueError('author_family_required')
    return SimpleNamespace(
        project_root=Path(project_root),
        global_config_path=Path(global_path) if global_path is not None else None,
        policy=Path(project_path) if project_path is not None else None,
        task_file=task_file,
        plan_draft=False,
        inline_file=[],
        trellis_task=(args.get('trellis_task').strip()
                      if isinstance(args.get('trellis_task'), str) and args.get('trellis_task').strip()
                      else None),
        exec_roles='auto',
        expected_exec_profile=None,
        expected_exec_role=None,
        audit_roles=args.get('audit_roles'),
        author_family=authors,
        executors=None,
        quota_evidence=None,
        refresh_stale=bool(args.get('refresh_stale', False)),
        evidence_ttl_seconds=None,
        max_credit_multiplier=None,
        now_ts=None,
        output=None,
        receipt=None,
        prior_pool_usage=None,
        no_record_usage=False,
        sync_matrix=True,
        complexity='auto',
        auto_escalate=None,
        work_workspace=None,
        ephemeral_worktree=False,
        working_tree=False,
        working_tree_audit=True,
        review_metadata=args.get('review_metadata'), _review_scope_explicit='review_scope' in args,
        review_scope=(args.get('review_scope').strip()
                      if isinstance(args.get('review_scope'), str) and args.get('review_scope').strip()
                      else 'major'),
        verify_cmd=None,
        commit_work=False,
        commit_message=None,
        anchor_id=None,
        probe_budget=args.get('probe_budget'),
        probe_all_pools=False,
        audit_exec_seat=None,
        audit_seat_pool=None,
        audit_seat_model=None,
        audit_purpose=(args.get('audit_purpose').strip()
                       if isinstance(args.get('audit_purpose'), str) and args.get('audit_purpose').strip()
                       else 'diff_review'),
        _audit_purpose_explicit=bool(isinstance(args.get('audit_purpose'), str) and args.get('audit_purpose').strip()),
        context_mode=args.get('context_mode'),
        author_receipt=[],
        exclude_family=[],
        formal_seat_family=[],
        base_commit=args.get('base_commit'),
        sibling_output=[],
        require_readonly_repo=bool(args.get('require_readonly_repo', False)),
        require_sensitive_read_isolation=False,
        raw_output=None,
        advisory_bridge_raw=None,
        host_attestation_ref=None,
        host_attestation_proof=None,
        wp_audit_receipt=None,
        task_id=args.get('task_id'), stage_id=args.get('stage_id'),
        wp_id=args.get('wp_id'),
        write_set=list(write_set),
        _structured_write_set=True,
        slice_id=args.get('slice_id'),
        code_anchor=args.get('code_anchor'),
        plan_id=None,
        plan_anchor_digest=None,
        plan_approval_receipt=None,
        task_title=args.get('task_title'),
        wp_title=None,
        slice_title=None,
    )


def tool_review_working_tree(project_root: Path, global_path, project_path,
                             args: Mapping) -> dict:
    from synodx.interfaces.cli.dispatch_cmd_entrypoint import _dispatch_audit
    from synodx.interfaces.cli.dispatch_working_tree_runner import (
        run_working_tree_audit_quorum,
    )
    from synodx.policy.config.layered_config_manager import load_effective_config
    from synodx.policy.quorum.role_handshake_policy import validate_no_raw_cot_text
    from synodx.runtime.paths import is_reparse_point, reject_reparse_chain
    from synodx.telemetry.bootstrap.trellis_dispatch_context import (
        load_trellis_package_snapshot,
        resolve_trellis_package,
        verify_trellis_prompt_write_set,
    )

    root = Path(project_root).resolve()
    t_raw = args.get('trellis_task')
    w_raw = args.get('wp_id')
    if isinstance(t_raw, str) and t_raw.strip():
        eff = load_effective_config(root, global_config_path=global_path, project_config_path=project_path)['effective']
        snap = load_trellis_package_snapshot(root, eff, t_raw.strip())
        if isinstance(w_raw, str) and w_raw.strip():
            pkg = resolve_trellis_package(snap, w_raw.strip())
            verify_trellis_prompt_write_set(args.get('write_set') or (), pkg['write_set'])
        else:
            union_ws = [p for pkg in snap['packages'].values() for p in pkg['write_set']]
            verify_trellis_prompt_write_set(args.get('write_set') or (), union_ws)
    task_file_raw = args.get('task_file')
    task_markdown = args.get('task_markdown')
    if isinstance(task_file_raw, str) and task_file_raw.strip():
        candidate = Path(task_file_raw.strip())
        target = candidate if candidate.is_absolute() else (root / candidate)
        reject_reparse_chain(target)
        if is_reparse_point(target) or not target.is_file() or not target.resolve().is_relative_to(root):
            raise ValueError('invalid_review_task_file')
        ns = _build_review_namespace(root, global_path, project_path, target, args)
        with _silence_stdout_and_fd1():
            receipt, code = run_working_tree_audit_quorum(ns, _dispatch_audit)
        return {**receipt, 'exit_code': code}
    if isinstance(task_markdown, str) and task_markdown.strip():
        validate_no_raw_cot_text(task_markdown, 'task_markdown')
        with tempfile.TemporaryDirectory(prefix='synodx-mcp-review-') as tmp:
            temp_task = Path(tmp) / 'review-brief.md'
            temp_task.write_text(task_markdown, encoding='utf-8')
            ns = _build_review_namespace(root, global_path, project_path, temp_task, args)
            with _silence_stdout_and_fd1():
                receipt, code = run_working_tree_audit_quorum(ns, _dispatch_audit)
            return {**receipt, 'exit_code': code}
    raise ValueError('task_file_or_task_markdown_required')


def tool_verify_changed(project_root: Path, _global_path, _project_path,
                        args: Mapping) -> dict:
    from synodx.interfaces.governance.verification import (
        CORE_GATE_FILES, discover_changed_files, resolve_impacted_test_modules, run_changed_verification,
    )
    from synodx.interfaces.governance.verify_change_routing import classify_changed_domains
    explicit = args.get('test_modules')
    modules = (
        [str(m).strip() for m in explicit if isinstance(m, str) and m.strip()]
        if isinstance(explicit, list) else None
    )
    resolved = Path(project_root).resolve()
    base_ref = args.get('base_ref')
    # Caller modules only supplement changed-file discovery; never bypass fail-closed full fallback.
    with _silence_stdout_and_fd1():
        eff_modules = modules
        if eff_modules:
            changed_files, git_err = discover_changed_files(resolved, base_ref=base_ref)
            if git_err is not None:
                eff_modules = None
            else:
                routing = classify_changed_domains(resolved, changed_files, core_gate_files=CORE_GATE_FILES)
                dom = routing['domain']
                if dom in ('core_gate', 'unknown') or (
                    dom == 'python' and resolve_impacted_test_modules(
                        resolved, routing['python_files'] + routing['unknown_files'])['fallback_full']
                ):
                    eff_modules = None
        ok, details = run_changed_verification(
            resolved,
            base_ref=base_ref,
            explicit_modules=eff_modules,
            include_changed=True,
        )
    return {'ok': bool(ok), **details}


def build_coop_dispatch_wave_schema(schema_fn):
    """Closed JSON Schema for coop_dispatch_wave (remote callers MUST use approved verifier_id)."""
    text, flag, integer = {'type': 'string'}, {'type': 'boolean'}, {'type': 'integer'}
    strings = {'type': 'array', 'items': text}
    wp_schema = {
        'type': 'object',
        'properties': {
            'review_metadata': review_metadata_schema(),
            'wp_id': text, 'task_id': text, 'stage_id': text,
            'declared_write_set': strings,
            'task_file': text,
            'task_markdown': text,
            'verifier_id': text,
            'exec_roles': text,
            'complexity': {'type': 'string', 'enum': ['auto', 'simple', 'medium', 'complex']},
            'author_family': strings,
        },
        'required': ['wp_id', 'declared_write_set', 'verifier_id'],
        'additionalProperties': False,
    }
    return schema_fn({
        'work_packages': {'type': 'array', 'items': wp_schema, 'minItems': 1},
        'max_workers': {'type': 'integer', 'minimum': 1, 'maximum': 16},
        'dry_run': flag,
        'plan_approval_receipt': text,
        'plan_id': text,
        'plan_anchor_digest': text,
        'review_scope': {'type': 'string', 'enum': ['major', 'milestone', 'routine']},
        'slice_id': text, 'task_id': text, 'stage_id': text,
        'probe_budget': integer,
        'refresh_stale': flag,
    }, ('work_packages',))


def tool_dispatch_wave(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    """Validate, dry-run, or execute a disjoint parallel worktree wave via project-approved verifiers."""
    from synodx.interfaces.cli.dispatch_wave_manifest import (
        WAVE_DISPATCH_MANIFEST_SCHEMA,
        run_wave_manifest_dispatch,
    )

    root = Path(project_root).resolve()
    raw_wps = args.get('work_packages')
    if not isinstance(raw_wps, list) or not raw_wps:
        raise ValueError('invalid_wave_manifest')
    manifest: dict = {'schema': WAVE_DISPATCH_MANIFEST_SCHEMA, 'work_packages': list(raw_wps)}
    for key in ('max_workers', 'plan_approval_receipt', 'plan_id', 'plan_anchor_digest', 'task_id', 'stage_id'):
        if args.get(key) is not None:
            manifest[key] = args[key]
    raw_scope = args.get('review_scope')
    has_scope = isinstance(raw_scope, str) and bool(raw_scope.strip())
    ns = SimpleNamespace(
        project_root=root, global_config_path=global_path, policy=project_path,
        wave_manifest=None, wave_max_workers=args.get('max_workers'),
        wave_dry_run=bool(args.get('dry_run', False)),
        review_scope=(raw_scope.strip() if has_scope else 'major'),
        _review_scope_explicit=has_scope,
        plan_approval_receipt=args.get('plan_approval_receipt'),
        plan_id=args.get('plan_id'),
        plan_anchor_digest=args.get('plan_anchor_digest'),
        plan_ledger_path=None,
        slice_id=args.get('slice_id'),
        probe_budget=args.get('probe_budget'),
        refresh_stale=bool(args.get('refresh_stale', False)),
        receipt=None, output=None,
    )
    with _silence_stdout_and_fd1():
        receipt, code = run_wave_manifest_dispatch(
            ns, manifest_override=manifest, require_approved_verifier=True,
        )
    payload = {**receipt, 'exit_code': code}
    if code != 0 or receipt.get('ok') is False:
        payload['_mcp_is_error'] = True
    return payload
