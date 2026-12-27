"""Layer 1: 从 runtime stdout 提取 token usage 的忠实解析器。

只依赖标准库，不导入任何上层模块。未知、缺失或非法计数一律保持 ``unknown``，
绝不把缺失子计数补成 ``0``；提取到至少一个非负整数计数时才标记
``usage_source="runtime_reported"``。
"""

from __future__ import annotations

import json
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

# ACP native usage 解析共享纯函数：字段别名与计数/语义提取的唯一真源。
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


def _extract_field(mapping: dict, aliases: tuple[str, ...],
                   nested_paths: tuple[tuple[str, str], ...],
                   extra_values: tuple | list = ()) -> int | None:
    values: list[object] = list(extra_values)
    for alias in aliases:
        if alias in mapping and mapping[alias] is not None:
            values.append(mapping[alias])
    for parent_key, child_key in nested_paths:
        if parent_key not in mapping:
            continue
        parent = mapping[parent_key]
        if parent is None:
            continue
        if not isinstance(parent, dict):
            raise ValueError("invalid_nested_token_details")
        if child_key in parent and parent[child_key] is not None:
            values.append(parent[child_key])
    if not values:
        return None
    for value in values:
        if not _valid_token_count(value):
            raise ValueError("invalid_token_count")
    first = values[0]
    if any(value != first for value in values[1:]):
        raise ValueError("conflicting_token_aliases")
    return first  # type: ignore[return-value]


def _semantics(mapping: dict, flag: str, option: object,
               paths: tuple[tuple[str, str], ...], direct: tuple[str, ...]) -> tuple[bool, bool]:
    if mapping.get(flag + "_known") is False:
        return False, False
    explicit, hint = option if isinstance(option, tuple) else (option, None)
    if isinstance(explicit, bool):
        return explicit, True
    value = mapping.get(flag)
    if isinstance(value, bool):
        return value, True
    if any(isinstance(mapping.get(parent), dict) and child in mapping[parent]
           for parent, child in paths) or any(key in mapping for key in direct):
        return True, True
    if hint == "messages_disjoint":
        return False, True
    return False, False


def _apply_semantics(result: dict, mapping: dict, input_option: object,
                     output_option: object) -> dict:
    sides = (
        ("input_includes_cached", "cached_input_tokens", input_option,
         _CACHED_NESTED_PATHS, ("cachedContentTokenCount", "cached_content_token_count")),
        ("output_includes_reasoning", "reasoning_tokens", output_option,
         _REASONING_NESTED_PATHS, ()),
    )
    for flag, count, option, paths, direct in sides:
        value, known = _semantics(mapping, flag, option, paths, direct)
        result[flag] = value
        if result.get(count) or flag in mapping or flag + "_known" in mapping:
            result[flag + "_known"] = known
    return result


def _parse_usage_mapping(mapping: dict, *, input_includes_cached: bool,
                         output_includes_reasoning: bool,
                         short_values: dict | None = None) -> dict | None:
    short_values = short_values or {}
    input_tokens = _extract_field(
        mapping, _INPUT_ALIASES, (),
        short_values.get("input_tokens", ()),
    )
    cached_tokens = _extract_field(
        mapping, _CACHED_ALIASES, _CACHED_NESTED_PATHS,
        short_values.get("cached_input_tokens", ()),
    )
    output_tokens = _extract_field(
        mapping, _OUTPUT_ALIASES, (),
        short_values.get("output_tokens", ()),
    )
    reasoning_tokens = _extract_field(
        mapping, _REASONING_ALIASES, _REASONING_NESTED_PATHS,
        short_values.get("reasoning_tokens", ()),
    )
    total_tokens = _extract_field(
        mapping, _TOTAL_ALIASES, (),
        short_values.get("total_tokens", ()),
    )
    counters = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }
    if all(value is None for value in counters.values()):
        return None
    result = _usage_result(
        counters, input_includes_cached=False, output_includes_reasoning=False,
    )
    return _apply_semantics(result, mapping, input_includes_cached, output_includes_reasoning)


def _strip_markdown_fences(text: str) -> str:
    """移除成对或未闭合的 ``` / ~~~ 代码围栏区块（按行首围栏识别）。"""
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = _FENCE_OPEN.match(line)
        if fence_char:
            if (match is not None and match.group(1)[0] == fence_char
                    and len(match.group(1)) >= fence_len
                    and not line[match.end():].strip()):
                fence_char = ""
                fence_len = 0
            continue
        if match is not None:
            fence_char = match.group(1)[0]
            fence_len = len(match.group(1))
            continue
        kept.append(line)
    return "\n".join(kept)


def _looks_like_usage(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return any(key in value for key in _STRUCTURED_KEYS | _DETAIL_KEYS)


def _register_mapping(found: dict, mapping: dict,
                      short_values: dict | None = None) -> None:
    key = id(mapping)
    existing = found.get(key)
    if existing is None:
        found[key] = (mapping, dict(short_values or {}))
        return
    merged = dict(existing[1])
    for canon, values in (short_values or {}).items():
        merged.setdefault(canon, []).extend(values)
    found[key] = (existing[0], merged)


def _collect_usage_mappings(value: object, found: dict) -> None:
    if isinstance(value, dict):
        if _looks_like_usage(value):
            _register_mapping(found, value)
            return
        for child in value.values():
            _collect_usage_mappings(child, found)
        return
    if isinstance(value, list):
        for child in value:
            _collect_usage_mappings(child, found)


def _short_key_values(container: dict) -> dict:
    """提取受限事件上下文短键；非法值或冲突别名抛 ValueError。"""
    out: dict[str, list[int]] = {}
    for canon, keys in _SHORT_ALIASES.items():
        values: list[object] = []
        for key in keys:
            if key == "cache.read":
                cache = container.get("cache")
                if "cache.read" in container and container["cache.read"] is not None:
                    values.append(container["cache.read"])
                if isinstance(cache, dict):
                    if "read" in cache and cache["read"] is not None:
                        values.append(cache["read"])
                elif cache is not None:
                    raise ValueError("invalid_nested_token_details")
            elif key in container and container[key] is not None:
                values.append(container[key])
        if not values:
            continue
        for value in values:
            if not _valid_token_count(value):
                raise ValueError("invalid_token_count")
        first = values[0]
        if any(value != first for value in values[1:]):
            raise ValueError("conflicting_token_aliases")
        out[canon] = [first]
    return out


def _collect_restricted_mappings(doc: dict, found: dict) -> None:
    """仅在根对象或单层信封的显式用量容器下识别短键。"""
    parents = [doc]
    for envelope in _ENVELOPE_KEYS:
        child = doc.get(envelope)
        if isinstance(child, dict):
            parents.append(child)
    for parent in parents:
        for container_key in _USAGE_CONTAINER_KEYS:
            candidate = parent.get(container_key)
            if not isinstance(candidate, dict):
                continue
            short_values = _short_key_values(candidate)
            if short_values or _looks_like_usage(candidate):
                _register_mapping(found, candidate, short_values)


def _contains_usage_keyword(text: str) -> bool:
    return any(key in text for key in _USAGE_KEYWORDS)


def _parse_documents(text: str) -> list[object]:
    """解析 JSON/JSONL；损坏的结构化用量行 fail-closed 抛 ValueError。"""
    cleaned = text.strip()
    if not cleaned:
        return []
    try:
        whole = json.loads(cleaned)
    except ValueError:
        whole = None
    else:
        return list(whole) if isinstance(whole, list) else [whole]
    documents: list[object] = []
    lines = cleaned.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            documents.append(json.loads(stripped))
        except ValueError:
            if stripped.startswith("{") and (
                _contains_usage_keyword(stripped)
                or _contains_usage_keyword("\n".join(lines[idx:]))
            ):
                raise ValueError("invalid_usage_json") from None
    if (cleaned.startswith("{") and _contains_usage_keyword(cleaned)
            and not any(isinstance(doc, dict) for doc in documents)):
        raise ValueError("invalid_usage_json")
    return documents


def _document_usage(doc: object, *, input_includes_cached: bool,
                    output_includes_reasoning: bool) -> dict | None:
    found: dict = {}
    _collect_usage_mappings(doc, found)
    if isinstance(doc, dict):
        _collect_restricted_mappings(doc, found)
    if not found:
        return None
    parsed: dict | None = None
    for mapping, short_values in found.values():
        candidate = _parse_usage_mapping(
            mapping,
            input_includes_cached=input_includes_cached,
            output_includes_reasoning=output_includes_reasoning,
            short_values=short_values,
        )
        if candidate is not None:
            parsed = candidate
    return parsed


def _merge_turn_semantics(result: dict, turn_usages: list[dict | None], *,
                          explicit_total: bool) -> bool:
    """合并子计数包含语义；部分覆盖的独占子计数标记为歧义。"""
    partial = False
    for flag, count in (("input_includes_cached", "cached_input_tokens"),
                        ("output_includes_reasoning", "reasoning_tokens")):
        coverage = [(u.get(count), u.get(flag), u.get(flag + "_known"))
                    for u in turn_usages if isinstance(u, dict)]
        states = [(state, known) for value, state, known in coverage if value]
        has_partial = (
            any(_valid_token_count(value) and value > 0 and state is False
                for value, state, _ in coverage)
            and any(value is None for value, _, _ in coverage)
        )
        if states:
            known = all(k is True and s == states[0][0] for s, k in states)
            result[flag] = False if has_partial else (states[0][0] if known else False)
            result[flag + "_known"] = False if has_partial else known
            if not known and not explicit_total:
                result["total_tokens"] = None
        partial = partial or has_partial
    return partial


def _merge_turn_usages(turn_usages: list[dict | None], *,
                       input_includes_cached: bool,
                       output_includes_reasoning: bool) -> dict | None:
    """仅当所有 turn.completed 事件都提供某计数器时才求和。"""
    totals: dict[str, int | None] = {}
    for field in _COUNTER_FIELDS:
        if all(isinstance(usage, dict) and _valid_token_count(usage.get(field))
               for usage in turn_usages):
            totals[field] = sum(usage[field] for usage in turn_usages)  # type: ignore[index]
        else:
            totals[field] = None
    if all(value is None for value in totals.values()):
        return None
    result = _usage_result(totals, input_includes_cached=False,
                           output_includes_reasoning=False)
    explicit_total = totals.get("total_tokens") is not None
    partial = _merge_turn_semantics(result, turn_usages, explicit_total=explicit_total)
    if partial:
        result["usage_ambiguous"] = True
        if not explicit_total:
            result["total_tokens"] = None
    return result


def _structured_usage(text: str, *, input_includes_cached: bool,
                      output_includes_reasoning: bool) -> tuple[str, dict | None]:
    """返回三态 (absent/valid/invalid, usage)。"""
    try:
        documents = _parse_documents(text)
    except ValueError:
        return "invalid", None
    explicit_terminal: dict | None = None
    fallback_usage: dict | None = None
    turns: list[dict | None] = []
    single_doc = len(documents) == 1
    for doc in documents:
        doc_type = (
            doc.get("type")
            if isinstance(doc, dict) and isinstance(doc.get("type"), str)
            else None
        )
        try:
            usage = _document_usage(
                doc,
                input_includes_cached=input_includes_cached,
                output_includes_reasoning=output_includes_reasoning,
            )
        except ValueError:
            return "invalid", None
        if doc_type in _TERMINAL_TYPES:
            if usage is not None:
                explicit_terminal = usage
        elif doc_type == "turn.completed":
            turns.append(usage)
        elif doc_type in _PROGRESS_TYPES:
            continue
        elif usage is not None and single_doc:
            fallback_usage = usage
    if explicit_terminal is not None:
        return "valid", explicit_terminal
    if turns:
        merged = _merge_turn_usages(
            turns,
            input_includes_cached=input_includes_cached,
            output_includes_reasoning=output_includes_reasoning,
        )
        return ("valid", merged) if merged is not None else ("absent", None)
    if fallback_usage is not None:
        return "valid", fallback_usage
    return "absent", None


def _summary_total_tokens(stdout: str) -> int | None:
    match = _SUMMARY_PATTERN.search(stdout)
    if match is None:
        return None
    return int(match.group(1).replace(",", ""))


def _parse_stream(text: str, *, input_includes_cached: bool,
                  output_includes_reasoning: bool) -> tuple[str, dict | None]:
    """共同前置去围栏后解析结构化用量或 ``tokens used`` 摘要。"""
    cleaned = _strip_markdown_fences(text)
    state, structured = _structured_usage(
        cleaned,
        input_includes_cached=input_includes_cached,
        output_includes_reasoning=output_includes_reasoning,
    )
    if state != "absent":
        return state, structured
    total = _summary_total_tokens(cleaned)
    if total is None:
        return "absent", None
    return "valid", _usage_result(
        {"total_tokens": total},
        input_includes_cached=input_includes_cached,
        output_includes_reasoning=output_includes_reasoning,
    )


def _stderr_summary_mapping(stderr: str) -> dict:
    """整行匹配严格多字段 token 摘要；非法值或冲突别名 fail-closed。"""
    mapping: dict = {}
    for line in stderr.splitlines():
        if _STDERR_KEY_RE.search(line) is None:
            continue
        if _STDERR_LINE_RE.match(line) is None:
            raise ValueError("invalid_stderr_token_summary")
        for match in _STDERR_FIELD_RE.finditer(line):
            canon = _STDERR_TOKEN_KEY_ALIASES[match.group("key")]
            value = int(match.group("val").replace(",", ""))
            if canon in mapping and mapping[canon] != value:
                raise ValueError("conflicting_token_aliases")
            mapping[canon] = value
    return mapping


def _reconcile_stderr_summary_total(
    cleaned: str, usage: dict,
) -> tuple[str, dict | None]:
    """用 stderr 的 ``tokens used`` 总计核对/补全结构化用量，冲突即 fail-closed。"""
    summary_total = _summary_total_tokens(cleaned)
    if summary_total is None:
        return "valid", usage
    if usage["total_tokens"] is not None:
        if usage["total_tokens"] == summary_total:
            return "valid", usage
        explicit_total = any(re.search(r"\b" + re.escape(key) + r"\b", cleaned)
                             for key in _TOTAL_ALIASES)
        if explicit_total or usage["total_tokens"] > summary_total:
            return "invalid", None
        usage["total_tokens"] = summary_total
        return "valid", usage
    input_total = usage["input_tokens"]
    output_total = usage["output_tokens"]
    if (input_total is not None and output_total is not None
            and input_total + output_total > summary_total):
        return "invalid", None
    usage["total_tokens"] = summary_total
    return "valid", usage


def _parse_stderr(stderr: str, *, input_includes_cached: bool,
                  output_includes_reasoning: bool) -> tuple[str, dict | None]:
    """解析 stderr 的结构化用量、整行多字段摘要或 ``tokens used`` 总计。"""
    cleaned = _strip_markdown_fences(stderr)
    state, result = _structured_usage(
        cleaned,
        input_includes_cached=input_includes_cached,
        output_includes_reasoning=output_includes_reasoning,
    )
    if state == "invalid":
        return "invalid", None
    if state == "valid" and result is not None:
        return _reconcile_stderr_summary_total(cleaned, result)
    try:
        mapping = _stderr_summary_mapping(cleaned)
        parsed = _parse_usage_mapping(
            mapping,
            input_includes_cached=input_includes_cached,
            output_includes_reasoning=output_includes_reasoning,
        ) if mapping else None
    except ValueError:
        return "invalid", None
    if parsed is not None:
        return _reconcile_stderr_summary_total(cleaned, parsed)
    total = _summary_total_tokens(cleaned)
    if total is None:
        return "absent", None
    return "valid", _usage_result(
        {"total_tokens": total},
        input_includes_cached=input_includes_cached,
        output_includes_reasoning=output_includes_reasoning,
    )


def _stderr_split_acceptable(state: str, alt: dict | None, total: int) -> bool:
    if state != "valid" or alt is None:
        return False
    if alt["input_tokens"] is None or alt["output_tokens"] is None:
        return False
    if alt["input_tokens"] + alt["output_tokens"] > total:
        return False
    if alt["total_tokens"] is not None and alt["total_tokens"] != total:
        return False
    return True


def extract_runtime_token_usage(
    stdout: str | None,
    stderr: str | None = None,
    *,
    adapter_hint: str | None = None,
    input_includes_cached: bool | None = None,
    output_includes_reasoning: bool | None = None,
) -> dict:
    """解析 stdout（必要时 stderr）中的 usage 与 ``tokens used`` 摘要。"""
    input_includes_cached = (input_includes_cached, adapter_hint)
    output_includes_reasoning = (output_includes_reasoning, adapter_hint)
    stdout_state, stdout_usage = (
        _parse_stream(
            stdout,
            input_includes_cached=input_includes_cached,
            output_includes_reasoning=output_includes_reasoning,
        )
        if isinstance(stdout, str) and stdout.strip() else ("absent", None)
    )
    if stdout_state == "invalid":
        return unknown_usage()
    if stdout_state == "absent":
        if isinstance(stderr, str) and stderr.strip():
            state, usage = _parse_stderr(
                stderr,
                input_includes_cached=input_includes_cached,
                output_includes_reasoning=output_includes_reasoning,
            )
            return usage if state == "valid" else unknown_usage()
        return unknown_usage()
    if (stdout_usage["input_tokens"] is None
            and stdout_usage["output_tokens"] is None
            and stdout_usage["total_tokens"] is not None
            and isinstance(stderr, str) and stderr.strip()):
        state, alt = _parse_stderr(
            stderr,
            input_includes_cached=input_includes_cached,
            output_includes_reasoning=output_includes_reasoning,
        )
        if _stderr_split_acceptable(state, alt, stdout_usage["total_tokens"]):
            return alt  # type: ignore[return-value]
    return stdout_usage  # type: ignore[return-value]
