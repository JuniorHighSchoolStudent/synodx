"""branch-only 退出生命周期：观察提升、终态资格、归档准备、单事务 CAS 回收与接收。

只消费 A 侧 branch_native/branch_archive 与 B3 侧 resource_review 的准确公共接口；
不建 worktree 路径/结算/续期票，不写 fake Native receipt，不把分支借作 Stage 派发。
"""

import hashlib
from synodx.telemetry.resources.resource_policy import for_item, read_ref, released, renewal_window
from synodx.storage.store.store import canonical_digest

from synodx.telemetry.resources.resource_branch_helpers import (
    _branch_subject,
    _first_qualification,
    _read_document,
    _same_document,
    _verify_consumer_scope,
    promote,
)

from synodx.telemetry.resources import (
    resource_branch_helpers as _resource_branch_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def qualify(state, p, row, proof, evidence_ref):
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources.resource_reclaim import _idle
    if row.get('kind') != 'branch' or row.get('state') != 'held':
        raise ValueError('resource branch retirement requires exact held branch scope')
    if not released(row, proof):
        raise ValueError('resource branch retirement requires released participants')
    _first_qualification(row)
    _idle(state)
    branch_native.branch_ready(p, row)
    basis = _read_document(evidence_ref)
    if (not isinstance(basis, dict) or set(basis) !=
            {'schema', 'resource_id', 'object_digest', 'work_ref', 'terminal_ref', 'consumer_scope_ref'}
            or basis['schema'] != 'resource-branch-retirement-basis/1'
            or any(basis[key] != row[key] for key in ('resource_id', 'object_digest', 'work_ref'))):
        raise ValueError('resource branch retirement exact basis invalid')
    terminal = _read_document(basis['terminal_ref'])
    subject = _branch_subject(row)
    if (not isinstance(terminal, dict) or set(terminal) !=
            {'schema', 'subject', 'disposition', 'successor_ref', 'authority_ref', 'consumer_scope_ref'}
            or terminal['schema'] != 'resource-branch-terminal/1'
            or not _same_document(terminal.get('subject'), subject)
            or terminal['disposition'] not in ('retired', 'superseded')
            or terminal['consumer_scope_ref'] != basis['consumer_scope_ref']):
        raise ValueError('resource branch terminal subject/disposition invalid')
    if terminal['disposition'] == 'retired':
        if terminal['successor_ref'] is not None:
            raise ValueError('resource retired branch terminal has unexpected successor')
    elif not read_ref(terminal['successor_ref']):
        raise ValueError('resource branch terminal successor evidence empty')
    authority = _read_document(terminal['authority_ref'])
    if (not isinstance(authority, dict) or set(authority) !=
            {'schema', 'subject', 'actor_id', 'accepted', 'consumer_scope_ref', 'original_ref'}
            or authority['schema'] != 'resource-branch-terminal-authority/1'
            or not _same_document(authority.get('subject'), subject) or authority['accepted'] is not True
            or not isinstance(authority['actor_id'], str) or not authority['actor_id']
            or authority['consumer_scope_ref'] != basis['consumer_scope_ref']
            or not read_ref(authority['original_ref'])):
        raise ValueError('resource branch terminal authority unproven')
    _verify_consumer_scope(basis['consumer_scope_ref'], subject, p['common_git_dir'], verify_live=True)
    if proof.get('retirement_basis_digest') != canonical_digest(basis):
        raise ValueError('resource branch retirement basis not authorized')
    if proof.get('branch_terminal_digest') != canonical_digest(terminal):
        raise ValueError('resource branch terminal not authorized')
    if proof.get('branch_authority_digest') != canonical_digest(authority):
        raise ValueError('resource branch terminal authority not authorized')
    row['retirement_basis'] = evidence_ref
    row['branch_terminal'] = {'ref': basis['terminal_ref'], 'digest': canonical_digest(terminal),
                              'disposition': terminal['disposition']}


def _native_ready(state, row, proof):
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources.resource_reclaim import _idle
    from synodx.telemetry.resources.resource_review import gate
    p = for_item(state, row)
    if not released(row, proof) or 'release' not in row:
        raise ValueError('resource branch exclusive released scope unproven')
    _idle(state)
    branch_native.branch_ready(p, row)
    if renewal_window(state, row):
        raise ValueError('resource branch review due; worktree renewal cannot extend branch exit')
    gate(state, row, 'pre')


def _release(state, row, payload, proof):
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources.resource_reclaim import _idle
    p = for_item(state, row)
    document = _read_document(payload.get('evidence'))
    if (not isinstance(document, dict) or set(document) !=
            {'schema', 'object_digest', 'work_ref', 'hold', 'terminal_ref'}
            or document['schema'] != 'resource-release/1'
            or document['object_digest'] != row['object_digest']
            or document['work_ref'] != row['work_ref'] or document['hold'] is not False):
        raise ValueError('resource branch release identity/hold invalid')
    read_ref(document['terminal_ref'])
    terminal = row.get('branch_terminal')
    if terminal is None or document['terminal_ref'] != terminal['ref'] or 'retirement_basis' not in row:
        raise ValueError('resource branch managed release lacks exact terminal')
    row['release'] = payload['evidence']
    if released(row, proof):
        _idle(state)
        branch_native.branch_ready(p, row)
        row.update(state='ready', reason='qualified release; independent pre-review still required')
    else:
        row.update(state='held', reason='unknown/unreleased/noncooperative participant scope')
    return row


def _archive(store, state, row, proof):
    from synodx.telemetry.resources import resource_branch_archive as branch_archive
    from synodx.telemetry.resources.resource_exit import require_native_budget
    p = for_item(state, row)
    if row['state'] != 'ready':
        raise ValueError('resource branch not ready for archive')
    _native_ready(state, row, proof)
    require_native_budget(store, state)
    row.update(archive=branch_archive.branch_archive(p, row), state='archived',
               reason='local archive verified')
    return row


def _prepare(state, row, payload, proof, callback):
    from synodx.telemetry.resources import resource_branch_archive as branch_archive
    from synodx.telemetry.resources import resource_review as review
    p = for_item(state, row)
    if row['state'] != 'archived' or 'cleanup_id' in row:
        raise ValueError('resource branch removal already prepared or archive missing')
    if set(payload) != {'cleanup_id', 'archive_adoption_ref'}:
        raise ValueError('resource branch cleanup identity/adoption required')
    cleanup_id = payload['cleanup_id']
    if not isinstance(cleanup_id, str) or not cleanup_id:
        raise ValueError('resource cleanup identity required')
    ref = payload['archive_adoption_ref']
    digest = review.archive_adoption(p, row, ref, proof, state=state, controller=callback)
    row['archive_adoption'] = {'ref': ref, 'digest': digest}
    _native_ready(state, row, proof)
    branch_archive.verify_branch_archive(p, row['archive'])
    row.update(cleanup_id=cleanup_id, epoch=row['epoch'] + 1,
               reason='removal prepared; same lease required')
    return row


def _remove(store, state, row, request, proof):
    from synodx.telemetry.resources import resource_branch_archive as branch_archive
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources import resource_git as native
    from synodx.telemetry.resources import resource_review as review
    from synodx.telemetry.resources.resource_control import commit as _commit
    p = for_item(state, row)
    if row['state'] in ('removing', 'held') and 'cleanup_id' in row:
        row.update(state='held', reason='removal_outcome_unknown; trusted exact reconciliation required')
        return row
    if row['state'] != 'archived' or 'cleanup_id' not in row:
        raise ValueError('resource branch exact prepared cleanup required')
    _native_ready(state, row, proof)
    review.verify_stored_adoption(p, row, state)
    manifest = branch_archive.verify_branch_archive(p, row['archive'])
    branch_native.branch_ready(p, row)
    native.receipt_paths_ready(row)
    row.update(state='removing', reason='native branch delete in progress; crash requires reconciliation')
    _commit(store, request, row, final=False)
    from synodx.telemetry.resources.resource_exit import require_native_budget
    require_native_budget(store, store.read())
    result = branch_native.delete_branch(p, row, manifest)
    if branch_native.finish_branch(p, row, manifest, existing_only=True) != result:
        raise ValueError('resource branch execution evidence conflict')
    evidence = native.execution_evidence(row)
    row['result'] = {'schema': 'resource-result/1', 'cleanup_id': row['cleanup_id'],
                     'object_digest': row['object_digest'], 'native': result,
                     'archive': row['archive'],
                     'branch': {'ref': row['identity']['branch'], 'head': row['identity']['head'],
                                'receipt_ref': {'path': str(evidence),
                                                'sha256': hashlib.sha256(evidence.read_bytes()).hexdigest()}},
                     'branch_state': 'reclaimed'}
    row['branch_state'] = 'reclaimed'
    row.update(result_digest=canonical_digest(row['result']), state='reclaimed',
               reason='physical reclaimed; post review and nonauthor reception required')
    return row


def _reconcile(state, row, payload, proof, store, request):
    from synodx.telemetry.resources import resource_branch_archive as branch_archive
    from synodx.telemetry.resources import resource_branch_native as branch_native
    from synodx.telemetry.resources import resource_review as review
    from synodx.telemetry.resources.resource_exit import verify_original_tree
    p = for_item(state, row)
    if row['state'] not in ('removing', 'held') or 'cleanup_id' not in row:
        raise ValueError('resource branch trusted exact reconciliation required')
    document = payload.get('evidence')
    if not isinstance(document, dict) or set(document) != {'path', 'sha256'}:
        raise ValueError('resource branch exact execution evidence required')
    verify_original_tree(row, document)
    read_ref(document)
    manifest = branch_archive.verify_branch_archive(p, row['archive'])
    receipt = branch_native.finish_branch(p, row, manifest, existing_only=True)
    row['result'] = {'schema': 'resource-result/1', 'cleanup_id': row['cleanup_id'],
                     'object_digest': row['object_digest'], 'native': receipt,
                     'archive': row['archive'],
                     'branch': {'ref': row['identity']['branch'], 'head': row['identity']['head'],
                                'receipt_ref': document},
                     'branch_state': 'reclaimed'}
    row['branch_state'] = 'reclaimed'
    row.update(state='reclaimed', result_digest=canonical_digest(row['result']),
               reason='physical reclaimed; post review and nonauthor reception required')
    review.verify_stored_adoption(p, row, state)
    return row


def _accept(state, row, proof):
    from synodx.telemetry.resources import resource_review as review
    p = for_item(state, row)
    if row['state'] != 'reclaimed' or proof['actor_id'] == p['author_id']:
        raise ValueError('resource nonauthor acceptance requires physical result')
    if row.get('branch_state') != 'reclaimed':
        raise ValueError('resource requested branch cleanup remains open')
    review.verify_stored_adoption(p, row, state)
    review.gate(state, row, 'post')
    receipt = {'actor_id': proof['actor_id'], 'store_revision': state['revision'] + 1,
               'result_digest': row['result_digest']}
    row.setdefault('first_acceptance', receipt)
    row['latest_acceptance'] = receipt
    row.update(accepted=True, accepted_by=proof['actor_id'], reason='independently accepted')
    return row


def apply_row(store, state, row, request, callback, proof):
    from synodx.telemetry.resources import resource_review as review
    action, payload = request['action'], request['payload']
    if row['state'] == 'reclaimed' and action not in ('review', 'accept'):
        raise ValueError('resource terminal physical identity cannot reopen')
    if action == 'release':
        return _release(state, row, payload, proof)
    if action == 'review':
        document = review.verify(state, row, payload.get('evidence'), callback)
        review.replace(state, row, document, payload['evidence'])
        if document['verdict'] == 'CHANGES':
            row.update(accepted=False, reason='unclosed independent CHANGES; original owner resolution required')
    elif action == 'hold':
        reason = payload.get('reason')
        if not isinstance(reason, str) or not reason or len(reason) > 256:
            raise ValueError('resource bounded hold reason required')
        row.update(state='held', reason=reason)
    elif action == 'archive':
        _archive(store, state, row, proof)
    elif action == 'prepare_remove':
        _prepare(state, row, payload, proof, callback)
    elif action == 'apply':
        return _remove(store, state, row, request, proof)
    elif action == 'reconcile':
        return _reconcile(state, row, payload, proof, store, request)
    elif action == 'accept':
        _accept(state, row, proof)
    return row


install_facade_bridge(__name__, (_resource_branch_helpers,))
