# 监测页面源码

按请求组织来自同源接口的开发事件，在浏览器中绘制流程图、显示详情和筛选日志。没有模型、数据库或文件访问权限。

- `main.tsx` 挂载 `Monitor.tsx`，统一管理视图切换、请求选择、节点选择和筛选条件。`History.tsx` 展示可搜索的请求历史。
- `request-link.ts` 解析 `#request=<完整请求编号>`，按精确编号定位。收到快照前等待加载，未命中或链接无效时提示用户，点击历史项可切换请求，点击天线图标可清除定位。
- `use-events.ts` 订阅快照和增量，暂停时关闭连接。重连后整体替换窗口，避免重复计入。
- `trace.ts` 按请求编号汇总。仅从 `request.started` 读取脱敏摘要 `request_summary` 和来源 `entry`，`chat` 表示 Codex 对话，`manual` 表示直接调用，缺失时显示未标注。`candidateRoles` 和 `calledRoles` 分别按 `intent.matched` 和 `agent.started` 首次出现的顺序去重。所有出现过的角色用于搜索。
- `labels.ts` 复用[监测 API](../../backend/README.md)校验过的字段和固定文案。页面优先展示 `tool_action`，其次为 `tool_name` 和工具类型。用 `trace.ts` 的配对结果在同请求、角色、轮次和编号内补全名称和操作。名称、操作或类型冲突时分开显示。没有编号时仅按类型配对，同类并发可能不准确。失败原因 `failure_reason` 仅展示在失败结果上。展示和搜索不会改写接口事件或导出内容，也不从文案推断需求和命令。
- `tool-groups.ts` 在 `trace.ts` 配对后按所属阶段分组，截断窗口中缺少上级阶段的工具按调用方分开。React Flow 负责画布，分组和预览共用于流程图和时间线，避免把数十次调用平铺到一排。
- `trace.test.ts`、`labels.test.ts` 和 `tool-groups.test.ts` 用虚构事件覆盖多角色中断、工具配对、窗口滚动、中文文案、搜索、分组展开、日志定位与旧数据。
- `FlowPanel.tsx` 绘制只读流程图和时间线。`Details.tsx` 展示指标和选中节点。`LogPanel.tsx` 支持日志筛选和展开。样式按基础界面、流程画布和响应式布局拆分。

## 开发计划

- `Workbench.tsx` 用 React 的 `Activity` 所保留的组件状态管理当前草稿和确认。两种视图共用 `Monitor.tsx` 的 `useEvents()`，工作台不另建连接。复制复用 `Details.tsx` 的 `CopyButton` 和 `navigator.clipboard.writeText`。复制失败可手动选择只读文本。`workbench.css` 沿用监测台的面板及明暗主题变量。
- `work-plan.ts` 生成供人复制的分析材料，按白名单读取人工粘贴的 JSON。要求 `goal`、`scope`、`acceptance`、`questions`、`reverse`、`counterexample`、`conflict`、`feasibility`、`comparison`、`ab` 为字符串，以及数组 `tasks`。每项只包含字符串 `title`、`role`、`priority`、`acceptance` 和整数数组 `dependsOn`，编号从 1 开始按数组顺序分配。不能导入授权、状态、原话或回执。此格式仅供草稿交换，未新增 HTTP 接口。
- [plan-progress.ts](plan-progress.ts) 用 `work-plan.ts` 的 `requirementGaps`、`requirementIssue` 和 `previewOrder` 的结果生成步骤与定位目标。`Workbench.tsx` 复用已有页面切换，用原生 `focus`、`scrollIntoView` 定位。已记录的合理性验证仍需人工核实。
- `trackTasks` 用 `request-link.ts` 的 `isRequestId` 和 `selectTrace` 精确关联。顶部步骤与 `TaskPlan.tsx` 共用同一组结果。按[逐项交接](../../../development/README.md#工作台逐项交接)核对单一实际角色、请求起止与意图。开发和测试另核对 `request.started.authorized` 与该角色唯一的 `execution.report`。只读角色只统计讨论或草案答复。编号重复、多角色或证据冲突时保留可见记录，提示核对。`labels.ts` 和 `work-plan.ts` 的 `roleReceipt` 继续展示原请求与角色回执。
- 监测接口不提供任务关系、分派权限或验收结论。页面只汇总可见证据，不推断前置任务已验收。锁定的 LangChain `HumanInTheLoopMiddleware` 和 LangGraph `interrupt` 用于暂停和恢复服务端执行，无法提供这些只读步骤。继续使用 [LangChain 回调事件](../../../logger/README.md)和现有耗时。这里没有提示词编排、文档加载、HTML 解析、转换、切分、检索或模型调用。
- `work-plan.test.ts` 和 `request-link.test.ts` 用虚构输入覆盖草稿契约、澄清与可选验证、循环与失效依赖、优先级、步骤定位、授权缺失、角色回执、受阻与待验收。桌面操作与验证要点见[工作台说明](../README.md#在开发工作台整理计划)。
