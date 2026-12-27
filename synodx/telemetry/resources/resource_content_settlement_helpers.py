"""Extracted submodule ``resource_content_settlement_helpers`` from ``resource_content_settlement.py``."""

import hashlib
import json
import os
from pathlib import Path
from synodx.runtime.paths import canonical_absolute
from synodx.telemetry.resources.resource_policy import read_ref
from synodx.storage.store.store import canonical_digest
from synodx.telemetry.resources.resource_content_identity import (
    enabled,
    file_identity,
    changes,
    directory_identity as _directory,
    directory_chain as _chain,
)


def validate_options(p):
    value = p['retirement']
    if not isinstance(value, dict):
        raise ValueError('content settlement options invalid')
    if value.get('preserve_untracked') is not True or value.get('settle_archived_dirty') is not True:
        raise ValueError('content settlement exact opt-in required')
    roots = value.get('settlement_temp_roots')
    if not isinstance(roots, list) or not 1 <= len(roots) <= 2:
        raise ValueError('content finite temp roots required')
    paths = set()
    for item in roots:
        if not isinstance(item, dict) or set(item) != {'path', 'parent', 'authority_ref'}:
            raise ValueError('content temp root fields invalid')
        parent = item['parent']
        if (not isinstance(parent, dict) or set(parent) != {'path', 'device', 'inode'}
                or any(type(parent[k]) is not int or parent[k] < 1 for k in ('device', 'inode'))):
            raise ValueError('content temp parent identity invalid')
        root = Path(canonical_absolute(item['path']))
        if root.parent != Path(canonical_absolute(parent['path'])) or str(root) in paths:
            raise ValueError('content temp roots must have exact distinct parents')
        read_ref(item['authority_ref'])
        paths.add(str(root))


def disposition(p, row, document):
    if not enabled(p):
        raise ValueError('dirty content requires explicit new policy')
    value = json.loads(read_ref(document['content_disposition_ref']))
    keys = {'schema', 'resource_id', 'object_digest', 'owner_id', 'files', 'owner_intake_ref'}
    if (set(value) != keys or value['schema'] != 'resource-content-disposition/1'
            or any(value[k] != row[k] for k in ('resource_id', 'object_digest'))
            or value['owner_id'] != row['owner']):
        raise ValueError('content disposition identity/owner invalid')
    original = {f['path']: f for f in row['identity']['files'] + row['identity']['untracked_files']}
    expected = {name for _, name in changes(row['identity'])}
    if not isinstance(value['files'], list) or len(value['files']) != len(expected):
        raise ValueError('content disposition incomplete')
    seen = set()
    for entry in value['files']:
        _preserved(row, entry, original, expected, seen)
    if seen != expected:
        raise ValueError('content disposition paths incomplete')
    receipt = json.loads(read_ref(value['owner_intake_ref']))
    if receipt != {'schema': 'resource-content-owner-intake/1', 'resource_id': row['resource_id'],
            'object_digest': row['object_digest'], 'owner_id': row['owner'],
            'files_digest': canonical_digest(value['files']), 'accepted': True}:
        raise ValueError('actual content owner intake required')
    return value


def _preserved(row, entry, original, expected, seen):
    keys = {'path', 'sha256', 'size', 'disposition', 'preservation_ref'}
    name = entry.get('path') if isinstance(entry, dict) else None
    if (not isinstance(entry, dict) or set(entry) != keys or name not in expected or name in seen
            or entry['disposition'] not in ('absorbed', 'superseded', 'preserved')
            or any(entry[k] != original[name][k] for k in ('sha256', 'size'))):
        raise ValueError('content disposition exact file required')
    preserved = Path(canonical_absolute(entry['preservation_ref']['path']))
    if preserved.is_relative_to(Path(row['identity']['path'])):
        raise ValueError('content preserved bytes still depend on victim')
    data = read_ref(entry['preservation_ref'])
    if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
        raise ValueError('content preserved original bytes mismatch')
    seen.add(name)


def _ref(path):
    return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def _exclusive(path, value):
    canonical_absolute(path)
    from synodx.telemetry.resources.resource_archive import _json_bytes
    with path.open('xb') as stream:
        stream.write(_json_bytes(value))
    return _ref(path)


def _temporary(p, row):
    target = _directory(row['identity']['path'])
    candidates = p['retirement']['settlement_temp_roots']
    for item in candidates:
        parent = _directory(item['parent']['path'])
        root = Path(canonical_absolute(item['path']))
        if parent != item['parent'] or root.parent != Path(parent['path']):
            raise ValueError('content temp parent identity drift')
        read_ref(item['authority_ref'])
        if (parent['device'] != target['device'] or (os.name == 'nt' and
                root.drive.casefold() != Path(target['path']).drive.casefold())):
            continue
        victim = Path(target['path'])
        if root == victim or root.is_relative_to(victim) or victim.is_relative_to(root):
            raise ValueError('content temp root overlaps victim')
        return _generation(p, row, root, item)
    raise ValueError('content temp root must be on the same volume outside target')


def _generation(p, row, root, item):
    marker = root / '.owner.json'
    if not root.exists():
        root.mkdir()
        owner = {'schema': 'resource-content-temp-owner/1',
            'controller_id': p['controller_id'], 'root': _directory(root),
            'authority_ref': item['authority_ref']}
        try:
            if root.is_relative_to(Path(canonical_absolute(p['archive_root']))):
                from synodx.telemetry.resources.resource_archive import _budget_json
                _budget_json(p, {marker: [owner]})
        except ValueError:
            if _directory(root) == owner['root'] and not any(root.iterdir()):
                root.rmdir()
            raise
        _exclusive(marker, owner)
    canonical_absolute(marker)
    saved = json.loads(marker.read_bytes())
    expected = {'schema': 'resource-content-temp-owner/1', 'controller_id': p['controller_id'],
                'root': _directory(root), 'authority_ref': item['authority_ref']}
    if saved != expected:
        raise ValueError('content existing temp root ownership unknown')
    name = canonical_digest({k: row[k] for k in ('resource_id', 'object_digest', 'cleanup_id')})[:32]
    generation = root / name
    generation.mkdir()
    return _directory(generation)


def _entries(p, row, generation, payloads):
    from synodx.telemetry.resources.resource_content_attributes import require_raw_checkout
    all_files = row['identity']['files'] + row['identity']['untracked_files']
    originals = {item['path']: item for item in all_files}
    entries = []
    for index, (status, name) in enumerate(changes(row['identity'])):
        entry = {'path': name, 'status': status, 'original': originals[name]}
        parent = Path(row['identity']['path']) / name
        entry['parents'] = _chain(parent.parent, Path(row['identity']['path']))
        if status == ' M':
            require_raw_checkout(row, name)
            data = payloads[name]  # 原生clean证明过的原HEAD bytes，未做转码/smudge。
            temp = generation / str(index)
            with temp.open('xb'):
                pass
            os.chmod(temp, parent.stat().st_mode & 0o777)
            entry.update(temp=str(temp), replacement={'sha256': hashlib.sha256(data).hexdigest(),
                'size': len(data), **file_identity(temp)})
        entries.append(entry)
    return entries


def _plan(row, reference=None):
    value = json.loads(read_ref(reference or row['content_settlement']))
    if (value.get('schema') != 'resource-content-settlement/1'
            or any(value.get(k) != row[k] for k in ('resource_id', 'object_digest', 'cleanup_id'))
            or value['directory'] != _directory(row['identity']['path'])):
        raise ValueError('content settlement plan/generation drift')
    for item in value['directory_parents'] + value['temporary_parents']:
        if _directory(item['path']) != item:
            raise ValueError('content ancestor generation drift')
    return value


def _matches(path, entry):
    if not path.exists():
        return False
    data = path.read_bytes()
    return (file_identity(path) == {k: entry[k] for k in ('device', 'inode')}
            and len(data) == entry['size'] and hashlib.sha256(data).hexdigest() == entry['sha256'])


def _budget_plan(p, row, plan, path):
    from synodx.telemetry.resources.resource_archive import _budget_json, _json_bytes
    reference = {'path': str(path), 'sha256': hashlib.sha256(_json_bytes(plan)).hexdigest()}
    documents, results, growth = {path: [plan]}, [], {}
    archive_root = Path(canonical_absolute(p['archive_root']))
    for index, entry in enumerate(plan['entries']):
        result_path = path.with_suffix('.result-' + str(index) + '.json')
        base = {'path': entry['path'], 'intent_digest': canonical_digest(entry)}
        documents[result_path] = [dict(base, kind='original_effect', original_effect_receipt_available=True),
            dict(base, kind='reconciled_postcondition', original_effect_receipt_available=False, effect_actor='unknown')]
        # SHA256输出的64个ASCII hex字符等长；不是任意预留字节或未来inode估计。
        results.append({'path': str(result_path), 'sha256': '0' * 64})
    documents[path.with_suffix('.completed.json')] = [{'schema': 'resource-content-completion/1',
        'plan_ref': reference, 'results': results}]
    documents[path.with_suffix('.native-launch.json')] = [{'schema': 'resource-content-native-launch/1',
        'plan_ref': reference, 'cleanup_id': row['cleanup_id'], 'object_digest': row['object_digest']}]
    for entry in plan['entries']:
        temp = Path(entry['temp']) if entry['status'] == ' M' else None
        if temp is not None and temp.exists() and temp.is_relative_to(archive_root):
            growth[str(temp)] = entry['replacement']['size']
    _budget_json(p, documents, growth=growth)


def _empty_generation(plan):
    root = Path(plan['generation']['path'])
    entries = [(Path(item['temp']), item) for item in plan['entries'] if item['status'] == ' M']
    if _directory(root) != plan['generation'] or set(root.iterdir()) != {path for path, item in entries}:
        raise ValueError('content empty temp cleanup unknown; preserve generation')
    for path, entry in entries:
        identity = {key: entry['replacement'][key] for key in ('device', 'inode')}
        if file_identity(path) != identity or path.stat().st_size != 0:
            raise ValueError('content empty temp replaced or populated; preserve generation')
    return entries


def _discard_empty(plan):
    for path, entry in _empty_generation(plan):
        path.unlink()
    Path(plan['generation']['path']).rmdir()


def _fill_empty(plan, payloads):
    for path, entry in _empty_generation(plan):
        with path.open('r+b') as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino, info.st_size) != (entry['replacement']['device'], entry['replacement']['inode'], 0):
                raise ValueError('content temporary handle identity drift')
            stream.write(payloads[entry['path']])
        if not _matches(path, entry['replacement']):
            raise ValueError('content temporary payload readback drift')
