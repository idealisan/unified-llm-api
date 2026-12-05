"""对外模仿的服务画像：vLLM / Ollama / LM Studio。

画像只决定"客户端看到的是什么"：默认监听端口、模型卡的 ``owned_by``、
健康检查信息，以及原生协议端点（Ollama ``/api/*``、LM Studio ``/api/v1/models``）
的响应结构。上游地址、鉴权与消息格式转换仍由 ``providers`` 适配器负责。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from .errors import GatewayError, require


@dataclass(frozen=True)
class ServeProfile:
    """一个被模仿的本地推理服务的对外特征。"""

    name: str
    default_port: int
    model_owner: str
    description: str
    version: str | None = None

    def apply_models(self, payload: dict) -> dict:
        """把 OpenAI 模型卡的所有者改成该画像期望的值。"""
        if isinstance(payload, dict):
            for item in payload.get("data") or []:
                if isinstance(item, dict):
                    item["owned_by"] = self.model_owner
        return payload

    def health(self, base: dict) -> dict:
        """在健康检查里声明当前模仿的服务。"""
        result = dict(base)
        result["mimic"] = self.name
        result["mimic_default_port"] = self.default_port
        if self.version:
            result["mimic_version"] = self.version
        return result


PROFILES: dict[str, ServeProfile] = {
    "vllm": ServeProfile(
        name="vllm", default_port=8000, model_owner="vllm",
        description="vLLM OpenAI 兼容服务（/v1/*，owned_by=vllm）",
    ),
    "ollama": ServeProfile(
        name="ollama", default_port=11434, model_owner="library",
        description="Ollama（原生 /api/tags、/api/chat + OpenAI 兼容 /v1/*）",
        version="0.5.1",
    ),
    "lmstudio": ServeProfile(
        name="lmstudio", default_port=1234, model_owner="organization_owner",
        description="LM Studio（OpenAI 兼容 /v1/* + 原生 /api/v1/models）",
    ),
}


def get_profile(name: str | None) -> ServeProfile:
    """按名称解析画像；未指定时保持原有行为，即 vLLM。"""
    if not name:
        return PROFILES["vllm"]
    profile = PROFILES.get(name)
    if profile is None:
        options = ", ".join(sorted(PROFILES))
        raise GatewayError(400, f"未知模仿服务: {name}（可选: {options}）", "invalid_config")
    return profile


def list_profiles() -> dict[str, dict]:
    """给管理界面展示的画像清单。"""
    return {
        name: {
            "default_port": profile.default_port,
            "model_owner": profile.model_owner,
            "description": profile.description,
            "version": profile.version,
        }
        for name, profile in PROFILES.items()
    }


# ---------------------------------------------------------------------------
# Ollama 原生协议转换
# ---------------------------------------------------------------------------

def _created_at() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000Z"


def ollama_to_openai(body: dict) -> dict:
    """Ollama ``POST /api/chat`` 请求体 -> OpenAI Chat Completions 请求体。"""
    require(isinstance(body, dict), "请求体必须是 JSON 对象", 400, "invalid_json")
    model = body.get("model")
    require(isinstance(model, str) and model.strip(), "model 不能为空", 400, "invalid_request")
    messages = body.get("messages")
    require(isinstance(messages, list) and len(messages) > 0,
            "messages 必须是非空数组", 400, "invalid_request")

    result: dict = {"model": model, "messages": [], "stream": body.get("stream", True)}
    for msg in messages:
        require(isinstance(msg, dict), "每条消息必须是 JSON 对象", 400, "invalid_request")
        role = msg.get("role")
        require(role in ("system", "developer", "user", "assistant", "tool"),
                f"不支持的消息 role: {role}", 400, "invalid_request")
        content = msg.get("content")
        if content is None:
            content = None if role == "assistant" else ""
        require(isinstance(content, (str, list)), "消息 content 必须是字符串或数组",
                400, "invalid_request")
        item: dict = {"role": role, "content": content}
        if role == "tool" and msg.get("tool_call_id"):
            item["tool_call_id"] = msg["tool_call_id"]
        if isinstance(msg.get("thinking"), str) and msg["thinking"]:
            item["reasoning_content"] = msg["thinking"]
        calls = msg.get("tool_calls") or []
        if calls:
            require(isinstance(calls, list), "tool_calls 必须是数组", 400, "invalid_request")
            item["tool_calls"] = []
            for call in calls:
                func = call.get("function") or {}
                arguments = func.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                item["tool_calls"].append({
                    "id": call.get("id") or uuid.uuid4().hex,
                    "type": "function",
                    "function": {
                        "name": str(func.get("name") or ""),
                        "arguments": arguments,
                    },
                })
        result["messages"].append(item)

    fmt = body.get("format")
    if fmt == "json":
        result["response_format"] = {"type": "json_object"}
    elif isinstance(fmt, dict):
        result["response_format"] = {"type": "json_schema", "json_schema": {"schema": fmt}}

    options = body.get("options") or {}
    if isinstance(options, dict):
        for source, target in (("temperature", "temperature"), ("top_p", "top_p"),
                               ("num_predict", "max_tokens"), ("stop", "stop"),
                               ("seed", "seed")):
            if source in options:
                result[target] = options[source]

    if "tools" in body:
        result["tools"] = body["tools"]
    return result


class OllamaChatEncoder:
    """把 OpenAI 流式块编码成 Ollama ``/api/chat`` 的逐行 JSON 对象。"""

    def __init__(self, model: str):
        self.model = model
        self.created_at = _created_at()
        self.content = ""
        self.thinking = ""
        self.calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def add(self, chunk: dict) -> dict | None:
        """吸收一个 OpenAI chunk；有可输出内容时返回一个 Ollama 数据帧。"""
        choices = chunk.get("choices") or []
        if not choices:
            return None
        choice = choices[0]
        delta = choice.get("delta") or {}
        if choice.get("finish_reason") is not None:
            self.finish_reason = choice["finish_reason"]
        usage = chunk.get("usage") or {}
        if isinstance(usage, dict):
            self.prompt_tokens = usage.get("prompt_tokens") or self.prompt_tokens
            self.completion_tokens = usage.get("completion_tokens") or self.completion_tokens

        message: dict = {}
        content = delta.get("content") or ""
        thinking = delta.get("reasoning_content") or ""
        if content:
            self.content += content
            message["content"] = content
        if thinking:
            self.thinking += thinking
            message["thinking"] = thinking
        for call in delta.get("tool_calls") or []:
            index = call.get("index", 0)
            target = self.calls.setdefault(index, {"name": "", "arguments": ""})
            func = call.get("function") or {}
            if func.get("name"):
                target["name"] += func["name"]
            if func.get("arguments"):
                target["arguments"] += func["arguments"]
            message["tool_calls"] = [self._call(i) for i in sorted(self.calls)]
        if not message:
            return None
        return self._frame({"role": "assistant", **message}, done=False)

    def _call(self, index: int) -> dict:
        call = self.calls[index]
        arguments = call["arguments"]
        try:
            parsed = json.loads(arguments) if arguments else {}
        except ValueError:
            parsed = arguments
        return {"function": {"name": call["name"], "arguments": parsed}}

    def _frame(self, message: dict, done: bool) -> dict:
        frame: dict = {
            "model": self.model,
            "created_at": self.created_at,
            "message": message,
            "done": done,
        }
        if done:
            reasons = {"stop": "stop", "length": "length", "tool_calls": "tool_calls"}
            frame["done_reason"] = reasons.get(self.finish_reason or "", "stop")
            frame["prompt_eval_count"] = self.prompt_tokens
            frame["eval_count"] = self.completion_tokens
        return frame

    def finish_frame(self, full: bool = False) -> dict:
        """结束帧。流式模式内容已在前面的帧发过，结束帧留空避免客户端重复累加。"""
        message: dict = {"role": "assistant", "content": self.content if full else ""}
        if full and self.thinking:
            message["thinking"] = self.thinking
        if full and self.calls:
            message["tool_calls"] = [self._call(i) for i in sorted(self.calls)]
        return self._frame(message, done=True)


# ---------------------------------------------------------------------------
# 原生模型列表转换
# ---------------------------------------------------------------------------

def ollama_models(openai_models: dict) -> dict:
    """OpenAI 模型列表 -> Ollama ``GET /api/tags`` 响应。"""
    models = []
    for item in (openai_models or {}).get("data") or []:
        name = item["id"]
        models.append({
            "name": name,
            "model": name,
            "modified_at": "1970-01-01T00:00:00Z",
            "size": 0,
            "digest": hashlib.sha256(name.encode("utf-8")).hexdigest(),
            "details": {
                "format": "gguf",
                "family": name.split("-")[0] or name,
                "families": [name],
                "parameter_size": "",
                "quantization_level": "unknown",
            },
        })
    return {"models": models}


def lmstudio_models(openai_models: dict) -> dict:
    """OpenAI 模型列表 -> LM Studio ``GET /api/v1/models`` 响应。"""
    models = []
    for item in (openai_models or {}).get("data") or []:
        meta = item.get("metadata") or {}
        context = item.get("max_model_len") or 0
        models.append({
            "type": "llm",
            "publisher": "unify-llm-api",
            "key": item["id"],
            "display_name": meta.get("name") or item["id"],
            "architecture": None,
            "quantization": None,
            "size_bytes": 0,
            "params_string": None,
            "loaded_instances": [{
                "id": item["id"],
                "config": {"context_length": context, "max_context_length": context},
                "format": None,
                "capabilities": {
                    "vision": bool(meta.get("supports_images")),
                    "trained_for_tool_use": bool(meta.get("supports_tools")),
                },
            }],
            "description": None,
        })
    return {"models": models}
