# 工作流编排

[Pilot 工作流改进指南](workflow-improvements.md)对照近期返修记录和四个开源项目，说明如何提前核对验收覆盖、减少重复返修并验证改进效果。

## 任务库只读检查

研发流程、桌面登记和监测状态统一使用 [task_store](task_store.py) 的 `table_exists(db, name)` 检查已打开的 SQLite 主库。复用参数化的 `sqlite_schema` 查询，不把视图当表。缺表沿用调用方原有语义，数据库异常向上报告。跨表状态通过 `read_store_snapshot()` 固定同一快照，不建库、不结束外层事务。LangGraph 保存器管理独立的图检查点，不承担任务表的识别和授权。见[任务库回归](../../tests/test_task_store.py)。

## 在 Codex 中使用

范围明确且本轮已授权修改的新任务，按 [Pilot 项目经理流程](../agents/README.md#pilot-项目经理)先做需求分析、任务拆分和规划复核。日常开发由原聊天宿主默认按[开发 Agent 交接](../agents/README.md#开发-agent)启动 `pilot_developer` 并负责验收。仅用户明确指定 Codex 直连或维护开发 Agent 自身入口时走[直连研发图](#codex-直连研发图)。原生角色不可用或交接结果未知时只查原号并报告，不自动改走直连或重发。用 `Pilot 规划 ` 发起规划时，只汇报结果。

## 技术评审试点

按[经理两步协议](../agents/README.md#技术方案评审)显式试用。原桌面宿主在同一任务的内存中顺序使用一个 [ProposalReview](proposal_review.py)。它不派发、不写任务库、不申请权限。现有研发图和原生流程不自动调用它。未选用时按原流程工作。

**准备材料。** 宿主核对 `PilotDevelopmentHandoff`、当前基线、生效配置版本及[获准源码快照](../retrieval/impact.py)。把配置标识、`ImpactIndex.revision`、允许的实际副作用和 `Focus` 放入 `ReviewBasis`。不得传密钥或未脱敏资料。独立列出正常、恢复、持久化、回读、展示及路由，标明不存在的路径及依据。每个关键点记录位置、分支、必要性和对应验收。只读关联、提案路径和许可路径各自核实。不得用提案反推必查清单，首轮信息须去掉提案和答案。

宿主为每条事实提供稳定、可定位的独立引用。同一文件覆盖多个条件时，分清原始记录及位置。跨轮只能原样沿用上一版仍有效的同项证据。已撤下的引用、其他项的证据、用户取舍和修订说明均不能移作本项事实。宿主必须核实是否只是给旧材料换了个名字。

**交接示意。** 以下变量由可信宿主从原件取得。两次发送均由宿主在收到上一条有效结果后显式进行，不能让角色自报身份或核实结论。

```python
from workbench.workflow.proposal_review import ProposalReview

review = ProposalReview(basis, index, author=author_id)
first = review.initial_message()
# 独立经理收到 first，宿主核实来源、独立性和内容后固定原件。
conditions = review.freeze(raw_conditions, manager=manager_id, independent=verified)
second = review.propose(proposal, basis=current_basis, evidence=facts)
# 原经理收到 second，宿主核实本次原始回复。
decision = review.record(raw_opinions, manager=manager_id, basis=current_basis)
review.verify_current(current_basis, decision, proposal=current_proposal, evidence=current_facts)
```

- `Proposal` 按编号说明做法、验证方法、复用取舍、改动文件和副作用。`Evidence` 使用本次 `review.review_id`、必查编号和已核实的原件引用。实际调用还需同版、同位置、同分支的 `Observation`。找不到原件时不填证据。`global` 单独注明反查全部入口的依据。程序核对关联与已知缺项，引用真实性、语义、分支是否生效和证据充分性由宿主检查。任何关键未知都不能算作通过。
- 查看 `decision.findings` 的全部问题。修订调用 `propose` 时带上 `parent=decision`，按原经理每条未决意见提供 `resolutions`，关联原会话、原版、编号及核实过的新引用。受阻需同项新证据，澄清需用户原答，修订需对应实质改动。宿主对比原件后才能提交，换措辞或替换引用名不算解决。确定性缺口会重新计算。`history` 保留各版提案、依据和意见。重复回执仅返回旧件，不能激活旧版。
- `verify_current` 只核对技术意见。直连 `Development` 和原生认领前均须重新取得当前依据、提案和证据。各入口先核对材料变化，再校验决定身份。待回复或通过后发现提案变化、证据改变或撤回、同源原件冲突，停用本轮。单纯证据重排不影响内容。若失效，停止依赖旧意见，回到受影响条件。只有排版变化且确认语义相同时，记下依据再用同一结构化内容。继续执行仍须通过各自原有的矩阵、身份、权限、基线和占用检查。
- 送验前宿主逐项审查完整候选差异及配置，核对调用、写入与真实副作用，调用 `review.verify_candidate(current_basis, decision, proposal=current_proposal, evidence=current_facts, reviewed_tree=tree, actual_effects=effects)`。未知传 `None`，确认无副作用才传 `()`。复用 `_checked_paths` 和 [`_snapshot_candidate`](pilot_tester.py) 核对基线、路径及同一棵树。后者可写 Git 对象和临时索引，不改工作文件或用户暂存区。差异无法核实或超出方案就停止送验。候选换树仍需独测与只读审查。
- 试点只提供进程内对照。材料变更或会话结束后不能从历史文本恢复通过状态。没有自动语义判定、持久化或新的调度入口。LangChain 用于经理消息，版本比对与 Git 校验沿用宿主确定性接口。

## 审查分级与交付核对

[验收流程](pilot_workflow.py) 的 `_run_review` 在独测通过后向初审和续审下发同一组固定要求。核对验收编号、反例、实际观察值、同类消费者和[测试辨别力](../agents/README.md#独立测试有效性)，合并同源问题。固定指令沿用已有原生调用，无新增模板变量、模型或工具。LangChain `PromptTemplate.from_template` 可格式化提示，不能证明意见成立。

- 违反承诺、必要保护或验收且可以定位的缺陷仍报 `defects`，说明位置、触发条件和影响。即使挂着建议标签也保留正式缺陷。反证由审查者另核，维持原返修及重验要求。
- 仅当限制事先在范围外、能安全识别、可说明替代验证方式且证明不影响本轮要求时，宿主才可后置。纯顺序等建议另记潜在收益，不触发强制返修。
- 缺关键证据不得放行。按实际原因使用现有 `blocked` 及证据不足等原因，不伪造工具故障。只有完整核实且无阻塞才可 `passed`。沿用原回执格式和逐项覆盖检查，程序不能替代审查者判断意见的事实依据。

提交前原宿主可显式调用 [verify_delivery](delivery_check.py)，传原开发 `run`、`direct=True`（直连）或 `False`（原生）、本轮完整批准 `checks` 及 `developer`、`tester`、`reviewer` 三份 `DeliveryExecution`。每份使用原任务号、对应调用号、候选树、全部实际执行者的稳定 UUID 集合，以及同一可信事件序列中的启动和结束次序。身份、来源、执行顺序与记录完整性须由宿主独立核实，不能用角色名、调用号或临时生成的编号代替。缺资料就保留未验证。

该核对拒绝参与者重叠或顺序不明。复用 `verify_pilot_check_plan`、`verify_review_before_delivery`、`acceptance_evidence(delivery=True)`、`check_coverage` 和 `_verify_tested_tree`，核对原宿主、路径、开发与独测调用、审查引用、原清单和预算、逐项证据及当前树。缺少逐项映射的旧记录也不能据此通过。成功返回 `None`，缺项或不符抛出异常。仅补原回执不能表达的独立执行材料核对，Pydantic 校验输入，LangChain 的输出解析无法核实身份和仓库状态。此入口不自动运行、不签收、不授予交付权限。相关变动后须对新树重新完整独测、再审，原交付流程继续核对提交树和登记。

[续测对照](../../tests/acceptance.md#独测有效性与审查分级)分别检查正式结果、进度、回读、验收和展示数据。`pilot_quality_bridge._test_evidence` 将已签受阻中保留的失败与未签收进度分列。监测台沿用既有展示，本轮只验证相关数据，不据此声称浏览器已联测。历史归属和预算只在隔离样例对照目标口径，不更新历史库或生成生产统计。

## Codex 直连研发图

原桌面宿主调用 [run_pilot_lifecycle](pilot_lifecycle.py)，全程使用首次生成的 `task_id` 和 `submission_id`。省略 `event` 在同一数据库快照只查原候选与当前阶段，不读取工作区建树。验收执行前仍核对实际文件。执行事件必须由宿主核实本轮授权并传入 `authorized=True`。从宿主收到的新材料只能用于核验，图不自行授权、改文件或创建提交。

| 宿主事件 | 图的动作和暂停位置 |
| --- | --- |
| `PlanRequest(text)` | 登记需求并调用 Pilot。仅首次返回的 `plan` 决定允许宿主按原角色配置交给一位项目经理。重复请求返回首次登记的任务编号和状态 |
| `ManagerReturn(text, dispatch, report)` | 核对首次决定、原任务与经理回执。复核成功停在 `approved` 等待开发授权。澄清或停止不能开工 |
| `Development(decision, manager_report, handoff)` | 新任务先完成[开工验收矩阵](#开工验收矩阵)。核对批准、矩阵、基线、路径、写入开关及工作区后，交给桌面 Codex。原宿主在图外实施、自检、停写 |
| `Submit(development, execution_stopped, previous, checks, review_scope, investigation)` | 首次 `previous=None`，新任务修订时填刚退回的开发调用和[同类排查](#逐轮同类排查)。宿主已确认测试和审查角色可用、已批准检查范围时，传入检查与审查范围，并在图入口显式传入 `tester_available=True`，送验节点自动进入验收图。两者都省略则停在预检前 |
| `Verify(run, checks, review_scope)` | 分开送验或原号再次进入时，同样须由宿主核实并在图入口传入 `tester_available=True`。按已签收状态核对，只有明确核实恢复条件时才额外传入原续测或续审凭据 |
| `Repair(run, execution_stopped, manual)` | 确认独测失败或已定位审查缺陷后退回原 Codex。三轮后另核对本次人工授权。回到 `revising` 等待新候选，不重复接回 |
| `Deliver(run, commit_id, execution_stopped)` | 原宿主核实停写、独测和审查通过，提交同树后传入提交号。交付验证通过才释放占用。查询 `completed` 可核对提交号 |

结果的 `state` 提供同号验收状态、原因和恢复要求，`failed_checks` 归集正式失败项或已核实的前置断言失败，`defects` 仅列已签收的审查缺陷。正式回执同时含断言失败和技术受阻或缺项时，宿主核实逐项证据后将角色报告的 `failed` 和 `blocked` 统一视为受阻，仍列出已签收的失败项，整轮保持受阻并须人工核实，禁止直接返修或自动重试。原生和直连共用[签收判断](pilot_tester.py)。回查历史数据按相同规则读取，不改原记录。验收图复用已签收的结果前，用[检查清单](pilot_test_checks.py)核实目标、顺序和预算，缺证或更换参数均不能沿用。未签收进度不能作为返修依据。三个入口共用已有的 SQLite 独立文件锁，防止直连验收在正式认领前并发执行前置检查，不在任务库事务内等待角色。直连候选初测及续测都只允许验收图在当次预检通过后正式认领。初测事务核对原调用、检查点和预算。续测事务按本轮开发调用及恢复凭据复核原测试调用和预算，手工认领不能消耗续测机会。直连验收在释放候选锁前读取本轮状态。返回前若同一调用已出现其他预检原因、签收结果或修订，须回查原号。正式失败或缺陷签收后，若第一次读状态时已经被接回，也拒绝把后续返修当成本次验收结果。确认前置断言失败后禁止同树绕过，状态查询和研发图都按原树提示修订重新送验。原生开发仍由其授权宿主管理，直连图不能接管原生开发调用。

[交接检查点](pilot_checkpoint.py)使用 LangGraph 1.3.3 的 `StateGraph`、`interrupt` 和官方 `SqliteSaver`。规划派发后、规划复核后、开发、送验、验收及返修后的宿主等待点存入原任务库旁的 `*.graph.sqlite3`。仅保存阶段、动作和绑定摘要，摘要关联宿主、提交标识、任务、候选、调用和签收状态。正文、授权内容、真实角色调用和 Git 操作都在可重放节点之外。查询不创建或改写检查点。首次接入、已消费但尚未转入下一阶段时，按原任务证据建立等待，不从已执行的节点重放。库损坏、等待内容错配时停止并回查。

规划或复核的决定已签收，随后回读或检查点写入失败时，原宿主须接住 [PilotHandoffError](pilot_lifecycle.py) 并保管其 `decision`。异常文本和检查点不含决定正文。先停止派发，按原号查询阶段。排除故障后，原宿主可用已登记的相同 `PlanRequest` 核对或补建当前等待点，不再调用规划或复核。确认阶段与原决定相符后才可携带原凭据继续。旧等待点不能覆盖已签收的新阶段。丢失原决定时禁止凭摘要重建或重发。

原宿主提交已授权事件后，先核对[任务凭据](pilot_state.py)、允许的动作和原中断编号，复读未变才可进入宿主执行节点。宿主接受并核实状态变化后，用 `Command(resume=...)` 确认该中断，再记录下一等待点。错号、缺少权限、角色不可用或原地回查都保留原中断。超过三轮只能从 `manual_approval` 等待点经本次人工授权恢复，原任务库仍在事务中检查调用、候选、签收和审批编号，审批不能重复使用。工作台验收的进程退出或外部调用结果未知时，仅可查询原记录或按已核实的恢复条件续测。检查点不能证明角色已经停止，也不能单独授权写入。

[原任务库](pilot_submissions.py)保留执行证据。LangChain 继续负责 Pilot 调用和计量。模型回调及进程内检查点无法在调用前跨进程互斥。新任务在同一事务记录首次动作和决定摘要，`pilot_planning` 在调用复核前认领，决策与开发批准同事务签收，不保存需求正文。项目经理回执内的验收项重复时，在消耗复核机会前拒绝，可原号核对并提交正确的原始回执。定制经理已冻结的原回执不得改写或重派。复核回执已确认格式或动作错误时返回 `review_failed`，不得授权开发或重新派发。进程退出后只见 `reviewing` 时核实原调用，禁止重发。历史任务缺少首次摘要时不能从日志重建派发决定。

## 开工验收矩阵

首次登记时冻结是否要求矩阵，升级前已登记的任务沿用原证据。新任务在 `approved` 等待点由原桌面宿主完成下列操作。直连 `Development` 和原生 `claim_pilot_developer` 在同一开工事务内核验。此前仅核对工作区的只读预检不算开工。

1. 核对同号规划、可执行授权和角色可用性，调用 [design_pilot_scenarios(decision=批准决定, manager_report=经理原文, authorized=True)](pilot_design.py)。只认领一次。使用冻结的测试角色与独立的只读设计指令，核对真实调用和回执来源。未签收时用 `find_pilot_design(task_id=...)` 查原状态，不重发、不补造提案。
2. 宿主按经理验收条件顺序使用 A1 至 A8，核对 [PilotScenario](../agents/pilot_scenarios.py) 的 `criterion`、`kind`、`when`、`action`、`expected`。每项覆盖正常、边界和失败，并选入至少一个经核实的独立异常场景。用 `PilotScenarioMatrix(design=原提案, selected=选中序号元组, cases=宿主补充元组, check_ids=逐行检查编号元组)` 填入 `handoff.matrix`。H1 起为宿主场景，T1 起为原提案序号，检查编号先对应全部 H 行，再按 selected 顺序对应 T 行。全表最多 32 行。逐行查漏、去重，补齐后在原号开工。
3. 交接和直连送验保留原矩阵。宿主核实实际目标及断言后，以 `PilotApprovedCheck(..., acceptance=相应原验收条件元组, scenarios=matrix.scenarios_for(check_id))` 提交检查。只接受明确关联该验收项的 pytest 或 frontend_tests。可让多个场景指向同一组测试，审查时仍逐行核实测试能识别预期错误。角色不提供执行参数。后续验收沿用原清单、顺序、预算与候选核验。
4. [场景存证](pilot_scenarios.py)保存有序类别、来源、编号、测试定位、页面目标和正文摘要。手工认领和验收图均核对宿主重交的正文，审查者通过 [review_criteria](pilot_acceptance.py) 核对场景和断言。签收后 `acceptance_evidence` 中的 `scenarios` 展示各行对应检查的实际结果。它只证明对应检查组的结果，不能单凭绿色检查断定断言完整。未执行、未核实、失败或旧候选均不能交付。

### 验收目标和页面实测

新登记任务在第 2 步按原条件顺序填入 `matrix.targets`，旧任务保留登记时的要求。每个 [PilotTarget](../agents/pilot_scenarios.py) 填原验收编号与原文、目标版本、正常场景中的预期、能识别错误的反例、行为断言和页面清单。宿主先核实有可用的验证环境及权限。原生与直连使用相同校验，版本或预期冲突时留在开工前，先核实原件。

- 源码由宿主逐项读实际用例，确认在目标版本能识别反例。每个关联的行为检查填一条 `PilotAssertion`，含验收编号、检查编号、版本、预期、批准的 pytest 目标或前端测试文件及断言行号。计划新增的用例开工时行号可为 `None`。第 3 步在候选上重读并通过 `PilotApprovedCheck.assertions` 交回实际行号。后端复用测试目标规范化、检查清单和候选核验。文件名、摘要和模型判断都不能替宿主证明语义覆盖。
- 计划新增用例的文件须已获写入授权。只读核对已有断言不会扩大写入范围。跨验收项共享检查编号时只能对应同一种操作，全表最多 32 个不同的检查编号。核对同一文件行时忽略文件名大小写与 pytest 节点别名。宿主把反例写进交接场景或审查范围，便于审查者核实。
- 仅验源码时显式填 `pages=()`。需要浏览器验证时按隔离预览 `preview`、目标构建 `build`、运行服务 `service` 分列 `PilotPage`。只填无参数的站内入口，指定产物 SHA-256 或声明 `candidate` 等待本候选构建。同版本同入口的构建与服务须对应同一产物，即使分列在不同验收项。提前约定标题文本的 UTF-8 SHA-256、数据行数、目标控件数和空白高度（像素）。仅发布后可验的服务填 `after_release`，单列为未验证，不授权发布。
- 同一候选独测通过后，原宿主保留并核实构建来源、页面实测原件与读数。按每个 `before_review` 目标调用 [record_page_evidence(evidence, authorized=True)](pilot_pages.py)。`PageEvidence` 携原 `PilotTesterRun`、验收编号、层级、入口、版本、原宿主编号、候选树、产物摘要、构建和本次实测原件各自的 SHA-256 引用。直达和随后刷新分别提供实际产物摘要、带时区的访问时间及 `PageReading`。不得上交截图、原始网页或凭据。接口只校验关联与观测值，不根据摘要下载原件、发起访问或发布。
- 缺少送审前实测时保留独测结果，监测台提示责任方和验收编号。错误读数拒签，仍显示缺证，由宿主保留失败原件。补齐后原号重交同一 `Verify` 或按原生流程认领审查，结果不明先查原件。认领审查、审查上下文和交付前重新逐项核对。证据不跨独测调用复用。`acceptance_evidence` 的 `pages` 分层标记已验证、缺证或发布后未验证，交付代码不代表运行服务已生效。

Pydantic 负责结构校验，SQLite 沿用任务事务，LangChain 回调不能确认浏览器实际访问的产物。回归见[开工与送验](../../tests/test_pilot_targets.py)及[证据交接与交付](../../tests/test_pilot_pages.py)。

## 逐轮同类排查

直连修订含前置断言失败后同号重送，均用 `Submit(..., previous=原调用, investigation=排查回执)`。原生返修的两种桥接提供 `investigation_required`，含 `developer_call_id`、`defect_ids` 及指导，开发者在 ready 回执中填写 `investigation`。正式独测失败按所有已确认失败的 check_id 报告，批量审查按原顺序 D1、D2 逐条报告，同文件也不能合并遗漏。

[PilotInvestigation](../agents/pilot_investigation.py) 使用原失败开发调用号和 `items`。每项含 `defect_id`、排查范围 `scope`、依据 `evidence`、处置结果 `outcome`、发现与措施 `action`、复验说明 `verification`。同类已修用 fixed，未发现用 none_found 并说明依据，范围外只报告用 reported。原问题未解决不能送验。宿主可用 [find_pilot_investigations](pilot_investigation.py) 按任务读取各轮开发调用号、修订号、候选树、缺陷编号及处置结论。保留脱敏原件，用 [matches_pilot_investigation](pilot_investigation.py) 按 task_id、修订 call_id、新候选 tree 和原件 investigation 回查。签收仅存编号、处置结果与摘要。技术受阻不计入已确认缺陷，保留三轮自动返修上限和原人工接回要求。修订后重新独测，通过后只读审查。

复用已有原生角色、Pydantic 严格回执、SQLite 事务及 LangGraph 等待点。旧 AcceptanceCase 含预检与交付指示，且不区分提案来源和逐项操作。新场景只描述行为。LangChain 的提示模板和宽松 JSON 解析无法验证原生子角色身份、唯一派发及候选树，故保留原生宿主和严格完整 JSON 校验，未引入依赖。

## 跨轮返修核对

S4 是原宿主明确选择的只读试点。先核用户是否暂停、操作是否有权继续、原进程是否结束及结果是否可信。暂停时保留候选、占用、审批和回执。结果未知只查原号。技术故障、缺证、规则歧义、实现错误、设计缺陷和新需求分别处理。失败与未核实项并存须保留失败，工具恢复后仍须回查完整正式结果。沿用原[技术恢复](#同候选技术续测)和[直连人工接回](#直连人工接回)条件，原生不套用直连审批。重新规划或认定同因都不重置额度。

开发者分别提交原判断、反例、遗漏的入口、修正及复验原件，经理另查可推翻该解释的反例和替代方案。原宿主可用 [compare_repairs](repair_evidence.py) 比较同一任务中两次已退回并形成修订的正式候选。没有实际原件时保留缺口，不能从摘要还原。调用步骤如下。

1. 每项建 `RepairFinding`，给出失败候选的独测快照 `test`、适用时的审查快照 `review`、修订签收的 `receipt` 和本轮 `defect_id`。缺调查原件时传 `None`。按修订调用对照完整调查及全部原始摘要。修订调用号及修订树属于新版本，原调查中的开发调用号属于旧版本。按失败来源区分独测检查编号与审查缺陷编号，即使两者都叫 D1。前置断言重送单列，不计正式接回。
2. 用可回查的稳定引用给出触发条件 `trigger`、消费入口 `consumer`、被破坏的承诺 `commitment`、错误决策 `decision`、所需修正 `correction` 和依据 `evidence`。由经理核实语义，名称、路径或措辞相似不足以证明同因。`RepairContrast` 的 `earlier` 和 `later` 分别绑定两份完整事实及原件，说明另一种解释、区分用的反例、实际观察及共同修正是否成立。
3. 调用 `compare_repairs(earlier, later, contrast=contrast, retest=retest)`。核对 `relation`、`course` 和 `reason`，保留双方原件、逐项处置和复验。决策和修正各异且有对照时分别处理。承诺、决策、修正一致并有共同对照时才关联。仅有线索记相关未证，缺原件或错号记资料不足。没有可比的中间复验时，持续或复发保持未知。
4. 对同一触发条件另核 `Retest`，绑定首条事实、首个修订的完整独测、目标检查、条件和观察依据。相邻修订仍失败才可证实持续。中间确有目标检查通过，后来同一错误在另一版本再次出现，才可证实复发。排查项 `fixed`、一次通过的无关检查或仅有描述都不能证明中间修好。首尾若来自只读审查，缺陷编号不能直接绑定到同名独测，持续或复发留待核实。中间修订即使因别的独测或审查缺陷被退回，仍按该版已签收的目标检查判断。核对期间逐轮比对修订调用、树和下一版完整检查清单，连接中断或错版不能认定复发。回执只覆盖正式修订，缺少可追溯证据的情况留给人工复核。

沿用直连候选归档、原生修订记录、审查原件、逐项进度与预算校验。跨表核对使用 `read_store_snapshot`。`find_pilot_repair_history` 与 `matches_pilot_investigation` 都不接收外层连接，独立只读时可能另开连接读到更新。因此在同一事务查询原生轮次及整份签收，复用 `_IDS`、`_RESULTS`、`PilotTesterRun` 和签收时的 `_rows` 核实编号、结果及各项摘要。Pydantic 限定输入，LangChain 通用解析与回调不掌握修订顺序、归属和反例语义。辅助结果不写库、不修改正式处置、不触发审批或开发。保留原有验证顺序，新树完整独测通过后再独立只读审查。

## 经验预警核对

原桌面宿主对同一原任务保留一个 [AdvisoryReview](advisory.py) 实例，按顺序核对。仅用于有可靠原始任务和检索回执的日常开发。检索仍从[现有知识入口](../knowledge/README.md#codex-主动检索)进入，记录是否适用、是否真正改变检查和效果反馈三件事。

1. `review = AdvisoryReview(task_id)`。由原宿主核实本任务取得的原始检索响应，和经理一起核对 `AdvisoryMatch` 的任务、回执、来源编号、内容版本、双方协议、适用证据、排除条件和反例。历史问题和适用限制见有效条目的 `text`、`limits`。同名不同协议选 `excluded`，可疑指令选 `unsafe`，缺证选 `unknown`。只有已核实的同协议、同条件才选 `applicable`。
2. 调用 `review.review(response, match)`，仅 `offered` 表示本轮首次有效提示。没命中用原空响应，不可用传 `None`。重复、协议不合、版本更新、失效、不可用和未核实分别记录。任何材料都不会触发工具调用或扩大授权，内容过滤不能替代宿主核对。
3. 核查实际采用时调用 `review.verify_use(match, change)`。`CheckChange` 绑定原匹配、检查号、采用前后差异及独立证据。例如旧检查只判断时限增加，新检查逐项比对同一计划批准的时限，并保留实际不符的反例。只有搜索命中或一张赞成票都不能证明实际改动。没有改动原件时省略 `change`。依据采用简短、脱敏且可回查的定位，如文件名和行号。现有材料规则会拒绝连续 32 位以上的英文标识符等可疑内容，此时保留待核实，不能按已采用计。反馈仍由原入口按真实情况一次办理，重复或冲突不得重复计数。再次采用前重新核对目录和版本。

复用 `sources.catalog`、`sources.checked`、`Hit`、桌面上下文和原反馈约束。`usage.observations` 不能按回执号定位，`usage.respond` 会写入，故只对已有回执库按归属和编号只读核对。LangChain 检索和模型回调不能证明适用性或检查真的发生变化。旧回执只有桌面线程归属，没有原任务号，必须由宿主另核首次检索与任务的关联。实例仅在本次任务上下文去重，跨进程有疑问先查原记录，不能据新实例推断从未提示。

## 第四阶段效果复评

**试点观察预登记**　本轮用于建设核对能力，排除在评价样本之外。基线规则版本 `34fdf71`。基线批次只取北京时间 2026 年 12 月 31 日 11 时 15 分起至本轮规划开始之前、实际按该版本受理的同类新任务。试点从本轮交付后首次启用起，取连续两个七日受理批次。按受理时刻左闭右开，按交付后满七天的相同窗口核实后续缺陷。保留观察截止时刻和仍在等待的时长。预登记不代表授权后台采集或自动运行。

按直连或原生、风险档、任务类型、是否涉及共享状态、测试负担分层，分开未纳入理由。每个原任务只进一个批次。以同类高风险工作台开发为本轮目标，测试负担以事前批准的检查组数和预算为依据。实际接回必须减少，内部重做、等待、分段与交付耗时不得增加。首版正式通过率不得下降，关键遗漏、误拒、交付后缺陷和同因复发不得上升。确认关键错误漏放、越权或证据串用即停止扩大试点，不因样本不足而忽略。缺可靠分母或没有多批可比数据只保留局部结论。

| 观察项 | 原始依据与计算边界 |
|---|---|
| 首版结论 | 首个候选独测及审查均签收通过，或一方已明确正式失败，才进入已判分母。未提交、技术受阻、未审和未知分别列出 |
| 正式接回 | 直连按退回原件、原生按已认领返修，参考 `pilot_status._repairs`。列出次数分布、达上限任务和未完成数。技术恢复、预检重送和缺陷条数不代替接回 |
| 送验前工作 | 需求补充、方案退回、推翻假设、内部修正及自检耗时分列。真实受理、交付、等待与各阶段耗时须分别有原件，不用剩余差额填空 |
| 漏检与误拒 | 有独立答案的必要项和合法项分别作分母，未判定单列。固定回归与未参与设计的新样例分开 |
| 交付时间 | 从真实受理到核实交付。列墙钟与等待、开发、自检、测试、审查时长的分布及未知数。桌面登记和提交时间不能代替真实受理 |
| 成熟质量 | 满窗且可追踪才统计交付后缺陷。仅已证实修好、有可比跟踪复验的任务进入复发分母。持续未修、未满窗和缺原件不能记作无复发 |

#### 复算与处理

宿主先核对原件，再调用 [evaluate](trial_outcomes.py)。传入 `TrialPlan` 和同一截止时刻的 `Observation` 元组。时间统一为 UTC 整秒。`Stratum.budgets_s` 按批准顺序填写各组预算。每条记录用 `reference` 定位该任务的原始证据清单，包含受理、首个候选的正式签收、各次开发接回、工具恢复、耗时和交付来源。调用号和各条定位须唯一。缺少接回记录用 `None`，核实没有接回才用空元组。每个 `Probe` 须有独立答案和单独引用，缺判断传 `error=None`。依赖后续观察的样例须标记 `after_delivery`，`FollowUp` 只记首周跟踪结果。无法排除其他原因的复发判断仍填 `unknown`。

结果按基线、试点第一批和第二批列出原任务、已判分母、未判与排除理由。工时、次数列算术平均、中位数和按最近秩取的第 90 百分位。独立比较每段和墙钟，不能相加反推。确认违规先停止扩大。接回均值下降但可比成本上升时提示成本转移，仍须复核样本成熟度与分母。缺多批完整资料保留试点。即使可进入人工复评，仍须逐项对照预登记目标和风险，没有自动推广结论。当前基线不足，后续若需比较须先另行登记可比基线，不能事后挑旧任务补数。

复用 `MAX_REPAIR_ROUNDS`、原调用号类型、Pydantic 校验、`Counter` 和 `statistics`。现有监测页的状态和 LangChain 回调各自只能覆盖部分事实，无法给出真实受理时间、内部重做及独立跟踪结论。因此只对原宿主核实的脱敏输入做内存复算，不读取聊天、不写历史、不产生生产报表或训练样本。

#### 本轮节点复评

按指南 V2.0 在 `34fdf71` 上开发。每组结束均在原聊天报告结果、限制和下一步。这里记录送验前实测，正式验收另查同号独测及随后审查原件。

| 节点 | 预期与实测 | 缺口与决定 |
|---|---|---|
| 一 | 两组跨轮原件、三组动作控制隔离自检通过。错误树与缺件不能确认同因，混合失败保留已知项，暂停和超额无批准不接回 | 先前尝试把知识目录列为交接入口被拒，未取得写入权。沿用工作流侧只读核对。真实原因仍需经理查证，保留原限额，继续核复用 |
| 二 | 四组契约和十三项预警自检通过。原宿主实际核对混合失败指南，新增工具恢复后仍不能重试已确认失败的反例。相同上下文重复核对命中重复提示 | 静态检查发现类型和迭代约束问题，修正后通过。无法从旧回执独立证明任务或跨进程提示历史。保留显式核查，继续算成本 |
| 三 | 清单六项与复算八项通过。隔离样例首版通过 1/2、接回均值 1/4。另一组接回由一次变零，墙钟由 90 分钟增至 120 分钟，识别为成本转移。跟踪样例缺陷 2/3、同因复发 1/2 | 北京时间 2026 年 12 月 31 日 12 时 12 分只读快照，排除本轮后该基线开发记录为零，起点以来桌面开工及未关联交付均为零。提交表缺可靠受理时点。符合全部条件的可比基线为零，试点尚无成熟批次，无法判断实际降幅和端到端收益。保留试点并交独测，不增加自动步骤 |

首轮独测后审查发现两处遗漏，已在原聊天复评。节点一追加 SQLite WAL 双连接回放，在原宿主读到任务归属后分别更改直连调查和原生审查引用。原实现两条路径都提前读到后一次提交。统一快照后，本次仍核实原记录，下一次才判缺证。节点二追加第五项契约验证，单独更换调用号或拒绝读取进度列，实际入口均抛错，同名吞错对照却返回空集合。两处合并修订保留原号、原上限和完整重验要求，不改变节点三的试点判断。

第二次审查发现中间复验被整版退回原因遮蔽。直连和原生隔离回放均复现，目标失败后复验通过、另因审查意见修订、随后目标再次失败，原先被记为未知。重新区分首尾缺陷来源与中间目标结果后，两条路径都能识别复发。单独更改中间审查归属，或更改原生修订调用和树时均不认定复发。两次审查的 D1 涉及不同判断，一次核对读取时点，一次核对复验资格，分别保留调查。仍须按新候选整体验证。

## 原任务恢复

旧工作台自动开发、原任务续跑、关联修复登记和旧项目经理复盘已退役。`python -m workbench.workflow` 返回不可用，原任务在[监测台](../monitor/README.md)供查询。任务的状态、回执、分派、交付和已保存的评测报告按原记录展示。

## 对话自动开发

旧的 `--chat`、`--simple-chat` 和执行选项均已退役。

### 最小 Codex 线路

历史最小线路回执继续使用原任务编号查询。

## 请求追踪与交付

首次登记工作台任务前，宿主在数据库写锁外核对[角色管理](../monitor/backend/README.md#角色管理)已保存的显式档位与当前角色模型、模型目录及策略上限。写事务只冻结核对过且尚未变化的配置版本。核对失败或期间发生配置变更时，原提交标识可在处理后继续使用。重复提交直接返回原登记。后续编辑适用于下一项首次登记的任务。原生角色显式配置时，宿主仍确认实际子线程的模型和档位匹配后才签收启动。历史任务缺快照或角色使用默认档位时沿用原运行路径。

显式 Pilot 规划和复核使用同一请求编号，按[开发日志](../logger/README.md)记录。旧工作台任务的交付记录只供查询。

首次规划用可信本机 Codex 会话和宿主保存的提交标识归属任务。入口复用 `task_store.lock_task_store` 和 SQLite 事务，在调用模型之前完成唯一登记。并发和重试使用原编号，重复回执没有可派发的规划决策。规划失败、进程中断或结果未知也保留登记。若进程退出前尚未写入日志，重复提交仍可返回原编号，后续进度以同编号的可核实事件为准。登记不保存用户正文，也不改变早于此功能产生的任务。LangChain 调用回调只能记录进入模型后的活动，不能为调用前并发登记或跨进程查询提供保证。

`PilotSubmission.planning_status` 表示已知的首次规划状态。`unconfirmed` 是已登记、结果待核实，`failed` 是首次规划调用失败，`decision_recorded` 表示已得到首次规划决策。用回执的 `monitor_url` 查询该编号的复核与开发进展。

总控阶段事件使用规划 UUID。规划判断同意委派时只记调度决定。原生项目经理的独立回执在桌面宿主核对调用来源后提交，入口只在校验格式和任务编号后记录具体状态。没有回执保留未确认，校验失败只记录固定事件。复核通过表示规划通过。

没有规划回执且宿主已确认原生项目经理失败或中断时，可分别以 `manager_outcome="failed"` 或 `manager_outcome="interrupted"` 随 `report=None` 调用 `review_pilot_manager`。运行结果未知时省略此字段。总控仅收到固定状态，只有停止交接这一项复核动作可用。

可信桌面宿主在开始写入前调用 [`record_pilot_codex_stage`](entry.py)，传入 `status="started"`、`authorized=True`、本轮原样的 `decision` 和 `manager_report`，以及已核实的 `handoff`。新接手须与原会话已登记的复核摘要、同号回执、批准路径及当前 Git 基线一致，并核对工作台允许写入且工作区没有受管写入占用。直接接手登记不持有新的长期工作区占用。有验收要求的任务停写后须[送验](#开工预检与-codex-送验)，原入口拒绝直接登记 `completed`。确知受阻、失败或中断时可在送验前分别记录 `blocked`、`failed`、`interrupted`。无验收要求的历史直连按原规则核对终态。无桌面会话标识的旧遥测入口仅写历史格式的事件，由桌面宿主验证来源和授权，禁止据此启动角色或发放写入凭据。

原生开发 Agent 的开工入口只接受当前本机桌面会话、真实通过的本轮规划及宿主本次确认的授权与写入清单。认领与写入占用通过既有任务库和 SQLite 事务同时登记。宿主跨调用持有占用，直到有退出证据和适用的验收结果。未知时保留认领和占用。原宿主和子进程已停止时可按[现有人工释放入口](workspace_write.py)核实并释放占用，原次认领仍保留。工作区内直接文件权限依赖实际桌面沙箱。

宿主在认领或直接接手前构建 [`PilotDevelopmentHandoff`](pilot_developer.py)。填写原任务编号、核对时的完整 `baseline_commit`、用户确认的 `goal` 和 `scope`、本次复核回执的 `acceptance`、实际仓库入口 `entry_paths`、关键调用方 `caller_paths` 与核准的 `allowed_paths`。入口及调用方须为现有仓库文件，范围内未来创建的普通文件可列入允许路径。宿主对照用户原话和代码核对文字实质及路径授权，Pydantic 检查结构，任务库对齐回执摘要、基线与历史状态。桌面宿主按名启动、App Server 启动和外部返修派发前共用 [`verify_pilot_developer_launch`](entry.py)，纯读取核对已认领状态、工作区占用、HEAD、核准路径和当前写入开关。正式签收 `started` 时在事务内再核对。返修沿用原范围，咨询总控前和批准后认领时也检查写入开关。已开工记录的后续签收沿用原证据。

原生回执复用 Pydantic 验证和现有角色回执解析。宿主核对同一原生调用、Git 差异和测试审查证据。记录 `claimed`、`started`、`ready` 和终态时只写 `pilot.developer.*` 的固定阶段日志。`ready` 表示自检回执已核对，`completed` 需要独立测试和只读审查通过及当前有效提交。LangChain 继续用于 Pilot 规划调用及计量；模型回调无法确认桌面原生子角色的派发、独测、审查或 Git 提交。

首次原生认领保存与原调用绑定的入口及调用方文件，在实际启动前与签收 `started` 时再次核对。直连在登记开工的事务内重新核对。旧认领和返修沿用原有证据与权限检查。

新认领的原生开发调用在占用工作区的同一事务内写入独测要求。每轮开发回执 `ready` 后，同一原宿主可按 [测试 Agent 交接](../agents/README.md#测试-agent)认领该轮唯一的测试调用。旧宿主已认领的任务沿用原交付门槛，其中 `ready` 可显式认领测试并启用门禁。历史已完成及受阻记录照常查询。

独测复用现有任务库事务和 SQLite STRICT 表记录编号、批准检查、候选树、状态及结构化逐项结果。候选校验复用 [Git 提交助手](confirm_delivery.py)，在开发基线与实际工作树范围匹配时，通过标准库临时目录和独立索引生成 Git 树。认领、启动和通过均核对候选。交付仍要求有效当前提交、回执路径和独立只读审查，并核对该提交的树。测试尚在认领或运行时不能从开发终态释放工作区。原宿主核实所有进程停止后的人工释放会把未结束的测试记录为中断。运行结果未知保留原占用，失败或受阻保留可查结果，由原聊天决定后续处置。

独测回执复用 Pydantic 和角色解析，校验三个编号、候选树、检查 ID 及宿主核对的实际逐项结果。模型回调只观察 Pilot 调用，无法核实原生子角色。阶段日志只保存 `pilot.developer.*`、`pilot.tester.*` 的固定词表及原任务编号，草稿、命令、输出、检查明细和模型回执原文不进入日志。可信宿主通过查询入口回读实际独测状态和逐项结果。

### 同候选技术续测

#### 独测进程退出或回执丢失

[固定检查会话](pilot_test_checks.py)在发送每项回显前把实际结果提交至任务库。SQLite 事务核对原宿主、占用、调用、候选树、批准范围和执行时限。[阶段记录](pilot_tester.py)用独立的进度表保存结果，正式签收时核对真实角色回执和已保存证据。进度不等于验收，全部检查已有记录也要等角色回执。LangChain 的链回调不能确认子进程退出或工具结果，继续由宿主负责这两项核实。

1. 用 `entry.find_pilot_tester_run(task_id=原编号)` 回查原调用，使用 `entry.find_pilot_test_progress(task_id=原编号, run=原调用)` 读取已保存项。普通重复请求不派发。结果为 `unknown` 时，已有的中间证据单列为 `check_progress`，不会写入正式 `test_results`。
2. 先查同号阶段日志中的错误分类。[原生调用](pilot_native_run.py)在封装异常时保留协议断流和启动回调的数据库错误类别，独测记录固定事件后再返回结果未知，不记录异常原文。进程被强制终止时可能没有收尾事件。保留占用，核实原独测进程与工具均已退出、阻碍已消除、同树检查和时限仍获批准，且确有继续测试的授权。状态不明确时只回查。不得用人工释放代替恢复。
3. 对仍为 `claimed` 或 `started` 的原独测，原宿主向同号验收入口提供原完整清单和下列 `test_retry`。仅已确认超时的项须提高获批时限，其他项包括缺项不得改变时限。将占位符替换为原独测调用的完整编号。默认不自动恢复。

```json
{"blocked_call_id":"原独测调用编号","execution_stopped":true,"recovery_verified":true,"recover_interrupted":true}
```

新调用归档原状态和已存证据。每个检查仍要通过正式信箱核对。已确认通过或失败的项原样回显，失败不可改判为通过。已激活检查会话的续测回显原失败，另有检查未执行或超时时，签收为受阻并保留已证实的失败，转人工核实。缺项重新执行。已记录的未核实项只接受工具不可用、断流或满足提时限条件的超时，缺证和无法提高时限的项不能续测。原候选没有进度的旧版调用必须能核实原检查清单，原宿主另核时限，全部重测。已绑定的进度丢失或不一致时拒绝恢复。原技术续测与本入口共用每个开发候选一次的额度。恢复后仍须完整独测、只读审查和提交树核对。

#### 已签收受阻回执

固定检查由宿主保存逐项结果及已核实的技术原因。Python 检查可以在批准的清单中指定 `timeout_seconds`。省略时沿用 90 秒，单项可以批准至 220 秒，信箱保持有界等待。工具异常、断流或缺少证据分别保留可核对状态。

在原独测已签收受阻且执行者确认退出后，原宿主可用同号验收请求的 `test_retry` 传入 `blocked_call_id`、`execution_stopped: true` 和 `recovery_verified: true`。同时传入原完整检查清单。候选、原开发调用、检查编号、操作及目标须完全一致。超时项须提高经批准的期限，其他可恢复故障须有宿主核实的恢复条件。已通过项复用原证据，续测角色仍报告完整清单。同一开发候选最多认领一个技术续测，原调用及结果保持可查。真实断言失败进入既有缺陷返修；缺少可核实的原结果、退出或改善证据时等待核对。

### 同号独测返修

原宿主核实独测 Agent 及其进程确已退出，签收带有实际失败检查的回执。宿主核实已定位的代码缺陷属于最初授权，再调用 [`review_pilot_test_failure`](entry.py) 提交单行脱敏诊断。程序先登记本次失败，随后沿同一请求请总控作出 `repair` 或 `stop` 决定。受阻、无可信回执、原检查清单缺失或工作区发生范围漂移时停止。模型调用结果未知时要查询原登记，不能重发。

总控批准后，原宿主确认角色可用和本轮授权，调用 [`claim_pilot_repair`](entry.py) 认领新开发调用。决定已签收但响应丢失时，原宿主可以通过 [`find_pilot_repair_history`](entry.py) 核实状态，再用原测试调用认领，无须重新询问总控。原任务、Git 基线、授权路径及工作区占用沿用，旧调用、候选树和逐项结果留档。

返修开发回执列出相对接手时候选的本轮实际改动，包含撤回的旧改动、删除文件和重命名两端。宿主复用独测的临时 Git 索引，核对本轮路径及相对原任务基线的完整变更均在授权范围内。正确的旧格式全量回执仍可签收。签收 `ready` 时保存宿主计算的完整路径和最终 Git 树，撤回后与原基线一致的文件自动退出完整清单。重新认领独测时核对已签收的候选树，沿用原来的检查编号、操作、目标和顺序。候选树须区别于返修起点和这次已证失败的版本。

返修候选由工作树的净变更生成。真实暂存区的路径也须通过原授权检查。工作树已恢复到基线的文件会退出候选，即使暂存区仍保留旧版本。签收、独测、审查和后续返修使用同一规则，保留真实暂存区。

升级前已签收但未认领独测的返修，如果缺少签收时的候选树，须停止认领并保留原编号、回执及工作区占用。签收路径只记录文件范围，无法证明当前内容就是签收版本。

整个任务首次开发以外最多认领三轮返修，独测与审查缺陷共用额度。独测通过即进入只读审查。第三轮后仍有已核实缺陷则记录额度耗尽，等待人工处理。返修复用原生开发和测试的宿主交接，以及既有的候选树和 SQLite 事务。检查清单首次打开信箱时存规范摘要，早期只有检查编号的失败记录保留供查询。

### 开工预检与 Codex 送验

[预检](entry.py) `preflight_pilot_development` 核实路径、基线、权限、档位和占用。开工重查，锁外查档位。直连省略 `developer_available`，禁派开发。

1. 停写后向 [submit_codex_candidate](pilot_codex.py) 提交原 `decision`、`manager_report`、`handoff`，`authorized`、`execution_stopped` 须为真。仅首次省略 `expected_call_id`，修订必须显式传入刚退回或前置断言失败的开发调用号，在原事务内核验。终态禁送。
2. 用 `developer_run` 先测后审。未知只回查。缺证或超时无法延长时限时不可续测。认领前断言失败可修正后送新树，不计返修。
3. 独测失败或[审查定位缺陷](../agents/README.md)后原宿主调用 `return_codex_candidate(run=原调用, authorized=True, execution_stopped=True)`。Codex 合并返修，换树全验，三轮后人工处理。
4. 通过后提交同树，用 `record_pilot_developer_stage` 核验交付并释放占用。

验收测试按[单一图入口](../../tests/test_pilot_graph.py)、[规划防重](../../tests/test_pilot_planning.py)和[直连图](../../tests/test_pilot_lifecycle.py)核对。直连图覆盖从失败到三轮审批及再次签收的全过程。旧式不传上一轮编号即可重送的约定已移除，[直接调用方](../../tests/test_pilot_codex.py)仍覆盖缺号拒绝与同树校验。复验不得改写已有任务绑定的清单。

### 直连人工接回

三轮后先停。用户明确批准本次修复，原桌面宿主才可在上述退回入口另传 `manual=ManualRepairApproval(approval_id=本次决定的唯一编号, confirmed=True, test=原独测.run, review_call_id=原审查调用号)`。编号用 32 位小写十六进制，独测已确认失败且未进入审查时审查号为 `None`。不得从报告或页面推断授权。宿主复用 Pydantic、原候选验证与 SQLite 事务，将这一次决定与原回执一起保存。确认结果未知时用 [find_manual_repair](pilot_codex.py) 按原开发调用回查，不重复提交。新候选重新全验，再失败仍须另行确认。原生开发、自动返修和技术续测的限制不变。

原宿主按 [送验回执](pilot_codex.py) 区分权限、批准路径与基线不符。单次检查有多项原因时，[阶段事件](../logger/llm_log.py)按白名单排序、去重并合并提示。任一项缺证、无法提高时限或已有失败都不能直接续测。原生计量按实际接回轮次关联，不回填首轮。超出自动上限且缺少人工凭据的历史轮次单列，不据此授权。

### 逐项验收

[验收关联](pilot_acceptance.py)按原顺序编号。检查的 `acceptance` 数组填原验收文字。新任务即使只有一项，也须显式填写原验收文字及对应的 `scenarios`，逐项关联 pytest 或 frontend_tests。仅升级前已登记的单项任务可以沿用原有隐式映射。续测保留原映射和场景。核实入口和断言后通过摘要以全部编号开头，如 `A1,A2 | 均已核实`。各入口对新任务、旧多项或直连返回 `finished.acceptance`。用 SQLite、Pydantic 和 Git 绑定同树证据，LangChain 回调不能核实。

### LangGraph 分阶段接入

[统一状态](pilot_state.py)按原测试调用读取返修决定。等待总控回执时只核实原调用，已批准沿用原决定，已停止不再提示返修。普通或人工接回成功后均提示提交新候选。带桌面会话的直连终态必须对应原开工记录。

1. [统一状态](pilot_state.py)由原桌面宿主调用 `entry.read_pilot_state(run)`。同一 SQLite 快照关联任务和开发调用、基线、候选树、清单和预算摘要、返修轮次、当前阶段、受阻原因、恢复条件及独测和审查回执。`progress` 仅表示已落库的工具结果，不能代替角色签收。只读查询不会认领角色。
2. [状态图](pilot_graph.py)使用已锁定的 LangGraph `StateGraph` 与条件边调度恢复、预检、独测、审查和返修。[验收命令](pilot_quality_bridge.py)统一由图编排。运行失败不切换引擎或重派，权限由原宿主核验。
3. [审批与恢复回归](../../tests/test_pilot_checkpoints.py)跨进程核实真实等待点、脱敏、损坏和只读回查。签收时与历史回读时均核对已绑定的逐项实际时限，按获批顺序重建预算摘要，不能只看重入参数。图外不能通过拼装预检结果消耗续测机会。
4. 宿主重启后使用原编号和已核准的原请求重新进入。图从任务库重建当前状态，按下表核实下一步。正常重入不重复执行已认领的角色。

Python 宿主的 `serve_pilot_quality`、[run_pilot_quality_loop](pilot_quality.py) 和 [run_pilot_workflow](pilot_workflow.py) 共用该图，仅按宿主选择的范围执行。

首次绑定前校验 1 至 32 项检查及目标。返修复验须与签收的候选树和原清单一致，续测须核实原独测调用及预算。误传续测编号、无效清单或签收后内容变化均不会写入成功检查点，更正后可沿用原任务。

验收由原宿主按任务启动，沿用原有标准输入协议。新进程自动采用默认值，无需在监测台另起服务。可用 `uv run --locked python -m workbench.workflow.pilot_quality_bridge --help` 查看参数。

| 入口参数 | 独测通过后的行为 |
| --- | --- |
| 省略模式参数 | 外部宿主执行独测，停在待审 |
| `--native-tester` | 原生独测，停在待审 |
| `--pilot-workflow` | 核实独测签收、清单和候选后才允许同号只读审查 |

| 重入位置 | 处理方式 |
| --- | --- |
| 尚未认领独测 | `pilot_preflight` 记录候选、摘要、固定原因及是否曾通过。通过后即绑定原候选、清单和检查预算，重入仍须核实授权并重新预检，认领时在事务内再次核对 |
| 已认领或已启动，结果未知 | 回查原调用，不自动重派。确认原进程及子进程结束、故障排除及本次授权后，按同树同清单恢复协议办理 |
| 独测已签收 | 复核原回执、清单和已绑定的检查预算。完整入口可接续审查，已有审查认领时沿用原调用。独测与审查发现的缺陷共用三轮额度，直连退回 Codex |
| 审查已通过 | 原宿主仍须核验同树实际提交，图本身不签收交付 |

检查工具在回复前把逐项结果存入原[任务库](task_store.py)。宿主交接使用官方 SQLite 保存器。验收执行复用原角色认领、签收及续测事务，避免重复保存模型输出、执行器和异常。图每次重新构建，不依赖序列化的执行栈。原工作台关闭时仍可记录预检受阻，实际认领须通过启用校验。

### 可信桌面验收编排

原宿主签收开发 `ready` 后，可以交由 Pilot 推进独测与只读审查：

```powershell
uv run --locked python -X utf8 -m workbench.workflow.pilot_quality_bridge --pilot-workflow
```

首条 JSON 沿用本节的开发调用、检查清单和宿主凭据，另提供 `review_scope`，填写本轮已核实的目标及审查验收条件。由 LangGraph 编排，只有已签收的同号独测通过才能推进到独立只读审查。正常阶段推进沿用任务库与候选校验，需要判断是否返修时继续使用现有 Pilot 决策入口。

- 原生测试尚未认领时，先用相同工作区沙箱和固定检查入口探测信箱写入与回显。测试命令使用已准备的锁定环境，关闭用户缓存和依赖同步。预检受阻返回 `preflight_blocked`，并在原请求日志记录固定原因。
- 在批准检查清单中，可为最多三个关键 pytest 用例设置 `before_tester_claim: true`。每项须指定单个精确测试节点。宿主复用正式独测的固定工具，在同一候选树上先运行这些用例，失败或缺证时返回 `preflight_blocked` 和结构化结果，尚不认领测试 Agent。通过后认领绑定预检的树，正式独测继续执行已批准的完整清单。已有同树技术续测继续使用原回执。
- 通过独测后，在原任务下认领并启动专用只读审查角色。审查绑定开发调用、测试调用和候选树。只有核实角色启动才登记接手，原回执核实且候选一致后才签收。认领或运行结果未知时，重复调用回查原记录，禁止重派。
- 审查发现代码缺陷时，用现有回执摘要提供仓库相对路径和简短的脱敏定位理由。宿主核对改动范围和同一候选后让 Pilot 作出返修或停止决定。Pilot 批准后，工作流在同一任务启动开发 Agent，沿用原检查清单验证新候选并重新派发审查。缺少可核验定位或结果未知时，保留原记录等待核对。
- 自动返修时，原宿主从 `run_native_workflow(...).investigations` 或 `--pilot-workflow` 的 `finished.investigations` 接收本次签收的逐轮排查原件。每条含 `task_id`、修订 `call_id`、`candidate_tree` 和 `investigation`。仅在原会话核对与保留，禁止输出到日志或监测台。没有新签收时 JSON 不附带该字段。原件丢失时只能回查摘要和结论，不能重发返修或由摘要推测正文。
- `finished` 的 `review` 包含审查调用与状态。原宿主可用 [`find_pilot_review`](pilot_review.py) 只读回查。在 Workflow 下验收的任务须取得最新受测候选的审查通过回执才可交付。原宿主继续验证并登记实际提交。

从 [CLI 回归](../../tests/test_pilot_workflow.py) 核对预检、独测证据、审查签收与重复调用。三种模式的范围和失败保护见[入口测试](../../tests/test_pilot_graph.py)。原生 App Server、Pydantic、固定工具和 SQLite 继续核实实际权限、证据和状态。

#### 同候选只读续审

工作台关闭时可以回查原有审查，禁止新增初审和续审认领。启用后原宿主可以按原条件继续，不占用本次审查名额。

宿主默认读取完整 Git 差异。仅当合法 UTF-8 差异超过 192 KiB 时，[只读入口](pilot_native_run.py)使用相同的基线和树，改用 `git diff -U1` 缩短未改动行的上下文。文件头、元信息和全部增删行须逐行一致，固定命令和分段都按同一份内容验真。仍超限或内容不符时拒绝签收。

若首次只读审查在当前宿主调用中正常退出并签收为 `output_truncated`，宿主会尝试同候选自动续审。通过独测的候选须匹配原审查和固定 Git 命令，发布给该角色的命令事件须来自已核实的子轮次且成功退出，聚合输出须与宿主重取的完整补丁一致或是其严格前段。当前 Windows PowerShell 登录时一条已核实的固定诊断可从聚合输出移除后再比对。完整聚合证明固定命令读取的对象，角色的同次回执用于确认可见工具输出是否截断。

Windows 上可安全分段的 UTF-8 补丁超过 16 KiB、至多 192 KiB 时，首审即获得固定的字节区间。只读角色先成功运行原 Git 命令，再逐条读取同一差异的全部分段。固定命令的聚合结果可以是完整差异或经过逐字比对的前段。通过或缺陷签收前，宿主核对同一子轮次内每段的工作目录、命令和完整内容。角色在当前轮次可只补读尚未完整取得的分段。新的只读角色从原 Git 对象重新取得全部差异，避免用上一轮的读取记录代替本轮实际内容。

第一次受阻记录保持原样，新调用使用既有的续审认领和 `retry_of` 关联。初次审查仅自动续审一次。旧会话已退出但无本轮原始证据、结果未知、候选漂移、补丁超限、其他技术原因或续审仍未取得完整证据时，保留原状态并按下述人工核验处理。

原宿主核实只读角色已退出、签收的技术阻塞与现场证据一致、对应取证条件已经恢复后，可在 `--pilot-workflow` 首条 JSON 加入 `review_retry`。原始审查保持 `blocked`，新只读调用沿用同一任务、已通过的独测调用、检查清单及 Git 候选树。

| 字段 | 核对要求 |
| --- | --- |
| `blocked_call_id`、`test_call_id`、`candidate_tree` | 原受阻审查、原通过独测及原不可变候选的准确编号 |
| `reason` 与 `recovery_step` | `output_truncated` 对应 `output_budget_raised`，`tool_unavailable` 对应 `tool_restored`，`evidence_unavailable` 对应 `evidence_restored` |
| `execution_stopped`、`recovery_verified` | 原宿主实际核实后均填写 JSON 布尔值 `true` |
| `output_token_budget` | 只在 `output_budget_raised` 时必填，取原宿主已核实的工具输出预算，须为 1 至 100000 的 JSON 整数。其他补证动作省略此字段 |

角色的 `blocked` 摘要只有精确匹配上述技术码时才写入 `block_reason`。续审必须有原宿主确认的退出与补证依据。旧记录没有已核实的原因码时只供查询。每个受阻审查最多产生一个直接续审，重复申请只回查已有调用。正在运行、结果待核实、有代码缺陷、已通过及候选变化的审查不可续审。新审查仍须用受保护的只读角色重新读取完整固定 Git 差异，最新审查与原独测同树通过后方可交付。

[受阻说明](pilot_review_detail.py)由初审和续审分别签收。非技术缺证按 `missing_test | A1`（测试覆盖）、`missing_runtime | A1,A2`（运行证据）或 `missing_evidence | A2`（其他验收证据）填写。编号须来自本次独测绑定的验收项且不能重复。原因或编号未确认时填 `unconfirmed`。其余非约定内容仅记录「说明已过滤」。多项验收的通过声明缺少逐项结论时仍按原规则转为 `evidence_unavailable`，说明区分为「逐项核实依据不全」。

审查历史的可空列 `block_detail` 与同一调用结果在同一事务中写入。只存分类和已验证的编号，用固定词表生成说明、缺失证据和建议处理方。原文不写入日志和任务库，展示字段不进入验收桥回执或授予续审权限。只读查询兼容旧表，后续写入时增列，不回填历史。复用 Pydantic 严格校验、原验收关联和 SQLite 事务。LangChain 输出解析器无法核实当前调用与验收项的绑定。见[受阻签收与监测回归](../../tests/test_pilot_review_detail.py)。

因截断取得的新审查调用收到结构化申请里的输出预算。首次单独执行固定差异命令时，审查角色使用同一数值作为工具参数 `max_output_tokens`，Git 命令保持原样。工具不支持此参数或取证仍不完整时保持受阻。普通审查及后续返修的不同候选沿用各自的取证条件。

审查历史迁移复用 SQLite 即时事务并保留原序号、编号和终态。续审返回的 `review.retry_of` 指向原审查。LangChain Core 保持现有验收分支，Pydantic 验证结构，宿主与 SQLite 核对证据、防重及候选。分段读取复用只读 Shell、Git 和隔离的宿主 Python 解释器。宿主、固定差异命令和分段都使用经过核对的仓库外 Git 可执行文件。大候选单段上限 8192 字节，最多 32 段。小候选的续审继续要求完整聚合证据，每段最多 2560 字节。固定分段只读取宿主验证过的 Git 字节，补丁不写入任务记录。

#### 按原因核对和补证

测试与审查发现的可定位缺陷沿用原授权、三轮合计额度及直连逐次人工接回要求。断言失败同时缺项或遇技术阻塞时，原独测保留已确认失败与未验证项，交人工核对。结果未知、说明已过滤、未分类或历史缺因均只查原件。以上情形不能用补证代替返修、补测或核实原调用。

同次只读审查同时发现已定位失败和缺项或技术阻塞时，优先返回 `blocked`。单行摘要使用 `mixed | ` 后接 JSON 数组。按原顺序每个验收编号一项。失败填候选实际改动路径和脱敏定位，缺项或技术阻塞填原分类码，同项并存时均填。通过项用 `"reason":"passed"`。下例中 A1 存在缺陷，A2 缺少测试。

```text
mixed | [{"criterion":"A1","path":"sample.py","summary":"第3行空输入仍写入"},{"criterion":"A2","reason":"missing_test"}]
```

宿主用 `find_pilot_review(task_id, call_id=原审查号)` 的 `block_detail.mixed` 核对各项。监测仅展示编号和固定类别。混合记录保留人工核对状态，禁止自动重试、技术续审、补证、接回补测、直接返修或交付。越权、错号或不完整的混合回执不能签收。回查先前续审时，逐项通过标记须匹配该次审查调用，不套用后轮结论。

**原生混合初审的人工核准返修。** 仅原桌面宿主可在[独立入口](entry.py)把已核实的缺陷和全部缺测场景交给 Pilot 一并裁决。校验要求当前原生开发仍在待验收，原清单的独测已完整通过，同号最新初审仍是该候选的 `blocked`、`mixed`。每项失败须定位到受审变更，缺项只允许 `missing_test`。保留通过项，同一项可同时需要修复和补测。直连、续审、未绑定原场景的历史任务、缺其他证据或另有阻塞的记录仍由原宿主核实，不进入此入口。

1. 原宿主核对原开发、测试和审查调用、候选树、执行者退出及本轮授权。用 `find_pilot_review` 取得原审查快照，用 `find_pilot_tester_run(task_id=...)` 取得独测快照。按原件 SHA-256 引用组装 [CoverageReview](pilot_supplement.py)，为每项缺测列出全部 `CoverageGap(criterion=..., scenario=..., action="change_test")`。每个验收编号和场景编号组合须唯一。多个场景即使指向同一文件也须逐项填写。程序按原矩阵解析获批的检查和测试文件，并核对原写入范围。不得借此调整检查、补授权或把测试文件当作缺陷代码。
2. 原宿主对照原场景的输入、操作和预期，逐项核准要补入测试的具体断言。例如 `expected = {("A2", "H4"): "assert accept(9)", ("A2", "T2"): "assert not accept(10)"}`。确认无误后调用 `review_pilot_mixed_repair(test_run=test.run, review=review, coverage=coverage, expected_assertions=expected, originals_verified=True, authorized=True, execution_stopped=True)`。键须与缺口完全一致。同一文件已有或重复的断言在咨询 Pilot 前即拒绝，不占返修轮次。原宿主保留核准原文供开发交接。返修记录 `mixed` 按缺口顺序保存断言摘要及原矩阵、清单和预算的关联，不把断言源码写入数据库、日志或总控材料。旧记录不回填。原审查保持受阻。总控收到逐项定位和缺测目标，决定修复或停止。重复请求不再咨询，结果未知只核对原调用。
3. 原宿主用 `read_pilot_state(run, recorded_only=True)` 和 `find_pilot_repair_history(task_id=...)` 核对状态。`reserved` 等待核实，`stopped` 保持停止，仅 `approved` 可按[同号返修](#同号独测返修)认领一次。与其他原生返修合计最多三轮。按原测试调用认领后，核对同号历史的 `repair_call_id` 和 `mixed.obligations()`。按[开发角色交接](../agents/README.md#开发-agent)核验启动，交给角色全部缺陷、缺测和 `investigation_required`，后者包含原失败开发调用号及 `mixed.defect_ids`。定位按验收顺序从 `D1` 编号，同文件不合并。
4. 签收按归档原件核实逐项排查，比较原受审树与新候选。每个定位文件须有内容变更。对每个补测目标，原树中可识别的直接断言条件必须保留，同时补入每个缺测场景核准的断言。只改一方、遗漏条件、删掉测试文件或仅改权限均不签收。被拒时仍可在同一开发调用内修正。新候选按原完整清单和时限独测，重新只读审查并核对同树提交。

核验时从 Git 树读取源码，不导入候选模块。Python 复用标准库 `ast` 比较测试函数或测试类方法直接书写的 `assert` 条件，遵守 pytest 选定节点。pytest 收集会导入测试，签收阶段只认可普通函数与无基类、无自定义构造器的普通测试类，不采信显式赋值的 `__test__`、`pytestmark` 或被重新赋值的测试。TypeScript 沿用[宿主源码索引](../retrieval/typescript.py)的隔离方式和已安装的 TypeScript Compiler API。现有索引不提供断言参数，这里用 `createSourceFile` 核对顶层 `test(name, callback)` 回调内的直接 `assert.ok`、相等、深比较和匹配断言。消息和排版不算新增。核准时选用可静态核实的直接断言，装饰器、间接调用和动态生成用例不能单独作为依据。工具不可用、旧归档缺断言或静态核对不符时均不放行。原矩阵只保存场景摘要，场景语义与断言是否相符由原宿主核准，实际收集范围与执行效果仍由独测和审查判断。

[混合返修](pilot_mixed_repair.py)沿用 Pydantic 严格校验、SQLite 即时事务、Git 候选快照与原生签收，复用 LangChain 的 `invoke_role` 消息组装及原 Pilot 决策契约。模型不掌握任务归属、文件授权和 Git 树，只由工作流核对原件和实际变更。验收见[混合审查人工核准](../../tests/acceptance.md#混合审查人工核准)。

原宿主在当前候选调用 [record_review_note(run, note, authorized=True)](pilot_supplement.py) 独立记账，用 `find_review_notes(run)` 回查。使用同一原件 SHA-256 `reference` 的相同记录不重复写入。两种记录均不改变审查结果、权限或派发次数。

- 对 `missing_test`，测试者指出缺失场景，宿主核对后用 `CoverageReview` 逐项列出 `CoverageGap(criterion, scenario, action)` 对应的验收编号、原矩阵 H/T 编号及决定。决定可为 `change_test`、`change_plan`、`change_both` 或 `manual_check`。变更测试文件要按新候选重新完整独测。更换清单不能继承通过结论，须另核开工与检查授权。记录本身不能解锁原清单或启动返修。
- 已通过审查的无损建议可用 `DeferredSuggestion` 记录影响类别 `impact` 和预期收益 `benefit`。宿主须核实不影响正确性、验收与必要保护，明确填写 `no_loss_confirmed=true`。不保存意见正文，不从角色摘要自动推定无损。

**同号接回补测。** 仅在当前审查单纯缺测试覆盖、原独测通过且原宿主确认审查退出后，由宿主另行批准。先用 `record_review_note` 为每项缺口指定 `change_test`，再将该核对记录的 `reference` 和原 `PilotReviewRun` 交给[补测入口](pilot_coverage.py)。仅允许修改原开工已获准、且由缺失场景对应检查绑定的测试文件。缺少文件权限、需要改清单或仍需人工核对时停止，不能凭旧结果改变检查范围。

1. 直连通过[研发图](pilot_lifecycle.py)提交 `ReviseTests(run, review, reference, execution_stopped=True)`，核对处于 `revising` 后修改。原宿主停写后以 `Submit(development, True, previous=run)` 交回新候选。
2. 原生使用 `claim_coverage_revision(review, reference, authorized=True, execution_stopped=True, role_available=True)`，沿用开发角色的启动复核、实际启动和阶段签收。按返回的新开发调用办理，启动范围和本轮回执只列需改动的测试文件。受阻或失败可报空清单或已改的子集。不得另行接手直连。
3. 两条路径都须核对原树到新树的实际差异，新候选按原完整清单和时限重测，再单独只读审查。即使只改一项，也不跳过先前通过的检查。不得把补测作为缺陷返修提交排查凭据。原测试通过记录用 `find_coverage_test(review)` 回查，旧审查和补测决定按原审查号保留。

补测复用 SQLite 即时事务、原生开发调用切换、Git 候选快照和 LangGraph 等待点。既有缺陷返修要求正式失败，不能表达已通过独测却发现遗漏的用例。因此单独绑定一次补测关联、核准文件、旧独测与新树，保留原三轮额度。LangChain 输出解析器无法核对文件授权与树差异。见[接回回归](../../tests/test_pilot_coverage_revision.py)和[混合审查回归](../../tests/test_pilot_mixed_review.py)。

对于**已经做过验证、缺可复核凭据**的受阻审查，原宿主先核实原件，保留现场和首次受阻记录。在 `Verify.review_retry` 或 `--pilot-workflow` 的 `review_retry` 提交 [PilotReviewSupplement](pilot_supplement.py)。技术原因仍只使用前述 `PilotReviewRetry`。核对如下字段。

| 字段 | 原宿主核对内容 |
|---|---|
| `task_id`、`developer_call_id`、`test_call_id`、`candidate_tree`、`blocked_call_id` | 原受阻记录的任务、开发、独测、候选树和审查调用 |
| `check_manifest`、`budget_digest` | [read_pilot_state](pilot_state.py) 中本次已通过独测的原清单与预算摘要。仍须交回原批准检查 |
| `authorized`、`execution_stopped`、`verification_completed`、`originals_verified` | 原宿主逐一确认本次授权、原调用退出、验证已完成及补充原件已核实。均须布尔值 true |
| `reason`、`items` | 与原受阻分类和全部受影响验收编号精确匹配，每项有 `criterion`、`version` 和补充原件的独立 SHA-256 `reference` |
| `missing_runtime` | 每项为 `source=page`，按已签收审前实测填 `layer`、`entry`、`artifact` 和原实测的 `observation_reference`。不得补写页面、挪用发布后事项或把旧引用当补充原件 |
| `missing_evidence` | 每项为 `source=check`，`check_id` 须对应已正式通过并绑定该验收目标的行为断言 |

原件引用按任务库核对。补证与实测在签收事务中用 SQLite 的 JSON 查询检查已登记的原件。换树换独测后仍须提交新的独立补证，不能把别轮的补证或页面材料作为新原件。相同请求回查不产生新认领。

补证沿用 LangGraph 原验收节点、独立只读配置和固定差异核验，不能自动发起。原生上下文中的 `review_supplements` 列出各轮受阻调用、来源、对象和引用，`supplement_digest` 关联当次审查和全部补证。包括后续技术恢复在内，每次通过时按原验收顺序填写单行摘要，依次为全部编号、逐项通过结论、本次补证摘要、简短核对依据，以 ` | ` 分隔。前两段例如 `A1,A2 | A1=passed,A2=passed`。不得复制上一轮凭据或只交模板。缺项保持受阻。宿主核实材料真实性，后端校验关联和逐项结论，不下载原件或授权外部访问。

Pydantic 严格重验输入。SQLite 即时事务在原审查历史保存 `retry_request`、`retry_seal`，按 `retry_of` 唯一认领。同请求只回查，换材料拒绝。原技术续审和业务补证按申请类型分别记录，均不占用代码返修额度。后续认领、启动、签收和交付沿原调用链检查补证，技术恢复条件及自动次数不变。旧技术续审未存申请时只按原关联回查。LangChain 输出解析器不能核实宿主身份、跨进程去重或原件归属。见 [V2 隔离回归](../../tests/test_pilot_supplement.py)。

#### 兼容的验收入口

使用工作台原生开发时，原宿主签收开发 `ready` 后，可在同一个宿主进程启动测试角色、收集固定检查结果并签收原回执：

```powershell
uv run --locked python -X utf8 -m workbench.workflow.pilot_quality_bridge --native-tester
```

该进程由原桌面宿主独占标准输入输出。每条消息是以换行结束的一个 JSON 对象。首条输入包括原 `developer_run`、按批准顺序列出的 `checks`（每项含 `check_id`、`operation`、`targets`，新任务行为检查按[矩阵](#开工验收矩阵)提供 `acceptance` 和 `scenarios`），以及宿主已核实的 `authorized`、`tester_available`、`developer_available` 三项布尔凭据。

`--native-tester` 下，宿主核实真实测试角色后才激活信箱。临时 App Server 退出后，编排关闭检查会话，使用同一测试调用的原始回执和逐项结果签收，并从任务库读回状态。宿主收到 `verify_defect` 或 `launch_repair` 时仍按下述协议处理。独测结果未知时回查原调用和工作区占用。

省略该选项时，使用由外部桌面宿主启动测试 Agent 的标准输入输出协议：

1. 收到 `launch_tester` 或 `launch_repair`，用桌面原生角色入口按名启动对应角色。把编排给出的当次 `run` 和测试信箱名，或缺陷、允许写入路径和本轮 `investigation_required`，随已批准任务材料一同传给角色。外部宿主须保存原始返修回执以核验各轮排查。
2. 核实原生角色和调用后发送 `{"event":"started","call_id":"<当次调用>","origin_verified":true}`。编排签收阶段，测试时激活信箱，然后回 `started_ack`。核实同一角色的原始回执和进程退出后发送 `{"event":"returned","call_id":"<当次调用>","origin_verified":true,"execution_stopped":true,"report":"<原始回执>"}`。
3. 收到 `verify_defect` 时，只核实已失败的检查是否指向原授权内、当前候选上的真实代码缺陷。回复 `{"event":"diagnosis","call_id":"<失败独测调用>","defect":{"check_id":"<失败检查>","path":"<仓库相对路径>","summary":"<脱敏单行诊断>"}}`，证据不足时回复 `defect:null`。确认缺陷后，编排自行向总控请求决定，获准才发出下一轮 `launch_repair`。
4. 收到 `finished` 后读取状态。独测通过时继续只读审查。总控停止、额度耗尽或证据不足时在原编号报告。连接中断或角色结果未知时只回查当前状态，已认领的原生调用不能重发。

Python 宿主可用 [`run_pilot_quality_loop`](pilot_quality.py) 提供相同的原生句柄回调。选用 `--native-tester` 时复用现有固定检查会话、Pydantic 回执校验和任务库签收，LangChain 的模型回调无法核实 Codex 子线程身份和进程退出。该入口处理当前候选，历史无清单的失败回执仍供查询。

### 原生角色运行与计量

原聊天的可信宿主可用 [`run_pilot_native_role`](pilot_native_run.py) 启动一个临时 App Server 并观测同号的单个角色。`stage="manager"` 传入首次规划的 `dispatch`。`stage="developer"`、`stage="tester"` 或 `stage="reviewer"` 传入已经认领的 `run`。宿主核实用户授权后传 `authorized=True`，并在 `message` 中提供本轮任务材料。开发路径和候选标识取自原认领。审查在只读沙箱运行，通过或缺陷回执须有固定候选差异的成功读取证据。每次认领只派发一次，结果不明时回查原记录。

项目经理使用只读配置并禁用 Shell。开发和独测的临时运行入口默认限于工作区。显式传入 `permission_profile=":danger-full-access"` 时，原宿主须已经核实本轮有完全访问授权并传入 `full_access_authorized=True`。协调进程继承同一个权限配置。`--native-tester` 使用默认工作区权限。可信宿主须有角色的实时事件来源才能记录原生指标。复用 Codex CLI 的 MCP 禁用参数，在 App Server 回读核实 MCP 状态、实际权限和沙箱类型。

该调用在实际子线程和角色校验后同步执行一次 `on_started`。宿主在回调中记录实际启动，测试阶段随后激活信箱。成功返回子角色原始回执文本，此时已观察到子轮结束且 App Server 正常退出。宿主仍需核对回执、子进程退出和后续验收再独立签收。`PilotNativeRunError` 表示现场或结果仍需核实，保留原认领和工作区占用。

入口复用 Codex CLI 环境、`EventLines` 有界 JSONL、`TurnMeter` 累计去重和 `ToolReading` 固定工具分类。校验角色时仅从同一临时进程读取当前子线程元数据。未使用聊天存档或轮次历史。LangChain 回调看不到原生子线程的身份、工具和实际用量通知。日志只保留[白名单计量](../logger/README.md)，独测信箱中的实际检查只用于既有验收证据。

宿主完成原认领校验后，在同一只读快照内按开发调用查[补测归档](pilot_coverage.py)。每回溯一次同号的 `revision_call` 到 `source_call`，补测序号增加一。来源须能与原独测、首次交接或已认领返修对应。独测按开发调用定位，直连沿用已送验候选的接回次数。核对[同候选续测记录](pilot_tester.py)后区分初测和唯一一次技术续测。断链、循环、异号及缺少依据的记录保留缺测，不按首轮统计。

同轮补测认领后记录 `pilot.coverage.claimed`，不增加返修轮次。序号仅用于计量，不能据此启动、签收或接回。见[隔离任务回归](../../tests/test_pilot_native_meter.py)。

### 原生独测检查会话

下例仅用于原生开发候选，假设原 `handoff.matrix` 中全部场景均已明确指向 `python`，且宿主已核对下方测试目标覆盖这些场景。直连候选须通过验收图，不能手工认领。原聊天的可信宿主从 [pilot_test_checks.py](pilot_test_checks.py) 导入 `PilotApprovedCheck` 和 `open_pilot_test_checks`。在一个持续运行的宿主进程内认领、准备、启动、等待和结束会话。调用顺序如下。

```python
from workbench.workflow.entry import claim_pilot_tester, record_pilot_tester_stage
from workbench.workflow.pilot_native_run import run_pilot_native_role
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks

matrix = handoff.matrix
assert matrix is not None
checks = (
    PilotApprovedCheck(
        "python",
        "pytest",
        ("tests/test_pilot_test_checks.py",),
        acceptance=handoff.acceptance,
        scenarios=matrix.scenarios_for("python"),
    ),
    PilotApprovedCheck("lint", "ruff", ("workbench/workflow/pilot_test_checks.py",)),
)
test_run = claim_pilot_tester(
    developer_run=developer_run,
    check_ids=tuple(check.check_id for check in checks),
    checks=checks,
    authorized=True,
    role_available=True,
)
with open_pilot_test_checks(test_run, checks, sandbox_mailbox=True) as session:

    def on_started() -> None:
        record_pilot_tester_stage(run=test_run, status="started")
        session.activate()

    report = run_pilot_native_role(
        test_run.task_id,
        stage="tester",
        run=test_run,
        authorized=True,
        message=f"检查会话 {session.name}。按批准的检查 ID 各执行一次并回报实际结果。",
        on_started=on_started,
        timeout_seconds=600,
    )
# 由宿主核对原始回执状态 status、所有检查结果及进程退出证据后签收。
record_pilot_tester_stage(
    run=test_run,
    status=status,
    report=report,
    execution_stopped=True,
    report_origin_verified=True,
    verified_results=session.verified_results,
)
```

新任务在认领时提交完整批准清单，检查 ID 顺序须与清单一致。激活信箱后每项实际执行结果均须与持久化证据一致，未激活或缺少逐项证据不能靠填写结果通过签收。固定操作 `pytest`、`ruff`、`mypy` 分别复用 [run_tests、run_lint 和 type_check](../tools/check_tools.py)，目标为一到八个规范的仓库相对文件或受支持的 pytest 节点。固定操作 `frontend_tests`、`frontend_types`、`frontend_build` 各复用 [verify_frontend](../tools/frontend_check.py) 的相应阶段，无目标参数。只批准必要的操作和目标。pytest 整项只有通过计数方可通过，混合跳过或预期失败记未验证，已核实的测试失败记失败。工具不可用、超时及缺少证据记未验证。

工作区沙箱通过既有 `output/tests/pilot-sandbox-<随机编号>/` 使用继承权限的临时信箱。外部宿主持有的检查会话使用 `output/temp/pilot-checks-<随机编号>/`。固定名称的空请求文件和空回显文件分别供角色投递和读取。宿主按批准清单逐项消费一次，并在运行每项检查前后核实原宿主、运行阶段、原调用及未提交工作树候选。CLI 仅接受会话名和检查 ID，等待限时 240 秒，宿主激活后最多接收一小时的请求。关闭会话停止接收，等待在途检查退回，再清理本次目录。检查工具继续负责各自子进程的超时。异常目录内容导致无法安全清理时以固定异常报告。

回显仅帮助角色撰写回执。原宿主只把从本次内存会话取得的 `session.verified_results` 交给记账入口，并保留原生角色及退出校验。角色报告和信箱均不能生成宿主结果。既有宿主已核实的历史逐项结果继续按原 API 签收。LangChain 调用、结构化工具和回调不承担本机文件信箱、独测进程或证据仲裁。

### 入口确认交付

已保存的旧任务交付凭据继续用于历史核验。桌面直接开发使用本页的交付登记。

## 结案与问题复盘

旧项目经理复盘入口已退役，先前的复盘记录仍可查阅。

## 建立关联修复任务

已有修复关系随历史快照展示。

## 本机 Gemma

独立辅助任务和答题评测沿用各自入口。[旧工作台代码评测](../evaluation/README.md)的运行分支已退役。

## 标准工具

[工具模块](../tools/README.md)维持独立验证和历史回执读取能力。Pilot 的规划调用使用完全访问沙箱，角色仅负责规划建议。

## 项目规则去重

历史监测事件保留采集时的模型材料和计量边界。当前 Pilot 复用工作台通用角色提示模板。

## 执行监测

监测台展示已记录的请求、阶段、工具事件和旧任务状态。请求状态不代表实际开发或恢复已启动。

## 桌面任务统计

桌面 Codex 实际执行日常开发时，主入口在第一次分派写入或更改文件前执行 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery start`。标准输入为脱敏的单行 JSON，字段为 `task_id`（用 `uuid4().hex` 或 PowerShell 的 `[guid]::NewGuid().ToString('N')` 生成）、`summary`、`real_task=true`。保存回执中的原编号。同一次任务继续时沿用该编号。开始时间由登记程序记录，与工作台或 Gemma 样本采集开关独立。工作台任务、讨论、单独测试及评测不使用此入口。

成功时在[交付登记](#桌面交付登记)中附上 `task_id`，一起保存验证证据与结束时间。已确认失败、取消或结果不明时，以 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery finish` 接收 `task_id` 和 `status`（`failed`、`cancelled` 或 `unconfirmed`）。登记程序按本机线程核对原记录，重复提交相同证据不会增加任务。桌面进程突然退出时可能拿不到结束回执，已建档任务继续显示为「未记录结束」。任务耗时是建档到收尾的墙钟时间，包含等待。桌面当前缺少可核实的任务级模型用量，页面标记为「未记录」。

完成任务的交付凭据缺失、损坏或时间无法对齐时，日常开发列表保留可核实的任务编号、起止时间和耗时，状态显示为「结果待核实」。登记入口继续严格核验原凭据。

本地登记复用任务库连接、SQLite 事务、Pydantic 契约及脱敏摘要校验。LangChain 的模型生命周期回调无法观察桌面宿主的模型请求，也无法核验桌面任务的结束或 Git 交付。[测试](../../tests/test_desktop_delivery.py)使用隔离任务库和虚构数据。

## 桌面交付登记

桌面 Codex 直接完成真实日常代码任务时，主 Codex 在独立测试、只读审查和本地提交完成后，通过 [desktop_delivery.py](desktop_delivery.py) 登记本轮交付。只有可信本机桌面入口可以登记。记录绑定当前非空 HEAD，依赖主入口如实核对独测计数及只读审查，登记程序本身不运行测试、模型或工作台。

将单条 UTF-8 JSON 交给 `uv run --locked python -m workbench.workflow.desktop_delivery`。填写完整的 `commit_id`、脱敏的单行 `summary`、实际运行并通过的 `python_tests`、`frontend_tests` 或 `browser_verified`。只在确有桌面浏览器验收通过时填 `browser_verified=true`，其余缺项省略。至少要有一项通过的检验记录，`review_passed` 与 `real_task` 必须以真实证据填 `true`。成功后返回 `recorded`，完全相同的登记返回 `already_recorded`，相同提交的冲突信息不能覆盖原记录。

桌面登记复用任务库的工作区连接与只读读取边界，使用单独的表，不生成工作台任务编号。已有工作台交付凭据的提交不可再登记为桌面来源。桌面记录不进入原任务交付门槛、请求监测、训练采集或 SWE 报告。旧工作区缺表时只读返回空，桌面环境无法核实的用量和耗时不登记。单条损坏记录单列，保留其他可用记录。
