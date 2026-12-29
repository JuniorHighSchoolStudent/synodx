"""PC2/C4 受管执行读回 owner：LC/claim/permit/policy/profile/native stop。

范围：原六键 LC envelope 复算、permit/reserve/register 链核、R policy 原字节、
正式 model legacy profile 重编，以及 native stop 事实读回。全部只读、不改 Store；
非对象/坏摘要/多义/跨 claim/epoch 一律 fail-closed。不复制 PC-A contracts 校验器。
"""

import copy
import hashlib
import os
from pathlib import Path
from synodx.runtime import provenance_vocab as resource_policy
from synodx.orchestration.pipeline import project_execution_contracts as contracts
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest

from synodx.orchestration.pipeline.project_execution_read_helpers import (
    REVIEW_CATEGORIES,
    by_digest,
    current_bundle,
    document,
    execution_op,
    permit_context,
    read_execution_receipt,
    read_json_ref,
    read_native_stop,
    read_permit,
    signed_envelope,
    AXIS,
    ENVELOPE_SCHEMA,
    ENVELOPE_KEYS,
    STOP_OPERATIONS,
    envelopes,
    project_rows,
    claim,
    native_stop,
    validated,
    read_pipeline_policy,
    find_pin,
)

from synodx.orchestration.pipeline import (
    project_execution_read_helpers as _project_execution_read_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _policy_for_permit(store, permit_record_digest):
    state = store.read()
    permit = execution_op(state, permit_record_digest, 'permit')
    observation = document(permit)['observation']
    reserve = execution_op(
        state, observation['reservation_record_digest'], 'reserve')
    reserved = document(reserve)['observation']
    register = signed_envelope(by_digest(
        state, reserved['registration_record_digest']))
    return read_json_ref(document(register)['observation']['pipeline_policy_ref'])


def _author_terminal(state, policy):
    from synodx.orchestration.pipeline import pipeline_runtime
    terminal = pipeline_runtime._author_terminal(state, policy)
    if (not isinstance(terminal, dict)
            or not isinstance(terminal.get('document'), dict)):
        raise ConfigError('author_terminal_unproven')
    terminal_doc = terminal['document']
    scope = terminal_doc.get('scope') or terminal_doc.get('authority_scope')
    if scope != 'pipeline_execution':
        raise ConfigError('author_terminal_scope')
    author_ref = policy.get('author_work_ref')
    if (isinstance(author_ref, str)
            and terminal_doc.get('work_ref') not in (None, author_ref)):
        raise ConfigError('author_work_ref_mismatch')
    return terminal


def _verification_refs(work_spec):
    return [contracts._ref(item['ref']) for item in work_spec['input_refs']
            if item['category'] == 'verification']


def review_origin(store, permit_record_digest):
    """恰 {terminal, execution_receipt, verification_evidence} 的可信 M 来源。"""
    from synodx.runtime.execution import terminal_provenance as prov
    from synodx.orchestration.pipeline import verification_capture
    state = store.read()
    ctx = permit_context(store, state, permit_record_digest, False)
    policy = _policy_for_permit(store, permit_record_digest)
    terminal = _author_terminal(state, policy)
    terminal_doc = document(terminal)
    if terminal_doc.get('authority_scope') != 'pipeline_execution':
        raise ConfigError('author_terminal_scope')
    receipt = read_execution_receipt(
        store, contracts._digest(terminal_doc.get('execution_receipt_digest')))
    observation = document(receipt)['observation']
    snapshot = prov.validate_snapshot(observation['execution_snapshot'])
    capture = prov.validate_capture(observation['capture'])
    prov.validate_native_stop(read_native_stop(store, receipt['record_digest']))
    for ref, sha in ((capture['stdout_ref'], capture['stdout_sha256']),
                     (capture['stderr_ref'], capture['stderr_sha256'])):
        if hashlib.sha256(resource_policy.read_ref(ref)).hexdigest() != sha:
            raise ConfigError('capture_raw_unproven')
    if (terminal_doc.get('head_identity') != snapshot['head_identity']
            or terminal_doc.get('input_digest') != snapshot['input_digest']
            or terminal_doc.get('subject_sha256')
            != prov.subject_from_snapshot(snapshot)):
        raise ConfigError('review_origin_mismatch')
    author = read_permit(store, contracts._digest(
        observation.get('permit_record_digest')))
    seal, _code = prov.load_seal(
        str(Path(author['launch_manifest']['log_dir']) / prov.SEAL_NAME))
    if seal is None:
        raise ConfigError('seal_missing')
    prov.validate_seal_v2(seal)
    prov.verify_typed_bindings(terminal_doc, seal)
    evidence = verification_capture.read_verification_evidence(
        store, _verification_refs(ctx['work_spec']), policy, terminal)
    if not isinstance(evidence, list) or not evidence:
        raise ConfigError('verification_evidence_unproven')
    return {'terminal': copy.deepcopy(terminal),
            'execution_receipt': receipt,
            'verification_evidence': copy.deepcopy(evidence)}


def _child_entry(registered, template):
    children = registered['work_spec'].get('review_children') or []
    matches = [item for item in children
               if isinstance(item, dict)
               and item.get('work_ref') == template['work_ref']]
    if len(matches) != 1:
        raise ConfigError('review_child_unproven')
    child = matches[0]
    if (child.get('role_instance_id') != template['role_instance_id']
            or not isinstance(child.get('permission_set_id'), str)):
        raise ConfigError('review_child_mismatch')
    return child


def _readonly(store, state, registered, child):
    bundle = current_bundle(store, state, registered['work_spec'])
    permissions = (bundle.get('global_config') or {}).get('permission_sets') or ()
    permission = next((item for item in permissions
                       if isinstance(item, dict)
                       and item.get('id') == child['permission_set_id']), None)
    if permission is None:
        raise ConfigError('review_permission_unproven')
    if (list(permission.get('permission_grants') or ()) != ['read']
            or permission.get('write_files')
            or permission.get('subagents') is not False):
        raise ConfigError('review_permission_not_readonly')


def _derived_input_refs(template, snapshot, capture, verification_refs):
    delivery = contracts._ref(capture['stdout_ref'])
    delivery_sha = contracts._digest(capture['stdout_sha256'])
    try:
        data = resource_policy.read_ref(delivery)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('delivery_ref_unproven') from exc
    if hashlib.sha256(data).hexdigest() != delivery_sha:
        raise ConfigError('delivery_ref_unproven')
    blocked = {(delivery['path'], delivery['sha256'])}
    verification = [contracts._ref(ref) for ref in verification_refs]
    for ref in verification:
        try:
            resource_policy.read_ref(ref)
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigError('verification_ref_unproven') from exc
        blocked.add((ref['path'], ref['sha256']))
    seen = {}
    for ref in list(snapshot['source_refs']) + list(snapshot['artifact_refs']):
        ref = contracts._ref(ref)
        if (ref['path'], ref['sha256']) in blocked:
            continue
        if ref['path'] in seen and seen[ref['path']] != ref['sha256']:
            raise ConfigError('source_ref_conflict')
        seen[ref['path']] = ref['sha256']
    if not seen:
        raise ConfigError('candidate_source_missing')
    refs = [{'category': 'candidate_source',
             'ref': {'path': path, 'sha256': seen[path]}}
            for path in sorted(seen)]
    refs.append({'category': 'input_bundle',
                 'ref': contracts._ref(template['input_bundle_ref'])})
    for item in template['input_refs']:
        if item['category'] == 'input_bundle' and item not in refs:
            refs.append(copy.deepcopy(item))
    refs.append({'category': 'delivery', 'ref': delivery})
    if not verification:
        raise ConfigError('verification_refs_missing')
    refs.extend({'category': 'verification', 'ref': ref} for ref in verification)
    return refs


def resolve_registered_work(store, state, template_ref, *, parent_work_ref,
                            delivery_record_digest, verification_refs):
    """纯派生 review/SUP model 子 WorkSpec：非 input 字段原样，仅补可信输入。"""
    from synodx.orchestration.pipeline import lifecycle_axes
    from synodx.orchestration.dispatch import work_dispatch
    from synodx.orchestration.pipeline import verification_capture
    template = contracts.validate_work_spec(read_json_ref(template_ref))
    if template['execution_kind'] != 'model':
        raise ConfigError('resolved_template_kind')
    group = lifecycle_axes.review_group(state, template['work_ref'])
    if (group is None or group.get('parent') != parent_work_ref
            or group.get('role') != template['role_instance_id']
            or template['write_paths']):
        raise ConfigError('review_child_unproven')
    if set(template['required_categories']) != set(REVIEW_CATEGORIES):
        raise ConfigError('review_category_mismatch')
    registered = work_dispatch.read_registered_work(store, state, parent_work_ref)
    child = _child_entry(registered, template)
    _readonly(store, state, registered, child)
    leaf = work_dispatch.read_registered_work(store, state, template['work_ref'])
    original = leaf['work_spec']
    for field in ('project_id', 'candidate_ref', 'handler_ref', 'input_bundle_ref',
                  'execution_root_ref', 'acceptance_ref', 'role_instance_id',
                  'write_paths', 'execution_kind', 'input_refs'):
        if template[field] != original[field]:
            raise ConfigError('review_template_mutated')
    policy = read_json_ref(registered['pipeline_policy_ref'])
    terminal = _author_terminal(state, policy)
    if terminal['record_digest'] != delivery_record_digest:
        raise ConfigError('delivery_record_mismatch')
    evidence = verification_capture.read_verification_evidence(
        store, verification_refs, policy, terminal)
    if not isinstance(evidence, list) or not evidence:
        raise ConfigError('verification_evidence_unproven')
    receipt = read_execution_receipt(
        store, contracts._digest(
            document(terminal).get('execution_receipt_digest')))
    observation = document(receipt)['observation']
    refs = _derived_input_refs(
        template, observation['execution_snapshot'], observation['capture'],
        verification_refs)
    from synodx.orchestration.pipeline import review_inputs
    contract = review_inputs.load_contract_ref(template)
    if contract is not None:
        from synodx.interfaces.views import delivery_view
        view_ref = delivery_view.expected_author_final_view(
            store, terminal['record_digest'], contract_ref=contract[0])
        refs = [item if item['category'] != 'delivery'
                else {'category': 'delivery', 'ref': view_ref} for item in refs]
    derived = copy.deepcopy(template)
    derived['input_refs'] = refs
    derived['required_categories'] = list(REVIEW_CATEGORIES)
    return contracts.validate_work_spec(derived)


def require_review_resolved(store, state, work_spec, registration):
    """review/SUP model 子 reserve/permit 前重算 expected 并与实际 WorkSpec 全等。"""
    from synodx.orchestration.pipeline import lifecycle_axes
    from synodx.orchestration.dispatch import work_dispatch
    if work_spec.get('execution_kind') != 'model':
        return
    group = lifecycle_axes.review_group(state, work_spec['work_ref'])
    if group is None:
        return
    observation = document(registration)['observation']
    policy = read_json_ref(observation['pipeline_policy_ref'])
    terminal = _author_terminal(state, policy)
    template = work_dispatch.read_registered_work(
        store, state, work_spec['work_ref'])['work_spec_ref']
    expected = resolve_registered_work(
        store, state, template, parent_work_ref=group['parent'],
        delivery_record_digest=terminal['record_digest'],
        verification_refs=_verification_refs(work_spec))
    if canonical_digest(expected) != canonical_digest(work_spec):
        raise ConfigError('review_resolved_mismatch')
    from synodx.interfaces.views import delivery_view
    from synodx.orchestration.pipeline import review_inputs
    contract = review_inputs.load_contract_ref(work_spec)
    if contract is not None:
        ref = next(item['ref'] for item in work_spec['input_refs']
                   if item['category'] == 'delivery')
        delivery_view.read_author_final_view(
            store, terminal['record_digest'], view_ref=ref, contract_ref=contract[0])


__all__ = [
    'AXIS', 'ENVELOPE_SCHEMA', 'ENVELOPE_KEYS', 'STOP_OPERATIONS',
    'REVIEW_CATEGORIES', 'read_json_ref', 'envelopes', 'document',
    'signed_envelope', 'by_digest', 'project_rows', 'execution_op', 'claim',
    'native_stop', 'validated', 'permit_context', 'read_execution_receipt',
    'read_native_stop', 'read_permit', 'read_pipeline_policy', 'find_pin',
    'current_bundle', 'review_origin', 'resolve_registered_work',
    'require_review_resolved']


install_facade_bridge(__name__, (_project_execution_read_helpers,))
