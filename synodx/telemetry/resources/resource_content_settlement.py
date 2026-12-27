"""已独审保全内容的准确逐文件结清；不负责授权、派发或业务接收。"""

import hashlib
import json
import os
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import read_ref
from synodx.storage.store.store import canonical_digest
from synodx.telemetry.resources.resource_content_identity import (
    enabled,
    changes,
    directory_identity as _directory,
    directory_chain as _chain,
)

from synodx.telemetry.resources.resource_content_settlement_helpers import (
    _budget_plan,
    _discard_empty,
    _entries,
    _exclusive,
    _fill_empty,
    _matches,
    _plan,
    _ref,
    _temporary,
    validate_options,
    disposition,
)

from synodx.telemetry.resources import (
    resource_content_settlement_helpers as _resource_content_settlement_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def prepare(p, row):
    if not enabled(p) or not changes(row['identity']):
        return {}
    from synodx.telemetry.resources.resource_retirement import basis
    from synodx.telemetry.resources.resource_archive import verify
    from synodx.telemetry.resources.resource_content_attributes import settlement_attributes, replacement_payloads
    basis(p, row)
    verify(p, row['archive'])
    attributes = settlement_attributes(row)
    payloads = replacement_payloads(p, row)
    if settlement_attributes(row) != attributes:
        raise ValueError('content attribute inputs drift during preparation')
    archive_root = Path(row['archive']['manifest']['path']).parent
    plan_path = archive_root / (canonical_digest(row['cleanup_id']) + '.settlement.json')
    if plan_path.exists():
        result = _ref(plan_path)
        _plan(row, result)
        return {'content_settlement': result}
    generation = _temporary(p, row)
    entries = _entries(p, row, Path(generation['path']), payloads)
    plan = {'schema': 'resource-content-settlement/1', 'resource_id': row['resource_id'],
        'object_digest': row['object_digest'], 'cleanup_id': row['cleanup_id'],
        'directory': _directory(row['identity']['path']), 'generation': generation,
        'directory_parents': _chain(Path(row['identity']['path']).parent),
        'temporary_parents': _chain(Path(generation['path']).parent), 'attribute_inputs': attributes, 'entries': entries}
    try:
        _budget_plan(p, row, plan, plan_path)
    except ValueError:
        _discard_empty(plan)
        raise
    _fill_empty(plan, payloads)
    return {'content_settlement': _exclusive(plan_path, plan)}


def execute(p, row):
    if not row.get('content_settlement'):
        return
    if row.get('content_settlement_started') is not True:
        raise ValueError('content durable settlement start required')
    plan = _plan(row)
    from synodx.telemetry.resources.resource_retirement import basis
    from synodx.telemetry.resources.resource_archive import verify
    basis(p, row)
    verify(p, row['archive'])
    _partial(p, row, plan)
    _budget_plan(p, row, plan, Path(row['content_settlement']['path']))
    generation = Path(plan['generation']['path'])
    if not generation.exists():
        _settled(p, row, plan)
        return _completion(row, plan)
    if _directory(generation) != plan['generation']:
        raise ValueError('content temp generation replaced')
    results = []
    for index, entry in enumerate(plan['entries']):
        target = Path(row['identity']['path']) / entry['path']
        if any(_directory(item['path']) != item for item in entry['parents']):
            raise ValueError('content target parent replaced')
        results.append(_effect(target, entry, index, row))
    _settled(p, row, plan)
    if list(generation.iterdir()):
        raise ValueError('content temp generation has unexpected entries')
    generation.rmdir()
    return _completion(row, plan)


def _effect(target, entry, index, row):
    result_path = Path(row['content_settlement']['path']).with_suffix('.result-' + str(index) + '.json')
    if _matches(target, entry['original']):
        if result_path.exists():
            raise ValueError('content original reappeared after recorded effect')
        if entry['status'] == ' M':
            temp = Path(entry['temp'])
            if not _matches(temp, entry['replacement']):
                raise ValueError('content exclusive replacement identity drift')
            os.replace(temp, target)
        else:
            target.unlink()
        result = {'kind': 'original_effect', 'path': entry['path'], 'original_effect_receipt_available': True}
    elif ((entry['status'] == ' M' and _matches(target, entry['replacement']))
            or (entry['status'] == '??' and not target.exists())):
        result = {'kind': 'reconciled_postcondition', 'path': entry['path'],
                  'original_effect_receipt_available': False, 'effect_actor': 'unknown'}
    else:
        raise ValueError('content target third identity/bytes; preserve replacement')
    result['intent_digest'] = canonical_digest(entry)
    if result_path.exists():
        saved = json.loads(result_path.read_bytes())
        if (saved.get('path') != entry['path'] or saved.get('intent_digest') != result['intent_digest']
                or saved.get('kind') not in ('original_effect', 'reconciled_postcondition')):
            raise ValueError('content effect receipt binding invalid')
        return saved
    _exclusive(result_path, result)
    return result


def _settled(p, row, plan):
    from synodx.telemetry.resources.resource_git import inspect
    current = inspect(p, row['identity']['path'])
    expected = dict(row['identity'], untracked_files=[],
        status=''.join(x + '\0' for x in row['identity']['status'].split('\0') if x.startswith('!! ')))
    changed = {entry['path']: entry for entry in plan['entries'] if entry['status'] == ' M'}
    expected['files'] = [dict(item, **changed[item['path']]['replacement'])
                         if item['path'] in changed else item for item in expected['files']]
    if current != expected:
        raise ValueError('content settled complete identity mismatch')
    return current


def _completion(row, plan):
    paths = [Path(row['content_settlement']['path']).with_suffix('.result-' + str(i) + '.json')
             for i in range(len(plan['entries']))]
    if any(not path.is_file() for path in paths):
        raise ValueError('content completion receipts incomplete')
    value = {'schema': 'resource-content-completion/1', 'plan_ref': row['content_settlement'],
             'results': [_ref(path) for path in paths]}
    path = Path(row['content_settlement']['path']).with_suffix('.completed.json')
    if path.exists():
        if json.loads(path.read_bytes()) != value:
            raise ValueError('content completion receipt drift')
        return _ref(path)
    return _exclusive(path, value)


def launch(row):
    if row.get('content_settlement'):
        path = Path(row['content_settlement']['path']).with_suffix('.native-launch.json')
        _exclusive(path, {'schema': 'resource-content-native-launch/1',
            'plan_ref': row['content_settlement'], 'cleanup_id': row['cleanup_id'],
            'object_digest': row['object_digest']})


def resume_document(row, document):
    from synodx.telemetry.resources.resource_git import execution_evidence
    expected = {'schema': 'resource-content-reconciliation/1', 'cleanup_id': row.get('cleanup_id'),
        'object_digest': row['object_digest'], 'settlement_ref': row.get('content_settlement')}
    if not row.get('content_settlement'):
        raise ValueError('content exact settlement plan required')
    launch_path = Path(row['content_settlement']['path']).with_suffix('.native-launch.json')
    if (document != expected or row['state'] != 'held'
            or row.get('content_settlement_started') is not True or execution_evidence(row).exists()
            or launch_path.exists()):
        raise ValueError('content resume requires exact pre-native interruption')
    _plan(row)


def prepare_remove(state, row, payload, proof):
    from synodx.telemetry.resources.resource_reclaim import _ready
    from synodx.telemetry.resources.resource_policy import for_item
    from synodx.telemetry.resources import resource_archive as archive, resource_git as native
    if (set(payload) != {'cleanup_id', 'delete_branch'} or type(payload['delete_branch']) is not bool
            or not isinstance(payload['cleanup_id'], str) or not payload['cleanup_id']):
        raise ValueError('resource cleanup identity required')
    if row['state'] != 'archived' or 'cleanup_id' in row:
        raise ValueError('resource removal already prepared or archive missing')
    _ready(state, row, proof)
    p = for_item(state, row)
    archive.verify(p, row['archive'])
    if payload['delete_branch']:
        native.branch_ready(p, row)
    native.receipt_paths_ready(dict(row, cleanup_id=payload['cleanup_id'],
                                   delete_branch=payload['delete_branch']))
    row.update(cleanup_id=payload['cleanup_id'], delete_branch=payload['delete_branch'],
               branch_state='pending' if payload['delete_branch'] else 'not_requested',
               epoch=row['epoch'] + 1, reason='removal prepared; same lease required')
    row.update(prepare(p, row))


def _partial(p, row, plan):
    from synodx.telemetry.resources.resource_git import inspect
    from synodx.telemetry.resources.resource_content_attributes import settlement_attributes, require_raw_checkout
    if settlement_attributes(row) != plan['attribute_inputs']:
        raise ValueError('content effective attribute inputs drift')
    for entry in plan['entries']:
        if any(_directory(item['path']) != item for item in entry['parents']):
            raise ValueError('content target ancestor generation drift')
    current, original = inspect(p, row['identity']['path']), row['identity']
    ignored = {'files', 'untracked_files', 'status'}
    if {k: v for k, v in current.items() if k not in ignored} != {
            k: v for k, v in original.items() if k not in ignored}:
        raise ValueError('content original directory/ignored identity drift')
    replacements = {item['path']: item for item in plan['entries'] if item['status'] == ' M'}
    for name in replacements:
        require_raw_checkout(row, name)
    previous = {item['path']: item for item in original['files']}
    if set(previous) != {item['path'] for item in current['files']}:
        raise ValueError('content tracked membership changed')
    for item in current['files']:
        old = previous[item['path']]
        new = dict(old, **replacements[item['path']]['replacement']) if item['path'] in replacements else old
        if item != old and item != new:
            raise ValueError('content tracked third identity/bytes')
    previous = {item['path']: item for item in original['untracked_files']}
    if any(item != previous.get(item['path']) for item in current['untracked_files']):
        raise ValueError('content untracked third identity or unexpected file')
    if any(item not in changes(original) for item in changes(current)):
        raise ValueError('content unexpected status')


def previous_bytes(p, row, old):
    if (not p or not enabled(p) or not row.get('content_settlement')
            or row.get('content_settlement_started') is not True):
        return read_ref(old)
    plan = _plan(row)
    _partial(p, row, plan)
    from synodx.telemetry.resources.resource_archive import verify
    manifest = verify(p, row['archive'])
    source = canonical_absolute(old['path'])
    matches = [item for item in manifest['files'] if item['source'] == source]
    if len(matches) != 1 or matches[0]['sha256'] != old['sha256']:
        raise ValueError('content prior consumer ref not in exact original archive')
    item = matches[0]
    data = Path(item['target']).read_bytes()
    if len(data) != item['size'] or hashlib.sha256(data).hexdigest() != old['sha256']:
        raise ValueError('content prior archived consumer bytes drift')
    return data


def removed_path(row):
    try:
        Path(row['identity']['path']).lstat()
    except FileNotFoundError:
        return
    raise ValueError('resource original path replaced; preserve new object')


def finish_result(row):
    if not row.get('content_settlement'):
        return
    plan = json.loads(read_ref(row['content_settlement']))
    if (plan.get('schema') != 'resource-content-settlement/1'
            or any(plan.get(key) != row[key] for key in ('resource_id', 'object_digest', 'cleanup_id'))):
        raise ValueError('content original completion plan invalid')
    path = Path(row['content_settlement']['path']).with_suffix('.completed.json')
    if not path.is_file():
        raise ValueError('content original completion receipt missing; do not infer from absence')
    reference = _completion(row, plan)
    completed = json.loads(read_ref(reference))
    for entry, ref in zip(plan['entries'], completed['results']):
        effect = json.loads(read_ref(ref))
        if (effect.get('path') != entry['path'] or effect.get('intent_digest') != canonical_digest(entry)
                or effect.get('kind') not in ('original_effect', 'reconciled_postcondition')):
            raise ValueError('content original effect receipt identity invalid')
    row['content_settlement_result'] = reference
    row['result']['content_settlement'] = reference


import stat


install_facade_bridge(__name__, (_resource_content_settlement_helpers,))
