"""Extracted submodule ``resource_review_helpers`` from ``resource_review.py``."""

import datetime
import json
from operator import eq
from synodx.telemetry.resources import resource_branch_review as branch_review
from synodx.telemetry.resources.resource_policy import (
    authorize,
    for_item,
    optional_renewal,
    read_ref,
)
from synodx.storage.store.store import canonical_digest


KEYS = frozenset(('schema source_kind phase role reviewer_id author_id verdict subject '
                  'original valid_until').split())


COPY_BOOTSTRAP = 'resource-copy-bootstrap'


BOOTSTRAP_REFS = ('code_ref', 'input_ref', 'expected_ref', 'original_ref', 'launch_ref', 'exit_ref')


def subject(state, row, phase):
    if row.get('kind') == 'branch':
        return branch_review.subject(state, row, phase)
    p = for_item(state, row)
    value = {'source_digest': canonical_digest(p['source_refs']),
            'policy_digest': canonical_digest(p), 'resource_id': row['resource_id'],
            'object_digest': row['object_digest'],
            'result_digest': row.get('result_digest') if phase == 'post' else None}
    if row.get('adoption_digest'):
        value['adoption_digest'] = row['adoption_digest']
    if row.get('kind') == 'owned_empty_dir' and phase == 'post' and row.get('archive_adoption'):
        value['adoption_digest'] = row['archive_adoption']['digest']
    bundle = optional_renewal(state, row)
    if bundle is not None:
        value.update(successor_policy_digest=bundle['policy_digest'],
                     successor_source_digest=bundle['renewal']['successor_source_digest'],
                     renewal_digest=bundle['renewal_digest'],
                     qualification_sha=bundle['qualification_sha'],
                     manifest_sha=bundle['manifest_sha'])
    return value


def verify(state, row, ref, callback=None, *, historical=False):
    document = json.loads(read_ref(ref))
    p = for_item(state, row)
    if (not isinstance(document, dict) or not KEYS <= set(document)
            or set(document) - KEYS - {'supersedes', 'resolution_ref', 'bootstrap_ref'}):
        raise ValueError('resource review adapter fields invalid')
    if (document['schema'] != 'resource-review-adapter/1'
            or document['source_kind'] not in ('manual-bootstrap', 'codex-original-adapter', COPY_BOOTSTRAP,
                                               branch_review.SOURCE_KIND)):
        raise ValueError('resource review provenance unsupported')
    phase = document['phase']
    if (not isinstance(phase, str) or phase not in ('pre', 'post')
            or not isinstance(document['role'], str)
            or document['role'] not in p['review_roles'][phase]):
        raise ValueError('resource review role invalid')
    if (not isinstance(document['reviewer_id'], str) or not document['reviewer_id']
            or document['author_id'] != p['author_id'] or document['reviewer_id'] == p['author_id']):
        raise ValueError('resource self review forbidden')
    compare = branch_review.same if row.get('kind') == 'branch' else eq
    if (not isinstance(document['subject'], dict)
            or (not historical and not compare(document['subject'], subject(state, row, phase)))):
        raise ValueError('resource review stale subject')
    if not isinstance(document['valid_until'], str):
        raise ValueError('resource review expiry required')
    expiry = datetime.datetime.fromisoformat(document['valid_until'].replace('Z', '+00:00'))
    if expiry.tzinfo is None or (not historical and expiry <= datetime.datetime.now(datetime.timezone.utc)):
        raise ValueError('resource review expired')
    if not read_ref(document['original']):
        raise ValueError('resource review original empty')
    if document['verdict'] not in ('PASS', 'CHANGES'):
        raise ValueError('resource review verdict unknown')
    if row.get('kind') == 'branch':
        branch_review.verify_opinion(row, document, historical=historical)
    elif document['source_kind'] == branch_review.SOURCE_KIND:
        raise ValueError('resource branch opinion requires branch row')
    else:
        _verify_copy_opinion(row, document, historical=historical)
    if callback is not None:
        bundle = optional_renewal(state, row)
        selected = p if bundle is None else bundle['policy']
        proof = authorize(state, callback, 'review', document, selected=selected)
        if proof['actor_id'] != document['reviewer_id']:
            raise ValueError('resource reviewer identity unproven')
    return document


def replace(state, row, document, ref):
    slot = document['phase'] + ':' + document['role']
    previous_ref = row['reviews'].get(slot)
    if previous_ref is not None and previous_ref != ref:
        previous = verify(state, row, previous_ref, historical=True)
        if previous['verdict'] == 'PASS' and document['verdict'] == 'PASS':
            # 仅 optional_renewal 成功返回覆盖束时要求新 PASS 的 supersedes；其余 ValueError 原样上抛。
            if optional_renewal(state, row) is not None and document.get('supersedes') != previous_ref:
                raise ValueError('resource fresh pass must supersede previous pass')
        if previous['verdict'] == 'CHANGES':
            if (document.get('supersedes') != previous_ref
                    or document['reviewer_id'] != previous['reviewer_id']):
                raise ValueError('resource unresolved blocking opinion cannot overwrite')
            if document['verdict'] == 'PASS':
                resolution = json.loads(read_ref(document.get('resolution_ref')))
                if not isinstance(resolution, dict):
                    raise ValueError('resource blocking resolution object required')
                expected = {'schema': 'resource-review-resolution/1', 'supersedes': previous_ref,
                            'subject': document['subject'], 'reviewer_id': document['reviewer_id'],
                            'resolution': 'resolved', 'reason': resolution.get('reason')}
                if (not isinstance(resolution.get('reason'), str) or not resolution['reason']
                        or len(resolution['reason']) > 512):
                    raise ValueError('resource blocking resolution reason required')
                compare = branch_review.same if row.get('kind') == 'branch' else eq
                if not compare(resolution, expected):
                    raise ValueError('resource blocking resolution identity invalid')
    row['reviews'][slot] = ref


def gate(state, row, phase):
    if phase == 'post':
        _no_unclosed_changes(state, row)
    required = for_item(state, row)['review_roles'][phase]
    selected, actors = {}, set()
    for slot, ref in row.get('reviews', {}).items():
        if not slot.startswith(phase + ':'):
            continue
        raw = json.loads(read_ref(ref))
        document = verify(state, row, ref, historical=raw.get('verdict') == 'CHANGES')
        if document['phase'] == phase:
            selected[document['role']] = document
    for role in required:
        document = selected.get(role)
        if document is None or document['verdict'] != 'PASS':
            raise ValueError('resource independent review missing/CHANGES')
        if document['reviewer_id'] in actors:
            raise ValueError('resource review roles not independent')
        actors.add(document['reviewer_id'])
    opinions = [selected[role] for role in required]
    if row.get('kind') == 'branch':
        branch_review.independent_opinions(opinions)
    else:
        _independent_copy_opinions(opinions)


def _no_unclosed_changes(state, row):
    """历史PASS无需续票，任何尚未有权闭合的反对都不能被别阶段代签。"""
    for ref in row.get('reviews', {}).values():
        document = verify(state, row, ref, historical=True)
        if document['verdict'] == 'CHANGES':
            raise ValueError('resource unclosed independent CHANGES; original owner resolution required')


def guard_identity_refinement(state, row):
    """旧subject退出计票前先保留并有权关闭其反对，不能靠重建row清票。"""
    _no_unclosed_changes(state, row)


def _read_process(launch, exit):
    from synodx.orchestration.pipeline.reconciliation import _valid_observation
    start, end = (json.loads(read_ref(ref)) for ref in (launch, exit))
    if (not _valid_observation(start) or not _valid_observation(end)
            or start['creation_time_status'] != 'observed' or end['creation_time_status'] != 'observed'
            or start['exit_code'] != 259 or end['exit_code'] != 0
            or (start['pid'], start['pid_creation_time']) != (end['pid'], end['pid_creation_time'])):
        raise ValueError('resource bootstrap/COLD original process unproven')
    return start['pid'], start['pid_creation_time']


def _bootstrap(ref, identity, expected, actual, *, original,
               schema='resource-copy-bootstrap-execution/1', matches=eq):
    document = json.loads(read_ref(ref))
    keys = {'schema', 'phase', 'role', 'actor_id', 'subject_digest', 'attempt_id', 'reader_end'}
    if (not isinstance(document, dict) or set(document) != keys | set(BOOTSTRAP_REFS)
            or document['schema'] != schema
            or any(not matches(document[key], value) for key, value in identity.items())
            or not matches(document['original_ref'], original)
            or not isinstance(document['attempt_id'], str) or not document['attempt_id']
            or len(document['attempt_id']) > 128):
        raise ValueError('resource copy bootstrap original identity differs')
    _reader_end(document['reader_end'])
    for key in ('code_ref', 'input_ref'):
        if not read_ref(document[key]):
            raise ValueError('resource copy bootstrap original input or executable missing')
    if (document['expected_ref']['sha256'] == original['sha256']
            or not matches(json.loads(read_ref(document['expected_ref'])), expected)
            or not matches(json.loads(read_ref(original)), actual)):
        raise ValueError('resource copy bootstrap independent expected or actual readback differs')
    process = _read_process(document['launch_ref'], document['exit_ref'])
    return document, process


def _verify_copy_opinion(row, document, *, historical):
    from synodx.telemetry.resources.resource_exit import COPY_MODE
    copy_mode = row.get('exit_mode') == COPY_MODE
    if document['source_kind'] != COPY_BOOTSTRAP:
        if 'bootstrap_ref' in document or (copy_mode and not historical):
            raise ValueError('resource review stale subject')
        return
    if not copy_mode:
        raise ValueError('resource copy bootstrap review mode required')
    if document['reviewer_id'] in row['participants']:
        raise ValueError('resource copy bootstrap reviewer not independent from participants')
    common = {'phase': document['phase'], 'subject_digest': canonical_digest(document['subject'])}
    identity = {**common, 'role': document['role'], 'actor_id': document['reviewer_id']}
    expected = {'schema': 'resource-copy-bootstrap-opinion-expected/1', **common}
    actual = {'schema': 'resource-copy-bootstrap-opinion-result/1', **common, 'verdict': document['verdict']}
    _bootstrap(document.get('bootstrap_ref'), identity, expected, actual, original=document['original'])


def _independent_copy_opinions(documents):
    attempts, processes = set(), set()
    for document in documents:
        if document['source_kind'] != COPY_BOOTSTRAP:
            continue
        boot = json.loads(read_ref(document['bootstrap_ref']))
        process = _read_process(boot['launch_ref'], boot['exit_ref'])
        if boot['attempt_id'] in attempts or process in processes:
            raise ValueError('resource copy bootstrap opinion executions not independent')
        attempts.add(boot['attempt_id'])
        processes.add(process)


def _reader_end(value):
    if not isinstance(value, str):
        raise ValueError('resource bootstrap/COLD readerEnd invalid')
    ended = datetime.datetime.fromisoformat(value)
    if ended.tzinfo is None or ended > datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('resource bootstrap/COLD readerEnd invalid')
