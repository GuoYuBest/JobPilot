# 开发 LLM 日志

本目录只记录开发过程中 LLM 和 Agent 的活动。使用单独的 Python 日志器、请求编号和文件，关闭向根日志器传播。开发入口不会初始化业务日志，也不向 `jobpilot.log` 写入事件。

## 查看一次调用

打开[本地 Agent 监测台](../monitor/README.md)可以按请求查看角色创建、复用和工具结果。写入端和监测端共用 `get_llm_log_directory`、文件名、请求编号和事件标签约束。只有写入端会创建目录并轮转文件。

通过[开发入口](../development/README.md)发起请求后，终端在标准错误中实时显示进度，标准输出仍只有一份结果 JSON。首次运行后，可在 PowerShell 查看最近 30 条事件并持续跟踪。

```powershell
$log = Join-Path $HOME '.jobpilot\development\llm.jsonl'
Get-Content -LiteralPath $log -Encoding UTF8 -Tail 30 -Wait
```

用同一个 `request_id` 串起一次请求。`request.started` 的 `entry` 标记对话转交 `chat` 或直接调用 `manual`，`authorized` 只表示本轮宿主授权。旧日志可能没有来源。聊天原话与相关历史都不会写入日志。以下示例查看最近一条事件对应的请求，适用于默认路径。

```powershell
$log = Join-Path $HOME '.jobpilot\development\llm.jsonl'
$last = Get-Content -LiteralPath $log -Encoding UTF8 -Tail 1 | ConvertFrom-Json
Get-Content -LiteralPath $log -Encoding UTF8 | ConvertFrom-Json |
    Where-Object request_id -EQ $last.request_id |
    Format-Table timestamp, level, event, role, tool, item_id, exit_code, status, elapsed_ms
```

| 观察点 | 事件与判断 |
| --- | --- |
| 意图匹配 | `intent.matched` 给出已核验的意图和角色。`intent.unsupported`、`intent.clarify`、`intent.blocked` 均不会分派任务 |
| Agent 生命周期 | `agent.created` 表示实例已创建，`agent.reused` 表示同进程复用，`agent.started` 表示该角色开始处理。每次单独启动命令都会创建新进程 |
| 模型 | `codex.requested` 的 `sandbox` 为请求的权限。`turn.completed` 记录 CLI 提供的 Token 用量。`model.completed` 和 `chain.completed` 分别给出模型与包含该模型的链耗时，两者有重叠 |
| 工具 | 按请求、角色和可用的 `item_id` 对照 `tool.started`、`tool.completed`、`tool.failed`、`tool.unconfirmed`。部分工具只上报结束事件。可见命令退出码或文件变更数量，不推断具体命令目的 |
| 结果 | `execution.report` 是角色回执。`request.finished` 包含总耗时和[路由状态](../intent/README.md#结果与边界)。个别工具失败可能被后续操作解决，角色报告完成后仍需核对实际改动和测试 |

## 配置与边界

- [配置文件](../../backend/config/settings.json)中的 `development.logging` 独立控制目录、最低等级和归档数。默认写入 `~/.jobpilot/development/llm.jsonl`，等级为 INFO，按本地午夜轮转，最多保留 14 份归档。相对路径以配置文件所在目录为准。目录不可写时保留终端输出。同一文件按单进程轮转，多进程长期并行运行时应使用不同目录。
- [日志管理](llm_log.py)使用标准库 `logging`、`TimedRotatingFileHandler` 和 `ContextVar`。同一进程重复配置同一设置不会重复添加处理器。日志事件名和说明使用代码常量，动态值仅接收已知标签、角色枚举和计数。异常只保留类型与调用位置。
- [LangChain 监听器](langchain_events.py)通过 `with_listeners` 读取运行树的 `latency`。LangChain 无法直接观察 CLI 进程内部的工具，因此[事件解析器](codex_events.py)从 [Codex JSONL 事件](https://learn.chatgpt.com/docs/non-interactive-mode)中提取必要字段。[读取通道](../development/event_stream.py)边执行边读取，跳过损坏或超过 1 MiB 的行，保留原有超时与最终回执校验。
- 不记录需求、提示词、回复、思维链、命令、参数、工具输出、变更路径、凭据和原始异常。诊断日志只描述观测到的事件，无法仅凭日志确认文件内容或判定工具失败的具体原因。

使用 `run_development` 会自动初始化。直接调用 `get_router` 或 `get_agent` 的 Python 宿主可在启动时调用 `configure_llm_logging(get_development_settings().logging)`，在任务外层使用 `with request_context():`，退出时调用 `shutdown_llm_logging()`。日志函数从 `core.logger` 导入，配置入口从 `backend.config` 导入。
