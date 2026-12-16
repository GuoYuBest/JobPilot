# 监测页面源码

按请求组织来自同源接口的开发事件，在浏览器中绘制流程图、显示详情和筛选日志。没有模型、数据库或文件访问权限。

- `main.tsx` 挂载 `Monitor.tsx`，统一管理请求选择、节点选择和筛选条件。`History.tsx` 展示可搜索的请求历史。
- `request-link.ts` 解析 `#request=<完整请求编号>`，按精确编号定位。收到快照前等待加载，未命中或链接无效时提示用户，点击历史项可切换请求，点击天线图标可清除定位。
- `use-events.ts` 订阅快照和增量，暂停时关闭连接。重连后整体替换窗口，避免重复计入。
- `trace.ts` 按请求编号汇总。仅从 `request.started` 读取脱敏摘要 `request_summary` 和来源 `entry`，`chat` 表示 Codex 对话，`manual` 表示直接调用，缺失时显示未标注。`candidateRoles` 和 `calledRoles` 分别按 `intent.matched` 和 `agent.started` 首次出现的顺序去重。所有出现过的角色用于搜索。
- `labels.ts` 复用[监测 API](../../backend/README.md)校验过的字段和固定文案。页面优先展示 `tool_action`，其次为 `tool_name` 和工具类型。用 `trace.ts` 的配对结果在同请求、角色、轮次和编号内补全名称和操作。名称、操作或类型冲突时分开显示。没有编号时仅按类型配对，同类并发可能不准确。失败原因 `failure_reason` 仅展示在失败结果上。展示和搜索不会改写接口事件或导出内容，也不从文案推断需求和命令。
- `tool-groups.ts` 在 `trace.ts` 配对后按所属阶段分组，截断窗口中缺少上级阶段的工具按调用方分开。React Flow 负责画布，分组和预览共用于流程图和时间线，避免把数十次调用平铺到一排。
- `trace.test.ts`、`labels.test.ts` 和 `tool-groups.test.ts` 用虚构事件覆盖多角色中断、工具配对、窗口滚动、中文文案、搜索、分组展开、日志定位与旧数据。
- `FlowPanel.tsx` 绘制只读流程图和时间线。`Details.tsx` 展示指标和选中节点。`LogPanel.tsx` 支持日志筛选和展开。样式按基础界面、流程画布和响应式布局拆分。

## 流程数据契约

[DevelopmentProgress.tsx](DevelopmentProgress.tsx) 在原请求概览下方展示开发流程，复用 `StatusIcon`、`roleName`、`stateText` 和明暗主题。点选阶段可固定查看依据，点「跟随进度」恢复自动定位。需求和任务使用原生 `details` 展开，所有正文按文本渲染。

[development-progress.ts](development-progress.ts) 复用 `buildTraces` 的意图、角色节点和结束状态。仅有日志时，开发和测试按执行意图、本次授权、实际调用及各自唯一的执行回执确认「已回执」。只读审查还须见到分派成功才标记「已答复」。不从模型耗时、请求摘要、实例创建或角色顺序生成需求、任务、优先级或交付结论。

[EventBatch](../../backend/monitor_events.py) 沿用 `/api/stream` 的 `snapshot` 与 `append`，在 `events` 同级提供可选的 `workflows` 数组。每项是一个请求的完整展示数据，省略不可用字段。结构见 [workflow.ts](workflow.ts) 和[后端契约](../../backend/README.md#开发流程)。

| 字段 | 内容 |
| --- | --- |
| `request_id` | 复用 `isRequestId`，必须与窗口中的完整编号相同。独立事件不关联 |
| `stages` | 数组。每项含唯一的 `stage`、`status` 和可选脱敏文本 `summary`，可说明进展或受阻原因 |
| `document` | 可选对象。按需提供字符串 `goal`、`scope`、`acceptance`、`questions`、`reverse`、`counterexample`、`conflict`、`feasibility` |
| `tasks` | 可选数组，后端按调度顺序返回。每项含唯一正整数 `id`、`title`、`role`、`priority`（P0、P1、P2）、前置编号数组 `dependsOn`、`acceptance`、`status` 和可选 `summary`。空数组代表没有子任务 |

阶段按 `intent`、`enhancement`、`validation`、`document`、`breakdown`、`prioritization`、`development`、`testing`、`review`、`delivery` 展示。阶段和任务接受 `pending`、`running`、`completed`、`blocked`、`failed`、`skipped`、`unknown`。后端负责验证依赖、执行权限和实际结果。

`readWorkflows` 使用请求编号精确匹配。快照替换全量，增量按请求覆盖，不沿用被替换的文档或任务。编号重复或结构错误的请求提示数据无效，保留可用日志。离开事件窗口的资料不再保留。前端不将流程资料写入日志、导出或本地存储。后端仅提供固定词表摘要和已校验的统计，不传原始输入、模型原文、命令或凭据。

继续消费 [LangChain 监听器](../../../logger/langchain_events.py) 通过 `Runnable.with_listeners` 和 `Run.latency` 产生的事件和耗时。`langchain-core` 1.9.5 的 `Runnable.astream_events` 会执行链，流中可含输入和输出，无法用于浏览器只读观察。这里不涉及提示词、文档加载、HTML 解析、转换、切分、检索或模型调用。

[回归测试](development-progress.test.ts) 使用虚构日志和可选流程数据检查跨请求隔离、回执、只读角色、错误、快照替换和增量更新。桌面操作见[查看开发流程](../README.md#查看开发流程)。
