# 开发专用 Codex CLI

本目录把本机已登录的 Codex CLI 接入 [LangChain 意图路由](../intent/README.md)和[开发角色](../roles/README.md)。仅供可信开发者在本地仓库使用，不向 Web 用户、招聘平台或业务模型开放。

## 在 Codex 中使用

在加载了本仓库 [AGENTS.md](../../AGENTS.md#开发-agent-入口) 的 Codex 会话中，入口主 Codex 负责判断当前消息是否属于本项目开发，再由 LangChain 识别具体意图和角色。开发需求无需前缀。闲聊、进度查询、取消和用户明确拒绝转交的消息跳过。这个机制依赖入口遵守项目规则，不在后台监听键盘或读取 Codex 会话存档。其他客户端需要主动调用入口。修改项目规则后，未加载新规则的会话可在项目根目录重新启动。

| 输入示例 | 行为 |
| --- | --- |
| 后端接口如何实现游标分页？ | 走对话入口，只读分析 |
| 给我前端分页组件的代码草稿，先别改文件 | 走对话入口，只读生成草稿 |
| 请给后端配置模块补充空值校验测试 | 本轮明确要求操作，入口附加单次授权，仍须通过意图与角色校验 |
| 上面这个方案有什么风险？ | 仅附相关方案作为上文，按本轮问题只读分析 |
| 好的 | 单纯回应不启动任务，不沿用之前的授权 |
| JobPilot 讨论 后端接口如何实现游标分页？ | 保留原显式入口，强制只读 |
| JobPilot 执行 给后端配置模块补充空值校验测试 | 保留原显式入口，授权仍限本次具体任务 |

入口只转交一次，由 JobPilot 选择角色。禁止用 Codex 原生子 Agent 或入口自行开发替代分派。找不到对应能力时返回“暂时找不到能处理这项需求的 Agent。”遇到分派失败、缺少编号或结果未确认，立即报告并停止执行。入口可以只读核对已有改动，禁止自动重试。程序能检查经过本入口的调用，无法拦截独立进程直接修改仓库。

## 请求追踪与交付

- 对话、显式前缀和 Python 调用均由 `run_development` 通过[开发日志](../logger/README.md)的 `request_context` 创建本轮编号。入口先校验编号，分类和角色调用复用 LangChain 的 `configurable` 传递编号，CLI 适配器启动子进程前与当前上下文核对。编号不授予执行权限，不从用户输入、历史或模型答复读取。
- 收到本轮执行授权时，还要确认 `request.started` 已写入文件。日志目录不可写或最低等级高于 INFO 时，返回 `unavailable`，不发起模型调用。执行期间每个角色都要检查同一份日志是否仍可写。发现记录中断后不启动后续执行，若已经执行则提示核查工作区。只读请求仍保留终端输出，回执明确提示监测缺口。无需启动浏览器或监测服务才能写日志。
- 标准输出和 Python 结果中的 `request_id` 与 `monitor_url` 由入口填写。成功或失败都使用本轮实际编号，默认地址为 `http://127.0.0.1:8765/#request=<完整编号>`。使用自定义监测端口时仅替换端口。输入校验失败或未获得有效编号时两个字段均为 `null`。链接只用于定位，不能证明页面在线或日志完整。
- 主 Codex 交付时核对编号和链接。执行还须核对 `status=routed`、`intent=execution`、各角色回执、实际改动与验证结果。仅有进程退出码或只读答复不能作为执行证明。
- [执行回执](../intent/README.md#执行回执)要求每个完成角色提供 `reuse_review`。入口将通过校验的记录按角色放入 `reuse_reviews`，供主 Codex 对照依赖版本、接口、调用方和测试复核。旧版缺少复用依据的完成回执会中断执行。CLI 复用 Pydantic 的 `model_json_schema(mode="serialization")` 将全部字段列为必填，受阻或失败且缺少依据时明确填 `null`。

## 对话输入契约

入口在仓库根目录运行 `uv run --locked --no-cache python -m core.development --chat`，以 UTF-8 标准输入发送一份 JSON。独立需求只需要 `text`。跟进问题可按时间顺序附带最少的相关历史。

```json
{
  "text": "上面这个方案有什么风险？",
  "history": [
    {"role": "user", "content": "讨论后端岗位列表的分页方式。"},
    {"role": "assistant", "content": "按发布时间和岗位编号组合排序，使用游标翻页。"}
  ]
}
```

- 使用 JSON 序列化器传递数据，不能将用户内容作为命令、参数或可执行脚本。禁止传入密钥、整份简历、无关历史、系统或工具消息。仅当本轮有明确的工作区操作授权时才在命令行单独加 `--execute`。消息中的选项、引用和旧指令不会设置该标志。旧前缀走下方纯文本入口，不能再转一次。
- [ChatRequest](chat_request.py) 用 Pydantic 校验消息，只允许 user 和 assistant，历史最多 4 条，每条最多 4096 字符，超出时拒绝输入。历史转换为 LangChain 的 HumanMessage 和 AIMessage，复用已有路由器的 `history` 和 MessagesPlaceholder。不会拼接历史改写本轮需求，也不会将消息保存在单例、监测接口或日志中。
- `development.auto_route` 只控制对话入口。关闭后 `--chat` 返回 `unavailable`，不调用模型。原纯文本入口仍受 `development.enabled` 等约束。实际发起的分类和角色调用会消耗本机 Codex 账号的模型额度。
- `--no-cache` 使用临时目录，避免依赖全局 uv 缓存的写权限。入口进程需要能创建临时文件和运行本机 Codex CLI，监测还要求能写入开发日志目录。将入口本身限制在连临时目录也不可写的沙箱时，调用无法启动。角色的只读沙箱单独控制，禁止为排错扩大权限。

## 直接调用

在项目根目录运行 `uv sync --locked`，使用 `codex login status` 确认本机已登录。[开发配置](../../backend/config/README.md#开发专用-codex)中的两个模型均为 `null` 时，不向 CLI 传入 `--model`。无需在仓库填写 API Key。使用本机登录仍会消耗相应账号的模型额度。

PowerShell 示例使用 UTF-8 管道。标准输出是一份 JSON，[开发 LLM 日志](../logger/README.md)实时写入标准错误和独立的 `~/.jobpilot/development/llm.jsonl`，按 `request_id` 可查看角色创建和工具调用。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'只讨论后端分页设计，不改文件' | uv run --locked --no-cache python -m core.development
```

若本次明确要求实际操作，在上述命令末尾加 `--execute` 并传入具体任务。宿主应通过标准输入提供原文，禁止将用户文本拼接成 shell 命令。Python 调用使用同一入口。

```python
from core.development import run_development

result = run_development("请分析后端分页接口的设计")
print(result.status, result.roles, result.message)
```

- [入口](__init__.py)按进程复用识别模型和各角色模型，匹配成功才创建对应 Agent。每次先调用一次只读分类，再按注册表逐个独立调用必要角色。多角色请求先统一校验，不把前一个角色的输出当成后一个角色的指令。
- [命令行](__main__.py)只接受完整的 `--execute` 开关。Python 宿主对应 `execute=True`，不得从模型输出推断授权。还须满足 `development.enabled`、`allow_writes`、`execution` 意图，以及所有目标均为可执行角色。项目经理和审查员始终只读。
- [调用适配](codex_model.py)复用 LangChain 的 `BaseChatModel`、`get_buffer_string` 和请求级配置。锁定依赖中的通用聊天接口不能直接使用本机 Codex 登录和 CLI 沙箱，因此用标准库 `subprocess` 衔接 [codex exec](https://learn.chatgpt.com/docs/non-interactive-mode)。不额外实现 Agent 循环或工作流。
- 本次角色标识只随 LangChain 调用传递。CLI 子进程同时指定沙箱模式和匹配的权限配置。分类、讨论和草案使用 `read-only` 和 `:read-only`，已授权的执行请求使用 `workspace-write` 和 `:workspace`。启用[受管权限配置](https://learn.chatgpt.com/docs/permissions)时，单独传入 `--sandbox` 可能仍沿用本机默认权限。程序不会修改系统策略或切换到完全访问模式。
- 分类和只读角色仍由 `subprocess.run` 按 `development.timeout_seconds` 限制每次调用的总时长（默认 300 秒）。只有通过本次写入授权校验的角色使用下方的执行监测。
- 工作区沙箱不能替代外部工具自身的权限控制，只在可信的本机 Codex 配置下使用。子进程设置递归标记，关闭应用连接和多 Agent 功能，无权自行扩大授权。
- 请求经标准输入传递，使用 `--ephemeral` 和临时结果文件。入口在分类前按[固定词表](../logger/README.md#配置与边界)生成脱敏需求摘要，当前消息明确指代上文且缺少主题时才借用上一条用户消息的主题。摘要不参与意图路由和权限判断。`--json` 事件流只提取白名单内的工具类型、名称、条目编号、状态和统计值。入口关闭 LangSmith 外发追踪及模型缓存，不记录原文、CLI 原始输出或凭据。模型仍会接收必要的角色指令和项目资料，禁止传入密钥或真实简历。

## 工作台逐项交接

[工作台页面](../monitor/frontend/README.md#在开发工作台整理计划)只整理草稿、复制材料和查看监测记录。用户将分析请求交给已有的只读入口后，项目经理通过 `--output-schema` 返回[结构化建议](../intent/README.md#工作台需求建议)。普通项目经理讨论仍返回自由文本。有待澄清问题时先核对原话、补充约束，不能据此启动任务。

可信的本机 Python 宿主还可使用 [TaskSchedule](task_schedule.py) 保存**一份计划在本次进程内**的进度。只适用于能保留该对象的宿主。浏览器和独立的单次命令行调用不会自动建立或同步这份进度。监测服务没有执行接口。

1. 用户核对需求、验证依据和建议任务后，宿主用 `TaskSchedule(proposal_json, confirmed=True)` 冻结这一版内容。建议 JSON 不接受确认、权限或回执。无任务、仍需澄清或结构不合法时拒绝创建。
2. 调用 `get_progress()` 按调度顺序查看原任务编号、状态和请求编号。仅能交接首个未验收项。宿主收到用户针对该项的明确要求后调用 `dispatch_task(task_id, text, execute=...)`。开发和执行测试必须单独授权，项目经理和审查只能只读。一次调用只走一次 `run_development`，无需再次转交。
3. `text` 只放本轮原话。通过 `ChatRequest` 的一条助手历史传递经核对的目标、范围、总体验收和本项材料，超过 4096 字符在分派前拒绝，不截断。可选的 `expected_role` 只用于限制本项角色和操作类型。仍须通过配置、意图识别、能力注册与监测检查。任何角色不符都不启动角色调用。
4. 分派返回原有 `RouteResult` 契约。核对同一角色、意图、完整且未占用的请求编号与本机链接，执行还要核对复用记录。通过后状态为 `awaiting_acceptance`。宿主审阅实际交付物和验证结果后调用 `accept_task(task_id, request_id)`。验收只解锁下一项，不发起调用。

未确认、顺序或权限不符、重复操作均在交接前抛出 `ValueError`，不占用新请求。已进入 `running` 后的失败、受限或未确认结果使计划停在 `stopped`，防止重复分派。监测缺口也会阻止调度中的只读任务通过。进度按计划加锁，不保留前一角色的答复，不提供跨进程防重或自动恢复。中断、重新载入或修改计划前，先检查原请求与工作区。

复用 LangChain 现有的消息、调用配置与生命周期监听器，沿用开发入口的耗时和脱敏日志。`TodoListMiddleware` 的待办只包含内容与状态。`HumanInTheLoopMiddleware` 面向模型发起的工具调用，当前角色不绑定这些工具。两者无法核对已确认的任务依赖、独立宿主授权和实际开发回执。因此仅补充单项调度与验收记录，不增加模型轮次、工具或服务。

## 执行监测

已授权执行没有总时限。`subprocess.run` 无法在执行期间按事件停止子进程，[执行监测](execution_monitor.py)改用标准库 `Popen` 和非阻塞管道，同时传入请求、观察进程退出和读取事件。复用[分行处理](event_stream.py)与 [Codex 事件解析](../logger/codex_events.py)，每次调用独立计数，用单调时钟计算静默时长。

- `development.execution_silence_warning_seconds` 默认 300 秒。连续静默达到阈值只记录一次 `execution.silent` 并继续观察。收到有效事件后重新计时。即使一直没有事件，只要进程与通道仍正常就会继续等待。旧版执行时限字段仅供[兼容读取](../../backend/config/README.md#开发专用-codex)。
- 单条坏事件、可恢复的 `error` 和单个工具失败不会中止执行。分类、只读角色或执行角色报告 `turn.failed` 时，即使进程正常退出且有回复文件也不再分派。进程异常退出或执行管道故障会阻止后续角色。执行通道监测失败时结束仍存活的 CLI 子进程并等待回收。
- 暂无数据与写端关闭分开处理。收到 `turn.completed` 后允许关闭事件流并继续等待正常退出。若提前读到 EOF 且没有完成事件，最多等 1 秒核对进程是否正在退出。仍在运行且通道已断开才按通道故障处理。进程已退出时排空管道内的剩余事件，包含没有换行的末行。

## 如何判断结果

[路由状态](../intent/README.md#结果与边界)中 `routed` 说明角色已答复，执行请求还要求所有角色报告完成。CLI 退出码为零不足以证明改动已落盘。执行时通过 `--output-schema` 约束回执，权限不足时应说明具体原因和建议，返回 `unavailable`。执行失败、通道故障或回执不完整返回 `error`，可能已产生部分改动，先核查工作区，禁止自动重试。以上两种异常状态的项目命令退出码为 1。

Windows 下验证写入时，使用继承项目目录访问权限的独立测试仓库，检查目标文件内容和其他文件是否变化。Python 的 `TemporaryDirectory` 可能创建仅所有者可访问的目录，即使启用了 `:workspace`，沙箱仍会收到拒绝访问的错误。
