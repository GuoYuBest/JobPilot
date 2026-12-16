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
