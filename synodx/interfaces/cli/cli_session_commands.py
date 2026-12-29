"""`session` subcommand: 会话线程登记、连接、跨会话消息与受限续接/派发意图。"""

import json
from pathlib import Path

from synodx.interfaces.cli.cli_desktop_collab_helpers import (
    DESKTOP_SESSION_ACTIONS,
    execute_desktop_collab_session_action,
    register_desktop_collab_session_actions,
)
from synodx.orchestration.sessions.cross_session_messenger import CrossSessionError, link_sessions, list_visible_sessions, read_session_messages, register_session_thread, send_session_message, submit_start_session_intent
from synodx.orchestration.mobile.mobile_task_executor_render import _git_text
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.policy.lifecycle.semantic_checkpoint_policy import SemanticCheckpointPolicyError
from synodx.orchestration.sessions.session_context_snapshot import SessionContextSnapshotError, build_session_context_snapshot
from synodx.orchestration.sessions.session_intent_consumer import IntentConsumerError, consume_pending_session_intents
from synodx.orchestration.sessions.session_rotation_coordinator import SessionRotationError, plan_and_commit_session_rotation, reconcile_pending_rotations, recover_aborted_rotation
from synodx.orchestration.sessions.session_thread_handoff import MAX_SUMMARY_BYTES, SessionHandoffError, plan_session_continuation
from synodx.policy.config.skill_binding_policy import SkillBindingPolicyError
from synodx.policy.quorum.role_handshake_policy import RoleHandshakePolicyError
from synodx.storage.ledgers.store_role_handshakes import RoleHandshakeLedgerCorruptError, RoleHandshakeLedgerLockError
from synodx.storage.ledgers.store_locked_json import atomic_write_json
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, freeze_execution_anchor, list_semantic_checkpoints, read_execution_anchor, read_latest_semantic_checkpoint, record_semantic_checkpoint
from synodx.storage.ledgers.store_session_thread_ledger import SessionThreadLedgerCorruptError, SessionThreadLedgerLockError

ERROR_SCHEMA = 'session-cli-error/1'

_CLI_ERRORS = (
    SessionHandoffError, CrossSessionError, SessionThreadLedgerCorruptError,
    SessionThreadLedgerLockError, ProjectSemanticStoreError,
    SemanticCheckpointPolicyError, SessionRotationError,
    SessionContextSnapshotError, SkillBindingPolicyError,
    RoleHandshakePolicyError, RoleHandshakeLedgerCorruptError, RoleHandshakeLedgerLockError,
    ValueError, OSError, json.JSONDecodeError,
)

_LEDGER = (('--ledger',), {'type': Path, 'required': True})
_SPEC_FILE = (('--spec',), {'type': Path, 'required': True})
_SESSION = (('--session-id',), {'required': True})
_POLICY = (('--policy',), {'type': Path})
_NOW = (('--now-ts',), {'type': int, 'default': None})
_OUTPUT = (('--output',), {'type': Path})
_PROJECT = (('--project',), {'type': Path, 'required': True})
_CONTEXT_OPTIONS = (
    (('--project',), {'type': Path, 'default': None}),
    (('--expected-context-fingerprint',), {'default': None}),
)


def _leaf(actions, name, *arguments) -> None:
    command = actions.add_parser(name)
    for flags, options in arguments:
        command.add_argument(*flags, **options)


def register_session_subcommand(commands) -> None:
    """注册 `session` 及 7 个动作；参数即契约，省略 now-ts 使用真实 UTC 秒。"""
    actions = commands.add_parser('session').add_subparsers(
        dest='session_action', required=True)
    _leaf(actions, 'register', _LEDGER, _SPEC_FILE, _NOW, _OUTPUT, *_CONTEXT_OPTIONS)
    _leaf(actions, 'link', _LEDGER, (('--session-a',), {'required': True}),
          (('--session-b',), {'required': True}), _POLICY, _NOW, _OUTPUT)
    _leaf(actions, 'continue', _SPEC_FILE, _OUTPUT, *_CONTEXT_OPTIONS)
    _leaf(actions, 'list', _LEDGER, _SESSION, _POLICY, _OUTPUT)
    _leaf(actions, 'send', _LEDGER, (('--from',), {'dest': 'from_session_id', 'required': True}),
          (('--to',), {'dest': 'to_session_id', 'required': True}),
          (('--body',), {'required': True}), (('--parent-message-id',), {}),
          _NOW, _POLICY, _OUTPUT)
    _leaf(actions, 'read', _LEDGER, _SESSION, _NOW,
          (('--include-expired',), {'action': 'store_true'}),
          (('--no-mark-delivered',), {'action': 'store_true'}), _POLICY, _OUTPUT)
    _leaf(actions, 'start-intent', _LEDGER, _SPEC_FILE, _NOW, _POLICY, _OUTPUT)
    _leaf(actions, 'consume-intents', _LEDGER, _PROJECT,
          (('--json',), {'action': 'store_true'}))
    _leaf(actions, 'checkpoint', _PROJECT,
          (('--freeze-anchor',), {'type': Path}),
          (('--approval-receipt',), {'type': Path}),
          (('--record',), {'type': Path}),
          (('--anchor-id',), {}),
          (('--latest',), {'action': 'store_true'}), _OUTPUT)
    _leaf(actions, 'rotate', _LEDGER, _PROJECT,
          (('--spec',), {'type': Path}),
          (('--reconcile-pending',), {'action': 'store_true'}),
          (('--recover',), {}),
          (('--actor-role',), {'default': 'owner'}), _OUTPUT)
    register_desktop_collab_session_actions(actions)


def _emit(value, output: Path | None) -> None:
    safe = json.loads(json.dumps(value, default=str))
    if output is not None:
        atomic_write_json(output, safe, prefix='.session-cli-')
    else:
        print(json.dumps(safe, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> dict:
    payload = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(payload, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return payload


def _policy(path: Path | None) -> dict | None:
    return None if path is None else _read_json(path)


def _live_context(args, spec: dict, permission: str | None) -> dict:
    project_root = args.project or spec.get('project_root') or Path.cwd()
    snapshot = build_session_context_snapshot(
        project_root, instruction_paths=spec.get('instruction_paths'),
        skill_manifest_path=spec.get('skill_manifest_path'),
        role_permission_set=permission or 'readonly', policy_digest=spec.get('policy_digest'))
    fingerprint = snapshot['context_fingerprint']
    expected = args.expected_context_fingerprint
    if expected is not None and expected != fingerprint:
        raise SessionContextSnapshotError('expected_context_fingerprint_mismatch')
    for field in ('context_fingerprint', 'current_context_fingerprint', 'skill_bindings_digest'):
        actual = snapshot['skill_bindings_digest'] if field == 'skill_bindings_digest' else fingerprint
        if field in spec and spec[field] != actual:
            raise SessionContextSnapshotError('expected_context_fingerprint_mismatch')
    return snapshot


def _register(args) -> dict:
    spec = _read_json(args.spec)
    snapshot = _live_context(args, spec, spec.get('permission_set'))
    return register_session_thread(
        args.ledger, session_id=spec.get('session_id'),
        project_id=spec.get('project_id'), pool=spec.get('pool'),
        model=spec.get('model'), permission_set=spec.get('permission_set'),
        revision=spec.get('revision'),
        native_session_id=spec.get('native_session_id'),
        anchor_id=spec.get('anchor_id'), now_ts=args.now_ts,
        context_fingerprint=snapshot['context_fingerprint'],
        skill_bindings_digest=snapshot['skill_bindings_digest'],
    )


def _link(args) -> dict:
    return link_sessions(
        args.ledger, session_a=args.session_a, session_b=args.session_b,
        policy=_policy(args.policy), now_ts=args.now_ts,
    )


def _continue(args) -> dict:
    spec = _read_json(args.spec)
    record = spec.get('session_record')
    permission = spec.get('target_permission_set')
    if permission is None:
        permission = record.get('permission_set') if isinstance(record, dict) else None
        permission = permission or 'readonly'
    snapshot = _live_context(args, spec, permission)
    if 'allow_escalation' in spec:
        if not isinstance(spec['allow_escalation'], bool):
            raise SessionHandoffError('invalid_boolean_flag')
        if spec['allow_escalation']:
            raise SessionHandoffError('permission_escalation_denied')
    revision = spec.get('target_revision', spec.get('revision'))
    return plan_session_continuation(
        record, target_pool=spec.get('target_pool'),
        target_model=spec.get('target_model'),
        target_permission_set=permission,
        target_revision=revision, summary_text=spec.get('summary_text'),
        open_items=spec.get('open_items', ()),
        artifact_refs=spec.get('artifact_refs', ()),
        allow_native_resume=spec.get('allow_native_resume', False),
        adapter_capability=spec.get('adapter_capability'),
        current_context_fingerprint=snapshot['context_fingerprint'],
        expected_source_revision=spec.get('expected_source_revision'),
        max_summary_bytes=spec.get('max_summary_bytes', MAX_SUMMARY_BYTES),
        max_summary_chars=spec.get('max_summary_chars'),
    )


def _list(args) -> dict:
    return list_visible_sessions(
        args.ledger, requester_session_id=args.session_id, policy=_policy(args.policy))


def _send(args) -> dict:
    return send_session_message(
        args.ledger, from_session_id=args.from_session_id,
        to_session_id=args.to_session_id, body=args.body, now_ts=args.now_ts,
        parent_message_id=args.parent_message_id, policy=_policy(args.policy),
    )


def _read(args) -> dict:
    return read_session_messages(
        args.ledger, session_id=args.session_id, now_ts=args.now_ts,
        include_expired=args.include_expired,
        mark_delivered=not args.no_mark_delivered, policy=_policy(args.policy),
    )


def _start_intent(args) -> dict:
    spec = _read_json(args.spec)
    extra = {key: spec[key] for key in ('idempotency_key', 'ttl_seconds', 'max_pending_intents')
             if key in spec}
    return submit_start_session_intent(
        args.ledger, requester_session_id=spec.get('requester_session_id'),
        project_id=spec.get('project_id'), target_role=spec.get('target_role'),
        permission_set=spec.get('permission_set'),
        prompt_summary=spec.get('prompt_summary'), revision=spec.get('revision'),
        now_ts=args.now_ts, policy=_policy(args.policy), **extra,
    )


def _live_revision(root: Path) -> str | None:
    text = _git_text(Path(root), ['rev-parse', 'HEAD']).strip().lower()
    return text if len(text) == 40 and set(text) <= set('0123456789abcdef') else None


def _consume_intents(args) -> dict:
    root = Path(args.project)
    return consume_pending_session_intents(
        args.ledger,
        project_resolver=lambda _pid: {'project_root': root, 'effective_config': None},
        live_revision_fn=_live_revision)


def _checkpoint(args) -> dict:
    project = Path(args.project)
    if args.freeze_anchor is not None:
        approval = (_read_json(args.approval_receipt)
                    if args.approval_receipt is not None else None)
        return freeze_execution_anchor(
            project, _read_json(args.freeze_anchor), approval_receipt=approval)
    if args.record is not None:
        return record_semantic_checkpoint(project, _read_json(args.record))
    if args.latest:
        return {'schema': 'session-checkpoint-read/1', 'anchor_id': args.anchor_id,
                'checkpoint': read_latest_semantic_checkpoint(
                    project, anchor_id=args.anchor_id)}
    anchor = (read_execution_anchor(project, args.anchor_id)
              if args.anchor_id else None)
    return {'schema': 'session-checkpoint-list/1', 'anchor_id': args.anchor_id,
            'anchor': anchor,
            'checkpoints': list_semantic_checkpoints(
                project, anchor_id=args.anchor_id)}


def _normalized_attempt(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _rotate_spec(args) -> dict:
    spec = _read_json(args.spec)
    checkpoint_data = spec.get('checkpoint_data', spec.get('checkpoint'))
    checkpoint = checkpoint_data if isinstance(checkpoint_data, dict) else {}
    top_attempt = _normalized_attempt(spec.get('attempt_id'))
    cp_attempt = _normalized_attempt(checkpoint.get('attempt_id'))
    if top_attempt and cp_attempt and top_attempt != cp_attempt:
        raise SessionRotationError('attempt_id_mismatch')
    attempt_id = top_attempt or cp_attempt
    stop_proof = None
    if attempt_id is not None:
        stop_proof = issue_bound_stop_proof(
            args.project, attempt_id,
            expected_lease_epoch=spec.get('lease_epoch'),
            expected_worktree=spec.get('worktree_path'))
    return plan_and_commit_session_rotation(
        args.project, args.ledger,
        spec.get('old_session_id', spec.get('old_session')),
        spec.get('anchor_id'),
        checkpoint_data,
        stop_proof,
        spec.get('new_permission_set', spec.get('permission_set')),
        spec.get('expected_head'), spec.get('worktree_path'),
        lease_epoch=spec.get('lease_epoch'),
        rotation_id=spec.get('rotation_id'),
        approval_valid=spec.get('approval_valid', True),
        external_manifest_ref=spec.get('external_manifest_ref'),
        expected_attempt_id=attempt_id)


def _rotate(args) -> dict:
    if args.recover is not None:
        return recover_aborted_rotation(
            args.project, args.ledger, args.recover, actor_role=args.actor_role)
    if args.reconcile_pending:
        return {'schema': 'session-rotation-reconcile/1',
                'results': reconcile_pending_rotations(
                    args.project, args.ledger,
                    current_head=_live_revision(args.project))}
    if args.spec is not None:
        return _rotate_spec(args)
    raise SessionRotationError('rotate_action_required')


def execute_session_subcommand(args) -> int:
    handlers = {'register': _register, 'link': _link, 'continue': _continue,
                'list': _list, 'send': _send, 'read': _read,
                'start-intent': _start_intent, 'consume-intents': _consume_intents,
                'checkpoint': _checkpoint, 'rotate': _rotate}
    try:
        if args.session_action in DESKTOP_SESSION_ACTIONS:
            result = execute_desktop_collab_session_action(args)
        else:
            result = handlers[args.session_action](args)
    except IntentConsumerError as exc:
        _emit({'schema': ERROR_SCHEMA, 'status': 'error', 'code': exc.code,
               'status_code': exc.status_code, 'error': str(exc)},
              getattr(args, 'output', None))
        return 1
    except _CLI_ERRORS as exc:
        _emit({'schema': ERROR_SCHEMA, 'status': 'error',
               'code': getattr(exc, 'code', 'session_error'), 'error': str(exc)},
              getattr(args, 'output', None))
        return 2
    _emit(result, args.output)
    return 0
