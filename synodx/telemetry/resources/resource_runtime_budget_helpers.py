"""Extracted submodule ``resource_runtime_budget_helpers`` from ``resource_runtime_budget.py``."""

import datetime
import hashlib
import json
from contextvars import ContextVar
from synodx.storage.store.store import canonical_digest


_context = ContextVar('authorized_resource_budget', default=None)


_KEYS = frozenset(('schema base_config_digest base_runtime_policy_digest store_identity '
    'checkpoint_ref scope_ref allowed_actions limits event_byte_caps max_additional_events '
    'remediation_events valid_until authority_ref').split())


_ACTIONS = frozenset(('classify_batch observe_batch promote participant_adopt qualify_retirement '
    'release review archive prepare_remove apply reconcile accept hold '
    'policy_append policy_review policy_accept register_empty_dir record_resource_process '
    'release_failed work_item work_terminal history_revision').split())


_REPAIR = frozenset(('hold', 'participant_adopt', 'qualify_retirement'))


_CONTROLS = frozenset(('policy_append', 'policy_review', 'policy_accept'))


_RECOVERY_SCHEMA = 'resource-budget-control-recovery/1'


_RECOVERY_KEYS = frozenset(('schema active_policy_digest candidate_digest active_source_digest '
    'candidate_source_digest config_digest store_identity checkpoint_ref scope_ref store_revision '
    'policy_revision valid_until request_binding preserved_budget reviews supervision_ref').split())


_PRESERVED_KEYS = ('limits', 'event_byte_caps', 'allowed_actions', 'max_additional_events', 'remediation_events')


_REVIEW_SCHEMA = 'resource-budget-recovery-review/1'


_REVIEW_KEYS = frozenset(('schema role reviewer_id author_id verdict subject valid_until original_ref').split())


_SUPER_SCHEMA = 'resource-budget-recovery-supervision/1'


_SUPER_KEYS = frozenset(('schema supervisor_id verdict subject valid_until original_ref').split())


_SUBJECT_SCHEMA = 'resource-budget-recovery-subject/1'


_CONTEXT_KEYS = frozenset(('resource_id', 'action', 'payload', 'row', 'source_digest', 'policy_digest'))


def begin(store):
    return _context.set({'store': store, 'request': None})


def end(token):
    _context.reset(token)


def _document(ref):
    from synodx.telemetry.resources.resource_policy import read_ref
    return json.loads(read_ref(ref))


def _positive(value):
    return type(value) is int and 0 < value < 2 ** 63


def _due(value):
    if not isinstance(value, str):
        raise ValueError('resource runtime budget expiry invalid')
    date = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('resource runtime budget expiry timezone required')
    return date


def _checkpoint(budget):
    doc = _document(budget['checkpoint_ref'])
    keys = {'schema', 'store_identity', 'config_digest', 'revision', 'runtime_policy_digest',
            'events', 'event_count', 'event_bytes'}
    if (not isinstance(doc, dict) or set(doc) != keys or doc['schema'] != 'resource-runtime-checkpoint/1'
            or doc['store_identity'] != budget['store_identity']
            or doc['config_digest'] != budget['base_config_digest']
            or doc['runtime_policy_digest'] != budget['base_runtime_policy_digest']
            or not _positive(doc['event_count']) or not _positive(doc['event_bytes'])
            or type(doc['revision']) is not int or doc['event_count'] != doc['revision'] + 1
            or not isinstance(doc['events'], list) or len(doc['events']) != doc['event_count']):
        raise ValueError('resource runtime checkpoint identity/count invalid')
    for revision, row in enumerate(doc['events']):
        if (not isinstance(row, list) or len(row) != 3 or row[0] != revision
                or not isinstance(row[1], str) or len(row[1]) != 64 or not _positive(row[2])):
            raise ValueError('resource runtime checkpoint event invalid')
    if sum(row[2] for row in doc['events']) != doc['event_bytes']:
        raise ValueError('resource runtime checkpoint byte total invalid')
    return doc


def _active(state):
    value = state.get('data', {}).get('resource_reclaims', {})
    entry = value.get('policy_revisions', {}).get(value.get('active_policy_digest'))
    if not entry or not entry.get('ever_accepted'):
        return None
    return entry['document']['policy'].get('runtime_budget')


def _verify_anchor(conn, budget, current):
    checkpoint = _checkpoint(budget)
    store = current['store']
    info = store.db_path.parent.stat(follow_symlinks=False)
    actual = {'path': str(store.db_path.resolve()), 'device': info.st_dev, 'inode': info.st_ino}
    if actual != budget['store_identity']:
        raise ValueError('resource runtime budget wrong Store generation')
    rows = conn.execute('SELECT revision,snapshot FROM events WHERE revision<=? ORDER BY revision',
                        (checkpoint['revision'],)).fetchall()
    observed = [[row[0], hashlib.sha256(row[1].encode()).hexdigest(), len(row[1].encode())] for row in rows]
    if observed != checkpoint['events']:
        raise ValueError('resource runtime budget historical checkpoint drift')
    return checkpoint


def _defer_precise(state, request):
    """停机、已证收口和 CHANGES 关闭仍交给原判定，不提前拒死，也不一律放行。"""
    action = request.get('action')
    value = state.get('data', {}).get('resource_reclaims', {})
    if action in ('hold', 'review', 'policy_review', 'reconcile'):
        return True
    if action == 'apply':
        row = value.get('rows', {}).get(request.get('resource_id')) or {}
        return row.get('state') in ('removing', 'held') and bool(row.get('cleanup_id'))
    digest = (request.get('payload') or {}).get('candidate_digest') if action == 'policy_accept' else None
    entry = value.get('policy_revisions', {}).get(digest) if isinstance(digest, str) else None
    return bool(entry and entry.get('ever_accepted') and entry.get('state') == 'blocked')


def _in_budget(state, budget, request):
    from synodx.telemetry.resources.resource_exit_scope import in_scope
    return in_scope(state, budget, request)


def _reject_amount(store, budget):
    import sqlite3
    path = getattr(store, 'db_path', None)
    if path is None:
        raise ValueError('resource runtime budget wrong Store generation')
    conn = sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True)
    try:
        checkpoint = _verify_anchor(conn, budget, {'store': store})
        count = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
    finally:
        conn.close()
    if count + 1 - checkpoint['event_count'] > budget['max_additional_events']:
        raise ValueError('resource runtime budget amount_exhausted: additional allocation exhausted')


def _recovery_gate(state, budget, request, selected, ref, proof, subject):
    """过期窗口内的三项策略控制：证明、原件与旧锚同门，不重置限额。"""
    action, payload = request.get('action'), request.get('payload')
    actor = proof.get('actor_id') if isinstance(proof, dict) else None
    if action not in _CONTROLS or action not in budget['allowed_actions']:
        raise ValueError('resource runtime budget recovery requires an exact policy control')
    if (not isinstance(actor, str) or not actor or actor == selected.get('author_id')
            or proof.get('controller_id') != selected.get('controller_id')
            or proof.get('subject_digest') != canonical_digest(subject)):
        raise ValueError('resource runtime budget recovery proof mismatch')
    rows = state.get('data', {}).get('resource_reclaims', {})
    enhanced = {**payload, 'expired_control_recovery_ref': ref} if isinstance(payload, dict) else None
    context = {'resource_id': request.get('resource_id'), 'action': action, 'payload': enhanced,
               'row': rows.get('rows', {}).get(request.get('resource_id')),
               'source_digest': canonical_digest(selected['source_refs']),
               'policy_digest': canonical_digest(selected)}
    if (not isinstance(subject, dict) or set(subject) != _CONTEXT_KEYS or subject != context
            or not isinstance(payload, dict) or 'expired_control_recovery_ref' in payload):
        raise ValueError('resource runtime budget recovery subject mismatch')
    document = _document(ref)
    if not isinstance(document, dict) or set(document) != _RECOVERY_KEYS or document['schema'] != _RECOVERY_SCHEMA:
        raise ValueError('resource runtime budget recovery subject mismatch')
    raw = {} if action == 'policy_append' else rows.get('policy_revisions', {}).get(payload.get('candidate_digest'))
    candidate = _document(payload['document_ref']) if action == 'policy_append' else (
        raw.get('document') if isinstance(raw, dict) else None)
    if not isinstance(candidate, dict):
        raise ValueError('resource runtime budget recovery subject mismatch')
    bound = _recovery_matches(state, budget, request, document, candidate, context['source_digest'])
    roles, reviews = selected['review_roles']['pre'], document.get('reviews')
    if not isinstance(reviews, dict) or set(reviews) != set(roles) or len(set(roles)) != 2:
        raise ValueError('resource runtime budget recovery independent originals missing')
    seen, author, now = [], selected['author_id'], datetime.datetime.now(datetime.timezone.utc)
    for role in roles:
        _one_original(_document(reviews[role]), _REVIEW_KEYS, _REVIEW_SCHEMA, 'reviewer_id', role, author, actor, bound, seen, now)
    _one_original(_document(document['supervision_ref']), _SUPER_KEYS, _SUPER_SCHEMA, 'supervisor_id', None, author, actor, bound, seen, now)


def _recovery_matches(state, budget, request, document, candidate, source_digest):
    policy = candidate.get('policy') if isinstance(candidate, dict) else None
    source = policy.get('source_refs') if isinstance(policy, dict) else None
    rows = state['data']['resource_reclaims']
    binding = {'idempotency_key': request.get('idempotency_key'), 'action': request.get('action'),
               'request_digest': canonical_digest(request)}
    preserved = {key: budget[key] for key in _PRESERVED_KEYS}
    digest = canonical_digest(candidate) if request.get('action') == 'policy_append' else request['payload'].get('candidate_digest')
    expected = {
        'active_policy_digest': rows.get('active_policy_digest'), 'candidate_digest': digest,
        'active_source_digest': source_digest,
        'candidate_source_digest': canonical_digest(source) if isinstance(source, list) else None,
        'config_digest': state['config_digest'], 'store_identity': budget['store_identity'],
        'checkpoint_ref': budget['checkpoint_ref'], 'scope_ref': candidate.get('scope_ref'),
        'store_revision': state['revision'], 'policy_revision': candidate.get('revision'),
        'valid_until': document.get('valid_until'), 'request_binding': binding, 'preserved_budget': preserved}
    if not isinstance(source, list) or canonical_digest({key: document[key] for key in expected}) != canonical_digest(expected):
        raise ValueError('resource runtime budget recovery subject mismatch')
    if _due(document['valid_until']) <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('resource runtime budget recovery expired')
    successor = policy.get('runtime_budget')
    updated_refs = {key: successor.get(key) for key in ('scope_ref', 'authority_ref')} if isinstance(successor, dict) else {}
    if canonical_digest(successor) != canonical_digest(dict(budget, **updated_refs, valid_until=document['valid_until'])):
        raise ValueError('resource runtime budget recovery allocation reset')
    from synodx.telemetry.resources.resource_evolution import blocked_policies
    from synodx.telemetry.resources.resource_observation import scope_items
    control, allowed = scope_items(candidate.get('scope_ref')), scope_items(budget['scope_ref'])
    if any(key not in allowed or control[key] != allowed[key] for key in control):
        raise ValueError('resource runtime budget recovery scope exceeds budget')
    previous = rows.get('policy_revisions', {}).get(rows.get('active_policy_digest'))
    old = previous['document']['revision'] if isinstance(previous, dict) else None
    if (type(document['store_revision']) is not int or type(document['policy_revision']) is not int
            or type(old) is not int or candidate.get('revision') != old + 1):
        raise ValueError('resource runtime budget recovery revision fence')
    if blocked_policies(rows):
        raise ValueError('resource runtime budget recovery unresolved CHANGES')
    return {'schema': _SUBJECT_SCHEMA, 'candidate_source_digest': canonical_digest(source),
            'checkpoint_sha256': document['checkpoint_ref']['sha256'],
            'scope_sha256': document['scope_ref']['sha256'], 'request_binding': binding,
            **{key: document[key] for key in ('active_policy_digest', 'candidate_digest', 'active_source_digest',
               'config_digest', 'store_identity', 'store_revision', 'policy_revision', 'valid_until')}}


def _one_original(doc, keys, schema, id_key, role, author, actor, bound, seen, now):
    ident = doc.get(id_key) if isinstance(doc, dict) else None
    original = _document(doc.get('original_ref')) if isinstance(doc, dict) else None
    verdict = 'PASS' if schema == _REVIEW_SCHEMA else 'SUPPORT'
    body = {key: doc.get(key) for key in keys if key != 'original_ref'} if isinstance(doc, dict) else None
    if schema == _SUPER_SCHEMA:
        body = {'source': original.get('source'), 'stance': 'SUPPORT', 'subject': bound} if isinstance(original, dict) else None
    if (not isinstance(doc, dict) or set(doc) != keys or doc.get('schema') != schema
            or doc.get('verdict') != verdict or canonical_digest(doc.get('subject')) != canonical_digest(bound) or canonical_digest(original) != canonical_digest(body)
            or (schema == _SUPER_SCHEMA and isinstance(original, dict) and (type(original.get('source')) is not str or not original.get('source').strip()))
            or (role is not None and doc.get('role') != role)
            or (schema == _REVIEW_SCHEMA and doc.get('author_id') != author)
            or not isinstance(ident, str) or not ident or ident in seen or ident in (author, actor)
            or _due(doc.get('valid_until')) <= now):
        raise ValueError('resource runtime budget recovery independent originals missing')
    seen.append(ident)
