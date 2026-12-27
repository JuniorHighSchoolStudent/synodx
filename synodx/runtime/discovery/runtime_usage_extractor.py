"""Layer 1: 从 runtime stdout 提取 token usage 的忠实解析器。

只依赖标准库，不导入任何上层模块。未知、缺失或非法计数一律保持 ``unknown``，
绝不把缺失子计数补成 ``0``；提取到至少一个非负整数计数时才标记
``usage_source="runtime_reported"``。
"""

from __future__ import annotations

import re

from synodx.runtime.discovery.runtime_usage_parsers import (
    _COUNTER_FIELDS,
    _PROGRESS_TYPES,
    _STDERR_FIELD_RE,
    _STDERR_KEY_RE,
    _STDERR_LINE_RE,
    _STDERR_TOKEN_KEY_ALIASES,
    _SUMMARY_PATTERN,
    _TERMINAL_TYPES,
    _TOTAL_ALIASES,
    _usage_result,
    _valid_token_count,
    unknown_usage,
    USAGE_SCHEMA,
    native_pos_int,
    native_cost_from_ticks,
    native_first_count,
    native_usage_semantics,
    native_total_tokens,
    native_explicit_total_tokens,
)
from synodx.runtime.discovery.runtime_usage_pricing import (
    _document_usage,
    _parse_documents,
    _parse_usage_mapping,
    _strip_markdown_fences,
)

from synodx.runtime.discovery import (
    runtime_usage_parsers as _runtime_usage_parsers,
    runtime_usage_pricing as _runtime_usage_pricing,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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


install_facade_bridge(__name__, (_runtime_usage_parsers, _runtime_usage_pricing))
