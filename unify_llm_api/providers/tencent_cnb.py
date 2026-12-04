"""腾讯云原生构建（CNB）AI IDE API 的接入预设。

上游特点：
- 需要 IDE 风格 header 与 X-Agent-Intent / X-Product；
- /v3/config 返回 {code, msg, data} 信封；
- /v2/chat/completions 只接受流式请求。

网关本体保持通用，本模块只描述该提供商的固定配置；鉴权 token 与
网络代理仍由用户在本地 config.json 中提供，不入库。
"""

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
