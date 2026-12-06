# 002 Token 用量统计

## 背景

需要按 provider、模型与整个项目三个维度统计 token 用量，并且统计逻辑必须落在抽象层，不能要求每个 provider 适配器各自实现，也不能改变或打断现有对话主流程。

## 验收标准（AC）

1. 统计解析能力由 `ProviderAdapter.usage_from_chunk()` 基类默认方法提供，现有适配器无需改动，新增 provider 自动继承。
2. 探针只埋在 `Gateway._chunks()` 一处，OpenAI 流式、OpenAI 非流式、Ollama 原生 `/api/chat` 三种协议共用。
3. 不改写请求体、响应体、header、chunk 内容与发送条件；原有全部测试保持通过。
4. 统计解析失败、记录失败、写库失败都必须被吞掉，仅记录元数据日志，不影响客户端请求。
5. 只统计完整成功读完上游响应的请求；连接失败、上游报错、流中途断开的请求不计数。
6. 统计维度：整个项目、provider（按配置的 `name`，留空时回退到 provider 预设名）、model（按请求里的模型 ID）。
7. 时间维度：不考虑时间的总体统计、按本地时间自然日的统计、按本地时间自然月的统计；分桶依据为请求完成时的本地日期/月份。
8. 数据写入现有 `providers_configuration.db` 的 `usage` 表，与 `configs` 表共存；配置表的读写与普通列数不受影响。
9. 后台每 60 秒刷盘一次，网关退出时再刷盘；刷盘通过 `asyncio.to_thread` 执行，不阻塞事件循环；重启后统计保留。
10. 管理页新增「用量统计」Tab，含「总体 / 按自然日 / 按自然月」三个子视图，数据来自 `GET /api/usage`。
11. 不提供统计重置接口。
12. 不记录任何消息正文、用户名、令牌或凭据，只保存计数、provider 名称、模型 ID 与日期/月份。
13. 不引入新依赖。
14. `GET /api/usage` 同时返回机器可读的 `updated_at` 与本地化的 `updated_at_local`（如 `2026年12月06日 12:02:40`），管理页显示后者。
15. 管理页里的 token 数量按数量级显示：小于 1000 显示原值，达到 K / M / B 时自动缩写；请求数仍显示精确值。
16. 模型维度的 key 带 provider 前缀（`provider/model`），同名模型来自不同 provider 时可区分。
17. 请求路径只做内存计数，没有任何 SQLite I/O；统计写库在后台任务里通过 `asyncio.to_thread` 执行，且写库前在事件循环里取一份不可变快照，避免与请求线程并发改字典。测试验证请求过程中不会调用写库。
18. 管理页中缩写显示的 token 数字，鼠标悬停时通过 tooltip 显示带千分位的精确值。
19. 每个 provider 配置行可填 `name`（1-64 字符）：管理页列表与编辑表单显示它，用量统计按它作为 provider 维度名称；留空时回退到 provider 预设名。同名 provider 类型可存多行并用 `name` 区分。
20. WorkBuddy 授权不再要求"当前激活行"：编辑任意 workbuddy 行（含未激活）都显示授权卡片，账号写入该行；`row_id` 非法或指向非 workbuddy 行时返回 400。

## 实现要点

- 新增 `unify_llm_api/usage.py`：`UsageCounters`（容错吸收、累加、序列化）与 `UsageTracker`（三层 × 三时段聚合、SQLite 持久化、后台刷盘）。
- `providers/base.py`：新增非抽象方法 `usage_from_chunk()`，默认读取标准 `chunk["usage"]`。
- `server.py`：`Gateway` 持有 `UsageTracker(store.path)`，在 `start()` / `close()` 中启停；`_chunks()` 在生成器开始时捕获 adapter 与 provider，逐块吸收 usage，循环正常结束后记录一次，`finally` 只负责释放响应。
- `admin.py`：管理页第三个 Tab 与三个子视图；`GET /api/usage` 返回快照；其余管理接口不变。
- WorkBuddy 授权卡片改为：编辑任意 workbuddy 配置行（含未激活行）时都显示；授权 API 通过 `row_id` query（或 `X-Provider-Row` 头）指定目标行，账号写入该行 JSON。`server.py` 增加 `Gateway.auth_for_row()`，按配置行缓存 auth 实例以保留未完成的登录。没带 row_id 时兼容旧路径，仍指向激活行。
- `storage.py` 未改动，`usage` 表由 `UsageTracker.start()` 自己建。

## 验证

- `.venv/bin/python -m unittest discover -s tests -v`：100 项通过（原有 88 项 + 新增 12 项）。
- 新增测试覆盖：usage 容错与合并、基类默认钩子、三层聚合与本地日/月分桶、同库共存与重启恢复、记录异常吞掉、本地化时间字符串、同名模型按 provider 区分、非流式与流式统计、失败请求不计数、请求路径不写库、钩子抛异常仍正常完成对话、管理页 Tab 存在。
- 用 Node 检查管理页 JS 语法、`formatTokens` 的 K / M / B 换算，以及 `usageRow` 生成的 tooltip 精确值。
- 未重启正在运行的网关实例；浏览器交互由用户手动实测。
