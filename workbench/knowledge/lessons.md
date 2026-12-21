# 开发经验

## 浏览器连接占满，列表读取超时
案例页只需按需刷新。离开实时监测视图时暂停 SSE 订阅并释放 EventSource，切回时尊重原暂停状态。核对重新加载和搜索能否完成。
workbench/monitor/frontend/src/use-events.ts
af8073b
Monitor.tsx 按视图传入暂停标记，案例列表刷新和搜索复测通过。
适用于共享同源连接的只读页面，不用于判断后端执行是否超时。

## 高频普通调用挤掉后续超时事件
调用上下文和故障计数分开。普通请求只更新最近一次调用的上下文，发生故障时再一起保存。超出故障上限时展示缺口。
workbench/logger/llm_log.py
af8073b
tests/test_error_cases.py 的日志轮转用例覆盖连续请求后的超时。
适用于按请求汇总的有限事件缓冲区。

## 损坏的历史批次导致列表整体读取失败
在单条来源边界校验任务、证明和回执字段类型。隔离损坏项并显示缺失提示，保持有效记录可读。整库读取出错要单独报告。
workbench/capture/cases.py
af8073b
tests/test_error_cases.py 的混合来源用例覆盖坏记录与正常记录并存。
适用于可部分展示的列表，写入和审核仍须严格验证。

## 非致命警告和检索降级漏记
统一实时采集和历史回读的故障判据。显式保留 Codex 警告和检索降级，避免只按请求最终状态判定。正常空结果单独处理。
workbench/logger/llm_log.py
af8073b
tests/test_error_cases.py 的中途故障回归包含警告与普通无匹配对照。
适用于工作台错误记录，警告不等于任务失败。

## 只读页面残留分析操作提示
移除交互表单时同步核查历史状态、过期事件和空态文案。按事件类型展示中性说明，避免原始历史消息再次提示用户处理。
workbench/monitor/frontend/src/ErrorCases.tsx
01bd252
workbench/monitor/frontend/src/error-cases.test.ts 验证历史来源变更提示与只读交互。
适用于只读记录展示，保留原始审核状态和数据。
