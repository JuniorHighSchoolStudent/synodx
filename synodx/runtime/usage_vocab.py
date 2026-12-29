"""Layer 1 pure-stdlib usage, pricing, quota status, and audit verdict vocabulary SSOT.

Single authoritative owner for cross-layer token counters, per-1M pricing rate
keys, 5-state quota status rank, viewer-coarse quota status projection, and
canonical formal audit verdicts. Zero imports from Layer 2-6 modules.
"""

from __future__ import annotations

from types import MappingProxyType

TOKEN_USAGE_KEYS: tuple[str, ...] = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)

PRICING_RATE_KEYS: tuple[str, ...] = (
    "input_per_1m_usd",
    "cached_input_per_1m_usd",
    "output_per_1m_usd",
    "reasoning_per_1m_usd",
)
PRICING_RATE_KEY_SET: frozenset[str] = frozenset(PRICING_RATE_KEYS)

QUOTA_STATUS_RANK = MappingProxyType({
    "unknown": 1,
    "ok": 2,
    "low": 3,
    "exhausted": 4,
    "hard_exhausted": 5,
})
QUOTA_STATUSES: frozenset[str] = frozenset(QUOTA_STATUS_RANK)
QUOTA_EXHAUSTED_STATUSES: frozenset[str] = frozenset({"exhausted", "hard_exhausted"})
# Viewer redaction intentionally collapses hard_exhausted -> exhausted so
# provider hard-rate-limit telemetry is not leaked to read-only viewers.
QUOTA_VIEWER_STATUSES: frozenset[str] = QUOTA_STATUSES - frozenset({"hard_exhausted"})

AUDIT_VERDICTS: tuple[str, ...] = (
    "PASS",
    "SUPPORT",
    "CHANGES_REQUESTED",
    "BLOCK",
)
