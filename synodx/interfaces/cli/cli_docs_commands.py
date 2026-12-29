"""Documentation governance command handlers."""
import hashlib
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

from synodx.interfaces.cli.cli_pool_gate_commands import add_pool_gate_cli_args, load_effective_selection_policy
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.collaboration_status_projector import project_collaboration_and_roadmap_status, render_markdown_status_projection
from synodx.interfaces.governance.dispatch_governance_gate import verify_dispatch_governance
from synodx.interfaces.governance.governed_doc_lifecycle import apply_doc_amendment, get_effective_audit_quorum, propose_doc_amendment
from synodx.policy.config.layered_config_manager import LayeredConfigError
from synodx.interfaces.governance.post_merge_projection_hook import PostMergeProjectionHookError, get_post_merge_hook_status, install_all_projection_hooks, install_post_commit_hook, install_post_merge_hook, run_post_merge_projection_hook, sync_live_status_projection, uninstall_all_projection_hooks, uninstall_post_commit_hook, uninstall_post_merge_hook
from synodx.interfaces.governance.slice_closeout import refresh_doc_code_bindings, run_slice_closeout
from synodx.policy.routing.user_selection_policy import SelectionPolicyError
from synodx.interfaces.governance.verification import KNOWN_CLI_SUBCOMMANDS, _roadmap, run_repository_doc_audit


_PROJECTION_INPUT_FIELDS = frozenset({
    'project_id', 'recorded_at', 'capabilities', 'roadmap_items', 'doc_refs',
    'active_pins', 'staged_successors', 'pool_states', 'watchdog_invocations',
    'open_blockers',
})


def _read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _resolve_cli_root(raw):
    """Resolve an explicit CLI root before reading inputs or writing outputs."""
    if raw is None:
        return Path.cwd().resolve()
    if isinstance(raw, str):
        if not raw.strip():
            raise DocGovernanceError('invalid_root')
        candidate = Path(raw)
    elif isinstance(raw, Path):
        candidate = raw
    else:
        raise DocGovernanceError('invalid_root')
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError):
        raise DocGovernanceError('invalid_root') from None
    if not resolved.is_dir():
        raise DocGovernanceError('invalid_root')
    return resolved


def _validate_projection_payload(payload):
    if not isinstance(payload, dict):
        raise DocGovernanceError('invalid_projection_input')
    if any(key not in _PROJECTION_INPUT_FIELDS for key in payload):
        raise DocGovernanceError('invalid_projection_input')
    return payload


def _json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


def _json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=_json_default)


def _emit(value, output=None):
    text = _json_text(value)
    if output is None:
        print(text)
    else:
        output.write_text(text + '\n', encoding='utf-8')


def _register_audit(sub):
    parser = sub.add_parser('audit')
    parser.add_argument('--root', type=Path, default=Path('.'))
    parser.add_argument('--bindings', type=Path)
    parser.add_argument('--hygiene-policy', type=Path, default=None)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--check-dispatch-request')
    parser.add_argument('--base')
    parser.add_argument('--head', default='HEAD')
    parser.add_argument('--policy', type=Path, default=None)


def _register_propose(sub):
    parser = sub.add_parser('propose')
    parser.add_argument('--root', type=Path, default=Path('.'))
    parser.add_argument('--spec', type=Path, required=True)
    parser.add_argument('--output', type=Path)


def _register_apply(sub):
    parser = sub.add_parser('apply')
    parser.add_argument('--root', default=None)
    for name in ('journal-dir', 'proposal', 'reviews', 'supervisions'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--min-review-tier-rank', type=int, default=2)
    parser.add_argument('--min-supervision-tier-rank', type=int, default=2)
    parser.add_argument('--active-pins', type=Path)
    parser.add_argument('--output', type=Path)
    add_pool_gate_cli_args(parser, include_selection_policy=True)


def _register_sync(sub):
    parser = sub.add_parser('sync-status')
    parser.add_argument('--root', default=None)
    parser.add_argument('--template', type=Path, required=False)
    parser.add_argument('--auto', action='store_true')
    parser.add_argument('--format', choices=('json', 'markdown', 'both'), default='both')
    parser.add_argument('--output-json', type=Path)
    parser.add_argument('--output-md', type=Path)


def _register_hook(sub):
    hook = sub.add_parser('hook')
    actions = hook.add_subparsers(dest='hook_action', required=True)
    for name in ('install', 'status', 'uninstall', 'run'):
        action = actions.add_parser(name)
        action.add_argument('--root', type=Path, default=Path('.'))
        action.add_argument('--output', type=Path)
        if name in ('install', 'uninstall'):
            group = action.add_mutually_exclusive_group()
            group.add_argument('--post-commit', action='store_true', dest='post_commit')
            group.add_argument('--all', action='store_true', dest='all_hooks')
        if name == 'install':
            action.add_argument('--python-executable', type=Path)
        if name == 'run':
            action.add_argument('--output-json', type=Path)
            action.add_argument('--output-md', type=Path)
            action.add_argument('--quiet', action='store_true')


def _register_closeout(sub):
    refresh = sub.add_parser('refresh-bindings')
    refresh.add_argument('--root', type=Path, default=Path('.'))
    refresh.add_argument('--bindings', type=Path, default=None)
    refresh.add_argument('--dry-run', action='store_true')
    refresh.add_argument('--output', type=Path)

    closeout = sub.add_parser('closeout')
    closeout.add_argument('--root', type=Path, default=Path('.'))
    closeout.add_argument('--slice-id', default=None)
    closeout.add_argument('--changelog-entry', default=None)
    closeout.add_argument('--changelog-section', default='Changed',
                          choices=('Added', 'Changed', 'Deprecated', 'Removed', 'Fixed', 'Security'))
    closeout.add_argument('--roadmap-note', default=None)
    closeout.add_argument('--bindings', type=Path, default=None)
    closeout.add_argument('--no-refresh-bindings', action='store_true')
    closeout.add_argument('--no-sync-projection', action='store_true')
    closeout.add_argument('--no-audit', action='store_true')
    closeout.add_argument('--commit-message', default=None)
    closeout.add_argument('--push', action='store_true')
    closeout.add_argument('--push-remote', default='origin')
    closeout.add_argument('--dry-run', action='store_true')
    closeout.add_argument('--output', type=Path)


def register_docs_subcommand(commands):
    parser = commands.add_parser('docs')
    sub = parser.add_subparsers(dest='docs_action', required=True)
    _register_audit(sub)
    _register_propose(sub)
    _register_apply(sub)
    _register_sync(sub)
    _register_hook(sub)
    _register_closeout(sub)


def _audit(args):
    result = run_repository_doc_audit(
        args.root, bindings_path=args.bindings, hygiene_policy_path=args.hygiene_policy,
    )
    request = getattr(args, 'check_dispatch_request', None)
    if request:
        if args.base is None:
            gate = {'ok': False, 'violations': [{'code': 'missing_base_commit'}]}
        else:
            gate = verify_dispatch_governance(
                args.root, base_commit=args.base, head_commit=args.head,
                request_dir=Path(request), policy_path=getattr(args, 'policy', None),
            )
        result['dispatch_governance'] = gate
        _emit(result, args.output)
        return 0 if result['aligned'] and gate['ok'] else 1
    _emit(result, args.output)
    return 0 if result['aligned'] else 1


def _propose(args):
    result = propose_doc_amendment(root=args.root, **_read_json(args.spec))
    _emit(result, args.output)
    return 0


def _apply(args):
    root = _resolve_cli_root(getattr(args, 'root', None))
    try:
        effective_policy = load_effective_selection_policy(args)
    except SelectionPolicyError as err:
        _emit({'status': 'rejected', 'code': err.code, 'message': str(err)}, args.output)
        return 1
    config_view = get_effective_audit_quorum(root)
    result = apply_doc_amendment(
        root=root, journal_dir=args.journal_dir, proposal=_read_json(args.proposal),
        review_receipts=_read_json(args.reviews),
        supervision_receipts=_read_json(args.supervisions),
        active_pins=_read_json(args.active_pins) if args.active_pins else (),
        min_review_tier_rank=args.min_review_tier_rank,
        min_supervision_tier_rank=args.min_supervision_tier_rank,
        require_explicit_tier=True,
        config_view=config_view,
        **({'pool_gate_policy': effective_policy} if effective_policy is not None
           and 'pool_gate_policy' in inspect.signature(apply_doc_amendment).parameters else {}),
    )
    _emit(result, args.output)
    return 0


def _disk_sha(root, rel):
    path = root / rel
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _sync_projection(args, root):
    config_view = get_effective_audit_quorum(root)
    template = _read_json(args.template)
    if not isinstance(template, dict):
        raise DocGovernanceError('invalid_projection_input')
    slots = template.pop('doc_slots')
    template['doc_refs'] = {
        slot: {'path': value['path'], 'owner_role': value['owner_role'],
               'sha256': _disk_sha(root, value['path'])}
        for slot, value in slots.items()
    }
    template['roadmap_items'] = _roadmap(root)
    template.setdefault('recorded_at', datetime.now(timezone.utc).isoformat())
    _validate_projection_payload(template)
    return project_collaboration_and_roadmap_status(
        **template, config_view=config_view,
        disk_sha_fn=lambda rel: _disk_sha(root, rel),
    )


def _sync(args):
    root = _resolve_cli_root(getattr(args, 'root', None))
    if args.auto:
        result = sync_live_status_projection(
            root, output_json=args.output_json, output_md=args.output_md)
        projection, markdown = result['projection'], result['markdown']
    else:
        if args.template is None:
            raise DocGovernanceError('sync_status_requires_template_or_auto')
        projection = _sync_projection(args, root)
        markdown = render_markdown_status_projection(projection)
        if args.output_json is not None:
            args.output_json.write_text(_json_text(projection) + '\n', encoding='utf-8')
        if args.output_md is not None:
            args.output_md.write_text(markdown, encoding='utf-8')
    text = _json_text(projection)
    if args.format in ('json', 'both'):
        print(text)
    if args.format in ('markdown', 'both'):
        print(markdown, end='')
    return 0


def _hook_install(args):
    executable = str(args.python_executable) if args.python_executable is not None else None
    if getattr(args, 'all_hooks', False):
        payload = install_all_projection_hooks(args.root, python_executable=executable)
    elif getattr(args, 'post_commit', False):
        payload = install_post_commit_hook(args.root, python_executable=executable)
    else:
        payload = install_post_merge_hook(args.root, python_executable=executable)
    _emit(payload, args.output)
    return 0


def _hook_status(args):
    _emit(get_post_merge_hook_status(args.root), args.output)
    return 0


def _hook_uninstall(args):
    if getattr(args, 'all_hooks', False):
        payload = uninstall_all_projection_hooks(args.root)
    elif getattr(args, 'post_commit', False):
        payload = uninstall_post_commit_hook(args.root)
    else:
        payload = uninstall_post_merge_hook(args.root)
    _emit(payload, args.output)
    return 0


def _hook_run(args):
    result = run_post_merge_projection_hook(
        args.root, output_json=args.output_json, output_md=args.output_md)
    if not args.quiet or args.output is not None:
        _emit(result, args.output)
    return 0


def _hook_dispatch(args):
    handlers = {'install': _hook_install, 'status': _hook_status,
                'uninstall': _hook_uninstall, 'run': _hook_run}
    return handlers[args.hook_action](args)


def _refresh_bindings(args):
    root = _resolve_cli_root(getattr(args, 'root', None))
    result = refresh_doc_code_bindings(
        root, bindings_path=args.bindings, dry_run=args.dry_run)
    _emit(result, args.output)
    return 0


def _closeout(args):
    root = _resolve_cli_root(getattr(args, 'root', None))
    result = run_slice_closeout(
        root, slice_id=args.slice_id,
        changelog_entry=args.changelog_entry,
        changelog_section=args.changelog_section,
        roadmap_note=args.roadmap_note,
        refresh_bindings=not args.no_refresh_bindings,
        sync_projection=not args.no_sync_projection,
        run_audit=not args.no_audit,
        commit_message=args.commit_message,
        push=args.push,
        push_remote=args.push_remote,
        bindings_path=args.bindings,
        dry_run=args.dry_run,
    )
    _emit(result, args.output)
    audit = result.get('audit')
    return 0 if audit is None or audit.get('aligned') else 1


def execute_docs_subcommand(args) -> int:
    handlers = {'audit': _audit, 'propose': _propose, 'apply': _apply,
                'sync-status': _sync, 'hook': _hook_dispatch,
                'refresh-bindings': _refresh_bindings, 'closeout': _closeout}
    try:
        return handlers[args.docs_action](args)
    except DocGovernanceError as err:
        output = getattr(args, 'output', None)
        _emit({'status': 'rejected', 'code': err.code, 'message': str(err)}, output)
        return 1
    except PostMergeProjectionHookError as err:
        output = getattr(args, 'output', None)
        _emit({'status': 'rejected', 'code': err.code, 'message': str(err)}, output)
        return 1
    except LayeredConfigError as err:
        output = getattr(args, 'output', None)
        _emit({'status': 'rejected', 'code': err.code, 'message': str(err)}, output)
        return 1
