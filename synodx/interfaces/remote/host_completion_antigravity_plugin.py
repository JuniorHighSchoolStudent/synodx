"""Layer 6 optional plugin: Antigravity ``HostSessionCompletionAdapter``.

Isolated strictly in Layer 6 outer interfaces so Layer 1-5 kernel modules stay
100% IDE- and vendor-neutral. Unloading or disabling cleanly returns ``unknown``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.adapters.host_completion_adapter import (
    register_host_completion_adapter,
    unregister_host_completion_adapter,
    unknown_host_completion_probe,
)

ANTIGRAVITY_ADAPTER_ID = "antigravity"
_RUN_STATE_MAP = {
    "RUN_STATE_IDLE": "idle",
    "RUN_STATE_RUNNING": "running",
    "RUN_STATE_CANCELLING": "cancelling",
}


def _count_unfinished_transcript_tasks(transcript_path: Path | None) -> int | None:
    if transcript_path is None or not Path(transcript_path).is_file():
        return None
    started: set[str] = set()
    finished: set[str] = set()
    try:
        for line in Path(transcript_path).read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, Mapping):
                continue
            tid = str(row.get("taskId") or row.get("task_id") or "").strip()
            event = str(row.get("event") or row.get("status") or "").lower()
            if tid and ("background" in event or "started" in event):
                started.add(tid)
            if tid and any(k in event for k in ("finished", "completed", "failed", "killed")):
                finished.add(tid)
    except (OSError, ValueError):
        return None
    return len(started - finished)


class AntigravityHostCompletionAdapter:
    """Optional adapter inspecting caller-supplied ConversationService state + transcript."""

    adapter_id = ANTIGRAVITY_ADAPTER_ID

    def probe_session(self, session_id: str, **kwargs) -> dict:
        conversations: Sequence[Mapping] | None = kwargs.get("host_conversations")
        transcript_raw = kwargs.get("transcript_path")
        transcript = Path(transcript_raw) if transcript_raw else None
        if not conversations:
            return unknown_host_completion_probe(
                self.adapter_id, reason="host_conversations_not_supplied")
        match = next(
            (row for row in conversations
             if isinstance(row, Mapping)
             and str(row.get("id") or row.get("conversationId") or "") == session_id),
            None,
        )
        if match is None:
            return unknown_host_completion_probe(
                self.adapter_id, reason="conversation_not_found")
        raw_state = str(match.get("runState") or match.get("run_state") or "")
        host_state = _RUN_STATE_MAP.get(raw_state, "unknown")
        bg_count = _count_unfinished_transcript_tasks(transcript)
        return {
            "adapter_id": self.adapter_id,
            "host_state": host_state,
            "active_background_tasks": bg_count,
            "available": host_state != "unknown",
        }

    def launch_idle_session(self, **kwargs) -> dict:
        _ = kwargs
        return {
            "launched": False,
            "reason": "delegated_to_host_conversation_service",
            "adapter_id": self.adapter_id,
        }


def register_antigravity_completion_adapter() -> None:
    """Opt-in registration of the Antigravity host completion adapter."""
    register_host_completion_adapter(
        ANTIGRAVITY_ADAPTER_ID, AntigravityHostCompletionAdapter())


def unregister_antigravity_completion_adapter() -> bool:
    """Opt-out removal of the Antigravity host completion adapter."""
    return unregister_host_completion_adapter(ANTIGRAVITY_ADAPTER_ID)
