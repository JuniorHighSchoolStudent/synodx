"""Extracted submodule ``store_claim_helpers`` from ``store_claim.py``."""

import uuid
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest
from synodx.storage.store.store_transactions import WRITE_RESULT_SCHEMA, classify_managed_write


REQUEST_SCHEMA = 'claim-commit-request/1'


CLAIM_SCHEMA = 'claim/1'


START_REQUEST = 'resource-exit-start-permit-request/1'


COLLECTION = 'claims'


IDEMPOTENCY_KEY = 'claim:fixture-occupancy'


REQUEST_KEYS = frozenset({'schema', 'work_ref'})


ROW_KEYS = frozenset({
    'schema', 'claim_id', 'idempotency_key', 'request_digest', 'work_ref',
    'epoch', 'start_intent', 'occupancy', 'store_revision', 'record_digest'})


_MAX_TEXT = 512


_HEX = frozenset('0123456789abcdef')


def _text(value):
    if not (isinstance(value, str) and value and len(value) <= _MAX_TEXT
            and '\n' not in value and '\r' not in value):
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def _digest(value):
    return (isinstance(value, str) and len(value) == 64
            and all(char in _HEX for char in value))


def _result(decision, code, item_digest, request_digest, revision):
    return {
        'schema': WRITE_RESULT_SCHEMA, 'decision': decision, 'code': code,
        'collection': COLLECTION, 'item_digest': item_digest,
        'request_digest': request_digest, 'store_revision': revision}


def _no_write(store, decision, code, request_digest=None):
    return _result(decision, code, None, request_digest,
                   store.read()['revision'])


def _validate_request(request):
    if not isinstance(request, dict):
        return 'type_invalid'
    if set(request) - REQUEST_KEYS:
        return 'unknown_field'
    if REQUEST_KEYS - set(request):
        return 'missing_field'
    if request.get('schema') != REQUEST_SCHEMA:
        return 'schema_unknown'
    if not _text(request.get('work_ref')):
        return 'type_invalid'
    return None


def _valid_row(row):
    """结构/类型/摘要完整校验；任一不符即为不可验证行。"""
    if not isinstance(row, dict) or set(row) not in (ROW_KEYS, ROW_KEYS | {'start_permit'}):
        return False
    if row['schema'] != CLAIM_SCHEMA:
        return False
    texts = ('claim_id', 'idempotency_key', 'work_ref',
             'start_intent', 'occupancy')
    if not all(_text(row[key]) for key in texts):
        return False
    for key in ('epoch', 'store_revision'):
        value = row[key]
        if isinstance(value, bool) or type(value) is not int:
            return False
    if row['epoch'] < 1 or row['store_revision'] < 0:
        return False
    if (row['occupancy'] not in ('held', 'released')
            or row['start_intent'] not in ('not_started', 'start_pending')):
        return False
    if not (_digest(row['request_digest']) and _digest(row['record_digest'])):
        return False
    if 'start_permit' in row and not _valid_start_permit(row):
        return False
    body = {key: value for key, value in row.items()
            if key != 'record_digest'}
    try:
        return row['record_digest'] == canonical_digest(body)
    except (TypeError, ValueError, OverflowError):
        return False  # 编码/序列化失败是坏记录，不是读取异常或有效空闲。


def _valid_start_permit(row):
    permit = row['start_permit']
    keys = {'dispatch_ref', 'stage_digest', 'argv_digest', 'attempt_id', 'issued_revision'}
    if not isinstance(permit, dict) or set(permit) != keys:
        return False
    ref = permit['dispatch_ref']
    return (isinstance(ref, dict) and set(ref) == {'path', 'sha256'}
            and _text(ref['path']) and _digest(ref['sha256'])
            and _digest(permit['stage_digest']) and _digest(permit['argv_digest'])
            and _text(permit['attempt_id']) and type(permit['issued_revision']) is int
            and 0 < permit['issued_revision'] <= row['store_revision']
            and (row['occupancy'] == 'held') == (row['start_intent'] == 'start_pending'))


def _claim_rows(state):
    """返回已校验的 (data, rows)；任一行不可验证、claim_id 或幂等键重复时返回 None。"""
    data = state.get('data')
    if not isinstance(data, dict):
        return None
    rows = data.get(COLLECTION, [])
    if not isinstance(rows, list):
        return None
    seen_ids, seen_keys = set(), set()
    for row in rows:
        if (not _valid_row(row) or row['claim_id'] in seen_ids
                or row['idempotency_key'] in seen_keys):
            return None
        seen_ids.add(row['claim_id'])
        seen_keys.add(row['idempotency_key'])
    return data, rows


def pin_claim_slot(claims, idempotency_key, work_ref):
    """新 pin-only epoch 或冲突码；占用/幂等/maxepoch 归本 claim owner 唯一判定。"""
    if any(row['occupancy'] == 'held' for row in claims):
        return 'claim_occupancy_conflict'
    if any(row['idempotency_key'] == idempotency_key for row in claims):
        return 'identity_conflict'
    return max((row['epoch'] for row in claims
                if row['work_ref'] == work_ref), default=0) + 1


def held_group_conflict(state, work_refs):
    """只读并发 held 判据：委托 lifecycle_axes 由登记 review_children 派生。"""
    from synodx.orchestration.pipeline import lifecycle_axes
    return lifecycle_axes.held_group_conflict(state, work_refs)


def held_pin_claim(claims, claim_id):
    """pin-only held/not_started/无 start_permit/pc-pin 前缀的唯一判定。"""
    claim = next((row for row in claims if row['claim_id'] == claim_id), None)
    if claim is None:
        return None
    if (claim['occupancy'] != 'held'
            or claim['start_intent'] != 'not_started'
            or 'start_permit' in claim
            or not claim['idempotency_key'].startswith('pc-pin:')):
        return None
    return claim


def _authority_reject(state, request_digest):
    config = state.get('config')
    if isinstance(config, dict) and config.get('authority_scope') == 'stage_store':
        return None
    return _result('rejected', 'production_authority_unproven', None,
                   request_digest, state['revision'])


def _classify_claim(rows, request_digest, expected_revision, loaded_revision):
    idem = next((row for row in rows
                 if row['idempotency_key'] == IDEMPOTENCY_KEY), None)
    held = [row for row in rows if row['occupancy'] == 'held']
    identity = held[0] if held else None
    kind = classify_managed_write(
        idempotency_match=idem, identity_match=identity,
        request_digest=request_digest, proposed_record_digest=None,
        expected_revision=expected_revision, loaded_revision=loaded_revision)
    outcome = kind['outcome']
    if outcome == 'proceed':
        return outcome, None
    if outcome == 'replay':
        return outcome, _result(
            'idempotent', kind['code'], idem['record_digest'],
            idem['request_digest'], idem['store_revision'])
    if outcome in ('digest_conflict', 'identity_conflict'):
        stored = idem if outcome == 'digest_conflict' else identity
        return outcome, _result('conflict', kind['code'],
                                stored['record_digest'], request_digest,
                                loaded_revision)
    return outcome, _result('conflict', kind['code'], None,
                            request_digest, loaded_revision)


def _new_claim_row(request_digest, work_ref, revision):
    row = {
        'schema': CLAIM_SCHEMA, 'claim_id': 'claim:' + uuid.uuid4().hex,
        'idempotency_key': IDEMPOTENCY_KEY, 'request_digest': request_digest,
        'work_ref': work_ref, 'epoch': 1, 'start_intent': 'not_started',
        'occupancy': 'held', 'store_revision': revision}
    row['record_digest'] = canonical_digest(row)
    return row


def new_pin_claim_row(request_digest, work_ref, revision, epoch,
                      idempotency_key):
    """pin-only claim 构造：复用原 shape/签名，仅显式 epoch 与 pc-pin key。"""
    if (not _digest(request_digest) or not _text(work_ref)
            or not _text(idempotency_key) or isinstance(epoch, bool)
            or type(epoch) is not int or epoch < 1
            or isinstance(revision, bool) or type(revision) is not int
            or revision < 0):
        raise ConfigError('type_invalid')
    row = _new_claim_row(request_digest, work_ref, revision)
    row['epoch'] = epoch
    row['idempotency_key'] = idempotency_key
    _sign_claim(row)
    return row


def claim_still_holds(store):
    """完整校验 claim 后保占；仅无 held 时检查配对才能判空闲。"""
    from synodx.orchestration.pipeline import reconciliation
    state = store.read()
    claims = _claim_rows(state)
    if claims is None:
        raise ConfigError('claim_record_unverifiable')
    if any(row['occupancy'] == 'held' for row in claims[1]):
        return True  # 保留占用，不以未知观察授予 released/free。
    loaded = reconciliation._registry(state)
    if loaded is None:
        raise ConfigError('claim_record_unverifiable')
    for row in loaded[0]:
        if not reconciliation._qualified_release_pair(loaded, row):
            raise ConfigError('occupancy_release_unproven')
    return False


def _sign_claim(claim):
    claim['record_digest'] = canonical_digest(
        {key: value for key, value in claim.items() if key != 'record_digest'})
