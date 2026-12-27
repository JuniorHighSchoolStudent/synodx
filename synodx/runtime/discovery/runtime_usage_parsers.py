"""Extracted submodule ``runtime_usage_parsers`` from ``runtime_usage_extractor.py``."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence


USAGE_SCHEMA = "runtime-token-usage/1"


_USD_TICKS_PER_DOLLAR = 10_000_000_000


_INPUT_ALIASES = (
    "input_tokens", "prompt_tokens", "inputTokens", "promptTokens",
    "promptTokenCount", "prompt_token_count", "input_token_count",
    "inputTokenCount",
)


_CACHED_ALIASES = (
    "cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens",
    "cachedInputTokens", "cachedReadTokens", "cacheReadInputTokens",
    "cacheReadTokens", "cachedContentTokenCount", "cached_content_token_count",
    "prompt_cache_hit_tokens", "promptCacheHitTokens", "cached_tokens",
    "cachedTokens",
)


_CACHED_NESTED_PATHS = (
    ("prompt_tokens_details", "cached_tokens"),
    ("input_tokens_details", "cached_tokens"),
    ("promptTokensDetails", "cachedTokens"),
    ("inputTokensDetails", "cachedTokens"),
)


_OUTPUT_ALIASES = (
    "output_tokens", "completion_tokens", "outputTokens", "completionTokens",
    "candidatesTokenCount", "candidates_token_count", "output_token_count",
    "outputTokenCount",
)


_REASONING_ALIASES = (
    "reasoning_tokens", "thinking_tokens", "thought_tokens",
    "reasoningTokens", "thinkingTokens", "thoughtTokens",
    "thoughtsTokenCount", "thoughts_token_count", "reasoning_token_count",
    "reasoningTokenCount", "thinking_token_count", "thinkingTokenCount",
)


_REASONING_NESTED_PATHS = (
    ("completion_tokens_details", "reasoning_tokens"),
    ("output_tokens_details", "reasoning_tokens"),
    ("completionTokensDetails", "reasoningTokens"),
    ("outputTokensDetails", "reasoningTokens"),
)


_TOTAL_ALIASES = (
    "total_tokens", "totalTokens", "totalTokenCount", "total_token_count",
)


_STRUCTURED_KEYS = frozenset(
    _INPUT_ALIASES
    + _CACHED_ALIASES
    + _OUTPUT_ALIASES
    + _REASONING_ALIASES
    + _TOTAL_ALIASES
)


_DETAIL_KEYS = frozenset((
    "prompt_tokens_details", "completion_tokens_details",
    "input_tokens_details", "output_tokens_details",
    "promptTokensDetails", "completionTokensDetails",
    "inputTokensDetails", "outputTokensDetails",
))


_USAGE_KEYWORDS = frozenset((
    "usage", "token_usage", "usageMetadata", "usage_metadata",
)) | _STRUCTURED_KEYS


_ENVELOPE_KEYS = frozenset(("message", "response", "result", "part", "data"))


_USAGE_CONTAINER_KEYS = frozenset((
    "usage", "token_usage", "tokens", "usageMetadata", "usage_metadata",
))


_SHORT_ALIASES = {
    "input_tokens": ("input", "prompt"),
    "cached_input_tokens": ("cache.read",),
    "output_tokens": ("output", "completion"),
    "reasoning_tokens": ("reasoning", "thinking", "thought"),
    "total_tokens": ("total",),
}


_TERMINAL_TYPES = frozenset((
    "result", "done", "response.completed", "session.completed", "run.completed",
))


_PROGRESS_TYPES = frozenset(("progress", "step", "delta"))


_COUNTER_FIELDS = (
    "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_tokens", "total_tokens",
)


_FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})")


_SUMMARY_PATTERN = re.compile(
    r"(?im)^[ \t]*tokens[ \t]+used[ \t]*(?::[ \t]*)?(?:\r?\n[ \t]*)?"
    r"([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)[ \t]*\r?$"
)


_STDERR_TOKEN_KEY_ALIASES = {
    "input_tokens": "input_tokens", "prompt_tokens": "input_tokens",
    "inputTokens": "input_tokens", "promptTokens": "input_tokens",
    "input_token_count": "input_tokens", "inputTokenCount": "input_tokens",
    "output_tokens": "output_tokens", "completion_tokens": "output_tokens",
    "outputTokens": "output_tokens", "completionTokens": "output_tokens",
    "output_token_count": "output_tokens", "outputTokenCount": "output_tokens",
    "cached_input_tokens": "cached_input_tokens",
    "cache_read_tokens": "cached_input_tokens",
    "cache_read_input_tokens": "cached_input_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "cachedReadTokens": "cached_input_tokens",
    "cacheReadInputTokens": "cached_input_tokens",
    "cacheReadTokens": "cached_input_tokens",
    "prompt_cache_hit_tokens": "cached_input_tokens",
    "promptCacheHitTokens": "cached_input_tokens",
    "cached_tokens": "cached_input_tokens", "cachedTokens": "cached_input_tokens",
    "reasoning_tokens": "reasoning_tokens",
    "thinking_tokens": "reasoning_tokens",
    "thought_tokens": "reasoning_tokens",
    "reasoningTokens": "reasoning_tokens",
    "thinkingTokens": "reasoning_tokens",
    "thoughtTokens": "reasoning_tokens",
    "reasoning_token_count": "reasoning_tokens",
    "reasoningTokenCount": "reasoning_tokens",
    "thinking_token_count": "reasoning_tokens",
    "thinkingTokenCount": "reasoning_tokens",
    "total_tokens": "total_tokens", "totalTokens": "total_tokens",
    "total_token_count": "total_tokens", "totalTokenCount": "total_tokens",
}


_KEY_PATTERN = "|".join(
    sorted(_STDERR_TOKEN_KEY_ALIASES, key=len, reverse=True)
)


_FIELD_PATTERN = (
    r"(?:" + _KEY_PATTERN + r")"
    r"(?:[ \t]*[:=][ \t]*|[ \t]+)"
    r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?![0-9]|\.[0-9]|,[0-9])"
)


_STDERR_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + _KEY_PATTERN + r")(?![A-Za-z0-9_])"
)


_STDERR_LINE_RE = re.compile(
    r"^[ \t]*(?:\[[^\]\r\n]*\][ \t]*)?"
    r"(?:(?:usage|tokens[ \t]+used)[ \t]*:[ \t]*)?"
    r"[ \t,|;]*" + _FIELD_PATTERN +
    r"(?:[ \t,|;]+" + _FIELD_PATTERN + r")*[ \t,|;]*$"
)


_STDERR_FIELD_RE = re.compile(
    r"(?P<key>" + _KEY_PATTERN + r")"
    r"(?:[ \t]*[:=][ \t]*|[ \t]+)"
    r"(?P<val>[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?![0-9]|\.[0-9]|,[0-9])"
)


_NATIVE_USAGE_FIELDS = {
    "input_tokens": _INPUT_ALIASES,
    "cached_input_tokens": _CACHED_ALIASES,
    "output_tokens": _OUTPUT_ALIASES,
    "reasoning_tokens": _REASONING_ALIASES,
    "total_tokens": _TOTAL_ALIASES,
}


def native_pos_int(value: object) -> int | None:
    """Return a non-negative exact integer count, else None."""
    if type(value) is int and value >= 0:
        return value
    return None


def native_cost_from_ticks(value: object) -> float | None:
    if type(value) is int and value >= 0:
        return round(value / _USD_TICKS_PER_DOLLAR, 8)
    return None


def native_first_count(raw: Mapping[str, object], fields: Sequence[str]) -> int | None:
    for field in fields:
        value = native_pos_int(raw.get(field))
        if value is not None:
            return value
    return None


def native_usage_semantics(raw: Mapping[str, object], result: dict[str, object],
                           flag: str, count: int | None) -> None:
    value = raw.get(flag)
    known = raw.get(flag + "_known")
    if isinstance(value, bool) and known is not False:
        result[flag] = value
        result[flag + "_known"] = True
    elif count or known is False:
        result[flag] = False
        result[flag + "_known"] = False


def native_total_tokens(result: Mapping[str, object]) -> int | None:
    base_in = result.get("input_tokens")
    output = result.get("output_tokens")
    if base_in is None or output is None:
        return None
    total = base_in + output
    for count, flag in (("cached_input_tokens", "input_includes_cached"),
                        ("reasoning_tokens", "output_includes_reasoning")):
        extra = result.get(count) or 0
        if extra:
            if result.get(flag + "_known") is not True:
                return None
            if result.get(flag) is False:
                total += extra
    return total


def native_explicit_total_tokens(raw: object) -> int | None:
    if not isinstance(raw, Mapping):
        return None
    return native_first_count(raw, _TOTAL_ALIASES)


def unknown_usage() -> dict:
    """返回诚实的未知 usage 记录；每次返回新的可变字典。"""
    return {
        "schema": USAGE_SCHEMA,
        "usage_source": "unknown",
        "input_tokens": None,
        "cached_input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": None,
        "input_includes_cached": False,
        "output_includes_reasoning": False,
    }


def _valid_token_count(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, int):
        return False
    return value >= 0


def _usage_result(counters: dict[str, int | None], *, input_includes_cached: bool,
                  output_includes_reasoning: bool) -> dict:
    if isinstance(input_includes_cached, tuple):
        input_includes_cached = input_includes_cached[0]
    if isinstance(output_includes_reasoning, tuple):
        output_includes_reasoning = output_includes_reasoning[0]
    return {
        "schema": USAGE_SCHEMA,
        "usage_source": "runtime_reported",
        "input_tokens": counters.get("input_tokens"),
        "cached_input_tokens": counters.get("cached_input_tokens"),
        "output_tokens": counters.get("output_tokens"),
        "reasoning_tokens": counters.get("reasoning_tokens"),
        "total_tokens": counters.get("total_tokens"),
        "input_includes_cached": input_includes_cached is True,
        "output_includes_reasoning": output_includes_reasoning is True,
    }
