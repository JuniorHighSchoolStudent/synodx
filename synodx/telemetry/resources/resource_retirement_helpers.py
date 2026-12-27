"""Extracted submodule ``resource_retirement_helpers`` from ``resource_retirement.py``."""

import hashlib
import json
import stat
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import read_ref
from synodx.storage.store.store import canonical_digest


ACTIONS = frozenset(('classify_batch', 'qualify_retirement'))


KINDS = frozenset(('active_consumer', 'unique_changes', 'evidence_to_preserve',
                   'retirement_candidate', 'unknown'))


OPTIONS = frozenset(('schema preserve_ignored allow_qualified_nonancestor '
                      'compact_accepted_identity max_files max_bytes').split())


def options(p):
    return p.get('retirement') if p.get('schema') in ('resource-reclaim-policy/3', 'resource-reclaim-policy/4') else None


def validate(p):
    value = p.get('retirement')
    extra = {'preserve_untracked', 'settle_archived_dirty', 'settlement_temp_roots'} if p['schema'] == 'resource-reclaim-policy/4' else set()
    if extra:
        from synodx.telemetry.resources.resource_content_settlement import validate_options
        validate_options(p)
    if (not isinstance(value, dict) or set(value) != OPTIONS | extra
            or value['schema'] != ('resource-retirement/2' if extra else 'resource-retirement/1')
            or any(type(value[key]) is not bool for key in
                   ('preserve_ignored', 'allow_qualified_nonancestor', 'compact_accepted_identity'))
            or value['compact_accepted_identity'] is not True
            or any(type(value[key]) is not int or value[key] < 1 for key in ('max_files', 'max_bytes'))
            or value['max_bytes'] > p['max_archive_bytes']):
        raise ValueError('resource retirement opt-in contract invalid')


def ignored(p, target):
    from synodx.telemetry.resources.resource_git import run
    config = options(p)
    if not config:
        return None
    names = run(['git', '-C', str(target), 'ls-files', '--others', '--ignored',
                 '--exclude-standard', '-z'])['stdout'].split('\0')
    result, size = [], 0
    for name in sorted(item for item in names if item):
        path = Path(canonical_absolute(target / name))
        info = path.stat(follow_symlinks=False)
        size += info.st_size
        if (not path.is_relative_to(target) or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or len(result) >= config['max_files'] or size > config['max_bytes']):
            raise ValueError('resource ignored object unsupported/capacity exceeded')
        result.append({'path': name, 'size': info.st_size,
                       'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    if result and not config['preserve_ignored']:
        raise ValueError('resource ignored preservation not enabled')
    return result


def basis(p, row, ref=None):
    document = json.loads(read_ref(ref or row.get('retirement_basis')))
    keys = {'schema', 'resource_id', 'object_digest', 'work_ref', 'disposition',
            'terminal_ref', 'successor_ref', 'consumer_scope_complete', 'consumers'}
    extended = isinstance(document, dict) and document.get('schema') == 'resource-retirement-basis/2'
    if extended:
        keys.add('content_disposition_ref')
    if (not isinstance(document, dict) or set(document) != keys
            or document['schema'] not in ('resource-retirement-basis/1', 'resource-retirement-basis/2')
            or any(document[key] != row[key] for key in ('resource_id', 'object_digest', 'work_ref'))
            or document['disposition'] not in ('retired', 'superseded')
            or document['consumer_scope_complete'] is not True
            or not isinstance(document['consumers'], list) or len(document['consumers']) > 64):
        raise ValueError('resource retirement exact terminal/consumer basis invalid')
    if not read_ref(document['terminal_ref']):
        raise ValueError('resource retirement terminal evidence empty')
    if document['disposition'] == 'superseded':
        if not read_ref(document['successor_ref']):
            raise ValueError('resource retirement successor evidence empty')
    elif document['successor_ref'] is not None:
        raise ValueError('resource retired basis has unexpected successor')
    if extended:
        from synodx.telemetry.resources.resource_content_settlement import disposition
        disposition(p, row, document)
    elif row['identity'].get('untracked_files') or any(
            token and not token.startswith('!! ') for token in row['identity']['status'].split('\0')):
        raise ValueError('dirty retirement requires exact content disposition')
    actors = set()
    for consumer in document['consumers']:
        _consumer(row, consumer, actors, p)
    return document


def _consumer(row, item, actors, p=None):
    if (not isinstance(item, dict) or set(item) !=
            {'consumer_id', 'previous_ref', 'replacement_ref', 'receipt_ref'}
            or not isinstance(item['consumer_id'], str) or not item['consumer_id']
            or item['consumer_id'] in actors):
        raise ValueError('resource reader handoff identity invalid')
    actors.add(item['consumer_id'])
    old, new = item['previous_ref'], item['replacement_ref']
    root = Path(row['identity']['path'])
    if (not Path(canonical_absolute(old['path'])).is_relative_to(root)
            or Path(canonical_absolute(new['path'])).is_relative_to(root)
            or old['sha256'] != new['sha256']):
        raise ValueError('resource live reader not migrated to immutable preserved bytes')
    from synodx.telemetry.resources.resource_content_settlement import previous_bytes
    if previous_bytes(p, row, old) != read_ref(new):
        raise ValueError('resource live reader bytes do not match preserved original')
    expected = {'schema': 'resource-reader-handoff/1', 'consumer_id': item['consumer_id'],
                'previous_ref': old, 'replacement_ref': new,
                'readback_sha256': new['sha256'], 'accepted': True}
    if canonical_digest(json.loads(read_ref(item['receipt_ref']))) != canonical_digest(expected):
        raise ValueError('resource actual reader handoff receipt invalid')


def _managed_readers(row):
    from synodx.telemetry.resources.resource_exit import ALLOCATION
    if row.get('kind') == 'branch' or ALLOCATION not in row or row['accepted']:
        return
    ref = row[ALLOCATION]
    yield ref
    yield json.loads(read_ref(ref))['basis_ref']
    if row.get('work_terminal'):
        ref = row['work_terminal']['ref']
        yield ref
        yield json.loads(read_ref(ref))['evidence_ref']
    if row.get('copy_terminal'):
        ref = row['copy_terminal']['ref']
        yield ref
        terminal = json.loads(read_ref(ref))
        yield terminal['owner_intake_ref']
        yield terminal['authority_ref']
        yield json.loads(read_ref(terminal['authority_ref']))['original_ref']
    if row.get('archive_adoption'):
        ref = row['archive_adoption']['ref']
        yield ref
        adoption = json.loads(read_ref(ref))
        yield adoption['original_ref']
        for ref in adoption['cold_refs']:
            yield ref
            cold = json.loads(read_ref(ref))
            yield cold['original_ref']
            yield cold['execution_ref']
            execution = json.loads(read_ref(cold['execution_ref']))
            yield execution['launch_ref']
            yield execution['exit_ref']
            yield from execution.get('managed_output', {}).values()
            yield from _bootstrap_readers(execution)


def _renewal_named_refs(state, victim_id):
    from synodx.telemetry.resources.resource_policy import optional_renewal
    row = state['data']['resource_reclaims']['rows'].get(victim_id)
    bundle = optional_renewal(state, row) if isinstance(row, dict) else None
    if bundle is None:
        return
    qualification = json.loads(read_ref(bundle['renewal']['qualification_ref']))
    yield bundle['renewal']['qualification_ref']
    yield qualification['root_adoption_ref']
    yield from qualification['cold_original_refs']
    item = next(item for item in qualification['objects'] if item['resource_id'] == victim_id)
    yield item['manifest_ref']
    yield json.loads(read_ref(item['manifest_ref']))['bundle']


def _lifecycle_readers(row):
    """仅其它尚在物理前的活依赖；self/removing/reclaimed不永久hold旧票。"""
    if row.get('kind') == 'branch':
        return
    if row['state'] in ('ready', 'archived') and row.get('release'):
        yield row['release']
        yield json.loads(read_ref(row['release']))['terminal_ref']
    if row['state'] in ('held', 'ready', 'archived') and row.get('retirement_basis'):
        ref = row['retirement_basis']
        yield ref
        document = json.loads(read_ref(ref))
        yield document['terminal_ref']
        if document['successor_ref'] is not None:
            yield document['successor_ref']
        if document.get('schema') == 'resource-retirement-basis/2':
            ref = document['content_disposition_ref']
            yield ref
            content = json.loads(read_ref(ref))
            yield content['owner_intake_ref']
            yield from (item['preservation_ref'] for item in content['files'])
        for consumer in document['consumers']:
            for key in ('previous_ref', 'replacement_ref', 'receipt_ref'):
                yield consumer[key]


def _bootstrap_readers(document):
    from synodx.telemetry.resources.resource_review import BOOTSTRAP_REFS
    ref = document.get('bootstrap_ref')
    if ref is not None:
        yield ref
        original = json.loads(read_ref(ref))
        yield from (original[key] for key in BOOTSTRAP_REFS)


def _live_content_policies(state):
    from synodx.telemetry.resources.resource_content_identity import enabled
    value = state['data']['resource_reclaims']
    pins = {value.get('active_policy_digest')}
    pins.update(row.get('policy_digest') for row in value['rows'].values()
                if row['state'] in ('held', 'ready', 'archived', 'removing'))
    for pin in pins:
        entry = value.get('policy_revisions', {}).get(pin)
        if entry and entry.get('ever_accepted') and enabled(entry['document']['policy']):
            yield entry['document']['policy']


def _content_plans(state, victim_id):
    for row in state['data']['resource_reclaims']['rows'].values():
        if (row['resource_id'] == victim_id or row['state'] not in ('held', 'ready', 'archived', 'removing')
                or not row.get('content_settlement')):
            continue
        plan = json.loads(read_ref(row['content_settlement']))
        if (plan.get('schema') != 'resource-content-settlement/1'
                or any(plan.get(key) != row[key] for key in ('resource_id', 'object_digest', 'cleanup_id'))):
            raise ValueError('resource live content control plan invalid')
        yield row, plan


def _content_control_paths(state, victim_id):
    for p in _live_content_policies(state):
        for item in p['retirement']['settlement_temp_roots']:
            yield item['path']
            yield item['parent']['path']
    for row, plan in _content_plans(state, victim_id):
        yield plan['generation']['path']
        for item in plan['directory_parents'] + plan['temporary_parents']:
            yield item['path']
        for entry in plan['entries']:
            yield from (item['path'] for item in entry['parents'])
            if entry.get('temp'):
                yield entry['temp']
        for item in plan['attribute_inputs']['files']:
            if item['exists']:
                yield from (parent['path'] for parent in item['parents'])
            else:
                yield item['parent']['path']
