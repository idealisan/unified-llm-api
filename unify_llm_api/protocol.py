"""OpenAI Chat Completions 格式与上游（腾讯 WorkBuddy 风格）格式的互转。

转换范围仅包括消息结构与流式协议，不涉及鉴权：上游地址与 header 由用户提供。
"""

from __future__ import annotations

import codecs
import copy
import json
import time
import uuid
from typing import Any, AsyncIterator

from .errors import GatewayError, require

_OK_CODES = (None, 0, 200, "0", "200")
# vLLM 不同版本分别使用 reasoning_content / reasoning；Ollama 风格上游可能
# 直接使用 thinking。三者都按文本增量处理，保证流式去重和非流式聚合不丢字段。
_TEXT_FIELDS = ("content", "reasoning_content", "reasoning", "thinking", "refusal")


def validate_chat(body: Any) -> dict:
    """校验 OpenAI Chat Completions 请求体。"""
    require(isinstance(body, dict), "请求体必须是 JSON 对象")
    require(isinstance(body.get("model"), str) and body["model"].strip(),
            "model 不能为空")
    require(isinstance(body.get("messages"), list) and len(body["messages"]) > 0,
            "messages 必须是非空数组")
    if "stream" in body:
        require(type(body["stream"]) is bool, "stream 必须是布尔值")
    if "max_tokens" in body:
        require(type(body["max_tokens"]) is int and body["max_tokens"] > 0,
                "max_tokens 必须是正整数")
    for message in body["messages"]:
        require(isinstance(message, dict), "每条消息必须是 JSON 对象")
        require(message.get("role") in ("system", "developer", "user", "assistant", "tool"),
                f"不支持的消息 role: {message.get('role')}")
        content = message.get("content")
        require(isinstance(content, (str, list)) or
                (message["role"] == "assistant" and content is None),
                "消息 content 必须是字符串或数组")
        for call in message.get("tool_calls") or []:
            func = call.get("function") or {}
            require(call.get("type") == "function" and isinstance(func.get("name"), str)
                    and isinstance(func.get("arguments"), str),
                    "tool_calls 格式无效")
    return body


def prepare(body: dict) -> dict:
    """将客户端请求转换为上游可接受的形式。

    上游原生 chat 接口接受与 OpenAI 近似的消息结构，但要求：
    - 指令消息合并为单条 system；
    - 流式返回，便于统一处理；
    - JSON 输出要求以 system 指令表达。
    """
    result = copy.deepcopy(body)

    # OpenAI 新 SDK 默认发送 max_completion_tokens；上游只认 max_tokens。
    if "max_completion_tokens" in result:
        require("max_tokens" not in result,
                "max_tokens 与 max_completion_tokens 只能指定一个")
        result["max_tokens"] = result.pop("max_completion_tokens")
    if "max_tokens" in result:
        require(type(result["max_tokens"]) is int and result["max_tokens"] > 0,
                "max_tokens 必须是正整数")

    system: list[str] = []
    developer: list[str] = []
    conversation: list[dict] = []
    for message in result["messages"]:
        role = message["role"]
        if role in ("system", "developer"):
            text = message.get("content", "")
            if isinstance(text, list):
                texts = [part.get("text", "") for part in text
                         if isinstance(part, dict) and part.get("type") == "text"]
                require(len(texts) == len(text), "指令消息只能包含文本片段")
                text = "\n".join(texts)
            (system if role == "system" else developer).append(text)
        else:
            conversation.append(message)

    if system or developer:
        instructions = "\n".join(system)
        if developer:
            if instructions:
                instructions += "\n\nAdditional developer instructions:\n"
            instructions += "\n".join(developer)
        conversation.insert(0, {"role": "system", "content": instructions})
    result["messages"] = conversation

    tool_choice = result.get("tool_choice")
    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        tools = [tool for tool in result.get("tools", [])
                 if (tool.get("function") or {}).get("name") == name]
        require(len(tools) == 1, "指定的工具不存在")
        result["tools"] = tools
        result["tool_choice"] = "required"

    fmt = result.get("response_format") or {}
    if fmt.get("type") in ("json_object", "json_schema"):
        instruction = "只返回合法的 JSON，不要使用 Markdown 代码块或附加说明。"
        if fmt["type"] == "json_schema":
            schema = (fmt.get("json_schema") or {}).get("schema")
            require(isinstance(schema, dict), "json_schema.schema 必须是 JSON 对象")
            instruction += " JSON Schema: " + json.dumps(schema, ensure_ascii=False)
        result["messages"].insert(0, {"role": "system", "content": instruction})

    # 上游统一以流式返回，网关按客户端需要决定是否聚合。
    result["stream"] = True
    result["stream_options"] = {"include_usage": True}
    return result


async def sse_frames(content) -> AsyncIterator[tuple[str, str]]:
    """增量解析 SSE，产出 (event, data)。"""
    decoder = codecs.getincrementaldecoder("utf-8")()
    buffer = ""
    data: list[str] = []
    event = "message"
    size = 0
    async for raw in content.iter_any():
        buffer += decoder.decode(raw)
        while True:
            indices = [i for i in (buffer.find("\n"), buffer.find("\r")) if i >= 0]
            if not indices:
                break
            i = min(indices)
            if buffer[i] == "\r" and i == len(buffer) - 1:
                break  # 等待 \r\n 的 \n
            line = buffer[:i]
            step = 2 if buffer[i:i + 2] == "\r\n" else 1
            buffer = buffer[i + step:]
            if not line:
                if data:
                    yield event, "\n".join(data)
                data, event, size = [], "message", 0
                continue
            if line.startswith(":"):
                continue  # 心跳注释
            size += len(line.encode())
            require(size <= 4 * 1024 * 1024, "SSE 帧过大", 502, "frame_too_large")
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "data":
                data.append(value)
            elif field == "event":
                event = value
    buffer += decoder.decode(b"", final=True)
    for line in (buffer + "\n").replace("\r", "\n").split("\n"):
        if not line:
            if data:
                yield event, "\n".join(data)
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))


def normalize_chunk(chunk: dict, seen: dict) -> dict:
    """将上游数据块规整为 OpenAI chat.completion.chunk。"""
    error = chunk.get("error")
    require(not error and chunk.get("code") in _OK_CODES,
            str((error or {}).get("message") if isinstance(error, dict) else
                chunk.get("message") or "上游返回错误"),
            502, "upstream_error")
    require(isinstance(chunk.get("choices"), list), "上游响应缺少 choices", 502, "invalid_stream_chunk")

    for choice in chunk["choices"]:
        delta = choice.get("delta")
        snapshot = choice.pop("message", None)
        is_snapshot = not delta and isinstance(snapshot, dict)
        resolved = copy.deepcopy(snapshot if is_snapshot else delta or {})
        choice["delta"] = resolved
        if choice.get("finish_reason") == "":
            choice["finish_reason"] = None

        for field in _TEXT_FIELDS:
            if resolved.get(field) is None:
                continue
            require(isinstance(resolved[field], str), "无效的文本增量", 502, "invalid_stream_chunk")
            key = ("text", choice.get("index", 0), field)
            previous = seen.get(key, "")
            if is_snapshot:
                require(resolved[field].startswith(previous),
                        "快照与已流式输出的文本冲突", 502, "invalid_stream_snapshot")
                full = resolved[field]
                resolved[field] = full[len(previous):]
                seen[key] = full
            else:
                seen[key] = previous + resolved[field]

        func_call = resolved.get("function_call") or {}
        if not any(func_call.get(key) for key in ("name", "arguments")):
            resolved.pop("function_call", None)

        for call in resolved.get("tool_calls") or []:
            require(type(call.get("index")) is int and 0 <= call["index"] < 1024,
                    "无效的工具调用序号", 502, "invalid_tool_call")
            require(call.get("type", "function") == "function", "不支持的工具类型", 502, "invalid_tool_call")
            func = call.get("function") or {}
            for key in ("name", "arguments"):
                if key in func:
                    require(isinstance(func[key], str), "无效的工具增量", 502, "invalid_tool_call")
            key = (choice.get("index", 0), call["index"])
            if call.get("id"):
                require(isinstance(call["id"], str) and (key not in seen or seen[key] == call["id"]),
                        "工具调用 ID 冲突", 502, "invalid_tool_call")
                if key in seen:
                    del call["id"]
                else:
                    seen[key] = call["id"]

    chunk["object"] = "chat.completion.chunk"
    return chunk


async def iter_chunks(response, normalize=None) -> AsyncIterator[dict]:
    """读取上游响应并产出规整后的数据块。

    normalize 为可选钩子 ``(chunk, seen) -> chunk``；适配器可传入自己的实现。
    """
    seen: dict = {}
    normalized = normalize or normalize_chunk
    content_type = response.headers.get("Content-Type", "")
    if "text/event-stream" in content_type:
        done = False
        async for event, data in sse_frames(response.content):
            if data == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(data)
            except ValueError as exc:
                raise GatewayError(502, f"SSE 数据不是合法 JSON: {exc}", "invalid_sse_json") from exc
            require(isinstance(chunk, dict), "SSE 数据必须是 JSON 对象", 502, "invalid_sse_json")
            if event == "error" or chunk.get("error"):
                raise GatewayError(502, "上游流式响应返回错误", "upstream_error")
            yield normalized(chunk, seen)
        require(done, "上游流提前关闭", 502, "incomplete_stream")
    else:
        require("json" in content_type, "上游响应既不是 JSON 也不是 SSE", 502, "invalid_content_type")
        raw = await response.content.read()
        require(len(raw) <= 32 * 1024 * 1024, "上游响应过大", 502, "response_too_large")
        try:
            chunk = json.loads(raw)
        except ValueError as exc:
            raise GatewayError(502, f"上游返回的不是合法 JSON: {exc}", "invalid_upstream") from exc
        require(isinstance(chunk, dict), "上游响应必须是 JSON 对象", 502, "invalid_upstream")
        for choice in chunk.get("choices", []):
            choice["delta"] = choice.pop("message", {})
            for index, call in enumerate(choice["delta"].get("tool_calls") or []):
                call["index"] = index
        yield normalized(chunk, seen)


class Accumulator:
    """将流式数据块聚合为单个 chat.completion（非流式客户端使用）。"""

    def __init__(self, model: str):
        self.value: dict = {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
        }
        self.choices: dict[int, dict] = {}
        self.bytes = 0

    def add(self, chunk: dict) -> None:
        self.bytes += len(json.dumps(chunk, ensure_ascii=False).encode())
        require(self.bytes <= 32 * 1024 * 1024, "聚合结果过大", 502, "response_too_large")
        for key in ("id", "created", "model", "system_fingerprint", "service_tier", "usage"):
            if key in chunk:
                self.value[key] = chunk[key]

        for choice in chunk.get("choices", []):
            index = choice.get("index", 0)
            target = self.choices.setdefault(index, {
                "index": index,
                "message": {"role": "assistant", "content": None},
                "finish_reason": None,
            })
            message = target["message"]
            delta = choice.get("delta") or {}
            for field in _TEXT_FIELDS:
                if delta.get(field) is not None:
                    require(isinstance(delta[field], str), "无效的文本增量", 502)
                    message[field] = (message.get(field) or "") + delta[field]

            for call in delta.get("tool_calls") or []:
                calls = message.setdefault("tool_calls", [])
                position = call["index"]
                while len(calls) <= position:
                    calls.append(None)
                if calls[position] is None:
                    calls[position] = {"id": "", "type": "function",
                                       "function": {"name": "", "arguments": ""}}
                current = calls[position]
                if call.get("id"):
                    current["id"] = call["id"]
                func = call.get("function") or {}
                for key in ("name", "arguments"):
                    current["function"][key] += func.get(key, "")

            if delta.get("function_call"):
                current = message.setdefault("function_call", {"name": "", "arguments": ""})
                for key in current:
                    current[key] += delta["function_call"].get(key, "")

            if choice.get("finish_reason") is not None:
                target["finish_reason"] = choice["finish_reason"]
            if choice.get("logprobs"):
                target["logprobs"] = choice["logprobs"]

    def finish(self) -> dict:
        self.value["choices"] = [self.choices[key] for key in sorted(self.choices)]
        require(bool(self.value["choices"]), "上游未返回任何内容", 502, "empty_completion")
        for choice in self.value["choices"]:
            require(choice["finish_reason"] is not None, "缺少 finish_reason", 502, "incomplete_stream")
            for call in choice["message"].get("tool_calls", []):
                require(call and call["id"] and call["function"]["name"],
                        "工具调用不完整", 502, "invalid_tool_call")
        return self.value
