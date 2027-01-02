"""Layer 5: Session intent/message pruning and orphan projection cleanup helpers for ledger compaction."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.paths import is_reparse_point, reject_reparse_chain

_TERMINAL_INTENT_STATES = frozenset({"consumed", "expired", "cancelled", "rejected", "failed"})


def prune_stale_intents_and_messages(
    s_ledger: dict, keep_sids: set[str], *, now_ts: int, cutoff_sec: float,
) -> tuple[int, int]:
    old_intents = list(s_ledger.get("intents") or [])
    kept_intents: list[dict] = []
    for item in old_intents:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status") or "")
        stamp = item.get("updated_at") or item.get("consumed_at") or item.get("expires_at") or item.get("created_at")
        ts_val = int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None
        req_sid = str(item.get("requester_session_id") or item.get("from_session_id") or "")
        dst_sid = str(item.get("to_session_id") or "")
        aged = ts_val is not None and (now_ts - ts_val) >= cutoff_sec
        expired_terminal = status in _TERMINAL_INTENT_STATES and aged
        orphaned_sessions = bool(req_sid or dst_sid) and req_sid not in keep_sids and dst_sid not in keep_sids and aged
        if not (expired_terminal or orphaned_sessions):
            kept_intents.append(dict(item))
    old_msgs = list(s_ledger.get("messages") or [])
    kept_msgs: list[dict] = []
    for msg in old_msgs:
        if not isinstance(msg, Mapping):
            continue
        stamp = msg.get("sent_at") or msg.get("expires_at") or msg.get("created_at")
        ts_val = int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None
        src_sid = str(msg.get("from_session_id") or "")
        dst_sid = str(msg.get("to_session_id") or "")
        stale = (ts_val is not None and (now_ts - ts_val) >= cutoff_sec
                 and src_sid not in keep_sids and dst_sid not in keep_sids)
        if not stale:
            kept_msgs.append(dict(msg))
    dropped_i = len(old_intents) - len(kept_intents)
    dropped_m = len(old_msgs) - len(kept_msgs)
    if "intents" in s_ledger or kept_intents:
        s_ledger["intents"] = kept_intents
    if "messages" in s_ledger or kept_msgs:
        s_ledger["messages"] = kept_msgs
    return dropped_i, dropped_m


def cleanup_orphan_worktree_projections(rt_dir: Path, *, apply: bool = True) -> list[str]:
    wt_root = rt_dir / "derived-status" / "worktrees"
    if not wt_root.is_dir():
        return []
    cleaned: list[str] = []
    for child in sorted(wt_root.iterdir()):
        if not child.is_dir():
            continue
        wt_path_str: str | None = None
        for cand in (child / "worktree-meta.json", child / "status.json"):
            if cand.is_file():
                with contextlib.suppress(OSError, UnicodeError, json.JSONDecodeError):
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(data, Mapping) and isinstance(data.get("worktree_path"), str):
                        wt_path_str = data["worktree_path"]
                        break
        if wt_path_str and not Path(wt_path_str).exists():
            if not apply:
                cleaned.append(f"derived-status/worktrees/{child.name}")
                continue
            with contextlib.suppress(OSError, ValueError):
                reject_reparse_chain(child)
                shutil.rmtree(child)
                cleaned.append(f"derived-status/worktrees/{child.name}")
    return cleaned


def cleanup_archived_relay_manifests(
    rt_dir: Path, kept_sessions: Mapping[str, dict], dropped_sessions: Mapping[str, dict],
) -> list[str]:
    kept_rot_ids = {
        str((s.get("pending_rotation_intent") or {}).get("rotation_id") or "")
        for s in kept_sessions.values() if isinstance(s, Mapping)
    }
    cleaned: list[str] = []
    for srec in dropped_sessions.values():
        rot_id = str((srec.get("pending_rotation_intent") or {}).get("rotation_id") or "")
        if not rot_id or rot_id in kept_rot_ids:
            continue
        m_file = rt_dir / "relay-manifests" / f"{rot_id}.json"
        with contextlib.suppress(OSError, ValueError):
            reject_reparse_chain(m_file)
            if m_file.is_file():
                m_file.unlink()
                cleaned.append(f"relay-manifests/{rot_id}.json")
    return sorted(cleaned)


def cleanup_orphan_runtime_temp_files(
    rt_dir: Path, *, now_ts: int, min_age_sec: float = 300.0, apply: bool = True,
) -> list[str]:
    """Prune stale atomic-write ``*.tmp`` orphans inside the project runtime directory."""
    if not rt_dir.is_dir():
        return []
    cleaned: list[str] = []
    for cand in sorted(rt_dir.rglob("*.tmp")):
        with contextlib.suppress(OSError, ValueError):
            if is_reparse_point(cand) or not cand.is_file():
                continue
            if (float(now_ts) - float(cand.stat().st_mtime)) < float(min_age_sec):
                continue
            rel = cand.relative_to(rt_dir).as_posix()
            if not apply:
                cleaned.append(rel)
                continue
            reject_reparse_chain(cand)
            cand.unlink()
            cleaned.append(rel)
    return cleaned
