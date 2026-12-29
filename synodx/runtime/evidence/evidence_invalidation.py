"""Extracted submodule ``evidence_invalidation`` from ``capability_evidence_ledger.py``."""

import json, re
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.evidence_ledger_core import mark_stale

_LAUNCH_ERROR_CODE, _HTTP_STATUS_CODES = 'executor_launch_failed', ('401', '402', '403')
_RETRYABLE_FAULT_EXEMPTIONS = frozenset({'capacity_exhausted', 'rate_limited', 'idle_timeout', 'wall_timeout',
                                        'timeout', 'process_exited', 'transport_closed', 'executor_timeout', 'executor_idle_timeout'})
_QUOTA_TEXT_TOKENS = frozenset({'quota exceeded', 'quota_exceeded', 'insufficient_quota', 'payment required', 'payment_required',
                                'credit balance is too low', 'insufficient balance', 'insufficient_balance', 'insufficient credits',
                                'insufficient_credits', 'out of credits', 'out_of_credits', 'billing hard limit',
                                'billing_hard_limit_reached', 'account in arrears', 'account_in_arrears', 'billing_past_due'})
_HARD_GLOBAL_FAULT_TOKENS = (
    'auth_required', 'authentication failed', 'authentication error', 'auth failed', 'auth_failed', 'auth error',
    'unauthorized', 'unauthenticated', 'not logged in', 'login required', 'invalid api key', 'invalid_api_key',
    'expired token', 'invalid token', 'launch_failed', 'executor_launch_failed', 'model not found', 'model_not_found',
    'model_unsupported', 'unknown model', 'unknown_model', 'invalid model', 'invalid_model', *_QUOTA_TEXT_TOKENS,
    'account suspended', 'readonly_probe_workspace_mutated', 'exit_3', *_HTTP_STATUS_CODES)
_HARD_GLOBAL_FAULT_TEXT_TOKENS = tuple(t for t in _HARD_GLOBAL_FAULT_TOKENS if t not in _HTTP_STATUS_CODES)
_PERMANENT_HARD_TEXT_TOKENS = tuple(t for t in _HARD_GLOBAL_FAULT_TEXT_TOKENS if t not in _QUOTA_TEXT_TOKENS)
_AUTO_HARD_OUTCOME_CODE_TOKENS = tuple(t for t in _HARD_GLOBAL_FAULT_TEXT_TOKENS if t != 'exit_3')
_EXIT_3_RE, _FAULT_REASON_PREFIX_RE = re.compile(r'(?<!\w)exit_3(?!\w)', re.IGNORECASE), re.compile(r'^(?:failure|probe_violation):', re.IGNORECASE)
_NON_FILE_EXT_RE = r'(?:com|net|edu|gov|mil|int|arpa|internal|localhost|error|fault|status|exception|code)'
_NON_FILE_NAME_RE = r'(?:https?|wss?|status|http[_ -]?status|status[_ -]?code|error|error[_ -]?code|http[_ -]?error|err|code|fault|fault[_ -]?kind|exit|exit[_ -]?code|rc|localhost)'
_BAD_PATH_TAIL_RE = r'(?<!\s)(?<!\sstatus)(?<!\serror)(?<!\scode)(?<!\sstatus_code)(?<!\serror_code)(?<!\shttp_status)(?<!\shttp)(?<!\sport)(?<!\sfault)(?<!\sexit)'
_LOG_TS_HEAD_RE = r'(?:(?:[\[\(]?(?:INFO|WARN(?:ING)?|ERROR|ERR|DEBUG|TRACE|FATAL|CRITICAL)[\]\)]?:?\s+)?(?:[0-9]{4}[/-][0-9]{1,2}[/-][0-9]{1,2}[T\s]+)?(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b)'
_NUMBERED_SOURCE_LINE_RE = re.compile(
    rf'^\s*(?!{_LOG_TS_HEAD_RE})(?!https?://)(?!HTTP/\d(?:\.\d)?\s+[1-5]\d{{2}}\b)(?!(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+(?:https?://|/))'
    rf'(?:(?:(?:[A-Za-z]:[\\/]|[\\/])(?:[^\\/:*?"<>|\r\n]+[\\/])*|(?:[^\\/:*?"<>|\r\n]+[\\/])+)[^\\/:*?"<>|\r\n]+{_BAD_PATH_TAIL_RE}:\d+(?::\d+)?(?::|\s*$)'
    rf'|[^\\/:*?"<>|\r\n]*\.(?!(?:{_NON_FILE_EXT_RE}):)[A-Za-z][A-Za-z0-9_+-]{{0,15}}:\d+(?::\d+)?(?::|\s*$)'
    rf'|(?!(?:{_NON_FILE_NAME_RE})\s*:)[A-Za-z_][A-Za-z0-9_ -]{{0,63}}{_BAD_PATH_TAIL_RE}:\d+(?::\d+)?(?::|\s*$)|(?![0-9]{{1,2}}:[0-9]{{2}}\b)\d+:(?![0-9a-fA-F]*:))\s*', re.IGNORECASE)
_DIRECT_HTTP_LABEL_LINE_RE, _LEADING_HTTP_CODE_RE = re.compile(r'^\s*(?:401|402|403)\s*:\s*(?:unauthorized|forbidden|payment\s+required)\b', re.IGNORECASE), re.compile(r'^\s*(?:401|402|403)\s*:\s*(.+)$')
_PY_ELEM_RE = r"""(?:['"][^'"\r\n]+['"]|-?\d+(?:\.\d+)?|True|False|None|\*\w+)"""
_HEARTBEAT_LINE_RE, _QUOTED_LITERAL_LIST_LINE_RE = re.compile(r'^\s*\[acp-exec\]\s+active\s+elapsed=.*$'), re.compile(
    rf"""^\s*[+-]?\s*(?:[\(\[\{{]\s*(?={_PY_ELEM_RE}*(?:\s*,\s*{_PY_ELEM_RE})*['"]){_PY_ELEM_RE}(?:\s*,\s*{_PY_ELEM_RE})*\s*,?\s*[\)\]\}}]\s*,?|['"][^'"\r\n]+['"](?:(?:\s*,\s*{_PY_ELEM_RE})+\s*,?|\s*,?)|'[^'\r\n]+'\s*:\s*{_PY_ELEM_RE}\s*,?)\s*$""")
_CODE_LINE_RES = (
    _HEARTBEAT_LINE_RE, _QUOTED_LITERAL_LIST_LINE_RE,
    re.compile(r'^\s*(?:\+\+\+|---|@@|[+-](?:\s|[A-Za-z_"\'#]))'), re.compile(r"""^\s*[+-]?\s*[A-Za-z_][\w., ]*\s*=\s*(?:['"][^'"]+['"]|(?:(?:frozenset|set|tuple|list|dict|re\.compile)\s*)?[\(\[\{].*['"])"""),
    re.compile(r"""^\s*(?:if|elif|while|assert|return|raise|case|def|class)\b.*['"][^'"]+['"]"""))
_HTTP_STATUS_LABELS = {'401': 'unauthorized|forbidden', '402': r'payment\s+required', '403': 'unauthorized|forbidden'}
_HTTP_STATUS_PATTERNS = {
    code: re.compile(rf'(?:\bHTTP/\S*\s+{code}\b|\b(?:http|http[_ -]?status|status(?:[_ -]?code)?|error(?:[_ -]?code)?|http[_ -]?error|code)[\'"]?\s*(?:[:=#]\s*|\s+)[\'"]?{code}\b'
                     rf'|\b{code}\s*(?:[:=-]\s*)?(?:{label})\b)', re.IGNORECASE)
    for code, label in _HTTP_STATUS_LABELS.items()}

def _effective_semantic_state(outcome: Mapping, semantic_state: str | None) -> str | None:
    if semantic_state is not None:
        return semantic_state
    return ('semantic_error' if (eff_sem := outcome.get('semantic_state')) is None and outcome.get('error_code') in (
        'empty_reply', 'stream_json_error_result', 'stream_json_missing_result', 'json_response_error_result') else eff_sem)

def _is_sanitized_noise_line(line: str) -> bool:
    if any(rx.match(line) is not None for rx in _CODE_LINE_RES):
        return True
    if _NUMBERED_SOURCE_LINE_RE.match(line) is not None:
        if (m := _LEADING_HTTP_CODE_RE.match(line)) is None or any(rx.match(m.group(1)) is not None for rx in _CODE_LINE_RES):
            return True
        return not (_DIRECT_HTTP_LABEL_LINE_RE.match(line) is not None or any(tok in m.group(1).lower() for tok in _AUTO_HARD_OUTCOME_CODE_TOKENS))
    return False

def _sanitize_stderr_for_matching(stderr: str) -> str:
    return '\n'.join(line for line in stderr.splitlines() if not _is_sanitized_noise_line(line))
def _stderr_pattern_matched(cleaned: str, pattern: str, case_insensitive: bool) -> bool:
    if (http_re := _HTTP_STATUS_PATTERNS.get(pattern.strip())) is not None:
        return http_re.search(cleaned) is not None
    return (_EXIT_3_RE.search(cleaned) is not None) if pattern.strip().lower() == 'exit_3' else (pattern.lower() in cleaned.lower() if case_insensitive else pattern in cleaned)

def is_hard_global_fault_reason(text: str | None, *, ignore_quota: bool = False) -> bool:
    """Classify persisted or bare failure reasons against the unified hard-fault SSOT."""
    if not isinstance(text, str) or not (cleaned := _FAULT_REASON_PREFIX_RE.sub('', text.strip(), count=1).strip()):
        return False
    if ignore_quota:
        for token in _QUOTA_TEXT_TOKENS:
            cleaned = re.sub(re.escape(token), ' ', cleaned, flags=re.IGNORECASE)
        if not (cleaned := cleaned.strip()):
            return False
    if (lowered := cleaned.lower()) in _HTTP_STATUS_CODES:
        return not (ignore_quota and lowered == '402')
    if any(token in lowered for token in _AUTO_HARD_OUTCOME_CODE_TOKENS) or _EXIT_3_RE.search(cleaned) is not None:
        return True
    return any(not (ignore_quota and code == '402') and pattern.search(cleaned) is not None for code, pattern in _HTTP_STATUS_PATTERNS.items())

def _match_permanent_hard_text(text: str) -> str | None:
    if not (cleaned := _FAULT_REASON_PREFIX_RE.sub('', text.strip(), count=1).strip()):
        return None
    if (hit_c := next((c for c in ('401', '403') if cleaned.lower() == c or _HTTP_STATUS_PATTERNS[c].search(cleaned) is not None), None)):
        return hit_c
    return 'exit_3' if _EXIT_3_RE.search(cleaned) is not None else next((t for t in _PERMANENT_HARD_TEXT_TOKENS if _stderr_pattern_matched(cleaned, t, True)), None)

def _find_permanent_hard_outcome_fault(outcome: Mapping) -> str | None:
    if type(outcome.get('exit_code')) is int and outcome.get('exit_code') == 3:
        return 'exit_3'
    for field in ('error_code', 'fault_kind'):
        raw = str(rv) if type(rv := outcome.get(field)) is int else rv
        if isinstance(raw, str) and raw.strip() and (hit := _match_permanent_hard_text(raw)) is not None:
            return raw.strip() if hit not in ('401', '403', 'exit_3') else hit
    return next((hit for text in _hard_fault_texts(outcome) if (hit := _match_permanent_hard_text(text)) is not None), None)

def is_quota_or_billing_fault_reason(text: str | None) -> bool:
    if not isinstance(text, str) or not (cleaned := _FAULT_REASON_PREFIX_RE.sub('', text.strip(), count=1).strip()) or _match_permanent_hard_text(cleaned) is not None:
        return False
    return (lowered := cleaned.lower()) == '402' or _HTTP_STATUS_PATTERNS['402'].search(cleaned) is not None or any(t in lowered for t in _QUOTA_TEXT_TOKENS)


def detect_quota_or_billing_fault(outcome: Mapping | None, semantic_state: str | None = None) -> str | None:
    if not isinstance(outcome, Mapping) or (outcome.get('ok') is True and _effective_semantic_state(outcome, semantic_state) != 'semantic_error') or outcome.get('cancelled') is True or outcome.get('error_code') == 'cancelled_by_user' or _is_transient_capacity_outcome(outcome) or _find_permanent_hard_outcome_fault(outcome) is not None:
        return None
    for field in ('error_code', 'fault_kind'):
        if isinstance(raw := (str(rv) if type(rv := outcome.get(field)) is int else rv), str) and raw.strip() and is_quota_or_billing_fault_reason(raw):
            return raw.strip()
    return next((c for c in ('402', *_HARD_GLOBAL_FAULT_TEXT_TOKENS) if (c == '402' or c in _QUOTA_TEXT_TOKENS) and any(_stderr_pattern_matched(t, c, True) for t in texts)), None) if (texts := _hard_fault_texts(outcome)) else None

def _matches_failure(outcome: Mapping, rules: Mapping, semantic_state: str | None = None) -> str | None:
    """Match against full stderr; ``stderr_excerpt`` is display-only."""
    if isinstance(code := outcome.get('error_code'), str) and code in rules.get('error_codes', ()):
        return code
    if isinstance(stderr := outcome.get('stderr'), str):
        cleaned, ci = _sanitize_stderr_for_matching(_filter_stdout_json_lines(stderr)), rules.get('case_insensitive') is True
        if (hit := next((p for p in rules.get('stderr_patterns', ()) if isinstance(p, str) and p and _stderr_pattern_matched(cleaned, p, ci)), None)):
            return hit
    if _effective_semantic_state(outcome, semantic_state) == 'semantic_error' and rules.get('invalidate_on_semantic_error') is True:
        return 'semantic_error'
    if rules.get('invalidate_on_nonzero_exit') is True and type(ec := outcome.get('exit_code')) is int and ec != 0:
        return code if isinstance(code, str) and code.strip() else f'exit_{ec}'
    return None


def _is_hard_global_fault(matched: str, outcome: Mapping) -> bool:
    em = _sanitize_stderr_for_matching(str(outcome.get('error_message') or ''))
    return any(is_hard_global_fault_reason(str(val), ignore_quota=_is_transient_capacity_outcome(outcome))
               for val in (matched, outcome.get('error_code'), outcome.get('fault_kind'), em) if val)

_OK_JSON_TOKENS = frozenset({'OK', 'SUCCESS', 'COMPLETED', 'DONE', 'NONE', 'NULL', 'NO_ERROR', 'FALSE'})
_HIST_JSON_KINDS, _ERR_JSON_KINDS = ('tool_result', 'tool_use', 'user', 'system'), ('error', 'fault', 'exception', 'failure')
_EXPLICIT_JSON_ERR_KEYS = ('is_error', 'error', 'error_code', 'error_message', 'fault_kind', 'code', 'status', 'status_code', 'http_status')
_BAD_CODE_SLUG_RE, _WORD_TOK_RE = re.compile(r'^[A-Za-z0-9_.:-]+$'), re.compile(r'[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|[A-Z]?[a-z]+|\d+')
_RETRYABLE_429_HINT_RE = re.compile(r'(?:\bper\s+(?:second|sec|minute|min|hour)\b|\bretry[-_\s]+after\b(?:\s*[:=]\s*[A-Za-z0-9]+|\s+\d+)|\btry\s+again\s+(?:in|after)\s+\d+\s*(?:ms|s|sec|seconds?|m|min|minutes?)?\b|\b(?:rpm|tpm|rps|qps|resource_exhausted)\b|\bfor\s+(?:requests?|quota\s+metric)\b)', re.IGNORECASE)
_BAD_WORD_TOKS = frozenset({'error', 'errors', 'err', 'errno', 'fail', 'failed', 'failure', 'fault', 'denied', 'forbid', 'forbidden', 'unauth', 'unauthorized',
                            'unauthenticated', 'reject', 'rejected', 'refused', 'refusal', 'abort', 'aborted', 'cancel', 'cancelled', 'canceled', 'timeout',
                            'timedout', 'exhausted', 'exceeded', 'arrears', 'invalid', 'quota', 'billing', 'unavailable', 'unsupported', 'suspended', 'exception', 'panic', 'fatal'})
_BAD_WORD_PAIRS = frozenset({('rate', 'limit'), ('rate', 'limited'), ('timed', 'out'), ('hard', 'limit'), ('credit', 'limit'), ('over', 'limit')})

def _is_json_hist_frame(obj: Mapping) -> bool:
    kinds = {str(obj.get(k) or '').strip().lower() for k in ('type', 'event')}
    return bool(kinds & set(_HIST_JSON_KINDS)) or (('assistant' in kinds) and not any(_is_bad_json_field(k, lyr.get(k)) for lyr in _json_error_layers(obj) for k in _EXPLICIT_JSON_ERR_KEYS))

def _is_non_retryable_429_quota(text: str) -> bool:
    if not is_quota_or_billing_fault_reason(text):
        return False
    rest = re.sub(r'\bquota[_ ]exceeded\b', ' ', text, flags=re.IGNORECASE)
    return bool(is_quota_or_billing_fault_reason(rest) or re.search(r'\b(?:billing|plan|arrears|credits?|balance|daily|monthly)\b', rest, re.IGNORECASE) or _RETRYABLE_429_HINT_RE.search(text) is None)

def _has_bad_word_token(s: str) -> bool:
    toks = tuple(t.lower() for t in _WORD_TOK_RE.findall(s))
    return bool(toks and not ({'no', 'non', 'without', 'free'} & set(toks)) and ((_BAD_WORD_TOKS & set(toks)) or (set(zip(toks, toks[1:])) & _BAD_WORD_PAIRS)))

def _is_bad_json_field(k: str, val: object) -> bool:
    if isinstance(val, Mapping) or type(val) is bool:
        return bool(val) if isinstance(val, Mapping) else (val is True and k in ('is_error', 'error'))
    if type(val) is int:
        return (val != 0) if k in ('error_code', 'error', 'fault_kind') else (val >= 400 or val < 0)
    if not isinstance(val, str) or not (s := val.strip()):
        return False
    if s.lstrip('-').isdigit():
        return (int(s) != 0) if k in ('error_code', 'error', 'fault_kind') else (int(s) >= 400 or int(s) < 0)
    if k in ('type', 'event'):
        return s.lower() in _ERR_JSON_KINDS or is_hard_global_fault_reason(s) or s.lower() in _RETRYABLE_FAULT_EXEMPTIONS
    if k in ('status', 'status_code', 'http_status'):
        return is_hard_global_fault_reason(s) or _has_bad_word_token(s)
    return (bool(_BAD_CODE_SLUG_RE.fullmatch(s)) and (is_hard_global_fault_reason(s) or s.lower() in _RETRYABLE_FAULT_EXEMPTIONS or _has_bad_word_token(s))) if k == 'code' else (s.upper() not in _OK_JSON_TOKENS)

def _json_has_retry_hint(obj: Mapping) -> bool:
    rx = re.compile(r'retry[-_]?after(?:[-_]?(?:ms|sec|s))?', re.IGNORECASE)
    for lyr in _json_error_layers(obj):
        maps = (lyr, *(h for hk in ('headers', 'response_headers', 'meta', 'details') if isinstance(h := lyr.get(hk), Mapping)))
        if any(rx.fullmatch(str(k).strip()) and v not in (None, '', False, 0) for m in maps for k, v in m.items()):
            return True
    return False

def _json_error_layers(obj: Mapping) -> list[Mapping]:
    layers = [obj]
    for key in ('result', 'error', 'data'):
        if isinstance(n := obj.get(key), Mapping):
            layers.extend([n, *(inn for ik in ('result', 'error', 'data') if isinstance(inn := n.get(ik), Mapping))])
    return layers

def _is_json_error_frame(obj: object) -> bool:
    return isinstance(obj, Mapping) and not _is_json_hist_frame(obj) and any(
        _is_bad_json_field(k, lyr.get(k)) for lyr in _json_error_layers(obj) for k in ('type', 'event', *_EXPLICIT_JSON_ERR_KEYS))

_PLAIN_429_RE = re.compile(
    r"""(?:\b(?:http(?:/\S*)?|status(?:[_ ]?code)?|error(?:[_ ]?code)?|http[_ ]error|code)['"]?\s*[:=#]?\s*['"]?429\b"""
    r'|\b429\s*(?:[:=-]\s*)?(?:too\s+many\s+requests|rate\s+limit|resource[_ ]exhausted)\b|resource_exhausted|too many requests|rate limit exceeded)', re.IGNORECASE)
_JSON_DEC = json.JSONDecoder()

def _collapse_json_blocks(raw: str) -> str:
    if not isinstance(raw, str) or '{' not in raw or '\n' not in raw:
        return raw if isinstance(raw, str) else ''
    out, pos, n = [], 0, len(raw)
    while pos < n:
        line_end = n if (nl := raw.find('\n', pos)) == -1 else nl
        if raw[pos:line_end].lstrip().startswith('{'):
            try:
                obj, end_i = _JSON_DEC.raw_decode(raw, raw.find('{', pos, line_end))
                blk_end = n if (enl := raw.find('\n', end_i)) == -1 else enl
                if isinstance(obj, Mapping) and not raw[end_i:blk_end].strip():
                    out.append(json.dumps(obj, separators=(',', ':'), ensure_ascii=False)); pos = blk_end + 1; continue
            except ValueError:
                pass
        out.append(raw[pos:line_end]); pos = line_end + 1
    return '\n'.join(out)

def _json_result_text(obj: Mapping) -> str:
    res = obj.get('result')
    vals = (*(obj.get(k) for k in ('result', 'response', 'reply_text', 'output', 'text')),
            *((res.get(k) for k in ('response', 'reply_text', 'output', 'text')) if isinstance(res, Mapping) else ()))
    return ' '.join(_sanitize_stderr_for_matching(v) for v in vals if isinstance(v, str) and v)

def _stream_terminal_state(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    saw_generic, lines = False, _collapse_json_blocks(raw).splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if not (s := (line := lines[idx]).strip()):
            continue
        win = '\n'.join(wl for wl in lines[max(0, idx - 4):idx + 5] if not (wl.strip().startswith('{') and wl.strip().endswith('}')) and not _is_sanitized_noise_line(wl) and not any(_HTTP_STATUS_PATTERNS[c].search(wl) for c in _HTTP_STATUS_CODES))
        if s.startswith('{') and s.endswith('}'):
            try:
                obj = json.loads(s)
            except ValueError:
                obj = None
            if isinstance(obj, Mapping):
                if not _is_json_error_frame(obj):
                    if any(str(obj.get(k) or '').strip().lower() == 'result' for k in ('type', 'event')) and is_hard_global_fault_reason(_json_result_text(obj)):
                        return 'other_error'
                    continue
                layers = _json_error_layers(obj)
                ft = ' '.join(_sanitize_stderr_for_matching(str(v)) for d in layers
                              for k in ('code', 'error_code', 'fault_kind', 'type', 'error', *_TOP_JSON_KEYS[5:])
                              if isinstance(v := d.get(k), (str, int)) and not isinstance(v, bool))
                has_429 = (any(str(d.get(k) or '').strip().lower() in ('429', 'capacity_exhausted', 'rate_limited', 'resource_exhausted')
                               for d in layers for k in ('code', 'error_code', 'status', 'status_code', 'http_status', 'fault_kind', 'error', 'type'))
                           or _PLAIN_429_RE.search(ft) is not None or (_PLAIN_429_RE.search(win) is not None and _RETRYABLE_429_HINT_RE.search(win) is not None))
                has_non429_http = (any(str(d.get(k) or '').strip() in _HTTP_STATUS_CODES for d in layers
                                       for k in ('code', 'error_code', 'status', 'status_code', 'http_status', 'fault_kind', 'error'))
                                   or any(_HTTP_STATUS_PATTERNS[c].search(ft) for c in _HTTP_STATUS_CODES))
                if not has_429 and not has_non429_http and not is_hard_global_fault_reason(ft) and not any(d.get('retryable') is False for d in layers):
                    saw_generic = True; continue
                if not has_429 or has_non429_http or is_hard_global_fault_reason(ft, ignore_quota=True):
                    return 'other_error'
                if any(d.get('retryable') is False for d in layers):
                    return '429_quota'
                ft_ctx = f'{ft}\n{win}' if _RETRYABLE_429_HINT_RE.search(win) else ft
                return '429' if (any(d.get('retryable') is True for d in layers) or _json_has_retry_hint(obj)) else ('429_quota' if _is_non_retryable_429_quota(ft_ctx) else '429')
        if _is_sanitized_noise_line(line):
            continue
        has_p429 = not any(_HTTP_STATUS_PATTERNS[c].search(line) for c in _HTTP_STATUS_CODES) and (_PLAIN_429_RE.search(line) is not None or (_PLAIN_429_RE.search(win) is not None and _RETRYABLE_429_HINT_RE.search(win) is not None))
        if is_hard_global_fault_reason(line, ignore_quota=has_p429) or (not has_p429 and is_quota_or_billing_fault_reason(line)):
            return 'other_error'
        if has_p429:
            return '429_quota' if _is_non_retryable_429_quota(f'{line}\n{win}') else '429'
    return 'other_error' if saw_generic else None

def _has_cross_stream_json_429(stdout: object, stderr: object) -> bool:
    states = (_stream_terminal_state(stdout), _stream_terminal_state(stderr))
    return ('429' in states) and not ({'other_error', '429_quota'} & set(states))

def _has_unambiguous_non_429_fault(raw: object) -> bool:
    if not isinstance(raw, str) or _stream_terminal_state(raw) != 'other_error':
        return False
    scrubbed = re.sub(r'quota[_ ]exceeded', ' ', _sanitize_stderr_for_matching(_filter_stdout_json_lines(raw)), flags=re.IGNORECASE)
    return is_hard_global_fault_reason(scrubbed) or is_quota_or_billing_fault_reason(scrubbed)

def _is_transient_capacity_outcome(outcome: Mapping) -> bool:
    if outcome.get('retryable') is False or (type(outcome.get('exit_code')) is int and outcome.get('exit_code') == 3) or _has_unambiguous_non_429_fault(outcome.get('stdout')) or _has_unambiguous_non_429_fault(outcome.get('stderr')):
        return False
    ec, fk = outcome.get('error_code'), outcome.get('fault_kind')
    if ec == 'capacity_exhausted' or fk == 'capacity_exhausted':
        return True
    if any(is_hard_global_fault_reason(str(v)) for v in (ec, fk) if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip()):
        return False
    if _has_cross_stream_json_429(outcome.get('stdout'), outcome.get('stderr')):
        return True
    return (True if outcome.get('retryable') is True else not _is_non_retryable_429_quota(str(outcome.get('error_message') or ''))) if (str(ec or '') == '429' or str(fk or '') == '429') else False

def _is_transient_exempt(outcome: Mapping) -> bool:
    return False if (type(outcome.get('exit_code')) is int and outcome.get('exit_code') == 3) else (
        _is_transient_capacity_outcome(outcome) or (outcome.get('retryable') is not False and (
            outcome.get('fault_kind') in _RETRYABLE_FAULT_EXEMPTIONS or outcome.get('error_code') in _RETRYABLE_FAULT_EXEMPTIONS)))

def _is_evidence_exempt_outcome(outcome: Mapping) -> bool:
    return outcome.get('error_code') == 'stop_refusal' or _is_transient_exempt(outcome)

def _clean_json_kv(k: str, v: str | int) -> str:
    if not (s := (_sanitize_stderr_for_matching(str(v)) if isinstance(v, str) else str(v))):
        return ''
    return f'{k}={s}' if k in ('code', 'status', 'status_code', 'http_status', 'error_code') else (f'code={s}' if (k in ('fault_kind', 'type') and s in (*_HTTP_STATUS_CODES, '429')) else s)

_TOP_JSON_KEYS = ('code', 'status', 'status_code', 'http_status', 'error_code', 'fault_kind', 'type',
                  'error_message', 'message', 'detail', 'reason', 'description', 'reply_text', 'response', 'result', 'output', 'text')
_ERR_JSON_KEYS = ('code', 'status', 'status_code', 'http_status', 'error_code', 'fault_kind',
                  'type', 'error_message', 'message', 'detail', 'reason', 'description')

def _filter_stdout_json_lines(raw: str) -> str:
    kept: list[str] = []
    for line in _collapse_json_blocks(raw).splitlines():
        if (s := line.strip()).startswith('{') and s.endswith('}'):
            try:
                obj = json.loads(s)
            except ValueError:
                kept.append(line); continue
            if not _is_json_error_frame(obj):
                if any(str(obj.get(k) or '').strip().lower() == 'result' for k in ('type', 'event')) and is_hard_global_fault_reason(rt := _json_result_text(obj)):
                    kept.append(rt)
                continue
            vals: list[str] = []
            for lyr in _json_error_layers(obj):
                vals.extend(cv for k in (_TOP_JSON_KEYS if lyr is obj else _ERR_JSON_KEYS) if isinstance(v := lyr.get(k), (str, int)) and not isinstance(v, bool) and (cv := _clean_json_kv(k, v)))
                if type(err := lyr.get('error')) is int and err != 0:
                    vals.append(f'code={err}')
                elif isinstance(err, str) and (ce := _sanitize_stderr_for_matching(err)):
                    vals.append(f'code={ce}' if ce in (*_HTTP_STATUS_CODES, '429') else ce)
            kept.append(' '.join(vals))
        else:
            kept.append(line)
    return '\n'.join(kept)
def _hard_fault_texts(outcome: Mapping) -> list[str]:
    has_struct_err = bool(outcome.get('fault_kind') or outcome.get('error_message') or '"acp-exec-envelope/' in str(outcome.get('stdout') or ''))
    keys = ('stderr',) if _is_transient_capacity_outcome(outcome) else (
        ('stderr', 'reply_text') if (outcome.get('structured_output') is True and has_struct_err) else ('stderr', 'stdout', 'reply_text'))
    texts = [c for k in keys if isinstance(raw := outcome.get(k), str) and raw and (c := _sanitize_stderr_for_matching(_filter_stdout_json_lines(raw)))]
    if isinstance(em := outcome.get('error_message'), str) and em and (cem := _sanitize_stderr_for_matching(em)):
        texts.append(cem)
    return texts
def _find_hard_structured_match(outcome: Mapping, rules: Mapping | None = None, *, exclude_quota: bool = False) -> str | None:
    ignore_quota = _is_transient_capacity_outcome(outcome) or exclude_quota
    exit3_enabled = isinstance(rules, Mapping) and ('exit_3' in (rules.get('error_codes') or ()) or rules.get('invalidate_on_nonzero_exit') is True)
    for field in ('error_code', 'fault_kind'):
        if not isinstance(raw := (str(rv) if type(rv := outcome.get(field)) is int else rv), str) or not (cleaned := raw.strip()):
            continue
        if (lowered := cleaned.lower()) in _HTTP_STATUS_CODES:
            if not (ignore_quota and lowered == '402'):
                return lowered
            continue
        if exclude_quota and exit3_enabled and lowered == 'exit_3':
            return 'exit_3'
        tokens = _HARD_GLOBAL_FAULT_TEXT_TOKENS if field == 'fault_kind' else _AUTO_HARD_OUTCOME_CODE_TOKENS
        if any(not (ignore_quota and (t in _QUOTA_TEXT_TOKENS or is_quota_or_billing_fault_reason(t))) and _stderr_pattern_matched(cleaned, t, True) for t in tokens):
            return cleaned
    return None
def _find_hard_stderr_match(outcome: Mapping, rules: Mapping, *, exclude_quota: bool = False) -> str | None:
    if not (texts := _hard_fault_texts(outcome)):
        return None
    ignore_quota, ci = _is_transient_capacity_outcome(outcome) or exclude_quota, rules.get('case_insensitive') is True
    patterns = [p for p in rules.get('stderr_patterns', ()) if isinstance(p, str) and p and is_hard_global_fault_reason(p)]
    return next((c for c in patterns + list(_HTTP_STATUS_CODES + _HARD_GLOBAL_FAULT_TEXT_TOKENS)
                 if not (ignore_quota and ((cl := c.strip().lower()) in _QUOTA_TEXT_TOKENS or cl == '402' or is_quota_or_billing_fault_reason(cl)))
                 and any(_stderr_pattern_matched(t, c, ci) for t in texts)), None)
def invalidate_from_outcome(project_root, *, pool, model, outcome: Mapping, policy: Mapping | None,
                            now_ts: int, semantic_state: str | None = None, evidence_tier: str | None = None) -> dict | None:
    """Declare a failure code hit: mark ``(pool, model)`` evidence stale."""
    try:
        if outcome.get('cancelled') is True or outcome.get('error_code') == 'cancelled_by_user':
            return None
        if not isinstance(rules := (policy.get('failure_invalidation') if isinstance(policy, Mapping) else None), Mapping):
            return None
        eff_sem, is_ok = _effective_semantic_state(outcome, semantic_state), outcome.get('ok') is True
        if is_ok and not (eff_sem == 'semantic_error' and rules.get('invalidate_on_semantic_error') is True):
            return None
        non_q = _find_hard_stderr_match(outcome, rules, exclude_quota=True) or _find_hard_structured_match(outcome, rules, exclude_quota=True)
        q_hit = None if non_q else (_find_hard_stderr_match(outcome, rules) or _find_hard_structured_match(outcome, rules))
        exit3_on = 'exit_3' in (rules.get('error_codes') or ()) or rules.get('invalidate_on_nonzero_exit') is True
        ec_s = outcome.get('error_code').strip() if isinstance(outcome.get('error_code'), str) else ''
        exit3_win = (exit3_on and type(outcome.get('exit_code')) is int and outcome.get('exit_code') == 3 and not non_q
                     and (bool(q_hit) or ec_s in ('', 'exit_3', 'empty_reply', 'stream_json_error_result', 'stream_json_missing_result', 'json_response_error_result', 'capacity_exhausted', 'rate_limited', '429')))
        hard_matched = 'exit_3' if exit3_win else (non_q or q_hit)
        matched, is_hard = (hard_matched, True) if hard_matched is not None else (
            ('semantic_error', _is_hard_global_fault('semantic_error', outcome)) if is_ok
            else ((m := _matches_failure(outcome, rules, eff_sem)), m is not None and _is_hard_global_fault(m, outcome)))
        if matched is None or (not is_hard and _is_evidence_exempt_outcome(outcome)):
            return None
        if not (pool_id := (pool.strip() if isinstance(pool, str) else '')) or not (model_id := (model.strip() if isinstance(model, str) else '')) or pool_id.lower() == 'unknown' or model_id.lower() == 'unknown':
            return None
    except (OSError, ValueError, TypeError):
        return None
    reason = f'failure:{matched}'
    try:
        res = mark_stale(Path(project_root), pool=pool_id, model=model_id, reason=reason, now_ts=now_ts, evidence_tier=(None if is_hard else evidence_tier))
    except (OSError, ValueError, TypeError) as err:
        return {'invalidated': False, 'attempted': True, 'pool': pool_id, 'model': model_id, 'reason': reason, 'marked_at': None, 'error': f'{type(err).__name__}:{err}'}
    return {**res, 'invalidated': True, 'attempted': True}
def launch_failure_outcome() -> dict:
    return {'ok': False, 'cancelled': False, 'reply_text': '', 'exit_code': -1, 'error_code': _LAUNCH_ERROR_CODE, 'stdout': '', 'stderr': '', 'stderr_excerpt': '', 'duration_ms': 0}
