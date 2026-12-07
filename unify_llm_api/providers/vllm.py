"""vLLM OpenAI 兼容 API 适配器。

vLLM 自身已提供 OpenAI Chat Completions 兼容端点，消息格式与流式协议
与 OpenAI 标准一致，因此复用网关的默认请求/响应/用量转换；仅需
提供上游地址预设，并把 OpenAI 格式的 /v1/models 列表转成网关对外
的模型卡（默认转换期望 {code, msg, data} 信封，对 OpenAI 列表不适用）。

鉴权 token 与网络代理由用户在本地配置中提供，不写入预设、不入库。
"""

from __future__ import annotations

from .base import ProviderAdapter

PRESET = {
    "base_url": "http://localhost:8000/v1",
    "chat_path": "/chat/completions",
    "models_path": "/models",
    "headers": {},
}


class VLLMAdapter(ProviderAdapter):
    name = "vllm"

    def default_config(self) -> dict:
        return dict(PRESET)

    def to_openai_models(self, product: dict) -> dict:
        """上游 OpenAI 格式 /v1/models -> 网关对外模型列表。

        vLLM 返回 {"object": "list", "data": [{"id":..., "object":"model", ...}]}
        已兼容 OpenAI 模型卡结构，这里只做字段对齐与排序，不引入
        provider 特有的推理/价格元数据（vLLM 模型卡通常不携带）。
        """
        data = product.get("data") or []
        models = []
        for item in data:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            models.append({
                "id": model_id,
                "object": "model",
                "created": item.get("created", 0),
                "owned_by": item.get("owned_by", "vllm"),
                "root": model_id,
                "parent": None,
                "max_model_len": None,
                "metadata": {
                    "name": model_id,
                    "max_input_tokens": None,
                    "max_output_tokens": None,
                    "reasoning_efforts": [],
                    "default_reasoning_effort": None,
                    "supports_tools": False,
                    "supports_images": False,
                    "context_lengths": [],
                },
            })
        models.sort(key=lambda m: m["id"])
        return {"object": "list", "data": models}
