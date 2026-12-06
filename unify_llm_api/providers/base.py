"""提供商适配器抽象基类。

新增上游支持时继承 :class:`ProviderAdapter`，实现 ``default_config`` 提供预设，
再按需覆盖请求/响应/模型列表的转换钩子。网关只依赖这个抽象，不感知具体提供商。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class ProviderAdapter(ABC):
    """一个上游提供商的协议适配接口。"""

    name: str = "base"

    @abstractmethod
    def default_config(self) -> dict:
        """返回该 provider 的预设配置。

        包含 base_url / chat_path / models_path / headers 等；用户本地配置按同名覆盖。
        """

    def prepare_request(self, body: dict) -> dict:
        """OpenAI Chat Completions 请求体 -> 上游请求体。

        默认使用通用协议规范化（system 合并、token 字段映射、强制流式等）。
        有专属请求格式的上游可覆盖此方法。
        """
        from ..protocol import prepare

        return prepare(body)

    def normalize_chunk(self, chunk: dict, seen: dict) -> dict:
        """上游单个响应块 -> 标准 OpenAI chat.completion.chunk。

        默认使用通用规整逻辑；字段名或流式协议不同的上游可覆盖此方法。
        """
        from ..protocol import normalize_chunk

        return normalize_chunk(chunk, seen)

    def to_openai_models(self, product: dict) -> dict:
        """上游模型配置 -> OpenAI GET /v1/models 响应。

        默认使用通用模型列表转换；列表结构不同的上游可覆盖此方法。
        """
        from ..catalog import to_openai_models

        return to_openai_models(product)

    def request_headers(self, base_url: str, body: dict | None = None) -> dict:
        """按当前上游地址与请求体动态生成的额外 header（如 X-Domain、X-Model-ID）。

        用户本地配置中的同名 header 优先；默认返回空字典。
        """
        return {}

    def usage_from_chunk(self, chunk: dict) -> dict | None:
        """从标准化后的 chunk 里提取 token 用量。

        基类提供 OpenAI 标准 usage 结构的默认实现，子类无需覆盖；
        只有上游用量字段非标准时才需要自行重写。
        """
        usage = chunk.get("usage")
        return usage if isinstance(usage, dict) else None

    def describe(self) -> dict[str, Any]:
        """给管理界面展示的简要信息。"""
        config = self.default_config()
        return {
            "name": self.name,
            "base_url": config.get("base_url"),
            "chat_path": config.get("chat_path"),
            "models_path": config.get("models_path"),
        }


class GenericAdapter(ProviderAdapter):
    """通用模式：无预设，全部使用默认转换逻辑。"""

    name = "custom"

    def default_config(self) -> dict:
        return {}
