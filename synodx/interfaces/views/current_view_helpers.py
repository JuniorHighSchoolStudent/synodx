"""Extracted submodule ``current_view_helpers`` from ``current_view.py``."""

from synodx.orchestration.dispatch.dispatch_block import blocker_count, writer_verdict
from synodx.interfaces.views.publication import FILE_NAMES
from synodx.orchestration.dispatch.work_fact import (
    EXIT_DISPOSITIONS,
    MAX_PROMPT_TEXT,
    projection_sha256,
)


ADVISORY_KEYS = frozenset(('heartbeat', 'suggestion'))


def _layer(facts):
    current = []
    advisory = []
    for fact in facts:
        exited = fact.get('disposition') in EXIT_DISPOSITIONS
        if fact.get('semantic_key') in ADVISORY_KEYS or exited:
            advisory.append(fact)
        else:
            current.append(fact)
    return current, advisory


def _public_item(fact):
    item = {
        'work_ref': fact['work_ref'],
        'semantic_key': fact['semantic_key'],
        'disposition': fact['disposition'],
        'owner': fact.get('owner', 'unknown'),
        'finding_id': fact.get('finding_id'),
        'closed': fact.get('closed'),
        'parent_work_ref': fact.get('parent_work_ref'),
        'constraint_id': fact.get('constraint_id'),
        'constraint_applicable': fact.get('constraint_applicable'),
        'next_action': fact.get('next_action'),
        'next_due_at': fact.get('next_due_at'),
        'recheck_condition': fact.get('recheck_condition'),
        'observed_at': fact.get('observed_at'),
        'freshness': fact.get('freshness') or 'unknown',
        'evidence_refs': list(fact.get('evidence_refs') or []),
        'obligations_accepted': list(fact.get('obligations_accepted') or []),
    }
    if fact.get('ticket_id'):
        item['ticket_id'] = fact['ticket_id']
        item['ticket_status'] = fact.get('ticket_status')
    if fact.get('descriptor') is not None:
        item['descriptor'] = fact['descriptor']
    return item


def _valid_ticket_ids(items):
    return list(dict.fromkeys(item['ticket_id'] for item in items
                             if item.get('ticket_id')
                             and item.get('ticket_status') == 'valid'
                             and item.get('freshness') not in ('stale', 'unknown',
                                                               'reconciliation_required')))


def successor_prompt(state, items, history_count, invalid_count, repeats):
    config = state.get('config') or {}
    project_id = config.get('project_id')
    findings = [
        item['finding_id'] for item in items
        if item.get('finding_id') and item.get('closed') is not True
    ]
    constraints = [
        item['constraint_id'] for item in items if item.get('constraint_id')]
    return {
        'schema': 'synodx-successor-prompt/1',
        'revision': state['revision'],
        'config_digest': state['config_digest'],
        'project_id': project_id if isinstance(project_id, str) else 'unknown',
        'work_refs': list(dict.fromkeys(item['work_ref'] for item in items)),
        'open_finding_ids': findings,
        'constraint_ids': constraints,
        'valid_ticket_ids': _valid_ticket_ids(items),
        'history_count': history_count,
        'invalid_ticket_count': invalid_count,
        'collapsed_repeats': repeats,
    }


def bounded_error(error):
    if error is None:
        return None
    if isinstance(error, str) and len(error) <= MAX_PROMPT_TEXT and '\n' not in error:
        return error
    if not isinstance(error, str):
        return {'status': 'omitted', 'length': None, 'sha256': None}
    return {
        'status': 'omitted',
        'length': len(error),
        'sha256': projection_sha256(error),
    }


def build_current(state, items, prompt, blocks, close_blocked):
    return {
        'schema': 'synodx-current-view/1',
        'revision': state['revision'],
        'phase': state['phase'],
        'paused': state['paused'],
        'config': state.get('config') or {},
        'config_digest': state['config_digest'],
        'current_step': state.get('current_step'),
        'error': bounded_error(state.get('error')),
        'publication': 'ok',
        'writer_verdict': writer_verdict(state),
        'dispatch_blocks': blocks,
        'current_blocker_count': blocker_count(items, blocks),
        'current_items': items,
        'open_findings': prompt['open_finding_ids'],
        'active_constraints': prompt['constraint_ids'],
        'valid_ticket_ids': prompt['valid_ticket_ids'],
        'successor_prompt': prompt,
        'close_blocked': close_blocked,
        'history_ref': FILE_NAMES['history'],
        'recovery_ref': FILE_NAMES['recovery'],
        'next_actions': [
            {
                'work_ref': item['work_ref'],
                'owner': item['owner'],
                'next_action': item.get('next_action'),
                'next_due_at': item.get('next_due_at'),
                'recheck_condition': item.get('recheck_condition'),
            }
            for item in items
        ],
    }


def _unknown_text(value):
    if not isinstance(value, str) or not value or len(value) > MAX_PROMPT_TEXT:
        return 'unknown'
    return value


def build_recovery(state, current):
    prompt = current['successor_prompt']
    recovery = {
        'schema': 'synodx-recovery-view/1',
        'revision': state['revision'],
        'config_digest': state['config_digest'],
        'publication': 'ok',
        'resume_authority': 'projection_only',
        'reconcile_implemented': False,
        'native_session_resume': 'unsupported',
        'continuation': 'new_session_continuation',
        'phase': state['phase'],
        'error': bounded_error(state.get('error')),
        'paused': state['paused'],
        'writer_verdict': current['writer_verdict'],
        'head': _unknown_text(state.get('head')),
        'input_digest': _unknown_text(state.get('input_digest')),
        'current_work_refs': list(prompt['work_refs']),
        'open_finding_ids': list(prompt['open_finding_ids']),
        'applicable_constraint_ids': list(prompt['constraint_ids']),
        'valid_ticket_ids': list(prompt['valid_ticket_ids']),
        'next_actions': list(current['next_actions']),
        'dispatch_blocks': list(current['dispatch_blocks']),
        'invalid_ticket_count': prompt['invalid_ticket_count'],
        'history_count': prompt['history_count'],
    }
    if (state.get('config') or {}).get('runtime_policy') is not None:
        recovery['resume_authority'] = 'runner_preflight_required'
        recovery['continuation'] = 'committed_stage_continuation'
    return recovery


def status_text(current):
    error = current.get('error')
    if error is None:
        error_line = 'error: None'
    elif isinstance(error, dict):
        error_line = 'error: omitted'
    else:
        error_line = f'error: {error}'
    lines = [
        f'revision: {current["revision"]}',
        f'phase: {current["phase"]}',
        f'paused: {current["paused"]}',
        f'current_step: {current["current_step"]}',
        error_line,
        f'publication: {current["publication"]}',
        f'current_blocker_count: {current["current_blocker_count"]}',
        f'writer_verdict: {current["writer_verdict"]}',
        f'history_ref: {current["history_ref"]}',
        f'recovery_ref: {current["recovery_ref"]}',
    ]
    for item in current['current_items']:
        lines.append(f'current {item["work_ref"]}: {item["disposition"]}')
    for block in current['dispatch_blocks']:
        lines.append(f'block: {block}')
    return '\n'.join(lines) + '\n'
