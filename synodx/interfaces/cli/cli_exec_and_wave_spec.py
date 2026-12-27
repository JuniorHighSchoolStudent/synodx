"""Layer 6: patch-apply-exec、ACP 环境策略与 audit-wave 规格解析。"""

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

from synodx.orchestration.dispatch.packaged_patch_executor import run_packaged_patch_executor
from synodx.runtime.execution.process_env_policy import check_env_policy_conflicts, fold_env_key, validate_blocked_env_keys, validate_env_mapping
from synodx.interfaces.cli.cli_json_and_parsers import _emit_json, _json_text, _read_json


def _patch_apply_exec_error(code, message):
    return {'ok': False, 'mode': 'work', 'error_code': code, 'error': message}


def _execute_patch_apply_exec(args):
    backend_command = list(args.backend_command)
    if backend_command and backend_command[0] == '--':
        backend_command.pop(0)
    if not backend_command:
        _emit_json(_patch_apply_exec_error(
            'backend_command_missing',
            'patch-apply-exec requires a backend command',
        ))
        return 2
    prompt = (args.prompt_file.read_text(encoding='utf-8-sig')
              if args.prompt_file is not None else sys.stdin.read())
    result = run_packaged_patch_executor(
        workspace=args.workspace,
        prompt=prompt,
        backend_argv=backend_command,
        context_files=args.context_file,
        allowed_paths=args.allow_path,
        verify_cmd=args.verify_cmd,
        commit=args.commit,
        commit_message=args.commit_message,
        max_retries=args.max_retries,
        timeout_sec=args.timeout_sec,
    )
    if result.get('mode') == 'write_probe' and result.get('ok') and not args.json:
        print('PROBE-OK')
        return 0
    if args.json:
        _emit_json(result)
    else:
        _emit_json({
            'ok': result['ok'],
            'mode': result.get('mode'),
            'commit_sha': result.get('commit_sha'),
            'touched_files': result.get('touched_files'),
        })
    return 0 if result['ok'] else 1


def _acp_env_assignments(raw_items) -> dict[str, str]:
    mapping: dict[str, str] = {}
    seen: set[str] = set()
    for item in raw_items or ():
        if not isinstance(item, str) or "\x00" in item or "=" not in item:
            raise ValueError("invalid_env_policy")
        key, value = item.split("=", 1)
        if not key or key != key.strip() or "=" in key or "\x00" in key or "\x00" in value:
            raise ValueError("invalid_env_policy")
        folded = key.casefold()
        if folded in seen:
            raise ValueError("invalid_env_policy")
        seen.add(folded)
        mapping[key] = value
    if mapping:
        validate_env_mapping(mapping, error_code="invalid_env_policy", case_insensitive=True)
    return mapping


def _acp_exec_env_policy(args):
    blocked = validate_blocked_env_keys(
        list(getattr(args, "unset_env", None) or []),
        error_code="invalid_env_policy", case_insensitive=True)
    mapping = _acp_env_assignments(getattr(args, "env", None))
    try:
        check_env_policy_conflicts(mapping or None, blocked, case_insensitive=True)
    except ValueError:
        raise ValueError("conflicting_env_policy") from None
    filt = getattr(args, "permission_log_filter", None)
    filt_text = filt.strip() if isinstance(filt, str) else ""
    rust = fold_env_key("RUST_LOG", case_insensitive=True)
    if filt_text and any(fold_env_key(key, case_insensitive=True) == rust for key in blocked):
        raise ValueError("conflicting_env_policy")
    return (mapping or None), blocked


def _emit_acp_policy_error(code: str) -> int:
    _emit_json({'schema': 'acp-exec-result/1', 'ok': False, 'retryable': False,
                'error_code': code, 'error_message': code})
    return 2


def _acp_result_exit(result) -> int:
    if result.get('ok'):
        return 0
    if result.get('error_code') == 'unsupported_env_policy':
        return 2
    return 1


_AUDIT_WAVE_TOP_KEYS = frozenset({'schema', 'project_root', 'packages'})
_AUDIT_WAVE_PKG_KEYS = frozenset({'authors', 'author_bindings', 'extra_families', 'requests'})
_AUDIT_WAVE_REQ_KEYS = frozenset({
    'project_root', 'wp_id', 'slice_id', 'code_anchor', 'base_commit',
    'policy', 'task_file', 'inline_file', 'raw_output', 'receipt',
    'wp_audit_receipt', 'audit_exec_seat', 'audit_purpose', 'context_mode',
    'write_set', 'require_readonly_repo', 'require_sensitive_read_isolation',
    'plan_id', 'plan_anchor_digest', 'plan_approval_receipt',
    'task_title', 'wp_title', 'slice_title', 'executors', 'quota_evidence',
    'prior_pool_usage', 'no_record_usage', 'sync_matrix', 'refresh_stale',
    'evidence_ttl_seconds', 'max_credit_multiplier', 'now_ts',
    'trellis_task', 'advisory_bridge_raw', 'host_attestation_ref',
    'host_attestation_proof', 'exclude_family', 'formal_seat_family',
})
_AUDIT_WAVE_REQUIRED_REQ_KEYS = (
    'wp_id', 'slice_id', 'code_anchor', 'policy', 'task_file', 'inline_file',
    'raw_output', 'receipt', 'wp_audit_receipt',
)
_AUDIT_WAVE_PATH_KEYS = frozenset({
    'policy', 'task_file', 'raw_output', 'receipt', 'wp_audit_receipt',
    'plan_approval_receipt', 'executors', 'quota_evidence', 'prior_pool_usage',
    'advisory_bridge_raw', 'host_attestation_proof',
})


def _atomic_write_new_json(path: Path, payload: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(_json_text(payload) + '\n')
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _build_audit_wave_request(role: str, raw_req: Mapping, root: Path,
                              seen_outputs: set[str]) -> SimpleNamespace:
    if not isinstance(raw_req, Mapping):
        raise ValueError(f'audit_wave_request_invalid:{role}')
    unknown = set(raw_req) - _AUDIT_WAVE_REQ_KEYS
    if unknown:
        raise ValueError(f'audit_wave_unknown_request_field:{sorted(unknown)[0]}')
    if 'project_root' in raw_req and raw_req['project_root'] is not None:
        if Path(str(raw_req['project_root'])).resolve() != root:
            raise ValueError('cross_project_wave')
    for req_key in _AUDIT_WAVE_REQUIRED_REQ_KEYS:
        val = raw_req.get(req_key)
        if val is None or (isinstance(val, str) and not val.strip()) or (
                isinstance(val, (list, tuple)) and not val):
            raise ValueError(f'audit_wave_missing_request_field:{role}:{req_key}')
    seat = raw_req.get('audit_exec_seat')
    if seat is not None and str(seat).strip() != role:
        raise ValueError(f'audit_wave_role_mismatch:{role}')
    inline_raw = raw_req['inline_file']
    inline_list = (
        [Path(str(item)) for item in inline_raw]
        if isinstance(inline_raw, (list, tuple))
        else [Path(str(inline_raw))]
    )
    for out_key in ('raw_output', 'receipt', 'wp_audit_receipt'):
        out_path = Path(str(raw_req[out_key]))
        resolved = str(out_path.resolve())
        if resolved in seen_outputs:
            raise ValueError(f'audit_wave_output_conflict:{role}:{out_key}')
        if out_path.exists():
            raise ValueError(f'audit_wave_output_exists:{role}:{out_key}')
        seen_outputs.add(resolved)
    ns_data = {
        'project_root': root, 'audit_exec_seat': role,
        'audit_seat_pool': None, 'audit_seat_model': None,
        'plan_draft': False, 'exec_roles': 'auto',
        'expected_exec_profile': None, 'expected_exec_role': None,
        'audit_roles': None, 'author_family': [],
        'no_record_usage': False, 'sync_matrix': False, 'refresh_stale': False,
        'complexity': 'auto', 'auto_escalate': None, 'work_workspace': None,
        'verify_cmd': None, 'commit_work': False, 'commit_message': None,
        'anchor_id': None, 'probe_budget': None, 'probe_all_pools': False,
        'require_readonly_repo': False, 'require_sensitive_read_isolation': False,
        'audit_purpose': 'general', 'context_mode': None, 'base_commit': None,
        'write_set': None, 'plan_id': None, 'plan_anchor_digest': None,
        'plan_approval_receipt': None, 'task_title': None, 'wp_title': None,
        'slice_title': None, 'executors': None, 'quota_evidence': None,
        'prior_pool_usage': None, 'evidence_ttl_seconds': None,
        'max_credit_multiplier': None, 'now_ts': None, 'trellis_task': None,
        'advisory_bridge_raw': None, 'host_attestation_ref': None,
        'host_attestation_proof': None, 'exclude_family': [],
        'formal_seat_family': [], 'output': None,
    }
    for key, val in raw_req.items():
        if key == 'project_root':
            continue
        if key == 'inline_file':
            ns_data['inline_file'] = inline_list
        elif key in _AUDIT_WAVE_PATH_KEYS:
            ns_data[key] = Path(str(val)) if val is not None else None
        else:
            ns_data[key] = val
    return SimpleNamespace(**ns_data)


def _parse_audit_wave_spec(args) -> tuple[Path, dict[str, dict]]:
    spec = _read_json(args.spec)
    if not isinstance(spec, Mapping):
        raise ValueError('audit_wave_spec_invalid')
    if spec.get('schema') != 'audit-wave-spec/1':
        raise ValueError('audit_wave_schema_invalid')
    unknown_top = set(spec) - _AUDIT_WAVE_TOP_KEYS
    if unknown_top:
        raise ValueError(f'audit_wave_unknown_field:{sorted(unknown_top)[0]}')
    cli_root = args.project_root.resolve() if args.project_root is not None else None
    spec_root = (
        Path(str(spec['project_root'])).resolve()
        if spec.get('project_root') is not None else None
    )
    if cli_root is not None and spec_root is not None and cli_root != spec_root:
        raise ValueError('cross_project_wave')
    root = cli_root or spec_root or Path('.').resolve()
    raw_packages = spec.get('packages')
    if not isinstance(raw_packages, Mapping) or not raw_packages:
        raise ValueError('audit_wave_packages_empty')
    seen_outputs: set[str] = set()
    if args.output is not None:
        if args.output.exists():
            raise ValueError('audit_wave_output_exists')
        seen_outputs.add(str(args.output.resolve()))
    packages: dict[str, dict] = {}
    for wp_id, pkg in raw_packages.items():
        if not isinstance(wp_id, str) or not wp_id.strip() or not isinstance(pkg, Mapping):
            raise ValueError('audit_wave_package_invalid')
        unknown_pkg = set(pkg) - _AUDIT_WAVE_PKG_KEYS
        if unknown_pkg:
            raise ValueError(f'audit_wave_unknown_package_field:{sorted(unknown_pkg)[0]}')
        raw_reqs = pkg.get('requests')
        if not isinstance(raw_reqs, Mapping) or not raw_reqs:
            raise ValueError(f'audit_wave_requests_empty:{wp_id}')
        built_reqs = {
            role: _build_audit_wave_request(role, req, root, seen_outputs)
            for role, req in raw_reqs.items()
        }
        packages[wp_id] = {
            'authors': list(pkg.get('authors') or ()),
            'author_bindings': pkg.get('author_bindings'),
            'extra_families': list(pkg.get('extra_families') or ()),
            'requests': built_reqs,
        }
    return root, packages
