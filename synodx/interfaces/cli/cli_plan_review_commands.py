"""`plan-review` subcommand: 方案冻结、盲审、跨审、收敛与批准门禁。"""

import json
import os
from pathlib import Path

from synodx.interfaces.cli.dispatch_review_metadata import parse_review_metadata
from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    default_plan_review_ledger_path, run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_cross_review_engine import PlanCrossReviewEngineError, check_plan_approval_gate, discover_project_config_for_plan_review, finalize_plan_review, freeze_plan_candidate, get_visible_plan_review, seal_r1_and_start_r2, start_blind_round1, submit_advisory_review, submit_r1_review, submit_r2_cross_review
from synodx.orchestration.plan_review.plan_review_scope_binding import resolve_project_bound_gate_context
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json
from synodx.storage.ledgers.store_plan_cross_review import PlanCrossReviewCorruptError, PlanCrossReviewLockError

ERROR_SCHEMA = 'plan-review-cli-error/1'

_CLI_ERRORS = (
    PlanCrossReviewPolicyError, PlanCrossReviewCorruptError,
    PlanCrossReviewLockError, PlanCrossReviewEngineError,
    ValueError, OSError, json.JSONDecodeError,
)

_LEDGER = (('--ledger',), {'type': Path, 'required': True})
_PLAN_ID = (('--plan-id',), {'required': True})
_SPEC_FILE = (('--spec',), {'type': Path, 'required': True})
_NOW = (('--now-ts',), {'type': int, 'default': None})
_OUTPUT = (('--output',), {'type': Path})


def _leaf(actions, name, *arguments) -> None:
    command = actions.add_parser(name)
    for flags, options in arguments:
        command.add_argument(*flags, **options)


def register_plan_review_subcommand(commands) -> None:
    """注册 `plan-review` 及模块授权动作；参数即契约，省略 now-ts 使用真实 UTC 秒。"""
    actions = commands.add_parser('plan-review').add_subparsers(
        dest='plan_review_action', required=True)
    _leaf(actions, 'authorize-modules', _PLAN_ID, _SPEC_FILE,
          (('--project',), {'dest': 'project_root', 'type': Path, 'required': True}), _OUTPUT)
    _leaf(actions, 'freeze', _LEDGER, _SPEC_FILE,
          (('--review-scope',), {'choices': ('major', 'milestone', 'routine'), 'default': None}),
          _NOW, _OUTPUT)
    _leaf(actions, 'start-r1', _LEDGER, _PLAN_ID, _NOW, _OUTPUT)
    _leaf(actions, 'submit-r1', _LEDGER, _PLAN_ID, _SPEC_FILE, _NOW, _OUTPUT)
    _leaf(actions, 'submit-advisory', _LEDGER, _PLAN_ID, _SPEC_FILE, _NOW, _OUTPUT)
    _leaf(actions, 'seal-r1', _LEDGER, _PLAN_ID, _NOW, _OUTPUT)
    _leaf(actions, 'submit-r2', _LEDGER, _PLAN_ID, _SPEC_FILE, _NOW, _OUTPUT)
    _leaf(actions, 'finalize', _LEDGER, _PLAN_ID,
          (('--receipt-output',), {'type': Path}),
          (('--resolutions',), {'type': Path}), _NOW, _OUTPUT)
    _leaf(actions, 'status', _LEDGER, _PLAN_ID,
          (('--actor-role',), {'default': 'viewer'}),
          (('--actor-family',), {}), (('--actor-seat',), {}), _OUTPUT)
    _leaf(actions, 'check-gate',
          (('--project', '--project-root'), {'dest': 'project_root', 'type': Path, 'default': None}),
          (('--receipt',), {'type': Path}),
          (('--ledger',), {'type': Path}),
          (('--plan-id',), {}),
          (('--expected-plan-sha256',), {}),
          (('--expected-base-commit',), {}),
          _OUTPUT)
    _leaf(actions, 'run',
          (('--project', '--project-root'), {'dest': 'project_root', 'type': Path, 'default': Path('.')}),
          (('--author-family',), {'action': 'append', 'required': True}),
          (('--review-metadata',), {'type': parse_review_metadata, 'help': 'JSON work identity and approved parent binding'}),
          (('--task-id',), {}),
          (('--stage-id',), {}),
          (('--plan-file',), {'type': Path}),
          (('--plan-markdown',), {}),
          (('--plan-id',), {}),
          (('--base-commit',), {}),
          (('--goal-digest',), {}),
          (('--acceptance-criterion',), {'dest': 'acceptance_criteria', 'action': 'append'}),
          (('--write-set',), {}),
          (('--external-priors-json',), {}),
          (('--no-require-external-priors',), {'action': 'store_true'}),
          (('--cross-review-mode',), {'choices': ('always', 'on_disagreement'), 'default': None}),
          (('--review-scope',), {'choices': ('major', 'milestone', 'routine'), 'default': 'major'}),
          (('--supersedes',), {}),
          (('--probe-budget',), {'type': int}),
          (('--resume',), {'action': 'store_true'}),
          (('--refresh-stale',), {'action': 'store_true'}),
          (('--ledger',), {'type': Path}),
          (('--receipt-output',), {'type': Path}),
          _NOW, _OUTPUT)


def _emit(value, output: Path | None) -> None:
    safe = json.loads(json.dumps(value, default=str))
    if output is not None:
        atomic_write_json(output, safe, prefix='.plan-review-cli-')
    else:
        print(json.dumps(safe, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> dict:
    payload = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(payload, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return payload


def _read_resolutions(path: Path | None):
    if path is None:
        return None
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _authorize_modules(args):
    from synodx.orchestration.plan_review.module_authorization import authorize_modules
    return authorize_modules(args.project_root, args.plan_id, _read_json(args.spec))


def _freeze(args) -> dict:
    spec = _read_json(args.spec)
    project_root = getattr(args, 'project_root', None)
    project_config_path = getattr(args, 'project_config_path', None)
    if project_root is None and project_config_path is None:
        project_root, project_config_path = discover_project_config_for_plan_review(args.ledger)
    req_scope = getattr(args, 'review_scope', None)
    if req_scope is None:
        req_scope = spec.get('review_scope')
    return freeze_plan_candidate(
        args.ledger, plan_id=spec.get('plan_id'),
        plan_sha256=spec.get('plan_sha256'), base_commit=spec.get('base_commit'),
        goal_digest=spec.get('goal_digest'),
        acceptance_criteria=spec.get('acceptance_criteria'),
        required_seats=spec.get('required_seats'),
        tainted_families=spec.get('tainted_families'),
        non_goals=spec.get('non_goals'),
        write_set=spec.get('write_set'),
        execution_roster_intent=spec.get('execution_roster_intent'),
        cross_review_mode=spec.get('cross_review_mode'),
        review_scope=req_scope,
        core_gate_files=CORE_GATE_FILES if req_scope is not None else None,
        supersedes=spec.get('supersedes'), task_id=spec.get('task_id'), now_ts=args.now_ts,
        project_root=project_root, project_config_path=project_config_path,
    )


def _start_r1(args) -> dict:
    return start_blind_round1(args.ledger, plan_id=args.plan_id, now_ts=args.now_ts)


def _submit_r1(args) -> dict:
    return submit_r1_review(
        args.ledger, plan_id=args.plan_id, submission=_read_json(args.spec),
        now_ts=args.now_ts,
    )


def _submit_advisory(args) -> dict:
    return submit_advisory_review(
        args.ledger, plan_id=args.plan_id, submission=_read_json(args.spec),
        now_ts=args.now_ts,
    )


def _seal_r1(args) -> dict:
    return seal_r1_and_start_r2(args.ledger, plan_id=args.plan_id, now_ts=args.now_ts)


def _submit_r2(args) -> dict:
    return submit_r2_cross_review(
        args.ledger, plan_id=args.plan_id, submission=_read_json(args.spec),
        now_ts=args.now_ts,
    )


def _finalize(args) -> dict:
    return finalize_plan_review(
        args.ledger, plan_id=args.plan_id, receipt_path=args.receipt_output,
        owner_resolutions=_read_resolutions(args.resolutions), now_ts=args.now_ts,
        max_review_stall_rounds=None,
    )


def _status(args) -> dict:
    return get_visible_plan_review(
        args.ledger, plan_id=args.plan_id, actor_role=args.actor_role,
        actor_family=args.actor_family, actor_seat=args.actor_seat,
    )


def _check_gate(args) -> dict:
    raw_proj = getattr(args, 'project_root', None)
    proj_root = Path(raw_proj).resolve(strict=False) if raw_proj else None
    ledger_arg = (
        str(_resolve_for_action(Path(args.ledger), action='run', proj_root=proj_root))
        if args.ledger else None
    )
    receipt_arg = (
        str(_resolve_for_action(Path(args.receipt), action='run', proj_root=proj_root))
        if args.receipt else None
    )
    resolved_root, live_eff, ctx_err = resolve_project_bound_gate_context(
        raw_proj,
        ledger_path=ledger_arg,
        receipt_path=receipt_arg,
    )
    if ctx_err is not None:
        return {
            'ok': False,
            'code': 'blocked_by_plan_review',
            'reason': ctx_err,
            'plan_id': args.plan_id,
        }
    return check_plan_approval_gate(
        receipt_path=receipt_arg, ledger_path=ledger_arg, plan_id=args.plan_id,
        expected_plan_sha256=args.expected_plan_sha256,
        expected_base_commit=args.expected_base_commit,
        effective_config=live_eff,
        project_root=resolved_root,
    )


def _parse_external_priors_arg(raw: str | None):
    if not raw:
        return None
    cand = Path(raw)
    text = cand.read_text(encoding='utf-8-sig') if cand.is_file() else raw
    return json.loads(text)


def _run_automated(args) -> dict:
    raw_ws = getattr(args, 'write_set', None)
    ws = None if raw_ws is None else raw_ws.split(',')
    if not args.resume and not args.supersedes and args.review_metadata is None and args.review_scope == "major":
        from synodx.orchestration.plan_review.review_trigger import missing_review_metadata
        return missing_review_metadata()
    priors = _parse_external_priors_arg(args.external_priors_json)
    return run_automated_plan_cross_review(
        args.project_root,
        author_family=args.author_family,
        review_metadata=getattr(args, "review_metadata", None),
        task_id=getattr(args, "task_id", None),
        plan_markdown=args.plan_markdown,
        plan_file=args.plan_file,
        plan_id=args.plan_id,
        base_commit=args.base_commit,
        goal_digest=args.goal_digest,
        acceptance_criteria=args.acceptance_criteria,
        write_set=ws,
        external_priors=priors,
        require_external_priors=not bool(args.no_require_external_priors),
        cross_review_mode=args.cross_review_mode,
        review_scope=getattr(args, 'review_scope', 'major') or 'major',
        core_gate_files=CORE_GATE_FILES,
        supersedes=args.supersedes,
        probe_budget=args.probe_budget,
        refresh_stale=bool(args.refresh_stale), resume=bool(args.resume),
        ledger_path=args.ledger,
        receipt_output=args.receipt_output,
        now_ts=args.now_ts,
    )


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(Path(path).resolve(strict=False))))


def _norm_lexical_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(Path(path))))


_PLAN_LEDGER_NAMES = ('plan-cross-review-ledger.json', 'plan-advisory-approvals-ledger.json')


def _resolve_for_action(path: Path, *, action: str, proj_root: Path | None) -> Path:
    cand = Path(path)
    if action in ('run', 'check-gate') and proj_root is not None and not cand.is_absolute():
        return Path(proj_root).resolve(strict=False) / cand
    return cand


def _project_ledger_paths(root: Path) -> tuple[Path, ...]:
    base = Path(root)
    rt = resolve_project_runtime_dir(base)
    return (
        default_plan_review_ledger_path(base),
        *(rt / name for name in _PLAN_LEDGER_NAMES),
        *(base / '.synodx' / name for name in _PLAN_LEDGER_NAMES),
    )


def _reject_output_colliding_with_ledger(args) -> str | None:
    action = getattr(args, 'plan_review_action', '')
    proj_root = getattr(args, 'project_root', None)
    out_paths: list[Path] = []
    if getattr(args, 'output', None) is not None:
        out_paths.append(Path(args.output))
    if getattr(args, 'receipt_output', None) is not None:
        out_paths.append(_resolve_for_action(args.receipt_output, action=action, proj_root=proj_root))
    if not out_paths:
        return None
    raw_output = getattr(args, 'output', None)
    raw_receipt_out = getattr(args, 'receipt_output', None)
    raw_receipt = getattr(args, 'receipt', None)
    receipt = _resolve_for_action(raw_receipt, action=action, proj_root=proj_root) if raw_receipt is not None else None
    receipt_out = _resolve_for_action(raw_receipt_out, action=action, proj_root=proj_root) if raw_receipt_out is not None else None
    if raw_output is not None:
        out_p = Path(raw_output)
        out_keys = {_norm_path_key(out_p), _norm_lexical_key(out_p)}
        rec_targets = [p for p in (receipt_out, receipt) if p is not None]
        if proj_root is not None and getattr(args, 'plan_id', None):
            rec_targets.append(resolve_project_runtime_dir(Path(proj_root)) / 'plan-reviews' / str(args.plan_id).strip() / 'plan-approval-receipt.json')
        rec_keys = {_norm_path_key(p) for p in rec_targets} | {_norm_lexical_key(p) for p in rec_targets}
        if out_keys & rec_keys:
            return f'output path collides with plan-review receipt: {raw_output}'
    ledgers: list[Path] = []
    explicit_ledger = getattr(args, 'ledger', None)
    resolved_ledger = (
        _resolve_for_action(explicit_ledger, action=action, proj_root=proj_root)
        if explicit_ledger is not None else None
    )
    if resolved_ledger is not None:
        ledgers.append(resolved_ledger)
        for name in _PLAN_LEDGER_NAMES:
            ledgers.extend((Path(resolved_ledger).parent / name, resolved_ledger.resolve(strict=False).parent / name))
    if receipt is not None:
        for name in _PLAN_LEDGER_NAMES:
            ledgers.extend((Path(receipt).parent / name, receipt.resolve(strict=False).parent / name))
    roots: list[Path] = [Path(proj_root)] if proj_root is not None else []
    for probe in (resolved_ledger, receipt, *out_paths):
        if probe is None:
            continue
        disc_root, _eff, _err = resolve_project_bound_gate_context(None, ledger_path=probe)
        if disc_root is not None:
            roots.append(disc_root)
    for owner in roots:
        ledgers.extend(_project_ledger_paths(owner))
    protected = {_norm_path_key(p) for p in ledgers} | {_norm_lexical_key(p) for p in ledgers}
    for cand in out_paths:
        resolved_cand = Path(cand).resolve(strict=False)
        is_default_layout = (
            resolved_cand.name.lower() in _PLAN_LEDGER_NAMES
            and resolved_cand.parent.name.lower() in ('.synodx', 'synodx')
        )
        if is_default_layout or _norm_path_key(cand) in protected or _norm_lexical_key(cand) in protected:
            return f'output path collides with plan-review ledger: {cand}'
    return None


def execute_plan_review_subcommand(args) -> int:
    collision = _reject_output_colliding_with_ledger(args)
    if collision is not None:
        _emit({'schema': ERROR_SCHEMA, 'ok': False,
               'code': 'output_path_collides_with_ledger', 'error': collision}, None)
        return 1
    handlers = {'freeze': _freeze, 'start-r1': _start_r1, 'submit-r1': _submit_r1,
                'submit-advisory': _submit_advisory,
                'seal-r1': _seal_r1, 'submit-r2': _submit_r2,
                'finalize': _finalize, 'status': _status, 'check-gate': _check_gate,
                'authorize-modules': _authorize_modules, 'run': _run_automated}
    try:
        result = handlers[args.plan_review_action](args)
    except _CLI_ERRORS as exc:
        _emit({'schema': ERROR_SCHEMA, 'ok': False,
               'code': getattr(exc, 'code', type(exc).__name__),
               'error': str(exc)}, getattr(args, 'output', None))
        return 1
    _emit(result, args.output)
    if args.plan_review_action in ('check-gate', 'run'):
        return 0 if result.get('ok') is True else 2
    return 0
