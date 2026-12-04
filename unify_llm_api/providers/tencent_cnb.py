"""腾讯云原生构建（CNB）AI IDE API 适配器。

上游特点：
- 需要 IDE 风格 header 与 X-Agent-Intent / X-Product；
- /v3/config 返回 {code, msg, data} 信封；
- /v2/chat/completions 只接受流式请求。

鉴权 token 与网络代理由用户在本地配置中提供，不写入预设、不入库。
"""

from __future__ import annotations

import copy

from .base import ProviderAdapter

PRESET = {
    "base_url": "https://api.cnb.cool/finalappstore/BigDays/-/ai-ide",
    "chat_path": "/v2/chat/completions",
    "models_path": "/v3/config",
    "headers": {
        "X-Product": "SaaS",
        "X-Agent-Intent": "craft",
        "X-Requested-With": "XMLHttpRequest",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": "5.6.2",
        "X-Product-Version": "5.6.2",
        "User-Agent": "CLI/unknown WorkBuddy/5.6.2 WorkBuddyStandaloneProxy/1.0",
    },
}


class TencentCnbAdapter(ProviderAdapter):
    name = "tencent_cnb"

    def default_config(self) -> dict:
        # 消息与模型格式与通用层一致，这里只提供该上游的固定配置。
        return copy.deepcopy(PRESET)
