# 本地监控 API

服务在[监测入口](../README.md)启动，仅供本机同源浏览器读取[开发日志](../../logger/README.md)和[前端构建产物](../frontend/README.md)。不会调用 Agent、模型、工具或业务日志模块，也不会新建、修改、清理日志。

## 入口与边界

- `monitor_api.py` 的 `create_app()` 默认使用 `development.logging.directory`，留空时读取 `~/.jobpilot/development`。静态目录默认为 `../frontend/dist`。仅宿主可在构造时替换目录，两个 API 都不接受查询参数。
- 入口只监听 IPv4 回环地址，接受 `localhost` 或 `127.0.0.1` 的 Host。拒绝跨源浏览器请求。只开放页面、构建资源和下列接口。访问日志只记固定路由类别、状态码和响应头耗时。本机其他进程也能读取接口，请勿反向代理或共享端口。
- `monitor_events.py` 通过 Pydantic 严格校验时间戳、级别、请求编号、角色、工具类型及指标。复用角色枚举、开发日志的条目编号规则和[标签校验](../../logger/llm_log.py)。`message` 由事件对应的固定中文说明、已验证的摘要或操作标签、失败原因重建。文件中的原始文案、命令、路径、参数、堆栈及额外字段不会返回。

## 事件接口

- `GET /api/events` 返回 JSON 快照。事件按日志写入顺序从旧到新排列。
- `GET /api/stream` 使用 [FastAPI 的 SSE 支持](https://fastapi.tiangolo.com/tutorial/server-sent-events/)发送事件、维持心跳并在断开时取消任务。每次连接和重连先发 `snapshot`，随后每秒检查增量。遇到 `snapshot` 替换整个窗口，遇到 `append` 追加并保留最近 4000 条。轮转、截断、归档变化、遗漏多个版本或需要校正丢弃行数时重新发送快照。

两种消息的数据结构一致。

| 字段 | 含义 |
| --- | --- |
| `events` | 通过校验的事件数组，缺失的可选字段不发送 |
| `workflows` | 可选。按完整请求编号返回本批最新的[开发流程](#开发流程)。没有进度事件时省略 |
| `skipped` | 快照中为窗口内丢弃的完整行数，增量中为本批丢弃行数 |
| `truncated` | 已达到行数或读取字节上限，可能缺少较早事件 |
| `source` | `ready` 有可用事件，`empty` 没有可用事件，`unavailable` 读取失败或遇到链接 |

快照和增量共用同一份可选字段契约。缺少摘要或工具名的旧事件照常返回，不从旧文案推断。仅在读取 `request.started` 时额外兼容过渡版摘要，接受原固定词表中的 1 至 3 个不重复主题，多项用 ` · ` 分隔，例如「角色管理 · 工具调用」。摘要或工具名含自由文本、放错事件或工具名与类型不匹配时，整行丢弃并计入 `skipped`。

| 事件 | 字段与含义 |
| --- | --- |
| `request.started` | `entry` 仅接受 `chat` 和 `manual`，与文件读取状态 `source` 分开。`request_summary` 是固定词表生成的脱敏摘要。原话、历史消息及分类模型的 `summary` 不进入接口 |
| `request.tracking.failed`、`request.failed` | 分别表示请求编号或日志核对失败、开发入口处理异常。只展示固定说明，日志文件不可写时需查看入口回执 |
| `intent.matched` | `intent` 给出识别结果，每个 `role` 代表一个候选角色 |
| `agent.started` | `role` 代表实际开始处理的角色。仅出现创建或复用事件的角色不计入调用 |
| `request.workflow` | [自动开发流程](../../intent/README.md#自动开发流程)已有进度变化。统计字段仅用于生成独立的 `workflows`，不进入导出的事件 |
| `agent.plan.failed`、`agent.review.invalid` | 分别表示需求、任务或审查回执校验失败，不展示答复原文 |
| `agent.plan.blocked`、`agent.review.blocked`、`agent.review.failed` | 分别表示需求受阻、缺少审查条件或审查发现阻断问题，按返回结果停止流程 |
| `execution.silent` | 授权执行仍在观察，`role` 标识角色，`elapsed_ms` 为本段静默时长。可在事件日志筛选 WARNING |
| `stream.failed` | 授权执行的输入或事件通道中断。与跳过单条坏事件的 `stream.warning` 分开显示 |
| `tool.started`、`tool.completed`、`tool.failed`、`tool.unconfirmed` | `tool` 是工具类型，`tool_name` 是可核实的程序名或工具名，例如 `git`、`read_file`。按事件区分开始、完成、失败、结果未确认，保留可用的 `item_id`、`exit_code` 和 `file_count` |
| 上述四类工具事件中的 `command_execution` | 可选的 `tool_action` 按[操作词表](../../logger/command_labels.py)校验。接受 1 至 3 个不重复的标签，用「、」分隔。首个程序须与 `tool_name` 一致。例如 `git` 对应「git status、rg」 |
| `tool.failed` | `failure_reason` 只接受[预设原因](../../logger/event_labels.py)。没有足够证据时为「原因未识别」。旧记录可能缺失该字段，接口不会根据退出码推断。错误原因和操作标签含自由文本或归属错误时，整行计入 `skipped` |

## 开发流程

[EventBatch](monitor_events.py) 对快照和增量使用同一契约。复用已有 `EventFeed`、FastAPI SSE 和请求编号，按日志顺序取每个请求的最后一份完整进度。每项包含 `request_id`、`stages`，以及可选的 `document`、`tasks`。每个阶段有 `stage`、`status` 和可选的固定说明 `summary`。任务按调度顺序排列，保留原 `id`、`dependsOn`、`role`、`priority`、`status` 和脱敏的 `title`、`acceptance`。具体字段见[前端契约](../frontend/src/README.md#流程数据契约)。

读取时复用[流程统计校验](../../logger/workflow_progress.py)，拒绝自由文本、额外字段、伪造编号、重复阶段和错误的依赖顺序。仅用外层事件的有效编号关联，坏行计入 `skipped`。文档和任务文本仅展示受限词表摘要，不能据此恢复原文或核验实际改动。没有可用进度时保留原事件接口。每项执行完成只表示已核对角色回执，交付须另由入口核验。

## 文件读取

`event_feed.py` 为所有连接共用一个带锁的事件窗口。只读普通单链接文件 `llm.jsonl` 及 `llm.jsonl.YYYY-MM-DD`。首次读取或重建窗口时最多从尾部读取 8 MiB、4000 个完整行。超过 64 KiB 的单行、格式损坏或未通过校验的完整行计入 `skipped`。末尾缺少换行符的记录待写完后再读取。

文件未变化时只检查元数据。追加时从上次完整行结束处继续读取，并核对前面最多 128 字节以识别常见的清空重写。该策略用于按行追加的日志，不保证发现保留文件元数据或保留相同末尾片段的任意原地改写。每轮读取后关闭文件，便于 Windows 下轮转。

[离线测试](../../../tests/test_monitor_api.py)使用临时日志和进程内 ASGI 客户端验证接口、增量、失效恢复与隔离规则。
