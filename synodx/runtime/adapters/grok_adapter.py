"""Grok 1.0.50 离线 profile/argv/stream 适配：纯映射，不启动进程。

公开面：``profile_pin``/``command``/``parse``/``turn_cap_capability``。``command``
只做 CLI 表面映射（不 Popen），``parse`` 仅证明离线协议格式，不冒 ActualCapture、
typed 或生产/实际证据。``turn_cap_capability`` 的 ``mapped`` 仅指参数映射，
非实测 verified 的 max-turns 边界语义。

本模块只依赖 ``runtime_profiles``（不导入 ``adapters``），避免 shared writer 让
``adapters`` 分派到本模块时形成循环。
"""

import hashlib
from synodx.runtime.discovery.runtime_profiles import PERMISSION_SCOPE, canonical_path

from synodx.runtime.adapters.grok_adapter_parsing import (
    _RESULT_KEYS,
    _content_kind,
    _digest,
    _events,
    _file_content,
    _list_dir_content,
    _logical,
    _read_coverage,
    _result_object,
    _target,
    OUTPUT_FORMAT,
    profile_pin,
    turn_cap_capability,
    command,
)

from synodx.runtime.adapters import (
    grok_adapter_parsing as _grok_adapter_parsing,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _observation(use, result):
    """单条工具观测；仅精确配对（use 与 result 同时存在）才可能 supported。"""
    name = _logical(use.get('name')) if use is not None else None
    tool_id = use.get('tool_use_id') if use is not None else None
    if tool_id is None and result is not None:
        tool_id = result.get('tool_use_id')
    has_error = bool(result is not None and result.get('has_is_error'))
    is_error = result.get('is_error') if has_error else None
    content = result.get('content') if result is not None else None
    kind = _content_kind(content) if result is not None else 'absent'
    coverage = 'unknown'
    fields = None
    if (use is not None and result is not None and has_error
            and is_error is False and kind in ('text', 'text_blocks')):
        read = _file_content(content)
        if read is not None:
            coverage = _read_coverage(read)
            fields = {key: read.get(key) for key in _RESULT_KEYS}
        elif name == 'Glob' and _list_dir_content(content) is not None:
            kind = 'list_dir'
            coverage = 'unsupported'
        else:
            coverage = 'unsupported'
    row = {
        'name': name,
        'raw_name': use.get('name') if use is not None else None,
        'target': use.get('target') if use is not None else None,
        'tool_use_id': tool_id,
        'is_error': is_error,
        'content_kind': kind,
        'tool_result_sha256': _digest(content) if result is not None else None,
        'coverage_status': coverage,
    }
    if fields is not None:
        row['file_content'] = fields
    return row


def _pair(uses, results):
    """按唯一 tool_use_id 精确配对；孤儿/重复 id 一律 unknown，不冒充配对。"""
    counts = {}
    for result in results:
        tool_id = result.get('tool_use_id')
        if tool_id is not None:
            counts[tool_id] = counts.get(tool_id, 0) + 1
    by_id = {}
    for index, result in enumerate(results):
        tool_id = result.get('tool_use_id')
        if tool_id is not None and counts[tool_id] == 1 and tool_id not in by_id:
            by_id[tool_id] = index
    paired_results, paired_uses, rows = set(), set(), []
    for index, use in enumerate(uses):
        tool_id = use.get('tool_use_id')
        if tool_id is not None and tool_id in by_id:
            result_index = by_id[tool_id]
            if result_index not in paired_results:
                paired_results.add(result_index)
                paired_uses.add(index)
                rows.append((index, _observation(use, results[result_index])))
    for index, use in enumerate(uses):
        if index not in paired_uses:
            rows.append((index, _observation(use, None)))
    for index, result in enumerate(results):
        if index not in paired_results:
            rows.append((len(uses) + index, _observation(None, result)))
    rows.sort(key=lambda item: item[0])
    return [row for _order, row in rows]


def _check_tools(profile, observed):
    allowed = list(profile.get('tools') or [])
    over = [name for name in observed if name not in allowed]
    if over:
        raise ValueError(f'tool outside profile tools: {sorted(set(over))}')


def _summary(observed, tool_errors, tool_errors_unknown):
    return (f'{len(observed)} tools observed, '
            f'{tool_errors} errors, {tool_errors_unknown} unknown')


def parse(profile, stdout, session_id):
    """解析 grok streaming-messages-json；严格 init/model/session 与唯一成功终态。"""
    init = None
    result_event = None
    uses, results = [], []
    tool_errors = 0
    tool_errors_unknown = 0
    for event in _events(stdout):
        etype = event.get('type')
        if etype == 'system' and event.get('subtype') == 'init':
            if init is not None:
                raise ValueError('duplicate init event')
            init = event
        elif etype == 'assistant':
            message = event.get('message') or {}
            for item in message.get('content') or []:
                if isinstance(item, dict) and item.get('type') == 'tool_use':
                    uses.append({
                        'name': item.get('name'),
                        'tool_use_id': item.get('id'),
                        'target': _target(item.get('input'))})
        elif etype == 'user':
            message = event.get('message') or {}
            for item in message.get('content') or []:
                if isinstance(item, dict) and item.get('type') == 'tool_result':
                    has_error = 'is_error' in item
                    if has_error:
                        if item.get('is_error'):
                            tool_errors += 1
                    else:
                        tool_errors_unknown += 1
                    results.append({
                        'tool_use_id': item.get('tool_use_id'),
                        'has_is_error': has_error,
                        'is_error': item.get('is_error'),
                        'content': item.get('content')})
        elif etype == 'result':
            if result_event is not None:
                raise ValueError('duplicate result event')
            result_event = event
    if init is None:
        raise ValueError('init event missing')
    actual_model = init.get('model')
    actual_session = init.get('session_id')
    if actual_model != profile.get('model'):
        raise ValueError(f'model mismatch: {actual_model}')
    if actual_session != session_id:
        raise ValueError(f'session mismatch: {actual_session}')
    if result_event is None:
        raise ValueError('result event missing')
    if result_event.get('is_error') is not False:
        raise ValueError('result is_error must be explicitly false')
    subtype = result_event.get('subtype')
    if subtype is not None and subtype != 'success':
        raise ValueError(f'result subtype is not success: {subtype}')
    result = _result_object(result_event.get('result'))
    observed = [name for name in (_logical(use.get('name')) for use in uses)
                if name is not None]
    _check_tools(profile, observed)
    return {
        'adapter': 'grok',
        'requested_model': profile.get('model'),
        'actual_model': actual_model,
        'requested_session_id': session_id,
        'session_id': actual_session,
        'result': result,
        'raw_text': result_event.get('result'),
        'exit_code': 0,
        'observed_tool_calls': observed,
        'observed_tool_results': _pair(uses, results),
        'init_catalog': init.get('tools'),
        'model_usage': result_event.get('modelUsage'),
        'tool_errors': tool_errors,
        'tool_errors_unknown': tool_errors_unknown,
        'tool_summary': _summary(observed, tool_errors, tool_errors_unknown),
        'permission_scope': PERMISSION_SCOPE,
    }


def supported_read_matches(observed_tool_results, ref):
    """可复用 read 验证 helper（供 M-B/shared writer 接线）。

    ``supported_read_matches(observed_tool_results, ref) -> bool``：当 ``ref`` 为
    ``{path, sha256}`` 且存在一条 coverage_status=='supported' 的读结果，其
    ``file_content.absolute_path`` 与本模块 ``canonical_path(ref['path'])`` 相等、
    且 ``file_content.raw_output`` 的 UTF-8 SHA256 等于 ``ref['sha256']`` 时返回
    True。仅比对观测内容；required_read 的真实版本/来源是否可信仍归 M-B 边界。
    """
    if not isinstance(ref, dict):
        return False
    path, want = ref.get('path'), ref.get('sha256')
    if not isinstance(path, str) or not isinstance(want, str):
        return False
    try:
        expected = canonical_path(path)
    except (OSError, TypeError, ValueError):
        return False
    for row in observed_tool_results or []:
        if not isinstance(row, dict) or row.get('coverage_status') != 'supported':
            continue
        fields = row.get('file_content') or {}
        absolute, raw = fields.get('absolute_path'), fields.get('raw_output')
        if not isinstance(absolute, str) or not isinstance(raw, str):
            continue
        try:
            same = canonical_path(absolute) == expected
        except (OSError, TypeError, ValueError):
            continue
        if same and hashlib.sha256(raw.encode('utf-8')).hexdigest() == want:
            return True
    return False


install_facade_bridge(__name__, (_grok_adapter_parsing,))
