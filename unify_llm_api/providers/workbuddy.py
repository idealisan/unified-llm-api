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


class WorkBuddyAdapter(ProviderAdapter):
    name = "workbuddy"

    def default_config(self) -> dict:
        return copy.deepcopy(PRESET)

    def request_headers(self, base_url: str) -> dict:
        # 官方网关按 X-Domain 区分服务域名，必须与实际访问的 host 一致。
        return {"X-Domain": urlsplit(base_url).netloc}
