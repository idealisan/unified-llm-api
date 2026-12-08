# 003 - 模型能力显式覆盖与交集过滤

## 目标

让用户可以在网关层面**显式声明**某个模型的能力（如 `vision`、`tools`），并让 OpenCode 的 LM Studio 自动发现能正确识别这些能力，进而允许客户端向该模型发送图片、工具调用等。

核心原则：

1. **不按模型名猜测能力**，不自动补默认能力。
2. **本地配置 ∩ 上游模型列表取交集**，只输出两边都存在的模型。
3. 上游不可达时，对外模型列表为空，**不保留上次快照**。
4. 本地仅保存用户显式关心的模型配置（provider + model_id + 能力覆盖），不做模型有效性标记与清理。

## 现状

- `capabilities.model_metadata()` 只从上游返回的 `supports_*`、`capabilities`、`input_modalities`、`supported_parameters` 等字段提取能力，上游未声明的能力不会出现在模型卡里。
- 大部分 vLLM / 兼容上游的 `/v1/models` 只返回模型 ID、上下文长度等基础字段，不返回视觉能力，导致 OpenCode 的 LM Studio 插件把这些模型当作纯文本模型，客户端不显示图片入口。
- 目前没有“按模型显式覆盖能力”的入口，也没有模型列表持久化；每次请求都实时从上游拉取。

## 设计

### 1. 本地数据模型

复用现有 `configs` 表（每行一个 provider 的完整配置 JSON），在 provider 配置的 `data` 中增加 `models` 字段，记录该 provider 下用户显式配置的模型及其能力覆盖：

```json
{
  "provider": "vllm",
  "base_url": "http://127.0.0.1:8000/v1",
  "chat_path": "/chat/completions",
  "models_path": "/models",
  "headers": {},
  "models": {
    "qwen3-30b": {
      "vision": true,
      "tools": false,
      "context_length": 32768
    },
    "llama-3.1-8b": {
      "vision": false,
      "tools": true
    }
  }
}
```

- 主键为 `provider + model_id`（由 `models` 对象的 key 隐式决定，同一 provider 下不重复）。
- 只保存用户**显式配置**的模型，不保存上游返回的所有模型副本。
- `overrides` 中只允许用户手动设置的字段：`vision`、`tools`、`audio`、`video`、`reasoning`、`context_length` 等，值为布尔或整数。
- 不保存上游快照，不设 `enabled` / `valid` 标记。

### 2. 生成对外模型列表（取交集）

每次处理 `/v1/models`、`/api/v1/models`、`/api/tags` 时：

1. 从上游实时拉取最新模型列表（OpenAI `/v1/models` 格式，已有 `to_openai_models()` 转换）。
2. 读取本地 provider 配置里的 `models` 字段。
3. 按 `provider + model_id` 取交集：只有同时出现在上游列表和本地 `models` 中的模型才输出。
4. 上游不可达（网络错误、返回非 JSON、5xx 等）时，交集为空，**直接返回空列表 `{"object": "list", "data": []}`**，不抛出导致整个请求失败的错误（模型列表接口降级为空，不影响 chat 转发）。
5. 对交集中的每个模型，合并能力：
   - 先取上游实时声明（`model_metadata()` 的结果）。
   - 再叠加本地 `models[model_id]` 的覆盖，**本地覆盖优先级更高**。
   - 上游未声明且用户未配置的字段，不补默认。

### 3. 能力合并优先级

```
最终能力 = 上游声明 ⊕ 用户显式覆盖（用户覆盖优先）
```

覆盖只允许用户在管理页手动设置，代码里不出现基于模型名称后缀（如含 `vl`、`vision`）自动开启能力的逻辑。

### 4. 对外输出适配

所有三个原生端点从同一份交集列表输出：

- **OpenAI `/v1/models`**：只输出交集中的模型，`metadata` 中保留合并后的能力声明（`supports_images` 等）。
- **LM Studio `/api/v1/models`**：只输出交集中的模型；`capabilities` 一旦出现，就同时包含布尔型 `vision` 与 `trained_for_tool_use`；`max_context_length` 取用户覆盖的 `context_length` 或上游值（未知时为 `null`）；`loaded_instances` 仅在上下文长度已知时生成。
- **Ollama `/api/tags`**：只输出交集中的模型；`capabilities` 数组按合并后能力生成。

### 5. 上游不可达行为

模型列表接口**降级为空**，不抛出错误阻塞整个请求。Chat 转发路径不受影响（上游不可达时 chat 仍按现有逻辑返回 502）。

### 6. 管理界面

在 `admin.py` 管理页增加：

- 模型能力覆盖列表：展示当前 provider 下已配置的模型及其 `vision`/`tools` 等开关。
- 添加模型配置：输入模型 ID，选择能力开关。
- 编辑/删除模型配置。
- 刷新上游模型列表按钮：手动触发从上游拉取，用于交集判定。

## 开发步骤

1. `storage.py`：增加读写 provider 配置中 `models` 字段的辅助方法（`get_model_overrides(provider, model_id)`、`set_model_override(...)`、`remove_model_override(...)` 等，或直接在上层操作 JSON）。
2. `server.py`：改造 `_products()`，在上游列表与本地配置之间取交集，合并能力，上游不可达时返回空列表。
3. `profiles.py`：`lmstudio_models()` / `ollama_models()` 接收并应用本地覆盖，优先于上游声明。
4. `admin.py`：增加模型能力覆盖的 UI 与 API 端点。
5. 补充测试：交集过滤后未配置的模型不出现在 `/v1/models` 和 `/api/v1/models`；用户覆盖 `vision=true` 后，LM Studio 发现列表中该模型带 `capabilities.vision=true`；上游不可达时模型列表为空。
6. 确保现有回归测试（`tests/test_profiles.py`、`tests/test_conversion.py`、`tests/test_gateway.py`）继续通过。

## 风险与注意事项

- 上游暂时不可达时客户端模型列表为空，这是预期行为，不做缓存回退。
- 不得基于模型名自动推断能力，覆盖必须是用户显式配置。
- LM Studio 的 `capabilities` 必须保持 `vision` 与 `trained_for_tool_use` 成对出现，且为 JSON 布尔，不能出现缺字段或字符串 `"true"`。
- 同一 provider 下模型 ID 不可重复，配置写入前做去重校验。
