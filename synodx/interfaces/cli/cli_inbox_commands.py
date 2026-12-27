"""`inbox` subcommand: needs-me inbox, fan-out proposal and controlled submit."""

import json
from pathlib import Path

from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError, build_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_service import FanoutLedgerCorruptError, query_project_inbox, submit_fanout_to_scheduler_queue
from synodx.storage.ledgers.store_locked_json import atomic_write_json

ERROR_SCHEMA = 'inbox-cli-error/1'

_CLI_ERRORS = (
    FanoutCoordinatorError, FanoutLedgerCorruptError, TaskTurnError,
    ValueError, OSError, json.JSONDecodeError,
)


def _register_show(actions) -> None:
    command = actions.add_parser('show')
    command.add_argument('--project', action='append', type=Path, required=True)
    command.add_argument('--limit-per-project', type=int, default=50)
    command.add_argument('--state-dir', type=Path)
    command.add_argument('--output', type=Path)


def _register_propose(actions) -> None:
    command = actions.add_parser('fanout-propose')
    command.add_argument('--spec', type=Path, required=True)
    command.add_argument('--selection-policy', type=Path)
    command.add_argument('--output', type=Path)


def _register_submit(actions) -> None:
    command = actions.add_parser('fanout-submit')
    command.add_argument('--proposal', type=Path, required=True)
    command.add_argument('--ledger', type=Path, required=True)
    command.add_argument('--selection-policy', type=Path)
    command.add_argument('--state-dir', type=Path)
    command.add_argument('--output', type=Path)


def register_inbox_subcommand(commands) -> None:
    parser = commands.add_parser('inbox')
    actions = parser.add_subparsers(dest='inbox_action', required=True)
    for register in (_register_show, _register_propose, _register_submit):
        register(actions)


def _emit(value, output: Path | None) -> None:
    safe = json.loads(json.dumps(value, default=str))
    if output is not None:
        atomic_write_json(output, safe, prefix='.inbox-cli-')
    else:
        print(json.dumps(safe, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> dict:
    payload = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(payload, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return payload


def _policy(path: Path | None) -> dict | None:
    return None if path is None else _read_json(path)


def _show(args) -> dict:
    return query_project_inbox(
        [Path(project) for project in args.project], state_dir=args.state_dir,
        limit_per_project=args.limit_per_project,
    )


def _propose(args) -> dict:
    spec = _read_json(args.spec)
    return build_fanout_proposal(
        fanout_id=spec.get('fanout_id'), revision=spec.get('revision'),
        summary_owner=spec.get('summary_owner'), items=spec.get('items'),
        policy=_policy(args.selection_policy),
    )


def _submit(args) -> dict:
    return submit_fanout_to_scheduler_queue(
        _read_json(args.proposal), ledger_path=args.ledger,
        policy=_policy(args.selection_policy), state_dir=args.state_dir,
    )


def execute_inbox_subcommand(args) -> int:
    handlers = {'show': _show, 'fanout-propose': _propose, 'fanout-submit': _submit}
    try:
        result = handlers[args.inbox_action](args)
    except _CLI_ERRORS as exc:
        _emit({'schema': ERROR_SCHEMA, 'status': 'error',
               'code': getattr(exc, 'code', 'inbox_error'), 'error': str(exc)},
              getattr(args, 'output', None))
        return 2
    _emit(result, args.output)
    return 0
