"""Layer 2 策略：废弃 API 路径注册表与弃用响应头生成（纯标准库）。

Stage A 收敛期由外层响应信封消费；与 api_response_envelope.DEPRECATED_API_MAP
保持单一映射事实，由单测校验一致性。
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

DEPRECATED_API_MAP: Mapping[str, str] = MappingProxyType({
    "/api/v1/control-center/analytics": "/api/v1/analytics",
})


def deprecation_headers_for(path: str) -> dict[str, str]:
    """命中废弃路径时返回弃用响应头，否则返回空字典。"""
    replacement = DEPRECATED_API_MAP.get(path)
    if not replacement:
        return {}
    return {"Deprecation": "true", "X-Synodx-Deprecated": replacement}


__all__ = ("DEPRECATED_API_MAP", "deprecation_headers_for")
