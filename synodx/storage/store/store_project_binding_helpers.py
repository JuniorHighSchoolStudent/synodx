"""Extracted submodule ``store_project_binding_helpers`` from ``store_project_binding.py``."""

import copy
from synodx.policy.config import onboarding_binding as binding
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.telemetry.resources.resource_policy import controller_binding
from synodx.storage.store.store import canonical_digest


COLLECTION = 'project_bindings'


RECORD_SCHEMA = 'project-binding-store-record/1'


RESULT_SCHEMA = 'store-managed-write-result/1'


INTENT_NAME = 'c1-bootstrap-intent.json'


_PREPARED = (
    ('global_config', 'global_config_revisions', 'global_config_digest'),
    ('role_spec', 'project_role_spec_revisions', 'role_spec_digest'),
    ('assignment', 'assignment_revisions', 'assignment_digest'),
)


def _unverifiable():
    return ConfigError('binding_record_unverifiable')


def _validate_stored(record):
    if isinstance(record, dict) and record.get('schema') != RECORD_SCHEMA:
        from synodx.orchestration.projects import project_binding_successor
        try:
            project_binding_successor.validate_record(record)
        except (ConfigError, ValueError) as error:
            raise _unverifiable() from error
        return
    try:
        binding._object(record, binding.RECORD_KEYS)
        if record['schema'] != RECORD_SCHEMA:
            raise _unverifiable()
        body = {key: value for key, value in record.items()
                if key != 'record_digest'}
        if record['record_digest'] != canonical_digest(body):
            raise _unverifiable()
        if isinstance(record['store_revision'], bool) or type(
                record['store_revision']) is not int:
            raise _unverifiable()
        binding.validate_request(record['request'])
        if record['request_digest'] != canonical_digest(record['request']):
            raise _unverifiable()
        if record['idempotency_key'] != record['request']['idempotency_key']:
            raise _unverifiable()
        bundle = record['bundle']
        binding.require_consistent_bundle(bundle)
        if bundle.get('store_revision') != record['store_revision']:
            raise _unverifiable()
        if (record['request']['binding_digest'] != bundle.get('binding_digest')
                or record['request']['project_id'] != bundle.get('project_id')):
            raise _unverifiable()
        binding._object(record['provenance'], binding.PROVENANCE_KEYS)
    except ConfigError as error:
        if error.code == 'binding_record_unverifiable':
            raise
        raise _unverifiable() from error


def _records(state):
    data = state.get('data') or {}
    if not isinstance(data, dict):
        raise _unverifiable()
    rows = data.get(COLLECTION)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise _unverifiable()
    for record in rows:
        _validate_stored(record)
    return rows


def _select(rows, predicate):
    found = [row for row in rows if predicate(row)]
    if len(found) > 1:
        raise _unverifiable()
    return found[0] if found else None


def _identity_digest(bundle, provenance):
    body = {key: value for key, value in bundle.items()
            if key != 'store_revision'}
    return canonical_digest({'bundle': body, 'provenance': provenance})


def _idem_view(record):
    if record is None:
        return None
    return {'request_digest': record['request_digest'],
            'record_digest': record['record_digest'],
            'store_revision': record['store_revision']}


def _identity_view(record):
    if record is None:
        return None
    return {'request_digest': record['request_digest'],
            'record_digest': _identity_digest(record['bundle'],
                                              record['provenance']),
            'store_revision': record['store_revision']}


def _conflict_result(classification, matched, identity, request_digest,
                     loaded_revision):
    outcome = classification['outcome']
    if outcome == 'replay':
        decision, stored = 'idempotent', matched
    elif outcome == 'content_replay':
        decision, stored = 'idempotent', identity
    else:
        decision = 'conflict'
        stored = matched if outcome == 'digest_conflict' else (
            identity if outcome == 'identity_conflict' else None)
    return {
        'schema': RESULT_SCHEMA,
        'decision': decision,
        'code': classification['code'],
        'collection': COLLECTION,
        'item_digest': None if stored is None else stored['record_digest'],
        'request_digest': request_digest if stored is None
        else stored['request_digest'],
        'store_revision': loaded_revision if stored is None
        else stored['store_revision'],
    }


def _appended_result(record, request_digest, next_revision):
    return {
        'schema': RESULT_SCHEMA,
        'decision': 'appended',
        'code': 'appended',
        'collection': COLLECTION,
        'item_digest': record['record_digest'],
        'request_digest': request_digest,
        'store_revision': next_revision,
    }


def _acceptance_records(data, assignment):
    refs = assignment.get('acceptance_refs')
    rows = data.get('acceptance_evidence')
    if (not isinstance(refs, list) or not refs
            or not isinstance(rows, list)):
        raise ConfigError('admission_provenance_invalid')
    evidence, meta = [], []
    for evidence_id in refs:
        found = [row for row in rows if isinstance(row, dict)
                 and isinstance(row.get('document'), dict)
                 and row['document'].get('evidence_id') == evidence_id]
        if len(found) != 1:
            raise ConfigError('admission_provenance_invalid')
        row, document = found[0], found[0]['document']
        if (document.get('project_id') != assignment.get('project_id')
                or document.get('assignment_digest') != assignment.get('digest')
                or document.get('binding_payload') != assignment.get('digest')
                or document.get('revoked') or document.get('stale')):
            raise ConfigError('admission_provenance_invalid')
        evidence.append(document)
        meta.append({'record_digest': row['record_digest'],
                     'store_revision': row['store_revision']})
    return evidence, meta


def _build_provenance(state, plan, request, store_revision):
    data = state.get('data') or {}
    registry = data.get('immutable_documents')
    if not isinstance(registry, dict):
        raise ConfigError('admission_provenance_invalid')
    owner = plan['project_binding']
    documents, records = {}, {}
    for kind, array, field in _PREPARED:
        rows = registry.get(array)
        found = [row for row in rows if row.get('document_digest') == owner[field]] \
            if isinstance(rows, list) else []
        if len(found) != 1:
            raise ConfigError('admission_provenance_invalid')
        documents[kind] = found[0]['document']
        records[kind] = {
            'record_digest': found[0]['record_digest'],
            'store_revision': found[0]['store_revision']}
    evidence, acceptance = _acceptance_records(data, documents['assignment'])
    assignment_revision = records['assignment']['store_revision']
    if any(not (row['store_revision'] < assignment_revision < store_revision)
           for row in acceptance):
        raise ConfigError('admission_provenance_invalid')
    if any(row['store_revision'] >= store_revision for row in records.values()):
        raise ConfigError('admission_provenance_invalid')
    provenance = {
        'plan_ref': request['plan_ref'],
        'authority_ref': request['authority_ref'],
        'dry_run_ref': request['dry_run_ref'],
        'execution_authority_ref': request['execution_authority_ref'],
        'document_records': records,
        'acceptance_records': acceptance,
    }
    subset = {kind: documents[kind]
              for kind in ('global_config', 'role_spec', 'assignment')}
    bundle = binding.build_bundle(
        owner, subset, evidence, store_identity=plan['store_identity'],
        store_revision=store_revision)
    binding.require_consistent_bundle(bundle)
    binding.require_configuration_set(subset, evidence)
    return provenance, bundle


def _build_record(request, bundle, provenance, store_revision):
    record = {
        'schema': RECORD_SCHEMA,
        'idempotency_key': request['idempotency_key'],
        'request_digest': canonical_digest(request),
        'store_revision': store_revision,
        'request': copy.deepcopy(request),
        'bundle': bundle,
        'provenance': provenance,
    }
    record['record_digest'] = canonical_digest(record)
    return record


def _require_config_identity(config, store_identity, authority_ref):
    if not isinstance(config, dict):
        raise ConfigError('store_uninitialized')
    if config.get('store_identity') != store_identity:
        raise ConfigError('ownership_conflict')
    if config.get('c1_binding_authority_ref') != authority_ref:
        raise ConfigError('ownership_conflict')


def _require_request_plan(request, plan):
    if (request['binding_digest'] != canonical_digest(plan['project_binding'])
            or request['project_id'] != plan['project_binding'].get(
                'project_id')):
        raise ConfigError('plan_digest_mismatch')


def _current_producer_binding():
    """当次真实 producer：只用于首次 proceed，不用于回放/readonly。"""
    from synodx.policy.config.onboarding_apply import dry_run_binding
    try:
        return controller_binding(dry_run_binding)
    except (ValueError, TypeError):
        raise ConfigError('plan_unapproved')
