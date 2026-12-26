# 工作流编排

本机 CLI 对已授权的 Codex 开发执行默认按需检索[开发知识](../knowledge/README.md)，前后端开发与返修角色在调用前最多收到一条适用参考。遇到已识别的工具错误时，按现有遇错规则单独检索。按角色记录提供情况和回执，检索失败时沿用原流程。采集、错误记录和交付确认后的经验沉淀独立生效。

[可选采集](../capture/README.md)只在受监测的本机开发入口和已登记的原任务中生效。沿用角色调用编号与任务库的回执配对，最终监测和历史保存检查后记录入口状态。取消和交付确认以原操作写入成功为准。

普通 Codex 请求在启用 `gemma_code` 且勾选 A–F 至少一项时由[入口](entry.py)绑定[检索计量](../logger/README.md#gemma-代码辅助)。入口不为刷新评测页启动角色，评测副本和本机独立角色不计入代码辅助参与率。

[工作台目录](../README.md) · [调用方式](#直接调用) · [原任务恢复](#原任务恢复) · [意图与角色路由](intent/README.md)

[开发入口](entry.py)接收本轮请求和宿主授权，协调意图识别、角色顺序与验收。使用[任务库](task_store.py)保存进度，按[人工决定](task_decisions.py)核验恢复条件。模型调用由[模型适配器](../models/README.md)负责。

本机监测台从任务快照读取原意图摘要和角色回执。没有快照的只读请求由 [request_summaries.py](request_summaries.py) 复用任务库连接单独保留最近 4000 条非空路由摘要。沿用 LangChain 返回的结构化摘要，不再生成或改写，无需加载网页、切分或检索文档。写入异常只记固定告警，不影响执行状态。原文不进入事件日志或导出。

自建 [SWE 评测](../evaluation/README.md#自建-swe-代码评测)复用本机 CLI、角色调用和执行监测。仅在上下文内将工作目录绑定到宿主新建的临时副本。评测标记随任务保存，常规恢复、Web 确认及正式交付均不可使用该任务。仅当 Codex 已核实副本读取受限，且原任务仍在拆分前等待澄清时，才可对同一题、同组的 run 命令附加 `--resume-access 请求编号 版本`。按原记录核验、重建副本、补充只读信息，继续时仍须显式授权。不改变日常自动分派配置。

本目录通过[统一模型接口](../models/agent_runtime.py)将 Codex 接入[意图路由](intent/README.md)和[开发角色](../agents/README.md)，本机 Gemma 提供辅助。开发入口仅供可信开发者在本地仓库使用，不向 Web 用户、外部平台或业务模型开放。

本机[答题评测](../monitor/README.md#codex-评审)经确认可调用[只读裁判](../models/codex_judge.py)。复用模型适配器的配置解析、可执行文件检查、子进程环境及事件流。裁判无需开发角色、项目资料或续接会话，故在空临时目录独立运行，显式固定模型并忽略用户配置。设置只读沙箱，关闭 shell 工具、搜索、应用、MCP、钩子、多 Agent、记忆、插件、浏览器、电脑操作和图像生成。材料只走标准输入，输出受 JSON Schema 约束。出现工具事件、超时、失败或缺少完成回执均停止，不自动重发。

## 项目规则去重

开发入口固定使用[工作台资料范围](../agents/README.md#工作台资料隔离)。只加载当前资料并在发送前复核，未知专用规则阻断调用。首轮分段沿用 LangChain 系统消息元数据和阶段配置，按加载时边界计数，不从文本标题猜测来源。见[离线计量](../evaluation/README.md#自建-swe-代码评测)。

常规角色和 SWE 工作台角色都由 [LangChain 动态系统消息](../agents/README.md)提供根规则。[模型适配器](../models/codex_model.py)在完成输入预算计算后核对最终 XML 和根规则边界，以 CLI 工作目录为准，用 `load_project_context` 仅读回 `AGENTS.md`，按原资料范围重建后逐字比对。只有已核对的完整章节可以使用工作台角色版。第二次本地读取用于发现准备输入期间发生的变化，不检索其他文档，也不将复核内容再发给模型。

只有工作目录带 Git 根标记、没有 `AGENTS.override.md` 且重建的根规则与输入相符时，才对本次角色进程设置 `project_doc_max_bytes=0`，避免 CLI 自动追加同一份项目规则。无法核实时保留原来的 CLI 配置。初次加载失败或 SWE 分段无效仍停止。全局规则继续由 CLI 加载，不改用户配置、工具权限、消息预算和会话复用条件。直连评测不经过此分支，分类和摘要继续按原隔离策略执行。

Windows 角色共用的只读工具说明置于根规则前。写入、独立测试、修复和审查约束仍随各自阶段下发。公共前缀不含任务、权限授予或回执，跨角色不共享线程。不同的沙箱、结构化输出和 CLI 隐式输入可能影响实际缓存，首响命中只看各次调用的实测计数。

本机 codex-cli 0.178.0-alpha.5 在隔离目录、模拟 Responses 服务和虚构输入下为不同临时线程发送不同的 `prompt_cache_key`，各自等于本线程编号。`app-server generate-json-schema --experimental` 的线程及轮次启动参数未提供此字段，严格配置也不接受同名顶层选项。此现象不能证明服务端一定不会跨线程命中。不改写请求、不共用角色线程，也不把提示字符相同当作缓存证据。

工作台分类与摘要只收文本，不加载看图和独立休眠工具。SWE 工作台角色也不加载独立休眠工具，保留运行中命令的等待与回收。常规开发角色和 SWE 直连保留原生工具。以上调整只在[角色适配器](../models/codex_model.py)的子进程参数中生效，不改全局设置、默认指令或项目权限。见[入口测试](../../tests/test_development.py)。

CLI 和意图识别复用[紧凑契约](intent/output_schema.py)，以 Pydantic 的 `GenerateJsonSchema.field_title_should_be_set` 跳过自动字段标题，省略与 `$defs` 键重复的定义标题，保留根契约标识。预算、分段计量与 CLI 共用同一份紧凑 UTF-8 JSON。LangChain 的 `convert_to_openai_function` 会展开引用并转换为工具定义，无法原样保留此处的 `$defs` 和模型描述。各类契约均由[开发入口测试](../../tests/test_development.py)逐字段核对，保留真正的 `title` 字段、别名、必填项及校验规则。

工作台子进程通过 `--enable compress_skill_paths` 缩短技能清单的重复目录。保留技能、全局指令、原生工具和角色隔离，直连评测不变。[App Server 适配器](../models/swe_driver.py)仅转发这一项启用参数。LangChain 消息层无法调整 CLI 附加的清单。该选项在本机 codex-cli 0.178.0-alpha.5 仍为开发中功能，升级前需核对。可在空目录以虚构输入对照 `codex debug prompt-input` 的技能段长度，不保存原文。该命令不包含实际角色调用的所有动态内容，字符变化不能直接换算 Token。标准工具的首轮独立只读调用共同发出，等待结果后再判断缺口，工具先压紧 JSON 分隔空白，勾选 [G](../models/README.md#强制选材) 时再精简可选内容。见[参数边界](../../tests/test_swe_driver.py)。

复用 `dynamic_prompt` 生成的 `SystemMessage`、已有字符边界及 `get_buffer_string(format="xml")`。LangChain 的加载、检索与回调接口不能控制子进程附加的项目文档。见[命令和边界测试](../../tests/test_development.py)。本机 CLI 的实际注入行为可用隔离的临时用户目录和本地模拟服务对照验证，不能从宿主提示词长度推算实际 Token 降幅。

## 标准工具

工作流按角色和阶段核准工具权限。参数校验、沙箱执行、回执与失败规则由[工具模块](../tools/README.md#标准工具)维护。

监测台前端全量验证须由可信入口单独授权。仅在用户明确允许本次全量测试、类型检查和生产构建时，为新的 Codex 开发请求附加 `--execute --verify-frontend`，Python 调用使用 `execute=True, verify_frontend=True`。只授权指定用例或范围不明时省略 `--verify-frontend`。单独的 `--execute`、正文、模型计划或历史不能开启[该工具](../tools/README.md#监测台前端验证)。此开关与 Gemma、指定测试目标、评测及关闭标准工具或写入的配置不兼容。授权只在本次调用内生效，不写入快照或传给恢复请求。原生命令仍须遵守本轮授权。

### 固定组合与复用边界

同批独立查询可以合并。开发、测试和审查分别验证，跨角色复用须重新核验文件。见[组合规则](../tools/README.md#固定组合与复用边界)。

## SWE 响应计量

工作流只在隔离的评测任务内启用[响应计量与分叉实验](../evaluation/README.md#swe-响应计量)。

## 在 Codex 中使用

按[项目规则](../../AGENTS.md#开发-agent-入口)，在原 Codex 桌面项目聊天直接说需求。入口通过 `--chat` 一次转交，默认由项目经理答复。无须新开聊天或加前缀。已获得本轮明确执行授权时，保留现有分类、项目经理规划和分派校验。入口从本轮消息取必要材料，不在后台监听或读取聊天存档。

| 输入示例 | 行为 |
| --- | --- |
| 后端接口如何实现游标分页？ | 项目经理只读核实并建议下一步 |
| 给我前端分页组件的方案，先别改文件 | 项目经理只读梳理方案及分工 |
| 请给后端配置模块补充空值校验测试 | 本轮明确要求操作，入口附加单次授权，仍须通过意图与角色校验 |
| 上面这个方案有什么风险？ | 仅附相关方案作为上文，按本轮问题只读分析 |
| 好的 | 单纯回应不启动任务，不沿用之前的授权 |
| JobPilot 讨论 后端接口如何实现游标分页？ | 保留原显式入口，强制只读 |
| JobPilot 执行 给后端配置模块补充空值校验测试 | 保留原显式入口，授权仍限本次具体任务 |

默认只读对话直接交给项目经理。明确执行请求先由宿主识别范围、权限和可用角色。范围待澄清、权限不足、分类失败或找不到对应能力时，宿主可在项目经理规划前暂停或阻断。遇到分派失败、缺少编号或结果未确认时报告并停止，保留已知证据。

## 请求追踪与交付

入口通过 `development_build_id()` 标记[本地评测](../monitor/README.md#本地质量评测)所用的开发版本。进程首次使用时对开发入口、意图、角色、角色提示词和开发日志模块的 Python 文件计算 SHA-256 指纹，统一换行后取前 16 位十六进制字符。重启进程后重新计算。无法可靠读取时留空。该标识不包含模型、配置、任务输入或目标项目的代码版本，比较实验时仍要单独控制这些变量。

- 新请求由 `run_development` 通过[开发日志](../logger/README.md)的 `request_context` 创建编号。恢复时使用已核实的任务原编号。分类和角色调用复用 LangChain 的 `configurable` 传递编号，CLI 适配器启动子进程前与当前上下文核对。编号不授予执行权限，不从用户输入、历史或模型答复读取。
- 收到本轮执行授权时，还要确认 `request.started` 或恢复时的 `request.resumed` 已写入文件。日志目录不可写或最低等级高于 INFO 时，返回 `unavailable`，不发起模型调用。执行期间每个角色都要检查同一份日志是否仍可写。发现记录中断后不启动后续执行，若已经执行则提示核查工作区。只读请求仍保留终端输出，回执明确提示监测缺口。无需启动浏览器或监测服务才能写日志。
- 标准输出和 Python 结果中的 `request_id` 与 `monitor_url` 由入口填写。成功或失败都使用本轮实际编号，按[工作台端口规则](../../AGENTS.md#工作台服务与端口)固定使用 `http://127.0.0.1:8765/#request=<完整编号>`。输入校验失败或未获得有效编号时两个字段均为 `null`。链接只用于定位，不能证明页面在线或日志完整。
- 主 Codex 交付时核对编号和链接。执行还须核对 `status=routed`、`intent=execution`、各角色回执、实际改动与验证结果。仅有进程退出码或只读答复不能作为执行证明。
- [执行回执](intent/README.md#执行回执)要求每个完成角色提供 `reuse_review`。入口将通过校验的记录按角色放入 `reuse_reviews`，供主 Codex 对照依赖版本、接口、调用方和测试复核。缺少复用依据的完成回执会中断执行。CLI 复用 Pydantic 的 `model_json_schema(mode="serialization")` 将全部字段列为必填，受阻或失败且缺少依据时明确填 `null`。

### 入口确认交付

入口主 Codex 在本轮完成任务后，核对原任务全部开发与测试项、修复、审查证据、实际文件范围及本次本地提交。对工作台已完成且证据齐备的任务，使用[本机确认命令](../monitor/README.md#确认交付)记录确认。只读请求、单独测试和未通过工作台分派的改动没有这一步。人类不需要重复提交开发请求。

[delivery.py](delivery.py) 复用角色匹配、计划顺序、独立测试回执和缺陷归属校验。要求每个开发项自检通过，历次修复有根因和通过记录，最终独立测试全部通过，只读审查完成，原任务处于已完成的交付阶段。LangChain `Runnable.with_listeners` 和 `Run.latency` 无法证明工作区已交付，`HumanInTheLoopMiddleware` 用于工具审批，不能代替本地提交和原任务版本校验。沿用任务库的事务、版本条件写入和快照摘要，确认后拒绝再写同一任务。

[直接签收](confirm_delivery.py)按原编号读取监测事件，[核验器](delivery_monitor.py)严格配对当前任务的角色、调用编号、回执顺序和最后一轮成功结束事件。宿主在同一 SQLite 事务内检查任务完成态、写入适用的会话答复，并在结束监测确认后提交。评测库故障时仍可核验完整原始证据。监测记录轮转后，已有签收凭据仍可查。尚未签收且无法配对原证据时保留未核实。

## 对话输入契约

入口在仓库根目录运行 `uv run --locked --no-cache python -m workbench.workflow --chat`，以 UTF-8 标准输入发送一份 JSON。独立需求只需要 `text`。跟进问题可按时间顺序附带最少的相关历史。

```json
{
  "text": "上面这个方案有什么风险？",
  "history": [
    {"role": "user", "content": "讨论后端任务列表的分页方式。"},
    {"role": "assistant", "content": "按创建时间和任务编号组合排序，使用游标翻页。"}
  ]
}
```

- 使用 JSON 序列化器传递数据，不能将用户内容作为命令、参数或可执行脚本。禁止传入密钥、整份个人资料、无关历史、系统或工具消息。仅当本轮有明确的工作区操作授权时才在命令行单独加 `--execute`。消息中的选项、引用和旧指令不会设置该标志。旧前缀走下方纯文本入口，不能再转一次。
- [ChatRequest](chat_request.py) 用 Pydantic 校验消息，只允许 user 和 assistant，历史最多 4 条，每条最多 4096 字符，超出时拒绝输入。历史转换为 LangChain 的 HumanMessage 和 AIMessage，复用已有路由器的 `history` 和 MessagesPlaceholder。不会拼接历史改写本轮需求，也不会将消息保存在单例、监测接口或日志中。
- CLI 的 `--chat` 由宿主选择项目经理对接模式，用户 JSON 不含该选项。普通对话复用现有角色调用、Codex 只读权限、请求监测和可信会话上下文。已授权执行仍走现有意图与分派校验。只读默认对话不进入训练样本采集。Python 程序直接调用与显式纯文本入口继续按各自契约处理。
- `development.auto_route` 关闭后，`--chat` 返回 `unavailable`，不调用模型。原纯文本入口仍受 `development.enabled` 等约束。可信手动入口新建的任务可按[原任务恢复](#原任务恢复)核准继续。实际发起的分类和角色调用会消耗本机 Codex 账号的模型额度。
- `--no-cache` 使用临时目录，避免依赖全局 uv 缓存的写权限。入口进程需要能创建临时文件和运行本机 Codex CLI，监测还要求能写入开发日志目录。将入口本身限制在连临时目录也不可写的沙箱时，调用无法启动。角色的只读沙箱单独控制，禁止为排错扩大权限。

### 可信会话与续接

可信桌面宿主可为一次 `--chat` 子进程设置 `JOBPILOT_HOST_PLANNING_JSON`。
JSON 包含三项必填字段。`completed_items` 和 `evidence` 为以事项编号关联的对象，
`pending_items` 为字符串数组。凭据只提供已核对的来源定位和必要结果，禁止传入密钥或个人资料。
仅通过宿主环境传入，禁止从聊天正文、历史或模型输出复制。入口读取后从进程环境移除，
并用 [HostPlanningMaterial](chat_request.py) 严格校验。格式无效时停止，缺省时继续原路径。
同一份资料仅投影给项目经理普通对话、需求定稿和任务拆分。只有附有材料的调用才在角色系统指令中确认，
项目经理只使用紧邻本轮原话的宿主材料。原任务保存该输入供续接。
该资料不设置执行权限。

[开发配置](../../backend/config/README.md#开发专用-codex)的 `development.context.enabled` 开启后，`--chat` 从可信本机宿主提供的环境变量 `CODEX_THREAD_ID` 取得会话编号。标准输入 JSON 仍只接受 `text` 和 `history`，不得携带 `session_id`、请求编号或授权。纯文本入口不自动关联会话。开关关闭时忽略宿主环境中的编号，沿用原有请求行为。

Python 宿主直接构造 `ChatRequest(text="继续讨论游标", session_id=thread_id)` 并交给 `run_development`。处理外部 JSON 时使用 `ChatRequest.from_host(payload, session_id=thread_id)`，避免把外部字段当成可信元数据。编号格式见[上下文存储与追溯](../context/README.md#上下文存储与追溯)。宿主须确保编号稳定且每个会话独立，只在允许本机留存问答时提供。无法核实来源时移除该环境变量或传 `None`。缺少编号时仅使用本次附带的上文，不按正文、主题、进程或请求编号匹配，不读取聊天存档。无效编号会被拒绝。编号不会交给子进程或写入监测日志。

- [会话处理](../context/context_session.py)在入口校验通过后，把非空请求的显式上文和本轮原话整批写入当前工作区的开发任务库。每个新请求有独立的 `request_id`。已确认的 `routed` 答复只追加最终 `message`。模型内部消息、工具事件、规划和人工补充不另作会话历史，原任务仍按[原任务恢复](#原任务恢复)保存所需资料。
- 执行请求要等 `request.finished` 写入后，由[入口](entry.py)用 `is_request_tracked` 确认本轮监测仍有效，才调用 `save_chat_reply`。单条链结束时尚无法确认这一步。监测中断时保留输入和任务回执供核查，会话中不追加执行答复，后续请求不会自动续接这一轮。见 [C08](../../tests/acceptance.md#开发上下文离线验收)。
- 分类和角色只接收本轮输入入库前已有完整答复的各轮问答，按请求开始顺序排列。宿主附带的上文与历史末尾角色和正文完全重合的部分只传一次。最近的本轮原话保持独立。并发中未答复、暂停、失败或结果不明的请求不进入下一轮。恢复原任务时使用原会话和原输入的时间边界，再加入该任务的已确认澄清。历史不能设置 `execute`、角色或权限。
- 输入留存或回读失败时返回 `error`，停止模型调用。答复写入失败也返回 `error`，保留已取得的回复并提示核查原编号，不重试。若执行结束事件已写入但保存答复失败，入口记录 `request.failed` 并在同一编号下追加 `request.finished` 更正状态为 `error`。监测台按最后一条结束状态展示。数据库在本机明文留存，日志轮转不会清理这些记录。禁止传入凭据、完整个人资料或未获准留存的内容。

复用 langchain-core 1.9.5 的 `convert_to_messages` 将白名单中的角色、正文和原文编号转换为 `HumanMessage` 或 `AIMessage`，用 `messages_equal_ignoring_ids` 核对重合的显式上文。沿用路由器的 `MessagesPlaceholder`、角色消息序列与原生命周期回调。消息 ID 对应数据库的 `message_id`，不放入提示词正文。入口按请求和消息位置生成稳定的原文编号，重复写入由数据库唯一约束拒绝。

该版本的 `RunnableWithMessageHistory` 在单条链结束时追加输入和输出，无法判断整个开发请求的多角色结果及恢复边界。`InMemoryChatMessageHistory` 不能跨进程保留原文。使用已有 `ContextStore` 保存问答，不新增检查点依赖或模型调用。

## 本机 Gemma

[GP-001](../evaluation/README.md#gp-001-双模型评测) 和 [GP-002](../evaluation/README.md#gp-002-工作台评测) 通过 `gp_trial` 绑定一次完整题面、模型、临时副本和请求编号。只有该入口可以在新评测会话中让 Gemma 执行受限的后端开发和测试，沿用工作台的需求、拆分、执行、审查和交付门槛。普通手动入口、已保存的任务和其他 SWE 题不继承此授权。

普通请求的分类和五个工作台角色都使用 Codex。本机 Gemma 仍可参与[检索、选材与上下文压缩](../../backend/config/README.md#本地辅助任务)。旧版 `development.agent_provider="gemma"` 读取为 Codex。普通请求显式使用 `--agent gemma` 或 Python 的 `agent="gemma"` 时，在启动模型前返回 `unavailable`。已有任务继续按原编号和已核准的授权恢复。

离线回归运行 `uv run --locked pytest tests/test_agent_runtime.py tests/test_gp_agent.py tests/test_gemma_client.py tests/test_gemma_tools.py`。模型和沙箱使用模拟数据。

## 直接调用

在项目根目录运行 `uv sync --locked`，使用 `codex login status` 确认本机已登录。[开发配置](../../backend/config/README.md#开发专用-codex)中的两个模型均为 `null` 时，不向 CLI 传入 `--model`。无需在仓库填写 API Key。使用本机登录仍会消耗相应账号的模型额度。

PowerShell 示例使用 UTF-8 管道。标准输出是一份 JSON，[开发 LLM 日志](../logger/README.md)实时写入标准错误和独立的 `~/.jobpilot/development/llm.jsonl`，按 `request_id` 可查看角色创建和工具调用。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'只讨论后端分页设计，不改文件' | uv run --locked --no-cache python -m workbench.workflow
```

若本次明确要求实际操作，在上述命令末尾加 `--execute` 并传入具体任务。宿主应通过标准输入提供原文，禁止将用户文本拼接成 shell 命令。Python 调用使用同一入口。

已授权的 Codex CLI 开发默认开启知识检索，兼容 `--codex-rag`，可用 `--no-codex-rag` 关闭本次检索。Agent 仍由 `--agent` 或开发配置决定，执行权仍由 `--execute` 和本轮授权检查决定。Gemma、只读调用、独立测试、审查、评测及直接 Python 调用沿用各自的入口和检索规则。CLI 开关只作用于当前请求，正文不控制检索，恢复任务不继承该开关。

[命令行入口](__main__.py)复用 `argparse` 的完整选项校验和 `development_knowledge` 的单次上下文，现有 `development_cli` 仍仅由实际 CLI 宿主绑定。LangChain 的检索与角色回调不能核验命令行选择或授予可信采集身份。见[离线回归](../../tests/test_knowledge.py)。

```python
from workbench.workflow.entry import run_development

result = run_development("请分析后端分页接口的设计")
print(result.status, result.roles, result.message)
```

- [入口](entry.py)按进程复用识别模型和各角色模型，匹配成功才创建对应 Agent。每次先调用一次只读分类，再按注册表逐个独立调用必要角色。多角色请求先统一校验，不把前一个角色的输出当成后一个角色的指令。
- [命令行](__main__.py)只接受完整的 `--execute` 开关。Python 宿主对应 `execute=True`，不得从模型输出推断授权。还须满足 `development.enabled`、`allow_writes`、`execution` 意图，以及所有目标均为可执行角色。项目经理和审查员始终只读。
- [调用适配](../models/codex_model.py)复用 LangChain 的 `BaseChatModel`、`get_buffer_string` 和请求级配置。锁定依赖中的通用聊天接口不能直接使用本机 Codex 登录和 CLI 沙箱，因此用标准库 `subprocess` 衔接 [codex exec](https://learn.chatgpt.com/docs/non-interactive-mode)。适配器只执行单次调用，调度由路由器负责。
- 本次角色标识只随 LangChain 调用传递。CLI 子进程同时指定沙箱模式和匹配的权限配置。分类、讨论和草案使用 `read-only` 和 `:read-only`，已授权的执行请求使用 `workspace-write` 和 `:workspace`。启用[受管权限配置](https://learn.chatgpt.com/docs/permissions)时，单独传入 `--sandbox` 可能仍沿用本机默认权限。程序不会修改系统策略或切换到完全访问模式。
- 分类和只读角色仍由 `subprocess.run` 按 `development.timeout_seconds` 限制每次调用的总时长（默认 300 秒）。只有通过本次写入授权校验的角色使用下方的执行监测。
- 工作区沙箱不能替代外部工具自身的权限控制，只在可信的本机 Codex 配置下使用。子进程设置递归标记，关闭应用连接和多 Agent 功能，无权自行扩大授权。
- 请求经标准输入传递，使用 `--ephemeral` 和临时结果文件。入口在分类前按[固定词表](../logger/README.md#配置与边界)生成脱敏需求摘要，当前消息明确指代上文且缺少主题时才借用上一条用户消息的主题。摘要不参与意图路由和权限判断。`--json` 事件流只提取白名单内的工具类型、名称、条目编号、状态和统计值。入口关闭 LangSmith 外发追踪及模型缓存，不记录原文、CLI 原始输出或凭据。模型仍会接收必要的角色指令和项目资料，禁止传入密钥或真实个人资料。

## 对话自动开发

### 最小 Codex 线路

新建日常需求可用 `uv run --locked --no-cache python -m workbench.workflow --simple-chat --execute`。
标准输入仍是一份 UTF-8 JSON，包含 `text` 和可选的 `history`。入口只让项目经理在一次只读
Codex 调用里判断意图并给出带验收条件的任务计划。不传 `--execute` 时只给项目经理答复权限。

宿主校验分工、授权、依赖、案例覆盖、前置签收和监测后，沿用本机 Codex 角色执行。
有开发任务时仍由独立测试与只读审查验收；只要求测试时只分派测试角色。规划或证据不合规时保留
原编号并停止。最小入口使用静态项目资料，普通 `--chat`、纯文本调用和既有任务恢复沿用各自入口。
参见[入口回归](../../tests/test_simple_chat.py)。

在 Codex 中直接说明要做的改动。入口以 `--chat` 接收本轮原话和必要上文。[监测台](../monitor/backend/README.md#原任务人工决策)按原编号接收人工决定，不提供任意计划编辑或手动关联入口。无需复制 JSON、确认每个子任务或为同一轮重新分类。

1. 入口独立核对本轮授权。对话或纯文本入口收到 `--execute`（Python 中为 `execute=True`），且配置允许写入、意图为 `execution`、候选角色均可执行、本轮日志可用时，开发请求才进入[自动开发流程](intent/README.md#自动开发流程)。纯文本开发请求同样需要项目经理、测试和审查模型，会增加调用次数。讨论、草案及纯文本单独测试保留按角色答复方式。
2. 项目经理先只读整理需求并给出[结构化验收案例](intent/README.md#需求验收案例)。校验通过后，宿主将案例编号并存入原文档的验收字段，再交给项目经理拆分任务。意图或文档待澄清时保存原任务及问题，返回 `clarify` 并暂停。宿主在执行前核对角色集合、前置关系和优先级，按顺序逐项调用，不把模型输出作为命令。
3. 每项任务只给对应角色本轮授权，保留原话和必要上文，附带需求文档及[该项必需的交接和验收条件](intent/README.md#独立测试只读审查与修复)。开发完成须提供已通过的自检依据，修复还须说明根因。涉及开发时由宿主补齐测试角色并核实计划。所有开发项完成后，测试工程师须独立测试并明确通过，然后由审查员只读复核。单独测试不授权开发或修复。每次角色调用都会消耗本机账号的模型额度。
4. 标准输出在原有回执上按可用性增加 `document` 和 `breakdown`，供入口核对。所有操作共用一个请求编号。监测只显示[固定词表生成的摘要与状态](../monitor/backend/README.md#开发流程)，不能从这些记录恢复或重新执行任务。交付仍待入口核对实际产物、测试、复用依据和 Git 提交。
5. 仅[独立测试或审查确认的代码缺陷](intent/README.md#独立测试只读审查与修复)可退回原开发项，按原授权最多修复三轮，每轮修复后重新测试和审查。沿用 LangChain 请求级 `configurable` 传递阶段和角色，适配器按阶段选择 Pydantic 回执，审查始终使用只读沙箱。运行异常、监测中断、无效回执和结果未知立即停止，不自动重试。

浏览器不能调用 CLI、模型或设置角色权限。

## 结案与问题复盘

入口主 Codex 在用户原聊天发开工和结案消息。工作台角色使用临时 Codex 会话，任务状态、工具事件和回执继续按原请求编号保存。确认、取消和恢复沿用原编号。已有桌面聊天由用户按需管理。

项目经理、开发、测试和审查在各自阶段回执中记录问题、影响及证据位置。工具异常和可归属的缺陷沿用现有日志、阶段回执与[错误案例](../capture/README.md#错误案例)，避免重复记录和传递原始输出。计划拆分之前先确定验收所依赖的共享前置项，按真实依赖执行。

成功时，入口先核对独测、审查和实际改动，在本地提交后[确认交付](../monitor/README.md#确认交付)。明确失败、阻断或取消时保留已有结果。随后入口可对已结案的原请求发起一次项目经理只读复盘。

```powershell
uv run --locked python -m workbench.workflow.retrospective --request <原工作台请求编号> --revision <核对的版本>
```

复盘只向项目经理提供原任务的可核对状态和脱敏事件，在独立临时目录运行且禁用工具。结果给出工程修复、RAG 或微调候选建议。入口核对来源后按现有流程处理，保留[项目知识审核](../knowledge/README.md#来源和更新)及[训练样本独立审核](../capture/README.md#训练候选审核)。没有足够依据时保留待核实状态。复盘报告不改变交付状态或执行授权。

## 桌面任务统计

桌面 Codex 实际执行日常开发时，主入口在第一次分派写入或更改文件前执行 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery start`。标准输入为脱敏的单行 JSON，字段为 `task_id`（用 `uuid4().hex` 或 PowerShell 的 `[guid]::NewGuid().ToString('N')` 生成）、`summary`、`real_task=true`。保存回执中的原编号。同一次任务继续时沿用该编号。开始时间由登记程序记录，与工作台或 Gemma 样本采集开关独立。工作台任务、讨论、单独测试及评测不使用此入口。

成功时在[交付登记](#桌面交付登记)中附上 `task_id`，一起保存验证证据与结束时间。已确认失败、取消或结果不明时，以 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery finish` 接收 `task_id` 和 `status`（`failed`、`cancelled` 或 `unconfirmed`）。登记程序按本机线程核对原记录，重复提交相同证据不会增加任务。桌面进程突然退出时可能拿不到结束回执，已建档任务继续显示为「未记录结束」。任务耗时是建档到收尾的墙钟时间，包含等待。桌面当前缺少可核实的任务级模型用量，页面标记为「未记录」。

完成任务的交付凭据缺失、损坏或时间无法对齐时，日常开发列表保留可核实的任务编号、起止时间和耗时，状态显示为「结果待核实」。登记入口继续严格核验原凭据。

本地登记复用任务库连接、SQLite 事务、Pydantic 契约及脱敏摘要校验。LangChain 的模型生命周期回调无法观察桌面宿主的模型请求，也无法核验桌面任务的结束或 Git 交付。[测试](../../tests/test_desktop_delivery.py)使用隔离任务库和虚构数据。

## 桌面交付登记

桌面 Codex 直接完成真实日常代码任务时，主 Codex 在独立测试、只读审查和本地提交完成后，通过 [desktop_delivery.py](desktop_delivery.py) 登记本轮交付。只有可信本机桌面入口可以登记。记录绑定当前非空 HEAD，依赖主入口如实核对独测计数及只读审查，登记程序本身不运行测试、模型或工作台。

将单条 UTF-8 JSON 交给 `uv run --locked python -m workbench.workflow.desktop_delivery`。填写完整的 `commit_id`、脱敏的单行 `summary`、实际运行并通过的 `python_tests`、`frontend_tests` 或 `browser_verified`。只在确有桌面浏览器验收通过时填 `browser_verified=true`，其余缺项省略。至少要有一项通过的检验记录，`review_passed` 与 `real_task` 必须以真实证据填 `true`。成功后返回 `recorded`，完全相同的登记返回 `already_recorded`，相同提交的冲突信息不能覆盖原记录。

桌面登记复用任务库的工作区连接与只读读取边界，使用单独的表，不生成工作台任务编号。已有工作台交付凭据的提交不可再登记为桌面来源。桌面记录不进入原任务交付门槛、请求监测、训练采集或 SWE 报告。旧工作区缺表时只读返回空，桌面环境无法核实的用量和耗时不登记。单条损坏记录单列，保留其他可用记录。

## 建立关联修复任务

在可信本机入口对错误案例执行 `uv run --locked python -m workbench.workflow.repair_entry preview --case <案例编号>`。仅支持已有同编号的可信工作台任务快照、宿主已确认无法为待执行的前端开发项提供开工签收、当前案例保留相同停止证据的场景。预览返回案例版本、原任务版本、固定修复范围和已有修复任务的监测入口。

核对预览范围后，使用 `uv run --locked python -m workbench.workflow.repair_entry create --case <案例编号> --case-version <案例版本> --source-revision <原任务版本> --scope frontend_preflight --confirm` 登记。该操作在任务库事务内再次核对原任务，使用同源唯一编号创建一个待规划任务。同一来源后续请求回读既有编号。不同来源版本冲突时保留已登记的历史，已关联的任务不能再作为新修复的来源。证据不足、旧来源和评测任务不登记。

新任务保留原任务、原版本和案例的关联，首次人工确认只调用只读规划。定稿后须对新任务当前版本再次明确授权，才按现有后端开发、独立测试和只读审查流程执行。每次确认以及后台角色启动前都核对原任务和当前案例版本。启动前无法再次核实时，原修复编号保留并显示停止记录。已登记任务、页面链接和复盘草稿均无执行授权。独测与审查共用三轮返修，达到上限后保留原编号，等待人工介入。[来源与去重测试](../../tests/test_repair_entry.py)

关联任务进入首次只读规划时，沿用自己的编号写入唯一的开始事件，再记录确认和后续续接。首次规划尚未保存结果时只提供取消操作，开始或确认事件无法核实时停止调用。启用采集时，首个规划批次建立自己的手动请求来源。监测和交付仍要求核对同一编号的完整记录。

## 原任务恢复

网页确认把授权范围和受理版本与原任务一并写入。受理返回后执行宿主重新读取该版本，复核配置、原计划及关联案例，然后用版本条件写入领取时间。已领取的版本不会再次领取。进程中止可能保留已受理或已领取记录，页面据现有证据显示当前位置。重新打开页面或启动服务不会接手旧请求。取消、过期或撤回案例均阻止后续角色启动。

受管执行在只读规划结束后取得[工作区占用](workspace_write.py)，写入、独测和审查完成后释放。SQLite 独占写事务位于单独的锁文件，任务库只短时保存占用记录。争用时原计划保留，取得新确认后才能继续。同一工作区中未接入这个入口的桌面工具由操作者协调。宿主异常退出后，先核实原执行与其子进程均已停止，再运行 `uv run --locked python -m workbench.workflow.workspace_write --release <原请求编号> --writers-stopped`。命令释放匹配的占用。尚未领取的受理或已有确定断点的任务撤销本次执行票据，之后按原编号和新版本确认。结果待核实的任务保持原状态。

统计入口 `read_task_snapshot` 与 `read_task_snapshots` 共用[任务库](task_store.py)的活动连接或 SQLite 只读连接，库不存在时返回空，不创建文件、表或目录。全量读取按创建倒序，不沿用近期摘要的条数上限。锁外逐行复用 `_decode_task` 核对摘要、版本、结构、索引及交付回执。无法核验的行默认返回 `None`，存储故障继续上报。[日常开发](../monitor/backend/README.md#日常开发)额外统计已识别为缺少调度记录的无版本快照。兼容性诊断只供读取统计，历史任务仍按原校验规则核对恢复资格。

仅可信本机 Python 宿主可调用下列接口。对话执行、待澄清的对话及显式纯文本开发请求使用[任务库](task_store.py)。纯文本单独测试和普通只读讨论不保存执行计划。原有 `ChatRequest` 不接受任务编号、版本或执行参数。

| 接口 | 行为 |
| --- | --- |
| `list_development_task_ids()` | 按创建顺序倒序读取任务编号。恢复不增加记录，日志截断或轮转后也能定位 |
| `get_development_task(request_id)` | 返回完整 `DevelopmentTask` 或不存在时的 `None`。编号或快照无效抛出 `ValueError`，文件或数据库故障抛出 `OSError` 或 `sqlite3.Error` |
| `resume_development(request_id, *, expected_revision, clarification=None, execute=False)` | 重新核对本次宿主授权、配置、递归保护和准确版本。返回原有 `RouteResult`。只有恢复成功启动后才使用原编号和监测链接。冲突或无授权返回 `unavailable`，无法核实存储或输入时返回 `error` |
| `decide_development_task(task, decision)` | 仅接收宿主读取的原快照和经过校验的 [TaskDecision](task_decisions.py)。返回已提交快照和可选的单次继续调用。只有确认成功才调度。版本或位置不符抛出 `TaskConflictError`，权限或范围不符抛出 `DecisionDeniedError` |

宿主先核对原需求、`task.revision` 和 `task.state`。等待澄清时须答复当前问题，最多 4096 字。答复作为补充上下文保存，不替换已有计划、添加角色或授权。安全断点只接受原任务和版本，不接受改写。启动服务不会自动续跑。

可信入口按新建时的调用类型在快照保存 `source`。由明确授权的纯文本入口建立的手动任务（`manual`）可在 `auto_route=false` 时于原编号补充说明和核准继续。对话任务（`chat`）及来源未知的旧任务沿用原来的自动分派开关。手动任务需要先通过 `decide_development_task` 或监测台完成只读确认并保存定稿计划，再对新版本明确授权执行。可信 Python `resume_development` 同样须核对已有定稿和原范围，并且不能夹带澄清。对话与旧任务在启用自动分派时沿用其原有 Python 恢复方式。

[Web 决策](task_decisions.py)只作用于任务库中当前版本。补充说明和操作记录随快照一起提交。确认澄清时复用 `TaskSession.claim`、`ChatMessage.to_message` 和 LangChain 的 `MessagesPlaceholder`，仅继续只读分类与规划。计划就绪后再次暂停，让用户核对目标、范围、验收和各项角色。执行确认只接受未修改的已存计划，复用 `match_roles`、`ROLE_REGISTRY` 和原路由器校验权限。新版本必须重新确认。操作历史只供核查，服务重启后不能凭历史授权写入。

| `task.state.status` | 处理方式 |
| --- | --- |
| `waiting_confirmation` | 暂停在意图、需求文档或首次执行前的方案确认，`question` 为当前问题。若 `stop_reason=repair_limit` 则须人工介入，只能取消后续自动步骤，禁止借确认或恢复启动第四轮 |
| `ready` | 已保存安全断点，`phase`、`task_id` 和 `completed_ids` 从文档、依赖和回执计算。进程中断后可由可信宿主显式恢复 |
| `unconfirmed` | 调用前先标记待核实。调用进行中或未取得可靠结果时拒绝恢复。中断后应人工核查工作区和已保存回执，禁止自动重跑 |
| `cancel_requested`、`cancelled` | 前者已禁止后续步骤，当前调用结果仍待核实。仅允许该调用将返回的有效回执存入原任务后转为后者。尚未开始的调用通过版本检查停止。不会强杀进程、回滚或自动重发 |
| `blocked`、`failed`、`completed` | 已停止或已收齐有效回执，拒绝再次启动。完成仍须入口核验交付 |

修复批次、回执与计数共用原快照和版本条件写入。读取时用 Pydantic 的 `model_fields_set` 核对任务、进度、决策和交付字段完整性，拒绝将缺失进度补成初始值。修复批次须显式保存回执数组，已完成批次须与累计轮数一致。重启后只继续尚未完成的步骤。监测中断时已解析的回执单独保存为 `interrupted_report` 供核实，不能推动执行。执行恢复时核实当前授权，计划缺少测试项时拒绝恢复。

每个工作区按规范化绝对路径的 SHA-256 使用独立的 `~/.jobpilot/tasks/<摘要>.sqlite3`。迁移目录后不会自动关联原库。SQLite 单条条件写入同时提交快照和递增版本，多个确认竞争同一版本时只有一个成功。活动连接按进程共享，最后一个使用者退出即关闭。读取时检查摘要和 Pydantic 契约，损坏时停止。摘要只用于发现损坏，无法抵御可改写整个数据库的本机进程。

任务 JSON 顶层的 `schema_version` 标识快照格式，当前为整数 `1`。任务进度仍由 `revision` 递增，原有 `state` 等路径不变。旧快照可缺少格式标记和来源。读取时不改写，正常保存时补齐格式标记，缺失来源保持未知。未知版本、额外字段、无效来源、缺失回执或摘要损坏均拒绝恢复。摘要列表跳过无效快照并计数。旧进程会拒绝新增字段，更新时须等运行中的任务和评测结束，重启旧入口与监测服务后再写入新快照。

离线统计使用 [`read_task_snapshot(request_id)`](task_store.py) 按完整编号查询单个任务，沿用同一套摘要、版本和 Pydantic 校验。它仅执行查询，复用进程内活动连接，未打开任务库时使用标准库 `sqlite3` 的 `mode=ro`，避免初始化目录、建库或建表。库或任务不存在时返回 `None`，存储故障和无效快照抛错。统计只提取所需计数，不输出快照原文。

数据库包含原话、必要上文、澄清记录、需求文档、计划和完整回执，以明文存于本机用户目录。仅在可信账号下使用，不传入秘密或个人资料，不将快照导出至日志、静态资源或普通监测接口。日志清理不会删除任务。未配置自动清理。

锁定的 LangGraph 1.3.3 的 `interrupt` 和 `Command(resume=...)` 会从节点开头重新执行，不能单独保护外部写入。随锁安装的 `langgraph-checkpoint` 4.4.0 提供 `InMemorySaver`，重启后数据丢失，未安装或锁定 SQLite 检查点扩展。开发入口仅用标准库 `sqlite3` 补充独立的版本检查和持久化，沿用[编排与回执校验](intent/README.md#自动开发流程)，不新增模型调用或依赖。

用 `uv run --locked pytest tests/test_task_store.py tests/test_development.py tests/test_monitor_api.py tests/test_task_decisions.py` 验证独立进程退出、模拟角色恢复、并发确认、取消、回执保存失败、监测隔离和权限限制。测试不访问真实模型或外部平台。

## 上下文存储与追溯

按工作区和会话隔离问答，按请求追溯使用记录。存储契约见[上下文模块](../context/README.md#上下文存储与追溯)。

## 调用前上下文压缩

模型调用前核对完整输入预算，保留本轮原话、规则、授权和验收材料。详见[触发条件和保护范围](../context/README.md#调用前上下文压缩)。

### 最终输入与摘要使用记录

发送前核验最终输入，按实际调用编号记录摘要版本。见[记录时点与异常处理](../context/README.md#最终输入与摘要使用记录)。

## 执行监测

已授权执行没有总时限。`subprocess.run` 无法在执行期间按事件停止子进程，[执行监测](../models/execution_monitor.py)改用标准库 `Popen` 和非阻塞管道，同时传入请求、观察进程退出和读取事件。复用[分行处理](../models/event_stream.py)与 [Codex 事件解析](../logger/codex_events.py)，每次调用独立计数，用单调时钟计算静默时长。

- `development.execution_silence_warning_seconds` 默认 300 秒。连续静默达到阈值只记录一次 `execution.silent` 并继续观察。收到有效事件后重新计时。即使一直没有事件，只要进程与通道仍正常就会继续等待。
- 单条坏事件、可恢复的 `error` 和单个工具失败不会中止执行。分类、只读角色或执行角色报告 `turn.failed` 时，即使进程正常退出且有回复文件也不再分派。进程异常退出或执行管道故障会阻止后续角色。执行通道监测失败时结束仍存活的 CLI 子进程并等待回收。
- 暂无数据与写端关闭分开处理。收到 `turn.completed` 后允许关闭事件流并继续等待正常退出。若提前读到 EOF 且没有完成事件，最多等 1 秒核对进程是否正在退出。仍在运行且通道已断开才按通道故障处理。进程已退出时排空管道内的剩余事件，包含没有换行的末行。

## 减少角色交互

使用标准工具时，需求分析、开发、返修、独立测试和只读审查先按职责核实已有资料。证据充分时直接推进。必要证据缺失、截断、过期或矛盾时，按已核准的路径和符号合并补查。已知位置可直接查询目标段落。修改与验证分开。测试和审查仍须独立核对 Git 差异和未跟踪测试。

项目经理在[新计划](../agents/prompts/README.md)里合并可以共同验收的测试。已确认的多个测试项照常逐项调用。测试工程师按验收点独立核对已有覆盖，包括本轮新增、尚未被 Git 跟踪的测试文件。仅在明确要求或覆盖不足时按授权补齐用例。必须实际运行测试，开发自检结论不能代替独立验证。单个开发项集中运行，多个开发项分别记录结论，仅在当前测试内合并条件相同且无需重复的检查。返修后仍执行全部独立测试，测试通过后才做只读审查。

[模型适配器](../models/codex_model.py)只向已授权的执行角色提示同轮验证并核对最终差异和文件状态，逐项检查退出状态与实际结果。仅环境兼容且互不依赖、没有共享写入时并行。前项可能改变文件时先等待其完成，需隔离或排障时分轮。要求结构化答复的角色在证据齐全或必须停止时直接提交一次完整回执，不单独播报进度。沿用原有工具事件监测、证据字段、预算和失败处理。不限制模型的响应次数，不自动合并命令。

复用 LangChain 的调用配置、`SystemMessage` 与现有 JSON Schema。锁定版 `ModelCallLimitMiddleware`、`ToolCallLimitMiddleware` 和 `RunnableParallel` 只能控制链内可见的调用，无法将 CLI 内部的多次响应合并。未新增模型、文档检索或外部服务。[模拟回归](../../tests/test_development.py)分别验证独立测试合并与分列、回执、返修和审查。CLI 实际响应次数须另看同题用量。

## 如何判断结果

[路由状态](intent/README.md#结果与边界)中 `routed` 说明角色已答复，执行请求还要求所有角色报告完成。CLI 退出码为零不足以证明改动已落盘。执行时通过 `--output-schema` 约束回执，权限不足时应说明具体原因和建议，返回 `unavailable`。执行失败、通道故障或回执不完整返回 `error`，可能已产生部分改动，先核查工作区，禁止自动重试。以上两种异常状态的项目命令退出码为 1。

### 减少重复检索

简单任务建议首轮一次发出独立查询，第二轮集中核对缺口。优先用已知位置合查实现、调用和测试。截断、版本变化、冲突或验收缺口可继续补查。此目标不设硬上限，修改、自检、独立测试和只读审查各自保留。

开发与修复通过[交接回执](intent/README.md#执行回执)提交代码位置和接口信息。复用 Pydantic 序列化契约、同一任务的回执及 LangChain `AIMessage`，仅把本步骤需要的线索作为不可信参考材料，原有上下文预算包含这些内容。输入中的位置不会扩大文档检索范围，不进入公共前缀、工具参数或日志。LangChain 消息历史无法按开发项区分返修版本与独立验证可见范围，因此由编排层选择本轮信息，无需额外文件加载或共享会话。勾选 H 时另由 Gemma [筛选交接说明](../agents/handoff_summary.py)。见[回执校验](../../tests/test_work_plan.py)和[交接与中断恢复测试](../../tests/test_development.py)。

[模型适配器](../models/codex_model.py)引导开发、修复、独立测试和只读审查从需求文档的 `feasibility` 和任务材料中的 `locations` 获取线索。同一符号优先核实最新开发交接的位置。开发和返修在 `handoff.locations` 优先标出已核实的改动接口、调用方和用例，最多三处。角色独立核对当前实现和全部验收，线索缺失或过期时自行查找。分类、摘要和任务拆分不接收这条检索指令。

沿用 [按依赖提取的材料](intent/handoff.py) 和 LangChain 的 `AIMessage` 传递一份需求文档，使用 `SystemMessage` 和 `get_buffer_string(format="xml")` 分隔指令与参考数据。定位不授予权限，宿主不据此打开文件或执行命令。CLI 内部自行发起工具调用，LangChain 的检索器和回调不能合并这些调用。此处不新增文档加载、切分、工具缓存或跨角色会话。[模拟验证](../../tests/test_development.py)检查材料发送范围、转义和隔离。实际节省量须对照同题的响应和工具记录，工具同名不能证明查了相同内容。

Windows 角色优先用 `git grep` 查已跟踪文件，其他文件用 `Select-String`，避免部分沙箱内 `rg` 启动受限。复用 Codex CLI 的 `shell_environment_policy.set`，只对角色子命令设置 `GIT_OPTIONAL_LOCKS=0` 和 `PYTHONDONTWRITEBYTECODE=1`，降低查询时的非必要写入。可写角色另设 `UV_NO_CACHE=1`，用临时目录避开共享缓存写入。LangChain 回调只观察调用，无法设置 CLI 内部子命令环境。实际权限仍取决于沙箱和目录，临时目录不可用时报告受阻，禁止提权或自动重试。

Windows 角色子进程单独传入 [`allow_login_shell=false`](https://learn.chatgpt.com/docs/config-file/config-reference)，让 [PowerShell 不加载个人配置](https://github.com/openai/codex/blob/main/codex-rs/core/src/shell.rs)。避免 Conda 等启动脚本的拒绝访问提示混入工具输出，原有沙箱和授权保持不变。分类和摘要调用仍禁用 shell。

可写角色的 Windows 指令沿用[项目测试临时目录](../../tests/README.md#测试临时目录)。pytest 使用默认隔离目录和 `-p no:cacheprovider`，独立脚本禁止把临时路径指向项目根目录。LangChain 回调无法控制脚本启动前的路径选择，pytest 内部由项目钩子核对。

Windows 下验证写入时，使用继承项目目录访问权限的独立测试仓库，检查目标文件内容和其他文件是否变化。Python 的 `TemporaryDirectory` 可能创建仅所有者可访问的目录，即使启用了 `:workspace`，沙箱仍会收到拒绝访问的错误。
