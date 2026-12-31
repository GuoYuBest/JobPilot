# 开发 LLM 日志

`pilot.audit.disabled` 表示工作台关闭，初审或续审尚未认领。保留原签收和受阻记录，仅在实际认领时创建新调用。

[log_pilot_stage](llm_log.py) 记录直连阶段。开工、送验受阻用 `pilot.launch.*.blocked`，预检用 `pilot.preflight.initial`、`pilot.preflight.retry`，正式独测用 `pilot.tester`。仅记固定原因，不写路径或输出。LangChain 回调不能确认认领。见[监测回归](../monitor/frontend/src/pilot-repair-progress.test.ts)。

监测台 `verify_frontend` 复用[标准工具分类](tool_names.py)，按一次请求记录测试、类型和构建三个子类。子类代表请求范围，是否全部执行由宿主核实三步回执。LangChain 回调不能判定沙箱实际结果。日志不写命令、测试内容和产物摘要。

`knowledge.unavailable` 表示[开发知识](../knowledge/README.md)向量检索降级，`knowledge.failed` 表示引用或回执不可用，不记录检索正文或命中内容。

[桌面故障](llm_log.py)复用开发日志的同步文件处理器和写入失败检查，只接收固定类别，使用占位符，不产生可分派请求。模型回调无法观察桌面宿主工具失败，主 Codex 按[错误案例规则](../capture/README.md#错误案例)补报。保留期限与原日志一致。

[请求跟踪](llm_log.py)按请求暂存最多 128 条故障信号及各自的调用定位信息，普通调用不占用故障额度，超限标记缺口。[日常采集](../capture/README.md#错误案例)收尾时读取，沿用标准 logging、现有 LangChain 生命周期回调及监测标签校验，不收集消息正文、异常、栈或命令。只有请求上下文能关联工具、流程及模型外的错误。独立评测沿用同一失败判据，存储和取用隔离。

G 工具精简后，`material.reread`（源码）和 `material.diff_reread`（差异）按同一角色调用中每次确认的同参同文重查计数，含实际策略评测。复用 [会话驱动](../models/swe_driver.py) 的 CLI 回显检查和 LangChain 近似计量。先签收缩短版，再新发起查询并签收完整原文，且原件与重查结果逐字相同时才记录。源码和差异的精简签收与后续重查共用同一角色调用的 `agent_call_id` 和首次签收的 `item_id`（会话内 `item_N`），不写 CLI 原始编号。仅在内存比较摘要，不记录查询、原文、指纹。重查的 `after_tokens` 是完整回执估值，不能推断重查原因或直接计作可节省量。模型回调无法核对 CLI 是否收到相同内容。

[可选采集](../capture/README.md)只读当前请求内的角色与调用编号。日志只新增固定的采集失败告警，不含样本、路径或异常正文。

本目录只记录开发过程中 LLM 和 Agent 的活动。使用单独的 Python 日志器、请求编号和文件，关闭向根日志器传播。开发入口不会初始化业务日志，也不向 `jobpilot.log` 写入事件。

[检索计量](retrieval_metrics.py)复用请求上下文与事件白名单。仅在启用辅助的普通请求和实际策略评测中记录 `retrieval.skip_*` 固定原因，不记录路径、正文和查询参数。每次进入点名候选判断、全库预检、单个搜索工具筛选时，未调用按首个适用原因记一次。跨角色复用也计判断次数。模型失败、空选和已调用但未采用另计。LangChain 模型回调不能观察调用前跳过。

[命令标签](command_labels.py)只识别命令位置的固定操作。日志继续限制为前三个不同操作，SWE 计量用 `command_actions` 在相同的输入长度和安全边界内核对全部可识别操作，避免遗漏复合命令中的后续类别。仅 SWE 显式请求 `read_kinds` 时，复用同一词法分析识别 `Get-Content`、`cat` 的首个直接文件参数，按固定文件名或后缀返回类别。动态表达式、通配符和无法判断的文件只计普通读取。识别固定位置的 uv 离线选项、Python 解释器开关、pytest 和 unittest 模块、暂存区差异检查及 Ruff 格式检查。日志不增加字段，不保留文件名、路径和参数。LangChain 回调无法提供 CLI 命令内部的动作分类。

仅 `agent.plan.failed` 可附带 `plan_issue`。复用 Pydantic 的首条校验错误和事件标签校验，`plan_issue.py` 仅放行固定阶段、已知字段路径和错误类别。数组下标从 0 开始，额外字段统一为“未知字段”。LangChain 回调只能观察模型调用，无法定位随后发生的业务校验失败。禁止记录输入、错误正文或自定义上下文。

需求分析和文档定稿的顶层 `locations[N]` 可附四种定位错误类别，分别对应行号范围、相对路径、代码符号和单行接口。写入与读取共用同一白名单。旧记录中的 `value_error` 保留原义，不能还原具体原因。

## 查看一次调用

在同一 `request_id` 内用 `agent_call_id` 区分同角色的多次调用。宿主每次生成 32 位小写十六进制编号，沿用 LangChain 监听器记录链与模型。链的 `run_id` 不覆盖外层回执校验，故[日志入口](llm_log.py)用 `ContextVar` 将同一请求、角色的调用事件关联到回执，忽略外部编号。分类、角色创建和流程进度不带此字段。旧事件缺号时保留原状。见[隔离测试](../../tests/test_llm_logger.py)。

[工具分类](tool_names.py)允许一个固定名称对应多个已知子类。`inspect_code` 同时计入文本检索和文件读取，全程按编号只计一次。`verify_python` 按请求的四种检查标记工具子类，计为一次验证请求，子类不代表每项都已执行或通过。复用 [SWE 计量器](swe_tools.py)处理组合，LangChain 生命周期回调无法观察 CLI 内部的工具编号。参数与正文不进入日志，见[计量测试](../../tests/test_swe_usage.py)。

本机代码定位的结果事件记录选中、空选或失败和耗时，不记录候选、输入或模型答复。只读沙箱以 `retrieval.batch` 记录批次及耗时，核对命中用 `retrieval.reused`。这两项不计入工具次数，不记录路径、指纹或文本。

宿主按角色计划执行的首批变动读取另标记 `retrieval.planned`，只附角色。统计模型发起的工具调用和宿主自动读取时分别列出，勿重复累计 `retrieval.batch`。实时和历史回归见[监测测试](../../tests/test_monitor_api.py)。

### Gemma 代码辅助

[计量上下文](retrieval_metrics.py)在普通工作台启用 `gemma_code` 的 Codex 调度中记录 `retrieval.enabled`。用 `retrieval.keywords`、`retrieval.locate`、`retrieval.filter` 区分代码检索词扩展、候选选择和长搜索筛选。每次尝试记录结果、耗时和可得的 `gemma_tokens` 输入输出合计，含失败的已报用量。普通工作台的辅助调用次数不计静态定位、文档提词、评测及主角色调用。无启用记录的旧数据不用于计算参与率。

[SWE 作答](../evaluation/swe_trial.py)另用 `measure_trial_attempts` 记录本轮尝试，不发普通工作台的 `retrieval.enabled`。模型计量仍复用原有 LangChain 集成上报用量、阶段事件和计时。回调不能区分公开评测与日常请求，也无法确认角色收到的工具内容，故[按轮次归档](../evaluation/trial_metrics.py)核对原请求起止事件、阶段次数及角色调用编号，复用[已有日志配对](../monitor/backend/gemma_api.py)汇总签收与补读。明细缺失、事件不一致或跨段续答时不推算。既有结果事件仍按全量展示，普通请求参与率与阶段调用次数不包含 SWE。无已确认送达的精简结果时没有可量化的节省。见[归档与接口用例](../../tests/test_swe_api.py)。

[角色宿主](../models/swe_driver.py)只在 CLI 成功原样回显后记录 `retrieval.delivered` 的 `before_tokens` 和 `after_tokens`。同一会话后来用同工具同参数首次成功重查完整结果才记 `retrieval.reread` 的 `after_tokens`。并发、缺失回显、截断和错误均不计。不覆盖其他参数或按行补读，也不能判断模型是否已理解。估算沿用 LangChain `count_tokens_approximately` 和工具输出口径，不并入真实模型用量。模型回调看不到宿主筛选前的回执及 CLI 签收，故复用宿主验证和本机模型现有用量回调。见 [Gemma 评测](../monitor/backend/README.md#gemma-评测)。

工作台[标准工具词表](tool_names.py)仅按 `jobpilot` 命名空间与明确的动态工具名归类。监测日志记录固定工具名，SWE 复用检索、阅读和验证子类，命令动作留空。协议完成时核对 动态工具成功标志及标准工具单个文本块的 JSON 状态。空匹配是正常返回，业务失败保留为失败事件，仅输出固定原因。命名空间、参数、错误详情和原文均不写入日志。复用 CLI 的 `CodexEvents`、SWE 的 `ToolReading` 和 LangChain `count_tokens_approximately`。LangChain 的工具回调不能直接观察 CLI 内部动态工具结果。见[事件校验](../../tests/test_codex_events.py)与[计量测试](../../tests/test_swe_usage.py)。

打开[本地 Agent 监测台](../monitor/README.md)可以按请求查看角色创建、复用和工具结果。写入端和监测端共用 `get_llm_log_directory`、文件名、请求编号和事件标签约束。只有写入端会创建目录并轮转文件。

通过[开发入口](../workflow/README.md)发起请求后，终端在标准错误中实时显示进度，标准输出仍只有一份结果 JSON。首次运行后，可在 PowerShell 查看最近 30 条事件并持续跟踪。

```powershell
$log = Join-Path $HOME '.jobpilot\development\llm.jsonl'
Get-Content -LiteralPath $log -Encoding UTF8 -Tail 30 -Wait
```

用同一个 `request_id` 串起一次请求。`request.started` 的 `entry` 标记对话转交 `chat` 或直接调用 `manual`，`authorized` 只表示本轮宿主授权。`request_summary` 是分类前生成的脱敏需求摘要，例如「展示脱敏后的需求摘要，不留存原文」。旧日志可能没有来源、摘要或工具名。以下示例查看最近一条事件对应的请求，适用于默认路径。

```powershell
$log = Join-Path $HOME '.jobpilot\development\llm.jsonl'
$last = Get-Content -LiteralPath $log -Encoding UTF8 -Tail 1 | ConvertFrom-Json
Get-Content -LiteralPath $log -Encoding UTF8 | ConvertFrom-Json |
    Where-Object request_id -EQ $last.request_id |
    Format-Table timestamp, event, role, tool_name, tool_action, item_id, exit_code, failure_reason, receipt_issue
```

| 观察点 | 事件与判断 |
| --- | --- |
| 意图匹配 | `intent.matched` 的 `intent` 和 `role` 给出意图和通过校验的候选角色。即使匹配成功，也可能在授权校验或前一角色处理时中断 |
| Agent 生命周期 | 只根据 `agent.started` 的 `role` 确认实际调用。`agent.created` 和 `agent.reused` 只表示实例已准备好。多角色请求会先准备所有实例，再逐一调用 |
| 总控流程 | `pilot.plan.*`、`pilot.manager.*`、`pilot.review.*` 和 `pilot.codex.*` 使用同一个规划 UUID 和固定文案。项目经理由同号校验后的回执提供状态。桌面接手和结束事件由真实执行的宿主独立写入，不登记为模型调用。见[请求追踪与交付](../workflow/README.md#请求追踪与交付) |
| 独测进度与异常 | `pilot.tester.check.{passed,failed,unverified}` 表示已保存单项结果。`pilot.tester.*.unconfirmed` 中的 `check`、`storage`、`communication`、`execution`、`report`、`receipt` 分别表示检查会话、存储、通信、执行或退出、回执格式、签收异常。沿用阶段日志与监测台共用的固定文案，不记异常原文。按原编号[回查和恢复](../workflow/README.md#独测进程退出或回执丢失)，显式恢复另记 `pilot.tester.recovery_claimed`。|
| 模型 | `codex.requested` 和 `gemma.requested` 可带 `model` 与 `model_source`，前者还记录请求的 `sandbox`。`turn.completed` 记录已上报的 Token 用量。`model.completed` 和 `chain.completed` 分别给出模型与包含该模型的链耗时，两者有重叠 |
| 工具 | `tool` 给出类型，`tool_name` 是可识别的工具名，`tool_action` 是可识别的命令操作。按请求、角色和可用的 `item_id` 对照 `tool.started`、`tool.completed`、`tool.failed`、`tool.unconfirmed`。部分工具只上报结束事件，结果未确认时不能推断成功 |
| 工具失败原因 | `tool.failed` 记录 `failure_reason`。例如 `tool_name=uv`、`tool_action=uv run python -m pytest`、`failure_reason=权限不足`。按 [rg 退出码约定](https://github.com/BurntSushi/ripgrep/blob/master/crates/core/flags/doc/template.rg.1)，仅对明确的单条 `rg`、退出码 1、汇总输出确认为空且无错误信息的事件标记「检索无匹配」。沿用 CLI 事件解析和命令词表，LangChain 回调无法获知子命令退出原因。保留原始失败事件，证据不足时写入「原因未识别」，旧记录不补写 |
| Gemma 选材失败原因 | 仅 `material.read/diff/test/handoff` 且 `status=failed` 可携带选材专用的 `failure_reason`。写入和读取共用[固定词表](event_labels.py)。[宿主校验](../models/README.md#强制选材)提供原因，不读取模型或工具原文。选材失败不计作工具失败。旧事件不补写 |
| 执行监测 | 在监测台事件日志中筛选 `execution.silent` 可查看静默告警。等级为 WARNING，`elapsed_ms` 为本段静默时长，每段只记录一次。进程仍在观察中。`stream.failed` 表示执行通道故障，`turn.failed` 表示本轮执行失败 |
| 结果 | `execution.report` 是角色回执。`request.finished` 包含总耗时和[路由状态](../workflow/intent/README.md#结果与边界)。个别工具失败可能被后续操作解决，角色报告完成后仍需核对实际改动和测试 |
| 回执拒绝 | `execution.invalid` 或 `agent.review.invalid` 可带 `receipt_issue`，标明首个失败环节。固定类别区分回执格式或字段、原计划或缺陷归属、开发自检或返修依据、宿主验证凭据。日志只记录脱敏类别与调用栈，历史事件缺字段时沿用通用提示 |
| 原任务暂停与恢复 | `request.paused` 表示等待用户确认。`request.resumed` 使用原编号建立本次监测，不再重复 `request.started`。耗时按本次调用计算，日志不接收问题、答复或完整[任务快照](../workflow/README.md#原任务恢复) |
| 原任务人工决定 | `request.supplemented`、`request.confirmed` 和 `request.cancelled` 分别记录补充、确认和取消后续步骤。确认事件的 `authorized` 区分只读规划和明确授权执行。日志不含补充正文或令牌，持久化操作顺序以任务库为准 |
| 开发验证 | `agent.defects` 仅在校验缺陷证据字段及原开发编号后记录。`agent.defects.repeated` 表示本批至少一项与本请求历史中的开发项编号和问题描述完全相同，每批最多记一次。`agent.repair.completed` 表示本轮全部修复回执收齐，仍待复测。`agent.repair.limit` 表示三轮后仍有缺陷。角色生命周期无法提供这些业务结论，日志只写固定说明，不记录交接、缺陷正文或修复指令 |

[SWE 计量](swe_usage.py)按会话累计用量，原生多 Agent 共用 ResponseClock 以相邻有效用量通知切分时间，重复通知不重置时间。LangChain 运行回调没有这些进程内的响应边界。[工具计量](swe_tools.py)根据工具事件分类。口径见[响应计量](../evaluation/README.md#swe-响应计量)。

`pilot.native.manager.metrics`、`pilot.native.developer.metrics`、`pilot.native.tester.metrics` 各对应一个经过原宿主核对的原生角色。事件使用原 `request_id`，计入同一子轮次的最新累计输入、缓存输入、输出 Token，按工具条目编号计调用及已核实的失败次数，耗时取子轮次开始至结束。缓存输入已包含在输入量内。固定检查信箱的宿主执行与角色发出的 CLI 调用共享一次工具计数口径。无充分证据的字段留空，零计量可保留。`native_complete` 表示本次观察齐全。写入和监测 API 按相同的固定指标交叉校验。

`native_round` 由宿主按原认领绑定。首次调用为 0，旧指标无此字段时按首次记录解释。原生开发和自动返修仍限三轮。直连在三轮后每次获人工授权接回，独测沿用累计轮号。日志与[监测接口](../monitor/backend/monitor_events.py)接受 0 至 `2**53 - 1` 的整数，只将轮号用于计量。LangChain 回调无法核实宿主的接回与角色启动，故[前端](../monitor/frontend/src/trace.ts)按同号、已接受的接回和对应阶段归集，重复指标只计一次，冲突或缺测保留部分计量。见[接口回归](../../tests/test_monitor_api.py)与[连续人工返修回归](../monitor/frontend/src/pilot-repair-progress.test.ts)。

历史卡片同号汇总 Pilot 的轮次用量与原生指标，保留原请求耗时并独立显示已测原生耗时之和。缺失角色或指标时标为部分计量，悬停可看已记录、部分与未记录的原生阶段。

同一返修轮内，开发和独测还写入 `native_revision`。原候选为 0，每次补测递增。独测另有 `native_attempt`，初测为 0，技术续测为 1。序号由[原生宿主](../workflow/pilot_native_run.py)核实，不记录角色调用号和授权凭据。新版归属字段必须齐全，补测序号和轮号遵循相同的整数范围。通用日志入口和[事件接口](../monitor/backend/monitor_events.py)共用 `checked_pilot_native_metrics`，非法归属丢弃用量并标记缺测。见[日志与接口回归](../../tests/test_monitor_meter.py)。

## 开发流程统计

仅 `request.started` 接受 `build_id`。写入和读取时均只允许 16 位小写十六进制字符，来源见[开发入口](../workflow/README.md#请求追踪与交付)。[本地评测](../monitor/backend/README.md#质量评测接口)沿用现有链、角色、工具和轮次事件，旧请求缺少标识时保持未知。日志轮转不删除已汇总的本地统计。

[自动开发流程](../workflow/intent/README.md#自动开发流程)沿用当前请求和 `log_event`。仅 `request.workflow` 可附带[受限统计](workflow_progress.py)。写入与读取分别校验固定阶段、状态、说明、角色、优先级、编号和依赖。需求字段、任务标题和验收条件逐项复用 `summarize_request` 生成主题标签，无法识别时显示「未识别主题」。原文、完整文档、计划、审查意见和执行答复不写入日志。

LangChain 的 `with_listeners` 与 `Run.latency` 继续提供调用记录和耗时，无法确认业务层是否已经验收结构化回执。仅在这些判断点补充统计，复用同一文件的隔离、轮转和监测故障处理。锁定版 `PIIMiddleware` 针对邮箱等已知模式，不能保证拒绝任意命令或项目正文，因此仍使用固定词表。统计不写入终端，监测接口将其与可导出的事件分开返回。

[SWE 计量](swe_usage.py)按用量更新边界关联动态工具的开始、完成、宿主回执排队与消息阶段。只保存[计数](../evaluation/README.md)，不持久化关联标识。沿用 LangChain 回调和实测用量，UsageMetadataCallbackHandler 无法区分 CLI 内工具回执、等待与最终消息。

## 配置与边界

- [配置文件](../../backend/config/settings.json)中的 `development.logging` 独立控制目录、最低等级和归档数。默认写入 `~/.jobpilot/development/llm.jsonl`，等级为 INFO，按本地午夜轮转，最多保留 14 份归档。相对路径以配置文件所在目录为准。目录不可写时保留终端输出。同一文件按单进程轮转，多进程长期并行运行时应使用不同目录。
- [日志管理](llm_log.py)使用标准库 `logging`、`TimedRotatingFileHandler` 和 `ContextVar`。同一进程重复配置同一设置不会重复添加处理器。日志事件名和说明使用代码常量，动态值仅接收已知标签、角色枚举和计数。异常只保留类型与调用位置。
- 单独的请求编号无法反映日志是否写入。`is_current_request` 核对编号格式与请求上下文，排除占位符 `-`。`is_request_tracked` 利用文件处理器的 `emit` 和 `handleError` 确认本次 `request.started` 或 `request.resumed` 已写入，遇到写入失败、处理器更换或请求结束即失效。该检查不读回日志，不保证磁盘持久性或监测页面在线。执行入口依赖 INFO 及以上事件，最低等级应配置为 INFO 或 DEBUG。
- [LangChain 监听器](langchain_events.py)通过 `with_listeners` 读取运行树的 `latency`。LangChain 无法直接观察 CLI 进程内部的工具，因此[事件解析器](codex_events.py)从 [Codex JSONL 事件](https://learn.chatgpt.com/docs/non-interactive-mode)中提取必要字段，同时向[执行监测](../workflow/README.md#执行监测)提供事件计数和本轮终态。活动检测独立于日志等级。[读取通道](../models/event_stream.py)跳过损坏或超过 1 MiB 的行，保留最终回执校验。
- [事件标签](event_labels.py)与监测接口共用固定词表。LangChain 的意图摘要来自模型自由文本，分类前也不可用，因此请求开始时仅按本地词表组合动作和最多三个主题。按分句区分常见否定与正向要求。缺少主题且明确承接上文时，只取上一条用户消息中可识别的正向主题并标注「承接上文」，不沿用历史动作或授权。一般未知内容显示「未识别主题」。规则可能遗漏复合条件，不参与分派，不增加模型调用。
- CLI 的程序名可能只有 `pwsh`。[命令标签](command_labels.py)复用标准库 `shlex`、`PureWindowsPath` 解析不超过 4096 字符的命令，识别常见 shell 包装、简单赋值、管道和连续命令。只在程序和子命令位置匹配固定词表，按顺序最多保留 3 个不同操作，例如「git status、rg、Get-Content」。`tool_name` 是首个可识别程序。复杂脚本可能只保留外壳名或工具类型。不会执行脚本，标签无法证明条件分支实际运行或其中哪一步出错。其他工具仅采信明确且一致的已知名称。
- [失败分类](event_labels.py)在内存中先看明确的中断状态，再检查错误码和错误消息，命令类还检查标准错误和合并输出。每段最多查看末尾 4096 字符。按中英文特征归为权限、命令、路径、超时、依赖、语法、连接、测试、代码检查、补丁等类别。输出中出现相似文字可能导致误判。仅有退出码时不猜原因，分类也不影响执行、权限或重试规则。
- Git 空白检查复用 `command_actions` 和「代码检查未通过」类别。仅在识别到 `git diff --check` 和带文件、行号的标准英文空白诊断时归类，仍保留失败事件。文件、行号和原文均不写入日志。LangChain 的 `on_tool_error` 拿不到 CLI 内部 Git 诊断，沿用本地正则白名单。见[失败原因测试](../../tests/test_codex_events.py)。
- [型号标签](event_labels.py)仅接受受限的 GPT、Codex、o 系列及本机 Gemma 型号。`requested` 表示明确下发的型号，`configured` 只用于 Codex 本机配置预期。写入和监测读取均成对校验，遇到自定义别名、路径、自由文本和不匹配的来源则省略字段对。见[读写回归](../../tests/test_llm_logger.py)。
- 不记录用户原话、历史原文、提示词、模型答复、思维链、原始命令、参数值、工具输出、变更路径、凭据和原始异常。写入端丢弃未通过校验的动态字段。

使用 `run_development` 会自动初始化。直接调用 `get_router` 或 `get_agent` 的 Python 宿主可在启动时调用 `configure_llm_logging(get_development_settings().logging)`，在任务外层使用 `with request_context():`，退出时调用 `shutdown_llm_logging()`。日志函数从 `workbench.logger` 导入，配置入口从 `backend.config` 导入。
