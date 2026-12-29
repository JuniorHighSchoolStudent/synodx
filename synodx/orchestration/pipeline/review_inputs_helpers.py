"""Extracted submodule ``review_inputs_helpers`` from ``review_inputs.py``."""

import copy
import json
from pathlib import Path
from synodx.runtime import provenance_vocab as resource_policy
from synodx.runtime.execution import terminal_provenance as prov
from synodx.policy.quorum.authority_guard import ConfigError
from synodx.storage.store.store import canonical_digest


CONTRACT_SCHEMA = 'review-input-contract/1'


CONTRACT_KEYS = frozenset({
    'schema', 'delivery_mode', 'prompt_template_ref', 'max_lines', 'max_bytes'})


DELIVERY_MODE = 'validated-final'


PLAN_SCHEMA = 'required-read-plan/1'


PLAN_MARKER = '#!synodx/required-read-plan/1'


PLAN_KEYS = frozenset({
    'schema', 'work_spec_ref', 'contract_ref', 'required_reads', 'requests'})


REQUEST_KEYS = frozenset({'tool', 'owner_path', 'sha256', 'offset', 'limit'})


_HEX = frozenset('0123456789abcdef')


_CONTRACT_FAMILY = 'review-input-contract'


def _file_ref(value):
    if not isinstance(value, dict) or set(value) != {'path', 'sha256'}:
        raise ConfigError('review_input_ref_invalid')
    path, sha = value['path'], value['sha256']
    if not isinstance(path, str) or not path or not Path(path).is_absolute():
        raise ConfigError('review_input_ref_invalid')
    if (not isinstance(sha, str) or len(sha) != 64
            or sha == '0' * 64 or any(char not in _HEX for char in sha)):
        raise ConfigError('review_input_ref_invalid')
    return {'path': path, 'sha256': sha}


def _same_ref(left, right):
    left, right = _file_ref(left), _file_ref(right)
    return left['path'] == right['path'] and left['sha256'] == right['sha256']


def _decode(data):
    from synodx.runtime.execution.output_schema import strict_json
    try:
        return strict_json(data)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ConfigError('review_input_json_invalid') from exc


def _declares_contract(data):
    """只辨认对象顶层 schema 家族；这不是解析/修复或授信正文。"""
    text = data.decode('utf-8', errors='replace').lstrip('\ufeff \t\r\n')
    if not text.startswith('{'):
        return False
    decoder, depth, index = json.JSONDecoder(), 0, 0
    while index < len(text):
        char = text[index]
        if char == '"':
            try:
                token, end = decoder.raw_decode(text, index)
            except ValueError:
                return False
            tail = text[end:].lstrip()
            if depth == 1 and token == 'schema' and tail.startswith(':'):
                value = tail[1:].lstrip()
                if value.startswith('"' + _CONTRACT_FAMILY):
                    return True
                try:
                    value, _end = decoder.raw_decode(value)
                except ValueError:
                    value = None
                if isinstance(value, str) and value.startswith(_CONTRACT_FAMILY):
                    return True
            index = end
            continue
        if char in '{[':
            depth += 1
        elif char in '}]':
            depth -= 1
        index += 1
    return False


def _validate_contract(body):
    if not isinstance(body, dict) or set(body) != CONTRACT_KEYS:
        raise ConfigError('review_input_contract_shape')
    if body['schema'] != CONTRACT_SCHEMA:
        raise ConfigError('review_input_contract_version_unsupported')
    if body['delivery_mode'] != DELIVERY_MODE:
        raise ConfigError('review_input_mode_unsupported')
    _file_ref(body['prompt_template_ref'])
    for key in ('max_lines', 'max_bytes'):
        value = body[key]
        if isinstance(value, bool) or type(value) is not int or value < 1:
            raise ConfigError('review_input_limit_invalid')
    return copy.deepcopy(body)


def read_contract(ref):
    """按显式 FileRef 严格读回唯一合同；未知版本显式 unsupported，不静默降级。"""
    value = _file_ref(ref)
    try:
        data = resource_policy.read_ref(value)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('review_input_contract_unavailable') from exc
    return _validate_contract(_decode(data))


def _candidates(work_spec):
    """仅显式顶层 schema 声明触发 strictdecode；普通旧输入保持原样。"""
    if not isinstance(work_spec, dict):
        raise ConfigError('review_input_work_spec')
    inputs = work_spec.get('input_refs')
    if not isinstance(inputs, list):
        raise ConfigError('review_input_work_spec')
    found = []
    for item in inputs:
        if not isinstance(item, dict) or item.get('category') != 'input_bundle':
            continue
        ref = _file_ref(item.get('ref'))
        try:
            data = resource_policy.read_ref(ref)
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigError('review_input_unavailable') from exc
        if not _declares_contract(data):
            continue
        body = _decode(data)
        found.append((ref, _validate_contract(body)))
    if len(found) > 1:
        raise ConfigError('review_input_contract_ambiguous')
    return found[0] if found else None


def load_contract(work_spec):
    """返回唯一显式合同正文；无合同返回 None（旧 v1 保持 raw delivery）。"""
    found = _candidates(work_spec)
    return None if found is None else found[1]


def load_contract_ref(work_spec):
    """返回 (contract FileRef, 正文) 或 None；重复/未知版本/malformed 均拒。"""
    return _candidates(work_spec)


def _spec_of(ref):
    value = _file_ref(ref)
    try:
        from synodx.orchestration.pipeline import project_execution_contracts as contracts
        return contracts.validate_work_spec(_decode(resource_policy.read_ref(value)))
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError('review_plan_work_spec') from exc


def _line_sizes(data):
    """真实源行字节（含 CRLF/LF 终止符）；末 LF 不产生额外空行。"""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ConfigError('review_input_encoding') from exc
    if '\r' in text.replace('\r\n', ''):
        raise ConfigError('review_input_encoding')
    parts = text.split('\n')
    has_lf = text.endswith('\n')
    if len(parts) > 1 and parts[-1] == '' and has_lf:
        parts = parts[:-1]
    sizes = []
    for index, part in enumerate(parts):
        crlf = part.endswith('\r')
        content = part[:-1] if crlf else part
        terminated = index < len(parts) - 1 or has_lf
        terminator = (2 if crlf else 1) if terminated else 0
        sizes.append(len(content.encode('utf-8')) + terminator)
    return sizes


def _segments(sizes, max_lines, max_bytes):
    for value in (max_lines, max_bytes):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ConfigError('review_input_limit_invalid')
    result, start, total = [], 0, len(sizes)
    while start < total:
        end, size = start, 0
        while end < total and (end - start) < max_lines:
            addition = sizes[end]
            if size + addition > max_bytes:
                if end == start:
                    raise ConfigError('review_input_line_unconsumable')
                break
            size += addition
            end += 1
        result.append((start + 1, end - start))
        start = end
    return result


def _requests(required, max_lines, max_bytes):
    requests, seen = [], set()
    for item in required:
        if not isinstance(item, dict) or item.get('tool') != 'Read':
            raise ConfigError('review_input_tool')
        owner_path, sha = item.get('owner_path'), item.get('sha256')
        if (owner_path, sha) in seen:
            continue
        seen.add((owner_path, sha))
        try:
            data = resource_policy.read_ref({'path': owner_path, 'sha256': sha})
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigError('review_input_read_unavailable') from exc
        for offset, limit in _segments(_line_sizes(data), max_lines, max_bytes):
            requests.append({'tool': 'Read', 'owner_path': owner_path,
                             'sha256': sha, 'offset': offset, 'limit': limit})
    return requests


def build_read_plan(work_spec, contract_ref, *, resolved_work_spec_ref):
    """在真实冻结 WorkSpec 上生成恰闭合、全覆盖、无重叠的可执行读计划。"""
    found = load_contract_ref(work_spec)
    if found is None:
        raise ConfigError('review_input_contract_missing')
    contract_ref_value, contract = found
    if not _same_ref(contract_ref, contract_ref_value):
        raise ConfigError('review_input_contract_ref')
    work_spec_ref = _file_ref(resolved_work_spec_ref)
    if canonical_digest(_spec_of(work_spec_ref)) != canonical_digest(work_spec):
        raise ConfigError('review_input_work_spec')
    try:
        categories, stage = prov.required_categories(work_spec)
    except ValueError as exc:
        raise ConfigError('review_input_stage') from exc
    if stage != 'review':
        raise ConfigError('review_input_stage')
    required = prov.build_required_reads(work_spec, categories)
    requests = _requests(required, contract['max_lines'], contract['max_bytes'])
    return {'schema': PLAN_SCHEMA, 'work_spec_ref': work_spec_ref,
            'contract_ref': contract_ref_value, 'required_reads': required,
            'requests': requests}


def _validate_request(request):
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
        raise ConfigError('review_plan_request_shape')
    if request['tool'] != 'Read':
        raise ConfigError('review_plan_tool')
    path, sha = request['owner_path'], request['sha256']
    if (not isinstance(path, str) or not path or not Path(path).is_absolute()
            or not isinstance(sha, str) or len(sha) != 64
            or any(char not in _HEX for char in sha)):
        raise ConfigError('review_plan_request_shape')
    for key in ('offset', 'limit'):
        value = request[key]
        if isinstance(value, bool) or type(value) is not int or value < 1:
            raise ConfigError('review_plan_request_shape')
