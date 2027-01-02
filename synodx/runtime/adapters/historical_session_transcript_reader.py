"""Layer 1: Read-only historical host session transcript reader for dry-run analytics.

Scans local Codex, Antigravity, and Claude Code JSONL transcripts without
writing any files, following symlinks, or opening sensitive host files. Raw user
prompt text is held only transiently in memory for in-process dry-run policy
classification and is never persisted by callers.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.adapters.historical_session_invocation_classifier import (
    HISTORICAL_SESSION_SOURCES,
    REVIEW_INVOCATION_KINDS,
    agy_tool_matches_project,
    build_target_project_keys,
    classify_synodx_invocation,
    matches_target_project,
    prompt_digest12,
)
from synodx.runtime.adapters.import_source_adapter import (
    is_sensitive_relative_path,
    is_within_root_no_symlink_escape,
    parse_timestamp,
)
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_AGY_WS_RE = re.compile(
    r"(?:Active Workspaces:\s*-\s*|Command Working Directory:\s*|"
    r"\[SynodX Onboarded Project Active:\s*`[^`]+`\s*\()([^\r\n\)]+)"
)
_CODEX_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<user_instructions>",
    "<collaboration_mode>",
    "<subagent_notification>",
    "<turn_aborted>",
)


def _safe_iter_jsonl(path: Path, max_lines: int = 20000):
    try:
        reject_reparse_chain(path)
        if is_reparse_point(path) or not path.is_file():
            return
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for idx, line in enumerate(handle):
                if idx >= max_lines:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except (OSError, ValueError):
        return


def _new_acc(source_id: str, session_id: str) -> dict:
    return {
        "source_id": source_id, "session_id": session_id, "started_at": None, "updated_at": None,
        "user_turns": [], "invocations": [], "turn_reviews": 0, "streak": 0,
        "max_turn_rev": 0, "max_streak": 0, "hook_inj": 0, "model_steps": 0,
        "in_tok": 0, "out_tok": 0, "cache_tok": 0,
    }


def _acc_touch_ts(acc: dict, ts: float | None) -> None:
    if ts is not None:
        acc["started_at"] = ts if acc["started_at"] is None else min(acc["started_at"], ts)
        acc["updated_at"] = ts if acc["updated_at"] is None else max(acc["updated_at"], ts)


def _acc_add_turn(acc: dict, text: str, ts: float | None) -> None:
    if text:
        acc["turn_reviews"] = acc["streak"] = 0
        acc["user_turns"].append({"prompt_text": text, "prompt_sha12": prompt_digest12(text), "timestamp": ts})


def _acc_add_tool(acc: dict, tool_name: object, raw_args: object) -> None:
    cat = classify_synodx_invocation(tool_name, raw_args)
    if not cat:
        return
    acc["invocations"].append(cat)
    if cat in REVIEW_INVOCATION_KINDS:
        acc["turn_reviews"] += 1
        acc["streak"] += 1
        acc["max_turn_rev"] = max(acc["max_turn_rev"], acc["turn_reviews"])
        acc["max_streak"] = max(acc["max_streak"], acc["streak"])
    elif cat == "wave_dispatch":
        acc["streak"] = 0


def _acc_finalize(acc: dict, *, matched: bool, path: Path) -> dict:
    if acc["updated_at"] is None:
        try:
            acc["updated_at"] = path.stat().st_mtime
        except OSError:
            acc["updated_at"] = None
    counts: dict[str, int] = {}
    for kind in acc["invocations"]:
        counts[kind] = counts.get(kind, 0) + 1
    sid = str(acc["session_id"])
    return {
        "source_id": acc["source_id"], "session_id": sid, "session_ref": sid[:12],
        "matched_project": matched, "started_at": acc["started_at"], "updated_at": acc["updated_at"],
        "user_turns": acc["user_turns"], "user_turn_count": len(acc["user_turns"]),
        "invocation_counts": counts,
        "review_call_count": sum(counts.get(k, 0) for k in REVIEW_INVOCATION_KINDS),
        "dispatch_call_count": counts.get("wave_dispatch", 0),
        "verify_or_status_count": counts.get("verify_or_status", 0),
        "max_reviews_per_user_turn": acc["max_turn_rev"],
        "max_consecutive_reviews": acc["max_streak"],
        "historical_hook_injections": acc["hook_inj"],
        "model_steps": acc["model_steps"],
        "token_totals": {"input_tokens": acc["in_tok"], "output_tokens": acc["out_tok"], "cached_tokens": acc["cache_tok"]},
    }


def _extract_codex_user_text(content: object) -> str:
    if not isinstance(content, list):
        return ""
    parts = [str(item.get("text") or "").strip() for item in content if isinstance(item, Mapping)]
    return "\n".join(t for t in parts if t and not any(t.startswith(p) for p in _CODEX_BOILERPLATE_PREFIXES)).strip()


def _parse_codex_file(
    path: Path, target_keys: set[str], id_cache: dict[str, set[str]],
    norm_cache: dict[str, str], *, keep_unmatched: bool,
) -> dict:
    acc = _new_acc("codex", path.stem)
    matched = False
    for row in _safe_iter_jsonl(path):
        ts = parse_timestamp(row.get("timestamp"))
        _acc_touch_ts(acc, ts)
        rtype, payload = row.get("type"), row.get("payload")
        if rtype == "session_meta" and isinstance(payload, Mapping):
            acc["session_id"] = str(payload.get("session_id") or payload.get("id") or acc["session_id"])
            matched = matches_target_project(payload.get("cwd"), target_keys, id_cache, norm_cache)
            _acc_touch_ts(acc, parse_timestamp(payload.get("timestamp")))
            if not matched and not keep_unmatched:
                return _acc_finalize(acc, matched=False, path=path)
        elif rtype == "response_item" and isinstance(payload, Mapping):
            ptype = payload.get("type")
            if ptype == "message" and payload.get("role") == "user":
                _acc_add_turn(acc, _extract_codex_user_text(payload.get("content")), ts)
            elif ptype == "message" and payload.get("role") == "assistant":
                acc["model_steps"] += 1
            elif ptype in ("custom_tool_call", "function_call"):
                _acc_add_tool(acc, payload.get("name"), payload.get("input") or payload.get("arguments"))
        elif rtype == "event_msg" and isinstance(payload, Mapping) and payload.get("type") == "token_count":
            info = (payload.get("info") or {}).get("total_token_usage")
            if isinstance(info, Mapping):
                acc["in_tok"] = max(acc["in_tok"], int(info.get("input_tokens") or 0))
                acc["out_tok"] = max(acc["out_tok"], int(info.get("output_tokens") or 0))
                acc["cache_tok"] = max(acc["cache_tok"], int(info.get("cached_input_tokens") or 0))
    return _acc_finalize(acc, matched=matched, path=path)


def _parse_antigravity_file(
    path: Path, conv_id: str, target_keys: set[str], id_cache: dict[str, set[str]], norm_cache: dict[str, str],
) -> dict:
    acc = _new_acc("antigravity", conv_id)
    matched = False
    for row in _safe_iter_jsonl(path):
        ts = parse_timestamp(row.get("created_at"))
        _acc_touch_ts(acc, ts)
        rtype, src, content = row.get("type"), row.get("source"), str(row.get("content") or "")
        if rtype == "SYSTEM_MESSAGE":
            if "injected by a PreInvocation hook" in content or (
                "injected by a SessionStart hook" in content and "SynodX" in content
            ):
                acc["hook_inj"] += 1
            if not matched and content:
                matched = any(
                    matches_target_project(m.group(1), target_keys, id_cache, norm_cache)
                    for m in _AGY_WS_RE.finditer(content)
                )
        elif rtype == "USER_INPUT" and src == "USER_EXPLICIT":
            m = _USER_REQ_RE.search(content)
            _acc_add_turn(acc, m.group(1).strip() if m else ("" if "<CONTEXT_SUMMARY>" in content else content.strip()), ts)
        elif src == "MODEL":
            acc["model_steps"] += 1
            acc["in_tok"] += int(row.get("input_tokens") or 0)
            acc["out_tok"] += int(row.get("output_tokens") or 0)
            acc["cache_tok"] += int(row.get("cache_read_tokens") or 0)
            for tc in row.get("tool_calls") or ():
                if isinstance(tc, Mapping):
                    raw_a = tc.get("args") or tc.get("arguments")
                    if not matched and agy_tool_matches_project(raw_a, target_keys, id_cache, norm_cache):
                        matched = True
                    _acc_add_tool(acc, tc.get("name"), raw_a)
    return _acc_finalize(acc, matched=matched, path=path)


def _parse_claude_file(
    path: Path, target_keys: set[str], id_cache: dict[str, set[str]], norm_cache: dict[str, str],
) -> dict:
    acc = _new_acc("claude-code", path.stem)
    cwd = None
    for row in _safe_iter_jsonl(path):
        ts = parse_timestamp(row.get("timestamp"))
        _acc_touch_ts(acc, ts)
        if row.get("sessionId") and acc["session_id"] == path.stem:
            acc["session_id"] = str(row["sessionId"])
        if row.get("cwd") and cwd is None:
            cwd = row.get("cwd")
        msg = row.get("message") if isinstance(row.get("message"), Mapping) else {}
        if row.get("type") == "user" or msg.get("role") == "user":
            raw_c = msg.get("content", row.get("content"))
            text = raw_c.strip() if isinstance(raw_c, str) else "\n".join(
                str(b.get("text") or "").strip() for b in (raw_c or ())
                if isinstance(b, Mapping) and b.get("type") == "text" and str(b.get("text") or "").strip()
            ).strip()
            if text and not text.startswith("<system-reminder>"):
                _acc_add_turn(acc, text, ts)
        elif row.get("type") == "assistant" or msg.get("role") == "assistant":
            acc["model_steps"] += 1
            usage = msg.get("usage") if isinstance(msg.get("usage"), Mapping) else {}
            acc["in_tok"] += int(usage.get("input_tokens") or 0)
            acc["out_tok"] += int(usage.get("output_tokens") or 0)
            acc["cache_tok"] += int(usage.get("cache_read_input_tokens") or 0)
            for blk in (msg.get("content") if isinstance(msg.get("content"), list) else ()):
                if isinstance(blk, Mapping) and blk.get("type") == "tool_use":
                    _acc_add_tool(acc, blk.get("name"), blk.get("input"))
    return _acc_finalize(acc, matched=matches_target_project(cwd, target_keys, id_cache, norm_cache), path=path)


def _discover_source_files(home: Path, src: str) -> list[tuple[Path, str]]:
    if src == "antigravity":
        brain = home / ".gemini" / "antigravity" / "brain"
        if not brain.is_dir() or is_reparse_point(brain):
            return []
        return [
            (child / ".system_generated" / "logs" / "transcript.jsonl", child.name)
            for child in sorted(brain.iterdir())
            if child.is_dir() and not is_reparse_point(child)
            and (child / ".system_generated" / "logs" / "transcript.jsonl").is_file()
            and is_within_root_no_symlink_escape(brain, child / ".system_generated" / "logs" / "transcript.jsonl")
        ]
    base_root, subdir = ((home / ".codex"), "sessions") if src == "codex" else ((home / ".claude"), "projects")
    target = base_root / subdir
    if not base_root.is_dir() or not target.is_dir() or not is_within_root_no_symlink_escape(base_root, target):
        return []
    found: list[tuple[Path, str]] = []
    for dirpath, _dirnames, filenames in os.walk(target, followlinks=False):
        for fname in sorted(filenames):
            if not fname.endswith(".jsonl") or (src == "codex" and not fname.startswith("rollout-")):
                continue
            cand = Path(dirpath) / fname
            rel = cand.relative_to(base_root).as_posix()
            if not is_sensitive_relative_path(rel) and is_within_root_no_symlink_escape(base_root, cand):
                found.append((cand, cand.stem))
    return found


def scan_historical_sessions_for_dry_run(
    project_root: Path | str,
    *,
    home_dir: Path | str | None = None,
    sources: Sequence[str] | None = None,
    window_days: int | float | None = 30,
    since_ts: float | None = None,
    now_ts: float | None = None,
    include_all_workspaces: bool = False,
) -> dict:
    """Scan local historical session logs read-only for target project dry-run statistics."""
    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    ref_now = time.time() if now_ts is None else float(now_ts)
    cutoff = float(since_ts) if since_ts is not None else (
        ref_now - float(window_days) * 86400.0 if window_days is not None else 0.0
    )
    wanted = [s for s in (sources or HISTORICAL_SESSION_SOURCES) if s in HISTORICAL_SESSION_SOURCES]
    id_cache: dict[str, set[str]] = {}
    norm_cache: dict[str, str] = {}
    target_keys = build_target_project_keys(project_root, id_cache, norm_cache)

    sessions: list[dict] = []
    source_stats: dict[str, dict] = {}
    for src in wanted:
        scanned = matched_cnt = window_cnt = 0
        for fpath, hint_id in _discover_source_files(home, src):
            try:
                mtime = fpath.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                continue
            scanned += 1
            parsed = (
                _parse_codex_file(fpath, target_keys, id_cache, norm_cache, keep_unmatched=include_all_workspaces)
                if src == "codex"
                else _parse_antigravity_file(fpath, hint_id, target_keys, id_cache, norm_cache) if src == "antigravity"
                else _parse_claude_file(fpath, target_keys, id_cache, norm_cache)
            )
            eff_ts = parsed["updated_at"] if parsed["updated_at"] is not None else mtime
            if eff_ts < cutoff:
                continue
            window_cnt += 1
            if parsed["matched_project"] or include_all_workspaces:
                if parsed["matched_project"]:
                    matched_cnt += 1
                sessions.append(parsed)
        source_stats[src] = {
            "source_id": src, "files_scanned_in_window": scanned,
            "sessions_in_window": window_cnt, "matched_project_sessions": matched_cnt,
        }
    sessions.sort(key=lambda s: float(s.get("updated_at") or 0.0), reverse=True)
    return {"sources_checked": wanted, "source_scan_summary": source_stats, "sessions": sessions}
