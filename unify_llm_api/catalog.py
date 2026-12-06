"""模型列表格式转换：上游 /v3/config 配置 -> OpenAI /v1/models。"""

from __future__ import annotations

import json
from typing import Any

from .errors import require

_EXCLUDED_TAGS = {"text-to-image", "text-to-video", "image-to-video"}
_ALLOWED_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
# 上游模型里与价格/费率相关的字段（大小写不敏感，按子串匹配）。
_PRICE_MARKERS = ("price", "cost", "rate", "factor", "charge", "credit", "billing")
# vLLM 客户端（如 OpenCode）的模型发现只收录 owner 为 vllm 的模型卡。
VLLM_OWNER = "vllm"


def _pricing(model: dict) -> dict:
    """收集上游模型里的价格/费率字段，供管理界面与客户端展示。"""
    result = {}
    for key, value in model.items():
        if isinstance(key, str) and any(marker in key.lower() for marker in _PRICE_MARKERS):
            if value is not None and value != "" and value != {} and value != []:
                result[key] = value
    return result


def _pricing_suffix(pricing: dict) -> str:
    """把费率字段拼成可读后缀，仅追加到模型名称，不改模型 ID。"""
    parts = []
    for key, value in pricing.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        parts.append(f"{key}={value}")
    return " · ".join(parts)


def _efforts(reasoning: dict) -> list[str]:
    """兼容 supportedEfforts 数组与单一 effort 字段两种写法。"""
    raw = reasoning.get("supportedEfforts") or []
    if not raw and reasoning.get("effort"):
        raw = [reasoning["effort"]]
    return [e for e in raw if e in _ALLOWED_EFFORTS]


def unwrap_product(body: dict) -> dict:
    """拆掉上游 ``{code, msg, data}`` 信封。"""
    require(isinstance(body, dict), "上游模型配置必须是 JSON 对象", 502, "invalid_catalog")
    require(not body.get("error") and body.get("code") in (None, 0, 200, "0", "200"),
            str(body.get("msg") or "上游返回错误"), 502, "upstream_error")
    data = body.get("data")
    return data if isinstance(data, dict) else body


def visible(product: dict) -> list[dict]:
    """从上游配置中筛出可用于对话的模型。"""
    product = unwrap_product(product)

    agents = product.get("agents") or []
    agent = next((a for a in agents if a.get("name") == "craft"), None)
    agent = agent or next((a for a in agents if "default" in (a.get("tags") or [])), None)
    agent = agent or next((a for a in agents if a.get("name") == "cli"), None)

    available = set(product.get("availableModels") or [])
    if agent and isinstance(agent.get("models"), list):
        ids = set(agent["models"])
    elif available:
        ids = available
    else:
        ids = {m.get("id") for m in (product.get("models") or [])
               if isinstance(m, dict) and isinstance(m.get("id"), str)}

    result: dict[str, dict] = {}
    for model in product.get("models") or []:
        model_id = model.get("id")
        if not isinstance(model_id, str) or model_id not in ids:
            continue
        if available and model_id not in available:
            continue
        if model.get("local") or model.get("url") or model.get("disabled"):
            continue
        if model.get("enabled") is False or model.get("hidden"):
            continue
        if _EXCLUDED_TAGS.intersection(model.get("tags") or []):
            continue
        result.setdefault(model_id, model)
    return list(result.values())


def to_openai_model(model: dict) -> dict:
    """单个模型 -> OpenAI Model 对象。"""
    reasoning = model.get("reasoning") or {}
    context = model.get("contextWindow") or {}
    name = model.get("name", model["id"])
    pricing = _pricing(model)
    if pricing:
        # 费率跟在名称后面，模型 ID 不变，避免客户端按 ID 请求时受影响。
        name = f"{name} · {_pricing_suffix(pricing)}"
    metadata = {
        "name": name,
        "max_input_tokens": model.get("maxInputTokens"),
        "max_output_tokens": model.get("maxOutputTokens"),
        "reasoning_efforts": _efforts(reasoning),
        "default_reasoning_effort": reasoning.get("defaultEffort") or reasoning.get("effort"),
        "supports_tools": bool(model.get("supportsToolCall")),
        "supports_images": bool(model.get("supportsImages")),
        "context_lengths": context.get("supportedLengths", []),
    }
    if pricing:
        metadata["pricing"] = pricing
    return {
        "id": model["id"],
        "object": "model",
        "created": 0,
        "owned_by": VLLM_OWNER,
        "root": model["id"],
        "parent": None,
        "max_model_len": model.get("maxInputTokens"),
        "metadata": metadata,
    }


def to_openai_models(product: dict) -> dict:
    """上游模型配置 -> OpenAI GET /v1/models 响应。"""
    data = [to_openai_model(model) for model in visible(product)]
    data.sort(key=lambda item: item["id"])
    return {"object": "list", "data": data}


def clamp_context(payload: dict, limit: int | None) -> dict:
    """把模型卡里的上下文窗口限制在 ``limit`` 以内。

    ``limit`` 为 None 时原样返回。同时收紧 OpenAI 模型卡的 ``max_model_len``、
    ``metadata.max_input_tokens`` 与 ``metadata.context_lengths``；下游的
    Ollama / LM Studio 原生列表由这些字段派生，因此会一并受限。
    """
    if not limit:
        return payload
    require(type(limit) is int and limit > 0,
            "max_context_tokens 必须是正整数", 500, "invalid_config")
    for model in payload.get("data") or []:
        if not isinstance(model, dict):
            continue
        model["max_model_len"] = min(model.get("max_model_len") or limit, limit)
        metadata = model.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        metadata["max_input_tokens"] = min(metadata.get("max_input_tokens") or limit, limit)
        lengths = [value for value in metadata.get("context_lengths") or []
                   if type(value) is int]
        if lengths:
            metadata["context_lengths"] = sorted({min(value, limit) for value in lengths})
    return payload


def find_model(product: dict, model_id: str) -> dict | None:
    for model in visible(product):
        if model["id"] == model_id:
            return to_openai_model(model)
    return None
