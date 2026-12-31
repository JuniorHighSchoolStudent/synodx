"""Persistent capability-evidence store: locked, atomic, corrupt-quarantining."""

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir, write_json

SCHEMA = 'capability-evidence/1'
HOST_SHARED_TIERS = frozenset({
    'declared', 'observed_catalog', 'verified_readonly_invocation',
})
_LOCK_NAME = '.capability-evidence.lock'
_LOCK_TIMEOUT_SEC = 5.0
_LOCK_STALE_SEC = 60.0


class CapabilityEvidenceStoreError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def evidence_store_path(project_root) -> Path:
    return resolve_project_runtime_dir(project_root) / 'capability-evidence.json'


def global_evidence_store_path(home_dir=None) -> Path:
    root = Path(home_dir) if home_dir is not None else Path.home()
    return root / '.synodx' / 'capability-evidence.json'


def use_global_shared_store(project_root) -> bool:
    if resolve_git_common_dir(project_root) is None:
        return False
    base = resolve_project_runtime_dir(project_root)
    return (not (base / 'model-probes.json').is_file()
            and not (base / 'discovered-models.json').is_file())


def _quarantine(path: Path) -> None:
    suffix = f'.corrupt-{int(time.time())}'
    try:
        path.rename(path.parent / (path.name + suffix))
    except OSError:
        pass


def _records_valid(records) -> bool:
    if not isinstance(records, dict):
        return False
    for pool, models in records.items():
        if not isinstance(pool, str) or not pool.strip() or not isinstance(models, dict):
            return False
        for model, tiers in models.items():
            if not isinstance(model, str) or not model.strip() or not isinstance(tiers, dict):
                return False
            for tier, row in tiers.items():
                if not isinstance(tier, str) or not isinstance(row, dict):
                    return False
    return True


def _load_records_file(path: Path) -> dict:
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        _quarantine(path)
        return {}
    if not isinstance(payload, dict) or payload.get('schema') != SCHEMA:
        _quarantine(path)
        return {}
    records = payload.get('records')
    if not _records_valid(records):
        _quarantine(path)
        return {}
    return records


def load_evidence_records(project_root) -> dict:
    """Return the raw nested records; corrupt files are quarantined, not overwritten."""
    return _load_records_file(evidence_store_path(project_root))


def load_global_evidence_records(home_dir=None) -> dict:
    """Return raw host-shared records; corrupt files are quarantined, not overwritten."""
    return _load_records_file(global_evidence_store_path(home_dir))


class _LockFile:
    """Cross-process advisory lock with stale-lock takeover.

    Each acquisition writes a unique owner token into the lock file; release
    only unlinks when the token still matches, so a stale lock taken over by
    a new owner is never deleted by the old holder's exit.
    """

    def __init__(self, path: Path):
        self._path = path
        self._held = False
        self._token = None

    def __enter__(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SEC
        while True:
            try:
                handle = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._takeover_if_stale() or self._wait(deadline):
                    continue
                raise CapabilityEvidenceStoreError('evidence_store_lock_busy')
            self._token = _owner_token()
            os.write(handle, self._token.encode('utf-8'))
            os.close(handle)
            self._held = True
            return self

    def _wait(self, deadline) -> bool:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
        return True

    def _takeover_if_stale(self) -> bool:
        stale_token = _read_lock_token(self._path)
        if stale_token is None:
            return False
        try:
            age = time.time() - self._path.stat().st_mtime
        except OSError:
            return False
        if age <= _LOCK_STALE_SEC:
            return False
        if _read_lock_token(self._path) != stale_token:
            return False
        try:
            self._path.unlink()
        except OSError:
            return False
        return True

    def _still_owned(self) -> bool:
        try:
            return self._path.read_text(encoding='utf-8') == self._token
        except OSError:
            return False

    def __exit__(self, *_exc):
        if self._held:
            try:
                if self._still_owned():
                    self._path.unlink()
            except OSError:
                pass
            self._held = False
        return False


def _owner_token() -> str:
    return f'{os.getpid()}-{time.monotonic_ns()}-{os.urandom(4).hex()}'


def _read_lock_token(path: Path) -> str | None:
    try:
        return path.read_text(encoding='utf-8')
    except OSError:
        return None


def _update_records_file(path: Path, mutate) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LockFile(path.parent / _LOCK_NAME):
        records = json.loads(json.dumps(_load_records_file(path)))
        updated = mutate(records)
        if not _records_valid(updated):
            raise CapabilityEvidenceStoreError('evidence_records_invalid')
        write_json(path, {'schema': SCHEMA, 'records': updated})
        return updated


def update_evidence_records(project_root, mutate) -> dict:
    """Read-modify-write under the lock; ``mutate(records)`` returns new records."""
    return _update_records_file(evidence_store_path(project_root), mutate)


def update_global_evidence_records(mutate, *, home_dir=None) -> dict:
    """Read-modify-write the global store under its lock."""
    return _update_records_file(global_evidence_store_path(home_dir), mutate)


_TIMEOUT_OUTCOME_CODES = frozenset({
    'executor_timeout', 'executor_idle_timeout', 'wall_timeout', 'idle_timeout', 'timeout',
})
_BENIGN_STALL_TOKENS = frozenset({'', 'none', 'exit', 'exited', 'completed'})
_NON_FILE_EXT_RE = r'(?:com|net|edu|gov|mil|int|arpa|internal|localhost|error|fault|status|exception|code)'
_NON_FILE_NAME_RE = r'(?:https?|wss?|status|http[_ -]?status|status[_ -]?code|error|error[_ -]?code|http[_ -]?error|err|code|fault|fault[_ -]?kind|exit|exit[_ -]?code|rc|localhost)'
_BAD_PATH_TAIL_RE = r'(?<!\s)(?<!\sstatus)(?<!\serror)(?<!\scode)(?<!\sstatus_code)(?<!\serror_code)(?<!\shttp_status)(?<!\shttp)(?<!\sport)(?<!\sfault)(?<!\sexit)'
_LOG_TS_HEAD_RE = r'(?:(?:[\[\(]?(?:INFO|WARN(?:ING)?|ERROR|ERR|DEBUG|TRACE|FATAL|CRITICAL)[\]\)]?:?\s+)?(?:[0-9]{4}[/-][0-9]{1,2}[/-][0-9]{1,2}[T\s]+)?(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b)'
_NUMBERED_SOURCE_LINE_RE = re.compile(
    rf'^\s*(?!{_LOG_TS_HEAD_RE})(?!https?://)(?!HTTP/\d(?:\.\d)?\s+[1-5]\d{{2}}\b)(?!(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+(?:https?://|/))'
    rf'(?:(?:(?:[A-Za-z]:[\\/]|[\\/])(?:[^\\/:*?"<>|\r\n]+[\\/])*|(?:[^\\/:*?"<>|\r\n]+[\\/])+)[^\\/:*?"<>|\r\n]+{_BAD_PATH_TAIL_RE}:\d+(?::\d+)?(?::|\s*$)'
    rf'|[^\\/:*?"<>|\r\n]*\.(?!(?:{_NON_FILE_EXT_RE}):)[A-Za-z][A-Za-z0-9_+-]{{0,15}}:\d+(?::\d+)?(?::|\s*$)'
    rf'|(?!(?:{_NON_FILE_NAME_RE})\s*:)[A-Za-z_][A-Za-z0-9_ -]{{0,63}}{_BAD_PATH_TAIL_RE}:\d+(?::\d+)?(?::|\s*$)|(?![0-9]{{1,2}}:[0-9]{{2}}\b)\d+:(?![0-9a-fA-F]*:))\s*', re.IGNORECASE)
_DIRECT_HTTP_LABEL_LINE_RE = re.compile(r'^\s*(?:401|402|403)\s*:\s*(?:unauthorized|forbidden|payment\s+required)\b', re.IGNORECASE)
_LEADING_HTTP_CODE_RE = re.compile(r'^\s*(?:401|402|403)\s*:\s*(.+)$')
_PY_ELEM_RE = r"""(?:['"][^'"\r\n]+['"]|-?\d+(?:\.\d+)?|True|False|None|\*\w+)"""
_TRAIL_COMMENT_RE = r'(?:\s*#.*)?'
_HEARTBEAT_LINE_RE = re.compile(r'^\s*\[acp-exec\]\s+active\s+elapsed=.*$')
_QUOTED_LITERAL_LIST_LINE_RE = re.compile(
    rf"""^\s*[+-]?\s*(?:[\(\[\{{]\s*(?={_PY_ELEM_RE}*(?:\s*,\s*{_PY_ELEM_RE})*['"]){_PY_ELEM_RE}(?:\s*,\s*{_PY_ELEM_RE})*\s*,?\s*[\)\]\}}]\s*,?|['"][^'"\r\n]+['"](?:(?:\s*,\s*{_PY_ELEM_RE})+\s*,?|\s*,)|['"][^'"\r\n]+['"]\s*:\s*{_PY_ELEM_RE}\s*,?){_TRAIL_COMMENT_RE}\s*$""")
_CODE_LINE_RES = (
    _HEARTBEAT_LINE_RE, _QUOTED_LITERAL_LIST_LINE_RE,
    re.compile(rf"""^(?:[ \t]+|[+-]\s*)['"][^'"\r\n]+['"]\s*,?{_TRAIL_COMMENT_RE}\s*$"""),
    re.compile(r"""^\s*[+-]?\s*[A-Za-z_][\w., ]*(?:\s*:\s*[A-Za-z_][\w., \[\]|'"?]*)?\s*=\s*(?:['"][^'"]+['"]|(?:(?:frozenset|set|tuple|list|dict|re\.compile)\s*)?[\(\[\{].*)"""),
    re.compile(r'^\s*(?:\+\+\+|---|@@|[+-](?:\s|[A-Za-z_"\'#]))'),
    re.compile(r'^\s*(?:#|//)(?:\s.*|$)'),
    re.compile(r"""^\s*(?:if|elif|while|assert|return|raise|case|def|class|in|not\s+in)\b.*['"][^'"]+['"]"""),
    re.compile(r"""^\s*(?:frozenset|set|tuple|list|dict)\s*[\(\[\{].*['"][^'"]+['"]"""),
)
_CODEX_TOOL_OUTPUT_START_RE = re.compile(
    r'^\s*(?:\[[^\]]+\]\s*)?(?:exec\s+.+\s+in\s+\S+|.+\s+(?:succeeded|exited\s+-?\d+)\s+in\s+\d+(?:\.\d+)?m?s:\s*)$', re.IGNORECASE)
_CODEX_EXEC_CMD_LINE_RE = re.compile(r'^\s*(?:\[[^\]]+\]\s*)?exec\s+.+\s+in\s+\S+\s*$', re.IGNORECASE)
_CODEX_SECTION_END_RE = re.compile(
    r'^\s*(?:\[\d{4}-\d{2}-\d{2}[^\]]*\]\s*(?:thinking|codex|user|assistant|exec|tokens\s+used|ERROR|Error|FATAL|Fatal)\b|(?:thinking|codex|tokens\s+used)\s*$|(?:\[[^\]]+\]\s*)?(?:ERROR|Error|FATAL|Fatal|CRITICAL)\b[:\s]|HTTP/\d(?:\.\d)?\s+[45]\d{2}\b)')
_CODEX_THINKING_START_RE = re.compile(r'^\s*(?:\[\d{4}-\d{2}-\d{2}[^\]]*\]\s*)?thinking\s*$', re.IGNORECASE)
_INLINE_BACKTICK_RE = re.compile(r'`[^`\r\n]+`')


def is_timeout_killed_outcome(outcome: Mapping | None) -> bool:
    """Return True when the executor run terminated due to watchdog timeout/idle/tree-kill."""
    if not isinstance(outcome, Mapping):
        return False
    if outcome.get('timed_out') is True or outcome.get('killed_tree') is True:
        return True
    if str(outcome.get('stall_reason') or '').strip().lower() not in _BENIGN_STALL_TOKENS:
        return True
    return any(str(outcome.get(f) or '').strip().lower() in _TIMEOUT_OUTCOME_CODES for f in ('error_code', 'fault_kind'))


def is_sanitized_noise_line(line: str, auto_hard_tokens: Sequence[str]) -> bool:
    if any(rx.match(line) is not None for rx in _CODE_LINE_RES):
        return True
    if _NUMBERED_SOURCE_LINE_RE.match(line) is not None:
        m = _LEADING_HTTP_CODE_RE.match(line)
        if m is None or any(rx.match(m.group(1)) is not None for rx in _CODE_LINE_RES):
            return True
        lowered = m.group(1).lower()
        return not (_DIRECT_HTTP_LABEL_LINE_RE.match(line) is not None or any(tok in lowered for tok in auto_hard_tokens))
    return False


def strip_stderr_tool_echo_blocks(stderr: str) -> str:
    if not stderr:
        return ''
    kept, in_fence, in_tool_echo, in_thinking = [], False, False, False
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped.startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if (in_tool_echo or in_thinking) and _CODEX_SECTION_END_RE.match(line) is not None:
            in_tool_echo = in_thinking = False
        if _CODEX_THINKING_START_RE.match(line) is not None:
            in_thinking, in_tool_echo = True, False
            continue
        if _CODEX_EXEC_CMD_LINE_RE.match(line) is not None:
            continue
        if _CODEX_TOOL_OUTPUT_START_RE.match(line) is not None:
            in_tool_echo = True
            continue
        if in_tool_echo:
            continue
        if in_thinking or ('`' in line and not (stripped.startswith('{') and stripped.endswith('}'))):
            line = _INLINE_BACKTICK_RE.sub(' ', line)
        kept.append(line)
    return '\n'.join(kept)


def sanitize_stderr_text(stderr: str, auto_hard_tokens: Sequence[str]) -> str:
    return '\n'.join(line for line in strip_stderr_tool_echo_blocks(stderr).splitlines()
                     if not is_sanitized_noise_line(line, auto_hard_tokens))


_VALID_TOOL_ACCESS = frozenset({'none', 'readonly_repo', 'legacy_unspecified', 'not_applicable'})
_VALID_SENSITIVE_ISOLATION = frozenset({'enforced', 'unverified_host_user', 'not_applicable'})


def _optional_fingerprint(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError('executor_fingerprint_invalid')
    return value.strip()


def _optional_choice(value, allowed: frozenset, error_code: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() not in allowed:
        raise ValueError(error_code)
    return value.strip()


def _validate_record_metadata(executor_fingerprint, evidence_origin,
                              last_invoked_at, verified_tool_access=None,
                              verified_sensitive_read_isolation=None):
    fingerprint = _optional_fingerprint(executor_fingerprint)
    if evidence_origin not in (None, 'probe', 'real_invocation'):
        raise ValueError('evidence_origin_invalid')
    if last_invoked_at is not None and type(last_invoked_at) is not int:
        raise ValueError('last_invoked_at_invalid')
    tool_access = _optional_choice(
        verified_tool_access, _VALID_TOOL_ACCESS, 'verified_tool_access_invalid')
    isolation = _optional_choice(
        verified_sensitive_read_isolation, _VALID_SENSITIVE_ISOLATION,
        'verified_sensitive_read_isolation_invalid')
    return fingerprint, tool_access, isolation


def _fingerprint_mismatched(row, expected_fp) -> bool:
    require_present, req_tool, req_sri = False, None, None
    if isinstance(expected_fp, Mapping):
        require_present = bool(expected_fp.get('require_present'))
        req_tool = expected_fp.get('required_tool_access')
        req_sri = expected_fp.get('required_sensitive_isolation')
        expected_fp = expected_fp.get('fingerprint')
    if not isinstance(row, Mapping):
        return False
    if isinstance(expected_fp, str) and expected_fp.strip():
        actual = row.get('executor_fingerprint')
        if not isinstance(actual, str) or not actual.strip():
            if require_present:
                return True
        elif actual.strip() != expected_fp.strip():
            return True
    if isinstance(req_tool, str) and req_tool and row.get('verified_tool_access') != req_tool:
        return True
    if (isinstance(req_sri, str) and req_sri
            and row.get('verified_sensitive_read_isolation') != req_sri):
        return True
    return False


def _expected_fingerprint_for(expected_fingerprints, pool: str, model: str, tier: str):
    if not isinstance(expected_fingerprints, Mapping):
        return None
    for key in ((pool, model, tier), (pool, model), f'{pool}:{model}', f'{pool}/{model}', model):
        if key in expected_fingerprints:
            return expected_fingerprints[key]
    nested = expected_fingerprints.get(pool)
    return nested[model] if isinstance(nested, Mapping) and model in nested else None


def evidence_fingerprint_changed(row: Mapping | None, expected_fp) -> bool:
    """True only when both row and expected fingerprints are non-empty and differ."""
    if not isinstance(row, Mapping):
        return False
    raw_expected = (expected_fp.get('fingerprint')
                    if isinstance(expected_fp, Mapping) else expected_fp)
    expected = raw_expected.strip() if isinstance(raw_expected, str) else ''
    raw_actual = row.get('executor_fingerprint')
    actual = raw_actual.strip() if isinstance(raw_actual, str) else ''
    return bool(expected and actual and actual != expected)


READONLY_MEDIATION_META_KEYS = (
    'verified_readonly_fs_mediation',
    'verified_adapter_version',
    'verified_mediation_mechanism',
    'verified_adapter_artifact_sha256',
    'verified_readonly_fs_mediation_recorded_at',
    'verified_readonly_fs_mediation_expires_at',
)


def strip_readonly_mediation_meta(row: Mapping) -> dict:
    """Return a copy of `row` with all 6 project-local mediation proof keys stripped."""
    return {k: v for k, v in row.items() if k not in READONLY_MEDIATION_META_KEYS}


def _row_probe_watermark(row) -> int | None:
    if not isinstance(row, Mapping):
        return None
    cands = [val for key in ('last_probe_recorded_at', 'stale_marked_at')
             if type(val := row.get(key)) is int]
    if row.get('evidence_origin') != 'real_invocation':
        rec = row.get('recorded_at')
        if type(rec) is int:
            cands.append(rec)
    return max(cands) if cands else None
