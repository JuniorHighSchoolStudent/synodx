"""Layer 2: Pure, cache-friendly four-segment context compiler (`compiled-context/1`)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

COMPILED_CONTEXT_SCHEMA = "compiled-context/1"

_BANNED_META_KEYS = frozenset({
    "wall_time", "wall_ts", "timestamp", "now_ts", "created_at", "updated_at",
    "attempt_id", "random_uuid", "uuid", "nonce", "temp_dir", "tmp_dir", "workdir_tmp",
})
_DYNAMIC_SLOT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("uuid_in_controlled_slot", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)),
    ("iso_timestamp_in_controlled_slot", re.compile(r"\b20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")),
    ("temp_path_in_controlled_slot", re.compile(r"(?:[A-Za-z]:\\Users\\|/tmp/|/var/folders/|coop-turn-|coop-probe-)", re.IGNORECASE)),
)


class ContextCompilerError(ValueError):
    """Fail-closed compiler error for protected overflow or slot contamination."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _truncate_utf8_chars(text: str, max_bytes: int) -> str:
    """Truncate string on valid UTF-8 character boundary never exceeding max_bytes."""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    clipped = raw[:max_bytes]
    while clipped:
        try:
            return clipped.decode("utf-8")
        except UnicodeDecodeError:
            clipped = clipped[:-1]
    return ""


def _audit_controlled_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Provenance guard strictly scoped to compiler-owned Seg0/Seg1 metadata slots.

    Never scans frozen user plan markdown or repository source blocks with global
    regexes so legitimate dates, UUIDs, paths, and non-ASCII text remain intact.
    """
    violations: list[dict[str, str]] = []
    checked_slots: list[str] = []
    for key in sorted(metadata.keys(), key=str):
        k_str = str(key).strip()
        checked_slots.append(k_str)
        if k_str.lower() in _BANNED_META_KEYS:
            violations.append({"slot": k_str, "code": "dynamic_slot_contamination", "reason": "banned_dynamic_key"})
            continue
        val = metadata[key]
        if val is None:
            continue
        text = str(val)
        for reason, pattern in _DYNAMIC_SLOT_PATTERNS:
            if pattern.search(text):
                violations.append({"slot": k_str, "code": "dynamic_slot_contamination", "reason": reason})
                break
    return {"ok": not violations, "checked_slots": checked_slots, "violations": violations}


def _render_seg1(controlled_metadata: Mapping[str, Any], frozen_blocks: Mapping[str, str]) -> str:
    lines: list[str] = []
    if controlled_metadata:
        lines.append("## Frozen Context Metadata")
        for key in sorted(controlled_metadata.keys(), key=str):
            val = controlled_metadata[key]
            if val is not None:
                lines.append(f"- {key}: {val}")
        lines.append("")
    for block_key in sorted(frozen_blocks.keys(), key=str):
        body = str(frozen_blocks[block_key] or "").strip()
        if body:
            lines.append(f"## {block_key}")
            lines.append(body)
            lines.append("")
    return "\n".join(lines).rstrip()


def _normalize_seg2_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ContextCompilerError("invalid_context_input", f"seg2 item {idx} must be a mapping")
        ref_id = str(item.get("ref_id") or f"item-{idx:04d}").strip()
        prio = item.get("priority", 100)
        if isinstance(prio, bool) or not isinstance(prio, int):
            raise ContextCompilerError("invalid_context_input", f"seg2 priority must be int for {ref_id}")
        content = str(item.get("content") or "")
        normalized.append({
            "ref_id": ref_id,
            "priority": prio,
            "content": content,
            "sha256": str(item.get("sha256") or _sha256_text(content)),
        })
    normalized.sort(key=lambda row: (row["priority"], row["ref_id"]))
    return normalized


def _compile_seg2(
    items: list[dict[str, Any]],
    remaining_bytes: int | None,
    remaining_chars: int | None,
) -> tuple[str, list[dict[str, Any]], bool]:
    if not items:
        return "", [], False
    rendered_parts: list[str] = []
    omitted_refs: list[dict[str, Any]] = []
    truncated = False
    used_bytes = 0
    used_chars = 0
    for item in items:
        header = f"### [{item['ref_id']}] (sha256={item['sha256'][:12]})\n"
        full_block = header + item["content"]
        sep = "\n\n" if rendered_parts else ""
        candidate = sep + full_block
        cand_bytes = _utf8_len(candidate)
        cand_chars = len(candidate)
        fits_bytes = remaining_bytes is None or (used_bytes + cand_bytes) <= remaining_bytes
        fits_chars = remaining_chars is None or (used_chars + cand_chars) <= remaining_chars
        if fits_bytes and fits_chars:
            rendered_parts.append(full_block)
            used_bytes += cand_bytes
            used_chars += cand_chars
            continue
        truncated = True
        prefix = sep + header
        avail_b = None if remaining_bytes is None else remaining_bytes - used_bytes - _utf8_len(prefix)
        avail_c = None if remaining_chars is None else remaining_chars - used_chars - len(prefix)
        marker = "\n...[truncated]"
        min_room_b = _utf8_len(marker) + 1
        min_room_c = len(marker) + 1
        can_partial = (
            (avail_b is None or avail_b >= min_room_b)
            and (avail_c is None or avail_c >= min_room_c)
        )
        if can_partial:
            kept = item["content"]
            if avail_c is not None:
                kept = kept[: max(0, avail_c - len(marker))]
            if avail_b is not None:
                kept = _truncate_utf8_chars(kept, max(0, avail_b - _utf8_len(marker)))
            if kept:
                part = header + kept + marker
                rendered_parts.append(part)
                used_bytes += _utf8_len(sep + part)
                used_chars += len(sep + part)
                omitted_refs.append({
                    "ref_id": item["ref_id"],
                    "reason": "budget_truncated",
                    "original_bytes": _utf8_len(item["content"]),
                    "kept_bytes": _utf8_len(kept),
                })
                continue
        omitted_refs.append({
            "ref_id": item["ref_id"],
            "reason": "budget_omitted",
            "original_bytes": _utf8_len(item["content"]),
            "kept_bytes": 0,
        })
    return "\n\n".join(rendered_parts), omitted_refs, truncated


def _compile_seg3(
    recent_turns: Sequence[Mapping[str, Any]],
    *,
    max_turns: int,
    remaining_bytes: int | None,
    remaining_chars: int | None,
) -> tuple[str, list[dict[str, Any]], bool]:
    if not recent_turns or max_turns <= 0:
        return "", [], bool(recent_turns)
    window = list(recent_turns[-max_turns:])
    dropped_count = max(0, len(recent_turns) - len(window))
    omitted: list[dict[str, Any]] = []
    if dropped_count:
        omitted.append({"ref_id": "seg3.window_head", "reason": "sliding_window_trimmed", "dropped_turns": dropped_count})
    kept_blocks: list[str] = []
    used_b = 0
    used_c = 0
    truncated = dropped_count > 0
    for idx, turn in enumerate(reversed(window)):
        role = str(turn.get("role") or "turn")
        text = str(turn.get("content") or "").strip()
        block = f"[{role}] {text}"
        sep = "\n" if kept_blocks else ""
        cand_b = _utf8_len(sep + block)
        cand_c = len(sep + block)
        if ((remaining_bytes is not None and used_b + cand_b > remaining_bytes)
                or (remaining_chars is not None and used_c + cand_c > remaining_chars)):
            truncated = True
            omitted.append({"ref_id": f"seg3.turn-{len(window) - 1 - idx}", "reason": "budget_omitted", "original_bytes": _utf8_len(block), "kept_bytes": 0})
            continue
        kept_blocks.append(block)
        used_b += cand_b
        used_c += cand_c
    kept_blocks.reverse()
    return "\n".join(kept_blocks), omitted, truncated


def _build_compiled_payload(
    *, protocol_family: str, resolved_epoch: str, compiled_prefix_sha256: str,
    transport_prefix_text: str | None, provider_cache_read_tokens: int | None,
    compiled_text: str, seg0: str, seg1: str, seg2_text: str, seg3_text: str,
    protected_bytes: int, total_bytes: int, total_chars: int,
    max_bytes: int | None, max_chars: int | None, truncated: bool,
    omitted_refs: list[dict[str, Any]], authoritative_binding_digests: Mapping[str, str] | None,
    provenance_audit: dict[str, Any],
) -> dict[str, Any]:
    transport_sha = _sha256_text(transport_prefix_text) if isinstance(transport_prefix_text, str) else None
    cache_tokens = provider_cache_read_tokens if (type(provider_cache_read_tokens) is int and provider_cache_read_tokens >= 0) else None
    bindings = {str(k): str(v) for k, v in sorted((authoritative_binding_digests or {}).items(), key=lambda kv: str(kv[0]))}
    return {
        "schema": COMPILED_CONTEXT_SCHEMA, "protocol_family": str(protocol_family),
        "prefix_epoch": resolved_epoch, "compiled_prefix_sha256": compiled_prefix_sha256,
        "transport_prefix_sha256": transport_sha, "provider_cache_read_tokens": cache_tokens,
        "compiled_text": compiled_text,
        "segments": {
            "seg0_sha256": _sha256_text(seg0), "seg1_sha256": _sha256_text(seg1),
            "seg2_sha256": _sha256_text(seg2_text), "seg3_sha256": _sha256_text(seg3_text),
            "seg0_bytes": _utf8_len(seg0), "seg1_bytes": _utf8_len(seg1),
            "seg2_bytes": _utf8_len(seg2_text), "seg3_bytes": _utf8_len(seg3_text),
            "seg3_log_separated": True,
        },
        "protected_bytes": protected_bytes, "total_bytes": total_bytes, "total_chars": total_chars,
        "max_bytes": max_bytes, "max_chars": max_chars, "truncated": truncated,
        "omitted_refs": omitted_refs, "authoritative_binding_digests": bindings,
        "provenance_audit": provenance_audit,
    }


def compile_context(
    *, seg0_static_rules: str, seg1_frozen_blocks: Mapping[str, str] | None = None,
    seg1_controlled_metadata: Mapping[str, Any] | None = None,
    seg2_working_items: Sequence[Mapping[str, Any]] = (),
    seg3_recent_turns: Sequence[Mapping[str, Any]] = (),
    required_turn_envelope: str = "", authoritative_binding_digests: Mapping[str, str] | None = None,
    max_bytes: int | None = None, max_chars: int | None = None,
    seg3_max_turns: int = 8, protocol_family: str = "generic",
    prefix_epoch: str | None = None, transport_prefix_text: str | None = None,
    provider_cache_read_tokens: int | None = None, fail_on_dynamic_slot: bool = True,
) -> dict[str, Any]:
    """Compile deterministic four-segment cache-friendly prompt with fail-closed budget guards."""
    if not isinstance(seg0_static_rules, str):
        raise ContextCompilerError("invalid_context_input", "seg0_static_rules must be str")
    if max_bytes is not None and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0):
        raise ContextCompilerError("invalid_context_input", "max_bytes must be positive int or None")
    if max_chars is not None and (isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0):
        raise ContextCompilerError("invalid_context_input", "max_chars must be positive int or None")

    controlled = dict(seg1_controlled_metadata or {})
    provenance_audit = _audit_controlled_metadata(controlled)
    if fail_on_dynamic_slot and not provenance_audit["ok"]:
        raise ContextCompilerError("dynamic_slot_contamination", json.dumps(provenance_audit["violations"], ensure_ascii=False))

    seg0 = seg0_static_rules.strip()
    seg1 = _render_seg1(controlled, dict(seg1_frozen_blocks or {}))
    prefix_text = "\n\n".join(part for part in (seg0, seg1) if part)
    compiled_prefix_sha256 = _sha256_text(prefix_text)
    resolved_epoch = str(prefix_epoch).strip() if isinstance(prefix_epoch, str) and prefix_epoch.strip() else f"pe-{compiled_prefix_sha256[:16]}"
    envelope = required_turn_envelope.strip()

    protected_join = "\n\n".join(part for part in (prefix_text, envelope) if part)
    protected_bytes, protected_chars = _utf8_len(protected_join), len(protected_join)
    if (max_bytes is not None and protected_bytes > max_bytes) or (max_chars is not None and protected_chars > max_chars):
        raise ContextCompilerError(
            "protected_context_over_budget",
            f"Protected Seg0+Seg1+envelope ({protected_bytes}B/{protected_chars}c) exceeds budget ({max_bytes}B/{max_chars}c)",
        )

    rem_b = None if max_bytes is None else max(0, max_bytes - protected_bytes - 4)
    rem_c = None if max_chars is None else max(0, max_chars - protected_chars - 4)
    seg2_text, seg2_omitted, seg2_trunc = _compile_seg2(_normalize_seg2_items(seg2_working_items), rem_b, rem_c)
    if seg2_text:
        if rem_b is not None:
            rem_b = max(0, rem_b - _utf8_len(seg2_text) - 2)
        if rem_c is not None:
            rem_c = max(0, rem_c - len(seg2_text) - 2)
    seg3_text, seg3_omitted, seg3_trunc = _compile_seg3(
        seg3_recent_turns, max_turns=seg3_max_turns, remaining_bytes=rem_b, remaining_chars=rem_c,
    )
    compiled_text = "\n\n".join(part for part in (prefix_text, seg2_text, seg3_text, envelope) if part)
    total_bytes, total_chars = _utf8_len(compiled_text), len(compiled_text)
    if (max_bytes is not None and total_bytes > max_bytes) or (max_chars is not None and total_chars > max_chars):
        raise ContextCompilerError("context_budget_overflow", f"Compiled context {total_bytes}B/{total_chars}c > {max_bytes}B/{max_chars}c")

    return _build_compiled_payload(
        protocol_family=protocol_family, resolved_epoch=resolved_epoch,
        compiled_prefix_sha256=compiled_prefix_sha256, transport_prefix_text=transport_prefix_text,
        provider_cache_read_tokens=provider_cache_read_tokens, compiled_text=compiled_text,
        seg0=seg0, seg1=seg1, seg2_text=seg2_text, seg3_text=seg3_text,
        protected_bytes=protected_bytes, total_bytes=total_bytes, total_chars=total_chars,
        max_bytes=max_bytes, max_chars=max_chars, truncated=bool(seg2_trunc or seg3_trunc),
        omitted_refs=[*seg2_omitted, *seg3_omitted], authoritative_binding_digests=authoritative_binding_digests,
        provenance_audit=provenance_audit,
    )


def verify_deterministic_dual_compile(
    compile_kwargs_a: Mapping[str, Any],
    compile_kwargs_b: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run two independent compilations and prove 100% byte-for-byte prefix & output equality."""
    first = compile_context(**dict(compile_kwargs_a))
    second = compile_context(**dict(compile_kwargs_a if compile_kwargs_b is None else compile_kwargs_b))
    prefix_equal = first["compiled_prefix_sha256"] == second["compiled_prefix_sha256"]
    bytes_equal = first["compiled_text"].encode("utf-8") == second["compiled_text"].encode("utf-8")
    return {
        "deterministic": bool(prefix_equal and bytes_equal),
        "prefix_equal": prefix_equal,
        "bytes_equal": bytes_equal,
        "compiled_prefix_sha256_a": first["compiled_prefix_sha256"],
        "compiled_prefix_sha256_b": second["compiled_prefix_sha256"],
        "first": first,
        "second": second,
    }
