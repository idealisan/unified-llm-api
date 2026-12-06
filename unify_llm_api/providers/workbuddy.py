"""腾讯 WorkBuddy / CodeBuddy 官方 API 适配器。

格式参考 yxxawa/workbuddy_to_api：
- 对话接口 /v2/chat/completions 只接受流式，与本项目的通用规范化一致；
- 模型配置 /v3/config 返回 {code, msg, data} 信封，通用转换已处理；
- 官方端点要求 IDE 风格 header，其中 X-Domain 需按上游域名动态填写。

本适配器不实现登录、授权码轮询或令牌刷新：accessToken 由用户自行提供在
本地配置的 Authorization header 中。国际版可把 base_url 改为
https://www.workbuddy.ai 并相应覆盖 IDE 相关 header。
"""

from __future__ import annotations

import copy
import uuid
from urllib.parse import urlsplit

from .base import ProviderAdapter

PRESET = {
    "base_url": "https://www.workbuddy.cn",
    "chat_path": "/v2/chat/completions",
    "models_path": "/v3/config",
    "headers": {
        "X-Product": "SaaS",
        "X-Requested-With": "XMLHttpRequest",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": "5.6.2",
        "X-Product-Version": "5.6.2",
        "User-Agent": "CLI/unknown WorkBuddy/5.6.2 WorkBuddyStandaloneProxy/1.0",
    },
}


DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful assistant. Follow the user instructions and use only the "
    "tools explicitly provided."
)


class WorkBuddyAdapter(ProviderAdapter):
    name = "workbuddy"

    def default_config(self) -> dict:
        return copy.deepcopy(PRESET)

    def prepare_request(self, body: dict) -> dict:
        result = super().prepare_request(body)
        # 参考 yxxawa/workbuddy_to_api：国际站要求首条消息为 system，
        # 缺失会被上游拒绝（first message is not system prompt）。
        if not result.get("messages") or result["messages"][0].get("role") != "system":
            result["messages"] = [{"role": "system", "content": DEFAULT_SYSTEM_PROMPT},
                                  *result["messages"]]
        return result

    def request_headers(self, base_url: str, body: dict | None = None) -> dict:
        # 渠道头参考 yxxawa/workbuddy_to_api 的 generate()：缺失这些头会被
        # 上游判为非法请求（11128 / request illegal）。
        request_id = uuid.uuid4().hex
        return {
            "X-Domain": urlsplit(base_url).netloc,
            "X-Model-ID": (body or {}).get("model", ""),
            "X-Agent-Intent": "craft",
            "X-Agent-Purpose": "conversation",
            "x-codebuddy-request": "1",
            "X-Private-Data": "true",
            "X-Conversation-ID": "conv_" + uuid.uuid4().hex,
            "X-Conversation-Request-ID": request_id,
            "X-Conversation-Message-ID": request_id,
        }
