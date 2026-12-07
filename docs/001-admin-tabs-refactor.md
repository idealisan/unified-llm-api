# 001 管理页双 Tab 重构

## 背景

原管理页所有卡片平铺在一页，打开即进入编辑表单，用户看不出「现在有哪些已保存配置」，新增/编辑/激活/删除混在一起。改为默认配置列表 + 独立新增/编辑表单。

## 验收标准（AC）

1. 打开 `/ui/` 默认显示「配置列表」tab，表单 tab 默认隐藏。
2. 列表上方有「+ 新增配置」按钮；每一行都有「编辑」按钮，未激活行另有「激活」「删除」。
3. 新增与编辑复用同一表单，仅标题（`#form-title`）与保存按钮（`#save-btn`）文案不同。
4. 点「新增配置」打开空白/默认值表单（provider 为空、mimic 默认 vllm、端口取画像默认值、请求头为空），不复制当前激活配置。
5. 点某行「编辑」时 `GET /api/providers/{id}` 回填该行，表单标题带行 id。
6. 「测试上游连接」「查看当前模型」位于列表 tab，均针对当前激活配置（测试用空 body 的 `/api/test`）。
7. `POST /api/providers/{id}` 可编辑任意行；编辑非激活行只更新该行，`active` 不变，不调用 `Gateway.reload()`，`active_id` 不变。
8. 编辑当前激活行走热重载路径，返回 `restart_required`（管理端 host/admin_port 变化时为真；mimic port 动态切换不要求重启）。
9. 脱敏值（MASK）必须按**被编辑行**还原，不能把激活行的密钥写进其他行。
10. 表单未提交的扩展字段（如 `workbuddy.accounts` 授权令牌）在新增、覆盖保存、编辑三条路径上都不得被抹掉。
11. WorkBuddy 授权卡片只在「编辑当前激活的 workbuddy 行」时显示；其他情况隐藏并提示先激活。
12. Authorization 请求头按既有规则不脱敏，不因本次重构改变。
13. 每一行都有删除按钮；删除激活行时自动接管到剩下的一条并热重载、更新 `active_id`；删除非激活行不影响当前配置；最后一条不可删除。
14. provider 为 workbuddy 时，编辑表单隐藏 base_url / chat_path / models_path / 自定义请求头，仅保留代理、环境变量代理开关、最大上下文 Token、模仿服务和网关 timeout/host/port；这些固定项由预设填充并在保存时覆盖旧手工值。国际账号按 region 自动切换上游域名。
15. 切换 mimic 或 port 时，运行时先预绑定新模仿端口，再持久化并热重载，最后关闭旧监听；新端口被占用或任一步失败时，旧监听、旧画像和数据库配置均保持不变。管理端口与模仿端口独立，合并监听时切到不同端口只拆分模仿接口，不中断管理服务。

## 实现要点

- 新增 `GET /api/providers/{id}`、`POST /api/providers/{id}`（`unify_llm_api/admin.py`）。
- `_restore_masks(body, current)` 的 `current` 取目标行 `config_from_data(row["config"], apply_env=False)`。
- `POST /api/config` 与编辑接口均从原行补齐表单未提交的键。
- `RuntimeListeners`（`unify_llm_api/server.py`）管理 admin/mimic runner 与 TCPSite；`_apply_config_change_locked()`（`unify_llm_api/admin.py`）串起预绑定、数据库持久化、热重载、提交与回滚，所有配置写路径共用 `config_lock` 串行化。
- 运行时 admin/mimic 应用按站点角色开放路由；合并端口拆分为独立端口时，原 TCPSite 继续提供管理接口，避免管理服务中断。
- `PAGE` 用 `.tab-bar` + `#panel-list` / `#panel-form` 两个 panel，JS 新增 `showTab` / `beginAdd` / `beginEdit` / `fillForm` / `updateWbCard` / `reloadForm`。

## 验证

- `.venv/bin/python -m unittest discover -s tests -v`：79 项通过（含新增 7 项编辑/接口用例）。
- 独立端口启动验证页面结构与接口；不触碰正在运行的 8000 实例。
- 浏览器交互由用户手动实测。
