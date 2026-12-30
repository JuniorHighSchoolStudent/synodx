"""Layer 1: brand-neutral host session completion adapter protocol and registry.

Zero IDE, desktop, or model-vendor hardcoding. Unknown or unregistered hosts
always report ``host_state: "unknown"`` (fail-closed, never falsely idle).
"""

from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable


@runtime_checkable
class HostSessionCompletionAdapter(Protocol):
    """Optional host adapter exposing session quiescence and idle-relay launch."""

    adapter_id: str

    def probe_session(self, session_id: str, **kwargs) -> dict:
        """Return ``{adapter_id, host_state, active_background_tasks, available}``."""
        ...

    def launch_idle_session(self, **kwargs) -> dict:
        """Optionally create an idle non-running continuation session."""
        ...


_REGISTRY_LOCK = threading.Lock()
_ADAPTERS: dict[str, HostSessionCompletionAdapter] = {}


def unknown_host_completion_probe(adapter_id: str | None = None, *, reason: str = "adapter_unavailable") -> dict:
    """Honest fail-closed default when no host completion adapter is registered."""
    return {
        "adapter_id": str(adapter_id or "none"),
        "host_state": "unknown",
        "active_background_tasks": None,
        "available": False,
        "reason": reason,
    }


def register_host_completion_adapter(adapter_id: str, adapter: HostSessionCompletionAdapter) -> None:
    """Register a host completion adapter under an explicit non-empty identifier."""
    clean = str(adapter_id or "").strip().lower()
    if not clean:
        raise ValueError("host_completion_adapter_id_required")
    with _REGISTRY_LOCK:
        _ADAPTERS[clean] = adapter


def unregister_host_completion_adapter(adapter_id: str) -> bool:
    """Remove a previously registered adapter (supports hot unload)."""
    clean = str(adapter_id or "").strip().lower()
    with _REGISTRY_LOCK:
        return _ADAPTERS.pop(clean, None) is not None


def get_host_completion_adapter(adapter_id: str | None) -> HostSessionCompletionAdapter | None:
    """Lookup a registered adapter without implicitly importing optional plugins."""
    if not isinstance(adapter_id, str) or not adapter_id.strip():
        return None
    with _REGISTRY_LOCK:
        return _ADAPTERS.get(adapter_id.strip().lower())


def list_host_completion_adapters() -> list[str]:
    """Return sorted registered adapter identifiers."""
    with _REGISTRY_LOCK:
        return sorted(_ADAPTERS)


def probe_host_session_completion(adapter_id: str | None, session_id: str, **kwargs) -> dict:
    """Probe session completion via the registered adapter, or return ``unknown``."""
    adapter = get_host_completion_adapter(adapter_id)
    if adapter is None:
        return unknown_host_completion_probe(adapter_id)
    try:
        raw = adapter.probe_session(str(session_id or ""), **kwargs)
    except Exception:
        return unknown_host_completion_probe(adapter_id, reason="adapter_probe_failed")
    if not isinstance(raw, dict):
        return unknown_host_completion_probe(adapter_id, reason="adapter_probe_invalid")
    state = str(raw.get("host_state") or "unknown").strip().lower()
    if state not in ("idle", "running", "cancelling", "unknown"):
        state = "unknown"
    return {
        "adapter_id": str(raw.get("adapter_id") or adapter_id or "none"),
        "host_state": state,
        "active_background_tasks": raw.get("active_background_tasks"),
        "available": bool(raw.get("available", state != "unknown")),
    }
