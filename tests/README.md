# 测试与验收

[工作台分派、评测、错误案例与候选联测](workbench-cases.md)

[送验前自主纠错](acceptance.md#送验前自主纠错)用[决策对照](test_development_check.py)核对两条开发指令、隔离反例、暂停和正式结果边界。用[矩阵与开工](test_pilot_scenarios.py)、[直连研发图](test_pilot_lifecycle.py)及[验收流程](test_pilot_workflow.py)检查实际门禁和同树交付。建议本身不代表已执行。

[工具](../workbench/workflow/README.md#固定组合与复用边界)离线回归用 `uv run --locked pytest tests -k tool`。

监测台前端工具离线回归用 `uv run --locked pytest tests/test_frontend_check.py tests/test_frontend_tests.py tests/test_frontend_build.py tests/test_execution_evidence.py`。覆盖角色权限、分步中断、输入变化、JUnit 计数、严格类型、构建摘要与签收。真实沙箱另与[桌面构建](../workbench/monitor/frontend/README.md#受限环境验证)比较测试计数和产物摘要。

[技术评审试点](acceptance.md#技术评审试点)由 [经理契约](test_technical_review.py)、[宿主核对](test_proposal_review.py)和[影响证据](test_review_impact.py)覆盖。与原有独测签收、两条开工入口和候选交付回归一起核对。经理回复用虚构数据，动态分派只执行测试自带样例。

[独测有效性与审查分级](acceptance.md#独测有效性与审查分级)用[观察对照](test_check_effectiveness.py)、[逐点注错](test_controlled_errors.py)、[续测签收](test_recovery_evidence.py)、[历史口径](test_history_evidence.py)、[审查意见](test_review_grades.py)和[交付核对](test_delivery_check.py)分组验证。使用临时 Git、SQLite 和虚构角色回执，重跑时按原批准清单保留前两阶段与交付流程回归。

[混合审查人工核准](acceptance.md#混合审查人工核准)按[人工入口](test_pilot_mixed_recovery.py)、[原件与认领](test_pilot_mixed_binding.py)、[修订和交付](test_pilot_mixed_delivery.py)分组。隔离库和临时 Git 仓库使用模拟 Pilot、角色及固定检查结果。修订组另以独立 Python 进程实际执行两份虚构边界测试。联查[默认拒绝](test_pilot_mixed_review.py)、[普通返修](test_pilot_repair.py)、[补测](test_pilot_coverage_revision.py)及[逐项调查](test_pilot_investigation.py)。

## 第四阶段验证

按 [V4 逐项清单](acceptance.md#返修治理与经验积累) 检查正常、边界和错误场景。[清单核对](test_trial_coverage.py) 只检查编号、节点、入口和配置记录的完整性。运行前按 [工作台流程](../workbench/workflow/README.md#跨轮返修核对) 核对本次真实配置和权限，不能用清单代替行为验证。

1. 节点一用[跨轮原件](test_repair_evidence.py)及[返修控制](test_repair_controls.py)核对关联与动作次数。连同[预检排查](test_pilot_investigation.py)、[直连上限](test_pilot_lifecycle.py)、[技术恢复](test_recovery_evidence.py)回放。临时库和虚构角色不触发真实审批。
2. 节点二用[复用契约](test_reuse_contracts.py)和[知识提示](test_advisory.py)检查隔离读写、提示次数和真实反馈约束。已签经验的变更和检索故障仅在夹具中模拟。
3. 节点三用[效果复评](test_trial_outcomes.py)核对分层、成本转移、各项分母和未知。固定样例与新反例分别计数，模拟成本不可外推。实际任务另核窗口与原件。
4. 合并后验证前序自主纠错、方案凭据失效、独测和交付的保护。只提交批准范围内的同树变更。

## 测试临时目录

Windows 工作台子角色（`JOBPILOT_CODEX_CHILD=1`）仅在项目内测试。优先 `output/temp/`，拒写时用 `output/tests/`。随机创建并移除空目录探测权限，避免将拒写当作重名反复尝试。用 `pytest.MonkeyPatch` 让本次 pytest 随机目录内的新目录继承父权限，避免 Python 仅属主权限阻止受限进程读写自建数据。退出还原，不改既有文件、角色权限或用户配置。用 `-p no:cacheprovider` 避免缓存写入。

[conftest.py](../conftest.py) 复用 pytest 的临时路径工厂和退出清理钩子，配合标准库 `TemporaryDirectory`。LangChain 回调仅覆盖模型链，不能管理整个测试进程。普通测试默认在系统临时目录的 `JobPilot/` 下独立运行，受限时改用 `output/temp/`，两处都不可写就停止。通过和失败退出均清理本次目录，清理失败报告路径。强制终止可能留下文件，禁止按名称批量删除历史目录。

禁止在项目根目录创建随机测试目录。请省略 `--basetemp`。旧命令指定根目录下的 `jobpilot-tests-*`、`jobpilot-pytest-*`、`pytest-of-*` 或其子目录时，未创建的目标自动改用本次隔离目录，已存在的目标会中止测试，防止 pytest 清空原文件。其他显式临时路径仍由 pytest 管理。需要保留报告时使用 `uv run --locked pytest --junitxml=output/tests/result.xml`，并发运行使用不同文件名。

## 共享模块

[嵌入测试](test_embedding.py)使用模拟模型和本地分词器，验证设备选择、分段与原文偏移、512 token 边界、超长输入推理前拒绝、并发及释放。运行 `uv run --locked pytest tests/test_embedding.py tests/test_settings.py tests/test_logger.py`。

[本机大模型测试](test_local_llm.py)使用虚构输入与模拟响应。运行 `uv run --locked pytest tests/test_local_llm.py tests/test_settings.py tests/test_logger.py -rs`，核对普通、流式与结构化输出、取消与中断、配置限制、并发释放和日志隔离。官方集成的 HTTP 契约用例必须在装有 `langchain-ollama` 的环境中通过，跳过时该项未验证。真实模型、GPU 和 BGE 共存的检查步骤见[本机大语言模型](../backend/llm/README.md#验证)。

[配置读取测试](test_settings.py)验证空值、带 BOM 的 UTF-8 配置、相对路径、网址和数值约束，拒绝已拆出的求职业务字段。

[日志测试](test_logger.py)验证五种等级、请求隔离、配置单例、跨天轮转、过期清理和故障降级。用仅提供 `latency` 作为耗时来源的运行记录检查毫秒换算，并验证控制台和文件均不会输出测试中的独立令牌、联系方式、验证码或检索正文。

## 开发角色、路由与上下文预算

开工与返修回归运行 `uv run --locked pytest tests/test_pilot_design.py tests/test_pilot_scenarios.py tests/test_pilot_investigation.py tests/test_pilot_lifecycle.py tests/test_pilot_checkpoints.py`。使用隔离工作区、任务库和模拟原生回执，覆盖设计权限、逐项场景、预检重送、批量缺陷、跨进程恢复与同候选证据。旧任务兼容性另查 [开发交接](test_pilot_developer.py) 和 [验收关联](test_pilot_acceptance.py)。

角色、调度与回执回归用 `uv run --locked pytest tests/test_development.py tests/test_role_agents.py tests/test_intent_router.py tests/test_context_compression.py tests/test_codex_timeout.py tests/test_project_context.py tests/test_work_plan.py tests/test_monitor_api.py -k "not swe and not evaluation"`。

[项目资料检索](../workbench/agents/README.md#按章节检索)运行 `uv run --locked pytest tests/test_project_context.py tests/test_role_agents.py tests/test_development.py::test_independent_context_test_fits_original_budget_with_complete_contract -s`。用同一份模拟独立测试输入比较整份资料与章节原文，核对来源、跨章引用、文件限制、并发隔离和更新。输出为包含 XML 转义与回执契约的估算值。历史压缩和摘要追溯另见下方专项测试。

[角色测试](test_role_agents.py)用 LangChain 模拟聊天模型检查五个 Agent 的系统消息、规则即时更新、并发项目隔离、单例复用和日志脱敏。另用只提供项目名称的临时仓库验证[共享规则](../workbench/agents/prompts/README.md)可以跨项目复用，且每个角色只收到对应的指令。[项目资料测试](test_project_context.py)覆盖默认文档选择、路径校验、缺失文件和大小限制。实际模型的回答质量需要单独评估。

[角色上下文与授权](../workbench/agents/README.md#开发角色的上下文与授权)和[分类预算](../workbench/workflow/intent/README.md#分类上下文与预算)测试覆盖输入预算边界、开关、缺少会话、嵌套授权隔离、摘要复用、来源回滚和调用追溯。恢复时保留澄清和验收原文，超限后保留回执并停止。

[意图路由测试](test_intent_router.py)使用模拟的结构化输出和 JSON 文本，验证五个角色的实际调用、历史消息和项目资料隔离、多角色去重、未知角色及错误能力拦截、澄清、执行限制、模型异常与日志脱敏。模拟结果不能衡量真实模型的意图识别准确率。

[开发入口测试](test_development.py)通过实际 LangChain 路由和 Agent，模拟 Codex CLI 子进程，验证 UTF-8 输入、模型选择、角色授权、沙箱参数、回执校验、缓存隔离、递归保护、超时和日志脱敏。单元测试不使用真实登录，也不证明当前机器允许写入工作区。

交接和返工场景覆盖新开发自检、拒绝缺项快照、修复根因、直接依赖、历史长度上限、重复问题与本轮证据完整性。用[事件测试](test_codex_events.py)和[监测接口测试](test_monitor_api.py)核对无匹配、命令组合、权限错误和标签归属。在 [监测前端](../workbench/monitor/frontend/README.md) 执行 `npm test` 验证分类及首轮通过率。

[需求和任务测试](test_work_plan.py)覆盖[验收案例](../workbench/workflow/intent/README.md#需求验收案例)的正常、边界、失败、等价表述和相反意图，检查缺项、重复条件、占位符、越权字段、编号后长度和文档定稿。[开发入口测试](test_development.py)核对新契约只在分析时启用，案例随文档传至拆分、开发、测试和审查，文档无效时不启动开发。

以上测试及[监测接口测试](test_monitor_api.py)还覆盖待澄清与冲突、优先级与循环依赖、角色范围、同角色多任务、回执核对、只读审查、失败停机、流程摘要隔离及 SSE 增量与重连。模拟 CLI 与进程内接口测试无法验证真实模型质量、沙箱权限或浏览器呈现。

[开发项合并对照](test_development.py)固定原话、需求文档和角色，分别预设拆成三项和合为一项的规划答复。按请求统计首次开发启动事件，逐项核对下发的接口、校验和说明验收条件，回读两份计划。另检查[拆分规则](../workbench/agents/prompts/README.md#新计划的开发项划分)保留跨角色、分阶段、独立交付及授权范围不同的任务，拒绝无效依赖。该对照只衡量给定计划的模拟调用次数，未测真实模型的拆分选择或耗时。

按[复用要求](../workbench/workflow/intent/README.md#执行回执)检查完成回执缺项、空白、占位、矛盾说明或截断时停止后续角色，受阻和失败可如实上报。有效记录按角色返回，不写入日志、不传给后续角色。角色测试另核对无模型调用的文档处理也必须检查 LangChain。模拟回执不能证明模型实际核对了候选接口。

请求追踪回归测试核对本轮编号和监测链接，覆盖编号缺失、跨请求错配、分类失败但有回复、开始记录写入失败、执行中途更换日志目录及分派异常。未获监测确认时检查后续执行次数为零，已返回的角色回执保留供核查。只读请求另外验证监测缺口提示。

[超时测试](test_codex_timeout.py)核对分类和只读角色保留总时限，仅本次获授权执行的角色改用活动监测。[执行监测测试](test_execution_monitor.py)用模拟时钟验证长时间活动、连续静默只告警一次和恢复后再次告警。用本地 Python 子进程验证输入阻塞时的失败处理、正常收尾、提前断流、非零退出和进程回收。开发入口另核对失败事件优先于成功回执并阻止后续角色。

对话入口测试另覆盖无前缀需求、指代上文、请求编号关联、来源白名单、独立关闭自动分派、禁止历史授权和跨请求隔离。脱敏摘要测试核对固定动作、主题、否定条件、上文引用和分类失败。多角色中断测试区分已匹配、已创建和实际开始处理的角色。工作台建设期间确认仓库配置关闭自动分派，日常 Codex 请求不进入工作台。入口分派测试使用显式开启的隔离配置和模拟角色。

## 开发日志与工具监测

[开发日志测试](test_llm_logger.py)检查业务日志隔离、并发、等级、降级和轮转。[事件流测试](test_event_stream.py)以本地 Python 子进程验证实时读取和超时。[Codex 事件测试](test_codex_events.py)覆盖命令包装、显式工具名、未知名称降级、工具结果、用量统计、错误行与敏感内容过滤。开发日志和监测接口分别检查摘要与工具名的白名单及事件归属，接口还覆盖静默告警、通道故障、快照和增量。

[路径测试](test_tool_scope.py)覆盖目录、通配符和越界。工具诊断测试以虚构 CLI 事件验证 PowerShell 包装、组合操作、失败分类、旧记录和敏感字段隔离，检查终端、日志、快照和增量。前端[分组测试](../workbench/monitor/frontend/src/tool-groups.test.ts)覆盖多阶段、部分展开、全部展开和日志重新定位。浏览器验收时，用临时日志分别检查 41 次和 95 次调用，核对收起后计数不变、预览最多 5 条、各组独立展开、末项可选，按失败原因筛选后能查看对应调用。

## 通用检查命令

在项目根目录运行 `uv sync --locked` 和 `uv run pytest`。代码检查使用 `uv run ruff format --check backend tests workbench conftest.py`、`uv run ruff check backend tests workbench conftest.py` 和 `uv run mypy`。

## 监测接口与前端

[辅助任务](test_assistance.py)、[同源接口](test_assist_api.py)与[历史压缩](test_local_summary.py)使用模拟响应。桌面验收见 [Q19](acceptance.md#工作台质量评测)。

[本地评测](test_evaluation.py)用虚构事件核对去重、轮转、用量、回执顺序、证据缺失、分支、同源及异常。[前端分类](../workbench/monitor/frontend/src/evaluation.test.ts)和[质量统计](../workbench/monitor/frontend/src/quality.test.ts)核对分组与口径。

`uv run --locked --no-cache python -m workbench.evaluation.benchmark` 将[模拟场景](test_development.py)按组写入本机评测库。每场景计一次，全部分支通过才通过。收集错误、中断或普通测试不写成功记录。样本或标准变动须升级[套件版本](../workbench/evaluation/benchmark.py)。

加 `--langsmith` 另记[本地实验](../workbench/monitor/README.md#langsmith-本地评测)。[隔离测试](test_langsmith_eval.py)用虚构输入和真实 SDK，开启追踪并拦截 DNS、TCP、HTTP，验证离线、分支缺失、状态偏差、断言失败、异常回执、只读接口和历史留存。

[题库测试](test_quiz_api.py)用临时 SQLite 验证导入、补齐、冲突、互斥、恢复及历史对比。[答题测试](test_quiz_eval.py)核对八套题、规则分和离线 SDK。[裁判](test_judge_eval.py)与[评审接口](test_judge_store.py)模拟调用，检查输入隔离、证据和原子写入。保留[旧接口测试](test_question_bank.py)。见 [Q10–Q18、Q20](acceptance.md#工作台质量评测)。

[监测接口](test_monitor_api.py)测日志过滤、同源、轮转、推送、重连与退出。[前端](../workbench/monitor/frontend/README.md)用 Node.js 24，在其目录运行 `npm ci`、`npm test`、`npm run build` 核对事件分组、工具配对、状态、用量和类型。暂停接收时向临时日志追加结束记录，恢复后应无遗漏和重复。

## 开发上下文压缩、追溯与原任务人工决策

在根目录运行以下离线回归，使用临时 SQLite 和模拟模型或 CLI，不验证真实模型质量、版本、沙箱权限、宿主线程标识或计费。

    uv run --locked pytest tests/test_task_store.py tests/test_task_decisions.py tests/test_development.py tests/test_monitor_api.py tests/test_intent_router.py tests/test_work_plan.py tests/test_llm_logger.py tests/test_context_store.py tests/test_context_compression.py tests/test_settings.py tests/test_codex_timeout.py

- [原任务人工决策](acceptance.md#原任务人工决策)由[任务库测试](test_task_store.py)跨进程读取快照，[决策测试](test_task_decisions.py)用 FastAPI TestClient 检查同源、旧决定入口返回 410 及历史只读边界。
- [研发流程](test_pilot_lifecycle.py)、[跨进程中断](test_pilot_checkpoints.py)和[验收图](test_pilot_graph.py)覆盖已持久化交接、重复提交与授权边界。[预算回归](test_pilot_test_retry.py)对照实际签收的逐项时限。
- [状态投影](test_pilot_status.py)、[前后端契约](test_monitor_contracts.py)与[页面状态](../workbench/monitor/frontend/src/pilot-status.test.ts)分别核验数据库快照、生成结果及历史降级。
- [上下文存储测试](test_context_store.py)核对[原文、摘要与调用双向查询](../workbench/context/README.md#上下文存储与追溯)、多次压缩、会话和工作区隔离、版本竞争、中断回滚、任务兼容及脱敏。
- [压缩测试](test_context_compression.py)覆盖[完整输入预算与自动摘要](../workbench/context/README.md#调用前上下文压缩)、原文保护、分批分段、父级与使用记录、并发隔离、授权清除和失败停机。
- [最终输入及使用记录](../workbench/context/README.md#最终输入与摘要使用记录)检查动态项目资料、XML、输出契约、严格预算、只读权限、跨请求复用、多阶段调用编号及反查，覆盖取消、超时、失败事件、无答复、写入回滚和日志脱敏。
- [可信会话与续接](../workbench/workflow/README.md#可信会话与续接)核对宿主标识缺失与禁用、分类和角色输入、问答隔离、恢复和写入失败。另起进程回读长答复和消息编号。

[C08、C09](acceptance.md#开发上下文离线验收) 分别运行 [test_development.py](test_development.py) 的 `test_chat_history_requires_confirmed_execution` 和 `test_classifier_usage_keeps_version_sent_before_concurrent_compression`。核对中断隔离、问答次数、逆序返回时实际发送的版本和摘要来源。

[开发入口测试](test_development.py)用临时配置核对摘要模型、取消和超时差异。SQLite 触发器模拟执行、独立测试、修复及只读审查答复后的追溯写入失败。使用 `-s -k independent_context_test` 可对照 32000 默认预算下的排除表达和链接选择。仓库配置另按 100000 测试阈值。

[D07–D10](acceptance.md#原任务人工决策) 联测[意图路由](test_intent_router.py)、[人工决策](test_task_decisions.py)和[执行监测](test_execution_monitor.py)。对话和纯文本均验证澄清、只读规划、并发确认、取消、原编号恢复、依赖排序、独立测试、跨角色修复及三轮上限。核对修复计数持久化。

复用 LangChain `create_agent`、`with_listeners` 和模拟 CLI。预设回复无法核对沙箱参数及写入中断，故以临时文件标记和调用次数排查重跑。用 `doRollover()` 移除临时归档后验证断点恢复和脱敏。不覆盖真实模型、沙箱授权或浏览器。

## 通用测试边界

测试使用虚构数据、可控的模型响应和模拟渠道。核对模拟请求及次数，禁止真实外发。测试结果须区分已通过、失败和未执行。
