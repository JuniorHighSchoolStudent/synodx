"""Extracted submodule ``grok_adapter_parsing`` from ``grok_adapter.py``."""

import hashlib
import json
from pathlib import Path
from synodx.runtime.discovery.runtime_profiles import (
    canonical_path,
    profile_pin as _profile_pin,
    validate_permissions,
)


OUTPUT_FORMAT = 'streaming-messages-json'


_PERMISSION_MODE = 'dontAsk'


_ALLOWED_TOOLS = frozenset({'Read', 'Glob', 'Grep'})


_TOOL_MAP = {'read_file': 'Read', 'grep': 'Grep', 'list_dir': 'Glob'}


_RESULT_KEYS = ('absolute_path', 'offset', 'total_lines', 'raw_output',
                'content', 'content_concise')


def profile_pin(profile, missing_code):
    """Grok profile 仅接受 adapter=='grok'；pin 形状由 runtime_profiles 定义。"""
    if not isinstance(profile, dict) or profile.get('adapter') != 'grok':
        return None, 'profile_invalid'
    return _profile_pin(profile, missing_code)


def turn_cap_capability():
    """仅参数映射；真实 max-turns 边界须专项实测后才能标 verified。"""
    return 'mapped'


def _rules_text(profile):
    """核 agent_file 真实 SHA 后返回其 UTF-8 文本（供 --rules 实际消费）。"""
    path = profile.get('agent_file')
    expected = profile.get('agent_file_sha256')
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError('agent_file must be an absolute path')
    target = Path(path)
    if not target.is_file():
        raise ValueError('agent_file is not a regular file')
    actual = hashlib.sha256(target.read_bytes()).hexdigest()
    if not isinstance(expected, str) or actual != expected:
        raise ValueError('agent_file sha256 mismatch')
    return target.read_text(encoding='utf-8')


def _native_prefix(profile):
    """native 单文件 CLI 前缀：exe 与 entry 为同一准确规范路径时仅 ``[exe]``。

    只按原 canonical/reparse/path 约束比较两个规范路径；同名 basename、相同 SHA 或
    其它启发都不充当同一路径，也不做自动 fallback。distinct 路径脚本包装保留双前缀。
    """
    executable = profile['executable']
    entry = profile['entry']
    try:
        same = canonical_path(executable) == canonical_path(entry)
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError('executable/entry canonical path required') from exc
    return [executable] if same else [executable, entry]


def command(profile, prompt, session_id):
    """把 grok profile/prompt/session 映射为 argv；只映射，不启动进程。"""
    if not isinstance(prompt, str) or not prompt:
        raise ValueError('prompt must be a non-empty str')
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('session_id must be a non-empty str')
    permissions = validate_permissions(profile)
    if permissions['write_files']:
        raise ValueError('grok adapter cannot express write_files')
    tools = list(profile.get('tools') or [])
    forbidden = [tool for tool in tools if tool not in _ALLOWED_TOOLS]
    if forbidden:
        raise ValueError(
            f'grok tool outside Read/Glob/Grep: {sorted(forbidden)}')
    rules = _rules_text(profile)
    argv = _native_prefix(profile) + [
        '-p', prompt,
        '--model', profile['model'],
        '--session-id', session_id,
        '--output-format', OUTPUT_FORMAT,
        '--permission-mode', _PERMISSION_MODE,
        '--rules', rules,
        '--tools', ','.join(tools),
    ]
    for tool in tools:
        argv += ['--allow', tool]
    max_turns = profile.get('max_turns')
    if max_turns is not None:
        if (isinstance(max_turns, bool) or not isinstance(max_turns, int)
                or max_turns <= 0):
            raise ValueError('max_turns must be a positive integer')
        argv += ['--max-turns', str(max_turns)]
    return argv


def _events(stdout):
    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except ValueError as exc:
            raise ValueError(f'invalid JSONL line: {exc}') from exc
        if not isinstance(event, dict):
            raise ValueError('JSONL line is not a json object')
        yield event


def _result_object(raw):
    if not isinstance(raw, str):
        raise ValueError('result is not a json string')
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError('result is not valid json') from exc
    if not isinstance(value, dict):
        raise ValueError('result is not a json object')
    return value


def _content_kind(value):
    if isinstance(value, str):
        return 'text'
    if (isinstance(value, list) and value
            and all(isinstance(block, dict) and block.get('type') == 'text'
                    for block in value)):
        return 'text_blocks'
    return 'absent' if value is None else 'unknown'


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def _logical(name):
    if not isinstance(name, str):
        return None
    return _TOOL_MAP.get(name, name)


def _target(value):
    if not isinstance(value, dict):
        return None
    for key in ('path', 'file_path', 'target', 'target_file', 'target_directory'):
        item = value.get(key)
        if isinstance(item, str):
            return item
    return None


def _file_content(content):
    """从 read_file 的 tool_result content 解出 FileContent dict；否则 None。"""
    if isinstance(content, dict):
        payload = content
    elif isinstance(content, str):
        try:
            payload = json.loads(content)
        except ValueError:
            return None
    else:
        return None
    if not isinstance(payload, dict) or payload.get('type') != 'ReadFile':
        return None
    fields = payload.get('FileContent')
    return fields if isinstance(fields, dict) else None


def _list_dir_content(content):
    """解析 list_dir 的 ListDir/Content 结果；非此 1.0.50 形状返回 None。"""
    if isinstance(content, dict):
        payload = content
    elif isinstance(content, str):
        try:
            payload = json.loads(content)
        except ValueError:
            return None
    else:
        return None
    if not isinstance(payload, dict) or payload.get('type') != 'ListDir':
        return None
    fields = payload.get('Content')
    return fields if isinstance(fields, dict) else None


def _read_coverage(fields):
    """仅完整、未截断、行数自洽的 ReadFile 才 supported；其余 partial/unknown。

    不做任意文本归一化：行数以 len(raw_output.split('\\n')) 计（CLI1.0.50 含末 LF
    后的空行），与 total_lines 精确比较；CRLF 呈现差异交由上层按版本要素再核，不在此泛化。
    """
    if not isinstance(fields, dict):
        return 'unknown'
    if fields.get('truncated') is True:
        return 'partial'
    absolute = fields.get('absolute_path')
    offset = fields.get('offset')
    total = fields.get('total_lines')
    raw = fields.get('raw_output')
    content = fields.get('content')
    concise = fields.get('content_concise')
    if not isinstance(absolute, str) or not Path(absolute).is_absolute():
        return 'unknown'
    if isinstance(offset, bool) or (offset is not None
                                    and (not isinstance(offset, int)
                                         or offset != 0)):
        return 'partial'
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return 'unknown'
    if not all(isinstance(item, str) for item in (raw, content, concise)):
        return 'unknown'
    if len(raw.split('\n')) != total:
        return 'partial'
    return 'supported'
