"""`import-sources` subcommand: external source scan, idempotent import and resume plan."""

import json
import os
import tempfile
from pathlib import Path

from synodx.orchestration.projects.project_import_service import ImportIndexCorruptError, apply_external_source_import, resolve_imported_session_resume, scan_external_import_sources


def _split_sources(value):
    if not value:
        return None
    sources = tuple(part.strip() for part in value.split(',') if part.strip())
    return sources or None


def _common(command) -> None:
    command.add_argument('--home-dir', type=Path)
    command.add_argument('--output', type=Path)


def _register_scan(actions) -> None:
    command = actions.add_parser('scan')
    _common(command)
    command.add_argument('--sources')
    command.add_argument('--recent-days', type=int, default=30)


def _register_apply(actions) -> None:
    command = actions.add_parser('apply')
    _common(command)
    command.add_argument('--sources')
    command.add_argument('--recent-days', type=int, default=30)
    command.add_argument('--include-all', action='store_true')
    command.add_argument('--no-onboard', action='store_true')
    command.add_argument('--index-path', type=Path)
    command.add_argument('--registry-path', type=Path)


def _register_resume(actions) -> None:
    command = actions.add_parser('resume-plan')
    _common(command)
    command.add_argument('--session-id', required=True)
    command.add_argument('--source-id')
    command.add_argument('--index-path', type=Path)


def register_import_subcommand(commands) -> None:
    parser = commands.add_parser('import-sources')
    actions = parser.add_subparsers(dest='import_action', required=True)
    for register in (_register_scan, _register_apply, _register_resume):
        register(actions)


def _atomic_write(output: Path, text: str) -> None:
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix='.import-cli-', dir=str(target.parent))
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        os.unlink(tmp_name)
        raise


def _emit(value, output: Path | None) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    if output is not None:
        _atomic_write(output, text + '\n')
    else:
        print(text)


def _scan(args) -> dict:
    return scan_external_import_sources(
        home_dir=args.home_dir, sources=_split_sources(args.sources),
        recent_days=args.recent_days,
    )


def _apply(args) -> dict:
    return apply_external_source_import(
        home_dir=args.home_dir, sources=_split_sources(args.sources),
        recent_days=args.recent_days, include_all=args.include_all,
        onboard_projects=not args.no_onboard, onboard_mode='observe',
        registry_path=args.registry_path, index_path=args.index_path,
    )


def _resume(args) -> dict:
    return resolve_imported_session_resume(
        args.session_id, source_id=args.source_id,
        index_path=args.index_path, home_dir=args.home_dir,
    )


def execute_import_subcommand(args) -> int:
    handlers = {'scan': _scan, 'apply': _apply, 'resume-plan': _resume}
    try:
        result = handlers[args.import_action](args)
    except ImportIndexCorruptError as exc:
        _emit({'schema': 'import-cli-error/1', 'status': 'index_corrupt',
               'code': exc.code, 'error': str(exc)}, args.output)
        return 2
    _emit(result, args.output)
    if args.import_action == 'resume-plan' and result.get('status') != 'ready':
        return 1
    return 0
