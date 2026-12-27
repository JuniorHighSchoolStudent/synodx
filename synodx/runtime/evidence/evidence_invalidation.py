"""Extracted submodule ``evidence_invalidation`` from ``capability_evidence_ledger.py``."""

import re
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.evidence.evidence_ledger_core import mark_stale


_LAUNCH_ERROR_CODE = 'executor_launch_failed'


_RETRYABLE_FAULT_EXEMPTIONS = frozenset({
    'capacity_exhausted', 'rate_limited', 'idle_timeout', 'wall_timeout', 'timeout',
    'process_exited', 'transport_closed', 'executor_timeout', 'executor_idle_timeout'})


_HARD_GLOBAL_FAULT_TOKENS = (
    'auth_required', 'authentication failed', 'authentication error', 'auth failed',
    'auth_failed', 'auth error', 'unauthorized', 'unauthenticated', 'not logged in',
    'login required', 'invalid api key', 'invalid_api_key', 'expired token',
    'invalid token', 'launch_failed', 'executor_launch_failed', 'model not found',
    'model_not_found', 'model_unsupported', 'unknown model', 'unknown_model',
    'invalid model', 'invalid_model', 'quota exceeded', 'quota_exceeded',
    'insufficient_quota', 'account suspended', 'readonly_probe_workspace_mutated',
    'exit_3', '401', '403')


_HARD_GLOBAL_FAULT_TEXT_TOKENS = tuple(
    token for token in _HARD_GLOBAL_FAULT_TOKENS if token not in ('401', '403'))


_AUTO_HARD_OUTCOME_CODE_TOKENS = tuple(
    token for token in _HARD_GLOBAL_FAULT_TEXT_TOKENS if token != 'exit_3')


_QUOTA_TEXT_TOKENS = frozenset({
    'quota exceeded', 'quota_exceeded', 'insufficient_quota'})


_EXIT_3_RE = re.compile(r'(?<!\w)exit_3(?!\w)', re.IGNORECASE)


_FAULT_REASON_PREFIX_RE = re.compile(r'^(?:failure|probe_violation):', re.IGNORECASE)


_HEARTBEAT_LINE_RE = re.compile(r'^\s*\[acp-exec\]\s+active\s+elapsed=.*$')


_NUMBERED_SOURCE_LINE_RE = re.compile(r'^\s*\d+:\s*')


_QUOTED_LITERAL_LIST_LINE_RE = re.compile(r"""^\s*['"][^'"]+['"]\s*,?\s*$""")


_HTTP_STATUS_PATTERNS = {
    code: re.compile(
        rf'(?:\bHTTP/\S*\s+{code}\b'
        rf'|\b(?:http\s+status|status(?:\s+code)?|error(?:\s+code)?|http\s+error|code)\s*[:=]\s*{code}\b'
        rf'|\b(?:http|status(?:\s+code)?|error(?:\s+code)?)\s+{code}\b'
        rf'|\b{code}\s+(?:unauthorized|forbidden)\b)', re.IGNORECASE)
    for code in ('401', '403')}


def _effective_semantic_state(outcome: Mapping,
                              semantic_state: str | None) -> str | None:
    """Treat exit-0 empty/stream-json terminal failures as semantic errors."""
    if semantic_state is not None:
        return semantic_state
    eff_sem = outcome.get('semantic_state')
    if eff_sem is None and outcome.get('error_code') in (
        'empty_reply',
        'stream_json_error_result',
        'stream_json_missing_result',
    ):
        return 'semantic_error'
    return eff_sem


def _sanitize_stderr_for_matching(stderr: str) -> str:
    """Strip heartbeat, numbered source dump, and quoted literal list lines."""
    return '\n'.join(
        line for line in stderr.splitlines()
        if (_HEARTBEAT_LINE_RE.match(line) is None
            and _NUMBERED_SOURCE_LINE_RE.match(line) is None
            and _QUOTED_LITERAL_LIST_LINE_RE.match(line) is None)
    )


def _stderr_pattern_matched(cleaned: str, pattern: str,
                            case_insensitive: bool) -> bool:
    http_re = _HTTP_STATUS_PATTERNS.get(pattern.strip())
    if http_re is not None:
        return http_re.search(cleaned) is not None
    if pattern.strip().lower() == 'exit_3':
        return _EXIT_3_RE.search(cleaned) is not None
    if case_insensitive:
        return pattern.lower() in cleaned.lower()
    return pattern in cleaned


def is_hard_global_fault_reason(text: str | None, *,
                                ignore_quota: bool = False) -> bool:
    """Classify persisted or bare failure reasons against the unified hard-fault SSOT."""
    if not isinstance(text, str):
        return False
    cleaned = _FAULT_REASON_PREFIX_RE.sub('', text.strip(), count=1).strip()
    if not cleaned:
        return False
    if ignore_quota:
        for token in _QUOTA_TEXT_TOKENS:
            cleaned = re.sub(re.escape(token), ' ', cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.strip()
        if not cleaned:
            return False
    lowered = cleaned.lower()
    if lowered in ('401', '403'):
        return True
    if any(token in lowered for token in _AUTO_HARD_OUTCOME_CODE_TOKENS):
        return True
    if _EXIT_3_RE.search(cleaned) is not None:
        return True
    return any(pattern.search(cleaned) is not None
               for pattern in _HTTP_STATUS_PATTERNS.values())


def _matches_failure(outcome: Mapping, rules: Mapping,
                      semantic_state: str | None = None) -> str | None:
    """Match against full stderr; ``stderr_excerpt`` is display-only."""
    code = outcome.get('error_code')
    if isinstance(code, str) and code in rules.get('error_codes', ()):
        return code
    stderr = outcome.get('stderr')
    if isinstance(stderr, str):
        cleaned = _sanitize_stderr_for_matching(stderr)
        patterns = rules.get('stderr_patterns', ())
        case_insensitive = rules.get('case_insensitive') is True
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern:
                continue
            if _stderr_pattern_matched(cleaned, pattern, case_insensitive):
                return pattern
    eff_sem = _effective_semantic_state(outcome, semantic_state)
    if eff_sem == 'semantic_error' and rules.get('invalidate_on_semantic_error') is True:
        return 'semantic_error'
    if rules.get('invalidate_on_nonzero_exit') is True:
        exit_code = outcome.get('exit_code')
        if type(exit_code) is int and exit_code != 0:
            return code if isinstance(code, str) and code.strip() else f'exit_{exit_code}'
    return None


def _is_hard_global_fault(matched: str, outcome: Mapping) -> bool:
    ignore_quota = _is_transient_capacity_outcome(outcome)
    return any(
        is_hard_global_fault_reason(str(val), ignore_quota=ignore_quota)
        for val in (matched, outcome.get('error_code'),
                    outcome.get('fault_kind'), outcome.get('error_message'))
        if val
    )


def _is_transient_capacity_outcome(outcome: Mapping) -> bool:
    if outcome.get('retryable') is False:
        return False
    return (outcome.get('error_code') == 'capacity_exhausted'
            or outcome.get('fault_kind') == 'capacity_exhausted')


def _is_transient_exempt(outcome: Mapping) -> bool:
    if _is_transient_capacity_outcome(outcome):
        return True
    if outcome.get('retryable') is False:
        return False
    return (outcome.get('fault_kind') in _RETRYABLE_FAULT_EXEMPTIONS
            or outcome.get('error_code') in _RETRYABLE_FAULT_EXEMPTIONS)


def _is_evidence_exempt_outcome(outcome: Mapping) -> bool:
    """Exempt transient faults and explicit content refusal (never empty_reply)."""
    return (outcome.get('error_code') == 'stop_refusal'
            or _is_transient_exempt(outcome))


def _hard_fault_texts(outcome: Mapping) -> list[str]:
    texts: list[str] = []
    stderr = outcome.get('stderr')
    if isinstance(stderr, str):
        cleaned = _sanitize_stderr_for_matching(stderr)
        if cleaned:
            texts.append(cleaned)
    error_message = outcome.get('error_message')
    if isinstance(error_message, str) and error_message:
        texts.append(error_message)
    return texts


def _find_hard_structured_match(outcome: Mapping) -> str | None:
    ignore_quota = _is_transient_capacity_outcome(outcome)
    for field in ('error_code', 'fault_kind'):
        raw = outcome.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = raw.strip()
        lowered = cleaned.lower()
        if lowered in ('401', '403'):
            return lowered
        tokens = (_HARD_GLOBAL_FAULT_TEXT_TOKENS if field == 'fault_kind'
                  else _AUTO_HARD_OUTCOME_CODE_TOKENS)
        for token in tokens:
            if ignore_quota and token in _QUOTA_TEXT_TOKENS:
                continue
            if _stderr_pattern_matched(cleaned, token, True):
                return cleaned
    return None


def _find_hard_stderr_match(outcome: Mapping, rules: Mapping) -> str | None:
    texts = _hard_fault_texts(outcome)
    if not texts:
        return None
    ignore_quota = _is_transient_capacity_outcome(outcome)
    case_insensitive = rules.get('case_insensitive') is True
    patterns = [p for p in rules.get('stderr_patterns', ())
                if isinstance(p, str) and p and is_hard_global_fault_reason(p)]
    candidates = patterns + list(('401', '403') + _HARD_GLOBAL_FAULT_TEXT_TOKENS)
    for candidate in candidates:
        if ignore_quota and candidate.strip().lower() in _QUOTA_TEXT_TOKENS:
            continue
        if any(_stderr_pattern_matched(t, candidate, case_insensitive)
               for t in texts):
            return candidate
    return None


def invalidate_from_outcome(project_root, *, pool, model, outcome: Mapping,
                            policy: Mapping | None, now_ts: int,
                            semantic_state: str | None = None,
                            evidence_tier: str | None = None) -> dict | None:
    """Declare a failure code hit: mark ``(pool, model)`` evidence stale.

    Hook failures never propagate; the caller's own semantics stay unchanged.
    """
    try:
        if (outcome.get('cancelled') is True
                or outcome.get('error_code') == 'cancelled_by_user'):
            return None
        rules = policy.get('failure_invalidation') if isinstance(policy, Mapping) else None
        if not isinstance(rules, Mapping):
            return None
        eff_sem = _effective_semantic_state(outcome, semantic_state)
        if outcome.get('ok') is True:
            if not (eff_sem == 'semantic_error'
                    and rules.get('invalidate_on_semantic_error') is True):
                return None
            hard_matched = (_find_hard_stderr_match(outcome, rules)
                            or _find_hard_structured_match(outcome))
            if hard_matched is not None:
                matched, is_hard = hard_matched, True
            else:
                matched = 'semantic_error'
                is_hard = _is_hard_global_fault(matched, outcome)
        else:
            hard_matched = (_find_hard_stderr_match(outcome, rules)
                            or _find_hard_structured_match(outcome))
            if hard_matched is not None:
                matched, is_hard = hard_matched, True
            else:
                matched = _matches_failure(outcome, rules, eff_sem)
                is_hard = matched is not None and _is_hard_global_fault(matched, outcome)
        if matched is None:
            return None
        if not is_hard and _is_evidence_exempt_outcome(outcome):
            return None
        pool_id = pool.strip() if isinstance(pool, str) else ''
        model_id = model.strip() if isinstance(model, str) else ''
        if (not pool_id or not model_id
                or pool_id.lower() == 'unknown' or model_id.lower() == 'unknown'):
            return None
    except (OSError, ValueError, TypeError):
        return None
    reason = f'failure:{matched}'
    target_tier = None if is_hard else evidence_tier
    try:
        result = mark_stale(Path(project_root), pool=pool_id, model=model_id,
                            reason=reason, now_ts=now_ts,
                            evidence_tier=target_tier)
    except (OSError, ValueError, TypeError) as err:
        return {
            'invalidated': False, 'attempted': True,
            'pool': pool_id, 'model': model_id,
            'reason': reason, 'marked_at': None,
            'error': f'{type(err).__name__}:{err}',
        }
    return {**result, 'invalidated': True, 'attempted': True}


def launch_failure_outcome() -> dict:
    """Synthetic outcome used when the executor process cannot even start."""
    return {'ok': False, 'cancelled': False, 'reply_text': '', 'exit_code': -1,
            'error_code': _LAUNCH_ERROR_CODE, 'stdout': '', 'stderr': '',
            'stderr_excerpt': '', 'duration_ms': 0}
