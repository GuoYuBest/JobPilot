# 模型接入

[Codex 模型适配器](codex_model.py)复用带本轮角色和阶段的 LangChain 调用配置核对执行权限。已核准写权限时，[角色契约](role_contract.py)通过现有系统消息明确告知本轮授权及任务范围。沙箱和工具仍由宿主校验，角色继续沿用原 Pydantic 回执。项目资料和历史信息不能授权。见[最终调用回归](../../tests/test_development.py)。

Pilot 总控复用临时 App Server 会话。规划和复核使用 Codex 内置 `:danger-full-access`。宿主先用 `mcp list --json` 识别继承的服务，在本次进程逐项停用，再经 `config/read` 核对没有启用的服务。启动会话后核对实际权限和沙箱类型，然后才发送规划输入。Pilot 继续只返回规划决策，保留现有工具限制、时限和监测检查。开发执行仍由宿主核对用户授权。独立评测与其他角色保留各自的沙箱策略。权限握手见[协议回归](../../tests/test_swe_driver.py)。

工作台五个角色通过临时 Codex 调用执行。规划、开发、独立测试和审查走 [App Server](swe_driver.py)，宿主核对会话为临时状态、有效工作区、模型、沙箱和当轮授权。无标准工具的普通对话沿用 `codex exec --ephemeral`。两条路径均不在 Codex 桌面保存聊天。JobPilot 在任务快照逐项保存计划、调用编号、验证证据和回执。同一角色按计划继续处理多个子项，安全断点从工作台保存的状态和交接材料恢复。旧快照中的原生会话凭据保留读取契约，已移除持久角色会话的启动和续接入口。

每次临时调用按当前子任务的授权注册动态工具。只有已明确授权且覆盖相应前端验收项时才开放前端全量验证，工具签收继续绑定本次调用。LangChain Core 提供消息、模板、上下文和调用回调，临时状态、沙箱和工具签收由 App Server 与宿主核验。见[协议回归](../../tests/test_swe_driver.py)和[任务恢复回归](../../tests/test_development.py)。

日常开发或返修使用标准工具时，宿主在接收候选回执后可让同一临时线程追加一轮。后端只有已签收且可定位的检查失败、执行前已拒绝的检查输入，或有已核实改动且仅缺最终测试时才继续。前端可补做已获授权、在本轮失效的验证。继续前核对剩余上下文、取消及监测，并保留同一调用、原权限、改动与失败记录。只有最终答复可作为角色回执；继续失败、证据未知或不可核实则沿用原停止流程。复用 `turn/start`、`TurnMeter` 的累计用量差分和[工具证据](../tools/execution_evidence.py)，无需持久会话或 LangChain 重试。见[开发恢复回归](../../tests/test_execution_evidence.py)。

日常监测台前端任务在[角色契约](role_contract.py)中按实际工具注册条件提示已授权的开发、返修与独测角色安排验证顺序。完成修改、原生命令和适用的 Python 检查后，先用标准工具 `check_diff()` 检查空白，再用 `verify_frontend()` 收齐测试、类型检查和构建回执。后续用标准工具 `git_diff()` 和必要的 `read_batch` 复核。即使原生 `git diff --check` 也会使前端验证凭据失效。复用 LangChain 消息装配和宿主原有凭据校验，提示限于获准全量验证的标准工具调用。未提供该工具的 Windows 通道沿用[受限环境诊断](../monitor/frontend/README.md#受限环境验证)。

[代码定位](query_features.py)在选定 LangChain 聊天模板后，将是否使用主定义模板传给本轮采集上下文。普通筛选、唯一点名和其他环节不借用[跨文件定位方法](../knowledge/README.md#gemma-按需引用)。沿用现有消息格式、输出校验及预算检查。

[角色契约](role_contract.py)沿用独立测试的缺陷证据和开发交接的验证字段，要求区分环境问题与代码缺陷，按失败节点对照复验结果。使用标准工具的后端开发与返修角色为新增且需逐项复验的场景编写独立测试函数。参数标识经脱敏后无法验证具体参数项，保留既有测试，只将参数化失败提示用于排查。角色说明不授予权限，模型或 LangChain 的结构化输出不能替代[宿主复验](../tools/README.md#测试失败与修补复验)。

[可选采集](../capture/README.md)复用 LangChain 模型调用和用量。采集开启后，由共享 Gemma 调用入口记录实际输入、输出约束和校验前的答复原文。隔离上下文无权访问样本库，宿主在调用返回或失败时写入。实际调用与[候选答复校验](../capture/candidate_answers.py)共用编号与分角色输出约束。模型回调没有 CLI 签收信息，C/G 的交付与完整重查由现有工具事件确认。

## 强制选材

[Gemma 客户端](gemma_client.py)复用 LangChain `AIMessage` 的模型标识、结束原因、工具调用和文本字段分类。先核对响应所属模型，再执行外部计量回调，避免回调异常掩盖模型不符。G/H 复用[决策记录](../capture/decisions.py)的调用阶段和 Pydantic 校验错误类型，关闭采集时仅跟踪类别与计量，不转换消息。模型回调无法覆盖调用前检查及返回后的编号校验。

[工作台入口](../workflow/entry.py)为使用标准工具且配置 `gemma_code` 的受监测 Codex 请求绑定[本次请求的选择](material_selection.py)。G 控制工具回执，H 控制交接精简，I 控制可信历史摘要。三项分别生效。未勾选项保留原有工具回执、交接或常规摘要策略。包括 JP-001 独占组的实际策略，排除固定基准、分叉、GP 和本机主角色。策略仅在当前请求内生效，不能控制桌面 Codex 本身。原工具权限、任务授权与 `auto_route` 不变。

相应选项开启时，可精简的[补读、差异与成功测试回执](../tools/material_delivery.py)及[角色交接](../agents/handoff_summary.py)经过本机 Gemma。复用检索模型的 LangChain 消息模板、Ollama 客户端、超时、字节预算和用量读取。每次最多提供 24 个已脱敏候选的有限预览。宿主用 Pydantic 严格验证至多三个原文编号，允许空选，保留受保护内容。无候选不调用。日常工作台的 G 已取得答复但未通过编号校验时，[App Server 宿主](swe_driver.py)保留已核验的原工具回执并记录选材失败，继续沿用原有的取消、监测和签收检查。评测、交接、辅助服务失联和执行状态未核实均保留原有的中止条件。I 和上下文压缩同时启用时，[可信历史](../context/README.md)单独由本机 Gemma 摘要，保留当轮消息。

开发日志的 `material.read/diff/test/handoff` 按请求记录耗时、状态和模型上报的 Token。另记交接准备或工具缩短版签收前后的估算量，不计入检索次数。源码与差异的精简签收和后续同参同文重查使用首次工具的会话内序号，复用 CLI 回显检查。每份精简结果只计一次被重读，完整原文开销每次都计。这些局部指标无法推算整题收益。见[专项评测](../evaluation/README.md#材料压缩专项)。

## 角色选材

首轮按角色的证据缺口选材。继承规则或校验逻辑和对应测试分别能回答不同问题时，可一起选择。只复用 [角色提示](query_features.py) 和已有候选编号，不扩大候选范围、必选数量或代码预算。模型是否实际选到这些证据要按运行结果核对。

[角色提示](query_features.py)让本机 Gemma 优先匹配各角色明示的核查点。共同问题允许各组共用同一直接证据，测试、审查也可选依赖。每个角色优先只补最直接的一项，多个独立核查点可多选，以减少无关片段挤占关键行的情况。这里只调整选材提示，宿主不截取首项或替其他组填入编号。独占选材中，主定义放在 `provided`，仅 `candidates` 的原始编号可选。没有补充候选时跳过这次调用。沿用 LangChain 消息模板和 Pydantic 严格校验，普通 CodeMap 仍要求每组一至三项。独占模式允许四组各自为空，缺组、重复、主定义或越界编号整批拒绝。通用 JSON 解析无法核对宿主允许的编号集合，沿用重复键检查并逐组核实。见[角色选材回归](../../tests/test_gemma_selection.py)。

JP-001 独占选材复用一次角色选择调用，按测试路径和用例名称为测试候选区分 `_case` 和 `_helper`，不增加正文或工具权限。两种实际策略均在 LangChain 的 XML 消息最终通过预算检查、确实包含源码片段后，才向[读取统计](../tools/read_metrics.py)登记这次输入的坐标。仅保留变动资料时不登记。模型用量回调无法判断哪组资料装入输入，见[预算回归](../../tests/test_role_reads.py)。

独占定位时，交接提示以宿主复核的当前坐标为准。若有合规缺口，使用交接专用提示，按已有证据、缺口与查询方向选择。复用原调用计量[补选关联位置](../context/code_map.py)，不将原始交接文字或代码正文发给辅助模型。

[独占定位实验](../evaluation/README.md#jp-001-独占定位实验)复用本机 ChatOllama、ChatPromptTemplate、CodeMap 结构校验和调用计量。先选主定义，再按角色选择编号。只给模型已核实的需求段及限定名、签名、关系和引用编号。宿主核验编号和实际输入，角色提示不再推荐搜索。CLI 禁用 shell 与看图，App Server 会话再核对工具声明和原生事件。LangChain 提示及回调不能代替进程和工具权限校验。

[SWE 驱动](swe_driver.py)在标准工具批次展开、校验及可选的搜索筛选后，按原始调用顺序交给[搜读计量](../tools/README.md#swe-搜读统计)。这里观察宿主准备发送的回执。CLI 是否确认、工具完成状态仍以原协议为准。LangChain 的模型用量回调无法区分同次响应内的不同请求。宿主变动预读与审查复查不进入这组模型请求计数。见[协议回归](../../tests/test_swe_driver.py)。

[代码检索调用](query_features.py)在原有 ChatOllama 隔离上下文外记[尝试和用量](../logger/README.md#gemma-代码辅助)。失败及缺报沿用原有处理，日志不转发 LangChain 消息。宿主只在收到成功且内容一致的工具回显后计量精简和同参重查。

[变动预读](role_reads.py)在已核准的当前工具结果上，复用请求内的 `batch_candidate` 和 `replay_batch` 核对分段与整批正文。只有能够逐字还原本次完整结果时才附加内部分段，供[上下文选材](../context/README.md)去重。源码中可能包含伪造段号，不能靠文本分割判断归属。LangChain 消息本身不提供沙箱段边界。没有可靠记录时保留原文，不额外读文件或请求模型。

Codex 和 Gemma 在发起动态工具前均核对监测与[原任务取消状态](../workflow/task_store.py)。Codex 还在只读批次执行前和组合验证的各个子步骤间核对。App Server 在途时只读任务快照，取消后不再发起下一步，保留待核实状态。工具异常或未知结果优先报告，不能由同时发生的取消掩盖。LangChain 工具回调不掌握 SQLite 的任务版本或沙箱子步骤，复用宿主守卫和现有快照校验。见[动态工具回归](../../tests/test_swe_driver.py)和[Gemma 工具回归](../../tests/test_gemma_tools.py)。

[AgentModel](agent_runtime.py) 复用 LangChain Core 的 `BaseChatModel`、`ensure_config`、现有意图链与角色 `RunnableLambda`。宿主用 `agent_session` 把后端绑定到当前请求编号，跨线程或请求不匹配时停止。分类和各角色分别复用实例。外层统一执行回调，Codex 复用原生成逻辑。

[Gemma 运行循环](gemma_agent.py)用 `ChatOllama` 的 `format` 限定每轮只能答复或选择一个已注册工具，复用现有角色工具的 JSON Schema 和 `IntentDecision`。原生 `bind_tools` 允许返回多次调用，无法替代逐次授权、预算及验证证据检查。分类禁用工具。每个角色最多四次工具调用，重复动作、预算不足、监测中断或未知结果立即停止。工具结果只作资料，模型不能补授权。上下文按 UTF-8 字节保守估计，预留模板与生成空间，沿用工作台输入预算，不做隐式截断或远端摘要。

只读答复仍为字符串。单独测试的提示、动作契约和回执校验共用 [`StandaloneTestReport`](../workflow/intent/execution_report.py)，沿用执行状态和复用依据校验，`handoff` 必填且只能为 `null`，不传开发交接定义。宿主独立指定测试文件或节点，全部目标实际验证通过才允许测试完成回执。见[模型输入与工具证据回归](../../tests/test_agent_runtime.py)。

每次推理使用独立的 `turn.completed` 记录实际输入和输出，缺少缓存指标时留空。模型请求的[型号标签](../logger/README.md)取自本轮 Ollama 设置或 Codex 明确传入的模型，包括独立定位及预热。Codex 未指定模型时只读取 `configured_codex_model` 的配置预期，无法核实时留空，保持原命令和分派不变。LangChain 通用回调不能确定 CLI 的配置来源或服务端最终执行版本。参见[入口及并发测试](../../tests/test_agent_runtime.py)和[调用回归](../../tests/test_development.py)。

[工作区](codex_workspace.py)集中处理 CLI 定位、子进程环境、沙箱参数及请求内的独立评测副本。调用方直接复用同一组 `ContextVar` 和 Pydantic 型号校验，固定策略和实际策略共用隔离配置。

[适配器](codex_model.py)保留 LangChain `BaseChatModel`、角色授权与上下文组装，调用[单次执行](codex_process.py)时传入本次策略和已核对输入。执行层统一在发起前校验取消和监测，按现有只读、写入监测和标准工具通道处理超时、事件和最终答复。LangChain 通用模型回调不能提供本机子进程、临时回执或沙箱状态，继续复用标准库与当前执行监测器。见[取消和超时测试](../../tests/test_codex_timeout.py)。

[工作台目录](../README.md) · [本机辅助模型调用](query_features.py)和 [Codex 适配器](codex_model.py)

## 开发模型与会话

有已核实的开发变更时，[首轮调度](role_reads.py)按测试、审查各自的依赖，在有监测和标准工具的本轮执行中最多安排一次 `read_batch`。合并前核准角色和原话范围，读取后再核对取消与监测，未知结果停止。沿用沙箱返回的逐项状态、遮盖、续读编号和工具计时。数据仅作为本角色的资料，经 LangChain `AIMessage` 和 XML 转义后核对总预算，放不下保留原定位。普通策略压缩时不追加源码，强制选材在压缩后的消息上重新核算源码与契约预算。资料不能替代独立核对 Git 状态、实际测试及审查。

LangChain `Runnable.batch` 无法证明开发变更归属或跨次工具权限。这里复用已有只读沙箱和批次校验，同一批可同时读取实现区间和新增测试，无需再次调用模型决定顺序。见[首轮调度测试](../../tests/test_role_reads.py)。

普通与预热分叉共用[定向读取提示](codex_model.py)。优先按交接位置核对符号、行段和模块说明的相关章节，包含通用约束。标题未知时先在授权文档内检索，文件变化后重新定位。复用现有角色消息、工具及预算校验，保留独立验证和按需续读。见[角色输入回归](../../tests/test_development.py)。

普通工作台可按设置[筛选长搜索结果](../tools/README.md#gemma-筛选长搜索结果)。[App Server 宿主](swe_driver.py)在整批只读回执核验后、登记证据与发送前处理，模型调用前后复查取消、超时和监测。复用宿主评测上下文，只有显式选择 `--runtime-policy` 且副本目录匹配的标准工具会话可按相同条件筛选。固定评测和直连保留原输出，推理档位不变。

启用公共预热时，[Codex 适配器](codex_model.py)按角色加载器记录的长度找到指令起点，仅将逐字匹配的通用规则和代码质量规则移入父消息。其余文档、任务、权限和回执契约仍在各自的原有范围内。公共工具已注册参数说明，预热提示只补充工具选择和合并用法。复用 LangChain 的动态提示与 `get_buffer_string`，保留完整逻辑输入预算。通用消息裁剪无法校验公共段的来源和父子会话关系。预热轮将移入的规则计入指令，角色仍按完整逻辑输入计量。见[边界核验](../../tests/test_reasoning_config.py)和[分叉消息回归](../../tests/test_development.py)。

项目经理在需求分析时按目标和调用关系核对范围、分工、可行性及验收。仅合并补查会影响这些判断的缺口。
标准工具的独立读查可同次发出，依赖新结果或超限时分批。需求分析同时缺原文与引用时，结合[补查建议](../tools/tool_plan.py)使用一次 `inspect_code`。开发优先合并可共同验收的修改。组合验证的 `path` 和 `tests` 分别对应 Python 文件和测试目标，普通与分叉角色均遵循[沙箱预检](../tools/check_tools.py)。不限制必要的补查、修复和重测次数，仍受原任务授权与返修上限约束。

后端开发和测试获得标准验证权限时，[角色指令](role_contract.py)提示在长验证的 `functions.exec` 首行设置 `// @exec: {"yield_time_ms": 120000}`。若单元仍在运行，使用 `functions.wait` 等待原 `cell_id`，避免重复发起验证。等待设置只影响 CLI 何时返回中间状态，原有超时、取消、监测及证据签收不变。沿用 LangChain 角色消息传递指令，CLI 的等待时机由单元首行控制，模型回调无法替它设置。[本机回环测试](../../tests/test_swe_cache.py)模拟角色遵循指令时的请求次数与结果交付。
沿用 LangChain 的动态角色指令和阶段配置，通用消息裁剪无法判断省略的实现细节是否影响规划。
审查仅把已知且互不依赖的补查和 Git 差异安排在同轮。多词合搜，兼读使用 inspect_code，依赖新结果或超限时再分批。开发、独立测试和只读审查保留各自的验证要求。见[阶段测试](../../tests/test_development.py)。

审查优先发出附状态的 Git 差异。一次响应可能拆成多批，只有同一只读批次内的新增文件全文可与该批首份清单一起核对。[会话驱动](swe_driver.py)保留工具执行、编号、返回与签收顺序，仅将本批证据交给[审查覆盖检查](../tools/README.md#审查覆盖)。LangChain 的工具回调没有宿主批次与 CLI 签收信息。

[CodexChatModel](codex_model.py) 实现 LangChain 的 `BaseChatModel`，在调用前核对[输入预算](../context/README.md#调用前上下文压缩)。[会话驱动](swe_driver.py)负责 App Server 协议，由[工具宿主](../tools/README.md)校验工具请求。命令行通道使用[事件读取](event_stream.py)和[执行监测](execution_monitor.py)，按[工作流规则](../workflow/README.md#执行监测)处理异常与未知结果。

[角色契约](role_contract.py)依据适配器核准的权限与阶段选取工具说明、核验要求和回执结构。复用工作流的 `render_output_schema` 生成 CLI 所需的 Pydantic 契约。LangChain 的 `with_structured_output` 不负责 CLI 的输出文件和沙箱参数。未开启输入压缩时，适配器直接使用刚由 `get_buffer_string` 序列化的原始输入，开启时仍核对压缩结果和完整消息，再决定能否附加源码片段。见[角色调用回归](../../tests/test_reasoning_config.py)。

角色实例复用 LangChain 的 `ensure_config()` 读取本次调用的 `configurable`，不把分派状态写入共享模型。`DevelopmentSettings.resolve_role` 继续按[本机配置](../../backend/config/README.md#开发专用-codex)校验规划和角色建议，应用上限并选模型。建议只影响选模。

已登记工作台任务可为总控、原生项目经理、开发、独测及只读审查冻结推理档位。可选档位由[本机 Codex 目录](codex_catalog.py)中的模型能力与工作台策略上限共同确定。总控保持原有模型选择，复用 [codex_command](codex_workspace.py) 传入唯一档位，并由 [App Server](swe_driver.py) 核对模型、握手档位及本轮启动参数。定制的原生子角色经[可信宿主](../workflow/pilot_native_run.py)加载临时角色定义，宿主在签收开始前核对实际子线程的模型、档位及身份。采用默认配置的角色沿用现有启动策略，分类、摘要和独立评测保持 `low`。LangChain 负责调用上下文，外部推理档位和生效证据由 Codex 协议校验。见[总控回归](../../tests/test_reasoning_config.py)和[原生回归](../../tests/test_pilot_native_run.py)。

[原生多 Agent 计量](native_usage.py)仅供 [JP-001 显式直连](../evaluation/README.md#jp-001-原生多-agent-直连)。在独立临时进程内核对唯一根请求和两条单轮子线程的起止、轮次和可用的父子关系。CLI 可能不发送子线程元数据，此时依据专用进程及线程生命周期关联。仅主线程完成可结束作答。复用 TurnMeter 分线程计量，LangChain 的 UsageMetadataCallbackHandler 与 Runnable.with_listeners 无法观察 CLI 内部交错的线程和工具通知。

SWE 默认使用校准模型与固定低档。仅新工作台作答可显式选择 `--runtime-policy`，复用上述规划、角色和意图分类的选模配置。未指定模型时沿用校准模型。App Server 握手核对模型和显式档位，保留评测副本、网络与工具隔离。该模式不能与继续作答、分叉或代码梳理组合。

最终输入拼装后，仅向调用方本次提供的 `jobpilot_metrics` 字典回填模型、本轮下发的档位和提示词字符数（不含单独传递的输出结构）。模型为 `None` 表示沿用 CLI 默认模型。该字典不保存输入正文。

开启标准工具时，角色先独立核对已有资料。证据充分就直接推进，只有必要证据缺失、截断、过期或矛盾时才合并补查。项目经理评估影响，开发者在修改前核实原文和依赖。测试和审查只把快照变动摘要用于定位，仍须独立核对 Git 差异及未跟踪测试。测试工程师实际运行用例，审查员保持只读。写入角色仍需核对最终差异和文件状态。标准工具通道在 [App Server 会话](swe_driver.py) 内配对原生修改事件及沙箱回执，将[验证证据](../tools/execution_evidence.py)交给本次调用的编排器。LangChain 回调无法单独证明 CLI 已签收某条结果，不能用模型答复补齐缺失回执。

普通、分叉和独占定位角色通过 [LangChain 消息组装](codex_model.py)共享补读提示。本角色本轮已核实且未变的证据可以复用。开发改动后先看差异和验证结果。必要的独立读取可按当前坐标合入 `read_batch`，每批至多八项。分页按 `next_reads` 编号单传。Gemma 省略且无编号时，仅在缺失原文影响核验时同参重查。独立测试和只读审查仍须核对带状态的差异，审查逐个单传未跟踪文件核实全文。

在 `functions.exec` 中，单次调用用 `text(await …)`，独立读查用 `text(await Promise.all([…]))`。较长输出按外层限额分批。只等待工具可能让下一次模型请求缺少正文，批次中只输出一项也会漏掉其他项。LangChain 批处理不能替角色判断 CLI 的当前证据缺口或单传规则，沿用工具宿主核验权限和回执。[角色输入回归](../../tests/test_development.py)核对最终提示，[本机回环测试](../../tests/test_swe_cache.py)用合成文件的首尾标记核实普通会话和预热分叉的下一次请求。

[会话适配器](swe_driver.py)按调用逐项转发沙箱复核后的回执。CLI 完成事件可核对调用身份、执行证据和续读编号，无法证明模型收到正文。LangChain 的工具回调同样看不到 CLI 内部的模型请求。因此缓存命中和混合批次均保留本次授权结果及原有截断、脱敏与续读信息。见[缓存命中和文件变更回归](../../tests/test_swe_driver.py)。

已知实现并需要查调用方时，优先一次 `inspect_code`。只需查单个 Python 标识符时，先用 `search_code(symbol=true)` 获取定义、引用和测试线索。字面检索可按完整标识符匹配，或逐对指定检索词与范围，按需取邻行。复用 LangChain 的 `SystemMessage` 和 `get_buffer_string` 组装输入。`Runnable.batch` 无法合并模型已发出的多个工具请求，因此在发出前提示角色选择[组合工具](../tools/README.md#标准工具)。[离线回归](../../tests/test_development.py)核对指令与角色范围，实际调用次数以评测为准。

[本机摘要](local_summary.py)只用于上下文压缩。[只读裁判](codex_judge.py)用于经确认的[答题评审](../monitor/README.md#codex-评审)和[通用训练样本构造](../knowledge/dataset_generator.py)，不取得开发角色的权限。两者均使用临时目录、只读沙箱、禁用工具和独立输出约束。生成候选仅发送固定技术分类及聚合数量，复用 LangChain 的 PromptTemplate、RunnableLambda 和现有候选选择模板。通用结构化解析器无法判断引文能否唯一定位到本题候选或旧版文件是否被更改，宿主据此重建编号和消息并拒绝不符项。见[生成器回归](../../tests/test_dataset_generator.py)。

本机 `codex-cli 0.179.0-alpha.5.1` 的 `app-server generate-json-schema --experimental` 中，`thread/compact/start` 只接收线程编号，`thread/revert` 回退到指定轮次前，未见运行中按条替换已签收工具正文的接口。调用前的 LangChain 消息裁剪也无法更新 CLI 内部历史。因此在[发送新回执前](../tools/README.md#检索命中后自动阅读)消除重复，不回退会话或改写已签收证据。

预热分支将通用搜读补缺和结构化回执收尾提示置于共享前缀。父会话只确认资料，角色权限、具体回执契约及任务材料留在各自调用。意图分类继续在预热之前独立执行。复用 LangChain 提示模板、结构化输出、回调及[按模型和模式缓存的 Pydantic 契约](../workflow/intent/output_schema.py)，只压缩指令和说明文字。模板不决定宿主的权限和会话边界。见[前缀隔离与回执测试](../../tests/test_development.py)。

[CLI 会话](swe_driver.py)只在工具完成状态成功、调用身份匹配且返回内容与实际排队结果完全相同时，将本角色签发的编号记为已确认。同一编号只计一次。该值无法证明模型使用了编号。复用现有 Codex 动态工具完成事件，LangChain 的消息回调不提供 CLI 工具原样回执。见[模拟回执测试](../../tests/test_swe_driver.py)。

## SWE 代码定位

[Codex 模型入口](codex_model.py)在获准写入的评测开发调用返回后，核对请求、角色、阶段与未摘要的最终提示中完整的[冻结经验](../knowledge/trial.py)。仅核实送达，不记录提示原文，不改变定位权限。

仅显式启用 `--code-map` 时，[单次定位](fork_warmup.py)在公共预热前使用独立、临时、只读的 Codex 会话。沿用评测入口的 MCP 空配置和工具限制，禁用 shell、看图和外部浏览器，不注册工作台工具。只接受消息和推理，出现工具事件、监测中断、错误或无法核实单次用量时停止。评测临时目录中独占创建的子目录阻止重复提交，随本题清理。

复用 [App Server 会话](swe_driver.py)、`run_confirmation` 和 Pydantic 输出契约。LangChain 的 `with_structured_output` 无法核实临时线程、工具事件和 CLI 用量。输入只计入本次 `warmup` 的参考资料字符，契约单独计数，全程计入本次消耗。定位输入和答复不传给公共父线程。见[隔离及本机回环测试](../../tests/test_swe_cache.py)。

## 本机 Gemma 客户端

[授权的日常辅助决策](../knowledge/README.md#gemma-按需引用)在宿主筛选经验。复用现有隔离进度，仅将固定的一条提示交给 [Gemma 客户端](gemma_client.py)。发起调用前按完整系统消息、用户消息的 UTF-8 字节、原输出额度和 256 的模板余量核对窗口，历史按实际 XML 转义后校验。提示只前置到系统消息，保留候选和输出约束。LangChain 的调用回调本身不提供来源权限、阶段或窗口余量，沿用宿主边界并在最终输入确定后采集。

[GP-001](../evaluation/README.md#gp-001-双模型评测) 和 [GP-002](../evaluation/README.md#gp-002-工作台评测) 复用 `AgentModel`、`invoke_turn`、LangChain 的消息和模型生命周期、Ollama 原生 JSON Schema、用量校验、取消和监测。这两题由评测适配器提供阶段契约和受限工具。完整交接与差异按 UTF-8 字节保守计入窗口，评测窗口取 `max(49152, development.gemma_num_ctx)`，测试数据设计最多输出 4096 Token，其他角色轮次使用原有上限。日常调用不变。

[Gemma 客户端](gemma_client.py)和[检索辅助](query_features.py)共用 `open_gemma_client`。它在进程内按冻结的 `LlmSettings` 加锁复用连接，最后一个使用者退出后释放。检索的 15 秒超时上限不改变角色的配置。复用 `LlmSettings.require_ollama` 及 [create_ollama](../../backend/llm/ollama_client.py) 的回环地址校验、无代理、禁重定向与连接池清理。只接受本机 Gemma，拒绝云模型和调试输出。

角色使用 `invoke_gemma`。在独立上下文内关闭跟踪和外层回调，复用 LangChain 的 `BaseChatModel.invoke` 和 ChatOllama 的 `format` 参数，关闭流式输出与思考，不绑定原生工具，不重试。通用结构化输出解析器可能补齐截断的 JSON，无法核实实际模型、停止原因和用量。角色检查 `AIMessage` 的完整文本、工具调用、`usage_metadata` 与 Ollama 上报值的一致性和限额，再由调用方按角色契约解析。检索仍先统计已知用量，缺测时保留未知。见[本机客户端测试](../../tests/test_gemma_client.py)和[提词回归](../../tests/test_query_features.py)。

## 检索辅助

[角色选材](query_features.py)沿用已有的可选 `record_tokens` 回调，便于[专项评测](../evaluation/README.md#gemma-选材专项)累计实际返回的用量。未报告的调用不推算，选择和校验规则不变。

每次代码检索新建一个 [GemmaSession](gemma.py)。它只保存本次计数。模型客户端沿用现有的本机连接管理、上下文预算、最长 15 秒超时与追踪隔离。

- `keywords(task)` 复用 `extract_features`，将文档提词切换为代码检索提示词。允许返回 0 至 8 个中英文词或代码标识符，可补充英文词根。按大小写不敏感去重。包含路径、命令或格式非法的词时拒绝该次结果。
- `select(task, cards)` 复用 `select_candidates`，从 1 至 8 份已授权的符号描述中选择最多 3 个互异编号，编号从 1 开始。空元组表示模型未选中。两种调用均用 LangChain `ChatPromptTemplate`、`BaseChatModel.invoke` 和 Pydantic 严格校验完整数组，失败抛出 `ValueError` 或 `RuntimeError`，不自动重试。
- 全库普通主定义筛选使用 `select(task, cards, for_definitions=True)`。通用筛选关注值得核实的相关项，不能区分一个职责的多个步骤和多个独立目标。专用 LangChain 系统提示要求同时核对业务对象和操作，按独立目标选择，证据不足可空选。任务原话与候选作为 JSON 资料传入。沿用相同的编号约束、输入预算、客户端、计量和错误处理。主定义任务中限定名唯一匹配一张候选卡时使用点名提示，保留单选、多选、空选和失败语义。相同限定名跨文件重复时沿用原主定义提示，同名建议仍走通用提示。
- [长搜索](../tools/search_delivery.py)按文件职责选择保留正文的最小集合。明确的并列实现优先用原通用提示保留相关项。LangChain 的 ChatPromptTemplate 与 ChatOllama 负责消息和调用，无法代替宿主区分搜索、主定义和交接用途。三个用途互斥，沿用 Pydantic 严格校验和同一调用预算。职责提示不含评分依据或源码正文，不能授权读取新文件。见[提示隔离测试](../tests/test_gemma.py)。
- `calls` 统计方法调用尝试，含校验失败。`failures` 统计抛出异常的次数。`tokens` 只累计已报告的输入和输出之和，包含无效答复。优先用 LangChain `AIMessage.usage_metadata`，缺少有效计数对时才读 Ollama `response_metadata`，不重复计量。未收到任何完整计数对时为 `None`，部分上报时只代表已知用量。沿用禁用外层回调的边界，只传出计数。

调用方核实输出与任务的关联。检索词仅用于已授权范围内的匹配，模型不能决定权限、启动工具或修改任务状态。见[模拟测试](../tests/test_gemma.py)和[客户端隔离测试](../../tests/test_query_features.py)。

[阶段指令](role_contract.py)按角色和实际授权选择。独测和审查只从当前材料的 `development[].id` 引用缺陷编号，单独测试没有开发交接。材料来源复用 LangChain 的调用配置与 XML 消息序列化，权限仍由宿主的角色、阶段及工具注册表校验。标准工具能执行 Python 验证时不再附加通用命令等待示例。

当前调用有定位、调用关系、变更路径、差异区间或独测记录时才附相应字段读法。保留的冲突说明来自规划阶段。授权、独立验证和差异核查不依赖字段是否出现。LangChain 消息裁剪无法判断哪些说明适用，沿用角色契约和[调用级配置](../agents/role_agents.py)，见[缺失和跨角色回归](../../tests/test_development.py)。

[变动预读](role_reads.py)沿用当前任务的标准工具和已核验缓存。预算不足以容纳来源说明时不调用工具。审查员在读取状态后独立核实未跟踪文件，不提前重复预读该文件全文。测试角色仍按授权获取变动和新增测试，保留独立实测。

[日常开发遇错参考](../knowledge/README.md#codex-主动检索)仅在显式开启 Codex 检索的开发调用中使用。复用工具失败白名单和原始沙箱证据，在发送前附加独立的 reference 字段。按调用编号核实 CLI 返回的完整单块、失败状态和原文，匹配后才向证据层交回原始块。缺失或改写时不确认。LangChain 回调不能核验动态工具的双向协议。
