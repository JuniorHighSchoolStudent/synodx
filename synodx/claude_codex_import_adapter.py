"""Claude Code 与 Codex 只读导入源适配器（Layer 1）：仅取白名单元数据，绝不读正文。
Claude 读 ``~/.claude/projects`` 下 ``.jsonl`` 前 20 行；Codex 读 ``session_index.jsonl``
与 ``sessions`` 下首行 ``session_meta.payload`` 白名单键。敏感路径、符号链接越界与时间戳
判定统一复用 ``import_source_adapter`` 原语（SSOT），命中项只记入 ``excluded_entries``
绝不打开；注册只经回调注入，不硬依赖外层注册表。
"""
import inspect, json, os, time
from pathlib import Path

from synodx.import_source_adapter import (
    get_import_source_adapter,
    is_sensitive_relative_path,
    is_within_recent_days,
    is_within_root_no_symlink_escape,
    parse_timestamp,
    resolve_canonical_repo_identity,
)

CLAUDE_SOURCE_ID, CODEX_SOURCE_ID = 'claude-code', 'codex'
CLAUDE_FORMAT_FINGERPRINT, CODEX_FORMAT_FINGERPRINT = (
    'claude-jsonl-meta/1', 'codex-session-meta/1')
NATIVE_RESUME_STRATEGY = 'native_argv'

_CLAUDE_META_KEYS = ('sessionId', 'cwd', 'timestamp', 'version', 'gitBranch', 'slug')
_CODEX_META_KEYS = ('session_id', 'id', 'timestamp', 'cwd', 'cli_version', 'git')

def _repo_identity(project_root, cache):
    """复用共享仓库身份解析（含 worktree_root），按项目根缓存。"""
    if not project_root:
        return resolve_canonical_repo_identity(None)
    key = os.path.normcase(str(project_root))
    if key not in cache:
        cache[key] = resolve_canonical_repo_identity(Path(str(project_root)).expanduser())
    return cache[key]

def _walk_files(source_root, subdirs, excluded):
    """仅列举源根与白名单子目录内文件；不打开内容、不跟随符号链接。"""
    files = []
    def take(path):
        rel = path.relative_to(source_root).as_posix()
        if is_sensitive_relative_path(rel):
            excluded.append({'path': rel, 'status': 'excluded_sensitive'})
        elif is_within_root_no_symlink_escape(source_root, path):
            files.append((path, rel))
        else:
            excluded.append({'path': rel, 'status': 'excluded_symlink_escape'})
    for entry in sorted(source_root.iterdir()):
        if entry.is_file() or entry.is_symlink():
            take(entry)
    for sub in subdirs:
        base = source_root / sub
        if not base.is_dir():
            continue
        if not is_within_root_no_symlink_escape(source_root, base):
            excluded.append({'path': sub, 'status': 'excluded_symlink_escape'})
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            for name in dirnames:
                link = Path(dirpath) / name
                if not is_within_root_no_symlink_escape(source_root, link):
                    excluded.append({'path': link.relative_to(source_root).as_posix(),
                                     'status': 'excluded_symlink_escape'})
            for name in sorted(filenames):
                take(Path(dirpath) / name)
    return files

def _iter_jsonl(path, limit, errors):
    """逐行解析 JSONL（最多 limit 行）；空行跳过，坏行/读失败转错误码。"""
    try:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            for _, line in zip(range(limit), handle):
                if not line.strip():
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    errors.append('invalid_jsonl_line')
    except OSError as exc:
        errors.append(f'read_error:{exc.__class__.__name__}')

def _session_record(source_id, session_id, project_root, transcript_path, updated_at,
                    fingerprint, resume_argv, cache, now_ts, days):
    """构造统一 session 指针；字段集中于元数据，不含任何对话正文。"""
    identity = _repo_identity(project_root, cache)
    return {'source_id': source_id, 'session_id': session_id,
            'project_root': project_root, 'canonical_root': identity['canonical_root'],
            'git_common_dir': identity['git_common_dir'],
            'worktree_root': identity['worktree_root'],
            'pointer_status': identity['pointer_status'],
            'transcript_path': transcript_path, 'updated_at': updated_at,
            'default_selected': is_within_recent_days(
                updated_at, now_ts=now_ts, recent_days=days),
            'resume_strategy': NATIVE_RESUME_STRATEGY,
            'resume_argv': list(resume_argv), 'format_fingerprint': fingerprint}

def _recency_key(updated_at):
    """以共享时间戳解析结果排序；无法解析按最旧处理。"""
    return parse_timestamp(updated_at) or 0.0

def _aggregate_projects(sessions, source_id):
    """按项目根汇总会话指针；近端任一会话选中即默认选中该项目。"""
    grouped = {}
    for session in sessions:
        if session['project_root']:
            grouped.setdefault(session['project_root'], []).append(session)
    projects = []
    for root, items in grouped.items():
        latest = max(items, key=lambda item: _recency_key(item['updated_at']))
        first = items[0]
        projects.append({'project_root': root, 'canonical_root': first['canonical_root'],
                         'git_common_dir': first['git_common_dir'],
                         'pointer_status': first['pointer_status'],
                         'latest_updated_at': latest['updated_at'],
                         'session_count': len(items), 'source_id': source_id,
                         'default_selected': any(i['default_selected'] for i in items)})
    return sorted(projects, reverse=True,
                  key=lambda item: _recency_key(item['latest_updated_at']))

def _begin_scan(home_dir, root_name, source_id, fingerprint, subdir, allowlist):
    """初始化结果并列举白名单文件；源目录缺失时 capability_state=not_detected。"""
    root = home_dir / root_name
    result = {'source_id': source_id, 'capability_state': 'supported',
              'source_root': str(root), 'format_fingerprint': fingerprint,
              'cli_version': None, 'excluded_entries': [], 'projects': [],
              'sessions': [], 'parse_errors': [],
              'allowlist_paths': [name for name in allowlist if (root / name).exists()]}
    if not root.is_dir():
        result['capability_state'] = 'not_detected'
        return result, []
    return result, _walk_files(root, (subdir,), result['excluded_entries'])

def _collect_sessions(result, files, subdir, extract, now_ts, days):
    """逐个白名单 JSONL 调用 extractor，收集 session/版本/解析错误。"""
    cache, versions = {}, []
    for path, rel in files:
        if not (rel.startswith(subdir + '/') and path.name.endswith('.jsonl')):
            continue
        session, version, errors = extract(path, cache, now_ts, days)
        result['parse_errors'].extend({'path': rel, 'error': e} for e in errors)
        if version:
            versions.append(version)
        if session:
            result['sessions'].append(session)
    return cache, versions

def _claude_session(path, cache, now_ts, days):
    """从单个 Claude JSONL 提取白名单元数据；缺 sessionId 时记错误并跳过。"""
    merged, errors = {}, []
    for record in _iter_jsonl(path, 20, errors):
        if not isinstance(record, dict):
            errors.append('non_object_jsonl_line')
            continue
        merged.update({key: record[key] for key in _CLAUDE_META_KEYS
                       if key in record and key not in merged})
    session_id = merged.get('sessionId')
    if not session_id:
        return None, merged.get('version'), errors or ['missing_session_id']
    argv = ['claude', '-p', '--resume', session_id]
    return _session_record(CLAUDE_SOURCE_ID, session_id, merged.get('cwd'), str(path),
                           merged.get('timestamp'), CLAUDE_FORMAT_FINGERPRINT, argv,
                           cache, now_ts, days), merged.get('version'), errors

def _codex_index(files, parse_errors):
    """读取 session_index.jsonl 的 id/updated_at 白名单键；坏行记错误。"""
    mapping = {}
    for path, rel in files:
        if rel == 'session_index.jsonl':
            for record in _iter_jsonl(path, 10 ** 9, parse_errors):
                if isinstance(record, dict) and record.get('id'):
                    mapping[str(record['id'])] = {'updated_at': record.get('updated_at')}
    return mapping

def _codex_session(path, cache, now_ts, days, index=None):
    """从 Codex sessions 首行取 session_meta.payload 白名单键。"""
    errors = []
    records = list(_iter_jsonl(path, 1, errors))
    record = records[0] if records else {}
    payload = record.get('payload') if isinstance(record, dict) else None
    if not isinstance(payload, dict) or record.get('type') != 'session_meta':
        return None, None, errors + ['missing_session_meta']
    meta = {key: payload[key] for key in _CODEX_META_KEYS if key in payload}
    session_id = meta.get('session_id') or meta.get('id')
    if not session_id:
        return None, meta.get('cli_version'), errors
    updated_at = (index or {}).get(str(session_id), {}).get('updated_at') or meta.get('timestamp')
    argv = ['codex', 'exec', 'resume', str(session_id)]
    return _session_record(CODEX_SOURCE_ID, str(session_id), meta.get('cwd'), str(path),
                           updated_at, CODEX_FORMAT_FINGERPRINT, argv,
                           cache, now_ts, days), meta.get('cli_version'), errors

def _scan_claude(home_dir, recent_days, now_ts):
    """扫描 ~/.claude/projects 白名单 JSONL 元数据。"""
    result, files = _begin_scan(home_dir, '.claude', CLAUDE_SOURCE_ID,
                                CLAUDE_FORMAT_FINGERPRINT, 'projects', ['projects'])
    if result['capability_state'] != 'supported':
        return result
    cache, versions = _collect_sessions(result, files, 'projects', _claude_session,
                                        now_ts, recent_days)
    result['projects'] = _aggregate_projects(result['sessions'], CLAUDE_SOURCE_ID)
    result['cli_version'] = max(set(versions), key=versions.count) if versions else None
    return result

def _scan_codex(home_dir, recent_days, now_ts):
    """扫描 ~/.codex 索引与 sessions 首行元数据；禁止读取 sqlite/config/auth。"""
    result, files = _begin_scan(home_dir, '.codex', CODEX_SOURCE_ID,
                                CODEX_FORMAT_FINGERPRINT, 'sessions',
                                ['session_index.jsonl', 'sessions'])
    if result['capability_state'] != 'supported':
        return result
    index_errors = []
    index = _codex_index(files, index_errors)
    result['parse_errors'].extend({'path': 'session_index.jsonl', 'error': e}
                                  for e in index_errors)
    extract = lambda path, cache, now, days: _codex_session(path, cache, now, days, index)
    cache, versions = _collect_sessions(result, files, 'sessions', extract,
                                        now_ts, recent_days)
    seen = {session['session_id'] for session in result['sessions']}
    for session_id, info in sorted(index.items()):
        if session_id not in seen:
            argv = ['codex', 'exec', 'resume', session_id]
            result['sessions'].append(_session_record(
                CODEX_SOURCE_ID, session_id, None, None, info.get('updated_at'),
                CODEX_FORMAT_FINGERPRINT, argv, cache, now_ts, recent_days))
    result['projects'] = _aggregate_projects(result['sessions'], CODEX_SOURCE_ID)
    result['cli_version'] = max(set(versions), key=versions.count) if versions else None
    return result

class ClaudeCodeImportAdapter:
    """Claude Code 只读适配器：projects JSONL 白名单元数据 + 原生 argv resume。"""
    source_id = CLAUDE_SOURCE_ID
    format_fingerprint = CLAUDE_FORMAT_FINGERPRINT
    resume_strategy = NATIVE_RESUME_STRATEGY

    def allowlist_spec(self, home_dir):
        """扫描前快照所需的只读白名单根与相对路径。"""
        return (Path(home_dir) / '.claude', ('projects',))

    def scan(self, home_dir, *, recent_days=30, now_ts=None):
        """扫描宿主 ~/.claude；缺目录诚实 not_detected，不异常回退。"""
        now = time.time() if now_ts is None else now_ts
        return _scan_claude(Path(home_dir), recent_days, now)

class CodexImportAdapter:
    """Codex 只读适配器：session_meta 白名单 + 原生 argv resume。"""
    source_id = CODEX_SOURCE_ID
    format_fingerprint = CODEX_FORMAT_FINGERPRINT
    resume_strategy = NATIVE_RESUME_STRATEGY

    def allowlist_spec(self, home_dir):
        """扫描前快照所需的只读白名单根与相对路径。"""
        return (Path(home_dir) / '.codex', ('session_index.jsonl', 'sessions'))

    def scan(self, home_dir, *, recent_days=30, now_ts=None):
        """扫描宿主 ~/.codex；缺目录诚实 not_detected，不异常回退。"""
        now = time.time() if now_ts is None else now_ts
        return _scan_codex(Path(home_dir), recent_days, now)

def _accepts_overwrite(register_fn):
    """判断注册回调是否接受 overwrite 关键字。"""
    try:
        parameters = inspect.signature(register_fn).parameters
    except (TypeError, ValueError):
        return False
    return 'overwrite' in parameters or any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())

def register_builtin_import_adapters(register_fn, *, overwrite=False):
    """经回调注册内置适配器；默认不覆盖已注册的自定义适配器。"""
    builtins = ((CLAUDE_SOURCE_ID, ClaudeCodeImportAdapter()),
                (CODEX_SOURCE_ID, CodexImportAdapter()))
    supports_overwrite = _accepts_overwrite(register_fn)
    for source_id, adapter in builtins:
        if supports_overwrite:
            register_fn(source_id, adapter, overwrite=overwrite)
        elif overwrite or get_import_source_adapter(source_id) is None:
            register_fn(source_id, adapter)
