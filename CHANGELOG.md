# 更新日志

## v0.3.0

- **架构重构：明确定位为小窝插件（`astrbot_plugin_nest_diary_connector`）的外部增强插件**。
- 移除内置 LLM 二次总结功能（删除 `use_current_provider_for_summary`、`fallback_summary_provider_id` 及总结提示词/历史转文本链路），彻底杜绝二次总结耗时、额外 token 消耗、摘要跨日滚雪球与元数据噪声。
- 改为由爆破插件内部直接联动小窝插件实例（并支持只读回退到小窝插件数据目录），无需让 bot 额外调用 `read_diary` 或撰写 `diary_summary` 参数：
  - 按当前会话 `unified_msg_origin` 只读精准匹配对应日记本，严格隔离不同会话，杜绝串群/跨人读取。
  - 按配置时区对齐**当日或昨日**日记（适配凌晨 `00:00` 跨日写昨日日记场景），结合 `recent_diary_hours`（默认 `36` 小时）写入时间窗，仅取最新写入的 **1 篇**日记，避免多拿或误拿 WebUI 编辑过的陈年旧日记。
  - 剥离 frontmatter 与 `/media/blobs/...` 等元数据噪声，仅保留日期、标题与干净正文注入新会话。
- 简化 `perform_memory_transfer` 工具签名为仅接收 `user_confirmed`，增强 `/sl status` 显示小窝联动来源、匹配日记本与最近可带入日记信息，并同步更新 `README.md`、`_conf_schema.json` 与 `skills/context-cutover/SKILL.md`。

## v0.2.2

- 强化插件自带 `skills/context-cutover/SKILL.md` 的工具调用安全规则：在 `description` 与原则首条明确“仅在用户明确指示（或用户主动配置的定时任务）下使用，严禁私自或自行调用”，完整继承本地旧副本的安全边界。
- 修复 AstrBot `4.30.0` 对话历史解析中的噪声与 Bug：
  - `_stringify_content()` 跳过 `think`/`thinking`/`reasoning` 内部思考块，不再把 `"think"` 等字段名误拼入总结输入；跳过 `_no_save` 瞬态块与 `<RAG-Faiss-Memory>` 召回记忆块，并将每条用户消息重复附带的 `<system_reminder>` 样板精简为紧凑时间戳；媒体块转为简洁占位符。
  - `_history_to_text()` 对单条超长 `tool` 输出和 `tool_calls` 参数进行中间折叠，并剥离既有接续备忘的外层模板前后缀，避免总结输入被源码/SKILL 原文与套娃模板撑大。

## v0.2.1

- 修复在 AstrBot `4.30.0` 事件溯源持久化（`ConversationEventWriter`）下，通过 LLM 工具 `perform_memory_transfer` 触发爆破且启用 `delete_old_conversation` 时，因在当前轮次尚未结算前同步删除旧会话而触发 `ConversationPersistenceError: Conversation context was not acknowledged`（`ValueError: Conversation not found`）导致本轮回复失败的问题。
- 在 LLM 工具调用或检测到当前会话存在活跃 `AgentTurn` 时，改为先完成新会话创建与前情提要注入、并立即切换 `sel_conv_id`，待当前轮次完成工具结果落盘、自然回复用户并释放会话执行锁后，再自动清理旧会话。
- 新增 `terminate()` 清理未完成的后台清理任务，并补充基于真实 AstrBot `4.30.0` `ConversationEventWriter` + `ToolLoopAgentRunner` + `MainAgentSession` 的端到端回归测试。

## v0.2.0

- 纯净适配 AstrBot `4.30.0`，移除已弃用的 `@register` 装饰器并消除 `DeprecationWarning`。
- `metadata.yaml` 将 `astrbot_version` 提升至 `>=4.30.0,<5`，并补充 `links` 字段。
- 清理旧版消息事件多层属性兜底壳与无效 `_clean_ltm_session` 标记，按 4.30 工具调用链直接解析 `AstrMessageEvent` / `ContextWrapper`。
- 适配 AstrBot 4.30 原生插件 Skill 发现机制，直接切换插件自带 `context-cutover` Skill 开关，不再重复复制到 `data/skills/`。
- 新增 `tests/` 回归测试套件，基于真实 AstrBot 4.30 事件溯源 `ConversationManager` + `SQLiteDatabase`、`ActiveEventRegistry`、`SkillManager` 验证 `/sl`、LLM 工具、定时同步与新会话续聊。

## v0.1.2

- 对照 AstrBot 最新 `de572e3` 工具调用链，收窄并优化消息事件兼容解析逻辑。
- 优先支持官方新版 `ContextWrapper.context.event` 路径，同时保留旧版 `AstrMessageEvent` 直传兼容。
- 保留少量旧壳子字段兼容，避免递归扫描任意对象属性导致误判。

## v0.1.1

- 修复 AstrBot 新版工具调用传入 `ContextWrapper` 后，爆破工具无法读取真实消息事件的问题。
- 兼容旧版直接传入 `AstrMessageEvent` 与新版 `ctx.context.event` 的调用路径。
- 工具无法解析事件时返回明确错误，避免继续触发缺属性异常。

## v0.1.0

- 新增 `perform_memory_transfer` 爆破工具。
- 新增 `/sl` 指令。
- 新增当前模型总结、备用模型总结、隐藏工具规范注入。
- 新增 `context-cutover` skill。
- 新增定时爆破会话绑定和主动任务同步。
