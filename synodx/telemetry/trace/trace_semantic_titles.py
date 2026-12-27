"""Extracted submodule ``trace_semantic_titles`` from ``trace_lane_registry.py``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from synodx.storage.analytics import dispatch_analytics as _dispatch_analytics
from synodx.policy.trace.trace_unified_helpers import _text

from synodx.telemetry.trace.trace_lane_constants import (
    _INTEGRATION_SEMANTIC_TITLE,
    _merge_missing,
    _semantic_role_label,
    _semantic_titles_from_sha,
)


def _sanitize_semantic_title(value: object, *, max_len: int = 120) -> str | None:
    """WP-S1 shared contract, with a compatible fallback before WP-S1 lands."""
    func = getattr(_dispatch_analytics, "sanitize_semantic_title", None)
    if func is not None:
        return func(value, max_len=max_len)
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    text = re.sub(r"^[#*\-\s]+", "", text)
    text = re.sub(r"[A-Za-z]:[\\/][^\s]+", "[path]", text)
    text = re.sub(r"(?:/(?:Users|home|tmp)/[^\s]+)", "[path]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{6,}\b", "[redacted]", text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", text)
    text = re.sub(
        r"(?i)\b(api_key|token)\s*=\s*[^\s]+", r"\1=[redacted]", text)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > max_len:
        text = text[: max(0, max_len - 1)].rstrip() + "…"
    return text or None


_DISPLAY_TITLE_BOILERPLATE_PREFIXES = (
    r"最终锚点关闭复核（[^）]*）[：:]\s*",
    r"最终锚点关闭复核[：:]\s*",
    r"冻结实施计划\s+v\d+(?:\.\d+)*[：:]\s*",
    r"P\d+\s*切片方案\s+v\d+(?:\.\d+)*[：:]\s*",
)


_INTEGRATION_DISPLAY_TITLE = "跨包集成验收"


_INTEGRATION_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])__integration__(?![A-Za-z0-9_])")


_AUDIT_ROLE_RE = re.compile(
    r"^(?:REVIEW|SUP(?:ERVISOR|ERVISION)?|ADVISORY)(?:[-_\d]|$)")


def _clean_display_title_text(value: object) -> str:
    """One-way clean of a display title; never returns the raw unsafe text."""
    text = _text(value)
    if text is None:
        return ""
    text = text.replace("`", "")
    stripped = True
    while stripped:
        stripped = False
        for pattern in _DISPLAY_TITLE_BOILERPLATE_PREFIXES:
            match = re.match(pattern, text)
            if match:
                text = text[match.end():]
                stripped = True
    text = _INTEGRATION_TOKEN_RE.sub(_INTEGRATION_DISPLAY_TITLE, text)
    text = " ".join(text.split())
    return _sanitize_semantic_title(text) or ""


def _format_concise_display_title(
    span: Mapping, record: Mapping, *, task_title: str | None,
    wp_title: str | None, slice_title: str | None,
) -> str:
    """Pick a concise, sanitized display title with exact audit boundaries."""
    clean_wp = _clean_display_title_text(wp_title)
    clean_task = _clean_display_title_text(task_title)
    clean_slice = _clean_display_title_text(slice_title)
    raw_wp_id = _text(span.get("wp_id")) or _text(record.get("wp_id"))
    clean_wp_id = _clean_display_title_text(raw_wp_id)
    raw_detail = span.get("raw_detail")
    rd = raw_detail if isinstance(raw_detail, Mapping) else {}
    role_str = str(
        span.get("role") or record.get("role") or rd.get("role") or ""
    ).strip().upper()
    track_str = str(span.get("track_id") or "").strip().lower()
    is_audit = (
        track_str in (
            "cli_dispatch:review", "cli_dispatch:supervision",
            "cli_dispatch:advisory",
        )
        or bool(_AUDIT_ROLE_RE.match(role_str))
    )
    if is_audit:
        if (raw_wp_id == "__integration__"
                or clean_wp == _INTEGRATION_DISPLAY_TITLE):
            candidate = _INTEGRATION_DISPLAY_TITLE
        elif clean_wp:
            if clean_wp_id and not re.match(
                    rf"^{re.escape(clean_wp_id)}(?![A-Za-z0-9_])", clean_wp):
                candidate = f"{clean_wp_id} · {clean_wp}"
            else:
                candidate = clean_wp
        elif clean_task:
            candidate = clean_task
        elif clean_slice:
            candidate = clean_slice
        else:
            candidate = _clean_display_title_text(span.get("label"))
    else:
        if clean_task and clean_task != clean_wp_id:
            candidate = clean_task
        elif (raw_wp_id == "__integration__"
              or clean_wp == _INTEGRATION_DISPLAY_TITLE):
            candidate = _INTEGRATION_DISPLAY_TITLE
        elif clean_wp:
            candidate = clean_wp
        elif clean_slice:
            candidate = clean_slice
        else:
            candidate = _clean_display_title_text(span.get("label"))
    return _clean_display_title_text(candidate)


def _semantic_conflicted_dirs(catalog: Mapping) -> set:
    """Request dirs holding >1 anchor digest are conflicts even if truncated."""
    return {
        dir_name
        for dir_name, shas in (catalog.get("dir_anchor_shas") or {}).items()
        if len(shas or ()) > 1
    }


def _semantic_titles_from_approved(catalog: Mapping, plan_id: str,
                                   wp_id: str | None, *,
                                   slice_id: str | None = None) -> dict:
    approved = catalog.get("approved_shas") or {}
    base = re.sub(r"-v\d+(?:\.\d+)*$", "", plan_id) if plan_id else ""
    keys = {key for key in (plan_id, base) if key}
    if plan_id and plan_id in approved:
        shas = set(approved.get(plan_id) or ())
    elif base and base in approved:
        shas = set(approved.get(base) or ())
    else:
        shas = set()
        for dir_name, sha in catalog.get("manifest_anchors") or ():
            if dir_name in keys:
                shas.add(sha)
    # An explicitly conflicting plan_id or request dir must never be rescued
    # by the slice fallback, even when truncation left a single loaded sha.
    # A versioned plan_id whose base differs from the conflicting dir name must
    # not release a lone sha that actually belongs to that conflicted dir.
    conflicted = _semantic_conflicted_dirs(catalog)
    dir_anchors = catalog.get("dir_anchor_shas") or {}
    conflicted_shas: set = set()
    for dir_name in conflicted:
        conflicted_shas |= set(dir_anchors.get(dir_name) or ())
    explicit_conflict = (
        any(key in conflicted or len(approved.get(key) or ()) > 1
            for key in keys)
        or any(sha in conflicted_shas for sha in shas)
    )
    if explicit_conflict:
        return {}
    if len(shas) != 1:
        slice_shas = catalog.get("slice_approved_shas") or {}
        if slice_id and slice_id in slice_shas:
            shas = {slice_shas[slice_id]}
    if len(shas) != 1:
        return {}
    return _semantic_titles_from_sha(
        catalog, plan_id, next(iter(shas)), wp_id,
        require_ledger_plan=False)


def _semantic_titles_from_slice(catalog: Mapping, slice_id: str | None,
                                wp_id: str | None) -> dict:
    out: dict = {}
    if not slice_id:
        return out
    slice_titles = set(
        (catalog.get("slice_title_index") or {}).get(slice_id) or ())
    if len(slice_titles) > 1:
        return {}
    wp_titles: set = set()
    if wp_id:
        pair_index = catalog.get("pair_wp_title_index") or {}
        wp_titles = set(pair_index.get((slice_id, wp_id)) or ())
        if len(wp_titles) > 1:
            return {}
    if len(slice_titles) == 1:
        out["slice_title"] = next(iter(slice_titles))
    if len(wp_titles) == 1:
        out["wp_title"] = next(iter(wp_titles))
    return out


def _enrich_span_semantics(span: dict, record: Mapping,
                           catalog: object) -> dict:
    """Self-contained five-level semantic projection with one-way title cleaning."""
    if not isinstance(record, Mapping):
        return span
    if not isinstance(catalog, Mapping):
        catalog = {}
    role = _text(record.get("role"))
    if role:
        span["role_label"] = _semantic_role_label(role)
    elif (not span.get("role_label")
          and span.get("source_kind") in ("cli_dispatch", "watched_exec")):
        span["role_label"] = _semantic_role_label(None)
    verdict = _text(record.get("verdict")) or _text(record.get("audit_verdict"))
    if verdict and verdict.upper() != "UNKNOWN":
        span["audit_verdict"] = verdict
    has_explicit_summary = any(
        _text(candidate) is not None
        for candidate in (
            record.get("task_summary"),
            record.get("summary"),
            span.get("task_summary"),
        )
    )
    summary = (
        _clean_display_title_text(record.get("task_summary"))
        or _clean_display_title_text(record.get("summary"))
        or _clean_display_title_text(span.get("task_summary"))
    )
    if summary:
        span["task_summary"] = summary
    else:
        span.pop("task_summary", None)
    titles: dict = {}
    for key in ("task_title", "wp_title", "slice_title"):
        value = _sanitize_semantic_title(record.get(key))
        if value:
            titles[key] = value
    dispatch_id = None
    if span.get("source_kind") in ("cli_dispatch", "watched_exec"):
        dispatch_id = (
            _text(record.get("dispatch_id"))
            or _text(span.get("source_record_id")))
    if dispatch_id and not titles.get("task_title"):
        value = (catalog.get("dispatch_titles") or {}).get(dispatch_id)
        if value:
            titles["task_title"] = _sanitize_semantic_title(value) or value
    plan_id = _text(span.get("plan_id")) or _text(record.get("plan_id"))
    digest = (_text(span.get("plan_anchor_digest"))
              or _text(record.get("plan_anchor_digest")))
    wp_id = _text(span.get("wp_id")) or _text(record.get("wp_id"))
    slice_id = _text(span.get("slice_id")) or _text(record.get("slice_id"))
    exact = False
    if plan_id and digest:
        found = _semantic_titles_from_sha(catalog, plan_id, digest, wp_id)
        if found:
            exact = True
            titles = _merge_missing(titles, found)
    if not exact and (plan_id or slice_id):
        found = _semantic_titles_from_approved(
            catalog, plan_id, wp_id, slice_id=slice_id)
        if found:
            exact = True
            titles = _merge_missing(titles, found)
    if not exact and not catalog.get("catalog_truncated"):
        titles = _merge_missing(
            titles, _semantic_titles_from_slice(catalog, slice_id, wp_id))
    if wp_id == "__integration__" and not titles.get("wp_title"):
        titles["wp_title"] = _INTEGRATION_SEMANTIC_TITLE
    for key in ("task_title", "wp_title", "slice_title"):
        value = _clean_display_title_text(titles.get(key))
        if value:
            span[key] = value
        else:
            span.pop(key, None)
    if (not has_explicit_summary and not span.get("task_summary")
            and span.get("task_title")
            and span.get("wp_title")
            and span.get("task_title") != span.get("wp_title")):
        span["task_summary"] = span["task_title"]
    span["display_title"] = _format_concise_display_title(
        span, record,
        task_title=span.get("task_title"),
        wp_title=span.get("wp_title"),
        slice_title=span.get("slice_title"),
    )
    if isinstance(span.get("label"), str):
        span["label"] = _clean_display_title_text(span["label"])
    return span
