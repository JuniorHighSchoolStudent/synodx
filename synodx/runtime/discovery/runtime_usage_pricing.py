"""Extracted submodule ``runtime_usage_pricing`` from ``runtime_usage_extractor.py``."""

from __future__ import annotations

import json

from synodx.runtime.discovery.runtime_usage_parsers import (
    _CACHED_ALIASES,
    _CACHED_NESTED_PATHS,
    _DETAIL_KEYS,
    _ENVELOPE_KEYS,
    _FENCE_OPEN,
    _INPUT_ALIASES,
    _OUTPUT_ALIASES,
    _REASONING_ALIASES,
    _REASONING_NESTED_PATHS,
    _SHORT_ALIASES,
    _STRUCTURED_KEYS,
    _TOTAL_ALIASES,
    _USAGE_CONTAINER_KEYS,
    _USAGE_KEYWORDS,
    _usage_result,
    _valid_token_count,
)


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
