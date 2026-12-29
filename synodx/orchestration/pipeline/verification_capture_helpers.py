"""Extracted submodule ``verification_capture_helpers`` from ``verification_capture.py``."""

import hashlib
from synodx.orchestration.pipeline import project_execution_contracts as contracts
from synodx.runtime.execution import terminal_provenance as provenance
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest


OPERATION = contracts.VERIFICATION_RECOVERY_OPERATION


RESULT_SCHEMA = provenance.VERIFICATION_V2_SCHEMA


CAPTURE_READBACK_SCHEMA = 'root-public-capture-readback/1'


CAPTURE_READBACK_KEYS = frozenset({
    'schema', 'stop_record_digest', 'capture'})


CAPTURE_CONTRACT_SCHEMA = 'captured-verification-contract/1'


CAPTURE_CONTRACT_KEYS = frozenset({
    'schema', 'result_schema_ref', 'document_stream', 'artifact_streams'})


_ARTIFACT_STREAMS = frozenset({'stdout', 'stderr'})


_INHERITED_KEYS = frozenset({'action', 'previous_recovery_digest', 'grant_ref',
                             'verification_result_ref'})


_CONSUME_PREFIX = 'project-execution:recover-verification:consume:'


def _check(policy, spec):
    check_id = spec.get('verification_check_id')
    matches = [item for item in policy['verification_checks']
               if item.get('check_id') == check_id]
    if len(matches) != 1:
        raise ConfigError('verification_check_unbound')
    return matches[0]


def _verify_stopped(store, state, observation, claim):
    from synodx.orchestration.pipeline import project_execution_custody as custody
    from synodx.orchestration.pipeline import project_execution_read as reader, reconciliation
    row = reader.signed_envelope(
        reader.by_digest(state, observation['execution_receipt_digest']))
    value = reader.document(row)
    stopped = reconstruct(row)['observation']
    if (value.get('axis') != 'project_execution'
            or not isinstance(stopped, dict)
            or stopped.get('operation') not in reader.STOP_OPERATIONS):
        raise ConfigError('verification_stop_unproven')
    if (stopped.get('permit_record_digest') != observation['permit_record_digest']
            or stopped.get('start_record_digest') != observation['start_record_digest']
            or stopped.get('claim_id') != observation['claim_id']
            or stopped.get('epoch') != observation['epoch']):
        raise ConfigError('verification_stop_unproven')
    capture = contracts._capture(stopped['capture'])
    if not custody.capture_complete(capture):
        raise ConfigError('capture_incomplete')
    custody.verify_raw(capture)
    native = reader.read_native_stop(
        store, observation['execution_receipt_digest'])
    if type(native.get('exit_code')) is not int or native['exit_code'] != 0:
        raise ConfigError('verification_exit_unproven')
    if not reconciliation.qualified_release_pair(state, claim):
        raise ConfigError('verification_release_unproven')
    release_row = reader.signed_envelope(reader.by_digest(
        state, observation['release_record_digest']))
    release = reconstruct(release_row)['observation']
    if (release.get('operation') != 'release'
            or release.get('execution_receipt_digest')
            != observation['execution_receipt_digest']
            or release.get('claim_id') != observation['claim_id']
            or release.get('epoch') != observation['epoch']
            or release.get('attempt_id') != observation['attempt_id']
            or release.get('reason') != 'original_process_stopped'):
        raise ConfigError('verification_release_unproven')
    snapshot = provenance.validate_snapshot(stopped['execution_snapshot'])
    return stopped, snapshot, capture, native


def _verify_capture_ref(observation, capture):
    from synodx.orchestration.pipeline import project_execution_read as reader
    document = reader.read_json_ref(observation['capture_ref'])
    if (not isinstance(document, dict)
            or set(document) != CAPTURE_READBACK_KEYS
            or document.get('schema') != CAPTURE_READBACK_SCHEMA
            or document.get('stop_record_digest')
            != observation['execution_receipt_digest']
            or not provenance.is_digest(document.get('stop_record_digest'))
            or document.get('capture') != capture):
        raise ConfigError('verification_capture_ref_mismatch')


def _verify_terminal(store, state, policy, observation, snapshot):
    from synodx.orchestration.pipeline import pipeline_runtime, project_execution_read as reader
    terminal = pipeline_runtime._author_terminal(state, policy)
    document = terminal.get('document')
    if (not isinstance(document, dict)
            or terminal['record_digest'] != observation['author_terminal_digest']
            or document.get('authority_scope') != 'pipeline_execution'
            or document.get('head_identity') != snapshot['head_identity']
            or document.get('input_digest') != snapshot['input_digest']
            or not provenance.is_digest(document.get('subject_sha256'))):
        raise ConfigError('verification_terminal_unproven')
    receipt = reader.read_execution_receipt(
        store, contracts._digest(document.get('execution_receipt_digest')))
    author = reader.document(receipt)['observation']
    author_snapshot = provenance.validate_snapshot(author['execution_snapshot'])
    if (author_snapshot['head_identity'] != snapshot['head_identity']
            or author_snapshot['input_digest'] != snapshot['input_digest']
            or document['subject_sha256']
            != provenance.subject_from_snapshot(author_snapshot)):
        raise ConfigError('verification_terminal_unproven')
    return terminal


def _capture_contract(value):
    if not isinstance(value, dict) or set(value) != CAPTURE_CONTRACT_KEYS:
        raise ConfigError('capture_contract_invalid')
    if (value['schema'] != CAPTURE_CONTRACT_SCHEMA
            or value['document_stream'] != 'stdout'):
        raise ConfigError('capture_contract_invalid')
    streams = value['artifact_streams']
    if (not isinstance(streams, list) or not streams
            or len(set(streams)) != len(streams)
            or any(item not in _ARTIFACT_STREAMS for item in streams)):
        raise ConfigError('capture_contract_invalid')
    return {'schema': CAPTURE_CONTRACT_SCHEMA,
            'result_schema_ref': contracts._ref(value['result_schema_ref']),
            'document_stream': 'stdout', 'artifact_streams': list(streams)}


def _verify_stdout(capture, contract):
    from synodx.runtime.execution import output_schema
    from synodx.runtime import provenance_vocab as resource_policy
    raw = resource_policy.read_ref(capture['stdout_ref'])
    if hashlib.sha256(raw).hexdigest() != capture['stdout_sha256']:
        raise ConfigError('verification_stdout_hash')
    try:
        value = output_schema.strict_json(raw.decode('utf-8'))
    except UnicodeDecodeError as error:
        raise ConfigError('verification_stdout_encoding') from error
    if not isinstance(value, dict):
        raise ConfigError('verification_stdout_object')
    try:
        schema = output_schema.validate_schema(output_schema.strict_json(
            resource_policy.read_ref(
                contract['result_schema_ref']).decode('utf-8')))
    except UnicodeDecodeError as error:
        raise ConfigError('verification_schema_encoding') from error
    import jsonschema
    try:
        jsonschema.Draft7Validator(schema).validate(value)
    except jsonschema.exceptions.ValidationError as error:
        raise ConfigError('verification_stdout_invalid') from error


def _selected_capture_refs(capture, contract):
    refs = [contracts._ref(capture[stream + '_ref'])
            for stream in contract['artifact_streams']]
    if not refs:
        raise ConfigError('verification_capture_missing')
    return refs


def _verify_compiled(policy, spec, manifest, check):
    from synodx.runtime.launch import profile_launch_runtime
    compiled = profile_launch_runtime.compile_verification(
        policy, spec, argv=manifest['argv'],
        environment=profile_launch_runtime.environment_from_spec(
            manifest['environment_spec_ref']),
        host_interpreter_ref=manifest['host_interpreter_ref'])
    if (not isinstance(compiled, dict)
            or compiled.get('command_digest') != check['command_digest']
            or compiled.get('producer_binding') != check['producer_binding']):
        raise ConfigError('verification_policy_mismatch')


def reconstruct(row):
    from synodx.orchestration.pipeline import project_execution_read as reader
    document = reader.document(row)
    request = {'schema': contracts.EXECUTION_SCHEMA,
               'idempotency_key': row['idempotency_key'], **document}
    normalized = contracts.validate_execution_request(request)
    if canonical_digest(normalized) != row.get('request_digest'):
        raise ConfigError('verification_authorize_unproven')
    return normalized
