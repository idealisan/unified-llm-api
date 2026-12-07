"""vLLM OpenAI 兼容 API 适配器。

vLLM 自身已提供 OpenAI Chat Completions 兼容端点，消息格式与流式协议
与 OpenAI 标准一致，因此复用网关的默认请求/响应/用量转换；仅需
提供上游地址预设，并把 OpenAI 格式的 /v1/models 列表转成网关对外
的模型卡（默认转换期望 {code, msg, data} 信封，对 OpenAI 列表不适用）。

模型卡里的图片、工具、推理档位与上下文信息只从上游实际返回的字段
转换；上游未声明的能力不会补成 false 或空列表。上游 metadata 与额外
模型字段会保留在 metadata 中，供支持这些扩展字段的客户端继续使用。

鉴权 token 与网络代理由用户在本地配置中提供，不写入预设、不入库。
"""

from __future__ import annotations

from ..capabilities import model_metadata
from .base import ProviderAdapter

PRESET = {
    "base_url": "http://localhost:8000/v1",
    "chat_path": "/chat/completions",
    "models_path": "/models",
    "headers": {},
}

# 这些字段已经按 OpenAI 模型卡的标准位置输出，不再重复塞进 metadata。
_STANDARD_MODEL_FIELDS = {
    "id", "object", "created", "owned_by", "root", "parent",
    "max_model_len", "metadata",
}


class VLLMAdapter(ProviderAdapter):
    name = "vllm"

    def default_config(self) -> dict:
        return dict(PRESET)

    def to_openai_models(self, product: dict) -> dict:
        """上游 OpenAI 格式 /v1/models -> 网关对外模型列表。"""
        data = product.get("data") or []
        models = []
        for item in data:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue

            metadata = model_metadata(item)
            # vLLM 或兼容服务可能把扩展能力直接放在模型对象顶层；保留这些
            # 额外字段，但标准字段与已经归一化的能力不重复覆盖。
            for key, value in item.items():
                if key not in _STANDARD_MODEL_FIELDS:
                    metadata.setdefault(key, value)
            for key in ("supports_tools", "supports_images", "supports_audio",
                        "supports_video", "supports_reasoning"):
                if key in metadata and type(metadata[key]) is not bool:
                    metadata.pop(key)
            metadata.setdefault("name", item.get("name") or model_id)

            models.append({
                "id": model_id,
                "object": "model",
                "created": item.get("created", 0),
                "owned_by": item.get("owned_by") or "vllm",
                "root": item.get("root") or model_id,
                "parent": item.get("parent"),
                "max_model_len": metadata.get("max_model_len"),
                "metadata": metadata,
            })
        models.sort(key=lambda m: m["id"])
        return {"object": "list", "data": models}
