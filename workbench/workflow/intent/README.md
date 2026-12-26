# 意图识别与角色路由

[角色分派](role_dispatch.py)仅在实际执行的测试、审查阶段从 `TaskState.development_evidence` 取各开发项最近一次通过的工具凭据。通过现有 `collect_evidence` 在同请求、同角色绑定工具前交给[首轮资料调度](../../models/role_reads.py)一次。模型交接、历史、外部字典、规划阶段都不能签发读取计划。只把本轮重新核实的正文交给角色，独立测试不接收开发自检结论。LangChain 消息本身不证明凭据来源。

调用方可用 `execution_roles` 进一步限制本次可执行角色。它只收窄已有授权。匹配到任一不支持的执行角色时，在规划和角色调用前拒绝整次执行。只读讨论和草稿仍按原注册表匹配。

本模块根据本轮原话和调用方提供的历史消息选择开发角色。只有候选角色和能力全部符合[注册表](../../agents/role_prompts.py)时才分配任务。找不到合适角色时直接回复“暂时找不到能处理这项需求的 Agent。”项目经理只处理职责范围内的需求。

## 调用方式

在项目根目录运行 `uv sync --locked`。下面的示例使用 LangChain 模拟模型，依次提供识别结果、角色答复和未匹配结果，用来验证分派逻辑。

```python
import json

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.workflow.intent import get_router

decision = {
    "intent": "discussion",
    "summary": "讨论任务查询接口的分页设计",
    "targets": [{"role": "backend_developer", "capability": "backend", "optional": false}],
    "question": None,
}
unsupported = {"intent": "unsupported", "summary": "设计品牌图标", "targets": [], "question": None}
model = FakeListChatModel(
    responses=[json.dumps(decision), "建议采用游标分页。", json.dumps(unsupported)]
)
router = get_router(model)
print(router.route("只讨论任务查询接口的分页设计").message)
print(router.route("请设计一个品牌 Logo").message)
```

实际调用时，传入支持结构化输出或能按要求返回 JSON 的 LangChain 聊天模型。进程内 `get_router(model)` 复用首次绑定的模型。使用 `router.route(text, history=..., context=..., role_models=...)` 可为本次请求指定以下参数。

- `history` 接受与本次请求相关的 `HumanMessage` 和 `AIMessage` 序列。调用方负责选择历史，路由器不保存会话。只有历史能明确解释“按刚才的方案做”时才应继续匹配。
- `context` 使用 [ProjectContext](../../agents/README.md#按任务选择项目资料) 指定目标项目和模块。识别只使用角色简介、原话及历史。选中的角色按自己的规则读取项目资料，收到用户原话，不把模型生成的摘要当作新的授权或任务。
- 默认由同一模型识别并回答，因此该模型须获准接收项目资料。若识别模型只用于分类，必须显式传入 `role_models`，例如 `{Role.BACKEND_DEVELOPER: backend_model}`。所有匹配角色都须有对应模型，其中每个模型对象须与该角色已绑定的实例一致。配置不完整时不会改用识别模型。
- 实际执行使用[开发入口](../README.md)。通用路由默认 `allow_execution=False`。可信宿主只有在本次请求已获授权，且明确提供能处理执行回执的 `role_models` 时才可启用。所有目标角色都必须在注册表中允许执行。通过 LangChain 的 `configurable` 传递分类开始时的请求编号，只有 `execution` 请求向对应角色传递本次执行标识。分派执行前核对本轮开发日志，缺失时不调用角色。角色返回后发现监测中断则停止后续执行。

## 分类上下文与预算

[开发入口](../README.md#可信会话与续接)启用 `development.context.enabled` 后，按宿主核实的会话提供已完成问答和本次显式上文。缺少可信标识时只用本次附带的上文。恢复时保留原请求的历史边界和已确认的澄清。已有分类决定的任务按原规则恢复，不重新分类。

[识别链](intent_recognition.py)用 `MessagesPlaceholder` 保留历史顺序和消息编号，不按条数截断。本轮原话始终单独放在末条用户消息。langchain-core 1.9.5 的 `with_listeners` 合并配置时会再读取外层链的配置，因此 `recognize_intent` 通过 `set_config_context` 只传本轮请求编号，保留识别链自身的日志监听器。历史、摘要和外层执行标识都不能授予权限。即使分类返回 `execution`，仍须通过本轮宿主授权和角色校验。

模型未实现 `with_structured_output` 时，`ChatPromptTemplate` 在系统消息末尾附加 `INTENT_FORMAT_SUFFIX`，包含 `render_output_schema` 生成的完整分类契约。仅当评测适配器提供更窄的同一契约时，可按整个后缀精确匹配后替换，保留其他指令、历史和用户原话。普通模型仍按原契约解析，见[分类回归](../../../tests/test_intent_router.py)。

[开发模型适配器](../../context/README.md#调用前上下文压缩)在发送前估算完整输入，包括 CLI 前缀、分类指令、角色清单、输出格式说明、历史及 XML 转义。普通策略严格超预算时核对历史，[强制选材](../../models/README.md#强制选材)在预算内也核对可信历史。按来源复用合格摘要或生成新版本。摘要仅作助手参考消息。超预算又没有可信会话、必保原文超预算、摘要生成或存储失败时返回 `error`，停止后续调用，不改发超预算原文。关闭配置时仍沿用本次显式上文和原有分类提示。直接传入其他 LangChain 模型的通用路由不自动接入开发库或 CLI 预算。

确认分类模型已用摘要返回非空答复后，[会话库](../../context/README.md#上下文存储与追溯)才登记使用。按 `usages_for_request(request_id)` 查找 `classifier/intent`，再由 `summaries_for_call(call_id)` 和 `messages_for_summary(summary_id)` 回查版本与来源。反向使用 `usages_for_summary(summary_id)`。分类结果未通过解析或执行授权校验时，已确认的调用记录仍保留。仅生成摘要、未发出分类或结果未知时不登记分类使用。

## 结果与边界

[RouteResult](intent_router.py) 的 `message` 可直接展示。`roles` 是通过核验的候选角色，不能作为实际调用或执行证明。成功时 `summary` 保存模型对需求的简述，`intent` 区分讨论 `discussion`、草案 `draft` 和执行 `execution`。[开发入口](../README.md)负责附上日志关联编号 `request_id` 和本机监测链接 `monitor_url`，直接调用通用路由器时这两个字段为空。

| status | 处理方式 |
| --- | --- |
| `routed` | 普通路由按首次出现顺序去重。开发请求要求全部开发项完成、独立测试通过、只读审查通过，仍待入口核验 |
| `clarify` | 输入为空、分类或需求待澄清、等待授权或三轮修复后等待人工介入。暂停后不启动后续角色 |
| `unsupported` | 任务超出职责、没有目标、角色不存在或能力不符时返回固定提示。多角色中有一项不符也不分派 |
| `unavailable` | 缺少指定模型、授权不足、开发入口关闭或角色报告执行受阻 |
| `error` | 识别或调用失败、执行失败或回执无效。不会改派或自动重试，先前角色可能已执行部分操作 |

[开发模型适配器](../../context/README.md#最终输入与摘要使用记录)在发送前拒绝输入时，`ModelInputError` 只传递宿主的固定说明，例如强制保留原文已超预算。未确认的调用与已知调用失败分开处理。任务已进入待核实时分别保留 `unknown_result` 或 `agent_error`，监测中断单独标记。会话存储故障交给开发入口处理。所有这些情况都停止后续调用，模型原文和外部错误不作为错误说明返回。

## 自动开发流程

[分类提示](intent_recognition.py)复用 LangChain 的 `ChatPromptTemplate.partial`，按角色注册表的 `can_execute` 列出执行候选。开发后独测、审查属于宿主流程，分类时只选本轮所需开发角色。单独运行测试只选测试工程师，单独只读审查按讨论处理。结构化输出负责约束格式，无法核实本轮授权与角色权限。[路由](intent_router.py)仍逐项验证原始候选，混入只读角色时整单停止，不过滤后继续。开发还须核实审查员的注册、审查能力和只读属性。见[角色回归](../../../tests/test_intent_router.py)和[入口权限回归](../../../tests/test_development.py)。

前端或后端执行请求始终进入编排，包括纯文本入口。`match_roles` 先验证原始候选，再按注册表补齐唯一的测试工程师，统一核对执行权限、角色模型和请求追踪。项目经理和审查员只读。[对话入口](../README.md#对话自动开发)的 `plan_execution=True` 还为单独测试请求生成计划。此参数不授予执行权。角色和模型单例中均不保存文档、任务编号或执行状态。

1. [项目经理](../../agents/prompts/project_manager.py)只读生成 [RequirementAnalysis](work_plan.py)。`goal` 和 `scope` 区分目标、范围、排除项及必须保留的行为。`reverse`、`counterexample`、`conflict`、`feasibility` 记录验证依据。只有 `verdict=ready`、依据完整、[验收案例](#需求验收案例)有效且 `questions` 为空才拆分。`clarify` 或 `blocked` 必须列明问题，分别返回 `clarify` 或 `unavailable`。
2. 新请求只含一个不可分交付物，且能在同一授权、环境下一次独立验收时，项目经理可用 `single_delivery` 建议开发角色与优先级。文档定稿后，宿主仅在核准范围允许由该开发角色与测试工程师完成时，用完整目标和验收条件建立开发项及依赖它的独立测试项。提示中重复的验收全文以 `acceptance_ref` 指向 `document.acceptance`。建议不写入文档，不授予权限。没有单项建议时必须填写 `single_delivery=null`。分阶段任务、角色不匹配和澄清后的只读规划均由项目经理另行拆分。两条路径均复用 [TaskBreakdown](work_plan.py) 的校验和调度。LangChain 继续负责角色调用，授权角色匹配与生成依赖由宿主执行。每项只接受 `title`、`role`、`priority`、`dependsOn`、`acceptance` 和 `case_ids`。任务数为 1 至 16，同角色标题不得重复。计划必须覆盖必需角色，禁止添加候选之外的角色，不能把只读角色转为写入。
3. 编号从 1 起对应原数组位置。前置编号须为不重复的整数，拒绝缺失、自依赖及环。复用标准库 `graphlib.TopologicalSorter` 释放就绪项，用 `heapq` 每步先选 P0、P1、P2，同级按原编号。计划校验拒绝缺失测试、测试未依赖全部开发项或出现其他角色的情况。`matches_roles` 只核对授权角色。恢复时重新检查计划顺序，避免把已有回执绑定到其他任务。
4. [执行编排](plan_execution.py)按计划调用。任一测试未通过都不启动审查。测试全部通过后，审查员只读核对改动。每次通过只代表收到合规回执，入口还须核查实际产物和证据。`reuse_reviews` 按角色汇总所有轮次，完整回执只交给可信调用方，监测使用[脱敏进度](development_flow.py)。

宿主确认待开工项缺少签收能力时，已获执行授权且授权未绑定人工确认计划版本的受管日常任务，可在原请求内进行一次[计划返工](plan_execution.py)。宿主先保存原计划、受影响项及已有签收前缀，再让项目经理沿用只读拆分调用提出替代计划。验收文档、案例覆盖和已授权角色范围不变，已完成任务的编号、顺序、工作与指派须完全一致。新计划仍须通过待开工能力检查。宿主仅接续剩余项，独立测试与只读审查仍需完成。方案无效、没有可用授权角色或已用完该次机会时，保留已核实回执并停止。普通受阻、运行异常、结果未知和监测中断继续按原规则处理。计划返工与代码缺陷返修的计数独立。

在已获执行授权且未绑定人工确认版本的受管日常开发中，首次初始拆分已通过结构校验，若原授权角色、案例覆盖或文档定位仍不合规，宿主可请项目经理在同一请求内只读修订一次。宿主先保存已拒绝的调用记录，仅回传校验缺口和原文档的可信约束。新方案沿用原计划校验，未通过时停止。回执格式无效、调用中断或结果未知时不触发修订。

### 项目经理分派

共享的 [CodeLocation](execution_report.py) 沿用原校验顺序和限制，以 Pydantic 自定义错误区分 `location_range`（缺起始行或倒序）、`location_path`（仓库路径）、`location_symbol`（标识符）和 `location_interface`（空白或不可打印的接口说明）。普通字段错误仍按原路径报告，例如接口占位词先被 `Evidence` 拒绝。LangChain 回调无法区分校验器内的分支，诊断只读取错误类别和位置。无效定位导致整份回执停止，不删除或重排条目。

需求分析、文档定稿和任务拆分的 Pydantic 校验失败时，入口和日志可展示首项脱敏诊断。复用 `ValidationError.errors` 和 Pydantic Core 的 `PydanticCustomError`，后者用于区分验收覆盖不足和条件重复，避免解析异常正文。模型调用、存储等环节的异常不推断为回执字段错误。无效回执仍在原任务停止，不重试、不改派。

离线回归用 `uv run --locked pytest tests/test_development.py tests/test_dispatch_context.py tests/test_dispatch_monitor.py tests/test_reasoning_config.py workbench/tests/test_retriever.py -k "not swe and not evaluation"`。模拟角色绑定、档位与位置选择、契约模式隔离、监测中断和检索回退。

[角色调度](role_dispatch.py)按请求管理角色绑定和回执。路由器仍提前核对全部候选的能力和模型配置。可选开发角色只在计划选中后绑定，执行首项前核对所有选中角色。未选中的候选不会创建 Agent。单项和多项计划共用确认步骤，恢复直接使用原计划。

角色调用前先把当前版本标为未确认。正常返回、回执无效和追溯中断都将当次可核实的计量与处理结果一并保存。角色使用临时 Codex 会话，业务续接以原请求中的计划及已签收回执为准。历史原生凭据仍可读取，监测接口只返回运行统计。复用 LangChain Core 的 `RunnableLambda` 和 `set_config_context` 执行角色调用及隔离本轮权限。回调无法替代任务库的版本检查和取消处理。只对固定 Pydantic 契约用标准库 `lru_cache` 按模型类和生成模式复用 [JSON 结构](output_schema.py)，不缓存角色输入或答复。

识别阶段的 `targets[].optional` 仅用于范围明确、参与必要性待核实的开发角色，缺省为必需。同一角色重复出现时必需优先。项目经理从核准候选中选择，只有带[调度方案](dispatch.py)的计划可省去可选开发角色，必须保留至少一个开发角色及全部验收要求。仅测试的请求不得增加开发人员。恢复和交付复用同一校验。

- 单项建议在 `single_delivery.dispatch` 返回方案，开发、独立测试、只读审查编号依次为 1、2、0。另行拆分时方案放在 `tasks` 同级，按原数组编号逐项安排，有开发时另给审查编号 0。模型返回与持久化计划共用 Pydantic 必填字段。调度方案和角色的 `optional` 标志不可省略。任务状态须有 `dispatch_runs` 数组，尚未派发时为空。缺失字段拒绝加载，不补默认值。
- 项目经理分别评估难度 L1 至 L4、风险和必要人数，在 `reason` 说明依据。单项用 `single`，多项按依赖建议 `serial` 或 `parallel`。并行建议须有可独立调度项。当前执行器共用工作区且按回执前缀恢复，按依赖串行调用。LangChain 的 `RunnableParallel` 不隔离写入，也不保证原子保存各分支的回执。
- 每项 `effort` 按局部难度建议 low、medium、high 或 xhigh，风险设下限。确认缺陷后只按本开发项被指向的批次逐级提升。最终按[本机配置](../../../backend/config/README.md#开发专用-codex)封顶并选模型。日常工作台的五个 Codex 角色统一使用 `medium`。建议变化不会触发重试、修改授权或重置修复计数。
- `locations` 引用项目经理提供的最多三处定位，从 1 起，空数组沿用全部。新文档中的引用越界时拒绝计划。保留完整验收和可见的最新交接。按请求复用核实过的[只读结果](../../tools/README.md)，源文件变更后重新核对。
- 复用 LangChain 的 `set_config_context`、`BaseChatModel` 和生命周期回调。调用返回时将宿主下发的模型、档位、输入字符数及搜读复用计数随本步快照写入 `dispatch_runs`。规划和审查的 `task_id` 为 `null`，其他调用指向计划中的正整数编号。仅与同项上次实际下发档位比较确认升级。缺测保持空值，分工理由不写进开发日志。
- 每次分派由宿主生成[调用编号](../../logger/README.md#查看一次调用) `agent_call_id`，随阶段快照保存，同任务内不得重复。LangChain 回调不掌握回执归属。[任务状态](task_state.py)复用证据核对顺序，仅当非规划调用与已保存回执逐项匹配时关联。旧记录缺号不补写，编号不授予权限或证明执行成功。见[多轮回归](../../../tests/test_development.py)。
- LangChain 回调无法判断沙箱复核结果。角色调用前后从[只读缓存](../../tools/tool_cache.py)取差量，有活动时才在本步快照内保存 `read_stats`。全命中数须等于 `reused_reads`，再加部分命中、首次触达、内容变化、覆盖不足和失败数，合计须等于 `eligible_reads`。共享解析等辅助计数单独记录。旧快照无需补写，监测接口只返回原有两项搜读计数。

### 需求验收案例

新分析的 `acceptance` 是案例数组。每项给出 `kind`、触发条件 `when` 和可观察结果 `expected`。定稿至少包含正常路径 `normal`，并覆盖边界 `boundary` 或失败 `failure` 中的至少一种。相同条件合并预期，避免用重复场景充数。有待澄清的问题或阻塞时允许空数组。模型应检查等价表述、反向意图和适用的失败路径，结构校验无法证明语义覆盖。

沿用 LangChain 角色和阶段配置。用 Pydantic 严格解析完整 JSON，案例复用 `Evidence` 的占位符校验。`to_document()` 将案例按顺序编号并写入 `RequirementDocument.acceptance`。每个文档字段仍限 1024 字符，验收按含编号和换行的全文计，超限或格式错误时在拆分前停止，不截断或重试。任务库、人工确认和后续角色沿用同一份文本。已有就绪文档恢复时不重新分析。

定稿在请求自己的 [TaskState](task_state.py) 中保存结构化案例和编号文本，交接只发一份编号文本。开发组与测试组各自覆盖全部编号。单项交付和 GP 的固定两项计划由宿主关联全部编号，多项拆分由项目经理逐项关联。旧快照未保留案例边界时不从正文推断编号。返修缺陷的 `case_ids` 只能选原开发项覆盖的编号，`locations` 可附最多三处定位。空数组表示没有具体引用。

日常受管开发的项目经理用 `requires_preflight` 标识须在生产修改前验证旧行为的案例。需要构建后的桌面浏览器操作等现场凭据时，用 `verification_phase=host_delivery` 标识由入口宿主验收。新分析若对同一案例同时标记交付现场验收和开工签收，定稿按明确的交付时序纠正冲突，保留案例编号、条件、结果及开发和独测的覆盖要求。缺省时序、已定稿记录及评测沿用原规则。拆分材料提供 `host_delivery_case_ids`，返工另提供确切的 `preflight_case_ids` 供角色核对归属。入口在确认交付前完成现场验收，开发自检、独立测试和只读审查仍须通过。

### 角色输入与验证证据

获准执行的日常工作台开发若须在改动前核实沙箱、运行身份、权限或测试夹具影响的旧行为，项目经理只读核实实际验证入口、必要前置和夹具定位，写入现有可行性说明与验收条件。开发角色在首个业务实现补丁前先用同一验证入口跑一个已授权的最小用例。缺少用例时可先补测试或夹具。既有用例通过或新回归命中预期的旧行为断言，才说明已进入业务路径。权限、夹具、工具异常或结果未定位时先报告具体缺口。只有全量入口而未获相应授权时，报告最小用例无法验证。

开工检查与最终自检分开。开发在现有回执中写明用例、实际结果及可核实位置，完成后仍须按本轮范围执行自检。独立测试与只读审查沿用原门槛。这里复用角色契约、验收案例和已有验证工具，由角色按指令执行并留证。

[角色分派](role_dispatch.py)沿用调用编号和执行回执校验。仅在 [JP 评测检索](../../knowledge/trial.py)确认送达且开发回执有效完成后，识别 message 末尾唯一、与本次条目匹配的可选采纳声明。无声明保持未知，不改变测试和审查职责。

执行或审查回执被拒时，[回执校验](role_dispatch.py)按原有校验顺序标记首个失败环节。Pydantic 校验对应回执格式或字段，原计划检查对应缺陷归属，开发回执的自检和根因要求对应返修依据，标准工具证据由宿主独立核对。现有停止状态与返修计数规则继续生效。LangChain 调用回调只观察角色答复，宿主负责区分回执与实际工具凭据。查看[固定诊断标签](../../logger/README.md#查看一次调用)。

后端开发若在组合验证中遇到已核实的 Ruff 或 mypy 代码错误，须在同轮内修补对应文件并按[原范围完整复验](../../tools/README.md#角色执行证据)。仅运行 `run_tests` 无法清除此项失败。该规则不增加角色调用或返修轮次。

[角色调度](role_dispatch.py)每次独立进入[续读会话](../../tools/continuation.py)，跨角色只复用经核实的读取结果。角色回执可附 `read_recovery` 聚合计数，不传续读编号、摘要或代码。沿用原 Pydantic 回执和 LangChain 调用，调用回调无法核对沙箱选择器和缺失行区间。意图识别仅压缩提示，分类器不得借历史消息增加本轮授权。

[角色调用](role_dispatch.py)在已有的搜读计数旁记录调度内 [工具计时](../../tools/tool_cache.py) 的前后差值。仅在有可核实增量时与该角色回执原子保存，不把上一角色或已归档修复的耗时算入本轮。LangChain 链计时不能区分只读沙箱与分步验证。监测台仅展示[脱敏统计](../../monitor/backend/README.md#原任务人工决策)，见[快照测试](../../../tests/test_dispatch_monitor.py)。

[输入契约](role_inputs.py)按分析、拆分、开发、独立测试、审查、返修和单独测试区分材料。前后端复用相同的开发字段，实际角色必须匹配计划和授权。[编排器](role_dispatch.py)在调用前核对阶段、任务、依赖、验收编号及返修归属，拒绝额外字段。复用 LangChain `set_config_context` 隔离本轮调用，以 Pydantic 严格核验输入与输出。通用消息校验无法证明依赖和回执属于同一个任务版本。

Codex 标准工具通道的执行记录随 `dispatch_runs` 和回执原子保存。[宿主证据](../../tools/execution_evidence.py)只含计数、差异读取标记、测试文件、确认过的改动路径及差异定位。后端开发及涉及后端的独立测试须在最后一次修改或原生命令之后获得成功的 `run_tests` 或 `verify_python` 回执。只读审查须签收 `git_diff` 并核实可见改动的完整覆盖。旧审查记录仍可查阅，只有调用标记不能作为新审查或新增交付确认的覆盖依据。标准工具记录标注来源，缺失对应证据时拒绝加载。恢复旧任务只核对新通道生成的证据，不能给旧回执补写记录。报完成或确认缺陷时缺证据、签收不明均停止在未确认状态。独立测试可凭已签收的当前版本测试失败报告缺陷。审查即使退回缺陷也要先核对差异。文件名和通过数不证明用例覆盖，截断的差异需按文件补齐，单文件仍不完整时报告受阻。纯前端检查、未使用标准工具的通道和历史回执保留原验证方式，不伪造工具证据。

[开发交接](execution_report.py)的 `calls` 最多记录三个已核实的调用点。每项使用 `caller` 和 `callee` 引用同一份 `handoff.locations` 的序号，从 1 开始，`line` 指向调用方内的调用行。例如第二个位置在第 28 行调用第一个位置，写作 `{"caller":2,"callee":1,"line":28}`。无可靠线索填空数组。仅投递给直接依赖、独立测试和审查。引用不能跨开发项，修复后仅保留新交接，旧快照无此字段时不推断。与跨材料编号的补读提示分别处理。接收方须先核实授权和行号，调用点不能触发自动读文件或充当验收证据。复用 Pydantic 严格模型和 LangChain 的角色消息。通用输出解析器无法检查任务依赖、序号边界及快照版本。见[调用关系校验](../../../tests/test_work_plan.py)与[跨角色隔离](../../../tests/test_development.py)。

[交接投影](handoff.py)只在单个开发项内合并完全相同的定位，按首次出现顺序重排本项的调用端点编号。两端与调用行均相同的记录只传一次。项目经理为当前测试或审查选中的同路径同符号线索，类别唯一时把 `kind` 随最新开发定位传递，旧坐标与接口不覆盖新值。其他已选调用方、实现和用例保留在文档里。[补查提示](../../tools/tool_plan.py)按最终可见材料重新编号。复用冻结的 Pydantic 位置、严格输入校验与 LangChain `AIMessage`，`merge_message_runs` 无法维护交接内部的调用引用。原始任务、授权与工具调用均不变。

直接依赖、独立测试及审查可随 `changed_paths` 收到最多三项 `head_hunks`，例如 `backend/demo.py:8-12`。复用现有 `git_diff(include_status=true)` 完整回执，在本轮补丁与可见状态的交集内提取相对 HEAD 的新侧行区间，包含邻行和可能的原有修改。只用最新开发或修复回执，不从旧版本补缺。截断、遮盖、无签收或没有适用区间时省略。接收方重新核对当前源码和 Git 差异，定位不能授权或证明改动归属。LangChain 的消息合并无法验证补丁与沙箱回执，沿用 Pydantic 严格校验，不存储差异正文。见[签收回归](../../../tests/test_execution_evidence.py)和[返修交接](../../../tests/test_development.py)。

### 独立测试、只读审查与修复

关联 `requires_preflight` 案例的开发项以原任务回执顺序核对首次开发的开工签收。独测按案例验证当前可观察的业务结果。各独测通过后，入口在开始审查前另行核对[开工时序证据](../../tools/README.md#角色执行证据)。缺证据时保存原任务的 `preflight_unverified`，独测回执仍可核对，审查停止。返修凭据不能替代首轮签收，已有无标记计划继续沿用原契约。原编号恢复仍核对任务状态、版本、配置及本次授权。

新计划和保存后继续执行的计划在调用开发角色前核对待执行项的开工签收能力。当前开工签收依赖后端角色的托管测试。符合自动计划返工条件时，按[自动开发流程](#自动开发流程)核验修订方案后继续；否则以 `preflight_unsupported` 停止，保留计划与原编号。人工确认特定版本的计划受该次授权约束，发现能力冲突时立即停止。该条件只确认计划与工作台能力冲突，不能用于判断业务缺陷或已发生变更的结果。

[IndependentTestReport 和 ReviewReport](work_plan.py) 使用 `completed`、`defects`、`blocked`、`failed`。独立测试还须有布尔值 `passed`，仅实际测试全部通过时允许 `completed` 和 `passed=true`。测试通过或确认缺陷时必须提供 `reuse_review`。单独运行测试、开发和修复仍使用普通执行回执。审查员不运行测试或修改代码。

仅 `defects` 接受非空 `defects` 数组，每次最多 32 项。每项提供原开发子任务整数 `task_id`、问题 `problem` 和定位或复现依据 `evidence`，后两项各最多 1024 字。归属无效、混入测试编号或附加命令字段时整份拒绝。角色由宿主按原计划决定，禁止按回执新增操作范围。

日常开发的独立测试在实跑当前版本相关测试后，若已从源码核实本轮必验项缺少可执行用例或关键断言，且能定位原开发项和对应验收案例，按测试代码缺陷报告 `defects`、`passed=false`。回执列出原开发编号、案例编号、已核对的测试位置、具体遗漏与预期结果。即使已运行的测试全部通过，此类缺陷也沿用原编号及三轮返修、重测和审查流程。覆盖尚未核实、归属不明或缺少外部条件时沿用原停止规则。

[执行编排](plan_execution.py)复用原任务快照和角色消息，不增加模型调用。按接收角色限制材料，所有交接和缺陷均为待核实数据，不能授权或下达命令。

- 从[项目经理](../../agents/prompts/README.md#需求分析)的结构化 `locations` 取最多三条实现、调用方或用例线索。旧文档兼容 `feasibility` 尾部的单行号和行号区间，任一位置损坏时保留整组原文以免编号错位。按原编号选取后移入参考消息的 `document.locations`。按路径和符号去重，同一位置优先保留接收角色可见的最新开发交接。复用 Pydantic [CodeLocation](execution_report.py) 校验路径、符号及可选正整数行号，不据此访问文件、扩大检索或执行命令。LangChain 的消息合并无法判定角色依赖和定位版本，故在装配 `AIMessage` 前处理。见[格式及降级测试](../../../tests/test_work_plan.py)与[跨角色验证](../../../tests/test_development.py)。
- 开发、返修、测试和审查复用 `RequirementDocument.location_hints()` 分离定位后，仅在 `feasibility` 末尾移除独立整句“本轮仅完成只读需求核实，未生成补丁或运行测试。”及紧邻其前的独立整句“当前工作区状态无改动。”。按字段开头或前文句号判断边界。只有这段进度时，执行材料保留空字符串。单独的工作区说明、混合条件、未分离的定位和其他正文原样保留。规划与任务快照不变。LangChain 的 `trim_messages` 按消息预算裁剪，无法识别字段内的阶段进度，故在[投影](handoff.py)中用 `str.removesuffix` 精确匹配。
- 开发、修复、测试及审查的参考消息省去已核验的 `verdict=ready` 与空 `questions`。仅在 `conflict` 整段匹配无冲突占位或已知宿主规划状态时省略它。混合说明、用户限制和未知表述原样保留。`reverse` 仅在与目标、范围或验收逐字相同时省略。反例、独有论证、验收、原任务快照和人工确认内容不变。当标题与目标逐字相同且引用更短时，`title_ref` 指向同条消息的 `document.goal`。复用 Pydantic 的 `model_dump(exclude=...)` 和 LangChain 的 `AIMessage`。`trim_messages` 和 `merge_message_runs` 不能按任务字段判断等值引用。见[交接测试](../../../tests/test_work_plan.py)。
- 开发只接收直接依赖项最近一次已完成交接中的变化、自检摘要和代码位置。独立测试和审查接收各开发项的编号、标题、角色及验收条件，另接收最新 `locations` 和宿主确认的 `changed_paths`。两者均不附开发者的改动总结、自检结论、根因或复用记录。重复条件通过 `acceptance_ref` 引用文档、本测试项或已有开发项的验收原文。
- 只有审查接收当前轮的 `verification`。每条凭据以独立测试项 `id` 关联宿主签收结果。Python 保留 `verified_targets` 和 `tests_passed`，前端三步通过时提供 `frontend_passed=true`。混合测试项可同时提供两类。缺少有效签收时省略相应证据，返修前的凭据不补入新一轮。复用 `VerificationEvidence`、Pydantic 严格交接校验和 LangChain `AIMessage`，不传工具原文。审查仍需核对当前差异和用例覆盖。见[审查输入回归](../../../tests/test_development.py)。
- 在本次可见的 `dependencies` 内，逐字相同且引用更短的变化或自检摘要用 `change_ref`、`verification_ref` 指向首份原文。例如 `T2.verification` 指任务编号 2 的自检摘要。保留各自的编号与定位，不跨字段、请求或历史消息引用。LangChain 消息合并无法核验直接依赖和可见性，沿用原计划和 Pydantic 交接校验。[离线回归](../../../tests/test_work_plan.py)核对引用可还原和短字段不变。
- 仅在 [AIMessage 任务材料](handoff.py)里将已校验的位置写成 `item`（文件:符号，已知行号时追加 @行号），保留类别或接口约束，供接收角色选择后[合并核对](../../tools/README.md#标准工具)。原始回执、持久化与授权不变。LangChain 的通用消息序列化无法生成这类文件定位，故在材料发送前复用原有位置校验和版本选择。
- 复用原任务回执的调度顺序，按开发项编号取最后一次完成且自检通过的交接。修复后以新回执为准。没有定位时必须填写空数组，后续角色不沿用修复前的位置。宿主不会据此访问文件。接收角色按当前工作区和授权自行核实，线索失效时独立查找，保留全部验收。
- 修复完整接收本项当前缺陷及证据。另附同一请求同一开发项的 `repair_history`，记录过去轮次、问题及修复交接。每轮历史问题按原序保留总计不超过 1024 字的完整条目，`omitted` 标明省略数。历史证据及其他角色的答复不重复传入。

每批缺陷按原开发项归组并依原调度顺序处理。全部目标修复完成才计一轮，归档的旧测试不能放行，须重新执行全部测试再审查。测试与审查共享三轮，首次开发不计。第三轮验证通过仍可进入交付核验，仍有缺陷时保存最后一批证据，在原任务等待人工介入。运行异常、受阻、无效回执、监测中断或结果未知均停止，不以错误文字或工具退出码触发修复。

锁定的 LangChain 1.7.0 `ModelRetryMiddleware`、`ToolRetryMiddleware` 和 LangGraph 1.3.3 `RetryPolicy` 会重试失败调用，不能按已确认的代码缺陷退回原开发项。这里复用已有 LangChain 角色调用、生命周期监听器和 [TaskSession](../task_store.py) 条件写入，只补充回执约束、缺陷批次及调度。验证见[模拟开发流程](../../../tests/test_development.py)。

复用 LangChain Core 的 `ChatPromptTemplate`、`MessagesPlaceholder`、`RunnableLambda`、`configurable` 和生命周期监听器。CLI 模型未实现 `bind_tools`，无法直接使用 `BaseChatModel.with_structured_output`。沿用 Codex 输出结构和 Pydantic 完整 JSON 校验，避免宽松解析补齐截断答复。锁定版 `TodoListMiddleware` 的待办仅含内容与状态，`HumanInTheLoopMiddleware` 处理模型工具审批，两者均不能校验项目角色、依赖、回执和宿主授权。

### 原任务的暂停位置

开发入口按请求传入 [TaskRecorder](task_state.py)，通过[任务库](../README.md#原任务恢复)保存状态。通用路由默认无记录器。恢复时复用已经明确的执行意图，重新检查角色能力、权限、模型、监测和计划角色集合。文档就绪后无需重新生成。已完成项只恢复答复、复用依据和脱敏进度。`reports` 保存首次开发和当前有效的测试回执，`batches` 保存每批缺陷、旧测试及已完成的修复回执。`repair_rounds` 记录累计完成的轮数。批内恢复仅执行剩余修复，测试和审查也按已确认位置继续。计划缺少测试角色或无法确认独立测试通过时拒绝恢复。

每次调用前先提交待核实状态，收到完整合规的回执后才能推进。用 `DevelopmentFlow.restore` 一次发布恢复后的脱敏进度，避免把已完成步骤重新展示成运行中。日志不保存快照，也不参与判断哪些角色可跳过。存储失败、无效回执或监测中断均停止后续调用。

已收到答复但摘要使用记录写入失败时，按本步角色、阶段和计划复用 `read_report` 核验。合格回执与监测中断时一样保留在 `interrupted_report`，不计入完成项或修复轮次。无效回执只记录停止原因。此处沿用任务快照及版本检查，LangChain 的调用完成事件无法确认 SQLite 使用记录是否提交。

从[人工决策接口](../../monitor/backend/README.md#原任务人工决策)确认澄清时，入口以 `prepare_only=True` 和 `allow_execution=False` 继续未完成的只读规划。仅限原任务、有效监测及尚未拆分的计划。规划结束后在首次执行前暂停，确认具体计划再按原路由执行。候选角色与能力统一用 `match_roles` 核对。取消与后续角色占用同一版本竞争，取消生效后由 `TaskCancelledError` 终止调度，已开始步骤的有效回执仍留在任务库。

## 执行回执

[模型输出契约](output_schema.py)和任务快照各自校验。模型入口复用 Pydantic 的公共字段、约束与 JSON Schema，在确认本轮输出后提取持久记录声明的字段并重新核验。任务库按持久快照版本读取原记录。模型入口可独立新增或收紧输入字段，已有的 V1 任务继续按原持久格式及其证据规则读取。

取得[本轮全量授权](../README.md#标准工具)后，[分派器](role_dispatch.py)只为前端开发、对应返修和验收编号覆盖前端项的独测开放[前端验证工具](../../tools/README.md#监测台前端验证)。复用计划、请求上下文和 CLI 签收。调用后由宿主记录 `frontend_passed`，工具失败、签收不明或后续修改及原生命令使证据失效时不能报完成。前端成功不计作 Python 测试。历史和未调用记录省略该字段，不推断验证通过。模型不能填写或覆盖此字段。

执行模型按 [ExecutionReport](execution_report.py) 返回完整 JSON。`message` 说明实际改动、验证结果和未完成项。只有 `completed` 且复用及适用的自检记录通过校验才能继续下一角色。下例为虚构开发回执。

```json
{
  "status": "completed",
  "message": "已复用现有加载器，模拟文档用例通过。",
  "handoff": {
    "change": "按输入顺序逐篇返回文件，原有元数据字段保持不变。",
    "verification": "两篇模拟文件有序返回，空输入返回空序列，两个用例均通过。",
    "passed": true,
    "root_cause": null,
    "locations": [
      {"path": "src/loader.py", "symbol": "Loader.lazy_load", "line": 28, "end_line": 39, "interface": "lazy_load() -> Iterator[Document]"}
    ]
  },
  "reuse_review": {
    "checks": [
      {
        "source": "langchain",
        "interface": "langchain_core.document_loaders.BaseLoader.lazy_load",
        "decision": "reused",
        "reason": "已选加载器支持按需迭代文档，无需再次实现批量读取。",
        "verification": "模拟加载两篇文档，按顺序读取并核对了元数据。"
      }
    ],
    "langchain_not_applicable_reason": null
  }
}
```

- 前后端开发完成回执须有 `handoff`，写明行为或接口变化及自检对象、实际结果，`passed` 须为布尔值 `true`。首次开发的 `root_cause` 可为 `null`，修复完成必须写明根因。每个文本字段最多 512 字，禁止包含命令、凭据及原始输出。单独测试、受阻及失败可填 `handoff=null`。加载快照和接收回执共用开发自检与修复根因校验。自检是开发者陈述，独立测试和只读审查仍须通过。
- `handoff.locations` 最多列三处本开发项当前已核实的关键代码位置，无可靠位置填空数组。每条使用仓库相对路径 `path`（以 / 分隔，最多 160 字）、点分标识符 `symbol`（最多 96 字）、正整数起始行号 `line`、可空的结束行 `end_line`（不早于起始行）和单行接口约束 `interface`（最多 160 字）。行号和接口可填 `null`。禁止夹带命令、原文和结论。Pydantic 只核对格式与范围，无法证明位置真实或契约准确。
- `checks` 至少一项。每项写明来源、具体接口、取舍、理由和验证依据。来源可选 `langchain`（含相关集成）、`project`、`stdlib`、`dependency`。取舍可选 `reused`（直接复用）、`extended`（仅补缺口）、`rejected`（不采用）。后两者须说明接口与约束之间的差距。
- 只要核对过 LangChain 候选，即使未采用也列出该候选，`langchain_not_applicable_reason` 填 `null`。无对应场景时填写具体原因，并列出实际核对过的其他接口。仅运行测试可列出复用的测试入口及结果。
- `blocked` 和 `failed` 分别返回 `unavailable` 和 `error`，证据不全时 `reuse_review` 填 `null`。缺项、空白、常见占位符、矛盾的适用性说明及截断 JSON 均按无效回执处理，返回 `error`。上述异常均停止后续角色，不自动重试。
- `RouteResult.reuse_reviews` 按角色标识返回已校验的复用记录。中途失败保留此前的记录，讨论和草案返回空映射。记录只交给调用方核实，不进入日志或下一角色的提示词。程序检查字段与一致性，真实接口、取舍和验证结论仍由入口结合代码与测试核查。

## 实现说明

[意图识别](intent_recognition.py)通过 `ChatPromptTemplate` 和 `MessagesPlaceholder` 组织输入，优先使用 `with_structured_output`。锁定版 LangChain 的 `PydanticOutputParser.get_format_instructions` 固定附加通用示例和冗余标题。模型未实现原生接口时，直接用 [Pydantic 紧凑契约](output_schema.py) 的校验模式生成同一模型的约束，配合 `StrOutputParser` 和 `model_validate_json` 严格解析完整对象，避免截断数据被补全后错误分派。识别失败不会切换模型重试。

执行回执沿用 LangChain 角色调用和 Pydantic 校验。锁定版 `langchain-core` 的 `PydanticOutputParser.parse_result` 会经过允许补齐截断内容的 `parse_json_markdown`，执行结果必须以完整 JSON 为准，因此继续使用 `ExecutionReport.model_validate_json`。单独测试以 `StandaloneTestReport` 从同一 Pydantic 模型派生，生成契约和校验新回执时均使用该类型，只允许必填的 `handoff` 为 `null`，不再向模型提供开发交接、调用关系和代码定位对象。独立验收仍使用 `IndependentTestReport`，既有任务存储和判分逻辑保持不变。复用同一序列化器，额外校验完成状态与复用记录、候选来源与不适用理由的关系，无需额外模型调用。

[路由器](intent_router.py)在调用 [get_agent](../../agents/role_agents.py) 前逐项核对角色和能力。它能拒绝虚构标识和不匹配的组合，不能保证模型对每句话的语义判断正确。增加角色时按[角色注册说明](../../agents/README.md#角色注册)修改注册表即可，无需增加路由分支。
