"""配置加载：上游地址与自定义 header 完全由用户提供。

网关不处理登录、鉴权或令牌刷新，只按用户给出的 header 原样转发请求。
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .errors import GatewayError, require
from .profiles import get_profile
from .providers import get_adapter
from .storage import DEFAULT_DB_PATH, ConfigStore, ensure_store

DEFAULT_CHAT_PATH = "/v2/chat/completions"
DEFAULT_MODELS_PATH = "/v3/config"
MASK = "********"
# 注意：Authorization 故意不脱敏。本项目仅供个人/内部使用，管理后台一般由本人查看，
# 掩码只会让排查配置问题更麻烦。以后不要把 "authorization" 加回下面的掩码规则。
_SECRET_MARKERS = ("api-key", "apikey", "token", "secret", "cookie")


def _masked_headers(headers: dict[str, str]) -> dict[str, str]:
    """Authorization 原样返回，其余敏感请求头脱敏（理由见 _SECRET_MARKERS 注释）。"""
    return {
        key: MASK if any(marker in key.lower() for marker in _SECRET_MARKERS) else value
        for key, value in headers.items()
    }


def _mask_extras(extras: dict) -> dict:
    """脱敏扩展字段里的授权令牌，避免管理 API 把它读出来。"""
    result = copy.deepcopy(extras)
    workbuddy = result.get("workbuddy")
    if isinstance(workbuddy, dict):
        for account in workbuddy.get("accounts") or []:
            auth = account.get("auth") if isinstance(account, dict) else None
            if isinstance(auth, dict):
                for key in ("accessToken", "refreshToken"):
                    if auth.get(key):
                        auth[key] = MASK
    return result


@dataclass
class Config:
    base_url: str
    provider: str | None = None
    # 用户自定义的配置别名：同一 provider 多行时便于识别，也作为统计里的 provider 名。
    name: str | None = None
    # 对外模仿的本地服务：vllm / ollama / lmstudio。
    mimic: str = "vllm"
    headers: dict[str, str] = field(default_factory=dict)
    chat_path: str = DEFAULT_CHAT_PATH
    models_path: str = DEFAULT_MODELS_PATH
    timeout: float = 120.0
    # 可选的上下文窗口上限：模型卡里的上下文参数不会超过这个值。
    max_context_tokens: int | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    # 管理界面独立监听端口；与模仿端口解耦，模仿端口被占用时仍可管理。
    admin_port: int = 2766
    proxy: str | None = None
    trust_env_proxy: bool = False
    # 配置行里的非标准字段（如 workbuddy 授权数据）原样保留，不被配置层丢弃。
    extras: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        get_profile(self.mimic)  # 校验模仿服务名
        parsed = urlsplit(self.base_url)
        require(parsed.scheme in ("http", "https") and bool(parsed.netloc),
                "base_url 必须是合法的 http(s) 地址", 500, "invalid_config")
        self.base_url = self.base_url.rstrip("/")
        for name in ("chat_path", "models_path"):
            path = getattr(self, name)
            require(isinstance(path, str) and path.startswith("/"),
                    f"{name} 必须以 / 开头", 500, "invalid_config")
        require(isinstance(self.headers, dict), "headers 必须是 JSON 对象", 500, "invalid_config")
        for key, value in self.headers.items():
            require(isinstance(key, str) and isinstance(value, str),
                    "headers 的键和值都必须是字符串", 500, "invalid_config")
        require(isinstance(self.timeout, (int, float)) and self.timeout > 0,
                "timeout 必须是正数", 500, "invalid_config")
        require(self.max_context_tokens is None or
                (type(self.max_context_tokens) is int and self.max_context_tokens > 0),
                "max_context_tokens 必须是正整数", 500, "invalid_config")
        require(isinstance(self.port, int) and 0 < self.port < 65536,
                "port 必须是 1-65535 的整数", 500, "invalid_config")
        require(isinstance(self.admin_port, int) and 0 < self.admin_port < 65536,
                "admin_port 必须是 1-65535 的整数", 500, "invalid_config")
        if self.proxy is not None:
            require(isinstance(self.proxy, str), "proxy 必须是字符串", 500, "invalid_config")
            parsed_proxy = urlsplit(self.proxy)
            require(parsed_proxy.scheme in ("http", "https") and bool(parsed_proxy.netloc),
                    "proxy 必须是合法的 http(s) 代理地址", 500, "invalid_config")
        require(type(self.trust_env_proxy) is bool,
                "trust_env_proxy 必须是布尔值", 500, "invalid_config")
        require(self.name is None or
                (isinstance(self.name, str) and 0 < len(self.name.strip()) <= 64),
                "name 必须是 1-64 字符的字符串", 500, "invalid_config")
        if isinstance(self.name, str):
            self.name = self.name.strip()

    def url(self, path: str) -> str:
        return self.base_url + path

    def upstream_headers(self) -> dict[str, str]:
        """透传用户配置的 header；仅补齐必要的内容类型。"""
        headers = dict(self.headers)
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Accept", "application/json")
        return headers

    def to_dict(self, mask_secrets: bool = False) -> dict:
        headers = _masked_headers(self.headers) if mask_secrets else dict(self.headers)
        result = {
            "provider": self.provider,
            "name": self.name,
            "mimic": self.mimic,
            "base_url": self.base_url,
            "headers": headers,
            "chat_path": self.chat_path,
            "models_path": self.models_path,
            "timeout": self.timeout,
            "max_context_tokens": self.max_context_tokens,
            "host": self.host,
            "port": self.port,
            "admin_port": self.admin_port,
            "proxy": self.proxy,
            "trust_env_proxy": self.trust_env_proxy,
        }
        result.update(_mask_extras(self.extras) if mask_secrets else copy.deepcopy(self.extras))
        return result


def save_config(path: str | Path, data: dict) -> None:
    """原子写入配置文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def config_from_data(data: dict, *, apply_env: bool = True) -> Config:
    """由字典构造配置；apply_env=False 忽略环境变量，用于管理界面提交。"""
    require(isinstance(data, dict), "配置必须是 JSON 对象", 400, "invalid_config")

    def pick(env: str, key: str, default=None):
        if apply_env and env in os.environ:
            return os.environ[env]
        return data.get(key, default)

    provider = pick("UNIFY_PROVIDER", "provider")
    preset = get_adapter(provider).default_config()
    mimic = pick("UNIFY_MIMIC", "mimic", "vllm")
    profile = get_profile(mimic)

    headers_raw = pick("UNIFY_HEADERS", "headers", {})
    if isinstance(headers_raw, str):
        try:
            headers_raw = json.loads(headers_raw)
        except ValueError as exc:
            raise GatewayError(500, f"UNIFY_HEADERS 不是合法 JSON: {exc}", "invalid_config") from exc
    require(isinstance(headers_raw, dict), "headers 必须是 JSON 对象", 500, "invalid_config")
    # 预设提供该上游的固定 header，用户在本地配置中按同名覆盖。
    headers = {**(preset.get("headers") or {} if preset else {}), **headers_raw}

    base_url = pick("UNIFY_BASE_URL", "base_url", (preset or {}).get("base_url"))
    require(isinstance(base_url, str) and base_url.strip(),
            "缺少 base_url：请在 config.json 或 UNIFY_BASE_URL 中提供上游 API 地址",
            500, "invalid_config")

    try:
        port = int(pick("UNIFY_PORT", "port", profile.default_port))
        admin_port = int(pick("UNIFY_ADMIN_PORT", "admin_port", 2766))
        timeout = float(pick("UNIFY_TIMEOUT", "timeout", 120))
    except (TypeError, ValueError) as exc:
        raise GatewayError(500, f"port/timeout 配置无效: {exc}", "invalid_config") from exc

    max_context_raw = pick("UNIFY_MAX_CONTEXT_TOKENS", "max_context_tokens")
    if max_context_raw is None or max_context_raw == "":
        max_context_tokens = None
    else:
        try:
            max_context_tokens = int(max_context_raw)
        except (TypeError, ValueError) as exc:
            raise GatewayError(500, f"max_context_tokens 配置无效: {exc}", "invalid_config") from exc

    trust_env_raw = pick("UNIFY_TRUST_ENV_PROXY", "trust_env_proxy", False)
    if isinstance(trust_env_raw, str):
        lowered = trust_env_raw.strip().lower()
        require(lowered in ("1", "true", "yes", "on", "0", "false", "no", "off", ""),
                "trust_env_proxy 必须是布尔值", 500, "invalid_config")
        trust_env_raw = lowered in ("1", "true", "yes", "on")

    # 代理：界面（或配置文件）里显式填写的值优先于环境变量，留空才回退到 UNIFY_PROXY。
    proxy = data.get("proxy")
    if proxy is None or proxy == "":
        proxy = pick("UNIFY_PROXY", "proxy")

    known = {
        "provider", "name", "mimic", "base_url", "headers", "chat_path", "models_path",
        "timeout", "max_context_tokens", "host", "port", "admin_port", "proxy",
        "trust_env_proxy", "active",
    }
    return Config(
        base_url=base_url,
        headers=headers,
        provider=provider,
        name=pick("UNIFY_NAME", "name"),
        mimic=mimic,
        chat_path=pick("UNIFY_CHAT_PATH", "chat_path", (preset or {}).get("chat_path", DEFAULT_CHAT_PATH)),
        models_path=pick("UNIFY_MODELS_PATH", "models_path", (preset or {}).get("models_path", DEFAULT_MODELS_PATH)),
        timeout=timeout,
        max_context_tokens=max_context_tokens,
        host=pick("UNIFY_HOST", "host", "127.0.0.1"),
        port=port,
        admin_port=admin_port,
        proxy=proxy,
        trust_env_proxy=trust_env_raw,
        extras={key: value for key, value in data.items() if key not in known},
    )


def load_config(path: str | None = None) -> Config:
    """从 JSON 文件加载配置；环境变量兜底，显式配置的 proxy 优先。"""
    config_path = Path(path or os.environ.get("UNIFY_CONFIG", "config.json"))
    data: dict = {}
    if config_path.exists():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GatewayError(500, f"无法读取配置文件 {config_path}: {exc}", "invalid_config") from exc
        require(isinstance(data, dict), "配置文件根节点必须是 JSON 对象", 500, "invalid_config")
    return config_from_data(data)


def load_stored_config(db_path: str | None = None, legacy_path: str | None = None) -> Config:
    """从 SQLite 读取激活的 provider 配置（首次运行从 config.json 迁移）。"""
    store = ensure_store(
        ConfigStore(db_path or os.environ.get("UNIFY_CONFIG_DB", DEFAULT_DB_PATH)),
        legacy_path or os.environ.get("UNIFY_CONFIG", "config.json"),
    )
    item = store.active()
    require(item is not None, "没有可用的 provider 配置，请通过 /ui/ 添加", 500, "invalid_config")
    return config_from_data(item["config"], apply_env=True)
