"""内置提供商适配器注册表。

新增适配器：实现 ProviderAdapter 后，在 ADAPTERS 中登记即可被配置与网关联结。
"""

from __future__ import annotations

from ..errors import GatewayError
from .base import GenericAdapter, ProviderAdapter
from .tencent_cnb import TencentCnbAdapter
from .vllm import VLLMAdapter
from .workbuddy import WorkBuddyAdapter

ADAPTERS: dict[str, ProviderAdapter] = {
    adapter.name: adapter
    for adapter in (GenericAdapter(), TencentCnbAdapter(), VLLMAdapter(), WorkBuddyAdapter())
}

# 供管理界面展示的具名预设（不含通用模式）。
PROVIDERS: dict[str, dict] = {
    name: adapter.default_config()
    for name, adapter in ADAPTERS.items()
    if name != GenericAdapter.name
}


def get_adapter(name: str | None) -> ProviderAdapter:
    """按名称解析适配器；未指定时返回通用适配器。"""
    if not name:
        return ADAPTERS[GenericAdapter.name]
    adapter = ADAPTERS.get(name)
    if adapter is None:
        options = ", ".join(sorted(PROVIDERS))
        raise GatewayError(400, f"未知提供商: {name}（可选: {options}）", "invalid_config")
    return adapter


__all__ = ["ADAPTERS", "PROVIDERS", "GenericAdapter", "ProviderAdapter",
           "TencentCnbAdapter", "VLLMAdapter", "WorkBuddyAdapter", "get_adapter"]
