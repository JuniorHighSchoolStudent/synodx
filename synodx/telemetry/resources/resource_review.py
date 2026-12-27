"""资源独立意见的受信原件适配；不冒用typed_opinion计票/原生接入。"""

import hashlib
import json
from pathlib import Path
from synodx.telemetry.resources import (
    resource_branch_review as branch_review,
    resource_empty_dir_archive as owned_archive,
)
from synodx.telemetry.resources.resource_policy import authorize, for_item, read_ref
from synodx.storage.store.store import canonical_digest

from synodx.telemetry.resources.resource_review_helpers import (
    _bootstrap,
    _read_process,
    _reader_end,
    subject,
    verify,
    KEYS,
    COPY_BOOTSTRAP,
    BOOTSTRAP_REFS,
    replace,
    gate,
    guard_identity_refinement,
)

from synodx.telemetry.resources import (
    resource_review_helpers as _resource_review_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def missing_current_roles(state, row, phase):
    roles = for_item(state, row)['review_roles'][phase]
    missing = []
    for role in roles:
        ref = row['reviews'].get(f'{phase}:{role}')
        if ref is None:
            missing.append(role)
            continue
        try:
            document = verify(state, row, ref)
        except ValueError as exc:
            if str(exc) not in ('resource review expired', 'resource review stale subject'):
                raise
            document = verify(state, row, ref, historical=True)
            missing.append(role)
        if document['verdict'] == 'CHANGES':
            raise ValueError('resource unclosed independent CHANGES')
    return missing


def _cold_execution(cold, manifest, *, copy_mode):
    execution = json.loads(read_ref(cold['execution_ref']))
    subject = {key: value for key, value in cold.items()
               if key not in ('schema', 'original_ref', 'reader_end', 'execution_ref')}
    expected = {'schema': 'resource-exit-cold-execution/1',
                'subject_digest': canonical_digest({'phase': 'cold', **subject}),
                'original_ref': cold['original_ref'], 'reader_end': cold['reader_end']}
    extension = {'bootstrap_ref'} if copy_mode else {'managed_output'}
    if (not isinstance(execution, dict) or set(execution) - extension != set(expected) | {
            'attempt_id', 'launch_ref', 'exit_ref'}
            or any(execution[key] != value for key, value in expected.items())
            or not isinstance(execution['attempt_id'], str) or not execution['attempt_id']
            or len(execution['attempt_id']) > 128):
        raise ValueError('resource archive adoption COLD execution identity differs')
    if copy_mode:
        return execution, _bootstrap_cold(cold, execution, manifest)
    process = _read_process(execution['launch_ref'], execution['exit_ref'])
    output = json.loads(read_ref(cold['original_ref']))
    if output != {'schema': 'resource-exit-cold-result/1', 'subject_digest': expected['subject_digest'],
                  'result': 'verified'}:
        raise ValueError('resource archive adoption COLD actual result differs')
    return execution, process


def _bootstrap_cold(cold, execution, manifest):
    common = {key: cold[key] for key in ('manifest_ref', 'files_digest', 'bundle', 'retained_refs')}
    common.update(subject_digest=execution['subject_digest'], entry_count=len(manifest['files']),
                  restore_mapping_digest=canonical_digest(manifest['restore_mapping']),
                  bundle_roots=manifest['storage']['bundle_roots'])
    expected = {'schema': 'resource-copy-bootstrap-cold-expected/1', **common}
    actual = {'schema': 'resource-copy-bootstrap-cold-result/1', **common, 'fsck_exit_code': 0, 'result': 'verified'}
    identity = {key: cold[key] for key in ('role', 'actor_id', 'reader_end')}
    identity.update(phase='cold', attempt_id=execution['attempt_id'], subject_digest=execution['subject_digest'])
    if 'bootstrap_ref' not in execution:
        raise ValueError('resource archive adoption COLD copy bootstrap original required')
    document, process = _bootstrap(execution['bootstrap_ref'], identity, expected, actual, original=cold['original_ref'])
    if any(document[key] != execution[key] for key in ('launch_ref', 'exit_ref')):
        raise ValueError('resource archive adoption COLD copy bootstrap process differs')
    return process


def _cold_receipts(p, refs, subject, manifest, adopter, state, controller):
    from synodx.telemetry.resources.resource_exit import COPY_MODE
    approved = p['managed_exit']['cold_actors']
    copy_mode = p['managed_exit'].get('mode') == COPY_MODE
    if not isinstance(refs, list) or len(refs) != len(approved):
        raise ValueError('resource archive adoption requires independent COLD originals')
    roles, originals, attempts, processes = set(), set(), set(), set()
    expected = {'schema': 'resource-exit-cold/1', **subject,
                'bundle': manifest['bundle'], 'retained_refs': manifest['retained_refs']}
    for ref in refs:
        cold = json.loads(read_ref(ref))
        if (not isinstance(cold, dict) or set(cold) != set(expected) | {
                'role', 'actor_id', 'original_ref', 'reader_end', 'execution_ref'}
                or any(cold[key] != value for key, value in expected.items())):
            raise ValueError('resource archive adoption COLD subject differs')
        role, actor = cold['role'], cold['actor_id']
        if (not isinstance(role, str) or role not in approved or role in roles
                or actor != approved[role] or actor == adopter):
            raise ValueError('resource archive adoption COLD independence invalid')
        _reader_end(cold['reader_end'])
        execution, process = _cold_execution(cold, manifest, copy_mode=copy_mode)
        if (cold['original_ref']['sha256'] in originals or execution['attempt_id'] in attempts
                or process in processes):
            raise ValueError('resource archive adoption COLD original missing or reused')
        if state is not None and not copy_mode:
            _managed_cold_original(state, cold, execution)
        if controller is not None:
            _authorize_cold(p, cold, execution, state, controller)
        roles.add(role)
        originals.add(cold['original_ref']['sha256'])
        attempts.add(execution['attempt_id'])
        processes.add(process)


def _authorize_cold(p, cold, execution, state, callback):
    subject = {'role': cold['role'], 'actor_id': cold['actor_id'], 'phase': 'cold',
               'subject_digest': execution['subject_digest'], 'attempt_id': execution['attempt_id'],
               'execution_ref': cold['execution_ref']}
    proof = authorize(state, callback, 'resource_exit_cold', subject, selected=p)
    if proof['actor_id'] != cold['actor_id'] or proof.get('execution_digest') != canonical_digest(execution):
        raise ValueError('resource archive adoption COLD execution authority missing')


def _managed_cold_original(state, cold, execution):
    from synodx.orchestration.pipeline import reconciliation
    loaded = reconciliation._registry(state)
    if loaded is None:
        raise ValueError('resource archive adoption COLD process registry unverifiable')
    claims, observations = loaded
    claim = next((row for row in claims if row.get('start_permit', {}).get('attempt_id')
                  == execution['attempt_id']), None)
    if claim is None:
        if 'managed_output' in execution:
            raise ValueError('resource archive adoption COLD managed attempt missing')
        return  # 既有独立进程仍由准确 controller 核其外侧原始证据。
    if not reconciliation.qualified_release_pair(state, claim):
        raise ValueError('resource archive adoption COLD managed reader not released')
    for process in observations:
        if process['claim_id'] == claim['claim_id']:
            for key, kind in (('launch_ref', 'spawn'), ('exit_ref', 'stop')):
                if json.loads(read_ref(execution[key])) != process[kind]['observation']:
                    raise ValueError('resource archive adoption COLD stored process differs')
            break
    ticket = json.loads(read_ref(claim['start_permit']['dispatch_ref']))
    if (ticket['stage'] != 'cold' or ticket['actor_id'] != cold['actor_id'] or ticket['role'] != cold['role']
            or ticket['subject_digest'] != execution['subject_digest']):
        raise ValueError('resource archive adoption COLD managed attempt subject differs')
    _managed_cold_output(state, cold, ticket, execution.get('managed_output'))


def _managed_cold_output(state, cold, ticket, outputs):
    from synodx.runtime.adapters import adapters
    from synodx.runtime.paths import canonical_absolute
    from synodx.runtime.execution.runtime import resolve_log_dir
    profile = json.loads(read_ref(ticket['profile_ref']))
    root = Path(profile['permissions']['root'])
    log = resolve_log_dir(root, root / '.runtime' / 'resource-exit' / ticket['attempt_id'])
    names = {'stdout_ref': 'stdout.log', 'seal_ref': 'terminal-seal.json'}
    if not isinstance(outputs, dict) or set(outputs) != set(names):
        raise ValueError('resource archive adoption COLD managed output refs required')
    raw = {key: read_ref(outputs[key]) for key in names}
    if any(canonical_absolute(outputs[key]['path']) != canonical_absolute(log / name)
           for key, name in names.items()):
        raise ValueError('resource archive adoption COLD managed output paths differ')
    original, seal = raw['stdout_ref'], json.loads(raw['seal_ref'])
    parsed = adapters.parse(profile, original.decode('utf-8'), ticket['session_id'])
    pin, error = adapters.profile_pin(profile, 'profile missing')
    expected = {key: ticket[key] for key in ('attempt_id', 'actor_id', 'work_ref', 'required_reads')}
    expected.update(session_id=parsed['session_id'], profile=pin, config_digest=state['config_digest'],
                    subject_sha256=ticket['subject_digest'], input_digest=ticket['prompt_ref']['sha256'],
                    stdout_sha256=hashlib.sha256(original).hexdigest(), process_exit_code=0,
                    seal_final_sha256=hashlib.sha256(parsed['raw_text'].encode('utf-8')).hexdigest())
    if (error is not None or any(seal.get(key) != value for key, value in expected.items())
            or parsed['result'] != json.loads(read_ref(cold['original_ref']))):
        raise ValueError('resource archive adoption COLD managed stage output differs')


def _archive_subject(row):
    manifest_ref = row['archive']['manifest']
    manifest = json.loads(read_ref(manifest_ref))
    subject = {'resource_id': row['resource_id'], 'object_digest': row['object_digest'],
               'policy_digest': row['policy_digest'], 'manifest_ref': manifest_ref,
               'files_digest': canonical_digest(manifest['files'])}
    return subject, manifest


def archive_subject(row):
    if row.get('kind') == 'branch':
        return branch_review.archive_subject(row)
    if row.get('kind') == 'owned_empty_dir':
        return owned_archive.archive_subject(row)
    return _archive_subject(row)


def cold_subject(row, role, actor):
    if row.get('kind') == 'branch':
        return branch_review.cold_subject(row, role, actor)
    if row.get('kind') == 'owned_empty_dir':
        return owned_archive.cold_subject(row, role, actor)
    subject, manifest = _archive_subject(row)
    return {'phase': 'cold', **subject, 'role': role, 'actor_id': actor,
            'bundle': manifest['bundle'], 'retained_refs': manifest['retained_refs']}


def archive_adoption(p, row, ref, proof=None, *, state=None, controller=None):
    if row.get('kind') == 'branch':
        return branch_review.archive_adoption(p, row, ref, proof, state=state, controller=controller)
    if row.get('kind') == 'owned_empty_dir':
        return owned_archive.archive_adoption(p, row, ref, proof, state=state, controller=controller)
    if ref is None:
        raise ValueError('resource archive adoption required before native')
    document = json.loads(read_ref(ref))
    subject, manifest = _archive_subject(row)
    expected = {'schema': 'resource-exit-archive-adoption/1', **subject}
    if (not isinstance(document, dict)
            or set(document) != set(expected) | {'actor_id', 'original_ref', 'cold_refs'}
            or any(document[key] != value for key, value in expected.items())):
        raise ValueError('resource archive adoption subject differs')
    actor = document['actor_id']
    if not isinstance(actor, str) or not actor or actor == p['author_id']:
        raise ValueError('resource archive adoption owner invalid')
    digest = canonical_digest(document)
    if proof is not None and (proof['actor_id'] != actor or proof.get('archive_adoption_digest') != digest):
        raise ValueError('resource archive adoption owner authority missing')
    if not read_ref(document['original_ref']):
        raise ValueError('resource archive adoption owner original missing')
    from synodx.telemetry.resources.resource_exit import COPY_MODE
    options = p['managed_exit']
    if options.get('mode') == COPY_MODE and set(options['cold_actors'].values()) & set(row['participants']):
        raise ValueError('resource archive adoption COLD independence from copy participants invalid')
    _cold_receipts(p, document['cold_refs'], subject, manifest, actor, state, controller)
    return digest


def verify_stored_adoption(p, row, state=None):
    if row.get('kind') == 'branch':
        return branch_review.verify_stored_adoption(p, row, state)
    if row.get('kind') == 'owned_empty_dir':
        return owned_archive.verify_stored_adoption(p, row, state)
    from synodx.telemetry.resources.resource_exit import ALLOCATION
    if ALLOCATION in row:
        stored = row.get('archive_adoption') or {}
        if archive_adoption(p, row, stored.get('ref'), state=state) != stored.get('digest'):
            raise ValueError('resource archive adoption generation drift')


install_facade_bridge(__name__, (_resource_review_helpers,))
