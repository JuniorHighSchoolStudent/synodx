"""精确资源分类/保全退出依据与归档身份引用；不推断宿主无人占用。"""

import copy
import json
from itertools import chain
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import read_ref, for_action, for_item, released
from synodx.storage.store.store import canonical_digest

from synodx.telemetry.resources.resource_retirement_helpers import (
    KINDS,
    _bootstrap_readers,
    _content_control_paths,
    _content_plans,
    _lifecycle_readers,
    _live_content_policies,
    _managed_readers,
    _renewal_named_refs,
    basis,
    options,
    ACTIONS,
    OPTIONS,
    validate,
    ignored,
)

from synodx.telemetry.resources import (
    resource_retirement_helpers as _resource_retirement_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def qualify(state, p, row, ref, proof):
    from synodx.telemetry.resources.resource_review import guard_identity_refinement
    from synodx.telemetry.resources.resource_exit import COPY_MODE, terminal_reference
    if not options(p) or row['state'] != 'held' or not released(row, proof):
        raise ValueError('resource retirement requires opt-in and exact released held scope')
    guard_identity_refinement(state, row)
    check_readers(state, row)
    document = basis(p, row, ref)
    if proof.get('retirement_basis_digest') != canonical_digest(document):
        raise ValueError('resource retirement basis not authorized by trusted controller')
    copy_mode = row.get('exit_mode') == COPY_MODE
    terminal = None if copy_mode else terminal_reference(state, row)
    if terminal is not None:
        disposition = 'superseded' if terminal['disposition'] == 'superseded' else 'retired'
        if document['terminal_ref'] != terminal['ref'] or document['disposition'] != disposition:
            raise ValueError('resource retirement basis differs from exact work terminal')
        if disposition == 'superseded':
            original = json.loads(read_ref(terminal['ref']))
            if document['successor_ref'] != original['evidence_ref']:
                raise ValueError('resource retirement successor differs from exact work terminal')
    if copy_mode:
        _qualify_copy(state, row, document, proof)
    row.update(retirement_basis=ref, adoption_digest=canonical_digest(document))
    if copy_mode:
        from synodx.telemetry.resources.resource_git import same
        same(p, row)
        check_readers(state, row)


def _qualify_copy(state, row, basis, proof):
    from synodx.orchestration.dispatch.dispatch_block import writer_verdict
    prior = state['data']['resource_reclaims']['rows'].get(row['resource_id'])
    if (prior is None or prior['object_digest'] != row['object_digest']
            or basis['schema'] != 'resource-retirement-basis/2' or writer_verdict(state) != 'unbound'):
        raise ValueError('resource copy terminal requires complete current-copy scope and no current writer')
    fields = ('resource_id', 'work_ref', 'owner', 'participants', 'epoch', 'policy_digest', 'object_digest')
    current = {key: row[key] for key in fields}
    ref = basis['terminal_ref']
    try:
        terminal = json.loads(read_ref(ref))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('resource exact copy terminal original invalid') from exc
    owner_intake = json.loads(read_ref(basis['content_disposition_ref']))['owner_intake_ref']
    expected = {'schema': 'resource-copy-terminal/1', **current, 'disposition': basis['disposition'],
                'successor_ref': basis['successor_ref'], 'owner_intake_ref': owner_intake}
    if (not isinstance(terminal, dict) or set(terminal) != set(expected) | {'source_work_ref', 'authority_ref'}
            or canonical_digest({key: terminal[key] for key in expected}) != canonical_digest(expected)
            or not isinstance(terminal['source_work_ref'], str) or not terminal['source_work_ref']
            or terminal['source_work_ref'] == row['work_ref']
            or proof.get('copy_terminal_digest') != canonical_digest(terminal)):
        raise ValueError('resource exact copy terminal generation/owner unproven')
    _copy_authority(terminal, basis, current, proof)
    recorded = {'ref': ref, 'digest': canonical_digest(terminal), 'disposition': terminal['disposition']}
    if row.get('copy_terminal', recorded) != recorded:
        raise ValueError('resource copy terminal already bound to another original')
    row['copy_terminal'] = recorded


def _copy_authority(terminal, basis, current, proof):
    authority = json.loads(read_ref(terminal['authority_ref']))
    expected = {'schema': 'resource-copy-authority/1', **current,
                'source_work_ref': terminal['source_work_ref'], 'actor_id': proof['actor_id'],
                'accepted': True, 'current_writer': 'unbound',
                'consumers_digest': canonical_digest(basis['consumers'])}
    if (not isinstance(authority, dict) or set(authority) != set(expected) | {'original_ref'}
            or canonical_digest(expected) != canonical_digest(
                {key: value for key, value in authority.items() if key != 'original_ref'})
            or not read_ref(authority['original_ref'])):
        raise ValueError('resource copy terminal current-copy authority unproven')


def perform(store, state, request, proof):
    from synodx.telemetry.resources.resource_control import commit
    from synodx.telemetry.resources.resource_evolution import guard_optional
    def extension(current, value):
        p = for_action(current, request['resource_id'], request['action'], request['payload'])
        if not options(p):
            raise ValueError('resource retirement explicit accepted opt-in required')
        pin = (value['rows'].get(request['resource_id']) or {}).get('policy_digest')
        guard_optional(current, pin if request['action'] == 'qualify_retirement' else value['active_policy_digest'])
        if request['action'] == 'classify_batch':
            return _classify(current, value, request['payload'], p)
        row = value['rows'].get(request['resource_id'])
        if row is None or set(request['payload']) != {'evidence_ref'}:
            raise ValueError('resource retirement qualification fields invalid')
        if row.get('kind') == 'branch':
            from synodx.telemetry.resources.resource_branch import qualify as qualify_branch
            qualify_branch(current, for_item(current, row), row, proof, request['payload']['evidence_ref'])
            return {'decision': 'qualified_held; fresh release/pre required'}
        qualify(current, for_item(current, row), row, request['payload']['evidence_ref'], proof)
        return {'decision': 'qualified_held; fresh release/pre required'}
    return commit(store, request, extension=extension)


def check_readers(state, row):
    """只核本产品仍直接读取的具名引用，不扫描任意字符串/历史原件。"""
    from synodx.telemetry.resources.resource_policy import optional_renewal
    if row.get('kind') == 'branch':
        return
    from synodx.telemetry.resources.resource_branch_readers import guard
    guard(state, row)
    if not options(for_item(state, row)) and optional_renewal(state, row) is None:
        return
    root = Path(row['identity']['path'])
    for ref in chain(_managed_readers(row), _known_readers(state, row['resource_id'])):
        if Path(canonical_absolute(ref['path'])).is_relative_to(root):
            raise ValueError('resource known immutable reader still requires original path')
    for path in _content_control_paths(state, row['resource_id']):
        if Path(canonical_absolute(path)).is_relative_to(root):
            raise ValueError('resource live control dependency still requires original path')


def _known_readers(state, victim_id):
    from synodx.telemetry.resources.resource_policy import policy
    value = state['data']['resource_reclaims']
    entries = list(value.get('policy_revisions', {}).values())
    policies = [policy(state), *(entry['document']['policy'] for entry in entries if entry.get('ever_accepted'))]
    for p in policies:
        yield from p['source_refs']
        yield p['authority_ref']
        yield p['controller_binding']
        if p.get('managed_exit'):
            yield p['managed_exit']['authority_ref']
        if p.get('runtime_budget'):
            yield from (p['runtime_budget'][key] for key in ('checkpoint_ref', 'scope_ref', 'authority_ref'))
    for p in _live_content_policies(state):
        yield from (item['authority_ref'] for item in p['retirement']['settlement_temp_roots'])
    for current, plan in _content_plans(state, victim_id):
        yield current['content_settlement']
        for item in plan['attribute_inputs']['files']:
            if item['exists']:
                yield {'path': item['path'], 'sha256': item['sha256']}
    runtime = state['config'].get('runtime_policy', {})
    yield from runtime.get('inputs', [])
    yield from runtime.get('handlers', {}).values()
    for entry in entries:
        yield entry['document_ref']  # 首次接收与晚反对关闭后的重收均核原JSON。
        if entry.get('ever_accepted'):
            yield entry['document']['scope_ref']
        yield from _review_readers(entry.get('reviews', {}))
    for current in value['rows'].values():
        yield from _review_readers(current.get('reviews', {}))
        if current['resource_id'] != victim_id:
            yield from _managed_readers(current)
            yield from _lifecycle_readers(current)
    yield from _renewal_named_refs(state, victim_id)


def _review_readers(reviews):
    for ref in reviews.values():
        yield ref
        document = json.loads(read_ref(ref))
        if not isinstance(document, dict) or 'original' not in document:
            raise ValueError('resource known reader opinion invalid')
        yield document['original']
        yield from _bootstrap_readers(document)


def _classify(state, value, payload, p):
    from synodx.telemetry.resources.resource_observation import scope_items
    from synodx.telemetry.resources.resource_git import run
    if not options(p) or set(payload) != {'items', 'policy_digest'}:
        raise ValueError('resource typed classification opt-in/fields invalid')
    items = payload['items']
    if not isinstance(items, list) or not 1 <= len(items) <= 16:
        raise ValueError('resource classification batch must contain 1..16')
    scope = scope_items(value['policy_revisions'][payload['policy_digest']]['document']['scope_ref'])
    assessments = value.setdefault('classifications', {})
    for item in items:
        _classification(value, item, scope)
        observed = value['observations'][item['resource_id']]
        if observed['identity_status'] == 'unknown':
            read_ref(item['evidence_ref'])
            assessments[item['resource_id']] = dict(item, policy_digest=payload['policy_digest'])
            continue
        path = Path(canonical_absolute(observed['locator']))
        info = path.stat(follow_symlinks=False)
        current = {'path': str(path.as_posix()), 'device': info.st_dev, 'inode': info.st_ino}
        if (current != observed['directory_identity']
                or run(['git', '-C', str(path), 'rev-parse', 'HEAD'])['stdout'].strip() != observed['native']['HEAD']
                or run(['git', '-C', str(path), 'rev-parse', '--symbolic-full-name', 'HEAD'])['stdout'].strip()
                   != observed['native'].get('branch', 'HEAD')):
            raise ValueError('resource classification original native identity drift')
        read_ref(item['evidence_ref'])  # 大文件清单只留准确原件ref，不回填snapshot。
        assessments[item['resource_id']] = dict(item, policy_digest=payload['policy_digest'])
    return {'decision': 'classified_held', 'count': len(items)}


def _classification(value, item, scope):
    keys = {'resource_id', 'observation_digest', 'classification', 'evidence_ref', 'owner', 'recheck_condition'}
    if not isinstance(item, dict) or set(item) != keys:
        raise ValueError('resource classification item fields invalid')
    observed = value.get('observations', {}).get(item['resource_id'])
    if (not observed or observed['kind'] != 'worktree'
            or observed['identity_status'] != 'observed' and item['classification'] != 'unknown'
            or observed['observation_digest'] != item['observation_digest']
            or scope.get(item['resource_id']) != {key: observed[key] for key in ('resource_id', 'kind', 'locator')}
            or item['classification'] not in KINDS
            or any(not isinstance(item[key], str) or not item[key] or len(item[key]) > 512
                   for key in ('owner', 'recheck_condition'))):
        raise ValueError('resource classification exact observed identity required')


def classification_counts(value, *, observation_ids=None):
    items = [item['classification'] for rid, item in value.get('classifications', {}).items()
             if observation_ids is None or rid in observation_ids]
    return {kind: items.count(kind) for kind in sorted(KINDS)}


def identity(row):
    """按需展开唯一档案身份；不让读取/晚反对自动回填大清单。"""
    if 'identity_ref' not in row:
        return copy.deepcopy(row['identity'])
    ref = row['identity_ref']
    if not isinstance(ref, dict) or set(ref) != {'manifest', 'fragment'} or ref['fragment'] != 'identity':
        raise ValueError('resource compact identity reference invalid')
    manifest = json.loads(read_ref(ref['manifest']))
    full = manifest.get('identity')
    if (manifest.get('schema') not in ('resource-archive/2', 'resource-archive/3')
            or manifest.get('resource_id') != row['resource_id']
            or manifest.get('object_digest') != row['object_digest']
            or canonical_digest(full) != row['object_digest']
            or not isinstance(full, dict)
            or canonical_digest(full.get('status')) != row.get('identity_status_digest')
            or {key: full.get(key) for key in row['identity']} != row['identity']):
        raise ValueError('resource compact identity archive mismatch')
    return copy.deepcopy(full)


def compact(p, row):
    if not options(p) or row.get('kind') == 'branch':
        return
    from synodx.telemetry.resources.resource_archive import verify
    manifest = verify(p, row['archive'])
    if canonical_digest(manifest.get('identity')) != row['object_digest']:
        raise ValueError('resource complete archive identity required before acceptance')
    full = identity(row)
    row['identity'] = {key: value for key, value in full.items() if key not in ('files', 'ignored_files', 'untracked_files', 'directory_generations', 'status')}
    row['identity_status_digest'] = canonical_digest(full['status'])
    row['identity_ref'] = {'manifest': copy.deepcopy(row['archive']['manifest']), 'fragment': 'identity'}


install_facade_bridge(__name__, (_resource_retirement_helpers,))
