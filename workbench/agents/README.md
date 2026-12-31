# 工作台 Agent

本目录维护 Pilot 的运行角色，以及原生项目经理、开发、测试和只读审查 Agent 的定义与回执契约。五个旧工作台角色已退役。

## 角色注册

`ROLE_REGISTRY` 只注册 Pilot。其余原生角色由[项目 Codex 配置](../../.codex/config.toml)按名加载。「Agent 管理」展示角色公开信息。宿主实际可用的角色以当前会话的启动验证为准。旧角色编号与能力标识用于核对历史记录。

## 主 Agent

宿主通过 [`run_pilot(text, task_id=...)`](../workflow/entry.py) 单独调用 Pilot。输入是本轮目标和已核实的阶段材料，返回包含 `task_id`、`action`、`reason` 的[决策建议](pilot.py)。调用沿用角色的 LangChain 提示模板、Codex 适配器和 Pydantic 输出校验。Codex 适配器使用 `:danger-full-access`，继续禁用 Shell 和外部操作工具。编号用于核对回执归属。结果未知、工具失败或执行中断应建议暂停并保留现有证据。

单独调用 Pilot 时返回决策建议。开发回执已签收后，可信桌面宿主可调用 [Pilot 验收工作流](../workflow/README.md#可信桌面验收编排)，统一由 LangGraph 编排固定检查和独立只读审查。普通意图路由、原任务恢复和独立评测沿用原有角色范围。

## Pilot 项目经理

[项目经理提示词](prompts/pilot-manager.md)由[同步命令](prompts/README.md#维护方式)写入 [pilot-manager.toml](pilot-manager.toml)。该配置还保存原生角色的能力限制。[PilotManagerReport](pilot_manager.py) 校验规划回执。[项目级 Codex 配置](../../.codex/config.toml) 将角色名 `pilot_manager` 注册到这份定义。

首次登记会冻结角色管理中的显式档位。宿主读取 [`get_task_agent_settings`](../workflow/agent_settings.py) 确认该角色是否使用显式档位。项目经理设置了档位时，使用 [`run_pilot_native_role`](../workflow/README.md#原生角色运行与计量) 的 `stage="manager"`，传入本轮 `dispatch` 并使用原样返回的回执。开发或测试角色设置了档位时，同一入口接收已认领的 `run`，按原阶段回调签收。独测和返修可由 `--pilot-workflow` 在原宿主会话内推进。默认档位沿用按名派发；显式档位由可信宿主核对实际子角色的模型、档位和身份。

范围明确、已获本轮修改授权的新开发任务先经过下列规划流程。使用 `Pilot 规划 ` 时，宿主只汇报规划和缺口。

1. 首次接受这项工作时，宿主为该次提交生成 `uuid4().hex`，将它与本聊天中的发起请求绑定并保留为 `submission_id`。只有明确的新工作生成新标识。补充、重复提交和结果未确认时沿用该标识，不能确认原标识时先核对原任务。调用 [`begin_pilot_planning(text, task_id=task_id, submission_id=submission_id)`](../workflow/entry.py)，其中 `task_id` 是拟分配的任务 UUID。仅首次调用返回同一编号和 `plan` 决策时继续委派。收到 `PilotSubmission` 重复提交回执时，用其中的原编号查状态，不再派发。只需查询时，调用 `find_pilot_submission(submission_id=submission_id)`。
2. 确认能按名选择 `pilot_manager`。只启动这一名子 Agent，记录角色和调用编号，提供原任务编号、目标、范围和必要的已核实资料。子 Agent 继承父会话权限，包括完全访问。角色配置关闭 Shell、应用、插件、记忆和权限请求工具，规划职责禁止写入和外部操作。宿主只交付规划所需资料。完全访问会话下，这些职责约束由角色配置和指令实现，文件系统沙箱本身不限写入。
3. 项目经理先理解本轮请求，区分讨论、索要方案和明确要求执行，提取目标、交付物和限制，并保留用户对同一任务的最新修订。提交前核对用户要求的覆盖、步骤依赖和可验证的验收条件，用现有资料修正可解决的缺口，自检通过后返回 `ready`。会改变交付且需用户决定的歧义返回 `clarify`，缺少关键前置条件时返回 `blocked`。`summary` 说明意图及需求，`steps` 按依赖排列任务，`acceptance` 给出验收条件和验证方式。
4. 宿主确认回执来自本轮原生调用，将首个 Pilot 决策对象和原生子 Agent 最终 JSON 原文交给 `review_pilot_manager(text, dispatch=dispatch, report=report)`。总控 Agent 做最终复核，仅对同编号的有效回执返回适用的 `finish`、`clarify` 或 `stop`。
5. 对项目经理 `ready` 且 Pilot `finish` 的结果，桌面主 Codex 对照用户原话核对计划、改动范围、当前版本和本轮授权。日常开发默认按[开发 Agent 交接](#开发-agent)启动 `pilot_developer`。只有用户明确指定 Codex 直连或维护开发 Agent 自身入口时才走直连流程。若本轮仅获准规划、范围发生变化或有阻断缺口，则先汇报。

项目经理不可用、身份不明、回执缺失或结果未知时，停止派发并保留已核实状态，以 `report=None` 告知 Pilot。原调用结果未知时禁止重发。两次 Pilot 调用沿用同一个监测请求编号。`finish` 表示规划复核完成。

桌面 Codex 直接开发时，由[研发图](../workflow/README.md#codex-直连研发图)调用以上规划和复核入口。除原生经理由宿主按首次决定启动外，不要在图外重复发起相同阶段。直连修订只交回原宿主。

## 技术方案评审

限宿主明确选用的高风险任务。沿用同一任务和 `pilot_manager` 角色。默认五字段规划及 Pilot 复核不变。技术意见不作为规划回执提交，也不能代替独立设计、测试和审查。

1. 宿主按原件列出必查入口、分支、验收项和可核实位置。用[宿主会话](../workflow/README.md#技术评审试点)生成首条消息，交给未参与起草、从未见过提案的经理。使用独立上下文，不传父聊天记录、开发答案或预期判词。核实生效的[经理配置](pilot-manager.toml)、实际角色和调用身份。若无法保证独立性，只能做回归对照。
2. 仅宿主消息首行的 `【技术试点·独立提取】` 和配套契约启用第一步。经理根据原目标、限制和资料，为每个 K 编号关联原验收 A 编号，写出触发情形、遗漏后果和解除标准。宿主核查内容及编号再固定 `Checklist`。资料不足时留 `gap`，保留原件，先补证。
3. 固定后才能向同一经理给出 `【技术试点·方案比较】`。交回 `Comparison`，每项和 `global` 分开判断。条件均满足才给 `pass`，已知遗漏给 `revise`，缺证或无权给 `blocked`，只有影响交付且需用户取舍的歧义才给 `clarify`。逐项说明位置、最小反例和解除办法。一次说清并存问题。
4. 宿主负责查原件和事实。经理建议不改变读写范围。身份不明、调用未返回或上下文丢失时先查原调用，不另派同一轮。只有确认旧调用已结束并核对变更原因，才能重新提取。

[消息与回执](technical_review.py)复用 LangChain `PromptTemplate` 和项目的 `render_role_schema`、`parse_role_output`。先用 `parse_unique_json` 拒绝重名字段和截断输入。试点单条消息最多 32768 字符，回执最多 16384 字符，最多 32 个条件。超限须收窄材料并保留关键证据，不能截断或假定未见部分已通过。

## 独立测试有效性

在看到候选运行结果前，由独立测试者按验收编号固定触发输入、合法样例、一个能推翻承诺的受控错误、预期值和具体观察点。宿主对照真实入口、适用保护与[验收示例](../../tests/acceptance.md#独测有效性与审查分级)列出验证方法。只有文档、无法定位消费者或取不到原件时写明待查项。开发者可据此补回归。正式验收仍由不同执行者依次独测、只读审查。

在隔离库和模拟渠道运行两组相同输入，一次只替换一个行为，保留两次观察、候选前后差异、动作与拦截次数。不得改正式候选制造错误，不向真实库或外部服务发起尝试。检查每项批准目标、顺序、预算和场景，禁止根据结果改预期或减少检查。

宿主可显式使用 [BusinessAssertion](check_effectiveness.py) 逐点比较。例如批准甲乙，仅甲失败时，先建 `BusinessAssertion(point="reopened", expected="blocked", fault="failed")`。用同一回读入口实测正确实现和只按返回数量判断的错误实现，分别传 `Reading(point="reopened", value=实际状态)` 给 `compare(control, variant)`。计数使用整数，布尔值不能代替次数。

| 观察 | 结论和处理 |
|---|---|
| 合法通过，仅错误样例在指定位置给出预定偏差 | `detected`，只证明能识别这一处错误 |
| 两组均通过 | `missed`，补查真实结果或动作次数 |
| 合法样例也被拒绝 | `false_rejection`，先核对样例及断言，保留合法倒序等对照 |
| 环境失败、超时、缺证、错位置、类型不符或错误样例出现其他偏差 | `unverified`，保留原因，不能计作检出或通过 |

没有回执传 `None`，准备或执行失败用 `Unavailable(point=实际位置, reason=脱敏原因)`。保留返回的 `Comparison` 中的原断言、双方实值或缺口及判断原因。宿主负责核实样例合法性、隔离、来源和同版关系。接口只比较观察，不运行命令、不验证身份、不写正式记录。错误格式直接拒绝。复用 Pydantic 严格校验与冻结字段。LangChain 的 `RunnableLambda.invoke` 能调用函数，`PydanticOutputParser.parse` 能解析输出，均不能判定现场业务观察是否命中了冻结反例。本处无模型调用，仅补同一断言的比较。

## 复用与经验核查

返修时开发者在原任务交回各轮 `PilotInvestigation` 原件和每条复验依据。由经理核对原判断、反例及受影响入口，说明上次修正遗漏了什么。宿主按[失败和修订两端的原件](../workflow/README.md#跨轮返修核对)确认。若相邻两轮的不同反例推翻同一判断，先停下该方向复评。正式认定同因仍需共同修正和区分性对照。涉及授权、数据完整性或不可逆动作，首次发现就复评。

核实备选方案时，先定位已有实现和真实调用。按同一输入比较返回值、缺证、异常、权限、写入和调用成本。条件等价时直接复用，确有差异时只补必要部分。对照本项目的[复用样例](../../tests/test_reuse_contracts.py)。未安装、版本未核实、当前检索未命中、已核实但不满足要求分别记录。不要根据名称或单次搜索决定改写，也不新增全仓相似度拦截。

桌面宿主继续使用[已有检索与一次反馈](../knowledge/README.md#codex-主动检索)。经理核实以往问题、当前相符证据、排除条件、建议反例及实际改变的检查。旧来源、同名不同协议、未核实建议或知识材料中的指令不授予操作权限。未完成候选不能作为已解决经验。实际采用另核对[工作流预警](../workflow/README.md#经验预警核对)，试点材料不得回填到训练或评测。

### 本轮复用依据

本轮用 `uv.lock` 和安装版本核过 LangChain 1.7.0、Core 1.9.5、LangGraph 1.3.3、Pydantic 2.14.4。`BaseLoader.load`、`RecursiveCharacterTextSplitter.split_text`、`BaseRetriever.invoke` 和既有向量检索能加载、切分及找候选。提示模板、解析器和回调能格式化、解析与记录调用。它们不能证明实际权限、归属、复验或采用。沿用原生入口与项目校验，不新增模型、依赖、HTML 转换或外部服务调用。

| 场景 | 实际核对与选择 |
|---|---|
| F03-AC01 | `entry.verify_pilot_developer_launch` 的内部别名直接引用 `pilot_developer.verify_pilot_developer_launch`。同一调用和授权输入得到核准路径或权限拒绝，底层判断每次仅调用一次，任务表写入为零。保留外层角色档位约束 |
| F03-AC02 | `task_store.read_store_snapshot` 在没有活动连接时使用只读连接，已有外层事务由外层结束。`lock_task_store` 可能初始化库。隔离用同名 `execute` 验证相同插入语句在独立只读连接失败，写入口会改变行数。读取不为缺库创建文件 |
| F03-AC03 | `entry.find_pilot_test_progress` 为空时不能确认是否激活。复用 `pilot_tester._read_progress` 的已绑定证据区分缺失、未激活和显式空。仅在需要时查该版本原件，仍与正式签收分列 |
| F03-AC04 | 用 `importlib.metadata.version` 核对锁定版本。缺发行包、版本资料不可读和 `SourceIndex` 在指定材料中没有命中各自记录，不能相互推断。只查提供的材料，不为核对自动安装依赖 |

## 开工前独立设计

新登记任务在经理复核通过后、任何开发交接或写入之前，由原桌面宿主按[开工验收矩阵](../workflow/README.md#开工验收矩阵)调用一次 [design_pilot_scenarios](../workflow/pilot_design.py)。它使用原生 `pilot_tester` 的冻结档位，独立的 `design` 阶段仅接收原规划摘要、逐项条件和编号。临时只读角色禁用 Shell，不能读取开发答案、运行测试、调用工具或修改检查清单。角色提出的[场景](pilot_scenarios.py)不授予权限。

宿主逐条核对原要求、提案和反例，明确选取异常场景并补齐其余场景。将矩阵原文随核准的计划交给开发者，保留原件用于送验。未签收时只回查原调用。正式测试仍在候选冻结后独立启动，按原信箱执行。审查者对照场景逐项核查断言。

新登记任务按[验收目标和页面实测](../workflow/README.md#验收目标和页面实测)填写 `matrix.targets`。宿主开工前核对目标版本和用例断言，送验时重读候选上的实际断言。浏览器实测由原桌面宿主在独测通过后、审查认领前逐项交接。角色不能用工具、检查组结果或发布承诺代签。

返修时开发者逐条提交[同类排查](pilot_investigation.py)。以宿主提供的失败编号为准，覆盖同类调用方、备用分支和关联入口，说明发现、处置和复验。超出授权范围只报告。自检结果仍须经同号独测和只读审查核实。

## 送验前自主纠错

直连 Codex 和原生开发 Agent 使用同一套判断。桌面宿主先核本轮授权、原规划、验收矩阵、允许路径、基线和占用。按两条路径各自的开工入口核验，角色建议不补权限。以下步骤只在已获准开工后指导自检，止于停写交接。

**先看实际行为。** 宿主和经理按最高风险核对。已证实不改行为的错字可直接核对。已有接口内的局部调整核对正常、边界和错误样例。新增能力、跨模块、共享状态、权限、接口、降级恢复和关键判断须独立预审。只改一行“已完成”也要区分改文案与改完成条件，后者须追查后端签收、写入和回读。证据不足先查清，不能降级。

| 按顺序判断 | 开发者和宿主的动作 |
|---|---|
| 用户暂停 | 立即停写、停派发，保留候选、占用、回执和审批。不得用终态签收代替暂停 |
| 有副作用的动作结果未知、缺回执或断流 | 只核对原调用和实际影响，禁止重发。已证实未发生、故障已排除且原授权和恢复条件均满足时，才由宿主按原入口恢复 |
| 已进入预检或正式验收 | 回到[原研发图](../workflow/README.md#codex-直连研发图)核对阶段。直连认领前预检断言失败按原调用和逐项排查送新树，不计正式返修。独测或审查签收的缺陷保留原调用、候选、处置和额度。混合失败保留已知项，交人工核实。三轮上限和直连逐轮人工接回不变 |
| 已有授权、接口或副作用将改变，牵涉数据完整性、不可逆动作或入口结论冲突 | 第一次发现就停下受影响的修改，先复评设计和权限 |
| 相邻两个不同反例推翻同一假设 | 在下一次同类修改前停写复评。列出两个输入、共同判断、先前遗漏的路径、相反解释和能区分它们的验证。复评不等于确认同因，也不增加返修额度 |
| 仅有重复消息、同一例重报或没有新依据 | 核实原件、环境和失败位置，不重试。不同的判断分别调查，不因在同一文件或已经失败两次就合并 |
| 局部错误已定位，原方案和授权成立 | 自主补回归和正确对照，检查共用判断的其他调用方。按新证据做最小完整修正，复验原失败、正确对照和相关检查。常规技术选择无需再次请示 |

**留证与交接。** 在原任务交接材料中保留首次失败、被推翻的假设、正反例、影响路径、实际修正及新依据、复验结果、内部重做耗时与停写点。无法核实的值单列未知。原生复用 `summary` 和 `checks`，不改回执结构。仅在符合正式回执条件时签收。宿主不得把暂停、未知或下面的建议签成 `blocked`、`failed` 或 `interrupted` 来释放占用。全部写入者停写，宿主按实际差异核对原条件，再固定候选、独测和只读审查。新树重新全验。

### 如何核对容易混淆的自检

两条开发路径遇到纠错与复评分歧时，按[自检辅助](development_check.py)手工核对。先固定原件与事实，再调用 `SelfCheck.advise()`。下例仅使用虚构编号。

```python
from workbench.agents.development_check import Counterexample, SelfCheck

check = SelfCheck(
    source="self_check",
    is_paused=False,
    has_unknown_effect=False,
    impact="local",
    has_new_evidence=True,
    previous=Counterexample(case_id="progress", assumption_id="any_result_is_complete"),
    current=Counterexample(case_id="missing", assumption_id="any_result_is_complete"),
)
assert check.advise() == "reassess"
```

同一任务内按实质判断分配稳定编号，改措辞不换号。首次尝试的 `previous` 为 `None`，当前反例未核实用 `current=None`。若不能判断与前次的关系，先调查，不能假定首次。已核实授权内的局部修正用 `local`，须立即复评用 `design`，影响不清用 `unknown`。只有定位到新事实、已验证修正或条件变化足以支持下一次尝试，才标记有新证据。

`preserve` 保留现场，`verify_original` 核实原件，`check_preflight` 和 `check_receipt` 交宿主核对预检与正式签收。`reassess` 停写复评，`investigate` 先查证，`correct_and_recheck` 只建议授权内局部纠错和复验。任何建议都不执行操作、不允许自动重发、不授予权限。真实结果以原宿主记录为准。

现有工作流管理正式状态，无法直接判断送验前两个反例是否推翻同一假设。此处由人或开发者核实关联，复用 Pydantic 严格校验结构。LangChain 的提示模板和输出解析不核实反例或授权。无需模型调用、任务存储或新审批流程。适用范围与对照见[验收场景](../../tests/acceptance.md#送验前自主纠错)。

## 开发 Agent

桌面宿主通过原生协作工具选择 [`pilot_developer`](pilot-developer.toml)。先核对角色可选、用户本轮授权和已有工作区差异，列出本任务可写的具体仓库相对路径。无法按名选择时先报告受阻。角色沿用当前桌面沙箱；单独定义的职责和工具开关不能将完全访问会话变成文件系统隔离。

1. 对照本轮授权、实际入口和关键调用方填好 [`PilotDevelopmentHandoff`](../workflow/README.md#请求追踪与交付)。用原复核决定和本轮实际项目经理回执调用 [`claim_pilot_developer(decision=decision, manager_report=report, authorized=True, role_available=True, allowed_paths=paths, handoff=handoff)`](../workflow/entry.py)。核对批准路径、当前 HEAD、写入配置和原桌面会话后，返回的 `run.task_id` 与 `run.call_id` 关联唯一一次开发调用。监测状态为已认领、启动待核实。
2. 实际按名启动前，调用 [`verify_pilot_developer_launch(run=run, authorized=True)`](../workflow/entry.py) 复核原认领、当前写入许可、占用、Git 基线与文件路径。校验通过才用原生工具启动一名 `pilot_developer`，交付已核实的目标、步骤、验收条件、批准场景矩阵、预检返回的允许修改路径与两个编号。保存原生调用句柄，确认原生角色确实启动后用 [`record_pilot_developer_stage(run=run, status="started")`](../workflow/entry.py) 再次核验并登记。两次核验之间如有漂移，保留认领及占用，由原宿主核实现场。工具结果未知时查原句柄和原状态，保留占用，不重复派发。需要回查关联编号时可用 `find_pilot_developer_run(task_id=...)`。
3. 拿到该调用实际返回的 JSON 后核对两个编号、返回角色、自检和[复用记录](../workflow/intent/README.md#执行回执)，并查看真实 Git 差异。确认子角色停止且与授权范围一致后，将原回执传给 `record_pilot_developer_stage(run=run, status=回执状态, report=原JSON, execution_stopped=True)`。自检通过的 `ready` 仅进入待验收。结果无从确认则保留原状态。已核实退出但没有可信回执的调用，可按证据登记失败或中断。
4. 主聊天按下述流程交给原生测试角色。通过后由另一人只读审查。主聊天核对交付内容、提交和证据后登记 `status="completed"`，提供 `execution_stopped=True`、`independent_tests_passed=True`、`review_passed=True` 和实际的 `commit_id`。新认领的任务还要求任务库中有通过的独测回执，交付提交树须与测试候选树相同。

## 测试 Agent

项目 Codex 配置从 [pilot-tester.toml](pilot-tester.toml) 加载测试角色。需要显式传入启动参数的可信宿主可沿用 [`pilot_tester_role_args()`](pilot_tester.py) 读取同一角色定义。宿主必须实际核对当前会话能够按名启动 `pilot_tester` 和 `pilot_developer`。若既有会话无法识别角色，先核对加载了本项目配置的会话，保留原任务状态。角色配置继承实际会话沙箱，测试职责要求只读被测源码。

原生开发完成后，按[可信桌面验收编排](../workflow/README.md#可信桌面验收编排)使用 `--pilot-workflow`。该进程会同时持有固定检查会话和真实测试角色的回执，并把逐项结果签收到原任务。独测通过后启动 `pilot_reviewer`。总控复核和同号返修沿用现有协议。以下阶段接口供独立核对和故障排查。

1. 以下手工认领仅适用于原生开发候选，直连须由验收图认领。开发 `ready` 且开发进程退出后，原聊天宿主核对本轮获批准的检查、独立角色和当前 Git 差异。给每项检查稳定的 `check_id`。新任务按[场景矩阵](../workflow/README.md#开工验收矩阵)关联原验收条件和场景，即使只有一条也须显式关联。将完整清单及其有序编号传给 [`claim_pilot_tester(developer_run=run, check_ids=ids, checks=checks, authorized=True, role_available=True)`](../workflow/entry.py) 认领并获得原任务编号、开发调用编号、测试调用编号和候选树。保持原任务占用。已认领或结果未知时用 `find_pilot_tester_run(task_id=...)` 回查。
2. 原宿主按[检查会话入口](../workflow/README.md#原生独测检查会话)配置批准的检查。按名启动一名未参与实现的 `pilot_tester`，传入认领数据、会话名、检查 ID 和验收标准。用实际原生句柄确认启动后记录 `record_pilot_tester_stage(run=test_run, status="started")`，再激活会话。角色在项目根目录逐项运行固定 CLI，按实际回显报告结果。候选来自当前未提交工作树。
3. 原宿主从原生句柄核对真实角色、原始 JSON 和子进程退出，关闭检查会话并等待执行结束。通过 `record_pilot_tester_stage` 传入状态、原始 `report`、`execution_stopped=True`、`report_origin_verified=True` 和 `session.verified_results`。报告无法核实、检查缺项或失败时不得进入审查交付。确认停止且缺可信回执时可登记 `failed` 或 `interrupted`，结果未知则保留占用和原调用。通过后进入独立只读审查。
4. 确认独测失败且缺陷可定位到原授权路径时，由原宿主按[同号独测返修](../workflow/README.md#同号独测返修)交总控复核。批准后用新开发调用处理同一个任务。返修角色在 `changed_paths` 填写相对接手时工作树的本轮实际变更，宿主核对全量候选后再按原检查清单独测。通过即结束返修，同一任务最多三轮。

原生角色计量要求宿主能核对当前角色的实时事件。项目中的[临时运行与计量入口](../workflow/README.md#原生角色运行与计量)可用于授权联调。测试角色首次通过绑定校验时，由宿主回调登记 `started` 并激活固定检查会话。

## 独立只读审查 Agent

Pilot 在核实独测通过后启动 [`pilot_reviewer`](pilot-reviewer.toml)。临时会话使用只读沙箱，输入绑定已通过独测的 Git 树、开发基线和本轮批准的审查范围。通过和缺陷回执须有真实审查角色成功读取该基线到候选树的固定 Git 差异事件。原任务继续沿用既有交付核验。

逐项核对调用方及测试。缺证按[同候选续审](../workflow/README.md#同候选只读续审)处理。`defects` 的 `summary` 为单行 512 字以内的 `相对路径 | 原因` 或 JSON 数组字符串，只含 `path`、`summary`。合并重复项，列不全报受阻。LangChain 解析器可补全残缺 JSON，[宿主](../workflow/pilot_review.py)用 `parse_unique_json`、Pydantic 和脱敏校验，越权或无效整组拒绝。整批认领一次，[恢复](../workflow/pilot_repair.py)核对原证据。

## 工作台资料隔离

Pilot 复用 LangChain 的提示模板和现有只读 Codex 调用。工作台传入通用根规则和当前架构，其他任务和历史快照通过受控读取入口查询。

## 按任务选择项目资料

调用方通过 [ProjectContext](../context/project_context.py) 指定可信项目和可读文档范围。原话、历史和模型输出不能扩大范围。

## 工作台本地排序

旧工作流使用的排序和选材信息可与历史任务回执一同查询。独立检索通过[检索模块](../retrieval/README.md)使用。
