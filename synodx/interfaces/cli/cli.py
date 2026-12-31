"""Explicit lifecycle entry point; Store remains authoritative for state."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from synodx.interfaces.cli.cli_commands import PRODUCT_COMMANDS, execute_product_subcommand, register_product_subcommands


def parser():
    root = argparse.ArgumentParser(description='SynodX \u9694\u79bb\u534f\u4f5c\u6837\u4f8b')
    commands = root.add_subparsers(dest='command', required=True)
    for name in ('init', 'run', 'status', 'pause', 'resume', 'serve', 'resources'):
        command = commands.add_parser(name)
        command.add_argument('root', type=Path)
        if name == 'init':
            command.add_argument('--profiles', type=Path, required=True)
        elif name == 'run':
            command.add_argument('--max-steps', type=int)
        elif name == 'serve':
            command.add_argument('--port', type=int, default=8765)
        elif name == 'resources':
            command.add_argument('--offset', type=int, default=0)
            command.add_argument('--observations', nargs='?', const='current', choices=('current', 'all'))
        elif name == 'status':
            command.add_argument(
                '--view', default='current',
                choices=('current', 'history', 'recovery', 'roadmap'))
    verify_parser = commands.add_parser('verify')
    verify_parser.add_argument('--changed', action='store_true')
    verify_parser.add_argument('--staged', action='store_true')
    verify_parser.add_argument('--base', default=None)
    verify_parser.add_argument('--modules', default=None)
    verify_parser.add_argument('--full', action='store_true')
    verify_parser.add_argument('--root', type=Path, default=None)
    verify_parser.add_argument('-j', '--jobs', type=int, default=None)
    register_product_subcommands(commands)
    return root


def _validate_args(args):
    if args.command == 'run' and args.max_steps is not None and args.max_steps < 0:
        raise ValueError('--max-steps must be non-negative')
    if args.command == 'serve' and not 0 <= args.port <= 65535:
        raise ValueError('--port must be between 0 and 65535')


def _open_store(args):
    from synodx.storage.store.store import Store
    from synodx.runtime.paths import checked, canonical_absolute
    if args.command == 'status':
        canonical_absolute(args.root)
        canonical_absolute(args.root / '.runtime' / 'state.sqlite')
    else:
        checked(args.root, '.runtime/state.sqlite')
    return Store(args.root)


def _execute_store(args, store):
    if args.command == 'resources':
        if args.observations is None:
            from synodx.telemetry.resources.resource_reclaim import inventory_page
            result = inventory_page(store, args.offset)
        else:
            from synodx.telemetry.resources.resource_observation import page
            result = page(store.read(), args.offset, view=args.observations)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == 'run':
        from synodx.orchestration.pipeline.runner import Runner
        from synodx.interfaces.governance.sample import handlers
        Runner(args.root, handlers(args.root)).run(max_steps=args.max_steps)
    elif args.command == 'pause':
        store.pause()
    elif args.command == 'resume':
        state = store.read()
        if state['phase'] in ('blocked', 'reconciliation_required'):
            print(f'synodx: cannot resume from phase {state["phase"]}',
                  file=sys.stderr)
            return 1
        store.resume()
    elif args.command == 'serve':
        from synodx.interfaces.dashboard.web import serve
        serve(args.root, args.port)
    state = store.read()
    from synodx.interfaces.views.status_read import payload
    body = payload(args.root, view=getattr(args, 'view', 'current'), state=state)
    print(json.dumps(body, ensure_ascii=False, indent=2))
    return 1 if state['phase'] in ('blocked', 'reconciliation_required', 'closing') else 0


def _execute_verify(args):
    staged = bool(getattr(args, 'staged', False))
    if args.full and (args.changed or args.modules or args.base or staged):
        raise ValueError('--full cannot be combined with --changed, --staged, --modules, or --base')
    if staged and args.base:
        raise ValueError('--staged cannot be combined with --base')
    from synodx.interfaces.governance.verify_change_routing import resolve_verify_jobs
    requested_jobs = resolve_verify_jobs(args.jobs)
    if args.full or not (args.changed or args.modules or args.base or staged):
        from synodx.interfaces.governance.verification import verify
        return verify(root=args.root, jobs=requested_jobs)
    from synodx import REPO_ROOT
    from synodx.interfaces.governance.verification import run_changed_verification
    repo_root = args.root if args.root is not None else REPO_ROOT
    explicit_modules = (
        [m.strip() for m in args.modules.split(',') if m.strip()]
        if args.modules else None
    )
    passed, _ = run_changed_verification(
        repo_root,
        base_ref=args.base,
        explicit_modules=explicit_modules,
        include_changed=bool(args.changed or args.base or staged),
        jobs=requested_jobs,
        staged_only=staged,
    )
    return 0 if passed else 1


def execute(args):
    if args.command in PRODUCT_COMMANDS:
        return execute_product_subcommand(args)
    if args.command == 'verify':
        return _execute_verify(args)
    _validate_args(args)
    if args.command == 'init':
        from synodx.interfaces.governance.sample import initialize
        profiles = json.loads(args.profiles.read_text(encoding='utf-8-sig'))
        state = initialize(args.root, profiles)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    return _execute_store(args, _open_store(args))


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except (OSError, ValueError):
                pass


def main(argv=None):
    _ensure_utf8_stdio()
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        return result if isinstance(result, int) else 0
    except (ValueError, OSError, RuntimeError, KeyError, sqlite3.Error) as error:
        print(f'synodx: {error}', file=sys.stderr)
        return 2
