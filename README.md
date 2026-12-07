# unify-llm-api

一个轻量级的协议转换代理网关：把各家大语言模型提供商的 API，转换成统一的 **OpenAI Chat Completions** 协议，让更多客户端无需改造即可接入。

## 项目定位

**只做格式转换，不做鉴权。**

- 网关只负责消息格式与模型列表格式的转换。
- 上游 API 的地址和请求 header 完全由用户提供，网关原样透传。
- 不实现登录、OAuth、令牌刷新、账号管理等逻辑——这类适配过于复杂，也不是本项目的目标。

第一个适配目标是腾讯云原生构建（CNB）的 AI IDE API，作为适配器实现（`unify_llm_api/providers/tencent_cnb.py`，消息格式参考 `yxxawa/workbuddy_to_api`）。后续可扩展到其他提供商。

## 适配器架构

网关只依赖 `unify_llm_api/providers/base.py` 中的抽象基类 `ProviderAdapter`，不感知具体上游。新增适配器只需继承它、实现 `default_config()`，并按需覆盖三个转换钩子：

| 方法 | 作用 | 默认实现 |
| --- | --- | --- |
| `default_config()` | **抽象**：返回该 provider 的预设（base_url / 接口路径 / 固定 header） | 无 |
| `prepare_request(body)` | OpenAI 请求体 → 上游请求体 | 通用规范化 |
| `normalize_chunk(chunk, seen)` | 上游响应块 → OpenAI chunk | 通用规整 |
| `to_openai_models(product)` | 上游模型配置 → OpenAI `/v1/models` | 通用转换 |

实现后在 `unify_llm_api/providers/__init__.py` 的 `ADAPTERS` 注册表中登记即可。配置里用 `provider` 选择适配器；未指定时走 `GenericAdapter`（通用模式，需要自行提供 base_url）。

内置适配器：

- `tencent_cnb`：腾讯云原生构建（CNB）AI IDE API。
- `vllm`：vLLM OpenAI 兼容 API。vLLM 自身已提供 OpenAI 兼容端点，网关复用默认请求/响应/用量转换；模型卡只按上游 `/v1/models` 实际返回的 `max_model_len`、模态、工具/图片能力、推理档位与额外 metadata 转换，不按模型名猜测，上游未声明的能力不补 `false` 或空档位。
- `workbuddy`：腾讯 WorkBuddy / CodeBuddy 官方 API。除 IDE 风格 header 外，还会按 `base_url` 动态生成 `X-Domain`（用户配置中的同名 header 优先）。国际站可把 `base_url` 改为 `https://www.workbuddy.ai` 并覆盖相应 IDE header。

`tencent_cnb`、`vllm` 和通用模式只做格式转换：token 由用户自行放进本地配置的 `Authorization` header。`workbuddy` 额外内置了一套官方账号授权（见下）。

## 对外模仿的服务

同一个网关可以按需模仿三种本地推理服务，客户端选对应模式连过来即可：

| `mimic` | 默认端口 | `/v1/models` 的 `owned_by` | 额外原生端点 |
| --- | --- | --- | --- |
| `vllm`（默认） | 8000 | `vllm` | — |
| `ollama` | 11434 | `library` | `/`、`/api/version`、`/api/tags`、`/api/chat` |
| `lmstudio` | 1234 | `organization_owner` | `/api/v1/models` |

- OpenAI 兼容的 `/v1/chat/completions`、`/v1/models`、`/v1/models/{id}` 三种模式都提供。
- Ollama 与 LM Studio 的原生端点**始终注册**，不依赖当前 `mimic`，因此任意模式的客户端都能直接接入。
- `mimic` 只影响默认端口、模型卡 owner 与健康检查信息；上游地址、鉴权、消息转换仍由 `provider` 适配器决定。
- 默认端口只在没有显式指定 `port` 时生效；已有配置行里写死的端口不会被自动改写。在 Web UI 切换「模仿的服务」会自动把端口填成对应默认值。
- 运行时切换模仿对象或模仿端口不需要重启：网关先预绑定新端口，再持久化配置并热重载画像/上游，最后关闭旧监听。若新端口被占用或任一步失败，会清理新监听并恢复原端口、原画像和数据库配置；管理端监听不受影响。
- 当 `admin_port == port` 时管理端与模仿端合并监听；切到不同模仿端口后，原端口只保留管理接口，新端口提供模仿接口；切回管理端口会重新合并。

Ollama 原生端点按官方协议返回：`/api/tags` 给出 `models` 列表，并按上游声明附带 `capabilities`；`/api/chat` 支持流式 NDJSON 与非流式 JSON（含 `thinking`、`tool_calls`、`done` / `done_reason`、token 统计），请求中的 `messages[].images` 会转为 OpenAI 图片内容片段，`think` 的布尔开关或模型自定义级别会分别转换/透传。LM Studio 的 `/api/v1/models` 按官方 `models[]` 结构返回顶层 `max_context_length`、`format` 与 `capabilities`（含 `vision`、`trained_for_tool_use`、`reasoning.allowed_options/default`）。

为兼容 OpenCode 的 LM Studio 自动发现，`/api/v1/models` 始终包含 `max_context_length`（未知时为 `null`）；只有上下文长度已知时才生成 `loaded_instances`，且每项都带 `config.context_length`；`capabilities` 一旦出现就同时包含布尔型 `vision` 与 `trained_for_tool_use`。这样单个模型缺少可选信息不会导致 OpenCode 整份模型列表解码失败。

## WorkBuddy 账号授权

`workbuddy` 适配器支持参考仓库那套官方授权流程（仅此适配器）：

1. 在 Web UI 选择国区/国际账号并发起授权，网关请求官方 `/v2/plugin/auth/state` 拿到 `state` 与授权链接。
2. 用户点击链接在**官方网页**完成登录授权；UI 每秒轮询 `/api/workbuddy/login/{id}`。
3. 网关依次请求 `/v2/plugin/auth/token` 与 `/v2/plugin/login/account`，拿到 accessToken / refreshToken 和账号资料。
4. accessToken 到期前自动用 `X-Refresh-Token` 调 `/v2/plugin/auth/token/refresh` 刷新，并同步账号资料。
5. 对话与模型请求自动附带 `Authorization: Bearer <accessToken>` 及 `X-User-Id` / `X-Enterprise-Id` / `X-Department-Info`。
6. 对话请求按参考项目补齐渠道头（`X-Model-ID`、`X-Agent-Intent`、`X-Agent-Purpose`、`x-codebuddy-request`、`X-Private-Data`、`X-Conversation-*`），并按账号地区同步 `X-Domain` 与上游域名；首条消息不是 system 时自动补一条默认 system 提示（国际站要求）。缺少这些会被上游以 11128 拒绝。

所有令牌与账号资料都写在**当前 provider 配置行的 JSON 字符串**里（`workbuddy.accounts`），也就是 `providers_configuration.db` 的 `data` 列，不落任何额外文件；管理 API 读取时令牌显示为 `********`。未完成的登录只保存在内存，5 分钟过期。

> 其他适配器不需要这套流程：直接提供 URL、header 和 token 即可。

## 功能范围

| 对外接口 | 说明 | 上游接口（默认） |
| --- | --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions 对话接口，支持流式与非流式 | `/v2/chat/completions` |
| `GET /v1/models` | OpenAI 模型列表 | `/v3/config` |
| `GET /v1/models/{model_id}` | 查询单个模型 | `/v3/config` |
| `GET /health` | 健康检查（含 `mimic` / `provider` 信息） | — |
| `GET /api/tags` | Ollama 原生模型列表 | 同 `/v1/models` |
| `POST /api/chat` | Ollama 原生对话（流式 NDJSON / 非流式 JSON） | `/v2/chat/completions` |
| `GET /api/version`、`GET /` | Ollama 版本与存活性探针 | — |
| `GET /api/v1/models` | LM Studio 原生模型列表 | 同 `/v1/models` |

### 消息格式转换

- 合并 `system` / `developer` 消息为上游要求的单条 `system` 指令。
- 保留普通消息的 `content` 数组（含 `image_url` 等多模态片段）以及 `reasoning_effort`、`thinking`、`chat_template_kwargs`、`tools` 等扩展参数。
- 规范 `tool_choice`（命名工具 → `required` 并过滤工具列表）。
- 把 `response_format` 的 JSON 要求转换为 system 指令。
- 流式响应：把上游 SSE 数据块规整为 OpenAI `chat.completion.chunk`，并补发 `[DONE]`。
- 非流式响应：把上游流式数据块聚合为单个 `chat.completion`。
- 支持 `reasoning_content`、`reasoning`、`thinking`、`tool_calls`、`usage`、SSE 快照去重等细节；Ollama 原生响应会统一映射为 `message.thinking`。

### 模型列表转换

把上游 `/v3/config` 的 proprietary 配置：

- 按 `agents` / `availableModels` 过滤可见模型，排除图片/视频等非对话模型；
- 转换为 OpenAI `GET /v1/models` 的 `{"object": "list", "data": [...]}` 格式；
- 在 `metadata` 中保留 token 上限、推理强度、工具/图片能力等信息；能力只从上游显式声明的 `supports_*`、`capabilities`、`input_modalities`、`supported_parameters`、嵌套 metadata、`reasoning` / `thinking` 等字段提取，显式 `false` 如实保留，缺失信息不伪造；
- vLLM 标准 `/v1/models` 可能只返回模型基础字段；上游未返回图片、工具或推理声明时，网关不会根据模型名推断，客户端自然也拿不到这些能力声明；
- 上游若提供 `price` / `cost` / `rate` / `factor` 等费率字段，会收集到 `metadata.pricing`，并**拼接到 `metadata.name` 末尾**（如 `模型名 - x0.15`，不带字段名和等号），方便客户端把费率显示给用户；`id` 始终保持不变，不影响按 ID 发起对话。

### 用量统计

- 按 **整个项目 / provider（按配置的 `name`，留空时用 provider 预设名）/ model（按 `provider/模型ID`）** 三个维度统计请求数与输入、输出、总 token 数；同名模型来自不同 provider 时分开显示。
- 同时提供三个时间视角：**总体（不考虑时间）、按本地自然日、按本地自然月**，按请求完成时的本地日期/月份归档。
- 解析逻辑在 `ProviderAdapter.usage_from_chunk()` 基类默认方法里，具体 provider 无需实现；统计探针只在网关的公共 chunk 流一处，OpenAI 流式/非流式与 Ollama 原生端点共用。
- 只统计完整成功的请求；失败或中途断开的请求不计入。请求路径只做内存计数、没有任何数据库 I/O；写库在后台线程里每 60 秒刷盘一次并在退出时落库，不拖慢对话，重启后统计保留。统计失败不会影响对话。
- 数据写在 `providers_configuration.db` 的 `usage` 表，不记录任何消息正文或凭据。管理页「用量统计」Tab 可查看：最近更新显示本地化时间字符串，token 数达到千/百万/十亿量级时自动缩写为 K / M / B，悬停数字可看精确值；`GET /api/usage` 返回 JSON 快照。

## 技术栈

- Python 3.11+（已在 3.14 验证）
- 仅依赖 `aiohttp`（同时作为 HTTP 服务端与客户端）
- 使用 Python venv 隔离环境

## 快速开始

**macOS / Linux 一键启动**（自动创建 venv、安装依赖并启动）：

```bash
./start.sh
# 模仿 LM Studio（自动用 1234 端口）：./start.sh --mimic lmstudio
# 模仿 Ollama（自动用 11434 端口）：./start.sh --mimic ollama
# 其他参数：./start.sh --host 0.0.0.0 --port 8000 --config /path/to/config.json
```

**Windows 管理界面一键启动**：

```bat
start_admin.bat
```

脚本会用 `.venv` 启动网关并打开 `http://127.0.0.1:2766/ui/`。管理界面使用独立端口 `2766`，与模仿接口端口解耦：即使模仿端口（如 vLLM 的 8000）被占用，管理界面仍可正常启动和配置。

手动启动：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unify_llm_api
```

运行日志同时输出到终端和 `logs/gateway.log`，单文件超过 5 MB 自动轮转（保留 3 个备份）。日志只记录 ID、时间、错误码等元数据，不记录令牌或消息正文。

默认模仿 vLLM，监听 `127.0.0.1:8000`；管理界面独立监听 **http://127.0.0.1:2766/ui/**。打开管理页即可配置，无需手写 `config.json`。

用 `--mimic` 或管理界面的「模仿的服务」下拉框切换目标：vLLM(8000) / Ollama(11434) / LM Studio(1234)。端口也可单独用 `--port` 覆盖；在管理页保存或激活配置后，模仿监听会自动切换到新端口，无需重启，目标端口被占用时整次操作回滚。

## 配置

配置持久化在**当前目录**的 `providers_configuration.db`（SQLite），不再每次全量重写配置文件。首次启动会自动把旧的 `config.json` 迁移为数据库里第一条激活配置；之后以数据库为准。环境变量仍可覆盖配置值。

每个 provider 的配置存为数据库 `configs` 表里的一行 JSON，表只有两列（`id` 序号、`data` JSON 字符串）：

```
configs
  id   INTEGER PRIMARY KEY AUTOINCREMENT
  data TEXT NOT NULL      -- 单个 provider 的完整配置 JSON
```

同一个数据库里另有 `usage` 表保存 token 用量统计（周期、日期/月份、维度、计数），与 `configs` 表互不干扰。保存修改只 `UPDATE` 对应的那一行，不会触动其他 provider，也没有全文件读写的延迟。数据结构完全由 JSON 决定，SQLite 不参与建模。数据库路径可用 `--db` 或 `UNIFY_CONFIG_DB` 覆盖。

配置字段示例：

```json
{
  "provider": "tencent_cnb",
  "mimic": "vllm",
  "headers": {
    "Authorization": "Bearer your-token-here"
  },
  "proxy": "http://127.0.0.1:3030",
  "trust_env_proxy": false,
  "timeout": 120,
  "max_context_tokens": 32000,
  "host": "127.0.0.1",
  "port": 8000
}
```

- `provider`：内置提供商预设名。当前支持 `tencent_cnb`（腾讯云原生构建）与 `workbuddy`。预设提供该上游的 `base_url`、`chat_path`、`models_path` 及 IDE 风格固定 header，本地配置只需提供鉴权 token。不填则按通用模式，需自行给出 `base_url` 等字段。
- `name`：可选的配置名称/ID（1-64 字符）。同一 provider 类型可保存多行，用 `name` 区分；管理页列表显示它，用量统计里的 provider 名称也用它（留空时才回退到 provider 预设名）。
- `mimic`：对外模仿的服务，可选 `vllm`（默认）、`ollama`、`lmstudio`。决定默认端口与模型卡 `owned_by`；原生端点始终可用。
- `headers`：**自定义请求头**，按需填写，同名项会覆盖预设值。若上游不使用标准 Bearer Token，可在这里放任意鉴权头（如 `X-Api-Key`）。网关不做任何鉴权处理。
- `base_url` / `chat_path` / `models_path`：通用模式下手动指定上游地址与接口路径。
- `timeout`：上游请求超时（秒）。
- `max_context_tokens`：可选的上下文窗口上限（正整数，`null` 表示不限制）。设置后，模型列表里的 `max_model_len`、`metadata.max_input_tokens` 与 `context_lengths` 都不会超过该值；Ollama / LM Studio 原生列表同步受限。用于主动缩小窗口、降低资源占用与费用。
- `host` / `port`：模仿接口监听地址，默认 `8000`（由 mimic 决定）。保存后自动切换监听；端口被占用时整次保存回滚。由于 `host` 也用于管理端，修改 `host` 后管理端仍需重启才会迁移到新地址。
- `admin_port`：管理界面独立监听端口，默认 `2766`，与 `port` 无关；模仿端口被占用时管理界面仍可用。修改 `admin_port` 需要重启网关。

### 限制上下文窗口

在管理界面的「最大上下文 Token」或配置的 `max_context_tokens` 中设置一个正整数（例如 `32000`），所有对外模型卡的上下文参数都会被压到该上限以内；留空则不限制。这个限制只作用于模型列表的声明值，不会截断或改写实际对话请求。

### 通过 HTTP 代理访问上游

网关访问上游时支持 HTTP 代理，两种方式都可以在 Web 管理界面或配置里使用：

1. **显式指定**：设置 `proxy`（界面上的「HTTP 代理」），例如本机代理 `http://127.0.0.1:10808`；也可以用环境变量 `UNIFY_PROXY` 指定。
2. **读取环境变量**：设置 `trust_env_proxy: true`（界面上勾选「从环境变量读取代理」），网关会读取 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY`。

优先级：**界面/配置里显式填写的 `proxy` > `UNIFY_PROXY` 环境变量 > `trust_env_proxy` 开启时读取的 `HTTP_PROXY` 等系统代理**。也就是说，界面里填了代理就以界面为准；留空时才回退到环境变量。

代理只作用于网关发往上游的请求，不影响客户端访问网关本身。

环境变量：`UNIFY_CONFIG_DB`、`UNIFY_CONFIG`（旧配置迁移路径）、`UNIFY_PROVIDER`、`UNIFY_NAME`、`UNIFY_MIMIC`、`UNIFY_BASE_URL`、`UNIFY_HEADERS`（JSON 字符串）、`UNIFY_CHAT_PATH`、`UNIFY_MODELS_PATH`、`UNIFY_TIMEOUT`、`UNIFY_MAX_CONTEXT_TOKENS`、`UNIFY_HOST`、`UNIFY_PORT`、`UNIFY_ADMIN_PORT`、`UNIFY_PROXY`、`UNIFY_TRUST_ENV_PROXY`。

命令行也可覆盖监听地址和数据库路径：

```bash
python -m unify_llm_api --host 0.0.0.0 --port 8000 --admin-port 2766 --db providers_configuration.db --config config.json
```

## Web 管理界面

管理界面使用**独立端口**，默认 `http://127.0.0.1:2766/ui/`（可用 `--admin-port` 或 `UNIFY_ADMIN_PORT` 覆盖），与模仿接口端口无关；即使模仿端口被占用，管理界面仍能启动。默认进入「配置列表」tab，可以看到数据库里所有已保存的配置。列表上方有「+ 新增配置」，每一行都有「编辑」「删除」按钮（未激活的行另有「激活」）。点新增或编辑会切到「新增 / 编辑配置」tab，两者复用同一套表单，仅标题与保存按钮不同。删除当前激活的配置时会自动切换到剩下的一条；最后一条不可删除。第三个「用量统计」tab 可刷新并查看总体、按自然日、按自然月的 token 用量。WorkBuddy 授权卡片在「编辑」任意 workbuddy 配置行（包括未激活行）时都会显示，授权账号写入被编辑的那一行。

- 「测试上游连接」「查看当前模型」都放在列表 tab，针对当前激活的配置。模型列表可点「名称」或「价格 / 费率」表头排序，再点一次切换升降序。
- provider 选 `workbuddy` 时，表单自动隐藏上游 URL、对话/模型路径与自定义请求头：这些由内置预设固定，`X-Domain` 由适配器按域名生成、Authorization 由账号授权生成，保存时按预设覆盖。只保留代理、环境变量代理开关、最大上下文 Token、模仿服务以及网关自身的 timeout/host/port。国际站按授权账号的 region 自动切换到 `www.workbuddy.ai`。
- 表单可编辑模仿的服务、提供商预设、上游地址、接口路径、最大上下文 Token、自定义请求头、HTTP 代理等。切换「模仿的服务」会自动填入对应默认端口。
- 新增的配置默认未激活，需在列表里点「激活」后才用于实际请求；编辑未激活的配置只更新该行，不会切换当前激活项、也不会热重载。编辑或激活当前配置会立即生效，并自动切换模仿端口；目标端口被占用时保存/激活失败，原配置、原画像和原监听保持不变。修改管理端 `host` / `admin_port` 仍需重启网关。
- 敏感请求头（token / api-key 等，Authorization 除外）读取时显示为 `********`，不修改就保留原值。Authorization 仅个人/内部使用、后台由本人查看，按原样显示。

管理 API：

| 接口 | 说明 |
| --- | --- |
| `GET /ui/`、`GET /ui` | 管理页面 |
| `GET /api/config` | 读取当前配置（敏感字段已脱敏，Authorization 除外） |
| `GET /api/usage` | 读取 token 用量统计（总体 / 自然日 / 自然月 × 项目 / provider / model） |
| `POST /api/config` | 只更新当前 provider 所在行，热重载上游并按需切换模仿监听；失败回滚 |
| `POST /api/test` | 测试给定配置能否连通上游（空 body 表示用当前配置） |
| `POST /api/providers` | 新增一条 provider 配置（新行） |
| `GET /api/providers/{id}` | 读取指定配置行（脱敏），用于编辑表单回填 |
| `POST /api/providers/{id}` | 更新指定配置行；仅编辑激活行时热重载并按需切换监听；失败回滚 |
| `POST /api/providers/{id}/activate` | 激活指定配置，热重载并按需切换监听；端口占用时保持原激活配置 |
| `DELETE /api/providers/{id}` | 删除指定配置（删激活行会自动切换到另一条并切换监听；至少保留一条） |
| `GET /api/workbuddy/accounts` | 列出已授权账号；可用 `?row_id=<配置行id>` 指定目标行（不带则用激活行） |
| `POST /api/workbuddy/login` | 发起授权，body 可含 `region: cn/intl`、`row_id` |
| `GET /api/workbuddy/login/{id}` | 轮询授权状态，可带 `?row_id=` |
| `DELETE /api/workbuddy/login/{id}` | 取消待授权请求，可带 `?row_id=` |
| `DELETE /api/workbuddy/accounts/{id}` | 移除本地授权账号，可带 `?row_id=` |

> 管理界面仅监听本机（默认 `127.0.0.1`），没有额外的登录鉴权。请勿把网关直接暴露到公网，也不要在不受信任的网络环境中使用。

## 调用示例

```bash
# 对话（非流式）
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"<模型ID>","messages":[{"role":"user","content":"你好"}]}'

# 对话（流式）
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"<模型ID>","messages":[{"role":"user","content":"你好"}],"stream":true}'

# 模型列表
curl http://127.0.0.1:8000/v1/models
```

任何 OpenAI SDK 只需把 `base_url` 指向 `http://127.0.0.1:8000/v1` 即可接入。

Ollama 客户端（把 `OLLAMA_HOST` 指向网关即可，无需改代码）：

```bash
OLLAMA_HOST=http://127.0.0.1:11434 ollama run hy4flash-free "你好"
curl http://127.0.0.1:11434/api/tags
curl http://127.0.0.1:11434/api/chat -d '{"model":"hy4flash-free","messages":[{"role":"user","content":"你好"}],"stream":false}'
```

LM Studio 模式（OpenAI 兼容）：

```bash
curl http://127.0.0.1:1234/v1/models
curl http://127.0.0.1:1234/api/v1/models
curl http://127.0.0.1:1234/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model":"hy4flash-free","messages":[{"role":"user","content":"你好"}]}'
```

## OpenCode 接入（vLLM 兼容模式）

网关按 vLLM 的模型卡格式返回 `owned_by: "vllm"` 与 `max_model_len`，可被 OpenCode 的 vLLM 自动发现识别。OpenCode 配置示例：

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "vllm/hy4flash-free",
  "providers": {
    "vllm": {
      "settings": {
        "baseURL": "http://127.0.0.1:8000/v1"
      },
      "models": {
        "hy4flash-free": {
          "compatibility": { "reasoningField": "reasoning_content" }
        }
      }
    }
  }
}
```

- 网关不要求客户端鉴权，因此不要配置 `apiKey`。
- OpenCode 的 vLLM 自动发现只读取 `id`、`owned_by`、`max_model_len` 并按文本输入输出注册模型，**不会消费网关模型卡里的图片、工具或推理 metadata**。如需这些能力，按 OpenCode 文档改用「兼容服务器」方式手动声明，这不是网关继续补字段就能让自动发现生效的。
- 上游返回的推理内容可能位于 `reasoning_content` 或 `reasoning`，网关会分别保留；示例按 `reasoning_content` 设置 `reasoningField`，上游使用另一字段时相应调整。

## OpenCode 接入（LM Studio 自动发现）

OpenCode 内置的 LM Studio 插件会探测 `http://127.0.0.1:1234/api/v1/models`。使用 `--mimic lmstudio` 默认端口时无需额外配置；自定义地址可在 OpenCode 中设置 `providers.lmstudio.settings.baseURL`（包含 `/v1`）。

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "lmstudio": {
      "settings": { "baseURL": "http://127.0.0.1:1234/v1" }
    }
  }
}
```

## 项目结构

```
unify-llm-api/
├── start.sh                 # Mac/Linux 一键启动脚本
├── start_admin.bat          # Windows 管理界面一键启动（默认 2766）
├── config.example.json      # 配置示例
├── requirements.txt
├── unify_llm_api/
│   ├── __main__.py          # 命令行入口
│   ├── config.py            # 配置加载与保存
│   ├── errors.py            # 错误类型
│   ├── upstream.py          # 上游请求转发
│   ├── protocol.py          # 消息格式与流式协议转换
│   ├── capabilities.py      # 上游图片/工具/多模态/推理能力提取
│   ├── catalog.py           # 模型列表转换
│   ├── server.py            # HTTP 路由
│   ├── admin.py             # Web 管理界面与配置 API
│   ├── storage.py           # SQLite 两列配置存储
│   ├── usage.py             # Token 用量统计与持久化
│   ├── auth_workbuddy.py    # WorkBuddy 授权与令牌维护
│   ├── profiles.py          # vLLM / Ollama / LM Studio 模仿画像与原生协议转换
│   └── providers/           # 提供商适配器
│       ├── base.py          # ProviderAdapter 抽象基类（含默认 usage 解析钩子）
│       ├── tencent_cnb.py   # 腾讯云原生构建 CNB 适配器
│       ├── vllm.py          # vLLM OpenAI 兼容适配器
│       ├── workbuddy.py     # 腾讯 WorkBuddy 官方适配器
│       └── __init__.py      # 适配器注册表
└── tests/
    ├── test_conversion.py   # 格式转换单元测试
    ├── test_gateway.py      # 端到端测试（模拟上游）
    ├── test_config.py       # 配置与 provider 预设测试
    ├── test_admin.py        # 管理界面与配置 API 测试
    ├── test_storage.py      # SQLite 存储测试
    ├── test_adapters.py     # 适配器抽象与注册表测试
    ├── test_auth_workbuddy.py # WorkBuddy 授权流程测试
    ├── test_profiles.py     # 模仿画像与 Ollama / LM Studio 原生端点测试
    └── test_usage.py        # Token 用量统计测试
```

## 测试

```bash
python -m unittest discover -s tests -v
```

测试使用本地模拟上游，不依赖真实 API 或网络。

## 工作进度

- [x] 初始化 Git 仓库
- [x] Python venv 环境与依赖管理
- [x] 腾讯 API → OpenAI Chat Completions 格式转换（消息 + 流式）
- [x] 腾讯模型列表 → OpenAI `/v1/models` 格式转换
- [x] 自定义 URL 与自定义 header 透传
- [x] HTTP 代理支持（显式配置 + 环境变量）
- [x] 单元测试与端到端测试
- [x] 腾讯云原生构建（CNB）API 预设模块
- [x] 真实上游 API 联调验证（经 HTTP 代理）
- [x] 对齐 vLLM 兼容模式（默认端口 8000、模型卡格式）
- [x] Mac/Linux 一键启动脚本 `start.sh`
- [x] Web 管理界面与配置热重载
- [x] SQLite 配置持久化（两列表、按 provider 行级更新）
- [x] ProviderAdapter 抽象基类与适配器注册表
- [x] WorkBuddy 官方 API 适配器（含动态 X-Domain）
- [x] WorkBuddy 官方账号授权与令牌刷新（数据存于配置行 JSON）
- [x] 多服务模仿画像：vLLM / Ollama / LM Studio（端口、模型卡、原生端点）
- [x] 多模态与推理能力透传：按上游声明转换图片/工具/reasoning 档位，Ollama 图片与 think、响应 thinking 互转
- [x] Provider 级上下文窗口上限（模型卡 max_model_len / max_input_tokens clamp）
- [x] Token 用量统计：项目 / provider / model × 总体 / 本地自然日 / 本地自然月（抽象层解析钩子，管理页可查）
- [ ] OpenAI Responses API 适配
- [ ] Anthropic Messages API 适配
- [ ] 其他模型提供商适配
